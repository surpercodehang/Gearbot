import {execFile} from 'node:child_process';
import {mkdir,mkdtemp,rename,rm,stat} from 'node:fs/promises';
import {join} from 'node:path';
import {promisify} from 'node:util';
import {runMastaPowerShell} from './masta.mjs';
import {fileSha256} from './masta-review.mjs';

const run=promisify(execFile);
const running=new Map();
let queue=Promise.resolve();

export async function modelPreview(root,projectId,source,hash){
  if(!/^[a-f0-9]{64}$/i.test(hash))throw Error('Invalid model version');
  const dir=join(root,'model-previews',projectId);
  const target=join(dir,hash+'-v4.json.gz');
  try{if((await stat(target)).size>0)return target}catch(e){if(e.code!=='ENOENT')throw e}
  if(!running.has(target)){
    const build=queue.then(async()=>{
      await mkdir(dir,{recursive:true});
      const job=await mkdtemp(join(dir,'export-'));
      try{
        if(await fileSha256(source)!==hash)throw Error('模型版本已变化，请重新核对。');
        const command=Buffer.from('& $env:GEARBOT_PREVIEW_SCRIPT','utf16le').toString('base64');
        const status=await runMastaPowerShell('-ExecutionPolicy Bypass -EncodedCommand '+command,{
          timeout:600000,environment:{GEARBOT_PREVIEW_MODEL:source,GEARBOT_PREVIEW_TEMP:job,
            GEARBOT_PREVIEW_SCRIPT:join(import.meta.dirname,'masta-preview.ps1')}
        });
        if(!status.ok)throw Error(status.error||'MASTA 几何导出失败。');
        await run(process.execPath,[join(import.meta.dirname,'masta-preview-pack.mjs'),job,hash],{windowsHide:true,timeout:600000});
        if(await fileSha256(source)!==hash)throw Error('模型在生成预览期间已变化，请重新核对。');
        try {await rename(join(job,'preview.json.gz'),target)}
        catch(error) {
          // Another GearBot window may already be serving this immutable version.
          if (!['EEXIST','EPERM','EBUSY'].includes(error.code) || !(await stat(target)).size) throw error;
        }
        return target;
      }finally{await rm(job,{recursive:true,force:true,maxRetries:3,retryDelay:150}).catch(()=>{})}
    });
    queue=build.catch(()=>{});
    running.set(target,build.finally(()=>running.delete(target)));
  }
  return running.get(target);
}
