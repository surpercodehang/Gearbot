'use strict';
const drawingReview=(()=>{
  const el=id=>document.getElementById(id);
  const full=[0,0,1,1];
  let project,shown,cite,serial=0,abort,drag;
  const bound=(n,min,max)=>Math.max(min,Math.min(max,n));
  const files=()=>state.files.filter(n=>/\.pdf$/i.test(n));
  function cropAt(x,y,sizeX,sizeY){
    const left=bound(x-sizeX/2,0,1-sizeX),top=bound(y-sizeY/2,0,1-sizeY);
    return [left,top,left+sizeX,top+sizeY];
  }
  function refreshControls(ready){
    for(const id of ['dr-prev','dr-next','dr-fit','dr-plus','dr-minus','dr-use'])el(id).disabled=!ready;
    if(!ready)return;
    const {page,crop}=shown.reference;
    el('dr-prev').disabled=page===1;el('dr-next').disabled=page>=shown.pages;
    el('dr-minus').disabled=el('dr-fit').disabled=crop[2]-crop[0]>=.9999;
    el('dr-plus').disabled=crop[2]-crop[0]<=1/15.99;
  }
  async function display(ref){
    const ticket=++serial;
    abort?.abort();const controller=new AbortController();abort=controller;
    refreshControls(false);el('dr-status').textContent='正在读取图纸…';
    try{
      const response=await fetch('projects/'+project+'/drawing-page',{method:'POST',signal:controller.signal,headers:{'Content-Type':'application/json'},body:JSON.stringify(ref)});
      const data=await response.json();if(!response.ok)throw Error(data.message||'图纸读取失败。');
      const img=new Image();img.alt=ref.name+'，第 '+ref.page+' 页';img.draggable=false;img.src=data.image;
      await img.decode();
      if(ticket!==serial)return;shown={reference:data.reference,pages:data.pages};
      el('dr-stage').replaceChildren(img);el('dr-page').textContent=ref.page+' / '+data.pages+' 页';
      el('dr-zoom').textContent=Math.round(100/(ref.crop[2]-ref.crop[0]))+'%';
      el('dr-status').textContent=ref.crop[2]-ref.crop[0]<.9999?'拖动查看相邻区域，双击继续放大。':'双击要核对的尺寸可放大。';
      refreshControls(true);
    }catch(e){if(ticket===serial){shown=null;el('dr-stage').replaceChildren();el('dr-page').textContent='';el('dr-zoom').textContent='';el('dr-status').textContent=e.message}}
  }
  function zoom(factor,position){
    if(!shown)return;const r=shown.reference,[x,y,right,bottom]=r.crop,w=right-x,h=bottom-y;
    const [a,b]=position||[.5,.5],next=bound(w*factor,1/16,1),height=bound(h*next/w,1/16,1);
    display({...r,crop:cropAt(x+a*w,y+b*h,next,height)});
  }
  function open(name,reference,callback){
    if(!state.project)return;const options=files();if(reference?.name&&!options.includes(reference.name))options.unshift(reference.name);if(!options.length)return;
    project=state.project.id;cite=callback;shown=null;const dialog=el('drawing-dialog');
    el('dr-file').replaceChildren(...options.map(n=>new Option(n,n)));
    el('dr-file').value=reference?.name||name||options[0];el('dr-use').hidden=!callback;
    el('dr-stage').replaceChildren();el('dr-page').textContent='';el('dr-zoom').textContent='';
    if(!dialog.open)dialog.showModal();
    display(reference||{name:el('dr-file').value,page:1,crop:full});
  }
  function init(){
    el('dr-close').onclick=()=>el('drawing-dialog').close();
    el('drawing-dialog').addEventListener('close',()=>{++serial;abort?.abort();shown=null;drag=null;cite=null;el('dr-stage').replaceChildren()});
    el('dr-file').onchange=e=>{shown=null;el('dr-stage').replaceChildren();display({name:e.target.value,page:1,crop:full})};
    for(const [id,step] of [['dr-prev',-1],['dr-next',1]])el(id).onclick=()=>display({...shown.reference,page:shown.reference.page+step,crop:full});
    el('dr-fit').onclick=()=>display({...shown.reference,crop:full});el('dr-plus').onclick=()=>zoom(.5);el('dr-minus').onclick=()=>zoom(2);
    el('dr-use').onclick=()=>{if(!shown||!cite)return;const send=cite,ref=shown.reference;el('drawing-dialog').close();send(ref)};
    const stage=el('dr-stage');
    stage.ondblclick=e=>{if(e.target.tagName!=='IMG'||el('dr-plus').disabled)return;const b=e.target.getBoundingClientRect();zoom(.5,[(e.clientX-b.left)/b.width,(e.clientY-b.top)/b.height])};
    stage.onpointerdown=e=>{if(!shown||e.target.tagName!=='IMG'||el('dr-fit').disabled)return;
      drag={id:e.pointerId,x:e.clientX,y:e.clientY,bounds:e.target.getBoundingClientRect()};stage.setPointerCapture(e.pointerId)};
    stage.onpointerup=e=>{if(!drag||drag.id!==e.pointerId||!shown)return;
      const {x,y,bounds}=drag;drag=null;const dx=e.clientX-x,dy=e.clientY-y;if(Math.abs(dx)+Math.abs(dy)<5)return;
      const ref=shown.reference,[l,t,r,b]=ref.crop;
      display({...ref,crop:cropAt((l+r)/2-dx/bounds.width*(r-l),(t+b)/2-dy/bounds.height*(b-t),r-l,b-t)});
    };
    stage.onpointercancel=()=>{drag=null};
  }
  return {open,init,files};
})();
