"""End-to-end AutoCAD proof for cross-view angle/diameter/detail propagation
and intra-view axial chain push-through + contained feature attachment.
"""
from pathlib import Path
import json
import math
import shutil
import sys
from tempfile import TemporaryDirectory

import ezdxf
from ezdxf.math import Vec2
import pymupdf


MM = 72 / 25.4
W = 210.0
H = 145.0


def pt(x, y):
    return (x * MM, (H - y) * MM)


def draw_line(page, a, b, width=0.14):
    page.draw_line(pt(*a), pt(*b), width=width * MM)


def draw_poly(page, pts, width=0.36, closed=True):
    seq = list(pts) + ([pts[0]] if closed else [])
    page.draw_polyline([pt(*p) for p in seq], width=width * MM, closePath=closed)


def draw_circle(page, cx, cy, r, width=0.36):
    page.draw_circle(pt(cx, cy), r * MM, width=width * MM)


def draw_arrow(page, tip, direction, length=1.5):
    u = Vec2(direction).normalize()
    n = u.orthogonal()
    t = Vec2(tip)
    a = t + (u + n * 0.28) * length
    b = t + (u - n * 0.28) * length
    page.draw_polyline([pt(*p) for p in (t, a, b, t)], color=None, fill=(0, 0, 0), width=0, closePath=True)


def draw_arc(page, center, radius, deg0, deg1, width=0.14):
    # Break arc into <= 45 deg cubic Bezier segments for high accuracy
    span = deg1 - deg0
    steps = max(1, math.ceil(abs(span) / 40.0))
    for k in range(steps):
        a = math.radians(deg0 + span * k / steps)
        b = math.radians(deg0 + span * (k + 1) / steps)
        part = 4.0 / 3.0 * math.tan((b - a) / 4.0)
        u, v = Vec2.from_angle(a), Vec2.from_angle(b)
        p0 = Vec2(center) + u * radius
        p1 = p0 + u.orthogonal() * radius * part
        p3 = Vec2(center) + v * radius
        p2 = p3 - v.orthogonal() * radius * part
        page.draw_bezier(*[pt(*p) for p in (p0, p1, p2, p3)], width=width * MM)


def dim_h(page, x0, x1, y_dim, y_foot0, y_foot1, label):
    sign0 = 1.0 if y_dim >= y_foot0 else -1.0
    sign1 = 1.0 if y_dim >= y_foot1 else -1.0
    draw_line(page, (x0, y_foot0 + 0.8 * sign0), (x0, y_dim + 1.4 * sign0))
    draw_line(page, (x1, y_foot1 + 0.8 * sign1), (x1, y_dim + 1.4 * sign1))
    mid = (x0 + x1) / 2.0
    tw = pymupdf.get_text_length(label, fontname="helv", fontsize=2.1 * MM) / MM
    gap = tw / 2.0 + 1.1
    if x1 - x0 > 2 * gap + 4.0:
        draw_line(page, (x0, y_dim), (mid - gap, y_dim))
        draw_line(page, (mid + gap, y_dim), (x1, y_dim))
        page.insert_text(pt(mid - tw / 2.0, y_dim - 0.72), label, fontsize=2.1 * MM)
    else:
        draw_line(page, (x0, y_dim), (x1, y_dim))
        page.insert_text(pt(mid - tw / 2.0, y_dim + 1.1), label, fontsize=2.1 * MM)
    draw_arrow(page, (x0, y_dim), (1, 0))
    draw_arrow(page, (x1, y_dim), (-1, 0))


def dim_v(page, y0, y1, x_dim, x_foot0, x_foot1, label):
    sign0 = 1.0 if x_dim >= x_foot0 else -1.0
    sign1 = 1.0 if x_dim >= x_foot1 else -1.0
    draw_line(page, (x_foot0 + 0.8 * sign0, y0), (x_dim + 1.4 * sign0, y0))
    draw_line(page, (x_foot1 + 0.8 * sign1, y1), (x_dim + 1.4 * sign1, y1))
    mid = (y0 + y1) / 2.0
    tw = pymupdf.get_text_length(label, fontname="helv", fontsize=2.1 * MM) / MM
    gap = tw / 2.0 + 1.1
    if y1 - y0 > 2 * gap + 4.0:
        draw_line(page, (x_dim, y0), (x_dim, mid - gap))
        draw_line(page, (x_dim, mid + gap), (x_dim, y1))
        page.insert_text(pt(x_dim + 0.72, mid - tw / 2.0), label, fontsize=2.1 * MM, rotate=90)
    else:
        draw_line(page, (x_dim, y0), (x_dim, y1))
        page.insert_text(pt(x_dim + 2.2, mid - tw / 2.0), label, fontsize=2.1 * MM, rotate=90)
    draw_arrow(page, (x_dim, y0), (0, 1))
    draw_arrow(page, (x_dim, y1), (0, -1))


