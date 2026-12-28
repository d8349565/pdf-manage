"""One geometry-based reading layout shared by text copy and document exports."""
from dataclasses import replace
from collections import Counter, defaultdict
from statistics import median
from unicodedata import normalize
import re
import math


def _column_extent(items, size, *, short_sections=False):
    """Vertical extent supported by nearby lines, excluding isolated labels."""
    if short_sections:
        items = [item for item in items if len(item['text'].strip()) >= 8
                 and item['bbox'][2] - item['bbox'][0] >= size * 5]
    runs = []
    for item in items:  # sorted top to bottom
        top, bottom = item['bbox'][1::2]
        prose = short_sections and len(item['text'].strip()) >= 14 and item['bbox'][2]-item['bbox'][0] >= size * 7
        if not runs or top > runs[-1][1] + 3 * size:
            runs.append([top, bottom, 1, prose])
            row_top = top
        else:
            run = runs[-1]
            run[1] = max(run[1], bottom)
            if top - row_top > size / 2:
                row_top = top
                run[2] += 1
            run[3] |= prose
    if short_sections:
        pairs = [run for run in runs if run[2] >= 2 and run[3]]
        return (pairs[0][0], pairs[-1][1]) if len(pairs) >= 2 else None
    supported = [run for run in runs if run[2] >= 3]
    if supported:
        return supported[0][0], supported[-1][1]
    return None


def _note_markers(left, right, top, bottom, size):
    """Short numbered margin markers belong beside their text, not in a column."""
    lane = [x for x in left if top <= sum(x['bbox'][1::2])/2 <= bottom]
    if len(lane) < 3 or not all(x.get('ocr_glyphs') for x in lane):
        return False
    if not all(x['bbox'][2]-x['bbox'][0] <= size*2.2 and
               re.fullmatch(r'[([]?[\dA-Za-z*†‡]{1,3}[.)\]]?',x['text'].strip()) for x in lane):
        return False
    starts = [x['bbox'][0] for x in lane]
    if max(starts)-min(starts) > size:
        return False
    peers = [x for x in right if x['bbox'][2]-x['bbox'][0] >= size*5]
    return sum(any(abs(sum(x['bbox'][1::2])-sum(y['bbox'][1::2])) <= size
                   and y['bbox'][0]-x['bbox'][2] < size*5 for y in peers)
               for x in lane) >= max(3, len(lane)*.7)


def _column_cuts(fragments, *, pair_headings=False, short_sections=False):
    body=[item for item in fragments if not item.get('heading')]
    if len(body)<6:
        return [], None
    # Short aligned numeric fields remain rows rather than newspaper columns.
    if sum(sum(char.isdigit() for char in item['text'])>=max(1,len(item['text'].replace(' ','')))*.5
           for item in body)>len(body)*.5:
        return [], None
    size=median(item['size'] for item in body)
    body.sort(key=lambda item: item['bbox'][1])
    candidates=[]
    for end in sorted({item['bbox'][2] for item in body}):
        starts=[item['bbox'][0] for item in body if item['bbox'][0]>=end+max(15,size*1.2)]
        if not starts:
            continue
        start=min(starts)
        left=[item for item in body if item['bbox'][2]<=end+1]
        right=[item for item in body if item['bbox'][0]>=start-1]
        if min(len(left),len(right))<3:
            continue
        left_extent = _column_extent(left, size)
        right_extent = _column_extent(right, size)
        if short_sections:
            left_extent = _column_extent(left, size, short_sections=True) or left_extent
            right_extent = _column_extent(right, size, short_sections=True) or right_extent
        if not left_extent or not right_extent:
            continue
        top = max(left_extent[0], right_extent[0])
        bottom = min(left_extent[1], right_extent[1])
        overlap=bottom-top
        extent = min(left_extent[1] - left_extent[0], right_extent[1] - right_extent[0])
        crossing=sum(min(item['bbox'][3],bottom)-max(item['bbox'][1],top) for item in body
                     if item['bbox'][0]<(end+start)/2<item['bbox'][2] and item['bbox'][1]<bottom and item['bbox'][3]>top)
        if overlap>0 and overlap>=extent*.5 and crossing<=overlap*.25:
            if _note_markers(left, right, top, bottom, size):
                continue
            candidates.append((start-end,(start+end)/2,top,bottom))
    chosen=[]
    # A ragged short section can offer a wider gap halfway down the page.
    # In scan mode prefer the gutter with evidence over the whole section.
    rank = (lambda gap: (gap[3] - gap[2], gap[0])) if short_sections else None
    for candidate in sorted(candidates, key=rank, reverse=True):
        if all(abs(candidate[1]-other[1])>size*3 and
               any(min(candidate[1],other[1])<=item['bbox'][0] and item['bbox'][2]<=max(candidate[1],other[1])
                   for item in body) for other in chosen):
            chosen.append(candidate)
        if len(chosen)==3:
            break
    cuts=sorted(item[1] for item in chosen)
    if not chosen:
        return [],None
    top,bottom=min(item[2] for item in chosen),max(item[3] for item in chosen)
    if pair_headings:
        # The widest clear gap can be proved by short lines in one subsection.
        # Once the gutter is known, include longer lines that still fit their lane.
        lanes = [[] for _ in range(len(cuts)+1)]
        for item in body:
            left, _, right, _ = item['bbox']
            if not any(left < cut < right for cut in cuts):
                lanes[sum(left >= cut for cut in cuts)].append(item)
        extents = [_column_extent(lane, size) for lane in lanes]
        if all(extents):
            top = min(top, max(extent[0] for extent in extents))
            bottom = max(bottom, min(extent[1] for extent in extents))
    # Extend through neighbouring lines, not through a distant page footer. The
    # overlap used to prove columns is not their complete reading extent.
    while True:
        previous=(top,bottom)
        for item in body:
            box=item['bbox']
            if not any(box[0]<cut<box[2] for cut in cuts) and box[1]<=bottom+item['size']*3 and box[3]>=top-item['size']*3:
                top=min(top,box[1]);bottom=max(bottom,box[3])
        if previous==(top,bottom):break
    if pair_headings:
        from app.pdf2excel.analyzer import text_rows

        # Begin the column section at a nearby, aligned row of lane titles.
        # A lone page title remains outside the columns.
        titles = [item for item in fragments if len(item['text']) <= 50
                  and item['bbox'][1] <= top+item['size']*.65
                  and item['bbox'][3] >= top-item['size']*3
                  and not any(item['bbox'][0]<cut<item['bbox'][2] for cut in cuts)]
        rows = list(reversed(text_rows(titles)))
        # Skew and inherited line breaks can stagger the two column titles.
        # Also consider the nearest individually supported heading in each lane.
        staggered = {}
        for item in sorted(fragments, key=lambda entry: entry['bbox'][3]):
            left, start, right, end = item['bbox']
            if (item.get('heading') and start <= top and end >= top-item['size']*5
                    and not any(left < cut < right for cut in cuts)):
                staggered[sum(left >= cut for cut in cuts)] = item
        if staggered:
            row = list(staggered.values())
            if max(item['bbox'][1] for item in row)-min(item['bbox'][1] for item in row) <= size*4:
                rows.append(row)
        for row in rows:
            lanes = {sum(item['bbox'][0]>=cut for cut in cuts) for item in row}
            sizes = [item['size'] for item in row]
            if (len(row) == len(lanes) == len(cuts)+1 and any(item.get('heading') for item in row)
                    and max(sizes) <= min(sizes)*1.4):
                top = min(top, *(item['bbox'][1] for item in row))
                for item in row:
                    item['column_title'] = True
                break
    return cuts,(top,bottom)


def _row_order(items):
    from app.pdf2excel.analyzer import text_rows
    rows=text_rows([item for item in items if item['kind']=='text'])
    y={id(item):min(part['bbox'][1] for part in row) for row in rows for item in row}
    return sorted(items,key=lambda item:(y.get(id(item),item['bbox'][1]),item['bbox'][0]))


