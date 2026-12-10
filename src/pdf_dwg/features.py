from collections import defaultdict
import math
from pathlib import Path

import ezdxf
from engine.param_builder import ParametricDrawingBuilder, eval_expr
from source_profiles import bind_source_profiles
from inferred_features import add_terms, bind_discovered, check_inferred_changes, resolve_scale
from drawing_topology import dense_sheet_pages
from ezdxf.math import Vec2, is_point_in_polygon_2d


def straight_chains(space, ignored=()):
    """Follow connected paths with unambiguous endpoints, preserving open contours."""
    edges = []
    adjacent = defaultdict(list)
    for entity in space:
        if entity.dxf.handle in ignored:
            continue
        if entity.dxftype() == "LINE":
            points = [tuple(entity.dxf.start)[:2], tuple(entity.dxf.end)[:2]]
        elif entity.dxftype() == "LWPOLYLINE":
            vertices = list(entity.get_points("xyb"))
            if len(vertices) < 2 or any(abs(p[2]) > 1e-9 for p in vertices):
                continue
            points = [(p[0],p[1]) for p in vertices]
            if entity.closed or math.dist(points[0],points[-1]) < 1e-5:
                if math.dist(points[0],points[-1]) < 1e-5:
                    points.pop()
                yield [entity],points,True
                continue
        else:
            continue
        def key(p):
            return entity.dxf.layer, entity.dxf.get("lineweight",-1), round(p[0],4), round(p[1],4)
        a,b = key(points[0]),key(points[-1])
        idx = len(edges)
        edges.append((entity,points,a,b))
        adjacent[a].append(idx)
        adjacent[b].append(idx)
    visited = set()
    starts=[(ids[0],at) for at,ids in adjacent.items() if len(ids)==1]
    starts.extend((idx,edge[2]) for idx,edge in enumerate(edges))
    for idx,first in starts:
        if idx in visited:
            continue
        group,points = [],[]
        at = first
        while idx not in visited and len(adjacent[at])<=2:
            visited.add(idx)
            entity,part,a,b = edges[idx]
            if at == b:
                part = part[::-1]
            group.append(entity)
            points.extend(part[:-1])
            at = b if at == a else a
            if at == first:
                yield group,points,True
                break
            if len(adjacent[at])!=2:
                if len(adjacent[at])==1 and len(adjacent[first])==1:
                    yield group,points+[part[-1]],False
                break
            idx = next((i for i in adjacent[at] if i not in visited),idx)


def split_circles(space):
    """Combine coplanar arcs only when their angular intervals tile one full turn."""
    groups = defaultdict(list)
    for entity in space.query("ARC LWPOLYLINE"):
        if entity.dxftype() == "LWPOLYLINE" and not entity.has_arc:
            continue
        arcs = [entity] if entity.dxftype() == "ARC" else list(entity.virtual_entities())
        if not arcs or any(a.dxftype() != "ARC" or not a.dxf.extrusion.isclose((0,0,1)) for a in arcs):
            continue
        first = arcs[0].dxf
        if any(not a.dxf.center.isclose(first.center, rel_tol=0, abs_tol=1e-5)
               or abs(a.dxf.radius-first.radius)>1e-5 for a in arcs):
            continue
        style = tuple(entity.dxf.get(k) for k in ("layer","lineweight","color","true_color","linetype"))
        key = (style, *[round(n,5) for n in (*first.center,first.radius)])
        intervals = []
        for arc in arcs:
            start = arc.dxf.start_angle % 360
            end = start + (arc.dxf.end_angle - start) % 360
            intervals.append((start,min(end,360)))
            if end > 360:
                intervals.append((0,end-360))
        groups[key].append((entity,intervals))
    for (_,cx,cy,_,radius), pieces in groups.items():
        end = 0.0
        for start,stop in sorted(i for _,intervals in pieces for i in intervals):
            if abs(start-end)>0.001:
                break
            end=stop
        else:
            if abs(end-360)<0.001:
                yield ("circle",[e for e,_ in pieces],[(cx-radius,cy-radius),(cx+radius,cy+radius)])


