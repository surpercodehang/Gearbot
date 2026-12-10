"""Exercise PDF search-text visibility and native recipe readout replacement."""
from contextlib import chdir
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import ezdxf
import pymupdf
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'pdf_dwg'))
from convert import check_dwg, import_pdf, local_path, run_script
from engine.compiler import compile_spec
from engine.param_builder import cold_reload_mutate
from source_callouts import REFERENCE_LAYER
from source_readouts import search_text_commands, search_text_matches, verify_replaced_readouts, verify_search_text_log


def run(folder):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=350, height=250)
        page.insert_text((50, 55), '84.50', fontsize=9, render_mode=3)
        page.insert_text((220, 55), '84.50', fontsize=9)
        page.insert_text((74, 150), '60.00', fontsize=8)
        hidden_span, = [span for span in page.get_texttrace() if span['type'] == 3]
        for _, _, _, (l, t, r, b) in hidden_span['chars']:
            x = (l+r)/2
            page.draw_line((x, t+.2*(b-t)), (x, b-.2*(b-t)))
        page.draw_rect((48, 47, 76, 59))
        page.draw_line((76, 53), (95, 53))
        page.draw_line((34, 170), (230, 170))
        page.draw_line((34, 195), (230, 195))
        pdf.save('fixture.pdf')

    pages = import_pdf(folder/'fixture.pdf', folder)
    raw = folder/'raw.dxf'
    matches = search_text_matches(raw, pages)
    assert len(matches) == 1, matches
    search = list(matches)
    imported = ezdxf.readfile(raw).modelspace()
    notes = {e.dxf.handle for e in imported.query('MTEXT TEXT') if e.plain_text().strip() == '84.50'}
    assert len(notes) == 2 and set(search) < notes
    old_text, = [e.dxf.handle for e in imported.query('MTEXT TEXT') if e.plain_text().strip() == '60.00']
    visible_note, = notes-set(search)
    leader, = [e.dxf.handle for e in imported.query('LINE LWPOLYLINE')
               if abs((e.dxf.end.x if e.dxftype() == 'LINE' else e[-1][0])-95*25.4/72) < .02]

    cleaned = folder/'cleaned.dwg'
    log = run_script(folder/'editable.dwg', 'fixture-hide-search',
                     ['(setvar "FILEDIA" 0)', *search_text_commands(search, hide=True),
                      f'(command "_.SAVEAS" "_2018" "{local_path(cleaned)}")'])
    verify_search_text_log(log, search)
    check_dwg(cleaned, 'fixture-check-search', sum(page['objects'] for page in pages), search_text=search)

    recipe = folder/'fixture.yaml'
    recipe.write_text(yaml.safe_dump({
        'project': {'out_dir': str(folder), 'out_name': 'native', 'raw_dxf': str(raw), 'anchor': [0, 0]},
        'params': [{'name': 'Width', 'value': 60}],
        'views': {'main': {'ox': 0, 'oy': 0, 'scale': 1}},
        'lines': [{'view': 'main', 'p1': [0, 8], 'p2': ['Width', 8]}],
        'dims': [{'view': 'main', 'p1': [0, 8], 'p2': ['Width', 8], 'base': [0, 35],
                  'text_pos': [30, 36], 'dimtxt': 2.5, 'dimdec': 2},
                 {'view': 'main', 'p1': [0, 62], 'p2': [84.5, 62], 'base': [0, 69.5],
                  'text_pos': [22, 69.5], 'dimtxt': 2.5, 'dimdec': 2}],
    }), encoding='utf-8')
    built = compile_spec(recipe, lang='en', search_text=matches)
    row, outlined = built['recipe_readouts']['replaced']
    assert row['sourceHandles'] == [old_text] and len(outlined['sourceHandles']) == 6, built['recipe_readouts']
    assert search[0] in outlined['sourceHandles']
    coverage = {'pdfSearchTextHandles': search, 'recipeReadouts': built['recipe_readouts']}
    changed = folder/'changed.dxf'
    cold_reload_mutate(built['out_dwg'], {'Width': 66}, folder/'changed.dwg', changed)
    for file, expected in ((built['out_dxf'], '60.00'), (changed, '66.00')):
        drawing = ezdxf.readfile(file)
        verify_replaced_readouts(drawing, coverage)
        assert drawing.entitydb[visible_note].dxf.layer != REFERENCE_LAYER
        assert drawing.entitydb[leader].dxf.layer != REFERENCE_LAYER
        dim = drawing.entitydb[row['handle']]
        text, = [e.dxf.text for e in dim.get_geometry_block() if e.dxftype() == 'MTEXT']
        assert text == expected, text
        assert any(abs(e.dxf.end.x-float(expected)) < .001
                   for e in drawing.modelspace().query('LINE[layer=="PARAM_OUTLINE"]'))


if __name__ == '__main__':
    with TemporaryDirectory(prefix='gearbot-readout-visibility-') as tmp, chdir(tmp):
        run(Path(tmp))
