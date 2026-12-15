"""Cross-view orthographic projection and multi-view parameter coupling.

Builds a part-level view topology graph and compiles cross-view geometric
relationships directly into native AutoCAD AssocVariable formulas:
  1. Side-view polar hole / bolt-circle angles (Theta -> rotating holes)
  2. Side-view angle & polar-hole projections onto orthogonally aligned Main Views
  3. Bidirectional diameter coupling (Main <-> Side/Section concentric views)
  4. Detail-view <-> Main-view shared feature & parameter coupling
"""
from collections import defaultdict
import math
import re

from ezdxf.math import Vec2

from angular_dimensions import angle_between
from dimension_controls import (
    IDENTIFIER,
    new_control,
    ordered_variables,
    refresh_variables,
    simplify_expr,
)
from engine.param_builder import eval_expr, fmt_num
from propagation import (
    _active_design_controls,
    _depends_on_any,
    _expr_depends_on_any,
    _verify_view_invariants,
)


DETAIL_LABEL = re.compile(
    r"(?:DETAIL|VIEW|局部视图|局部放大|详图)\s*([A-Z])(?:\b|[^A-Za-z])",
    re.I,
)
SECTION_LABEL = re.compile(
    r"(?:SECTION|剖面|剖视)\s*([A-Z])\s*[-—–]\s*\1\b",
    re.I,
)
SCALE_LABEL = re.compile(
    r"(?:SCALE|比例)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*[:：]\s*(\d+(?:\.\d+)?)",
    re.I,
)


def _view_effective_scale(pv, pages, text_by_page):
    """Infer a view's effective drawing scale from its metadata, page scaleNotes, or nearby text."""
    scale = float(pv.get("scale", 1.0) or 1.0)
    if scale > 1.25 or scale < 0.8:
        return scale
    pno = pv["page"]
    l, b, r, t = pv["boundsMm"]
    page_info = next((p for p in pages if p.get("page") == pno), None)
    xoff = float(page_info.get("x", 0.0) or 0.0) if page_info else 0.0
    best_dist = 1e9
    best_scale = scale
    if page_info:
        for note in page_info.get("scaleNotes", ()):
            if note.get("sheet"):
                continue
            nx = float(note.get("x", 0.0)) + xoff
            ny = float(note.get("y", 0.0))
            ns = float(note.get("scale", 1.0) or 1.0)
            if ns <= 1.05:
                continue
            dx = max(0.0, l - nx, nx - r)
            dy = max(0.0, b - ny, ny - t)
            d = math.hypot(dx, dy)
            if d <= 50.0 and d < best_dist:
                best_dist = d
                best_scale = ns
    for txt, pt, _ in text_by_page.get(pno, ()):
        m = SCALE_LABEL.search(txt)
        if not m:
            continue
        num, den = float(m.group(1)), float(m.group(2))
        if den <= 0:
            continue
        ns = num / den
        if ns <= 1.05:
            continue
        dx = max(0.0, l - pt.x, pt.x - r)
        dy = max(0.0, b - pt.y, pt.y - t)
        d = math.hypot(dx, dy)
        if d <= 45.0 and d < best_dist:
            best_dist = d
            best_scale = ns
    return best_scale


def _has_detail_caption(pv, text_by_page):
    pno = pv["page"]
    l, b, r, t = pv["boundsMm"]
    for txt, pt, _ in text_by_page.get(pno, ()):
        if DETAIL_LABEL.search(txt) and l - 30.0 <= pt.x <= r + 30.0 and b - 35.0 <= pt.y <= t + 25.0:
            return True
    return False


def _detail_callout_circle(builder, main_box, letter_pt):
    """Locate the drawn detail callout circle near `letter_pt` on `main_box`, if any."""
    ml, mb, mr, mt = main_box
    best = None
    for ent in builder.doc.modelspace().query("CIRCLE"):
        r = float(ent.dxf.radius)
        if not (2.0 <= r <= 28.0):
            continue
        cx, cy = float(ent.dxf.center.x), float(ent.dxf.center.y)
        # Circle must overlap the main view bounding box
        if cx + r < ml - 2.0 or cx - r > mr + 2.0 or cy + r < mb - 2.0 or cy - r > mt + 2.0:
            continue
        dist_center = math.hypot(cx - letter_pt.x, cy - letter_pt.y)
        dist_rim = abs(dist_center - r)
        if dist_center <= r + 14.0 and dist_rim <= 12.0:
            cand = (dist_rim, dist_center, cx, cy, r)
            if best is None or cand < best:
                best = cand
    if best is None:
        return None
    _, _, cx, cy, r = best
    pad = 1.5
    return (cx - r - pad, cy - r - pad, cx + r + pad, cy + r + pad)


def _concentric_clusters(coverage):
    """Group bound circles into concentric circular side/end views per page."""
    circles = [
        item for item in coverage.get("bound", ())
        if item.get("kind") == "circle" and item.get("parameters")
    ]
    clusters = []
    for item in circles:
        x, y, w, h = item["boundsMm"]
        if w < 3.0 or abs(w - h) > 0.06:
            continue
        cx, cy = x + w / 2.0, y + h / 2.0
        placed = False
        for cl in clusters:
            if cl["page"] == item["page"] and math.hypot(cx - cl["cx"], cy - cl["cy"]) <= 0.30:
                cl["items"].append((item, w))
                placed = True
                break
        if not placed:
            clusters.append(dict(page=item["page"], cx=cx, cy=cy, items=[(item, w)]))
    out = []
    for cl in clusters:
        max_d = max(d for _, d in cl["items"])
        r = max_d / 2.0
        cl["radius"] = r
        cl["boundsMm"] = [cl["cx"] - r, cl["cy"] - r, cl["cx"] + r, cl["cy"] + r]
        out.append(cl)
    return out


def _side_view_clusters(coverage):
    """Return multi-ring circular views OR single outer ring hosting a bolt pattern / internal holes."""
    clusters = _concentric_clusters(coverage)
    patterns = [r for r in coverage.get("discovered", ()) if r.get("kind") == "bolt_pattern"]
    circles = [
        item for item in coverage.get("bound", ())
        if item.get("kind") == "circle" and item.get("parameters")
    ]
    selected = []
    for cl in clusters:
        has_pattern = any(
            p["page"] == cl["page"]
            and math.hypot(p["centerMm"][0] - cl["cx"], p["centerMm"][1] - cl["cy"]) <= 0.35
            for p in patterns
        )
        inner_holes = [
            item for item in circles
            if item["page"] == cl["page"]
            and item["handle"] not in {it["handle"] for it, _ in cl["items"]}
            and math.hypot(
                item["boundsMm"][0] + item["boundsMm"][2] / 2.0 - cl["cx"],
                item["boundsMm"][1] + item["boundsMm"][3] / 2.0 - cl["cy"],
            ) + item["boundsMm"][2] / 2.0 <= cl["radius"] + 0.15
        ]
        if len(cl["items"]) >= 2 or has_pattern or inner_holes:
            cl["patterns"] = [
                p for p in patterns
                if p["page"] == cl["page"]
                and math.hypot(p["centerMm"][0] - cl["cx"], p["centerMm"][1] - cl["cy"]) <= 0.35
            ]
            cl["innerHoles"] = inner_holes
            selected.append(cl)
    # Also include standalone bolt patterns whose outer boundary was a section/contour rather than a bound circle
    for p in patterns:
        if any(
            cl["page"] == p["page"]
            and math.hypot(cl["cx"] - p["centerMm"][0], cl["cy"] - p["centerMm"][1]) <= 0.35
            for cl in selected
        ):
            continue
        l, b, r, t = p["boundsMm"]
        selected.append(dict(
            page=p["page"],
            cx=p["centerMm"][0],
            cy=p["centerMm"][1],
            radius=max(r - l, t - b) / 2.0,
            boundsMm=[l, b, r, t],
            items=[],
            patterns=[p],
            innerHoles=[],
        ))
    return selected


