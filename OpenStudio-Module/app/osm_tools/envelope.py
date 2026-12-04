"""Construction helpers: opaque assemblies sized to a target effective RSI, simple glazing."""

from __future__ import annotations

import openstudio

OS = openstudio.model

# (thickness m, conductivity W/mK, density kg/m3, specific heat J/kgK)
GYP = (0.0127, 0.16, 800, 1090)
SIDING = (0.013, 0.09, 530, 1300)
SHEATH = (0.019, 0.12, 545, 1210)
SHINGLE = (0.006, 0.08, 1120, 1260)
PLY = (0.0127, 0.12, 545, 1210)
CONC = (0.203, 1.95, 2240, 900)
SLAB = (0.10, 1.95, 2240, 900)
SOIL = (0.05, 1.0, 1500, 900)
FILMS = {"wall": 0.15, "roof": 0.14, "door": 0.15, "exposed_floor": 0.19, "foundation_wall": 0.12, "slab": 0.16}

# component -> (outside..inside fixed layers, insulation position index)
ASSEMBLIES = {
    "wall": ([("Wood siding", SIDING), ("Wall sheathing", SHEATH), None, ("Gypsum 1/2in", GYP)]),
    "roof": ([("Asphalt shingles", SHINGLE), ("Plywood 1/2in", PLY), None, ("Gypsum 1/2in", GYP)]),
    "exposed_floor": ([("Plywood 1/2in", PLY), None, ("Plywood 1/2in", PLY)]),
    "foundation_wall": ([("Concrete foundation wall 8in", CONC), None, ("Gypsum 1/2in", GYP)]),
    "slab": ([None, ("Concrete slab 4in", SLAB)]),
    "crawl_floor": ([("Soil/gravel floor", SOIL)]),
    "door": ([None]),
}
KIVA_COMPONENTS = ("foundation_wall", "slab", "crawl_floor")


def _r(t) -> float:
    return t[0] / t[1]


def _material(model, name, props):
    found = model.getStandardOpaqueMaterialByName(name)
    if found.is_initialized():
        return found.get()
    m = OS.StandardOpaqueMaterial(model, "MediumRough", *props)
    m.setName(name)
    return m


def opaque(model: OS.Model, component: str, rsi: float, name: str | None = None) -> OS.Construction:
    """Construction whose RSI (incl. air films) equals `rsi`. Insulation is massless when thin."""
    layers_def = ASSEMBLIES[component]
    films = FILMS.get(component, 0.0) if component not in ("foundation_wall", "slab") else 0.0
    fixed_r = sum(_r(p) for item in layers_def if item for _, p in [item])
    ins_r = max(rsi - films - fixed_r, 0.01)
    name = name or f"{component.replace('_', ' ').title()} RSI {rsi:.2f}"
    existing = model.getConstructionByName(name)
    if existing.is_initialized():
        return existing.get()
    layers = []
    for item in layers_def:
        if item is None:
            if component in KIVA_COMPONENTS:
                if ins_r <= 0.011:
                    continue  # uninsulated; Kiva only accepts regular (massed) materials
                thick = max(ins_r * 0.04, 0.01)
                m = OS.StandardOpaqueMaterial(model, "MediumRough", thick, thick / ins_r, 30, 1200)
            elif ins_r > 0.3:
                k = 0.04
                m = OS.StandardOpaqueMaterial(model, "MediumRough", ins_r * k, k, 30, 1200)
            else:
                m = OS.MasslessOpaqueMaterial(model, "MediumRough", ins_r)
            m.setName(f"{name} insulation R{ins_r:.2f}")
            layers.append(m)
        else:
            layers.append(_material(model, item[0], item[1]))
    c = OS.Construction(model)
    c.setName(name)
    c.setLayers(OS.MaterialVector(layers))
    c.additionalProperties().setFeature("osm_agent_component", component)
    c.additionalProperties().setFeature("osm_agent_rsi", float(rsi))
    return c


def glazing(model: OS.Model, u: float, shgc: float) -> OS.Construction:
    name = f"Window U{u:.2f} SHGC{shgc:.2f}"
    existing = model.getConstructionByName(name)
    if existing.is_initialized():
        return existing.get()
    g = OS.SimpleGlazing(model, u, shgc)
    g.setName(f"Glazing U{u:.2f} SHGC{shgc:.2f}")
    g.setVisibleTransmittance(min(0.9, max(0.1, 0.7 * shgc / 0.6)))
    c = OS.Construction(model)
    c.setName(name)
    c.setLayers(OS.MaterialVector([g]))
    c.additionalProperties().setFeature("osm_agent_component", "window")
    return c


def interior_floor(model: OS.Model) -> tuple[OS.Construction, OS.Construction]:
    found = model.getConstructionByName("Interior floor (wood joists)")
    if found.is_initialized():
        return found.get(), model.getConstructionByName("Interior ceiling (wood joists)").get()
    c = OS.Construction(model)
    c.setName("Interior floor (wood joists)")
    cav = OS.MasslessOpaqueMaterial(model, "MediumRough", 0.18)
    cav.setName("Joist cavity")
    c.setLayers(OS.MaterialVector([_material(model, "Gypsum 1/2in", GYP), cav, _material(model, "Plywood 1/2in", PLY)]))
    r = c.reverseConstruction()
    r.setName("Interior ceiling (wood joists)")
    return c, r


def construction_rsi(c: OS.ConstructionBase) -> float | None:
    lc = c.to_LayeredConstruction()
    if not lc.is_initialized():
        return None
    cond = lc.get().thermalConductance()
    if not cond.is_initialized() or cond.get() <= 0:
        return None
    comp = c.additionalProperties().getFeatureAsString("osm_agent_component")
    films = FILMS.get(comp.get(), 0.0) if comp.is_initialized() and comp.get() not in ("foundation_wall", "slab") else 0.0
    return 1 / cond.get() + films
