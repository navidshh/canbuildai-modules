"""OpenStudio agent API: H2K -> OSM conversion, chat editing (Bedrock + MCP), direct tool calls, MCP over HTTP."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

import anyio
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from . import config
from .agent.bedrock_agent import OsmAgent
from .auth import current_user
from .converter.h2k_parser import H2KParseError
from .converter.pipeline import create_from_h2k
from .osm_tools import project_store as store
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


class UndoIn(BaseModel):
    to_version: int | None = None


def _project(pid: str, user: str) -> dict:
    try:
        return store.check_owner(pid, user)
    except store.ProjectError as exc:
        raise HTTPException(404, str(exc)) from exc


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
async def create_project(h2k: UploadFile = File(...), epw: UploadFile | None = File(None),
                         ddy: UploadFile | None = File(None), name: str = Form(""),
                         user: str = Depends(current_user)):
    data, epw_b, ddy_b = await _read(h2k), await _read(epw), await _read(ddy)
    try:
        return await anyio.to_thread.run_sync(lambda: create_from_h2k(
            user, name or h2k.filename or "house.h2k", data, epw_b, ddy_b))
    except H2KParseError as exc:
        raise HTTPException(422, f"Not a readable H2K file: {exc}") from exc


@app.get("/api/osm/projects/{pid}")
def get_project(pid: str, user: str = Depends(current_user)):
    meta = _project(pid, user)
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
    _project(pid, user)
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
    _project(pid, user)
    if name == "run_python" and not config.ALLOW_PYTHON_TOOL:
        raise HTTPException(403, "disabled")
    return await anyio.to_thread.run_sync(lambda: _tool(name, pid, args or {}))


@app.post("/api/osm/projects/{pid}/simulate")
async def simulate(pid: str, body: SimIn, user: str = Depends(current_user)):
    _project(pid, user)
    return await anyio.to_thread.run_sync(lambda: _tool("run_simulation", pid, {"period": body.period}))


@app.post("/api/osm/projects/{pid}/undo")
def undo(pid: str, body: UndoIn, user: str = Depends(current_user)):
    _project(pid, user)
    return _tool("undo", pid, {"to_version": body.to_version})


@app.post("/api/osm/projects/{pid}/weather")
async def upload_weather(pid: str, epw: UploadFile = File(...), ddy: UploadFile | None = File(None),
                         user: str = Depends(current_user)):
    _project(pid, user)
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


@app.get("/api/osm/projects/{pid}/weather.epw")
def download_epw(pid: str, user: str = Depends(current_user)):
    meta = _project(pid, user)
    epw = meta.get("weather", {}).get("epw")
    if not epw:
        raise HTTPException(404, "no weather file")
    return FileResponse(epw, filename=f"{meta['weather'].get('station') or 'weather'}.epw")
