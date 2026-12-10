"""Keep PDF search text and replaced dimension readouts out of the plotted drawing."""
from collections import Counter, defaultdict
from math import floor
from pathlib import Path
import re
from unicodedata import normalize

from ezdxf import bbox
from ezdxf.addons import iterdxf
from ezdxf.math import Vec2
from ezdxf.tools.text import plain_mtext
import pymupdf

from source_callouts import REFERENCE_LAYER, hide_source_strokes, verify_hidden_strokes


def _text_key(value):
    text = normalize('NFKC', value).upper()
    for old, new in (('%%C', 'Ø'), ('⌀', 'Ø'), ('Φ', 'Ø'), ('%%P', '±'), ('%%D', '°'),
                     ('−', '-'), (',', '.')):
        text = text.replace(old, new)
    return re.sub(r'\s+', '', text)


def _sheet_text(spans, page_height, offset):
    paper_mm = 25.4 / 72
    def sheet_box(box):
        l, t, r, b = box
        return (offset+l*paper_mm, (page_height-b)*paper_mm,
                offset+r*paper_mm, (page_height-t)*paper_mm)

    positions = defaultdict(list)
    for span in spans:
        hidden = span['type'] == 3 or span['opacity'] == 0
        characters = span['chars']
        value = ''.join(chr(char[0]) for char in characters)
        for i, j in [(0, len(value)), *(word.span() for word in re.finditer(r'\S+', value))]:
            key = _text_key(value[i:j])
            if not key:
                continue
            left, top, right, bottom = zip(*(char[3] for char in characters[i:j]))
            box = sheet_box((min(left), min(top), max(right), max(bottom)))
            cells = tuple(sheet_box(char[3]) for token, char in zip(value[i:j], characters[i:j])
                          if not token.isspace())
            positions[key].append((box, hidden, cells))
    return positions


def search_text_matches(raw, pages, source=Path('source.pdf')):
    """Match imported text to PDF spans that have no visual ink."""
    by_text = defaultdict(list)
    sheet_visibility = []
    with pymupdf.open(source) as pdf:
        for sheet in pages:
            page = pdf[sheet['page']-1]
            text = _sheet_text(page.get_texttrace(), page.rect.height, sheet['x'])
            visible = set()
            has_search_text = False
            for key, spans in text.items():
                by_text[key].extend(spans)
                for box, hidden, _ in spans:
                    has_search_text |= hidden
                    if not hidden:
                        visible.add(box)
            if has_search_text:
                sheet_visibility.append((sheet['x'], sheet['x']+sheet['widthMm'], visible))
    if not sheet_visibility:
        return {}
    matched = {}
    for entity in iterdxf.modelspace(raw, types={'TEXT', 'MTEXT'}):
        x, y, _ = entity.dxf.insert
        height = entity.dxf.char_height if entity.dxftype() == 'MTEXT' else entity.dxf.height
        fits = [(box, hidden, cells) for box, hidden, cells in by_text.get(_text_key(entity.plain_text()), ())
                if box[0]-.35*height <= x <= box[2]+.35*height
                and box[1]-.35*height <= y <= box[3]+.35*height]
        if any(not hidden for _, hidden, _ in fits):
            continue
        if fits:
            boxes = {(box, cells) for box, _, cells in fits}
            matched[entity.dxf.handle] = next(iter(boxes)) if len(boxes) == 1 else None
            continue
        sheet = next((visible for l, r, visible in sheet_visibility if l-height <= x <= r+height), None)
        if sheet is not None and not _overlaps_visible_text(entity, sheet, height):
            # PDFIMPORT can concatenate separate spans into a note or a GD&T
            # frame. Treat the joined text as hidden only away from visible ink.
            matched[entity.dxf.handle] = None
    return matched


def _overlaps_visible_text(entity, boxes, height):
    if not boxes:
        return False
    bounds = bbox.extents([entity], fast=True)
    pad = 1.5*height
    return not bounds.has_data or any(
        l <= bounds.extmax.x+pad and r >= bounds.extmin.x-pad
        and b <= bounds.extmax.y+pad and t >= bounds.extmin.y-pad for l,b,r,t in boxes)


