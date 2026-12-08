"""Residential HVAC templates. Each template removes nothing; call remove_hvac() first to replace a system."""

from __future__ import annotations

import openstudio

OS = openstudio.model
SYSTEMS = ("furnace", "boiler_baseboard", "electric_baseboard", "ashp_ducted", "mini_split", "ideal_loads")
FUEL_ALIASES = {"gas": "NaturalGas", "natural gas": "NaturalGas", "naturalgas": "NaturalGas", "oil": "FuelOilNo2",
                "fueloilno2": "FuelOilNo2", "propane": "Propane", "electric": "Electricity", "electricity": "Electricity",
                "wood": "OtherFuel1", "otherfuel1": "OtherFuel1"}
KEEP_ZONE_EQUIPMENT = ("OS_ZoneHVAC_EnergyRecoveryVentilator", "OS_ZoneVentilation_DesignFlowRate",
                       "OS_ZoneVentilation_WindandStackOpenArea")
M3S_PER_KW = 0.054  # ~400 cfm/ton


def fuel(name: str) -> str:
    key = (name or "").strip().lower()
    if key in FUEL_ALIASES:
        return FUEL_ALIASES[key]
    raise ValueError(f"unknown fuel '{name}'; use NaturalGas, FuelOilNo2, Propane, Electricity")


def conditioned_zones(model: OS.Model) -> list[OS.ThermalZone]:
    zones = []
    for z in model.getThermalZones():
        f = z.additionalProperties().getFeatureAsBoolean("osm_agent_conditioned")
        if (f.get() if f.is_initialized() else z.thermostatSetpointDualSetpoint().is_initialized()):
            zones.append(z)
    return sorted(zones, key=lambda z: z.nameString())


def main_zone(model: OS.Model, zones: list[OS.ThermalZone]) -> OS.ThermalZone:
    for z in zones:
        r = z.additionalProperties().getFeatureAsString("osm_agent_role")
        if r.is_initialized() and r.get() == "main":
            return z
    return max(zones, key=lambda z: z.floorArea())


def remove_hvac(model: OS.Model) -> list[str]:
    removed = []
    for loop in model.getAirLoopHVACs():
        removed.append(loop.nameString())
        loop.remove()
    for pl in model.getPlantLoops():
        if not any(c.to_WaterHeaterMixed().is_initialized() or c.to_WaterHeaterStratified().is_initialized()
                   for c in pl.supplyComponents()):
            removed.append(pl.nameString())
            pl.remove()
    for z in model.getThermalZones():
        if z.useIdealAirLoads():
            removed.append(f"{z.nameString()} ideal loads")
            z.setUseIdealAirLoads(False)
        for eq in z.equipment():
            if eq.iddObjectType().valueName() not in KEEP_ZONE_EQUIPMENT:
                removed.append(eq.nameString())
                eq.remove()
    return removed


def _fan(model, name, flow, fan_w):
    fan = OS.FanOnOff(model, model.alwaysOnDiscreteSchedule())
    fan.setName(name)
    fan.setFanTotalEfficiency(0.5)
    fan.setMotorEfficiency(0.8)
    if flow:
        fan.setMaximumFlowRate(flow)
        fan.setPressureRise(max(fan_w, 50.0) * 0.5 / flow)
    else:
        fan.setPressureRise(300.0)
    return fan


def _fuel_coil(model, fuel_name, kw, eff, steady_state=True, name="Heating coil"):
    if fuel_name == "Electricity":
        coil = OS.CoilHeatingElectric(model, model.alwaysOnDiscreteSchedule())
        coil.setEfficiency(1.0)
    else:
        coil = OS.CoilHeatingGas(model, model.alwaysOnDiscreteSchedule())
        coil.setFuelType(fuel_name)
        coil.setGasBurnerEfficiency(eff)
        coil.setOnCycleParasiticElectricLoad(0.0)
        coil.setOffCycleParasiticGasLoad(0.0)
        if steady_state:  # cycling losses on top of steady-state efficiency
            plf = OS.CurveQuadratic(model)
            plf.setName(f"{name} part-load fraction")
            plf.setCoefficient1Constant(0.95)
            plf.setCoefficient2x(0.05)
            plf.setCoefficient3xPOW2(0.0)
            plf.setMinimumValueofx(0.0)
            plf.setMaximumValueofx(1.0)
            coil.setPartLoadFractionCorrelationCurve(plf)
    coil.setName(name)
    if kw and kw > 0:
        coil.setNominalCapacity(kw * 1000)
    return coil


