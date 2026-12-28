"""Sentence boundaries, page-local text positions and Windows offline speech."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re


@dataclass(frozen=True)
class Sentence:
    text: str
    boxes: tuple[tuple[float, float, float, float], ...]
    margin: str = ''
    # One source glyph per non-space character, in reading order.
    glyphs: tuple = field(default=(), repr=False, compare=False)
    boundary: str = ''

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
    # Do not start an English word or a number halfway through.
    if text[offset].isascii() and text[offset].isalnum():
        while offset and text[offset - 1].isascii() and text[offset - 1].isalnum():
            offset -= 1
    if not any(c.isalnum() for c in text[offset:]):
        return (i + 1, 0) if i + 1 < len(items) else (i, 0)
    return i, offset


_END = re.compile(r"""[。！？!?]+[”’」』）)"']*|\.(?=\s|$)|\n+""")
_PAGE_NO = re.compile(r'[-—–·]?\s*(?:第\s*)?\d{1,5}(?:\s*/\s*\d{1,5})?\s*页?\s*[-—–·]?')


def _sentences(text, positions):
    """Keep a rectangle per line of each sentence, even across multiple spans."""
    start = 0
    for stop in [m.end() for m in _END.finditer(text)] + [len(text)]:
        while start < stop:
            end = min(stop, start + 240)
            if end < stop:
                # A hard length limit should not strand the last one or two glyphs.
                end = min(end, stop - 18)
                cut = max(text.rfind(c, start + 100, end) for c in ' ，、；,;')
                if cut >= 0:
                    end = cut + 1
            spoken = ' '.join(text[start:end].split())
            if spoken:
                glyphs = tuple(pos for char, pos in zip(text[start:end], positions[start:end])
                               if pos[1] is not None and not char.isspace())
                boundary = ''
                if end == stop and '\n' in text[end - 1:end + 1]:
                    boundary = 'paragraph'
                    if (len(spoken) <= 24 and (start == 0 or text[start - 1] == '\n')
                            and not re.search(r'[，。、！？：；,.?!;:]', spoken)):
                        boundary = 'heading'
                yield Sentence(spoken, _bands(glyphs), glyphs=glyphs, boundary=boundary)
            start = end


def _wrapped(previous, current, value, clipped):
    (left, top, right, bottom), last = previous
    x, y, r, b = current
    h = bottom - top
    if h <= 0 or not (.65 * h <= b - y <= 1.45 * h and x < right):
        return False
    if not (.35 * h < y - top <= 3 * h) or x - left > .85 * h:
        return False
    if re.match(r'^(?:[一二三四五六七八九十]+、|[（(][一二三四五六七八九十0-9]+[）)])', value):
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
    previous = None
    for number, (line, chars) in enumerate(entries):
        letters = [(c, char['bbox']) for char, _ in chars for c in char['c'] if c not in '\x00\u00ad']
        value = ''.join(c for c, _ in letters).strip()
        if not value:
            continue
        x, y, right, bottom = line['bbox']
        if height and (bottom < height * .08 or y > height * .92) and _PAGE_NO.fullmatch(value):
            continue
        if previous:
            wrapped = _wrapped(previous, line['bbox'], value, selection and number == 1)
            separator = ' ' if wrapped else '\n'
            if wrapped and text and not text[-1][-1].isascii() and not value[0].isascii():
                separator = ''
            if separator:
                text.append(separator)
                positions.append((number, None))
        start = next(i for i, (c, _) in enumerate(letters) if not c.isspace())
        for letter, box in letters[start:start + len(value)]:
            text.append(letter)
            positions.append((number, box))
        previous = line['bbox'], value
    result = []
    for item in _sentences(''.join(text), positions):
        # Only short lines wholly inside a page edge qualify for comparison.
        if height and len(item.boxes) == 1 and len(item.text) <= 60:
            _, y, _, bottom = item.boxes[0]
            edge = 'top' if bottom <= .08 * height else 'bottom' if y >= .92 * height else ''
            if edge and not any(c.isdigit() for c in item.text):
                item = replace(item, margin=edge)
        result.append(item)
    return result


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
