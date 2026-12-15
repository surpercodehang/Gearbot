"""Discover and bind radial/fillet dimensions onto inferred section contours."""
import ast
from dataclasses import dataclass
import math
import re

from ezdxf import bbox
from ezdxf.math import Vec2

from angular_dimensions import angle_between, page_strokes
from angular_profiles import _eval_sheet_pt, _vertex_sheet_expr
from automatic_dimensions import Label, arrow_strokes, collect_evidence, ink_in_box, parse_label
from dimension_controls import new_control, refresh_variables, simplify_expr
from dimension_glyphs import SIGNS, pdf_text_runs, recover_runs
from drawing_topology import read_stroke
from engine.param_builder import eval_expr
from inferred_features import resolve_scale
from source_callouts import hide_source_strokes, track_readout_precision
from stroke_readouts import stroke_numbers


RADIUS_PREFIX = re.compile(r'^(?P<ref>\()?\s*(?P<signs>[' + re.escape(SIGNS) + r'\s]*)\s*R\s*(?P<body>.+?)\s*(?P<ref_end>\))?$', re.I)


@dataclass
class RadiusMark:
    page: int
    label: Label
    center: Vec2
    fitted_radius: float
    arc_points: list
    arc_handle: str
    arrow_tip: Vec2
    arrow_vertices: tuple
    arrow_size: float
    leader_near: Vec2
    leader_far: Vec2
    strokes: list
    review: dict


def parse_radius_label(text, box, entities, markers=''):
    """Parse an R-prefixed radius readout, preserving markers and tolerances."""
    raw = text.strip()
    m = RADIUS_PREFIX.match(raw)
    if not m:
        return None
    ref_open, ref_close = bool(m.group('ref')), bool(m.group('ref_end'))
    if ref_open != ref_close:
        return None
    # Reject counts like 2XR0.8 or TYP/multi-instance prose
    body = m.group('body').strip()
    if not body or not body[0].isdigit() and not body.startswith('.'):
        return None
    if re.search(r'[°×xX]|TYP\.?', body):
        return None
    inner_text = f'({body})' if ref_open else body
    inner = parse_label(inner_text, box, entities)
    if inner is None or inner.diameter or inner.value <= 0:
        return None
    combined_markers = (markers + ' ' + m.group('signs').strip()).strip()
    inner.markers = combined_markers
    inner.text = f'(R{inner.text[1:-1]})' if inner.reference else f'R{inner.text}'
    return inner


def fit_circle_kasa(points):
    """Algebraic Kasa circle fit returning (center, radius, max_radial_error) or None."""
    n = len(points)
    if n < 3:
        return None
    sx = sum(p.x for p in points)
    sy = sum(p.y for p in points)
    sxx = sum(p.x * p.x for p in points)
    syy = sum(p.y * p.y for p in points)
    sxy = sum(p.x * p.y for p in points)
    sz = sum(p.x * p.x + p.y * p.y for p in points)
    szx = sum((p.x * p.x + p.y * p.y) * p.x for p in points)
    szy = sum((p.x * p.x + p.y * p.y) * p.y for p in points)
    mat = [[sxx, sxy, sx, szx], [sxy, syy, sy, szy], [sx, sy, n, sz]]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(mat[r][col]))
        if abs(mat[piv][col]) < 1e-12:
            return None
        mat[col], mat[piv] = mat[piv], mat[col]
        for r in range(col + 1, 3):
            factor = mat[r][col] / mat[col][col]
            for c in range(col, 4):
                mat[r][c] -= factor * mat[col][c]
    sol = [0.0, 0.0, 0.0]
    for r in range(2, -1, -1):
        sol[r] = (mat[r][3] - sum(mat[r][c] * sol[c] for c in range(r + 1, 3))) / mat[r][r]
    cx, cy = sol[0] / 2.0, sol[1] / 2.0
    rad2 = sol[2] + cx * cx + cy * cy
    if rad2 <= 1e-9:
        return None
    rad = math.sqrt(rad2)
    center = Vec2(cx, cy)
    err = max(abs(p.distance(center) - rad) for p in points)
    return center, rad, err


def _arc_sweep_deg(points, center):
    """Total monotonic angular sweep (in degrees) along an ordered arc polyline."""
    if len(points) < 3:
        return 0.0
    total = 0.0
    sign = 0
    for a, b in zip(points, points[1:]):
        va = a - center
        vb = b - center
        if va.magnitude < 1e-6 or vb.magnitude < 1e-6:
            return 0.0
        step = math.degrees(math.atan2(va.det(vb), va.dot(vb)))
        if abs(step) < 1e-6:
            continue
        cur_sign = 1 if step > 0 else -1
        if sign == 0:
            sign = cur_sign
        elif cur_sign != sign:
            return 0.0
        total += abs(step)
    return total


def _dist_point_to_polyline(point, points):
    best = float('inf')
    for a, b in zip(points, points[1:]):
        ab = b - a
        l2 = ab.dot(ab)
        if l2 < 1e-12:
            d = point.distance(a)
        else:
            t = max(0.0, min(1.0, (point - a).dot(ab) / l2))
            d = point.distance(a + ab * t)
        if d < best:
            best = d
    return best


def _sample_arc_entity(entity, steps=8):
    center = Vec2(entity.dxf.center.x, entity.dxf.center.y)
    r = float(entity.dxf.radius)
    a0 = float(entity.dxf.start_angle)
    sweep = (float(entity.dxf.end_angle) - a0) % 360.0
    if sweep < 1.0:
        return None
    return [center + Vec2.from_deg_angle(a0 + sweep * k / steps, r) for k in range(steps + 1)]


