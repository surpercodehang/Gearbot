import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Projects } from '../src/projects.mjs';
import { enabledSkills, selectRoute, toolsForSkills } from '../src/skill-routing.mjs';
import { engineeringTools } from '../src/engineering-tools.mjs';
import { cadToolForTurn, pdfDwgTool } from '../src/pdf-dwg.mjs';
import { mastaShaftTool } from '../src/masta-model.mjs';

test('explicit intents override the default in both directions, and direct conversion and attachment-only stay deterministic',async()=>{
  const args={projectType:'masta',text:'本轮任务',history:[],classify:async()=>'dwg'};
  assert.equal((await selectRoute(args)).route,'dwg');
  assert.equal((await selectRoute({...args,projectType:'dwg',classify:async()=>'masta'})).route,'masta');
  for(const type of ['dwg','masta','auto']){
    assert.equal((await selectRoute({...args,projectType:type,classify:async()=>'project'})).route,type==='auto'?'general':type);
    assert.equal((await selectRoute({...args,projectType:type,classify:async()=>'general'})).route,'general');
    const unreachable=()=>assert.fail('unexpected classifier invocation');
    assert.equal((await selectRoute({...args,projectType:type,text:'',classify:unreachable})).route,'general');
    assert.equal((await selectRoute({...args,projectType:type,cadMode:'both',classify:unreachable})).route,'dwg');
  }
});

test('only the matching skill and tools are exposed, including mixed requests',()=>{
  assert.deepEqual(Object.keys(cadToolForTurn(false).inputSchema.properties),['path','mode','recipe','genericOnly']);
  assert.ok(cadToolForTurn(true).inputSchema.properties.region);
  for(const route of ['general','dwg','masta','both']){
    const skills=enabledSkills(route);
    const names=toolsForSkills(skills,engineeringTools,[mastaShaftTool],pdfDwgTool).map(t=>t.name);
    for(const name of ['read_masta_adapter','read_skill_reference','lookup_masta_api','build_masta_shaft'])
      assert.equal(names.includes(name),['masta','both'].includes(route));
    for(const name of ['inspect_cad_pdf','read_cad_recipe_guide','convert_pdf_to_dwg'])
      assert.equal(names.includes(name),['dwg','both'].includes(route));
    assert.ok(names.includes('read_project_file'));
  }
});

test('a pre-upgrade completed task can be resumed within its original chat',async()=>{
  const history=[{role:'user',text:'按图建立轴模型',turnState:'done'}];
  const classify=async text=>text==='继续'?'continue':'masta';
  assert.deepEqual(await selectRoute({text:'继续',history,projectType:'dwg',classify}),
    {route:'masta',reason:'legacy-continuation'});
});

test('looking up the previous deliverable keeps its route while an explicit new task still wins',async()=>{
  const args={history:[{role:'user',text:'转图',turnState:'done',skillRoute:'dwg'}],projectType:'masta'};
  const text='告诉我刚才交付的两个文件名。';
  assert.equal((await selectRoute({...args,text,classify:async()=>'general'})).route,'dwg');
  assert.equal((await selectRoute({...args,text:text+'然后建立 MASTA 模型。',classify:async()=>'masta'})).route,'masta');
});

test('saved project defaults and completed chat routes survive restart without leaking across projects or sibling chats',async t=>{
  const root=await mkdtemp(join(tmpdir(),'gearbot-routing-'));
  let p=new Projects(root);
  t.after(async()=>{p.db.close();await rm(root,{recursive:true,force:true});});
  const a=await p.create('同名','masta'), b=await p.create('同名','dwg');
  p.db.prepare('INSERT INTO projects VALUES (?,?,?)').run('legacy','MASTA 项目',Date.now());
  assert.equal(p.get('legacy').type,'auto');
  const first=p.createChat(a.id),other=p.createChat(b.id),sibling=p.createChat(a.id);
  function record(chat,route,outcome){
    const row=p.addEntry(chat.id,'user','处理同一张图',['图纸.pdf']);
    p.db.prepare('UPDATE messages SET turn_state=?,skill_route=? WHERE id=?').run(outcome,route,row);
  }
  record(first,'dwg','done');record(other,'masta','done');record(first,'masta','stopped');
  p.setType(b.id,'auto');
  p.db.close();p=new Projects(root);
  assert.equal(p.get(a.id).type,'masta');
  assert.equal(p.get(b.id).type,'auto');
  assert.equal(p.chat(b.id,first.id),undefined);
  for(const [chat,route] of [[first,'dwg'],[other,'masta'],[sibling,'general']]){
    const result=await selectRoute({text:'继续',projectType:'masta',history:p.messages(chat.id),classify:async()=>'continue'});
    assert.equal(result.route,route);
  }
});
