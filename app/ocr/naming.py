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
                   _words(data, 'extraHeaders') + _words(data, 'extraTitles'), _words(data, 'noiseMarkers'))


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
_PRODUCT = re.compile('产品名称|品名|物料名称|商品名称|货物名称')
_HEADERS = re.compile('序号|编号|规格型号|型号|规格|单位|数量|单价|金额|税率|备注|合计|小计|总计|含税单价|币种|价格|产品名称|品名|物料名称')
_NOT_DATE = re.compile('有效期|有效至|到期|截止|结束|导出|生成时间|交货|交付|交期|制表时间|编号|单号')
_PRINT_DATE = re.compile(r'打\s*印\s*(?:时\s*间|日\s*期)')
_PRICE_LABEL = re.compile(r'(?:返利|返点|折扣|折让|优惠|毛利|含税价|未税价|总价|成本)(?:率|额|金额|比例)?(?:\(%\)|%)?')
_NUMBERING = re.compile(r'^(?:\(?[0-9一二三四五六七八九十]+[.)、]|[①-⑳])\s*')
_TABLE_END = re.compile(r'^(?:合计|小计|总计|备注|说明|条款|付款|运费|有效期|交货)')
_EXCEPTION_CLAUSE = re.compile(r'^除(?:另行?|有|另有)?(?:特别|特殊|明确)?(?:注明|说明|约定|标注|规定)')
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


def _column_header(profile, field, table, index, i):
    row = table[index]
    header = row[i]
    if not (field.contains(header) or any(n in (0, header.page) and x <= header.x <= r
                                         and 0 < y-header.y < .06 for n, x, y, r, _ in field.regions)):
        return False
    if len(row) == 1 or any(_HEADERS.fullmatch(v.text) or _PRICE_LABEL.fullmatch(v.text)
                            or v.text in profile.headers for v in row if v != header):
        return True
    # A narrow crop may leave only a fragment of the next column's heading.
    # Require an aligned cell below the label before treating its peer as a heading.
    if (not field.bound_column or i+1 == len(row) or index+1 == len(table)
            or not _clipped_peer(field, header.text, row[i+1])):
        return False
    return any(cell.page == header.page and 0 < cell.y-header.y < .08
               and field.contains(cell) and cell.left < header.right and header.left < cell.right
               and not _TABLE_END.match(cell.text) and not _EXCEPTION_CLAUSE.match(cell.text)
               and _value(field, cell.text) for cell in table[index+1])


_COLUMN_TITLE = re.compile(r'(.{2,}?)(?:名称|品名|型号|牌号|编码|编号|代号|代码|项目|内容|描述)$')


def _detail_body(profile, field, table, anchors):
    """Use a related heading to delimit the rows, not as proof of the values."""
    subjects = {m[1] for label in (field.key, *anchors) if (m := _COLUMN_TITLE.fullmatch(label))}
    if not subjects:
        return table
    other_labels = {a.rstrip(' :') for f in profile.fields if f != field for a in (f.key, *f.anchors)}
    start = None
    for index, row in enumerate(table):
        for line in row:
            if not field.contains(line):
                continue
            # An exact label takes precedence. Do not substitute an adjacent
            # field's label or guess between several possible headings.
            if line.text.rstrip(' :') in anchors:
                return table
            title = _COLUMN_TITLE.fullmatch(line.text)
            if (title and title[1] in subjects and line.text not in other_labels
                    and line.score >= max(.90, profile.threshold)):
                if start is not None:
                    return table
                start = index
    if start is None or start+1 == len(table):
        return table
    page = table[start][0].page
    return [row for i, row in enumerate(table) if row[0].page != page or i > start]