def feature_candidates(space, pages, options):
    # Drawing frames may be considerably inset (e.g. a letter PDF with a scanned
    # markup in its margin). Count native annotations separately from part contours.
    from bisect import bisect_left,bisect_right
    from ezdxf import bbox
    labels=[]
    for e in space.query("TEXT MTEXT"):
        b=bbox.extents([e])
        if b.has_data:
            labels.append((b.center.x,b.center.y,b.size.x,b.size.y))
    labels.sort()
    label_x=[p[0] for p in labels]

    features = []
    for e in space.query("CIRCLE"):
        c,r = e.dxf.center, e.dxf.radius
        features.append(("circle",[e],[(c.x-r,c.y-r),(c.x+r,c.y+r)]))
    features.extend(split_circles(space))
    exact={e.dxf.handle for _,entities,_ in features for e in entities}
    for c in options.get("fitted_circles",[]):
        if any(e.dxf.handle in exact for e in c.entities):continue
        x,y=c.center;r=c.radius
        features.append(("circle",c.entities,[(x-r,y-r),(x+r,y+r)]))
    ignored=set(options.get("skip_handles",()))
    for ents,pts,closed in straight_chains(space,ignored):
        if closed and len(pts)>=3:
            features.append(("outline",ents,pts))
        elif len(pts)>=5:
            directions=[(abs(a[0]-b[0]),abs(a[1]-b[1])) for a,b in zip(pts,pts[1:])]
            # An isolated stepped profile needs lands and shoulders. Leaders and
            # isolated dimension/extension lines have no such geometry.
            if all(sum(d[j]>.8 and d[1-j]<.015 for d in directions)>=2 for j in (0,1)):
                features.append(("open_outline",ents,pts))
    picked = []
    region = options.get("region")
    zones=[] if region else options.get("outline_regions",[])
    occupied=options.get("occupied",set())
    enclosures=list(options.get("inferred_enclosures",[]))
    if options.get("automatic"):
        for kind,ents,pts in features:
            if kind!="circle" and not (kind=="outline" and len(pts)==4):continue
            xs,ys=zip(*pts);l,r,b,t=min(xs),max(xs),min(ys),max(ys)
            if min(r-l,t-b)<4:continue
            sheet=next((p for p in pages if p["x"]<=l and r<=p["x"]+p["widthMm"]+.01),None)
            if not sheet or (r-l>.8*sheet["widthMm"] and t-b>.7*sheet["heightMm"]):continue
            enclosures.append((kind,(l,b,r,t),ents[0].dxf.layer,ents[0].dxf.get("lineweight",-1),pts))
    for kind, entities, pts in features:
        x0,x1 = min(x for x,y in pts),max(x for x,y in pts)
        y0,y1 = min(y for x,y in pts),max(y for x,y in pts)
        if any(e.dxf.handle in ignored or e.dxf.layer.startswith(("PARAM_","Defpoints","PDF_红色批注"))
               or (not options.get("automatic") and (e.dxf.get("true_color",None)==0xff0000 or e.dxf.get("color",256)==1)) for e in entities):
            continue
        if kind=="circle" and (round((x0+x1)/2,3),round((y0+y1)/2,3),round((x1-x0)/2,3)) in occupied:
            continue
        w,h = x1-x0,y1-y0
        sheet = next((p for p in pages if p["x"]-0.01<=x0 and x1<=p["x"]+p["widthMm"]+0.01),None)
        if not sheet or (options.get("page") and sheet["page"] != options["page"]):
            continue
        if zones and not any(z["page"]==sheet["page"] and
                z["box"][0]<=x0-sheet["x"] and x1-sheet["x"]<=z["box"][2] and z["box"][1]<=y0 and y1<=z["box"][3]
                and (not z.get("lineweights") or entities[0].dxf.get("lineweight",-1) in z["lineweights"]) for z in zones):
            continue
        if region:
            if not (sheet["x"]+region[0]<=x0 and y0>=region[1] and x1<=sheet["x"]+region[2] and y1<=region[3]):
                continue
        else:
            if w>sheet["widthMm"]*.80 and h>sheet["heightMm"]*.70:continue
            if min(w,h)<(1.0 if kind=="circle" and zones else 3.0):
                if kind!="circle" or w<.5:continue
                center=Vec2(x0+w/2,y0+h/2)
                def inside(item):
                    shape,(l,b,r,t),layer,weight,points=item
                    if (layer!=entities[0].dxf.layer or weight!=entities[0].dxf.get("lineweight",-1)
                            or not(l<x0 and x1<r and b<y0 and y1<t)):return False
                    if shape=="circle":return center.distance(Vec2((l+r)/2,(b+t)/2))+w/2<(r-l)/2
                    return is_point_in_polygon_2d(center,[Vec2(p) for p in points])==1
                if not any(inside(item) for item in enclosures):continue
        if min(w,h)<0.01:
            continue
        if kind=="outline" and not region and len(pts)==4 and all(abs(a[0]-b[0])<0.005 or abs(a[1]-b[1])<0.005 for a,b in zip(pts,pts[1:]+pts[:1])):
            # A close-fitting rectangle around an MTEXT is commonly a boxed basic
            # dimension or table cell. Leave the source annotation editable as-is.
            inside=labels[bisect_left(label_x,x0):bisect_right(label_x,x1)]
            if any(y0<=ty<=y1 and tw>=w*.35 and th>=h*.35 for _,ty,tw,th in inside):
                continue
        picked.append((kind,entities,pts,sheet["page"],(x0,y0,w,h)))
    picked.sort(key=lambda f:(f[3],-f[4][2]*f[4][3],f[4][0],f[4][1]))
    return picked


