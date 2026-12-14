"""Recover original annotation geometry for a recipe that already proves the readout."""
from collections import defaultdict
from dataclasses import dataclass
from math import floor
import re

from ezdxf.math import Vec2

from automatic_dimensions import (ALIGN, Label, Mark, append_readout_extensions, arrow_from,
                                  arrow_strokes, collect_evidence, linear_witnesses, near)
from drawing_topology import read_stroke


@dataclass
class Evidence:
    strokes: tuple
    mark: object = None
    retained: tuple = ()
    witness: object = None


def _cell(point):
    return (floor(point.x/.04), floor(point.y/.04))


def _near(index,point):
    x,y=_cell(point)
    for i in range(x-1,x+2):
        for j in range(y-1,y+2):
            yield from index.get((i,j),())


class LeaderPaths:
    def __init__(self,entities):
        self.lines=[]
        self.ends=defaultdict(list)
        self.arrows=defaultdict(list)
        for entity in entities:
            if entity.dxftype()=='SOLID':
                points=list(dict.fromkeys(Vec2(v) for v in entity.vertices()))
            else:
                trace=read_stroke(entity)
                if not trace or trace.curved:
                    continue
                points=trace.points
                if len(points)==4 and points[0].distance(points[-1])<.003:
                    points=points[:-1]
            if found:=arrow_from([entity],points,orthogonal=False):
                arrow=found[1]
                self.arrows[_cell(arrow.tip)].append(arrow)
            if len(points)==2 and points[0].distance(points[1])>=.22:
                a,b=points
                self.lines.append((a,b,entity))
                for start,end in ((a,b),(b,a)):
                    self.ends[_cell(start)].append((start,end,entity))

        # PDF pen plots may contain separate arrow wings and a short closing stroke.
        for bucket in self.ends.values():
            for p,a,first in bucket:
                if not .23<=p.distance(a)<=2.8:
                    continue
                for q,b,second in _near(self.ends,p):
                    if first.dxf.handle>=second.dxf.handle or p.distance(q)>.025:
                        continue
                    arrow=arrow_from([first,second],[(p+q)/2,a,b],orthogonal=False)
                    if not arrow or arrow[1].tip.distance(p)>.035:
                        continue
                    base=next((e for near,far,e in _near(self.ends,a)
                               if near.distance(a)<=.025 and far.distance(b)<=.025),None)
                    if base is not None:
                        arrow[1].entities.append(base)
                        self.arrows[_cell(arrow[1].tip)].append(arrow[1])

    def find(self, box, box_size, forbidden):
        l,b,r,t=box
        center=Vec2((l+r)/2,(b+t)/2)
        candidates={}
        for a,z,entity in self.lines:
            if entity.dxf.handle in forbidden:
                continue
            for start,stop in ((a,z),(z,a)):
                dx=max(l-start.x,start.x-r,0)
                dy=max(b-start.y,start.y-t,0)
                distance=max(dx,dy)
                if distance>max(.48,box_size*.38) or stop.distance(center)<=start.distance(center):
                    continue
                horizontal=abs(stop.x-start.x)>3.5*abs(stop.y-start.y)
                vertical=abs(stop.y-start.y)>3.5*abs(stop.x-start.x)
                if not ((horizontal and b-.25<=start.y<=t+.25 and min(abs(start.x-l),abs(start.x-r))<.75)
                        or (vertical and l-.25<=start.x<=r+.25 and min(abs(start.y-b),abs(start.y-t))<.75)):
                    continue
                for path in self._follow(start,stop,(entity,),forbidden):
                    key=frozenset(e.dxf.handle for e in path)
                    candidates[key]=(distance,path)
        ranked=sorted(candidates.values(),key=lambda row:(row[0],len(row[1])))
        if not ranked or (len(ranked)>1 and ranked[1][0]-ranked[0][0]<.16):
            return ()
        return ranked[0][1]

    def _follow(self,start,stop,chain,forbidden):
        back=(start-stop).normalize()
        for arrow in _near(self.arrows,stop):
            if stop.distance(arrow.tip)<.045 and back.dot(arrow.direction)>.94:
                if not any(e in chain or e.dxf.handle in forbidden for e in arrow.entities):
                    yield (*chain,*arrow.entities)
                    return
        if len(chain)>=3:
            return
        for p,q,entity in _near(self.ends,stop):
            if entity in chain or entity.dxf.handle in forbidden or p.distance(stop)>.024:
                continue
            if back.dot((q-p).normalize())<-.12:
                yield from self._follow(p,q,(*chain,entity),forbidden)


