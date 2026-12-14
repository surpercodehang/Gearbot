"""Recover unambiguous connected outlines from an imported sheet in paper mm."""
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
import math
from pathlib import Path

from ezdxf.math import Vec2
import pymupdf


JOIN = .008
CHORD = .003


def dense_sheet_pages(pages):
    return {page['page']:[] for page in pages
            if page.get('objects',0)>=max(12000,.075*page['widthMm']*page['heightMm'])}


@dataclass
class Trace:
    entities: list
    points: list
    flats: list
    closed: bool
    curved: bool
    page: int = 0

    def bounds(self):
        x,y=zip(*self.points)
        return min(x),min(y),max(x),max(y)


def style(entity):
    return tuple(entity.dxf.get(k) for k in ("layer","lineweight","color","true_color","linetype"))


def read_stroke(e):
    kind=e.dxftype()
    if kind=="LINE":
        pts=[Vec2(e.dxf.start),Vec2(e.dxf.end)]
        return Trace([e],pts,[(pts[0],pts[1])],False,False)
    if kind=="LWPOLYLINE":
        if not e.dxf.extrusion.isclose((0,0,1)):return None
        points=[Vec2(x,y) for x,y in e.get_points("xy")]
        if len(points)<2:return None
        if not e.has_arc:
            pairs=list(zip(points,points[1:]+(points[:1] if e.closed else [])))
            return Trace([e],points,pairs,bool(e.closed),False)
        pts,flats=[],[]
        for piece in e.virtual_entities():
            segment=read_stroke(piece)
            if segment is None:return None
            path=segment.points
            # Virtual ARC endpoints are counter-clockwise even for negative bulges.
            ref=pts[-1] if pts else points[0]
            if ref.distance(path[-1])<ref.distance(path[0]):path=path[::-1]
            if ref.distance(path[0])>JOIN:return None
            pts.extend(path[1:] if pts else path)
            flats.extend(segment.flats)
        return Trace([e],pts,flats,bool(e.closed),True) if pts else None
    if kind in ("ARC","SPLINE","ELLIPSE"):
        if kind=="ARC" and not e.dxf.extrusion.isclose((0,0,1)):return None
        pts=[Vec2(p) for p in e.flattening(CHORD)]
        if len(pts)>1:
            chord=pts[-1]-pts[0]
            if (kind=="SPLINE" and chord.magnitude>.01 and
                    all(abs((p-pts[0]).det(chord))<=.001*chord.magnitude and
                        -.001<=(p-pts[0]).dot(chord)/chord.magnitude<=chord.magnitude+.001 for p in pts)):
                return Trace([e],[pts[0],pts[-1]],[(pts[0],pts[-1])],False,False)
            return Trace([e],pts,[],kind=="SPLINE" and e.closed,True)
    return None


def closed_pdf_polygons(sheet):
    # PDFIMPORT can fit an open ELLIPSE to a closed faceted path and omit the
    # closing edge. Only restore a polygon explicitly closed in this PDF.
    if not Path("source.pdf").is_file():return []
    polygons=[]
    with pymupdf.open("source.pdf") as doc:
        page=doc[sheet["page"]-1]
        def xy(p):return Vec2(sheet["x"]+p.x*25.4/72,(page.rect.height-p.y)*25.4/72)
        for path in page.get_drawings():
            items=path["items"]
            if len(items)<8 or path["type"] not in ("s","fs") or any(i[0]!="l" for i in items):continue
            pts=[xy(items[0][1])]
            for _,a,b in items:
                if pts[-1].distance(xy(a))>JOIN:break
                pts.append(xy(b))
            else:
                if pts[-1].distance(pts[0])<=JOIN:pts.pop()
                elif not path.get("closePath"):continue
                polygons.append(pts)
    return polygons


def restore_ellipse(trace,source):
    entity=trace.entities[0]
    center=Vec2(entity.dxf.center);major=Vec2(entity.dxf.major_axis);a=major.magnitude
    b=a*entity.dxf.ratio
    if min(a,b)<.01:return
    u=major/a;v=u.orthogonal()
    matches=[]
    for poly in source:
        if not all(min(p.distance(end) for p in poly)<.03 for end in (trace.points[0],trace.points[-1])):continue
        if max(abs(math.hypot((p-center).dot(u)/a,(p-center).dot(v)/b)-1)*a for p in poly)>.025:continue
        matches.append(poly)
    if len(matches)==1:
        trace.points=matches[0]
        trace.closed=True


