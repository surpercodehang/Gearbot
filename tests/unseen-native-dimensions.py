"""Build an unregistered engineering PDF and verify native CAD selection."""
from contextlib import chdir
import json
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory

import ezdxf
import pymupdf as pdf
from ezdxf import bbox
from fontTools.pens.basePen import BasePen
from fontTools.ttLib import TTFont


K = 72 / 25.4
HEIGHT = 110


def xy(x, y):
    return (x*K, (HEIGHT-y)*K)


def line(page, a, b, width=.16):
    page.draw_line(xy(*a), xy(*b), width=width*K)


def arrow(page, x, y, dx, dy, kind):
    points=[(x,y),(x+dx-.28*dy,y+dy+.28*dx),(x+dx+.28*dy,y+dy-.28*dx)]
    if kind=='split':
        for a,b in zip(points,points[1:]+points[:1]):
            line(page,a,b,.1)
    else:
        page.draw_polyline([xy(*p) for p in points+points[:1]], width=.09*K if kind=='outline' else 0,
                           color=(0,0,0) if kind=='outline' else None,
                           fill=None if kind=='outline' else (0,0,0), closePath=True)


class PdfPen(BasePen):
    def __init__(self, glyphs, shape, x, y, size):
        super().__init__(glyphs)
        self.shape,self.x,self.y,self.size=shape,x,y,size

    def pdf_point(self, point):
        return xy(self.x+self.size*point[0], self.y+self.size*point[1])

    def _moveTo(self, point):
        self.current=self.first=point

    def _lineTo(self, point):
        self.shape.draw_line(self.pdf_point(self.current),self.pdf_point(point))
        self.current=point

    def _curveToOne(self, a, b, c):
        self.shape.draw_bezier(*map(self.pdf_point,(self.current,a,b,c)))
        self.current=c

    def _closePath(self):
        if self.current!=self.first:
            self._lineTo(self.first)


def vector_numbers(page, label, x, y):
    with TTFont(Path(os.environ['SystemRoot'])/'Fonts/arial.ttf') as font:
        scale=2.15/font['head'].unitsPerEm
        glyphs,code=font.getGlyphSet(),font.getBestCmap()
        for char in label:
            shape=page.new_shape()
            glyph=glyphs[code[ord(char)]]
            glyph.draw(PdfPen(glyphs,shape,x,y,scale))
            shape.finish(width=0,color=None,fill=(0,0,0),even_odd=True,closePath=False)
            shape.commit()
            x+=glyph.width*scale


def horizontal(page, min_x, max_x, height, left_foot, right_foot, label, *, outlined=False, outside=False):
    mid=(min_x+max_x)/2
    for x,y in ((min_x,left_foot),(max_x,right_foot)):
        line(page,(x,y+.85),(x,height+1.35))
    line(page,(min_x,height),(mid-3.2,height))
    line(page,(mid+3.2,height),(max_x,height))
    arrow(page,min_x,height,1.30,0,'split' if outlined else 'filled')
    arrow(page,max_x,height,-1.30,0,'split' if outlined else 'filled')
    if outside:
        line(page,(max_x,height),(max_x+11,height))
        page.insert_text(xy(max_x+5,height-.68),label,fontsize=2*K)
    elif outlined:
        vector_numbers(page,label,mid-2.65,height-.68)
    elif isinstance(label,tuple):
        page.insert_text(xy(mid-2.65,height+.35),label[0],fontsize=2*K)
        page.insert_text(xy(mid-2.65,height-1.75),label[1],fontsize=2*K)
    else:
        page.insert_text(xy(mid-2.65,height-.68),label,fontsize=2*K)


def vertical(page,min_y,max_y,width,foot,label):
    for y in (min_y,max_y):
        line(page,(foot+.85,y),(width+1.6,y))
    line(page,(width,min_y),(width,max_y))
    arrow(page,width,min_y,0,1.24,'outline')
    arrow(page,width,max_y,0,-1.24,'outline')
    page.insert_text(xy(width+1.6,(min_y+max_y)/2-.70),label,fontsize=2*K)


