"""Compatibility policy for configurations saved before extraction modes were introduced.

Keep historical text conventions here. New fields use naming_extract and never
infer roles from the output key or a document title.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from dataclasses import dataclass

from app.ocr.naming_layout import Line
from app.ocr.naming_rules import _DATE, _clean, _value
from app.ocr.naming_extract import Candidate as _Candidate, _strip_bullet


_preset = json.loads(Path(__file__).with_name('naming_legacy.json').read_text(encoding='utf-8'))
_rules = {key: re.compile(pattern) for key, pattern in _preset['patterns'].items()}


def date_aliases(field):
    return tuple(_preset['dateAliases']) if field.legacy and field.kind == 'date' else ()


def _right_edge_fragment(field, line):
    """A short fragment starting on the right and cut by the edge of a multi-value box."""
    return field.multiple and any(
        page in (0, line.page) and top <= line.y <= bottom
        and (left+right)/2 < line.left < right < line.right
        for page, left, top, right, bottom in field.regions)


def _clipped_peer(field, label, neighbor):
    return not label.rstrip().endswith((':', '：')) and _right_edge_fragment(field, neighbor)


def _other_headers(profile, field):
    return set(profile.headers).union(a.rstrip(' :') for f in profile.fields if f != field for a in f.anchors)


def _is_header(label, peers):
    label = label.rstrip(' :：')
    base = _rules['HEADER_UNIT'].sub('', label)
    return bool(label in peers or base in peers or _rules['HEADERS'].fullmatch(base)
                or _rules['PRICE_LABEL'].fullmatch(base) or _rules['COLUMN_TITLE'].fullmatch(base))


def _labeled_line(text):
    """Check the first colon only. A ratio in a later clause doesn't change the label."""
    match = _rules['LABELED_LINE'].match(text)
    if not match:
        return False
    left = text[:match.end()-1].rstrip()
    right = text[match.end():].lstrip()
    if left[-1].isdigit() and right[:1].isdigit():
        return False
    if re.search(r'(?<![a-zA-Z])[a-zA-Z]$', left) and re.match(r'[a-zA-Z](?![a-zA-Z])', right):
        return False
    return True


def _aligned_values(field, header, row, peers):
    return any(v.page == header.page and field.contains(v) and v.left < header.right and header.left < v.right
               and not _is_header(v.text, peers) and not _rules['TOTAL'].match(v.text) and not _rules['NOTE'].match(v.text)
               and not _labeled_line(v.text) and _value(field, v.text) for v in row)


def _column_header(field, table, index, i, peers):
    row = table[index]
    header = row[i]
    if len(row) == 1:
        return field.multiple
    if header.text.rstrip().endswith((':', '：')):
        return False
    # In a horizontal form the other labels on the same line must not
    # displace the value immediately following a scalar label.
    if not field.multiple:
        return all(_is_header(v.text, peers) for v in row if v != header)
    # A neighboring label/value pair can be on either side of this pair.
    if i+1 < len(row) and not _is_header(row[i+1].text, peers):
        if any(0 <= j < len(row)-1 and _is_header(row[j].text, peers)
               and not _is_header(row[j+1].text, peers) for j in (i-2, i+2)):
            return False
    if any(_is_header(v.text, peers) for v in row if v != header):
        return True
    if not field.bound_column:
        return False
    # A clipped peer can be confirmed by one aligned cell. With an unknown
    # intact peer require two rows, or cells underneath both headings.
    clipped = i+1 < len(row) and _clipped_peer(field, header.text, row[i+1])
    for count, below in enumerate(table[index+1:index+3], 1):
        if not _aligned_values(field, header, below, peers):
            return False
        if count == 2 or (clipped and below[0].y-header.y < .08) or any(
                v.left < peer.right and peer.left < v.right and not (v.left < header.right and header.left < v.right)
                for peer in row if peer != header for v in below):
            return True
    return False


