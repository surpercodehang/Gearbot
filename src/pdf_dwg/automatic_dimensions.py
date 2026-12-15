"""Recover linear AutoCAD dimensions from witnessed source marks, in sheet mm."""
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import math
import re
from statistics import median
import weakref

from ezdxf import bbox
from ezdxf.math import Vec2

from drawing_topology import read_stroke
from dimension_glyphs import DECIMAL, SIGNS, pdf_text_runs, recover_runs
from dimension_controls import (IDENTIFIER, affine_controls, expand_driven_controls, move_bore_walls, new_control,
                                refresh_variables, register_driven_size, solve_affine_control, without_control)
from engine.param_builder import eval_expr
from hole_locations import HoleLocations
from inferred_features import applicable_scale_notes, put_style, resolve_scale
from outlined_dimensions import read_outlined_labels
from source_callouts import bind_readout_extensions, hide_source_strokes, is_readout_extension, set_annotation_group, track_readout_precision
from stroke_readouts import stroke_numbers


ALIGN = .055
NUMBER = re.compile(r"(?P<prefix>[ØøΦφ⌀]|%%c)?\s*(?P<number>\d+(?:[.,]\d{1,5})?)", re.I)
DEVIATION = re.compile(rf'^(?P<base>(?:[ØøΦφ⌀]|%%c)?\s*{DECIMAL})\s*(?:±\s*(?P<sym>{DECIMAL})|(?P<up>[+-]{DECIMAL})\s*/\s*(?P<low>[+-]{DECIMAL}))$',re.I)
LIMIT_WORD = r'(?:MIN|MAX)\.?'
SINGLE_LIMIT = re.compile(rf'(?:(?P<first>{LIMIT_WORD})\s*(?P<after>.+)|(?P<before>.+?)\s*(?P<last>{LIMIT_WORD}))',re.I)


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
    limit_word: str = ''
    scale_hint: float | None = None
    basic: bool = False
    reference: bool = False
    limit_first: bool = False

    @property
    def center(self):
        l, b, r, t = self.box
        return Vec2((l+r)/2, (b+t)/2)

    def dimension_text(self, prefix):
        text=prefix+'<>'
        if self.reference and self.deviation:
            up,lo=self.deviation
            if abs(up+lo)<1e-9:
                text+=f'%%p{up:g}'
        if self.limit_word:
            text=(self.limit_word+' '+text if self.limit_first else text+' '+self.limit_word)
        return '('+text+')' if self.reference else text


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
    source_arrows: tuple = ()
    elbow_crops: tuple = ()
    elbow_strokes: tuple = ()
    alt_feet: tuple | None = None


def parse_label(text, bounds, entities):
    enclosed = re.fullmatch(r'\s*(?:\(\s*([^()（）]+?)\s*\)|（\s*([^()（）]+?)\s*）)\s*', text)
    if enclosed:
        body = enclosed[1] or enclosed[2]
        if not (NUMBER.fullmatch(body) or DEVIATION.fullmatch(body)):
            return None
        label = parse_label(body, bounds, entities)
        if label:
            label.text = text
            label.reference = True
        return label
    if limit:=SINGLE_LIMIT.fullmatch(text.strip()):
        base=(limit['after'] or limit['before']).strip()
        if not NUMBER.fullmatch(base):
            return None
        label=parse_label(base,bounds,entities)
        if label:
            label.text=text
            label.limit_word=limit['first'] or limit['last']
            label.limit_first=bool(limit['first'])
        return label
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
    if (upper.reference or lower.reference or upper.limit_word or lower.limit_word or
            upper.deviation or lower.deviation or upper.limits or lower.limits or upper.precision!=lower.precision
            or lower.value<=0 or not 0<upper.value-lower.value<=1.5*value or (lower.diameter and not upper.diameter)):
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


_EVIDENCE_CACHE = weakref.WeakKeyDictionary()


def _fast_curved_box(entity, kind):
    if kind == 'CIRCLE':
        c = entity.dxf.center
        r = float(entity.dxf.radius)
        return (c.x - r, c.y - r, c.x + r, c.y + r)
    if kind == 'LWPOLYLINE' and not entity.has_arc:
        pts = list(entity.get_points('xy'))
        if not pts:
            return None
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return (min(xs), min(ys), max(xs), max(ys))
    bounds = bbox.extents([entity], fast=True)
    if not bounds.has_data:
        return None
    return (bounds.extmin.x, bounds.extmin.y, bounds.extmax.x, bounds.extmax.y)


def collect_evidence(space, page, region, text_runs=(), layers=None):
    doc = getattr(space, 'doc', None)
    cache_key = None
    base = None
    if doc is not None:
        doc_cache = _EVIDENCE_CACHE.setdefault(doc, {})
        cache_key = (
            len(space),
            page.get('page'),
            round(page.get('x', 0.0), 4),
            tuple(region) if region else None,
            tuple(sorted(layers)) if layers is not None else None,
        )
        base = doc_cache.get(cache_key)
    if base is None:
        left = page['x'] + (region[0] if region else 0)
        bottom = region[1] if region else 0
        right = page['x'] + (region[2] if region else page['widthMm'])
        top = region[3] if region else page['heightMm']
        arrows, lines = [defaultdict(list) for _ in range(2)], [defaultdict(list) for _ in range(2)]
        raw_labels, raw_text_boxes, wings, text_entities = [], [], [], []
        ink=defaultdict(list)

        def in_area(x, y):
            return left-.01 <= x <= right+.01 and bottom-.01 <= y <= top+.01

        def index_ink(box,entity):
            l,b,r,t=box
            if .01<=max(r-l,t-b)<=8 and in_area(l,b) and in_area(r,t):
                ink[math.floor((l+r)/6),math.floor((b+t)/6)].append((box,entity))

        def is_white_mask(entity):
            tc = entity.dxf.get('true_color', None)
            if tc is not None:
                return ((tc >> 16) & 255) >= 250 and ((tc >> 8) & 255) >= 250 and (tc & 255) >= 250
            return False

        prefix_layers = ('PDF_', 'PDF'+str(page.get('page', 1))+'_')
        for entity in space.query('LINE LWPOLYLINE SOLID TEXT MTEXT ARC CIRCLE ELLIPSE SPLINE'):
            layer = entity.dxf.layer
            if not (layer in layers if layers is not None else layer.startswith(prefix_layers)):
                continue
            if is_white_mask(entity):
                continue
            kind = entity.dxftype()
            if kind in ('TEXT', 'MTEXT'):
                bounds = bbox.extents([entity])
                if bounds.has_data and in_area(bounds.extmin.x, bounds.extmin.y) and in_area(bounds.extmax.x, bounds.extmax.y):
                    box = (bounds.extmin.x, bounds.extmin.y, bounds.extmax.x, bounds.extmax.y)
                    raw_text_boxes.append((box, entity.dxf.handle))
                    text_entities.append(entity)
                    text = entity.plain_text().strip()
                    if label := parse_label(text, box, [entity]):
                        raw_labels.append(label)
                continue
            if kind in ('ARC','CIRCLE','ELLIPSE','SPLINE') or (kind=='LWPOLYLINE' and (len(entity)>4 or entity.has_arc)):
                box = _fast_curved_box(entity, kind)
                if box is not None:
                    index_ink(box,entity)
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
            if not points or not all(in_area(point.x, point.y) for point in points):
                continue
            xs = [p.x for p in points]
            ys = [p.y for p in points]
            index_ink((min(xs),min(ys),max(xs),max(ys)),entity)
            if tip := arrow_from([entity], points):
                axis, arrow = tip
                bucket = round(arrow.tip[1-axis]/ALIGN)
                existing = next((a for a in near(arrows[axis], arrow.tip[1-axis])
                                 if a.tip.distance(arrow.tip) < ALIGN and a.direction.dot(arrow.direction) > .98), None)
                if existing is not None:
                    existing.entities.append(entity)
                else:
                    arrows[axis][bucket].append(arrow)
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
        base = (arrows, lines, raw_labels, raw_text_boxes, text_entities, ink)
        if doc is not None and cache_key is not None:
            _EVIDENCE_CACHE[doc][cache_key] = base
    arrows, lines, raw_labels, raw_text_boxes, text_entities, ink = base
    labels = list(raw_labels)
    text_boxes = list(raw_text_boxes)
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


