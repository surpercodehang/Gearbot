"""Recover CAD symbols drawn as strokes between searchable PDF characters."""
from dataclasses import dataclass
from pathlib import Path
import math
import re
from unicodedata import normalize

import pymupdf
from ezdxf.math import Vec2

from drawing_topology import read_stroke


DECIMAL = r'\d+(?:[.,]\d{1,5})?'
SPLIT = re.compile(rf'^(?P<nominal>{DECIMAL}°?)\s+(?P<amount>{DECIMAL}°?)$')
SIGNS = '▲△☆★*'


@dataclass
class TextRun:
    text: str
    box: tuple
    origin: Vec2
    direction: Vec2
    characters: list


def pdf_text_runs(pages, source=Path('source.pdf')):
    if not source.is_file():
        return {}
    result = {}
    k = 25.4/72
    with pymupdf.open(source) as doc:
        for sheet in pages:
            pg = doc[sheet['page']-1]
            offset = sheet['x']
            def bounds(box):
                x0,y0,x1,y1=box
                return (offset+x0*k,(pg.rect.height-y1)*k,offset+x1*k,(pg.rect.height-y0)*k)
            runs=[]
            for block in pg.get_text('rawdict',flags=0)['blocks']:
                for line in block.get('lines',[]):
                    direction = Vec2(line['dir'][0],-line['dir'][1])
                    chars=[c for span in line['spans'] for c in span['chars']]
                    if not chars:
                        continue
                    x,y=chars[0]['origin']
                    runs.append(TextRun(normalize('NFKC',''.join(c['c'] for c in chars)).strip(),
                                        bounds(line['bbox']),Vec2(offset+x*k,(pg.rect.height-y)*k),direction,
                                        [(c['c'],bounds(c['bbox'])) for c in chars]))
            result[sheet['page']]=runs
    return result


def compact(text):
    return ''.join(normalize('NFKC',text).split())


def axis_range(box,axis):
    values=[Vec2(x,y).dot(axis) for x in (box[0],box[2]) for y in (box[1],box[3])]
    return min(values),max(values)


def world_box(along, across, axis):
    corners=[axis*x+axis.orthogonal()*y for x in along for y in across]
    return (min(p.x for p in corners),min(p.y for p in corners),max(p.x for p in corners),max(p.y for p in corners))


def straight_segment(entity):
    if entity.dxftype() not in ('LINE','LWPOLYLINE'):
        return None
    stroke=read_stroke(entity)
    return stroke.points if stroke and len(stroke.points)==2 and not stroke.closed else None


def plus_minus(strokes, axis, height):
    normal=axis.orthogonal()
    horizontal=[]
    vertical=[]
    for entity in strokes:
        segment=straight_segment(entity)
        if segment is None:
            continue
        a,b=segment
        delta=b-a
        length=delta.magnitude
        if not .16*height<=length<=.65*height:
            continue
        midpoint=(a+b)/2
        if abs(delta.dot(normal))<=.055:
            horizontal.append((midpoint.dot(axis),midpoint.dot(normal),length,entity))
        if abs(delta.dot(axis))<=.055:
            vertical.append((midpoint.dot(axis),midpoint.dot(normal),length,entity))
    for x,y,length,bar in horizontal:
        for vx,vy,vlen,stem in vertical:
            if abs(vx-x)>.16*length or abs(vy-y)>.16*vlen:
                continue
            for bx,by,blen,base in horizontal:
                if (.65*vlen<=y-by<=1.35*vlen and abs(bx-x)<.18*length
                        and .75<=blen/length<=1.25):
                    return [bar,stem,base]
    return []


def diameter_symbol(strokes, axis, level, height):
    normal=axis.orthogonal()
    for circle in strokes:
        if circle.dxftype()!='CIRCLE':
            continue
        c=Vec2(circle.dxf.center)
        radius=circle.dxf.radius
        if not .11*height<=radius<=.48*height or abs(c.dot(normal)-level)>.36*height:
            continue
        for entity in strokes:
            if not (segment:=straight_segment(entity)):
                continue
            a,b=segment
            d=b-a
            if not 1.85*radius<=d.magnitude<=4.1*radius or abs(d.dot(axis))<.15*radius or abs(d.dot(normal))<radius:
                continue
            if abs((c-a).det(d.normalize()))<.22*radius and .18<=(c-a).dot(d)/d.dot(d)<=.82:
                return [circle,entity]
    return []


def union_boxes(boxes):
    x0,y0,x1,y1=zip(*boxes)
    return min(x0),min(y0),max(x1),max(y1)


def locate_runs(entities,runs):
    matches={}
    for entity in entities:
        text=compact(entity.plain_text())
        insert=Vec2(entity.dxf.insert)
        marked=text.lstrip(SIGNS)
        choices=[]
        for run in runs:
            candidate=compact(run.text)
            offset=run.origin-insert
            b,t=axis_range(run.box,run.direction.orthogonal())
            if abs(offset.det(run.direction))>max(.28,.53*(t-b)):
                continue
            if text==candidate and abs(offset.dot(run.direction))<.45:
                choices.append((offset.magnitude,run))
            elif marked!=text and candidate==marked:
                if 0<offset.dot(run.direction)<16:
                    choices.append((offset.magnitude,run))
        if choices:
            matches[entity.dxf.handle]=min(choices,key=lambda entry:entry[0])[1]
    return matches


def _split_token_spans(run, nominal, amount):
    """Locate the character-index ranges of nominal and amount inside run.characters."""
    chars = [normalize('NFKC', ch) for ch, _ in run.characters]
    joined = ''.join(chars)
    match = re.search(rf'(?<!\d){re.escape(nominal)}\s+{re.escape(amount)}(?!\d)', joined)
    if not match:
        return None
    nom_start = match.start()
    nom_end = nom_start + len(nominal)
    amt_end = match.end()
    amt_start = amt_end - len(amount)
    if not (0 <= nom_start < nom_end < amt_start < amt_end <= len(run.characters)):
        return None
    return (nom_start, nom_end), (amt_start, amt_end)


