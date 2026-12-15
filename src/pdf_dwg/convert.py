"""Local GearBot PDF → editable and dimension-driven DWG worker."""
import collections
from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import zipfile

# The launcher uses isolated Python. Only load the engine shipped with GearBot.
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import ezdxf
import pymupdf
import yaml
from engine.cad_tools import ensure_engine_dll, run_accore
from engine.compiler import compile_spec
from engine.geometry_audit import _geometry_residual_gate
from engine.param_builder import cold_reload_mutate, eval_expr, read_dxf_fast
from features import bind_features, build_features, feature_candidates, geometry_changes
from binding_index import parameter_index, write_index, write_linkage_index
from inferred_features import discover, scale_notes
from source_profiles import bind_source_profiles
from source_readouts import search_text_commands, search_text_matches, verify_search_text_log
from dimension_review import FullSheetReviewRequired, inspect_recipe_sheet, match_recipe_readouts, write_dimension_review
from tolerance_trials import verify_tolerance_edits
from drawing_topology import dense_sheet_pages
from pipeline_spec import summarize_pipeline_capabilities


def local_path(path):
    return str(path).replace("\\", "/").replace('"', '\\"')


def run_script(drawing, name, lines, extra_env=None):
    job = Path.cwd()
    script = job / (name + ".scr")
    script.write_text("\n".join(lines + ["_.QUIT", "_Y", ""]), encoding="utf-8-sig")
    return run_accore(drawing, script, job / (name + ".log"), extra_env=extra_env)


def import_pdf(source, target, return_doc=False):
    job = Path.cwd()
    pages = []
    offset = 0
    with pymupdf.open(source) as original, pymupdf.open() as normalized:
        if original.needs_pass:
            raise ValueError("PDF 有打开密码，请使用已解锁的副本。")
        original.bake()
        for page in original:
            page.remove_rotation()
            box = page.rect
            width, height = box.width * 25.4/72, box.height * 25.4/72
            paths = len(page.get_drawings())
            words = len(page.get_text("words"))
            rasters = len(page.get_image_info())
            pages.append(dict(page=page.number+1, x=offset, widthMm=width, heightMm=height,
                              paths=paths, words=words, rasters=rasters,scaleNotes=scale_notes(page)))
            sheet = normalized.new_page(width=box.width, height=box.height)
            if page.get_contents():
                sheet.show_pdf_page(sheet.rect, original, page.number)
            offset += math.ceil((width + 20) / 50) * 50
        if not any(p["paths"] or p["words"] for p in pages):
            raise ValueError("这份 PDF 只有扫描图像，没有可导入的矢量线条或文字。")
        normalized.save(job / "source.pdf", deflate=True)
    blank = ezdxf.new("R2018")
    blank.units = 4
    blank.saveas(job / "blank.dxf")
    assets = target / "assets"
    assets.mkdir()
    # PDFIMPORT places one PDF inch per drawing unit at scale 1. All normalized pages use paper millimetres.
    count = '(if (setq ss (ssget "_X" (list (cons 410 (getvar "CTAB"))))) (sslength ss) 0)'
    vars_ = ["PDFIMPORTMODE", "PDFIMPORTFILTER", "PDFIMPORTLAYERS", "PDFIMPORTIMAGEPATH", "FILEDIA"]
    lines = [f'(setq gbOld (mapcar \'getvar \'({" ".join(chr(34)+v+chr(34) for v in vars_)})))',
             '(setvar "FILEDIA" 0)', '(setvar "CMDECHO" 0)', '(setvar "OSMODE" 0)',
             '(setvar "PDFIMPORTMODE" 2)', '(setvar "PDFIMPORTFILTER" 0)', '(setvar "PDFIMPORTLAYERS" 1)',
             f'(setvar "PDFIMPORTIMAGEPATH" "{local_path(assets)}")']
    for p in pages:
        if p["paths"] or p["words"] or p["rasters"]:
            lines += [f'(command "_.-PDFIMPORT" "_File" "{local_path(job/"source.pdf")}" "{p["page"]}" (list {p["x"]:.6f} 0.0) 25.4 0)',
                      f'(princ (strcat "\\nGBPAGE {p["page"]} " (itoa {count}) "\\n"))']
    # AutoCAD normally records an absolute path for extracted raster data. Keep sibling assets relocatable.
    lines += ['(setq imgs (ssget "_X" (list (cons 0 "IMAGE"))))',
              '(if imgs (progn (setq i (sslength imgs)) (repeat i (setq i (1- i) def (entget (cdr (assoc 340 (entget (ssname imgs i))))) old (assoc 1 def) im (cdr old)) (entmod (subst (cons 1 (strcat "assets/" (vl-filename-base im) (vl-filename-extension im))) old def)))))',
              '(command "_.ZOOM" "_E")',
              f'(command "_.SAVEAS" "_2018" "{local_path(target/"editable.dwg")}")',
              f'(command "_.DXFOUT" "{local_path(job/"raw.dxf")}" "16")',
              '(mapcar \'setvar \'("PDFIMPORTMODE" "PDFIMPORTFILTER" "PDFIMPORTLAYERS" "PDFIMPORTIMAGEPATH" "FILEDIA") gbOld)']
    log = run_script(job / "blank.dxf", "import", lines)
    totals = dict((int(n), int(v)) for n, v in re.findall(r"(?m)^GBPAGE (\d+) (\d+)",log))
    previous = 0
    for p in pages:
        current = totals.get(p["page"], previous)
        p["objects"] = current - previous
        if current <= previous and (p["paths"] or p["words"] or p["rasters"]):
            raise ValueError(f'第 {p["page"]} 页导入后未得到 CAD 实体。')
        previous = current
    raw_doc = None
    if any(not p["scaleNotes"] for p in pages) and (job / "raw.dxf").is_file():
        from stroke_readouts import stroked_scale_notes
        raw_doc = ezdxf.readfile(job / "raw.dxf")
        raw_space = raw_doc.modelspace()
        for p in pages:
            if not p["scaleNotes"]:
                p["scaleNotes"] = stroked_scale_notes(raw_space, p)
    return (pages, raw_doc) if return_doc else pages


