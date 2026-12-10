'use strict';
const $=id=>document.getElementById(id);
const make = (tag, text='', cls='') => {
  const el=document.createElement(tag);
  el.textContent=text;
  if (cls) el.className=cls;
  return el;
};
const fmt = n => Number(n.toFixed(4)).toString();

const view=$('view'),info=$('info'),hover=$('hovercard'),meshes=[];
const colors={shaft:0x8496a7,bearing:0x687b90,gear:0xa69475,disc:0x9b8ca6};
const kindLabels={shaft:'轴',gear:'齿轮',bearing:'轴承',disc:'参考盘',assembly:'整机装配'};
let A,renderer,camera,scene,raycaster,selected=null,orbit,fitWidth=0,fitHeight=0,distance,canvasWidth=0,canvasHeight=0;
function bytes(s){
  return Uint8Array.from(atob(s),c=>c.charCodeAt(0)).buffer;
}
const asView=(v,scale=1)=>new THREE.Vector3(v[2]*scale,v[1]*scale,-v[0]*scale);
let rememberedSegment=null;
function configureShaftBand(mesh,part){
  // One station in millimetres per native vertex. Both renderers interpolate it across the triangle.
  const xyz=mesh.geometry.attributes.position,stations=new Float32Array(xyz.count);
  for(let i=0;i<stations.length;i++)stations[i]=(xyz.getX(i)-part.origin.x)*part.axis.x+
    (xyz.getY(i)-part.origin.y)*part.axis.y+(xyz.getZ(i)-part.origin.z)*part.axis.z;
  mesh.geometry.setAttribute('shaftStation',new THREE.BufferAttribute(stations,1));
  const limits=new THREE.Vector2(1,0),accent=new THREE.Color(0xec853e);
  mesh.userData.band=limits;
  mesh.material.onBeforeCompile=shader=>{
    shader.uniforms.gearBotBand={value:limits};shader.uniforms.gearBotAccent={value:accent};
    shader.vertexShader='attribute float shaftStation; varying float gearBotStation;\n'+shader.vertexShader.replace('#include <begin_vertex>','#include <begin_vertex>\ngearBotStation=shaftStation;');
    shader.fragmentShader='varying float gearBotStation; uniform vec2 gearBotBand; uniform vec3 gearBotAccent;\n'+shader.fragmentShader.replace('#include <color_fragment>','#include <color_fragment>\nif(gearBotStation>=gearBotBand.x && gearBotStation<=gearBotBand.y) diffuseColor.rgb=gearBotAccent;');
  };
}
function markSection(p,idx){
  const mesh=meshes[selected],section=p.sections?.[idx];if(!section||!mesh?.userData.band)return;
  mesh.userData.band.set(section.start-.0001,section.end+.0001);draw();
}
function focusSection(p,idx){
  const s=p.sections?.[idx];if(!s||!orbit||!camera)return;
  const point=p.origin.clone().addScaledVector(p.axis,(s.start+s.end)/2);
  const right=new THREE.Vector3().setFromMatrixColumn(camera.matrixWorld,0),up=new THREE.Vector3().setFromMatrixColumn(camera.matrixWorld,1);
  orbit.panX=point.dot(right);orbit.panY=point.dot(up);
  const targetSpan=Math.max(s.end-s.start,s.odStart,s.odEnd,1)*1.5;
  orbit.zoom=Math.max(1,Math.min(12,Math.min(fitHeight/.77,fitWidth/.82)/targetSpan));resize();
}
function restoreRevisionFocus(data){
  if(!data)return;
  const i=A.parts.findIndex(p=>p.id===data.part);if(i<0)return;
  const v=data.orbit;
  if(v&&['yaw','pitch','roll','panX','panY','zoom'].every(k=>Number.isFinite(v[k]))&&v.zoom>=.55&&v.zoom<=12){
    if(['upright','wide'].includes(data.angle))$('angle-picker').value=data.angle;
    orbit={...v};fit();resize();
  }
  const idx=Number.isInteger(data.segment)&&A.parts[i].sections?.[data.segment]?data.segment:null;
  select(i,idx);
  if(idx!==null){
    const proof=make('button','查看本次复载记录','cta');proof.id='revision-proof';proof.onclick=()=>$('audit-open').click();info.append(proof);
    info.prepend(make('p','已复载 · 第 '+(idx+1)+' 轴段','source-note'));
  }
}
function parentShaft(part){return part.kind==='shaft'?part:A.parts.find(p=>p.id===part.shaft)}
function segAt(point,shaft){
  const station=point.clone().sub(shaft.origin).dot(shaft.axis);
  const k=shaft.sections.findIndex(s=>station<=s.end+1e-5);
  return k<0?shaft.sections.length-1:k;
}
function isolatedProfile(part){
  return part.kind==='gear' && A.pairs?.some(pair=>pair.gears.length===1&&pair.gears[0]===part.id&&!pair.distances.length);
}
function partLabel(part){
  if(!isolatedProfile(part))return kindLabels[part.kind]||part.type;
  return ({Internal:'独立内齿形',External:'独立外齿形'})[part.toothing]||'独立齿形';
}
function ownerSegment(p){
  const shaft=A.parts.find(s=>s.kind==='shaft'&&s.id===p.shaft);
  if(!shaft?.sections?.length)return;
  return {shaft,index:segAt(p.origin,shaft)};
}
function ownerButton(p){
  const owner=ownerSegment(p);if(!owner)return;
  const button=make('button','编辑安装轴段','cta');button.type='button';button.onclick=()=>engineering.open(A.parts.indexOf(owner.shaft),owner.index);return button;
}
function readRows(part){
  const rows=[['类型',partLabel(part)]];
  const dimension=(key,label)=>{if(Number.isFinite(part[key]))rows.push([label,fmt(part[key]*1000)+' mm'])};
  if(part.shaft)rows.push(['安装轴',part.shaft]);
  if(part.sections?.length)rows.push(['轴段',String(part.sections.length)]);
  if(part.material)rows.push(['材料',part.material]);
  if(part.designation)rows.push(['型号',part.designation]);
  if(part.catalogue)rows.push(['目录',part.catalogue],['安装方向',part.orientation||'—']);
  if(part.dynamicRating>0)rows.push(['基本额定动载荷 C',fmt(part.dynamicRating/1000)+' kN']);
  if(part.housing)rows.push(['外圈连接',part.housing]);
  if(part.pair)rows.push([isolatedProfile(part)?'原生齿形组':'齿轮副',part.pair]);
  if(Number.isFinite(part.pressure))rows.push(['法向压力角',fmt(part.pressure*180/Math.PI)+'°'],['螺旋角',fmt(part.helix*180/Math.PI)+'°']);
  if(part.teeth)rows.push(['齿数',String(part.teeth)]);
  dimension('length','模型总长');dimension('width','宽度');dimension('modulus','法向模数');dimension('bore','内径');dimension('outer','外径');
  if(part.kind!=='assembly')rows.push(['安装坐标 XYZ / mm',part.position.map(n=>fmt(n*1000)).join(' / ')]);
  rows.push(['来源','MASTA '+A.api+' 复载'],['模型版本',A.hash.slice(0,8)]);
  return rows;
}
function defaultOrbit() {
  const upright=$('angle-picker').value==='upright';
  const roll=upright?1.21:0;
  const orientation=new THREE.Vector3(Math.sin(-.65)*Math.cos(.45),Math.sin(.45),Math.cos(-.65)*Math.cos(.45));
  orientation.applyAxisAngle(new THREE.Vector3(0,0,1),-roll);
  return {yaw:Math.atan2(orientation.x,orientation.z),pitch:Math.asin(orientation.y),roll,zoom:1,panX:0,panY:0};
}
function orientCamera(){
  camera.up.set(-Math.sin(orbit.roll),Math.cos(orbit.roll),0);
  camera.position.set(Math.sin(orbit.yaw)*Math.cos(orbit.pitch),Math.sin(orbit.pitch),Math.cos(orbit.yaw)*Math.cos(orbit.pitch))
    .applyAxisAngle(new THREE.Vector3(0,0,1),orbit.roll).multiplyScalar(distance);
  camera.lookAt(0,0,0);camera.updateMatrixWorld();
}
function draw(){if(renderer && camera) renderer.render(scene,camera)}
function unhover(){hover.hidden=true}
function baseColor(p){return colors[p.kind] ?? 0x8b97a4}
function resize(){
  if(!renderer || !A || !fitWidth)return;
  const w=view.clientWidth,h=view.clientHeight;
  if(w<=0||h<=0)return;
  if(w!==canvasWidth||h!==canvasHeight){renderer.setSize(w,h,false);canvasWidth=w;canvasHeight=h}
  $('scale').textContent=Math.round(orbit.zoom*100)+'%';
  $('minus').disabled=orbit.zoom<=.55;
  $('plus').disabled=orbit.zoom>=12;
  const ratio=w/h,span=Math.max(fitWidth/(ratio*.82),fitHeight/.77)/orbit.zoom;
  Object.assign(camera,{left:-span*ratio,right:span*ratio,top:span,bottom:-span});
  camera.updateProjectionMatrix();
  orientCamera();
  const offset=new THREE.Vector3().setFromMatrixColumn(camera.matrixWorld,0).multiplyScalar(orbit.panX)
    .addScaledVector(new THREE.Vector3().setFromMatrixColumn(camera.matrixWorld,1),orbit.panY);
  camera.position.add(offset);camera.lookAt(offset);camera.updateMatrixWorld();draw();
}
function fit(){
  orientCamera();
  const right=new THREE.Vector3().setFromMatrixColumn(camera.matrixWorld,0);
  const up=new THREE.Vector3().setFromMatrixColumn(camera.matrixWorld,1);
  fitWidth=fitHeight=0;
  for(const m of meshes){
    const coords=m.geometry.attributes.position.array;
    for(let k=0;k<coords.length;k+=3){
      const x=coords[k],y=coords[k+1],z=coords[k+2];
      fitWidth=Math.max(fitWidth,Math.abs(x*right.x+y*right.y+z*right.z));
      fitHeight=Math.max(fitHeight,Math.abs(x*up.x+y*up.y+z*up.z));
    }
  }
}