def _stroked_radius_labels(page, arrows, thin_lines, contour_arcs, ink, reserved):
    """Recover vector-stroked R-prefixed radius labels anchored to radial arrows on contour arcs."""
    scales = [1.0]
    for n in page.get('scaleNotes', ()):
        sc = n.get('scale')
        if sc and all(abs(a - sc) > .01 * sc for a in scales):
            scales.append(sc)
    horiz_landings = [
        s for s in thin_lines
        if abs(s.ends[0].y - s.ends[1].y) <= .15 and 1.5 <= s.vector.magnitude <= 25.0
    ]
    found = []
    seen_sets = set()
    for arc_ent, arc_pts in contour_arcs:
        fit = fit_circle_kasa(arc_pts)
        if fit is None:
            continue
        center, rad, err = fit
        if rad < 0.4 or err > max(0.06, 0.025 * rad):
            continue
        sweep = _arc_sweep_deg(arc_pts, center)
        if not (15.0 <= sweep <= 165.0):
            continue
        ax0 = min(p.x for p in arc_pts) - 0.5
        ax1 = max(p.x for p in arc_pts) + 0.5
        ay0 = min(p.y for p in arc_pts) - 0.5
        ay1 = max(p.y for p in arc_pts) + 0.5
        for arrow in arrows:
            tip = arrow.tip
            if not (ax0 <= tip.x <= ax1 and ay0 <= tip.y <= ay1):
                continue
            if _dist_point_to_polyline(tip, arc_pts) > 0.45:
                continue
            radial = arrow.tip - center
            if radial.magnitude < 0.2 or abs(arrow.direction.dot(radial.normalize())) < 0.88:
                continue
            # Follow thin radial leader outward from arrow tip/base
            base_pt = arrow.tip + arrow.direction * arrow.length
            leaders = []
            for s in thin_lines:
                if s.vector.magnitude < 1.5:
                    continue
                if abs(s.vector.normalize().dot(arrow.direction)) < 0.90:
                    continue
                p0, p1 = s.ends
                d0 = min(p0.distance(arrow.tip), p0.distance(base_pt))
                d1 = min(p1.distance(arrow.tip), p1.distance(base_pt))
                if min(d0, d1) <= 1.5:
                    near_p, far_p = (p0, p1) if d0 <= d1 else (p1, p0)
                    # Prefer outward direction along arrow.direction (away from tip)
                    if (far_p - near_p).dot(arrow.direction) > 0:
                        leaders.append((near_p, far_p))
            crops = []
            for _, far_p in leaders:
                # Attached horizontal landing/elbow
                elbows = [
                    l for l in horiz_landings
                    if min(l.ends[0].distance(far_p), l.ends[1].distance(far_p)) <= 0.30
                ]
                for elb in elbows:
                    free = elb.ends[1] if elb.ends[0].distance(far_p) <= elb.ends[1].distance(far_p) else elb.ends[0]
                    if free.x > far_p.x:
                        crops.append((free.x - .3, free.y - 6.5, free.x + 28.0, free.y + 6.5))
                    else:
                        crops.append((free.x - 28.0, free.y - 6.5, free.x + .3, free.y + 6.5))
                    lx0, lx1 = sorted((elb.ends[0].x, elb.ends[1].x))
                    crops.append((lx0 - 4.0, elb.ends[0].y - .5, lx1 + 4.0, elb.ends[0].y + 8.5))
                # Direct text near far end of radial leader
                crops.append((far_p.x - 16.0, far_p.y - 7.5, far_p.x + 16.0, far_p.y + 7.5))
            for box in crops:
                glyphs = [e for e in ink_in_box(ink, box, .08) if e.dxf.handle not in reserved]
                if not glyphs:
                    continue
                for values, ents in stroke_numbers(glyphs, arrow.length, 0, allow_radius=True, allow_limit_words=True, require_radius=True):
                    hkey = frozenset(e.dxf.handle for e in ents)
                    if hkey in seen_sets:
                        continue
                    bounds = bbox.extents(ents, fast=True)
                    if not bounds.has_data:
                        continue
                    b_mm = (*Vec2(bounds.extmin), *Vec2(bounds.extmax))
                    for cost, txt in values:
                        if cost > .055:
                            continue
                        lbl = parse_radius_label(txt, b_mm, list(ents))
                        if lbl is None:
                            continue
                        if any(abs(rad - lbl.value * sc) <= max(0.08, 0.045 * lbl.value * sc) for sc in scales):
                            seen_sets.add(hkey)
                            found.append(lbl)
                            break
    return found


