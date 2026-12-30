"""Read naming evidence from the current workspace without writing an OCR PDF."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from threading import Event, Lock

import pymupdf as pdf
from PIL import Image

from app.i18n import tr
from app.ocr.contracts import OCRError
from app.ocr.naming_layout import _with_dividers, vector_grid
from app.ocr.naming_legacy import date_aliases
from app.ocr.naming import Line, Suggestion, _clean, confirms_upright, match_profile, rows, safe_stem, suggest
from app.output import check_cancel


def _text_turn(page, textpage):
    """Read the dominant text baseline in the displayed PDF, including /Rotate."""
    weights = [0, 0, 0, 0]
    for block in textpage.extractDICT()['blocks']:
        for line in block.get('lines', ()):
            if line.get('wmode'):
                continue  # Vertical writing alone is not evidence of a sideways page.
            x, y = line['dir']
            axes = (x, -y, -x, y)
            if max(axes) < .98:
                continue
            weights[axes.index(max(axes))] += sum(
                c.isalnum() for span in line['spans'] for c in span['text'])
    best = max(weights)
    if not best or best < .8 * sum(weights):
        return None
    return (90 * weights.index(best) - page.rotation) % 360


def _native(store, ref, number, cancel, profiles=()):
    with store._render_page(ref, cancel) as page:
        # Text boxes ignore PDF /Rotate. The workspace adds its own independent turn.
        extra = pdf.Matrix(1, 1).prerotate(ref.rotation)
        rect = page.rect * extra
        matrix = page.rotation_matrix * extra
        regions = {box for p in profiles if p.reads(number) for f in p.fields
                   if f.isolate for box in f.boxes(number)}
        textpage = store._textpage_for_page(ref, page, pdf.TEXTFLAGS_WORDS)
        words = textpage.extractWORDS()
        grid = None
        if words and any(f.needs_grid for p in profiles for f in p.fields):
            try:
                grid = vector_grid(page, matrix, rect)
            except (RuntimeError, ValueError):
                pass  # The raster probe can still recover ruled cells.
        has_images = bool(page.get_image_info()) if words else bool(page.get_contents())
        lines = []
        for x0, y0, x1, y1, text, *_ in words:
            box = pdf.Rect(x0, y0, x1, y1) * matrix
            if not box.intersects(rect) or not text.strip():
                continue
            lines.append(Line(_clean(text), (box.x0-rect.x0)/rect.width, (box.y0-rect.y0)/rect.height,
                              (box.x1-rect.x0)/rect.width, (box.y1-rect.y0)/rect.height, page=number, grid=grid))
        result = _merge_words(lines, grid, rect)
        if regions and result:
            inverse = ~matrix
            for i, line in enumerate(result):
                check_cancel(cancel)
                clips = {}
                for box in regions:
                    _, left, top, right, bottom = box
                    if not top <= line.y <= bottom or left <= line.left and line.right <= right:
                        continue
                    x, end = max(left, line.left), min(right, line.right)
                    if end <= x:
                        continue
                    # TextPage is in the unrotated coordinate system. Use the
                    # original baseline to exclude adjacent rows in a tall box.
                    area = pdf.Rect(rect.x0+x*rect.width, rect.y0+max(top, line.top)*rect.height,
                                    rect.x0+end*rect.width, rect.y0+min(bottom, line.bottom)*rect.height)
                    value = _clean(textpage.extractTextbox(area * inverse))
                    clips[box] = replace(line, text=value, left=x, right=end) if value else None
                if clips:
                    result[i] = replace(line, clips=clips)
        return result, has_images


def _merge_words(lines, grid, rect):
    # Join neighbouring glyphs in existing OCR layers, never a whole table row.
    result = []
    for row in rows(lines):
        prev = row[0]
        for line in row[1:]:
            gap = (line.left - prev.right) * rect.width
            height = (line.bottom - line.top) * rect.height
            # Widely spaced Chinese headings are often separate single-character words.
            spaced = (len(line.text) == 1 and '一' <= line.text <= '鿿' and '一' <= prev.text[-1] <= '鿿')
            separate = grid and any(prev.x < x < line.x and a <= line.y <= b for x, a, b in grid.vertical)
            if not separate and -.25 * height <= gap <= (1.1 if spaced else .45) * height:
                prev = replace(prev, text=_clean(prev.text+' '+line.text), right=line.right)
            else:
                result.append(prev)
                prev = line
        result.append(prev)
    return result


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
    boxes = {(x, y, r, b) for f in fields for _, x, y, r, b in f.boxes(number)}
    if number == 1 and any(p.keywords for p in profiles):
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
    # Keep orientation-independent legibility for both portrait and landscape sheets.
    packed.thumbnail((1440, 1440))
    return packed, (width, height), [(top/height, bottom/height, x, y) for top, bottom, x, y in mapping]


def _png(image):
    data = BytesIO()
    image.save(data, format='PNG', compress_level=1)
    return data.getvalue()


_CLOCKWISE = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
              270: Image.Transpose.ROTATE_90}


def _heading_angle(profiles, lines, size):
    """A detected title near a page edge suggests a turn, never a filename."""
    w, h = size
    angles = set()
    for line in lines:
        if line.score < .85 or line.page != 1:
            continue
        width, height = (line.right-line.left)*w, (line.bottom-line.top)*h
        if width > height*1.5:
            angle = 0 if line.y <= .16 else 180 if line.y >= .84 else None
        elif height > width*1.5:
            angle = 90 if line.x <= .16 else 270 if line.x >= .84 else None
        else:
            continue
        if angle is not None and match_profile(profiles, [line]):
            angles.add(angle)
    return next(iter(angles)) if len(angles) == 1 else None


@dataclass
class _Scan:
    original: Image.Image
    png: bytes | None = None
    title: list | None = None
    verified: Suggestion | None = None
    full: list | None = None


def _boxed(profile, *, sole=False):
    # In the worker protocol limit=1 means a scalar, not the first row of a list.
    # A single unconditional profile needs no title to select it, but still
    # requires an explicitly bound, independently verified table column.
    return ((profile.keywords or (sole and any(f.bound_column for f in profile.fields)))
            and profile.pages == ((1, 1),) and 0 < len(profile.fields) <= 12
            and all(f.legacy or (not profile.noise and not f.start and not f.end and not f.exclude
                                 and not f.join_wrapped and not f.continuation
                                 and (f.mode == 'inline' and not f.multiple or f.mode == 'column' and f.multiple))
                    for f in profile.fields)
            and all(not f.multiple or f.limit > 1 for f in profile.fields)
            and all(f.anchors and len(f.regions) == 1 and f.regions[0][0] in (0, 1)
                    for f in profile.fields))


class _Reader:
    def __init__(self, store, resources, cancel, runtime, runtime_dir=None):
        self.store, self.resources, self.cancel = store, resources, cancel
        self.runtime = runtime
        self.runtime_dir = runtime_dir
        self.engine = None
        self.auto_rotate = True
        self.manual_turns = {}
        self.diagnose = False

    def _start(self):
        check_cancel(self.cancel)
        if self.engine is None:
            from app.ocr.engine import naming_engine
            from app.storage import TemporaryWorkspace
            scratch = self.resources.enter_context(TemporaryWorkspace('naming'))
            self.engine = self.resources.enter_context(
                naming_engine(self.runtime_dir, self.runtime, self.cancel))
            self.path = Path(scratch) / ('page.zxraw' if getattr(self.engine, 'supports_raw', False) else 'page.png')

    def _write_image(self, data):
        if isinstance(data, Image.Image):
            if getattr(self.engine, 'supports_raw', False):
                from app.ocr.engine import write_raw_image
                gray = data if data.mode == 'L' else data.convert('L')
                write_raw_image(self.path, gray.width, gray.height, 1, gray.tobytes())
                return
            data = _png(data)
        self.path.write_bytes(data)

    def scan(self, png, size, number, *, fields=None):
        check_cancel(self.cancel)
        if png is not None:
            self._write_image(png)
        result = []
        w, h = size
        options = {} if fields is None else {'fields': fields}
        for line in self.engine.recognize(self.path, number-1, word_boxes=False, **options):
            x, y, r, b = line.bbox
            if line.text.strip():
                result.append(Line(_clean(line.text), x/w, y/h, r/w, b/h, line.confidence, number,
                                   source='direct' if fields is not None else 'ocr'))
        return result

    def _heading(self, prepared, profiles):
        # Select per document. Neither the previous page nor the order in the
        # JSON is evidence. Only an exact, unambiguous heading qualifies here.
        if prepared.title is None:
            frame = prepared.original if getattr(self.engine, 'supports_raw', False) else prepared.png
            prepared.title = self.scan(frame, prepared.original.size, 1, fields=[])
        title = prepared.title
        if len(title) != 1 or title[0].score < .97:
            return None
        profile = match_profile(profiles, title)
        if (not profile or not _boxed(profile)
                or title[0].text.casefold() not in {k.casefold() for k in profile.keywords}):
            return None
        return profile

    def _direct(self, prepared, profiles, original):
        if len(profiles) == 1 and not profiles[0].keywords:
            profile = profiles[0]
            if not _boxed(profile, sole=True):
                return None
            frame = prepared.original if getattr(self.engine, 'supports_raw', False) else prepared.png
            title = []
        else:
            profile = self._heading(prepared, profiles)
            if not profile:
                return None
            frame, title = None, prepared.title
        # The worker appends cells without a column id. Request one list per
        # call, reuse the same image, and verify the count for each field.
        columns = [f for f in profile.fields if f.multiple]
        batches = [[f for f in profile.fields if not f.multiple or f is columns[0]]]
        batches.extend([f] for f in columns[1:])
        expected, lines = {}, list(title)
        for fields in batches:
            boxes = [(f.regions[0][1:], f.limit, f.anchors + date_aliases(f)) for f in fields]
            values = self.scan(frame, prepared.original.size, 1, fields=boxes)
            frame = None
            if (len(values) < len(fields) or any(not max(.90, profile.threshold) <= v.score <= 1 for v in values)
                    or any(not f.contains(v) for f, v in zip(fields, values))):
                return None
            column = next((f for f in fields if f.multiple), None)
            cells = values[len(fields):]
            if column:
                if not 1 <= len(cells) <= column.limit or not all(column.contains(v) for v in cells):
                    return None
                expected[column.key] = len(cells)
            elif cells:
                return None
            lines.extend(values)
        item = suggest(profile, lines, original, expected_items=expected, diagnose=self.diagnose)
        if item.review:
            return None
        # _boxed only accepts profiles that take all their data from page 1.
        prepared.verified = item
        return profile, lines

    def prepare(self, ref, number, profiles, original):
        """Render under PdfStore's lock, then release it before any OCR wait."""
        check_cancel(self.cancel)
        lines, has_images = _native(self.store, ref, number, self.cancel, profiles)
        profile = match_profile(profiles, lines) if number == 1 else profiles[0]

        def render_rules():
            dpi = max(1, min(144, round(2000*72/max(self.store.page_size(ref)))))
            return _pixels(self.store, ref, dpi, self.cancel)

        lines = _with_dividers(lines, profile, render_rules)
        if not has_images or (profile and lines and not suggest(profile, lines, original).review):
            return profile, lines
        image = _pixels(self.store, ref, max(p.dpi for p in profiles), self.cancel)
        if image.getextrema()[0] >= 250:
            return profile, lines
        return self._scan_input(image, number, profiles)

    def _scan_input(self, image, number, profiles):
        check_cancel(self.cancel)
        if (number == 1 and 600 <= image.width <= 4800 and image.width*image.height <= 12_000_000
                and (self.engine is None or getattr(self.engine, 'field_reader', False))
                and any(_boxed(p, sole=len(profiles) == 1) for p in profiles)):
            payload = image if getattr(self.engine, 'supports_raw', False) else _png(image)
            return _Scan(image, payload)
        # The detector's field mask must be cut from the final upright image.
        return _Scan(image)

    def _turn(self, prepared, profiles):
        self._start()
        if not getattr(self.engine, 'supports_turn', False):
            return 0
        if prepared.png is not None and self.engine.field_reader and any(p.keywords for p in profiles):
            # Reuse the normal title probe. A confirmed upright page needs no
            # additional PNG, direction request, or second title recognition.
            if self._heading(prepared, profiles):
                return 0
        else:
            image = prepared.original
            factor = max(1, max(image.size)//1050)
            self._write_image(image.reduce(factor) if factor > 1 else image)
        return self._detect_turn(prepared.original)

    def _detect_turn(self, image):
        angle = self.engine.page_turn(self.path)
        if angle is not None:
            return angle
        # Dark table rules can hide pale print in the orientation thumbnail.
        # Only enhance the probe. OCR and export always use the original pixels.
        check_cancel(self.cancel)
        factor = max(1, max(image.size)//1050)
        probe = image.reduce(factor) if factor > 1 else image
        self._write_image(probe.point(lambda v: 255 - 3*(255-v)))
        return self.engine.page_turn(self.path)

    def _continuation_turn(self, ref):
        # A page number or an existing OCR layer says nothing about the visible
        # scan. Check the pixels of image-dominant pages even when they have text.
        from app.ocr.page_detector import has_large_image_area
        with self.store._render_page(ref, self.cancel) as page:
            if not page.get_contents():
                return 0
            if not has_large_image_area(page):
                textpage = self.store._textpage_for_page(ref, page, pdf.TEXTFLAGS_WORDS)
                if textpage.extractWORDS():
                    return _text_turn(page, textpage)
        # Outside the naming range a small direction probe suffices. Never
        # extract filename fields or infer orientation from the paper shape.
        dpi = max(1, min(96, round(1050*72/max(self.store.page_size(ref)))))
        image = _pixels(self.store, ref, dpi, self.cancel)
        if image.getextrema()[0] >= 250:
            return 0
        self._start()
        if not getattr(self.engine, 'supports_turn', False):
            return None
        self._write_image(image)
        return self._detect_turn(image)

    def read(self, prepared, number, profiles, original):
        if not isinstance(prepared, _Scan):
            return prepared
        self._start()
        if prepared.png is not None and getattr(self.engine, 'field_reader', False):
            try:
                direct = self._direct(prepared, profiles, original)
            except OCRError:
                direct = None
            if direct:
                return direct
        # Discard speculative fields but keep the same oriented pixels for
        # the detector, independent field retries and a single full-page retry.
        image = prepared.original
        packed, (pw, ph), mapping = _pack(_focus(image, profiles, number))
        scanned = []
        for line in self.scan(packed, packed.size, number):
            for top, bottom, x, y in mapping:
                if top <= line.y < bottom:
                    w, h = image.size
                    scanned.append(Line(line.text, (line.left*pw+x)/w, (line.top*ph+y)/h,
                                        (line.right*pw+x)/w, (line.bottom*ph+y)/h,
                                        line.score, number, source='ocr'))
                    break
        if number == 1:
            profile = match_profile(profiles, scanned)
            if not profile:
                prepared.full = self._full_page(prepared)
                profile = match_profile(profiles, prepared.full)
                prepared.full = _with_dividers(prepared.full, profile, lambda: image)
                return profile, prepared.full
        else:
            profile = profiles[0]
        return profile, _with_dividers(scanned, profile, lambda: image)

    def _full_page(self, prepared, number=1):
        image = prepared.original
        frame = image if getattr(self.engine, 'supports_raw', False) else (prepared.png or image)
        lines = self.scan(frame, image.size, number)
        # Tag the original read once so reusing it cannot produce a second vote.
        return [replace(line, page=number, full_page=True, source='full') for line in lines]

    def _rechecks(self, prepared, profiles, profile, number=1):
        """Re-read a weak field independently. Share one full-page retry across all fields."""
        image = prepared.original

        def retry(field):
            check_cancel(self.cancel)
            boxes = field.boxes(number)
            if len(boxes) == 1:
                _, x, y, right, bottom = boxes[0]
                w, h = image.size
                # Pad the crop so labels near the edge remain legible.
                # Map back to page space so Field.contains still enforces the original box.
                left, top = max(0, int(w*(x-.03))), max(0, int(h*(y-.02)))
                rect = left, top, min(w, round(w*(right+.03))), min(h, round(h*(bottom+.02)))
                crop = image.crop(rect)
                if min(crop.size) >= 32 and max(crop.size) <= 5*min(crop.size):
                    lines = self.scan(crop, crop.size, number)
                    mapped = [Line(l.text, (left+l.left*crop.width)/w, (top+l.top*crop.height)/h,
                                   (left+l.right*crop.width)/w, (top+l.bottom*crop.height)/h, l.score,
                                   number, source='crop')
                              for l in lines]
                    yield _with_dividers(mapped, profile, lambda: image)
            if prepared.full is None:
                prepared.full = self._full_page(prepared, number)
                if number == 1 and match_profile(profiles, prepared.full) != profile:
                    prepared.full = []
                else:
                    prepared.full = _with_dividers(prepared.full, profile, lambda: image)
            if prepared.full:
                yield prepared.full
        return retry

    def _group_rechecks(self, scans, evidence, profiles, profile):
        """Rebuild only affected pages, preserving native text and the original order.

        Keep references and small full-page results, never one bitmap per page.
        """
        cached = {}
        def retry(field):
            cropped, full = {}, {}
            for page, (ref, rotation, cover) in scans.items():
                if field.regions and not field.boxes(page):
                    continue
                check_cancel(self.cancel)
                prepared = cover
                if prepared is None:
                    image = _pixels(self.store, ref, profile.dpi, self.cancel)
                    if rotation:
                        image = image.transpose(_CLOCKWISE[rotation])
                    prepared = _Scan(image, full=cached.get(page))
                for reading in self._rechecks(prepared, profiles, profile, page)(field):
                    if reading:
                        (full if reading is prepared.full else cropped)[page] = reading
                cached[page] = prepared.full
            for replacements in (cropped, full):
                if replacements:
                    yield ([v for v in evidence if v.page not in replacements]
                           + [v for values in replacements.values() for v in values])
        return retry

    def _edge_probe(self, image, profiles):
        """When sideways text wasn't legible, read the four possible headers together."""
        check_cancel(self.cancel)
        small = image.reduce(max(1, (max(image.size)+1599)//1600))
        w, h = small.size
        dx, dy = max(1, round(w*.16)), max(1, round(h*.16))
        bands = ((0, (0, 0, w, dy)), (90, (0, 0, dx, h)),
                 (180, (0, h-dy, w, h)), (270, (w-dx, 0, w, h)))
        canvas = Image.new('L', (max(w, h), 2*(dx+dy)+60), 255)
        top, spans = 0, []
        for angle, box in bands:
            band = small.crop(box)
            if angle:
                band = band.transpose(_CLOCKWISE[angle])
            canvas.paste(band, (0, top))
            spans.append((angle, top, top+band.height))
            top += band.height+20
        lines = self.scan(canvas, canvas.size, 1)
        hits = [angle for angle, top, bottom in spans
                if match_profile(profiles, [l for l in lines if l.score >= .85
                                            and top <= l.y*canvas.height < bottom
                                            and (l.right-l.left)*canvas.width > (l.bottom-l.top)*canvas.height])]
        return hits[0] if len(hits) == 1 else None

    def _retry_cover(self, prepared, profiles, profile, lines, original):
        # A weak or even confidently wrong angle can leave the title readable
        # down the side of the page while every configured box misses its field.
        if prepared.verified is not None or not any(p.keywords for p in profiles):
            return None
        image = prepared.original
        delta = _heading_angle(profiles, lines, image.size)
        if delta == 0 or (profile and not suggest(profile, lines, original).review):
            return None
        if delta is None:
            delta = self._edge_probe(image, profiles)
        if not delta:
            return None
        check_cancel(self.cancel)
        upright = self._scan_input(image.transpose(_CLOCKWISE[delta]), 1, profiles)
        winner, reread = self.read(upright, 1, profiles, original)
        if not winner or (profile and winner is not profile) or not winner.reads(1):
            return None
        single = winner.pages == ((1, 1),)
        recheck = self._rechecks(upright, profiles, winner) if single else None
        item = upright.verified or suggest(winner, reread, original, recheck=recheck, diagnose=self.diagnose)
        if confirms_upright(profiles, winner, reread, item, upright.original.size):
            if single:
                upright.verified = item
            return delta, upright, winner, reread
        return None

    def cover(self, pages, group, profiles):
        ref = pages[group[0]].rotated(self.manual_turns.get(group[0], 0))
        return self.prepare(ref, 1, profiles, Path(ref.source_path).stem)

    def group(self, pages, group, profiles, report, first):
        original = Path(pages[group[0]].source_path).stem
        profile = None
        evidence = []
        box_reads = {}
        scans = {}
        turns = {}
        uncertain_cover = False
        for number, page_index in enumerate(group, 1):
            check_cancel(self.cancel)
            angle = 0
            ref = pages[page_index]
            auto = self.auto_rotate and not ref.rotation and page_index not in self.manual_turns
            if page_index in self.manual_turns:
                turns[page_index] = self.manual_turns[page_index]
                ref = ref.rotated(turns[page_index])
            if number > 1 and (not profile or not profile.reads(number)):
                if auto:
                    report(page_index)
                    try:
                        turns[page_index] = self._continuation_turn(ref)
                    except OCRError:
                        turns[page_index] = None
                continue
            candidates = profiles if number == 1 else [profile]
            if number == 1:
                prepared = first
            else:
                report(page_index)
                prepared = self.prepare(ref, number, candidates, original)
            if auto:
                scan = isinstance(prepared, _Scan)
                try:
                    angle = self._turn(prepared, candidates) if scan else self._continuation_turn(ref)
                except OCRError:
                    if scan and not self.engine:
                        raise
                    angle = None
                if number == 1 and scan:
                    uncertain_cover = angle is None
                turns[page_index] = angle
                if angle:
                    if scan:
                        upright = prepared.original.transpose(_CLOCKWISE[angle])
                        prepared = self._scan_input(upright, number, candidates)
                    else:
                        # Reproject native text into the upright naming boxes.
                        prepared = self.prepare(ref.rotated(angle), number, candidates, original)
                    if number == 1:
                        first = prepared
            profile, lines = self.read(prepared, number, candidates, original)
            if number == 1 and isinstance(prepared, _Scan) and auto:
                try:
                    retry = self._retry_cover(prepared, profiles, profile, lines, original)
                except OCRError:
                    retry = None  # A speculative probe must not discard an existing result.
                if retry:
                    delta, first, profile, lines = retry
                    turns[page_index] = ((turns.get(page_index) or 0) + delta) % 360
                    uncertain_cover = False
            if profile and profile.reads(number):
                evidence.extend(lines)
                if isinstance(prepared, _Scan):
                    # Anchor-based rules require a wider scan. Keep it for layout
                    # matching but never pass its label+value lines to a new
                    # workflow box. Batch all such boxes in one masked read.
                    boxes = tuple(f for f in profile.fields if f.isolate and f.boxes(number))
                    if boxes and any(not f.regions for p in candidates for f in p.fields if p.reads(number)):
                        sheet = first if number == 1 else prepared
                        mask = replace(profile, keywords=(), fields=boxes)
                        _, box_reads[number] = self.read(_Scan(sheet.original), number, (mask,), original)
                    scans[number] = (ref, angle or 0, first if number == 1 else None)
        if not profile:
            item = Suggestion('', '', tr('未匹配到唯一规则'))
        elif isinstance(first, _Scan) and first.verified is not None:
            item = first.verified
        else:
            recheck = None
            if profile.pages == ((1, 1),) and isinstance(first, _Scan):
                recheck = self._rechecks(first, profiles, profile)
            elif scans:
                recheck = self._group_rechecks(scans, evidence, profiles, profile)
            item = suggest(profile, evidence, original, recheck=recheck, diagnose=self.diagnose, box_reads=box_reads)
        if profile is not None:
            # Imported profiles may share a display name. Keep the actual winner.
            item = replace(item, profile_index=next(i for i, p in enumerate(profiles) if p is profile))
            if uncertain_cover and confirms_upright(profiles, profile, evidence, item, first.original.size):
                # Only the cover has been verified. Keep any uncertain continuations.
                turns[group[0]] = 0
        # Direction issues require review, but do not change a verified name.
        if item.review:
            label = tr('待核对') + '_' + tr('第 {p0} 页', p0=group[0]+1)
            item = replace(item, stem=safe_stem(label + ('_' + item.stem if item.stem else '')))
        if turns:
            item = replace(item, turns=tuple(turns.items()))
            unclear = [(tr('第 {p0} 页', p0=i+1), 'direction') for i, turn in turns.items() if turn is None]
            if unclear:
                item = replace(item, review='、'.join(filter(None, (item.review, tr('页面方向')))),
                               issues=(*item.issues, *unclear))
        if item.review:
            return item
        if self.auto_rotate:
            # Switching off keeps manual corrections but removes automatic ones.
            if all(angle == self.manual_turns.get(i, 0) for i, angle in turns.items()):
                item = replace(item, orientation_independent=True)
        elif len(group) == 1 and (group[0] in self.manual_turns or pages[group[0]].rotation
                                  or isinstance(first, _Scan) and (first.verified is not None
                                      or confirms_upright(profiles, profile, evidence, item, first.original.size))):
            # The exact heading / validated boxes establish uprightness without
            # another OCR call. A cover alone says nothing about continuations.
            item = replace(item, orientation_independent=True)
        return item


@contextmanager
def preview_reader(store, pages, cancel):
    """Use one cancellable OCR process while browsing, with the same group logic as export."""
    def runtime():
        from app.ocr.model_manager import validate_runtime
        return validate_runtime(cancel=cancel, parallel=True)[0]

    with ExitStack() as resources:
        reader = _Reader(store, resources, cancel, runtime)

        def read(group, profiles, auto_rotate=True, manual_turns=None, *, report=lambda _: None):
            check_cancel(cancel)
            selected = [pages[i] for i in group]
            store.require_operation(selected, 'copy')
            store.require_operation(selected, 'modify')
            reader.auto_rotate = auto_rotate
            reader.manual_turns = manual_turns or {}
            if profiles is None:
                # An empty layout only needs its visible sheet turned upright.
                # No text extraction, attachment scan or filename suggestion yet.
                row, = group
                angle = reader.manual_turns.get(row)
                if angle is None and auto_rotate and not pages[row].rotation:
                    angle = reader._continuation_turn(pages[row])
                return Suggestion('', '', profile_index=0, turns=((row, angle),))
            first = reader.cover(pages, group, profiles)
            return reader.group(pages, group, profiles, report, first)

        yield read


def recognize_groups(store, pages, groups, profiles, progress=None, cancel=None, *, runtime_dir=None,
                     previews=None, auto_rotate=True, manual_turns=None, diagnose=False):
    """Page numbers restart at 1 for every split file, even for reordered ranges."""
    store.require_operation(pages, 'copy')
    store.require_operation(pages, 'modify')
    results = [previews.get(tuple(group)) if previews and not diagnose else None for group in groups]
    tasks = ((i, group) for i, group in enumerate(groups) if results[i] is None)
    stopped, lock, loading = Event(), Lock(), Lock()
    completed, root = len(groups) - results.count(None), None

    def cancelled():
        return stopped.is_set() or (cancel and cancel())

    def runtime():
        nonlocal root
        with loading:
            if root is None:
                from app.ocr.model_manager import validate_runtime
                root, _ = validate_runtime(runtime_dir, cancel=cancelled, parallel=True)
            return root

    def report(page):
        if progress:
            with lock:
                progress(completed, len(groups), tr('正在处理第 {p0} 页', p0=page+1))

    def take():
        with lock:
            return next(tasks, None)

    def consume(renderer=None):
        nonlocal completed
        with ExitStack() as resources:
            reader = _Reader(store, resources, cancelled, runtime, runtime_dir)
            reader.diagnose = diagnose
            reader.auto_rotate = auto_rotate
            reader.manual_turns = manual_turns or {}
            def cover(group):
                return reader.cover(pages, group, profiles)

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
    if len(groups) - completed >= 5:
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
