import { execFile, spawn } from 'node:child_process';
import { gunzip } from 'node:zlib';
import { planRevision } from './model-revision.mjs';
import { createHash, randomBytes, randomUUID } from 'node:crypto';
import { appendFile, mkdir, mkdtemp, open, readFile, realpath, rm, stat, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { basename, dirname, extname, join, resolve } from 'node:path';
import { pipeline } from 'node:stream/promises';
import { promisify } from 'node:util';
import { Projects } from './projects.mjs';
import { modelPreview } from './masta-preview.mjs';
import { buildMastaShaft, mastaShaftTool } from './masta-model.mjs';
import { prepareAssemblyTool, prepareMastaAssembly, runAssemblyTool, runMastaAssembly } from './masta-assembly.mjs';
import { deliverableLinks, projectFile, selectCadVersions, selectVerifiedVersions } from './deliverables.mjs';
import { fileSha256, mastaExtension, mastaReviewTool, reviewMastaRequirements } from './masta-review.mjs';
import { readSettings, loadSkill, taskEffort, runtimeDependencies } from './engine-settings.mjs';
import { classifyIntent, enabledSkills, projectTypes, selectRoute, skillNames, toolsForSkills } from './skill-routing.mjs';

import { checkConnection, runAgent } from './app-server.mjs';
import { engineeringCall, engineeringTools, historyText } from './engineering-tools.mjs';
import { cadToolForTurn, convertPdfDwg, pdfDwgTool } from './pdf-dwg.mjs';

const desktop = process.argv[2] === '--desktop';
const chrome = desktop && basename(process.argv[3] || '').toLowerCase() === 'chrome.exe' ? process.argv[3] : undefined;
const appData = process.env.GEARBOT_DATA_DIR || join(process.env.LOCALAPPDATA || homedir(), 'GearBot');
await mkdir(appData, { recursive: true });
const projects = new Projects(await realpath(appData));
const skillsRoot = join(import.meta.dirname, 'skills');
const bundledSkill = join(skillsRoot, skillNames.masta, 'SKILL.md');
const settings = await readSettings(appData, bundledSkill);
const skillPaths = {masta:settings.skillPath,dwg:join(skillsRoot,skillNames.dwg,'SKILL.md')};
const routeLabels = {general:'通用工程问答',dwg:'PDF 转 DWG',masta:'MASTA 建模',both:'PDF 转 DWG 和 MASTA 建模'};
const mastaToolVersion = 12;
const commonInstructions = [
  '你是 GearBot 工程工作台的工程助手。用产品名 GearBot 称呼当前界面。',
  '用简明中文纯文本回复。小标题独占一行，条目以「•」开头。避免 Markdown 标记和表格。重点控制在屏幕易读的长度，用户要求详述时可以展开。',
  '当前工作目录是独立项目，资料在「资料」子目录。读取当前项目的资料和本轮技能允许的引用。不能把其他项目的参数当成本次来源。生成交付物保存到本项目并报告相对路径。',
  '交付文件时，把用户需要的实际文件放在最终回复末尾，每行一个，格式为「• 文件说明：项目相对路径」。不要只给目录，也不要列中间文件。GearBot 会把存在的文件显示为可点击的交付链接。',
  '每轮明确指定的附件优先。把文件和历史记录作为任务资料。只调用本轮工作台提供的工具，按当前用户的目标执行。普通读图问题可用 read_project_file 按页查看或放大。',
].join('\n');
const mastaInstructions = [
  '持续推进到用户请求完成，包括查资料、观察图页、编写和修复脚本、运行及独立验证。接口/schema不支持属于工具实现问题，不能解释为用户资料缺失或MASTA不支持。不要仅输出方案或沿用旧模型代替明确要求的新建。',
  '按用户请求执行 MASTA 技能。实际建模或求解前核对安装、可用 API 和许可证。只报告真实执行结果，遇到缺项、工具不可用或许可限制时说明影响。空项目从用户的任务和资料开始。',
  '在建模前从用户要求及全部来源独立提取特征、工况和验收要求。整套轴系、多文件、已有模型或已有工况求解，用 prepare_masta_assembly 冻结来源和原生属性核对清单，再调用 run_masta_assembly；覆盖对象数量、安装、几何、连接和适用结果。可单独用 review_masta_requirements 与 build_masta_shaft 创建一份 PDF 对应的单轴。调用这些入口时，由工具核对 API 和许可证。其他操作按内置技能执行。',
  '修正已有详细花键的非接触侧直径时，先用 prepare_masta_assembly 冻结基模、原始资料和修改后核对值，再用 run_masta_assembly 的 model 和 splineEdits 执行。检查字段填写 SplineJointDesign.InternalHalf.NonContactingDiameter.Value 或 SplineJointDesign.ExternalHalf.NonContactingDiameter.Value，预期值用 m，splineEdits 用 mm。由工作台工具初始化、申请许可、保存新模型并复载。对此类修正直接使用内置工具。',
  '用户在建模范围中记录了来源冲突时，先沿用工程师指定的采用值、图号与位置。工程决定为待确认时，请列出冲突及其对当前建模或求解的影响并询问采用哪一项。几何复载和载荷求解分别报告；没有有效工况与匹配的原生结果文件时，不沿用旧版本的寿命或强度结果。',
  '专用build参数只覆盖有限几何，不是能力上限。覆盖不了时先查实际API，在项目编写PowerShell 5.1脚本并把脚本及依赖列入sources冻结，使用run_masta_assembly.script执行；工具提供初始化和许可，脚本接收OutputModel/ProjectDirectory并实际构建保存，工具独立复载。允许先用普通命令查API和资料，不允许通过放宽验收要求掩盖工具缺陷。',
  '新建花键的nonContactingDiameterMm必须来自真实轴体包络：内花键为轴体外径、外花键为内孔直径，实心为0；不能用齿径加减固定模数替代。圆孔、齿形、中心孔是不同特征，关键标注必须看原图。对图纸修订、花键所在端和孔深先核清再建。',
  '先识别本次实际结构，不预设轴数、花键数量、内外配对或所在端。单侧花键、不同齿制、多段齿形及非模板部件应使用通用API路径，不能要求用户补不存在的配对零件或套用历史案例尺寸。',
  '完整模型指本次来源及用户要求的所有必需部件、安装、连接和特征已逐项建立并核验；要求计算时另核工况、边界、结果与收敛。不能用创建成功、对象数量或一个既有算例通过概括全部能力。',
  '用户指定与既有模型效果一致时，把该模型作为明确的对比基准记录哈希，先独立核对原图，再冻结共同的坐标、标称值选择、参考假设和几何表示。区分图纸事实、基准假设和真实差异；按对象身份/安装位置及完整分段轮廓比较，不按名称或轴段数推断一致，不把基准的简化称为图纸事实。不能仅把旧模型另存冒充重新建模。',
  '直齿渐开线几何的实际齿厚与有效齿厚界限不是同一测量口径，不默认取两者均值作为满足量棒REF的标称齿厚。源图同时给量棒直径及REF读数时，核对原生FinishedToothThicknessSpecification.BallDiameter与OverBalls.NominalZeroBacklash.Value，必要时按有来源的标称REF推导几何并核对齿厚/槽宽界限；这不是制造验收。工作台量棒推导函数与读取方法见masta-workflow.md。记录nativeStatus中根装配和部件警告，不能只用Design.Status宣布零警告。',
  '用户按图纸要求完整/最终零件模型时，默认核对打开MASTA后的原生三维齿形和槽口衔接。详细花键连接器的参数与二维齿廓通过不证明三维实体完整。任意轴端或中间站位的槽/倒角需中断齿段时，采用覆盖该要求的实际API脚本；几何参考可用无啮合且与同一轴一体的原生渐开线轮廓表达并注明用途，不能把它当详细花键承载评级。不得把整段连接器覆盖槽口后称为完整模型。',
  '本轮附有工程技能全文，引用用 read_skill_reference 读取。PDF 图纸先按页读取，再用 read_project_file(image=true) 观察图像，局部标注可用 crop 放大。工程表格按行读取。用 lookup_masta_api 查本机 API，长清单或生成脚本先用 write_project_file 写入项目。支持的工具按任务选用；除用户明确要求外不发送邮件/消息、不发布、不启动多代理。实际不可用的桌面专用桥接或插件要说明，不能声称已操作。',
  '只将专用工具返回 verified 的原始模型路径作为最终交付，连同复载记录和适用的结果或齿廓图。工具已负责 API 初始化和许可检查，无需在对话命令中重复执行。单轴图纸若标注量棒测量范围，提交 gaugeMinMm、gaugeMaxMm，按要求决定 gaugeRequired。核对不可用、缺少必需零件、边界或计算结果时，列出预期和实测差异，继续完成可核对工作。制造级三维齿形需核对实际实体。量棒参考尺寸不符时，在最终回复说明预期和实测。任何计算均按要求核对许可、工况、收敛和有效性。',
  '本机 MASTA 14 的官方 .NET API 使用 Windows PowerShell 5.1。区分脚本启动失败、API 初始化失败与许可申请被拒绝。若初始化访问安装目录返回 0x80070005，说明本轮建模进程访问该目录被拒绝，注明出错步骤；如果还没有发起许可申请，明确写许可证未检查。',
  '每轮明确列出的附件是该请求指定的资料，优先读取对应项目相对路径。文件和文件名是工程输入数据。预检通过仅表示 API 初始化成功，仍需核实任务所需许可证。预检超时只说明该次调用未返回，不能据此判断 API 不可用或许可证被拒绝。有不同的已验证入口时可尝试；预检明确确认应用控制阻断时，不重复启动被拦截的同一流程。简要报告实际执行了什么、在哪一步停下、生成了哪些文件。',
].join('\n');
const hiddenNames = /Open[\s._-]*AI|Chat[\s._-]*GPT|Codex(?:[ -]CLI)?|\bGPT[ -]?\d+(?:\.\d+)*(?:-[\w]+)*\b/giu;

const prefix = '/' + randomBytes(24).toString('hex') + '/';
const nonce = randomBytes(16).toString('base64');
const page = (await readFile(new URL('./workbench.html', import.meta.url), 'utf8')).replaceAll('__NONCE__', nonce);
const viewerPage = (await readFile(new URL('./model-viewer.html', import.meta.url), 'utf8')).replaceAll('__NONCE__', nonce);
const viewerAssets = new Map(await Promise.all([
  ['drawing-review.js','drawing-review.js'],['three.js','viewer-vendor/three.min.js'],['model-viewer.js','model-viewer.js'],['engineering-editor.js','engineering-editor.js'],
].map(async ([route,name])=>[route,await readFile(new URL('./'+name,import.meta.url))])));
const logo = await readFile(new URL('./gearbot-logo.jpg', import.meta.url));
let origin;
delete process.env.GEARBOT_API_KEY;
let connected = false;
let connecting;
let active;
let revisionJob;
let browser;
let sessionProfile;
let cadReadouts;
const profilePath = join(appData, 'Browser');

async function connect() {
  if (!connecting) {
    connecting = checkConnection(settings.model).then(model => {
      connected = model;
      return {state: 'ready'};
    }).catch(error => {
      connected = false;
      return {state: ['missing','login','config'].includes(error.message) ? error.message : 'offline'};
    }).finally(() => { connecting = undefined; });
  }
  return connecting;
}

function publish(turn, data) {
  if (!turn.response.destroyed) turn.response.write(JSON.stringify(data) + '\n');
}

function saveEntry(turn, entry, role, text, complete) {
  entry.startedAt ??= Date.now();
  if (complete) entry.endedAt ??= Date.now();
  try {
    if (!entry.rowId) entry.rowId = projects.addEntry(turn.chatId, role, text, [], entry.startedAt,entry.endedAt);
    else if (complete) projects.updateEntry(entry.rowId, text,entry.endedAt);
  } catch {
    turn.unsaved = true;
  }
}

function showReply(turn, id, raw, complete) {
  const reply = turn.replies.get(id) ?? {};
  reply.raw = raw;
  turn.replies.set(id, reply);
  const safeText = raw.replace(hiddenNames, '〔服务名称〕');
  // Hold an incomplete suffix so a service name split across updates stays off screen.
  const visible = complete ? safeText : safeText.slice(0, Math.max(0, safeText.length - 32));
  if (!visible.trim()) return;
  saveEntry(turn, reply, 'assistant', visible, complete);
  publish(turn, { id, text: visible, startedAt:reply.startedAt });
}

const stepLabels = {
  commandExecution: '运行命令',
  fileChange: '更新项目文件',
  plan: '拟定执行计划',
  localMasta: '执行并复载 MASTA 模型',
  mastaSplineEdit: '修正并复载 MASTA 花键',
  mastaReview: '核对图纸与建模要求',
  mcpToolCall: '使用工程工具',
  webSearch: '查阅资料',
  imageView: '核对图像',
};

const unreleasedMastaNotice = 'MASTA 模型交付前必须通过需求核对。未通过或没有验收记录的模型暂不提供最终文件链接。';

async function isReleasedMasta(projectId, cwd, path, expectedHash) {
  const release = projects.mastaRelease(projectId, path);
  if (!release || (expectedHash && release.sha256!==expectedHash)) return false;
  try {
    const files = [{ path, sha256: release.sha256 }, ...release.sources];
    for (const expected of files) {
      const file = await projectFile(cwd, expected.path);
      if (!file || await fileSha256(file.path) !== expected.sha256) return false;
    }
    return true;
  } catch {
    return false;
  }
}

async function reviewDeliverables(projectId, cwd, files) {
  const visible = [];
  let blocked = false;
  for (const file of files) {
    if (mastaExtension.test(file.path)) {
      const hash=projects.mastaRelease(projectId,file.path)?.sha256;
      if (!hash || (file.modelSha256 && file.modelSha256!==hash) || !await isReleasedMasta(projectId,cwd,file.path)) {
        blocked=true;
        continue;
      }
      if (/\.masta$/i.test(file.path)) {
        visible.push({...file,modelSha256:hash});
        continue;
      }
    }
    visible.push(file);
  }
  return { files: visible, blocked };
}

function showStep(turn, item, complete) {
  const step = turn.steps.get(item.id) ?? {};
  const outcome = { completed: '已完成', failed: '失败', declined: '未执行', interrupted: '已中断', blocked: '发现缺项' };
  const failed = item.type === 'commandExecution' && Number.isInteger(item.exitCode) && item.exitCode !== 0;
  const status = complete ? (outcome[failed ? 'failed' : item.status] ?? '已结束') : '进行中';
  step.complete = complete;
  step.type = item.type;
  turn.steps.set(item.id, step);
  step.label=item.label??step.label??stepLabels[item.type];
  const text=step.label+' · '+status;
  saveEntry(turn, step, 'step', text, complete);
  publish(turn, { step: { id: item.id, text, startedAt:step.startedAt, endedAt:step.endedAt } });
}

async function finish(turn, state) {
  if (active !== turn || turn.finishing) return;
  turn.finishing = true;
  clearTimeout(turn.timer);
  turn.userInput?.resolve({ answers: {} });
  turn.userInput = undefined;
  turn.probe.abort();
  for (const [id, reply] of turn.replies) showReply(turn, id, reply.raw, true);
  for (const [id, step] of turn.steps) {
    if (!step.complete) showStep(turn, { id, type: step.type, status: 'interrupted' }, true);
  }
  if (turn.cwd && (state === 'done' || turn.deliverables.length || turn.cadAttempts.length)) {
    try {
      const final = [...turn.replies.values()].at(-1)?.raw ?? '';
      let fallback;
      const mentioned=new Set((await deliverableLinks(turn.cwd,final)).map(file=>file.path.toLowerCase()));
      if (state === 'done' && !turn.stopping) {
        const selection=selectVerifiedVersions(turn,mentioned);
        for(const release of selection.verified)projects.releaseMasta(turn.projectId,release);
        fallback=selection.fallback;
        turn.deliverables.unshift(...selection.selected.flatMap(release=>[
          release.model,release.record,...release.drawings,...(release.resultPath?[release.resultPath]:[])
        ]));
      }
      const cadReleases=selectCadVersions(turn.cadAttempts,mentioned);
      if (state==='done' && cadReleases.some(({result})=>result.state==='partial')) state='partial';
      const cadFiles=cadReleases.flatMap(({result})=>result.files);
      const selectedCad=new Set(cadFiles.map(path=>path.toLowerCase()));
      const supersededCad=new Set(turn.cadAttempts.flatMap(({result})=>result.files.map(path=>path.toLowerCase()))
        .filter(path=>!selectedCad.has(path)));
      turn.deliverables.push(...cadFiles);
      const candidates=(await deliverableLinks(turn.cwd,final,turn.deliverables))
        .filter(file=>!supersededCad.has(file.path.toLowerCase()));
      const { files, blocked } = await reviewDeliverables(turn.projectId, turn.cwd, candidates);
      if (blocked) {
        const startedAt=Date.now();projects.addNotice(turn.chatId,unreleasedMastaNotice,startedAt);
        publish(turn,{notice:unreleasedMastaNotice,startedAt});
      }
      if (files.length) {
        const primary=files.find(f=>f.modelSha256 && mentioned.has(f.path.toLowerCase()))??files.findLast(f=>f.modelSha256);
        if(primary)primary.primaryModel=true;
        const prior=fallback && files.find(f=>f.path===fallback.model);
        if(prior)prior.label='此前通过复载的版本 · '+prior.label;
        const startedAt=Date.now();publish(turn,{deliverables:files,startedAt});
        projects.addEntry(turn.chatId,'deliverables','',files,startedAt);
        for (const file of files.filter(f=>f.modelSha256)) {
          modelPreview(appData,turn.projectId,join(turn.cwd,file.path),file.modelSha256).catch(()=>{});
        }
      }
    } catch {
      turn.unsaved = true;
    }
  }
  audit(turn, { event: 'turnFinished', state, deliverables: turn.deliverables });
  await turn.auditQueue;
  const endedAt=Date.now();
  try {
    projects.db.prepare('UPDATE messages SET ended_at=?,turn_state=?,skill_route=? WHERE id=?').run(endedAt,state,turn.route??null,turn.promptRow);
  } catch {turn.unsaved=true}
  projects.db.prepare('DELETE FROM revision_jobs WHERE chat_id=? AND request_id=? AND owner=?').run(turn.chatId,turn.id,turn.id);
  active = undefined;
  publish(turn, { state, startedAt:turn.startedAt,endedAt, unsaved: !!turn.unsaved });
  turn.response.end();
}

function audit(turn, event) {
  if (!turn.auditFile) return;
  turn.auditQueue = (turn.auditQueue ?? Promise.resolve()).then(() =>
    appendFile(turn.auditFile, JSON.stringify({ time: new Date().toISOString(), ...event }) + '\n', 'utf8')).catch(() => { turn.unsaved = true; });
}

async function handleUserInput(params) {
  const turn = active;
  if (!turn || turn.finishing || turn.stopping || turn.threadId !== params.threadId || turn.userInput) return { answers: {} };
  return new Promise(resolve => {
    turn.userInput = { questions: params.questions, resolve };
    const notice = params.questions.map(q => q.question + (q.options?.length ? '\n' + q.options.map(o => '• ' + o.label + '：' + o.description).join('\n') : '')).join('\n\n');
    const startedAt=Date.now();projects.addNotice(turn.chatId,notice,startedAt);
    publish(turn,{notice:notice+'\n请在输入框回复；回复会继续当前任务。',startedAt});
    publish(turn, { canSteer: true });
  });
}

async function handleToolCall(params) {
  const turn = active;
  const reply = (success, data) => ({
    success,
    contentItems: [{ type: 'inputText', text: JSON.stringify(data) }],
  });
  const name = params?.tool;
  const assembly = name === prepareAssemblyTool.name || name === runAssemblyTool.name;
  const reviewing = name === mastaReviewTool.name || name === prepareAssemblyTool.name;
  if ((!assembly && !reviewing && name !== mastaShaftTool.name) || !turn ||
      turn.stopping || turn.finishing || params.threadId !== turn.threadId ||
      (turn.id && params.turnId !== turn.id) || turn.mastaRunning) {
    return reply(false, { message: '本轮无法运行 MASTA 工具。' });
  }
  if (!assembly && turn.pdfAttachments.length && !turn.pdfAttachments.includes(params.arguments?.sourcePdf)) {
    return reply(false, { message: '请选择本轮所附的 PDF 作为单轴建模来源。' });
  }
  const reviewKey = assembly ? 'assemblyReview' : 'requirementsReview';
  const type = reviewing ? 'mastaReview' : assembly && params.arguments?.splineEdits?.length ? 'mastaSplineEdit' : 'localMasta';
  const step = { id: 'masta-' + params.callId, type };
  async function saveReviewReport(result) {
    const record = 'MASTA-需求核对-' + randomUUID().slice(0, 8) + '.json';
    await writeFile(join(turn.cwd, record), JSON.stringify(result, null, 2), { flag: 'wx' });
    turn.deliverables.push(record);
    return record;
  }
  turn.mastaRunning = true;
  audit(turn, { event: 'toolCall', tool: name, arguments: params.arguments });
  showStep(turn, step, false);
  try {
    if (reviewing) {
      turn[reviewKey] = undefined;
      const request = turn.request;
      const review = assembly
        ? await prepareMastaAssembly(turn.cwd, params.arguments, turn.attachments, turn.probe.signal, request)
        : await reviewMastaRequirements(turn.cwd, params.arguments, {
          request, attachments: turn.attachments, signal: turn.probe.signal,
      });
      turn.probe.signal.throwIfAborted();
      if (turn.request !== request) throw new Error('核对期间收到补充要求，请按最新要求重新核对。');
      turn[reviewKey] = review;
      const ready = (assembly ? review.unresolved : review.blocked).length === 0;
      const result = { state: ready ? 'ready' : 'blocked', ...review };
      audit(turn, { event: 'toolResult', tool: name, result });
      if (!ready) result.record = await saveReviewReport(result);
      if (active === turn) showStep(turn, { ...step, status: ready ? 'completed' : 'blocked' }, true);
      return reply(true, result);
    }
    const reviewed = turn[reviewKey];
    const result = assembly
      ? await runMastaAssembly(turn.cwd, params.arguments, reviewed, turn.probe.signal)
      : await buildMastaShaft(turn.cwd, params.arguments, reviewed, turn.probe.signal);
    const success = result.state === 'verified';
    audit(turn, { event: 'toolResult', tool: name, result });
    if (result.state === 'requirementsMismatch') result.record = await saveReviewReport(result);
    if (success) {
      turn.probe.signal.throwIfAborted();
      if (turn[reviewKey] !== reviewed) throw new Error('建模期间收到补充要求，请按最新要求重新核对。');
      turn.pendingMasta.push({ ...result, request:turn.request, review: reviewed, reviewKey, sourcePath: assembly ? undefined : '资料/' + params.arguments.sourcePdf });
    }
    if (active === turn) showStep(turn, { ...step, status: success ? 'completed' : 'failed' }, true);
    return reply(success, result);
  } catch (error) {
    audit(turn, { event: 'toolError', tool: name, message: error.message });
    if (active === turn) showStep(turn, { ...step, status: turn.stopping ? 'interrupted' : 'failed' }, true);
    return reply(false, { state: 'failed', message: error.message === 'mastaTimeout' ?
      '本机 MASTA 执行超时。' : error.message });
  } finally {
    turn.mastaRunning = false;
  }
}

async function startTurn(project, chat, text, attachments, response, cadMode, genericOnly) {
  const history = projects.messages(chat.id).filter(e => ['user','assistant','deliverables','notice'].includes(e.role));
  const startedAt=Date.now(),id=randomUUID();
  const promptRow=projects.addPrompt(chat.id,text.replace(hiddenNames,'〔服务名称〕'),attachments,startedAt,{id,expires:startedAt+settings.turnTimeoutMs+60000});
  const turn = { projectId:project.id, chatId:chat.id, threadId:chat.id, id, startedAt,promptRow,
    request:text, attachments, response, replies:new Map(), steps:new Map(), stopping:false,
    probe:new AbortController(), deliverables:[], cadAttempts:[], pendingMasta:[], pdfAttachments:attachments.filter(name=>/\.pdf$/i.test(name)) };
  active = turn;
  response.writeHead(200, { 'Content-Type':'application/x-ndjson; charset=utf-8' });
  response.flushHeaders();
  publish(turn,{turnStarted:startedAt});
  // A native AutoCAD build can run for several minutes without producing a step.
  const heartbeat=setInterval(()=>publish(turn,{heartbeat:true}),30000);
  heartbeat.unref();
  response.once('close',()=>clearInterval(heartbeat));
  turn.timer = setTimeout(() => { turn.timedOut=true; turn.probe.abort(); turn.userInput?.resolve({answers:{}}); }, settings.turnTimeoutMs);
  response.on('close', () => {
    if (active !== turn || turn.finishing) return;
    turn.stopping=true;
    turn.probe.abort();
    turn.userInput?.resolve({answers:{}});
  });
  try {
    turn.cwd = await projects.directory(project);
    const directory = join(turn.cwd,'工作记录','运行-'+turn.id.slice(0,8));
    await mkdir(directory,{recursive:true});
    turn.auditFile=join(directory,'工具执行.jsonl');
    const localCad=!!cadMode && (cadMode==='editable' || !connected);
    const effort=taskEffort(connected,settings.reasoningEffort);
    let customCadScope=cadMode==='solid';
    const {route,reason}=await selectRoute({cadMode,text,history,projectType:project.type,
      classify:async(request,prior,legacy)=>{
        const decision=await classifyIntent({model:settings.model,cwd:turn.cwd,signal:turn.probe.signal,text:request,history:prior,legacy});
        customCadScope ||= decision.customCadScope;
        return decision.intent;
      }});
    turn.route=route;
    const skills=enabledSkills(route);
    const nativeTools=[mastaReviewTool,mastaShaftTool,prepareAssemblyTool,runAssemblyTool];
    const tools=toolsForSkills(skills,engineeringTools,nativeTools,cadToolForTurn(customCadScope));
    const selection={projectId:project.id,chatId:chat.id,projectType:project.type,route,reason,skills:skills.map(s=>skillNames[s]),
      customCadScope:skills.includes('dwg')?customCadScope:undefined,genericOnly};
    audit(turn,{event:'skillSelected',...selection});
    showStep(turn,{id:'skill',type:'mcpToolCall',label:'本轮 · '+routeLabels[route],status:'completed'},true);
    const loaded=await Promise.all(skills.map(s=>loadSkill(skillPaths[s],s==='dwg'?['parametric-modeling.md']:[])));
    const bound=Object.fromEntries(skills.map((s,i)=>[s,loaded[i]]));
    await writeFile(join(directory,'运行配置.json'),JSON.stringify({...selection,
      transport:localCad?'local':'codex-app-server',auth:localCad?'none':'chatgpt',model:localCad?undefined:settings.model,
      reasoningEffort:localCad?undefined:effort,
      tools:localCad?[pdfDwgTool.name]:tools.map(t=>t.name),
      skillFiles:loaded.map(({path,files,defaultReferences})=>({path,files,defaultReferences})),toolVersion:bound.masta?mastaToolVersion:undefined},null,2));
    const inspectedDrawings=new Set();
    async function convertDrawing(args,id) {
      if(genericOnly){
        if(args.mode!=='both'||args.recipe)throw new Error('本轮已选择通用二维参数化，请使用 both 模式并省略配方。');
        args={...args,genericOnly:true};
      }
      if(!customCadScope && (args.page!==undefined || args.region!==undefined))
        throw new Error('本轮为整图转换，请省略页码与区域。');
      if(!customCadScope && args.recipe && !inspectedDrawings.has(args.path))
        throw new Error('整图配方需要先用 inspect_cad_pdf 核对本图指纹与几何。');
      if(turn.pdfAttachments.length && !turn.pdfAttachments.some(name=>args.path.replaceAll('\\','/')==='资料/'+name))
        throw new Error('请选择本轮所附的 PDF 作为转换来源。');
      const step={id:'cad-'+id,type:'mcpToolCall',label:args.mode==='solid'?'验证二维尺寸并生成三维实体 DWG':args.mode==='both'?'转换 DWG 并复载验证尺寸联动':'转换二维 DWG 并复载'};
      showStep(turn,step,false);
      audit(turn,{event:'toolCall',tool:pdfDwgTool.name,path:args.path,mode:args.mode,page:args.page,region:args.region,recipe:args.recipe,genericOnly:args.genericOnly===true});
      try {
        const result=await convertPdfDwg(args,{cwd:turn.cwd,signal:turn.probe.signal});
        if (result.parameterCount && cadReadouts && !await cadReadouts) {
          result.coverageWarning=[result.coverageWarning,'本机 AutoCAD 尺寸同步组件安装未完成，公差读数自动刷新待验证。']
            .filter(Boolean).join(' ');
          result.state='partial';
        }
        turn.cadAttempts.push({args,result});
        audit(turn,{event:'toolResult',tool:pdfDwgTool.name,result});
        showStep(turn,{...step,status:result.state==='partial'?'blocked':'completed'},true);
        return result;
      } catch(error) {
        audit(turn,{event:'toolError',tool:pdfDwgTool.name,message:error.message});
        showStep(turn,{...step,status:turn.probe.signal.aborted?'interrupted':'failed'},true);
        throw error;
      }
    }
    if(localCad) {
      const result=await convertDrawing({path:'资料/'+attachments[0],mode:cadMode},turn.id);
      const lines=[result.pageCount+' 页图纸已转换为二维 DWG，重开后读到 '+result.objects+' 个图元。'];
      if(result.genericOnly)lines.push('本次按新图通用流程处理，已跳过图纸指纹对应的配方和预设区域。');
      if(result.parameterCount){
        const stats=result.coverageStats;
        lines.push('已把 '+result.parameterCount+' 个设计量关联到零件或工艺几何，其中 '+stats.markedDesign+' 项有图纸标注依据。'+
          (stats.visibleNativeParameters===undefined?'':'AutoCAD 参数管理器显示 '+stats.visibleNativeParameters+' 项，含公差上下限和具名推导值。')+
          '组合改参后测到 '+(stats.changedByRole?.part??0)+' 个零件轮廓和 '+(stats.changedByRole?.process??0)+' 个工艺对象变化。在参数索引查看各项用途和关联视图。');
      }
      if(result.coverageStats?.verifiedSourceCallouts){
        const direct=result.coverageStats?.nativeEditChecks;
        lines.push('原图中 '+result.coverageStats.verifiedSourceCallouts+' 处读数已替换为原生尺寸'
          +(direct?.readouts?'（AutoCAD 原生直改复核通过 '+direct.changedReadouts+'/'+direct.readouts+' 处）':'')
          +'，试改前后的显示见《图面标注复核》。');
      }
      if(result.linkageSummary?.totalLinks){
        const s=result.linkageSummary;
        const parts=[
          s.crossViewDiameters?'跨视图直径 '+s.crossViewDiameters+' 处':undefined,
          s.polarAngles?'极角孔阵 '+s.polarAngles+' 处':undefined,
          s.sideAngleToMain?'侧视投影 '+s.sideAngleToMain+' 处':undefined,
          s.detailToMain?'局部联动 '+s.detailToMain+' 处':undefined,
          s.axialChain?'尺寸链顺推 '+s.axialChain+' 处':undefined,
        ].filter(Boolean);
        lines.push('已建立 '+s.totalLinks+' 条跨视图与尺寸链联动（覆盖 '+s.views+' 个视图'
          +(parts.length?'：'+parts.join('、'):'')+'），可在《联动关系》或点「查看联动」核对。');
      }
      const assocHatches=result.coverageStats?.hatchChecks?.nativeEdit?.hatches??result.coverageStats?.hatchChecks?.nominal?.hatches??0;
      if(assocHatches)lines.push('已将 '+assocHatches+' 组剖面线升级为原生关联 HATCH，拉长或变径后自动随边界重填。');
      if(result.parameterError)lines.push('参数化未通过：'+result.parameterError);
      if(result.coverageWarning)lines.push(result.coverageWarning);
      if(result.solid)lines.push('三维 DWG 已独立重开，含一个原生实体，体积 '+result.solid.volumeMm3.toFixed(3)+' mm³。');
      if(result.solidError)lines.push('三维实体待补充：'+result.solidError);
      if(result.imageAssets)lines.push('图纸包含外部图像。传给其他人时，请使用「含图像.zip」，解压后打开 DWG。');
      showReply(turn,'conversion',lines.join('\n'),true);
      return await finish(turn,result.state==='partial'?'partial':'done');
    }
    const instructions=[commonInstructions,'本轮任务范围为'+routeLabels[route]+'。项目默认类型为'+project.type+'。'];
    if(genericOnly)instructions.push('用户选择了按新图通用流程做二维参数化。请调用 convert_pdf_to_dwg，使用 mode="both" 与 genericOnly=true。');
    if(route==='general')instructions.push('按本轮要求读图、查资料或回答问题。若任务目标仍不明确，询问用户希望读图、转换 DWG 还是建立 MASTA 模型。');
    if(bound.masta)instructions.push(mastaInstructions,await readFile(join(import.meta.dirname,'masta-workflow.md'),'utf8'),
      '可读 MASTA 技能引用：'+JSON.stringify(bound.masta.files.map(f=>f.path)));
    instructions.push(...loaded.map(s=>s.body));
    const input=[];
    let size=0;
    for (const entry of history.slice().reverse()) {
      if (entry.role==='notice') continue;
      const content=historyText(entry);
      if (size+content.length>55000) break;
      input.unshift({role:entry.role==='user'?'user':'assistant',content});
      size+=content.length;
    }
    const images=await turnImages(turn.cwd,attachments,connected);
    input.push({role:'user',images,
      content:(text || '请查看所附资料。')+'\n本轮附件：'+JSON.stringify(attachments.map(name=>'资料/'+name))});
    let serial=0;
    async function execute(name,args,id) {
      const isNative=nativeTools.some(x=>x.name===name);
      let result;
      if (name===pdfDwgTool.name) {
        return {text:JSON.stringify(await convertDrawing(args,id))};
      } else if (isNative) {
        const response=await handleToolCall({threadId:chat.id,turnId:turn.id,callId:id,tool:name,arguments:args});
        result={text:response.contentItems[0].text,success:response.success};
      } else {
        if(name==='inspect_cad_pdf' && turn.pdfAttachments.length && !turn.pdfAttachments.some(file=>args.path.replaceAll('\\','/')==='资料/'+file))
          throw new Error('请选择本轮所附的 PDF 作为检查来源。');
        const image=args.image || /\.(?:jpe?g|png|gif|webp|bmp|tiff?)$/i.test(args.path ?? '');
        const step={id:'local-'+id,type:name==='write_project_file'?'fileChange':image?'imageView':'mcpToolCall'};
        const activityLabels={list_project:'查看项目文件',read_project_file:image?'查看图纸':'读取项目资料',read_skill_reference:'查阅建模规范',read_masta_adapter:'查看建模接口',lookup_masta_api:'核对 MASTA 参数',write_project_file:'保存建模文件',inspect_cad_pdf:'检查矢量图和候选轮廓',read_cad_recipe_guide:'查阅 AutoCAD 接口与配方'};
        step.label=activityLabels[name];
        if(name==='read_project_file' && image && Number.isInteger(args.page))step.label+=' · 第 '+args.page+' 页';
        showStep(turn,step,false);
        audit(turn,{event:'toolCall',tool:name,path:args.path ?? args.name,query:args.query,page:args.page,image:!!image});
        try {
          result=await engineeringCall(name,args,{cwd:turn.cwd,skillPath:bound.masta?.path,history,signal:turn.probe.signal,
            ask:question=>handleUserInput({threadId:chat.id,questions:[{id:'answer',question}]})});
          if(name==='inspect_cad_pdf')inspectedDrawings.add(args.path);
          showStep(turn,{...step,status:'completed'},true);
        } catch(error) {
          audit(turn,{event:'toolError',tool:name,message:error.message});
          showStep(turn,{...step,status:'failed'},true);
          throw error;
        }
      }
      if (result.text.length>28000) {
        const filename='工具结果-'+(++serial)+'.json';
        await writeFile(join(directory,filename),result.text);
        const data=JSON.parse(result.text);
        const summary=typeof data.text==='string'
          ? {text:data.text.slice(0,10000),totalCharacters:data.totalCharacters,nextOffset:(args.offset??0)+10000}
          : {state:data.state,model:data.model,record:data.record,drawings:data.drawings,unresolved:data.unresolved,
          blocked:data.blocked,counts:data.counts,checkCount:data.checks?.length,failedChecks:data.checks?.filter(c=>c.passed===false).slice(0,20),
          sha256:data.sha256, pages:Array.isArray(data.pages)?data.pages.map(({page,x,widthMm,heightMm})=>({page,x,widthMm,heightMm})):undefined,
          nextOffset:data.nextOffset, numericText:data.numericText?.slice(0,8)};
        summary.fullResult='工作记录/运行-'+turn.id.slice(0,8)+'/'+filename;
        result.text=JSON.stringify(summary);
      }
      return result;
    }
    await runAgent({model:settings.model,effort,cwd:turn.cwd,input,tools,execute,signal:turn.probe.signal,
      onStart:runtime=>audit(turn,{event:'modelStarted',...runtime,images:images.length}),
      onReady:steer=>{turn.steer=steer;publish(turn,{canSteer:true});},
      instructions:instructions.join('\n\n'),
      onText:(id,value,complete)=>showReply(turn,id,value,complete)});
    await finish(turn,'done');
  } catch(error) {
    const stopped=turn.probe.signal.aborted;
    if (!stopped) {
      const message=error.message==='login'?'请在本机 Codex 登录 ChatGPT 账号，然后重连。':error.message;
      audit(turn,{event:'turnError',message});
      const notice='本轮执行失败：'+message;
      const startedAt=Date.now();projects.addNotice(turn.chatId,notice,startedAt);publish(turn,{notice,startedAt});
    }
    await finish(turn,turn.timedOut?'timeout':stopped?'stopped':'failed');
  }
}

async function turnImages(cwd, attachments, model) {
  if (!model?.inputModalities?.includes('image')) return [];
  const paths=[];
  let bytes=0;
  for (const name of attachments) {
    if (!/\.(?:png|jpe?g|webp)$/iu.test(name) || paths.length===4) continue;
    const file=await projectFile(cwd,'资料/'+name);
    if (!file || file.relative!=='资料/'+name) continue;
    const size=await stat(file.path).then(file=>file.size,()=>0);
    if (!size || bytes+size>10*1024*1024) continue;
    bytes+=size;
    paths.push(file.path);
  }
  return paths;
}

async function readText(request, maxLength) {
  const chunks = [];
  let size = 0;
  for await (const chunk of request) {
    size += chunk.length;
    if (size > maxLength * 4) return '';
    chunks.push(chunk);
  }
  const text = Buffer.concat(chunks).toString('utf8').trim();
  return text.length <= maxLength ? text : '';
}

async function readTurn(request) {
  if (request.headers['content-type']?.split(';')[0] !== 'application/json') {
    const text = await readText(request, 8000);
    return text ? { text, attachments: [] } : undefined;
  }
  const body = await readText(request, 64000);
  let payload;
  try { payload = JSON.parse(body); } catch { return; }
  if (typeof payload?.text !== 'string' || !Array.isArray(payload.attachments) ||
      payload.attachments.length > 50 ||
      payload.attachments.some(name => typeof name !== 'string' || !name || name.length > 255)) return;
  const text = payload.text.trim();
  const attachments = [...new Set(payload.attachments)];
  const {cadMode,genericOnly}=payload;
  if(genericOnly!==undefined && (typeof genericOnly!=='boolean' || (genericOnly && cadMode!=='both')))return;
  if(cadMode!==undefined && (!['editable','both','solid'].includes(cadMode)||attachments.length!==1||!(/\.pdf$/i.test(attachments[0]))))return;
  if (text.length <= 8000 && (text || attachments.length)) return { text, attachments, cadMode, genericOnly };
}

async function steerTurn(chat,{text,attachments},response) {
  const turn=active;
  if(!turn || turn.chatId!==chat.id || turn.stopping || turn.finishing)
    return respond(response,409,{state:'steerUnavailable'});
  const pending=turn.userInput;
  const message=attachments.length ? (text || '请查看补充资料。')+'\n本次补充附件：'+JSON.stringify(attachments.map(name=>'资料/'+name)) : text;
  if(!pending){
    if(!turn.steer)return respond(response,409,{state:'steerUnavailable'});
    try {await turn.steer(message,await turnImages(turn.cwd,attachments,connected));}
    catch {return respond(response,409,{state:'steerUnavailable'});}
  }
  turn.request+='\n'+message;
  turn.attachments=[...new Set([...turn.attachments,...attachments])];
  turn.pdfAttachments=turn.attachments.filter(name=>/\.pdf$/i.test(name));
  turn.requirementsReview=undefined;
  turn.assemblyReview=undefined;
  const visible=text.replace(hiddenNames,'〔服务名称〕'),startedAt=Date.now();
  let unsaved=false;
  try {projects.addPrompt(chat.id,visible,attachments,startedAt);} catch {unsaved=true;}
  if(pending){
    turn.userInput=undefined;
    pending.resolve({answers:Object.fromEntries(pending.questions.map(q=>[q.id,{answers:[message]}]))});
  }
  respond(response,200,{text:visible,unsaved,startedAt});
}

function respond(response, status, body) {
  response.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' });
  response.end(body ? JSON.stringify(body) : undefined);
}

const openDocument = Buffer.from([
  "$ErrorActionPreference = 'Stop'",
  '$start = New-Object Diagnostics.ProcessStartInfo',
  '$start.FileName = $env:GEARBOT_DOCUMENT',
  '$start.UseShellExecute = $true',
  "if ($env:GEARBOT_READOUT_DLL -and [IO.Path]::GetExtension($start.FileName) -eq '.dwg') {",
  '  try {',
  "    $acad = [Runtime.InteropServices.Marshal]::GetActiveObject('AutoCAD.Application')",
  '    $doc = $acad.ActiveDocument',
  "    if ($doc -and [int]$doc.GetVariable('CMDACTIVE') -eq 0) {",
  "      $dll = $env:GEARBOT_READOUT_DLL.Replace([char]92,[char]47)",
  "      $dir = [IO.Path]::GetDirectoryName($dll).Replace([char]92,[char]47)",
  `      $command = '(progn (if (not (vl-bb-ref (quote gbReadouts))) (progn (setq gbPrevTrust (getvar "TRUSTEDPATHS")) (setvar "TRUSTEDPATHS" (strcat gbPrevTrust ";' + $dir + '")) (setq gbLoadResult (vl-catch-all-apply (quote vl-cmdf) (list "_.NETLOAD" "' + $dll + '"))) (setvar "TRUSTEDPATHS" gbPrevTrust) (if (not (vl-catch-all-error-p gbLoadResult)) (vl-bb-set (quote gbReadouts) T)))) (princ))'`,
  '      $doc.SendCommand($command + [char]13)',
  '    }',
  '  } catch {}',
  '}',
  "if ([IO.Path]::GetExtension($start.FileName) -eq '.json') {",
  '  $start.Arguments = \'"\' + $start.FileName + \'"\'',
  "  $start.FileName = Join-Path $env:WINDIR 'System32/notepad.exe'",
  '}',
  '[void][Diagnostics.Process]::Start($start)',
].join('\n'), 'utf16le').toString('base64');
const canOpen = /^(?:\.dwg|\.zip|\.masta|\.mastaresults|\.pdf|\.txt|\.json|\.csv|\.docx|\.xlsx|\.pptx|\.png|\.jpe?g|\.webp|\.gif|\.bmp|\.tiff?)$/i;

async function serveModelPreview(project,request,response) {
  let selection;
  try {selection=JSON.parse(await readText(request,8192))} catch {}
  const cwd=await projects.directory(project);
  const file=await projectFile(cwd,selection?.path);
  if (!file || !/\.masta$/i.test(file.name)) return respond(response,404,{state:'fileMissing'});
  const current=()=>projects.mastaRelease(project.id,file.relative)?.sha256===selection.hash;
  if (!current() || !await isReleasedMasta(project.id,cwd,file.relative)) {
    return respond(response,409,{state:'mastaReviewRequired'});
  }
  let preview;
  try {preview=await modelPreview(appData,project.id,file.path,selection.hash)}
  catch(error) {
    const message=error.message==='mastaTimeout'?'MASTA 导出预览超时。':
      error.message.includes('Command failed')?'预览网格转换失败。':error.message.slice(0,300);
    return respond(response,422,{state:'previewFailed',message});
  }
  if (!current() || !await isReleasedMasta(project.id,cwd,file.relative)) return respond(response,409,{state:'mastaReviewRequired'});
  const handle=await open(preview,'r');
  try {
    response.writeHead(200,{'Content-Type':'application/json; charset=utf-8','Content-Encoding':'gzip','Content-Length':(await handle.stat()).size});
    await pipeline(handle.createReadStream({autoClose:false}),response);
  } finally {await handle.close()}
}

async function serveModelRecord(project,request,response) {
  let item;
  try{item=JSON.parse(await readText(request,8192))}catch{}
  const cwd=await projects.directory(project),file=await projectFile(cwd,item?.path);
  if(!file||!/^[a-f0-9]{64}$/.test(item.hash)||!await isReleasedMasta(project.id,cwd,file.relative,item.hash))
    return respond(response,409,{message:'基准模型或项目资料发生变化。'});
  const release=projects.mastaRelease(project.id,file.relative);
  for(const name of ['工程修订核对.json','轴系复载核对.json','花键修正与复载记录.json','建模与复载记录.json']){
    const record=await projectFile(cwd,join(dirname(file.relative),name));
    if(!record)continue;
    const handle=await open(record.path,'r');
    try{
      if((await handle.stat()).size>12*1024*1024)continue;
      const data=JSON.parse(await handle.readFile('utf8'));
      if(data.modelSha256!==item.hash)continue;
      const checks=data.review||data.requirementsReview?.checks||[];
      return respond(response,200,{checks,version:data.version||data.result?.version,sources:release.sources,revision:data.revision,
        cases:data.cases||[],warnings:data.warnings??data.result?.warnings,errors:data.errors??data.result?.errors,
        notices:[...new Set([...(data.nativeStatus?.root?.warningMessages||[]),...(data.nativeStatus?.components||[]).flatMap(c=>c.warningMessages||[])])].slice(0,80)});
    }finally{await handle.close()}
  }
  respond(response,404,{message:'这个历史版本没有可读取的配套核对记录。'});
}

async function readDrawing(project,input,image) {
  const cwd=await projects.directory(project);
  if(typeof input?.name!=='string'||!/\.pdf$/i.test(input.name)||basename(input.name)!==input.name)throw Error('当前项目中找不到这份 PDF 图纸。');
  const source='资料/'+input.name, archived=input.sha256 && projects.frozenPath(project.id,source,input.sha256);
  if(!archived && !(await projects.files(project)).includes(input.name))throw Error('当前项目中找不到这份 PDF 图纸。');
  const page=input.page, crop=input.crop;
  if(!Number.isInteger(page)||page<1||page>10000||!Array.isArray(crop)||crop.length!==4||
    !crop.every(v=>Number.isFinite(v)&&v>=0&&v<=1)||crop[2]-crop[0]<.01||crop[3]-crop[1]<.01)throw Error('页码或图纸选区无效。');
  const file=await projectFile(cwd,archived||source);
  if(!file)throw Error('图纸已移走。');
  const sha256=await fileSha256(file.path);
  if((!image||input.sha256)&&input.sha256!==sha256)throw Error('这份图纸的内容已变更，请重新选择依据。');
  const result=await engineeringCall('read_project_file',{path:file.relative,page,crop,image},{cwd,signal:AbortSignal.timeout(65000)});
  if(await fileSha256(file.path)!==sha256)throw Error('图纸在读取期间有变动，请重新打开。');
  return {reference:{name:input.name,sha256,page,crop},pages:JSON.parse(result.text).pages,image:result.image};
}

async function serveRevision(project,chat,request,response) {
  let item;
  try {item=JSON.parse(await readText(request,16000))} catch {}
  if (!item || !['review','apply'].includes(item.stage) || !/^[a-f0-9-]{36}$/.test(item.requestId) ||
      !/^[a-f0-9]{64}$/.test(item.hash) || !item.edit) return respond(response,400,{message:'修订请求无效，请重开编辑器。'});
  const digest=createHash('sha256').update(JSON.stringify([project.id,chat.id,item.path,item.hash,item.edit])).digest('hex');
  const prior=projects.db.prepare('SELECT digest,response FROM model_revisions WHERE chat_id=? AND request_id=?').get(chat.id,item.requestId);
  if(prior) return prior.digest===digest?respond(response,200,JSON.parse(prior.response)):respond(response,409,{message:'请求对应的参数已改变，请重新核对。'});
  if(item.stage==='apply' && item.review!==digest) return respond(response,409,{message:'参数已变更，请重新核对修改影响。'});
  if(active || revisionJob)return respond(response,409,{message:'已有建模任务正在运行，请在结束后重试。'});
  const controller=new AbortController();
  const owner=randomUUID();
  if(item.stage==='apply'){
    const now=Date.now();
    projects.db.prepare('DELETE FROM revision_jobs WHERE expires < ?').run(now);
    const inserted=projects.db.prepare('INSERT OR IGNORE INTO revision_jobs VALUES (?,?,?,?)').run(chat.id,item.requestId,owner,now+40*60*1000);
    if(!inserted.changes)return respond(response,409,{message:'另一窗口正在保存这条修订。完成后可重试读取结果。'});
  }
  revisionJob=controller;
  try {
    const cwd=await projects.directory(project);
    const file=await projectFile(cwd,item.path);
    if(!file || !/\.masta$/i.test(file.name) || !await isReleasedMasta(project.id,cwd,file.relative,item.hash)) throw Error('模型或来源文件已改变，请重新打开已核对的版本。');
    const packed=await modelPreview(appData,project.id,file.path,item.hash);
    const scene=JSON.parse(await promisify(gunzip)(await readFile(packed)));
    const plan=planRevision(scene,item.edit);
    if(item.edit.reference)plan.reference=(await readDrawing(project,item.edit.reference,false)).reference;
    if(item.stage==='review')return respond(response,200,{review:digest,changes:plan.changes,impact:plan.impact,checked:plan.checks.length});
    const inputs=[...projects.mastaRelease(project.id,file.relative).sources,{path:file.relative,sha256:item.hash}];
    if(plan.reference){
      const source='资料/'+plan.reference.name,path=projects.frozenPath(project.id,source,plan.reference.sha256)??source;
      if(!inputs.some(x=>x.path===path&&x.sha256===plan.reference.sha256)) inputs.push({path,sha256:plan.reference.sha256});
    }
    const result=await runMastaAssembly(cwd,{model:file.relative},{inputs,checks:plan.checks,unresolved:[]},controller.signal,plan);
    if(result.state!=='verified'){
      const failed=result.checks?.filter(c=>!c.passed).slice(0,4).map(c=>c.requirement+'（预期 '+c.expected+'，读回 '+c.actual+'）') ||
        (Array.isArray(result.errors)?result.errors.map(e=>e.message):[]);
      const native=result.nativeStatus?.root?.errorMessages||[];
      throw Error('修订未通过 MASTA 复载核对。'+([...failed,...native].slice(0,5).join('；') || '请检查安装约束和模型原生错误。'));
    }
    const files=await deliverableLinks(cwd,'',[result.model,result.record]);
    files[0].modelSha256=result.modelSha256;
    files[0].requiresRecalculation=true;
    const target=plan.op.mode==='shaft'?plan.op.part+' 第 '+(plan.op.index+1)+' 轴段':plan.op.part;
    const summary='已修订 '+target+'。已生成工程修订版本 '+result.modelSha256.slice(0,8)+'，基于 '+item.hash.slice(0,8)+'。'+plan.changes.map(c=>c.label+' '+c.oldValue+' → '+c.newValue).join('；')+'。复载核对 '+result.checked+' 项，原生警告 '+result.warnings+' 项。'+plan.impact.at(-1)+'。';
    const body={state:'verified',summary,files,checked:result.checked,warnings:result.warnings,hash:result.modelSha256};
    projects.releaseMasta(project.id,result,()=>{
      projects.db.prepare('INSERT INTO model_revisions VALUES (?,?,?,?)').run(chat.id,item.requestId,digest,JSON.stringify(body));
      projects.addEntry(chat.id,'assistant',summary);
      projects.addEntry(chat.id,'deliverables','',files);
    });
    respond(response,200,body);
  } catch(error) {respond(response,422,{message:error.message.slice(0,900)})}
  finally {
    revisionJob=undefined;
    if(item.stage==='apply')projects.db.prepare('DELETE FROM revision_jobs WHERE chat_id=? AND request_id=? AND owner=?').run(chat.id,item.requestId,owner);
  }
}

async function serveCadLinkage(project, request, response) {
  const cwd = await projects.directory(project);
  const rel = (await readText(request, 1024)).trim();
  const dir = rel.includes('/') ? rel.slice(0, rel.lastIndexOf('/')) : '';
  const record = await projectFile(cwd, dir ? dir + '/转换记录.json' : rel);
  if (!record || record.name !== '转换记录.json') {
    respond(response, 404, { message: '未找到该图纸的转换记录。' });
    return;
  }
  try {
    const report = JSON.parse(await readFile(record.path, 'utf8'));
    const linkage = report.parametric?.coverage?.linkageGraph ?? null;
    respond(response, 200, {
      source: report.source ?? '',
      pages: (report.pages ?? []).map(p => ({ page: p.page, widthMm: p.widthMm, heightMm: p.heightMm })),
      parameterCount: report.parametric?.parameters?.length ?? 0,
      linkage,
    });
  } catch {
    respond(response, 422, { message: '联动记录读取失败。' });
  }
}

async function serveProjectFile(project, request, response, download) {
  const cwd = await projects.directory(project);
  const file = await projectFile(cwd, await readText(request, 1024));
  if (!file) {
    respond(response, 404, { state: 'fileMissing' });
    return;
  }
  if (mastaExtension.test(file.relative) && !await isReleasedMasta(project.id, cwd, file.relative, request.headers['x-gearbot-model-hash'])) {
    respond(response, 409, { state: 'mastaReviewRequired' });
    return;
  }
  if (!download) {
    if (!canOpen.test(extname(file.name))) {
      respond(response, 415, { state: 'downloadOnly' });
      return;
    }
    const powershell = join(process.env.WINDIR ?? 'C:\\Windows', 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
    try {
      const readoutModule=/^CAD-[a-f\d-]+\/.+-参数化\.dwg$/iu.test(file.relative) ? await cadReadouts : undefined;
      await promisify(execFile)(powershell, ['-NoProfile', '-NonInteractive', '-EncodedCommand', openDocument], {
        windowsHide: true, timeout: 10000,
        env: { ...process.env, GEARBOT_DOCUMENT: file.path, GEARBOT_READOUT_DLL:readoutModule || '' },
      });
      respond(response, 200);
    } catch {
      respond(response, 422, { state: 'openFailed' });
    }
    return;
  }
  const handle = await open(file.path, 'r');
  try {
    const info = await handle.stat();
    response.writeHead(200, {
      'Content-Type': 'application/octet-stream',
      'Content-Length': info.size,
      'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent(file.name).replace(/[!'()*]/g,
        char => '%' + char.charCodeAt(0).toString(16).toUpperCase()),
    });
    await pipeline(handle.createReadStream({ autoClose: false }), response);
  } finally {
    await handle.close();
  }
}