def feature_view(page,bounds,pages,zones):
    x,y,w,h=bounds
    left=x-pages[page-1]["x"]
    return next((z for z in zones if z["page"]==page and z["box"][0]<=left and left+w<=z["box"][2]
                 and z["box"][1]<=y and y+h<=z["box"][3]),None)


def locate_centers(builder,picked,pages,zones,automatic=False,discovered=()):
    """Share signed center spacings within one identified view, including concentric rings."""
    groups=defaultdict(list)
    frames={}
    if not zones:
        contours=[(w*h,f"Outline{i}",page,(x,y,x+w,y+h),[Vec2(p) for p in pts])
                  for i,(kind,_,pts,page,(x,y,w,h)) in enumerate(picked,1) if kind=="outline"]
        for row in discovered:
            if row["kind"]!="plate":continue
            l,b,r,t=row["boundsMm"]
            poly=builder.doc.entitydb[row["handles"][0]]
            contours.append(((r-l)*(t-b),row["view"],row["page"],(l,b,r,t),[Vec2(p) for p in poly.get_points("xy")]))
        contours.sort(key=lambda c:c[0])
        if automatic:
            for _,view,sheet,box,poly in contours:
                if len(poly)!=4:continue
                sides=[b-a for a,b in zip(poly,poly[1:]+poly[:1])]
                if min(v.magnitude for v in sides)<.05:continue
                dirs=[v.normalize() for v in sides]
                if any(abs(a.dot(b))>.002 for a,b in zip(dirs,dirs[1:]+dirs[:1])):continue
                u=max(sides,key=lambda v:v.magnitude).normalize()
                if u.x<-.001 or (abs(u.x)<=.001 and u.y<0):u=-u
                v=u.orthogonal()
                datum=u*min(p.dot(u) for p in poly)+v*min(p.dot(v) for p in poly)
                frames[sheet,view]=(datum,(u,v),resolve_scale(pages[sheet-1],box))
    for i,(kind,_,_,page,bounds) in enumerate(picked):
        if kind!="circle":
            continue
        view=feature_view(page,bounds,pages,zones)
        x,y,w,h=bounds
        point=(x+w/2,y+h/2)
        if view:
            groups[page,view["name"]].append((i,point))
        elif not zones:
            for _,label,sheet,(l,b,r,t),polygon in contours:
                if sheet==page and l<=x and b<=y and x+w<=r and y+h<=t and is_point_in_polygon_2d(Vec2(point),polygon)==1:
                    groups[page,label].append((i,point))
                    break
    positions={}
    evidence={}
    for (page,view),members in groups.items():
        # Use an actual center as the datum. An isolated concentric set needs no pitch.
        key=(page,view)
        datum,axes,(scale,note)=frames.get(key,(Vec2(min(pt for _,pt in members)),(Vec2(1,0),Vec2(0,1)),(1,None)))
        terms=defaultdict(lambda:[[],[]])
        for axis,axis_name in zip(axes,"UV" if key in frames else "XY"):
            stations=[]
            for i,pt in sorted(members,key=lambda p:Vec2(p[1]).dot(axis)):
                coord=Vec2(pt).dot(axis)
                if not stations or coord-stations[-1]>.015:
                    stations.append(coord)
                station=stations[-1]
                dim=round((station-datum.dot(axis))/scale,7)
                if abs(dim)*scale<=.015:
                    continue
                name=f"P{page}_{view}_{axis_name}{len(stations):03d}"
                if name not in evidence:
                    builder.add_var(name,dim)
                    evidence[name]=dict(view=view,page=page,axis=axis_name,nominal=dim,
                                        datumMm=list(datum),basis=list(axis),scaleNote=note,scale=scale,
                                        source="孔心至板边" if key in frames else "孔心相对基准")
                for j in (0,1):terms[i][j].append((name,dim,axis[j]*scale))
        for i,pt in members:
            if i in terms:positions[i]=[add_terms(pt[j],terms[i][j]) for j in (0,1)]
    return positions,evidence


