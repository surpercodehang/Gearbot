"""A region-calibrated or recipe-based conversion must also inventory the rest of the sheet."""
from contextlib import chdir
import hashlib
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pymupdf

source = Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).resolve().parents[1]/'src/pdf_dwg'
sys.path.insert(0,str(source))
from convert import main
from dimension_review import match_recipe_readouts, write_dimension_review
from source_callouts import mark_reference_readouts


def make_drawing(folder):
    draw=runpy.run_path(str(Path(__file__).with_name('unseen-native-dimensions.py')))
    xy,k=draw['xy'],draw['K']
    with pymupdf.open() as pdf:
        page=pdf.new_page(width=180*k,height=draw['HEIGHT']*k)
        page.draw_rect(pymupdf.Rect(xy(25,44),xy(71,30)),width=.38*k)
        draw['horizontal'](page,25,71,61,44,44,'46.0')
        page.insert_text(xy(105,50),'R3.75',fontsize=2*k)
        pdf.save(folder/'input.pdf')


def check(folder, full_recipe):
    make_drawing(folder)
    digest=hashlib.sha256((folder/'input.pdf').read_bytes()).hexdigest()
    recipe=dict(source_sha256=digest)
    if full_recipe:
        recipe.update(project=dict(anchor=[10,10]),coverage_mode='recipe_only',
            views=dict(front=dict(ox=25,oy=30,scale=1)),params=[dict(name='Width',value=46)],
            polylines=[dict(view='front',points=[[0,0],['Width',0],['Width',14],[0,14]])],
            clean=dict(erase_boxes=[[24.9,29.9,71.1,44.1]]),
            verify=dict(mutations=dict(Width=47),geometry_audit=dict(view='front',bbox_local=[-.1,-.1,46.1,14.1])))
    else:
        recipe.update(geometry_regions_only=True,outline_regions=[dict(name='Profile',page=1,box=[24,29,72,45])])
    (folder/'recipe.json').write_text(json.dumps(recipe),encoding='utf-8')
    (folder/'options.json').write_text(json.dumps(dict(name='bracket.pdf',mode='both',recipe=str(folder/'recipe.json'))))
    with chdir(folder):
        main()
    data=json.loads((folder/'result.json').read_text('utf-8'))
    assert 'parametric' in data,data.get('parameterError')
    result=data['parametric']
    review=result['coverage'].get('dimensionReview',[])
    print('fullRecipe',full_recipe,'coverage',result['coverageStats'].get('fullSheetReview'),flush=True)
    assert any(r.get('sourceText')=='46.0' for r in review), review
    assert any(r.get('sourceText')=='R3.75' and r['status']=='pending' for r in review),review
    assert result['coverageStats']['fullSheetReview']['pending']>=1
    assert (folder/'delivery'/'整图尺寸核对.csv').is_file()


def check_generic_only(folder):
    make_drawing(folder)
    (folder/'options.json').write_text(json.dumps(dict(name='bracket.pdf',mode='both',genericOnly=True)))
    # Even this file's SHA must not be looked up. An absent recipe root also
    # detects attempts to load the legacy fallback profile directly from YAML.
    with (chdir(folder),patch('convert.ROOT',folder/'absent-recipes'),
          patch('convert.region_catalog',side_effect=AssertionError('region lookup')) as regions,
          patch('convert.verified_recipe',side_effect=AssertionError('recipe lookup')) as recipes):
        main()
    regions.assert_not_called()
    recipes.assert_not_called()
    report=json.loads((folder/'result.json').read_text('utf-8'))
    assert report['genericOnly'] and 'parametric' in report, report.get('parameterError')
    result=report['parametric']
    stats=result['coverageStats']
    assert stats['automaticDiscovery'] and not stats.get('fallbackReason'),stats
    assert stats['verifiedWholeDimensions']==1 and result['changedGeometry']>0,stats
    assert stats['fullSheetReview']['linked']==1 and stats['fullSheetReview']['pending']==1,stats
    emitted,=(folder/'delivery').glob('*-参数化.dwg')
    with emitted.open('rb') as dwg:
        assert dwg.read(6)==b'AC1032'


