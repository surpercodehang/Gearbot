"""Regression tests for generalized performance and accuracy enhancements."""
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "pdf_dwg"))

import ezdxf
from ezdxf.math import Vec2

from angular_dimensions import discover_angles
from automatic_dimensions import _snap_exact_scale
from design_parameter_scope import chunk_long_polylines
from dimension_glyphs import TextRun, recover_runs
from engine.param_builder import (
    ParametricDrawingBuilder,
    cold_reload_mutate,
    eval_expr,
    read_dxf_fast,
    strip_assoc_objects_dxf,
)


def test_exact_scale_snapping():
    # Exact 1:1 and 4:1 sheets with tiny statistical bias snap to exact rational scales.
    assert _snap_exact_scale(0.9999486, [0.99999, 1.00001, 0.99998, 0.99975], (4.0,)) == 1.0
    assert _snap_exact_scale(3.99874, [3.9998, 4.0001, 3.9999, 3.9950], (4.0,)) == 4.0
    # Printed-to-fit sheets (non-standard or uniformly shrunk) must never snap.
    assert abs(_snap_exact_scale(0.48712, [0.4871, 0.4872, 0.4870], ()) - 0.48712) < 1e-9
    assert abs(_snap_exact_scale(0.9990, [0.9990, 0.9990, 0.9990], ()) - 0.9990) < 1e-9


def test_stacked_zero_deviation_recovery():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

    def add_run(text, x0, y0, x1, y1):
        ent = msp.add_mtext(text, dxfattribs={"layer": "PDF_TEXT"})
        ent.set_location((x0, y0))
        run = TextRun(
            text=text,
            box=(x0, y0, x1, y1),
            origin=Vec2(x0, y0),
            direction=Vec2(1.0, 0.0),
            characters=[(ch, (x0, y0, x1, y1)) for ch in text],
        )
        return ent, run

    # Case 1: valid ISO hole fit 20 +0.021 / 0
    e_nom1, r_nom1 = add_run("20", 10.0, 10.0, 14.0, 13.0)
    e_es1, r_es1 = add_run("+0.021", 14.3, 11.7, 19.0, 13.0)
    e_ei1, r_ei1 = add_run("0", 14.3, 10.1, 15.5, 11.4)

    # Case 2: valid ISO shaft fit 30 0 / -0.025
    e_nom2, r_nom2 = add_run("30", 40.0, 10.0, 44.0, 13.0)
    e_es2, r_es2 = add_run("0", 44.3, 11.7, 45.5, 13.0)
    e_ei2, r_ei2 = add_run("-0.025", 44.3, 10.1, 49.0, 11.4)

    # Case 3: stray unaligned 0 far to the right of +0.021 must NOT merge
    e_nom3, r_nom3 = add_run("40", 70.0, 10.0, 74.0, 13.0)
    e_es3, r_es3 = add_run("+0.021", 74.3, 11.7, 79.0, 13.0)
    e_stray, r_stray = add_run("0", 78.2, 10.1, 79.4, 11.4)

    # Case 4: inverted 0 above +0.021 (upper=0 < lower=+0.021) must NOT merge
    e_nom4, r_nom4 = add_run("50", 100.0, 10.0, 104.0, 13.0)
    e_zero_hi, r_zero_hi = add_run("0", 104.3, 11.7, 105.5, 13.0)
    e_pos_lo, r_pos_lo = add_run("+0.021", 104.3, 10.1, 109.0, 11.4)

    ents = [e_nom1, e_es1, e_ei1, e_nom2, e_es2, e_ei2, e_nom3, e_es3, e_stray, e_nom4, e_zero_hi, e_pos_lo]
    runs = [r_nom1, r_es1, r_ei1, r_nom2, r_es2, r_ei2, r_nom3, r_es3, r_stray, r_nom4, r_zero_hi, r_pos_lo]
    rec = recover_runs(ents, runs, lambda _box: [])
    texts = [row[0] for row in rec]
    assert "20 +0.021/-0" in texts, texts
    assert "30 +0/-0.025" in texts, texts
    assert not any(t.startswith("40 ") for t in texts), texts
    assert not any(t.startswith("50 ") for t in texts), texts


