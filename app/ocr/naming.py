"""Local naming rules. All coordinates refer to the upright, visible page."""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from unicodedata import normalize

from PyQt6.QtCore import QRegularExpression

from app.i18n import tr


@dataclass(frozen=True)
class Line:
    text: str
    left: float
    top: float
    right: float
    bottom: float
    score: float = 1.0
    page: int = 1
    full_page: bool = False

    @property
    def x(self):
        return (self.left + self.right) / 2

    @property
    def y(self):
        return (self.top + self.bottom) / 2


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

    @property
    def bound_column(self):
        return (self.bound and len(self.regions) == 1 and self.kind == 'text' and self.multiple
                and bool(self.anchors or self.pattern))

    def contains(self, line):
        return not self.regions or any(
            page in (0, line.page) and x <= line.x <= right and y <= line.y <= bottom
            for page, x, y, right, bottom in self.regions)

    def contains_header(self, line):
        # A box may start at the first data row. Only headers get this margin.
        return not self.regions or any(
            page in (0, line.page) and x <= line.x <= right and y-.06 < line.y <= bottom
            for page, x, y, right, bottom in self.regions)

    def overlaps(self, line):
        return not self.regions or any(
            page in (0, line.page) and line.left < right and x < line.right and y <= line.y <= bottom
            for page, x, y, right, bottom in self.regions)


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
    return Field(key, kind, _words(data, 'anchors'), _words(data, 'stripPrefixes'), pattern, fmt,
                 boxes or tuple(box for target, box in areas if not target),
                 count if data.get('multiple') else 1, data.get('separator', '、'),
                 data.get('required', True), data.get('fallback', ''), bound=bool(boxes),
                 multiple=data.get('multiple', False))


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


def _same_row(a, b):
    return a.page == b.page and abs(a.y-b.y) <= .5 * max(a.bottom-a.top, b.bottom-b.top)


def rows(lines):
    """Group by physical baseline, independent of PDF stream or OCR return order."""
    row = []
    for line in sorted(lines, key=lambda v: (v.page, v.y, v.left)):
        if row and not _same_row(row[0], line):
            yield sorted(row, key=lambda v: v.left)
            row = []
        row.append(line)
    if row:
        yield sorted(row, key=lambda v: v.left)


_BUYER = re.compile('客户|买方|需方|采购方|收件方')
_OTHER = re.compile('供应商|供方|卖方|销售方|报价方|联系人|电话|地址|税号|传真|备注|邮箱|手机|开户行')
_HEADERS = re.compile('序号|编号|编码|料号|品号|货号|组别|规格型号|型号|规格|单位|数量|单价|金额|税率|备注|合计|小计|总计|含税单价|币种|价格|产品名称|品名|物料名称')
_PRICE_LABEL = re.compile(r'(?:返利|返点|折扣|折让|优惠|毛利|含税价|未税价|总价|成本)(?:率|额|金额|比例)?%?')
_NOT_DATE = re.compile('有效期|有效至|到期|截止|结束|导出|生成时间|交货|交付|交期|制表时间|编号|单号')
_PRINT_DATE = re.compile(r'打\s*印\s*(?:时\s*间|日\s*期)')
_NUMBERING = re.compile(r'^(?:\(?[0-9一二三四五六七八九十]+[.)、]|[①-⑳])\s*')
_TOTAL = re.compile(r'^(?:合计|小计|总计)')
_NOTE = re.compile(r'^(?:备注|说明)(?:[:：\s]|$)')
_EXCEPTION_CLAUSE = re.compile(r'^除(?:另行?|有|另有)?(?:特别|特殊|明确)?(?:注明|说明|约定|标注|规定)')
_SENTENCES = re.compile(r'[。！？!?](?:\s*[^\W\d_]|$)|[:：]\s*$')
_CLAUSES = re.compile(r'[一-鿿]{3}[\s,，;；]+[一-鿿]{3}')
_LABELED_LINE = re.compile(r'^[^\W\d_][\w .-]{1,30}[:：](?!//)')
_COLUMN_TITLE = re.compile(r'(.+?)(名称|品名|型号|牌号|编码|编号|代号|代码|项目|内容|描述)$')
_HEADER_UNIT = re.compile(r'\s*[(（][^()（）]{1,16}[)）]$')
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
    return text.strip()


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
    base = _HEADER_UNIT.sub('', label)
    return bool(label in peers or base in peers or _HEADERS.fullmatch(base)
                or _PRICE_LABEL.fullmatch(base) or _COLUMN_TITLE.fullmatch(base))


