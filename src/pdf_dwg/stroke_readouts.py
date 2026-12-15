"""Recognize plotted CAD numerals from local drafting font stroke geometry."""

from collections import defaultdict
from functools import lru_cache
import math

from ezdxf.fonts import shapefile
import numpy as np

from drawing_topology import read_stroke


FONTS=('simplex','txt','romans','isoct','isocp','complex','dim','geniso')
CHARACTERS='0123456789+-.()Ø⌀±'
ALPHA_CHARACTERS='MAXINRSCLE'
KEYWORDS=('MAX','MIN')
SCALE_WORD='SCALE'


def _samples(paths):
    cloud=np.concatenate(paths)
    lower=cloud.min(0)
    span=np.maximum(np.ptp(cloud,axis=0),.11*max(np.ptp(cloud,axis=0).max(),.001))
    segments=[]
    for path in paths:
        normalized=(path-lower)/span
        for a,b in zip(normalized,normalized[1:]):
            count=max(2,1+math.ceil(np.linalg.norm(a-b)*16))
            segments.append(np.linspace(a,b,count))
    return np.concatenate(segments)


def _dedup_templates(templates):
    """Drop byte/point-identical font exemplars while keeping every distinct glyph shape."""
    unique = []
    by_char = defaultdict(list)
    for char, exemplar in templates:
        ex = np.ascontiguousarray(exemplar, dtype=np.float64)
        e2 = np.einsum('ij,ij->i', ex, ex)
        duplicate = False
        for prev_ex, prev_e2 in by_char[char]:
            if prev_ex.shape == ex.shape and np.allclose(prev_ex, ex, atol=1e-4, rtol=0.0):
                duplicate = True
                break
        if not duplicate:
            item = (char, ex, e2)
            by_char[char].append((ex, e2))
            unique.append(item)
    return tuple(unique)


@lru_cache(maxsize=1)
def _templates():
    from engine.cad_tools import CAD_DIR
    templates=[]
    for name in FONTS:
        file=CAD_DIR/'Fonts'/(name+'.shx')
        if not file.is_file():
            continue
        try:
            font=shapefile.readfile(str(file))
            for char in CHARACTERS:
                glyph=font.render_shape(ord(char))
                paths=[np.array([tuple(point) for point in stroke.flattening(.18)]) for stroke in glyph.sub_paths()]
                paths=[path for path in paths if len(path)>1]
                if paths:
                    templates.append(('Ø' if char=='⌀' else char,_samples(paths)))
        except (OSError,ValueError,shapefile.ShapeFileException):
            continue
    return _dedup_templates(templates)


@lru_cache(maxsize=1)
def _alpha_templates():
    from engine.cad_tools import CAD_DIR
    templates=[]
    for name in FONTS:
        file=CAD_DIR/'Fonts'/(name+'.shx')
        if not file.is_file():
            continue
        try:
            font=shapefile.readfile(str(file))
            for char in ALPHA_CHARACTERS:
                glyph=font.render_shape(ord(char))
                paths=[np.array([tuple(point) for point in stroke.flattening(.18)]) for stroke in glyph.sub_paths()]
                paths=[path for path in paths if len(path)>1]
                if paths:
                    templates.append((char,_samples(paths)))
        except (OSError,ValueError,shapefile.ShapeFileException):
            continue
    return _dedup_templates(templates)


def _fast_p96(arr):
    """Exact linear-interpolated 96th percentile matching numpy.percentile(..., 96)."""
    n = arr.size
    if n <= 1:
        return float(arr[0]) if n == 1 else 0.0
    s = np.sort(arr)
    pos = 0.96 * (n - 1)
    lo = int(pos)
    hi = lo + 1
    if hi >= n:
        return float(s[n - 1])
    frac = pos - lo
    return float(s[lo] + frac * (s[hi] - s[lo]))


def _groups(items, axis, gap):
    result=[]
    high=-math.inf
    for item in sorted(items,key=lambda row:row[0][axis]):
        if not result or item[0][axis]>high+gap:
            result.append([])
            high=-math.inf
        result[-1].append(item)
        high=max(high,item[1][axis])
    return result


