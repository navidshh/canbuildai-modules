"""Architectural plan (PDF) -> PlanSpec with a vision LLM.

The PDF pages are rendered to images (pypdfium2) and their text layer is extracted (dimension strings, room
labels, wall-type and window schedules on vector drawings). The plan agent reads them, proposes a PlanSpec and
checks it with `check_plan` (a real OpenStudio build of the geometry, with typical values for anything not on
the drawings) before submitting.

PlanSpec::

    {"project":     {"province": "ON", "city": "...", "front_faces": "S" | null, "north_evidence": "...",
                     "house_type": "...", "storeys": "...", "year": 2026},
     "foundations": [{"kind": "basement|walkout|crawlspace|slab", "depth_below_grade": m, "wall_height": m,
                      "heated": bool}],
     "geometry":    GeometrySpec (levels/roofs/party_walls; see massing.py) - level "foundation" = index above,
     "openings":    [{"id", "kind": "window|door", "level": "<level name>", "facade": "front|back|left|right",
                      "width": m, "height": m, "count": n}],
     "hints":       {"<input key>": {"value": ..., "evidence": "<quote from the drawings>"}},
     "notes":       ["assumptions, things that could not be read"]}
"""
from __future__ import annotations

import io
import json
import logging
import time
from typing import Callable

from .. import config
from . import massing
from . import plan_inputs as P

log = logging.getLogger(__name__)

MAX_PAGES = 12
MAX_IMAGES = 20
PAGE_PX = 1568
TEXT_CHARS = 6000


class PlanReadError(ValueError):
    pass


def render_pdf(pdf: bytes) -> list[dict]:
    """[{page, png, text, size_in}] for the first MAX_PAGES pages. Raises PlanReadError for non-PDF input."""
    import pypdfium2 as pdfium

    if not pdf[:1024].lstrip().startswith(b"%PDF"):
        raise PlanReadError("not a PDF file")
    try:
        doc = pdfium.PdfDocument(pdf)
    except Exception as exc:  # noqa: BLE001 - pdfium raises its own error types
        raise PlanReadError(f"unreadable PDF: {exc}") from exc
    pages = []
    try:
        if len(doc) == 0:
            raise PlanReadError("the PDF has no pages")
        for i in range(min(len(doc), MAX_PAGES)):
            page = doc[i]
            w, h = page.get_size()
            scale = PAGE_PX / max(w, h)
            img = page.render(scale=scale).to_pil()
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="PNG", optimize=True)
            tp = page.get_textpage()
            text = " ".join(tp.get_text_bounded().split())[:TEXT_CHARS]
            hi = page.render(scale=scale * 2).to_pil() if len(doc) <= 3 else None
            pages.append({"page": i + 1, "png": buf.getvalue(), "text": text, "size_in": (round(w / 72, 1), round(h / 72, 1)),
                          "hi": hi})
            tp.close()
            page.close()
    finally:
        doc.close()
    return pages


