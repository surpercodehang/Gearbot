import test from 'node:test';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { convertPdfDwg, inspectCadPdf } from '../src/pdf-dwg.mjs';
import { runtimeDependencies } from '../src/engine-settings.mjs';
import { engineeringCall } from '../src/engineering-tools.mjs';

for(const scriptName of ['dwg-target-roles','dwg-reference-readouts','native-tolerance-trials','dwg-hatch-associations',
  'dwg-recipe-sheet-review','dwg-callout-ledger','dwg-limit-witnesses','dwg-arrow-fills','dwg-generalized-enhancements']){
  test(scriptName,{skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:180000},async()=>{
    const {python}=await runtimeDependencies();
    const script=fileURLToPath(new URL('./'+scriptName+'.py',import.meta.url));
    await promisify(execFile)(python,['-I','-B','-X','utf8',script],{windowsHide:true,timeout:170000});
  });
}

test('DWG knowledge resolves the review guide and paginates its synthetic examples',async()=>{
  const read=async args=>JSON.parse((await engineeringCall('read_cad_recipe_guide',args,{})).text);
  const general=await read({topic:'general'});
  for(const term of ['6 阶段纯通用流水线','DIMBREAK','Kasa','HATCH','GearBotDimensionLive.dll']){
    assert.ok(general.text.includes(term));
  }
  const guide=await read({topic:'handover'});
  for(const term of ['工程图识别与复核','source_view','max_rev_p95_sheet_mm','尺寸界线']){
    assert.ok(guide.text.includes(term));
  }
  for(const example of ['flange','input-shaft','rotor-shaft','link-shaft','housing']){
    const first=await read({topic:'handover',example});
    assert.match(first.text,/^# GearBot DWG 合成示例/);
    let recipe=first.text;
    while(recipe.length<first.totalCharacters){
      const next=await read({topic:'handover',example,offset:recipe.length});
      assert.ok(next.text.length>0);
      assert.equal(first.totalCharacters,next.totalCharacters);
      recipe+=next.text;
    }
    assert.equal(recipe.length,first.totalCharacters);
    assert.doesNotMatch(recipe,/[A-Za-z]:[\\/]|raw_dxf\s*:/);
    assert.deepEqual(await read({topic:'handover',example,offset:recipe.length}),{
      text:'',totalCharacters:recipe.length,
    });
  }
  await assert.rejects(read({topic:'handover',example:'../../server.mjs'}),/未知 DWG/);
});

test('recipe keeps mirrored walls, bore centres, detail rings and angle text correct after reopening', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:180000,
},async()=>{
  const {python}=await runtimeDependencies();
  const script=fileURLToPath(new URL('./dwg-recipe-logic.py',import.meta.url));
  await promisify(execFile)(python,['-I','-B','-X','utf8',script],{windowsHide:true,timeout:170000});
});

test('PDF search text stays hidden and recipe dimensions replace visible source text', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:120000,
},async()=>{
  const {python}=await runtimeDependencies();
  const script=fileURLToPath(new URL('./dwg-readout-visibility.py',import.meta.url));
  await promisify(execFile)(python,['-I','-B','-X','utf8',script],{windowsHide:true,timeout:110000});
});

test('conversion is limited to the current project PDF and a valid selected region',async t=>{
  const cwd=await mkdtemp(join(tmpdir(),'gearbot-dwg-input-'));
  t.after(()=>rm(cwd,{recursive:true,force:true}));
  await mkdir(join(cwd,'资料'));
  await writeFile(join(cwd,'资料','plate.pdf'),'fixture');
  const ctx={cwd,signal:new AbortController().signal};
  await assert.rejects(convertPdfDwg({path:'../plate.pdf',mode:'both'},ctx),/当前项目/);
  await assert.rejects(convertPdfDwg({path:'资料/plate.pdf',mode:'both',region:[9,1,3,2]},ctx),/有效的视图区域/);
});