def extensions(index, position, height, arrow_size, dim_lw=None, prefer_side=None):
    choices = []
    for line in near(index, position):
        if abs(line.height-position)>ALIGN or not line.lo-ALIGN<=height<=line.hi+ALIGN:
            continue
        lw = line.entity.dxf.get('lineweight', -1)
        offsets = sorted((abs(line.lo-height), abs(line.hi-height)))
        if dim_lw is not None and dim_lw >= 0 and lw > dim_lw and offsets[0] > max(.75, 1.0*arrow_size):
            continue
        if prefer_side is not None:
            foot = line.hi if prefer_side > 0 else line.lo
            near_end = line.lo if prefer_side > 0 else line.hi
            if (foot - height) * prefer_side < max(.55, abs(near_end - height) * 0 + .55):
                continue
            # Allow a shared datum extension line extending further past `height` on the opposite side.
            if dim_lw is not None and dim_lw >= 0 and lw > dim_lw:
                continue
            own = abs(near_end - height) <= max(.75, 2.8*arrow_size)
            choices.append((foot, lw, line, own, abs(near_end - height)))
            continue
        if offsets[0]>max(.75,2.8*arrow_size) or offsets[1]<max(.55,offsets[0]+.35):
            continue
        foot = line.hi if abs(line.hi-height)>abs(line.lo-height) else line.lo
        choices.append((foot, lw, line, True, offsets[0]))
    if not choices:
        return None
    # Prefer thin dimension extension lines over an overlapping heavy contour line.
    if dim_lw is not None and dim_lw >= 0:
        thin = [c for c in choices if c[1] <= dim_lw]
        if thin:
            choices = thin
    # On baseline/parallel stacked dimensions sharing a datum face, isolate this
    # dimension's own extension line (tight standard overshoot past the dimension line)
    # rather than colliding with outer baseline extension lines extending much further.
    if len(choices) > 1 and max(c[0] for c in choices) - min(c[0] for c in choices) > ALIGN:
        min_ov = min(c[4] for c in choices)
        if min_ov <= max(0.95, 0.90 * arrow_size):
            tight = [c for c in choices if c[4] <= min_ov + 0.25]
            if tight:
                choices = tight
    # Exact duplicates may arise from stacked PDF strokes, and back-to-back chained
    # dimensions sharing a datum face may emit two same-side extension lines with
    # identical overshoot ending at different radial depths on the same axial face.
    if max(c[0] for c in choices) - min(c[0] for c in choices) > ALIGN:
        sides = {1 if c[0] > height else -1 for c in choices}
        if len(sides) == 1 and all(c[4] <= max(0.95, 0.90 * arrow_size) for c in choices):
            side = next(iter(sides))
            # Pick the extension reaching closest to the part face without claiming
            # all sibling lines that belong to chained neighbor dimensions.
            best = max(choices, key=lambda c: (c[0] - height) * side)
            foot, own_ents = best[0], ([best[2].entity] if best[3] else [])
        else:
            return None
    else:
        foot, own_ents = choices[0][0], [c[2].entity for c in choices if c[3]]
    # Follow collinear thin extension continuations across standard DIMBREAK gaps
    # (where another dimension line crosses the extension line on the way to the part).
    if dim_lw is not None and dim_lw >= 0:
        side = 1 if foot > height else -1
        collinear = [l for l in near(index, position) if abs(l.height - position) <= ALIGN]
        heavy = [l for l in collinear if l.entity.dxf.get('lineweight', -1) > dim_lw]
        thin_all = [l for l in collinear if l.entity.dxf.get('lineweight', -1) <= dim_lw]
        max_gap = max(2.35, 2.7 * arrow_size)
        part_near = max(.60, .80 * arrow_size)
        for _ in range(6):
            # Stop if the current foot is already at or inside a heavy part face.
            if any((l.lo - part_near <= foot <= l.hi + part_near) for l in heavy):
                break
            nxt = []
            for l in thin_all:
                near_e = l.lo if side > 0 else l.hi
                far_e = l.hi if side > 0 else l.lo
                gap = (near_e - foot) * side
                if .20 <= gap <= max_gap and (far_e - near_e) * side >= .30:
                    nxt.append((gap, far_e, l))
            if not nxt:
                break
            min_gap = min(g for g, _, _ in nxt)
            step = [item for item in nxt if item[0] <= min_gap + ALIGN]
            # Pick the farthest consistent collinear continuation across this DIMBREAK.
            best_far = max(step, key=lambda item: (item[1] - foot) * side)[1]
            same_far = [item for item in step if abs(item[1] - best_far) <= ALIGN]
            if len(same_far) != len(step):
                break
            foot = best_far
            if len(same_far) == 1:
                own_ents.append(same_far[0][2].entity)
    return foot, own_ents


def wall_extension(index, position, height, side, dim_lw):
    """Allow an arrow to land directly on a heavier part face without claiming that face."""
    if dim_lw is None or dim_lw < 0:
        return None
    feet = []
    for line in near(index, position):
        if abs(line.height-position)>ALIGN or not line.lo-ALIGN<=height<=line.hi+ALIGN:
            continue
        if line.entity.dxf.get('lineweight', -1) <= dim_lw:
            continue
        foot = line.hi if side > 0 else line.lo
        if (foot - height) * side > .20:
            feet.append(foot)
    if not feet or max(feet) - min(feet) > ALIGN:
        return None
    return feet[0], []


def direct_wall_contact(index, position, height, dim_lw):
    """True when an interior arrow tip lands directly on a heavy or continuous part wall."""
    if dim_lw is None or dim_lw < 0:
        return False
    for line in near(index, position):
        if abs(line.height-position)<=ALIGN and line.lo-ALIGN<=height<=line.hi+ALIGN:
            if line.entity.dxf.get('lineweight', -1) > dim_lw and line.hi - line.lo >= .40:
                return True
            if line.lo <= height - .35 and line.hi >= height + .35 and line.hi - line.lo >= 1.5:
                return True
    return False


def line_parts(index, lo, hi, height, arrow_size, outside=False):
    # First check for a single continuous dimension+leader line covering [lo, hi]
    # and extending past one arrow toward an external text leader/elbow, including
    # split collinear leader tails touching the protruding end.
    if not outside:
        on_h = [line for line in near(index, height) if abs(line.height-height)<=ALIGN]
        spanning = [line for line in on_h
                    if line.lo <= lo + ALIGN and line.hi >= hi - ALIGN
                    and (abs(line.lo - lo) <= ALIGN or abs(line.hi - hi) <= ALIGN)]
        extended = []
        for line in spanning:
            s_lo, s_hi, ents = line.lo, line.hi, [line.entity]
            if abs(s_hi - hi) <= ALIGN:
                for tail in on_h:
                    if tail is not line and abs(tail.hi - s_lo) <= ALIGN and tail.lo < s_lo - .35:
                        s_lo = tail.lo
                        ents.append(tail.entity)
                        break
            if abs(s_lo - lo) <= ALIGN:
                for tail in on_h:
                    if tail is not line and abs(tail.lo - s_hi) <= ALIGN and tail.hi > s_hi + .35:
                        s_hi = tail.hi
                        ents.append(tail.entity)
                        break
            if s_lo < lo - .55 or s_hi > hi + .55:
                extended.append((s_hi - s_lo, line, s_lo if s_lo < lo - .55 else s_hi, ents))
        if extended:
            _, longest, tip, ents = max(extended, key=lambda item: item[0])
            return ents, None, (longest, tip)
    # For interior arrows, stay strictly inside [lo, hi] so back-to-back chained
    # dimensions never pick up their neighbor's arrowhead fill strokes.
    margin = max(ALIGN, 1.6*arrow_size) if outside else ALIGN
    parts = [line for line in near(index, height) if abs(line.height-height)<=ALIGN
             and line.lo>=lo-margin and line.hi<=hi+margin and line.hi-line.lo>=.25]
    spans = []
    span_parts = []
    for line in sorted(parts,key=lambda line:line.lo):
        if spans and line.lo<=spans[-1][1]+ALIGN:
            spans[-1][1]=max(spans[-1][1],line.hi)
            span_parts[-1].append(line)
        else:
            spans.append([line.lo,line.hi])
            span_parts.append([line])
    # Drop short floating glyph strokes (e.g. horizontal crossbar of 'A' in MAX)
    # that happen to sit on the dimension line inside the central text break.
    if len(spans) > 2:
        anchored = [(sp, grp) for sp, grp in zip(spans, span_parts)
                    if sp[0] <= lo + max(ALIGN, 1.6*arrow_size) or sp[1] >= hi - max(ALIGN, 1.6*arrow_size)]
        floating = [sp for sp in spans
                    if not (sp[0] <= lo + max(ALIGN, 1.6*arrow_size) or sp[1] >= hi - max(ALIGN, 1.6*arrow_size))]
        if len(anchored) == 2 and all(sp[1] - sp[0] <= max(2.2, .9*arrow_size) for sp in floating):
            spans = [sp for sp, _ in anchored]
            parts = [line for _, grp in anchored for line in grp]
    if (not spans or len(spans)>2 or spans[0][0]>lo+max(ALIGN, 1.6*arrow_size)
            or spans[-1][1]<hi-max(ALIGN, 1.6*arrow_size)
            or sum(b-a for a,b in spans)<.32*(hi-lo)):
        return None
    return [line.entity for line in parts], (spans[0][1],spans[-1][0]) if len(spans)==2 else None, None


