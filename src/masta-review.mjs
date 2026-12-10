import { createHash } from 'node:crypto';
import { createReadStream } from 'node:fs';
import { open } from 'node:fs/promises';
import { inflateSync } from 'node:zlib';
import { projectFile } from './deliverables.mjs';

export const mastaExtension = /\.masta(?:results)?$/i;
const featurePatterns = {
  internalSpline: /(?:内(?:渐开线)?花键|\binternal\s+(?:involute\s+)?spline)/i,
  externalSpline: /(?:外(?:渐开线)?花键|\bexternal\s+(?:involute\s+)?spline)/i,
  spline: /(?:花键|\bsplines?\b)/i,
  gear: /(?:齿轮|齿圈|链轮|\bgears?\b|\bpinions?\b|\bsprockets?\b)/i,
  bearing: /(?:轴承|\bbearings?\b)/i,
  other: /(?:齿形|\btooth\s+profile\b)/i,
};
const splineKinds = ['internalSpline', 'externalSpline'];
const splineFields = ['startMm', 'lengthMm', 'teeth', 'moduleMm', 'pitchMm', 'pressureDeg', 'majorMm', 'minorMm',
  'formMm', 'pinMm', 'effectiveMm', 'actualMm'];
const pinRangeFields = ['gaugeMinMm', 'gaugeMaxMm', 'gaugeRequired', 'nonContactingDiameterMm'];
const verifiedKinds = ['length', 'diameter', ...splineKinds];
const fields = ['outerStart', 'innerStart', 'outerEnd', 'innerEnd'];
const dimensionName = /(?:直径|大径|小径|外径|内径|孔径|圆孔|底径|槽底|轴颈|diameter|journal)/i;
const types = ['length', 'diameter', 'gear', 'internalSpline', 'externalSpline', 'bearing', 'other'];
const hasText = (value, limit) => typeof value === 'string' && value.trim() && value.length <= limit;
const featureKindsIn = text => {
  const source = text.replace(/轴承(?:安装)?轴颈|轴承座孔|bearing\s+(?:mounting\s+)?journal/gi, '');
  return Object.entries(featurePatterns).filter(([, pattern]) => pattern.test(source)).map(([kind]) => kind);
};
export const splineSchema = {
  type: 'object',
  description: '同一轴上的真实渐开线花键。尺寸为 mm，压力角为度。从轴左端量取 startMm。majorMm 和 minorMm 填图纸公差内的名义值，formMm 填图纸给定界限。内花键 effectiveMm 为最小有效槽宽，actualMm 为最大实际槽宽。外花键 effectiveMm 为最大有效齿厚，actualMm 为最小实际齿厚。',
  properties: {
    ...Object.fromEntries(splineFields.map(key => [key, { type: key === 'teeth' ? 'integer' : 'number' }])),
    gaugeMinMm: { type: 'number', description: '原图棒间距或跨棒距下限，单位 mm。' },
    gaugeMaxMm: { type: 'number', description: '原图棒间距或跨棒距上限，单位 mm。' },
    gaugeRequired: { type: 'boolean', description: '用于制造或用户明确要求验收时为 true；图纸 REF 默认记录差异。' },
    nonContactingDiameterMm: { type: 'number', minimum: 0, description: '实际非接触侧包络：内花键填该处轴体外径；外花键填轴体内径（实心为0）。以图纸结构/用户要求为准，不能按模数猜测。未提供时按轴段中心截面推导并记录。' },
  },
  required: splineFields,
  additionalProperties: false,
};

export function validSpline(value) {
  return value && splineFields.every(key => Number.isFinite(value[key]) && value[key] <= 100000 &&
    (key === 'startMm' ? value[key] >= 0 : value[key] > 0)) &&
    Number.isInteger(value.teeth) && value.teeth >= 3 && value.teeth <= 400 &&
    value.pressureDeg < 90 && value.minorMm < value.majorMm &&
    Math.abs(value.moduleMm * value.teeth - value.pitchMm) <= 0.001 &&
    value.formMm >= value.minorMm && value.formMm <= value.majorMm &&
    (value.nonContactingDiameterMm === undefined || Number.isFinite(value.nonContactingDiameterMm) && value.nonContactingDiameterMm >= 0) &&
    (value.gaugeRequired === undefined || typeof value.gaugeRequired === 'boolean') &&
    (value.gaugeMinMm === undefined && value.gaugeMaxMm === undefined && !value.gaugeRequired ||
      Number.isFinite(value.gaugeMinMm) && Number.isFinite(value.gaugeMaxMm) &&
      value.gaugeMinMm > 0 && value.gaugeMaxMm >= value.gaugeMinMm && value.gaugeMaxMm <= 100000);
}

