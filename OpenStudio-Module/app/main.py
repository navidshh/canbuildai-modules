"""OpenStudio agent API: H2K -> OSM conversion, chat editing (Bedrock + MCP), direct tool calls, MCP over HTTP."""
from __future__ import annotations

import contextlib
import json
import threading
import time
from pathlib import Path

import anyio
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from . import config
from .agent.bedrock_agent import OsmAgent
from .auth import current_user
from .converter.h2k_parser import H2KParseError
from .converter.pipeline import plan_inputs, set_status, start_from_h2k, start_from_plan, update_plan_inputs
from .converter.plan_reader import PlanReadError
from .osm_tools import project_store as store
from .osm_tools import report as R
from .osm_tools import tools as T

mcp_http = None
if config.ENABLE_MCP_HTTP:
    from mcp.server.transport_security import TransportSecuritySettings

    from .mcp_server import build_server

    # Deployed (Cognito on): every call carries a bearer token and the Host is the ALB/API Gateway name, so
    # DNS-rebinding protection is off. Local unauthenticated dev server: only accept localhost Host headers.
    _local_hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*"]
    mcp_http = build_server(stateless_http=True, streamable_http_path="/",
                            transport_security=TransportSecuritySettings(
                                enable_dns_rebinding_protection=not config.COGNITO_USER_POOL_ID,
                                allowed_hosts=_local_hosts,
                                allowed_origins=["http://localhost:*", "http://127.0.0.1:*"]))


@contextlib.asynccontextmanager
async def lifespan(_app):
    config.PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    if mcp_http is None:
        yield
        return
    async with mcp_http.session_manager.run():
        yield


app = FastAPI(title="OpenStudio Agent API", version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"], expose_headers=["Content-Disposition"])
if mcp_http is not None:
    app.mount("/mcp", mcp_http.streamable_http_app())

    class _McpNoRedirect:
        """API Gateway drops the trailing slash; serve /mcp directly instead of redirecting to the internal ALB host."""

        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and scope["path"] == "/mcp":
                scope = dict(scope, path="/mcp/", raw_path=b"/mcp/")
            await self.inner(scope, receive, send)

    app.add_middleware(_McpNoRedirect)

agent = OsmAgent()
MAX_BYTES = config.MAX_UPLOAD_MB * 1024 * 1024


class ChatIn(BaseModel):
    message: str
    tier: str | None = None  # force query|edit|complex (skip routing)


class SimIn(BaseModel):
    period: str = "annual"
    wait: bool = False  # False: run in the background and poll GET .../simulate (API Gateway 29 s limit)


class UndoIn(BaseModel):
    to_version: int | None = None


class InputsIn(BaseModel):
    values: dict = {}
    confirm: list[str] = []
    typical: str | None = None  # fill empty fields of a section (site|envelope|hvac|dhw|all) with typical values


def _project(pid: str, user: str) -> dict:
    try:
        return store.check_owner(pid, user)
    except store.ProjectError as exc:
        raise HTTPException(404, str(exc)) from exc


def _ready(pid: str, user: str) -> dict:
    meta = _project(pid, user)
    if not meta["versions"]:
        raise HTTPException(409, "the model is still being converted" if meta.get("status") == "building"
                            else f"the conversion failed: {meta.get('error', 'unknown error')}")
    return meta


async def _read(f: UploadFile | None) -> bytes | None:
    if f is None:
        return None
    data = await f.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f"{f.filename} exceeds {config.MAX_UPLOAD_MB} MB")
    return data


def _tool(tool_name: str, pid: str, kw: dict) -> dict:
    r = T.call(tool_name, pid, kw)
    if isinstance(r, dict) and r.get("ok") is False:
        raise HTTPException(400, r.get("error"))
    return r


@app.get("/health")
def health():
    return {"status": "ok", "energyplus": bool(config.ENERGYPLUS_EXE)}


@app.get("/api/osm/projects")
def list_projects(user: str = Depends(current_user)):
    return store.list_projects(user)


