"""Replace verified PDF callouts with native associative dimensions."""
from collections import Counter
import math
import re

from ezdxf.math import Vec2

from engine.param_builder import eval_expr


REFERENCE_LAYER = 'PDF_VALUE_REFERENCE'
STROKE_TOLERANCE_MM = 0.015


def set_annotation_group(builder, handle, members):
    handles=list(dict.fromkeys((handle,*members)))
    if len(handles)==1:
        return {}
    name='GB_DIM_'+handle
    group=builder.doc.groups.new(name,description='GearBot dimension callout',selectable=True)
    group.set_data(builder.doc.entitydb[h] for h in handles)
    return dict(selectionGroup=name,selectionHandles=handles)


def track_readout_precision(builder,handle,precision,circle=None):
    entry=dict(handle=handle,digits=precision)
    if circle is not None:
        entry['circle']=circle
    else:
        entry['guide']=builder.bind_vertices[-1]['handle']
    builder.metadata.setdefault('readout_precisions',[]).append(entry)


def is_readout_extension(points, axis, lo, hi, height, center):
    """Recognize a separate outward dimension-line continuation toward its readout."""
    if len(points) != 2 or lo <= center[axis] <= hi:
        return False
    a, b = sorted(points, key=lambda point: point[axis])
    if max(abs(point[1-axis]-height) for point in (a,b)) > .08:
        return False
    inner, outer, tip = (b, a, lo) if center[axis] < lo else (a, b, hi)
    return (abs(inner[axis]-tip) <= .08 and abs(outer[axis]-tip) >= .55
            and min(outer[axis], tip)-.75 <= center[axis] <= max(outer[axis], tip)+.75)


def bind_readout_extensions(builder, claims):
    """Keep a uniquely owned continuation attached to its native dimension."""
    from dimension_controls import IDENTIFIER, simplify_expr
    ownership=Counter(h for row,_,_ in claims for h in row['retainedReadoutExtensions'])
    for row,axis,guides in claims:
        key='xy'[axis]
        other_axis=1-axis
        other_key='xy'[other_axis]
        ends=[guide['a'+key]+guide['v'+key] for guide in guides]
        # When both dimension witness endpoints shift rigidly together along the cross-axis,
        # AutoCAD's AcDbDimAssoc translates the dimension line along other_axis by that same delta.
        f0_cross=guides[0].get('f'+other_key)
        f1_cross=guides[1].get('f'+other_key)
        rigid_cross=False
        if f0_cross and f1_cross:
            if f0_cross == f1_cross:
                rigid_cross=True
            else:
                try:
                    diff_expr=simplify_expr(f"({f1_cross})-({f0_cross})")
                    rigid_cross=not bool(IDENTIFIER.search(diff_expr))
                except Exception:
                    rigid_cross=False
        for handle in row['retainedReadoutExtensions']:
            if ownership[handle]!=1:
                continue
            entity=builder.doc.entitydb[handle]
            points=builder._entity_sample_points(entity)
            if not _straight_segment(entity,points):
                continue
            distance, tip, inner=min((abs(end-point[axis]),i,j)
                                     for i,end in enumerate(ends) for j,point in enumerate(points))
            if distance>.08:
                continue
            guide=guides[tip]
            formula=guide.get('f'+key)
            cross_formula=guide.get('f'+other_key) if rigid_cross else None
            if not formula and not cross_formula:
                continue
            offsets=[point[axis]-points[inner][axis] for point in points]
            guide_other_pos=guide['a'+other_key]+guide['v'+other_key]
            for i,(point,offset) in enumerate(zip(points,offsets,strict=True)):
                position=list(point)
                position[axis]=ends[tip]+offset
                if entity.dxftype()=='LINE':
                    attr='start' if i==0 else 'end'
                    setattr(entity.dxf,attr,(*position,getattr(entity.dxf,attr).z))
                else:
                    entity[i]=(*position,*entity[i][2:])
                data=dict(handle=handle,edge=0,endpoint=i,ax=guide['ax'],ay=guide['ay'],
                          vx=position[0]-guide['ax'],vy=position[1]-guide['ay'],fx=None,fy=None,
                          dimensionGuide=True)
                if formula:
                    data['f'+key]=f"({formula})+({offset:.12g})"
                if cross_formula:
                    cross_off=position[other_axis]-guide_other_pos
                    data['f'+other_key]=f"({cross_formula})+({cross_off:.12g})"
                builder.bind_vertices.append(data)
            row.setdefault('linkedReadoutExtensions',[]).append(
                dict(handle=handle,axis=axis,tip=tip,inner=inner,span=offsets[1-inner]))


