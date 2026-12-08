"""H2K -> OSM pipeline.

parse -> resolve weather (uploaded EPW, or auto-download CWEC2020) -> geometry (LLM geometry agent, or the
rule-based equivalent rectangle) -> build -> save version 1.

`start_from_h2k` parses synchronously (bad files fail fast) and runs the rest in a background thread,
reporting progress in meta["status"/"progress"]; `create_from_h2k` does everything inline.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from .. import config
from ..osm_tools import project_store as store
from ..osm_tools import simulate
from . import weather as wx
from . import geometry_agent, massing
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


log = logging.getLogger(__name__)


def set_status(pid: str, status: str | None = None, progress: str | None = None, **extra) -> None:
    with store._lock(pid):
        meta = store.load_meta(pid)
        if status:
            meta["status"] = status
        if progress:
            meta.setdefault("progress", []).append(progress)
            meta["progress"] = meta["progress"][-30:]
        meta.update(extra)
        meta["updated"] = time.time()
        store.save_meta(pid, meta)


def _geometry(pid: str, h2k_bytes: bytes, spec, use_agent: bool) -> tuple[dict, dict]:
    if not use_agent:
        g = massing.box_spec(spec)
        return g, {"source": "rule-based rectangle", "metrics": massing.evaluate(spec, g)}
    set_status(pid, progress="Geometry agent: reading the H2K components")
    return geometry_agent.design(h2k_bytes, spec, progress=lambda msg: set_status(pid, progress=msg))


def _build(pid: str, spec, h2k_bytes: bytes, epw_bytes, ddy_bytes, use_agent: bool, check: bool, t0: float,
           geom: dict | None = None, info: dict | None = None, note: str = "converted from H2K",
           weather: wx.WeatherFiles | None = None) -> dict:
    if weather is not None:
        wmsg = f"Using project weather {weather.station}"
    else:
        set_status(pid, progress="Resolving weather file")
        weather, wmsg = _resolve_weather(pid, spec, epw_bytes, ddy_bytes)
    if geom is None:
        geom, info = _geometry(pid, h2k_bytes, spec, use_agent)
    geom = dict(geom, _source=(info or {}).get("source", "geometry spec"))
    set_status(pid, progress="Building the OpenStudio model")
    try:
        model, rep = build_model(spec, weather, geom)
    except massing.GeometryError as exc:
        log.warning("geometry %s failed to build (%s); falling back", geom.get("_source"), exc)
        fallback = dict(massing.box_spec(spec), _source="rule-based rectangle (fallback)")
        try:
            model, rep = build_model(spec, weather, fallback)
            geom = fallback
        except massing.GeometryError:
            model, rep = build_model(spec, weather)
            geom = {"_source": "legacy rectangle"}
        rep.warnings.append(f"Geometry could not be built ({exc}); used {geom['_source']}")
    rep.notes.insert(0, wmsg)
    version = store.save_version(pid, model, note)
    store.save_json(pid, "geometry.json", {"spec": geom, "agent": info or {}, "version": version})
    report = {"notes": rep.notes, "warnings": spec.warnings + rep.warnings, "geometry": rep.geometry,
              "geometry_agent": {k: v for k, v in (info or {}).items() if k != "metrics"},
              "hot2000_results": spec.hot2000_results, "seconds": round(time.time() - t0, 1)}
    store.save_json(pid, "report.json", report)
    chk = simulate.check_model(model) if check else None
    return {"project_id": pid, "version": version, "report": report, "check": chk}


def start_from_h2k(owner: str, name: str, h2k_bytes: bytes, epw_bytes: bytes | None = None,
                   ddy_bytes: bytes | None = None, use_agent: bool | None = None) -> dict:
    """Parse now (raises H2KParseError), build in the background. Poll the project for meta.status."""
    use_agent = config.GEOMETRY_AGENT if use_agent is None else use_agent
    spec = parse_h2k(h2k_bytes, file_id=Path(name).stem)
    pid = store.create_project(owner, name, h2k_bytes)
    store.save_json(pid, "spec.json", spec.to_dict())
    set_status(pid, "building", "H2K parsed", started=time.time())

    def work():
        try:
            _build(pid, spec, h2k_bytes, epw_bytes, ddy_bytes, use_agent, True, time.time())
            set_status(pid, "ready", "Model ready")
        except Exception as exc:  # noqa: BLE001 - surfaced to the user through meta.status
            log.exception("build failed for %s", pid)
            set_status(pid, "error", f"Build failed: {type(exc).__name__}: {exc}", error=f"{type(exc).__name__}: {exc}")

    threading.Thread(target=work, name=f"build-{pid}", daemon=True).start()
    return {"project_id": pid, "status": "building"}


def regenerate_geometry(pid: str, instructions: str, progress=None) -> dict:
    """Re-run the geometry agent with user instructions on top of the saved GeometrySpec and rebuild the model
    from the H2K file (edits made after the conversion are not carried over)."""
    t0 = time.time()
    h2k_bytes = (store.project_dir(pid) / "source.h2k").read_bytes()
    meta = store.load_meta(pid)
    spec = parse_h2k(h2k_bytes, file_id=Path(meta.get("name", "house")).stem)
    previous = (store.read_json(pid, "geometry.json") or {}).get("spec")
    if previous:
        previous = {k: v for k, v in previous.items() if not k.startswith("_")}
    geom, info = geometry_agent.design(h2k_bytes, spec, instructions=instructions, previous=previous, progress=progress)
    if info.get("source") == "fallback" and previous:
        return {"ok": False, "error": "geometry agent could not produce a valid geometry: " + str(info.get("error", ""))}
    w = meta.get("weather") or {}
    weather = None
    if w.get("epw") and Path(w["epw"]).exists():
        weather = wx.WeatherFiles(w.get("station") or "project", Path(w["epw"]),
                                  Path(w["ddy"]) if w.get("ddy") and Path(w["ddy"]).exists() else None, None)
    out = _build(pid, spec, h2k_bytes, None, None, True, False, t0, geom, info,
                 note=f"geometry regenerated: {instructions[:80]}", weather=weather)
    return {"ok": True, "version": out["version"], "geometry": out["report"]["geometry"],
            "agent": out["report"]["geometry_agent"], "warning": "earlier edits were replaced by a fresh conversion"}


def create_from_h2k(owner: str, name: str, h2k_bytes: bytes,
                    epw_bytes: bytes | None = None, ddy_bytes: bytes | None = None,
                    check: bool = True, use_agent: bool = False) -> dict:
    """Create a project from an H2K file inline. Returns {project_id, version, report, check}."""
    t0 = time.time()
    spec = parse_h2k(h2k_bytes, file_id=Path(name).stem)
    pid = store.create_project(owner, name, h2k_bytes)
    try:
        store.save_json(pid, "spec.json", spec.to_dict())
        out = _build(pid, spec, h2k_bytes, epw_bytes, ddy_bytes, use_agent, check, t0)
        set_status(pid, "ready")
    except Exception:
        store.delete_project(pid)
        raise
    return out