def _candidates(profile, field, table):
    """Prefer anchored values and the actual data column over free text in a broad box."""
    labels = '|'.join((field.key, *field.anchors))
    buyer = bool(_BUYER.search(labels))
    product = bool(_PRODUCT.search(labels))
    detail = product or field.bound_column
    column = None
    closed_page = None
    previous_label = None
    stamps = []
    explicit_date = False
    anchors = tuple(a.rstrip(' :') for a in field.anchors if a.rstrip(' :'))
    if field.bound_column:
        table = _detail_body(profile, field, table, anchors)
    for index, row in enumerate(table):
        if column and column[0] != row[0].page:
            column = None
        if any(marker in line.text for marker in profile.noise for line in row):
            column = None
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
            label = text.rstrip(' :')
            if product and field.key.endswith('名称') and label == field.key[:-2]+'品名' and '品名' in anchors:
                anchor = label
            if (anchor and label == anchor and (product or field.multiple)
                    and _column_header(profile, field, table, index, i)):
                # The midpoint of adjacent header edges separates names from model numbers.
                left = (row[i-1].right + line.left) / 2 if i else 0
                right = (line.right + row[i+1].left) / 2 if i+1 < len(row) else 1
                column = (line.page, left, right, line.score)
                closed_page = None
                break
            if not field.contains(line):
                continue
            total = text.startswith(('合计', '小计', '总计'))
            if not anchor and (product and _TABLE_END.match(text) or field.bound_column and total):
                if total:
                    closed_page = line.page
                column = None
                break
            # Check the complete line before a user pattern reduces a sentence to
            # its first phrase. A subtotal closes the table until the next header.
            if not anchor and (closed_page == line.page or product and _EXCEPTION_CLAUSE.match(_NUMBERING.sub('', text))):
                continue
            if buyer:
                previous_label = line if text.rstrip(' :') in anchors or _OTHER.fullmatch(text.rstrip(' :')) else None
            if (text in profile.headers or _HEADERS.fullmatch(text) or text in profile.keywords
                    or product and (_PRICE_LABEL.fullmatch(text.rstrip(' :')) or
                                    re.fullmatch(r'(?:产品|物料|货物|品名)(?:规格|型号|规格型号)', text))
                    or product and text.startswith('序号') and text[2:].strip(' :|') in anchors):
                continue
            beside = any(prev.rstrip(' :') == a for a in anchors)
            if detail and beside and _clipped_peer(field, prev, line):
                # An empty column must not fall back to its neighbor's clipped label.
                continue
            priority = 0 if anchor or beside else 2
            if column and not anchor:
                if not column[1] <= line.x < column[2]:
                    continue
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
                        stamps.append((1, value, line.score, line))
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
            if product:
                if (_OTHER.search(text) or _BUYER.search(text) or '日期' in text
                        or re.fullmatch(r'[\d.,%￥¥+-]+|个|件|套|箱|台|元|只', text)):
                    continue
                if (priority and not field.bound_column and re.search(r'[A-Za-z]-?\d', text)
                        and not re.search('[一-鿿]', text)):
                    continue
            if detail and priority == 2 and _right_edge_fragment(field, line):
                # Prefer intact cells for review, even if the heading was lost.
                priority = 3
            if anchor:
                text = text[len(anchor):].lstrip(' :')
            if not text:
                continue
            value = _value(field, text)
            if value and value not in profile.headers and not _HEADERS.fullmatch(value):
                score = min(line.score, row[i-1].score) if beside else line.score
                if field.kind == 'date':
                    explicit_date = True
                if column and not anchor:
                    score = min(score, column[3])
                yield priority, value, score, line
                if product and column:
                    break
    if not explicit_date:
        yield from stamps


def safe_stem(text):
    text = re.sub(r'[\x00-\x1f\x7f-\x9f\\/:*?"<>|\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]', '_', text)
    text = re.sub(r'(?i)\.pdf$', '', text.strip(' .')).strip(' .')
    if re.fullmatch(r'(?i)CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]',
                    text.split('.')[0].rstrip()):
        text = '_' + text
    return text.encode('utf-16-le', 'ignore')[:280].decode('utf-16-le', 'ignore').rstrip(' .')


