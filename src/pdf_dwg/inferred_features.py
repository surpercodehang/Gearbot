"""Infer machining features from the current drawing; all coordinates are sheet mm."""
from bisect import bisect_left,bisect_right
from collections import defaultdict
from dataclasses import dataclass
import math
import re
from statistics import median

from ezdxf.math import Vec2

from drawing_topology import capsule,circle_fit,main_axes,outlines,principal_axis,shaft_section,style


def scale_notes(page):
    pattern=r"(?:SCALE|比例(?:尺)?)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*[:：/]\s*(\d+(?:\.\d+)?)"
    notes=[]
    for block in page.get_text("dict",flags=0)["blocks"]:
        for line in block.get("lines",[]):
            text="".join(span["text"] for span in line["spans"])
            m=re.search(pattern,text,re.I)
            nts=re.search(r"\b(?:N\.?T\.?S\.?|NOT TO SCALE)\b|不按比例",text,re.I)
            if not m and not nts:continue
            x0,y0,x1,y1=line["bbox"]
            value=float(m[1])/float(m[2]) if m and float(m[2]) and not nts else None
            if value is not None and not .001<=value<=1000:continue
            x=(x0+x1)/2;y=(y0+y1)/2
            sheet=bool(re.search(r"SHEET\s+SCALE|图纸比例",text,re.I) or (x>.70*page.rect.width and y>.87*page.rect.height))
            if re.search(r"DETAIL|SECTION|VIEW|局部|剖面|详图",text,re.I):sheet=False
            notes.append(dict(x=x*25.4/72,y=(page.rect.height-y)*25.4/72,scale=value,sheet=sheet,text=text.strip()))
    return notes


def applicable_scale_notes(page,box):
    notes=page.get("scaleNotes",[])
    l,b,r,t=box
    local=[]
    for note in notes:
        if note["sheet"]:continue
        x=page["x"]+note["x"];y=note["y"]
        distance=math.hypot(max(l-x,0,x-r),max(b-y,0,y-t))
        if distance<=min(14,max(5,.25*max(r-l,t-b))):local.append(note)
    return local or [n for n in notes if n["sheet"]]


def resolve_scale(page,box):
    applicable=applicable_scale_notes(page,box)
    values={n["scale"] for n in applicable}
    return (applicable[0]["scale"],applicable[0]["text"]) if len(values)==1 and None not in values else (1,None)


@dataclass
class Circle:
    center: Vec2
    radius: float
    entities: list
    page: int


def enclosing_patterns(circles):
    """Require an enclosing round boundary and one complete, evenly spaced bolt pattern."""
    sorted_circles=sorted(circles,key=lambda c:c.center.x)
    xs=[c.center.x for c in sorted_circles]
    used=set()
    for outer in sorted(circles,key=lambda c:c.radius):
        if outer.radius<2:continue
        cx,cy=outer.center
        candidates=[]
        for c in sorted_circles[bisect_left(xs,cx-outer.radius):bisect_right(xs,cx+outer.radius)]:
            if id(c) in used or c is outer or c.page!=outer.page:continue
            dist=outer.center.distance(c.center)
            if c.radius<dist and dist+c.radius<=outer.radius+.008:
                candidates.append((dist,c.radius,c))
        rings=[]
        for dist,radius,c in sorted(candidates,key=lambda v:v[:2]):
            if not rings or dist-rings[-1][0]>.025:rings.append((dist,[]))
            rings[-1][1].append(c)
        for _,ring in rings:
            families=[]
            for c in sorted(ring,key=lambda c:c.radius):
                if not families or abs(c.radius-families[-1][0].radius)>.008:families.append([])
                families[-1].append(c)
            for family in families:
                if len(family)<3:continue
                ordered=sorted(family,key=lambda c:(c.center-outer.center).angle)
                angles=[(c.center-outer.center).angle for c in ordered]
                pitch=math.tau/len(angles)
                if any(abs((b-a)%math.tau-pitch)>min(.009,pitch*.035) for a,b in zip(angles,angles[1:]+angles[:1])):continue
                used.update(id(c) for c in ordered)
                yield outer,ordered


def annotation_inside(trace,ink):
    l,b,r,t=trace.bounds()
    own={e.dxf.handle for e in trace.entities}
    for x in range(math.floor(l/5),math.floor(r/5)+1):
        for y in range(math.floor(b/5),math.floor(t/5)+1):
            for x0,y0,x1,y1,h in ink.get((trace.page,x,y),()):
                if h not in own and l+.15<x0 and x1<r-.15 and b+.15<y0 and y1<t-.15:return True
    return False


