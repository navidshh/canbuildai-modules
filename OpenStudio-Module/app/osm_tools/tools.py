"""OSM tool implementations shared by the MCP server, the REST API and tests.

Every tool takes `project_id` first and returns a compact JSON-able dict. Edit tools save a new model
version (linear history) and return {"ok", "version", "changes"}.
"""

from __future__ import annotations

import io
import json
import logging
import contextlib
import shutil
from pathlib import Path

import openstudio

from .. import config
from ..converter import weather as wx
from . import envelope as env
from . import hvac as hv
from . import project_store as store
from . import schedules as sch
from . import simulate as sim

OS = openstudio.model
log = logging.getLogger(__name__)
TOOLS: dict[str, callable] = {}
EDIT_TOOLS: set[str] = set()


def tool(edit: bool = False):
    def deco(fn):
        TOOLS[fn.__name__] = fn
        if edit:
            EDIT_TOOLS.add(fn.__name__)
        return fn
    return deco


def _r(x, n=2):
    return round(float(x), n)


def _opt(o, default=None):
    if not hasattr(o, "is_initialized"):  # some getters return plain values
        return default if o is None else o
    return o.get() if o.is_initialized() else default


def _feature(obj, key, kind="string"):
    ap = obj.additionalProperties()
    getter = {"string": ap.getFeatureAsString, "bool": ap.getFeatureAsBoolean, "double": ap.getFeatureAsDouble}[kind]
    return _opt(getter(key))


def _zone_by_name(model, name):
    for z in model.getThermalZones():
        if z.nameString().lower() == name.lower():
            return z
    raise ValueError(f"zone '{name}' not found; zones: {[z.nameString() for z in model.getThermalZones()]}")


def _zones(model, names):
    return [_zone_by_name(model, n) for n in names] if names else hv.conditioned_zones(model)


def _find(model, name, type_=None):
    hits = [o for o in model.objects() if o.nameString() == name or (o.name().is_initialized() and o.nameString().lower() == name.lower())]
    if type_:
        t = _norm_type(type_)
        hits = [o for o in hits if o.iddObject().type().valueName() == t]
    if not hits:
        raise ValueError(f"object '{name}' not found")
    if len(hits) > 1:
        raise ValueError(f"'{name}' is ambiguous; pass type, one of {[h.iddObject().type().valueName() for h in hits]}")
    return hits[0]


def _norm_type(t: str) -> str:
    """'ScheduleRuleset' / 'OS:Schedule:Ruleset' / 'OS_Schedule_Ruleset' -> 'OS_Schedule_Ruleset'."""
    t = t.strip().replace(":", "_")
    if not t.startswith("OS_"):
        t = "OS_" + t
    valid = {v.valueName() for v in _all_types()}
    if t in valid:
        return t
    squashed = t.replace("_", "").lower()
    for v in valid:
        if v.replace("_", "").lower() == squashed:
            return v
    key = squashed[2:]
    close = sorted(v for v in valid if key and key in v.replace("_", "").lower())[:10]
    raise ValueError(f"unknown object type '{t}'" + (f"; did you mean one of {close}" if close else ""))


_TYPES_CACHE: list = []


def _all_types():
    if not _TYPES_CACHE:
        _TYPES_CACHE.extend(o.type() for o in openstudio.IddFactory.instance().getObjects(openstudio.IddFileType("OpenStudio")))
    return _TYPES_CACHE


def _fields(o, limit=80) -> list:
    idd = o.iddObject()
    out = []
    for i in range(min(o.numFields(), limit)):
        if i == 0 and idd.getField(0).is_initialized() and idd.getField(0).get().name() == "Handle":
            continue
        fld = idd.getField(i)
        fname = fld.get().name() if fld.is_initialized() else f"field {i}"
        v = _opt(o.getString(i), "")
        if fld.is_initialized() and fld.get().properties().type == openstudio.IddFieldType("ObjectListType") and v:
            ref = o.model().getObject(openstudio.toUUID(v)) if hasattr(o, "model") else None
            if ref is not None and ref.is_initialized():
                v = "-> " + ref.get().nameString()
        if v != "":
            out.append([fname, v])
    return out