def parameter_panel(log):
    table=re.findall(r"(?ms)^-{20,}[ \t]*\r?\n(.*?)^-{20,}[ \t]*$",log.replace("\r", ""))
    return set(re.findall(r"(?m)^\s*[^\s:：]+[:：]\s+([A-Za-z_]\w*)\s+[^\s:：]+[:：]", "\n".join(table)))


def readout_layout(log,phase):
    rows=re.findall(rf'GBDIM_{phase} checked=(\d+) moved=(\d+) residual=(\d+)',log)
    if not rows:
        raise ValueError('AutoCAD 未返回参数标注布局复核结果。')
    result=dict(zip(('checked','moved','remainingOverlaps'),map(int,rows[-1])))
    if phase=='CHECK':
        matches=re.findall(r'GBDIM_OVERLAPS ([A-F0-9,]+)',log)
        result['overlapHandles']=matches[-1].split(',') if matches else []
        if len(result['overlapHandles'])!=result['remainingOverlaps']:
            raise ValueError('AutoCAD 报告的参数标注重叠数量与句柄不一致。')
    return result


def layout_check_commands():
    dll=ensure_engine_dll()
    dll_dir=local_path(dll.parent)
    return ['(setq oldtrust (getvar "TRUSTEDPATHS"))',
            f'(if (not (vl-string-search "{dll_dir}" oldtrust)) (setvar "TRUSTEDPATHS" (strcat oldtrust ";{dll_dir}")))',
            f'(command "_.NETLOAD" "{local_path(dll)}")',
            '(setvar "TRUSTEDPATHS" oldtrust)',
            '(command "_.DIMREGEN")','(command "_.REGENALL")','GBDIMCHECK']


def saved_readout_layout(drawing,name):
    log=run_script(drawing,name,layout_check_commands(),extra_env={"GEARBOT_DISABLE_LIVE_READOUTS":"1"})
    return readout_layout(log,'CHECK')


def check_dwg(path, name, minimum, expected_assets=None, parametric=None, search_text=(), precomputed_log=None):
    with path.open("rb") as f:
        if f.read(6) != b"AC1032":
            raise ValueError("AutoCAD 未生成有效的 DWG 2018 文件。")
    if precomputed_log is not None:
        log = precomputed_log
    else:
        lines = ['(setq ss (ssget "_X" (list (cons 410 (getvar "CTAB")))))',
                 '(princ (strcat "\\nGBCOUNT " (itoa (sslength ss)) "\\n"))',
                 '(setq imgs (ssget "_X" (list (cons 0 "IMAGE"))))',
                 '(if imgs (progn (setq i (sslength imgs)) (repeat i (setq i (1- i) obj (entget (cdr (assoc 340 (entget (ssname imgs i)))))) (princ (strcat "\\nGBASSET " (cdr (assoc 1 obj)) "\\n")))))']
        if parametric is not None:
            lines.extend([*layout_check_commands(),"_.-PARAMETERS","_?"])
        if search_text:
            lines.extend(search_text_commands(search_text))
        log = run_script(path, name, lines, extra_env={"GEARBOT_DISABLE_LIVE_READOUTS":"1"})
    if search_text:
        verify_search_text_log(log, search_text)
    count = re.search(r"(?m)^GBCOUNT (\d+)", log)
    if not count or int(count[1]) < minimum:
        raise ValueError("保存后独立复载检查未通过，图元缺失。")
    refs = set(re.findall(r"(?m)^GBASSET ([^\r\n]+)", log))
    for ref in refs:
        rel = Path(ref)
        if len(rel.parts) != 2 or rel.parts[0].lower() != "assets" or not (path.parent / rel).is_file():
            raise ValueError("DWG 中的外部图像未能随图纸保存。")
    if expected_assets is not None and refs != expected_assets:
        raise ValueError("参数化图与二维图的外部图像引用不一致。")
    if parametric is not None:
        expected={row["name"] for row in parametric["parameterTable"]}
        visible=parameter_panel(log)
        if visible!=expected:
            raise ValueError(f"AutoCAD 参数管理器与索引不一致（应显示 {len(expected)} 项，读到 {len(visible)} 项）。")
        parametric["coverageStats"]["visibleNativeParameters"]=len(visible)
        nominal=parametric["coverageStats"]["readoutLayout"]["nominal"]
        reopened=readout_layout(log,'CHECK')
        reopened['moved']=nominal['moved']
        nominal.update(reopened)
    return int(count[1]), refs


