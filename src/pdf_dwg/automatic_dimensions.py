"""Recover linear AutoCAD dimensions from witnessed source marks, in sheet mm."""
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import math
import re
from statistics import median

from ezdxf import bbox
from ezdxf.math import Vec2

from drawing_topology import read_stroke
from dimension_glyphs import DECIMAL, SIGNS, pdf_text_runs, recover_runs
from dimension_controls import affine_controls,expand_driven_controls,move_bore_walls,new_control,refresh_variables,register_driven_size,without_control
from engine.param_builder import eval_expr
from inferred_features import applicable_scale_notes, put_style, resolve_scale
from outlined_dimensions import read_outlined_labels
from source_callouts import bind_readout_extensions, hide_source_strokes, is_readout_extension, set_annotation_group, track_readout_precision
from stroke_readouts import stroke_numbers


ALIGN = .055
NUMBER = re.compile(r"(?P<prefix>[ØøΦφ⌀]|%%c)?\s*(?P<number>\d+(?:[.,]\d{1,5})?)", re.I)
DEVIATION = re.compile(rf'^(?P<base>(?:[ØøΦφ⌀]|%%c)?\s*{DECIMAL})\s*(?:±\s*(?P<sym>{DECIMAL})|(?P<up>[+-]{DECIMAL})\s*/\s*(?P<low>[+-]{DECIMAL}))$',re.I)
MAXIMUM = re.compile(r'^(?P<base>.+?)\s+max\.?$',re.I)


@dataclass
class Arrow:
    tip: Vec2
    direction: Vec2
    length: float
    entities: list
    vertices: tuple


@dataclass
class Stroke:
    lo: float
    hi: float
    height: float
    entity: object


@dataclass
class Label:
    text: str
    box: tuple
    value: float
    precision: int
    diameter: bool
    entities: list
    limits: tuple | None = None
    deviation: tuple | None = None
    tolerance_precision: int | None = None
    vertical_text: bool = False
    markers: str = ''
    suffix: str = ''
    scale_hint: float | None = None

    @property
    def center(self):
        l, b, r, t = self.box
        return Vec2((l+r)/2, (b+t)/2)


@dataclass
class Mark:
    page: int
    axis: int
    height: float
    ends: tuple
    feet: tuple
    label: Label
    strokes: list
    arrow_size: float
    readout_extensions: tuple = ()
    review: dict | None = None


def parse_label(text, bounds, entities):
    if maximum:=MAXIMUM.fullmatch(text.strip()):
        label=parse_label(maximum['base'],bounds,entities)
        if label and label.diameter and not (label.limits or label.deviation or label.suffix):
            label.text=text
            label.suffix=' max.'
            return label
        return None
    if tolerance:=DEVIATION.fullmatch(text.strip()):
        label=parse_label(tolerance['base'],bounds,entities)
        if not label:
            return None
        up=(tolerance['sym'] or tolerance['up']).replace(',','.')
        low=('-'+tolerance['sym'] if tolerance['sym'] else tolerance['low']).replace(',','.')
        upper,lower=float(up),float(low)
        if not lower<upper or label.value+lower<=0 or max(abs(lower),abs(upper))>label.value*.85:
            return None
        label.text=text
        label.deviation=(upper,lower)
        label.tolerance_precision=max(len(s.partition('.')[2]) for s in (up,low))
        return label
    rows=re.split(r'[\^\n]',text.strip())
    if len(rows)==2:
        upper,lower=(parse_label(row,bounds,[]) for row in rows)
        return limit_label(upper,lower,bounds,entities) if upper and lower else None
    match = NUMBER.fullmatch(text.strip())
    if not match:
        return None
    number = match['number'].replace(',', '.')
    value = float(number)
    if not math.isfinite(value) or value <= 0:
        return None
    return Label(text, bounds, value, len(number.partition('.')[2]), bool(match['prefix']), entities)


def limit_label(upper,lower,box,entities):
    value=(upper.value+lower.value)/2
    if (upper.limits or lower.limits or upper.precision!=lower.precision
            or not 0<upper.value-lower.value<=.15*value or (lower.diameter and not upper.diameter)):
        return None
    return Label(f'{upper.text.strip()} / {lower.text.strip()}',box,value,upper.precision,
                 upper.diameter,entities,(upper.value,lower.value))


def arrow_from(entities, points, orthogonal=True):
    if len(points) != 3 or len(set(points)) != 3:
        return None
    a, b, tip = min(((points[i-1], points[i], points[(i+1)%3]) for i in range(3)),
                    key=lambda row: row[0].distance(row[1]))
    inward = (a+b)/2-tip
    length = inward.magnitude
    width = a.distance(b)
    if not .22 <= length <= 5 or not .12*length <= width <= .85*length:
        return None
    if abs(a.distance(tip)-b.distance(tip))>.15*length:
        return None
    direction = inward/length
    axis = int(abs(direction.y)>abs(direction.x))
    if orthogonal and abs(direction[1-axis])>.08:
        return None
    return axis, Arrow(tip, direction, length, entities, (tip,a,b))