def _reading_order(items, cuts, region):
    if not cuts:
        return _row_order(items)
    spanning=[]
    columns=[]
    for item in items:
        box=item['bbox']
        if box[3]<region[0] or box[1]>region[1] or any(box[0]<cut<box[2] for cut in cuts):
            for key in ('column','column_count','column_bounds'):
                item.pop(key,None)
            spanning.append(item)
        else:
            item['column']=sum(box[0]>=cut for cut in cuts)
            item['column_count']=len(cuts)+1
            columns.append(item)
    bounds=[]
    for column in range(len(cuts)+1):
        entries=[item['bbox'] for item in columns if item['column']==column]
        bounds.append((min(box[0] for box in entries),max(box[2] for box in entries)) if entries else (0,0))
    for item in columns:
        item['column_bounds']=tuple(bounds)
    result=[]
    for barrier in sorted(spanning,key=lambda item:item['bbox'][1]):
        above=[item for item in columns if item['bbox'][1]<barrier['bbox'][1]]
        result.extend(sorted(above,key=lambda item:(item['column'],item['bbox'][1],item['bbox'][0])))
        columns=[item for item in columns if item not in above]
        result.append(barrier)
    result.extend(sorted(columns,key=lambda item:(item['column'],item['bbox'][1],item['bbox'][0])))
    return result


def _cjk(char):
    return '\u3400'<=char<='\u9fff' or '\uf900'<=char<='\ufaff'


def _trim_runs(runs, *, end):
    """Keep the formatted runs in sync with the joined paragraph text."""
    copied = list(runs)
    while copied:
        index = -1 if end else 0
        run = copied[index]
        value = run['text'].rstrip().removesuffix('\u00ad') if end else run['text'].lstrip()
        if value:
            copied[index] = dict(run, text=value)
            break
        copied.pop(index)
    return copied


def join_paragraph_text(previous, current, *, reflow):
    tail=previous['text'].rstrip()
    head=current['text'].lstrip()
    if tail.endswith('\u00ad'):
        tail=tail[:-1]
        separator=''
    else:
        separator='' if tail.endswith('-') or (_cjk(tail[-1:]) and _cjk(head[:1])) else ' '
    tail_runs = previous.get('runs', [dict(text=tail)])
    head_runs = current.get('runs', [dict(text=head)])
    if reflow:
        tail_runs = _trim_runs(tail_runs, end=True)
        head_runs = _trim_runs(head_runs, end=False)
    return tail+separator+head, tail_runs+([dict(text=separator)] if separator else [])+head_runs


def _paragraphs(items, *, reflow=False, positioned_scan=False):
    text_items=[item for item in items if item['kind']=='text']
    margins={}
    line_steps = {}
    for column in {item.get('column',-1) for item in text_items}:
        entries=[item for item in text_items if item.get('column',-1)==column and not item.get('heading')
                 and not (reflow and item.get('tab_stops'))]
        if entries:
            rights=sorted(item['bbox'][2] for item in entries)
            margins[column]=(min(item['bbox'][0] for item in entries),rights[min(len(rights)-1,int(len(rights)*.85))])
        if reflow:
            steps = []
            for previous, current in zip(entries, entries[1:]):
                size = min(previous['size'], current['size'])
                step = current['bbox'][1]-previous['bbox'][1]
                if (size <= step <= size*3.2 and max(previous['size'],current['size']) <= size*1.2
                        and abs(current['bbox'][0]-previous['bbox'][0]) <= size*.7):
                    steps.append(step)
            if len(steps) >= 2:
                line_steps[column] = median(steps)
    output=[]
    for item in items:
        if item['kind']!='text':
            output.append(item)
            continue
        current=dict(item)
        preceding_line, first_word_width = current.pop('native_wrap', (None, 0))
        current['source_text']=item['text']
        current['last_line_box']=item['bbox']
        current['line_count']=1
        left,right=margins.get(item.get('column',-1),(item['bbox'][0],item['bbox'][2]))
        current['first_line_indent']=max(0,item['bbox'][0]-left) if item['bbox'][0]-left>=item['size']*1.3 else 0
        listed=bool(re.match(r'^(?:[•*]\s|[-]\s|\d+[.)、]\s*|[一二三四五六七八九十]+[、])',item['text']))
        if reflow:
            listed |= bool(re.match(r'^\[\s*(?:[√✓✔xXvV]\s*)?\]', item['text']))
        previous=output[-1] if output else None
        scan_pair = (positioned_scan and previous and previous.get('scanned') and current.get('scanned')
                     and previous['kind'] == 'text' and not previous.get('image_text') and not current.get('image_text')
                     and len(previous['source_text'].rsplit('\n', 1)[-1]) >= 24
                     and previous['text'].rstrip()[-1:] not in '。！？!?；;:：.'
                     and (item['text'].lstrip()[:1].islower() or _cjk(item['text'].lstrip()[:1])))
        if (previous and previous['kind']=='text' and not listed and not previous.get('heading')
                and not current.get('heading') and (scan_pair or not previous.get('positioned') and not current.get('positioned'))):
            box=previous['last_line_box']; gap=item['bbox'][1]-box[3]
            width=max(1,right-left)
            near_right=right-box[2]<=max(item['size']*1.3,width*.08)
            if box == preceding_line and right - box[2] < first_word_width:
                near_right = True
            same_column=previous.get('column',-1)==item.get('column',-1)
            if scan_pair:
                current_box = item['bbox']
                horizontal_overlap = min(box[2], current_box[2]) - max(box[0], current_box[0])
                same_column = (same_column and horizontal_overlap > 0
                               and abs(box[0] - current_box[0]) <= max(item['size'], previous['size']) * 1.5)
            normal_style=max(previous['size'],item['size'])<=min(previous['size'],item['size'])*1.2 and (reflow or previous['bold']==item['bold']) and abs(item.get('angle',0))<3 and abs(previous.get('angle',0))<3
            normal_gap=-item['size']*.2<=gap<=item['size']*.9
            continuation=item['bbox'][0]-left<item['size']*.8
            punctuation=previous['text'].rstrip()[-1:] in '。！？!?；;.'
            clear_stop=punctuation and right-box[2]>item['size']*.6
            if reflow:
                normal_style &= previous.get('fill_colour') == current.get('fill_colour')
                # Print can leave a ragged right edge within a paragraph.
                # A substantial line followed by a continuing clause at the
                # same indent need not reach the longest line in the column.
                head = item['text'].lstrip()[:1]
                tail = previous['text'].rstrip()[-1:]
                unfinished = tail not in '。！？!?；;:：.' and (head.islower() or _cjk(head))
                aligned = abs(box[0]-item['bbox'][0]) <= item['size']*.5
                near_right |= box[2]-box[0] >= width*.72 and aligned and unfinished
                step = line_steps.get(item.get('column',-1))
                # Wide printed leading varies by region. Only extend the gap
                # for a continuing phrase with local evidence of the spacing.
                normal_gap |= (step is not None and aligned and unfinished
                               and 0 <= gap and item['bbox'][1]-box[1] <= step*1.35)
                # A wide OCR box often includes leading above and below the
                # ink. Its neighbour may overlap a little despite a distinct
                # baseline. Infer the local margin, not the leftmost fragment
                # on the entire page (which may be a footer or a label).
                scan_clause = (previous.get('scanned') and current.get('scanned') and unfinished
                               and box[2]-box[0] >= width*.65 and not current.get('fill_colour')
                               and len(previous['source_text'].rsplit('\n',1)[-1]) >= 20)
                if scan_clause:
                    line_height = min(box[3]-box[1],item['bbox'][3]-item['bbox'][1])
                    normal_gap |= -line_height*.4 <= gap <= 0
                    continuation |= aligned
                if previous.get('list_indent'):
                    offset = item['bbox'][0] - previous['bbox'][0]
                    if (scan_clause and normal_style and normal_gap and same_column and near_right
                            and previous['line_count']==1 and item['size']*.6 <= offset <= min(width*.25,item['size']*6)
                            and '\t' not in previous['text']+current['text']):
                        previous['list_indent'] = offset
                    continuation = abs(item['bbox'][0] - previous['bbox'][0] - previous['list_indent']) < item['size']
                if previous.get('wrap_right') is not None:
                    near_right |= abs(previous['wrap_right'] - box[2]) <= 2 * item['size']
                    clear_stop = punctuation and previous['wrap_right'] - box[2] > item['size']*.6
            if same_column and normal_style and normal_gap and continuation and near_right and not clear_stop and '\t' not in previous['text']+current['text']:
                if scan_pair:
                    previous['text'] += '\n' + current['text']
                    previous['runs'] = [*previous['runs'], dict(text='\n'), *current['runs']]
                    previous['scan_line_height'] = (item['bbox'][1] - previous['bbox'][1]) / previous['line_count']
                else:
                    previous['text'], previous['runs'] = join_paragraph_text(previous, current, reflow=reflow)
                if reflow:
                    previous['wrap_right'] = current.get('wrap_right')
                    if 'fill_bbox' in previous and 'fill_bbox' in current:
                        previous['fill_bbox'] = (min(previous['fill_bbox'][0], current['fill_bbox'][0]),
                                                 previous['fill_bbox'][1],
                                                 max(previous['fill_bbox'][2], current['fill_bbox'][2]),
                                                 current['fill_bbox'][3])
                previous['source_text']+='\n'+current['source_text']
                previous['last_line_box']=item['bbox']
                previous['bbox']=(min(previous['bbox'][0],item['bbox'][0]),previous['bbox'][1],max(previous['bbox'][2],item['bbox'][2]),item['bbox'][3])
                previous['line_count']+=1
                continue
        if reflow and listed:
            current['list_indent'] = current['size'] * 1.5
        output.append(current)
    return output