def profile_input(raw, red_markup=True):
    # The supplied recipe identifies PDF layers by sheet and entity class. Resolve localized layer names on import.
    doc = ezdxf.readfile(raw)
    for entity in doc.modelspace():
        old = entity.dxf.layer
        m = re.match(r"^PDF(\d*)_", old, re.I)
        if not m:
            continue
        page = int(m[1] or "1")
        sheet = ["第一页", "第二页", "第三页"][page-1] if page <= 3 else f"第{page}页"
        kind = {"HATCH":"实体填充","SOLID":"实体填充","TEXT":"文字","MTEXT":"文字","IMAGE":"图像"}.get(entity.dxftype(),"几何图形")
        layer = sheet + "_" + kind
        if red_markup and (entity.dxf.get("true_color",None) == 0xff0000 or entity.dxf.get("color",256) == 1):
            layer = "PDF_红色批注"
        if layer not in doc.layers:
            doc.layers.add(layer)
        entity.dxf.layer = layer
    doc.saveas("profile-input.dxf")
    return Path.cwd() / "profile-input.dxf"


def inspect_source(raw, pages, digest, options):
    options={**region_catalog(digest),**options}
    preset=verified_recipe(digest)
    automatic=not (preset or options.get("profiles") or options.get("outline_regions"))
    space = ezdxf.readfile(profile_input(raw, red_markup=not automatic)).modelspace()
    candidates = feature_candidates(space,pages,{**options,"automatic":automatic})
    start = options.get("offset",0)
    by_layer = collections.Counter((e.dxf.layer, e.dxftype(), e.dxf.get("lineweight",-1)) for e in space)
    result = dict(sha256=digest, pages=pages, total=len(candidates), offset=start,
                matchedRecipe=preset.get("title") or preset.get("project",{}).get("name") if preset else None,
                hasSolidRecipe=bool((preset or {}).get("part_3d")),
                layers=[dict(layer=k[0],entity=k[1],lineweight=k[2],count=n) for k,n in by_layer.most_common(60)],
                features=[dict(page=page,kind=kind,boundsMm=bounds,layer=ents[0].dxf.layer,
                               lineweight=ents[0].dxf.get("lineweight",-1), points=pts[:12])
                          for kind,ents,pts,page,bounds in candidates[start:start+16]])
    result["profileRegions"]=[dict(page=z["page"],view=z["name"],boundsMm=z["box"],scale=z["scale"])
                              for z in options.get("profiles",[])]
    if automatic:
        models,patterns,rounds=discover(space,pages,{**options,'dense_dimension_pages':dense_sheet_pages(pages)})
        result["inferredFeatures"]=dict(collections.Counter([kind for kind,_,_ in models]
                                           +["bolt_pattern"]*len(patterns)+["round"]*len(rounds)))
    if Path("source.pdf").is_file():
        labels=[]
        with pymupdf.open("source.pdf") as doc:
            for pg in doc:
                if options.get("page") and pg.number+1!=options["page"]:continue
                for x,y,r,b,word,*_ in pg.get_text("words"):
                    if not re.fullmatch(r"[ØøΦφ⌀RrM]?[-+±]?\d+(?:[.,]\d+)?(?:°|[hH]\d+)?",word):continue
                    box=[round(v*25.4/72,3) for v in (x,pg.rect.height-b,r,pg.rect.height-y)]
                    area=options.get("region")
                    if area and not (area[0]<=box[0] and box[2]<=area[2] and area[1]<=box[1] and box[3]<=area[3]):continue
                    labels.append(dict(page=pg.number+1,text=word,boxMm=box))
        result.update(numericTextCandidates=len(labels),numericText=labels[start:start+16])
    if options.get("page") and options["page"] > len(pages):
        raise ValueError("检查页码超出 PDF 页数。")
    if options.get("region"):
        from ezdxf import bbox
        x0,y0,x1,y1 = options["region"]
        shift = pages[options["page"]-1]["x"]
        rows,count = [],0
        for entity in space.query("LINE ARC CIRCLE LWPOLYLINE"):
            box=bbox.extents([entity])
            if (not box.has_data or box.extmax.x < shift+x0 or box.extmin.x > shift+x1
                    or box.extmax.y < y0 or box.extmin.y > y1):
                continue
            count+=1
            if not start < count <= start+16:
                continue
            geom=entity.dxf
            kind=entity.dxftype()
            item=dict(entity=kind,layer=geom.layer,lineweight=geom.get("lineweight",-1))
            if kind=="LINE":
                item.update(start=list(geom.start)[:2],end=list(geom.end)[:2])
            elif kind in ("ARC","CIRCLE"):
                item.update(center=list(geom.center)[:2],radius=geom.radius)
                if kind=="ARC":
                    item.update(anglesDeg=[geom.start_angle,geom.end_angle])
            else:
                item.update(closed=entity.closed,vertices=len(entity),xyBulge=list(entity.get_points("xyb"))[:12])
            rows.append(item)
        result.update(regionEntities=rows,regionEntityCount=count)
    return result