test('unregistered vector drawings rebuild their actual printed dimensions as selectable native objects', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:200000,
},async t=>{
  const cwd=await mkdtemp(join(tmpdir(),'gearbot-native-dimensions-'));
  t.after(()=>rm(cwd,{recursive:true,force:true,maxRetries:4}));
  await mkdir(join(cwd,'资料'));
  const name='未登记的线性尺寸.pdf';
  const {python}=await runtimeDependencies();
  const script=fileURLToPath(new URL('./unseen-native-dimensions.py',import.meta.url));
  await promisify(execFile)(python,['-I','-B','-X','utf8',script,'make',join(cwd,'资料',name)],{windowsHide:true});
  const result=await convertPdfDwg({path:'资料/'+name,mode:'both'},{cwd,signal:AbortSignal.timeout(165000)});
  assert.equal(result.state,'partial',result.parameterError||result.coverageWarning);
  assert.equal(result.coverageStats.verifiedWholeDimensions,6,JSON.stringify(result.coverageStats.dimensionRecognition));
  assert.equal(result.coverageStats.designParameterScope.designDimensions,6);
  assert.equal(result.coverageStats.visibleNativeParameters,9);
  assert.ok(result.coverageStats.designParameterScope.foldedAuxiliaryParameters>0);
  assert.ok(result.coverageStats.designParameterScope.fixedContourObjects>0);
  await promisify(execFile)(python,['-I','-B','-X','utf8',script,'verify',
    join(cwd,result.files.find(file=>file.endsWith('转换记录.json')))],{windowsHide:true,timeout:65000});
});

test('an unseen chamfer detail binds both included angles, shoulder and diameter to native geometry', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:170000,
},async t=>{
  const cwd=await mkdtemp(join(tmpdir(),'gearbot-angle-dimensions-'));
  t.after(()=>rm(cwd,{recursive:true,force:true,maxRetries:4}));
  await mkdir(join(cwd,'资料'));
  const name='new-chamfer-detail.pdf';
  const {python}=await runtimeDependencies();
  const script=fileURLToPath(new URL('./unseen-angle-dimensions.py',import.meta.url));
  const run=(action,path)=>promisify(execFile)(python,['-I','-B','-X','utf8',script,action,path],{
    windowsHide:true,timeout:100000,
  });
  await run('make',join(cwd,'资料',name));
  const result=await convertPdfDwg({path:'资料/'+name,mode:'both'},{cwd,signal:AbortSignal.timeout(90000)});
  assert.equal(result.coverageStats?.verifiedWholeDimensions,4,result.parameterError||result.coverageWarning);
  assert.equal(result.coverageStats?.dimensionRecognition.angularDimensions,2);
  await run('verify',join(cwd,result.files.find(file=>file.endsWith('转换记录.json'))));
});

test('a new two-page PDF keeps hundreds of editable dimensions and indexes the last feature', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:400000,
},async t=>{
  const cwd=await mkdtemp(join(tmpdir(),'gearbot-dwg-many-'));
  t.after(()=>rm(cwd,{recursive:true,force:true,maxRetries:4}));
  await mkdir(join(cwd,'资料'));
  const {python}=await runtimeDependencies();
  const fixture=[
    'import pymupdf as pdf, sys','doc=pdf.open()',
    'for _ in range(2):',' page=doc.new_page(width=600,height=400)',
    ' for i in range(60):','  x,y=15+55*(i%10),15+50*(i//10)',
    '  page.draw_rect((x,y,x+25,y+22),width=1)',
    ' p=[(40,360),(55,360),(55,345),(72,345),(72,328),(90,328)]',
    ' page.draw_polyline(p,width=1)','doc.save(sys.argv[1])',
  ].join('\n');
  const name='多页新版图.pdf';
  await promisify(execFile)(python,['-I','-c',fixture,join(cwd,'资料',name)],{windowsHide:true});
  const result=await convertPdfDwg({path:'资料/'+name,mode:'both'},{cwd,signal:AbortSignal.timeout(385000)});
  assert.equal(result.state,'verified',result.parameterError);
  assert.equal(result.changedGeometry,122);
  assert.ok(result.parameterCount>240);
  assert.equal(result.coverageStats.directlyEditableDesign,result.parameterCount);
  assert.equal(result.coverageStats.trialEdits,result.parameterCount);
  assert.equal(result.parameters.length,60);
  const csv=await readFile(join(cwd,result.parameterIndex),'utf8');
  const report=JSON.parse(await readFile(join(cwd,result.files.find(f=>f.endsWith('.json'))),'utf8'));
  const rows=report.parametric.parameterTable;
  assert.ok(rows.at(-1).pages.includes(2) && rows.at(-1).geometryTargets>0);
  assert.ok(csv.includes(rows.at(-1).name));
  assert.ok(rows.some(r=>r.role==='纸面台阶位置' && r.geometryTargets));
  assert.ok(result.maxBindingErrorMm<.005);
});

