"""Parse a HOT2000 (.h2k, XML) file into a language-independent BuildingSpec.

Only element types, codes and numeric attributes are used (never user labels), so French/English
files and any house layout parse the same way. Units: m, m2, m3, W, kW, L, RSI (m2K/W), U (W/m2K).
"""

from __future__ import annotations

import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

COMPASS = {"south": 180.0, "southeast": 135.0, "east": 90.0, "northeast": 45.0,
           "north": 0.0, "northwest": 315.0, "west": 270.0, "southwest": 225.0}
# HOT2000 weather-region names -> climate.onebuilding.org province folders
PROVINCES = {"BRITISH": "BC_British_Columbia", "ALBERTA": "AB_Alberta", "SASK": "SK_Saskatchewan",
             "MANITOBA": "MB_Manitoba", "ONTARIO": "ON_Ontario", "QU": "QC_Quebec", "NEW BRUNSWICK": "NB_New_Brunswick",
             "NOVA SCOTIA": "NS_Nova_Scotia", "PRINCE": "PE_Prince_Edward_Island", "NEWFOUNDLAND": "NL_Newfoundland_and_Labrador",
             "YUKON": "YT_Yukon", "NORTHWEST": "NT_Northwest_Territories", "NUNAVUT": "NU_Nunavut"}
PROVINCE_BY_CODE = {1: "BC_British_Columbia", 2: "AB_Alberta", 3: "SK_Saskatchewan", 4: "MB_Manitoba", 5: "ON_Ontario",
                    6: "QC_Quebec", 7: "NB_New_Brunswick", 8: "NS_Nova_Scotia", 9: "PE_Prince_Edward_Island",
                    10: "NL_Newfoundland_and_Labrador", 11: "YT_Yukon", 12: "NT_Northwest_Territories", 13: "NU_Nunavut"}
FUELS = {"electric": "Electricity", "natural gas": "NaturalGas", "oil": "FuelOilNo2", "propane": "Propane",
         "wood": "OtherFuel1", "mixed wood": "OtherFuel1"}


class H2KParseError(ValueError):
    pass


@dataclass
class Surface:
    kind: str                 # wall | header | ceiling | exposed_floor
    area: float
    rsi: float
    height: float = 0.0
    perimeter: float = 0.0
    ceiling_type: str = ""    # attic/gable, cathedral, flat ...
    label: str = ""
    h2k_id: str = ""
    adjacent: bool = False    # wall next to an enclosed unconditioned space (garage) / floor over one
    slope: float = 0.0        # ceilings: roof rise/run


@dataclass
class Opening:
    kind: str                 # window | door
    width: float
    height: float
    count: int
    u: float
    shgc: float = 0.0
    azimuth: float | None = None  # compass bearing of the outward normal; None = unknown
    overhang: float = 0.0
    level: str = "above"      # above | foundation
    h2k_id: str = ""
    parent: str = ""          # H2K id of the host wall / foundation component (doors' windows -> the wall)
    header: float = 0.0       # height of the overhang above the window head (m)

    @property
    def area(self) -> float:
        return self.width * self.height * self.count


@dataclass
class Foundation:
    kind: str                 # basement | walkout | crawlspace | slab
    area: float
    perimeter: float
    exposed_perimeter: float
    wall_height: float        # total foundation wall height (m)
    depth: float              # depth below grade (m)
    wall_rsi: float           # added insulation (interior + exterior), excl. concrete
    slab_rsi: float           # insulation added to slab
    floor_above_rsi: float    # floor between foundation and main floor
    header_rsi: float
    header_height: float
    heated: bool
    approximate: bool = False


@dataclass
class Hvac:
    heating: str              # furnace | boiler | baseboard | combo
    heating_fuel: str         # OpenStudio fuel name
    heating_kw: float
    heating_eff: float        # fraction (AFUE or steady state)
    steady_state: bool
    fan_w: float
    cooling: str              # none | central_ac | ashp | mini_split | gshp | wshp
    cooling_kw: float = 0.0
    cooling_cop: float = 3.0
    hp_heating_kw: float = 0.0
    hp_heating_cop: float = 0.0
    hp_cutoff_c: float = -25.0
    equipment_type: str = ""


