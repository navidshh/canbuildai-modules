"""Compact, LLM-readable digest of everything in an H2K file that constrains the house geometry.

HOT2000 has no plan coordinates: only component areas, perimeters, heights, corner counts, the plan-shape
category and the facing direction of every window. The geometry agent reads this digest and proposes a
massing that reproduces those numbers.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from .h2k_parser import BuildingSpec


def _f(e, attr, default=0.0):
    try:
        return float(e.get(attr, default)) if e is not None else default
    except (TypeError, ValueError):
        return default


def _en(e, path):
    return ((e.findtext(f"{path}/English") if e is not None else "") or "").strip()


def _label(e):
    return re.sub("\ufffd+", "?", (e.findtext("Label") or "").strip())


def _r(v, n=3):
    return f"{v:.{n}f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def _attrs(e, skip=()):
    if e is None:
        return ""
    return " ".join(f"{k}={_r(float(v)) if _num(v) else v}" for k, v in e.attrib.items() if k not in skip)


def _num(v):
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _openings(parent, indent, out):
    comps = parent.find("Components")
    if comps is None:
        return
    for w in comps.findall("Window"):
        m = w.find("Measurements")
        out.append(f"{indent}- window id={w.get('id')} \"{_label(w)}\" facing={_en(w, 'FacingDirection') or '?'} "
                   f"count={int(_f(w, 'number', 1))} w={_f(m, 'width') / 1000:.3f}m h={_f(m, 'height') / 1000:.3f}m "
                   f"header_above={_f(m, 'headerHeight'):.2f}m overhang={_f(m, 'overhangWidth'):.2f}m")
    for d in comps.findall("Door"):
        m = d.find("Measurements")
        out.append(f"{indent}- door id={d.get('id')} \"{_label(d)}\" w={_f(m, 'width'):.3f}m h={_f(m, 'height'):.3f}m "
                   f"facing={_en(d, 'FacingDirection') or _en(parent, 'FacingDirection') or '?'}")
        _openings(d, indent + "  ", out)
    for h in comps.findall("FloorHeader"):
        m = h.find("Measurements")
        out.append(f"{indent}- floor header \"{_label(h)}\" height={_f(m, 'height'):.3f}m perimeter={_f(m, 'perimeter'):.3f}m")


def brief(h2k: bytes, spec: BuildingSpec) -> str:
    root = ET.fromstring(h2k)
    house = root.find("House")
    sp = house.find("Specifications")
    comps = house.find("Components")
    nai = house.find("NaturalAirInfiltration/Specifications/House")
    out = ["HOUSE",
           f"type={_en(sp, 'HouseType')} storeys={_en(sp, 'Storeys')} plan_shape={_en(sp, 'PlanShape')} "
           f"front_faces={_en(sp, 'FacingDirection') or '?'} year={_f(sp.find('YearBuilt') if sp is not None else None, 'value'):.0f}",
           f"heated_floor_area above_grade={spec.hfa_above:.1f}m2 below_grade={spec.hfa_below:.1f}m2 "
           f"{'(ESTIMATED - not in the H2K file; volume, walls and ceilings are the reliable targets) ' if spec.hfa_estimated else ''}"
           f"house_volume={_f(nai, 'volume'):.1f}m3 (conditioned, incl. heated basement)",
           "", "ABOVE-GRADE WALLS (height x perimeter; corners = outside corners of that wall run)"]
    for w in comps.findall("Wall"):
        m, c = w.find("Measurements"), w.find("Construction")
        h, p = _f(m, "height"), _f(m, "perimeter")
        out.append(f"* wall id={w.get('id')} \"{_label(w)}\" height={h:.3f}m perimeter={p:.3f}m area={h * p:.1f}m2 "
                   f"corners={c.get('corners', '?') if c is not None else '?'} intersections={c.get('intersections', '?') if c is not None else '?'} "
                   f"adjacent_to_garage_or_enclosed_space={w.get('adjacentEnclosedSpace', 'false')}")
        _openings(w, "  ", out)
    out += ["", "CEILINGS / ROOFS (length = eave length for attics, slope = rise/run)"]
    for c in comps.findall("Ceiling"):
        m = c.find("Measurements")
        out.append(f"* ceiling id={c.get('id')} \"{_label(c)}\" type={_en(c.find('Construction'), 'Type') or '?'} "
                   f"area={_f(m, 'area'):.2f}m2 length={_f(m, 'length'):.2f}m heel_height={_f(m, 'heelHeight'):.2f}m "
                   f"slope={_f(m.find('Slope') if m is not None else None, 'value'):.3f}")
    floors = comps.findall("Floor")
    if floors:
        out += ["", "EXPOSED FLOORS (floor over outside air or over a garage, e.g. cantilevers, rooms over garage)"]
        for fl in floors:
            m = fl.find("Measurements")
            out.append(f"* exposed floor id={fl.get('id')} \"{_label(fl)}\" area={_f(m, 'area'):.2f}m2 length={_f(m, 'length'):.2f}m "
                       f"over_enclosed_space={fl.get('adjacentEnclosedSpace', 'false')}")
    out += ["", "FOUNDATIONS"]
    for tag in ("Basement", "Walkout", "Crawlspace", "Slab"):
        for e in comps.findall(tag):
            cfg = (e.findtext("Configuration") or "").strip()
            fm = e.find("Floor/Measurements")
            wm = e.find("Wall/Measurements")
            line = f"* {tag.lower()} id={e.get('id')} \"{_label(e)}\" config={cfg} exposed_perimeter={_f(e, 'exposedSurfacePerimeter'):.2f}m"
            if fm is not None:
                line += f" floor[{_attrs(fm)}]"
            if wm is not None:
                line += f" wall[{_attrs(wm)}]"
            if tag == "Walkout":
                line += f" walkout[{_attrs(e.find('Measurements'))}]"
            out.append(line)
            _openings(e, "  ", out)
    if not any(comps.findall(t) for t in ("Basement", "Walkout", "Crawlspace", "Slab")):
        out.append("* none (slab on grade assumed)")
    if spec.foundations:
        out += ["", "PARSED FOUNDATIONS (use the index as GeometrySpec level 'foundation')"]
        for i, f in enumerate(spec.foundations):
            out.append(f"[{i}] {f.kind} area={f.area:.1f}m2 perimeter={f.perimeter:.1f}m exposed_perimeter={f.exposed_perimeter:.1f}m "
                       f"wall_height={f.wall_height:.2f}m depth_below_grade={f.depth:.2f}m header_height={f.header_height:.2f}m "
                       f"conditioned={'yes' if f.heated or (f.kind != 'crawlspace' and spec.hfa_below > 1) else 'no'}")
    out += ["", "PARSED TOTALS",
            f"above-grade wall area={sum(w.area for w in spec.walls if w.kind == 'wall'):.1f}m2 "
            f"(+ headers {sum(w.area for w in spec.walls if w.kind == 'header'):.1f}m2)",
            f"ceiling area={sum(c.area for c in spec.ceilings):.1f}m2, exposed floor area={sum(f.area for f in spec.exposed_floors):.1f}m2",
            f"window area={sum(o.area for o in spec.openings if o.kind == 'window'):.1f}m2 in "
            f"{sum(o.count for o in spec.openings if o.kind == 'window')} windows, doors={sum(1 for o in spec.openings if o.kind == 'door')}"]
    return "\n".join(out)
