"""Generate tests/data/sample_plan.pdf: a small synthetic residential drawing set (3 sheets, 1/8" = 1'-0").

Two-storey house 34'-0" x 27'-0" over a full basement, attached 20'-0" x 22'-0" garage on the right, front
facing south, 6/12 gable roof. Matches tests/data/sample_plan.json (the PlanSpec a reader should produce).
Run: python tests/data/make_sample_plan.py
"""
from pathlib import Path

from reportlab.lib.pagesizes import landscape
from reportlab.pdfgen import canvas

PAGE = landscape((11 * 72, 17 * 72))
S = 0.125 * 72  # points per foot at 1/8" = 1'-0"
OUT = Path(__file__).with_name("sample_plan.pdf")


def ftin(ft: float) -> str:
    f = int(ft)
    i = round((ft - f) * 12)
    return f"{f}'-{i}\""


def title_block(c, sheet, title):
    w, h = PAGE
    c.setLineWidth(1.5)
    c.rect(18, 18, w - 36, h - 36)
    c.rect(w - 270, 18, 252, 110)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(w - 260, 108, "MAPLE RESIDENCE")
    c.setFont("Helvetica", 8)
    c.drawString(w - 260, 94, "123 MAPLE STREET, OTTAWA, ONTARIO")
    c.drawString(w - 260, 80, "SINGLE DETACHED - TWO STOREY - NEW CONSTRUCTION 2026")
    c.drawString(w - 260, 66, f"SHEET: {title}")
    c.drawString(w - 260, 52, "SCALE: 1/8\" = 1'-0\" (SITE PLAN 1/32\" = 1'-0\")")
    c.setFont("Helvetica-Bold", 16)
    c.drawString(w - 90, 30, sheet)


def dim_h(c, x0, x1, y, text):
    c.setLineWidth(0.5)
    c.line(x0, y, x1, y)
    for x in (x0, x1):
        c.line(x, y - 4, x, y + 4)
    c.setFont("Helvetica", 7)
    c.drawCentredString((x0 + x1) / 2, y + 3, text)


def dim_v(c, x, y0, y1, text):
    c.setLineWidth(0.5)
    c.line(x, y0, x, y1)
    for y in (y0, y1):
        c.line(x - 4, y, x + 4, y)
    c.saveState()
    c.translate(x - 3, (y0 + y1) / 2)
    c.rotate(90)
    c.setFont("Helvetica", 7)
    c.drawCentredString(0, 0, text)
    c.restoreState()


def opening_h(c, x, y, width_ft, tag, door=False):
    """Window/door on a horizontal wall at plan x (points), centred."""
    wpt = width_ft * S
    c.setFillColorRGB(1, 1, 1)
    c.rect(x - wpt / 2, y - 3, wpt, 6, fill=1, stroke=0)
    c.setFillColorRGB(0, 0, 0)
    c.setLineWidth(0.6)
    c.rect(x - wpt / 2, y - 3, wpt, 6)
    if not door:
        c.line(x - wpt / 2, y, x + wpt / 2, y)
    c.setFont("Helvetica", 6.5)
    c.drawCentredString(x, y + 7, tag)


def opening_v(c, x, y, width_ft, tag):
    wpt = width_ft * S
    c.setFillColorRGB(1, 1, 1)
    c.rect(x - 3, y - wpt / 2, 6, wpt, fill=1, stroke=0)
    c.setFillColorRGB(0, 0, 0)
    c.setLineWidth(0.6)
    c.rect(x - 3, y - wpt / 2, 6, wpt)
    c.line(x, y - wpt / 2, x, y + wpt / 2)
    c.setFont("Helvetica", 6.5)
    c.drawRightString(x - 6, y - 2, tag)


def house_outline(c, ox, oy, garage=True):
    c.setLineWidth(2)
    c.rect(ox, oy, 34 * S, 27 * S)
    if garage:
        c.rect(ox + 34 * S, oy, 20 * S, 22 * S)


def north_arrow(c, x, y):
    c.setLineWidth(1)
    c.circle(x, y, 18)
    p = c.beginPath()
    p.moveTo(x, y + 16)
    p.lineTo(x - 7, y - 10)
    p.lineTo(x, y - 4)
    p.lineTo(x + 7, y - 10)
    p.close()
    c.drawPath(p, fill=1)
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString(x, y + 22, "N")