def smooth_polygon(trace):
    if not trace.closed or len(trace.points)<16:return False
    directions=[(b-a).normalize() for a,b in zip(trace.points,trace.points[1:]+trace.points[:1]) if a.distance(b)>.001]
    turns=[math.atan2(a.det(b),a.dot(b)) for a,b in zip(directions,directions[1:]+directions[:1])]
    return bool(turns) and max(map(abs,turns))<math.radians(25) and abs(sum(map(abs,turns))-math.tau)<.15


def _edge_matches_flanks(a, b, angle_flanks):
    d=b-a
    L=d.magnitude
    if L<1e-6:return False
    u=d/L
    for s0,s1 in angle_flanks:
        sv=s1-s0
        sl=sv.magnitude
        if sl<1e-6:continue
        su=sv/sl
        if abs(u.dot(su))<.99:continue
        if max(abs((a-s0).det(su)),abs((b-s0).det(su)))<=.15:
            p0,p1=(a-s0).dot(su),(b-s0).dot(su)
            if max(p0,p1)>=-.50 and min(p0,p1)<=sl+.50:
                return True
    return False


def section_axes(group, witnessed=False, angle_flanks=None):
    min_flat=.45 if witnessed else 1.0
    flats=[(a,b) for tr in group for a,b in tr.flats if a.distance(b)>=min_flat]
    if len(flats)<3:return None
    longest=max(flats,key=lambda s:s[0].distance(s[1]))
    max_len=longest[0].distance(longest[1])
    # Prefer an axis-aligned (0°/90°) structural flat as primary axis when reasonably long
    # so chamfered detail views do not rotate onto a bevel face.
    ortho=[s for s in flats if min(abs(s[1].x-s[0].x),abs(s[1].y-s[0].y))<=.018*s[0].distance(s[1])]
    a,b=max(ortho,key=lambda s:s[0].distance(s[1])) if ortho and max(s[0].distance(s[1]) for s in ortho)>=.35*max_len else longest
    u=(b-a).normalize()
    if u.x<-.001 or (abs(u.x)<=.001 and u.y<0):u=-u
    n=u.orthogonal()
    pts=[p for tr in group for p in tr.points]
    min_slope_len=.45 if witnessed else 1.5
    min_slope_comp=.15 if witnessed else .25
    sloped=[(a,b) for a,b in flats if min(abs((b-a).dot(u)),abs((b-a).dot(n)))>min_slope_comp and a.distance(b)>min_slope_len]
    # Include shorter axial/transverse shoulders (>= 0.35 mm) as station stops so
    # printed-to-fit sheets still capture every machined step along the view axes.
    stop_flats=[(a,b) for tr in group for a,b in tr.flats if a.distance(b)>=.35]
    min_dim=.8 if witnessed else 2.5
    max_dim=4.5 if witnessed else 9.0
    dims=[]
    for ax in (u,n):
        projected=[p.dot(ax) for p in pts]
        lo,hi=min(projected),max(projected)
        if hi-lo<min_dim:return None
        stops=sorted([(a+b).dot(ax)/2 for a,b in stop_flats if abs((b-a).dot(ax))<.015]+
                     [p.dot(ax) for edge in sloped for p in edge])
        stations=[lo]
        for v in stops:
            if v-stations[-1]>.025 and hi-v>.025:stations.append(v)
        dims.append(stations+[hi])
    if max(k[-1]-k[0] for k in dims)<max_dim:return None
    # A page border or a grid of cells also contains long orthogonal lines.
    # Look for section geometry beyond those two directions.
    if not (sloped or any(t.curved for t in group)):return None
    # An actual sloping face gives a better control than two independent
    # ordinate values. Ordered transverse stations make the formula acyclic.
    angles={}
    vertices=set(pts)
    for a,b in sorted(sloped,key=lambda edge:-edge[0].distance(edge[1])):
        if angle_flanks is not None and not _edge_matches_flanks(a,b,angle_flanks):continue
        if a not in vertices or b not in vertices:continue
        if a.dot(n)>b.dot(n):a,b=b,a
        indices=[]
        for point in (a,b):
            for ax,knots in zip((u,n),dims):
                v=point.dot(ax);idx=min(range(len(knots)),key=lambda i:abs(knots[i]-v))
                if abs(knots[idx]-v)<=.001:indices.append(idx)
        if len(indices)!=4:continue
        ua,va,ub,vb=indices
        if ua==ub or va>=vb or vb in angles:continue
        slope=(dims[1][vb]-dims[1][va])/(dims[0][ub]-dims[0][ua])
        if .04<abs(slope)<5:angles[vb]=(ua,va,ub,math.degrees(math.atan(slope)),a,b)
    return dict(axis=u,stations=dims,angles=angles)


