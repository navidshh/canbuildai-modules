"""Build an OpenStudio model from a BuildingSpec (generic, rule-based, no LLM).

HOT2000 stores component areas, perimeters and heights but no plan coordinates, so the house is
represented by an equivalent rectangular massing:

* footprint: rectangle with the foundation floor area and perimeter (aspect ratio capped at 4:1);
  several foundation types (basement + crawlspace + slab ...) become side-by-side segments.
* storeys: round(above-grade heated area / footprint), each with one thermal zone; height from the
  total above-grade wall area. Basements/walkouts and crawlspaces are separate zones (Kiva ground).
* envelope: constructions are sized so the total UA of walls and of ceilings (+ exposed floors)
  equals the H2K UA, even where the massing areas differ from the H2K component areas.
* windows: grouped by facing direction and glazing type, area preserved, placed on the closest facade.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import openstudio

from ..osm_tools import envelope as env
from ..osm_tools import hvac as hv
from ..osm_tools import schedules as sch
from . import massing
from .h2k_parser import BuildingSpec, Foundation, Opening
from .weather import WeatherFiles, attach_weather, fallback_design_days

OS = openstudio.model
openstudio.Logger.instance().standardOutLogger().setLogLevel(openstudio.Error)
FACADES = {"front": ((0, -1, 0), 180.0), "right": ((1, 0, 0), 90.0), "back": ((0, 1, 0), 0.0), "left": ((-1, 0, 0), 270.0)}
STOREY_NAMES = ["Main Floor", "Second Floor", "Third Floor"]
FOUNDATION_NAMES = {"basement": "Basement", "walkout": "Walkout Basement", "crawlspace": "Crawlspace"}


@dataclass
class BuildReport:
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    geometry: dict = field(default_factory=dict)


@dataclass
class _Wall:
    surface: OS.Surface
    facade: str
    length: float
    z0: float
    z1: float
    origin: tuple[float, float]  # along-facade start point (x, y)
    storey: int                  # -1 = foundation


def _pt(x, y, z):
    return openstudio.Point3d(x, y, z)


def _surface(model, pts, space, outward, stype, construction, name, bc="Outdoors"):
    s = OS.Surface(openstudio.Point3dVector([_pt(*p) for p in pts]), model)
    n = s.outwardNormal()
    if n.x() * outward[0] + n.y() * outward[1] + n.z() * outward[2] < 0:
        s.setVertices(openstudio.reverse(s.vertices()))
    s.setSpace(space)
    s.setName(name)
    s.setSurfaceType(stype)
    if bc in ("Outdoors", "Adiabatic"):
        s.setOutsideBoundaryCondition(bc)
    if construction is not None:
        s.setConstruction(construction)
    return s


def _rect(x0, x1, y0, y1, z):
    return [(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)]


def _solve_rectangle(area: float, perimeter: float) -> tuple[float, float]:
    half = perimeter / 2
    disc = half * half - 4 * area
    if area <= 0:
        return 10.0, 8.0
    if disc <= 0:
        s = math.sqrt(area)
        return s, s
    length = (half + math.sqrt(disc)) / 2
    width = area / length
    if length / width > 4:
        width = math.sqrt(area / 4)
        length = 4 * width
    return length, width


def _ang(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return min(d, 360 - d)


class _Builder:
    def __init__(self, spec: BuildingSpec):
        self.spec = spec
        self.model = OS.Model()
        self.rep = BuildReport(warnings=list(spec.warnings))
        self.walls: list[_Wall] = []
        self.zones: dict[str, OS.ThermalZone] = {}
        self.spaces: dict[str, OS.Space] = {}
        self.roles: dict[str, str] = {}

    # ------------------------------------------------------------ zones
    def space_zone(self, name: str, role: str, conditioned: bool):
        sp = OS.Space(self.model)
        sp.setName(name)
        tz = OS.ThermalZone(self.model)
        tz.setName(name + " Zone")
        sp.setThermalZone(tz)
        tz.additionalProperties().setFeature("osm_agent_role", role)
        tz.additionalProperties().setFeature("osm_agent_conditioned", conditioned)
        self.spaces[name], self.zones[name], self.roles[name] = sp, tz, role
        return sp, tz

    # ------------------------------------------------------------ geometry
    def geometry(self):
        s, m = self.spec, self.model
        fnds = s.foundations
        area = sum(f.area for f in fnds) or (s.hfa_above or 100.0)
        perim = fnds[0].perimeter if len(fnds) == 1 else max((w.perimeter for w in s.walls if w.kind == "wall"), default=0.0)
        if perim <= 0:
            perim = 4 * math.sqrt(area)
        L, W = _solve_rectangle(area, perim)
        n = max(1, min(3, round(s.hfa_above / area))) if s.hfa_above > 0 else 1
        if s.hfa_above > 0 and abs(n * area - s.hfa_above) / s.hfa_above > 0.2:
            self.rep.warnings.append(f"Above-grade area {s.hfa_above:.0f} m2 modelled as {n} x {area:.0f} m2 storeys")
        wall_area = sum(w.area for w in s.walls)
        h_storey = min(3.5, max(2.2, wall_area / (2 * (L + W)) / n)) if wall_area > 0 else 2.5
        self.L, self.W, self.n, self.H = L, W, n, h_storey

        # foundation segments along x, elevations
        segs, x = [], 0.0
        for f in fnds:
            dx = L * f.area / area
            segs.append((f, x, x + dx))
            x += dx
        z_mf = max([f.wall_height - f.depth + f.header_height for f in fnds if f.kind != "slab"] + [0.0])
        self.z_mf = z_mf
        self.rep.geometry = {"footprint_m": [round(L, 2), round(W, 2)], "footprint_area_m2": round(area, 1),
                             "storeys": n, "storey_height_m": round(h_storey, 2), "main_floor_z_m": round(z_mf, 2),
                             "foundations": [f"{f.kind} {f.area:.1f} m2" for f in fnds]}

        # constructions (UA-preserving)
        ua_walls = sum(w.area / max(w.rsi, 0.1) for w in s.walls)
        model_wall_area = 2 * (L + W) * h_storey * n
        rsi_wall = self._ua_rsi(ua_walls, sum(w.area for w in s.walls), model_wall_area, 2.0, "walls")
        ua_roof = sum(c.area / max(c.rsi, 0.1) for c in s.ceilings) + sum(f.area / max(f.rsi, 0.1) for f in s.exposed_floors)
        rsi_roof = self._ua_rsi(ua_roof, sum(c.area for c in s.ceilings) + sum(f.area for f in s.exposed_floors),
                                L * W, 5.0, "ceilings")
        self.c_wall = env.opaque(m, "wall", rsi_wall, f"Ext wall (H2K UA-equivalent) RSI {rsi_wall:.2f}")
        self.c_roof = env.opaque(m, "roof", rsi_roof, f"Roof/ceiling (H2K UA-equivalent) RSI {rsi_roof:.2f}")
        c_floor, c_ceil = env.interior_floor(m)

        # foundation zones
        count: dict[str, int] = {}
        floor_parts = []  # (x0, x1, kind, foundation)
        for f, x0, x1 in segs:
            if f.kind == "slab":
                floor_parts.append((x0, x1, "slab", f))
                continue
            count[f.kind] = count.get(f.kind, 0) + 1
            name = FOUNDATION_NAMES[f.kind] + (f" {count[f.kind]}" if count[f.kind] > 1 else "")
            sp, _ = self.space_zone(name, f.kind, f.heated)
            self._foundation_zone(sp, f, x0, x1, name)
            floor_parts.append((x0, x1, "zone", f))

        # storeys
        for k in range(n):
            name = STOREY_NAMES[k]
            sp, _ = self.space_zone(name, "main" if k == 0 else f"storey{k + 1}", True)
            z0, z1 = z_mf + k * h_storey, z_mf + (k + 1) * h_storey
            if k == 0:
                for x0, x1, kind, f in floor_parts:
                    if kind == "slab":
                        self._kiva_floor(sp, f, x0, x1, z0, f"{name} slab on grade", env.opaque(
                            m, "slab", f.slab_rsi + env._r(env.SLAB), f"Slab on grade RSI {f.slab_rsi:.2f} added"))
                    else:
                        c = env.opaque(m, "exposed_floor", f.floor_above_rsi, f"Floor above {f.kind} RSI {f.floor_above_rsi:.2f}")
                        _surface(m, _rect(x0, x1, 0, W, z0), sp, (0, 0, -1), "Floor", c.reverseConstruction(),
                                 f"{name} floor over {f.kind}", bc=None)
                if not floor_parts:
                    self._kiva_floor(sp, None, 0, L, z0, f"{name} slab on grade",
                                     env.opaque(m, "slab", env._r(env.SLAB), "Slab on grade uninsulated"))
            else:
                _surface(m, _rect(0, L, 0, W, z0), sp, (0, 0, -1), "Floor", c_floor, f"{name} floor", bc=None)
            for fac, a, b in self._edges():
                self._wall(sp, fac, a, b, z0, z1, self.c_wall, f"{name} wall {fac}", k)
            if k == n - 1:
                _surface(m, _rect(0, L, 0, W, z1), sp, (0, 0, 1), "RoofCeiling", self.c_roof, f"{name} roof")
            else:
                _surface(m, _rect(0, L, 0, W, z1), sp, (0, 0, 1), "RoofCeiling", c_ceil, f"{name} ceiling", bc=None)
        OS.matchSurfaces(OS.SpaceVector(list(self.spaces.values())))
        self._orientation()
        self._openings()

    def geometry_massing(self, geom: dict):
        """Agent/LLM (or box_spec) GeometrySpec path: real plan shape, roofs, attic and garage."""
        res, met = massing.build(self.model, self.spec, geom, self._ua_rsi)
        self.spaces, self.zones, self.roles = res.spaces, res.zones, res.roles
        storeys = [n for n, r in self.roles.items() if r == "main" or r.startswith("storey")]
        if not storeys:
            raise massing.GeometryError("GeometrySpec has no main/storey level")
        self.n = max(1, min(3, len(storeys)))
        self.north_axis = res.north_axis
        self.model.getBuilding().setNorthAxis(res.north_axis)
        self.compass = {fac: (az + res.north_axis) % 360 for fac, (_, az) in FACADES.items()}
        self.rep.notes += res.notes
        self.rep.warnings += res.warnings
        self.rep.geometry = {"source": geom.get("_source", "geometry spec"), "rationale": geom.get("rationale", ""),
                             "north_axis_deg": res.north_axis, "facade_azimuths": self.compass,
                             "levels": [{"name": lv.name, "role": lv.role, "z0": round(lv.z0, 2), "height": round(lv.height, 2),
                                         "blocks": len(lv.blocks), "conditioned": lv.conditioned} for lv in res.levels],
                             "roofs": [f"{r.type} {r.space} over {r.level}" for r in massing.parse(geom, self.spec)[1]],
                             "fit": {k: v for k, v in met.items() if isinstance(v, dict) and "diff_pct" in v},
                             "max_abs_diff_pct": met.get("max_abs_diff_pct")}

    def _ua_rsi(self, ua, h2k_area, model_area, default, label):
        if ua <= 0 or model_area <= 0:
            return default
        u_avg = ua / h2k_area
        u_eff = ua / model_area
        ratio = u_eff / u_avg
        if not 0.67 <= ratio <= 1.5:
            self.rep.warnings.append(f"{label}: model area differs from H2K by {ratio:.2f}x; U scaling capped")
            u_eff = u_avg * min(1.5, max(0.67, ratio))
        self.rep.notes.append(f"{label}: H2K UA {ua:.1f} W/K on {h2k_area:.0f} m2 -> model {model_area:.0f} m2, RSI {1 / u_eff:.2f}")
        return 1 / u_eff

    def _edges(self, x0=None, x1=None):
        L, W = self.L, self.W
        x0, x1 = (0.0 if x0 is None else x0), (L if x1 is None else x1)
        out = [("front", (x0, 0), (x1, 0)), ("back", (x1, W), (x0, W))]
        if abs(x0) < 1e-6:
            out.append(("left", (0, W), (0, 0)))
        if abs(x1 - L) < 1e-6:
            out.append(("right", (L, 0), (L, W)))
        return out

    def _wall(self, space, facade, a, b, z0, z1, cons, name, storey, bc="Outdoors"):
        pts = [(a[0], a[1], z1), (a[0], a[1], z0), (b[0], b[1], z0), (b[0], b[1], z1)]
        s = _surface(self.model, pts, space, FACADES[facade][0], "Wall", cons, name, bc)
        if bc == "Outdoors":
            origin = (min(a[0], b[0]), min(a[1], b[1]))
            self.walls.append(_Wall(s, facade, math.dist(a, b), z0, z1, origin, storey))
        return s

    def _kiva_floor(self, space, f: Foundation | None, x0, x1, z, name, cons):
        kiva = OS.FoundationKiva(self.model)
        kiva.setName(f"{name} (Kiva)")
        kiva.setWallHeightAboveGrade(0.0)
        kiva.setWallDepthBelowSlab(0.2)
        s = _surface(self.model, _rect(x0, x1, 0, self.W, z), space, (0, 0, -1), "Floor", cons, name, bc=None)
        s.setAdjacentFoundation(kiva)
        s.setSunExposure("NoSun")
        s.setWindExposure("NoWind")
        exterior = 2 * (x1 - x0) + (self.W if abs(x0) < 1e-6 else 0) + (self.W if abs(x1 - self.L) < 1e-6 else 0)
        # Kiva requires below-grade wall length <= exposed perimeter, and walls are built on every exterior edge
        has_walls = f is not None and f.kind != "slab" and f.depth > 0.01
        frac = min(1.0, f.exposed_perimeter / f.perimeter) if f and f.perimeter > 0 and not has_walls else 1.0
        s.createSurfacePropertyExposedFoundationPerimeter("TotalExposedPerimeter", max(exterior * frac, 0.1))
        return kiva

    def _partition_c(self):
        found = self.model.getConstructionByName("Foundation partition (concrete)")
        if found.is_initialized():
            return found.get()
        c = OS.Construction(self.model)
        c.setName("Foundation partition (concrete)")
        c.setLayers(OS.MaterialVector([env._material(self.model, "Concrete foundation wall 8in", env.CONC)]))
        return c

    def _foundation_zone(self, sp, f: Foundation, x0, x1, name):
        m, W = self.model, self.W
        z_floor, z_hdr = -f.depth, self.z_mf - f.header_height
        floor_c = (env.opaque(m, "crawl_floor", env._r(env.SOIL), "Crawlspace floor (soil)") if f.kind == "crawlspace"
                   else env.opaque(m, "slab", f.slab_rsi + env._r(env.SLAB), f"Basement slab RSI {f.slab_rsi:.2f} added"))
        kiva = self._kiva_floor(sp, f, x0, x1, z_floor, f"{name} floor", floor_c)
        wall_c = env.opaque(m, "foundation_wall", f.wall_rsi + env._r(env.CONC) + env._r(env.GYP),
                            f"Foundation wall RSI {f.wall_rsi:.2f} added")
        hdr_c = env.opaque(m, "wall", f.header_rsi, f"Floor header RSI {f.header_rsi:.2f}")
        for fac, a, b in self._edges(x0, x1):
            if f.depth > 0.01:
                w = self._wall(sp, fac, a, b, z_floor, 0.0, wall_c, f"{name} below-grade wall {fac}", -1, bc=None)
                w.setAdjacentFoundation(kiva)
                w.setSunExposure("NoSun")
                w.setWindExposure("NoWind")
            if z_hdr > 0.01:
                self._wall(sp, fac, a, b, max(z_floor, 0.0), z_hdr, wall_c, f"{name} above-grade wall {fac}", -1)
            if f.header_height > 0.01:
                self._wall(sp, fac, a, b, max(z_hdr, z_floor), self.z_mf, hdr_c, f"{name} header {fac}", -2)
        for xi, (a, b) in ((x0, ((x0, 0), (x0, W))), (x1, ((x1, W), (x1, 0)))):
            if 1e-6 < xi < self.L - 1e-6:  # partition with a neighbouring foundation segment
                fac = "left" if xi == x0 else "right"
                # symmetric construction so matchSurfaces pairs both sides without a construction conflict
                self._wall(sp, fac, a, b, z_floor, self.z_mf, self._partition_c(), f"{name} partition {fac}", -3, bc="Adiabatic")
        c = env.opaque(m, "exposed_floor", f.floor_above_rsi, f"Floor above {f.kind} RSI {f.floor_above_rsi:.2f}")
        _surface(m, _rect(x0, x1, 0, W, self.z_mf), sp, (0, 0, 1), "RoofCeiling", c, f"{name} ceiling", bc=None)

    # ------------------------------------------------------------ orientation & openings
    def _orientation(self):
        s = self.spec
        wins = [o for o in s.openings if o.kind == "window" and o.azimuth is not None]
        if s.front_azimuth is not None:
            na = (s.front_azimuth - 180) % 360
        else:
            score = {c: sum(o.area for o in wins if min(_ang(o.azimuth, c + k * 90) for k in range(4)) < 1) for c in (0, 45)}
            na = max(score, key=score.get)
        self.north_axis = na
        self.model.getBuilding().setNorthAxis(na)
        self.compass = {fac: (az + na) % 360 for fac, (_, az) in FACADES.items()}
        self.rep.geometry["north_axis_deg"] = na
        self.rep.geometry["facade_azimuths"] = self.compass

    def _openings(self):
        s, m = self.spec, self.model
        groups: dict[tuple, dict] = {}
        tie_toggle = 0
        fnd_walls = [w for w in self.walls if w.storey == -1]
        storey_walls = [w for w in self.walls if w.storey >= 0]
        facades = list(FACADES)
        rr = 0
        for o in s.openings:
            if o.kind == "door":
                fac = facades[[0, 2][rr % 2]]
                rr += 1
            elif o.azimuth is None:
                fac = facades[rr % 4]
                rr += 1
            else:
                dists = sorted(((_ang(o.azimuth, az), fac) for fac, az in self.compass.items()))
                if abs(dists[0][0] - dists[1][0]) < 1e-6:
                    fac = dists[tie_toggle % 2][1]
                    tie_toggle += 1
                else:
                    fac = dists[0][1]
            host = None
            if o.level == "foundation" and o.kind == "window":
                cands = [w for w in fnd_walls if w.facade == fac and (w.z1 - w.z0) >= 0.3]
                host = max(cands, key=lambda w: w.length, default=None)
            if host is None:
                cands = [w for w in storey_walls if w.facade == fac]
                if o.kind == "door":
                    cands = [w for w in cands if w.storey == 0]
                # put the opening on the storey wall with the least glazing so far
                host = min(cands, key=lambda w: sum(g["area"] for k, g in groups.items() if k[0] == str(w.surface.handle())))
            key = (str(host.surface.handle()), o.kind, round(o.u, 3), round(o.shgc, 3))
            g = groups.setdefault(key, {"wall": host, "kind": o.kind, "u": o.u, "shgc": o.shgc, "area": 0.0,
                                        "overhang": 0.0, "header": 0.0})
            g["area"] += o.area
            if o.overhang > g["overhang"]:
                g["overhang"], g["header"] = o.overhang, o.header
        by_wall: dict[int, list[dict]] = {}
        for g in groups.values():
            by_wall.setdefault(id(g["wall"]), []).append(g)
        lost = 0.0
        c_door = {}
        for gs in by_wall.values():
            wall = gs[0]["wall"]
            hw, gap = wall.z1 - wall.z0, 0.3
            doors = [g for g in gs if g["kind"] == "door"]
            wins = [g for g in gs if g["kind"] == "window"]
            usable = wall.length - gap
            items = []
            for g in doors:
                h = min(2.03, hw - 0.1)
                items.append((g, h, g["area"] / h, 0.0))
            if wins:
                h = min(1.4, hw - 0.4) if wall.storey >= 0 else hw - 0.1
                h = max(h, 0.2)
                need = sum(g["area"] for g in wins) / h + gap * (len(items) + len(wins))
                if need > usable:
                    h = max(h, min(hw - 0.2, sum(g["area"] for g in wins) / max(usable - gap * (len(items) + len(wins)), 0.5)))
                sill = min(0.8, (hw - h) / 2) if wall.storey >= 0 else 0.05
                items += [(g, h, g["area"] / h, sill) for g in wins]
            total_w = sum(w for _, _, w, _ in items) + gap * (len(items) + 1)
            scale = min(1.0, wall.length / total_w) if total_w > 0 else 1.0
            if scale < 1.0:
                lost += sum(g["area"] for g, *_ in items) * (1 - scale)
            pos = gap * scale
            for g, h, w, sill in items:
                w *= scale
                self._subsurface(wall, pos, w, wall.z0 + sill, h, g, c_door)
                pos += w + gap * scale
        if lost > 0.05:
            self.rep.warnings.append(f"{lost:.1f} m2 of openings did not fit on the massing facades and were dropped")
        win_area = sum(ss.grossArea() for ss in m.getSubSurfaces() if ss.subSurfaceType() == "FixedWindow")
        self.rep.notes.append(f"Windows {win_area:.1f} m2 modelled vs {sum(o.area for o in s.openings if o.kind == 'window'):.1f} m2 in H2K")

    def _subsurface(self, wall: _Wall, pos, w, z0, h, g, c_door):
        m = self.model
        ox, oy = wall.origin
        if wall.facade in ("front", "back"):
            pts = [(ox + pos, oy, z0 + h), (ox + pos, oy, z0), (ox + pos + w, oy, z0), (ox + pos + w, oy, z0 + h)]
        else:
            pts = [(ox, oy + pos, z0 + h), (ox, oy + pos, z0), (ox, oy + pos + w, z0), (ox, oy + pos + w, z0 + h)]
        ss = OS.SubSurface(openstudio.Point3dVector([_pt(*p) for p in pts]), m)
        n, o = ss.outwardNormal(), FACADES[wall.facade][0]
        if n.x() * o[0] + n.y() * o[1] + n.z() * o[2] < 0:
            ss.setVertices(openstudio.reverse(ss.vertices()))
        ss.setSurface(wall.surface)
        az = round(self.compass[wall.facade])
        if g["kind"] == "door":
            ss.setSubSurfaceType("Door")
            rsi = 1 / g["u"]
            if rsi not in c_door:
                c_door[rsi] = env.opaque(m, "door", rsi, f"Ext door RSI {rsi:.2f}")
            ss.setConstruction(c_door[rsi])
            ss.setName(f"Door {wall.surface.nameString()}")
        else:
            ss.setSubSurfaceType("FixedWindow")
            ss.setConstruction(env.glazing(m, g["u"], g["shgc"]))
            ss.setName(f"Window {az:03d}deg {wall.surface.nameString()} U{g['u']:.2f}")
            massing.add_overhang(ss, g["overhang"], g["header"])

    # ------------------------------------------------------------ schedules, loads, infiltration
    def loads(self):
        s, m = self.spec, self.model
        storeys = [n for n, r in self.roles.items() if r == "main" or r.startswith("storey")]
        cond_fnd = [n for n, r in self.roles.items() if r in ("basement", "walkout") and
                    self.zones[n].additionalProperties().getFeatureAsBoolean("osm_agent_conditioned").get()]
        # thermostats
        sb = s.setback_hours
        if sb <= 0 or s.heat_night_c >= s.heat_day_c:
            heat_prof = [(24, s.heat_day_c)]
        elif sb <= 7:
            heat_prof = ([(7 - sb, s.heat_day_c)] if sb < 7 else []) + [(7, s.heat_night_c), (24, s.heat_day_c)]
        else:
            heat_prof = [(7, s.heat_night_c), (24 - (sb - 7), s.heat_day_c), (24, s.heat_night_c)]
        heat = sch.ruleset(m, f"Heating setpoint {s.heat_day_c:g}C day / {s.heat_night_c:g}C night", heat_prof, "temperature")
        cool = sch.ruleset(m, f"Cooling setpoint {s.cool_c:g}C", [(24, s.cool_c)], "temperature")
        # a shared furnace only runs when the main thermostat calls, so the basement follows the setback too
        bsmt_prof = [(h, min(v, s.basement_heat_c)) for h, v in heat_prof]
        bsmt = sch.ruleset(m, f"Basement heating setpoint {s.basement_heat_c:g}C (follows setback)", bsmt_prof, "temperature")
        crawl = sch.ruleset(m, "Crawlspace heating setpoint 15C", [(24, 15.0)], "temperature")
        for name, tz in self.zones.items():
            if not tz.additionalProperties().getFeatureAsBoolean("osm_agent_conditioned").get():
                continue
            role = self.roles[name]
            t = OS.ThermostatSetpointDualSetpoint(m)
            t.setName(f"{name} thermostat")
            t.setHeatingSetpointTemperatureSchedule(bsmt if role in ("basement", "walkout") else crawl if role == "crawlspace" else heat)
            t.setCoolingSetpointTemperatureSchedule(cool)
            tz.setThermostatSetpointDualSetpoint(t)

        # open stairwells: two-way air exchange between vertically adjacent conditioned zones
        order = [n for r in ("basement", "walkout", "main", "storey2", "storey3") for n, rr in self.roles.items()
                 if rr == r and self.zones[n].additionalProperties().getFeatureAsBoolean("osm_agent_conditioned").get()]
        for lo, hi in zip(order, order[1:]):
            flow = 0.03 if self.roles[lo] in ("basement", "walkout") else 0.06
            for a, b in ((lo, hi), (hi, lo)):
                zm = OS.ZoneMixing(self.zones[a])
                zm.setName(f"Stairwell exchange {b} -> {a}")
                zm.setSourceZone(self.zones[b])
                zm.setDesignFlowRate(flow)
                zm.setSchedule(m.alwaysOnDiscreteSchedule())
        if len(order) > 1:
            self.rep.notes.append("Stairwell air exchange modelled between " + ", ".join(order))
        # one thermostat serves several zones, so judge comfort with a 1 K band instead of 0.2 K
        tol = m.getOutputControlReportingTolerances()
        tol.setToleranceforTimeHeatingSetpointNotMet(1.0)
        tol.setToleranceforTimeCoolingSetpointNotMet(1.0)

        light_p = [(6, 0.05), (8, 0.5), (17, 0.1), (23, 1.0), (24, 0.3)]
        equip_p = [(6, 0.5), (9, 0.8), (17, 0.6), (21, 1.0), (24, 0.7)]
        s_light = sch.ruleset(m, "Residential lighting", light_p)
        s_equip = sch.ruleset(m, "Residential equipment", equip_p)
        f_b = s.basement_gain_fraction if cond_fnd else 0.0
        area_st = sum(self.spaces[n].floorArea() for n in storeys)
        split = [(n, f_b / len(cond_fnd)) for n in cond_fnd] + \
                [(n, (1 - f_b) * self.spaces[n].floorArea() / area_st) for n in storeys]
        light_w = s.lighting_kwh_day * 1000 / sch.full_load_hours(light_p)
        equip_w = (s.appliance_kwh_day + s.other_kwh_day) * 1000 / sch.full_load_hours(equip_p)
        for n, frac in split:
            sp = self.spaces[n]
            ld = OS.LightsDefinition(m)
            ld.setName(f"{n} lighting")
            ld.setLightingLevel(light_w * frac)
            li = OS.Lights(ld)
            li.setName(f"{n} lighting")
            li.setSchedule(s_light)
            li.setSpace(sp)
            ed = OS.ElectricEquipmentDefinition(m)
            ed.setName(f"{n} appliances and plug loads")
            ed.setDesignLevel(equip_w * frac)
            eq = OS.ElectricEquipment(ed)
            eq.setName(f"{n} appliances and plug loads")
            eq.setSchedule(s_equip)
            eq.setSpace(sp)
        act = sch.ruleset(m, "Activity 100 W/person", [(24, 100.0)], "activity")
        night, day = storeys[-1], storeys[0]
        occ = [(night, [(7, 1.0), (23, 0.0), (24, 1.0)] if night != day else [(7, 1.0), (23, 0.25), (24, 1.0)], "sleeping")]
        if night != day:
            occ.append((day, [(7, 0.0), (23, 0.25), (24, 0.0)], "daytime"))
        for n, prof, label in occ:
            pd = OS.PeopleDefinition(m)
            pd.setName(f"{n} occupants")
            pd.setNumberofPeople(s.occupants)
            pe = OS.People(pd)
            pe.setName(f"{n} occupants")
            pe.setNumberofPeopleSchedule(sch.ruleset(m, f"Occupancy {label}", prof))
            pe.setActivityLevelSchedule(act)
            pe.setSpace(self.spaces[n])
        if s.exterior_kwh_day > 0:
            xd = OS.ExteriorLightsDefinition(m)
            xd.setName("Exterior lighting")
            xd.setDesignLevel(s.exterior_kwh_day * 1000 / 6)
            OS.ExteriorLights(xd, sch.ruleset(m, "Exterior lighting 18-24h", [(18, 0.0), (24, 1.0)]))

        # infiltration (H2K ELA = CGSB at 10 Pa, Cd 0.611 -> LBL ELA at 4 Pa, n = 0.65)
        ela4 = s.ela10_cm2 * 0.611 * (4 / 10) ** 0.15 if s.ela10_cm2 > 0 else \
            s.ach50 * max(s.volume, 1) / 3600 * (4 / 50) ** 0.65 / math.sqrt(2 * 4 / 1.2) * 1e4
        coeffs = {1: (0.000145, 0.000174), 2: (0.000290, 0.000231), 3: (0.000435, 0.000271)}[self.n]
        inf_zones = storeys + cond_fnd
        vol = sum(self.spaces[n].volume() for n in inf_zones)
        for n in inf_zones:
            sp = self.spaces[n]
            inf = OS.SpaceInfiltrationEffectiveLeakageArea(m)
            inf.setName(f"{n} infiltration (ACH50 {s.ach50:.2f})")
            inf.setEffectiveAirLeakageArea(ela4 * sp.volume() / vol)
            inf.setStackCoefficient(coeffs[0])
            inf.setWindCoefficient(coeffs[1])
            inf.setSchedule(m.alwaysOnDiscreteSchedule())
            inf.setSpace(sp)
        self.rep.notes.append(f"Infiltration ELA@4Pa {ela4:.0f} cm2 (ACH50 {s.ach50:.2f}); model volume {vol:.0f} m3 vs H2K {s.volume:.0f} m3")

        windows = {"kitchen": (17, 1.0), "bathroom": (7, 1.0), "dryer": (19, 1.0), "utility": (0, 24.0), "exhaust": (0, 24.0)}
        for v in s.ventilators:
            if v.kind in ("hrv", "supply") or v.exhaust_ls <= 0:
                continue
            start, span_h = windows.get(v.kind, (0, 24.0))
            frac = min(1.0, v.minutes_per_day / 60 / span_h) if span_h < 24 else min(1.0, v.minutes_per_day / 1440)
            dur = max(1, math.ceil(v.minutes_per_day / 60 / max(frac, 1e-3))) if span_h < 24 else 24
            frac = min(1.0, v.minutes_per_day / 60 / dur)
            prof = [(24, frac)] if dur >= 24 else ([(start, 0.0)] if start else []) + [(min(24, start + dur), frac)] + \
                ([(24, 0.0)] if start + dur < 24 else [])
            zv = OS.ZoneVentilationDesignFlowRate(m)
            zv.setName(f"{v.kind} exhaust {v.exhaust_ls:.0f} L/s")
            zv.setDesignFlowRate(v.exhaust_ls / 1000)
            zv.setVentilationType("Exhaust" if v.fan_w > 0 else "Natural")
            if v.fan_w > 0:
                zv.setFanTotalEfficiency(0.5)
                zv.setFanPressureRise(v.fan_w * 0.5 / (v.exhaust_ls / 1000))
            zv.setSchedule(sch.ruleset(m, f"{v.kind} exhaust schedule ({v.minutes_per_day:g} min/day)", prof))
            zv.setConstantTermCoefficient(1.0)
            zv.setTemperatureTermCoefficient(0.0)
            zv.setVelocityTermCoefficient(0.0)
            zv.setVelocitySquaredTermCoefficient(0.0)
            zv.setMinimumIndoorTemperature(-100)
            zv.setDeltaTemperature(-100)
            zv.addToThermalZone(self.zones[night if v.kind == "bathroom" else day])
        self.storeys, self.cond_fnd = storeys, cond_fnd

    # ------------------------------------------------------------ HVAC + DHW
    def systems(self):
        s, m, h = self.spec, self.model, self.spec.hvac
        zones = hv.conditioned_zones(m)
        main = self.zones[self.storeys[0]]
        if h.heating in ("furnace", "combo") and h.cooling in ("ashp", "gshp", "wshp"):
            msg = hv.ashp_ducted(m, zones, h.hp_heating_kw, h.hp_heating_cop or 3.0, h.cooling_cop,
                                 -40.0 if h.cooling != "ashp" else h.hp_cutoff_c, h.heating_fuel, h.heating_kw,
                                 h.heating_eff, h.fan_w or 400)
        elif h.heating in ("furnace", "combo"):
            msg = hv.furnace(m, zones, h.heating_fuel, h.heating_kw, h.heating_eff, h.steady_state, h.fan_w or 400,
                             h.cooling_kw if h.cooling == "central_ac" else 0.0,
                             h.cooling_cop if h.cooling == "central_ac" else 0.0)
            if h.cooling == "mini_split":
                msg += "; " + hv.mini_split(m, zones, h.hp_heating_kw, h.hp_heating_cop or 3, h.cooling_cop, h.hp_cutoff_c, False)
        elif h.heating == "boiler":
            msg = hv.boiler_baseboard(m, zones, h.heating_fuel, h.heating_kw, h.heating_eff)
            if h.cooling == "mini_split":
                msg += "; " + hv.mini_split(m, zones, h.hp_heating_kw, h.hp_heating_cop or 3, h.cooling_cop, h.hp_cutoff_c, False)
            elif h.cooling == "central_ac":
                msg += "; " + hv.central_ac(m, zones, h.cooling_kw, h.cooling_cop or 3.0)
            elif h.cooling != "none":
                self.rep.warnings.append(f"{h.cooling} with a boiler is not modelled in this draft")
        else:  # electric baseboards
            if h.cooling == "mini_split":
                msg = hv.mini_split(m, zones, h.hp_heating_kw, h.hp_heating_cop or 3, h.cooling_cop, h.hp_cutoff_c, True, h.heating_kw)
            elif h.cooling in ("ashp", "gshp", "wshp"):
                msg = hv.ashp_ducted(m, zones, h.hp_heating_kw, h.hp_heating_cop or 3.0, h.cooling_cop,
                                     -40.0 if h.cooling != "ashp" else h.hp_cutoff_c, "Electricity", 0.0, 1.0)
                msg += "; " + hv.electric_baseboard(m, zones, h.heating_kw)
            else:
                msg = hv.electric_baseboard(m, zones, h.heating_kw)
                if h.cooling == "central_ac":
                    msg += "; " + hv.central_ac(m, zones, h.cooling_kw, h.cooling_cop or 3.0)
        if h.cooling in ("gshp", "wshp"):
            self.rep.warnings.append(f"{h.cooling} approximated as an air-source unit with the H2K COPs")
        self.rep.notes.append("HVAC: " + msg)
        for v in s.ventilators:
            if v.kind == "hrv":
                self.rep.notes.append(hv.add_hrv(m, main, v.supply_ls * min(1.0, v.minutes_per_day / 1440),
                                                 v.sensible_eff or 0.6, v.fan_w))
        self._dhw()

    def _dhw(self):
        s, m, w = self.spec, self.model, self.spec.hot_water
        if w is None:
            self.rep.warnings.append("No domestic hot water system in the H2K file")
            return
        t = w.tank_type.lower()
        instant = "instantaneous" in t or "tankless" in t
        hp = w.cop > 0
        eff = w.cop if hp else 1.0 if w.fuel == "Electricity" else (0.92 if "condens" in t else 0.85 if instant else 0.8)
        vol = 10.0 if instant else max(w.volume_l, 40.0)
        q_load = 243 * 4186 * 38.9 / 3.6e6
        # standby UA from the energy factor (heat pump tanks: losses of an equivalent resistance tank)
        ua = 0.1 if instant else max(0.3, (q_load / max(w.energy_factor, 0.3) - q_load / (1.0 if hp else eff))
                                     * 3.6e6 / 86400 / 37.5)
        draw = [(6, 0.0), (9, 1.0), (12, 0.0), (13, 0.5), (17, 0.0), (21, 0.6), (23, 0.4), (24, 0.0)]
        t_mains = 10.0
        t_use = min(43.0, s.dhw_temp_c - 5)  # mixed temperature at the fixtures, below the tank setpoint
        hot_peak = s.dhw_l_day / 1000 / sch.full_load_hours(draw) / 3600  # m3/s of tank-temperature water
        peak_w = hot_peak * 1000 * 4186 * max(s.dhw_temp_c - t_mains, 1)
        cap = max(4500.0, 1.2 * peak_w) if w.fuel == "Electricity" else (30000.0 if instant else max(10000.0, 1.2 * peak_w))
        loop = OS.PlantLoop(m)
        loop.setName("Service hot water loop")
        loop.setMaximumLoopFlowRate(1e-4)
        sz = loop.sizingPlant()
        sz.setLoopType("Heating")
        sz.setDesignLoopExitTemperature(s.dhw_temp_c + 1)
        sz.setLoopDesignTemperatureDifference(5.0)
        pump = OS.PumpConstantSpeed(m)
        pump.setName("SWH virtual pump")
        pump.setRatedFlowRate(1e-4)
        pump.setRatedPumpHead(1000.0)
        pump.setRatedPowerConsumption(0.2)
        pump.addToNode(loop.supplyInletNode())
        wh = OS.WaterHeaterMixed(m)
        wh.setName(f"{w.fuel} {'heat pump ' if hp else ''}water heater {vol:.0f} L "
                   + (f"COP {w.cop:.1f}" if hp else f"EF {w.energy_factor:.2f}"))
        wh.setTankVolume(vol / 1000)
        wh.setHeaterFuelType(w.fuel)
        wh.setHeaterMaximumCapacity(cap)
        wh.setHeaterThermalEfficiency(eff)
        wh.setDeadbandTemperatureDifference(1.0)
        wh.setOnCycleLossCoefficienttoAmbientTemperature(ua)
        wh.setOffCycleLossCoefficienttoAmbientTemperature(ua)
        wh.setOnCycleParasiticFuelConsumptionRate(0.0)
        wh.setOffCycleParasiticFuelConsumptionRate(0.0)
        zone = self.zones[self.cond_fnd[0]] if (self.cond_fnd and "base" in w.location.lower()) else self.zones[self.storeys[0]]
        wh.setAmbientTemperatureIndicator("ThermalZone")
        wh.setAmbientTemperatureThermalZone(zone)
        tank_t = sch.ruleset(m, f"Water heater setpoint {s.dhw_temp_c + 1:g}C", [(24, s.dhw_temp_c + 1)], "temperature")
        wh.setSetpointTemperatureSchedule(tank_t)
        wh.setUseSideDesignFlowRate(1e-4)
        loop.addSupplyBranchForComponent(wh)
        OS.SetpointManagerScheduled(m, tank_t).addToNode(loop.supplyOutletNode())
        wud = OS.WaterUseEquipmentDefinition(m)
        wud.setName(f"Domestic hot water {s.dhw_l_day:.0f} L/day")
        # H2K L/day is water at the tank temperature; fixtures draw mixed water (same energy, more volume)
        wud.setPeakFlowRate(hot_peak * (s.dhw_temp_c - t_mains) / (t_use - t_mains))
        wud.setTargetTemperatureSchedule(sch.ruleset(m, f"DHW use temperature {t_use:g}C", [(24, t_use)], "temperature"))
        wue = OS.WaterUseEquipment(wud)
        wue.setName(wud.nameString())
        wue.setFlowRateFractionSchedule(sch.ruleset(m, "DHW draw profile", draw))
        wue.setSpace(self.spaces[self.storeys[0]])
        conn = OS.WaterUseConnections(m)
        conn.addWaterUseEquipment(wue)
        loop.addDemandBranchForComponent(conn)
        self.rep.notes.append(f"DHW: {wh.nameString()}, thermal eff {eff:.2f}, UA {ua:.2f} W/K, "
                              f"{cap / 1000:.1f} kW, fixtures at {t_use:g} C")

    # ------------------------------------------------------------ site & outputs
    def site(self, weather: WeatherFiles | None):
        m, s = self.model, self.spec
        if weather is not None:
            self.rep.notes += attach_weather(m, weather.epw, weather.ddy)
            if not m.getDesignDays():
                self.rep.notes.append(fallback_design_days(m, s.hdd))
        else:
            self.rep.warnings.append(fallback_design_days(m, s.hdd))
            self.rep.warnings.append("No weather file attached; annual simulation needs one (set_weather tool or upload)")
        sc = m.getSimulationControl()
        sc.setDoZoneSizingCalculation(True)
        sc.setDoSystemSizingCalculation(True)
        sc.setDoPlantSizingCalculation(True)
        sc.setRunSimulationforSizingPeriods(False)
        sc.setRunSimulationforWeatherFileRunPeriods(True)
        m.getTimestep().setNumberOfTimestepsPerHour(6)
        rp = m.getRunPeriod()
        rp.setBeginMonth(1)
        rp.setBeginDayOfMonth(1)
        rp.setEndMonth(12)
        rp.setEndDayOfMonth(31)
        m.getOutputTableSummaryReports().addSummaryReport("AllSummary")
        for var in ("Zone Mean Air Temperature", "Zone Air System Sensible Heating Rate"):
            ov = OS.OutputVariable(var, m)
            ov.setReportingFrequency("Hourly")
        for meter in ("Electricity:Facility", "NaturalGas:Facility", "FuelOilNo2:Facility", "Propane:Facility"):
            om = OS.OutputMeter(m)
            om.setName(meter)
            om.setReportingFrequency("Monthly")
        b = m.getBuilding()
        b.setName(f"H2K {s.file_id} - {s.house_type or 'house'} {s.year_built or ''}".strip())
        b.additionalProperties().setFeature("osm_agent_source", s.file_id)
        b.additionalProperties().setFeature("osm_agent_ach50", float(s.ach50))


def build_model(spec: BuildingSpec, weather: WeatherFiles | None = None,
                geom: dict | None = None) -> tuple[OS.Model, BuildReport]:
    """`geom` = GeometrySpec (see massing.py); None keeps the legacy equivalent-rectangle massing."""
    b = _Builder(spec)
    if geom is not None:
        b.geometry_massing(geom)
    else:
        b.geometry()
    b.loads()
    b.systems()
    b.site(weather)
    return b.model, b.rep
