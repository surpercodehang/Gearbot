"""Exercise recipe features on a small drawing through the native CAD compiler."""
import json
import math
from contextlib import chdir
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import ezdxf
from ezdxf.math import Vec2

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "pdf_dwg"))
from engine.compiler import compile_spec
from engine.geometry_audit import _geometry_residual_gate
from engine.loop_extractor import extract_section_primitives, union_face_cycles
from engine.param_builder import ParametricDrawingBuilder, cold_reload_mutate, eval_expr
from source_callouts import bind_source_callouts, read_source_callouts
from section_bores import detect_bores
from automatic_dimensions import Mark, dimension_label, parse_label, separate_bore_witnesses
from dimension_controls import move_bore_walls, new_control
from binding_index import parameter_index
from source_profiles import bind_source_profiles, station_map
from features import feature_candidates, geometry_changes, split_circles
from convert import inspect_source, region_catalog, verified_recipe


def check_local_catalog(folder):
    digest = "b" * 64
    other = "c" * 64
    recipe = {"source_sha256": digest, "title": "Synthetic"}
    regions = {"outline_regions": [{"name": "Face", "page": 1, "box": [0, 0, 40, 20]}]}
    with patch.dict("os.environ", GEARBOT_CAD_CATALOG=""):
        assert region_catalog(digest) == {}
        assert verified_recipe(digest) is None
    with patch.dict("os.environ", GEARBOT_CAD_CATALOG=str(folder)):
        recipes = folder / "recipes"
        recipes.mkdir()
        (folder / "drawing-regions.json").write_text(json.dumps({digest: regions}), encoding="utf-8")
        assert region_catalog(digest) == regions
        assert region_catalog(other) == {}
        assert verified_recipe(other) is None
        (recipes / (digest + ".yaml")).write_text(f"source_sha256: {digest}\ntitle: Synthetic\n", encoding="utf-8")
        assert verified_recipe(digest) == recipe
        json_recipe = recipes / (digest + ".json")
        json_recipe.write_text(json.dumps(recipe), encoding="utf-8")
        assert verified_recipe(digest) == recipe
        json_recipe.write_text(json.dumps({**recipe, "source_sha256": other}), encoding="utf-8")
        try:
            verified_recipe(digest)
        except ValueError as error:
            assert "SHA-256" in str(error)
        else:
            raise AssertionError("A mismatched recipe was accepted")


def check_arc_recognition():
    space = ezdxf.new().modelspace()
    space.add_arc((12,5),7,270,90)
    space.add_arc((12,5),7,90,270)
    space.add_arc((40,5),7,0,140)
    space.add_arc((40,5),7,160,360)
    space.add_arc((60,5),7,0,195)
    space.add_arc((60,5),7,180,360)
    circles=list(split_circles(space))
    assert len(circles)==1 and circles[0][2]==[(5,-2),(19,12)]


def check_long_outline():
    space=ezdxf.new().modelspace()
    points=[(40+20*math.cos(i*math.tau/120),40+20*math.sin(i*math.tau/120)) for i in range(120)]
    for a,b in zip(points,points[1:]+points[:1]):space.add_line(a,b)
    found=feature_candidates(space,[dict(page=1,x=0,widthMm=100,heightMm=90)],{})
    assert len(found)==1 and found[0][0]=="outline" and len(found[0][2])==120


def check_dimension_chain(folder):
    source=folder/"station_base.dxf"
    ezdxf.new().saveas(source)
    b=ParametricDrawingBuilder(source)
    span={"name":"ShoulderGap","from":4,"to":9,"value":5}
    for view,scale in (("Front",1),("Detail",3)):
        supports=[(40+v*scale,2) for v in (0,4,9,13)]
        evidence={}
        coord=station_map(supports,40,scale,view,"X",False,{"Lead":{"min":3.9,"max":4.1}},
                          [span],.035,b,evidence)
        after={**b.env,"Lead":4.05,"ShoulderGap":6}
        assert abs(eval_expr(coord(40+9*scale),after)-10.05)<1e-7
        assert abs(eval_expr(coord(40+13*scale),after)-13)<1e-7
        assert evidence["ShoulderGap"]["source"]=="标注尺寸链"
    assert sum(p["name"]=="ShoulderGap" for p in b.vars_list)==1


