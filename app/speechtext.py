"""Spoken forms of Mandarin dates, identifiers and outline labels, independent of PDF positions."""
import re

HAN = re.compile(r'[\u3400-\u9fff]')
_DECIMAL = r'[0-9０-９]'
_HAN_NUM = r'[零〇一二三四五六七八九十百千]+'
_INTEGER = rf'(?:{_HAN_NUM}|{_DECIMAL}{{1,4}})'
_DIGITS = '零一二三四五六七八九'
_YEAR = rf'{_DECIMAL},?{_DECIMAL}{{3}}'
_YEARS = re.compile(
    rf'(?<![A-Za-z\d.])(?:({_YEAR})\s*(年?)\s*([-‐‑–—―−－~～〜]+|至|到)\s*)?({_YEAR})\s*年')
# Four digits followed by 年 are ambiguous. Look for a measurement before assuming a calendar date.
_DURATION_PREFIX = re.compile(
    r'(?:(?:距今|相距|已有|历经|历时|耗时|长达|持续|延续|经过|每隔|超过|跨越)(?:了)?|'
    r'(?:过|用|花|等|活|生存|运行|旅行|经历)了|(?:期限|时长|年限|寿命|工期)(?:为|是|约为)?)'
    r'\s*(?:已|约|大约|近|将近|超过)?\s*$')
_DURATION_SUFFIX = re.compile(r'[^\S\r\n]*(?:之久|有余|左右|以上|以下|之长|的?[^\S\r\n]*(?:历史|时间|寿命|期限|岁月|风雨))')
_CALENDAR_SUFFIX = re.compile(r'[^\S\r\n]*(?:度|初|末|底|报|春|夏|秋|冬|\d{1,2}\s*月|第.{1,3}季度)')
_ID = re.compile(r'((?:编号|编码|代码|序列号|序号|单号|票号|证号|账号|工号|学号|批号|货号|文号|案号)'
                 r'\s*(?:为|是|[:：#])?\s*)([a-zA-Z0-9０-９]+(?:[-_/][a-zA-Z0-9０-９]+)*)')
_GROUPING = re.compile(r'(?<![\d,.])\d{1,3}(?:,\d{3})+(?!\d|,\d)')
_CURRENCY_GROUPING = re.compile(r'[￥¥$€£]\s*\d{1,3}(?:，\d{3})+(?!\d|，\d)')

# Match complete outline markers, not a leading number in a filename or decimal.
_CHAPTER = re.compile(rf'^第\s*({_INTEGER})\s*(部分|[编篇章回卷节条款项部])')
_LIST = re.compile(
    rf'^(?:[（(]\s*({_INTEGER})\s*[）)]|({_INTEGER})\s*[、）)]|'
    rf'({_DECIMAL}{{1,3}}(?:[.．]{_DECIMAL}{{1,3}})*)(?:[.．](?=\s|[\u3400-\u9fff])|(?<=\d)(?=\s)))\s*')
_FILENAME = re.compile(r'^[^\s/\\:;，。；：！？]+[.．][A-Za-z][A-Za-z0-9]{0,15}(?![A-Za-z0-9])')
_ROW_MARKER = re.compile(r'^(?:[•‣●○▪▫◆◇]|[-*–—]\s+|(?:[A-Za-z]|[IVXLCDMivxlcdm]+)[.)]\s+)')
_UNIT = re.compile(
    r'(?:[a-zA-Zμ]+|[亿万千百]?(?:美元|欧元|元|吨|人|件)|[千厘毫微纳公]?[米克升瓦安伏焦帕秒]|'
    r'公斤|公里|小时|分钟|年|月|日|度|[万亿%％℃°])')
_QUANTITY = re.compile(rf'(?<!\d)[￥¥$€£]?{_DECIMAL}+(?:[.．,，]{_DECIMAL}+)*[^\S\r\n]*{_UNIT.pattern}')


def numeric_spans(text):
    """Keep a number together with the label or unit that determines its spoken form."""
    for pattern in (_ID, _QUANTITY):
        for match in pattern.finditer(text):
            yield match.span()
    for match in _YEARS.finditer(text):
        before, after = _year_context(match)
        yield (before.start() if before else match.start(), after.end() if after else match.end())


def _digits(text):
    return ''.join(_DIGITS[int(c)] if c.isdecimal() else c for c in text)


def _number(text):
    """Cardinals up to four digits. Preserve significant zeroes in identifiers."""
    if not text.isdecimal():
        return text
    if len(text) > 1 and int(text[0]) == 0:
        return _digits(text)
    out = ''
    for unit, c in zip('千百十 '[-len(text):], text):
        if int(c):
            if len(text) != 2 or unit != '十' or int(c) != 1:
                out += _DIGITS[int(c)]
            out += unit.strip()
        elif out and not out.endswith('零'):
            out += '零'
    return out.rstrip('零') or '零'


def _year_context(match):
    text = match.string
    before = _DURATION_PREFIX.search(text, max(0, match.start() - 24), match.start())
    after = _CALENDAR_SUFFIX.match(text, match.end()) or _DURATION_SUFFIX.match(text, match.end())
    return before, after


def _years(match):
    first, unit, separator, last = match.groups()
    before, after = _year_context(match)
    duration = (not after or after.re is not _CALENDAR_SUFFIX) and (
        before or after or re.search(r'[,，]', match[0]))

    def read(value):
        value = value.replace(',', '')
        if duration or (not first and not 1000 <= int(value) < 3000):
            return _number(value)
        return _digits(value)

    lead = read(first) + unit + ('到' if separator == '到' else '至') if first else ''
    return lead + read(last) + '年'


def outline(text):
    """Return (end, spoken marker) for a heading or an enumerated item at a line start."""
    if _FILENAME.match(text):
        return None
    if match := _CHAPTER.match(text):
        tail = text[match.end():]
        # Keep article references in running prose intact. Chapters may have compact titles.
        if (not tail or tail[0] in '、:：' or tail[0].isspace() or
                match[2] in ('编', '章', '回', '卷', '篇', '部分') and
                not re.search(r'[，。！？；,.!?;]', tail)):
            return len(text) - len(tail.lstrip(' 、:：\t\u3000')), '第' + _number(match[1]) + match[2]
        return None
    if not (match := _LIST.match(text)):
        return None
    value = next(v for v in match.groups() if v)
    label = match[0].strip()
    rest = text[match.end():]
    levels = re.split('[.．]', value)
    # A bare decimal followed by whitespace is ambiguous. Never turn its fraction
    # into a cardinal (e.g. 3.14 into "three point fourteen").
    if match[3] and label[-1].isdecimal() and len(levels) < 3:
        return None
    if match[2] and re.match(rf'{_INTEGER}、', rest):
        return None
    return match.end(), '点'.join(_number(n) for n in levels)


def starts_item(text):
    """Layout-only list markers do not change the language or the spoken text."""
    return bool(_ROW_MARKER.match(text) or outline(text))


def bilingual_text(text):
    """Change only the audio copy. Keep native English, decimal and ISO date handling."""
    title = outline(text)
    if title and HAN.search(text):
        end, label = title
        # Separate synthesis prevents the list number's tone from following the title.
        text = (label + '\n' + text[end:]).rstrip()
    text = _YEARS.sub(_years, text)
    text = _ID.sub(lambda m: m[1] + _digits(m[2]), text)
    # Only a currency prefix makes a fullwidth comma unambiguously part of an amount.
    text = _CURRENCY_GROUPING.sub(lambda m: m[0].replace('，', ''), text)
    return _GROUPING.sub(lambda m: m[0].replace(',', ''), text)
