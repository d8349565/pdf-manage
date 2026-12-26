"""Verify uncertain small Han text against two views of the original page."""
from dataclasses import replace
import re

import pymupdf as p

from app.ocr.tiles import field_groups
from app.output import check_cancel


_HAN = re.compile(r'[\u3400-\u9fff]{2,20}')
_MAX_GROUPS = 8


def _uncertain(lines):
    for start, group in field_groups(lines):
        score = min(part.confidence for part in group)
        if not 0 <= score < .97:
            continue
        text = ''.join(part.text for part in group)
        if not _HAN.fullmatch(text):
            continue
        box = p.Rect(group[0].bbox) | p.Rect(group[-1].bbox)
        if 8 <= box.height <= 56 and box.height < box.width <= min(480, len(text) * 32):
            yield score, start, group, text, box


def _read_region(lines, area, threshold):
    hits = []
    extent = p.Rect()
    for line in lines:
        box = p.Rect(line.bbox)
        if (box.tl + box.br) * .5 in area:
            if not threshold <= line.confidence <= 1:
                return None
            hits.append(line)
            extent |= box
    shared = (extent & area).get_area()
    if shared < area.get_area() * .4 or shared < extent.get_area() * .75:
        return None
    return ''.join(line.text for line in sorted(hits, key=lambda item: item.bbox[0]))


def recheck_small_text(page, lines, dpi, engine, image_path, cancel=None):
    """Batch both scales in one local request. Keep all original search geometry."""
    selected = sorted(_uncertain(lines), key=lambda item: item[0])[:_MAX_GROUPS]
    if not selected:
        return lines
    check_cancel(cancel)
    display = None if page.rotation else page.get_displaylist(annots=False)
    rows = []
    width = height = 0
    for _, _, _, _, box in selected:
        check_cancel(cancel)
        pad = box.height * .5
        clip = (box + (-pad, -pad, pad, pad)) / (dpi / 72)
        views = []
        for factor in (1.5, 2):
            zoom = dpi / 72 * factor
            if display is not None:
                pix = display.get_pixmap(matrix=p.Matrix(zoom, zoom), clip=clip, colorspace=p.csRGB)
            else:
                pix = page.get_pixmap(matrix=p.Matrix(zoom, zoom), clip=clip, colorspace=p.csRGB,
                                      alpha=False, annots=False)
            local = box * p.Matrix(factor, factor) - (pix.x, pix.y, pix.x, pix.y)
            views.append((pix, local))
        width = max(width, views[-1][0].width + 12)
        rows.append((height, views))
        height += views[-1][0].height + 12

    sheet = p.Pixmap(p.csRGB, p.IRect(0, 0, 2 * width, height), 0)
    sheet.clear_with(255)
    regions = []
    for y, views in rows:
        pair = []
        for col, (pix, local) in enumerate(views):
            x0, y0 = col * width + 6, y + 6
            pix.set_origin(x0, y0)
            sheet.copy(pix, p.IRect(pix.irect))
            pair.append(local + (x0, y0, x0, y0))
        regions.append(pair)

    check_cancel(cancel)
    if getattr(engine, 'supports_raw', False):
        from app.ocr.engine import write_raw_image
        path = image_path.with_name('small-text.zxraw')
        write_raw_image(path, sheet.width, sheet.height, 3, sheet.samples_mv)
    else:
        path = image_path.with_name('small-text.png')
        sheet.save(path)
    readings = engine.recognize(path, page.number)
    check_cancel(cancel)
    output = list(lines)
    for (score, start, group, text, _), pair in zip(selected, regions):
        a, b = (_read_region(readings, area, max(.98, score + .02)) for area in pair)
        if not a or a != b or len(a) != len(text) or not _HAN.fullmatch(a):
            continue
        if sum(x != y for x, y in zip(a, text)) != 1:
            continue
        offset = 0
        for i, part in enumerate(group, start):
            output[i] = replace(part, text=a[offset:offset + len(part.text)])
            offset += len(part.text)
    return output
