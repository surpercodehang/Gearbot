import ast
from functools import lru_cache
import io
import json
import math
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import ENGINE_DIR
from .cad_tools import ACCORE_EXE, ensure_engine_dll, run_accore
from geometry_roles import classify_entity
import ezdxf
from ezdxf.entities import factory
from ezdxf.lldxf.extendedtags import ExtendedTags


def _deg_sin(d: float) -> float:
    return math.sin(math.radians(d))


def _deg_cos(d: float) -> float:
    return math.cos(math.radians(d))


def _deg_tan(d: float) -> float:
    return math.tan(math.radians(d))


_SAFE_BASE: Dict[str, Any] = {
    "sin": _deg_sin,
    "cos": _deg_cos,
    "tan": _deg_tan,
    "sqrt": math.sqrt,
    "abs": abs,
    "pi": math.pi,
}
_SAFE_FUNCS = ("sin", "cos", "tan", "sqrt", "abs")
_ALLOWED_AST = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Name, ast.Load, ast.Constant,
    ast.Call, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd,
)
_EMPTY_BUILTINS = {"__builtins__": {}}


@lru_cache(maxsize=16384)
def _compile_expr(expr: str):
    tree = ast.parse(expr, mode="eval")
    nodes = list(ast.walk(tree))
    if len(nodes) > 512 or any(not isinstance(n, _ALLOWED_AST) for n in nodes):
        raise ValueError("参数表达式只能包含数值、参数名和算术。")
    names = []
    seen = set()
    for n in nodes:
        if isinstance(n, ast.Name):
            if n.id not in _SAFE_BASE and n.id not in seen:
                seen.add(n.id)
                names.append(n.id)
        elif isinstance(n, ast.Constant) and type(n.value) not in (int, float):
            raise ValueError("参数表达式中的常量必须为数字。")
        elif isinstance(n, ast.Call) and (
            not isinstance(n.func, ast.Name) or n.func.id not in _SAFE_FUNCS or len(n.args) != 1
        ):
            raise ValueError("无效的参数函数。")
    return compile(tree, "<cad-formula>", "eval"), tuple(names)


def eval_expr(expr: str, env: Dict[str, float]) -> float:
    code, names = _compile_expr(expr)
    if not names:
        return float(eval(code, _EMPTY_BUILTINS, _SAFE_BASE))
    safe = _SAFE_BASE.copy()
    for name in names:
        try:
            safe[name] = env[name]
        except KeyError:
            raise ValueError("未知参数：" + name) from None
    return float(eval(code, _EMPTY_BUILTINS, safe))


def is_parametric(expr: Any) -> bool:
    if isinstance(expr, (int, float)):
        return False
    return any(ch.isalpha() or ch == "_" for ch in str(expr))


def fmt_num(v: float) -> str:
    if abs(v) < 1e-12:
        return "0"
    return f"{v:.12f}".rstrip("0").rstrip(".")


_OBJECTS_SEC_RE = re.compile(r"(?m)^[ \t]*0\r?\nSECTION\r?\n[ \t]*2\r?\nOBJECTS\r?\n")
_ENDSEC_RE = re.compile(r"(?m)^[ \t]*0\r?\nENDSEC\r?\n")
_ACDBASSOC_OBJ_RE = re.compile(
    r"(?m)^[ \t]*0\r?\nACDBASSOC[A-Z0-9_]*\r?\n(?:(?![ \t]*0\r?$)[^\r\n]*\r?\n[^\r\n]*\r?\n)*"
)


def strip_assoc_objects_dxf(path: Path) -> str:
    """Strip AutoCAD internal ACDBASSOC* records from the OBJECTS section for fast read-only inspection."""
    text = Path(path).read_text("utf-8", errors="ignore")
    m_start = _OBJECTS_SEC_RE.search(text)
    if not m_start:
        return text
    m_end = _ENDSEC_RE.search(text, m_start.end())
    if not m_end:
        return text
    objects_body = text[m_start.end():m_end.start()]
    if "ACDBASSOC" not in objects_body:
        return text
    cleaned = _ACDBASSOC_OBJ_RE.sub("", objects_body)
    return text[:m_start.end()] + cleaned + text[m_end.start():]


def read_dxf_fast(path: Path, lock=None):
    """Read an AutoCAD-exported DXF while skipping unused ACDBASSOC* solver objects."""
    try:
        cleaned = strip_assoc_objects_dxf(path)
        if lock is not None:
            with lock:
                return ezdxf.read(io.StringIO(cleaned))
        return ezdxf.read(io.StringIO(cleaned))
    except (OSError, ezdxf.DXFError, ValueError):
        if lock is not None:
            with lock:
                return ezdxf.readfile(path)
        return ezdxf.readfile(path)


