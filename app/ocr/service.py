"""Independent document processing with checked, non-overwriting output."""
import hashlib
import math
import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from contextlib import ExitStack
from pathlib import Path

import pymupdf as p

from app.i18n import tr
from app.ocr.contracts import OCROptions, OCRJobResult, OCRLine, OCRError
from app.ocr.engine import OCREngine, acquire_engine, write_raw_image
from app.ocr.model_manager import validate_runtime
from app.ocr.page_detector import has_effective_text
from app.ocr.pdf_export import add_text_layer
from app.ocr.recheck import recheck_small_text
from app.ocr.rule_fields import respect_column_rules
from app.ocr.spacing import refine_spacing, tighten_numeric_fields
from app.ocr.tiles import merge_tiles, tile_lines, tile_plan
from app.output import OperationCancelled, check_cancel, commit_file, output_mkstemp, stamp
from app.pdfstructure import document_signature, inspect_safety, signature_state
from app.storage import StorageError, TemporaryWorkspace

DPI = 200
MIN_WHOLE_PAGE_DPI = 160
MAX_PIXELS = 40_000_000


def _render_dpi(rect, requested):
    """Use the highest safe whole DPI for this page, before allocating a pixmap."""
    area = rect.get_area()
    if rect.is_infinite or not math.isfinite(area) or area <= 0:
        raise OCRError('页面尺寸无效，无法识别。')
    limit = min(requested, math.ceil(72 * math.sqrt(MAX_PIXELS / area)))
    for dpi in range(limit, 0, -1):
        # MuPDF rounds the two raster edges separately, even at the pixel limit.
        scale = dpi / 72
        bounds = (rect * p.Matrix(scale, scale)).irect
        if 0 < bounds.width * bounds.height <= MAX_PIXELS:
            return dpi
    raise OCRError('页面尺寸过大，请缩小页面后再识别。')


def _appearance_digest(page):
    pix = page.get_pixmap(dpi=_render_dpi(page.rect, 72))
    return hashlib.sha256(pix.samples_mv).digest()


