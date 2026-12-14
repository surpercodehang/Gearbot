"""Synthetic unseen-PDF verification for GearBot's generalized printed-to-fit NX capabilities.

Generates a brand-new 600-DPI quantized, printed-to-fit (0.30x) multi-view vector PDF with
ZERO PDF font text (100% single-stroke SHX vector numerals) exercising:
  1. Composed Ø symbols (4 quadrant Bezier arcs + diagonal slash) on plain & stacked-limit dims
  2. Chamfer + p96 Hausdorff numeral disambiguation (Ø36.98 / 36.95 containing '9' vs '8')
  3. DIMBREAK broken collinear extension lines (360.00 crossing 62.00)
  4. Split-tail collinear external leader (14.00)
  5. Segmented 4-quadrant ARC end-view concentric circles recovered via Kasa LS circle fit
     and cross-view coupled to Main View Ø50.00
  6. Associative ANSI31 section hatching upgraded to native HATCH
  7. Undimensioned chamfer angle isolation (0.000 mm Y-drift on length stretch, 0.000 mm X-drift
     on diameter edit, and 0.000 mm round-trip error under live AutoCAD GearBotDimensionLive.dll)

Usage:
  python unseen-printed-to-fit-nx.py make <output.pdf>
  python unseen-printed-to-fit-nx.py verify <转换记录.json>
"""
import json
import math
import shutil
import sys
import tempfile
from pathlib import Path

import ezdxf
from ezdxf.fonts import shapefile
from ezdxf.math import Vec2
import pymupdf

ROOT = Path(__file__).resolve().parents[1] / "src" / "pdf_dwg"
sys.path.insert(0, str(ROOT))
from engine.cad_tools import CAD_DIR
from engine.param_builder import cold_reload_mutate

MM = 72.0 / 25.4
GRID = 25.4 / 600.0  # 600-DPI vector plotter grid (0.042333 mm)
W, H = 220.0, 140.0
SCALE = 0.30


def q(val):
    return round(val / GRID) * GRID


def pt(x, y):
    return pymupdf.Point(q(x) * MM, (H - q(y)) * MM)


def draw_line(page, p0, p1, width=0.13):
    page.draw_line(pt(*p0), pt(*p1), color=(0, 0, 0), width=width * MM)


def draw_poly(page, pts, width=0.25, closed=False):
    for a, b in zip(pts, pts[1:]):
        draw_line(page, a, b, width=width)
    if closed and len(pts) >= 3:
        draw_line(page, pts[-1], pts[0], width=width)


def draw_quadrant_arc_circle(page, cx, cy, r, width=0.25):
    """Draw a circle as 4 independent 90-deg cubic Bezier arcs quantized to 600-DPI."""
    k = 0.5522847498 * r
    quads = [
        ((cx + r, cy), (cx + r, cy + k), (cx + k, cy + r), (cx, cy + r)),
        ((cx, cy + r), (cx - k, cy + r), (cx - r, cy + k), (cx - r, cy)),
        ((cx - r, cy), (cx - r, cy - k), (cx - k, cy - r), (cx, cy - r)),
        ((cx, cy - r), (cx + k, cy - r), (cx + r, cy - k), (cx + r, cy)),
    ]
    for p0, p1, p2, p3 in quads:
        page.draw_bezier(pt(*p0), pt(*p1), pt(*p2), pt(*p3), color=(0, 0, 0), width=width * MM)


def draw_arrow(page, tip, inward, length=0.90, half_w=0.20):
    t = Vec2(tip)
    u = Vec2(inward).normalize()
    n = u.orthogonal()
    base = t + u * length
    a = base + n * half_w
    b = base - n * half_w
    shape = page.new_shape()
    shape.draw_polyline([pt(t.x, t.y), pt(a.x, a.y), pt(b.x, b.y), pt(t.x, t.y)])
    shape.finish(color=(0, 0, 0), fill=(0, 0, 0), width=0.05 * MM)
    shape.commit()


def _load_shx_font():
    for name in ("simplex", "romans", "isocp"):
        path = CAD_DIR / "Fonts" / f"{name}.shx"
        if path.is_file():
            return shapefile.readfile(str(path))
    raise RuntimeError("No AutoCAD SHX font available for synthetic vector numeral rendering.")


def draw_composed_dia(page, cx, cy, size, width=0.11):
    """Draw NX-style composed Ø symbol: 4 quadrant Bezier arcs + diagonal 2-pt slash."""
    r = 0.45 * size
    draw_quadrant_arc_circle(page, cx, cy, r, width=width)
    dx, dy = 0.42 * size, 0.72 * size
    draw_line(page, (cx - dx, cy - dy), (cx + dx, cy + dy), width=width)


