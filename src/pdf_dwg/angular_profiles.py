"""Bind witnessed pairs of chamfer flanks and their neighboring straight faces."""
from dataclasses import dataclass
import math

from ezdxf.math import Vec2

from angular_dimensions import angle_between
from automatic_dimensions import (Mark, append_readout_extensions, collect_evidence, dimension_label,
                                   interpolate, line_parts, near)
from dimension_controls import (IDENTIFIER, affine_controls, expand_driven_controls, new_control,
                                refresh_variables, register_driven_size, solve_affine_control)
from dimension_glyphs import pdf_text_runs
from drawing_topology import read_stroke
from engine.param_builder import eval_expr
from inferred_features import put_style
from source_callouts import (bind_readout_extensions, hide_source_strokes, set_annotation_group,
                             track_readout_precision)


@dataclass
class Profile:
    angles: tuple
    pairs: tuple
    axis: Vec2
    supports: tuple
    linear: list
    scale: float
    copies: list
    retired: set


def midpoint(points):
    return (points[0]+points[1])/2


def pair_axis(mark):
    first,last=tuple(zip(*(line.ends for line in mark.flanks)))
    across=(first[1]-first[0]).normalize()
    axis=across.orthogonal()
    between=midpoint(last)-midpoint(first)
    if between.dot(axis)<0:
        axis=-axis
    if abs(between.dot(across))>.085:
        return None
    if any(abs((b-a).dot(axis))>.065 or a.distance(b)<.8 for a,b in (first,last)):
        return None
    if any(not 3<=angle_between(line.vector,axis)<86 for line in mark.flanks):
        return None
    return axis


def contacts(lines,flanks,which,axis,exclude):
    picked=[]
    for part in flanks:
        point=part.ends[which]
        weight=part.entity.dxf.get('lineweight',-1)
        matches=[line for line in lines if line.entity.dxf.handle not in exclude
                 and line.entity.dxf.layer==part.entity.dxf.layer
                 and line.entity.dxf.get('lineweight',-1)==weight
                 and min(point.distance(p) for p in line.ends)<.045
                 and abs(line.vector.normalize().dot(axis))>.999]
        if len(matches)!=1:
            return []
        picked.append(matches[0])
    return picked


def along_marks(outside,knee,axis,marks):
    center=midpoint(knee)
    across=axis.orthogonal()
    candidates=[]
    for mark in marks:
        coordinate=mark.axis
        if mark.label.diameter and abs(across[coordinate])>.9999:
            ends=sorted(point[coordinate] for point in knee)
            if (max(abs(x-y) for x,y in zip(ends,mark.ends))<.06
                    and all(abs(x-center[1-coordinate])<1.5*mark.arrow_size for x in mark.feet)):
                candidates.append(('diameter',mark,ends[1]-ends[0]))
        elif not mark.label.diameter and abs(axis[coordinate])>.9999:
            ends=sorted((outside[0][coordinate],knee[0][coordinate]))
            if max(abs(x-y) for x,y in zip(ends,mark.ends))<.06:
                cross_span=sorted(point[1-coordinate] for point in (*outside,*knee))
                if all(cross_span[0]-.1<=x<=cross_span[-1]+.1 for x in mark.feet):
                    candidates.append(('width',mark,ends[1]-ends[0]))
    return candidates


def inline_width(space,page,outside,knee,axis):
    coordinate=int(abs(axis.y)>abs(axis.x))
    if abs(axis[coordinate])<.9999:
        return None
    lo,hi=sorted((outside[0][coordinate],knee[0][coordinate]))
    lower,upper=sorted(point[1-coordinate] for point in knee)
    margin=33
    points=[*outside,*knee]
    l,r=min(p.x for p in points),max(p.x for p in points)
    b,t=min(p.y for p in points),max(p.y for p in points)
    region=(l-page['x']-margin,b-margin,r-page['x']+margin,t+margin)
    runs=pdf_text_runs([page]).get(page['page'],[])
    arrows,lines,labels,boxes,ink=collect_evidence(space,page,region,runs)
    candidates=[]
    for group in arrows[coordinate].values():
        for first in group:
            height=first.tip[1-coordinate]
            if (abs(first.tip[coordinate]-lo)>.045 or not lower<height<upper
                    or first.direction[coordinate]>-.9):
                continue
            for second in near(arrows[coordinate],height):
                if (abs(second.tip[coordinate]-hi)>.045 or abs(second.tip[1-coordinate]-height)>.035
                        or second.direction[coordinate]<.9):
                    continue
                size=(first.length+second.length)/2
                body=line_parts(lines[coordinate],lo,hi,height,size)
                if not body:
                    continue
                extras=[line for line in near(lines[coordinate],height) if abs(line.height-height)<.04
                        and ((abs(line.hi-lo)<.045 and line.lo<lo-.5)
                             or (abs(line.lo-hi)<.045 and line.hi>hi+.5))]
                label=dimension_label(labels,boxes,coordinate,lo,hi,height,body[1],extras)
                if label is None or label.diameter or label.reference:
                    continue
                mark=Mark(page['page'],coordinate,height,(lo,hi),(height,height),label,
                          [*first.entities,*second.entities,*body[0],*label.entities],size,
                          source_arrows=(first.vertices,second.vertices))
                append_readout_extensions(mark,extras,True)
                candidates.append(('inlineWidth',mark,hi-lo))
    return candidates[0] if len(candidates)==1 else None


def fit_scale(page,linear,points):
    scales={note['scale'] for note in page.get('scaleNotes',[]) if note['scale']
            and (Vec2(note['x']+page['x'],note['y'])-midpoint(points)).magnitude<max(34,points[0].distance(points[1]))}
    def matches(ratio):
        return all(abs(span-mark.label.value*ratio)<(.005 if mark.label.limit_word else max(.018,.0008*span))
                   for _,mark,span in linear)
    printed=[ratio for ratio in scales if matches(ratio)]
    if printed:
        return printed[0] if len(printed)==1 else None
    ratios=[span/mark.label.value for _,mark,span in linear if not mark.label.limit_word]
    if len(ratios)>=2 and max(ratios)-min(ratios)<.003*max(ratios):
        mean=sum(ratios)/len(ratios)
        usual=min((.1,.2,.25,.5,1,2,2.5,4,5,8,10,20),key=lambda value:abs(value-mean))
        return usual if (abs(usual-mean)<.003*mean and
                         all(abs(span-mark.label.value*usual)<.005 for _,mark,span in linear if mark.label.limit_word)) else None
    return 1 if all(abs(span-mark.label.value)<(.005 if mark.label.limit_word else .025) for _,mark,span in linear) else None


