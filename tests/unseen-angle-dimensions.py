"""Rebuild and edit an unregistered pair of included-angle callouts."""
from pathlib import Path
import json
import math
import shutil
import sys
from tempfile import TemporaryDirectory

import ezdxf
from ezdxf.math import Vec2
import pymupdf


MM=72/25.4
H=140
BASE=Vec2(111,72)
MID_X=115.
HALF_D=13.
INNER_Y=8.
INNER_X=MID_X+(HALF_D-INNER_Y)/math.tan(math.radians(23))


def sheet(p):
    return (p[0]*MM,(H-p[1])*MM)


def line(page,a,b,width=.15):
    page.draw_line(sheet(a),sheet(b),width=width*MM)


def arrow(page,tip,tangent):
    a=tip+(tangent+tangent.orthogonal()*.26)*1.30
    b=tip+(tangent-tangent.orthogonal()*.26)*1.30
    page.draw_polyline([sheet(p) for p in (tip,a,b,tip)],color=None,fill=(0,0,0),width=0,closePath=True)


def arc(page,center,radius,start,stop):
    a,b=math.radians(start),math.radians(stop)
    part=4/3*math.tan((b-a)/4)
    u,v=Vec2.from_angle(a),Vec2.from_angle(b)
    p0=center+u*radius
    p1=p0+u.orthogonal()*radius*part
    p3=center+v*radius
    p2=p3-v.orthogonal()*radius*part
    page.draw_bezier(*[sheet(p) for p in (p0,p1,p2,p3)],width=.15*MM)


def callout(page,half_angle,center,radius,flank_start,label):
    top,bottom=(180-half_angle,180+half_angle)
    gap=math.degrees(3.7/radius)
    for start,stop in ((top,180-gap),(180+gap,bottom)):
        arc(page,center,radius,start,stop)
    for bearing,anchor,sign in zip((top,bottom),flank_start,(1,-1)):
        u=Vec2.from_deg_angle(bearing)
        tip=center+u*radius
        line(page,anchor,tip+u*.9)
        arrow(page,tip,u.orthogonal()*sign)
    width=pymupdf.get_text_length(label,fontname='helv',fontsize=2.1*MM)/MM
    page.insert_text(sheet((center.x-radius-width/2,center.y-.53)),label,fontsize=2.1*MM)


def make(path):
    doc=pymupdf.open()
    page=doc.new_page(width=190*MM,height=H*MM)
    outer_y=HALF_D+4*math.tan(math.radians(50))
    outer=[Vec2(BASE.x,BASE.y+sign*outer_y) for sign in (1,-1)]
    middle=[Vec2(MID_X,BASE.y+sign*HALF_D) for sign in (1,-1)]
    inner=[Vec2(INNER_X,BASE.y+sign*INNER_Y) for sign in (1,-1)]
    for a,b,c,sign in zip(outer,middle,inner,(1,-1)):
        for first,last in ((a,(a.x,BASE.y+sign*24)),(a,b),(b,c),(c,(152,c.y))):
            line(page,first,last,.36)
    for first,last in ((outer[0],outer[1]),(middle[0],middle[1])):
        for i in range(7):
            line(page,first.lerp(last,i/7),first.lerp(last,(i+.75)/7),.13)
    outer_center=Vec2(BASE.x+outer_y/math.tan(math.radians(50)),BASE.y)
    inner_center=Vec2(MID_X+HALF_D/math.tan(math.radians(23)),BASE.y)
    callout(page,50,outer_center,65,outer,'100°±2°')
    callout(page,23,inner_center,51,middle,'46°')
    for p in middle:
        line(page,p,(106,p.y))
    line(page,(107,72-HALF_D),(107,72+HALF_D))
    arrow(page,Vec2(107,72-HALF_D),Vec2(0,1))
    arrow(page,Vec2(107,72+HALF_D),Vec2(0,-1))
    page.insert_text(sheet((106.42,65.05)),'Ø13±0.2',fontsize=2.1*MM,rotate=90)
    line(page,(105,72),(BASE.x,72))
    line(page,(BASE.x,72),(MID_X,72))
    line(page,(MID_X,72),(141,72))
    arrow(page,Vec2(BASE.x,72),Vec2(-1,0))
    arrow(page,Vec2(MID_X,72),Vec2(1,0))
    page.insert_text(sheet((131,72.52)),'2.0±0.1',fontsize=2.1*MM)
    page.insert_text(sheet((119,42)),'DETAIL SCALE 2:1',fontsize=2.1*MM)
    doc.save(path)


