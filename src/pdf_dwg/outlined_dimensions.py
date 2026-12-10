"""Read bounded vector glyphs through the installed Windows OCR runtime."""
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from unicodedata import normalize

import pymupdf


def read_outlined_labels(pages, crops, source=Path('source.pdf')):
    if not crops or not source.is_file() or os.name != 'nt':
        return {}
    shell=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    script=Path(__file__).with_name('read-dimension-text.ps1')
    coords={}
    with TemporaryDirectory(prefix='gearbot-dim-text-') as folder, pymupdf.open(source) as doc:
        folder=Path(folder)
        manifest=[]
        display={}
        for idx,(page_no,box,*turn) in enumerate(crops):
            if page_no not in display:
                page=doc[page_no-1]
                display[page_no]=(page.get_displaylist(),page.rect.height)
            drawing,height=display[page_no]
            ox=pages[page_no-1]['x']
            l,b,r,t=box
            to_points=72/25.4
            area=pymupdf.Rect((l-ox)*to_points,height-t*to_points,
                              (r-ox)*to_points,height-b*to_points)
            if area.is_empty:
                continue
            factor=min(18.0,900/max(area.width,area.height))
            matrix=pymupdf.Matrix(factor,factor).prerotate(turn[0] if turn else 0)
            pix=drawing.get_pixmap(matrix=matrix,clip=area,colorspace=pymupdf.csGRAY,alpha=False)
            if pix.width<12 or pix.height<12:
                continue
            path=folder/f'{idx}.png'
            pix.save(path)
            manifest.append(dict(id=idx,path=str(path)))
            coords[idx]=(~matrix,pix.x,pix.y,ox,height)
        if not manifest:
            return {}
        input_file=folder/'crops.json'
        input_file.write_text(json.dumps(manifest),encoding='utf-8')
        try:
            result=subprocess.run([str(shell),'-NoProfile','-NonInteractive','-ExecutionPolicy','RemoteSigned',
                                   '-File',str(script),str(input_file)],capture_output=True,
                                  timeout=min(120,30+len(manifest)//2),check=True,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
            readings=json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}
    found={}
    for item in readings:
        if item['lineCount'] not in (1,2) or not item['words']:
            continue
        idx=item['id']
        matrix,px,py,ox,height=coords[idx]
        lines=[''.join(word['text'] for word in item['words'] if word['line']==i)
               for i in range(item['lineCount'])]
        lines=[normalize('NFKC',line).replace('·','.') for line in lines]
        # Two neighboring descriptions in the same crop are not a limit
        # stack. Accept only two single values and defer their order/value
        # checks to the dimension parser.
        if len(lines)==2 and not all(re.fullmatch(r'[Ø⌀]?\d+(?:[.,]\d+)?',line) for line in lines):
            continue
        left,lower,right,upper=zip(*(w['rect'] for w in item['words']))
        k=25.4/72
        box=pymupdf.Rect(min(left)+px,min(lower)+py,max(right)+px,max(upper)+py)*matrix
        bounds=(ox+box.x0*k,(height-box.y1)*k,ox+box.x1*k,(height-box.y0)*k)
        found[idx]=('\n'.join(lines),bounds)
    return found