def check_parallel_lands(folder):
    source=folder/"parallel.dxf"
    doc=ezdxf.new()
    for y in (5,12):doc.modelspace().add_line((10,y),(30,y),dxfattribs={"lineweight":25})
    doc.saveas(source)
    b=ParametricDrawingBuilder(source)
    names,_,views=bind_source_profiles(b,[dict(page=1,x=0)],[dict(name="End",page=1,box=[9,4,31,13],
        scale=1,lineweights=[25],yMarks={"Gap":7})])
    assert names==["Gap"] and views[0]["parameters"]["Gap"]["nominal"]==7
    assert any("Gap" in (r["fy"] or "") for r in b.bind_vertices)
    assert all(r["fx"] is None for r in b.bind_vertices)


def check_short_shoulders(folder):
    source=folder/"short-shoulders.dxf"
    doc=ezdxf.new()
    regions=[]
    expected={}
    for name,origin,scale in (("Main",10,1),("Detail",50,2)):
        y=10
        start,groove,end=(origin+d*scale for d in (4,7,10))
        doc.modelspace().add_lwpolyline([(origin,y),(start,y),(start,y-.15*scale),
            (groove,y-.15*scale),(groove,y),(end,y)],dxfattribs={"lineweight":25})
        regions.append(dict(name=name,page=1,box=[origin-1,y-1,end+1,y+1],origin=[origin,y],scale=scale,
            lineweights=[25],xMarks={"Overall":10},xMarkPoints={"Overall":[end,y]},
            xSpans=[dict(name="EndToGroove",fromPoint=[end,y],toPoint=[groove,y],value=3),
                    dict(name="GrooveWidth",fromPoint=[groove,y],toPoint=[start,y],value=3)]))
        expected[start],expected[groove],expected[end]=start-scale,groove,end
    doc.saveas(source)
    builder=ParametricDrawingBuilder(source)
    _,_,views=bind_source_profiles(builder,[dict(page=1,x=0)],regions)
    assert all(not view["unmatchedMarks"] for view in views)
    after={**builder.env,"GrooveWidth":4}
    actual={}
    for vert in builder.bind_vertices:
        x=vert["ax"]+vert["vx"]
        if vert["fx"]:
            actual[round(x,6)]=vert["ax"]+eval_expr(vert["fx"],after)
    assert all(abs(actual[x]-y)<.0001 for x,y in expected.items())