@app.post("/api/osm/projects")
async def create_project(h2k: UploadFile | None = File(None), plan: UploadFile | None = File(None),
                         epw: UploadFile | None = File(None), ddy: UploadFile | None = File(None), name: str = Form(""),
                         user: str = Depends(current_user)):
    """`h2k` = HOT2000 file, or `plan` = architectural drawings (PDF): the geometry is read from the drawings and
    the envelope/HVAC inputs are completed in the dashboard (GET/PUT .../inputs) before simulating."""
    upload = plan or h2k
    if upload is None:
        raise HTTPException(422, "upload an H2K file (h2k) or an architectural plan PDF (plan)")
    data, epw_b, ddy_b = await _read(upload), await _read(epw), await _read(ddy)
    is_pdf = data[:1024].lstrip().startswith(b"%PDF") or (upload.filename or "").lower().endswith(".pdf")
    try:
        # parse inline (422 on a bad file); geometry agent + build continue in the background (API Gateway 29 s limit)
        if is_pdf:
            return await anyio.to_thread.run_sync(lambda: start_from_plan(
                user, name or upload.filename or "plan.pdf", data, epw_b, ddy_b))
        return await anyio.to_thread.run_sync(lambda: start_from_h2k(
            user, name or upload.filename or "house.h2k", data, epw_b, ddy_b))
    except PlanReadError as exc:
        raise HTTPException(422, f"Not a readable PDF plan: {exc}") from exc
    except H2KParseError as exc:
        raise HTTPException(422, f"Not a readable H2K file: {exc}") from exc


def _plan_project(pid: str, user: str) -> dict:
    meta = _project(pid, user)
    if meta.get("source_kind") != "plan":
        raise HTTPException(404, "model inputs only exist for projects created from an architectural plan")
    return meta


@app.get("/api/osm/projects/{pid}/inputs")
def get_inputs(pid: str, user: str = Depends(current_user)):
    """Envelope/HVAC/DHW/site inputs of a plan project: fields, values + source (plan|user|typical), readiness."""
    _plan_project(pid, user)
    return plan_inputs(pid)


@app.put("/api/osm/projects/{pid}/inputs")
async def put_inputs(pid: str, body: InputsIn, user: str = Depends(current_user)):
    _plan_project(pid, user)
    r = await anyio.to_thread.run_sync(lambda: update_plan_inputs(pid, body.values, body.confirm, body.typical))
    if not r.get("ok"):
        raise HTTPException(400, r.get("error"))
    return r


@app.get("/api/osm/projects/{pid}")
def get_project(pid: str, user: str = Depends(current_user)):
    meta = _project(pid, user)
    if meta.get("status") == "building" and time.time() - meta.get("updated", meta["created"]) > config.BUILD_STALE_S:
        set_status(pid, "error", "Build timed out or the server restarted; upload the file again", error="stale build")
        meta = store.load_meta(pid)
    if not meta["versions"]:
        return {"meta": meta, "report": {}, "summary": None, "last_run": None}
    return {"meta": meta, "report": store.read_json(pid, "report.json", {}),
            "summary": T.call("model_summary", pid), "last_run": store.read_json(pid, "last_run.json")}


@app.delete("/api/osm/projects/{pid}")
def delete_project(pid: str, user: str = Depends(current_user)):
    _project(pid, user)
    store.delete_project(pid)
    return {"ok": True}


@app.get("/api/osm/projects/{pid}/chat")
def chat_history(pid: str, user: str = Depends(current_user)):
    _project(pid, user)
    return store.read_json(pid, "chat.json", [])


@app.post("/api/osm/projects/{pid}/chat")
async def chat(pid: str, body: ChatIn, user: str = Depends(current_user)):
    """Server-sent events: route, tool, tool_result, text, usage, done, error."""
    _ready(pid, user)
    if not body.message.strip():
        raise HTTPException(400, "empty message")

    async def stream():
        # The agent runs in its own task so a comment line can be sent while a model call is in progress;
        # proxies (CloudFront, ALB) close idle connections.
        send, recv = anyio.create_memory_object_stream(100)

        async def produce():
            async with send:
                async for ev in agent.chat(pid, body.message, owner=user, tier=body.tier):
                    await send.send(ev)

        async with anyio.create_task_group() as tg:
            tg.start_soon(produce)
            async with recv:
                while True:
                    with anyio.move_on_after(config.SSE_HEARTBEAT_S) as idle:
                        try:
                            ev = await recv.receive()
                        except anyio.EndOfStream:
                            break
                    if idle.cancelled_caught:
                        yield ": ping\n\n"
                        continue
                    yield f"data: {json.dumps(ev, default=str)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/osm/tools")
