"""Edit the witnessed one-sided bounds and independently dimensioned parallel sections."""
from contextlib import chdir
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory

import ezdxf
import pymupdf

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/pdf_dwg'))
from automatic_dimensions import parse_label
from convert import main
from engine.param_builder import cold_reload_mutate


def make_pdf(path):
    draw=runpy.run_path(str(Path(__file__).with_name('unseen-native-dimensions.py')))
    xy,k=draw['xy'],draw['K']
    with pymupdf.open() as doc:
        page=doc.new_page(width=200*k,height=draw['HEIGHT']*k)
        for left,right,word in [(18,45,'27.0 Min'),(76,107,'MAX. 31.0'),(137,166,'28.0 MIN')]:
            page.draw_rect(pymupdf.Rect(xy(left,45),xy(right,27)),width=.38*k)
            draw['horizontal'](page,left,right,61,45,45,word)
        page=doc.new_page(width=200*k,height=draw['HEIGHT']*k)
        for left,right in [(18,45),(76,111)]:
            page.draw_rect(pymupdf.Rect(xy(left,45),xy(right,27)),width=.38*k)
            draw['vertical'](page,27,45,right+8,right,'Ø18.0±0.1')
        doc.save(path)


def run(folder):
    for text in ('min. Ø32.5','Ø32.5MAX','31,5 Min.'):
        assert parse_label(text,(0,0,12,2),[]).limit_word
    assert parse_label('MAX FORCE 30',(0,0,12,2),[]) is None
    make_pdf(folder/'input.pdf')
    (folder/'options.json').write_text(json.dumps(dict(name='witnesses.pdf',mode='both')),encoding='utf-8')
    with chdir(folder):
        main()
    report=json.loads((folder/'result.json').read_text(encoding='utf-8'))
    result=report['parametric']
    bounds=[r for r in result['coverage']['sourceCallouts'] if r.get('singleLimit')]
    assert {r['singleLimit'] for r in bounds}=={'MIN','MAX'} and len(bounds)==2,bounds
    pending=[r for r in result['coverage']['dimensionReview'] if r.get('sourceText')=='28.0 MIN']
    assert len(pending)==1 and pending[0]['reason']=='unmatchedValue' and pending[0]['status']=='pending',pending
    diameters=[r for r in result['coverage']['sourceCallouts'] if r.get('deviations')]
    assert len(diameters)==2 and len({r['directControl'] for r in diameters})==2,diameters
    diameter_edits=[r['deviations'][0] for r in sorted(diameters,key=lambda r:r['box'][0])]
    dwg=folder/'delivery'/'witnesses-参数化.dwg'
    p2=report['pages'][1]['x']
    for index,(name,value) in enumerate([(r['directControl'],r['before']['value']+1.5) for r in bounds]+
                                        [(key,18.75) for key in diameter_edits]):
        path=folder/'trial.dxf'
        cold_reload_mutate(dwg,{name:value},path.with_suffix('.dwg'),path,run_paramsync=False,load_live_sync=True)
        doc=ezdxf.readfile(path)
        if index<2:
            row=bounds[index]
            dim=doc.entitydb[row['handle']]
            assert 'ACAD_DIMASSOC' in dim.get_extension_dict() and abs(dim.get_measurement()-value)<.002
            text=dim.get_geometry_block().query('MTEXT').first.plain_text()
            assert text==('28.5 Min' if row['singleLimit']=='MIN' else 'MAX. 32.5'),text
        spans={1:[],2:[]}
        for ent in doc.modelspace().query('LWPOLYLINE[layer=="PARAM_OUTLINE"]'):
            xs,ys=zip(*ent.get_points('xy'))
            page=1 if min(xs)<p2 else 2
            spans[page].append((min(xs),max(xs)-min(xs),max(ys)-min(ys)))
        base=[27,31,29]
        if index<2:
            base[0 if bounds[index]['singleLimit']=='MIN' else 1]=value
        assert [round(w,3) for _,w,_ in sorted(spans[1])]==base,spans
        assert [round(h,3) for _,_,h in sorted(spans[2])]==[18.75 if index==i+2 else 18 for i in range(2)],spans
    return result['coverageStats']['fullSheetReview']


if __name__=='__main__':
    with TemporaryDirectory(prefix='gearbot-limit-witnesses-') as tmp:
        print(json.dumps(run(Path(tmp)),ensure_ascii=False))