def _elbow_leader_crops(axis, height, lo, hi, stem_info, lines, size):
    """Follow an extended dimension stem to its perpendicular elbow and return crop boxes."""
    if not stem_info:
        return (), ()
    _, tip = stem_info
    elbows = [l for l in near(lines[1-axis], tip) if abs(l.height - tip) <= .20
              and (abs(l.lo - height) <= .20 or abs(l.hi - height) <= .20)
              and 1.5 <= l.hi - l.lo <= 25.0]
    crops = []
    strokes = []
    reach_y = min(10.0, max(3.5, 2.8*size))
    reach_x = min(38.0, max(18.0, 11.5*size))
    for elb in elbows:
        strokes.append(elb.entity)
        if axis == 1:
            # Vertical dim stem -> horizontal elbow at y=tip -> horizontal text past free end.
            if abs(elb.lo - height) <= .20:
                crops.append((elb.hi - .2, tip - reach_y, elb.hi + reach_x, tip + reach_y))
            else:
                crops.append((elb.lo - reach_x, tip - reach_y, elb.lo + .2, tip + reach_y))
        else:
            # Horizontal dim stem -> vertical elbow at x=tip -> look for second horizontal landing or beside elbow.
            free_y = elb.hi if abs(elb.lo - height) <= .20 else elb.lo
            landings = [l for l in near(lines[0], free_y) if abs(l.height - free_y) <= .20
                        and (abs(l.lo - tip) <= .20 or abs(l.hi - tip) <= .20)
                        and 1.5 <= l.hi - l.lo <= 25.0]
            for land in landings:
                strokes.append(land.entity)
                if abs(land.lo - tip) <= .20:
                    crops.append((land.hi - .2, free_y - reach_y, land.hi + reach_x, free_y + reach_y))
                else:
                    crops.append((land.lo - reach_x, free_y - reach_y, land.lo + .2, free_y + reach_y))
    # Also allow text directly beyond the protruding stem tip (e.g. horizontal dim with straight stem, no elbow).
    if not crops:
        if axis == 0:
            if tip < lo:
                crops.append((tip - reach_x, height - reach_y, tip + .2, height + reach_y))
            else:
                crops.append((tip - .2, height - reach_y, tip + reach_x, height + reach_y))
        else:
            if tip < lo:
                crops.append((height - reach_x/2, tip - reach_y*1.4, height + reach_x/2, tip + .2))
            else:
                crops.append((height - reach_x/2, tip - .2, height + reach_x/2, tip + reach_y*1.4))
    return tuple(crops), tuple(strokes)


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
    max_gap=max(22.0,11.5*size)
    if not gap or not .65<=gap[1]-gap[0]<=max_gap:
        return None
    w=min(18.0,max(5.0,size*5.8)) if axis else min(6.2,max(1.8,size*1.95))
    lo,hi=gap
    # Stay inside the line break so OCR sees the glyphs without the stubs.
    box=(height-w,lo+.03,height+w,hi-.03) if axis else (lo+.03,height-w,hi-.03,height+w)
    l,b,r,t=box
    if any(x1>l and x0<r and y1>b and y0<t for (x0,y0,x1,y1),_ in text_boxes):
        return None
    return box


def outlined_crops(mark,gap,extensions,text_boxes):
    axis,height,size=mark.axis,mark.height,mark.arrow_size
    for box in mark.elbow_crops:
        l,b,r,t=box
        if not any(x1>l and x0<r and y1>b and y0<t for (x0,y0,x1,y1),_ in text_boxes):
            yield box,True
    if box:=label_crop(axis,height,gap,size,text_boxes):
        yield box,True
        if axis:
            l,b,r,t=box
            yield (l-.9*size,b,r+.7*size,t),False
    lo,hi=mark.ends
    middle=(lo+hi)/2
    half=min((hi-lo)/2,max(1.25,6.5*size),11.0)
    bands=[(middle-half,middle+half)]
    if gap and gap[1]-gap[0]>=.55:
        gap_band=(gap[0]+.025,gap[1]-.025)
        if gap[1]-gap[0]>=6.0*size:
            bands[0]=gap_band
        else:
            bands.insert(0,gap_band)
    bands.extend((line.lo+.03,line.hi-.03) for line in extensions if .65<=line.hi-line.lo<=16)
    reach=min(5,max(1.25,3.6*size))
    candidates=[]
    # For outside-arrow dimensions, text commonly sits directly beyond the outer
    # tip of an extension stub centered on `height` (e.g. 3.8, 5.9, 1.5, 2.59/2.49).
    beyond_reach=min(28.0,max(12.0,8.5*size))
    beyond_cross=min(9.0,max(3.0,2.7*size))
    for line in extensions:
        if abs(line.hi-lo)<=ALIGN and line.lo<lo-.4:
            box=(height-beyond_cross,line.lo-beyond_reach,height+beyond_cross,line.lo+.15) if axis else (line.lo-beyond_reach,height-beyond_cross,line.lo+.15,height+beyond_cross)
            l,b,r,t=box
            if not any(x1>l and x0<r and y1>b and y0<t for (x0,y0,x1,y1),_ in text_boxes):
                candidates.append(box)
        if abs(line.lo-hi)<=ALIGN and line.hi>hi+.4:
            box=(height-beyond_cross,line.hi-.15,height+beyond_cross,line.hi+beyond_reach) if axis else (line.hi-.15,height-beyond_cross,line.hi+beyond_reach,height+beyond_cross)
            l,b,r,t=box
            if not any(x1>l and x0<r and y1>b and y0<t for (x0,y0,x1,y1),_ in text_boxes):
                candidates.append(box)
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
        for _,other_labels in rows[i+1:]:
            for cost_a,la in labels:
                for cost_b,lb in other_labels:
                    if turn:
                        # On 90-deg rotated vertical stacked limits, rows share vertical alignment
                        # and stack along X (leftmost = upper limit, rightmost = lower limit).
                        hi,lo=(la,lb) if la.center.x<=lb.center.x else (lb,la)
                        aligned = (abs(hi.center.y-lo.center.y)<=.65 or
                                   (hi.diameter and not lo.diameter
                                    and abs(hi.box[3]-lo.box[3])<=1.2 and hi.box[1]<lo.box[1]))
                    else:
                        hi,lo=(la,lb) if la.center.y>=lb.center.y else (lb,la)
                        # On stacked diameters (e.g. Ø 44.983 / 44.958), the Ø symbol
                        # widens the upper box to the left while both rows align on the right.
                        aligned = (abs(hi.center.x-lo.center.x)<=.55 or
                                   (hi.diameter and not lo.diameter
                                    and abs(hi.box[2]-lo.box[2])<=1.2 and hi.box[0]<lo.box[0]))
                    if not aligned:
                        continue
                    merged=limit_label(hi,lo,(min(hi.box[0],lo.box[0]),min(hi.box[1],lo.box[1]),
                                              max(hi.box[2],lo.box[2]),max(hi.box[3],lo.box[3])),
                                       hi.entities+lo.entities)
                    if merged:
                        readings.append(((cost_a+cost_b)/2,merged))
    for cost,label in readings:
        label.vertical_text=bool(turn)
        yield cost,label


