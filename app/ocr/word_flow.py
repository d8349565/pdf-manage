"""Write the automatic PDF export as editable Word sections."""
from collections import defaultdict
from dataclasses import replace
from itertools import groupby
from functools import partial
import re
import statistics
from math import ceil
from unicodedata import normalize
from xml.etree import ElementTree as ET

from app.documentlayout import join_paragraph_text
from app.output import check_cancel
from app.ocr.word_export import (W, SCAN_STYLES, SCAN_LINE_FACTOR, attach_section, character_counts, column_settings, element, page_margins,
                                 paragraph, picture, scaled_layout, section, write_table)
from app.pdf2excel.analyzer import text_rows


def _footer_runs(text, index, page_start=1):
    """识别页眉/页脚区中与当前页码匹配的装饰型/中英文页码并转为 PAGE/NUMPAGES 域，避免逐页强制分节。

    注：该启发式仅作用于页眉/页脚候选区，若恰有与页码同值的 (1) 类编号会合并分节，不影响正文文字。
    """
    page_num = index + page_start
    value = text.strip()
    if value.isdecimal() and int(value) == page_num:
        return (('PAGE', value),)
    decorated = re.match(r'^(\s*[-—–−－·(\[（【]\s*)(\d+)(\s*[-—–−－·)\]）】]\s*)$', text)
    if decorated and int(decorated[2]) == page_num:
        return ((None, decorated[1]), ('PAGE', decorated[2]), (None, decorated[3]))
    # Running header/footer with decorated folio attached to the start or end (e.g. '能源统计报表制度\t- 81 -' or '-82-\t能源统计报表制度')
    edge_deco = (re.match(r'^(\s*[-—–−－·]\s*)(\d{1,4})(\s*[-—–−－·][\s\t]+)(.+)$', text)
                 or re.match(r'^(\s*[-—–−－·]\s*)(\d{1,4})(\s*[-—–−－·])(\S.*)$', text))
    if edge_deco and int(edge_deco[2]) == page_num:
        return ((None, edge_deco[1]), ('PAGE', edge_deco[2]), (None, edge_deco[3]), (None, edge_deco[4]))
    tail_deco = re.match(r'^(.+?)([\s\t]*[-—–−－·]\s*)(\d{1,4})(\s*[-—–−－·]\s*)$', text)
    if tail_deco and int(tail_deco[3]) == page_num:
        return ((None, tail_deco[1]), (None, tail_deco[2]), ('PAGE', tail_deco[3]), (None, tail_deco[4]))
    # 共 N 页 第 X 页 / 共N页，第X页
    total_first = re.search(
        r'(共\s*)(\d+)(\s*[页頁][\s,，/|｜·\-—]*第\s*)(\d+)(\s*[页頁]\s*)$',
        text,
    )
    if total_first and int(total_first[4]) == page_num:
        runs = [(None, text[:total_first.start(2)]), ('NUMPAGES', total_first[2]),
                (None, total_first[3]), ('PAGE', total_first[4]), (None, total_first[5])]
        return tuple(runs)
    # 第 X 页 共 N 页 / 第X页 / 共N页
    page_first = re.search(
        r'(第\s*)(\d+)(\s*[页頁][\s,，/／|｜·\-—]*共\s*)(\d+)(\s*[页頁]\s*)$',
        text,
    )
    if page_first and int(page_first[2]) == page_num:
        runs = [(None, text[:page_first.start(2)]), ('PAGE', page_first[2]),
                (None, page_first[3]), ('NUMPAGES', page_first[4]), (None, page_first[5])]
        return tuple(runs)
    marker = re.search(r'(?:第\s*|\bpage\s+|\bp\.\s*)(\d+)(?:(\s*(?:[/／]|of)\s*)(\d+))?\s*[页頁]?\s*$',
                       text, flags=re.IGNORECASE)
    if not marker:
        marker = re.search(r'(?<!\S)(\d+)(\s*[/／]\s*|\s+of\s+)(\d+)\s*$', text, flags=re.IGNORECASE)
    if not marker or int(marker[1]) != page_num:
        return ((None, text),)
    runs = [(None, text[:marker.start(1)]), ('PAGE', marker[1])]
    if marker[3]:
        runs.extend(((None, marker[2]), ('NUMPAGES', marker[3])))
    runs.append((None, text[marker.end(3 if marker[3] else 1):]))
    return tuple(runs)