def make_pdf(target):
    doc=pdf.open()
    page=doc.new_page(width=190*K,height=HEIGHT*K)
    page.draw_rect(pdf.Rect(xy(31,61),xy(69,37)),width=.38*K)
    horizontal(page,31,69,77,61,61,'38.00',outside=True)
    vertical(page,37,61,84,69,'24')
    page.draw_rect(pdf.Rect(xy(111,62),xy(147,41)),width=.38*K)
    horizontal(page,111,147,76,62,62,'999.0')
    page.draw_rect(pdf.Rect(xy(112,26),xy(146,13)),width=.38*K)
    horizontal(page,112,146,34,26,26,('34.20','33.80'))
    page=doc.new_page(width=190*K,height=HEIGHT*K)
    outline=[(29,35),(75,35),(75,53),(54,53),(54,66),(29,66),(29,35)]
    page.draw_polyline([xy(*p) for p in outline],width=.39*K,closePath=True)
    horizontal(page,29,75,77,66,53,'23.00',outlined=True)
    page.insert_text(xy(30,30),'DETAIL SCALE 2:1',fontsize=2*K)
    page=doc.new_page(width=190*K,height=HEIGHT*K)
    for center,radii in (((32,32),(4,)),((71,48),(4,6))):
        for radius in radii:
            page.draw_circle(xy(*center),radius*K,width=.32*K)
    horizontal(page,32,71,78,31.15,47.15,'39.00')
    page.draw_rect(pdf.Rect(xy(48,79.70),xy(54.6,76.40)),width=.09*K)
    for (x,y) in ((32,32),(71,48)):
        line(page,(x,y),(104,y))
    line(page,(102,32),(102,48))
    arrow(page,102,32,0,1.28,'filled')
    arrow(page,102,48,0,-1.28,'filled')
    page.insert_text(xy(103.50,39.35),'16.00',fontsize=2*K)
    doc.save(target)


def check_rotated_layout(job):
    from convert import local_path, run_script
    from engine.cad_tools import ensure_engine_dll
    from engine.param_builder import ParametricDrawingBuilder

    base=job/'layout-base.dxf'
    doc=ezdxf.new('R2018')
    doc.modelspace().add_line((29,25),(29,69))
    doc.saveas(base)
    builder=ParametricDrawingBuilder(base)
    builder.add_tol_var('Seat','deviation',nominal=30,es=.028,ei=.015)
    handle=builder.add_param_linear_dim(
        (0,0),(0,'Seat'),(12,0),30,30,1,(10,10),vertical=True,text='%%c <>',
        dimtxt=1.5,dimdec=1,dimtdec=3,tol_param='Seat',horizontal_text=False,
        text_pos=(10,15),dimtmove=2,nominal_deviation_prefix='%%c ')
    drawing,rendered,_=builder.build(job,'layout-rotated')
    dimension=ezdxf.readfile(rendered).entitydb[handle]
    text,=dimension.get_geometry_block().query('MTEXT')
    assert abs(text.get_rotation()-90)<.01 and '\\S' in text.dxf.text
    x,y,_=text.dxf.insert
    dll=ensure_engine_dll()
    with chdir(job):
        log=run_script(drawing,'layout-rotated-audit',[
            '(setvar "FILEDIA" 0)',
            '(setq oldtrust (getvar "TRUSTEDPATHS"))',
            f'(setvar "TRUSTEDPATHS" (strcat oldtrust ";{local_path(dll.parent)}"))',
            f'(command "_.NETLOAD" "{local_path(dll)}")',
            '(setvar "TRUSTEDPATHS" oldtrust)',
            f'(entmakex (list \'(0 . "LINE") (cons 10 (list {x-3} {y-.2} 0)) (cons 11 (list {x+6} {y+.6} 0))))',
            'GBDIMCHECK','GBDIMLAYOUT','(command "_.DIMREGEN")','(command "_.REGENALL")','GBDIMCHECK',
            f'(command "_.DXFOUT" "{local_path(job/"layout-repaired.dxf")}" "16")'],
            extra_env={"GEARBOT_DISABLE_LIVE_READOUTS":"1"})
    assert re.findall(r'GBDIM_CHECK checked=1 moved=0 residual=(\d+)',log)==['1','0'],log
    assert f'GBDIM_OVERLAPS {handle}' in log
    repaired=ezdxf.readfile(job/'layout-repaired.dxf').entitydb[handle]
    assert abs(repaired.get_measurement()-dimension.get_measurement())<1e-7
    assert repaired.dxf.text_midpoint.distance(dimension.dxf.text_midpoint)>.25


