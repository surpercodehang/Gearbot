import math
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import ezdxf


def _parallel_hatch_indices(segs, candidates, scale, angles):
    """Require a bank of regularly spaced, overlapping strokes in sheet units."""
    dropped = set()
    for angle in angles:
        rad = math.radians(angle)
        tx, ty = math.cos(rad), math.sin(rad)
        bank = []
        for i in candidates:
            a, b = segs[i]
            direction = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))
            if abs((direction - angle + 90.0) % 180.0 - 90.0) > 2.5:
                continue
            offset = ((a[1] + b[1]) * tx - (a[0] + b[0]) * ty) * scale / 2
            start = (a[0] * tx + a[1] * ty) * scale
            end = (b[0] * tx + b[1] * ty) * scale
            bank.append((offset, min(start, end), max(start, end), i))
        bank.sort()
        for j in range(len(bank) - 3):
            run = bank[j:j + 4]
            pitches = [right[0] - left[0] for left, right in zip(run, run[1:])]
            pitch = sum(pitches) / len(pitches)
            if min(pitches) < 0.20 or max(pitches) > 6.5:
                continue
            if max(pitches) - min(pitches) > max(0.06, 0.15 * pitch):
                continue
            if all(min(left[2], right[2]) > max(left[1], right[1]) for left, right in zip(run, run[1:])):
                dropped.update(stroke[3] for stroke in run)
    return dropped


def extract_section_primitives(
    dxf_path: Path,
    origin: Tuple[float, float],
    scale: float,
    bbox_local: Tuple[float, float, float, float],
    layer_substr: str = "",
    lw_filter: Optional[int] = None,
    arc_max_deg: float = 18.0,
    exclude_handles=(),
    *,
    exclude_boxes_local=(),
    auto_filter_uniform_lw=False,
    hatch_angles=(45.0, 135.0),
) -> List[Tuple[Tuple[float, float], Tuple[float, float]]]:
    """零丢失提取目标区域内全部 LINE / LWPOLYLINE(含圆弧凸度) / ARC 图元。
    严禁做 L > 1.0mm 过滤，保留所有 0.1mm 退刀槽、燕尾槽和 R0.2 小圆角。"""
    doc = ezdxf.readfile(dxf_path)
    ox, oy = origin
    xlo, ylo, xhi, yhi = bbox_local
    segs = []
    hatch_candidates = []

    def in_box(p):
        return xlo <= p[0] <= xhi and ylo <= p[1] <= yhi

    for e in doc.modelspace():
        if e.dxf.handle in exclude_handles:
            continue
        if layer_substr and layer_substr not in e.dxf.layer:
            continue
        if lw_filter is not None and getattr(e.dxf, "lineweight", -1) != lw_filter:
            continue
        t = e.dxftype()
        if t == "LINE":
            p1 = ((e.dxf.start.x - ox) / scale, (e.dxf.start.y - oy) / scale)
            p2 = ((e.dxf.end.x - ox) / scale, (e.dxf.end.y - oy) / scale)
            if in_box(p1) and in_box(p2) and math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                if auto_filter_uniform_lw:
                    hatch_candidates.append(len(segs))
                segs.append((p1, p2))
        elif t == "LWPOLYLINE":
            pts_raw = list(e.get_points("xyb"))
            if not pts_raw:
                continue
            pts = [((p[0] - ox) / scale, (p[1] - oy) / scale, p[2]) for p in pts_raw]
            if not all(in_box((p[0], p[1])) for p in pts):
                continue
            n = len(pts)
            m = n if e.closed else n - 1
            for i in range(m):
                x1, y1, bulge = pts[i]
                x2, y2, _ = pts[(i + 1) % n]
                if math.hypot(x2 - x1, y2 - y1) <= 1e-4:
                    continue
                if abs(bulge) < 1e-6:
                    if auto_filter_uniform_lw and n == 2 and not e.closed:
                        hatch_candidates.append(len(segs))
                    segs.append(((x1, y1), (x2, y2)))
                else:
                    theta = 4.0 * math.atan(bulge)
                    steps = max(2, int(math.ceil(abs(math.degrees(theta)) / arc_max_deg)))
                    dx, dy = x2 - x1, y2 - y1
                    chord = math.hypot(dx, dy)
                    r = chord / (2.0 * abs(math.sin(theta / 2.0)))
                    mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                    h = r * math.cos(theta / 2.0) * (1.0 if bulge > 0 else -1.0)
                    cx = mx - dy / chord * h
                    cy = my + dx / chord * h
                    a0 = math.atan2(y1 - cy, x1 - cx)
                    prev = (x1, y1)
                    for k in range(1, steps + 1):
                        a = a0 + theta * k / steps
                        cur = (cx + r * math.cos(a), cy + r * math.sin(a)) if k < steps else (x2, y2)
                        segs.append((prev, cur))
                        prev = cur
        elif t == "ARC":
            cx = (e.dxf.center.x - ox) / scale
            cy = (e.dxf.center.y - oy) / scale
            r = e.dxf.radius / scale
            a0 = e.dxf.start_angle
            a1 = e.dxf.end_angle
            if a1 < a0:
                a1 += 360.0
            span = a1 - a0
            steps = max(3, int(math.ceil(span / arc_max_deg)))
            pts = [
                (cx + r * math.cos(math.radians(a0 + span * k / steps)),
                 cy + r * math.sin(math.radians(a0 + span * k / steps)))
                for k in range(steps + 1)
            ]
            if all(in_box(p) for p in pts):
                for k in range(steps):
                    segs.append((pts[k], pts[k + 1]))
    if not exclude_boxes_local and not auto_filter_uniform_lw:
        return segs
    excluded = set()
    for xmin, ymin, xmax, ymax in exclude_boxes_local:
        excluded.update(i for i, segment in enumerate(segs)
                        if all(xmin <= x <= xmax and ymin <= y <= ymax for x, y in segment))
    if auto_filter_uniform_lw:
        excluded.update(_parallel_hatch_indices(segs, set(hatch_candidates) - excluded, scale, hatch_angles))
    return [segment for i, segment in enumerate(segs) if i not in excluded]


