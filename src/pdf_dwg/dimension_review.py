"""Report which dimensions were found, verified, or retained for review."""

import csv
from collections import Counter, defaultdict
from dataclasses import replace
from decimal import Decimal
from math import floor
import re
from unicodedata import normalize

from dimension_glyphs import axis_range, pdf_text_runs, union_boxes


NUMBER = r'(?:\d+(?:[.,]\d+)?|[.,]\d+)'
DEVIATION = rf'(?:[+-]{NUMBER}|0(?:[.,]0+)?)'
TOLERANCE = rf'(?:±{NUMBER}°?|{DEVIATION}/{DEVIATION})'
LIMIT = r'(?:(?:MAX|MIN)\.?)'
DIAMETER = r'(?:Ø|%%C)'
FIT = r'[A-Z]{1,2}\d{1,2}(?:/[A-Z]{1,2}\d{1,2})?'
COUNT = r'\d+[X-]'
THROUGH = r'(?:THRU|THROUGH|通孔|贯穿)'
THREAD_CLASS = r'-\d+[A-Z](?:/\d+[A-Z])?'
LABELS = (
    ('chamfer', re.compile(rf'(?:{COUNT})?{NUMBER}{TOLERANCE}?X{NUMBER}°{TOLERANCE}?')),
    ('holePattern', re.compile(rf'{COUNT}{DIAMETER}{NUMBER}{TOLERANCE}?(?:{FIT})?{THROUGH}?')),
    ('radius', re.compile(rf'(?:{COUNT})?R{NUMBER}{TOLERANCE}?(?:TYP\.?|{LIMIT})?')),
    ('angle', re.compile(rf'{NUMBER}°{TOLERANCE}?')),
    ('diameter', re.compile(rf'{LIMIT}?{DIAMETER}{NUMBER}{TOLERANCE}?(?:{FIT})?{LIMIT}?')),
    ('thread', re.compile(rf'(?:(?:{COUNT})?M{NUMBER}X{NUMBER}(?:{THREAD_CLASS})?{THROUGH}?'
                          rf'|{COUNT}M{NUMBER}(?:{THREAD_CLASS})?{THROUGH}?'
                          rf'|M{NUMBER}(?:{THREAD_CLASS}{THROUGH}?|{THROUGH}))')),
    ('linear', re.compile(rf'(?:{NUMBER}{TOLERANCE}|{LIMIT}{NUMBER}|{NUMBER}{LIMIT})')),
)

KIND = dict(linear='线性尺寸',diameter='直径',radius='半径',angle='角度',chamfer='倒角',
            holePattern='孔阵列',thread='螺纹',reference='参考尺寸')
REASON = dict(
    verified='原生读数和关联对象通过复载试改',
    unreadReadout='有尺寸线与界线，读数未确认',
    ambiguousOutlineText='转曲读数存在多个解释',
    sharedReadout='多条尺寸共享读数候选',
    unmatchedGeometry='界线未找到唯一的零件轮廓端点',
    unmatchedAngularGeometry='角度弧和两条实际斜边的对应关系还需核对',
    overlappingGeometry='标注笔画与其他几何归属冲突',
    uncertainScale='视图比例未确认',
    unmatchedValue='标注值与端点量距不一致',
    unchangedReadout='没有找到能驱动读数的轮廓控制量',
    unmatchedCenterControls='孔心位置有冲突或缺少独立控制量',
    unmatchedBoreWalls='通孔壁线没有完成联动匹配',
    unmatchedToleranceControls='公差读数没有找到独立的几何控制量',
    unmatchedLimits='上下限未与几何控制量绑定',
    sourceLabelOnly='原图有读数，完整引线或轮廓归属尚需核对',
    referenceOnly='原图标记为参考尺寸',
    linkedReference='参考读数已随所测轮廓复载更新',
    guideOnly='读数已绑定，实际零件或工艺边界仍待核对',
    ambiguousRecipeOwner='原图字形或尺寸链存在多个归属，需核对',
    nativeReadoutOnly='已找到对应原生标注，还需验证本视图的实际几何和改参读数',
    basicFallback='保留原图标注，已复核基础轮廓',
)


class FullSheetReviewRequired(ValueError):
    def __init__(self, review, reason=None):
        message='密集图纸尚无通过证据匹配的设计尺寸，已保留二维底图及待核对标注。'
        if reason:
            message=f'参数化复载未通过，已保留二维底图及待核对标注。{reason}'
        super().__init__(message)
        self.review=review


