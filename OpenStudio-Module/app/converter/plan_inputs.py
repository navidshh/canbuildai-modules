"""Model inputs for projects created from an architectural plan (PDF) instead of an H2K file.

The plan reader extracts the geometry (and any envelope/HVAC values written on the drawings); everything else
is entered by the user in the dashboard. Each value carries its source:

    inputs.json = {"values": {"<key>": {"value": ..., "source": "plan|user|typical", "confirmed": bool,
                                         "evidence": "<text quoted from the plan>"}}}

A project is ready to simulate when every applicable required field has a value and values read from the plan
have been confirmed by the user. `build_spec` turns plan + inputs into the same BuildingSpec the H2K parser
produces, so the rest of the pipeline (massing, builder, simulation, dashboard, chat) is unchanged.
"""
from __future__ import annotations

import datetime as _dt
import math

from .h2k_parser import BuildingSpec, Foundation, HotWater, Hvac, Opening, Surface, Ventilator

PROVINCES = {"BC": ("British Columbia", "BC_British_Columbia", "5"), "AB": ("Alberta", "AB_Alberta", "7A"),
             "SK": ("Saskatchewan", "SK_Saskatchewan", "7A"), "MB": ("Manitoba", "MB_Manitoba", "7A"),
             "ON": ("Ontario", "ON_Ontario", "6"), "QC": ("Quebec", "QC_Quebec", "6"),
             "NB": ("New Brunswick", "NB_New_Brunswick", "6"), "NS": ("Nova Scotia", "NS_Nova_Scotia", "6"),
             "PE": ("Prince Edward Island", "PE_Prince_Edward_Island", "6"),
             "NL": ("Newfoundland and Labrador", "NL_Newfoundland_and_Labrador", "6"),
             "YT": ("Yukon", "YT_Yukon", "7B"), "NT": ("Northwest Territories", "NT_Northwest_Territories", "8"),
             "NU": ("Nunavut", "NU_Nunavut", "8")}
COMPASS8 = {"N": 0.0, "NE": 45.0, "E": 90.0, "SE": 135.0, "S": 180.0, "SW": 225.0, "W": 270.0, "NW": 315.0}
# facade -> offset from the front azimuth (front faces -y, right side = +x; see massing.py)
FACADE_OFFSET = {"front": 0.0, "right": -90.0, "back": 180.0, "left": 90.0}
FUELS = {"NaturalGas": "Natural gas", "Electricity": "Electricity", "Propane": "Propane", "FuelOilNo2": "Fuel oil"}
FOUNDATION_KINDS = ("basement", "walkout", "crawlspace", "slab")

# Approximate NBC 2020 9.36 prescriptive levels (effective RSI, m2K/W) per climate zone - "typical new construction"
ZONE = {  # wall, attic ceiling, foundation wall, exposed floor, window U, HDD
    "4": (2.78, 6.91, 1.99, 4.67, 1.80, 2900), "5": (3.08, 8.67, 2.98, 5.02, 1.80, 3500),
    "6": (3.08, 8.67, 2.98, 5.02, 1.80, 4500), "7A": (3.85, 10.43, 3.46, 5.02, 1.60, 5500),
    "7B": (3.85, 10.43, 3.46, 5.02, 1.60, 6500), "8": (3.85, 10.43, 3.46, 5.02, 1.60, 8000)}


def _f(key, section, label, kind="number", unit="", options=None, lo=None, hi=None, when=None, help=""):
    return {"key": key, "section": section, "label": label, "kind": kind, "unit": unit, "options": options,
            "min": lo, "max": hi, "when": when, "help": help}


def _hvac(v, *systems):
    return v.get("heating_system") in systems