@dataclass
class Ventilator:
    kind: str                 # hrv | exhaust | supply | dryer | bathroom | kitchen | utility
    supply_ls: float
    exhaust_ls: float
    fan_w: float
    minutes_per_day: float
    sensible_eff: float = 0.0  # HRV sensible recovery at 0 C (fraction)


@dataclass
class HotWater:
    fuel: str
    tank_type: str
    volume_l: float
    energy_factor: float
    location: str
    cop: float = 0.0          # heat pump water heaters: H2K heatPumpCoefficient


@dataclass
class BuildingSpec:
    file_id: str
    year_built: int
    house_type: str
    storeys_label: str
    front_azimuth: float | None
    hfa_above: float
    hfa_below: float
    volume: float
    ach50: float
    ela10_cm2: float
    heat_day_c: float
    heat_night_c: float
    setback_hours: float
    cool_c: float
    basement_heat_c: float
    crawl_heated: bool
    weather_province: str
    weather_location: str
    hdd: float
    walls: list[Surface] = field(default_factory=list)
    ceilings: list[Surface] = field(default_factory=list)
    exposed_floors: list[Surface] = field(default_factory=list)
    foundations: list[Foundation] = field(default_factory=list)
    openings: list[Opening] = field(default_factory=list)
    hvac: Hvac | None = None
    ventilators: list[Ventilator] = field(default_factory=list)
    hfa_estimated: bool = False
    hot_water: HotWater | None = None
    occupants: float = 3.0
    lighting_kwh_day: float = 2.6
    appliance_kwh_day: float = 6.0
    other_kwh_day: float = 6.0
    exterior_kwh_day: float = 0.0
    dhw_l_day: float = 150.0
    dhw_temp_c: float = 55.0
    basement_gain_fraction: float = 0.15
    hot2000_results: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- helpers
def _norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return " ".join(s.lower().replace("-", " ").split())


def _f(e: ET.Element | None, attr: str, default: float = 0.0) -> float:
    if e is None:
        return default
    try:
        return float(e.get(attr, default))
    except (TypeError, ValueError):
        return default


def _en(e: ET.Element | None, path: str) -> str:
    return (e.findtext(f"{path}/English") if e is not None else "") or ""


def _azimuth(e: ET.Element) -> float | None:
    return COMPASS.get(_norm(_en(e, "FacingDirection")).replace(" ", ""))


def _fuel(text: str) -> str:
    t = _norm(text)
    for k, v in FUELS.items():
        if t.startswith(k):
            return v
    return "Electricity" if "elec" in t else "NaturalGas"


def _composite_rsi(e: ET.Element | None) -> float:
    """Effective RSI of an added-insulation element (area-weighted composite sections, else nominal)."""
    if e is None:
        return 0.0
    secs = e.findall("Composite/Section")
    if secs:
        tot = sum(_f(s, "percentage", 100) for s in secs) or 100.0
        return sum(_f(s, "rsi", _f(s, "nominalRsi")) * _f(s, "percentage", 100) for s in secs) / tot
    return _f(e, "nominalInsulation")


def _openings(parent: ET.Element, level: str, spec: BuildingSpec, host: str | None = None) -> None:
    host = host if host is not None else parent.get("id", "")
    comps = parent.find("Components")
    if comps is None:
        return
    for w in comps.findall("Window"):
        m = w.find("Measurements")
        rsi = _f(w.find("Construction/Type"), "rValue")
        if m is None or rsi <= 0:
            spec.warnings.append("Window without size/RSI skipped")
            continue
        spec.openings.append(Opening("window", _f(m, "width") / 1000, _f(m, "height") / 1000,
                                     int(_f(w, "number", 1)) or 1, 1 / rsi, _f(w, "shgc", 0.5),
                                     _azimuth(w), _f(m, "overhangWidth"), level, w.get("id", ""), host,
                                     _f(m, "headerHeight")))
    for d in comps.findall("Door"):
        m = d.find("Measurements")
        rsi = _f(d, "rValue") or _f(d.find("Construction/Type"), "value", 0.5)
        spec.openings.append(Opening("door", _f(m, "width"), _f(m, "height"), 1, 1 / max(rsi, 0.1),
                                     azimuth=_azimuth(d) or _azimuth(parent), level=level, h2k_id=d.get("id", ""),
                                     parent=host))
        _openings(d, level, spec, host)  # windows in doors
    for h in comps.findall("FloorHeader"):
        m = h.find("Measurements")
        if level == "above":
            spec.walls.append(Surface("header", _f(m, "height") * _f(m, "perimeter"),
                                      _f(h.find("Construction/Type"), "rValue", 1.0), _f(m, "height"), _f(m, "perimeter")))


