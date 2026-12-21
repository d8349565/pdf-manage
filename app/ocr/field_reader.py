"""Recognize upright, boxed form fields without running the text detector.

This module belongs to the optional OCR worker only. An empty result means
the host must run its regular detector on the same page.
"""
import unicodedata

import cv2
import numpy as np
from rapidocr.ch_ppocr_rec import TextRecInput


def _text_bands(ink):
    """Find possible lines after grid removal, independent of paper aspect ratio."""
    height, width = ink.shape
    span = max(6, round(max(height, width)/80))
    merged = cv2.dilate(ink, np.ones((3, span), np.uint8))
    boxes = []
    for contour in cv2.findContours(merged, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        x, y, w, h = cv2.boundingRect(contour)
        if 7 <= h <= .095*height and 2.3*h <= w <= 25*h and w >= width*.042:
            density = cv2.countNonZero(ink[y:y+h, x:x+w]) / (w*h)
            if .08 < density < .67:
                boxes.append((x, y, w, h))
    boxes.sort(key=lambda b: min(b[2]/b[3], 10)*b[3]**.5, reverse=True)
    return boxes


def page_turn(engine, path):
    """Clockwise correction, or None when lines disagree or are too sparse."""
    gray = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    scale = 1050 / max(gray.shape)
    if scale < 1:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
    length = max(28, int(max(ink.shape)*.045))
    for kernel in ((1, length), (length, 1)):
        bars = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones(kernel, np.uint8))
        ink = cv2.subtract(ink, cv2.dilate(bars, np.ones((3, 3), np.uint8)))
    axes = [_text_bands(ink), _text_bands(np.ascontiguousarray(ink.T))]
    scores = [sum(min(w/h, 10) for _, _, w, h in boxes[:12]) for boxes in axes]
    if max(scores) < 9 or max(scores) < 1.7*min(scores):
        return None
    vertical = scores[1] > scores[0]
    if vertical:
        gray = cv2.rotate(gray, cv2.ROTATE_90_CLOCKWISE)
    # The existing 0/180 classifier only sees short line crops, never a whole page.
    crops = []
    for x, y, w, h in axes[int(vertical)][:7]:
        if vertical:
            x = gray.shape[1]-x-w
        pad = max(1, int(h*.13))
        region = gray[max(0, y-pad):y+h+pad, x:x+w]
        crops.append(cv2.cvtColor(region, cv2.COLOR_GRAY2BGR))
    votes = [int(label) for label, score in engine.text_cls(crops).cls_res
             if label in ('0', '180') and score >= .90]
    if len(votes) < 3 or len(votes) < len(crops)*.6:
        return None
    winner = 180 if votes.count(180) > votes.count(0) else 0
    if votes.count(winner) < len(votes)*.8:
        return None
    return (90 if vertical else 0) + winner


def _runs(active, gap):
    indices = np.flatnonzero(active)
    if not len(indices):
        return []
    breaks = np.flatnonzero(np.diff(indices) > gap + 1) + 1
    return [(int(run[0]), int(run[-1])+1) for run in np.split(indices, breaks)]