def _roles(record, index):
    roles = []
    page_start = record.get('folio_start', 1)
    for role in ('header', 'footer'):
        entries = [item for item in record['items'] if item.get('role') == role and not item.get('source_folio')]
        if role == 'footer' and record.get('running_folio'):
            entries.append(record['running_folio'])
        for row in text_rows(entries):
            text = '\t'.join(item['text'] for item in row)
            runs = _footer_runs(text, index, page_start=page_start)
            stops = [*row[0].get('tab_stops', ())]
            for item in row[1:]:
                stops.extend([item['bbox'][0], *item.get('tab_stops', ())])
            roles.append((role, runs, row[0]['size'], row[0]['bold'], stops, row[-1]['bbox'][2],
                          all(_uses_scan_style(item) for item in row)))
    return roles


def _section_key(entry):
    index, record = entry
    norm_roles = []
    for role, runs, *_ in _roles(record, index):
        tokens = tuple((field, '' if field else re.sub(r'[—–−－]', '-', ''.join(normalize('NFKC', text).split())))
                       for field, text in runs)
        # Odd/even mirrored running headers swap folio and title sides (e.g. 'Title -81-' vs '-82- Title').
        # Canonicalize order when a PAGE field is present so odd/even pages stay in one continuous section.
        if any(field == 'PAGE' for field, _ in tokens):
            fields = tuple(sorted(field for field, _ in tokens if field))
            literals = ''.join(sorted(t for field, t in tokens if not field and t))
            norm_roles.append((role, fields, literals))
        else:
            norm_roles.append((role, tokens))
    return round(record['width'], 1), round(record['height'], 1), tuple(norm_roles)


def _page_groups(pages):
    """Keep scan pages independent while retaining continuous native PDF prose."""
    def key(entry):
        index, record = entry
        scan = any(_uses_scan_style(item) for item in record['items'])
        return _section_key(entry), index if scan else None

    for (section_key, source), group in groupby(enumerate(pages), key=key):
        yield section_key, list(group), source is not None


def _references(roles, available_roles, parts, links, ratio, index, width, margins, *, scan_styles=None):
    references = []
    for role, tag in (('header', 'hdr'), ('footer', 'ftr')):
        if role not in available_roles:
            continue
        root = ET.Element(f'{{{W}}}{tag}')
        for kind, runs, size, bold, stops, right_edge, scanned in roles:
            if kind != role:
                continue
            node = paragraph(root, size=size*ratio, bold=bold, after=0, reflow=True,
                             style='ScanMargin' if scanned else None,
                             scan_styles=scan_styles if scanned else None,
                             tab_stops=[position*ratio-margins[0] for position in stops])
            if stops and right_edge*ratio >= width*.8:
                # A right-hand running label stays on its line even when
                # Word's replacement font is slightly wider than the scan.
                right_tab = node.findall(f'{{{W}}}pPr/{{{W}}}tabs/{{{W}}}tab')[-1]
                right_tab.set(f'{{{W}}}val', 'right')
                right_tab.set(f'{{{W}}}pos', str(round((min(right_edge*ratio, width-margins[2])-margins[0])*20)))
            for field, text in runs:
                for token in re.split(r'(\t)', text):
                    if not token:
                        continue
                    parent = element(node, 'fldSimple', instr=field) if field else node
                    run = element(parent, 'r')
                    if not scanned or bold:
                        props = element(run, 'rPr')
                        if not scanned:
                            element(props, 'sz', val=round(size*ratio*2))
                        if bold:
                            element(props, 'b')
                    if token == '\t':
                        element(run, 'tab')
                    else:
                        value = element(run, 't')
                        value.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
                        value.text = token
        if not len(root):
            paragraph(root, after=0)
        name, identity = f'{role}{index+1}.xml', f'rId{role}{index+1}'
        parts['word/'+name] = ET.tostring(root, encoding='utf-8', xml_declaration=True)
        links.append((identity, role, name))
        references.append((role, identity))
    return references


def _pictured_cell_text(runs):
    return ''.join(run['picture'].get('ocr_text', '') for run in runs if run.get('picture'))


def _check_page_text(page, items):
    import pymupdf as p

    raw = page.get_text('rawdict', flags=p.TEXTFLAGS_RAWDICT & ~p.TEXT_PRESERVE_IMAGES)
    expected = ''.join(char['c'] for block in raw.get('blocks', ()) for line in block.get('lines', ())
                       for span in line.get('spans', ()) for char in span.get('chars', ()))
    actual = []
    for item in items:
        if item['kind'] == 'table':
            for cell in item['table'].cells:
                runs = item['cell_runs'].get((cell.row, cell.col), ())
                if runs:
                    actual.extend(run['text'] for run in runs if not run.get('image_text'))
                    actual.append(_pictured_cell_text(runs))
                else:
                    actual.append(cell.text)
        elif item['kind'] == 'text':
            actual.append(item['text'])
        else:
            actual.append(item.get('ocr_text', ''))
    if character_counts(expected) != character_counts(''.join(actual)):
        raise ValueError(f'原 PDF 第 {page.number+1} 页文字完整性校验失败，未保存 Word。')