def check_source_occurrences(folder):
    pages=[dict(page=i+1,x=200*i,widthMm=120,heightMm=90) for i in range(2)]
    review=[dict(page=1,kind='linear',axis=0,paperSpanMm=12,pointMm=[35,50],status='pending',
                 reason='unreadReadout'),
            dict(page=2,kind='radius',sourceText='R3.5',pointMm=[20,40],labelBoxMm=[18,39,22,41],
                 status='pending',reason='sourceLabelOnly')]
    def occurrence(handle,glyphs,box,value='12',changed='12.5',count=1):
        return dict(handle=handle,parameter='Width',view='front',sourceGlyphHandles=glyphs,
                    box=box,scale=1,viewGeometryTargets=count,
                    before=dict(text=value,value=12),after=dict(text=changed))
    callouts=[
        occurrence('AA',['11'],[7,49,10,51]),
        occurrence('AB',['12'],[218,39,222,41],'R3.5','R3.8',0),
        occurrence('AC',['13'],[34,26,41,28],'12','13'),
        occurrence('AD',['14'],[34,75,41,77],'12','12'),
        occurrence('AE',['15'],[8,60,10,61]),
        occurrence('AF',['15'],[8,60,10,61]),
        occurrence('B0',[],[70,60,72,61]),
        occurrence('B1',['16'],[410,30,412,32]),
    ]
    callouts[0]['sourceWitness']=dict(axis=0,paperSpanMm=12,midMm=[35,50])
    # A global geometry count for Width must not vouch for another view.
    del callouts[2]['viewGeometryTargets']
    match_recipe_readouts(review,pages,{},[],callouts,[])
    report=write_dimension_review(folder/'review.csv',pages,review,callouts,[dict(name='Width',geometryTargets=98)])
    assert len(review)==5 and report['linked']==1 and report['pending']==4,review
    rows={r.get('dimensionHandle'):r for r in review}
    assert rows['AA']['pointMm']==[35,50] and rows['AA']['sourceText']=='12'
    assert rows['AB']['page']==2 and rows['AB']['pointMm']==[20,40] and rows['AB']['reason']=='guideOnly'
    assert rows['AC']['reason']=='guideOnly' and rows['AD']['reason']=='unchangedReadout'
    assert rows[None]['candidateHandles']==['AE','AF'] and rows[None]['reason']=='ambiguousRecipeOwner'
    # Same glyphs already found by a generic recognizer must stay one ambiguous occurrence.
    row=dict(page=1,kind='linear',pointMm=[9,60.5],sourceText='12',status='pending',reason='sourceLabelOnly')
    review=[row]
    match_recipe_readouts(review,pages,{},[(row,{'15'})],callouts[4:6],[])
    assert len(review)==1 and row['candidateHandles']==['AE','AF'] and 'dimensionHandle' not in row
    review=[]
    match_recipe_readouts(review,pages,dict(page=2,region=[10,30,25,45]),[],callouts,[])
    assert len(review)==1 and review[0]['page']==2 and review[0]['dimensionHandle']=='AB'
    split=[occurrence('C1',['21'],[10,20,13,21]),occurrence('C2',['22'],[10,19,13,20]),
           occurrence('C3',['23'],[20,25,22,26]),occurrence('C4',['24'],[60,40,63,41])]
    for row,name in zip(split,['OutsideHi','OutsideLo','Bore','OutsideLo'],strict=True):
        row['parameter']=name
    specs=[dict(text=t) for t in ('(%%c <>','<>)','%%c (<>)','<>)')]
    mark_reference_readouts(split,specs,[dict(max_var='OutsideHi',min_var='OutsideLo')])
    assert [r.get('referenceOnly',False) for r in split]==[True,True,True,False]


if __name__=='__main__':
    with TemporaryDirectory(prefix='gearbot-source-occurrences-') as directory:
        check_source_occurrences(Path(directory))
    for full_recipe in (False,True):
        with TemporaryDirectory(prefix='gearbot-recipe-inventory-') as directory:
            check(Path(directory),full_recipe)
    with TemporaryDirectory(prefix='gearbot-generic-only-') as directory:
        check_generic_only(Path(directory))
