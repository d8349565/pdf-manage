"""Read naming evidence from the current workspace without writing an OCR PDF."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock

import pymupdf as pdf

from app.i18n import tr
from app.ocr.naming import Line, Suggestion, _clean, match_profile, rows, safe_stem, suggest
from app.output import check_cancel


def _native(store, ref, number, cancel):
    with store._render_page(ref, cancel) as page:
        # Text boxes ignore PDF /Rotate. The workspace adds its own independent turn.
        extra = pdf.Matrix(1, 1).prerotate(ref.rotation)
        rect = page.rect * extra
        matrix = page.rotation_matrix * extra
        words = page.get_text('words')
        has_images = bool(page.get_image_info()) if words else bool(page.get_contents())
        lines = []
        for x0, y0, x1, y1, text, *_ in words:
            box = pdf.Rect(x0, y0, x1, y1) * matrix
            if not box.intersects(rect) or not text.strip():
                continue
            lines.append(Line(_clean(text), (box.x0-rect.x0)/rect.width, (box.y0-rect.y0)/rect.height,
                              (box.x1-rect.x0)/rect.width, (box.y1-rect.y0)/rect.height, page=number))
    # Join neighbouring glyphs in existing OCR layers, never a whole table row.
    result = []
    for row in rows(lines):
        prev = row[0]
        for line in row[1:]:
            gap = (line.left - prev.right) * rect.width
            height = (line.bottom - line.top) * rect.height
            # Widely spaced Chinese headings are often separate single-character words.
            spaced = (len(line.text) == 1 and '一' <= line.text <= '鿿' and '一' <= prev.text[-1] <= '鿿')
            if -.25 * height <= gap <= (1.1 if spaced else .45) * height:
                prev = replace(prev, text=_clean(prev.text+' '+line.text), right=line.right)
            else:
                result.append(prev)
                prev = line
        result.append(prev)
    return result, has_images


def _pixels(store, ref, dpi, cancel):
    from PIL import Image
    from app.ocr.service import _render_dpi
    with store._render_page(ref, cancel) as page:
        dpi = _render_dpi(page.rect, dpi)
        # Also bound projection arrays on very long, narrow sheets.
        dpi = min(dpi, int(72 * 24000 / max(page.rect.width, page.rect.height)))
        if dpi < 1:
            raise ValueError(tr('所选页面尺寸异常，请缩小导出范围后重试。'))
        matrix = pdf.Matrix(dpi/72, dpi/72).prerotate(ref.rotation)
        pix = page.get_pixmap(matrix=matrix, colorspace=pdf.csGRAY, alpha=False, annots=False)
        return Image.frombytes('L', (pix.width, pix.height), pix.samples_mv)


def _focus(image, profiles, number):
    """Recognize the title and the union of the requested boxes in one pass."""
    from PIL import Image
    fields = [f for p in profiles if p.reads(number) for f in p.fields]
    if not fields or any(not f.regions for f in fields):
        return image
    boxes = {(x, y, r, b) for f in fields for n, x, y, r, b in f.regions if n in (0, number)}
    if number == 1:
        boxes.add((0, 0, 1, .16))
    w, h = image.size
    result = Image.new('L', image.size, 255)
    for x, y, right, bottom in boxes:
        # Padding protects glyphs at the edge. Only centers inside the actual box qualify.
        area = (max(0, int(w*x)-16), max(0, int(h*y)-16),
                min(w, int(w*right)+16), min(h, int(h*bottom)+16))
        result.paste(image.crop(area), area)
    return result


def _pack(image):
    """Keep wide blank gaps out of detection, without changing the field coordinates."""
    from PIL import Image
    mask = image.point(lambda v: 255 if v < 165 else 0)
    pad = max(12, min(42, image.height // 80))
    bands = []
    for y, ink in enumerate(mask.getprojection()[1]):
        if not ink:
            continue
        if not bands or bands[-1][1] + pad*2 < y:
            bands.append([max(0, y-pad), 0])
        bands[-1][1] = min(image.height, y+pad+1)
    if not bands:
        return image, image.size, [(0, 1, 0, 0)]
    boxes = []
    for top, bottom in bands:
        left, _, right, _ = mask.crop((0, top, image.width, bottom)).getbbox()
        boxes.append((max(0, left-pad), top, min(image.width, right+pad), bottom))
    width = max(r-x for x, _, r, _ in boxes)
    height = sum(b-y for _, y, _, b in boxes)
    packed = Image.new('L', (width, height), 255)
    offset, mapping = 0, []
    for box in boxes:
        x, y, _, bottom = box
        packed.paste(image.crop(box), (0, offset))
        mapping.append((offset, offset+bottom-y, x, y-offset))
        offset += bottom-y
    # Keep the same aspect ratio. A failed match is retried at full resolution.
    packed.thumbnail((980, 1280))
    return packed, (width, height), [(top/height, bottom/height, x, y) for top, bottom, x, y in mapping]


class _Reader:
    def __init__(self, store, resources, cancel, runtime):
        self.store, self.resources, self.cancel = store, resources, cancel
        self.runtime = runtime
        self.engine = None

    def scan(self, image, number):
        check_cancel(self.cancel)
        if self.engine is None:
            from app.ocr.engine import OCREngine
            from app.storage import TemporaryWorkspace
            root = self.runtime()
            scratch = self.resources.enter_context(TemporaryWorkspace('naming'))
            self.path = Path(scratch) / 'page.png'
            self.engine = OCREngine(root, self.cancel)
            self.resources.callback(self.engine.close)
        image.save(self.path, compress_level=1)
        result = []
        w, h = image.size
        for line in self.engine.recognize(self.path, number-1, word_boxes=False):
            x, y, r, b = line.bbox
            if line.text.strip():
                result.append(Line(_clean(line.text), x/w, y/h, r/w, b/h, line.confidence, number))
        return result

    def read(self, ref, number, profiles, original):
        lines, has_images = _native(self.store, ref, number, self.cancel)
        profile = match_profile(profiles, lines) if number == 1 else profiles[0]
        if not has_images or (profile and lines and not suggest(profile, lines, original).review):
            return profile, lines
        image = _pixels(self.store, ref, max(p.dpi for p in profiles), self.cancel)
        if image.getextrema()[0] >= 250:
            return profile, lines
        focused = _focus(image, profiles, number)
        packed, (pw, ph), mapping = _pack(focused)
        scanned = []
        for line in self.scan(packed, number):
            for top, bottom, x, y in mapping:
                if top <= line.y < bottom:
                    w, h = image.size
                    scanned.append(Line(line.text, (line.left*pw+x)/w, (line.top*ph+y)/h,
                                        (line.right*pw+x)/w, (line.bottom*ph+y)/h,
                                        line.score, number))
                    break
        if number == 1:
            profile = match_profile(profiles, scanned)
            if not profile or (profile.pages == ((1, 1),) and suggest(profile, scanned, original).review):
                full = self.scan(image, number)
                retry = match_profile(profiles, full)
                if retry and (not profile or retry == profile and not suggest(retry, full, original).review):
                    return retry, full
        return profile, scanned

    def group(self, pages, group, profiles, report):
        original = Path(pages[group[0]].source_path).stem
        profile = None
        evidence = []
        for number, page_index in enumerate(group, 1):
            check_cancel(self.cancel)
            if number > 1 and not profile.reads(number):
                continue
            report(page_index)
            profile, lines = self.read(pages[page_index], number, profiles if number == 1 else [profile], original)
            if not profile:
                break
            if profile.reads(number):
                evidence.extend(lines)
        item = suggest(profile, evidence, original) if profile else Suggestion('', '', tr('未匹配到唯一规则'))
        if item.review:
            label = tr('待核对') + '_' + tr('第 {p0} 页', p0=group[0]+1)
            item = replace(item, stem=safe_stem(label + ('_' + item.stem if item.stem else '')))
        return item


def recognize_groups(store, pages, groups, profiles, progress=None, cancel=None, *, runtime_dir=None):
    """MTO page numbers restart at 1 for every split file, even for reordered ranges."""
    store.require_operation(pages, 'copy')
    store.require_operation(pages, 'modify')
    results = [None] * len(groups)
    tasks = iter(enumerate(groups))
    stopped, lock, loading = Event(), Lock(), Lock()
    completed, root = 0, None

    def cancelled():
        return stopped.is_set() or (cancel and cancel())

    def runtime():
        nonlocal root
        with loading:
            if root is None:
                from app.ocr.model_manager import validate_runtime
                root, _ = validate_runtime(runtime_dir, cancel=cancelled)
            return root

    def report(page):
        if progress:
            with lock:
                progress(completed, len(groups), tr('正在识别第 {p0} 页文字', p0=page+1))

    def consume():
        nonlocal completed
        with ExitStack() as resources:
            reader = _Reader(store, resources, cancelled, runtime)
            while True:
                with lock:
                    task = next(tasks, None)
                if task is None:
                    return
                index, group = task
                results[index] = reader.group(pages, group, profiles, report)
                with lock:
                    completed += 1

    # PdfStore serializes all MuPDF work. Only the independent CPU workers overlap.
    parallel = False
    if len(groups) >= 10:
        from app.ocr.service import _can_parallelize
        parallel = _can_parallelize()
    if parallel:
        from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(consume) for _ in range(2)]
            try:
                for job in wait(jobs, return_when=FIRST_EXCEPTION).done:
                    job.result()
            finally:
                stopped.set()
    else:
        consume()
    check_cancel(cancel)
    if progress:
        progress(len(groups), len(groups), tr('识别完成'))
    return results


def unique_stems(stems):
    """Disambiguate both generated and manually corrected names before export."""
    used = set()
    counters = {}
    result = []
    for raw in stems:
        stem = safe_stem(raw)
        if not stem:
            raise ValueError(tr('文件名不能为空'))
        key = stem.casefold()
        name = stem
        while name.casefold() in used:
            counters[key] = counters.get(key, 1) + 1
            name = f'{stem} ({counters[key]})'
        used.add(name.casefold())
        result.append(name)
    return result