def build_solid(source, target, setup_error):
    if setup_error:
        raise ValueError(setup_error)
    dll = ensure_engine_dll()
    dll_dir = dll.parent.as_posix()
    load = ['(setq oldtrust (getvar "TRUSTEDPATHS"))',
            f'(if (not (vl-string-search "{dll_dir}" oldtrust)) (setvar "TRUSTEDPATHS" (strcat oldtrust ";{dll_dir}")))',
            f'(command "_.NETLOAD" "{dll.as_posix()}")','(setvar "TRUSTEDPATHS" oldtrust)']
    log = run_script(source,"build-solid",load+["BUILD3D"],{"BUILD3D_OUT_DWG":str(target)})
    built = re.search(r"(?m)^BUILD3D_OK [^\r\n]*?vol_final=([\d.eE+\-]+)",log)
    if not built or not target.is_file():
        error = re.search(r"(?m)^BUILD3D_ERROR: ([^\r\n]+)",log)
        raise ValueError("AutoCAD 实体生成失败。" + (error[1][:240] if error else "请核对闭合轮廓和实体特征。"))
    checked = run_script(target,"verify-solid",load+["GEARBOTCHECKSOLID"])
    rows = re.findall(r"(?m)^GBSOLID ([^\r\n]+)",checked)
    if len(rows) != 1:
        raise ValueError("独立重开时未测得一个原生三维实体。")
    unit,volume,*bounds = map(float,rows[0].split())
    if (unit != 4 or len(bounds)!=6 or not all(map(math.isfinite,[volume,*bounds])) or volume <= 0
        or any(bounds[i+3]<=bounds[i] for i in range(3)) or not math.isclose(volume,float(built[1]),abs_tol=0.006,rel_tol=1e-8)):
        raise ValueError("三维实体毫米单位、体积或空间范围复核未通过。")
    return dict(entity="3DSOLID",count=1,volumeMm3=volume,boundsMm=bounds)


def cad_catalog():
    directory = os.environ.get("GEARBOT_CAD_CATALOG")
    return Path(directory) if directory else None


def region_catalog(digest):
    catalog = cad_catalog()
    path = catalog / "drawing-regions.json" if catalog else None
    if path is None or not path.is_file():
        return {}
    return json.loads(path.read_text("utf-8-sig")).get(digest, {})


def verified_recipe(digest):
    catalog = cad_catalog()
    if catalog is None or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    for suffix, parse in ((".json", json.loads), (".yaml", yaml.safe_load)):
        path = catalog / "recipes" / (digest + suffix)
        if path.is_file():
            recipe = parse(path.read_text("utf-8-sig"))
            if recipe and recipe.get("source_sha256") == digest:
                return recipe
    return None


def extend_recipe(profile,custom,options):
    allowed={"source_sha256","extends_builtin","profile_regions","outline_regions","views","macros","params",
             "extracted_sections","lines","polylines","circles","dims","verify"}
    if set(custom)-allowed:
        raise ValueError("增量配方支持视图、参数、提取剖面、线、轮廓、圆、标注和验证，清理规则及三维定义沿用基础配方。")
    for key,dest in (("profile_regions","profiles"),("outline_regions","outline_regions")):
        options[dest]=list(options.get(dest,[]))+list(custom.get(key,[]))
    for key in ("views","macros"):
        existing=profile.setdefault(key,{})
        for name,value in custom.get(key,{}).items():
            if name in existing and existing[name]!=value:raise ValueError(f"增量配方与已有 {key}.{name} 冲突。")
            existing[name]=value
    for key in ("params","extracted_sections","lines","polylines","circles","dims"):
        items=profile.setdefault(key,[])
        field="name" if key=="params" else "id"
        existing={r[field]:r for r in items if field in r}
        for row in custom.get(key,[]):
            if field in row and row[field] in existing:
                if row!=existing[row[field]]:raise ValueError(f"增量配方重复定义了 {row[field]}。")
                continue
            items.append(row)
            if field in row:existing[row[field]]=row
    verify=custom.get("verify",{})
    profile["verify"]["mutations"].update(verify.get("mutations",{}))
    if verify.get("geometry_audit"):
        old=profile["verify"]["geometry_audit"]
        new=verify["geometry_audit"]
        profile["verify"]["geometry_audit"]=(old if isinstance(old,list) else [old])+(new if isinstance(new,list) else [new])


def _run_verify_dwg_script(path, name, search_text=()):
    lines = ['(setq ss (ssget "_X" (list (cons 410 (getvar "CTAB")))))',
             '(princ (strcat "\\nGBCOUNT " (itoa (sslength ss)) "\\n"))',
             '(setq imgs (ssget "_X" (list (cons 0 "IMAGE"))))',
             '(if imgs (progn (setq i (sslength imgs)) (repeat i (setq i (1- i) obj (entget (cdr (assoc 340 (entget (ssname imgs i)))))) (princ (strcat "\\nGBASSET " (cdr (assoc 1 obj)) "\\n")))))',
             *layout_check_commands(), "_.-PARAMETERS", "_?"]
    if search_text:
        lines.extend(search_text_commands(search_text))
    return run_script(path, name, lines, extra_env={"GEARBOT_DISABLE_LIVE_READOUTS":"1"})