def _match_templates(group, templates, cutoff=.092):
    points=np.ascontiguousarray(_samples([item[2] for item in group]),dtype=np.float64)
    p2=np.einsum('ij,ij->i',points,points)
    best={}
    for char,exemplar,e2 in templates:
        d2=p2[:,None]+e2[None,:]-2.0*(points@exemplar.T)
        m0=np.sqrt(np.maximum(0.0,d2.min(0)))
        m1=np.sqrt(np.maximum(0.0,d2.min(1)))
        chamfer=float((m0.mean()+m1.mean())*0.5)
        h96=max(_fast_p96(m0),_fast_p96(m1))
        score=.82*chamfer+.18*h96
        prev=best.get(char)
        if prev is None or score<prev:
            best[char]=score
    if not best:
        return []
    floor=min(best.values())
    return sorted((v,k) for k,v in best.items() if v<=min(cutoff,floor+.010))[:3]


def _is_degree_ring(group, height, band_y_lo):
    box_min=np.min([item[0] for item in group],axis=0)
    box_max=np.max([item[1] for item in group],axis=0)
    w,h=box_max-box_min
    if not (.14*height<=w<=.48*height and .14*height<=h<=.48*height):
        return False
    if not .62<=w/max(h,1e-6)<=1.60:
        return False
    if box_min[1]<band_y_lo+.48*height:
        return False
    if len(group)==1:
        pts=group[0][2]
        if group[0][3].dxftype()=='CIRCLE':
            return True
        if len(pts)>=5 and np.linalg.norm(pts[0]-pts[-1])<=.12*height:
            return True
    return False


def _is_colon(group, height):
    if len(group)<2:
        return False
    box_min=np.min([item[0] for item in group],axis=0)
    box_max=np.max([item[1] for item in group],axis=0)
    w,h=box_max-box_min
    if w>.42*height or not .40*height<=h<=1.05*height:
        return False
    sub=_groups(group,1,.05*height)
    if len(sub)!=2:
        return False
    for part in sub:
        pmin=np.min([item[0] for item in part],axis=0)
        pmax=np.max([item[1] for item in part],axis=0)
        pw,ph=pmax-pmin
        if pw>.35*height or ph>.35*height:
            return False
    return True


def _alternatives(group, height):
    box_min=np.min([item[0] for item in group],axis=0)
    box_max=np.max([item[1] for item in group],axis=0)
    w,h=box_max-box_min
    if w<=.32*height and h<=.37*height:
        return [(0.,'.')]
    if w<=.34*height and h>=.72*height and any(
            abs(b[0]-a[0])<=.10*height and abs(b[1]-a[1])>=.50*height
            for item in group for a,b in zip(item[2],item[2][1:])):
        if w<=.22*height:
            return [(0.018,'1')]
        hits=_match_templates(group,_templates())
        if not any(ch=='1' for _,ch in hits):
            hits=sorted([*hits,(0.018,'1')],key=lambda r:r[0])
        return hits
    if w>1.28*height or h>.1+1.35*height:
        return []
    return _match_templates(group,_templates())


def _alpha_char(group, height, allowed):
    box_min=np.min([item[0] for item in group],axis=0)
    box_max=np.max([item[1] for item in group],axis=0)
    w,h=box_max-box_min
    if 'I' in allowed and w<=.36*height and h>=.72*height:
        if any(abs(b[0]-a[0])<=.10*height and abs(b[1]-a[1])>=.55*height
               for item in group for a,b in zip(item[2],item[2][1:])):
            return 0.020,'I'
    if w>1.28*height or h>.1+1.35*height or h<.62*height:
        return None
    subset=[t for t in _alpha_templates() if t[0] in allowed]
    hits=_match_templates(group,subset,cutoff=.095)
    return hits[0] if hits else None