def _ordered_text(node):
    parts = {f'{{{W}}}t': None, f'{{{W}}}br': '\n', f'{{{W}}}tab': '\t'}
    return ''.join((entry.text or '') if parts[entry.tag] is None else parts[entry.tag]
                   for entry in node.iter() if entry.tag in parts)


def _same_text(first, second):
    # Whitespace can be represented as a Word tab or break element.
    return ' '.join(first.split()) == ' '.join(second.split())


def _check_table(node, item):
    cells = {(cell.row, cell.col): cell for cell in item['table'].cells}
    for row, entry in enumerate(node.findall(f'{{{W}}}tr')):
        col = 0
        for tc in entry.findall(f'{{{W}}}tc'):
            cell = cells.get((row, col))
            runs = item['cell_runs'].get((row, col), ())
            expected = (''.join(run['text'] for run in runs if not run.get('image_text'))
                        if runs else cell.text if cell else '')
            if not _same_text(_ordered_text(tc), expected):
                raise ValueError(f'原 PDF 第 {item["page"]+1} 页表格字段校验失败，未保存 Word。')
            span = tc.find(f'{{{W}}}tcPr/{{{W}}}gridSpan')
            col += 1 if span is None else int(span.get(f'{{{W}}}val'))


def _side_figures(layout):
    attached = defaultdict(list)
    inline = []
    paragraphs = [item for item in layout if item['kind'] == 'text']
    for item in layout:
        if item['kind'] == 'image' and item.get('image_role') == 'figure':
            left, top, right, bottom = item['bbox']
            candidates = [entry for entry in paragraphs if entry['page'] == item['page'] and
                          entry.get('column', -1) == item.get('column', -1) and
                          entry['bbox'][1] < bottom and entry['bbox'][3] > top and
                          (entry['bbox'][2]+.5 <= left or right+.5 <= entry['bbox'][0])]
            if candidates:
                target = min(candidates, key=lambda entry: abs(entry['bbox'][1] - top))
                attached[id(target)].append(item)
                continue
        inline.append(item)
    return inline, attached


def _columns(item, room, left_margin):
    bounds = item.get('column_bounds', ())
    if len(bounds) < 2:
        return ()
    columns = []
    left = left_margin
    for (_, right), (next_left, _) in zip(bounds, bounds[1:]):
        gap = max(6, min(36, next_left-right))
        columns.append((next_left-left-gap, gap))
        left = next_left
    columns.append((left_margin+room-left, 0))
    if any(width < 28 for width, _ in columns):
        return column_settings(item, room)
    return tuple(columns)


def _continues_across_page(previous, current, height):
    # Only join clear continuations at the boundaries of comparable prose pages.
    for item in (previous, current):
        if (item['kind'] != 'text' or item.get('heading') or item.get('list_indent') or item.get('fill_colour')
                or item.get('tab_stops') or item.get('wrap_right') or item.get('column_count', 1) > 1):
            return False
    size = current['size']
    head = current['text'].lstrip()[:1]
    tail = previous['text'].rstrip()[-1:]
    return (previous['page'] + 1 == current['page'] and previous['bbox'][3] >= height*.75
            and current['bbox'][1] <= min(96, height*.22) and abs(previous['bbox'][0]-current['bbox'][0]) < size*.5
            and abs(previous['size']-size) <= size*.15 and not current['first_line_indent']
            and tail not in '。！？!?；;:：.' and (head.islower() or '\u3400' <= head <= '\u9fff'))


def _keep_paired_columns(layout, content_height):
    """Keep short separately titled lanes intact when Word has to move them."""
    keep = set()
    for (_, bounds), group in groupby(layout, key=lambda item: (item['page'], item.get('column_bounds', ()))):
        if not bounds:
            continue
        lanes = [list(items) for _, items in groupby(group, key=lambda item: item['column'])]
        if len(lanes) != len(bounds) or not all(lane[0].get('column_title') for lane in lanes):
            continue
        if all(lane[-1]['bbox'][3] - lane[0]['bbox'][1] < content_height*.85
               and all(item['kind']=='text' for item in lane) for lane in lanes):
            keep.update(id(item) for lane in lanes for item in lane[:-1])
    return keep


def _uses_scan_style(item):
    runs = [run for run in item.get('runs', ()) if run['text'].strip()]
    return item.get('scanned') or bool(runs and all(run.get('hidden') for run in runs))


