"""Bind linear location dimensions to confirmed circle centers in the same view."""
from collections import defaultdict
import math
from dataclasses import dataclass, field

from ezdxf.math import Vec2

from dimension_controls import new_control, refresh_variables
from engine.param_builder import eval_expr


@dataclass
class Center:
    point: Vec2
    circles: list
    expressions: list = field(default_factory=list)
    parents: set = field(default_factory=set)
    driven: set = field(default_factory=set)


class HoleLocations:
    def __init__(self, builder, coverage):
        self.builder = builder
        self.pages = defaultdict(list)
        self.axes = {}
        self.reference_count = 0
        self.centerlines = defaultdict(list)
        for entity in builder.msp.query('LINE LWPOLYLINE'):
            if not entity.dxf.layer.startswith('PDF'):
                continue
            if entity.dxftype() == 'LINE':
                a,b = Vec2(entity.dxf.start),Vec2(entity.dxf.end)
            elif len(entity) == 2 and not (entity.closed or entity.has_arc):
                a,b = map(Vec2,entity.get_points('xy'))
            else:
                continue
            axis = int(abs(a.x-b.x)>abs(a.y-b.y))
            if abs(a[axis]-b[axis])>.02:
                continue
            position = (a[axis]+b[axis])/2
            span = sorted((a[1-axis],b[1-axis]))
            self.centerlines[axis,math.floor(position/.05)].append((position,*span))
        rows = {row['handle']:row for row in builder.bind_circles}
        for feature in coverage['bound']:
            handle = feature['handle']
            if feature['kind'] != 'circle' or handle not in rows:
                continue
            circle = builder.doc.entitydb[handle]
            if not circle.is_alive or circle.dxf.layer != 'PARAM_OUTLINE':
                continue
            point = Vec2(circle.dxf.center)
            sites = self.pages[feature['page']]
            center = next((site for site in sites if site.point.distance(point) <= .016), None)
            if center is None:
                center = Center(point, [])
                sites.append(center)
            center.circles.append(rows[handle])

    def leads_to_center(self, mark, index, point, direction):
        axis = mark.axis
        foot = mark.feet[index]*direction
        center = point[1-axis]*direction
        bucket = math.floor(point[axis]/.05)
        intervals = [tuple(sorted((a*direction,b*direction)))
                     for i in range(bucket-1,bucket+2)
                     for x,a,b in self.centerlines[axis,i] if abs(x-point[axis])<=.025]
        reach = foot
        gap = min(2.1,max(.22,2.25*mark.arrow_size))
        for lower,upper in sorted(intervals):
            if lower>reach+gap:
                break
            if upper>reach:
                reach=upper
            if reach>=center-.05:
                return True
        return False

    def witness(self, mark, index):
        axis = mark.axis
        along, foot = mark.ends[index], mark.feet[index]
        direction = 1 if foot > mark.height else -1
        candidates = []
        for center in self.pages[mark.page]:
            paper_radius = max(row['dia_val'] for row in center.circles)/2
            if abs(center.point[axis]-along) > .025:
                continue
            gap = (center.point[1-axis]-foot)*direction
            if (abs(gap)<=max(.12,min(.65,mark.arrow_size))
                    or 0<gap<=min(50,max(5*paper_radius,8*mark.arrow_size))
                    and self.leads_to_center(mark,index,center.point,direction)):
                candidates.append(center)
        return candidates[0] if len(candidates) == 1 else None

    def match(self, mark):
        if mark.label.diameter:
            return None
        endpoints = tuple(self.witness(mark, index) for index in range(2))
        return endpoints if all(endpoints) and endpoints[0] is not endpoints[1] else None

    def link_circle_centers(self, center):
        if center.expressions:
            return
        self.reference_count += 1
        for axis,key in enumerate('xy'):
            name = f'HoleCenter{self.reference_count}_{key.upper()}'
            self.builder.add_var(name,center.point[axis])
            center.expressions.append(name)
            for row in center.circles:
                local_origin = row['c'+key+'_val']-center.point[axis]
                row['c'+key+'_expr'] = f'{name}+({local_origin:.12g})'

    def bind(self, mark, endpoints, scale, name, mutations):
        low, high = endpoints
        axis = mark.axis
        pair = (id(low), id(high), axis)
        reading = (mark.label.value,mark.label.limits,mark.label.deviation,mark.label.limit_word.upper().rstrip('.'),scale)
        if prior := self.axes.get(pair):
            previous, tolerance, previous_reading = prior
            if previous_reading == reading:
                return previous, tolerance
            return None
        # Keep the first referenced center fixed and extend existing chains.
        # A center already used as a datum or driven on this axis is never
        # reassigned by another dimension.
        if axis not in high.parents and axis not in high.driven:
            datum, target, sign = low, high, 1
        elif axis not in low.parents and axis not in low.driven:
            datum, target, sign = high, low, -1
        else:
            return None
        value = mark.label.value
        if mark.label.deviation:
            value += sum(mark.label.deviation)/2
        expected = datum.point[axis]+sign*scale*value
        if abs(expected-target.point[axis]) > .12:
            return None
        step = max(10**(-mark.label.precision), min(.1, value*.045))
        tolerance = new_control(self.builder, name, mark.label, mutations, step)
        self.link_circle_centers(datum)
        self.link_circle_centers(target)
        position = target.expressions[axis]
        variable = next(row for row in self.builder.vars_list if row['name']==position)
        variable['expr'] = f'{datum.expressions[axis]}+({sign*scale:.12g})*{name}'
        refresh_variables(self.builder)
        key = 'xy'[axis]
        for row in target.circles:
            row['c'+key+'_val'] = eval_expr(row['c'+key+'_expr'],self.builder.env)
        datum.parents.add(axis)
        target.driven.add(axis)
        self.axes[pair] = (name, tolerance, reading)
        return name, tolerance