def list_tools(user: str = Depends(current_user)):
    return [{"name": n, "edit": n in T.EDIT_TOOLS, "doc": (f.__doc__ or "").strip()}
            for n, f in T.TOOLS.items() if n != "run_python" or config.ALLOW_PYTHON_TOOL]


@app.post("/api/osm/projects/{pid}/tools/{name}")
async def call_tool(pid: str, name: str, args: dict | None = None, user: str = Depends(current_user)):
    """Direct tool call (UI buttons/forms) - no LLM tokens."""
    _ready(pid, user)
    if name == "run_python" and not config.ALLOW_PYTHON_TOOL:
        raise HTTPException(403, "disabled")
    return await anyio.to_thread.run_sync(lambda: _tool(name, pid, args or {}))


def _sim_state(pid: str, **state) -> None:
    with store._lock(pid):
        meta = store.load_meta(pid)
        meta["sim"] = state
        store.save_meta(pid, meta)


@app.post("/api/osm/projects/{pid}/simulate")
async def simulate(pid: str, body: SimIn, user: str = Depends(current_user)):
    meta = _ready(pid, user)
    if meta.get("source_kind") == "plan" and not meta.get("inputs_ready"):
        raise HTTPException(409, "complete and confirm the model inputs (envelope, HVAC, hot water, location) first")
    if (meta.get("rebuild") or {}).get("status") == "running":
        raise HTTPException(409, "the model is being rebuilt with the new inputs; try again in a few seconds")
    if body.wait:
        return await anyio.to_thread.run_sync(lambda: _tool("run_simulation", pid, {"period": body.period}))
    sim = meta.get("sim") or {}
    if sim.get("status") == "running" and time.time() - sim.get("started", 0) < config.BUILD_STALE_S:
        raise HTTPException(409, "a simulation is already running for this project")
    _sim_state(pid, status="running", period=body.period, started=time.time())

    def work():
        try:
            r = T.call("run_simulation", pid, {"period": body.period})
            ok = isinstance(r, dict) and r.get("ok") is not False
            _sim_state(pid, status="done" if ok else "error", period=body.period, finished=time.time(),
                       error=None if ok else (r.get("error") or "; ".join(r.get("fatal") or []) or "EnergyPlus failed"))
        except Exception as exc:  # noqa: BLE001 - surfaced through GET .../simulate
            _sim_state(pid, status="error", period=body.period, finished=time.time(), error=f"{type(exc).__name__}: {exc}")

    threading.Thread(target=work, name=f"sim-{pid}", daemon=True).start()
    return {"status": "running", "period": body.period}


@app.get("/api/osm/projects/{pid}/simulate")
def simulate_status(pid: str, user: str = Depends(current_user)):
    meta = _project(pid, user)
    sim = meta.get("sim") or {"status": "idle"}
    if sim.get("status") == "running" and time.time() - sim.get("started", 0) > config.BUILD_STALE_S:
        sim = {**sim, "status": "error", "error": "simulation timed out or the server restarted"}
    return {**sim, "elapsed_s": round(time.time() - sim["started"], 1) if sim.get("started") else None}


def _report_call(fn, pid: str):
    try:
        return fn(pid)
    except store.ProjectError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/osm/projects/{pid}/results")
async def results(pid: str, user: str = Depends(current_user)):
    """Dashboard: building, systems, envelope and (after an annual run) KPIs + monthly end uses."""
    _ready(pid, user)
    return await anyio.to_thread.run_sync(lambda: _report_call(R.dashboard, pid))


@app.get("/api/osm/projects/{pid}/results/hourly")
def results_hourly(pid: str, user: str = Depends(current_user)):
    _ready(pid, user)
    return _report_call(R.hourly, pid)


