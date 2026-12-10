// Opt-in native MASTA regression. Synthetic fixture values are never application defaults.
// Run: node tests/generality-native.mjs <absolute output directory> [case id]
import fs from 'node:fs/promises';
import { join, resolve, isAbsolute } from 'node:path';
import { prepareMastaAssembly, runMastaAssembly } from '../src/masta-assembly.mjs';

const output = process.argv[2];
if (!output || !isAbsolute(output)) throw new Error('An absolute regression output directory is required.');
const cases = [
  { id:'parallel-spur', beta:0, module:2, teeth:[30,70], offsets:[0,0], length:300, station:150 },
  { id:'offset-helical', beta:20, module:2, teeth:[20,40], offsets:[20,-30], length:320, station:170 },
  { id:'three-shaft-two-stage', beta:0, module:2, teeth:[30,60], offsets:[0,0,0], length:360, station:120 },
];
for (const item of cases.filter(x => !process.argv[3] || x.id === process.argv[3])) {
  const cwd = resolve(output,item.id);
  await fs.mkdir(cwd,{recursive:true});
  const distance = item.module*(item.teeth[0]+item.teeth[1])/(2*Math.cos(item.beta*Math.PI/180));
  const build = {
    shafts:item.offsets.map((zMm,i)=>({name:`shaft_${i+1}`,lengthMm:item.length,xMm:i<2?i*distance:distance+100,yMm:0,zMm,
      sections:[{start:0,end:item.length,outerStart:30,outerEnd:30,innerStart:0,innerEnd:0}]})),
    bearings:item.offsets.flatMap((_,i)=>[35,item.length-35].map((stationMm,j)=>({
      name:`bearing_${i+1}_${j+1}`,shaft:`shaft_${i+1}`,stationMm,catalogue:'SKF',designation:'6206',flipped:false,
    }))),
    gearPairs:[{name:'transmission',normalModuleMm:item.module,pressureDeg:20,helixDeg:item.beta,
      pinion:{name:'pinion',shaft:'shaft_1',stationMm:item.station-item.offsets[0],teeth:item.teeth[0],widthMm:20},
      wheel:{name:'wheel',shaft:'shaft_2',stationMm:item.station-item.offsets[1],teeth:item.teeth[1],widthMm:20}}],
  };
  if(item.offsets.length===3)build.gearPairs.push({name:'stage_two',normalModuleMm:2,pressureDeg:20,helixDeg:0,
    pinion:{name:'middle_pinion',shaft:'shaft_2',stationMm:240,teeth:30,widthMm:24},
    wheel:{name:'output_wheel',shaft:'shaft_3',stationMm:240,teeth:70,widthMm:24}});
  const checks = [];
  const add = (target,object,field,expected,tolerance=1e-8) => checks.push({
    target,object,field,expected,tolerance,requirement:`${object||target} ${field}`,source:'synthetic-requirements.json',
  });
  for (const [target,n] of [['shaft',item.offsets.length],['bearing',item.offsets.length*2],['gear',build.gearPairs.length*2],['gearSet',build.gearPairs.length],['mesh',build.gearPairs.length]]) add(target,undefined,'count',n,0);
  for(const s of build.shafts){add('shaft',s.name,'Length',item.length/1000);add('shaft',s.name,'Position.X',s.xMm/1000);add('shaft',s.name,'Position.Z',s.zMm/1000);}
  for (const b of build.bearings) {
    add('bearing',b.name,'Detail.Bore',0.030);add('bearing',b.name,'Detail.OuterDiameter',0.062);add('bearing',b.name,'Detail.Width',0.016);
    add('bearing',b.name,'mountedShaft',b.shaft,0);add('bearing',b.name,'station',b.stationMm/1000);
  }
  for (const g of build.gearPairs.flatMap(p=>[p.pinion,p.wheel])) {
    add('gear',g.name,'mountedShaft',g.shaft,0);add('gear',g.name,'station',g.stationMm/1000);
    const owner=build.shafts.find(s=>s.name===g.shaft);
    add('gear',g.name,'Position.Z',(owner.zMm+g.stationMm)/1000);add('gear',g.name,'ActiveGearDesign.NumberOfTeeth',g.teeth,0);
  }
  add('mesh','transmission/1','CentreDistance',distance/1000);
  if(item.offsets.length===3)add('mesh','stage_two/1','CentreDistance',0.1);
  const fixture={purpose:'SYNTHETIC GEOMETRY REGRESSION; not a customer design or load-rated product',case:item.id,build,checks};
  await fs.writeFile(join(cwd,'synthetic-requirements.json'),JSON.stringify(fixture,null,2));
  const review=await prepareMastaAssembly(cwd,{sources:['synthetic-requirements.json'],checksFile:'synthetic-requirements.json',unresolved:[]},[],undefined,'Create the synthetic assembly geometry specified by the frozen source; do not solve loads.');
  const result=await runMastaAssembly(cwd,{name:item.id,build,licenceModules:['MC101']},review);
  await fs.writeFile(join(cwd,'result.json'),JSON.stringify(result,null,2));
  console.log(JSON.stringify({case:item.id,state:result.state,checked:result.checked,counts:result.counts,stage:result.stage,errors:result.errors,failures:result.checks?.filter(c=>!c.passed).map(c=>({object:c.object,field:c.field,expected:c.expected,actual:c.actual})),position:result.position}));
  if(result.state!=='verified')process.exitCode=1;
}