def _choose(profile, field, table, expected_items):
    """Return the value, review reason and any cells eligible for a second reading."""
    candidates = list(_candidates(profile, field, table))
    if not candidates:
        required = field.required or field.fallback or expected_items is not None
        return field.fallback, 'missing' if required else '', ()
    best = min(c[0] for c in candidates)
    found = {}
    for priority, value, score, line in candidates:
        if priority == best:
            found.setdefault(value, (score, line))
    selected = list(found)[:field.limit]
    value = field.separator.join(selected)
    if not field.multiple and len(found) > 1:
        return value, 'conflict', ()
    if expected_items is not None and field.multiple and len(selected) != expected_items:
        return value, 'missing', ()
    threshold = max(profile.threshold, .85 if field.regions else 0)
    if any(not threshold <= found[v][0] <= 1 for v in selected):
        return value, 'low', ()
    cells = ()
    if best == 2 and field.bound_column and all(found[v][0] >= .90 for v in selected):
        cells = _column_cells(profile, field, table, [(v, found[v][1]) for v in selected])
    return value, 'position' if best >= 2 else '', cells


def _column_cells(profile, field, table, cells):
    """A user-bound box may stand in for a missing heading, never a competing column."""
    _, left, top, right, bottom = field.regions[0]
    if any(line.left < left or line.right > right or line.top < top or line.bottom > bottom
           for _, line in cells):
        return ()
    if max(line.left for _, line in cells) >= min(line.right for _, line in cells):
        return ()
    # Adjacent line boxes can overlap in a dense table. Use the same physical
    # baseline test as rows(), rather than requiring a blank gap between them.
    if any(a.page != b.page or _same_row(a, b) for (_, a), (_, b) in zip(cells, cells[1:])):
        return ()
    first = cells[0][1]
    other_labels = {a.rstrip(' :') for f in profile.fields if f != field for a in (f.key, *f.anchors)}
    other_labels.update(profile.headers)
    for row in table:
        for line in row:
            if (line.page != first.page or line.y > first.y or not field.contains(line)
                    or line.right <= first.left or line.left >= first.right):
                continue
            label = line.text.split(':', 1)[0].strip()
            if label in other_labels or _HEADERS.fullmatch(label) or _PRICE_LABEL.fullmatch(label):
                return ()
    return cells


def _same_locations(first, second):
    # OCR on the packed page, the padded crop and the full page all report
    # page-relative coordinates. Cached full-page lines are not a second read.
    return bool(first) and len(first) == len(second) and all(
        a is not b and a.page == b.page
        and abs(a.x-b.x) <= .5 * min(a.right-a.left, b.right-b.left)
        and abs(a.y-b.y) <= .5 * min(a.bottom-a.top, b.bottom-b.top)
        for (_, a), (_, b) in zip(first, second))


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
        if page not in (0, 1) or _choose(profile, field, table, None)[:2] != (value, ''):
            continue
        if any(right <= a or bottom <= b or x >= c or y >= d for a, b, c, d in confirmed):
            return True
        confirmed.append((x, y, right, bottom))
    return False


def suggest(profile, lines, original, *, expected_items=None, recheck=None):
    table = list(rows(lines))
    values = {'原文件名': original}
    issues = []
    for field in profile.fields:
        value, issue, cells = _choose(profile, field, table, expected_items)
        if recheck and issue and issue != 'conflict':
            readings = [cells]
            disputed = False
            for retry in recheck(field):
                other, problem, reread = _choose(profile, field, list(rows(retry)), expected_items)
                if problem == 'missing':
                    continue
                if problem == 'position' and field.bound_column:
                    # Wait for the full-page result. It may expose a neighboring
                    # model column or a different value hidden by the crop.
                    if _same_locations(cells, reread):
                        readings.append(reread)
                    elif reread != cells:
                        disputed = True
                    continue
                if problem == 'conflict' or (issue != 'missing' and value != other):
                    issue = 'conflict'
                    break
                if not problem:
                    value, issue = other, ''
                    break
                disputed = True
            if issue == 'position' and len(readings) > 1:
                agreed = _agree_cells(readings)
                if not agreed:
                    issue = 'conflict'
                elif not disputed:
                    value, issue = field.separator.join(agreed), ''
        values[field.key] = value
        if issue:
            issues.append((field.key, issue))
    raw = _TOKEN.sub(lambda m: values[m[1]], profile.template)
    stem = safe_stem(raw)
    if not stem or len(raw.encode('utf-16-le', 'ignore')) > 280:
        issues.append((tr('文件名'), 'filename'))
    return Suggestion(stem, profile.name, '、'.join(key for key, _ in issues),
                      tuple((f.key, values[f.key]) for f in profile.fields), tuple(issues))
