"""A missing witness must retain the entire printed engineering callout for review."""
from contextlib import chdir
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pymupdf

sys.path.insert(0,str(Path(__file__).resolve().parents[1] / "src/pdf_dwg"))
from dimension_review import source_labels


CALLOUTS = {
    '27.30 ± 0.08':'linear',
    '19 +0.05 / -0.02':'linear',
    'MIN. 8.5':'linear',
    '4X M8 X 1.25-6H THRU':'thread',
    '2X 0.7 X 45°':'chamfer',
    '3X Ø5.5 THRU':'holePattern',
    'Ø12 H7':'diameter',
    'R .75 TYP.':'radius',
    '(17.6 ± 0.04)':'reference',
}


def make_fixture(path):
    with pymupdf.open() as doc:
        for page_index in range(2):
            page=doc.new_page(width=500,height=500)
            page.draw_rect((30,35,108,90))
            labels=list(CALLOUTS) if page_index==0 else ['27.30 ± 0.08']
            labels+=['SHEET 2 OF 3','REV 1.25','M3','HRC 54-58','6.3','SCALE 2:1']
            for i,label in enumerate(labels):
                page.insert_text((160,45+27*i),label,fontsize=9)
            if page_index==0:
                page.draw_polyline([(105,72),(119,126),(148,126)],width=.65)
            else:
                # A PDF producer can place the tolerance in a new text object
                # several content commands after the nominal, even when the
                # two are adjacent on paper.
                page.insert_text((100,295),'39.40',fontsize=10)
                page.insert_text((200,345),'SECTION D',fontsize=10)
                page.insert_text((129,295),'±0.05',fontsize=10)
                # Two more pieces on different baselines must remain separate.
                page.insert_text((100,370),'17.50',fontsize=10)
                page.insert_text((200,425),'SECTION E',fontsize=10)
                page.insert_text((129,390),'±0.20',fontsize=10)
        doc.save(path)


def check(folder):
    make_fixture(folder/'source.pdf')
    pages=[dict(page=1,x=0),dict(page=2,x=200)]
    with chdir(folder):
        rows=[]
        source_labels(pages,{},rows)
        first=[row for row in rows if row['page']==1]
        identified={row['sourceText']:row['kind'] for row in first}
        assert identified==CALLOUTS, identified
        assert len(first)==len(identified)
        assert all(row['status']==('reference' if row['kind']=='reference' else 'pending') for row in rows)
        assert {r['sourceText'] for r in rows if r['page']==2}=={'27.30 ± 0.08','39.40 ±0.05'}
        before=list(rows)
        source_labels(pages,{},rows)
        assert rows==before
        selected=[]
        box=next(row['labelBoxMm'] for row in rows if row['page']==2 and row['sourceText']=='27.30 ± 0.08')
        source_labels(pages,{'page':2,'region':box},selected)
        assert len(selected)==1 and selected[0]['sourceText']=='27.30 ± 0.08'
        # A diameter-only witness cannot prove its full hole pattern or fit callout.
        pattern=next(r for r in first if r['kind']=='holePattern')
        seed=dict(pattern,sourceText='Ø5.5',kind='diameter',status='candidate',reason='awaitingReload')
        seeded=[seed]
        source_labels(pages,{'page':1},seeded)
        assert any(r['sourceText']=='3X Ø5.5 THRU' and r['status']=='pending' for r in seeded)
        tol=next(r for r in first if r['sourceText']=='27.30 ± 0.08')
        seeded=[dict(tol,sourceText='27.3±0.080')]
        source_labels(pages,{'page':1},seeded)
        assert len(seeded)==len(first)


if __name__=='__main__':
    if len(sys.argv)>1:
        make_fixture(Path(sys.argv[1]))
    else:
        with TemporaryDirectory(prefix='gearbot-callout-ledger-') as temp:
            check(Path(temp))