def _foundation(e: ET.Element, kind: str, spec: BuildingSpec, temps: ET.Element | None) -> Foundation:
    floor_m = e.find("Floor/Measurements")
    wall_m = e.find("Wall/Measurements")
    approx = False
    if kind == "walkout":
        m = e.find("Measurements")
        l1, l2, l3 = _f(m, "l1"), _f(m, "l2"), _f(m, "l3")
        width = l3 if l3 > 0 else l2
        area, perim = l1 * width, 2 * (l1 + width)
        height = _f(m, "height", 2.4)
        depth = sum(_f(m, k) for k in ("d1", "d2", "d3", "d4")) / 4
        approx = True
    else:
        area, perim = _f(floor_m, "area"), _f(floor_m, "perimeter")
        if area <= 0 and _f(floor_m, "width") > 0 and _f(floor_m, "length") > 0:
            w, ln = _f(floor_m, "width"), _f(floor_m, "length")
            area, perim = w * ln, perim or 2 * (w + ln)
        height = _f(wall_m, "height", 0.0 if kind == "slab" else 2.4)
        depth = _f(wall_m, "depth", 0.0)
    wc = e.find("Wall/Construction")
    if kind == "crawlspace":
        wall_rsi = _f(wc.find("Type") if wc is not None else None, "nominalInsulation")
    else:
        wall_rsi = (_composite_rsi(wc.find("InteriorAddedInsulation")) +
                    _composite_rsi(wc.find("ExteriorAddedInsulation"))) if wc is not None else 0.0
    fc = e.find("Floor/Construction")
    hdrs = e.findall("Components/FloorHeader")
    hdr_area = sum(_f(h.find("Measurements"), "height") * _f(h.find("Measurements"), "perimeter") for h in hdrs)
    hdr_ua = sum(_f(h.find("Measurements"), "height") * _f(h.find("Measurements"), "perimeter")
                 / max(_f(h.find("Construction/Type"), "rValue", 1.0), 0.1) for h in hdrs)
    hdr_h = max((_f(h.find("Measurements"), "height") for h in hdrs), default=0.0)
    if kind in ("basement", "walkout"):
        heated = (temps is None) or temps.find("Basement") is None or temps.find("Basement").get("heated", "true") == "true"
    elif kind == "crawlspace":
        heated = spec.crawl_heated
    else:
        heated = True
    return Foundation(kind, area, perim, _f(e, "exposedSurfacePerimeter", perim), height, min(depth, height) if height else 0.0,
                      wall_rsi, _f(fc.find("AddedToSlab") if fc is not None else None, "rValue"),
                      _f(fc.find("FloorsAbove") if fc is not None else None, "rValue", 0.7),
                      (hdr_area / hdr_ua) if hdr_ua > 0 else 1.0, hdr_h, heated, approx)