def check_source_callout(folder):
    source=folder/"source-readout.dxf"
    doc=ezdxf.new()
    doc.layers.new("PDF_Geometry")
    space=doc.modelspace()
    layer={"layer":"PDF_Geometry"}
    space.add_line((20.1,30.1),(20.5,30.3),dxfattribs=layer)
    space.add_line((25.1,30.1),(25.5,30.3),dxfattribs=layer)
    old_segments=[[(50.2,47),(60.4,47)],[(60.4,53),(50.2,53)],[(60,47),(60,53)]]
    for start,end in old_segments:
        space.add_lwpolyline([start,end],dxfattribs=layer)
    duplicate=space.add_line(*old_segments[0],dxfattribs=layer).dxf.handle
    adjacent=space.add_line((48,47.07),(60.4,47.07),dxfattribs=layer).dxf.handle
    space.add_line((59.7,50.24),(60.1,50.47),dxfattribs=layer)
    space.add_line((59.7,49.5),(60.1,49.75),dxfattribs=layer)
    space.add_line((60,47),(60.2,47.35),dxfattribs=layer)
    space.add_line((60,53),(60.2,52.65),dxfattribs=layer)
    for x,direction in ((35,1),(45,-1)):
        space.add_line((x,58),(x,65.8),dxfattribs=layer)
        space.add_solid([(x,65),(x+.85*direction,65.21),(x+.85*direction,64.79)],dxfattribs=layer)
    for a,b in [((35,65),(38.8,65)),((41.2,65),(45,65)),((39.4,65),(39.65,65.4))]:
        space.add_line(a,b,dxfattribs=layer)
    doc.saveas(source)
    builder=ParametricDrawingBuilder(source)
    builder.add_var("Pitch",6.8)
    builder.add_var("LabelOnly",10)
    builder.add_var("Width",20)
    builder.add_tol_var("Span","limits",min_val=11.8,max_val=12.2)
    builder.add_param_line((0,0),("Pitch",0),40,30,.5,(35,25))
    specs=[dict(parameter="Pitch",view="End",box=[20,30,21,31],multiplier=7,precision=1),
           dict(parameter="LabelOnly",view="End",box=[25,30,26,31],precision=0),
           dict(parameter="Span",view="End",box=[59.65,50.2,60.2,50.55],position=[60,50],
                dimension=dict(p1=[0,"-Span/2"],p2=[0,"Span/2"],base=[20,0],vertical=True,limits=True,
                               source_segments=old_segments,
                               extra_boxes=[[59.65,49.45,60.2,49.8],[59.9,46.95,60.25,47.4],[59.9,52.6,60.25,53.05]])),
           dict(parameter="Width",view="End",box=[39,64.7,41,65.6],precision=1)]
    callouts=bind_source_callouts(builder,{"End":{"ox":50,"oy":50,"scale":.5}},specs,(10,10))
    dwg,dxf,_=builder.build(folder,"native-readout")
    nominal=ezdxf.readfile(dxf)
    assert nominal.layers.get("PDF_VALUE_REFERENCE").is_off()
    native = read_source_callouts(nominal,callouts,builder.env)
    assert native[callouts[0]["handle"]]["text"]=="47.6"
    whole=callouts[2]
    assert whole['wholeDimension'] and len(whole['hiddenSourceHandles']) == 8
    assert duplicate in whole['hiddenSourceHandles'] and nominal.entitydb[adjacent].dxf.layer == 'PDF_Geometry'
    assert '12.20^ 11.80' in native[whole['handle']]['text']
    recovered=callouts[3]
    assert recovered['wholeDimension'] and recovered['recoveredFromSource']
    edits={"Pitch":6.9,"Span_Max":12.6,"Width":21.75}
    cold_reload_mutate(dwg,edits,folder/"readout-edited.dwg",folder/"readout-edited.dxf",
                       run_paramsync=False,load_live_sync=True)
    changed=ezdxf.readfile(folder/"readout-edited.dxf")
    readings=read_source_callouts(changed,callouts,{**builder.env,**edits,"Span":12.2})
    assert readings[callouts[0]["handle"]]["text"]=="48.3"
    assert '12.60^ 11.80' in readings[whole['handle']]['text']
    assert readings[recovered['handle']]['text']=="21.75"
    spec=json.loads(dwg.with_name(dwg.stem+"_spec.json").read_text("utf8"))
    names,_,_=parameter_index(spec,{"sourceCallouts":callouts},["Pitch","LabelOnly","Span"],{},[dict(page=1,x=0,widthMm=80)])
    assert names==["Pitch"]