def _edit(pid, note):
    return store.editing(pid, note)


# ===================================================================== query tools
@tool()
def model_summary(project_id: str) -> dict:
    """Compact overview: zones, envelope, windows, loads, HVAC, DHW, weather, version."""
    m = store.load_model(project_id)
    meta = store.load_meta(project_id)
    b = m.getBuilding()
    zones = []
    for z in sorted(m.getThermalZones(), key=lambda z: z.nameString()):
        t = z.thermostatSetpointDualSetpoint()
        zd = {"name": z.nameString(), "role": _feature(z, "osm_agent_role"), "floor_m2": _r(z.floorArea(), 1),
              "volume_m3": _r(z.airVolume(), 0), "conditioned": bool(_feature(z, "osm_agent_conditioned", "bool"))}
        if t.is_initialized():
            t = t.get()
            zd["heating_sched"] = _opt(t.heatingSetpointTemperatureSchedule()).nameString() if t.heatingSetpointTemperatureSchedule().is_initialized() else None
            zd["cooling_sched"] = _opt(t.coolingSetpointTemperatureSchedule()).nameString() if t.coolingSetpointTemperatureSchedule().is_initialized() else None
        loads = {}
        for sp in z.spaces():
            for li in sp.lights():
                loads["lights_w"] = loads.get("lights_w", 0) + _r(_opt(li.lightsDefinition().lightingLevel(), 0), 0)
            for e in sp.electricEquipment():
                d = e.electricEquipmentDefinition()
                loads["equipment_w"] = loads.get("equipment_w", 0) + _r(_opt(d.designLevel(), 0), 0)
            for p in sp.people():
                loads["people"] = loads.get("people", 0) + _r(_opt(p.peopleDefinition().numberofPeople(), 0), 1)
            for inf in sp.spaceInfiltrationEffectiveLeakageAreas():
                loads["ela_cm2"] = _r(inf.effectiveAirLeakageArea(), 0)
        zd.update(loads)
        zones.append(zd)
    env_sum: dict[str, dict] = {}
    for s in m.getSurfaces():
        c = s.construction()
        if not c.is_initialized() or s.outsideBoundaryCondition() not in ("Outdoors", "Foundation", "Ground"):
            continue
        c = c.get()
        comp = _feature(c, "osm_agent_component") or s.surfaceType().lower()
        e = env_sum.setdefault(f"{comp}|{c.nameString()}", {"component": comp, "construction": c.nameString(), "area_m2": 0.0,
                                                             "rsi": _r(env.construction_rsi(c) or 0)})
        e["area_m2"] = _r(e["area_m2"] + s.netArea(), 1)
    windows: dict[str, dict] = {}
    for ss in m.getSubSurfaces():
        c = ss.construction()
        key = (ss.subSurfaceType(), c.get().nameString() if c.is_initialized() else "")
        w = windows.setdefault("|".join(key), {"type": key[0], "construction": key[1], "count": 0, "area_m2": 0.0})
        w["count"] += 1
        w["area_m2"] = _r(w["area_m2"] + ss.grossArea(), 1)
    dhw = [hv._component_brief(w) for w in m.getWaterHeaterMixeds()]
    wf = m.weatherFile().get() if m.weatherFile().is_initialized() else None
    return {"project": meta.get("name"), "version": meta["versions"][-1]["n"] if meta["versions"] else None,
            "building": b.nameString(), "north_axis_deg": _r(b.northAxis(), 1),
            "floor_area_m2": _r(b.floorArea(), 1), "ach50": _feature(b, "osm_agent_ach50", "double"),
            "zones": zones, "envelope": list(env_sum.values()), "openings": list(windows.values()),
            "hvac": _hvac_brief(m), "dhw": dhw,
            "ventilation": [{"name": v.nameString(), "flow_m3s": _r(_opt(v.designFlowRate(), 0), 4),
                             "type": v.ventilationType(), "schedule": v.schedule().nameString()} for v in m.getZoneVentilationDesignFlowRates()],
            "weather": {"city": wf.city() if wf else None, "file": meta.get("weather", {}).get("station")},
            "design_days": [d.nameString() for d in m.getDesignDays()]}