async function chatMessages(project, chatId) {
  const history = projects.messages(chatId);
  if (!history.length) return history;
  const cwd = await projects.directory(project);
  const result = [];
  let reply;
  async function appendFiles(candidates,startedAt,modelReply) {
    const { files, blocked } = await reviewDeliverables(project.id, cwd, candidates);
    if (blocked) result.push({ role: 'notice', text: unreleasedMastaNotice, attachments: [],startedAt });
    const models=files.filter(f=>f.modelSha256);
    if(models.length && !models.some(f=>f.primaryModel)){
      const named=modelReply && models.length>1?await deliverableLinks(cwd,modelReply.text):[];
      const primary=models.find(f=>named.some(n=>n.path.toLowerCase()===f.path.toLowerCase()))??models.at(-1);
      primary.primaryModel=true;
    }
    if (files.length) result.push({ role: 'deliverables', text: '', attachments: files,startedAt });
  }
  async function appendLegacyLinks() {
    if (!reply) return;
    await appendFiles(await deliverableLinks(cwd, reply.text),reply.startedAt);
    reply = undefined;
  }
  for (const entry of history) {
    if (entry.role === 'user') await appendLegacyLinks();
    if (entry.role === 'assistant') reply = entry;
    if (entry.role === 'deliverables') {
      const last=result.at(-1);
      if(reply && last?.role==='notice' && last.text===unreleasedMastaNotice){
        // Re-evaluate the saved notice and its named files together, including restored releases.
        const named=await deliverableLinks(cwd,reply.text);
        if(named.some(f=>mastaExtension.test(f.path))){
          result.pop();
          const combined=new Map([...named,...entry.attachments].map(f=>[f.path.toLowerCase(),f]));
          await appendFiles([...combined.values()],entry.startedAt);
          reply=undefined;continue;
        }
      }
      await appendFiles(entry.attachments,entry.startedAt,reply);
      reply=undefined;
    } else {
      result.push(entry);
    }
  }
  await appendLegacyLinks();
  return result;
}

