"""Intra-view kinematic chain propagation and secondary feature attachment.

Ensures that lengthening a segment or editing a diameter pushes unclaimed
downstream stations, attached chamfers/fillets/grooves, and contained sub-features
(oil holes, slots, inner contours) cleanly without violating any bound dimensions.
"""
from collections import defaultdict, deque
import math
import re

from ezdxf.math import Vec2

from dimension_controls import (
    IDENTIFIER,
    ordered_variables,
    refresh_variables,
    simplify_expr,
)
from engine.param_builder import eval_expr, fmt_num


def _active_design_controls(builder, coverage):
    callouts = coverage.get("sourceCallouts", ())
    controls = set()
    for row in callouts:
        if row.get("referenceOnly"):
            continue
        direct = row.get("directControl")
        if direct:
            controls.add(direct)
        else:
            controls.update(row.get("parameters", ()))
    for name in coverage.get("sourceDesignNames", ()):
        controls.add(name)
    for name, rec in builder.tol_vars.items():
        controls.add(name)
        for field in ("nom_var", "es_var", "ei_var", "max_var", "min_var"):
            if rec.get(field):
                controls.add(rec[field])
    if "Tol_State" in builder.env:
        controls.add("Tol_State")
    return controls


def _depends_on_any(var_name, target_set, rows_by_name, memo=None):
    if memo is None:
        memo = {}
    if var_name in memo:
        return memo[var_name]
    if var_name in target_set:
        memo[var_name] = True
        return True
    row = rows_by_name.get(var_name)
    if not row or not row.get("expr"):
        memo[var_name] = False
        return False
    memo[var_name] = False
    for dep in IDENTIFIER.findall(row["expr"]):
        if dep in rows_by_name and _depends_on_any(dep, target_set, rows_by_name, memo):
            memo[var_name] = True
            return True
    return False


def _expr_depends_on_any(expr, target_set, rows_by_name):
    if not expr:
        return False
    memo = {}
    for dep in IDENTIFIER.findall(str(expr)):
        if dep in target_set or (dep in rows_by_name and _depends_on_any(dep, target_set, rows_by_name, memo)):
            return True
    return False


def _probe_env(builder, design_controls):
    """Build a deterministic small-perturbation environment over editable design inputs."""
    env = dict(builder.env)
    idx = 0
    for row in builder.vars_list:
        name = row["name"]
        if row.get("expr"):
            continue
        if name in design_controls and name != "Tol_State":
            idx += 1
            step = 0.037 + 0.007 * (idx % 11)
            env[name] = row["value"] + step * (1.0 if idx % 2 else -1.0)
    for row in builder.vars_list:
        if row.get("expr"):
            env[row["name"]] = eval_expr(row["expr"], env)
    return env


def _verify_view_invariants(builder, view_callouts, view_angles, vertices_by_ref, design_controls):
    """Verify DAG acyclicity, zero nominal shift, and exact preservation of bound callouts."""
    try:
        ordered = ordered_variables(builder.vars_list)
    except ValueError:
        return False
    nom = {}
    for row in ordered:
        name = row["name"]
        if row.get("expr"):
            try:
                val = eval_expr(row["expr"], nom)
            except (ValueError, ZeroDivisionError, OverflowError):
                return False
            if not math.isfinite(val):
                return False
            nom[name] = val
        else:
            nom[name] = row["value"]
    for name, orig in builder.env.items():
        if name in nom and abs(nom[name] - orig) > 1e-5:
            return False

    probe = dict(nom)
    idx = 0
    for row in ordered:
        name = row["name"]
        if row.get("expr"):
            continue
        if name in design_controls and name != "Tol_State":
            idx += 1
            step = 0.031 + 0.005 * (idx % 9)
            probe[name] = nom[name] + step * (1.0 if idx % 2 else -1.0)
    for row in ordered:
        if row.get("expr"):
            try:
                val = eval_expr(row["expr"], probe)
            except (ValueError, ZeroDivisionError, OverflowError):
                return False
            if not math.isfinite(val):
                return False
            probe[row["name"]] = val

    for c in view_callouts:
        if c.get("referenceOnly") or c.get("kind") in ("angle", "radius"):
            continue
        proj = c.get("projection")
        direct = c.get("directControl")
        if not proj or not direct or direct not in probe:
            continue
        try:
            p_nom = eval_expr(proj, nom)
            p_probe = eval_expr(proj, probe)
        except (ValueError, ZeroDivisionError, OverflowError):
            return False
        if abs(p_nom - nom[direct]) > 1e-3 or abs((p_probe - p_nom) - (probe[direct] - nom[direct])) > 1e-4:
            return False

    # Guard against tolerance-state inversion of positive reference dimensions in this view.
    ref_callouts = [
        c for c in view_callouts
        if c.get("referenceOnly") and c.get("projection") and c.get("kind") not in ("angle", "radius")
    ]
    if ref_callouts and "Tol_State" in nom:
        for ts in (0.0, 1.0):
            env_ts = dict(nom)
            env_ts["Tol_State"] = ts
            for row in ordered:
                if row.get("expr"):
                    try:
                        val = eval_expr(row["expr"], env_ts)
                    except (ValueError, ZeroDivisionError, OverflowError):
                        return False
                    if not math.isfinite(val):
                        return False
                    env_ts[row["name"]] = val
            for c in ref_callouts:
                proj = c["projection"]
                try:
                    p_nom = eval_expr(proj, nom)
                    p_ts = eval_expr(proj, env_ts)
                except (ValueError, ZeroDivisionError, OverflowError):
                    return False
                if p_nom > 1e-3 and p_ts <= 1e-3:
                    return False

    for model in view_angles:
        refs = model.get("vertexRefs")
        param = model.get("parameter")
        if not refs or len(refs) != 2 or not param or param not in probe:
            continue
        vecs = []
        ok = True
        for seg in refs:
            if isinstance(seg, (list, tuple)) and len(seg) == 3 and isinstance(seg[0], str):
                h, i, j = seg
                va = vertices_by_ref.get((h, i))
                vb = vertices_by_ref.get((h, j))
                if not va or not vb:
                    ok = False
                    break
                pa = Vec2(
                    va["ax"] + (eval_expr(va["fx"], probe) if va.get("fx") else va["vx"]),
                    va["ay"] + (eval_expr(va["fy"], probe) if va.get("fy") else va["vy"]),
                )
                pb = Vec2(
                    vb["ax"] + (eval_expr(vb["fx"], probe) if vb.get("fx") else vb["vx"]),
                    vb["ay"] + (eval_expr(vb["fy"], probe) if vb.get("fy") else vb["vy"]),
                )
                d = pb - pa
                if d.magnitude < 1e-4:
                    return False
                vecs.append(d)
            else:
                ok = False
                break
        if ok and len(vecs) == 2:
            a, b = vecs
            ang = math.degrees(math.atan2(abs(a.det(b)), a.dot(b)))
            target = probe[param]
            if min(abs(ang - target), abs((180.0 - ang) - target)) > 0.08:
                return False
    return True