def canonical_tables(page, tables):
    import pymupdf as p
    from app.pdf2excel.detector import _build_grid, _detect_merges
    if page.rotation == 0:
        return tables
    output = []
    for table in tables:
        bbox = tuple(p.Rect(table.bbox) * page.derotation_matrix)
        rectangles = [tuple(p.Rect(cell.bbox) * page.derotation_matrix) for cell in table.cells]
        xs, ys = _build_grid(rectangles, bbox)
        cells = []
        for cell, rectangle in zip(table.cells, rectangles):
            row, col, rows, cols = _detect_merges(rectangle, xs, ys)
            cells.append(replace(cell, row=row, col=col, row_span=rows, col_span=cols, bbox=rectangle))
        output.append(replace(table, bbox=bbox, cells=cells, row_count=len(ys)-1, col_count=len(xs)-1,
                              col_widths=[b-a for a,b in zip(xs,xs[1:])], row_heights=[b-a for a,b in zip(ys,ys[1:])]))
    return output


def _positioned_line_parts(chars, sizes, direction):
    """Keep distant fields in separate editable frames, with their own coordinates."""
    if abs(direction[1]) > .1 or direction[0] <= 0:
        return [(chars,sizes)]
    groups=[]; current=[]; current_sizes=[]
    for char,size in zip(chars,sizes):
        box=char['bbox']
        wide_space=char['c'].isspace() and box[2]-box[0]>size*.8
        separated=current and box[0]-current[-1]['bbox'][2]>min(box[3]-box[1],current[-1]['bbox'][3]-current[-1]['bbox'][1])*.65
        if (wide_space or separated) and current:
            groups.append((current,current_sizes)); current=[]; current_sizes=[]
        if not wide_space:
            current.append(char); current_sizes.append(size)
    if current:
        groups.append((current,current_sizes))
    return groups


def _join_positioned_ocr(raw, positions):
    """Reassemble search-layer glyphs on the same line before placing editable text."""
    import pymupdf as p
    from app.pdf2excel.analyzer import text_rows

    hidden_lines, other_lines = [], []
    for block in raw.get('blocks', ()):
        for line in block.get('lines', ()):
            spans = line.get('spans', ())
            dx, dy = line.get('dir', (1, 0))
            if (dx > 0 and abs(dy) < .26 and not line.get('wmode')
                    and spans and all(s.get('alpha', 255) == 0 and not s.get('image_text') for s in spans)
                    and any(area.intersects(p.Rect(line['bbox'])) for area in positions)):
                text = ''.join(c['c'] for s in spans for c in s.get('chars', ()))
                # Narrow OCR glyphs can have a larger angle error than their
                # neighbors even though the baseline is horizontal.
                if text.strip() and (abs(dy) < .18 or len(text.strip()) == 1):
                    hidden_lines.append(dict(line, text=text))
                    continue
            other_lines.append(line)
    if not hidden_lines:
        return raw
    for row in text_rows(hidden_lines):
        spans = [span for line in row for span in line['spans']]
        glyphs = [c for span in spans for c in span['chars']]
        if not glyphs:
            other_lines.extend(row)
            continue
        glyphs.sort(key=lambda c: c.get('origin', c['bbox'])[0])
        bounds = p.Rect(row[0]['bbox'])
        for line in row[1:]:
            bounds |= p.Rect(line['bbox'])
        size = median(span.get('size', 11) for span in spans)
        direction = (1, 0) if len(row) > 1 else row[0].get('dir', (1, 0))
        other_lines.append(dict(row[0], bbox=tuple(bounds), dir=direction, joined_ocr=True,
                                spans=[dict(spans[0], chars=glyphs, size=size)]))
    return dict(raw, blocks=[dict(lines=other_lines)])


def layout_from_raw(raw, tables, *, positioned_areas=(), rejoin_ocr=False, merge_paragraphs=True,
                    positioned_scan=False):
    import pymupdf as p
    from app.pdf2excel.analyzer import text_rows
    areas = [p.Rect(table.bbox) for table in tables]
    positions = [p.Rect(area) for area in positioned_areas]
    if rejoin_ocr:
        raw = _join_positioned_ocr(raw, positions or [p.Rect(0, 0, raw['width'], raw['height'])])
    fragments = []
    for block in raw.get('blocks', ()):
        previous_box = None
        for line in block.get('lines', ()):
            preceding_line, previous_box = previous_box, None
            chars, sizes = [], []
            for span in line.get('spans', ()):
                style=dict(font=span.get('font'),size=span.get('size',11),
                           bold=bool(span.get('flags',0)&16),italic=bool(span.get('flags',0)&2),
                           colour=f"#{span.get('color',0):06X}",hidden=span.get('alpha',255)==0,
                           image_text=span.get('image_text',False))
                for char in span.get('chars', ()):
                    rectangle = p.Rect(char['bbox'])
                    if not any(area.contains((rectangle.tl + rectangle.br) / 2) for area in areas):
                        chars.append(dict(char,style=style))
                        sizes.append(span.get('size', 11))
            if not chars:
                continue
            direction=line.get('dir',(1,0))
            line_box=p.Rect(chars[0]['bbox'])
            for char in chars[1:]:
                line_box |= p.Rect(char['bbox'])
            split_fields = line.get('joined_ocr') or any(area.intersects(line_box) for area in positions)
            parts=_positioned_line_parts(chars,sizes,direction) if split_fields else [(chars,sizes)]
            for part,part_sizes in parts:
                text=''.join(char['c'] for char in part).replace('\xa0', ' ')
                if not text.strip():
                    continue
                bounds = p.Rect(part[0]['bbox'])
                for char in part[1:]:
                    bounds |= p.Rect(char['bbox'])
                hidden = all(span.get('alpha', 255) == 0 for span in line.get('spans', ()))
                size = min(median(part_sizes), bounds.height / 1.3) if hidden else median(part_sizes)
                runs=[]
                for char in part:
                    style=char['style']
                    if runs and all(runs[-1].get(key)==value for key,value in style.items()):
                        runs[-1]['text']+=char['c'].replace('\xa0',' ')
                        runs[-1]['bbox']=tuple(p.Rect(runs[-1]['bbox'])|p.Rect(char['bbox']))
                    else:
                        runs.append(dict(style,text=char['c'].replace('\xa0',' '),bbox=char['bbox']))
                fragment=dict(kind='text', text=text, runs=runs, bbox=tuple(bounds), size=size,angle=math.degrees(math.atan2(direction[1],direction[0])),
                              positioned=any(area.contains((bounds.tl+bounds.br)/2) for area in positions),
                              bold=any(span.get('flags', 0) & 16 for span in line.get('spans', ())))
                if len(parts) == 1:
                    previous_box = fragment['bbox']
                    if preceding_line is not None:
                        # A long opening word can wrap before the usual right margin.
                        # Only use this evidence for consecutive lines in one PDF block.
                        # A lone English word may fill the final line without a trailing space.
                        lone_word = re.fullmatch(r"[A-Za-z][\w'’-]*[.,;:!?]?", text, flags=re.ASCII)
                        word_end = next((c['bbox'][0] for c in part if c['c'].isspace()),
                                        bounds.x1 if lone_word else bounds.x0)
                        fragment['native_wrap'] = preceding_line, word_end - bounds.x0
                if line.get('joined_ocr'):
                    fragment['ocr_glyphs'] = part
                fragments.append(fragment)
    body_size=median([item['size'] for item in fragments]) if fragments else 11
    for item in fragments:
        item['heading']=item['size']>=body_size*1.3 and len(item['text'])<=100
    cuts,region=_column_cuts(fragments,pair_headings=not merge_paragraphs or positioned_scan,
                             short_sections=positioned_scan)
    for item in fragments:
        item['column']=sum(item['bbox'][0]>=cut for cut in cuts) if cuts else -1
    # Rejoin fragments within the same column, never across a detected gutter.
    rows = []
    rows.extend(dict(item) for item in fragments if item['positioned'])
    for column in sorted({item['column'] for item in fragments}):
        for group in text_rows([item for item in fragments if item['column']==column and not item['positioned']]):
            previous = dict(group[0])
            for fragment in group[1:]:
                if abs(previous.get('angle',0)-fragment.get('angle',0)) > 10:
                    # A rotated chart axis may share a baseline with an
                    # editable horizontal label. Preserve their orientations.
                    rows.append(previous)
                    previous = dict(fragment)
                    continue
                box = p.Rect(fragment['bbox'])
                gap = box.x0 - previous['bbox'][2]
                separator = '\t' if gap > max(previous['size'], fragment['size']) * 2 else (' ' if gap > fragment['size'] * .2 else '')
                if not merge_paragraphs:
                    # Each fragment has its own OCR glyphs. A field with a
                    # measured gap keeps a real tab stop in the Word paragraph.
                    if separator == '\t':
                        previous.setdefault('tab_stops', []).append(box.x0)
                    previous.pop('ocr_glyphs', None)
                previous['text'] += separator + fragment['text']
                previous['runs'] = previous['runs'] + ([dict(text=separator)] if separator else []) + fragment['runs']
                previous['bbox'] = tuple(p.Rect(previous['bbox']) | box)
                previous['size'] = max(previous['size'], fragment['size'])
            rows.append(previous)
    body_size = median([item['size'] for item in rows]) if rows else 11
    for item in rows:
        item['heading'] = item.get('column_title', False) or (item['size'] >= body_size * 1.3 and len(item['text']) <= 100)
        item['bold'] |= item['heading']
    ordered=_reading_order([*rows,*[dict(kind='table',table=table,bbox=table.bbox) for table in tables]],cuts,region)
    return _paragraphs(ordered) if merge_paragraphs else ordered


