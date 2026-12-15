"""Automatic associative HATCH upgrade for driven parametric section views.

Detects static parallel PDF hatch strokes strictly contained within closed
planar faces of driven section/outline contours, replaces them with native
AutoCAD associative HATCH entities bound to invisible Defpoints parametric
boundary loops, and hides the replaced static strokes on PDF_VALUE_REFERENCE.
"""
from collections import defaultdict
import math
from statistics import median

from ezdxf.math import Vec2, is_point_in_polygon_2d

from dimension_controls import simplify_expr
from engine.param_builder import eval_expr, fmt_num, is_parametric
from propagation import _active_design_controls, _probe_env
from source_callouts import REFERENCE_LAYER, hide_source_strokes


def _dist_pt_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _dist_pt_poly_edges(pt: Vec2, poly) -> float:
    best = 1e9
    n = len(poly)
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        d = _dist_pt_seg(pt.x, pt.y, a.x, a.y, b.x, b.y)
        if d < best:
            best = d
    return best


def _eval_coord(expr_or_num, env):
    if isinstance(expr_or_num, (int, float)):
        return float(expr_or_num)
    return eval_expr(str(expr_or_num), env)


def _interpolate_expr(a, b, t):
    if t <= 1e-6 or a == b:
        return a
    if t >= 1.0 - 1e-6:
        return b
    sa = fmt_num(a) if isinstance(a, (int, float)) else f"({a})"
    sb = fmt_num(b) if isinstance(b, (int, float)) else f"({b})"
    return simplify_expr(f"({1.0 - t:.12g})*{sa}+({t:.12g})*{sb}")


def _vertex_sheet_exprs(builder):
    """Map (handle, vertex_index) -> (sheet_x_expr_or_float, sheet_y_expr_or_float)."""
    coords = {}
    for vr in builder.bind_vertices:
        if vr.get("dimensionGuide") or vr.get("auxiliaryGeometry"):
            continue
        idx = vr["edge"] + vr["endpoint"]
        ax, ay = vr["ax"], vr["ay"]
        sx = simplify_expr(f"({ax:.12g})+({vr['fx']})") if vr.get("fx") else (ax + vr["vx"])
        sy = simplify_expr(f"({ay:.12g})+({vr['fy']})") if vr.get("fy") else (ay + vr["vy"])
        coords[(vr["handle"], idx)] = (sx, sy)
    return coords


