"""Report which dimensions were found, verified, or retained for review."""

import csv
from collections import Counter
import re
from unicodedata import normalize

from dimension_glyphs import pdf_text_runs, union_boxes


NUMBER = r'\d+(?:[.,]\d+)?'
TOLERANCE = rf'(?:±{NUMBER}°?|[+-]{NUMBER}/[+-]{NUMBER})?'
LABELS = (
    ('chamfer', re.compile(rf'{NUMBER}[xX×]{NUMBER}°{TOLERANCE}')),
    ('holePattern', re.compile(rf'\d+[xX×](?:[Ø⌀Φ]|%%C){NUMBER}{TOLERANCE}(?:THRU|THROUGH)?')),
    ('radius', re.compile(rf'R{NUMBER}{TOLERANCE}(?:TYP\.?|MAX\.?|MIN\.?)?')),
    ('angle', re.compile(rf'{NUMBER}°{TOLERANCE}')),
    ('diameter', re.compile(rf'(?:[Ø⌀Φ]|%%C){NUMBER}{TOLERANCE}(?:MAX\.?|MIN\.?)?')),
    ('thread', re.compile(rf'M{NUMBER}[xX×]{NUMBER}(?:-\d+[A-Z])?(?:THRU)?')),
)

KIND = dict(linear='线性尺寸',diameter='直径',radius='半径',angle='角度',chamfer='倒角',
            holePattern='孔阵列',thread='螺纹',reference='参考尺寸')
REASON = dict(
    verified='原生读数和关联对象通过复载试改',
    unreadReadout='有尺寸线与界线，读数未确认',
    ambiguousOutlineText='转曲读数存在多个解释',
    sharedReadout='多条尺寸共享读数候选',
    unmatchedGeometry='界线未找到唯一的零件轮廓端点',
    overlappingGeometry='标注笔画与其他几何归属冲突',
    uncertainScale='视图比例未确认',
    unmatchedValue='标注值与端点量距不一致',
    unchangedReadout='没有找到能驱动读数的轮廓控制量',
    unmatchedBoreWalls='通孔壁线没有完成联动匹配',
    unmatchedToleranceControls='公差读数没有找到独立的几何控制量',
    unmatchedLimits='上下限未与几何控制量绑定',
    sourceLabelOnly='原图有读数，完整引线或轮廓归属尚需核对',
    referenceOnly='原图标记为参考尺寸',
    basicFallback='保留原图标注，已复核基础轮廓',
)


class FullSheetReviewRequired(ValueError):
    def __init__(self, review):
        super().__init__('密集图纸尚无通过证据匹配的设计尺寸，已保留二维底图及待核对标注。')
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
        for run in labels:
            for text,bounds in _phrases(run):
                value=_compact(text)
                reference=value.startswith('(') and value.endswith(')')
                body=value[1:-1] if reference else value
                kind=next((kind for kind,pattern in LABELS if pattern.fullmatch(body)),None)
                if not kind and not (reference and re.fullmatch(NUMBER,body)):
                    continue
                l,b,r,t=bounds
                box=[l-offset,b,r-offset,t]
                if region:=options.get('region'):
                    if not (region[0]<=box[0]<=box[2]<=region[2] and region[1]<=b<=t<=region[3]):
                        continue
                x,y=(l+r)/2-offset,(b+t)/2
                if any(row['page']==page and _near_box(row.get('labelBoxMm',()),x,y) for row in review):
                    continue
                key=page,round(x,2),round(y,2),value
                if key in seen:
                    continue
                seen.add(key)
                review.append(dict(page=page,kind='reference' if reference else kind,pointMm=[x,y],
                                   sourceText=text,labelBoxMm=box,status='reference' if reference else 'pending',
                                   reason='referenceOnly' if reference else 'sourceLabelOnly'))


def _phrases(run):
    yield run.text,run.box
    raw=''.join(char for char,_ in run.characters)
    words=list(re.finditer(r'\S+',raw))
    if len(words)>1:
        for word in words:
            start,stop=word.span()
            yield word.group(),union_boxes([box for _,box in run.characters[start:stop]])


def _compact(value):
    return ''.join(normalize('NFKC',value).upper().split())


def _near_box(box,x,y):
    return box and box[0]-.18<=x<=box[2]+.18 and box[1]-.18<=y<=box[3]+.18


def write_dimension_review(path, pages, review, callouts, table):
    verified={row['handle']:row for row in callouts if 'before' in row and 'after' in row}
    control_targets={row['name']:row['geometryTargets'] for row in table}
    for row in review:
        if source:=verified.get(row.get('dimensionHandle')):
            row.update(status='linked',reason='verified',before=source['before']['text'],after=source['after']['text'],
                       geometryTargets=control_targets.get(source['parameter'],0))
    ordered=sorted(review,key=lambda row:(row['page'],-row['pointMm'][1],row['pointMm'][0]))
    with path.open('w',encoding='utf-8-sig',newline='') as output:
        writer=csv.writer(output)
        writer.writerow(['页码','左下原点 X（图纸 mm）','左下原点 Y（图纸 mm）','标注类型','原图读数',
                         '结果','说明','参数','尺寸句柄','图面名义显示','试改显示','关联轮廓对象数'])
        labels=dict(linked='已复载验证',pending='待复核',reference='参考',candidate='待复载')
        for row in ordered:
            x,y=row['pointMm']
            writer.writerow([row['page'],round(x,3),round(y,3),KIND[row['kind']],row.get('sourceText',''),
                             labels[row['status']],REASON.get(row['reason'],row['reason']),
                             ' / '.join(row.get('parameters',())),row.get('dimensionHandle',''),
                             row.get('before',''),row.get('after',''),row.get('geometryTargets','')])
    counts=Counter(row['status'] for row in ordered)
    reasons=Counter(row['reason'] for row in ordered if row['status'] in ('candidate','pending'))
    return dict(linked=counts['linked'],pending=counts['pending']+counts['candidate'],reference=counts['reference'],
                pages={str(p['page']):dict(Counter(row['status'] for row in ordered if row['page']==p['page']))
                       for p in pages},pendingReasons=dict(reasons))
