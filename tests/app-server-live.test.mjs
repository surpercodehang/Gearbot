import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { mkdtemp, readFile, readdir, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

// Opt in to exercise the signed-in account. Each run has its own database and project files.
test('GearBot reads an attachment, delivers a file, resumes after restart and stops an active turn', {
  skip:process.env.GEARBOT_LIVE_TEST !== '1', timeout:240000,
}, async t => {
  const data = await mkdtemp(join(tmpdir(),'gearbot-app-server-test-'));
  const env = {...process.env, GEARBOT_DATA_DIR:data};
  for (const key of ['OPENAI_API_KEY','CODEX_API_KEY','GEARBOT_API_KEY']) delete env[key];
  const entry = fileURLToPath(new URL('../src/server.mjs',import.meta.url));
  let child, exited, base;
  async function stop() {
    if (child) { child.kill(); await exited; child = undefined; }
  }
  t.after(async () => {await stop(); await rm(data,{recursive:true, force:true,maxRetries:4});});
  async function start() {
    child = spawn(process.execPath,[entry],{env,windowsHide:true,stdio:['ignore','pipe','inherit']});
    exited = once(child,'exit');
    const lines = createInterface({input:child.stdout});
    try {
      [base] = await Promise.race([once(lines,'line'),exited.then(() => {throw new Error('GearBot exited on startup');})]);
    } finally {lines.close();}
    assert.equal((await (await post('connect')).json()).state,'ready');
  }
  async function post(route,body,headers={}) {
    const response = await fetch(new URL(route,base), {method:'POST', headers:{origin:new URL(base).origin,...headers},
      body,signal:AbortSignal.timeout(120000)});
    assert.ok(response.ok,route+' HTTP '+response.status);
    return response;
  }
  async function turn(text, attachments=[], onEvent) {
    const response = await post(chatPath+'/turn',JSON.stringify({text,attachments}),{'content-type':'application/json'});
    const events = [];
    const lines = createInterface({input:(await import('node:stream')).Readable.fromWeb(response.body)});
    for await (const line of lines) {
      const event = JSON.parse(line);
      events.push(event);
      await onEvent?.(event);
    }
    return events;
  }
  await start();
  const {project} = await (await post('projects/create','连接验证')).json();
  const projectPath = 'projects/'+project.id;
  const {chat} = await (await post(projectPath+'/chats',undefined,{'x-gearbot-action':'create'})).json();
  const chatPath = projectPath+'/chats/'+chat.id;
  const tag = randomUUID();
  await post(projectPath+'/files',tag,{'x-gearbot-file':'sample.txt'});
  const first = await turn('请读取附件里的唯一编号，把编号原样写入工作文件 proof.txt，并在最终回复列出该文件的交付链接和编号。',['sample.txt']);
  assert.equal(first.at(-1)?.state,'done',JSON.stringify(first.filter(e => e.notice)));
  const projectDir = join(data,'projects',project.id);
  assert.equal((await readFile(join(projectDir,'工作文件','proof.txt'),'utf8')).trim(),tag);
  assert.ok(first.some(e => e.deliverables?.some(f => f.path === '工作文件/proof.txt')));
  const [run] = await readdir(join(projectDir,'工作记录'));
  const runDir = join(projectDir,'工作记录',run);
  const config = JSON.parse(await readFile(join(runDir,'运行配置.json'),'utf8'));
  assert.equal(config.transport,'codex-app-server');
  assert.equal(config.auth,'chatgpt');
  const firstAudit=(await readFile(join(runDir,'工具执行.jsonl'),'utf8')).trim().split('\n').map(JSON.parse);
  const runtime=firstAudit.find(e=>e.event==='modelStarted');
  assert.equal(runtime.transport,'codex-app-server');
  assert.equal(runtime.auth,'chatgpt');
  assert.equal(runtime.model,config.model);
  assert.equal(runtime.reasoningEffort,config.reasoningEffort);
  assert.ok(firstAudit.some(e=>e.tool==='read_project_file'));

  await stop();
  await start();
  assert.ok((await (await post(chatPath+'/messages')).json()).messages.some(e => e.text.includes(tag)));
  const image=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAGAAAABACAIAAABqVuVZAAAAdElEQVR42u3QMREAIBAEsQcLdFRU+LfzIvCAjSuyCnYy3tmV1F0d9TNLgAABAgQIECBAAgQIECBAgAABEiBAgAABAgQIECAEgAABAgQIECBAAgQIECBAgAABEiBAgAABAgQIkAABAgQIECBAgAAJECBAgOL6WnwCucMOVMMAAAAASUVORK5CYII=','base64');
  await post(projectPath+'/files',image,{'x-gearbot-file':'swatches.png','content-type':'image/png'});
  const second = await turn('根据上一轮对话回复刚才的编号，并辨认附件中左半边和右半边的底色。',['swatches.png']);
  assert.equal(second.at(-1)?.state,'done');
  assert.ok(second.some(e => e.text?.includes(tag)));
  assert.ok(second.some(e=>e.text?.includes('红') && e.text.includes('蓝')));
  const runs=(await readdir(join(projectDir,'工作记录'))).filter(name=>name!==run);
  const secondAudit=await readFile(join(projectDir,'工作记录',runs[0],'工具执行.jsonl'),'utf8');
  assert.match(secondAudit,/"event":"modelStarted"[^\r\n]*"images":1/);
  const third = await turn('简短介绍齿轮的主要用途。',[],async event => {
    if (event.canSteer) await post('stop');
  });
  assert.equal(third.at(-1)?.state,'stopped');
});