def _heading(label, anchors, peers):
    """Return the match and the character span of the configured heading."""
    if label in anchors:
        return 'exact', 0, len(label)
    if ':' in label or '：' in label or label in peers:
        return None
    # Qualifiers describe a heading, not an inline field value. An explicitly
    # configured full label still wins over any inferred interpretation.
    if _rules['HEADER_UNIT'].sub('', label) in anchors:
        return 'compound', 0, len(label)
    parts = re.split(r'\s*[/／、|]\s*', label)
    if len(parts) > 1 and parts[0] in anchors and all(_is_header(p, peers) for p in parts[1:]):
        return 'compound', 0, len(label)
    for anchor in anchors:
        start = label.find(anchor)
        if start < 0:
            continue
        end = start + len(anchor)
        prefix, suffix = label[:start].rstrip(' |/、'), label[end:].lstrip(' |/')
        if prefix and not _is_header(prefix, peers):
            continue
        if suffix.startswith(tuple(_preset['headerJoiners'])):
            if not _is_header(suffix[1:].rstrip(')）'), peers):
                continue
            if not prefix:
                return 'compound', 0, len(label)
        elif suffix and not _is_header(suffix, peers):
            continue
        return 'joined', start, end
    title = _rules['COLUMN_TITLE'].fullmatch(label)
    if title and title[2] in anchors:
        return 'suffix', 0, len(label)
    return None


@dataclass(frozen=True)
class _Column:
    header: Line
    left: float
    right: float
    confirmed: bool
    previous: Line | None
    following: Line | None

    def _offset_cell(self, field, line, row, *, section=False):
        """A centered heading in a wide column can put short edge-aligned data past the midpoint."""
        if not self.confirmed or not field.bound_column:
            return False
        before = line.x < self.left
        peer = self.previous if before else self.following
        if peer is None:
            return False
        if (before and line.left < peer.right) or (not before and line.right > peer.left):
            return False
        # Extend one side only. An edge-aligned value in the opposite column
        # must not disqualify the target, but an existing target value wins.
        left = peer.right if before else self.left
        right = self.right if before else peer.left
        if any(v is not line and left <= v.x < right and field.contains(v) for v in row):
            return False
        if section:
            # A label can close a list without being eligible as a value.
            return 'section'

        # Without a rule, never reach across a blank gap into another column.
        # A second token next to a code or amount may belong to the same cell.
        edge = self.left if before else self.right
        if not line.left < edge < line.right:
            return False
        aligned = [v for v in row if peer.left <= v.x <= peer.right]
        if aligned:
            for v in aligned:
                gap = line.left-v.right if before else v.left-line.right
                token = v.text.strip()
                if (gap < .5 * min(line.bottom-line.top, v.bottom-v.top)
                        or not token or not token[-1 if before else 0].isalnum()):
                    return False
            return 'edge'
        _, x, _, end, _ = field.regions[0]
        if (before and x >= peer.right) or (not before and end <= peer.left):
            return 'unpaired'
        return False

    def locate(self, field, line, row, *, section=False):
        if not self.left <= line.x < self.right:
            return self._offset_cell(field, line, row, section=section)
        if self.confirmed or not field.bound_column:
            return 'inside'
        # With no peer on one side, check for a detached cell at the far
        # edge of the box. A wide value need only overlap the area in which
        # the heading could be centered, not fit within the heading's ink.
        _, x, _, right, _ = field.regions[0]
        if self.left == 0 and line.right <= min(self.header.left, 2*self.header.x-right):
            return False
        if self.right == 1 and line.left >= max(self.header.right, 2*self.header.x-x):
            return False
        return 'inside'


def _column_at(field, table, index, anchors, peers):
    row = table[index]
    inferred = None
    for i, line in enumerate(row):
        if not field.contains_header(line):
            continue
        label = line.text.rstrip(' :：')
        match = _heading(label, anchors, peers)
        if not match:
            continue
        kind, start, end = match
        table_row = _column_header(field, table, index, i, peers)
        # Even without a known peer, the second part of a combined title
        # cannot be treated as an inline value.
        if not table_row and kind not in ('joined', 'compound'):
            continue
        previous = row[i-1] if i else None
        following = row[i+1] if i+1 < len(row) else None
        left = (previous.right + line.left) / 2 if previous else 0
        right = (line.right + following.left) / 2 if following else 1
        confirmed = kind == 'exact' or (kind == 'compound' and table_row and len(row) > 1)
        if confirmed and field.bound_column and line.dividers:
            # A printed divider is a hard boundary for both values and
            # section labels. Never let the midpoint fallback cross it.
            if previous:
                rules = [x for x in line.dividers if previous.right < x < line.left]
                if rules:
                    left, previous = max(rules), None
            if following:
                rules = [x for x in line.dividers if line.right < x < following.left]
                if rules:
                    right, following = min(rules), None
        if kind == 'joined':
            # Split only the side that actually contains another heading.
            unit = (line.right-line.left) / len(label)
            if start:
                left = max(left, line.left + (start-.5)*unit)
            if end < len(label):
                right = min(right, line.left + (end+.5)*unit)
        column = _Column(line, left, right, confirmed, previous, following)
        if kind == 'exact':
            return column
        if inferred is None:
            inferred = column
    return inferred