def _section_topology(builder, row, station_vars_u, station_vars_v, radius_handles):
    """Build station-to-station direct edge adjacency and arc/fillet clusters."""
    u = Vec2(row["axis"])
    n = u.orthogonal()
    scale = row.get("scale", 1.0) or 1.0
    box = row["boundsMm"]
    pts_all = []
    for h in row.get("handles", ()):
        ent = builder.doc.entitydb.get(h)
        if not ent:
            continue
        if ent.dxftype() == "LWPOLYLINE":
            pts_all.extend(Vec2(p) for p in ent.get_points("xy"))
        elif ent.dxftype() == "LINE":
            pts_all.extend((Vec2(ent.dxf.start), Vec2(ent.dxf.end)))
    if not pts_all:
        return {}, {}, set(), 0.0, 0.0
    base_u = min(p.dot(u) for p in pts_all)
    base_v = min(p.dot(n) for p in pts_all)

    u_knots = [(0.0, None)] + [(builder.env[nm] * scale, nm) for nm in station_vars_u]
    v_knots = [(0.0, None)] + [(builder.env[nm] * scale, nm) for nm in station_vars_v]

    def snap(val, knots):
        best = min(knots, key=lambda item: abs(item[0] - val))
        return best[1] if abs(best[0] - val) <= 0.04 else "__none__"

    u_adj = defaultdict(list)
    v_adj = defaultdict(list)
    fillet_u_groups = []
    fillet_v_groups = []
    protected_stations = set()

    for h in row.get("handles", ()):
        ent = builder.doc.entitydb.get(h)
        if not ent:
            continue
        if ent.dxftype() == "LWPOLYLINE":
            raw_pts = list(ent.get_points("xyb"))
            pts = [Vec2(p[0], p[1]) for p in raw_pts]
            bulges = [p[2] for p in raw_pts]
            cnt = len(pts)
            edge_count = cnt if ent.closed else cnt - 1
            for i in range(edge_count):
                j = (i + 1) % cnt
                pa, pb = pts[i], pts[j]
                length = pa.distance(pb)
                if length < 1e-4:
                    continue
                ua = snap(pa.dot(u) - base_u, u_knots)
                ub = snap(pb.dot(u) - base_u, u_knots)
                va = snap(pa.dot(n) - base_v, v_knots)
                vb = snap(pb.dot(n) - base_v, v_knots)
                is_arc = abs(bulges[i]) > 1e-6 or h in radius_handles
                is_sloped = min(abs((pb - pa).dot(u)), abs((pb - pa).dot(n))) > 0.05
                if ua != "__none__" and ub != "__none__" and ua != ub:
                    u_adj[ua].append((ub, length, is_sloped, is_arc))
                    u_adj[ub].append((ua, length, is_sloped, is_arc))
                    if is_arc:
                        fillet_u_groups.append((ua, ub))
                if va != "__none__" and vb != "__none__" and va != vb:
                    v_adj[va].append((vb, length, is_sloped, is_arc))
                    v_adj[vb].append((va, length, is_sloped, is_arc))
                    if is_arc:
                        fillet_v_groups.append((va, vb))
                if h in radius_handles:
                    for st in (ua, ub, va, vb):
                        if st and st != "__none__":
                            protected_stations.add(st)
        elif ent.dxftype() == "LINE":
            pa, pb = Vec2(ent.dxf.start), Vec2(ent.dxf.end)
            length = pa.distance(pb)
            if length < 1e-4:
                continue
            ua = snap(pa.dot(u) - base_u, u_knots)
            ub = snap(pb.dot(u) - base_u, u_knots)
            va = snap(pa.dot(n) - base_v, v_knots)
            vb = snap(pb.dot(n) - base_v, v_knots)
            is_sloped = min(abs((pb - pa).dot(u)), abs((pb - pa).dot(n))) > 0.05
            if ua != "__none__" and ub != "__none__" and ua != ub:
                u_adj[ua].append((ub, length, is_sloped, False))
                u_adj[ub].append((ua, length, is_sloped, False))
            if va != "__none__" and vb != "__none__" and va != vb:
                v_adj[va].append((vb, length, is_sloped, False))
                v_adj[vb].append((va, length, is_sloped, False))

    return u_adj, v_adj, protected_stations, base_u, base_v


