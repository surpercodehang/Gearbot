import math
from pathlib import Path
from typing import Any, Dict
import ezdxf
from .loop_extractor import extract_section_primitives

def _dist_pt_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _geometry_residual_gate(raw_dxf: Path, out_dxf: Path, spec: Dict[str, Any]) -> Dict[str, Any]:
    """门禁 1：原图轮廓零丢失精度残差审计（P50 / P95 / P99 / Max mm）。"""
    ga = spec.get("verify", {}).get("geometry_audit")
    if not ga:
        return {"skipped": True, "pass": True}
    raw_circles = []
    if any(region.get("include_circles") for region in (ga if isinstance(ga,list) else [ga])):
        from features import split_circles
        raw = ezdxf.readfile(raw_dxf).modelspace()
        raw_circles = [(c, [c], c.dxf.center.x, c.dxf.center.y, c.dxf.radius) for c in raw.query("CIRCLE")]
        for _,entities,((x0,y0),(x1,y1)) in split_circles(raw):
            raw_circles.append((entities[0],entities,(x0+x1)/2,(y0+y1)/2,(x1-x0)/2))
    doc = ezdxf.readfile(out_dxf)
    if isinstance(ga,list):
        regions = [_audit_view(raw_dxf,doc,raw_circles,spec,region) for region in ga]
        return {"pass":bool(regions) and all(r["pass"] for r in regions),"regions":regions}
    return _audit_view(raw_dxf,doc,raw_circles,spec,ga)