def _hvac_brief(m) -> list:
    d = hv.describe(m)
    out = []
    for loop in d["air_loops"]:
        out.append({"air_loop": loop["name"], "zones": loop["zones"],
                    "units": [{k: v for k, v in c.items()} for c in loop["components"]]})
    for pl in d["plant_loops"]:
        out.append({"plant_loop": pl["name"], "supply": pl["supply"]})
    for z, eqs in d["zone_equipment"].items():
        out.append({"zone": z, "equipment": [e["name"] + " (" + e["type"] + ")" for e in eqs]})
    if d["ideal_loads_zones"]:
        out.append({"ideal_loads": d["ideal_loads_zones"]})
    return out


@tool()
def list_objects(project_id: str, object_type: str, name_contains: str = "", limit: int = 50) -> dict:
    """Names of all objects of an OpenStudio type, e.g. 'ScheduleRuleset', 'CoilHeatingGas', 'People'."""
    m = store.load_model(project_id)
    t = _norm_type(object_type)
    objs = [o.nameString() for o in m.getObjectsByType(openstudio.IddObjectType(t))]
    if name_contains:
        objs = [n for n in objs if name_contains.lower() in n.lower()]
    return {"type": t, "count": len(objs), "names": sorted(objs)[:limit]}


@tool()
def get_object(project_id: str, name: str, object_type: str = "") -> dict:
    """All non-empty fields (IDD field name, value) of one object; references shown as '-> name'."""
    m = store.load_model(project_id)
    o = _find(m, name, object_type or None)
    return {"name": o.nameString(), "type": o.iddObject().type().valueName(), "fields": _fields(o)}


@tool()
def list_schedules(project_id: str) -> dict:
    m = store.load_model(project_id)
    out = []
    for s in m.getSchedules():
        lim = s.scheduleTypeLimits()
        out.append({"name": s.nameString(), "type": s.iddObject().type().valueName().replace("OS_", ""),
                    "limits": lim.get().nameString() if lim.is_initialized() else "",
                    "used_by": len(s.sources()) if hasattr(s, "sources") else None})
    return {"schedules": sorted(out, key=lambda d: d["name"])}


@tool()
def get_schedule(project_id: str, name: str) -> dict:
    """Profile of a schedule: default day [[until_hour, value], ...] and rules."""
    m = store.load_model(project_id)
    o = _find(m, name)
    sc = o.to_Schedule()
    if not sc.is_initialized():
        raise ValueError(f"'{name}' is not a schedule")
    return sch.describe(sc.get())


@tool()
def get_hvac(project_id: str) -> dict:
    return hv.describe(store.load_model(project_id))


# ===================================================================== edit tools
@tool(edit=True)
def set_schedule(project_id: str, name: str, profile: list, days: str = "all",
                 start_month_day: list | None = None, end_month_day: list | None = None) -> dict:
    """Replace a ScheduleRuleset profile. profile = [[until_hour, value], ...] ending at 24.
    days: all | weekdays | weekends | 'monday,tuesday'. Optional date range [month, day]."""
    with _edit(project_id, f"schedule '{name}' ({days})") as h:
        o = _find(h["model"], name)
        rs = o.to_ScheduleRuleset()
        if not rs.is_initialized():
            raise ValueError(f"'{name}' is not a ScheduleRuleset")
        msg = sch.set_rule_profile(rs.get(), profile, days, tuple(start_month_day) if start_month_day else None,
                                   tuple(end_month_day) if end_month_day else None)
        out = sch.describe(rs.get())
    return {"ok": True, "version": h["version"], "changes": msg, "schedule": out}


@tool(edit=True)
def create_schedule(project_id: str, name: str, profile: list, kind: str = "fraction",
                    assign_to: str = "", field: str = "") -> dict:
    """Create a ScheduleRuleset (kind: fraction|temperature|onoff|activity|any) and optionally assign it to
    an object field, e.g. assign_to='Main Floor Zone lighting', field='Schedule Name'."""
    with _edit(project_id, f"new schedule '{name}'") as h:
        s = sch.ruleset(h["model"], name, sch.validate_profile(profile), kind)
        msg = f"schedule '{name}' created"
        if assign_to:
            o = _find(h["model"], assign_to)
            _set_field(o, field or "Schedule Name", name)
            msg += f" and assigned to {assign_to}.{field or 'Schedule Name'}"
    return {"ok": True, "version": h["version"], "changes": msg}


