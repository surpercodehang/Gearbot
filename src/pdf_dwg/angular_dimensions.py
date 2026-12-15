"""Find angular dimensions from labels, arcs, witness rays and material flanks."""
from collections import defaultdict
from dataclasses import dataclass, field
import math
import re
import weakref

from ezdxf import bbox
from ezdxf.math import Vec2

from automatic_dimensions import ALIGN, Label, arrow_from, arrow_strokes, collect_evidence, ink_in_box
from dimension_glyphs import DECIMAL, SIGNS, pdf_text_runs, recover_runs
from drawing_topology import read_stroke
from stroke_readouts import stroke_numbers


ANGLE = re.compile(rf'(?P<ref>\()?\s*(?P<signs>[{re.escape(SIGNS)}\s]*)(?P<value>{DECIMAL})\s*°(?:\s*±\s*(?P<tolerance>{DECIMAL})\s*°?)?\s*(?P<ref_end>\))?')
_PAGE_STROKES_CACHE = weakref.WeakKeyDictionary()


@dataclass
class Segment:
    entity: object
    ends: tuple
    vector: Vec2 = field(init=False)
    length: float = field(init=False)
    unit: Vec2 = field(init=False)

    def __post_init__(self):
        v = self.ends[1] - self.ends[0]
        self.vector = v
        mag = v.magnitude
        self.length = mag
        self.unit = v / mag if mag > 1e-12 else Vec2(0.0, 0.0)

    def distance(self, p):
        p0 = self.ends[0]
        u = self.unit
        return abs((p.x - p0.x) * u.y - (p.y - p0.y) * u.x)


class _LineGrid:
    """2D spatial hash grid accelerating point/box queries on page linework."""
    __slots__ = ('cell', 'cells')

    def __init__(self, lines, cell=4.0):
        self.cell = cell
        cells = defaultdict(list)
        inv = 1.0 / cell
        for idx, ln in enumerate(lines):
            p0, p1 = ln.ends
            x0, x1 = (p0.x, p1.x) if p0.x <= p1.x else (p1.x, p0.x)
            y0, y1 = (p0.y, p1.y) if p0.y <= p1.y else (p1.y, p0.y)
            gx0, gx1 = math.floor(x0 * inv), math.floor(x1 * inv)
            gy0, gy1 = math.floor(y0 * inv), math.floor(y1 * inv)
            # Rasterize long diagonal segments along cells they touch rather than
            # filling an oversized bounding rectangle.
            if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) > 16 and ln.length > cell:
                steps = max(2, int(math.ceil(ln.length / (cell * 0.5))))
                dx = (p1.x - p0.x) / steps
                dy = (p1.y - p0.y) / steps
                visited = set()
                for s in range(steps + 1):
                    key = (math.floor((p0.x + dx * s) * inv), math.floor((p0.y + dy * s) * inv))
                    if key not in visited:
                        visited.add(key)
                        cells[key].append((idx, ln))
            else:
                for gx in range(gx0, gx1 + 1):
                    for gy in range(gy0, gy1 + 1):
                        cells[(gx, gy)].append((idx, ln))
        self.cells = cells

    def query_box(self, x0, y0, x1, y1):
        inv = 1.0 / self.cell
        gx0, gx1 = math.floor(x0 * inv), math.floor(x1 * inv)
        gy0, gy1 = math.floor(y0 * inv), math.floor(y1 * inv)
        seen = set()
        out = []
        cells = self.cells
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for idx, ln in cells.get((gx, gy), ()):
                    if idx not in seen:
                        seen.add(idx)
                        out.append(ln)
        return out

    def query_point(self, x, y, pad=0.25):
        return self.query_box(x - pad, y - pad, x + pad, y + pad)


@dataclass
class AngleMark:
    page: int
    label: Label
    rays: tuple
    base: Vec2
    flanks: tuple
    strokes: list
    size: float
    source_arrows: tuple
    review: dict
    center: Vec2 | None = None
    radius: float = 0.0
    outside_label: bool = False
    outside_arrows: bool = False


def angle_between(a,b):
    return math.degrees(math.atan2(abs(a.det(b)),a.dot(b)))