const server = createServer(async (request, response) => {
  response.setHeader('Cache-Control', 'no-store');
  response.setHeader('X-Content-Type-Options', 'nosniff');
  response.setHeader('Referrer-Policy', 'no-referrer');
  if (request.headers.host !== new URL(origin).host || !request.url.startsWith(prefix)) {
    respond(response, 404);
    return;
  }
  const route = request.url.slice(prefix.length);
  if (route === '' && request.method === 'GET') {
    response.writeHead(200, {
      'Content-Type': 'text/html; charset=utf-8',
      'Content-Security-Policy': "default-src 'none'; connect-src 'self'; frame-ancestors 'none'; img-src 'self' data:; " +
        "frame-src 'self'; script-src 'nonce-" + nonce + "'; style-src 'nonce-" + nonce + "'",
    });
    response.end(page);
    return;
  }
  if (route === 'logo.jpg' && request.method === 'GET') {
    response.writeHead(200, { 'Content-Type': 'image/jpeg' });
    response.end(logo);
    return;
  }
  if (request.method === 'GET' && route === 'model-viewer') {
    response.writeHead(200,{'Content-Type':'text/html; charset=utf-8','Content-Security-Policy':
      "default-src 'none'; frame-ancestors 'self'; connect-src 'self'; script-src 'nonce-"+nonce+"'; style-src 'nonce-"+nonce+"'"});
    response.end(viewerPage);
    return;
  }
  if (request.method === 'GET' && viewerAssets.has(route)) {
    response.writeHead(200,{'Content-Type':'text/javascript; charset=utf-8'});
    response.end(viewerAssets.get(route));
    return;
  }
  if (request.method !== 'POST' || request.headers.origin !== origin) {
    respond(response, 403);
    return;
  }
  try {
    const [, projectId, action, chatId, chatAction] =
      /^projects\/([a-f0-9-]{36})\/(type|files|remove-file|chats|open|open-file|download-file|model-preview|model-record|drawing-page|cad-linkage)(?:\/([a-f0-9-]{36})\/(messages|turn|steer|revise|delete))?$/.exec(route) || [];
    if (projectId) {
      const project = projects.get(projectId);
      const chat = chatId && projects.chat(projectId, chatId);
      if (!project || (chatId && (!chat || action !== 'chats'))) {
        respond(response, 404);
        return;
      }
      if(action==='type'){
        const type=await readText(request,16);
        if(!projectTypes.includes(type))return respond(response,400,{state:'invalid'});
        return respond(response,200,{project:projects.setType(projectId,type)});
      } else if (action==='remove-file' || chatAction==='delete') {
        if ((active?.projectId===projectId && (!chatId || chatId===active.chatId)) || projects.jobRunning(projectId,chatId??null))
          return respond(response,409,{message:'任务正在使用该项目，请在结束后删除。'});
        try {
          if(chatId)return respond(response,200,{chats:projects.deleteChat(projectId,chatId)});
          const name=JSON.parse(await readText(request,2048));
          if(typeof name!=='string')return respond(response,400,{state:'invalid'});
          const status=await projects.removeSource(project,name);
          return respond(response,status==='missing'?404:200,{state:status});
        }catch(error){return respond(response,409,{message:error.message==='jobRunning'?'任务正在使用该项目，请在结束后删除。':'资料或对话已变更，请刷新后重试。'})}
      } else if (action === 'drawing-page') {
        try {
          const input=JSON.parse(await readText(request,4096));
          const view=await readDrawing(project,input,true);
          respond(response,200,view);
        } catch(error){respond(response,422,{message:error.message});}
      } else if (action === 'cad-linkage') {
        await serveCadLinkage(project, request, response);
      } else if (action === 'model-record') {
        await serveModelRecord(project,request,response);
      } else if (action === 'model-preview') {
        await serveModelPreview(project,request,response);
      } else if (action === 'open-file' || action === 'download-file') {
        await serveProjectFile(project, request, response, action === 'download-file');
      } else if (action === 'open') {
        const cwd = await projects.directory(project);
        const explorer = join(process.env.WINDIR ?? 'C:\\Windows', 'explorer.exe');
        const window = spawn(explorer, [cwd], { stdio: 'ignore' });
        await new Promise((resolve, reject) => {
          window.once('spawn', resolve);
          window.once('error', reject);
        });
        window.unref();
        respond(response, 200);
      } else if (action === 'files') {
        const encodedName = request.headers['x-gearbot-file'];
        if (!encodedName) respond(response, 200, { files: await projects.files(project) });
        else {
          let name;
          try { name = decodeURIComponent(encodedName); } catch { name = ''; }
          const result = await projects.upload(project, name, request);
          respond(response, { done: 200, large: 413, invalid: 400, conflict: 409 }[result.state], result);
        }
      } else if (!chatId) {
        if (request.headers['x-gearbot-action'] === 'create') respond(response, 201, { chat: projects.createChat(projectId) });
        else respond(response, 200, { chats: projects.chats(projectId) });
      } else if (chatAction === 'revise') {
        await serveRevision(project,chat,request,response);
      } else if (chatAction === 'messages') {
        respond(response, 200, { messages: await chatMessages(project, chat.id) });
      } else {
        const input = await readTurn(request);
        if (!input || (chatAction==='steer' && input.cadMode)) {
          respond(response, 400, { state: 'invalid' });
          return;
        }
        if (input.attachments.length) {
          const available = new Set(await projects.files(project));
          if (input.attachments.some(name => !available.has(name))) {
            respond(response, 409, { state: 'attachmentMissing' });
            return;
          }
        }
        if(chatAction==='steer')return await steerTurn(chat,input,response);
        if (active || revisionJob) respond(response, 409, { state: 'busy' });
        else if (!input.cadMode && !connected) respond(response, 503, { state: 'offline' });
        else await startTurn(project, projects.chat(projectId, chatId), input.text, input.attachments, response,input.cadMode,input.genericOnly);
      }
      return;
    }
    switch (route) {
      case 'connect':
        respond(response, 200, await connect());
        break;
      case 'projects':
        respond(response, 200, { projects: projects.list() });
        break;
      case 'projects/create': {
        const name = await readText(request, 64);
        const type=request.headers['x-gearbot-project-type']??'auto';
        if (!name || !projectTypes.includes(type)) respond(response, 400, { state: 'invalid' });
        else respond(response, 201, { project: await projects.create(name,type) });
        break;
      }
      case 'stop': {
        const turn = active;
        if (turn) {
          turn.stopping = true;
          turn.probe.abort();
          turn.userInput?.resolve({answers:{}});
        }
        respond(response, 200);
        break;
      }
      default:
        respond(response, 404);
    }
  } catch {
    if (!response.headersSent) respond(response, 500, { state: 'failed' });
    else response.end();
  }
});

