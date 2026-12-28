"""Recover image regions and verify cell ownership for enhanced Word export."""

from collections import defaultdict
from dataclasses import dataclass
import math
from pathlib import Path
import re

import pymupdf as p
from PIL import Image, ImageChops, ImageDraw, ImageFilter

from app.documentimages import _regions, export_image_scale
from app.documentlayout import (_paragraphs, layout_from_raw, order_figures, page_layout, prepare_export_page,
                                table_has_column_gutters, table_has_spatial_fields, table_text_runs)
from app.i18n import tr
from app.ocr.contracts import OCRError
from app.ocr.engine import OCREngine, acquire_engine, write_raw_image
from app.ocr.export_input import page_has_ocr_text
from app.ocr.model_manager import validate_runtime
from app.ocr.page_detector import has_large_image_area
from app.ocr.pdf_export import add_text_layer
from app.ocr.scan_layout import restore_scan
from app.output import check_cancel
from app.pdf2excel.alignment_grid import alignment_grid_lines
from app.pdf2excel.analyzer import extract_drawings, extract_spans, text_rows
from app.pdf2excel.detector import table_models
from app.pdf2excel.raster_grid import raster_grid_lines
from app.storage import TemporaryWorkspace


@dataclass(frozen=True)
class CropTransform:
    pixel_origin: tuple[int, int]
    scale: float
    source_to_export: p.Matrix

    @property
    def pixels_to_source(self):
        x, y = self.pixel_origin
        return p.Matrix(1 / self.scale, 0, 0, 1 / self.scale, x / self.scale, y / self.scale) * ~self.source_to_export

    def export_box(self, box):
        # The canonical source space is the unrotated visible CropBox in points.
        # PyMuPDF crops retain a rounded pixel origin in the export orientation.
        return p.Rect(box) * self.pixels_to_source * self.source_to_export


def _fraction(box, area):
    return (box & area).get_area() / max(.01, box.get_area())


def _overlap(box, other):
    return _fraction(box, other) >= .65 or _fraction(other, box) >= .65


def _merge_boxes(boxes):
    regions = []
    for box in boxes:
        previous = regions
        regions = []
        for other in previous:
            if box.intersects(other):
                box |= other
            else:
                regions.append(other)
        while any(box.intersects(other) for other in regions):
            for other in regions[:]:
                if box.intersects(other):
                    box |= other
                    regions.remove(other)
        regions.append(box)
    return regions


def _image_boxes(page):
    bounds = page.rect
    boxes = [p.Rect(info['bbox']) & bounds for info in page.get_image_info()]
    return _merge_boxes([box for box in boxes if box.width >= 24 and box.height >= 12])


def _text_ink(image, scale):
    # Drop long straight strokes before checking coverage by an existing text layer.
    ink = ImageChops.subtract(image.filter(ImageFilter.MaxFilter(5)), image).point(
        lambda value: 1 if value >= 27 else 0)
    width, height = image.size
    data = ink.tobytes()
    draw = ImageDraw.Draw(ink)
    rule = re.compile(rb'\x01{%d,}' % max(20, round(26 * scale)))
    for y in range(height):
        for match in rule.finditer(data, y * width, (y + 1) * width):
            draw.rectangle((match.start() - y * width, y - 1, match.end() - y * width - 1, y + 1), fill=0)
    for x in range(width):
        for match in rule.finditer(data[x::width]):
            draw.rectangle((x - 1, match.start(), x + 1, match.end() - 1), fill=0)
    return ink


def _uncovered_boxes(page, areas, existing, *, vertical=False):
    scale = min(1.5, 1500 / max(page.rect.width, page.rect.height))
    pix = page.get_pixmap(matrix=p.Matrix(scale, scale), colorspace=p.csGRAY, alpha=False, annots=False)
    transform = p.Matrix(scale, 0, 0, scale, -pix.x, -pix.y)
    ink = _text_ink(Image.frombytes('L', (pix.width, pix.height), pix.samples), scale)
    draw = ImageDraw.Draw(ink)
    for field in existing:
        bounds = (field['bbox'] + (-1.2, -1.2, 1.2, 1.2)) * transform
        draw.rectangle(tuple(bounds), fill=0)
    crops = []
    for area in areas:
        bounds = (area * transform).irect & p.IRect(0, 0, pix.width, pix.height)
        local = ink.crop(tuple(bounds))
        missing = p.Rect()
        for region in _regions(local.tobytes(), local.width, local.height, cell=3):
            tight = local.crop(region).getbbox()
            if not tight:
                continue
            box = p.Rect(tight) + (region[0], region[1], region[0], region[1])
            # Isolated punctuation, rule fragments and large filled graphics do
            # not by themselves justify starting the recognition runtime.
            width, height = (box.height, box.width) if vertical else (box.width, box.height)
            if 7 * scale <= width and 4 * scale <= height <= 55 * scale and width >= height * .5:
                missing |= box
        if not missing.is_empty:
            missing += (bounds.x0, bounds.y0, bounds.x0, bounds.y0)
            crops.append(((missing * ~transform) + (-5, -5, 5, 5)) & area)
    return _merge_boxes(crops)