def line_intersection(a,b):
    u,v=a.vector,b.vector
    if abs(u.normalize().det(v.normalize()))<.08:
        return None
    return a.ends[0]+u*((b.ends[0]-a.ends[0]).det(v)/u.det(v))


def angle_text(space,page,region,runs,boxes=None,ink=None):
    # Reuse the measured text boxes and symbol ownership from linear recognition.
    if boxes is None or ink is None:
        _,_,_,boxes,ink=collect_evidence(space,page,region)
    entities=[space.doc.entitydb[h] for _,h in boxes]
    recovered=recover_runs(entities,runs,lambda box:ink_in_box(ink,box,.065))
    recovered_handles={e.dxf.handle for _,_,parts,_ in recovered for e in parts}
    rows=[*recovered,*((space.doc.entitydb[h].plain_text(),box,[space.doc.entitydb[h]],'')
                       for box,h in boxes if h not in recovered_handles)]
    for text,box,parts,markers in rows:
        match=ANGLE.fullmatch(text.strip())
        if not match or bool(match['ref'])!=bool(match['ref_end']):
            continue
        raw=match['value'].replace(',','.')
        value=float(raw)
        if not 5<=value<=175:
            continue
        label=Label(text,box,value,len(raw.partition('.')[2]),False,parts)
        label.reference=bool(match['ref'])
        extra_signs=(match['signs'] or '').strip()
        label.markers=(markers+' '+extra_signs).strip() if extra_signs else markers
        if raw_tol:=match['tolerance']:
            raw_tol=raw_tol.replace(',','.')
            error=float(raw_tol)
            if not 0<error<min(value,180-value):
                continue
            label.deviation=(error,-error)
            label.tolerance_precision=len(raw_tol.partition('.')[2])
        yield label


def _nearly_straight(points):
    a,b=points[0],points[-1]
    chord=b-a
    length=chord.magnitude
    if length<=.25:
        return False
    # Only promote multi-segment faceted bevels (non-orthogonal) into straight
    # flank candidates; orthogonal edges are already simple 2-point lines.
    if min(abs(chord.x),abs(chord.y))<=.04*length:
        return False
    u=chord/length
    return all(abs((p-a).det(u))<=.065 and -.05<=(p-a).dot(u)<=length+.05 for p in points[1:-1])


def split_arrows_any(lines):
    """Recover decomposed 2-wing + base arrowheads at arbitrary orientations."""
    wings=[s for s in lines if .22<=s.vector.magnitude<=5.2 and s.entity.dxf.get('lineweight',-1)<=13]
    nodes=defaultdict(list)
    for s in wings:
        a,b=s.ends
        for p,q in ((a,b),(b,a)):
            nodes[(round(p.x/ALIGN),round(p.y/ALIGN))].append((p,q,s.entity))
    bases_idx=defaultdict(list)
    for s in wings:
        if s.vector.magnitude<=3.5:
            m=(s.ends[0]+s.ends[1])/2
            bases_idx[(round(m.x/1.5),round(m.y/1.5))].append(s)
    found=[]
    seen=set()
    for (i,j),bucket in nodes.items():
        local=[v for x in range(i-1,i+2) for y in range(j-1,j+2) for v in nodes.get((x,y),())]
        if len(local)>40:
            continue
        for p,a,e1 in bucket:
            for q,b,e2 in local:
                if e1.dxf.handle>=e2.dxf.handle or p.distance(q)>.045:
                    continue
                cand=arrow_from([e1,e2],[(p+q)/2,a,b],orthogonal=False)
                if not cand:
                    continue
                _,arr=cand
                if arr.tip.distance(p)>ALIGN:
                    continue
                mid_ab=(a+b)/2
                mx,my=round(mid_ab.x/1.5),round(mid_ab.y/1.5)
                base_ents=[]
                for dx in (-1,0,1):
                    for dy in (-1,0,1):
                        for bs in bases_idx.get((mx+dx,my+dy),()):
                            if bs.entity.dxf.handle in (e1.dxf.handle,e2.dxf.handle):
                                continue
                            u,v=bs.ends
                            if ((u.distance(a)<=.12 and v.distance(b)<=.12)
                                    or (u.distance(b)<=.12 and v.distance(a)<=.12)):
                                base_ents.append(bs.entity)
                if not base_ents:
                    continue
                k=(round(arr.tip.x,1),round(arr.tip.y,1),round(arr.direction.x,1),round(arr.direction.y,1))
                if k in seen:
                    continue
                seen.add(k)
                arr.entities.extend(base_ents)
                found.append(arr)
    return found