def test_outside_arrow_angular_dimension():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    c = Vec2(100.0, 50.0)
    rad = 30.0
    a1_deg, a2_deg = 0.0, 30.0
    u1 = Vec2.from_deg_angle(a1_deg)
    u2 = Vec2.from_deg_angle(a2_deg)

    # Heavy contour flanks along rays 0 deg and 30 deg
    msp.add_line(c + u1 * 8.0, c + u1 * 20.0, dxfattribs={"layer": "PDF_GEOM", "lineweight": 30})
    msp.add_line(c + u2 * 8.0, c + u2 * 20.0, dxfattribs={"layer": "PDF_GEOM", "lineweight": 30})
    # Thin witness extension rays extending past arc radius
    msp.add_line(c + u1 * 21.5, c + u1 * 33.0, dxfattribs={"layer": "PDF_GEOM", "lineweight": 13})
    msp.add_line(c + u2 * 21.5, c + u2 * 33.0, dxfattribs={"layer": "PDF_GEOM", "lineweight": 13})

    # Outside arrows pointing inward toward sector (tails extend outward from sector)
    tip1 = c + u1 * rad
    tip2 = c + u2 * rad
    t1_out = Vec2.from_deg_angle(a1_deg - 90.0)  # CW outside of [0, 30]
    t2_out = Vec2.from_deg_angle(a2_deg + 90.0)  # CCW outside of [0, 30]
    for tip, tout, rdir in ((tip1, t1_out, u1), (tip2, t2_out, u2)):
        base = tip + tout * 2.6
        msp.add_solid(
            [tip, base + rdir * 0.45, base - rdir * 0.45, tip],
            dxfattribs={"layer": "PDF_GEOM", "lineweight": 13},
        )
    # Two outside arcs extending away from sector from each arrow tip
    msp.add_arc(c, rad, start_angle=345.0, end_angle=360.0, dxfattribs={"layer": "PDF_GEOM", "lineweight": 13})
    msp.add_arc(c, rad, start_angle=30.0, end_angle=45.0, dxfattribs={"layer": "PDF_GEOM", "lineweight": 13})

    # Label centered on sector bisector
    bis = Vec2.from_deg_angle(15.0)
    lpt = c + bis * rad
    mt = msp.add_mtext("30°", dxfattribs={"layer": "PDF_TEXT", "char_height": 2.5})
    mt.set_location((lpt.x - 1.5, lpt.y + 1.2))

    pages = [dict(page=1, x=0.0, widthMm=210.0, heightMm=150.0, scaleNotes=[])]
    review = []
    found, _ = discover_angles(msp, pages, {}, set(), review)
    assert len(found) == 1, f"Expected outside-arrow 30 deg angle to be discovered, got {len(found)} review={review}"
    assert abs(found[0].label.value - 30.0) < 1e-6


def test_strip_assoc_objects_pair_safe():
    # Ensure ACDBASSOC* objects containing value lines equal to "0" are cleanly removed
    # while DIMASSOC and DICTIONARY objects remain intact.
    sample = "\n".join([
        "  0", "SECTION",
        "  2", "OBJECTS",
        "  0", "DICTIONARY",
        "  5", "10",
        " 70", "0",
        "  0", "ACDBASSOCVARIABLE",
        "  5", "20",
        " 70", "0",
        "  1", "P1_Length1",
        " 40", "0",
        "  0", "ACDBASSOC2DCONSTRAINTGROUP",
        "  5", "21",
        " 90", "0",
        "  0", "DIMASSOC",
        "  5", "30",
        " 90", "3",
        "  0", "ENDSEC",
        "  0", "EOF", "",
    ])
    with TemporaryDirectory(prefix="gb_strip_test_") as tmp:
        p = Path(tmp) / "test.dxf"
        p.write_text(sample, encoding="utf-8")
        cleaned = strip_assoc_objects_dxf(p)
        assert "ACDBASSOCVARIABLE" not in cleaned
        assert "ACDBASSOC2DCONSTRAINTGROUP" not in cleaned
        assert "P1_Length1" not in cleaned
        assert "DICTIONARY" in cleaned
        assert "DIMASSOC" in cleaned