def _key(label):
    return label.value,label.diameter,label.limits,label.deviation,label.reference,label.limit_word.upper().rstrip('.')


_STANDARD_SCALES = (0.1, 0.2, 0.25, 0.5, 1.0, 2.0, 2.5, 3.0, 4.0, 5.0, 8.0, 10.0, 20.0)


def _snap_exact_scale(scale, witness_ratios, printed_scales=()):
    """Snap a statistically corroborated scale to an exact printed/standard ratio when witnesses confirm it."""
    candidates = tuple(dict.fromkeys((*printed_scales, *_STANDARD_SCALES)))
    for exact in candidates:
        if exact <= 0:
            continue
        if abs(scale - exact) <= 0.0015 * exact:
            rel_errs = [abs(r - exact) / exact for r in witness_ratios]
            if rel_errs and median(rel_errs) <= 0.0005:
                return float(exact)
    return scale


def _corroborated_scales(candidates, vectors, pages=()):
    by_page=defaultdict(list)
    printed_by_page = {
        p['page']: tuple(n['scale'] for n in p.get('scaleNotes', ()) if n.get('scale'))
        for p in pages
    }
    for idx,options in vectors.items():
        mark=candidates[idx][0]
        span=mark.ends[1]-mark.ends[0]
        # Only let near-top-1 shape readings vote on page scales so beam misreads
        # (like 6↔8) cannot hallucinate bogus scales 2-5% off 1:1.
        floor=min(cost for cost,_,_ in options)
        for cost,label,_ in options:
            if cost>floor+.0035:
                continue
            ratio=span/label.value
            if .04<=ratio<=30 and cost<=.065:
                by_page[mark.page].append((ratio,idx,label.value,cost,span))
    scales={}
    for page,rows in by_page.items():
        rows.sort()
        samples=[]
        left=0
        for right,row in enumerate(rows):
            ratio=row[0]
            while rows[left][0]<ratio*.9945:
                left+=1
            nearby=rows[left:right+1]
            witnesses={}
            for item in nearby:
                _,index,_,cost,_=item
                if index not in witnesses or cost<witnesses[index][3]:
                    witnesses[index]=item
            distinct={round(item[2],3) for item in witnesses.values()}
            if len(distinct)>=3:
                selected=list(witnesses.values())
                scale=sum(item[4] for item in selected)/sum(item[2] for item in selected)
                scale=_snap_exact_scale(scale, [item[0] for item in selected], printed_by_page.get(page, ()))
                loss=sum(item[3]+abs(item[0]-scale)/scale for item in selected)/len(selected)
                samples.append((-len(distinct),loss,scale))
        merged=[]
        for neg_count,_,scale in sorted(samples):
            # Real drafting scales (e.g. 1:1, 2:1, 4:1, 1:2) are well separated;
            # reject weak clusters within ±8% of a dominant corroborated scale.
            if any(abs(anchor-scale)<=.08*anchor for anchor,_ in merged):
                continue
            merged.append((scale,-neg_count))
        scales[page]=[scale for scale,_ in merged]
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
    scales=_corroborated_scales(candidates,vectors,pages)
    # Also include printed/recovered scaleNotes (e.g. 4:1, 2:1) plus full-scale 1.0
    # when corroborated or printed on the sheet so pages with detail views resolve cleanly.
    for page in pages:
        pno=page['page']
        known=scales.setdefault(pno,[])
        for note in page.get('scaleNotes',()):
            sc=note.get('scale')
            if sc and all(abs(anchor-sc)>.004*sc for anchor in known):
                known.append(sc)
        if known and all(abs(anchor-1.0)>.004 for anchor in known):
            known.append(1.0)
        # On printed-to-fit sheets (e.g. A3->A4 with base scale s0 ~ 0.487), detail views
        # at standard ISO/GB magnification ratios (2:1, 2.5:1, 3:1, 4:1, 5:1, 10:1) have
        # effective paper scale k*s0. Admit k*s0 only from a base sheet scale (<= 1.05)
        # when corroborated by a top-ranked high-confidence stroke reading.
        if known:
            base_s0 = min(known)
            if 0.05 < base_s0 < 1.05:
                for mult in (2.0, 2.5, 3.0, 4.0, 5.0, 10.0):
                    cand_s = base_s0 * mult
                    if cand_s > 10.5 or any(abs(anchor - cand_s) <= 0.015 * cand_s for anchor in known):
                        continue
                    matched_ratios = []
                    for idx, opts in vectors.items():
                        m = candidates[idx][0]
                        if m.page != pno or not opts:
                            continue
                        sp = m.ends[1] - m.ends[0]
                        best_cost = min(c for c, _, _ in opts)
                        for cost, lbl, _ in opts:
                            if cost <= min(0.028, best_cost + 0.001) and lbl.value > 0 and abs(sp / lbl.value - cand_s) <= 0.006 * cand_s:
                                matched_ratios.append(sp / lbl.value)
                                break
                    if matched_ratios:
                        known.append(sum(matched_ratios) / len(matched_ratios))
    accepted=set()
    claimed_vec_handles=set()
    for idx,options in vectors.items():
        mark,_,_,extra,outside=candidates[idx]
        span=mark.ends[1]-mark.ends[0]
        fitted=[]
        for cost,label,_ in options:
            for scale in scales.get(mark.page,()):
                drift=abs(span-label.value*scale)
                ok=False
                if label.limits:
                    hi_lim,lo_lim=max(label.limits),min(label.limits)
                    ok=(lo_lim*scale-.045<=span<=hi_lim*scale+.045
                        and drift<=max(.12,.52*(hi_lim-lo_lim)*scale))
                else:
                    ok=(drift<=max(.012,.0016*span)
                        or (not label.limit_word and drift<=max(.028,.0022*span)
                            and abs(span/scale-label.value)<=max(.035,.005*label.value))
                        or (not label.limit_word and round(span/scale,label.precision)==label.value
                            and drift<=.055*scale))
                if ok:
                    rank=round(drift/max(span,1e-6),6)+cost-(.015 if label.limits else 0.0)
                    fitted.append((rank,drift,cost,label,scale))
        fitted.sort(key=lambda row:row[0])
        if not fitted:
            continue
        rank,drift,win_cost,label,scale=fitted[0]
        win_handles={e.dxf.handle for e in label.entities}
        ambiguous=False
        for other_rank,other_drift,other_cost,other,_ in fitted[1:]:
            if _key(other)==_key(label):
                continue
            # A single half-row of a winning stacked limit is a subset, not a rival reading.
            if label.limits and not other.limits and {e.dxf.handle for e in other.entities}<=win_handles:
                continue
            # Strictly dominated rival: winner has BOTH better stroke shape score AND
            # significantly tighter geometric fit to the CAD span (eliminates 3rd-decimal 6↔8/9↔8 noise).
            if (win_cost<=other_cost+.0003 and drift<=max(.003,.0003*span)
                    and other_drift>=max(drift+.0004,2.2*drift)):
                continue
            # On stacked limits sharing the exact same strokes where both validly bracket the
            # drawn span (any size inside [lo, hi] is legal), prefer the clearly cleaner glyph match.
            if (label.limits and other.limits
                    and {e.dxf.handle for e in other.entities}==win_handles
                    and abs(label.value-other.value)<=.0015*max(label.value,1e-6)
                    and win_cost+.0008<=other_cost):
                continue
            if other_rank-rank<.010:
                ambiguous=True
                break
        if ambiguous:
            continue
        label.scale_hint=scale
        mark.label=label
        append_readout_extensions(mark,extra,outside)
        mark.strokes.extend(mark.elbow_strokes)
        mark.strokes.extend(label.entities)
        stats['vectorReadouts']+=1
        accepted.add(idx)
        claimed_vec_handles.update(win_handles)
        yield mark
    requests=[row for row in requests if row[0] not in accepted]
    # Deduplicate identical OCR crops across candidates before invoking WinRT OCR.
    unique_crops=[]
    crop_to_uid={}
    req_uids=[]
    for idx,box,primary,turn in requests:
        page_no=candidates[idx][0].page
        ckey=(page_no,round(box[0],2),round(box[1],2),round(box[2],2),round(box[3],2),turn)
        uid=crop_to_uid.get(ckey)
        if uid is None:
            uid=len(unique_crops)
            crop_to_uid[ckey]=uid
            unique_crops.append((page_no,box,turn))
        req_uids.append((uid,idx,box,primary,turn))
    ocr_results={}
    for start in range(0,len(unique_crops),240):
        chunk=unique_crops[start:start+240]
        recognized=read_outlined_labels(pages,chunk)
        for key,result in recognized.items():
            ocr_results[start+key]=result
    found=defaultdict(list)
    for uid,idx,box,primary,turn in req_uids:
        result=ocr_results.get(uid)
        if result is None:
            continue
        mark,_,ink,_,_=candidates[idx]
        if label:=label_from_outline(mark,box,result,ink,turn):
            if any(e.dxf.handle in claimed_vec_handles for e in label.entities):
                continue
            page_scales=scales.get(mark.page)
            if page_scales:
                sp=mark.ends[1]-mark.ends[0]
                if not any(abs(sp-label.value*sc)<=max(.25,.15*sp) for sc in page_scales):
                    continue
            found[idx].append((label,primary))
    for idx,options in found.items():
        mark,_,_,extra,outside=candidates[idx]
        # A dimension line break is stronger position evidence than text in
        # a nearby band. Preserve disagreeing readings for engineering review.
        primary=[label for label,core in options if core]
        pool=primary or [label for label,_ in options]
        identities={_key(q) for q in pool}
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
    seen = {}
    for axis, groups in enumerate(arrows):
        for bucket, items in groups.items():
            others = sorted((r for i in range(bucket-1,bucket+2) for r in groups.get(i, ())),
                            key=lambda item:item.tip[axis])
            coordinates = [arrow.tip[axis] for arrow in others]
            for start in items:
                lo, height = start.tip[axis], start.tip[1-axis]
                for stop in others[bisect_right(coordinates,lo+.45):]:
                    hi=stop.tip[axis]
                    misalign = abs(stop.tip[1-axis]-height)
                    if misalign>ALIGN or start.direction.dot(stop.direction)>-.98:
                        continue
                    size = (start.length+stop.length)/2
                    outside = start.direction[axis]<-.9 and stop.direction[axis]>.9
                    extra=[line for line in near(lines[axis],height) if abs(line.height-height)<=ALIGN
                           and ((abs(line.hi-lo)<=ALIGN and line.lo<lo-.55)
                                or (abs(line.lo-hi)<=ALIGN and line.hi>hi+.55))]
                    drawn = line_parts(lines[axis],lo,hi,height,size,outside=outside)
                    if not drawn:
                        if (outside and hi-lo<=2.5*size
                                and any(abs(line.hi-lo)<=ALIGN for line in extra)
                                and any(abs(line.lo-hi)<=ALIGN for line in extra)):
                            drawn = ([], None, None)
                        else:
                            continue
                    old,gap,stem_info=drawn
                    dim_lw_pool = [e.dxf.get('lineweight', -1) for e in (old or [l.entity for l in extra])]
                    dim_lw = max(dim_lw_pool) if dim_lw_pool else -1
                    a=extensions(lines[1-axis],lo,height,size,dim_lw)
                    b=extensions(lines[1-axis],hi,height,size,dim_lw)
                    if a and not b:
                        side = 1 if a[0]>height else -1
                        b=extensions(lines[1-axis],hi,height,size,dim_lw,prefer_side=side) or wall_extension(lines[1-axis],hi,height,side,dim_lw)
                    elif b and not a:
                        side = 1 if b[0]>height else -1
                        a=extensions(lines[1-axis],lo,height,size,dim_lw,prefer_side=side) or wall_extension(lines[1-axis],lo,height,side,dim_lw)
                    elif not a and not b and not outside:
                        if direct_wall_contact(lines[1-axis],lo,height,dim_lw) and direct_wall_contact(lines[1-axis],hi,height,dim_lw):
                            a=(height,[])
                            b=(height,[])
                    if not a or not b:
                        continue
                    if (a[0]!=height or b[0]!=height) and (a[0]-height)*(b[0]-height)<=0:
                        continue
                    elbow_crops,elbow_strokes=_elbow_leader_crops(axis,height,lo,hi,stem_info,lines,size)
                    # Record alternate opposite-side feet when short two-sided extension lines
                    # have an overshoot longer than the witness side (e.g. NX 3.2mm overshoot vs 2.3mm witness).
                    alt_feet=None
                    if a[0]!=height and b[0]!=height:
                        opp_side=-1 if a[0]>height else 1
                        alt_a=extensions(lines[1-axis],lo,height,size,dim_lw,prefer_side=opp_side)
                        alt_b=extensions(lines[1-axis],hi,height,size,dim_lw,prefer_side=opp_side)
                        if alt_a and alt_b and abs(alt_a[0]-height)>=1.0 and abs(alt_b[0]-height)>=1.0:
                            alt_feet=(alt_a[0],alt_b[0])
                    strokes=arrow_strokes(start,ink)+arrow_strokes(stop,ink)+old+a[1]+b[1]
                    mark=Mark(0,axis,height,(lo,hi),(a[0],b[0]),None,strokes,size,
                              source_arrows=(start.vertices,stop.vertices),
                              elbow_crops=elbow_crops,elbow_strokes=elbow_strokes,alt_feet=alt_feet)
                    # When adjacent chained dimensions sit ~0.04 mm apart along the same axis,
                    # an arrow from one can cross-pair with the neighbor's arrow; keep the
                    # exact collinear pair (minimum cross-axis misalignment) for each span.
                    dedup_key = (axis, round(lo / 0.12), round(hi / 0.12), round(height / 0.12))
                    prev = seen.get(dedup_key)
                    if prev is None or misalign < prev[0]:
                        seen[dedup_key] = (misalign, (mark, gap, extra, outside))
    for _, item in seen.values():
        yield item


