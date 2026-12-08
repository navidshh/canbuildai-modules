"""Geometry agent: an LLM reads the H2K geometry digest and proposes a plan massing (GeometrySpec) that
reproduces the H2K areas, perimeters, heights, plan shape and window orientations. It checks every
proposal with `evaluate_geometry` (a real OpenStudio build) before submitting.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Callable

from .. import config
from . import massing
from .geometry_brief import brief
from .h2k_parser import BuildingSpec

log = logging.getLogger(__name__)

SYSTEM = """You are an expert building-geometry modeller. HOT2000 (H2K) files describe a Canadian house with
component areas, perimeters, heights, corner counts, a plan-shape category and window facing directions,
but no coordinates. Your job: infer a realistic 3D massing of the real house and express it as a
GeometrySpec, then verify it with the evaluate_geometry tool and finish with submit_geometry.

COORDINATES (metres): plan x/y, z up, grade at z=0. The FRONT facade faces -y (it points to the compass
direction given as front_faces), +x is the right side, +y the back, -x the left side, seen from the street.
A window facing the front direction goes on a -y wall, back on +y, etc. For diagonal fronts
(e.g. Southeast) the same mapping applies relative to the front.

GEOMETRYSPEC
levels: list of {name, role, z0, height, blocks:[{x0,y0,x1,y1}], foundation?}
  role: basement | walkout | crawlspace | main | storey2 | storey3 | garage
  - blocks are axis-aligned rectangles; within a level they may only touch (never overlap). Use several
    blocks for L, T, U or stepped plans (an L = 2 blocks, a T = 2-3 blocks).
  - a level sits exactly on the one below: upper z0 = lower z0 + lower height.
  - basement/crawlspace: z0 = -depth_below_grade, height = foundation wall height + floor header height.
    "foundation" = index from PARSED FOUNDATIONS.
  - main floor z0 = top of the foundation level (0 for slab-on-grade). storey heights: H2K wall height
    (+ the floor header between storeys when listed). A 1.5-storey house = a smaller storey2 (dormers /
    knee walls) or a cathedral roof over the main floor.
  - garage: unconditioned, usually z0 = 0, ~2.4-3.0 m high, attached to the walls flagged
    adjacent_to_garage_or_enclosed_space=true (that wall area is the wall shared with the garage).
    Only add a garage if such walls (or exposed floors over an enclosed space) exist.
  - a floor less than 0.8 m above grade with nothing below is modelled as slab-on-grade; a higher
    floor with nothing below (cantilever, room over an open porch) is an exposed floor. Rooms over
    the garage = storey blocks above the garage blocks (floor over garage).
roofs: list of {level, x0,y0,x1,y1, type: gable|hip|shed|flat, ridge: x|y, pitch (rise/run), space: attic|cathedral}
  - each roof rectangle must lie inside the footprint of its level and not be covered by a level above;
    roof rectangles must not overlap. Cover every top surface of the house that has an attic/cathedral
    ceiling in H2K; uncovered top surfaces are flat roofs. Use the H2K ceiling slope as pitch.
  - ridge = axis the ridge runs along; for gable, ridge along the longer side is usual.
  - H2K "Attic/gable" or "Attic/hip" -> attic space; "Cathedral" / "Flat" ceilings -> space=cathedral
    (sloped insulated roof directly over the room) or type flat.
party_walls (row houses, semi-detached, duplexes only): list of {"x": value} or {"y": value} - vertical
  planes shared with the neighbouring unit (e.g. {"x": 0} = the whole wall line at x = 0). Walls, gable
  ends and foundation walls on that plane become adiabatic: no windows, not counted as exterior wall
  area or foundation exposed perimeter. H2K excludes party walls from wall area, so for attached house
  types put the house against its party wall(s) instead of inflating the exterior walls.
openings (optional): {"<window or door id>": "<level name>"}
walls (recommended): {"<H2K wall id or foundation id>": "<level name>"} - which level each H2K wall
  component belongs to, so its windows are placed on that level. Windows are placed automatically on
  the walls of that level whose orientation matches the window facing direction.
rationale: one or two sentences.