def _labeled_line(text):
    """Check the first colon only. A ratio in a later clause doesn't change the label."""
    match = _LABELED_LINE.match(text)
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
               and not _is_header(v.text, peers) and not _TOTAL.match(v.text) and not _NOTE.match(v.text)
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
    if _HEADER_UNIT.sub('', label) in anchors:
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
        if suffix.startswith(('及', '与', '、', '(', '（')):
            if not _is_header(suffix[1:].rstrip(')）'), peers):
                continue
            if not prefix:
                return 'compound', 0, len(label)
        elif suffix and not _is_header(suffix, peers):
            continue
        return 'joined', start, end
    title = _COLUMN_TITLE.fullmatch(label)
    if title and title[2] in anchors:
        return 'suffix', 0, len(label)
    return None


@dataclass(frozen=True)
class _Column:
    header: Line
    left: float
    right: float
    confirmed: bool

    def accepts(self, field, line):
        if not self.left <= line.x < self.right:
            return False
        if self.confirmed or not field.bound_column:
            return True
        # With no peer on one side, check for a detached cell at the far
        # edge of the box. A wide value need only overlap the area in which
        # the heading could be centered, not fit within the heading's ink.
        _, x, _, right, _ = field.regions[0]
        if self.left == 0 and line.right <= min(self.header.left, 2*self.header.x-right):
            return False
        if self.right == 1 and line.left >= max(self.header.right, 2*self.header.x-x):
            return False
        return True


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
        left = (row[i-1].right + line.left) / 2 if i else 0
        right = (line.right + row[i+1].left) / 2 if i+1 < len(row) else 1
        confirmed = kind == 'exact' or (kind == 'compound' and table_row and len(row) > 1)
        if kind == 'joined':
            # Split only the side that actually contains another heading.
            unit = (line.right-line.left) / len(label)
            if start:
                left = max(left, line.left + (start-.5)*unit)
            if end < len(label):
                right = min(right, line.left + (end+.5)*unit)
        column = _Column(line, left, right, confirmed)
        if kind == 'exact':
            return column
        if inferred is None:
            inferred = column
    return inferred


@dataclass(frozen=True)
class _Candidate:
    priority: int
    value: str
    score: float
    line: Line
    column: _Column | None = None
    ambiguous: bool = False