def match_profiles(space,pages,angles,linework,marks,reserved):
    paths={}
    for outer in angles:
        pair=outer.flanks
        axis=pair_axis(outer)
        if axis is None:
            continue
        following=[other for other in angles if other is not outer and other.page==outer.page
                   and all(min(p.ends[1].distance(q.ends[0]) for q in other.flanks)<.045 for p in pair)]
        if len(following)<=1:
            paths[id(outer)]=(axis,following)
    middle={id(other) for _,group in paths.values() for other in group}
    profiles=[]
    used=set()
    for outer in angles:
        if id(outer) not in paths or id(outer) in middle:
            continue
        axis,next_angles=paths[id(outer)]
        chain=[outer,*next_angles]
        if len(chain)>1 and (id(chain[1]) not in paths or paths[id(chain[1])][1]
                             or axis.dot(paths[id(chain[1])][0])<.9998):
            continue
        across=axis.orthogonal()
        pairs=tuple(tuple(sorted(mark.flanks,key=lambda p:p.ends[0].dot(across))) for mark in chain)
        if len(pairs)==2 and any(a.ends[1].distance(b.ends[0])>.045 for a,b in zip(*pairs)):
            continue
        page=pages[outer.page-1]
        lines=linework[outer.page]
        protected=reserved | {e.dxf.handle for mark in chain for e in mark.strokes}
        flank_handles={e.entity.dxf.handle for pair in pairs for e in pair}
        excluded=protected | flank_handles | used
        supports=contacts(lines,pairs[0],0,across,excluded)
        if not supports:
            continue
        if len(pairs)>1:
            inner=contacts(lines,pairs[-1],1,axis,excluded)
            if not inner:
                continue
            supports.extend(inner)
        outside=tuple(e.ends[0] for e in pairs[0])
        knee=tuple(e.ends[1] for e in pairs[0])
        linear=along_marks(outside,knee,axis,[m for m in marks if m.page==outer.page])
        if not any(k=='width' for k,_,_ in linear):
            if width:=inline_width(space,page,outside,knee,axis):
                linear.append(width)
        duplicate=[k for k,_,_ in linear if sum(key==k for key,_,_ in linear)>1]
        linear=[item for item in linear if item[0] not in duplicate]
        scale=fit_scale(page,linear,knee) if linear else None
        if scale is None:
            linear=[]
        actual={line.entity.dxf.handle for line in supports}|flank_handles
        if used&actual:
            continue
        linear_handles={e.dxf.handle for _,mark,_ in linear for e in (*mark.strokes,*mark.readout_extensions)}
        copies=nearby_ink(space,pairs,supports,axis,excluded|actual|linear_handles)
        profile=Profile(tuple(chain),pairs,axis,tuple(supports),linear,scale or 1.,copies,
                        actual|{e.dxf.handle for e,_ in copies})
        used.update(profile.retired)
        profiles.append(profile)
    return profiles


def on_edge(point,line):
    a,b=line.ends
    difference=b-a
    t=(point-a).dot(difference)/difference.dot(difference)
    if -.001<=t<=1.001 and line.distance(point)<.05:
        return max(0.,min(1.,t))
    return None


def nearby_ink(space,pairs,supports,axis,excluded):
    """Record local hatch ends and projection strokes before any source edit."""
    moving=[line for pair in pairs for line in pair]+supports
    nodes=[point for pair in moving for point in pair.ends]
    l,r=min(p.x for p in nodes),max(p.x for p in nodes)
    b,t=min(p.y for p in nodes),max(p.y for p in nodes)
    result=[]
    for entity in space.query('LINE LWPOLYLINE'):
        if entity.dxf.handle in excluded or not entity.dxf.layer.startswith('PDF'):
            continue
        if entity.dxftype()=='LWPOLYLINE' and (entity.has_arc or entity.closed or len(entity)>90):
            continue
        trace=read_stroke(entity)
        if not trace or not all(l-.055<=p.x<=r+.055 and b-.055<=p.y<=t+.055 for p in trace.points):
            continue
        a,z=trace.points[0],trace.points[-1]
        vector=z-a
        if vector.magnitude<.24:
            continue
        if len(trace.points)==2:
            slim=entity.dxf.get('lineweight',-1)<max(line.entity.dxf.get('lineweight',-1) for line in moving)
            if not slim or abs(abs(vector.normalize().dot(axis))-math.sqrt(.5))>.05:
                continue
            if any(on_edge(p,line) is not None for line in moving for p in (a,z)):
                result.append((entity,trace.points))
        elif (abs(vector.normalize().dot(axis))<.003 and all(any(p.distance(q)<.045 for q in nodes) for p in (a,z))
              and all(abs((p-a).det(vector.normalize()))<.03 for p in trace.points)):
            result.append((entity,trace.points))
    return result


def world(axis,axial,cross):
    return tuple(f'({axis[i]:.12g})*({axial})+({axis.orthogonal()[i]:.12g})*({cross})'
                 for i in (0,1))


def render_linear(builder,mark,name,tolerance,scale,first,second,inline,anchor):
    label=mark.label
    measured=mark.ends[1]-mark.ends[0]
    base=[0.,0.]
    base[1-mark.axis]=mark.height/scale
    l,b,r,t=label.box
    prefix=(label.markers+' ' if label.markers else '')+('%%c ' if label.diameter else '')
    points=[tuple(f'({p})/{scale:.12g}' for p in point) for point in (first,second)]
    handle=builder.add_param_linear_dim(*points,tuple(base),0,0,scale,anchor,
        vertical=bool(mark.axis),text=label.dimension_text(prefix),dimdec=label.precision,dimtxt=max(.25,.66*min(r-l,t-b)),
        dimasz=min(mark.arrow_size,measured/3.4),text_pos=tuple(v/scale for v in label.center),
        horizontal_text=not label.vertical_text,dimtmove=2,dimtofl=1,dimension_guide=True,
        tol_param=name if tolerance else None,dimtdec=label.tolerance_precision,
        nominal_deviation_prefix=prefix if label.deviation else None,
        decimal_separator=',' if ',' in label.text else '.',suppress_extensions=inline)
    guides=builder.bind_vertices[-2:]
    retained=sorted({e.dxf.handle for e in mark.readout_extensions})
    hidden=hide_source_strokes(builder,[e for e in mark.strokes if e.dxf.handle not in retained])
    selection=set_annotation_group(builder,handle,retained)
    if not tolerance:
        track_readout_precision(builder,handle,label.precision)
    row=dict(handle=handle,page=mark.page,view=f'P{mark.page}',parameter=name,parameters=[name],
             directControl=name,scale=scale,precision=label.precision,sourceText=label.text,wholeDimension=True,
             projection=name,automatic=True,hiddenSourceHandles=hidden,retainedReadoutExtensions=retained,
             inlineFaces=inline,adaptivePrecision=not tolerance,**selection,**tolerance)
    if label.limit_word:
        row['singleLimit']=label.limit_word.upper().rstrip('.')
    if retained:
        bind_readout_extensions(builder,[(row,mark.axis,guides)])
    return row