def _dx_cooling(model, kw, cop, flow, name="DX cooling coil"):
    c = OS.CoilCoolingDXSingleSpeed(model)
    c.setName(name)
    c.setRatedCOP(cop)
    c.setRatedSensibleHeatRatio(0.76)
    if kw and kw > 0:
        c.setRatedTotalCoolingCapacity(kw * 1000)
        c.setRatedAirFlowRate(flow or kw * M3S_PER_KW)
    return c


def _dx_heating(model, kw, cop, cutoff_c, flow, name="DX heating coil"):
    c = OS.CoilHeatingDXSingleSpeed(model)
    c.setName(name)
    c.setRatedCOP(cop)
    c.setMinimumOutdoorDryBulbTemperatureforCompressorOperation(cutoff_c)
    c.setMaximumOutdoorDryBulbTemperatureforDefrostOperation(5.0)
    if kw and kw > 0:
        c.setRatedTotalHeatingCapacity(kw * 1000)
        c.setRatedAirFlowRate(flow or kw * M3S_PER_KW)
    return c


def zone_heat_loss_weights(zones) -> dict[str, float]:
    """Duct air split ~ design heat loss coefficient per zone: envelope UA (ground contact with an
    approximate soil resistance) + ELA infiltration at a 45 K / 4.5 m/s design condition."""
    ua = {}
    for z in zones:
        total = 0.0
        for sp in z.spaces():
            for inf in sp.spaceInfiltrationEffectiveLeakageAreas():
                q = inf.effectiveAirLeakageArea() / 1000 * (inf.stackCoefficient() * 45 + inf.windCoefficient() * 4.5 ** 2) ** 0.5
                total += 1.2 * 1005 * q  # W/K (q in m3/s)
            for s in sp.surfaces():
                bc = s.outsideBoundaryCondition()
                if bc not in ("Outdoors", "Foundation", "Ground"):
                    continue
                u = s.uFactor()
                u = u.get() if u.is_initialized() and u.get() > 0 else 1.0
                if bc != "Outdoors":
                    u = 1 / (1 / u + (1.5 if s.surfaceType() == "Wall" else 4.0))
                total += s.netArea() * u
                for ss in s.subSurfaces():
                    us = ss.uFactor()
                    total += ss.grossArea() * (us.get() if us.is_initialized() else 2.0)
        ua[z.nameString()] = max(total, 1.0)
    tot = sum(ua.values())
    return {k: v / tot for k, v in ua.items()}


def _ducted(model, zones, name, unit, flow, control):
    air = OS.AirLoopHVAC(model)
    air.setName(name + " air loop")
    if flow:
        air.setDesignSupplyAirFlowRate(flow)
    ss = air.sizingSystem()
    ss.setTypeofLoadtoSizeOn("Sensible")
    ss.setDesignOutdoorAirFlowRate(0.0)
    ss.setAllOutdoorAirinCooling(False)
    ss.setAllOutdoorAirinHeating(False)
    unit.setControllingZoneorThermostatLocation(control)
    unit.setSupplyAirFanOperatingModeSchedule(model.alwaysOffDiscreteSchedule())  # cycling fan
    unit.setFanPlacement("BlowThrough")
    unit.addToNode(air.supplyOutletNode())
    weights = zone_heat_loss_weights(zones)
    for z in zones:
        term = OS.AirTerminalSingleDuctConstantVolumeNoReheat(model, model.alwaysOnDiscreteSchedule())
        term.setName(f"{z.nameString()} supply diffuser")
        if flow:
            term.setMaximumAirFlowRate(flow * weights[z.nameString()])
        air.addBranchForZone(z, term)
    return air


def furnace(model, zones, fuel_name="NaturalGas", capacity_kw=0.0, efficiency=0.92, steady_state=False, fan_w=400.0,
            cooling_kw=0.0, cooling_cop=0.0, name=None):
    fuel_name = fuel(fuel_name)
    label = name or (f"{fuel_name} furnace" + (" + central AC" if cooling_cop else ""))
    flow = capacity_kw * 1000 / (1.2 * 1005 * 40) if capacity_kw else 0.0
    if cooling_cop and cooling_kw:
        flow = max(flow, cooling_kw * M3S_PER_KW)
    unit = OS.AirLoopHVACUnitarySystem(model)
    unit.setName(label)
    unit.setSupplyFan(_fan(model, f"{label} blower", flow, fan_w))
    unit.setHeatingCoil(_fuel_coil(model, fuel_name, capacity_kw, efficiency, steady_state, f"{label} burner"))
    if cooling_cop:
        unit.setCoolingCoil(_dx_cooling(model, cooling_kw, cooling_cop, flow, f"{label} AC coil"))
    unit.setMaximumSupplyAirTemperature(60.0)
    if flow:
        unit.setSupplyAirFlowRateDuringHeatingOperation(flow)
        if cooling_cop:
            unit.setSupplyAirFlowRateDuringCoolingOperation(flow)
    unit.resetSupplyAirFlowRateMethodWhenNoCoolingorHeatingisRequired()
    _ducted(model, zones, label, unit, flow, main_zone(model, zones))
    return f"{label}: {capacity_kw or 'autosized'} kW, eff {efficiency:.2f}, serves {len(zones)} zones"