def _candidates(profile, field, table):
    """Prefer anchored values and the actual data column over free text in a broad box."""
    anchors = tuple(a.rstrip(' :：') for a in field.anchors if a.rstrip(' :：'))
    # Preserve role filtering for legacy scalar fields with generic salutations.
    buyer = not field.multiple and any(_BUYER.search(a) for a in (field.key, *anchors))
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
                loose.clear()
                continue
        if any(marker in line.text for marker in profile.noise for line in row):
            if column or loose:
                column, closed_page = None, row[0].page
            continue
        above = previous_label
        for i, line in enumerate(row):
            text = _clean(line.text) if buyer else line.text
            prev = row[i-1].text if i else ''
            if buyer:
                cleaned = _NUMBERING.sub('', text)
                if cleaned.startswith(anchors):
                    text = cleaned
            anchor = next((a for a in anchors if text.startswith(a)), '')
            if ((column or closed_page == line.page) and anchor
                    and not text[len(anchor):].lstrip().startswith((':', '：'))):
                # A value or footer can start with the same word as the heading.
                # Only a new heading or explicit inline label restarts a table.
                anchor = ''
            inside = field.contains(line)
            crosses = column and line.left < column.right and column.left < line.right
            if not inside and not (crosses and field.overlaps(line)):
                continue
            beside = prev.rstrip(' :：') in anchors
            # An independent labeled line starts a new section. Configured
            # prefixes still belong to the value, as do explicit field labels.
            labeled = _labeled_line(text) and not text.startswith(field.prefixes)
            section = (not column or crosses) and (_NOTE.match(text) or (labeled and not beside and (column or loose)))
            if not anchor and (field.multiple or column) and (
                    _TOTAL.match(text) or section):
                closed_page = line.page
                column = None
                break
            # A spanning label can end a section without authorizing values
            # outside the configured region.
            if not inside or (column and not column.accepts(field, line)):
                continue
            # Check the complete line before a user pattern reduces a sentence to
            # its first phrase. A subtotal closes the table until the next header.
            if not anchor and (closed_page == line.page or
                               field.multiple and _EXCEPTION_CLAUSE.match(_NUMBERING.sub('', text))):
                continue
            if (not column and not anchor and not beside and anchors and field.bound_column
                    and text not in profile.titles and _is_header(text, peers)):
                # It can bound the preamble, but only a configured heading
                # identifies the target. Check competing columns by position.
                loose.clear()
                continue
            if buyer:
                previous_label = line if text.rstrip(' :') in anchors or _OTHER.fullmatch(text.rstrip(' :')) else None
            if (text in profile.headers or text in profile.titles or _HEADERS.fullmatch(text)
                    or text in profile.keywords or field.multiple and text in peers):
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
                if _NOT_DATE.search(label):
                    continue
                if _PRINT_DATE.search(label):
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
                if _OTHER.match(text) or (not anchor and _OTHER.search(prev)):
                    continue
                if not anchor and not beside:
                    if (above and above.page == line.page and line.top-above.bottom < .06
                            and above.left < line.right and above.right > line.left):
                        if _OTHER.search(above.text):
                            continue
                        priority = 0
                    elif not re.search('公司|工厂|厂$|集团|商行|中心|研究院', text):
                        continue
                    elif (field.regions and field.pattern and ':' not in text
                          and re.fullmatch(r'.{2,}(?:有限公司|工厂|集团|商行|研究院)', text)):
                        priority = 1
                text = _OTHER.split(text, maxsplit=1)[0].strip()
            # Check the original text before a regex can turn a paragraph
            # into a plausible short cell. Explicitly located data takes priority.
            if field.multiple and priority == 2 and anchors and (labeled or _SENTENCES.search(text)):
                continue
            if field.multiple and priority == 2 and _right_edge_fragment(field, line):
                # Prefer intact cells for review, even if the heading was lost.
                priority = 3
            if anchor:
                text = text[len(anchor):].lstrip(' :：')
            if not text:
                continue
            value = _value(field, text)
            if (field.multiple and priority >= 2 and anchors and _CLAUSES.search(text)
                    and not (field.pattern and value != text)):
                continue
            if value and value not in profile.headers and value not in profile.titles and not _HEADERS.fullmatch(value):
                score = min(line.score, row[i-1].score) if beside else line.score
                if field.kind == 'date':
                    explicit_date = True
                if column and not anchor:
                    score = min(score, column.header.score)
                # A bare label with a possible value both beside and below
                # needs review unless the profile or the layout resolves it.
                ambiguous = (field.multiple and beside and not column and not prev.endswith((':', '：'))
                             and index+1 < len(table) and _aligned_values(field, row[i-1], table[index+1], peers))
                candidate = _Candidate(priority, value, score, line, column, ambiguous)
                if field.multiple and priority >= 2:
                    loose.append(candidate)
                else:
                    yield candidate
                if column:
                    break
    yield from loose
    if not explicit_date:
        yield from stamps


def safe_stem(text):
    text = re.sub(r'[\x00-\x1f\x7f-\x9f\\/:*?"<>|\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]', '_', text)
    text = re.sub(r'(?i)\.pdf$', '', text.strip(' .')).strip(' .')
    if re.fullmatch(r'(?i)CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]',
                    text.split('.')[0].rstrip()):
        text = '_' + text
    return text.encode('utf-16-le', 'ignore')[:280].decode('utf-16-le', 'ignore').rstrip(' .')


@dataclass(frozen=True)
class _Choice:
    value: str
    issue: str = ''
    cells: tuple = ()
    column: _Column | None = None
    repeatable: bool = False