def dim_angle(page, center, radius, deg0, deg1, label, ray0_start=None, ray1_start=None):
    c = Vec2(center)
    u0, u1 = Vec2.from_deg_angle(deg0), Vec2.from_deg_angle(deg1)
    tip0 = c + u0 * radius
    tip1 = c + u1 * radius
    s0 = Vec2(ray0_start) if ray0_start is not None else c
    s1 = Vec2(ray1_start) if ray1_start is not None else c
    draw_line(page, s0, tip0 + u0 * 1.4)
    draw_line(page, s1, tip1 + u1 * 1.4)
    mid_deg = (deg0 + deg1) / 2.0
    tw = pymupdf.get_text_length(label, fontname="helv", fontsize=2.1 * MM) / MM
    half_gap = math.degrees((tw * 0.55 + 1.2) / radius)
    if abs(deg1 - deg0) > 2 * half_gap + 6.0:
        draw_arc(page, c, radius, deg0, mid_deg - half_gap)
        draw_arc(page, c, radius, mid_deg + half_gap, deg1)
        bm = c + Vec2.from_deg_angle(mid_deg) * radius
        page.insert_text(pt(bm.x - tw / 2.0, bm.y - 0.7), label, fontsize=2.1 * MM)
    else:
        draw_arc(page, c, radius, deg0, deg1)
        bm = c + Vec2.from_deg_angle(mid_deg) * (radius + 3.2)
        page.insert_text(pt(bm.x - tw / 2.0, bm.y - 0.7), label, fontsize=2.1 * MM)
    sign = 1.0 if deg1 > deg0 else -1.0
    draw_arrow(page, tip0, u0.orthogonal() * sign)
    draw_arrow(page, tip1, -u1.orthogonal() * sign)


def build_page1_polar_and_diameters(doc):
    """Page 1: Side-View polar bolt-circle angle 30 deg -> Main-View projected bolt hole."""
    page = doc.new_page(width=W * MM, height=H * MM)
    cy = 72.0
    outer_r = 38.0   # Ø76
    bore_r = 8.0     # Ø16
    pcd_r = 26.0     # PCD Ø52
    hole_r = 3.0     # Ø6
    theta0 = 30.0

    # --- Main View (Left): flanged shaft section (with chamfer so section_axes accepts it) ---
    # x in [22, 76]: flange [22, 42] Ø76, shaft [42, 76] Ø42 with 2x45 chamfer at right end
    main_poly = [
        (22, cy - outer_r), (42, cy - outer_r), (42, cy - 21), (74, cy - 21),
        (76, cy - 19), (76, cy + 19), (74, cy + 21), (42, cy + 21),
        (42, cy + outer_r), (22, cy + outer_r),
    ]
    draw_poly(page, main_poly, width=0.36, closed=True)
    # Unlabeled inner through-bore walls inside Main View (driven by Side View Ø16!)
    draw_line(page, (22, cy - bore_r), (76, cy - bore_r), width=0.36)
    draw_line(page, (22, cy + bore_r), (76, cy + bore_r), width=0.36)
    # Projected bolt hole rectangle inside flange at 30 deg: y = 72 + 26*sin(30) +- 3 = [82, 88]
    proj_y = cy + pcd_r * math.sin(math.radians(theta0))
    draw_poly(page, [
        (22, proj_y - hole_r), (42, proj_y - hole_r),
        (42, proj_y + hole_r), (22, proj_y + hole_r),
    ], width=0.30, closed=True)

    # Main View dimensions: Ø76 (outer), length 20 (flange), length 54 (overall)
    dim_v(page, cy - outer_r, cy + outer_r, 12.0, 22.0, 22.0, "Ø76")
    dim_h(page, 22.0, 42.0, cy + outer_r + 10.0, cy + outer_r, cy + outer_r, "20")
    dim_h(page, 22.0, 76.0, cy + outer_r + 18.0, cy + outer_r, cy + 19.0, "54")

    # --- Side View (Right, centered at (142, 72)) ---
    cx = 142.0
    draw_circle(page, cx, cy, outer_r, width=0.36)  # driven by Main View Ø76
    draw_circle(page, cx, cy, 21.0, width=0.36)     # Ø42 hub
    draw_circle(page, cx, cy, bore_r, width=0.36)   # Ø16 bore (labeled HERE -> drives Main View!)
    for k in range(4):
        ang = math.radians(theta0 + 90.0 * k)
        draw_circle(page, cx + pcd_r * math.cos(ang), cy + pcd_r * math.sin(ang), hole_r, width=0.36)
    # Side View diameter callout on Ø16 bore (so Side -> Main diameter coupling is tested!)
    dim_v(page, cy - bore_r, cy + bore_r, cx - outer_r - 10.0, cx, cx, "Ø16")
    # Side View polar angle 30 deg from horizontal datum to 30 deg bolt hole
    dim_angle(page, (cx, cy), 45.0, 0.0, theta0, "30°", ray0_start=(cx, cy), ray1_start=(cx, cy))


