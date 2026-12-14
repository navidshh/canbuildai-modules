"""Turn a GeometrySpec (plan rectangles per level + roofs, proposed by the geometry agent) into OpenStudio
spaces, zones and surfaces with boundary conditions, Kiva foundations, constructions and openings.

GeometrySpec (building coordinates, metres; the front facade faces -y, right = +x)::

    {"levels": [{"name": "Main Floor", "role": "main", "z0": 0.3, "height": 2.44,
                 "blocks": [{"x0": 0, "y0": 0, "x1": 12, "y1": 8}, ...], "foundation": 0}, ...],
     "roofs":  [{"level": "Main Floor", "x0": 0, "y0": 0, "x1": 12, "y1": 8,
                 "type": "gable|hip|shed|flat", "ridge": "x|y", "pitch": 0.5, "space": "attic|cathedral"}],
     "openings": {"<window/door id>": "<level name>"},   # optional overrides
     "walls": {"<H2K wall/foundation id>": "<level name>"},  # hosts for that component's openings
     "rationale": "..."}

All levels are merged on one global grid of plan coordinates, so surfaces between levels, the garage and
attics match exactly (no intersect/match step is needed) and every wall is a vertical rectangle.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import openstudio

from ..osm_tools import envelope as env
from .h2k_parser import BuildingSpec, Foundation, Opening

OS = openstudio.model
TOL = 0.02
SLAB_MAX_Z = 0.8  # floors this close to grade with nothing below are slab-on-grade, higher ones are exposed floors
STOREY_ROLES = ("main", "storey2", "storey3")
FOUNDATION_ROLES = ("basement", "walkout", "crawlspace")
ROLES = STOREY_ROLES + FOUNDATION_ROLES + ("garage",)
ROOF_TYPES = ("gable", "hip", "shed", "flat")


class GeometryError(ValueError):
    pass


@dataclass
class Level:
    name: str
    role: str
    z0: float
    height: float
    blocks: list[tuple[float, float, float, float]]
    foundation: Foundation | None = None
    conditioned: bool = True

    @property
    def z1(self) -> float:
        return self.z0 + self.height


@dataclass
class Roof:
    level: str
    rect: tuple[float, float, float, float]
    type: str
    ridge: str
    pitch: float
    space: str


@dataclass
class Placed:
    surface: OS.Surface
    level: str
    category: str
    p: tuple[float, float]
    q: tuple[float, float]
    za: float
    zb: float
    normal: tuple[float, float]
    used: float = 0.1
    slots: list = field(default_factory=list)  # openings assigned to this wall, laid out by _layout


@dataclass
class Result:
    spaces: dict = field(default_factory=dict)     # name -> OS.Space
    zones: dict = field(default_factory=dict)      # name -> OS.ThermalZone
    roles: dict = field(default_factory=dict)      # name -> role
    levels: list = field(default_factory=list)
    surfaces: list = field(default_factory=list)   # (surface, category, conditioned side?)
    walls: list = field(default_factory=list)      # Placed exterior walls able to host openings
    notes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    north_axis: float = 0.0


# ---------------------------------------------------------------- spec parsing / validation
def _num(d, k, default=None):
    v = d.get(k, default)
    if v is None:
        raise GeometryError(f"missing '{k}' in {d}")
    return float(v)


def parse(geom: dict, spec: BuildingSpec) -> tuple[list[Level], list[Roof], list[str]]:
    errors: list[str] = []
    levels: list[Level] = []
    fnd_left = {k: [f for f in spec.foundations if f.kind == k] for k in FOUNDATION_ROLES}
    for i, d in enumerate(geom.get("levels") or []):
        try:
            role = str(d.get("role", "")).lower()
            name = str(d.get("name") or f"Level {i + 1}")
            if role not in ROLES:
                errors.append(f"level '{name}': role must be one of {ROLES}")
                continue
            blocks = []
            for b in d.get("blocks") or []:
                x0, y0, x1, y1 = (_num(b, k) for k in ("x0", "y0", "x1", "y1"))
                x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
                if x1 - x0 < 0.3 or y1 - y0 < 0.3:
                    errors.append(f"level '{name}': block {b} is thinner than 0.3 m")
                    continue
                blocks.append((round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3)))
            if not blocks:
                errors.append(f"level '{name}' has no valid blocks")
                continue
            h = _num(d, "height")
            h_min = 0.2 if role == "crawlspace" else 0.5
            if not h_min <= h <= 6.0:
                errors.append(f"level '{name}': height {h} m outside {h_min}-6 m")
                continue
            lv = Level(name, role, round(_num(d, "z0"), 3), round(h, 3), blocks)
            if role in FOUNDATION_ROLES:
                idx = d.get("foundation")
                if isinstance(idx, int) and 0 <= idx < len(spec.foundations) and spec.foundations[idx].kind != "slab":
                    lv.foundation = spec.foundations[idx]
                elif fnd_left[role]:
                    lv.foundation = fnd_left[role].pop(0)
                else:
                    lv.foundation = next((f for f in spec.foundations if f.kind != "slab"), None)
                f = lv.foundation
                lv.conditioned = bool(f and (f.heated or (role != "crawlspace" and spec.hfa_below > 1)))
            elif role == "garage":
                lv.conditioned = False
            elif lv.z0 < -0.05:
                errors.append(f"level '{name}' ({role}) starts below grade; use a basement/walkout/crawlspace role")
            levels.append(lv)
        except (GeometryError, TypeError, ValueError) as e:
            errors.append(f"level {i}: {e}")
    names = [lv.name for lv in levels]
    if len(set(names)) != len(names):
        errors.append("level names must be unique")
    if not any(lv.role in STOREY_ROLES for lv in levels):
        errors.append("at least one above-grade conditioned level (role main/storey2/storey3) is required")
    # snap floor elevations onto the top of the level below so stacked levels touch exactly
    for lv in levels:
        for other in levels:
            if other is not lv and abs(other.z1 - lv.z0) < 0.06 and _overlap_area(lv.blocks, other.blocks) > 0.01:
                lv.z0 = round(other.z1, 3)
    for i, a in enumerate(levels):
        for b in levels[i + 1:]:
            if min(a.z1, b.z1) - max(a.z0, b.z0) > TOL and _overlap_area(a.blocks, b.blocks) > 0.01:
                errors.append(f"levels '{a.name}' and '{b.name}' overlap in plan and in height")
        for j, b1 in enumerate(a.blocks):
            for b2 in a.blocks[j + 1:]:
                if _overlap_area([b1], [b2]) > 0.01:
                    errors.append(f"level '{a.name}': blocks {b1} and {b2} overlap; blocks must only touch")
    roofs: list[Roof] = []
    by_name = {lv.name: lv for lv in levels}
    for i, d in enumerate(geom.get("roofs") or []):
        try:
            lv = by_name.get(str(d.get("level")))
            if lv is None:
                errors.append(f"roof {i}: unknown level '{d.get('level')}'")
                continue
            x0, y0, x1, y1 = (_num(d, k) for k in ("x0", "y0", "x1", "y1"))
            rect = (round(min(x0, x1), 3), round(min(y0, y1), 3), round(max(x0, x1), 3), round(max(y0, y1), 3))
            typ = str(d.get("type", "gable")).lower()
            if typ not in ROOF_TYPES:
                errors.append(f"roof {i}: type must be one of {ROOF_TYPES}")
                continue
            r = Roof(lv.name, rect, typ, "y" if str(d.get("ridge", "x")).lower() == "y" else "x",
                     max(0.0, min(2.0, float(d.get("pitch", 0.33)))), "cathedral" if d.get("space") == "cathedral" else "attic")
            area = (rect[2] - rect[0]) * (rect[3] - rect[1])
            if abs(_overlap_area([rect], lv.blocks) - area) > 0.05:
                errors.append(f"roof {i} rectangle {rect} is not fully inside the footprint of '{lv.name}'")
                continue
            if any(o.z0 == lv.z1 and _overlap_area([rect], o.blocks) > 0.01 for o in levels):
                errors.append(f"roof {i} on '{lv.name}' is covered by a level built on top of it")
                continue
            for o in roofs:
                if _overlap_area([o.rect], [rect]) > 0.01:
                    errors.append(f"roof {i} rectangle {rect} overlaps another roof rectangle {o.rect}")
            roofs.append(r)
        except (GeometryError, TypeError, ValueError) as e:
            errors.append(f"roof {i}: {e}")
    return levels, roofs, errors


def _party_planes(geom: dict) -> list[tuple[str, float]]:
    out = []
    for d in geom.get("party_walls") or []:
        if isinstance(d, dict):
            for a in ("x", "y"):
                if d.get(a) is not None:
                    try:
                        out.append((a, round(float(d[a]), 3)))
                    except (TypeError, ValueError):
                        pass
    return out


def _overlap_area(a, b) -> float:
    tot = 0.0
    for (ax0, ay0, ax1, ay1) in a:
        for (bx0, by0, bx1, by1) in b:
            dx, dy = min(ax1, bx1) - max(ax0, bx0), min(ay1, by1) - max(ay0, by0)
            if dx > 0 and dy > 0:
                tot += dx * dy
    return tot


def _inside(rects, x, y) -> bool:
    return any(x0 < x < x1 and y0 < y < y1 for (x0, y0, x1, y1) in rects)


def _merge_coords(vals):
    out = []
    for v in sorted(vals):
        if not out or v - out[-1] > 0.01:
            out.append(v)
    return out


def north_axis(spec: BuildingSpec) -> float:
    if spec.front_azimuth is not None:
        return (spec.front_azimuth - 180) % 360
    wins = [o for o in spec.openings if o.kind == "window" and o.azimuth is not None]
    score = {c: sum(o.area for o in wins if min(_ang(o.azimuth, c + k * 90) for k in range(4)) < 1) for c in (0, 45)}
    return max(score, key=score.get)


def _ang(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return min(d, 360 - d)


# ---------------------------------------------------------------- builder
class Massing:
    def __init__(self, model: OS.Model, spec: BuildingSpec, geom: dict):
        self.m, self.spec, self.geom = model, spec, geom
        self.levels, self.roofs, errors = parse(geom, spec)
        if errors:
            raise GeometryError("; ".join(errors))
        self.res = Result(levels=self.levels)
        self.lv = {lv.name: lv for lv in self.levels}
        self.kiva: dict[str, OS.FoundationKiva] = {}
        self.kiva_floors: dict[str, list] = {}
        self.party = _party_planes(geom)
        xs = {c for lv in self.levels for b in lv.blocks for c in (b[0], b[2])} | \
             {c for r in self.roofs for c in (r.rect[0], r.rect[2])}
        ys = {c for lv in self.levels for b in lv.blocks for c in (b[1], b[3])} | \
             {c for r in self.roofs for c in (r.rect[1], r.rect[3])}
        self.xs, self.ys = _merge_coords(xs), _merge_coords(ys)
        self.nx, self.ny = len(self.xs) - 1, len(self.ys) - 1
        self.cover: dict[str, set] = {}
        for lv in self.levels:
            self.cover[lv.name] = {(i, j) for i in range(self.nx) for j in range(self.ny)
                                   if _inside(lv.blocks, *self._center(i, j))}
        self.roof_cells = [{(i, j) for i in range(self.nx) for j in range(self.ny)
                            if _inside([r.rect], *self._center(i, j))} for r in self.roofs]

    def _on_party(self, axis: str, c: float) -> bool:
        """axis 'x' = wall plane of constant x."""
        return any(a == axis and abs(v - c) < 0.02 for a, v in self.party)

    def _center(self, i, j):
        return (self.xs[i] + self.xs[i + 1]) / 2, (self.ys[j] + self.ys[j + 1]) / 2

    # ------------------------------------------------------------ helpers
    def _space(self, name, role, conditioned, zone=None):
        sp = OS.Space(self.m)
        sp.setName(name)
        if zone is None:
            zone = OS.ThermalZone(self.m)
            zone.setName(name + " Zone")
            zone.additionalProperties().setFeature("osm_agent_role", role)
            zone.additionalProperties().setFeature("osm_agent_conditioned", conditioned)
            self.res.zones[name] = zone
            self.res.roles[name] = role
        sp.setThermalZone(zone)
        self.res.spaces[name] = sp
        return sp, zone

    def _surf(self, pts, space, outward, stype, name, category, cond):
        s = OS.Surface(openstudio.Point3dVector([openstudio.Point3d(*p) for p in pts]), self.m)
        n = s.outwardNormal()
        if n.x() * outward[0] + n.y() * outward[1] + n.z() * outward[2] < 0:
            s.setVertices(openstudio.reverse(s.vertices()))
        s.setSpace(space)
        s.setName(name)
        s.setSurfaceType(stype)
        s.additionalProperties().setFeature("osm_agent_category", category)
        self.res.surfaces.append((s, category, cond))
        return s

    def _pair(self, s1, s2):
        s1.setAdjacentSurface(s2)

    @staticmethod
    def _merge_cells(cells: dict) -> list[tuple[int, int, int, int, object]]:
        """Greedy merge of grid cells with equal keys into rectangles (i0, i1, j0, j1, key), exclusive ends."""
        runs = {}
        for (i, j), key in cells.items():
            runs.setdefault(j, []).append((i, key))
        strips = []
        for j in sorted(runs):
            row = sorted(runs[j], key=lambda t: t[0])
            start = None
            for k, (i, key) in enumerate(row):
                if start is None:
                    start, skey, prev = i, key, i
                elif i == prev + 1 and key == skey:
                    prev = i
                else:
                    strips.append([start, prev + 1, j, j + 1, skey])
                    start, skey, prev = i, key, i
                if k == len(row) - 1:
                    strips.append([start, prev + 1, j, j + 1, skey])
        out = []
        for s in strips:
            for o in out:
                if o[0] == s[0] and o[1] == s[1] and o[3] == s[2] and o[4] == s[4]:
                    o[3] = s[3]
                    break
            else:
                out.append(s)
        return [tuple(o) for o in out]

    def _rect(self, i0, i1, j0, j1, z):
        x0, x1, y0, y1 = self.xs[i0], self.xs[i1], self.ys[j0], self.ys[j1]
        return [(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)]

    def _kiva(self, lv: Level, idx: int = 0):
        # EnergyPlus allows one floor per Foundation:Kiva, so an L-shaped slab (two floor rectangles) gets two.
        key = (lv.name, idx)
        if key not in self.kiva:
            k = OS.FoundationKiva(self.m)
            k.setName(f"{lv.name} foundation {idx + 1} (Kiva)" if idx else f"{lv.name} foundation (Kiva)")
            k.setWallHeightAboveGrade(0.0)
            k.setWallDepthBelowSlab(0.2)
            self.kiva[key] = k
        return self.kiva[key]

    def _floor_index(self, name: str, cell) -> int:
        i, j = cell
        for n, (_, (i0, i1, j0, j1)) in enumerate(self.kiva_floors.get(name, [])):
            if i0 <= i < i1 and j0 <= j < j1:
                return n
        return 0

    def _ground(self, s, kiva):
        s.setAdjacentFoundation(kiva)
        s.setSunExposure("NoSun")
        s.setWindExposure("NoWind")

    def _covering(self, cell, z_lo, z_hi, exclude=None):
        for lv in self.levels:
            if lv.name != exclude and cell in self.cover[lv.name] and lv.z0 <= z_lo + TOL and lv.z1 >= z_hi - TOL:
                return lv
        return None

    # ------------------------------------------------------------ build
    def build(self) -> Result:
        attic_zone = None
        for lv in self.levels:
            self._space(lv.name, lv.role, lv.conditioned)
        self.attic_spaces = []
        for k, r in enumerate(self.roofs):
            if r.space == "attic" and r.type != "flat":
                name = "Attic" if sum(1 for o in self.roofs if o.space == "attic" and o.type != "flat") == 1 else f"Attic {k + 1}"
                sp, attic_zone = self._space(name, "attic", False, attic_zone)
                if len(self.attic_spaces) == 0:
                    self.res.zones.setdefault("Attic", attic_zone)
                    self.res.roles.setdefault("Attic", "attic")
                    attic_zone.setName("Attic Zone")
                    attic_zone.additionalProperties().setFeature("osm_agent_role", "attic")
                    attic_zone.additionalProperties().setFeature("osm_agent_conditioned", False)
                self.attic_spaces.append((k, sp))
            else:
                self.attic_spaces.append((k, None))
        self._horizontal()
        self._vertical()
        self._roofs()
        self._kiva_perimeters()
        self.res.north_axis = north_axis(self.spec)
        self.res.metrics["perimeters"] = {lv.name: round(self._perimeter(lv), 2) for lv in self.levels}
        return self.res

    def _horizontal(self):
        for lv in self.levels:
            sp = self.res.spaces[lv.name]
            floors, ceils = {}, {}
            for c in self.cover[lv.name]:
                below = next((b for b in self.levels if b is not lv and c in self.cover[b.name] and abs(b.z1 - lv.z0) < TOL), None)
                floors[c] = ("pair", below.name) if below else ("ground",) if lv.z0 <= SLAB_MAX_Z else ("exposed",)
                above = next((a for a in self.levels if a is not lv and c in self.cover[a.name] and abs(a.z0 - lv.z1) < TOL), None)
                if above:
                    continue
                rk = next((k for k, cells in enumerate(self.roof_cells) if c in cells and self.roofs[k].level == lv.name), None)
                if rk is None or self.roofs[rk].type == "flat":
                    ceils[c] = ("flat",)
                elif self.roofs[rk].space == "attic":
                    ceils[c] = ("attic", rk)
                # cathedral: the roof faces close the space (see _roofs)
            for n, (i0, i1, j0, j1, key) in enumerate(self._merge_cells(floors)):
                pts = self._rect(i0, i1, j0, j1, lv.z0)
                if key[0] == "pair":
                    b = self.lv[key[1]]
                    cat = self._h_category(b, lv)
                    s1 = self._surf(pts, sp, (0, 0, -1), "Floor", f"{lv.name} floor over {b.name} {n + 1}", cat, lv.conditioned)
                    s2 = self._surf(pts, self.res.spaces[b.name], (0, 0, 1), "RoofCeiling",
                                    f"{b.name} ceiling under {lv.name} {n + 1}", cat, b.conditioned)
                    self._pair(s1, s2)
                elif key[0] == "ground":
                    cat = "fnd_floor" if lv.role in FOUNDATION_ROLES else "garage_slab" if lv.role == "garage" else "slab"
                    s = self._surf(pts, sp, (0, 0, -1), "Floor", f"{lv.name} floor {n + 1}", cat, lv.conditioned)
                    floors_lv = self.kiva_floors.setdefault(lv.name, [])
                    self._ground(s, self._kiva(lv, len(floors_lv)))
                    floors_lv.append((s, (i0, i1, j0, j1)))
                else:
                    cat = "exposed_floor" if lv.conditioned else "garage_floor"
                    s = self._surf(pts, sp, (0, 0, -1), "Floor", f"{lv.name} exposed floor {n + 1}", cat, lv.conditioned)
                    s.setOutsideBoundaryCondition("Outdoors")
            for n, (i0, i1, j0, j1, key) in enumerate(self._merge_cells(ceils)):
                pts = self._rect(i0, i1, j0, j1, lv.z1)
                if key[0] == "attic":
                    k, asp = self.attic_spaces[key[1]]
                    cat = "ceiling_attic" if lv.conditioned else "garage_ceiling"
                    s1 = self._surf(pts, sp, (0, 0, 1), "RoofCeiling", f"{lv.name} ceiling to attic {n + 1}", cat, lv.conditioned)
                    s2 = self._surf(pts, asp, (0, 0, -1), "Floor", f"{asp.nameString()} floor {n + 1}", cat, False)
                    self._pair(s1, s2)
                else:
                    cat = "roof_insulated" if lv.conditioned else "garage_roof"
                    s = self._surf(pts, sp, (0, 0, 1), "RoofCeiling", f"{lv.name} flat roof {n + 1}", cat, lv.conditioned)
                    s.setOutsideBoundaryCondition("Outdoors")

    @staticmethod
    def _h_category(lower: Level, upper: Level) -> str:
        if lower.role in FOUNDATION_ROLES:
            return "fnd_floor_above"
        if lower.conditioned and upper.conditioned:
            return "interior_floor"
        if upper.conditioned and not lower.conditioned:
            return "floor_over_garage"
        return "garage_ceiling"

    def _vertical(self):
        segs: dict[tuple, list] = {}
        for axis in ("x", "y"):
            lines = self.xs if axis == "x" else self.ys
            n_along = self.ny if axis == "x" else self.nx
            for li in range(len(lines)):
                for t in range(n_along):
                    neg = (li - 1, t) if axis == "x" else (t, li - 1)
                    pos = (li, t) if axis == "x" else (t, li)
                    sides = {}
                    for side, cell in (("neg", neg), ("pos", pos)):
                        sides[side] = [lv for lv in self.levels if cell in self.cover[lv.name]]
                    if not sides["neg"] and not sides["pos"]:
                        continue
                    zs = {0.0}
                    for lv in sides["neg"] + sides["pos"]:
                        zs |= {lv.z0, lv.z1}
                        if lv.role in FOUNDATION_ROLES and lv.foundation and lv.foundation.header_height > 0.01:
                            zs.add(round(lv.z1 - lv.foundation.header_height, 3))
                    zs = _merge_coords(zs)
                    for side, other, cell_o in (("neg", "pos", pos), ("pos", "neg", neg)):
                        for lv in sides[side]:
                            for za, zb in zip(zs, zs[1:]):
                                if za < lv.z0 - TOL or zb > lv.z1 + TOL:
                                    continue
                                partner = next((o for o in sides[other] if o.z0 <= za + TOL and o.z1 >= zb - TOL), None)
                                if partner is not None and partner.name == lv.name:
                                    continue  # inside the same level
                                if partner is not None and side == "pos":
                                    continue  # pairs are created once, from the negative side
                                cat = self._v_category(lv, partner, za, zb)
                                key = (axis, li, side, lv.name, za, zb, cat, partner.name if partner else None)
                                segs.setdefault(key, []).append(t)
        for key, ts in segs.items():
            axis, li, side, name, za, zb, cat, partner = key
            ts.sort()
            runs, start, prev = [], ts[0], ts[0]
            for t in ts[1:]:
                if t == prev + 1:
                    prev = t
                else:
                    runs.append((start, prev + 1))
                    start = prev = t
            runs.append((start, prev + 1))
            along = self.ys if axis == "x" else self.xs
            c = (self.xs if axis == "x" else self.ys)[li]
            sign = 1 if side == "neg" else -1
            normal = (sign, 0) if axis == "x" else (0, sign)
            lv = self.lv[name]
            fidx = {}
            if cat == "fnd_wall_below" and partner is None and not self._on_party(axis, c):
                # split below-grade walls where the floor rectangle (and so the Kiva foundation) changes
                cell = (lambda t: (li - 1, t) if side == "neg" else (li, t)) if axis == "x" else \
                       (lambda t: (t, li - 1) if side == "neg" else (t, li))
                pieces = []
                for a, b in runs:
                    start = a
                    for t in range(a, b):
                        fidx[t] = self._floor_index(name, cell(t))
                        if t > a and fidx[t] != fidx[t - 1]:
                            pieces.append((start, t))
                            start = t
                    pieces.append((start, b))
                runs = pieces
            for a, b in runs:
                u0, u1 = along[a], along[b]
                p, q = ((c, u0), (c, u1)) if axis == "x" else ((u0, c), (u1, c))
                pts = [(p[0], p[1], zb), (p[0], p[1], za), (q[0], q[1], za), (q[0], q[1], zb)]
                out = (normal[0], normal[1], 0)
                if partner is None and self._on_party(axis, c):
                    cat = "party_wall"
                s = self._surf(pts, self.res.spaces[name], out, "Wall", f"{name} wall {cat}", cat, lv.conditioned)
                if partner:
                    o = self.lv[partner]
                    s2 = self._surf(pts, self.res.spaces[partner], (-out[0], -out[1], 0), "Wall",
                                    f"{partner} wall {cat}", cat, o.conditioned)
                    self._pair(s, s2)
                elif cat == "party_wall":
                    s.setOutsideBoundaryCondition("Adiabatic")
                elif cat == "fnd_wall_below":
                    self._ground(s, self._kiva(lv, fidx.get(a, 0)))
                else:
                    s.setOutsideBoundaryCondition("Outdoors")
                    if cat in ("ext_wall", "fnd_wall_above", "garage_wall"):
                        self.res.walls.append(Placed(s, name, cat, p, q, za, zb, normal))

    @staticmethod
    def _v_category(lv: Level, partner: Level | None, za: float, zb: float) -> str:
        if partner is None:
            if zb <= TOL:
                return "fnd_wall_below"
            if lv.role in FOUNDATION_ROLES:
                f = lv.foundation
                return "fnd_header" if f and f.header_height > 0.01 and za >= lv.z1 - f.header_height - TOL else "fnd_wall_above"
            return "ext_wall" if lv.conditioned else "garage_wall"
        if lv.role in FOUNDATION_ROLES and partner.role in FOUNDATION_ROLES:
            return "fnd_partition"
        if lv.conditioned != partner.conditioned:
            return "ext_wall"
        return "interior_wall"

    # ------------------------------------------------------------ roofs
    def _roofs(self):
        for k, r in enumerate(self.roofs):
            if r.type == "flat":
                continue
            lv = self.lv[r.level]
            _, asp = self.attic_spaces[k]
            space = asp if asp is not None else self.res.spaces[lv.name]
            cathedral = asp is None
            x0, y0, x1, y1 = r.rect
            faces = _roof_faces(r.rect, lv.z1, r.type, r.ridge, r.pitch)
            top = max(p[2] for f, _ in faces for p in f)
            cen = ((x0 + x1) / 2, (y0 + y1) / 2, lv.z1 + (top - lv.z1) / 3)
            for n, (pts, kind) in enumerate(faces):
                fx = sum(p[0] for p in pts) / len(pts) - cen[0]
                fy = sum(p[1] for p in pts) / len(pts) - cen[1]
                fz = sum(p[2] for p in pts) / len(pts) - cen[2]
                if kind == "slope":
                    cat = ("roof_insulated" if lv.conditioned else "garage_roof") if cathedral else "attic_deck"
                    s = self._surf(pts, space, (fx, fy, fz), "RoofCeiling", f"{space.nameString()} roof {n + 1}", cat,
                                   cathedral and lv.conditioned)
                else:
                    cat = ("ext_wall" if lv.conditioned else "garage_wall") if cathedral else "attic_gable"
                    s = self._surf(pts, space, (fx, fy, 0), "Wall", f"{space.nameString()} gable end {n + 1}", cat,
                                   cathedral and lv.conditioned)
                    xs_, ys_ = {round(p[0], 3) for p in pts}, {round(p[1], 3) for p in pts}
                    if self._abuts_other_roof(k, pts) or (len(xs_) == 1 and self._on_party("x", next(iter(xs_)))) \
                            or (len(ys_) == 1 and self._on_party("y", next(iter(ys_)))):
                        s.setOutsideBoundaryCondition("Adiabatic")
                        continue
                s.setOutsideBoundaryCondition("Outdoors")

    def _abuts_other_roof(self, k, pts) -> bool:
        xs, ys = {round(p[0], 3) for p in pts}, {round(p[1], 3) for p in pts}
        for o, r in enumerate(self.roofs):
            if o == k or r.type == "flat":
                continue
            ox0, oy0, ox1, oy1 = r.rect
            if len(xs) == 1:
                x = next(iter(xs))
                if (abs(x - ox0) < TOL or abs(x - ox1) < TOL) and min(max(ys), oy1) - max(min(ys), oy0) > 0.3:
                    return True
            elif len(ys) == 1:
                y = next(iter(ys))
                if (abs(y - oy0) < TOL or abs(y - oy1) < TOL) and min(max(xs), ox1) - max(min(xs), ox0) > 0.3:
                    return True
        return False

    def _perimeter(self, lv: Level) -> float:
        cells, tot = self.cover[lv.name], 0.0
        for (i, j) in cells:
            for (ni, nj), length in (((i - 1, j), self.ys[j + 1] - self.ys[j]), ((i + 1, j), self.ys[j + 1] - self.ys[j]),
                                     ((i, j - 1), self.xs[i + 1] - self.xs[i]), ((i, j + 1), self.xs[i + 1] - self.xs[i])):
                if (ni, nj) not in cells:
                    tot += length
        return tot

    def _kiva_perimeters(self):
        for name, floors in self.kiva_floors.items():
            lv = self.lv[name]
            z_probe = lv.z0 + 0.1
            exposed = 1.0
            f = lv.foundation
            level_walls = sum(self._kiva_wall_length(self._kiva(lv, n)) for n in range(len(floors)))
            if lv.role == "main" or lv.role == "garage":
                slab = next((x for x in self.spec.foundations if x.kind == "slab"), None)
                if slab and slab.perimeter > 0 and lv.role == "main":
                    exposed = min(1.0, slab.exposed_perimeter / slab.perimeter)
            elif f is not None and level_walls <= 0.01 and f.perimeter > 0:
                exposed = min(1.0, f.exposed_perimeter / f.perimeter)
            for n, (s, (i0, i1, j0, j1)) in enumerate(floors):
                e = 0.0
                for i in range(i0, i1):
                    for j in range(j0, j1):
                        for (ni, nj), length in (((i - 1, j), self.ys[j + 1] - self.ys[j]), ((i + 1, j), self.ys[j + 1] - self.ys[j]),
                                                 ((i, j - 1), self.xs[i + 1] - self.xs[i]), ((i, j + 1), self.xs[i + 1] - self.xs[i])):
                            if i0 <= ni < i1 and j0 <= nj < j1:
                                continue
                            if ni != i and self._on_party("x", self.xs[max(i, ni)]) or \
                                    nj != j and self._on_party("y", self.ys[max(j, nj)]):
                                continue
                            if not (0 <= ni < self.nx and 0 <= nj < self.ny) or self._covering((ni, nj), z_probe, z_probe) is None:
                                e += length
                # Kiva requires the walls on a foundation to be no longer than its exposed perimeter
                walls = self._kiva_wall_length(self._kiva(lv, n))
                e = max(e * exposed, walls)
                s.createSurfacePropertyExposedFoundationPerimeter("TotalExposedPerimeter", max(e, 0.1))

    def _kiva_wall_length(self, kiva) -> float:
        return sum(math.dist(*_plan_ends(s)) for s in self.m.getSurfaces()
                   if s.surfaceType() == "Wall" and s.adjacentFoundation().is_initialized()
                   and s.adjacentFoundation().get().handle() == kiva.handle())


def _plan_ends(s: OS.Surface):
    vs = [(v.x(), v.y()) for v in s.vertices()]
    best = max(((a, b) for a in vs for b in vs), key=lambda ab: math.dist(*ab))
    return best


def _roof_faces(rect, z0, typ, ridge, pitch):
    """Faces of a roof over a rectangle: [(points, 'slope'|'end')]. Local frame: u along the ridge."""
    x0, y0, x1, y1 = rect
    if ridge == "x":
        u0, u1, v0, v1 = x0, x1, y0, y1
        to = lambda u, v, z: (u, v, z)  # noqa: E731
    else:
        u0, u1, v0, v1 = y0, y1, x0, x1
        to = lambda u, v, z: (v, u, z)  # noqa: E731
    span = v1 - v0
    faces = []
    if typ == "shed":
        zr = z0 + pitch * span
        faces.append(([to(u0, v0, z0), to(u1, v0, z0), to(u1, v1, zr), to(u0, v1, zr)], "slope"))
        faces.append(([to(u0, v1, z0), to(u1, v1, z0), to(u1, v1, zr), to(u0, v1, zr)], "end"))
        faces.append(([to(u0, v0, z0), to(u0, v1, z0), to(u0, v1, zr)], "end"))
        faces.append(([to(u1, v0, z0), to(u1, v1, z0), to(u1, v1, zr)], "end"))
        return faces
    vm, zr = (v0 + v1) / 2, z0 + pitch * span / 2
    if typ == "gable":
        faces.append(([to(u0, v0, z0), to(u1, v0, z0), to(u1, vm, zr), to(u0, vm, zr)], "slope"))
        faces.append(([to(u0, v1, z0), to(u1, v1, z0), to(u1, vm, zr), to(u0, vm, zr)], "slope"))
        faces.append(([to(u0, v0, z0), to(u0, vm, zr), to(u0, v1, z0)], "end"))
        faces.append(([to(u1, v0, z0), to(u1, vm, zr), to(u1, v1, z0)], "end"))
        return faces
    # hip
    inset = min(span / 2, (u1 - u0) / 2)
    ra, rb = u0 + inset, u1 - inset
    if rb - ra < 0.01:
        um = (u0 + u1) / 2
        apex = to(um, vm, zr)
        faces.append(([to(u0, v0, z0), to(u1, v0, z0), apex], "slope"))
        faces.append(([to(u1, v1, z0), to(u0, v1, z0), apex], "slope"))
    else:
        faces.append(([to(u0, v0, z0), to(u1, v0, z0), to(rb, vm, zr), to(ra, vm, zr)], "slope"))
        faces.append(([to(u0, v1, z0), to(u1, v1, z0), to(rb, vm, zr), to(ra, vm, zr)], "slope"))
    faces.append(([to(u0, v0, z0), to(ra, vm, zr), to(u0, v1, z0)], "slope"))
    faces.append(([to(u1, v0, z0), to(rb, vm, zr), to(u1, v1, z0)], "slope"))
    return faces


# ---------------------------------------------------------------- constructions
def assign_constructions(m: OS.Model, spec: BuildingSpec, res: Result, ua_rsi) -> None:
    """`ua_rsi(ua, h2k_area, model_area, default, label)` returns the UA-preserving RSI (builder._ua_rsi)."""
    def area(*cats, cond=None):
        seen, tot = set(), 0.0
        for s, c, cd in res.surfaces:
            if c in cats and (cond is None or cd == cond):
                adj = s.adjacentSurface()
                key = min(str(s.handle()), str(adj.get().handle())) if adj.is_initialized() else str(s.handle())
                if key not in seen:
                    seen.add(key)
                    tot += s.grossArea()
        return tot

    ua_walls = sum(w.area / max(w.rsi, 0.1) for w in spec.walls)
    a_walls = area("ext_wall")
    rsi_wall = ua_rsi(ua_walls, sum(w.area for w in spec.walls), a_walls, 2.0, "walls")
    a_ef = area("exposed_floor", "floor_over_garage")
    ua_ef = sum(f.area / max(f.rsi, 0.1) for f in spec.exposed_floors)
    a_ef_h2k = sum(f.area for f in spec.exposed_floors)
    ua_roof = sum(c.area / max(c.rsi, 0.1) for c in spec.ceilings)
    a_roof_h2k = sum(c.area for c in spec.ceilings)
    if a_ef <= 0.5 and ua_ef > 0:
        ua_roof, a_roof_h2k = ua_roof + ua_ef, a_roof_h2k + a_ef_h2k
    rsi_roof = ua_rsi(ua_roof, a_roof_h2k, area("ceiling_attic", "roof_insulated"), 5.0, "ceilings")
    rsi_ef = ua_rsi(ua_ef, a_ef_h2k, a_ef, 4.0, "exposed floors") if (a_ef > 0.5 and ua_ef > 0) else 4.0
    C = {
        "ext_wall": env.opaque(m, "wall", rsi_wall, f"Ext wall (H2K UA-equivalent) RSI {rsi_wall:.2f}"),
        "roof_insulated": env.opaque(m, "roof", rsi_roof, f"Roof/ceiling (H2K UA-equivalent) RSI {rsi_roof:.2f}"),
        "exposed_floor": env.opaque(m, "exposed_floor", rsi_ef, f"Exposed floor RSI {rsi_ef:.2f}"),
        "garage_wall": env.opaque(m, "wall", 0.5, "Garage wall (uninsulated)"),
        "garage_roof": env.opaque(m, "roof", 0.4, "Garage roof (uninsulated)"),
        "garage_floor": env.opaque(m, "exposed_floor", 0.4, "Garage exposed floor (uninsulated)"),
        "attic_deck": env.opaque(m, "roof", 0.4, "Attic roof deck (uninsulated)"),
        "attic_gable": env.opaque(m, "wall", 0.5, "Attic gable end (uninsulated)"),
        "party_wall": env.opaque(m, "wall", 0.5, "Party wall (adiabatic)"),
    }
    C["ceiling_attic"] = C["roof_insulated"]
    C["floor_over_garage"] = C["exposed_floor"]
    c_floor, c_ceil = env.interior_floor(m)
    slab_f = next((f for f in spec.foundations if f.kind == "slab"), None)
    lv_by_name = {lv.name: lv for lv in res.levels}
    cache = {}

    def fnd_c(kind, f: Foundation | None):
        key = (kind, id(f))
        if key in cache:
            return cache[key]
        if kind == "fnd_floor":
            c = (env.opaque(m, "crawl_floor", env._r(env.SOIL), "Crawlspace floor (soil)") if f and f.kind == "crawlspace"
                 else env.opaque(m, "slab", (f.slab_rsi if f else 0) + env._r(env.SLAB),
                                 f"Basement slab RSI {(f.slab_rsi if f else 0):.2f} added"))
        elif kind in ("fnd_wall_below", "fnd_wall_above"):
            rsi = f.wall_rsi if f else 0.0
            c = env.opaque(m, "foundation_wall", rsi + env._r(env.CONC) + env._r(env.GYP), f"Foundation wall RSI {rsi:.2f} added")
        elif kind == "fnd_header":
            c = env.opaque(m, "wall", f.header_rsi if f else 1.0, f"Floor header RSI {(f.header_rsi if f else 1.0):.2f}")
        elif kind == "fnd_floor_above":
            rsi = f.floor_above_rsi if f else 0.5
            c = env.opaque(m, "exposed_floor", rsi, f"Floor above {(f.kind if f else 'foundation')} RSI {rsi:.2f}")
        elif kind == "slab":
            rsi = slab_f.slab_rsi if slab_f else 0.0
            c = env.opaque(m, "slab", rsi + env._r(env.SLAB), f"Slab on grade RSI {rsi:.2f} added")
        elif kind == "garage_slab":
            c = env.opaque(m, "slab", env._r(env.SLAB), "Garage slab (uninsulated)")
        cache[key] = c
        return c

    partition = None
    interior_wall = None
    done = set()
    for s, cat, cond in res.surfaces:
        if str(s.handle()) in done:
            continue
        sp = s.space().get().nameString()
        lv = lv_by_name.get(sp)
        adj = s.adjacentSurface()
        other = adj.get() if adj.is_initialized() else None
        if cat in C:
            c = C[cat]
            if other is not None:
                # the conditioned side carries the construction; the other side its reverse
                inside, outside = (s, other) if cond else (other, s)
                inside.setConstruction(c)
                outside.setConstruction(c.reverseConstruction())
                done |= {str(s.handle()), str(other.handle())}
                continue
            s.setConstruction(c)
        elif cat == "interior_floor" or cat == "garage_ceiling":
            fl, ce = (s, other) if s.surfaceType() == "Floor" else (other, s)
            fl.setConstruction(c_floor)
            if ce is not None:
                ce.setConstruction(c_ceil)
        elif cat == "fnd_floor_above":
            f = None
            for x in (s, other):
                if x is not None and lv_by_name.get(x.space().get().nameString()) and \
                        lv_by_name[x.space().get().nameString()].role in FOUNDATION_ROLES:
                    f = lv_by_name[x.space().get().nameString()].foundation
            c = fnd_c(cat, f)
            fl, ce = (s, other) if s.surfaceType() == "Floor" else (other, s)
            ce.setConstruction(c)
            fl.setConstruction(c.reverseConstruction())
        elif cat == "fnd_partition":
            if partition is None:
                partition = OS.Construction(m)
                partition.setName("Foundation partition (concrete)")
                partition.setLayers(OS.MaterialVector([env._material(m, "Concrete foundation wall 8in", env.CONC)]))
            s.setConstruction(partition)
            if other is not None:
                other.setConstruction(partition)
        elif cat == "interior_wall":
            if interior_wall is None:
                interior_wall = OS.Construction(m)
                interior_wall.setName("Interior wall (gypsum on studs)")
                air = OS.MasslessOpaqueMaterial(m, "MediumRough", 0.15)
                air.setName("Interior wall cavity")
                g = env._material(m, "Gypsum 1/2in", env.GYP)
                interior_wall.setLayers(OS.MaterialVector([g, air, g]))
            s.setConstruction(interior_wall)
            if other is not None:
                other.setConstruction(interior_wall)
        else:
            s.setConstruction(fnd_c(cat, lv.foundation if lv else None))
        done.add(str(s.handle()))
        if other is not None:
            done.add(str(other.handle()))


# ---------------------------------------------------------------- openings
def place_openings(m: OS.Model, spec: BuildingSpec, res: Result, geom: dict) -> dict:
    na = res.north_axis
    levels = {lv.name: lv for lv in res.levels}
    o_map = {str(k): str(v) for k, v in (geom.get("openings") or {}).items()}
    w_map = {str(k): str(v) for k, v in (geom.get("walls") or {}).items()}
    fnd_levels = [lv.name for lv in res.levels if lv.role in FOUNDATION_ROLES]
    storeys = [lv.name for lv in res.levels if lv.role in STOREY_ROLES]
    main = next((lv.name for lv in res.levels if lv.role == "main"), storeys[0])
    hosts = [w for w in res.walls if w.category in ("ext_wall", "fnd_wall_above") and w.zb - w.za >= 0.35]
    c_door: dict = {}
    placed = {"window": 0.0, "door": 0.0}
    dropped: list[str] = []

    def az_of(w: Placed):
        return (math.degrees(math.atan2(w.normal[0], w.normal[1])) + na) % 360

    front = (180 + na) % 360
    n_doors = 0
    for o in sorted(spec.openings, key=lambda o: -o.width * o.height):
        lvl = o_map.get(o.h2k_id) or w_map.get(o.parent)
        if lvl not in levels:
            if o.level == "foundation":
                lvl = None
                cand_levels = fnd_levels or storeys
            else:
                cand_levels = [main] if o.kind == "door" else storeys
        else:
            cand_levels = [lvl]
        for k in range(o.count):
            target = o.azimuth
            if o.kind == "door" and target is None:
                # H2K doors carry no orientation: front door first, then back, then the sides
                target = (front + (0, 180, 90, 270)[n_doors % 4]) % 360
                n_doors += 1
            done = False
            tries = [(cand_levels, t) for t in (46.0, 91.0, 181.0)] + [(storeys + fnd_levels, t) for t in (46.0, 181.0)]
            for lv_names, tol in tries:
                cands = [w for w in hosts if w.level in lv_names and
                         (target is None or _ang(az_of(w), target) <= tol)]
                cands.sort(key=lambda w: (_ang(az_of(w), target) if target is not None else 0,
                                          sum(s["o"].kind == "door" for s in w.slots) if o.kind == "door" else 0,
                                          -(math.dist(w.p, w.q) - w.used)))
                for w in cands:
                    if _fit(w, o, k, o.width, o.height):
                        done = True
                        break
                if done:
                    break
            if not done:
                dropped.append(f"{o.kind} {o.h2k_id} ({o.width:.2f}x{o.height:.2f} m)")
    for w in hosts:
        for kind, area, failed in _layout(m, w, c_door, az_of(w), res.walls):
            placed[kind] += area
            if failed:
                dropped.append(failed)
    want = {k: sum(o.area for o in spec.openings if o.kind == k) for k in ("window", "door")}
    if dropped:
        res.warnings.append(f"{len(dropped)} openings did not fit on the modelled walls: " + ", ".join(dropped[:8]))
    res.notes.append(f"Windows {placed['window']:.1f} m2 placed vs {want['window']:.1f} m2 in H2K; doors {placed['door']:.1f} m2")
    return {"window_area_placed": round(placed["window"], 1), "window_area_h2k": round(want["window"], 1),
            "door_area_placed": round(placed["door"], 1), "openings_dropped": dropped}


def _fit(w: Placed, o: Opening, k, width, height) -> bool:
    """Reserve room for one opening on wall w; geometry is created later by _layout."""
    length = math.dist(w.p, w.q)
    span = w.zb - w.za
    gap = 0.15
    if o.kind == "door":
        h = min(height, span - 0.05)
        sill = 0.0
        if w.za < -TOL or h < 1.5:
            return False
    else:
        h = min(height, span - 0.2)
        if h < 0.2:
            return False
        head = min(2.1, span - 0.1) if w.category == "ext_wall" else span - 0.1
        sill = max(0.1, head - h)
    width = o.width * o.height / h if h < height else width
    if w.used + width + gap > length:
        return False
    w.used += width + gap
    w.slots.append({"o": o, "k": k, "width": width, "h": h, "sill": sill})
    return True


MAX_OVERHANG = 1.2  # m; deeper H2K entries are porch roofs/carports or data errors, not window eaves


def add_overhang(ss: OS.SubSurface, depth: float, header: float, z_top: float | None = None) -> None:
    """HOT2000 overhang: `depth` projection at `header` m above the window head (usually the roof eave).
    `z_top` = top of the modelled facade above the window: the overhang is never placed above it (H2K header
    heights refer to the real house and would otherwise leave shades floating over the roof).
    Skipped when too high/shallow to shade the window (projection factor < 0.1)."""
    depth = min(depth, MAX_OVERHANG)
    zs = [p.z() for p in ss.vertices()]
    head = max(zs)
    header = max(header, 0.1)
    if z_top is not None:
        header = max(0.1, min(header, z_top - head))
    if depth <= 0.05 or depth / (header + head - min(zs)) < 0.1:
        return
    sh = ss.addOverhang(depth, 0.1)
    if sh.is_initialized() and header > 0.1:
        sh = sh.get()
        sh.setVertices(openstudio.Point3dVector([openstudio.Point3d(p.x(), p.y(), p.z() + header - 0.1)
                                                 for p in sh.vertices()]))


def _facade_top(w: Placed, x: float, y: float, walls: list) -> float:
    """Top of the stack of coplanar exterior walls above plan point (x, y) on wall w (the eave line there)."""
    nx, ny = w.normal
    top = w.zb
    for _ in range(6):
        nxt = None
        for o in walls:
            if o.normal[0] * nx + o.normal[1] * ny < 0.99 or abs((o.p[0] - w.p[0]) * nx + (o.p[1] - w.p[1]) * ny) > 0.05:
                continue
            ln = math.dist(o.p, o.q)
            t = ((x - o.p[0]) * (o.q[0] - o.p[0]) + (y - o.p[1]) * (o.q[1] - o.p[1])) / ln if ln > 0 else -1
            if -0.01 <= t <= ln + 0.01 and abs(o.za - top) < 0.05 and o.zb > top + 0.01:
                nxt = max(nxt or 0.0, o.zb)
        if nxt is None:
            break
        top = nxt
    return top


def _layout(m, w: Placed, c_door, az, walls: list | None = None) -> list[tuple[str, float, str | None]]:
    """Spread the wall's openings evenly along it (doors in the middle of the sequence)."""
    if not w.slots:
        return []
    length = math.dist(w.p, w.q)
    wins = [s for s in w.slots if s["o"].kind != "door"]
    doors = [s for s in w.slots if s["o"].kind == "door"]
    mid = len(wins) // 2
    slots = wins[:mid] + doors + wins[mid:]
    space = (length - sum(s["width"] for s in slots)) / (len(slots) + 1)
    ux, uy = (w.q[0] - w.p[0]) / length, (w.q[1] - w.p[1]) / length
    out = []
    s0 = space
    for slot in slots:
        o, k, width, h, sill = slot["o"], slot["k"], slot["width"], slot["h"], slot["sill"]
        a = (w.p[0] + ux * s0, w.p[1] + uy * s0)
        b = (w.p[0] + ux * (s0 + width), w.p[1] + uy * (s0 + width))
        s0 += width + space
        z0, z1 = w.za + sill, w.za + sill + h
        pts = [(a[0], a[1], z1), (a[0], a[1], z0), (b[0], b[1], z0), (b[0], b[1], z1)]
        ss = OS.SubSurface(openstudio.Point3dVector([openstudio.Point3d(*p) for p in pts]), m)
        n = ss.outwardNormal()
        if n.x() * w.normal[0] + n.y() * w.normal[1] < 0:
            ss.setVertices(openstudio.reverse(ss.vertices()))
        if not ss.setSurface(w.surface):
            ss.remove()
            out.append((o.kind, 0.0, f"{o.kind} {o.h2k_id} ({o.width:.2f}x{o.height:.2f} m)"))
            continue
        if o.kind == "door":
            ss.setSubSurfaceType("Door")
            rsi = round(1 / o.u, 3)
            if rsi not in c_door:
                c_door[rsi] = env.opaque(m, "door", rsi, f"Ext door RSI {rsi:.2f}")
            ss.setConstruction(c_door[rsi])
            ss.setName(f"Door {o.h2k_id} {round(az):03d}deg")
        else:
            ss.setSubSurfaceType("FixedWindow")
            ss.setConstruction(env.glazing(m, o.u, o.shgc))
            ss.setName(f"Window {o.h2k_id}-{k + 1} {round(az):03d}deg U{o.u:.2f}")
            add_overhang(ss, o.overhang, o.header,
                         _facade_top(w, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2, walls or [w]))
        out.append((o.kind, o.width * o.height, None))
    return out


