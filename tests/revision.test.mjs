import test from 'node:test';
import assert from 'node:assert/strict';
import {planRevision} from '../src/model-revision.mjs';
const segment=(start,end)=>({start,end,odStart:.03,odEnd:.03,idStart:0,idEnd:0});
const shaft={kind:'shaft',name:'Input',id:'Input',position:[0,0,0],z:[0,0,1],sections:[segment(0,.08),segment(.08,.2)]};
const other={...shaft,id:'Output',name:'Output',position:[.09,0,0]};
const bearing={kind:'bearing',name:'B1',id:'B1',shaft:shaft.id,position:[0,0,.09],bore:.03,outer:.062,width:.016,catalogue:'SKF',designation:'6206',elementDiameter:.009,bearingType:'DeepGrooveBallBearing'};
const scene={parts:[shaft,other,bearing],pairs:[]};
const edit={mode:'shaft',part:shaft.id,index:0,basis:'剖面 A，第 2 版',section:{start:0,end:85,odStart:30,odEnd:30,idStart:5,idEnd:5}};
test('shaft boundary changes only the adjacent station and preserves base and bearing position',()=>{
  const plan=planRevision(scene,edit);
  assert.equal(plan.op.sections[1].start,.085);assert.equal(shaft.sections[1].start,.08);
  assert(plan.checks.some(c=>c.object==='B1'&&c.field==='Position.Z'&&c.expected===.09));
  assert.throws(()=>planRevision(scene,{...edit,section:{...edit.section,idEnd:30}}),/外径/);
  assert.throws(()=>planRevision(scene,{...edit,section:{...edit.section,end:201}}),/相邻/);
});
test('bearing envelope unlock preserves bore and unrelated geometry',()=>{
  const b={mode:'bearing',part:'B1',catalogue:'SKF',designation:'6306',lockEnvelope:false,basis:'换型表'};
  const checks=planRevision(scene,b).checks.filter(c=>c.object==='B1');
  assert(checks.some(c=>c.field==='Detail.Bore'));assert(!checks.some(c=>c.field==='Detail.Width'));
  assert(planRevision(scene,{...b,lockEnvelope:true}).checks.some(c=>c.object==='B1'&&c.field==='Detail.Width'));
});
test('native two-shaft layout constrains centre distance and axial overlap',()=>{
  const g={teeth:30,widthMm:12,stationMm:100,name:'A'};
  const e={mode:'newPair',part:'Input',other:'Output',basis:'装配图',name:'Pair',moduleMm:2,helixDeg:0,pressureDeg:20,pinion:g,wheel:{...g,name:'B',teeth:60}};
  assert(planRevision(scene,e).checks.some(c=>c.target==='mesh'&&c.expected===.09));
  assert.throws(()=>planRevision(scene,{...e,moduleMm:1}),/中心距/);
  assert.throws(()=>planRevision(scene,{...e,wheel:{...e.wheel,stationMm:170}}),/重叠/);
  assert.throws(()=>planRevision(scene,{...e,basis:''}),/依据/);
});