@app.get("/api/osm/projects/{pid}/results/hourly.csv")
def results_hourly_csv(pid: str, user: str = Depends(current_user)):
    meta = _ready(pid, user)
    stem = (meta.get("name") or pid).rsplit(".", 1)[0]
    return Response(_report_call(R.hourly_csv, pid), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{stem}_hourly.csv"'})


@app.get("/api/osm/projects/{pid}/results/eplustbl.htm")
def results_tables(pid: str, user: str = Depends(current_user)):
    meta = _ready(pid, user)
    stem = (meta.get("name") or pid).rsplit(".", 1)[0]
    return FileResponse(_report_call(R.tables_path, pid), filename=f"{stem}_energyplus_tables.htm", media_type="text/html")


@app.get("/api/osm/projects/{pid}/report.html")
async def report_html(pid: str, user: str = Depends(current_user)):
    _ready(pid, user)
    return HTMLResponse(await anyio.to_thread.run_sync(lambda: _report_call(R.report_html, pid)))


@app.post("/api/osm/projects/{pid}/undo")
def undo(pid: str, body: UndoIn, user: str = Depends(current_user)):
    _ready(pid, user)
    return _tool("undo", pid, {"to_version": body.to_version})


@app.post("/api/osm/projects/{pid}/weather")
async def upload_weather(pid: str, epw: UploadFile = File(...), ddy: UploadFile | None = File(None),
                         user: str = Depends(current_user)):
    _ready(pid, user)
    epw_b, ddy_b = await _read(epw), await _read(ddy)

    def work():
        from .converter import weather as wx
        w = store.store_weather(pid, epw_b, ddy_b, epw.filename or "uploaded")
        with store.editing(pid, f"weather {epw.filename}") as h:
            notes = wx.attach_weather(h["model"], Path(w["epw"]), Path(w["ddy"]) if w["ddy"] else None)
        return {"ok": True, "version": h["version"], "notes": notes}

    return await anyio.to_thread.run_sync(work)


@app.get("/api/osm/projects/{pid}/download")
def download(pid: str, version: int | None = None, user: str = Depends(current_user)):
    meta = _project(pid, user)
    try:
        n = version or store.current_version(pid)
        path = store.version_path(pid, n)
    except store.ProjectError as exc:
        raise HTTPException(404, str(exc)) from exc
    if not path.exists():
        raise HTTPException(404, f"version {n} not found")
    stem = (meta.get("name") or pid).rsplit(".", 1)[0]
    return FileResponse(path, filename=f"{stem}_v{n}.osm", media_type="application/octet-stream")


@app.get("/api/osm/projects/{pid}/download.idf")
async def download_idf(pid: str, version: int | None = None, user: str = Depends(current_user)):
    """EnergyPlus input file of the model (annual run, same outputs as the dashboard); pair with the project EPW."""
    meta = _ready(pid, user)
    try:
        n = version or store.current_version(pid)
        model = store.load_model(pid, n)
    except store.ProjectError as exc:
        raise HTTPException(404, str(exc)) from exc
    from .osm_tools import simulate as sim
    text = await anyio.to_thread.run_sync(lambda: sim.export_idf(model))
    stem = (meta.get("name") or pid).rsplit(".", 1)[0]
    return Response(text, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{stem}_v{n}.idf"'})


@app.get("/api/osm/projects/{pid}/geometry")
def geometry(pid: str, version: int | None = None, user: str = Depends(current_user)):
    """Surfaces + sub-surfaces with world coordinates for the 3D viewer."""
    _ready(pid, user)
    try:
        return T.geometry_json(store.load_model(pid, version))
    except store.ProjectError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/osm/projects/{pid}/weather.epw")
def download_epw(pid: str, user: str = Depends(current_user)):
    meta = _project(pid, user)
    epw = meta.get("weather", {}).get("epw")
    if not epw:
        raise HTTPException(404, "no weather file")
    return FileResponse(epw, filename=f"{meta['weather'].get('station') or 'weather'}.epw")
