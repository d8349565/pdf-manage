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


def _field_ink_bounds(image, *, require_rule=False):
    """Measure a dark field without treating its table rules as digits."""
    low, high = image.getextrema()
    if high - low < 85:
        return None
    w, h = image.size
    # A detector can include part of the neighbouring amount. The rule
    # runs through the entire crop, unlike a decimal point or a digit.
    stripe = image.point(lambda x: 255 if x < high - (high-low)*.22 else 0)
    density = stripe.resize((w, 1), Image.Resampling.BOX).tobytes()
    margin = min(w//4, round(h*.38))
    left = max((x+1 for x in range(margin) if density[x] >= 228), default=0)
    right = min((x for x in range(w-margin, w) if density[x] >= 228), default=w)
    if require_rule and not left and right == w:
        return None
    mask = image.point(lambda x: 255 if x < (low + high) / 2 else 0)
    # Restrict the projection to the middle of the detection. Neighbouring
    # rows can intrude on both the top and bottom of an OCR box.
    band = mask.crop((0, h // 6, w, h - h // 6))
    for y in range(band.height):
        if band.crop((0, y, w, y + 1)).tobytes().count(255) > .8 * w:
            band.paste(0, (0, y, w, y + 1))
    ink = band.crop((left, 0, right, band.height)).getbbox()
    if not ink:
        return None
    a, b = left + ink[0], left + ink[2]
    if b - a < w * .36 or max(a, w - b) > h * .54:
        return None
    # A tightly cropped short word must not be mistaken for a vertical
    # line by the PDF layer. Keep some whitespace inside the detected rule.
    minimum = round(h*.75)
    if b-a < minimum and right-left >= minimum:
        a = max(left, min(right-minimum, (a+b-minimum)//2))
        b = a + minimum
    return a, b


def _trim_field(line, left, right):
    # Interpolate on both original edges. Changing x alone rotates short
    # words and can eject a slightly tilted row label.
    x0, _, x1, _ = line.bbox
    begin, end = (left-x0)/(x1-x0), (right-x0)/(x1-x0)
    q = line.polygon
    top_left, top_right, bottom_right, bottom_left = q[:2], q[2:4], q[4:6], q[6:]

    def point(start, finish, fraction):
        return tuple(a + (b-a)*fraction for a,b in zip(start, finish))

    poly = (point(top_left, top_right, begin) + point(top_left, top_right, end)
            + point(bottom_left, bottom_right, end) + point(bottom_left, bottom_right, begin))
    bounds = (min(poly[::2]), min(poly[1::2]), max(poly[::2]), max(poly[1::2]))
    return replace(line, bbox=bounds, polygon=poly)


def tighten_numeric_fields(pix, lines, cancel=None):
    """Remove only measured horizontal OCR padding on repeated numeric rows."""
    candidates = []
    for i, line in enumerate(lines):
        if line.word_box or len(line.polygon) != 8 or not 2 <= len(line.text) <= 36:
            continue
        text = ''.join(line.text.split()).strip('()（）')
        number = bool(_NUMBER.fullmatch(text))
        if not number and not re.fullmatch(r'[a-zA-Z]{2,6}', text):
            continue
        x, y, r, b = line.bbox
        h = b - y
        if not (12 <= h <= 256 and h <= r - x <= 2048):
            continue
        # The original orientation and height remain authoritative.
        a = line.polygon
        if (min(a[2]-a[0],a[4]-a[6]) < (r-x)*.8 or a[1] >= a[7] or a[3] >= a[5]
                or max(abs(a[1]-a[3]),abs(a[7]-a[5]),abs(a[0]-a[6]),abs(a[2]-a[4])) > h*.1):
            continue
        candidates.append(((y + b) / 2, i, number))
    if len(candidates) < 6:
        return lines
    groups = []
    for mid, idx, number in sorted(candidates):
        x, y, r, b = lines[idx].bbox
        if not groups or mid - groups[-1][0][0] > (b-y) * .4:
            groups.append([])
        groups[-1].append((mid, idx, number))
    rows = [row for row in groups if sum(number for _, _, number in row) >= 3]
    if len(rows) < 2:
        return lines
    result = list(lines)
    tile = p.IRect(pix.irect)
    for row in rows:
        check_cancel(cancel)
        for _, idx, number in row:
            line = lines[idx]
            x, y, r, b = line.bbox
            clip = p.IRect(round(x), round(y), round(r), round(b)) + (tile.x0, tile.y0, tile.x0, tile.y0)
            if not tile.contains(clip):
                continue
            patch = p.Pixmap(p.csGRAY, clip, 0)
            patch.copy(pix, clip)
            patch_image = Image.frombytes('L', (patch.width, patch.height), patch.samples)
            extent = _field_ink_bounds(patch_image, require_rule=not number)
            if not extent:
                continue
            left = max(x, round(x) + extent[0])
            right = min(r, round(x) + extent[1])
            if right - left < (b - y) * .72:
                continue
            result[idx] = _trim_field(line, left, right)
    return result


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