def _choose(profile, field, table, expected_items):
    """Keep the source positions even when they cannot authorize automatic confirmation."""
    candidates = list(_candidates(profile, field, table))
    required = field.required or field.fallback or expected_items is not None
    missing = _Choice(field.fallback, 'missing' if required else '')
    if not candidates:
        return missing
    best = min(c.priority for c in candidates)
    found = {}
    for c in candidates:
        if c.priority == best:
            found.setdefault(c.value, c)
    selected = list(found.values())[:field.limit]
    value = field.separator.join(c.value for c in selected)
    if not field.multiple and len(found) > 1:
        return _Choice(value, 'conflict')
    if expected_items is not None and field.multiple and len(selected) != expected_items:
        return _Choice(value, 'missing')
    cells = tuple((c.value, c.line) for c in selected) if field.bound_column else ()
    if cells and best >= 2 and _competing_header(profile, field, table, selected[0].line):
        return missing
    threshold = max(profile.threshold, .85 if field.regions else 0)
    if any(not threshold <= c.score <= 1 for c in selected):
        return _Choice(value, 'low')
    inferred = any(c.ambiguous or (c.column and not c.column.confirmed) for c in selected)
    repeatable = bool(cells and best == 2 and not inferred and all(c.score >= .90 for c in selected)
                      and _column_cells(field, cells))
    return _Choice(value, 'position' if inferred or best >= 2 else '', cells, selected[0].column, repeatable)


def _competing_header(profile, field, table, first):
    peers = _other_headers(profile, field)
    for row in table:
        for line in row:
            if (line.page == first.page and line.y < first.y and field.contains_header(line)
                    and line.right > first.left and line.left < first.right
                    and _is_header(line.text.split(':', 1)[0].strip(), peers)):
                return True
    return False


def _column_cells(field, cells):
    """A user-bound box may stand in for a missing heading, never a competing column."""
    _, left, top, right, bottom = field.regions[0]
    if any(line.left < left or line.right > right or line.top < top or line.bottom > bottom
           for _, line in cells):
        return False
    if max(line.left for _, line in cells) >= min(line.right for _, line in cells):
        return False
    # Adjacent line boxes can overlap in a dense table. Use the same physical
    # baseline test as rows(), rather than requiring a blank gap between them.
    return all(a.page == b.page and not _same_row(a, b) for (_, a), (_, b) in zip(cells, cells[1:]))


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


def _recheck(profile, field, first, retries, expected_items):
    readings = [first]
    result = first
    for retry in retries:
        table = list(rows(retry))
        other = _choose(profile, field, table, expected_items)
        if other.issue == 'missing':
            # A wider read can expose a competing heading even when the
            # target itself is missing. Repeated crops cannot overrule it.
            if first.cells and _competing_header(profile, field, table, first.cells[0][1]):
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
        if other.issue == 'conflict' or (result.issue != 'missing' and result.value != other.value):
            return _Choice(result.value, 'conflict')
        if not other.issue:
            return other
        readings.append(other)

    if (result.issue == 'position' and len(readings) > 1 and all(r.repeatable for r in readings)
            and all(_same_locations(first.cells, r.cells) for r in readings[1:])):
        agreed = _agree_cells([r.cells for r in readings])
        if not agreed:
            return _Choice(result.value, 'conflict')
        return _Choice(field.separator.join(agreed))
    return result


def suggest(profile, lines, original, *, expected_items=None, recheck=None):
    table = list(rows(lines))
    values = {'原文件名': original}
    issues = []
    for field in profile.fields:
        choice = _choose(profile, field, table, expected_items)
        if recheck and choice.issue and choice.issue != 'conflict':
            choice = _recheck(profile, field, choice, recheck(field), expected_items)
        values[field.key] = choice.value
        if choice.issue:
            issues.append((field.key, choice.issue))
    raw = _TOKEN.sub(lambda m: values[m[1]], profile.template)
    stem = safe_stem(raw)
    if not stem or len(raw.encode('utf-16-le', 'ignore')) > 280:
        issues.append((tr('文件名'), 'filename'))
    return Suggestion(stem, profile.name, '、'.join(key for key, _ in issues),
                      tuple((f.key, values[f.key]) for f in profile.fields), tuple(issues))
