import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, readdir, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { createInterface } from 'node:readline';
import { Readable } from 'node:stream';
import { fileURLToPath } from 'node:url';

// Opt in with the three-page input shaft drawing and a signed-in local installation.
test('one drawing crosses both project defaults and each chat retains only its own task', {
  skip:!process.env.GEARBOT_ROUTING_TEST_PDF, timeout:30*60_000,
},async t=>{
  const root=await mkdtemp(join(tmpdir(),'gearbot-skill-acceptance-'));
  const entry=process.env.GEARBOT_TEST_SERVER || fileURLToPath(new URL('../src/server.mjs',import.meta.url));
  const child=spawn(process.execPath,[entry],{windowsHide:true,stdio:['ignore','pipe','inherit'],env:{...process.env,GEARBOT_DATA_DIR:root}});
  const exited=once(child,'exit');
  t.after(async()=>{child.kill();await exited;if(!process.env.GEARBOT_KEEP_ACCEPTANCE)await rm(root,{recursive:true,force:true,maxRetries:4});});
  t.diagnostic('验收目录 '+root);
  const stdout=createInterface({input:child.stdout});
  const [base]=await Promise.race([once(stdout,'line'),exited.then(()=>{throw Error('GearBot exited');})]);
  stdout.close();
  const origin=new URL(base).origin;
  async function post(path,body,headers={}){
    const r=await fetch(new URL(path,base),{method:'POST',headers:{origin,...headers},body});
    assert.ok(r.ok,path+' '+r.status);
    return r;
  }
  assert.equal((await (await post('connect')).json()).state,'ready');
  const bytes=await readFile(process.env.GEARBOT_ROUTING_TEST_PDF),name=basename(process.env.GEARBOT_ROUTING_TEST_PDF);
  const hash=createHash('sha256').update(bytes).digest('hex');
  async function project(type){
    const {project}=await (await post('projects/create','技能验收 '+type,{'x-gearbot-project-type':type})).json();
    const path='projects/'+project.id;
    const {chat}=await (await post(path+'/chats',undefined,{'x-gearbot-action':'create'})).json();
    await post(path+'/files',bytes,{'x-gearbot-file':encodeURIComponent(name)});
    const disk=join(root,'projects',project.id);
    assert.equal(createHash('sha256').update(await readFile(join(disk,'资料',name))).digest('hex'),hash);
    return {project,path,chat:chat.id,disk};
  }
  async function turn(p,text,attached,expect){
    const folder=join(p.disk,'工作记录');
    const before=new Set(await readdir(folder).catch(()=>[]));
    const response=await post(p.path+'/chats/'+p.chat+'/turn',JSON.stringify({text,attachments:attached?[name]:[]}),{'content-type':'application/json'});
    let state,files=[];
    for await(const line of createInterface({input:Readable.fromWeb(response.body)})){
      const event=JSON.parse(line);
      if(event.notice || event.step)console.log(expect,event.notice||event.step.text);
      if(event.state)state=event.state;
      if(event.deliverables)files=event.deliverables;
    }
    const [run]=(await readdir(folder)).filter(f=>!before.has(f));
    const config=JSON.parse(await readFile(join(folder,run,'运行配置.json'),'utf8'));
    const audit=(await readFile(join(folder,run,'工具执行.jsonl'),'utf8')).trim().split('\n').map(JSON.parse);
    assert.equal(state,'done',JSON.stringify(audit.at(-1)));
    assert.equal(config.route,expect);
    assert.equal(config.projectId,p.project.id);
    assert.equal(config.chatId,p.chat);
    assert.equal(config.projectType,p.project.type);
    assert.deepEqual(config.skills,expect==='dwg'?['pdf-to-dwg']:expect==='masta'?['masta-drivetrain-modeling']:[]);
    assert.equal(config.tools.includes('convert_pdf_to_dwg'),expect==='dwg');
    assert.equal(config.tools.includes('run_masta_assembly'),expect==='masta');
    return {files,audit,config};
  }
  const a=await project('masta'),b=await project('dwg');
  const drawing=await turn(a,'将这份 PDF 转成可编辑二维 DWG 和尺寸驱动的参数化 DWG，交付两个文件。',true,'dwg');
  const conversion=drawing.audit.find(e=>e.event==='toolResult' && e.tool==='convert_pdf_to_dwg').result;
  assert.equal(conversion.sha256,hash);
  assert.ok(conversion.parameterCount>0 && conversion.changedGeometry>0);
  if(hash==='f7e708e394a7728ce9b1b4286f6d3a938dcd7c0e52ecbc91d87a11a3c647fc4b'){
    assert.ok(conversion.parameters.includes('D_Bearing') && conversion.parameters.includes('L_Total'),'whole-sheet request must preserve the known cross-view recipe');
  }
  assert.equal(conversion.pageCount,3);
  const dwgs=drawing.files.filter(f=>f.path.endsWith('.dwg'));
  assert.equal(dwgs.length,2);
  for(const file of dwgs)assert.equal((await readFile(join(a.disk,file.path))).subarray(0,6).toString(),'AC1032');
  console.log('DWG',JSON.stringify({hash,pages:conversion.pageCount,objects:conversion.objects,parameters:conversion.parameterCount,changes:conversion.changedGeometry,files:dwgs.map(f=>join(a.disk,f.path))}));
  const modeling=await turn(b,'按这份 PDF 在 MASTA 建一个可打开的轴颈简化模型。本次只验收轴承配合段的外径，按图纸上下限中值建一段圆柱，截取长度约定为 10 mm，内孔在这个试件里简化为 0。只交付这个局部几何试件及复载核对记录，无需重建其余零件特征或计算工况。请直接生成模型并核对轴段长度和直径。',true,'masta');
  const built=modeling.audit.find(e=>e.event==='toolResult' && ['build_masta_shaft','run_masta_assembly'].includes(e.tool) && e.result.state==='verified');
  assert.ok(built,'native verification required');
  assert.ok(built.result.sourceSha256===hash || built.result.inputs?.some(input=>input.path==='资料/'+name && input.sha256===hash));
  const model=modeling.files.find(f=>f.path.endsWith('.masta'));
  assert.ok(model && (await stat(join(b.disk,model.path))).size>0);
  assert.equal(createHash('sha256').update(await readFile(join(b.disk,model.path))).digest('hex'),built.result.modelSha256);
  console.log('MASTA',JSON.stringify({tool:built.tool,model:join(b.disk,model.path),record:join(b.disk,built.result.record)}));
  const resumed=await turn(a,'继续刚才那个任务，告诉我刚才交付的两个文件名。',false,'dwg');
  assert.equal(resumed.audit.some(e=>e.tool==='run_masta_assembly'),false);
  const messages=(await (await post(a.path+'/chats/'+a.chat+'/messages')).json()).messages;
  const answer=messages.findLast(e=>e.role==='assistant').text;
  for(const file of dwgs)assert.ok(answer.includes(basename(file.path)) || resumed.files.some(f=>f.path===file.path));
  assert.ok(!(await readdir(a.disk)).some(f=>f.startsWith('MASTA-')));
  assert.ok(!(await readdir(b.disk)).some(f=>f.startsWith('CAD-')));
  const wrong=await fetch(new URL(a.path+'/chats/'+b.chat+'/messages',base),{method:'POST',headers:{origin}});
  assert.equal(wrong.status,404);
});
