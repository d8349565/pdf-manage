"""Sentence boundaries, page-local text positions and Windows offline speech."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field, replace
import re

from app.speechtext import HAN, numeric_spans, starts_item


@dataclass(frozen=True)
class Sentence:
    text: str
    boxes: tuple[tuple[float, float, float, float], ...]
    # Shared by every part of a complete physical header/footer line.
    margin: tuple[str, str] | None = None
    # One source glyph per non-space character, in reading order.
    glyphs: tuple = field(default=(), repr=False, compare=False)
    boundary: str = ''
    # Original sentence index and character offset, shared with pre-clause listening history.
    source: tuple[int, int] = field(default=(0, 0), compare=False)
    # Changes of mapping only: (local position, legacy sentence, legacy offset).
    continuations: tuple[tuple[int, int, int], ...] = field(default=(), compare=False)

    def history_at(self, offset):
        for local, index, start in reversed(self.continuations):
            if offset >= local:
                return index, start + offset - local
        return self.source[0], self.source[1] + offset

    def resume_at(self, index, offset):
        for local, old_index, start in reversed(self.continuations):
            if old_index == index and start <= offset:
                target = local + offset - start
                return target if target < len(self.text) else 0
        target = offset - self.source[1]
        return target if self.source[0] == index and 0 <= target < len(self.text) else 0

    def from_offset(self, offset):
        if not self.glyphs or not 0 < offset < len(self.text):
            return self
        skip = sum(not c.isspace() for c in self.text[:offset])
        glyphs = self.glyphs[skip:]
        return replace(self, text=self.text[offset:], boxes=_bands(glyphs), glyphs=glyphs)


def _bands(glyphs):
    boxes = {}
    for line, (x, y, r, b) in glyphs:
        if line in boxes:
            x0, y0, r0, b0 = boxes[line]
            x, y, r, b = min(x, x0), min(y, y0), max(r, r0), max(b, b0)
        boxes[line] = (x, y, r, b)
    return tuple(boxes.values())


def speech_start(items, x, y, *, strict=False):
    """Resolve a PDF point against the same glyphs used for playback and highlighting."""
    best = None
    for i, item in enumerate(items):
        for j, (_, (left, top, right, bottom)) in enumerate(item.glyphs):
            if strict and not (left <= x <= right and top <= y <= bottom):
                continue
            # Favour the touched line when clicking in the gutter or between words.
            dx = max(left - x, x - right, 0)
            dy = max(top - y, y - bottom, 0)
            rank = (dx * dx + 4 * dy * dy, abs(left + right - 2 * x) + abs(top + bottom - 2 * y), i, j)
            if best is None or rank < best:
                best = rank
    if best is None:
        return None
    _, _, i, j = best
    text = items[i].text
    offset = [m.start() for m in re.finditer(r'\S', text)][j]
    # Start at the beginning of a word, amount or reference, even on a separator.
    for token in _TOKEN.finditer(text):
        if token.start() <= offset < token.end():
            offset = token.start()
            break
    if not any(c.isalnum() for c in text[offset:]):
        return (i + 1, 0) if i + 1 < len(items) else (i, 0)
    return i, offset


_END = re.compile(r"""[。！？!?]+[”’」』）)"']*|\.(?=\s|$)|\n+""")
_PAGE_NO = re.compile(r'[-—–·]?\s*(?:第\s*)?\d{1,5}(?:\s*/\s*\d{1,5})?\s*页?\s*[-—–·]?')


def _history_positions(text):
    """Retain the original listening-position format. These cuts never drive playback."""
    start = 0
    index = 0
    for stop in [m.end() for m in _END.finditer(text)] + [len(text)]:
        while start < stop:
            end = min(stop, start + 240)
            if end < stop:
                # A hard length limit should not strand the last one or two glyphs.
                end = min(end, stop - 18)
                cut = max(text.rfind(c, start + 100, end) for c in ' ，、；,;')
                if cut >= 0:
                    end = cut + 1
            if spoken := ' '.join(text[start:end].split()):
                for offset, char in enumerate(spoken):
                    if not char.isspace():
                        yield index, offset
                index += 1
            start = end