function hit(ev){
  const bounds=renderer.domElement.getBoundingClientRect();
  raycaster.setFromCamera(new THREE.Vector2((ev.clientX-bounds.left)*2/bounds.width-1,1-(ev.clientY-bounds.top)*2/bounds.height),camera);
  return raycaster.intersectObjects(meshes,false)[0];
}
function svgEl(name,attrs){
  const node=document.createElementNS('http://www.w3.org/2000/svg',name);
  for(const [key,value] of Object.entries(attrs))node.setAttribute(key,value);
  return node;
}
function sectionDiagram(shaft,idx){
  const sec=shaft.sections[idx],sections=shaft.sections;
  const start=sections[0].start,end=sections.at(-1).end,maxOD=Math.max(...sections.flatMap(s=>[s.odStart,s.odEnd]));
  const X=z=>8+(z-start)*309/(end-start),Y=d=>25*d/maxOD;
  const svg=svgEl('svg',{viewBox:'0 0 330 64',role:'img','aria-label':shaft.name+'纵剖面，高亮第 '+(idx+1)+' 段'});
  const outer=[],inner=[];
  for(const s of sections){
    outer.push([X(s.start),Y(s.odStart)],[X(s.end),Y(s.odEnd)]);
    inner.push([X(s.start),Y(s.idStart)],[X(s.end),Y(s.idEnd)]);
  }
  for(const sign of [-1,1]){
    const points=[...outer,...inner.slice().reverse()].map(([x,y])=>x+','+(32+sign*y)).join(' ');
    svg.append(svgEl('polygon',{points,fill:'#cbd4de',stroke:'#596a7a','stroke-width':.9}));
  }
  svg.append(svgEl('rect',{x:X(sec.start),y:4,width:Math.max(2,X(sec.end)-X(sec.start)),height:56,fill:'#df712d',opacity:.40}),
    svgEl('line',{x1:3,x2:325,y1:32,y2:32,stroke:'#70808a','stroke-dasharray':'3 3'}));
  return svg;
}
function sectionMetrics(s){
  const range=(a,b)=>Math.abs(a-b)<.00001?fmt(a):fmt(a)+' → '+fmt(b);
  const line=make('div','','metrics');
  for(const t of ['轴向 Z'+' '+fmt(s.start)+'–'+fmt(s.end),'段长 '+fmt(s.end-s.start),'外径 Ø'+range(s.odStart,s.odEnd),
    s.idStart===0&&s.idEnd===0?'实心':'内径 Ø'+range(s.idStart,s.idEnd)]) line.append(make('span',t));
  return line;
}
function sectionPreview(ev,pick){
  const part=A.parts[pick.object.userData.idx],shaft=parentShaft(part);
  if(!shaft?.sections?.length){unhover();return}
  const idx=segAt(pick.point,shaft),key=shaft.id+'-'+idx;
  if(hover.dataset.seg!==key){
    hover.dataset.seg=key;
    hover.replaceChildren(make('strong',shaft.name+' · 第 '+(idx+1)+' 轴段 · mm'),sectionDiagram(shaft,idx),sectionMetrics(shaft.sections[idx]));
  }
  hover.hidden=false;
  const r=view.getBoundingClientRect(),w=hover.offsetWidth,h=hover.offsetHeight;
  let x=ev.clientX-r.left+15,y=ev.clientY-r.top+15;
  if(x+w>r.width-7)x=ev.clientX-r.left-w-12;
  if(y+h>r.height-7)y=ev.clientY-r.top-h-12;
  hover.style.left=Math.max(5,x)+'px';hover.style.top=Math.max(5,y)+'px';
}
function table(rows){
  const dl=make('dl');
  for(const [key,value] of rows){
    const row=make('div');row.append(make('dt',key),make('dd',value));dl.append(row);
  }
  return dl;
}
function parameterSummary(part) {
  const fields={
    shaft:['模型总长','轴段'],gear:['齿数','法向模数','宽度'],
    bearing:['内径','外径','宽度'],assembly:['来源']
  }[part.kind] || [];
  const parameters=new Map(part.rows);
  const values=fields.filter(label=>parameters.has(label)).map(label=>label+' '+parameters.get(label));
  return values.join(' · ') || '—';
}