def stepped_coordinates(builder,pts,closed,stem,bounds):
    """Bind offsets of real interior flats relative to the lower/left extremes."""
    from bisect import bisect_left
    x,y,w,h=bounds
    pairs=list(zip(pts,pts[1:]+(pts[:1] if closed else [])))
    local=[[],[]]
    extra={}
    for axis,(base,size,suffix,outer) in enumerate(((x,w,"X","W"),(y,h,"Y","H"))):
        stops=[]
        for a,b in pairs:
            if abs(a[axis]-b[axis])<.001 and abs(a[1-axis]-b[1-axis])>=.8:
                offset=(a[axis]+b[axis])/2-base
                if .02<offset<size-.02:stops.append(offset)
        knots=[(0,None)]
        for value in sorted(stops):
            if value-knots[-1][0]<=.015:continue
            name=f"{stem}_{suffix}{len(knots)}"
            knots.append((value,name))
            extra[name]=value
            builder.add_var(name,value)
        knots.append((size,f"{stem}_{outer}"))
        keys=[v for v,_ in knots]
        for point in pts:
            value=point[axis]-base
            i=max(1,min(len(knots)-1,bisect_left(keys,value)))
            lo,a=knots[i-1]
            hi,b=knots[i]
            ratio=(value-lo)/(hi-lo)
            terms=[]
            if a and abs(1-ratio)>1e-10:terms.append(f"{1-ratio:.10g}*{a}")
            if abs(ratio)>1e-10:terms.append(f"{ratio:.10g}*{b}")
            local[axis].append("+".join(terms) if terms else 0)
    return list(zip(*local)),extra