TARGETS (evaluate_geometry reports model vs H2K): conditioned floor area above grade and below grade,
conditioned volume, above-grade wall area (exterior walls of conditioned levels incl. walls to the
garage), insulated ceiling/roof area, exposed floor area, footprint perimeters vs H2K wall perimeters
and foundation perimeters, windows placed vs H2K. Aim for every diff within +-5 % (at most +-8 %),
no dropped openings, and a shape consistent with plan_shape, corner counts and window directions
(windows facing a side need a wall on that side long enough for them).

HINTS: the sum of perimeters of the H2K walls on one storey ~= that storey's footprint perimeter.
"corners" counts outside corners (4 = rectangle, 6 = L, 8 = T/U/stepped). French labels: AV = avant
(front), AR = arriere (back), GA = gauche (left), DR = droite (right), RDC = rez-de-chaussee (main
floor), SS = sous-sol (basement), etage = storey, garage. A basement area larger than the main floor
means the main floor overhangs nothing - keep the basement under the main floor blocks; a basement
smaller than the main floor means part of the main floor is on a slab, crawlspace or over the garage.

PROCESS: think briefly, call evaluate_geometry with a complete spec, read the diffs, adjust dimensions
(not just scale everything - keep realistic proportions), and repeat. Use at most 5 evaluations, then
call submit_geometry with the best spec. Do not write long explanations."""

SPEC_SCHEMA = {
    "type": "object",
    "properties": {
        "levels": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "role": {"type": "string"}, "z0": {"type": "number"},
            "height": {"type": "number"}, "foundation": {"type": "integer"},
            "blocks": {"type": "array", "items": {"type": "object", "properties": {
                "x0": {"type": "number"}, "y0": {"type": "number"}, "x1": {"type": "number"}, "y1": {"type": "number"}},
                "required": ["x0", "y0", "x1", "y1"]}}},
            "required": ["name", "role", "z0", "height", "blocks"]}},
        "roofs": {"type": "array", "items": {"type": "object", "properties": {
            "level": {"type": "string"}, "x0": {"type": "number"}, "y0": {"type": "number"}, "x1": {"type": "number"},
            "y1": {"type": "number"}, "type": {"type": "string"}, "ridge": {"type": "string"},
            "pitch": {"type": "number"}, "space": {"type": "string"}},
            "required": ["level", "x0", "y0", "x1", "y1", "type"]}},
        "party_walls": {"type": "array", "items": {"type": "object", "properties": {
            "x": {"type": "number"}, "y": {"type": "number"}}}},
        "openings": {"type": "object"},
        "walls": {"type": "object"},
        "rationale": {"type": "string"},
    },
    "required": ["levels", "roofs"],
}
TOOLS = [
    {"toolSpec": {"name": "evaluate_geometry", "description": "Build the GeometrySpec in OpenStudio and return model-vs-H2K metrics or validation errors.",
                  "inputSchema": {"json": {"type": "object", "properties": {"spec": SPEC_SCHEMA}, "required": ["spec"]}}}},
    {"toolSpec": {"name": "submit_geometry", "description": "Submit the final GeometrySpec (ends the task).",
                  "inputSchema": {"json": {"type": "object", "properties": {"spec": SPEC_SCHEMA}, "required": ["spec"]}}}},
]


def _compact(metrics: dict) -> dict:
    out = {k: v for k, v in metrics.items() if k not in ("warnings",)}
    if metrics.get("warnings"):
        out["warnings"] = metrics["warnings"][:5]
    return out


def _score(m: dict) -> float:
    if not m.get("ok"):
        return 1e9
    return m["max_abs_diff_pct"] + 3 * len(m.get("openings_dropped") or [])


def design(h2k_bytes: bytes, spec: BuildingSpec, instructions: str = "", previous: dict | None = None,
           progress: Callable[[str], None] | None = None, client=None, model: str | None = None) -> tuple[dict, dict]:
    """Return (GeometrySpec, info). Falls back to the rule-based box when the agent fails."""
    progress = progress or (lambda msg: None)
    baseline = previous or massing.box_spec(spec)
    base_eval = massing.evaluate(spec, baseline)
    info = {"source": "fallback", "evaluations": 0, "model": model or config.MODEL_COMPLEX, "usage": {"in": 0, "out": 0}}
    best = (_score(base_eval), baseline, base_eval)
    try:
        if client is None:
            from ..agent.bedrock_agent import bedrock_client
            client = bedrock_client()
        user = [f"H2K GEOMETRY DIGEST\n{brief(h2k_bytes, spec)}",
                ("PREVIOUS GEOMETRYSPEC (the user wants it changed)\n" if previous else
                 "BASELINE (equivalent rectangle, matches areas only roughly; improve on it)\n") + json.dumps(baseline),
                "BASELINE METRICS\n" + json.dumps(_compact(base_eval))]
        if instructions:
            user.append(f"USER INSTRUCTIONS (follow them, keep matching H2K unless told otherwise):\n{instructions}")
        messages = [{"role": "user", "content": [{"text": "\n\n".join(user)}]}]
        t0 = time.time()
        max_turns = config.GEOMETRY_AGENT_MAX_TURNS
        pushed_back = False
        for turn in range(max_turns):
            progress(f"Geometry agent: step {turn + 1}")
            inference = {"maxTokens": 8000}
            resp = client.converse(modelId=info["model"], system=[{"text": SYSTEM}], messages=messages,
                                   toolConfig={"tools": TOOLS}, inferenceConfig=inference)
            u = resp.get("usage", {})
            info["usage"]["in"] += u.get("inputTokens", 0)
            info["usage"]["out"] += u.get("outputTokens", 0)
            msg = resp["output"]["message"]
            messages.append(msg)
            uses = [c["toolUse"] for c in msg["content"] if "toolUse" in c]
            if not uses:
                messages.append({"role": "user", "content": [{"text": "Call evaluate_geometry or submit_geometry."}]})
                continue
            results, submitted = [], None
            for tu in uses:
                g = (tu.get("input") or {}).get("spec") or {}
                ev = massing.evaluate(spec, g)
                info["evaluations"] += 1
                if _score(ev) < best[0]:
                    best = (_score(ev), g, ev)
                if tu["name"] == "submit_geometry" and ev.get("ok") and not pushed_back and turn < max_turns - 2 \
                        and info["evaluations"] < 6 and _score(ev) > 8:
                    pushed_back = True
                    results.append({"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"text": json.dumps(_compact(ev)) +
                        "\nNot accepted yet: max diff is above 8 %. Find which dimension drives the worst metric and fix it "
                        "(re-read the H2K areas/heights). If it truly cannot be matched, submit again and say why in the rationale."}]}})
                elif tu["name"] == "submit_geometry" and ev.get("ok"):
                    submitted = (g, ev)
                    results.append({"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"text": "accepted"}]}})
                else:
                    progress(f"Geometry agent: evaluated proposal {info['evaluations']} "
                             f"(max diff {ev.get('max_abs_diff_pct', 'n/a')}%)")
                    results.append({"toolResult": {"toolUseId": tu["toolUseId"],
                                                   "content": [{"text": json.dumps(_compact(ev))}]}})
            if submitted:
                g, ev = submitted
                # keep the submitted spec unless an earlier one was clearly better
                if _score(ev) <= best[0] + 2:
                    best = (_score(ev), g, ev)
                info["source"] = "agent"
                break
            messages.append({"role": "user", "content": results})
            if turn == max_turns - 2:
                messages[-1]["content"].append({"text": "Last step: call submit_geometry with your best spec now."})
        else:
            if best[1] is not baseline:
                info["source"] = "agent (not submitted, best evaluated)"
        info["seconds"] = round(time.time() - t0, 1)
    except Exception as e:  # noqa: BLE001 - any Bedrock / parsing failure falls back to the box
        log.exception("geometry agent failed")
        info["error"] = f"{type(e).__name__}: {e}"
    score, g, ev = best
    if not ev.get("ok"):
        g, ev = massing.box_spec(spec), massing.evaluate(spec, massing.box_spec(spec))
        info["source"] = "fallback"
    info["metrics"] = _compact(ev)
    info["rationale"] = g.get("rationale", "")
    return g, info
