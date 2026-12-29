"""Replay small immutable edits on private pages; never mutate input documents."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import groupby
import math
import re
from statistics import median

from app.i18n import tr
from app.workspace import PageEdit


@lru_cache(maxsize=1)
def cjk_font_buffer():
    import pymupdf
    return pymupdf.Font("cjk").buffer


def iter_annotations(page):
    """Walk once; Page.annots() reloads each xref by searching from the start."""
    import pymupdf as p
    annot = page.first_annot
    while annot is not None:
        following = annot.next
        if following is not None:
            # PyMuPDF 1.28.2 gives Annot.next a new Page whose cache points back
            # to that annotation. Reuse first_annot's weak parent so reload_page
            # can release the native page immediately after this traversal.
            following.parent = annot.parent
            page._annot_refs[id(following)] = following
        if annot.type[0] not in (p.PDF_ANNOT_LINK, p.PDF_ANNOT_POPUP, p.PDF_ANNOT_WIDGET):
            yield annot
        annot = following


def available_annotation_id(preferred, reserved):
    identifier = preferred
    suffix = 0
    while identifier in reserved:
        suffix += 1
        identifier = f"{preferred}-{suffix}"
    return identifier


def identified_annotations(page):
    """Identify annotations consistently in the source, preview, and edit replay."""
    originals = [(annot.info["id"], annot) for annot in iter_annotations(page)]
    # A synthetic ID must never take an existing name, even one later on the page.
    reserved = {identifier for identifier, _ in originals}
    seen = set()
    for ordinal, (identifier, annot) in enumerate(originals):
        if not identifier or identifier in seen:
            identifier = available_annotation_id(f"zhixu-original-{ordinal}", reserved)
            reserved.add(identifier)
        seen.add(identifier)
        yield identifier, annot


def note_marker_color(annot):
    """Only restyle standard, visible note icons in the reader."""
    import pymupdf as p
    hidden = p.PDF_ANNOT_IS_HIDDEN | p.PDF_ANNOT_IS_INVISIBLE | p.PDF_ANNOT_IS_NO_VIEW
    if annot.flags & hidden or annot.get_oc() or annot.info['name'] not in ('', 'Note'):
        return None
    color = annot.colors.get('stroke') or (1, .8, 0)
    if len(color) == 1:
        color *= 3
    elif len(color) == 4:
        color = tuple((1 - channel) * (1 - color[3]) for channel in color[:3])
    return '#' + ''.join(f'{round(min(1, max(0, channel)) * 255):02x}' for channel in color)


def annotation_summary(page):
    import pymupdf as p
    from app.arrows import read_style
    from app.pdfmarks import text_settings, is_watermark
    from app.pdfimages import image_settings
    annotations = []
    hidden_flags = p.PDF_ANNOT_IS_HIDDEN | p.PDF_ANNOT_IS_INVISIBLE | p.PDF_ANNOT_IS_NO_VIEW
    for identifier, annot in identified_annotations(page):
        item = dict(id=identifier, kind=annot.type[0],
            rect=tuple(annot.rect), content=annot.info.get("content", ""),
            visible=not annot.flags & hidden_flags,
            color=annot.colors.get("stroke") or (1, .8, 0), width=annot.border.get("width", 2),
            arrow_style=read_style(annot) if annot.type[0] == 3 else None,
            vertices=annot.vertices if annot.type[0] in (3, 8, 9, 15) else None,
            filled=bool(annot.colors.get('fill')) if annot.type[0] in (4, 5) else False,
            text_settings=text_settings(page, annot) if annot.type[0] == 2 else None,
            watermark=is_watermark(page, annot) or page.parent.xref_get_key(annot.xref, 'ZhiXuSeam')[0] != 'null',
            image_settings=image_settings(page, annot))
        if item['kind'] == p.PDF_ANNOT_FILE_ATTACHMENT:
            item['attachment_visible'] = not annot.flags & (p.PDF_ANNOT_IS_HIDDEN | p.PDF_ANNOT_IS_NO_VIEW)
        if item['kind'] == p.PDF_ANNOT_TEXT:
            item['note_marker_color'] = note_marker_color(annot)
        annotations.append(item)
    return annotations


def snapshot_page(page):
    import pymupdf as p
    raw = page.get_text("rawdict", flags=p.TEXTFLAGS_RAWDICT & ~p.TEXT_PRESERVE_IMAGES)
    return dict(raw=raw, annotations=annotation_summary(page))


def line_at_point(raw, point, *, visible_only=False):
    """Find a line whose glyph box contains the click, without expanding into blank space."""
    import pymupdf as p
    point = p.Point(point)
    best = None
    for block in raw.get("blocks", ()):
        if block.get("bbox") is not None and not p.Rect(block["bbox"]).contains(point):
            continue
        for line in block.get("lines", ()):
            bounds = p.Rect(line["bbox"])
            if not bounds.contains(point):
                continue
            chars = [(char, span) for span in line.get("spans", ()) for char in span.get("chars", ())]
            if not any(p.Rect(char["bbox"]).contains(point) for char, _ in chars):
                continue
            # Tight line boxes can overlap. Prefer the closer centre across
            # the line, also for text whose writing direction is not horizontal.
            dx, dy = line.get("dir", (1, 0))
            if visible_only and ((dx, dy) != (1, 0) or any(_hidden_source_span(span) for _, span in chars)):
                continue
            offset = point - (bounds.tl + bounds.br) / 2
            distance = abs(dx * offset.y - dy * offset.x)
            if best is None or distance < best[0]:
                best = (distance, (line, chars))
    return best[1] if best else None


def selected_lines(raw, rectangle):
    import pymupdf as p
    area = p.Rect(rectangle)
    result = []
    for block in raw.get("blocks", ()):
        if block.get("bbox") is not None and not area.intersects(p.Rect(block["bbox"])):
            continue
        for line in block.get("lines", ()):
            if line.get("bbox") is not None and not area.intersects(p.Rect(line["bbox"])):
                continue
            chars = []
            for span in line.get("spans", ()):
                for char in span.get("chars", ()):
                    bbox = p.Rect(char["bbox"])
                    if area.contains((bbox.tl + bbox.br) / 2):
                        chars.append((char, span))
            if chars:
                result.append((line, chars))
    return result


def _order_selection_entries(entries):
    """Order text lines top-to-bottom, grouping inline glyphs (bullets, superscripts, mixed sizes) on the same row left-to-right."""
    items = [item for item in entries if item[1]]

    def _is_horizontal(item):
        dx, dy = item[0].get('dir', (1, 0))
        return abs(dx) >= abs(dy)

    items.sort(key=lambda item: (
        (item[0]['bbox'][1] + item[0]['bbox'][3]) / 2,
        item[0]['bbox'][0],
    ))
    rows = []
    for item in items:
        box = item[0]['bbox']
        horiz = _is_horizontal(item)
        if rows and horiz and rows[-1]['horiz'] and rows[-1]['band'] == (box[1], box[3]):
            # PDF producers frequently emit one run per word on an exact baseline.
            rows[-1]['items'].append(item)
            continue
        item_h = max(0.0, box[3] - box[1])
        item_mid = (box[1] + box[3]) / 2
        if rows and horiz and rows[-1]['horiz']:
            ry0, ry1 = rows[-1]['band']
            row_h = max(0.0, ry1 - ry0)
            row_mid = (ry0 + ry1) / 2
            overlap = min(box[3], ry1) - max(box[1], ry0)
            min_h = min(item_h, row_h)
            normal_ratio = item_h <= row_h * 2.2 or row_h < 6.0
            center_limit = max(item_h, row_h) * 0.45 if normal_ratio else min_h * 0.5
            if min_h > 0 and overlap >= min_h * 0.45 and abs(item_mid - row_mid) <= center_limit:
                rows[-1]['items'].append(item)
                if item_h > row_h and normal_ratio:
                    rows[-1]['band'] = (box[1], box[3])
                continue
        rows.append({'horiz': horiz, 'band': (box[1], box[3]), 'items': [item]})
    ordered, row_for_line = [], []
    for row in rows:
        row['items'].sort(key=lambda item: (item[0]['bbox'][0], item[0]['bbox'][1]))
        ordered.extend(row['items'])
        row_for_line.extend([row] * len(row['items']))
    return ordered, row_for_line


def _selection_line_at(entries, row_for_line, point):
    """A horizontal line's trailing whitespace belongs to its row within the column."""
    x, y = point
    def proximity(index):
        left, top, right, bottom = entries[index][0]['bbox']
        dx = max(left - x, 0, x - right)
        dy = max(top - y, 0, y - bottom)
        return dx * dx + dy * dy, abs(y - (top + bottom) / 2)

    nearest = min(range(len(entries)), key=proximity)
    anchor_row = row_for_line[nearest]
    if not anchor_row['horiz']:
        return nearest

    # Only treat a gap as a column boundary if there is a neighboring field.
    # Indented lines and short outdented lines can belong to the same column.
    left, _, right, _ = entries[nearest][0]['bbox']
    top, bottom = anchor_row['band']
    gutter = bottom - top
    column_left, column_right = -float('inf'), float('inf')
    for peer, _ in anchor_row['items']:
        x0, _, x1, _ = peer['bbox']
        if x1 + gutter < left:
            column_left = max(column_left, (x1 + left) / 2)
        elif right + gutter < x0:
            column_right = min(column_right, (right + x0) / 2)

    col_bounds = anchor_row.get('col_bounds')
    if col_bounds is not None:
        column_left = max(column_left, col_bounds[0])
        column_right = min(column_right, col_bounds[1])

    def in_column(index):
        x0, _, x1, _ = entries[index][0]['bbox']
        return row_for_line[index]['horiz'] and x0 < column_right and x1 > column_left

    def row_distance(index):
        top, bottom = row_for_line[index]['band']
        x0, y0, x1, y1 = entries[index][0]['bbox']
        # Fragments on the same baseline share a band; choose between them by x.
        return (max(top - y, 0, y - bottom), abs(y - (top + bottom) / 2),
                max(x0 - x, 0, x - x1), abs(y - (y0 + y1) / 2))

    return min((i for i in range(len(entries)) if in_column(i)), key=row_distance)