FIELDS = [
    _f("province", "site", "Province / territory", "select", options=[[k, v[0]] for k, v in PROVINCES.items()]),
    _f("city", "site", "Weather station (HOT2000 climate zone)", "select", options=[],
       help="The HOT2000 climate-zone station for the house location (see the NRCan HOT2000 Climate Map); the "
            "nearest CWEC2020 weather file is used. Or upload an EPW."),
    _f("front_faces", "site", "Front of the house faces", "select", options=[[k, k] for k in COMPASS8],
       help="Compass direction the front facade faces (from the site plan / north arrow)"),
    _f("wall_rsi", "envelope", "Above-grade walls (effective)", unit="RSI", lo=0.5, hi=15),
    _f("ceiling_rsi", "envelope", "Ceiling / roof (effective)", unit="RSI", lo=0.5, hi=20),
    _f("exposed_floor_rsi", "envelope", "Exposed floors / floor over garage", unit="RSI", lo=0.5, hi=15,
       when=lambda v, c: c.get("exposed_floor")),
    _f("foundation_wall_rsi", "envelope", "Foundation walls (added insulation)", unit="RSI", lo=0, hi=10,
       when=lambda v, c: bool(set(c.get("foundations", [])) & {"basement", "walkout", "crawlspace"})),
    _f("slab_rsi", "envelope", "Slab / basement floor (added insulation)", unit="RSI", lo=0, hi=10,
       when=lambda v, c: bool(c.get("foundations"))),
    _f("window_u", "envelope", "Window U-value", unit="W/m²K", lo=0.5, hi=6),
    _f("window_shgc", "envelope", "Window SHGC", lo=0.1, hi=0.9),
    _f("door_rsi", "envelope", "Exterior doors", unit="RSI", lo=0.2, hi=3),
    _f("ach50", "envelope", "Airtightness", unit="ACH50", lo=0.5, hi=15,
       help="Air changes per hour at 50 Pa (blower-door target; NBC new homes are typically 1.5-3.5)"),
    _f("heating_system", "hvac", "Heating system", "select",
       options=[["furnace", "Forced-air furnace"], ["boiler", "Boiler + hydronic baseboards"],
                ["baseboard", "Electric baseboards"], ["heat_pump", "Ducted air-source heat pump + backup"],
                ["mini_split", "Ductless mini-split heat pump + electric baseboards"]]),
    _f("heating_fuel", "hvac", "Heating / backup fuel", "select", options=[[k, v] for k, v in FUELS.items()],
       when=lambda v, c: _hvac(v, "furnace", "boiler", "heat_pump")),
    _f("heating_efficiency", "hvac", "Furnace / boiler efficiency", unit="% AFUE", lo=50, hi=100,
       when=lambda v, c: _hvac(v, "furnace", "boiler", "heat_pump")),
    _f("heat_pump_cop", "hvac", "Heat pump heating COP (seasonal)", lo=1.2, hi=6,
       when=lambda v, c: _hvac(v, "heat_pump", "mini_split")),
    _f("cooling", "hvac", "Cooling", "select", options=[["none", "None"], ["central_ac", "Central air conditioner"]],
       when=lambda v, c: _hvac(v, "furnace", "boiler", "baseboard")),
    _f("cooling_cop", "hvac", "Cooling COP", lo=1.5, hi=8,
       when=lambda v, c: _hvac(v, "heat_pump", "mini_split") or v.get("cooling") == "central_ac"),
    _f("ventilation", "hvac", "Mechanical ventilation", "select",
       options=[["hrv", "HRV / ERV (balanced, heat recovery)"], ["exhaust", "Exhaust fan (continuous)"], ["none", "None"]]),
    _f("ventilation_ls", "hvac", "Ventilation flow", unit="L/s", lo=5, hi=300,
       when=lambda v, c: v.get("ventilation") in ("hrv", "exhaust")),
    _f("hrv_efficiency", "hvac", "HRV sensible recovery efficiency", unit="%", lo=30, hi=95,
       when=lambda v, c: v.get("ventilation") == "hrv"),
    _f("dhw_fuel", "dhw", "Water heater fuel", "select", options=[[k, v] for k, v in FUELS.items()]),
    _f("dhw_type", "dhw", "Water heater type", "select",
       options=[["tank", "Storage tank"], ["condensing", "Condensing storage tank"], ["tankless", "Tankless (instantaneous)"]]),
    _f("dhw_volume_l", "dhw", "Tank volume", unit="L", lo=20, hi=600, when=lambda v, c: v.get("dhw_type") != "tankless"),
    _f("dhw_ef", "dhw", "Energy factor (UEF)", lo=0.3, hi=1.0),
]
BY_KEY = {f["key"]: f for f in FIELDS}
SECTIONS = {"site": "Location & orientation", "envelope": "Envelope", "hvac": "HVAC & ventilation", "dhw": "Hot water"}
NEVER_TYPICAL = {"province", "city", "front_faces"}  # location and orientation are never guessed
CLIMATE_MAP_URL = "https://www.arcgis.com/apps/webappviewer/index.html?id=1b218b42e6cd4c1e866003fce58e7256"