@tool(edit=True)
def set_thermostat(project_id: str, heating_c: float | None = None, cooling_c: float | None = None,
                   setback_c: float | None = None, setback_start_hour: float = 23, setback_end_hour: float = 7,
                   zones: list | None = None) -> dict:
    """Set heating/cooling setpoints (deg C) with an optional night setback for heating, for the given zones
    (default: all conditioned zones except basements/crawlspaces keep their own heating schedule unless named)."""
    with _edit(project_id, "thermostat") as h:
        m = h["model"]
        targets = _zones(m, zones) if zones else [z for z in hv.conditioned_zones(m)
                                                   if _feature(z, "osm_agent_role") not in ("basement", "walkout", "crawlspace")]
        changes = []
        heat_s = cool_s = None
        if heating_c is not None:
            if setback_c is not None and setback_c < heating_c:
                a, b = sorted((setback_end_hour, setback_start_hour))
                prof = [(a, setback_c), (b, heating_c), (24, setback_c)] if setback_start_hour > setback_end_hour else \
                       [(a, heating_c), (b, setback_c), (24, heating_c)]
                prof = [p for p in prof if p[0] > 0]
                label = f"Heating {heating_c:g}C / setback {setback_c:g}C {setback_start_hour:g}-{setback_end_hour:g}h"
            else:
                prof, label = [(24, heating_c)], f"Heating {heating_c:g}C"
            heat_s = sch.ruleset(m, label, prof, "temperature")
            changes.append(label)
        if cooling_c is not None:
            cool_s = sch.ruleset(m, f"Cooling {cooling_c:g}C", [(24, cooling_c)], "temperature")
            changes.append(f"Cooling {cooling_c:g}C")
        for z in targets:
            t = z.thermostatSetpointDualSetpoint()
            if t.is_initialized():
                t = t.get()
            else:
                t = OS.ThermostatSetpointDualSetpoint(m)
                z.setThermostatSetpointDualSetpoint(t)
            if heat_s is not None:
                t.setHeatingSetpointTemperatureSchedule(heat_s)
            if cool_s is not None:
                t.setCoolingSetpointTemperatureSchedule(cool_s)
        h["note"] = "thermostat: " + ", ".join(changes)
    return {"ok": True, "version": h["version"], "changes": changes, "zones": [z.nameString() for z in targets]}


@tool(edit=True)
def replace_hvac(project_id: str, system: str, params: dict | None = None, zones: list | None = None) -> dict:
    """Remove existing space-conditioning equipment (HRV, exhaust fans and DHW are kept) and add a template.
    system: furnace | boiler_baseboard | electric_baseboard | ashp_ducted | mini_split | ideal_loads.
    params (all optional): furnace{fuel_name, capacity_kw, efficiency, fan_w, cooling_kw, cooling_cop};
    boiler_baseboard{fuel_name, capacity_kw, efficiency}; electric_baseboard{capacity_kw};
    ashp_ducted{capacity_kw, heating_cop, cooling_cop, cutoff_c, backup_fuel, backup_kw, backup_efficiency, fan_w};
    mini_split{capacity_kw, heating_cop, cooling_cop, cutoff_c, backup_baseboards, backup_kw}."""
    if system not in hv.SYSTEMS:
        raise ValueError(f"system must be one of {hv.SYSTEMS}")
    fn = getattr(hv, system)
    with _edit(project_id, f"HVAC -> {system}") as h:
        m = h["model"]
        zs = _zones(m, zones)
        removed = hv.remove_hvac(m)
        msg = fn(m, zs, **(params or {}))
        h["note"] = f"HVAC -> {msg}"[:300]
    return {"ok": True, "version": h["version"], "removed": removed, "added": msg}


