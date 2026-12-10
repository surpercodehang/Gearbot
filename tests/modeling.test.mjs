import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, mkdir, rm, copyFile, readFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { splineEnvelope } from '../src/masta-model.mjs';
import { compareMastaRequirements, reviewMastaRequirements } from '../src/masta-review.mjs';
import { prepareMastaAssembly, runMastaAssembly } from '../src/masta-assembly.mjs';
import { readSettings, loadSkill, skillSnapshot } from '../src/engine-settings.mjs';

test('Windows PowerShell 5.1 executes Chinese UTF-8 paths without changing frozen source', { skip: process.platform !== 'win32' }, async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gearbot-encoding-test-'));
  const source = join(dir, 'source.ps1'), copy = join(dir, 'worker.ps1');
  const bytes = Buffer.from("Write-Output '模型/中文.masta'", 'utf8');
  const quote = value => "'" + value.replaceAll("'", "''") + "'";
  const runtime = fileURLToPath(new URL('../src/masta-runtime.ps1', import.meta.url));
  const ps = join(process.env.WINDIR, 'System32/WindowsPowerShell/v1.0/powershell.exe');
  try {
    await writeFile(source, bytes); await copyFile(source, copy);
    const command = "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=New-Object Text.UTF8Encoding; . " + quote(runtime) +
      '; Set-MastaScriptEncoding ' + quote(copy) + '; Set-MastaScriptEncoding ' + quote(copy) + '; & ' + quote(copy);
    const { stdout } = await promisify(execFile)(ps, ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned',
      '-EncodedCommand', Buffer.from(command, 'utf16le').toString('base64')], { windowsHide: true });
    assert.equal(stdout.trim(), '模型/中文.masta');
    assert.deepEqual(await readFile(source), bytes);
    assert.deepEqual(await readFile(copy), Buffer.concat([Buffer.from([0xef,0xbb,0xbf]), bytes]));
    await writeFile(copy, Buffer.from([0xff]));
    await assert.rejects(promisify(execFile)(ps, ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned',
      '-EncodedCommand', Buffer.from(command, 'utf16le').toString('base64')], { windowsHide: true }), /must be UTF-8/);
  } finally {
    if (dir.startsWith(join(tmpdir(), 'gearbot-encoding-test-'))) await rm(dir, { recursive: true, force: true });
  }
});

test('spline envelopes follow shaft geometry, including solid external spline', () => {
  const sections = [{ start: 0, end: 50, outerStart: 41.27, outerEnd: 41.27, innerStart: 0, innerEnd: 0 }];
  const data = { startMm: 11.52, lengthMm: 20.12, majorMm: 30.175, minorMm: 27.94 };
  assert.equal(splineEnvelope({ ...data, kind: 'internalSpline' }, sections).nonContactingDiameterMm, 41.27);
  assert.equal(splineEnvelope({ ...data, kind: 'externalSpline' }, sections).nonContactingDiameterMm, 0);
  assert.equal(splineEnvelope({ ...data, kind: 'externalSpline', nonContactingDiameterMm: 10 }, sections).nonContactingDiameterMm, 10);
  assert.throws(() => splineEnvelope({ ...data, kind: 'internalSpline', nonContactingDiameterMm: 25 }, sections), /包络冲突/);
});

test('reopened wrong spline envelope cannot pass geometry checks', () => {
  const spline = { startMm: 1, lengthMm: 10, teeth: 27, moduleMm: 1, pitchMm: 27, pressureDeg: 45,
    majorMm: 30, minorMm: 27, formMm: 29, pinMm: 2, effectiveMm: 1.8, actualMm: 2,
    nonContactingDiameterMm: 41.27 };
  const review = { items: [{ kind: 'internalSpline', source: 'drawing', spline }] };
  const actual = { ...spline, kind: 'internalSpline', source: 'drawing', native: true, mounted: true, statusErrors: [] };
  assert.equal(compareMastaRequirements(review, { splines: [actual] })[0].passed, true);
  assert.equal(compareMastaRequirements(review, { splines: [{ ...actual, nonContactingDiameterMm: 34.4082 }] })[0].passed, false);
});

test('custom builder must be frozen and cannot change after review', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gearbot-builder-test-'));
  try {
    await writeFile(join(dir, 'builder.ps1'), '# original');
    const args = { sources: [], checks: [{ requirement: 'one shaft', source: 'user', target: 'shaft', field: 'count', expected: 1 }], unresolved: [] };
    const empty = await prepareMastaAssembly(dir, args, [], undefined, '');
    await assert.rejects(runMastaAssembly(dir, { script: 'builder.ps1' }, empty), /冻结清单/);
    const review = await prepareMastaAssembly(dir, { ...args, sources: ['builder.ps1'] }, [], undefined, '');
    await writeFile(join(dir, 'builder.ps1'), '# changed');
    await assert.rejects(runMastaAssembly(dir, { script: 'builder.ps1' }, review), /冻结清单/);
    await assert.rejects(runMastaAssembly(dir, { script: 'builder.ps1', model: 'input.masta' }, review), /请选择/);
  } finally { await rm(dir, { recursive: true, force: true }); }
});

