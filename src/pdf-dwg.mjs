import { execFile } from 'node:child_process';
import { copyFile, cp, mkdtemp, readFile, rename, rm, stat, writeFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { runtimeDependencies } from './engine-settings.mjs';
import { projectFile } from './deliverables.mjs';

const worker = fileURLToPath(new URL('./pdf_dwg/convert.py',import.meta.url));
export const pdfDwgTool = {
  name:'convert_pdf_to_dwg',
  description:'把矢量 PDF 转为 DWG。editable 保存可编辑二维图；both 另建可修改原生尺寸参数的二维 DWG；solid 在二维验证后按已标定配方另存 AutoCAD 三维实体 DWG。返回独立复载的测量结果与交付文件。',
  inputSchema:{type:'object',additionalProperties:false,required:['path','mode'],properties:{
    path:{type:'string',description:'资料目录中的 PDF 相对路径'},
    mode:{type:'string',enum:['editable','both','solid']},
    genericOnly:{type:'boolean',description:'用户明确要求跳过已有配方、按新图流程验证二维参数化时设为 true。'},
    page:{type:'integer',minimum:1,description:'仅用户指定某页或局部特征时提供。整图转换省略本字段以自动匹配图纸配方。设置页码会覆盖整图配方并启用单页参数识别。'},
    region:{type:'array',minItems:4,maxItems:4,items:{type:'number'},description:'所选页左下角为原点，图纸毫米 xmin,ymin,xmax,ymax'},
    recipe:{type:'string',description:'可选，工作文件目录下绑定本图 SHA-256 的参数配方 JSON'},
  }},
};

export function cadToolForTurn(customScope) {
  if(customScope)return pdfDwgTool;
  const {path,mode,recipe,genericOnly}=pdfDwgTool.inputSchema.properties;
  return {...pdfDwgTool,inputSchema:{...pdfDwgTool.inputSchema,properties:{path,mode,recipe,genericOnly}}};
}

async function runWorker(job,signal) {
  const {python}=await runtimeDependencies();
  signal.throwIfAborted();
  return new Promise((resolve,reject)=>{
    let interrupted;
    const child=execFile(python,['-I','-B','-X','utf8','-u',worker],{
      cwd:job,windowsHide:true,maxBuffer:4*1024*1024,encoding:'utf8',
      env:{...process.env,PYTHONIOENCODING:'utf-8'},
    },(error,stdout,stderr)=>{
      clearTimeout(timer);
      signal.removeEventListener('abort',onAbort);
      if(interrupted) reject(interrupted);
      else if(error) reject(new Error(stderr.trim().split(/\r?\n/).at(-1)||'本机 CAD 转换进程未完成。'));
      else resolve();
    });
    function stop(reason) {
      if(interrupted || child.exitCode!==null) return;
      interrupted=reason;
      if(child.pid) execFile(join(process.env.SystemRoot,'System32','taskkill.exe'),['/pid',String(child.pid),'/t','/f'],
        {windowsHide:true},error=>{if(error)child.kill();});
    }
    const onAbort=()=>stop(signal.reason);
    const timer=setTimeout(()=>stop(new Error('图纸转换超时，可选择较小的参数化视图区重试。')),30*60*1000);
    signal.addEventListener('abort',onAbort,{once:true});
  });
}

export const convertPdfDwg=(args,context)=>runPdfJob(args,context,false);
export const inspectCadPdf=(args,context)=>runPdfJob(args,context,true);

async function runPdfJob(args,{cwd,signal},inspection) {
  const source=await projectFile(cwd,args.path);
  if(!source || !/^资料\/[^/]+\.pdf$/iu.test(source.relative))throw Error('请选取当前项目资料中的 PDF 图纸。');
  if(!inspection && !['editable','both','solid'].includes(args.mode))throw Error('请选择二维、二维参数化或三维实体转换。');
  if(args.genericOnly!==undefined && (typeof args.genericOnly!=='boolean' ||
      (args.genericOnly && (args.mode!=='both' || args.recipe))))throw Error('纯通用流程用于二维参数化，请使用 both 模式并省略配方。');
  if(inspection && args.offset!==undefined && (!Number.isSafeInteger(args.offset)||args.offset<0))throw Error('轮廓偏移无效。');
  if(args.page!==undefined && (!Number.isSafeInteger(args.page)||args.page<1))throw Error('所选页码无效。');
  if(args.region && (!args.page || !Array.isArray(args.region)||args.region.length!==4 ||
      !args.region.every(Number.isFinite)||args.region[0]>=args.region[2]||args.region[1]>=args.region[3]))throw Error('请指定页码和有效的视图区域。');
  const job=await mkdtemp(join(tmpdir(),'gearbot-dwg-'));
  let stage;
  try {
    const options={name:source.name,mode:inspection?'inspect':args.mode,page:args.page,region:args.region,offset:args.offset,genericOnly:args.genericOnly};
    if(args.recipe){
      const recipe=await projectFile(cwd,args.recipe);
      if(!recipe || !/^工作文件\/[^/]+\.json$/iu.test(recipe.relative) || (await stat(recipe.path)).size>1024*1024)
        throw Error('请选择工作文件目录中与本图对应的 JSON 配方。');
      options.recipe=join(job,'recipe.json');
      await copyFile(recipe.path,options.recipe);
    }
    await copyFile(source.path,join(job,'input.pdf'));
    await writeFile(join(job,'options.json'),JSON.stringify(options));
    await runWorker(job,signal);
    signal.throwIfAborted();
    const report=JSON.parse(await readFile(join(job,'result.json'),'utf8'));
    if(inspection)return report;
    if((args.genericOnly===true)!==(report.genericOnly===true))throw Error('转换记录与本轮选择的配方模式不符。');
    const folder='CAD-'+randomUUID().slice(0,12);
    stage=await mkdtemp(join(cwd,'.cad-'));
    await cp(join(job,'delivery'),stage,{recursive:true});
    signal.throwIfAborted();
    await rename(stage,join(cwd,folder));
    stage=undefined;
    const names=report.parametric?.parameters??[];
    const fallback=report.parametric?.coverageStats?.fallbackReason;
    const dimensions=report.parametric?.coverageStats?.dimensionRecognition;
    const pendingDimensions=(dimensions?.witnessed??0)-(dimensions?.wholeDimensions??0)-(dimensions?.retainedReferences??0);
    const layout=report.parametric?.coverageStats?.readoutLayout;
    const overlapping=layout && new Set(['nominal','trial','nativeEdit']
      .flatMap(phase=>layout[phase]?.overlapHandles??[])).size;
    const readoutOnly=report.parametric?.coverageStats?.annotationSelection?.readoutOnly;
    const ambiguousReadouts=report.parametric?.coverageStats?.readoutReplacement?.ambiguousRecipeReadouts.length;
    const sheetReview=report.parametric?.coverageStats?.fullSheetReview??report.fullSheetReview;
    const stats=report.parametric?.coverageStats;
    const pendingTargets=stats?.pendingGeometryControls??[];
    const pendingCallouts=stats?.pendingCalloutViews??[];
    const toleranceFailed=stats?.toleranceTrials?.status==='partial';
    const hatchFailed=Object.values(stats?.hatchChecks??{}).some(phase=>phase.error);
    const annotationWarnings=[
      fallback?'高级特征验证未通过，已交付单独复核的基础轮廓。'+fallback:undefined,
      overlapping?`有 ${overlapping} 处参数标注在复载或试改后仍与图线相交，句柄见转换记录。`:undefined,
      ambiguousReadouts?`有 ${ambiguousReadouts} 处新旧尺寸文字的归属需复核，句柄见转换记录。`:undefined,
      readoutOnly?`有 ${readoutOnly} 处读数已联动，原图引线或界线归属仍需复核。详见《图面标注复核》。`:undefined,
      pendingTargets.length?`有 ${pendingTargets.length} 项设计量尚缺实际轮廓或工艺边界证据，详见参数索引。`:undefined,
      report.dimensionReviewError?`原图尺寸清单未完成：${report.dimensionReviewError}`:undefined,
      pendingCallouts.length?`有 ${pendingCallouts.length} 处读数在标注所在视图缺少几何关联，详见图面标注复核。`:undefined,
      stats?.pendingViews?.length?`有 ${stats.pendingViews.length} 个视图存在待绑定标注或待确认基准，位置见转换记录。`:undefined,
      toleranceFailed?'公差单项或工作状态复核存在缺项，涉及的尺寸和读数见转换记录。':undefined,
      hatchFailed?'关联填充与保存后的材料边界仍需核对，具体边界见转换记录。':undefined,
      sheetReview?.pending?`整图登记 ${sheetReview.linked} 处已验证标注、${sheetReview.pending} 处待核对候选，按页码、图面位置和原因查看《整图尺寸核对》。`:undefined,
    ].filter(Boolean).join(' ');
    return {state:report.parameterError||report.solidError||annotationWarnings||pendingDimensions>0?'partial':'verified',pageCount:report.pages.length,objects:report.objects,
      coverageWarning:annotationWarnings||
        (
        pendingDimensions>0?`有 ${pendingDimensions} 处尺寸候选仍需核对端点、读数或比例，保留对应原图标注。`:
        report.parametric?.coverageStats?.skippedDenseLinework?'密集线组已保留原样，视图中的功能尺寸需沿标注界线核对后再绑定。':undefined),
      sha256:report.sha256,genericOnly:report.genericOnly===true,parameterCount:names.length,parameters:names.slice(0,60),changedGeometry:report.parametric?.changedGeometry,
      parameterIndex:report.parametric ? folder+'/参数索引.csv' : undefined,
      linkageIndex:report.parametric?.coverage?.linkageGraph?.links?.length ? folder+'/联动关系.csv' : undefined,
      linkageSummary:report.parametric?.coverage?.linkageGraph?.summary,
      generalPipeline:report.parametric?.coverageStats?.generalPipeline,
      dimensionReview:sheetReview ? folder+'/整图尺寸核对.csv' : undefined,
      dimensionReviewStats:sheetReview,
      coverageStats:report.parametric?.coverageStats,
      parameterError:report.parameterError,solid:report.solid,solidError:report.solidError,
      maxBindingErrorMm:report.parametric?.maxBindingErrorMm,parameterPreview:report.parametric?.parameterTable?.slice(0,12),
      imageAssets:report.imageAssets,coverage:report.parametric && '完整参数、单位、几何对象数和改参记录见参数索引。parameters 展示前 60 项，parameterPreview 展示前 12 行。',
      files:report.files.map(name=>folder+'/'+basename(name))};
  } finally {
    if(stage) await rm(stage,{recursive:true,force:true,maxRetries:4});
    await rm(job,{recursive:true,force:true,maxRetries:4});
  }
}