def bind_features(builder, pages, options):
    regions=[r for r in options.get("profiles",[]) if not options.get("page") or r["page"]==options["page"]]
    names,mutations,profiles=bind_source_profiles(builder,pages,regions) if not options.get("region") else ([],{},[])
    inferred=[]
    crowded=defaultdict(int)
    if options.get("automatic"):
        auto_names,auto_edits,inferred,fitted=bind_discovered(builder,pages,options,crowded)
        enclosures=[("outline",row["boundsMm"],row["sourceLayer"],row["lineweight"],
                     list(builder.doc.entitydb[row["handles"][0]].get_points("xy"))) for row in inferred if row["kind"]=="plate"]
        options={**options,"fitted_circles":fitted,"inferred_enclosures":enclosures}
        names.extend(auto_names)
        mutations.update(auto_edits)
    options={**options,"occupied":{(round(e.dxf.center.x,3),round(e.dxf.center.y,3),round(e.dxf.radius,3))
                                   for e in builder.msp.query('CIRCLE[layer=="PARAM_OUTLINE"]')}}
    picked = feature_candidates(builder.msp, pages, options)
    positions,pitches=locate_centers(builder,picked,pages,options.get("outline_regions",[]),options.get("automatic"),inferred)
    names.extend(pitches)
    mutations.update({k:round(v["nominal"]+.021,7) for k,v in pitches.items()})
    coverage = []
    for i,(kind,entities,pts,page,(x,y,w,h)) in enumerate(picked,1):
        stem = f"P{page}_F{i}"
        anchor = (x-15,y-15)
        props = dict(lineweight=entities[0].dxf.get("lineweight",-1))
        steps={}
        scale,note=resolve_scale(pages[page-1],(x,y,x+w,y+h)) if options.get("automatic") else (1,None)
        if kind == "circle":
            name = stem+"_D"
            builder.add_var(name,w/scale)
            center=positions.get(i-1,(x+w/2,y+h/2))
            handle = builder.add_param_circle(center,name if scale==1 else f"{scale:.10g}*{name}",0,0,1,anchor,**props)
            dims = {name:w/scale}
        else:
            width,height = stem+"_W",stem+"_H"
            dims = {width:w/scale,height:h/scale}
            for name,value in dims.items():
                builder.add_var(name,value)
            local = [(f"{(px-x)/w:.10f}*{width}", f"{(py-y)/h:.10f}*{height}") for px,py in pts]
            if len(pts)>=5 and not options.get("outline_regions"):
                local_pts=[((px-x)/scale,(py-y)/scale) for px,py in pts]
                local,steps=stepped_coordinates(builder,local_pts,kind!="open_outline",stem,(0,0,w/scale,h/scale))
            handle = builder.add_param_polyline(local,x,y,scale,anchor,closed=kind!="open_outline",**props)
        output = builder.doc.entitydb[handle]
        for attr in ("color","true_color","linetype"):
            if entities[0].dxf.hasattr(attr):
                output.dxf.set(attr,entities[0].dxf.get(attr))
        for entity in entities:
            builder.msp.delete_entity(entity)
        names.extend(dims)
        names.extend(steps)
        for j,(name,value) in enumerate(dims.items()):
            factor = 1 + (0.012 + (i % 19)*0.0005) * (1 if j == 0 else -1)
            mutations[name] = round(value*factor,7)
        # Perturb each real shoulder as well as the outer size without reversing
        # a small step when a tall part's overall height is reduced.
        for axis,outer in (("X","W"),("Y","H")):
            stations=sorted((v,k) for k,v in steps.items() if k.startswith(stem+"_"+axis))
            if not stations:continue
            width_name=stem+"_"+outer
            limits=[0]+[v for v,_ in stations]+[dims[width_name]]
            stretch=mutations[width_name]/dims[width_name]
            for j,(v,k) in enumerate(stations,1):
                clearance=min(v-limits[j-1],limits[j+1]-v)
                mutations[k]=round(stretch*v+clearance*.02*(1 if j%2 else -1),7)
        view=feature_view(page,(x,y,w,h),pages,options.get("outline_regions",[]))
        coverage.append(dict(page=page,view=view["name"] if view else None,kind=kind,handle=handle,boundsMm=[x,y,w,h],parameters=dims,steps=steps,scale=scale,scaleNote=note))
    return names,mutations,dict(detected=len(picked),bound=coverage,profiles=profiles,centerStations=pitches,
                                automatic=bool(options.get("automatic")),discovered=inferred,
                                skippedDenseLinework=dict(crowded))