def _extract_parametric_faces(builder, handles, vert_exprs, probe_env, snap_tol=0.025):
    """Build planar graph from bound handles with exact parametric node expressions
    and extract all minimal CCW bounded faces (area >= 4.0 mm^2).
    """
    raw_segs = []
    for h in handles:
        ent = builder.doc.entitydb.get(h)
        if ent is None or not ent.is_alive:
            continue
        if ent.dxftype() == "LWPOLYLINE":
            if ent.has_arc:
                continue
            pts = [Vec2(p) for p in ent.get_points("xy")]
            n = len(pts)
            edge_cnt = n if ent.closed else n - 1
            for i in range(edge_cnt):
                j = (i + 1) % n
                if pts[i].distance(pts[j]) <= 1e-4:
                    continue
                ea = vert_exprs.get((h, i), (pts[i].x, pts[i].y))
                eb = vert_exprs.get((h, j), (pts[j].x, pts[j].y))
                raw_segs.append((pts[i], pts[j], ea, eb))
        elif ent.dxftype() == "LINE":
            pa, pb = Vec2(ent.dxf.start), Vec2(ent.dxf.end)
            if pa.distance(pb) <= 1e-4:
                continue
            ea = vert_exprs.get((h, 0), (pa.x, pa.y))
            eb = vert_exprs.get((h, 1), (pb.x, pb.y))
            raw_segs.append((pa, pb, ea, eb))

    if len(raw_segs) < 3:
        return [], []

    # Node storage: [Vec2_nom, expr_x, expr_y, Vec2_probe, Vec2_eval_nom]
    nodes = []
    node_grid = defaultdict(list)
    cell = max(snap_tol * 4.0, 0.25)

    def _is_live(ex, ey):
        try:
            nx = _eval_coord(ex, builder.env)
            ny = _eval_coord(ey, builder.env)
            px = _eval_coord(ex, probe_env)
            py = _eval_coord(ey, probe_env)
        except (ValueError, ZeroDivisionError, OverflowError):
            return False, Vec2(0.0, 0.0), Vec2(0.0, 0.0)
        return math.hypot(px - nx, py - ny) > 1e-5, Vec2(px, py), Vec2(nx, ny)

    def get_node(pt, ex, ey):
        live_new, p_new, n_new = _is_live(ex, ey)
        gx, gy = math.floor(pt.x / cell), math.floor(pt.y / cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in node_grid.get((gx + dx, gy + dy), ()):
                    nd = nodes[idx]
                    if pt.distance(nd[0]) <= snap_tol:
                        # Prefer a live parametric expression over a static one if one branch wasn't bound
                        live_old = nd[3].distance(nd[4]) > 1e-5
                        if live_new and not live_old:
                            nd[1], nd[2], nd[3], nd[4] = ex, ey, p_new, n_new
                        return idx
        idx = len(nodes)
        nodes.append([pt, ex, ey, p_new, n_new])
        node_grid[(gx, gy)].append(idx)
        return idx

    # Pass 1: register all segment endpoints
    seg_endpoints = []
    for pa, pb, ea, eb in raw_segs:
        ua = get_node(pa, ea[0], ea[1])
        ub = get_node(pb, eb[0], eb[1])
        seg_endpoints.append((ua, ub, pa, pb, ea, eb))

    # Build a coarser grid for fast T-junction queries along long segments.
    tj_cell = 2.0
    tj_grid = defaultdict(list)
    for ni, nd in enumerate(nodes):
        tj_grid[(math.floor(nd[0].x / tj_cell), math.floor(nd[0].y / tj_cell))].append(ni)

    # Pass 2: split segments at interior T-junction nodes
    edges = []
    edge_set = set()
    for ua, ub, pa, pb, ea, eb in seg_endpoints:
        ab = pb - pa
        l2 = ab.dot(ab)
        L = math.sqrt(l2)
        splits = [(0.0, ua), (1.0, ub)]
        x0, x1 = (pa.x, pb.x) if pa.x <= pb.x else (pb.x, pa.x)
        y0, y1 = (pa.y, pb.y) if pa.y <= pb.y else (pb.y, pa.y)
        gx0, gx1 = math.floor((x0 - snap_tol) / tj_cell), math.floor((x1 + snap_tol) / tj_cell)
        gy0, gy1 = math.floor((y0 - snap_tol) / tj_cell), math.floor((y1 + snap_tol) / tj_cell)
        seen_ni = set()
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for ni in tj_grid.get((gx, gy), ()):
                    if ni == ua or ni == ub or ni in seen_ni:
                        continue
                    seen_ni.add(ni)
                    nd = nodes[ni]
                    t = (nd[0] - pa).dot(ab) / l2
                    if 0.0 < t < 1.0 and t * L > snap_tol and (1.0 - t) * L > snap_tol:
                        proj = pa + ab * t
                        if nd[0].distance(proj) <= snap_tol:
                            # If the T-junction node was stationary while the parent edge moves,
                            # upgrade the node's expression by exact interpolation along (ea, eb).
                            live_nd = nd[3].distance(nd[4]) > 1e-5
                            if not live_nd and (is_parametric(ea[0]) or is_parametric(eb[0]) or is_parametric(ea[1]) or is_parametric(eb[1])):
                                ix = _interpolate_expr(ea[0], eb[0], t)
                                iy = _interpolate_expr(ea[1], eb[1], t)
                                live_i, p_i, n_i = _is_live(ix, iy)
                                if live_i:
                                    nd[1], nd[2], nd[3], nd[4] = ix, iy, p_i, n_i
                            splits.append((t, ni))
        splits.sort(key=lambda item: item[0])
        for (_, u), (_, v) in zip(splits, splits[1:]):
            if u != v:
                key = (min(u, v), max(u, v))
                if key not in edge_set:
                    edge_set.add(key)
                    edges.append((u, v))

    # Pass 3: prune degree-1 dangling spurs (2-core)
    adj_set = defaultdict(set)
    for u, v in edges:
        adj_set[u].add(v)
        adj_set[v].add(u)
    changed = True
    while changed:
        changed = False
        for u in list(adj_set.keys()):
            if len(adj_set[u]) == 1:
                v = next(iter(adj_set[u]))
                adj_set[v].discard(u)
                del adj_set[u]
                changed = True
            elif len(adj_set[u]) == 0:
                del adj_set[u]

    if not adj_set:
        return nodes, []

    # Pass 4: half-edge CCW minimal face traversal
    out_edges = {}
    for u, nbrs in adj_set.items():
        pu = nodes[u][0]
        out_edges[u] = sorted(nbrs, key=lambda v: math.atan2(nodes[v][0].y - pu.y, nodes[v][0].x - pu.x))

    visited_he = set()
    faces = []
    for u, nbrs in out_edges.items():
        for v in nbrs:
            if (u, v) in visited_he:
                continue
            face = []
            cur_u, cur_v = u, v
            ok = True
            while (cur_u, cur_v) not in visited_he:
                visited_he.add((cur_u, cur_v))
                face.append(cur_u)
                nbrs_v = out_edges[cur_v]
                idx = nbrs_v.index(cur_u)
                nxt = nbrs_v[(idx - 1) % len(nbrs_v)]
                cur_u, cur_v = cur_v, nxt
                if len(face) > 2500:
                    ok = False
                    break
            if ok and cur_u == u and cur_v == v and len(face) >= 3:
                # Reject pinched figure-8 faces (repeated vertex in loop)
                if len(set(face)) != len(face):
                    continue
                poly = [nodes[k][0] for k in face]
                area = 0.5 * sum(
                    poly[i].x * poly[(i + 1) % len(poly)].y - poly[(i + 1) % len(poly)].x * poly[i].y
                    for i in range(len(poly))
                )
                if area >= 4.0:
                    faces.append((area, face, poly))
    return nodes, faces


def _collect_all_hatch_strokes(builder, annotation_handles, max_lw=35):
    """Single-pass scan of straight diagonal PDF strokes across modelspace for fast per-view queries."""
    out = []
    for ent in builder.msp:
        h = ent.dxf.handle
        if h in annotation_handles:
            continue
        layer = ent.dxf.layer
        if not layer.startswith(("PDF_", "第")) or layer == REFERENCE_LAYER or layer.startswith("PDF_红色批注"):
            continue
        lw = int(ent.dxf.get("lineweight", -1))
        if lw > max_lw:
            continue
        kind = ent.dxftype()
        if kind == "LINE":
            pts = [Vec2(ent.dxf.start), Vec2(ent.dxf.end)]
        elif kind == "LWPOLYLINE":
            if ent.closed or ent.has_arc or len(ent) < 2 or len(ent) > 3:
                continue
            pts = [Vec2(p) for p in ent.get_points("xy")]
            if len(pts) == 3:
                if _dist_pt_seg(pts[1].x, pts[1].y, pts[0].x, pts[0].y, pts[2].x, pts[2].y) > 0.025:
                    continue
                pts = [pts[0], pts[2]]
        else:
            continue
        p0, p1 = pts[0], pts[1]
        d = p1 - p0
        L = d.magnitude
        if L < 0.25:
            continue
        ang = math.degrees(math.atan2(d.y, d.x)) % 180.0
        # Standard engineering hatching is diagonal (45/135/30/60 deg), never pure 0 or 90 deg.
        if ang < 5.0 or ang > 175.0 or abs(ang - 90.0) < 5.0:
            continue
        mp = (p0 + p1) * 0.5
        out.append((ent, p0, p1, mp, ang, L, lw))
    return out


def _candidate_hatch_strokes(builder, box, annotation_handles, max_lw=20, precollected=None):
    """Collect straight non-orthogonal PDF strokes inside `box` that could be static hatching."""
    l, b, r, t = box
    pool = precollected if precollected is not None else _collect_all_hatch_strokes(builder, annotation_handles, max_lw=max_lw)
    return [
        (ent, p0, p1, mp, ang, L)
        for ent, p0, p1, mp, ang, L, lw in pool
        if lw <= max_lw and l - 0.1 <= mp.x <= r + 0.1 and b - 0.1 <= mp.y <= t + 0.1
    ]


def _fit_parallel_hatch_family(strokes, poly):
    """Verify strokes inside `poly` form a consistent parallel hatch family.
    Returns (matched_entities, dom_angle_deg, spacing_mm) or None.
    """
    inside = []
    for item in strokes:
        ent, p0, p1, mp, ang, L = item
        if is_point_in_polygon_2d(mp, poly) != 1:
            continue
        # Both endpoints must lie inside or close to the face boundary
        if all(is_point_in_polygon_2d(p, poly) >= 0 or _dist_pt_poly_edges(p, poly) <= 0.30 for p in (p0, p1)):
            inside.append(item)
    if len(inside) < 3:
        return None

    # Find dominant angle cluster within +-2.5 degrees
    best_cluster = []
    for ref in inside:
        ref_ang = ref[4]
        cluster = [
            it for it in inside
            if min(abs(it[4] - ref_ang), 180.0 - abs(it[4] - ref_ang)) <= 2.5
        ]
        if len(cluster) > len(best_cluster):
            best_cluster = cluster
    if len(best_cluster) < 3:
        return None

    # Compute length-weighted dominant angle
    s2 = sum(it[5] * math.sin(math.radians(2.0 * it[4])) for it in best_cluster)
    c2 = sum(it[5] * math.cos(math.radians(2.0 * it[4])) for it in best_cluster)
    dom_ang = (0.5 * math.degrees(math.atan2(s2, c2))) % 180.0
    if abs(dom_ang - 45.0) <= 1.2:
        dom_ang = 45.0
    elif abs(dom_ang - 135.0) <= 1.2:
        dom_ang = 135.0

    # Perpendicular projection of each hatch line
    rad = math.radians(dom_ang)
    nx, ny = -math.sin(rad), math.cos(rad)
    projs = sorted(it[3].x * nx + it[3].y * ny for it in best_cluster)
    # Merge collinear broken pieces of the same hatch line (e.g. clipped around a dimension arrow)
    unique_p = []
    for p in projs:
        if not unique_p or p - unique_p[-1] > 0.25:
            unique_p.append(p)
    if len(unique_p) < 3:
        return None

    # Check coverage across the face's perpendicular span
    face_p = [v.x * nx + v.y * ny for v in poly]
    face_span = max(face_p) - min(face_p)
    hatch_span = unique_p[-1] - unique_p[0]
    if face_span <= 1e-3 or hatch_span < 0.25 * face_span:
        return None

    diffs = [b - a for a, b in zip(unique_p, unique_p[1:])]
    sorted_d = sorted(diffs)
    # Use lower-quartile estimate so occasional 2x/3x dimension gaps don't distort fundamental spacing
    q_ref = sorted_d[len(sorted_d) // 4]
    if not (0.40 <= q_ref <= 15.0):
        return None
    near_base = [d for d in diffs if 0.65 * q_ref <= d <= 1.35 * q_ref]
    if not near_base:
        return None
    base_s = median(near_base)
    if not (0.40 <= base_s <= 15.0):
        return None
    # Verify regularity: >= 55% of spacings are ~1x, 2x, or 3x of base_s
    regular = sum(
        any(abs(d - m * base_s) <= 0.35 * base_s for m in (1, 2, 3))
        for d in diffs
    )
    if regular < 0.55 * len(diffs):
        return None

    return [it[0] for it in best_cluster], dom_ang, base_s


def _simplify_face_nodes(face_node_ids, nodes):
    """Drop vertices strictly collinear with neighbors in BOTH nominal and perturbed probe states."""
    ids = list(face_node_ids)
    changed = True
    while changed and len(ids) > 3:
        changed = False
        keep = []
        n = len(ids)
        for i in range(n):
            prev_nd = nodes[ids[(i - 1) % n]]
            cur_nd = nodes[ids[i]]
            next_nd = nodes[ids[(i + 1) % n]]

            def is_collinear(a: Vec2, b: Vec2, c: Vec2) -> bool:
                ac = c - a
                L = ac.magnitude
                if L < 1e-6:
                    return True
                t = (b - a).dot(ac) / (L * L)
                if not (-1e-4 <= t <= 1.0 + 1e-4):
                    return False
                proj = a + ac * max(0.0, min(1.0, t))
                return b.distance(proj) <= 0.002

            if len(ids) - (i - len(keep)) > 3 and is_collinear(prev_nd[0], cur_nd[0], next_nd[0]) and is_collinear(prev_nd[3], cur_nd[3], next_nd[3]):
                changed = True
                continue
            keep.append(ids[i])
        if len(keep) >= 3:
            ids = keep
        else:
            break
    return ids


def _emit_defpoints_loop(builder, node_ids, nodes, chunk_size=None):
    """Emit invisible Defpoints parametric LWPOLYLINE(s) for associative hatch boundaries.

    When chunk_size is set and len(node_ids) > chunk_size, splits the closed loop into
    connected open polylines sharing exact endpoint expressions so AutoCAD solves each
    chunk in a small Assoc2dConstraintGroup instead of one huge O(V^3) group.
    """
    pts_spec = []
    nom_pts = []
    for nid in node_ids:
        nom_pt, ex, ey, _, _ = nodes[nid]
        # Evaluate exact nominal from expression to prevent any Node mismatch
        nx = _eval_coord(ex, builder.env)
        ny = _eval_coord(ey, builder.env)
        pts_spec.append((ex, ey))
        nom_pts.append((nx, ny))
    ax = min(p[0] for p in nom_pts) - 20.0
    ay = min(p[1] for p in nom_pts) - 20.0
    if not chunk_size or len(pts_spec) <= chunk_size:
        start_idx = len(builder.bind_vertices)
        h = builder.add_param_polyline(
            pts_spec,
            ox=0.0,
            oy=0.0,
            scale=1.0,
            anchor=(ax, ay),
            closed=True,
            layer="Defpoints",
            lineweight=-3,
            invisible=True,
        )
        for vr in builder.bind_vertices[start_idx:]:
            vr["auxiliaryGeometry"] = True
        return [h]
    handles = []
    n = len(pts_spec)
    step = max(4, chunk_size)
    for start in range(0, n, step):
        end = min(start + step, n)
        seg_pts = pts_spec[start:end] + ([pts_spec[0]] if end == n else [pts_spec[end]])
        start_idx = len(builder.bind_vertices)
        h = builder.add_param_polyline(
            seg_pts,
            ox=0.0,
            oy=0.0,
            scale=1.0,
            anchor=(ax, ay),
            closed=False,
            layer="Defpoints",
            lineweight=-3,
            invisible=True,
        )
        for vr in builder.bind_vertices[start_idx:]:
            vr["auxiliaryGeometry"] = True
        handles.append(h)
    return handles


def upgrade_section_hatches(builder, coverage):
    """Upgrade static 45/135-deg PDF hatch strokes in driven closed sections into
    native AutoCAD associative HATCH entities.

    Returns a list of upgraded hatch summary dicts.
    """
    design_controls = _active_design_controls(builder, coverage)
    if not design_controls:
        return []
    probe_env = _probe_env(builder, design_controls)
    vert_exprs = _vertex_sheet_exprs(builder)
    annotation_handles = set(coverage.get("annotationSourceHandles", ()))
    # Also exclude any already-bound handles or hidden strokes
    bound_handles = {r["handle"] for r in builder.bind_vertices} | {r["handle"] for r in builder.bind_circles}
    annotation_handles |= bound_handles

    # Collect candidate views (discovered sections/shafts and bound closed outlines)
    views = []
    for row in coverage.get("discovered", ()):
        if row.get("kind") in ("section", "shaft") and row.get("handles"):
            views.append(dict(
                view=row["view"],
                page=row["page"],
                box=tuple(row["boundsMm"]),
                handles=list(row["handles"]),
                lw=int(row.get("lineweight", 25)),
            ))
    for item in coverage.get("bound", ()):
        if item.get("kind") == "outline":
            x, y, w, hgt = item["boundsMm"]
            if w * hgt >= 20.0:
                views.append(dict(
                    view=item.get("view") or f"P{item['page']}_{item['handle']}",
                    page=item["page"],
                    box=(x, y, x + w, y + hgt),
                    handles=[item["handle"]],
                    lw=25,
                ))

    upgraded = []
    consumed_strokes = set()
    if not views:
        return upgraded
    max_view_lw = max((max(20, vw["lw"] - 1) if vw["lw"] >= 22 else 20) for vw in views)
    all_hatch_strokes = _collect_all_hatch_strokes(builder, annotation_handles, max_lw=max_view_lw)
    if len(all_hatch_strokes) < 3:
        return upgraded

    for vw in views:
        max_lw = max(20, vw["lw"] - 1) if vw["lw"] >= 22 else 20
        strokes = [
            s for s in _candidate_hatch_strokes(
                builder, vw["box"], annotation_handles, max_lw=max_lw, precollected=all_hatch_strokes
            )
            if s[0].dxf.handle not in consumed_strokes
        ]
        if len(strokes) < 3:
            continue

        nodes, faces = _extract_parametric_faces(builder, vw["handles"], vert_exprs, probe_env)
        if not faces:
            continue

        # Identify which faces contain valid parallel hatch families AND have >= 1 live moving vertex
        hatched_faces = []
        unhatched_faces = []
        for fi, (area, fids, poly) in enumerate(faces):
            fit = _fit_parallel_hatch_family(strokes, poly)
            if fit is None:
                unhatched_faces.append((fi, area, fids, poly))
                continue
            matched_ents, dom_ang, spacing_mm = fit
            # Verify at least one boundary vertex actually moves under design parameter edits
            max_disp = max(nodes[nid][4].distance(nodes[nid][3]) for nid in fids)
            if max_disp <= 1e-4:
                unhatched_faces.append((fi, area, fids, poly))
                continue
            hatched_faces.append((fi, area, fids, poly, matched_ents, dom_ang, spacing_mm))

        if not hatched_faces:
            continue

        # Bound circles on same page that could serve as circular islands inside a hatched face
        page_circles = [
            item["handle"]
            for item in coverage.get("bound", ())
            if item.get("kind") == "circle" and item.get("page") == vw["page"]
        ]

        for fi, area, fids, poly, matched_ents, dom_ang, spacing_mm in hatched_faces:
            # Find any unhatched minimal face strictly inside this hatched face (polygon islands)
            island_handles = []
            for _, i_area, i_fids, i_poly in unhatched_faces:
                if i_area >= area - 0.5:
                    continue
                if all(is_point_in_polygon_2d(pt, poly) == 1 for pt in i_poly):
                    simp_i = _simplify_face_nodes(i_fids, nodes)
                    if len(simp_i) >= 3:
                        island_handles.extend(_emit_defpoints_loop(builder, simp_i, nodes))

            # Find any bound circle strictly inside this hatched face without hatch strokes inside it
            for ch in page_circles:
                cent = builder.doc.entitydb.get(ch)
                if cent is None or cent.dxftype() != "CIRCLE":
                    continue
                c = Vec2(cent.dxf.center)
                r = cent.dxf.radius
                if r < 0.5:
                    continue
                if is_point_in_polygon_2d(c, poly) == 1 and _dist_pt_poly_edges(c, poly) > r + 0.05:
                    # Only treat as island if no hatch stroke midpoint lies inside the circle
                    if not any(s[3].distance(c) < r - 0.15 for s in strokes if s[0] in matched_ents):
                        island_handles.append(ch)

            simp_outer = _simplify_face_nodes(fids, nodes)
            if len(simp_outer) < 3:
                continue
            outer_handles = _emit_defpoints_loop(builder, simp_outer, nodes, chunk_size=20)

            # ANSI31 native pattern angle is 45 deg, native spacing at scale=1 is 3.175 mm
            angle_deg = round((dom_ang - 45.0) % 180.0, 2)
            if abs(angle_deg) < 0.05 or abs(angle_deg - 180.0) < 0.05:
                angle_deg = 0.0
            scale = round(spacing_mm / 3.175, 4)

            # Match visual color of original PDF hatch strokes (default 7 white on dark CAD canvas)
            orig_colors = [int(e.dxf.get("color", 256)) for e in matched_ents]
            aci = orig_colors[0] if orig_colors and 1 <= orig_colors[0] <= 255 else 7

            builder.add_assoc_hatch(
                outer_handles,
                pattern="ANSI31",
                scale=scale,
                angle_deg=angle_deg,
                layer="PARAM_HATCH",
                color=aci,
                island_handles=island_handles,
            )
            hidden = hide_source_strokes(builder, matched_ents)
            consumed_strokes.update(hidden)
            upgraded.append(dict(
                view=vw["view"],
                page=vw["page"],
                outerHandle=outer_handles[0],
                outerHandles=outer_handles,
                islandHandles=island_handles,
                pattern="ANSI31",
                angleDeg=angle_deg,
                scale=scale,
                spacingMm=round(spacing_mm, 4),
                vertices=len(simp_outer),
                replacedStrokes=len(hidden),
            ))

    return upgraded