def _recognition_image(page, area, existing):
    scale = export_image_scale(area.width, area.height, 200 / 72)
    pix = page.get_pixmap(matrix=p.Matrix(scale, scale), clip=area, colorspace=p.csRGB, alpha=False, annots=False)
    image = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
    to_pixels = p.Matrix(scale, 0, 0, scale, -pix.x, -pix.y)
    draw = ImageDraw.Draw(image)
    for field in existing:
        box = (field['bbox'] + (-1, -1, 1, 1)) & area
        if box.is_empty:
            continue
        bounds = (box * to_pixels).irect & p.IRect(0, 0, pix.width, pix.height)
        corners = [(x, y) for x in (bounds.x0, bounds.x1 - 1) for y in (bounds.y0, bounds.y1 - 1)]
        colour = max((image.getpixel(point) for point in corners), key=sum)
        draw.rectangle((bounds.x0, bounds.y0, bounds.x1 - 1, bounds.y1 - 1), fill=colour)
    return image, pix, scale


def _horizontal_digits(selected):
    """Tall single digits are horizontal when surrounded by fields on the same row."""
    neighbours = [box for line, box in selected if line.confidence >= .9 and box.width >= box.height * 1.3
                  and len(line.text.strip()) >= 2]
    horizontal = set()
    for line, box in selected:
        if not re.fullmatch(r'[0-9]', line.text.strip()) or box.height < box.width * 1.5:
            continue
        center = (box.y0 + box.y1) * .5
        aligned = [other for other in neighbours if abs((other.y0 + other.y1) * .5 - center)
                   <= min(other.height, box.height) * .35 and (other.x1 <= box.x0 or other.x0 >= box.x1)]
        if len(aligned) >= 2:
            horizontal.add(line)
    return horizontal


def _find_scan_tables(page, scan_areas, raw):
    spans = extract_spans(page, raw=raw)
    drawn, fills = extract_drawings(page)
    vector = [((x0, y0), (x1, y1)) for line in drawn for x0, y0, x1, y1 in (line['bbox'],)
              if min(abs(x1 - x0), abs(y1 - y0)) <= 1.5]
    incomplete = []
    horizontal = []
    raster = raster_grid_lines(page, incomplete=incomplete, include_inline=True, horizontal_support=horizontal)
    aligned, bands = alignment_grid_lines(page, spans, scan_columns=True, horizontal_rules=horizontal)
    tables = []
    for strategy, lines, measured, cell_fills in (
            ('lines_strict', vector, drawn, fills),
            ('raster_grid', raster, [{'bbox': (*start, *end), 'width': .6, 'color': '#606060'}
                                    for start, end in raster], fills),
            ('alignment_grid', aligned, [], [*fills, *bands])):
        if not lines:
            continue
        found = page.find_tables(use_layout=False, paths=[], add_lines=lines,
                                 vertical_strategy='lines_strict', horizontal_strategy='lines_strict')
        candidates = []
        for candidate in found.tables:
            if candidate.row_count < 2 or candidate.col_count < 2:
                continue
            box = p.Rect(candidate.bbox)
            if strategy != 'lines_strict' and not any(_fraction(box, area) >= .9 for area in scan_areas):
                continue
            if any((box & p.Rect(other.bbox)).get_area() > 0 for other in tables):
                continue
            candidates.append(candidate)
        tables.extend(table_models(page.number + 1, candidates, strategy, spans, measured, cell_fills))
    uncertain = [p.Rect(box) for box in incomplete
                 if not any(_fraction(p.Rect(box), p.Rect(table.bbox) + (-3, -3, 3, 3)) >= .9 for table in tables)]
    return tables, raster, uncertain


def _compact(text):
    return ''.join(char for char in text if not char.isspace() and char != '\u00ad')


