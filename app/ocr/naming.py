"""Public naming interface. Select candidates, verify readings and build safe names."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field as data_field

from app.i18n import tr
from app.ocr.naming_layout import Line, _same_row, rows
from app.ocr.naming_rules import (Field, Profile, _TOKEN, _clean, _value, load_profiles,
                                  match_profile, parse_profiles, read_config, safe_stem)
from app.ocr.naming_legacy import _candidates as legacy_candidates, _competing_header
from app.ocr.naming_extract import Column, Trace, candidates as configured_candidates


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


@dataclass(frozen=True)
class _Choice:
    value: str
    issue: str = ''
    cells: tuple = ()
    column: Column | None = None
    repeatable: bool = False
    lines: tuple = ()


def _choose(profile, field, table, expected_items, trace=None):
    """Keep the source positions even when they cannot authorize automatic confirmation."""
    extract = legacy_candidates if field.legacy else configured_candidates
    candidates = list(extract(profile, field, table, trace))
    if isinstance(expected_items, dict):
        expected_items = expected_items.get(field.key)
    required = field.required or field.fallback or expected_items is not None
    missing = _Choice(field.fallback, 'missing' if required else '')
    if not candidates:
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
    lines = tuple(c.line for c in selected)
    if field.legacy and cells and best >= 2 and _competes(profile, field, table, cells):
        if trace:
            trace('neighbor', selected[0].line)
        return missing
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
            trace(reason, c.line, c.value, c.column)
    if any(not threshold <= c.score <= 1 for c in selected):
        return _Choice(value, 'low', lines=lines)
    inferred = uncertain_edge or any(c.ambiguous or (c.column and not c.column.confirmed) for c in selected)
    repeatable = bool(cells and best == 2 and not inferred and all(c.score >= .90 for c in selected)
                      and _column_cells(field, cells))
    return _Choice(value, 'position' if inferred or best >= 2 else '', cells, selected[0].column, repeatable, lines)


def _competes(profile, field, table, cells):
    checked = set()
    for _, line in cells:
        if line.page not in checked and _competing_header(profile, field, table, line):
            return True
        checked.add(line.page)
    return False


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


def _recheck(profile, field, first, retries, expected_items, trace=None):
    threshold = max(profile.threshold, .85 if field.regions else 0)
    readings = [first]
    result = first
    unresolved_spacing = False
    confirmed_spacing = None
    for retry in retries:
        table = list(rows(retry))
        if trace:
            trace('retry')
        other = _choose(profile, field, table, expected_items, trace)
        if other.issue == 'missing':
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
                                 other.column or result.column, other.repeatable, lines)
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
    if (result.issue == 'position' and len(readings) > 1 and all(r.repeatable for r in readings)
            and all(_same_locations(first.cells, r.cells) for r in readings[1:])):
        agreed = _agree_cells([r.cells for r in readings])
        if not agreed:
            return _Choice(result.value, 'conflict')
        return _Choice(field.separator.join(agreed))
    return result


def suggest(profile, lines, original, *, expected_items=None, recheck=None, diagnose=False):
    table = list(rows(lines))
    values = {'原文件名': original}
    issues = []
    diagnostics = []
    for field in profile.fields:
        trace = Trace() if diagnose else None
        choice = _choose(profile, field, table, expected_items, trace)
        if recheck and choice.issue and choice.issue != 'conflict':
            choice = _recheck(profile, field, choice, recheck(field), expected_items, trace)
        if trace:
            diagnostics.append((field.key, tuple(trace.events), trace.skipped))
        values[field.key] = choice.value
        if choice.issue:
            issues.append((field.key, choice.issue))
    raw = _TOKEN.sub(lambda m: values[m[1]], profile.template)
    stem = safe_stem(raw)
    if not stem or len(raw.encode('utf-16-le', 'ignore')) > 280:
        issues.append((tr('文件名'), 'filename'))
    return Suggestion(stem, profile.name, '、'.join(key for key, _ in issues),
                      tuple((f.key, values[f.key]) for f in profile.fields), tuple(issues),
                      diagnostics=tuple(diagnostics))
