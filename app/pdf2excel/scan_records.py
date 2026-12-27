"""Reconcile scanned fields using their original positions, before mapping to a sheet."""
from collections import Counter
from dataclasses import replace
from itertools import accumulate, groupby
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


def _code(text):
    value = ''.join(text.split())
    return (re.fullmatch(r'[A-Za-z0-9-]{4,16}', value)
            and any(c.isdigit() for c in value) and any(c.isalpha() for c in value))


def _coded_ledger(page, fields):
    """Bind a code to its wrapped description and right-aligned amounts on the last line."""
    rows = text_rows(fields)
    keys = [i for i, row in enumerate(rows) if len(row) >= 2 and _code(row[0]['text'])
            and any(c.isalpha() for c in row[1]['text'])]
    if len(keys) < 3:
        return
    size = median(rows[i][0]['size'] for i in keys)
    code_end = max(rows[i][0]['bbox'][2] for i in keys)
    label_start = min(rows[i][1]['bbox'][0] for i in keys)
    if (label_start - code_end < size or code_end - min(rows[i][0]['bbox'][2] for i in keys) > size):
        return
    # Repeated right edges are stronger evidence than a fixed count of values.
    # Permit empty numeric cells, never shift remaining values to fill holes.
    numeric = [t for row in rows[keys[0]:] for t in row
               if t['bbox'][0] > label_start + size*3 and re.fullmatch(r'[+-]?\d[\d,]*(?:\.\d+)?', t['text'])]
    clusters = []
    for t in sorted(numeric, key=lambda t: t['bbox'][2]):
        if not clusters or t['bbox'][2] - clusters[-1][0]['bbox'][2] > size*.75:
            clusters.append([])
        clusters[-1].append(t)
    clusters = [group for group in clusters if len(group) >= 3]
    if not 3 <= len(clusters) <= 16:
        return
    ends = [median(t['bbox'][2] for t in group) for group in clusters]
    if min(b-a for a,b in zip(ends,ends[1:])) < size*2:
        return
    tracks = {id(t): col for col, group in enumerate(clusters) for t in group}
    data = [i for i,row in enumerate(rows) if any(
        id(t) in tracks or (re.fullmatch(r'[+-]?\d[\d,.]*[†‡*]', t['text'])
                            and abs(t['bbox'][2] - ends[-1]) < size) for t in row)]
    if sum(sum(id(t) in tracks for t in rows[i]) >= 3 for i in data) < 3:
        return
    start, stop = keys[0], data[-1]+1
    first_value = min(t['bbox'][0] for t in clusters[0])
    first_x = min(rows[i][0]['bbox'][0] for i in keys) - size*.5
    xs = [first_x, (code_end+label_start)/2, first_value-size*.5, *(v+size*.6 for v in ends)]
    if xs[2] - label_start < size*3:
        return
    bands = []
    pending = []
    assigned = 0
    for i in range(start, stop):
        row = rows[i]
        if pending and (i in keys or _y(row[0]) - _y(pending[-1]) > size * 1.8):
            return
        if i in keys:
            pending = list(row)
        else:
            pending.extend(row)
        if i not in data and i+1 < stop and _code(pending[0]['text']) and i+1 not in keys:
            continue
        values = [''] * (2 + len(ends))
        label = []
        for t in pending:
            x, _, right, _ = t['bbox']
            if id(t) in tracks:
                col = tracks[id(t)]+2
            elif x < xs[1] and _code(t['text']):
                col = 0
            elif right <= first_value:
                label.append(t)
                continue
            else:
                nearest = min(range(len(ends)), key=lambda j: abs(right-ends[j]))
                if abs(right-ends[nearest]) > size or x < xs[nearest+2]-size*.5:
                    return
                col = nearest+2
            if values[col]:
                return
            values[col] = t['text']
        values[1] = _label(label)
        if values[0] and not values[1]:
            return
        if values[0] and any(values[2:]):
            assigned += 1
        bands.append((min(t['bbox'][1] for t in pending), max(t['bbox'][3] for t in pending), values))
        pending = []
    if assigned < 3:
        return
    block = _block(page.number+1, xs, bands, 2, size)
    block['table'].detection_strategy = 'scan_codes'
    return [t for row in rows[:start] for t in row] + [block] + [t for row in rows[stop:] for t in row]


def _positioned(item):
    return item['kind'] == 'text' and item.get('positioned') and abs(item.get('angle', 0)) < 2