def central_ac(model, zones, cooling_kw=0.0, cooling_cop=3.0, fan_w=300.0, name=None):
    """Cooling-only ducted split AC (for houses heated by baseboards/boilers that also have central air)."""
    label = name or "Central AC"
    flow = cooling_kw * M3S_PER_KW if cooling_kw else 0.0
    unit = OS.AirLoopHVACUnitarySystem(model)
    unit.setName(label)
    unit.setSupplyFan(_fan(model, f"{label} blower", flow, fan_w))
    unit.setCoolingCoil(_dx_cooling(model, cooling_kw, cooling_cop, flow, f"{label} DX coil"))
    if flow:
        unit.setSupplyAirFlowRateDuringCoolingOperation(flow)
    unit.resetSupplyAirFlowRateMethodWhenNoCoolingorHeatingisRequired()
    _ducted(model, zones, label, unit, flow, main_zone(model, zones))
    return f"{label}: {cooling_kw or 'autosized'} kW cooling, COP {cooling_cop:.2f}, serves {len(zones)} zones"


def boiler_baseboard(model, zones, fuel_name="NaturalGas", capacity_kw=0.0, efficiency=0.85, name=None):
    fuel_name = fuel(fuel_name)
    label = name or f"{fuel_name} boiler"
    loop = OS.PlantLoop(model)
    loop.setName(f"{label} hot water loop")
    sz = loop.sizingPlant()
    sz.setLoopType("Heating")
    sz.setDesignLoopExitTemperature(80.0)
    sz.setLoopDesignTemperatureDifference(11.0)
    pump = OS.PumpVariableSpeed(model)
    pump.setName(f"{label} circulator")
    pump.addToNode(loop.supplyInletNode())
    boiler = OS.BoilerHotWater(model)
    boiler.setName(label)
    boiler.setFuelType(fuel_name)
    boiler.setNominalThermalEfficiency(efficiency)
    if capacity_kw:
        boiler.setNominalCapacity(capacity_kw * 1000)
    loop.addSupplyBranchForComponent(boiler)
    temp = OS.ScheduleConstant(model)
    temp.setName("Hot water supply 80C")
    temp.setValue(80.0)
    OS.SetpointManagerScheduled(model, temp).addToNode(loop.supplyOutletNode())
    for z in zones:
        coil = OS.CoilHeatingWaterBaseboard(model)
        coil.setName(f"{z.nameString()} hydronic baseboard coil")
        bb = OS.ZoneHVACBaseboardConvectiveWater(model, model.alwaysOnDiscreteSchedule(), coil)
        bb.setName(f"{z.nameString()} hydronic baseboard")
        loop.addDemandBranchForComponent(coil)
        bb.addToThermalZone(z)
    return f"{label}: {capacity_kw or 'autosized'} kW, eff {efficiency:.2f}, hydronic baseboards in {len(zones)} zones"


def electric_baseboard(model, zones, capacity_kw=0.0, name=None):
    total = sum(z.floorArea() for z in zones) or 1.0
    for z in zones:
        bb = OS.ZoneHVACBaseboardConvectiveElectric(model)
        bb.setName(f"{z.nameString()} {name or 'electric baseboard'}")
        if capacity_kw:
            bb.setNominalCapacity(capacity_kw * 1000 * z.floorArea() / total)
        bb.addToThermalZone(z)
    return f"Electric baseboards in {len(zones)} zones ({capacity_kw or 'autosized'} kW total)"


