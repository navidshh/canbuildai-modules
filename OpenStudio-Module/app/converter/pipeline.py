"""H2K -> OSM pipeline (deterministic, no LLM tokens).

parse -> resolve weather (uploaded EPW, or auto-download CWEC2020) -> build -> save version 1.
"""
from __future__ import annotations

import time
from pathlib import Path

from .. import config
from ..osm_tools import project_store as store
from ..osm_tools import simulate
from . import weather as wx
from .builder import build_model
from .h2k_parser import parse_h2k


def _resolve_weather(pid: str, spec, epw_bytes: bytes | None, ddy_bytes: bytes | None):
    if epw_bytes:
        w = store.store_weather(pid, epw_bytes, ddy_bytes, "uploaded")
        return wx.WeatherFiles("uploaded", Path(w["epw"]), Path(w["ddy"]) if w["ddy"] else None, None), "Using uploaded EPW"
    if not config.WEATHER_AUTO_DOWNLOAD:
        return None, "Weather auto-download disabled; attach an EPW"
    files, msg = wx.resolve_for_spec(spec.weather_province, spec.weather_location)
    if files:
        meta = store.load_meta(pid)
        meta["weather"] = {"epw": str(files.epw), "ddy": str(files.ddy) if files.ddy else None, "station": files.station}
        store.save_meta(pid, meta)
    return files, msg


def create_from_h2k(owner: str, name: str, h2k_bytes: bytes,
                    epw_bytes: bytes | None = None, ddy_bytes: bytes | None = None,
                    check: bool = True) -> dict:
    """Create a project from an H2K file. Returns {project_id, version, report, check}."""
    t0 = time.time()
    spec = parse_h2k(h2k_bytes, file_id=Path(name).stem)
    pid = store.create_project(owner, name, h2k_bytes)
    try:
        store.save_json(pid, "spec.json", spec.to_dict())
        weather, wmsg = _resolve_weather(pid, spec, epw_bytes, ddy_bytes)
        model, rep = build_model(spec, weather)
        rep.notes.insert(0, wmsg)
        version = store.save_version(pid, model, "converted from H2K")
        report = {"notes": rep.notes, "warnings": spec.warnings + rep.warnings, "geometry": rep.geometry,
                  "hot2000_results": spec.hot2000_results, "seconds": round(time.time() - t0, 1)}
        store.save_json(pid, "report.json", report)
        chk = simulate.check_model(model) if check else None
    except Exception:
        store.delete_project(pid)
        raise
    return {"project_id": pid, "version": version, "report": report, "check": chk}
