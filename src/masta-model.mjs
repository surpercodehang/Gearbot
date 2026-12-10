import { randomUUID } from 'node:crypto';
import { constants } from 'node:fs';
import { copyFile, mkdir, mkdtemp, realpath, rm, rmdir, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { runMastaPowerShell } from './masta.mjs';
import { compareMastaRequirements, fileSha256 } from './masta-review.mjs';

const workerScript = fileURLToPath(new URL('./masta-shaft.ps1', import.meta.url));
const sectionKeys = ['start', 'end', 'outerStart', 'innerStart', 'outerEnd', 'innerEnd'];
export function splineEnvelope(spline, sections) {
  const internal = spline.kind === 'internalSpline';
  const center = spline.startMm + spline.lengthMm / 2;
  const segment = sections.find(s => center >= s.start && center <= s.end);
  if (!segment) throw new Error('花键中心不在轴段内。');
  const side = internal ? 'outer' : 'inner';
  const fraction = (center - segment.start) / (segment.end - segment.start);
  const derived = segment[side + 'Start'] + (segment[side + 'End'] - segment[side + 'Start']) * fraction;
  const diameter = spline.nonContactingDiameterMm ?? derived;
  if (!Number.isFinite(diameter) || diameter < 0 ||
      (internal ? diameter <= spline.majorMm : diameter >= spline.minorMm)) {
    throw new Error('花键非接触侧直径与实体包络冲突，请核对图纸和轴段。');
  }
  return { ...spline, nonContactingDiameterMm: diameter,
    envelopeSource: spline.nonContactingDiameterMm === undefined ? 'DERIVED: shaft center cross-section' : 'SOURCE: frozen requirement' };
}
const safeFile = value => typeof value === 'string' && value.length > 0 && value.length <= 160 &&
  basename(value) === value && !/[\\/:*?"<>|\u0000-\u001f]|[ .]$/.test(value);
const sectionSchema = {
  type: 'object',
  properties: Object.fromEntries(sectionKeys.map(key => [key, { type: 'number', minimum: 0, maximum: 100000 }])),
  required: sectionKeys,
  additionalProperties: false,
};

export const mastaShaftTool = {
  type: 'function',
  name: 'build_masta_shaft',
  description: '在 review_masta_requirements 返回 ready 后创建并复载 MASTA 14 单轴。支持同轴阶梯、锥段、圆孔及原生内外渐开线花键。花键参数直接来自已核对清单。轴段单位 mm。独立齿轮、轴承等不在此工具范围。',
  inputSchema: {
    type: 'object',
    properties: {
      sourcePdf: { type: 'string', description: '当前项目资料中的 PDF 文件名，不含目录。' },
      name: { type: 'string', description: '模型名称，最长 100 字。' },
      lengthMm: { type: 'number', minimum: 0.001, maximum: 100000 },
      sections: { type: 'array', minItems: 1, maxItems: 100, items: sectionSchema },
      notes: { type: 'string', description: '来源、标注或假设及未建特征，最长 3000 字。' },
    },
    required: ['sourcePdf', 'name', 'lengthMm', 'sections', 'notes'],
    additionalProperties: false,
  },
};

function validateSpec(value) {
  const { sourcePdf, name, lengthMm, sections, notes } = value ?? {};
  if (!safeFile(sourcePdf) || !/\.pdf$/i.test(sourcePdf) || typeof name !== 'string' ||
      !name.trim() || name.length > 100 || !Number.isFinite(lengthMm) || lengthMm < 0.001 ||
      lengthMm > 100000 || typeof notes !== 'string' || !notes.trim() || notes.length > 3000 ||
      !Array.isArray(sections) || sections.length < 1 || sections.length > 100) {
    throw new Error('建模参数不完整。请提供 PDF 文件名、模型名称、总长、截面和说明。');
  }
  let next = 0;
  const normalized = sections.map((section, index) => {
    if (!section || sectionKeys.some(key => !Number.isFinite(section[key]) ||
          section[key] < 0 || section[key] > 100000) ||
        Math.abs(section.start - next) > 1e-6 || section.end - next < 0.001 ||
        section.outerStart <= section.innerStart || section.outerEnd <= section.innerEnd) {
      throw new Error(`第 ${index + 1} 个轴段无效。轴段必须从 0 连续排列，内径小于外径。`);
    }
    const clean = Object.fromEntries(sectionKeys.map(key => [key, section[key]]));
    clean.start = next;
    next = clean.end;
    return clean;
  });
  if (Math.abs(next - lengthMm) > 1e-6) throw new Error('最后一个轴段的终点必须等于总长。');
  return { sourcePdf, name: name.trim(), lengthMm, sections: normalized, notes };
}

export async function buildMastaShaft(cwd, args, review, signal) {
  const spec = validateSpec(args);
  if (!review || review.blocked.length || review.sourcePdf !== spec.sourcePdf) {
    throw new Error('本轮需先完成原图需求核对，且所有必需特征都必须在工具支持范围内。');
  }
  const source = join(cwd, '资料', spec.sourcePdf);
  if (await realpath(source) !== source || !(await stat(source)).isFile()) {
    throw new Error('找不到本项目的 PDF 原件。');
  }
  const sourceSha256 = await fileSha256(source, signal);
  if (sourceSha256 !== review.sourceSha256) throw new Error('PDF 已变更，请重新核对需求。');
  spec.splines = review.items
    .filter(item => item.kind === 'internalSpline' || item.kind === 'externalSpline')
    .map(item => splineEnvelope({ kind: item.kind, source: item.source, ...item.spline }, spec.sections));
  if (spec.splines.some(spline => spline.startMm + spline.lengthMm > spec.lengthMm + 0.001)) {
    throw new Error('花键轴向范围超出轴长，请复核原图和定位基准。');
  }
  const dimensionReview = { items: review.items.filter(item => item.kind === 'length' || item.kind === 'diameter') };
  const planned = compareMastaRequirements(dimensionReview, spec);
  if (planned.some(item => !item.passed)) {
    return { state: 'requirementsMismatch', checks: planned.filter(item => !item.passed) };
  }
  const job = await mkdtemp(join(await realpath(tmpdir()), 'gearbot-masta-'));
  try {
    await writeFile(join(job, 'spec.json'), JSON.stringify(spec), 'utf8');
    const result = await runMastaPowerShell('-ExecutionPolicy RemoteSigned -File "%GEARBOT_MASTA_SCRIPT%"', {
      signal,
      timeout: 240000,
      environment: { GEARBOT_MASTA_JOB: job, GEARBOT_MASTA_SCRIPT: workerScript },
    });
    if (result.state !== 'verified') return result;
    const checks = compareMastaRequirements(review, result);
    if (checks.some(item => !item.passed)) return { state: 'requirementsMismatch', checks: checks.filter(item => !item.passed) };
    if (await fileSha256(source, signal) !== sourceSha256) throw new Error('PDF 在建模时发生变更，请重新核对。');
    const modelSha256 = await fileSha256(join(job, 'verified.masta'), signal);
    signal?.throwIfAborted();
    const directoryName = 'MASTA-' + randomUUID().slice(0, 8);
    const output = join(cwd, directoryName);
    const drawings = spec.splines.length ? [['spline-profile.png', '内外花键齿廓复载图.png']] : [];
    await mkdir(output);
    try {
      if (await realpath(output) !== output || dirname(output) !== cwd) throw new Error('交付目录无效。');
      const relativeModel = directoryName + '/轴模型.masta';
      const relativeRecord = directoryName + '/建模与复载记录.json';
      for (const [original, name] of drawings) {
        await copyFile(join(job, original), join(output, name), constants.COPYFILE_EXCL);
      }
      await writeFile(join(cwd, relativeRecord), JSON.stringify({
        sourceSha256, modelSha256, spec, result, requirementsReview: { status: 'passed', checks },
      }, null, 2), { flag: 'wx' });
      signal?.throwIfAborted();
      await copyFile(join(job, 'verified.masta'), join(cwd, relativeModel), constants.COPYFILE_EXCL);
      const pinMeasurements = checks.filter(check => check.pinMeasurement).map(({ name, source, pinMeasurement }) =>
        ({ name, source, ...pinMeasurement }));
      return { ...result, model: relativeModel, record: relativeRecord, modelSha256, sourceSha256, pinMeasurements,
        drawings: drawings.map(([, name]) => directoryName + '/' + name) };
    } catch (error) {
      if (await realpath(output).catch(() => null) === output) {
        await rm(join(output, '建模与复载记录.json'), { force: true }).catch(() => {});
        for (const [, name] of drawings) await rm(join(output, name), { force: true }).catch(() => {});
        await rmdir(output).catch(() => {});
      }
      throw error;
    }
  } finally {
    if (await realpath(job).catch(() => null) === job) await rm(job, { recursive: true, force: true }).catch(() => {});
  }
}
