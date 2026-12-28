"""Size editable scan cells and distinguish source pages from free-standing tables."""
from copy import copy
from functools import lru_cache
from math import ceil
import re
from unicodedata import east_asian_width

from openpyxl.utils import get_column_letter

from app.output import check_cancel
from app.pdf2excel.table_structure import table_structure


@lru_cache(maxsize=24)
def _font(size, bold):
    from PIL import ImageFont
    try:
        # All editable cells are emitted in Microsoft YaHei. Measure in quarter points.
        return ImageFont.truetype('msyhbd.ttc' if bold else 'msyh.ttc', round(size * 4))
    except OSError:
        return None


@lru_cache(maxsize=4096)
def _advance(char, size, bold):
    font = _font(size, bold)
    if font:
        return font.getlength(char) / 4
    return size * (1 if east_asian_width(char) in 'WF' else .62) * (1.06 if bold else 1)


def _lines(cell, width):
    """Count explicit breaks and soft wraps, keeping Latin words together."""
    size = cell.font.sz or 11
    usable = max(1, (width - 4) * .95)
    count = 0
    for line in str(cell.value).split('\n'):
        count += 1
        used = 0
        for token in re.findall(r"[a-zA-Z0-9_.,'%-]+|.", line):
            advances = [_advance(c, size, cell.font.b) for c in token]
            total = sum(advances)
            if used and used + total > usable and not token.isspace():
                count += 1
                used = 0
            for step in advances:
                if used and used + step > usable and not token.isspace():
                    count += 1
                    used = 0
                used += step
    return count


def _height(cell, lines):
    return min(409, ceil(lines * (cell.font.sz or 11) * 1.4 + 2.5))


def _fit_text(ws, row, width):
    # Work right-to-left. A right-aligned unit can use blank cells to its
    # left; reserve those before extending a title from the other direction.
    end = ws.max_column
    for cell in reversed(ws[row]):
        col = cell.column
        if cell.value is None:
            if cell.has_style and cell.alignment.horizontal != 'centerContinuous':
                end = col - 1
            continue
        if cell.data_type != 's':
            end = col - 1
            continue
        last = end
        end = col - 1
        if cell.alignment.horizontal == 'right':
            last = col
            while end and _lines(cell, width(end + 1, col)) > 1:
                blank = ws.cell(row, end)
                if blank.value is not None or blank.has_style:
                    break
                end -= 1
            if _lines(cell, width(end + 1, col)) == 1:
                continue
        lines = _lines(cell, width(col, last))
        if lines == 1:
            continue
        if last > col:
            ws.merge_cells(start_row=row, end_row=row, start_column=col, end_column=last)
        alignment = copy(cell.alignment)
        if alignment.horizontal == 'centerContinuous':
            alignment.horizontal = 'center'
        alignment.wrap_text = True
        cell.alignment = alignment
        dim = ws.row_dimensions[row]
        dim.height = max(dim.height or 0, _height(cell, lines))


def _printable_area(ws, size):
    # Print limits are in points; the workbook stores margins in inches.
    sheets = {'9': (595.28, 841.89), '8': (841.89, 1190.55), '11': (419.53, 595.28),
              '1': (612, 792), '5': (612, 1008)}
    setup = ws.page_setup
    if not setup.paperSize:
        short, long = sorted(size)
        for code, (w, h) in sheets.items():
            if abs(short - w) <= 4 and abs(long - h) <= 4:
                setup.paperSize = code
                break
    if not setup.orientation:
        setup.orientation = 'landscape' if size[0] > size[1] else 'portrait'
    w, h = sheets.get(str(setup.paperSize), sorted(size))
    if setup.orientation == 'landscape':
        w, h = h, w
    margins = ws.page_margins
    available = w - 72 * (margins.left + margins.right)
    return available, h - 72 * (margins.top + margins.bottom) - 16