def bind_polar_angles(builder, pages, polar_marks, coverage, mutations, witnessed_fills=None):
    """Bind angular dimensions on circular side views (bolt patterns & radial holes)."""
    if not polar_marks:
        return [], [], []
    from angular_profiles import render_angle

    side_views = _side_view_clusters(coverage)
    if not side_views:
        return [], [], []

    bind_circles_by_handle = {r["handle"]: r for r in builder.bind_circles}
    design_names = set(coverage.get("sourceDesignNames", ()))
    used_counter = len(design_names)
    callouts = []
    angle_models = []
    polar_models = []
    claimed_patterns = set()
    claimed_holes = set()
    view_counter = defaultdict(int)

    for mark in polar_marks:
        if mark.label.reference or mark.center is None:
            continue
        pno = mark.page
        O_mark = mark.center
        # Match concentric side view center
        matched_sv = None
        for sv in side_views:
            if sv["page"] == pno and math.hypot(sv["cx"] - O_mark.x, sv["cy"] - O_mark.y) <= 0.45:
                matched_sv = sv
                break
        if matched_sv is None:
            continue
        O = Vec2(matched_sv["cx"], matched_sv["cy"])
        tip0, tip1 = mark.source_arrows[0][0], mark.source_arrows[1][0]
        d0, d1 = (tip0 - O).normalize(), (tip1 - O).normalize()
        orth0 = min(abs(d0.x), abs(d0.y)) <= 0.035
        orth1 = min(abs(d1.x), abs(d1.y)) <= 0.035
        if orth0 == orth1:
            continue
        u_ref, u_rad = (d0, d1) if orth0 else (d1, d0)
        # Snap u_ref to exact cardinal unit vector
        if abs(u_ref.x) >= abs(u_ref.y):
            u_ref = Vec2(1.0 if u_ref.x >= 0 else -1.0, 0.0)
        else:
            u_ref = Vec2(0.0, 1.0 if u_ref.y >= 0 else -1.0)
        sign = 1.0 if u_ref.det(u_rad) >= 0 else -1.0

        # 1. Try matching a bolt_pattern hole along u_rad
        hit_pattern = None
        witness_handle = None
        for pat in matched_sv["patterns"]:
            if pat["view"] in claimed_patterns:
                continue
            for h in pat["handles"]:
                crow = bind_circles_by_handle.get(h)
                if not crow:
                    continue
                c_pt = Vec2(crow["ax"] + crow["cx_val"], crow["ay"] + crow["cy_val"])
                vec = c_pt - O
                if vec.magnitude < 1.0:
                    continue
                if vec.normalize().dot(u_rad) >= 0.9980:
                    ang = angle_between(vec, u_ref)
                    if abs(ang - mark.label.value) <= 0.85:
                        hit_pattern = pat
                        witness_handle = h
                        break
            if hit_pattern:
                break

        # 2. Otherwise try matching an individual inner hole circle along u_rad
        hit_hole = None
        if hit_pattern is None:
            for item in matched_sv["innerHoles"]:
                h = item["handle"]
                if h in claimed_holes or h not in bind_circles_by_handle:
                    continue
                crow = bind_circles_by_handle[h]
                c_pt = Vec2(crow["ax"] + crow["cx_val"], crow["ay"] + crow["cy_val"])
                vec = c_pt - O
                if vec.magnitude < 1.0:
                    continue
                if vec.normalize().dot(u_rad) >= 0.9980:
                    ang = angle_between(vec, u_ref)
                    if abs(ang - mark.label.value) <= 0.85:
                        hit_hole = item
                        witness_handle = h
                        break

        if hit_pattern is None and hit_hole is None:
            continue

        used_counter += 1
        name = f"P{pno}_Angle{used_counter}"
        step = min(1.5, max(0.35, 0.04 * mark.label.value))
        tolerance = new_control(builder, name, mark.label, mutations, step=step)
        nom_angle = builder.env[name]
        view_counter[pno] += 1
        side_view_name = hit_pattern["view"] if hit_pattern else f"P{pno}_SideView{view_counter[pno]}"

        driven_holes = []
        witness_ang_expr = None
        ref_deg = math.degrees(math.atan2(u_ref.y, u_ref.x))
        witness_nominal_deg = ref_deg + sign * nom_angle
        if hit_pattern is not None:
            claimed_patterns.add(hit_pattern["view"])
            scale = hit_pattern.get("scale", 1.0) or 1.0
            pcd_var = next(k for k, v in hit_pattern["parameters"].items() if v == "孔阵列节圆直径")
            hole_var = next(k for k, v in hit_pattern["parameters"].items() if v == "孔阵列孔径")
            r_expr = f"({0.5 * scale:.12g})*{pcd_var}"
            dia_expr = f"({scale:.12g})*{hole_var}" if abs(scale - 1.0) > 1e-9 else hole_var
            pitch_deg = 360.0 / len(hit_pattern["handles"])
            for h in hit_pattern["handles"]:
                crow = bind_circles_by_handle[h]
                c_pt = Vec2(crow["ax"] + crow["cx_val"], crow["ay"] + crow["cy_val"])
                base_deg = math.degrees(math.atan2(c_pt.y - O.y, c_pt.x - O.x))
                rel = math.remainder(base_deg - witness_nominal_deg, 360.0)
                k_step = round(rel / pitch_deg)
                if abs(rel - k_step * pitch_deg) <= 0.15:
                    rel = k_step * pitch_deg
                ang_expr = simplify_expr(f"({ref_deg + rel:.10g})+({sign:g})*{name}")
                crow["cx_expr"] = f"({O.x - crow['ax']:.10g})+({r_expr})*cos({ang_expr})"
                crow["cy_expr"] = f"({O.y - crow['ay']:.10g})+({r_expr})*sin({ang_expr})"
                sheet_cx = f"({O.x:.10g})+({r_expr})*cos({ang_expr})"
                sheet_cy = f"({O.y:.10g})+({r_expr})*sin({ang_expr})"
                if h == witness_handle:
                    witness_ang_expr = ang_expr
                driven_holes.append(dict(
                    handle=h,
                    witnessed=(h == witness_handle),
                    nominalCenter=[c_pt.x, c_pt.y],
                    nominalDia=2.0 * builder.doc.entitydb[h].dxf.radius,
                    sheetCxExpr=sheet_cx,
                    sheetCyExpr=sheet_cy,
                    diaExpr=dia_expr,
                    angleExpr=ang_expr,
                    baseDeg=ref_deg + rel + sign * nom_angle,
                ))
        else:
            h = hit_hole["handle"]
            claimed_holes.add(h)
            crow = bind_circles_by_handle[h]
            c_pt = Vec2(crow["ax"] + crow["cx_val"], crow["ay"] + crow["cy_val"])
            rad = c_pt.distance(O)
            ang_expr = simplify_expr(f"({ref_deg:.10g})+({sign:g})*{name}")
            crow["cx_expr"] = f"({O.x - crow['ax']:.10g})+({rad:.10g})*cos({ang_expr})"
            crow["cy_expr"] = f"({O.y - crow['ay']:.10g})+({rad:.10g})*sin({ang_expr})"
            sheet_cx = f"({O.x:.10g})+({rad:.10g})*cos({ang_expr})"
            sheet_cy = f"({O.y:.10g})+({rad:.10g})*sin({ang_expr})"
            witness_ang_expr = ang_expr
            driven_holes.append(dict(
                handle=h,
                witnessed=True,
                nominalCenter=[c_pt.x, c_pt.y],
                nominalDia=2.0 * builder.doc.entitydb[h].dxf.radius,
                sheetCxExpr=sheet_cx,
                sheetCyExpr=sheet_cy,
                diaExpr=crow["dia_expr"],
                angleExpr=ang_expr,
                baseDeg=witness_nominal_deg,
            ))

        # Render live native AutoCAD AngularDimension anchored at O
        r_dim = max(mark.radius, 3.0)
        ref_inner = (f"{O.x:.10g}", f"{O.y:.10g}")
        ref_outer = (f"{O.x + r_dim * u_ref.x:.10g}", f"{O.y + r_dim * u_ref.y:.10g}")
        rad_inner = (f"{O.x:.10g}", f"{O.y:.10g}")
        rad_outer = (
            f"({O.x:.10g})+({r_dim:.10g})*cos({witness_ang_expr})",
            f"({O.y:.10g})+({r_dim:.10g})*sin({witness_ang_expr})",
        )
        anchor = (
            min(O.x, mark.base.x, mark.label.box[0]) - 25.0,
            min(O.y, mark.base.y, mark.label.box[1]) - 25.0,
        )
        callout = render_angle(
            builder, mark, name, tolerance,
            [(ref_outer, ref_inner), (rad_outer, rad_inner)],
            anchor, view=side_view_name,
        )
        if witnessed_fills is not None:
            witnessed_fills.append((callout, mark.source_arrows))
        mark.review["status"] = "linked"
        mark.review["parameter"] = name
        mark.review["reason"] = ""
        callouts.append(callout)
        angle_models.append(dict(
            parameter=name,
            view=side_view_name,
            polarCircleHandle=witness_handle,
            polarCenterMm=[O.x, O.y],
            fixedRefDir=[u_ref.x, u_ref.y],
            handles=[witness_handle],
        ))
        polar_models.append(dict(
            page=pno,
            view=side_view_name,
            parameter=name,
            sourceText=mark.label.text,
            centerMm=[O.x, O.y],
            boundsMm=matched_sv["boundsMm"],
            holes=driven_holes,
        ))

    if callouts:
        refresh_variables(builder)
    return callouts, angle_models, polar_models