def source_labels(pages, options, review):
    """Add explicit labels beyond the linear arrow/extension recognizer."""
    runs=pdf_text_runs(pages)
    by_page={p['page']:p for p in pages}
    seen=set()
    for page, labels in runs.items():
        if options.get('page') and page!=options['page']:
            continue
        offset=by_page[page]['x']
        for run in _adjacent_callouts(labels):
            for text,bounds,kind in _phrases(run):
                reference=kind=='reference'
                value=_compact(text)
                l,b,r,t=bounds
                box=[l-offset,b,r-offset,t]
                if region:=options.get('region'):
                    if not (region[0]<=box[0]<=box[2]<=region[2] and region[1]<=b<=t<=region[3]):
                        continue
                x,y=(l+r)/2-offset,(b+t)/2
                if any(row['page']==page and _near_box(row.get('labelBoxMm',()),x,y)
                       and _represents(row.get('sourceText',''),value) for row in review):
                    continue
                key=page,round(x,2),round(y,2),value
                if key in seen:
                    continue
                seen.add(key)
                review.append(dict(page=page,kind='reference' if reference else kind,pointMm=[x,y],
                                   sourceText=text,labelBoxMm=box,status='reference' if reference else 'pending',
                                   reason='referenceOnly' if reference else 'sourceLabelOnly'))


def _label_kind(text):
    value=_compact(text)
    reference=value.startswith('(') and value.endswith(')')
    body=value[1:-1] if reference else value
    kind=next((kind for kind,pattern in LABELS if pattern.fullmatch(body)),None)
    if reference and (kind or re.fullmatch(NUMBER,body)):
        return 'reference'
    return kind


def _adjacent_callouts(runs):
    """Join separate PDF text objects only along an unambiguous common baseline."""
    grid=defaultdict(list)
    for idx,run in enumerate(runs):
        grid[floor(run.origin.x/8),floor(run.origin.y/8)].append(idx)
    following={}
    incoming=Counter()
    for idx,run in enumerate(runs):
        axis=run.direction
        low,high=axis_range(run.box,axis.orthogonal())
        height=high-low
        _,right=axis_range(run.box,axis)
        end=run.origin+axis*(right-run.origin.dot(axis))
        reach=min(6.,.48*height)+.15
        choices=[]
        for x in range(floor((end.x-reach)/8),floor((end.x+reach)/8)+1):
            for y in range(floor((end.y-reach)/8),floor((end.y+reach)/8)+1):
                for other in grid.get((x,y),()):
                    candidate=runs[other]
                    if idx==other or axis.dot(candidate.direction)<.9998:
                        continue
                    delta=candidate.origin-end
                    bot,top=axis_range(candidate.box,axis.orthogonal())
                    if ((candidate.origin-run.origin).dot(axis)>.05 and .7*height<=top-bot<=1.45*height and
                            -.035<=delta.dot(axis)<=reach and abs(delta.det(axis))<=.12*height):
                        choices.append(other)
        if len(choices)==1:
            following[idx]=choices[0]
            incoming[choices[0]]+=1
    following={idx:other for idx,other in following.items() if incoming[other]==1}
    starts=set(range(len(runs)))-set(following.values())
    visited=set()
    for idx in sorted(starts):
        chain=[runs[idx]]
        visited.add(idx)
        while idx in following:
            idx=following[idx]
            visited.add(idx)
            chain.append(runs[idx])
        pos=0
        while pos<len(chain):
            text=chain[pos].text
            last=pos
            for j in range(pos+1,len(chain)):
                text+=' '+chain[j].text
                if len(text)>120:
                    break
                if _label_kind(text):
                    last=j
            if last==pos:
                yield chain[pos]
            else:
                group=chain[pos:last+1]
                yield replace(group[0],text=' '.join(run.text for run in group),
                              box=union_boxes([run.box for run in group]))
            pos=last+1
    # Preserve individual readings on a circular text path.
    for idx in sorted(set(range(len(runs)))-visited):
        yield runs[idx]


def _phrases(run):
    if kind:=_label_kind(run.text):
        yield run.text,run.box,kind
        return
    raw=''.join(char for char,_ in run.characters)
    words=list(re.finditer(r'\S+',raw))
    pos=0
    while pos<len(words):
        start=words[pos].start()
        # Take the complete contiguous callout before considering individual
        # words. Long prose lines can contain multiple separate requirements.
        for last in range(min(len(words),pos+14)-1,pos-1,-1):
            stop=words[last].end()
            text=raw[start:stop]
            if kind:=_label_kind(text):
                yield text,union_boxes([box for _,box in run.characters[start:stop]]),kind
                pos=last+1
                break
        else:
            pos+=1


