"""Bounded, overlapping OCR crops in unrotated page coordinates."""
from collections import defaultdict
from dataclasses import replace
import math
import re

import pymupdf as p

from app.ocr.contracts import OCRError


# Two padded crops (4050 x 4050 each) fit under the 40 MP budget together.
TILE_SIDE = 3600
TILE_PADDING = TILE_SIDE // 16
MAX_TILES = 96
_FIELD = re.compile(r'[A-Za-z0-9.,_+/%-]+|[\u3400-\u9fff]+')


def tile_plan(rect, requested, max_pixels):
    """Limit both the bitmap allocation per crop and the work for a giant page."""
    side = min(TILE_SIDE, math.isqrt(max_pixels) * 3 // 4)
    if side < 2:
        raise OCRError('页面尺寸过大，请缩小页面后再识别。')
    for dpi in range(requested, 0, -1):
        scale = dpi / 72
        bounds = (rect * p.Matrix(scale, scale)).irect
        cols = math.ceil(bounds.width / side)
        rows = math.ceil(bounds.height / side)
        if 0 < cols * rows <= MAX_TILES:
            break
    else:
        raise OCRError('页面尺寸过大，请缩小页面后再识别。')

    padding = min(side // 7, TILE_PADDING)
    margin = padding / scale
    width, height = rect.width / cols, rect.height / rows
    clips = []
    for row in range(rows):
        for col in range(cols):
            core = p.Rect(rect.x0 + col * width, rect.y0 + row * height,
                          rect.x0 + (col + 1) * width, rect.y0 + (row + 1) * height)
            clips.append((core + (-margin, -margin, margin, margin)) & rect)
    return dpi, bounds, clips, padding * 2


def _same_field(left, right):
    if not (left.word_box and right.word_box and _FIELD.fullmatch(left.text) and _FIELD.fullmatch(right.text)):
        return False
    if left.text.isascii() != right.text.isascii():
        return False
    a, b = p.Rect(left.bbox), p.Rect(right.bbox)
    height = min(a.height, b.height)
    return (abs(a.y0 - b.y0) <= height * .1 and abs(a.y1 - b.y1) <= height * .1
            and -.1 * height <= b.x0 - a.x1 <= .25 * height and b.x1 > a.x1)


def field_groups(lines):
    """Yield contiguous boxes and their position in the original OCR result."""
    start = 0
    while start < len(lines):
        end = start + 1
        while end < len(lines) and _same_field(lines[end - 1], lines[end]):
            end += 1
        yield start, lines[start:end]
        start = end


def _fields(lines, overlap):
    """Keep compact fields intact. Long spans still need individual glyph positions."""
    for _, group in field_groups(lines):
        text = ''.join(part.text for part in group)
        first, last = group[0], group[-1]
        if (len(group) == 1 or last.bbox[2] - first.bbox[0] > overlap
                or (text.isascii() and not any(ch.isdigit() for ch in text))):
            yield from group
            continue
        polygon = first.polygon[:2] + last.polygon[2:6] + first.polygon[6:]
        box = (first.bbox[0], min(g.bbox[1] for g in group),
               last.bbox[2], max(g.bbox[3] for g in group))
        yield replace(first, text=text, bbox=box, polygon=polygon, confidence=min(g.confidence for g in group))


def tile_lines(lines, tile, bounds, overlap):
    """Translate the OCR polygons by the actual rounded raster origin."""
    offset = (tile.x0, tile.y0)
    valid = p.Rect(tile) + (-3, -3, 3, 3)
    for line in _fields(lines, overlap):
        if not line.text.strip():
            continue
        box = p.Rect(line.bbox) + (offset * 2)
        if box.is_empty or not all(math.isfinite(v) for v in box) or not valid.contains(box):
            raise OCRError('识别结果含无效文字或坐标，该页未写入。')
        # Favour intact text farther from an internal cut. A physical page edge
        # is shared by all nearby crops and must not affect their ranking.
        margin = min(box.x0 - tile.x0 if tile.x0 > bounds.x0 else math.inf,
                     box.y0 - tile.y0 if tile.y0 > bounds.y0 else math.inf,
                     tile.x1 - box.x1 if tile.x1 < bounds.x1 else math.inf,
                     tile.y1 - box.y1 if tile.y1 < bounds.y1 else math.inf)
        polygon = tuple(v + offset[i % 2] for i, v in enumerate(line.polygon))
        yield margin, tile, replace(line, bbox=tuple(box), polygon=polygon)


def _cells(box):
    # Index only nearby candidates, even when the worker returns individual characters.
    for y in range(int(box.y0 // 128), int(box.y1 // 128) + 1):
        for x in range(int(box.x0 // 128), int(box.x1 // 128) + 1):
            yield x, y


def merge_tiles(candidates):
    """Remove repeated detections from adjacent crops, never by text alone."""
    cells = defaultdict(list)
    kept = []
    for _, tile, line in sorted(candidates, key=lambda it: (it[0], it[2].confidence), reverse=True):
        box = p.Rect(line.bbox)
        if any(tile != other_tile and (box & other).get_area() >= .55 * min(box.get_area(), other.get_area())
               for cell in _cells(box) for other_tile, other in cells[cell]):
            continue
        kept.append(line)
        for cell in _cells(box):
            cells[cell].append((tile, box))

    # Restore reading order across columns of tiles. Slight variations in
    # baseline position must not reorder characters within the same number.
    rows = []
    for line in sorted(kept, key=lambda it: it.bbox[1] + it.bbox[3]):
        box = p.Rect(line.bbox)
        if not rows or box.y0 + box.y1 - first.y0 - first.y1 > min(box.height, first.height):
            rows.append([])
            first = box
        rows[-1].append(line)
    return [line for row in rows for line in sorted(row, key=lambda it: it.bbox[0])]