def dimension_arrows(space):
    arrows=defaultdict(list)
    for e in space.query("SOLID"):
        p=list(dict.fromkeys(Vec2(v) for v in e.vertices()))
        if len(p)!=3:continue
        a,b,tip=min(((p[i-1],p[i],p[(i+1)%3]) for i in range(3)),key=lambda v:v[0].distance(v[1]))
        axis=tip-(a+b)/2
        if .1<axis.magnitude<10 and a.distance(b)<.7*axis.magnitude:
            arrows[math.floor(tip.x),math.floor(tip.y)].append((tip,axis.normalize()))
    return arrows


def dimension_line(group,arrows):
    def has_tip(p,u):
        x,y=math.floor(p.x),math.floor(p.y)
        return any(p.distance(tip)<.08 and abs(u.dot(direction))>.98 for i in (x-1,x,x+1)
                   for j in (y-1,y,y+1) for tip,direction in arrows.get((i,j),()))
    for tr in group:
        for a,b in tr.flats:
            if a.distance(b)>2:
                u=(b-a).normalize()
                if has_tip(a,u) and has_tip(b,u):return True
    return False


def crowded_linework(group):
    # At T junctions, hatching, projection lines and outlined glyphs can attach
    # to a real edge. Dense groups of short independent strokes do not prove
    # a section or hundreds of independent stations.
    if len(group)<24:return False
    l,b,r,t=zip(*(trace.bounds() for trace in group))
    span=max(max(r)-min(l),max(t)-min(b))
    lengths=[max(box[2]-box[0],box[3]-box[1]) for box in zip(l,b,r,t)]
    if median(lengths)<min(.48,.06*span):
        # A real machined section on a printed-to-fit sheet contains many short
        # chamfer/fillet steps alongside multiple long structural contour edges.
        long_flats=[a.distance(b) for tr in group for a,b in tr.flats if a.distance(b)>=1.5]
        if not (len(long_flats)>=4 and max(long_flats)>=max(4.0,.15*span)):
            return True
    if len(group)<80:return False
    directions=defaultdict(int)
    for trace in group:
        if len(trace.flats)==1:
            a,b=trace.flats[0];v=b-a
            if v.magnitude>.08:directions[round(math.degrees(v.angle)%180/3)]+=1
    return max(directions.values(),default=0)>.65*len(group)


def witnessed_section(group, marks, extra_points=()):
    """On dense sheets, constrain only line groups supported by dimension feet."""
    boxes=[trace.bounds() for trace in group]
    left=min(box[0] for box in boxes)
    bottom=min(box[1] for box in boxes)
    right=max(box[2] for box in boxes)
    top=max(box[3] for box in boxes)
    edges=None
    for mark in marks:
        reach=max(.30,min(2.,1.65*mark.arrow_size))
        feet=[Vec2(along,cross) if not mark.axis else Vec2(cross,along)
              for along,cross in zip(mark.ends,mark.feet)]
        if not all(left-reach<=point.x<=right+reach and bottom-reach<=point.y<=top+reach for point in feet):
            continue
        if edges is None:
            edges=[(a,b) for trace in group for a,b in trace.flats if a.distance(b)>.08]
        def supported(point):
            for a,b in edges:
                direction=b-a
                t=max(0.,min(1.,(point-a).dot(direction)/direction.dot(direction)))
                hit=a.lerp(b,t)
                if abs(hit[mark.axis]-point[mark.axis])<=.055 and abs(hit[1-mark.axis]-point[1-mark.axis])<=reach:
                    return True
            return False
        if all(map(supported,feet)):
            return True
    if extra_points:
        near_pts=[pt for pt in extra_points if left-.20<=pt.x<=right+.20 and bottom-.20<=pt.y<=top+.20]
        if near_pts:
            if edges is None:
                edges=[(a,b) for trace in group for a,b in trace.flats if a.distance(b)>.08]
            hits=0
            for pt in near_pts:
                for a,b in edges:
                    direction=b-a
                    t=max(0.,min(1.,(pt-a).dot(direction)/direction.dot(direction)))
                    if pt.distance(a.lerp(b,t))<=.15:
                        hits+=1
                        break
                if hits>=2:
                    return True
    return False


