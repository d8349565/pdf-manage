"""Local MTO naming rules. All coordinates refer to the upright, visible page."""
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


@dataclass(frozen=True)
class Line:
    text: str
    left: float
    top: float
    right: float
    bottom: float
    score: float = 1.0
    page: int = 1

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
    if not boxes:
        boxes = tuple(box for target, box in areas if not target)
    return Field(key, kind, _words(data, 'anchors'), _words(data, 'stripPrefixes'), pattern, fmt,
                 boxes, count if data.get('multiple') else 1, data.get('separator', '、'),
                 data.get('required', True), data.get('fallback', ''))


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
    """Keep MTO's original properties for editing. Never execute prompt strings."""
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
        raise ValueError(tr('无法读取命名规则，请选择 MTO 导出的 OCR 配置 JSON。')) from None


def parse_profiles(data):
    try:
        if not isinstance(data, list) or not 1 <= len(data) <= 64:
            raise ValueError
        return tuple(_profile(item) for item in data)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        raise ValueError(tr('无法读取命名规则，请选择 MTO 导出的 OCR 配置 JSON。')) from None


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


def rows(lines):
    """Group by physical baseline, independent of PDF stream or OCR return order."""
    row = []
    for line in sorted(lines, key=lambda v: (v.page, v.y, v.left)):
        if row:
            first = row[0]
            if (first.page != line.page or
                    line.y - first.y > .5 * max(first.bottom-first.top, line.bottom-line.top)):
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


def _candidates(profile, field, table):
    """Prefer anchored values and the actual data column over free text in a broad box."""
    labels = '|'.join((field.key, *field.anchors))
    buyer = bool(_BUYER.search(labels))
    product = bool(_PRODUCT.search(labels))
    column = None
    previous_label = None
    stamps = []
    explicit_date = False
    anchors = tuple(a.rstrip(' :') for a in field.anchors if a.rstrip(' :'))
    for row in table:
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
            if (anchor and text.rstrip(' :') == anchor and (product or field.limit > 1)
                    and (field.contains(line) or any(n in (0, line.page) and x <= line.x <= r
                                                     and 0 < y-line.y < .06 for n, x, y, r, _ in field.regions))
                    and (len(row) == 1 or any(_HEADERS.fullmatch(v.text) or _PRICE_LABEL.fullmatch(v.text)
                                               or v.text in profile.headers
                                               for v in row if v != line))):
                # The midpoint of adjacent header edges separates names from model numbers.
                left = (row[i-1].right + line.left) / 2 if i else 0
                right = (line.right + row[i+1].left) / 2 if i+1 < len(row) else 1
                column = (line.page, left, right, line.score)
                break
            if not field.contains(line):
                continue
            if product and re.match(r'^(?:合计|小计|总计|备注|说明|条款|付款|运费|有效期|交货)', text):
                column = None
                break
            if buyer:
                previous_label = line if text.rstrip(' :') in anchors or _OTHER.fullmatch(text.rstrip(' :')) else None
            if (text in profile.headers or _HEADERS.fullmatch(text) or text in profile.keywords
                    or product and (_PRICE_LABEL.fullmatch(text.rstrip(' :')) or
                                    re.fullmatch(r'(?:产品|物料|货物|品名)(?:规格|型号|规格型号)', text))
                    or product and text.startswith('序号') and text[2:].strip(' :|') in anchors):
                continue
            beside = any(prev.rstrip(' :') == a for a in anchors)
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
                        stamps.append((1, value, line.score))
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
                if priority and re.search(r'[A-Za-z]-?\d', text) and not re.search('[一-鿿]', text):
                    continue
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
                yield priority, value, score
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
    candidates = list(_candidates(profile, field, table))
    if not candidates:
        required = field.required or field.fallback or expected_items is not None
        return field.fallback, 'missing' if required else ''
    best = min(c[0] for c in candidates)
    found = {}
    for priority, value, score in candidates:
        if priority == best:
            found.setdefault(value, score)
    selected = list(found)[:field.limit]
    value = field.separator.join(selected)
    if field.limit == 1 and len(found) > 1:
        return value, 'conflict'
    if expected_items is not None and field.limit > 1 and len(selected) != expected_items:
        return value, 'missing'
    threshold = max(profile.threshold, .85 if field.regions else 0)
    if any(not threshold <= found[v] <= 1 for v in selected):
        return value, 'low'
    return value, 'position' if best == 2 else ''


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
        if page not in (0, 1) or _choose(profile, field, table, None) != (value, ''):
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
        value, issue = _choose(profile, field, table, expected_items)
        if recheck and issue and issue != 'conflict':
            for retry in recheck(field):
                other, problem = _choose(profile, field, list(rows(retry)), expected_items)
                if problem == 'missing':
                    continue
                if problem == 'conflict' or (issue != 'missing' and value != other):
                    issue = 'conflict'
                    break
                if not problem:
                    value, issue = other, ''
                    break
        values[field.key] = value
        if issue:
            issues.append((field.key, issue))
    raw = _TOKEN.sub(lambda m: values[m[1]], profile.template)
    stem = safe_stem(raw)
    if not stem or len(raw.encode('utf-16-le', 'ignore')) > 280:
        issues.append((tr('文件名'), 'filename'))
    return Suggestion(stem, profile.name, '、'.join(key for key, _ in issues),
                      tuple((f.key, values[f.key]) for f in profile.fields), tuple(issues))
