"""Conservative second pass for missing content in measured scan grids."""
from collections import Counter
from dataclasses import replace
from pathlib import Path
import re
from statistics import median

import pymupdf as p
from PIL import Image, ImageChops, ImageStat

from app.ocr.contracts import OCRError
from app.ocr.engine import acquire_engine, write_raw_image
from app.ocr.model_manager import validate_runtime
from app.storage import TemporaryWorkspace
from app.output import check_cancel


def _isolated_ink(cell, mask, origin):
    """Require two real, uninterrupted side rules and a separate, glyph-shaped mark."""
    scale = 200 / 72
    x, y, r, b = cell.bbox
    x, r = round(x * scale) - origin[0], round(r * scale) - origin[0]
    y, b = round(y * scale) - origin[1] + 2, round(b * scale) - origin[1] - 2
    if not (20 <= r-x <= 400 and 15 <= b-y <= 220):
        return
    for edge in (x, r):
        if not any(mask.crop((i,y,i+1,b)).histogram()[255] >= .85 * (b-y)
                   for i in range(edge - 2, edge + 3)):
            return
    inner = mask.crop((x+4,y,r-4,b))
    extent = inner.getbbox()
    if not extent:
        return
    l, top, right, bottom = extent
    w, h = right-l, bottom-top
    if (min(l, top, inner.width-right, inner.height-bottom) < 2
            or not .22 <= w/h <= .88 or h < max(8, inner.height*.16) or h > inner.height*.76
            or abs((top+bottom)/2 - inner.height/2) > inner.height*.2):
        return
    shape = inner.crop(extent)
    # Reject disconnected punctuation, dashes and straight vertical strokes.
    rows = shape.getprojection()[1]
    if not all(rows) or not all(shape.getprojection()[0]) or shape.histogram()[255] > w*h*.78:
        return
    rect = p.Rect(x+4+l+origin[0], y+top+origin[1], x+4+right+origin[0], y+bottom+origin[1]) / scale
    return rect, shape.resize((16,24))


def _read_crop(page, engine, image_path, box, dpi, cancel, *, numeric):
    check_cancel(cancel)
    pix = page.get_pixmap(dpi=dpi, clip=box, alpha=False, annots=False, colorspace=p.csRGB)
    if getattr(engine, 'supports_raw', False):
        write_raw_image(image_path, pix.width, pix.height, 3, pix.samples_mv)
    else:
        pix.save(image_path, output='png')
    lines = engine.recognize(image_path, page.number, word_boxes=False, stabilize_numeric=numeric)
    check_cancel(cancel)
    return [(line, (p.Rect(line.bbox)+(pix.x,pix.y,pix.x,pix.y)) * (72/dpi)) for line in lines]


def _digit_reads(page, engine, image_path, box, dpi, targets, cancel):
    mapped = _read_crop(page, engine, image_path, box, dpi, cancel, numeric=True)
    reads = {}
    for key, (cell, ink, _) in targets.items():
        bounds = p.Rect(cell.bbox)
        matches = [(line, area) for line,area in mapped if bounds.contains((area.tl+area.br)/2)]
        if len(matches) != 1:
            continue
        line, area = matches[0]
        value = line.text.strip()
        if (len(value) == 1 and value.isascii() and value.isdigit() and line.confidence >= .98
                and bounds.contains(area) and area.contains(ink)):
            reads[key] = value
    return reads


def recover_missing_digits(page, table, runtime_dir, cancel=None):
    """Recheck only verified blank cells, after validating the complete OCR text layer."""
    check_cancel(cancel)
    if (table.detection_strategy != 'record_bands' or page.rotation
            or not 5 <= table.row_count <= 250 or not 4 <= table.col_count <= 64
            or p.Rect(table.bbox).get_area() * (200/72)**2 > 6_000_000):
        return {}
    cells = {(c.row,c.col): c for c in table.cells if c.bbox and c.row_span == c.col_span == 1}
    numbers = [c for c in cells.values() if c.col and type(c.value) is int
               and c.text.isascii() and c.text.isdigit()]
    rows = Counter(c.row for c in numbers)
    cols = Counter(c.col for c in numbers)
    blanks = [c for c in cells.values() if c.col and not c.text.strip() and c.value in ('', None)
              and c.style.border_left and c.style.border_right and rows[c.row] >= 3 and cols[c.col] >= 4]
    if not blanks or len(blanks) > 300:
        return {}
    clip = (p.Rect(table.bbox) + (-2,-2,2,2)) & page.rect
    pix = page.get_pixmap(dpi=200, clip=clip, colorspace=p.csGRAY, alpha=False, annots=False)
    mask = Image.frombytes('L',(pix.width,pix.height),pix.samples).point(lambda v: 255 if v < 176 else 0)
    targets = {}
    for cell in blanks:
        check_cancel(cancel)
        mark = _isolated_ink(cell,mask,(pix.x,pix.y))
        if mark:
            targets[cell.row,cell.col] = (cell,*mark)
    if not targets or len(targets) > 12:
        return {}

    try:
        def validated():
            return validate_runtime(runtime_dir, cancel=cancel)[0]

        with TemporaryWorkspace('digit') as scratch, acquire_engine(runtime_dir, validated, cancel) as engine:
            image = Path(scratch) / ('digit.zxraw' if getattr(engine, 'supports_raw', False) else 'digit.png')
            return _confirm_digits(page, engine, image, cells, numbers, targets, mask, (pix.x, pix.y), cancel)
    except (OSError, OCRError):
        return {}


