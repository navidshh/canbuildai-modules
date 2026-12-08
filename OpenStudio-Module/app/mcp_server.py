"""MCP server exposing the OSM tool layer.

- `build_server(project_id)` binds every tool to one project and hides `project_id` from the schema
  (used by the chat agent over an in-memory transport, so the LLM never sees or spoofs project ids).
- `build_server()` (unbound) keeps `project_id` as a tool argument (stdio / HTTP clients such as VS Code,
  Claude Desktop or another agent). Unbound servers also get project-management tools.

Run locally over stdio:  python -m app.mcp_server
"""
from __future__ import annotations

import contextlib
import functools
import inspect
import json
import typing
from pathlib import Path

import anyio
from mcp.server.fastmcp import Context, FastMCP

from . import config
from .osm_tools import project_store as store
from .osm_tools import tools as T

INSTRUCTIONS = ("Tools to inspect, edit and simulate an OpenStudio (OSM) house energy model converted from a "
                "HOT2000 H2K file. Every edit saves a new model version; use undo to revert.")


def _http_user(ctx: Context | None) -> str | None:
    """Over HTTP with Cognito enabled, the caller's bearer token decides which projects are visible.
    stdio / in-memory sessions have no request and are trusted (local use, or already bound by the API)."""
    request = None
    with contextlib.suppress(Exception):
        request = ctx.request_context.request if ctx else None
    if request is None or not config.COGNITO_USER_POOL_ID:
        return None
    from .auth import verify_token
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise PermissionError("missing bearer token")
    return verify_token(header[7:].strip())


def _bind(name: str, fn, project_id: str | None, owner: str | None):
    """Async wrapper with the tool's real signature, optionally minus project_id, running in a worker thread."""
    hints = typing.get_type_hints(fn)
    sig = inspect.signature(fn)
    params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in sig.parameters.values()
              if not (project_id and p.name == "project_id")]
    params.append(inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context, default=None))

    async def wrapper(ctx: Context | None = None, **kwargs):
        pid = project_id or kwargs.pop("project_id")
        user = owner if owner is not None else _http_user(ctx)
        if user is not None:
            store.check_owner(pid, user)
        result = await anyio.to_thread.run_sync(functools.partial(T.call, name, pid, kwargs))
        return T.dumps(result)

    wrapper.__name__ = name
    wrapper.__doc__ = fn.__doc__
    wrapper.__signature__ = inspect.Signature(params, return_annotation=str)
    wrapper.__annotations__ = {p.name: p.annotation for p in params} | {"return": str}
    return wrapper


def build_server(project_id: str | None = None, owner: str | None = None, **settings) -> FastMCP:
    mcp = FastMCP("openstudio-agent", instructions=INSTRUCTIONS, **settings)
    for name, fn in T.TOOLS.items():
        if name == "run_python" and not config.ALLOW_PYTHON_TOOL:
            continue
        mcp.add_tool(_bind(name, fn, project_id, owner), name=name, description=(fn.__doc__ or name).strip())

    if project_id is None:
        @mcp.tool()
        async def list_projects(ctx: Context = None) -> str:
            """List projects (id, name, number of versions)."""
            return json.dumps(store.list_projects(owner if owner is not None else _http_user(ctx)))

        if config.ALLOW_PATH_TOOLS:
            @mcp.tool()
            async def create_project_from_h2k(h2k_path: str, epw_path: str = "") -> str:
                """Convert a local H2K file to an OSM project (geometry agent + converter). Returns project_id + report."""
                from .converter.pipeline import create_from_h2k
                h2k = Path(h2k_path)
                epw = Path(epw_path) if epw_path else None
                ddy = epw.with_suffix(".ddy") if epw and epw.with_suffix(".ddy").exists() else None
                res = await anyio.to_thread.run_sync(lambda: create_from_h2k(
                    owner or "local", h2k.name, h2k.read_bytes(),
                    epw.read_bytes() if epw else None, ddy.read_bytes() if ddy else None,
                    use_agent=config.GEOMETRY_AGENT))
                return T.dumps(res)

            @mcp.tool()
            async def export_osm(project_id: str, out_path: str, version: int | None = None) -> str:
                """Copy a project's OSM (latest or given version) to a local path."""
                src = store.version_path(project_id, version or store.current_version(project_id))
                Path(out_path).write_bytes(src.read_bytes())
                return json.dumps({"ok": True, "path": out_path})
    return mcp


if __name__ == "__main__":
    build_server().run("stdio")
