import { createHash, randomUUID } from 'node:crypto';
import { copyFile, mkdir, mkdtemp, readFile, realpath, rm, rmdir, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { projectFile } from './deliverables.mjs';
import { runMastaPowerShell } from './masta.mjs';
import { fileSha256 } from './masta-review.mjs';

const script = fileURLToPath(new URL('./masta-assembly.ps1', import.meta.url));
const targets = ['design', 'part', 'shaft', 'bearing', 'gearSet', 'gear', 'mesh', 'connector', 'loadCase', 'dutyCycle'];
const sectionFields = ['start', 'end', 'outerStart', 'innerStart', 'outerEnd', 'innerEnd'];
const pathField = { type: 'string', maxLength: 1024 };
const text = { type: 'string', minLength: 1, maxLength: 800 };
const number = { type: 'number' };
const positive = { type: 'number', exclusiveMinimum: 0 };
const object = properties => ({ type: 'object', properties, required: Object.keys(properties), additionalProperties: false });
const list = (items, maxItems = 100, minItems = 0) => ({ type: 'array', items, minItems, maxItems });
const splineHalves = { internal: 'InternalHalf', external: 'ExternalHalf' };
const splineEditSchema = object({
  object: { ...text, description: '详细花键连接器的唯一对象名或完整层级路径。' },
  side: { type: 'string', enum: Object.keys(splineHalves) },
  nonContactingDiameterMm: { type: 'number', minimum: 0, description: '指定半体的非接触侧直径，单位 mm。' },
});
const gear = object({ name: text, shaft: text, stationMm: number, teeth: { type: 'integer', minimum: 3 }, widthMm: positive });
const layout = object({
  shafts: list(object({ name: text, lengthMm: positive, xMm: number, yMm: number, zMm: number,
    sections: list(object(Object.fromEntries(sectionFields.map(field => [field, number]))), 100, 1) }), 50, 1),
  bearings: list(object({ name: text, shaft: text, stationMm: number, catalogue: text, designation: text,
    flipped: { type: 'boolean' } })),
  gearPairs: list(object({ name: text, normalModuleMm: positive, pressureDeg: positive, helixDeg: number,
    pinion: gear, wheel: gear }), 50),
});
const checkSchema = {
  ...object({
    requirement: text, source: text, target: { type: 'string', enum: targets },
    object: { type: 'string', description: '唯一对象名或完整层级路径。count、design 属性无需对象名。齿轮副啮合用“齿轮副名/1”。' },
    field: { type: 'string', description: '公开 MASTA API 属性路径（使用原生单位），或 count/exists。滚动轴承使用 Detail.Catalogue、Detail.Designation、Detail.Bore、Detail.OuterDiameter、Detail.Width。轴承与齿轮用 mountedShaft 核对所属轴，station 核对轴向站位（m）。轴段用 ActiveDefinition.DesignShaftSections.0.Left.Offset、Right.Offset、Left.OuterDiameter、Right.OuterDiameter、Left.InnerDiameter、Right.InnerDiameter（共用轴段前缀，m）。可用 0 起始集合下标。' },
    expected: { type: ['number', 'string', 'boolean'], description: '预期值。数字用 MASTA API 原生单位，如 m、rad、N。' },
    tolerance: { type: 'number', minimum: 0, description: '数字的绝对允许误差；非数字可省略。' },
    minimum: { type: 'number', description: '可选的独立下限，须和 maximum 一起提供。' },
    maximum: { type: 'number', description: '可选的独立上限，须和 minimum 一起提供。' },
  }),
  required: ['requirement', 'source', 'target', 'field', 'expected'],
};
export const prepareAssemblyTool = {
  type: 'function', name: 'prepare_masta_assembly',
  description: '在新建、打开或求解整套 MASTA 轴系前冻结资料及可从 MASTA 读回的要求。支持多份 PDF、表格和现有模型。关键特征无法核对时，在 unresolved 中明确列出。返回 ready 后执行 run_masta_assembly。',
  inputSchema: { ...object({ sources: list(pathField, 24), checks: list(checkSchema, 1500, 1),
    checksFile: { ...pathField, description: '较长清单优先放在项目JSON文件，内容为checks数组或含checks的对象；与checks二选一。文件会一同冻结哈希，最多1500项。' },
    unresolved: list(text, 100) }), required: ['sources', 'unresolved'] },
};
export const runAssemblyTool = {
  type: 'function', name: 'run_masta_assembly',
  description: '按冻结清单新建轴系、复载已有模型、对指定工况求解，或修正已有详细花键的非接触侧直径。花键修正使用 model+splineEdits，要求在 prepare_masta_assembly 中列出基模、原始资料及每个修改字段的预期值。保存为新模型并经复载核对后交付。',
  inputSchema: {
    ...object({
      name: text, build: layout, model: pathField, results: pathField,
      script: { ...pathField, description: '固定 build schema 不覆盖时，在项目中编写的 PowerShell 5.1 建模脚本。先把脚本和全部来源纳入 prepare_masta_assembly。脚本接收 -OutputModel 与 -ProjectDirectory；MASTA 已由工作台初始化并取得 licenceModules，脚本不得重复初始化。保存真实 .masta 到 OutputModel，Dispose 自建对象，由工作台独立复载和验收。' },
      splineEdits: list(splineEditSchema, 24, 1),
      solveCases: list(text, 100), verifyCases: list(text, 100), licenceModules: list({ type: 'string', pattern: '^MC[0-9]{3,5}$' }, 12),
    }),
    required: [],
  },
};

const isText = (value, limit = 800) => typeof value === 'string' && !!value.trim() && value.length <= limit;
const isNumber = value => typeof value === 'number' && Number.isFinite(value);
const numbers = (value, fields) => !!value && fields.every(field => isNumber(value[field]));
const within = (value, low, high) => isNumber(value) && value >= low && value <= high;
const validPath = value => isText(value, 200) && /^[A-Za-z][A-Za-z0-9]*(?:\.(?:[A-Za-z][A-Za-z0-9]*|\d{1,4})){0,9}$/.test(value);
const namesUnique = items => new Set(items.map(item => item.name.toLowerCase())).size === items.length;

function normalizeCheck(item) {
  if (item && typeof item.field === 'string') item = { ...item, field: item.field.replace(/\[(\d{1,4})\]/g, '.$1') };
  if (!item || !isText(item.requirement) || !isText(item.source) || !targets.includes(item.target) ||
      !validPath(item.field) || (!['count'].includes(item.field) && item.target !== 'design' && !isText(item.object)) ||
      !(isNumber(item.expected) || isText(item.expected) || typeof item.expected === 'boolean') ||
      (item.field === 'count' && (!Number.isInteger(item.expected) || item.expected < 0)) ||
      (item.field === 'exists' && item.expected !== true) ||
      (item.tolerance !== undefined && (!isNumber(item.tolerance) || item.tolerance < 0)) ||
      ((item.minimum !== undefined || item.maximum !== undefined) &&
       (!isNumber(item.expected) || !isNumber(item.minimum) || !isNumber(item.maximum) ||
        !within(item.expected, item.minimum, item.maximum)))) {
    throw new Error('核对项无效：' + String(item?.requirement ?? '(未命名)') + '；字段=' + String(item?.field) +
      '。每项需要具体来源、唯一对象（count/design除外）、原生属性、预期值及非负公差。集合下标可用 .0 或 [0]；范围必须同时提供minimum/maximum且包含expected。');
  }
  const { requirement, source, target, object: name, expected, tolerance = 0, minimum, maximum } = item;
  // Detailed rolling-bearing catalogue data is exposed through Bearing.Detail.
  const field = target === 'bearing' && item.field.startsWith('SimpleBearingDetailProperty.') ?
    item.field.replace('SimpleBearingDetailProperty.', 'Detail.') : item.field;
  return { requirement, source, target, object: name, field, expected, tolerance, minimum, maximum };
}

async function snapshot(cwd, path, signal) {
  const file = await projectFile(cwd, path);
  if (!file) throw new Error('无法读取项目文件：' + path);
  return { path: file.relative, sha256: await fileSha256(file.path, signal) };
}

const chineseDigits = '零一二三四五六七八九';
function componentCount(text) {
  if (/^\d+$/.test(text)) return Number(text);
  const value = text.replaceAll('两', '二').replaceAll('〇', '零');
  if (value.length === 1 && value !== '十') return chineseDigits.indexOf(value);
  const [tens, units] = value.split('十');
  return (tens ? chineseDigits.indexOf(tens) : 1) * 10 + (units ? chineseDigits.indexOf(units) : 0);
}

// Match affirmative overall counts. Per-shaft, optional and alternatives need engineering interpretation.
function declaredCounts(text, source) {
  const result = [];
  const roles = { 轴: 'shaft', 轴承: 'bearing', 滚动轴承: 'bearing', 齿轮: 'gear', 齿轮副: 'gearSet', 齿轮组: 'gearSet' };
  const declaration = /(?:^|\s|[和与及，。；、：,;:])(?:需(?:要)?|共计|总计|共|包含|包括|安装|新建|生成|建模|要求[:：]?)?\s*(\d{1,4}|[零〇一二两三四五六七八九]?[十][一二三四五六七八九]?|[零〇一二两三四五六七八九])\s*(根|个|只|套|对)\s*(?:(?:SKF|NSK|FAG)\s*)?(?:(?:直齿|斜齿|圆柱|圆锥|平行)\s*)*(滚动轴承|轴承|齿轮副|齿轮组|齿轮|轴)(?=$|\s|[和与及，。；、：,;:.])/giu;
  for (const line of text.split(/[\r\n。；;]/)) {
    if (/(?:每根|每个|每处|分别|其中|示例|例如|备选|参考|最多|至少|范围|或者|可选|不(?:含|包括|考虑|需要|安装|建立|添加)|不要|不超过)/.test(line)) continue;
    for (const match of line.matchAll(declaration)) {
      const [, count, unit, part] = match;
      if ((part === '轴' && unit !== '根') || (part.includes('轴承') && unit === '对')) continue;
      const target = part === '齿轮' && unit === '对' ? 'gearSet' : roles[part];
      const expected = componentCount(count);
      if (Number.isInteger(expected) && expected >= 0) {
        result.push({ requirement: match[0].trim(), source, target, field: 'count', expected, tolerance: 0 });
      }
    }
  }
  return result;
}

export async function prepareMastaAssembly(cwd, args, attachments, signal, request = '') {
  const { sources, checksFile, unresolved } = args ?? {};
  let checks = args?.checks;
  let checkSource;
  if (checksFile !== undefined) {
    if (checks !== undefined || !isText(checksFile, 1024) || !/\.json$/i.test(checksFile)) throw new Error('checks和checksFile请选择一个。');
    const file = await projectFile(cwd, checksFile);
    if (!file || (await stat(file.path)).size > 4 * 1024 * 1024) throw new Error('核对清单文件不存在或超过4MB。');
    const bytes = await readFile(file.path, { signal });
    checkSource = { path: file.relative, sha256: createHash('sha256').update(bytes).digest('hex') };
    const data = JSON.parse(bytes.toString('utf8').replace(/^\uFEFF/, ''));
    checks = Array.isArray(data) ? data : data.checks;
  }
  if (!Array.isArray(sources) || sources.length > 24 || !sources.every(path => isText(path, 1024)) ||
      !Array.isArray(checks) || checks.length < 1 || checks.length > 1500 ||
      !Array.isArray(unresolved) || unresolved.length > 100 || !unresolved.every(issue => isText(issue))) {
    throw new Error('请提交sources（最多24个来源）、checks或checksFile（1至1500项）及unresolved数组。');
  }
  const inputs = new Map();
  if (checkSource) inputs.set(checkSource.path.toLowerCase(), checkSource);
  const independent = declaredCounts(request, '本轮用户要求');
  for (const path of [...attachments.map(name => '资料/' + name), ...sources]) {
    const item = await snapshot(cwd, path, signal);
    const key = item.path.toLowerCase();
    if (inputs.has(key)) {
      if (inputs.get(key).sha256 !== item.sha256) throw new Error('核对清单读取时变更，请重试。');
      continue;
    }
    inputs.set(key, item);
    if (!/\.(txt|md)$/i.test(item.path)) continue;
    const source = await projectFile(cwd, item.path);
    if (!source || (await stat(source.path)).size > 1024 * 1024) continue;
    const bytes = await readFile(source.path, { signal });
    if (createHash('sha256').update(bytes).digest('hex') !== item.sha256) throw new Error('源资料已变更，请重新核对：' + item.path);
    try {
      const body = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
      independent.push(...declaredCounts(body, item.path));
    } catch (error) {
      if (!(error instanceof TypeError)) throw error;
    }
  }
  const manual = checks.map(normalizeCheck);
  const required = new Map();
  const issues = [...unresolved];
  for (const check of independent) {
    const existing = required.get(check.target);
    if (existing && existing.expected !== check.expected) {
      issues.push(check.source + ' 的零件数量与 ' + existing.source + ' 不一致，请明确适用的总成范围。');
    } else if (!existing) required.set(check.target, check);
  }
  if (!manual.some(check => check.target !== 'design') && required.size === 0) {
    issues.push('需要按原始资料核对具体零件、尺寸、安装、连接或工况。仅检查模型能打开不能作为交付验收。');
  }
  return { inputs: [...inputs.values()], checks: [...manual, ...required.values()], unresolved: [...new Set(issues)] };
}
function normalizeLayout(build) {
  if (!Array.isArray(build.shafts) || !build.shafts.length || build.shafts.length > 50 ||
      !Array.isArray(build.bearings) || build.bearings.length > 100 ||
      !Array.isArray(build.gearPairs) || build.gearPairs.length > 50) throw new Error('轴系布置需包含轴、轴承和齿轮副清单。');
  for (const shaft of build.shafts) {
    if (!numbers(shaft, ['xMm', 'yMm', 'zMm']) || !isText(shaft.name, 100) || !within(shaft.lengthMm, 0.001, 100000) ||
        !Array.isArray(shaft.sections) || !shaft.sections.length || shaft.sections.length > 100) throw new Error('轴参数无效。');
    let next = 0;
    for (const section of shaft.sections) {
      if (!numbers(section, sectionFields) || Math.abs(section.start - next) > 1e-6 ||
          section.end - next < 0.001 || section.innerStart < 0 || section.innerEnd < 0 ||
          section.outerStart <= section.innerStart || section.outerEnd <= section.innerEnd) throw new Error('轴段必须连续，且内径小于外径。');
      next = section.end;
    }
    if (Math.abs(next - shaft.lengthMm) > 1e-6) throw new Error('最后一个轴段的终点必须等于总长。');
  }
  const shafts = new Map(build.shafts.map(shaft => [shaft.name, shaft]));
  const mounted = part => part && isText(part.name, 100) && shafts.has(part.shaft) &&
    within(part.stationMm, 0, shafts.get(part.shaft).lengthMm);
  if (build.bearings.some(part => !mounted(part) || !isText(part.catalogue, 100) || !isText(part.designation, 100) ||
      typeof part.flipped !== 'boolean')) throw new Error('轴承须给出准确目录型号、所属轴、站位和方向。');
  const validGear = part => mounted(part) && Number.isInteger(part.teeth) && within(part.teeth, 3, 10000) &&
    within(part.widthMm, 0.001, 100000);
  if (build.gearPairs.some(pair => !pair || !isText(pair.name, 100) || !validGear(pair.pinion) || !validGear(pair.wheel) ||
      pair.pinion.shaft === pair.wheel.shaft || !within(pair.normalModuleMm, 0.001, 1000) ||
      !within(pair.pressureDeg, 0.001, 89.999) || !within(pair.helixDeg, 0, 89.999))) throw new Error('齿轮副参数或所属轴无效。');
  if (!namesUnique([...build.shafts, ...build.bearings, ...build.gearPairs,
    ...build.gearPairs.flatMap(pair => [pair.pinion, pair.wheel])])) throw new Error('轴系零件及齿轮副名称必须唯一。');
  return build;
}

function buildChecks(build) {
  const checks = [];
  const add = (target, object, field, expected, tolerance = 0) => checks.push({
    requirement: (object || target) + ' ' + field, source: '本轮轴系建模参数', target, object, field, expected, tolerance,
  });
  add('shaft', '', 'count', build.shafts.length);
  add('bearing', '', 'count', build.bearings.length);
  add('gearSet', '', 'count', build.gearPairs.length);
  add('gear', '', 'count', build.gearPairs.length * 2);
  add('mesh', '', 'count', build.gearPairs.length);
  for (const shaft of build.shafts) {
    add('shaft', shaft.name, 'Length', shaft.lengthMm / 1000, 1e-6);
    add('shaft', shaft.name, 'ActiveDefinition.DesignShaftSections.Count', shaft.sections.length);
    const coordinates = [['X', 'xMm'], ['Y', 'yMm'], ['Z', 'zMm']];
    for (const [axis, field] of coordinates) add('shaft', shaft.name, 'Position.' + axis, shaft[field] / 1000, 1e-6);
    const sectionProperties = ['Left.Offset', 'Right.Offset', 'Left.OuterDiameter', 'Left.InnerDiameter', 'Right.OuterDiameter', 'Right.InnerDiameter'];
    for (const [index, section] of shaft.sections.entries()) {
      for (const [i, field] of sectionFields.entries()) {
        add('shaft', shaft.name, 'ActiveDefinition.DesignShaftSections.' + index + '.' + sectionProperties[i], section[field] / 1000, 1e-6);
      }
    }
  }
  for (const bearing of build.bearings) {
    add('bearing', bearing.name, 'Detail.Designation', bearing.designation);
    add('bearing', bearing.name, 'Detail.Catalogue', bearing.catalogue);
    add('bearing', bearing.name, 'Orientation', bearing.flipped ? 'Flipped' : 'Default');
    add('bearing', bearing.name, 'mountedShaft', bearing.shaft);
    add('bearing', bearing.name, 'station', bearing.stationMm / 1000, 1e-6);
  }
  for (const pair of build.gearPairs) {
    const first = build.shafts.find(shaft => shaft.name === pair.pinion.shaft);
    const second = build.shafts.find(shaft => shaft.name === pair.wheel.shaft);
    add('mesh', pair.name + '/1', 'CentreDistance', Math.hypot(first.xMm - second.xMm, first.yMm - second.yMm) / 1000, 1e-6);
    for (const gear of [pair.pinion, pair.wheel]) {
      add('gear', gear.name, 'ActiveGearDesign.NumberOfTeeth', gear.teeth);
      add('gear', gear.name, 'ActiveGearDesign.NormalModule', pair.normalModuleMm / 1000, 1e-6);
      add('gear', gear.name, 'ActiveGearDesign.BothFlanks.NormalPressureAngle', pair.pressureDeg * Math.PI / 180, 1e-6);
      add('gear', gear.name, 'ActiveGearDesign.HelixAngle', pair.helixDeg * Math.PI / 180, 1e-6);
      add('gear', gear.name, 'ActiveGearDesign.FaceWidth', gear.widthMm / 1000, 1e-6);
      add('gear', gear.name, 'mountedShaft', gear.shaft);
      add('gear', gear.name, 'station', gear.stationMm / 1000, 1e-6);
    }
  }
  return checks;
}

function compare(check, actual) {
  const expected = check.expected;
  const passed = isNumber(expected)
    ? isNumber(actual) && (check.minimum === undefined ? Math.abs(actual - expected) <= check.tolerance :
      actual >= check.minimum && actual <= check.maximum)
    : typeof expected === 'string'
      ? typeof actual === 'string' && actual.toLowerCase() === expected.toLowerCase()
      : actual === expected;
  return { ...check, actual: actual ?? null, passed };
}

export async function runMastaAssembly(cwd, args, review, signal, revision) {
  if (!review || review.unresolved.length) throw new Error('请先完成本轮轴系需求核对。');
  const { name, build: layoutPlan, model, script: builder, results, splineEdits = [], solveCases = [], verifyCases = [], licenceModules = [] } = args ?? {};
  if ([layoutPlan, model, builder].filter(Boolean).length !== 1 || (layoutPlan && !isText(name, 100)) ||
      (builder && (!isText(builder, 1024) || !/\.ps1$/i.test(builder))) ||
      (model && (!isText(model, 1024) || !/\.masta$/i.test(model))) ||
      (results && (!model || !isText(results, 1024) || !/\.mastaresults$/i.test(results))) ||
      !Array.isArray(solveCases) || solveCases.length > 100 || !solveCases.every(item => isText(item)) ||
      (solveCases.length && ((!model && !builder) || results)) ||
      !Array.isArray(verifyCases) || verifyCases.length > 100 || !verifyCases.every(item => isText(item)) ||
      (verifyCases.length && !results) || !Array.isArray(licenceModules) || licenceModules.length > 12 ||
      !licenceModules.every(value => typeof value === 'string' && /^MC\d{3,5}$/.test(value))) {
    throw new Error('请选择新建轴系，或提供已有 MASTA 模型及适用的工况或配套结果。');
  }
  if (!Array.isArray(splineEdits) || splineEdits.length > 24 ||
      (splineEdits.length && (!model || results || solveCases.length)) ||
      splineEdits.some(edit => !edit || !isText(edit.object) || typeof edit.side !== 'string' || !Object.hasOwn(splineHalves, edit.side) ||
        !isNumber(edit.nonContactingDiameterMm) || edit.nonContactingDiameterMm < 0)) {
    throw new Error('花键修正需要已有模型、唯一连接器名称、半体和非负直径（mm）。请在修正并核对后再求解。');
  }
  const editing = splineEdits.length > 0;
  const edits = splineEdits.map(({ object, side, nonContactingDiameterMm }) => ({
    object, half: splineHalves[side], diameter: nonContactingDiameterMm / 1000,
  }));
  for (const edit of edits) {
    const field = `SplineJointDesign.${edit.half}.NonContactingDiameter.Value`;
    if (!review.checks.some(check => check.target === 'connector' && check.object === edit.object &&
        check.field === field && isNumber(check.expected) && Math.abs(check.expected - edit.diameter) <= 1e-12)) {
      throw new Error('请在需求核对清单中固定花键半体及修改后的非接触侧直径（m）：' + edit.object);
    }
  }
  const build = layoutPlan ? normalizeLayout(layoutPlan) : undefined;
  const modules = [...new Set(['MC101', ...(editing ? ['MC105'] : []), ...licenceModules])];
  const checks = [...review.checks, ...(build ? buildChecks(build) : [])];
  if (checks.length > 1500) throw new Error('当前轴系核对条目过多，请按总成分步建模和核对。');
  const inputs = new Map(review.inputs.map(file => [file.path.toLowerCase(), file]));
  for (const path of [model, results, builder].filter(Boolean)) {
    const file = await snapshot(cwd, path, signal);
    if (inputs.get(file.path.toLowerCase())?.sha256 !== file.sha256) throw new Error('请把输入模型、结果和适用的建模脚本列入冻结清单。');
  }
  const verifyInputs = async () => {
    for (const file of inputs.values()) {
      if ((await snapshot(cwd, file.path, signal)).sha256 !== file.sha256) throw new Error('源资料已变更，请重新核对：' + file.path);
    }
  };
  await verifyInputs();
  const job = await mkdtemp(join(await realpath(tmpdir()), 'gearbot-assembly-'));
  try {
    for (const [path, destination] of [[model, (editing || revision) ? 'input.masta' : 'verified.masta'], [results, 'verified.mastaresults']]) {
      if (!path) continue;
      const input = await projectFile(cwd, path);
      if (!input) throw new Error('输入文件已不可用。');
      const copy = join(job, destination);
      await copyFile(input.path, copy);
      if (await fileSha256(copy, signal) !== inputs.get(input.relative.toLowerCase()).sha256) throw new Error('输入文件在复制时变更。');
    }
    if (builder) {
      const source = await projectFile(cwd, builder);
      await copyFile(source.path, join(job, 'builder.ps1'));
      if (await fileSha256(join(job, 'builder.ps1'), signal) !== inputs.get(source.relative.toLowerCase()).sha256) {
        throw new Error('建模脚本在复制时变更，请重新冻结。');
      }
    }
    await writeFile(join(job, 'spec.json'), JSON.stringify({ name, build, modules, edits, checks, solveCases, verifyCases, revision:revision?.op,
      script: builder ? join(job, 'builder.ps1') : undefined, projectDirectory: cwd }), 'utf8');
    const result = await runMastaPowerShell('-ExecutionPolicy RemoteSigned -File "%GEARBOT_MASTA_SCRIPT%"', {
      signal, timeout: 480000, environment: { GEARBOT_MASTA_JOB: job, GEARBOT_MASTA_SCRIPT: script },
    });
    if (result.state !== 'reopened') return result;
    const reviewChecks = checks.map((check, index) => compare(check, result.checks[index]?.value));
    const caseFailed = result.cases.some(load => !load.powerFlow || !load.deflection || load.errors !== 0);
    const blocked = result.errors !== 0 || caseFailed || reviewChecks.some(check => !check.passed);
    if (blocked) return { state: 'requirementsMismatch', checks: reviewChecks, counts: result.counts, errors: result.errors, warnings: result.warnings, nativeStatus: result.nativeStatus, cases: result.cases };
    await verifyInputs();
    const directory = (revision ? 'MASTA-工程修订-' : editing ? 'MASTA-花键修正-' : 'MASTA-轴系-') + randomUUID().slice(0, 8);
    const output = join(cwd, directory);
    const modelPath = directory + (revision ? '/工程修订模型.masta' : editing ? '/修正后模型.masta' : '/轴系模型.masta');
    const record = directory + (revision ? '/工程修订核对.json' : editing ? '/花键修正与复载记录.json' : '/轴系复载核对.json');
    const drawings = (result.splineEdits ?? []).map((_, index) => directory + `/花键齿廓-${index + 1}.png`);
    const resultPath = (results || solveCases.length) ? directory + '/轴系计算结果.mastaresults' : undefined;
    const modelSha256 = await fileSha256(join(job, 'verified.masta'), signal);
    const resultsSha256 = resultPath ? await fileSha256(join(job, 'verified.mastaresults'), signal) : undefined;
    signal?.throwIfAborted();
    await mkdir(output);
    try {
      await copyFile(join(job, 'verified.masta'), join(output, basename(modelPath)));
      if (resultPath) await copyFile(join(job, 'verified.mastaresults'), join(output, basename(resultPath)));
      for (const [index, path] of drawings.entries()) {
        await copyFile(join(job, `spline-profile-${index + 1}.png`), join(output, basename(path)));
      }
      const { version, licences, counts, resultsLoaded, cases, errors, warnings, nativeStatus, splineEdits: appliedEdits } = result;
      const summary = { version, licences, counts, resultsLoaded, cases, errors, warnings, nativeStatus, splineEdits: appliedEdits };
      await writeFile(join(output, basename(record)), JSON.stringify({
        inputs: review.inputs, modelSha256, resultsSha256, build, builder, review: reviewChecks, ...summary,
        revision: revision && {base:model, basis:revision.source, reference:revision.reference, target:{part:revision.op.part,mode:revision.op.mode,index:revision.op.index}, changes:revision.changes, impact:revision.impact, readback:result.revisedGears,bearingReadback:result.bearingReadback},
      }, null, 2), { flag: 'wx' });
      signal?.throwIfAborted();
      return { state: 'verified', model: modelPath, modelSha256, record, drawings, inputs: review.inputs,
        resultPath, resultsSha256, ...summary, checked: reviewChecks.length };
    } catch (error) {
      if (await realpath(output).catch(() => null) === output) {
        for (const path of [modelPath, record, resultPath, ...drawings].filter(Boolean)) {
          await rm(join(output, basename(path)), { force: true }).catch(() => {});
        }
        await rmdir(output).catch(() => {});
      }
      throw error;
    }
  } finally {
    if (await realpath(job).catch(() => null) === job) await rm(job, { recursive: true, force: true }).catch(() => {});
  }
}
