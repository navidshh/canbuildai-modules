"""Model checks and EnergyPlus runs (forward-translate with the SDK, run energyplus directly, read the SQL)."""

from __future__ import annotations

import re
import sqlite3
import subprocess
import time
from pathlib import Path

import openstudio

from .. import config

OS = openstudio.model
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


def run(model: OS.Model, run_dir: Path, period: str = "annual", epw: Path | None = None) -> dict:
    """period: annual (needs EPW) | design_days (sizing periods only, fast)."""
    exe = config.ENERGYPLUS_EXE
    if not exe or not Path(exe).exists():
        return {"ok": False, "error": "EnergyPlus not found; set OSM_ENERGYPLUS_EXE"}
    if epw is None and model.weatherFile().is_initialized() and model.weatherFile().get().path().is_initialized():
        epw = Path(str(model.weatherFile().get().path().get()))
    # Kiva foundations need the EPW even for design-day runs
    if (period == "annual" or model.getFoundationKivas()) and (epw is None or not epw.exists()):
        why = "Annual simulation" if period == "annual" else "Kiva ground heat transfer (basement/slab)"
        return {"ok": False, "error": f"{why} needs a weather file; attach one with search_weather + set_weather "
                                      "or upload an EPW"}
    m = model.clone(True).to_Model()
    sc = m.getSimulationControl()
    sc.setRunSimulationforSizingPeriods(period == "design_days")
    sc.setRunSimulationforWeatherFileRunPeriods(period == "annual")
    reports = m.getOutputTableSummaryReports()
    if "AllSummary" not in [str(r) for r in reports.summaryReports()]:
        reports.addSummaryReport("AllSummary")
    run_dir.mkdir(parents=True, exist_ok=True)
    ft = openstudio.energyplus.ForwardTranslator()
    ws = ft.translateModel(m)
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
    return out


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