def test_chunk_long_polylines_end_to_end():
    with TemporaryDirectory(prefix="gb_chunk_test_") as tmp:
        tmp_dir = Path(tmp)
        blank = ezdxf.new("R2018")
        blank.units = 4
        base_dxf = tmp_dir / "base.dxf"
        blank.saveas(base_dxf)

        builder = ParametricDrawingBuilder(base_dxf)
        builder.add_var("Width", 40.0)
        builder.add_var("Height", 20.0)
        # 32-vertex closed parametric rectangle with intermediate stations along each side
        pts_spec = []
        for i in range(8):
            f = i / 8.0
            pts_spec.append((f"{f:.6g}*Width" if f > 0 else 0.0, 0.0))
        for i in range(8):
            f = i / 8.0
            pts_spec.append(("Width", f"{f:.6g}*Height" if f > 0 else 0.0))
        for i in range(8):
            f = 1.0 - i / 8.0
            pts_spec.append((f"{f:.6g}*Width", "Height"))
        for i in range(8):
            f = 1.0 - i / 8.0
            pts_spec.append((0.0, f"{f:.6g}*Height"))

        anchor = (10.0, 10.0)
        orig_h = builder.add_param_polyline(pts_spec, ox=30.0, oy=30.0, scale=1.0, anchor=anchor, closed=True)
        # Ensure chunk_long_polylines handles existing DXF selection groups cleanly.
        grp_line = builder.msp.add_line((0.0, 0.0), (5.0, 0.0), dxfattribs={"layer": "PARAM_DIM"})
        builder.doc.groups.new("GB_DIM_TEST").set_data([grp_line])
        builder.metadata.setdefault("geometry_targets", {})[orig_h] = {"view": "P1_Section1"}
        coverage = {
            "discovered": [{"kind": "section", "view": "P1_Section1", "handles": [orig_h], "angles": {}}],
            "bound": [],
            "angleModels": [],
            "boreModels": [],
        }

        chunk_long_polylines(builder, coverage, max_verts=14)
        chunks = coverage["discovered"][0]["handles"]
        assert len(chunks) == 3, f"Expected 3 chunks for 32-vertex closed polyline, got {chunks}"
        assert all(h in builder.metadata["geometry_targets"] for h in chunks)
        assert orig_h not in builder.metadata["geometry_targets"]

        out_dwg, out_dxf, log = builder.build(tmp_dir, "chunked")
        assert "PARAMBUILD_OK" in log, log

        mut_dwg = tmp_dir / "mut.dwg"
        mut_dxf = tmp_dir / "mut.dxf"
        mlog = cold_reload_mutate(out_dwg, {"Width": 52.0, "Height": 26.0}, mut_dwg, mut_dxf)
        assert "PARAMSYNC_OK" in mlog, mlog

        doc_mut = read_dxf_fast(mut_dxf)
        all_pts = [pt for h in chunks for pt in doc_mut.entitydb[h].get_points("xy")]
        xs = [p[0] for p in all_pts]
        ys = [p[1] for p in all_pts]
        assert abs((max(xs) - min(xs)) - 52.0) < 0.002, (min(xs), max(xs))
        assert abs((max(ys) - min(ys)) - 26.0) < 0.002, (min(ys), max(ys))


if __name__ == "__main__":
    test_exact_scale_snapping()
    test_stacked_zero_deviation_recovery()
    test_outside_arrow_angular_dimension()
    test_strip_assoc_objects_pair_safe()
    test_chunk_long_polylines_end_to_end()
    print("ALL GENERALIZED ENHANCEMENT TESTS PASSED")