def basic_frame(mark, lines, ink):
    """Find a four-sided frame enclosing only this dimension's readout."""
    l,b,r,t=mark.label.box
    padding=max(.25,min(2.5,1.3*max(mark.arrow_size,min(r-l,t-b))))
    candidates=[]
    for entity in ink_in_box(ink,(l,b,r,t),padding):
        if entity.dxftype()!='LWPOLYLINE' or entity.has_arc:
            continue
        points=list(entity.get_points('xy'))
        if len(points)==5 and Vec2(points[0]).distance(Vec2(points[-1]))<ALIGN:
            points.pop()
        elif not entity.closed:
            continue
        if len(points)!=4 or any(min(abs(a[0]-z[0]),abs(a[1]-z[1]))>.015
                                 for a,z in zip(points,points[1:]+points[:1])):
            continue
        x,y=zip(*points)
        if min(x)<=l+.08 and max(x)>=r-.08 and min(y)<=b+.08 and max(y)>=t-.08:
            candidates.append([entity])
    if candidates:
        return candidates[0] if len(candidates)==1 else []

    # Some pen plots emit four independent line segments rather than a closed path.
    def edges(index, cross, lo, hi, outward):
        buckets=range(round(min(cross,cross+outward*padding)/ALIGN)-1,
                      round(max(cross,cross+outward*padding)/ALIGN)+2)
        return [line for slot in buckets for line in index.get(slot,())
                if -.08<outward*(line.height-cross)<padding and
                lo-padding<=line.lo<=lo+.08 and hi-.08<=line.hi<=hi+padding]

    lower=edges(lines[0],b,l,r,-1)
    upper=edges(lines[0],t,l,r,1)
    left=edges(lines[1],l,b,t,-1)
    right=edges(lines[1],r,b,t,1)
    original={entity.dxf.handle for entity in mark.strokes}
    for a in lower:
        for z in upper:
            for x in left:
                for y in right:
                    sides=(a,z,x,y)
                    handles=frozenset(line.entity.dxf.handle for line in sides)
                    if len(handles)!=4 or handles&original:
                        continue
                    if max(abs(a.lo-x.height),abs(z.lo-x.height),abs(a.hi-y.height),
                           abs(z.hi-y.height),abs(x.lo-a.height),abs(y.lo-a.height),
                           abs(x.hi-z.height),abs(y.hi-z.height))<ALIGN:
                        candidates.append((handles,[line.entity for line in sides]))
    unique=dict(candidates)
    return next(iter(unique.values())) if len(unique)==1 else []