def outlines(space,pages,options,components=None,ink=None):
    nodes=defaultdict(list)
    positions,adj,edges=[],defaultdict(list),[]
    ready=[]
    pdf_polygons={}
    ignored=options.get('skip_handles',())
    page_ends=[p["x"]+p["widthMm"]+.01 for p in pages]
    def node(p,group):
        ix,iy=math.floor(p.x/JOIN),math.floor(p.y/JOIN)
        near=[(p.distance(positions[j]),j) for a in (ix-1,ix,ix+1) for b in (iy-1,iy,iy+1)
              for j in nodes.get((group,a,b),()) if p.distance(positions[j])<=JOIN]
        if near:return min(near)[1]
        j=len(positions)
        positions.append(p)
        nodes[group,ix,iy].append(j)
        return j
    for e in space.query("LINE ARC SPLINE ELLIPSE LWPOLYLINE"):
        if e.dxf.handle in ignored:
            continue
        if e.dxf.layer.startswith(("PARAM_","Defpoints","PDF_红色批注")):continue
        trace=read_stroke(e)
        if not trace or len(trace.points)<2:continue
        p=trace.points[0]
        idx=bisect_left(page_ends,p.x)
        if idx>=len(pages):continue
        sheet=pages[idx]
        trace.page=sheet["page"]
        if options.get("page") and options["page"]!=trace.page:continue
        area=options.get("region")
        if area and not all(area[0]<=v.x-sheet["x"]<=area[2] and area[1]<=v.y<=area[3] for v in trace.points):continue
        if ink is not None:
            l,b,r,t=trace.bounds()
            if .08<max(r-l,t-b)<5:
                ink[trace.page,math.floor((l+r)/10),math.floor((b+t)/10)].append((l,b,r,t,e.dxf.handle))
        if trace.points[0].distance(trace.points[-1])<=JOIN:
            if len(trace.points)<4:continue
            trace.points.pop()
            trace.closed=True
        elif e.dxftype()=="ELLIPSE" and (e.dxf.end_param-e.dxf.start_param)%math.tau>math.radians(300):
            if trace.page not in pdf_polygons:pdf_polygons[trace.page]=closed_pdf_polygons(sheet)
            restore_ellipse(trace,pdf_polygons[trace.page])
        if trace.closed:
            ready.append(trace)
            continue
        group=(trace.page,style(e))
        a,b=node(trace.points[0],group),node(trace.points[-1],group)
        if a==b:continue
        j=len(edges)
        edges.append((trace,a,b))
        adj[a].append(j)
        adj[b].append(j)
    yield from ready
    if components is not None:
        # PDFIMPORT can split a face at a T junction or leave a section open.
        # Keep each source stroke available for dimensional binding in that case.
        sides=defaultdict(list)
        local={}
        for page,marks in options.get('dense_dimension_pages',{}).items():
            cells=set()
            for mark in marks:
                for along,cross in zip(mark.ends,mark.feet):
                    x,y=(cross,along) if mark.axis else (along,cross)
                    ix,iy=math.floor(x/4),math.floor(y/4)
                    cells.update((ix+dx,iy+dy) for dx in range(-2,3) for dy in range(-2,3))
            local[page]=cells
        keys=[(trace.page,style(trace.entities[0])) for trace,_,_ in edges]
        for j,(tr,_,_) in enumerate(edges):
            key=keys[j]
            for a,b in tr.flats:
                length=a.distance(b)
                if length<2:continue
                segments=math.ceil(length/3)
                bins={(math.floor(p.x/4),math.floor(p.y/4)) for p in (a.lerp(b,k/segments) for k in range(segments+1))}
                if tr.page in local:
                    bins.intersection_update(local[tr.page])
                direction=(b-a)/length
                for ix,iy in bins:sides[key,ix,iy].append((j,a,direction,length))
        touch=defaultdict(set)
        for i,(tr,head,tail) in enumerate(edges):
            key=keys[i]
            for end in (head,tail):
                p=positions[end];ix=math.floor(p.x/4);iy=math.floor(p.y/4)
                if tr.page in local and (ix,iy) not in local[tr.page]:
                    continue
                for dx in (-1,0,1):
                    for dy in (-1,0,1):
                        for j,a,direction,length in sides.get((key,ix+dx,iy+dy),()):
                            if j==i or j in touch[i]:continue
                            if JOIN<(p-a).dot(direction)<length-JOIN and abs((p-a).det(direction))<=JOIN:
                                touch[i].add(j);touch[j].add(i)
        seen=set()
        for i in range(len(edges)):
            if i in seen:continue
            queue=[i];group=[]
            seen.add(i)
            while queue:
                j=queue.pop()
                tr,a,b=edges[j]
                group.append(tr)
                for k in (*adj[a],*adj[b],*touch[j]):
                    if k not in seen:seen.add(k);queue.append(k)
            if len(group)>=2:components.append(group)
    visited=set()
    starts=[(ids[0],v) for v,ids in adj.items() if len(ids)==1]
    starts.extend((i,a) for i,(_,a,_) in enumerate(edges))
    for idx,first in starts:
        if idx in visited or len(adj[first])>2:continue
        entities,points,flats=[],[],[]
        curved=False
        at=first
        while idx not in visited:
            visited.add(idx)
            t,a,b=edges[idx]
            pts=t.points if at==a else t.points[::-1]
            entities.extend(t.entities)
            points.extend(pts if not points else pts[1:])
            flats.extend(t.flats)
            curved|=t.curved
            at=b if at==a else a
            if at==first:
                if len(points)>=4:yield Trace(entities,points[:-1],flats,True,curved,t.page)
                break
            if len(adj[at])!=2:
                if len(adj[first])==len(adj[at])==1:yield Trace(entities,points,flats,False,curved,t.page)
                break
            idx=next(j for j in adj[at] if j!=idx)