def build_page2_sloped_angle_and_axial_chain(doc):
    """Page 2:
    1) Side-View sloped bevel 35 deg -> Main-View projected horizontal step ("高平齐")
    2) Axial chain push-through: L1=25, unlabeled chamfer at +3, contained oil hole, disjoint L2=30, tail +5.
    """
    page = doc.new_page(width=W * MM, height=H * MM)
    y_bot = 42.0
    y_top = 92.0
    bevel_deg = 35.0
    bevel_dx = 20.0
    y_bevel = y_top - bevel_dx * math.tan(math.radians(bevel_deg))  # ~77.99585

    # --- Main View (Left, x in [18, 93]) ---
    # L1: [18, 43] (=25), chamfer [43, 46] (dx=3, unlabeled), mid [46, 58] (oil hole at x=52),
    # L2: [58, 88] (=30, disjoint chain!), tail [88, 93] (dx=5, unlabeled!)
    main_pts = [
        (18, y_bot), (93, y_bot), (93, y_top - 8), (88, y_top - 8),
        (88, y_top - 4), (58, y_top - 4), (58, y_top), (46, y_top),
        (43, y_top - 3), (43, y_top), (18, y_top),
    ]
    draw_poly(page, main_pts, width=0.36, closed=True)
    # Projected horizontal feature line across Main View at exact bevel corner height y_bevel!
    draw_line(page, (18, y_bevel), (93, y_bevel), width=0.36)
    # Contained oil hole circle inside middle band [46, 58]
    draw_circle(page, 52.0, 62.0, 3.0, width=0.36)

    # Dimensions on Main View: L1=25 ([18, 43]), L2=30 ([58, 88]), total height 50 ([42, 92])
    dim_h(page, 18.0, 43.0, y_top + 10.0, y_top, y_top, "25")
    dim_h(page, 58.0, 88.0, y_top + 10.0, y_top, y_top - 4, "30")
    dim_v(page, y_bot, y_top, 10.0, 18.0, 18.0, "50")

    # --- Side View (Right, x in [125, 165], y in [42, 92]) with 35 deg top-right bevel ---
    side_pts = [
        (125, y_bot), (165, y_bot), (165, y_bevel), (145, y_top), (125, y_top),
    ]
    draw_poly(page, side_pts, width=0.36, closed=True)
    # Horizontal top width 40 and bevel angle 35 deg measured from horizontal top edge
    dim_h(page, 125.0, 165.0, y_bot - 10.0, y_bot, y_bot, "40")
    dim_angle(
        page,
        (145.0, y_top),
        34.0,
        -bevel_deg,
        0.0,
        "35°",
        ray0_start=(165.0, y_bevel),
        ray1_start=(145.0, y_top),
    )


