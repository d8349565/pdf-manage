"""Read naming evidence from the current workspace without writing an OCR PDF."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from threading import Event, Lock

import pymupdf as pdf
from PIL import Image

from app.i18n import tr
from app.ocr.contracts import OCRError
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


def _png(image):
    data = BytesIO()
    image.save(data, format='PNG', compress_level=1)
    return data.getvalue()


@dataclass
class _Scan:
    original: Image.Image
    png: bytes
    size: tuple
    extent: tuple = ()
    mapping: list | None = None


def _detector_input(image, profiles, number):
    packed, extent, mapping = _pack(_focus(image, profiles, number))
    return _Scan(image, _png(packed), packed.size, extent, mapping)


def _boxed(profile):
    return (profile.keywords and profile.pages == ((1, 1),) and 0 < len(profile.fields) <= 12
            and sum(f.limit > 1 for f in profile.fields) <= 1
            and all(f.anchors and len(f.regions) == 1 and f.regions[0][0] in (0, 1)
                    for f in profile.fields))


class _Reader:
    def __init__(self, store, resources, cancel, runtime):
        self.store, self.resources, self.cancel = store, resources, cancel
        self.runtime = runtime
        self.engine = None

    def _start(self):
        check_cancel(self.cancel)
        if self.engine is None:
            from app.ocr.engine import OCREngine
            from app.storage import TemporaryWorkspace
            root = self.runtime()
            scratch = self.resources.enter_context(TemporaryWorkspace('naming'))
            self.path = Path(scratch) / 'page.png'
            self.engine = OCREngine(root, self.cancel)
            self.resources.callback(self.engine.close)

    def scan(self, png, size, number, *, fields=None):
        check_cancel(self.cancel)
        if png is not None:
            self.path.write_bytes(png)
        result = []
        w, h = size
        options = {} if fields is None else {'fields': fields}
        for line in self.engine.recognize(self.path, number-1, word_boxes=False, **options):
            x, y, r, b = line.bbox
            if line.text.strip():
                result.append(Line(_clean(line.text), x/w, y/h, r/w, b/h, line.confidence, number))
        return result

    def _direct(self, prepared, profiles, original):
        # Select per document. Neither the previous page nor the order in the
        # JSON is evidence. Only an exact, unambiguous heading qualifies here.
        title = self.scan(prepared.png, prepared.size, 1, fields=[])
        if len(title) != 1 or title[0].score < .97:
            return None
        profile = match_profile(profiles, title)
        if (not profile or not _boxed(profile)
                or title[0].text.casefold() not in {k.casefold() for k in profile.keywords}):
            return None
        boxes = [(f.regions[0][1:], f.limit, f.anchors) for f in profile.fields]
        values = self.scan(None, prepared.size, 1, fields=boxes)
        # Every scalar and column header must belong to its original box.
        count = len(boxes)
        if (len(values) < count or any(not max(.90, profile.threshold) <= v.score <= 1 for v in values)
                or any(not f.contains(v) for f, v in zip(profile.fields, values))):
            return None
        column = next((f for f in profile.fields if f.limit > 1), None)
        products = values[count:]
        if column:
            if not 1 <= len(products) <= column.limit or not all(column.contains(v) for v in products):
                return None
        elif products:
            return None
        lines = title + values
        if suggest(profile, lines, original, expected_items=len(products)).review:
            return None
        return profile, lines

    def prepare(self, ref, number, profiles, original):
        """Render under PdfStore's lock, then release it before any OCR wait."""
        check_cancel(self.cancel)
        lines, has_images = _native(self.store, ref, number, self.cancel)
        profile = match_profile(profiles, lines) if number == 1 else profiles[0]
        if not has_images or (profile and lines and not suggest(profile, lines, original).review):
            return profile, lines
        image = _pixels(self.store, ref, max(p.dpi for p in profiles), self.cancel)
        if image.getextrema()[0] >= 250:
            return profile, lines
        check_cancel(self.cancel)
        if (number == 1 and 600 <= image.width <= 4800 and image.width*image.height <= 12_000_000
                and (self.engine is None or getattr(self.engine, 'field_reader', False))
                and any(_boxed(p) for p in profiles)):
            return _Scan(image, _png(image), image.size)
        return _detector_input(image, profiles, number)

    def read(self, prepared, number, profiles, original):
        if not isinstance(prepared, _Scan):
            return prepared
        self._start()
        if prepared.mapping is None:
            if getattr(self.engine, 'field_reader', False):
                try:
                    direct = self._direct(prepared, profiles, original)
                except OCRError:
                    direct = None
                if direct:
                    return direct
            # Discard all speculative fields. Keep the same detector, title
            # resolution, full-page retry and manual review as older packages.
            prepared = _detector_input(prepared.original, profiles, number)
        image, (pw, ph) = prepared.original, prepared.extent
        scanned = []
        for line in self.scan(prepared.png, prepared.size, number):
            for top, bottom, x, y in prepared.mapping:
                if top <= line.y < bottom:
                    w, h = image.size
                    scanned.append(Line(line.text, (line.left*pw+x)/w, (line.top*ph+y)/h,
                                        (line.right*pw+x)/w, (line.bottom*ph+y)/h,
                                        line.score, number))
                    break
        if number == 1:
            profile = match_profile(profiles, scanned)
            if not profile or (profile.pages == ((1, 1),) and suggest(profile, scanned, original).review):
                full = self.scan(_png(image), image.size, number)
                retry = match_profile(profiles, full)
                if retry and (not profile or retry == profile and not suggest(retry, full, original).review):
                    return retry, full
        else:
            profile = profiles[0]
        return profile, scanned

    def group(self, pages, group, profiles, report, first):
        original = Path(pages[group[0]].source_path).stem
        profile = None
        evidence = []
        for number, page_index in enumerate(group, 1):
            check_cancel(self.cancel)
            if number > 1 and not profile.reads(number):
                continue
            if number == 1:
                prepared = first
            else:
                report(page_index)
                prepared = self.prepare(pages[page_index], number, [profile], original)
            profile, lines = self.read(prepared, number, profiles if number == 1 else [profile], original)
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

    def take():
        with lock:
            return next(tasks, None)

    def consume(renderer=None):
        nonlocal completed
        with ExitStack() as resources:
            reader = _Reader(store, resources, cancelled, runtime)
            def cover(group):
                ref = pages[group[0]]
                return reader.prepare(ref, 1, profiles, Path(ref.source_path).stem)

            task, pending = take(), None
            while task:
                check_cancel(cancelled)
                index, group = task
                report(group[0])
                first = pending.result() if pending else cover(group)
                task, pending = take(), None
                # Overlap at most one page per reader with inference. Do not
                # pre-render subsequent pages until the cover selects a profile.
                if renderer and task and isinstance(first, _Scan):
                    pending = renderer.submit(cover, task[1])
                results[index] = reader.group(pages, group, profiles, report, first)
                del first
                with lock:
                    completed += 1

    # PdfStore serializes MuPDF work. Bound both pending rasters and OCR processes.
    parallel = False
    if len(groups) >= 5:
        from app.ocr.service import _can_parallelize
        parallel = _can_parallelize()
    if parallel:
        from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
        with ThreadPoolExecutor(1) as renderer, ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(consume, renderer) for _ in range(2)]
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