function showInventory() {
  const body=$('component-rows');
  A.parts.forEach((part,index)=>{
    const row=document.createElement('tr');
    const cell=document.createElement('td');
    const button=make('button',part.name||part.id,'pick-part');
    button.type='button';
    button.title=part.id;
    button.setAttribute('aria-pressed','false');
    cell.append(button);
    const type=make('td','','part-kind');
    type.append(make('span',partLabel(part),'type-label'));
    const shaftName=part.shaft && A.parts.find(p=>p.id===part.shaft)?.name;
    row.append(cell,type,make('td',shaftName || part.shaft || '—','owner'),make('td',parameterSummary(part),'param'));
    row.addEventListener('click',()=>select(index));
    body.append(row);
  });
  $('inventory-total').textContent=String(A.parts.length);
  const inventory=$('inventory');
  inventory.addEventListener('toggle',()=>{
    if(inventory.open)markRow(selected,true);
  });
  inventory.open=window.innerHeight>=410;
  inventory.hidden=false;
}

function markRow(index,active) {
  if(index===null)return;
  const row=$('component-rows').rows[index];
  row.classList.toggle('active',active);
  row.querySelector('button').setAttribute('aria-pressed',String(active));
  if(active && $('inventory').open) {
    const scroller=row.closest('.table-scroll'),bounds=scroller.getBoundingClientRect(),rect=row.getBoundingClientRect();
    const top=bounds.top+row.closest('table').tHead.offsetHeight;
    if(rect.top<top)scroller.scrollTop+=rect.top-top;
    else if(rect.bottom>bounds.bottom)scroller.scrollTop+=rect.bottom-bounds.bottom;
  }
}