# ---------------------------------------------------------------- metrics for the agent
def metrics(spec: BuildingSpec, res: Result, opening_stats: dict) -> dict:
    def cat_area(*cats):
        seen, tot = set(), 0.0
        for s, c, _ in res.surfaces:
            if c in cats:
                adj = s.adjacentSurface()
                key = min(str(s.handle()), str(adj.get().handle())) if adj.is_initialized() else str(s.handle())
                if key not in seen:
                    seen.add(key)
                    tot += s.grossArea()
        return tot

    def rel(model, h2k):
        return round((model - h2k) / h2k * 100, 1) if h2k > 0.5 else None

    sp = res.spaces
    by_role = {}
    for lv in res.levels:
        by_role.setdefault(lv.role, []).append(lv)
    hfa_above = sum(sp[lv.name].floorArea() for lv in res.levels if lv.role in STOREY_ROLES)
    hfa_below = sum(sp[lv.name].floorArea() for lv in res.levels if lv.role in ("basement", "walkout") and lv.conditioned)
    vol = sum(sp[lv.name].volume() for lv in res.levels if lv.conditioned)
    h2k_wall_area = sum(w.area for w in spec.walls if w.kind == "wall")
    h2k_garage_wall = sum(w.area for w in spec.walls if w.kind == "wall" and w.adjacent)
    garage_walls = 0.0
    for s, c, cond in res.surfaces:
        if c == "ext_wall" and cond and s.adjacentSurface().is_initialized():
            garage_walls += s.grossArea()
    out = {
        "conditioned_floor_area_above_grade": {"model": round(hfa_above, 1), "h2k": round(spec.hfa_above, 1),
                                               "diff_pct": rel(hfa_above, spec.hfa_above)},
        "conditioned_floor_area_below_grade": {"model": round(hfa_below, 1), "h2k": round(spec.hfa_below, 1),
                                               "diff_pct": rel(hfa_below, spec.hfa_below)},
        "conditioned_volume": {"model": round(vol, 1), "h2k": round(spec.volume, 1), "diff_pct": rel(vol, spec.volume)},
        "above_grade_wall_area_incl_garage_walls": {"model": round(cat_area("ext_wall"), 1), "h2k": round(h2k_wall_area, 1),
                                                    "diff_pct": rel(cat_area("ext_wall"), h2k_wall_area)},
        "wall_area_to_garage": {"model": round(garage_walls, 1), "h2k": round(h2k_garage_wall, 1)},
        "insulated_ceiling_roof_area": {"model": round(cat_area("ceiling_attic", "roof_insulated"), 1),
                                        "h2k": round(sum(c.area for c in spec.ceilings), 1),
                                        "diff_pct": rel(cat_area("ceiling_attic", "roof_insulated"), sum(c.area for c in spec.ceilings))},
        "exposed_floor_area": {"model": round(cat_area("exposed_floor", "floor_over_garage"), 1),
                               "h2k": round(sum(f.area for f in spec.exposed_floors), 1)},
        "party_wall_area_adiabatic": round(cat_area("party_wall"), 1),
        "levels": [],
    }
    for lv in res.levels:
        s = sp[lv.name]
        d = {"name": lv.name, "role": lv.role, "conditioned": lv.conditioned, "z0": lv.z0, "z1": round(lv.z1, 3),
             "floor_area": round(s.floorArea(), 1), "footprint_perimeter": res.metrics["perimeters"][lv.name]}
        f = lv.foundation
        if f is not None:
            d["h2k_foundation"] = {"kind": f.kind, "area": round(f.area, 1), "perimeter": round(f.perimeter, 1),
                                   "depth_below_grade": round(f.depth, 2), "wall_height": round(f.wall_height, 2)}
        out["levels"].append(d)
    out.update(opening_stats)
    fa_keys = () if spec.hfa_estimated else ("conditioned_floor_area_above_grade", "conditioned_floor_area_below_grade")
    if spec.hfa_estimated:
        out["floor_areas_estimated"] = True
    checks = [out[k]["diff_pct"] for k in fa_keys + ("conditioned_volume", "above_grade_wall_area_incl_garage_walls",
                                           "insulated_ceiling_roof_area") if out[k]["diff_pct"] is not None]
    out["max_abs_diff_pct"] = max((abs(c) for c in checks), default=0.0)
    out["warnings"] = list(res.warnings)
    return out