def check_shared_section_and_radial_dimensions(folder):
    raw=folder/"cross-page-section.dxf"
    source=ezdxf.new("R2018")
    space=source.modelspace()
    space.add_lwpolyline([(20,30),(30,30),(30,36),(20,36)],close=True)
    space.add_line((25,30),(25,36))
    for x in (22,22.6,23.2,23.8):
        space.add_line((x,31),(x+1.5,32.5))
    space.add_line((21,35),(22,36))
    source.saveas(raw)
    unfiltered=extract_section_primitives(raw,(20,30),.5,(-1,-1,21,13))
    filtered=extract_section_primitives(raw,(20,30),.5,(-1,-1,21,13),auto_filter_uniform_lw=True,
                                        exclude_boxes_local=[(9.9,-.1,10.1,12.1)])
    assert len(unfiltered)==10 and len(filtered)==5
    assert ((2,10),(4,12)) in filtered  # An isolated chamfer of the same angle survives.
    section=dict(bbox_local=[-1,-1,21,13],include_open_chains=False,auto_filter_uniform_lw=True,
                 snap_tol_sheet=.02,bridge_gap_sheet=.11,exclude_boxes_local=[[1.9,9.9,4.1,12.1]],
                 deform={"dx_rules":[{"when":{"x":[19,21]},"delta":"SectionWidth-20"}]})
    spec={"project":{"anchor":[0,0],"raw_dxf":str(raw),"out_dir":str(folder),"out_name":"handover"},
          "views":{"main":{"ox":20,"oy":30,"scale":.5},"detail":{"ox":150,"oy":30,"scale":1.5}},
          "params":[{"name":"SectionWidth","value":20},{"name":"BoreD","value":12}],
          "extracted_sections":[{**section,"view":"main","walls":[{"name":"main_wall","seeds":[[2,6],[18,6]]}]},
            {**section,"view":"detail","source_view":"main","walls":[{"name":"detail_wall","seeds":[[2,6],[18,6]]}]}],
          "circles":[{"id":"bore","view":"detail","center":[40,8],"diameter":"BoreD"}],
          "dims":[{"type":"diameter","view":"detail","circle_id":"bore","location":[54,16],"basic":True},
                  {"type":"radius","view":"detail","circle_id":"bore","location":[52,1]}]}
    path=folder/"handover.json"
    path.write_text(json.dumps(spec),encoding="utf8")
    result=compile_spec(path,lang="en")
    cold_reload_mutate(result["out_dwg"],{"SectionWidth":22,"BoreD":14},
                       folder/"handover-edited.dwg",folder/"handover-edited.dxf",run_paramsync=False)
    changed=ezdxf.readfile(folder/"handover-edited.dxf")
    walls=sorted(changed.modelspace().query('LWPOLYLINE[layer=="PARAM_OUTLINE"]'),key=lambda e:e[0][0])
    for wall,start,scale in zip(walls,(20,150),(.5,1.5),strict=True):
        xs=[x for x,y in wall.get_points("xy")]
        assert abs(min(xs)-start)<.001 and abs(max(xs)-start-22*scale)<.001
    dimensions={entity.dimtype:entity for entity in changed.modelspace().query('DIMENSION')}
    assert dimensions[3].override()["dimgap"]<0
    assert abs(dimensions[3].get_measurement()/1.5-14)<.001
    assert abs(dimensions[4].get_measurement()/1.5-7)<.001
    try:
        union_face_cycles([[0,1,2],[3,4,5]])
    except ValueError:
        pass
    else:
        raise AssertionError("Disjoint material was silently discarded")


def check_bidirectional_geometry(folder):
    raw, out = folder/"evidence.dxf", folder/"comparison.dxf"
    source = ezdxf.new()
    source.modelspace().add_line((100,30),(120,30))
    source.saveas(raw)
    compiled = ezdxf.new()
    space = compiled.modelspace()
    layer = {"layer":"PARAM_OUTLINE"}
    space.add_line((100,30),(120,30),dxfattribs=layer)
    space.add_line((100,36),(120,36),dxfattribs=layer)
    space.add_line((201,70),(240,70),dxfattribs=layer)
    compiled.saveas(out)
    region = {"view":"main","bbox_local":[-1,-1,11,4]}
    spec = {"views":{"main":{"ox":100,"oy":30,"scale":2}},"verify":{"geometry_audit":region}}
    assert _geometry_residual_gate(raw,out,spec)["pass"]
    region["max_rev_p95_sheet_mm"] = 0.2
    issue = _geometry_residual_gate(raw,out,spec)
    assert not issue["pass"] and issue["p99"] == 0
    reverse = issue["reverse"]
    assert reverse["count"] == 6 and reverse["p95"] == 3 and reverse["sheetMm"]["p95"] == 6
    assert reverse["failedLimits"] == ["max_rev_p95_sheet_mm"]
    assert reverse["worst"][0] == {"residualMm":3,"local":[10,3],"sheet":[120,36]}
    region["bbox_local"][3] = 1
    assert _geometry_residual_gate(raw,out,spec)["pass"]