export const mastaReviewTool = {
  type: 'function',
  name: 'review_masta_requirements',
  description: '按原图提交单轴交付清单，包括长度、关键尺寸、两端特征和安装位置。来源具体到页码及标注。渐开线内外花键用 internalSpline/externalSpline，并填写 spline 参数。图纸中独立齿轮、轴承或无法建出的必需特征也应列入。返回 ready 后调用 build_masta_shaft。',
  inputSchema: {
    type: 'object',
    properties: {
      sourcePdf: { type: 'string' },
      requirements: {
        type: 'array', minItems: 2, maxItems: 100, items: {
          type: 'object',
          properties: {
            name: { type: 'string' },
            source: { type: 'string', maxLength: 800, description: 'PDF 页码和标注，或具体用户要求。' },
            kind: { type: 'string', enum: types },
            mm: { type: 'number', description: 'length/diameter 的标注值，单位 mm。' },
            minMm: { type: 'number', description: '公差下限，若无则取标注值。' },
            maxMm: { type: 'number', description: '公差上限，若无则取标注值。' },
            section: { type: 'integer', description: 'diameter 对应的轴段序号，从 1 开始。' },
            field: { type: 'string', enum: fields },
            positionMm: { type: 'number', description: 'diameter 测量位置，取该轴段左或右端轴向位置。' },
            spline: splineSchema,
          },
          required: ['name', 'source', 'kind'], additionalProperties: false,
        },
      },
    },
    required: ['sourcePdf', 'requirements'], additionalProperties: false,
  },
};

export async function fileSha256(path, signal) {
  const hash = createHash('sha256');
  for await (const chunk of createReadStream(path, { signal })) hash.update(chunk);
  return hash.digest('hex');
}

// Positive text clues only. Scanned pages and custom encodings still require a visual review.
async function pdfDetailedFeatures(path) {
  const file = await open(path);
  try {
    const { size } = await file.stat();
    if (size > 24 * 1024 * 1024) return [];
    const raw = (await file.readFile()).toString('latin1');
    const kinds = new Set();
    function mentions(text) {
      for (const match of text.matchAll(/\((?:[^()\\]|\\.){0,2000}\)|<feff[\da-f]{4,4000}>/gi)) {
        const part = match[0];
        if (part.startsWith('<')) {
          const hex = part.slice(5, -1);
          if (hex.length % 4) continue;
          for (const kind of featureKindsIn(Buffer.from(hex, 'hex').swap16().toString('utf16le'))) kinds.add(kind);
        } else {
          for (const kind of featureKindsIn(part)) kinds.add(kind);
        }
      }
    }
    mentions(raw);
    let streamCount = 0;
    for (const stream of raw.matchAll(/(<<[^>]{0,4000}\/FlateDecode[^>]{0,4000}>>)\s*stream\r?\n([\s\S]*?)\r?\n?endstream/g)) {
      if (/\/Subtype\s*\/Image\b/.test(stream[1])) continue;
      if (++streamCount > 100) break;
      try {
        const text = inflateSync(Buffer.from(stream[2], 'latin1'), { maxOutputLength: 8 * 1024 * 1024 }).toString('latin1');
        mentions(text);
      } catch { /* Unreadable stream: the visual review still applies. */ }
    }
    return [...kinds];
  } finally {
    await file.close();
  }
}