def build(m: OS.Model, spec: BuildingSpec, geom: dict, ua_rsi) -> tuple[Result, dict]:
    ms = Massing(m, spec, geom)
    res = ms.build()
    assign_constructions(m, spec, res, ua_rsi)
    stats = place_openings(m, spec, res, geom)
    return res, metrics(spec, res, stats)


def evaluate(spec: BuildingSpec, geom: dict) -> dict:
    """Build the geometry in a scratch model and report how well it reproduces the H2K quantities."""
    try:
        _, met = build(OS.Model(), spec, geom, lambda ua, a, ma, d, label: (a / ua) if ua > 0 and a > 0 else d)
        return {"ok": True, **met}
    except GeometryError as e:
        return {"ok": False, "errors": str(e).split("; ")}


# ---------------------------------------------------------------- rule-based baseline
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


def box_spec(spec: BuildingSpec) -> dict:
    """Equivalent-rectangle GeometrySpec (the fallback, and the agent's starting point)."""
    fnds = spec.foundations
    area = sum(f.area for f in fnds) or (spec.hfa_above or 100.0)
    perim = fnds[0].perimeter if len(fnds) == 1 else max((w.perimeter for w in spec.walls if w.kind == "wall"), default=0.0)
    if perim <= 0:
        perim = 4 * math.sqrt(area)
    L, W = _solve_rectangle(area, perim)
    n = max(1, min(3, round(spec.hfa_above / area))) if spec.hfa_above > 0 else 1
    wall_area = sum(w.area for w in spec.walls if w.kind == "wall")
    h = min(3.5, max(2.2, wall_area / (2 * (L + W)) / n)) if wall_area > 0 else 2.5
    z_mf = max([f.wall_height - f.depth + f.header_height for f in fnds if f.kind != "slab"] + [0.0])
    levels, x = [], 0.0
    count: dict[str, int] = {}
    for k, f in enumerate(fnds):
        dx = L * f.area / area
        if f.kind != "slab" and dx >= 0.5:  # slivers (tiny crawlspaces...) are left as slab-on-grade
            count[f.kind] = count.get(f.kind, 0) + 1
            name = {"basement": "Basement", "walkout": "Walkout Basement", "crawlspace": "Crawlspace"}[f.kind]
            levels.append({"name": name + (f" {count[f.kind]}" if count[f.kind] > 1 else ""), "role": f.kind,
                           "z0": round(-f.depth, 3), "height": round(z_mf + f.depth, 3), "foundation": k,
                           "blocks": [{"x0": round(x, 3), "y0": 0, "x1": round(x + dx, 3), "y1": round(W, 3)}]})
        x += dx
    names = ["Main Floor", "Second Floor", "Third Floor"]
    for k in range(n):
        levels.append({"name": names[k], "role": "main" if k == 0 else f"storey{k + 1}", "z0": round(z_mf + k * h, 3),
                       "height": round(h, 3), "blocks": [{"x0": 0, "y0": 0, "x1": round(L, 3), "y1": round(W, 3)}]})
    attic = [c for c in spec.ceilings if "attic" in c.ceiling_type.lower() or "gable" in c.ceiling_type.lower()
             or "hip" in c.ceiling_type.lower() or "scissor" in c.ceiling_type.lower()]
    cath = [c for c in spec.ceilings if "cathedral" in c.ceiling_type.lower()]
    main_c = max(spec.ceilings, key=lambda c: c.area, default=None)
    pitch = (main_c.slope if main_c and main_c.slope > 0 else 0.33)
    roof = {"level": names[n - 1], "x0": 0, "y0": 0, "x1": round(L, 3), "y1": round(W, 3), "ridge": "x", "pitch": round(pitch, 3)}
    if attic or not spec.ceilings:
        roof.update(type="hip" if main_c and "hip" in main_c.ceiling_type.lower() else "gable", space="attic")
    elif cath:
        roof.update(type="gable", space="cathedral")
    else:
        roof.update(type="flat", space="attic")
    return {"levels": levels, "roofs": [roof], "rationale": "rule-based equivalent rectangle (no plan coordinates in H2K)"}
