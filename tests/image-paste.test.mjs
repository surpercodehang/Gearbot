import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, readdir, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { randomInt } from 'node:crypto';
import { runtimeDependencies } from '../src/engine-settings.mjs';

test('pasted screenshots stay with their draft, reach the model, and can answer a running turn', {
  skip:process.env.GEARBOT_IMAGE_PASTE_TEST!=='1', timeout:240000,
},async t=>{
  const data=await mkdtemp(join(tmpdir(),'gearbot-paste-test-'));
  const entry=process.env.GEARBOT_TEST_SERVER || fileURLToPath(new URL('../src/server.mjs',import.meta.url));
  const child=spawn(process.execPath,[entry],{env:{...process.env,GEARBOT_DATA_DIR:data},windowsHide:true,stdio:['ignore','pipe','inherit']});
  const exited=once(child,'exit');
  t.after(async()=>{child.kill();await exited;await rm(data,{recursive:true,force:true,maxRetries:4});});
  const lines=createInterface({input:child.stdout});
  const [base]=await Promise.race([once(lines,'line'),exited.then(()=>{throw Error('GearBot exited');})]);
  lines.close();
  const {nodePackages}=await runtimeDependencies();
  const {chromium}=createRequire(import.meta.url)(join(nodePackages,'playwright'));
  const browser=await chromium.launch({channel:'msedge',headless:true});
  t.after(()=>browser.close());
  const page=await browser.newPage({viewport:{width:1240,height:800}});
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  async function post(route,body,extra={}){
    const r=await fetch(new URL(route,base),{method:'POST',headers:{origin:new URL(base).origin,...extra},body});
    assert.ok(r.ok);return r.json();
  }
  const {project:b}=await post('projects/create','项目乙'),{project:a}=await post('projects/create','项目甲');
  await page.goto(base);
  const prompt=page.locator('#prompt');
  const chips=page.locator('#draft-attachments .file-name');
  async function waitFiles(n){await page.waitForFunction(n=>document.querySelectorAll('#draft-attachments .file-name').length===n && !document.querySelector('#new-project').disabled,n);}
  async function select(name){
    await page.locator('.row.project').filter({hasText:name}).click();
    await page.waitForFunction(name=>document.querySelector('#nav-project-name').textContent===name,name);
  }
  async function paste(token,mixed='',copies=1){
    return prompt.evaluate((el,{token,mixed,copies})=>new Promise(resolve=>{
      const canvas=document.createElement('canvas');canvas.width=520;canvas.height=140;
      const ctx=canvas.getContext('2d');ctx.fillStyle='white';ctx.fillRect(0,0,520,140);
      ctx.fillStyle='black';ctx.font='bold 66px Arial';ctx.fillText(token,24,98);
      canvas.toBlob(blob=>{
        for(let i=0;i<copies;i++){
          const data=new DataTransfer();
          data.items.add(new File([blob],'image.png',{type:'image/png'}));
          if(mixed)data.setData('text/plain',mixed);
          el.dispatchEvent(new ClipboardEvent('paste',{bubbles:true,cancelable:true,clipboardData:data}));
        }
        resolve(canvas.toDataURL().split(',')[1]);
      });
    }),{token,mixed,copies});
  }
  await waitFiles(0);
  const first='GB-'+randomInt(10000,99999),second='ID-'+randomInt(10000,99999);
  await page.locator('#nav-files').click();
  await prompt.fill('甲乙');await prompt.evaluate(el=>el.setSelectionRange(1,2));
  const bytes=await paste(first,'图');
  await waitFiles(1);assert.equal(await prompt.inputValue(),'甲图');
  await paste(first,'',2);await waitFiles(3);
  const names=await chips.allTextContents();
  assert.equal(new Set(names).size,3);
  for(const name of names)assert.deepEqual(await readFile(join(data,'projects',a.id,'资料',name)),Buffer.from(bytes,'base64'));
  await select('项目乙');await waitFiles(0);assert.equal(await prompt.inputValue(),'');
  assert.deepEqual(await readdir(join(data,'projects',b.id,'资料')),[]);
  await select('项目甲');await waitFiles(3);assert.equal(await prompt.inputValue(),'甲图');
  for(let i=0;i<2;i++)await page.locator('#draft-attachments button').last().click();
  await prompt.fill('读取附图中的编号，然后调用 ask_user 工具请我发送第二张图片。收到第二张图后读取其中的编号，并用一句话列出两张图的编号。');
  await page.waitForFunction(()=>!document.querySelector('#send').disabled);
  await prompt.press('Control+Enter');
  await page.getByText(/请在输入框回复/).first().waitFor({state:'attached',timeout:95000});
  await paste(second);
  await page.waitForFunction(()=>document.querySelectorAll('#draft-attachments .file-name').length===1 && !document.querySelector('#send').disabled);
  const secondName=await chips.textContent();
  await prompt.press('Control+Enter');
  await page.waitForFunction(()=>document.querySelector('#stop').hidden,undefined,{timeout:100000});
  const {chats}=await post('projects/'+a.id+'/chats');
  const {messages}=await post('projects/'+a.id+'/chats/'+chats[0].id+'/messages');
  const users=messages.filter(m=>m.role==='user');
  assert.deepEqual(users.map(m=>m.attachments),[[names[0]],[secondName]]);
  const final=messages.findLast(m=>m.role==='assistant').text;
  assert.ok(final.includes(first) && final.includes(second));
  assert.deepEqual(errors,[]);
});