@tool(edit=True)
def set_hrv(project_id: str, flow_ls: float, sensible_effectiveness: float = 0.6, fan_w: float = 0.0,
            zone: str = "") -> dict:
    """Add/replace the HRV (balanced, sensible recovery). flow_ls=0 removes it."""
    with _edit(project_id, "HRV") as h:
        m = h["model"]
        z = _zone_by_name(m, zone) if zone else hv.main_zone(m, hv.conditioned_zones(m))
        msg = hv.add_hrv(m, z, flow_ls, sensible_effectiveness, fan_w)
        h["note"] = msg
    return {"ok": True, "version": h["version"], "changes": msg}


COMPONENT_MAP = {"walls": "wall", "roof": "roof", "foundation_walls": "foundation_wall", "slab": "slab",
                 "exposed_floor": "exposed_floor", "doors": "door"}


@tool(edit=True)
def set_envelope(project_id: str, component: str, rsi: float | None = None, u_value: float | None = None,
                 shgc: float | None = None, facade: str = "") -> dict:
    """Change insulation or glazing. component: walls | roof | foundation_walls | slab | exposed_floor | doors | windows.
    Opaque: give effective rsi (m2K/W) or u_value (W/m2K). Windows: u_value and/or shgc; facade optional
    (front/back/left/right or an azimuth like 'south')."""
    with _edit(project_id, f"envelope {component}") as h:
        m = h["model"]
        count = 0
        if component == "windows":
            for ss in m.getSubSurfaces():
                if ss.subSurfaceType() not in ("FixedWindow", "OperableWindow", "GlassDoor"):
                    continue
                if facade and not _on_facade(ss, facade, m):
                    continue
                cur = ss.construction()
                cu, cs = _glazing_props(cur.get()) if cur.is_initialized() else (2.0, 0.5)
                ss.setConstruction(env.glazing(m, u_value or cu, shgc or cs))
                count += 1
            desc = f"windows{' ' + facade if facade else ''} -> U {u_value or 'kept'}, SHGC {shgc or 'kept'}"
        else:
            if component not in COMPONENT_MAP:
                raise ValueError(f"component must be one of {list(COMPONENT_MAP) + ['windows']}")
            target = rsi if rsi else (1 / u_value if u_value else None)
            if not target:
                raise ValueError("give rsi or u_value")
            comp = COMPONENT_MAP[component]
            surfaces = list(m.getSubSurfaces()) if comp == "door" else list(m.getSurfaces())
            new_c = env.opaque(m, comp, target, f"{comp.replace('_', ' ').title()} RSI {target:.2f} (edited)")
            for s in surfaces:
                c = s.construction()
                if c.is_initialized() and _feature(c.get(), "osm_agent_component") == comp:
                    s.setConstruction(new_c)
                    count += 1
            desc = f"{component} -> RSI {target:.2f}"
        if count == 0:
            raise ValueError(f"no {component} surfaces matched")
        h["note"] = desc
    return {"ok": True, "version": h["version"], "changes": desc, "surfaces_changed": count}


def _glazing_props(c):
    lc = c.to_LayeredConstruction()
    if lc.is_initialized():
        for layer in lc.get().layers():
            g = layer.to_SimpleGlazing()
            if g.is_initialized():
                return g.get().uFactor(), g.get().solarHeatGainCoefficient()
    return 2.0, 0.5


_COMPASS = {"north": 0, "northeast": 45, "east": 90, "southeast": 135, "south": 180, "southwest": 225, "west": 270, "northwest": 315}


def _on_facade(ss, facade, m) -> bool:
    f = facade.lower()
    if f in ("front", "back", "left", "right"):
        return ss.surface().is_initialized() and ss.surface().get().nameString().lower().endswith(f)
    if f in _COMPASS:
        az = (openstudio.radToDeg(ss.azimuth()) + m.getBuilding().northAxis()) % 360
        return min(abs(az - _COMPASS[f]), 360 - abs(az - _COMPASS[f])) <= 45
    raise ValueError("facade must be front/back/left/right or a compass direction")