function select(i,segment=null){
  if(engineering.active && engineering.pending)return;
  if(engineering.active && i===null)return;
  if(i!==selected)rememberedSegment=null;
  if(i!==null&&A.parts[i].kind==='shaft'){segment=segment??rememberedSegment??0;rememberedSegment=segment}
  unhover();markRow(selected,false);selected=i;markRow(i,true);
  $('parts').value=i===null?'':String(i);
  meshes.forEach((m,k)=>{
    const band=m.userData.band;
    if(band)band.set(1,0);
    m.material.color.set(k===i&&!band?0xec853e:baseColor(A.parts[k]));
  });
  if(i!==null&&A.parts[i].kind==='shaft')markSection(A.parts[i],segment);
  info.replaceChildren();info.hidden=i===null;
  if(engineering.active){info.hidden=true;engineering.show(i,segment);draw();return}
  if(i===null){draw();return}
  const p=A.parts[i], close=make('button','×','close');
  close.setAttribute('aria-label','关闭详情');close.onclick=()=>select(null);
  info.append(close,make('h3',p.name),make('span',p.id,'id'));
  if(p.sections?.length){
    segment=segment??0;
    const block=make('div','','shaft-detail'), picker=make('select');
    picker.setAttribute('aria-label','查看轴段');
    p.sections.forEach((s,k)=>picker.add(new Option('第 '+(k+1)+' 段　'+fmt(s.start)+' 至 '+fmt(s.end)+' mm',String(k))));
    picker.value=String(segment);
    const sectionBody=make('div');
    const update=()=>{
      segment=Number(picker.value);rememberedSegment=segment;markSection(p,segment);
      const s=p.sections[segment];
      sectionBody.replaceChildren(sectionDiagram(p,segment),sectionMetrics(s));
      if(s.note)sectionBody.append(make('p',s.note,'source-note'));
    };
    picker.onchange=update;update();
    block.append(picker,sectionBody);info.append(block);
  }
  info.append(table(p.rows));
  const cite=make('button','引用到对话','cta');
  cite.onclick=()=>{parent.postMessage({type:'referencePart',part:p.id+(segment===null?'':' · 第 '+(segment+1)+' 轴段')},location.origin)};
  if(engineering.supports(p)){const edit=make('button','编辑参数','cta');edit.onclick=()=>engineering.open(i,segment);info.append(edit)}
  const owner=ownerButton(p);if(owner)info.append(owner);
  info.append(cite);draw();
}

