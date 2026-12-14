"""Results dashboard data: KPIs, systems, envelope, monthly/hourly series and a printable HTML report."""

from __future__ import annotations

import html
import io
import json
import sqlite3
import time
from pathlib import Path

import openstudio

from . import envelope as env
from . import project_store as store

OS = openstudio.model
GJ_TO_KWH = 277.7778
_COMPASS8 = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
_FUEL_COLS = {"Electricity": "Electricity", "Natural Gas": "Natural gas", "Propane": "Propane",
              "Fuel Oil No 2": "Fuel oil", "District Heating Water": "District heating", "Other Fuel 1": "Other"}


def _r(x, n=1):
    return None if x is None else round(float(x), n)


def _opt(o):
    if isinstance(o, (int, float, str)):
        return o
    return o.get() if hasattr(o, "is_initialized") and o.is_initialized() else None


_FUEL_NAMES = {"NaturalGas": "Natural gas", "FuelOilNo2": "Fuel oil", "FuelOil#2": "Fuel oil", "Propane": "Propane",
               "Electricity": "Electricity", "OtherFuel1": "Wood / other"}


def _fuel(f) -> str | None:
    return None if f is None else _FUEL_NAMES.get(str(f).replace(" ", ""), str(f))


def _feat(o, key, kind="string"):
    ap = o.additionalProperties()
    if not ap.hasFeature(key):
        return None
    v = ap.getFeatureAsBoolean(key) if kind == "bool" else ap.getFeatureAsString(key)
    return v.get() if v.is_initialized() else None


def _conditioned(z) -> bool:
    return bool(z and _feat(z, "osm_agent_conditioned", "bool"))


def run_path(pid: str, last: dict | None) -> Path | None:
    if not last or not last.get("run"):
        return None
    p = store.project_dir(pid) / "runs" / str(last["run"])
    return p if p.exists() else None


# ===================================================================== systems
def _sizes(sql: Path | None) -> dict:
    """Autosized values from the run: {(COMPONENT NAME): {description: (value, units)}}."""
    out: dict = {}
    if not sql or not sql.exists():
        return out
    with sqlite3.connect(str(sql)) as con:
        try:
            rows = con.execute("SELECT CompName, Description, Value, Units FROM ComponentSizes").fetchall()
        except sqlite3.Error:
            return out
    for name, desc, val, units in rows:
        out.setdefault(str(name).upper(), {})[str(desc)] = (val, units)
    return out


def _capacity_kw(o, sizes, *getters) -> float | None:
    for g in getters:
        if hasattr(o, g):
            v = _opt(getattr(o, g)())
            if isinstance(v, float) and v > 0:
                return _r(v / 1000, 2)
    for desc, (val, units) in sizes.get(o.nameString().upper(), {}).items():
        d = desc.lower()
        if "capacity" in d and units == "W" and val:
            return _r(val / 1000, 2)
    return None


def _flow_ls(o, sizes, *getters) -> float | None:
    for g in getters:
        if hasattr(o, g):
            v = _opt(getattr(o, g)())
            if isinstance(v, float) and v > 0:
                return _r(v * 1000, 0)
    for desc, (val, units) in sizes.get(o.nameString().upper(), {}).items():
        if "flow rate" in desc.lower() and units == "m3/s" and val:
            return _r(val * 1000, 0)
    return None