def _candidates(profile, field, table, trace=None):
    """Prefer anchored values and the actual data column over free text in a broad box."""
    anchors = tuple(a.rstrip(' :：') for a in field.anchors if a.rstrip(' :：'))
    # Preserve role filtering for legacy scalar fields with generic salutations.
    buyer = not field.multiple and any(_rules['BUYER'].search(a) for a in (field.key, *anchors))
    peers = _other_headers(profile, field)
    loose = []
    column = None
    closed_page = None
    previous_label = None
    stamps = []
    explicit_date = False
    for index, row in enumerate(table):
        if column and column.header.page != row[0].page:
            column = None
        if loose and loose[0].line.page != row[0].page:
            yield from loose
            loose.clear()
        # Locate the target before processing any one cell as a value. A peer
        # may precede the target or look just like an inline field value.
        if anchors and (field.multiple or field.kind == 'text' and not buyer):
            heading = _column_at(field, table, index, anchors, peers)
            # An ordinary value can end in a short anchor. Once located,
            # don't switch columns on a partial match inside the table body.
            if (heading and (not column or heading.header.text.rstrip(' :：') in anchors)
                    and not any(marker in heading.header.text for marker in profile.noise)):
                column, closed_page = heading, None
                if trace:
                    trace('grid' if heading.header.dividers else 'header', heading.header, column=column)
                    for c in loose:
                        trace('unlocated', c.line)
                loose.clear()
                continue
        if any(marker in line.text for marker in profile.noise for line in row):
            if trace:
                trace('noise', row[0], column=column)
            if column or loose:
                column, closed_page = None, row[0].page
            continue
        above = previous_label
        for i, line in enumerate(row):
            text = _clean(line.text) if buyer else line.text
            prev = row[i-1].text if i else ''
            stripped = _strip_bullet(_clean(text))
            if buyer:
                stripped = _rules['NUMBERING'].sub('', stripped)
            if not text.startswith(anchors) and stripped.startswith(anchors):
                text = stripped
            anchor = next((a for a in anchors if text.startswith(a)), '')
            if ((column or closed_page == line.page) and anchor
                    and not text[len(anchor):].lstrip().startswith((':', '：'))):
                # A value or footer can start with the same word as the heading.
                # Only a new heading or explicit inline label restarts a table.
                anchor = ''
            inside = field.contains(line)
            crosses = column and line.left < column.right and column.left < line.right
            if not inside and not (crosses and field.overlaps(line)):
                if trace:
                    trace('outside', line)
                continue
            prev_label = _strip_bullet(_clean(prev)).rstrip(' :')
            if buyer:
                prev_label = _rules['NUMBERING'].sub('', prev_label)
            beside = prev.rstrip(' :：') in anchors or prev_label in anchors
            # An independent labeled line starts a new section. Configured
            # prefixes still belong to the value, as do explicit field labels.
            labeled = _labeled_line(text) and not text.startswith(field.prefixes)
            is_label = not anchor and bool(_rules['NOTE'].match(text) or (labeled and not beside and (column or loose)))
            location = column.locate(field, line, row, section=is_label) if column else 'inside'
            section = is_label and (crosses or location)
            if not anchor and (field.multiple or column) and (
                    _rules['TOTAL'].match(text) or section):
                if trace:
                    trace('end', line, column=column)
                closed_page = line.page
                column = None
                break
            # A spanning label can end a section without authorizing values
            # outside the configured region.
            if not inside:
                continue
            if not location or location == 'section':
                if trace:
                    trace('neighbor', line, column=column)
                continue
            # Check the complete line before a user pattern reduces a sentence to
            # its first phrase. A subtotal closes the table until the next header.
            if not anchor and (closed_page == line.page or
                               field.multiple and _rules['EXCEPTION_CLAUSE'].match(_rules['NUMBERING'].sub('', text))):
                if trace:
                    trace('inactive', line)
                continue
            if (not column and not anchor and not beside and anchors and field.bound_column
                    and text not in profile.titles and _is_header(text, peers)):
                # It can bound the preamble, but only a configured heading
                # identifies the target. Check competing columns by position.
                loose.clear()
                continue
            if buyer:
                label_head = _rules['NUMBERING'].sub('', _strip_bullet(text)).rstrip(' :')
                previous_label = line if label_head in anchors or _rules['OTHER'].fullmatch(label_head) else None
            if (text in profile.headers or text in profile.titles or _rules['HEADERS'].fullmatch(text)
                    or text in profile.keywords or field.multiple and text in peers):
                if trace:
                    trace('excluded', line)
                continue
            if field.multiple and beside and _clipped_peer(field, prev, line):
                # An empty column must not fall back to its neighbor's clipped label.
                continue
            priority = 0 if anchor or beside else 2
            if column:
                priority = 0
            if priority and not field.regions and field.anchors:
                continue
            if field.kind == 'date':
                before = re.split(r'\d{4}', text, maxsplit=1)[0]
                label = before.strip(' :') or prev
                if _rules['NOT_DATE'].search(label):
                    if trace:
                        trace('excluded', line)
                    continue
                if _rules['PRINT_DATE'].search(label):
                    # A field-specific box authorizes the printed footer as a
                    # last resort. It must not displace a document date.
                    if field.regions and (value := _value(field, text)):
                        stamps.append(_Candidate(1, value, line.score, line))
                    continue
                if (anchor or beside) and re.search(r'\d{4}', text):
                    explicit_date = True
                if not anchor and not beside and _DATE.search(''.join(text.split())):
                    priority = 1
            if buyer:
                if _rules['OTHER'].match(text) or (not anchor and _rules['OTHER'].search(prev)):
                    if trace:
                        trace('excluded', line)
                    continue
                if not anchor and not beside:
                    if (above and above.page == line.page and line.top-above.bottom < .06
                            and above.left < line.right and above.right > line.left):
                        if _rules['OTHER'].search(above.text):
                            continue
                        priority = 0
                    elif not _rules['ENTITY'].search(text):
                        continue
                    elif (field.regions and field.pattern and ':' not in text
                          and _rules['ORGANIZATION'].fullmatch(text)):
                        priority = 1
                text = _rules['OTHER'].split(text, maxsplit=1)[0].strip()
            # Check the original text before a regex can turn a paragraph
            # into a plausible short cell. Explicitly located data takes priority.
            if field.multiple and priority == 2 and anchors and (labeled or _rules['SENTENCES'].search(text)):
                if trace:
                    trace('excluded', line)
                continue
            if field.multiple and priority == 2 and _right_edge_fragment(field, line):
                # Prefer intact cells for review, even if the heading was lost.
                priority = 3
            if anchor:
                if trace:
                    trace('label', line)
                text = text[len(anchor):].lstrip(' :：')
            if not text:
                continue
            value = _value(field, text)
            if trace and not value:
                trace('pattern' if field.pattern else 'format', line, column=column)
            if (field.multiple and priority >= 2 and anchors and _rules['CLAUSES'].search(text)
                    and not (field.pattern and value != text)):
                continue
            if value and value not in profile.headers and value not in profile.titles and not _rules['HEADERS'].fullmatch(value):
                score = min(line.score, row[i-1].score) if beside else line.score
                if field.kind == 'date':
                    explicit_date = True
                if column and not anchor:
                    score = min(score, column.header.score)
                # A bare label with a possible value both beside and below
                # needs review unless the profile or the layout resolves it.
                ambiguous = (field.multiple and beside and not column and not prev.endswith((':', '：'))
                             and index+1 < len(table) and _aligned_values(field, row[i-1], table[index+1], peers))
                candidate = _Candidate(priority, value, score, line, column,
                                       ambiguous or location == 'unpaired', location != 'inside',
                                       label_score=row[i-1].score if beside else None,
                                       header_score=column.header.score if column and not anchor else None)
                if field.multiple and priority >= 2:
                    loose.append(candidate)
                else:
                    yield candidate
                if column:
                    break
    yield from loose
    if not explicit_date:
        yield from stamps


def _competing_header(profile, field, table, first):
    peers = _other_headers(profile, field)
    for row in table:
        for line in row:
            if (line.page == first.page and line.y < first.y and field.contains_header(line)
                    and line.right > first.left and line.left < first.right
                    and _is_header(line.text.split(':', 1)[0].strip(), peers)):
                return line
    return None
