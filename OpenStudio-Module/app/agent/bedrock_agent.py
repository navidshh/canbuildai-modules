"""Chat agent: Bedrock Converse tool loop over the MCP tool server.

Token budget per turn:
- system prompt + tool specs are cached (cachePoint), so repeat turns pay ~10 % for them;
- the model snapshot is a ~300-token text block, not the full model;
- history is text-only (no old tool traffic) and trimmed to AGENT_HISTORY_TURNS;
- query-tier turns use the fast model with read-only tools and can escalate to the main model.
"""
from __future__ import annotations

import contextlib
import json
import time
from typing import AsyncIterator

import anyio

from .. import config
from ..osm_tools import project_store as store
from ..osm_tools import tools as T
from . import prompts, router

ESCALATE = {"toolSpec": {"name": "escalate",
                         "description": "Call when the request needs a model change or deeper analysis than "
                                        "read-only inspection. Hands the turn to a stronger model.",
                         "inputSchema": {"json": {"type": "object", "properties": {"reason": {"type": "string"}}}}}}


def bedrock_client():
    import boto3
    from botocore.config import Config
    return boto3.client("bedrock-runtime", region_name=config.BEDROCK_REGION,
                        config=Config(read_timeout=300, retries={"max_attempts": 4, "mode": "adaptive"}))


@contextlib.asynccontextmanager
async def mcp_session(project_id: str, owner: str | None):
    """In-process MCP server bound to the project, or a remote one when OSM_MCP_SERVER_URL is set."""
    if config.MCP_SERVER_URL:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(config.MCP_SERVER_URL) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                yield s
    else:
        from mcp.shared.memory import create_connected_server_and_client_session
        from ..mcp_server import build_server
        async with create_connected_server_and_client_session(build_server(project_id, owner)._mcp_server) as s:
            yield s


def _tool_specs(mcp_tools) -> tuple[list[dict], set[str]]:
    """MCP tool list -> Converse toolSpecs (project_id removed; injected by us). Returns (specs, needs_pid)."""
    specs, needs_pid = [], set()
    for t in mcp_tools:
        schema = json.loads(json.dumps(t.inputSchema))
        if "project_id" in schema.get("properties", {}):
            needs_pid.add(t.name)
            schema["properties"].pop("project_id")
            schema["required"] = [r for r in schema.get("required", []) if r != "project_id"]
        specs.append({"toolSpec": {"name": t.name, "description": (t.description or t.name)[:1200],
                                   "inputSchema": {"json": schema}}})
    return specs, needs_pid


def _add_usage(total: dict, u: dict) -> None:
    for k in ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens"):
        total[k] = total.get(k, 0) + int(u.get(k, 0) or 0)


class OsmAgent:
    def __init__(self, client=None):
        self.client = client

    def _client(self):
        if self.client is None:
            self.client = bedrock_client()
        return self.client

    def _history(self, project_id: str) -> list[dict]:
        turns = store.read_json(project_id, "chat.json", [])[-2 * config.AGENT_HISTORY_TURNS:]
        msgs = [{"role": t["role"], "content": [{"text": t["text"] or "(no text)"}]} for t in turns]
        while msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        return msgs

    def _remember(self, project_id: str, user_text: str, answer: str, tier: str) -> None:
        turns = store.read_json(project_id, "chat.json", [])
        now = time.time()
        turns += [{"role": "user", "text": user_text, "t": now},
                  {"role": "assistant", "text": answer, "tier": tier, "t": now,
                   "version": store.current_version(project_id)}]
        store.save_json(project_id, "chat.json", turns[-200:])

    def _converse(self, model: str, messages: list, tools: list) -> dict:
        system = [{"text": prompts.SYSTEM}]
        tool_list = list(tools)
        if config.PROMPT_CACHE:
            system.append({"cachePoint": {"type": "default"}})
            tool_list.append({"cachePoint": {"type": "default"}})
        inference = {"maxTokens": config.AGENT_MAX_TOKENS}
        if config.AGENT_TEMPERATURE is not None:
            inference["temperature"] = config.AGENT_TEMPERATURE
        return self._client().converse(modelId=model, system=system, messages=messages,
                                       toolConfig={"tools": tool_list}, inferenceConfig=inference)

    async def chat(self, project_id: str, message: str, owner: str | None = None,
                   tier: str | None = None) -> AsyncIterator[dict]:
        """Yields events: route, tool, tool_result, text, usage, done | error."""
        usage: dict = {}
        if tier not in router.TIERS:
            tier, u = await anyio.to_thread.run_sync(router.route, message,
                                                     self._client() if config.ROUTER_MODE == "llm" else None)
            _add_usage(usage, u)
        yield {"type": "route", "tier": tier, "model": router.model_for(tier)}

        summary = await anyio.to_thread.run_sync(T.call, "model_summary", project_id)
        messages = self._history(project_id)
        messages.append({"role": "user", "content": [{"text": prompts.context_block(summary)},
                                                     {"text": message}]})
        texts: list[str] = []
        start_version = store.current_version(project_id)
        try:
            async with mcp_session(project_id, owner) as session:
                all_specs, needs_pid = _tool_specs((await session.list_tools()).tools)
                read_only = [s for s in all_specs if s["toolSpec"]["name"] not in T.EDIT_TOOLS] + [ESCALATE]
                specs = read_only if tier == "query" else all_specs
                for _step in range(config.AGENT_MAX_STEPS):
                    resp = await anyio.to_thread.run_sync(self._converse, router.model_for(tier), messages, specs)
                    _add_usage(usage, resp.get("usage", {}))
                    out = resp["output"]["message"]
                    messages.append(out)
                    for block in out["content"]:
                        if block.get("text"):
                            texts.append(block["text"])
                            yield {"type": "text", "text": block["text"]}
                    if resp.get("stopReason") != "tool_use":
                        break
                    results = []
                    for block in out["content"]:
                        tu = block.get("toolUse")
                        if not tu:
                            continue
                        name, args = tu["name"], dict(tu.get("input") or {})
                        if name == "escalate":
                            tier, specs = ("edit", all_specs)
                            yield {"type": "route", "tier": tier, "model": router.model_for(tier),
                                   "reason": args.get("reason", "")}
                            results.append({"toolResult": {"toolUseId": tu["toolUseId"],
                                                           "content": [{"text": "Escalated; all tools available."}]}})
                            continue
                        yield {"type": "tool", "name": name, "input": args}
                        if name in needs_pid:
                            args["project_id"] = project_id
                        r = await session.call_tool(name, args)
                        text = "".join(c.text for c in r.content if getattr(c, "type", "") == "text")[
                            :config.TOOL_RESULT_MAX_CHARS]
                        ok = not r.isError and '"ok":false' not in text[:40]
                        yield {"type": "tool_result", "name": name, "ok": ok, "preview": text[:300]}
                        results.append({"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"text": text}],
                                                       "status": "success" if ok else "error"}})
                    messages.append({"role": "user", "content": results})
                else:
                    texts.append("(stopped: step limit reached)")
                    yield {"type": "text", "text": texts[-1]}
        except Exception as exc:
            while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
                exc = exc.exceptions[0]  # anyio task groups wrap the real cause
            yield {"type": "error", "error": f"{type(exc).__name__}: {exc}"}
            return
        answer = "\n".join(texts).strip()
        self._remember(project_id, message, answer, tier)
        yield {"type": "usage", **usage}
        yield {"type": "done", "version": store.current_version(project_id),
               "changed": store.current_version(project_id) != start_version}
