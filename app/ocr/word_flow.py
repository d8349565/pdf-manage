"""Write the automatic PDF export as editable Word sections."""
from collections import defaultdict
from itertools import groupby
from functools import partial
import re
from unicodedata import normalize
from xml.etree import ElementTree as ET

from app.documentlayout import join_paragraph_text
from app.output import check_cancel
from app.ocr.word_export import (W, SCAN_STYLES, attach_section, character_counts, column_settings, element, page_margins,
                                 paragraph, picture, scaled_layout, section, write_table)
from app.pdf2excel.analyzer import text_rows


def _footer_runs(text, index):
    """识别页脚区中与当前页码匹配的装饰型/中英文页码并转为 PAGE/NUMPAGES 域，避免逐页强制分节。

    注：该启发式仅作用于页脚候选区（role='footer'），若页脚恰有与页码同值的 (1) 类编号会合并分节，不影响正文文字。
    """
    page_num = index + 1
    value = text.strip()
    if value.isdecimal() and int(value) == page_num:
        return (('PAGE', value),)
    decorated = re.match(r'^(\s*[-—–·(\[（【]\s*)(\d+)(\s*[-—–·)\]）】]\s*)$', text)
    if decorated and int(decorated[2]) == page_num:
        return ((None, decorated[1]), ('PAGE', decorated[2]), (None, decorated[3]))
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
    for role in ('header', 'footer'):
        entries = [item for item in record['items'] if item.get('role') == role and not item.get('source_folio')]
        if role == 'footer' and record.get('running_folio'):
            entries.append(record['running_folio'])
        for row in text_rows(entries):
            text = '\t'.join(item['text'] for item in row)
            runs = _footer_runs(text, index) if role == 'footer' else ((None, text),)
            stops = [*row[0].get('tab_stops', ())]
            for item in row[1:]:
                stops.extend([item['bbox'][0], *item.get('tab_stops', ())])
            roles.append((role, runs, row[0]['size'], row[0]['bold'], stops, row[-1]['bbox'][2],
                          all(_uses_scan_style(item) for item in row)))
    return roles


def _section_key(entry):
    index, record = entry
    roles = tuple((role, tuple((field, '' if field else ''.join(normalize('NFKC', text).split())) for field, text in runs))
                  for role, runs, *_ in _roles(record, index))
    return round(record['width'], 1), round(record['height'], 1), roles


def _references(roles, available_roles, parts, links, ratio, index, width, margins):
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
            and owner['page']==item['page'] and len(item['text'])<=100
            and re.match(r'^(?:[图表]\s*[一二三四五六七八九十\d]+|(?:fig(?:ure)?\.?|table)\s+\d+)',
                         item['text'].strip(), flags=re.IGNORECASE))


def _write_section(body, layout, width, height, margins, references, break_type, add_picture, cancel):
    available = max(1, width - margins[0] - margins[2])
    content_height = max(1, height-margins[1]-margins[3])
    columns, column, previous = (), 0, None
    layout, attached = _side_figures(layout)
    keep_paired = _keep_paired_columns(layout, content_height)
    compact_lines = defaultdict(int)
    for item in layout:
        if item['kind'] == 'text' and item.get('scanned'):
            pitch = (item['bbox'][3]-item['bbox'][1])/max(1,item['line_count'])
            if pitch <= SCAN_STYLES['ScanBody'].size*1.6:
                compact_lines[item['page']] += item['line_count']
    for index, item in enumerate(layout):
        check_cancel(cancel)
        settings = _columns(item, available, margins[0])
        # A later source page starts a new column group even when the widths match.
        new_columns = columns and previous and previous['page'] != item['page'] and item.get('column', 0) <= column
        if settings != columns or new_columns:
            if index:
                attach_section(body, width, height, break_type=break_type,
                               references=references, margins=margins, columns=columns)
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
            node = write_table(body, item['table'], room-offset, content_height, cell_runs=item['cell_runs'],
                               inline_left=offset, structured=True, reflow=True,
                               border_colour=item.get('border_colour', '606060'),
                               picture_writer=partial(add_picture, available_height=content_height-8),
                               standard_scan=item.get('scanned', False))
            _check_table(node, item)
        elif item['kind'] == 'image':
            has_caption = bool(_is_caption(item, following))
            offset = min(max(0, left-column_left), max(0, room-(right-left)))
            gap = 4 if has_caption else after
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
                if (item.get('scanned') and not item.get('fill_bbox')
                        and ((style == 'ScanBody' and compact_lines[item['page']] >= 4) or next_table)
                        and pitch <= SCAN_STYLES[style].size*1.6):
                    single_spacing = True
                    if next_table or (following and following['page']==item['page']
                                      and following.get('column',-1)==item.get('column',-1)):
                        after = min(SCAN_STYLES[style].after,max(0,following['bbox'][1]-bottom))
                if style == 'ScanTitle' and following and following['page']==item['page']:
                    after = min(SCAN_STYLES[style].after,max(0,following['bbox'][1]-bottom))
                if style in ('ScanTitle','ScanCaption'):
                    align, indent = 'center', 0
                    if not item.get('fill_bbox'):
                        left_indent = right_indent = 0
            node = paragraph(body, item['text'], size=item['size'], bold=item['bold'], runs=item.get('runs'),
                             heading_level=item.get('heading_level'), colour=item.get('colour'),
                             fill_colour=item.get('fill_colour'), alignment=align, before=before, after=after,
                             left_indent=left_indent, right_indent=right_indent, first_line_indent=indent,
                             list_indent=item.get('list_indent', 0), reflow=True,
                             keep_with_next=id(item) in keep_paired or bool(caption_before_table),
                             style=style, single_spacing=single_spacing,
                             shading_padding=shading_padding,
                             tab_stops=[position-column_left for position in item.get('tab_stops', ())])
            if not _same_text(_ordered_text(node), item['text']):
                raise ValueError(f'原 PDF 第 {item["page"]+1} 页正文顺序校验失败，未保存 Word。')
            for figure in attached[id(item)]:
                x, y, x1, y1 = figure['bbox']
                side = max(0, x-column_left)
                add_picture(node, figure, room-side, wrap=(side, max(0, y-top+(before or 0))),
                            wrap_text=max(x1-x,y1-y) > 36, available_height=content_height-8)
                run = node[-1]
                node.remove(run)
                node.insert(1, run)
        previous = item
    return columns, break_type


def write_reflow_document(doc, pages, body, parts, links, warnings, progress, cancel):
    _assign_scan_headings(pages)
    available_roles = {item['role'] for record in pages for item in record['items'] if item.get('role')}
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
    for key, group in groupby(enumerate(pages), key=_section_key):
        indices = list(group)
        source_width, source_height, _ = key
        ratio = min(1, 1584/max(source_width, source_height))
        width, height = source_width*ratio, source_height*ratio
        margins_by_page, layout = [], []
        for index, record in indices:
            check_cancel(cancel)
            if progress:
                progress(f'正在生成可编辑 Word · 第 {index+1}/{len(pages)} 页')
            items = record['items']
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
        references = _references(_roles(record, index), available_roles, parts, links, ratio, index, width, margins)
        start = 'nextPage' if last_section else 'continuous'
        if last_section:
            attach_section(body, **last_section)
        columns, end = _write_section(body, layout, width, height, margins, references, start, add_picture, cancel)
        last_section = dict(width=width, height=height, margins=margins, references=references,
                            columns=columns, break_type=end)
    if not len(body) or body[-1].tag == f'{{{W}}}tbl':
        paragraph(body, size=1, after=0, line_height=1.0)
    section(body, **last_section)
