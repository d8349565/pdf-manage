from __future__ import annotations

import pymupdf
from collections import Counter
from dataclasses import replace
from itertools import accumulate
from statistics import median
from app.pdf2excel.models import CellModel, CellStyle, TableModel
from app.pdf2excel.type_parser import parse_value
from app.pdf2excel.style_parser import build_cell_style

EPSILON = 1.5  # PDF 点数容差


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
    has_images = bool(page.get_images())
    hidden = any(span.get('alpha', 255) == 0 for span in spans)
    is_scan = has_images and (hidden or any(
        (pymupdf.Rect(image['bbox']) & page.rect).get_area() >= page.rect.get_area() * .65
        for image in page.get_image_info()))
    # Curved artwork (for example a seal crossing a cell) is not a table
    # boundary. Supply only measured straight rules to the native grid finder.
    measured=[((line['bbox'][0],line['bbox'][1]),(line['bbox'][2],line['bbox'][3]))
              for line in lines if min(abs(line['bbox'][2]-line['bbox'][0]),abs(line['bbox'][3]-line['bbox'][1]))<=EPSILON]

    perspective_meta = None
    # Use measured rules even when an optional layout model misses a scan.
    for name, strategy in strategies:
        if name == 'text' and is_scan:
            from app.pdf2excel.raster_grid import raster_grid_lines
            from app.pdf2excel.perspective import cells_from_raster_lines, detect_perspective_table, transform_spans
            raster_lines = raster_grid_lines(page, incomplete=incomplete_grids, horizontal_support=horizontal_rules)
            if raster_lines:
                detected = page.find_tables(use_layout=False, vertical_strategy='lines_strict', horizontal_strategy='lines_strict',
                                            add_lines=raster_lines)
                best_tables = [table for table in detected.tables if table.row_count >= 2 and table.col_count >= 2]
                if not best_tables and not spans:
                    direct = cells_from_raster_lines(raster_lines)
                    if direct is not None:
                        best_tables = [direct]
                if best_tables:
                    best_strategy_name = 'raster_grid'
                    lines = [*lines, *[{'bbox': (*start, *end), 'width': .6, 'color': '#606060'}
                                     for start, end in raster_lines]]
                    break
            persp_diag = {}
            persp = detect_perspective_table(page, diagnostics=persp_diag)
            if persp is not None:
                best_tables = [persp]
                best_strategy_name = 'rectified_raster_grid'
                perspective_meta = persp
                spans = transform_spans(spans, persp.forward_coeffs)
                lines = [*lines, *[{'bbox': (*start, *end), 'width': .6, 'color': '#606060'}
                                 for start, end in persp.lines]]
                incomplete_grids.clear()
                break
            if persp_diag.get('extreme_skew') and warnings is not None:
                msg = f"第 {page.number + 1} 页表格倾斜角度过大（超过 ±18°），建议先使用「扫描纠偏」或手动旋转后再转 Excel。"
                if msg not in warnings:
                    warnings.append(msg)
            skewed_rules = persp_diag.get('skewed_rules')
            if skewed_rules is not None and spans:
                from app.pdf2excel.alignment_grid import alignment_grid_lines
                deskewed_spans = transform_spans(spans, skewed_rules.forward_coeffs)
                aligned_lines, header_fills = alignment_grid_lines(
                    page, deskewed_spans, scan_columns=True, horizontal_rules=skewed_rules.horizontal_rules
                )
                if aligned_lines:
                    detected = page.find_tables(use_layout=False, paths=[], vertical_strategy='lines_strict',
                                                horizontal_strategy='lines_strict', add_lines=aligned_lines)
                    best_tables = [table for table in detected.tables if table.row_count >= 2 and table.col_count >= 2]
                    if best_tables:
                        best_strategy_name = 'alignment_grid'
                        spans = deskewed_spans
                        perspective_meta = type('_M', (), {'source_quad': None, 'forward_coeffs': skewed_rules.forward_coeffs})()
                        fills = [*fills, *header_fills]
                        lines = [*lines, *[{'bbox': (*start, *end), 'width': .5, 'color': '#808080'} for start, end in aligned_lines]]
                        if warnings is not None:
                            warnings.append(f'第 {page.number + 1} 页倾斜三线表/弱边框表格已自动纠偏并按文字对齐推断，请核对行列。')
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

    # An incomplete scan can have a closed outer frame but only a few inner rules.
    # Refine that frame only when the text grid respects the measured dividers.
    if best_tables and best_strategy_name!='alignment_grid' and has_images and hidden:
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
                    best_tables=[table for table in best_tables if table not in contained]+[candidate]
                    fills=[*fills,*header_fills]
                    lines=[*lines,*[{'bbox':(*start,*end),'width':.5,'color':'#808080'} for start,end in aligned_lines]]
                    if warnings is not None:
                        warning=f'第 {page.number+1} 页局部线框已结合文字对齐位置补全，请核对行列。'
                        if warning not in warnings:warnings.append(warning)

    page_no = page.number + 1  # 1-based 人类可读页码
    result_models = table_models(page_no, best_tables, best_strategy_name, spans, lines, fills, warnings)
    if perspective_meta is not None:
        for model in result_models:
            model.source_quad = perspective_meta.source_quad
            model.forward_homography = perspective_meta.forward_coeffs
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

        # 计算每行行高与每列列宽 (PDF points)
        col_widths = [col_bounds[i + 1] - col_bounds[i] for i in range(len(col_bounds) - 1)]
        row_heights = [row_bounds[i + 1] - row_bounds[i] for i in range(len(row_bounds) - 1)]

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
            if len(fragments) > 1:
                # Re-attach tiny border-overhang slivers of a single continuous non-spaced phrase
                # (common when OCR boxes slightly overhang a vertical grid line into an adjacent column).
                ordered = sorted(
                    fragments.items(),
                    key=lambda item: min(c['bbox'][0] for c in item[1]),
                )
                merged_frags: list[tuple[int, list[dict]]] = [ordered[0]]
                for cur_idx, cur_chars in ordered[1:]:
                    prev_idx, prev_chars = merged_frags[-1]
                    pr = raw_cell_rects[prev_idx]
                    cr = raw_cell_rects[cur_idx]
                    v_overlap = min(pr[3], cr[3]) - max(pr[1], cr[1])
                    min_h = max(1.0, min(pr[3] - pr[1], cr[3] - cr[1]))
                    same_row = v_overlap >= min_h * 0.5
                    last_c = prev_chars[-1]
                    first_c = cur_chars[0]
                    no_space = bool(last_c['c'].strip()) and bool(first_c['c'].strip())
                    char_ws = [max(1.0, c['bbox'][2] - c['bbox'][0]) for c in prev_chars + cur_chars if c['c'].strip()]
                    med_cw = sorted(char_ws)[len(char_ws) // 2] if char_ws else 8.0
                    gap = first_c['bbox'][0] - last_c['bbox'][2]
                    tight_glyphs = gap <= med_cw * 0.35
                    n_prev = sum(1 for c in prev_chars if c['c'].strip())
                    n_cur = sum(1 for c in cur_chars if c['c'].strip())
                    n_tot = max(1, n_prev + n_cur)
                    sliver_left = (n_prev <= 3 and n_cur / n_tot >= 0.70) or (n_prev <= 2 and n_cur >= n_prev * 2)
                    sliver_right = (n_cur <= 3 and n_prev / n_tot >= 0.70) or (n_cur <= 2 and n_prev >= n_cur * 2)
                    # Geometric check: a genuine overhang means the vertical cell boundary
                    # actually cuts through a glyph at the split. If both neighbouring glyphs
                    # sit wholly on their own side of the boundary (the border lies in the gap
                    # between them), they are independent values of two separate cells.
                    left_rect, right_rect = (pr, cr) if pr[0] <= cr[0] else (cr, pr)
                    boundary = left_rect[2] if abs(left_rect[2] - right_rect[0]) <= 2.0 else (left_rect[2] + right_rect[0]) / 2.0
                    border_cuts_glyph = (
                        last_c['bbox'][0] < boundary < last_c['bbox'][2]
                        or first_c['bbox'][0] < boundary < first_c['bbox'][2]
                    )
                    adjacent_cols = right_rect[0] >= left_rect[2] - 2.0 and right_rect[0] > left_rect[0]
                    if (same_row and no_space and tight_glyphs and adjacent_cols and border_cuts_glyph
                            and (sliver_left or sliver_right)):
                        target_idx = cur_idx if n_cur >= n_prev else prev_idx
                        merged_frags[-1] = (target_idx, prev_chars + cur_chars)
                    else:
                        merged_frags.append((cur_idx, cur_chars))
                fragments = {}
                for f_idx, f_chars in merged_frags:
                    fragments.setdefault(f_idx, []).extend(f_chars)

            for idx, chars in fragments.items():
                text = ''.join(char['c'] for char in chars)
                if not text.strip():
                    continue
                bbox = (min(c['bbox'][0] for c in chars), min(c['bbox'][1] for c in chars),
                        max(c['bbox'][2] for c in chars), max(c['bbox'][3] for c in chars))
                cell_spans_map[idx].append(dict(span, text=text, bbox=bbox, chars=chars))

        cells: list[CellModel] = []
        for idx, cell_rect in enumerate(raw_cell_rects):
            r, c, r_span, c_span = _detect_merges(cell_rect, col_bounds, row_bounds)
            c_spans = cell_spans_map[idx]

            # 排列单元格内多行文本
            text, text_bbox = _format_cell_text_and_bbox(c_spans)

            # 类型推断
            value, num_fmt = parse_value(text) if text else ("", None)
            is_numeric = isinstance(value, (int, float))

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
                detection_strategy=strategy,
            )
        )

    return result_models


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