def recover_runs(entities,runs,ink_for):
    """Return precise text boxes plus independently proved symbol ownership."""
    matches=locate_runs(entities,runs)
    result=[]
    consumed=set()
    for entity in entities:
        h=entity.dxf.handle
        if h not in matches or h in consumed:
            continue
        run=matches[h]
        if abs(run.direction.x)>.02 and abs(run.direction.y)>.02:
            continue
        axis=run.direction
        normal=axis.orthogonal()
        lo,hi=axis_range(run.box,axis)
        b,t=axis_range(run.box,normal)
        size=t-b
        level=(b+t)/2
        prefix=''
        source=[entity]
        raw_body=run.text.strip()
        wrapped=raw_body.startswith('(') and raw_body.endswith(')')
        inner=raw_body[1:-1].strip() if wrapped else raw_body
        stripped=inner.lstrip(SIGNS)
        lead_signs=inner[:len(inner)-len(stripped)].strip()
        inner=stripped.strip()
        rad_prefix=''
        if len(inner)>1 and inner[0] in ('R','r') and inner[1].isdigit():
            rad_prefix,inner='R',inner[1:]
        # A radius symbol is textual on most PDFs. A diameter ring with a
        # slash can occupy a separate vector gap before the searchable number.
        circle=[]
        if not rad_prefix:
            circle=diameter_symbol(ink_for(world_box((lo-1.25*size,lo+.04),(b-.12,t+.12),axis)),axis,level,size)
            if circle:
                source.extend(circle)
                prefix='Ø'
        group=SPLIT.fullmatch(inner)
        box=run.box
        body=raw_body
        if group:
            # Use the actual blank between the two numeric tokens. Testing a
            # nearby plus mark as the tolerance would mix adjacent callouts.
            nominal,amount=group['nominal'],group['amount']
            spans=_split_token_spans(run,nominal,amount)
            symbols=[]
            amt_hi=hi
            if spans:
                (_,nom_end),(amt_start,amt_end)=spans
                gap_lo=axis_range(run.characters[nom_end-1][1],axis)[1]
                gap_hi=axis_range(run.characters[amt_start][1],axis)[0]
                amt_hi=axis_range(run.characters[amt_end-1][1],axis)[1]
                if gap_hi>gap_lo+.05:
                    region=world_box((gap_lo-.04,gap_hi+.04),(b-.15,t+.15),axis)
                    symbols=plus_minus(ink_for(region),axis,size)
            else:
                blanks=[cbox for char,cbox in run.characters if char.isspace()]
                if blanks:
                    region=world_box(axis_range(union_boxes(blanks),axis),(b-.15,t+.15),axis)
                    symbols=plus_minus(ink_for(region),axis,size)
            if not symbols:
                continue
            source.extend(symbols)
            if nominal.endswith('°') and not amount.endswith('°'):
                # Plots can outline the small degree symbol after a searchable tolerance.
                # Claim only the tiny closed glyph at the raised position after the token.
                for stroke in ink_for(world_box((amt_hi-.08,amt_hi+.62*size),(b+.35*size,t+.18*size),axis)):
                    trace=read_stroke(stroke)
                    if trace and trace.closed and len(trace.points)>=4:
                        x,y,r,u=trace.bounds()
                        if .07<=min(r-x,u-y) and max(r-x,u-y)<=.32*size:
                            source.append(stroke)
                amount+='°'
            body=f"{rad_prefix}{nominal}±{amount}"
            if wrapped:
                body=f"({body})"
        elif circle and re.fullmatch(DECIMAL,inner):
            body=inner
            small=[]
            for other in entities:
                hit=matches.get(other.dxf.handle)
                if not hit or other is entity or hit.direction.dot(axis)<.99:
                    continue
                u,v=axis_range(hit.box,axis)
                low,high=axis_range(hit.box,normal)
                if hi-.05<=u<hi+2.9*size and high-low<.72*size and b-.25*size<low< t:
                    if re.fullmatch(rf'[+-−]|{DECIMAL}',hit.text.strip()):
                        small.append(((low+high)/2,u,hit,other))
            offsets=[]
            for cross,along,sign,symbol in small:
                if sign.text not in ('+','-','−'):
                    continue
                sign_end=axis_range(sign.box,axis)[1]
                values=[(abs(start-sign_end),digit,value) for y,start,digit,value in small
                        if abs(y-cross)<.2*size and re.fullmatch(DECIMAL,digit.text) and abs(start-sign_end)<.3*size]
                if values:
                    _,digit,value=min(values,key=lambda match:match[0])
                    offsets.append((cross,sign.text.replace('−','-')+digit.text,sign,digit,symbol,value))
            if len(offsets)==2:
                offsets.sort(reverse=True,key=lambda row:row[0])
                body+=f' {offsets[0][1]}/{offsets[1][1]}'
                source.extend(e for row in offsets for e in row[-2:])
                box=union_boxes([box,*[hit.box for row in offsets for hit in row[2:4]]])
                consumed.update(x.dxf.handle for x in source)
        elif lead_signs:
            body=f"{rad_prefix}{inner}"
            if wrapped:
                body=f"({body})"
        dxf_text=entity.plain_text().strip()
        dxf_markers=dxf_text[:len(dxf_text)-len(dxf_text.lstrip(SIGNS))].strip()
        markers=dxf_markers or lead_signs
        result.append((prefix+body,box,source,markers))
    return result