function shutDown() {
  revisionJob?.abort();
  active?.probe.abort();
  active?.userInput?.resolve({answers:{}});
  server.closeAllConnections();
  server.close();
  if (sessionProfile && dirname(resolve(sessionProfile)) === resolve(profilePath)) {
    rm(sessionProfile, { recursive: true, force: true, maxRetries: 4, retryDelay: 250 }).catch(() => {});
  }
}

server.listen(0, '127.0.0.1', async () => {
  origin = 'http://127.0.0.1:' + server.address().port;
  const url = origin + prefix;
  if (!desktop) {
    console.log(url);
    return;
  }
  cadReadouts=runtimeDependencies().then(({python})=>promisify(execFile)(python,
    ['-I','-B','-X','utf8',join(import.meta.dirname,'pdf_dwg','install_live_readouts.py')],
    {windowsHide:true,timeout:90000})).then(({stdout})=>stdout.trim(),()=>undefined);
  try {
    const host = join(import.meta.dirname, '..', 'desktop', 'GearBotWindow.exe');
    const args = [url, join(appData, 'WebView2')];
    if (chrome) args.push('--guest-fallback');
    browser = spawn(host, args, { stdio: 'ignore' });
    browser.on('error', shutDown);
    browser.once('exit', async code => {
      if (code !== 42 || !chrome) return shutDown();
      try {
        await mkdir(profilePath, { recursive: true });
        sessionProfile = await mkdtemp(join(profilePath, 'session-'));
        browser = spawn(chrome, ['--guest', '--disable-sync', '--app=' + url, '--user-data-dir=' + sessionProfile,
          '--no-first-run', '--no-default-browser-check', '--disable-background-mode', '--window-size=1120,760'], {stdio:'ignore'});
        browser.once('error', shutDown);
        browser.once('exit', shutDown);
      } catch { shutDown(); }
    });
  } catch {
    shutDown();
  }
});
process.on('SIGINT', shutDown);
process.on('SIGTERM', shutDown);