def discover_radii(space, pages, options, reserved, review=None):
    """Find R-prefixed radius callouts with confirmed radial leaders, arrows, and fillet arcs."""
    region = options.get('region')
    pdf_runs = pdf_text_runs(pages)
    marks = []
    claimed_arcs = set()

    for page in pages:
        if options.get('page') and page['page'] != options['page']:
            continue
        pnum = page['page']
        _, _, _, text_boxes, ink = collect_evidence(space, page, region, pdf_runs.get(pnum, ()))
        # Collect candidate R labels (both recovered vector-± runs and plain single TEXT/MTEXT).
        raw_runs = pdf_runs.get(pnum, ())
        live_texts = [space.doc.entitydb[h] for _, h in text_boxes if h not in reserved]
        rec = recover_runs(live_texts, raw_runs, lambda box: ink_in_box(ink, box, .08))
        candidates = []
        taken = set()
        for txt, box, ents, markers in rec:
            if any(e.dxf.handle in reserved for e in ents):
                continue
            label = parse_radius_label(txt, box, ents, markers)
            if label is not None:
                candidates.append(label)
                taken.update(e.dxf.handle for e in ents)
        for box, h in text_boxes:
            if h in reserved or h in taken:
                continue
            ent = space.doc.entitydb[h]
            txt = ent.plain_text() if ent.dxftype() == 'MTEXT' else ent.dxf.text
            label = parse_radius_label(txt, box, [ent])
            if label is not None:
                candidates.append(label)

        arrows, lines, curves = page_strokes(space, page, region)
        # Filter out already-reserved annotation strokes.
        arrows = [a for a in arrows if not any(e.dxf.handle in reserved for e in a.entities)]
        thin_lw_max = 13 if any(e.dxf.get('lineweight', -1) in (9, 13) for a in arrows for e in a.entities) else 18
        contour_lw_min = 18 if thin_lw_max <= 13 else 20
        thin_lines = [s for s in lines
                      if s.entity.dxf.handle not in reserved and s.entity.dxf.get('lineweight', -1) <= thin_lw_max]
        # Gather candidate contour arcs (faceted open polylines and true DXF ARCs).
        contour_arcs = []
        seen_curve = set()
        for ent, pts in curves:
            h = ent.dxf.handle
            if h in reserved or h in seen_curve or len(pts) < 4:
                continue
            lw = ent.dxf.get('lineweight', -1)
            if lw >= 0 and lw < contour_lw_min:
                continue
            seen_curve.add(h)
            contour_arcs.append((ent, pts))
        layers = ('PDF_', f'PDF{pnum}_')
        for ent in space.query('ARC'):
            h = ent.dxf.handle
            if h in reserved or h in seen_curve or not ent.dxf.layer.startswith(layers):
                continue
            lw = ent.dxf.get('lineweight', -1)
            if lw >= 0 and lw < contour_lw_min:
                continue
            trace = read_stroke(ent)
            pts = trace.points if trace and len(trace.points) >= 4 else _sample_arc_entity(ent)
            if pts:
                seen_curve.add(h)
                contour_arcs.append((ent, pts))

        if not candidates:
            candidates = _stroked_radius_labels(page, arrows, thin_lines, contour_arcs, ink, reserved)
        if not candidates:
            continue

        for label in candidates:
            l, b, r_, t = label.box
            # Case A: horizontal landing line below/beside label + diagonal leader from landing end.
            landings = [
                s for s in thin_lines
                if abs(s.ends[0].y - s.ends[1].y) < 0.15
                and min(s.ends[0].x, s.ends[1].x) <= r_ + 3.5
                and max(s.ends[0].x, s.ends[1].x) >= l - 3.5
                and b - 2.5 <= s.ends[0].y <= t + 2.5
                and s.vector.magnitude >= 2.0
            ]
            leader_chains = []
            for landing in landings:
                la, lb = landing.ends
                for seg in thin_lines:
                    if seg.entity.dxf.handle == landing.entity.dxf.handle:
                        continue
                    p0, p1 = seg.ends
                    d0 = min(p0.distance(la), p0.distance(lb))
                    d1 = min(p1.distance(la), p1.distance(lb))
                    if min(d0, d1) < 0.25 and seg.vector.magnitude >= 1.5:
                        near, far = (p0, p1) if d0 <= d1 else (p1, p0)
                        leader_chains.append(([landing.entity], seg, near, far))
            # Case B: direct radial leader starting near label box without horizontal landing.
            if not leader_chains:
                for seg in thin_lines:
                    if seg.vector.magnitude < 2.0:
                        continue
                    p0, p1 = seg.ends
                    for near, far in ((p0, p1), (p1, p0)):
                        if l - 2.5 <= near.x <= r_ + 2.5 and b - 2.5 <= near.y <= t + 2.5:
                            leader_chains.append(([], seg, near, far))

            best_match = None
            for landing_ents, leader_seg, near, far in leader_chains:
                ldir = (far - near).normalize()
                # Find radial arrow near `far` aligned with the leader.
                hit_arrows = [
                    a for a in arrows
                    if a.tip.distance(far) <= 3.5 and abs(a.direction.dot(ldir)) >= 0.92
                ]
                if not hit_arrows:
                    continue
                arrow = min(hit_arrows, key=lambda a: a.tip.distance(far))
                # Optional collinear thin radial segment extending past arrow toward center.
                ext_ents = [
                    s.entity for s in thin_lines
                    if s.entity.dxf.handle != leader_seg.entity.dxf.handle
                    and all(s.entity.dxf.handle != le.dxf.handle for le in landing_ents)
                    and abs(s.vector.normalize().dot(ldir)) >= 0.98
                    and abs((s.ends[0] - near).det(ldir)) <= 0.15
                    and min(s.ends[0].distance(far), s.ends[1].distance(far)) <= 5.0
                ]
                for arc_ent, arc_pts in contour_arcs:
                    ah = arc_ent.dxf.handle
                    if ah in claimed_arcs:
                        continue
                    if _dist_point_to_polyline(arrow.tip, arc_pts) > 0.35:
                        continue
                    fit = fit_circle_kasa(arc_pts)
                    if fit is None:
                        continue
                    center, rad, err = fit
                    if rad < 0.4 or err > max(0.06, 0.025 * rad):
                        continue
                    sweep = _arc_sweep_deg(arc_pts, center)
                    if not (15.0 <= sweep <= 165.0):
                        continue
                    dist_c = abs((center - near).det(ldir))
                    if dist_c > max(0.35, 0.12 * rad):
                        continue
                    score = (dist_c + err, _dist_point_to_polyline(arrow.tip, arc_pts))
                    if best_match is None or score < best_match[0]:
                        best_match = (score, landing_ents, leader_seg, ext_ents, near, far, arrow, arc_ent, arc_pts, center, rad)

            if best_match is None:
                continue
            _, landing_ents, leader_seg, ext_ents, near, far, arrow, arc_ent, arc_pts, center, rad = best_match
            claimed_arcs.add(arc_ent.dxf.handle)
            # Deduplicate annotation strokes (never include the fillet contour itself!).
            a_strokes = arrow_strokes(arrow, ink)
            stroke_map = {}
            for e in (*label.entities, *landing_ents, leader_seg.entity, *ext_ents, *a_strokes):
                if e.dxf.handle != arc_ent.dxf.handle:
                    stroke_map[e.dxf.handle] = e
            offset = page['x']
            row_review = None
            if review is not None:
                row_review = dict(
                    page=pnum, kind='radius',
                    pointMm=[label.center.x - offset, label.center.y],
                    sourceText=label.text,
                    labelBoxMm=[l - offset, b, r_ - offset, t],
                    status='pending', reason='unmatchedGeometry',
                )
                review.append(row_review)
            marks.append(RadiusMark(
                page=pnum, label=label, center=center, fitted_radius=rad,
                arc_points=list(arc_pts), arc_handle=arc_ent.dxf.handle,
                arrow_tip=arrow.tip, arrow_vertices=arrow.vertices,
                arrow_size=arrow.length, leader_near=near, leader_far=far,
                strokes=list(stroke_map.values()), review=row_review,
            ))
    return marks