def _compact(value):
    value=normalize('NFKC',value).upper().translate(str.maketrans({'×':'X','⌀':'Ø','Φ':'Ø','−':'-'}))
    # A gap between two numeric tokens can separate independent readouts.
    return re.sub(r'(?<!\d)\s+|\s+(?![\d.,])','',value.strip()).replace('+/-','±')


def _represents(existing,value):
    # PDF text can be a fragment of an already recovered stack or callout.
    # Conversely, a bound hole diameter alone does not prove quantity or fit.
    def key(text):
        return re.sub(NUMBER,lambda m:format(Decimal(m[0].replace(',','.')).normalize(),'f'),
                      text.replace('%%C','Ø'))
    existing=key(_compact(existing))
    value=key(value)
    return bool(existing) and re.search(r'(?<!\d)'+re.escape(value)+r'(?![\d.,])',existing) is not None


def _near_box(box,x,y):
    return box and box[0]-.18<=x<=box[2]+.18 and box[1]-.18<=y<=box[3]+.18


def inspect_recipe_sheet(space, pages, options):
    """Read the untouched PDF import before a recipe replaces any annotation or contour."""
    from automatic_dimensions import discover_dimensions
    from angular_dimensions import discover_angles

    review, reserved = [], set()
    linear, _ = discover_dimensions(space,pages,{**options,'dimension_handles':reserved,'dimension_review':review})
    angular, _ = discover_angles(space,pages,options,reserved,review)
    reserved.update(e.dxf.handle for mark in angular for e in mark.strokes)
    source_labels(pages,options,review)
    labels=[(mark.review,{e.dxf.handle for e in mark.label.entities}) for mark in [*linear,*angular]]
    return review, reserved, labels


def _recipe_location(box,pages,options):
    for page in pages:
        if options.get('page') and options['page']!=page['page']:
            continue
        l,b,r,t=box
        local=[l-page['x'],b,r-page['x'],t]
        left,bottom,right,top=options.get('region') or (0,0,page['widthMm'],page['heightMm'])
        if left<=local[0]<=local[2]<=right and bottom<=b<=t<=top:
            return page,local
    return None


def _source_display(callout):
    from ezdxf.tools.text import plain_mtext
    original=callout.get('originalGlyphText','')
    text=original or callout.get('before',{}).get('text','')
    for code,symbol in [('c','Ø'),('d','°'),('p','±')]:
        text=re.sub('%%'+code,symbol,text,flags=re.I)
    return plain_mtext(text).replace('^',' / '),('原图文字' if original else '原图字形定位，读数来自名义复载')


def _recipe_candidate(row,page,box,callout,text):
    if row['page']!=page['page']:
        return False
    x,y=row['pointMm']
    existing=row.get('sourceText','')
    if existing and (not text or not _represents(text,_compact(existing))):
        return False
    witness=callout.get('sourceWitness')
    if witness and 'axis' in row and witness['axis']==row['axis']:
        mx,my=witness['midMm']
        if (abs(mx-page['x']-x)<.1 and abs(my-y)<.1 and
                abs(row['paperSpanMm']-witness['paperSpanMm'])<.16):
            return True
    if label:=row.get('labelBoxMm'):
        l,b,r,t=label
        return bool(existing and _near_box(box,(l+r)/2,(b+t)/2))
    if 'paperSpanMm' in row and _near_box(box,x,y) and 'value' in callout.get('before',{}):
        span=abs(callout['before']['value']*callout['scale'])
        return abs(row['paperSpanMm']-span)<min(.2,max(.08,span*.004))
    return False


