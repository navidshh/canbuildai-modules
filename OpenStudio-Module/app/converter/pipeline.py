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
from . import plan_inputs as P
from .builder import build_model
from .h2k_parser import parse_h2k
from .plan_reader import read_plan, render_pdf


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
    meta = store.load_meta(pid)
    if meta.get("source_kind") == "plan":
        return _regenerate_plan(pid, meta, instructions, progress, t0)
    h2k_bytes = (store.project_dir(pid) / "source.h2k").read_bytes()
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


# ===================================================================== architectural plan (PDF) projects
def _plan_weather(pid: str, spec, ready: bool):
    """Project weather: an uploaded EPW wins; otherwise download for the entered province/city once inputs are ready."""
    meta = store.load_meta(pid)
    w = meta.get("weather") or {}
    key = [spec.weather_province, spec.weather_location]
    if w.get("epw") and Path(w["epw"]).exists() and (w.get("uploaded") or w.get("for") == key):
        return (wx.WeatherFiles(w.get("station") or "project", Path(w["epw"]),
                                Path(w["ddy"]) if w.get("ddy") and Path(w["ddy"]).exists() else None, None),
                f"Using weather {w.get('station')}")
    if not ready or not spec.weather_location:
        return None, "Weather is resolved once the location inputs are complete"
    if not config.WEATHER_AUTO_DOWNLOAD:
        return None, "Weather auto-download disabled; upload an EPW"
    files, msg = wx.resolve_for_spec(spec.weather_province, spec.weather_location)
    if files:
        meta = store.load_meta(pid)
        meta["weather"] = {"epw": str(files.epw), "ddy": str(files.ddy) if files.ddy else None, "station": files.station,
                           "for": key}
        store.save_meta(pid, meta)
    return files, msg


def _plan_build(pid: str, plan: dict, state: dict, note: str, info: dict | None = None) -> dict:
    """(Re)build the model from the stored PlanSpec + input values; inputs not entered yet use typical values so
    the 3D model can be shown while the user completes them."""
    t0 = time.time()
    meta = store.load_meta(pid)
    stem = Path(meta.get("name") or "plan").stem
    v = P.plain(state)
    g = P.geometry(plan)
    met = massing.evaluate(P.build_spec(plan, v, file_id=stem), g)
    if not met.get("ok"):
        raise massing.GeometryError("; ".join(met.get("errors") or ["invalid geometry"]))
    spec = P.build_spec(plan, v, met, file_id=stem)
    ctx = P.context(plan, met)
    rd = P.readiness(state, ctx)
    weather, wmsg = _plan_weather(pid, spec, rd["ready"])
    model, rep = build_model(spec, weather, g)
    rep.notes.insert(0, wmsg)
    version = store.save_version(pid, model, note)
    info = info or (store.read_json(pid, "geometry.json") or {}).get("agent") or {}
    store.save_json(pid, "geometry.json", {"spec": g, "agent": info, "version": version})
    store.save_json(pid, "spec.json", spec.to_dict())
    report = {"notes": rep.notes, "warnings": spec.warnings + rep.warnings, "geometry": rep.geometry,
              "geometry_agent": {k: x for k, x in info.items() if k != "check"}, "hot2000_results": {},
              "plan": {"notes": plan.get("notes") or [], "pages": info.get("pages"), "project": plan.get("project") or {}},
              "seconds": round(time.time() - t0, 1)}
    if not rd["ready"]:
        report["warnings"].insert(0, "Model inputs incomplete: envelope/HVAC values not entered yet use typical values "
                                     "until you complete them")
    store.save_json(pid, "report.json", report)
    with store._lock(pid):
        meta = store.load_meta(pid)
        meta.update(inputs_ready=rd["ready"], plan_context=ctx)
        store.save_meta(pid, meta)
    return {"project_id": pid, "version": version, "report": report, "ready": rd["ready"]}