def _split_wide_crop(crop):
    """Split an abnormally wide sparse line at clean whitespace so cls won't squish and flip it.

    Returns a list of (x_offset, sub_crop, gap_after_px) tuples.
    """
    width, height = crop.size
    if height < 8 or width <= height * 10:
        return [(0, crop, 0)]
    count = min(4, max(2, math.ceil(width / (height * 10))))
    gray = crop.convert('L')
    low, high = gray.getextrema()
    if high - low < 40:
        return [(0, crop, 0)]
    mask = gray.point(lambda v: 255 if v < high - (high - low) * .35 else 0)
    # Use the middle vertical band to avoid ascenders/descenders from adjacent lines.
    band = mask.crop((0, height // 6, width, max(height // 6 + 1, height - height // 6)))
    col_ink = [sum(band.crop((x, 0, x + 1, band.height)).tobytes()) for x in range(width)]
    cuts = [0]
    gaps = []
    for part in range(1, count):
        ideal = round(part * width / count)
        radius = max(height, round(width / (count * 3)))
        lo = max(cuts[-1] + height * 2, ideal - radius)
        hi = min(width - height * 2, ideal + radius)
        if lo >= hi:
            return [(0, crop, 0)]
        # Collect contiguous ink-free runs inside [lo, hi] and prefer real word/char gaps.
        runs = []
        x = lo
        while x < hi:
            if col_ink[x] == 0:
                start = x
                while x < hi and col_ink[x] == 0:
                    x += 1
                runs.append((start, x))
            else:
                x += 1
        if not runs:
            # Never slice through a character: abort split if no clean gap exists.
            return [(0, crop, 0)]
        wide_runs = [r for r in runs if (r[1] - r[0]) >= max(3, height // 10)]
        pool = wide_runs or runs
        best_a, best_b = max(pool, key=lambda r: (min(r[1] - r[0], height) - abs((r[0] + r[1]) / 2 - ideal) * .12))
        cuts.append((best_a + best_b) // 2)
        gaps.append(best_b - best_a)
    cuts.append(width)
    gaps.append(0)
    return [(a, crop.crop((a, 0, b, height)), gap) for a, b, gap in zip(cuts, cuts[1:], gaps)]


def _sparse_line_chunks(crop):
    return [sub for _, sub, _ in _split_wide_crop(crop)]


def _missed_text_strips(image, lines):
    """Find uncovered horizontal text-like ink bands silently dropped by primary OCR."""
    if len(lines) < 3:
        return []
    heights = sorted(ln.bbox[3] - ln.bbox[1] for ln in lines if ln.bbox[3] - ln.bbox[1] >= 12)
    if not heights:
        return []
    med_h = heights[len(heights) // 2]
    scale = 2 if min(image.width, image.height) >= 400 else 1
    sw, sh = max(1, image.width // scale), max(1, image.height // scale)
    gray = image.convert('L')
    if scale > 1:
        gray = gray.resize((sw, sh))
    low, high = gray.getextrema()
    if high - low < 40:
        return []
    from PIL import ImageDraw
    thresh = high - (high - low) * .35
    raw_mask = gray.point(lambda v: 255 if v < thresh else 0)
    mask = raw_mask.copy()
    draw = ImageDraw.Draw(mask)
    for ln in lines:
        x0, y0, x1, y1 = ln.bbox
        draw.rectangle((max(0, int((x0 - 4) / scale)), max(0, int((y0 - 4) / scale)),
                        min(sw, int((x1 + 4) / scale)), min(sh, int((y1 + 4) / scale))), fill=0)
    raw = mask.tobytes()
    row_counts = [raw[y * sw:(y + 1) * sw].count(255) for y in range(sh)]
    min_row_px = max(6, int(med_h * 1.2 / scale))
    existing = [p.Rect(ln.bbox) for ln in lines]
    strips = []
    y = 0
    while y < sh:
        if row_counts[y] >= min_row_px:
            y0 = y
            while y < sh and (row_counts[y] >= 2 or (y + 1 < sh and row_counts[y + 1] >= min_row_px)):
                y += 1
            y1 = y
            band_h = (y1 - y0) * scale
            if med_h * .45 <= band_h <= med_h * 1.85:
                band_box = mask.crop((0, y0, sw, y1)).getbbox()
                if band_box:
                    bx0, by0, bx1, by1 = band_box
                    w_full = (bx1 - bx0) * scale
                    h_full = (by1 - by0) * scale
                    if w_full >= med_h * 4 and med_h * .45 <= h_full <= med_h * 1.85:
                        area = max(1, (bx1 - bx0) * (by1 - by0))
                        ink = mask.crop((bx0, y0 + by0, bx1, y0 + by1)).tobytes().count(255)
                        raw_ink = raw_mask.crop((bx0, y0 + by0, bx1, y0 + by1)).tobytes().count(255)
                        density = ink / area
                        raw_density = raw_ink / area
                        if .04 <= density <= .60 and raw_density <= .65:
                            box = (bx0 * scale, (y0 + by0) * scale, bx1 * scale, (y0 + by1) * scale)
                            rect = p.Rect(box)
                            if not any((rect & ex).get_area() >= rect.get_area() * .25
                                       or (rect & ex).get_area() >= ex.get_area() * .35
                                       for ex in existing):
                                strips.append(box)
        else:
            y += 1
    return strips[:4]


def retry_sparse_lines(engine, image_path, lines, page_index, cancel=None):
    """Re-read abnormally sparse, cls-flipped, or silently dropped OCR lines in one batched pass."""
    from PIL import Image
    import re

    output = list(lines)
    candidates_idx = []
    for index, line in enumerate(lines):
        compact = ''.join(line.text.split())
        x0, y0, x1, y1 = line.bbox
        w, h = x1 - x0, y1 - y0
        if not compact or h < 8 or w < 24:
            continue
        sparse = (len(compact) * 2 < len(line.text)
                  or (line.confidence < .90 and len(compact) * h * 2 < w))
        if sparse:
            candidates_idx.append((line.confidence, index))
    selected = [idx for _, idx in sorted(candidates_idx)[:6]]
    check_cancel(cancel)
    sparse_entries = []
    missed_entries = []
    with Image.open(image_path) as image:
        for index in selected:
            line = lines[index]
            x0, y0, x1, y1 = line.bbox
            pad_x = max(6, round((y1 - y0) * .25))
            pad_y = max(3, round((y1 - y0) * .12))
            bounds = (max(0, int(x0 - pad_x)), max(0, int(y0 - pad_y)),
                      min(image.width, int(x1 + pad_x)), min(image.height, int(y1 + pad_y)))
            if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                continue
            sparse_entries.append((index, bounds, _split_wide_crop(image.crop(bounds))))
        for strip_i, (x0, y0, x1, y1) in enumerate(_missed_text_strips(image, lines)):
            pad_x = max(8, round((y1 - y0) * .25))
            pad_y = max(4, round((y1 - y0) * .15))
            bounds = (max(0, int(x0 - pad_x)), max(0, int(y0 - pad_y)),
                      min(image.width, int(x1 + pad_x)), min(image.height, int(y1 + pad_y)))
            if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                continue
            missed_entries.append((strip_i, (x0, y0, x1, y1), bounds, _split_wide_crop(image.crop(bounds))))
    if not sparse_entries and not missed_entries:
        return output
    margin = 36
    gap = 40
    all_chunks = []
    for index, bounds, parts in sparse_entries:
        for part_i, (off_x, chunk, gap_after) in enumerate(parts):
            all_chunks.append(('sparse', index, part_i, bounds, off_x, gap_after, chunk))
    for strip_i, strip_box, bounds, parts in missed_entries:
        for part_i, (off_x, chunk, gap_after) in enumerate(parts):
            all_chunks.append(('missed', strip_i, part_i, bounds, off_x, gap_after, chunk))
    canvas_w = max(item[6].width for item in all_chunks) + 2 * margin
    canvas_h = sum(item[6].height + gap for item in all_chunks) + margin
    if canvas_w * canvas_h > 10_000_000:
        return output
    sheet = Image.new('RGB', (canvas_w, canvas_h), 'white')
    bands = []
    y = margin
    for kind, owner_id, part_i, bounds, off_x, gap_after, chunk in all_chunks:
        sheet.paste(chunk, (margin, y))
        bands.append((kind, owner_id, part_i, bounds, off_x, gap_after, y, chunk.height,
                      y - gap // 2, y + chunk.height + gap // 2))
        y += chunk.height + gap
    check_cancel(cancel)
    retry = Path(image_path).with_name(f'{Path(image_path).stem}-retry.png')
    sheet.save(retry)
    recognized = engine.recognize(retry, page_index, word_boxes=False)
    check_cancel(cancel)

    def _join_pieces(pieces_with_gaps, line_h):
        joined = ''
        for text, gap_after in pieces_with_gaps:
            if not text:
                continue
            if not joined:
                joined = text
            elif (joined[-1].isascii() and joined[-1].isalnum()
                  and text[0].isascii() and text[0].isalnum()):
                joined += (' ' if gap_after >= max(4, line_h * .16) else '') + text
            else:
                joined += text
        return joined

    by_sparse = {}
    by_missed = {}
    for kind, owner_id, part_i, bounds, off_x, gap_after, paste_y, chunk_h, top, bottom in bands:
        hits = sorted(
            (r for r in recognized if top <= (r.bbox[1] + r.bbox[3]) / 2 <= bottom and r.text.strip()),
            key=lambda r: r.bbox[0],
        )
        if kind == 'sparse':
            # Repeated proposals for the very same glyph run are one observation.
            # Keep other boxes independent, including repeated words on the line.
            unique = {}
            for hit in hits:
                key = (hit.bbox, hit.text)
                if key not in unique or hit.confidence > unique[key].confidence:
                    unique[key] = hit
            hits = list(unique.values())
            by_sparse.setdefault(owner_id, []).append((hits, gap_after, bounds[0] + off_x - margin,
                                                        bounds[1] - paste_y))
        else:
            by_missed.setdefault(owner_id, []).append((hits, bounds, off_x, paste_y, chunk_h, gap_after))

    separated = {}
    for idx, chunk_hits in by_sparse.items():
        if not chunk_hits or any(not part[0] for part in chunk_hits):
            continue
        pieces = []
        min_conf = 1.0
        prev_gap = 0
        line_h = max(1, lines[idx].bbox[3] - lines[idx].bbox[1])
        for hits, gap_after, _, _ in chunk_hits:
            pieces.append((' '.join(h.text.strip() for h in hits), prev_gap))
            prev_gap = gap_after
            min_conf = min(min_conf, min(h.confidence for h in hits))
        joined = _join_pieces(pieces, line_h)
        old_line = lines[idx]
        old_compact = ''.join(old_line.text.split())
        new_compact = ''.join(joined.split())
        if (min_conf >= max(.85, old_line.confidence + .05)
                and len(new_compact) > len(old_compact)):
            # Keep an existing column break only when the crop geometry confirms it.
            fields = re.split(r'(?:\s{2,}|\t)', old_line.text.strip())
            if len(fields) > 1:
                boxes = []
                for hits, _, dx, dy in chunk_hits:
                    for hit in hits:
                        box = (p.Rect(hit.bbox) + (dx, dy, dx, dy)) & p.Rect(old_line.bbox)
                        if box.is_empty:
                            break
                        boxes.append((hit, box))
                if (len(boxes) == len(fields) == sum(len(part[0]) for part in chunk_hits)
                        and all(b.x0 - a.x1 > line_h * 1.8 for (_, a), (_, b) in zip(boxes, boxes[1:]))):
                    separated[idx] = [OCRLine(hit.text.strip(), tuple(box),
                                              (*box.tl, *box.tr, *box.br, *box.bl), hit.confidence, page_index)
                                      for hit, box in boxes]
                continue
            output[idx] = replace(old_line, text=joined, confidence=min_conf)

    if separated:
        output = [part for i, line in enumerate(output) for part in separated.get(i, (line,))]
    added = []
    alnum_re = re.compile(r'[\u3400-\u9fffA-Za-z0-9]')
    for strip_i, strip_box, _, _ in missed_entries:
        parts = by_missed.get(strip_i, ())
        if not parts:
            continue
        strip_h = max(1, strip_box[3] - strip_box[1])
        mapped = []
        for hits, bounds, off_x, paste_y, _, gap_after in parts:
            bx0, by0, _, _ = bounds
            for h in hits:
                lx0 = max(0.0, bx0 + off_x + h.bbox[0] - margin)
                ly0 = max(0.0, by0 + h.bbox[1] - paste_y)
                lx1 = bx0 + off_x + h.bbox[2] - margin
                ly1 = by0 + h.bbox[3] - paste_y
                if lx1 > lx0 and ly1 > ly0:
                    mapped.append((lx0, ly0, lx1, ly1, h.text.strip(), h.confidence, gap_after))
        if not mapped:
            continue
        mapped.sort(key=lambda item: item[0])
        # Group adjacent sub-hits into one line, but keep wide column gaps separate (e.g., table headers).
        groups = [[mapped[0]]]
        for item in mapped[1:]:
            prev = groups[-1][-1]
            if item[0] - prev[2] <= strip_h * 1.8:
                groups[-1].append(item)
            else:
                groups.append([item])
        # Require high confidence across recovered pieces.
        if min(item[5] for item in mapped) < .90:
            continue
        min_chars = 2 if len(groups) >= 2 else 4
        if any(len(alnum_re.findall(''.join(x[4] for x in g))) < min_chars for g in groups):
            continue
        for g in groups:
            pieces = [(g[0][4], 0)]
            for a, b in zip(g, g[1:]):
                pieces.append((b[4], max(0.0, b[0] - a[2])))
            text = _join_pieces(pieces, strip_h)
            gx0, gy0 = min(x[0] for x in g), min(x[1] for x in g)
            gx1, gy1 = max(x[2] for x in g), max(x[3] for x in g)
            gconf = min(x[5] for x in g)
            poly = (gx0, gy0, gx1, gy0, gx1, gy1, gx0, gy1)
            added.append(OCRLine(text, (gx0, gy0, gx1, gy1), poly, gconf, page_index))
    if added:
        output.extend(added)
        output.sort(key=lambda ln: (round(ln.bbox[1] / 8), ln.bbox[0]))
    return output


def _can_parallelize():
    # Each offline worker uses four CPU threads and its own model buffers.
    if os.name != 'nt' or (os.cpu_count() or 1) < 8:
        return False
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32),
                    ('total', ctypes.c_uint64), ('available', ctypes.c_uint64),
                    ('remaining', ctypes.c_uint64 * 5)]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    return bool(ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
                and status.available >= 4 * 1024**3)


def _save_render(pix, path, use_raw):
    if use_raw:
        write_raw_image(path, pix.width, pix.height, 3, pix.samples_mv)
    else:
        pix.save(path)


def _worker_healthy(worker, *, allow_busy=False):
    if worker is None:
        return False
    process = getattr(worker, 'process', None)
    if process is not None and process.poll() is not None:
        return False
    # OCREngine clears `reusable` while an IPC request is in flight and restores
    # it once the response is consumed; only an idle worker must report reusable=True.
    if not allow_busy and hasattr(worker, 'reusable') and not worker.reusable:
        return False
    return True


def _auto_orient_page(page, engine, scratch_dir, cancel):
    """Correct physically rotated scans (90/180/270 deg) before OCR when explicitly enabled."""
    if not getattr(engine, 'supports_turn', False):
        return 0
    dpi = _render_dpi(page.rect, min(DPI, 150))
    use_raw = getattr(engine, 'supports_raw', False)
    probe = Path(scratch_dir) / ('orient.zxraw' if use_raw else 'orient.png')
    check_cancel(cancel)
    pix = page.get_pixmap(dpi=dpi, colorspace=p.csRGB, alpha=False, annots=False)
    _save_render(pix, probe, use_raw)
    del pix
    check_cancel(cancel)
    turn = engine.page_turn(probe)
    if turn in (90, 180, 270):
        page.set_rotation((page.rotation + turn) % 360)
        return turn
    return 0


def _recognize_page(page, engine, image, preserve_lines, progress, cancel, get_helper):
    index = page.number
    dpi = _render_dpi(page.rect, DPI)
    use_raw = getattr(engine, 'supports_raw', False) and not preserve_lines
    primary_path = image.with_suffix('.zxraw') if use_raw else image

    def render(path, dpi, clip=None, *, raw=False):
        check_cancel(cancel)
        pix = page.get_pixmap(dpi=dpi, clip=clip, colorspace=p.csRGB, alpha=False, annots=False)
        _save_render(pix, path, raw)
        return pix

    def read(reader, path):
        check_cancel(cancel)
        if preserve_lines:
            return reader.recognize(path, index, word_boxes=False)
        return reader.recognize(path, index)

    writing = f'正在写入第 {index + 1} 页文字层'
    if dpi >= MIN_WHOLE_PAGE_DPI:
        pix = render(primary_path, dpi, raw=use_raw)
        origin = p.IRect(pix.irect).tl
        progress(f'正在识别第 {index + 1} 页文字')
        lines = read(engine, primary_path)
        lines = list(refine_spacing(pix, lines, cancel))
        if preserve_lines:
            lines = respect_column_rules(
                pix, lines, lambda: engine.recognize(primary_path, index, word_boxes=True), cancel)
            lines = tighten_numeric_fields(pix, lines, cancel)
        del pix
        if preserve_lines:
            lines = retry_sparse_lines(engine, primary_path, lines, index, cancel)
        lines = recheck_small_text(page, lines, dpi, engine, image, cancel)
        progress(writing)
        return lines, origin, dpi

    dpi, bounds, clips, overlap = tile_plan(page.rect, DPI, MAX_PIXELS)
    candidates = []
    readers = [(engine, primary_path, use_raw)]
    if len(clips) >= 6 and _can_parallelize():
        helper = get_helper()
        if helper is not None:
            helper_raw = getattr(helper, 'supports_raw', False) and not preserve_lines
            readers.append((helper, image.with_name('page-2.zxraw' if helper_raw else 'page-2.png'), helper_raw))

    def stage(number):
        message = tr('第 {p0} 页', p0=index + 1) + ' · ' + tr('识别段 {p0}', p0=f'{number}/{len(clips)}')
        progress(message, number - 1, len(clips))

    stage(1)
    pending = deque()

    def collect(number):
        reader, path, pix, task = pending.popleft()
        lines = task.result()
        check_cancel(cancel)
        if preserve_lines:
            lines = retry_sparse_lines(reader, path, lines, index, cancel)
        lines = list(refine_spacing(pix, lines, cancel))
        if preserve_lines:
            lines = respect_column_rules(
                pix, lines, lambda: reader.recognize(path, index, word_boxes=True), cancel)
            lines = tighten_numeric_fields(pix, lines, cancel)
        candidates.extend(tile_lines(lines, p.IRect(pix.irect), bounds, overlap))
        if number < len(clips):
            stage(number + 1)

    # Only IPC runs on threads. Render, retry and merge in page order on the
    # owning thread. Each worker has one file and at most one pending request.
    with ThreadPoolExecutor(max_workers=len(readers)) as pool:
        for i, clip in enumerate(clips):
            if len(pending) == len(readers):
                collect(i - len(pending) + 1)
            reader, path, is_raw = readers[i % len(readers)]
            pix = render(path, dpi, clip, raw=is_raw)
            pending.append((reader, path, pix, pool.submit(read, reader, path)))
            del pix
        while pending:
            collect(len(clips) - len(pending) + 1)
    check_cancel(cancel)
    lines = recheck_small_text(page, merge_tiles(candidates), dpi, engine, image, cancel)
    progress(writing, len(clips), len(clips))
    return lines, p.Point(), dpi


def _verify_search_layer(page, written, cancel):
    # Match Page.search_for's defaults, including ligatures and hyphenation.
    flags = (p.TEXT_DEHYPHENATE | p.TEXT_PRESERVE_WHITESPACE |
             p.TEXT_PRESERVE_LIGATURES | p.TEXT_MEDIABOX_CLIP)
    textpage = page.get_textpage(flags=flags)
    searches = {}
    for text, box in written:
        check_cancel(cancel)
        if text not in searches:
            searches[text] = page.search_for(text, textpage=textpage)
        if not any(hit.intersects(box) and (hit & box).get_area() >= box.get_area() * .4
                   for hit in searches[text]):
            raise OCRError(f'第 {page.number + 1} 页文字搜索或位置校验失败，未提交结果。')


def run_ocr(source_path, destination_path, page_indices, options=None,
            progress_callback=None, cancel_check=None):
    options = options or OCROptions()
    source, destination = Path(source_path).resolve(), Path(destination_path).resolve()
    if source == destination or (source.exists() and destination.exists() and os.path.samefile(source, destination)):
        raise OCRError('OCR 必须保存为新文件，不能覆盖原 PDF。')
    if destination.exists():
        raise OCRError('输出文件已存在，请选择新的文件名。')
    if destination.suffix.lower() != '.pdf' or not destination.parent.is_dir():
        raise OCRError('请选择已有文件夹中的 PDF 输出路径。')
    indices = tuple(dict.fromkeys(page_indices))
    if not indices:
        raise OCRError('请至少选择一页进行识别。')
    source_stamp = stamp(source)
    engine = None
    temp = None
    processed, skipped, failures = [], [], []
    checks = {}
    appearances = {}
    oriented_pages = set()
    def report(current, total, message):
        check_cancel(cancel_check)
        if progress_callback:
            progress_callback(current, total, message)
    try:
        report(0, 0, '正在检查 PDF 和 OCR 环境')
        with p.open(source) as doc:
            authentication = doc.authenticate(options.password or '') if doc.needs_pass else 0
            if doc.is_encrypted:
                raise OCRError('PDF 需要密码，请通过原有打开文件流程验证后再识别。')
            safety = inspect_safety(doc, authentication)
            if safety.signature == 'unknown':
                raise OCRError('无法确认数字签名结构，暂不能生成 OCR 副本。')
            if not safety.allows(p.PDF_PERM_MODIFY) or not safety.allows(p.PDF_PERM_COPY):
                raise OCRError('当前密码不允许修改或复制 PDF 内容，不能执行 OCR。')
            if not doc.is_pdf or doc.is_repaired:
                raise OCRError('PDF 无法可靠解析，请先修复或另存文档。')
            if any(type(i) is not int or not 0 <= i < doc.page_count for i in indices):
                raise OCRError('识别页码超出文档范围。')
            structure = document_signature(doc)
            root, _ = validate_runtime(options.runtime_dir, cancel=cancel_check)
            with TemporaryWorkspace('ocr') as scratch, ExitStack() as resources:
                image = Path(scratch) / 'page.png'
                helper = None
                page_pool = None
                page_pending = deque()
                page_slot = 0

                def get_engine():
                    nonlocal engine, helper
                    if engine is None:
                        if helper is not None and not page_pending and _worker_healthy(helper):
                            engine = helper
                            helper = None
                        else:
                            engine = resources.enter_context(
                                acquire_engine(options.runtime_dir, lambda: root, cancel_check, engine_cls=OCREngine))
                    return engine

                def get_helper():
                    nonlocal helper
                    if helper is None:
                        try:
                            helper = resources.enter_context(
                                acquire_engine(options.runtime_dir, lambda: root, cancel_check, engine_cls=OCREngine))
                        except (OCRError, OSError, MemoryError):
                            return None
                    return helper

                def retire_if_unhealthy(worker):
                    nonlocal engine, helper, parallel_pages
                    if worker is None or _worker_healthy(worker):
                        return
                    try:
                        worker.close()
                    except Exception:
                        pass
                    if worker is helper:
                        helper = None
                        parallel_pages = False
                    elif worker is engine:
                        engine = None
                        parallel_pages = False

                def drain_one():
                    slot_current, slot_index, slot_page, slot_prev_rot, slot_origin, slot_dpi, slot_pix, slot_reader, slot_task = page_pending.popleft()
                    try:
                        lines = slot_task.result()
                        check_cancel(cancel_check)
                        lines = list(refine_spacing(slot_pix, lines, cancel_check))
                        del slot_pix
                        lines = recheck_small_text(slot_page, lines, slot_dpi, slot_reader, image, cancel_check)
                        check_cancel(cancel_check)
                        written = add_text_layer(slot_page, lines, slot_origin, slot_dpi,
                                                 protect_existing=options.skip_existing_text)
                        if not written:
                            raise OCRError('未找到可新增的文字，请检查清晰度或已有文字层。')
                        checks[slot_index] = written
                        processed.append(slot_index)
                    except OperationCancelled:
                        raise
                    except Exception as exc:
                        if slot_index in oriented_pages:
                            slot_page.set_rotation(slot_prev_rot)
                            oriented_pages.discard(slot_index)
                        retire_if_unhealthy(slot_reader)
                        failures.append((slot_index, str(exc) if isinstance(exc, OCRError) else '页面内容或文字层异常，该页未识别。'))
                    report(slot_current + 1, len(indices), f'已处理第 {slot_index + 1} 页')

                def drain_all():
                    while page_pending:
                        drain_one()

                parallel_pages = len(indices) >= 2 and not options.preserve_line_text and _can_parallelize()

                for current, index in enumerate(indices):
                    def page_progress(message, done=0, total=1):
                        # In multi-page jobs the main counter always counts pages.
                        if len(indices) == 1:
                            report(done, total, message)
                        else:
                            report(current, len(indices), message)

                    if not page_pending:
                        page_progress(f'正在识别第 {index + 1} 页')
                    try:
                        page = doc[index]
                        skip_page = options.skip_existing_text and has_effective_text(page)
                    except Exception:
                        drain_all()
                        failures.append((index, '该页无法读取或解析，已跳过识别。'))
                        report(current + 1, len(indices), f'第 {index + 1} 页无法解析')
                        continue
                    if skip_page:
                        drain_all()
                        skipped.append(index)
                        report(current + 1, len(indices), f'已处理第 {index + 1} 页')
                        continue

                    if len(page_pending) == 2:
                        drain_one()

                    if engine is None and not page_pending:
                        report(current, len(indices), '正在加载本地 CPU 模型')
                        get_engine()

                    # Overlap MuPDF rendering with two native CPU OCR workers on multi-page jobs.
                    busy_workers = {slot[7] for slot in page_pending}
                    can_pipeline = (
                        parallel_pages
                        and engine is not None
                        and _worker_healthy(engine, allow_busy=(engine in busy_workers))
                        and getattr(engine, 'supports_raw', False)
                        and _render_dpi(page.rect, DPI) >= MIN_WHOLE_PAGE_DPI
                    )
                    if can_pipeline:
                        second = get_helper()
                        if (second is not None
                                and _worker_healthy(second, allow_busy=(second in busy_workers))
                                and getattr(second, 'supports_raw', False)):
                            readers = ((engine, Path(scratch) / 'page-0.zxraw'),
                                       (second, Path(scratch) / 'page-1.zxraw'))
                            reader, raw_path = readers[page_slot % 2]
                            if reader not in busy_workers and _worker_healthy(reader, allow_busy=False):
                                if page_pool is None:
                                    page_pool = resources.enter_context(ThreadPoolExecutor(max_workers=2))
                                prev_rot = page.rotation
                                try:
                                    if options.auto_orient and _auto_orient_page(page, reader, scratch, cancel_check):
                                        oriented_pages.add(index)
                                    appearances[index] = _appearance_digest(page)
                                    dpi = _render_dpi(page.rect, DPI)
                                    check_cancel(cancel_check)
                                    pix = page.get_pixmap(dpi=dpi, colorspace=p.csRGB, alpha=False, annots=False)
                                    page_slot += 1
                                    write_raw_image(raw_path, pix.width, pix.height, 3, pix.samples_mv)
                                    origin = p.IRect(pix.irect).tl
                                    fut = page_pool.submit(reader.recognize, raw_path, index)
                                    page_pending.append((current, index, page, prev_rot, origin, dpi, pix, reader, fut))
                                    del pix
                                except OperationCancelled:
                                    raise
                                except Exception as exc:
                                    if index in oriented_pages:
                                        page.set_rotation(prev_rot)
                                        oriented_pages.discard(index)
                                    drain_all()
                                    failures.append((index, str(exc) if isinstance(exc, OCRError) else '页面内容或文字层异常，该页未识别。'))
                                    report(current + 1, len(indices), f'已处理第 {index + 1} 页')
                                continue

                    drain_all()
                    # A worker can exit after its last successful reply. Only check
                    # idle workers here, before giving the next page to either one.
                    retire_if_unhealthy(engine)
                    retire_if_unhealthy(helper)
                    if engine is None:
                        report(current, len(indices), '正在加载本地 CPU 模型')
                        get_engine()
                    prev_rot = page.rotation
                    try:
                        if options.auto_orient and _auto_orient_page(page, engine, scratch, cancel_check):
                            oriented_pages.add(index)
                        appearances[index] = _appearance_digest(page)
                        # Render in the visible (/Rotate-applied) orientation so OCR reads upright
                        # text, and let add_text_layer map coordinates back via derotation_matrix.
                        page_progress(f'正在渲染第 {index + 1} 页')
                        lines, origin, dpi = _recognize_page(
                            page, engine, image, options.preserve_line_text, page_progress, cancel_check, get_helper)
                        check_cancel(cancel_check)
                        written = add_text_layer(page, lines, origin, dpi,
                                                 protect_existing=options.skip_existing_text)
                        if not written:
                            raise OCRError('未找到可新增的文字，请检查清晰度或已有文字层。')
                        checks[index] = written
                        processed.append(index)
                    except OperationCancelled:
                        raise
                    except Exception as exc:
                        if index in oriented_pages:
                            page.set_rotation(prev_rot)
                            oriented_pages.discard(index)
                        retire_if_unhealthy(engine)
                        retire_if_unhealthy(helper)
                        failures.append((index, str(exc) if isinstance(exc, OCRError) else '页面内容或文字层异常，该页未识别。'))
                    report(current + 1, len(indices), f'已处理第 {index + 1} 页')
                drain_all()
                if failures and not processed:
                    raise OCRError('未生成识别结果：' + '；'.join(f'第 {i + 1} 页：{why}' for i, why in failures))
                # Count verified pages only, including skipped and unselected pages.
                pages_to_verify = doc.page_count
                report(0, pages_to_verify, tr('正在整理搜索文字层'))
                if oriented_pages:
                    structure = document_signature(doc)
                if safety.signature == 'present':
                    from app.pdfsecurity import freeze_signatures
                    freeze_signatures(doc, cancel=cancel_check)
                    structure = document_signature(doc)
                fd, temp = output_mkstemp(
                    destination.parent, prefix='.zhixu-ocr-', suffix='.pdf', cancel=cancel_check)
                os.close(fd)
                doc.subset_fonts()
                report(0, pages_to_verify, tr('正在保存 PDF 副本'))
                doc.save(temp, garbage=4, deflate=True, encryption=p.PDF_ENCRYPT_KEEP, raise_on_repair=True)
                check_cancel(cancel_check)
                with p.open(temp) as check:
                    if check.needs_pass and not check.authenticate(options.password or ''):
                        raise OCRError('输出 PDF 密码验证失败，未提交结果。')
                    if check.is_repaired or document_signature(check) != structure:
                        raise OCRError('输出 PDF 页面或导航结构校验失败，未提交结果。')
                    if safety.signature == 'present' and signature_state(check) != 'none':
                        raise OCRError('输出 PDF 未能移除原数字签名，未提交结果。')
                    # Font subsetting can touch shared resources: also verify skipped/unselected pages.
                    with p.open(source) as original:
                        if original.needs_pass and not original.authenticate(options.password or ''):
                            raise OCRError('原文档在校验期间无法授权，未提交结果。')
                        for index in range(doc.page_count):
                            report(index, pages_to_verify, tr('正在校验第 {p0} 页', p0=index + 1))
                            check_cancel(cancel_check)
                            page = check[index]
                            if index in checks:
                                _verify_search_layer(page, checks[index], cancel_check)
                                if _appearance_digest(page) != appearances[index]:
                                    raise OCRError('输出页面显示校验失败，未提交结果。')
                            elif _appearance_digest(original[index]) != _appearance_digest(page):
                                raise OCRError('未识别页面的可见内容校验失败，未提交结果。')
                report(pages_to_verify, pages_to_verify, tr('已完成校验'))
            if stamp(source) != source_stamp:
                raise OCRError('识别期间原文件发生变化，未提交过期结果。')
            commit_file(temp, destination, None, cancel=cancel_check)
            temp = None
        warnings = ('扫描页判定使用启发式；复杂混合版面请核对搜索结果及金额、编号。',)
        return OCRJobResult(str(destination), tuple(processed), tuple(skipped), tuple(failures), warnings)
    except (OperationCancelled, OCRError):
        raise
    except StorageError as exc:
        raise OCRError(str(exc)) from None
    except Exception:
        raise OCRError('OCR 未完成：文件无法读写、磁盘空间不足或 PDF 内容异常。原文件未改动。') from None
    finally:
        if temp:
            Path(temp).unlink(missing_ok=True)