def parameterize(raw, pages, target, digest, options, search_text=(), verify_name=None, raw_doc=None, stroked_scale_checked=False):
    job = Path.cwd()
    generic_only=options.get("genericOnly",False)
    if generic_only and (options.get("recipe") or options["mode"]!="both"):
        raise ValueError("纯通用流程用于二维参数化且不接受专用配方。")
    options={**({} if generic_only else region_catalog(digest)),**options}
    preset=None if generic_only else verified_recipe(digest)
    profile=preset
    if options.get("recipe"):
        custom = json.loads(Path(options["recipe"]).read_text("utf-8-sig"))
        if custom.get("source_sha256") != digest:
            raise ValueError("参数配方与本次 PDF 的 SHA-256 不一致。")
        if custom.get("extends_builtin"):
            if not profile or profile["source_sha256"]!=digest:
                raise ValueError("本图未匹配要扩展的内置配方。")
            extend_recipe(profile,custom,options)
        elif custom.get("extend_automatic"):
            if set(custom)-{"source_sha256","extend_automatic","profile_regions","outline_regions"}:
                raise ValueError("自动增补配方仅接受 profile_regions 和 outline_regions。")
            for key,dest in (("profile_regions","profiles"),("outline_regions","outline_regions")):
                if key in custom:
                    options[dest]=list(options.get(dest,[]))+list(custom[key])
            options["extend_automatic"]=True
            profile=None
        elif custom.get("geometry_regions_only"):
            if set(custom)-{"source_sha256","geometry_regions_only","profile_regions","outline_regions"}:
                raise ValueError("测量视图配方只接受已标定的轮廓区域。")
            for key,dest in (("profile_regions","profiles"),("outline_regions","outline_regions")):
                if key in custom:
                    if preset and key=="profile_regions":
                        profile.setdefault(key,[]).extend(custom[key])
                    else:
                        options[dest]=(options.get(dest,[]) if profile and profile["source_sha256"]==digest else [])+custom[key]
            if not profile or profile["source_sha256"]!=digest:profile=None
        else:
            if (profile and profile["source_sha256"]==digest and not options.get("page") and custom.get("coverage_mode")!="recipe_only"
                    and ({p["name"] for p in profile["params"]}-{p["name"] for p in custom.get("params",[])}
                         or (options["mode"]=="solid" and not custom.get("part_3d")))):
                raise ValueError("整图已有经验证的完整配方。请使用 extends_builtin 增加尺寸和几何，以保留原有公差及三维特征。")
            profile=custom
        if profile and not profile.get("verify",{}).get("geometry_audit"):
            raise ValueError("本图配方需要指定 verify.geometry_audit，用原图轮廓核对名义几何。")
    elif not profile or digest != profile["source_sha256"] or options.get("page"):
        profile = None
    for zone in [*options.get("profiles",[]),*options.get("outline_regions",[])]:
        if not (re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,35}",zone.get("name",""))
                and type(zone.get("page")) is int and 1<=zone["page"]<=len(pages)):
            raise ValueError("视图需要有效页码和以字母开头的英文参数前缀。")
        box=zone.get("box",[])
        if len(box)!=4 or not all(math.isfinite(v) for v in box) or box[0]>=box[2] or box[1]>=box[3]:
            raise ValueError("视图范围需要有效的纸面毫米包围框。")
    solid_error = "需要从本图确定旋转剖面和轴线，或确定拉伸轮廓与厚度，并写入配方的 part_3d。"
    if profile:
        if options["mode"] != "solid":
            profile.pop("part_3d",None)
        review,reserved,source_labels=inspect_recipe_sheet(ezdxf.readfile(raw).modelspace(),pages,options)
        raw = profile_input(raw)
        profile["project"] = dict(anchor=profile["project"]["anchor"], raw_dxf=str(raw), out_dir=str(job), out_name="param")
        mutations = profile["verify"]["mutations"]
        if not mutations or any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", k) or not math.isfinite(float(v)) for k,v in mutations.items()):
            raise ValueError("参数配方需要有效的数值改参复载测试。")
        spec = job / "job.yaml"
        spec.write_text(yaml.safe_dump(profile,allow_unicode=True),encoding="utf-8")
        extension={**options,"skip_handles":reserved}
        if "profile_regions" in profile:
            extension["profiles"]=profile["profile_regions"]
        if "outline_regions" in profile:
            extension["outline_regions"]=profile["outline_regions"]
        def supplement(builder):
            if profile.get("coverage_mode")!="recipe_only":return bind_features(builder,pages,extension)
            names,edits,views=bind_source_profiles(builder,pages,profile.get("profile_regions",[]),reserved)
            return names,edits,dict(detected=0,bound=[],profiles=views)
        product = compile_spec(spec,lang="en",supplement=supplement,search_text=search_text,annotation_handles=reserved)
        if profile.get("part_3d"):
            solid_error = product["solid_setup_error"]
        dwg, dxf = product["out_dwg"], product["out_dxf"]
        audit = _geometry_residual_gate(raw,dxf,profile,annotation_handles=reserved)
        if not audit["pass"]:
            failed_view = next(region for region in audit.get("regions", [audit]) if not region["pass"])
            detail = failed_view.get("reason", "参数化轮廓与原图的几何偏差超限")
            reverse = failed_view.get("reverse", {})
            limits = reverse.get("failedLimits", [])
            if limits:
                detail = f"{detail}，反向超限项 {', '.join(limits)}"
            ranked = (reverse if limits else failed_view).get("worst", [])
            if ranked:
                x, y = ranked[0]["sheet"]
                detail = f"{detail}，最大残差位置为图面 ({x:.3f}, {y:.3f}) mm"
            raise ValueError(f"视图 {failed_view['view']} {detail}。")
        parameters = [p["name"] for p in profile["params"]]
        extra_names,extra_edits,coverage=product["extra_coverage"] or ([],{},{'detected':0,'bound':[],'profiles':[]})
        parameters=list(dict.fromkeys(parameters+extra_names))
        mutations={**extra_edits,**mutations}
        coverage["recipeParameters"]=[p["name"] for p in profile["params"]]
        coverage["recipeMarks"]=profile.get("source_marks",{})
        coverage["sourceRounds"]=product["source_rounds"]
        coverage["sourceCallouts"]=product["source_callouts"]
        coverage["dimensionReview"]=review
        coverage["annotationSourceHandles"]=sorted(reserved)
        coverage["recipeReadouts"]=product["recipe_readouts"]
        coverage["pdfSearchTextHandles"]=product["search_text_handles"]
    else:
        options["automatic"]=bool(options.get("extend_automatic")) or not (
            options.get("recipe") or options.get("profiles") or options.get("outline_regions")
            or options.get("basicFallback"))
        dwg, dxf, parameters, mutations, coverage = build_features(
            raw, pages, options, search_text, raw_doc=raw_doc, stroked_scale_checked=stroked_scale_checked)
        audit = None
    moved = job / "changed.dxf"
    bindings = json.loads((dwg.parent / (dwg.stem+"_spec.json")).read_text("utf-8"))
    callouts=coverage.get('sourceCallouts',[])
    shutil.copyfile(dwg, target / "parametric.dwg")
    ensure_engine_dll()

    dxf_read_lock = threading.Lock()

    def _run_trial_branch():
        t_log = cold_reload_mutate(dwg, mutations, job/"changed.dwg", moved)
        if "PARAMSYNC_OK" not in t_log or not moved.is_file():
            return t_log, None, None
        t_layout = saved_readout_layout(job/'changed.dwg', 'verify-trial-readouts')
        t_doc = read_dxf_fast(moved, lock=dxf_read_lock)
        return t_log, t_layout, t_doc

    def _run_native_branch():
        n_dxf = job/'native-edit.dxf'
        cold_reload_mutate(dwg, mutations, job/'native-edit.dwg', n_dxf, run_paramsync=False, load_live_sync=True)
        if not n_dxf.is_file():
            return None, None
        n_layout = saved_readout_layout(job/'native-edit.dwg', 'verify-direct-readouts')
        n_doc = read_dxf_fast(n_dxf, lock=dxf_read_lock)
        return n_layout, n_doc

    verify_log = None
    with ThreadPoolExecutor(max_workers=4) as pool:
        fut_trial = pool.submit(_run_trial_branch)
        fut_native = pool.submit(_run_native_branch) if callouts else None
        fut_verify = (
            pool.submit(_run_verify_dwg_script, target/"parametric.dwg", verify_name,
                        coverage.get('pdfSearchTextHandles', ()))
            if verify_name else None
        )
        nominal_doc = read_dxf_fast(dxf, lock=dxf_read_lock)
        tol_report = verify_tolerance_edits(dwg, dxf, bindings, coverage, job,
                                            before_doc=nominal_doc, executor=pool, read_lock=dxf_read_lock)
        log, trial_layout, moved_doc = fut_trial.result()
        native_result = fut_native.result() if fut_native is not None else None
        if fut_verify is not None:
            verify_log = fut_verify.result()

    if "PARAMSYNC_OK" not in log or moved_doc is None:
        raise ValueError("独立重开 DWG 后的改参操作失败。")
    nominal_cache = {}
    checks = geometry_changes(nominal_doc, moved_doc, coverage, bindings, mutations, nominal_cache=nominal_cache)
    if not checks["changedGeometry"]:
        raise ValueError("改参后没有测到实际轮廓变化。")
    parameters,table,stats=parameter_index(bindings,coverage,parameters,mutations,pages)
    stats['changedByRole']=checks['changedByRole']
    stats['changedByView']=checks['changedByView']
    stats['hatchChecks']=checks['hatchChecks']
    recipe_readouts=coverage.get('recipeReadouts', {})
    stats['readoutReplacement']=dict(
        hiddenPdfSearchText=len(coverage['pdfSearchTextHandles']),
        replacedRecipeText=len(recipe_readouts.get('replaced', ())),
        ambiguousRecipeReadouts=[row['handle'] for row in recipe_readouts.get('ambiguous', ())])
    trial_layout['moved']=readout_layout(log,'LAYOUT')['moved']
    stats['readoutLayout']=dict(
        nominal=readout_layout(dwg.with_name(dwg.stem+'_build.log').read_bytes().decode('utf-16le',errors='replace'),'LAYOUT'),
        trial=trial_layout,
        retainedExtensions=len({h for row in coverage.get('sourceCallouts',())
                                for h in row.get('retainedReadoutExtensions',())}),
        linkedExtensions=len({link['handle'] for row in coverage.get('sourceCallouts',())
                              for link in row.get('linkedReadoutExtensions',())}))
    if callouts:
        native_layout, native_doc = native_result
        if native_doc is None:
            raise ValueError('AutoCAD 直接改参未生成复核文件。')
        direct=geometry_changes(nominal_doc,native_doc,coverage,bindings,mutations,nominal_cache=nominal_cache)
        stats['hatchChecks']['nativeEdit']=direct['hatchChecks']['trial']
        stats['readoutLayout']['nativeEdit']=native_layout
        stats['nativeEditChecks']=dict(controls=len(mutations),combined=True,readouts=direct['verifiedSourceCallouts'],
                                       changedReadouts=direct['changedSourceCallouts'])
        if direct['verifiedAngles']:
            stats['nativeEditChecks']['angles']=len(direct['verifiedAngles'])
        counts=dict(whole=sum(bool(row.get('wholeDimension')) for row in callouts),
                    grouped=sum(bool(row.get('selectionGroup')) and not row.get('wholeDimension') for row in callouts))
        stats['annotationSelection']={**counts,'readoutOnly':len(callouts)-sum(counts.values())}
    callout_names={row['parameter'] for row in coverage.get('sourceCallouts',[])}
    model_controls={row['name'] for row in table if row['geometryTargets']}
    stats['pendingGeometryControls']=sorted(set(stats['pendingGeometryControls']) | (callout_names-model_controls))
    stats['pendingCalloutViews']=[dict(parameter=row['parameter'],view=row['view'],handle=row['handle'])
                                  for row in callouts if row.get('viewGeometryTargets')==0]
    stats['toleranceTrials']=tol_report
    if callout_names:
        measured=[row for row in callouts if row['parameter'] in model_controls and row.get('viewGeometryTargets',1)>0]
        stats['verifiedSourceCallouts']=len(measured)
        stats['changedSourceCallouts']=sum(row['before']['text']!=row['after']['text'] for row in measured)
        stats['verifiedWholeDimensions']=sum(bool(row.get('wholeDimension')) for row in measured)
        stats['linkedReferenceReadouts']=sum(bool(row.get('referenceOnly')) for row in measured)
        stats['changedWholeDimensions']=sum(row['before']!=row['after'] for row in measured if row.get('wholeDimension'))
        with (target/'图面标注复核.csv').open('w',encoding='utf-8-sig',newline='') as output:
            writer=csv.writer(output)
            writer.writerow(['原图视图','参数名','图面名义显示','复载试改显示','关联几何对象数','尺寸对象句柄','选择范围'])
            index={row['name']:row for row in table}
            for row in coverage['sourceCallouts']:
                writer.writerow([row['view'],row['parameter'],row['before']['text'],row['after']['text'],
                                 row.get('viewGeometryTargets',index[row['parameter']]['geometryTargets']),row['handle'],
                                 '整条尺寸' if row.get('wholeDimension') else
                                 '标注组' if row.get('selectionGroup') else '读数，需复核引线'])
    if 'dimensionReview' in coverage:
        if profile:
            match_recipe_readouts(coverage['dimensionReview'],pages,options,source_labels,callouts,
                                  coverage['recipeReadouts'].get('replaced',[]))
        stats['fullSheetReview']=write_dimension_review(target/'整图尺寸核对.csv',pages,
                                                        coverage['dimensionReview'],callouts,table)
    stats['generalPipeline']=summarize_pipeline_capabilities(
        coverage,stats,automatic=bool(options.get('automatic')),
        generic_only=bool(options.get('genericOnly')),
        basic_fallback=bool(options.get('basicFallback')))
    write_index(target/"参数索引.csv",table)
    if coverage.get("linkageGraph",{}).get("links"):
        write_linkage_index(target/"联动关系.csv",coverage["linkageGraph"])
    out = dict(parameters=parameters,parameterTable=table,coverageStats=stats,coverage=coverage,mutations=mutations,geometryAudit=audit,**checks)
    if verify_log is not None:
        out["_verifyLog"] = verify_log
    return out,solid_error