def start_from_plan(owner: str, name: str, pdf_bytes: bytes, epw_bytes: bytes | None = None,
                    ddy_bytes: bytes | None = None, client=None) -> dict:
    """Validate the PDF now (raises PlanReadError), read the drawings + build in the background."""
    pages = render_pdf(pdf_bytes)
    pid = store.create_project(owner, name)
    (store.project_dir(pid) / "source.pdf").write_bytes(pdf_bytes)
    with store._lock(pid):
        meta = store.load_meta(pid)
        meta.update(source_kind="plan", inputs_ready=False)
        store.save_meta(pid, meta)
    if epw_bytes:
        w = store.store_weather(pid, epw_bytes, ddy_bytes, "uploaded")
        with store._lock(pid):
            meta = store.load_meta(pid)
            meta["weather"] = {**meta.get("weather", {}), **w, "uploaded": True}
            store.save_meta(pid, meta)
    set_status(pid, "building", f"PDF received ({len(pages)} page(s))", started=time.time())

    def work():
        try:
            plan, info = read_plan(pdf_bytes, progress=lambda msg: set_status(pid, progress=msg), client=client)
            store.save_json(pid, "plan.json", plan)
            state = P.from_plan(plan)
            store.save_json(pid, "inputs.json", state)
            set_status(pid, progress="Building the 3D model from the plan")
            _plan_build(pid, plan, state, "geometry read from the architectural plan", info)
            set_status(pid, "ready", "Geometry ready - complete the model inputs to run the simulation")
        except Exception as exc:  # noqa: BLE001 - surfaced to the user through meta.status
            log.exception("plan build failed for %s", pid)
            set_status(pid, "error", f"Plan reading failed: {type(exc).__name__}: {exc}", error=f"{type(exc).__name__}: {exc}")

    threading.Thread(target=work, name=f"plan-{pid}", daemon=True).start()
    return {"project_id": pid, "status": "building"}


def plan_inputs(pid: str) -> dict:
    meta = store.load_meta(pid)
    state = store.read_json(pid, "inputs.json", {"values": {}})
    plan = store.read_json(pid, "plan.json", {}) or {}
    ctx = meta.get("plan_context") or P.context(plan)
    return P.catalogue(state, ctx) | {"rebuild": meta.get("rebuild") or {}, "plan_notes": plan.get("notes") or [],
                                      "typical_note": "Typical values approximate NBC 2020 9.36 prescriptive levels for "
                                                      "new construction in the province's main climate zone"}


def update_plan_inputs(pid: str, values: dict | None, confirm: list | None, typical: str | None,
                       background: bool = True) -> dict:
    """Save input edits and rebuild the model when anything changed. Edits arriving during a rebuild are saved and
    picked up by one more rebuild pass, so the UI can save every field change immediately."""
    with store._lock(pid):
        meta = store.load_meta(pid)
        plan = store.read_json(pid, "plan.json")
        if not plan:
            return {"ok": False, "error": "the plan has not been read yet"}
        old = store.read_json(pid, "inputs.json", {"values": {}})
        ctx = meta.get("plan_context") or P.context(plan)
        state, errors = P.update(old, values, confirm, typical, ctx)
        if errors:
            return {"ok": False, "error": "; ".join(errors)}
        store.save_json(pid, "inputs.json", state)
        changed = state != old
        rb = meta.get("rebuild") or {}
        running = rb.get("status") == "running" and time.time() - rb.get("started", 0) < 300
        start = changed and not running
        if changed:
            meta["rebuild"] = {**rb, "pending": True} if running else {"status": "running", "started": time.time()}
            store.save_meta(pid, meta)

    def work():
        while True:
            status = {"status": "done", "finished": time.time()}
            try:
                _plan_build(pid, plan, store.read_json(pid, "inputs.json", {"values": {}}), "model inputs updated")
            except Exception as exc:  # noqa: BLE001
                log.exception("plan rebuild failed for %s", pid)
                status = {"status": "error", "error": f"{type(exc).__name__}: {exc}", "finished": time.time()}
            with store._lock(pid):
                m = store.load_meta(pid)
                if (m.get("rebuild") or {}).get("pending"):
                    m["rebuild"] = {"status": "running", "started": time.time()}
                    store.save_meta(pid, m)
                    continue
                m["rebuild"] = status
                store.save_meta(pid, m)
                return

    if start:
        if background:
            threading.Thread(target=work, name=f"inputs-{pid}", daemon=True).start()
        else:
            work()
    return {"ok": True, "rebuilding": changed and background} | plan_inputs(pid)


def _regenerate_plan(pid: str, meta: dict, instructions: str, progress, t0: float) -> dict:
    pdf = (store.project_dir(pid) / "source.pdf").read_bytes()
    previous = store.read_json(pid, "plan.json")
    plan, info = read_plan(pdf, progress=progress, instructions=instructions, previous=previous)
    keep = (previous or {}).get("hints")
    if keep and not plan.get("hints"):
        plan["hints"] = keep
    store.save_json(pid, "plan.json", plan)
    state = store.read_json(pid, "inputs.json", {"values": {}})
    out = _plan_build(pid, plan, state, f"geometry regenerated: {instructions[:80]}", info)
    return {"ok": True, "version": out["version"], "geometry": out["report"]["geometry"],
            "agent": out["report"]["geometry_agent"], "seconds": round(time.time() - t0, 1),
            "warning": "earlier chat edits were replaced by a rebuild from the plan + model inputs"}