def _extract_diameter_symbols(traces, size):
    """Detect CIRCLE or composed-ring + diagonal slash Ø symbols before band grouping.

    On stacked limit diameters (e.g. Ø 44.983 / 44.958), the Ø symbol is
    vertically centered between the upper and lower rows, which would otherwise
    merge both rows into one corrupted band. NX/PDF plotters frequently split
    the Ø ring into 2-4 ARC/SPLINE pieces plus a diagonal 2-point slash.
    """
    used=set()
    diameters=[]
    for idx,(low,high,pts,entity) in enumerate(traces):
        if entity.dxftype()!='CIRCLE' or idx in used:
            continue
        cx,cy=(low[0]+high[0])/2,(low[1]+high[1])/2
        r=float(high[0]-low[0])/2
        if not .14*size<=r<=.75*size:
            continue
        best=None
        for j,(sl,sh,spts,sent) in enumerate(traces):
            if j==idx or j in used or sent.dxftype()=='CIRCLE' or len(spts)!=2:
                continue
            a,b=spts[0],spts[1]
            d=b-a
            length=float(np.linalg.norm(d))
            if not 1.85*r<=length<=4.3*r or abs(d[0])<.15*r or abs(d[1])<r:
                continue
            u=d/length
            c_vec=np.array([cx,cy])-a
            perp=abs(c_vec[0]*u[1]-c_vec[1]*u[0])
            proj=float(np.dot(c_vec,u))/length
            if perp<.26*r and .18<=proj<=.82:
                best=(perp,j,sl,sh,sent)
                break
        if best is not None:
            _,j,sl,sh,sent=best
            used.add(idx)
            used.add(j)
            diameters.append((
                min(float(low[0]),float(sl[0])),
                min(float(low[1]),float(sl[1])),
                max(float(high[0]),float(sh[0])),
                max(float(high[1]),float(sh[1])),
                [entity,sent],
            ))
    # Pass 2: composed Ø rings (ARC/SPLINE/ELLIPSE or multi-pt polyline ring + diagonal slash).
    for j,(sl,sh,spts,sent) in enumerate(traces):
        if j in used or sent.dxftype()=='CIRCLE' or len(spts)!=2:
            continue
        a,b=spts[0],spts[1]
        d=b-a
        length=float(np.linalg.norm(d))
        if not (.35*size<=length<=2.4*size and abs(d[0])>=.12*size and abs(d[1])>=.45*size):
            continue
        if not .22<=abs(d[0])/max(abs(d[1]),1e-6)<=1.65:
            continue
        mid=(a+b)/2.0
        r_min=max(.14*size,length/4.3)
        r_max=min(.75*size,length/1.85)
        if r_min>r_max:
            continue
        ring_idxs=[]
        for k,(kl,kh,kpts,kent) in enumerate(traces):
            if k==j or k in used or kent.dxftype()=='CIRCLE':
                continue
            if len(kpts)<4 and kent.dxftype() not in ('ARC','SPLINE','ELLIPSE'):
                continue
            kw,kh_span=float(kh[0]-kl[0]),float(kh[1]-kl[1])
            if max(kw,kh_span)>2.35*r_max:
                continue
            if (kl[0]<mid[0]-1.45*r_max or kh[0]>mid[0]+1.45*r_max
                    or kl[1]<mid[1]-1.45*r_max or kh[1]>mid[1]+1.45*r_max):
                continue
            dists=np.linalg.norm(kpts-mid,axis=1)
            mean_d=float(dists.mean())
            if not (.70*r_min<=mean_d<=1.30*r_max):
                continue
            if float(dists.max()-dists.min())>max(.08,.55*mean_d):
                continue
            ring_idxs.append(k)
        if not ring_idxs:
            continue
        all_pts=np.vstack([traces[k][2] for k in ring_idxs])
        rmin=all_pts.min(0);rmax=all_pts.max(0)
        rw,rh=float(rmax[0]-rmin[0]),float(rmax[1]-rmin[1])
        if min(rw,rh)<2*r_min or not .76<=rw/max(rh,1e-6)<=1.32:
            continue
        cx,cy=float(rmin[0]+rmax[0])/2.0,float(rmin[1]+rmax[1])/2.0
        r=(rw+rh)/4.0
        if not (r_min<=r<=r_max and 1.85*r<=length<=4.3*r):
            continue
        u=d/length
        c_vec=np.array([cx,cy])-a
        perp=abs(c_vec[0]*u[1]-c_vec[1]*u[0])
        proj=float(np.dot(c_vec,u))/length
        if not (perp<.28*r and .15<=proj<=.85):
            continue
        # Keep only pieces that closely track this circle.
        kept=[k for k in ring_idxs
              if float(np.max(np.abs(np.linalg.norm(traces[k][2]-np.array([cx,cy]),axis=1)-r)))<=max(.06,.24*r)]
        if not kept:
            continue
        kpts_all=np.vstack([traces[k][2] for k in kept])
        has_curved=any(traces[k][3].dxftype() in ('ARC','SPLINE','ELLIPSE') for k in kept)
        if not has_curved and len(kpts_all)<8:
            continue
        angles=np.sort(np.arctan2(kpts_all[:,1]-cy,kpts_all[:,0]-cx))
        gaps=np.diff(np.concatenate([angles,[angles[0]+math.tau]]))
        if float(gaps.max())>math.radians(80):
            continue
        used.add(j)
        used.update(kept)
        ents=[sent]+[traces[k][3] for k in kept]
        diameters.append((
            min(float(sl[0]),float(rmin[0])),
            min(float(sl[1]),float(rmin[1])),
            max(float(sh[0]),float(rmax[0])),
            max(float(sh[1]),float(rmax[1])),
            ents,
        ))
    remaining=[row for i,row in enumerate(traces) if i not in used]
    return remaining,diameters


