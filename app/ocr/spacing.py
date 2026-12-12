"""Check ambiguous spacing against the ink in a small crop of the original page."""
from dataclasses import replace
import re
from statistics import median

import pymupdf as p
from PIL import Image

from app.output import check_cancel


_PARENTHETICAL = re.compile(r'([\u3400-\u9fff]+)[（(][\u3400-\u9fff]+[）)]')
_CODE = re.compile(r'(?=.*[A-Za-z/])(?=.*[0-9])[A-Za-z0-9./-]+')
_NUMBER = re.compile(r'[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?%?')
_WIDE_SLASH = re.compile(r'([0-9]+)／([0-9]+)')


def _ink_spacing(text, image, confidence=1):
    """Only change punctuation width or spaces with visible separation in the scan."""
    low, high = image.getextrema()
    if high - low < 80:
        return None
    mask = image.point(lambda v: 255 if v < (low + high) / 2 else 0)
    runs = [m.span() for m in re.finditer(b'\x01+', bytes(mask.getprojection()[0]))]
    if len(runs) < 2:
        return None
    left, top, _, bottom = mask.getbbox()
    height = bottom - top
    if height < 12:
        return None
    gaps = [(b[0] - a[1]) / height for a, b in zip(runs, runs[1:])]
    label = _PARENTHETICAL.fullmatch(text)
    if label:
        if len(runs) < 4:
            return None
        # A full-width opening parenthesis has space *before* its narrow
        # stroke. Check the widths of the surrounding groups, since the
        # radicals of one Han character can form several separate ink runs.
        i = gaps.index(max(gaps)) + 1
        prefix = len(label[1])
        inner = len(text) - prefix - 2
        if (i < len(runs) - 2 and .45 <= gaps[i - 1] < .9 and max(gaps[i], gaps[-1]) < .25
                and abs((runs[i - 1][1] - left) / height - prefix) < .35
                and abs((runs[-2][1] - runs[i + 1][0]) / height - inner) < .35
                and all(.1 < (x1 - x0) / height < .45 for x0, x1 in (runs[i], runs[-1]))):
            return text[:prefix] + '（' + text[prefix + 1:-1] + '）'
        return None
    if len(runs) != len(text) or max(gaps) >= .7:
        return None
    if _NUMBER.fullmatch(text):
        # Two narrow digits (e.g. 11) can have a large ink gap even though
        # they have the same pitch as every other digit in a printed amount.
        pitches = [(sum(b) - sum(a)) / 2 for i, (a, b) in enumerate(zip(runs, runs[1:]))
                   if text[i:i+2].isdigit()]
        if len(pitches) < 3:
            return text if max(gaps) < .35 else None
        if max(pitches) > 1.4 * median(pitches) or max(gaps) >= .5:
            return None
        return text
    slash = _WIDE_SLASH.fullmatch(text)
    if slash:
        # Full-width slash and a padded ASCII slash can look alike. Only
        # prefer the latter between ASCII numbers when both gaps are visible.
        i = len(slash[1])
        if confidence < .9 and min(gaps[i - 1], gaps[i]) > .36 and max(gaps) < .7:
            return slash[1] + ' / ' + slash[2]
        return None
    result = text[0]
    for a, b, gap in zip(text, text[1:], gaps):
        if gap > .36 and (a.isalpha() != b.isalpha() or '/' in (a, b)):
            result += ' '
        result += b
    return result


def _adjacent(a, b):
    if not (a.word_box and b.word_box):
        return False
    left, right = p.Rect(a.bbox), p.Rect(b.bbox)
    h = min(left.height, right.height)
    return (abs(left.y0 - right.y0) < .1 * h and abs(left.y1 - right.y1) < .1 * h
            and -.1 * h < right.x0 - left.x1 < .55 * h)


def refine_spacing(pix, lines, cancel=None):
    """Read small patches of the tile we already rendered, in local coordinates."""
    tile = p.IRect(pix.irect)
    start = 0
    while start < len(lines):
        end = start + 1
        while end < len(lines) and _adjacent(lines[end - 1], lines[end]):
            end += 1
        group = lines[start:end]
        start = end
        text = ''.join(part.text for part in group)
        compact = ''.join(text.split())
        number = (len(group) > 1 or compact != text) and _NUMBER.fullmatch(compact)
        if number:
            text = compact
        label = _PARENTHETICAL.fullmatch(text)
        if not (3 <= len(text) <= 32 and (number or label or _CODE.fullmatch(text) or _WIDE_SLASH.fullmatch(text))):
            yield from group
            continue
        first, last = group[0], group[-1]
        box = p.Rect(first.bbox) | p.Rect(last.bbox)
        if not (12 <= box.height <= 256 and box.height < box.width <= 2048):
            yield from group
            continue
        check_cancel(cancel)
        pad = box.height * .25
        clip = (box + (tile.x0 - pad, tile.y0, tile.x0 + pad, tile.y0)).irect & tile
        if clip.is_empty:
            yield from group
            continue
        patch = p.Pixmap(p.csGRAY, clip, 0)
        patch.copy(pix, clip)
        confidence = min(part.confidence for part in group)
        value = _ink_spacing(text, Image.frombytes('L', (patch.width, patch.height), patch.samples), confidence)
        if value is None:
            yield from group
            continue
        polygon = first.polygon[:2] + last.polygon[2:6] + first.polygon[6:]
        yield replace(first, text=value, bbox=tuple(box), polygon=polygon, confidence=confidence)