def _index_poly_raw_points(vertices):
    by_handle = {}
    for (h, idx), vr in vertices.items():
        by_handle.setdefault(h, []).append((idx, Vec2(vr['ax'] + vr['vx'], vr['ay'] + vr['vy'])))
    return {h: [pt for _, pt in sorted(items)] for h, items in by_handle.items()}


def _match_arc_handle(mark_pts, section, poly_pts, claimed_handles):
    """Find the open PARAM_OUTLINE polyline in `section` matching `mark_pts`."""
    n = len(mark_pts)
    for h in section.get('handles', ()):
        if h in claimed_handles:
            continue
        pts = poly_pts.get(h)
        if not pts or len(pts) != n:
            continue
        if max(a.distance(b) for a, b in zip(pts, mark_pts)) <= 0.08:
            return h, False
        if max(a.distance(b) for a, b in zip(reversed(pts), mark_pts)) <= 0.08:
            return h, True
    return None, False


def _chain_continuation_arcs(chain_handles, chain_pts, center, radius, handles_pool, poly_pts, claimed_handles):
    """Extend a split fillet arc along collinear circular continuation polylines on the same page."""
    # Determine angular direction of current chain (+1 CCW, -1 CW).
    va0 = chain_pts[0] - center
    va1 = chain_pts[1] - center
    chain_sign = 1 if va0.det(va1) >= 0 else -1
    changed = True
    while changed:
        changed = False
        cur_sweep = _arc_sweep_deg(chain_pts, center)
        chain_set = {h for h, _ in chain_handles}
        for h in handles_pool:
            if h in claimed_handles or h in chain_set:
                continue
            pts = poly_pts.get(h)
            if not pts or len(pts) < 3:
                continue
            if any(abs(p.distance(center) - radius) > 0.09 for p in pts):
                continue
            # Check connection to chain_pts[-1] (append) or chain_pts[0] (prepend).
            cand = None
            if pts[0].distance(chain_pts[-1]) <= 0.06:
                cand = ('append', pts, False)
            elif pts[-1].distance(chain_pts[-1]) <= 0.06:
                cand = ('append', list(reversed(pts)), True)
            elif pts[-1].distance(chain_pts[0]) <= 0.06:
                cand = ('prepend', pts, False)
            elif pts[0].distance(chain_pts[0]) <= 0.06:
                cand = ('prepend', list(reversed(pts)), True)
            if cand is None:
                continue
            mode, ordered, is_rev = cand
            merged = (chain_pts + ordered[1:]) if mode == 'append' else (ordered[:-1] + chain_pts)
            new_sweep = _arc_sweep_deg(merged, center)
            if new_sweep <= cur_sweep + 1.0 or new_sweep > 160.0:
                continue
            # Verify same angular orientation
            vb0 = ordered[0] - center
            vb1 = ordered[1] - center
            if (1 if vb0.det(vb1) >= 0 else -1) != chain_sign:
                continue
            if mode == 'append':
                chain_handles.append((h, is_rev))
                chain_pts = merged
            else:
                chain_handles.insert(0, (h, is_rev))
                chain_pts = merged
            changed = True
            break
    return chain_handles, chain_pts


def _find_tangent_wall(end_pt, u_end, chain_set, handles_pool, poly_pts):
    """Find the longest adjacent PARAM_OUTLINE edge tangent to the fillet at `end_pt`."""
    best = None
    for h in handles_pool:
        if h in chain_set:
            continue
        pts = poly_pts.get(h)
        if not pts or len(pts) < 2:
            continue
        for idx in (0, len(pts) - 1):
            if pts[idx].distance(end_pt) > 0.06:
                continue
            nbr = 1 if idx == 0 else len(pts) - 2
            vec = pts[nbr] - pts[idx]
            length = vec.magnitude
            if length < 0.25:
                continue
            wdir = vec / length
            # Must be nearly tangent to the circle (perpendicular to radial vector u_end).
            if abs(wdir.dot(u_end)) > 0.14:
                continue
            if best is None or length > best[0]:
                best = (length, h, idx, nbr, wdir)
    return best


