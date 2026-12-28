"""Shape pauses in Matcha's 16 kHz mono PCM without re-synthesizing speech."""
import re


_PAUSES = {'、': 160, '，': 270, ',': 270, '：': 360, ':': 360, '；': 410, ';': 410}
_STEP = 160  # 10 ms, in samples
_BYTES_PER_MS = 32


def _quiet_spans(pcm):
    """Return sustained quiet intervals in milliseconds, including the head and tail."""
    samples = memoryview(pcm).cast('h')
    start = None
    for i in range(0, len(samples), _STEP):
        block = samples[i:i + _STEP]
        if max(block) <= 220 and min(block) >= -220:
            if start is None:
                start = i
        elif start is not None:
            yield start // 16, i // 16
            start = None
    if start is not None:
        yield start // 16, len(samples) // 16


def _interior_edits(pcm, text, speed, spans, duration):
    # The model exposes no word timestamps. Only use clear pauses matching
    # the punctuation in both count and order. Never carve a pause out of speech.
    marks = list(re.finditer(r'[，、；：,;:]', text))
    gaps = [(a, b) for a, b in spans if a > 0 and b < duration and b - a >= 150 / speed]
    if len(gaps) != len(marks) or not marks:
        return
    for (a, b), mark in zip(gaps, marks):
        if abs((a + b) / (2 * duration) - mark.start() / len(text)) > .16:
            return
    for (a, b), mark in zip(gaps, marks):
        target = round(_PAUSES[mark[0]] / speed)
        delta = target - (b - a)
        if abs(delta) < 15 or abs(delta) > 260:
            continue
        # Keep the natural transitions on both sides of the gap. Only edit
        # the near-silent middle, never a consonant or a soft word ending.
        mid = (a + b) // 2
        left = mid + min(0, delta) // 2
        right = left - min(0, delta)
        region = memoryview(pcm)[(left - 5) * _BYTES_PER_MS:(right + 5) * _BYTES_PER_MS].cast('h')
        if max(region) <= 96 and min(region) >= -96:
            yield left * _BYTES_PER_MS, right * _BYTES_PER_MS, max(0, delta) * _BYTES_PER_MS


def apply_rhythm(pcm, text, speed, boundary=''):
    """Keep one inference per sentence. Silence already present counts towards each pause."""
    if not pcm or not re.search(r'[\u3400-\u9fff]', text):
        return pcm
    duration = len(pcm) // _BYTES_PER_MS
    spans = list(_quiet_spans(pcm))
    if spans == [(0, duration)]:
        return pcm
    pieces = []
    offset = 0
    for start, end, pad in _interior_edits(pcm, text, speed, spans, duration):
        pieces.extend((pcm[offset:start], bytes(pad)))
        offset = end
    # Allow for the next Matcha utterance's typical lead-in and one player tick.
    target = {'heading': 950, 'paragraph': 760}.get(boundary, 0)
    if not target and text.rstrip(' ”’」』）)"\'').endswith(('。', '！', '？', '!', '?', '.')):
        target = 520
    tail = duration - spans[-1][0] if spans and spans[-1][1] == duration else 0
    pad = max(0, round((target - 140) / speed) - 40 - tail)
    if not pieces and not pad:
        return pcm
    pieces.extend((pcm[offset:], bytes(pad * _BYTES_PER_MS)))
    result = b''.join(pieces)
    return result if len(result) <= 16000 * 180 * 2 else pcm