def render_angle(builder,mark,name,tolerance,flanks,anchor,view=None):
    label=mark.label
    l,b,r,t=label.box
    # Keep both guide lines oriented outward so the smaller angle between
    # those rays is the printed included angle.
    first,second=[(inner,out) for out,inner in flanks]
    prefix=label.markers+' ' if label.markers else ''
    handle=builder.add_param_angular_dim(*first,*second,tuple(mark.base),0,0,1,anchor,
        text=f'{prefix}<>' if not tolerance else '<>',dimtxt=max(.35,.61*(t-b)),dimasz=mark.size,dimadec=label.precision,
        text_pos=tuple(label.center),dimtmove=2,dimtofl=1,dimension_guide=True,
        deviation_param=name if tolerance else None,tolerance_digits=label.tolerance_precision or 0,
        decimal_separator=',' if ',' in label.text else '.',
        nominal_deviation_prefix=prefix if tolerance else '')
    hidden=hide_source_strokes(builder,[e for e in mark.strokes if e.is_alive and not e.dxf.layer.startswith('PARAM_')])
    return dict(kind='angle',handle=handle,page=mark.page,view=view or f'P{mark.page}',parameter=name,parameters=[name],
                directControl=name,scale=1,precision=label.precision,sourceText=label.text,wholeDimension=True,
                projection=name,automatic=True,hiddenSourceHandles=hidden,adaptivePrecision=not tolerance,
                outsideLabel=bool(getattr(mark,'outside_label',False)),
                outsideArrows=bool(getattr(mark,'outside_arrows',False)),**tolerance)


def compile_profile(builder,profile,mutations,index,review,pages,witnessed_fills=None):
    axis=profile.axis
    across=axis.orthogonal()
    outer=profile.pairs[0]
    steps={}
    active=set()
    picked=[]
    for role,mark,_ in profile.linear:
        name=f'P{mark.page}_Chamfer{index}_'+('Diameter' if role=='diameter' else 'Width')
        steps[role]=(mark,name,new_control(builder,name,mark.label,mutations,step=.05))
        active.add(id(mark))
    diameter=steps.get('diameter')
    width=steps.get('width') or steps.get('inlineWidth')
    original_mid=midpoint([line.ends[1] for line in outer]).dot(across)
    outer_u=midpoint([line.ends[0] for line in outer]).dot(axis)
    knee_u0=midpoint([line.ends[1] for line in outer]).dot(axis)
    knee_u=f'{outer_u:.12g}+({profile.scale:.12g})*{width[1]}' if width else f'{knee_u0:.12g}'
    angle_controls=[]
    for j,mark in enumerate(profile.angles,1):
        name=f'P{mark.page}_Chamfer{index}_Angle{j}'
        angle_controls.append((name,new_control(builder,name,mark.label,mutations,step=1.)))
    outer_name=angle_controls[0][0]
    stations=[]
    mapped=[]
    for i,line in enumerate(outer):
        sign=-1 if i==0 else 1
        knee_v=f'{original_mid:.12g}+({sign*profile.scale/2:.12g})*{diameter[1]}' if diameter else f'{line.ends[1].dot(across):.12g}'
        outer_v=f'({knee_v})+({sign})*(({knee_u})-({outer_u:.12g}))*tan({outer_name}/2)'
        start=world(axis,outer_u,outer_v)
        joint=world(axis,knee_u,knee_v)
        stations.append((start,joint))
        mapped.append((line,(start,joint)))
        if len(profile.pairs)>1:
            inner=profile.pairs[1][i]
            inner_v=inner.ends[1].dot(across)
            inner_name=angle_controls[1][0]
            inner_u=f'({knee_u})+({sign})*(({knee_v})-({inner_v:.12g}))/tan({inner_name}/2)'
            stop=world(axis,inner_u,inner_v)
            mapped.append((inner,(joint,stop)))
    flanks={id(edge):coords for edge,coords in mapped}
    nodes=[(p,formula) for edge,coords in mapped for p,formula in zip(edge.ends,coords)]

    def reference(p):
        return next((value for point,value in nodes if p.distance(point)<.045),tuple(p))

    for edge in profile.supports:
        mapped.append((edge,tuple(reference(p) for p in edge.ends)))
    footprint=[point for edge,_ in mapped for point in edge.ends]
    anchor=(min(p.x for p in footprint)-15,min(p.y for p in footprint)-15)
    handles={}

    def replace(entity,coords,layer):
        handle=builder.add_param_polyline(coords,0,0,1,anchor,closed=False,layer=layer,
                                         lineweight=entity.dxf.get('lineweight',-1))
        put_style(builder,handle,[entity])
        return handle

    for edge,coords in mapped:
        handles[id(edge)]=replace(edge.entity,coords,'PARAM_OUTLINE')
    for entity,points in profile.copies:
        a,b=points[0],points[-1]
        first,last=(reference(p) for p in (a,b))
        if len(points)==2:
            ends=[]
            for point,formula in zip((a,b),(first,last)):
                if formula==tuple(point):
                    for edge,coords in mapped:
                        if (fraction:=on_edge(point,edge)) is not None:
                            formula=tuple(interpolate(x,y,fraction) for x,y in zip(*coords))
                            break
                ends.append(formula)
            coords=ends
        else:
            vector=b-a
            coords=[tuple(interpolate(x,y,(p-a).dot(vector)/vector.dot(vector)) for x,y in zip(first,last))
                    for p in points]
        replace(entity,coords,'PARAM_THIN')
    verification=[]
    for mark,(name,tolerance),pair in zip(profile.angles,angle_controls,profile.pairs):
        pair_handles=[handles[id(edge)] for edge in pair]
        row=render_angle(builder,mark,name,tolerance,[flanks[id(e)] for e in pair],anchor)
        if witnessed_fills is not None:
            witnessed_fills.append((row,mark.source_arrows))
        verification.append(dict(parameter=name,handles=pair_handles))
        mark.review.update(status='candidate',reason='awaitingReload',dimensionHandle=row['handle'],parameters=[name])
        picked.append(row)
    for role,(mark,name,tolerance) in steps.items():
        if role=='diameter':
            first,second=[formula[1] for formula in stations]
            if outer[0].ends[1][mark.axis]>outer[1].ends[1][mark.axis]:
                first,second=second,first
        else:
            first,second=stations[0]
            if outer[0].ends[0][mark.axis]>outer[0].ends[1][mark.axis]:
                first,second=second,first
            if role=='inlineWidth':
                first,second=([point[i] if i==mark.axis else mark.height for i in (0,1)] for point in (first,second))
        row=render_linear(builder,mark,name,tolerance,profile.scale,first,second,role=='inlineWidth',anchor)
        if witnessed_fills is not None:
            witnessed_fills.append((row,mark.source_arrows))
        if mark.review is None:
            l,b,r,t=mark.label.box
            offset=pages[mark.page-1]['x']
            mark.review=dict(page=mark.page,kind='linear',pointMm=[mark.label.center.x-offset,mark.label.center.y],
                             sourceText=mark.label.text,labelBoxMm=[l-offset,b,r-offset,t])
            review.append(mark.review)
        mark.review.update(status='candidate',reason='awaitingReload',dimensionHandle=row['handle'],parameters=[name])
        picked.append(row)
    return picked,active,verification


