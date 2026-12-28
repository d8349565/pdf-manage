from __future__ import annotations

import re
import pymupdf
from collections import Counter
from bisect import bisect_right
from dataclasses import replace
from itertools import accumulate
from statistics import median
from app.pdf2excel.models import CellModel, CellStyle, TableModel
from app.pdf2excel.type_parser import _decimal_format, _safe_number, _signed_format, parse_value
from app.pdf2excel.style_parser import build_cell_style

EPSILON = 1.5  # PDF 点数容差
_SPACE_GROUPED_NUM = re.compile(r'^[+＋−－-]?[1-9]\d{0,2}(?:[ \u00a0\u2009\u202f]\d{3})+(?:\.\d+)?$')
_LEADING_ZERO_SPACED = re.compile(r'^0\d{1,2}(?:[ \u00a0\u2009\u202f]\d{3})+')
_VAL_WITH_PARENS = re.compile(r'^[+＋−－-]?\d+(?:[ ,，]\d{3})*(?:\.\d+)?\s*\([+＋−－-]?\d+(?:\.\d+)?%?\)$')
_PAREN_CHANGE = re.compile(r'^\([+＋−－-]\d+(?:\.\d+)?%?\)$')


def _is_table_numeric_text(text: str) -> bool:
    s = text.strip()
    if not s:
        return False
    if isinstance(parse_value(s)[0], (int, float)):
        return True
    return bool(_SPACE_GROUPED_NUM.fullmatch(s) or _VAL_WITH_PARENS.fullmatch(s) or _PAREN_CHANGE.fullmatch(s))


def _parse_column_spaced_numbers(cells: list[CellModel], col_count: int) -> None:
    """In predominantly numeric table columns (c >= 1), parse ISO/HK/TW space-grouped thousands like '1 643'."""
    by_col: dict[int, list[tuple[int, CellModel]]] = {}
    for idx, cell in enumerate(cells):
        if cell.col >= 1 and cell.col_span == 1 and cell.row >= 1:
            by_col.setdefault(cell.col, []).append((idx, cell))
    for col_idx, col_entries in by_col.items():
        non_empty = [(idx, c) for idx, c in col_entries if c.text.strip()]
        if len(non_empty) < 3:
            continue
        if any(_LEADING_ZERO_SPACED.match(c.text.strip()) for _, c in non_empty):
            continue
        spaced = [(idx, c) for idx, c in non_empty if not isinstance(c.value, (int, float))
                  and _SPACE_GROUPED_NUM.fullmatch(c.text.strip())]
        if len(spaced) < 2:
            continue
        plain_num = sum(1 for _, c in non_empty if isinstance(c.value, (int, float)))
        if (plain_num + len(spaced)) < max(3, len(non_empty) * .5):
            continue
        for idx, cell in spaced:
            raw = cell.text.strip()
            explicit_plus = raw[:1] in ('+', '＋')
            sign = '-' if raw[:1] in ('-', '−', '－') else ''
            unsigned = re.sub(r'[ \u00a0\u2009\u202f]', '', raw[1:] if raw[:1] in ('+', '＋', '-', '−', '－') else raw)
            val = _safe_number(sign + unsigned)
            if val is not None:
                cells[idx] = replace(
                    cell,
                    value=val,
                    number_format=_signed_format(_decimal_format(unsigned, grouped=True), explicit_plus),
                    style=replace(cell.style, horizontal='right'),
                )


def _outer_fill_paths(page):
    """Ignore same-colour inset fills used to paint the inside of a cell."""
    paths = page.get_drawings()
    rectangles = [index for index, path in enumerate(paths)
                  if path['type'] == 'f' and len(path['items']) == 1 and path['items'][0][0] == 're']
    if len(rectangles) > 2000:
        return {}
    outer = {}
    redundant = set()
    for index in sorted(rectangles, key=lambda index: -paths[index]['rect'].get_area()):
        path = paths[index]
        boxes = outer.setdefault(path['fill'], [])
        if any(box.contains(path['rect']) for box in boxes):
            redundant.add(index)
        else:
            boxes.append(path['rect'] + (-.2, -.2, .2, .2))
    if not redundant:
        return {}
    # Filled table cells often have a few points of top/bottom padding.
    # Snap those edges only in this fallback; a measured grid wins first.
    return {'paths': [path for index, path in enumerate(paths) if index not in redundant],
            'snap_y_tolerance': 5}


def _painted_rules(fills):
    """Give a filled hairline the same styling evidence as a stroked line."""
    for fill in fills:
        left, top, right, bottom = fill['bbox']
        width, height = right - left, bottom - top
        if not isinstance(fill['color'], (list, tuple)) or min(fill['color'], default=1) >= .94:
            continue
        if 0 < height <= EPSILON and width >= 8:
            mid = (top + bottom) / 2
            yield dict(bbox=(left, mid, right, mid), width=min(.65, height), color=fill['color'])
        elif 0 < width <= EPSILON and height >= 8:
            mid = (left + right) / 2
            yield dict(bbox=(mid, top, mid, bottom), width=min(.65, width), color=fill['color'])


def _refines_scan_grid(frame, aligned, spans):
    """Require a shared outline, stable extra rows, and actual whitespace at measured dividers."""
    if (aligned.row_count < max(4, frame.row_count + 1) or aligned.col_count <= frame.col_count
            or any(abs(a - b) > EPSILON for a, b in zip(frame.bbox, aligned.bbox))):
        return False
    # A missing cell indicates an intentional merge. Do not split it by inference.
    for grid in (frame, aligned):
        if len(grid.cells) != grid.row_count * grid.col_count or any(cell is None for cell in grid.cells):
            return False
    xs, ys = _build_grid(frame.cells, frame.bbox)
    cols, rows = _build_grid(aligned.cells, aligned.bbox)
    if len(rows) != aligned.row_count + 1 or len(cols) != aligned.col_count + 1:
        return False
    if any(not any(abs(y - row) <= EPSILON for row in rows) for y in ys):
        return False
    steps = [b - a for a, b in zip(rows[1:], rows[2:])]
    pitch = median(steps)
    if any(abs(step - pitch) > pitch * .25 for step in steps):
        return False
    # Existing column rules may lie off-centre in wide gutters. Verify that moving
    # each divider to the inferred position would keep every glyph on its own side.
    box = pymupdf.Rect(frame.bbox)
    glyphs = [char['bbox'] for span in spans if box.intersects(span['bbox'])
              for char in span.get('chars', ()) if char['c'].strip() and box.intersects(char['bbox'])]
    if not glyphs:
        return False
    for x in xs[1:-1]:
        col = min(cols[1:-1], key=lambda value: abs(value - x))
        if any(right > min(x, col) + EPSILON and left < max(x, col) - EPSILON
               for left, _, right, _ in glyphs):
            return False
    return True


