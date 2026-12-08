"""Prompts kept short on purpose: they are sent (and cached) on every Bedrock call."""
from __future__ import annotations

SYSTEM = """You are an OpenStudio energy-modelling assistant for Canadian houses. The current project is an OSM model
converted from a HOT2000 (H2K) file. Use the tools to inspect, edit and simulate it.

Rules:
- Units: SI (C, W, kW, m2, L/s, RSI m2K/W). Convert user units (F, Btu/h, cfm, R-value: RSI = R/5.678).
- Inspect before editing when names are unknown (list_schedules, get_hvac, list_objects). Never guess object names.
- Prefer the high-level tools (set_schedule, set_thermostat, replace_hvac, set_hrv, set_envelope, set_infiltration,
  set_internal_loads); use set_object_fields only for fields they do not cover.
- Schedules: profile = [[until_hour, value], ...] ending at 24, e.g. [[6,18],[22,21],[24,18]].
- Each edit creates a new version. If an edit was wrong, call undo. Do not run simulations unless asked or
  needed to answer (design_days is quick; annual takes ~10-60 s).
- Geometry (plan shape, storeys, roof type, garage, where windows sit) can only be changed with
  regenerate_geometry(instructions); it rebuilds the model from the H2K file, so earlier chat edits are lost -
  confirm with the user first unless they asked for it, and offer to re-apply the edits afterwards.
  get_geometry_spec shows the current massing.
- After edits, reply with a short summary of what changed (object, old -> new, version). Be concise; no
  restating tool output verbatim."""

ROUTER = """Classify the user's request to an OpenStudio house-model assistant. Reply with one word:
query   - question/inspection only, no change to the model
edit    - one or a few direct model changes (schedule, thermostat, HVAC swap, insulation, HRV, reshape geometry...)
complex - multi-step design work, comparisons/what-if studies, ambiguous goals, troubleshooting simulations"""


def context_block(summary: dict) -> str:
    """Compact model snapshot sent with the user turn (not in the cached system prompt, since it changes)."""
    zones = "; ".join(f"{z['name']} ({z.get('role')}, {z.get('floor_m2')} m2, heat {z.get('heating_sched')})"
                      for z in summary.get("zones", []))
    env = "; ".join(f"{e['component']} RSI {e['rsi']} {e['area_m2']} m2" for e in summary.get("envelope", []))
    hv = []
    for h in summary.get("hvac", []):
        if "air_loop" in h:
            hv.append(f"air loop {h['air_loop']} -> {', '.join(h['zones'])}")
        elif "plant_loop" in h:
            hv.append(f"plant {h['plant_loop']}")
        elif "zone" in h:
            hv.append(f"{h['zone']}: {', '.join(h['equipment'])}")
    w = summary.get("weather", {})
    return (f"[model v{summary.get('version')}: {summary.get('building')}, {summary.get('floor_area_m2')} m2, "
            f"ACH50 {summary.get('ach50')}, weather {w.get('file') or w.get('city')}]\n"
            f"zones: {zones}\nenvelope: {env}\nhvac: {' | '.join(hv)}")
