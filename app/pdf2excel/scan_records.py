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


def _label(fields):
    # Read a short stacked qualifier in full before the adjacent description.
    if 1 < len(fields) <= 16:
        ordered = sorted(fields, key=lambda t: t['bbox'][0])
        for i in range(1, len(ordered)):
            if ordered[i]['bbox'][0] > max(t['bbox'][2] for t in ordered[:i]) + ordered[i]['size']:
                return _label(ordered[:i]) + '\n' + _label(ordered[i:])
    return '\n'.join(' '.join(f['text'] for f in row) for row in text_rows(fields))


def _ruled_rates(page, fields):
    """A wrapped description and both period rates inside one pair of horizontal rules."""
    from app.pdf2excel.raster_grid import raster_grid_lines

    pairs = []
    for row in text_rows(fields):
        rates = [t for t in row if re.fullmatch(r'[+-]?\d+(?:\.\d+)?[%％]', t['text'].strip())]
        if len(rates) == 2:
            pairs.append(rates)
    if len(pairs) < 3:
        return
    size = median(t['size'] for pair in pairs for t in pair)
    ends = [median(t['bbox'][2] for t in col) for col in zip(*pairs)]
    if (ends[1]-ends[0] < size*5 or any(abs(t['bbox'][2]-x) > size
                                       for pair in pairs for t,x in zip(pair, ends))):
        return
    rules = []
    raster_grid_lines(page, horizontal_support=rules)
    lines = sorted((y, a, b) for y,a,b in rules if b-a > page.rect.width*.55
                   and abs(b-ends[1]) < size*2 and a < ends[0]-8*size)
    groups = []
    for line in lines:
        if (not groups or line[0]-groups[-1][-1][0] > size*5
                or abs(line[1]-groups[-1][-1][1]) > size):
            groups.append([])
        groups[-1].append(line)
    if not groups:
        return
    rows = max(groups, key=len)
    if len(rows) < 6 or any(b[0]-a[0] < size*.6 for a,b in zip(rows, rows[1:])):
        return
    top, bottom = rows[0][0], rows[-1][0]
    inside = [t for t in fields if top <= _y(t) < bottom]
    if any(t not in inside for pair in pairs for t in pair):
        return
    # The right edges repeat even where the fields contain units instead of percentages.
    buckets = [[], [], []]
    for t in inside:
        matches = [i+1 for i,end in enumerate(ends) if abs(t['bbox'][2]-end) <= size*1.2]
        buckets[matches[0] if matches else 0].append(t)
    if not all(buckets):
        return
    xs = [min(r[1] for r in rows)]
    for a,b in zip(buckets,buckets[1:]):
        right, left = max(t['bbox'][2] for t in a), min(t['bbox'][0] for t in b)
        if right >= left:
            return
        xs.append((right+left)/2)
    xs.append(max(r[2] for r in rows))
    bands = []
    for (y,_,_), (end,_,_) in zip(rows,rows[1:]):
        cells = [[t for t in group if y <= _y(t) < end] for group in buckets]
        if any(sum(bool(re.fullmatch(r'[+-]?\d+(?:\.\d+)?[%％]', t['text'].strip()))
                   for t in col) > 1 for col in cells[1:]):
            return
        if any(cells):
            bands.append((y, end, [_label(c) for c in cells]))
    if not bands:
        return
    block = _block(page.number+1, xs, bands, 1, size, header=True)
    return ([i for i in fields if _y(i)<top] + [block] + [i for i in fields if _y(i)>=bottom])


def recover_records(page, items):
    """Reject any reconstruction that loses a source character or duplicates a field."""
    candidate = _year_fragments(items)
    if (not candidate and 8 <= len(items) <= 1200
            and all(t['kind'] == 'text' and t.get('positioned') and abs(t.get('angle', 0)) < 2 for t in items)):
        candidate = _ruled_rates(page, items)
    if candidate and _contents(candidate) == _contents(items):
        return candidate
    return items
