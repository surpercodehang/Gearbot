"""Recognize plotted CAD numerals from local drafting font stroke geometry."""

from functools import lru_cache
import math

from ezdxf.fonts import shapefile
import numpy as np

from drawing_topology import read_stroke


FONTS=('simplex','txt','romans','isoct','isocp','complex','dim','geniso')
CHARACTERS='0123456789+-.Ø⌀±'


def _samples(paths):
    cloud=np.concatenate(paths)
    lower=cloud.min(0)
    span=np.maximum(np.ptp(cloud,axis=0),.11*max(np.ptp(cloud,axis=0).max(),.001))
    segments=[]
    for path in paths:
        normalized=(path-lower)/span
        for a,b in zip(normalized,normalized[1:]):
            count=max(2,1+math.ceil(np.linalg.norm(a-b)*16))
            segments.append(np.linspace(a,b,count))
    return np.concatenate(segments)


@lru_cache(maxsize=1)
def _templates():
    from engine.cad_tools import CAD_DIR
    templates=[]
    for name in FONTS:
        file=CAD_DIR/'Fonts'/(name+'.shx')
        if not file.is_file():
            continue
        try:
            font=shapefile.readfile(str(file))
            for char in CHARACTERS:
                glyph=font.render_shape(ord(char))
                paths=[np.array([tuple(point) for point in stroke.flattening(.18)]) for stroke in glyph.sub_paths()]
                paths=[path for path in paths if len(path)>1]
                if paths:
                    templates.append(('Ø' if char=='⌀' else char,_samples(paths)))
        except (OSError,ValueError,shapefile.ShapeFileException):
            continue
    return templates


def _groups(items, axis, gap):
    result=[]
    high=-math.inf
    for item in sorted(items,key=lambda row:row[0][axis]):
        if not result or item[0][axis]>high+gap:
            result.append([])
            high=-math.inf
        result[-1].append(item)
        high=max(high,item[1][axis])
    return result


def _alternatives(group, height):
    box_min=np.min([item[0] for item in group],axis=0)
    box_max=np.max([item[1] for item in group],axis=0)
    w,h=box_max-box_min
    if w<=.32*height and h<=.37*height:
        return [(0.,'.')]
    if w<=.34*height and h>=.72*height and any(
            abs(b[0]-a[0])<=.10*height and abs(b[1]-a[1])>=.50*height
            for item in group for a,b in zip(item[2],item[2][1:])):
        return [(0.018,'1')]
    if w>1.28*height or h>.1+1.35*height:
        return []
    points=_samples([item[2] for item in group])
    best={}
    for char,exemplar in _templates():
        distances=np.linalg.norm(points[:,None]-exemplar[None,:],axis=2)
        score=float((distances.min(0).mean()+distances.min(1).mean())/2)
        best[char]=min(best.get(char,math.inf),score)
    if not best:
        return []
    floor=min(best.values())
    return sorted((v,k) for k,v in best.items() if v<=min(.082,floor+.016))[:3]


def stroke_numbers(entities, size, turn=0):
    """Return bounded line-level readings without choosing between similar digits."""
    traces=[]
    limit=max(.34,1.55*size)
    c,s=round(math.cos(math.radians(turn))),round(math.sin(math.radians(turn)))
    matrix=np.array(((c,s),(-s,c)))
    for entity in entities:
        if not (stroke:=read_stroke(entity)):
            continue
        pts=stroke.points+(stroke.points[:1] if stroke.closed else [])
        points=np.array([tuple(p) for p in pts])@matrix
        low,high=points.min(0),points.max(0)
        if max(high-low)<=limit:
            traces.append((low,high,points,entity))
    for band in _groups(traces,1,max(.018,.04*size)):
        heights=[row[1][1]-row[0][1] for row in band if row[1][1]-row[0][1]>=.59*size]
        if not heights:
            continue
        height=float(np.median(heights))
        groups=_groups(band,0,max(.006,.025*height))
        if not 2<=len(groups)<=12:
            continue
        beam=[(0.,'')]
        for group in groups:
            chars=_alternatives(group,height)
            if not chars:
                beam=[]
                break
            beam=sorted((cost+delta,token+char) for cost,token in beam for delta,char in chars)[:18]
        if beam:
            yield [(score/len(groups),label) for score,label in beam], [item[3] for item in band]