def _tiles(img, n=2) -> list[bytes]:
    """Quarters of a page rendered at twice the resolution (detail for dimension strings on small sets)."""
    w, h = img.size
    out = []
    for j in range(n):
        for i in range(n):
            crop = img.crop((i * w // n, j * h // n, (i + 1) * w // n, (j + 1) * h // n))
            buf = io.BytesIO()
            crop.convert("RGB").save(buf, format="PNG", optimize=True)
            out.append(buf.getvalue())
    return out


SYSTEM = """You are an expert residential energy modeller reading an architectural drawing set (PDF) of a
Canadian house. Extract the 3D massing of the house and its windows/doors as a PlanSpec, check it with
check_plan, and finish with submit_plan.

YOU GET: one image per page (plus zoomed quarter tiles of small sets) and the PDF text layer of each page
(dimension strings, room names, schedules, notes). Identify floor plans per level, elevations, sections, the
site plan / north arrow, wall-type legends and window/door schedules. Find the scale from dimension strings
(feet-inches: 10'-4" = 3.150 m; 1 ft = 0.3048 m; 1 in = 0.0254 m). Overall exterior dimensions on the floor
plans are the most reliable source; check that partial dimensions add up.

COORDINATES (metres): plan x/y, z up, grade at z=0. The FRONT facade (main entrance / street side) faces -y;
+x is the right side and -x the left side as seen from the street; +y is the back.

PLANSPEC
project: {province (two-letter code), city, front_faces (compass N|NE|E|SE|S|SW|W|NW the front facade faces,
  from the north arrow on the site plan or floor plans; null if there is no north arrow), north_evidence,
  house_type, storeys, year (if stated)}
foundations: [{kind: basement|walkout|crawlspace|slab, depth_below_grade, wall_height, heated}] - from the
  sections / foundation plan. Typical basement: wall 2.44 m, 1.8-2.0 m below grade.
geometry: GeometrySpec
  levels: [{name, role, z0, height, blocks:[{x0,y0,x1,y1}], foundation?}]
    role: basement | walkout | crawlspace | main | storey2 | storey3 | garage
    - blocks = axis-aligned rectangles of the exterior wall outline of that level (outside face); several
      blocks for L/T/U/stepped plans; blocks of one level may only touch, never overlap.
    - a level sits exactly on the one below (upper z0 = lower z0 + lower height). Heights from the sections:
      storey height = floor-to-floor (ceiling height + floor structure, e.g. 2.44 + 0.3).
    - basement/crawlspace: z0 = -depth_below_grade, height = foundation wall height + floor structure;
      "foundation" = index into foundations. Main floor z0 = top of the foundation level (0 for slab-on-grade).
    - garage: unconditioned, z0 = 0, attached where the plans show it. Rooms over the garage = storey blocks
      above the garage blocks. A floor more than 0.8 m above grade with nothing below is an exposed floor.
  roofs: [{level, x0,y0,x1,y1, type: gable|hip|shed|flat, ridge: x|y, pitch (rise/run, e.g. 8/12 = 0.667),
    space: attic|cathedral}] - from the roof plan / elevations; each rectangle inside the footprint of its level
    and not covered by a level above; roof rectangles must not overlap. Vaulted/cathedral ceilings -> cathedral.
  party_walls: [{"x": value} | {"y": value}] only for semi-detached/row houses (shared wall planes).
openings: every exterior window and door, from the floor plans + elevations + schedules:
  {id (schedule tag or W1, W2...), kind: window|door, level (level name), facade: front|back|left|right,
   width, height (rough opening, m), count (identical units on the same facade and level)}. Garage overhead
  doors are not house openings - skip them. Windows on angled bays: use the closest facade.
hints: values WRITTEN on the drawings only (never guesses), each {value, evidence: short quote}. Keys:
  wall_rsi, ceiling_rsi, exposed_floor_rsi, foundation_wall_rsi, slab_rsi (effective RSI m2K/W; convert R-values:
  RSI = R / 5.678; for assemblies, sum the layers, e.g. R-22 batt in 2x6 @16" + R-5 continuous ~ RSI 3.6),
  window_u (W/m2K; U-imperial x 5.678), window_shgc, door_rsi, ach50, heating_system (furnace|boiler|baseboard|
  heat_pump|mini_split), heating_fuel (NaturalGas|Electricity|Propane|FuelOilNo2), heating_efficiency (%),
  heat_pump_cop, cooling (none|central_ac), cooling_cop, ventilation (hrv|exhaust|none), ventilation_ls,
  hrv_efficiency (%), dhw_fuel, dhw_type (tank|condensing|tankless), dhw_volume_l, dhw_ef, province, city.
notes: short list of assumptions and anything you could not read.

PROCESS: read all pages, then call check_plan with a complete PlanSpec. It builds the model and reports floor
areas, perimeters, wall areas and whether every opening fitted. Compare with areas written on the drawings
(e.g. "MAIN FLOOR: 1,250 SQ FT" = 116.1 m2) and fix errors or dropped openings. Use at most 4 checks, then call
submit_plan. Do not write long explanations."""

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "project": {"type": "object"},
        "foundations": {"type": "array", "items": {"type": "object"}},
        "geometry": {"type": "object", "properties": {
            "levels": {"type": "array", "items": {"type": "object"}},
            "roofs": {"type": "array", "items": {"type": "object"}},
            "party_walls": {"type": "array", "items": {"type": "object"}},
            "rationale": {"type": "string"}}, "required": ["levels", "roofs"]},
        "openings": {"type": "array", "items": {"type": "object"}},
        "hints": {"type": "object"},
        "notes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["project", "foundations", "geometry", "openings"],
}
TOOLS = [
    {"toolSpec": {"name": "check_plan", "description": "Build the PlanSpec geometry in OpenStudio and report areas, "
                  "perimeters, placed/dropped openings or validation errors.",
                  "inputSchema": {"json": {"type": "object", "properties": {"plan": PLAN_SCHEMA}, "required": ["plan"]}}}},
    {"toolSpec": {"name": "submit_plan", "description": "Submit the final PlanSpec (ends the task).",
                  "inputSchema": {"json": {"type": "object", "properties": {"plan": PLAN_SCHEMA}, "required": ["plan"]}}}},
]


def check(plan: dict) -> dict:
    """Geometry check used by the agent (and tests): build with typical values for missing inputs."""
    try:
        if not isinstance(plan.get("geometry"), dict):
            return {"ok": False, "errors": ["geometry is missing"]}
        vals = {k: h.get("value") for k, h in (plan.get("hints") or {}).items() if isinstance(h, dict)}
        front = (plan.get("project") or {}).get("front_faces")
        vals["front_faces"] = front if front in P.COMPASS8 else "S"
        vals = {k: x for k, x in vals.items() if k in P.BY_KEY}
        spec = P.build_spec(plan, vals)
        g = P.geometry(plan)
        ev = massing.evaluate(spec, g)
    except (TypeError, ValueError, KeyError) as exc:
        return {"ok": False, "errors": [f"{type(exc).__name__}: {exc}"]}
    if not ev.get("ok"):
        return ev
    out = {"ok": True, "levels": ev["levels"]}
    for k in ("conditioned_floor_area_above_grade", "conditioned_floor_area_below_grade", "conditioned_volume",
              "above_grade_wall_area_incl_garage_walls", "insulated_ceiling_roof_area", "exposed_floor_area"):
        out[k] = (ev.get(k) or {}).get("model")
    out["windows_m2_placed"] = ev.get("window_area_placed")
    out["windows_m2_in_plan"] = ev.get("window_area_h2k")
    out["openings_dropped"] = ev.get("openings_dropped")
    if ev.get("warnings"):
        out["warnings"] = ev["warnings"][:5]
    return out


def _score(c: dict) -> float:
    return 1e9 if not c.get("ok") else 3 * len(c.get("openings_dropped") or [])


def read_plan(pdf: bytes, progress: Callable[[str], None] | None = None, instructions: str = "",
              previous: dict | None = None, client=None, model: str | None = None) -> tuple[dict, dict]:
    """Return (PlanSpec, info). Raises PlanReadError when no valid geometry could be produced."""
    progress = progress or (lambda msg: None)
    pages = render_pdf(pdf)
    info = {"model": model or config.MODEL_COMPLEX, "pages": len(pages), "checks": 0, "usage": {"in": 0, "out": 0}}
    content = []
    for p in pages:
        if len([c for c in content if "image" in c]) >= MAX_IMAGES:
            break
        content.append({"text": f"PAGE {p['page']} ({p['size_in'][0]} x {p['size_in'][1]} in). TEXT LAYER: "
                                f"{p['text'] or '(none - scanned drawing)'}"})
        content.append({"image": {"format": "png", "source": {"bytes": p["png"]}}})
        if p["hi"] is not None:
            for k, t in enumerate(_tiles(p["hi"])):
                content.append({"text": f"PAGE {p['page']} zoomed quarter {k + 1} (top-left, top-right, bottom-left, bottom-right)"})
                content.append({"image": {"format": "png", "source": {"bytes": t}}})
    if previous:
        content.append({"text": "PREVIOUS PLANSPEC (the user wants it changed)\n" + json.dumps(previous)})
    if instructions:
        content.append({"text": f"USER INSTRUCTIONS (follow them):\n{instructions}"})
    content.append({"text": "Read the drawings and produce the PlanSpec."})
    if client is None:
        from ..agent.bedrock_agent import bedrock_client
        client = bedrock_client()
    messages = [{"role": "user", "content": content}]
    best: tuple[float, dict | None, dict] = (1e9, None, {})
    t0 = time.time()
    progress(f"Plan reader: reading {len(pages)} page(s)")
    for turn in range(config.GEOMETRY_AGENT_MAX_TURNS):
        resp = client.converse(modelId=info["model"], system=[{"text": SYSTEM}], messages=messages,
                               toolConfig={"tools": TOOLS}, inferenceConfig={"maxTokens": 12000})
        u = resp.get("usage", {})
        info["usage"]["in"] += u.get("inputTokens", 0)
        info["usage"]["out"] += u.get("outputTokens", 0)
        msg = resp["output"]["message"]
        messages.append(msg)
        uses = [c["toolUse"] for c in msg["content"] if "toolUse" in c]
        if not uses:
            messages.append({"role": "user", "content": [{"text": "Call check_plan or submit_plan."}]})
            continue
        results, submitted = [], None
        for tu in uses:
            plan = (tu.get("input") or {}).get("plan") or {}
            c = check(plan)
            info["checks"] += 1
            if _score(c) <= best[0]:
                best = (_score(c), plan, c)
            if tu["name"] == "submit_plan" and c.get("ok"):
                submitted = plan
                results.append({"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"text": "accepted"}]}})
            else:
                progress(f"Plan reader: checked proposal {info['checks']}"
                         + ("" if c.get("ok") else " (errors, fixing)"))
                results.append({"toolResult": {"toolUseId": tu["toolUseId"], "content": [{"text": json.dumps(c)}]}})
        if submitted is not None:
            best = (_score(check(submitted)), submitted, check(submitted))
            info["source"] = "plan agent"
            break
        messages.append({"role": "user", "content": results})
        if turn == config.GEOMETRY_AGENT_MAX_TURNS - 2:
            messages[-1]["content"].append({"text": "Last step: call submit_plan with your best PlanSpec now."})
    info["seconds"] = round(time.time() - t0, 1)
    _, plan, c = best
    if plan is None or not c.get("ok"):
        raise PlanReadError("could not build a valid geometry from the drawings: "
                            + "; ".join((c or {}).get("errors") or ["no proposal"])[:400])
    info.setdefault("source", "plan agent (best checked, not submitted)")
    info["check"] = c
    return plan, info