def build_features(raw, pages, options, search_text=()):
    builder=ParametricDrawingBuilder(raw)
    review=None
    dense={}
    if options.get('automatic') or options.get('basicFallback'):
        from automatic_dimensions import bind_automatic_dimensions, discover_dimensions
        from dimension_controls import retire_replaced_angle_trials
        from section_bores import detect_bores
        reserved = set()
        review=[]
        marks, dimension_stats = discover_dimensions(builder.msp,pages,{**options,'dimension_handles':reserved,
                                                                      'dimension_review':review})
        bores=detect_bores(builder.msp,pages,marks,reserved) if options.get('automatic') else {}
        options = {**options,'skip_handles':reserved | set(options.get('skip_handles',()))}
        dense=dense_sheet_pages(pages)
        for mark in marks:
            if mark.page in dense:
                dense[mark.page].append(mark)
        options['dense_dimension_pages']=dense
    names,mutations,coverage=bind_features(builder,pages,options)
    if options.get('automatic'):
        coverage['sourceCallouts'] = bind_automatic_dimensions(builder,pages,marks,coverage,mutations,dimension_stats,bores,reserved)
        names.extend(coverage.get('sourceDesignNames',()))
        retired=retire_replaced_angle_trials(builder,coverage,mutations,set(coverage.get('sourceDesignNames',())))
        if retired:
            coverage['replacedInferredAngles']=retired
            retired_names=set(retired)
            names=[name for name in names if name not in retired_names]
        coverage['annotationSourceHandles']=sorted(reserved)
        coverage['dimensionRecognition'] = dict(dimension_stats)
        from design_parameter_scope import restrict_to_design_controls
        selection=restrict_to_design_controls(builder,coverage,mutations)
        if selection is not None:
            names,mutations=selection
    if review is not None:
        from dimension_review import FullSheetReviewRequired, source_labels
        if options.get('basicFallback'):
            for row in review:
                if 'sourceText' in row:
                    row['reason']='basicFallback'
        source_labels(pages,options,review)
        coverage['dimensionReview']=review
        if (dense and not coverage.get('sourceCallouts')
                and any(row['page'] in dense and row['status']=='pending' for row in review)):
            raise FullSheetReviewRequired(review)
    if not names:
        raise ValueError("本区域未找到可验证的轮廓；请按尺寸界线或开放剖面建立配方。")
    from source_readouts import hide_search_text
    coverage['pdfSearchTextHandles'] = hide_search_text(builder, search_text)
    built,dxf,log = builder.build(Path.cwd(),"param")
    if "PARAMBUILD_OK" not in log or not built.is_file():
        raise ValueError("AutoCAD 未能建立这些轮廓的原生尺寸约束。")
    return built,dxf,names,mutations,coverage