def _hvac(house: ET.Element, spec: BuildingSpec) -> Hvac:
    hc = house.find("HeatingCooling")
    t1 = hc.find("Type1") if hc is not None else None
    if t1 is None:
        spec.warnings.append("No Type1 heating system; using electric baseboards")
        return Hvac("baseboard", "Electricity", 0.0, 1.0, True, 0.0, "none")
    fans = t1.find("FansAndPump")
    fan_w = _f(fans.find("Power") if fans is not None else None, "high", 0.0)
    kind, fuel, kw, eff, ss, etype = "baseboard", "Electricity", 0.0, 1.0, True, ""
    for tag, k in (("Furnace", "furnace"), ("Boiler", "boiler"), ("ComboHeatDhw", "combo"), ("Baseboards", "baseboard")):
        e = t1.find(tag)
        if e is None:
            continue
        kind = k
        sp = e.find("Specifications")
        kw = _f(sp.find("OutputCapacity") if sp is not None else None, "value")
        eff = _f(sp, "efficiency", 100) / 100
        ss = (sp.get("isSteadyState", "true") == "true") if sp is not None else True
        fuel = _fuel(_en(e, "Equipment/EnergySource")) if k != "baseboard" else "Electricity"
        etype = _en(e, "Equipment/EquipmentType")
        break
    h = Hvac(kind, fuel, kw, max(min(eff, 1.0), 0.3), ss, fan_w if kind in ("furnace", "combo") else 0.0, "none",
             equipment_type=etype)
    t2 = hc.find("Type2")
    if t2 is not None:
        ac, hp = t2.find("AirConditioning"), next((t2.find(t) for t in ("AirHeatPump", "GroundHeatPump", "WaterHeatPump")
                                                   if t2.find(t) is not None), None)
        if ac is not None:
            sp = ac.find("Specifications")
            h.cooling, h.cooling_kw = "central_ac", _f(sp.find("RatedCapacity") if sp is not None else None, "value")
            h.cooling_cop = _cop(sp.find("Efficiency") if sp is not None else None, seer=True)
        elif hp is not None:
            sp = hp.find("Specifications")
            h.cooling = {"AirHeatPump": "ashp", "GroundHeatPump": "gshp", "WaterHeatPump": "wshp"}[hp.tag]
            if hp.tag == "AirHeatPump" and "ductless" in _norm(_en(hp, "Equipment/Type")):
                h.cooling = "mini_split"
            h.hp_heating_kw = _f(sp.find("OutputCapacity") if sp is not None else None, "value")
            h.cooling_kw = h.hp_heating_kw
            h.hp_heating_cop = _cop(sp.find("HeatingEfficiency") if sp is not None else None, seer=False)
            h.cooling_cop = _cop(sp.find("CoolingEfficiency") if sp is not None else None, seer=True)
            h.hp_cutoff_c = _f(hp.find("Temperature/CutoffType"), "value", -25.0)
            if "heating" not in _norm(_en(hp, "Equipment/Function")):
                h.hp_heating_kw = 0.0
    return h


def _cop(e: ET.Element | None, seer: bool) -> float:
    v = _f(e, "value")
    if v <= 0:
        return 3.0 if seer else 2.5
    if e.get("isCop", "false") == "true":
        return v
    return v * 0.875 / 3.412 if seer else v / 3.412 * 1.1  # SEER -> EER -> COP; HSPF -> seasonal COP (approx.)


def _ventilation(house: ET.Element, spec: BuildingSpec) -> None:
    v = house.find("Ventilation")
    if v is None:
        return
    whole_min = _f(v.find("WholeHouse/OperationSchedule"), "value", 1440)
    for e in _children(v.find("WholeHouseVentilatorList")):
        kind = "hrv" if e.tag == "Hrv" else ("supply" if _f(e, "supplyFlowrate") > 0 and _f(e, "exhaustFlowrate") == 0 else "exhaust")
        spec.ventilators.append(Ventilator(kind, _f(e, "supplyFlowrate"), _f(e, "exhaustFlowrate"), _f(e, "fanPower1"),
                                           whole_min, _f(e, "efficiency1") / 100 if e.tag == "Hrv" else 0.0))
    for e in _children(v.find("SupplementalVentilatorList")):
        t = _norm(_en(e, "VentilatorType")) or _norm(e.tag)
        kind = ("dryer" if "dryer" in t or e.tag == "Dryer" else "bathroom" if "bath" in t
                else "kitchen" if ("range" in t or "kitchen" in t) else "utility")
        spec.ventilators.append(Ventilator(kind, _f(e, "supplyFlowrate"), _f(e, "exhaustFlowrate"), _f(e, "fanPower1"),
                                           _f(e.find("OperationSchedule"), "value", 60)))


def _results(root: ET.Element) -> dict:
    """HOT2000 annual results (GJ) of the first result set, for validation against the OpenStudio run."""
    res = root.find("AllResults/Results")
    if res is None:
        return {}
    a = res.find("Annual")
    out = {"house_code": res.get("houseCode", "")}
    cons = a.find("Consumption") if a is not None else None
    if cons is not None:
        out["total_gj"] = _f(cons, "total")
        for tag in ("Electrical", "NaturalGas", "Oil", "Propane", "Wood"):
            out[f"{tag.lower()}_gj"] = _f(cons.find(tag), "total")
        out["space_heating_gj"] = _f(cons.find("SpaceHeating"), "total")
        out["hot_water_gj"] = _f(cons.find("HotWater"), "total")
    if a is not None:
        out["gross_heating_load_gj"] = _f(a.find("Load"), "grossHeating")
        out["heat_loss_gj"] = {k: round(float(v), 3) for k, v in (a.find("HeatLoss").attrib.items() if a.find("HeatLoss") is not None else [])
                               if _is_num(v)}
    other = res.find("Other")
    if other is not None:
        out["design_heat_loss_w"] = _f(other, "designHeatLossRate")
        out["design_cool_load_w"] = _f(other, "designCoolLossRate")
    return out


