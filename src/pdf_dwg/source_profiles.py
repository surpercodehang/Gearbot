"""Drive measured lands and shoulders in a calibrated view of the source PDF."""
from bisect import bisect_left
from collections import defaultdict
import math
import re

from ezdxf.path import make_path
from geometry_roles import register_target


def source_chains(space, box, weights, scale, min_span, snap, excluded=()):
    """Select connected outline strokes, keeping disconnected labels and hatching out."""
    rows, parent, buckets = [], [], defaultdict(list)
    def root(i):
        while i != parent[i]:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for ent in space.query("LINE LWPOLYLINE ARC SPLINE"):
        if ent.dxf.handle in excluded:
            continue
        if (ent.dxf.layer.startswith(("Defpoints","PARAM_")) or ent.dxf.get("lineweight",-1) not in weights
                or ent.dxf.get("true_color",None)==0xff0000 or ent.dxf.get("color",256)==1):
            continue
        if ent.dxftype()=="LWPOLYLINE" and not ent.has_arc:
            points=[tuple(p) for p in ent.get_points("xy")]
            closed=ent.closed
        elif ent.dxftype()=="LINE":
            points=[tuple(ent.dxf.start)[:2],tuple(ent.dxf.end)[:2]]
            closed=False
        else:
            path=make_path(ent)
            points=[tuple(p)[:2] for p in path.flattening(distance=min(0.01,0.01*scale),segments=4)]
            closed=path.is_closed
        if len(points)>1 and math.dist(points[0],points[-1])<1e-6:
            points.pop()
            closed=True
        if len(points)<2 or not all(box[0]<=x<=box[2] and box[1]<=y<=box[3] for x,y in points):
            continue
        i=len(rows)
        rows.append((ent,points,closed))
        parent.append(i)
        for x,y in (points[0],points[-1]):
            gx,gy=math.floor(x/snap),math.floor(y/snap)
            for a in range(gx-1,gx+2):
                for b in range(gy-1,gy+2):
                    for px,py,j in buckets.get((a,b),()):
                        if math.hypot(x-px,y-py)<=snap:
                            parent[root(i)]=root(j)
            buckets[gx,gy].append((x,y,i))
    components=defaultdict(list)
    for i,row in enumerate(rows):
        components[root(i)].append(row)
    for group in components.values():
        xy=[p for _,pts,_ in group for p in pts]
        span=max(max(a)-min(a) for a in zip(*xy))
        if span>=min_span:
            yield group


def nominal(mark):
    if isinstance(mark,dict):
        low,high=mark["min"],mark["max"]
        if not (math.isfinite(low) and math.isfinite(high) and low<=high):
            raise ValueError("标注极限需要有限的下限和上限。")
        return (low+high)/2
    return float(mark)