@tool(edit=True)
def set_infiltration(project_id: str, ach50: float) -> dict:
    """Scale air leakage to a new ACH50 (keeps the ELA distribution between zones)."""
    with _edit(project_id, f"infiltration ACH50 {ach50}") as h:
        m = h["model"]
        b = m.getBuilding()
        old = _feature(b, "osm_agent_ach50", "double") or (store.read_json(project_id, "spec.json", {}) or {}).get("ach50")
        if not old:
            raise ValueError("current ACH50 unknown for this model")
        objs = m.getSpaceInfiltrationEffectiveLeakageAreas()
        for o in objs:
            o.setEffectiveAirLeakageArea(o.effectiveAirLeakageArea() * ach50 / old)
        b.additionalProperties().setFeature("osm_agent_ach50", float(ach50))
    return {"ok": True, "version": h["version"], "changes": f"ACH50 {old:.2f} -> {ach50:.2f} ({len(objs)} zones)"}


@tool(edit=True)
def set_internal_loads(project_id: str, lighting_scale: float = 1.0, equipment_scale: float = 1.0,
                       occupancy_scale: float = 1.0) -> dict:
    """Multiply lighting power, plug/appliance equipment power and number of people (e.g. 0.8 = -20 %)."""
    with _edit(project_id, "internal loads") as h:
        m = h["model"]
        for d in m.getLightsDefinitions():
            if d.lightingLevel().is_initialized():
                d.setLightingLevel(d.lightingLevel().get() * lighting_scale)
        for d in m.getElectricEquipmentDefinitions():
            if d.designLevel().is_initialized():
                d.setDesignLevel(d.designLevel().get() * equipment_scale)
        for d in m.getPeopleDefinitions():
            if d.numberofPeople().is_initialized():
                d.setNumberofPeople(d.numberofPeople().get() * occupancy_scale)
        desc = f"lighting x{lighting_scale}, equipment x{equipment_scale}, people x{occupancy_scale}"
        h["note"] = desc
    return {"ok": True, "version": h["version"], "changes": desc}


def _set_field(o, field: str, value) -> str:
    idd = o.iddObject()
    idx = idd.getFieldIndex(field)
    if not idx.is_initialized():
        names = [idd.getField(i).get().name() for i in range(idd.numFields()) if idd.getField(i).is_initialized()]
        raise ValueError(f"field '{field}' not in {o.iddObject().type().valueName()}; fields: {names[:40]}")
    i = idx.get()
    fld = idd.getField(i).get()
    if fld.properties().type == openstudio.IddFieldType("ObjectListType"):
        ref = [x for x in o.model().objects() if x.nameString() == str(value)]
        if not ref:
            raise ValueError(f"referenced object '{value}' not found")
        ok = o.setPointer(i, ref[0].handle())
    else:
        ok = o.setString(i, str(value))
    if not ok:
        raise ValueError(f"OpenStudio rejected {field} = {value}")
    return f"{o.nameString()}.{field} = {value}"


@tool(edit=True)
def set_object_fields(project_id: str, name: str, fields: dict, object_type: str = "") -> dict:
    """Generic edit: set IDD fields by name, e.g. {"Gas Burner Efficiency": 0.95}. For reference fields pass
    the referenced object's name. Use get_object first to see field names."""
    with _edit(project_id, f"edit {name}") as h:
        o = _find(h["model"], name, object_type or None)
        changes = [_set_field(o, k, v) for k, v in fields.items()]
        h["note"] = "; ".join(changes)[:300]
    return {"ok": True, "version": h["version"], "changes": changes}


@tool(edit=True)
def rename_object(project_id: str, name: str, new_name: str, object_type: str = "") -> dict:
    with _edit(project_id, f"rename {name}") as h:
        o = _find(h["model"], name, object_type or None)
        o.setName(new_name)
    return {"ok": True, "version": h["version"], "changes": f"{name} -> {o.nameString()}"}


# ===================================================================== weather
@tool()
def search_weather(project_id: str, query: str, province: str = "") -> dict:
    """Find CWEC2020 stations. province: onebuilding folder like 'QC_Quebec', 'ON_Ontario' (default: project's)."""
    spec = store.read_json(project_id, "spec.json", {}) or {}
    prov = province or spec.get("weather_province", "")
    if not prov:
        raise ValueError("province required, e.g. QC_Quebec, ON_Ontario, BC_British_Columbia")
    return {"province": prov, "matches": wx.search_stations(prov, query, 8)}