def collect_evidence(space, page, region, text_runs=(), layers=None):
    left = page['x'] + (region[0] if region else 0)
    bottom = region[1] if region else 0
    right = page['x'] + (region[2] if region else page['widthMm'])
    top = region[3] if region else page['heightMm']
    arrows, lines = [defaultdict(list) for _ in range(2)], [defaultdict(list) for _ in range(2)]
    labels, text_boxes, wings, text_entities = [], [], [], []
    ink=defaultdict(list)

    def in_area(x, y):
        return left-.01 <= x <= right+.01 and bottom-.01 <= y <= top+.01

    def index_ink(box,entity):
        l,b,r,t=box
        if .01<=max(r-l,t-b)<=8 and in_area(l,b) and in_area(r,t):
            ink[math.floor((l+r)/6),math.floor((b+t)/6)].append((box,entity))

    for entity in space.query('LINE LWPOLYLINE SOLID TEXT MTEXT ARC CIRCLE ELLIPSE SPLINE'):
        layer = entity.dxf.layer
        if not (layer in layers if layers is not None else layer.startswith(('PDF_', 'PDF'+str(page['page'])+'_'))):
            continue
        kind = entity.dxftype()
        if kind in ('TEXT', 'MTEXT'):
            bounds = bbox.extents([entity])
            if bounds.has_data and in_area(*Vec2(bounds.extmin)) and in_area(*Vec2(bounds.extmax)):
                box = (*Vec2(bounds.extmin), *Vec2(bounds.extmax))
                text_boxes.append((box, entity.dxf.handle))
                text_entities.append(entity)
                text = entity.plain_text().strip()
                if label := parse_label(text, box, [entity]):
                    labels.append(label)
            continue
        if kind in ('ARC','CIRCLE','ELLIPSE','SPLINE') or (kind=='LWPOLYLINE' and (len(entity)>4 or entity.has_arc)):
            bounds=bbox.extents([entity],fast=True)
            if bounds.has_data:
                index_ink((*Vec2(bounds.extmin),*Vec2(bounds.extmax)),entity)
            continue
        if kind == 'SOLID':
            points = list(dict.fromkeys(Vec2(p) for p in entity.vertices()))
        else:
            trace = read_stroke(entity)
            if trace is None:
                continue
            points = trace.points
            if len(points)==4 and points[0].distance(points[-1])<.003:
                points = points[:-1]
        if not points or not all(in_area(*point) for point in points):
            continue
        xs,ys=zip(*points)
        index_ink((min(xs),min(ys),max(xs),max(ys)),entity)
        if tip := arrow_from([entity], points):
            axis, arrow = tip
            arrows[axis][round(arrow.tip[1-axis]/ALIGN)].append(arrow)
        if len(points) != 2:
            continue
        a, b = points
        axis = int(abs(b.y-a.y)>abs(b.x-a.x))
        if .22 <= a.distance(b) <= 5.2 and .026 <= abs(b[1-axis]-a[1-axis]) <= 1.85:
            wings.append((a,b,entity))
        if abs(b[1-axis]-a[1-axis])>.018 or abs(b[axis]-a[axis])<.10:
            continue
        height = (a[1-axis]+b[1-axis])/2
        lo, hi = sorted((a[axis], b[axis]))
        lines[axis][round(height/ALIGN)].append(Stroke(lo, hi, height, entity))
    for axis,arrow in split_arrows(wings,lines):
        bucket=round(arrow.tip[1-axis]/ALIGN)
        if not any(a.tip.distance(arrow.tip)<ALIGN and a.direction.dot(arrow.direction)>.98
                   for a in near(arrows[axis],arrow.tip[1-axis])):
            arrows[axis][bucket].append(arrow)
    if text_runs:
        recovered={}
        improved_boxes={}
        for text,box,entities,markers in recover_runs(text_entities,text_runs,lambda box:ink_in_box(ink,box,.065)):
            root=entities[0].dxf.handle
            improved_boxes[root]=box
            if label:=parse_label(text,box,entities):
                label.vertical_text=box[3]-box[1]>1.15*(box[2]-box[0])
                label.markers=markers
                recovered[root]=label
        taken={e.dxf.handle for label in recovered.values() for e in label.entities}
        labels=[label for label in labels if label.entities[0].dxf.handle not in taken]+list(recovered.values())
        text_boxes=[(improved_boxes.get(handle,box),handle) for box,handle in text_boxes]
    return arrows, lines, labels, text_boxes, ink


def near(index, coordinate):
    bucket = round(coordinate/ALIGN)
    return [row for i in range(bucket-1, bucket+2) for row in index.get(i, ())]


def ink_in_box(ink,box,padding):
    l,b,r,t=box
    l,b,r,t=l-padding,b-padding,r+padding,t+padding
    return [entity for x in range(math.floor(l/3),math.floor(r/3)+1)
            for y in range(math.floor(b/3),math.floor(t/3)+1)
            for (left,bottom,right,top),entity in ink.get((x,y),())
            if l<=left and b<=bottom and right<=r and top<=t]


def arrow_strokes(arrow,ink):
    if len(arrow.entities)==1:
        return arrow.entities
    x,y=zip(*arrow.vertices)
    # The decomposed arrow has an independently matched base and wings. A
    # tight box around them also contains the pen plot's short interior fill.
    return arrow.entities+ink_in_box(ink,(min(x),min(y),max(x),max(y)),.055)


def split_arrows(wings, lines):
    # Pen plots often encode the two sloping sides and the flat base as
    # separate strokes. The base requirement excludes ordinary arrowless Vs.
    nodes=defaultdict(list)
    for a,b,e in wings:
        for p,q in ((a,b),(b,a)):
            nodes[round(p.x/ALIGN),round(p.y/ALIGN)].append((p,q,e))
    for i,j in nodes:
        local=[v for x in range(i-1,i+2) for y in range(j-1,j+2) for v in nodes.get((x,y),())]
        if len(local)>32:
            continue
        for p,a,first in nodes[i,j]:
            for q,b,second in local:
                if first.dxf.handle>=second.dxf.handle or p.distance(q)>.038:
                    continue
                candidate=arrow_from([first,second],[(p+q)/2,a,b])
                if not candidate:
                    continue
                axis,arrow=candidate
                if arrow.tip.distance(p)>ALIGN or abs(a[axis]-b[axis])>.065:
                    continue
                level=(a[axis]+b[axis])/2
                lo,hi=sorted((a[1-axis],b[1-axis]))
                bases=[line.entity for line in near(lines[1-axis],level) if abs(line.height-level)<=ALIGN
                       and abs(line.lo-lo)<=ALIGN and abs(line.hi-hi)<=ALIGN]
                if bases:
                    arrow.entities.extend(bases)
                    yield axis,arrow


def extensions(index, position, height, arrow_size):
    choices = []
    for line in near(index, position):
        if abs(line.height-position)>ALIGN or not line.lo-ALIGN<=height<=line.hi+ALIGN:
            continue
        offsets = sorted((abs(line.lo-height), abs(line.hi-height)))
        if offsets[0]>max(.75,2.8*arrow_size) or offsets[1]<max(.55,offsets[0]+.35):
            continue
        foot = line.hi if abs(line.hi-height)>abs(line.lo-height) else line.lo
        choices.append((foot, line))
    # Exact duplicates may arise from stacked PDF strokes. Distinct possible
    # feet represent different dimensions and require separate evidence.
    if not choices or max(x for x,_ in choices)-min(x for x,_ in choices)>ALIGN:
        return None
    return choices[0][0], [line.entity for _,line in choices]


