"""A changed bound can add precision, while the other bound retains its value."""
import json
from pathlib import Path
from shutil import copyfile
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import ezdxf

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/pdf_dwg'))
from engine.param_builder import ParametricDrawingBuilder, cold_reload_mutate
from source_callouts import track_readout_precision
from tolerance_trials import inspect_readout, verify_tolerance_edits


with TemporaryDirectory(prefix='gearbot-tolerance-') as tmp:
    folder = Path(tmp)
    source = folder/'input.dxf'
    ezdxf.new('R2018').saveas(source)
    builder = ParametricDrawingBuilder(source)
    builder.add_tol_var('Spread','limits',min_val=9.9,max_val=10.1)
    builder.add_tol_var('Offset','deviation',nominal=15,es=.2,ei=-.1)
    for index,name in enumerate(('Spread','Offset')):
        scale = 2 if index==0 else .5
        frame = (30,15+20*index,scale,(20,10))
        builder.add_param_line((0,0),(name,0),*frame)
        builder.add_param_linear_dim((0,0),(name,0),(0,7),*frame,tol_param=name,
                                     dimdec=1,dimtdec=1,dimension_guide=True,
                                     nominal_deviation_prefix='' if index else None)
    reduced=builder.add_param_circle((10,10),'Spread',140,40,.05,(120,30))
    fixed=builder.add_param_line((0,0),(5,0),150,45,1,(135,30),bind=False)
    split = []
    for y,name in ((60,'Spread_Min'),(70,'Spread_Max')):
        handle = builder.add_param_linear_dim((0,0),(name,0),(0,3),30,y,1,(20,y-10),
                                              text_only=True,dimdec=1)
        track_readout_precision(builder,handle,1)
        split.append(dict(handle=handle,parameter=name,scale=1,precision=1,multiplier=1,adaptivePrecision=True))
    dwg,dxf,_ = builder.build(folder,'fresh')
    bindings = json.loads((folder/'fresh_spec.json').read_text('utf-8'))
    bindings['fixed_outline_handles']=[fixed]
    saved={}
    def save_trial(drawing,edits,out,out_dxf,**options):
        cold_reload_mutate(drawing,edits,out,out_dxf,**options)
        key=next(iter(edits.items()))
        snapshot=folder/f'copy-{len(saved)}.dxf'
        copyfile(out_dxf,snapshot)
        saved[key]=snapshot
    with patch('tolerance_trials.cold_reload_mutate', side_effect=save_trial):
        result = verify_tolerance_edits(dwg,dxf,bindings,{'sourceCallouts':split},folder)
    assert result['status']=='passed',result
    no_bindings={**bindings,'metadata':{**bindings['metadata'],'dim_tol_bindings':[]}}
    missing=verify_tolerance_edits(dwg,dxf,no_bindings,{'recipeMarks':{'Spread':{'label':'width'}}},folder)
    assert missing['status']=='partial' and missing['issues'][0]['parameter']=='Spread'
    assert len(result['trials'])==6
    for trial in result['trials']:
        assert trial['movedByRole']['part']>0
    upper, high_label, low_label = result['trials'][0]['readouts']
    assert high_label['text']=='10.12' and float(low_label['text'])==9.9
    assert '10.12' in upper['text'] and upper['lower']==9.9
    assert abs(upper['measured']-10.01)<.00001
    assert {trial['readouts'][0]['upper'] for trial in result['trials'][-2:]}=={10.1}
    # The guide and dimension still measure the correct nominal span. A stale
    # lower glyph in the anonymous block must independently fail the audit.
    reopened = ezdxf.readfile(dxf)
    item = bindings['metadata']['dim_tol_bindings'][0]
    label = reopened.entitydb[item['handle']].get_geometry_block().query('MTEXT').first
    assert '9.9' in label.dxf.text
    label.dxf.text = label.dxf.text.replace('9.9','9.8')
    try:
        inspect_readout(reopened,item,builder.env)
    except ValueError as error:
        assert '9.8' in str(error)
    else:
        raise AssertionError('A stale lower bound passed verification.')
    # Replay the genuine single-edit exports. Inject one unrelated failure in
    # each case, without changing the correctly driven geometry in the main view.
    read_native=ezdxf.readfile
    nominal=read_native(dxf)
    unrelated=bindings['metadata']['dim_tol_bindings'][1]['handle']
    active=[]
    def pick_trial(drawing,edits,*args,**kwargs):
        active[:]=list(edits.items())
    def reopened_with_fault(path):
        if path==dxf:
            return nominal
        key=active[0]
        doc=read_native(saved[key])
        if key[0]=='Spread_Max':
            dim=doc.entitydb[unrelated]
            dim.get_geometry_block().query('MTEXT').first.dxf.text='123.4'
        elif key[0]=='Spread_Min':
            # Dropping only the 1:20 view's radius change loses 0.0005 mm
            # on paper. Its main view and the native readout remain correct.
            doc.entitydb[reduced].dxf.radius=nominal.entitydb[reduced].dxf.radius
        elif key[0]=='Offset_ES':
            doc.entitydb[reduced].dxf.center+=(.06,0,0)
        elif key[0]=='Offset_EI':
            doc.entitydb[fixed].dxf.end+=(0,.07,0)
        return doc
    with patch('tolerance_trials.cold_reload_mutate', side_effect=pick_trial), \
            patch('tolerance_trials.ezdxf.readfile', side_effect=reopened_with_fault):
        corrupted=verify_tolerance_edits(dwg,dxf,bindings,{'sourceCallouts':split},folder)
    failures={next(iter(t['edits'])):t['issues'] for t in corrupted['trials'] if t['issues']}
    assert set(failures)=={'Spread_Max','Spread_Min','Offset_ES','Offset_EI'},failures
    for name,handle in [('Spread_Max',unrelated),('Spread_Min',reduced),('Offset_ES',reduced),('Offset_EI',fixed)]:
        assert any(handle in reason for reason in failures[name]),failures
    print(json.dumps(result,ensure_ascii=False))
