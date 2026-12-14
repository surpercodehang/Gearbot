"""Retire independent PDF solid-fill loops owned by replaced arrowheads."""
from collections import defaultdict
from itertools import permutations
import math
import re

from ezdxf.math import Vec2
from ezdxf.path import from_hatch_boundary_path


def replace_arrow_fills(space, witnessed):
    # Match against the witnessed source corners. A native DIM may choose a
    # different arrow size or flip it to fit a narrow gap.
    owners=defaultdict(list)
    for row,triangles in witnessed:
        for triangle in triangles:
            center=sum(triangle,Vec2(0,0))/3
            owners[math.floor(center.x),math.floor(center.y)].append((triangle,row))
    if not owners:
        return 0

    replaced=0
    for hatch in list(space.query('HATCH')):
        if (not re.match(r'^PDF(?:\d+)?_',hatch.dxf.layer,re.I) or not hatch.dxf.solid_fill
                or (hatch.gradient is not None and hatch.gradient.kind) or hatch.dxf.associative):
            continue
        paths=list(hatch.paths)
        if any(path.source_boundary_objects for path in paths):
            continue
        loops=[]
        for boundary in paths:
            path=from_hatch_boundary_path(boundary,hatch.ocs(),hatch.dxf.elevation.z)
            points=list(path.control_vertices())
            if not points:
                break
            box=(min(p.x for p in points),min(p.y for p in points),
                 max(p.x for p in points),max(p.y for p in points))
            triangle=()
            if (path.is_closed and not path.has_curves and not path.has_sub_paths and len(points)==4
                    and all(abs(p.z)<1e-8 for p in points)):
                triangle=tuple(Vec2(p) for p in points[:3])
            loops.append((box,triangle))
        if len(loops)!=len(paths):
            continue

        kept=[]
        for i,(box,triangle) in enumerate(loops):
            owner=None
            if triangle:
                center=sum(triangle,Vec2(0,0))/3
                gx,gy=math.floor(center.x),math.floor(center.y)
                owners_here={}
                for x in range(gx-1,gx+2):
                    for y in range(gy-1,gy+2):
                        for corners,row in owners.get((x,y),()):
                            tolerance=min(.035,.08*min(p.distance(corners[k-1]) for k,p in enumerate(corners)))
                            if any(all(a.distance(b)<=tolerance for a,b in zip(order,triangle))
                                   for order in permutations(corners)):
                                owners_here[row['handle']]=row
                # Keep touching or nested islands in compound fills intact.
                if len(owners_here)==1 and not any(
                    j!=i and a<=box[2] and c>=box[0] and b<=box[3] and d>=box[1]
                    for j,((a,b,c,d),_) in enumerate(loops)
                ):
                    owner=next(iter(owners_here.values()))
            if owner is None:
                kept.append(paths[i])
                continue
            owner.setdefault('replacedArrowFills',[]).append(
                dict(sourceHandle=hatch.dxf.handle,vertices=[list(p) for p in triangle]))
            replaced+=1
        if not kept:
            if paths:
                space.delete_entity(hatch)
        elif len(kept)<len(paths):
            hatch.paths.paths[:]=kept
    return replaced