def ashp_ducted(model, zones, capacity_kw=0.0, heating_cop=3.0, cooling_cop=3.5, cutoff_c=-15.0,
                backup_fuel="Electricity", backup_kw=0.0, backup_efficiency=1.0, fan_w=400.0, name=None):
    label = name or "Ducted air-source heat pump"
    flow = capacity_kw * M3S_PER_KW if capacity_kw else 0.0
    if backup_kw:
        flow = max(flow, backup_kw * 1000 / (1.2 * 1005 * 40))
    unit = OS.AirLoopHVACUnitarySystem(model)
    unit.setName(label)
    unit.setSupplyFan(_fan(model, f"{label} blower", flow, fan_w))
    unit.setHeatingCoil(_dx_heating(model, capacity_kw, heating_cop, cutoff_c, flow, f"{label} heating coil"))
    unit.setCoolingCoil(_dx_cooling(model, capacity_kw, cooling_cop, flow, f"{label} cooling coil"))
    unit.setSupplementalHeatingCoil(_fuel_coil(model, fuel(backup_fuel), backup_kw, backup_efficiency, False,
                                               f"{label} backup heat"))
    unit.setMaximumSupplyAirTemperature(50.0)
    unit.setMaximumOutdoorDryBulbTemperatureforSupplementalHeaterOperation(21.0)
    if flow:
        unit.setSupplyAirFlowRateDuringHeatingOperation(flow)
        unit.setSupplyAirFlowRateDuringCoolingOperation(flow)
    unit.resetSupplyAirFlowRateMethodWhenNoCoolingorHeatingisRequired()
    _ducted(model, zones, label, unit, flow, main_zone(model, zones))
    return (f"{label}: {capacity_kw or 'autosized'} kW, COP {heating_cop:.2f}/{cooling_cop:.2f}, cutoff {cutoff_c} C, "
            f"backup {backup_fuel} {backup_kw or 'autosized'} kW")


def mini_split(model, zones, capacity_kw=0.0, heating_cop=3.0, cooling_cop=3.5, cutoff_c=-25.0,
               backup_baseboards=True, backup_kw=0.0, name=None):
    label = name or "Mini-split heat pump"
    total = sum(z.floorArea() for z in zones) or 1.0
    for z in zones:
        share = z.floorArea() / total
        kw = capacity_kw * share
        flow = kw * M3S_PER_KW if kw else 0.0
        unit = OS.AirLoopHVACUnitarySystem(model)
        unit.setName(f"{z.nameString()} {label}")
        unit.setSupplyFan(_fan(model, f"{z.nameString()} {label} fan", flow, 40.0 * max(kw, 1.0)))
        unit.setHeatingCoil(_dx_heating(model, kw, heating_cop, cutoff_c, flow, f"{z.nameString()} {label} heating"))
        unit.setCoolingCoil(_dx_cooling(model, kw, cooling_cop, flow, f"{z.nameString()} {label} cooling"))
        unit.setFanPlacement("BlowThrough")
        unit.setSupplyAirFanOperatingModeSchedule(model.alwaysOffDiscreteSchedule())
        unit.setControllingZoneorThermostatLocation(z)
        unit.setMaximumSupplyAirTemperature(50.0)
        if flow:
            unit.setSupplyAirFlowRateDuringHeatingOperation(flow)
            unit.setSupplyAirFlowRateDuringCoolingOperation(flow)
        else:
            # heating-dominated zones size the coil from the heating load; tie the flow to capacity so the
            # DX coil does not end up with a tiny cooling-load airflow (outlet below dew point)
            unit.setSupplyAirFlowRateMethodDuringCoolingOperation("FlowPerCoolingCapacity")
            unit.setDesignSupplyAirFlowRatePerUnitofCapacityDuringCoolingOperation(M3S_PER_KW / 1000.0)
            unit.setSupplyAirFlowRateMethodDuringHeatingOperation("FlowPerHeatingCapacity")
            unit.setDesignSupplyAirFlowRatePerUnitofCapacityDuringHeatingOperation(M3S_PER_KW / 1000.0)
        unit.resetSupplyAirFlowRateMethodWhenNoCoolingorHeatingisRequired()
        unit.addToThermalZone(z)
    msg = f"{label} in {len(zones)} zones ({capacity_kw or 'autosized'} kW total, COP {heating_cop:.2f}/{cooling_cop:.2f})"
    if backup_baseboards:
        msg += "; " + electric_baseboard(model, zones, backup_kw, "backup baseboard")
    return msg


def ideal_loads(model, zones):
    for z in zones:
        il = OS.ZoneHVACIdealLoadsAirSystem(model)
        il.setName(f"{z.nameString()} ideal loads")
        il.addToThermalZone(z)
    return f"Ideal air loads in {len(zones)} zones (loads only, no equipment energy)"