test('an unseen vector PDF produces downloadable DWGs with measured dimensional changes', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:180000,
},async t=>{
  const cwd=await mkdtemp(join(tmpdir(),'gearbot-dwg-live-'));
  t.after(()=>rm(cwd,{recursive:true,force:true,maxRetries:4}));
  await mkdir(join(cwd,'资料'));
  const {python}=await runtimeDependencies();
  const makeFixture=[
    'import pymupdf as pdf, sys','doc=pdf.open()','page=doc.new_page(width=400,height=260)',
    'page.draw_rect((45,53,269,188),width=1.4)','page.draw_circle((113,98),19,width=1.1)',
    'page.insert_text((40,235),"TEST PLATE")','doc.save(sys.argv[1])',
  ].join('\n');
  await promisify(execFile)(python,['-I','-c',makeFixture,join(cwd,'资料','无模板板件.pdf')],{windowsHide:true});
  const result=await convertPdfDwg({path:'资料/无模板板件.pdf',mode:'both'},{cwd,signal:AbortSignal.timeout(170000)});
  assert.equal(result.state,'verified',result.parameterError);
  assert.equal(result.parameterCount,5);
  assert.equal(result.coverageStats.byEvidence['孔心至板边'],2);
  assert.equal(result.changedGeometry,2);
  for(const file of result.files.filter(f=>f.endsWith('.dwg')))
    assert.equal((await readFile(join(cwd,file))).subarray(0,6).toString(),'AC1032');
  const report=JSON.parse(await readFile(join(cwd,result.files.find(f=>f.endsWith('.json'))),'utf8'));
  assert.ok(report.parametric.maxBindingErrorMm<0.005);
  const ctx={cwd,signal:AbortSignal.timeout(140000)};
  const path='资料/无模板板件.pdf';
  const inspection=await inspectCadPdf({path},ctx);
  assert.equal(inspection.sha256,result.sha256);
  const plate=inspection.features.find(f=>f.kind==='outline');
  const bore=inspection.features.find(f=>f.kind==='circle');
  const [x,y,w,h]=plate.boundsMm;
  const [bx,by,d]=bore.boundsMm;
  const drawing={
    source_sha256:inspection.sha256,project:{anchor:[x-10,y-10]},
    views:{front:{ox:x,oy:y,scale:1}},
    params:[{name:'PlateWidth',value:w},{name:'BoreDia',value:d}],
    clean:{erase_layers:[plate.layer],erase_boxes:[[x-0.05,y-0.05,x+w+0.05,y+h+0.05]]},
    polylines:[{id:'face',view:'front',points:[[0,0],['PlateWidth',0],['PlateWidth',h],[0,h]]}],
    circles:[{id:'bore',view:'front',center:[bx+d/2-x,by+d/2-y],diameter:'BoreDia'}],
    verify:{geometry_audit:[{view:'front',layer_substr:plate.layer,bbox_local:[-.1,-.1,w+.1,h+.1],include_circles:true}],
      mutations:{PlateWidth:w+1,BoreDia:d-1}},
    part_3d:{section_view:'front',extrude:{profile_id:'face',cutout_ids:['bore'],height:7}},
  };
  await mkdir(join(cwd,'工作文件'));
  const recipe='工作文件/test.json';
  await writeFile(join(cwd,recipe),JSON.stringify(drawing));
  const solid=await convertPdfDwg({path,mode:'solid',recipe},ctx);
  assert.equal(solid.state,'verified',solid.parameterError||solid.solidError);
  assert.ok(Math.abs(solid.solid.volumeMm3-(w*h-Math.PI*(d/2)**2)*7)<0.02);
  assert.equal(solid.files.filter(f=>f.endsWith('.dwg')).length,3);
  assert.equal(solid.solid.boundsMm[5]-solid.solid.boundsMm[2],7);
});