def line_parts(index, lo, hi, height, arrow_size):
    margin = max(ALIGN,1.6*arrow_size)
    parts = [line for line in near(index, height) if abs(line.height-height)<=ALIGN
             and line.lo>=lo-margin and line.hi<=hi+margin and line.hi-line.lo>=.25]
    spans = []
    for line in sorted(parts,key=lambda line:line.lo):
        if spans and line.lo<=spans[-1][1]+ALIGN:
            spans[-1][1]=max(spans[-1][1],line.hi)
        else:
            spans.append([line.lo,line.hi])
    if (not spans or len(spans)>2 or spans[0][0]>lo+margin or spans[-1][1]<hi-margin
            or sum(b-a for a,b in spans)<.40*(hi-lo)):
        return None
    return [line.entity for line in parts], (spans[0][1],spans[-1][0]) if len(spans)==2 else None


def dimension_label(labels, text_boxes, axis, lo, hi, height, gap, extension):
    candidates=[]
    for label in labels:
        x,y=label.center
        along,cross=(y,x) if axis else (x,y)
        l,b,r,t=label.box
        outside = not lo+.05<along<hi-.05
        if outside and not any(line.lo-.75<along<line.hi+.75 for line in extension):
            continue
        if axis and not label.vertical_text:
            # Drafting text beside a vertical dimension starts near its line.
            # The center of a long diameter or tolerance can be much farther away.
            offset=max(l-height,height-r,0)
            reach=t-b
        else:
            offset=abs(cross-height)
            reach=r-l if axis else t-b
        if offset>min(5.5,max(2.2,reach*1.25)):
            continue
        if gap and not outside and not gap[0]-.8<=along<=gap[1]+.8:
            continue
        candidates.append(label)
    if len(candidates)==2:
        upper,lower=sorted(candidates,key=lambda label:-label.center.y)
        l,b,r,t=upper.box
        x,y,z,w=lower.box
        if abs(upper.center.x-lower.center.x)<=.55 and .45<=upper.center.y-lower.center.y<=1.6*max(t-b,w-y):
            label=limit_label(upper,lower,(min(l,x),min(b,y),max(r,z),max(t,w)),upper.entities+lower.entities)
        else:
            label=None
    else:
        label=candidates[0] if len(candidates)==1 else None
    if label is None and len(candidates)>1:
        distances=sorted(candidates,key=lambda label:abs(label.center[1-axis]-height))
        if abs(distances[1].center[1-axis]-height)-abs(distances[0].center[1-axis]-height)>.55:
            label=distances[0]
    if label is None:
        return None
    l,b,r,t=label.box
    owned={e.dxf.handle for e in label.entities}
    if any(e not in owned and l-.35<=(x0+x1)/2<=r+.35 and b-.65<= (y0+y1)/2<=t+.65
           for (x0,y0,x1,y1),e in text_boxes):
        return None
    return label


def label_crop(axis,height,gap,size,text_boxes):
    if not gap or not .65<=gap[1]-gap[0]<=22:
        return None
    w=min(5.0,max(1.3,size*(3.6 if axis else 1.8)))
    lo,hi=gap
    # Stay inside the line break so OCR sees the glyphs without the stubs.
    box=(height-w,lo+.03,height+w,hi-.03) if axis else (lo+.03,height-w,hi-.03,height+w)
    l,b,r,t=box
    if any(x1>l and x0<r and y1>b and y0<t for (x0,y0,x1,y1),_ in text_boxes):
        return None
    return box


def outlined_crops(mark,gap,extensions,text_boxes):
    axis,height,size=mark.axis,mark.height,mark.arrow_size
    if box:=label_crop(axis,height,gap,size,text_boxes):
        yield box,True
        if axis:
            l,b,r,t=box
            yield (l-.9*size,b,r+.7*size,t),False
    lo,hi=mark.ends
    middle=(lo+hi)/2
    half=min((hi-lo)/2,max(1.25,5.5*size),8)
    bands=[(middle-half,middle+half)]
    if gap and gap[1]-gap[0]>=.55:
        bands[0]=(gap[0]+.025,gap[1]-.025)
    bands.extend((line.lo+.03,line.hi-.03) for line in extensions if .65<=line.hi-line.lo<=16)
    reach=min(5,max(1.25,3.6*size))
    candidates=[]
    for left,right in bands:
        for low,high in ((height-reach,height-.055),(height+.055,height+reach)):
            box=(low,left,high,right) if axis else (left,low,right,high)
            l,b,r,t=box
            if not any(x1>l and x0<r and y1>b and y0<t for (x0,y0,x1,y1),_ in text_boxes):
                candidates.append(box)
    for box in dict.fromkeys(candidates):
        yield box,False


def label_from_outline(mark,crop,recognized,ink,turn):
    text,box=recognized
    l,b,r,t=crop
    x,y,u,v=box
    if not (l-.10<=x<=u<=r+.10 and b-.10<=y<=v<=t+.10):
        return None
    own={e.dxf.handle for e in mark.strokes}
    padding=min(.18,.23*min(u-x,v-y))
    glyphs=[e for e in ink_in_box(ink,box,padding) if e.dxf.handle not in own]
    if not glyphs or re.search(r'(?<![\d.])0\d+',text):
        return None
    if label:=parse_label(text,box,glyphs):
        label.vertical_text=bool(turn)
        return label
    return None


