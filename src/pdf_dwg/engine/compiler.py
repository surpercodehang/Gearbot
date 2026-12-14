import math
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml

from .deform_engine import evaluate_deform
from .loop_extractor import (
    build_planar_arrangement,
    extract_open_chains,
    extract_section_primitives,
    point_in_poly,
    simplify_collinear,
    simplify_open_chain,
    union_face_cycles,
)
from .param_builder import ParametricDrawingBuilder, eval_expr
from geometry_roles import register_target


def load_spec(spec_path: Path) -> Dict[str, Any]:
    spec_path = Path(spec_path).resolve()
    with open(spec_path, "r", encoding="utf-8") as f:
        spec = yaml.safe_load(f)
    # 相对路径按 spec.yaml 所在目录自动解析，确保跨机器/交接包开箱即用
    proj = spec.get("project", {})
    base_dir = spec_path.parent
    for key in ("raw_dxf", "source_pdf", "source_dwg", "out_dir"):
        val = proj.get(key)
        if val:
            p = Path(val)
            if not p.is_absolute():
                proj[key] = str((base_dir / p).resolve())
    return spec



def _subst_macros(val: Any, macros: Dict[str, str], sign: str = "") -> Any:
    if isinstance(val, (int, float)):
        return val
    s = str(val)
    if "{sign}" in s:
        s = s.replace("{sign}", sign)
    # 多次展开支持宏嵌套
    for _ in range(4):
        changed = False
        for k, v in macros.items():
            tok = "{" + k + "}"
            if tok in s:
                s = s.replace(tok, f"({v})")
                changed = True
        if not changed:
            break
    return s


def _expand_clip_arc(item: Dict[str, Any], view: Dict[str, float]) -> List[Tuple[str, str]]:
    ox, oy, sc = view["ox"], view["oy"], view["scale"]
    cx = (float(item["center_sheet"][0]) - ox) / sc
    cy = (float(item["center_sheet"][1]) - oy) / sc
    r = float(item["radius_sheet"]) / sc
    side = item.get("side", "right")
    pts = []
    for y_val in item["y_samples"]:
        yv = float(y_val)
        dx = math.sqrt(max(0.01, r * r - (yv - cy) ** 2))
        xv = cx + dx if side == "right" else cx - dx
        pts.append((f"{xv:.4f}", f"{yv:.4f}"))
    return pts


def _resolve_out_name(base_name: str, lang: str) -> str:
    if lang == "en":
        if "_ZH" in base_name:
            return base_name.replace("_ZH", "_EN")
        return f"{base_name}_EN"
    return base_name