test('new drawings can share a printed shoulder spacing across differently scaled open profiles', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:180000,
},async t=>{
  const cwd=await mkdtemp(join(tmpdir(),'gearbot-dwg-views-'));
  t.after(()=>rm(cwd,{recursive:true,force:true,maxRetries:4}));
  await mkdir(join(cwd,'资料'));await mkdir(join(cwd,'工作文件'));
  const name='未知轴肩局部.pdf',path='资料/'+name;
  const ctx={cwd,signal:AbortSignal.timeout(170000)};
  const {python}=await runtimeDependencies();
  const fixture=[
    'import pymupdf as pdf,sys','k=72/25.4','d=pdf.open();p=d.new_page(width=180*k,height=100*k)',
    'for ox,s in [(20,1),(70,3)]:',
    ' pts=[((ox+s*x)*k,(100-30-y*s)*k) for x,y in [(0,0),(0,6),(4,6),(4,11),(9,11),(9,5),(15,5)]]',
    ' p.draw_polyline(pts,width=.7)','d.save(sys.argv[1])',
  ].join('\n');
  await promisify(execFile)(python,['-I','-c',fixture,join(cwd,'资料',name)],{windowsHide:true});
  const info=await inspectCadPdf({path},ctx);
  const lineweights=[...new Set(info.layers.filter(l=>['LWPOLYLINE','LINE'].includes(l.entity)).map(l=>l.lineweight))];
  const profile_regions=[[20,1,'Front'],[70,3,'Detail']].map(([x,scale,name])=>({
    page:1,name,origin:[x,30],box:[x-1,29,x+scale*15+1,31+scale*11],scale,lineweights,
    xMarks:{FirstLand:4},xSpans:[{name:'ShoulderGap',from:4,to:9,value:5}],
  }));
  const recipe='工作文件/双视图.json';
  await writeFile(join(cwd,recipe),JSON.stringify({source_sha256:info.sha256,geometry_regions_only:true,profile_regions}));
  const result=await convertPdfDwg({path,recipe,mode:'both'},ctx);
  assert.equal(result.state,'verified',result.parameterError);
  const data=JSON.parse(await readFile(join(cwd,result.files.find(p=>p.endsWith('.json'))),'utf8'));
  const gap=data.parametric.parameterTable.filter(p=>p.name==='ShoulderGap');
  assert.equal(gap.length,1);
  assert.deepEqual(gap[0].views,['Detail','Front']);
  assert.ok(gap[0].editable && gap[0].geometryTargets>=2 && gap[0].testValue!==5);
});

test('cross-view polar angle, bevel projection, axial chain, detail scale, and bidirectional diameters propagate natively', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:240000,
},async t=>{
  const cwd=await mkdtemp(join(tmpdir(),'gearbot-cross-view-'));
  t.after(()=>rm(cwd,{recursive:true,force:true,maxRetries:4}));
  await mkdir(join(cwd,'资料'));
  const name='cross-view-propagation.pdf';
  const {python}=await runtimeDependencies();
  const script=fileURLToPath(new URL('./unseen-cross-view-propagation.py',import.meta.url));
  const run=(action,path)=>promisify(execFile)(python,['-I','-B','-X','utf8',script,action,path],{
    windowsHide:true,timeout:120000,
  });
  await run('make',join(cwd,'资料',name));
  const result=await convertPdfDwg({path:'资料/'+name,mode:'both'},{cwd,signal:AbortSignal.timeout(120000)});
  assert.ok(!result.parameterError,result.parameterError);
  assert.ok(result.linkageIndex && result.linkageSummary?.totalLinks>=10,JSON.stringify(result.linkageSummary));
  await run('verify',join(cwd,result.files.find(file=>file.endsWith('转换记录.json'))));
});

test('printed-to-fit 600-DPI vector-stroked NX sheet binds composed Ø, DIMBREAK, split leaders, 4-arc circles, and associative hatch natively', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:240000,
},async t=>{
  const cwd=await mkdtemp(join(tmpdir(),'gearbot-printed-nx-'));
  t.after(()=>rm(cwd,{recursive:true,force:true,maxRetries:4}));
  await mkdir(join(cwd,'资料'));
  const name='unseen-printed-to-fit-nx.pdf';
  const {python}=await runtimeDependencies();
  const script=fileURLToPath(new URL('./unseen-printed-to-fit-nx.py',import.meta.url));
  const run=(action,path)=>promisify(execFile)(python,['-I','-B','-X','utf8',script,action,path],{
    windowsHide:true,timeout:120000,
  });
  await run('make',join(cwd,'资料',name));
  const result=await convertPdfDwg({path:'资料/'+name,mode:'both'},{cwd,signal:AbortSignal.timeout(150000)});
  assert.ok(!result.parameterError,result.parameterError);
  assert.equal(result.generalPipeline?.mode,'general-automatic');
  assert.equal(result.generalPipeline?.zeroDrawingHardcoding,true);
  await run('verify',join(cwd,result.files.find(file=>file.endsWith('转换记录.json'))));
});