test('load actual user skill and references; never silently substitute missing skill', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gearbot-skill-test-'));
  try {
    await mkdir(join(dir, 'references'));
    await writeFile(join(dir, 'SKILL.md'), 'user skill');
    await writeFile(join(dir, 'references', 'rules.md'), 'revision 1');
    await writeFile(join(dir, 'settings.json'), JSON.stringify({ mastaSkillPath: join(dir, 'SKILL.md'), model: 'engineering-model' }));
    assert.equal((await readSettings(dir, 'unused')).model, 'engineering-model');
    const before = await skillSnapshot(join(dir, 'SKILL.md'));
    await writeFile(join(dir, 'references', 'rules.md'), 'revision 2');
    assert.notDeepEqual(await skillSnapshot(join(dir, 'SKILL.md')), before);
    await writeFile(join(dir, 'settings.json'), JSON.stringify({ mastaSkillPath: join(dir, 'missing.md') }));
    const settings=await readSettings(dir, join(dir, 'SKILL.md'));
    await assert.rejects(loadSkill(settings.skillPath), /ENOENT/);
  } finally { await rm(dir, { recursive: true, force: true }); }
});

test('long checks file keeps every field and recognizes indexed API properties', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gearbot-checks-test-'));
  try {
    await writeFile(join(dir, 'builder.ps1'), '# fixture');
    const checks = Array.from({ length: 450 }, (_, index) => ({
      requirement: 'section ' + index, source: 'drawing', target: 'shaft', object: 'Shaft',
      field: 'ActiveDefinition.DesignShaftSections[' + index + '].Left.Offset', expected: index / 1000, tolerance: 1e-8,
    }));
    await writeFile(join(dir, 'checks.json'), JSON.stringify({ checks }));
    const review = await prepareMastaAssembly(dir, { sources: ['builder.ps1'], checksFile: 'checks.json', unresolved: [] }, [], undefined, '');
    assert.equal(review.checks.length, 450);
    assert.equal(review.checks[449].field, 'ActiveDefinition.DesignShaftSections.449.Left.Offset');
    assert.equal(review.inputs.some(f => f.path === 'checks.json'), true);
    await writeFile(join(dir, 'checks.json'), '[]');
    await assert.rejects(runMastaAssembly(dir, { script: 'builder.ps1' }, review), /源资料已变更/);
  } finally { await rm(dir, { recursive: true, force: true }); }
});

test('a single external spline selects general API instead of inventing a mating part', async () => {
  const dir=await mkdtemp(join(tmpdir(),'gearbot-single-spline-test-'));
  try {
    await mkdir(join(dir,'资料'));
    // Minimal bytes exercise source-clue routing, not a visual PDF acceptance test.
    await writeFile(join(dir,'资料','source.pdf'),'%PDF-1.4\n(external spline)\n%%EOF');
    const requirements=[
      {name:'length',source:'page 1',kind:'length',mm:220,minMm:220,maxMm:220},
      {name:'diameter',source:'page 1',kind:'diameter',mm:75,minMm:75,maxMm:75,section:1,field:'outerStart',positionMm:0},
      {name:'external spline',source:'page 1',kind:'externalSpline',spline:{startMm:140,lengthMm:60,teeth:40,moduleMm:2,pitchMm:80,pressureDeg:30,majorMm:84,minorMm:75,formMm:76,pinMm:4,effectiveMm:3.2,actualMm:3.1}},
    ];
    const review=await reviewMastaRequirements(dir,{sourcePdf:'source.pdf',requirements},{request:'Model the single external spline geometry',attachments:['source.pdf']});
    assert.equal(review.next?.execution,'run_masta_assembly.script');
    assert.ok(review.blocked.some(x=>x.code==='SPECIALIZED_TOOL_LIMIT'));
    assert.equal(review.items.filter(x=>x.kind==='internalSpline').length,0);
    requirements[2].spline.effectiveMm=3.0;
    const conflict=await reviewMastaRequirements(dir,{sourcePdf:'source.pdf',requirements},{request:'Model the single external spline geometry',attachments:['source.pdf']});
    assert.equal(conflict.next,undefined);
    assert.ok(conflict.blocked.some(x=>x.code==='REQUIREMENT_CONFLICT'));
  } finally { if(dir.startsWith(join(tmpdir(),'gearbot-single-spline-test-')))await rm(dir,{recursive:true,force:true}); }
});

test('source component counts are retained and unresolved topology cannot execute', async () => {
  const dir=await mkdtemp(join(tmpdir(),'gearbot-coverage-test-'));
  try {
    await writeFile(join(dir,'source.txt'),'共3根轴，6只轴承，4个齿轮，2个齿轮副。');
    const review=await prepareMastaAssembly(dir,{sources:['source.txt'],checks:[{
      requirement:'shaft length',source:'source.txt',target:'shaft',object:'input',field:'Length',expected:0.36,tolerance:1e-8,
    }],unresolved:['输出轴外支承身份尚未明确']},[],undefined,'Build the supplied assembly');
    assert.deepEqual(Object.fromEntries(review.checks.filter(c=>c.field==='count').map(c=>[c.target,c.expected])),
      {shaft:3,bearing:6,gear:4,gearSet:2});
    await assert.rejects(runMastaAssembly(dir,{script:'builder.ps1'},review),/先完成本轮轴系需求核对/);
  } finally {if(dir.startsWith(join(tmpdir(),'gearbot-coverage-test-')))await rm(dir,{recursive:true,force:true});}
});