def verify(report_file):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/pdf_dwg'))
    from convert import local_path, run_script
    from engine.param_builder import cold_reload_mutate
    report=json.loads(report_file.read_text(encoding='utf-8-sig'))
    checks=report['parametric']
    rows=checks['coverage']['sourceCallouts']
    assert {row['sourceText'] for row in rows}=={'38.00','24','23.00','34.20 / 33.80','39.00','16.00'},rows
    assert checks['verifiedWholeDimensions']==checks['changedWholeDimensions']==6
    assert checks['coverageStats']['nativeEditChecks']['readouts']==6
    assert {row['page'] for row in rows}=={1,2,3}
    review=checks['coverageStats']['fullSheetReview']
    assert review['linked']==6 and review['pending']==1,review
    assert review['pages']['1']['linked']==3 and review['pages']['2']['linked']==1,review
    lines=(report_file.parent/'整图尺寸核对.csv').read_text(encoding='utf-8-sig')
    assert '999.0' in lines and '标注值与端点量距不一致' in lines
    assert checks['coverageStats']['dimensionRecognition']['outlinedReadouts']==1
    assert checks['coverageStats']['dimensionRecognition']['unmatchedValue']==1
    layout=checks['coverageStats']['readoutLayout']
    assert layout['retainedExtensions']==1
    assert all(layout[phase]['overlapHandles']==[] for phase in ('nominal','trial','nativeEdit')),layout
    assert any(row['scale']==2 and row['sourceText']=='23.00' for row in rows)
    limits=next(row for row in rows if row.get('limits'))
    assert len(limits['limits'])==2 and '34.20^ 33.80' in limits['before']['text']
    assert limits['before']['text']!=limits['after']['text']
    with TemporaryDirectory(prefix='gearbot-native-selection-') as folder:
        job=Path(folder)
        drawing=job/'selection.dwg'
        shutil.copyfile(next(report_file.parent.glob('*-参数化.dwg')),drawing)
        raw=job/'selection.dxf'
        with chdir(job):
            run_script(drawing,'export',[f'(command "_.DXFOUT" "{local_path(raw)}" "16")'])
        doc=ezdxf.readfile(raw)
        assert doc.layers.get('PDF_VALUE_REFERENCE').is_off()
        assert any(e.plain_text().strip()=='999.0' and e.dxf.layer!='PDF_VALUE_REFERENCE'
                   for e in doc.modelspace().query('MTEXT TEXT'))
        outside=next(row for row in rows if row['sourceText']=='38.00')
        retained,=outside['retainedReadoutExtensions']
        attachment,=outside['linkedReadoutExtensions']
        assert attachment['handle']==retained
        leader=doc.entitydb[retained]
        assert leader.dxf.layer!='PDF_VALUE_REFERENCE' and not doc.layers.get(leader.dxf.layer).is_off()
        group=doc.groups.get(outside['selectionGroup'])
        assert group.dxf.selectable and {e.dxf.handle for e in group}=={outside['handle'],retained}
        points=[leader.dxf.start,leader.dxf.end] if leader.dxftype()=='LINE' else leader.get_points('xy')
        assert all(abs(y-77)<.01 for x,y,*_ in points)
        assert min(p[0] for p in points)<69.01 and max(p[0] for p in points)>79.99
        label=bbox.extents(doc.entitydb[outside['handle']].get_geometry_block().query('MTEXT TEXT'))
        assert label.has_data and not label.extmin.y+.015<77<label.extmax.y-.015
        queries=[]
        expected={}
        for row in rows:
            dim=doc.entitydb[row['handle']]
            lines=[e for e in dim.get_geometry_block().query('LINE') if e.dxf.start.distance(e.dxf.end)>2]
            assert len(lines)>=3
            x,y=dim.dxf.defpoint.x,dim.dxf.defpoint.y
            queries.append(f'(command "_.ZOOM" "_W" (list {x-55} {y-55}) (list {x+55} {y+55}))')
            for segment in lines:
                x,y,_=(segment.dxf.start+segment.dxf.end)/2
                i=len(expected)
                expected[str(i)]=dim.dxf.handle
                queries.append(f'(if (setq ss (ssget "_C" (list {x-.045} {y-.045}) (list {x+.045} {y+.045}))) '
                               '(progn (setq j 0) (repeat (sslength ss) (setq row (entget (ssname ss j)) j (1+ j)) '
                               f'(princ (strcat "\\nGBSEL {i} " (cdr (assoc 0 row)) " " (cdr (assoc 5 row)) "\\n")))))')
        with chdir(job):
            log=run_script(drawing,'selection',queries)
        hits=re.findall(r'^GBSEL (\d+) (\w+) ([0-9A-F]+)',log,re.M)
        selected={(i,k,h) for i,k,h in hits if h!=retained}
        assert selected=={(i,'DIMENSION',handle) for i,handle in expected.items()},hits
        shorter=job/'shorter.dxf'
        cold_reload_mutate(drawing,{outside['directControl']:37.35},shorter.with_suffix('.dwg'),
                           shorter,run_paramsync=False,load_live_sync=True)
        reopened=ezdxf.readfile(shorter)
        leader=reopened.entitydb[retained]
        dim=reopened.entitydb[outside['handle']]
        points=[leader.dxf.start,leader.dxf.end] if leader.dxftype()=='LINE' else leader.get_points('xy')
        near=points[attachment['inner']][0]
        tip=(dim.dxf.defpoint2,dim.dxf.defpoint3)[attachment['tip']].x
        assert abs(near-tip)<.005 and abs(near-68.35)<.005
        assert abs(abs(points[1][0]-points[0][0])-11)<.005
        check_rotated_layout(job)
        check_circle_positions(job,drawing,doc,report,rows)