def _seg_intersection(a1, a2, b1, b2, eps=1e-5):
    x1, y1 = a1; x2, y2 = a2
    x3, y3 = b1; x4, y4 = b2
    denom = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(denom) < 1e-10:
        return None
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / denom
    u = -((x1 - x2) * (y1 - y3) - (y1 - y2) * (x1 - x3)) / denom
    if -eps <= t <= 1.0 + eps and -eps <= u <= 1.0 + eps:
        return t, u
    return None


def build_planar_arrangement(
    segs: List[Tuple[Tuple[float, float], Tuple[float, float]]],
    snap_tol: float = 0.04,
    bridge_gap: float = 0.22,
):
    """在所有 T 型接头与交叉点切分线段，合并近邻节点并桥接 PDF 量化微缝，提取全部极小 CCW 内面。"""
    n = len(segs)
    split_params = [{0.0, 1.0} for _ in range(n)]
    bboxes = [
        (min(a[0], b[0]) - snap_tol, min(a[1], b[1]) - snap_tol,
         max(a[0], b[0]) + snap_tol, max(a[1], b[1]) + snap_tol)
        for a, b in segs
    ]
    for i in range(n):
        a1, a2 = segs[i]
        bi = bboxes[i]
        la = math.hypot(a2[0] - a1[0], a2[1] - a1[1])
        if la < 1e-6:
            continue
        for j in range(i + 1, n):
            bj = bboxes[j]
            if bi[2] < bj[0] or bj[2] < bi[0] or bi[3] < bj[1] or bj[3] < bi[1]:
                continue
            b1, b2 = segs[j]
            for pt in (b1, b2):
                dx, dy = a2[0] - a1[0], a2[1] - a1[1]
                t = ((pt[0] - a1[0]) * dx + (pt[1] - a1[1]) * dy) / (la * la)
                if 1e-4 < t < 1.0 - 1e-4:
                    px, py = a1[0] + t * dx, a1[1] + t * dy
                    if math.hypot(pt[0] - px, pt[1] - py) <= snap_tol:
                        split_params[i].add(t)
            lb = math.hypot(b2[0] - b1[0], b2[1] - b1[1])
            if lb >= 1e-6:
                for pt in (a1, a2):
                    dx, dy = b2[0] - b1[0], b2[1] - b1[1]
                    u = ((pt[0] - b1[0]) * dx + (pt[1] - b1[1]) * dy) / (lb * lb)
                    if 1e-4 < u < 1.0 - 1e-4:
                        px, py = b1[0] + u * dx, b1[1] + u * dy
                        if math.hypot(pt[0] - px, pt[1] - py) <= snap_tol:
                            split_params[j].add(u)
            res = _seg_intersection(a1, a2, b1, b2, eps=1e-4)
            if res is not None:
                t, u = res
                if 1e-4 < t < 1.0 - 1e-4:
                    split_params[i].add(t)
                if 1e-4 < u < 1.0 - 1e-4:
                    split_params[j].add(u)

    sub_segs = []
    for i, (a1, a2) in enumerate(segs):
        ts = sorted(split_params[i])
        for k in range(len(ts) - 1):
            t0, t1 = ts[k], ts[k + 1]
            if t1 - t0 < 1e-5:
                continue
            p0 = (a1[0] + t0 * (a2[0] - a1[0]), a1[1] + t0 * (a2[1] - a1[1]))
            p1 = (a1[0] + t1 * (a2[0] - a1[0]), a1[1] + t1 * (a2[1] - a1[1]))
            if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-4:
                sub_segs.append((p0, p1))

    nodes: List[Tuple[float, float]] = []
    grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
    cell = snap_tol * 2.0

    def get_node(pt):
        gx, gy = int(math.floor(pt[0] / cell)), int(math.floor(pt[1] / cell))
        best_id, best_d = -1, snap_tol
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for nid in grid.get((gx + dx, gy + dy), ()):
                    d = math.hypot(nodes[nid][0] - pt[0], nodes[nid][1] - pt[1])
                    if d < best_d:
                        best_d = d
                        best_id = nid
        if best_id >= 0:
            return best_id
        nid = len(nodes)
        nodes.append(pt)
        grid[(gx, gy)].append(nid)
        return nid

    edges: Set[Tuple[int, int]] = set()
    for p0, p1 in sub_segs:
        u = get_node(p0)
        v = get_node(p1)
        if u != v:
            edges.add((min(u, v), max(u, v)))

    deg = defaultdict(int)
    for u, v in edges:
        deg[u] += 1; deg[v] += 1
    dangling = [u for u, d in deg.items() if d == 1]
    bridged = set()
    for i in range(len(dangling)):
        u = dangling[i]
        if u in bridged:
            continue
        best_v, best_d = -1, bridge_gap
        for j in range(i + 1, len(dangling)):
            v = dangling[j]
            if v in bridged:
                continue
            d = math.hypot(nodes[u][0] - nodes[v][0], nodes[u][1] - nodes[v][1])
            if d < best_d:
                best_d = d
                best_v = v
        if best_v >= 0:
            edges.add((min(u, best_v), max(u, best_v)))
            bridged.add(u); bridged.add(best_v)

    adj: Dict[int, List[Tuple[float, int]]] = defaultdict(list)
    for u, v in edges:
        ang_uv = math.atan2(nodes[v][1] - nodes[u][1], nodes[v][0] - nodes[u][0])
        ang_vu = math.atan2(nodes[u][1] - nodes[v][1], nodes[u][0] - nodes[v][0])
        adj[u].append((ang_uv, v))
        adj[v].append((ang_vu, u))
    for u in adj:
        adj[u].sort()

    visited_he: Set[Tuple[int, int]] = set()
    faces: List[Tuple[float, List[int]]] = []
    for u, v in list(edges):
        for start_he in ((u, v), (v, u)):
            if start_he in visited_he:
                continue
            cycle = []
            cur = start_he
            ok = True
            while cur not in visited_he:
                visited_he.add(cur)
                a, b = cur
                cycle.append(a)
                nbrs = [w for _, w in adj[b]]
                idx = nbrs.index(a)
                nxt_v = nbrs[(idx - 1) % len(nbrs)]
                cur = (b, nxt_v)
                if len(cycle) > 5000:
                    ok = False
                    break
            if ok and cur == start_he and len(cycle) >= 3:
                area2 = 0.0
                for i in range(len(cycle)):
                    x1, y1 = nodes[cycle[i]]
                    x2, y2 = nodes[cycle[(i + 1) % len(cycle)]]
                    area2 += x1 * y2 - x2 * y1
                if area2 > 0.5:
                    faces.append((area2 / 2.0, cycle))

    return nodes, edges, faces