def hide_source_strokes(builder, entities):
    layer = REFERENCE_LAYER
    if layer not in builder.doc.layers:
        builder.doc.layers.new(layer, dxfattribs={'plot':0}).off()
    handles = set()
    for entity in entities:
        entity.dxf.layer = layer
        handles.add(entity.dxf.handle)
    return sorted(handles)


def verify_hidden_strokes(doc, handles, label):
    for handle in handles:
        old = doc.entitydb.get(handle)
        if old is None or old.dxf.layer != REFERENCE_LAYER or not doc.layers.get(REFERENCE_LAYER).is_off():
            raise ValueError(f"{label} 的原图对象 {handle} 复载后仍可显示。")


def _inside(bounds, box):
    l, b, r, t = box
    x0, y0, x1, y1 = bounds
    return l <= x0 <= x1 <= r and b <= y0 <= y1 <= t


def _straight_segment(entity, points):
    if len(points) != 2 or entity.dxftype() not in ('LINE', 'LWPOLYLINE'):
        return False
    return entity.dxftype() == 'LINE' or (len(entity) == 2 and not entity.closed and not entity.has_arc)


def _matches_segment(entity, points, ends):
    if not _straight_segment(entity,points):
        return False
    a, b = points
    p, q = ends
    return (max(math.dist(a, p), math.dist(b, q)) <= STROKE_TOLERANCE_MM
            or max(math.dist(a, q), math.dist(b, p)) <= STROKE_TOLERANCE_MM)


def _witness_recipe(mark,view,expression):
    axis=mark.axis
    origin=(view['ox'],view['oy'])
    scale=view['scale']
    start,stop=(
        tuple(((mark.ends[i] if j==axis else mark.feet[i])-origin[j])/scale for j in range(2))
        for i in range(2)
    )
    projected=list(stop)
    projected[axis]=f'({start[axis]:.12g})+({expression})'
    base=[0,0]
    base[1-axis]=(mark.height-origin[1-axis])/scale
    return dict(p1=start,p2=projected,base=base,vertical=bool(axis),arrow_size=mark.arrow_size)


def mark_reference_readouts(callouts,specs,tolerances):
    """Preserve parentheses, including a pair spanning two calibrated limit readouts."""
    fragments=[]
    for row,spec in zip(callouts,specs,strict=True):
        text=re.sub(r'^(?:%%c|[Ø⌀Φ])\s*','',spec.get('text','<>').strip(),flags=re.I)
        if text.startswith('(') and text.endswith(')'):
            row['referenceOnly']=True
        elif text.startswith('(') or text.endswith(')'):
            fragments.append((row,text.startswith('(')))
    for limit in tolerances:
        pairs=[]
        for upper,opening in fragments:
            if not opening or upper['parameter']!=limit.get('max_var'):
                continue
            l,b,r,t=upper['box']
            for lower,second_opening in fragments:
                if second_opening or lower['parameter']!=limit.get('min_var') or upper['view']!=lower['view']:
                    continue
                x,y,z,w=lower['box']
                if max(l,x)<min(r,z) and y<b and abs(b-w)<=max(t-b,w-y):
                    pairs.append((upper,lower))
        owners=Counter(row['handle'] for pair in pairs for row in pair)
        for pair in pairs:
            if all(owners[row['handle']]==1 for row in pair):
                for row,part in zip(pair,('opening','closing'),strict=True):
                    row.update(referenceOnly=True,referencePart=part)