def build_page3_detail_to_main(doc):
    """Page 3: Detail View (SCALE 4:1) groove width 3.0 -> Main View (1:1) unlabeled groove."""
    page = doc.new_page(width=W * MM, height=H * MM)
    cy = 72.0

    # --- Main View (Left, 1:1): shaft x in [20, 88], groove [50, 53] (width 3.0, depth 4.0) ---
    main_pts = [
        (20, cy - 18), (88, cy - 18), (88, cy + 18), (53, cy + 18),
        (53, cy + 14), (50, cy + 14), (50, cy + 18), (22, cy + 18),
        (20, cy + 16),
    ]
    draw_poly(page, main_pts, width=0.36, closed=True)
    dim_h(page, 20.0, 88.0, cy - 28.0, cy - 18, cy - 18, "68")
    dim_v(page, cy - 18, cy + 18, 10.0, 20.0, 20.0, "36")
    # Detail callout letter A on Main View right next to groove [50, 53]
    page.insert_text(pt(50.5, cy + 23.0), "A", fontsize=2.8 * MM)

    # --- Detail View A (Right, SCALE 4:1): groove width 3.0*4 = 12.0, depth 4.0*4 = 16.0 ---
    dx0 = 135.0
    dy_top = 88.0
    det_pts = [
        (dx0 - 16, dy_top - 26), (dx0 + 28, dy_top - 26),
        (dx0 + 28, dy_top), (dx0 + 12, dy_top),
        (dx0 + 12, dy_top - 16), (dx0, dy_top - 16),
        (dx0, dy_top), (dx0 - 14, dy_top), (dx0 - 16, dy_top - 2),
    ]
    draw_poly(page, det_pts, width=0.36, closed=True)
    dim_h(page, dx0, dx0 + 12.0, dy_top + 10.0, dy_top, dy_top, "3.0")
    dim_v(page, dy_top - 16.0, dy_top, dx0 + 36.0, dx0 + 12.0, dx0 + 28.0, "4.0")
    page.insert_text(pt(dx0 - 4.0, dy_top - 36.0), "DETAIL A  SCALE 4:1", fontsize=2.4 * MM)


def make_pdf(target):
    doc = pymupdf.open()
    build_page1_polar_and_diameters(doc)
    build_page2_sloped_angle_and_axial_chain(doc)
    build_page3_detail_to_main(doc)
    doc.save(target)