def sheet1(c):
    title_block(c, "A-101", "SITE PLAN, BASEMENT PLAN, NOTES")
    ox, oy = 70, 420
    c.setFont("Helvetica-Bold", 9)
    c.drawString(ox, oy + 120 * S / 4 + 8, "SITE PLAN 1/32\" = 1'-0\"")
    s = S / 4
    c.setLineWidth(0.6)
    c.rect(ox, oy, 60 * s * 1.6, 120 * s)
    c.setLineWidth(1.5)
    c.rect(ox + 20 * s, oy + 25 * s, 34 * s, 27 * s)
    c.rect(ox + 54 * s, oy + 25 * s, 20 * s, 22 * s)
    c.setFont("Helvetica", 7)
    c.drawString(ox + 20 * s, oy + 10 * s, "MAPLE STREET (FRONT)")
    north_arrow(c, ox + 60 * s * 1.6 - 25, oy + 120 * s - 30)
    # basement plan
    bx, by = 420, 420
    c.setFont("Helvetica-Bold", 9)
    c.drawString(bx, by + 27 * S + 30, "BASEMENT PLAN")
    c.setLineWidth(2)
    c.rect(bx, by, 34 * S, 27 * S)
    dim_h(c, bx, bx + 34 * S, by - 20, ftin(34))
    dim_v(c, bx - 18, by, by + 27 * S, ftin(27))
    for x in (11, 23):
        opening_h(c, bx + x * S, by + 27 * S, 3, "W7")
    c.setFont("Helvetica", 7)
    c.drawCentredString(bx + 17 * S, by + 13 * S, "UNFINISHED BASEMENT (HEATED)")
    c.drawCentredString(bx + 17 * S, by + 11 * S, "8'-0\" POURED CONCRETE FOUNDATION WALL")
    notes = [
        "GENERAL NOTES",
        "1. FOUNDATION: 8\" POURED CONC. WALL, 8'-0\" HIGH, U/S OF FOOTING 6'-0\" BELOW FINISHED GRADE.",
        "   INTERIOR 2x4 STUD WALL WITH R-12 BATT (RSI 2.11) FULL HEIGHT.",
        "2. WALL TYPE W1 (ABOVE GRADE): 2x6 STUDS @ 16\" O.C., R-22 BATT, 1\" XPS (R-5) CONTINUOUS",
        "   EXTERIOR INSULATION - EFFECTIVE RSI 3.60.",
        "3. CEILING: R-50 BLOWN CELLULOSE IN ATTIC (RSI 8.80). ROOF 6/12 PITCH, ASPHALT SHINGLES.",
        "4. WINDOWS: TRIPLE GLAZED LOW-E ARGON, U-0.25 (USI 1.40), SHGC 0.30.",
        "5. EXTERIOR DOORS: INSULATED STEEL.",
        "6. MECHANICAL: HEATING, VENTILATION AND HOT WATER BY MECHANICAL CONTRACTOR (SEE MECH. DRAWINGS).",
        "",
        "AREAS: BASEMENT 918 SQ FT | MAIN FLOOR 918 SQ FT | SECOND FLOOR 918 SQ FT | GARAGE 440 SQ FT",
    ]
    c.setFont("Helvetica", 7.5)
    y = 330
    for n in notes:
        c.drawString(420, y, n)
        y -= 11
    sched = [("TAG", "TYPE", "W x H", "QTY"), ("W1", "CASEMENT", "5'-0\" x 5'-0\"", "2"), ("W2", "CASEMENT", "4'-0\" x 4'-0\"", "2"),
             ("W3", "CASEMENT", "3'-0\" x 4'-0\"", "1"), ("W4", "CASEMENT", "4'-0\" x 4'-0\"", "3"),
             ("W5", "CASEMENT", "3'-4\" x 4'-0\"", "2"), ("W6", "AWNING", "2'-0\" x 3'-0\"", "1"),
             ("W7", "HOPPER", "3'-0\" x 1'-6\"", "2"), ("D1", "ENTRY DOOR", "3'-0\" x 6'-8\"", "1"),
             ("D2", "PATIO SLIDER", "6'-0\" x 6'-8\"", "1")]
    c.setFont("Helvetica-Bold", 8)
    c.drawString(70, 350, "WINDOW & DOOR SCHEDULE")
    y = 336
    for row in sched:
        c.setFont("Helvetica-Bold" if row[0] == "TAG" else "Helvetica", 7.5)
        for k, x in enumerate((70, 100, 170, 240)):
            c.drawString(x, y, row[k])
        y -= 11