def _drop_scanline_fills(traces, size):
    """Strip dense clusters of >= 10 overlapping 2-point strokes (scanline-filled arrowheads/flags)."""
    seg_idxs=[i for i,row in enumerate(traces) if len(row[2])==2]
    if len(seg_idxs)<10:
        return traces
    pad=max(.05,.09*size)
    visited=set()
    drop=set()
    for seed in seg_idxs:
        if seed in visited:
            continue
        visited.add(seed)
        comp=[seed]
        queue=[seed]
        while queue:
            cur=queue.pop()
            cl,ch=traces[cur][0],traces[cur][1]
            for nb in seg_idxs:
                if nb in visited:
                    continue
                nl,nh=traces[nb][0],traces[nb][1]
                if nl[0]<=ch[0]+pad and nh[0]>=cl[0]-pad and nl[1]<=ch[1]+pad and nh[1]>=cl[1]-pad:
                    visited.add(nb)
                    comp.append(nb)
                    queue.append(nb)
        if len(comp)>=10:
            bmin=np.min([traces[i][0] for i in comp],axis=0)
            bmax=np.max([traces[i][1] for i in comp],axis=0)
            if max(float(bmax[0]-bmin[0]),float(bmax[1]-bmin[1]))<=1.65*size:
                # Require predominantly parallel segments (true scanline fill) so
                # faceted digits exploded into 2-point lines are never dropped.
                bins=defaultdict(int)
                for i in comp:
                    d=traces[i][2][1]-traces[i][2][0]
                    if float(np.linalg.norm(d))>1e-5:
                        bins[round((math.degrees(math.atan2(float(d[1]),float(d[0])))%180)/10)]+=1
                if max(bins.values(),default=0)>=.70*len(comp):
                    drop.update(comp)
    return [row for i,row in enumerate(traces) if i not in drop] if drop else traces


def _is_star_cluster(band, ref_height):
    """Detect a small superscript asterisk (*) drawn from 2-4 crossing strokes."""
    if not 2<=len(band)<=5:
        return False
    bmin=np.min([row[0] for row in band],axis=0)
    bmax=np.max([row[1] for row in band],axis=0)
    w,h=bmax-bmin
    if not (.22*ref_height<=w<=.85*ref_height and .22*ref_height<=h<=.85*ref_height):
        return False
    if not .60<=w/max(h,1e-6)<=1.65:
        return False
    return all(len(row[2])==2 for row in band)


def _match_word(word_groups, word, height):
    if len(word_groups)!=len(word):
        return None
    total=0.0
    for grp,ch in zip(word_groups,word):
        hit=_alpha_char(grp,height,{ch})
        if hit is None:
            return None
        total+=hit[0]
    return total/len(word)