def vector_alternatives(mark,box,ink,turn):
    own={e.dxf.handle for e in mark.strokes}
    glyphs=[e for e in ink_in_box(ink,box,.08) if e.dxf.handle not in own]
    rows=[]
    for values,entities in stroke_numbers(glyphs,mark.arrow_size,turn):
        bounds=bbox.extents(entities,fast=True)
        if not bounds.has_data:
            continue
        bounds_mm=(*Vec2(bounds.extmin),*Vec2(bounds.extmax))
        # Require an actual plotted number. A leading zero in a multi-digit
        # integer often comes from a misread diameter circle or datum symbol.
        labels=[(cost,label) for cost,text in values
                if not re.search(r'(?<![\d.])0\d+',text)
                and (label:=parse_label(text,bounds_mm,entities))]
        if labels:
            rows.append((bounds_mm,labels))
    readings=[]
    for i,(box,labels) in enumerate(rows):
        readings.extend(labels)
        if turn:
            continue
        for _,lower in rows[i+1:]:
            for lower_cost,lo in labels:
                for upper_cost,hi in lower:
                    if abs(hi.center.x-lo.center.x)>.55:
                        continue
                    merged=limit_label(hi,lo,(min(hi.box[0],lo.box[0]),min(hi.box[1],lo.box[1]),
                                              max(hi.box[2],lo.box[2]),max(hi.box[3],lo.box[3])),
                                       hi.entities+lo.entities)
                    if merged:
                        readings.append(((lower_cost+upper_cost)/2,merged))
    for cost,label in readings:
        label.vertical_text=bool(turn)
        yield cost,label


def _key(label):
    return label.value,label.diameter,label.limits,label.deviation


def _corroborated_scales(candidates, vectors):
    by_page=defaultdict(list)
    for idx,options in vectors.items():
        mark=candidates[idx][0]
        span=mark.ends[1]-mark.ends[0]
        for cost,label,_ in options:
            ratio=span/label.value
            if .04<=ratio<=30 and cost<=.055:
                by_page[mark.page].append((ratio,idx,label.value,cost))
    scales={}
    for page,rows in by_page.items():
        rows.sort()
        samples=[]
        left=0
        for right,row in enumerate(rows):
            ratio=row[0]
            while rows[left][0]<ratio*.9975:
                left+=1
            nearby=rows[left:right+1]
            witnesses={}
            for item in nearby:
                _,index,_,cost=item
                if index not in witnesses or cost<witnesses[index][3]:
                    witnesses[index]=item
            distinct={round(item[2],3) for item in witnesses.values()}
            if len(distinct)>=3:
                selected=list(witnesses.values())
                scale=median(item[0] for item in selected)
                loss=sum(item[3]+abs(item[0]-scale)/scale for item in selected)/len(selected)
                samples.append((-len(distinct),loss,scale))
        merged=[]
        for _,_,scale in sorted(samples):
            if all(abs(anchor-scale)>.004*scale for anchor in merged):
                merged.append(scale)
        scales[page]=merged
    return scales


def outline_readouts(pages, candidates, stats):
    requests=[]
    vectors={}
    for idx,(mark,boxes,ink,_,_) in enumerate(candidates):
        by_label={}
        for box,primary in boxes:
            if not ink_in_box(ink,box,.035):
                continue
            for turn in ((0,90,-90) if mark.axis else (0,)):
                requests.append((idx,box,primary,turn))
                for cost,label in vector_alternatives(mark,box,ink,turn):
                    key=_key(label)
                    rank=cost-(.005 if primary else 0)
                    if key not in by_label or rank<by_label[key][0]:
                        by_label[key]=(rank,label,primary)
        if by_label:
            vectors[idx]=list(by_label.values())
    scales=_corroborated_scales(candidates,vectors)
    accepted=set()
    for idx,options in vectors.items():
        mark,_,_,extra,outside=candidates[idx]
        span=mark.ends[1]-mark.ends[0]
        fitted=[]
        for cost,label,_ in options:
            for scale in scales.get(mark.page,()):
                drift=abs(span-label.value*scale)
                if drift<=max(.012,.0016*span):
                    fitted.append((round(drift/span,6)+cost,label,scale))
        fitted.sort(key=lambda row:row[0])
        if not fitted:
            continue
        rank,label,scale=fitted[0]
        if any(_key(other)!=_key(label) and other_rank-rank<.012 for other_rank,other,_ in fitted[1:]):
            continue
        label.scale_hint=scale
        mark.label=label
        append_readout_extensions(mark,extra,outside)
        mark.strokes.extend(label.entities)
        stats['vectorReadouts']+=1
        accepted.add(idx)
        yield mark
    requests=[row for row in requests if row[0] not in accepted]
    found=defaultdict(list)
    for start in range(0,len(requests),80):
        chunk=requests[start:start+80]
        recognized=read_outlined_labels(pages,[(candidates[idx][0].page,box,turn) for idx,box,_,turn in chunk])
        for key,result in recognized.items():
            idx,box,primary,turn=chunk[key]
            mark,_,ink,_,_=candidates[idx]
            if label:=label_from_outline(mark,box,result,ink,turn):
                found[idx].append((label,primary))
    for idx,options in found.items():
        mark,_,_,extra,outside=candidates[idx]
        # A dimension line break is stronger position evidence than text in
        # a nearby band. Preserve disagreeing readings for engineering review.
        primary=[label for label,core in options if core]
        pool=primary or [label for label,_ in options]
        identities={(q.value,q.diameter,q.limits,q.deviation) for q in pool}
        if len(identities)!=1:
            if mark.review is not None:
                mark.review['alternatives']=sorted({q.text for q in pool})
                mark.review['reason']='ambiguousOutlineText'
            continue
        label=max(pool,key=lambda q:len(set(e.dxf.handle for e in q.entities)))
        mark.label=label
        append_readout_extensions(mark,extra,outside)
        mark.strokes.extend(label.entities)
        stats['outlinedReadouts']+=1
        yield mark