def resolve_solid_recipe(p3d_cfg, b, named_handles, macros):
    if not isinstance(p3d_cfg,dict):
        raise ValueError("part_3d 应为对象。")
    supported = {"section_view","extrude","revolve_ids","drills","toothed_features","revolve_grooves","end_chamfers","density_kg_m3","target_mass_kg"}
    unknown = set(p3d_cfg)-supported
    if unknown:
        raise ValueError("未接入的三维配方字段：" + ", ".join(sorted(unknown)))
    view = p3d_cfg["section_view"]
    if view not in b.metadata["views"] or b.metadata["views"][view]["scale"] <= 0:
        raise ValueError("三维配方需要有效的剖面视图与比例。")

    def handle(name, expected_view):
        if name not in named_handles or named_handles[name][1] != expected_view:
            raise ValueError(f"视图 {expected_view} 中找不到实体 {name}。")
        return named_handles[name][0]

    if "extrude" in p3d_cfg:
        if set(p3d_cfg) - {"section_view","extrude"}:
            raise ValueError("等厚拉伸配方仅接受一个轮廓、厚度和可选的贯穿孔。")
        feature = p3d_cfg["extrude"]
        height = eval_expr(str(_subst_macros(feature["height"],macros)),b.env)
        if not math.isfinite(height) or height <= 0:
            raise ValueError("拉伸厚度必须为正的零件毫米数。")
        b.metadata["part_3d"] = {"section_view":view, "extrude_handle":handle(feature["profile_id"], view),
            "cutout_handles":[handle(k, view) for k in feature.get("cutout_ids",[])], "height":height}
        return
    if not p3d_cfg.get("revolve_ids"):
        raise ValueError("旋转实体需要指定轴线上方的闭合半剖面 revolve_ids。")
    rev_handles = []
    for rid in p3d_cfg.get("revolve_ids", []):
        if rid not in named_handles:
            raise KeyError(f"part_3d.revolve_ids 引用了不存在的 id: {rid} (已知: {list(named_handles.keys())})")
        rev_handles.append(handle(rid,view))
    drills_resolved = []
    for dr in p3d_cfg.get("drills", []):
        if dr["dia_var"] not in b.env or b.env[dr["dia_var"]] <= 0 or not 1 <= int(dr.get("count",1)) <= 360:
            raise ValueError("钻孔需要已定义的正直径参数和有效孔数。")
        lid = dr["axis_line_id"]
        if lid not in named_handles:
            raise KeyError(f"part_3d.drills 引用了不存在的 axis_line_id: {lid}")
        drills_resolved.append({
            "name": dr["name"],
            "axis_line_handle": handle(lid,view),
            "dia_var": dr["dia_var"],
            "dia_default": float(dr.get("dia_default", 4.5)),
            "count": int(dr.get("count", 1)),
            "azimuth_deg": float(dr.get("azimuth_deg", 0.0)),
            "extend_mm": float(dr.get("extend_mm", 8.0)),
        })
    toothed_resolved = []
    for tf in p3d_cfg.get("toothed_features", []):
        if tf["kind"] not in ("internal_add","internal_subtract","external_subtract") or not 3 <= int(tf["z_teeth"]) <= 2000:
            raise ValueError("齿形类型或齿数不受支持。")
        x0 = eval_expr(_subst_macros(tf["x_start"], macros), b.env) if isinstance(tf.get("x_start"), str) else float(tf.get("x_start", 0.0))
        x1 = eval_expr(_subst_macros(tf["x_end"], macros), b.env) if isinstance(tf.get("x_end"), str) else float(tf.get("x_end", 0.0))
        item = {
            "name": tf["name"],
            "kind": tf["kind"],
            "z_teeth": int(tf["z_teeth"]),
            "pitch_dia": float(tf["pitch_dia"]),
            "base_dia": float(tf["base_dia"]),
            "major_dia": float(tf.get("major_dia", 0.0)),
            "minor_dia": float(tf.get("minor_dia", 0.0)),
            "w_pitch": float(tf["w_pitch"]),
            "x_start": float(x0),
            "x_end": float(x1),
            "helix_lead_mm": float(tf.get("helix_lead_mm", 0.0)),
        }
        for vk in ("major_dia_var", "minor_dia_var", "x_start_var", "x_end_var"):
            if tf.get(vk):
                item[vk] = str(tf[vk])
        toothed_resolved.append(item)

    grooves_resolved = []
    for rg in p3d_cfg.get("revolve_grooves", []):
        pid = rg["profile_id"]
        if pid not in named_handles:
            raise KeyError(f"part_3d.revolve_grooves 引用了不存在的 profile_id: {pid}")
        xpos = [
            eval_expr(_subst_macros(xp, macros), b.env) if isinstance(xp, str) else float(xp)
            for xp in rg.get("x_positions", [])
        ]
        gitem = {
            "name": rg["name"],
            "detail_view": rg["detail_view"],
            "profile_handle": handle(pid,rg["detail_view"]),
            "r_surface": float(rg.get("r_surface", 0.0)),
            "r_surface_scale": float(rg.get("r_surface_scale", 1.0)),
            "side": rg.get("side", "outer"),
            "x_positions": xpos,
        }
        if rg.get("r_surface_var"):
            gitem["r_surface_var"] = str(rg["r_surface_var"])
        grooves_resolved.append(gitem)

    chamfers_resolved = []
    for ec in p3d_cfg.get("end_chamfers", []):
        if ec["kind"] not in ("helical_tooth_acute_chamfer","conical_end_chamfer"):
            raise ValueError("端部倒角类型不受支持。")
        cx0 = eval_expr(_subst_macros(ec["x_start"], macros), b.env) if isinstance(ec.get("x_start"), str) else float(ec.get("x_start", 0.0))
        cx1 = eval_expr(_subst_macros(ec["x_end"], macros), b.env) if isinstance(ec.get("x_end"), str) else float(ec.get("x_end", 0.0))
        sw0 = eval_expr(_subst_macros(ec["sweep_x0"], macros), b.env) if isinstance(ec.get("sweep_x0"), str) else float(ec.get("sweep_x0", cx0 - 1.0))
        citem = {
            "name": ec["name"],
            "kind": ec["kind"],
            "depth": float(ec.get("depth", 0.9)),
            "angle_deg": float(ec.get("angle_deg", 30.0)),
            "x_start": float(cx0),
            "x_end": float(cx1),
            "z_teeth": int(ec.get("z_teeth", 0)),
            "pitch_dia": float(ec.get("pitch_dia", 0.0)),
            "major_dia": float(ec.get("major_dia", 0.0)),
            "minor_dia": float(ec.get("minor_dia", 0.0)),
            "w_pitch": float(ec.get("w_pitch", 0.0)),
            "helix_lead_mm": float(ec.get("helix_lead_mm", 0.0)),
            "sweep_x0": float(sw0),
            "both_ends": bool(ec.get("both_ends", True)),
        }
        for vk in ("depth_var", "major_dia_var", "minor_dia_var", "x_start_var", "x_end_var"):
            if ec.get(vk):
                citem[vk] = str(ec[vk])
        chamfers_resolved.append(citem)

    b.metadata["part_3d"] = {
        "section_view": p3d_cfg["section_view"],
        "revolve_handles": rev_handles,
        "drills": drills_resolved,
        "toothed_features": toothed_resolved,
        "revolve_grooves": grooves_resolved,
        "end_chamfers": chamfers_resolved,
        "density_kg_m3": float(p3d_cfg.get("density_kg_m3", 7800.0)),
        "target_mass_kg": float(p3d_cfg.get("target_mass_kg", -1.0)),
    }