class ParametricDrawingBuilder:
    def __init__(self, base_dxf: Path, doc=None):
        self.doc = doc if doc is not None else ezdxf.readfile(base_dxf)
        self.msp = self.doc.modelspace()
        self.vars_list: List[Dict[str, Any]] = []
        self.audit_vars: List[Dict[str, Any]] = []
        self.fixed_outline_handles: List[str] = []
        self.env: Dict[str, float] = {}
        self.bind_vertices: List[Dict[str, Any]] = []
        self.bind_circles: List[Dict[str, Any]] = []
        self.hatches: List[Dict[str, Any]] = []
        self.dims: List[Dict[str, Any]] = []
        self.dim_breaks: List[Dict[str, Any]] = []
        self.tol_vars: Dict[str, Dict[str, Any]] = {}
        self.dim_tol_bindings: List[Dict[str, Any]] = []
        self.metadata: Dict[str, Any] = {
            "schema_version": "2.0",
            "tolerances": [],
            "dim_tol_bindings": [],
            "dim_text_positions": [],
            "dim_guides": {},
            "views": {},
            "part_3d": {},
        }
        self._has_tol_state = False
        self._ensure_standard_styles()

    def _ensure_standard_styles(self):
        for lname, color, lw in [
            ("PARAM_OUTLINE", 7, 30),
            ("PARAM_THIN", 8, 13),
            ("PARAM_CENTER", 1, 9),
            ("PARAM_HATCH", 8, 9),
            ("PARAM_DIM", 7, 13),
            ("PARAM_ZH_TEXT", 7, 13),
            ("Defpoints", 7, -3),
        ]:
            if lname not in self.doc.layers:
                self.doc.layers.add(lname, color=color, lineweight=lw)

        if "CENTER2" not in self.doc.linetypes:
            try:
                # 公制标准 CENTER2（长划 12.7mm、空 3.175mm、短划 1.5875mm、空 3.175mm），避免过密糊成实线
                self.doc.linetypes.add("CENTER2", pattern=[19.05, 12.7, -3.175, 1.5875, -3.175])
            except Exception:
                pass

        if "PHANTOM2" not in self.doc.linetypes:
            # 局部视图范围圆使用一长两短的双点划线。
            self.doc.linetypes.add("PHANTOM2", pattern=[1.50, 0.72, -0.15, 0.16, -0.15, 0.16, -0.16])

        # 国标机械工程中文字体样式：gbenor.shx + gbcbig.shx
        if "GB_ZH" not in self.doc.styles:
            self.doc.styles.add(
                "GB_ZH",
                font="gbenor.shx",
                dxfattribs={
                    "bigfont": "gbcbig.shx",
                    "width": 0.85,
                },
            )

        if "PARAM_DIMSTYLE" not in self.doc.dimstyles:
            ds = self.doc.dimstyles.add("PARAM_DIMSTYLE")
            ds.dxf.dimtxsty = "Standard"
            ds.dxf.dimdsep = ord(".")
            ds.dxf.dimclrd = 7
            ds.dxf.dimclre = 7
            ds.dxf.dimclrt = 7
            ds.dxf.dimtxt = 2.5
            ds.dxf.dimasz = 1.8
            ds.dxf.dimtad = 1
            ds.dxf.dimzin = 0

    def add_var(self, name: str, value: float, expr: Optional[str] = None):
        if name in self.env:
            raise ValueError(f"设计变量名称重复：{name}")
        if expr is not None:
            value = eval_expr(expr, self.env)
        self.env[name] = float(value)
        item: Dict[str, Any] = {"name": name, "value": float(value)}
        if expr is not None:
            item["expr"] = expr
        self.vars_list.append(item)

    def ensure_tol_state(self, default_state: float = 0.5):
        if not self._has_tol_state:
            self.add_var("Tol_State", float(default_state))
            self._has_tol_state = True

    def add_tol_var(
        self,
        name: str,
        tol_mode: str,
        min_val: Optional[float] = None,
        max_val: Optional[float] = None,
        nominal: Optional[float] = None,
        es: Optional[float] = None,
        ei: Optional[float] = None,
        fit_code: Optional[str] = None,
        feature: Optional[str] = None,
        desc: Optional[str] = None,
        default_tol_state: float = 0.5,
    ):
        """注册工业级带公差参数：
        - limits 模式：暴露 <name>_Max / <name>_Min + 派生 <name> = Min + Tol_State*(Max - Min)
        - deviation 模式：暴露 <name>_Nom / <name>_ES / <name>_EI + 派生 <name> = Nom + EI + Tol_State*(ES - EI)
        """
        self.ensure_tol_state(default_tol_state)
        if tol_mode == "limits":
            if min_val is None or max_val is None:
                raise ValueError(f"参数 {name} (limits 模式) 必须同时提供 min 和 max")
            v_min, v_max = float(min_val), float(max_val)
            max_var, min_var = f"{name}_Max", f"{name}_Min"
            self.add_var(max_var, v_max)
            self.add_var(min_var, v_min)
            expr = f"{min_var}+Tol_State*({max_var}-{min_var})"
            self.add_var(name, 0.0, expr=expr)
            rec = {
                "name": name,
                "tol_mode": "limits",
                "min": v_min,
                "max": v_max,
                "nominal": (v_min + v_max) / 2.0,
                "es": (v_max - v_min) / 2.0,
                "ei": -(v_max - v_min) / 2.0,
                "max_var": max_var,
                "min_var": min_var,
                "value_var": name,
                "fit_code": fit_code or "",
                "feature": feature or "",
                "desc": desc or "",
            }
        elif tol_mode == "deviation":
            if nominal is None or es is None or ei is None:
                raise ValueError(f"参数 {name} (deviation 模式) 必须提供 nominal, es, ei")
            v_nom, v_es, v_ei = float(nominal), float(es), float(ei)
            nom_var, es_var, ei_var = f"{name}_Nom", f"{name}_ES", f"{name}_EI"
            self.add_var(nom_var, v_nom)
            self.add_var(es_var, v_es)
            self.add_var(ei_var, v_ei)
            expr = f"{nom_var}+{ei_var}+Tol_State*({es_var}-{ei_var})"
            self.add_var(name, 0.0, expr=expr)
            rec = {
                "name": name,
                "tol_mode": "deviation",
                "nominal": v_nom,
                "es": v_es,
                "ei": v_ei,
                "min": v_nom + v_ei,
                "max": v_nom + v_es,
                "nom_var": nom_var,
                "es_var": es_var,
                "ei_var": ei_var,
                "value_var": name,
                "fit_code": fit_code or "",
                "feature": feature or "",
                "desc": desc or "",
            }
        else:
            raise ValueError(f"未知 tol_mode: {tol_mode}")
        self.tol_vars[name] = rec
        self.metadata["tolerances"].append(rec)

    def erase_in_boxes(
        self,
        boxes: List[Tuple[float, float, float, float]],
        layers: Optional[set] = None,
        keep_handles: Optional[set] = None,
        max_entity_span: Optional[float] = None,
        exclude_param_layers: bool = True,
        exclude_lineweights: Optional[set] = None,
        include_lineweights: Optional[set] = None,
    ) -> int:
        keep_handles = keep_handles or set()
        ex_lw = set(exclude_lineweights) if exclude_lineweights else set()
        in_lw = set(include_lineweights) if include_lineweights else None
        to_del = []
        for e in list(self.msp):
            if e.dxf.handle in keep_handles:
                continue
            if exclude_param_layers and e.dxf.layer.startswith("PARAM_"):
                continue
            if layers is not None and e.dxf.layer not in layers:
                continue
            ew = int(getattr(e.dxf, "lineweight", -1))
            if in_lw is not None:
                if ew not in in_lw:
                    continue
            elif ex_lw and ew in ex_lw:
                continue
            pts = self._entity_sample_points(e)
            if not pts:
                continue
            cx = sum(p[0] for p in pts) / len(pts)
            cy = sum(p[1] for p in pts) / len(pts)
            minx = min(p[0] for p in pts); maxx = max(p[0] for p in pts)
            miny = min(p[1] for p in pts); maxy = max(p[1] for p in pts)
            span_x = maxx - minx
            span_y = maxy - miny
            if max_entity_span is not None and max(span_x, span_y) > max_entity_span:
                continue
            for (x0, y0, x1, y1) in boxes:
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    if span_x <= (x1 - x0) * 1.15 and span_y <= (y1 - y0) * 1.15:
                        to_del.append(e)
                        break
        for e in to_del:
            self.msp.delete_entity(e)
        return len(to_del)

    @staticmethod
    def _point_in_polygon(px: float, py: float, poly: List[Tuple[float, float]]) -> bool:
        inside = False
        n = len(poly)
        j = n - 1
        for i in range(n):
            xi, yi = poly[i]
            xj, yj = poly[j]
            if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) + 1e-18) + xi):
                inside = not inside
            j = i
        return inside

    def erase_in_polygons(
        self,
        polygons: List[List[Tuple[float, float]]],
        layers: Optional[set] = None,
        exclude_param_layers: bool = True,
        exclude_lineweights: Optional[set] = None,
        include_lineweights: Optional[set] = None,
    ) -> int:
        """按多边形边界精确擦除旧图元（支持斜边裁切与线宽白名单，避免误伤相邻花键/箭头/引线）。"""
        ex_lw = set(exclude_lineweights) if exclude_lineweights else set()
        in_lw = set(include_lineweights) if include_lineweights else None
        poly_bounds = [
            (min(p[0] for p in poly), min(p[1] for p in poly), max(p[0] for p in poly), max(p[1] for p in poly))
            for poly in polygons
        ]
        to_del = []
        for e in list(self.msp):
            if exclude_param_layers and e.dxf.layer.startswith("PARAM_"):
                continue
            if layers is not None and e.dxf.layer not in layers:
                continue
            ew = int(getattr(e.dxf, "lineweight", -1))
            if in_lw is not None:
                if ew not in in_lw:
                    continue
            elif ex_lw and ew in ex_lw:
                continue
            pts = self._entity_sample_points(e)
            if not pts:
                continue
            cx = sum(p[0] for p in pts) / len(pts)
            cy = sum(p[1] for p in pts) / len(pts)
            span_x = max(p[0] for p in pts) - min(p[0] for p in pts)
            span_y = max(p[1] for p in pts) - min(p[1] for p in pts)
            for poly, (x0, y0, x1, y1) in zip(polygons, poly_bounds):
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    if span_x <= (x1 - x0) * 1.15 and span_y <= (y1 - y0) * 1.15:
                        if self._point_in_polygon(cx, cy, poly):
                            to_del.append(e)
                            break
        for e in to_del:
            self.msp.delete_entity(e)
        return len(to_del)

    def erase_isolated_specks(
        self,
        max_span: float = 0.12,
        min_neighbor_dist: float = 1.5,
    ) -> int:
        """通用 PDF 转曲孤立微杂点自动清除：
        仅当图元最大外包跨度 <= max_span (默认 0.12 mm，远小于工程小数点 ~0.63 mm)
        且在 min_neighbor_dist (默认 1.5 mm) 半径内无任何其他有效图元顶点时，判定为孤立杂点并移除。
        """
        candidates = []
        grid: Dict[Tuple[int, int], List[Tuple[int, float, float]]] = {}
        cell = max(min_neighbor_dist, 0.5)
        for idx, e in enumerate(list(self.msp)):
            if e.dxf.layer.startswith("PARAM_"):
                continue
            pts = self._entity_sample_points(e)
            if not pts:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            span = max(max(xs) - min(xs), max(ys) - min(ys))
            cx = (min(xs) + max(xs)) / 2.0
            cy = (min(ys) + max(ys)) / 2.0
            for px, py in pts:
                gx, gy = int(math.floor(px / cell)), int(math.floor(py / cell))
                grid.setdefault((gx, gy), []).append((idx, px, py))
            if span <= max_span and e.dxftype() in ("LINE", "LWPOLYLINE", "POINT", "SOLID"):
                candidates.append((idx, e, cx, cy))

        r2 = min_neighbor_dist * min_neighbor_dist
        to_del = []
        for idx, e, cx, cy in candidates:
            gx, gy = int(math.floor(cx / cell)), int(math.floor(cy / cell))
            has_neighbor = False
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for oidx, px, py in grid.get((gx + dx, gy + dy), ()):
                        if oidx != idx and (px - cx) ** 2 + (py - cy) ** 2 <= r2:
                            has_neighbor = True
                            break
                    if has_neighbor:
                        break
                if has_neighbor:
                    break
            if not has_neighbor:
                to_del.append(e)
        for e in to_del:
            self.msp.delete_entity(e)
        return len(to_del)

    def erase_circles_near(
        self,
        cx: float,
        cy: float,
        diameters: List[float],
        center_tol: float = 1.5,
        dia_tol: float = 0.25,
        layers: Optional[set] = None,
    ) -> int:
        to_del = []
        for e in list(self.msp):
            if e.dxftype() != "CIRCLE":
                continue
            if e.dxf.layer.startswith("PARAM_"):
                continue
            if layers is not None and e.dxf.layer not in layers:
                continue
            if abs(e.dxf.center.x - cx) < center_tol and abs(e.dxf.center.y - cy) < center_tol:
                dia = e.dxf.radius * 2.0
                if any(abs(dia - target) < dia_tol for target in diameters):
                    to_del.append(e)
        for e in to_del:
            self.msp.delete_entity(e)
        return len(to_del)

    def erase_mtext_red_markups(self) -> int:
        """通用 PDF 审核批注清除：移除红色批注、灰底 SOLID 遮罩、PDF_*_文字层 MTEXT 及红框/红删除线。"""
        to_del = []
        mtext_pts = []
        for e in list(self.msp):
            t = e.dxftype()
            lay = e.dxf.layer
            if lay.startswith("PARAM_"):
                continue
            tc = getattr(e.dxf, "true_color", None)
            col = getattr(e.dxf, "color", 256)
            is_red = False
            if tc is not None:
                r = (tc >> 16) & 0xFF
                g = (tc >> 8) & 0xFF
                b = tc & 0xFF
                if r > 120 and g < 100 and b < 100:
                    is_red = True
            if col in (1, 11, 22):
                is_red = True
            if t == "MTEXT" and ("文字" in lay or lay == "PDF_文字"):
                to_del.append(e)
                mtext_pts.append((e.dxf.insert.x, e.dxf.insert.y))
            elif is_red:
                to_del.append(e)
        if mtext_pts:
            for e in list(self.msp):
                if e in to_del:
                    continue
                if e.dxftype() == "SOLID" and ("实体填充" in e.dxf.layer or "PDF_" in e.dxf.layer):
                    vs = [e.dxf.vtx0, e.dxf.vtx1, e.dxf.vtx2, e.dxf.vtx3]
                    xs = [v.x for v in vs]; ys = [v.y for v in vs]
                    x0, x1 = min(xs) - 5.0, max(xs) + 45.0
                    y0, y1 = min(ys) - 5.0, max(ys) + 5.0
                    if any(x0 <= mx <= x1 and y0 <= my <= y1 for mx, my in mtext_pts):
                        to_del.append(e)
        for e in to_del:
            self.msp.delete_entity(e)
        return len(to_del)

    def apply_translation(
        self,
        zh: str,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        height: float = 2.5,
        width: Optional[float] = None,
        insert: Optional[Tuple[float, float]] = None,
        attachment: int = 1,
        max_stroke_len: Optional[float] = 10.0,
        layers: Optional[set] = None,
        style: str = "GB_ZH",
        layer: str = "PARAM_ZH_TEXT",
        color: int = 7,
        line_spacing: float = 1.0,
        erase_strokes: bool = True,
        mode: str = "stroked",
        match: Optional[str] = None,
    ) -> int:
        """将图纸中的转曲英文句段或原生英文 TEXT/MTEXT 替换为国标中文字体 MTEXT。
        - stroked 模式：安全擦除 bbox 内短笔画矢量字（max_stroke_len 保护图框/表格线/长引线），在原位写入自动换行中文 MTEXT。
        - native_replace 模式：直接替换匹配的原生 TEXT/MTEXT 并切换至 GB_ZH 样式。"""
        if mode == "native_replace":
            replaced = 0
            for e in list(self.msp):
                if e.dxftype() not in ("TEXT", "MTEXT"):
                    continue
                txt = e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
                if match and match not in txt:
                    continue
                if bbox is not None:
                    p = e.dxf.insert
                    if not (bbox[0] <= p.x <= bbox[2] and bbox[1] <= p.y <= bbox[3]):
                        continue
                if e.dxftype() == "MTEXT":
                    e.text = zh.replace("\n", "\\P")
                    e.dxf.style = style
                else:
                    e.dxf.text = zh
                    e.dxf.style = style
                replaced += 1
            return replaced

        erased = 0
        if bbox is not None and erase_strokes:
            erased = self.erase_in_boxes(
                [bbox],
                layers=layers,
                max_entity_span=max_stroke_len,
                exclude_param_layers=True,
            )

        if insert is None:
            if bbox is None:
                raise ValueError("apply_translation 需要提供 bbox 或 insert 坐标")
            x0, y0, x1, y1 = bbox
            if attachment == 1:  # Top-Left
                insert = (x0, y1)
            elif attachment == 2:  # Top-Center
                insert = ((x0 + x1) / 2.0, y1)
            elif attachment == 4:  # Middle-Left
                insert = (x0, (y0 + y1) / 2.0)
            elif attachment == 5:  # Middle-Center
                insert = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
            elif attachment == 7:  # Bottom-Left
                insert = (x0, y0)
            else:
                insert = (x0, y1)

        if width is None and bbox is not None:
            width = max(5.0, (bbox[2] - bbox[0]) * 1.02)

        mtext_content = zh.replace("\n", "\\P")
        attribs: Dict[str, Any] = {
            "layer": layer,
            "style": style,
            "char_height": float(height),
            "attachment_point": int(attachment),
            "color": int(color),
            "line_spacing_factor": float(line_spacing),
        }
        if width is not None:
            attribs["width"] = float(width)
        m = self.msp.add_mtext(mtext_content, dxfattribs=attribs)
        m.set_location((float(insert[0]), float(insert[1])))
        return erased

    @staticmethod
    def _entity_sample_points(e) -> List[Tuple[float, float]]:
        t = e.dxftype()
        if t == "LINE":
            return [(e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)]
        if t == "LWPOLYLINE":
            return [(p[0], p[1]) for p in e.get_points("xy")]
        if t == "CIRCLE":
            return [(e.dxf.center.x, e.dxf.center.y)]
        if t == "ARC":
            c = e.dxf.center
            r = e.dxf.radius
            a0 = math.radians(e.dxf.start_angle)
            a1 = math.radians(e.dxf.end_angle)
            if a1 < a0:
                a1 += 2.0 * math.pi
            return [
                (c.x + r * math.cos(a0 + (a1 - a0) * i / 4.0), c.y + r * math.sin(a0 + (a1 - a0) * i / 4.0))
                for i in range(5)
            ]
        if t == "SPLINE":
            pts = list(e.control_points) if len(e.control_points) else list(e.fit_points)
            return [(p[0], p[1]) for p in pts]
        if t in ("TEXT", "MTEXT"):
            p = e.dxf.insert
            return [(p.x, p.y)]
        if t == "SOLID":
            return [(e.dxf.vtx0.x, e.dxf.vtx0.y), (e.dxf.vtx2.x, e.dxf.vtx2.y)]
        if t == "ELLIPSE":
            return [(e.dxf.center.x, e.dxf.center.y)]
        return []

    def _sheet_coord_and_expr(self, local_expr: Any, origin: float, scale: float, anchor: float) -> Tuple[float, Optional[str]]:
        if isinstance(local_expr, (int, float)):
            val_sheet = origin + float(local_expr) * scale
            return val_sheet - anchor, None
        s = str(local_expr).strip()
        val_local = eval_expr(s, self.env)
        val_sheet = origin + val_local * scale
        off = origin - anchor
        if is_parametric(s):
            if abs(scale - 1.0) < 1e-9:
                ex = f"({s})+({fmt_num(off)})"
            else:
                ex = f"({fmt_num(scale)})*({s})+({fmt_num(off)})"
            return val_sheet - anchor, ex
        return val_sheet - anchor, None

    def add_param_polyline(
        self,
        pts_spec: List[Tuple[Any, Any]],
        ox: float, oy: float, scale: float,
        anchor: Tuple[float, float],
        layer: str = "PARAM_OUTLINE",
        closed: bool = True,
        lineweight: int = 30,
        color: Optional[int] = None,
        invisible: bool = False,
        bind: bool = True,
    ) -> str:
        ax, ay = anchor
        sheet_pts = []
        vertex_specs = []
        for lx, ly in pts_spec:
            vx, fx = self._sheet_coord_and_expr(lx, ox, scale, ax)
            vy, fy = self._sheet_coord_and_expr(ly, oy, scale, ay)
            sheet_pts.append((ax + vx, ay + vy))
            vertex_specs.append((vx, vy, fx, fy))

        attribs: Dict[str, Any] = {"layer": layer, "lineweight": lineweight}
        if color is not None:
            attribs["color"] = color
        if invisible:
            attribs["invisible"] = 1
        pl = self.msp.add_lwpolyline(sheet_pts, close=closed, dxfattribs=attribs)
        h = pl.dxf.handle

        if bind:
            n = len(vertex_specs)
            if closed:
                for i in range(n):
                    vx, vy, fx, fy = vertex_specs[i]
                    self.bind_vertices.append({
                        "handle": h, "edge": i, "endpoint": 0,
                        "ax": ax, "ay": ay, "vx": vx, "vy": vy, "fx": fx, "fy": fy
                    })
            else:
                for i in range(n - 1):
                    vx, vy, fx, fy = vertex_specs[i]
                    self.bind_vertices.append({
                        "handle": h, "edge": i, "endpoint": 0,
                        "ax": ax, "ay": ay, "vx": vx, "vy": vy, "fx": fx, "fy": fy
                    })
                vx, vy, fx, fy = vertex_specs[n - 1]
                self.bind_vertices.append({
                    "handle": h, "edge": n - 2, "endpoint": 1,
                    "ax": ax, "ay": ay, "vx": vx, "vy": vy, "fx": fx, "fy": fy
                })
        return h

    def add_param_line(
        self,
        p1_spec: Tuple[Any, Any],
        p2_spec: Tuple[Any, Any],
        ox: float, oy: float, scale: float,
        anchor: Tuple[float, float],
        layer: str = "PARAM_OUTLINE",
        lineweight: int = 30,
        linetype: Optional[str] = None,
        color: Optional[int] = None,
        invisible: bool = False,
        bind: bool = True,
    ) -> str:
        ax, ay = anchor
        vx1, fx1 = self._sheet_coord_and_expr(p1_spec[0], ox, scale, ax)
        vy1, fy1 = self._sheet_coord_and_expr(p1_spec[1], oy, scale, ay)
        vx2, fx2 = self._sheet_coord_and_expr(p2_spec[0], ox, scale, ax)
        vy2, fy2 = self._sheet_coord_and_expr(p2_spec[1], oy, scale, ay)
        attribs: Dict[str, Any] = {"layer": layer, "lineweight": lineweight}
        if linetype:
            attribs["linetype"] = linetype
        if color is not None:
            attribs["color"] = color
        if invisible:
            attribs["invisible"] = 1
        ln = self.msp.add_line((ax + vx1, ay + vy1), (ax + vx2, ay + vy2), dxfattribs=attribs)
        h = ln.dxf.handle
        if bind:
            self.bind_vertices.append({
                "handle": h, "edge": 0, "endpoint": 0,
                "ax": ax, "ay": ay, "vx": vx1, "vy": vy1, "fx": fx1, "fy": fy1
            })
            self.bind_vertices.append({
                "handle": h, "edge": 0, "endpoint": 1,
                "ax": ax, "ay": ay, "vx": vx2, "vy": vy2, "fx": fx2, "fy": fy2
            })
        return h

    def add_param_circle(
        self,
        center_spec: Tuple[Any, Any],
        dia_expr: Any,
        ox: float, oy: float, scale: float,
        anchor: Tuple[float, float],
        layer: str = "PARAM_OUTLINE",
        lineweight: int = 30,
        linetype: Optional[str] = None,
        color: Optional[int] = None,
        invisible: bool = False,
        dimension_guide: bool = False,
        bind: bool = True,
    ) -> str:
        ax, ay = anchor
        cxv, cxe = self._sheet_coord_and_expr(center_spec[0], ox, scale, ax)
        cyv, cye = self._sheet_coord_and_expr(center_spec[1], oy, scale, ay)
        if isinstance(dia_expr, (int, float)):
            dv = float(dia_expr) * scale
            de = fmt_num(dv)
        else:
            dv = eval_expr(str(dia_expr), self.env) * scale
            de = f"({fmt_num(scale)})*({dia_expr})" if abs(scale - 1.0) > 1e-9 else str(dia_expr)
        attribs: Dict[str, Any] = {"layer": layer, "lineweight": lineweight}
        if linetype:
            attribs["linetype"] = linetype
        if color is not None:
            attribs["color"] = color
        if invisible:
            attribs["invisible"] = 1
        c = self.msp.add_circle((ax + cxv, ay + cyv), dv / 2.0, dxfattribs=attribs)
        h = c.dxf.handle
        if bind:
            self.bind_circles.append({
                "handle": h, "ax": ax, "ay": ay,
                "cx_expr": cxe, "cy_expr": cye, "cx_val": cxv, "cy_val": cyv,
                "dia_expr": de, "dia_val": dv,
                "dimensionGuide": dimension_guide,
            })
        return h

    def add_assoc_hatch(
        self,
        outer_handles: List[str],
        pattern: str = "ANSI31",
        scale: float = 1.0,
        angle_deg: float = 0.0,
        layer: str = "PARAM_HATCH",
        color: int = 8,
        island_handles: Optional[List[str]] = None,
    ):
        self.hatches.append({
            "layer": layer,
            "pattern": pattern,
            "scale": scale,
            "angle_deg": angle_deg,
            "color": color,
            "outer_handles": outer_handles,
            "island_handles": island_handles or [],
        })

    def _attach_dimassoc(self, dim_ent, guide_line):
        xdict = dim_ent.new_extension_dict()
        handle = self.doc.entitydb.next_handle()
        tags = [
            (0, "DIMASSOC"), (5, handle),
            (102, "{ACAD_REACTORS"), (330, xdict.handle), (102, "}"),
            (330, xdict.handle), (100, "AcDbDimAssoc"),
            (330, dim_ent.dxf.handle), (90, 3), (70, 0), (71, 0),
        ]
        for u, pt in [(0, guide_line.dxf.start), (1, guide_line.dxf.end)]:
            tags.extend([
                (1, "AcDbOsnapPointRef"), (72, 13 if u == 0 else 1),
                (331, guide_line.dxf.handle), (73, 0), (91, 0),
                (40, u), (10, pt.x), (20, pt.y), (30, 0.0), (75, 0),
            ])
        raw = "".join(f"{k}\n{v}\n" for k, v in tags)
        obj = factory.load(ExtendedTags.from_text(raw), self.doc)
        self.doc.entitydb.add(obj)
        self.doc.objects.add_object(obj)
        xdict.dictionary["ACAD_DIMASSOC"] = obj
        guide_line.append_reactor_handle(handle)
        dim_ent.append_reactor_handle(handle)

    def add_param_linear_dim(
        self,
        p1_spec: Tuple[Any, Any],
        p2_spec: Tuple[Any, Any],
        base_spec: Tuple[Any, Any],
        ox: float, oy: float, scale: float,
        anchor: Tuple[float, float],
        vertical: bool = False,
        text: str = "<>",
        dimtxt: float = 1.6,
        dimasz: float = 1.1,
        dimdec: int = 2,
        tol_plus: Optional[float] = None,
        tol_minus: Optional[float] = None,
        dimtdec: Optional[int] = None,
        tol_param: Optional[str] = None,
        tol_display: str = "limits",
        text_pos: Optional[Tuple[Any, Any]] = None,
        horizontal_text: Optional[bool] = None,
        dimtmove: Optional[int] = None,
        dim_breaks: Optional[List[Tuple[Tuple[Any, Any], Tuple[Any, Any]]]] = None,
        angle: Optional[float] = None,
        dimtofl: Optional[int] = None,
        layer: str = "PARAM_DIM",
        text_only: bool = False,
        basic: bool = False,
        dimension_guide: bool = False,
        decimal_separator: str = ".",
        nominal_deviation_prefix: Optional[str] = None,
        suppress_extensions: bool = False,
    ) -> str:
        ax, ay = anchor
        vx1, fx1 = self._sheet_coord_and_expr(p1_spec[0], ox, scale, ax)
        vy1, fy1 = self._sheet_coord_and_expr(p1_spec[1], oy, scale, ay)
        vx2, fx2 = self._sheet_coord_and_expr(p2_spec[0], ox, scale, ax)
        vy2, fy2 = self._sheet_coord_and_expr(p2_spec[1], oy, scale, ay)
        bvx, _ = self._sheet_coord_and_expr(base_spec[0], ox, scale, ax)
        bvy, _ = self._sheet_coord_and_expr(base_spec[1], oy, scale, ay)

        a = (ax + vx1, ay + vy1)
        b = (ax + vx2, ay + vy2)
        bp = (ax + bvx, ay + bvy)

        # 竖直尺寸默认采用美标/国标水平读数（DIMTIH=1, DIMTOH=1, DIMTAD=0 断线居中），避免文字竖排倒置
        # DIMZIN=0 / DIMTZIN=0：严格保留小数末尾零（ASME Y14.5 小数位数直接决定未注公差）
        use_horiz = vertical if horizontal_text is None else bool(horizontal_text)
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in str(text))
        dim_ov: Dict[str, Any] = {
            "dimlfac": 1.0 / scale,
            "dimtxsty": "GB_ZH" if has_cjk else "Standard",
            "dimtxt": dimtxt,
            "dimasz": dimasz,
            "dimtad": 0 if use_horiz else 1,
            "dimtih": 1 if use_horiz else 0,
            "dimtoh": 1 if use_horiz else 0,
            "dimgap": dimtxt * (-0.32 if basic else 0.35),
            "dimexo": dimtxt * 0.4,
            "dimexe": dimtxt * 0.6,
            "dimdec": dimdec,
            "dimzin": 0,
            "dimdsep": ord(decimal_separator),
            "dimclrd": 7,
            "dimclre": 7,
            "dimclrt": 7,
        }
        if dimtmove is not None:
            dim_ov["dimtmove"] = int(dimtmove)
        if dimtofl is not None:
            dim_ov["dimtofl"] = int(dimtofl)
        if text_only:
            dim_ov.update(dimsd1=1, dimsd2=1, dimse1=1, dimse2=1, dimasz=0)
        if suppress_extensions:
            dim_ov.update(dimse1=1, dimse2=1)
        tol_rec = self.tol_vars.get(tol_param) if tol_param else None
        if tol_rec is not None:
            m_cur = self.env[tol_rec["value_var"]]
            tol_plus = tol_rec["max"] - m_cur
            tol_minus = m_cur - tol_rec["min"]

        if tol_plus is not None and tol_minus is not None:
            if tol_display == "deviation":
                dim_ov["dimtol"] = 1
                dim_ov["dimlim"] = 0
            else:
                dim_ov["dimlim"] = 1
                dim_ov["dimtol"] = 0
            dim_ov["dimtp"] = float(tol_plus)
            dim_ov["dimtm"] = float(tol_minus)
            dim_ov["dimtdec"] = dimtdec if dimtdec is not None else dimdec
            dim_ov["dimtzin"] = 0
            dim_ov["dimtfac"] = 0.85
            dim_ov["dimtolj"] = 1
            if text != "<>":
                dim_ov["dimpost"] = text
                text = "<>"

        dim_angle = float(angle) if angle is not None else (90.0 if vertical else 0.0)
        dim_kwargs: Dict[str, Any] = {
            "base": bp,
            "p1": a,
            "p2": b,
            "angle": dim_angle,
            "text": text,
            "dimstyle": "PARAM_DIMSTYLE",
            "override": dim_ov,
            "dxfattribs": {"layer": layer},
        }
        if text_pos is not None:
            tvx, _ = self._sheet_coord_and_expr(text_pos[0], ox, scale, ax)
            tvy, _ = self._sheet_coord_and_expr(text_pos[1], oy, scale, ay)
            dim_kwargs["location"] = (ax + tvx, ay + tvy)

        dim_obj = self.msp.add_linear_dim(**dim_kwargs)
        if text_pos is not None:
            dim_obj.set_text_align(halign="center", valign="center")
        dim_obj.render()
        if text_pos is not None:
            tvx, _ = self._sheet_coord_and_expr(text_pos[0], ox, scale, ax)
            tvy, _ = self._sheet_coord_and_expr(text_pos[1], oy, scale, ay)
            dim_obj.dimension.dxf.text_midpoint = (ax + tvx, ay + tvy, 0.0)
            dim_obj.dimension.dxf.dimtype = int(dim_obj.dimension.dxf.dimtype) | 128
        guide = self.msp.add_line(a, b, dxfattribs={"layer": "Defpoints", "invisible": 1})
        self._attach_dimassoc(dim_obj.dimension, guide)
        gh = guide.dxf.handle
        self.bind_vertices.append({
            "handle": gh, "edge": 0, "endpoint": 0,
            "ax": ax, "ay": ay, "vx": vx1, "vy": vy1, "fx": fx1, "fy": fy1,
            "dimensionGuide": text_only or dimension_guide,
        })
        self.bind_vertices.append({
            "handle": gh, "edge": 0, "endpoint": 1,
            "ax": ax, "ay": ay, "vx": vx2, "vy": vy2, "fx": fx2, "fy": fy2,
            "dimensionGuide": text_only or dimension_guide,
        })
        dim_handle = dim_obj.dimension.dxf.handle
        self.metadata.setdefault("dim_guides", {})[dim_handle] = gh
        if text_pos is not None:
            tvx, _ = self._sheet_coord_and_expr(text_pos[0], ox, scale, ax)
            tvy, _ = self._sheet_coord_and_expr(text_pos[1], oy, scale, ay)
            self.metadata["dim_text_positions"].append({
                "handle": dim_handle,
                "x": round(ax + tvx, 6),
                "y": round(ay + tvy, 6),
            })
        if dim_breaks:
            for bp1, bp2 in dim_breaks:
                bx1, _ = self._sheet_coord_and_expr(bp1[0], ox, scale, ax)
                by1, _ = self._sheet_coord_and_expr(bp1[1], oy, scale, ay)
                bx2, _ = self._sheet_coord_and_expr(bp2[0], ox, scale, ax)
                by2, _ = self._sheet_coord_and_expr(bp2[1], oy, scale, ay)
                self.dim_breaks.append({
                    "handle": dim_handle,
                    "x1": round(ax + bx1, 6),
                    "y1": round(ay + by1, 6),
                    "x2": round(ax + bx2, 6),
                    "y2": round(ay + by2, 6),
                })
        if tol_rec is not None:
            binding = {
                "handle": dim_handle,
                "param": tol_param,
                "tol_mode": tol_rec["tol_mode"],
                "tol_display": tol_display,
                "tolerance_digits": dimtdec if dimtdec is not None else dimdec,
                "value_var": tol_rec["value_var"],
            }
            if tol_rec["tol_mode"] == "limits":
                binding["max_var"] = tol_rec["max_var"]
                binding["min_var"] = tol_rec["min_var"]
            else:
                binding["nom_var"] = tol_rec["nom_var"]
                binding["es_var"] = tol_rec["es_var"]
                binding["ei_var"] = tol_rec["ei_var"]
                if nominal_deviation_prefix is not None:
                    binding["nominal_deviation"] = dict(prefix=nominal_deviation_prefix, digits=dimdec,
                                                         tolerance_digits=dimtdec, separator=decimal_separator)
            self.metadata["dim_tol_bindings"].append(binding)
        return dim_handle

    def add_radial_dimension(self, kind, circle, location, scale, *, angle=-45.0,
                             text="<>", dimtxt=1.6, dimasz=1.1, dimdec=2,
                             basic=False, layer="PARAM_DIM",
                             dimtmove=None, dimcen=None, text_pos=None,
                             tol_param=None, dimtdec=None, tol_display="deviation",
                             nominal_deviation_prefix=None, decimal_separator="."):
        """Associate a native radius or diameter dimension with a CAD circle."""
        overrides={"dimlfac":1/scale,"dimtxt":dimtxt,"dimasz":dimasz,"dimdec":dimdec,
                   "dimzin":0,"dimtih":1,"dimtoh":1,"dimtofl":0,"dimdsep":ord(decimal_separator),
                   "dimgap":dimtxt*(-.32 if basic else .35),
                   "dimclrd":7,"dimclre":7,"dimclrt":7}
        if dimtmove is not None:
            overrides["dimtmove"] = int(dimtmove)
        if dimcen is not None:
            overrides["dimcen"] = float(dimcen)
        if any("\u4e00"<=char<="\u9fff" for char in text):overrides["dimtxsty"]="GB_ZH"
        tol_rec = self.tol_vars.get(tol_param) if tol_param else None
        if tol_rec is not None and nominal_deviation_prefix is None:
            m_cur = self.env[tol_rec["value_var"]]
            tol_plus = tol_rec["max"] - m_cur
            tol_minus = m_cur - tol_rec["min"]
            if tol_display == "deviation":
                overrides["dimtol"] = 1
                overrides["dimlim"] = 0
            else:
                overrides["dimlim"] = 1
                overrides["dimtol"] = 0
            overrides["dimtp"] = float(tol_plus)
            overrides["dimtm"] = float(tol_minus)
            overrides["dimtdec"] = dimtdec if dimtdec is not None else dimdec
            overrides["dimtzin"] = 0
            overrides["dimtfac"] = 0.85
            overrides["dimtolj"] = 1
            if text != "<>":
                overrides["dimpost"] = text
                text = "<>"
        create=self.msp.add_diameter_dim if kind=="diameter" else self.msp.add_radius_dim
        dim=create(center=tuple(circle.dxf.center)[:2],radius=circle.dxf.radius,angle=angle,location=location,
                   text=text,dimstyle="PARAM_DIMSTYLE",override=overrides,dxfattribs={"layer":layer})
        dim.render()
        entity=dim.dimension
        if text_pos is not None:
            entity.dxf.text_midpoint = (float(text_pos[0]), float(text_pos[1]), 0.0)
            entity.dxf.dimtype = int(entity.dxf.dimtype) | 128
            self.metadata["dim_text_positions"].append({
                "handle": entity.dxf.handle,
                "x": round(float(text_pos[0]), 6),
                "y": round(float(text_pos[1]), 6),
            })
        xdict=entity.new_extension_dict()
        handle=self.doc.entitydb.next_handle()
        cx, cy = circle.dxf.center.x, circle.dxf.center.y
        tags=[(0,"DIMASSOC"),(5,handle),(102,"{ACAD_REACTORS"),(330,xdict.handle),(102,"}"),
              (330,xdict.handle),(100,"AcDbDimAssoc"),(330,entity.dxf.handle),(90,2),(70,0),(71,0),
              (1,"AcDbOsnapPointRef"),(72,3),(331,circle.dxf.handle),(73,2),(91,0),
              (40,0.0),(10,cx),(20,cy),(30,0.0),(75,0)]
        assoc=factory.load(ExtendedTags.from_text("".join(f"{k}\n{v}\n" for k,v in tags)),self.doc)
        self.doc.entitydb.add(assoc)
        self.doc.objects.add_object(assoc)
        xdict.dictionary["ACAD_DIMASSOC"]=assoc
        circle.append_reactor_handle(handle)
        entity.append_reactor_handle(handle)
        if tol_rec is not None:
            binding = {
                "handle": entity.dxf.handle,
                "param": tol_param,
                "tol_mode": tol_rec["tol_mode"],
                "tol_display": tol_display,
                "tolerance_digits": dimtdec if dimtdec is not None else dimdec,
                "value_var": tol_rec["value_var"],
            }
            if tol_rec["tol_mode"] == "limits":
                binding["max_var"] = tol_rec["max_var"]
                binding["min_var"] = tol_rec["min_var"]
            else:
                binding["nom_var"] = tol_rec["nom_var"]
                binding["es_var"] = tol_rec["es_var"]
                binding["ei_var"] = tol_rec["ei_var"]
                if nominal_deviation_prefix is not None:
                    binding["nominal_deviation"] = dict(
                        prefix=nominal_deviation_prefix, digits=dimdec,
                        tolerance_digits=dimtdec if dimtdec is not None else dimdec,
                        separator=decimal_separator, radial=(kind != "diameter"))
            self.metadata["dim_tol_bindings"].append(binding)
        return entity.dxf.handle

    def _attach_angular_dimassoc(self, dim_ent, guide1, guide2):
        xdict = dim_ent.new_extension_dict()
        handle = self.doc.entitydb.next_handle()
        tags = [
            (0, "DIMASSOC"), (5, handle),
            (102, "{ACAD_REACTORS"), (330, xdict.handle), (102, "}"),
            (330, xdict.handle), (100, "AcDbDimAssoc"),
            (330, dim_ent.dxf.handle), (90, 15), (70, 0), (71, 0),
        ]
        for g in (guide1, guide2):
            for u, pt in [(0, g.dxf.start), (1, g.dxf.end)]:
                tags.extend([
                    (1, "AcDbOsnapPointRef"), (72, 13 if u == 0 else 1),
                    (331, g.dxf.handle), (73, 0), (91, 0),
                    (40, u), (10, pt.x), (20, pt.y), (30, 0.0), (75, 0),
                ])
        raw = "".join(f"{k}\n{v}\n" for k, v in tags)
        obj = factory.load(ExtendedTags.from_text(raw), self.doc)
        self.doc.entitydb.add(obj)
        self.doc.objects.add_object(obj)
        xdict.dictionary["ACAD_DIMASSOC"] = obj
        guide1.append_reactor_handle(handle)
        guide2.append_reactor_handle(handle)
        dim_ent.append_reactor_handle(handle)

    def add_param_angular_dim(
        self,
        l1_p1: Tuple[Any, Any], l1_p2: Tuple[Any, Any],
        l2_p1: Tuple[Any, Any], l2_p2: Tuple[Any, Any],
        base_spec: Tuple[Any, Any],
        ox: float, oy: float, scale: float,
        anchor: Tuple[float, float],
        text: str = "(<>)",
        dimtxt: float = 2.4,
        dimasz: float = 1.6,
        dimadec: int = 1,
        layer: str = "PARAM_DIM",
        text_pos: Optional[Tuple[Any, Any]] = None,
        dimtmove: Optional[int] = None,
        dimtofl: Optional[int] = None,
        basic: bool = False,
        deviation_param: Optional[str] = None,
        tolerance_digits: int = 0,
        dimension_guide: bool = False,
        decimal_separator: str = ".",
        nominal_deviation_prefix: str = "",
    ) -> str:
        ax, ay = anchor
        pts_info = []
        for sp in (l1_p1, l1_p2, l2_p1, l2_p2):
            vx, fx = self._sheet_coord_and_expr(sp[0], ox, scale, ax)
            vy, fy = self._sheet_coord_and_expr(sp[1], oy, scale, ay)
            pts_info.append((ax + vx, ay + vy, vx, vy, fx, fy))
        bvx, _ = self._sheet_coord_and_expr(base_spec[0], ox, scale, ax)
        bvy, _ = self._sheet_coord_and_expr(base_spec[1], oy, scale, ay)
        bp = (ax + bvx, ay + bvy)

        p1a, p1b = (pts_info[0][0], pts_info[0][1]), (pts_info[1][0], pts_info[1][1])
        p2a, p2b = (pts_info[2][0], pts_info[2][1]), (pts_info[3][0], pts_info[3][1])

        dim_ov: Dict[str, Any] = {
            "dimtxsty": "Standard",
            "dimtxt": dimtxt,
            "dimasz": dimasz,
            "dimtad": 0,
            "dimtih": 1,
            "dimtoh": 1,
            "dimadec": dimadec,
            "dimazin": 0,
            "dimdsep": ord(decimal_separator),
            "dimclrd": 7,
            "dimclre": 7,
            "dimclrt": 7,
        }
        if dimtmove is not None:
            dim_ov["dimtmove"] = int(dimtmove)
        if dimtofl is not None:
            dim_ov["dimtofl"] = int(dimtofl)
        if basic:
            dim_ov["dimgap"] = -dimtxt * .32
        dim_obj = self.msp.add_angular_dim_2l(
            base=bp, line1=(p1a, p1b), line2=(p2a, p2b),
            text=text, dimstyle="PARAM_DIMSTYLE", override=dim_ov,
            dxfattribs={"layer": layer},
        )
        dim_obj.render()
        if text_pos is not None:
            tx, _ = self._sheet_coord_and_expr(text_pos[0], ox, scale, ax)
            ty, _ = self._sheet_coord_and_expr(text_pos[1], oy, scale, ay)
            dim = dim_obj.dimension
            dim.dxf.text_midpoint = (ax + tx, ay + ty)
            dim.dxf.dimtype |= 128
            self.metadata["dim_text_positions"].append({
                "handle": dim.dxf.handle, "x": round(ax + tx, 6), "y": round(ay + ty, 6),
            })
        g1 = self.msp.add_line(p1a, p1b, dxfattribs={"layer": "Defpoints", "invisible": 1})
        g2 = self.msp.add_line(p2a, p2b, dxfattribs={"layer": "Defpoints", "invisible": 1})
        self._attach_angular_dimassoc(dim_obj.dimension, g1, g2)
        for g, ia, ib in ((g1, 0, 1), (g2, 2, 3)):
            gh = g.dxf.handle
            self.bind_vertices.append({
                "handle": gh, "edge": 0, "endpoint": 0,
                "ax": ax, "ay": ay, "vx": pts_info[ia][2], "vy": pts_info[ia][3],
                "fx": pts_info[ia][4], "fy": pts_info[ia][5],
                "dimensionGuide": dimension_guide,
            })
            self.bind_vertices.append({
                "handle": gh, "edge": 0, "endpoint": 1,
                "ax": ax, "ay": ay, "vx": pts_info[ib][2], "vy": pts_info[ib][3],
                "fx": pts_info[ib][4], "fy": pts_info[ib][5],
                "dimensionGuide": dimension_guide,
            })
        handle = dim_obj.dimension.dxf.handle
        self.metadata.setdefault("dim_angular_guides", {})[handle] = [g1.dxf.handle, g2.dxf.handle]
        if deviation_param is not None:
            record = self.tol_vars[deviation_param]
            self.metadata["dim_tol_bindings"].append(dict(
                handle=handle,param=deviation_param,tol_mode="deviation",tol_display="deviation",
                value_var=record["value_var"],nom_var=record["nom_var"],es_var=record["es_var"],ei_var=record["ei_var"],
                nominal_deviation=dict(prefix=nominal_deviation_prefix,digits=dimadec,tolerance_digits=tolerance_digits,
                                       separator=decimal_separator,angular=True)))
        elif dimension_guide:
            self.metadata.setdefault("readout_precisions",[]).append(
                dict(handle=handle,digits=dimadec,angular_guides=[g1.dxf.handle,g2.dxf.handle]))
        return handle

    def build(self, out_dir: Path, name: str, timeout: Optional[int] = None) -> Tuple[Path, Path, str]:
        if timeout is None:
            timeout=min(900,300+(len(self.bind_vertices)+len(self.bind_circles))//6)
        dll = ensure_engine_dll()
        out_dir.mkdir(parents=True, exist_ok=True)
        prep_dxf = out_dir / f"{name}_prep.dxf"
        spec_json = out_dir / f"{name}_spec.json"
        out_dwg = out_dir / f"{name}.dwg"
        out_dxf = out_dir / f"{name}_final.dxf"
        for existing in (out_dwg, out_dxf):
            if existing.exists():
                existing.unlink()
        scr = out_dir / f"{name}_build.scr"
        log = out_dir / f"{name}_build.log"

        self.doc.saveas(prep_dxf)
        target_roles = {}
        for binding in (*self.bind_vertices, *self.bind_circles):
            handle = binding["handle"]
            if binding.get("dimensionGuide") or binding.get("auxiliaryGeometry"):
                target_roles[handle] = "guide"
            elif handle not in target_roles:
                target_roles[handle] = classify_entity(self.doc.entitydb[handle], self.metadata)
        spec_data = {
            "vars": self.vars_list,
            "target_roles": target_roles,
            "bind_vertices": self.bind_vertices,
            "bind_circles": self.bind_circles,
            "hatches": self.hatches,
            "dims": self.dims,
            "metadata": self.metadata,
        }
        if self.audit_vars:
            spec_data["audit_vars"] = self.audit_vars
            spec_data["fixed_outline_handles"] = self.fixed_outline_handles
        spec_json.write_text(json.dumps(spec_data, indent=2, ensure_ascii=False), encoding="utf-8")

        q_eng = dll.parent.as_posix()
        break_lines = []
        for br in self.dim_breaks:
            break_lines.append(
                f'(if (handent "{br["handle"]}") '
                f'(command "_.DIMBREAK" (handent "{br["handle"]}") "_M" '
                f'(list {br["x1"]:.6f} {br["y1"]:.6f}) (list {br["x2"]:.6f} {br["y2"]:.6f})))'
            )
        break_block = ("\n".join(break_lines) + "\n") if break_lines else ""
        scr.write_text(
            '(setvar "FILEDIA" 0)\n'
            '(setvar "DIMASSOC" 2)\n'
            '(setvar "CONSTRAINTNAMEFORMAT" 1)\n'
            '(setq oldtrust (getvar "TRUSTEDPATHS"))\n'
            f'(if (not (vl-string-search "{q_eng}" oldtrust)) (setvar "TRUSTEDPATHS" (strcat oldtrust ";{q_eng}")))\n'
            f'(command "_.NETLOAD" "{dll.as_posix()}")\n'
            '(setvar "TRUSTEDPATHS" oldtrust)\n'
            'PARAMBUILD\n'
            + break_block +
            '(command "_.DIMREGEN")\n'
            '(command "_.REGENALL")\n'
            'GBDIMLAYOUT\n'
            '(command "_.ZOOM" "_E")\n'
            f'(command "_.SAVEAS" "_2018" "{out_dwg.as_posix()}")\n'
            f'(command "_.DXFOUT" "{out_dxf.as_posix()}" "16")\n'
            '_.QUIT\n_Y\n',
            encoding="ascii",
        )

        text = run_accore(
            prep_dxf, scr, log, timeout=timeout,
            extra_env={"PARAM_SPEC_JSON":str(spec_json), "GEARBOT_DISABLE_LIVE_READOUTS":"1"},
        )
        return out_dwg, out_dxf, text


def cold_reload_mutate(
    dwg_path: Path,
    mutations: Dict[str, float],
    out_dwg: Path,
    out_dxf: Path,
    timeout: Optional[int] = None,
    run_paramsync: bool = True,
    load_live_sync: bool = False,
) -> str:
    """独立全新 accoreconsole.exe 进程复载 DWG，按 _.-PARAMETERS 改参 + PARAMSYNC 同步公差上下限并保存。"""
    dll = ensure_engine_dll()
    for existing in (out_dwg, out_dxf):
        if existing.exists():
            existing.unlink()
    scr = out_dwg.with_suffix(".mutate.scr")
    log = out_dwg.with_suffix(".mutate.log")
    q_eng = dll.parent.as_posix()
    lines = ['(setvar "FILEDIA" 0)', '(setvar "CONSTRAINTNAMEFORMAT" 1)']
    if run_paramsync or load_live_sync:
        lines.extend([
            '(setq oldtrust (getvar "TRUSTEDPATHS"))',
            f'(if (not (vl-string-search "{q_eng}" oldtrust)) (setvar "TRUSTEDPATHS" (strcat oldtrust ";{q_eng}")))',
            f'(command "_.NETLOAD" "{dll.as_posix()}")',
            '(setvar "TRUSTEDPATHS" oldtrust)',
        ])
    extra_env = {"GEARBOT_CAD_BATCH":"1"}
    if load_live_sync:
        extra_env["GEARBOT_VERIFY_LIVE"]="1"
    else:
        extra_env["GEARBOT_DISABLE_LIVE_READOUTS"]="1"
    if (run_paramsync or load_live_sync) and len(mutations)>80:
        edits = out_dwg.with_suffix(".edits.json")
        edits.write_text(json.dumps(mutations,allow_nan=False),encoding="utf-8")
        extra_env["GEARBOT_CAD_EDITS"] = str(edits)
        lines.append("GBEDITPARAMS")
    else:
        for k, v in mutations.items():
            lines.append(f'(command "_.-PARAMETERS" "_Edit" "{k}" "{fmt_num(v)}")')
    if run_paramsync:
        lines.append('(command "_.DIMREGEN")')
        lines.append("PARAMSYNC")
    lines.extend([
        '(command "_.DIMREGEN")',
        '(command "_.REGENALL")',
        *(['GBDIMLAYOUT'] if run_paramsync else []),
        f'(command "_.SAVEAS" "_2018" "{out_dwg.as_posix()}")',
        f'(command "_.DXFOUT" "{out_dxf.as_posix()}" "16")',
        "_.QUIT",
        "_Y",
    ])
    scr.write_text("\n".join(lines) + "\n", encoding="ascii")
    # Open an isolated copy so concurrent accoreconsole workers never trigger AutoCAD IsReadOnly locks.
    in_dwg = out_dwg.with_suffix(".in.dwg")
    import shutil
    shutil.copyfile(dwg_path, in_dwg)
    try:
        result = run_accore(in_dwg, scr, log, timeout=timeout or min(750,300+len(mutations)//2), extra_env=extra_env)
    finally:
        in_dwg.unlink(missing_ok=True)
    if "GEARBOT_CAD_EDITS" in extra_env and f"GBEDIT_OK {len(mutations)}" not in result:
        raise ValueError("复载时未能写入全部试改参数。")
    return result
