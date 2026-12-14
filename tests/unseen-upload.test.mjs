import test from 'node:test';
import assert from 'node:assert/strict';
import {spawn,execFile} from 'node:child_process';
import {once} from 'node:events';
import {createHash,randomInt} from 'node:crypto';
import {readFile,readdir,mkdir,mkdtemp,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {createInterface} from 'node:readline';
import {Readable} from 'node:stream';
import {promisify} from 'node:util';
import {fileURLToPath} from 'node:url';
import {runtimeDependencies} from '../src/engine-settings.mjs';

test('new PDF uploads infer dimensions without a recipe, including on same-name files in different projects', {
  skip:process.env.GEARBOT_CAD_TEST!=='1',timeout:420000,
},async t=>{
  const root=await mkdtemp(join(tmpdir(),'gearbot-generic-upload-'));
  const fixtures=join(root,'fixtures');await mkdir(fixtures);
  const {python}=await runtimeDependencies();
  const script=fileURLToPath(new URL('./unseen-drawings.py',import.meta.url));
  const run=(...args)=>promisify(execFile)(python,['-I','-B','-X','utf8',script,...args],{windowsHide:true,timeout:120000});
  const seed=randomInt(0x7fffffff);t.diagnostic('seed '+seed+'; '+root);
  await run('make',fixtures,String(seed));
  const entry=process.env.GEARBOT_TEST_SERVER||fileURLToPath(new URL('../src/server.mjs',import.meta.url));
  const child=spawn(process.execPath,[entry],{stdio:['ignore','pipe','inherit'],windowsHide:true,env:{...process.env,GEARBOT_DATA_DIR:root}});
  const done=once(child,'exit');
  t.after(async()=>{child.kill();await done;if(!process.env.GEARBOT_KEEP_ACCEPTANCE)await rm(root,{recursive:true,force:true,maxRetries:3});});
  const output=createInterface({input:child.stdout});
  const [base]=await Promise.race([once(output,'line'),done.then(()=>{throw Error('server exited before listening');})]);output.close();
  const post=async(path,body,headers={})=>{
    const r=await fetch(new URL(path,base),{method:'POST',body,headers:{origin:new URL(base).origin,...headers}});
    assert.ok(r.ok,path+' '+r.status);return r;
  };
  for(const kind of ['shaft','flange','slot','freeform','plate']){
    const {project}=await (await post('projects/create',kind,{'x-gearbot-project-type':'dwg'})).json();
    const prefix='projects/'+project.id;
    const {chat}=await (await post(prefix+'/chats',undefined,{'x-gearbot-action':'create'})).json();
    const bytes=await readFile(join(fixtures,kind+'.pdf')),name='本轮新图.pdf';
    await post(prefix+'/files',bytes,{'x-gearbot-file':encodeURIComponent(name)});
    const genericOnly=kind==='slot';
    const stream=await post(prefix+'/chats/'+chat.id+'/turn',JSON.stringify({text:'整图二维参数化',attachments:[name],cadMode:'both',
      genericOnly:genericOnly||undefined}),{'content-type':'application/json'});
    let state,deliverables=[];
    for await(const line of createInterface({input:Readable.fromWeb(stream.body)})){
      const e=JSON.parse(line);if(e.state)state=e.state;if(e.deliverables)deliverables=e.deliverables;
    }
    const projectDir=join(root,'projects',project.id);
    const outputs=(await readdir(projectDir)).filter(n=>n.startsWith('CAD-'));assert.equal(outputs.length,1);
    const release=join(projectDir,outputs[0]);
    const r=JSON.parse(await readFile(join(release,'转换记录.json'),'utf8'));
    assert.equal(state,'done',r.parameterError);
    assert.ok(deliverables.some(f=>f.path.endsWith('参数化.dwg')));
    assert.equal(r.sha256,createHash('sha256').update(bytes).digest('hex'));
    assert.equal(r.genericOnly===true,genericOnly);
    const logDirectory=(await readdir(join(projectDir,'工作记录'))).find(file=>file.startsWith('运行-'));
    const audit=(await readFile(join(projectDir,'工作记录',logDirectory,'工具执行.jsonl'),'utf8')).trim().split(/\r?\n/u).map(line=>JSON.parse(line));
    const call=audit.find(row=>row.event==='toolCall' && row.tool==='convert_pdf_to_dwg');
    assert.equal(call.genericOnly,genericOnly);
    assert.equal(r.parametric.coverageStats.automaticDiscovery,true);
    assert.deepEqual((await readdir(join(projectDir,'工作文件')).catch(()=>[])).filter(f=>f.endsWith('.json')),[]);
    t.diagnostic((await run('check',fixtures,kind,release)).stdout.trim());
  }
});
