import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { randomUUID } from 'node:crypto';
import { mkdir, readdir, readFile, realpath, rename, stat, unlink, writeFile } from 'node:fs/promises';
import { dirname, extname, join, normalize, resolve } from 'node:path';
import { projectFile } from './deliverables.mjs';
import { runtimeDependencies } from './engine-settings.mjs';
import { inspectCadPdf, pdfDwgTool } from './pdf-dwg.mjs';

const execute = promisify(execFile);
const str = { type: 'string' };
const offset = { type: 'integer', minimum: 0 };
const cadExamples = new Set(['flange', 'input-shaft', 'rotor-shaft', 'link-shaft', 'housing']);
function tool(name, description, properties, required = []) {
  return { name, description, inputSchema: { type: 'object', properties, required, additionalProperties: false } };
}
export const engineeringTools = [
  tool('read_cad_recipe_guide','读取 GearBot 的 AutoCAD 知识。general 为 6 阶段通用参数化架构，recipe 为配方与坐标，api 为已接入的接口，handover 为图纸判读与核对方法。传 example 读取合成配方示例，offset 按字符。',{
    topic:{type:'string',enum:['general','recipe','api','handover']},example:{type:'string',enum:[...cadExamples]},offset,
  }),
  tool('inspect_cad_pdf','检查项目 PDF 的指纹、各页纸面坐标、图层线宽、轮廓、已标定剖面和数字文本线索。offset 可翻页，region 可检查局部实际图元。',{
    path:str,page:pdfDwgTool.inputSchema.properties.page,region:pdfDwgTool.inputSchema.properties.region,offset,
  },['path']),
  tool('list_project', '查看本项目文件。可用 offset 分页。', { offset }),
  tool('read_project_file', '读取项目文本、PDF、图片、xlsx、docx。图纸必须用 image=true 看实际页面，可用 crop 放大局部。page 从1开始；offset 是文本字符或表格行偏移。', {
    path: str, page: { type: 'integer', minimum: 1 }, image: { type: 'boolean' }, sheet: str, offset,
    crop: { type: 'array', items: { type: 'number', minimum: 0, maximum: 1 }, minItems: 4, maxItems: 4 },
  }, ['path']),
  tool('write_project_file', '在当前项目的工作文件目录创建或更新文本、JSON 配方、核对清单或脚本。给出文件名和完整内容，返回项目相对路径。', { name: str, content: str }, ['name','content']),
  tool('read_skill_reference', '读取本轮绑定的 MASTA 技能及 references 下的指定引用，offset 按字符。', { path: str, offset }, ['path']),
  tool('read_masta_adapter', '读取工作台原生 PowerShell 实现。编写花键或自定义建模脚本时可查共享 helper 的完整参数、保存和复载路径。', {
    file:{type:'string',enum:['masta-runtime.ps1','masta-shaft.ps1','masta-assembly.ps1']},offset,
  }, ['file']),
  tool('lookup_masta_api', '在本机安装的 MASTA 14 API XML 中查成员签名及说明。传类型名或方法/属性名的子串，可分页。', { query: str, offset }, ['query']),
  tool('read_chat_history', '分页读取当前对话之前的用户要求、回复及交付物。offset 从最早的第0条开始。', { offset }),
  tool('ask_user', '工程数据有冲突或关键尺寸缺失时向用户提一个具体问题，等待工作台输入框答复。', { question: str }, ['question']),
];
export function historyText(entry) {
  return entry.text + (entry.attachments?.length ? '\n附件或交付：' + JSON.stringify(entry.attachments) : '');
}
let apiDocument;
async function apiMembers(signal) {
  if (apiDocument) return apiDocument;
  const paths = ['HKLM:/SOFTWARE/Microsoft/Windows/CurrentVersion/Uninstall/*','HKLM:/SOFTWARE/WOW6432Node/Microsoft/Windows/CurrentVersion/Uninstall/*','HKCU:/SOFTWARE/Microsoft/Windows/CurrentVersion/Uninstall/*'];
  const command = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-ItemProperty '" + paths.join("','") +
    "' -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -match '^MASTA\\s+14\\b' -and $_.InstallLocation } | ForEach-Object {Get-Item -LiteralPath (Join-Path $_.InstallLocation 'Masta.exe') -ErrorAction SilentlyContinue} | Sort-Object {$_.VersionInfo.FileBuildPart},{$_.VersionInfo.FilePrivatePart} -Descending | Select-Object -First 1 -ExpandProperty DirectoryName";
  const { stdout } = await execute(join(process.env.SystemRoot,'System32/WindowsPowerShell/v1.0/powershell.exe'),
    ['-NoProfile','-NonInteractive','-Command', command], { signal, windowsHide:true, timeout:15000 });
  if (!stdout.trim()) throw new Error('未找到 MASTA 14 安装目录。');
  const xml = await readFile(join(stdout.trim(), 'SMT.MastaAPI.14.0.xml'), 'utf8');
  apiDocument = Array.from(xml.matchAll(/<member\s+name="([^"]+)"\s*>([\s\S]*?)<\/member>/g), m =>
    ({ member: m[1], description: m[2].replace(/<[^>]+>/g, ' ').replace(/\s+/g,' ').trim() }));
  return apiDocument;
}
export async function engineeringCall(name, args, { cwd, skillPath, history, signal, ask }) {
  const answer = data => ({ text: JSON.stringify(data) });
  const index = args.offset ?? 0;
  if (!Number.isSafeInteger(index) || index < 0) throw new Error('偏移量无效。');
  const excerpt = text => answer({ text: text.slice(index,index+20000), totalCharacters: text.length });
  switch (name) {
    case 'read_cad_recipe_guide': {
      const references=join(import.meta.dirname,'skills','pdf-to-dwg','references');
      if(args.example!==undefined){
        if(!cadExamples.has(args.example))throw new Error('未知 DWG 配方示例。');
        return excerpt(await readFile(join(references,'examples',args.example+'.yaml'),'utf8'));
      }
      if(args.topic==='general')return excerpt(await readFile(join(references,'general-parametric-pipeline.md'),'utf8'));
      if(args.topic==='api')return excerpt(await readFile(join(references,'autocad-api.md'),'utf8'));
      if(args.topic==='handover'){
        const [rules,examples]=await Promise.all(['parametric-modeling.md','handover-checks.md'].map(file=>readFile(join(references,file),'utf8')));
        return excerpt(rules+'\n\n'+examples);
      }
      return excerpt(await readFile(join(import.meta.dirname,'pdf_dwg','配方说明.md'),'utf8'));
    }
    case 'inspect_cad_pdf':
      return answer(await inspectCadPdf(args,{cwd,signal}));
    case 'list_project': {
      const files = [];
      async function visit(dir, prefix) {
        for (const e of await readdir(dir, { withFileTypes:true })) {
          if(!prefix && e.name==='资料版本' && e.isDirectory())continue;
          const name = prefix + e.name;
          if (e.isDirectory() && !e.isSymbolicLink()) await visit(join(dir,e.name), name+'/');
          else if (e.isFile()) files.push(name);
        }
      }
      await visit(cwd, '');
      files.sort();return answer({ files:files.slice(index,index+200), total:files.length });
    }
    case 'read_chat_history':
      return answer({ entries: history.slice(index,index+12).map(e=>({role:e.role,content:historyText(e)})), total:history.length });
    case 'read_skill_reference': {
      const file = await projectFile(dirname(skillPath), args.path);
      if (!file || !(file.path===skillPath || file.relative.startsWith('references/'))) throw new Error('未找到该技能引用。');
      return excerpt(await readFile(file.path,'utf8'));
    }
    case 'read_masta_adapter': {
      if (!['masta-runtime.ps1','masta-shaft.ps1','masta-assembly.ps1'].includes(args.file)) throw new Error('未知建模适配文件。');
      return excerpt(await readFile(join(import.meta.dirname,args.file),'utf8'));
    }
    case 'lookup_masta_api': {
      if (typeof args.query !== 'string' || !args.query.trim()) throw new Error('需要提供成员名。');
      const key = args.query.toLowerCase();
      const matches = (await apiMembers(signal)).filter(item=>item.member.toLowerCase().includes(key));
      return answer({ matches:matches.slice(index,index+45), total:matches.length });
    }
    case 'read_project_file': {
      const file = await projectFile(cwd,args.path);
      if (!file) throw new Error('项目文件不存在。');
      const ext = extname(file.path).toLowerCase();
      if (['.txt','.json','.csv','.xml','.md','.ps1','.log','.jsonl','.tsv','.yaml','.yml'].includes(ext)) {
        if ((await stat(file.path)).size>48*1024*1024) throw new Error('文本超过48 MiB。');
        const bytes=await readFile(file.path);
        return excerpt(bytes.toString(bytes[0]===255 && bytes[1]===254 ? 'utf16le':'utf8').replace(/^\uFEFF/,''));
      }
      const deps=await runtimeDependencies();
      const options={ cwd:import.meta.dirname, signal, timeout:60000, maxBuffer:32*1024*1024, windowsHide:true,
        env:{...process.env, PYTHONIOENCODING:'utf-8'} };
      let data;
      try {
        const out = await execute(deps.python, ['-I',join(import.meta.dirname,'read-engineering-file.py'),file.path,JSON.stringify(args)],options);
        data=JSON.parse(out.stdout);
      } catch (err) {
        signal.throwIfAborted();
        const reason=err.stderr?.trim().split(/\r?\n/).at(-1)?.slice(0,250);
        throw new Error('读取工程资料失败：' + (reason || '请检查 Python 和工程资料读取依赖。'));
      }
      const {image,...meta}=data;
      return {text:JSON.stringify({...meta, path:file.relative, imageAttached:!!image}), image, label:file.relative+' 第'+(args.page??1)+'页'};
    }
    case 'write_project_file': {
      if (typeof args.name!=='string' || !/^[\p{L}\p{N}_()（） .-]{1,120}\.(?:txt|md|csv|json|ps1)$/iu.test(args.name) ||
        /^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)/i.test(args.name) || typeof args.content!=='string' || args.content.length>2_000_000)
        throw new Error('请提供单个有效文件名和完整文本。');
      const dir=join(cwd,'工作文件');
      await mkdir(dir,{recursive:true});
      if (normalize(await realpath(dir)).toLowerCase()!==resolve(dir).toLowerCase()) throw new Error('工作目录无效。');
      const file=join(dir,args.name), temp=join(dir,randomUUID()+'.tmp');
      await writeFile(temp,args.content,{flag:'wx'});
      try { await rename(temp,file); } finally { await unlink(temp).catch(()=>{}); }
      return answer({path:'工作文件/'+args.name});
    }
    case 'ask_user':
      if (!args.question?.trim()) throw new Error('请提供具体问题。');
      return answer(await ask(String(args.question).slice(0,2000)));
    default: throw new Error('未知工程工具。');
  }
}