def _is_orthogonal(vec):
    m=vec.magnitude
    return m>1e-6 and min(abs(vec.x),abs(vec.y))<=.02*m


def _vertex_sheet_expr(vrow):
    return tuple(
        f"({vrow['a'+ax]:.10g})+({vrow['f'+ax]})" if vrow['f'+ax] else vrow['a'+ax]+vrow['v'+ax]
        for ax in 'xy')


def _eval_sheet_pt(expr_xy, env):
    return Vec2(*(eval_expr(str(c), env) if isinstance(c, str) else float(c) for c in expr_xy))


def _section_edges(builder, row, vertices):
    edges=[]
    for handle in row.get('handles', ()):
        ent=builder.doc.entitydb.get(handle)
        if not ent or ent.dxftype()!='LWPOLYLINE':
            continue
        pts=[Vec2(p) for p in ent.get_points('xy')]
        n=len(pts)
        for i in range(n if ent.closed else n-1):
            j=(i+1)%n
            if (handle,i) in vertices and (handle,j) in vertices and pts[i].distance(pts[j])>.02:
                edges.append((handle,i,j,pts[i],pts[j]))
    return edges


def _collinear_section_angles(row, slope_flank, vertices, builder):
    """Find inferred section Angle variables whose edges lie collinearly on slope_flank."""
    s0,s1=slope_flank.ends
    svec=s1-s0
    slen=svec.magnitude
    if slen<1e-6:
        return []
    sdir=svec/slen
    hits=[]
    rows_by_name={v['name']:v for v in builder.vars_list}
    for aname,refs in row.get('angles',{}).items():
        vrow=rows_by_name.get(aname)
        if not vrow or 'expr' in vrow:
            continue
        r0,r1=tuple(refs[0]),tuple(refs[1])
        if r0 not in vertices or r1 not in vertices:
            continue
        p0=Vec2(vertices[r0]['ax']+vertices[r0]['vx'],vertices[r0]['ay']+vertices[r0]['vy'])
        p1=Vec2(vertices[r1]['ax']+vertices[r1]['vx'],vertices[r1]['ay']+vertices[r1]['vy'])
        d=p1-p0
        if d.magnitude<.2:
            continue
        if abs(d.normalize().dot(sdir))<.996:
            continue
        if max(abs((p0-s0).det(sdir)),abs((p1-s0).det(sdir)))>.18:
            continue
        t0,t1=sorted(((p0-s0).dot(sdir),(p1-s0).dot(sdir)))
        if t1<-2.5 or t0>slen+2.5:
            continue
        hits.append((t0,t1,aname,r0,r1))
    hits.sort()
    return hits


def _orient_outward(p0, p1, expr0, expr1, center, tip):
    """Orient a flank segment from near `center` toward `tip` (outer end first for render_angle)."""
    target_dir=(tip-center).normalize()
    if (p1-p0).normalize().dot(target_dir)>=0:
        return expr1,expr0
    return expr0,expr1


def _preserves_view_callouts(builder, trial_env, view_name, existing_callouts):
    """Ensure mutating a newly bound angle does not drift already-bound dimensions in the same view."""
    if not existing_callouts:
        return True
    for c in existing_callouts:
        if c.get('referenceOnly') or c.get('kind') in ('angle', 'radius'):
            continue
        if c.get('view') != view_name:
            continue
        proj = c.get('projection')
        direct = c.get('directControl')
        if not proj or not direct or direct not in trial_env:
            continue
        try:
            p_nom = eval_expr(proj, builder.env)
            p_tri = eval_expr(proj, trial_env)
        except (ValueError, ZeroDivisionError, OverflowError):
            return False
        if abs(p_nom - builder.env[direct]) > 1e-3 or abs(p_tri - trial_env[direct]) > 1e-3:
            return False
    return True