def verify_drawing(path, pitch):
    doc = ezdxf.readfile(path)
    model = doc.modelspace()
    bore, = model.query('CIRCLE[layer=="PARAM_OUTLINE"]')
    assert bore.dxf.center.isclose((90 + pitch, 50, 0), abs_tol=0.001)
    ring, = model.query('CIRCLE[layer=="PARAM_CENTER"]')
    assert ring.dxf.center.isclose((100, 54, 0)) and abs(ring.dxf.radius - 6) < 0.001
    assert ring.dxf.linetype == "PHANTOM2" and "PHANTOM2" in doc.linetypes
    edges = model.query('LINE[layer=="PARAM_OUTLINE"]')
    assert len(edges) == 2
    assert sorted(round(edge.dxf.start.y, 4) for edge in edges) == [50 - pitch + 8, 50 + pitch - 8]
    dim, = model.query('DIMENSION[layer=="PARAM_DIM"]')
    assert dim.dxf.text_midpoint.isclose((108, 66, 0), abs_tol=0.001)
    assert dim.override().get("dimtmove") == 1 and dim.override().get("dimtofl") == 0


def check_unseen_shared_bore(folder):
    path=folder/'section-bore-base.dxf'
    source=ezdxf.new()
    source.saveas(path)
    builder=ParametricDrawingBuilder(path)
    untouched=[]
    for (x0,x1), y in (((20,90),30),((20,90),65),((24,100),103)):
        for offset in (-9,-4,0,4,9):
            bounds=(x0-2,x1+2) if offset==0 else (x0,x1)
            if abs(offset)==4:
                handle=builder.add_param_polyline([(bounds[0],y+offset),(bounds[1],y+offset)],0,0,1,(0,0),closed=False)
                if y==103:untouched.append(handle)
            else:
                builder.msp.add_line((bounds[0],y+offset),(bounds[1],y+offset))
    label=parse_label('Ø8.00±0.10',(97.6,28.56,108.5,31.44),[])
    assert dimension_label([label],[],1,26,34,96,None,[]) is label
    unrelated=parse_label('Ø8.00±0.10',(100.5,28.56,111,31.44),[])
    assert dimension_label([unrelated],[],1,26,34,96,None,[]) is None
    mark=Mark(1,1,96,(26,34),(90.85,90.85),label,[],.8)
    def material_wall(level, bounds):
        a,b=(20,level),(90,level)
        return bounds,[(Vec2(a),Vec2(b),a,b)],{}
    witnesses=separate_bore_witnesses(mark,[
        material_wall(26,(20,21,90,26)),material_wall(34,(20,34,90,39)),
    ])
    assert witnesses and [tuple(point) for point,_ in witnesses[2:]]==[(90,26),(90,34)]
    pages=[dict(page=1,x=0,widthMm=130,heightMm=125)]
    bores=detect_bores(builder.msp,pages,[mark],set())[id(mark)]
    assert [sum(view['walls'])/2 for view in bores]==[30,65]
    changes={}
    witnesses=move_bore_walls(builder,'SharedBore',bores,label.value)
    verify=new_control(builder,'SharedBore',label,changes,step=.25)
    dim=builder.add_param_linear_dim((90,'30-SharedBore/2'),(90,'30+SharedBore/2'),(96,0),
            0,0,1,(0,0),vertical=True,tol_param='SharedBore',dimtdec=1,nominal_deviation_prefix='%%c ',dimension_guide=True)
    dwg,dxf,_=builder.build(folder,'unseen-shared-bore')
    edited=folder/'unseen-shared-bore-changed.dxf'
    assert 'PARAMSYNC_OK' in cold_reload_mutate(dwg,changes,edited.with_suffix('.dwg'),edited)
    nominal,changed=(ezdxf.readfile(f) for f in (dxf,edited))
    for view in witnesses:
        lo,hi=(changed.entitydb[h][i][1] for h,i,_ in (view['lower'],view['upper']))
        assert abs(hi-lo-8.25)<.001 and abs((hi+lo)/2-view['centerMm'])<.001
    assert [changed.entitydb[h][0][1] for h in untouched]==[99,107]
    call=dict(handle=dim,parameter='SharedBore',scale=1,precision=0,multiplier=1,**verify)
    assert '8' in read_source_callouts(nominal,[call],builder.env)[dim]['text']
    values={**builder.env,**changes,'SharedBore':8.25}
    assert '8.25' in read_source_callouts(changed,[call],values)[dim]['text']


