"""Model checks and EnergyPlus runs (forward-translate with the SDK, run energyplus directly, read the SQL)."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import time
from pathlib import Path

import openstudio

from .. import config

OS = openstudio.model
HOURLY_METERS = {"Electricity:Facility": "electricity_kwh", "NaturalGas:Facility": "natural_gas_kwh",
                 "Propane:Facility": "propane_kwh", "FuelOilNo2:Facility": "fuel_oil_kwh",
                 "Heating:EnergyTransfer": "heating_load_kwh", "Cooling:EnergyTransfer": "cooling_load_kwh"}
END_USES = {"Heating": "Heating", "Cooling": "Cooling", "WaterSystems": "Water heating", "Fans": "Fans",
            "Pumps": "Pumps", "InteriorLights": "Lighting", "ExteriorLights": "Exterior lighting",
            "InteriorEquipment": "Appliances & plugs"}
FUEL_METER = {"Electricity": "Electricity", "NaturalGas": "Natural gas", "Propane": "Propane", "FuelOilNo2": "Fuel oil"}
J_PER_KWH = 3.6e6
GJ_COLUMNS = ("Electricity", "Natural Gas", "Fuel Oil No 2", "Propane", "Other Fuel 1", "District Heating Water")


def check_model(model: OS.Model) -> dict:
    ft = openstudio.energyplus.ForwardTranslator()
    ws = ft.translateModel(model)
    errs = [e.logMessage() for e in ft.errors()]
    warns = [w.logMessage() for w in ft.warnings()]
    return {"translation_errors": len(errs), "translation_warnings": len(warns), "errors": errs[:8],
            "warnings": warns[:8], "idf_objects": len(ws.objects()),
            "zones": len(model.getThermalZones()), "surfaces": len(model.getSurfaces()),
            "weather_file": model.weatherFile().get().path().get().__str__()
            if model.weatherFile().is_initialized() and model.weatherFile().get().path().is_initialized() else None,
            "design_days": [d.nameString() for d in model.getDesignDays()]}


def _translate(m: OS.Model):
    """Forward-translate to an EnergyPlus workspace, without OpenStudio's default US life-cycle-cost escalation
    objects (unused here; each one adds a 'has no energy cost' warning)."""
    ws = openstudio.energyplus.ForwardTranslator().translateModel(m)
    lcc = ws.getObjectsByType(openstudio.IddObjectType("LifeCycleCost:UsePriceEscalation"))
    if lcc:
        ws.removeObjects(openstudio.UUIDVector([o.handle() for o in lcc]))
    return ws


def export_idf(model: OS.Model) -> str:
    """EnergyPlus input (IDF text) for an annual run, with the same outputs as the dashboard simulation.
    Run with: energyplus -w <weather.epw> in.idf"""
    m = model.clone(True).to_Model()
    sc = m.getSimulationControl()
    sc.setRunSimulationforSizingPeriods(False)
    sc.setRunSimulationforWeatherFileRunPeriods(True)
    _add_outputs(m)
    _prune_meters(m)
    reports = m.getOutputTableSummaryReports()
    if "AllSummary" not in [str(r) for r in reports.summaryReports()]:
        reports.addSummaryReport("AllSummary")
    return str(_translate(m))


def run(model: OS.Model, run_dir: Path, period: str = "annual", epw: Path | None = None) -> dict:
    """period: annual (needs EPW) | design_days (sizing periods only, fast)."""
    if epw is None and model.weatherFile().is_initialized() and model.weatherFile().get().path().is_initialized():
        epw = Path(str(model.weatherFile().get().path().get()))
    # Kiva foundations need the EPW even for design-day runs
    if (period == "annual" or model.getFoundationKivas()) and (epw is None or not epw.exists()):
        why = "Annual simulation" if period == "annual" else "Kiva ground heat transfer (basement/slab)"
        return {"ok": False, "error": f"{why} needs a weather file; attach one with search_weather + set_weather "
                                      "or upload an EPW"}
    exe = config.ENERGYPLUS_EXE
    if not exe or not Path(exe).exists():
        return {"ok": False, "error": "EnergyPlus not found; set OSM_ENERGYPLUS_EXE"}
    m = model.clone(True).to_Model()
    sc = m.getSimulationControl()
    sc.setRunSimulationforSizingPeriods(period == "design_days")
    sc.setRunSimulationforWeatherFileRunPeriods(period == "annual")
    if period == "annual":
        _add_outputs(m)
    _prune_meters(m)
    reports = m.getOutputTableSummaryReports()
    if "AllSummary" not in [str(r) for r in reports.summaryReports()]:
        reports.addSummaryReport("AllSummary")
    run_dir.mkdir(parents=True, exist_ok=True)
    ws = _translate(m)
    idf = run_dir / "in.idf"
    ws.save(openstudio.path(str(idf)), True)
    cmd = [exe, "-d", str(run_dir), "-p", "eplus"]
    if epw is not None and epw.exists():
        cmd += ["-w", str(epw)]
    cmd.append(str(idf))
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=config.SIMULATION_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"EnergyPlus timed out after {config.SIMULATION_TIMEOUT_S} s"}
    elapsed = round(time.time() - t0, 1)
    err_file = run_dir / "eplusout.err"
    err_txt = err_file.read_text(errors="ignore") if err_file.exists() else proc.stdout[-2000:]
    out = {"ok": proc.returncode == 0, "period": period, "runtime_s": elapsed, **_err_summary(err_txt)}
    sql = run_dir / "eplusout.sql"
    if sql.exists():
        out.update(_sql_results(sql, period))
        if period == "annual" and out["ok"]:
            series = _series(sql)
            (run_dir / "hourly.json").write_text(json.dumps(series["hourly"]), encoding="utf-8")
            out["monthly_kwh"] = series["monthly"]
            out["peaks"] = series["peaks"]
            out["hourly_available"] = True
    return out


def _model_fuels(m: OS.Model) -> set[str]:
    fuels = {"Electricity"}
    names = [c.fuelType() for c in m.getCoilHeatingGass()] + [b.fuelType() for b in m.getBoilerHotWaters()] + \
            [w.heaterFuelType() for w in m.getWaterHeaterMixeds()]
    for f in names:
        f = str(f).replace(" ", "")
        if f in ("NaturalGas", "Propane", "FuelOilNo2"):
            fuels.add(f)
        elif f == "FuelOil#2":
            fuels.add("FuelOilNo2")
    return fuels


def _prune_meters(m: OS.Model) -> None:
    """Drop fuel meters for fuels the model does not use (EnergyPlus warns 'invalid Key Name' for each)."""
    fuels = _model_fuels(m)
    for om in m.getOutputMeters():
        fuel = om.name().split(":")[0]
        if fuel in FUEL_METER and fuel not in fuels:
            om.remove()


def _add_outputs(m: OS.Model) -> None:
    """Hourly fuel/load meters, monthly end-use meters and hourly temperatures for the results dashboard."""
    have_m = {(o.name(), o.reportingFrequency()) for o in m.getOutputMeters()}
    fuels = _model_fuels(m)

    def meter(name, freq):
        if (name, freq) not in have_m:
            om = OS.OutputMeter(m)
            om.setName(name)
            om.setReportingFrequency(freq)
            have_m.add((name, freq))
    for name in HOURLY_METERS:
        fuel = name.split(":")[0]
        if fuel in FUEL_METER and fuel not in fuels:
            continue
        meter(name, "Hourly")
    for eu in END_USES:
        for fuel in fuels:
            if fuel == "Electricity" or eu in ("Heating", "WaterSystems"):
                meter(f"{eu}:{fuel}", "Monthly")
    have_v = {(v.variableName(), v.reportingFrequency()) for v in m.getOutputVariables()}
    for var in ("Site Outdoor Air Drybulb Temperature", "Zone Mean Air Temperature"):
        if (var, "Hourly") not in have_v:
            OS.OutputVariable(var, m).setReportingFrequency("Hourly")


def _series(sql: Path) -> dict:
    hourly: dict[str, dict] = {}
    monthly: dict[str, dict[str, list]] = {}
    with sqlite3.connect(str(sql)) as con:
        rows = con.execute(
            "SELECT d.Name, d.KeyValue, d.ReportingFrequency, d.Units, t.Month, r.Value "
            "FROM ReportData r JOIN ReportDataDictionary d ON r.ReportDataDictionaryIndex = d.ReportDataDictionaryIndex "
            "JOIN Time t ON r.TimeIndex = t.TimeIndex "
            "JOIN EnvironmentPeriods e ON t.EnvironmentPeriodIndex = e.EnvironmentPeriodIndex "
            "WHERE e.EnvironmentType = 3 AND d.ReportingFrequency IN ('Hourly', 'Monthly') ORDER BY r.TimeIndex").fetchall()
    for name, key, freq, units, month, val in rows:
        if freq == "Hourly":
            if name in HOURLY_METERS:
                hourly.setdefault(HOURLY_METERS[name], {"units": "kWh", "values": []})["values"].append(round(val / J_PER_KWH, 3))
            elif name == "Site Outdoor Air Drybulb Temperature":
                hourly.setdefault("outdoor_c", {"units": "C", "values": []})["values"].append(round(val, 2))
            elif name == "Zone Mean Air Temperature":
                hourly.setdefault(f"zone_c:{key.title()}", {"units": "C", "values": []})["values"].append(round(val, 2))
        elif freq == "Monthly" and ":" in name:
            eu, fuel = name.split(":", 1)
            if eu in END_USES and fuel in FUEL_METER:
                arr = monthly.setdefault(END_USES[eu], {}).setdefault(FUEL_METER[fuel], [0.0] * 12)
                arr[int(month) - 1] = round(arr[int(month) - 1] + val / J_PER_KWH, 1)
    monthly = {eu: f for eu, f in monthly.items() if any(sum(v) > 0.05 for v in f.values())}
    peaks = {}
    for key, label in (("electricity_kwh", "electric_demand_kw"), ("heating_load_kwh", "heating_load_kw"),
                       ("cooling_load_kwh", "cooling_load_kw"), ("natural_gas_kwh", "gas_demand_kw")):
        vals = hourly.get(key, {}).get("values") or []
        if vals and max(vals) > 0:
            i = max(range(len(vals)), key=vals.__getitem__)
            peaks[label] = {"value": round(vals[i], 2), "hour_of_year": i}
    out = hourly.get("outdoor_c", {}).get("values") or []
    if out:
        peaks["min_outdoor_c"] = round(min(out), 1)
        peaks["max_outdoor_c"] = round(max(out), 1)
    return {"hourly": hourly, "monthly": monthly, "peaks": peaks}


def _err_summary(txt: str) -> dict:
    severe = re.findall(r"\*\* Severe  \*\*(.*)", txt)
    fatal = re.findall(r"\*\*  Fatal  \*\*(.*)", txt)
    m = (re.findall(r"(\d+) Warning; (\d+) Severe Errors", txt) or [None])[-1]  # last = run total
    return {"warnings": int(m[0]) if m else None, "severe": int(m[1]) if m else len(severe),
            "fatal": [f.strip() for f in fatal][:3], "severe_messages": [s.strip() for s in severe][:5]}


def _table(cur, report, table) -> list[tuple]:
    return cur.execute(
        "SELECT RowName, ColumnName, Units, Value FROM TabularDataWithStrings "
        "WHERE ReportName=? AND TableName=? AND ReportForString='Entire Facility'", (report, table)).fetchall()


def _num(v: str) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _sql_results(sql: Path, period: str) -> dict:
    out: dict = {}
    with sqlite3.connect(str(sql)) as con:
        cur = con.cursor()
        if period == "annual":
            end_uses: dict[str, dict] = {}
            for row, col, units, val in _table(cur, "AnnualBuildingUtilityPerformanceSummary", "End Uses"):
                v = _num(val)
                if v and col in GJ_COLUMNS and units == "GJ":
                    end_uses.setdefault(row, {})[col] = round(v, 2)
            out["end_uses_gj"] = end_uses
            for row, col, units, val in _table(cur, "AnnualBuildingUtilityPerformanceSummary", "Site and Source Energy"):
                if row == "Total Site Energy" and col == "Total Energy":
                    out["total_site_energy_gj"] = round(_num(val) or 0, 2)
            for row, col, units, val in _table(cur, "SystemSummary", "Time Setpoint Not Met"):
                if row == "Facility":
                    out.setdefault("unmet_hours", {})[col] = _num(val)
                elif col in ("During Heating", "During Cooling"):
                    out.setdefault("unmet_hours_by_zone", {}).setdefault(row.title(), {})[col] = _num(val)
        sizing = {}
        for table in ("Zone Sensible Heating", "Zone Sensible Cooling"):
            rows = cur.execute(
                "SELECT RowName, Units, Value FROM TabularDataWithStrings WHERE ReportName='HVACSizingSummary' "
                "AND TableName=? AND ColumnName='User Design Load'", (table,)).fetchall()
            sizing[table.split()[-1].lower() + "_w"] = {r: round(_num(v) or 0) for r, u, v in rows}
        out["design_loads"] = sizing
        peak = cur.execute(
            "SELECT RowName, ColumnName, Value FROM TabularDataWithStrings WHERE ReportName='DemandEndUseComponentsSummary' "
            "AND TableName='End Uses' AND RowName='Heating'").fetchall()
        if peak:
            out["peak_heating_demand_w"] = {c: _num(v) for _, c, v in peak if _num(v)}
    return out


def compare_with_hot2000(results: dict, h2k: dict) -> dict:
    """Side-by-side annual totals (GJ) against the HOT2000 results stored in the H2K file."""
    if not h2k or "end_uses_gj" not in results:
        return {}
    eu = results["end_uses_gj"]
    heating = sum(eu.get("Heating", {}).values())
    water = sum(eu.get("Water Systems", {}).values())
    return {"space_heating_gj": {"osm": round(heating, 1), "hot2000": round(h2k.get("space_heating_gj", 0), 1)},
            "hot_water_gj": {"osm": round(water, 1), "hot2000": round(h2k.get("hot_water_gj", 0), 1)},
            "total_gj": {"osm": results.get("total_site_energy_gj"), "hot2000": round(h2k.get("total_gj", 0), 1)}}