def _views_orthogonally_aligned(box_a, box_b, center_a=None, center_b=None):
    """Determine if two disjoint view boxes form a horizontal or vertical projection pair.

    Returns shared projection axis (1 for Y-aligned horizontal projection,
    0 for X-aligned vertical projection), or None.
    """
    ax0, ay0, ax1, ay1 = box_a
    bx0, by0, bx1, by1 = box_b
    aw, ah = max(ax1 - ax0, 1e-6), max(ay1 - ay0, 1e-6)
    bw, bh = max(bx1 - bx0, 1e-6), max(by1 - by0, 1e-6)

    # Disjoint along X, overlapping along Y -> horizontal projection (shared Y, axis=1)
    if ax1 <= bx0 + 2.5 or bx1 <= ax0 + 2.5:
        ov_y = min(ay1, by1) - max(ay0, by0)
        if ov_y >= 0.40 * min(ah, bh):
            if center_a is not None and center_b is not None:
                if abs(center_a[1] - center_b[1]) > max(1.5, 0.08 * max(ah, bh)):
                    return None
            return 1
    # Disjoint along Y, overlapping along X -> vertical projection (shared X, axis=0)
    if ay1 <= by0 + 2.5 or by1 <= ay0 + 2.5:
        ov_x = min(ax1, bx1) - max(ax0, bx0)
        if ov_x >= 0.40 * min(aw, bw):
            if center_a is not None and center_b is not None:
                if abs(center_a[0] - center_b[0]) > max(1.5, 0.08 * max(aw, bw)):
                    return None
            return 0
    return None


def _section_axis_stations(builder, row, sheet_axis):
    """Return (station_vars, base_sheet_coord, scale, sign) along sheet X (0) or Y (1)."""
    u = Vec2(row["axis"])
    n = u.orthogonal()
    scale = row.get("scale", 1.0) or 1.0
    rows_by_name = {v["name"]: v for v in builder.vars_list}
    pts = []
    for h in row.get("handles", ()):
        ent = builder.doc.entitydb.get(h)
        if ent and ent.dxftype() == "LWPOLYLINE":
            pts.extend(Vec2(p) for p in ent.get_points("xy"))
        elif ent and ent.dxftype() == "LINE":
            pts.extend((Vec2(ent.dxf.start), Vec2(ent.dxf.end)))
    if not pts:
        return [], 0.0, scale, 1.0

    # Check which local basis vector aligns with sheet_axis
    if abs(u[sheet_axis]) >= 0.99:
        vec = u
        role_set = {"剖面纵向站位"}
    elif abs(n[sheet_axis]) >= 0.99:
        vec = n
        role_set = {"剖面横向站位", "剖面推导站位"}
    else:
        return [], 0.0, scale, 1.0

    sign = 1.0 if vec[sheet_axis] > 0 else -1.0
    base_coord = min(p.dot(vec) for p in pts)
    st_list = []
    for nm, role in row.get("parameters", {}).items():
        if role in role_set and nm in rows_by_name:
            sheet_val = sign * (base_coord + builder.env[nm] * scale)
            st_list.append((sheet_val, nm, builder.env[nm]))
    st_list.sort()
    return st_list, base_coord, scale, sign


def _planar_views(builder, coverage):
    """Unified view adapter covering discovered sections AND bound stepped outlines."""
    views = []
    for sec in coverage.get("discovered", ()):
        if sec.get("kind") != "section":
            continue
        views.append(dict(
            kind="section",
            view=sec["view"],
            page=sec["page"],
            scale=sec.get("scale", 1.0) or 1.0,
            boundsMm=list(sec["boundsMm"]),
            handles=list(sec.get("handles", ())),
            row=sec,
        ))
    for item in coverage.get("bound", ()):
        if item.get("kind") not in ("outline", "open_outline"):
            continue
        x, y, w, h = item["boundsMm"]
        if max(w, h) < 4.0:
            continue
        params = item.get("parameters", {})
        stem = next(iter(params)).rsplit("_", 1)[0] if params else f"P{item['page']}_{item['handle']}"
        views.append(dict(
            kind="outline",
            view=item.get("view") or stem,
            page=item["page"],
            scale=item.get("scale", 1.0) or 1.0,
            boundsMm=[x, y, x + w, y + h],
            handles=[item["handle"]],
            row=item,
        ))
    return views


def _view_axis_stations(builder, pv, sheet_axis):
    """Return (station_list, base_sheet_coord, scale, sign) along sheet X (0) or Y (1)."""
    if pv["kind"] == "section":
        return _section_axis_stations(builder, pv["row"], sheet_axis)
    row = pv["row"]
    scale = pv["scale"]
    rows_by_name = {v["name"]: v for v in builder.vars_list}
    base = pv["boundsMm"][0] if sheet_axis == 0 else pv["boundsMm"][1]
    prefix = "_X" if sheet_axis == 0 else "_Y"
    outer_suffix = "_W" if sheet_axis == 0 else "_H"
    st_list = []
    for nm in (*row.get("steps", {}), *row.get("parameters", {})):
        if nm not in rows_by_name:
            continue
        if prefix in nm or nm.endswith(outer_suffix):
            st_list.append((base + builder.env[nm] * scale, nm, builder.env[nm]))
    st_list.sort()
    return st_list, base, scale, 1.0


def _view_callouts(pv, callouts):
    """Collect all sourceCallouts belonging to a unified planar view."""
    pno = pv["page"]
    if pv["kind"] == "section":
        return [c for c in callouts if c.get("page") == pno and c.get("view") == pv["view"]]
    row = pv["row"]
    own_params = set(row.get("parameters", ())) | set(row.get("steps", ()))
    l, b, r, t = pv["boundsMm"]
    out = []
    for c in callouts:
        if c.get("page") != pno:
            continue
        vb = c.get("viewBoundsMm")
        if vb is not None and abs(vb[0] - l) <= 0.5 and abs(vb[1] - b) <= 0.5 and abs(vb[2] - r) <= 0.5 and abs(vb[3] - t) <= 0.5:
            out.append(c)
        elif own_params.intersection(c.get("parameters", ())):
            out.append(c)
    return out


def _index_axis_lines(builder, reserved_handles):
    """Single-pass spatial index of raw axis-aligned PDF LINE / 2-pt LWPOLYLINE segments (length >= 4mm)."""
    # Map (p_ax, bucket) -> list of (ent, coord, lo_o, hi_o, pa, pb, layer)
    # where bucket = floor(coord / 0.5) for fast O(1) coordinate-band lookups.
    index = defaultdict(list)
    for ent in builder.msp:
        kind = ent.dxftype()
        if kind not in ("LINE", "LWPOLYLINE"):
            continue
        layer = ent.dxf.layer
        if not layer.startswith("PDF") or layer.startswith(("PARAM_", "Defpoints", "PDF_红色批注")):
            continue
        if ent.dxf.handle in reserved_handles:
            continue
        if kind == "LINE":
            pa, pb = Vec2(ent.dxf.start), Vec2(ent.dxf.end)
        else:
            if ent.closed or ent.has_arc or len(ent) != 2:
                continue
            raw_pts = list(ent.get_points("xy"))
            pa, pb = Vec2(raw_pts[0]), Vec2(raw_pts[1])
        dx = abs(pb.x - pa.x)
        dy = abs(pb.y - pa.y)
        if dy <= 0.03 and dx >= 4.0:
            coord = (pa.y + pb.y) * 0.5
            lo_o, hi_o = (pa.x, pb.x) if pa.x <= pb.x else (pb.x, pa.x)
            index[(1, math.floor(coord * 2.0))].append((ent, coord, lo_o, hi_o, pa, pb, layer))
        elif dx <= 0.03 and dy >= 4.0:
            coord = (pa.x + pb.x) * 0.5
            lo_o, hi_o = (pa.y, pb.y) if pa.y <= pb.y else (pb.y, pa.y)
            index[(0, math.floor(coord * 2.0))].append((ent, coord, lo_o, hi_o, pa, pb, layer))
    return index