// Draw the same native triangles when an embedded browser has no WebGL context.
// The camera, object picking, units, and part identifiers remain shared.
function softwareRenderer() {
  const canvas = document.createElement('canvas');
  const context = canvas.getContext('2d', {alpha:true});
  if (!context) throw Error('Canvas unavailable');
  let buffer, depth;
  const projected = new WeakMap();
  const clip = new THREE.Matrix4();
  function setSize(cssWidth,cssHeight) {
    const factor = Math.min(1,1000/Math.max(cssWidth,cssHeight));
    canvas.width = Math.max(1, Math.round(cssWidth*factor));
    canvas.height = Math.max(1, Math.round(cssHeight*factor));
    buffer = context.createImageData(canvas.width,canvas.height);
    depth = new Float32Array(canvas.width*canvas.height);
  }
  function render(scene,camera) {
    if (!buffer) return;
    const w=canvas.width, h=canvas.height, pixels=buffer.data;
    pixels.fill(0);depth.fill(Infinity);
    clip.multiplyMatrices(camera.projectionMatrix,camera.matrixWorldInverse);
    const e=clip.elements;
    for (const mesh of meshes) {
      const g=mesh.geometry, pos=g.attributes.position, normal=g.attributes.normal.array;
      let cached=projected.get(g);
      if (!cached) {
        cached={x:new Float32Array(pos.count),y:new Float32Array(pos.count),z:new Float32Array(pos.count),light:new Float32Array(pos.count)};
        for(let k=0;k<pos.count;k++) {
          const j=k*3;
          cached.light[k]=.66+.42*Math.max(-.65,normal[j]*.20+normal[j+1]*.78+normal[j+2]*.59);
        }
        projected.set(g,cached);
      }
      const {x,y,z,light}=cached, v=pos.array;
      for(let k=0;k<pos.count;k++) {
        const j=k*3,a=v[j],b=v[j+1],c=v[j+2];
        x[k]=(1+e[0]*a+e[4]*b+e[8]*c+e[12])*w/2;
        y[k]=(1-e[1]*a-e[5]*b-e[9]*c-e[13])*h/2;
        z[k]=e[2]*a+e[6]*b+e[10]*c+e[14];
      }
      const color=mesh.material.color.getHex(), red=color>>16,green=(color>>8)&255,blue=color&255;
      const ids=g.index.array,stations=g.attributes.shaftStation?.array,band=mesh.userData.band;
      const showBand=stations&&band.x<=band.y;
      for(let j=0;j<ids.length;j+=3){
        const a=ids[j],b=ids[j+1],c=ids[j+2];
        const x0=x[a],y0=y[a], abx=x[b]-x0,aby=y[b]-y0,acx=x[c]-x0,acy=y[c]-y0;
        const det=abx*acy-aby*acx;
        if(Math.abs(det)<.001)continue;
        const xmin=Math.max(0,Math.ceil(Math.min(x0,x[b],x[c])-.5));
        const xmax=Math.min(w-1,Math.floor(Math.max(x0,x[b],x[c])-.5));
        const ymin=Math.max(0,Math.ceil(Math.min(y0,y[b],y[c])-.5));
        const ymax=Math.min(h-1,Math.floor(Math.max(y0,y[b],y[c])-.5));
        for(let py=ymin;py<=ymax;py++){
          for(let px=xmin;px<=xmax;px++){
            const dx=px+.5-x0,dy=py+.5-y0;
            const u=(dx*acy-dy*acx)/det, q=(abx*dy-aby*dx)/det;
            if(u<0||q<0||u+q>1)continue;
            const d=z[a]+u*(z[b]-z[a])+q*(z[c]-z[a]), index=py*w+px;
            if(d>=depth[index])continue;
            depth[index]=d;
            const shade=light[a]+u*(light[b]-light[a])+q*(light[c]-light[a]), i=index*4;
            const station=showBand?stations[a]+u*(stations[b]-stations[a])+q*(stations[c]-stations[a]):0;
            const accent=showBand&&station>=band.x&&station<=band.y;
            pixels[i]=(accent?236:red)*shade;pixels[i+1]=(accent?133:green)*shade;pixels[i+2]=(accent?62:blue)*shade;pixels[i+3]=255;
          }
        }
      }
    }
    context.putImageData(buffer,0,0);
  }
  return {domElement:canvas,setSize,render};
}