def union_face_cycles(cycles):
    """Cancel shared edges and require one unbranched exterior cycle."""
    boundary = set()
    for cycle in cycles:
        for a, b in zip(cycle, cycle[1:] + cycle[:1]):
            if (b, a) in boundary:
                boundary.remove((b, a))
            else:
                boundary.add((a, b))
    successors = dict(boundary)
    if not boundary or len(successors) != len(boundary) or set(successors) != set(successors.values()):
        raise ValueError("子面边界未形成一个闭合轮廓")
    start = min(successors)
    cycle = [start]
    cur = successors[start]
    while cur != start:
        cycle.append(cur)
        cur = successors[cur]
    if len(cycle) < 3 or len(cycle) != len(boundary):
        raise ValueError("子面有多个外边界或孔洞，需显式区分各材料区域")
    return cycle


def point_in_poly(pt: Tuple[float, float], poly: List[Tuple[float, float]]) -> bool:
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if ((y1 > y) != (y2 > y)) and (x < (x2 - x1) * (y - y1) / (y2 - y1 + 1e-18) + x1):
            inside = not inside
    return inside


def _dp_open(pts: List[Tuple[float, float]], tol: float) -> List[Tuple[float, float]]:
    if len(pts) <= 2:
        return pts
    p0, p1 = pts[0], pts[-1]
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    L = math.hypot(dx, dy)
    best_i, best_d = -1, -1.0
    for i in range(1, len(pts) - 1):
        if L < 1e-9:
            d = math.hypot(pts[i][0] - p0[0], pts[i][1] - p0[1])
        else:
            d = abs(dy * pts[i][0] - dx * pts[i][1] + p1[0] * p0[1] - p1[1] * p0[0]) / L
        if d > best_d:
            best_d = d
            best_i = i
    if best_d > tol:
        left = _dp_open(pts[:best_i + 1], tol)
        right = _dp_open(pts[best_i:], tol)
        return left[:-1] + right
    return [p0, p1]