def verify(report_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/pdf_dwg"))
    from engine.param_builder import cold_reload_mutate

    report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    product = report["parametric"]
    cov = product["coverage"]
    linkage = cov.get("linkageGraph", {})
    summary = linkage.get("summary", {})
    print("LINKAGE SUMMARY:", json.dumps(summary, ensure_ascii=False))
    for lk in linkage.get("links", []):
        print("  LINK:", lk.get("kind"), f"p{lk.get('page')}", lk.get("sourceView"), "->", lk.get("targetView"),
              lk.get("sourceParam") or lk.get("sourceVar"), "=>", lk.get("targetVar") or lk.get("targetHandle"),
              lk.get("reason"))

    assert not product.get("coverageStats", {}).get("fallbackReason"), product["coverageStats"]
    assert summary.get("polarAngles", 0) >= 1, f"Expected >=1 polar angle: {summary}"
    assert summary.get("sideAngleToMain", 0) >= 2, f"Expected >=2 side-angle->main links: {summary}"
    assert summary.get("crossViewDiameters", 0) >= 2, f"Expected >=2 cross-view diameter links: {summary}"
    assert summary.get("axialChain", 0) >= 1, f"Expected >=1 axial chain links: {summary}"
    assert summary.get("containedFeatures", 0) >= 1, f"Expected >=1 contained feature attachment: {summary}"
    assert summary.get("detailToMain", 0) >= 1, f"Expected >=1 detail->main link: {summary}"

    # Verify real AutoCAD cold-reload propagation!
    dwg = next(report_path.parent.glob("*-参数化.dwg"))
    callouts = cov["sourceCallouts"]
    values = {r["name"]: r["value"] for r in product["parameterTable"]}
    pages = report["pages"]

    def find_control(page_no, text):
        norm = text.replace(" ", "")
        for c in callouts:
            if c["page"] == page_no and c["sourceText"].replace(" ", "") == norm:
                return c["directControl"]
        raise AssertionError(f"Callout p{page_no} {text!r} not found in {[ (c['page'], c['sourceText']) for c in callouts ]}")

    with TemporaryDirectory(prefix="gb-prop-proof-") as tmp:
        job = Path(tmp)
        work_dwg = job / "param.dwg"
        shutil.copy2(dwg, work_dwg)

        # ---- Proof 1: Change Side-View Polar Angle 30° -> 45° on Page 1 ----
        p1_ang = find_control(1, "30°")
        dxf1 = job / "edit_polar.dxf"
        cold_reload_mutate(work_dwg, {p1_ang: 45.0}, job / "edit_polar.dwg", dxf1, run_paramsync=False, load_live_sync=True)
        doc1 = ezdxf.readfile(dxf1)
        # Find the projected bolt-hole rectangle on Page 1 Main View (x in [22, 42])
        exp_y = 72.0 + 26.0 * math.sin(math.radians(45.0))
        rect_hits = []
        for e in doc1.modelspace().query("LWPOLYLINE"):
            if not e.dxf.layer.startswith("PARAM_"):
                continue
            pts = list(e.get_points("xy"))
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            if 21.5 <= min(xs) <= 22.5 and 41.5 <= max(xs) <= 42.5 and 5.5 <= max(ys) - min(ys) <= 6.5:
                rect_hits.append((min(ys), max(ys)))
        assert len(rect_hits) == 1, f"Projected hole rect not found: {rect_hits}"
        lo, hi = rect_hits[0]
        assert abs(lo - (exp_y - 3.0)) < 0.01 and abs(hi - (exp_y + 3.0)) < 0.01, (
            f"Polar angle 45 deg Main View projection mismatch: got ({lo:.4f}, {hi:.4f}), expected ({exp_y-3:.4f}, {exp_y+3:.4f})"
        )
        print(f"PROOF 1 PASS: Side 30°->45° drove Main View projected hole to y=[{lo:.4f}, {hi:.4f}] (expected [{exp_y-3:.4f}, {exp_y+3:.4f}])")

        # ---- Proof 2: Change Side-View Bevel Angle 35° -> 45° on Page 2 ----
        p2_ang = find_control(2, "35°")
        p2_x = pages[1]["x"]
        dxf2 = job / "edit_bevel.dxf"
        cold_reload_mutate(work_dwg, {p2_ang: 45.0}, job / "edit_bevel.dwg", dxf2, run_paramsync=False, load_live_sync=True)
        doc2 = ezdxf.readfile(dxf2)
        exp_bevel_y = 92.0 - 20.0 * math.tan(math.radians(45.0))  # 72.0
        horiz_hits = []
        for e in doc2.modelspace().query("LWPOLYLINE LINE"):
            if not e.dxf.layer.startswith("PARAM_"):
                continue
            pts = list(e.get_points("xy")) if e.dxftype() == "LWPOLYLINE" else [tuple(e.dxf.start)[:2], tuple(e.dxf.end)[:2]]
            for a, b in zip(pts, pts[1:]):
                if abs(a[1] - b[1]) < 0.02 and abs(b[0] - a[0]) > 50.0 and p2_x + 15 <= min(a[0], b[0]) <= p2_x + 25:
                    if 60.0 <= a[1] <= 86.0:
                        horiz_hits.append(a[1])
        assert horiz_hits and any(abs(y - exp_bevel_y) < 0.02 for y in horiz_hits), (
            f"Bevel 45 deg Main View horizontal projection mismatch: got {horiz_hits}, expected {exp_bevel_y}"
        )
        print(f"PROOF 2 PASS: Side bevel 35°->45° drove Main View horizontal step to y={min(horiz_hits, key=lambda y: abs(y - exp_bevel_y)):.4f} (expected {exp_bevel_y:.4f})")

        # ---- Proof 3: Lengthen L1 (25 -> 31, +6mm) on Page 2 -> pushes chamfer, oil hole, L2, and tail! ----
        p2_l1 = find_control(2, "25")
        dxf3 = job / "edit_chain.dxf"
        cold_reload_mutate(work_dwg, {p2_l1: 31.0}, job / "edit_chain.dwg", dxf3, run_paramsync=False, load_live_sync=True)
        doc3 = ezdxf.readfile(dxf3)
        # Oil hole on Page 2 should have shifted from x=52 to x=58!
        hole_xs = [
            e.dxf.center.x - p2_x
            for e in doc3.modelspace().query("CIRCLE")
            if e.dxf.layer.startswith("PARAM_") and p2_x <= e.dxf.center.x <= p2_x + 110 and abs(e.dxf.radius - 3.0) < 0.1
        ]
        assert len(hole_xs) == 1 and abs(hole_xs[0] - 58.0) < 0.02, f"Contained oil hole did not shift +6mm: {hole_xs}"
        # Main View rightmost tail should have shifted from 93 to 99!
        main_xs = []
        for e in doc3.modelspace().query("LWPOLYLINE"):
            if not e.dxf.layer.startswith("PARAM_"):
                continue
            pts = list(e.get_points("xy"))
            xs = [p[0] - p2_x for p in pts]
            if xs and min(xs) >= 15.0 and max(xs) <= 115.0 and max(xs) - min(xs) > 60.0:
                main_xs.extend(xs)
        assert max(main_xs) >= 98.98 and max(main_xs) <= 99.02, f"Downstream tail did not shift +6mm to 99: max_x={max(main_xs):.4f}"
        print(f"PROOF 3 PASS: L1 25->31 pushed oil hole to x={hole_xs[0]:.4f} (exp 58.0) and tail to x={max(main_xs):.4f} (exp 99.0)")

        # ---- Proof 4: Edit Detail A groove width (3.0 -> 3.8) on Page 3 -> widens Main View groove! ----
        p3_w = find_control(3, "3.0")
        p3_x = pages[2]["x"]
        dxf4 = job / "edit_detail.dxf"
        cold_reload_mutate(work_dwg, {p3_w: 3.8}, job / "edit_detail.dwg", dxf4, run_paramsync=False, load_live_sync=True)
        doc4 = ezdxf.readfile(dxf4)
        # Find groove bottom horizontal segment at y = 72 + 14 = 86 inside Main View (x in [45, 60])
        groove_spans = []
        for e in doc4.modelspace().query("LWPOLYLINE"):
            if not e.dxf.layer.startswith("PARAM_"):
                continue
            pts = list(e.get_points("xy"))
            for a, b in zip(pts, pts[1:] + pts[:1]):
                if abs(a[1] - 86.0) < 0.05 and abs(b[1] - 86.0) < 0.05 and p3_x + 45 <= min(a[0], b[0]) <= p3_x + 55:
                    groove_spans.append(abs(b[0] - a[0]))
        assert groove_spans and abs(groove_spans[0] - 3.8) < 0.02, f"Detail A -> Main View groove did not widen to 3.8: {groove_spans}"
        print(f"PROOF 4 PASS: Detail A 3.0->3.8 widened 1:1 Main View groove to {groove_spans[0]:.4f} mm (exp 3.8)")

        # ---- Proof 5: Bidirectional Diameter Coupling (Main Ø76->80 & Side Ø16->20) ----
        p1_d76 = find_control(1, "Ø76")
        p1_d16 = find_control(1, "Ø16")
        dxf5 = job / "edit_diameters.dxf"
        cold_reload_mutate(work_dwg, {p1_d76: 80.0, p1_d16: 20.0}, job / "edit_diameters.dwg", dxf5, run_paramsync=False, load_live_sync=True)
        doc5 = ezdxf.readfile(dxf5)
        side_outer = [
            2.0 * e.dxf.radius
            for e in doc5.modelspace().query("CIRCLE")
            if e.dxf.layer.startswith("PARAM_") and abs(e.dxf.center.x - 142.0) < 0.2 and abs(e.dxf.center.y - 72.0) < 0.2 and e.dxf.radius > 35.0
        ]
        assert len(side_outer) == 1 and abs(side_outer[0] - 80.0) < 0.02, f"Main Ø76->80 did not drive Side outer circle: {side_outer}"
        bore_ys = sorted(
            e.dxf.start.y
            for e in doc5.modelspace().query("LINE")
            if e.dxf.layer.startswith("PARAM_") and abs(e.dxf.start.y - e.dxf.end.y) < 0.02 and 20.0 <= min(e.dxf.start.x, e.dxf.end.x) <= 24.0 and abs(e.dxf.end.x - e.dxf.start.x) > 45.0
        )
        assert len(bore_ys) >= 2 and abs((bore_ys[-1] - bore_ys[0]) - 20.0) < 0.02, f"Side Ø16->20 did not widen Main bore walls to 20: {bore_ys}"
        print(f"PROOF 5 PASS: Bidirectional Ø76->80 (Side circle={side_outer[0]:.4f}) & Ø16->20 (Main bore={bore_ys[-1]-bore_ys[0]:.4f})")

    linkage_csv = report_path.parent / "联动关系.csv"
    assert linkage_csv.is_file() and len(linkage_csv.read_text(encoding="utf-8-sig").splitlines()) >= 10, "联动关系.csv missing or empty"
    print("ALL 5 CROSS-VIEW & CHAIN PROPAGATION PROOFS PASSED!")


if __name__ == "__main__":
    {"make": make_pdf, "verify": verify}[sys.argv[1]](Path(sys.argv[2]))