def geometry_changes(original, changed, coverage, bindings, mutations):
    from source_callouts import read_source_callouts
    from source_readouts import verify_replaced_readouts
    callouts=coverage.get("sourceCallouts",[]) if isinstance(coverage,dict) else []
    def measures(path, edits):
        doc=ezdxf.readfile(path)
        if isinstance(coverage,dict):
            verify_replaced_readouts(doc, coverage)
        if isinstance(coverage,dict) and any(
            e is not None and e.dxf.layer in ('PARAM_OUTLINE','PARAM_THIN')
            for e in (doc.entitydb.get(handle) for handle in coverage.get('annotationSourceHandles',()))
        ):
            raise ValueError('识别到原图标注对象进入了零件轮廓。')
        data={}
        values={}
        for p in bindings["vars"]:
            values[p["name"]]=eval_expr(p["expr"],values) if "expr" in p else edits.get(p["name"],p["value"])
        if set(edits)-values.keys():
            raise ValueError("试改清单包含未建立的参数。")
        for p in bindings.get('audit_vars',()):
            values[p['name']]=eval_expr(p['expr'],values) if p.get('expr') else p['value']
        residual=0.0
        diameters={}
        for c in bindings["bind_circles"]:
            circle=doc.entitydb[c["handle"]].dxf
            measured=2*circle.radius
            residual=max(residual,abs(measured-eval_expr(c["dia_expr"],values)))
            for axis in ("x","y"):
                expr=c.get("c"+axis+"_expr")
                offset=eval_expr(expr,values) if expr else c["c"+axis+"_val"]
                residual=max(residual,abs(getattr(circle.center,axis)-(c["a"+axis]+offset)))
            diameters[c["dia_expr"]]=round(measured,7)
        for v in bindings["bind_vertices"]:
            e=doc.entitydb[v["handle"]]
            index=v["edge"]+v["endpoint"]
            point=e[index] if e.dxftype()=="LWPOLYLINE" else (e.dxf.start if index==0 else e.dxf.end)
            for j,axis in enumerate("xy"):
                expr=v.get("f"+axis)
                expected=v["a"+axis]+(eval_expr(expr,values) if expr else v["v"+axis])
                residual=max(residual,abs(point[j]-expected))
        if residual>0.005:
            raise ValueError(f"已绑定尺寸的几何实测值与参数公式不符，最大差 {residual:.4f} mm。")
        for e in doc.modelspace():
            if e.dxf.layer not in ("PARAM_OUTLINE","PARAM_THIN"):
                continue
            if e.dxftype()=="CIRCLE":
                c,r=e.dxf.center,e.dxf.radius
                vals=[c.x-r,c.y-r,c.x+r,c.y+r]
            elif e.dxftype()=="LWPOLYLINE":
                xy=list(e.get_points("xy"))
                vals=[v for p in xy for v in p]
            elif e.dxftype()=="LINE":
                vals=[*tuple(e.dxf.start)[:2],*tuple(e.dxf.end)[:2]]
            else:
                continue
            data[e.dxf.handle]=vals
        return data,diameters,residual,read_source_callouts(doc,callouts,values),values
    old,nominal,err0,old_callouts,old_values=measures(original,{})
    new,mutated,err1,new_callouts,new_values=measures(changed,mutations)
    for row in callouts:
        key=row['handle']
        row.update(before=old_callouts[key],after=new_callouts[key])
    if old.keys()!=new.keys():
        raise ValueError("改参复载时有轮廓丢失或被替换。")
    if any(any(abs(a-b)>.005 for a,b in zip(old[handle],new[handle],strict=True))
           for handle in bindings.get('fixed_outline_handles',())):
        raise ValueError('试改时移动了无尺寸关联的轮廓。')
    inferred_audit={}
    if isinstance(coverage,dict):
        inferred_audit=check_inferred_changes(coverage.get("discovered",[]),old,new,bindings,new_values,old_values)
        bore_axes={(wall[side][0],wall['axis']) for model in coverage.get('boreModels', ())
                   for wall in model['walls'] for side in ('lower','upper')}
        design_controls={name for callout in callouts for name in callout.get('parameters', ())}
        for f in coverage["bound"]:
            for state,values in [(old,old_values),(new,new_values)]:
                vals=state[f["handle"]]
                width=max(vals[::2])-min(vals[::2])
                height=max(vals[1::2])-min(vals[1::2])
                controls=list(f["parameters"])
                if f["kind"] == "circle":
                    controls *= 2
                for axis,(measured,name) in enumerate(zip((width,height),controls,strict=True)):
                    # Each bore-driven vertex is already measured against its
                    # solved coordinate. An unmarked material band's thickness
                    # can change when its inner wall moves.
                    if (f["handle"],axis) in bore_axes and name not in design_controls:
                        continue
                    if abs(measured-values[name]*f.get("scale",1))>.005:
                        raise ValueError("轮廓的实测宽高与设定的参数值不一致。")
    count=sum(len(v)==len(new[k]) and any(abs(a-b)>1e-5 for a,b in zip(v,new[k])) for k,v in old.items())
    whole=[row['handle'] for row in callouts if row.get('wholeDimension')]
    bore_results=[]
    for model in (coverage.get('boreModels',[]) if isinstance(coverage,dict) else []):
        name=model['parameter']
        for wall in model['walls']:
            states=[]
            for drawings,values in ((old,old_values),(new,new_values)):
                axis=wall['axis']
                levels=[]
                for handle,i,j in (wall['lower'],wall['upper']):
                    a,b=(drawings[handle][2*k+axis] for k in (i,j))
                    if abs(b-a)>.005:
                        raise ValueError(f'通孔 {name} 的两端壁线失去平行。')
                    levels.append((a+b)/2)
                diameter=(levels[1]-levels[0])/wall['scale']
                center=sum(levels)/2
                if abs(diameter-values[name])>.005 or abs(center-wall['centerMm'])>.005:
                    raise ValueError(f'通孔 {name} 的直径或中心未按截面联动。')
                states.append(dict(diameterMm=diameter,centerSheetMm=center))
            bore_results.append(dict(parameter=name,view=wall,before=states[0],after=states[1]))
    return dict(changedGeometry=count,boundVertices=len(bindings["bind_vertices"]),boundCircles=len(bindings["bind_circles"]),
                maxBindingErrorMm=max(err0,err1),diametersBeforeMm=nominal,diametersAfterMm=mutated,
                verifiedSourceCallouts=len(callouts),changedSourceCallouts=sum(old_callouts[k]['text']!=v['text'] for k,v in new_callouts.items()),
                verifiedWholeDimensions=len(whole),changedWholeDimensions=sum(old_callouts[k]!=new_callouts[k] for k in whole),
                verifiedBoreViews=bore_results,
                **inferred_audit)
