// All dimensions from the native preview are SI. The editor submits millimetres.
const keys = {start:'Left.Offset',end:'Right.Offset',odStart:'Left.OuterDiameter',odEnd:'Right.OuterDiameter',idStart:'Left.InnerDiameter',idEnd:'Right.InnerDiameter'};
const rad = Math.PI/180;
function requireValue(condition, message) { if (!condition) throw Error(message); }
function number(n,min,max,label) {
  requireValue(typeof n==='number' && Number.isFinite(n) && n>=min && n<=max,label+' 超出范围。');
  return n;
}
function name(value,label) {
  requireValue(typeof value==='string' && !!value.trim() && value.length<=100 && !/[\r\n\\/]/.test(value),label+' 无效。');
  return value.trim();
}
const dot=(a,b)=>a.reduce((v,n,i)=>v+n*b[i],0);
const delta=(a,b)=>a.map((n,i)=>n-b[i]);
const station=(p,s)=>dot(delta(p.position,s.position),s.z);
const near=(a,b)=>Math.abs(a-b)<1e-7;
export function planRevision(scene,edit) {
  const byId=new Map(scene.parts.map(p=>[p.id,p]));
  const part=byId.get(edit.part);
  const mode=edit.mode;
  const source=String(edit.basis??'').trim();
  requireValue(source.length>0 && source.length<=500,'请填写变更依据或图号、版本和标注位置。');
  requireValue(part && ['shaft','bearing','custom','gear','newPair'].includes(mode),'请选择可编辑的原生零件。');
  const op={mode,part:part.id};
  const checks=[],changes=[];
  function check(target,object,field,expected) {
    if(expected===null||expected===undefined)return;
    checks.push({target,object,field,expected,tolerance:typeof expected==='number'?1e-7:0,source,requirement:(object||target)+' · '+field});
  }
  function change(label,oldValue,newValue) {changes.push({label,oldValue,newValue});}
  const selectedPair=(scene.pairs||[]).find(p=>p.gears.includes(part.id));
  const isEditedGear=p=>mode==='gear' && selectedPair?.gears.includes(p.id);
  for(const p of byId.values()) {
    if(p.kind==='assembly')throw Error('此版本仅导出整机实体。请用原始资料或带可识别零件的模型进行参数修订。');
    check(p.kind,p.id,'exists',true);
    for(const [i,axis] of ['X','Y','Z'].entries())check(p.kind,p.id,'Position.'+axis,p.position[i]);
    if(p.shaft)check(p.kind,p.id,'mountedShaft',byId.get(p.shaft)?.name);
    if(p.kind==='shaft'){
      const sections=p.sections.map(s=>({...s}));
      if(mode==='shaft' && p.id===part.id){
        requireValue(Number.isInteger(edit.index) && sections[edit.index],'所选轴段不存在。');
        const s=sections[edit.index],next={};
        for(const k of Object.keys(keys))next[k]=number(edit.section?.[k],k==='start'||k==='end'?-1e6:0,1e6,'轴段尺寸')/1000;
        for(const side of ['Start','End'])requireValue(next['od'+side]>next['id'+side],'外径必须大于内径。');
        requireValue(next.end-next.start>=1e-6,'轴段长度必须为正。');
        if(edit.index>0)sections[edit.index-1].end=next.start;
        if(edit.index+1<sections.length)sections[edit.index+1].start=next.end;
        Object.assign(s,next);
        requireValue(sections.every(s=>s.end-s.start>=1e-6),'相邻轴段将消失，请调整边界。');
        for(const other of byId.values())if(other.shaft===p.id){
          const pos=station(other,p);
          requireValue(pos>=sections[0].start-1e-7 && pos<=sections.at(-1).end+1e-7,'改后安装中心落在轴外：'+other.name);
        }
        const old=p.sections[edit.index];
        if(edit.index>0&&!near(old.start,next.start))change('相邻第 '+edit.index+' 段右端站位 / mm',p.sections[edit.index-1].end*1000,next.start*1000);
        if(edit.index+1<sections.length&&!near(old.end,next.end))change('相邻第 '+(edit.index+2)+' 段左端站位 / mm',p.sections[edit.index+1].start*1000,next.end*1000);
        const labels={start:'左端站位',end:'右端站位',odStart:'左端外径',odEnd:'右端外径',idStart:'左端内径',idEnd:'右端内径'};
        for(const k of Object.keys(keys))if(!near(old[k],next[k]))change(labels[k]+' / mm',old[k]*1000,next[k]*1000);
        op.index=edit.index;op.sections=sections;
      }
      check('shaft',p.id,'ActiveDefinition.DesignShaftSections.Count',sections.length);
      sections.forEach((s,i)=>{for(const [k,path] of Object.entries(keys))check('shaft',p.id,'ActiveDefinition.DesignShaftSections.'+i+'.'+path,s[k]);});
    } else if(p.kind==='bearing'){
      if(p.id===part.id && mode==='bearing'){
        op.catalogue=name(edit.catalogue,'目录');op.designation=name(edit.designation,'型号');
        requireValue(typeof edit.lockEnvelope==='boolean','请选择是否锁定外径和宽度。');
        if(op.catalogue!==p.catalogue||op.designation!==p.designation)change('目录型号',p.catalogue+' / '+p.designation,op.catalogue+' / '+op.designation);
        check('bearing',p.id,'Detail.Catalogue',op.catalogue);check('bearing',p.id,'Detail.Designation',op.designation);
      } else if(p.id===part.id && mode==='custom'){
        requireValue(p.bearingType==='DeepGrooveBallBearing'&&Number.isFinite(p.elementDiameter)&&p.elementDiameter>0,'此轴承没有可修改的滚动体直径。');
        op.designation=name(edit.designation,'自定义型号');
        requireValue(op.designation!==p.designation,'请为派生件指定独立型号。');
        op.elementDiameter=number(edit.elementMm,0.001,10000,'滚动体直径')/1000;
        requireValue(op.elementDiameter < (p.outer-p.bore)/2,'滚动体直径超出内外圈径向空间。');
        change('自定义型号',p.designation,op.designation);change('滚动体直径 / mm',p.elementDiameter*1000,op.elementDiameter*1000);
        check('bearing',p.id,'Detail.Catalogue','Custom');check('bearing',p.id,'Detail.Designation',op.designation);check('bearing',p.id,'Detail.ElementDiameter.Value',op.elementDiameter);
      } else {
        check('bearing',p.id,'Detail.Designation',p.designation);check('bearing',p.id,'Detail.ElementDiameter.Value',p.elementDiameter);
      }
      check('bearing',p.id,'Detail.Bore',p.bore);
      if(!(p.id===part.id && mode==='bearing' && !edit.lockEnvelope)){
        check('bearing',p.id,'Detail.OuterDiameter',p.outer);check('bearing',p.id,'Detail.Width',p.width);
      }
      check('bearing',p.id,'Orientation',p.orientation);
    } else if(p.kind==='gear'){
      let teeth=p.teeth,width=p.width;
      if(isEditedGear(p)){
        requireValue(selectedPair.gears.length===2 && selectedPair.distances.length===1,'此操作适用于双轮圆柱齿轮副。');
        const input=edit.gears?.find(g=>g.id===p.id);
        teeth=number(input?.teeth,3,10000,'齿数');requireValue(Number.isInteger(teeth),'齿数须为整数。');
        width=number(input.widthMm,.001,10000,'齿宽')/1000;
        (op.gears??=[]).push({id:p.id,teeth,width});
        if(teeth!==p.teeth)change(p.name+' 齿数',p.teeth,teeth);
        if(!near(width,p.width))change(p.name+' 齿宽 / mm',p.width*1000,width*1000);
      }else check('gear',p.id,'ActiveGearDesign.NormalModule',p.modulus);
      check('gear',p.id,'ActiveGearDesign.NumberOfTeeth',teeth);check('gear',p.id,'ActiveGearDesign.FaceWidth',width);
      check('gear',p.id,'ActiveGearDesign.HelixAngle',p.helix);check('gear',p.id,'ActiveGearDesign.BothFlanks.NormalPressureAngle',p.pressure);
    }
  }
  for(const pair of scene.pairs||[])pair.distances.forEach((d,i)=>check('mesh',pair.id+'/'+(i+1),'CentreDistance',d));
  if(mode==='newPair'){
    const a=part,b=byId.get(edit.other);
    requireValue(a.kind==='shaft' && b?.kind==='shaft' && a!==b && dot(a.z,b.z)>.99999999,'请选择两根同向平行轴。');
    const normal=dot(delta(b.position,a.position),a.z);
    const dist=Math.hypot(...delta(b.position,a.position).map((n,i)=>n-normal*a.z[i]))*1000;
    const pair={name:name(edit.name,'齿轮副名称'),normalModuleMm:number(edit.moduleMm,.001,1000,'法向模数'),pressureDeg:number(edit.pressureDeg,1,60,'压力角'),helixDeg:number(edit.helixDeg,0,70,'螺旋角')};
    for(const [key,s] of [['pinion',a],['wheel',b]]){
      const g=edit[key];
      pair[key]={name:name(g?.name,'轮名'),shaft:s.id,teeth:number(g.teeth,3,10000,'齿数'),widthMm:number(g.widthMm,.001,10000,'齿宽'),stationMm:number(g.stationMm,s.sections[0].start*1000,s.sections.at(-1).end*1000,'安装站位')};
      requireValue(Number.isInteger(g.teeth),'齿数须为整数。');
      check('gear',pair[key].name,'ActiveGearDesign.NumberOfTeeth',g.teeth);check('gear',pair[key].name,'ActiveGearDesign.FaceWidth',g.widthMm/1000);
      check('gear',pair[key].name,'mountedShaft',s.name);check('gear',pair[key].name,'station',g.stationMm/1000);
      check('gear',pair[key].name,'ActiveGearDesign.NormalModule',pair.normalModuleMm/1000);check('gear',pair[key].name,'ActiveGearDesign.HelixAngle',pair.helixDeg*rad);
      check('gear',pair[key].name,'ActiveGearDesign.BothFlanks.NormalPressureAngle',pair.pressureDeg*rad);
    }
    const names=[pair.name,pair.pinion.name,pair.wheel.name].map(s=>s.toLowerCase());
    requireValue(new Set(names).size===3 && ![...scene.parts,...(scene.pairs||[])].some(p=>names.includes(p.name.toLowerCase())),'新对象名称须唯一。');
    const nominal=pair.normalModuleMm*(pair.pinion.teeth+pair.wheel.teeth)/(2*Math.cos(pair.helixDeg*rad));
    requireValue(Math.abs(dist-nominal)<=.001,'标准无变位副中心距 '+nominal.toFixed(3)+' mm，与锁定轴距 '+dist.toFixed(3)+' mm 不符。');
    requireValue(Math.abs(pair.pinion.stationMm-pair.wheel.stationMm-normal*1000)<(pair.pinion.widthMm+pair.wheel.widthMm)/2,'两轮齿宽没有轴向重叠。');
    op.pair=pair;check('mesh',pair.name+'/1','CentreDistance',dist/1000);change('新增啮合副','—',pair.pinion.name+' ↔ '+pair.wheel.name);
    change('法向模数 / 压力角 / 螺旋角','—',pair.normalModuleMm+' mm / '+pair.pressureDeg+'° / '+pair.helixDeg+'°');
    for(const g of [pair.pinion,pair.wheel])change(g.name+' 安装与几何','—',byId.get(g.shaft).name+'，站位 '+g.stationMm+' mm，'+g.teeth+' 齿，齿宽 '+g.widthMm+' mm');
  }
  requireValue(changes.length>0,'未检测到有效变更。');
  for(const kind of ['shaft','gear','bearing'])check(kind,'','count',scene.parts.filter(p=>p.kind===kind).length+(kind==='gear'&&mode==='newPair'?2:0));
  const impact= mode==='shaft'?['轴段及相邻边界复载核对','装配配合、轴强度和支承载荷待复核']:mode==='gear'||mode==='newPair'?['轴位置与啮合中心距锁定','齿轮接触、啮合载荷和轴承寿命待复算']:['安装轴及轴承内径锁定','支承刚度、反力、寿命和轴强度待复核'];
  if(mode==='shaft'){
    const s=part.sections[edit.index],n=op.sections[edit.index];
    const mounted=scene.parts.filter(p=>p.shaft===part.id&&station(p,part)+(p.width||0)/2>=Math.min(s.start,n.start)&&station(p,part)-(p.width||0)/2<=Math.max(s.end,n.end));
    if(mounted.length)impact.splice(1,0,'与本段重叠的安装件：'+mounted.map(p=>p.name).join('、'));
  }
  if(mode==='bearing')impact.splice(1,0,edit.lockEnvelope?'外径与宽度也必须与基准一致':'允许外径与宽度变化，请在新版本核对座孔与轴向空间');
  return {op,checks,changes,source,impact};
}
