"""Allocate space for indivisible values in an editable, flowing Word table."""
import math
import re
from dataclasses import replace
from itertools import accumulate


_AMOUNT = re.compile(r'[\s\d,.，:：%％$¥￥€£+\-−()（）/]+\Z')


def restore_open_columns(page, items):
    """Keep side columns beside a grid instead of flowing them below it.

    Only extend a scanned grid where actual top and bottom rules have matching
    overhangs. Interior rules determine the row spans, including a merged stub.
    """
    from app.pdf2excel.models import CellModel, CellStyle
    from app.pdf2excel.raster_grid import raster_grid_lines

    rules = None
    result = list(items)
    for block in items:
        if block['kind'] != 'table' or not block.get('scanned'):
            continue
        table = block['table']
        if table.detection_strategy != 'raster_grid' or table.row_count < 3 or table.col_count > 61:
            continue
        x, y, right, bottom = table.bbox
        sides = [t for t in result if t['kind'] == 'text' and t.get('scanned')
                 and t.get('column_count', 1) > 1 and y <= t['bbox'][1] and t['bbox'][3] <= bottom
                 and (t['bbox'][2] <= x or t['bbox'][0] >= right)]
        left_text = [t for t in sides if t['bbox'][2] <= x]
        right_text = [t for t in sides if t['bbox'][0] >= right]
        if not left_text or not right_text or any(t.get('role') or not t.get('runs') for t in sides):
            continue
        if any(t.get('column_bounds') != sides[0].get('column_bounds') for t in sides):
            continue
        if rules is None:
            rules = []
            raster_grid_lines(page, horizontal_support=rules)
        edges = [(a, b) for h, a, b in rules if (abs(h-y) <= 2 or abs(h-bottom) <= 2)
                 and a <= x-12 and b >= right+12]
        if len(edges) != 2 or any(abs(a-b) > 2 for a, b in zip(*edges)):
            continue
        start, stop = edges[0]
        if any(t['bbox'][0] < start-1 or t['bbox'][2] > stop+1 for t in sides):
            continue
        rows = list(accumulate(table.row_heights, initial=y))
        cells = [replace(c, col=c.col+1) for c in table.cells]
        runs = {(r, c+1): v for (r, c), v in block['cell_runs'].items()}
        used = set()
        for col, a, b, group in ((0, start, x, left_text), (table.col_count+1, right, stop, right_text)):
            cuts = [i for i, v in enumerate(rows)
                    if any(abs(h-v) <= 2 and left <= a+2 and end >= b-2 for h, left, end in rules)]
            if not cuts or cuts[0] != 0 or cuts[-1] != table.row_count:
                break
            for first, end in zip(cuts, cuts[1:]):
                fields = []
                for t in group:
                    top, base = t['bbox'][1::2]
                    overlap = min(base, rows[end]) - max(top, rows[first])
                    if base > top and overlap >= .75 * (base-top):
                        fields.append(t)
                if not fields:
                    continue
                pieces = []
                for t in sorted(fields, key=lambda f: f['bbox'][1]):
                    if pieces:
                        pieces.append(dict(text='\n'))
                    pieces.extend(t['runs'])
                    used.add(id(t))
                text = ''.join(run['text'] for run in pieces)
                style = CellStyle(horizontal='center', border_top='thin', border_bottom='thin')
                cells.append(CellModel(first, col, text, text, row_span=end-first,
                                       bbox=(a, rows[first], b, rows[end]), style=style))
                runs[first, col] = pieces
        if len(used) != len(sides):
            continue
        box = (start, y, stop, bottom)
        expanded = replace(table, bbox=box, col_count=table.col_count+2, cells=cells,
                           col_widths=[x-start, *table.col_widths, stop-right])
        result = [dict(t, table=expanded, cell_runs=runs, bbox=box) if t is block else t
                  for t in result if id(t) not in used]
    return result


def plan_scan_columns(table, widths, padding, header_rows, body_size, header_size):
    """Borrow slack from nearby columns without changing the table's total width."""
    import pymupdf as p

    normal, bold = p.Font('helv'), p.Font('hebo')
    minimum = [w*.65 for w in widths]
    required = list(widths)
    # Text on the PDF was fitted to a different font. Re-evaluate the
    # space at Word's standard editable font size, keeping numeric strings
    # together even in narrow columns next to a wide percentage column.
    allowances = {}
    for cell in table.cells:
        if not cell.text or cell.col_span != 1:
            continue
        col = cell.col
        header = cell.row < header_rows
        font = bold if header or cell.style.bold else normal
        size = header_size if header else body_size
        # An ideographic character usually occupies a full em. The Latin
        # style uses Arial, with metrics close to Helvetica.
        def length(text):
            latin = text if text.isascii() else ''.join(c for c in text if c.isascii())
            return font.text_length(latin, fontsize=size) + (len(text)-len(latin))*size

        lines = [s.strip() for s in cell.text.splitlines() if s.strip()]
        if not lines:
            continue
        extra = 2*padding + 1.5
        desired = max(length(s) for s in lines) + extra
        allowances[cell.row, col] = desired
        numeric = all(_AMOUNT.fullmatch(s) and any(c.isdigit() for c in s) for s in lines)
        # Keep short labels on one line. A longer heading already wraps,
        # so reserve its longest word and its estimated current line count.
        floor = desired
        if not numeric and desired > widths[col]:
            available = max(1, widths[col]-extra)
            lines_needed = math.ceil((desired-extra)/available)
            words = re.findall(r'[a-zA-Z0-9]+-?|[^\s]', cell.text)
            floor = max((desired-extra)/lines_needed, max(map(length,words), default=0)) + extra
        minimum[col] = max(minimum[col], min(widths[col],floor))
        if numeric:
            required[col] = max(required[col], desired)
    result = list(widths)
    for col in sorted(range(len(widths)), key=lambda c:required[c]-widths[c]):
        need = required[col]-widths[col]
        if need <= 0 or need > widths[col]*.65:
            continue
        donors = [i for i, w in enumerate(result) if w > minimum[i] and required[i] <= widths[i]]
        if sum(result[i]-minimum[i] for i in donors) < need:
            continue
        for i in sorted(donors, key=lambda i:(abs(i-col), minimum[i]-result[i])):
            transfer = min(need, result[i]-minimum[i])
            result[i] -= transfer
            result[col] += transfer
            need -= transfer
            if need <= 0:
                break
    return result, allowances
