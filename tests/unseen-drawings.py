"""Create independent metric drawings and measure a single edit in their saved DWGs."""
import json
import math
import random
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import ezdxf
import pymupdf
from ezdxf.math import Vec2


def generate(folder,seed):
    rng=random.Random(seed)
    for kind in ("shaft","flange","slot","freeform","plate"):
        doc=pymupdf.open()
        page=doc.new_page(width=200*72/25.4,height=125*72/25.4)
        u=Vec2.from_deg_angle(rng.uniform(13,31));n=u.orthogonal()
        scale=rng.choice([.5,1,2]) if kind!="shaft" else .75
        origin=Vec2(40,42) if kind=="shaft" else Vec2(98,60)
        def paper(x,y):
            p=origin+scale*(x*u+y*n)
            return (p.x*72/25.4,(125-p.y)*72/25.4)
        def circle(x,y,r):page.draw_circle(paper(x,y),r*scale*72/25.4,width=.9)
        if kind=="shaft":
            lengths=[rng.randint(12,20),rng.randint(24,35),rng.randint(15,21)]
            end_diameter=rng.randint(9,13)
            ds=[end_diameter,rng.randint(19,24),end_diameter]
            # Separate upper and lower outlines, with no enclosing rectangle.
            for sign in (-1,1):
                x=0;pts=[]
                for dx,d in zip(lengths,ds):
                    pts.extend([paper(x,sign*d/2),paper(x+dx,sign*d/2)]);x+=dx
                page.draw_polyline(pts,width=1.15)
            spec=dict(lengths=lengths,diameters=ds)
        elif kind=="flange":
            dia=rng.randint(4,7);pcd=rng.randint(27,35);count=rng.randint(5,9)
            circle(0,0,pcd*.72);circle(0,0,pcd*.19)
            for i in range(count):
                theta=math.tau*i/count
                circle(math.cos(theta)*pcd/2,math.sin(theta)*pcd/2,dia/2)
                circle(math.cos(theta)*pcd/2,math.sin(theta)*pcd/2,(dia+2)/2)
            spec=dict(dia=dia,pcd=pcd,count=count)
        elif kind=="slot":
            span=rng.randint(16,27);r=rng.randint(3,6);k=.5522847498307936
            s=page.new_shape()
            def bez(points):s.draw_bezier(*(paper(x,y) for x,y in points))
            s.draw_line(paper(0,r),paper(span,r))
            bez([(span,r),(span+k*r,r),(span+r,k*r),(span+r,0)])
            bez([(span+r,0),(span+r,-k*r),(span+k*r,-r),(span,-r)])
            s.draw_line(paper(span,-r),paper(0,-r))
            bez([(0,-r),(-k*r,-r),(-r,-k*r),(-r,0)])
            bez([(-r,0),(-r,k*r),(-k*r,r),(0,r)])
            s.finish(width=1,closePath=True);s.commit()
            spec=dict(span=span,width=2*r)
        elif kind=="freeform":
            major,minor=rng.randint(25,36),rng.randint(9,15)
            p=[paper(major/2*math.cos(i*math.tau/64),minor/2*math.sin(i*math.tau/64)) for i in range(64)]
            page.draw_polyline(p,closePath=True,width=.8)
            spec=dict(major=major,width=minor)
        else:
            width,height=rng.randint(34,41),rng.randint(17,24)
            page.draw_polyline([paper(0,0),paper(width,0),paper(width,height),paper(0,height)],closePath=True,width=.9)
            circle(11,7,.55)
            spec=dict(width=width,height=height)
        caption="NOT TO SCALE" if kind=="freeform" else f"SHEET SCALE {scale}:1"
        page.insert_text((330,335),caption,fontsize=9)
        doc.save(folder/(kind+".pdf"));doc.close()
        spec.update(scale=scale,axis=list(u),origin=list(origin))
        (folder/(kind+".json")).write_text(json.dumps(spec))