def stations(prov: str | None) -> list[list[str]]:
    """[[name, label]] of the HOT2000 climate-map stations in a province."""
    from .weather import _index
    return [[s["name"], s["name"].title()] for s in sorted(_index("hot2000_stations"), key=lambda s: s["name"])
            if s["prov"] == prov]


def _options(f: dict, v: dict) -> list:
    return stations(v.get("province")) if f["key"] == "city" else f["options"]


# ---------------------------------------------------------------- state helpers
def plain(state: dict) -> dict:
    return {k: d.get("value") for k, d in (state.get("values") or {}).items() if d.get("value") not in (None, "")}


def applicable(state: dict, context: dict) -> list[dict]:
    v = plain(state)
    return [f for f in FIELDS if f["when"] is None or f["when"](v, context)]


def readiness(state: dict, context: dict) -> dict:
    vals = state.get("values") or {}
    missing, unconfirmed, sources = [], [], {"plan": 0, "user": 0, "typical": 0}
    fields = applicable(state, context)
    for f in fields:
        d = vals.get(f["key"]) or {}
        if d.get("value") in (None, ""):
            missing.append(f["key"])
            continue
        src = d.get("source", "user")
        if src == "plan" and not d.get("confirmed"):
            unconfirmed.append(f["key"])
        sources[src] = sources.get(src, 0) + 1
    return {"ready": not missing and not unconfirmed, "missing": missing, "unconfirmed": unconfirmed,
            "sources": sources, "total": len(fields)}


def _coerce(f: dict, value, v: dict | None = None):
    if f["kind"] == "number":
        try:
            x = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{f['label']}: '{value}' is not a number") from None
        if not math.isfinite(x) or (f["min"] is not None and x < f["min"]) or (f["max"] is not None and x > f["max"]):
            raise ValueError(f"{f['label']}: {x:g} is outside {f['min']:g}-{f['max']:g} {f['unit']}".rstrip())
        return x
    value = str(value).strip()
    if f["key"] == "city":
        if not (v or {}).get("province"):
            raise ValueError("Select the province before the weather station")
        if value not in [o[0] for o in stations(v["province"])]:
            raise ValueError(f"{f['label']}: '{value}' is not a HOT2000 station in {v['province']}")
        return value
    if f["kind"] == "select" and value not in [o[0] for o in f["options"]]:
        raise ValueError(f"{f['label']}: '{value}' is not one of {[o[0] for o in f['options']]}")
    if f["kind"] == "text" and len(value) > 80:
        raise ValueError(f"{f['label']}: too long")
    return value