def _bind_dual_sloped_angle(builder, mark, sections, vertices, design_names, claimed_controls, mutations,
                            used_counter, witnessed_fills, existing_callouts=()):
    """Bind an included angle between two sloped flanks on the same inferred section (e.g. 60°/120° V-grooves or cones)."""
    f0, f1 = mark.flanks
    center = mark.center
    if center is None:
        return None
    e0a, e0b = f0.ends
    e1a, e1b = f1.ends
    xs = (e0a.x, e0b.x, e1a.x, e1b.x)
    ys = (e0a.y, e0b.y, e1a.y, e1b.y)
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)

    matched_row = None
    hits0, hits1 = [], []
    for row in sections:
        if row['page'] != mark.page:
            continue
        l, b, r, t = row['boundsMm']
        if not (min_x >= l - 3.0 and max_x <= r + 3.0 and min_y >= b - 3.0 and max_y <= t + 3.0):
            continue
        h0 = _collinear_section_angles(row, f0, vertices, builder)
        h1 = _collinear_section_angles(row, f1, vertices, builder)
        if not h0 or not h1:
            continue
        a0s = {a for _, _, a, _, _ in h0}
        a1s = {a for _, _, a, _, _ in h1}
        if a0s & a1s or (a0s | a1s) & claimed_controls:
            continue
        matched_row, hits0, hits1 = row, h0, h1
        break
    if matched_row is None:
        return None

    def _span_refs(flank, hits):
        s0, s1 = flank.ends
        sdir = (s1 - s0).normalize()
        refs = [ref for _, _, _, r0, r1 in hits for ref in (r0, r1)]
        def proj(ref):
            vr = vertices[ref]
            return (Vec2(vr['ax'] + vr['vx'], vr['ay'] + vr['vy']) - s0).dot(sdir)
        ra, rb = min(refs, key=proj), max(refs, key=proj)
        pa = Vec2(vertices[ra]['ax'] + vertices[ra]['vx'], vertices[ra]['ay'] + vertices[ra]['vy'])
        pb = Vec2(vertices[rb]['ax'] + vertices[rb]['vx'], vertices[rb]['ay'] + vertices[rb]['vy'])
        return (ra, rb), pa, pb

    refs0, p0a, p0b = _span_refs(f0, hits0)
    refs1, p1a, p1b = _span_refs(f1, hits1)
    tip0, tip1 = mark.source_arrows[0][0], mark.source_arrows[1][0]
    v0 = (p0b - p0a) if (p0b - p0a).normalize().dot((tip0 - center).normalize()) >= 0 else (p0a - p0b)
    v1 = (p1b - p1a) if (p1b - p1a).normalize().dot((tip1 - center).normalize()) >= 0 else (p1a - p1b)
    if v0.magnitude < 1e-4 or v1.magnitude < 1e-4:
        return None
    chord_ang = angle_between(v0, v1)
    if abs(chord_ang - mark.label.value) > 1.5:
        return None

    cur0s = [builder.env[a] for _, _, a, _, _ in hits0]
    cur1s = [builder.env[a] for _, _, a, _, _ in hits1]
    if max(cur0s) - min(cur0s) > 1.2 or max(cur1s) - min(cur1s) > 1.2:
        return None
    cur0 = sum(cur0s) / len(cur0s)
    cur1 = sum(cur1s) / len(cur1s)
    name = f"P{mark.page}_Angle{used_counter}"

    candidate_assignments = []
    # Symmetric dual-flank angles (V-grooves, countersinks, center-drills)
    if abs(cur0 + cur1) <= 2.5 and abs(cur0) >= 1.0:
        s0 = 1.0 if cur0 >= 0 else -1.0
        s1 = 1.0 if cur1 >= 0 else -1.0
        if abs(abs(cur0 - cur1) - mark.label.value) <= 3.0:
            assign = {}
            for _, _, a, _, _ in hits0:
                assign[a] = f"({s0:g})*({name}/2)"
            for _, _, a, _, _ in hits1:
                assign[a] = f"({s1:g})*({name}/2)"
            candidate_assignments.append(assign)
        if abs((180.0 - abs(cur0 - cur1)) - mark.label.value) <= 3.0:
            assign = {}
            for _, _, a, _, _ in hits0:
                assign[a] = f"({s0:g})*(90-({name}/2))"
            for _, _, a, _, _ in hits1:
                assign[a] = f"({s1:g})*(90-({name}/2))"
            candidate_assignments.append(assign)
    else:
        # Asymmetric dual-flank angles: hold flank 0 fixed and vary flank 1 by delta angle
        for sign in (1.0, -1.0):
            assign = {}
            for _, _, a, _, _ in hits1:
                assign[a] = f"({builder.env[a]:.10g})+({sign:g})*({name}-({mark.label.value:g}))"
            candidate_assignments.append(assign)

    if not candidate_assignments:
        return None

    rows_by_name = {v['name']: v for v in builder.vars_list}
    snap_names = set(rows_by_name)
    snap_tol_state = builder._has_tol_state

    for assignments in candidate_assignments:
        snap_prev = {k: (rows_by_name[k].copy(), mutations.get(k)) for k in assignments}
        def rollback_dual():
            added = [row['name'] for row in builder.vars_list if row['name'] not in snap_names]
            for k in added:
                builder.env.pop(k, None)
                mutations.pop(k, None)
            builder.vars_list[:] = [row for row in builder.vars_list if row['name'] in snap_names]
            builder.tol_vars.pop(name, None)
            builder.metadata['tolerances'] = [r for r in builder.metadata['tolerances'] if r['name'] != name]
            builder._has_tol_state = snap_tol_state
            for k, (old_row, old_mut) in snap_prev.items():
                rows_by_name[k].clear()
                rows_by_name[k].update(old_row)
                if 'value' in old_row and 'expr' not in old_row:
                    builder.env[k] = old_row['value']
                if old_mut is not None:
                    mutations[k] = old_mut
            refresh_variables(builder)

        tolerance = register_driven_size(builder, name, mark.label, mutations, assignments, step=1.0)
        if tolerance is None:
            rollback_dual()
            continue

        e0_0, e0_1 = _vertex_sheet_expr(vertices[refs0[0]]), _vertex_sheet_expr(vertices[refs0[1]])
        e1_0, e1_1 = _vertex_sheet_expr(vertices[refs1[0]]), _vertex_sheet_expr(vertices[refs1[1]])
        nom_v0 = _eval_sheet_pt(e0_1, builder.env) - _eval_sheet_pt(e0_0, builder.env)
        nom_v1 = _eval_sheet_pt(e1_1, builder.env) - _eval_sheet_pt(e1_0, builder.env)
        if nom_v0.magnitude < 1e-4 or nom_v1.magnitude < 1e-4:
            rollback_dual()
            continue
        trial_key = (
            tolerance['deviations'][0] if tolerance.get('deviations')
            else tolerance['limits'][0] if tolerance.get('limits')
            else name
        )
        trial_env = {**builder.env, trial_key: mutations[trial_key]}
        for vrow in builder.vars_list:
            if vrow.get('expr'):
                trial_env[vrow['name']] = eval_expr(vrow['expr'], trial_env)
        tri_v0 = _eval_sheet_pt(e0_1, trial_env) - _eval_sheet_pt(e0_0, trial_env)
        tri_v1 = _eval_sheet_pt(e1_1, trial_env) - _eval_sheet_pt(e1_0, trial_env)
        if tri_v0.magnitude < 1e-4 or tri_v1.magnitude < 1e-4 or nom_v0.dot(tri_v0) <= 0 or nom_v1.dot(tri_v1) <= 0:
            rollback_dual()
            continue
        nom_ang = angle_between(nom_v0, nom_v1)
        tri_ang = angle_between(tri_v0, tri_v1)
        if builder.env[name] <= 90:
            nom_ang = min(nom_ang, 180 - nom_ang)
            tri_ang = min(tri_ang, 180 - tri_ang)
        else:
            nom_ang = max(nom_ang, 180 - nom_ang)
            tri_ang = max(tri_ang, 180 - tri_ang)
        tol_ok = abs(nom_ang - builder.env[name]) <= 0.025 and abs(tri_ang - trial_env[name]) <= 0.025
        if tol_ok and 'Tol_State' in builder.env:
            for ts in (0.0, 1.0):
                env_ts = {**builder.env, 'Tol_State': ts}
                for vrow in builder.vars_list:
                    if vrow.get('expr'):
                        env_ts[vrow['name']] = eval_expr(vrow['expr'], env_ts)
                tv0 = _eval_sheet_pt(e0_1, env_ts) - _eval_sheet_pt(e0_0, env_ts)
                tv1 = _eval_sheet_pt(e1_1, env_ts) - _eval_sheet_pt(e1_0, env_ts)
                if tv0.magnitude < 1e-3 or tv1.magnitude < 1e-3 or nom_v0.dot(tv0) <= 0 or nom_v1.dot(tv1) <= 0:
                    tol_ok = False
                    break
        if not tol_ok or not _preserves_view_callouts(builder, trial_env, matched_row['view'], existing_callouts):
            rollback_dual()
            continue

        claimed_controls.update(assignments)
        design_names.add(name)
        o_pt0a, o_pt0b = _eval_sheet_pt(e0_0, builder.env), _eval_sheet_pt(e0_1, builder.env)
        o_pt1a, o_pt1b = _eval_sheet_pt(e1_0, builder.env), _eval_sheet_pt(e1_1, builder.env)
        oriented0 = _orient_outward(o_pt0a, o_pt0b, e0_0, e0_1, center, tip0)
        oriented1 = _orient_outward(o_pt1a, o_pt1b, e1_0, e1_1, center, tip1)
        l, b, _, _ = matched_row['boundsMm']
        anchor = (min(l, center.x, mark.label.box[0]) - 20, min(b, center.y, mark.label.box[1]) - 20)
        row_out = render_angle(builder, mark, name, tolerance, [oriented0, oriented1], anchor, view=matched_row['view'])
        if witnessed_fills is not None:
            witnessed_fills.append((row_out, mark.source_arrows))
        mark.review.update(status='candidate', reason='awaitingReload', dimensionHandle=row_out['handle'],
                           parameters=[name], view=matched_row['view'])
        def _pack_ref(pair):
            return (pair[0][0], pair[0][1], pair[1][1]) if pair[0][0] == pair[1][0] else (pair[0], pair[1])
        model_entry = dict(parameter=name, vertexRefs=[_pack_ref(refs0), _pack_ref(refs1)])
        return row_out, model_entry
    return None