@tool(edit=True)
def set_weather(project_id: str, station_zip: str, province: str = "") -> dict:
    """Download a CWEC2020 station (zip name from search_weather) and attach EPW + design days."""
    spec = store.read_json(project_id, "spec.json", {}) or {}
    prov = province or spec.get("weather_province", "")
    files = wx.download_station(prov, station_zip)
    with _edit(project_id, f"weather {files.station}") as h:
        notes = wx.attach_weather(h["model"], files.epw, files.ddy)
    meta = store.load_meta(project_id)
    meta["weather"] = {"epw": str(files.epw), "ddy": str(files.ddy) if files.ddy else None, "station": files.station}
    store.save_meta(project_id, meta)
    return {"ok": True, "version": h["version"], "changes": notes}


# ===================================================================== simulation & history
@tool()
def check_model(project_id: str) -> dict:
    """Forward-translate to EnergyPlus and report errors/warnings (fast, no simulation)."""
    return sim.check_model(store.load_model(project_id))


@tool()
def run_simulation(project_id: str, period: str = "annual") -> dict:
    """Run EnergyPlus. period: annual (end uses GJ, unmet hours, comparison with HOT2000) | design_days (sizing)."""
    meta = store.load_meta(project_id)
    if meta.get("source_kind") == "plan" and not meta.get("inputs_ready") and period == "annual":
        return {"ok": False, "error": "Model inputs from the architectural plan are incomplete: the user must complete "
                                      "and confirm them in the Model tab before an annual simulation"}
    m = store.load_model(project_id)
    epw = meta.get("weather", {}).get("epw")
    rd = store.run_dir(project_id)
    res = sim.run(m, rd, period, Path(epw) if epw else None)
    spec = store.read_json(project_id, "spec.json", {}) or {}
    if res.get("ok") and period == "annual":
        res["vs_hot2000"] = sim.compare_with_hot2000(res, spec.get("hot2000_results", {}))
    res["version"] = store.current_version(project_id)
    res["run"] = rd.name
    store.save_json(project_id, "last_run.json", res)
    for old in sorted((p for p in rd.parent.iterdir() if p.is_dir()), key=lambda p: p.name)[:-3]:
        shutil.rmtree(old, ignore_errors=True)
    return {k: v for k, v in res.items() if k != "monthly_kwh"} | ({"monthly": "see the Results dashboard"} if "monthly_kwh" in res else {})


@tool(edit=True)
def regenerate_geometry(project_id: str, instructions: str) -> dict:
    """Redesign the 3D massing (plan shape, storeys, roofs, garage, window placement) with the geometry agent,
    following `instructions` (e.g. "make it an L-shape with the garage on the left", "use a hip roof"), and
    rebuild the whole model from the H2K file. Slow (1-3 min). Earlier chat edits (HVAC, schedules,
    envelope...) are NOT carried over - tell the user and re-apply them afterwards if needed."""
    from ..converter.pipeline import regenerate_geometry as regen
    return regen(project_id, instructions)


@tool()
def get_geometry_spec(project_id: str) -> dict:
    """The GeometrySpec (levels/blocks/roofs) the current model was built from, plus how well it matches H2K."""
    g = store.read_json(project_id, "geometry.json")
    if not g:
        return {"ok": False, "error": "this project was built without a stored GeometrySpec"}
    return {"spec": {k: v for k, v in g["spec"].items() if not k.startswith("_")},
            "source": (g.get("agent") or {}).get("source"), "fit": (g.get("agent") or {}).get("metrics")}