def _quarter_grid(page, items):
    """Matched year, quarter, and translated quarter bands define the data columns."""
    if any(not _positioned(t) and t['kind'] != 'table' for t in items):
        return
    tables = [t for t in items if t['kind'] == 'table']
    fields = [t for t in items if t['kind'] == 'text']
    if sum(bool(re.fullmatch(r'1[0-9]{3}|2[0-9]{3}', t['text'])) for t in fields) < 4:
        return
    rows = text_rows(fields)
    start = next((i for i,r in enumerate(rows[:-2]) if len(r) >= 4
                  and all(re.fullmatch(r'[12]\d{3}', f['text']) for f in r)), None)
    if start is None:
        return
    years, quarters, labels = rows[start:start+3]
    count = len(years)
    if (len(quarters) != count or len(labels) < 3 or count > 48
            or any(t['table'].col_count != count + 2 for t in tables)):
        return
    size = median(t['size'] for t in years)
    centers = [sum(t['bbox'][::2])/2 for t in years]
    if min(b-a for a,b in zip(centers, centers[1:])) < size*1.6:
        return
    tokens, spans = [], []
    for field in labels[2:]:
        chunks = re.findall(r'[1-4](?:st|nd|rd|th)\s*qtr', field['text'], re.I)
        if ''.join(chunks).replace(' ', '') != field['text'].replace(' ', ''):
            return
        if not chunks:
            return
        spans.append(len(chunks))
        tokens.extend(chunks)
    if len(tokens) != count or any(not re.fullmatch(r'第?\s*'+q[0]+r'\s*季', c['text'])
                                   or abs(sum(c['bbox'][::2])/2-x) > size
                                   for q,c,x in zip(tokens, quarters, centers)):
        return
    pitch = median(b-a for a,b in zip(centers, centers[1:]))
    xs = [max(0, t['bbox'][0]-size*.5) for t in labels[:2]]
    xs += [centers[0]-pitch*.5, *((a+b)/2 for a,b in zip(centers,centers[1:])), centers[-1]+pitch*.5]
    if min(b-a for a,b in zip(xs,xs[1:])) < size:
        return

    def band(row, values):
        return min(f['bbox'][1] for f in row), max(f['bbox'][3] for f in row), values

    bands = [band(row, ['', ''] + [f['text'] for f in row]) for row in (years, quarters)]
    bands.append(band(labels, [t['text'] for t in labels[:2]] + tokens))
    stop = start+3
    if not tables:
        # Refuse partial or drifting numeric records rather than shifting an amount.
        data = [i for i,row in enumerate(rows[stop:], stop) if len(row) == count+2]
        if len(data) < 3:
            return
        for i in range(stop, data[-1]+1):
            row = rows[i]
            if i in data:
                if any(not _is_table_numeric_text(t['text']) or not xs[j] <= sum(t['bbox'][::2])/2 < xs[j+1]
                       for j,t in enumerate(row[2:],2)):
                    return
                bands.append(band(row, [f['text'] for f in row]))
            elif len(row) <= 2 and all(t['bbox'][2] < xs[2]+size*.4 for t in row):
                values = ['', ''] + ['']*count
                for t in row:
                    col = int(t['bbox'][0] >= xs[1]-2)
                    if values[col]:
                        return
                    values[col] = t['text']
                bands.append(band(row, values))
            else:
                return
        stop = data[-1]+1
    # Only extend a heading across the periods actually under it. The adjacent
    # English runs above tell us how many quarters each group contains.
    headings = []
    while start and len(headings) < 4:
        line = rows[start-1]
        widths = [count] if len(line) == 1 else spans
        if (len(line) != len(widths) or _y(rows[start][0])-_y(line[0]) > size*1.8
                or any(not any(c.isalpha() for c in f['text']) for f in line)):
            break
        cols = list(accumulate(widths, initial=2))
        if any(t['bbox'][0] < xs[i] or t['bbox'][2] > xs[j] or
               abs(sum(t['bbox'][::2])-xs[i]-xs[j]) > (xs[j]-xs[i])*.4
               for t,i,j in zip(line,cols,cols[1:])):
            break
        values = ['']*(count+2)
        for col, field in zip(cols,line):
            values[col] = field['text']
        bands.insert(0, band(line, values))
        headings.insert(0, dict(zip(cols, widths)))
        start -= 1
    block = _block(page.number+1, xs, bands, 2, size)
    table = block['table']
    aligned = []
    for c in table.cells:
        if c.row < len(headings) and c.col >= 2:
            span = headings[c.row].get(c.col)
            if not span:
                continue
            c = replace(c, col_span=span, bbox=(xs[c.col], c.bbox[1], xs[c.col+span], c.bbox[3]))
        if c.row < len(headings)+3:
            c = replace(c, value=c.text, number_format=None, style=replace(c.style, horizontal='center'))
        aligned.append(c)
    table.cells = aligned
    table.detection_strategy = 'period_grid'
    before = [t for row in rows[:start] for t in row]
    after = [t for row in rows[stop:] for t in row] + tables
    if tables and min(t['bbox'][1] for t in tables) < block['bbox'][3]:
        return
    return before + [block] + sorted(after, key=lambda t:t['bbox'][1])


def recover_records(page, items):
    """Reject any reconstruction that loses a source character or duplicates a field."""
    candidate = _year_fragments(items)
    if not candidate and len(items) <= 1200:
        candidate = _quarter_grid(page, items)
    if not candidate and 8 <= len(items) <= 1200 and all(map(_positioned, items)):
        candidate = _ruled_rates(page, items)
    if not candidate and len(items) <= 1200:
        candidate = []
        changed = False
        for positioned, group in groupby(items, key=_positioned):
            fields = list(group)
            block = _coded_ledger(page, fields) if positioned and len(fields) >= 12 else None
            changed |= block is not None
            candidate.extend(block or fields)
        if not changed:
            return items
    if candidate and _contents(candidate) == _contents(items):
        return candidate
    return items