def _paper(ws, size, sheet_width):
    available, printable = _printable_area(ws, size)
    setup = ws.page_setup
    if sheet_width > available and not setup.fitToWidth:
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        setup.fitToWidth, setup.fitToHeight = 1, 0
    scale = min(1, available / max(sheet_width, 1)) if setup.fitToWidth == 1 else 1
    return printable / max(.1, scale)


def fit_scan_page(ws, size):
    """One scanned source page owns this entire worksheet, including its notes."""
    from openpyxl.worksheet.page import PageMargins
    ws.page_margins = PageMargins(left=.25, right=.25, top=.25, bottom=.25,
                                  header=.1, footer=.1)
    _printable_area(ws, size)
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.scale = None
    ws.page_setup.fitToWidth = ws.page_setup.fitToHeight = 1
    ws.print_options.horizontalCentered = True


def _place_ruled_table(ws, size, tables, height):
    """Fit the measured scan frame, leaving titles and notes in the same print area."""
    if len(tables) != 1 or ws._images or not ws.page_setup.paperSize:
        return
    first, table = tables[0]
    if (table.detection_strategy != 'raster_grid' or table.col_count != ws.max_column
            or table.row_count < 3 or table.col_count < 2):
        return
    x0, y0, x1, y1 = table.bbox
    w, h = size
    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h
            and x1 - x0 >= .42 * w and y1 - y0 >= .1 * h):
        return
    columns = [ws.column_dimensions[get_column_letter(i)] for i in range(1, table.col_count + 1)]
    last = first + table.row_count
    # In the Office PDF renderer the row advance is slightly smaller than
    # the stored height. Keep the correction separate from the text minima.
    def printed(start, stop):
        return .97 * sum(height(i) for i in range(start, stop))

    header = printed(1, first)
    grid = printed(first, last)
    tail = printed(last, ws.max_row + 1)
    # Excel rounds each grid track and row to printer pixels. Fit-to-page only
    # shrinks, so grow the shorter axis before applying the original margins.
    sheet_width = sum(c.width for c in columns) * 5.5
    target_width, target_height = x1 - x0, y1 - y0
    ratio = max(1, sheet_width / target_width, grid / target_height,
                (grid + tail) / max(1, h - y0 - 18))
    if not sheet_width or not grid:
        return
    ratio = min(ratio, 1.35)
    widen = target_width * ratio / sheet_width
    stretch = target_height * ratio / grid
    if (widen > 1.5 or stretch > 1.5 or any(c.width * widen > 255 for c in columns)
            or any(height(i) * stretch > 409 for i in range(first, last))):
        return
    for c in columns:
        c.width *= max(1, widen)
    for i in range(first, last):
        ws.row_dimensions[i].height = height(i) * max(1, stretch)
    margins = ws.page_margins
    margins.left = max(.2, x0 / 72)
    margins.right = max(.2, (w - x1) / 72)
    margins.top = max(.2, (y0 - header / ratio) / 72)