def circle_fit(t):
    """Accept a full curved turn only if its samples agree on a circle (Kasa LS fit)."""
    pts=t.points
    if not t.curved or not t.closed or t.flats or len(pts)<8:return None
    n=len(pts)
    sx=sum(p.x for p in pts);sy=sum(p.y for p in pts)
    sxx=sum(p.x*p.x for p in pts);syy=sum(p.y*p.y for p in pts)
    sxy=sum(p.x*p.y for p in pts)
    sz=sum(p.x*p.x+p.y*p.y for p in pts)
    szx=sum((p.x*p.x+p.y*p.y)*p.x for p in pts)
    szy=sum((p.x*p.x+p.y*p.y)*p.y for p in pts)
    mat=[[sxx,sxy,sx,szx],[sxy,syy,sy,szy],[sx,sy,n,sz]]
    for col in range(3):
        piv=max(range(col,3),key=lambda r:abs(mat[r][col]))
        if abs(mat[piv][col])<1e-12:return None
        mat[col],mat[piv]=mat[piv],mat[col]
        for r in range(col+1,3):
            factor=mat[r][col]/mat[col][col]
            for c in range(col,4):
                mat[r][c]-=factor*mat[col][c]
    sol=[0.0,0.0,0.0]
    for r in range(2,-1,-1):
        sol[r]=(mat[r][3]-sum(mat[r][c]*sol[c] for c in range(r+1,3)))/mat[r][r]
    cx,cy=sol[0]/2.0,sol[1]/2.0
    rad2=sol[2]+cx*cx+cy*cy
    if rad2<=1e-9:return None
    center=Vec2(cx,cy)
    radius=sum(center.distance(p) for p in pts)/n
    tol=max(.008,min(.032,.004*radius))
    if radius<.15 or max(abs(center.distance(p)-radius) for p in pts)>tol:return None
    angles=[math.atan2((p-center).y,(p-center).x) for p in pts]
    turns=[math.remainder(b-a,math.tau) for a,b in zip(angles,angles[1:]+angles[:1])]
    if abs(sum(abs(turn) for turn in turns)-math.tau)>.015 or abs(abs(sum(turns))-math.tau)>.015:return None
    return center,radius


def main_axes(trace):
    runs=defaultdict(float)
    vectors={}
    for a,b in trace.flats:
        v=b-a
        if v.magnitude<.45:continue
        u=v.normalize()
        if u.x<-.001 or (abs(u.x)<=.001 and u.y<0):u=-u
        key=round(math.degrees(math.atan2(u.y,u.x))*2)
        if key not in vectors or v.magnitude>vectors[key][0]:vectors[key]=(v.magnitude,u)
        runs[key]+=v.magnitude
    return [vectors[k][1] for k in sorted(runs,key=runs.get,reverse=True)[:2]]


