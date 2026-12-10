import test from 'node:test';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
const runtime=fileURLToPath(new URL('../src/masta-runtime.ps1',import.meta.url));
async function ps(body){
 const command="$ErrorActionPreference='Stop'; . '"+runtime.replaceAll("'","''")+"'; "+body;
 const {stdout}=await promisify(execFile)(join(process.env.WINDIR,'System32/WindowsPowerShell/v1.0/powershell.exe'),['-NoProfile','-NonInteractive','-ExecutionPolicy','RemoteSigned','-EncodedCommand',Buffer.from(command,'utf16le').toString('base64')],{windowsHide:true});
 return JSON.parse(stdout);
}
test('component errors and root warnings survive an empty Design.Status', {skip:process.platform!=='win32'}, async()=>{
 const r=await ps(`
 function S($e,$w){[pscustomobject]@{ErrorCount=$e;WarningCount=$w;Errors=@();Warnings=@()}}
 $d=[pscustomobject]@{Status=(S 0 0);RootAssembly=[pscustomobject]@{Status=(S 0 3)}}
 $p=[pscustomobject]@{Status=(S 2 4);FullNameWithoutRootName='Gear/part'}
 Get-MastaNativeStatus $d @($p) | ConvertTo-Json -Depth 8 -Compress`);
 assert.equal(r.errors,2);assert.equal(r.warnings,3);
 assert.equal(r.design.errors,0);assert.equal(r.root.warnings,3);assert.equal(r.components[0].errors,2);
});
test('pin-derived nominal thickness round trips for odd/even internal/external splines', {skip:process.platform!=='win32'},async()=>{
 // Independent forward involute solution generates measurements for multiple
 // geometries; the PowerShell inverse must recover the original thickness.
 const cases=[];
 for(const internal of [false,true])for(const z of [27,40,41]){
  const m=2.1,alpha=Math.PI/6,pin=3.9,thickness=Math.PI*m*0.48,d=z*m,db=d*Math.cos(alpha),inv=x=>Math.tan(x)-x;
  const target=internal?(Math.PI*m-thickness)/d-pin/db+inv(alpha):thickness/d+pin/db+inv(alpha)-Math.PI/z;
  let lo=0,hi=Math.PI/2-1e-8;for(let i=0;i<100;i++){const mid=(lo+hi)/2;if(inv(mid)<target)lo=mid;else hi=mid;}
  const centre=db*(z%2?Math.cos(Math.PI/(2*z)):1)/Math.cos((lo+hi)/2);
  cases.push({internal,z,m,angle:30,pin,measurement:centre+(internal?-pin:pin),thickness});
 }
 const input=JSON.stringify(cases).replaceAll("'","''");
 const r=await ps(`$cases='${input}' | ConvertFrom-Json; @($cases | ForEach-Object { Get-MastaStraightSplineReferenceThickness -Internal $_.internal -Teeth $_.z -ModuleMm $_.m -PressureDeg $_.angle -PinDiameterMm $_.pin -MeasurementMm $_.measurement }) | ConvertTo-Json -Compress`);
 r.forEach((value,i)=>assert.ok(Math.abs(value-cases[i].thickness)<1e-10));
 await assert.rejects(ps('Get-MastaStraightSplineReferenceThickness -Internal $false -Teeth 27 -ModuleMm 2 -PressureDeg 30 -PinDiameterMm 3 -MeasurementMm 1'),/incompatible/);
});