def _source_map(spoken, history):
    """Physical line breaks can change, but the non-space glyphs keep their order."""
    source = next(history)
    index, start = source
    links = []
    for local, char in enumerate(spoken[1:], 1):
        if char.isspace():
            continue
        old_index, offset = next(history)
        if old_index != index or offset != start + local:
            links.append((local, old_index, offset))
            index, start = old_index, offset - local
    return source, tuple(links)


# Avoid cuts inside an address, code, date or grouped/decimal amount.
_TOKEN = re.compile(
    r"(?:https?://|www\.)[a-zA-Z0-9_~:/?#@%&=+.,-]+|"
    r"[￥¥$€£]?[a-zA-Z０-９0-9]+(?:[._/@+‐–—-][a-zA-Z０-９0-9]+|(?<=\d)[,，:]\d+)*[%％]?", re.I)
_ABBREVIATION = re.compile(r'\b(?:Mr|Mrs|Ms|Dr|Prof|No|e\.g|i\.e|[A-Z](?:\.[A-Z])+)\.$', re.I)
_OUTLINE_PERIOD = re.compile(r'\s*(?:\d+(?:\.\d+)*|[A-Za-z]|[IVXLCDM]+)\.')
_SAME_LINE = re.compile(r'[^\S\r\n]*\S')


def _sentence_spans(text, protected):
    """Ignore decimal/list periods and embedded URL punctuation, but retain real line breaks."""
    start = 0
    for mark in _END.finditer(text):
        end = mark.end()
        if end in protected and mark[0][0] != '\n':
            continue
        if mark[0] == '.' and (following := _SAME_LINE.match(text, end)):
            if (_ABBREVIATION.search(text[max(start, end - 16):end]) or
                    _OUTLINE_PERIOD.fullmatch(text, start, end) or
                    (HAN.search(following[0]) and re.search(r'\b(?:Inc|Ltd|Co|Corp)\.$', text[max(0, end - 8):end]))):
                continue
        yield start, end
        start = end
    if start < len(text):
        yield start, len(text)


def _clause_spans(text, start, stop, protected, positions):
    """Prefer whole clauses. For long quotes or OCR prose use inner pauses, wraps or word gaps."""
    chinese = HAN.search(text, start, stop)
    # The speech frontend otherwise splits internally, leaving the whole passage highlighted.
    limit = 60 if chinese else 180
    depth = 0
    pauses, inner, gaps = [], [], []
    for i in range(start, stop):
        ch = text[i]
        if ch in '（(【[《“‘「『':
            depth += 1
        elif ch in '）)】]》”’」』':
            depth = max(0, depth - 1)
        cut = i + 1
        if cut in protected or cut == stop:
            continue
        if ch in '，,；;：':
            # A Latin comma in a mixed-language name belongs to the name.
            if ch == ',' and i > start and text[i - 1].isascii() and text[cut:cut + 3].lstrip()[:1].isascii():
                continue
            (inner if depth else pauses).append(cut)
        elif (ch.isspace() or ch == '、' or
              (positions and positions[i][0] != positions[cut][0])):
            gaps.append(cut)
    # Keep short lead-ins with the next phrase. Short ordinary sentences need no extra pause.
    if chinese and stop - start >= limit // 2:
        for cut in pauses:
            if cut - start >= 10 and stop - cut >= 8:
                yield from _bounded_spans(start, cut, limit, protected, inner, gaps)
                start = cut
    yield from _bounded_spans(start, stop, limit, protected, inner, gaps)


