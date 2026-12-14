"""Check per-loop retirement of imported solid arrow fills in a saved DXF."""
from pathlib import Path
import sys
import json
from tempfile import TemporaryDirectory

import ezdxf
from ezdxf.math import Vec2

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/pdf_dwg'))
from arrow_fills import replace_arrow_fills


def run(folder):
    doc=ezdxf.new('R2018')
    space=doc.modelspace()
    layer='PDF2_Fills'
    doc.layers.add(layer)
    a=((0,0),(2,.35),(2,-.35))
    b=((9,4),(8,2.5),(7.6,2.8))
    c=((14,1),(12.5,1.4),(12.5,.6))
    d=((20,1),(18,1.4),(18,.6))
    box=((11,0),(15,0),(15,3),(11,3))

    def hatch(loops,source_layer=layer):
        entity=space.add_hatch(dxfattribs={'layer':source_layer})
        for vertices in loops:
            entity.paths.add_polyline_path(vertices,is_closed=True)
        return entity

    partial=hatch([c,b,a])
    complete=hatch([b])
    nested=hatch([c,box])
    material=hatch([a],'0')
    ambiguous=hatch([d])
    def witnessed(handle,*loops):
        return {'handle':handle},[tuple(Vec2(p) for p in reversed(loop)) for loop in loops]
    claims=[witnessed('DD',a,b,c),witnessed('DE',d),witnessed('DF',d)]
    rows=[entry[0] for entry in claims]
    # 'c' is independently owned in the first hatch. It must survive when
    # nested inside another solid, even though all of its corners match.
    unknown=((26,3),(24,3.3),(24,2.7))
    partial.paths.add_polyline_path(unknown,is_closed=True)
    full_handle=complete.dxf.handle
    assert replace_arrow_fills(space,claims)==4
    assert json.loads(json.dumps(rows))==rows
    assert len(rows[0]['replacedArrowFills'])==4
    assert len(partial.paths)==1 and not complete.is_alive
    assert [len(entity.paths) for entity in (nested,material,ambiguous)]==[2,1,1]
    assert replace_arrow_fills(space,claims)==0
    path=folder/'arrow-loops.dxf'
    doc.saveas(path)
    saved=ezdxf.readfile(path)
    assert full_handle not in saved.entitydb
    last=saved.entitydb[partial.dxf.handle].paths[0]
    assert [tuple(p[:2]) for p in last.vertices]==list(unknown)


if __name__=='__main__':
    with TemporaryDirectory(prefix='gearbot-arrow-fills-') as temp:
        run(Path(temp))
    print('PDF arrow fill ownership and DXF reload passed')