def discover(space,pages,options,skipped=None):
    circles=[];models=[];open_halves=defaultdict(list);fitted=[]
    components=[];ink=defaultdict(list)
    for e in space.query("CIRCLE"):
        c=e.dxf.center;r=e.dxf.radius
        page=next((p for p in pages if p["x"]<=c.x-r and c.x+r<=p["x"]+p["widthMm"]+.01),None)
        if not page or e.dxf.layer.startswith(("PARAM_","Defpoints")):continue
        if options.get("page") and options["page"]!=page["page"]:continue
        if options.get("region"):
            l,b,h,t=options["region"];x=c.x-page["x"]
            if not(l<=x-r and x+r<=h and b<=c.y-r and c.y+r<=t):continue
        circles.append(Circle(Vec2(c),r,[e],page["page"]))
    for trace in outlines(space,pages,options,components,ink):
        l,b,r,t=trace.bounds()
        if min(r-l,t-b)<.25:continue
        ring=circle_fit(trace)
        if ring:
            c=Circle(*ring,trace.entities,trace.page)
            circles.append(c);fitted.append(c)
            continue
        if max(r-l,t-b)<4:continue
        if len(trace.entities)==1 and trace.entities[0].dxftype()=="ELLIPSE" and not trace.closed:
            models.append(("elliptic_arc",[trace],dict(axis=principal_axis(trace))))
            continue
        axes=main_axes(trace)
        for u in axes:
            section=shaft_section([trace],u) if trace.closed else None
            slot=capsule(trace,u) if section is None else None
            if slot and annotation_inside(trace,ink):slot=None
            if section or slot:
                models.append(("shaft" if section else "slot",[trace],section or slot))
                break
        else:
            if not trace.closed and len(trace.flats)>=3 and axes:
                u=axes[0];deg=round(math.degrees(u.angle))
                axis=Vec2.from_deg_angle(deg)
                ss=[p.dot(axis) for p in trace.points]
                open_halves[trace.page,style(trace.entities[0]),deg].append((min(ss),max(ss),trace,u))
            elif trace.curved and trace.closed and len(trace.flats)>=2 and axes and min(r-l,t-b)>2 and not annotation_inside(trace,ink):
                models.append(("contour",[trace],dict(axis=axes[0])))
            elif trace.closed and (trace.curved or smooth_polygon(trace)) and min(r-l,t-b)>4 and max(r-l,t-b)>8 and not annotation_inside(trace,ink):
                models.append(("freeform",[trace],dict(axis=principal_axis(trace))))
            elif trace.closed and len(trace.points)==4 and axes and abs(axes[0].x*axes[0].y)>.01:
                u=axes[0]
                if all(min(abs((q-p).normalize().dot(u)),abs((q-p).normalize().det(u)))<.002
                       for p,q in trace.flats if p.distance(q)>.001):
                    models.append(("plate",[trace],dict(axis=u)))
            elif trace.closed and not trace.curved and len(trace.points)>=5 and not annotation_inside(trace,ink):
                p=pages[trace.page-1]
                if not (r-l>.80*p["widthMm"] and t-b>.70*p["heightMm"]):
                    sec_data=section_axes([trace])
                    if sec_data and sec_data.get("angles"):
                        models.append(("section",[trace],sec_data))
    for rows in open_halves.values():
        rows.sort(key=lambda row:row[0]);starts=[row[0] for row in rows]
        consumed=set()
        for i,(lo,hi,trace,u) in enumerate(rows):
            if i in consumed:continue
            matches=[]
            for j in range(i+1,bisect_right(starts,lo+.10)):
                if j in consumed or abs(rows[j][1]-hi)>.10:continue
                section=shaft_section([trace,rows[j][2]],u)
                if section:matches.append((j,section))
            if len(matches)==1:
                j,section=matches[0]
                consumed.update((i,j))
                models.append(("shaft",[trace,rows[j][2]],section))
    used={e.dxf.handle for _,items,_ in models for item in items for e in item.entities}
    used.update(e.dxf.handle for c in circles for e in c.entities)
    arrows=dimension_arrows(space)
    dense_pages=options.get('dense_dimension_pages',{})
    extra_witnesses=options.get('dense_extra_witnesses',{})
    annotated_flanks=options.get('annotated_angle_flanks')
    for group in components:
        if any(e.dxf.handle in used for item in group for e in item.entities):continue
        if crowded_linework(group):
            if skipped is not None:skipped[group[0].page]+=1
            continue
        page_number=group[0].page
        is_witnessed=False
        if page_number in dense_pages:
            if not witnessed_section(group,dense_pages[page_number],extra_witnesses.get(page_number,())):
                if skipped is not None:
                    skipped[page_number]+=1
                continue
            is_witnessed=True
        page_flanks=annotated_flanks.get(page_number,()) if annotated_flanks is not None else None
        axes=section_axes(group,witnessed=is_witnessed,angle_flanks=page_flanks)
        if axes and not dimension_line(group,arrows):
            boxes=[tr.bounds() for tr in group]
            p=pages[group[0].page-1]
            if (max(b[2] for b in boxes)-min(b[0] for b in boxes)>.80*p["widthMm"] and
                max(b[3] for b in boxes)-min(b[1] for b in boxes)>.70*p["heightMm"]):continue
            models.append(("section",group,axes))
    patterns=list(enclosing_patterns(circles))
    assigned={id(c) for _,family in patterns for c in family}
    singles=[c for c in fitted if id(c) not in assigned]
    return models,patterns,singles