def sheet2(c):
    title_block(c, "A-102", "MAIN & SECOND FLOOR PLANS")
    for k, (ox, label) in enumerate(((80, "MAIN FLOOR PLAN"), (680, "SECOND FLOOR PLAN"))):
        oy = 380
        c.setFont("Helvetica-Bold", 9)
        c.drawString(ox, oy + 27 * S + 34, label)
        house_outline(c, ox, oy, garage=(k == 0))
        dim_h(c, ox, ox + 34 * S, oy - 24, ftin(34))
        dim_v(c, ox - 18, oy, oy + 27 * S, ftin(27))
        c.setFont("Helvetica", 7)
        if k == 0:
            dim_h(c, ox + 34 * S, ox + 54 * S, oy - 24, ftin(20))
            dim_v(c, ox + 54 * S + 18, oy, oy + 22 * S, ftin(22))
            c.drawCentredString(ox + 44 * S, oy + 11 * S, "GARAGE")
            c.drawCentredString(ox + 44 * S, oy + 9 * S, "(UNHEATED)")
            opening_h(c, ox + 17 * S, oy, 3, "D1", door=True)
            for x in (8, 27):
                opening_h(c, ox + x * S, oy, 5, "W1")
            opening_h(c, ox + 10 * S, oy + 27 * S, 6, "D2", door=True)
            for x in (20, 28):
                opening_h(c, ox + x * S, oy + 27 * S, 4, "W2")
            opening_v(c, ox, oy + 14 * S, 3, "W3")
            c.drawCentredString(ox + 9 * S, oy + 18 * S, "LIVING")
            c.drawCentredString(ox + 25 * S, oy + 18 * S, "KITCHEN / DINING")
            c.drawCentredString(ox + 17 * S, oy - 40, "CEILING HEIGHT 9'-0\"")
        else:
            for x in (7, 17, 27):
                opening_h(c, ox + x * S, oy, 4, "W4")
            for x in (10, 24):
                opening_h(c, ox + x * S, oy + 27 * S, 3.33, "W5")
            opening_v(c, ox, oy + 14 * S, 2, "W6")
            for x, n in ((8, "BEDROOM 2"), (26, "PRIMARY BEDROOM")):
                c.drawCentredString(ox + x * S, oy + 18 * S, n)
            c.drawCentredString(ox + 17 * S, oy + 6 * S, "BEDROOM 3      BATH")
            c.drawCentredString(ox + 17 * S, oy - 40, "CEILING HEIGHT 8'-0\"")
        c.drawCentredString(ox + 17 * S, oy - 52, "FRONT (MAPLE STREET)")