def stroke_numbers(entities, size, turn=0, *, allow_radius=False, allow_degree=False, allow_limit_words=True,
                   require_degree=False, require_radius=False):
    """Return bounded line-level readings without choosing between similar digits."""
    traces=[]
    limit=max(.34,1.55*size)
    c,s=round(math.cos(math.radians(turn))),round(math.sin(math.radians(turn)))
    matrix=np.array(((c,s),(-s,c)))
    for entity in entities:
        if entity.dxftype()=='CIRCLE':
            r=float(entity.dxf.radius)
            if 2*r>limit:
                continue
            cx,cy=float(entity.dxf.center.x),float(entity.dxf.center.y)
            angles=np.linspace(0,2*math.pi,17)
            points=np.column_stack((cx+r*np.cos(angles),cy+r*np.sin(angles)))@matrix
            low,high=points.min(0),points.max(0)
            traces.append((low,high,points,entity))
            continue
        if not (stroke:=read_stroke(entity)):
            continue
        pts=stroke.points+(stroke.points[:1] if stroke.closed else [])
        points=np.array([tuple(p) for p in pts])@matrix
        low,high=points.min(0),points.max(0)
        if max(high-low)<=limit:
            traces.append((low,high,points,entity))
    traces,diameters=_extract_diameter_symbols(traces,size)
    traces=_drop_scanline_fills(traces,size)
    raw_bands=_groups(traces,1,max(.018,.04*size))
    # Identify small superscript star clusters (e.g. 241.4*) so they attach to
    # the number band below them rather than being dropped or left orphaned.
    stars=[]
    main_bands=[]
    for band in raw_bands:
        if _is_star_cluster(band,size):
            bmin=np.min([row[0] for row in band],axis=0)
            bmax=np.max([row[1] for row in band],axis=0)
            stars.append((bmin,bmax,[row[3] for row in band]))
            continue
        heights=[row[1][1]-row[0][1] for row in band if row[1][1]-row[0][1]>=.59*size]
        if heights:
            main_bands.append((band,float(np.median(heights))))
    # Split each vertical band into horizontally separated label clusters (> 1.45 * height)
    # so nearby neighboring dimensions or inspection badges cannot concatenate into one string.
    split_bands=[]
    for band,height in main_bands:
        for sub in _groups(band,0,1.45*height):
            sh=[row[1][1]-row[0][1] for row in sub if row[1][1]-row[0][1]>=.59*size]
            if sh:
                split_bands.append((sub,float(np.median(sh))))
    main_bands=split_bands
    # Compute band boxes for Ø and * attachment.
    band_boxes=[]
    for band,height in main_bands:
        bmin=np.min([row[0] for row in band],axis=0)
        bmax=np.max([row[1] for row in band],axis=0)
        band_boxes.append((float(bmin[0]),float(bmin[1]),float(bmax[0]),float(bmax[1]),height))
    # Map each Ø symbol to the matching right-adjacent band (upper band if straddling two stacked rows).
    dia_for_band={}
    for dx0,dy0,dx1,dy1,dents in diameters:
        dc=(dy0+dy1)/2
        hits=[]
        for bi,(bx0,by0,bx1,by1,bh) in enumerate(band_boxes):
            if -0.15*bh<=bx0-dx1<=1.6*bh and by0-1.1*bh<=dc<=by1+1.1*bh:
                hits.append((by1,bi))
        if hits:
            # Prefer the uppermost band so limit_label(upper, lower) gets upper.diameter=True cleanly.
            _,target=max(hits,key=lambda item:item[0])
            dia_for_band.setdefault(target,[]).extend(dents)
    star_for_band={}
    for smin,smax,sents in stars:
        for bi,(bx0,by0,bx1,by1,bh) in enumerate(band_boxes):
            if bx1-.6*bh<=smin[0]<=bx1+1.5*bh and by1-.35*bh<=smin[1]<=by1+1.35*bh:
                star_for_band.setdefault(bi,[]).extend(sents)
                break

    for bi,(band,height) in enumerate(main_bands):
        bx0,by0,bx1,by1,_=band_boxes[bi]
        groups=_groups(band,0,max(.006,.025*height))
        if not 1<=len(groups)<=16:
            continue
        def _gap(a_grp, b_grp):
            return min(float(i[0][0]) for i in b_grp)-max(float(i[1][0]) for i in a_grp)
        # Allow optional trailing or leading MAX/MIN word (with optional period)
        # separated by a word space (> 0.60 * height), without splitting around narrow '1' or '.'.
        limit_suffix=''
        limit_prefix=''
        word_cost=0.0
        core=list(groups)
        if allow_limit_words and len(core)>=5:
            # Check trailing MAX / MIN / MAX. / MIN.
            for tail_len in (4,3):
                if len(core)<=tail_len:
                    continue
                cand=core[-tail_len:]
                if _gap(core[-tail_len-1],cand[0])<=.60*height:
                    continue
                trimmed=cand[:-1] if tail_len==4 and _alternatives(cand[-1],height)==[(0.,'.')] else (cand if tail_len==3 else None)
                if not trimmed:
                    continue
                for kw in KEYWORDS:
                    c_kw=_match_word(trimmed,kw,height)
                    if c_kw is not None:
                        word_cost=c_kw
                        limit_suffix=' '+kw
                        core=core[:-tail_len]
                        break
                if limit_suffix:
                    break
            if not limit_suffix:
                for head_len in (4,3):
                    if len(core)<=head_len:
                        continue
                    cand=core[:head_len]
                    if _gap(cand[-1],core[head_len])<=.60*height:
                        continue
                    trimmed=cand[:-1] if head_len==4 and _alternatives(cand[-1],height)==[(0.,'.')] else (cand if head_len==3 else None)
                    if not trimmed:
                        continue
                    for kw in KEYWORDS:
                        c_kw=_match_word(trimmed,kw,height)
                        if c_kw is not None:
                            word_cost=c_kw
                            limit_prefix=kw+' '
                            core=core[head_len:]
                            break
                    if limit_prefix:
                        break
        if not 1<=len(core)<=12:
            continue
        # Check optional leading 'R' (for radii) and optional trailing '°' (for angles).
        prefix='Ø' if bi in dia_for_band else ''
        suffix=''
        rad_cost=0.0
        deg_cost=0.0
        if allow_radius and not prefix and len(core)>=2:
            r_hit=_alpha_char(core[0],height,{'R'})
            if r_hit is not None:
                rad_cost=r_hit[0]
                prefix='R'
                core=core[1:]
            elif len(core)>=3:
                # Support (R4.32)
                open_p=_alternatives(core[0],height)
                if any(ch=='(' for _,ch in open_p):
                    r_hit=_alpha_char(core[1],height,{'R'})
                    if r_hit is not None:
                        rad_cost=r_hit[0]
                        prefix='(R'
                        core=core[2:]
        if allow_degree and len(core)>=2 and _is_degree_ring(core[-1],height,by0):
            suffix='°'
            deg_cost=0.015
            core=core[:-1]
        if require_radius and not prefix:
            continue
        if require_degree and not suffix and not any(_is_degree_ring(g,height,by0) for g in core):
            continue
        if len(core)<(1 if (prefix or suffix) else 2):
            continue
        beam=[(0.,'')]
        for group in core:
            if allow_degree and _is_degree_ring(group,height,by0):
                chars=[(0.015,'°')]
            else:
                chars=_alternatives(group,height)
            if not chars:
                beam=[]
                break
            beam=sorted((cost+delta,token+char) for cost,token in beam for delta,char in chars)[:18]
        if beam:
            denom=len(core)+int(bool(rad_cost))+int(bool(deg_cost))
            ents=[item[3] for item in band]+dia_for_band.get(bi,[])+star_for_band.get(bi,[])
            out=[]
            for score,token in beam:
                full=f'{limit_prefix}{prefix}{token}{suffix}{limit_suffix}'
                out.append(((score+rad_cost+deg_cost+word_cost)/max(denom,1),full))
            yield out, ents