def hide_search_text(builder, handles):
    return hide_source_strokes(builder, (entity for handle in handles
        if (entity := builder.doc.entitydb.get(handle)) is not None and entity.is_alive))


def search_text_commands(handles, *, hide=False):
    """Mark or count source entities by their persistent AutoCAD handles."""
    lines = ['(setq gbTextCount 0)']
    if hide:
        lines.append(f'(command "_.-LAYER" "_New" "{REFERENCE_LAYER}" "_Off" "{REFERENCE_LAYER}" "")')
    action = (f'(entmod (subst (cons 8 "{REFERENCE_LAYER}") (assoc 8 e) e))' if hide else
              f'(and (= (cdr (assoc 8 e)) "{REFERENCE_LAYER}") '
              f'(< (cdr (assoc 62 (tblsearch "LAYER" "{REFERENCE_LAYER}"))) 0))')
    for i in range(0, len(handles), 80):
        items = ' '.join(f'"{handle}"' for handle in handles[i:i+80])
        lines.append(f'(foreach h \'({items}) (if (and (setq id (handent h)) (setq e (entget id)) '
                     f'{action}) (setq gbTextCount (1+ gbTextCount))))')
    lines.append('(princ (strcat "\\nGBSEARCHTEXT " (itoa gbTextCount) "\\n"))')
    return lines


def verify_search_text_log(log, handles):
    result = re.search(r'(?m)^GBSEARCHTEXT (\d+)', log)
    if not result or int(result[1]) != len(handles):
        raise ValueError('AutoCAD 未能隐藏全部无可见笔画的 PDF 搜索文字。')


def recipe_readouts(builder, dimensions, shadow_text):
    """Replace exact source text only when the new readout has unique local ownership."""
    if not dimensions:
        return dict(replaced=[], ambiguous=[])
    by_text = defaultdict(list)
    shadow_text = shadow_text or {}
    for entity in builder.msp.query('TEXT MTEXT'):
        if (entity.dxf.layer.startswith(('第', 'PDF_'))
                and entity.dxf.layer != REFERENCE_LAYER and not entity.dxf.get('invisible', 0)
                and entity.plain_text()):
            by_text[_text_key(entity.plain_text())].append(entity)
    matches = {}
    for handle in dimensions:
        dimension = builder.doc.entitydb[handle]
        block = dimension.get_geometry_block()
        texts = [e for e in block or [] if e.dxftype() in ('TEXT', 'MTEXT')]
        if len(texts) != 1:
            continue
        text = texts[0]
        key = _text_key(plain_mtext(text.dxf.text))
        if not re.search(r'\d', key) or not by_text.get(key):
            continue
        bounds = bbox.extents([text], fast=True)
        text_height = text.dxf.char_height if text.dxftype() == 'MTEXT' else text.dxf.height
        axis = _text_axis(text)
        mid = Vec2(bounds.center)
        along = abs(axis.x)*bounds.size.x + abs(axis.y)*bounds.size.y
        across = max(.3, text_height)
        # Use the rendered readout's orientation and the size of its own glyph run.
        # Allow imported alignment points to differ from the native center.
        candidates = []
        for source in by_text[key]:
            if abs(_text_axis(source).dot(axis)) < .995:
                continue
            hit = shadow_text.get(source.dxf.handle)
            if hit:
                (l, b, r, t), _ = hit
                center = Vec2((l+r)/2, (b+t)/2)
                # The source's searchable font and native dimension may have
                # different widths or justifications within the same line gap.
                distance = .45*(along + abs(axis.x)*(r-l) + abs(axis.y)*(t-b))
            else:
                center = Vec2(bbox.extents([source], fast=True).center)
                distance = .55*along
            delta = center-mid
            if abs(delta.det(axis)) <= .70*across and abs(delta.dot(axis)) <= distance:
                candidates.append(source)
        if candidates:
            matches[handle] = candidates
    ownership = Counter(source.dxf.handle for sources in matches.values() for source in sources)
    replaced, ambiguous = [], []
    outlines = _search_glyphs(builder, {source.dxf.handle: shadow_text[source.dxf.handle]
        for sources in matches.values() for source in sources if shadow_text.get(source.dxf.handle)})
    for handle, sources in matches.items():
        if len(sources) == 1 and ownership[sources[0].dxf.handle] == 1:
            source = sources[0]
            glyphs, uncertain = outlines.get(source.dxf.handle, ([], False))
            if uncertain:
                ambiguous.append(dict(handle=handle, sourceHandles=[source.dxf.handle]))
            if source.dxf.handle not in shadow_text or glyphs:
                hidden = hide_source_strokes(builder, [source, *glyphs])
                replaced.append(dict(handle=handle, sourceHandles=hidden))
        else:
            candidates = [source.dxf.handle for source in sources
                          if source.dxf.handle not in shadow_text or any(outlines.get(source.dxf.handle, ()))]
            if candidates:
                ambiguous.append(dict(handle=handle, sourceHandles=candidates))
    return dict(replaced=replaced, ambiguous=ambiguous)