def station_map(support, datum, scale, label, axis, mirror, marks, spans, tolerance, builder, evidence,
                mark_points=None, station_at=None, named_only=False):
    # Merge jitter at a common projected shoulder; keep physical offsets for every
    # original vertex so that even a rounded PDF has its original nominal shape.
    factor=2 if mirror else 1
    def project(coord):
        return (abs(coord-datum) if mirror else coord-datum)*factor/scale

    clusters=[]
    for val,weight in sorted((project(coord),w) for coord,w in support):
        if clusters and abs(val-clusters[-1][0]/clusters[-1][1]) <= .035*factor/scale:
            clusters[-1][0]+=val*weight
            clusters[-1][1]+=weight
        else:
            clusters.append([val*weight,weight])
    values=sorted(c/w for c,w in clusters)
    def position(point):
        value=project(station_at(point))
        return 0.0 if abs(value)*scale/factor<.001 else value

    explicit={}
    for name,point in (mark_points or {}).items():
        if name not in marks:
            raise ValueError(f"{label} 的轮廓端点 {name} 缺少对应的标注值。")
        value=position(point)
        if not value or value in explicit:
            raise ValueError(f"{label} 的标注 {name} 与基准或另一个标注使用同一站位。")
        if abs(value-nominal(marks[name]))*scale/factor>2*tolerance:
            raise ValueError(f"{label} 的标注 {name} 与端点距离不符，请核对基准及视图比例。")
        explicit[value]=name
    anchored=set(explicit)
    for span in spans:
        for side in ("from", "to"):
            if side+"Point" in span:
                anchored.add(position(span[side+"Point"]))
    keys=sorted({0.0,*anchored,*(v for v in values if abs(v)*scale/factor>=.035
                                 and all(abs(v-k)*scale/factor>.008 for k in anchored))})
    links={}
    for span in spans:
        endpoints=[]
        for side in ("from","to"):
            if side+"Point" in span:
                endpoints.append(position(span[side+"Point"]))
            else:
                expected=span[side]
                nearest=min(keys,key=lambda k:abs(k-expected))
                if abs(nearest-expected)*scale/factor>tolerance:
                    raise ValueError(f'{label} 的标注 {span["name"]} 端点未对上轮廓站位。')
                endpoints.append(nearest)
        start,end=endpoints
        if (start==end or end==0 or end in links or end in explicit
                or abs(abs(end-start)-nominal(span["value"]))*scale/factor>2*tolerance):
            raise ValueError(f'{label} 的标注 {span["name"]} 未能与两个不同的轮廓站位对应。')
        links[end]=(start,span)
    def register(name,mark,source):
        value=nominal(mark)
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,60}",name) or not math.isfinite(value):
            raise ValueError("图纸标注需要有效的参数名和有限数值。")
        if name not in builder.env:
            if isinstance(mark,dict):
                builder.add_tol_var(name,"limits",min_val=mark["min"],max_val=mark["max"])
            else:
                builder.add_var(name,value)
        elif abs(builder.env[name]-value)>.0001:
            raise ValueError(f"视图站位与同名参数不一致：{name}")
        elif isinstance(mark,dict):
            previous=builder.tol_vars.get(name,{})
            if previous.get("min")!=mark["min"] or previous.get("max")!=mark["max"]:
                raise ValueError(f"不同视图中同名参数的标注极限不一致：{name}")
        evidence[name]=dict(view=label,axis=axis,nominal=value,source=source)
        return f"({name}-({value:.10g}))"
    delta={0.0:""}
    free_marks={name:mark for name,mark in marks.items() if name not in explicit.values()}
    def displacement(value,trail):
        if value in delta:return delta[value]
        if value in trail:raise ValueError("尺寸链中存在循环依赖。")
        if value in links:
            start,span=links[value]
            prior=displacement(start,trail|{value})
            ref=register(span["name"],span["value"],"标注尺寸链")
            expr=f"({prior or '0'})+({1 if value>start else -1})*{ref}"
        elif value in explicit:
            name=explicit[value]
            expr=register(name,marks[name],"标注端点")
        else:
            near=min(free_marks,key=lambda key:abs(nominal(free_marks[key])-value),default=None)
            if near and abs(nominal(free_marks[near])-value)*scale/factor<=tolerance:
                expr=register(near,free_marks[near],"标注校准")
            elif named_only:
                expr=""
            else:
                expr=register(f"{label}_{axis}{keys.index(value)+1:03d}",round(value,7),"轮廓实测")
        delta[value]=expr
        return expr
    for key in keys:displacement(key,set())
    def coordinate(sheet):
        raw=(sheet-datum)/scale
        value=project(sheet)
        i=bisect_left(keys,value)
        lo,hi=keys[max(0,i-1)],keys[min(len(keys)-1,i)]
        ratio=max(0,min(1,(value-lo)/(hi-lo))) if hi!=lo else 0
        terms=[]
        for station,weight in ((lo,1-ratio),(hi,ratio)):
            if delta[station] and weight>1e-8:
                coefficient=weight*(-1 if mirror and raw<0 else 1)/factor
                terms.append(f"({coefficient:.10g})*({delta[station]})")
        return f"{raw:.10f}+"+"+".join(terms) if terms else raw
    return coordinate