export async function reviewMastaRequirements(cwd, args, { request, attachments, signal }) {
  const { sourcePdf, requirements } = args ?? {};
  if (!hasText(sourcePdf, 160) || /[\\/]/.test(sourcePdf) || !/\.pdf$/i.test(sourcePdf) ||
      !Array.isArray(requirements) || requirements.length < 2 || requirements.length > 100) {
    throw new Error('请先按原图提交总长和各项必需特征的核对清单。');
  }
  if (attachments.length && (attachments.length !== 1 || attachments[0] !== sourcePdf)) {
    throw new Error('单轴工具需以本轮指定的一份 PDF 为准。多份资料要求需先核清，不能直接交付。');
  }
  const file = await projectFile(cwd, '资料/' + sourcePdf);
  if (!file) throw new Error('找不到本项目的原始 PDF。');
  const items = requirements.map(item => {
    if (!item || !hasText(item.name, 160) || !hasText(item.source, 800) || !types.includes(item.kind)) {
      throw new Error('核对清单中的每项都需要名称、类型和具体来源。');
    }
    const { name, source, mm, minMm = mm, maxMm = mm, section, field, positionMm } = item;
    // Diameter checks on a spline are valid, and its named tooth feature still requires a native object.
    const dimension = item.kind === 'diameter' && dimensionName.test(name);
    const kind = ['length', 'diameter'].includes(item.kind) && !dimension && featureKindsIn(name).length ?
      'other' : item.kind;
    if (splineKinds.includes(kind)) {
      return { name, source, kind, spline: validSpline(item.spline) ?
        Object.fromEntries([...splineFields, ...pinRangeFields].filter(field => item.spline[field] !== undefined)
          .map(field => [field, item.spline[field]])) : undefined };
    }
    if (kind !== 'length' && kind !== 'diameter') return { name, source, kind };
    if (![mm, minMm, maxMm].every(n => Number.isFinite(n) && n >= 0 && n <= 100000) ||
        minMm > mm || maxMm < mm || (kind === 'length' && mm === 0) ||
        (kind === 'diameter' && (!fields.includes(field) || !Number.isInteger(section) ||
          section < 1 || section > 100 || !Number.isFinite(positionMm) || positionMm < 0))) {
      throw new Error('请补齐 ' + name + ' 的标注尺寸、范围或测量位置。');
    }
    return { name, source, kind, mm, minMm, maxMm, section, field, positionMm };
  });
  if (!items.some(item => item.kind === 'length') || !items.some(item => item.kind === 'diameter')) {
    throw new Error('核对清单至少包含图纸总长和一项直径。');
  }
  const blocked = items.filter(item => !verifiedKinds.includes(item.kind) ||
    (splineKinds.includes(item.kind) && !item.spline));
  if (/(?:制造级|三维实体齿形|3D\s*实体齿形|逐齿三维|toothed\s+solid)/i.test(request)) {
    blocked.push({ name: '要求制造或三维实体齿形，需另行核对实体几何和制造细节', source: '用户要求', kind: 'other' });
  }
  const pdfClues = await pdfDetailedFeatures(file.path);
  const dimensionClues = items.filter(item => item.kind === 'diameter').flatMap(item => featureKindsIn(item.name));
  const clues = new Set([...featureKindsIn(request), ...pdfClues, ...dimensionClues]);
  const labels = { internalSpline: '内花键', externalSpline: '外花键', spline: '花键', gear: '齿轮', bearing: '轴承', other: '齿形' };
  const explicitGear = /独立齿轮|齿轮组|啮合齿轮|装配.{0,8}齿轮|gear\s+(?:pair|set)/i.test(request);
  const describesSplineTeeth = !explicitGear && !pdfClues.includes('gear') && pdfClues.includes('spline') &&
    splineKinds.every(kind => items.some(item => item.kind === kind)) && /齿轮齿形|轴端.{0,6}齿轮/.test(request);
  for (const clue of clues) {
    const covered = items.some(item => item.kind === clue ||
      ((clue === 'spline' || clue === 'other' ||
        (clue === 'gear' && describesSplineTeeth)) &&
        splineKinds.includes(item.kind)));
    if (!covered) blocked.push({ name: '需求清单缺少' + labels[clue], source: sourcePdf, kind: clue });
  }
  for (const kind of splineKinds) {
    if (items.filter(item => item.kind === kind).length > 1) {
      blocked.push({ name: '此专用入口每种花键只支持一个轴向位置；多段花键请使用通用脚本逐段建立，不能删除源要求。',
        source: sourcePdf, kind, code: 'SPECIALIZED_TOOL_LIMIT' });
    }
  }
  const [inside, outside] = splineKinds.map(kind => items.find(item => item.kind === kind)?.spline);
  if (inside || outside) {
    if ((inside && inside.effectiveMm > inside.actualMm) || (outside && outside.actualMm > outside.effectiveMm)) {
      blocked.push({ name: '花键齿厚或槽宽的有效界限与实际界限矛盾，请核对来源和测量定义；不能通过切换建模入口绕过。',
        source: sourcePdf, kind: 'spline', code: 'REQUIREMENT_CONFLICT' });
    }
    if (!inside || !outside || inside.teeth !== outside.teeth ||
        Math.abs(inside.moduleMm - outside.moduleMm) > 0.00001 ||
        Math.abs(inside.pressureDeg - outside.pressureDeg) > 0.001) {
      blocked.push({ name: '此详细花键专用入口仅支持一组相容的内外齿制。单侧花键、不同齿制或多段几何请改用通用脚本；不能要求用户补不存在的配对零件。若请求配合或承载分析，才需核实真实配合参数。',
        source: sourcePdf, kind: 'spline', code: 'SPECIALIZED_TOOL_LIMIT' });
    }
  }
  const next = !blocked.some(item => item.code === 'REQUIREMENT_CONFLICT') &&
    blocked.some(item => item.code === 'SPECIALIZED_TOOL_LIMIT') ? {
    tool: 'prepare_masta_assembly', execution: 'run_masta_assembly.script',
    reason: '专用工具覆盖范围不足，继续按当前来源使用通用API；不代表MASTA不支持，也不代表原图缺失配对零件。',
  } : undefined;
  return { sourcePdf, sourceSha256: await fileSha256(file.path, signal), items, blocked, next };
}