def table_text_runs(raw, table, *, include_hidden=False):
    """Retain mixed styles in native PDF cells without changing table detection."""
    import pymupdf as p
    result={}
    lines=sorted((line for block in raw.get('blocks',()) for line in block.get('lines',())),
                 key=lambda line:(line['bbox'][1],line['bbox'][0]))
    for cell in table.cells:
        if not cell.bbox or not cell.text:
            continue
        area=p.Rect(cell.bbox); runs=[]
        for line in lines:
            if not area.intersects(p.Rect(line['bbox'])):
                continue
            pieces=[]
            for span in line.get('spans',()):
                chars=[char for char in span.get('chars',())
                       if area.contains((p.Rect(char['bbox']).tl+p.Rect(char['bbox']).br)/2)]
                text=''.join(char['c'] for char in chars)
                if text:
                    bounds=p.Rect(chars[0]['bbox'])
                    for char in chars[1:]:
                        bounds |= p.Rect(char['bbox'])
                    pieces.append(dict(text=text,font=span.get('font'),size=span.get('size',11),
                                       bold=bool(span.get('flags',0)&16),italic=bool(span.get('flags',0)&2),
                                       colour=f"#{span.get('color',0):06X}",hidden=span.get('alpha',255)==0,bbox=tuple(bounds)))
                    pieces[-1]['image_text']=span.get('image_text',False)
                    if include_hidden and pieces[-1]['hidden']:
                        pieces[-1]['ocr_glyphs'] = chars
            if pieces:
                if (any(run['text'].strip() and not run.get('image_text') for run in runs)
                        and not all(piece.get('image_text') for piece in pieces)):
                    runs.append(dict(text='\n'))
                runs.extend(pieces)
        # OCR uses inferred cell foreground/size. Retain its existing fit logic.
        if include_hidden:
            from app.pdf2excel.analyzer import text_rows
            groups=text_rows([run for run in runs if 'bbox' in run])
            runs=[]
            for group in groups:
                if runs:
                    runs.append(dict(text='\n'))
                runs.extend(group)
        if runs and (include_hidden or not any(run.get('hidden') for run in runs)):
            normalize=lambda text: ''.join(char for char in text if not char.isspace())
            if Counter(normalize(''.join(run['text'] for run in runs)))==Counter(normalize(cell.text)):
                result[cell.row,cell.col]=runs
    return result


def order_figures(layout,figures):
    column_items=[item for item in layout if item.get('column_count',1)>1]
    if column_items:
        bounds=column_items[0]['column_bounds']
        cuts=[(left[1]+right[0])/2 for left,right in zip(bounds,bounds[1:])]
        region=(min(item['bbox'][1] for item in column_items),max(item['bbox'][3] for item in column_items))
        return _reading_order([*layout,*figures],cuts,region)
    return _row_order([*layout,*figures])


def _remove_page_rotation(page):
    """Bake the visible orientation into a private export document, retaining its crop."""
    import pymupdf as p
    if not page.rotation:
        return
    crop=p.Rect(page.cropbox); media=page.mediabox
    full=p.Rect(media.x0,0,media.x1,media.height)
    # remove_rotation uses the media box. Expand temporarily so a rotated
    # cropped page is not shifted or silently expanded to the whole media box.
    page.set_cropbox(full)
    clipped=crop*p.Matrix(1,0,0,1,-full.x0,-full.y0)*page.rotation_matrix
    page.remove_rotation()
    new_full=page.cropbox
    page.set_cropbox(clipped*p.Matrix(1,0,0,1,new_full.x0,new_full.y0))


def prepare_export_page(page):
    """Use one upright coordinate space for text, grids, images and paper size."""
    import pymupdf as p
    source_to_export = page.rotation_matrix
    _remove_page_rotation(page)
    votes=Counter(); lines=0
    raw=page.get_text('dict',flags=p.TEXTFLAGS_DICT & ~p.TEXT_PRESERVE_IMAGES)
    for block in raw.get('blocks',()):
        for line in block.get('lines',()):
            text=''.join(span.get('text','') for span in line.get('spans',())).strip()
            # Genuine vertical writing and isolated rotated headings do not
            # define the page's reading axis. Use a strong body-text consensus.
            if line.get('wmode',0)==1 or len(text)<3:
                continue
            dx,dy=line.get('dir',(1,0))
            if max(abs(dx),abs(dy))<.9:
                continue
            angle=round(math.degrees(math.atan2(dy,dx))/90)*90%360
            votes[angle]+=min(40,len(text)); lines+=1
    if lines>=3 and sum(votes.values())>=20:
        angle,weight=votes.most_common(1)[0]
        if angle and weight>=sum(votes.values())*.8:
            page.set_rotation((-angle)%360)
            source_to_export *= page.rotation_matrix
            _remove_page_rotation(page)
    return source_to_export