def stroked_scale_notes(space, page):
    """Recover 'SCALE N:M' detail-view notes plotted as single-stroke vector glyphs."""
    pnum=page['page']
    ox=page['x']
    layers=('PDF_',f'PDF{pnum}_')
    # Collect short thin vector strokes (typical drafting text height 2..7 mm).
    traces=[]
    for entity in space.query('LINE LWPOLYLINE'):
        if not entity.dxf.layer.startswith(layers):
            continue
        if entity.dxf.get('lineweight',-1)>18:
            continue
        stroke=read_stroke(entity)
        if stroke is None:
            continue
        pts=stroke.points+(stroke.points[:1] if stroke.closed else [])
        points=np.array([tuple(p) for p in pts])
        low,high=points.min(0),points.max(0)
        w,h=high-low
        if max(w,h)>7.5 or max(w,h)<.15:
            continue
        if not (ox-.05<=low[0] and high[0]<=ox+page['widthMm']+.05 and -.05<=low[1] and high[1]<=page['heightMm']+.05):
            continue
        traces.append((low,high,points,entity))
    notes=[]
    # Group traces into local horizontal lines via 2D proximity (dx <= 6.5 mm, y overlap within 0.22 mm)
    # so stray strokes elsewhere on a wide sheet cannot bridge adjacent rows.
    grid=defaultdict(list)
    for idx,row in enumerate(traces):
        lo,hi=row[0],row[1]
        for gx in range(math.floor(lo[0]/7),math.floor(hi[0]/7)+1):
            for gy in range(math.floor(lo[1]/4),math.floor(hi[1]/4)+1):
                grid[(gx,gy)].append(idx)
    visited=set()
    for seed in range(len(traces)):
        if seed in visited:
            continue
        queue=[seed]
        visited.add(seed)
        comp=[]
        while queue:
            cur=queue.pop()
            row=traces[cur]
            comp.append(row)
            lo,hi=row[0],row[1]
            for gx in range(math.floor((lo[0]-6.5)/7),math.floor((hi[0]+6.5)/7)+1):
                for gy in range(math.floor((lo[1]-.25)/4),math.floor((hi[1]+.25)/4)+1):
                    for nb in grid.get((gx,gy),()):
                        if nb in visited:
                            continue
                        nlo,nhi=traces[nb][0],traces[nb][1]
                        if nlo[0]<=hi[0]+6.5 and nhi[0]>=lo[0]-6.5 and nlo[1]<=hi[1]+.22 and nhi[1]>=lo[1]-.22:
                            visited.add(nb)
                            queue.append(nb)
        if len(comp)<8:
            continue
        heights=[float(r[1][1]-r[0][1]) for r in comp if 1.6<=r[1][1]-r[0][1]<=6.5]
        if len(heights)<6:
            continue
        height=float(np.median(heights))
        y_med=float(np.median([(r[0][1]+r[1][1])/2 for r in comp]))
        line_items=[r for r in comp if abs((r[0][1]+r[1][1])/2-y_med)<=.75*height and r[1][1]-r[0][1]<=1.45*height]
        groups=_groups(line_items,0,max(.02,.03*height))
        if not 8<=len(groups)<=30:
            continue
        # Scan sequentially for 'SCALE' followed by 'N:M'. Pre-check colon presence first.
        colon_positions={k for k,g in enumerate(groups) if _is_colon(g,height)}
        if not colon_positions:
            continue
        for start in range(len(groups)-7):
            tail_colons=[k-(start+5) for k in range(start+6,min(len(groups),start+12)) if k in colon_positions]
            if not tail_colons:
                continue
            if _match_word(groups[start:start+5],SCALE_WORD,height) is None:
                continue
            tail=groups[start+5:start+12]
            ci=tail_colons[0]
            left_g=tail[:ci]
            right_g=[]
            for g in tail[ci+1:]:
                alts=_alternatives(g,height)
                if not alts or alts[0][1] not in '0123456789.':
                    break
                right_g.append(g)
            if not 1<=len(left_g)<=3 or not 1<=len(right_g)<=3:
                continue
            def decode_num(gs):
                out=''
                for g in gs:
                    alts=_alternatives(g,height)
                    if not alts or alts[0][1] not in '0123456789.':
                        return None
                    out+=alts[0][1]
                try:
                    val=float(out)
                    return (out,val) if val>0 else None
                except ValueError:
                    return None
            num=decode_num(left_g)
            den=decode_num(right_g)
            if not num or not den:
                continue
            scale=num[1]/den[1]
            if not .05<=scale<=50:
                continue
            used_groups=groups[start:start+5+ci+1+len(right_g)]
            all_items=[item for g in used_groups for item in g]
            bmin=np.min([item[0] for item in all_items],axis=0)
            bmax=np.max([item[1] for item in all_items],axis=0)
            cx=(float(bmin[0])+float(bmax[0]))/2-ox
            cy=(float(bmin[1])+float(bmax[1]))/2
            sheet=bool(cx>.70*page['widthMm'] and cy<.15*page['heightMm'])
            notes.append(dict(x=cx,y=cy,scale=scale,sheet=sheet,text=f'SCALE {num[0]}:{den[0]}'))
            break
    return notes