def _eval_angle_model(model, vertices, env):
    def _ref_vec(ref):
        if isinstance(ref, (list, tuple)) and len(ref) == 3 and isinstance(ref[0], str):
            h, i, j = ref
            p0 = _eval_sheet_pt(_vertex_sheet_expr(vertices[(h, i)]), env)
            p1 = _eval_sheet_pt(_vertex_sheet_expr(vertices[(h, j)]), env)
            return p1 - p0
        (h0, i0), (h1, i1) = ref
        p0 = _eval_sheet_pt(_vertex_sheet_expr(vertices[(h0, i0)]), env)
        p1 = _eval_sheet_pt(_vertex_sheet_expr(vertices[(h1, i1)]), env)
        return p1 - p0

    if 'vertexRefs' in model:
        vecs = [_ref_vec(ref) for ref in model['vertexRefs']]
        if 'fixedRefDir' in model:
            vecs.append(Vec2(model['fixedRefDir']))
        a, b = vecs[:2]
    else:
        return None
    if a.magnitude < 1e-6 or b.magnitude < 1e-6:
        return None
    ang = angle_between(a, b)
    target = env[model['parameter']]
    return min(ang, 180.0 - ang) if target <= 90.0 else max(ang, 180.0 - ang)


def _live_tangent_expr(wdir, wh, w_idx, w_nbr, angle_models, builder, vertices):
    """Return exact (tx_expr, ty_expr) along wall direction `wdir` (tracking live angle if angle-controlled)."""
    # Snap pure orthogonal directions to exact constants so orthogonal coordinates stay untouched.
    if abs(wdir.x) < 1e-4:
        return (None, 1.0 if wdir.y > 0 else -1.0), Vec2(0.0, 1.0 if wdir.y > 0 else -1.0)
    if abs(wdir.y) < 1e-4:
        return (1.0 if wdir.x > 0 else -1.0, None), Vec2(1.0 if wdir.x > 0 else -1.0, 0.0)

    # Check if `(wh, w_idx, w_nbr)` belongs to a bound angleModel.
    p_a = Vec2(vertices[(wh, w_idx)]['ax'] + vertices[(wh, w_idx)]['vx'],
               vertices[(wh, w_idx)]['ay'] + vertices[(wh, w_idx)]['vy'])
    p_b = Vec2(vertices[(wh, w_nbr)]['ax'] + vertices[(wh, w_nbr)]['vx'],
               vertices[(wh, w_nbr)]['ay'] + vertices[(wh, w_nbr)]['vy'])
    for model in angle_models:
        if 'vertexRefs' not in model:
            continue
        slope_ref = model['vertexRefs'][0]
        matched = False
        if isinstance(slope_ref, (list, tuple)) and len(slope_ref) == 3 and isinstance(slope_ref[0], str):
            mh, mi, mj = slope_ref
            if mh == wh and {mi, mj} == {w_idx, w_nbr}:
                matched = True
            else:
                q0 = Vec2(vertices[(mh, mi)]['ax'] + vertices[(mh, mi)]['vx'],
                          vertices[(mh, mi)]['ay'] + vertices[(mh, mi)]['vy'])
                q1 = Vec2(vertices[(mh, mj)]['ax'] + vertices[(mh, mj)]['vx'],
                          vertices[(mh, mj)]['ay'] + vertices[(mh, mj)]['vy'])
                if (q0.distance(p_a) < 0.06 or q1.distance(p_a) < 0.06) and abs((q1 - q0).normalize().dot(wdir)) > 0.995:
                    matched = True
        else:
            (mh0, mi0), (mh1, mi1) = slope_ref
            q0 = Vec2(vertices[(mh0, mi0)]['ax'] + vertices[(mh0, mi0)]['vx'],
                      vertices[(mh0, mi0)]['ay'] + vertices[(mh0, mi0)]['vy'])
            q1 = Vec2(vertices[(mh1, mi1)]['ax'] + vertices[(mh1, mi1)]['vx'],
                      vertices[(mh1, mi1)]['ay'] + vertices[(mh1, mi1)]['vy'])
            if (q0.distance(p_a) < 0.06 or q1.distance(p_a) < 0.06) and abs((q1 - q0).normalize().dot(wdir)) > 0.995:
                matched = True
        if not matched:
            continue

        ang_name = model['parameter']
        # Evaluate the wall vector at nominal and at ang_name + 1.0 deg to infer exact orientation.
        ea = _vertex_sheet_expr(vertices[(wh, w_idx)])
        eb = _vertex_sheet_expr(vertices[(wh, w_nbr)])
        v0 = _eval_sheet_pt(eb, builder.env) - _eval_sheet_pt(ea, builder.env)
        if v0.magnitude < 1e-6:
            continue
        theta0 = math.degrees(math.atan2(v0.y, v0.x))
        # Find independent edit key (nom_var if tolerance, else ang_name)
        tol_rec = builder.tol_vars.get(ang_name)
        edit_key = (
            tol_rec['nom_var'] if tol_rec and tol_rec.get('nom_var')
            else tol_rec['max_var'] if tol_rec and tol_rec.get('max_var')
            else ang_name
        )
        env1 = {**builder.env, edit_key: builder.env[edit_key] + 1.0}
        for vrow in builder.vars_list:
            if vrow.get('expr'):
                env1[vrow['name']] = eval_expr(vrow['expr'], env1)
        v1 = _eval_sheet_pt(eb, env1) - _eval_sheet_pt(ea, env1)
        if v1.magnitude < 1e-6:
            continue
        theta1 = math.degrees(math.atan2(v1.y, v1.x))
        d_theta = math.remainder(theta1 - theta0, 360.0)
        a0 = builder.env[ang_name]
        if abs(d_theta - 1.0) < 0.08:
            c0 = round(theta0 - a0)
            theta_expr = f'{ang_name}' if c0 == 0 else f'({c0:g})+({ang_name})'
        elif abs(d_theta + 1.0) < 0.08:
            c0 = round(theta0 + a0)
            theta_expr = f'-({ang_name})' if c0 == 0 else f'({c0:g})-({ang_name})'
        else:
            continue
        check_deg = eval_expr(theta_expr, builder.env)
        if abs(math.remainder(check_deg - theta0, 360.0)) < 0.5:
            u_exact = Vec2.from_deg_angle(check_deg)
            return (f'cos({theta_expr})', f'sin({theta_expr})'), u_exact

    return (wdir.x, wdir.y), wdir