def update(state: dict, values: dict | None = None, confirm: list | None = None, typical: str | None = None,
           context: dict | None = None) -> tuple[dict, list[str]]:
    """Apply user edits (source=user), confirmations of plan values, or fill a section's empty fields with
    typical values ("all" for every section). Returns (new state, errors)."""
    context = context or {}
    vals = {k: dict(d) for k, d in (state.get("values") or {}).items()}
    errors = []
    # province first: the weather station is validated against it
    for k, raw in sorted((values or {}).items(), key=lambda kv: kv[0] != "province"):
        f = BY_KEY.get(k)
        if f is None:
            errors.append(f"unknown input '{k}'")
            continue
        if raw in (None, ""):
            vals.pop(k, None)
            continue
        try:
            vals[k] = {"value": _coerce(f, raw, plain({"values": vals})), "source": "user", "confirmed": True}
        except ValueError as e:
            errors.append(str(e))
    city = (vals.get("city") or {}).get("value")
    prov = (vals.get("province") or {}).get("value")
    if city and city not in [o[0] for o in stations(prov)]:
        vals.pop("city")  # the province changed: pick a station there
    for k in confirm or []:
        if k in vals:
            vals[k]["confirmed"] = True
    if typical:
        # repeat until stable: filling e.g. heating_system makes heating_fuel applicable
        for _ in range(4):
            tv = typical_values(plain({"values": vals}), context)
            changed = False
            for f in applicable({"values": vals}, context):
                if (typical in ("all", f["section"])) and vals.get(f["key"], {}).get("value") in (None, "") \
                        and f["key"] in tv and f["key"] not in NEVER_TYPICAL:
                    vals[f["key"]] = {"value": tv[f["key"]], "source": "typical", "confirmed": True}
                    changed = True
            if not changed:
                break
    return {**state, "values": vals}, errors


def typical_values(v: dict, context: dict) -> dict:
    prov = v.get("province") or context.get("province") or "ON"
    zone = PROVINCES.get(prov, PROVINCES["ON"])[2]
    wall, ceil, fwall, efloor, win_u, _ = ZONE[zone]
    out = {"province": prov, "wall_rsi": wall, "ceiling_rsi": ceil, "foundation_wall_rsi": fwall,
           "exposed_floor_rsi": efloor, "slab_rsi": 1.96 if "slab" in context.get("foundations", []) else 0.0,
           "window_u": win_u, "window_shgc": 0.4, "door_rsi": 1.1, "ach50": 2.5,
           "ventilation": "hrv", "ventilation_ls": 60.0, "hrv_efficiency": 65.0, "dhw_type": "tank"}
    if prov in ("QC", "NL"):
        out |= {"heating_system": "baseboard", "cooling": "none", "dhw_fuel": "Electricity"}
    elif prov in ("YT", "NT", "NU"):
        out |= {"heating_system": "furnace", "heating_fuel": "FuelOilNo2", "cooling": "none", "dhw_fuel": "Electricity"}
    else:
        out |= {"heating_system": "furnace", "heating_fuel": "NaturalGas",
                "cooling": "central_ac" if prov in ("ON", "MB", "SK", "AB") else "none", "dhw_fuel": "NaturalGas"}
    hs = v.get("heating_system", out["heating_system"])
    if hs == "heat_pump" and "heating_fuel" not in out:
        out["heating_fuel"] = "Electricity"
    fuel = v.get("heating_fuel", out.get("heating_fuel", "NaturalGas"))
    if fuel == "Electricity":
        out["heating_efficiency"] = 100.0
    elif hs == "boiler":
        out["heating_efficiency"] = 90.0
    else:
        out["heating_efficiency"] = 85.0 if fuel == "FuelOilNo2" else 95.0
    out["heat_pump_cop"] = 2.8
    out["cooling_cop"] = 3.8 if hs in ("heat_pump", "mini_split") else 3.5
    dfuel = v.get("dhw_fuel", out["dhw_fuel"])
    dtype = v.get("dhw_type", "tank")
    out["dhw_volume_l"] = 180.0 if dfuel == "Electricity" else 189.0
    out["dhw_ef"] = (0.92 if dfuel == "Electricity" else 0.87 if dtype == "tankless" else 0.80 if dtype == "condensing"
                     else 0.62 if dfuel == "FuelOilNo2" else 0.67)
    return out