def elevation(c, ox, oy, label, width_ft, wins, garage_side=None, door=None, gable_end=False):
    """House walls from grade (+0) to the ceiling (+19'-11"), dashed basement, garage, 6/12 roof."""
    c.setFont("Helvetica-Bold", 9)
    c.drawString(ox, oy - 8 * S, label)
    c.setLineWidth(0.6)
    total = width_ft + (20 if garage_side else 0)
    c.line(ox - 15, oy, ox + total * S + 15, oy)
    c.setFont("Helvetica", 6.5)
    c.drawString(ox + total * S + 2, oy + 2, "GRADE")
    hx = ox + (20 * S if garage_side == "left" else 0)
    top = 19.9
    c.setLineWidth(1.5)
    c.rect(hx, oy, width_ft * S, top * S)
    p = c.beginPath()
    if gable_end:  # ridge perpendicular to this view: gable triangle
        p.moveTo(hx, oy + top * S)
        p.lineTo(hx + width_ft / 2 * S, oy + (top + width_ft / 4) * S)
        p.lineTo(hx + width_ft * S, oy + top * S)
    else:  # ridge parallel to this view: roof plane seen as a band up to the ridge
        p.moveTo(hx, oy + top * S)
        p.lineTo(hx, oy + (top + 6.75) * S)
        p.lineTo(hx + width_ft * S, oy + (top + 6.75) * S)
        p.lineTo(hx + width_ft * S, oy + top * S)
    c.drawPath(p)
    c.setDash(3, 2)
    c.rect(hx, oy - 6 * S, width_ft * S, 6 * S)
    c.setDash()
    if garage_side:
        gx = ox if garage_side == "left" else ox + width_ft * S
        c.rect(gx, oy, 20 * S, 9.5 * S)
        p = c.beginPath()
        p.moveTo(gx, oy + 9.5 * S)
        p.lineTo(gx + 20 * S, oy + 9.5 * S)
        c.drawPath(p)
    c.setFont("Helvetica", 6)
    for (x, z, w, h, tag) in wins:
        c.rect(hx + x * S, oy + z * S, w * S, h * S)
        c.drawCentredString(hx + (x + w / 2) * S, oy + (z + h) * S + 2, tag)
    if door:
        x, w, tag = door
        c.rect(hx + x * S, oy + 2.9 * S, w * S, 6.67 * S)
        c.drawCentredString(hx + (x + w / 2) * S, oy + 9.8 * S, tag)


def sheet3(c):
    title_block(c, "A-201", "ELEVATIONS & SECTION")
    elevation(c, 70, 500, "SOUTH (FRONT) ELEVATION", 34, [(5.5, 4.4, 5, 5, "W1"), (24.5, 4.4, 5, 5, "W1"),
              (5, 14.2, 4, 4, "W4"), (15, 14.2, 4, 4, "W4"), (25, 14.2, 4, 4, "W4")], "right", (15.5, 3, "D1"))
    elevation(c, 660, 500, "NORTH (REAR) ELEVATION", 34, [(4, 5.4, 4, 4, "W2"), (12, 5.4, 4, 4, "W2"),
              (8.3, 14.2, 3.33, 4, "W5"), (22.3, 14.2, 3.33, 4, "W5"), (9.5, -1.8, 3, 1.5, "W7"),
              (21.5, -1.8, 3, 1.5, "W7")], "left", (21, 6, "D2"))
    elevation(c, 70, 130, "WEST (LEFT) ELEVATION", 27, [(12, 4.4, 3, 4, "W3"), (13, 15.2, 2, 3, "W6")], gable_end=True)
    elevation(c, 360, 130, "EAST (RIGHT) ELEVATION", 27, [], "left", gable_end=True)
    sx, sy = 800, 190
    c.setFont("Helvetica-Bold", 9)
    c.drawString(sx, sy - 9 * S, "BUILDING SECTION A-A")
    c.setFont("Helvetica", 6)
    levels = [(-6, "T/O BSMT SLAB -6'-0\""), (0, "GRADE +0'-0\""), (2.9, "MAIN FLOOR +2'-11\" (8'-0\" FDN WALL + JOISTS)"),
              (11.9, "SECOND FLOOR +11'-11\" (9'-0\" CLG + 1'-0\" FLOOR)"), (19.9, "CEILING +19'-11\" (8'-0\" CLG)")]
    for z, t in levels:
        c.line(sx, sy + z * S, sx + 27 * S, sy + z * S)
        c.drawString(sx + 27 * S + 4, sy + z * S - 2, t)
    p = c.beginPath()
    p.moveTo(sx, sy + 19.9 * S)
    p.lineTo(sx + 13.5 * S, sy + (19.9 + 6.75) * S)
    p.lineTo(sx + 27 * S, sy + 19.9 * S)
    c.drawPath(p)
    c.drawString(sx + 15 * S, sy + 25.5 * S, "6/12 PITCH, RIDGE PARALLEL TO STREET")
    c.drawString(70, 34, "GARAGE: 9'-6\" WALLS, 4/12 GABLE ROOF, RIDGE PERPENDICULAR TO STREET, UNHEATED")


def main():
    c = canvas.Canvas(str(OUT), pagesize=PAGE)
    for sheet in (sheet1, sheet2, sheet3):
        sheet(c)
        c.showPage()
    c.save()
    print(OUT, OUT.stat().st_size)


if __name__ == "__main__":
    main()