def match_recipe_readouts(review, pages, options, labels, callouts, replacements):
    """Merge independently discovered marks and source-backed recipe occurrences on their original page."""
    by_handle={c['handle']:c for c in callouts if c.get('sourceGlyphHandles')}
    owners={h:set(c['sourceGlyphHandles']) for h,c in by_handle.items()}
    owners.update((r['handle'],set(r['sourceHandles'])) for r in replacements)
    candidates=defaultdict(set)
    index={id(row):i for i,row in enumerate(review)}
    for row,glyphs in labels:
        if glyphs:
            for h,owned in owners.items():
                if glyphs<=owned:
                    candidates[h].add(index[id(row)])
    exact={i for ids in candidates.values() for i in ids}
    locations={}
    glyph_owners=defaultdict(set)
    for handle,callout in by_handle.items():
        if not (location:=_recipe_location(callout['box'],pages,options)):
            continue
        for glyph in owners[handle]:
            glyph_owners[glyph].add(handle)
        page,box=location
        text,origin=_source_display(callout)
        locations[handle]=(page,box,text,origin)
        if not candidates[handle]:
            candidates[handle].update(i for i,row in enumerate(review)
                                      if i not in exact and _recipe_candidate(row,page,box,callout,text))
    reverse=Counter(i for ids in candidates.values() for i in ids)
    for replacement in replacements:
        handle=replacement['handle']
        if len(ids:=candidates[handle])==1 and reverse[i:=next(iter(ids))]==1:
            row=review[i]
            row['dimensionHandle']=handle
            if row['status']!='reference':
                row.update(status='pending',reason='nativeReadoutOnly')
    seen_ambiguous={}
    for handle,(page,box,text,origin) in locations.items():
        callout=by_handle[handle]
        glyphs=owners[handle]
        ids=candidates[handle]
        shared=any(len(glyph_owners[glyph])>1 for glyph in glyphs)
        unique=len(ids)==1 and reverse[next(iter(ids))]==1
        key=(page['page'],frozenset(glyphs))
        if key in seen_ambiguous:
            seen_ambiguous[key]['candidateHandles'].append(handle)
            continue
        same_glyph_row=shared and len(ids)==1 and all(
            owners[h]==glyphs for h,other in candidates.items() if ids & other)
        kind='reference' if callout.get('referenceOnly') else _label_kind(text)
        if not kind and 'Ø' in text:
            kind='diameter'
        if unique or same_glyph_row:
            row=review[next(iter(ids))]
        else:
            row=dict(page=page['page'],kind=kind or 'linear',pointMm=[(box[0]+box[2])/2,(box[1]+box[3])/2],
                     labelBoxMm=box,sourceText=text,readoutOrigin=origin,status='pending',reason='nativeReadoutOnly')
            review.append(row)
        if shared or (ids and not unique):
            row.update(status='pending',reason='ambiguousRecipeOwner',candidateHandles=[handle])
            seen_ambiguous[key]=row
            continue
        row.update(dimensionHandle=handle,recipeSource=True,view=callout['view'],
                   parameters=callout.get('parameters',[callout['parameter']]))
        if kind:
            row['kind']=kind
        if not row.get('sourceText'):
            row.update(sourceText=text,readoutOrigin=origin)
        if row['reason']=='unreadReadout':
            row.update(reason='nativeReadoutOnly')


def write_dimension_review(path, pages, review, callouts, table):
    verified={row['handle']:row for row in callouts if 'before' in row and 'after' in row}
    control_targets={row['name']:row['geometryTargets'] for row in table}
    for row in review:
        if source:=verified.get(row.get('dimensionHandle')):
            count=source.get('viewGeometryTargets',0 if row.get('recipeSource') else
                             control_targets.get(source['parameter'],0))
            status,reason=('linked','verified') if count else ('pending','guideOnly')
            if row.get('recipeSource') and source['before']['text']==source['after']['text']:
                status,reason='pending','unchangedReadout'
            if status=='linked' and (source.get('referenceOnly') or row['kind']=='reference'):
                status,reason='reference','linkedReference'
            row.update(status=status,reason=reason,before=source['before']['text'],after=source['after']['text'],
                       geometryTargets=count)
    ordered=sorted(review,key=lambda row:(row['page'],-row['pointMm'][1],row['pointMm'][0]))
    with path.open('w',encoding='utf-8-sig',newline='') as output:
        writer=csv.writer(output)
        writer.writerow(['页码','左下原点 X（图纸 mm）','左下原点 Y（图纸 mm）','标注类型','原图读数',
                         '结果','说明','参数','尺寸句柄','图面名义显示','试改显示','关联轮廓对象数','读数来源'])
        labels=dict(linked='已复载验证',pending='待复核',reference='参考',candidate='待复载')
        for row in ordered:
            x,y=row['pointMm']
            writer.writerow([row['page'],round(x,3),round(y,3),KIND[row['kind']],row.get('sourceText',''),
                             labels[row['status']],REASON.get(row['reason'],row['reason']),
                             ' / '.join(row.get('parameters',())),row.get('dimensionHandle',' / '.join(row.get('candidateHandles',()))),
                             row.get('before',''),row.get('after',''),row.get('geometryTargets',''),
                             row.get('readoutOrigin','原图识别' if row.get('sourceText') else '')])
    counts=Counter(row['status'] for row in ordered)
    reasons=Counter(row['reason'] for row in ordered if row['status'] in ('candidate','pending'))
    return dict(linked=counts['linked'],pending=counts['pending']+counts['candidate'],reference=counts['reference'],
                linkedReferences=sum(row['reason']=='linkedReference' for row in ordered),
                pages={str(p['page']):dict(Counter(row['status'] for row in ordered if row['page']==p['page']))
                       for p in pages},pendingReasons=dict(reasons))