def _assign_scan_headings(pages):
    headings = [item for page in pages for item in page['items']
                if item.get('heading') and not item.get('role') and _uses_scan_style(item)]
    if not headings:
        return
    first_page = pages[0]
    first = next((item for item in first_page['items'] if item['kind']=='text' and not item.get('role')), None)
    if first is headings[0] and not first.get('column_title') and first['bbox'][1] < first_page['height']*.25:
        left, _, right, _ = first['bbox']
        centered = abs(left+right-first_page['width']) <= first_page['width']*.12
        next_size = max((item['size'] for item in headings[1:]), default=0)
        if centered or first['size'] >= next_size*1.12:
            first['scan_style'] = 'ScanTitle'
            headings = headings[1:]
    level, band = 0, 0
    for item in sorted(headings, key=lambda entry: -entry['size']):
        if not band or band-item['size'] > max(1,band*.09):
            level, band = min(3,level+1), item['size']
        item['scan_style'] = f'ScanHeading{level}'


def _is_caption(owner, item):
    return (owner and item and owner['kind'] in ('image','table') and item['kind']=='text'
            and owner.get('page')==item.get('page') and len(item['text'])<=100
            and re.match(r'^(?:[图表]\s*[一二三四五六七八九十\d]+|(?:fig(?:ure)?\.?|table)\s+\d+)',
                         item['text'].strip(), flags=re.IGNORECASE))


def adaptive_scan_styles(pages):
    """Derive editable Word scan styles from the document's measured OCR body glyph height and pitch."""
    sizes, char_widths, pitches, para_gaps = [], [], [], []
    for record in pages:
        items = [item for item in record['items'] if not item.get('role')]
        for idx, item in enumerate(items):
            if item['kind'] != 'text' or not _uses_scan_style(item):
                continue
            if item.get('scan_style') not in (None, 'ScanBody'):
                continue
            prev = items[idx - 1] if idx else None
            nxt = items[idx + 1] if idx + 1 < len(items) else None
            if _is_caption(prev, item) or (nxt and nxt['kind'] == 'table' and _is_caption(nxt, item)):
                continue
            lc = max(1, item.get('line_count', 1))
            sz = item.get('size', 0)
            if 6 <= sz <= 28:
                sizes.extend([sz] * lc)
            w = item['bbox'][2] - item['bbox'][0]
            h = item['bbox'][3] - item['bbox'][1]
            if lc >= 2 and h > 0:
                pitch = h / lc
                if 8 <= pitch <= 48:
                    pitches.extend([pitch] * lc)
                txt = item['text'].strip()
                eff = sum(1.0 if ord(c) > 127 else .52 for c in txt)
                if eff >= lc * 12 and w > 0:
                    cw = w / (eff / (lc - .35))
                    if 6 <= cw <= 28:
                        char_widths.extend([cw] * lc)
            if (nxt and nxt['kind'] == 'text' and _uses_scan_style(nxt)
                    and nxt.get('scan_style') in (None, 'ScanBody')
                    and nxt.get('column', -1) == item.get('column', -1)):
                gap = nxt['bbox'][1] - item['bbox'][3]
                if 0 <= gap <= 40:
                    para_gaps.append(gap)
    if len(sizes) < 3:
        return dict(SCAN_STYLES)
    med_sz = statistics.median(sizes)
    target_sz = med_sz * .93
    if len(char_widths) >= 3:
        # Respect condensed/narrow source fonts so Microsoft YaHei does not wrap extra lines.
        target_sz = min(target_sz, statistics.median(char_widths) * .88)
    body_size = max(8.5, min(14.0, round(target_sz * 2) / 2))
    if len(pitches) >= 2:
        med_pitch = statistics.median(pitches)
        # Nominal style spacing. The source-page budget below uses Word's full line advance.
        line_spacing = max(1.0, min(1.45, round((med_pitch / (1.32 * body_size)) * 20) / 20))
    else:
        med_pitch = None
        line_spacing = SCAN_STYLES['ScanBody'].line_spacing
    if len(para_gaps) >= 2 and med_pitch is not None:
        med_gap = statistics.median(para_gaps)
        inter_line = max(0.0, med_pitch - med_sz)
        extra_gap = max(0.0, med_gap - inter_line)
        body_after = max(1.5, min(8.0, round(extra_gap * 2) / 2))
    else:
        body_after = SCAN_STYLES['ScanBody'].after

    def _half(val, lo, hi):
        return max(lo, min(hi, round(val * 2) / 2))

    table_body = _half(body_size - .5, 8.5, 10.5)
    table_head = _half(table_body + .5, 9.0, 11.0)
    styles = dict(SCAN_STYLES)
    styles['ScanBody'] = replace(SCAN_STYLES['ScanBody'], size=body_size,
                                 line_spacing=line_spacing, after=body_after)
    styles['ScanHeading3'] = replace(SCAN_STYLES['ScanHeading3'],
                                     size=_half(body_size * 1.12, 10.5, 16.0),
                                     before=min(6.0, max(3.0, body_after * 2)),
                                     after=min(4.0, max(2.0, body_after)))
    styles['ScanHeading2'] = replace(SCAN_STYLES['ScanHeading2'],
                                     size=_half(body_size * 1.28, 12.0, 18.0),
                                     before=min(9.0, max(4.5, body_after * 3)),
                                     after=min(4.0, max(2.0, body_after)))
    styles['ScanHeading1'] = replace(SCAN_STYLES['ScanHeading1'],
                                     size=_half(body_size * 1.5, 14.0, 20.0),
                                     before=min(12.0, max(6.0, body_after * 4)),
                                     after=min(6.0, max(3.0, body_after * 1.5)))
    styles['ScanTitle'] = replace(SCAN_STYLES['ScanTitle'],
                                  size=_half(body_size * 1.8, 16.0, 24.0))
    styles['ScanTableBody'] = replace(SCAN_STYLES['ScanTableBody'], size=table_body)
    styles['ScanTableHeader'] = replace(SCAN_STYLES['ScanTableHeader'], size=table_head)
    styles['ScanCaption'] = replace(SCAN_STYLES['ScanCaption'], size=_half(body_size - 1.0, 8.5, 10.5))
    styles['ScanMargin'] = replace(SCAN_STYLES['ScanMargin'], size=_half(body_size - 1.0, 8.5, 10.0))
    return styles