def _rules(ink, axis):
    """Return the spans occupied by long table rulings, allowing slight tilt."""
    length = ink.shape[axis]
    k = max(18, min(90, length // 9))
    thick = cv2.dilate(ink, np.ones((3, 1) if axis == 1 else (1, 3), np.uint8))
    kernel = np.ones((1, k) if axis == 1 else (k, 1), np.uint8)
    counts = np.count_nonzero(cv2.morphologyEx(thick, cv2.MORPH_OPEN, kernel), axis=axis)
    return [(a, b) for a, b in _runs(counts > max(5, length*.04), 3)
            if counts[a:b].sum() > length*.58 and b-a < length*.055]


def _compact(text):
    return ''.join(unicodedata.normalize('NFKC', text).split()).strip(':')


def _bounds(ink, x, y, right, bottom):
    if right <= x or bottom <= y:
        return None
    dx, dy, w, h = cv2.boundingRect(ink[y:bottom, x:right])
    if w < 4 or h < 6:
        return None
    return x+dx, y+dy, x+dx+w, y+dy+h


def _rows(ink, rect, title=False):
    x, y, right, bottom = rect
    area = ink[y:bottom, x:right]
    rules = _rules(area, 1)
    if rules:
        area = area[:rules[0][0]]
    width = ink.shape[1]
    boxes = []
    for top, end in _runs(np.count_nonzero(area, axis=1) > 1, max(3, width//240)):
        height = end-top
        if not width*.006 < height < width*.07:
            continue
        for start, stop in _runs(np.any(area[top:end], axis=0), int(height*(1.25 if title else 1.55))):
            if stop-start > 1.5*height:
                box = _bounds(ink, x+start, y+top, x+stop, y+end)
                if box and box[0] > x and box[2] < right and box[1] > y:
                    boxes.append(box)
    return boxes


def _grid(ink, rect):
    """Read header candidates only. No data from adjacent columns goes to OCR."""
    x, y, right, bottom = rect
    width = ink.shape[1]
    # Look past a field edge for the closing rule, never for a field value.
    area = ink[y:bottom, x:right+int(width*.055)]
    horizontal = _rules(area, 1)
    if len(horizontal) < 3:
        return {}
    vertical = _rules(area[horizontal[0][0]:horizontal[-1][1]], 0)
    columns = {}
    for (_, left), (end, _) in zip(vertical, vertical[1:]):
        if end-left < width*.04 or x+(end+left)/2 > right:
            continue
        cells = [(x+left+1, y+top+1, x+end-1, y+bot-1)
                 for (_, top), (bot, _) in zip(horizontal, horizontal[1:])]
        header = _bounds(ink, *cells[0])
        # If a closing line is missing, the unbounded next row may still
        # contain a product. Never pass off a partial table as a complete one.
        last = y + horizontal[-1][1]
        tail = ink[last:min(bottom, last+cells[-1][3]-cells[-1][1]), x+left+2:x+end-2]
        # A footer after an already empty grid row is outside the item list.
        if header and (np.count_nonzero(tail) < width*.04 or not _bounds(ink, *cells[-1])):
            columns[header] = cells[1:]
    return columns


def _column(ink, cells, limit):
    """Fail closed on a gap, a broken rule, or a cell containing multiple lines."""
    normal = np.median([bottom-y for _, y, _, bottom in cells])
    found = []
    empty = False
    for cell in cells:
        x, y, right, bottom = cell
        if not .55*normal <= bottom-y <= 1.5*normal:
            return []
        box = _bounds(ink, *cell)
        if not box:
            if np.count_nonzero(ink[y:bottom, x:right]) > 8:
                return []
            empty = True
            continue
        a, b, c, d = box
        if (empty or min(a-x, b-y, right-c, bottom-d) < 1 or
                d-b > .85*(bottom-y) or c-a < .6*(d-b) or
                len(_runs(np.any(ink[b:d, a:c], axis=1), max(3, (d-b)//5))) != 1):
            return []
        found.append(box)
        if len(found) == limit:
            break
    return found


def _recognize(engine, image, boxes, pad=.22):
    if not 0 < len(boxes) <= 24:
        return []
    crops = []
    for x, y, right, bottom in boxes:
        height = bottom-y
        if height < 6 or right-x > 35*height:
            return []
        p = max(2, round(height*pad))
        crop = cv2.copyMakeBorder(image[y:bottom, x:right], p, p, p, p, cv2.BORDER_CONSTANT, value=255)
        crops.append(cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR))
    result = engine.text_rec(TextRecInput(img=crops))
    if not result.txts or len(result.txts) != len(boxes) or len(result.scores) != len(boxes):
        return []
    return list(zip(boxes, result.txts, result.scores))


def _fields(engine, image, ink, fields):
    height, width = ink.shape
    candidates = []
    for rect, limit, anchors in fields:
        x, y, right, bottom = rect
        area = (max(0, round((x-.012)*width)), max(0, round((y-.01)*height)),
                min(width, round((right+.012)*width)), min(height, round((bottom+.01)*height)))
        columns = _grid(ink, area) if limit > 1 else {}
        boxes = list(columns) if limit > 1 else _rows(ink, area)
        if not boxes:
            return []
        candidates.append((boxes, columns, limit, {_compact(a) for a in anchors if _compact(a)}))
    reads = _recognize(engine, image, [box for boxes, *_ in candidates for box in boxes])
    values, products = [], []
    for boxes, columns, limit, anchors in candidates:
        matches = []
        for box, text, score in reads:
            if box not in boxes:
                continue
            clean = _compact(text)
            if (clean in anchors if columns else any(clean.startswith(a) for a in anchors)):
                matches.append((box, text, score))
        if len(matches) != 1:
            return []
        match = matches[0]
        values.append(match)
        if columns:
            cells = _column(ink, columns[match[0]], limit)
            if not cells:
                return []
            products.extend(cells)
    if products:
        items = _recognize(engine, image, products)
        if len(items) != len(products) or len({_compact(t) for _, t, _ in items}) != len(items):
            return []
        values.extend(items)
    # A second crop with different padding catches unstable glyphs and digits.
    check = _recognize(engine, image, [v[0] for v in values], .31)
    if len(check) != len(values):
        return []
    for (_, text, score), (_, other, confidence) in zip(values, check):
        if text != other or min(score, confidence) < .90 or max(score, confidence) < .97:
            return []
    return [(box, text, min(score, other[2])) for (box, text, score), other in zip(values, check)]


def read_fields(engine, path, page_index, request):
    """The empty list asks for the title. A second call names just one template's boxes."""
    image = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    height, width = image.shape
    if not isinstance(request, list) or len(request) > 12 or not 600 <= width <= 4800:
        return []
    ink = cv2.threshold(image, 210, 255, cv2.THRESH_BINARY_INV)[1]
    if not request:
        boxes = _rows(ink, (0, 0, width, int(height*.16)), title=True)
        if not boxes:
            return []
        tallest = max(b-y for _, y, _, b in boxes)
        titles = [box for box in boxes if box[3]-box[1] > tallest*.78]
        if len(titles) != 1 or not .25 < (titles[0][0]+titles[0][2])/(2*width) < .75:
            return []
        results = _recognize(engine, image, titles)
    else:
        results = _fields(engine, image, ink, request)
    return [dict(text=text, bbox=[x, y, r, b], polygon=[x, y, r, y, r, b, x, b],
                 confidence=float(score), page_index=page_index)
            for (x, y, r, b), text, score in results]