def bind_source_callouts(builder, views, specs, anchor):
    if not specs:return []
    evidence = []
    for spec in specs:
        name = spec['parameter']
        dimension = spec.get('dimension')
        boxes = [spec['box'], *(dimension.get('extra_boxes', []) if dimension else [])]
        if any(not (l < r and b < t) for l, b, r, t in boxes) or name not in builder.env:
            raise ValueError(f"图纸标注 {spec['parameter']} 缺少有效的位置或设计参数。")
        segments = dimension['source_segments'] if dimension else []
        if dimension and (len(segments) < 3 or any(math.dist(a, b) <= STROKE_TOLERANCE_MM for a, b in segments)):
            raise ValueError(f"完整尺寸 {name} 缺少已确认的旧尺寸线和两端界线。")
        evidence.append(([(box, []) for box in boxes], [(ends, []) for ends in segments]))
    overlapping={i:[j for j,other in enumerate(specs) if j!=i and all(
        max(spec['box'][n],other['box'][n])<min(spec['box'][n+2],other['box'][n+2]) for n in (0,1))]
                 for i,spec in enumerate(specs)}
    overlapping_glyphs=[set() for _ in specs]
    layer=REFERENCE_LAYER
    for entity in builder.msp:
        if entity.dxftype() not in ('LINE','LWPOLYLINE','ARC','CIRCLE','ELLIPSE','SPLINE','TEXT','MTEXT'):
            continue
        if not entity.dxf.layer.startswith(('第','PDF_')) or entity.dxf.layer==layer:
            continue
        points=builder._entity_sample_points(entity)
        if not points:continue
        x,y=zip(*points)
        bounds=(min(x),min(y),max(x),max(y))
        for i,(boxes, segments) in enumerate(evidence):
            matched = False
            for ends, matches in segments:
                if _matches_segment(entity, points, ends):
                    matches.append(entity)
                    matched = True
            for box, matches in boxes:
                if _inside(bounds, box):
                    matches.append(entity)
                    matched = True
            if matched:
                if _inside(bounds,boxes[0][0]):
                    for j in overlapping[i]:
                        if _inside(bounds,specs[j]['box']):
                            overlapping_glyphs[j].add(entity.dxf.handle)
                break

    from recipe_annotations import recover_recipe_annotations
    forbidden={e.dxf.handle for boxes,segments in evidence for _,matches in boxes+segments for e in matches}
    recovered=recover_recipe_annotations(builder,views,specs,forbidden)
    report=[]
    groups={}
    claims=[]
    for i,(spec,(boxes, segments)) in enumerate(zip(specs,evidence,strict=True)):
        name=spec['parameter']
        if any(not matches for _, matches in boxes):
            raise ValueError(f"{name} 的原图标注区域未找到可替换的笔画。")
        if any(not matches for _, matches in segments):
            raise ValueError(f"{name} 的旧尺寸线或界线未与原图端点匹配。")
        originals = {entity.dxf.handle: entity for _, matches in boxes + segments for entity in matches}
        view=views[spec['view']]
        px,py=spec.get('position',((spec['box'][0]+spec['box'][2])/2,(spec['box'][1]+spec['box'][3])/2))
        height=float(spec.get('height',.58));precision=int(spec.get('precision',2));scale=view['scale']
        multiplier=float(spec.get('multiplier',1))
        if not 0<=precision<=5 or not 0<height<=5 or not math.isfinite(scale) or scale<=0 or not 0<multiplier<=100:
            raise ValueError(f"{name} 的标注字高、精度或纸面比例无效。")
        expression=name if multiplier==1 else f"{multiplier:.10g}*{name}"
        options = dict(text=spec.get('text','<>'), dimtxt=height, dimdec=precision, dimtmove=2)
        dimension = spec.get('dimension')
        derived=recovered.get(i)
        metadata = {}
        retained = []
        if derived and derived.witness:
            mark=derived.witness
            mid=sum(mark.ends)/2
            metadata['sourceWitness']=dict(axis=mark.axis,midMm=[mid,mark.height] if not mark.axis else
                                           [mark.height,mid],paperSpanMm=mark.ends[1]-mark.ends[0])
        if derived and derived.mark:
            dimension=_witness_recipe(derived.mark,view,expression)
            metadata['recoveredFromSource']=True
            originals.update((e.dxf.handle,e) for e in derived.strokes)
        if dimension:
            ox, oy = view['ox'], view['oy']
            p1, p2 = dimension['p1'], dimension['p2']
            axis = int(bool(dimension.get('vertical')))
            actual = abs(eval_expr(str(p2[axis]), builder.env) - eval_expr(str(p1[axis]), builder.env))
            if not math.isclose(actual, builder.env[name] * multiplier, abs_tol=.002):
                raise ValueError(f"完整尺寸 {name} 的端点投影与设计值不一致。")
            tol_param = name if dimension.get('limits') else None
            if tol_param:
                tolerance = builder.tol_vars.get(name)
                if not tolerance or tolerance['tol_mode'] != 'limits' or multiplier != 1:
                    raise ValueError(f"尺寸 {name} 需要有效的原生上下限定义。")
                metadata['limits'] = [tolerance['max_var'], tolerance['min_var']]
            handle = builder.add_param_linear_dim(
                p1, p2, dimension['base'], ox, oy, scale, anchor,
                vertical=bool(axis),horizontal_text=not (derived and derived.mark and derived.mark.label.vertical_text),
                dimasz=float(dimension.get('arrow_size', .5)),
                text_pos=((px-ox)/scale,(py-oy)/scale), tol_param=tol_param, dimension_guide=True, **options)
            guides=builder.bind_vertices[-2:]
            metadata['wholeDimension'] = True
            along = sorted((ox,oy)[axis] + scale*eval_expr(str(p[axis]),builder.env) for p in (p1,p2))
            height_on_sheet = (ox,oy)[1-axis] + scale*eval_expr(str(dimension['base'][1-axis]),builder.env)
            if 'sourceWitness' not in metadata:
                mid = sum(along)/2
                metadata['sourceWitness'] = dict(axis=axis,midMm=[mid,height_on_sheet] if not axis else
                                                 [height_on_sheet,mid],paperSpanMm=along[1]-along[0])
            retained = [e.dxf.handle for e in derived.retained] if derived else []
            for h,entity in originals.items():
                points=builder._entity_sample_points(entity)
                if _straight_segment(entity,points) and is_readout_extension(points,axis,*along,height_on_sheet,(px,py)):
                    retained.append(h)
            for leader in retained:
                originals.pop(leader,None)
            if retained:
                metadata['retainedReadoutExtensions'] = sorted(retained)
        else:
            handle = builder.add_param_linear_dim((0,0),(expression,0),(0,0),px,py,scale,(px-10,py-10),
                                                   text_pos=(0,0),text_only=True,**options)
            if derived:
                retained=[e.dxf.handle for e in (*derived.strokes,*derived.retained)]
        hidden = hide_source_strokes(builder, originals.values())
        metadata['hiddenSourceHandles'] = hidden
        # The primary box is the original reading. Extra boxes, witnesses and
        # leader strokes may be shared and cannot establish glyph ownership.
        glyphs = [entity for entity in boxes[0][1] if entity.dxf.handle in originals]
        metadata['sourceGlyphHandles'] = sorted({entity.dxf.handle for entity in glyphs}|overlapping_glyphs[i])
        if len(glyphs)==1 and glyphs[0].dxftype() in ('TEXT','MTEXT'):
            metadata['originalGlyphText'] = glyphs[0].plain_text()
        if retained:
            groups.setdefault(tuple(sorted(set(retained))),[]).append(handle)
        if not metadata.get('limits'):
            track_readout_precision(builder,handle,precision)
            metadata['adaptivePrecision']=True
        report.append(dict(handle=handle,parameter=name,view=spec['view'],scale=scale,precision=precision,
                           box=list(spec['box']),replacedStrokes=len(originals),multiplier=multiplier,**metadata))
        if dimension and retained:
            claims.append((report[-1],axis,guides))
    indexed={row['handle']:row for row in report}
    for leaders,handles in groups.items():
        selection=set_annotation_group(builder,handles[0],(*handles[1:],*leaders))
        for handle in handles:
            indexed[handle].update(selection)
    bind_readout_extensions(builder,claims)
    mark_reference_readouts(report,specs,builder.tol_vars.values())
    return report