def _balance_page(ws, size, edges, height, cancel):
    """Trade surplus paper width for fewer wrapped lines before fitting to one page."""
    available, printable = _printable_area(ws, size)
    width = edges[-1]
    heights = [height(i) for i in range(1, ws.max_row+1)]
    total = sum(heights)
    if (not width or not total or total <= printable * 1.05 or ws._images
            or ws.max_row * ws.max_column > 12000 or available/width <= printable/total):
        return
    merges = {(m.min_row, m.min_col): m for m in ws.merged_cells.ranges}
    fields = []
    for row in ws.rows:
        check_cancel(cancel)
        for c in row:
            if c.value is None:
                continue
            span = merges.get((c.row, c.column))
            end = span.max_col if span else c.column
            fields.append((c, edges[end] - edges[c.column-1], span.max_row if span else c.row))

    best = printable/total
    plan = None
    columns = [ws.column_dimensions[get_column_letter(c)] for c in range(1, ws.max_column+1)]
    # All columns grow in proportion so gutters remain on the same tracks.
    for step in range(1, 8):
        factor = 1 + step/10
        horizontal = available / (width*factor)
        if horizontal <= best or any(col.width*factor > 255 for col in columns):
            break
        required = [0] * len(heights)
        spanning = []
        for c, points, last in fields:
            check_cancel(cancel)
            lines = _lines(c, points*factor) if c.data_type == 's' and c.alignment.wrap_text else 1
            needed = _height(c, lines)
            if c.row == last:
                required[last-1] = max(required[last-1], needed)
            else:
                spanning.append((c.row-1, last, needed))
        fitted = [min(h, floor) if floor else h for floor, h in zip(required, heights)]
        for first, last, needed in spanning:
            deficit = needed - sum(fitted[first:last])
            if deficit > 0:
                for r in range(first, last):
                    fitted[r] = min(heights[r], fitted[r] + ceil(deficit / (last-first)))
                if sum(fitted[first:last]) < needed:
                    fitted[first:last] = heights[first:last]
        scale = min(1, horizontal, printable / sum(fitted))
        if scale > best:
            best, plan = scale, (factor, fitted)
    if plan:
        factor, fitted = plan
        for col in columns:
            col.width *= factor
        for row, points in enumerate(fitted, 1):
            ws.row_dimensions[row].height = points


def _repeat_rows(table, heads):
    """Close the title band over vertical merges only for confirmed subheadings."""
    while 0 < heads < table.row_count:
        crossing = [c for c in table.cells if c.row < heads < c.row + c.row_span]
        if not crossing:
            return heads
        parents = [c for c in table.cells if c.row + c.row_span == heads
                   and c.col_span > 1 and c.text.strip()]
        children = [c for c in table.cells if c.row == heads and c.text.strip()]
        if not children or any(not isinstance(c.value, (str, type(None))) for c in children):
            return 0
        covered = set()
        for parent in parents:
            slots = range(parent.col, parent.col + parent.col_span)
            parts = [c for c in children if c.col in slots]
            if len(parts) < 2 or [j for c in sorted(parts, key=lambda c: c.col)
                                  for j in range(c.col, c.col + c.col_span)] != list(slots):
                return 0
            covered.update(slots)
        if any(c.col not in covered for c in children):
            return 0
        heads += 1
    return 0


def _align_period_rows(ws, start, table):
    """Centre values over the full bilingual period label. Keep the year numeric."""
    if table.detection_strategy != 'record_bands' or ws.auto_filter.ref:
        return
    rows = {}
    for cell in table.cells:
        if cell.row_span == cell.col_span == 1:
            rows.setdefault(cell.row, {})[cell.col] = cell
    candidates = {}
    for i, lower in rows.items():
        upper = rows.get(i-1, {})
        if len(lower) != table.col_count or len(upper) != table.col_count:
            continue
        year = lower[0].value
        label = upper[0].text
        if (type(year) is not int or not 1000 <= year <= 9999 or '\n' not in label
                or not re.search(r'年|\byear\b', label, re.I)
                or any(c.text.strip() or c.value not in (None, '') for j,c in lower.items() if j)
                or sum(type(c.value) in (int, float) for j,c in upper.items() if j) < 2):
            continue
        candidates[i] = year
    if len(candidates) < 3:
        return
    for i, year in candidates.items():
        if not any(abs(candidates.get(j, year)-year) == 1 for j in (i-2, i+2)):
            continue
        row = start+i
        for j in range(2, table.col_count+1):
            ws.merge_cells(start_row=row-1, end_row=row, start_column=j, end_column=j)
        for r in (row-1, row):
            cell = ws.cell(r, 1)
            alignment = copy(cell.alignment)
            alignment.horizontal = 'center'
            cell.alignment = alignment