def verified_parameters(raw,pages,target,digest,options,assets,search_text=(),raw_doc=None,stroked_scale_checked=False):
    try:
        result,solid=parameterize(raw,pages,target,digest,options,search_text,verify_name="verify-parametric",
                                  raw_doc=raw_doc,stroked_scale_checked=stroked_scale_checked)
        check_dwg(target/"parametric.dwg","verify-parametric",1,assets,result,
                  search_text=result['coverage']['pdfSearchTextHandles'],
                  precomputed_log=result.pop("_verifyLog", None))
        return result,solid
    except FullSheetReviewRequired:
        raise
    except (ValueError,RuntimeError) as error:
        if options.get("recipe") or (not options.get("genericOnly") and (region_catalog(digest) or verified_recipe(digest))):raise
        cause=str(error)
    # Retry on the original import, never on the partially constrained DWG.
    try:
        result,solid=parameterize(raw,pages,target,digest,{**options,"basicFallback":True},search_text,
                                  verify_name="verify-basic-parametric",stroked_scale_checked=stroked_scale_checked)
        check_dwg(target/"parametric.dwg","verify-basic-parametric",1,assets,result,
                  search_text=result['coverage']['pdfSearchTextHandles'],
                  precomputed_log=result.pop("_verifyLog", None))
    except FullSheetReviewRequired as error:
        raise FullSheetReviewRequired(error.review,cause) from error
    except Exception as error:
        raise ValueError(f"{cause} 基础轮廓复核也未通过：{error}") from error
    result["coverageStats"]["fallbackReason"]=cause
    return result,solid