def linear_witnesses(arrows,lines,ink):
    for axis, groups in enumerate(arrows):
        for bucket, items in groups.items():
            others = sorted((r for i in range(bucket-1,bucket+2) for r in groups.get(i, ())),
                            key=lambda item:item.tip[axis])
            coordinates = [arrow.tip[axis] for arrow in others]
            for start in items:
                lo, height = start.tip[axis], start.tip[1-axis]
                for stop in others[bisect_right(coordinates,lo+.45):]:
                    hi=stop.tip[axis]
                    if abs(stop.tip[1-axis]-height)>ALIGN or start.direction.dot(stop.direction)>-.98:
                        continue
                    size = (start.length+stop.length)/2
                    drawn = line_parts(lines[axis],lo,hi,height,size)
                    if not drawn:
                        continue
                    a=extensions(lines[1-axis],lo,height,size)
                    b=extensions(lines[1-axis],hi,height,size)
                    if not a or not b or (a[0]-height)*(b[0]-height)<=0:
                        continue
                    old,gap=drawn
                    extra=[line for line in near(lines[axis],height) if abs(line.height-height)<=ALIGN
                           and ((abs(line.hi-lo)<=ALIGN and line.lo<lo-.55)
                                or (abs(line.lo-hi)<=ALIGN and line.hi>hi+.55))]
                    strokes=arrow_strokes(start,ink)+arrow_strokes(stop,ink)+old+a[1]+b[1]
                    outside=start.direction[axis]<-.9 and stop.direction[axis]>.9
                    yield Mark(0,axis,height,(lo,hi),(a[0],b[0]),None,strokes,size),gap,extra,outside


def discover_dimensions(space, pages, options):
    marks=[]
    stats=Counter()
    outlined=[]
    geometrical=[]
    review=options.get('dimension_review')
    text=pdf_text_runs(pages)
    for page in pages:
        if options.get('page') and options['page']!=page['page']:
            continue
        arrows, lines, labels, text_boxes, ink = collect_evidence(space,page,options.get('region'),text.get(page['page'],()))
        for mark,gap,extra,outside_arrows in linear_witnesses(arrows,lines,ink):
            mark.page=page['page']
            axis,height,size=mark.axis,mark.height,mark.arrow_size
            lo,hi=mark.ends
            if review is not None:
                mid=(lo+hi)/2
                mark.review=dict(page=mark.page,kind='linear',pointMm=[mid-page['x'],height] if not axis
                                 else [height-page['x'],mid],axis=axis,paperSpanMm=hi-lo,
                                 status='pending',reason='unreadReadout')
                review.append(mark.review)
            stats['witnessed']+=1
            label=dimension_label(labels,text_boxes,axis,lo,hi,height,gap,extra)
            if label:
                mark.label=label
                append_readout_extensions(mark,extra,outside_arrows)
            geometrical.extend(mark.strokes)
            geometrical.extend(mark.readout_extensions)
            if label:
                mark.strokes.extend(label.entities)
                marks.append(mark)
            else:
                boxes=list(outlined_crops(mark,gap,extra,text_boxes))
                if boxes:
                    outlined.append((mark,boxes,ink,extra,outside_arrows))
    recovered=list(outline_readouts(pages,outlined,stats))
    geometrical.extend(e for mark in recovered for e in mark.readout_extensions)
    marks.extend(recovered)
    for mark in marks:
        if mark.review is not None:
            page=pages[mark.page-1]
            l,b,r,t=mark.label.box
            mark.review.update(sourceText=mark.label.text,reason='unmatchedGeometry',
                               labelBoxMm=[l-page['x'],b,r-page['x'],t])
    stats['unreadOrAmbiguousLabel']=stats['witnessed']-len(marks)
    shared = Counter(e.dxf.handle for mark in marks for e in set(mark.label.entities))
    # Multiple dimensions can share an extension line. Only conflicting
    # ownership of a readout makes the proposed interpretation ambiguous.
    unique = [mark for mark in marks if all(shared[e.dxf.handle]==1 for e in mark.label.entities)]
    stats['ambiguousStrokes']+=len(marks)-len(unique)
    for mark in marks:
        if mark.review is not None and any(shared[e.dxf.handle]>1 for e in mark.label.entities):
            mark.review['reason']='sharedReadout'
    reserved={e.dxf.handle for e in geometrical}
    reserved.update(e.dxf.handle for mark in unique for e in mark.strokes)
    excluded=options.get('dimension_handles')
    if excluded is not None:
        excluded.update(reserved)
    stats['reservedAnnotationStrokes']=len(reserved)
    return unique,stats


def append_readout_extensions(mark, extra, outside_arrows):
    axis,height,size=mark.axis,mark.height,mark.arrow_size
    lo,hi=mark.ends
    along=mark.label.center[axis]
    toward=[line for line in extra if line.lo-.75<along<line.hi+.75]
    mark.readout_extensions=tuple(line.entity for line in toward
        if is_readout_extension(((line.lo,line.height),(line.hi,line.height)) if not axis
            else ((line.height,line.lo),(line.height,line.hi)),axis,lo,hi,height,mark.label.center))
    mark.strokes=[entity for entity in mark.strokes if entity not in mark.readout_extensions]
    mark.strokes.extend(line.entity for line in extra if line.entity not in mark.readout_extensions
                       and (line in toward or (outside_arrows and line.hi-line.lo<3*size)))


def physical_edges(builder, coverage):
    coords=defaultdict(dict)
    for row in builder.bind_vertices:
        if row.get('dimensionGuide'):
            continue
        coords[row['handle']][row['edge']+row['endpoint']]=tuple(
            f"({row['a'+axis]:.10g})+({row['f'+axis]})" if row['f'+axis] else row['a'+axis]+row['v'+axis]
            for axis in 'xy')
    by_page=defaultdict(list)
    for row in [*coverage.get('bound',()), *coverage.get('discovered',())]:
        edges=[]
        for handle in row.get('handles',[row.get('handle')]):
            entity=builder.doc.entitydb.get(handle)
            if not entity or entity.dxftype()!='LWPOLYLINE' or handle not in coords:
                continue
            points=[Vec2(p) for p in entity.get_points('xy')]
            for i in range(len(points) if entity.closed else len(points)-1):
                j=(i+1)%len(points)
                if i in coords[handle] and j in coords[handle] and points[i].distance(points[j])>.006:
                    edges.append((points[i],points[j],coords[handle][i],coords[handle][j]))
        if edges:
            x0,y0,x1,y1=row['boundsMm']
            if 'handle' in row:
                x1+=x0
                y1+=y0
            by_page[row['page']].append(((x0,y0,x1,y1),edges,row))
    return by_page


def interpolate(start, stop, t):
    if t<=.00001 or start==stop:
        return start
    if t>=.99999:
        return stop
    return f"({1-t:.10g})*({start})+({t:.10g})*({stop})"