def discover_dimensions(space, pages, options):
    marks=[]
    stats=Counter()
    outlined=[]
    geometrical=[]
    review=options.get('dimension_review')
    text=pdf_text_runs(pages)
    ink_by_page={}
    for page in pages:
        if options.get('page') and options['page']!=page['page']:
            continue
        arrows, lines, labels, text_boxes, ink = collect_evidence(space,page,options.get('region'),text.get(page['page'],()))
        ink_by_page[page['page']]=(lines,ink)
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
        if frame:=basic_frame(mark,*ink_by_page[mark.page]):
            mark.label.basic=True
            mark.strokes.extend(frame)
        if mark.review is not None:
            page=pages[mark.page-1]
            l,b,r,t=mark.label.box
            mark.review.update(sourceText=mark.label.text,reason='unmatchedGeometry',
                               labelBoxMm=[l-page['x'],b,r-page['x'],t])
            if mark.label.reference:
                mark.review.update(kind='reference',status='reference',reason='referenceOnly')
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


def physical_edges(builder, coverage, *, part_only=False):
    from geometry_roles import classify_entity
    coords=defaultdict(dict)
    for row in builder.bind_vertices:
        if row.get('dimensionGuide'):
            continue
        coords[row['handle']][row['edge']+row['endpoint']]=tuple(
            f"({row['a'+axis]:.10g})+({row['f'+axis]})" if row['f'+axis] else row['a'+axis]+row['v'+axis]
            for axis in 'xy')
    circles_by_handle={row['handle']:row for row in builder.bind_circles}
    by_page=defaultdict(list)
    for row in [*coverage.get('bound',()), *coverage.get('discovered',())]:
        edges=[]
        for handle in row.get('handles',[row.get('handle')]):
            entity=builder.doc.entitydb.get(handle)
            if not entity:
                continue
            if part_only and classify_entity(entity,builder.metadata) != 'part':
                continue
            if entity.dxftype()=='CIRCLE' and handle in circles_by_handle:
                crow=circles_by_handle[handle]
                cx=crow['ax']+crow['cx_val']
                cy=crow['ay']+crow['cy_val']
                rad=crow['dia_val']/2.0
                if rad>.25:
                    cx_e=f"({crow['ax']:.10g})+({crow['cx_expr']})" if crow.get('cx_expr') else cx
                    cy_e=f"({crow['ay']:.10g})+({crow['cy_expr']})" if crow.get('cy_expr') else cy
                    r_e=f"0.5*({crow['dia_expr']})"
                    stub=.012
                    # Horizontal quadrant stubs for vertical diameter witnesses (top/bottom)
                    for sign in (-1.0,1.0):
                        qy=cy+sign*rad
                        qy_e=f"({cy_e})+({sign:g})*({r_e})"
                        edges.append((Vec2(cx-stub,qy),Vec2(cx+stub,qy),(cx_e,qy_e),(cx_e,qy_e)))
                    # Vertical quadrant stubs for horizontal diameter witnesses (left/right)
                    for sign in (-1.0,1.0):
                        qx=cx+sign*rad
                        qx_e=f"({cx_e})+({sign:g})*({r_e})"
                        edges.append((Vec2(qx,cy-stub),Vec2(qx,cy+stub),(qx_e,cy_e),(qx_e,cy_e)))
                continue
            if entity.dxftype()!='LWPOLYLINE' or handle not in coords:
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


def witness(mark, i, edges, feet_override=None, max_gap=None):
    axis=mark.axis
    along=mark.ends[i]
    cross=(feet_override if feet_override is not None else mark.feet)[i]
    direct_contact=abs(cross-mark.height)<=1e-6
    outward=0.0 if direct_contact else math.copysign(1,cross-mark.height)
    gap=max_gap if max_gap is not None else max(.28,min(2.0,1.65*mark.arrow_size))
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
            edge_len=abs(b[1-axis]-a[1-axis])
            if edge_len<1e-6:
                continue
            if abs(cross-a[1-axis])<=ALIGN:
                t=0.0
            elif abs(cross-b[1-axis])<=ALIGN:
                t=1.0
            else:
                t=(cross-a[1-axis])/(b[1-axis]-a[1-axis])
                if 0<t<1:
                    if direct_contact:
                        point=a.lerp(b,t)
                        coords=tuple(interpolate(x,y,t) for x,y in zip(p,q))
                        choices.append((0.0,point,coords))
                        continue
                    # A foot landing in the middle of a collinear edge is weak
                    # evidence unless the perpendicular support also reaches it.
                    continue
                t=float(t>=1)
        point=a.lerp(b,t)
        signed=abs(point[1-axis]-cross) if direct_contact else (point[1-axis]-cross)*outward
        if abs(point[axis]-along)<=ALIGN and ((-.065<=signed<=gap) if not direct_contact else signed<=ALIGN):
            coords=tuple(interpolate(x,y,t) for x,y in zip(p,q))
            choices.append((abs(signed),point,coords))
    if not choices and not direct_contact and max_gap is None:
        # A dimension to a filleted corner can terminate at the virtual sharp
        # intersection slightly outside the rounded curve along the witness line.
        back_limit=min(1.5,max(.45,.75*mark.arrow_size))
        for a,b,p,q in edges:
            span=b[axis]-a[axis]
            if abs(span)<=.001:
                continue
            t=(along-a[axis])/span
            if not -ALIGN/abs(span)<=t<=1+ALIGN/abs(span):
                continue
            t=max(0.0,min(1.0,t))
            point=a.lerp(b,t)
            signed=(point[1-axis]-cross)*outward
            if abs(point[axis]-along)<=ALIGN and -back_limit<=signed<-.065:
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


def _matched_contours(mark, physical):
    def _scan(feet_override=None, max_gap=None):
        found=[]
        feet=feet_override if feet_override is not None else mark.feet
        pad=max(2.0,(max_gap or 2.0)+1.0)
        for limits,edges,row in physical[mark.page]:
            if not all(limits[mark.axis]-.08<=end<=limits[mark.axis+2]+.08 for end in mark.ends):
                continue
            if not all(limits[1-mark.axis]-pad<=end<=limits[3-mark.axis]+pad for end in feet):
                continue
            a,b=(witness(mark,i,edges,feet_override=feet_override,max_gap=max_gap) for i in range(2))
            if a and b:
                found.append((limits,row,a,b))
        if len(found)>1:
            # Prefer a rich inferred part section over an overlapping simple annotation/markup outline.
            secs=[c for c in found if c[1].get('kind')=='section']
            if len(secs)==1:
                found=secs
        return found
    candidates=_scan()
    if not candidates and mark.alt_feet is not None:
        candidates=_scan(feet_override=mark.alt_feet)
    if not candidates:
        # Allow a longer extension-line gap (e.g. witness stopping at a centerline
        # or detail-callout break outside the shaft) when one end already matches
        # tightly and the other end reaches a unique vertex/edge along its witness ray.
        candidates=_scan(max_gap=13.5)
    return candidates


def _reference_drivers(expr, builder, accepted):
    """Find already published controls which alter this specific measured span."""
    named = re.compile(r'[A-Za-z_]\w*')
    used = set(named.findall(expr))
    formulas = []
    for variable in reversed(builder.vars_list):
        name = variable['name']
        if name in used and variable.get('expr') and name not in accepted:
            formulas.append((name, variable['expr']))
            used.update(named.findall(variable['expr']))
    baseline = eval_expr(expr, builder.env)
    drivers = []
    for name in sorted(accepted & used):
        probe = dict(builder.env)
        probe[name] += max(0.001, abs(probe[name]) * 0.0001)
        for target, formula in reversed(formulas):
            probe[target] = eval_expr(formula, probe)
        if abs(eval_expr(expr,probe)-baseline) > 1e-7:
            drivers.append(name)
    return drivers


