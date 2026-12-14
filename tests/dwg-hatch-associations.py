"""Reopen a native section with a moving side and a circular island."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import ezdxf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "pdf_dwg"))
from engine.geometry_audit import verify_hatch_associations
from engine.param_builder import ParametricDrawingBuilder, cold_reload_mutate


def expect_failure(doc, specs):
    try:
        verify_hatch_associations(doc, specs)
    except ValueError:
        return
    raise AssertionError("a disconnected or stale hatch passed")


def run(folder):
    source = folder / "section.dxf"
    ezdxf.new().saveas(source)
    builder = ParametricDrawingBuilder(source)
    builder.add_var("Span", 27)
    builder.add_var("Bore", 3)
    frame = dict(ox=31, oy=24, scale=1.5, anchor=(0, 0))
    outer = builder.add_param_polyline([(0, 0), ("Span", 0), ("Span", 11), (0, 11)], **frame)
    island = builder.add_param_circle((12, 6), "Bore", **frame)
    builder.add_assoc_hatch([outer], island_handles=[island])
    dwg, nominal, _ = builder.build(folder, "section")
    specs = json.loads((folder / "section_spec.json").read_text("utf-8"))
    changed = folder / "modified.dxf"
    cold_reload_mutate(dwg, {"Span": 32, "Bore": 4.5}, changed.with_suffix(".dwg"), changed,
                       run_paramsync=False, load_live_sync=True)

    for path, span, dia in [(nominal, 27, 3), (changed, 32, 4.5)]:
        doc = ezdxf.readfile(path)
        assert abs(max(doc.entitydb[outer].get_points("x"))[0] - (31+1.5*span)) < .005
        assert abs(doc.entitydb[island].dxf.radius*2 - 1.5*dia) < .005
        assert verify_hatch_associations(doc, specs) == dict(hatches=1, boundaryLoops=2, islandLoops=1)

    circle = doc.entitydb[island]
    circle.dxf.radius += .2
    expect_failure(doc, specs)
    circle.dxf.radius -= .2
    hatch = doc.modelspace().query("HATCH").first
    delta = ezdxf.math.Vec2(80, 0)
    circle.dxf.center += delta
    for edge in hatch.paths[-1].edges:
        edge.center += delta
    expect_failure(doc, specs)
    circle.dxf.center -= delta
    for edge in hatch.paths[-1].edges:
        edge.center -= delta
    hatch.dxf.associative = 0
    expect_failure(doc, specs)
    hatch.dxf.associative = 1
    hatch.paths[-1].source_boundary_objects.clear()
    expect_failure(doc, specs)
    assert verify_hatch_associations(doc, {})["hatches"] == 0


if __name__ == "__main__":
    with TemporaryDirectory(prefix="gearbot-hatch-check-") as tmp:
        run(Path(tmp))