async function load(){
  const q=new URLSearchParams(location.hash.slice(1));
  const resp=await fetch('projects/'+encodeURIComponent(q.get('project'))+'/model-preview',{
    method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:q.get('path'),hash:q.get('hash')})
  });
  if(!resp.ok){
    const e=await resp.json().catch(()=>({}));
    throw Error(e.state==='mastaReviewRequired'?'模型或来源文件已变更，需要重新核验。':e.state==='fileMissing'?'模型文件已移动或删除。':e.message||'无法生成预览，请重试。');
  }
  A=await resp.json();
  if(A.schema!==1||A.hash!==q.get('hash')||!A.parts?.length)throw Error('预览与选中的模型版本不一致。');
  scene=new THREE.Scene();camera=new THREE.OrthographicCamera();raycaster=new THREE.Raycaster();
  try{renderer=new THREE.WebGLRenderer({alpha:true,antialias:true});renderer.setPixelRatio(Math.min(devicePixelRatio,2));renderer.setClearColor(0,0)}
  catch{renderer=softwareRenderer()}
  const canvas=renderer.domElement;canvas.tabIndex=0;canvas.setAttribute('aria-label','已建成的 MASTA 三维模型');view.prepend(canvas);
  scene.add(new THREE.HemisphereLight(0xf5f8fd,0x899999,1.35));
  for(const [x,y,z,intensity] of [[100,330,230,2],[-180,120,-130,1.8],[0,-70,140,.6]]){
    const light=new THREE.DirectionalLight(0xffffff,intensity);light.position.set(x,y,z);scene.add(light);
  }
  const bounds=new THREE.Box3();
  for(const [i,p] of A.parts.entries()){
    const coords=new Float32Array(bytes(p.positions));
    for(let k=0;k<coords.length;k+=3){
      const x=coords[k];coords[k]=coords[k+2];coords[k+2]=-x;
    }
    const g=new THREE.BufferGeometry();g.setAttribute('position',new THREE.BufferAttribute(coords,3));
    g.setIndex(new THREE.BufferAttribute(new Uint32Array(bytes(p.indices)),1));g.computeBoundingBox();bounds.union(g.boundingBox);
    const m=new THREE.Mesh(g,new THREE.MeshStandardMaterial({color:baseColor(p),roughness:.4,metalness:.29,side:THREE.DoubleSide}));
    m.userData.idx=i;meshes.push(m);scene.add(m);p.rows=readRows(p);
    delete p.positions;delete p.indices;
    if(p.sections)for(const s of p.sections)for(const k of Object.keys(s))s[k]*=1000;
  }
  const center=bounds.getCenter(new THREE.Vector3());
  const radius=bounds.getSize(new THREE.Vector3()).length()/2;
  if(!Number.isFinite(radius)||radius<=0)throw Error('原生模型未导出可显示的实体。');
  distance=4*radius;camera.near=radius*.001;camera.far=radius*9;
  $('parts').add(new Option('零部件（'+meshes.length+'）',''));
  meshes.forEach((m,i)=>{
    const p=A.parts[i];p.origin=asView(p.position,1000).sub(center);p.axis=asView(p.z).normalize();
    m.geometry.translate(-center.x,-center.y,-center.z);m.geometry.computeVertexNormals();m.geometry.computeBoundingSphere();
    if(p.kind==='shaft')configureShaftBand(m,p);
    $('parts').add(new Option(p.name||p.id,String(i)));
  });
  showInventory();engineering.init();
  $('parts').onchange=e=>select(e.target.value===''?null:Number(e.target.value));
  orbit=defaultOrbit();fit();resize();
  new ResizeObserver(resize).observe(view);
  document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!document.querySelector('dialog[open]')){if(engineering.active)engineering.close();else select(null)}});
  $('hint').hidden=true;$('toolbar').hidden=false;$('parts').hidden=false;$('angle-picker').hidden=false;
  $('source-version').textContent='MASTA '+A.api;
  const counts={};
  for(const part of A.parts){const key=isolatedProfile(part)?'profile':part.kind;counts[key]=(counts[key]||0)+1}
  parent.postMessage({type:'previewReady',counts},location.origin);
  const fileButtons=[$('open-model-file'),$('download-model-file')];
  fileButtons.forEach((button,index)=>button.onclick=()=>{
    for(const item of fileButtons)item.disabled=true;
    $('file-action-status').textContent='';
    parent.postMessage({type:'modelFileAction',action:index?'download':'open'},location.origin);
  });
  window.addEventListener('message',event=>{
    if(event.origin!==location.origin || event.source!==parent || event.data?.type!=='fileActionResult')return;
    for(const item of fileButtons)item.disabled=false;
    $('file-action-status').textContent=event.data.message;
  });
  const pointers = new Map();