def page_strokes(space,page,region):
    doc = getattr(space, 'doc', None)
    cache_key = None
    if doc is not None:
        doc_cache = _PAGE_STROKES_CACHE.setdefault(doc, {})
        cache_key = (len(space), page['page'], round(page['x'], 4), tuple(region) if region else None)
        cached = doc_cache.get(cache_key)
        if cached is not None:
            return cached
    arrows,lines,curves=[],[],[]
    arrow_buckets=defaultdict(list)
    def _add_arrow(arr, entity=None):
        bx,by=round(arr.tip.x/ALIGN),round(arr.tip.y/ALIGN)
        for dx in (-1,0,1):
            for dy in (-1,0,1):
                for a in arrow_buckets.get((bx+dx,by+dy),()):
                    if a.tip.distance(arr.tip)<ALIGN and a.direction.dot(arr.direction)>.98:
                        if entity is not None:
                            a.entities.append(entity)
                        return
        arrows.append(arr)
        arrow_buckets[(bx,by)].append(arr)
    l,b,r,t=region or (0,0,page['widthMm'],page['heightMm'])
    l+=page['x']
    r+=page['x']
    layers=('PDF_',f"PDF{page['page']}_")
    for entity in space.query('LINE LWPOLYLINE SOLID ARC SPLINE ELLIPSE'):
        if not entity.dxf.layer.startswith(layers):
            continue
        tc = entity.dxf.get('true_color', None)
        if tc is not None and ((tc >> 16) & 255) >= 250 and ((tc >> 8) & 255) >= 250 and (tc & 255) >= 250:
            continue
        if entity.dxftype()=='SOLID':
            points=list(dict.fromkeys(Vec2(p) for p in entity.vertices()))
            trace=None
        else:
            trace=read_stroke(entity)
            if trace is None:
                continue
            points=trace.points
        if not points or not all(l-.015<=p.x<=r+.015 and b-.015<=p.y<=t+.015 for p in points):
            continue
        if trace and not trace.closed and len(points)>=4 and (trace.curved or not _nearly_straight(points)):
            curves.append((entity,points))
        if len(points)==2 and points[0].distance(points[1])>.25:
            lines.append(Segment(entity,tuple(points)))
        elif trace and not trace.closed and len(points)>=3 and _nearly_straight(points):
            lines.append(Segment(entity,(points[0],points[-1])))
        elif trace and trace.flats and len(points)>=4 and not (len(points)==4 and points[0].distance(points[-1])<.003):
            for pa,pb in trace.flats:
                if pa.distance(pb)>.25:
                    lines.append(Segment(entity,(pa,pb)))
        else:
            if len(points)==4 and points[0].distance(points[-1])<.003:
                points=points[:-1]
            if hit:=arrow_from([entity],points,orthogonal=False):
                _add_arrow(hit[1], entity)
    for arr in split_arrows_any(lines):
        _add_arrow(arr)
    result=(arrows,lines,curves)
    if doc is not None and cache_key is not None:
        _PAGE_STROKES_CACHE[doc][cache_key] = result
    return result