def propagate_section_stations(builder, coverage, mutations):
    """Propagate unclaimed axial/radial stations in driven section and stepped views.

    Returns a list of linkage records describing every propagated station chain.
    """
    design_controls = _active_design_controls(builder, coverage)
    rows_by_name = {row["name"]: row for row in builder.vars_list}
    callouts = coverage.get("sourceCallouts", ())
    angle_models = coverage.get("angleModels", ())
    radius_handles = {
        h
        for rm in coverage.get("radiusModels", ())
        for h in (rm.get("handles") or ([rm.get("handle")] if rm.get("handle") else ()))
    }
    vertices_by_ref = {
        (r["handle"], r["edge"] + r["endpoint"]): r
        for r in builder.bind_vertices
        if not r.get("dimensionGuide")
    }

    # Build reverse dependency map: which variables reference station X in their expr?
    def dependents_of(var_name):
        return [
            r["name"]
            for r in builder.vars_list
            if r.get("expr") and re.search(r"\b" + re.escape(var_name) + r"\b", r["expr"])
        ]

    links = []
    propagated_total = 0

    for row in coverage.get("discovered", ()):
        if row.get("kind") != "section":
            continue
        view = row["view"]
        page = row["page"]
        scale = row.get("scale", 1.0) or 1.0
        u = Vec2(row["axis"])
        n = u.orthogonal()
        view_callouts = [c for c in callouts if c.get("view") == view and c.get("page") == page]
        if not view_callouts:
            continue
        view_angles = [
            m for m in angle_models
            if m.get("view") == view or m.get("parameter") in {c.get("parameter") for c in view_callouts}
        ]
        params = row.get("parameters", {})
        u_vars = sorted(
            [nm for nm, role in params.items() if role == "剖面纵向站位" and nm in rows_by_name],
            key=lambda nm: builder.env[nm],
        )
        v_vars = sorted(
            [nm for nm, role in params.items() if role in ("剖面横向站位", "剖面推导站位") and nm in rows_by_name],
            key=lambda nm: builder.env[nm],
        )
        if not u_vars and not v_vars:
            continue

        u_adj, v_adj, protected_stations, base_u, base_v = _section_topology(
            builder, row, u_vars, v_vars, radius_handles
        )

        # Determine centerline for symmetric shaft radial guard
        dia_centers = [
            c["axisCenterMm"]
            for c in view_callouts
            if c.get("diameter") and c.get("axisCenterMm") is not None
        ]
        # Axis of diameter callouts: if horizontal shaft (|u.x| > 0.9), diameters are vertical (axis == 1) -> n is Y
        centerline_v = None
        if dia_centers:
            dia_centers.sort()
            med_c = dia_centers[len(dia_centers) // 2]
            if abs(n.y) > 0.95:
                centerline_v = (med_c * (1.0 if n.y > 0 else -1.0) - base_v) / scale
            elif abs(n.x) > 0.95:
                centerline_v = (med_c * (1.0 if n.x > 0 else -1.0) - base_v) / scale

        def is_live_driven(nm):
            r = rows_by_name.get(nm)
            if not r:
                return False
            if nm in design_controls:
                return True
            return bool(r.get("expr")) and _depends_on_any(nm, design_controls, rows_by_name)

        def try_attach(free_var, anchor_var, kind, reason):
            nonlocal propagated_total
            r_free = rows_by_name[free_var]
            if r_free.get("expr") or free_var in design_controls:
                return False
            delta = builder.env[free_var] - builder.env[anchor_var]
            expr = simplify_expr(f"({anchor_var})+({delta:.12g})")
            old_row = dict(r_free)
            old_mut = mutations.get(free_var)
            r_free["expr"] = expr
            if not _verify_view_invariants(builder, view_callouts, view_angles, vertices_by_ref, design_controls):
                r_free.clear()
                r_free.update(old_row)
                return False
            mutations.pop(free_var, None)
            refresh_variables(builder)
            propagated_total += 1
            links.append(dict(
                kind=kind,
                page=page,
                sourceView=view,
                targetView=view,
                sourceVar=anchor_var,
                targetVar=free_var,
                delta=round(delta, 6),
                reason=reason,
            ))
            return True

        # --- Pass 1: Longitudinal (U) propagation ---
        driven_u = {nm for nm in u_vars if is_live_driven(nm)}
        if driven_u:
            u_span = max(builder.env[u_vars[-1]], 1.0)
            # 1a. Wavefront topological attachment for short chamfers/grooves/steps directly connected to a driven face
            changed = True
            while changed:
                changed = False
                for nm in u_vars:
                    if nm in driven_u or rows_by_name[nm].get("expr") or nm in design_controls or nm in protected_stations:
                        continue
                    # Direct edges to already driven/propagated stations (prefer sloped chamfer/fillet edges first)
                    nbrs = [
                        (0 if (sloped or arc) else 1, abs(builder.env[nm] - builder.env[nb]), length, nb)
                        for nb, length, sloped, arc in u_adj.get(nm, ())
                        if nb and nb in driven_u and abs(builder.env[nm] - builder.env[nb]) <= max(6.0, 0.12 * u_span)
                    ]
                    if not nbrs:
                        continue
                    nbrs.sort()
                    anchor = nbrs[0][3]
                    if try_attach(nm, anchor, "axial_feature_attachment", "特征边刚性附着"):
                        driven_u.add(nm)
                        changed = True

            # 1b. Chain-root & downstream push propagation for remaining unclaimed U stations
            ordered_driven = [nm for nm in u_vars if nm in driven_u]
            protected_u_vals = [builder.env[p] for p in u_vars if p in protected_stations]
            min_u = builder.env[u_vars[0]] if u_vars else 0.0

            def _crosses_protected(v1, v2):
                lo_v, hi_v = (v1, v2) if v1 <= v2 else (v2, v1)
                return any(lo_v + 1e-5 < pv < hi_v - 1e-5 for pv in protected_u_vals)

            for nm in u_vars:
                if nm in driven_u or rows_by_name[nm].get("expr") or nm in design_controls or nm in protected_stations:
                    continue
                val = builder.env[nm]
                left_cands = [d for d in ordered_driven if builder.env[d] < val - 1e-6 and not _crosses_protected(builder.env[d], val)]
                right_cands = [d for d in ordered_driven if builder.env[d] > val + 1e-6 and not _crosses_protected(val, builder.env[d])]
                deps = dependents_of(nm)
                has_downstream_dep = any(
                    d in rows_by_name and d in u_vars and builder.env[d] > val + 1e-6
                    for d in deps
                )
                anchor = None
                kind = "axial_chain"
                reason = ""
                if not right_cands and left_cands:
                    # Downstream tail: rigidly follows rightmost driven station
                    anchor = left_cands[-1]
                    reason = "下游端面刚性顺推"
                elif has_downstream_dep and left_cands:
                    # Unclaimed chain root between two segments: propagate from left driven shoulder
                    anchor = left_cands[-1]
                    reason = "分段尺寸链下游顺推"
                elif not left_cands and right_cands:
                    # Upstream head between left datum/first station and first driven station:
                    # attach to right driven face only if closer to it (chamfer/feature on that shoulder)
                    left_barrier = max([min_u, *(pv for pv in protected_u_vals if pv < val - 1e-6)])
                    d_left = max(0.0, val - left_barrier)
                    d_right = builder.env[right_cands[0]] - val
                    head_span = max(builder.env[right_cands[0]] - left_barrier, 1.0)
                    if d_right < d_left and d_right <= max(5.0, 0.28 * head_span):
                        anchor = right_cands[0]
                        kind = "axial_feature_attachment"
                        reason = "上游肩部特征附着"
                elif left_cands and right_cands:
                    # Interior unclaimed station: attach rigidly to closer driven shoulder
                    u_l = left_cands[-1]
                    u_r = right_cands[0]
                    d_l = val - builder.env[u_l]
                    d_r = builder.env[u_r] - val
                    if d_l <= d_r:
                        anchor = u_l
                        reason = "轴向邻近肩面跟随"
                    else:
                        anchor = u_r
                        reason = "轴向右侧肩面跟随"
                if anchor and try_attach(nm, anchor, kind, reason):
                    driven_u.add(nm)
                    ordered_driven = [x for x in u_vars if x in driven_u]

        # --- Pass 2: Transverse / Radial (V) topological chamfer/step attachment ---
        driven_v = {nm for nm in v_vars if is_live_driven(nm)}
        if driven_v:
            v_span = max(builder.env[v_vars[-1]], 1.0)
            changed = True
            while changed:
                changed = False
                for nm in v_vars:
                    if nm in driven_v or rows_by_name[nm].get("expr") or nm in design_controls or nm in protected_stations:
                        continue
                    val = builder.env[nm]
                    if centerline_v is not None and abs(val - centerline_v) <= 0.08:
                        continue
                    nbrs = []
                    for nb, length, sloped, arc in v_adj.get(nm, ()):
                        if not nb or nb not in driven_v:
                            continue
                        nb_val = builder.env[nb]
                        if centerline_v is not None:
                            # Never cross the shaft centerline when propagating diameters
                            if (val - centerline_v) * (nb_val - centerline_v) <= 0:
                                continue
                        diff = abs(val - nb_val)
                        if diff <= max(4.5, 0.22 * v_span):
                            nbrs.append((0 if (sloped or arc) else 1, diff, length, nb))
                    if not nbrs:
                        continue
                    nbrs.sort()
                    anchor = nbrs[0][3]
                    if try_attach(nm, anchor, "radial_feature_attachment", "径向倒角/台阶跟随外径"):
                        driven_v.add(nm)
                        changed = True

    # --- Pass 3: Stepped bound outlines (P*_F*_X1.. / Y1..) ---
    for item in coverage.get("bound", ()):
        steps = item.get("steps")
        if not steps:
            continue
        stem = next(iter(steps)).rsplit("_", 1)[0]
        view = item.get("view") or f"P{item['page']}"
        view_callouts = [
            c for c in callouts
            if c.get("page") == item["page"] and any(p in steps or p in item.get("parameters", {}) for p in c.get("parameters", ()))
        ]
        if not view_callouts:
            continue
        for axis_prefix, outer_suffix in (("X", "W"), ("Y", "H")):
            st_vars = sorted(
                [nm for nm in steps if nm.startswith(stem + "_" + axis_prefix) and nm in rows_by_name],
                key=lambda nm: builder.env[nm],
            )
            outer = stem + "_" + outer_suffix
            if outer in rows_by_name:
                st_vars.append(outer)
            driven = {
                nm for nm in st_vars
                if nm in design_controls or (rows_by_name[nm].get("expr") and _depends_on_any(nm, design_controls, rows_by_name))
            }
            if not driven:
                continue
            ordered_driven = [nm for nm in st_vars if nm in driven]
            for nm in st_vars:
                if nm in driven or rows_by_name[nm].get("expr") or nm in design_controls:
                    continue
                val = builder.env[nm]
                left_cands = [d for d in ordered_driven if builder.env[d] < val - 1e-6]
                right_cands = [d for d in ordered_driven if builder.env[d] > val + 1e-6]
                deps = dependents_of(nm)
                has_downstream_dep = any(
                    d in rows_by_name and d in st_vars and builder.env[d] > val + 1e-6
                    for d in deps
                )
                anchor = None
                if not right_cands and left_cands:
                    anchor = left_cands[-1]
                elif has_downstream_dep and left_cands:
                    anchor = left_cands[-1]
                elif left_cands and right_cands:
                    anchor = left_cands[-1] if (val - builder.env[left_cands[-1]]) <= (builder.env[right_cands[0]] - val) else right_cands[0]
                if not anchor:
                    continue
                delta = val - builder.env[anchor]
                r_free = rows_by_name[nm]
                old_row = dict(r_free)
                r_free["expr"] = simplify_expr(f"({anchor})+({delta:.12g})")
                if _verify_view_invariants(builder, view_callouts, (), vertices_by_ref, design_controls):
                    mutations.pop(nm, None)
                    refresh_variables(builder)
                    driven.add(nm)
                    ordered_driven = [x for x in st_vars if x in driven]
                    links.append(dict(
                        kind="axial_chain",
                        page=item["page"],
                        sourceView=view,
                        targetView=view,
                        sourceVar=anchor,
                        targetVar=nm,
                        delta=round(delta, 6),
                        reason="阶梯轮廓站位跟随",
                    ))
                else:
                    r_free.clear()
                    r_free.update(old_row)

    return links


def attach_contained_features(builder, coverage, mutations, side_view_handles=()):
    """Attach isolated holes/slots/sub-contours lying inside a driven host view
    so they translate rigidly with their host segment when lengths change.
    """
    design_controls = _active_design_controls(builder, coverage)
    rows_by_name = {row["name"]: row for row in builder.vars_list}
    callouts = coverage.get("sourceCallouts", ())
    side_handles = set(side_view_handles)

    # Identify driven host views (section or shaft with >= 1 live longitudinal design control)
    hosts = []
    for row in coverage.get("discovered", ()):
        kind = row.get("kind")
        if kind not in ("section", "shaft"):
            continue
        view = row["view"]
        page = row["page"]
        scale = row.get("scale", 1.0) or 1.0
        u = Vec2(row["axis"])
        box = row["boundsMm"]
        area = max(0.0, (box[2] - box[0]) * (box[3] - box[1]))
        if area < 40.0:
            continue
        # Collect live longitudinal stations (paper_u, var_name, nominal_val)
        pts = []
        for h in row.get("handles", ()):
            ent = builder.doc.entitydb.get(h)
            if ent and ent.dxftype() == "LWPOLYLINE":
                pts.extend(Vec2(p) for p in ent.get_points("xy"))
        if not pts:
            continue
        base_u = min(p.dot(u) for p in pts)
        stations = []
        if kind == "section":
            for nm, role in row.get("parameters", {}).items():
                if role != "剖面纵向站位" or nm not in rows_by_name:
                    continue
                r = rows_by_name[nm]
                if nm in design_controls or (r.get("expr") and _depends_on_any(nm, design_controls, rows_by_name)):
                    stations.append((base_u + builder.env[nm] * scale, nm, builder.env[nm]))
        elif kind == "shaft":
            for nm, role in row.get("parameters", {}).items():
                if role not in ("轴段长度", "轴肩累计位置") or nm not in rows_by_name:
                    continue
                if role == "轴段长度" and not nm.endswith("_L1"):
                    continue
                r = rows_by_name[nm]
                if nm in design_controls or (r.get("expr") and _depends_on_any(nm, design_controls, rows_by_name)):
                    stations.append((base_u + builder.env[nm] * scale, nm, builder.env[nm]))
        stations.sort()
        if stations:
            hosts.append(dict(row=row, view=view, page=page, scale=scale, axis=u, box=box, area=area, stations=stations))

    # Also include driven bound outline / open_outline views as hosts for contained holes/slots
    for item in coverage.get("bound", ()):
        if item.get("kind") not in ("outline", "open_outline"):
            continue
        x, y, w, hgt = item["boundsMm"]
        area = max(0.0, w * hgt)
        if area < 40.0:
            continue
        scale = item.get("scale", 1.0) or 1.0
        horiz = w >= hgt
        u = Vec2(1.0, 0.0) if horiz else Vec2(0.0, 1.0)
        base_u = x if horiz else y
        prefix = "_X" if horiz else "_Y"
        outer_suffix = "_W" if horiz else "_H"
        stations = []
        for nm in (*item.get("steps", {}), *item.get("parameters", {})):
            if nm not in rows_by_name:
                continue
            if prefix not in nm and not nm.endswith(outer_suffix):
                continue
            r = rows_by_name[nm]
            if nm in design_controls or (r.get("expr") and _depends_on_any(nm, design_controls, rows_by_name)):
                stations.append((base_u + builder.env[nm] * scale, nm, builder.env[nm]))
        stations.sort()
        if stations:
            view_name = item.get("view") or f"P{item['page']}_{item['handle']}"
            hosts.append(dict(
                row=item, view=view_name, page=item["page"], scale=scale, axis=u,
                box=(x, y, x + w, y + hgt), area=area, stations=stations,
            ))

    if not hosts:
        return []

    def find_host(page, box_xyxy, is_circle=False):
        l, b, r, t = box_xyxy
        area = max(0.0, (r - l) * (t - b))
        cx, cy = (l + r) / 2.0, (b + t) / 2.0
        rad = max(r - l, t - b) / 2.0
        cands = []
        for host in hosts:
            if host["page"] != page:
                continue
            hl, hb, hr, ht = host["box"]
            if l >= hl - 0.5 and r <= hr + 0.5 and b >= hb - 0.5 and t <= ht + 0.5 and area < 0.72 * host["area"]:
                cands.append((host["area"], host))
            elif is_circle and area < 0.35 * host["area"] and rad <= 18.0:
                # Detail callout rings sit centered on a part boundary/corner so part of the ring protrudes outside.
                margin = max(0.8, 0.35 * rad)
                if hl - margin <= cx <= hr + margin and hb - margin <= cy <= ht + margin:
                    cands.append((host["area"], host))
        return min(cands, key=lambda item: item[0])[1] if cands else None

    def pick_station(host, center_pt):
        cu = center_pt.dot(host["axis"])
        left = [st for st in host["stations"] if st[0] <= cu + 0.05]
        right = [st for st in host["stations"] if st[0] > cu + 0.05]
        if left and right:
            d_l = abs(cu - left[-1][0])
            d_r = abs(right[0][0] - cu)
            return left[-1] if d_l <= d_r else right[0]
        if left:
            return left[-1]
        if right:
            first = right[0]
            if first[0] - cu <= max(5.0, 0.25 * (host["box"][2] - host["box"][0])):
                return first
        return None

    # Precompute live transverse (V) stations per section host for rim callout circles
    host_v_stations = {}
    for host in hosts:
        row = host["row"]
        if row.get("kind") != "section":
            continue
        u = host["axis"]
        n = u.orthogonal()
        scale = host["scale"]
        pts = []
        for h in row.get("handles", ()):
            ent = builder.doc.entitydb.get(h)
            if ent and ent.dxftype() == "LWPOLYLINE":
                pts.extend(Vec2(p) for p in ent.get_points("xy"))
        if not pts:
            continue
        base_v = min(p.dot(n) for p in pts)
        dia_c = [c["axisCenterMm"] for c in callouts if c.get("view") == host["view"] and c.get("page") == host["page"] and c.get("diameter") and c.get("axisCenterMm") is not None]
        cl_sheet = sorted(dia_c)[len(dia_c) // 2] if dia_c else None
        v_sts = []
        for nm, role in row.get("parameters", {}).items():
            if role not in ("剖面横向站位", "剖面推导站位") or nm not in rows_by_name:
                continue
            r_var = rows_by_name[nm]
            if nm in design_controls or (r_var.get("expr") and _depends_on_any(nm, design_controls, rows_by_name)):
                v_coord = base_v + builder.env[nm] * scale
                if cl_sheet is not None and abs(v_coord * (1.0 if (n.y if abs(n.y) > 0.5 else n.x) > 0 else -1.0) - cl_sheet) <= 0.15:
                    continue
                v_sts.append((v_coord, nm, builder.env[nm]))
        v_sts.sort()
        host_v_stations[id(host)] = (n, v_sts)

    bind_circles_by_handle = {r["handle"]: r for r in builder.bind_circles}
    bind_verts_by_handle = defaultdict(list)
    for r in builder.bind_vertices:
        if not r.get("dimensionGuide"):
            bind_verts_by_handle[r["handle"]].append(r)

    links = []
    # 1. Bound circles & outlines contained inside a driven host view
    for item in coverage.get("bound", ()):
        h = item["handle"]
        if h in side_handles:
            continue
        x, y, w, hgt = item["boundsMm"]
        host = find_host(item["page"], (x, y, x + w, y + hgt), is_circle=(item["kind"] == "circle"))
        if not host:
            continue
        center = Vec2(x + w / 2.0, y + hgt / 2.0)
        st = pick_station(host, center)
        if not st:
            continue
        _, st_var, st_nom = st
        u = host["axis"]
        scale = host["scale"]
        if item["kind"] == "circle":
            crow = bind_circles_by_handle.get(h)
            if not crow:
                continue
            # Do not override circles already driven along host axis by explicit HoleSpacing
            if (abs(u.x) > 0.5 and _expr_depends_on_any(crow.get("cx_expr"), design_controls, rows_by_name)) or (
                abs(u.y) > 0.5 and _expr_depends_on_any(crow.get("cy_expr"), design_controls, rows_by_name)
            ):
                continue
            for j, (ekey, vkey) in enumerate((("cx_expr", "cx_val"), ("cy_expr", "cy_val"))):
                coef = scale * u[j]
                if abs(coef) < 1e-9:
                    continue
                base = crow[ekey] if crow.get(ekey) else fmt_num(crow[vkey])
                crow[ekey] = simplify_expr(f"({base})+({coef:.12g})*({st_var}-({st_nom:.12g}))")
            # Also attach transverse (V) coordinate if this circle sits right on a driven rim/shoulder diameter
            v_info = host_v_stations.get(id(host))
            if v_info:
                n_vec, v_sts = v_info
                cv = center.dot(n_vec)
                rad = max(w, hgt) / 2.0
                v_tol = max(1.5, 0.85 * rad)
                v_cands = [(abs(vs[0] - cv), vs) for vs in v_sts if abs(vs[0] - cv) <= v_tol]
                if v_cands:
                    _, (_, v_var, v_nom) = min(v_cands, key=lambda item_: item_[0])
                    if not (
                        (abs(n_vec.x) > 0.5 and _expr_depends_on_any(crow.get("cx_expr"), design_controls, rows_by_name))
                        or (abs(n_vec.y) > 0.5 and _expr_depends_on_any(crow.get("cy_expr"), design_controls, rows_by_name))
                    ):
                        for j, (ekey, vkey) in enumerate((("cx_expr", "cx_val"), ("cy_expr", "cy_val"))):
                            coef = scale * n_vec[j]
                            if abs(coef) < 1e-9:
                                continue
                            base = crow[ekey] if crow.get(ekey) else fmt_num(crow[vkey])
                            crow[ekey] = simplify_expr(f"({base})+({coef:.12g})*({v_var}-({v_nom:.12g}))")
            links.append(dict(
                kind="contained_feature_attachment",
                page=item["page"],
                sourceView=host["view"],
                targetView=item.get("view") or host["view"],
                sourceVar=st_var,
                targetHandle=h,
                targetKind="circle",
                reason="内部孔/局部圆特征随宿主轴段平移",
            ))
        else:
            vrows = bind_verts_by_handle.get(h, ())
            if not vrows:
                continue
            if any(
                (abs(u.x) > 0.5 and _expr_depends_on_any(vr.get("fx"), design_controls, rows_by_name))
                or (abs(u.y) > 0.5 and _expr_depends_on_any(vr.get("fy"), design_controls, rows_by_name))
                for vr in vrows
            ):
                continue
            for vr in vrows:
                for j, (ekey, vkey) in enumerate((("fx", "vx"), ("fy", "vy"))):
                    coef = scale * u[j]
                    if abs(coef) < 1e-9:
                        continue
                    base = vr[ekey] if vr.get(ekey) else fmt_num(vr[vkey])
                    vr[ekey] = simplify_expr(f"({base})+({coef:.12g})*({st_var}-({st_nom:.12g}))")
            links.append(dict(
                kind="contained_feature_attachment",
                page=item["page"],
                sourceView=host["view"],
                targetView=item.get("view") or host["view"],
                sourceVar=st_var,
                targetHandle=h,
                targetKind=item["kind"],
                reason="内部轮廓特征随宿主轴段平移",
            ))

    # 2. Undriven discovered sub-features (slots, contours, small inner sections) inside a driven host view
    for row in coverage.get("discovered", ()):
        if row["view"] in {h["view"] for h in hosts}:
            continue
        if any(c.get("view") == row["view"] and c.get("page") == row["page"] for c in callouts):
            continue
        if row.get("kind") == "bolt_pattern":
            continue
        l, b, r, t = row["boundsMm"]
        host = find_host(row["page"], (l, b, r, t))
        if not host:
            continue
        handles = row.get("handles", ())
        if not handles or any(h in side_handles for h in handles):
            continue
        center = Vec2((l + r) / 2.0, (b + t) / 2.0)
        st = pick_station(host, center)
        if not st:
            continue
        _, st_var, st_nom = st
        u = host["axis"]
        scale = host["scale"]
        vrows = [vr for h in handles for vr in bind_verts_by_handle.get(h, ())]
        if not vrows:
            continue
        if any(
            (abs(u.x) > 0.5 and _expr_depends_on_any(vr.get("fx"), design_controls, rows_by_name))
            or (abs(u.y) > 0.5 and _expr_depends_on_any(vr.get("fy"), design_controls, rows_by_name))
            for vr in vrows
        ):
            continue
        for vr in vrows:
            for j, (ekey, vkey) in enumerate((("fx", "vx"), ("fy", "vy"))):
                coef = scale * u[j]
                if abs(coef) < 1e-9:
                    continue
                base = vr[ekey] if vr.get(ekey) else fmt_num(vr[vkey])
                vr[ekey] = simplify_expr(f"({base})+({coef:.12g})*({st_var}-({st_nom:.12g}))")
        links.append(dict(
            kind="contained_feature_attachment",
            page=row["page"],
            sourceView=host["view"],
            targetView=row["view"],
            sourceVar=st_var,
            targetHandle=handles[0],
            targetKind=row["kind"],
            reason="子轮廓随宿主轴段刚性跟随",
        ))

    return links


def _add_aux_guide(builder, x_expr, y_expr, nom_x, nom_y):
    """Create an invisible 1-mm Defpoints guide LINE whose StartPoint tracks (x_expr, y_expr)."""
    ax = nom_x - 20.0
    ay = nom_y - 20.0
    p1 = (x_expr if x_expr is not None else nom_x, y_expr if y_expr is not None else nom_y)
    p2x = simplify_expr(f"({x_expr})+1") if isinstance(x_expr, str) else (nom_x + 1.0)
    p2 = (p2x, y_expr if y_expr is not None else nom_y)
    start_idx = len(builder.bind_vertices)
    h = builder.add_param_line(
        p1, p2, ox=0.0, oy=0.0, scale=1.0, anchor=(ax, ay),
        layer="Defpoints", lineweight=-3, invisible=True,
    )
    for vr in builder.bind_vertices[start_idx:]:
        vr["auxiliaryGeometry"] = True
    return h


def _bind_raw_entity_rigid(builder, ent, dx_expr, dy_expr):
    """Bind all vertices of an existing raw LINE or LWPOLYLINE to translate rigidly by (dx_expr, dy_expr)."""
    kind = ent.dxftype()
    if kind == "LINE":
        pts = [Vec2(ent.dxf.start), Vec2(ent.dxf.end)]
        if pts[0].distance(pts[1]) <= 1e-4:
            return False
        ax = min(p.x for p in pts) - 20.0
        ay = min(p.y for p in pts) - 20.0
        for ep, pt in enumerate(pts):
            vx, vy = pt.x - ax, pt.y - ay
            fx = simplify_expr(f"({vx:.12g})+({dx_expr})") if dx_expr else None
            fy = simplify_expr(f"({vy:.12g})+({dy_expr})") if dy_expr else None
            builder.bind_vertices.append(dict(
                handle=ent.dxf.handle, edge=0, endpoint=ep,
                ax=ax, ay=ay, vx=vx, vy=vy, fx=fx, fy=fy,
                auxiliaryGeometry=True,
            ))
        return True
    if kind == "LWPOLYLINE":
        if ent.has_arc or len(ent) < 2:
            return False
        pts = [Vec2(p) for p in ent.get_points("xy")]
        n = len(pts)
        is_closed = bool(ent.closed)
        edge_cnt = n if is_closed else n - 1
        # Guard against degenerate zero-length edges in raw PDFIMPORT polylines
        for i in range(edge_cnt):
            if pts[i].distance(pts[(i + 1) % n]) <= 1e-4:
                return False
        ax = min(p.x for p in pts) - 20.0
        ay = min(p.y for p in pts) - 20.0
        if is_closed:
            pairs = [(i, 0, pts[i]) for i in range(n)]
        else:
            pairs = [(i, 0, pts[i]) for i in range(n - 1)] + [(n - 2, 1, pts[n - 1])]
        for edge_i, ep, pt in pairs:
            vx, vy = pt.x - ax, pt.y - ay
            fx = simplify_expr(f"({vx:.12g})+({dx_expr})") if dx_expr else None
            fy = simplify_expr(f"({vy:.12g})+({dy_expr})") if dy_expr else None
            builder.bind_vertices.append(dict(
                handle=ent.dxf.handle, edge=edge_i, endpoint=ep,
                ax=ax, ay=ay, vx=vx, vy=vy, fx=fx, fy=fy,
                auxiliaryGeometry=True,
            ))
        return True
    return False


def _dist_pt_seg_2d(pt: Vec2, a: Vec2, b: Vec2) -> float:
    ab = b - a
    l2 = ab.dot(ab)
    if l2 < 1e-12:
        return pt.distance(a)
    t = max(0.0, min(1.0, (pt - a).dot(ab) / l2))
    return pt.distance(a + ab * t)


def attach_secondary_section_features(builder, coverage, mutations, side_view_handles=(), witnessed_fills=None, moving_solid_triangles=None):
    """Bind secondary geometry and annotations around driven section views:
    1. Axis centerlines (single continuous or segmented dashed runs) stretching with U_min / U_max.
    2. Section-cut arrows/stems sitting on centerline overhangs outside driven end faces.
    3. Unbound interior part-lineweight axial lines (gear/spline pitch/root lines).
    4. Short callout & section MTEXT/TEXT labels (e.g. C/D/E/F, B) via text_bindings guides.
    5. External end-adjacent perpendicular dimensions (e.g. OD dims past right end) via dim_line_followers.
    """
    from source_callouts import REFERENCE_LAYER, hide_source_strokes

    design_controls = _active_design_controls(builder, coverage)
    if not design_controls:
        return []
    rows_by_name = {row["name"]: row for row in builder.vars_list}
    probe_env = _probe_env(builder, design_controls)
    callouts = coverage.get("sourceCallouts", ())
    annotation_handles = set(coverage.get("annotationSourceHandles", ()))
    bound_handles = {r["handle"] for r in builder.bind_vertices} | {r["handle"] for r in builder.bind_circles}
    skip_raw = annotation_handles | bound_handles

    def is_live_var(nm):
        r = rows_by_name.get(nm)
        if not r:
            return False
        if nm in design_controls:
            return True
        return bool(r.get("expr")) and _depends_on_any(nm, design_controls, rows_by_name)

    def var_probe_disp(nm):
        return abs(probe_env.get(nm, builder.env.get(nm, 0.0)) - builder.env.get(nm, 0.0))

    # Build driven section hosts with live U and V stations
    sec_hosts = []
    for row in coverage.get("discovered", ()):
        if row.get("kind") != "section":
            continue
        u = Vec2(row["axis"])
        if max(abs(u.x), abs(u.y)) < 0.99:
            continue
        u_ax = 0 if abs(u.x) >= 0.99 else 1
        u_sign = 1.0 if u[u_ax] > 0 else -1.0
        n = u.orthogonal()
        v_ax = 1 - u_ax
        v_sign = 1.0 if n[v_ax] > 0 else -1.0
        scale = row.get("scale", 1.0) or 1.0
        pts = []
        for h in row.get("handles", ()):
            ent = builder.doc.entitydb.get(h)
            if ent and ent.dxftype() == "LWPOLYLINE":
                pts.extend(Vec2(p) for p in ent.get_points("xy"))
            elif ent and ent.dxftype() == "LINE":
                pts.extend((Vec2(ent.dxf.start), Vec2(ent.dxf.end)))
        if not pts:
            continue
        base_u = min(p.dot(u) for p in pts)
        base_v = min(p.dot(n) for p in pts)
        u_sts = []
        v_sts = []
        for nm, role in row.get("parameters", {}).items():
            if nm not in rows_by_name or not is_live_var(nm):
                continue
            if role == "剖面纵向站位":
                sheet_u = u_sign * (base_u + builder.env[nm] * scale)
                u_sts.append((sheet_u, nm, builder.env[nm]))
            elif role in ("剖面横向站位", "剖面推导站位"):
                sheet_v = v_sign * (base_v + builder.env[nm] * scale)
                v_sts.append((sheet_v, nm, builder.env[nm]))
        u_sts.sort()
        v_sts.sort()
        if not u_sts and not v_sts:
            continue
        view_callouts = [c for c in callouts if c.get("view") == row["view"] and c.get("page") == row["page"]]
        dia_c = [c["axisCenterMm"] for c in view_callouts if c.get("diameter") and c.get("axisCenterMm") is not None]
        box = row["boundsMm"]
        cl_v = sorted(dia_c)[len(dia_c) // 2] if dia_c else (box[v_ax] + box[v_ax + 2]) / 2.0
        sec_hosts.append(dict(
            row=row, view=row["view"], page=row["page"], scale=scale,
            u=u, n=n, u_ax=u_ax, v_ax=v_ax, u_sign=u_sign, v_sign=v_sign,
            box=box, u_sts=u_sts, v_sts=v_sts, cl_v=cl_v,
            has_dia=bool(dia_c), view_callouts=view_callouts,
        ))

    links = []
    overhang_clusters = []  # (page, bbox_xyxy, dx_expr, dy_expr, disp, view, st_var)

    # Raw non-annotation LINE / open-LWPOLYLINE candidates on PDF layers
    raw_lines = []
    for ent in list(builder.msp):
        h = ent.dxf.handle
        if h in skip_raw:
            continue
        layer = ent.dxf.layer
        if not layer.startswith(("PDF_", "第")) or layer == REFERENCE_LAYER or layer.startswith("PDF_红色批注"):
            continue
        kind = ent.dxftype()
        if kind == "LINE":
            pts = [Vec2(ent.dxf.start), Vec2(ent.dxf.end)]
        elif kind == "LWPOLYLINE":
            if ent.has_arc or len(ent) < 2:
                continue
            pts = [Vec2(p) for p in ent.get_points("xy")]
        else:
            continue
        xs = [p.x for p in pts]
        ys = [p.y for p in pts]
        raw_lines.append((ent, pts, (min(xs), min(ys), max(xs), max(ys))))

    claimed_raw = set()

    for host in sec_hosts:
        box = host["box"]
        u_ax, v_ax = host["u_ax"], host["v_ax"]
        u_sign, v_sign = host["u_sign"], host["v_sign"]
        scale = host["scale"]
        u_lo, u_hi = box[u_ax], box[u_ax + 2]
        v_lo, v_hi = box[v_ax], box[v_ax + 2]
        u_span = max(u_hi - u_lo, 1.0)
        v_span = max(v_hi - v_lo, 1.0)
        u_sts = host["u_sts"]
        v_sts = host["v_sts"]
        cl_v = host["cl_v"]

        # Identify extreme driven U stations near u_hi and u_lo
        u_max_st = u_sts[-1] if (u_sts and abs(u_sts[-1][0] - u_hi) <= max(3.0, 0.05 * u_span) and var_probe_disp(u_sts[-1][1]) > 1e-5) else None
        u_min_st = u_sts[0] if (u_sts and abs(u_sts[0][0] - u_lo) <= max(3.0, 0.05 * u_span) and var_probe_disp(u_sts[0][1]) > 1e-5) else None

        # --- Sub-pass 1: Axis Centerlines ---
        overhangs = []  # (side, st, seg_a, seg_b)
        cl_tol = max(1.2, 0.06 * v_span) if host["has_dia"] else max(0.8, 0.04 * v_span)
        cl_segs = []
        for ent, pts, bb in raw_lines:
            if ent.dxf.handle in claimed_raw or len(pts) != 2 or (ent.dxftype() == "LWPOLYLINE" and ent.closed):
                continue
            if abs(pts[0][v_ax] - pts[1][v_ax]) > 0.03:
                continue
            mid_v = (pts[0][v_ax] + pts[1][v_ax]) / 2.0
            if abs(mid_v - cl_v) > cl_tol:
                continue
            s_lo = min(pts[0][u_ax], pts[1][u_ax])
            s_hi = max(pts[0][u_ax], pts[1][u_ax])
            if s_hi < u_lo - 15.0 or s_lo > u_hi + 15.0:
                continue
            lw = int(ent.dxf.get("lineweight", -1))
            host_lw = int(host["row"].get("lineweight", 25))
            if lw > max(20, host_lw - 1) and host_lw >= 22:
                continue
            cl_segs.append((ent, pts, s_lo, s_hi, mid_v))

        # Case A: Single long centerline spanning >= 55% of host length
        long_cls = [item for item in cl_segs if (item[3] - item[2]) >= 0.55 * u_span]
        if long_cls and (u_max_st or u_min_st):
            # Pick the centerline closest to cl_v
            ent, pts, s_lo, s_hi, mid_v = min(long_cls, key=lambda it: abs(it[4] - cl_v))
            ax = min(p.x for p in pts) - 20.0
            ay = min(p.y for p in pts) - 20.0
            any_live = False
            ep_records = []
            for ep, pt in enumerate(pts):
                vx, vy = pt.x - ax, pt.y - ay
                fx, fy = None, None
                pu = pt[u_ax]
                if u_max_st and pu >= u_hi - 2.0:
                    delta_e = f"({u_sign * scale:.12g})*({u_max_st[1]}-({u_max_st[2]:.12g}))"
                    if u_ax == 0:
                        fx = simplify_expr(f"({vx:.12g})+{delta_e}")
                    else:
                        fy = simplify_expr(f"({vy:.12g})+{delta_e}")
                    any_live = True
                elif u_min_st and pu <= u_lo + 2.0:
                    delta_e = f"({u_sign * scale:.12g})*({u_min_st[1]}-({u_min_st[2]:.12g}))"
                    if u_ax == 0:
                        fx = simplify_expr(f"({vx:.12g})+{delta_e}")
                    else:
                        fy = simplify_expr(f"({vy:.12g})+{delta_e}")
                    any_live = True
                ep_records.append(dict(
                    handle=ent.dxf.handle, edge=0, endpoint=ep,
                    ax=ax, ay=ay, vx=vx, vy=vy, fx=fx, fy=fy,
                    auxiliaryGeometry=True,
                ))
            if any_live:
                builder.bind_vertices.extend(ep_records)
                claimed_raw.add(ent.dxf.handle)
                links.append(dict(
                    kind="secondary_centerline",
                    page=host["page"],
                    sourceView=host["view"],
                    targetView=host["view"],
                    sourceVar=(u_max_st or u_min_st)[1],
                    targetHandle=ent.dxf.handle,
                    targetKind="centerline",
                    reason="中心线随轴端面动态伸长",
                ))
                if u_max_st and s_hi > u_hi + 0.5:
                    a = Vec2(u_hi - 0.5, mid_v) if u_ax == 0 else Vec2(mid_v, u_hi - 0.5)
                    b = Vec2(s_hi + 1.5, mid_v) if u_ax == 0 else Vec2(mid_v, s_hi + 1.5)
                    overhangs.append((1, u_max_st, a, b))
                if u_min_st and s_lo < u_lo - 0.5:
                    a = Vec2(s_lo - 1.5, mid_v) if u_ax == 0 else Vec2(mid_v, s_lo - 1.5)
                    b = Vec2(u_lo + 0.5, mid_v) if u_ax == 0 else Vec2(mid_v, u_lo + 0.5)
                    overhangs.append((-1, u_min_st, a, b))
        elif len(cl_segs) >= 3 and (u_max_st or u_min_st):
            # Case B: Multi-dash collinear centerline run -> replace with one continuous CENTER2 LINE
            # Group by mid_v within 0.08 mm
            cl_segs.sort(key=lambda it: it[4])
            best_run = []
            for ref in cl_segs:
                run = [it for it in cl_segs if abs(it[4] - ref[4]) <= 0.08]
                if len(run) > len(best_run):
                    best_run = run
            if len(best_run) >= 3:
                run_lo = min(it[2] for it in best_run)
                run_hi = max(it[3] for it in best_run)
                max_dash = max(it[3] - it[2] for it in best_run)
                if (run_hi - run_lo) >= 0.55 * u_span and max_dash <= 0.45 * u_span:
                    mid_v = sum(it[4] for it in best_run) / len(best_run)
                    p_lo_u = (
                        simplify_expr(f"({run_lo:.12g})+({u_sign * scale:.12g})*({u_min_st[1]}-({u_min_st[2]:.12g}))")
                        if (u_min_st and run_lo <= u_lo + 2.0) else run_lo
                    )
                    p_hi_u = (
                        simplify_expr(f"({run_hi:.12g})+({u_sign * scale:.12g})*({u_max_st[1]}-({u_max_st[2]:.12g}))")
                        if (u_max_st and run_hi >= u_hi - 2.0) else run_hi
                    )
                    p1_spec = (p_lo_u, mid_v) if u_ax == 0 else (mid_v, p_lo_u)
                    p2_spec = (p_hi_u, mid_v) if u_ax == 0 else (mid_v, p_hi_u)
                    ax = (run_lo if u_ax == 0 else mid_v) - 20.0
                    ay = (mid_v if u_ax == 0 else run_lo) - 20.0
                    sidx = len(builder.bind_vertices)
                    cl_h = builder.add_param_line(
                        p1_spec, p2_spec, ox=0.0, oy=0.0, scale=1.0, anchor=(ax, ay),
                        layer="PARAM_CENTER", lineweight=13, linetype="CENTER2", color=7,
                    )
                    for vr in builder.bind_vertices[sidx:]:
                        vr["auxiliaryGeometry"] = True
                    hide_source_strokes(builder, [it[0] for it in best_run])
                    for it in best_run:
                        claimed_raw.add(it[0].dxf.handle)
                    links.append(dict(
                        kind="secondary_centerline",
                        page=host["page"],
                        sourceView=host["view"],
                        targetView=host["view"],
                        sourceVar=(u_max_st or u_min_st)[1],
                        targetHandle=cl_h,
                        targetKind="centerline",
                        reason="点画中心线升级为参数化中心线",
                    ))
                    if u_max_st and run_hi > u_hi + 0.5:
                        a = Vec2(u_hi - 0.5, mid_v) if u_ax == 0 else Vec2(mid_v, u_hi - 0.5)
                        b = Vec2(run_hi + 1.5, mid_v) if u_ax == 0 else Vec2(mid_v, run_hi + 1.5)
                        overhangs.append((1, u_max_st, a, b))
                    if u_min_st and run_lo < u_lo - 0.5:
                        a = Vec2(run_lo - 1.5, mid_v) if u_ax == 0 else Vec2(mid_v, run_lo - 1.5)
                        b = Vec2(u_lo + 0.5, mid_v) if u_ax == 0 else Vec2(mid_v, u_lo + 0.5)
                        overhangs.append((-1, u_min_st, a, b))

        # --- Sub-pass 2: Overhang Section-Cut Symbols (e.g. B arrow + stem) ---
        for side, end_st, seg_a, seg_b in overhangs:
            seed = []
            for ent, pts, bb in raw_lines:
                if ent.dxf.handle in claimed_raw:
                    continue
                if max(bb[2] - bb[0], bb[3] - bb[1]) > 15.0:
                    continue
                if any(_dist_pt_seg_2d(p, seg_a, seg_b) <= 1.5 for p in pts):
                    seed.append((ent, pts, bb))
            if not seed:
                continue
            # 1-hop expansion for directly touching arrow/stem strokes
            cluster = list(seed)
            cluster_handles = {it[0].dxf.handle for it in cluster}
            cluster_pts = [p for it in cluster for p in it[1]]
            for ent, pts, bb in raw_lines:
                if ent.dxf.handle in claimed_raw or ent.dxf.handle in cluster_handles:
                    continue
                if max(bb[2] - bb[0], bb[3] - bb[1]) > 15.0:
                    continue
                if any(p.distance(cp) <= 0.15 for p in pts for cp in cluster_pts):
                    cluster.append((ent, pts, bb))
                    cluster_handles.add(ent.dxf.handle)
            delta_u = f"({u_sign * scale:.12g})*({end_st[1]}-({end_st[2]:.12g}))"
            dx_e = delta_u if u_ax == 0 else None
            dy_e = delta_u if u_ax == 1 else None
            bound_any = []
            for ent, pts, bb in cluster:
                if _bind_raw_entity_rigid(builder, ent, dx_e, dy_e):
                    claimed_raw.add(ent.dxf.handle)
                    bound_any.append((ent, bb))
                    is_tri = (
                        ent.dxftype() == "LWPOLYLINE"
                        and (
                            (ent.closed and len(pts) == 3)
                            or (not ent.closed and len(pts) == 4 and pts[0].distance(pts[-1]) <= 1e-4)
                        )
                    )
                    if witnessed_fills is not None and is_tri:
                        rec = dict(handle=ent.dxf.handle)
                        witnessed_fills.append((rec, (tuple(pts[:3]),)))
                        if moving_solid_triangles is not None:
                            moving_solid_triangles.append(rec)
            if bound_any:
                cl_bb = (
                    min(it[1][0] for it in bound_any),
                    min(it[1][1] for it in bound_any),
                    max(it[1][2] for it in bound_any),
                    max(it[1][3] for it in bound_any),
                )
                overhang_clusters.append((
                    host["page"], cl_bb, dx_e, dy_e, var_probe_disp(end_st[1]),
                    host["view"], end_st[1],
                ))
                links.append(dict(
                    kind="secondary_section_symbol",
                    page=host["page"],
                    sourceView=host["view"],
                    targetView=host["view"],
                    sourceVar=end_st[1],
                    targetHandle=",".join(it[0].dxf.handle for it in bound_any),
                    targetKind="section_symbol",
                    reason="剖切箭头/符号随端面平移",
                ))

        # --- Sub-pass 3: Unbound Interior Part-Lineweight Axial Lines (e.g. gear/spline root lines) ---
        src_layer = host["row"].get("sourceLayer")
        src_lw = int(host["row"].get("lineweight", -1))
        if src_layer and src_lw >= 18 and (u_sts or v_sts):
            for ent, pts, bb in raw_lines:
                if ent.dxf.handle in claimed_raw or len(pts) != 2 or (ent.dxftype() == "LWPOLYLINE" and ent.closed):
                    continue
                if ent.dxf.layer != src_layer or int(ent.dxf.get("lineweight", -1)) != src_lw:
                    continue
                if abs(pts[0][v_ax] - pts[1][v_ax]) > 0.03:
                    continue
                seg_len = abs(pts[1][u_ax] - pts[0][u_ax])
                if seg_len < 4.0:
                    continue
                if not (
                    box[0] - 0.25 <= bb[0] and bb[2] <= box[2] + 0.25
                    and box[1] - 0.25 <= bb[1] and bb[3] <= box[3] + 0.25
                ):
                    continue
                mid_v = (pts[0][v_ax] + pts[1][v_ax]) / 2.0
                if abs(mid_v - cl_v) <= 0.25:
                    continue
                # Find nearest driven V station on the same side of centerline
                same_side_v = [
                    vs for vs in v_sts
                    if (vs[0] - cl_v) * (mid_v - cl_v) > 0 and abs(vs[0] - mid_v) <= 3.5
                ]
                v_match = min(same_side_v, key=lambda vs: abs(vs[0] - mid_v)) if same_side_v else None
                u_tol = min(4.5, 0.35 * seg_len)
                ax = min(p.x for p in pts) - 20.0
                ay = min(p.y for p in pts) - 20.0
                recs = []
                any_live = False
                for ep, pt in enumerate(pts):
                    vx, vy = pt.x - ax, pt.y - ay
                    fx, fy = None, None
                    pu = pt[u_ax]
                    u_cands = [us for us in u_sts if abs(us[0] - pu) <= u_tol]
                    if u_cands:
                        us = min(u_cands, key=lambda item: abs(item[0] - pu))
                        du_e = f"({u_sign * scale:.12g})*({us[1]}-({us[2]:.12g}))"
                        if u_ax == 0:
                            fx = simplify_expr(f"({vx:.12g})+{du_e}")
                        else:
                            fy = simplify_expr(f"({vy:.12g})+{du_e}")
                        if var_probe_disp(us[1]) > 1e-5:
                            any_live = True
                    if v_match:
                        dv_e = f"({v_sign * scale:.12g})*({v_match[1]}-({v_match[2]:.12g}))"
                        if v_ax == 0:
                            fx = simplify_expr(f"({vx:.12g})+{dv_e}")
                        else:
                            fy = simplify_expr(f"({vy:.12g})+{dv_e}")
                        if var_probe_disp(v_match[1]) > 1e-5:
                            any_live = True
                    recs.append(dict(
                        handle=ent.dxf.handle, edge=0, endpoint=ep,
                        ax=ax, ay=ay, vx=vx, vy=vy, fx=fx, fy=fy,
                        auxiliaryGeometry=True,
                    ))
                if any_live:
                    builder.bind_vertices.extend(recs)
                    claimed_raw.add(ent.dxf.handle)
                    links.append(dict(
                        kind="secondary_interior_line",
                        page=host["page"],
                        sourceView=host["view"],
                        targetView=host["view"],
                        sourceVar=(v_match[1] if v_match else u_sts[-1][1]),
                        targetHandle=ent.dxf.handle,
                        targetKind="interior_line",
                        reason="内部齿轮/花键特征线随轮廓联动",
                    ))

        # --- Sub-pass 5: External End-Adjacent Perpendicular Dimensions (dim_line_followers) ---
        dim_guides = builder.metadata.get("dim_guides", {})
        bv_by_h = defaultdict(list)
        for vr in builder.bind_vertices:
            bv_by_h[vr["handle"]].append(vr)
        existing_followers = {item["handle"] for item in builder.metadata.get("dim_line_followers", ())}
        for c in host["view_callouts"]:
            if not c.get("wholeDimension") or c.get("axis") != v_ax:
                continue
            dh = c["handle"]
            if dh in existing_followers:
                continue
            dim_ent = builder.doc.entitydb.get(dh)
            if dim_ent is None or dim_ent.dxftype() != "DIMENSION":
                continue
            dp_u = float(dim_ent.dxf.defpoint[u_ax])
            end_st = None
            if u_max_st and dp_u > u_hi + 0.5:
                end_st = u_max_st
            elif u_min_st and dp_u < u_lo - 0.5:
                end_st = u_min_st
            if not end_st:
                continue
            # Check if this dimension's guide line ALREADY moves identically with end_st along u_ax
            gh = dim_guides.get(dh)
            already_follows = False
            if gh and gh in bv_by_h:
                g_vrs = bv_by_h[gh]
                ekey = "fx" if u_ax == 0 else "fy"
                vkey = "vx" if u_ax == 0 else "vy"
                if all(vr.get(ekey) for vr in g_vrs):
                    # Test perturbation along end_st's driving variable(s)
                    try:
                        # Perturb end_st directly via probe_env vs a custom probe of design controls
                        g_nom = g_vrs[0][vkey]
                        g_probe = eval_expr(g_vrs[0][ekey], probe_env)
                        st_disp = u_sign * scale * (probe_env[end_st[1]] - end_st[2])
                        if abs(st_disp) > 1e-5 and abs((g_probe - g_nom) - st_disp) <= 1e-3:
                            already_follows = True
                    except Exception:
                        pass
            if already_follows:
                continue
            u_expr = simplify_expr(f"({dp_u:.12g})+({u_sign * scale:.12g})*({end_st[1]}-({end_st[2]:.12g}))")
            dp_v = float(dim_ent.dxf.defpoint[v_ax])
            gx_e, gy_e = (u_expr, dp_v) if u_ax == 0 else (dp_v, u_expr)
            gnx, gny = (dp_u, dp_v) if u_ax == 0 else (dp_v, dp_u)
            guide_h = _add_aux_guide(builder, gx_e, gy_e, gnx, gny)
            builder.metadata.setdefault("dim_line_followers", []).append(dict(
                handle=dh, guide=guide_h, axis=u_ax,
            ))
            # Keep any retained readout continuation strokes locked along u_ax with the shifted dim line
            delta_u_expr = f"({u_sign * scale:.12g})*({end_st[1]}-({end_st[2]:.12g}))"
            ekey = "fx" if u_ax == 0 else "fy"
            vkey = "vx" if u_ax == 0 else "vy"
            for rh in c.get("retainedReadoutExtensions", ()):
                if rh in bv_by_h:
                    for vr in bv_by_h[rh]:
                        if not vr.get(ekey):
                            vr[ekey] = simplify_expr(f"({vr[vkey]:.12g})+{delta_u_expr}")
                else:
                    ent_rh = builder.doc.entitydb.get(rh)
                    if ent_rh is not None:
                        _bind_raw_entity_rigid(
                            builder, ent_rh,
                            delta_u_expr if u_ax == 0 else None,
                            delta_u_expr if u_ax == 1 else None,
                        )
            existing_followers.add(dh)
            links.append(dict(
                kind="secondary_dim_clearance",
                page=host["page"],
                sourceView=host["view"],
                targetView=host["view"],
                sourceVar=end_st[1],
                targetHandle=dh,
                targetKind="dimension",
                reason="端部外侧标注随端面伸长保持避让间距",
            ))

    # --- Sub-pass 4: Attached MTEXT / TEXT Callout & Section Labels (F, E, D, C, B) ---
    # Gather all live-moving attached callout circles (not side-view concentric circles)
    side_handles = set(side_view_handles)
    moving_anchors = []  # (kind, page, ref_pt, reach, dx_expr, dy_expr, view, source_var, target_id)
    bind_circles_by_h = {r["handle"]: r for r in builder.bind_circles}
    for item in coverage.get("bound", ()):
        if item.get("kind") != "circle":
            continue
        ch = item["handle"]
        if ch in side_handles:
            continue
        crow = bind_circles_by_h.get(ch)
        if not crow:
            continue
        rad = crow["dia_val"] / 2.0
        if not (1.0 <= rad <= 20.0):
            continue
        cx_nom = crow["ax"] + crow["cx_val"]
        cy_nom = crow["ay"] + crow["cy_val"]
        cx_p = crow["ax"] + (eval_expr(crow["cx_expr"], probe_env) if crow.get("cx_expr") else crow["cx_val"])
        cy_p = crow["ay"] + (eval_expr(crow["cy_expr"], probe_env) if crow.get("cy_expr") else crow["cy_val"])
        if math.hypot(cx_p - cx_nom, cy_p - cy_nom) <= 1e-4:
            continue
        dx_e = simplify_expr(f"({crow['cx_expr']})-({crow['cx_val']:.12g})") if crow.get("cx_expr") else None
        dy_e = simplify_expr(f"({crow['cy_expr']})-({crow['cy_val']:.12g})") if crow.get("cy_expr") else None
        moving_anchors.append(("circle", item["page"], Vec2(cx_nom, cy_nom), rad, dx_e, dy_e, item.get("view") or f"P{item['page']}", ch))

    for page, cl_bb, dx_e, dy_e, disp, view, st_var in overhang_clusters:
        if disp <= 1e-4:
            continue
        center = Vec2((cl_bb[0] + cl_bb[2]) / 2.0, (cl_bb[1] + cl_bb[3]) / 2.0)
        rad = math.hypot(cl_bb[2] - cl_bb[0], cl_bb[3] - cl_bb[1]) / 2.0
        moving_anchors.append(("overhang", page, center, rad, dx_e, dy_e, view, st_var))

    if moving_anchors:
        existing_tb = {item["handle"] for item in builder.metadata.get("text_bindings", ())}
        pairs = []
        for ent in builder.msp.query("TEXT MTEXT"):
            th = ent.dxf.handle
            if th in existing_tb or th in annotation_handles:
                continue
            layer = ent.dxf.layer
            if layer == REFERENCE_LAYER or layer.startswith(("PARAM_", "Defpoints", "PDF_红色批注")):
                continue
            raw_txt = ent.plain_text() if ent.dxftype() == "MTEXT" else str(ent.dxf.text)
            clean = re.sub(r"\s+", "", raw_txt).strip()
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,2}", clean):
                continue
            if ent.dxftype() == "TEXT" and (ent.dxf.get("halign", 0) != 0 or ent.dxf.get("valign", 0) != 0) and ent.dxf.hasattr("align_point"):
                tx, ty = float(ent.dxf.align_point.x), float(ent.dxf.align_point.y)
            else:
                tx, ty = float(ent.dxf.insert.x), float(ent.dxf.insert.y)
            char_h = float(ent.dxf.char_height if ent.dxftype() == "MTEXT" else ent.dxf.height)
            tpt = Vec2(tx, ty)
            for aidx, (akind, apage, ref_pt, rad, dx_e, dy_e, aview, asrc) in enumerate(moving_anchors):
                reach = rad + max(4.5, 2.3 * char_h) if akind == "circle" else rad + max(5.0, 2.5 * char_h)
                d = tpt.distance(ref_pt)
                if d <= reach:
                    pairs.append((d - rad, aidx, th, clean, tx, ty, apage, dx_e, dy_e, aview, asrc))
        # Strict 1-to-1 greedy assignment: each callout circle/overhang owns at most one label
        pairs.sort(key=lambda it: it[0])
        used_anchors = set()
        for _, aidx, th, clean, tx, ty, apage, dx_e, dy_e, aview, asrc in pairs:
            if aidx in used_anchors or th in existing_tb:
                continue
            used_anchors.add(aidx)
            tx_e = simplify_expr(f"({tx:.12g})+({dx_e})") if dx_e else tx
            ty_e = simplify_expr(f"({ty:.12g})+({dy_e})") if dy_e else ty
            guide_h = _add_aux_guide(builder, tx_e, ty_e, tx, ty)
            builder.metadata.setdefault("text_bindings", []).append(dict(
                handle=th, guide=guide_h, text=clean,
            ))
            existing_tb.add(th)
            links.append(dict(
                kind="secondary_callout_label",
                page=apage,
                sourceView=aview,
                targetView=aview,
                sourceVar=asrc,
                targetHandle=th,
                targetKind="label",
                reason=f"局部/剖切代号 {clean} 随对应特征平移",
            ))

    return links