def _short_or_external_dimension(label,expected,arrows,lines,ink):
    """Use the recipe value to identify short spans and exterior readouts."""
    result=[]
    for axis in (0,1):
        along,cross=label.center[axis],label.center[1-axis]
        local=[a for bucket in arrows[axis].values() for a in bucket
               if abs(a.tip[1-axis]-cross)<1.05 and abs(a.tip[axis]-along)<expected+7]
        for a in local:
            for b in local:
                lo,hi=a.tip[axis],b.tip[axis]
                height=a.tip[1-axis]
                if (hi<=lo or abs(hi-lo-expected)>min(.18,max(.08,expected*.006))
                        or abs(height-b.tip[1-axis])>ALIGN or a.direction.dot(b.direction)>-.97):
                    continue
                band=[line for line in near(lines[axis],height) if abs(line.height-height)<=ALIGN
                      and (abs(line.lo-lo)<.11 or abs(line.hi-lo)<.11 or
                           abs(line.lo-hi)<.11 or abs(line.hi-hi)<.11)]
                aligned_outside=(abs(cross-height)<.23 and min(abs(along-lo),abs(along-hi))<3.3)
                if not band or not (lo-.12<=along<=hi+.12 or aligned_outside or
                                    any(line.lo-.75<=along<=line.hi+.75 for line in band)):
                    continue
                linework=arrow_strokes(a,ink)+arrow_strokes(b,ink)+[line.entity for line in band]
                feet=[]
                for u in (lo,hi):
                    witnesses=[line for line in near(lines[1-axis],u) if abs(line.height-u)<=ALIGN
                               and line.lo-.13<=height<=line.hi+.13 and line.hi-line.lo>.50]
                    if not witnesses:
                        break
                    witness=max(witnesses,key=lambda line:max(abs(line.lo-height),abs(line.hi-height)))
                    feet.append(max((witness.lo,witness.hi),key=lambda pos:abs(pos-height)))
                    linework.append(witness.entity)
                if len(feet)==2:
                    size=(a.length+b.length)/2
                    mark=Mark(0,axis,height,(lo,hi),tuple(feet),label,list(dict.fromkeys(linework)),size)
                    extension=[line for line in band if line.hi<=lo+ALIGN or line.lo>=hi-ALIGN]
                    append_readout_extensions(mark,extension,False)
                    result.append(Evidence(tuple(dict.fromkeys(mark.strokes)),mark,mark.readout_extensions))
    unique={frozenset(e.dxf.handle for e in row.strokes):row for row in result}
    return next(iter(unique.values())) if len(unique)==1 else None


def recover_recipe_annotations(builder,views,specs,forbidden):
    if not any(not spec.get('dimension') for spec in specs):
        return {}
    layers={e.dxf.layer for e in builder.msp if e.dxf.layer.startswith(('第','PDF'))
            and e.dxf.layer!='PDF_VALUE_REFERENCE' and not builder.doc.layers.get(e.dxf.layer).is_off()}
    max_x=max(spec['box'][2] for spec in specs)
    max_y=max(spec['box'][3] for spec in specs)
    page=dict(x=0,widthMm=max_x+25,heightMm=max_y+25)
    arrows,lines,_,_,ink=collect_evidence(builder.msp,page,None,layers=layers)
    candidates=list(linear_witnesses(arrows,lines,ink))
    leaders=LeaderPaths(e for e in builder.msp.query('LINE LWPOLYLINE SOLID') if e.dxf.layer in layers)
    matches={}
    for i,spec in enumerate(specs):
        if spec.get('dimension'):
            continue
        box=tuple(spec['box'])
        text=spec.get('text','<>')
        scale=views[spec['view']]['scale']
        value=builder.env[spec['parameter']]*spec.get('multiplier',1)
        width,height=box[2]-box[0],box[3]-box[1]
        label=Label(text,box,value,spec.get('precision',2),'%%c' in text.lower(),[],
                    vertical_text=height>width*1.2)
        center=label.center
        length_mm=value*scale
        fits=[]
        if value>0 and not re.search(r'\bR\s*<>|%%d|°',text,re.I):
            for j,(mark,gap,extra,outside) in enumerate(candidates):
                axis=mark.axis
                along,cross=center[axis],center[1-axis]
                lo,hi=mark.ends
                tolerance=min(.22,max(.095,(hi-lo)*.004))
                if abs(hi-lo-length_mm)>tolerance or abs(cross-mark.height)>1.60:
                    continue
                on_line=lo-.35<=along<=hi+.35 or any(line.lo-.65<=along<=line.hi+.65 for line in extra)
                if on_line and (not gap or not lo<along<hi or gap[0]-.65<=along<=gap[1]+.65):
                    fits.append(j)
        if len(fits)==1:
            j=fits[0]
            mark,gap,extra,outside=candidates[j]
            # Each recipe reference gets an independent candidate, including
            # when two limit readouts share the same original dimension.
            mark=type(mark)(mark.page,mark.axis,mark.height,mark.ends,mark.feet,label,list(mark.strokes),mark.arrow_size)
            append_readout_extensions(mark,extra,outside)
            matches[i]=Evidence(tuple(mark.strokes),mark,mark.readout_extensions)
        elif not fits and value>0 and not re.search(r'\bR\s*<>|%%d|°',text,re.I):
            if fallback:=_short_or_external_dimension(label,length_mm,arrows,lines,ink):
                matches[i]=fallback
        if i not in matches and re.search(r'\bR\s*<>|%%c|%%d|°|\bTHRU\b',text,re.I):
            if path:=leaders.find(box,min(width,height),forbidden):
                matches[i]=Evidence(path)

    related={r[k]:r['name'] for r in builder.tol_vars.values() for k in ('max_var','min_var') if k in r}
    owner={i:related.get(spec['parameter'],i) for i,spec in enumerate(specs)}
    shared=defaultdict(set)
    for i,entry in matches.items():
        for entity in (*entry.strokes,*entry.retained):
            shared[entity.dxf.handle].add(owner[i])
    paired_limits={key for key in related.values() if sum(owner[i]==key for i in matches)>1}
    result={}
    for i,entry in matches.items():
        strokes=tuple(e for e in entry.strokes if len(shared[e.dxf.handle])==1 and e.dxf.handle not in forbidden)
        retained=tuple(e for e in entry.retained if len(shared[e.dxf.handle])==1 and e.dxf.handle not in forbidden)
        mark=entry.mark
        if mark and (len(strokes)!=len(entry.strokes) or owner[i] in paired_limits):
            # Shared witnesses remain visible. A separate native dimension
            # would sit over an extension that the neighboring mark still uses.
            mark=None
        if len(set(strokes))>=2:
            result[i]=Evidence(strokes,mark,retained,entry.mark)
    return result