def catalogue(state: dict, context: dict) -> dict:
    """Fields for the dashboard forms: definition + current value/source, grouped by section."""
    vals = state.get("values") or {}
    v = plain(state)
    keys = {f["key"] for f in applicable(state, context)}
    sections = {s: {"title": t, "fields": []} for s, t in SECTIONS.items()}
    for f in FIELDS:
        if f["key"] not in keys:
            continue
        d = vals.get(f["key"]) or {}
        sections[f["section"]]["fields"].append(
            {k: f[k] for k in ("key", "label", "kind", "unit", "min", "max", "help")}
            | {"options": _options(f, v), "value": d.get("value"), "source": d.get("source"),
               "confirmed": bool(d.get("confirmed")), "evidence": d.get("evidence"),
               "never_typical": f["key"] in NEVER_TYPICAL})
    return {"sections": sections, "climate_map_url": CLIMATE_MAP_URL, "plan_city": state.get("plan_city") or "",
            **readiness(state, context)}


def from_plan(plan: dict) -> dict:
    """Initial input state: values the plan reader found (to be confirmed by the user)."""
    vals = {}
    proj = plan.get("project") or {}
    hints = dict(plan.get("hints") or {})
    if proj.get("province") in PROVINCES:
        hints.setdefault("province", {"value": proj["province"], "evidence": proj.get("province_evidence", "")})
    plan_city = proj.get("city") or (hints.pop("city", None) or {}).get("value")
    hints.pop("city", None)
    if plan_city and proj.get("province") in PROVINCES:
        from .weather import hot2000_station
        st, _ = hot2000_station(PROVINCES[proj["province"]][1], str(plan_city))
        if st:
            hints["city"] = {"value": st["name"], "evidence": f"plan: {plan_city}"}
    if proj.get("front_faces") in COMPASS8:
        hints.setdefault("front_faces", {"value": proj["front_faces"], "evidence": proj.get("north_evidence", "north arrow")})
    for k, h in sorted(hints.items(), key=lambda kv: kv[0] != "province"):
        f = BY_KEY.get(k)
        if f is None or not isinstance(h, dict):
            continue
        try:
            vals[k] = {"value": _coerce(f, h.get("value"), plain({"values": vals})), "source": "plan",
                       "confirmed": False, "evidence": str(h.get("evidence") or "")[:200]}
        except ValueError:
            continue
    return {"values": vals, "plan_city": str(plan_city or "")}


# ---------------------------------------------------------------- plan + inputs -> BuildingSpec
def _union_perimeter(blocks) -> float:
    xs = sorted({b[k] for b in blocks for k in ("x0", "x1")})
    ys = sorted({b[k] for b in blocks for k in ("y0", "y1")})

    def inside(x, y):
        return any(b["x0"] <= x <= b["x1"] and b["y0"] <= y <= b["y1"] for b in blocks)

    per = 0.0
    for i in range(len(xs) - 1):
        for j in range(len(ys) - 1):
            cx, cy = (xs[i] + xs[i + 1]) / 2, (ys[j] + ys[j + 1]) / 2
            if not inside(cx, cy):
                continue
            dx, dy = xs[i + 1] - xs[i], ys[j + 1] - ys[j]
            per += dy * (not inside(xs[i] - 1e-6, cy)) + dy * (not inside(xs[i + 1] + 1e-6, cy))
            per += dx * (not inside(cx, ys[j] - 1e-6)) + dx * (not inside(cx, ys[j + 1] + 1e-6))
    return per


def _area(blocks) -> float:
    return sum((b["x1"] - b["x0"]) * (b["y1"] - b["y0"]) for b in blocks)


def context(plan: dict, metrics: dict | None = None) -> dict:
    kinds = [f.get("kind") for f in plan.get("foundations") or [] if f.get("kind") in FOUNDATION_KINDS]
    ef = bool(metrics and (metrics.get("exposed_floor_area") or {}).get("model", 0) > 0.5)
    return {"foundations": kinds, "exposed_floor": ef, "province": (plan.get("project") or {}).get("province")}