def simplify_collinear(poly: List[Tuple[float, float]], tol: float = 0.008) -> List[Tuple[float, float]]:
    """有界闭合 Douglas-Peucker 简化：数学保证每个原始顶点误差 <= tol mm，绝不侵蚀 R0.2 圆角或微槽。"""
    n = len(poly)
    if n <= 3:
        return list(poly)
    i0 = max(range(n), key=lambda i: (poly[i][0], poly[i][1]))
    i1 = max(range(n), key=lambda i: math.hypot(poly[i][0] - poly[i0][0], poly[i][1] - poly[i0][1]))
    if i1 == i0:
        return list(poly)
    if i0 < i1:
        h1 = poly[i0:i1 + 1]
        h2 = poly[i1:] + poly[:i0 + 1]
    else:
        h1 = poly[i1:i0 + 1]
        h2 = poly[i0:] + poly[:i1 + 1]
    s1 = _dp_open(h1, tol)
    s2 = _dp_open(h2, tol)
    res = s1[:-1] + s2[:-1]
    out = []
    for p in res:
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > 1e-3:
            out.append(p)
    if len(out) > 2 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= 1e-3:
        out.pop()
    return out


def extract_open_chains(nodes, all_edges, used_edges) -> List[List[Tuple[float, float]]]:
    """将剩余非闭合投影边（油孔口相贯线、内孔台阶投影、花键退刀、齿顶线）拼接为极大折线链。"""
    rem = set(all_edges) - set(used_edges)
    adj = defaultdict(list)
    for u, v in rem:
        adj[u].append(v)
        adj[v].append(u)

    visited = set()
    chains = []

    def walk(start_u, next_v):
        path = [start_u, next_v]
        visited.add((min(start_u, next_v), max(start_u, next_v)))
        cur = next_v
        while len(adj[cur]) == 2:
            n0, n1 = adj[cur]
            nxt = n1 if n0 == path[-2] else n0
            ek = (min(cur, nxt), max(cur, nxt))
            if ek in visited:
                break
            visited.add(ek)
            path.append(nxt)
            cur = nxt
        return path

    for u in sorted(adj.keys()):
        if len(adj[u]) != 2:
            for v in adj[u]:
                if (min(u, v), max(u, v)) not in visited:
                    chains.append([nodes[i] for i in walk(u, v)])

    for u, v in sorted(rem):
        if (min(u, v), max(u, v)) not in visited:
            chains.append([nodes[i] for i in walk(u, v)])

    return chains


def simplify_open_chain(pts: List[Tuple[float, float]], tol: float = 0.015) -> List[Tuple[float, float]]:
    if len(pts) <= 2:
        return list(pts)
    return _dp_open(pts, tol)