def run(folder):
    drawing = folder / "base.dxf"
    ezdxf.new("R2018").saveas(drawing)
    source = ezdxf.new()
    source.modelspace().add_line((130,25),(150,35))
    source.modelspace().add_line((12,10),(20,20))
    other = folder/"two-pages.dxf"
    source.saveas(other)
    with chdir(folder):
        info = inspect_source(other,[{"page":1,"x":0,"widthMm":80,"heightMm":60},
                                     {"page":2,"x":100,"widthMm":80,"heightMm":60}],
                              "fixture",{"page":2,"region":[31,24,46,34]})
    assert info["regionEntityCount"]==1
    assert info["regionEntities"][0]["start"]==[130,25]
    spec = {
        "project": {"anchor": [0, 0], "raw_dxf": str(drawing), "out_dir": str(folder), "out_name": "test"},
        "views": {"section": {"ox": 90, "oy": 50, "scale": 2}},
        "params": [{"name": "Pitch", "value": 18}],
        "macros": {"offset": "Pitch/2-4", "label_x": "7+2"},
        "lines": [{"view": "section", "mirror_y": True,
                   "p1": [0, "{sign}{offset}"], "p2": [6, "{sign}{offset}"]}],
        "circles": [
            {"view": "section", "center": ["Pitch/2", 0], "diameter": 2},
            {"view": "section", "center": [5, 2], "diameter": 6,
             "layer": "PARAM_CENTER", "linetype": "PHANTOM2", "bind": False},
        ],
        "dims": [{"type": "angular", "view": "section", "base": [4, 2],
                  "l1_p1": [0, 0], "l1_p2": [5, 0], "l2_p1": [0, 0], "l2_p2": [5, 5],
                  "text_pos": ["{label_x}", 8], "dimtmove": 1, "dimtofl": 0}],
    }
    recipe = folder / "recipe.json"
    recipe.write_text(json.dumps(spec), encoding="utf-8")
    build = compile_spec(recipe, lang="en")
    dwg, nominal = build["out_dwg"], build["out_dxf"]
    bindings = json.loads(dwg.with_name(dwg.stem + "_spec.json").read_text("utf-8"))
    assert len(bindings["bind_circles"]) == 1
    verify_drawing(nominal, 18)
    changed = folder / "changed.dxf"
    edits = {"Pitch": 22}
    assert "PARAMSYNC_OK" in cold_reload_mutate(dwg, edits, folder / "changed.dwg", changed)
    verify_drawing(changed, 22)
    checks = geometry_changes(nominal, changed, "section", bindings, edits)
    assert checks["changedGeometry"] == 3 and checks["maxBindingErrorMm"] < 0.005


if __name__ == "__main__":
    check_arc_recognition()
    check_long_outline()
    with TemporaryDirectory(prefix="gearbot-recipe-") as temp:
        check_local_catalog(Path(temp))
        check_dimension_chain(Path(temp))
        check_parallel_lands(Path(temp))
        check_short_shoulders(Path(temp))
        check_source_callout(Path(temp))
        check_shared_section_and_radial_dimensions(Path(temp))
        check_bidirectional_geometry(Path(temp))
        check_unseen_shared_bore(Path(temp))
        run(Path(temp))