def geometry_json(model) -> dict:
    """Surfaces and sub-surfaces (building coordinates, metres) for the browser 3D viewer."""
    def pts(planar, tr):
        return [[_r(p.x(), 3), _r(p.y(), 3), _r(p.z(), 3)] for p in (tr * planar.vertices())]
    out, subs = [], []
    for s in model.getSurfaces():
        sp = _opt(s.space())
        tr = sp.transformation() if sp else openstudio.Transformation()
        zone = _opt(sp.thermalZone()) if sp else None
        cond = bool(zone and _feature(zone, "osm_agent_conditioned", "bool"))
        out.append({"name": s.nameString(), "type": s.surfaceType(), "bc": s.outsideBoundaryCondition(),
                    "space": sp.nameString() if sp else "", "category": _feature(s, "osm_agent_category") or "",
                    "conditioned": cond, "construction": _opt(s.construction()).nameString() if _opt(s.construction()) else "",
                    "vertices": pts(s, tr)})
        for ss in s.subSurfaces():
            subs.append({"name": ss.nameString(), "type": ss.subSurfaceType(), "surface": s.nameString(),
                         "vertices": pts(ss, tr)})
    for sh in model.getShadingSurfaces():
        g = _opt(sh.shadingSurfaceGroup())
        tr = g.transformation() if g else openstudio.Transformation()
        subs.append({"name": sh.nameString(), "type": "Shading", "surface": "", "vertices": pts(sh, tr)})
    return {"north_axis_deg": _r(model.getBuilding().northAxis(), 1), "surfaces": out, "subsurfaces": subs}


@tool()
def list_versions(project_id: str) -> dict:
    return {"versions": [{"n": v["n"], "note": v["note"]} for v in store.load_meta(project_id)["versions"]]}


@tool(edit=True)
def undo(project_id: str, to_version: int | None = None) -> dict:
    """Revert to the previous version (or to_version). History stays linear: a new version is created."""
    n = store.revert(project_id, to_version)
    return {"ok": True, "version": n, "changes": store.load_meta(project_id)["versions"][-1]["note"]}


@tool()
def diff_versions(project_id: str, version_a: int, version_b: int | None = None) -> dict:
    """Objects added/removed/changed between two versions (default b = current)."""
    a = store.load_model(project_id, version_a)
    b = store.load_model(project_id, version_b or store.current_version(project_id))

    def index(m):
        out = {}
        for o in m.objects():
            key = f"{o.iddObject().type().valueName().replace('OS_', '')}:{o.nameString()}"
            txt = "\n".join(_opt(o.getString(i), "") for i in range(1, o.numFields()))
            out[key] = txt
        return out
    ia, ib = index(a), index(b)
    added = sorted(set(ib) - set(ia))
    removed = sorted(set(ia) - set(ib))
    changed = sorted(k for k in set(ia) & set(ib) if ia[k] != ib[k])
    return {"added": added[:40], "removed": removed[:40], "changed": changed[:40],
            "counts": {"added": len(added), "removed": len(removed), "changed": len(changed)}}


@tool(edit=True)
def run_python(project_id: str, code: str) -> dict:
    """(Disabled unless OSM_ALLOW_PYTHON_TOOL=true.) Run Python with `model` (openstudio.model.Model),
    `openstudio` and `OS` in scope; print() output is returned; the model is saved as a new version."""
    if not config.ALLOW_PYTHON_TOOL:
        raise PermissionError("run_python is disabled on this server")
    buf = io.StringIO()
    with _edit(project_id, "python edit") as h:
        with contextlib.redirect_stdout(buf):
            exec(code, {"model": h["model"], "openstudio": openstudio, "OS": OS})  # noqa: S102 - gated by config
    return {"ok": True, "version": h["version"], "stdout": buf.getvalue()[-4000:]}


def call(tool_name: str, project_id: str, args: dict | None = None, /, **kwargs) -> dict:
    """Dispatch with uniform error handling (errors are returned, not raised, so the agent can recover)."""
    fn = TOOLS.get(tool_name)
    if fn is None:
        return {"ok": False, "error": f"unknown tool '{tool_name}'"}
    kw = {**(args or {}), **kwargs}
    kw.pop("project_id", None)
    try:
        return fn(project_id, **kw)
    except (ValueError, KeyError, store.ProjectError, PermissionError, TypeError, RuntimeError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def dumps(result: dict, max_chars: int | None = None) -> str:
    s = json.dumps(result, separators=(",", ":"), default=str)
    lim = max_chars or config.TOOL_RESULT_MAX_CHARS
    return s if len(s) <= lim else s[:lim] + '..."(truncated)"'
