import { readFile, realpath, readdir, access } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { homedir } from 'node:os';
import { dirname, join, isAbsolute, relative } from 'node:path';

const defaultModel = 'gpt-6.2-astra';
const effortOrder = ['none','minimal','low','medium','high','xhigh','max'];

export function taskEffort(model, preference) {
  const offered = model?.supportedReasoningEfforts?.map(option=>option.reasoningEffort) ?? [];
  const preferred = effortOrder.indexOf(preference ?? 'xhigh');
  if (preferred < 0) return;
  return effortOrder.slice(0,preferred+1).reverse().find(effort=>offered.includes(effort));
}

export async function readSettings(appData, bundledSkill) {
  let settings = {};
  try { settings = JSON.parse((await readFile(join(appData, 'settings.json'), 'utf8')).replace(/^\uFEFF/, '')); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
  const selected = process.env.GEARBOT_MASTA_SKILL || settings.mastaSkillPath || bundledSkill;
  return { skillPath:selected, model:process.env.GEARBOT_MODEL || settings.model || defaultModel,
    reasoningEffort:process.env.GEARBOT_REASONING_EFFORT || settings.reasoningEffort, turnTimeoutMs:2 * 60 * 60 * 1000 };
}

export async function loadSkill(selected, defaultReferences=[]) {
  if(typeof selected!=='string' || !isAbsolute(selected))throw new Error('请将技能入口设为 SKILL.md 的绝对路径。');
  const path=await realpath(selected);
  const [entry,files,...references]=await Promise.all([readFile(path,'utf8'),skillSnapshot(path),
    ...defaultReferences.map(name=>readFile(join(dirname(path),'references',name),'utf8'))]);
  return {path,body:[entry,...references].join('\n\n'),files,defaultReferences};
}

export async function skillSnapshot(skillPath) {
  const root = dirname(skillPath);
  const files = [];
  async function visit(path) {
    for (const entry of await readdir(path, { withFileTypes: true })) {
      if (entry.isSymbolicLink()) continue;
      const child = join(path, entry.name);
      if (entry.isDirectory()) await visit(child);
      else if (entry.isFile()) files.push(child);
    }
  }
  files.push(skillPath);
  try { await visit(join(root, 'references')); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  return Promise.all(files.sort().map(async path => ({
    path: relative(root, path), sha256: createHash('sha256').update(await readFile(path)).digest('hex'),
  })));
}

export async function runtimeDependencies() {
  if (process.env.GEARBOT_PYTHON) return { python:process.env.GEARBOT_PYTHON };
  const roots = [join(homedir(), '.cache', 'codex-runtimes', 'codex-primary-runtime', 'dependencies'),
    dirname(dirname(dirname(process.execPath)))];
  for (const root of roots) {
    const python = join(root, 'python', 'python.exe');
    try {
      await access(python);
      return { node: process.execPath, python, nodePackages: join(root, 'node', 'node_modules'),
        poppler: join(root, 'native', 'poppler', 'Library', 'bin'),
        powershell: join(process.env.WINDIR ?? 'C:\\Windows', 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe') };
    } catch { /* Try the other installed runtime. */ }
  }
  return { node: process.execPath, python:'python.exe' };
}