def _table_extent(item, styles):
    """Word expands at-least rows when a narrow cell wraps to another line."""
    table = item['table']
    heights = list(table.row_heights)
    size = styles['ScanTableBody'].size
    for cell in table.cells:
        if not cell.text or cell.row_span != 1:
            continue
        width = max(1, sum(table.col_widths[cell.col:cell.col + cell.col_span]) - 3)
        runs = item['cell_runs'].get((cell.row, cell.col))
        text = ''.join(r['text'] for r in runs if not r.get('image_text')) if runs else cell.text
        lines = sum(max(1, ceil(sum(1 if ord(c) > 127 else .52 for c in line) * size / width))
                    for line in text.splitlines())
        heights[cell.row] = max(heights[cell.row], lines * size * SCAN_LINE_FACTOR)
    return sum(heights)


def _scan_extent(layout, styles, width, previous_bottom):
    fixed = 0
    text_height = 0
    gaps = 0
    for item in layout:
        _, top, _, bottom = item['bbox']
        if item['kind'] != 'text':
            fixed += (_table_extent(item, styles) if item['kind'] == 'table' else bottom - top) + 5
            previous_bottom = bottom
            continue
        style = styles[item.get('scan_style', 'ScanBody')]
        lines = max(1, item['line_count'])
        if not item.get('tab_stops'):
            units = sum(1 if ord(c) > 127 else .52 for c in item['text'])
            lines = max(lines, ceil((units * style.size + item.get('first_line_indent', 0)) / width))
        text_height += style.size * SCAN_LINE_FACTOR * lines
        if previous_bottom is not None:
            gaps += max(0, top - previous_bottom - style.size * .5)
        previous_bottom = bottom
    return fixed, text_height, gaps


def _scan_spacing(layout, styles, height, width, left_margin=0):
    """Each consecutive group of parallel columns occupies only its tallest column."""
    fixed = text_height = gaps = 0
    previous_bottom = None
    for columns, group in groupby(layout, key=lambda item: _columns(item, width, left_margin)):
        items = list(group)
        if columns:
            lanes = defaultdict(list)
            for item in items:
                lanes[item['column']].append(item)
            costs = [_scan_extent(lane, styles, columns[i][0], previous_bottom)
                     for i, lane in lanes.items()]
            # The column with the most whitespace need not have the most text.
            f, t, _ = max(costs, key=lambda c: c[0] + 1.06*c[1])
            g = max(a + 1.06*b + c for a, b, c in costs) - (f + 1.06*t)
        else:
            f, t, g = _scan_extent(items, styles, width, previous_bottom)
        fixed += f
        text_height += t
        gaps += g
        previous_bottom = max(item['bbox'][3] for item in items) if columns else items[-1]['bbox'][3]
    usable = max(1, height - fixed - 8)
    gap_scale = min(1, max(0, usable - text_height * 1.06) / max(1, gaps))
    pitch_limit = (usable - gaps * gap_scale) / max(1, text_height)
    return max(.9, pitch_limit), gap_scale, max(.85, min(1, pitch_limit / .9))