def _children(e: ET.Element | None) -> list[ET.Element]:
    return list(e) if e is not None else []


def _is_num(v: str) -> bool:
    try:
        float(v)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------- main entry
def parse_h2k(source: str | Path | bytes, file_id: str | None = None) -> BuildingSpec:
    try:
        root = ET.fromstring(source) if isinstance(source, bytes) else ET.parse(source).getroot()
    except ET.ParseError as exc:
        raise H2KParseError(f"Not a valid H2K/XML file: {exc}") from exc
    house = root.find("House")
    if house is None or house.find("Components") is None:
        raise H2KParseError("H2K file has no House/Components section")
    comps = house.find("Components")
    spec_e = house.find("Specifications")
    temps = house.find("Temperatures")
    mf = temps.find("MainFloors") if temps is not None else None
    nai = house.find("NaturalAirInfiltration/Specifications")
    weather = root.find("ProgramInformation/Weather")
    region_txt = _norm(_en(weather, "Region")).upper()
    province = next((v for k, v in PROVINCES.items() if region_txt.startswith(k)), None) \
        or PROVINCE_BY_CODE.get(int(_f(weather.find("Region") if weather is not None else None, "code", 0)), "")
    hfa = spec_e.find("HeatedFloorArea") if spec_e is not None else None
    spec = BuildingSpec(
        file_id=file_id or (Path(source).stem if isinstance(source, (str, Path)) else "house"),
        year_built=int(_f(spec_e.find("YearBuilt") if spec_e is not None else None, "value", 0)),
        house_type=_en(spec_e, "HouseType"), storeys_label=_en(spec_e, "Storeys"),
        front_azimuth=_azimuth(spec_e) if spec_e is not None else None,
        hfa_above=_f(hfa, "aboveGrade"), hfa_below=_f(hfa, "belowGrade"),
        volume=_f(nai.find("House") if nai is not None else None, "volume"),
        ach50=_f(nai.find("BlowerTest") if nai is not None else None, "airChangeRate", 5.0),
        ela10_cm2=_f(nai.find("BlowerTest") if nai is not None else None, "leakageArea"),
        heat_day_c=_f(mf, "daytimeHeatingSetPoint", 21), heat_night_c=_f(mf, "nighttimeHeatingSetPoint", 18),
        setback_hours=_f(mf, "nighttimeSetbackDuration", 8), cool_c=_f(mf, "coolingSetPoint", 25),
        basement_heat_c=_f(temps.find("Basement") if temps is not None else None, "heatingSetPoint", 19),
        crawl_heated=(temps is not None and temps.find("Crawlspace") is not None
                      and temps.find("Crawlspace").get("heated") == "true"),
        weather_province=province, weather_location=(_en(weather, "Location") or "").strip(),
        hdd=_f(weather, "heatingDegreeDay", 4500),
    )
    for w in comps.findall("Wall"):
        m = w.find("Measurements")
        h, p = _f(m, "height"), _f(m, "perimeter")
        spec.walls.append(Surface("wall", h * p, _f(w.find("Construction/Type"), "rValue", 2.0), h, p,
                                  label=(w.findtext("Label") or "").strip(), h2k_id=w.get("id", ""),
                                  adjacent=w.get("adjacentEnclosedSpace") == "true"))
        _openings(w, "above", spec)
    for c in comps.findall("Ceiling"):
        spec.ceilings.append(Surface("ceiling", _f(c.find("Measurements"), "area"),
                                     _f(c.find("Construction/CeilingType"), "rValue", 5.0),
                                     ceiling_type=_en(c.find("Construction"), "Type"),
                                     label=(c.findtext("Label") or "").strip(), h2k_id=c.get("id", ""),
                                     slope=_f(c.find("Measurements/Slope"), "value")))
    for fl in comps.findall("Floor"):
        spec.exposed_floors.append(Surface("exposed_floor", _f(fl.find("Measurements"), "area"),
                                           _f(fl.find("Construction/Type"), "rValue", 2.0),
                                           label=(fl.findtext("Label") or "").strip(), h2k_id=fl.get("id", ""),
                                           adjacent=fl.get("adjacentEnclosedSpace") == "true"))
    for tag, kind in (("Basement", "basement"), ("Walkout", "walkout"), ("Crawlspace", "crawlspace"), ("Slab", "slab")):
        for e in comps.findall(tag):
            fnd = _foundation(e, kind, spec, temps)
            if fnd.area > 0:
                spec.foundations.append(fnd)
            _openings(e, "foundation", spec)
            if fnd.approximate:
                spec.warnings.append(f"{kind} geometry approximated from walkout dimensions")
    spec.hvac = _hvac(house, spec)
    _ventilation(house, spec)

    dhw = comps.find("HotWater/Primary")
    if dhw is not None and "not applicable" not in _norm(_en(dhw, "EnergySource")):
        spec.hot_water = HotWater(_fuel(_en(dhw, "EnergySource")), _en(dhw, "TankType"),
                                  _f(dhw.find("TankVolume"), "value", 180), _f(dhw.find("EnergyFactor"), "value", 0.6),
                                  _en(dhw, "TankLocation"))
        if "heat pump" in _norm(spec.hot_water.tank_type):
            spec.hot_water.cop = _f(dhw, "heatPumpCoefficient", 2.5) or 2.5
    elif spec.hvac.heating == "combo":
        combo = house.find("HeatingCooling/Type1/ComboHeatDhw/ComboTankAndPump")
        spec.hot_water = HotWater(spec.hvac.heating_fuel, "Combo", _f(combo.find("TankCapacity") if combo is not None else None,
                                                                         "value", 150), spec.hvac.heating_eff, "Basement")

    base = house.find("BaseLoads")
    if base is not None:
        occ = base.find("Occupancy")
        if occ is not None:
            spec.occupants = sum(_f(occ.find(k), "occupants") for k in ("Adults", "Children", "Infants")) or 3.0
        s = base.find("Summary")
        if s is not None:
            spec.lighting_kwh_day = _f(s, "lighting", 2.6)
            spec.appliance_kwh_day = _f(s, "electricalAppliances", 6.0)
            spec.other_kwh_day = _f(s, "otherElectric", 6.0)
            spec.exterior_kwh_day = _f(s, "exteriorUse", 0.0)
            spec.dhw_l_day = _f(s, "hotWaterLoad", 150)
        spec.dhw_temp_c = _f(base.find("WaterUsage"), "temperature", 55)
        spec.basement_gain_fraction = _f(base, "basementFractionOfInternalGains", 0.15)
    spec.hot2000_results = _results(root)
    if not spec.foundations:
        spec.warnings.append("No foundation found; a slab-on-grade footprint is assumed")
    if spec.hfa_above < 1 and spec_e is not None:
        spec.hfa_above, spec.hfa_below = _f(spec_e, "aboveGradeHeatedFloorArea"), _f(spec_e, "belowGradeHeatedFloorArea")
    if spec.hfa_above < 1 and spec.volume > 0:
        _estimate_hfa(spec)
    return spec


def _estimate_hfa(spec: BuildingSpec) -> None:
    """Older H2K files carry no heated floor area: estimate it from the volume, wall heights and basements."""
    bsm = [f for f in spec.foundations if f.kind in ("basement", "walkout")]
    spec.hfa_below = round(sum(f.area for f in bsm), 1)
    b_vol = sum(f.area * (f.wall_height or 2.4) for f in bsm)
    walls = [w for w in spec.walls if w.kind == "wall" and w.area > 0]
    h = sum(w.height * w.area for w in walls) / sum(w.area for w in walls) if walls else 2.44
    spec.hfa_above = round(max(spec.volume - b_vol, 0.3 * spec.volume) / (h + 0.3), 1)
    spec.hfa_estimated = True
    spec.warnings.append(f"H2K file has no heated floor area; estimated {spec.hfa_above:.0f} m2 above grade and "
                         f"{spec.hfa_below:.0f} m2 below grade from the house volume")