def detect_tables(
    page: pymupdf.Page,
    spans: list[dict],
    lines: list[dict] | None = None,
    fills: list[dict] | None = None,
    warnings: list[str] | None = None,
    *,
    infer_aligned_tables: bool = False,
    scan_sheet: bool = False,
) -> list[TableModel]:
    """使用级联策略检测页面上的表格，并构建高质量 TableModel。"""
    if lines is None:
        lines = []
    if fills is None:
        fills = []

    strategies = [
        ("lines_strict", {"vertical_strategy": "lines_strict", "horizontal_strategy": "lines_strict"}),
        ("lines", {"vertical_strategy": "lines", "horizontal_strategy": "lines"}),
        ("text", {"vertical_strategy": "text", "horizontal_strategy": "text"}),
    ]

    best_tables = []
    best_strategy_name = "lines"
    raster_lines = []
    horizontal_rules = []
    incomplete_grids = []
    scan_frames = [] if scan_sheet else None
    has_images = bool(page.get_images())
    hidden = any(span.get('alpha', 255) == 0 for span in spans)
    is_scan = has_images and (hidden or any(
        (pymupdf.Rect(image['bbox']) & page.rect).get_area() >= page.rect.get_area() * .65
        for image in page.get_image_info()))
    # Curved artwork (for example a seal crossing a cell) is not a table
    # boundary. Supply only measured straight rules to the native grid finder.
    measured=[((line['bbox'][0],line['bbox'][1]),(line['bbox'][2],line['bbox'][3]))
              for line in lines if min(abs(line['bbox'][2]-line['bbox'][0]),abs(line['bbox'][3]-line['bbox'][1]))<=EPSILON]

    # Use measured rules even when an optional layout model misses a scan.
    for name, strategy in strategies:
        if name == 'text' and is_scan:
            from app.pdf2excel.raster_grid import raster_grid_lines
            raster_lines = raster_grid_lines(page, incomplete=incomplete_grids, horizontal_support=horizontal_rules,
                                             scan_frames=scan_frames)
            if raster_lines:
                detected = page.find_tables(use_layout=False, vertical_strategy='lines_strict', horizontal_strategy='lines_strict',
                                            add_lines=raster_lines)
                best_tables = [table for table in detected.tables if table.row_count >= 2 and table.col_count >= 2]
                if best_tables:
                    best_strategy_name = 'raster_grid'
                    if scan_frames and all(any(all(abs(u-v) <= EPSILON for u, v in zip(table.bbox, frame))
                                               for frame in scan_frames) for table in best_tables):
                        # An intact ruled body must not be split again at every line of a label.
                        best_strategy_name = 'measured_grid'
                    lines = [*lines, *[{'bbox': (*start, *end), 'width': .6, 'color': '#606060'}
                                     for start, end in raster_lines]]
                    break
        if name == 'text':
            columns = False
            if not hidden:
                from app.documentlayout import layout_from_raw
                raw = page.get_text('rawdict', flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
                columns = any(item.get('column_count', 1) > 1 for item in layout_from_raw(raw, []))
            if hidden or fills or has_images or infer_aligned_tables:
                from app.pdf2excel.alignment_grid import alignment_grid_lines
                aligned_lines,header_fills=alignment_grid_lines(page,spans)
                if aligned_lines:
                    detected=page.find_tables(use_layout=False,paths=[],vertical_strategy='lines_strict',
                                              horizontal_strategy='lines_strict',add_lines=aligned_lines)
                    best_tables=[table for table in detected.tables if table.row_count>=2 and table.col_count>=2]
                    if best_tables:
                        best_strategy_name='alignment_grid'
                        fills=[*fills,*header_fills]
                        lines=[*lines,*[{'bbox':(*start,*end),'width':.5,'color':'#808080'} for start,end in aligned_lines]]
                        if warnings is not None:
                            warnings.append(f'第 {page.number+1} 页弱边框表格按重复对齐及底纹推断，请核对行列。')
                        break
            if hidden or has_images:
                break
            if columns:
                if warnings is not None:
                    warnings.append(f'第 {page.number + 1} 页存在正文分栏，不按整页文字猜测表格。')
                break
        try:
            geometry = {}
            if measured and name != 'text':
                geometry = {'paths': [], 'add_lines': measured}
            elif fills and name == 'lines':
                geometry = _outer_fill_paths(page)
            detected = page.find_tables(use_layout=False, **strategy, **geometry)
        except Exception:
            continue

        if not detected or not detected.tables:
            continue

        # 有完整线框时直接使用线框结构；文字策略仅在无可用线框时兜底。
        # 不能以单元格数量选优，碎裂的网格反而会获得最高分。
        best_tables = [table for table in detected.tables
                       if table.row_count >= 2 and table.col_count >= 2]
        if best_tables:
            best_strategy_name = name
            break

    if has_images and hidden and not page.rotation and (not best_tables or best_strategy_name == 'alignment_grid'):
        from app.pdf2excel.record_grid import RecordGrid, supplement_tables
        best_tables = supplement_tables(best_tables, spans, page.rect.width, page.rect.height)
        if any(isinstance(t, RecordGrid) for t in best_tables):
            best_strategy_name = 'alignment_grid'
            if warnings is not None:
                warnings.append(f'第 {page.number+1} 页按重复数字列和列间空白恢复了表格，请核对行列。')

    # An incomplete scan can have a closed outer frame but only a few inner rules.
    # Refine that frame only when the text grid respects the measured dividers.
    if best_tables and best_strategy_name not in ('alignment_grid', 'measured_grid') and has_images and hidden:
        from app.pdf2excel.alignment_grid import alignment_grid_lines
        scan_grid = best_strategy_name == 'raster_grid' and not page.rotation
        aligned_lines,header_fills=alignment_grid_lines(
            page, spans, scan_columns=scan_grid, horizontal_rules=horizontal_rules if scan_grid else ())
        if aligned_lines:
            detected=page.find_tables(use_layout=False,vertical_strategy='lines_strict',horizontal_strategy='lines_strict',add_lines=aligned_lines)
            for candidate in detected.tables:
                if candidate.row_count<2 or candidate.col_count<2:
                    continue
                area=pymupdf.Rect(candidate.bbox)
                contained=[table for table in best_tables
                           if (area&pymupdf.Rect(table.bbox)).get_area()>=pymupdf.Rect(table.bbox).get_area()*.95
                           and (area.get_area()>=pymupdf.Rect(table.bbox).get_area()*1.25
                                or scan_grid and _refines_scan_grid(table, candidate, spans))]
                # Never join two separately measured tables merely because
                # their fields line up across a page gutter.
                if len(contained)==1:
                    if scan_grid:
                        frame = contained[0]
                        cells = [c for c in frame.cells if c is not None]
                        xs, ys = _build_grid(cells, frame.bbox)
                        if 4 <= len(xs) <= 65 and _record_bands(cells, xs, ys, spans):
                            continue  # Prefer the measured header over a wider text-only grid.
                    best_tables=[table for table in best_tables if table not in contained]+[candidate]
                    fills=[*fills,*header_fills]
                    lines=[*lines,*[{'bbox':(*start,*end),'width':.5,'color':'#808080'} for start,end in aligned_lines]]
                    if warnings is not None:
                        warning=f'第 {page.number+1} 页局部线框已结合文字对齐位置补全，请核对行列。'
                        if warning not in warnings:warnings.append(warning)

    if best_strategy_name == 'raster_grid' and hidden and not page.rotation:
        best_tables = [_verified_lattice(t, raster_lines, spans) for t in best_tables]
    page_no = page.number + 1  # 1-based 人类可读页码
    result_models = table_models(page_no, best_tables, best_strategy_name, spans, lines, fills, warnings)
    if warnings is not None and (incomplete_grids or raster_lines and not result_models):
        tolerance = (-EPSILON, -EPSILON, EPSILON, EPSILON)
        confirmed = [pymupdf.Rect(table.bbox) + tolerance for table in result_models]
        if not confirmed or any(not any(box.contains(area) for box in confirmed) for area in incomplete_grids):
            warnings.append(f'原 PDF 第 {page_no} 页表格待核对。')
    if result_models and best_strategy_name == 'text':
        from app.documentlayout import canonical_tables, table_has_column_gutters
        raw = page.get_text('rawdict', flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
        result_models = [table for table, upright in zip(result_models, canonical_tables(page, result_models))
                         if table_has_column_gutters(raw, upright)]
        if result_models and warnings is not None:
            warnings.append(f"第 {page_no} 页未识别到完整表格线，使用文字对齐推断，请重点核对行列。")
    return result_models


def _verified_lattice(table, lines, spans):
    """Reject spurious subdivisions only when a complete measured grid accounts for every field."""
    from app.pdf2excel.alignment_grid import _rows
    from app.pdf2excel.record_grid import RecordGrid
    x0,y0,x1,y1 = table.bbox
    if len(spans)>4000 or table.col_count<4 or table.row_count<4:
        return table
    xs=sorted({x for (x,y),(r,b) in lines if x==r and x0-2<=x<=x1+2 and y<=y0+2 and b>=y1-2})
    ys=sorted({y for (x,y),(r,b) in lines if y==b and y0-2<=y<=y1+2 and x<=x0+2 and r>=x1-2})
    if (not 4<=len(xs)<=table.col_count or not 5<=len(ys)<=table.row_count+1
            or any(abs(a-b)>2 for a,b in zip((xs[0],ys[0],xs[-1],ys[-1]),table.bbox))):
        return table
    if min(b-a for a,b in zip(xs,xs[1:]))<8 or min(b-a for a,b in zip(ys,ys[1:]))<5:
        return table
    selected=[s for s in spans if x0<=sum(s['bbox'][::2])/2<x1 and y0<=sum(s['bbox'][1::2])/2<y1]
    if not selected or any(s.get('alpha',255) or s.get('dir',(1,0))[0]<.98 for s in selected):
        return table
    rows=_rows(selected,scan_gap=.4)
    if len(rows)!=len(ys)-1:
        return table
    numeric=0
    for row,top,bottom in zip(rows,ys,ys[1:]):
        if len(row)!=len(xs)-1:
            return table
        for cell,left,right in zip(row,xs,xs[1:]):
            x,y,r,b=cell['bbox']
            if not left<=(x+r)/2<right or not top<=(y+b)/2<bottom:
                return table
            if x<left-EPSILON or r>right+EPSILON:
                return table
        if sum(isinstance(parse_value(c['text'])[0],(int,float)) for c in row) >= 2:
            numeric+=1
    if numeric<max(3,len(rows)*.6):
        return table
    # Keep the original outside edges. No inferred divider can cross a
    # merged heading because every accepted rule spans the entire grid.
    xs[0],ys[0],xs[-1],ys[-1]=table.bbox
    cells=[(x,y,r,b)for y,b in zip(ys,ys[1:]) for x,r in zip(xs,xs[1:])]
    return RecordGrid(table.bbox,cells,len(ys)-1,len(xs)-1,[])


def _number_between_rules(text, spans, rect, dividers):
    """Parse a number only when each extra bar is a separate OCR glyph on a measured rule."""
    bars = '|丨｜'
    raw = text.strip()
    if not raw or (raw[0] not in bars and raw[-1] not in bars):
        return None
    edges = [edge for char, edge in ((raw[0], rect[0]), (raw[-1], rect[2])) if char in bars]
    marks = sorted((s['bbox'][0] + s['bbox'][2]) / 2 for s in spans
                   if s.get('alpha') == 0 and s['text'].strip() in tuple(bars))
    if len(marks) != len(edges) or any(edge not in dividers or abs(x - edge) > EPSILON
                                       for x, edge in zip(marks, edges)):
        return None
    clean = raw[int(raw[0] in bars):len(raw) - int(raw[-1] in bars)].strip()
    if not re.fullmatch(r'[1-9]\d*(?:[,，]\d{3})*(?:\.\d+)?|0(?:\.\d+)?', clean):
        return None
    value, fmt = parse_value(clean)
    return (value, fmt) if isinstance(value, (float, int)) else None


def _close_scan_markers(rectangles, fields):
    """Keep an OCR closing bracket on a divider with the adjacent footnote."""
    left_cells = {(right, top, bottom): idx for idx, (_, top, right, bottom) in enumerate(rectangles)}
    for idx, (x, top, _, bottom) in enumerate(rectangles):
        left = left_cells.get((x, top, bottom))
        if left is None or not fields[left] or not fields[idx]:
            continue
        mark = min(fields[idx], key=lambda s: s['bbox'][0])
        if (mark['text'].strip() != ']' or mark.get('alpha') != 0
                or abs(sum(mark['bbox'][::2]) / 2 - x) > EPSILON):
            continue
        prior = sorted(fields[left], key=lambda s: s['bbox'][0])
        if not re.fullmatch(r'\[\*?\d{1,3}', ''.join(s['text'].strip() for s in prior)):
            continue
        last = prior[-1]['bbox']
        if (abs(last[2] - mark['bbox'][0]) <= EPSILON
                and abs(sum(mark['bbox'][1::2]) - sum(last[1::2])) <= (last[3]-last[1])*.5):
            fields[idx].remove(mark)
            fields[left].append(mark)


def _restore_decimal_tail(rectangles, fields):
    """Return a stranded fractional digit only if both amount columns confirm the split."""
    amounts = re.compile(r'-?(?:0|[1-9]\d{0,2}(?:,\d{3})*)\.\d{2}')
    left_cells = {(right, top, bottom): i for i, (_, top, right, bottom) in enumerate(rectangles)}
    rows = {}
    support = Counter()
    for i, (x, top, right, bottom) in enumerate(rectangles):
        spans = fields[i]
        if not spans or any(s.get('alpha') != 0 for s in spans):
            continue
        text = ''.join(s['text'].strip() for s in sorted(spans, key=lambda s: s['bbox'][0]))
        rows[i] = text
        if amounts.fullmatch(text):
            support[x, right] += 1
    for i, text in rows.items():
        x, top, right, bottom = rectangles[i]
        prev = left_cells.get((x, top, bottom))
        if (prev not in rows or support[x, right] < 3 or support[rectangles[prev][0], x] < 3
                or len(text) < 2 or not text[0].isdigit() or amounts.fullmatch(text)
                or not amounts.fullmatch(text[1:]) or not amounts.fullmatch(rows[prev] + text[0])):
            continue
        mark = min(fields[i], key=lambda s: s['bbox'][0])
        last = max(fields[prev], key=lambda s: s['bbox'][2])
        a, b = mark['bbox'], last['bbox']
        if (mark['text'] == text[0] and (a[0] + a[2]) / 2 - x <= (a[2] - a[0]) / 2
                and a[0] - b[2] <= (a[2] - a[0]) and abs(a[1] - b[1]) < (b[3] - b[1]) / 2):
            fields[i].remove(mark)
            fields[prev].append(mark)


def _scan_date_columns(cells):
    """Preserve slash order. Ambiguous day/month pairs need evidence in their own column."""
    from datetime import datetime
    columns = {}
    for i, cell in enumerate(cells):
        if cell.col_span == 1 and isinstance(cell.value, datetime):
            match = re.fullmatch(r'(\d\d)/(\d\d)/(\d{4})', cell.text.strip())
            if match:
                columns.setdefault(cell.col, []).append((i, *map(int, match.groups())))
    for dates in columns.values():
        first = sum(a > 12 for _, a, _, _ in dates)
        second = sum(b > 12 for _, _, b, _ in dates)
        for i, a, b, year in dates:
            cell = cells[i]
            if first >= 2 and second == 0:
                cells[i] = replace(cell, value=datetime(year, b, a), number_format='dd/mm/yyyy')
            elif second >= 2 and first == 0:
                cells[i] = replace(cell, value=datetime(year, a, b), number_format='mm/dd/yyyy')
            else:
                cells[i] = replace(cell, value=cell.text, number_format=None)


def table_models(page_no, detected_tables, strategy, spans, lines, fills, warnings=None):
    """Build the shared table models from measured cell rectangles and PDF glyphs."""
    result_models = []
    lines = [*lines, *_painted_rules(fills)]
    spans, excluded = _filter_watermarks(spans)
    if warnings is not None and excluded:
        warnings.append(f"第 {page_no} 页已忽略 {excluded} 段重复、浅色、倾斜的大字疑似水印，请核对原文。")
    for table in detected_tables:
        col_bounds, row_bounds = _build_grid(table.cells, table.bbox)
        if len(col_bounds) < 2 or len(row_bounds) < 2:
            continue

        # 收集有效 cell_rect，并去重（避免重复单元格）
        raw_cell_rects = []
        seen_rects = set()
        for c_rect in table.cells:
            if c_rect is None:
                continue
            r_key = (round(c_rect[0], 1), round(c_rect[1], 1), round(c_rect[2], 1), round(c_rect[3], 1))
            if r_key not in seen_rects:
                seen_rects.add(r_key)
                raw_cell_rects.append(c_rect)

        # 如果没有识别出有效 cell 矩形，按网格逐格生成
        if not raw_cell_rects:
            for r_idx in range(len(row_bounds) - 1):
                for c_idx in range(len(col_bounds) - 1):
                    raw_cell_rects.append(
                        (col_bounds[c_idx], row_bounds[r_idx], col_bounds[c_idx + 1], row_bounds[r_idx + 1])
                    )

        detected_by = strategy
        measured_dividers = set(col_bounds[1:-1])
        if strategy == 'raster_grid' and 4 <= len(col_bounds) <= 65 and len(spans) <= 8000:
            refined = _record_bands(raw_cell_rects, col_bounds, row_bounds, spans)
            if refined:
                raw_cell_rects = refined
                detected_by = 'record_bands'
                col_bounds, row_bounds = _build_grid(raw_cell_rects, table.bbox)
                if warnings is not None:
                    warning = f'第 {page_no} 页部分行分隔线缺失，已按重复字段对齐恢复记录，请核对。'
                    if warning not in warnings:
                        warnings.append(warning)
        col_widths = [b - a for a, b in zip(col_bounds, col_bounds[1:])]
        row_heights = [b - a for a, b in zip(row_bounds, row_bounds[1:])]

        # 先将 spans 归属到各个单元格 bbox
        cell_spans_map: dict[int, list[dict]] = {idx: [] for idx in range(len(raw_cell_rects))}
        for span in spans:
            fragments: dict[int, list[dict]] = {}
            # PDF 的一个 span 可能横跨多列，不能整段按中心点塞进一格。
            chars = span.get('chars') or [{'c': span.get('text', ''), 'bbox': span['bbox']}]
            for char in chars:
                x0, y0, x1, y1 = char['bbox']
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                for idx, (cx0, cy0, cx1, cy1) in enumerate(raw_cell_rects):
                    if cx0 <= cx < cx1 and cy0 <= cy < cy1:
                        fragments.setdefault(idx, []).append(char)
                        break
            for idx, chars in fragments.items():
                text = ''.join(char['c'] for char in chars)
                if not text.strip():
                    continue
                bbox = (min(c['bbox'][0] for c in chars), min(c['bbox'][1] for c in chars),
                        max(c['bbox'][2] for c in chars), max(c['bbox'][3] for c in chars))
                cell_spans_map[idx].append(dict(span, text=text, bbox=bbox, chars=chars))

        if detected_by == 'measured_grid':
            _close_scan_markers(raw_cell_rects, cell_spans_map)
        elif detected_by == 'raster_grid':
            _restore_decimal_tail(raw_cell_rects, cell_spans_map)
        cells: list[CellModel] = []
        rule_numbers = {}
        for idx, cell_rect in enumerate(raw_cell_rects):
            r, c, r_span, c_span = _detect_merges(cell_rect, col_bounds, row_bounds)
            c_spans = cell_spans_map[idx]

            # 排列单元格内多行文本
            text, text_bbox = _format_cell_text_and_bbox(c_spans)

            # 类型推断
            value, num_fmt = parse_value(text) if text else ("", None)
            is_numeric = isinstance(value, (int, float))
            if detected_by == 'record_bands' and c > 0 and c_span == 1 and not is_numeric:
                number = _number_between_rules(text, c_spans, cell_rect, measured_dividers)
                if number is not None:
                    rule_numbers[idx] = number

            # 样式推断
            style = build_cell_style(
                cell_bbox=cell_rect,
                text_bbox=text_bbox,
                spans=c_spans,
                lines=lines,
                fills=fills,
                is_numeric=is_numeric,
            )

            cells.append(
                CellModel(
                    row=r,
                    col=c,
                    row_span=r_span,
                    col_span=c_span,
                    text=text,
                    value=value,
                    number_format=num_fmt,
                    bbox=cell_rect,
                    style=style,
                    confidence=1.0,
                )
            )

        _parse_column_spaced_numbers(cells, len(col_bounds) - 1)
        if detected_by == 'measured_grid':
            _scan_date_columns(cells)
        if rule_numbers:
            support = Counter(c.col for c in cells if c.col_span == 1 and isinstance(c.value, (float, int)))
            for idx, (value, fmt) in rule_numbers.items():
                cell = cells[idx]
                if support[cell.col] >= 3:
                    # Keep cell.text verbatim for the source coverage check and Word export.
                    cells[idx] = replace(cell, value=value, number_format=fmt,
                                         style=replace(cell.style, horizontal='right'))

        strategy_base = 0.95
        if strategy == "lines_strict":
            strategy_base = 0.98
        elif strategy == "text":
            strategy_base = 0.85

        expected_cells = max(1, (len(row_bounds) - 1) * (len(col_bounds) - 1))
        fill_ratio = min(1.0, len(cells) / expected_cells)
        tbl_confidence = round(strategy_base * (0.5 + 0.5 * fill_ratio), 2)

        result_models.append(
            TableModel(
                page_no=page_no,
                bbox=tuple(table.bbox),
                cells=cells,
                row_count=len(row_bounds) - 1,
                col_count=len(col_bounds) - 1,
                row_heights=row_heights,
                col_widths=col_widths,
                confidence=tbl_confidence,
                detection_strategy=detected_by,
            )
        )

    return result_models


def _subcolumn_cuts(x_left, x_right, data_rows, col_idx):
    """Detect unruled internal numeric sub-columns inside a wide measured column (e.g. Arrivals | NRT)."""
    if x_right - x_left < 65 or len(data_rows) < 4:
        return [x_left, x_right]
    # Collect spans per row that belong to this column and group into horizontal tokens
    row_tokens = []
    for col_fields in data_rows:
        fields = col_fields[col_idx]
        if not fields:
            continue
        fields = sorted(fields, key=lambda f: f['bbox'][0])
        h = median(max(1.0, f['bbox'][3] - f['bbox'][1]) for f in fields)
        tokens = [[fields[0]]]
        for f in fields[1:]:
            gap = f['bbox'][0] - tokens[-1][-1]['bbox'][2]
            prev_t = tokens[-1][-1]['text'].strip()
            cur_t = f['text'].strip()
            # Keep space-separated thousands (e.g. '6 440') together while splitting distinct columns.
            same_num_group = (prev_t[-1:].isdigit() and cur_t[:1].isdigit()
                              and len(cur_t) <= 3 and gap <= max(5.0, h * .85))
            # Split cleanly before an opening '(' of a parenthesized percentage column (e.g. '970' | '(+35.7)').
            starts_paren = cur_t.startswith(('(', '（')) and prev_t[-1:].isdigit()
            if (gap <= max(2.2, h * .42) or same_num_group) and not starts_paren:
                tokens[-1].append(f)
            else:
                tokens.append([f])
        boxes = [(min(f['bbox'][0] for f in tok), max(f['bbox'][2] for f in tok),
                  _row_text(tok)) for tok in tokens]
        if len(boxes) >= 2:
            row_tokens.append(boxes)
    if len(row_tokens) < max(4, len(data_rows) * .45):
        return [x_left, x_right]
    # Project horizontal occupancy across all multi-token rows to find clean shared vertical gutters
    intervals = sorted((bx0, bx1) for boxes in row_tokens for bx0, bx1, _ in boxes)
    merged = []
    for a, b in intervals:
        if not merged or a - merged[-1][1] > 2.5:
            merged.append([a, b])
        else:
            merged[-1][1] = max(merged[-1][1], b)
    if not 2 <= len(merged) <= 6:
        return [x_left, x_right]
    cuts = [(a[1] + b[0]) / 2 for a, b in zip(merged, merged[1:])]
    # Verify tokens sit cleanly on one side of the cuts and at least 2 sub-cols contain numbers
    sub_num = Counter()
    cross_count = 0
    for boxes in row_tokens:
        for bx0, bx1, txt in boxes:
            if any(bx0 < cut - EPSILON and bx1 > cut + EPSILON for cut in cuts):
                cross_count += 1
                continue
            sub_idx = bisect_right(cuts, (bx0 + bx1) / 2)
            if _is_table_numeric_text(txt):
                sub_num[sub_idx] += 1
    if cross_count > max(1, len(row_tokens) * .1):
        return [x_left, x_right]
    if sum(1 for cnt in sub_num.values() if cnt >= max(3, len(row_tokens) * .35)) < 2:
        return [x_left, x_right]
    return [x_left, *cuts, x_right]


def _record_rows(fields, divider):
    """Match the stub to value baselines without letting a wrapped label split the amounts."""
    from app.pdf2excel.analyzer import text_rows

    left, right = [], []
    for field in fields:
        (left if sum(field['bbox'][::2]) / 2 < divider else right).append(field)
    labels = text_rows(left)
    values = text_rows(right)
    if not labels or len(values) < 3 or len(values) > 250:
        return text_rows(fields)

    def center(row):
        return median(sum(s['bbox'][1::2]) / 2 for s in row)

    def script(row):
        text = ''.join(s['text'] for s in row)
        if re.search(r'[A-Za-z]{2,}', text):
            return 'latin'
        return 'han' if re.search(r'[一-鿿]', text) else ''

    h = median(max(1., s['bbox'][3] - s['bbox'][1]) for s in fields)
    ys = [center(row) for row in values]
    ly = [center(row) for row in labels]
    candidates = [[] for _ in values]
    for i, y in enumerate(ly):
        j = bisect_right(ys, y)
        nearest = min(range(max(0, j - 1), min(len(ys), j + 1)), key=lambda r: abs(ys[r] - y))
        if abs(ys[nearest] - y) <= h * 1.2:
            candidates[nearest].append(i)

    # Repeated bilingual names may have the numbers aligned with the translation.
    # Require the same pattern across records before joining lines on one side.
    scripts = [script(row) for row in labels]

    def translation(i):
        return (i > 0 and scripts[i - 1:i + 1] == ['han', 'latin']
                and ly[i] - ly[i - 1] <= h * .97
                and abs(labels[i][0]['bbox'][0] - labels[i - 1][0]['bbox'][0]) <= h * .75)

    bilingual = sum(any(translation(i) and abs(ly[i] - y) <= h * .35 for i in indices)
                    for y, indices in zip(ys, candidates)) >= 3
    used = set()
    for row, y, indices in zip(values, ys, candidates):
        if not indices:
            continue
        i = min(indices, key=lambda k: abs(ly[k] - y))
        first = last = i
        if bilingual and translation(i) and abs(ly[i] - y) <= h * .35:
            first -= 1
            if (first > 0 and scripts[first - 1] == 'han' and ly[first] - ly[first - 1] <= h * .95
                    and abs(labels[first - 1][0]['bbox'][0] - labels[first][0]['bbox'][0]) <= h * .4
                    and first - 1 not in used):
                first -= 1
            if i + 1 in indices and scripts[i + 1] == 'latin' and ly[i + 1] - ly[i] <= h * .95:
                last += 1
        elif (len(indices) in (2, 3) and ly[indices[0]] < y < ly[indices[-1]]
              and not any(_is_table_numeric_text(_row_text(labels[k])) for k in indices)
              and abs((ly[indices[0]] + ly[indices[-1]]) / 2 - y) <= h * .24
              and all(.48 * h <= ly[b] - ly[a] <= 2 * h for a, b in zip(indices, indices[1:]))
              and (len(indices) == 2 or (abs(ly[i] - y) <= h * .24 and
                   all(labels[k][-1]['bbox'][2] >= divider - h for k in indices[:-1])))):
            first, last = indices[0], indices[-1]
        elif abs(ly[i] - y) > h * .55:
            continue
        if any(k in used for k in range(first, last + 1)):
            continue
        for k in range(first, last + 1):
            used.add(k)
            row.extend(labels[k])
        row.sort(key=lambda f: f['bbox'][0])
    return sorted(values + [row for k, row in enumerate(labels) if k not in used], key=center)


def _record_bands(rectangles, xs, ys, spans):
    """Recover stacked records inside a measured grid, leaving the original header intact."""
    # Build candidate body bands: first exact adjacent horizontal bands, then full-body
    # bands down to ys[-1] when spurious internal short rules created partial vertical splits.
    candidates = list(zip(ys[1:], ys[2:]))
    for y_start in ys[1:-1]:
        if (y_start, ys[-1]) not in candidates and ys[-1] - y_start >= 64:
            candidates.append((y_start, ys[-1]))

    updated = list(rectangles)
    changed = False
    consumed_ranges: list[tuple[float, float]] = []
    for top, bottom in candidates:
        if bottom - top < 32:
            continue
        if any(not (bottom <= ct + EPSILON or top >= cb - EPSILON) for ct, cb in consumed_ranges):
            continue
        band = [r for r in updated if r[1] < bottom - EPSILON and r[3] > top + EPSILON]
        if not band:
            continue
        # Never cut a vertical merge that crosses ABOVE `top` or BELOW `bottom`.
        if any(r[1] < top - EPSILON or r[3] > bottom + EPSILON for r in band):
            continue
        # For adjacent bands, keep exact edge alignment (so partial sub-rules don't split half a band);
        # for full-body bands (bottom == ys[-1]), ONLY merge across spurious partial internal rules
        # when the band actually contains giant unruled multi-record cells (never overwrite a complete ruled lattice!).
        is_full_body = bottom >= ys[-1] - EPSILON and any(
            abs(r[1] - top) > EPSILON or abs(r[3] - bottom) > EPSILON for r in band
        )
        if bottom < ys[-1] - EPSILON and any(abs(r[1] - top) > EPSILON or abs(r[3] - bottom) > EPSILON for r in band):
            continue
        if is_full_body:
            max_cell_h = max(r[3] - r[1] for r in band)
            if max_cell_h < max(80.0, (bottom - top) * .35):
                continue
        selected = [s for s in spans if xs[0] <= sum(s['bbox'][::2]) / 2 < xs[-1]
                    and top <= sum(s['bbox'][1::2]) / 2 < bottom]
        if not selected or any(s.get('alpha', 255) or s.get('dir', (1, 0))[0] < .98 for s in selected):
            continue
        rows = _record_rows(selected, xs[1])
        if not 3 <= len(rows) <= 250 or len(rows) * (len(xs) - 1) > 5000:
            continue
        if is_full_body:
            existing_row_bands = len({round(r[1], 1) for r in band})
            if len(rows) < existing_row_bands * 2:
                continue
        centers = [median(sum(s['bbox'][1::2]) / 2 for s in row) for row in rows]
        steps = [b - a for a, b in zip(centers, centers[1:])]
        pitch = median(steps)
        if pitch <= EPSILON * 2:
            continue

        # Assign fields to measured columns for every row and verify no cross-divider straddling.
        parsed_rows = []
        straddle_rows = 0
        for row in rows:
            columns = [[] for _ in xs[1:]]
            for field in row:
                # Ignore 1-char OCR vertical-rule noise ('|', '丨') sitting right on a column divider.
                cx = sum(field['bbox'][::2]) / 2
                if field['text'].strip() in ('|', '丨', '｜') and any(abs(cx - x) <= 3.0 for x in xs):
                    continue
                col = bisect_right(xs, cx) - 1
                col = max(0, min(len(columns) - 1, col))
                columns[col].append(field)
            pop = [c for c in columns if c]
            if any(a[-1]['bbox'][2] + EPSILON >= b[0]['bbox'][0] for a, b in zip(pop, pop[1:])):
                straddle_rows += 1
            parsed_rows.append(columns)
        if (len(rows) <= 4 and straddle_rows > 0) or straddle_rows > max(1, len(rows) * .08):
            continue

        # Only non-stub text fields can still continue below the value row.
        merged_indices = []
        row_h = median(max(1.0, s['bbox'][3] - s['bbox'][1]) for s in selected)
        i = 0
        while i < len(rows):
            cols_i = parsed_rows[i]
            pop_i = [idx for idx, c in enumerate(cols_i) if c]
            if (i + 1 < len(rows) and len(pop_i) >= 3):
                cols_n = parsed_rows[i + 1]
                pop_n = [idx for idx, c in enumerate(cols_n) if c]
                if len(pop_n) == 1 and pop_n[0] in pop_i:
                    c_wrap = pop_n[0]
                    if c_wrap != 0 and not _is_table_numeric_text(_row_text(cols_n[c_wrap])):
                        num_y = median(sum(f['bbox'][1::2]) / 2 for c_idx in pop_i if c_idx != c_wrap for f in cols_i[c_idx])
                        y_a = median(sum(f['bbox'][1::2]) / 2 for f in cols_i[c_wrap])
                        y_b = median(sum(f['bbox'][1::2]) / 2 for f in cols_n[c_wrap])
                        if ((abs((y_a + y_b) / 2 - num_y) <= row_h * .45 or abs(y_a - num_y) <= row_h * .45)
                                and 0 < (y_b - y_a) <= row_h * 1.6):
                            merged_indices.append((i, i + 1))
                            i += 2
                            continue
            merged_indices.append((i, i))
            i += 1

        # Build logical rows & centers after merging continuations
        logical_cols = []
        logical_centers = []
        for a_i, b_i in merged_indices:
            if a_i == b_i:
                logical_cols.append(parsed_rows[a_i])
                logical_centers.append(centers[a_i])
            else:
                comb = [[f for r_i in range(a_i, b_i + 1) for f in parsed_rows[r_i][c]] for c in range(len(xs) - 1)]
                logical_cols.append(comb)
                logical_centers.append((centers[a_i] + centers[b_i]) / 2)

        if len(logical_cols) < 3:
            continue

        # Small bands (3-4 rows): retain strict regularity & completeness to never split normal prose cells.
        if len(logical_cols) <= 4:
            lsteps = [b - a for a, b in zip(logical_centers, logical_centers[1:])]
            lpitch = median(lsteps)
            if (max(abs(d - lpitch) for d in lsteps) > lpitch * .25
                    or logical_centers[0] - top > lpitch or bottom - logical_centers[-1] > lpitch):
                continue
            if not all(all(cols) for cols in logical_cols):
                continue
            support = Counter()
            for cols in logical_cols:
                for c_idx, fields in enumerate(cols[1:], 1):
                    if _is_table_numeric_text(_row_text(fields)):
                        support[c_idx] += 1
            if sum(n >= len(logical_cols) * .8 for n in support.values()) < 2:
                continue
            band_xs = list(xs)
        else:
            # Multi-record statistical body band (>= 5 rows): allow group blank gaps, dashes, and col-0 headers.
            min_cols_data = min(len(xs) - 1, max(3, (len(xs) - 1) // 2 + 1))
            data_rows = [cols for cols in logical_cols if sum(1 for c in cols if c) >= min_cols_data]
            if len(data_rows) < 4:
                continue
            # Require at least 2 numeric value columns (including unruled sub-columns inside wide columns).
            band_xs = [xs[0]]
            for c_idx, (xl, xr) in enumerate(zip(xs, xs[1:])):
                if c_idx >= 1:
                    sub = _subcolumn_cuts(xl, xr, data_rows, c_idx)
                    band_xs.extend(sub[1:])
                else:
                    band_xs.append(xr)
            # Measure numeric support across band_xs on data_rows
            support = Counter()
            for cols in data_rows:
                all_f = [f for c in cols for f in c]
                sub_cols = [[] for _ in band_xs[1:]]
                for f in all_f:
                    sc = max(0, min(len(sub_cols) - 1, bisect_right(band_xs, sum(f['bbox'][::2]) / 2) - 1))
                    sub_cols[sc].append(f)
                for sc_idx, fields in enumerate(sub_cols[1:], 1):
                    if fields and _is_table_numeric_text(_row_text(fields)):
                        support[sc_idx] += 1
            if sum(n >= max(3, len(data_rows) * .5) for n in support.values()) < 2:
                continue

        # Compute clean horizontal split y-coordinates between logical rows
        row_bounds_y = []
        for a_i, b_i in merged_indices:
            f_all = [f for r_i in range(a_i, b_i + 1) for f in rows[r_i]]
            row_bounds_y.append((min(f['bbox'][1] for f in f_all), max(f['bbox'][3] for f in f_all)))
        splits = [top]
        for (a_top, a_bot), (b_top, b_bot) in zip(row_bounds_y, row_bounds_y[1:]):
            mid = (a_bot + b_top) / 2 if b_top >= a_bot else (a_top + a_bot + b_top + b_bot) / 4
            splits.append(max(splits[-1] + EPSILON, min(bottom - EPSILON, mid)))
        splits.append(bottom)
        updated = ([r for r in updated if r not in band]
                   + [(x, y, x1, y1) for y, y1 in zip(splits, splits[1:]) for x, x1 in zip(band_xs, band_xs[1:])])
        consumed_ranges.append((top, bottom))
        changed = True
    return updated if changed else None


def _build_grid(cells: list, table_bbox: tuple) -> tuple[list[float], list[float]]:
    """从单元格列表提取唯一的排序 X 和 Y 边界构成网格。"""
    xs, ys = [], []
    for cell in cells:
        if cell is not None and isinstance(cell, (list, tuple)) and len(cell) >= 4:
            xs.extend([cell[0], cell[2]])
            ys.extend([cell[1], cell[3]])

    if table_bbox and len(table_bbox) >= 4:
        xs.extend([table_bbox[0], table_bbox[2]])
        ys.extend([table_bbox[1], table_bbox[3]])

    def deduplicate(coords: list[float]) -> list[float]:
        sorted_coords = sorted(coords)
        if not sorted_coords:
            return []
        res = [sorted_coords[0]]
        for val in sorted_coords[1:]:
            if val - res[-1] > EPSILON:
                res.append(val)
        return res

    col_boundaries = deduplicate(xs)
    row_boundaries = deduplicate(ys)

    return col_boundaries, row_boundaries


def _editable_axis(sizes, spans):
    """Unify slightly staggered dividers only if no source cell band uses both."""
    edges = [0, *accumulate(sizes)]
    support = [set() for edge in edges]
    lengths = []
    for start, end, across, across_end in spans:
        lengths.append(edges[end] - edges[start])
        support[start].update(range(across, across_end))
        support[end].update(range(across, across_end))
    tolerance = min(8, median(lengths) * .15) if lengths else 0
    groups = [[0]]
    used = set()
    for index in range(1, len(edges) - 1):
        first = groups[-1][0]
        if first and edges[index] - edges[first] <= tolerance and used.isdisjoint(support[index]):
            groups[-1].append(index)
            used.update(support[index])
        else:
            groups.append([index])
            used = set(support[index])
    groups.append([len(edges) - 1])
    mapping = [group for group, indices in enumerate(groups) for _ in indices]
    cuts = [median(edges[i] for i in indices) for indices in groups]
    return mapping, [end - start for start, end in zip(cuts, cuts[1:])]


def editable_table_grid(table):
    if not any(cell.row_span > 1 or cell.col_span > 1 for cell in table.cells):
        return table
    xs, widths = _editable_axis(table.col_widths, (
        (c.col, c.col + c.col_span, c.row, c.row + c.row_span) for c in table.cells))
    ys, heights = _editable_axis(table.row_heights, (
        (c.row, c.row + c.row_span, c.col, c.col + c.col_span) for c in table.cells))
    if len(widths) == table.col_count and len(heights) == table.row_count:
        return table
    cells = [replace(c, row=ys[c.row], col=xs[c.col], row_span=ys[c.row + c.row_span] - ys[c.row],
                     col_span=xs[c.col + c.col_span] - xs[c.col]) for c in table.cells]
    return replace(table, cells=cells, col_count=len(widths), row_count=len(heights),
                   col_widths=widths, row_heights=heights)


def _detect_merges(
    cell_rect: tuple, col_bounds: list[float], row_bounds: list[float]
) -> tuple[int, int, int, int]:
    """根据单元格和网格边界，确定 (row, col, row_span, col_span)。"""
    x0, y0, x1, y1 = cell_rect

    def find_index(bounds: list[float], val: float) -> int:
        for i, b in enumerate(bounds):
            if abs(b - val) <= EPSILON:
                return i
        return min(range(len(bounds)), key=lambda i: abs(bounds[i] - val))

    c = find_index(col_bounds, x0)
    c_end = find_index(col_bounds, x1)

    r = find_index(row_bounds, y0)
    r_end = find_index(row_bounds, y1)

    return (r, c, max(1, r_end - r), max(1, c_end - c))


def _row_text(row: list[dict]) -> str:
    # OCR glyphs may be separate spans even inside one amount or word.
    if not all(span.get('alpha', 255) == 0 and span.get('chars') and span.get('dir', (1, 0))[0] > .9
               for span in row):
        return ' '.join(span['text'] for span in row)
    parts = []
    previous = None
    for span in row:
        for glyph in span['chars']:
            text = glyph['c']
            if text.isspace():
                if not glyph.get('synthetic'):
                    parts.append(text)
                    previous = None
                continue
            box = glyph['bbox']
            if previous is not None:
                advance = min(previous[2] - previous[0], box[2] - box[0])
                if box[0] - previous[2] > advance / 2:
                    parts.append(' ')
            parts.append(text)
            previous = box
    return ''.join(parts)


def _format_cell_text_and_bbox(spans: list[dict]) -> tuple[str, tuple[float, float, float, float] | None]:
    """按 Y 坐标分组合并同一行文本，并计算总的 text_bbox。"""
    if not spans:
        return "", None

    from app.pdf2excel.analyzer import text_rows

    min_x = min(s["bbox"][0] for s in spans)
    min_y = min(s["bbox"][1] for s in spans)
    max_x = max(s["bbox"][2] for s in spans)
    max_y = max(s["bbox"][3] for s in spans)
    text_bbox = (min_x, min_y, max_x, max_y)

    lines = [_row_text(row) for row in text_rows(spans)]

    return "\n".join(lines).strip(), text_bbox


def _filter_watermarks(spans: list[dict]) -> tuple[list[dict], int]:
    """保守排除重复、浅色、倾斜且明显大于正文的文字，保留普通灰字及竖排表头。"""
    sizes = [s.get('size', 0) for s in spans
             if s.get('text', '').strip() and abs(s.get('dir', (1, 0))[1]) < .1]
    if not sizes:
        return spans, 0
    body_size = median(sizes)
    repeats = Counter(s.get('text', '').strip() for s in spans)
    kept = []
    for span in spans:
        dx, dy = span.get('dir', (1, 0))
        color = span.get('color', 0)
        pale = min((color >> 16) & 255, (color >> 8) & 255, color & 255) >= 160
        watermark = (abs(dx) > .15 and abs(dy) > .15
                     and span.get('size', 0) >= body_size * 1.8
                     and (pale or span.get('alpha', 255) < 100)
                     and repeats[span.get('text', '').strip()] >= 2)
        if not watermark:
            kept.append(span)
    return kept, len(spans) - len(kept)