def _owned_table(raw, table, fields):
    """Return cell runs only when full fields and re-extracted glyphs agree per cell."""
    slots = [(row, col) for cell in table.cells
             for row in range(cell.row, cell.row + cell.row_span)
             for col in range(cell.col, cell.col + cell.col_span)]
    if set(slots) != {(row, col) for row in range(table.row_count) for col in range(table.col_count)}:
        return None
    if len(slots) != len(set(slots)) or table_has_spatial_fields(raw, table):
        return None
    if table.detection_strategy == 'alignment_grid' and not table_has_column_gutters(raw, table, require_gutters=True):
        return None
    assignments = defaultdict(list)
    bounds = p.Rect(table.bbox)
    for field in fields:
        box = field['bbox']
        if _fraction(box, bounds) < .15:
            continue
        owners = [cell for cell in table.cells if _fraction(box, p.Rect(cell.bbox)) >= .82]
        if len(owners) != 1 or field['confidence'] < .65:
            return None
        cell = owners[0]
        assignments[cell.row, cell.col].append(dict(field, bbox=tuple(box), size=box.height))
    cell_runs = table_text_runs(raw, table, include_hidden=True)
    if not assignments:
        return None
    for cell in table.cells:
        key = cell.row, cell.col
        source = _compact(''.join(field['text'] for row in text_rows(assignments[key]) for field in row))
        runs = _compact(''.join(run['text'] for run in cell_runs.get(key, ())))
        if source != runs or source != _compact(cell.text):
            return None
    return cell_runs


def _without_areas(raw, areas):
    if not areas:
        return raw
    blocks = []
    for block in raw['blocks']:
        lines = []
        for line in block.get('lines', ()):
            spans = []
            for span in line['spans']:
                chars = [char for char in span['chars'] if not any(
                    area.contains((p.Rect(char['bbox']).tl + p.Rect(char['bbox']).br) / 2) for area in areas)]
                if chars:
                    spans.append(dict(span, chars=chars))
            if spans:
                lines.append(dict(line, spans=spans))
        if lines:
            blocks.append(dict(block, lines=lines))
    return dict(raw, blocks=blocks)


