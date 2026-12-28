"""Public naming interface. Select candidates, verify readings and build safe names."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field as data_field, replace
from unicodedata import category

from app.i18n import tr
from app.ocr.naming_layout import Line, _same_row, rows
from app.ocr.naming_rules import (Field, Profile, _TOKEN, _clean, _value, load_profiles,
                                  match_profile, parse_profiles, read_config, safe_stem)
from app.ocr.naming_legacy import _candidates as legacy_candidates, _competing_header
from app.ocr.naming_extract import Candidate, Column, Scores, Trace, _strip_bullet, candidates as configured_candidates


@dataclass(frozen=True)
class Suggestion:
    stem: str
    profile: str
    review: str = ''
    values: tuple = ()
    issues: tuple = ()
    profile_index: int | None = None
    turns: tuple = ()
    # Both switch positions would read the same pages in the same orientation.
    orientation_independent: bool = False
    diagnostics: tuple = data_field(default=(), compare=False, repr=False)
    headers: tuple = ()
    low_scores: tuple = ()


@dataclass(frozen=True)
class _Choice:
    value: str
    issue: str = ''
    cells: tuple = ()
    column: Column | None = None
    repeatable: bool = False
    lines: tuple = ()
    header: str = ''
    scores: Scores | None = None
    weak_label: Candidate | None = None


def _suggest_header(profile, field, table, trace, blocked=None):
    """Only offer a label that locates a real value when tried on this same reading."""
    if (not field.bound or not field.anchors or len(field.anchors) >= 100
            or field.mode not in ('column', 'auto', 'below')
            or (field.mode == 'auto' and not field.multiple)):
        return ''
    anchors = {a.rstrip(' :') for a in field.anchors}
    known = {a.rstrip(' :') for f in profile.fields for a in f.anchors}
    peers = set(field.peers + profile.headers)
    excluded = known | peers | set(profile.titles + profile.keywords)
    if blocked:
        header = blocked
    else:
        # A box alone doesn't tell us which line is a heading. Require a ruled
        # cell or a configured adjacent header, and never guess between columns.
        header = None
        for row in table:
            scoped = [v for v in row if field.contains_header(v)]
            if any(v.text.rstrip(' :') in anchors for v in scoped):
                return ''
            if header or not scoped:
                continue
            unknown = [v for v in scoped if v.text not in peers]
            if len(unknown) != 1:
                if any(v.grid and v.grid.cell(v) for v in scoped):
                    return ''
                continue
            v = unknown[0]
            if not any(y-.06 < v.y <= y+.12 for _, _, y, _, _ in field.boxes(v.page)):
                continue
            cell = v.grid.cell(v) if v.grid else None
            first_cell = cell and not any(y < cell[1] and left <= v.x <= right
                                          for y, left, right in v.grid.horizontal)
            if first_cell or any(other.text in peers for other in row if other != v):
                header = v
        if not header:
            return ''
    name = header.text.strip()
    if (not 1 <= len(name) <= 60 or not any(c.isalpha() for c in name)
            or any(c in name for c in ':：\r\n') or name in excluded
            or any(m in name for m in profile.noise + field.exclude + field.start + field.end)
            or not max(profile.threshold, .85) <= header.score <= 1):
        return ''
    trial = with_header(field, name)
    trial_profile = replace(profile, fields=tuple(trial if f is field else f for f in profile.fields))
    extract = legacy_candidates if field.legacy else configured_candidates
    if not any(c.column and c.column.header is header and not c.ambiguous and not c.edge
               and c.line.page == header.page and c.line.y > header.y
               for c in extract(trial_profile, trial, table)):
        return ''
    if trace:
        trace('unknown_header', header)
    return name


def with_header(field, name):
    return replace(field, anchors=tuple(sorted((*field.anchors, name), key=len, reverse=True)))


def _choose(profile, field, table, expected_items, trace=None):
    """Keep the source positions even when they cannot authorize automatic confirmation."""
    extract = legacy_candidates if field.legacy else configured_candidates
    candidates = list(extract(profile, field, table, trace))
    if isinstance(expected_items, dict):
        expected_items = expected_items.get(field.key)
    required = field.required or field.fallback or expected_items is not None
    missing = _Choice(field.fallback, 'missing' if required else '')
    if not candidates:
        if required and not field.legacy:
            missing = replace(missing, header=_suggest_header(profile, field, table, trace))
        if trace:
            trace('no_value' if table else 'empty')
        return missing
    best = min(c.priority for c in candidates)
    selected_candidates = [c for c in candidates if c.priority == best]
    # Without a printed rule, one split token is not proof of a column.
    # Require matching alignment on distinct rows. Retain known values
    # instead of appending isolated guesses even if a reread repeats them.
    edges = [c for c in selected_candidates if c.edge]
    uncertain_edge = bool(edges) and not (
        len(edges) > 1 and all(c.column is edges[0].column and not c.ambiguous for c in edges)
        and _column_cells(field, [(c.value, c.line) for c in edges]))
    if uncertain_edge:
        selected_candidates = [c for c in selected_candidates if not c.edge] or edges
    found = {}
    for c in selected_candidates:
        if trace and c.value in found:
            trace('duplicate', c.line, c.value, c.column)
        found.setdefault(c.value, c)
    selected = list(found.values())[:field.limit]
    value = field.separator.join(c.value for c in selected)
    if not field.multiple and len(found) > 1:
        return _Choice(value, 'conflict')
    if expected_items is not None and field.multiple and len(selected) != expected_items:
        return _Choice(value, 'missing')
    cells = tuple((c.value, c.line) for c in selected) if field.bound_column else ()
    # Inline extraction historically carried the label minimum into spacing rechecks.
    lines = tuple(replace(c.line, score=c.score) if not field.legacy and c.label_score is not None
                  else c.line for c in selected)
    blocked = field.legacy and cells and best >= 2 and _competes(profile, field, table, cells)
    if blocked:
        if trace:
            trace('neighbor', selected[0].line)
        return replace(missing, header=_suggest_header(profile, field, table, trace, blocked) if required else '')
    threshold = max(profile.threshold, .85 if field.regions else 0)
    if trace:
        for c in candidates:
            if c.priority != best:
                trace('lower', c.line, c.value, c.column)
        for i, c in enumerate(found.values()):
            uncertain = (best >= 2 or c.ambiguous or (c.edge and uncertain_edge)
                         or bool(c.column and not c.column.confirmed))
            reason = ('limit' if i >= field.limit else 'low' if not threshold <= c.score <= 1 else
                      'ambiguous' if uncertain else 'selected')
            trace(reason, c.line, c.value, c.column,
                  scores=Scores.for_candidate(c, threshold) if reason == 'low' else None)
    weak = next((c for c in selected if not threshold <= c.score <= 1), None)
    if weak:
        return _Choice(value, 'low', lines=lines, scores=Scores.for_candidate(weak, threshold),
                       weak_label=weak if weak.label and len(selected_candidates) == 1 else None)
    inferred = uncertain_edge or any(c.ambiguous or (c.column and not c.column.confirmed) for c in selected)
    repeatable = bool(cells and best == 2 and not inferred and all(c.score >= .90 for c in selected)
                      and _column_cells(field, cells))
    return _Choice(value, 'position' if inferred or best >= 2 else '', cells, selected[0].column, repeatable, lines)


def _competes(profile, field, table, cells):
    checked = set()
    for _, line in cells:
        if line.page not in checked:
            header = _competing_header(profile, field, table, line)
            if header:
                return header
        checked.add(line.page)
    return None


def _column_cells(field, cells):
    """A user-bound box may stand in for a missing heading, never a competing column."""
    _, left, top, right, bottom = field.regions[0]
    if any(line.left < left or line.right > right or line.top < top or line.bottom > bottom
           for _, line in cells):
        return False
    # Independent pages can have different alignments within the same box.
    groups = {}
    for _, line in cells:
        groups.setdefault(line.page, []).append(line)
    for lines in groups.values():
        if max(line.left for line in lines) >= min(line.right for line in lines):
            return False
        if any(_same_row(a, b) for a, b in zip(lines, lines[1:])):
            return False
    return True


def _same_cell(a, b):
    return (a.page == b.page
            and abs(a.x-b.x) <= .5 * min(a.right-a.left, b.right-b.left)
            and abs(a.y-b.y) <= .5 * min(a.bottom-a.top, b.bottom-b.top))


def _same_locations(first, second):
    # OCR on the packed page, the padded crop and the full page all report
    # page-relative coordinates. Cached full-page lines are not a second read.
    return bool(first) and len(first) == len(second) and all(
        a is not b and _same_cell(a, b) for (_, a), (_, b) in zip(first, second))


def _preamble_explains_difference(readings, located):
    """A newly visible heading may rule out earlier guesses, never disagreeing cells."""
    if not located.column or not located.cells or not all(r.cells for r in readings):
        return False
    header = located.column.header
    if not any(line.y < header.y for _, line in readings[0].cells):
        return False
    for reading in readings:
        for value, line in reading.cells:
            if line.page != header.page:
                return False
            if line.y >= header.y and not any(value == v and _same_cell(line, cell) for v, cell in located.cells):
                return False
    return True


def _agree_cells(readings):
    """Resolve only whitespace-dependent captures, separately for each row."""
    agreed = []
    for row in zip(*readings, strict=True):
        # A full-page result used for initial matching can be returned again
        # during recheck. Count its original OCR line only once.
        unique = {id(line): (value, line) for value, line in row}
        votes = Counter(value for value, _ in unique.values())
        value, count = votes.most_common(1)[0]
        if len(votes) > 1:
            # Real character differences always require review, even 2 vs 1.
            raw = {line.text.replace(' ', '') for _, line in unique.values()}
            if len(raw) != 1:
                return ()
            # Cropping and packing both change word spacing. If all characters
            # agree, apply the user's delimiter rule with the original context.
            original = next((v for v, line in unique.values() if line.full_page), None)
            if original is not None:
                value = original
            elif count * 2 <= len(unique):
                return ()
        agreed.append(value)
    return tuple(dict.fromkeys(agreed))


def confirms_upright(profiles, profile, lines, item, size):
    """Resolve an inconclusive cover direction using independent layout evidence."""
    if item.review or not profile.keywords:
        return False
    width, height = size
    # The detector can read individual sideways or inverted words. Require a
    # horizontal heading in the top band and values in two disjoint boxes.
    strong = [line for line in lines if line.page == 1 and max(.90, profile.threshold) <= line.score <= 1
              and (line.right-line.left)*width > (line.bottom-line.top)*height > 0]
    if match_profile(profiles, [line for line in strong if line.y <= .16]) is not profile:
        return False
    table = list(rows(strong))
    confirmed = []
    for field, (_, value) in zip(profile.fields, item.values):
        if not value or not field.anchors or len(field.regions) != 1:
            continue
        page, x, y, right, bottom = field.regions[0]
        choice = _choose(profile, field, table, None)
        if page not in (0, 1) or choice.issue or choice.value != value:
            continue
        if any(right <= a or bottom <= b or x >= c or y >= d for a, b, c, d in confirmed):
            return True
        confirmed.append((x, y, right, bottom))
    return False


def _same_text_lines(first, second):
    """Two readings of the same physical cell(s) with identical non-space characters."""
    return (bool(first.lines) and len(first.lines) == len(second.lines)
            and all(_same_cell(a, b) and a.text.replace(' ', '') == b.text.replace(' ', '')
                    for a, b in zip(first.lines, second.lines)))


def _is_full_page(choice):
    return bool(choice.lines) and all(line.full_page for line in choice.lines)


def _confirmed_inline_value(field, readings, threshold):
    """Resolve a weak locator only. Never promote the confidence of the value itself."""
    if (field.kind != 'text' or field.role == 'identifier' or field.multiple or field.join_wrapped
            or not field.bound or field.mode not in ('auto', 'inline') or len(readings) < 2):
        return None
    first = readings[0].weak_label
    if not first:
        return None
    value = first.value
    # Even a text rule can capture an amount, date, identifier or signed value.
    if (sum(c.isalpha() and not c.isnumeric() for c in value) < 2
            or any(c.isdigit() or c in '+-−%‰' or category(c) == 'Sc' for c in value)):
        return None
    anchors = {a.rstrip(' :') for a in field.anchors}
    sources = set()
    expected = _strip_bullet(_clean(first.label.text)).rstrip(' :')
    if not expected or expected not in anchors:
        return None
    for reading in readings:
        candidate = reading.weak_label
        if (not candidate or candidate.priority or candidate.column or candidate.edge
                or candidate.ambiguous or candidate.value != value):
            return None
        label, line = candidate.label, candidate.line
        if (line.source not in ('ocr', 'crop', 'full') or label.source != line.source
                or not .60 <= label.score < threshold or not max(.95, threshold) <= line.score <= 1
                or _strip_bullet(_clean(label.text)).rstrip(' :') != expected
                or _clean(line.text) != value or not _same_row(label, line) or label.x >= line.x
                or not field.contains_header(label) or not field.contains(line)
                or not _same_cell(first.label, label) or not _same_cell(first.line, line)):
            return None
        sources.add(line.source)
    # A cached full-page read returned again is still a single observation.
    return first if len(sources) >= 2 else None


def _recheck(profile, field, first, retries, expected_items, trace=None):
    threshold = max(profile.threshold, .85 if field.regions else 0)
    readings = [first]
    result = first
    unresolved_spacing = False
    confirmed_spacing = None
    all_present = True
    headers = {first.header} if first.header else set()
    for retry in retries:
        table = list(rows(retry))
        if trace:
            trace('retry')
        other = _choose(profile, field, table, expected_items, trace)
        if other.issue == 'missing':
            all_present = False
            if other.header:
                headers.add(other.header)
            # A wider read can expose a competing heading even when the
            # target itself is missing. Repeated crops cannot overrule it.
            if field.legacy and first.cells and _competes(profile, field, table, first.cells):
                result = other
            continue
        if not other.issue and any(
                old != new and _same_cell(a, b) and a.text.replace(' ', '') != b.text.replace(' ', '')
                for previous in readings for old, a in previous.cells for new, b in other.cells):
            return _Choice(result.value, 'conflict')
        if first.issue == 'position' and _preamble_explains_difference(readings, other):
            if not other.issue:
                return other
            result = other
        if other.issue == 'position' and field.bound_column:
            readings.append(other)
            continue
        if other.issue == 'conflict':
            return _Choice(result.value, 'conflict')
        if result.issue != 'missing' and result.value != other.value:
            if not _same_text_lines(result, other):
                return _Choice(result.value, 'conflict')
            same_compact = result.value.replace(' ', '') == other.value.replace(' ', '')
            if not same_compact and not (_is_full_page(other) or _is_full_page(result)):
                unresolved_spacing = True
                if not other.issue:
                    confirmed_spacing = other
                readings.append(other)
                continue
            unresolved_spacing = False
            keep_result = _is_full_page(result) and not _is_full_page(other)
            value = result.value if keep_result else other.value
            lines = result.lines if keep_result else other.lines
            if not other.issue:
                return _Choice(value, '', other.cells, other.column, other.repeatable, lines)
            if (confirmed_spacing is not None and _is_full_page(other)
                    and _same_text_lines(confirmed_spacing, other)
                    and all(threshold <= line.score <= 1 for line in other.lines)):
                return _Choice(other.value, '', confirmed_spacing.cells,
                               confirmed_spacing.column, confirmed_spacing.repeatable, other.lines)
            if result.issue == 'low' or _is_full_page(other):
                issue = other.issue if result.issue == 'low' else result.issue
                result = _Choice(value, issue, other.cells or result.cells,
                                 other.column or result.column, other.repeatable, lines,
                                 scores=other.scores if issue == 'low' else None)
            readings.append(other)
            continue
        if _is_full_page(other):
            unresolved_spacing = False
            if (confirmed_spacing is not None and _same_text_lines(confirmed_spacing, other)
                    and all(threshold <= line.score <= 1 for line in other.lines)):
                return _Choice(other.value, '', confirmed_spacing.cells,
                               confirmed_spacing.column, confirmed_spacing.repeatable, other.lines)
        if not other.issue:
            return other
        if result.issue == 'low' and other.issue == 'position':
            result = other
        readings.append(other)

    if unresolved_spacing:
        return _Choice(result.value, 'conflict')
    if result.issue == 'low' and all_present:
        agreed = _confirmed_inline_value(field, readings, threshold)
        if agreed:
            if trace:
                trace('agreed', readings[-1].weak_label.line, agreed.value)
            return _Choice(agreed.value, lines=(agreed.line,))
    if (result.issue == 'position' and len(readings) > 1 and all(r.repeatable for r in readings)
            and all(_same_locations(first.cells, r.cells) for r in readings[1:])):
        agreed = _agree_cells([r.cells for r in readings])
        if not agreed:
            return _Choice(result.value, 'conflict')
        return _Choice(field.separator.join(agreed))
    if result.issue == 'missing':
        return replace(result, header=next(iter(headers)) if len(headers) == 1 else '')
    return result


def suggest(profile, lines, original, *, expected_items=None, recheck=None, diagnose=False, box_reads=None):
    table = list(rows(lines))
    masked = None
    if box_reads:
        masked = list(rows([v for row in table for v in row if v.page not in box_reads] +
                           [v for page in box_reads.values() for v in page]))
    values = {'原文件名': original}
    issues = []
    diagnostics = []
    headers, low_scores = [], []
    for field in profile.fields:
        trace = Trace() if diagnose else None
        isolated = field.isolate and masked is not None
        choice = _choose(profile, field, masked if isolated else table, expected_items, trace)
        if recheck and not isolated and choice.issue and choice.issue != 'conflict':
            choice = _recheck(profile, field, choice, recheck(field), expected_items, trace)
        if trace:
            diagnostics.append((field.key, tuple(trace.events), trace.skipped))
        values[field.key] = choice.value
        if choice.issue:
            issues.append((field.key, choice.issue))
            if choice.header:
                headers.append((field.key, choice.header))
            if choice.scores:
                low_scores.append((field.key, choice.scores))
    raw = _TOKEN.sub(lambda m: values[m[1]], profile.template)
    stem = safe_stem(raw)
    if not stem or len(raw.encode('utf-16-le', 'ignore')) > 280:
        issues.append((tr('文件名'), 'filename'))
    return Suggestion(stem, profile.name, '、'.join(key for key, _ in issues),
                      tuple((f.key, values[f.key]) for f in profile.fields), tuple(issues),
                      diagnostics=tuple(diagnostics), headers=tuple(headers), low_scores=tuple(low_scores))