def draw_shx_string(page, font, text, x_left, y_bot, height=0.90, width=0.11):
    """Render single-stroke vector numerals directly from AutoCAD SHX paths."""
    # Reference digit height from '0'
    ref_paths = [list(s.flattening(0.15)) for s in font.render_shape(ord("0")).sub_paths()]
    ref_ys = [p.y for path in ref_paths for p in path]
    ref_h = max(ref_ys) - min(ref_ys)
    scale = height / ref_h
    cursor = x_left
    for ch in text:
        if ch == " ":
            cursor += 0.35 * height
            continue
        if ch == "Ø":
            draw_composed_dia(page, cursor + 0.48 * height, y_bot + 0.50 * height, height, width=width)
            cursor += 1.25 * height
            continue
        if ch == ".":
            ds = 0.18 * height
            pts_dot = [pt(cursor, y_bot), pt(cursor + ds, y_bot), pt(cursor + ds, y_bot + ds), pt(cursor, y_bot + ds), pt(cursor, y_bot)]
            page.draw_polyline(pts_dot, color=(0, 0, 0), width=width * MM)
            cursor += ds + 0.24 * height
            continue
        glyph = font.render_shape(ord(ch))
        paths = [list(s.flattening(0.15)) for s in glyph.sub_paths() if len(list(s.flattening(0.15))) >= 2]
        if not paths:
            cursor += 0.4 * height
            continue
        xs = [p.x for path in paths for p in path]
        ys = [p.y for path in paths for p in path]
        min_x, max_x = min(xs), max(xs)
        min_y = min(ys)
        y_off = 0.0
        for path in paths:
            pts_mm = [pt(cursor + (p.x - min_x) * scale, y_bot + y_off + (p.y - min_y) * scale) for p in path]
            if len(pts_mm) >= 2:
                page.draw_polyline(pts_mm, color=(0, 0, 0), width=width * MM)
        adv = max((max_x - min_x) * scale, 0.16 * height if ch in (".", "1") else 0.55 * height)
        cursor += adv + 0.24 * height
    return cursor - x_left