let mode = 'rotate';
let multiTouch = false;

function updateMode(next) {
  mode = next;
  $('rotate-tool').setAttribute('aria-pressed', String(mode === 'rotate'));
  $('pan-tool').setAttribute('aria-pressed', String(mode === 'pan'));
  unhover();
}

function panBy(dx, dy) {
  const rect = canvas.getBoundingClientRect();
  orbit.panX -= dx * (camera.right-camera.left)/rect.width;
  orbit.panY += dy * (camera.top-camera.bottom)/rect.height;
}

function magnify(factor, anchor) {
  const oldZoom = orbit.zoom;
  const next = Math.min(12, Math.max(.55, oldZoom * factor));
  if (anchor) {
    const rect = canvas.getBoundingClientRect();
    const fraction = 1 - oldZoom / next;
    orbit.panX += ((anchor.x - rect.left) / rect.width - .5) * (camera.right-camera.left) * fraction;
    orbit.panY += (.5 - (anchor.y - rect.top) / rect.height) * (camera.top-camera.bottom) * fraction;
  }
  orbit.zoom = next;
  unhover();
  resize();
}

function touchPair() {
  const [a,b] = Array.from(pointers.values());
  return {x:(a.x+b.x)/2, y:(a.y+b.y)/2, distance:Math.hypot(a.x-b.x,a.y-b.y)};
}

$('rotate-tool').onclick = () => updateMode('rotate');
$('pan-tool').onclick = () => updateMode('pan');
$('plus').onclick = () => magnify(1.25);
$('minus').onclick = () => magnify(1 / 1.25);
$('reset').onclick = () => {
  orbit = defaultOrbit();
  unhover();
  fit();
  resize();
};
$('angle-picker').onchange=()=>{select(null);$('reset').click()};
canvas.oncontextmenu = event => event.preventDefault();