def _bounded_spans(start, stop, limit, protected, inner, gaps):
    while stop - start > limit:
        # Balance the tail instead of stranding a few glyphs on the next highlight.
        pieces = (stop - start + limit - 1) // limit
        target = start + (stop - start) // pieces
        high = min(start + limit, stop - 8)
        low = start + limit // 3
        cut = None
        for options in (inner, gaps):
            choices = options[bisect_right(options, low):bisect_right(options, high)]
            if choices:
                cut = min(choices, key=lambda point: abs(target - point))
                break
        if cut is None:
            cut = min((p for p in range(low, high + 1) if p not in protected),
                      key=lambda p: abs(target - p), default=high)
            # A single long identifier can exceed the normal limit. Bound pathological input.
            while cut in protected and cut < min(start + 240, stop):
                cut += 1
        yield start, cut
        start = cut
    if start < stop:
        yield start, stop


def _sentences(text, positions, edges=None, history_text=None):
    """Use the same source ranges for speech, PDF glyphs, jumps and listening history."""
    history = _history_positions(history_text if history_text is not None else text)
    protected = {i for m in _TOKEN.finditer(text) for i in range(m.start() + 1, m.end())}
    for start, end in numeric_spans(text):
        protected.update(range(start + 1, end))
    for first, stop in _sentence_spans(text, protected):
        for start, end in _clause_spans(text, first, stop, protected, positions):
            while start < end and text[start].isspace():
                start += 1
            if start == end:
                continue
            spoken = ' '.join(text[start:end].split())
            glyphs = tuple(pos for char, pos in zip(text[start:end], positions[start:end])
                           if pos[1] is not None and not char.isspace())
            boxes = _bands(glyphs)
            margin = edges.get(glyphs[0][0]) if edges and len(boxes) == 1 else None
            boundary = ''
            if end == stop and '\n' in text[end - 1:end + 1]:
                boundary = 'paragraph'
                if (not text[first:start].strip() and len(spoken) <= 48 and
                        (starts_item(spoken) or len(spoken) <= 24 and not re.search(r'[，。、！？：；,.?!;:]', spoken))):
                    boundary = 'heading'
            source, links = _source_map(spoken, history)
            yield Sentence(spoken, boxes, margin, glyphs, boundary, source, links)


def _wrapped(previous, current, clipped):
    (left, top, right, bottom), last = previous
    x, y, r, b = current
    h = bottom - top
    if h <= 0 or not (.65 * h <= b - y <= 1.45 * h and x < right):
        return False
    if not (.35 * h < y - top <= 3 * h) or x - left > .85 * h:
        return False
    # The first selected line can be just the last character at the far right.
    if clipped and x < left and (not last[-1].isascii() or y - top <= 1.65 * h):
        return True
    if y - top <= 1.65 * h and left - x < 2 * h:
        return True
    # Double-spaced Chinese prose often starts several characters to the
    # right of the following line. Avoid joining short standalone headings.
    return (left - x <= 4.5 * h and not last[-1].isascii()
            and (len(last) >= 10 or last.endswith(('，', '、', '；')) or '。' in last))


def _passages(entries, height=0, *, selection=False):
    text, positions = [], []
    history = []
    edges = {}
    previous = None
    for number, (line, chars) in enumerate(entries):
        letters = [(c, char['bbox']) for char, _ in chars for c in char['c'] if c not in '\x00\u00ad']
        value = ''.join(c for c, _ in letters).strip()
        if not value:
            continue
        x, y, right, bottom = line['bbox']
        if height and (bottom < height * .08 or y > height * .92) and _PAGE_NO.fullmatch(value):
            continue
        if height and len(value) <= 60 and not any(c.isdigit() for c in value):
            edge = 'top' if bottom <= .08 * height else 'bottom' if y >= .92 * height else ''
            if edge:
                edges[number] = edge, ' '.join(value.split())
        if previous:
            wrapped = _wrapped(previous, line['bbox'], selection and number == 1)
            separator = ' ' if wrapped else '\n'
            if wrapped and text and not text[-1][-1].isascii() and not value[0].isascii():
                separator = ''
            # Preserve the pre-upgrade line joins for the listening-position format.
            old_item = re.match(r'^(?:[一二三四五六七八九十]+、|[（(][一二三四五六七八九十0-9]+[）)])', value)
            history.append('\n' if old_item else separator)
            if starts_item(value):
                separator = '\n'
            elif wrapped and (re.search(r'\d[,，.]$', previous[1]) and value[0].isdecimal() or
                              previous[1][-1].isdecimal() and re.match(r'[,，.]\d', value)):
                separator = ''
            if separator:
                text.append(separator)
                positions.append((number, None))
        history.append(value)
        start = next(i for i, (c, _) in enumerate(letters) if not c.isspace())
        for letter, box in letters[start:start + len(value)]:
            text.append(letter)
            positions.append((number, box))
        previous = line['bbox'], value
    return list(_sentences(''.join(text), positions, edges, ''.join(history)))