def systems(m: OS.Model, sizes: dict | None = None) -> list[dict]:
    """Readable rows: role, equipment, fuel, capacity_kw, efficiency, serves."""
    sizes = sizes or {}
    rows: list[dict] = []

    def add(role, equip, o, fuel=None, cap=None, eff=None, serves=None, extra=None):
        rows.append({"role": role, "equipment": equip, "name": o.nameString(), "fuel": fuel, "capacity_kw": cap,
                     "efficiency": eff, "serves": serves or [], **({"detail": extra} if extra else {})})

    def coil(o, serves, role_hint):
        t = o.iddObjectType().valueName()
        if t == "OS_Coil_Heating_Gas":
            c = o.to_CoilHeatingGas().get()
            fuel = _fuel(c.fuelType())
            add(role_hint, f"Furnace ({fuel.lower()})", c, fuel, _capacity_kw(c, sizes, "nominalCapacity"),
                f"{c.gasBurnerEfficiency() * 100:.0f}% AFUE", serves)
        elif t == "OS_Coil_Heating_Electric":
            c = o.to_CoilHeatingElectric().get()
            add(role_hint, "Electric resistance coil", c, "Electricity", _capacity_kw(c, sizes, "nominalCapacity"),
                f"{c.efficiency() * 100:.0f}%", serves)
        elif t == "OS_Coil_Heating_DX_SingleSpeed":
            c = o.to_CoilHeatingDXSingleSpeed().get()
            cut = c.minimumOutdoorDryBulbTemperatureforCompressorOperation()
            add("Space heating", "Air-source heat pump (heating)", c, "Electricity",
                _capacity_kw(c, sizes, "ratedTotalHeatingCapacity"), f"COP {c.ratedCOP():.2f}", serves,
                f"compressor cut-off {cut:.0f} °C")
        elif t == "OS_Coil_Cooling_DX_SingleSpeed":
            c = o.to_CoilCoolingDXSingleSpeed().get()
            cop = _opt(c.ratedCOP())
            add("Space cooling", "DX air conditioner / heat pump (cooling)", c, "Electricity",
                _capacity_kw(c, sizes, "ratedTotalCoolingCapacity"),
                f"COP {cop:.2f}" if cop else None, serves)
        elif t == "OS_Coil_Heating_Water":
            add(role_hint, "Hot-water heating coil", o, None, _capacity_kw(o, sizes), None, serves)
        else:
            add(role_hint, t.replace("OS_", "").replace("_", " "), o, None, _capacity_kw(o, sizes), None, serves)

    for loop in m.getAirLoopHVACs():
        serves = [z.nameString() for z in loop.thermalZones()]
        for comp in loop.supplyComponents():
            us = comp.to_AirLoopHVACUnitarySystem()
            if not us.is_initialized():
                continue
            us = us.get()
            if _opt(us.heatingCoil()):
                coil(us.heatingCoil().get(), serves, "Space heating")
            if _opt(us.coolingCoil()):
                coil(us.coolingCoil().get(), serves, "Space cooling")
            if _opt(us.supplementalHeatingCoil()):
                coil(us.supplementalHeatingCoil().get(), serves, "Backup heating")
            fan = _opt(us.supplyFan())
            if fan:
                f = fan.to_FanOnOff()
                f = f.get() if f.is_initialized() else fan
                eff = f"{f.fanTotalEfficiency() * 100:.0f}% total eff." if hasattr(f, "fanTotalEfficiency") else None
                add("Air distribution", "Forced-air ductwork + supply fan", f, "Electricity", None, eff, serves,
                    f"{_flow_ls(f, sizes, 'maximumFlowRate') or 'autosized'} L/s")
    for pl in m.getPlantLoops():
        served = set()
        for c in pl.demandComponents():
            zh = c.to_ZoneHVACComponent()
            for z in ([_opt(zh.get().thermalZone())] if zh.is_initialized() else []):
                if z:
                    served.add(z.nameString())
            sc = c.to_StraightComponent()
            if sc.is_initialized() and _opt(sc.get().containingZoneHVACComponent()):
                z = _opt(sc.get().containingZoneHVACComponent().get().thermalZone())
                if z:
                    served.add(z.nameString())
        for c in pl.supplyComponents():
            b = c.to_BoilerHotWater()
            if b.is_initialized():
                b = b.get()
                add("Space heating", "Hot-water boiler", b, _fuel(b.fuelType()), _capacity_kw(b, sizes, "nominalCapacity"),
                    f"{b.nominalThermalEfficiency() * 100:.0f}%", sorted(served), "hydronic baseboards")
    for z in sorted(m.getThermalZones(), key=lambda z: z.nameString()):
        for e in z.equipment():
            t = e.iddObjectType().valueName()
            if t == "OS_ZoneHVAC_Baseboard_Convective_Electric":
                b = e.to_ZoneHVACBaseboardConvectiveElectric().get()
                add("Space heating", "Electric baseboard", b, "Electricity", _capacity_kw(b, sizes, "nominalCapacity"),
                    f"{b.efficiency() * 100:.0f}%", [z.nameString()])
            elif t == "OS_ZoneHVAC_EnergyRecoveryVentilator":
                v = e.to_ZoneHVACEnergyRecoveryVentilator().get()
                hx = v.heatExchanger().to_HeatExchangerAirToAirSensibleAndLatent()
                eff = f"{hx.get().sensibleEffectivenessat100HeatingAirFlow() * 100:.0f}% sensible recovery" if hx.is_initialized() else None
                add("Ventilation", "Heat-recovery ventilator (HRV)", v, "Electricity", None, eff, [z.nameString()],
                    f"{_flow_ls(v, sizes, 'supplyAirFlowRate') or 'autosized'} L/s balanced")
        if z.useIdealAirLoads():
            add("Space heating", "Ideal loads (placeholder)", z, None, None, None, [z.nameString()])
    for v in m.getZoneVentilationDesignFlowRates():
        z = _opt(v.thermalZone()) if hasattr(v, "thermalZone") else None
        add("Ventilation", f"{v.ventilationType()} fan ventilation", v, "Electricity", None, None,
            [z.nameString()] if z else [], f"{(_opt(v.designFlowRate()) or 0) * 1000:.0f} L/s, {v.fanTotalEfficiency() * 100:.0f}% fan eff.")
    for w in m.getWaterHeaterMixeds():
        cap = _capacity_kw(w, sizes, "heaterMaximumCapacity")
        vol = _opt(w.tankVolume())
        eff = _opt(w.heaterThermalEfficiency())
        hp = bool(eff and eff > 1.0)  # heat pump water heaters are modelled with their COP as efficiency
        add("Domestic hot water", "Heat pump water heater" if hp else "Storage water heater", w, _fuel(w.heaterFuelType()),
            cap, (f"COP {eff:.1f}" if hp else f"{eff * 100:.0f}% thermal") if eff else None, [],
            f"{vol * 1000:.0f} L tank" if vol else None)
    return rows