def main():
    job = Path.cwd()
    options = json.loads((job/"options.json").read_text("utf-8"))
    target = job/"delivery"
    target.mkdir()
    source = job/"input.pdf"
    with source.open("rb") as pdf:
        digest = hashlib.file_digest(pdf, "sha256").hexdigest()
    pages, raw_doc = import_pdf(source, target, return_doc=True)
    if options["mode"] == "inspect":
        (job/"result.json").write_text(json.dumps(inspect_source(job/"raw.dxf",pages,digest,options),ensure_ascii=False),encoding="utf-8")
        return
    editable = target/"editable.dwg"
    search_text = search_text_matches(job/"raw.dxf", pages)
    search_handles = list(search_text)
    if search_handles:
        temporary = target/"editable-clean.dwg"
        log = run_script(editable, "hide-pdf-search-text",
                         ['(setvar "FILEDIA" 0)', *search_text_commands(search_handles, hide=True),
                          f'(command "_.SAVEAS" "_2018" "{local_path(temporary)}")'])
        verify_search_text_log(log, search_handles)
        temporary.replace(editable)
    total, assets = check_dwg(editable, "verify-editable", sum(p["objects"] for p in pages),
                              search_text=search_handles)
    report = dict(source=options["name"],sha256=digest,pages=pages,objects=total,units="图纸空间毫米")
    if options.get("genericOnly"):
        report['genericOnly']=True
    report['hiddenPdfSearchText'] = len(search_text)
    if options["mode"] != "editable":
        try:
            report["parametric"],solid_error = verified_parameters(
                job/"raw.dxf",pages,target,digest,options,assets,search_text,
                raw_doc=raw_doc,stroked_scale_checked=True)
        except FullSheetReviewRequired as error:
            for name in ("parametric.dwg","参数索引.csv","图面标注复核.csv"):
                (target/name).unlink(missing_ok=True)
            report['fullSheetReview']=write_dimension_review(target/'整图尺寸核对.csv',
                                                              pages,error.review,[],[])
            report["parameterError"]=str(error)
        except Exception as error:
            report.pop("parametric",None)
            (target/"parametric.dwg").unlink(missing_ok=True)
            (target/"参数索引.csv").unlink(missing_ok=True)
            (target/"图面标注复核.csv").unlink(missing_ok=True)
            (target/"整图尺寸核对.csv").unlink(missing_ok=True)
            report["parameterError"] = str(error)
            try:
                review,_,_=inspect_recipe_sheet(ezdxf.readfile(job/"raw.dxf").modelspace(),pages,options)
                report['fullSheetReview']=write_dimension_review(target/'整图尺寸核对.csv',pages,review,[],[])
            except Exception as review_error:
                report['dimensionReviewError']=str(review_error)
    if options["mode"] == "solid" and report.get("parametric"):
        try:
            report["solid"] = build_solid(target/"parametric.dwg",target/"solid.dwg",solid_error)
        except Exception as error:
            (target/"solid.dwg").unlink(missing_ok=True)
            report["solidError"] = str(error)
    stem = Path(options["name"]).stem[:95]
    files = []
    for old, suffix in [("editable.dwg","二维"),("parametric.dwg","参数化"),("solid.dwg","三维实体")]:
        if (target/old).exists():
            name = f"{stem}-{suffix}.dwg"
            (target/old).rename(target/name)
            files.append(name)
    report["imageAssets"] = len(assets)
    if (target/"参数索引.csv").is_file():
        files.append("参数索引.csv")
    for name in ('图面标注复核.csv','整图尺寸核对.csv','联动关系.csv'):
        if (target/name).is_file():
            files.append(name)
    (target/"转换记录.json").write_text(json.dumps(report,ensure_ascii=False,indent=2), encoding="utf-8")
    if assets:
        name = stem + "-含图像.zip"
        with zipfile.ZipFile(target/name, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for item in files + sorted(assets) + ["转换记录.json"]:
                z.write(target/item,item)
        files.append(name)
    report["files"] = files + ["转换记录.json"]
    (job/"result.json").write_text(json.dumps(report,ensure_ascii=False),encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