def check_circle_positions(job, drawing, original, report, rows):
    from engine.param_builder import cold_reload_mutate

    page_offset=report['pages'][2]['x']
    horizontal_dim=next(row for row in rows if row['sourceText']=='39.00')
    vertical_dim=next(row for row in rows if row['sourceText']=='16.00')
    circles=sorted((circle for circle in original.modelspace().query('CIRCLE[layer=="PARAM_OUTLINE"]')
                    if circle.dxf.center.x>=page_offset),key=lambda circle:circle.dxf.radius)
    assert len(circles)==3
    for row,value,dx,dy in ((horizontal_dim,40.5,1.5,0),(vertical_dim,17.25,0,1.25)):
        staged=job/f"circle-position-{row['handle']}.dxf"
        cold_reload_mutate(drawing,{row['directControl']:value},staged.with_suffix('.dwg'),
                           staged,run_paramsync=False,load_live_sync=True)
        edited=ezdxf.readfile(staged)
        for circle in circles:
            changed=edited.entitydb[circle.dxf.handle]
            assert abs(changed.dxf.radius-circle.dxf.radius)<.005
            move=circle.dxf.center.x>page_offset+60
            delta=changed.dxf.center-circle.dxf.center
            assert abs(delta.x-(dx if move else 0))<.005
            assert abs(delta.y-(dy if move else 0))<.005
        for dim in (horizontal_dim,vertical_dim):
            original_size=float(dim['sourceText'])
            entity=edited.entitydb[dim['handle']]
            assert abs(entity.get_measurement()-(value if dim is row else original_size))<.005
            assert abs(entity.dxf.defpoint3.x-(page_offset+71+dx))<.005
            assert abs(entity.dxf.defpoint3.y-(48+dy))<.005


if __name__=='__main__':
    {'make':make_pdf,'verify':verify}[sys.argv[1]](Path(sys.argv[2]))