def geometry(plan: dict) -> dict:
    """GeometrySpec for massing.py, with the plan's openings mapped to their levels."""
    g = {k: v for k, v in (plan.get("geometry") or {}).items() if k in ("levels", "roofs", "party_walls", "rationale")}
    g["openings"] = {str(o.get("id")): str(o.get("level")) for o in plan.get("openings") or [] if o.get("level")}
    g["_source"] = "architectural plan (PDF)"
    return g


def build_spec(plan: dict, v: dict, metrics: dict | None = None, file_id: str = "plan") -> BuildingSpec:
    """BuildingSpec from the plan geometry + input values `v` (plain key -> value; missing keys use typical values).
    `metrics` = massing.metrics of the same geometry; component areas are set to the model areas so the entered
    RSI values are used as-is."""
    ctx = context(plan, metrics)
    v = typical_values(v, ctx) | {k: x for k, x in v.items() if x not in (None, "")}
    proj = plan.get("project") or {}
    prov = v.get("province", "ON")
    zone = PROVINCES.get(prov, PROVINCES["ON"])[2]
    geom = plan.get("geometry") or {}
    levels = geom.get("levels") or []
    front = COMPASS8.get(v.get("front_faces")) if v.get("front_faces") else None
    spec = BuildingSpec(
        file_id=file_id, year_built=int(proj.get("year") or _dt.date.today().year),
        house_type=proj.get("house_type") or "Single detached", storeys_label=proj.get("storeys") or "",
        front_azimuth=front, hfa_above=0.0, hfa_below=0.0, volume=0.0, ach50=float(v["ach50"]), ela10_cm2=0.0,
        heat_day_c=21.0, heat_night_c=18.0, setback_hours=8.0, cool_c=25.0, basement_heat_c=19.0,
        crawl_heated=any(f.get("kind") == "crawlspace" and f.get("heated") for f in plan.get("foundations") or []),
        weather_province=PROVINCES.get(prov, PROVINCES["ON"])[1], weather_location=v.get("city") or "",
        hdd=ZONE[zone][5])
    for i, f in enumerate(plan.get("foundations") or []):
        kind = f.get("kind") if f.get("kind") in FOUNDATION_KINDS else "basement"
        blocks = [b for lv in levels if lv.get("foundation") == i for b in lv.get("blocks") or []]
        if kind == "slab" and not blocks:
            blocks = [b for lv in levels if lv.get("role") == "main" for b in lv.get("blocks") or []]
        # keep every plan foundation (even without blocks) so GeometrySpec "foundation" indices stay aligned
        area, per = (_area(blocks), _union_perimeter(blocks)) if blocks else (0.0, 0.0)
        hdr = 0.24 if kind != "slab" else 0.0
        wall_h = float(f.get("wall_height") or (0.0 if kind == "slab" else 2.4))
        heated = bool(f.get("heated", kind in ("basement", "walkout")))
        spec.foundations.append(Foundation(
            kind, area, per, per, wall_h, min(float(f.get("depth_below_grade") or 0.0), wall_h), 
            float(v.get("foundation_wall_rsi", 0.0)) if kind != "slab" else 0.0, float(v.get("slab_rsi", 0.0)),
            float(v.get("exposed_floor_rsi", 4.0)) if not heated else 0.7, float(v["wall_rsi"]), hdr, heated))
    if metrics:
        m = lambda k: float((metrics.get(k) or {}).get("model") or 0.0)  # noqa: E731
        spec.hfa_above, spec.hfa_below = m("conditioned_floor_area_above_grade"), m("conditioned_floor_area_below_grade")
        spec.volume = m("conditioned_volume")
        if m("above_grade_wall_area_incl_garage_walls") > 0:
            spec.walls.append(Surface("wall", m("above_grade_wall_area_incl_garage_walls"), float(v["wall_rsi"])))
        if m("insulated_ceiling_roof_area") > 0:
            cath = any(r.get("space") == "cathedral" for r in geom.get("roofs") or [])
            spec.ceilings.append(Surface("ceiling", m("insulated_ceiling_roof_area"), float(v["ceiling_rsi"]),
                                         ceiling_type="Cathedral" if cath else "Attic/gable"))
        if m("exposed_floor_area") > 0.5:
            spec.exposed_floors.append(Surface("exposed_floor", m("exposed_floor_area"), float(v["exposed_floor_rsi"])))
    else:
        spec.hfa_above = sum(_area(lv.get("blocks") or []) for lv in levels if lv.get("role") in ("main", "storey2", "storey3"))
    roles = {lv.get("name"): lv.get("role") for lv in levels}
    seen = set()
    for n, o in enumerate(plan.get("openings") or []):
        kind = "door" if o.get("kind") == "door" else "window"
        oid = str(o.get("id") or f"{kind[0].upper()}{n + 1}")
        while oid in seen:
            oid += "'"
        seen.add(oid)
        o["id"] = oid
        az = None
        if front is not None and o.get("facade") in FACADE_OFFSET:
            az = (front + FACADE_OFFSET[o["facade"]]) % 360
        w, h = float(o.get("width") or 0), float(o.get("height") or 0)
        if w < 0.1 or h < 0.1:
            continue
        u = float(v["window_u"]) if kind == "window" else 1 / float(v["door_rsi"])
        spec.openings.append(Opening(kind, w, h, max(1, int(o.get("count") or 1)), u,
                                     float(v["window_shgc"]) if kind == "window" else 0.0, az, 0.0,
                                     "foundation" if roles.get(o.get("level")) in ("basement", "walkout", "crawlspace") else "above",
                                     oid))
    _systems(spec, v)
    if front is None:
        spec.warnings.append("Front orientation not set; windows are oriented arbitrarily")
    return spec