def principal_axis(trace):
    # Integrate along the boundary. Uneven tessellation of a tight fillet must
    # not bias the orientation towards its many short chords.
    if len(trace.entities)==1 and trace.entities[0].dxftype()=="ELLIPSE":
        axis=Vec2(trace.entities[0].dxf.major_axis).normalize()
    else:
        origin=trace.points[0]
        sx=sy=xx=xy=yy=perimeter=0.
        for p,q in zip(trace.points,trace.points[1:]+trace.points[:1]):
            a,b=p-origin,q-origin
            d=a.distance(b)
            perimeter+=d;sx+=d*(a.x+b.x)/2;sy+=d*(a.y+b.y)/2
            xx+=d*(a.x*a.x+a.x*b.x+b.x*b.x)/3
            yy+=d*(a.y*a.y+a.y*b.y+b.y*b.y)/3
            xy+=d*(2*a.x*a.y+a.x*b.y+b.x*a.y+2*b.x*b.y)/6
        if not perimeter:return Vec2(1,0)
        angle=.5*math.atan2(2*(xy-sx*sy/perimeter),xx-yy-(sx*sx-sy*sy)/perimeter)
        axis=Vec2.from_angle(angle)
    return -axis if axis.x<0 else axis


def shaft_section(traces,u):
    n=u.orthogonal()
    pts=[p for t in traces for p in t.points]
    lo,hi=min(p.dot(u) for p in pts),max(p.dot(u) for p in pts)
    ymin,ymax=min(p.dot(n) for p in pts),max(p.dot(n) for p in pts)
    length=hi-lo
    if length<8 or ymax-ymin<1 or length<1.5*(ymax-ymin):return None
    runs=[]
    for i,t in enumerate(traces):
        for a,b in t.flats:
            dx,dy=(b-a).dot(u),(b-a).dot(n)
            if abs(dx)>.6 and abs(dy)<min(.035,.004*abs(dx)):
                runs.append((min(a.dot(u),b.dot(u)),max(a.dot(u),b.dot(u)),(a+b).dot(n)/2,i))
    cuts=sorted(set(v for row in runs for v in row[:2]))
    tiers=[]
    for a,b in zip(cuts,cuts[1:]):
        if b-a<.15:continue
        s=(a+b)/2
        active=sorted((y,i) for left,right,y,i in runs if left<s<right)
        if len(active)!=2:continue
        (low,i),(high,j)=active
        if high-low<.6 or (len(traces)==2 and i==j):continue
        if tiers and a-tiers[-1][1]<.08 and max(abs(low-tiers[-1][2]),abs(high-tiers[-1][3]))<.025:
            tiers[-1][1]=b
        else:tiers.append([a,b,low,high])
    if len(tiers)<2 or sum(b-a for a,b,_,_ in tiers)<length*.85:return None
    if tiers[0][0]-lo>.08*length or hi-tiers[-1][1]>.08*length:return None
    mid=sum((b-a)*(low+high)/2 for a,b,low,high in tiers)/sum(b-a for a,b,_,_ in tiers)
    if any(abs((low+high)/2-mid)>.04 for _,_,low,high in tiers):return None
    if max(row[3]-row[2] for row in tiers)-min(row[3]-row[2] for row in tiers)<.4:return None
    knots=[lo]+[(one[1]+two[0])/2 for one,two in zip(tiers,tiers[1:])]+[hi]
    return dict(axis=u,mid=mid,knots=knots,lands=[(a,b) for a,b,_,_ in tiers],diameters=[r[3]-r[2] for r in tiers])


def capsule(t,u):
    if not t.curved or not t.closed:return None
    n=u.orthogonal()
    ss=[p.dot(u) for p in t.points];ts=[p.dot(n) for p in t.points]
    l,r=min(ss),max(ss);b,h=min(ts),max(ts)
    radius=(h-b)/2
    if radius<.35 or r-l-2*radius<.8:return None
    a,z=l+radius,r-radius
    mid=(h+b)/2
    error=max(abs(math.hypot(s-min(z,max(a,s)),y-mid)-radius) for s,y in zip(ss,ts))
    if error>.015 or not any(abs((q-p).dot(u))>.8*(z-a) for p,q in t.flats):return None
    return dict(axis=u,mid=mid,left=a,right=z,radius=radius)
