// A single-sided spline must not require inventing a mating component.
import fs from 'node:fs/promises';
import { join, isAbsolute } from 'node:path';
import { prepareMastaAssembly, runMastaAssembly } from '../src/masta-assembly.mjs';
const cwd=process.argv[2];
if(!cwd||!isAbsolute(cwd))throw new Error('An absolute isolated output directory is required');
await fs.mkdir(cwd,{recursive:true});
const spec={purpose:'SYNTHETIC GEOMETRY REGRESSION; no load or manufacturing acceptance',shaft:'fixture_shaft',gear:'single_external',
  lengthMm:220,diameterMm:75,teeth:40,moduleMm:2,pressureDeg:30,startMm:140,endMm:200,tipMm:84,rootMm:75,thicknessMm:Math.PI};
const checks=[];
const add=(target,object,field,expected,tolerance=1e-8)=>checks.push({target,object,field,expected,tolerance,requirement:field,source:'source.json'});
for(const [target,n] of [['shaft',1],['gear',1],['gearSet',1],['mesh',0],['connector',0],['bearing',0]])add(target,undefined,'count',n,0);
add('shaft',spec.shaft,'Length',0.22);add('shaft',spec.shaft,'ActiveDefinition.DesignShaftSections.0.Left.OuterDiameter',0.075);
for(const [field,value] of [['mountedShaft',spec.shaft],['station',0.17],['NumberOfTeeth',40],['FaceWidth',0.06],
  ['CylindricalGearDesign.InternalExternal','External'],['CylindricalGearDesign.NormalModule',0.002],
  ['CylindricalGearDesign.LeftFlank.NormalPressureAngle',Math.PI/6],['CylindricalGearDesign.TipDiameter.Value',0.084],
  ['CylindricalGearDesign.RootDiameter.Value',0.075],['CylindricalGearDesign.FinishedToothThicknessSpecification.NormalThickness.NominalZeroBacklash.Value',Math.PI/1000]])add('gear',spec.gear,field,value);
await fs.writeFile(join(cwd,'source.json'),JSON.stringify({spec,checks},null,2));
await fs.writeFile(join(cwd,'builder.ps1'),`param([string]$OutputModel,[string]$ProjectDirectory)
$s=(Get-Content -LiteralPath (Join-Path $ProjectDirectory 'source.json') -Raw -Encoding UTF8 | ConvertFrom-Json).spec
$d=New-Object SMT.MastaAPI.SystemModel.Design
try {
 $shaft=$d.RootAssembly.AddShaft(($s.lengthMm/1000),($s.diameterMm/1000),0,$s.shaft)
 $gear=Add-MastaStraightSplineGeometry -Design $d -Shaft $shaft -Name $s.gear -Internal $false -Teeth $s.teeth -ModuleMm $s.moduleMm -PressureDeg $s.pressureDeg -StartMm $s.startMm -EndMm $s.endMm -TipDiameterMm $s.tipMm -RootDiameterMm $s.rootMm -NormalToothThicknessMm $s.thicknessMm
 $status=$d.Save($OutputModel,$false)
 if($status.ErrorCount){throw 'Native save failed'}
} finally {$d.Dispose()}
$r=New-Object SMT.MastaAPI.SystemModel.Design ($OutputModel)
try {
 $r.MastaSettings.ScriptingSetup.ImageWidth=1600;$r.MastaSettings.ScriptingSetup.ImageHeight=900
 $im=$r.RootAssembly.ThreeDIsometricView.ToImage()
 try {$im.Save((Join-Path $ProjectDirectory 'native-3d.png'),[Drawing.Imaging.ImageFormat]::Png)} finally {$im.Dispose()}
} finally {$r.Dispose()}
`,'utf8');
const review=await prepareMastaAssembly(cwd,{sources:['source.json','builder.ps1'],checksFile:'source.json',unresolved:[]},[],undefined,'Create only the specified single external spline geometry. No mating component.');
const result=await runMastaAssembly(cwd,{script:'builder.ps1',licenceModules:['MC101']},review);
await fs.writeFile(join(cwd,'result.json'),JSON.stringify(result,null,2));
console.log(JSON.stringify({state:result.state,checked:result.checked,counts:result.counts,errors:result.errors,stage:result.stage,position:result.position}));
if(result.state!=='verified')process.exitCode=1;
