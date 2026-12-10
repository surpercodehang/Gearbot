import math
from typing import Any, Dict, List, Tuple


def _dist_pt_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _match_when(x: float, y: float, when: Dict[str, Any]) -> bool:
    if not when:
        return True
    ay = abs(y)
    if "x" in when:
        lo, hi = when["x"]
        if not (lo <= x <= hi):
            return False
    if "y" in when:
        lo, hi = when["y"]
        if not (lo <= y <= hi):
            return False
    if "ay" in when:
        lo, hi = when["ay"]
        if not (lo <= ay <= hi):
            return False
    if "near_seg" in when:
        x1, y1, x2, y2, tol = when["near_seg"]
        if _dist_pt_seg(x, y, x1, y1, x2, y2) >= tol:
            return False
    return True


def _apply_delta(base_val: float, rule: Dict[str, Any], y: float) -> str:
    base_str = f"{base_val:.4f}"
    if "radial_delta" in rule:
        expr = str(rule["radial_delta"]).strip()
        if expr in ("0", "0.0", ""):
            return base_str
        s = "+" if y >= 0 else "-"
        return f"{base_str}{s}({expr})"
    expr = str(rule.get("delta", "0")).strip()
    if expr in ("0", "0.0", ""):
        return base_str
    if expr.startswith("+") or expr.startswith("-"):
        return f"{base_str}{expr}"
    return f"{base_str}+({expr})"


def evaluate_deform(x: float, y: float, deform_cfg: Dict[str, Any]) -> Tuple[str, str]:
    """声明式连续变形场：在名义参数下 dx==0、dy==0 恒成立，改参后按区域平滑驱动零丢失轮廓。"""
    fx = f"{x:.4f}"
    fy = f"{y:.4f}"

    for rule in deform_cfg.get("dx_rules", []):
        if "default" in rule:
            fx = _apply_delta(x, {"delta": rule["default"]}, y)
            break
        if _match_when(x, y, rule.get("when", {})):
            fx = _apply_delta(x, rule, y)
            break

    for rule in deform_cfg.get("dy_rules", []):
        if "default" in rule:
            fy = _apply_delta(y, {"delta": rule["default"]}, y)
            break
        if _match_when(x, y, rule.get("when", {})):
            fy = _apply_delta(y, rule, y)
            break

    return (fx, fy)