def bind_automatic_dimensions(builder, pages, marks, coverage, mutations, stats, bore_candidates=None, reserved=(),
                              witnessed_fills=None):
    preserved_extensions={e.dxf.handle for mark in marks for e in mark.readout_extensions}
    references=[mark for mark in marks if mark.label.reference]
    marks=[mark for mark in marks if not mark.label.reference]
    add_contour_junction(builder,pages,marks,coverage,mutations,set(reserved))
    physical=physical_edges(builder,coverage)
    locations=HoleLocations(builder,coverage)
    bore_candidates=bore_candidates or {}
    matches=[]
    for mark in marks:
        if not all(entity.is_alive for entity in mark.strokes):
            pending_dimension(mark,stats,'overlappingGeometry')
            continue
        candidates=_matched_contours(mark,physical)
        if not candidates and id(mark) in bore_candidates:
            pair=separate_bore_witnesses(mark,physical[mark.page])
            if pair:
                candidates.append(pair)
        if len(candidates)==1:
            matches.append((mark,*candidates[0]))
        elif not candidates and (centers:=locations.match(mark)):
            a,b=centers
            bounds=(min(a.point.x,b.point.x),min(a.point.y,b.point.y),
                    max(a.point.x,b.point.x),max(a.point.y,b.point.y))
            matches.append((mark,bounds,{'centers':centers},(a.point,None),(b.point,None)))
        else:
            pending_dimension(mark,stats,'unmatchedGeometry')

    # A scale read from the drawing takes precedence. With no printed scale,
    # two independent spans can corroborate a local factor for one feature.
    ratios=defaultdict(list)
    for mark,_,row,a,b in matches:
        if not mark.label.limit_word:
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
    verified_scales=defaultdict(set)
    def matched_in_order():
        yield from sorted(matches,key=lambda item:(item[0].axis,item[0].ends[1]-item[0].ends[0]))
        # Bore and station solving can change the coordinates attached to the
        # same endpoints. Read their final formulas before deriving references.
        if references and output:
            material=physical_edges(builder,coverage,part_only=True)
            for mark in references:
                candidates=_matched_contours(mark,material)
                if len(candidates)==1 and all(e.is_alive for e in mark.strokes):
                    yield (mark,*candidates[0])
                else:
                    pending_dimension(mark,stats,'unmatchedGeometry')

    for mark,limits,row,a,b in matched_in_order():
        label=mark.label
        axis=mark.axis
        measured=b[0][axis]-a[0][axis]
        page=pages[mark.page-1]
        scale,note=resolve_scale(page,limits)
        if not note and applicable_scale_notes(page,limits):
            pending_dimension(mark,stats,'uncertainScale')
            continue
        design_value=label.value+(sum(label.deviation)/2 if label.deviation else 0)
        sp_arrow=mark.ends[1]-mark.ends[0]
        if (not note and not label.limit_word and label.scale_hint and (
                abs(measured-design_value*label.scale_hint)<=max(.032,.0025*measured)
                or (abs(measured-sp_arrow)<=.095
                    and abs(sp_arrow-design_value*label.scale_hint)<=max(.032,.0025*sp_arrow)))):
            scale=measured/design_value
        elif not note and not label.limit_word and label.scale_hint and abs(label.scale_hint-1.0)>.005:
            scale=label.scale_hint
        if label.limit_word:
            # Only drive a bound already depicted at the working size. A
            # permissible span inside the interval must stay at its drawn size.
            matches_value=lambda factor: abs(measured-design_value*factor)<=.005
        elif label.deviation:
            upper_d,lower_d=label.deviation
            tol_band=abs(upper_d-lower_d)
            matches_value=lambda factor: (
                abs(measured-design_value*factor)<=.045
                or (tol_band>0
                    and (label.value+lower_d)*factor-.004 <= measured <= (label.value+upper_d)*factor+.004
                    and abs(measured/factor-design_value)<=min(.45*tol_band,.10)))
        elif label.limits:
            upper,lower=label.limits
            # A plotted section can depict any valid size within its limits.
            # Keep the permitted baseline shift small in paper units.
            matches_value=lambda factor: (lower*factor-.045 <= measured <= upper*factor+.045
                                          and abs(measured-label.value*factor)<=.12)
        else:
            matches_value=lambda factor: (round(measured/factor,label.precision)==label.value
                                          or (abs(measured-label.value*factor)<=min(.032,.005*measured)
                                              and abs(measured/factor-label.value)<=.030))
        if label.reference and not note and len(verified_scales[id(row)])==1:
            scale=next(iter(verified_scales[id(row)]))
        if not note and not (label.reference or label.limit_word) and not matches_value(scale):
            series=ratios[id(row)]
            factor=median(r for _,r in series)
            if len({i for i,_ in series})==2 and all(abs(r-factor)<.0015*factor for _,r in series):
                scale=measured/label.value
            else:
                nearby=[n for n in page.get('scaleNotes',[]) if n['scale'] and not n.get('sheet')
                        and matches_value(n['scale'])
                        and limits[0]-page['x']-35<=n['x']<=limits[2]-page['x']+35
                        and limits[1]-75<=n['y']<=limits[3]+20]
                if len({n['scale'] for n in nearby})==1:
                    scale=nearby[0]['scale']
        bores=() if label.reference else bore_candidates.get(id(mark),())
        if bores:
            scale=bores[0]['scale']
        if not .001<=scale<=1000 or not matches_value(scale):
            pending_dimension(mark,stats,'unmatchedValue')
            continue
        centers=row.get('centers')
        tolerance={}
        role='HoleSpacing' if centers else 'BoreDiameter' if bores else 'Diameter' if label.diameter else 'Length'
        if label.limit_word:
            role=label.limit_word.rstrip('.').title()+role
        name=f'P{mark.page}_{role}{len(design_names)+1}'
        expressions=(a[1],b[1])
        if label.reference:
            expr=f"(({b[1][axis]})-({a[1][axis]}))/{scale:.12g}"
            accepted={name for source in output if not source.get('referenceOnly')
                      for name in ([source['directControl']] if source.get('directControl') else source['parameters'])}
            affected=_reference_drivers(expr,builder,accepted)
            if not affected:
                pending_dimension(mark,stats,'unchangedReadout')
                continue
            if 'Tol_State' in builder.env:
                inverted=False
                for ts in (0.0,1.0):
                    env_ts={**builder.env,'Tol_State':ts}
                    for vrow in builder.vars_list:
                        if vrow.get('expr'):
                            env_ts[vrow['name']]=eval_expr(vrow['expr'],env_ts)
                    if eval_expr(expr,env_ts)<=1e-3:
                        inverted=True
                        break
                if inverted:
                    continue
            direct=None
        elif centers:
            result=locations.bind(mark,centers,scale,name,mutations)
            if result is None:
                pending_dimension(mark,stats,'unmatchedCenterControls')
                continue
            direct,tolerance=result
            affected=[direct]
            expr=direct
            expressions=tuple(tuple(center.expressions) for center in centers)
            design_names.add(direct)
            stats['matchedCenterDimensions']+=1
        else:
            expr=f"(({b[1][axis]})-({a[1][axis]}))/{scale:.12g}"
            derived_only={v['name'] for v in builder.vars_list
                          if v.get('expr') and v['name'] not in design_names
                          and v['name'] not in builder.tol_vars and v['name'] not in driven_stations}
            all_expandable=derived_only | driven_stations
            expanded_derived=expand_driven_controls(expr,builder,derived_only)
            expanded_full=expand_driven_controls(expr,builder,all_expandable)
            affected=[name for name in (*row['parameters'],*row.get('steps',{}))
                      if name in test_names and (re.search(r"\b"+re.escape(name)+r"\b",expr)
                                                 or re.search(r"\b"+re.escape(name)+r"\b",expanded_derived)
                                                 or re.search(r"\b"+re.escape(name)+r"\b",expanded_full))]
            free_pool={k for k in affected if k in mutations and row.get('parameters',{}).get(k)!='斜面角度'}
            free_affine=affine_controls(expanded_full,builder,free_pool) if free_pool else []
            trial = eval_expr(expr,adjusted)
            if not bores and (not affected or (not (label.deviation or label.limits or label.limit_word)
                                              and abs(trial-measured/scale)<.0001 and not free_affine)):
                pending_dimension(mark,stats,'unchangedReadout')
                continue
            direct=affected[0] if (len(affected)==1 and abs(builder.env[affected[0]]-measured/scale)<.002
                                  and abs(adjusted[affected[0]]-trial)<.002) else None
        # Toleranced readings are design controls. Reuse the actual station
        # degrees of freedom and solve for a station rather than adding an
        # isolated number which only moves the annotation.
        if bores:
            current=bores[0]
            center=sum(current['walls'])/2
            shared=(tuple(sorted((z['page'],z['axis'],z['span'],z['walls']) for z in bores)),_key(label))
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
        elif not label.reference and not centers and (label.deviation or label.limits or label.limit_word):
            derived_stations={v['name'] for v in builder.vars_list
                              if v.get('expr') and v['name'] not in design_names and v['name'] not in builder.tol_vars}
            expandable=driven_stations | derived_stations
            eligible={k for k in affected if k in mutations and row.get('parameters',{}).get(k)!='斜面角度'}
            center=(a[0][axis]+b[0][axis])/2
            signature=(id(row),axis,tuple(str(point[axis]) for point in expressions),_key(label))
            if label.diameter and signature in driven_diameters:
                direct,tolerance=driven_diameters[signature]
            else:
                changes={}
                if label.diameter:
                    dia_eligible=set(eligible)
                    for point,sign in zip(expressions,(-1,1)):
                        coordinate=expand_driven_controls(str(point[axis]),builder,expandable)
                        values=affine_controls(coordinate,builder,dia_eligible)
                        if not values:
                            break
                        driven,weight=max(values,key=lambda x:abs(x[1]))
                        target_coord=f'({center:.12g})+({sign*scale/2:.12g})*{name}'
                        changes[driven]=solve_affine_control(coordinate,builder,driven,target_coord,weight)
                        dia_eligible.remove(driven)
                    if len(changes)!=2:
                        changes={}
                if not changes:
                    expanded=expand_driven_controls(expr,builder,expandable)
                    values=affine_controls(expanded,builder,eligible)
                    by_name=dict(values)
                    # Prefer the farther extension so a chain retains its
                    # common manufacturing datum.
                    b_expanded=expand_driven_controls(str(b[1][axis]),builder,expandable)
                    preferred=[(key,by_name[key]) for key,_ in affine_controls(b_expanded,builder,eligible)
                               if key in by_name and abs(by_name[key])>=.90/max(scale,1)]
                    if preferred or values:
                        driven,weight=max(preferred or values,key=lambda pair:abs(pair[1]))
                        changes[driven]=solve_affine_control(expanded,builder,driven,name,weight)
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
        elif not label.reference and not centers and direct is None:
            # Expose the printed multi-station / rescaled dimension and solve an
            # existing station algebraically rather than leaking raw station offsets.
            derived_stations={v['name'] for v in builder.vars_list
                              if v.get('expr') and v['name'] not in design_names and v['name'] not in builder.tol_vars}
            expandable=driven_stations | derived_stations
            eligible={k for k in affected if k in mutations and row.get('parameters',{}).get(k)!='斜面角度'}
            changes={}
            if label.diameter:
                center=(a[0][axis]+b[0][axis])/2
                dia_eligible=set(eligible)
                for point,sign in zip(expressions,(-1,1)):
                    coordinate=expand_driven_controls(str(point[axis]),builder,expandable)
                    values=affine_controls(coordinate,builder,dia_eligible)
                    if not values:
                        break
                    driven,weight=max(values,key=lambda x:abs(x[1]))
                    target_coord=f'({center:.12g})+({sign*scale/2:.12g})*{name}'
                    changes[driven]=solve_affine_control(coordinate,builder,driven,target_coord,weight)
                    dia_eligible.remove(driven)
                if len(changes)!=2:
                    changes={}
            if not changes:
                expanded=expand_driven_controls(expr,builder,expandable)
                coefficients=affine_controls(expanded,builder,eligible)
                if not coefficients:
                    if label.scale_hint:
                        pending_dimension(mark,stats,'unchangedReadout')
                        continue
                else:
                    by_name=dict(coefficients)
                    b_expanded=expand_driven_controls(str(b[1][axis]),builder,expandable)
                    preferred=[(key,by_name[key]) for key,_ in affine_controls(b_expanded,builder,eligible)
                               if key in by_name and abs(by_name[key])>=.90/max(scale,1)]
                    driven,weight=max(preferred or coefficients,key=lambda pair:abs(pair[1]))
                    changes={driven:solve_affine_control(expanded,builder,driven,name,weight)}
            if changes:
                if register_driven_size(builder,name,label,mutations,changes,step=min(.08,.38*design_value)) is None:
                    if label.scale_hint:
                        pending_dimension(mark,stats,'unchangedReadout')
                        continue
                else:
                    direct=name
                    affected=[name]
                    design_names.add(name)
                    driven_stations.update(changes)
        elif not centers and direct and abs(builder.env[direct]-label.value)<=.00005:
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
            vertical=bool(axis),text=label.dimension_text(prefix),dimdec=label.precision,
            dimtxt=max(.25,text_size),dimasz=size,text_pos=tuple(c/scale for c in label.center),
            horizontal_text=not label.vertical_text,dimtmove=2,dimtofl=1,dimension_guide=True,basic=label.basic,
            tol_param=direct if tolerance else None,dimtdec=label.tolerance_precision,
            nominal_deviation_prefix=prefix if label.deviation else None,
            decimal_separator=',' if ',' in label.text else '.')
        retained=sorted(e.dxf.handle for e in mark.readout_extensions)
        guides=builder.bind_vertices[-2:]
        old=hide_source_strokes(builder,(e for e in mark.strokes if e.dxf.handle not in preserved_extensions))
        stats['retainedReadoutExtensions']+=len(retained)
        selection=set_annotation_group(builder,handle,retained)
        adaptive=not (tolerance or label.reference)
        if adaptive:
            track_readout_precision(builder,handle,label.precision)
        output.append(dict(handle=handle,parameter=affected[0],parameters=affected,view=row.get('view') or f"P{mark.page}",
                           page=mark.page,scale=scale,precision=label.precision,box=list(label.box),multiplier=1,
                           directControl=direct,
                           axis=axis,diameter=bool(label.diameter),
                           axisCenterMm=(a[0][axis]+b[0][axis])/2,
                           drawnSpanMm=measured,witnessSpanMm=mark.ends[1]-mark.ends[0],viewBoundsMm=list(limits),
                           projection=expr,sourceText=label.text,wholeDimension=True,automatic=True,hiddenSourceHandles=old,
                           deviationPrecision=label.tolerance_precision,
                           replacedStrokes=len(old),retainedReadoutExtensions=retained,adaptivePrecision=adaptive,
                           **selection,**tolerance))
        if witnessed_fills is not None:
            witnessed_fills.append((output[-1],mark.source_arrows))
        if label.limit_word:
            output[-1]['singleLimit']=label.limit_word.upper().rstrip('.')
        if label.reference:
            output[-1]['referenceOnly']=True
            stats['linkedReferenceReadouts']+=1
        else:
            verified_scales[id(row)].add(scale)
        if retained:
            extension_claims.append((output[-1],axis,guides))
        if mark.review is not None:
            mark.review.update(status='candidate',reason='awaitingReload',dimensionHandle=handle,
                               parameters=affected,scale=scale,view=output[-1]['view'])
    bind_readout_extensions(builder,extension_claims)
    stats['retainedReferences']=len(references)-stats['linkedReferenceReadouts']
    stats['wholeDimensions']=len(output)
    coverage['boreModels']=bore_models
    coverage['sourceDesignNames']=sorted(design_names)
    return output
