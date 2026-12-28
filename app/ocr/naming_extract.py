"""Configurable extraction from page layout. No business labels or field names."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re

from app.ocr.naming_layout import Line
from app.ocr.naming_rules import _clean, _value


@dataclass(frozen=True)
class Column:
    header: Line
    left: float
    right: float
    confirmed: bool = True


@dataclass(frozen=True)
class Candidate:
    priority: int
    value: str
    score: float
    line: Line
    column: Column | None = None
    ambiguous: bool = False
    edge: bool = False
    label: Line | None = None
    header_score: float | None = None

    @property
    def label_score(self):
        return self.label.score if self.label else None


@dataclass(frozen=True)
class Scores:
    text: float
    label: float | None
    header: float | None
    threshold: float

    @classmethod
    def for_candidate(cls, candidate, threshold):
        return cls(candidate.line.score, candidate.label_score, candidate.header_score, threshold)


@dataclass(frozen=True)
class Evidence:
    reason: str
    page: int
    text: str
    value: str
    source: str
    rect: tuple
    bounds: tuple
    score: float
    scores: Scores | None = None


_DECISION_REASONS = frozenset((
    'selected', 'agreed', 'low', 'ambiguous', 'limit', 'header', 'grid', 'label',
    'start', 'end', 'continued', 'joined', 'retry', 'pattern', 'format',
    'no_value', 'empty', 'no_label', 'no_inline', 'no_box', 'wrong_mode', 'unknown_header',
))


class Trace:
    """Bounded, transient evidence for one field. Never serialize page text to logs."""
    def __init__(self):
        self.events = []
        self.skipped = 0
        self._decisions = 0
        self._noise = 0

    def __call__(self, reason, line=None, value='', column=None, *, scores=None):
        decision = reason in _DECISION_REASONS
        if (self._decisions >= 160) if decision else (self._noise >= 90):
            self.skipped += 1
            return
        if decision:
            self._decisions += 1
        else:
            self._noise += 1
        bounds = (column.left, column.right) if column else ()
        self.events.append(Evidence(reason, line.page if line else 0,
                                    line.text[:240] if line else '', value[:240],
                                    line.source if line else '',
                                    (line.left, line.top, line.right, line.bottom) if line else (),
                                    bounds, line.score if line else 0, scores))


def _box(field, line):
    return next(((x, right) for _, x, _, right, _ in field.boxes(line.page)
                 if x <= line.x <= right), (0., 1.))


def _column(field, row, index):
    label = row[index]
    x, right = _box(field, label)
    ruled = label.grid.column(label.x, label.y) if label.grid else None
    if ruled:
        x, right = max(x, ruled[0]), min(right, ruled[1])
    else:
        if index and field.contains_header(row[index-1]):
            x = max(x, (row[index-1].right+label.left)/2)
        if index+1 < len(row) and field.contains_header(row[index+1]):
            right = min(right, (row[index+1].left+label.right)/2)
    return Column(label, x, right), bool(ruled)


def _auto_route(field, table, index, i, peers, tail):
    row = table[index]
    label = row[i]
    right = row[i+1] if i+1 < len(row) else None
    if tail or label.text.rstrip().endswith((':', '：')):
        return 'inline'
    if right and right.text.rstrip(' :：') not in peers:
        if any(0 <= j < len(row)-1 and row[j].text.rstrip(' :：') in peers
               and row[j+1].text.rstrip(' :：') not in peers for j in (i-2, i+2)):
            return 'inline'
    if any(v.text.rstrip(' :：') in peers for v in row if v != label):
        return 'column'
    data_below = index+1 < len(table) and any(
        v.page == label.page and field.contains(v) and v.left < label.right and v.right > label.left
        for v in table[index+1])
    if field.multiple and (not right or data_below or label.grid and label.grid.cell(label)):
        return 'column'
    return 'inline' if right else 'below'


def _merge_cells(lines, field, trace):
    """Join only parts of the same physically bounded cell, before formatting."""
    groups = {}
    for i, (line, col, uncertain, label) in enumerate(lines):
        box = line.grid.cell(line) if field.join_wrapped and line.grid else None
        key = (line.page, box, col) if box else i
        groups.setdefault(key, []).append((line, col, uncertain, label))
    for group in groups.values():
        line, col, uncertain, label = group[0]
        if len(group) > 1:
            parts = [v for v, *_ in group]
            line = replace(line, text=_clean(' '.join(v.text for v in parts)),
                           left=min(v.left for v in parts), right=max(v.right for v in parts),
                           top=min(v.top for v in parts), bottom=max(v.bottom for v in parts),
                           score=min(v.score for v in parts))
            uncertain = any(a for _, _, a, _ in group)
            label = min((v for *_, v in group if v is not None), key=lambda v: v.score, default=None)
            if trace:
                trace('joined', line, column=col)
        yield line, col, uncertain, label


_BULLET = re.compile(r'^[-–—•·▪◦*]+\s*')


def _strip_bullet(text):
    return _BULLET.sub('', text)


def _entity_text(text, stop_labels):
    """End at another configured label; do not assume an organization name or language."""
    positions = [i for label in stop_labels if (i := text.find(label+':', 1)) > 0]
    marker = re.search(r'\s+[^\W\d_][\w.-]*\s*:', text)
    if marker:
        positions.append(marker.start())
    return text[:min(positions)].strip() if positions else text


def _region_row(row, boxes):
    for line in row:
        if not line.clips or any(x <= line.left and line.right <= right and y <= line.y <= bottom
                                 for _, x, y, right, bottom in boxes):
            yield line
        else:
            for box in boxes:
                fragment = line.clips.get(box)
                if fragment:
                    yield fragment


def candidates(profile, field, table, trace=None):
    """Explicit modes never fall through to a different source of values."""
    anchors = tuple(a.rstrip(' :') for a in field.anchors if a.rstrip(' :'))
    peers = set(field.peers + profile.headers)
    peers.update(a.rstrip(' :') for f in profile.fields if f != field for a in f.anchors)
    active = not field.start
    column = None
    below = None
    first_below = None
    page = None
    pending = []
    found_label = False
    mode = field.mode
    if mode == 'region' and not field.regions:
        if trace:
            trace('no_box')
        return
    for index, row in enumerate(table):
        number = row[0].page
        if page != number:
            carry = field.continuation and column and page is not None and number == page+1
            below = first_below = None
            if carry:
                # Don't inherit a blind page-wide range. At least a previous
                # column boundary or an explicit box must locate the data.
                if column.left == 0 and column.right == 1 and not field.regions:
                    column = None
                else:
                    if trace:
                        trace('continued', row[0], column=column)
            elif page is None or active:
                column = None
                active = not field.start
            page = number
        if mode == 'region' and field.isolate:
            row = list(_region_row(row, field.boxes(number)))
        scoped = [v for v in row if field.overlaps(v)]
        if field.start and any(m in v.text for v in scoped for m in field.start):
            active, column, below = True, None, None
            if trace:
                trace('start', next(v for v in scoped if any(m in v.text for m in field.start)))
            if not any(_strip_bullet(_clean(v.text)).rstrip(' :') in anchors for v in row):
                continue
        if not active:
            if trace and scoped:
                trace('inactive', scoped[0])
            continue
        if any(m in v.text for v in scoped for m in field.end):
            if trace:
                trace('end', next(v for v in scoped if any(m in v.text for m in field.end)), column=column)
            active, column, below = False, None, None
            continue
        # Explicit area mode treats labels as ordinary content.
        hits = []
        if mode != 'region':
            for i, v in enumerate(row):
                text = _clean(v.text)
                stripped = _strip_bullet(text)
                for a in anchors:
                    candidate = text if text.startswith(a) else stripped
                    if (candidate.rstrip(' :') == a or candidate.startswith(a+':')
                            or (not column and not below and candidate.startswith(a+' '))):
                        if field.contains_header(v):
                            hits.append((i, v, a, candidate[len(a):].lstrip(' :')))
                        elif trace:
                            trace('outside', v)
                        break
        if any(m in v.text for v in row for m in profile.noise) and not hits:
            if trace:
                trace('noise', row[0], column=column)
            column, below = None, None
            continue
        if hits:
            found_label = True
            if len(hits) > 1 and mode in ('column', 'auto') and all(not h[3] for h in hits):
                if trace:
                    trace('ambiguous', hits[0][1])
                column = None
                continue
            for i, label, anchor, tail in hits:
                right = row[i+1] if i+1 < len(row) else None
                route = _auto_route(field, table, index, i, peers, tail) if mode == 'auto' else mode
                if route == 'inline':
                    if trace:
                        trace('label', label)
                    value = replace(label, text=tail) if tail else right
                    if value and field.contains(value) and value.text.rstrip(' :：') not in peers.union(anchors):
                        pending.append((value, None, False, None if tail else label))
                    elif trace:
                        trace('outside' if value and not field.contains(value) else 'no_inline', value or label)
                elif not tail:
                    col, ruled = _column(field, row, i)
                    first_below = None
                    column, below = (col, None) if route == 'column' else (None, col)
                    if trace:
                        trace('grid' if ruled else 'header', label, column=col)
                elif trace:
                    trace('wrong_mode', label)
            continue
        col = column or below
        if not col and not (mode == 'region' or (mode == 'auto' and not anchors)):
            if trace and scoped:
                trace('unlocated', scoped[0])
            continue
        if not col and not field.regions and not field.pattern:
            continue
        eligible = []
        for v in row:
            if not field.contains(v):
                if trace:
                    trace('outside', v)
                continue
            if col and not col.left <= v.x < col.right:
                if trace:
                    trace('neighbor', v, column=col)
                continue
            if (v.text in profile.titles or v.text in profile.headers
                    or mode != 'region' and (v.text in peers or v.text in profile.keywords)):
                if trace:
                    trace('excluded', v, column=col)
                continue
            if below and not field.regions and not (v.left < below.header.right and below.header.left < v.right):
                continue
            if below and first_below and (not v.grid or v.grid.cell(v) != first_below):
                continue
            eligible.append(v)
        if not eligible:
            continue
        ambiguous = bool(col and len(eligible) > 1 and not (field.join_wrapped and eligible[0].grid
                         and eligible[0].grid.cell(eligible[0]) and
                         len({v.grid.cell(v) if v.grid else None for v in eligible}) == 1))
        pending.extend((v, col, ambiguous, None) for v in eligible)
        if below and not field.multiple:
            first_below = eligible[0].grid.cell(eligible[0]) if field.join_wrapped and eligible[0].grid else None
            if not first_below:
                below = None
    if trace and anchors and mode != 'region' and not found_label:
        trace('no_label')
    for line, col, uncertain, label in _merge_cells(pending, field, trace):
        if any(marker in line.text for marker in field.exclude):
            if trace:
                trace('excluded', line, column=col)
            continue
        text = _entity_text(line.text, peers) if field.role == 'entity' else line.text
        value = _value(field, text)
        if not value:
            if trace:
                trace('pattern' if field.pattern else 'format', line, column=col)
            continue
        score = min(line.score, col.header.score) if col else line.score
        if label is not None:
            score = min(score, label.score)
        yield Candidate(0, value, score, line, col, uncertain, label=label,
                        header_score=col.header.score if col else None)