def read_source_callouts(doc, callouts, values):
    readings={}
    for row in callouts:
        name=row['parameter'];handle=row['handle'];dim=doc.entitydb.get(handle)
        if dim is None or dim.dxftype()!='DIMENSION':
            raise ValueError(f"复载后缺少原图的原生尺寸 {name}。")
        expected=eval_expr(row['projection'],values) if 'projection' in row else values[name]*row['multiplier']
        actual=dim.get_measurement()/row['scale']
        if row.get('kind')=='angle':
            # DXF stores ordered angle rays independently of the plotted
            # sector. The supported source dimensions are included angles.
            actual=min(actual%360,-actual%360)
        block=dim.get_geometry_block()
        labels=[e.dxf.text for e in block or [] if e.dxftype() in ('TEXT','MTEXT')]
        label=' '.join(labels)
        numeric_label=label.replace(',','.')
        if row.get('kind')=='angle':
            numeric_label=re.sub(r'°|%%d|\\U\+00B0','',numeric_label,flags=re.I)
        digits=row['precision']
        if row.get('adaptivePrecision'):
            while digits<6 and abs(round(expected,digits)-expected)>1e-7:
                digits+=1
        nominal=f"{expected:.{digits}f}"
        if row.get('deviations'):
            nominal,upper,lower=(values[p] for p in row['deviations'])
            signed=r'([+-]?\d+(?:\.\d+)?)'
            match=re.search(signed+r'\s*(?:%%p|±)\s*'+signed,numeric_label,re.I)
            if match:
                estimate,margin=map(float,match.groups())
                observed=(estimate,margin,-margin)
            else:
                stack=re.search(r'\\S'+signed+r'\s*\^\s*'+signed+r';',numeric_label)
                stem=re.sub(r'\\[A-Za-z][^;]*;','',numeric_label[:stack.start()]) if stack else ''
                n=re.findall(signed,stem)
                observed=tuple(map(float,(*n[-1:],*stack.groups()))) if stack and n else ()
            correct=len(observed)==3 and all(abs(a-b)<.000001 for a,b in zip(observed,(nominal,upper,lower)))
        elif row.get('limits'):
            nominal = [values[p] for p in row['limits']]
            visible = re.search(r"\\S([+-]?\d+(?:\.\d+)?)\s*\^\s*([+-]?\d+(?:\.\d+)?);",numeric_label)
            correct = visible is not None and all(
                len(text.partition('.')[2]) >= row['precision'] and abs(float(text)-value)<.000005
                for text,value in zip(visible.groups(),nominal))
        elif row.get('adaptivePrecision'):
            text=re.sub(r'\\[A-Za-z][^;]*;','',numeric_label)
            readouts=re.findall(r'(?<![\d.])[+-]?\d+(?:\.\d+)?(?![\d.])',text)
            correct=any(abs(float(value)-expected)<.000005 for value in readouts)
        else:
            correct = re.search(r"(?<![\d.])"+re.escape(nominal)+r"(?![\d.])",numeric_label)
        if row.get('referenceOnly'):
            from ezdxf.tools.text import plain_mtext
            visible=plain_mtext(numeric_label)
            delimiters={'opening':r'\(([^()]*)$','closing':r'^([^()]*)\)','whole':r'\(([^()]*)\)'}
            regions=re.findall(delimiters[row.get('referencePart','whole')],visible)
            expected_readings=nominal if row.get('limits') else [float(nominal)]
            values_in=[list(map(float,re.findall(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)',region))) for region in regions]
            correct=correct and any(all(any(abs(v-target)<.000005 for v in nums) for target in expected_readings)
                                    for nums in values_in)
        if limit:=row.get('singleLimit'):
            correct=correct and re.findall(r'\b(?:MIN|MAX)\b',numeric_label.upper())==[limit]
        if abs(actual-expected)>.002 or not correct:
            raise ValueError(f"原图标注 {name} 未与设计值同步（预期 {nominal}，显示 {label or '空'}）。")
        verify_hidden_strokes(doc, row.get('hiddenSourceHandles', ()), f'原图标注 {name}')
        if row.get('wholeDimension'):
            kinds = [entity.dxftype() for entity in block or []]
            if row.get('kind')=='angle':
                p1a,p1b=Vec2(dim.dxf.defpoint2),Vec2(dim.dxf.defpoint3)
                p2a,p2b=Vec2(dim.dxf.defpoint4),Vec2(dim.dxf.defpoint)
                a=p1b-p1a
                b=p2b-p2a
                ua,ub=a.normalize(),b.normalize()
                bisector=(ua+ub).angle_deg
                det=ua.det(ub)
                min_lines=2
                if abs(det)>1e-6:
                    v=p1a+ua*((p2a-p1a).det(ub)/det)
                    r_arc=Vec2(dim.dxf.defpoint5).distance(v)
                    min_lines=sum(
                        1 for qa,qb,ud in ((p1a,p1b,ua),(p2a,p2b,ub))
                        if not (min((qa-v).dot(ud),(qb-v).dot(ud))-1.0<=r_arc<=max((qa-v).dot(ud),(qb-v).dot(ud))+1.0)
                    )
                arcs=[e.dxf for e in block or [] if e.dxftype()=='ARC']
                def arc_within(arc, limit):
                    return all(abs(math.remainder(bearing-bisector,360))<=limit
                               for bearing in (arc.start_angle,arc.end_angle,
                                   arc.start_angle+((arc.end_angle-arc.start_angle)%360)/2))
                if row.get('outsideLabel'):
                    complete=(bool(arcs) and kinds.count('LINE')>=min_lines
                              and any(arc_within(arc,actual/2+2) for arc in arcs)
                              and all(arc_within(arc,actual/2+70) for arc in arcs))
                elif row.get('outsideArrows'):
                    complete=(bool(arcs) and kinds.count('LINE')>=min_lines
                              and all(arc_within(arc,min(actual/2+45,170)) for arc in arcs))
                else:
                    complete=bool(arcs) and kinds.count('LINE')>=min_lines and all(
                        arc_within(arc,actual/2+1) for arc in arcs)
            elif row.get('kind')=='radius':
                complete=kinds.count('LINE')>=1 and kinds.count('SOLID')+kinds.count('INSERT')>=1
            else:
                complete=kinds.count('LINE')>=(1 if row.get('inlineFaces') else 3)
            if not complete or (row.get('kind')!='radius' and kinds.count('SOLID')+kinds.count('INSERT')<2):
                raise ValueError(f"原图标注 {name} 缺少完整尺寸线、界线或双端箭头。")
            for leader_handle in row.get('retainedReadoutExtensions', ()):
                leader = doc.entitydb.get(leader_handle)
                if leader is None or leader.dxf.layer == REFERENCE_LAYER or doc.layers.get(leader.dxf.layer).is_off():
                    raise ValueError(f"原图标注 {name} 的读数引出线丢失或被隐藏。")
            for attachment in row.get('linkedReadoutExtensions', ()):
                leader=doc.entitydb[attachment['handle']]
                points=[leader.dxf.start,leader.dxf.end] if leader.dxftype()=='LINE' else leader.get_points('xy')
                axis,inner=attachment['axis'],attachment['inner']
                tip=(dim.dxf.defpoint2,dim.dxf.defpoint3)[attachment['tip']][axis]
                if (abs(points[inner][axis]-tip)>.005
                        or abs(points[1-inner][axis]-points[inner][axis]-attachment['span'])>.005):
                    raise ValueError(f"原图标注 {name} 的引出线没有随尺寸端点移动。")
        if group_name:=row.get('selectionGroup'):
            group=doc.groups.get(group_name)
            expected_members=set(row['selectionHandles'])
            if group is None or not group.dxf.selectable or expected_members!={e.dxf.handle for e in group}:
                raise ValueError(f"原图标注 {name} 的整组选中关系复载失败。")
            if any(e.dxf.layer==REFERENCE_LAYER or doc.layers.get(e.dxf.layer).is_off() for e in group):
                raise ValueError(f"原图标注 {name} 的组中存在隐藏的引出线。")
        readings[handle]=dict(value=round(actual,6),text=label)
    return readings