def add_hrv(model, zone, flow_ls, sensible_eff=0.6, fan_w=0.0, name="HRV"):
    for z in model.getThermalZones():
        for eq in z.equipment():
            if eq.iddObjectType().valueName() == "OS_ZoneHVAC_EnergyRecoveryVentilator":
                eq.remove()
    if flow_ls <= 0:
        return "HRV removed"
    flow = flow_ls / 1000
    erv = OS.ZoneHVACEnergyRecoveryVentilator(model)
    erv.setName(f"{name} {flow_ls:.0f} L/s")
    erv.setSupplyAirFlowRate(flow)
    erv.setExhaustAirFlowRate(flow)
    hx = erv.heatExchanger().to_HeatExchangerAirToAirSensibleAndLatent().get()
    hx.setNominalSupplyAirFlowRate(flow)
    # OpenStudio >= 3.8 replaced the 75 % flow effectiveness fields with curves; only the 100 % values are set
    hx.setSensibleEffectivenessat100HeatingAirFlow(sensible_eff)
    hx.setSensibleEffectivenessat100CoolingAirFlow(sensible_eff)
    hx.setLatentEffectivenessat100HeatingAirFlow(0.0)
    hx.setLatentEffectivenessat100CoolingAirFlow(0.0)
    for fan_obj in (erv.supplyAirFan(), erv.exhaustAirFan()):
        fan = fan_obj.to_FanOnOff().get()
        fan.setMaximumFlowRate(flow)
        fan.setFanTotalEfficiency(0.5)
        fan.setPressureRise(max(fan_w, 10.0) / 2 * 0.5 / flow)
    erv.addToThermalZone(zone)
    return f"HRV {flow_ls:.0f} L/s, sensible effectiveness {sensible_eff:.2f}, {fan_w:.0f} W, in {zone.nameString()}"


def describe(model: OS.Model) -> dict:
    out = {"air_loops": [], "plant_loops": [], "zone_equipment": {}, "ideal_loads_zones": []}
    for loop in model.getAirLoopHVACs():
        comps = []
        for c in loop.supplyComponents():
            t = c.iddObjectType().valueName()
            if "Node" in t or "Mixer" in t or "Splitter" in t:
                continue
            item = {"name": c.nameString(), "type": t.replace("OS_", "")}
            us = c.to_AirLoopHVACUnitarySystem()
            if us.is_initialized():
                us = us.get()
                for role, getter in (("heating", us.heatingCoil), ("cooling", us.coolingCoil),
                                     ("supplemental", us.supplementalHeatingCoil), ("fan", us.supplyFan)):
                    o = getter()
                    if o.is_initialized():
                        item[role] = _component_brief(o.get())
            comps.append(item)
        out["air_loops"].append({"name": loop.nameString(), "components": comps,
                                 "zones": [z.nameString() for z in loop.thermalZones()]})
    for pl in model.getPlantLoops():
        out["plant_loops"].append({"name": pl.nameString(), "supply": [_component_brief(c) for c in pl.supplyComponents()
                                                                     if "Node" not in c.iddObjectType().valueName()
                                                                     and "Pipe" not in c.iddObjectType().valueName()
                                                                     and "Mixer" not in c.iddObjectType().valueName()
                                                                     and "Splitter" not in c.iddObjectType().valueName()]})
    for z in model.getThermalZones():
        eqs = [_component_brief(e) for e in z.equipment()]
        if eqs:
            out["zone_equipment"][z.nameString()] = eqs
        if z.useIdealAirLoads():
            out["ideal_loads_zones"].append(z.nameString())
    return out


def _component_brief(o) -> dict:
    t = o.iddObjectType().valueName().replace("OS_", "")
    d = {"name": o.nameString(), "type": t}
    mo = o.to_ModelObject().get() if hasattr(o, "to_ModelObject") and o.to_ModelObject().is_initialized() else o
    for field in ("Nominal Capacity", "Gas Burner Efficiency", "Fuel Type", "Rated COP", "Gross Rated COP",
                  "Rated Total Heating Capacity", "Gross Rated Heating Capacity", "Rated Total Cooling Capacity",
                  "Gross Rated Total Cooling Capacity", "Nominal Thermal Efficiency", "Heater Fuel Type",
                  "Heater Thermal Efficiency", "Tank Volume", "Heater Maximum Capacity", "Maximum Flow Rate",
                  "Pressure Rise", "Supply Air Flow Rate", "Minimum Outdoor Dry-Bulb Temperature for Compressor Operation"):
        idx = mo.iddObject().getFieldIndex(field)
        if idx.is_initialized():
            v = mo.getString(idx.get())
            if v.is_initialized() and v.get():
                d[field] = v.get()
    return d