def compile_spec(spec_path: Path, out_dir_override: Path = None, lang: str = "zh", supplement=None,
                 search_text=(), annotation_handles=()) -> Dict[str, Any]:
    """通用声明式编译器：读取 spec.yaml，零丢失提取轮廓 + 绑定参数 + 可选国标汉化(lang=zh/en) + 编译原生参数化 DWG。"""
    spec = load_spec(spec_path)
    proj = spec["project"]
    out_dir = Path(out_dir_override) if out_dir_override else Path(proj["out_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    out_name = _resolve_out_name(proj["out_name"], lang)
    anchor = tuple(proj["anchor"])
    views: Dict[str, Dict[str, float]] = spec.get("views", {})
    macros: Dict[str, str] = {k: str(v) for k, v in spec.get("macros", {}).items()}

    raw_dxf = Path(proj["raw_dxf"])
    print(f"[build] 原始底图 DXF: {raw_dxf}")

    # 1. 预先提取所有零丢失平面剖面（在擦除旧图元前完成）
    extracted_results = []
    for sec in spec.get("extracted_sections", []):
        v = views[sec["view"]]
        source = views[sec.get("source_view", sec["view"])]
        segs = extract_section_primitives(
            raw_dxf,
            origin=(source["ox"], source["oy"]),
            scale=source["scale"],
            bbox_local=tuple(sec["bbox_local"]),
            layer_substr=sec.get("layer_substr", ""),
            lw_filter=sec.get("lw_filter"),
            arc_max_deg=float(sec.get("arc_max_deg", 20.0)),
            exclude_handles=annotation_handles,
            exclude_boxes_local=sec.get("exclude_boxes_local", ()),
            auto_filter_uniform_lw=sec.get("auto_filter_uniform_lw", False),
            hatch_angles=sec.get("hatch_angles", (45.0, 135.0)),
        )
        snap_tol = float(sec.get("snap_tol", 0.04))
        bridge_gap = float(sec.get("bridge_gap", 0.22))
        if "snap_tol" not in sec and "snap_tol_sheet" in sec:
            snap_tol = float(sec["snap_tol_sheet"]) / source["scale"]
        if "bridge_gap" not in sec and "bridge_gap_sheet" in sec:
            bridge_gap = float(sec["bridge_gap_sheet"]) / source["scale"]
        nodes, edges, faces = build_planar_arrangement(
            segs, snap_tol=snap_tol, bridge_gap=bridge_gap,
        )
        used_edges = set()
        walls = []
        for wcfg in sec.get("walls", []):
            seeds = wcfg["seeds"] if "seeds" in wcfg else [wcfg["seed"]]
            if not seeds:
                raise ValueError(f"截壁 {wcfg['name']} 至少需要一个种子点")
            selected = {}
            for seed in seeds:
                match = min(((area, cycle) for area, cycle in faces
                             if point_in_poly(seed, [nodes[i] for i in cycle])),
                            key=lambda item: item[0], default=None)
                if match is None:
                    raise RuntimeError(f"提取剖面失败: 种子点 {wcfg['name']} {seed} 未命中任何闭合截壁面!")
                area, cycle = match
                selected[tuple(cycle)] = area
            cycles = [list(cycle) for cycle in selected]
            try:
                cyc = cycles[0] if len(cycles) == 1 else union_face_cycles(cycles)
            except ValueError as exc:
                raise ValueError(f"截壁 {wcfg['name']} 无法合并: {exc}") from exc
            for cycle in cycles:
                for a, b in zip(cycle, cycle[1:] + cycle[:1]):
                    used_edges.add((min(a, b), max(a, b)))
            area = sum(selected.values())
            raw_poly = [nodes[i] for i in cyc]
            clean_poly = simplify_collinear(raw_poly, tol=float(sec.get("loop_tol", 0.008)))
            print(f"[build] 零丢失提取截壁 {wcfg['name']:12s}: area={area:7.2f} mm^2, verts={len(clean_poly)}")
            walls.append((wcfg, clean_poly))

        clean_chains = []
        if sec.get("include_open_chains", True):
            raw_chains = extract_open_chains(nodes, edges, used_edges)
            ctol = float(sec.get("chain_tol", 0.015))
            min_clen = float(sec.get("min_chain_len", 0.12))
            for ch in raw_chains:
                sc = simplify_open_chain(ch, tol=ctol)
                if len(sc) >= 2:
                    clen = sum(math.hypot(sc[i + 1][0] - sc[i][0], sc[i + 1][1] - sc[i][1]) for i in range(len(sc) - 1))
                    if clen > min_clen:
                        clean_chains.append(sc)
            print(f"[build] 零丢失提取投影链: {len(clean_chains)} 条")

        extracted_results.append((sec, v, walls, clean_chains))

    # 2. 初始化构建器 & 清理审核红字 + 局部擦除旧图元
    b = ParametricDrawingBuilder(raw_dxf)
    clean_cfg = spec.get("clean", {})
    if clean_cfg.get("remove_red_markups", False):
        n_red = b.erase_mtext_red_markups()
        print(f"[build] 清除红色审核批注: {n_red} 个图元")

    ex_lw = set(int(x) for x in clean_cfg["exclude_lineweights"]) if clean_cfg.get("exclude_lineweights") else None
    elayers = set(clean_cfg["erase_layers"]) if clean_cfg.get("erase_layers") else None
    if clean_cfg.get("erase_boxes"):
        plain_boxes = []
        n_er = 0
        for item in clean_cfg["erase_boxes"]:
            if isinstance(item, dict):
                bx = [tuple(item["bbox"])]
                in_lw = set(int(x) for x in item["lineweights"]) if item.get("lineweights") else None
                item_ex = set(int(x) for x in item["exclude_lineweights"]) if item.get("exclude_lineweights") else ex_lw
                n_er += b.erase_in_boxes(bx, layers=elayers, exclude_lineweights=item_ex, include_lineweights=in_lw)
            else:
                plain_boxes.append(tuple(item))
        if plain_boxes:
            n_er += b.erase_in_boxes(plain_boxes, layers=elayers, exclude_lineweights=ex_lw)
        print(f"[build] 手术式擦除旧图元(矩形): {n_er} 个")

    if clean_cfg.get("erase_polygons"):
        plain_polys = []
        n_per = 0
        for item in clean_cfg["erase_polygons"]:
            if isinstance(item, dict):
                poly = [(float(pt[0]), float(pt[1])) for pt in item["points"]]
                in_lw = set(int(x) for x in item["lineweights"]) if item.get("lineweights") else None
                item_ex = set(int(x) for x in item["exclude_lineweights"]) if item.get("exclude_lineweights") else ex_lw
                n_per += b.erase_in_polygons([poly], layers=elayers, exclude_lineweights=item_ex, include_lineweights=in_lw)
            else:
                plain_polys.append([(float(pt[0]), float(pt[1])) for pt in item])
        if plain_polys:
            n_per += b.erase_in_polygons(plain_polys, layers=elayers, exclude_lineweights=ex_lw)
        print(f"[build] 手术式擦除旧图元(多边形): {n_per} 个")

    if clean_cfg.get("remove_isolated_specks", False):
        n_sp = b.erase_isolated_specks(
            max_span=float(clean_cfg.get("speck_max_span", 0.12)),
            min_neighbor_dist=float(clean_cfg.get("speck_neighbor_dist", 1.5)),
        )
        if n_sp:
            print(f"[build] 自动清除 PDF 转曲孤立微杂点: {n_sp} 个")

    n_cer = 0
    for cc in clean_cfg.get("erase_circles", []):
        clayers = set(cc["layers"]) if cc.get("layers") else None
        n_cer += b.erase_circles_near(
            cx=float(cc["cx"]),
            cy=float(cc["cy"]),
            diameters=[float(d) for d in cc["diameters"]],
            center_tol=float(cc.get("center_tol", 1.5)),
            dia_tol=float(cc.get("dia_tol", 0.25)),
            layers=clayers,
        )
    if n_cer:
        print(f"[build] 擦除端视图重复旧圆: {n_cer} 个")

    # 3. 注册所有实时参数（兼容普通参数 + limits 上下限双参数 + deviation 基本尺寸+非对称偏差）
    default_tol_state = float(spec.get("tol_state", 0.5))
    for p in spec.get("params", []):
        tmode = p.get("tol_mode")
        if tmode:
            b.add_tol_var(
                name=p["name"],
                tol_mode=tmode,
                min_val=p.get("min"),
                max_val=p.get("max"),
                nominal=p.get("nominal"),
                es=p.get("es"),
                ei=p.get("ei"),
                fit_code=p.get("fit_code"),
                feature=p.get("feature"),
                desc=p.get("desc"),
                default_tol_state=default_tol_state,
            )
        else:
            b.add_var(p["name"], float(p.get("value", 0.0)), expr=p.get("expr"))

    # 记录视图 3D 投影元数据 & 图元句柄映射（供 2D->3D 关联引擎直接读取实时几何）
    b.metadata["project_name"] = proj.get("name", out_name)
    b.metadata["views"] = {
        vname: {
            "ox": float(vcfg["ox"]),
            "oy": float(vcfg["oy"]),
            "scale": float(vcfg["scale"]),
            "projection": vcfg.get("projection", {}),
        }
        for vname, vcfg in views.items()
    }
    named_handles: Dict[str, Tuple[str,str]] = {}

    # 4. 写入零丢失提取截壁环 + 关联剖面线 + 非闭合投影链
    for sec, v, walls, clean_chains in extracted_results:
        deform_cfg = sec.get("deform", {})
        for wcfg, poly in walls:
            pts_spec = [evaluate_deform(x, y, deform_cfg) for (x, y) in poly]
            h = b.add_param_polyline(
                pts_spec, ox=v["ox"], oy=v["oy"], scale=v["scale"], anchor=anchor,
                layer=wcfg.get("layer", "PARAM_OUTLINE"),
                closed=True,
                lineweight=int(wcfg.get("lineweight", 30)),
            )
            named_handles[wcfg.get("id", wcfg["name"])] = (h,sec["view"])
            register_target(b, h, sec["view"], wcfg)
            hcfg = wcfg.get("hatch")
            if hcfg:
                b.add_assoc_hatch(
                    [h],
                    pattern=hcfg.get("pattern", "ANSI31"),
                    scale=float(hcfg.get("scale", 2.0)),
                    angle_deg=float(hcfg.get("angle_deg", 0.0)),
                    layer=hcfg.get("layer", "PARAM_HATCH"),
                    color=int(hcfg.get("color", 8)),
                )
        for ch in clean_chains:
            is_closed_ch = len(ch) >= 3 and math.hypot(ch[0][0] - ch[-1][0], ch[0][1] - ch[-1][1]) < 0.05
            pts_clean = ch[:-1] if is_closed_ch else ch
            if len(pts_clean) < 2:
                continue
            pts_spec = [evaluate_deform(x, y, deform_cfg) for (x, y) in pts_clean]
            h = b.add_param_polyline(
                pts_spec, ox=v["ox"], oy=v["oy"], scale=v["scale"], anchor=anchor,
                layer=sec.get("chain_layer", "PARAM_THIN"),
                closed=is_closed_ch,
                lineweight=int(sec.get("chain_lineweight", 18)),
            )
            register_target(b, h, sec["view"], {})

    # 5. 写入显式参数化多段线（支持 mirror_y 对称镜像 + clip_arc 局部圆裁剪 + invisible 3D 桥接轮廓 + 关联剖面线）
    for pl in spec.get("polylines", []):
        v = views[pl["view"]]
        signs = ["", "-"] if pl.get("mirror_y") else [""]
        for s_idx, s in enumerate(signs):
            pts_spec: List[Tuple[Any, Any]] = []
            for item in pl["points"]:
                if isinstance(item, dict) and "clip_arc" in item:
                    pts_spec.extend(_expand_clip_arc(item["clip_arc"], v))
                else:
                    pts_spec.append((_subst_macros(item[0], macros, s), _subst_macros(item[1], macros, s)))
            h = b.add_param_polyline(
                pts_spec, ox=v["ox"], oy=v["oy"], scale=v["scale"], anchor=anchor,
                layer=pl.get("layer", "PARAM_OUTLINE"),
                closed=bool(pl.get("closed", True)),
                lineweight=int(pl.get("lineweight", 30)),
                color=pl.get("color"),
                invisible=bool(pl.get("invisible", False)),
                bind=bool(pl.get("bind", True)),
            )
            register_target(b, h, pl["view"], pl)
            if pl.get("id"):
                if pl.get("mirror_y"):
                    suffix = "_upper" if s_idx == 0 else "_lower"
                    named_handles[pl["id"] + suffix] = (h,pl["view"])
                else:
                    named_handles[pl["id"]] = (h,pl["view"])
            hcfg = pl.get("hatch")
            if hcfg:
                b.add_assoc_hatch(
                    [h],
                    pattern=hcfg.get("pattern", "ANSI31"),
                    scale=float(hcfg.get("scale", 1.5)),
                    angle_deg=float(hcfg.get("angle_deg", 0.0)),
                    layer=hcfg.get("layer", "PARAM_HATCH"),
                    color=int(hcfg.get("color", 8)),
                )

    # 6. 写入参数化直线（中心线 / 投影线等）
    for ln in spec.get("lines", []):
        v = views[ln["view"]]
        signs = ["", "-"] if ln.get("mirror_y") else [""]
        for s_idx, s in enumerate(signs):
            p1 = (_subst_macros(ln["p1"][0], macros, s), _subst_macros(ln["p1"][1], macros, s))
            p2 = (_subst_macros(ln["p2"][0], macros, s), _subst_macros(ln["p2"][1], macros, s))
            h = b.add_param_line(
                p1, p2, ox=v["ox"], oy=v["oy"], scale=v["scale"], anchor=anchor,
                layer=ln.get("layer", "PARAM_OUTLINE"),
                lineweight=int(ln.get("lineweight", 18)),
                linetype=ln.get("linetype"),
                color=ln.get("color"),
                bind=bool(ln.get("bind", True)),
                invisible=bool(ln.get("invisible", False)),
            )
            register_target(b, h, ln["view"], ln)
            if ln.get("id"):
                if ln.get("mirror_y"):
                    suffix = "_upper" if s_idx == 0 else "_lower"
                    named_handles[ln["id"] + suffix] = (h,ln["view"])
                else:
                    named_handles[ln["id"]] = (h,ln["view"])

    # 7. 写入跨视图联动参数圆
    for ci in spec.get("circles", []):
        v = views[ci["view"]]
        center = (_subst_macros(ci.get("center", [0, 0])[0], macros), _subst_macros(ci.get("center", [0, 0])[1], macros))
        dia = _subst_macros(ci["diameter"], macros)
        handle = b.add_param_circle(
            center, dia, ox=v["ox"], oy=v["oy"], scale=v["scale"], anchor=anchor,
            layer=ci.get("layer", "PARAM_OUTLINE"),
            lineweight=int(ci.get("lineweight", 25)),
            linetype=ci.get("linetype"),
            color=ci.get("color"),
            bind=bool(ci.get("bind", True)),
        )
        register_target(b, handle, ci["view"], ci)
        if ci.get("id"):
            named_handles[ci["id"]] = (handle,ci["view"])

    # 8. 写入实时关联尺寸标注（含 tol_param 动态同步上下限/偏差 & 锐角角度标注）
    recipe_dimensions = []
    for dm in spec.get("dims", []):
        v = views[dm["view"]]
        dtype = dm.get("type", "linear")
        tpos = None
        if dm.get("text_pos"):
            tpos = (_subst_macros(dm["text_pos"][0], macros), _subst_macros(dm["text_pos"][1], macros))
        if dtype == "linear":
            dbreaks = None
            if dm.get("dim_breaks"):
                dbreaks = [
                    (
                        (_subst_macros(br[0][0], macros), _subst_macros(br[0][1], macros)),
                        (_subst_macros(br[1][0], macros), _subst_macros(br[1][1], macros)),
                    )
                    for br in dm["dim_breaks"]
                ]
            dim_text = dm.get(f"text_{lang}", dm.get("text", "<>"))
            dim_handle = b.add_param_linear_dim(
                p1_spec=(_subst_macros(dm["p1"][0], macros), _subst_macros(dm["p1"][1], macros)),
                p2_spec=(_subst_macros(dm["p2"][0], macros), _subst_macros(dm["p2"][1], macros)),
                base_spec=(_subst_macros(dm["base"][0], macros), _subst_macros(dm["base"][1], macros)),
                ox=v["ox"], oy=v["oy"], scale=v["scale"], anchor=anchor,
                vertical=bool(dm.get("vertical", False)),
                text=dim_text,
                dimtxt=float(dm.get("dimtxt", 2.4)),
                dimasz=float(dm.get("dimasz", 1.6)),
                dimdec=int(dm.get("dimdec", 2)),
                tol_plus=dm.get("tol_plus"),
                tol_minus=dm.get("tol_minus"),
                dimtdec=dm.get("dimtdec"),
                tol_param=dm.get("tol_param"),
                tol_display=dm.get("tol_display", "limits"),
                text_pos=tpos,
                horizontal_text=dm.get("horizontal_text"),
                dimtmove=dm.get("dimtmove"),
                dim_breaks=dbreaks,
                angle=dm.get("angle"),
                dimtofl=dm.get("dimtofl"),
                layer=dm.get("layer", "PARAM_DIM"),
                basic=bool(dm.get("basic",False)),
            )
        elif dtype == "angular":
            dim_handle = b.add_param_angular_dim(
                l1_p1=(_subst_macros(dm["l1_p1"][0], macros), _subst_macros(dm["l1_p1"][1], macros)),
                l1_p2=(_subst_macros(dm["l1_p2"][0], macros), _subst_macros(dm["l1_p2"][1], macros)),
                l2_p1=(_subst_macros(dm["l2_p1"][0], macros), _subst_macros(dm["l2_p1"][1], macros)),
                l2_p2=(_subst_macros(dm["l2_p2"][0], macros), _subst_macros(dm["l2_p2"][1], macros)),
                base_spec=(_subst_macros(dm["base"][0], macros), _subst_macros(dm["base"][1], macros)),
                ox=v["ox"], oy=v["oy"], scale=v["scale"], anchor=anchor,
                text=dm.get("text", "(<>)"),
                dimtxt=float(dm.get("dimtxt", 2.2)),
                dimasz=float(dm.get("dimasz", 1.4)),
                dimadec=int(dm.get("dimadec", 0)),
                text_pos=tpos,
                dimtmove=dm.get("dimtmove"),
                dimtofl=dm.get("dimtofl"),
                layer=dm.get("layer", "PARAM_DIM"),
                basic=bool(dm.get("basic",False)),
            )
        elif dtype in ("diameter","radius"):
            if dm.get("tol_param") or dm.get("tol_plus") is not None or dm.get("tol_minus") is not None:
                raise ValueError("半径或直径的原生引出标注支持名义读数；上下限用 source_callouts 分别联动。")
            if "circle_id" in dm:
                handle, circle_view=named_handles[dm["circle_id"]]
                if circle_view!=dm["view"] or b.doc.entitydb[handle].dxftype()!="CIRCLE":
                    raise ValueError("半径或直径的 circle_id 必须引用同视图的圆。")
            else:
                center=tuple(_subst_macros(value,macros) for value in dm.get("center",(0,0)))
                dia=dm["diameter"] if dtype=="diameter" else f"2*({dm['radius']})"
                handle=b.add_param_circle(center,_subst_macros(dia,macros),v["ox"],v["oy"],v["scale"],anchor,
                                          layer="Defpoints")
                b.doc.entitydb[handle].dxf.invisible=1
                b.bind_circles[-1]["dimensionGuide"]=True
            location=tuple(v[key]+v["scale"]*eval_expr(str(_subst_macros(value,macros)),b.env)
                           for key,value in zip(("ox","oy"),dm["location"],strict=True))
            dim_handle = b.add_radial_dimension(dtype,b.doc.entitydb[handle],location,v["scale"],angle=float(dm.get("angle",-45)),
                                   text=dm.get(f"text_{lang}",dm.get("text","<>")),dimtxt=float(dm.get("dimtxt",1.6)),
                                   dimasz=float(dm.get("dimasz",1.1)),dimdec=int(dm.get("dimdec",2)),
                                   basic=bool(dm.get("basic",False)),layer=dm.get("layer","PARAM_DIM"))
        else:
            raise ValueError(f"不支持的配方尺寸类型：{dtype}")
        recipe_dimensions.append(dim_handle)

    solid_setup_error = None
    if spec.get("part_3d"):
        try:
            resolve_solid_recipe(spec["part_3d"], b, named_handles, macros)
        except (KeyError, ValueError, TypeError, ArithmeticError) as error:
            solid_setup_error = str(error)

    # 9. 应用英文句子 → 国标中文 MTEXT 翻译替换（lang == "en" 时跳过，100% 保留原始英文技术要求）
    tr_list = spec.get("translations", []) if lang == "zh" else []
    tr_erased = 0
    for tr in tr_list:
        bbox = tuple(tr["bbox"]) if tr.get("bbox") else None
        insert = tuple(tr["insert"]) if tr.get("insert") else None
        tlayers = set(tr["layers"]) if tr.get("layers") else None
        tr_erased += b.apply_translation(
            zh=tr["zh"],
            bbox=bbox,
            height=float(tr.get("height", 2.4)),
            width=float(tr["width"]) if tr.get("width") is not None else None,
            insert=insert,
            attachment=int(tr.get("attachment", 1)),
            max_stroke_len=float(tr["max_stroke_len"]) if tr.get("max_stroke_len") is not None else 10.0,
            layers=tlayers,
            style=tr.get("style", "GB_ZH"),
            layer=tr.get("layer", "PARAM_ZH_TEXT"),
            color=int(tr.get("color", 7)),
            line_spacing=float(tr.get("line_spacing", 1.0)),
            erase_strokes=bool(tr.get("erase_strokes", True)),
            mode=tr.get("mode", "stroked"),
            match=tr.get("match"),
        )
    if tr_list:
        print(f"[build] 中文化替换完成: {len(tr_list)} 处中文句段（安全擦除 {tr_erased} 条转曲英文笔画）")
    elif lang == "en":
        print("[build] 原文模式 (lang=en): 保留全部原始英文技术要求与工艺说明")

    # 10. 调用 AutoCAD 2026 PARAMBUILD + 原生 RecomputeDimensionBlock 编译输出
    from source_rounds import bind_source_rounds
    source_rounds = bind_source_rounds(b, views, spec.get("source_rounds", []))
    from source_callouts import bind_source_callouts
    source_callouts = bind_source_callouts(b, views, spec.get("source_callouts", []), anchor)
    from source_readouts import hide_search_text, recipe_readouts
    readouts = recipe_readouts(b, recipe_dimensions, search_text)
    extra_coverage = supplement(b) if supplement else None
    search_text_handles = hide_search_text(b, search_text)
    out_dwg, out_dxf, log_txt = b.build(out_dir, out_name)
    for line in log_txt.splitlines():
        if any(tok in line for tok in ("PARAMBUILD_OK", "PARAMBUILD_ERROR", "Exception", "Error", "错误")):
            print("[accore]", line)
    if "PARAMBUILD_OK" not in log_txt:
        raise RuntimeError(f"PARAMBUILD 失败，请检查构建日志: {out_dir / (out_name + '_build.log')}")

    print(f"[build] 交付 DWG: {out_dwg} ({out_dwg.stat().st_size:,} B)")
    return {
        "raw_dxf": raw_dxf,
        "out_dwg": out_dwg,
        "solid_setup_error": solid_setup_error,
        "extra_coverage": extra_coverage,
        "source_rounds": source_rounds,
        "source_callouts": source_callouts,
        "recipe_readouts": readouts,
        "search_text_handles": search_text_handles,
        "out_dxf": out_dxf,
        "out_dir": out_dir,
        "spec": spec,
    }
