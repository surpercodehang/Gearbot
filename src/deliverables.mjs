import { realpath, stat } from 'node:fs/promises';
import { basename, isAbsolute, relative, resolve, sep } from 'node:path';

const markdownLink = /\[([^\]\r\n]{1,160})\]\((?:<([^<>\r\n]+)>|([^()\r\n]+))\)/g;
const plainFile = /^(?:[^：:\\/]{2,30}[：:]\s*)?([^\r\n]+?\.[\p{L}\d]{1,20})[。；;，,]?$/u;
const invalidName = /[<>:"|?*\u0000-\u001f]|[ .]$/;
const deviceName = /^(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)/i;
const linkLimit = 20;

export async function projectFile(cwd, value) {
  if (typeof value !== 'string' || !value || value.length > 1024 || /^[/\\]{2}/.test(value)) return;
  const local = value.replaceAll('/', sep).replaceAll('\\', sep);
  if (local.split(sep).includes('..')) return;
  const path = resolve(cwd, local);
  const rel = relative(cwd, path);
  const names = rel.split(sep);
  if (!rel || isAbsolute(rel) || names.some(name => name === '..' || invalidName.test(name) || deviceName.test(name))) return;
  try {
    const actual = await realpath(path);
    if (actual.toLowerCase() !== path.toLowerCase() || !(await stat(actual)).isFile()) return;
    return { path: actual, relative: rel.split(sep).join('/'), name: basename(actual) };
  } catch {
    return;
  }
}

// The review belongs to a candidate build. A later attempt can fail without changing the user's request.
export function selectVerifiedVersions(turn,mentioned) {
  const verified=turn.pendingMasta.filter(release=>release.request===turn.request);
  const named=verified.filter(release=>mentioned.has(release.model.toLowerCase()));
  const selected=named.length?named:verified.filter(release=>release.review===turn[release.reviewKey]);
  const fallback=selected.length===0?verified.at(-1):undefined;
  return {verified,selected:fallback?[fallback]:selected,fallback};
}

export function selectCadVersions(attempts,mentioned) {
  const selected=new Map();
  for (const attempt of attempts) {
    const {args,result}=attempt;
    const key=JSON.stringify([result.sha256,args.mode,args.page??null,args.region??null,args.genericOnly===true]);
    const stats=result.coverageStats;
    const verified=result.state==='verified' || (args.mode==='solid' && result.parameterCount>0 && !result.coverageWarning);
    const selection=stats?.annotationSelection;
    const selectable=selection ? selection.whole+selection.grouped : stats?.verifiedWholeDimensions??0;
    const rank=[Number(verified),Number(result.parameterCount>0),stats?.markedDesign??0,selectable,
      -(stats?.pendingViews?.length??0),Number(result.files.some(path=>mentioned.has(path.toLowerCase()))),result.parameterCount];
    const prior=selected.get(key);
    const difference=prior && rank.map((value,index)=>value-prior.rank[index]).find(Boolean);
    if(!prior || !difference || difference>0)selected.set(key,{attempt,rank});
  }
  return [...selected.values()].map(({attempt})=>attempt);
}

export async function deliverableLinks(cwd, text, known = []) {
  const candidates = [...known.map(path => ({ path }))];
  for (const match of text.matchAll(markdownLink)) {
    candidates.push({ label: match[1], path: match[2] ?? match[3] });
    if (candidates.length >= 80) break;
  }
  for (const line of text.split('\n')) {
    if (candidates.length >= 80) break;
    for (const match of line.matchAll(/`([^`\r\n]{1,1024})`/g)) {
      candidates.push({ path: match[1] });
      if (candidates.length >= 80) break;
    }
    const plain = plainFile.exec(line.split(/[；;]/, 1)[0].trim().replace(/^(?:[•*-]|\d+\.)\s+/, '').replaceAll('**', ''));
    if (plain) candidates.push({ path: plain[1] });
  }
  const links = new Map();
  for (const candidate of candidates) {
    const path = candidate.path.trim();
    if (/^[\w+.-]+:\/\//.test(path)) continue;
    let file = await projectFile(cwd, path);
    if (!file && /%[\da-f]{2}/i.test(path)) {
      try { file = await projectFile(cwd, decodeURIComponent(path)); } catch { /* malformed encoding */ }
    }
    if (!file) continue;
    const key = file.relative.toLowerCase();
    const label = candidate.label?.trim() || file.name;
    if (!links.has(key) || candidate.label) links.set(key, { path: file.relative, label, name: file.name });
    if (links.size >= linkLimit) break;
  }
  return [...links.values()];
}
