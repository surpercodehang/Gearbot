"""Bind original circular outlines or arc fragments to verified design dimensions."""
import math

from ezdxf.math import Vec2

from drawing_topology import read_stroke
from engine.param_builder import eval_expr
from geometry_roles import register_target


def bind_source_rounds(builder, views, specs):
    if not specs:return []
    features=[]
    for row in specs:
        view=views[row['view']]
        origin=Vec2(view['ox'],view['oy'])
        scale=view['scale']
        center=tuple(row.get('center',(0,0)))
        nominal_center=tuple(eval_expr(str(v),builder.env) for v in center)
        diameter=row['diameter']
        nominal_diameter=eval_expr(str(diameter),builder.env)
        center_mm=origin+Vec2(nominal_center)*scale+Vec2(row.get('sheetCenterOffset',(0,0)))
        tolerance=float(row.get('searchMm',.045))
        radius=float(row.get('sheetRadius',nominal_diameter*scale/2))
        if not (0<tolerance<=.12 and radius>0 and scale>0):
            raise ValueError('原图圆弧的比例、半径或搜索公差无效。')
        features.append(dict(spec=row,center=center_mm,radius=radius,tolerance=tolerance,scale=scale,
                             centerExpr=center,centerValues=nominal_center,diameter=diameter,value=nominal_diameter,
                             matches=[], bins=set()))
    for entity in builder.msp.query('CIRCLE ARC LWPOLYLINE SPLINE'):
        if entity.dxf.layer.startswith(('PARAM_', 'Defpoints', 'PDF_红色批注')):continue
        if entity.dxftype()=='CIRCLE':
            actual=Vec2(entity.dxf.center);r=entity.dxf.radius
            for f in features:
                if entity.dxf.lineweight not in f['spec'].get('lineweights',[entity.dxf.lineweight]):continue
                if actual.distance(f['center'])+abs(r-f['radius'])<=f['tolerance']:
                    f['matches'].append((entity,None));f['bins'].update(range(72))
            continue
        pts=read_stroke(entity)
        if pts is None or len(pts.points)<2:continue
        for f in features:
            center,r,tol=f['center'],f['radius'],f['tolerance']
            faceted=f['spec'].get('faceted',False)
            if not faceted and (len(pts.points)<3 or (not pts.curved and len(pts.points)<4)):continue
            if entity.dxf.lineweight not in f['spec'].get('lineweights',[entity.dxf.lineweight]):continue
            if any(abs(p.distance(center)-r)>tol for p in pts.points):continue
            angles=[(p-center).angle for p in pts.points]
            steps=[math.remainder(b-a,math.tau) for a,b in zip(angles,angles[1:])]
            if pts.closed:steps.append(math.remainder(angles[0]-angles[-1],math.tau))
            sweep=sum(steps)
            if abs(sweep)<math.radians(.5 if faceted else 5) or abs(sum(map(abs,steps))-abs(sweep))>math.radians(3):continue
            # A straight secant lying inside a search band is not arc evidence.
            if faceted:
                segs=list(zip(pts.points,pts.points[1:]+(pts.points[:1] if pts.closed else [])))
                if any(abs(((a+b)/2).distance(center)-r)>tol for a,b in segs):continue
            elif not pts.curved:
                p,q=pts.points[0],max(pts.points,key=pts.points[0].distance)
                if max(abs((q-p).det(v-p)) for v in pts.points)<.005*p.distance(q):continue
            f['matches'].append((entity,pts))
            for angle,step in zip(angles,steps):
                sections=max(1,math.ceil(abs(step)/math.radians(4)))
                f['bins'].update(round(math.degrees(angle+step*j/sections)/5)%72 for j in range(sections+1))
    report=[];claimed=set()
    for f in features:
        row=f['spec']; center=f['center']; scale=f['scale']; diameter=f['diameter']; nominal=f['value']
        if len(f['bins'])*5<row.get('minSweepDeg',120):
            raise ValueError(f"{row['id']} 的原图圆弧证据不足（约 {len(f['bins'])*5}°）。")
        delta=[f"({scale:.12g})*(({expr})-({value:.12g}))" if isinstance(expr,str) else None
               for expr,value in zip(f['centerExpr'],f['centerValues'])]
        handles=[]
        for entity,trace in f['matches']:
            if entity.dxf.handle in claimed:
                raise ValueError(f"{row['id']} 与另一项尺寸使用了同一原图圆弧。")
            claimed.add(entity.dxf.handle)
            def move(point,radial):
                result=[]
                for i in range(2):
                    terms=[delta[i]] if delta[i] else []
                    if radial and isinstance(diameter,str) and abs(radial[i])>1e-9:
                        terms.append(f"({radial[i]*scale/2:.12g})*(({diameter})-({nominal:.12g}))")
                    result.append(f"({point[i]:.12g})+"+"+".join(terms) if terms else point[i])
                return tuple(result)
            anchor=(center.x-f['radius']-10,center.y-f['radius']-10)
            if trace is None:
                size=2*entity.dxf.radius
                size=f"({size:.12g})+({scale:.12g})*(({diameter})-({nominal:.12g}))" if isinstance(diameter,str) else size
                handle=builder.add_param_circle(move(Vec2(entity.dxf.center),None),size,0,0,1,anchor,lineweight=entity.dxf.lineweight)
            else:
                points=[move(p,(p-center).normalize()) for p in trace.points]
                handle=builder.add_param_polyline(points,0,0,1,anchor,closed=trace.closed,lineweight=entity.dxf.lineweight)
            output=builder.doc.entitydb[handle]
            register_target(builder,handle,row['view'],row)
            for key in ('color','true_color','linetype'):
                if entity.dxf.hasattr(key):output.dxf.set(key,entity.dxf.get(key))
            builder.msp.delete_entity(entity)
            handles.append(handle)
        report.append(dict(id=row['id'],view=row['view'],handles=handles,centerMm=list(center),scale=scale,
                           sourceSweepDeg=min(360,len(f['bins'])*5),parameters=row.get('parameters',[])))
    return report
