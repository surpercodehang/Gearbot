"""Attribute a shared input across two scaled views, a chart and a measurement guide."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import ezdxf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/pdf_dwg"))
from binding_index import parameter_index
from engine.compiler import compile_spec
from engine.param_builder import cold_reload_mutate
from features import geometry_changes


with TemporaryDirectory(prefix="gearbot-targets-") as temp:
    root = Path(temp)
    raw = root / "source.dxf"
    ezdxf.new("R2018").saveas(raw)
    spec = dict(
        project=dict(raw_dxf=str(raw), out_dir=temp, out_name="section", anchor=[-8,-6]),
        views={
            "section": dict(ox=0, oy=20, scale=1),
            "detail": dict(ox=200, oy=20, scale=3),
            "inspection": dict(ox=200, oy=65, scale=1, projection=dict(role="chart")),
        },
        params=[dict(name=name,value=value) for name,value in [("Land",12),("Band",3),("GuideSpan",7),("Depth",4)]],
        lines=[
            dict(view="section", p1=[0,0], p2=["Land",0]),
            dict(view="detail", p1=[0,1], p2=["Land",1],layer="PARAM_THIN",geometry_role="part"),
            dict(view="inspection", p1=[0,0], p2=[10,"Band"]),
            dict(view="section", p1=[0,4], p2=["Land",4],layer="PARAM_THIN"),
            dict(view="section", p1=[0,2], p2=["GuideSpan",2],layer="Defpoints"),
        ],
    )
    recipe=root/"job.json"
    recipe.write_text(json.dumps(spec),encoding="utf-8")
    built=compile_spec(recipe,lang="en")
    dwg,nominal=built["out_dwg"],built["out_dxf"]
    bindings=json.loads(dwg.with_name(dwg.stem+"_spec.json").read_text("utf-8"))
    names=[p["name"] for p in spec["params"]]
    coverage=dict(recipeParameters=names,bound=[])
    pages=[dict(page=1,x=0,widthMm=120),dict(page=2,x=180,widthMm=140)]
    design,index,stats=parameter_index(bindings,coverage,names,{},pages)
    rows={r["name"]:r for r in index}
    assert design==["Land","Band"] and stats["pendingGeometryControls"]==["GuideSpan","Depth"]
    assert rows["Land"]["pages"]==[1,2] and rows["Land"]["views"]==["detail","section"]
    assert rows["Land"]["targetsByRole"]==dict(part=2,projection=1)
    assert rows["Band"]["targetsByRole"]==dict(process=1)
    assert rows["GuideSpan"]["targetsByRole"]==dict(guide=1)
    for name,new_value,expected in [
        ("Land",13.25,dict(part=2,projection=1)),
        ("Band",2.1,dict(process=1)),
        ("GuideSpan",8.5,dict(guide=1)),
    ]:
        edits={name:new_value}
        out=root/"trial.dxf"
        cold_reload_mutate(dwg,edits,out.with_suffix(".dwg"),out,run_paramsync=False)
        result=geometry_changes(nominal,out,coverage,bindings,edits)
        assert result["changedByRole"]==expected
        assert result["changedGeometry"]==expected.get("part",0)+expected.get("process",0)
        if name=="Land":
            actual=ezdxf.readfile(out).modelspace().query("LINE")
            widths=sorted(e.dxf.end.x-e.dxf.start.x for e in actual if e.dxf.layer in {"PARAM_THIN","PARAM_OUTLINE"})
            assert all(abs(a-b)<.001 for a,b in zip(widths,[10,13.25,13.25,39.75],strict=True))