export function compareMastaRequirements(review, geometry) {
  return review.items.map(item => {
    if (splineKinds.includes(item.kind)) {
      const actual = geometry.splines?.find(feature => feature.kind === item.kind && feature.source === item.source);
      const passed = !!actual && actual.native === true && actual.mounted === true &&
        Number.isFinite(actual.nonContactingDiameterMm) &&
        (item.spline.nonContactingDiameterMm === undefined || Math.abs(actual.nonContactingDiameterMm - item.spline.nonContactingDiameterMm) <= 0.001) &&
        Array.isArray(actual.statusErrors) && actual.statusErrors.length === 0 &&
        splineFields.every(key => {
          if (!Number.isFinite(actual[key])) return false;
          if (key === 'formMm') return item.kind === 'internalSpline' ?
            actual.formMm >= item.spline.formMm - 0.001 : actual.formMm <= item.spline.formMm + 0.001;
          return Math.abs(actual[key] - item.spline[key]) <= (key === 'teeth' ? 0 : 0.001);
        });
      const { gaugeMinMm, gaugeMaxMm, gaugeRequired } = item.spline;
      const pinMeasurement = gaugeMinMm === undefined ? undefined : {
        required: gaugeRequired === true, minMm: gaugeMinMm, maxMm: gaugeMaxMm,
        actualMinMm: actual?.gaugeMinMm, actualMaxMm: actual?.gaugeMaxMm,
        passed: Number.isFinite(actual?.gaugeMinMm) && Number.isFinite(actual?.gaugeMaxMm) &&
          actual.gaugeMinMm >= gaugeMinMm - 0.001 && actual.gaugeMaxMm <= gaugeMaxMm + 0.001,
      };
      return { ...item, actual, pinMeasurement, passed: passed && (!gaugeRequired || pinMeasurement?.passed === true) };
    }
    const segment = geometry.sections[item.section - 1];
    const position = segment?.[item.field?.endsWith('Start') ? 'start' : 'end'];
    const actualMm = item.kind === 'length' ? geometry.lengthMm : segment?.[item.field];
    const positionMatches = item.kind === 'length' || Math.abs(position - item.positionMm) <= 0.001;
    const passed = Number.isFinite(actualMm) && positionMatches &&
      actualMm >= item.minMm - 0.001 && actualMm <= item.maxMm + 0.001;
    return { ...item, actualMm, actualPositionMm: item.kind === 'diameter' ? position : undefined, passed };
  });
}
