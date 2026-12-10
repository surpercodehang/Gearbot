import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Projects } from '../src/projects.mjs';

async function fixture(t,legacy=false) {
  const root=await mkdtemp(join(tmpdir(),'gearbot-project-test-'));
  if(legacy){
    const db=new DatabaseSync(join(root,'gearbot.sqlite'));
    db.exec("CREATE TABLE messages (id INTEGER PRIMARY KEY,chat_id TEXT,role TEXT,text TEXT); INSERT INTO messages VALUES(1,'legacy','user','历史任务')");
    db.close();
  }
  const projects=new Projects(root);
  t.after(async()=>{projects.db.close();await rm(root,{recursive:true,force:true})});
  return projects;
}

test('legacy messages keep unknown dates; new steps retain their original start through completion',async t=>{
  const projects=await fixture(t,true);
  assert.equal(projects.messages('legacy')[0].startedAt,null);
  const project=await projects.create('日期测试'),chat=projects.createChat(project.id);
  const row=projects.addEntry(chat.id,'step','运行中',[],1000);
  projects.updateEntry(row,'已完成',4500);
  const [step]=projects.messages(chat.id);
  assert.deepEqual([step.startedAt,step.endedAt],[1000,4500]);
});

test('deleting a chat preserves its project, siblings, and files and gives an empty project a fresh chat',async t=>{
  const projects=await fixture(t),p=await projects.create('项目');
  const first=projects.createChat(p.id),second=projects.createChat(p.id);
  const dir=await projects.sourceDirectory(p);await writeFile(join(dir,'备注.txt'),'参数');
  projects.addPrompt(first.id,'任务',[],1000,{id:'run',expires:Date.now()+60000});
  assert.throws(()=>projects.deleteChat(p.id,first.id),/jobRunning/);
  projects.deleteChat(p.id,second.id);
  projects.db.prepare('DELETE FROM revision_jobs WHERE chat_id=?').run(first.id);
  const [fresh]=projects.deleteChat(p.id,first.id);
  assert.notEqual(fresh.id,first.id);assert.deepEqual(projects.messages(first.id),[]);
  assert.deepEqual(await projects.files(p),['备注.txt']);assert.equal(projects.chats(p.id).length,1);
});

test('removing a source preserves checked bytes for its model, including after a different file reuses its name',async t=>{
  const projects=await fixture(t),p=await projects.create('版本'),other=await projects.create('另一个项目');
  const dir=await projects.sourceDirectory(p),name='图纸.pdf',source='资料/'+name;
  await writeFile(join(dir,name),'v1');await writeFile(join(await projects.sourceDirectory(other),name),'other');
  const sha256=createHash('sha256').update('v1').digest('hex');
  projects.releaseMasta(p.id,{model:'交付.masta',modelSha256:'a'.repeat(64),inputs:[{path:source,sha256}]});
  assert.equal(await projects.removeSource(p,'../图纸.pdf'),'missing');
  assert.equal(await projects.removeSource(p,name),'deleted');
  assert.deepEqual(await projects.files(p),[]);assert.deepEqual(await projects.files(other),[name]);
  await writeFile(join(dir,name),'v2');
  const [frozen]=projects.mastaRelease(p.id,'交付.masta').sources;
  assert.equal(await readFile(join(await projects.directory(p),frozen.path),'utf8'),'v1');
  assert.equal(await readFile(join(dir,name),'utf8'),'v2');
  assert.equal(projects.frozenPath(p.id,source,sha256),frozen.path);
  assert.equal(await projects.removeSource(p,name),'deleted');assert.deepEqual(await projects.files(p),[]);
});