def _confirm_digits(page, engine, image_path, cells, numbers, targets, mask, origin, cancel):
    # Retain nearby printed context; detection of a lone, narrow digit is unreliable.
    candidates = {}
    while targets:
        row, col = min(targets)
        group = {k: val for k,val in targets.items() if k[0]-row <= 3 and abs(k[1]-col) <= 2}
        for key in group:
            del targets[key]
        midrow = round(median(k[0] for k in group))
        midcol = round(median(k[1] for k in group))
        context = [c for key, c in cells.items()
                   if key in group or (c.col and abs(c.row-midrow) <= 2 and abs(c.col-midcol) <= 2)]
        box = p.Rect()
        for cell in context:
            box |= p.Rect(cell.bbox)
        box += (1.4,0,-1.4,0)
        if box.is_empty or max(box.width,box.height) * (400/72) > 1600:
            continue
        a = _digit_reads(page, engine, image_path, box, 300, group, cancel)
        if not a:
            continue
        b = _digit_reads(page, engine, image_path, box, 400, group, cancel)
        for key, value in a.items():
            if b.get(key) != value:
                continue
            # A repeated shape in the same column must support the two OCR reads.
            cell, ink, shape = group[key]
            for other in numbers:
                if other.col != cell.col or other.text != value:
                    continue
                sample = _isolated_ink(other, mask, origin)
                if not sample:
                    continue
                rect, pattern = sample
                if (abs(ink.x1-rect.x1) <= ink.height*.35
                        and .8 <= ink.height/rect.height <= 1.25 and .75 <= ink.width/rect.width <= 1.34
                        and ImageStat.Stat(ImageChops.difference(shape,pattern)).mean[0] < 255*.12):
                    candidates[key] = value
                    break
    return candidates


def fill_missing_digits(page, tables, runtime_dir, cancel):
    for table in tables:
        digits = recover_missing_digits(page, table, runtime_dir, cancel)
        if not digits:
            continue
        for index, cell in enumerate(table.cells):
            digit = digits.get((cell.row, cell.col))
            if digit is not None and not cell.text.strip() and cell.value in (None, ''):
                table.cells[index] = replace(cell, text=digit, value=int(digit),
                                             style=replace(cell.style, horizontal='right'))


def _second_line(readings, box, original):
    """Accept only two distinct lines in the same cell, with the first already known."""
    if len(readings) != 2:
        return None
    (first, a), (second, b) = sorted(readings, key=lambda reading: reading[1].y0)
    mid = (box.y0 + box.y1) / 2
    if not (first.confidence >= .98 and second.confidence >= .98
            and box.y0 < (a.y0+a.y1)/2 < mid < (b.y0+b.y1)/2 < box.y1
            and b.y0 - a.y0 >= box.height*.25
            and ''.join(first.text.split()) == ''.join(original.split())):
        return None
    label = ''.join(second.text.split())
    return label if re.fullmatch(r'[\u3400-\u9fff]{4,36}', label) else None


def fill_bilingual_labels(page, tables, runtime_dir, cancel):
    """Recheck isolated single-line labels surrounded by paired Latin/Chinese labels."""
    pending = []
    for table in tables:
        if table.detection_strategy != 'measured_grid' or page.rotation:
            continue
        paired = {(c.row, c.col) for c in table.cells if c.row_span == c.col_span == 1
                  and re.fullmatch(r'[A-Za-z][^\n]*\n[\u3400-\u9fff ]{4,}', c.text)}
        support = Counter(col for _, col in paired)
        for i, cell in enumerate(table.cells):
            if (cell.row_span != 1 or cell.col_span != 1 or not cell.bbox or support[cell.col] < 4
                    or (cell.row-1, cell.col) not in paired or (cell.row+1, cell.col) not in paired
                    or cell.text != cell.value or not re.fullmatch(r'[A-Za-z][ -~]{4,}', cell.text)):
                continue
            box = p.Rect(cell.bbox) + (1, 1, -1, -1)
            if 12 <= box.height <= 80 and box.height * 2 < box.width <= 320:
                pending.append((table, i, cell, box))
    if not pending or len(pending) > 8:
        return
    try:
        def validated():
            return validate_runtime(runtime_dir, cancel=cancel)[0]

        with TemporaryWorkspace('label') as scratch, acquire_engine(runtime_dir, validated, cancel) as engine:
            image = Path(scratch) / ('label.zxraw' if getattr(engine, 'supports_raw', False) else 'label.png')
            for table, i, cell, box in pending:
                labels = [_second_line(_read_crop(page, engine, image, box, dpi, cancel, numeric=False),
                                       box, cell.text) for dpi in (300, 400)]
                if labels[0] and labels[0] == labels[1]:
                    text = cell.text + '\n' + labels[0]
                    table.cells[i] = replace(cell, text=text, value=text)
    except (OSError, OCRError):
        return
