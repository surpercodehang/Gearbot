import { createReadStream } from 'node:fs';
import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { gzipSync } from 'node:zlib';
import { MeshoptSimplifier } from './viewer-vendor/meshopt-simplifier.mjs';

const [directory,hash]=process.argv.slice(2);
const {parts,api,pairs,wholeReason}=JSON.parse(await readFile(join(directory,'parts.json'),'utf8'));
await MeshoptSimplifier.ready;
const pack=a=>Buffer.from(a.buffer,a.byteOffset,a.byteLength).toString('base64');

async function packPart(part){
  const vertices=[], faces=[], byVertex=new Map();
  const stream=createReadStream(join(directory,part.file),{encoding:'utf8'});
  let closed=false;
  const lines=createInterface({input:stream,crlfDelay:Infinity});
  try {
    for await(const raw of lines){
      const line=raw.trim();
      if(line.startsWith('endsolid'))closed=true;
      if(!line.startsWith('vertex '))continue;
      const key=line.slice(7).trim();
      let id=byVertex.get(key);
      if(id===undefined){
        const point=key.split(/\s+/).map(Number);
        if(point.length!==3||!point.every(Number.isFinite))throw Error('Invalid native vertex');
        id=vertices.length/3;byVertex.set(key,id);vertices.push(...point);
      }
      faces.push(id);
    }
  } finally {lines.close();stream.destroy()}
  if(!closed||!faces.length||faces.length%3)throw Error('Incomplete native geometry');
  const xyz=Float32Array.from(vertices);
  let indices=Uint32Array.from(faces);
  const budget={shaft:12000,bearing:12000,disc:12000,gear:Math.max(17000,330*(part.teeth||0)),assembly:220000}[part.kind];
  if(indices.length>3*budget){
    [indices]=MeshoptSimplifier.simplify(indices,xyz,3,3*budget,.0009);
  }
  const [remap,count]=MeshoptSimplifier.compactMesh(indices);
  const positions=new Float32Array(count*3);
  // Transform component-local metres to the native assembly's millimetres.
  for(let i=0;i<remap.length;i++){
    const target=remap[i];
    if(target===0xffffffff)continue;
    for(let k=0;k<3;k++)positions[target*3+k]=1000*(part.position[k]+part.x[k]*xyz[3*i]+part.y[k]*xyz[3*i+1]+part.z[k]*xyz[3*i+2]);
  }
  if(!positions.length||!positions.every(Number.isFinite))throw Error('Invalid assembly placement');
  delete part.file;
  return {...part,positions:pack(positions),indices:pack(indices)};
}
const meshes=[];
for(const p of parts)meshes.push(await packPart(p));
await writeFile(join(directory,'preview.json.gz'),gzipSync(JSON.stringify({schema:1,hash,api,parts:meshes,pairs,wholeReason}),{level:4}));