class ScanWordEnhancer:
    def __init__(self, resources, runtime_dir, progress, cancel):
        self.resources = resources
        self.runtime_dir = runtime_dir
        self.progress = progress
        self.cancel = cancel
        self.engine = None

    def report(self, message, page):
        check_cancel(self.cancel)
        if self.progress:
            self.progress(message(p0=page.number + 1, p1=page.parent.page_count))

    def _ensure_engine(self):
        check_cancel(self.cancel)
        if self.engine is None:
            if self.progress:
                self.progress(tr('正在加载离线识别组件'))
            try:
                root, _ = validate_runtime(self.runtime_dir, cancel=self.cancel)
                self.engine = self.resources.enter_context(
                    acquire_engine(self.runtime_dir, lambda: root, self.cancel, engine_cls=OCREngine))
            except (OCRError, OSError) as exc:
                raise OCRError(tr('离线识别组件不可用。请点击“安装 OCR 包…”导入本地安装包。')) from exc
            scratch = Path(self.resources.enter_context(TemporaryWorkspace('wordscan')))
            self.image_path = scratch / ('region.zxraw' if getattr(self.engine, 'supports_raw', False) else 'region.png')

    def _recognize(self, page, area, existing, source_to_export):
        self._ensure_engine()
        image, pix, scale = _recognition_image(page, area, existing)
        transform = CropTransform((pix.x, pix.y), scale, source_to_export)
        if getattr(self.engine, 'supports_raw', False):
            rgb = image if image.mode == 'RGB' else image.convert('RGB')
            write_raw_image(self.image_path, rgb.width, rgb.height, 3, rgb.tobytes())
        else:
            image.save(self.image_path)
        try:
            lines = self.engine.recognize(self.image_path, page.number, word_boxes=False, stabilize_numeric=True)
        except OCRError as exc:
            raise OCRError(tr('原 PDF 第 {p0} 页识别失败，请检查识别组件与扫描件。未保存 Word。', p0=page.number + 1)) from exc
        finally:
            self.image_path.unlink(missing_ok=True)
        selected = []
        for line in lines:
            if not line.text.strip():
                continue
            if len(line.bbox) != 4 or not all(math.isfinite(value) for value in line.bbox):
                raise OCRError(tr('离线识别返回了无效的位置，未保存 Word。'))
            box = transform.export_box(line.bbox)
            if box.is_empty or _fraction(box, area) < .8 or any(_overlap(box, field['bbox']) for field in existing):
                continue
            if any(_overlap(box, other) and _compact(line.text) == _compact(previous.text)
                   for previous, other in selected):
                continue
            selected.append((line, box))
        check_cancel(self.cancel)
        written = add_text_layer(page, [line for line, _ in selected], pix, 72 * scale, protect_existing=False,
                                 horizontal_lines=_horizontal_digits(selected))
        if len(written) != len(selected):
            raise OCRError(tr('离线识别返回了无效的位置，未保存 Word。'))
        return [dict(text=text, bbox=box, confidence=line.confidence) for (line, _), (text, box) in zip(selected, written)]

    def layout(self, page):
        check_cancel(self.cancel)
        source_to_export = prepare_export_page(page)
        areas = _image_boxes(page)
        if not areas:
            items, warnings = page_layout(page, include_images=True, preserve_positions=True, spatial=True)
            return items, warnings, None
        self.report(lambda **values: tr('正在检查图片文字 · 第 {p0}/{p1} 页', **values), page)
        existing = [dict(text=word[4], bbox=p.Rect(word[:4]), confidence=1) for word in page.get_text('words')]
        crops = _uncovered_boxes(page, areas, existing)
        # Turn only a scan without a text layer. A mixed page's native text
        # already determines its reading direction and the image coordinates.
        if (not existing and has_large_image_area(page)
                and (crops or _uncovered_boxes(page, areas, existing, vertical=True))):
            from app.ocr.service import _auto_orient_page
            self._ensure_engine()
            if _auto_orient_page(page, self.engine, self.image_path.parent, self.cancel):
                source_to_export *= prepare_export_page(page)
                areas = _image_boxes(page)
                crops = _uncovered_boxes(page, areas, existing)
        if (not crops and not page_has_ocr_text(page)
                and not any(_fraction(page.rect, area) >= .65 for area in areas)):
            items, warnings = page_layout(page, include_images=True, preserve_positions=True, spatial=True)
            return items, warnings, None
        warnings, unrecognized = [], []
        fields = existing[:]
        for crop in crops:
            self.report(lambda **values: tr('正在补识别图片文字 · 第 {p0}/{p1} 页', **values), page)
            result = self._recognize(page, crop, fields, source_to_export)
            if not result:
                warnings.append(tr('原 PDF 第 {p0} 页有图片文字待核对，已保留原样。', p0=page.number + 1))
            unrecognized.extend(field['bbox'] for field in result if field['confidence'] < .65)
            fields.extend(result)
        self.report(lambda **values: tr('正在核对表格行列 · 第 {p0}/{p1} 页', **values), page)
        raw = page.get_text('rawdict', flags=p.TEXTFLAGS_RAWDICT & ~p.TEXT_PRESERVE_IMAGES)
        tables, grid_rules, uncertain = _find_scan_tables(page, areas, raw)
        confirmed, runs = [], {}
        for table in tables:
            check_cancel(self.cancel)
            box = p.Rect(table.bbox)
            owned = _owned_table(raw, table, fields)
            if owned is None or any(box.intersects(other) for other in uncertain):
                uncertain.append(box)
            else:
                confirmed.append(table)
                runs[table.bbox] = owned
        confirmed = [table for table in confirmed if not any(p.Rect(table.bbox).intersects(area) for area in uncertain)]
        filtered = _without_areas(raw, [*uncertain, *unrecognized])
        layout = layout_from_raw(filtered, confirmed, positioned_areas=[page.rect], rejoin_ocr=True,
                                 positioned_scan=True)
        for item in layout:
            if item['kind'] == 'table':
                item['cell_runs'] = runs[item['bbox']]
        figures = restore_scan(page, layout, warnings, grid_rules=grid_rules, retained_tables=uncertain)
        if uncertain:
            warnings.append(tr('原 PDF 第 {p0} 页有表格的行列、文字归属或印章待核对，已保留该处原图。',
                               p0=page.number + 1))
        if unrecognized:
            warnings.append(tr('原 PDF 第 {p0} 页有图片文字待核对，已保留原样。', p0=page.number + 1))
        picture_text = [p.Rect(item['bbox']) for item in layout if item.get('image_text')]
        raw = _without_areas(raw, [*uncertain, *unrecognized, *picture_text])
        return order_figures(_paragraphs(layout, positioned_scan=True), figures), warnings, raw