def _promote_projected_lines(builder, pv, p_ax, target_coord, expr_sheet, nom_sheet, reserved_handles, line_index=None):
    """Promote unparameterized raw horizontal/vertical projection LINEs inside `pv`
    sitting at `target_coord` along `p_ax`, binding them live to `expr_sheet` and to
    `pv`'s orthogonal stations along `1 - p_ax`.
    """
    from geometry_roles import register_target
    pno = pv["page"]
    l, b, r, t = pv["boundsMm"]
    other_ax = 1 - p_ax
    other_stations, other_base, other_scale, other_sign = _view_axis_stations(builder, pv, other_ax)
    rows_by_name = {v["name"]: v for v in builder.vars_list}
    layers = ("PDF_", f"PDF{pno}_")

    def bind_other(val):
        fixed_end = (l if other_sign > 0 else r) if other_ax == 0 else (b if other_sign > 0 else t)
        if abs(val - fixed_end) <= 0.12:
            return val
        hits = [st for st in other_stations if abs(st[0] - val) <= 0.14]
        if len(hits) == 1:
            st_sheet, st_var, st_nom = hits[0]
            if st_var in rows_by_name:
                return simplify_expr(f"({val:.10g})+({other_sign * other_scale:.12g})*({st_var}-({st_nom:.10g}))")
        return val

    promoted = []
    to_delete = []
    if line_index is not None:
        b_lo = math.floor((target_coord - 0.15) * 2.0)
        b_hi = math.floor((target_coord + 0.15) * 2.0)
        candidates = [
            item for bk in range(b_lo, b_hi + 1)
            for item in line_index.get((p_ax, bk), ())
        ]
    else:
        candidates = []
        for ent in list(builder.msp.query("LINE LWPOLYLINE")):
            layer = ent.dxf.layer
            if ent.dxf.handle in reserved_handles or not layer.startswith(layers):
                continue
            if layer.startswith(("PARAM_", "Defpoints", "PDF_红色批注")):
                continue
            if ent.dxftype() == "LINE":
                pa, pb = Vec2(ent.dxf.start), Vec2(ent.dxf.end)
            else:
                if ent.closed or ent.has_arc or len(ent) != 2:
                    continue
                raw_pts = list(ent.get_points("xy"))
                pa, pb = Vec2(raw_pts[0]), Vec2(raw_pts[1])
            if abs(pa[p_ax] - pb[p_ax]) > 0.03 or abs(pb[other_ax] - pa[other_ax]) < 4.0:
                continue
            coord = (pa[p_ax] + pb[p_ax]) * 0.5
            lo_o, hi_o = (pa[other_ax], pb[other_ax]) if pa[other_ax] <= pb[other_ax] else (pb[other_ax], pa[other_ax])
            candidates.append((ent, coord, lo_o, hi_o, pa, pb, layer))

    for ent, coord, lo_o, hi_o, pa, pb, layer in candidates:
        if not ent.is_alive or not layer.startswith(layers):
            continue
        if abs(coord - target_coord) > 0.14:
            continue
        if p_ax == 1:
            if not (l - 0.5 <= lo_o and hi_o <= r + 0.5 and b - 0.5 <= coord <= t + 0.5):
                continue
        else:
            if not (b - 0.5 <= lo_o and hi_o <= t + 0.5 and l - 0.5 <= coord <= r + 0.5):
                continue
        proj_expr = simplify_expr(f"({coord:.10g})+(({expr_sheet})-({nom_sheet:.10g}))")
        o0_expr = bind_other(pa[other_ax])
        o1_expr = bind_other(pb[other_ax])
        p1_spec = (o0_expr, proj_expr) if p_ax == 1 else (proj_expr, o0_expr)
        p2_spec = (o1_expr, proj_expr) if p_ax == 1 else (proj_expr, o1_expr)
        lw = ent.dxf.get("lineweight", -1)
        out_layer = "PARAM_OUTLINE" if lw >= 25 or lw == -1 else "PARAM_THIN"
        handle = builder.add_param_line(
            p1_spec, p2_spec, 0, 0, 1, (l - 20.0, b - 20.0),
            layer=out_layer, lineweight=lw,
        )
        new_ent = builder.doc.entitydb[handle]
        for attr in ("color", "true_color", "linetype"):
            if ent.dxf.hasattr(attr):
                new_ent.dxf.set(attr, ent.dxf.get(attr))
        register_target(builder, handle, pv["view"], {})
        to_delete.append(ent)
        promoted.append(handle)
    for ent in to_delete:
        if ent.is_alive:
            builder.msp.delete_entity(ent)
    return promoted


def _reorient_side_angle_to_projection_axis(
    builder, src_pv, dst_pv, p_ax, angle_var, edit_var,
    rows_by_name, design_controls, src_callouts, src_angles,
    vertices_by_ref, reserved_handles, mutations, line_index=None,
):
    """If a Side View section's longest axis `u` happened to align with the shared
    projection axis `p_ax`, its inferred slope formula V_vb = V_va + (U_ub - U_ua)*tan(Ang)
    moves the non-projection coordinate V instead of the projection coordinate U.
    When an unclaimed endpoint station U_ua/U_ub aligns with an actual projection
    station or raw LINE in `dst_pv`, invert the slope formula cleanly to solve U in terms of Ang.
    """
    if src_pv["kind"] != "section":
        return False
    u = Vec2(src_pv["row"]["axis"])
    if abs(u[p_ax]) < 0.99:
        return False
    stem = src_pv["view"]
    pattern = re.compile(
        r"^(?P<va>0|" + re.escape(stem) + r"_V\d+)\+\((?P<ub>0|" + re.escape(stem) + r"_U\d+)-(?P<ua>0|"
        + re.escape(stem) + r"_U\d+)\)\*tan\((?P<ang>" + re.escape(stem) + r"_Angle\d+)\)$"
    )
    # Collect candidate projection target coordinates in `dst_pv` along `p_ax`
    dst_stations, _, _, _ = _view_axis_stations(builder, dst_pv, p_ax)
    dst_coords = [
        st[0] for st in dst_stations
        if not rows_by_name[st[1]].get("expr") and st[1] not in design_controls
    ]
    dl, db, dr, dt = dst_pv["boundsMm"]
    pno = dst_pv["page"]
    layers = ("PDF_", f"PDF{pno}_")
    other_ax = 1 - p_ax
    if line_index is not None:
        c_lo, c_hi = (db - 0.5, dt + 0.5) if p_ax == 1 else (dl - 0.5, dr + 0.5)
        for bk in range(math.floor(c_lo * 2.0), math.floor(c_hi * 2.0) + 1):
            for ent, c, lo_o, hi_o, _, _, layer in line_index.get((p_ax, bk), ()):
                if not ent.is_alive or not layer.startswith(layers):
                    continue
                if (p_ax == 1 and dl - 0.5 <= lo_o and hi_o <= dr + 0.5 and db - 0.5 <= c <= dt + 0.5) or (
                    p_ax == 0 and db - 0.5 <= lo_o and hi_o <= dt + 0.5 and dl - 0.5 <= c <= dr + 0.5
                ):
                    dst_coords.append(c)
    else:
        for ent in builder.msp.query("LINE LWPOLYLINE"):
            if ent.dxf.handle in reserved_handles or not ent.dxf.layer.startswith(layers):
                continue
            if ent.dxftype() == "LINE":
                pa, pb = Vec2(ent.dxf.start), Vec2(ent.dxf.end)
            elif not ent.closed and not ent.has_arc and len(ent) == 2:
                raw_pts = list(ent.get_points("xy"))
                pa, pb = Vec2(raw_pts[0]), Vec2(raw_pts[1])
            else:
                continue
            if abs(pa[p_ax] - pb[p_ax]) > 0.03 or abs(pb[other_ax] - pa[other_ax]) < 4.0:
                continue
            c = (pa[p_ax] + pb[p_ax]) / 2.0
            lo_o, hi_o = min(pa[other_ax], pb[other_ax]), max(pa[other_ax], pb[other_ax])
            if (p_ax == 1 and dl - 0.5 <= lo_o and hi_o <= dr + 0.5 and db - 0.5 <= c <= dt + 0.5) or (
                p_ax == 0 and db - 0.5 <= lo_o and hi_o <= dt + 0.5 and dl - 0.5 <= c <= dr + 0.5
            ):
                dst_coords.append(c)
    if not dst_coords:
        return False

    src_u_stations, _, _, _ = _view_axis_stations(builder, src_pv, p_ax)
    u_sheet = {st[1]: st[0] for st in src_u_stations}

    for vname, vrow in list(rows_by_name.items()):
        if not vname.startswith(stem + "_V") or not vrow.get("expr"):
            continue
        m = pattern.match(vrow["expr"].replace(" ", ""))
        if not m:
            continue
        ang_var = m.group("ang")
        if not _depends_on_any(ang_var, {angle_var, edit_var}, rows_by_name):
            continue
        va, ua, ub = m.group("va"), m.group("ua"), m.group("ub")
        # Check which of ua/ub is free and aligns with a projected feature in dst_pv
        target_u = None
        for cand in (ua, ub):
            if cand == "0" or cand not in rows_by_name or rows_by_name[cand].get("expr") or cand in design_controls:
                continue
            c_sheet = u_sheet.get(cand)
            if c_sheet is not None and any(abs(c_sheet - dc) <= 0.14 for dc in dst_coords):
                target_u = cand
                break
        if not target_u:
            continue
        # Ensure vname itself is not required by an independent width/callout
        old_v = dict(vrow)
        old_u = dict(rows_by_name[target_u])
        v_nom = builder.env[vname]
        vrow.pop("expr", None)
        vrow["value"] = v_nom
        if target_u == ua:
            new_u_expr = simplify_expr(f"({ub})-(({vname})-({va}))/tan({ang_var})")
        else:
            new_u_expr = simplify_expr(f"({ua})+(({vname})-({va}))/tan({ang_var})")
        rows_by_name[target_u]["expr"] = new_u_expr
        if _verify_view_invariants(builder, src_callouts, src_angles, vertices_by_ref, design_controls):
            mutations.pop(target_u, None)
            refresh_variables(builder)
            return True
        vrow.clear()
        vrow.update(old_v)
        rows_by_name[target_u].clear()
        rows_by_name[target_u].update(old_u)
    return False


def _collect_text_labels(builder, pages):
    """Collect plain TEXT/MTEXT strings with sheet coordinates per page for detail/section matching."""
    from ezdxf import bbox
    by_page = defaultdict(list)
    for ent in builder.msp.query("TEXT MTEXT"):
        txt = ent.plain_text().strip()
        if not txt or len(txt) > 60:
            continue
        b = bbox.extents([ent], fast=True)
        if not b.has_data:
            continue
        cx, cy = (b.extmin.x + b.extmax.x) / 2.0, (b.extmin.y + b.extmax.y) / 2.0
        p = next((pg for pg in pages if pg["x"] <= cx <= pg["x"] + pg["widthMm"] + 0.01), None)
        if p:
            by_page[p["page"]].append((txt, Vec2(cx, cy), (b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)))
    return by_page


