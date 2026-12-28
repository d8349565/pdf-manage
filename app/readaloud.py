"""Sentence boundaries, page-local text positions and Windows offline speech."""
from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Sentence:
    text: str
    boxes: tuple[tuple[float, float, float, float], ...]
    margin: str = ''


_END = re.compile(r"""[。！？!?]+[”’」』）)"']*|\.(?=\s|$)|\n+""")
_PAGE_NO = re.compile(r'[-—–·]?\s*(?:第\s*)?\d{1,5}(?:\s*/\s*\d{1,5})?\s*页?\s*[-—–·]?')


def _sentences(text, positions):
    """Keep a rectangle per line of each sentence, even across multiple spans."""
    start = 0
    for stop in [m.end() for m in _END.finditer(text)] + [len(text)]:
        while start < stop:
            end = min(stop, start + 240)
            if end < stop:
                cut = max(text.rfind(c, start + 100, end) for c in ' ，、；,;')
                if cut >= 0:
                    end = cut + 1
            spoken = ' '.join(text[start:end].split())
            if spoken:
                boxes = {}
                for char, (line, box) in zip(text[start:end], positions[start:end]):
                    if box is None or char.isspace():
                        continue
                    x, y, r, b = box
                    if line in boxes:
                        x0, y0, r0, b0 = boxes[line]
                        x, y, r, b = min(x, x0), min(y, y0), max(r, r0), max(b, b0)
                    boxes[line] = (x, y, r, b)
                yield Sentence(spoken, tuple(boxes.values()))
            start = end


def _passages(entries, height=0):
    text, positions = [], []
    previous = None
    for number, (line, chars) in enumerate(entries):
        value = ''.join(c['c'] for c, _ in chars).strip()
        if not value:
            continue
        x, y, right, bottom = line['bbox']
        if height and (bottom < height * .08 or y > height * .92) and _PAGE_NO.fullmatch(value):
            continue
        if previous:
            # Follow soft wraps. Keep headings, column changes and paragraphs separate.
            x0, y0, r0, b0 = previous
            wrapped = (y0 < y < b0 + .65 * (b0 - y0)
                       and abs(x - x0) < 2 * (b0 - y0) and x < r0)
            separator = ' ' if wrapped else '\n'
            if wrapped and text and not text[-1][-1].isascii() and not value[0].isascii():
                separator = ''
            if separator:
                text.append(separator)
                positions.append((number, None))
        for char, _ in chars:
            letter = char['c'].replace('\x00', '').replace('\u00ad', '')
            if letter:
                text.append(letter)
                positions.extend([(number, char['bbox'])] * len(letter))
        previous = line['bbox']
    result = []
    for item in _sentences(''.join(text), positions):
        # Only short lines wholly inside a page edge qualify for comparison.
        if height and len(item.boxes) == 1 and len(item.text) <= 60:
            _, y, _, bottom = item.boxes[0]
            edge = 'top' if bottom <= .08 * height else 'bottom' if y >= .92 * height else ''
            if edge and not any(c.isdigit() for c in item.text):
                item = Sentence(item.text, item.boxes, edge)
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
        items = _passages(entries)
        if ''.join(''.join(s.text.split()) for s in items) == ''.join(selection.text.split()):
            return items
    # Double clicks and reformatted table selections already have exact painted bands.
    boxes = tuple((min(x), min(y), max(x), max(y))
                  for quad in selection.quads for x, y in [tuple(zip(*quad))])
    return [Sentence(part.text, boxes) for part in _sentences(selection.text, [])]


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