def bind_section_angles(builder, pages, single_angles, coverage, mutations, witnessed_fills=None, existing_callouts=()):
    """Bind single-flank and dual-sloped angular dimensions onto already-inferred section contours."""
    if not single_angles:
        return [],[]
    vertices={(r['handle'],r['edge']+r['endpoint']):r for r in builder.bind_vertices if not r.get('dimensionGuide')}
    sections=[row for row in coverage.get('discovered',()) if row.get('kind')=='section']
    design_names=set(coverage.get('sourceDesignNames',()))
    used_counter=len(design_names)
    callouts=[]
    verified=[]
    claimed_controls=set()

    for mark in single_angles:
        if mark.label.reference:
            continue
        f0,f1=mark.flanks
        o0,o1=_is_orthogonal(f0.vector),_is_orthogonal(f1.vector)
        if o0 and o1:
            continue
        if not o0 and not o1:
            dual_res=_bind_dual_sloped_angle(
                builder, mark, sections, vertices, design_names, claimed_controls, mutations,
                used_counter+1, witnessed_fills, existing_callouts=existing_callouts,
            )
            if dual_res is not None:
                used_counter+=1
                callouts.append(dual_res[0])
                verified.append(dual_res[1])
            continue
        ref_flank,slope_flank=(f0,f1) if o0 else (f1,f0)
        ref_ray,slope_ray=(mark.rays[0],mark.rays[1]) if o0 else (mark.rays[1],mark.rays[0])
        ref_tip,slope_tip=(mark.source_arrows[0][0],mark.source_arrows[1][0]) if o0 else (mark.source_arrows[1][0],mark.source_arrows[0][0])
        center=mark.center
        if center is None:
            continue
        s0,s1=slope_flank.ends
        # Find the section row containing slope_flank.
        candidates=[]
        for row in sections:
            if row['page']!=mark.page:
                continue
            l,b,r,t=row['boundsMm']
            if (min(s0.x,s1.x)>=l-3.0 and max(s0.x,s1.x)<=r+3.0
                    and min(s0.y,s1.y)>=b-3.0 and max(s0.y,s1.y)<=t+3.0):
                candidates.append(row)
        if not candidates:
            continue
        matched_row=None
        matched_angles=[]
        matched_edge=None
        for row in candidates:
            hits=_collinear_section_angles(row,slope_flank,vertices,builder)
            if hits:
                matched_row=row
                matched_angles=hits
                break
        if matched_row is None:
            for row in candidates:
                edges=_section_edges(builder,row,vertices)
                for h,i,j,p0,p1 in edges:
                    if ((p0.distance(s0)<.12 and p1.distance(s1)<.12)
                            or (p0.distance(s1)<.12 and p1.distance(s0)<.12)):
                        matched_row=row
                        matched_edge=(h,i,j,p0,p1)
                        break
                if matched_row:
                    break
        if matched_row is None:
            continue

        used_counter+=1
        name=f"P{mark.page}_Angle{used_counter}"
        u=Vec2(matched_row['axis'])
        ref_dir=ref_flank.vector.normalize()
        assignments={}
        rows_by_name={v['name']:v for v in builder.vars_list}
        snap_names=set(rows_by_name)
        snap_tol_state=builder._has_tol_state
        snap_prev={}
        def rollback_angle():
            added=[row['name'] for row in builder.vars_list if row['name'] not in snap_names]
            for k in added:
                builder.env.pop(k,None)
                mutations.pop(k,None)
            builder.vars_list[:]=[row for row in builder.vars_list if row['name'] in snap_names]
            builder.tol_vars.pop(name,None)
            builder.metadata['tolerances']=[r for r in builder.metadata['tolerances'] if r['name']!=name]
            builder._has_tol_state=snap_tol_state
            for k,(old_row,old_mut) in snap_prev.items():
                rows_by_name[k].clear()
                rows_by_name[k].update(old_row)
                if 'value' in old_row and 'expr' not in old_row:
                    builder.env[k]=old_row['value']
                if old_mut is not None:
                    mutations[k]=old_mut
            refresh_variables(builder)

        if matched_angles:
            sdir=(s1-s0).normalize()
            all_refs=[ref for _,_,_,r0,r1 in matched_angles for ref in (r0,r1)]
            def proj(ref):
                vr=vertices[ref]
                return (Vec2(vr['ax']+vr['vx'],vr['ay']+vr['vy'])-s0).dot(sdir)
            r_start=min(all_refs,key=proj)
            r_end=max(all_refs,key=proj)
            slope_refs=(r_start,r_end)
            p_start=Vec2(vertices[r_start]['ax']+vertices[r_start]['vx'],
                         vertices[r_start]['ay']+vertices[r_start]['vy'])
            p_end=Vec2(vertices[r_end]['ax']+vertices[r_end]['vx'],
                       vertices[r_end]['ay']+vertices[r_end]['vy'])
            chord_ang=angle_between(p_end-p_start,ref_dir)
            chord_ang=min(chord_ang,180-chord_ang) if mark.label.value<=90 else max(chord_ang,180-chord_ang)
            if abs(chord_ang-mark.label.value)>1.5:
                continue
            valid=True
            for _,_,aname,_,_ in matched_angles:
                if aname in claimed_controls:
                    valid=False
                    break
                cur=builder.env[aname]
                if abs(ref_dir.dot(u))>.99:
                    c0=0.0
                    sign=1.0 if cur>=0 else -1.0
                else:
                    c0=90.0 if cur>=0 else -90.0
                    sign=-1.0 if cur>=0 else 1.0
                if abs((c0+sign*mark.label.value)-cur)>3.0:
                    valid=False
                    break
                if c0==0.0:
                    assignments[aname]=name if sign>0 else f'-({name})'
                else:
                    assignments[aname]=f'({c0:g})+({sign:g})*{name}'
            if not valid or not assignments:
                continue
            # Keep an unclaimed station rigid with a driven peer if tolerance travel would invert the flank.
            if 'Tol_State' in builder.env:
                s0_ex=_vertex_sheet_expr(vertices[r_start])
                s1_ex=_vertex_sheet_expr(vertices[r_end])
                envs={}
                for ts in (0.0,1.0):
                    env_ts={**builder.env,'Tol_State':ts}
                    for vrow in builder.vars_list:
                        if vrow.get('expr'):
                            env_ts[vrow['name']]=eval_expr(vrow['expr'],env_ts)
                    envs[ts]=env_ts
                sec_params=matched_row.get('parameters',{})
                def _deps_of(var_name):
                    seen,stack=set(),[var_name]
                    while stack:
                        cur_v=stack.pop()
                        if cur_v in seen:
                            continue
                        seen.add(cur_v)
                        row_v=rows_by_name.get(cur_v)
                        if row_v and row_v.get('expr'):
                            stack.extend(IDENTIFIER.findall(row_v['expr']))
                    return seen
                for ax_i in (0,1):
                    d_nom=_eval_sheet_pt(s1_ex,builder.env)[ax_i]-_eval_sheet_pt(s0_ex,builder.env)[ax_i]
                    if abs(d_nom)<.05:
                        continue
                    d0=_eval_sheet_pt(s1_ex,envs[0.0])[ax_i]-_eval_sheet_pt(s0_ex,envs[0.0])[ax_i]
                    d1=_eval_sheet_pt(s1_ex,envs[1.0])[ax_i]-_eval_sheet_pt(s0_ex,envs[1.0])[ax_i]
                    if d0*d_nom>0 and d1*d_nom>0 and min(abs(d0),abs(d1))>=.25*abs(d_nom):
                        continue
                    ids0=[k for k in IDENTIFIER.findall(str(s0_ex[ax_i]))
                          if k in sec_params and sec_params.get(k)!='斜面角度']
                    ids1=[k for k in IDENTIFIER.findall(str(s1_ex[ax_i]))
                          if k in sec_params and sec_params.get(k)!='斜面角度']
                    all_ids=list(dict.fromkeys(ids0+ids1))
                    free_ids=[k for k in all_ids if k in mutations and not rows_by_name[k].get('expr')
                              and k not in design_names and k not in claimed_controls and k not in assignments]
                    driven_ids=[k for k in all_ids if rows_by_name.get(k,{}).get('expr')]
                    if len(free_ids)==1 and len(driven_ids)==1:
                        u_free,u_drv=free_ids[0],driven_ids[0]
                        if u_free not in _deps_of(u_drv):
                            assignments[u_free]=f"({u_drv})+({builder.env[u_free]-builder.env[u_drv]:.10g})"
            snap_prev={k:(rows_by_name[k].copy(),mutations.get(k)) for k in assignments}
            tolerance=register_driven_size(builder,name,mark.label,mutations,assignments,step=1.0)
            if tolerance is None:
                continue
        else:
            h,i,j,p0,p1=matched_edge
            e0=_vertex_sheet_expr(vertices[(h,i)])
            e1=_vertex_sheet_expr(vertices[(h,j)])
            ref_axis=0 if abs(ref_dir.y)<abs(ref_dir.x) else 1
            perp_axis=1-ref_axis
            expandable={v['name'] for v in builder.vars_list
                        if v.get('expr') and v['name'] not in design_names and v['name'] not in builder.tol_vars}
            eligible={k for k in matched_row.get('parameters',{})
                      if k in mutations and k not in claimed_controls
                      and matched_row['parameters'].get(k)!='斜面角度'}
            tolerance=None
            for drive_axis in (perp_axis,ref_axis):
                other_axis=1-drive_axis
                diff_drive=f"({e1[drive_axis]})-({e0[drive_axis]})"
                expanded_drive=expand_driven_controls(diff_drive,builder,expandable)
                ctrls=affine_controls(expanded_drive,builder,eligible)
                if not ctrls:
                    continue
                driven,weight=max(ctrls,key=lambda item:abs(item[1]))
                d_drive=p1[drive_axis]-p0[drive_axis]
                d_other=p1[other_axis]-p0[other_axis]
                if abs(d_other)<1e-6 or abs(d_drive)<1e-6:
                    continue
                sign_ratio=1.0 if d_drive*d_other>=0 else -1.0
                diff_other=f"({e1[other_axis]})-({e0[other_axis]})"
                if drive_axis==perp_axis:
                    target_expr=f"({sign_ratio:g})*({diff_other})*tan({name})"
                else:
                    target_expr=f"({sign_ratio:g})*({diff_other})/tan({name})"
                eq=solve_affine_control(expanded_drive,builder,driven,target_expr,weight)
                snap_prev={driven:(rows_by_name[driven].copy(),mutations.get(driven))}
                tolerance=register_driven_size(builder,name,mark.label,mutations,{driven:eq},step=1.0)
                if tolerance is not None:
                    assignments={driven:eq}
                    break
            if tolerance is None:
                continue
            slope_refs=((h,i),(h,j))

        # Locate the best collinear reference flank bound edge in the same section if present.
        edges=_section_edges(builder,matched_row,vertices)
        r0,r1=ref_flank.ends
        ref_len=ref_flank.vector.magnitude
        ref_edge=None
        best_overlap=0.0
        for h,i,j,ep0,ep1 in edges:
            if (max(abs((ep0-r0).det(ref_dir)),abs((ep1-r0).det(ref_dir)))<.05
                    and abs((ep1-ep0).normalize().dot(ref_dir))>.9995):
                t0,t1=sorted(((ep0-r0).dot(ref_dir),(ep1-r0).dot(ref_dir)))
                overlap=min(t1,ref_len)-max(t0,0.0)
                if overlap>best_overlap:
                    best_overlap=overlap
                    ref_edge=(h,i,j,ep0,ep1)

        s_expr0=_vertex_sheet_expr(vertices[slope_refs[0]])
        s_expr1=_vertex_sheet_expr(vertices[slope_refs[1]])
        if ref_edge is not None:
            rh,ri,rj,rp0,rp1=ref_edge
            r_expr0=_vertex_sheet_expr(vertices[(rh,ri)])
            r_expr1=_vertex_sheet_expr(vertices[(rh,rj)])
        else:
            rp0,rp1=r0,r1
            r_expr0,r_expr1=(r0.x,r0.y),(r1.x,r1.y)

        # Verify nominal, trial, and tolerance-extreme angles (and guard against sign flips).
        nom_s=_eval_sheet_pt(s_expr1,builder.env)-_eval_sheet_pt(s_expr0,builder.env)
        nom_r=_eval_sheet_pt(r_expr1,builder.env)-_eval_sheet_pt(r_expr0,builder.env)
        trial_key=(
            tolerance['deviations'][0] if tolerance.get('deviations')
            else tolerance['limits'][0] if tolerance.get('limits')
            else name
        )
        trial_env={**builder.env,trial_key:mutations[trial_key]}
        for vrow in builder.vars_list:
            if vrow.get('expr'):
                trial_env[vrow['name']]=eval_expr(vrow['expr'],trial_env)
        tri_s=_eval_sheet_pt(s_expr1,trial_env)-_eval_sheet_pt(s_expr0,trial_env)
        tri_r=_eval_sheet_pt(r_expr1,trial_env)-_eval_sheet_pt(r_expr0,trial_env)
        nom_ang=angle_between(nom_s,nom_r)
        tri_ang=angle_between(tri_s,tri_r)
        if builder.env[name]<=90:
            nom_ang=min(nom_ang,180-nom_ang)
            tri_ang=min(tri_ang,180-tri_ang)
        else:
            nom_ang=max(nom_ang,180-nom_ang)
            tri_ang=max(tri_ang,180-tri_ang)
        tol_ok=nom_s.dot(tri_s)>0
        if tol_ok and 'Tol_State' in builder.env:
            for ts in (0.0,1.0):
                env_ts={**builder.env,'Tol_State':ts}
                for vrow in builder.vars_list:
                    if vrow.get('expr'):
                        env_ts[vrow['name']]=eval_expr(vrow['expr'],env_ts)
                ts_s=_eval_sheet_pt(s_expr1,env_ts)-_eval_sheet_pt(s_expr0,env_ts)
                if ts_s.magnitude<1e-3 or nom_s.dot(ts_s)<=0:
                    tol_ok=False
                    break
        if (not tol_ok or abs(nom_ang-builder.env[name])>.025 or abs(tri_ang-trial_env[name])>.025
                or not _preserves_view_callouts(builder, trial_env, matched_row['view'], existing_callouts)):
            rollback_angle()
            continue

        claimed_controls.update(assignments)
        design_names.add(name)
        s_pt0=_eval_sheet_pt(s_expr0,builder.env)
        s_pt1=_eval_sheet_pt(s_expr1,builder.env)
        r_pt0=_eval_sheet_pt(r_expr0,builder.env)
        r_pt1=_eval_sheet_pt(r_expr1,builder.env)
        oriented_slope=_orient_outward(s_pt0,s_pt1,s_expr0,s_expr1,center,slope_tip)
        oriented_ref=_orient_outward(r_pt0,r_pt1,r_expr0,r_expr1,center,ref_tip)
        l,b,_,_=matched_row['boundsMm']
        anchor=(min(l,center.x,mark.label.box[0])-20,min(b,center.y,mark.label.box[1])-20)
        row_out=render_angle(builder,mark,name,tolerance,[oriented_ref,oriented_slope],anchor,view=matched_row['view'])
        if witnessed_fills is not None:
            witnessed_fills.append((row_out,mark.source_arrows))
        mark.review.update(status='candidate',reason='awaitingReload',dimensionHandle=row_out['handle'],
                           parameters=[name],view=matched_row['view'])
        callouts.append(row_out)
        model_entry=dict(parameter=name,vertexRefs=[
            (slope_refs[0][0],slope_refs[0][1],slope_refs[1][1]) if slope_refs[0][0]==slope_refs[1][0]
            else (slope_refs[0],slope_refs[1]),
        ])
        if ref_edge is not None:
            model_entry['vertexRefs'].append((ref_edge[0],ref_edge[1],ref_edge[2]))
        else:
            model_entry['fixedRefDir']=[ref_dir.x,ref_dir.y]
        verified.append(model_entry)
    return callouts,verified