def _char_bounds(chars):
    boxes = [char['bbox'] for char, _ in chars]
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _selected_text_geometry(raw, entries):
    import pymupdf as p
    lines, area = [], p.Rect()
    for line, chars in entries:
        spans = []
        for _, pairs in groupby(chars, key=lambda item: id(item[1])):
            group = list(pairs)
            spans.append(dict(group[0][1], chars=[char for char, _ in group]))
        bounds = _char_bounds(chars)
        lines.append(dict(line, spans=spans, bbox=bounds))
        area |= p.Rect(bounds)
    return dict(raw, blocks=[dict(type=0, lines=lines)], selection_area=tuple(area)), area


def selection_word(raw, point):
    """Select the word containing the glyph at a point in the text snapshot."""
    import pymupdf as p
    from PyQt6.QtCore import QTextBoundaryFinder

    point = p.Point(point)

    def hits():
        for block in raw.get('blocks', ()):
            if block.get('bbox') is not None and not p.Rect(block['bbox']).contains(point):
                continue
            for line in block.get('lines', ()):
                if not p.Rect(line['bbox']).contains(point):
                    continue
                chars = [(char, span) for span in line.get('spans', ()) for char in span.get('chars', ())]
                for index, (char, _) in enumerate(chars):
                    box = p.Rect(char['bbox'])
                    if box.contains(point) and char['c'].strip():
                        yield abs((box.tl + box.br) / 2 - point), line, chars, index

    hit = min(hits(), key=lambda match: match[0], default=None)
    if hit is None:
        return dict(raw, blocks=[]), p.Rect()
    _, line, chars, index = hit
    text = ''.join(char['c'] for char, _ in chars)
    offsets = [0]
    for char, _ in chars:
        # Qt word boundaries are UTF-16 offsets, and a glyph can contain several characters.
        offsets.append(offsets[-1] + len(char['c'].encode('utf-16-le')) // 2)
    finder = QTextBoundaryFinder(QTextBoundaryFinder.BoundaryType.Word, text)
    finder.setPosition(offsets[index])
    if not finder.isAtBoundary():
        finder.toPreviousBoundary()
    first = bisect_right(offsets, finder.position()) - 1
    last = bisect_left(offsets, finder.toNextBoundary())
    word = chars[first:last]
    if not any(value.isalnum() or value == '_' for char, _ in word for value in char['c']):
        return dict(raw, blocks=[]), p.Rect()
    return _selected_text_geometry(raw, ((line, word),))


def _selection_parts(line, chars):
    """A PDF line can contain several columns, even within a single span."""
    dx, dy = line.get('dir', (1, 0))
    if dx <= 0 or abs(dy) > .1 or 'inline_id' in line or len(chars) < 2:
        yield line, chars
        return
    height = line['bbox'][3] - line['bbox'][1]
    first = 0
    previous = None
    for i, (char, _) in enumerate(chars):
        if char['c'].isspace():
            continue
        if previous is not None:
            gap = char['bbox'][0] - chars[previous][0]['bbox'][2]
            single_space = i - previous == 2 and chars[previous + 1][0]['c'].isspace()
            if gap > (height * 1.6 if single_space else height * .8):
                group = chars[first:previous + 1]
                yield dict(line, bbox=_char_bounds(group)), group
                first = i
        previous = i
    if first:
        chars = chars[first:]
        line = dict(line, bbox=_char_bounds(chars))
    yield line, chars


def _mark_labelled_rows(rows, height, width):
    """Keep list markers and right-aligned contents page numbers with their titles."""
    candidates = []
    for row, parts in rows:
        if len(parts) < 2 or not row['horiz']:
            continue
        (label, title), (number, digits) = parts[0], parts[-1]
        if len(title) <= 8:
            prefix = ''.join(c['c'] for c, _ in title).strip()
            if re.fullmatch(r'\[\w+\]|\d+[.)、]|[•·▪]', prefix):
                row['marker'] = True
        if len(digits) > 6 or number['bbox'][2] - label['bbox'][0] < width * .35:
            continue
        value = ''.join(c['c'] for c, _ in digits).strip()
        if not value.isdecimal():
            continue
        # A separate dotted leader and an optional section number can be
        # individual PDF runs. Ordinary adjacent numeric fields stay separate.
        labels = parts[:-1]
        if len(labels) > 1 and all(c['c'] in '.·… ' for c, _ in labels[-1][1]):
            labels = labels[:-1]
        if row.get('marker'):
            labels = labels[1:]
        if len(labels) != 1:
            continue
        last, chars = labels[-1]
        if number['bbox'][0] - last['bbox'][2] >= 2 * height and any(c['c'].isalpha() for c, _ in chars):
            candidates.append((number['bbox'][2], int(value), row))
    if len(candidates) < 3:
        return
    margin = median(x for x, _, _ in candidates)
    aligned = [(page, row) for x, page, row in candidates if abs(x - margin) <= height * .5]
    if len(aligned) >= 3 and aligned[0][0] < aligned[-1][0] and all(a[0] <= b[0] for a, b in zip(aligned, aligned[1:])):
        for _, row in aligned:
            row['contents'] = True


def _selection_boxes(rows, height):
    """Group nearby OCR words for gutter detection only. Keep original hit boxes."""
    for row, parts in rows:
        boxes = []
        box = parts[0][0]['bbox']
        # A cluster of short words can have wider spaces than a narrow
        # newspaper gutter. Never join full lines solely by their spacing.
        fragmented = len(parts) >= 4 and sum(
            line['bbox'][2] - line['bbox'][0] <= 4 * height for line, _ in parts
        ) > len(parts) / 2
        for i, (line, _) in enumerate(parts[1:], 1):
            other = line['bbox']
            gap = other[0] - box[2]
            if row.get('contents') or (i == 1 and row.get('marker')) or (fragmented and gap < height * 1.6):
                box = (box[0], min(box[1], other[1]), max(box[2], other[2]), max(box[3], other[3]))
            else:
                boxes.append(box)
                box = other
        boxes.append(box)
        yield boxes


def _gutter_runs(rows, edge, height):
    """A spanning line or a large vertical gap separates local sections."""
    min_gutter = height * .55
    run = []
    bottom = -float('inf')
    # If a heading bridges two columns, a third column on the same
    # baseline must not extend that broken gutter through the heading.
    for row in rows:
        crosses = any(b[0] < edge and b[2] > edge - min_gutter for b in row)
        if crosses or row[0][1] > bottom + 3 * height:
            if len(run) >= 3:
                yield run
            run = []
            bottom = -float('inf')
        if not crosses:
            run.extend(row)
            bottom = max(bottom, max(b[3] for b in row))
    if len(run) >= 3:
        yield run


def _selection_gutters(rows, height):
    """Find uninterrupted local gaps. Unlike export, even a sparse neighbour matters."""
    boxes = [box for row in rows for box in row]
    if len(boxes) < 3:
        return
    # OCR margins jitter by fractions of a point. Scan each band of nearby
    # leading edges once, then measure the actual gap inside each local run.
    first = min(b[2] for b in boxes) + height * .55
    next_edge = first
    for edge in sorted({b[0] for b in boxes if b[0] >= first}):
        if edge < next_edge:
            continue
        next_edge = edge + height * .5
        for run in _gutter_runs(rows, edge, height):
            left = [b for b in run if b[0] < edge]
            right = [b for b in run if b[0] >= edge]
            if not left or not right:
                continue
            margin = min(b[0] for b in right)
            if margin >= next_edge:
                continue
            # A lone deeply indented line is only a neighbour if it shares
            # vertical space with another line. Longer columns may be staggered.
            sparse, other = sorted((left, right), key=len)
            top, bottom = min(b[1] for b in sparse), max(b[3] for b in sparse)
            if any(min(bottom, b[3]) - max(top, b[1]) > height * .2 for b in other):
                yield max(b[2] for b in left), min(b[1] for b in run), margin, max(b[3] for b in run)


def _numeric_columns(columns, cuts):
    """Recognize aligned fields before the slower table detector runs on copy."""
    from app.documentlayout import has_numeric_column

    # A missing cell or a short title can leave the columns different lengths.
    # Require at least two shared baselines, counting whole fields as numbers.
    if not has_numeric_column([''.join(char['c'] for char, _ in chars) for _, chars in column]
                              for column in columns):
        return False
    _, rows = _order_selection_entries(part for column in columns for part in column)
    aligned = 0
    for row in {id(row): row for row in rows}.values():
        fields = row['items']
        if any(fields[0][0]['bbox'][2] <= cut <= fields[-1][0]['bbox'][0] for cut in cuts):
            aligned += 1
            if aligned == 2:
                return True
    return False


def _reading_groups(parts, gutters, bounds):
    """Split at uninterrupted gaps first. A local heading only divides its own columns."""
    def center_y(part):
        box = part[0]['bbox']
        return (box[1] + box[3]) / 2

    remaining = parts
    # At each section top use the longest continuous gutter. Shorter gutters
    # belong to one child region, e.g. a two-column story beside a sidebar.
    while remaining and gutters:
        _, top, _, bottom = min(gutters, key=lambda g: (g[1], -g[3]))
        above, band, below = [], [], []
        for part in remaining:
            y = center_y(part)
            if y < top:
                above.append(part)
            elif y <= bottom:
                band.append(part)
            else:
                below.append(part)
        if above:
            yield above, bounds, False

        cuts = sorted({(x0 + x1) / 2 for x0, y0, x1, y1 in gutters if y0 == top and y1 == bottom})
        edges = [bounds[0], *cuts, bounds[1]]
        columns = [[] for _ in edges[1:]]
        for part in band:
            box = part[0]['bbox']
            columns[bisect_right(cuts, (box[0] + box[2]) / 2)].append(part)
        if _numeric_columns(columns, cuts):
            yield band, bounds, True
        else:
            for items, left, right in zip(columns, edges, edges[1:]):
                local = [g for g in gutters if g[1] <= bottom and left < (g[0] + g[2]) / 2 < right]
                yield from _reading_groups(items, local, (left, right))
        remaining = below
        gutters = [(x0, max(y0, bottom), x1, y1) for x0, y0, x1, y1 in gutters if y1 > bottom]
    if remaining:
        yield remaining, bounds, False


def _build_reading_order(parts, gutters, bounds=(-float('inf'), float('inf'))):
    ordered, rows = [], []
    for items, limits, table in _reading_groups(parts, gutters, bounds):
        entries, group_rows = _order_selection_entries(items)
        for row in group_rows:
            row['col_bounds'] = limits
            row['table'] = table
        ordered.extend(entries)
        rows.extend(group_rows)
    return ordered, rows


class SelectionLayout:
    """Prepare the page once so mouse moves only resolve the current range."""
    def __init__(self, raw):
        self.page = _order_selection_entries(
            (line, [(char, span) for span in line.get('spans', ()) for char in span.get('chars', ())])
            for block in raw.get('blocks', ()) for line in block.get('lines', ()))
        rows = [(row, [part for line, chars in row['items'] for part in _selection_parts(line, chars)])
                for row in {id(row): row for row in self.page[1]}.values()]
        self.parts = [part for _, parts in rows for part in parts]
        self.bands = [row['band'] for row, _ in rows]
        height = median(b - t for t, b in self.bands) if rows else 0
        _mark_labelled_rows(rows, height, raw.get('width', 0))
        row_boxes = list(_selection_boxes(rows, height))
        self.gutters = tuple(_selection_gutters(row_boxes, height)) if height > 0 else ()
        # Repeated horizontal rules distinguish a text grid from newspaper
        # columns while the full table analysis is still deferred.
        rules = {}
        for x0, y0, x1, y1 in raw.get('selection_rules', ()):
            rules.setdefault((round(x0), round(x1)), set()).add(round((y0 + y1) / 2))
        self.grids = [(left, min(ys), right, max(ys)) for (left, right), ys in rules.items() if len(ys) >= 3]
        self._reading_order = None
        self.columns = {}

    def _page_reading_order(self):
        if self._reading_order is None:
            self._reading_order = _build_reading_order(self.parts, self.gutters)
        return self._reading_order

    def between(self, start, end, tables=()):
        if not self.gutters:
            return self.page

        def row_y(point):
            # In the margin above or below a line, keep using its section.
            band = min(self.bands, key=lambda band: max(band[0] - point.y, 0, point.y - band[1]))
            return min(band[1], max(band[0], point.y))

        first_y, last_y = sorted((row_y(start), row_y(end)))

        def covers_drag(box, x0, x1):
            return box[0] <= x0 and box[2] >= x1 and box[1] <= first_y and box[3] >= last_y

        left, right = -float('inf'), float('inf')
        top, bottom = -float('inf'), float('inf')
        for x0, y0, x1, y1 in self.gutters:
            if not y0 <= first_y <= last_y <= y1:
                continue
            # Whitespace belongs to the starting column until the pointer
            # actually reaches the other column. Allow starting in the gap too.
            if min(start.x, end.x) <= x0 and max(start.x, end.x) >= x1:
                from app.documentlayout import is_data_table
                if (any(covers_drag(box, x0, x1) for box in self.grids)
                        or any(covers_drag(t.bbox, x0, x1) and is_data_table(t) for t in tables)):
                    return self.page
                return self._page_reading_order()
            anchor = end.x if x0 < start.x < x1 else start.x
            if anchor < (x0 + x1) / 2:
                right = min(right, x0)
            else:
                left = max(left, x1)
            top, bottom = max(top, y0), min(bottom, y1)
        if top == -float('inf'):
            return self._page_reading_order()
        bounds = left, top, right, bottom
        if bounds not in self.columns:
            entries = [(line, chars) for line, chars in self.parts
                       if left <= line['bbox'][0] and line['bbox'][2] <= right
                       and top <= (line['bbox'][1] + line['bbox'][3]) / 2 <= bottom]
            local = [g for g in self.gutters if left < (g[0] + g[2]) / 2 < right
                     and top <= g[1] and g[3] <= bottom]
            if entries and local:
                self.columns[bounds] = _build_reading_order(entries, local, (left, right))
            else:
                self.columns[bounds] = _order_selection_entries(entries) if entries else self._page_reading_order()
        return self.columns[bounds]


def selection_range(raw, start, end, tables=(), *, layout=None):
    """Keep characters between two carets, including complete intermediate lines."""
    import pymupdf as p
    start, end = p.Point(start), p.Point(end)
    boxes = (p.Rect(cell.bbox) for table in tables for cell in table.cells if cell.bbox)
    cell = next((box for box in boxes if box.contains(start) and box.contains(end)), None)
    if cell is not None:
        entries = [(dict(line, bbox=tuple(cell & p.Rect(line['bbox']))), chars)
                   for line, chars in selected_lines(raw, cell)]
        entries, row_for_line = _order_selection_entries(entries)
    else:
        layout = layout or SelectionLayout(raw)
        entries, row_for_line = layout.between(start, end, tables)
    if not entries:
        return dict(raw, blocks=[]), p.Rect()

    def caret(point):
        index = _selection_line_at(entries, row_for_line, point)
        line, chars = entries[index]
        if 'inline_id' in line:
            # Both visual edges identify a logical cursor position, also for RTL runs.
            _, offset = min((abs(x - point.x), i + edge)
                            for i, (char, _) in enumerate(chars) for edge, x in enumerate(char['carets']))
            return index, offset
        dx, dy = line.get('dir', (1, 0))
        offset = 0
        for char, _ in chars:
            x0, y0, x1, y1 = char['bbox']
            offset += (x0 + x1 - 2 * point.x) * dx + (y0 + y1 - 2 * point.y) * dy < 0
        return index, offset

    first, last = sorted((caret(start), caret(end)))
    if first[0] != last[0] and first[1] == len(entries[first[0]][1]) and last[1] == 0:
        # On a quarter-turned page the diagonal around two whole lines can
        # land after the first line and before the last in logical text order.
        enclosed = p.Rect(start, end).normalize()
        if all(enclosed.contains(p.Rect(entries[i][0]['bbox'])) for i in (first[0], last[0])):
            first, last = (first[0], 0), (last[0], len(entries[last[0]][1]))
    selected, rows = [], []
    for index in range(first[0], last[0] + 1):
        line, chars = entries[index]
        chars = chars[first[1] if index == first[0] else 0:last[1] if index == last[0] else len(chars)]
        if chars:
            selected.append((line, chars))
            rows.append(row_for_line[index])
    result, area = _selected_text_geometry(raw, selected)
    if (cell is None and rows and not raw.get('inline_view')
            and (entries is not layout.page[0] or any(row.get('contents') or row.get('marker') for row in rows))
            and all(row['horiz'] for row in rows)):
        # This range already has a reading order. Re-inferring columns from a
        # clipped subset can separate words or put all page numbers at the end.
        result['flow_text'] = _selection_flow_text(result['blocks'][0]['lines'], rows)
        if any(row.get('table') or row.get('col_bounds') != rows[0].get('col_bounds') for row in rows):
            result['cross_column'] = True
    return result, area


def _selection_flow_text(lines, rows):
    pieces = []
    previous = None
    for line, row in zip(lines, rows):
        if previous is not None:
            if previous is not row:
                pieces.append('\n')
            else:
                gap = line['bbox'][0] - right
                size = line['spans'][0].get('size', 11)
                if gap > size * .2:
                    pieces.append('\t' if gap > size * 2 else ' ')
        pieces.append(''.join(c['c'] for s in line['spans'] for c in s['chars']))
        previous, right = row, line['bbox'][2]
    return ''.join(pieces)


def _text_band(span, bounds):
    """按基线分配一个字号的高度，去掉字体框里额外的行距。"""
    x0, top, x1, bottom = bounds
    size = span.get('size', 0)
    origin = span.get('origin')
    ascent, descent = span.get('ascender', 0), span.get('descender', 0)
    if not (origin and size > 0 and ascent > 0 > descent and top <= origin[1] <= bottom):
        return bounds
    # 上下各留少量余量。已紧贴文字的 OCR 框、异常字体度量不再压缩。
    baseline = origin[1]
    above = size * ascent / (ascent - descent)
    y0 = max(top, baseline - above - size * .03)
    y1 = min(bottom, baseline + size - above + size * .03)
    return (x0, y0, x1, y1) if y1 - y0 >= size else bounds


def _append_text_band(quads, bounds):
    x0, y0, x1, y1 = bounds
    if quads:
        a, b, c, d = quads[-1]
        # 紧排的上下两行只平分重叠的边缘，避免叠色。保留同一行的
        # 上下标、不同栏和斜排文字各自的原边界。
        overlap = c[1] - y0
        if (a[1] == b[1] and c[1] == d[1] and a[0] == c[0] and b[0] == d[0]
                and max(a[0], x0) < min(b[0], x1)
                and 0 < overlap <= .25 * min(c[1] - a[1], y1 - y0)):
            y0 += overlap / 2
            quads[-1] = (a, b, (c[0], y0), (d[0], y0))
    quads.append(((x0, y0), (x1, y0), (x0, y1), (x1, y1)))


def selection_quads(raw, rectangle):
    import pymupdf as p
    quads = []
    if not raw.get('inline_view') and raw.get('selection_area') == tuple(rectangle):
        # 拖选已经裁好字符范围，直接使用选区内的行，避免重新扫描整页。
        lines = raw['blocks'][0]['lines']
        if all(line.get('dir') == (1, 0) and not line.get('wmode') and len(line['spans']) == 1 for line in lines):
            for line in lines:
                _append_text_band(quads, _text_band(line['spans'][0], line['bbox']))
            return tuple(quads)
    for line, chars in selected_lines(raw, rectangle):
        if raw.get('inline_view'):
            quads.extend(tuple(tuple(pt) for pt in p.Rect(char['bbox']).quad) for char, _ in chars)
            continue
        # One continuous band per line avoids overlapping round caps per glyph.
        if line.get('dir') == (1, 0) and not line.get('wmode'):
            # 上下标和混排字号分别计算基线，再合并为同一个色带。
            bands = [_text_band(span, _char_bounds(group))
                     for span, group in groupby(chars, key=lambda item: item[1])]
            _append_text_band(quads, (min(b[0] for b in bands), min(b[1] for b in bands),
                                      max(b[2] for b in bands), max(b[3] for b in bands)))
            continue
        spans = []
        for _, group in groupby(chars, key=lambda item: id(item[1])):
            selected = list(group)
            span = selected[0][1]
            quad = p.recover_span_quad(line["dir"], span, [item[0] for item in selected])
            spans.append(dict(span, bbox=tuple(quad.rect)))
        quad = p.recover_line_quad(line, spans=spans)
        quads.append(tuple(tuple(point) for point in quad))
    return tuple(quads)


def replacement_font(page, text, preferred="", flags=0):
    import pymupdf as p
    from app.systemfonts import installed_font_buffer, font_face
    _, wanted_bold, wanted_italic = font_face(preferred, flags)
    # insert_font reuses an existing resource name even when its font buffer
    # differs. A saved subset may contain none of the replacement's glyphs.
    resources = {item[4] for item in page.get_fonts()}

    def unused_name(base):
        name, suffix = base, 1
        while name in resources:
            name = f"{base}_{suffix}"
            suffix += 1
        return name

    for xref, _, _, name, _, *_ in page.get_fonts():
        original_name = name.split("+")[-1]
        preferred_name = preferred.split("+")[-1]
        if original_name != preferred_name and not original_name.startswith(preferred_name):
            continue
        _, _, _, buffer = page.parent.extract_font(xref)
        if buffer:
            try:
                font = p.Font(fontbuffer=buffer)
                if (bool(font.is_bold) == wanted_bold and bool(font.is_italic) == wanted_italic
                        and all(font.has_glyph(ord(c)) for c in text)):
                    return font, unused_name(f"ZhiXuReplace{xref}"), buffer
            except Exception:
                pass  # An unsupported source font may still use the built-in fallback.
    alias = p.Base14_fontdict.get(preferred.lower(), preferred) if preferred else "Helvetica"
    if alias in p.Base14_fontdict.values():
        font = p.Font(fontname=alias)
        if all(font.has_glyph(ord(c)) for c in text):
            return font, alias, None
    # Saved subsets often omit the new characters. Prefer the same full installed
    # face before falling back to the built-in Chinese font.
    buffer = installed_font_buffer(preferred, flags)
    if buffer:
        try:
            font = p.Font(fontbuffer=buffer)
            _, bold, italic = font_face(preferred, flags)
            if (bool(font.is_bold) == bold and bool(font.is_italic) == italic
                    and all(font.has_glyph(ord(c)) for c in text)):
                return font, unused_name("ZhiXuSystem"), buffer
        except Exception:
            pass  # Unreadable or unsupported installed faces still use the safe fallback.
    font = p.Font("cjk")
    if not all(font.has_glyph(ord(c)) for c in text):
        raise ValueError("内置字体缺少所需字形，请改用 Word 编辑。")
    return font, unused_name("ZhiXuCJK"), cjk_font_buffer()


def available_right_boundary(page, raw, area, selected):
    import pymupdf as p
    max_right = page.rect.x1 - 12
    y_min = area.y0 - 2
    y_max = area.y1 + 2

    # 1. 检查右侧其他文字
    for block in raw.get("blocks", ()):
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                for char in span.get("chars", ()):
                    bbox = p.Rect(char["bbox"])
                    if bbox.y1 > y_min and bbox.y0 < y_max:
                        if (tuple(char["origin"]), char["c"]) not in selected:
                            if bbox.x0 >= area.x1 - 1 and bbox.x0 < max_right:
                                max_right = bbox.x0 - 3

    # 2. 检查右侧图片
    for info in page.get_image_info():
        ibox = p.Rect(info["bbox"])
        if ibox.y1 > y_min and ibox.y0 < y_max and ibox.x0 >= area.x1 - 1:
            if ibox.x0 < max_right:
                max_right = ibox.x0 - 3

    # 3. 检查右侧垂直边框或表格线
    for drawing in page.get_drawings():
        d_rect = p.Rect(drawing.get("rect", (0, 0, 0, 0)))
        if d_rect.y1 > y_min and d_rect.y0 < y_max:
            for item in drawing.get("items", ()):
                kind = item[0]
                if kind == "l":
                    p1, p2 = item[1], item[2]
                    if abs(p1.x - p2.x) < 2 and min(p1.y, p2.y) <= y_max and max(p1.y, p2.y) >= y_min:
                        line_x = (p1.x + p2.x) / 2
                        if line_x >= area.x1 - 0.5 and line_x < max_right:
                            max_right = line_x - 3
                elif kind == "re":
                    r = item[1]
                    if r.y1 >= y_min and r.y0 <= y_max:
                        if r.x1 >= area.x1 - 0.5 and r.x1 < max_right:
                            max_right = r.x1 - 3
                        if r.x0 >= area.x1 - 0.5 and r.x0 < max_right:
                            max_right = r.x0 - 3

    return max(area.x1, max_right)


def _replacement_runs(chars, text):
    """Match unchanged characters; new characters inherit a nearby source style."""
    original = ''.join(char['c'] for char, _ in chars)
    indices = []
    for tag, i, j, start, end in SequenceMatcher(None, original, text, autojunk=False).get_opcodes():
        if tag == 'equal':
            indices.extend(range(i, j))
        elif tag == 'insert':
            indices.extend([max(0, i - 1)] * (end - start))
        elif tag == 'replace':
            indices.extend(i + offset * (j - i) // (end - start) for offset in range(end - start))
    previous = None
    for _, group in groupby(zip(text, indices), key=lambda item: (
            id(chars[item[1]][1]), chars[item[1]][0]['origin'][1])):
        items = list(group)
        first, last = items[0][1], items[-1][1]
        char, span = chars[first]
        gap = 0
        if previous is not None and first == previous + 1:
            gap = max(0, char['origin'][0] - chars[previous][0]['bbox'][2])
        yield ''.join(item[0] for item in items), span, char['origin'][1], gap
        previous = last


def _styled_replacement_span(span, style):
    from app.systemfonts import font_face
    result = dict(span)
    if any(key in style for key in ('font', 'bold', 'italic')):
        family, bold, italic = font_face(span['font'], span.get('flags', 0))
        family = style.get('font', family)
        bold, italic = style.get('bold', bold), style.get('italic', italic)
        # PDF's standard families have their own italic face names.
        family = 'Times' if family == 'Times-Roman' else family
        suffix = ('Bold' if bold else '') + (('Oblique' if family in ('Helvetica', 'Courier') else 'Italic') if italic else '')
        result['font'] = family + ('-' + suffix if suffix else '-Roman' if family == 'Times' else '')
        result['flags'] = (span.get('flags', 0) & ~18) | (16 if bold else 0) | (2 if italic else 0)
    result['size'] = style.get('fontsize', span['size'])
    return result


def _hidden_source_span(span):
    return (span.get('alpha', 255) == 0 or span.get('type') == 3 or span.get('opacity', 1) == 0
            or span.get('font', '').split('+')[-1] == 'GlyphLessFont')


def has_visible_replacement_text(raw):
    return any(span.get('chars') and not _hidden_source_span(span)
               for block in raw.get('blocks', ()) for line in block.get('lines', ())
               for span in line.get('spans', ()))


class InvalidReplacementSelection(ValueError):
    """The selection needs to be narrowed to a single horizontal text line."""


class ScannedOcrText(ValueError):
    """A scanned image covers hidden OCR text that cannot be replaced."""


def replacement_source(page, rectangle, raw):
    """Check the source before opening the editor and again before replacing text."""
    import pymupdf as p
    single_line_hint = tr('仅支持一行横排可见文字，请缩小选择范围。复杂内容可转 Word 编辑。')
    lines = selected_lines(raw, rectangle)
    # Reject an invalid selection before inspecting background images or hidden text.
    if len(lines) != 1 or tuple(lines[0][0]['dir']) != (1.0, 0.0):
        raise InvalidReplacementSelection(single_line_hint)
    chars = [item for _, line_chars in lines for item in line_chars]
    area = p.Rect()
    for char, _ in chars:
        area |= p.Rect(char["bbox"])
    hidden = any(_hidden_source_span(span) for _, span in chars)
    if any(area.intersects(p.Rect(info['bbox'])) for info in page.get_image_info()):
        if hidden:
            raise ScannedOcrText(tr('扫描图片上的文字无法直接修改。OCR 识别文字可用于搜索和复制。要修改正文，请使用「转换 → PDF 转 Word」。只需补充说明时，可用「文本框」。'))
        raise ValueError(tr('所选文字与图片重叠，无法安全原地修改。可通过「转换 → PDF 转 Word」编辑，或用「文本框」添加说明。'))
    if hidden or any(_hidden_source_span(span) and any(area.intersects(p.Rect(char[3])) for char in span['chars'])
                     for span in page.get_texttrace()):
        raise ValueError(tr('选区含隐藏文字，无法直接修改。可通过「转换 → PDF 转 Word」编辑，或用「文本框」添加说明。'))
    selected = {(tuple(char["origin"]), char["c"]) for char, _ in chars}
    for block in raw.get("blocks", ()):
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                for char in span.get("chars", ()):
                    overlap = p.Rect(char["bbox"]) & area
                    if overlap.get_area() > .01 and (tuple(char["origin"]), char["c"]) not in selected:
                        raise ValueError("选区与其他文字重叠，不能安全修改。")
    if any(a.type[0] == p.PDF_ANNOT_REDACT for a in iter_annotations(page)):
        raise ValueError("该页存在待应用的涂黑批注，不能自动执行文字修正。")
    if any(area.intersects(widget.rect) for widget in (page.widgets() or ())):
        raise ValueError("选区与表单重叠，不能安全修改。")
    if any(area.intersects(p.Rect(link["from"]) * page.derotation_matrix) or area.intersects(p.Rect(link["from"])) for link in page.get_links()):
        raise ValueError("选区与链接重叠，不能安全修改。")
    return area, chars, selected


def prepare_replacement(page, rectangle, text, raw=None, *, style=None):
    import pymupdf as p
    if not text.strip() or "\n" in text or "\r" in text:
        raise ValueError("请输入一行非空文字。")
    style = dict(style or {})
    if (set(style) - {'font', 'fontsize', 'bold', 'italic', 'color'}
            or 'font' in style and (not isinstance(style['font'], str) or not style['font'].strip() or len(style['font']) > 128)
            or 'fontsize' in style and (not isinstance(style['fontsize'], (int, float)) or not 6 <= style['fontsize'] <= 144)
            or any(key in style and not isinstance(style[key], bool) for key in ('bold', 'italic'))
            or 'color' in style and (not isinstance(style['color'], (tuple, list)) or len(style['color']) != 3
                or not all(isinstance(c, (int, float)) and 0 <= c <= 1 for c in style['color']))):
        raise ValueError('文字样式无效：请选择字体，字号须为 6～144 pt。')
    if 'color' in style:
        style['color'] = tuple(style['color'])
    raw = raw or snapshot_page(page)['raw']
    area, chars, selected = replacement_source(page, rectangle, raw)
    first = chars[0][1]
    mixed = any((span['font'], span['size'], span['color'], span.get('flags', 0), char['origin'][1]) !=
                (first['font'], first['size'], first['color'], first.get('flags', 0), chars[0][0]['origin'][1])
                for char, span in chars)
    from app.systemfonts import font_face
    max_right = available_right_boundary(page, raw, area, selected)
    available_width = max(area.width, max_right - area.x0)
    segments = list(_replacement_runs(chars, text)) if mixed else [(text, first, chars[0][0]['origin'][1], 0)]
    if style:
        segments = [(value, _styled_replacement_span(span, style), baseline, gap)
                    for value, span, baseline, gap in segments]
    fonts = [replacement_font(page, value, span['font'], span.get('flags', 0)) for value, span, _, _ in segments]
    needed_width = sum(gap + font.text_length(value, fontsize=span['size'])
                       for (value, span, _, gap), (font, _, _) in zip(segments, fonts))
    scale = 1
    if needed_width > available_width + 0.5:
        scale = available_width / needed_width
        if style or scale < 0.85:
            raise ValueError(f"新文字超出可用空间宽度（可用约 {int(available_width)} pt，需要约 {int(needed_width)} pt），请缩短文字或转 Word 编辑。")
    runs, fallback = [], False
    x = chars[0][0]['origin'][0]
    for (value, span, baseline, gap), (font, font_name, _) in zip(segments, fonts):
        original_family = font_face(span['font'])[0].replace(' ', '').casefold()
        replacement_family = font_face(font.name)[0].replace(' ', '').casefold()
        fallback |= font_name.startswith('ZhiXuCJK') and original_family != replacement_family
        band = p.Rect(span['bbox']) if mixed else area
        target_size = span['size'] if style else min(
            span['size'] * scale,
            (baseline - band.y0 + 2) / font.ascender if font.ascender > 0 else span['size'],
            (band.y1 + 2 - baseline) / -font.descender if font.descender < 0 else span['size'],
        )
        if target_size < span['size'] * 0.85:
            raise ValueError("替换字体超出原文字高度，请转 Word 编辑。")
        x += gap * scale
        rgb = tuple(((span['color'] >> shift) & 255) / 255 for shift in (16, 8, 0))
        rgb = style.get('color', rgb)
        runs.append(tuple(dict(text=value, font=span['font'], font_size=target_size,
                               font_flags=span.get('flags', 0), origin=(x, baseline), color=rgb).items()))
        x += font.text_length(value, fontsize=target_size)
    head = dict(runs[0])
    details = (
        ('font', head['font']), ('font_size', head['font_size']), ('origin', head['origin']),
        ("old_text", "".join(c["c"] for c, _ in chars)),
        ('font_flags', head['font_flags']), ('font_fallback', fallback),
    )
    if style:
        # A user-selected larger face may extend beyond the old line's band.
        # Check its actual bounds before removing the old text.
        bounds = page.rect * page.derotation_matrix
        for run, (font, _, _) in zip(runs, fonts):
            run = dict(run)
            x, y = run['origin']
            box = p.Rect(x, y - font.ascender * run['font_size'],
                         x + font.text_length(run['text'], fontsize=run['font_size']),
                         y - font.descender * run['font_size'])
            if not bounds.contains(box):
                raise ValueError('所选字体或字号超出页面范围，请缩小字号。')
            for block in raw.get('blocks', ()):
                for line in block.get('lines', ()):
                    for span in line.get('spans', ()):
                        for char in span.get('chars', ()):
                            if ((tuple(char['origin']), char['c']) not in selected
                                    and (box & p.Rect(char['bbox'])).get_area() > .01):
                                raise ValueError('所选字体或字号与其他文字重叠，请缩小字号。')
            obstacles = [p.Rect(info['bbox']) for info in page.get_image_info()]
            obstacles += [widget.rect for widget in (page.widgets() or ())]
            obstacles += [p.Rect(link['from']) * page.derotation_matrix for link in page.get_links()]
            if any(box.intersects(obstacle) for obstacle in obstacles):
                raise ValueError('所选字体或字号与图片、表单或链接重叠，请缩小字号。')
        details += (('style', tuple(style.items())),)
    if mixed or style:
        details += (('runs', tuple(runs)),)
    return PageEdit('replace', tuple(area), text=text, color=head['color'], details=details)


def _write_replacement(page, edit, details):
    """Remove the old text and write the replacement; raise unless the write verifies."""
    import pymupdf as p
    runs = [dict(run) for run in details['runs']] if 'runs' in details else [dict(details, text=edit.text, color=edit.color)]
    resources, subset = [], False
    for run in runs:
        _, name, buffer = replacement_font(page, run['text'], run['font'], run.get('font_flags', 0))
        page.insert_font(fontname=name, fontbuffer=buffer)
        resources.append((name, buffer))
        subset |= buffer is not None
    page.add_redact_annot(p.Rect(edit.points), fill=False, cross_out=False)
    page.apply_redactions(images=p.PDF_REDACT_IMAGE_NONE, graphics=p.PDF_REDACT_LINE_ART_NONE, text=p.PDF_REDACT_TEXT_REMOVE)
    for run, (name, buffer) in zip(runs, resources):
        # Redaction drops unused font resources, including those reserved above.
        page.insert_font(fontname=name, fontbuffer=buffer)
        written = page.insert_text(run['origin'], run['text'], fontname=name,
                                   fontsize=run['font_size'], color=run['color'])
        traces = page.get_texttrace()
        # Some embedded fonts map the shared space glyph to U+00A0 on extraction.
        actual = ''.join(chr(char[0]) for char in traces[-1]['chars']) if traces else ''
        if (written != 1 or not traces or traces[-1]['type'] != 0
                or traces[-1]['opacity'] <= 0
                or actual.replace('\u00a0', ' ') != run['text'].replace('\u00a0', ' ')):
            raise ValueError("新文字未完整写入，本次修改未应用，原文已保留。请重新输入或转 Word 编辑。")
    return subset


def _apply_arrow_style_change(page, annot, edit, changes):
    from app.arrows import ENDS, dash_pattern, read_style, update_appearance
    if not read_style(annot):
        raise ValueError('要修改的箭头已不存在。')
    doc, xref = page.parent, annot.xref
    ap_kind, ap_ref = doc.xref_get_key(xref, 'AP/N')
    compact = False
    if ap_kind == 'xref':
        old = int(ap_ref.split()[0])
        if doc.xref_is_stream(old):
            compact = doc.xref_stream(old).startswith((b'q\n\n1 J 1 j\n', b'q\n/H gs\n1 J 1 j\n'))
            # MuPDF updates an existing appearance in place. Neither an indirect
            # appearance dictionary nor its normal stream is necessarily private.
            kind, value = doc.xref_get_key(xref, 'AP')
            if kind == 'xref':
                doc.xref_set_key(xref, 'AP', doc.xref_object(int(value.split()[0])))
            private = doc.get_new_xref()
            doc.update_object(private, '<<>>')
            doc.xref_copy(old, private)
            doc.xref_set_key(xref, 'AP/N', f'{private} 0 R')
    colors = annot.colors
    if changes.get('color'):
        annot.set_colors(stroke=edit.color,
                         fill=edit.color if colors['fill'] and colors['fill'] == colors['stroke'] else None)
    if 'head' in changes:
        ends = ENDS[changes['head']]
        annot.set_line_ends(*ends)
        if 'filled' in changes['head'] and not colors['fill']:
            annot.set_colors(fill=annot.colors['stroke'] or (0,))
    if 'line' in changes or changes.get('width'):
        width = edit.width if changes.get('width') else annot.border['width']
        kind, value = doc.xref_get_key(xref, 'BS')
        if kind == 'xref':  # A shared border dictionary must not change other annotations.
            doc.xref_set_key(xref, 'BS', doc.xref_object(int(value.split()[0])))
        if changes.get('width') or kind == 'null' and width >= 0:
            doc.xref_set_key(xref, 'BS/W', str(width))
        if 'line' in changes:
            dashes = dash_pattern(changes['line'], width if width >= 0 else 1)
            border_kind, border = doc.xref_get_key(xref, 'Border')
            if border_kind == 'array' and '[' in border[1:]:
                # Remove only the legacy dash array, not the corner radii or width.
                doc.xref_set_key(xref, 'Border', border[0] + border[1:].split('[', 1)[0].rstrip() + ']')
            doc.xref_set_key(xref, 'BS/S', '/D' if dashes else '/S')
            doc.xref_set_key(xref, 'BS/D', '[' + ' '.join(map(str, dashes)) + ']' if dashes else 'null')
    # The native appearance respects external arrow metadata (e.g. leader lines and captions).
    annot.update()
    if compact:
        update_appearance(page, annot)


def apply_edits(page, edits, *, transforms=None):
    import pymupdf as p
    from app.arrows import read_style, set_style, update_appearance
    subset = False
    for identifier, annot in identified_annotations(page):
        if identifier != annot.info["id"]:
            page.parent.xref_set_key(annot.xref, "NM", p.get_pdf_str(identifier))
    for edit in edits:
        if edit.kind == 'color_cleanup':
            from app.colorcleanup import apply_cleanup
            apply_cleanup(page, edit)
            continue
        if edit.kind in ('seam_stamp', 'seam_remove'):
            from app.seamstamp import apply_seam
            apply_seam(page, edit)
            continue
        if edit.kind == 'page_geometry':
            from app.pagegeometry import apply_geometry
            matrix = apply_geometry(page, edit)
            if transforms is not None:
                transforms.append(matrix)
            continue
        if edit.kind == "mosaic":
            from app.mosaic import apply_mosaic
            apply_mosaic(page, edit)
            continue
        if edit.kind in ('image', 'image_update', 'image_delete'):
            from app.pdfimages import apply_image
            apply_image(page, edit)
            continue
        if not all(math.isfinite(float(v)) for v in (*edit.color, edit.width)) or len(edit.color) != 3 or not all(0 <= c <= 1 for c in edit.color) or not .1 <= edit.width <= 30:
            raise ValueError("批注颜色或线宽无效。")
        if edit.kind in ("freetext", "freetext_update"):
            from app.pdfmarks import add_text_box
            subset |= add_text_box(page, edit)
            continue
        if edit.kind in ("watermark", "watermark_update"):
            from app.pdfmarks import add_watermark
            add_watermark(page, edit)
            continue
        if edit.kind == "watermark_remove":
            from app.pdfmarks import remove_watermarks
            remove_watermarks(page, edit.annotation_id)
            continue
        if edit.kind == "replace":
            details = dict(edit.details)
            # Recheck the private output before removing any text.
            prepared = prepare_replacement(page, edit.points, edit.text, style=dict(details.get('style', ())))
            if dict(prepared.details)["old_text"] != details["old_text"]:
                raise ValueError("选区文字已发生变化，未应用修正。")
            # 先在草稿页完整演练一遍：写入校验失败绝不能以原文被删为代价。
            rehearsal = p.open()
            try:
                rehearsal.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
                _write_replacement(rehearsal[0], edit, details)
            finally:
                rehearsal.close()
            subset |= _write_replacement(page, edit, details)
            continue
        if edit.kind in ("delete", "style", "note_text", "move"):
            annot = next((a for a in iter_annotations(page) if a.info.get("id") == edit.annotation_id), None)
            if annot is None:
                raise ValueError("要修改的批注已不存在。")
            from app.pdfmarks import is_watermark
            from app.pdfimages import image_settings
            if image_settings(page, annot) is not None:
                raise ValueError('插入的图片请使用图片工具调整或删除。')
            if is_watermark(page, annot):
                raise ValueError(tr('水印请在「工具 → 水印」中选择后调整或删除。'))
            if edit.kind == "delete":
                page.delete_annot(annot)
                continue
            if edit.kind == 'note_text':
                page.parent.xref_set_key(annot.xref, 'Contents', p.get_pdf_str(edit.text))
                continue
            if edit.kind == 'style' and (changes := dict(edit.details)).get('partial'):
                _apply_arrow_style_change(page, annot, edit, changes)
                continue
            if edit.kind == 'move':
                new_pt = p.Point(edit.points[0])
                if not all(math.isfinite(v) for v in new_pt):
                    raise ValueError("批注位置无效。")
                if annot.type[0] == p.PDF_ANNOT_LINE:
                    from app.arrows import move_line
                    move_line(page, annot, new_pt)
                    continue
                if annot.type[0] == p.PDF_ANNOT_FREE_TEXT:
                    from app.pdfmarks import move_text_box
                    move_text_box(page, annot, new_pt)
                    continue
                r = annot.rect
                if annot.set_rect(p.Rect(new_pt.x, new_pt.y, new_pt.x + r.width, new_pt.y + r.height)) is False:
                    raise ValueError("当前批注无法移动，本次修改未应用。")
            else:
                annot.set_colors(stroke=edit.color)
                style = read_style(annot)
                if style:
                    set_style(annot, {**style, **dict(edit.details)}, edit.width, edit.color)
                else:
                    annot.set_border(width=edit.width)
            annot.update()
            update_appearance(page, annot)
            continue
        if edit.kind in ("highlight", "underline"):
            quads = [p.Quad(quad) for quad in edit.points]
            if not quads:
                raise ValueError("选区没有可高亮的文字。")
            annot = page.add_highlight_annot(quads) if edit.kind == "highlight" else page.add_underline_annot(quads)
        elif edit.kind == "note":
            annot = page.add_text_annot(edit.points[0], edit.text)
        elif edit.kind == "ink":
            if len(edit.points) < 2:
                raise ValueError("画笔至少需要两个不同的点。")
            annot = page.add_ink_annot([list(edit.points)])
        elif edit.kind in ("rect", "ellipse"):
            area = p.Rect(edit.points)
            if area.is_empty:
                raise ValueError("请拖出一个有效的标注范围。")
            annot = page.add_rect_annot(area) if edit.kind == "rect" else page.add_circle_annot(area)
        elif edit.kind == "arrow":
            annot = page.add_line_annot(*edit.points)
            set_style(annot, dict(edit.details), edit.width, edit.color)
        else:
            raise ValueError("不支持的编辑类型。")
        annot.set_colors(stroke=edit.color)
        if edit.kind not in ("highlight", "underline", "arrow"):
            annot.set_border(width=edit.width)
        if edit.kind == "highlight":
            # 原生高亮使用正片叠底。深色自定义笔降低浓度，避免盖住黑字。
            r, g, b = edit.color
            brightness = .299 * r + .587 * g + .114 * b
            annot.set_opacity(min(.70, .48 + brightness * .7))
        else:
            annot.set_opacity(1)
        if edit.annotation_id:
            reserved = {identifier for xref, _, identifier in page.annot_xrefs() if xref != annot.xref}
            identifier = available_annotation_id(edit.annotation_id, reserved)
            page.parent.xref_set_key(annot.xref, "NM", p.get_pdf_str(identifier))
        annot.update()
        if edit.kind == "arrow":
            update_appearance(page, annot)
    return subset


def apply_outline(doc, pages, entries, warnings, *, transforms=None):
    import pymupdf as p
    targets = {ref.page_id: index for index, ref in reversed(list(enumerate(pages)))}
    rows, actions = [], []
    for entry in entries:
        index = targets.get(entry.target_id)
        destination = dict(entry.destination)
        kind = destination.get("kind", p.LINK_GOTO)
        if kind == p.LINK_GOTO and index is None:
            warnings.append(f"书签「{entry.title}」目标页已删除，保留标题并取消跳转。")
            kind = p.LINK_NONE
        if not destination and index is not None:
            rows.append([entry.level, entry.title, index + 1])
            actions.append(None)
        else:
            destination["kind"] = kind
            destination["page"] = index if index is not None else -1
            if "to" in destination:
                destination["to"] = p.Point(destination["to"])
                if transforms and index in transforms:
                    destination['to'] *= transforms[index]
            style = dict(destination)
            style.pop("to", None)
            style["kind"] = p.LINK_NONE
            rows.append([entry.level, entry.title, index + 1 if index is not None else -1, style])
            actions.append((index, destination))
    doc.set_toc(rows, collapse=0)
    for row, action in zip(doc.get_toc(False), actions):
        if action is None:
            continue
        index, destination = action
        serialized = p.utils.getDestStr(doc.page_xref(index) if index is not None else 0, destination)
        if serialized.startswith("/A"):
            doc.xref_set_key(row[3]["xref"], "A", serialized[2:])
