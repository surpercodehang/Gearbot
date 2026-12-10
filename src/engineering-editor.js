'use strict';
const engineering=(()=>{
  const drafts=new Map();
  let active=false,pending=false,part,mode,segment=0,draftKey,review,requestId;
  let read,library=[],drawingAvailable=false;
  const isShaft=p=>p.kind==='shaft'&&p.sections?.length;
  const pairFor=p=>A.pairs?.find(pair=>pair.gears.includes(p.id)&&pair.gears.length===2&&pair.distances.length===1);
  const supports=p=>!!p&&(isShaft(p)||p.kind==='bearing'||(p.kind==='gear'&&pairFor(p)));
  const mm=v=>Number.isFinite(v)?Number((v*1000).toFixed(6)):'';
  const labels={shaft:'编辑轴段',newPair:'在两轴之间建齿轮副',gear:'编辑齿轮副',bearing:'替换目录轴承',custom:'派生自定义轴承'};
  const segmentFields={start:'左端站位',end:'右端站位',odStart:'左端外径',odEnd:'右端外径',idStart:'左端内径',idEnd:'右端内径'};
  const storageKey=()=>['engineering',location.hash,draftKey].join('|');
  const saved=key=>drafts.get(draftKey)?.[key];
  function clearReview(){
    review=undefined;requestId=crypto.randomUUID();$('ed-fields').hidden=false;$('engineering').classList.remove('reviewing');
    $('ed-review').replaceChildren();$('ed-back').hidden=true;$('ed-fields').disabled=false;
    $('ed-primary').textContent='核对修改影响';$('ed-status').textContent='';
  }
  function stash(){
    if(!draftKey)return;
    const data=Object.fromEntries([...$('ed-fields').querySelectorAll('[name]')].filter(n=>n.type!=='file').map(n=>[n.name,n.value]));
    drafts.set(draftKey,data);try{sessionStorage.setItem(storageKey(),JSON.stringify(data))}catch{}
  }
  function field(parent,key,title,initial='',type='text',choices){
    const label=make('label',title);
    const input=make(choices?'select':'input');input.name=key;
    if(choices){for(const [v,t] of choices)input.add(new Option(t,v))}
    else{input.type=type;input.required=true;if(type==='number')input.step='any';else input.maxLength=100}
    input.value=saved(key)??initial??'';
    label.append(input);parent.append(label);return input;
  }
  const group=parent=>{const e=make('div','','ed-grid');parent.append(e);return e};
  const note=(parent,text)=>parent.append(make('p',text,'ed-context'));
  function sectionForm(box){
    const p=part,s=p.sections[segment],picker=make('select');
    picker.setAttribute('aria-label','编辑轴段');
    p.sections.forEach((v,i)=>picker.add(new Option('第 '+(i+1)+' 段　'+fmt(v.start)+' ～ '+fmt(v.end)+' mm',i)));
    picker.value=segment;picker.onchange=()=>{stash();segment=Number(picker.value);render()};
    const nav=make('div','','section-nav');box.append(nav);
    const prev=make('button','上一段'),next=make('button','下一段');
    for(const [button,direction] of [[prev,-1],[next,1]]){
      button.type='button';button.disabled=!p.sections[segment+direction];button.onclick=()=>{stash();segment+=direction;render()};
    }
    nav.append(prev,picker,next);rememberedSegment=segment;markSection(p,segment);
    const stationRow=make('div','','station-row'),label=make('label','按轴向站位定位 / mm'),at=make('input');
    at.type='number';at.step='any';at.placeholder=fmt(p.sections[0].start)+' ～ '+fmt(p.sections.at(-1).end);label.append(at);
    const go=make('button','查找轴段');go.type='button';
    const find=()=>{const z=at.valueAsNumber,idx=p.sections.findIndex((v,i)=>z>=v.start&&(z<v.end||(i===p.sections.length-1&&z===v.end)));
      if(idx<0){at.setCustomValidity('请填写轴段范围内的站位。');at.reportValidity();return}
      stash();segment=idx;render();focusSection(p,idx);};
    at.oninput=()=>at.setCustomValidity('');at.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();find()}};go.onclick=find;
    const focus=make('button','放大本段');focus.type='button';focus.onclick=()=>focusSection(p,segment);
    stationRow.append(label,go,focus);box.append(stationRow);
    const drawing=make('div');box.append(drawing);
    const grid=group(box), inputs={};
    for(const [k,label] of Object.entries(segmentFields))inputs[k]=field(grid,k,label+' / mm',fmt(s[k]),'number');
    function values(){return Object.fromEntries(Object.entries(inputs).map(([k,e])=>[k,e.valueAsNumber===Number(fmt(s[k]))?s[k]:e.valueAsNumber]))}
    function preview(){
      const proposed=values(),sections=p.sections.map(s=>({...s}));
      if(Object.values(proposed).every(Number.isFinite)&&proposed.end>proposed.start){
        Object.assign(sections[segment],proposed);
        if(segment)sections[segment-1].end=proposed.start;
        if(segment+1<sections.length)sections[segment+1].start=proposed.end;
        if(sections.every(v=>v.end>v.start&&v.odStart>0&&v.odEnd>0)){
          const svg=sectionDiagram({...p,sections},segment);drawing.replaceChildren(svg);
          svg.onclick=e=>{const bounds=svg.getBoundingClientRect(),matrix=svg.getScreenCTM();if(!bounds.width||!matrix)return;
            const x=new DOMPoint(e.clientX,e.clientY).matrixTransform(matrix.inverse()).x;
            const z=sections[0].start+(x-8)*(sections.at(-1).end-sections[0].start)/309;
            const target=sections.findIndex(v=>z>=v.start&&z<=v.end);
            if(target>=0&&target!==segment){stash();segment=target;render()}
          };
        }
      }
    }
    grid.addEventListener('input',preview);
    grid.addEventListener('paste',e=>{
      const data=e.clipboardData?.getData('text/plain')?.trim();
      if(!data?.includes('\t'))return;
      const seq=Object.values(inputs),from=seq.indexOf(e.target),cells=data.split('\t');
      if(from<0||cells.length>seq.length-from||cells.some(v=>!v.trim()||!Number.isFinite(Number(v))))return;
      e.preventDefault();cells.forEach((v,i)=>seq[from+i].value=v.trim());preview();
    });
    const lengthTools=make('details');lengthTools.append(make('summary','按长度修改，固定一端'));box.append(lengthTools);
    const lengthGrid=group(lengthTools),anchor=field(lengthGrid,'anchor','固定端','left','text',[['left','固定左端'],['right','固定右端']]);
    const length=field(lengthGrid,'length','目标长度 / mm',fmt(s.end-s.start),'number');length.required=false;
    const applyLength=make('button','应用到轴段');applyLength.type='button';lengthTools.append(applyLength);
    applyLength.onclick=()=>{if(!(length.valueAsNumber>0)){length.focus();return}const left=anchor.value==='left';
      const fixed=left?inputs.start:inputs.end;if(!Number.isFinite(fixed.valueAsNumber)){fixed.focus();return}
      (left?inputs.end:inputs.start).value=fmt(fixed.valueAsNumber+(left?1:-1)*length.valueAsNumber);preview()};
    preview();note(box,'相邻轴段共用边界。改变站位时保留安装件的位置。可从表格粘贴一行尺寸。');
    return ()=>({index:segment,section:values()});
  }
  function gearForm(box){
    const pair=pairFor(part),gears=pair.gears.map(id=>A.parts.find(p=>p.id===id));
    note(box,'啮合副 '+pair.name+'　·　锁定中心距 '+mm(pair.distances[0])+' mm');
    const fields=gears.map(g=>{
      box.append(make('h3',g.name+'　／　'+(g.shaft||'未挂轴')));
      const grid=group(box);
      return {id:g.id,teeth:field(grid,g.id+'.z','齿数',g.teeth,'number'),width:field(grid,g.id+'.b','齿宽 / mm',mm(g.width),'number')};
    });
    note(box,'当前法向模数 '+mm(gears[0].modulus)+' mm。调整齿数后由 MASTA 联动模数，复载值写入核对记录。');
    return ()=>({gears:fields.map(g=>({id:g.id,teeth:g.teeth.valueAsNumber,widthMm:g.width.valueAsNumber}))});
  }
  function newPairForm(box){
    const choices=A.parts.filter(p=>isShaft(p)&&p!==part&&p.z.reduce((s,x,i)=>s+x*part.z[i],0)>.99999999);
    const grid=group(box),other=field(grid,'other','配对轴',choices[0]?.id,'text',choices.map(p=>[p.id,p.name]));
    const name=field(grid,'pairName','齿轮副名称'),m=field(grid,'module','法向模数 / mm','','number');
    const pressure=field(grid,'pressure','法向压力角 / °',20,'number'),helix=field(grid,'helix','螺旋角绝对值 / °',0,'number');
    const gears=['pinion','wheel'].map((side,i)=>{
      box.append(make('h3',i?'从动轮':'主动轮 · '+part.name));const g=group(box);
      return {name:field(g,side+'name','零件名'),teeth:field(g,side+'teeth','齿数','','number'),width:field(g,side+'width','齿宽 / mm','','number'),station:field(g,side+'station','安装站位 / mm','','number')};
    });
    const distance=make('p','','ed-context');box.append(distance);
    function refresh(){
      const b=choices.find(p=>p.id===other.value);if(!b){distance.textContent='没有同向平行轴可选。';return}
      const d=b.position.map((n,i)=>n-part.position[i]),z=d.reduce((n,x,i)=>n+x*part.z[i],0);
      const actual=1000*Math.hypot(...d.map((x,i)=>x-z*part.z[i]));
      const nominal=m.valueAsNumber*(gears[0].teeth.valueAsNumber+gears[1].teeth.valueAsNumber)/(2*Math.cos(helix.valueAsNumber*Math.PI/180));
      distance.textContent='实际轴距 '+fmt(actual)+' mm'+(Number.isFinite(nominal)?'　／　标准无变位中心距 '+fmt(nominal)+' mm':'');
    }
    box.oninput=refresh;refresh();
    const readGear=g=>({name:g.name.value,teeth:g.teeth.valueAsNumber,widthMm:g.width.valueAsNumber,stationMm:g.station.valueAsNumber});
    return ()=>({other:other.value,name:name.value,moduleMm:m.valueAsNumber,pressureDeg:pressure.valueAsNumber,helixDeg:helix.valueAsNumber,pinion:readGear(gears[0]),wheel:readGear(gears[1])});
  }
  function bearingLife(box){
    const panel=make('details');panel.append(make('summary','基本额定寿命试算 L10h'));box.append(panel);
    const grid=group(panel),c=field(grid,'rating','动载荷 C / kN',part.dynamicRating?fmt(part.dynamicRating/1000):'','number');
    const load=field(grid,'equivalent','当量动载荷 P / kN','','number'),rpm=field(grid,'rpm','转速 / r/min','','number');
    const options=[['','选择滚动体'],['3','球轴承'],['3.3333333333333335','滚子轴承']];
    const exp=field(grid,'exponent','寿命指数',/Ball/i.test(part.bearingType)?'3':/Roller/i.test(part.bearingType)?options[2][0]:'','text',options);
    for(const input of [c,load,rpm,exp])input.required=false;
    const out=make('p');panel.append(out);
    function calculate(){
      const vals=[c.valueAsNumber,load.valueAsNumber,rpm.valueAsNumber,Number(exp.value)];
      const result=vals.every(n=>n>0)?1e6/(60*vals[2])*(vals[0]/vals[1])**vals[3]:NaN;
      out.textContent=Number.isFinite(result)?'L10h = '+result.toLocaleString('zh-CN',{maximumFractionDigits:1})+' h　·　恒定载荷与转速':'L10h = 10⁶ / (60n) × (C/P)ᵖ';
    }
    panel.oninput=calculate;calculate();
    note(panel,'C 初值来自当前模型。替换型号后请用新版本额定值。试算使用手填工况，未求解支承反力。');
  }
  function bearingForm(box){
    note(box,'当前 '+part.catalogue+' '+part.designation+'　·　内径 × 外径 × 宽 '+[part.bore,part.outer,part.width].map(mm).join(' × ')+' mm');
    const grid=group(box);
    const custom=mode==='custom',cat=custom?null:field(grid,'catalogue','MASTA 目录',part.catalogue);
    const name=field(grid,'designation',custom?'派生型号':'目标型号',custom?'':part.designation);
    const value=custom?field(grid,'element','滚动体直径 / mm',mm(part.elementDiameter),'number'):field(grid,'lock','安装约束','yes','text',[['yes','锁定内径、外径、宽度'],['no','仅锁定内径']]);
    if(part.ratingSource)note(box,'当前额定动载荷来源：'+part.ratingSource);
    if(custom)note(box,'派生深沟球轴承继承安装包络和主要滚道尺寸，其余采用 MASTA 自定义件默认值。额定载荷和寿命需重新确认。');
    const panel=make('details');panel.append(make('summary','从本机轴承表选型'));box.append(panel);
    note(panel,'打开 UTF-8 CSV。目录件列名为 catalogue,designation，派生件列名为 designation,elementMm。可选 version。仅选中的参数进入本次修订。');
    const upload=make('input');upload.type='file';upload.accept='.csv,text/csv';upload.setAttribute('aria-label','选择本机轴承 CSV');
    const pick=make('select');pick.setAttribute('aria-label','本机轴承候选型号');
    const search=make('input');search.type='search';search.placeholder='搜索型号、目录或版本';search.setAttribute('aria-label',search.placeholder);
    const message=make('p');panel.append(upload,search,pick,message);search.oninput=list;
    function list(){
      pick.replaceChildren(new Option('选择型号',''));let matches=0;
      const query=search.value.trim().toLowerCase();
      library.forEach((row,i)=>{
        if(!(custom?Number(row.elementMm)>0:row.catalogue)||![row.designation,row.catalogue,row.version].join(' ').toLowerCase().includes(query))return;
        if(++matches<=150)pick.add(new Option([row.catalogue,row.designation,row.version].filter(Boolean).join(' · '),i));
      });
      message.textContent=library.length?'匹配 '+matches+' 条'+(matches>150?'，显示前 150 条，请输入关键词缩小范围。':'。'):'';
    }
    upload.onchange=async()=>{
      try{
        const file=upload.files[0];if(!file)return;if(file.size>2e6)throw Error('表格最多支持 2 MB。');
        const rows=(await file.text()).replace(/^\uFEFF/,'').trim().split(/\r?\n/).filter(Boolean);
        const split=row=>{const re=/(?:^|,)(?:"((?:[^"]|"")*)"|([^",]*))(?=,|$)/g;return [...row.matchAll(re)].map(m=>(m[1]??m[2]).replaceAll('""','"').trim())};
        const keys=split(rows.shift()||'');if(!keys.includes('designation'))throw Error('缺少 designation 型号列。');
        library=rows.map(line=>Object.fromEntries(split(line).map((v,i)=>[keys[i],v]))).filter(row=>row.designation);list();
        message.textContent='已读取 '+library.length+' 条。'+message.textContent;
      }catch(e){message.textContent=e.message}
    };
    pick.onchange=()=>{if(pick.value==='')return;const r=library[Number(pick.value)];name.value=r.designation;
      if(custom)value.value=r.elementMm;else cat.value=r.catalogue;
      if(r.version&&!$('ed-basis').value)$('ed-basis').value='轴承表 '+r.version+' / '+r.designation;
    };
    list();bearingLife(box);
    return ()=>custom?{designation:name.value,elementMm:value.valueAsNumber}:{catalogue:cat.value,designation:name.value,lockEnvelope:value.value==='yes'};
  }
  function render(){
    clearReview();draftKey=JSON.stringify([part.id,mode,segment]);
    if(!drafts.has(draftKey)){try{const cached=JSON.parse(sessionStorage.getItem(storageKey()));if(cached)drafts.set(draftKey,cached)}catch{}}
    const box=$('ed-fields');box.replaceChildren();box.oninput=null;
    const top=make('div','','ed-top');top.append(make('h2',part.name));
    const modes=part.kind==='shaft'?['shaft',...(A.parts.filter(isShaft).length>1?['newPair']:[])]:part.kind==='bearing'?['bearing',...(part.bearingType==='DeepGrooveBallBearing'&&part.elementDiameter>0?['custom']:[])]:['gear'];
    const choice=make('select');choice.setAttribute('aria-label','工程操作');for(const v of modes)choice.add(new Option(labels[v],v));
    choice.value=mode;choice.onchange=()=>{stash();mode=choice.value;render()};top.append(choice);box.append(top);
    read=mode==='shaft'?sectionForm(box):mode==='newPair'?newPairForm(box):mode==='gear'?gearForm(box):bearingForm(box);
    const basis=field(box,'basis','修改依据（图号、版本、标注或工程决定）');basis.id='ed-basis';basis.maxLength=500;
    basis.placeholder='例如：装配图 B 版，剖面 A–A，第 3 段';
    const reference=make('input');reference.type='hidden';reference.name='drawingRef';reference.id='ed-ref';reference.value=saved('drawingRef')||'';
    const refBar=make('div','','ref-bar'),pick=make('button','对照并引用图纸'),clear=make('button','移除引用'),caption=make('span');
    pick.id='ed-pick-ref';pick.type=clear.type='button';clear.hidden=!reference.value;
    function updateRef(){const ref=reference.value?JSON.parse(reference.value):null;
      caption.textContent=ref?ref.name+' · 第 '+ref.page+' 页 · '+Math.round(100/(ref.crop[2]-ref.crop[0]))+'%':'';clear.hidden=!ref;}
    clear.onclick=()=>{reference.value='';updateRef()};
    pick.onclick=()=>parent.postMessage({type:'drawingReference',pick:true,reference:reference.value?JSON.parse(reference.value):null},location.origin);
    reference.onchange=updateRef;updateRef();refBar.append(reference,pick,caption,clear);box.append(refBar);pick.hidden=!drawingAvailable;
    $('ed-primary').hidden=false;
  }
  function show(i,s=null){
    if(!active||pending||i===null)return;
    const next=A.parts[i];stash();part=next;segment=s??0;mode=part.kind;
    for(const b of $('ed-tree').querySelectorAll('button'))b.setAttribute('aria-current',String(Number(b.value)===i));
    if(supports(part)){render();return}
    clearReview();draftKey=null;$('ed-fields').replaceChildren(make('h3',part.name),make('p','此实体可查看三维，当前原生数据不能定位可编辑参数。'));$('ed-primary').hidden=true;
    const owner=ownerButton(part);if(owner)$('ed-fields').append(owner);
  }
  function open(i,s=null){
    active=true;$('engineering').hidden=false;$('inventory').hidden=true;$('edit-launch').setAttribute('aria-expanded','true');
    $('ed-base').textContent='基准 '+A.hash.slice(0,8);select(i??A.parts.findIndex(supports),s);
  }
  function close(){
    if(pending)return;stash();active=false;draftKey=null;$('engineering').hidden=true;$('inventory').hidden=false;
    $('edit-launch').setAttribute('aria-expanded','false');$('edit-launch').focus();if(selected!==null)select(selected,part?.kind==='shaft'?segment:null);
  }
  async function submit(){
    if(pending||!$('ed-form').reportValidity())return;
    const q=new URLSearchParams(location.hash.slice(1)),stage=review?'apply':'review';
    const edit={mode,part:part.id,...read(),basis:$('ed-basis').value.trim()};
    if($('ed-ref')?.value)edit.reference=JSON.parse($('ed-ref').value);
    pending=true;$('ed-fields').disabled=true;$('ed-primary').disabled=true;$('ed-back').disabled=true;$('ed-close').disabled=true;
    $('ed-status').textContent=review?'正在保存并用 MASTA 重新打开核对…':'正在核对基准模型与修改约束…';
    try{
      const r=await fetch('projects/'+q.get('project')+'/chats/'+q.get('chat')+'/revise',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({stage,requestId,review,path:q.get('path'),hash:q.get('hash'),edit})});
      const data=await r.json();if(!r.ok)throw Error(data.message||'工程修订未完成。');
      if(data.state==='verified'){
        $('ed-status').textContent='新版本 '+data.hash.slice(0,8)+' 已复载。';$('ed-primary').hidden=true;$('ed-back').hidden=true;
        drafts.delete(draftKey);try{sessionStorage.removeItem(storageKey())}catch{}draftKey=null;
        parent.postMessage({type:'revisionSaved',hash:data.hash,focus:{part:part.id,segment:mode==='shaft'?segment:null,orbit:{...orbit},angle:$('angle-picker').value}},location.origin);return;
      }
      review=data.review;$('ed-fields').hidden=true;$('engineering').classList.add('reviewing');
      const host=$('ed-review');const title=mode==='shaft'?('第 '+(segment+1)+' 段　'+fmt(part.sections[segment].start)+' ～ '+fmt(part.sections[segment].end)+' mm'):labels[mode];
      host.replaceChildren(make('h3',part.name+'　·　'+title));
      const t=make('table');for(const row of [['参数','原值','新值'],...data.changes.map(c=>[c.label,c.oldValue,c.newValue])]){
        const tr=make('tr');for(const v of row)tr.append(make('td',typeof v==='number'?fmt(v):v));t.append(tr);
      }
      host.append(t,make('p','修改依据　'+edit.basis));if(edit.reference)note(host,edit.reference.name+' · 第 '+edit.reference.page+' 页');
      host.append(...data.impact.map(v=>make('p','· '+v)));$('ed-status').textContent='将复载核对 '+data.checked+' 项';
      $('ed-primary').textContent='保存并复载新版本';$('ed-back').hidden=false;host.parentElement.scrollTop=0;$('ed-primary').focus();
    }catch(e){$('ed-status').textContent=e.message}
    finally{pending=false;$('ed-primary').disabled=false;$('ed-back').disabled=false;$('ed-close').disabled=false;$('ed-fields').disabled=!!review}
  }
  function setupGrip(){
    const grip=$('ed-grip'),pane=$('engineering');
    function adjust(value){
      const pct=Math.max(22,Math.min(78,value));pane.classList.add('sized');pane.style.height=pct+'dvh';
      grip.setAttribute('aria-valuenow',Math.round(pct));try{sessionStorage.setItem('ed-pane-height',String(pct))}catch{}
    }
    try{const h=Number(sessionStorage.getItem('ed-pane-height'));if(h>0)adjust(h)}catch{}
    grip.onpointerdown=e=>{grip.setPointerCapture(e.pointerId);e.preventDefault()};
    grip.onpointermove=e=>{if(grip.hasPointerCapture(e.pointerId))adjust((pane.getBoundingClientRect().bottom-e.clientY)*100/innerHeight)};
    grip.onpointerup=e=>{if(grip.hasPointerCapture(e.pointerId))grip.releasePointerCapture(e.pointerId)};
    grip.onkeydown=e=>{if(!['ArrowUp','ArrowDown','Home','End'].includes(e.key))return;e.preventDefault();adjust(e.key==='Home'?22:e.key==='End'?78:pane.offsetHeight*100/innerHeight+(e.key==='ArrowUp'?5:-5))};
  }
  async function openAudit(){
    const dialog=$('audit'),body=$('audit-body'),q=new URLSearchParams(location.hash.slice(1));dialog.showModal();const hash=q.get('hash');$('audit-hash').textContent=hash.slice(0,8);
    body.replaceChildren(make('p','正在读取这版模型的核对记录…'));
    try{
      const r=await fetch('projects/'+q.get('project')+'/model-record',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:q.get('path'),hash})});
      const data=await r.json();if(!r.ok)throw Error(data.message||'记录不可用。');body.replaceChildren();
      const revision=data.revision;
      if(revision){
        const baseFile=data.sources.find(s=>s.path.toLowerCase()===revision.base?.toLowerCase());
        body.append(make('h3','版本对比　'+(baseFile?.sha256?.slice(0,8)||'基准版本')+' → '+hash.slice(0,8)),make('p','修改依据　'+revision.basis));
        if(revision.target){const target=revision.target;note(body,target.part+(Number.isInteger(target.index)?' · 第 '+(target.index+1)+' 轴段':''))}
        if(revision.reference){const ref=make('button','回看依据图纸 · 第 '+revision.reference.page+' 页');ref.onclick=()=>parent.postMessage({type:'drawingReference',reference:revision.reference},location.origin);body.append(ref)}
        for(const change of revision.changes)note(body,change.label+'　'+change.oldValue+' → '+change.newValue);
        note(body,revision.impact.join('。'));
        const run=make('button','准备复算任务');run.onclick=()=>{dialog.close();parent.postMessage({type:'prepareAnalysis'},location.origin)};body.append(run);
        if(revision.bearingReadback){const b=revision.bearingReadback;note(body,'复载轴承　'+b.catalogue+' '+b.designation+' · 内径 × 外径 × 宽 '+[b.boreMm,b.outerMm,b.widthMm].map(fmt).join(' × ')+' mm')}
        if(revision.readback?.length){const block=make('details');block.append(make('summary','齿轮复载值'));for(const g of revision.readback)note(block,g.part+'　'+g.teeth+' 齿，模数 '+fmt(g.moduleMm)+' mm，齿宽 '+fmt(g.widthMm)+' mm');body.append(block)}
      }
      const cases=data.cases||[];
      body.append(make('h3','核对结果'),make('p',data.checks.length+' 项核对　·　'+(data.errors??'未记录')+' 项原生错误　·　'+(data.warnings??'未记录')+' 项原生警告'));
      for(const n of data.notices)note(body,n);
      note(body,cases.length?'已记录工况：'+cases.map(c=>c.name).join('、'):'此记录未包含工况求解结果。');
      const refs=make('details');refs.append(make('summary','冻结来源（'+data.sources.length+'）'));for(const s of data.sources)note(refs,s.path+'　'+s.sha256.slice(0,8));body.append(refs);
      const filter=make('input');filter.type='search';filter.placeholder='搜索零件、参数或来源';filter.setAttribute('aria-label',filter.placeholder);body.append(filter);
      const results=make('div');body.append(results);const draw=()=>{
        const search=filter.value.trim().toLowerCase();const all=data.checks.filter(c=>[c.requirement,c.object,c.field,c.source,c.name].join(' ').toLowerCase().includes(search));
        results.replaceChildren();const table=make('table');
        const row=(tag,cells)=>{const tr=make('tr');for(const s of cells)tr.append(make(tag,s??'—'));return tr};
        table.append(row('th',['核对项','预期值','复载值','结果']));
        for(const c of all){
          const value=v=>v==null?'—':typeof v==='object'?JSON.stringify(v):String(v);
          const expected=c.expected??(c.minMm!=null?[c.minMm,c.maxMm].join(' ～ ')+' mm':c.spline);
          const actual=c.actual??(c.actualMm!=null?c.actualMm+' mm':null);
          const length=/^(?:Position\.[XYZ]|station|CentreDistance)$|\.(?:FaceWidth|NormalModule|Bore|Width|Offset|OuterDiameter|InnerDiameter|ElementDiameter(?:\.Value)?)$/.test(c.field||'');
          const angle=/\.(?:HelixAngle|NormalPressureAngle)$/.test(c.field||'');
          const shown=v=>typeof v==='number'&&(length||angle)?fmt(v*(angle?180/Math.PI:1000))+(angle?'°':' mm'):value(v);
          table.append(row('td',[c.requirement||c.name||c.field,shown(expected),shown(actual),c.passed?'通过':'待核实']));
        }
        results.append(table);if(!all.length)note(results,'没有匹配的核对项。');
      };filter.oninput=draw;draw();
    }catch(e){body.replaceChildren(make('p',e.message))}
  }
  function setupAudit(){
    $('audit-open').onclick=openAudit;$('early-audit').onclick=openAudit;$('audit-close').onclick=()=>$('audit').close();
  }
  function init(){
    window.addEventListener('pagehide',stash);
    window.addEventListener('message',e=>{
      if(e.origin!==location.origin||e.source!==parent)return;
      if(e.data?.type==='modelContext'){drawingAvailable=!!e.data.hasDrawings;if($('ed-pick-ref'))$('ed-pick-ref').hidden=!drawingAvailable;restoreRevisionFocus(e.data.focus)}
      if(e.data?.type==='drawingPicked'&&active&&!pending&&!review&&$('ed-ref')){
        const ref=e.data.reference;$('ed-ref').value=JSON.stringify(ref);$('ed-ref').dispatchEvent(new Event('change'));
        if(!$('ed-basis').value.trim())$('ed-basis').value=ref.name+' 第 '+ref.page+' 页';stash();
      }
      if(e.data?.type==='drawingUnavailable'&&active)$('ed-status').textContent='项目里还没有 PDF 图纸。';
    });
    setupGrip();
    if(!A.parts.some(supports)||!new URLSearchParams(location.hash.slice(1)).get('chat'))return;
    const tree=$('ed-tree');
    for(const shaft of A.parts.filter(isShaft)){
      tree.append(treeButton(shaft));
      for(const p of A.parts.filter(p=>p.shaft===shaft.id))tree.append(treeButton(p));
    }
    for(const p of A.parts.filter(p=>!isShaft(p)&&!A.parts.some(s=>s.id===p.shaft)))tree.append(treeButton(p));
    function treeButton(p){const b=make('button',p.name+'　'+partLabel(p));b.title=partLabel(p)+' · '+p.id;b.value=A.parts.indexOf(p);b.onclick=()=>select(Number(b.value));return b}
    $('edit-launch').hidden=false;$('edit-launch').onclick=()=>active?close():open(selected??A.parts.findIndex(supports));
    $('ed-close').onclick=close;$('ed-form').onsubmit=e=>{e.preventDefault();submit()};$('ed-primary').onclick=submit;$('ed-back').onclick=clearReview;
  }
  return {init,setupAudit,open,close,show,supports,get active(){return active},get pending(){return pending}};
})();