def bind_source_profiles(builder,pages,regions,excluded=()):
    names,mutations,coverage=[],{},[]
    existing=set(builder.env)
    for z in regions:
        label=z["name"]
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,35}",label):
            raise ValueError("视图名字必须是以字母开头的参数前缀。")
        page=pages[z["page"]-1]
        left,bottom,right,top=z["box"]
        box=(page["x"]+left,bottom,page["x"]+right,top)
        scale=float(z["scale"])
        if not math.isfinite(scale) or scale<=0 or not z.get("lineweights"):
            raise ValueError("开放剖面需要核实的比例和轮廓线宽。")
        snap=float(z.get("snapMm",.012))
        if not 0<snap<=.15:
            raise ValueError("轮廓连接容差应在 0 至 0.15 图纸毫米之间。")
        expected_marks=set(z.get("xMarks",{})) | set(z.get("yMarks",{}))
        spans=[*z.get("xSpans",[]),*z.get("ySpans",[])]
        expected_marks.update(span["name"] for span in spans)
        points=[*z.get("xMarkPoints",{}).values(),*z.get("yMarkPoints",{}).values()]
        points.extend(span[key] for span in spans for key in ("fromPoint","toPoint") if key in span)
        witnesses=[(x+page["x"],y) for x,y in points]
        support=[[],[]]
        selected=[]
        for group in source_chains(builder.msp,box,z["lineweights"],scale,z.get("minSpanMm",2.5),snap,excluded):
            sides=[[],[]]
            for _,pts,closed in group:
                for a,b in zip(pts,pts[1:]+(pts[:1] if closed else [])):
                    for axis in range(2):
                        length=abs(a[1-axis]-b[1-axis])
                        if length>=z.get("minLandMm",.4) and abs(a[axis]-b[axis])<=min(.015,length*.008):
                            sides[axis].append(((a[axis]+b[axis])/2,length))
            if not (sides[0] or sides[1] or any(math.dist(p,w)<=.055 for _,pts,_ in group for p in pts for w in witnesses)):
                continue
            selected.extend(group)
            for axis in range(2):
                support[axis].extend(sides[axis])
        if not selected:
            coverage.append(dict(view=label,page=z["page"],scale=scale,boundsMm=list(box),parameters={},
                                 unmatchedMarks=sorted(expected_marks),
                                 reason="未找到有直线台面或轴肩支持的连通轮廓。"))
            continue
        def first_station(axis):
            if support[axis]:
                return min(v for v,_ in support[axis])
            return min(pt[axis] for _,points,_ in selected for pt in points)
        ox,oy=z.get("origin",[first_station(0)-page["x"],first_station(1)])
        ox+=page["x"]
        evidence={}
        tolerance=float(z.get("markToleranceMm",.035))
        if not 0<tolerance<=.15:raise ValueError("标注对齐容差必须介于 0 和 0.15 图纸毫米之间。")
        vertices=sorted({tuple(point) for _,points,_ in selected for point in points})
        def station_at(point,axis):
            if len(point)!=2 or not all(math.isfinite(v) for v in point):
                raise ValueError(f"{label} 的尺寸端点必须为本页纸面毫米坐标。")
            target=(point[0]+page["x"],point[1])
            actual=min(vertices,key=lambda vertex:math.dist(vertex,target))
            if math.dist(actual,target)>min(tolerance,.06):
                raise ValueError(f"{label} 的尺寸端点 {point} 附近没有选中的真实轮廓。")
            return actual[axis]

        xf=station_map(support[0],ox,scale,label,"X",False,z.get("xMarks",{}),z.get("xSpans",[]),tolerance,builder,evidence,
                       z.get("xMarkPoints"),lambda point:station_at(point,0),z.get("namedOnly",False))
        mirror=bool(z.get("mirrorY",False))
        yf=station_map(support[1],oy,scale,label,"D" if mirror else "Y",mirror,z.get("yMarks",{}),z.get("ySpans",[]),tolerance,builder,evidence,
                       z.get("yMarkPoints"),lambda point:station_at(point,1),z.get("namedOnly",False))
        anchor=(box[0]-30,box[1]-30)
        minimum_stroke=float(z.get("bindMinStrokeMm",0))
        bound_entities=0
        referenced=set()
        for ent,points,closed in selected:
            if minimum_stroke:
                x,y=zip(*points)
                if max(max(x)-min(x),max(y)-min(y))<minimum_stroke:continue
            local=[(xf(x),yf(y)) for x,y in points]
            if not any(isinstance(c,str) for pt in local for c in pt):
                continue
            if minimum_stroke:
                referenced.update(token for point in local for coord in point if isinstance(coord,str)
                                  for token in re.findall(r"[A-Za-z_]\w*",coord))
            handle=builder.add_param_polyline(local,ox,oy,scale,anchor,closed=closed,lineweight=ent.dxf.lineweight)
            dest=builder.doc.entitydb[handle]
            register_target(builder, handle, label, {})
            for attr in ("color","true_color","linetype"):
                if ent.dxf.hasattr(attr):dest.dxf.set(attr,ent.dxf.get(attr))
            builder.msp.delete_entity(ent)
            bound_entities+=1
        if minimum_stroke:evidence={name:item for name,item in evidence.items() if name in referenced}
        names.extend(n for n in evidence if n not in names)
        for i,(name,row) in enumerate(evidence.items()):
            # Keep increments well below the smallest measured shoulder spacing.
            if name not in existing:
                tol=builder.tol_vars.get(name)
                keys=[tol["min_var"],tol["max_var"]] if tol else [name]
                for key in keys:mutations[key]=round(builder.env[key] + (.015 if i%2 else -.012),7)
        report=dict(view=label,page=z["page"],scale=scale,originMm=[ox,oy],
                    boundsMm=list(box),sourceEntities=len(selected),boundEntities=bound_entities,parameters=evidence,
                    unmatchedMarks=sorted(expected_marks-evidence.keys()))
        if not evidence:report["reason"]="可测基准之间未形成独立尺寸。"
        coverage.append(report)
    return names,mutations,coverage