def witness(mark, i, edges):
    axis=mark.axis
    along,cross=mark.ends[i],mark.feet[i]
    outward=math.copysign(1,cross-mark.height)
    gap=max(.28,min(2.0,1.65*mark.arrow_size))
    choices=[]
    for a,b,p,q in edges:
        span=b[axis]-a[axis]
        if abs(span)>.001:
            t=(along-a[axis])/span
            if not -ALIGN/abs(span)<=t<=1+ALIGN/abs(span):
                continue
            t=max(0,min(1,t))
            # Arrow positions in imported PDFs can differ from the witness
            # vertex by a small fraction of the PDF coordinate grid.
            if abs(a[axis]-along)<=.008:
                t=0
            elif abs(b[axis]-along)<=.008:
                t=1
        else:
            if abs(a[axis]-along)>ALIGN:
                continue
            t=(cross-a[1-axis])/(b[1-axis]-a[1-axis])
            if 0<t<1:
                # A foot landing in the middle of a collinear edge is weak
                # evidence unless the perpendicular support also reaches it.
                continue
            t=float(t>=1)
        point=a.lerp(b,t)
        signed=(point[1-axis]-cross)*outward
        if abs(point[axis]-along)<=ALIGN and -.065<=signed<=gap:
            coords=tuple(interpolate(x,y,t) for x,y in zip(p,q))
            choices.append((abs(signed),point,coords))
    if not choices:
        return None
    nearest=min(choices,key=lambda choice:choice[0])
    if any(c[0]<=nearest[0]+.07 and c[1].distance(nearest[1])>.07 for c in choices):
        return None
    return nearest[1:]


def separate_bore_witnesses(mark, features):
    """Find each bore witness when the section consists of two material outlines."""
    sides=[]
    axis=mark.axis
    for index in range(2):
        found=[]
        for limits,edges,row in features:
            if not limits[axis]-.08<=mark.ends[index]<=limits[axis+2]+.08:
                continue
            if hit:=witness(mark,index,edges):
                found.append((limits,row,hit))
        if len(found)!=1:
            return None
        sides.append(found[0])
    (lo, row, a), (hi, _, b)=sides
    limits=(min(lo[0],hi[0]),min(lo[1],hi[1]),max(lo[2],hi[2]),max(lo[3],hi[3]))
    return limits,row,a,b


def bind_source_limits(builder,name,limits,mutations):
    upper,lower=limits
    if record:=builder.tol_vars.get(name):
        return record if (record.get('max'),record.get('min'))==limits else None
    midpoint=(upper+lower)/2
    if abs(builder.env[name]-midpoint)>.001 or any(name+s in builder.env for s in ('_Min','_Max')):
        return None
    index=next(i for i,var in enumerate(builder.vars_list) if var['name']==name)
    variable=builder.vars_list[index]
    if 'expr' in variable or ('Tol_State' in builder.env and not builder._has_tol_state):
        return None
    # Keep formula declaration order for every existing driven coordinate.
    builder.vars_list.pop(index)
    del builder.env[name]
    split=len(builder.vars_list)
    builder.add_tol_var(name,'limits',min_val=lower,max_val=upper)
    additions=builder.vars_list[split:]
    del builder.vars_list[split:]
    builder.vars_list[index:index]=additions
    record=builder.tol_vars[name]
    delta=mutations.pop(name)-midpoint
    mutations[record['max_var']]=upper+delta
    mutations[record['min_var']]=lower+delta
    return record


def add_contour_junction(builder, pages, marks, coverage, mutations, reserved):
    """Keep short source edges attached to a witnessed machining transition."""
    physical=physical_edges(builder,coverage)
    used={e.dxf.handle for mark in marks for e in mark.strokes}|reserved
    source=[]
    for entity in builder.msp.query('LINE LWPOLYLINE'):
        if entity.dxf.handle in used or (entity.dxftype()=='LWPOLYLINE' and len(entity)>12):
            continue
        trace=read_stroke(entity)
        if trace and not trace.closed and not trace.curved and trace.flats:
            source.append(trace)
    for mark in marks:
        if mark.label.diameter or not mark.label.deviation or not .4<mark.ends[1]-mark.ends[0]<12:
            continue
        scale=resolve_scale(pages[mark.page-1],mark.label.box)[0]
        if abs(mark.ends[1]-mark.ends[0]-mark.label.value*scale)>.045:
            continue
        for bounds,edges,row in physical[mark.page]:
            if not row.get('sourceLayer') or not all(bounds[mark.axis]-.08<=u<=bounds[mark.axis+2]+.08 for u in mark.ends):
                continue
            feet=[witness(mark,i,edges) for i in range(2)]
            if sum(foot is None for foot in feet)!=1:
                continue
            idx=feet.index(None)
            axis=mark.axis
            target=Vec2(mark.ends[idx],mark.feet[idx]) if not axis else Vec2(mark.feet[idx],mark.ends[idx])
            candidates=[]
            for trace in source:
                entity=trace.entities[0]
                if (not entity.is_alive or entity.dxf.layer!=row['sourceLayer']
                        or entity.dxf.get('lineweight',-1)!=row['lineweight']):
                    continue
                for p,q in ((trace.points[0],trace.points[-1]),(trace.points[-1],trace.points[0])):
                    if p.distance(target)<.022 and q.distance(target)>.20:
                        candidates.append((trace,p,q))
            if len(candidates)!=2:
                continue
            (left,p,q),(right,r,s)=candidates
            if p.distance(r)>.018 or abs((q-p).normalize().det((s-r).normalize()))<.32:
                continue
            vertices=[v for a,b,*_ in edges for v in (a,b)]
            if not any(q.distance(v)<.18 or s.distance(v)<.18 for v in vertices):
                continue
            name=f"P{mark.page}_WitnessStation{len(builder.vars_list)+1}"
            builder.add_var(name,p[axis])
            mutations[name]=p[axis]+.035
            row['parameters'][name]='尺寸界线端点'
            for trace in (left,right):
                coords=[tuple(name if j==axis and abs(value-p[axis])<.02 else value
                              for j,value in enumerate(point)) for point in trace.points]
                entity=trace.entities[0]
                handle=builder.add_param_polyline(coords,0,0,1,(bounds[0]-20,bounds[1]-20),closed=False,
                                                  lineweight=entity.dxf.get('lineweight',-1))
                put_style(builder,handle,trace.entities)
                row['handles'].append(handle)
            break