# ===================================================================== envelope
def envelope(m: OS.Model) -> dict:
    """Thermal-boundary areas by component (incl. attic ceilings and walls to garages), windows by orientation."""
    north = m.getBuilding().northAxis()
    comps: dict[str, dict] = {}
    wall_gross = 0.0
    for s in m.getSurfaces():
        sp = _opt(s.space())
        z = _opt(sp.thermalZone()) if sp else None
        if not _conditioned(z):
            continue
        bc = s.outsideBoundaryCondition()
        if bc == "Surface":
            adj = _opt(s.adjacentSurface())
            asp = _opt(adj.space()) if adj else None
            if _conditioned(_opt(asp.thermalZone()) if asp else None):
                continue
        c = _opt(s.construction())
        comp = (_feat(c, "osm_agent_component") if c else None) or _feat(s, "osm_agent_category") or s.surfaceType().lower()
        if bc == "Adiabatic":
            comp = "party_wall"
        elif bc == "Surface":
            comp = {"Wall": "wall to unconditioned space", "RoofCeiling": "ceiling below attic",
                    "Floor": "floor over unconditioned space"}.get(s.surfaceType(), comp)
        ground = bc in ("Foundation", "Ground")
        if bc == "Outdoors" and comp in ("foundation_wall", "slab", "crawl_floor"):
            comp += " (above grade)"
        e = comps.setdefault(comp, {"component": comp.replace("_", " "), "area_m2": 0.0, "_ua": 0.0, "_rsi_area": 0.0,
                                    "boundary": {"Outdoors": "outdoors", "Foundation": "ground (Kiva)", "Ground": "ground",
                                                 "Adiabatic": "adjacent unit (adiabatic)"}.get(bc, "unconditioned zone")})
        a = s.netArea()
        nominal = c.additionalProperties().getFeatureAsDouble("osm_agent_rsi") if c else None
        rsi = (nominal.get() if nominal is not None and nominal.is_initialized() else None) or \
            (env.construction_rsi(c) if c else None) or 0
        e["area_m2"] += a
        if bc == "Adiabatic":
            continue
        if ground:
            e["_rsi_area"] += a
            e["_ground_r"] = e.get("_ground_r", 0) + a * rsi
            continue
        if rsi > 0:
            e["_ua"] += a / rsi
            e["_rsi_area"] += a
        if s.surfaceType() == "Wall" and bc == "Outdoors":
            wall_gross += s.grossArea()
    out_c = []
    for e in sorted(comps.values(), key=lambda d: -d["area_m2"]):
        ua = e.pop("_ua")
        ra = e.pop("_rsi_area")
        gr = e.pop("_ground_r", None)
        if gr is not None:  # ground contact: heat flow is solved by Kiva, so only the construction RSI is shown
            e["rsi"] = _r(gr / ra, 2) if ra else None
            e["u_w_m2k"] = e["ua_w_k"] = None
        else:
            e["u_w_m2k"] = _r(ua / ra, 3) if ra and ua else None
            e["rsi"] = _r(ra / ua, 2) if ua else None
            e["ua_w_k"] = _r(ua, 1) if ua else None
        e["area_m2"] = _r(e["area_m2"], 1)
        out_c.append(e)
    win: dict[str, dict] = {}
    doors = {"count": 0, "area_m2": 0.0}
    for ss in m.getSubSurfaces():
        t = ss.subSurfaceType()
        if "Door" in t and "Glass" not in t:
            doors["count"] += 1
            doors["area_m2"] = _r(doors["area_m2"] + ss.grossArea(), 1)
            continue
        az = (openstudio.radToDeg(ss.azimuth()) + north) % 360
        o = "Roof" if ss.tilt() < 0.5 else _COMPASS8[int(((az + 22.5) % 360) // 45)]
        u, shgc = (2.0, 0.5)
        c = _opt(ss.construction())
        if c:
            lc = c.to_LayeredConstruction()
            for layer in (lc.get().layers() if lc.is_initialized() else []):
                g = layer.to_SimpleGlazing()
                if g.is_initialized():
                    u, shgc = g.get().uFactor(), g.get().solarHeatGainCoefficient()
        w = win.setdefault(o, {"orientation": o, "count": 0, "area_m2": 0.0, "_u": 0.0, "_g": 0.0})
        a = ss.grossArea() * ss.multiplier()
        w["count"] += 1
        w["area_m2"] += a
        w["_u"] += u * a
        w["_g"] += shgc * a
    order = {k: i for i, k in enumerate(_COMPASS8 + ("Roof",))}
    windows = []
    for w in sorted(win.values(), key=lambda d: order.get(d["orientation"], 99)):
        a = w["area_m2"] or 1
        windows.append({"orientation": w["orientation"], "count": w["count"], "area_m2": _r(w["area_m2"], 1),
                        "u_w_m2k": _r(w.pop("_u") / a, 2), "shgc": _r(w.pop("_g") / a, 2)})
    total_win = sum(w["area_m2"] for w in windows)
    return {"components": out_c, "windows": windows, "doors": doors, "window_area_m2": _r(total_win, 1),
            "wall_gross_m2": _r(wall_gross, 1), "wwr_pct": _r(100 * total_win / wall_gross, 1) if wall_gross else None,
            "ua_above_grade_w_k": _r(sum(c["ua_w_k"] or 0 for c in out_c) + sum(w["u_w_m2k"] * w["area_m2"] for w in windows), 1)}


def building(m: OS.Model) -> dict:
    cond = [z for z in m.getThermalZones() if _conditioned(z)]
    cfa = sum(z.floorArea() * z.multiplier() for z in cond)
    vol = sum(z.airVolume() * z.multiplier() for z in cond)
    stories = set()
    for sp in m.getSpaces():
        if _conditioned(_opt(sp.thermalZone())):
            for s in sp.surfaces():
                if s.surfaceType() == "Floor":
                    stories.add(round(sp.zOrigin() + min(v.z() for v in s.vertices()), 0))
    b = m.getBuilding()
    ach = b.additionalProperties().getFeatureAsDouble("osm_agent_ach50")
    return {"name": b.nameString(), "conditioned_floor_m2": _r(cfa, 1), "conditioned_volume_m3": _r(vol, 0),
            "zones": [{"name": z.nameString(), "floor_m2": _r(z.floorArea(), 1), "conditioned": _conditioned(z),
                       "role": _feat(z, "osm_agent_role")} for z in sorted(m.getThermalZones(), key=lambda z: z.nameString())],
            "levels": len(stories), "ach50": _r(ach.get(), 2) if ach.is_initialized() else None,
            "north_axis_deg": _r(b.northAxis(), 0)}


# ===================================================================== KPIs
def kpis(last: dict, cfa: float) -> dict:
    eu = last.get("end_uses_gj") or {}
    by_fuel: dict[str, float] = {}
    by_use: dict[str, float] = {}
    for use, cols in eu.items():
        if use.startswith("Total"):
            continue
        for col, v in cols.items():
            if col in ("District Cooling", "Water"):
                continue
            by_fuel[_FUEL_COLS.get(col, col)] = by_fuel.get(_FUEL_COLS.get(col, col), 0) + v * GJ_TO_KWH
            by_use[use] = by_use.get(use, 0) + v * GJ_TO_KWH
    total_kwh = (last.get("total_site_energy_gj") or 0) * GJ_TO_KWH or sum(by_fuel.values())
    peaks = last.get("peaks") or {}
    dl = last.get("design_loads") or {}
    unmet = last.get("unmet_hours") or {}
    return {"total_site_kwh": _r(total_kwh, 0), "total_site_gj": _r(last.get("total_site_energy_gj"), 1),
            "eui_kwh_m2": _r(total_kwh / cfa, 1) if cfa else None,
            "space_heating_kwh": _r(by_use.get("Heating", 0), 0), "space_cooling_kwh": _r(by_use.get("Cooling", 0), 0),
            "hot_water_kwh": _r(by_use.get("Water Systems", 0), 0),
            "by_fuel_kwh": {k: _r(v, 0) for k, v in sorted(by_fuel.items(), key=lambda kv: -kv[1]) if v > 0.5},
            "by_end_use_kwh": {k: _r(v, 0) for k, v in sorted(by_use.items(), key=lambda kv: -kv[1]) if v > 0.5},
            "peak_electric_kw": (peaks.get("electric_demand_kw") or {}).get("value"),
            "peak_heating_load_kw": (peaks.get("heating_load_kw") or {}).get("value"),
            "peak_cooling_load_kw": (peaks.get("cooling_load_kw") or {}).get("value"),
            "design_heating_kw": _r(sum((dl.get("heating_w") or {}).values()) / 1000, 2) if dl.get("heating_w") else None,
            "design_cooling_kw": _r(sum((dl.get("cooling_w") or {}).values()) / 1000, 2) if dl.get("cooling_w") else None,
            "unmet_heating_h": unmet.get("During Heating"),
            "unmet_cooling_h": unmet.get("During Cooling") if by_use.get("Cooling", 0) > 0.5 else None,
            "min_outdoor_c": peaks.get("min_outdoor_c"), "max_outdoor_c": peaks.get("max_outdoor_c")}


def dashboard(pid: str) -> dict:
    meta = store.load_meta(pid)
    m = store.load_model(pid)
    last = store.read_json(pid, "last_run.json", None)
    rp = run_path(pid, last)
    b = building(m)
    out = {"project": {"id": pid, "name": meta.get("name"), "version": store.current_version(pid),
                       "weather": (meta.get("weather") or {}).get("station")},
           "building": b, "systems": systems(m, _sizes(rp / "eplusout.sql" if rp else None)), "envelope": envelope(m),
           "results": None}
    if last and last.get("ok") and last.get("period") == "annual":
        out["results"] = {"version": last.get("version"), "run": last.get("run"), "runtime_s": last.get("runtime_s"),
                          "stale": last.get("version") != out["project"]["version"],
                          "kpis": kpis(last, b["conditioned_floor_m2"] or 0),
                          "monthly_kwh": last.get("monthly_kwh") or {}, "vs_hot2000": last.get("vs_hot2000") or {},
                          "design_loads": last.get("design_loads") or {}, "unmet_hours": last.get("unmet_hours") or {},
                          "unmet_hours_by_zone": last.get("unmet_hours_by_zone") or {},
                          "warnings": last.get("warnings"), "severe": last.get("severe"),
                          "hourly_available": bool(rp and (rp / "hourly.json").exists()),
                          "tables_available": bool(rp and (rp / "eplustbl.htm").exists())}
    elif last:
        out["last_run"] = {k: last.get(k) for k in ("ok", "period", "error", "version", "severe", "fatal")}
    return out


def hourly(pid: str) -> dict:
    rp = run_path(pid, store.read_json(pid, "last_run.json", None))
    p = rp / "hourly.json" if rp else None
    if not p or not p.exists():
        raise store.ProjectError("no hourly results yet - run an annual simulation")
    return json.loads(p.read_text(encoding="utf-8"))


def hourly_csv(pid: str) -> str:
    h = hourly(pid)
    keys = list(h)
    n = max(len(h[k]["values"]) for k in keys)
    buf = io.StringIO()
    buf.write("hour_of_year,month,day,hour," + ",".join(f"{k} [{h[k]['units']}]" for k in keys) + "\n")
    days = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    month, day = 1, 1
    for i in range(n):
        hr = i % 24
        if i and hr == 0:
            day += 1
            if day > days[month - 1]:
                month, day = month % 12 + 1, 1
        row = [str(i + 1), str(month), str(day), str(hr + 1)]
        row += [str(h[k]["values"][i]) if i < len(h[k]["values"]) else "" for k in keys]
        buf.write(",".join(row) + "\n")
    return buf.getvalue()


def tables_path(pid: str) -> Path:
    rp = run_path(pid, store.read_json(pid, "last_run.json", None))
    p = rp / "eplustbl.htm" if rp else None
    if not p or not p.exists():
        raise store.ProjectError("no EnergyPlus tabular report yet - run an annual simulation")
    return p


# ===================================================================== HTML report
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_PALETTE = ("#c0392b", "#2e86de", "#16a085", "#f39c12", "#8e44ad", "#7f8c8d", "#d35400", "#27ae60", "#2c3e50")


def _svg_bars(labels, series: dict[str, list], w=640, h=220, unit="kWh") -> str:
    """Stacked bar chart; series = {name: [values per label]}."""
    n = len(labels)
    tot = [sum(s[i] for s in series.values()) for i in range(n)] or [0]
    top = max(tot) or 1
    pad_l, pad_b, pad_t = 52, 24, 10
    bw = (w - pad_l - 10) / max(n, 1)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h + 22}" font-family="sans-serif" font-size="10">']
    for k in range(5):
        y = pad_t + (h - pad_t - pad_b) * k / 4
        parts.append(f'<line x1="{pad_l}" x2="{w - 10}" y1="{y:.1f}" y2="{y:.1f}" stroke="#ddd"/>'
                     f'<text x="{pad_l - 4}" y="{y + 3:.1f}" text-anchor="end">{top * (1 - k / 4):,.0f}</text>')
    for i, lab in enumerate(labels):
        y0 = h - pad_b
        for j, vals in enumerate(series.values()):
            bh = (h - pad_t - pad_b) * vals[i] / top
            parts.append(f'<rect x="{pad_l + i * bw + 3:.1f}" y="{y0 - bh:.1f}" width="{bw - 6:.1f}" height="{bh:.1f}" '
                         f'fill="{_PALETTE[j % len(_PALETTE)]}"/>')
            y0 -= bh
        parts.append(f'<text x="{pad_l + (i + .5) * bw:.1f}" y="{h - 8}" text-anchor="middle">{html.escape(str(lab))}</text>')
    x = pad_l
    for j, name in enumerate(series):
        parts.append(f'<rect x="{x}" y="{h + 6}" width="10" height="10" fill="{_PALETTE[j % len(_PALETTE)]}"/>'
                     f'<text x="{x + 14}" y="{h + 15}">{html.escape(name)}</text>')
        x += 24 + 6 * len(name)
    parts.append(f'<text x="4" y="{pad_t + 4}" font-size="9">{unit}</text></svg>')
    return "".join(parts)


def _table(rows: list[dict], cols: list[tuple[str, str]]) -> str:
    head = "".join(f"<th>{html.escape(t)}</th>" for _, t in cols)
    body = ""
    for r in rows:
        cells = []
        for k, _ in cols:
            v = r.get(k)
            v = ", ".join(v) if isinstance(v, list) else ("—" if v is None or v == "" else v)
            cells.append(f"<td>{html.escape(f'{v:,}' if isinstance(v, (int, float)) else str(v))}</td>")
        body += "<tr>" + "".join(cells) + "</tr>"
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def report_html(pid: str) -> str:
    d = dashboard(pid)
    b, res = d["building"], d["results"]
    e = d["envelope"]
    css = ("body{font-family:Segoe UI,Arial,sans-serif;color:#1d2733;max-width:900px;margin:24px auto;padding:0 16px}"
           "h1{font-size:22px;margin:0}h2{font-size:16px;border-bottom:2px solid #1f6feb;padding-bottom:4px;margin-top:28px}"
           ".sub{color:#5b6b7b;font-size:12px}.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:14px}"
           ".k{border:1px solid #d8dee6;border-radius:8px;padding:10px}.k b{display:block;font-size:20px}.k span{font-size:11px;color:#5b6b7b}"
           "table{border-collapse:collapse;width:100%;font-size:12px;margin-top:6px}th,td{border:1px solid #d8dee6;padding:4px 6px;text-align:left}"
           "th{background:#f1f4f8}.warn{background:#fff4e5;border:1px solid #f0c36d;padding:8px;border-radius:6px;font-size:12px}"
           "@media print{.noprint{display:none}body{margin:0}}")
    p = [f"<!doctype html><html><head><meta charset='utf-8'><title>Energy report - {html.escape(d['project']['name'] or pid)}</title>"
         f"<style>{css}</style></head><body>",
         "<button class='noprint' onclick='window.print()' style='float:right'>Print / Save as PDF</button>",
         f"<h1>Building energy report — {html.escape(d['project']['name'] or pid)}</h1>",
         f"<div class='sub'>Model version v{d['project']['version']} · weather: {html.escape(str(d['project']['weather'] or 'n/a'))}"
         f" · generated {time.strftime('%Y-%m-%d %H:%M')} · OpenStudio / EnergyPlus</div>"]
    if not res:
        p.append("<p class='warn'>No annual simulation results yet. Run an annual simulation to populate this report.</p>")
    else:
        k = res["kpis"]
        if res["stale"]:
            p.append(f"<p class='warn'>Results are from model v{res['version']}; the model has changed since. Re-run to update.</p>")

        def card(v, unit, label):
            return f"<div class='k'><b>{'—' if v is None else f'{v:,}'} <small>{unit}</small></b><span>{label}</span></div>"
        p.append("<div class='kpis'>" + card(k["total_site_kwh"], "kWh", "Annual site energy") +
                 card(k["eui_kwh_m2"], "kWh/m²", "Energy use intensity") + card(k["space_heating_kwh"], "kWh", "Space heating") +
                 card(k["hot_water_kwh"], "kWh", "Hot water") + card(k["peak_heating_load_kw"], "kW", "Peak heating load (hourly)") +
                 card(k["peak_electric_kw"], "kW", "Peak electric demand (hourly)") +
                 card(k["design_heating_kw"], "kW", "Design heating load") +
                 card(k["unmet_heating_h"], "h", "Unmet heating hours") + "</div>")
        p.append("<h2>Annual energy by end use and fuel</h2>")
        p.append(_table([{"use": u, "kwh": v, "pct": _r(100 * v / (k["total_site_kwh"] or 1), 1)} for u, v in k["by_end_use_kwh"].items()],
                        [("use", "End use"), ("kwh", "kWh"), ("pct", "% of total")]))
        p.append(_table([{"fuel": f, "kwh": v} for f, v in k["by_fuel_kwh"].items()], [("fuel", "Fuel"), ("kwh", "kWh")]))
        mon = res["monthly_kwh"]
        if mon:
            series = {use: [sum(f[i] for f in fuels.values()) for i in range(12)] for use, fuels in mon.items()}
            p.append("<h2>Monthly energy</h2>" + _svg_bars(_MONTHS, series))
        vs = res["vs_hot2000"]
        if vs:
            p.append("<h2>Comparison with HOT2000</h2>")
            p.append(_table([{"item": key.replace("_gj", "").replace("_", " "), "osm": v.get("osm"), "h2k": v.get("hot2000"),
                              "diff": _r(100 * ((v.get("osm") or 0) - (v.get("hot2000") or 0)) / v["hot2000"], 1) if v.get("hot2000") else None}
                             for key, v in vs.items()],
                            [("item", "Item (GJ)"), ("osm", "OpenStudio"), ("h2k", "HOT2000"), ("diff", "Δ %")]))
    p.append("<h2>Building</h2>")
    p.append(_table([{"k": "Conditioned floor area", "v": f"{b['conditioned_floor_m2']} m²"},
                     {"k": "Conditioned volume", "v": f"{b['conditioned_volume_m3']} m³"},
                     {"k": "Levels (conditioned)", "v": b["levels"]}, {"k": "Airtightness", "v": f"{b['ach50']} ACH50"},
                     {"k": "Window-to-wall ratio", "v": f"{e['wwr_pct']} %"}, {"k": "Above-grade envelope UA (incl. windows)", "v": f"{e['ua_above_grade_w_k']} W/K"}],
                    [("k", "Item"), ("v", "Value")]))
    p.append("<h2>HVAC and hot-water systems</h2>")
    p.append(_table(d["systems"], [("role", "Role"), ("equipment", "Equipment"), ("fuel", "Fuel"), ("capacity_kw", "Capacity kW"),
                                   ("efficiency", "Efficiency"), ("detail", "Detail"), ("serves", "Serves")]))
    p.append("<h2>Envelope (thermal boundary)</h2>")
    p.append(_table(e["components"], [("component", "Component"), ("boundary", "Outside"), ("area_m2", "Area m²"), ("rsi", "RSI m²K/W"),
                                      ("u_w_m2k", "U W/m²K"), ("ua_w_k", "UA W/K")]))
    p.append(_table(e["windows"], [("orientation", "Windows"), ("count", "Count"), ("area_m2", "Area m²"),
                                   ("u_w_m2k", "U W/m²K"), ("shgc", "SHGC")]))
    p.append("<p class='sub'>Generated by the CanBEM-AI OpenStudio module. Simulation results depend on modelling "
             "assumptions (schedules, internal gains, weather year) and are not a code-compliance calculation.</p></body></html>")
    return "".join(p)