def fit_scan_sheet(ws, size, tables, text_rows, cancel=None, *, gaps=(), source_page=False):
    """Prevent scan text clipping and reclaim minor padding without adding hard page breaks."""
    # Keep short English words intact in stacked, multilingual scan headings.
    # Excel wraps a word even if it only exceeds the column by one glyph.
    for start, table in tables:
        if table.detection_strategy != 'record_bands':
            continue
        for item in table.cells:
            if item.col_span != 1 or '\n' not in item.text or item.row > 3:
                continue
            words = re.findall(r'[a-zA-Z]{4,}', item.text)
            if not words:
                continue
            cell = ws.cell(start + item.row, item.col + 1)
            font_size = cell.font.sz or 11
            longest = max(sum(_advance(c, font_size, cell.font.b) for c in word) for word in words)
            dim = ws.column_dimensions[get_column_letter(item.col + 1)]
            dim.width = max(dim.width, min(dim.width * 1.65, (longest * 1.1 + 6) / 5.25))

    # Excel uses seven pixels per Calibri 11 digit at 96 dpi. Measure the
    # final widths, including numeric columns widened by the table writer.
    edges = [0]
    for col in range(1, ws.max_column + 1):
        edges.append(edges[-1] + ws.column_dimensions[get_column_letter(col)].width * 5.25)

    def width(start, end):
        return edges[end] - edges[start - 1]

    def height(row):
        return ws.row_dimensions[row].height or ws.sheet_format.defaultRowHeight

    budget = _paper(ws, size, edges[-1])
    for row in text_rows:
        check_cancel(cancel)
        _fit_text(ws, row, width)

    for start, table in tables:
        heads = table_structure(table, table.cells).header_rows
        end = start + table.row_count - 1
        fixed = set(range(start, start + heads))
        minimum = {}
        for item in table.cells:
            check_cancel(cancel)
            row = start + item.row
            col = item.col + 1
            cell = ws.cell(row, col)
            if cell.value is None:
                continue
            lines = _lines(cell, width(col, col + item.col_span - 1)) if cell.data_type == 's' else 1
            needed = _height(cell, lines)
            if item.row_span > 1 or lines > 1:
                band = range(row, row + item.row_span)
                fixed.update(band)
                extra = needed - sum(height(r) for r in band)
                if extra > 0:
                    for r in band:
                        ws.row_dimensions[r].height = min(409, height(r) + ceil(extra / len(band)))
            else:
                minimum[row] = max(needed, minimum.get(row, 0))

        # Reclaim minor row padding when a single table barely spills past one page.
        if source_page or len(tables) != 1:
            continue
        prefix = sum(height(r) for r in range(1, end + 1))
        tail = sum(height(r) for r in range(end + 1, ws.max_row + 1))
        table_height = sum(height(r) for r in range(start, end + 1))
        slack = {r: height(r) - floor for r, floor in minimum.items()
                 if r not in fixed and height(r) > floor}
        excess = prefix + tail - budget
        if excess > min(sum(slack.values()), budget * .15):
            excess = prefix - budget
            if excess > sum(slack.values()) and tail:
                gap_floor = ceil(min(minimum.values(), default=20) / 2)
                slack.update({r: height(r) - gap_floor for r in gaps
                              if r < start and height(r) > gap_floor})
        room = sum(slack.values())
        if table_height <= budget * 1.15 and 0 < excess <= room:
            for r, spare in slack.items():
                ws.row_dimensions[r].height = height(r) - min(spare, ceil(spare * excess / room))
        printed = sum(height(r) for r in range(1, end + 1))
        if printed > budget:
            repeat = _repeat_rows(table, heads)
            if repeat:
                ws.print_title_rows = f'{start}:{start + repeat - 1}'
            # Avoid Excel slicing vertically-centered text inside tall vertical merges that cross a page break.
            for item in table.cells:
                if item.row_span >= 3:
                    cell = ws.cell(start + item.row, item.col + 1)
                    if cell.value is not None and cell.alignment and cell.alignment.vertical == 'center':
                        al = copy(cell.alignment)
                        al.vertical = 'top'
                        cell.alignment = al
    if source_page:
        for start, table in tables:
            _align_period_rows(ws, start, table)
        _balance_page(ws, size, edges, height, cancel)
        _place_ruled_table(ws, size, tables, height)
