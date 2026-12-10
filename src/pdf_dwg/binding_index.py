"""Trace design controls through formulas to native geometry handles."""
import csv
import re
from collections import Counter, defaultdict

from engine.param_builder import eval_expr


def parameter_index(bindings, coverage, design_names, mutations, pages):
    variables={row["name"]:row for row in bindings["vars"]}
    values,upstream={},{}
    handles=defaultdict(set)
    target_pages=defaultdict(set)
    for name,row in variables.items():
        expr=row.get("expr")
        values[name]=eval_expr(expr,values) if expr else row["value"]
        deps={name}
        for dep in re.findall(r"[A-Za-z_]\w*",expr or ""):
            deps.update(upstream.get(dep,()))
        upstream[name]=deps
    for items,keys in ((bindings["bind_vertices"],("fx","fy")),
                       (bindings["bind_circles"],("cx_expr","cy_expr","dia_expr"))):
        for item in items:
            if item.get("dimensionGuide"):continue
            x=item["ax"]+item.get("vx",item.get("cx_val",0))
            page=next((p["page"] for p in pages if p["x"]-.01<=x<=p["x"]+p["widthMm"]+.01),None)
            for key in keys:
                for dep in re.findall(r"[A-Za-z_]\w*",str(item.get(key) or "")):
                    for name in upstream.get(dep,()):
                        handles[name].add(item["handle"])
                        if page:
                            target_pages[name].add(page)
    evidence={}
    units={}
    views=defaultdict(set)
    for feature in coverage.get("bound",[]):
        for name in feature.get("steps",{}):evidence[name]="纸面台阶位置"
        for name in feature["parameters"]:
            evidence[name]="纸面孔径" if feature["kind"]=="circle" else "纸面轮廓宽高"
            if feature.get("view"):views[name].add(feature["view"])
        if feature.get("scaleNote"):
            for name in [*feature["parameters"],*feature.get("steps",{})]:
                units[name]="零件 mm"
                evidence[name]={"纸面台阶位置":"台阶位置","纸面孔径":"圆直径","纸面轮廓宽高":"轮廓宽高"}[evidence[name]]
    for item in coverage.get("discovered",[]):
        for name,role in item["parameters"].items():
            evidence[name]=role
            units[name]="°" if role=="斜面角度" else "零件 mm" if item["scaleNote"] else "图纸 mm"
            views[name].add(item["view"])
    for profile in coverage.get("profiles",[]):
        for name,row in profile["parameters"].items():
            evidence[name]=row["source"]
            views[name].add(profile["view"])
    for name,row in coverage.get("centerStations",{}).items():
        evidence[name]=row["source"]
        units[name]="零件 mm" if row.get("scaleNote") else "图纸 mm"
        views[name].add(row["view"])
    for name in coverage.get("recipeParameters",[]):
        evidence[name]="配方设计量"
    descriptions={}
    for name,item in coverage.get("recipeMarks",{}).items():
        if name not in variables:raise ValueError(f"图纸标注 {name} 缺少对应的参数定义。")
        evidence[name]="图纸标注"
        units[name]=item.get("unit","零件 mm")
        descriptions[name]=item["label"]
        views[name].update(item.get("views",[]))
    for source in coverage.get("sourceRounds",[]):
        for name in source["parameters"]:views[name].add(source["view"])
    for source in coverage.get("sourceCallouts",[]):
        for name in source.get("parameters",[source["parameter"]]):
            views[name].add(source["view"])
        direct=source.get("directControl")
        if direct:
            evidence[direct]="标注端点"
            descriptions[direct]=source["sourceText"]
            if direct in coverage.get('sourceDesignNames',()):
                units[direct]='零件 mm'
                for variable,role in zip(source.get('deviations',()),('图纸名义尺寸','图纸上偏差','图纸下偏差')):
                    evidence[variable]=role
                    units[variable]='零件 mm'
                    descriptions[variable]=source['sourceText']
                    views[variable].add(source['view'])
    marked={name for name,role in evidence.items() if role in {"标注校准","标注端点","标注尺寸链","图纸标注"}}
    for name in marked:
        for suffix,role in (("_Min","标注尺寸下限"),("_Max","标注尺寸上限")):
            limit=name+suffix
            if limit in variables and limit in upstream[name]:
                evidence[limit]=role
                units[limit]=units.get(name,"零件 mm")
                if name in descriptions:descriptions[limit]=descriptions[name]+("下限" if suffix=="_Min" else "上限")
                views[limit].update(views[name])
    declared=set(design_names)
    published=[n for n in dict.fromkeys(design_names) if handles[n]]
    table=[]
    for name,row in variables.items():
        feature=evidence.get(name,"配方辅助量")
        unit=("图纸 mm" if feature in ("纸面孔径","纸面轮廓宽高","纸面台阶位置","孔心相对基准")
              else "无量纲" if name=="Tol_State" else "°" if "angle" in name.lower()
              else "零件 mm" if feature in ("轮廓实测","标注校准","标注端点","标注尺寸链") else "见配方")
        table.append(dict(name=name,value=values[name],expression=row.get("expr"),editable=not row.get("expr"),
                          testValue=mutations.get(name),role=feature,unit=units.get(name,unit),pages=sorted(target_pages[name]),
                          views=sorted(views[name]),geometryTargets=len(handles[name]),design=name in declared,
                          label=descriptions.get(name)))
    counts=dict(Counter(evidence.get(name,"配方设计量") for name in published))
    stats=dict(linkedDesign=len(published),directlyEditableDesign=sum(not variables[n].get("expr") for n in published),
               linkedEditableControls=sum(r["editable"] and r["geometryTargets"]>0 for r in table),
               trialEdits=len(mutations),byEvidence=counts,unboundDesign=sorted(declared-set(published)),
               markedDesign=sum(n in marked for n in published),
               byPage={p["page"]:sum(p["page"] in target_pages[n] for n in published) for p in pages},
               pendingViews=[dict(page=z["page"],view=z["view"],unmatchedMarks=z.get("unmatchedMarks",[]),
                                  reason=z.get("reason")) for z in coverage.get("profiles",[])
                             if z.get("reason") or z.get("unmatchedMarks")])
    stats["automaticDiscovery"]=bool(coverage.get("automatic"))
    stats["inferredFeatures"]=dict(Counter(f["kind"] for f in coverage.get("discovered",[])))
    if coverage.get("skippedDenseLinework"):
        stats["skippedDenseLinework"]=coverage["skippedDenseLinework"]
    if "dimensionRecognition" in coverage:
        stats["dimensionRecognition"]=coverage["dimensionRecognition"]
    if "designParameterScope" in coverage:
        stats["designParameterScope"]=coverage["designParameterScope"]
    return published,table,stats


def write_index(path,table):
    with path.open("w",encoding="utf-8-sig",newline="") as out:
        writer=csv.writer(out)
        writer.writerow(["参数名","名义值","单位","来源","页码","视图","几何对象数","直接可改","试改值","表达式","设计量","图纸尺寸"])
        for r in table:
            writer.writerow([r["name"],r["value"],r["unit"],r["role"],",".join(map(str,r["pages"])),
                             ",".join(r["views"]),r["geometryTargets"],"是" if r["editable"] else "否",
                             r["testValue"],r["expression"],"是" if r["design"] else "否",r["label"]])