def _audit_view(raw_dxf,doc,raw_circles,spec,ga):
    v = spec["views"][ga["view"]]
    ox, oy, sc = v["ox"], v["oy"], v["scale"]
    xmin,ymin,xmax,ymax = ga["bbox_local"]
    reverse_limits = {
        (metric, units): float(ga[key])
        for metric in ("p50", "p95", "p99", "max")
        for units in ("mm", "sheet_mm")
        if (key := f"max_rev_{metric}_{units}") in ga
    }
    bidirectional = bool(ga.get("bidirectional") or reverse_limits)
    circles,exclude = [],set()
    for e,entities,cx,cy,r in (raw_circles if ga.get("include_circles") else []):
        if ga.get("layer_substr","") not in e.dxf.layer or (ga.get("lw_filter") is not None and e.dxf.get("lineweight",-1)!=ga["lw_filter"]):
            continue
        x,y,rad=(cx-ox)/sc,(cy-oy)/sc,r/sc
        if xmin<=x-rad and x+rad<=xmax and ymin<=y-rad and y+rad<=ymax:
            circles.append((x,y,rad))
            exclude.update(entity.dxf.handle for entity in entities)
    orig_segs = extract_section_primitives(
        raw_dxf,
        origin=(v["ox"], v["oy"]),
        scale=v["scale"],
        bbox_local=tuple(ga["bbox_local"]),
        layer_substr=ga.get("layer_substr", ""),
        lw_filter=ga.get("lw_filter"),
        arc_max_deg=float(ga.get("arc_max_deg", 20.0)),
        exclude_handles=exclude,
        exclude_boxes_local=ga.get("exclude_boxes_local", ()),
        auto_filter_uniform_lw=ga.get("auto_filter_uniform_lw", False),
        hatch_angles=ga.get("hatch_angles", (45.0, 135.0)),
    )
    param_segs = []
    output_circles = []
    for e in doc.modelspace():
        if e.dxf.layer not in ("PARAM_OUTLINE", "PARAM_THIN"):
            continue
        t = e.dxftype()
        if t == "CIRCLE":
            output_circles.append(((e.dxf.center.x-ox)/sc,(e.dxf.center.y-oy)/sc,e.dxf.radius/sc))
        elif t == "LINE":
            p1 = ((e.dxf.start.x - ox) / sc, (e.dxf.start.y - oy) / sc)
            p2 = ((e.dxf.end.x - ox) / sc, (e.dxf.end.y - oy) / sc)
            param_segs.append((p1, p2))
        elif bidirectional and (t == "ARC" or (t == "LWPOLYLINE" and e.has_arc)):
            from ezdxf.path import make_path
            pts = [((p.x - ox) / sc, (p.y - oy) / sc)
                   for p in make_path(e).flattening(distance=0.005 * sc)]
            param_segs.extend(zip(pts, pts[1:]))
        elif t == "LWPOLYLINE":
            pts = [((p[0] - ox) / sc, (p[1] - oy) / sc) for p in e.get_points("xy")]
            n = len(pts)
            for i in range(n if e.closed else n - 1):
                param_segs.append((pts[i], pts[(i + 1) % n]))

    if bidirectional:
        param_segs = [(a, b) for a, b in param_segs
                      if all(xmin <= x <= xmax and ymin <= y <= ymax for x, y in (a, b))]
        output_circles = [(x, y, r) for x, y, r in output_circles
                          if xmin <= x-r and x+r <= xmax and ymin <= y-r and y+r <= ymax]
    if (circles and not output_circles) or (orig_segs and not param_segs):
        return {"view":ga["view"],"pass":False,"reason":"核对区域缺少对应的参数轮廓"}
    forward = _residual_samples(orig_segs, circles, param_segs, output_circles)
    n = len(forward)
    stats = _residual_stats(forward)

    max_p50 = float(ga.get("max_p50_mm", 0.02))
    max_p99 = float(ga.get("max_p99_mm", 0.10))
    ok = n > 0 and stats["p50"] <= max_p50 and stats["p99"] <= max_p99
    print(f"[verify][门禁1-几何精度] 原图图元={n}, P50={stats['p50']:.5f}mm (<= {max_p50}), "
          f"P95={stats['p95']:.5f}mm, P99={stats['p99']:.5f}mm (<= {max_p99}), "
          f"Max={stats['max']:.5f}mm -> {'PASS' if ok else 'FAIL'}")
    result = {"view":ga["view"],"pass":ok,"count":n,"circles":len(circles),**stats}
    if not bidirectional:
        return result
    if not ga.get("include_circles"):
        output_circles = []
    result["worst"] = _worst_samples(forward, ox, oy, sc)
    if (param_segs and not orig_segs) or (output_circles and not circles):
        return {**result, "pass":False, "reason":"参数轮廓缺少同类原图证据，无法反向核对"}
    reverse = _residual_samples(param_segs, output_circles, orig_segs, circles, endpoints=True)
    rev = _residual_stats(reverse)
    rev_sheet = {metric: value * sc for metric, value in rev.items()}
    units_stats = {"mm":rev, "sheet_mm":rev_sheet}
    failed = [f"max_rev_{metric}_{units}" for (metric, units), limit in reverse_limits.items()
              if units_stats[units][metric] > limit]
    result["reverse"] = {**rev, "count":len(reverse), "sheetMm":rev_sheet,
                         "failedLimits":failed, "worst":_worst_samples(reverse, ox, oy, sc)}
    result["pass"] = ok and bool(reverse) and not failed
    print(f"[verify][门禁1-反向几何精度] 样本={len(reverse)}, P95={rev_sheet['p95']:.5f} 图面mm"
          f" -> {'FAIL' if failed or not reverse else 'PASS'}")
    return result


def _residual_samples(segs, circles, target_segs, target_circles, *, endpoints=False):
    residuals = [(min(math.hypot(cx-x, cy-y) + abs(r-rad) for x, y, rad in target_circles), cx, cy)
                 for cx, cy, r in circles]
    for a, b in segs:
        centre = ((a[0]+b[0])/2, (a[1]+b[1])/2)
        for x, y in ((a, centre, b) if endpoints else (centre,)):
            distance = min(_dist_pt_seg(x, y, p[0], p[1], q[0], q[1]) for p, q in target_segs)
            residuals.append((distance, x, y))
    return sorted(residuals)


def _residual_stats(samples):
    n = len(samples)
    stats = {f"p{p}": samples[int(n*p/100)][0] if n else 0.0 for p in (50, 95, 99)}
    return {**stats, "max": samples[-1][0] if n else 0.0}


def _worst_samples(samples, ox, oy, scale):
    return [{"residualMm":d, "local":[x, y], "sheet":[ox+x*scale, oy+y*scale]}
            for d, x, y in reversed(samples[-5:])]