def put_style(builder,handle,entities):
    obj=builder.doc.entitydb[handle]
    for key in ("color","true_color","linetype"):
        if entities[0].dxf.hasattr(key):obj.dxf.set(key,entities[0].dxf.get(key))
    for ent in entities:builder.msp.delete_entity(ent)


def between(value,knots):
    i=max(1,min(len(knots)-1,bisect_left(knots,value)))
    return i,(value-knots[i-1])/(knots[i]-knots[i-1])


def add_terms(base,terms):
    terms=[f"+({coef:.10g})*({name}-({nom:.10g}))" for name,nom,coef in terms if abs(coef)>1e-10]
    return f"({base:.10f})"+"".join(terms) if terms else base


def bind_discovered(builder,pages,options,skipped=None):
    models,patterns,singles=discover(builder.msp,pages,options,skipped)
    rows=[];names=[];mutations={}
    for kind,items,data in models:
        page=pages[items[0].page-1]
        pts=[p for item in items for p in item.points]
        xx,yy=zip(*pts);box=(min(xx),min(yy),max(xx),max(yy))
        scale,note=resolve_scale(page,box)
        stem=f"P{page['page']}_{kind.capitalize()}{len(rows)+1}"
        evidence={}
        witnesses={}
        source_layer=items[0].entities[0].dxf.layer
        source_weight=items[0].entities[0].dxf.get("lineweight",-1)
        def control(suffix,paper,role):
            name=stem+"_"+suffix
            value=paper/scale
            builder.add_var(name,value);names.append(name)
            mutations[name]=value*(1.011 if len(names)%2 else 1.018)
            evidence[name]=role
            return name,value
        u=data["axis"];n=u.orthogonal()
        if kind=="shaft":
            knots=data["knots"];middle=data["mid"]
            lengths=[control(f"L{i}",b-a,"轴段长度") for i,(a,b) in enumerate(zip(knots,knots[1:]),1)]
            # Bound formula depth on long shafts. Cumulative stations are
            # derived coordinates; only the individual land lengths are inputs.
            starts=[None]
            if len(lengths)>1:starts.append(lengths[0])
            for j in range(1,len(lengths)-1):
                cumulative=f"{stem}_Station{j+1}"
                builder.add_var(cumulative,0,expr=f"{starts[-1][0]}+{lengths[j][0]}")
                starts.append((cumulative,builder.env[cumulative]))
                evidence[cumulative]="轴肩累计位置"
            ds=data["diameters"];lands=data["lands"]
            diams=[control(f"D{i}",dia,"轴段直径") for i,dia in enumerate(ds,1)]
            def terms(p):
                station=p.dot(u)
                i,w=between(station,knots)
                longitudinal=[(*lengths[i-1],scale*w)]
                if starts[i-1]:longitudinal.append((*starts[i-1],scale))
                y=p.dot(n)-middle
                radial=[(*diams[i-1],scale*y/ds[i-1])]
                # Two disjoint lands may have the same nominal diameter. Only
                # the opposite sides of the same land share its control.
                for j in (i-2,i-1):
                    if not 0<=j<len(ds)-1:continue
                    a,b=lands[j][1],lands[j+1][0]
                    if a-.025<=station<=b+.025:
                        if abs(ds[j+1]-ds[j])>.02:
                            blend=(2*abs(y)-ds[j])/(ds[j+1]-ds[j])
                        else:blend=(station-a)/(b-a) if b>a else .5
                        blend=max(0,min(1,blend));factor=math.copysign(.5*scale,y)
                        radial=[(*diams[j],factor*(1-blend)),(*diams[j+1],factor*blend)]
                        break
                return longitudinal,radial
        elif kind=="slot":
            left,right=data["left"],data["right"];rad=data["radius"]
            length=control("C",right-left,"长圆孔中心距");width=control("W",2*rad,"长圆孔宽")
            def terms(p):
                x=p.dot(u);y=p.dot(n)-data["mid"]
                clamped=min(right,max(left,x))
                return [(*length,scale*(clamped-left)/(right-left)),(*width,scale*(x-clamped)/(2*rad))],[(*width,scale*y/(2*rad))]
        elif kind=="section":
            dims=data["stations"]
            controls=[[control(f"U{i}",v-dims[0][0],"剖面纵向站位") for i,v in enumerate(dims[0][1:],1)],[]]
            def coord_var(axis,index):return controls[axis][index-1][0] if index else "0"
            for i,v in enumerate(dims[1][1:],1):
                if i not in data["angles"]:
                    controls[1].append(control(f"V{i}",v-dims[1][0],"剖面横向站位"))
                    continue
                ua,va,ub,angle,a,b=data["angles"][i]
                angle_name=f"{stem}_Angle{i}"
                builder.add_var(angle_name,angle);names.append(angle_name)
                mutations[angle_name]=angle+.25;evidence[angle_name]="斜面角度"
                target=f"{stem}_V{i}"
                expr=f"{coord_var(1,va)}+({coord_var(0,ub)}-{coord_var(0,ua)})*tan({angle_name})"
                builder.add_var(target,0,expr=expr);names.append(target)
                evidence[target]="剖面推导站位"
                controls[1].append((target,builder.env[target]))
                witnesses[angle_name]=[a,b]
            def terms(p):
                result=[]
                for ax,knots,variables in zip((u,n),dims,controls):
                    j,v=between(p.dot(ax),knots)
                    offsets=[(*variables[j-1],scale*v)]
                    if j>1:offsets.append((*variables[j-2],scale*(1-v)))
                    result.append(offsets)
                return result
        else:
            ss=[p.dot(u) for p in pts];ts=[p.dot(n) for p in pts]
            a,b=min(ss),min(ts);w,h=max(ss)-a,max(ts)-b
            width=control("L",w,"轮廓局部长度");height=control("W",h,"轮廓局部宽度")
            def terms(p):
                return [(*width,scale*(p.dot(u)-a)/w)],[(*height,scale*(p.dot(n)-b)/h)]
        handles=[];vertex_ids={}
        for item in items:
            coords=[]
            for p in item.points:
                along,across=terms(p)
                coords.append(tuple(add_terms(p[j],[(k,v,c*u[j]) for k,v,c in along]+[(k,v,c*n[j]) for k,v,c in across]) for j in (0,1)))
            handle=builder.add_param_polyline(coords,0,0,1,(box[0]-20,box[1]-20),closed=item.closed,
                                              lineweight=item.entities[0].dxf.get("lineweight",-1))
            put_style(builder,handle,item.entities);handles.append(handle)
            if witnesses:
                vertex_ids.update((p,(handle,i)) for i,p in enumerate(item.points))
        rows.append(dict(kind=kind,view=stem,page=page["page"],boundsMm=box,axis=list(u),parameters=evidence,
                         handles=handles,scale=scale,scaleNote=note,sourceLayer=source_layer,lineweight=source_weight,
                         angles={name:[vertex_ids[p] for p in points] for name,points in witnesses.items()}))
    located_patterns=defaultdict(list)
    for outer,family in patterns:
        page=pages[outer.page-1];cx,cy=outer.center;r=outer.radius
        box=(cx-r,cy-r,cx+r,cy+r)
        scale,note=resolve_scale(page,box)
        stem=f"P{outer.page}_Bolt{len(rows)+1}"
        pcd=sum(c.center.distance(outer.center)*2 for c in family)/len(family)/scale
        diameter=sum(2*c.radius for c in family)/len(family)/scale
        pitch=None;hole=stem+"_D"
        # A stepped/counterbored hole often has two drawn diameters at every
        # position. Its center must stay concentric when the pitch is edited.
        key=outer.page,len(family)
        for datum,points,other_pitch,nominal in located_patterns[key]:
            if datum.distance(outer.center)>.015:continue
            start=min(range(len(points)),key=lambda j:points[j].distance(family[0].center))
            if all(c.center.distance(points[(j+start)%len(points)])<=.015 for j,c in enumerate(family)):
                pitch,pcd=other_pitch,nominal
                break
        if pitch is None:
            pitch=stem+"_PCD"
            builder.add_var(pitch,pcd);names.append(pitch);mutations[pitch]=pcd*1.013
            located_patterns[key].append((outer.center,[c.center for c in family],pitch,pcd))
        builder.add_var(hole,diameter);names.append(hole);mutations[hole]=diameter*1.013
        handles=[]
        for c in family:
            direction=(c.center-outer.center).normalize()
            center=[add_terms(c.center[j],[(pitch,pcd,direction[j]*scale/2)]) for j in (0,1)]
            size=add_terms(2*c.radius,[(hole,diameter,scale)])
            handle=builder.add_param_circle(center,size,0,0,1,(cx-r-20,cy-r-20),lineweight=c.entities[0].dxf.get("lineweight",-1))
            put_style(builder,handle,c.entities);handles.append(handle)
        rows.append(dict(kind="bolt_pattern",view=stem,page=outer.page,boundsMm=box,centerMm=[cx,cy],handles=handles,
                         parameters={pitch:"孔阵列节圆直径",hole:"孔阵列孔径"},scale=scale,scaleNote=note))
    return names,mutations,rows,singles