def _stroked_angle_labels(page,arrows,lines,curves,ink,excluded):
    """Recover vector-stroked degree readouts anchored to witnessed thin angular arcs."""
    thin_arcs=[]
    for ent,pts in curves:
        if ent.dxf.handle in excluded:
            continue
        lw=ent.dxf.get('lineweight',-1)
        if lw>=18 or len(pts)<4:
            continue
        if ent.dxftype()=='ARC':
            c=Vec2(ent.dxf.center)
            r=float(ent.dxf.radius)
        else:
            # 3-point circle fit on start/mid/end
            p0,pm,p1=pts[0],pts[len(pts)//2],pts[-1]
            ax,ay,bx,by,cx,cy=p0.x,p0.y,pm.x,pm.y,p1.x,p1.y
            d=2*(ax*(by-cy)+bx*(cy-ay)+cx*(ay-by))
            if abs(d)<1e-6:
                continue
            ux=((ax*ax+ay*ay)*(by-cy)+(bx*bx+by*by)*(cy-ay)+(cx*cx+cy*cy)*(ay-by))/d
            uy=((ax*ax+ay*ay)*(cx-bx)+(bx*bx+by*by)*(ax-cx)+(cx*cx+cy*cy)*(bx-ax))/d
            c=Vec2(ux,uy)
            r=c.distance(p0)
        if not 2.0<=r<=650.0:
            continue
        if any(a.tip.distance(pts[0])<=max(.55,a.length+.35) or a.tip.distance(pts[-1])<=max(.55,a.length+.35) for a in arrows):
            thin_arcs.append((ent,pts,c,r))
    if not thin_arcs:
        return []
    horiz_elbows=[s for s in lines if s.entity.dxf.handle not in excluded
                  and s.entity.dxf.get('lineweight',-1)<=13
                  and abs(s.ends[0].y-s.ends[1].y)<=.15 and 1.5<=s.vector.magnitude<=25.0]
    crops=[]
    for ent,pts,c,r in thin_arcs:
        # 1. Elbow attached to an arc endpoint
        for ep in (pts[0],pts[-1]):
            for elb in horiz_elbows:
                d0,d1=ep.distance(elb.ends[0]),ep.distance(elb.ends[1])
                if min(d0,d1)<=.25:
                    free=elb.ends[1] if d0<=d1 else elb.ends[0]
                    if free.x>ep.x:
                        crops.append((free.x-.3,free.y-6.5,free.x+26.0,free.y+6.5))
                    else:
                        crops.append((free.x-26.0,free.y-6.5,free.x+.3,free.y+6.5))
        # 2. Midpoint / outside midpoint of arc
        mid=pts[len(pts)//2]
        crops.append((mid.x-15.0,mid.y-9.0,mid.x+15.0,mid.y+9.0))
        out_dir=(mid-c).normalize()
        out_pt=c+out_dir*(r+4.5)
        crops.append((out_pt.x-15.0,out_pt.y-8.0,out_pt.x+15.0,out_pt.y+8.0))
    # 3. Gaps between co-centric co-radial thin arcs
    for i,(e1,pts1,c1,r1) in enumerate(thin_arcs):
        for e2,pts2,c2,r2 in thin_arcs[i+1:]:
            if c1.distance(c2)>.6 or abs(r1-r2)>.6:
                continue
            for p in (pts1[0],pts1[-1]):
                for q in (pts2[0],pts2[-1]):
                    dist=p.distance(q)
                    if 2.0<=dist<=28.0:
                        mid=(p+q)/2
                        hw=max(11.0,dist*.65)
                        hh=max(7.5,dist*.45)
                        crops.append((mid.x-hw,mid.y-hh,mid.x+hw,mid.y+hh))
    # Estimate typical arrow size
    asz=3.2
    if arrows:
        asz=sorted(a.length for a in arrows)[len(arrows)//2]
    found=[]
    seen_sets=set()
    seen_crops=set()
    for box in crops:
        ckey=(round(box[0]/1.5),round(box[1]/1.5),round(box[2]/1.5),round(box[3]/1.5))
        if ckey in seen_crops:
            continue
        seen_crops.add(ckey)
        glyphs=[e for e in ink_in_box(ink,box,.08) if e.dxf.handle not in excluded]
        if not glyphs:
            continue
        for turn in (0,90,-90):
            for values,ents in stroke_numbers(glyphs,asz,turn,allow_degree=True,allow_limit_words=False,require_degree=True):
                hkey=frozenset(e.dxf.handle for e in ents)
                if hkey in seen_sets:
                    continue
                # Pick best-scoring valid angle string (must end with '°')
                best=None
                for cost,txt in values:
                    m=ANGLE.fullmatch(txt.strip())
                    if not m or cost>.055:
                        continue
                    val=float(m['value'].replace(',','.'))
                    if 5<=val<=175:
                        best=(cost,txt.strip(),m,val)
                        break
                if not best:
                    continue
                _,txt,m,val=best
                bounds=bbox.extents(ents,fast=True)
                if not bounds.has_data:
                    continue
                b_mm=(*Vec2(bounds.extmin),*Vec2(bounds.extmax))
                seen_sets.add(hkey)
                raw=m['value'].replace(',','.')
                cand_lbl=Label(txt,b_mm,val,len(raw.partition('.')[2]),False,list(ents))
                # Deduplicate overlapping crops of the same angle (e.g. with vs without superscript '*'),
                # keeping the more complete entity set so '*' strokes are also hidden cleanly.
                merged=False
                for idx_old,old in enumerate(found):
                    if abs(old.value-val)<1e-6 and old.center.distance(cand_lbl.center)<6.0:
                        if len(cand_lbl.entities)>len(old.entities):
                            found[idx_old]=cand_lbl
                        merged=True
                        break
                if not merged:
                    found.append(cand_lbl)
    return found


def nearby_rays(label,arrows,lines,excluded=(),line_grid=None):
    """Find a witness through each arrow tip, running normal to the arrow."""
    pairings=[]
    for arrow in arrows:
        distance=label.center.distance(arrow.tip)
        if distance<1.2*arrow.length or distance>175:
            continue
        hits=[]
        candidates=line_grid.query_point(arrow.tip.x,arrow.tip.y,.25) if line_grid is not None else lines
        ad=arrow.direction
        for line in candidates:
            if line.entity.dxf.handle in excluded:
                continue
            u=line.unit
            if abs(u.x*ad.x+u.y*ad.y)>.18 or line.distance(arrow.tip)>.08:
                continue
            p0=line.ends[0]
            span=(arrow.tip.x-p0.x)*u.x+(arrow.tip.y-p0.y)*u.y
            if not -.12<=span<=line.length+.12:
                continue
            hits.append((line.entity.dxf.get('lineweight',-1),line.length,line))
        if hits:
            # Prefer a thin extension ray over an overlapping heavy contour line.
            hits.sort(key=lambda item:(item[0] if item[0]>=0 else 999, item[1]))
            best_lw=hits[0][0]
            for lw,_,line in hits:
                if lw==best_lw:
                    pairings.append((arrow,line))
    return pairings


def _point_on_curve(point, points, tol=.45):
    return min(point.distance(p) for p in points) <= tol


def matching_arcs(center,radius,tips,curves,bisector=None,half_angle=None,label_center=None,tip_tol=.55,
                  outside_arrows=False,arrow_dirs=None):
    """Find sector arcs (continuous, split, or outside-arrow) plus any arc extension leading to an outside label."""
    on_circle=[]
    for entity,points in curves:
        if points[0].distance(points[-1])<=.35:
            continue
        check=points[::max(1,len(points)//12)]+points[-1:]
        errors=[abs(center.distance(p)-radius) for p in check]
        if max(errors)<=max(.22,.012*radius):
            mid=points[len(points)//2]
            in_sector=True
            if bisector is not None and half_angle is not None:
                in_sector=angle_between(mid-center,bisector)<=half_angle+3.0
            on_circle.append((entity,points,in_sector))
    picked=[]
    extensions=[]
    if outside_arrows and arrow_dirs is not None:
        for tip,adir in zip(tips,arrow_dirs):
            out_hits=[]
            for entity,points,in_sector in on_circle:
                if in_sector:
                    continue
                at_end=min(points[0].distance(tip),points[-1].distance(tip))<=tip_tol
                on_body=_point_on_curve(tip,points,.35)
                if not (at_end or on_body):
                    continue
                far=points[-1] if points[0].distance(tip)<points[-1].distance(tip) else points[0]
                vec=far-tip
                if vec.magnitude>.35 and vec.normalize().dot(adir)>=.45:
                    out_hits.append((entity,points))
            if len(out_hits)!=1:
                return [],[]
            picked.append(out_hits[0][0])
        if len({e.dxf.handle for e in picked})!=len(tips):
            return [],[]
        return list(dict.fromkeys(picked)), list(dict.fromkeys(picked))
    for tip in tips:
        inside=[]
        outside=[]
        for entity,points,in_sector in on_circle:
            at_end=min(points[0].distance(tip),points[-1].distance(tip))<=tip_tol
            on_body=_point_on_curve(tip,points,.35)
            if not (at_end or on_body):
                continue
            if in_sector:
                inside.append((entity,points))
            elif at_end and label_center is not None:
                far=points[-1] if points[0].distance(tip)<points[-1].distance(tip) else points[0]
                if far.distance(label_center)<tip.distance(label_center)+2.0:
                    outside.append((entity,points))
        if len(inside)!=1:
            return [],[]
        picked.append(inside[0][0])
        extensions.extend(e for e,_ in outside)
    return list(dict.fromkeys(picked)), list(dict.fromkeys(extensions))


def material_flank(ray,tip,center,lines,excluded,line_grid=None):
    endpoint=min(ray.ends,key=center.distance)
    inside=(center-tip).normalize()
    ray_lw=ray.entity.dxf.get('lineweight',-1)
    hits=[]
    gap_hits=[]
    if line_grid is not None:
        far=endpoint+inside*4.6
        x0,x1=min(endpoint.x,far.x)-.3,max(endpoint.x,far.x)+.3
        y0,y1=min(endpoint.y,far.y)-.3,max(endpoint.y,far.y)+.3
        candidates=line_grid.query_box(x0,y0,x1,y1)
    else:
        candidates=lines
    for line in candidates:
        if line.entity.dxf.handle in excluded or line.entity is ray.entity:
            continue
        if line.length<.30:
            continue
        if abs(line.unit.x*inside.x+line.unit.y*inside.y)<.990:
            continue
        start,end=sorted(line.ends,key=endpoint.distance)
        if ray.distance(end)>.12 or ray.distance(start)>.12:
            continue
        if (end-start).normalize().dot(inside)<.990:
            continue
        lw=line.entity.dxf.get('lineweight',-1)
        if start.distance(endpoint)<=.075:
            hits.append((lw,Segment(line.entity,(start,end))))
        else:
            # ASME/ISO extension rays commonly leave a 1-2.5 mm witness gap before the part flank
            # (or stop slightly before/at a filleted corner on the ray line toward `center`).
            along=(start-endpoint).dot(inside)
            if -.15<=along<=4.5 and (lw>ray_lw if ray_lw>=0 else lw>=18):
                gap_hits.append((along,lw,Segment(line.entity,(start,end))))
    if not hits and gap_hits:
        best_lw=max(lw for _,lw,_ in gap_hits)
        nearest=min((item for item in gap_hits if item[1]==best_lw),key=lambda item:abs(item[0]))
        close=[seg for along,lw,seg in gap_hits if lw==best_lw and abs(along-nearest[0])<=.12]
        if len(close)==1:
            return close[0], False
    if not hits:
        # Allow a heavy contour edge itself to act as both ray and flank when
        # the angle arrow sits directly on an extended face without a thin ray.
        if ray_lw>=18 and ray.vector.magnitude>=1.0:
            start,end=sorted(ray.ends,key=tip.distance)
            if (end-start).normalize().dot(inside)>=.990:
                return Segment(ray.entity,(start,end)), True
        return None, False
    # If both a heavy contour line and a thin witness line meet at `endpoint`,
    # prefer the heavy contour line.
    best_lw=max(lw for lw,_ in hits)
    best=[seg for lw,seg in hits if lw==best_lw]
    return (best[0], False) if len(best)==1 else (None, False)


def associate(label,pairings,lines,curves,excluded,ink=None,polar_candidates=None,line_grid=None):
    by_flanks={}
    polar_by_rays={}
    span=max(label.box[2]-label.box[0],label.box[3]-label.box[1])
    curve_pts={e.dxf.handle:pts for e,pts in curves}
    horiz_elbows=[s for s in lines if s.entity.dxf.handle not in excluded
                  and s.entity.dxf.get('lineweight',-1)<=13
                  and abs(s.ends[0].y-s.ends[1].y)<=.15 and 1.5<=s.vector.magnitude<=25.0]
    for i,(first,a) in enumerate(pairings):
        for second,b in pairings[i+1:]:
            if first is second or a.entity is b.entity or first.tip.distance(second.tip)<.9:
                continue
            center=line_intersection(a,b)
            if center is None:
                continue
            r,s=first.tip-center,second.tip-center
            radius=(r.magnitude+s.magnitude)/2
            if abs(r.magnitude-s.magnitude)>max(.13,.004*radius) or radius<2:
                continue
            actual_angle=angle_between(r,s)
            if abs(actual_angle-label.value)>.75:
                continue
            bisector=(r.normalize()+s.normalize()).normalize()
            base=center+bisector*radius
            inside_label=base.distance(label.center)<=max(2.6,.39*span)
            tip_tol=max(.55,max(first.length,second.length)+.35)
            arcs,ext_arcs=matching_arcs(center,radius,(first.tip,second.tip),curves,
                                        bisector,actual_angle/2,label.center,tip_tol=tip_tol)
            outside_arrows=False
            if not arcs:
                ur,us=r.normalize(),s.normalize()
                tr_in=bisector-ur*ur.dot(bisector)
                ts_in=bisector-us*us.dot(bisector)
                if (tr_in.magnitude>1e-6 and ts_in.magnitude>1e-6
                        and first.direction.dot(tr_in.normalize())<-.65
                        and second.direction.dot(ts_in.normalize())<-.65):
                    arcs,ext_arcs=matching_arcs(center,radius,(first.tip,second.tip),curves,
                                                bisector,actual_angle/2,label.center,tip_tol=tip_tol,
                                                outside_arrows=True,arrow_dirs=(first.direction,second.direction))
                    outside_arrows=bool(arcs)
            if not arcs:
                continue
            outside_label=False
            elbow_ents=[]
            if not inside_label:
                radial_drift=abs(label.center.distance(center)-radius)
                ang_from_bisector=angle_between(label.center-center,bisector)
                tip_dist=min(label.center.distance(first.tip),label.center.distance(second.tip))
                if (radial_drift<=max(3.2,.48*span)
                        and ang_from_bisector<=actual_angle/2+55.0
                        and (ext_arcs or tip_dist<=max(16.0,.9*radius))):
                    outside_label=True
                else:
                    # Allow an outside label connected via a horizontal leader elbow off an extension arc.
                    l0,b0,r0,t0=label.box
                    for ext in ext_arcs:
                        epts=curve_pts.get(ext.dxf.handle,())
                        if not epts:
                            continue
                        for ep in (epts[0],epts[-1]):
                            for elb in horiz_elbows:
                                d0,d1=ep.distance(elb.ends[0]),ep.distance(elb.ends[1])
                                if min(d0,d1)<=.25:
                                    free=elb.ends[1] if d0<=d1 else elb.ends[0]
                                    if b0-2.0<=free.y<=t0+2.0 and (abs(free.x-l0)<=4.5 or abs(free.x-r0)<=4.5):
                                        elbow_ents.append(elb.entity)
                                        outside_label=True
                                        break
                            if outside_label:
                                break
                        if outside_label:
                            break
                    if not outside_label:
                        continue
            a0_strokes=arrow_strokes(first,ink) if ink is not None else first.entities
            a1_strokes=arrow_strokes(second,ink) if ink is not None else second.entities
            fl0,self0=material_flank(a,first.tip,center,lines,excluded,line_grid)
            fl1,self1=material_flank(b,second.tip,center,lines,excluded,line_grid)
            same_flank=(fl0 is not None and fl1 is not None and fl0.entity is fl1.entity
                        and abs(fl0.vector.normalize().dot(fl1.vector.normalize()))>.995)
            if not (fl0 and fl1) or same_flank:
                if polar_candidates is not None:
                    ua,ub=r.normalize(),s.normalize()
                    orth_a=min(abs(ua.x),abs(ua.y))<=.035
                    orth_b=min(abs(ub.x),abs(ub.y))<=.035
                    if orth_a!=orth_b:
                        p_strokes=[*a0_strokes,*a1_strokes,*arcs,*ext_arcs,*elbow_ents,*label.entities]
                        # Retain centerlines only if they look like dimension-only extension rays;
                        # hide arc/arrows/text and non-centerline short extensions.
                        p_key=frozenset((a.entity.dxf.handle,b.entity.dxf.handle))
                        p_score=(0 if inside_label else 1, abs(label.center.distance(center)-radius),
                                 min(label.center.distance(first.tip),label.center.distance(second.tip)))
                        p_item=((a,b),base,(a,b),p_strokes,(first.length+second.length)/2,
                                (first.vertices,second.vertices),center,radius,outside_label,outside_arrows)
                        if p_key not in polar_by_rays or p_score<polar_by_rays[p_key][0]:
                            polar_by_rays[p_key]=(p_score,p_item)
                continue
            strokes=[*a0_strokes,*a1_strokes,*arcs,*ext_arcs,*elbow_ents,*label.entities]
            if not self0:
                strokes.append(a.entity)
            if not self1:
                strokes.append(b.entity)
            def _flank_key(seg):
                p0,p1=sorted(((round(seg.ends[0].x,1),round(seg.ends[0].y,1)),
                              (round(seg.ends[1].x,1),round(seg.ends[1].y,1))))
                return (seg.entity.dxf.handle,p0,p1)
            key=frozenset((_flank_key(fl0),_flank_key(fl1)))
            score=(0 if inside_label else 1, abs(label.center.distance(center)-radius),
                   min(label.center.distance(first.tip),label.center.distance(second.tip)))
            item=((a,b),base,(fl0,fl1),strokes,(first.length+second.length)/2,
                  (first.vertices,second.vertices),center,radius,outside_label,outside_arrows)
            if key not in by_flanks or score<by_flanks[key][0]:
                by_flanks[key]=(score,item)
    if len(by_flanks)==1:
        return next(iter(by_flanks.values()))[1]
    if not by_flanks and polar_candidates is not None and len(polar_by_rays)==1:
        polar_candidates.append(next(iter(polar_by_rays.values()))[1])
    return None


def discover_angles(space,pages,options,excluded,review,polar_out=None):
    text=pdf_text_runs(pages)
    found=[]
    linework={}
    for page in pages:
        number=page['page']
        if options.get('page') and options['page']!=number:
            continue
        region=options.get('region')
        _,_,_,boxes,ink=collect_evidence(space,page,region)
        labels=list(angle_text(space,page,region,text.get(number,()),boxes=boxes,ink=ink))
        arrows,lines,curves=page_strokes(space,page,region)
        stroked_labels=_stroked_angle_labels(page,arrows,lines,curves,ink,excluded)
        if stroked_labels:
            for sl in stroked_labels:
                if not any(abs(existing.value-sl.value)<1e-6 and existing.center.distance(sl.center)<6.0 for existing in labels):
                    labels.append(sl)
        if not labels:
            continue
        linework[number]=lines
        line_grid=_LineGrid(lines)
        for label in labels:
            x=page['x']
            l,b,r,t=label.box
            row=dict(page=number,kind='reference' if label.reference else 'angle',
                     pointMm=[label.center.x-x,label.center.y],sourceText=label.text,
                     labelBoxMm=[l-x,b,r-x,t],
                     status='reference' if label.reference else 'pending',
                     reason='referenceOnly' if label.reference else 'unmatchedAngularGeometry')
            review.append(row)
            polar_hits=[] if polar_out is not None else None
            if hit:=associate(label,nearby_rays(label,arrows,lines,excluded,line_grid),lines,curves,excluded,ink,polar_hits,line_grid):
                rays,base,flanks,strokes,size,src_arrows,center,radius,outside_label,outside_arrows=hit
                found.append(AngleMark(number,label,rays,base,flanks,strokes,size,src_arrows,row,
                                       center=center,radius=radius,outside_label=outside_label,
                                       outside_arrows=outside_arrows))
            elif polar_hits:
                rays,base,flanks,strokes,size,src_arrows,center,radius,outside_label,outside_arrows=polar_hits[0]
                polar_out.append(AngleMark(number,label,rays,base,flanks,strokes,size,src_arrows,row,
                                           center=center,radius=radius,outside_label=outside_label,
                                           outside_arrows=outside_arrows))
    return found,linework