def pending_dimension(mark, stats, reason):
    stats[reason]+=1
    if mark.review is not None:
        mark.review['reason']=reason


def bind_automatic_dimensions(builder, pages, marks, coverage, mutations, stats, bore_candidates=None, reserved=()):
    preserved_extensions={e.dxf.handle for mark in marks for e in mark.readout_extensions}
    add_contour_junction(builder,pages,marks,coverage,mutations,set(reserved))
    physical=physical_edges(builder,coverage)
    bore_candidates=bore_candidates or {}
    matches=[]
    for mark in marks:
        if not all(entity.is_alive for entity in mark.strokes):
            pending_dimension(mark,stats,'overlappingGeometry')
            continue
        candidates=[]
        for limits,edges,row in physical[mark.page]:
            if not all(limits[mark.axis]-.08<=end<=limits[mark.axis+2]+.08 for end in mark.ends):
                continue
            if not all(limits[1-mark.axis]-2<=end<=limits[3-mark.axis]+2 for end in mark.feet):
                continue
            a,b=(witness(mark,i,edges) for i in range(2))
            if a and b:
                candidates.append((limits,row,a,b))
        if not candidates and id(mark) in bore_candidates:
            pair=separate_bore_witnesses(mark,physical[mark.page])
            if pair:
                candidates.append(pair)
        if len(candidates)!=1:
            pending_dimension(mark,stats,'unmatchedGeometry')
            continue
        matches.append((mark,*candidates[0]))

    # A scale read from the drawing takes precedence. With no printed scale,
    # two independent spans can corroborate a local factor for one feature.
    ratios=defaultdict(list)
    for mark,_,row,a,b in matches:
        ratios[id(row)].append((mark.axis, (b[0][mark.axis]-a[0][mark.axis])/mark.label.value))
    output=[]
    extension_claims=[]
    test_names=set(mutations)
    adjusted={**builder.env,**mutations}
    for var in builder.vars_list:
        if 'expr' in var:
            adjusted[var['name']]=eval_expr(var['expr'],adjusted)
    design_names=set()
    bore_models=[]
    driven_diameters={}
    driven_bores={}
    driven_stations=set()
    for mark,limits,row,a,b in sorted(matches,key=lambda item:(item[0].axis,item[0].ends[1]-item[0].ends[0])):
        label=mark.label
        axis=mark.axis
        measured=b[0][axis]-a[0][axis]
        page=pages[mark.page-1]
        scale,note=resolve_scale(page,limits)
        if not note and applicable_scale_notes(page,limits):
            pending_dimension(mark,stats,'uncertainScale')
            continue
        design_value=label.value+(sum(label.deviation)/2 if label.deviation else 0)
        if (not note and label.scale_hint and
                abs(measured-design_value*label.scale_hint)<=max(.012,.0022*measured)):
            scale=measured/design_value
        if label.deviation or label.suffix:
            matches_value=lambda factor: abs(measured-design_value*factor)<=.045
        elif label.limits:
            matches_value=lambda factor: abs(measured/factor-label.value)<=.001
        else:
            matches_value=lambda factor: round(measured/factor,label.precision)==label.value
        if not note and not matches_value(scale):
            series=ratios[id(row)]
            factor=median(r for _,r in series)
            if len({i for i,_ in series})==2 and all(abs(r-factor)<.0015*factor for _,r in series):
                scale=measured/label.value
            elif label.deviation:
                nearby=[n for n in page.get('scaleNotes',[]) if n['scale'] and matches_value(n['scale'])
                        and math.hypot(limits[0]-page['x']-n['x'],limits[1]-n['y'])<55]
                if len({n['scale'] for n in nearby})==1:
                    scale=nearby[0]['scale']
        bores=bore_candidates.get(id(mark),())
        if bores:
            scale=bores[0]['scale']
        if not .001<=scale<=1000 or not matches_value(scale):
            pending_dimension(mark,stats,'unmatchedValue')
            continue
        expr=f"(({b[1][axis]})-({a[1][axis]}))/{scale:.12g}"
        affected=[name for name in (*row['parameters'],*row.get('steps',{}))
                  if name in test_names and re.search(r"\b"+re.escape(name)+r"\b",expr)]
        trial = eval_expr(expr,adjusted)
        if not bores and (not affected or (not (label.deviation or label.suffix) and abs(trial-measured/scale)<.0001)):
            pending_dimension(mark,stats,'unchangedReadout')
            continue
        direct=affected[0] if (len(affected)==1 and abs(builder.env[affected[0]]-measured/scale)<.002
                              and abs(adjusted[affected[0]]-trial)<.002) else None
        tolerance={}
        role='BoreDiameter' if bores else 'Diameter' if label.diameter else 'Length'
        name=f'P{mark.page}_{role}{len(design_names)+1}'
        expressions=(a[1],b[1])
        # Toleranced readings are design controls. Reuse the actual station
        # degrees of freedom and solve for a station rather than adding an
        # isolated number which only moves the annotation.
        if bores:
            current=bores[0]
            center=sum(current['walls'])/2
            shared=(tuple(sorted((z['page'],z['axis'],z['span'],z['walls']) for z in bores)),label.value,label.deviation)
            if shared in driven_bores:
                name,tolerance=driven_bores[shared]
            else:
                bore_witnesses=move_bore_walls(builder,name,bores,design_value)
                if not bore_witnesses:
                    pending_dimension(mark,stats,'unmatchedBoreWalls')
                    continue
                tolerance=new_control(builder,name,label,mutations,step=.08)
                design_names.add(name)
                bore_models.append(dict(parameter=name,walls=bore_witnesses))
                driven_bores[shared]=(name,tolerance)
            expressions=tuple(tuple(f'({center:.12g})+({sign*scale/2:.12g})*{name}' if i==axis else coordinate
                                    for i,coordinate in enumerate(point))
                              for point,sign in zip(expressions,(-1,1)))
            direct=name
            affected=[name]
            expr=name
        elif label.deviation or label.suffix:
            eligible=set(affected)&mutations.keys()
            center=(a[0][axis]+b[0][axis])/2
            signature=(row.get('view'),axis,round(a[0][axis],2),round(b[0][axis],2),label.value,label.deviation)
            if label.diameter and signature in driven_diameters:
                direct,tolerance=driven_diameters[signature]
            else:
                changes={}
                if label.diameter:
                    for point,sign in zip(expressions,(-1,1)):
                        coordinate=expand_driven_controls(str(point[axis]),builder,driven_stations)
                        values=affine_controls(coordinate,builder,eligible)
                        if not values:
                            break
                        driven,weight=max(values,key=lambda x:abs(x[1]))
                        changes[driven]=f'(({center:.12g})+({sign*scale/2:.12g})*{name}-({without_control(coordinate,driven)}))/{weight:.12g}'
                        eligible.remove(driven)
                    if len(changes)!=2:
                        changes={}
                if not changes:
                    expanded=expand_driven_controls(expr,builder,driven_stations)
                    values=affine_controls(expanded,builder,eligible)
                    by_name=dict(values)
                    # Prefer the farther extension so a chain retains its
                    # common manufacturing datum.
                    preferred=[(key,by_name[key]) for key,_ in affine_controls(str(b[1][axis]),builder,eligible)
                               if key in by_name and abs(by_name[key])>=.4/max(scale,1)]
                    if preferred or values:
                        driven,weight=max(preferred or values,key=lambda pair:abs(pair[1]))
                        changes[driven]=f'({name}-({without_control(expanded,driven)}))/{weight:.12g}'
                if not changes:
                    pending_dimension(mark,stats,'unmatchedToleranceControls')
                    continue
                tolerance=register_driven_size(builder,name,label,mutations,changes,step=min(.08,.38*design_value))
                if tolerance is None:
                    pending_dimension(mark,stats,'unmatchedToleranceControls')
                    continue
                direct=name
                design_names.add(name)
                driven_stations.update(changes)
                if label.diameter:
                    driven_diameters[signature]=(direct,tolerance)
            affected=[direct]
        elif label.limits:
            record=bind_source_limits(builder,direct,label.limits,mutations) if direct else None
            if record is None:
                pending_dimension(mark,stats,'unmatchedLimits')
                continue
            tolerance['limits']=[record['max_var'],record['min_var']]
        elif label.scale_hint and direct is None:
            # A plot may be rescaled without scaling the printed labels.
            # Expose the printed dimension and solve an existing station
            # rather than publishing that station's paper-space value.
            coefficients=affine_controls(expr,builder,set(affected)&mutations.keys())
            if not coefficients:
                pending_dimension(mark,stats,'unchangedReadout')
                continue
            driven,weight=max(coefficients,key=lambda pair:abs(pair[1]))
            equation=f'({name}-({without_control(expr,driven)}))/{weight:.12g}'
            if register_driven_size(builder,name,label,mutations,{driven:equation},step=.08) is None:
                pending_dimension(mark,stats,'unchangedReadout')
                continue
            direct=name
            affected=[name]
            design_names.add(name)
            driven_stations.add(driven)
        elif direct and abs(builder.env[direct]-label.value)<=.00005:
            # PDFIMPORT can place a vertex a few millionths of a millimetre
            # away from the printed nominal. Seed a directly measured control
            # from the nominal when the solved dimension agrees at that value.
            value=label.value
            if builder.env[direct]!=value and abs(eval_expr(expr,{**builder.env,direct:value})-value)<.000001:
                variable=next(var for var in builder.vars_list if var['name']==direct)
                variable['value']=builder.env[direct]=value
                refresh_variables(builder)
        p1,p2=(tuple(f"({value})/{scale:.12g}" if isinstance(value,str) else value/scale for value in point)
               for point in expressions)
        base=[0.0,0.0]
        base[1-axis]=mark.height/scale
        l,bot,r,t=label.box
        size=min(mark.arrow_size,measured/4)
        text_size=(.63 if label.deviation else .42 if tolerance else .72)*min(r-l,t-bot)
        prefix=(label.markers+' ' if label.markers else '')+('%%c ' if label.diameter else '')
        handle=builder.add_param_linear_dim(
            p1,p2,tuple(base),0,0,scale,(min(limits[0],l)-15,min(limits[1],bot)-15),
            vertical=bool(axis),text=prefix+'<>'+label.suffix,dimdec=label.precision,
            dimtxt=max(.25,text_size),dimasz=size,text_pos=tuple(c/scale for c in label.center),
            horizontal_text=not label.vertical_text,dimtmove=2,dimtofl=1,dimension_guide=True,
            tol_param=direct if tolerance else None,dimtdec=label.tolerance_precision,
            nominal_deviation_prefix=prefix if label.deviation else None,
            decimal_separator=',' if ',' in label.text else '.')
        retained=sorted(e.dxf.handle for e in mark.readout_extensions)
        guides=builder.bind_vertices[-2:]
        old=hide_source_strokes(builder,(e for e in mark.strokes if e.dxf.handle not in preserved_extensions))
        stats['retainedReadoutExtensions']+=len(retained)
        selection=set_annotation_group(builder,handle,retained)
        if not tolerance:
            track_readout_precision(builder,handle,label.precision)
        output.append(dict(handle=handle,parameter=affected[0],parameters=affected,view=row.get('view') or f"P{mark.page}",
                           page=mark.page,scale=scale,precision=label.precision,box=list(label.box),multiplier=1,
                           directControl=direct,
                           projection=expr,sourceText=label.text,wholeDimension=True,automatic=True,hiddenSourceHandles=old,
                           deviationPrecision=label.tolerance_precision,
                           replacedStrokes=len(old),retainedReadoutExtensions=retained,adaptivePrecision=not tolerance,
                           **selection,**tolerance))
        if retained:
            extension_claims.append((output[-1],axis,guides))
        if mark.review is not None:
            mark.review.update(status='candidate',reason='awaitingReload',dimensionHandle=handle,
                               parameters=affected,scale=scale,view=output[-1]['view'])
    bind_readout_extensions(builder,extension_claims)
    stats['wholeDimensions']=len(output)
    coverage['boreModels']=bore_models
    coverage['sourceDesignNames']=sorted(design_names)
    return output
