"""Configuration decoding and common value conversion. Reading never rewrites user JSON."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from unicodedata import normalize

from PyQt6.QtCore import QRegularExpression

from app.i18n import tr
from app.ocr.naming_layout import Line

MODES = ('auto', 'inline', 'column', 'region', 'below')
ROLES = ('value', 'entity', 'identifier')
OPTIONS = ('extractionMode', 'fieldRole', 'startMarkers', 'endMarkers', 'excludeMarkers',
           'columnHeaders', 'joinWrapped', 'continueTable')


@dataclass(frozen=True)
class Field:
    key: str
    kind: str
    anchors: tuple
    prefixes: tuple
    pattern: QRegularExpression | None
    format: str
    regions: tuple
    limit: int
    separator: str
    required: bool
    fallback: str
    bound: bool = False
    multiple: bool = False
    legacy: bool = True
    mode: str = 'auto'
    role: str = 'value'
    start: tuple = ()
    end: tuple = ()
    exclude: tuple = ()
    peers: tuple = ()
    join_wrapped: bool = False
    continuation: bool = False
    isolate: bool = False

    @property
    def needs_grid(self):
        return not self.legacy and (self.mode in ('auto', 'column') or self.join_wrapped)

    def boxes(self, page):
        current = tuple(box for box in self.regions if box[0] in (0, page))
        if not current and self.continuation:
            return tuple(box for box in self.regions if box[0] == 1)
        return current

    @property
    def bound_column(self):
        return (self.bound and len(self.regions) == 1 and self.kind == 'text' and self.multiple
                and bool(self.anchors or self.pattern))

    def contains(self, line):
        return not self.regions or any(
            x <= line.x <= right and y <= line.y <= bottom
            for _, x, y, right, bottom in self.boxes(line.page))

    def contains_header(self, line):
        # A box may start at the first data row. Only headers get this margin.
        return not self.regions or any(
            x <= line.x <= right and y-.06 < line.y <= bottom
            for _, x, y, right, bottom in self.boxes(line.page))

    def overlaps(self, line):
        return not self.regions or any(
            line.left < right and x < line.right and y <= line.y <= bottom
            for _, x, y, right, bottom in self.boxes(line.page))


@dataclass(frozen=True)
class Profile:
    name: str
    keywords: tuple
    pages: tuple
    dpi: int
    threshold: float
    fields: tuple
    template: str
    headers: tuple
    noise: tuple
    titles: tuple = ()

    def reads(self, number):
        return not self.pages or any(start <= number <= stop for start, stop in self.pages)


_TOKEN = re.compile(r'\{([^{}]+)\}')
_DATE_FORMATS = {'YYYYMMDD': '%Y%m%d', 'YYYY-MM-DD': '%Y-%m-%d',
                 'YYYY/MM/DD': '%Y/%m/%d', 'YYYY年MM月DD日': '%Y年%m月%d日'}


def _clean(text):
    text = normalize('NFKC', text).strip()
    return re.sub(r'(?<=[一-鿿]) +(?=[一-鿿])', '', text)


def _words(record, key):
    items = record.get(key, [])
    if not isinstance(items, list) or len(items) > 100:
        raise ValueError
    return tuple(sorted(dict.fromkeys(_clean(v) for v in items if v.strip()), key=len, reverse=True))


def _field(data, areas):
    key = data['key'].strip()
    kind = data.get('kind', 'text')
    fmt = data.get('format', '')
    count = data.get('maxItems', 5)
    mode = data.get('extractionMode', 'auto')
    role = data.get('fieldRole', 'value')
    if (mode not in MODES or role not in ROLES
            or not all(isinstance(data.get(k, False), bool) for k in ('joinWrapped', 'continueTable'))
            or (data.get('continueTable') and mode not in ('auto', 'column'))
            or (role != 'value' and kind != 'text')):
        raise ValueError
    anchors = _words(data, 'anchors')
    if mode in ('column', 'inline', 'below') and not any(a.rstrip(' :') for a in anchors):
        raise ValueError
    if (not key or key == '原文件名' or re.search('[{}]', key) or kind not in ('date', 'text', 'number')
            or not isinstance(count, int) or not 1 <= count <= 20
            or not all(isinstance(data.get(k, ''), str) for k in ('fallback', 'separator', 'format'))
            or not all(isinstance(data.get(k, False), bool) for k in ('required', 'multiple'))):
        raise ValueError
    if kind == 'date':
        fmt = _DATE_FORMATS.get(fmt.upper(), fmt) or '%Y%m%d'
        if fmt not in _DATE_FORMATS.values():
            raise ValueError
    if kind == 'number' and fmt and fmt not in tuple('0123456'):
        raise ValueError
    pattern = None
    if data.get('pattern'):
        # Bound backtracking even if a configuration is supplied by a third party.
        pattern = QRegularExpression('(*LIMIT_MATCH=50000)(*LIMIT_DEPTH=1000)' + data['pattern'],
                                     QRegularExpression.PatternOption.UseUnicodePropertiesOption)
        if not pattern.isValid():
            raise ValueError
    boxes = tuple(box for target, box in areas if target == key)
    return Field(key, kind, anchors, _words(data, 'stripPrefixes'), pattern, fmt,
                 boxes or tuple(box for target, box in areas if not target),
                 count if data.get('multiple') else 1, data.get('separator', '、'),
                 data.get('required', True), data.get('fallback', ''), bound=bool(boxes),
                 multiple=data.get('multiple', False), legacy=not any(k in data for k in OPTIONS),
                 mode=mode, role=role, start=_words(data, 'startMarkers'), end=_words(data, 'endMarkers'),
                 exclude=_words(data, 'excludeMarkers'), peers=_words(data, 'columnHeaders'),
                 join_wrapped=data.get('joinWrapped', False), continuation=data.get('continueTable', False),
                 isolate=mode == 'region' and data.get('isolateRegion') is True)


def _profile(data):
    name, template = data['name'].strip(), data['filenamePattern'].strip()
    dpi, threshold = data.get('dpi', 200), data.get('threshold', .75)
    if (not name or not template or len(template) > 1000 or not isinstance(dpi, int)
            or not 100 <= dpi <= 400 or not 0 <= threshold <= 1
            or len(data['fields']) > 40 or len(data.get('regions', [])) > 20):
        raise ValueError
    pages = []
    spec = data.get('pages', '1')
    if spec != 'all':
        for part in spec.split(','):
            a, _, b = part.strip().partition('-')
            if not 1 <= int(a) <= int(b or a) <= 10000 or part.strip().endswith('-'):
                raise ValueError
            pages.append((int(a), int(b or a)))
    areas = []
    for area in data.get('regions', []):
        page = area.get('page', 1)
        x, y, w, h = (area[k] for k in ('x', 'y', 'width', 'height'))
        if (not isinstance(page, int) or not 0 <= page <= 10000
                or not (0 <= x < x+w <= 1.000001 and 0 <= y < y+h <= 1.000001)):
            raise ValueError
        areas.append((area.get('fieldKey'), (page, x, y, x+w, y+h)))
    fields = tuple(_field(f, areas) for f in data['fields'])
    keys = {f.key for f in fields}
    if (len(keys) != len(fields) or any(k and k not in keys for k, _ in areas)
            or set(_TOKEN.findall(template)) - keys - {'原文件名'}
            or re.search('[{}]', _TOKEN.sub('', template))):
        raise ValueError
    return Profile(name, _words(data, 'keywords'), tuple(pages), dpi, threshold, fields, template,
                   _words(data, 'extraHeaders'), _words(data, 'noiseMarkers'), _words(data, 'extraTitles'))


def read_config(path):
    """Preserve imported properties for editing. Treat prompt strings as notes only."""
    try:
        with Path(path).open('rb') as stream:
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError
        data = json.loads(raw.decode('utf-8-sig'))
        single = isinstance(data, dict)
        if single:
            data = [data]
        return data, single, parse_profiles(data)
    except (ValueError, TypeError, RecursionError):
        raise ValueError(tr('无法读取命名规则，请选择有效的命名配置文件（JSON）。')) from None


def parse_profiles(data):
    try:
        if not isinstance(data, list) or not 1 <= len(data) <= 64:
            raise ValueError
        return tuple(_profile(item) for item in data)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        raise ValueError(tr('无法读取命名规则，请选择有效的命名配置文件（JSON）。')) from None


def load_profiles(path):
    return read_config(path)[2]


def match_profile(profiles, first):
    if len(profiles) == 1 and not profiles[0].keywords:
        return profiles[0]
    hits = []
    for profile in profiles:
        texts = [line.text.casefold() for line in first if profile.threshold <= line.score <= 1]
        hits.append(sum(any(word.casefold() in s for s in texts) for word in profile.keywords))
    high = max(hits)
    return profiles[hits.index(high)] if high and hits.count(high) == 1 else None


_DATE = re.compile(r'(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})日?|(\d{4})(\d{2})(\d{2})')


def _value(field, text):
    for prefix in field.prefixes:
        if text.startswith(prefix):
            text = text[len(prefix):].lstrip(' :')
            break
    if field.kind == 'date':
        # Preserve the boundary before a clock. Otherwise "3/1 14:20" becomes "3/114:20".
        text = re.sub(r'(?<=\d)\s+(?=\d{1,2}\s*:\s*\d{2})', 'T', text)
        text = ''.join(text.split())
    if field.pattern:
        match = field.pattern.match(text)
        if not match.hasMatch():
            return ''
        text = match.captured(1 if match.lastCapturedIndex() >= 1 else 0).strip()
    if field.kind == 'date':
        match = _DATE.search(text)
        if match:
            try:
                return date(*(int(v) for v in match.groups() if v)).strftime(field.format)
            except ValueError:
                pass
        return ''
    if field.kind == 'number':
        numbers = re.findall(r'[-+]?\d+(?:\.\d+)?', re.sub(r'[, ]', '', text))
        if len(numbers) != 1 or not math.isfinite(float(numbers[0])):
            return ''
        return f'{float(numbers[0]):.{field.format}f}' if field.format else numbers[0]
    if field.role == 'identifier':
        text = re.sub(r'(?<=[a-zA-Z0-9])\s+(?=[a-zA-Z0-9])', '', text)
    return text.strip()


def safe_stem(text):
    text = re.sub(r'[\x00-\x1f\x7f-\x9f\\/:*?"<>|\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]', '_', text)
    text = re.sub(r'(?i)\.pdf$', '', text.strip(' .')).strip(' .')
    if re.fullmatch(r'(?i)CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]',
                    text.split('.')[0].rstrip()):
        text = '_' + text
    return text.encode('utf-16-le', 'ignore')[:280].decode('utf-16-le', 'ignore').rstrip(' .')