def _add_coord_delta(vrow, ax, delta_expr):
    """Add `delta_expr` to vertex row coordinate `ax`, returning True if AST stays compact."""
    if not delta_expr:
        return True
    base = vrow['f' + ax] if vrow.get('f' + ax) else f"{vrow['v' + ax]:.10g}"
    combined = simplify_expr(f'({base})+({delta_expr})')
    if len(list(ast.walk(ast.parse(combined, mode='eval')))) > 480:
        return False
    vrow['f' + ax] = combined
    return True


def _scaled_shift_expr(coeff, scale, name, r_nom, live_comp):
    """Build compact displacement expression `(coeff*scale)*(name - r_nom)*live_comp`."""
    if live_comp is None:
        return None
    if isinstance(live_comp, (int, float)):
        k = coeff * scale * float(live_comp)
        if abs(k) < 1e-7:
            return None
        return f'({k:.10g})*(({name})-({r_nom:.10g}))'
    k = coeff * scale
    if abs(k) < 1e-7:
        return None
    return f'({k:.10g})*(({name})-({r_nom:.10g}))*({live_comp})'


def bind_radius_dimensions(builder, pages, radius_marks, coverage, mutations, angle_models=(),
                           existing_callouts=(), witnessed_fills=None):
    """Bind discovered fillet radii with tangent-preserving vertex kinematics and native RadialDimension."""
    if not radius_marks:
        return [], []
    vertices = {(r['handle'], r['edge'] + r['endpoint']): r for r in builder.bind_vertices if not r.get('dimensionGuide')}
    poly_pts = _index_poly_raw_points(vertices)
    sections = [row for row in coverage.get('discovered', ()) if row.get('kind') == 'section']
    view_scales = {}
    for row in existing_callouts:
        if row.get('kind') != 'angle' and row.get('view') and row.get('scale'):
            view_scales.setdefault(row['view'], float(row['scale']))
    design_names = set(coverage.get('sourceDesignNames', ()))
    used_counter = len(design_names)
    claimed_handles = set()
    callouts = []
    models = []

    for mark in radius_marks:
        if mark.label.reference:
            continue
        # Locate section containing this fillet.
        xs = [p.x for p in mark.arc_points]
        ys = [p.y for p in mark.arc_points]
        section = None
        for row in sections:
            if row['page'] != mark.page:
                continue
            l, b, r_, t = row['boundsMm']
            if min(xs) >= l - 2.0 and max(xs) <= r_ + 2.0 and min(ys) >= b - 2.0 and max(ys) <= t + 2.0:
                section = row
                break
        if section is None:
            continue
        page_info = pages[mark.page - 1]
        sb = section['boundsMm']
        lb = mark.label.box
        union_box = (min(sb[0], lb[0]), min(sb[1], lb[1]), max(sb[2], lb[2]), max(sb[3], lb[3]))
        scale, scale_note = resolve_scale(page_info, sb)
        if not scale_note:
            scale, scale_note = resolve_scale(page_info, union_box)
        if not scale_note and section.get('scaleNote'):
            scale, scale_note = float(section.get('scale') or 1.0), section.get('scaleNote')
        if not scale_note and section['view'] in view_scales:
            scale, scale_note = view_scales[section['view']], 'verifiedViewScale'
        if not scale_note:
            ox = page_info['x']
            nearby = [
                n for n in page_info.get('scaleNotes', ())
                if n.get('scale') and not n.get('sheet')
                and sb[0] - ox - 35 <= n['x'] <= sb[2] - ox + 35
                and sb[1] - 75 <= n['y'] <= sb[3] + 20
                and abs(mark.fitted_radius - mark.label.value * n['scale']) <= max(0.08, 0.045 * mark.label.value * n['scale'])
            ]
            if len({n['scale'] for n in nearby}) == 1:
                scale, scale_note = nearby[0]['scale'], nearby[0]['text']
        if not scale_note:
            # Allow 1:1 unscaled drawings only when paper radius matches nominal directly.
            if abs(mark.fitted_radius - mark.label.value) > max(0.06, 0.04 * mark.label.value):
                if mark.review is not None:
                    mark.review['reason'] = 'uncertainScale'
                continue
        if abs(mark.fitted_radius / scale - mark.label.value) > max(0.08, 0.06 * mark.label.value):
            if mark.review is not None:
                mark.review['reason'] = 'unmatchedValue'
            continue

        h_base, rev_base = _match_arc_handle(mark.arc_points, section, poly_pts, claimed_handles)
        if h_base is None:
            continue
        page_handles = [
            h for row in sections if row['page'] == mark.page
            for h in row.get('handles', ())
        ]
        raw_base = poly_pts[h_base]
        ordered_pts = list(reversed(raw_base)) if rev_base else list(raw_base)
        chain_handles, chain_pts = _chain_continuation_arcs(
            [(h_base, rev_base)], ordered_pts, mark.center, mark.fitted_radius, page_handles, poly_pts, claimed_handles
        )
        chain_set = {h for h, _ in chain_handles}
        fit = fit_circle_kasa(chain_pts)
        if fit is None:
            continue
        c0, r0, _ = fit

        # Find adjacent tangent wall directions at both ends of the fillet chain.
        p_start, p_end = chain_pts[0], chain_pts[-1]
        u_start = (p_start - c0).normalize()
        u_end = (p_end - c0).normalize()
        wall0 = _find_tangent_wall(p_start, u_start, chain_set, page_handles, poly_pts)
        wall1 = _find_tangent_wall(p_end, u_end, chain_set, page_handles, poly_pts)

        if wall0 is not None:
            _, wh0, wi0, wn0, wdir0 = wall0
            t0_live, t0 = _live_tangent_expr(wdir0, wh0, wi0, wn0, angle_models, builder, vertices)
            n0 = Vec2(-t0.y, t0.x)
            if n0.dot(-u_start) < 0:
                n0 = -n0
        else:
            n0 = -u_start
            t0 = Vec2(-n0.y, n0.x)
            t0_live = (t0.x, t0.y)

        if wall1 is not None:
            _, wh1, wi1, wn1, wdir1 = wall1
            t1_live, t1 = _live_tangent_expr(wdir1, wh1, wi1, wn1, angle_models, builder, vertices)
            n1 = Vec2(-t1.y, t1.x)
            if n1.dot(-u_end) < 0:
                n1 = -n1
        else:
            n1 = -u_end
            t1 = Vec2(-n1.y, n1.x)
            t1_live = (t1.x, t1.y)

        b_raw = n0 + n1
        if b_raw.magnitude < 0.15:
            continue
        bisector = b_raw.normalize()
        cos_half = n0.dot(bisector)
        if cos_half < 0.25:
            continue
        dc = bisector / cos_half
        s0 = (dc - n0).dot(t0)
        s1 = (dc - n1).dot(t1)

        # Compute solved nominal circle center from current fillet vertices BEFORE adding R.
        cur_shifts = []
        for h, _ in chain_handles:
            for idx in range(len(poly_pts[h])):
                vr = vertices[(h, idx)]
                raw_p = Vec2(vr['ax'] + vr['vx'], vr['ay'] + vr['vy'])
                cur_p = _eval_sheet_pt(_vertex_sheet_expr(vr), builder.env)
                cur_shifts.append(cur_p - raw_p)
        avg_shift = Vec2(sum(s.x for s in cur_shifts) / len(cur_shifts),
                         sum(s.y for s in cur_shifts) / len(cur_shifts))
        c_nom = c0 + avg_shift

        # Snapshot state for atomic rollback if any geometric check fails.
        used_counter += 1
        name = f'P{mark.page}_Radius{used_counter}'
        snap_names = {v['name'] for v in builder.vars_list}
        snap_tol_state = builder._has_tol_state
        step = round(min(0.05, max(0.01, 0.06 * mark.label.value)), 4)
        tolerance = new_control(builder, name, mark.label, mutations, step=step)
        r_nom = builder.env[name]

        # Collect all vertex rows to mutate: interior fillet points + endpoint clusters.
        touched_rows = {}
        ok = True

        def _snap_and_update(key, dx_expr, dy_expr):
            nonlocal ok
            vr = vertices[key]
            if key not in touched_rows:
                touched_rows[key] = (vr.get('fx'), vr.get('fy'))
            if not _add_coord_delta(vr, 'x', dx_expr) or not _add_coord_delta(vr, 'y', dy_expr):
                ok = False

        # 1. Endpoint clusters (fillet ends + coincident vertices on the same page).
        end_specs = [
            (p_start, _scaled_shift_expr(s0, scale, name, r_nom, t0_live[0]),
                      _scaled_shift_expr(s0, scale, name, r_nom, t0_live[1])),
            (p_end, _scaled_shift_expr(s1, scale, name, r_nom, t1_live[0]),
                    _scaled_shift_expr(s1, scale, name, r_nom, t1_live[1])),
        ]
        endpoint_keys = set()
        for end_pt, dx_e, dy_e in end_specs:
            for h in page_handles:
                pts = poly_pts.get(h, ())
                for idx, pt in enumerate(pts):
                    if pt.distance(end_pt) <= 0.06 and (h, idx) not in endpoint_keys:
                        endpoint_keys.add((h, idx))
                        _snap_and_update((h, idx), dx_e, dy_e)

        # 2. Interior vertices of the fillet chain (including shared join points between chained pieces).
        for h, _ in chain_handles:
            pts = poly_pts[h]
            for idx, pt in enumerate(pts):
                if (h, idx) in endpoint_keys:
                    continue
                uk = (pt - c0).normalize()
                dv = dc + uk
                dx_e = _scaled_shift_expr(1.0, scale, name, r_nom, dv.x)
                dy_e = _scaled_shift_expr(1.0, scale, name, r_nom, dv.y)
                _snap_and_update((h, idx), dx_e, dy_e)

        # 3. Verify nominal, single-R trial, combined mutations, and Tol_State extremes.
        if ok:
            def _eval_env(overrides):
                env = {**builder.env, **overrides}
                for vrow in builder.vars_list:
                    if vrow.get('expr'):
                        env[vrow['name']] = eval_expr(vrow['expr'], env)
                return env

            trial_key = tolerance['deviations'][0] if tolerance.get('deviations') else (
                tolerance['limits'][0] if tolerance.get('limits') else name
            )
            test_envs = [builder.env, _eval_env({trial_key: mutations[trial_key]}), _eval_env(mutations)]
            if 'Tol_State' in builder.env:
                test_envs.extend([_eval_env({'Tol_State': 0.0}), _eval_env({'Tol_State': 1.0})])

            # Check adjacent tangent walls stay positive length and un-inverted on nominal + trial mutations.
            for wall in (wall0, wall1):
                if wall is None:
                    continue
                _, wh, wi, wn, _ = wall
                ea = _vertex_sheet_expr(vertices[(wh, wi)])
                eb = _vertex_sheet_expr(vertices[(wh, wn)])
                v_nom = _eval_sheet_pt(eb, builder.env) - _eval_sheet_pt(ea, builder.env)
                for env in test_envs[1:3]:
                    v_cur = _eval_sheet_pt(eb, env) - _eval_sheet_pt(ea, env)
                    if v_cur.magnitude < 0.05 or v_cur.dot(v_nom) <= 0:
                        ok = False
                        break
                if not ok:
                    break

            # Check every bound angleModel still matches its exact angle across all states.
            if ok and angle_models:
                for env in test_envs:
                    for model in angle_models:
                        measured = _eval_angle_model(model, vertices, env)
                        if measured is not None and abs(measured - env[model['parameter']]) > 0.01:
                            ok = False
                            break
                    if not ok:
                        break

        if not ok:
            # Roll back cleanly.
            for key, (old_fx, old_fy) in touched_rows.items():
                vertices[key]['fx'] = old_fx
                vertices[key]['fy'] = old_fy
            added = [v['name'] for v in builder.vars_list if v['name'] not in snap_names]
            for k in added:
                builder.env.pop(k, None)
                mutations.pop(k, None)
            builder.vars_list[:] = [v for v in builder.vars_list if v['name'] in snap_names]
            builder.tol_vars.pop(name, None)
            builder.metadata['tolerances'] = [r for r in builder.metadata['tolerances'] if r['name'] != name]
            builder._has_tol_state = snap_tol_state
            refresh_variables(builder)
            continue

        # Commit! Create invisible Defpoints measurement CIRCLE + native RadialDimension.
        claimed_handles.update(chain_set)
        design_names.add(name)
        cx_expr = f'({c_nom.x:.10g})+({dc.x * scale:.10g})*(({name})-({r_nom:.10g}))' if abs(dc.x) > 1e-6 else c_nom.x
        cy_expr = f'({c_nom.y:.10g})+({dc.y * scale:.10g})*(({name})-({r_nom:.10g}))' if abs(dc.y) > 1e-6 else c_nom.y
        l_sec, b_sec, _, _ = section['boundsMm']
        anchor = (min(l_sec, c_nom.x - r0, mark.label.box[0]) - 20.0,
                  min(b_sec, c_nom.y - r0, mark.label.box[1]) - 20.0)
        circle_h = builder.add_param_circle(
            (cx_expr, cy_expr), f'2*({scale:.12g})*({name})',
            0, 0, 1, anchor, layer='Defpoints', invisible=True, dimension_guide=True,
        )
        circle_ent = builder.doc.entitydb[circle_h]
        arrow_vec = mark.arrow_tip - c0
        arrow_deg = math.degrees(math.atan2(arrow_vec.y, arrow_vec.x))
        # Aim radial leader along original ray; when a long horizontal elbow carries the
        # label well outside a detail border (> 8 mm past the bend), place text at the label center.
        loc = mark.leader_near + avg_shift
        lbl_loc = mark.label.center + avg_shift
        text_loc = lbl_loc if (lbl_loc.distance(c_nom) > loc.distance(c_nom) + 6.0 and lbl_loc.distance(loc) > 8.0) else loc
        lb_l, lb_b, lb_r, lb_t = mark.label.box
        prefix = mark.label.markers + ' ' if mark.label.markers else ''
        dim_text = f'{prefix}<>' if not tolerance else '<>'
        if mark.label.limit_word and not tolerance:
            dim_text = f'{prefix}<> {mark.label.limit_word}'
        dim_h = builder.add_radial_dimension(
            'radius', circle_ent, (text_loc.x, text_loc.y), scale,
            angle=arrow_deg, text=dim_text,
            dimtxt=max(0.35, 0.61 * (lb_t - lb_b)),
            dimasz=mark.arrow_size,
            dimdec=mark.label.precision,
            dimtmove=1, dimcen=0,
            text_pos=(text_loc.x, text_loc.y),
            tol_param=name if tolerance else None,
            dimtdec=mark.label.tolerance_precision,
            tol_display='deviation' if mark.label.deviation else 'limits',
            nominal_deviation_prefix=prefix if mark.label.deviation else None,
            decimal_separator=',' if ',' in mark.label.text else '.',
        )
        if not tolerance:
            track_readout_precision(builder, dim_h, mark.label.precision, circle=circle_h)
        hidden = hide_source_strokes(
            builder, [e for e in mark.strokes if e.is_alive and not e.dxf.layer.startswith('PARAM_')]
        )
        row_out = dict(
            kind='radius', handle=dim_h, page=mark.page, view=section['view'],
            parameter=name, parameters=[name], directControl=name,
            scale=scale, precision=mark.label.precision, sourceText=mark.label.text,
            wholeDimension=True, projection=name, automatic=True,
            hiddenSourceHandles=hidden, adaptivePrecision=not tolerance,
            **tolerance,
        )
        if mark.label.limit_word:
            row_out['singleLimit'] = mark.label.limit_word.upper().rstrip('.')
        if witnessed_fills is not None:
            witnessed_fills.append((row_out, [mark.arrow_vertices]))
        if mark.review is not None:
            mark.review.update(
                status='candidate', reason='awaitingReload',
                dimensionHandle=dim_h, parameters=[name], view=section['view'],
            )
        callouts.append(row_out)
        models.append(dict(
            parameter=name, view=section['view'], circleHandle=circle_h,
            geometryHandles=sorted(chain_set), scale=scale,
        ))
    return callouts, models