def _write_section(body, layout, width, height, margins, references, break_type, add_picture, cancel,
                   scan_styles=None, page_start=None, scanned_page=False):
    styles_map = scan_styles or SCAN_STYLES
    available = max(1, width - margins[0] - margins[2])
    content_height = max(1, height-margins[1]-margins[3])
    columns, column, previous = (), 0, None
    layout, attached = _side_figures(layout)
    if scanned_page:
        pitch_limit, gap_scale, font_scale = _scan_spacing(layout, styles_map, content_height, available, margins[0])
        from app.ocr.scan_typography import body_pitch, format_scan_paragraph
        pitch_target = body_pitch(layout, styles_map['ScanBody'].size) if font_scale == 1 and not attached else None
    keep_paired = _keep_paired_columns(layout, content_height)
    compact_lines = defaultdict(int)
    body_style = styles_map['ScanBody']
    compact_pitch_limit = body_style.size * 1.32 * max(1.0, body_style.line_spacing * .85)
    for item in layout:
        if item['kind'] == 'text' and item.get('scanned'):
            pitch = (item['bbox'][3]-item['bbox'][1])/max(1,item['line_count'])
            if pitch <= compact_pitch_limit:
                compact_lines[item['page']] += item['line_count']
    for index, item in enumerate(layout):
        check_cancel(cancel)
        settings = _columns(item, available, margins[0])
        # A later source page starts a new column group even when the widths match.
        new_columns = columns and previous and previous['page'] != item['page'] and item.get('column', 0) <= column
        if settings != columns or new_columns:
            if index:
                attach_section(body, width, height, break_type=break_type,
                               references=references, margins=margins, columns=columns,
                               page_start=page_start)
                page_start = None
                break_type = 'continuous'
            columns, column = settings, item.get('column', 0)
        elif columns and item['column'] != column:
            boundary = paragraph(body, size=1, after=0, line_height=1.3)
            element(element(boundary, 'r'), 'br', type='column')
            column = item['column']
        column_left = margins[0]+sum(width+gap for width, gap in columns[:column]) if columns else margins[0]
        room = columns[column][0] if columns else available
        left, top, right, bottom = item['bbox']
        before = 0
        top_edge, bottom_edge = item.get('fill_bbox', item['bbox'])[1::2]
        if previous and previous['kind'] != 'text' and previous['page'] == item['page']:
            before = max(0, min(72, top_edge - previous['bbox'][3]))
        following = layout[index+1] if index+1 < len(layout) else None
        after = 0 if following is None else 4
        if following and following['page'] == item['page']:
            separate_columns = item.get('column_count', 1) > 1 and following.get('column_count', 1) > 1
            if not separate_columns or following.get('column') == item.get('column'):
                after = max(0, min(96, following.get('fill_bbox', following['bbox'])[1] - bottom_edge))

        if item['kind'] == 'table':
            if previous and previous['kind'] == 'table':
                paragraph(body, size=1, after=0, line_height=max(1.3, before))
            offset = min(max(0, left-column_left), max(0, room-sum(item['table'].col_widths)))
            cell_scale = 1
            if scanned_page and pitch_limit < 1 and bottom-top > content_height * .55:
                # A long, wrapped note can expand an at-least row beyond
                # its scan box. Reserve space for remaining text and figures.
                needed = _table_extent(item, styles_map)
                if needed > bottom-top:
                    cell_scale = max(.86, ((bottom-top) / needed) ** .5)
            node = write_table(body, item['table'], room-offset, content_height, cell_runs=item['cell_runs'],
                               inline_left=offset, structured=True, reflow=True,
                               border_colour=item.get('border_colour', '606060'),
                               picture_writer=partial(add_picture, available_height=content_height-8),
                               compact_rows=scanned_page and pitch_limit < 1.05,
                               scan_font_scale=cell_scale,
                               standard_scan=item.get('scanned', False), scan_styles=styles_map)
            _check_table(node, item)
        elif item['kind'] == 'image':
            has_caption = bool(_is_caption(item, following))
            offset = min(max(0, left-column_left), max(0, room-(right-left)))
            gap = 4 if has_caption else after
            if scanned_page:
                gap = min(4, gap)
                before = 0
            node = paragraph(body, size=1, after=gap, before=before, left_indent=offset, reflow=True,
                             keep_with_next=has_caption)
            add_picture(node, item, room-offset,
                        available_height=content_height-before-gap-(36 if has_caption else 8))
        else:
            indent = item.get('first_line_indent', 0)
            edge0, _, edge1, _ = item.get('fill_bbox', item['bbox'])
            left_gap, right_gap = max(0, edge0-column_left), max(0, column_left+room-edge1)
            align = 'left'
            right_indent = 0
            left_indent = max(0, left_gap-indent)
            shading_padding = ()
            if item.get('fill_bbox'):
                left_indent = left_gap
                indent = max(0, left-edge0)
                right_indent = right_gap
                shading_padding = (max(0, top-top_edge), 0, max(0, bottom_edge-bottom), 0)
            elif not item.get('list_indent') and item['line_count'] == 1:
                if min(left_gap, right_gap) > item['size'] and abs(left_gap-right_gap) < item['size']:
                    align, left_indent, indent = 'center', 0, 0
                elif right_gap < item['size'] and left_gap > 3*item['size']:
                    align, left_indent, indent = 'right', 0, 0
            style = None
            single_spacing = False
            caption_before_table = following and following['kind']=='table' and _is_caption(following, item)
            if _uses_scan_style(item):
                style = ('ScanCaption' if _is_caption(previous, item) or caption_before_table
                         else item.get('scan_style', 'ScanBody'))
                before = after = None
                # OCR boxes can overlap, but a paragraph's line pitch is
                # still measurable. Keep the named type style and allow Word
                # to expand edited lines instead of setting an exact height.
                pitch = (bottom-top)/max(1,item['line_count'])
                next_table = following and following['kind']=='table' and following['page']==item['page']
                style_spec = styles_map[style]
                tight_limit = (style_spec.size * 1.6 if next_table
                               else style_spec.size * 1.32 * max(1.0, style_spec.line_spacing * .85))
                if (item.get('scanned') and not item.get('fill_bbox')
                        and ((style == 'ScanBody' and compact_lines[item['page']] >= 4) or next_table)
                        and pitch <= tight_limit):
                    single_spacing = True
                    if next_table or (following and following['page']==item['page']
                                      and following.get('column',-1)==item.get('column',-1)):
                        after = min(style_spec.after,max(0,following['bbox'][1]-bottom))
                if style == 'ScanTitle' and following and following['page']==item['page']:
                    after = min(style_spec.after,max(0,following['bbox'][1]-bottom))
                if style in ('ScanTitle','ScanCaption'):
                    align, indent = 'center', 0
                    if not item.get('fill_bbox'):
                        left_indent = right_indent = 0
            raw_stops = [position - column_left for position in item.get('tab_stops', ()) if position - column_left > 0]
            max_stop = max(12.0, room - 24.0)
            if raw_stops and max(raw_stops) > max_stop:
                stop_scale = max_stop / max(raw_stops)
                raw_stops = [pos * stop_scale for pos in raw_stops]
            line_multiple = None
            if scanned_page and style:
                line_multiple = min(pitch_limit, 1 if single_spacing else style_spec.line_spacing)
                before = 0
                if previous:
                    before = max(0, top - previous['bbox'][3] - style_spec.size * .5) * gap_scale
                    if previous.get('rule_gap') and pitch_target and line_multiple > 1:
                        # The border consumes extra leading. Keep the original
                        # gap on headings already packed to single spacing.
                        distance = top - previous['bbox'][3]
                        advance = min(pitch_target, style_spec.size * SCAN_LINE_FACTOR * line_multiple)
                        before = min(before, max(0, distance - previous['rule_gap'] - advance + style_spec.size*1.4))
                after = 0
                if (pitch_target and style == 'ScanBody' and item['line_count'] >= 2
                        and not raw_stops and not item.get('list_indent') and not item.get('fill_bbox')):
                    units = sum(1 if ord(c) > 127 else .55 for c in item['text'])
                    floor = (units * style_spec.size + indent) / item['line_count']
                    if floor + style_spec.size <= right - left and right - left >= room * .65:
                        left_indent = left_gap
                        right_indent = right_gap
            node = paragraph(body, item['text'], size=item['size'], bold=item['bold'], runs=item.get('runs'),
                             heading_level=item.get('heading_level'), colour=item.get('colour'),
                             fill_colour=item.get('fill_colour'), alignment=align, before=before, after=after,
                             left_indent=left_indent, right_indent=right_indent, first_line_indent=indent,
                             list_indent=item.get('list_indent', 0), reflow=True,
                             keep_with_next=id(item) in keep_paired or bool(caption_before_table),
                             style=style, single_spacing=single_spacing,
                             line_multiple=line_multiple,
                             font_scale=font_scale if scanned_page and style else 1,
                             shading_padding=shading_padding,
                             scan_styles=styles_map if style else None,
                             tab_stops=raw_stops)
            if scanned_page and style:
                format_scan_paragraph(node, item, style, style_spec.size, pitch_target, line_multiple, room)
            if not _same_text(_ordered_text(node), item['text']):
                raise ValueError(f'原 PDF 第 {item["page"]+1} 页正文顺序校验失败，未保存 Word。')
            for figure in attached[id(item)]:
                x, y, x1, y1 = figure['bbox']
                side = max(0, x-column_left)
                add_picture(node, figure, room-side, wrap=(side, max(0, y-top+(before or 0))),
                            wrap_text=max(x1-x, y1-y) > 36 and not raw_stops and (x1 - x) < room * .55,
                            available_height=content_height-8)
                run = node[-1]
                node.remove(run)
                node.insert(1, run)
        previous = item
    return columns, break_type, page_start