def couple_cross_view_graph(builder, pages, callouts, coverage, mutations, polar_models=()):
    """Execute all cross-view orthographic projection and multi-view parameter couplings.

    Returns (coupled_circles, linkage_edges, view_nodes).
    """
    design_controls = _active_design_controls(builder, coverage)
    rows_by_name = {v["name"]: v for v in builder.vars_list}
    angle_models = coverage.get("angleModels", ())
    reserved_handles = set(coverage.get("annotationSourceHandles", ()))
    vertices_by_ref = {
        (r["handle"], r["edge"] + r["endpoint"]): r
        for r in builder.bind_vertices
        if not r.get("dimensionGuide")
    }
    bind_verts_by_handle = defaultdict(list)
    for r in builder.bind_vertices:
        if not r.get("dimensionGuide"):
            bind_verts_by_handle[r["handle"]].append(r)
    bind_circles_by_handle = {r["handle"]: r for r in builder.bind_circles}

    side_clusters = _side_view_clusters(coverage)
    planar_views = _planar_views(builder, coverage)
    raw_axis_lines = _index_axis_lines(builder, reserved_handles)
    links = []
    coupled_circles = []
    view_counter = defaultdict(int)

    # ------------------------------------------------------------------
    # Pass A1: Main-View Diameter -> Side-View Concentric Circles
    # ------------------------------------------------------------------
    dia_callouts = [
        c for c in callouts
        if c.get("diameter") and not c.get("referenceOnly") and c.get("directControl")
        and c.get("drawnSpanMm") and c.get("viewBoundsMm") is not None
        and c["directControl"] in rows_by_name
    ]
    side_view_names = {}
    for idx_cl, cl in enumerate(side_clusters):
        if len(cl["items"]) < 2:
            continue
        pno = cl["page"]
        cx, cy = cl["cx"], cl["cy"]
        aligned = []
        for c in dia_callouts:
            if c["page"] != pno:
                continue
            bx0, by0, bx1, by1 = c["viewBoundsMm"]
            axis = c["axis"]
            if bx0 - 2.0 <= cx <= bx1 + 2.0 and by0 - 2.0 <= cy <= by1 + 2.0:
                continue
            if axis == 1 and abs(cy - c["axisCenterMm"]) <= 0.35:
                aligned.append(c)
            elif axis == 0 and abs(cx - c["axisCenterMm"]) <= 0.35:
                aligned.append(c)
        if not aligned:
            continue
        side_view_name = None
        used_callouts = set()
        for item, dia_mm in cl["items"]:
            tol = max(0.035, 0.0012 * dia_mm)
            hits = [
                (abs(dia_mm - (c.get("witnessSpanMm") or c["drawnSpanMm"])), c)
                for c in aligned
                if abs(dia_mm - (c.get("witnessSpanMm") or c["drawnSpanMm"])) <= tol
                and c["directControl"] not in used_callouts
            ]
            if len(hits) != 1:
                continue
            _, c = hits[0]
            main_param = c["directControl"]
            circle_param = next(iter(item["parameters"]))
            if circle_param not in rows_by_name or "expr" in rows_by_name[circle_param]:
                continue
            c_scale = item.get("scale", 1.0) or 1.0
            m_scale = c.get("scale", 1.0) or 1.0
            ratio = m_scale / c_scale
            offset = (dia_mm / c_scale) - ratio * builder.env[main_param]
            expr = simplify_expr(f"({ratio:.12g})*{main_param}+({offset:.12g})")
            rows_by_name[circle_param]["expr"] = expr
            mutations.pop(circle_param, None)
            used_callouts.add(main_param)
            if side_view_name is None:
                view_counter[pno] += 1
                side_view_name = f"P{pno}_SideView{view_counter[pno]}"
                side_view_names[idx_cl] = side_view_name
            builder.metadata.setdefault("geometry_targets", {}).setdefault(item["handle"], {})["view"] = side_view_name
            coupled_circles.append(dict(
                page=pno, view=side_view_name, handle=item["handle"],
                parameter=main_param, sourceText=c["sourceText"],
                diameterMm=round(dia_mm, 4), mainView=c["view"],
            ))
            links.append(dict(
                kind="main_to_side_diameter",
                page=pno,
                sourceView=c["view"],
                targetView=side_view_name,
                sourceParam=main_param,
                sourceText=c["sourceText"],
                targetVar=circle_param,
                targetHandle=item["handle"],
                formula=expr,
                reason="主视图直径驱动侧视图同心圆",
            ))

    if coupled_circles:
        refresh_variables(builder)

    # ------------------------------------------------------------------
    # Pass A2: Side-View Diameter -> Main-View Symmetric Unclaimed Walls (stations OR raw bore LINEs)
    # ------------------------------------------------------------------
    for idx_cl, cl in enumerate(side_clusters):
        pno = cl["page"]
        cx, cy = cl["cx"], cl["cy"]
        side_dia_drivers = []
        for item, dia_mm in cl["items"]:
            circle_param = next(iter(item["parameters"]))
            if circle_param in design_controls or (
                circle_param in rows_by_name
                and rows_by_name[circle_param].get("expr")
                and _depends_on_any(circle_param, design_controls, rows_by_name)
            ):
                if any(cc["handle"] == item["handle"] for cc in coupled_circles):
                    continue
                side_dia_drivers.append((item, dia_mm, circle_param))
        if not side_dia_drivers:
            continue
        sv_name = side_view_names.get(idx_cl) or f"P{pno}_SideView{idx_cl + 1}"
        for pv in planar_views:
            if pv["page"] != pno:
                continue
            p_ax = _views_orthogonally_aligned(cl["boundsMm"], pv["boundsMm"], center_a=(cx, cy))
            if p_ax is None:
                continue
            st_list, base_c, s_scale, s_sign = _view_axis_stations(builder, pv, p_ax)
            center_coord = cy if p_ax == 1 else cx
            view_callouts = _view_callouts(pv, callouts)
            view_angles = [m for m in angle_models if m.get("view") == pv["view"]]
            for item, dia_mm, circle_param in side_dia_drivers:
                c_scale = item.get("scale", 1.0) or 1.0
                target_lo = center_coord - dia_mm / 2.0
                target_hi = center_coord + dia_mm / 2.0
                tol = max(0.08, 0.002 * dia_mm)
                lo_hits = [st for st in st_list if abs(st[0] - target_lo) <= tol and not rows_by_name[st[1]].get("expr") and st[1] not in design_controls]
                hi_hits = [st for st in st_list if abs(st[0] - target_hi) <= tol and not rows_by_name[st[1]].get("expr") and st[1] not in design_controls]
                c_nom = builder.env[circle_param]
                c_label = next(
                    (c.get("sourceText", "") for c in callouts
                     if c.get("page") == pno and (
                         c.get("directControl") == circle_param
                         or circle_param in (c.get("deviations") or ())
                         or circle_param in (c.get("limits") or ())
                     )),
                    "",
                )
                if len(lo_hits) == 1 and len(hi_hits) == 1 and lo_hits[0][1] != hi_hits[0][1]:
                    _, lo_var, lo_nom = lo_hits[0]
                    _, hi_var, hi_nom = hi_hits[0]
                    half_ratio = 0.5 * c_scale / s_scale
                    expr_hi = simplify_expr(f"({hi_nom:.10g})+({s_sign * half_ratio:.12g})*({circle_param}-({c_nom:.10g}))")
                    expr_lo = simplify_expr(f"({lo_nom:.10g})-({s_sign * half_ratio:.12g})*({circle_param}-({c_nom:.10g}))")
                    old_hi, old_lo = dict(rows_by_name[hi_var]), dict(rows_by_name[lo_var])
                    rows_by_name[hi_var]["expr"] = expr_hi
                    rows_by_name[lo_var]["expr"] = expr_lo
                    if _verify_view_invariants(builder, view_callouts, view_angles, vertices_by_ref, design_controls):
                        mutations.pop(hi_var, None)
                        mutations.pop(lo_var, None)
                        refresh_variables(builder)
                        links.append(dict(
                            kind="side_to_main_diameter",
                            page=pno,
                            sourceView=sv_name,
                            targetView=pv["view"],
                            sourceParam=circle_param,
                            sourceText=c_label,
                            targetVar=f"{lo_var},{hi_var}",
                            formula=expr_hi,
                            reason="侧视图圆直径驱动主视图对称边界",
                        ))
                        continue
                    rows_by_name[hi_var].clear()
                    rows_by_name[hi_var].update(old_hi)
                    rows_by_name[lo_var].clear()
                    rows_by_name[lo_var].update(old_lo)
                # Fallback: promote raw parallel inner bore LINE pair inside `pv`
                expr_lo_sheet = simplify_expr(f"({target_lo:.10g})-({0.5 * c_scale:.12g})*({circle_param}-({c_nom:.10g}))")
                expr_hi_sheet = simplify_expr(f"({target_hi:.10g})+({0.5 * c_scale:.12g})*({circle_param}-({c_nom:.10g}))")
                h_lo = _promote_projected_lines(builder, pv, p_ax, target_lo, expr_lo_sheet, target_lo, reserved_handles, line_index=raw_axis_lines)
                h_hi = _promote_projected_lines(builder, pv, p_ax, target_hi, expr_hi_sheet, target_hi, reserved_handles, line_index=raw_axis_lines)
                if h_lo or h_hi:
                    links.append(dict(
                        kind="side_to_main_diameter",
                        page=pno,
                        sourceView=sv_name,
                        targetView=pv["view"],
                        sourceParam=circle_param,
                        sourceText=c_label,
                        targetHandle=",".join(h_lo + h_hi),
                        formula=expr_hi_sheet,
                        reason="侧视图圆直径驱动主视图通孔/内壁线",
                    ))

    # ------------------------------------------------------------------
    # Pass B: Side-View Rotating Polar Holes -> Main-View Projected Holes/Walls
    # ------------------------------------------------------------------
    for pm in polar_models:
        pno = pm["page"]
        sv_view = pm["view"]
        angle_param = pm["parameter"]
        sv_center = tuple(pm["centerMm"])
        sv_box = pm["boundsMm"]
        ordered_holes = sorted(pm["holes"], key=lambda h: (0 if h["witnessed"] else 1, -abs(math.cos(math.radians(h["baseDeg"])))))
        target_views = [
            pv for pv in planar_views
            if pv["page"] == pno and _views_orthogonally_aligned(sv_box, pv["boundsMm"], center_a=sv_center) is not None
        ]
        # Avoid targeting tiny contained rectangles as outer Main Views when a larger host view contains them
        target_views.sort(key=lambda pv: -(pv["boundsMm"][2] - pv["boundsMm"][0]) * (pv["boundsMm"][3] - pv["boundsMm"][1]))
        primary_targets = []
        for pv in target_views:
            l, b, r, t = pv["boundsMm"]
            if any(
                pl - 0.5 <= l and r <= pr + 0.5 and pb - 0.5 <= b and t <= pt + 0.5
                for pl, pb, pr, pt in (o["boundsMm"] for o in primary_targets)
            ):
                continue
            primary_targets.append(pv)

        for pv in primary_targets:
            p_ax = _views_orthogonally_aligned(sv_box, pv["boundsMm"], center_a=sv_center)
            st_list, base_c, s_scale, s_sign = _view_axis_stations(builder, pv, p_ax)
            view_callouts = _view_callouts(pv, callouts)
            view_angles = [m for m in angle_models if m.get("view") == pv["view"]]
            claimed_targets = set()
            for hole in ordered_holes:
                c_expr = hole["sheetCyExpr"] if p_ax == 1 else hole["sheetCxExpr"]
                c_nom = hole["nominalCenter"][p_ax]
                d_expr = hole["diaExpr"]
                r_nom = hole["nominalDia"] / 2.0
                lo_nom = c_nom - r_nom
                hi_nom = c_nom + r_nom
                lo_expr = f"({c_expr})-0.5*({d_expr})"
                hi_expr = f"({c_expr})+0.5*({d_expr})"

                # 1. Try matching a pair of unclaimed stations (projected hole walls)
                tol = 0.16
                lo_hits = [
                    st for st in st_list
                    if abs(st[0] - lo_nom) <= tol and st[1] not in claimed_targets
                    and not rows_by_name[st[1]].get("expr") and st[1] not in design_controls
                ]
                hi_hits = [
                    st for st in st_list
                    if abs(st[0] - hi_nom) <= tol and st[1] not in claimed_targets
                    and not rows_by_name[st[1]].get("expr") and st[1] not in design_controls
                ]
                if len(lo_hits) == 1 and len(hi_hits) == 1 and lo_hits[0][1] != hi_hits[0][1]:
                    _, lo_var, lo_st_nom = lo_hits[0]
                    _, hi_var, hi_st_nom = hi_hits[0]
                    e_lo = simplify_expr(f"({lo_st_nom:.10g})+({s_sign / s_scale:.12g})*(({lo_expr})-({lo_nom:.10g}))")
                    e_hi = simplify_expr(f"({hi_st_nom:.10g})+({s_sign / s_scale:.12g})*(({hi_expr})-({hi_nom:.10g}))")
                    old_lo, old_hi = dict(rows_by_name[lo_var]), dict(rows_by_name[hi_var])
                    rows_by_name[lo_var]["expr"] = e_lo
                    rows_by_name[hi_var]["expr"] = e_hi
                    if _verify_view_invariants(builder, view_callouts, view_angles, vertices_by_ref, design_controls):
                        mutations.pop(lo_var, None)
                        mutations.pop(hi_var, None)
                        refresh_variables(builder)
                        claimed_targets.update((lo_var, hi_var))
                        links.append(dict(
                            kind="side_angle_to_main_projection",
                            page=pno,
                            sourceView=sv_view,
                            targetView=pv["view"],
                            sourceParam=angle_param,
                            sourceText=pm["sourceText"],
                            targetVar=f"{lo_var},{hi_var}",
                            formula=e_hi,
                            reason="侧视图极角驱动主视图投影孔壁",
                        ))
                        continue
                    rows_by_name[lo_var].clear()
                    rows_by_name[lo_var].update(old_lo)
                    rows_by_name[hi_var].clear()
                    rows_by_name[hi_var].update(old_hi)

                # 2. Try matching a contained bound rectangle/outline/circle representing the projected hole
                sl, sb, sr, st_top = pv["boundsMm"]
                matched_bound = False
                for item in coverage.get("bound", ()):
                    h = item["handle"]
                    if item["page"] != pno or h in claimed_targets or h in pv["handles"]:
                        continue
                    x, y, w, hgt = item["boundsMm"]
                    if not (x >= sl - 0.5 and x + w <= sr + 0.5 and y >= sb - 0.5 and y + hgt <= st_top + 0.5):
                        continue
                    if item["kind"] == "circle":
                        crow = bind_circles_by_handle.get(h)
                        if not crow:
                            continue
                        ic = y + hgt / 2.0 if p_ax == 1 else x + w / 2.0
                        if abs(ic - c_nom) <= 0.20 and abs(w - hole["nominalDia"]) <= max(0.20, 0.08 * hole["nominalDia"]):
                            ekey, vkey, akey = ("cy_expr", "cy_val", "ay") if p_ax == 1 else ("cx_expr", "cx_val", "ax")
                            if not _expr_depends_on_any(crow.get(ekey), design_controls, rows_by_name):
                                crow[ekey] = simplify_expr(f"({crow[vkey]:.10g})+(({c_expr})-({c_nom:.10g}))")
                                if not _expr_depends_on_any(crow.get("dia_expr"), design_controls, rows_by_name):
                                    crow["dia_expr"] = simplify_expr(f"({crow['dia_val']:.10g})+(({d_expr})-({hole['nominalDia']:.10g}))")
                                    c_param = next(iter(item["parameters"]))
                                    mutations.pop(c_param, None)
                                claimed_targets.add(h)
                                matched_bound = True
                                links.append(dict(
                                    kind="side_angle_to_main_projection",
                                    page=pno,
                                    sourceView=sv_view,
                                    targetView=pv["view"],
                                    sourceParam=angle_param,
                                    sourceText=pm["sourceText"],
                                    targetHandle=h,
                                    formula=crow[ekey],
                                    reason="侧视图极角驱动主视图投影圆孔",
                                ))
                    else:
                        span_lo, span_hi = (y, y + hgt) if p_ax == 1 else (x, x + w)
                        if abs(span_lo - lo_nom) <= 0.16 and abs(span_hi - hi_nom) <= 0.16:
                            vrows = bind_verts_by_handle.get(h, ())
                            if not vrows:
                                continue
                            ekey, vkey, akey = ("fy", "vy", "ay") if p_ax == 1 else ("fx", "vx", "ax")
                            if any(_expr_depends_on_any(vr.get(ekey), design_controls, rows_by_name) for vr in vrows):
                                continue
                            for vr in vrows:
                                coord = vr[akey] + vr[vkey]
                                if abs(coord - lo_nom) <= abs(coord - hi_nom):
                                    vr[ekey] = simplify_expr(f"({vr[vkey]:.10g})+(({lo_expr})-({lo_nom:.10g}))")
                                else:
                                    vr[ekey] = simplify_expr(f"({vr[vkey]:.10g})+(({hi_expr})-({hi_nom:.10g}))")
                            h_param = next((k for k in item["parameters"] if k.endswith("_H" if p_ax == 1 else "_W")), None)
                            if h_param and h_param in rows_by_name and not rows_by_name[h_param].get("expr"):
                                sc = item.get("scale", 1.0) or 1.0
                                rows_by_name[h_param]["expr"] = simplify_expr(f"({d_expr})/({sc:.12g})")
                                mutations.pop(h_param, None)
                                refresh_variables(builder)
                            claimed_targets.add(h)
                            matched_bound = True
                            links.append(dict(
                                kind="side_angle_to_main_projection",
                                page=pno,
                                sourceView=sv_view,
                                targetView=pv["view"],
                                sourceParam=angle_param,
                                sourceText=pm["sourceText"],
                                targetHandle=h,
                                formula=hi_expr,
                                reason="侧视图极角驱动主视图投影孔槽",
                            ))
                if not matched_bound:
                    # 3. Fallback: promote raw parallel hole-wall LINEs inside Main View
                    h_lo = _promote_projected_lines(builder, pv, p_ax, lo_nom, lo_expr, lo_nom, reserved_handles, line_index=raw_axis_lines)
                    h_hi = _promote_projected_lines(builder, pv, p_ax, hi_nom, hi_expr, hi_nom, reserved_handles, line_index=raw_axis_lines)
                    if h_lo or h_hi:
                        links.append(dict(
                            kind="side_angle_to_main_projection",
                            page=pno,
                            sourceView=sv_view,
                            targetView=pv["view"],
                            sourceParam=angle_param,
                            sourceText=pm["sourceText"],
                            targetHandle=",".join(h_lo + h_hi),
                            formula=hi_expr,
                            reason="侧视图极角驱动主视图投影孔壁线",
                        ))

    # ------------------------------------------------------------------
    # Pass C: Side-View Angle-Driven Flanks -> Main-View Projection ("高平齐 / 长对正")
    # ------------------------------------------------------------------
    text_by_page = _collect_text_labels(builder, pages)
    eff_scales = {pv["view"]: _view_effective_scale(pv, pages, text_by_page) for pv in planar_views}
    detail_captioned = {pv["view"]: _has_detail_caption(pv, text_by_page) for pv in planar_views}

    angle_callouts = [
        c for c in callouts
        if c.get("kind") == "angle" and not c.get("referenceOnly") and c.get("directControl")
        and c["directControl"] in rows_by_name
    ]
    angle_params_by_view = defaultdict(list)
    for c in angle_callouts:
        angle_params_by_view[(c["page"], c["view"])].append(c)

    for src_pv in planar_views:
        pno = src_pv["page"]
        src_view = src_pv["view"]
        src_angles = angle_params_by_view.get((pno, src_view), ())
        if not src_angles:
            continue
        sx0, sy0, sx1, sy1 = src_pv["boundsMm"]
        sw, sh = sx1 - sx0, sy1 - sy0
        src_eff = eff_scales.get(src_view, 1.0)
        # Magnified detail views or tiny fragments never orthographically project onto 1:1 views
        if min(sw, sh) < 8.0 or src_eff >= 1.5 or detail_captioned.get(src_view):
            continue
        src_vrows = [vr for h in src_pv["handles"] for vr in bind_verts_by_handle.get(h, ())]
        if not src_vrows:
            continue
        for dst_pv in planar_views:
            if dst_pv["page"] != pno or dst_pv["view"] == src_view:
                continue
            dx0, dy0, dx1, dy1 = dst_pv["boundsMm"]
            dw, dh = dx1 - dx0, dy1 - dy0
            dst_eff = eff_scales.get(dst_pv["view"], 1.0)
            if min(dw, dh) < 8.0 or detail_captioned.get(dst_pv["view"]):
                continue
            if abs(src_eff - dst_eff) > 0.10 * max(src_eff, dst_eff):
                continue
            p_ax = _views_orthogonally_aligned(src_pv["boundsMm"], dst_pv["boundsMm"])
            if p_ax is None:
                continue
            # True orthographic projection requires matching extent along the shared axis
            # and a realistic inter-view gap (prevents linking to distant title-block symbols)
            s_span = sh if p_ax == 1 else sw
            d_span = dh if p_ax == 1 else dw
            ov = (min(sy1, dy1) - max(sy0, dy0)) if p_ax == 1 else (min(sx1, dx1) - max(sx0, dx0))
            if min(s_span, d_span) < 0.35 * max(s_span, d_span) or ov < 0.30 * max(s_span, d_span):
                continue
            gap = max(0.0, max(sx0 - dx1, dx0 - sx1) if p_ax == 1 else max(sy0 - dy1, dy0 - sy1))
            if gap > max(200.0, 2.5 * max(sw, sh, dw, dh)):
                continue
            ekey, vkey, akey = ("fy", "vy", "ay") if p_ax == 1 else ("fx", "vx", "ax")
            src_callouts = _view_callouts(src_pv, callouts)
            src_angle_models = [m for m in angle_models if m.get("view") == src_view]
            levels = []
            for ac in src_angles:
                ap = ac["directControl"]
                edit_var = (
                    ac["deviations"][0] if ac.get("deviations")
                    else ac["limits"][0] if ac.get("limits")
                    else ap
                )
                if edit_var not in rows_by_name or rows_by_name[edit_var].get("expr"):
                    continue

                def collect_levels():
                    probe = dict(builder.env)
                    probe[edit_var] = builder.env[edit_var] + 1.0
                    for rv in ordered_variables(builder.vars_list):
                        if rv.get("expr"):
                            probe[rv["name"]] = eval_expr(rv["expr"], probe)
                    by_coord = []
                    for vr in src_vrows:
                        expr_local = vr.get(ekey)
                        if not expr_local or not _expr_depends_on_any(expr_local, {ap, edit_var}, rows_by_name):
                            continue
                        nom_c = vr[akey] + vr[vkey]
                        try:
                            p_c = vr[akey] + eval_expr(expr_local, probe)
                        except (ValueError, ZeroDivisionError, OverflowError):
                            continue
                        sens = p_c - nom_c
                        if abs(sens) < 0.015:
                            continue
                        sheet_expr = simplify_expr(f"({vr[akey]:.10g})+({expr_local})")
                        by_coord.append((nom_c, sens, sheet_expr, ap, ac["sourceText"]))
                    by_coord.sort(key=lambda item: item[0])
                    groups = []
                    for item in by_coord:
                        if not groups or abs(item[0] - groups[-1][0][0]) > 0.08:
                            groups.append([item])
                        else:
                            groups[-1].append(item)
                    return [grp[0] for grp in groups if max(g[1] for g in grp) - min(g[1] for g in grp) <= 0.02]

                hit_levels = collect_levels()
                if not hit_levels and _reorient_side_angle_to_projection_axis(
                    builder, src_pv, dst_pv, p_ax, ap, edit_var,
                    rows_by_name, design_controls, src_callouts, src_angle_models,
                    vertices_by_ref, reserved_handles, mutations, line_index=raw_axis_lines,
                ):
                    hit_levels = collect_levels()
                levels.extend(hit_levels)
            if not levels:
                continue

            st_list, base_c, dst_scale, dst_sign = _view_axis_stations(builder, dst_pv, p_ax)
            dst_callouts = _view_callouts(dst_pv, callouts)
            dst_angles = [m for m in angle_models if m.get("view") == dst_pv["view"]]
            for nom_c, sens, sheet_expr, ap, src_text in levels:
                hits = [
                    st for st in st_list
                    if abs(st[0] - nom_c) <= 0.12
                    and not rows_by_name[st[1]].get("expr")
                    and st[1] not in design_controls
                ]
                if len(hits) == 1:
                    _, dst_var, dst_st_nom = hits[0]
                    new_expr = simplify_expr(
                        f"({dst_st_nom:.10g})+({dst_sign / dst_scale:.12g})*(({sheet_expr})-({nom_c:.10g}))"
                    )
                    old_row = dict(rows_by_name[dst_var])
                    rows_by_name[dst_var]["expr"] = new_expr
                    if _verify_view_invariants(builder, dst_callouts, dst_angles, vertices_by_ref, design_controls):
                        mutations.pop(dst_var, None)
                        refresh_variables(builder)
                        links.append(dict(
                            kind="side_angle_to_main_projection",
                            page=pno,
                            sourceView=src_view,
                            targetView=dst_pv["view"],
                            sourceParam=ap,
                            sourceText=src_text,
                            targetVar=dst_var,
                            formula=new_expr,
                            reason="侧视图斜面角度投影驱动主视图特征站位",
                        ))
                        continue
                    rows_by_name[dst_var].clear()
                    rows_by_name[dst_var].update(old_row)
                # Fallback: promote raw horizontal/vertical projection LINE inside `dst_pv` at `nom_c`!
                promoted = _promote_projected_lines(builder, dst_pv, p_ax, nom_c, sheet_expr, nom_c, reserved_handles, line_index=raw_axis_lines)
                if promoted:
                    links.append(dict(
                        kind="side_angle_to_main_projection",
                        page=pno,
                        sourceView=src_view,
                        targetView=dst_pv["view"],
                        sourceParam=ap,
                        sourceText=src_text,
                        targetHandle=",".join(promoted),
                        formula=sheet_expr,
                        reason="侧视图斜面角度投影驱动主视图特征线",
                    ))

    # ------------------------------------------------------------------
    # Pass D: Detail View <-> Main View Shared Feature Coupling
    # ------------------------------------------------------------------
    main_by_page = {}
    for pv in planar_views:
        pno = pv["page"]
        l, b, r, t = pv["boundsMm"]
        area = (r - l) * (t - b)
        c_cnt = len(_view_callouts(pv, callouts))
        eff = eff_scales.get(pv["view"], pv["scale"])
        # Prefer scale ~ 1 non-detail views as the Main View over zoomed Detail views
        rank = (0 if (eff <= 1.25 and not detail_captioned.get(pv["view"])) else 1, -area if c_cnt >= 1 else 0)
        if c_cnt >= 1 and (pno not in main_by_page or rank < main_by_page[pno][0]):
            main_by_page[pno] = (rank, pv)

    for det_pv in planar_views:
        pno = det_pv["page"]
        if pno not in main_by_page:
            continue
        main_pv = main_by_page[pno][1]
        if det_pv["view"] == main_pv["view"]:
            continue
        det_scale = eff_scales.get(det_pv["view"], det_pv["scale"])
        main_scale = eff_scales.get(main_pv["view"], main_pv["scale"])
        dl, db, dr, dt = det_pv["boundsMm"]
        det_letter = None
        for txt, pt, _ in text_by_page.get(pno, ()):
            m = DETAIL_LABEL.search(txt)
            if m and dl - 30.0 <= pt.x <= dr + 30.0 and db - 35.0 <= pt.y <= dt + 25.0:
                det_letter = m.group(1).upper()
                break
        if det_scale < 1.5 * main_scale and not det_letter:
            continue

        ml, mb, mr, mt = main_pv["boundsMm"]
        anchor_zone = None
        if det_letter:
            candidates_pt = [
                pt for txt, pt, _ in text_by_page.get(pno, ())
                if txt.strip().upper() == det_letter
                and ml - 18.0 <= pt.x <= mr + 18.0 and mb - 18.0 <= pt.y <= mt + 18.0
            ]
            if len(candidates_pt) == 1:
                ap = candidates_pt[0]
                anchor_zone = _detail_callout_circle(builder, main_pv["boundsMm"], ap)
                if anchor_zone is None:
                    anchor_zone = (ap.x - 14.0, ap.y - 14.0, ap.x + 14.0, ap.y + 14.0)

        det_callouts = [
            c for c in _view_callouts(det_pv, callouts)
            if not c.get("referenceOnly") and c.get("directControl")
            and c["directControl"] in rows_by_name
        ]
        if not det_callouts or anchor_zone is None:
            continue

        main_callouts = _view_callouts(main_pv, callouts)
        main_angles = [m for m in angle_models if m.get("view") == main_pv["view"]]
        zl, zb, zr, zt = anchor_zone

        # Map each station variable on main_pv to the actual 2D sheet coordinates of vertices it drives
        var_sheet_pts = defaultdict(list)
        for h in main_pv["handles"]:
            for vr in bind_verts_by_handle.get(h, ()):
                px, py = vr["ax"] + vr["vx"], vr["ay"] + vr["vy"]
                for k in ("fx", "fy"):
                    ex = vr.get(k)
                    if ex:
                        for ident in IDENTIFIER.findall(ex):
                            if ident in rows_by_name:
                                var_sheet_pts[ident].append((px, py))

        def _station_in_2d_zone(var_name):
            pts = var_sheet_pts.get(var_name)
            if not pts:
                return False
            return any(zl <= px <= zr and zb <= py <= zt for px, py in pts)

        def _station_localized_to_zone(var_name):
            pts = var_sheet_pts.get(var_name)
            if not pts:
                return False
            pad = 4.0
            return all(zl - pad <= px <= zr + pad and zb - pad <= py <= zt + pad for px, py in pts)

        for dc in det_callouts:
            if dc.get("kind") in ("angle", "radius") or dc.get("diameter"):
                continue
            axis = dc.get("axis")
            if axis not in (0, 1):
                continue
            dp = dc["directControl"]
            dp_nom = builder.env[dp]
            if dp_nom <= 0.05:
                continue
            target_span = dp_nom * main_scale
            st_list, _, m_scale, m_sign = _view_axis_stations(builder, main_pv, axis)
            zone_lo, zone_hi = (zl, zr) if axis == 0 else (zb, zt)
            in_zone = [
                st for st in st_list
                if zone_lo <= st[0] <= zone_hi and _station_in_2d_zone(st[1])
            ]
            if len(in_zone) < 2:
                continue
            tol = max(0.04, 0.02 * target_span)
            pairs = []
            for i in range(len(in_zone)):
                for j in range(i + 1, len(in_zone)):
                    span = in_zone[j][0] - in_zone[i][0]
                    if abs(span - target_span) <= tol:
                        a_free = (
                            not rows_by_name[in_zone[i][1]].get("expr")
                            and in_zone[i][1] not in design_controls
                            and _station_localized_to_zone(in_zone[i][1])
                        )
                        b_free = (
                            not rows_by_name[in_zone[j][1]].get("expr")
                            and in_zone[j][1] not in design_controls
                            and _station_localized_to_zone(in_zone[j][1])
                        )
                        if a_free or b_free:
                            pairs.append((abs(span - target_span), in_zone[i], in_zone[j], a_free, b_free))
            if len(pairs) != 1:
                continue
            _, st_a, st_b, a_free, b_free = pairs[0]
            if b_free:
                target_var, base_var, delta_sign = st_b[1], st_a[1], m_sign
                nom_gap = st_b[2] - st_a[2]
            else:
                target_var, base_var, delta_sign = st_a[1], st_b[1], -m_sign
                nom_gap = st_a[2] - st_b[2]
            ratio = main_scale / m_scale
            new_expr = simplify_expr(
                f"({base_var})+({nom_gap:.10g})+({delta_sign * ratio:.12g})*({dp}-({dp_nom:.10g}))"
            )
            old_row = dict(rows_by_name[target_var])
            rows_by_name[target_var]["expr"] = new_expr
            if _verify_view_invariants(builder, main_callouts, main_angles, vertices_by_ref, design_controls):
                mutations.pop(target_var, None)
                refresh_variables(builder)
                links.append(dict(
                    kind="detail_to_main",
                    page=pno,
                    sourceView=det_pv["view"],
                    targetView=main_pv["view"],
                    sourceParam=dp,
                    sourceText=dc["sourceText"],
                    targetVar=target_var,
                    formula=new_expr,
                    reason=f"局部视图 {det_letter} 尺寸驱动主视图同部位特征",
                ))
            else:
                rows_by_name[target_var].clear()
                rows_by_name[target_var].update(old_row)

    # Summarize view topology for reporting & workbench UI
    view_nodes = []
    for pv in planar_views:
        pno = pv["page"]
        c_cnt = len(_view_callouts(pv, callouts))
        if c_cnt == 0 and not any(lk.get("targetView") == pv["view"] or lk.get("sourceView") == pv["view"] for lk in links):
            continue
        is_main = pno in main_by_page and main_by_page[pno][1]["view"] == pv["view"]
        eff = eff_scales.get(pv["view"], pv["scale"])
        is_detail = (not is_main) and pno in main_by_page and (
            eff >= 1.5 * eff_scales.get(main_by_page[pno][1]["view"], main_by_page[pno][1]["scale"])
            or detail_captioned.get(pv["view"])
        )
        view_nodes.append(dict(
            view=pv["view"],
            page=pno,
            role="main" if is_main else "detail" if is_detail else "section",
            scale=eff,
            boundsMm=[round(v, 2) for v in pv["boundsMm"]],
            calloutCount=c_cnt,
        ))
    for idx_cl, cl in enumerate(side_clusters):
        sv_name = side_view_names.get(idx_cl) or next(
            (pm["view"] for pm in polar_models if pm["page"] == cl["page"] and math.hypot(pm["centerMm"][0] - cl["cx"], pm["centerMm"][1] - cl["cy"]) <= 0.45),
            None,
        )
        if not sv_name:
            continue
        view_nodes.append(dict(
            view=sv_name,
            page=cl["page"],
            role="side",
            scale=1.0,
            boundsMm=[round(v, 2) for v in cl["boundsMm"]],
            calloutCount=sum(1 for c in callouts if c.get("view") == sv_name and c.get("page") == cl["page"]),
        ))

    return coupled_circles, links, view_nodes


def build_linkage_graph(view_nodes, cross_links, prop_links, contained_links, polar_models=()):
    """Package all propagation and cross-view links into a structured summary ledger."""
    all_links = [*cross_links, *prop_links, *contained_links]
    counts = defaultdict(int)
    for lk in all_links:
        counts[lk["kind"]] += 1
    summary = dict(
        totalLinks=len(all_links),
        views=len(view_nodes),
        polarAngles=len(polar_models),
        sideAngleToMain=counts["side_angle_to_main_projection"],
        crossViewDiameters=counts["main_to_side_diameter"] + counts["side_to_main_diameter"],
        detailToMain=counts["detail_to_main"],
        axialChain=counts["axial_chain"],
        featureAttachment=counts["axial_feature_attachment"] + counts["radial_feature_attachment"],
        containedFeatures=counts["contained_feature_attachment"],
    )
    return dict(views=view_nodes, links=all_links, summary=summary)