def check(folder,kind,release):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src/pdf_dwg"))
    from engine.param_builder import cold_reload_mutate
    spec=json.loads((folder/(kind+".json")).read_text())
    report=json.loads((release/"转换记录.json").read_text("utf8"))["parametric"]
    stages=report["coverage"]["discovered"]
    feature=next(z for z in stages if z["kind"]=={"flange":"bolt_pattern"}.get(kind,kind))
    if kind=="freeform":assert feature["scaleNote"] is None and feature["scale"]==1
    else:assert feature["scaleNote"] and abs(feature["scale"]-spec["scale"])<1e-8
    table={row["name"]:row for row in report["parameterTable"]}
    if kind=="plate":
        control=next(k for k,v in report["coverage"]["centerStations"].items() if v["axis"]=="U")
        spec_value=11
    else:
        control=next(k for k,v in feature["parameters"].items() if v=={"flange":"孔阵列节圆直径","shaft":"轴段长度","slot":"长圆孔宽","freeform":"轮廓局部宽度"}[kind])
        spec_value=spec["pcd"] if kind=="flange" else spec["lengths"][0] if kind=="shaft" else spec["width"]
    if kind=="freeform":spec_value*=spec["scale"]
    assert abs(table[control]["value"]-spec_value)<.03 and table[control]["unit"]==("图纸 mm" if kind=="freeform" else "零件 mm")
    dwg=next(release.glob("*-参数化.dwg"))
    with TemporaryDirectory(prefix="gearbot-independent-") as temp:
        p=Path(temp)
        assert "PARAMSYNC_OK" in cold_reload_mutate(dwg,{control:table[control]["value"]+1.0},p/"trial.dwg",p/"trial.dxf")
        doc=ezdxf.readfile(p/"trial.dxf")
        objects=[doc.entitydb[h] for h in feature["handles"]]
        u=Vec2(spec["axis"]);n=u.orthogonal();scale=spec["scale"]
        eps=.035
        if kind=="flange":
            rings=[z for z in stages if z["kind"]=="bolt_pattern"]
            assert len(rings)==2 and all(control in z["parameters"] for z in rings)
            for z in rings:
                assert len(z["handles"])==spec["count"]
                dia=next(table[k]["value"] for k,role in z["parameters"].items() if role=="孔阵列孔径")
                assert min(abs(dia-d) for d in (spec["dia"],spec["dia"]+2))<eps
                for h in z["handles"]:
                    obj=doc.entitydb[h]
                    assert abs(Vec2(obj.dxf.center).distance(Vec2(spec["origin"]))*2/scale-(spec_value+1))<eps
                    assert abs(obj.dxf.radius*2/scale-dia)<eps
        elif kind=="plate":
            circle_row=next(row for row in report["coverage"]["bound"] if row["kind"]=="circle")
            circle=doc.entitydb[circle_row["handle"]]
            offset=(Vec2(circle.dxf.center)-Vec2(spec["origin"]))/scale
            assert abs(offset.dot(u)-12)<eps and abs(offset.dot(n)-7)<eps and abs(circle.dxf.radius/scale-.55)<eps
        else:
            points=[Vec2(x,y) for e in objects for x,y in e.get_points("xy")]
            s,t=zip(*[(v.dot(u),v.dot(n)) for v in points])
            if kind=="shaft":
                assert len(objects)==2 and abs((max(s)-min(s))/scale-(sum(spec["lengths"])+1))<eps
                stations=sorted({round((x-min(s))/scale,1) for x in s})
                assert abs(stations[1]-(spec_value+1))<.11
                assert abs((max(t)-min(t))/scale-max(spec["diameters"]))<eps
                first=next(k for k,r in feature["parameters"].items() if r=="轴段直径")
                assert "PARAMSYNC_OK" in cold_reload_mutate(dwg,{first:table[first]["value"]+1},p/"diam.dwg",p/"diam.dxf")
                changed=ezdxf.readfile(p/"diam.dxf")
                both=[Vec2(x,y) for h in feature["handles"] for x,y in changed.entitydb[h].get_points("xy")]
                sections=[]
                for end in (min(s),max(s)-scale):
                    ordinates=[pt.dot(n) for pt in both if abs(pt.dot(u)-end)<.02]
                    sections.append((max(ordinates)-min(ordinates))/scale)
                assert abs(sections[0]-spec["diameters"][0]-1)<eps and abs(sections[1]-spec["diameters"][-1])<eps
            elif kind=="slot":
                assert abs((max(t)-min(t))/scale-(spec["width"]+1))<eps
                assert abs((max(s)-min(s))/scale-(spec["span"]+spec["width"]+1))<eps
            else:
                assert abs(max(t)-min(t)-(spec_value+1))<eps and abs(max(s)-min(s)-scale*spec["major"])<eps
    print(kind,control,"single edit +1.00 mm verified")


if __name__=="__main__":
    if sys.argv[1]=="make":generate(Path(sys.argv[2]),int(sys.argv[3]))
    else:check(Path(sys.argv[2]),sys.argv[3],Path(sys.argv[4]))