def _raster_colours(page,layout):
    """Carry a uniform scanned background into editable elements, not white holes."""
    import pymupdf as p
    scale=min(1.5,1800/max(page.rect.width,page.rect.height))
    matrix=p.Matrix(scale,scale)
    pix=page.get_pixmap(matrix=matrix,colorspace=p.csRGB,alpha=False,annots=False)
    samples=pix.samples
    def colours(rectangle):
        box=p.Rect(rectangle)*page.rotation_matrix*matrix
        ring=[]
        for y in range(7):
            for x in range(7):
                px=min(pix.width-1,max(0,round(box.x0+box.width*(.03+.94*x/6)-pix.x)))
                py=min(pix.height-1,max(0,round(box.y0+box.height*(.03+.94*y/6)-pix.y)))
                offset=(py*pix.width+px)*3
                value=tuple(samples[offset:offset+3])
                if x in (0,6) or y in (0,6):
                    ring.append(value)
        key,count=Counter(tuple(value//16 for value in rgb) for rgb in ring).most_common(1)[0]
        if count<len(ring)*.55:
            return None,None
        matching=[rgb for rgb in ring if tuple(value//16 for value in rgb)==key]
        rgb=tuple(round(sum(value[channel] for value in matching)/len(matching)) for channel in range(3))
        if min(rgb)>240 and max(rgb)-min(rgb)<6:
            return None,None
        fill='#'+''.join(f'{value:02X}' for value in rgb)
        light=sum(weight*value for weight,value in zip((.299,.587,.114),rgb))
        foreground=None
        if light<150:
            # A sparse grid can miss thin white glyphs. Inspect the inner
            # pixels only for a confirmed dark uniform background.
            x0=max(0,math.ceil(box.x0-pix.x)+1); x1=min(pix.width,math.floor(box.x1-pix.x)-1)
            y0=max(0,math.ceil(box.y0-pix.y)+1); y1=min(pix.height,math.floor(box.y1-pix.y)-1)
            step=max(1,min(x1-x0,y1-y0)//40); whites=0
            for y in range(y0,y1,step):
                for x in range(x0,x1,step):
                    offset=(y*pix.width+x)*3
                    whites+=min(samples[offset:offset+3])>230
                    if whites>=3:
                        foreground='#FFFFFF'; break
                if foreground:
                    break
        return fill,foreground
    for item in layout:
        if item['kind']=='table':
            table=item['table']; cells=[]
            for cell in table.cells:
                fill,foreground=colours(cell.bbox)
                style=replace(cell.style,fill_color=fill or cell.style.fill_color,
                              font_color=foreground or cell.style.font_color)
                cells.append(replace(cell,style=style))
            item['table']=replace(table,cells=cells)
        elif item['kind']=='text':
            fill,foreground=colours(item['bbox'])
            if fill:
                item['fill_colour']=fill
            if foreground:
                item['colour']=foreground
                for run in item.get('runs',()):
                    if run.get('hidden'):
                        run['colour']=foreground


def table_has_spatial_fields(raw, table):
    """An outer form frame must not collapse repeated internal fields into one cell."""
    import pymupdf as p
    from app.pdf2excel.analyzer import text_rows
    width=table.bbox[2]-table.bbox[0]
    candidates=[p.Rect(cell.bbox) for cell in table.cells if cell.bbox
                and cell.bbox[2]-cell.bbox[0]>=width*.45 and cell.bbox[3]-cell.bbox[1]>=24]
    if not candidates:
        return False
    pieces=layout_from_raw(raw,[],positioned_areas=[table.bbox],rejoin_ocr=True)
    for area in candidates:
        fields=[item for item in pieces if item['kind']=='text'
                and area.contains((p.Rect(item['bbox']).tl+p.Rect(item['bbox']).br)/2)]
        if sum(len(row)>=3 for row in text_rows(fields))>=2:
            return True
    return False


def table_has_column_gutters(raw, table, *, require_gutters=False):
    """A text-only table needs repeated field gaps, not ordinary spaces in prose."""
    import pymupdf as p
    from app.pdf2excel.analyzer import text_rows
    if table.confidence>=.9 and not require_gutters:
        return True  # Grid-line evidence was found by the detector.
    area=p.Rect(table.bbox)
    chars=[dict(text=char['c'],bbox=char['bbox'],size=span.get('size',11))
           for block in raw.get('blocks',()) for line in block.get('lines',())
           for span in line.get('spans',()) for char in span.get('chars',())
           if not char['c'].isspace() and area.contains((p.Rect(char['bbox']).tl+p.Rect(char['bbox']).br)/2)]
    rows=text_rows(chars); cut=table.bbox[0]
    for width in table.col_widths[:-1]:
        cut+=width; support=0
        for row in rows:
            left=[c for c in row if c['bbox'][2]<=cut+.5]
            right=[c for c in row if c['bbox'][0]>=cut-.5]
            if left and right:
                last=max(left,key=lambda c:c['bbox'][2]); first=min(right,key=lambda c:c['bbox'][0])
                support+=first['bbox'][0]-last['bbox'][2]>=max(last['size'],first['size'])*1.2
        if support<2:
            return False
    return True


def table_has_visible_grid(page, table):
    """Verify long rules in source pixels; inferred text alignments are not borders."""
    import pymupdf as p
    from PIL import Image
    from app.documentimages import export_image_scale
    area=(p.Rect(table.bbox)+(-4,-4,4,4))&page.rect
    scale=export_image_scale(area.width,area.height,2)
    pix=page.get_pixmap(matrix=p.Matrix(scale,scale),clip=area,colorspace=p.csGRAY,alpha=False,annots=False)
    pixels=Image.frombytes('L',(pix.width,pix.height),pix.samples).load()
    def sample(x,y):
        return pixels[min(pix.width-1,max(0,round(x*scale-pix.x))),min(pix.height-1,max(0,round(y*scale-pix.y)))]
    def supported(axis,coordinate,first,last):
        evidence=0
        for index in range(64):
            along=first+(last-first)*(.03+.94*index/63)
            value=lambda offset:sample(coordinate+offset,along) if axis=='v' else sample(along,coordinate+offset)
            center=[value(offset) for offset in (-1,-.5,0,.5,1)]
            sides=[value(-3),value(3)]
            evidence+=sum(sides)/2-min(center)>10 or max(center)-max(sides)>10
        return evidence>=45
    left,top,right,bottom=table.bbox
    xs=[left];ys=[top]
    for width in table.col_widths:xs.append(xs[-1]+width)
    for height in table.row_heights:ys.append(ys[-1]+height)
    horizontal=[supported('h',y,left,right) for y in ys]
    return sum(supported('v',x,top,bottom) for x in xs)>=2 and sum(horizontal)>=2 and any(horizontal[1:-1])


def page_layout(page, *, include_images=False, preserve_positions=False, spatial=False, infer_aligned_tables=False,
                editable_text=False, reflow=False, scan_sheet=False):
    import pymupdf as p
    from app.pdf2excel.analyzer import extract_spans, extract_drawings
    from app.pdf2excel.detector import detect_tables, editable_table_grid
    warnings = []
    lines, fills = extract_drawings(page)
    table_options = {'infer_aligned_tables': True} if infer_aligned_tables else {}
    if scan_sheet:
        table_options['scan_sheet'] = True
    tables = canonical_tables(page, detect_tables(page, extract_spans(page), lines, fills, warnings, **table_options))
    raw = page.get_text('rawdict', flags=p.TEXTFLAGS_RAWDICT & ~p.TEXT_PRESERVE_IMAGES)
    verified=[]; unverified=[]
    has_images = bool(page.get_images())
    hidden=any(span.get('alpha',255)==0 and any(char['c'].isalnum() for char in span.get('chars',()))
               for block in raw.get('blocks',()) for line in block.get('lines',()) for span in line.get('spans',()))
    candidate_runs = {}
    for table in tables:
        # Excel's spatial export can keep the same validated weak-rule grid
        # as table-only export. The character-coverage check below still applies.
        inferred_rows = table.detection_strategy == 'record_bands'
        spatial_requires_grid = spatial and not editable_text and has_images and table.detection_strategy != 'alignment_grid' and not inferred_rows
        check_grid = spatial_requires_grid or (preserve_positions and (has_images or table.confidence < .9))
        pixel_grid = check_grid and table_has_visible_grid(page, table)
        if not pixel_grid and (spatial_requires_grid or
                               (preserve_positions and not table_has_column_gutters(raw,table,require_gutters=inferred_rows))):
            if has_images:
                unverified.append(table.bbox)
            continue
        if (preserve_positions or editable_text) and table_has_spatial_fields(raw,table):
            unverified.append(table.bbox)
            warnings.append(f'第 {page.number+1} 页外框内有多列字段，已分别保留可编辑文字，请核对行列。')
            continue
        area=p.Rect(table.bbox)
        source=''.join(char['c'] for block in raw.get('blocks',()) for line in block.get('lines',())
                       for span in line.get('spans',()) for char in span.get('chars',())
                       if area.contains((p.Rect(char['bbox']).tl+p.Rect(char['bbox']).br)/2))
        exported=''.join(cell.text for cell in table.cells)
        counts=lambda text: Counter(char for char in text if not char.isspace() and char!='\u00ad')
        if counts(source)!=counts(exported):
            unverified.append(table.bbox)
            continue
        table = editable_table_grid(table) if editable_text else table
        if reflow:
            runs = table_text_runs(raw, table, include_hidden=hidden)
            if any(cell.text.strip() and (cell.row, cell.col) not in runs for cell in table.cells):
                unverified.append(table.bbox)
                continue
            candidate_runs[id(table)] = runs
        verified.append(table)
    tables=verified
    if include_images and preserve_positions:
        from app.documentimages import native_graphic_text
        if native_graphic_text(page,raw):
            warnings.append('图形内同色字样保留原图，识别内容保存在图片说明中，避免混入正文；其余正文和表格仍可编辑。')
    if unverified:
        warnings.append(f'原 PDF 第 {page.number+1} 页表格行列待核对，已保留可编辑文字。' if reflow else
                        f'原 PDF 第 {page.number+1} 页表格待核对，已按原位置保留全部识别文字。')
    page_area=page.cropbox.width*page.cropbox.height
    image_areas=[p.Rect(image['bbox']).get_area() for image in page.get_image_info()]
    scan_area=sum(image_areas)
    fixed=spatial or editable_text and bool(tables) or preserve_positions and (bool(tables) or bool(unverified) or hidden and scan_area>=page_area*.65)
    positions=[] if reflow else [(0,0,page.cropbox.width,page.cropbox.height)] if fixed else unverified
    rejoin_ocr=hidden and (editable_text or include_images and preserve_positions and any(area>=page_area*.65 for area in image_areas))
    layout=layout_from_raw(raw,tables,positioned_areas=positions,rejoin_ocr=rejoin_ocr,merge_paragraphs=not reflow)
    if preserve_positions or include_images and editable_text or reflow:
        for item in layout:
            if item['kind']=='table':
                item['cell_runs']=candidate_runs[id(item['table'])] if reflow else table_text_runs(raw,item['table'])
    if hidden and has_images or editable_text and fills:
        _raster_colours(page,layout)
    if any(abs(item.get('angle',0))>=3 for item in layout):
        warnings.append('存在倾斜或竖排文字，已保留文字内容，段落方向及图像位置请核对。')
    if reflow:
        from app.documentimages import flow_figures
        # A scan can be cropped to margins (< 65% of page area) yet still hold
        # the hidden OCR text. Detect scan pages by OCR text coverage inside
        # page images, not only a rigid area cutoff, so we never emit the full
        # scan bitmap as a figure above its own editable OCR text.
        image_rects = [p.Rect(image['bbox']) for image in page.get_image_info()]
        text_items = [item for item in layout if item['kind'] == 'text']
        covered_text = sum(
            1 for item in text_items
            if any(rect.contains(((item['bbox'][0] + item['bbox'][2]) / 2,
                                  (item['bbox'][1] + item['bbox'][3]) / 2))
                   for rect in image_rects)
        )
        ocr_on_image = (hidden and scan_area >= page_area * .35
                        and bool(text_items) and covered_text >= len(text_items) * .6)
        scanned = ocr_on_image or (scan_area >= page_area * .65 and (
            hidden or any(table.detection_strategy == 'raster_grid' for table in tables)))
        figures = flow_figures(page, layout, warnings, scanned=scanned)
        table_sizes = [cell.style.font_size for item in layout if item['kind']=='table'
                       for cell in item['table'].cells if cell.text and cell.style.font_size and not cell.style.bold]
        if table_sizes:
            body_size = median([*table_sizes, *(item['size'] for item in layout
                                               if item['kind']=='text' and not item.get('heading'))])
            for item in layout:
                if item['kind']=='text' and item['bold'] and item['size'] >= body_size*1.3 and len(item['text']) <= 100:
                    item['heading'] = True
        for item in layout:
            if item['kind'] != 'text':
                continue
            left, top, right, bottom = item['bbox']
            # Lines beside a figure have a narrower effective right margin.
            beside = [figure['bbox'][0] for figure in figures if figure.get('image_role') == 'figure'
                      and right <= figure['bbox'][0] and top < figure['bbox'][3] and bottom > figure['bbox'][1]]
            if beside:
                item['wrap_right'] = min(beside)
        layout = order_figures(_paragraphs(layout, reflow=True), figures)
    elif include_images:
        from app.documentimages import page_figures
        figures=page_figures(page,layout,warnings,background=preserve_positions,embedded_only=editable_text)
        if figures:
            layout=order_figures(layout,figures)
    if editable_text and hidden and not reflow:
        visible = [item for item in layout if item['kind'] == 'text' and not item.get('image_text')]
        body_size = median(item['size'] for item in visible) if visible else 11
        for item in visible:
            item['heading'] = item['size'] >= max(11, body_size * 1.3) and len(item['text']) <= 100
            item['bold'] = item['heading'] or any(run.get('bold') and not run.get('hidden') for run in item.get('runs', ()))
    return layout,warnings


def _repair_repeated_headers(pages):
    groups = defaultdict(list)
    for page in pages:
        width, height = page['width'], page['height']
        items = page['items']
        lines = sorted((item for item in items if item['kind']=='text' and item['bbox'][3] <= height*.09
                        and len(item['text']) <= 100), key=lambda item: item['bbox'][1])
        if len(lines) != 2:
            continue
        first, second = lines
        _, top, right, first_bottom = first['bbox']
        left2, top2, right2, bottom = second['bbox']
        if top2-first_bottom > first['size']*2:
            continue
        gap = min((item['bbox'][1]-bottom for item in items
                   if item['kind'] in ('text','table') and item['bbox'][1]>=bottom), default=0)
        if gap < second['size']*1.2:
            continue
        if first.get('tab_stops') and len(second['text'].strip()) <= 2 and left2 < width*.2:
            value = first['text']+second['text']
            stops = first['tab_stops']
        elif right < width*.6 and left2 > width*.6:
            value = first['text']+'\t'+second['text']
            stops = [left2]
        else:
            continue
        combined = dict(first, text=value, role='header', tab_stops=stops,
                        bbox=(min(first['bbox'][0],left2),top,max(right,right2),bottom))
        key = ''.join(normalize('NFKC', value).split())
        groups[key].append((items, first, second, combined))
    for entries in groups.values():
        if len(entries) >= max(2, math.ceil(len(pages)*.5)):
            for items, first, second, header in entries:
                items[:] = [header if item is first else item for item in items if item is not second]


def _join_around_folio(items, index, height):
    if not 0 < index < len(items)-1:
        return
    left, right = items[index-1], items[index+1]
    for item in (left, right):
        if (item['kind']!='text' or item.get('role') or item.get('heading') or item.get('list_indent')
                or item.get('tab_stops') or item.get('fill_colour')):
            return
    size = right['size']
    before, after = left['last_line_box'], right['bbox']
    tail = left['text'].rstrip()[-1:]
    head = right['text'].lstrip()[:1]
    if (left.get('column',-1)==right.get('column',-1) and abs(before[0]-after[0]) <= size*.65
            and abs(left['size']-size) <= size*.2 and 0 <= after[1]-before[3] <= height*.2
            and tail not in '。！？!?；;:：.' and (head.islower() or _cjk(head))):
        left['text'], left['runs'] = join_paragraph_text(left, right, reflow=True)
        x0, y0, x1, _ = left['bbox']
        left['bbox'] = (min(x0,after[0]),y0,max(x1,after[2]),after[3])
        left['last_line_box'] = right['last_line_box']
        left['line_count'] += right['line_count']
        items.pop(index+1)


def _recover_numbered_footers(pages):
    """A complete, repeated folio sequence can identify displaced running text."""
    series = defaultdict(list)
    for index, page in enumerate(pages):
        width = page['width']
        for item in page['items']:
            if item['kind']!='text' or item['bbox'][2]-item['bbox'][0] < width*.55:
                continue
            stops = [*item.get('tab_stops', ()), *(run['bbox'][0] for run in item.get('runs', ()) if 'bbox' in run)]
            if item['bbox'][0] > width*.3 or not any(stop >= width*.65 for stop in stops):
                continue
            value = normalize('NFKC', item['text']).strip()
            count = re.search(r'(?<!\d)(\d{1,3})\s*/\s*(\d{1,3})(?!\d)', value)
            if count is None:
                continue
            beginning, end = value[:count.start()].strip(), value[count.end():].strip()
            if bool(beginning) == bool(end):
                continue
            label = beginning or end
            total = int(count[2])
            if 2 <= total <= len(pages) and 2 <= len(label) <= 50 and any(char.isalpha() for char in label):
                series[(''.join(label.split()),total)].append((index, int(count[1]), label, item))
    complete = [entries for (_, total), entries in series.items()
                if [number for _,number,_,_ in entries] == list(range(1,total+1))
                and total >= math.ceil(len(pages)*.5)
                and len({index for index,_,_,_ in entries}) == total
                and any(item['bbox'][1] < pages[index]['height']*.9 for index,_,_,item in entries)]
    if len(complete) != 1:
        return
    entries = complete[0]
    _, _, label, template = entries[0]
    for index, _, _, item in entries:
        item.update(role='footer', source_folio=True)
        page = pages[index]
        _join_around_folio(page['items'], page['items'].index(item), page['height'])
    for index, page in enumerate(pages):
        page['running_folio'] = dict(template, text=f'{label}\t{index+1}/{len(pages)}',
                                     tab_stops=template.get('tab_stops') or [template['bbox'][2]-30])


def _decorated_folios(pages):
    """Recognize consecutive bottom-margin folios (including excerpted offsets) despite OCR dash variations."""
    if len(pages) < 2:
        return
    per_page = []
    for index, page in enumerate(pages):
        width, height = page['width'], page['height']
        bottom_edge = max((it['bbox'][3] for it in page['items'] if it['kind'] in ('text', 'table')), default=0)
        found = []
        for item in page['items']:
            if item['kind'] != 'text' or item.get('role') not in (None, 'footer'):
                continue
            x, y, r, b = item['bbox']
            text = item['text'].strip()
            if y < height * .86 or r - x > width * .16:
                continue
            decorated = re.fullmatch(r'[-–—−－·]\s*(\d{1,4})\s*[-–—−－·]', text)
            bare = None if decorated else re.fullmatch(r'(\d{1,4})', text)
            if decorated:
                num = int(decorated[1])
            elif bare and y >= height * .88 and r - x <= width * .10 and b >= bottom_edge - 4:
                num = int(bare[1])
            else:
                continue
            start = num - index
            if start < 1:
                continue
            center = (x + r) / (2 * width)
            found.append((item, start, min(center, 1 - center), (y + b) / (2 * height), bool(decorated)))
        per_page.append(found)

    # Group candidates by implied starting page number (start = folio_number - page_index).
    by_start = defaultdict(list)
    for index, found in enumerate(per_page):
        for entry in found:
            by_start[entry[1]].append((index, entry))
    if not by_start:
        return
    min_required = len(pages) if len(pages) == 2 else max(2, math.ceil(len(pages) * .5))
    best = None
    for start, matches in sorted(by_start.items(), key=lambda kv: (-len({i for i, _ in kv[1]}), kv[0])):
        # One unambiguous candidate per matched page.
        page_map = {}
        ambiguous = False
        for index, entry in matches:
            if index in page_map:
                ambiguous = True
                break
            page_map[index] = entry
        if ambiguous or len(page_map) < min_required:
            continue
        xs = [e[2] for e in page_map.values()]
        ys = [e[3] for e in page_map.values()]
        if max(xs) - min(xs) > .04 or max(ys) - min(ys) > .025:
            continue
        mid_x = (min(xs) + max(xs)) / 2
        mid_y = (min(ys) + max(ys)) / 2
        # Reject if another page has a conflicting folio in the same margin band.
        conflict = False
        for index, found in enumerate(per_page):
            if index in page_map:
                continue
            for _, other_start, ox, oy, _ in found:
                if other_start != start and abs(ox - mid_x) <= .05 and abs(oy - mid_y) <= .03:
                    conflict = True
                    break
            if conflict:
                break
        if conflict:
            continue
        best = (start, page_map)
        break
    if best is None:
        return
    start, page_map = best
    template = next(iter(page_map.values()))[0]
    for index, page in enumerate(pages):
        page['folio_start'] = start
        if index in page_map:
            page_map[index][0]['role'] = 'footer'
        elif not any(it.get('role') == 'footer' for it in page['items']):
            page['running_folio'] = dict(template, text=re.sub(r'\d+', str(start + index), template['text']),
                                         role='footer')


def _header_folios(pages):
    """Detect consecutive decorated page numbers embedded inside running headers (e.g. 'Title - 81 -' / '-82- Title')."""
    if len(pages) < 2 or any('folio_start' in pg for pg in pages):
        return
    pattern = re.compile(r'(?:^|\s|\t)[-–—−－·]\s*(\d{1,4})\s*[-–—−－·](?=$|\s|\t)|^[-–—−－·]\s*(\d{1,4})\s*[-–—−－·]|[-–—−－·]\s*(\d{1,4})\s*[-–—−－·]$')
    per_page = []
    for index, page in enumerate(pages):
        headers = [it for it in page['items'] if it.get('role') == 'header' and it['kind'] == 'text']
        if not headers:
            per_page.append(None)
            continue
        joined = ' '.join(it['text'].strip() for it in headers)
        nums = [int(m.group(1) or m.group(2) or m.group(3)) for m in pattern.finditer(joined)]
        per_page.append(nums[0] - index if len(nums) == 1 and nums[0] - index >= 1 else None)
    counts = Counter(s for s in per_page if s is not None)
    if not counts:
        return
    start, hits = counts.most_common(1)[0]
    min_req = len(pages) if len(pages) == 2 else max(2, math.ceil(len(pages) * .5))
    if hits < min_req:
        return
    if any(s is not None and s != start for s in per_page):
        return
    for page in pages:
        page['folio_start'] = start


def _identify_page_margins(pages, *, reflow):
    from app.pdf2excel.analyzer import text_rows

    if reflow:
        _repair_repeated_headers(pages)
        _decorated_folios(pages)
    repeats = {}
    for page_index, page in enumerate(pages):
        items, height = page['items'], page['height']
        margins = {'header': [], 'footer': []}
        top_edge = min((entry['bbox'][1] for entry in items if entry['kind'] in ('text', 'table')), default=height)
        for index, item in enumerate(items):
            if item['kind'] != 'text' or item.get('role') or len(item['text']) > 100:
                continue
            box = item['bbox']
            top_limit = height * .11 if reflow else height * .09
            position = 'header' if box[3] <= top_limit else ('footer' if box[1] >= height * .9 else None)
            if not position:
                continue
            if position == 'header' and box[3] > height * .09 and box[1] > top_edge + height * .008:
                continue
            other = [entry for entry in items if entry is not item and entry['kind'] in ('text', 'table')]
            gap = (min((entry['bbox'][1] - box[3] for entry in other if entry['bbox'][1] >= box[3]), default=0)
                   if position == 'header'
                   else min((box[1] - entry['bbox'][3] for entry in other if entry['bbox'][3] <= box[1]), default=0))
            min_gap = item['size'] * .65 if (reflow and position == 'header') else item['size'] * 1.2
            if gap < min_gap:
                continue
            relaxed = position == 'header' and (box[3] > height * .09 or gap < item['size'] * 1.2)
            margins[position].append(dict(item, index=index, _relaxed=relaxed,
                                          _ymid=(box[1] + box[3]) / (2 * max(1, height))))
        for position, candidates in margins.items():
            # OCR can return the running label and page number as one line
            # on one page and as separate fragments on the next.
            rows = text_rows(candidates) if reflow else [[item] for item in candidates]
            for row in rows:
                value = ''.join(item['text'] for item in row)
                if reflow:
                    value = re.sub(r'[—–−－]', '-', normalize('NFKC', value))
                key = (position, re.sub(r'\d+', '#', re.sub(r'\s+', '', value).casefold()))
                relaxed = any(item.get('_relaxed') for item in row)
                ymid = sum(item['_ymid'] for item in row) / len(row)
                raw_text = ''.join(item['text'] for item in row).strip()
                repeats.setdefault(key, []).extend(
                    (page_index, item['index'], relaxed, ymid, raw_text) for item in row
                )
    if len(pages) >= 2:
        for (role, key), entries in repeats.items():
            if len({page for page, *_ in entries}) >= max(2, math.ceil(len(pages) * .5)):
                if role == 'header' and any(r for _, _, r, _, _ in entries):
                    ymids = [ym for _, _, _, ym, _ in entries]
                    sample_text = entries[0][4]
                    if (max(ymids) - min(ymids) > .025 or len(sample_text) > 60
                            or sample_text.endswith(('。', '：', ':'))):
                        continue
                for page, index, *_ in entries:
                    pages[page]['items'][index]['role'] = role
    if reflow:
        _header_folios(pages)
        _recover_numbered_footers(pages)


def document_layout(doc, *, include_images=False, preserve_positions=False, normalize_orientation=False, spatial=False,
                    editable_ocr=False, reflow=False, cancel=None, progress=None):
    from app.output import check_cancel
    pages=[]
    for page in doc:
        check_cancel(cancel)
        if progress:
            progress(f'正在分析排版 · 第 {len(pages)+1}/{len(doc)} 页')
        if normalize_orientation:
            prepare_export_page(page)
        # Coordinates can place editable paragraphs without a raster backdrop.
        page_spatial = not reflow and (spatial or (editable_ocr and bool(page.get_image_info())))
        items,warnings=page_layout(page,include_images=include_images,
                                   preserve_positions=preserve_positions and not editable_ocr,
                                   spatial=page_spatial, editable_text=editable_ocr, reflow=reflow)
        width,height=page.cropbox.width,page.cropbox.height
        positioned=not reflow and (page_spatial or (preserve_positions or editable_ocr) and any(
            item.get('positioned') or item['kind']=='table' for item in items))
        pages.append(dict(items=items,warnings=warnings,width=width,height=height,positioned=positioned,editable_ocr=editable_ocr))
    _identify_page_margins(pages, reflow=reflow)
    sizes=sorted({round(item['size'],1) for record in pages for item in record['items']
                  if item.get('heading') and not item.get('role')},reverse=True)
    for record in pages:
        for item in record['items']:
            if item.get('heading') and not item.get('role'):
                item['heading_level']=min(3,sizes.index(round(item['size'],1))+1)
    return pages


def layout_text(layout, rectangle=None):
    import pymupdf as p
    area = p.Rect(rectangle) if rectangle is not None else None
    result = []
    for item in layout:
        if item['kind'] == 'text':
            if area is None or area.intersects(p.Rect(item['bbox'])):
                result.append(item['text'])
            continue
        if item['kind']!='table':
            continue
        table = item['table']
        cells = {(cell.row, cell.col): cell for cell in table.cells}
        selected = [cell for cell in table.cells if area is None or (cell.text.strip() and area.intersects(p.Rect(cell.bbox)))]
        if not selected:
            continue
        first, last = min(cell.col for cell in selected), max(cell.col+cell.col_span-1 for cell in selected)
        rows = sorted({cell.row for cell in selected})
        for row in rows:
            result.append('\t'.join(cells[row,col].text.replace('\n', ' ') if (row,col) in cells and cells[row,col] in selected else ''
                                    for col in range(first,last+1)))
    return '\n'.join(result)


def has_numeric_column(columns):
    """Use the same number and date formats as the borderless table detector."""
    from datetime import date
    from app.pdf2excel.type_parser import parse_value

    def numeric_field(text):
        # Avoid trying each date format on a hyphenated sentence.
        if not any(c.isdigit() for c in text) or re.search('[a-zA-Z]', text):
            return False
        return isinstance(parse_value(text)[0], (int, float, date))

    short_numeric_columns = 0
    for values in columns:
        body = values[1:] if len(values) > 2 else values
        numeric = sum(map(numeric_field, body))
        if numeric >= max(2, len(body) * .6):
            return True
        # A header and one data row need evidence from two columns.
        if len(values) == 2 and numeric:
            short_numeric_columns += 1
    return short_numeric_columns >= 2


def is_data_table(table):
    if table.detection_strategy not in ('alignment_grid', 'text'):
        return True
    columns = defaultdict(list)
    for cell in table.cells:
        if cell.text.strip():
            columns[cell.col].append(cell.text)
    return len(columns) >= 2 and has_numeric_column(columns.values())


def selection_text(raw, rectangle, tables):
    import pymupdf as p
    area = p.Rect(rectangle)
    # Aligned prose can also look like a borderless table. For an already
    # isolated column, do not rebuild every inferred cell on each mouse move.
    if 'flow_text' in raw and raw.get('selection_area') == tuple(area):
        if raw.get('cross_column'):
            tables = [table for table in tables if is_data_table(table)]
        else:
            tables = [table for table in tables if table.detection_strategy not in ('alignment_grid', 'text')]
        if not tables:
            return raw['flow_text']
    blocks = []
    for block in raw.get('blocks', ()):
        if block.get('bbox') is not None and not area.intersects(p.Rect(block['bbox'])):
            continue
        lines = []
        for line in block.get('lines', ()):
            if line.get('bbox') is not None and not area.intersects(p.Rect(line['bbox'])):
                continue
            spans = []
            for span in line.get('spans', ()):
                chars = [char for char in span.get('chars', ())
                         if area.contains((p.Rect(char['bbox']).tl+p.Rect(char['bbox']).br)/2)]
                if chars:
                    spans.append(dict(span, chars=chars))
            if spans:
                lines.append(dict(line, spans=spans))
        if lines:
            blocks.append(dict(block, lines=lines))
    selected_raw = {'blocks': blocks}
    clipped = []
    for table in tables:
        cells = []
        for cell in table.cells:
            pieces = []
            box = p.Rect(cell.bbox)
            for block in blocks:
                for line in block['lines']:
                    text = ''.join(char['c'] for span in line['spans'] for char in span['chars']
                                   if box.contains((p.Rect(char['bbox']).tl+p.Rect(char['bbox']).br)/2))
                    if text.strip():
                        pieces.append(text)
            cells.append(replace(cell, text=' '.join(pieces)))
        clipped.append(replace(table, cells=cells))
    return layout_text(layout_from_raw(selected_raw, clipped), area)


def pdf_to_text(source, destination, progress=None, cancel=None):
    import os
    from pathlib import Path
    import pymupdf as p
    from app.output import check_cancel, commit_file, output_mkstemp, require_writable_directory, stamp
    from app.wordconvert import validate_pdf_for_word
    validate_pdf_for_word(source)
    target = Path(destination).resolve()
    if target.exists():
        raise ValueError('TXT 输出已存在，请选择新文件名。')
    if target.suffix.lower() != '.txt':
        raise ValueError('输出文件必须使用 .txt 扩展名。')
    require_writable_directory(target.parent, cancel=cancel)
    original = stamp(source)
    temp = None
    try:
        fd, temp = output_mkstemp(target.parent, prefix='.zhixu-text-', suffix='.txt', cancel=cancel)
        with os.fdopen(fd, 'w', encoding='utf-8-sig', newline='') as stream, p.open(source) as doc:
            for index,page in enumerate(doc):
                check_cancel(cancel)
                if not page.get_text().strip() and page.get_images():
                    raise ValueError(f'第 {index+1} 页需要先进行 OCR。')
                layout, _ = page_layout(page)
                if index:
                    stream.write('\n\f\n')
                stream.write(layout_text(layout))
                if progress:
                    progress(index+1, len(doc), f'正在导出第 {index+1} 页文字')
        if stamp(source) != original:
            raise ValueError('源 PDF 在导出期间改变，未提交结果。')
        commit_file(temp, target, None, cancel=cancel)
        temp = None
        return str(target)
    finally:
        if temp:
            Path(temp).unlink(missing_ok=True)
