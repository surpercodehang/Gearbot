"""Drive a new stepped part and check its passive, parenthesized measurement."""
from contextlib import chdir
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory

import ezdxf
import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "pdf_dwg"))
from convert import main
from engine.param_builder import cold_reload_mutate


def check_stroked_reference():
    from ezdxf.fonts import shapefile
    from engine.cad_tools import CAD_DIR
    from automatic_dimensions import parse_label
    from stroke_readouts import stroke_numbers

    font = shapefile.readfile(str(CAD_DIR / "Fonts" / "simplex.shx"))
    strokes = [list(path.flattening(.08)) for path in font.render_text("(23.0)").sub_paths()]
    ys = [p.y for points in strokes for p in points]
    height = max(ys)-min(ys)
    space = ezdxf.new().modelspace()
    for points in strokes:
        if len(points) > 1:
            space.add_lwpolyline([(p.x/height, p.y/height) for p in points])
    best = next(stroke_numbers(list(space), 1.15))[0][0][1]
    assert best == "(23.0)" and parse_label(best,(0,0,5,1),list(space)).reference


def run(folder):
    check_stroked_reference()
    draw = runpy.run_path(str(Path(__file__).with_name("unseen-native-dimensions.py")))
    xy, unit = draw["xy"], draw["K"]
    with pymupdf.open() as document:
        page = document.new_page(width=180*unit, height=draw["HEIGHT"]*unit)
        profile = [(20, 30), (71, 30), (71, 44), (48, 44), (48, 51), (20, 51)]
        page.draw_polyline([xy(*p) for p in profile], closePath=True, width=.38*unit)
        draw["horizontal"](page, 20, 71, 77, 51, 44, "51.00")
        draw["horizontal"](page, 48, 71, 59, 51, 44, "(23.0)")
        # Same kind of readout on an unrelated feature, without its own driver.
        page.draw_rect(pymupdf.Rect(xy(105, 53), xy(128, 30)), width=.38*unit)
        draw["horizontal"](page, 105, 128, 66, 53, 53, "(23.0)")
        document.save(folder / "input.pdf")
    (folder / "options.json").write_text(json.dumps(dict(name="section.pdf",mode="both")), encoding="utf-8")
    with chdir(folder):
        main()
    report = json.loads((folder / "result.json").read_text("utf-8"))
    result = report.get("parametric")
    assert result, report.get("parameterError")
    rows = result["coverage"]["sourceCallouts"]
    reference, = [row for row in rows if row.get("referenceOnly")]
    driving, = [row for row in rows if not row.get("referenceOnly")]
    control = driving["directControl"]
    assert control and reference["parameters"] == [control] and reference["directControl"] is None
    assert result["parameters"] == [control] and reference["before"]["text"].endswith("(23.0)")
    audit = [row for row in result["coverage"]["dimensionReview"] if row.get("sourceText") == "(23.0)"]
    assert len(audit) == 2
    assert {row.get("dimensionHandle") for row in audit} == {None, reference["handle"]}
    assert not any(row.get("parameters") for row in audit if not row.get("dimensionHandle"))
    drawing = folder / "delivery" / "section-参数化.dwg"
    changed = folder / "edited.dxf"
    cold_reload_mutate(drawing, {control: 53.2}, changed.with_suffix(".dwg"), changed,
                       run_paramsync=False, load_live_sync=True)
    doc = ezdxf.readfile(changed)
    dim = doc.entitydb[reference["handle"]]
    assert dim.dxftype() == "DIMENSION" and dim.has_extension_dict
    assert "ACAD_DIMASSOC" in dim.get_extension_dict()
    assert abs(dim.get_measurement()-25.2) < .002
    labels = [e.plain_text() for e in dim.get_geometry_block().query("MTEXT")]
    assert labels == ["(25.2)"], labels
    outlines = list(doc.modelspace().query('LWPOLYLINE[layer=="PARAM_OUTLINE"]'))
    vertices = [list(entity.get_points("xy")) for entity in outlines]
    shoulder = next(points for points in vertices if len(points) >= 6)
    xs = sorted(set(round(x, 3) for x, y in shoulder))
    assert abs(xs[-1]-xs[-2]-25.2) < .002, xs


if __name__ == "__main__":
    with TemporaryDirectory(prefix="gearbot-reference-check-") as tmp:
        run(Path(tmp))