def write_reflow_document(doc, pages, body, parts, links, warnings, progress, cancel):
    _assign_scan_headings(pages)
    scan_styles = adaptive_scan_styles(pages)
    available_roles = {item['role'] for record in pages for item in record['items'] if item.get('role')}
    if any(record.get('running_folio') for record in pages):
        available_roles.add('footer')
    image_count = 0

    def add_picture(node, item, available, *, wrap=None, wrap_text=True, available_height=None):
        nonlocal image_count
        image_count += 1
        identity, name = f'rIdImage{image_count}', f'media/image-{image_count}.png'
        parts['word/'+name] = item['data']
        links.append((identity, 'image', name))
        picture(node, item, identity, image_count, max(1, available), in_paragraph=True, wrap=wrap, wrap_text=wrap_text,
                available_height=available_height)

    last_section = None
    last_key = None
    for key, indices, scanned in _page_groups(pages):
        source_width, source_height, _ = key
        ratio = min(1, 1584/max(source_width, source_height))
        width, height = source_width*ratio, source_height*ratio
        margins_by_page, layout = [], []
        for index, record in indices:
            check_cancel(cancel)
            if progress:
                progress(f'正在生成可编辑 Word · 第 {index+1}/{len(pages)} 页')
            items = record['items']
            if scanned:
                from app.ocr.word_columns import restore_open_columns
                items = restore_open_columns(doc[index], items)
                from app.ocr.scan_typography import mark_letterhead
                mark_letterhead(doc[index], [item for item in items if not item.get('role')])
            warnings.extend(record['warnings'])
            _check_page_text(doc[index], items)
            if ratio < 1:
                warnings.append(f'原 PDF 第 {index+1} 页超出 Word 纸张尺寸，已等比例缩放。')
            if any(not item.get('role') for item in items):
                margins_by_page.append(page_margins(
                    [dict(item, bbox=item['fill_bbox']) if item.get('fill_bbox') else item for item in items],
                    source_width, source_height))
            content = [dict(item, page=index) for item in scaled_layout(items, ratio) if not item.get('role')]
            if layout and content and _continues_across_page(layout[-1], content[0], height):
                previous, current = layout[-1], content.pop(0)
                previous['text'], previous['runs'] = join_paragraph_text(previous, current, reflow=True)
                previous['line_count'] += current['line_count']
            layout.extend(content)
        margins = tuple(value*ratio for value in map(min, zip(*margins_by_page))) if margins_by_page else (36,36,36,36)
        index, record = indices[0]
        if scanned and layout:
            top = min(item['bbox'][1] for item in layout)
            margins = (margins[0], max(margins[1], min(top - 4, height * .35)), *margins[2:])
            # Word positions the actual footer above the bottom margin. Small
            # trailing scan marks must not push the final paragraph to a new page.
            footer_lines = sum(role[0] == 'footer' for role in _roles(record, index))
            if footer_lines:
                reserve = 9 + footer_lines * scan_styles['ScanMargin'].size * SCAN_LINE_FACTOR
                margins = (*margins[:3], max(margins[3], reserve))
        # A separate page need not duplicate the same running header/footer.
        if key != last_key:
            references = _references(_roles(record, index), available_roles, parts, links, ratio, index, width, margins,
                                     scan_styles=scan_styles)
            last_key = key
        else:
            references = last_section['references']
        start = 'nextPage' if last_section else 'continuous'
        if last_section:
            attach_section(body, **last_section)
        page_start = record.get('folio_start') if last_section is None else None
        columns, end, page_start = _write_section(
            body, layout, width, height, margins, references, start, add_picture, cancel,
            scan_styles=scan_styles, page_start=page_start, scanned_page=scanned)
        last_section = dict(width=width, height=height, margins=margins, references=references,
                            columns=columns, break_type=end, page_start=page_start)
    if not len(body) or body[-1].tag == f'{{{W}}}tbl':
        paragraph(body, size=1, after=0, line_height=1.0)
    section(body, **last_section)
    return scan_styles