def _systems(spec: BuildingSpec, v: dict) -> None:
    hs = v["heating_system"]
    fuel = v.get("heating_fuel", "NaturalGas")
    eff = float(v.get("heating_efficiency", 95)) / 100
    hp_cop, c_cop = float(v.get("heat_pump_cop", 2.8)), float(v.get("cooling_cop", 3.5))
    cooling = v.get("cooling", "none")
    if hs == "furnace":
        h = Hvac("furnace", fuel, 0.0, eff, False, 0.0, cooling, cooling_cop=c_cop)
    elif hs == "boiler":
        h = Hvac("boiler", fuel, 0.0, eff, True, 0.0, cooling, cooling_cop=c_cop)
    elif hs == "heat_pump":
        h = Hvac("furnace" if fuel != "Electricity" else "baseboard", fuel, 0.0, eff, False, 0.0, "ashp",
                 cooling_cop=c_cop, hp_heating_cop=hp_cop, hp_cutoff_c=-25.0)
    elif hs == "mini_split":
        h = Hvac("baseboard", "Electricity", 0.0, 1.0, True, 0.0, "mini_split", cooling_cop=c_cop, hp_heating_cop=hp_cop,
                 hp_cutoff_c=-25.0)
    else:
        h = Hvac("baseboard", "Electricity", 0.0, 1.0, True, 0.0, cooling, cooling_cop=c_cop)
    spec.hvac = h
    vent, ls = v.get("ventilation", "none"), float(v.get("ventilation_ls", 0) or 0)
    if vent == "hrv" and ls > 0:
        spec.ventilators.append(Ventilator("hrv", ls, ls, ls * 1.2, 1440, float(v.get("hrv_efficiency", 65)) / 100))
    elif vent == "exhaust" and ls > 0:
        spec.ventilators.append(Ventilator("exhaust", 0.0, ls, ls * 0.5, 1440))
    dtype = v.get("dhw_type", "tank")
    label = {"tank": "Conventional tank", "condensing": "Condensing tank", "tankless": "Instantaneous"}[dtype]
    has_bsmt = any(f.kind in ("basement", "walkout") for f in spec.foundations)
    spec.hot_water = HotWater(v["dhw_fuel"], label, float(v.get("dhw_volume_l", 180) or 180), float(v["dhw_ef"]),
                              "Basement" if has_bsmt else "Main floor")