def page_sentences(snapshot):
    from app.pdfedits import SelectionLayout
    raw = snapshot['raw']
    layout = SelectionLayout(raw)
    entries, _ = layout._page_reading_order() if layout.gutters else layout.page
    return _passages(entries, raw.get('height', 0)), snapshot['matrix']


def selection_sentences(selection):
    """Never infer extra text from the bounding rectangle of a selection."""
    raw = selection._selected_raw
    if raw:
        entries = [(line, [(char, span) for span in line['spans'] for char in span['chars']])
                   for block in raw['blocks'] for line in block['lines']]
        items = _passages(entries, selection=True)
        if ''.join(''.join(s.text.split()) for s in items) == ''.join(selection.text.split()):
            return items
    # Double clicks and reformatted table selections already have exact painted bands.
    boxes = tuple((min(x), min(y), max(x), max(y))
                  for quad in selection.quads for x, y in [tuple(zip(*quad))])
    return [replace(part, boxes=boxes) for part in _sentences(selection.text, [])]


class WindowsVoice:
    """SAPI owns the audio thread. Only non-blocking playback runs on the GUI thread."""
    _ASYNC = 1
    _PURGE = 2
    _PLAIN_TEXT = 16

    def __init__(self):
        from win32com.client.dynamic import Dispatch
        self.voice = Dispatch('SAPI.SpVoice')
        tokens = self.voice.GetVoices()
        self.tokens = {}
        self.voices = {}
        self.languages = {}
        for i in range(tokens.Count):
            token = tokens.Item(i)
            # A registered SAPI provider may be an online service. Only offer
            # Microsoft's installed Windows voices as the offline fallback.
            if not token.Id.rsplit('\\', 1)[-1].upper().startswith(('TTS_MS_', 'MSTTS_')):
                continue
            self.tokens[token.Id] = token
            self.voices[token.Id] = token.GetDescription()
            try:
                self.languages[token.Id] = int(token.GetAttribute('Language').split(';')[0], 16) & 0x3ff
            except Exception:
                pass
        if not self.tokens:
            raise RuntimeError('No local speech voices')
        self.current = None
        self.paused = False

    def speak(self, text, preferred, rate):
        language = 4 if re.search(r'[\u3400-\u9fff]', text) else 9 if re.search('[a-zA-Z]', text) else None
        key = preferred if preferred in self.tokens else next(
            (k for k, lang in self.languages.items() if lang == language), self.current or next(iter(self.tokens)))
        if key != self.current:
            self.voice.Voice = self.tokens[key]
            self.current = key
        self.voice.Rate = rate
        # PDF text (including literal angle brackets) must never be interpreted as speech XML.
        self.voice.Speak(text, self._ASYNC | self._PURGE | self._PLAIN_TEXT)

    def finished(self):
        if not self.voice.WaitUntilDone(0):
            return False
        if self.voice.Status.LastHResult:
            raise RuntimeError('Speech playback failed')
        return True

    def pause(self):
        self.voice.Pause()
        self.paused = True

    def resume(self):
        self.voice.Resume()
        self.paused = False

    def stop(self):
        self.voice.Speak('', self._ASYNC | self._PURGE | self._PLAIN_TEXT)
        if self.paused:
            self.resume()