def verify(path):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/pdf_dwg'))
    from engine.param_builder import cold_reload_mutate
    from source_callouts import read_source_callouts
    from convert import local_path, run_script

    report=json.loads(path.read_text(encoding='utf-8-sig'))
    product=report['parametric']
    rows={row['sourceText'].replace(' ',''):row for row in product['coverage']['sourceCallouts']}
    assert set(rows)=={'100°±2°','46°','Ø13±0.2','2.0±0.1'},rows
    assert len(product['verifiedAngles'])==2
    models={row['parameter']:row for row in product['verifiedAngles']}
    assert product['coverageStats']['readoutLayout']['nativeEdit']['remainingOverlaps']==0
    values={row['name']:row['value'] for row in product['parameterTable']}
    with TemporaryDirectory(prefix='gearbot-angle-proof-') as tmp:
        job=Path(tmp)
        dwg=job/'parameterized.dwg'
        shutil.copy2(next(path.parent.glob('*-参数化.dwg')),dwg)
        for text,change in (('100°±2°',3.5),('46°',-2.25),('Ø13±0.2',.5),('2.0±0.1',.25)):
            row=rows[text]
            control=row['directControl']
            parts=row.get('deviations')
            key=parts[0] if parts else control
            edited=job/'edited.dxf'
            cold_reload_mutate(dwg,{key:values[key]+change},job/'edited.dwg',edited,
                               run_paramsync=False,load_live_sync=True)
            doc=ezdxf.readfile(edited)
            current={**values,key:values[key]+change,control:values[control]+change}
            shown=read_source_callouts(doc,list(rows.values()),current)
            assert abs(shown[row['handle']]['value']-current[control])<.002
            for angle in models.values():
                lines=[list(doc.entitydb[h].get_points('xy')) for h in angle['geometryHandles']]
                a,b=[Vec2(p[1])-Vec2(p[0]) for p in lines]
                measured=math.degrees(math.atan2(abs(a.det(b)),a.dot(b)))
                assert abs(measured-current[angle['parameter']])<.015
        # Select the rendered arc of the angular dimension in real AutoCAD.
        dxf=ezdxf.readfile(job/'edited.dxf')
        commands=['(setvar "FILEDIA" 0)']
        for row in (rows['100°±2°'],rows['46°']):
            dim=dxf.entitydb[row['handle']]
            arc=next(iter(dim.get_geometry_block().query('ARC')))
            bearing=arc.dxf.start_angle+((arc.dxf.end_angle-arc.dxf.start_angle)%360)*.32
            x,y=Vec2(arc.dxf.center)+Vec2.from_deg_angle(bearing,arc.dxf.radius)
            commands.append(f'(command "_.ZOOM" "_W" (list {x-15} {y-15}) (list {x+15} {y+15}))')
            commands.append(f'(if (setq ss (ssget "_C" (list {x-.08} {y-.08}) (list {x+.08} {y+.08})'
                            f' (list (cons 0 "DIMENSION")))) (princ (strcat "\\nANGLESEL " '
                            f'(cdr (assoc 5 (entget (ssname ss 0)))) "\\n")))')
        from contextlib import chdir
        with chdir(job):
            log=run_script(job/'edited.dwg','native-angular-selection',commands)
        for text in ('100°±2°','46°'):
            assert f"ANGLESEL {rows[text]['handle']}" in log,log


if __name__=='__main__':
    {'make':make,'verify':verify}[sys.argv[1]](Path(sys.argv[2]))
