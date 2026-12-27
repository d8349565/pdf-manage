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


def _slash_shape(page, bounds):
    """Require a single, straight diagonal, with no stem, hook, serif or baseline."""
    box = p.Rect(bounds) + (2, 2, -2, -2)
    if box.is_empty or max(box.width, box.height) > 150:
        return None
    pix = page.get_pixmap(dpi=240, clip=box, colorspace=p.csGRAY, alpha=False, annots=False)
    mask = Image.frombytes('L', (pix.width, pix.height), pix.samples).point(lambda g: 255 if g < 160 else 0)
    area = mask.getbbox()
    if not area or min(area[0], area[1], pix.width-area[2], pix.height-area[3]) < 2:
        return None
    ink = mask.crop(area)
    w, h = ink.size
    if not 12 <= h <= 100 or not .2 < w / h < .85:
        return None
    centers = []
    for i in range(h):
        span = ink.crop((0, i, w, i+1)).getbbox()
        if not span or span[2] - span[0] > h * .22:
            return None
        centers.append((span[0]+span[2])/2)
    mid, x = (h-1)/2, sum(centers)/h
    slope = sum((i-mid)*(v-x) for i,v in enumerate(centers)) / sum((i-mid)**2 for i in range(h))
    if (-.7 < slope < -.22
            and max(abs(v-x-slope*(i-mid)) for i,v in enumerate(centers)) < min(1.6, max(.9, h*.03))):
        return h, slope
    return None


def restore_slashes(page, tables, cancel):
    """A scanned '1' can only be changed if a slash in the same table matches its ink."""
    for table in tables:
        if table.detection_strategy != 'raster_grid' or page.rotation:
            continue
        cells = [(i,c) for i,c in enumerate(table.cells) if c.bbox and c.text in ('1', '/')
                 and c.row_span == c.col_span == 1]
        if not 3 <= len(cells) <= 200 or not any(c.text == '/' for _,c in cells):
            continue
        support = Counter(c.col for _,c in cells)
        refs = []
        for _,cell in cells:
            check_cancel(cancel)
            if cell.text == '/' and (shape := _slash_shape(page, cell.bbox)):
                refs.append(shape)
        for i,cell in cells:
            check_cancel(cancel)
            if not refs or cell.value != 1 or support[cell.col] < 3:
                continue
            shape = _slash_shape(page, cell.bbox)
            if shape and any(.88 <= shape[0]/h <= 1.12 and abs(shape[1]-s) < .045 for h,s in refs):
                table.cells[i] = replace(cell, text='/', value='/', number_format=None,
                                         style=replace(cell.style, horizontal='center'))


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


def _wrapped_label(readings, original):
    """Only repair badly fragmented lines if the surrounding label agrees."""
    lines = original.splitlines()
    if len(readings) != len(lines) or len(lines) < 3:
        return None
    recovered = []
    for line, (hit, _) in zip(lines, sorted(readings, key=lambda v: v[1].y0)):
        word = hit.text.strip()
        if (hit.confidence < .98 or not word or re.findall(r'\d+', word) != re.findall(r'\d+', line)):
            return None
        if ''.join(word.split()) == ''.join(line.split()):
            recovered.append(line)
        elif len(word) > len(line) * 1.3 and re.fullmatch(r'[a-zA-Z ()\-,.]+', word):
            recovered.append(word)
        else:
            return None
    if sum(a == b for a,b in zip(lines, recovered)) < 2:
        return None
    return '\n'.join(recovered)


def _description_tail(page, box):
    """Look for an unaccounted line above a row's amount baseline. Exclude dotted leaders."""
    box = p.Rect(box)
    box.y0 = (box.y0 + box.y1) / 2
    box.y1 -= 1
    pix = page.get_pixmap(dpi=216, clip=box, colorspace=p.csGRAY, alpha=False, annots=False)
    ink = Image.frombytes('L', (pix.width, pix.height), pix.samples).point(lambda c: 255 if c < 175 else 0)
    cols = [x for x in range(pix.width)
            if ink.crop((x, 0, x+1, pix.height)).histogram()[255] > pix.height * .2]
    if len(cols) < 5 or cols[0] < 8 or cols[-1] >= pix.width - 8:
        return None
    box.x0, box.x1 = (pix.x + cols[0])/3-3, (pix.x + cols[-1])/3+3
    return box


def _label_candidates(page, tables):
    for table in tables:
        if table.detection_strategy not in ('scan_records', 'scan_codes'):
            continue
        for i, c in enumerate(table.cells):
            if not c.bbox or c.text != c.value:
                continue
            box = p.Rect(c.bbox)
            if (table.detection_strategy == 'scan_records' and c.col == 0 and c.text.count('\n') >= 2
                    and len(re.findall(r'\b[A-Za-z]{1,2}\b', c.text)) >= 4):
                yield table, i, c, box + (1, 1, -1, -1)
            elif (table.detection_strategy == 'scan_codes' and c.col == 1 and 0 < box.width <= 360
                  and 2*(c.style.font_size or 11) < box.height < 3.5*(c.style.font_size or 11)
                  and re.fullmatch(r'[\u3400-\u9fff－—-]{6,}', c.text)):
                tail = _description_tail(page, box)
                if tail:
                    yield table, i, c, tail


def recheck_wrapped_labels(page, tables, runtime_dir, cancel):
    if page.rotation:
        return
    candidates = list(_label_candidates(page, tables))
    if not candidates or len(candidates) > 6:
        return
    try:
        def validated():
            return validate_runtime(runtime_dir, cancel=cancel)[0]
        with TemporaryWorkspace('label') as scratch, acquire_engine(runtime_dir, validated, cancel) as engine:
            image = Path(scratch) / ('label.zxraw' if getattr(engine, 'supports_raw', False) else 'label.png')
            for table, i, cell, box in candidates:
                if box.is_empty or box.width > 420 or box.height > 150:
                    continue
                if table.detection_strategy == 'scan_codes':
                    tails = []
                    for dpi in (300, 400, 500):
                        readings = _read_crop(page, engine, image, box, dpi, cancel, numeric=False)
                        if len(readings) != 1 or readings[0][0].confidence < .93:
                            break
                        tails.append(readings[0][0].text.strip())
                    if (len(tails) == 3 and len(set(tails)) == 1 and tails[0] not in cell.text
                            and re.fullmatch(r'[A-Za-z ]{0,8}[\u3400-\u9fff]{2,24}', tails[0])):
                        text = cell.text + '\n' + tails[0]
                        table.cells[i] = replace(cell, text=text, value=text)
                    continue
                pair = [_wrapped_label(_read_crop(page, engine, image, box, dpi, cancel, numeric=False),
                                       cell.text) for dpi in (300,400)]
                if pair[0] and pair[0] == pair[1]:
                    table.cells[i] = replace(cell, text=pair[0], value=pair[0])
    except (OSError, OCRError):
        return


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