canvas.addEventListener('pointerdown', event => {
  if (pointers.size >= 2 || (pointers.size && event.pointerType !== 'touch')) return;
  if (event.pointerType === 'mouse' && event.button > 2) return;
  unhover();
  canvas.setPointerCapture(event.pointerId);
  pointers.set(event.pointerId, {
    startX:event.clientX, startY:event.clientY, x:event.clientX, y:event.clientY,
    moved:false, pan:mode === 'pan' || event.shiftKey || event.button !== 0,
    allowPick:event.button === 0 && !event.shiftKey
  });
  if (pointers.size === 2) multiTouch = true;
});

canvas.addEventListener('pointermove', event => {
  const pointer = pointers.get(event.pointerId);
  if (!pointer) {
    if (pointers.size || selected !== null || event.pointerType === 'touch') return;
    const part = hit(event);
    if (part) sectionPreview(event, part);
    else unhover();
    return;
  }
  if (pointers.size === 2) {
    const before = touchPair();
    pointer.x = event.clientX; pointer.y = event.clientY;
    const after = touchPair();
    if (before.distance > 2 && after.distance > 2) {
      magnify(after.distance / before.distance, before);
      panBy(after.x-before.x, after.y-before.y);
      resize();
    }
    return;
  }
  if (!pointer.moved && Math.hypot(event.clientX-pointer.startX, event.clientY-pointer.startY) < 4) return;
  const dx = event.clientX-pointer.x, dy = event.clientY-pointer.y;
  pointer.x = event.clientX; pointer.y = event.clientY; pointer.moved = true;
  if (pointer.pan) panBy(dx,dy);
  else {
    orbit.yaw -= dx*.007;
    orbit.pitch = Math.max(-1.51, Math.min(1.51, orbit.pitch+dy*.007));
  }
  resize();
});

function finish(event, cancelled = false) {
  const pointer = pointers.get(event.pointerId);
  if (!pointer) return;
  const shouldPick = !cancelled && !multiTouch && !pointer.moved && pointer.allowPick;
  pointers.delete(event.pointerId);
  if (canvas.hasPointerCapture(event.pointerId)) canvas.releasePointerCapture(event.pointerId);
  if (!pointers.size) multiTouch = false;
  if (shouldPick) {
    const part = hit(event);
    const index=part?.object.userData.idx??null;
    const modelPart=index===null?null:A.parts[index];
    select(index, modelPart?.kind==='shaft'?segAt(part.point,modelPart):null);
  }
}
canvas.addEventListener('pointerup', event => finish(event));
canvas.addEventListener('pointercancel', event => finish(event,true));
canvas.addEventListener('lostpointercapture', event => finish(event,true));
canvas.addEventListener('pointerleave', unhover);
canvas.addEventListener('wheel', event => {
  event.preventDefault();
  const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? view.clientHeight : 1;
  magnify(Math.exp(Math.max(-1, Math.min(1, -event.deltaY*unit*.0015))), {x:event.clientX,y:event.clientY});
}, {passive:false});
canvas.addEventListener('keydown', event => {
  const directions = {ArrowLeft:[-35,0],ArrowRight:[35,0],ArrowUp:[0,-35],ArrowDown:[0,35]};
  if (directions[event.key]) {
    const [dx,dy] = directions[event.key];
    if(mode === 'pan' || event.shiftKey) panBy(dx,dy);
    else { orbit.yaw += dx*.004; orbit.pitch = Math.max(-1.51,Math.min(1.51,orbit.pitch+dy*.004)); }
    resize();
  } else if (event.key==='+' || event.key==='=') magnify(1.25);
  else if(event.key==='-') magnify(1/1.25);
  else if(event.key==='Home') $('reset').click();
  else return;
  event.preventDefault();
});

}
engineering.setupAudit();
$('retry').onclick=()=>location.reload();
load().catch(error=>{
  $('hint').hidden=false;$('load-status').textContent=error.message;
  $('retry').hidden=false;parent.postMessage({type:'previewFailed'},location.origin);
});
