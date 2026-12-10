"""Match through-bore walls and their corresponding sectional projections."""
from collections import defaultdict
from bisect import bisect_left,bisect_right
from dataclasses import dataclass
import math

from drawing_topology import read_stroke


@dataclass(frozen=True)
class Segment:
    start: float
    stop: float
    level: float


def section_segments(space,pages,reserved):
    result=defaultdict(list)
    for entity in space.query('LINE LWPOLYLINE'):
        if entity.dxf.handle in reserved or (entity.dxftype()=='LWPOLYLINE' and len(entity)!=2):
            continue
        trace=read_stroke(entity)
        if not trace or trace.closed or len(trace.points)!=2:
            continue
        a,b=trace.points
        axis=int(abs(b.x-a.x)>abs(b.y-a.y))
        if abs(b[axis]-a[axis])>.035 or abs(b[1-axis]-a[1-axis])<1.2:
            continue
        page=next((p for p in pages if p['x']-.01<=min(a.x,b.x) and max(a.x,b.x)<=p['x']+p['widthMm']+.01),None)
        if page:
            start,end=sorted((a[1-axis],b[1-axis]))
            result[page['page'],axis].append(Segment(start,end,(a[axis]+b[axis])/2))
    return result


def through_wall_pairs(segments, diameter):
    long=[seg for seg in segments if seg.stop-seg.start>=2*diameter]
    ordered=sorted(long,key=lambda seg:seg.level)
    levels=[seg.level for seg in ordered]
    material=sorted(segments,key=lambda seg:seg.level)
    material_levels=[seg.level for seg in material]

    def band(items, coordinates, low, high):
        return items[bisect_left(coordinates,low):bisect_right(coordinates,high)]

    seen=set()
    for lo in long:
        target=lo.level+diameter
        for hi in band(ordered,levels,target-.09,target+.09):
            radius=hi.level-lo.level
            if abs(radius-diameter)>.09 or max(abs(lo.start-hi.start),abs(lo.stop-hi.stop))>.10:
                continue
            center=(lo.level+hi.level)/2
            start,stop=(lo.start+hi.start)/2,(lo.stop+hi.stop)/2
            if not any(abs(s.level-center)<.10 and s.start<start-.25 and s.stop>stop+.25
                       for s in band(ordered,levels,center-.10,center+.10)):
                continue
            # Material boundaries outside both walls distinguish an internal
            # bore from an equally long pair of outside lands.
            def supported(a,b):
                return any(.51*diameter<abs(seg.level-center)<3*diameter
                           and min(seg.stop,stop)-max(seg.start,start)>min(5,.25*diameter)
                           for seg in band(material,material_levels,a,b))
            if (not supported(center-3*diameter,center-.51*diameter)
                    or not supported(center+.51*diameter,center+3*diameter)):
                continue
            key=tuple(round(v,2) for v in (start,stop,lo.level,hi.level))
            if key not in seen:
                seen.add(key)
                yield (start,stop),(lo.level,hi.level)


def detect_bores(space,pages,marks,reserved):
    segments=section_segments(space,pages,reserved)
    detected={}
    for mark in marks:
        if not mark.label.diameter:
            continue
        apparent=mark.ends[1]-mark.ends[0]
        if apparent<.30:
            continue
        scale=apparent/mark.label.value
        families=list(through_wall_pairs(segments.get((mark.page,mark.axis),()),apparent))
        evidence=[]
        # PDF dimension witnesses start a small distance from the wall they
        # reference. Keep that gap bounded by the size of the source arrows.
        gap=max(.08,min(2.0,1.5*mark.arrow_size))
        for i,(span,walls) in enumerate(families):
            if (max(abs(a-b) for a,b in zip(walls,mark.ends,strict=True))<.065
                    and all(span[0]-gap<=w<=span[1]+gap for w in mark.feet)):
                evidence.append((i,span,walls))
        if len(evidence)!=1:
            continue
        index,span,walls=evidence[0]
        # The matching size must also agree with the view's scale. Refine only
        # to a nearby drafting ratio so import quantization cannot encode the
        # actual nominal diameter as an arbitrary per-view scale.
        near_scale=min((.05,.1,.2,.25,.5,1,2,2.5,4,5,8,10,20),key=lambda x:abs(math.log(x/scale)))
        if abs(apparent-near_scale*mark.label.value)>.075:
            continue
        group=[dict(page=mark.page,axis=mark.axis,span=span,walls=walls,scale=near_scale)]
        for i,(other_span,other_walls) in enumerate(families):
            if (i==index or max(abs(a-b) for a,b in zip(span,other_span,strict=True))>.12
                    or abs(sum(other_walls)-sum(walls))<4*apparent):
                continue
            group.append(dict(page=mark.page,axis=mark.axis,span=other_span,walls=other_walls,scale=near_scale))
        detected[id(mark)]=group
    return detected