def check_inferred_changes(rows,before,after,bindings,edits,initial=None):
    if initial is None:
        initial={p["name"]:p["value"] for p in bindings["vars"]}
    error=angle_error=0.
    for row in rows:
        params=row["parameters"];kind=row["kind"];scale=row["scale"]
        def delta(role):
            return sum(edits.get(k,initial[k])-initial[k] for k,v in params.items() if v==role)*scale
        if kind=="bolt_pattern":
            datum=Vec2(row["centerMm"])
            for handle in row["handles"]:
                measures=[]
                for state in (before,after):
                    l,b,r,t=state[handle]
                    measures.append((2*datum.distance(Vec2((l+r)/2,(b+t)/2)),r-l))
                for axis,role in enumerate(("孔阵列节圆直径","孔阵列孔径")):
                    error=max(error,abs(measures[1][axis]-measures[0][axis]-delta(role)))
            continue
        u=Vec2(row["axis"]);v=u.orthogonal()
        for name,refs in row.get("angles",{}).items():
            for state,expected in ((before,initial[name]),(after,edits.get(name,initial[name]))):
                a,b=[Vec2(state[h][2*i:2*i+2]) for h,i in refs]
                angle=math.degrees(math.atan2((b-a).dot(v),(b-a).dot(u)))
                angle_error=max(angle_error,abs(math.remainder(angle-expected,180)))
        if kind=="section":continue
        sizes=[]
        for state in (before,after):
            pts=[Vec2(x,y) for h in row["handles"] for x,y in zip(state[h][::2],state[h][1::2])]
            sizes.append([max(p.dot(axis) for p in pts)-min(p.dot(axis) for p in pts) for axis in (u,v)])
        if kind=="slot":expected=[delta("长圆孔中心距")+delta("长圆孔宽"),delta("长圆孔宽")]
        elif kind=="shaft":
            diams=[k for k,r in params.items() if r=="轴段直径"]
            expected=[delta("轴段长度"),scale*(max(edits.get(k,initial[k]) for k in diams)-max(initial[k] for k in diams))]
        else:expected=[delta("轮廓局部长度"),delta("轮廓局部宽度")]
        error=max(error,*(abs(sizes[1][i]-sizes[0][i]-expected[i]) for i in (0,1)))
    if error>.005 or angle_error>.08:
        raise ValueError(f"自动识别特征的实测联动超限，长度误差 {error:.4f} mm，角度误差 {angle_error:.4f}°。")
    return dict(maxFeatureErrorMm=error,maxFaceAngleErrorDeg=angle_error)