def _text_axis(entity):
    return (Vec2(entity.get_text_direction()).normalize() if entity.dxftype() == 'MTEXT'
            else Vec2.from_deg_angle(entity.dxf.rotation))


def _search_glyphs(builder, labels):
    """Find vector digits corroborated by the positions of the PDF search characters."""
    cells = defaultdict(list)
    for handle, (_, glyph_boxes) in labels.items():
        for index, (l, b, r, t) in enumerate(glyph_boxes):
            pad = min(.22, .12*min(r-l, t-b))
            expanded = (l-pad, b-pad, r+pad, t+pad)
            for bx in range(floor(expanded[0]/20), floor(expanded[2]/20)+1):
                for by in range(floor(expanded[1]/20), floor(expanded[3]/20)+1):
                    cells[bx, by].append((handle, index, expanded))
    if not cells:
        return {}
    contained = defaultdict(lambda: defaultdict(list))
    for entity in builder.msp:
        kind = entity.dxftype()
        if kind not in ('LINE', 'LWPOLYLINE') or not entity.dxf.layer.startswith(('第', 'PDF_')):
            continue
        if entity.dxf.layer == REFERENCE_LAYER:
            continue
        start = entity.dxf.start if kind == 'LINE' else entity[0] if len(entity) else None
        if start is None or not (nearby := cells.get((floor(start[0]/20), floor(start[1]/20)))):
            continue
        if kind == 'LWPOLYLINE' and entity.has_arc:
            continue
        vertices = builder._entity_sample_points(entity)
        x, y = zip(*vertices)
        bounds = min(x), min(y), max(x), max(y)
        owners = [(handle, index) for handle,index,(l,b,r,t) in nearby
                  if l <= bounds[0] <= bounds[2] <= r and b <= bounds[1] <= bounds[3] <= t]
        if len(owners) == 1:
            handle, index = owners[0]
            contained[handle][index].append(entity)
    result = {}
    for handle, slots in contained.items():
        count = len(labels[handle][1])
        if count >= 2 and len(slots) == count:
            result[handle] = ([entity for group in slots.values() for entity in group], False)
        elif len(slots) >= max(2, count-1):
            result[handle] = ([], True)
    return result


def verify_replaced_readouts(doc, coverage):
    verify_hidden_strokes(doc, coverage.get('pdfSearchTextHandles', ()), 'PDF 搜索文字')
    for row in coverage.get('recipeReadouts', {}).get('replaced', ()):
        verify_hidden_strokes(doc, row['sourceHandles'], row['handle'])
        dim = doc.entitydb.get(row['handle'])
        if (dim is None or dim.dxftype() != 'DIMENSION'
                or sum(e.dxftype() in ('TEXT', 'MTEXT') for e in dim.get_geometry_block() or ()) != 1):
            raise ValueError(f"尺寸 {row['handle']} 复载后缺少唯一的原生读数。")
