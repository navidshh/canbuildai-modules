"""Pick the model tier for a chat turn: query -> fast (Haiku), edit -> main (Sonnet), complex -> Opus."""
from __future__ import annotations

import re

from .. import config
from . import prompts

TIERS = ("query", "edit", "complex")

_EDIT = re.compile(r"\b(change|set|replace|swap|add|remove|delete|increase|decrease|reduce|raise|lower|modify|"
                   r"revise|update|make|switch|upgrade|install|insulate|rename|undo|revert|use|convert|apply)\b", re.I)
_COMPLEX = re.compile(r"\b(compare|optimi[sz]e|scenario|what if|what-if|retrofit package|net[- ]zero|"
                      r"several|multiple|parametric|sensitivity|best|troubleshoot|why does|calibrat\w*|and then)\b", re.I)


def heuristic(message: str) -> str:
    if _COMPLEX.search(message) or len(message) > 600:
        return "complex"
    if _EDIT.search(message):
        return "edit"
    return "query"


def model_for(tier: str) -> str:
    return {"query": config.MODEL_FAST, "edit": config.MODEL_MAIN, "complex": config.MODEL_COMPLEX}[tier]


def route(message: str, client=None) -> tuple[str, dict]:
    """Returns (tier, usage). LLM routing costs ~150 input tokens on the fast model."""
    if config.ROUTER_MODE != "llm" or client is None:
        return heuristic(message), {}
    try:
        r = client.converse(modelId=config.MODEL_ROUTER,
                            system=[{"text": prompts.ROUTER}],
                            messages=[{"role": "user", "content": [{"text": message[:1500]}]}],
                            inferenceConfig={"maxTokens": 5, "temperature": 0})
        word = r["output"]["message"]["content"][0]["text"].strip().lower()
        tier = next((t for t in TIERS if word.startswith(t)), heuristic(message))
        return tier, r.get("usage", {})
    except Exception:  # router failure must never block the chat
        return heuristic(message), {}