def draw_clipped_hatch(page, poly_pts, spacing=1.5, width=0.11):
    """Draw 45-deg ANSI31 parallel hatch lines clipped cleanly inside a closed polygon."""
    xs = [p[0] for p in poly_pts]
    ys = [p[1] for p in poly_pts]
    # Parameterize lines y - x = c
    c_min = min(y - x for x, y in poly_pts)
    c_max = max(y - x for x, y in poly_pts)
    step = spacing * math.sqrt(2.0)
    edges = list(zip(poly_pts, poly_pts[1:] + poly_pts[:1]))
    c = c_min + step * 0.6
    while c < c_max - 0.2:
        hits = []
        for (x0, y0), (x1, y1) in edges:
            d0 = (y0 - x0) - c
            d1 = (y1 - x1) - c
            if (d0 <= 0 < d1) or (d1 <= 0 < d0):
                t = -d0 / (d1 - d0)
                hx = x0 + t * (x1 - x0)
                hy = y0 + t * (y1 - y0)
                hits.append((hx, hy))
        hits.sort(key=lambda p: p[0])
        for a, b in zip(hits[0::2], hits[1::2]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.35:
                draw_line(page, a, b, width=width)
        c += step


def make_pdf(target):
    font = _load_shx_font()
    doc = pymupdf.open()
    page = doc.new_page(width=W * MM, height=H * MM)

    cy = 72.0
    x0 = 62.0
    # Design dimensions (mm), plotted at s0 = 0.30 (600-DPI quantized):
    #   L_flange = 14.00, L_journal = 62.00, L_total = 360.00
    #   D_flange = 50.00, D_journal = 36.98/36.95 (mid 36.965), D_shaft = 28.00
    #   Undimensioned right-end chamfer: dx=4.0 -> 356..360, D=28..20
    x_fl = x0 + 14.00 * SCALE      # 66.20
    x_jn = x0 + 62.00 * SCALE      # 80.60
    x_ch = x0 + 356.00 * SCALE     # 168.80
    x_end = x0 + 360.00 * SCALE    # 170.00

    r_fl = 0.5 * 50.00 * SCALE     # 7.50
    r_jn = 0.5 * 36.965 * SCALE    # 5.54475
    r_sh = 0.5 * 28.00 * SCALE     # 4.20
    r_ch = 0.5 * 20.00 * SCALE     # 3.00

    # --- 1. Left End View (center = (30, 72)): 3 concentric 4-quadrant ARC circles ---
    ex = 30.0
    draw_quadrant_arc_circle(page, ex, cy, r_fl, width=0.25)   # Ø50.00 (coupled to Main View!)
    draw_quadrant_arc_circle(page, ex, cy, r_jn, width=0.25)   # Ø36.965
    draw_quadrant_arc_circle(page, ex, cy, r_ch, width=0.25)   # Ø20.00

    # --- 2. Main Section View (shaft with undimensioned right chamfer + ANSI31 hatching) ---
    shaft_poly = [
        (x0, cy - r_fl), (x_fl, cy - r_fl), (x_fl, cy - r_jn), (x_jn, cy - r_jn),
        (x_jn, cy - r_sh), (x_ch, cy - r_sh), (x_end, cy - r_ch),
        (x_end, cy + r_ch), (x_ch, cy + r_sh), (x_jn, cy + r_sh),
        (x_jn, cy + r_jn), (x_fl, cy + r_jn), (x_fl, cy + r_fl), (x0, cy + r_fl),
    ]
    draw_poly(page, shaft_poly, width=0.25, closed=True)
    draw_clipped_hatch(page, shaft_poly, spacing=1.55, width=0.11)

    # --- 3. Dimensions (all vector-stroked SHX, thin lw=0.13) ---
    # 3a. 360.00 overall length at y=94.0 with DIMBREAK gap on left extension across y=88.4 (62.00)!
    y_360 = 94.0
    y_62 = 88.4
    y_14 = 83.0
    # Left extension for 360.00 broken by 1.6 mm DIMBREAK at y_62 (87.6..89.2):
    draw_line(page, (x0, cy + r_fl + 0.35), (x0, y_62 - 0.8), width=0.13)
    draw_line(page, (x0, y_62 + 0.8), (x0, y_360 + 0.7), width=0.13)
    draw_line(page, (x_end, cy + r_ch + 0.35), (x_end, y_360 + 0.7), width=0.13)
    mid_360 = (x0 + x_end) / 2.0
    draw_line(page, (x0, y_360), (mid_360 - 3.6, y_360), width=0.13)
    draw_line(page, (mid_360 + 3.6, y_360), (x_end, y_360), width=0.13)
    draw_arrow(page, (x0, y_360), (1, 0))
    draw_arrow(page, (x_end, y_360), (-1, 0))
    draw_shx_string(page, font, "360.00", mid_360 - 2.6, y_360 - 0.45, height=0.90)

    # 3b. 62.00 journal step at y=88.4
    draw_line(page, (x0, y_62 - 0.6), (x0, y_62 + 0.6), width=0.13)
    draw_line(page, (x_jn, cy + r_jn + 0.35), (x_jn, y_62 + 0.7), width=0.13)
    mid_62 = (x0 + x_jn) / 2.0
    draw_line(page, (x0, y_62), (mid_62 - 3.0, y_62), width=0.13)
    draw_line(page, (mid_62 + 3.0, y_62), (x_jn, y_62), width=0.13)
    draw_arrow(page, (x0, y_62), (1, 0))
    draw_arrow(page, (x_jn, y_62), (-1, 0))
    draw_shx_string(page, font, "62.00", mid_62 - 2.2, y_62 - 0.45, height=0.90)

    # 3c. 14.00 flange length at y=83.0 with SPLIT-TAIL collinear external leader protruding left!
    draw_line(page, (x_fl, cy + r_fl + 0.35), (x_fl, y_14 + 0.7), width=0.13)
    # Segment 1: spanning (x0 - 0.30, x_fl) + Segment 2: collinear tail (x0 - 2.10, x0 - 0.30)
    draw_line(page, (x0 - 0.30, y_14), (x_fl, y_14), width=0.13)
    draw_line(page, (x0 - 2.10, y_14), (x0 - 0.30, y_14), width=0.13)
    draw_arrow(page, (x0, y_14), (1, 0))
    draw_arrow(page, (x_fl, y_14), (-1, 0))
    draw_shx_string(page, font, "14.00", x0 - 7.4, y_14 - 0.45, height=0.90)

    # 3d. Ø50.00 vertical diameter at x=52.0 with composed Ø (couples to Left End View!)
    x_d50 = 52.0
    draw_line(page, (x0 - 0.35, cy - r_fl), (x_d50 - 0.7, cy - r_fl), width=0.13)
    draw_line(page, (x0 - 0.35, cy + r_fl), (x_d50 - 0.7, cy + r_fl), width=0.13)
    draw_line(page, (x_d50, cy - r_fl), (x_d50, cy - 1.2), width=0.13)
    draw_line(page, (x_d50, cy + 1.2), (x_d50, cy + r_fl), width=0.13)
    draw_arrow(page, (x_d50, cy - r_fl), (0, 1))
    draw_arrow(page, (x_d50, cy + r_fl), (0, -1))
    draw_shx_string(page, font, "Ø50.00", x_d50 - 2.9, cy - 0.45, height=0.90)

    # 3e. Ø36.98 / 36.95 stacked limit diameter at x=73.4 with elbow leader below (tests 9 vs 8 + composed Ø!)
    x_d36 = 73.4
    y_elb = 59.5
    # Continuous stem extending below bottom arrow to elbow at y_elb, then horizontal landing right
    draw_line(page, (x_d36, y_elb), (x_d36, cy + r_jn), width=0.13)
    draw_line(page, (x_d36, y_elb), (x_d36 + 2.4, y_elb), width=0.13)
    draw_arrow(page, (x_d36, cy - r_jn), (0, 1))
    draw_arrow(page, (x_d36, cy + r_jn), (0, -1))
    draw_composed_dia(page, x_d36 + 3.4, y_elb, 0.90, width=0.11)
    draw_shx_string(page, font, "36.98", x_d36 + 4.4, y_elb + 0.35, height=0.90)
    draw_shx_string(page, font, "36.95", x_d36 + 4.4, y_elb - 1.25, height=0.90)

    # 3f. Ø28.00 vertical diameter at x=128.0 with elbow leader below (clean vertical dim on shaft)
    x_d28 = 128.0
    y_elb2 = 60.5
    draw_line(page, (x_d28, y_elb2), (x_d28, cy + r_sh), width=0.13)
    draw_line(page, (x_d28, y_elb2), (x_d28 + 2.4, y_elb2), width=0.13)
    draw_arrow(page, (x_d28, cy - r_sh), (0, 1))
    draw_arrow(page, (x_d28, cy + r_sh), (0, -1))
    draw_shx_string(page, font, "Ø28.00", x_d28 + 3.0, y_elb2 - 0.45, height=0.90)

    doc.save(str(target))
    doc.close()


def verify(report_path):
    report = json.loads(Path(report_path).read_text("utf-8"))
    assert not report.get("parameterError"), f"parameterError: {report.get('parameterError')}"
    param = report["parametric"]
    cov = param["coverage"]
    stats = param["coverageStats"]
    gp = stats.get("generalPipeline") or {}
    print("GENERAL PIPELINE:", json.dumps(gp, ensure_ascii=False))
    assert gp.get("mode") == "general-automatic" and gp.get("zeroDrawingHardcoding") is True, gp

    callouts = cov.get("sourceCallouts", [])
    texts = [c["sourceText"] for c in callouts]
    print("VERIFIED CALLOUTS:", [(c["parameter"], c["sourceText"], c.get("diameter")) for c in callouts])
    assert len(callouts) >= 6, f"Expected >= 6 callouts, got {texts}"
    for expected in ("360.00", "62.00", "14.00", "Ø50.00", "Ø28.00"):
        assert any(expected in t for t in texts), f"Missing {expected} in {texts}"
    assert any("36.98" in t and "36.95" in t for t in texts), f"Stacked limit 36.98/36.95 misread or missing: {texts}"

    # Verify 0 overlaps, tolerance trials passed, associative hatch upgraded, cross-view Ø50 coupled
    layout = stats["readoutLayout"]
    assert layout["nominal"]["remainingOverlaps"] == 0, layout
    assert layout["trial"]["remainingOverlaps"] == 0, layout
    assert stats["toleranceTrials"]["status"] == "passed", stats["toleranceTrials"]
    hatches = stats["hatchChecks"]
    assert hatches["nominal"]["hatches"] >= 1 and hatches["nativeEdit"]["hatches"] >= 1, hatches
    coupled = cov.get("coupledProjectedCircles", [])
    assert len(coupled) >= 1 and any("50" in c["sourceText"] for c in coupled), f"Ø50 cross-view missing: {coupled}"
    side_handle = next(c["handle"] for c in coupled if "50" in c["sourceText"])

    def find_ctrl(needle):
        hits = [c["directControl"] for c in callouts if needle in c["sourceText"] and c.get("directControl")]
        assert len(hits) == 1, f"Expected unique control for {needle}, got {hits}"
        return hits[0]

    p_360 = find_ctrl("360.00")
    p_50 = find_ctrl("50.00")
    p_28 = find_ctrl("28.00")

    dwg = next(Path(report_path).parent.glob("*-参数化.dwg"))
    with tempfile.TemporaryDirectory(prefix="gearbot-nx-verify-") as tmp:
        job = Path(tmp)
        work_dwg = job / dwg.name
        shutil.copy2(dwg, work_dwg)

        # Export nominal DXF and run 3 LIVE native-edit tests (run_paramsync=False, load_live_sync=True)
        cold_reload_mutate(work_dwg, {}, job / "nom.dwg", job / "nom.dxf", run_paramsync=False, load_live_sync=False)
        cold_reload_mutate(work_dwg, {p_360: 410.0}, job / "len410.dwg", job / "len410.dxf", run_paramsync=False, load_live_sync=True)
        cold_reload_mutate(job / "len410.dwg", {p_360: 360.0}, job / "rt.dwg", job / "rt.dxf", run_paramsync=False, load_live_sync=True)
        cold_reload_mutate(work_dwg, {p_50: 60.0}, job / "dia60.dwg", job / "dia60.dxf", run_paramsync=False, load_live_sync=True)
        cold_reload_mutate(work_dwg, {p_28: 34.0}, job / "dia34.dwg", job / "dia34.dxf", run_paramsync=False, load_live_sync=True)

        d0, dl, dr, d60, d34 = [ezdxf.readfile(job / f) for f in ("nom.dxf", "len410.dxf", "rt.dxf", "dia60.dxf", "dia34.dxf")]

        def max_axis_delta(a, b, ax):
            mx = 0.0
            for e in b.modelspace():
                e0 = a.entitydb.get(e.dxf.handle)
                if not e0:
                    continue
                t = e.dxftype()
                if t == "LINE":
                    p0, p1 = [e0.dxf.start, e0.dxf.end], [e.dxf.start, e.dxf.end]
                elif t == "LWPOLYLINE":
                    p0, p1 = list(e0.get_points("xy")), list(e.get_points("xy"))
                else:
                    continue
                if len(p0) != len(p1):
                    continue
                mx = max(mx, max(abs(q[ax] - p[ax]) for p, q in zip(p0, p1)))
            return mx

        # Proof 1: Stretch 360 -> 410 (+15 mm paper X), ZERO Y-drift, ZERO round-trip error, hatch intact
        dx_len = max_axis_delta(d0, dl, 0)
        dy_len = max_axis_delta(d0, dl, 1)
        rt_err = max(max_axis_delta(d0, dr, 0), max_axis_delta(d0, dr, 1))
        assert abs(dx_len - 50.0 * SCALE) < 0.08, f"Expected +15.0 mm stretch, got {dx_len:.4f}"
        assert dy_len < 0.005, f"Undimensioned chamfer leaked into Y during length stretch: max_dY={dy_len:.4f}"
        assert rt_err < 0.005, f"Round-trip residual too large: {rt_err:.6f}"
        assert len(list(dl.modelspace().query("HATCH"))) >= 1, "Associative hatch lost after stretch"
        print(f"PROOF 1 PASS: 360->410 stretched +{dx_len:.4f}mm, Y-drift={dy_len:.6f}mm, RT-err={rt_err:.6f}mm")

        # Proof 2: Cross-view Ø50 -> Ø60 expands Left End View 4-ARC circle synchronously (+3.0 mm paper)
        c0 = d0.entitydb.get(side_handle)
        c1 = d60.entitydb.get(side_handle)
        assert c0 and c1 and c0.dxftype() == "CIRCLE" and c1.dxftype() == "CIRCLE"
        dd = 2.0 * (c1.dxf.radius - c0.dxf.radius)
        assert abs(dd - 10.0 * SCALE) < 0.08, f"SideView circle delta mismatch: got {dd:.4f}, exp {10.0*SCALE:.4f}"
        print(f"PROOF 2 PASS: Main Ø50->Ø60 drove SideView 4-ARC circle dd=+{dd:.4f}mm")

        # Proof 3: Ø28 -> Ø34 moves symmetrically in Y with ZERO X-drift
        dx_28 = max_axis_delta(d0, d34, 0)
        dy_28 = max_axis_delta(d0, d34, 1)
        assert dx_28 < 0.005, f"Ø28 edit leaked into X: {dx_28:.4f}"
        assert abs(dy_28 - 0.5 * 6.0 * SCALE) < 0.05, f"Ø28 radial delta mismatch: got {dy_28:.4f}, exp {0.5*6.0*SCALE:.4f}"
        print(f"PROOF 3 PASS: Ø28->Ø34 expanded ±{dy_28:.4f}mm with X-drift={dx_28:.6f}mm")


if __name__ == "__main__":
    {"make": make_pdf, "verify": verify}[sys.argv[1]](Path(sys.argv[2]))
