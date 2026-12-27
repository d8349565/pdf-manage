"""Reconcile scanned fields using their original positions, before mapping to a sheet."""
from collections import Counter
from itertools import accumulate
import re
from statistics import median

from app.pdf2excel.analyzer import text_rows
from app.pdf2excel.detector import _is_table_numeric_text, _parse_column_spaced_numbers
from app.pdf2excel.models import CellModel, CellStyle, TableModel
from app.pdf2excel.type_parser import parse_value


def _y(item):
    return sum(item['bbox'][1::2]) / 2


def _contents(items):
    counts = Counter()
    for item in items:
        if item['kind'] == 'text':
            words = [item['text']]
        elif item['kind'] == 'table':
            words = [c.text for c in item['table'].cells]
        else:
            continue
        for text in words:
            counts.update(''.join(text.split()))
    return counts


def _block(page_no, xs, bands, first_value, size, *, header=False):
    """Write one row per verified band, leaving codes and headings as text."""
    cells = []
    heights = []
    for row, (top, bottom, values) in enumerate(bands):
        heights.append(max(1, bottom - top))
        for col, text in enumerate(values):
            amount = col >= first_value
            value, fmt = parse_value(text) if amount and not text.startswith('(') else (text, None)
            style = CellStyle(font_size=size, horizontal='right' if amount else 'left',
                              bold=header and row == 0, border_bottom='thin')
            cells.append(CellModel(row, col, text, value, fmt, style=style,
                                   bbox=(xs[col], top, xs[col+1], bottom)))
    widths = [b-a for a, b in zip(xs, xs[1:])]
    box = (xs[0], bands[0][0], xs[-1], bands[-1][1])
    table = TableModel(page_no, box, len(bands), len(widths), cells, heights, widths,
                       detection_strategy='scan_records')
    return dict(kind='table', table=table, bbox=box, scanned=True)


def _year_fragments(items):
    """Adjacent grids can subdivide one labelled year differently at a blank or a footnote."""
    tables = [i for i, it in enumerate(items) if it['kind'] == 'table']
    if len(tables) != 2:
        return
    a, b = tables
    upper, lower = (items[i]['table'] for i in tables)
    if (upper.detection_strategy != 'alignment_grid' or lower.detection_strategy != 'alignment_grid'
            or not 4 <= upper.col_count < lower.col_count or min(upper.row_count, lower.row_count) < 3
            or any(abs(upper.bbox[i] - lower.bbox[i]) > 3 for i in (0, 2))):
        return
    step = median(upper.row_heights + lower.row_heights)
    if not 0 < lower.bbox[1] - upper.bbox[3] < 2*step:
        return
    xs = list(accumulate(upper.col_widths, initial=upper.bbox[0]))
    heads = sorted((c for c in upper.cells if c.row == 0), key=lambda c: c.col)
    dates = [c for c in heads if re.fullmatch(r'\d{4}', c.text)]
    if len(dates) < 2 or dates != heads[-len(dates):] or len(heads) != upper.col_count:
        return
    first = dates[0].col
    middle = items[a+1:b]
    if not first or any(it['kind'] != 'text' for it in middle) or len(text_rows(middle)) != 1:
        return
    gap = [''] * upper.col_count
    for it in middle:
        x = sum(it['bbox'][::2]) / 2
        col = next((i for i in range(len(gap)) if xs[i] <= x < xs[i+1]), None)
        if col is None or gap[col] or (col >= first and not _is_table_numeric_text(it['text'])):
            return
        gap[col] = it['text']
    if not all(gap[:first]) or not any(gap[first:]):
        return
    bands = []
    for table in (upper, lower):
        if table is lower:
            bands.append((upper.bbox[3], lower.bbox[1], gap))
        rows = [[] for _ in table.row_heights]
        for c in table.cells:
            if c.text:
                rows[c.row].append(c)
        for row in rows:
            row.sort(key=lambda c: c.col)
            if len(row) != upper.col_count or any(c.row_span != 1 or not c.bbox for c in row):
                return
            if any(abs(row[i].bbox[2]-xs[i+1]) > step for i in range(first, len(row))):
                return
            top, bottom = row[0].bbox[1::2]
            values = [c.text for c in row]
            # Split a complete second line of signed changes, never an individual wrapped amount.
            pairs = [text.splitlines() for text in values[first:]]
            if all(len(v) == 2 and _is_table_numeric_text(v[0]) and
                   re.fullmatch(r'\([+−-]\d+(?:\.\d+)?%?\)', v[1]) for v in pairs):
                mid = (top + bottom) / 2
                bands.append((top, mid, values[:first] + [v[0] for v in pairs]))
                bands.append((mid, bottom, ['']*first + [v[1] for v in pairs]))
            else:
                bands.append((top, bottom, values))
    block = _block(upper.page_no, xs, bands, first, median(c.style.font_size or 10 for c in upper.cells),
                   header=True)
    _parse_column_spaced_numbers(block['table'].cells, upper.col_count)
    return items[:a] + [block] + items[b+1:]


def recover_records(page, items):
    """Reject any reconstruction that loses a source character or duplicates a field."""
    candidate = _year_fragments(items)
    if candidate and _contents(candidate) == _contents(items):
        return candidate
    return items
