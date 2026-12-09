"""区域摘录：按临时选区、矩形批注或页边距导出矢量 PDF。

参考语义（aardio 版 PDF 矩形注释裁剪工具）：
- 读取页面的「矩形批注」(Square) 作为裁剪标记；隐藏的批注跳过；
- 每个标记矩形对应一个输出区域，矢量保留、不转图片；
- 排版两种：独立分页（一区域一页）/ 拼版排版（A4 流式排列，便于打印）；
- 扩展模式：同一页的批注合并为一个区域；
- 页边距来源：不用批注，直接按 36 磅内缩裁剪整页；
- 输出只包含页面内容与批注外观（标记本身除外），默认另存。
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from functools import cache
import math
import os
from pathlib import Path
from typing import NamedTuple

import pymupdf as p

from app.i18n import tr
from app.output import cancellable_lock, check_cancel, commit_file, output_mkstemp, require_writable_directory
from app.pdfedits import iter_annotations
from app.pdfmarks import is_watermark
from app.workspace import parse_page_range

MARGIN = 36.0
FLOW_PAGE = (595.276, 841.89)
FLOW_GAP = 12.0


class AnnotationCropError(ValueError):
    """批注裁剪的输入问题，直接展示给用户。"""


def needs_output_protection(store, pages):
    for ref in pages:
        source = store._source(ref.source_id)
        if source.safety.encrypted or source.needs_encryption_choice:
            return True
    return False


def crop_overwrite_reason(store, pages, path):
    if not path or Path(path).suffix.lower() != '.pdf' or store.is_temporary_source(path):
        return tr('当前文档没有可覆盖的 PDF 文件，请另存副本。')
    target = Path(path).resolve()
    owner = next((source for source in reversed(store._sources.values()) if Path(source.path).resolve() == target), None)
    if owner is None:
        return tr('当前文档没有可覆盖的 PDF 文件，请另存副本。')
    if store.has_external_change(path):
        return tr('磁盘上的文件已改变，请另存副本。')
    sources = {store._source(ref.source_id) for ref in pages}
    sources.add(owner)
    if any(source.safety.encrypted or source.needs_encryption_choice for source in sources):
        return tr('加密来源需要重新选择输出保护，请另存副本。')
    copy_only = tr('当前文档含有受保护的内容或只能另存的修改，请另存副本。')
    for source in sources:
        safety = source.safety
        if safety.signature != 'none' or safety.read_only_reason or source.requires_copy:
            return copy_only
        # The overwrite confirmation explicitly covers loss of accessibility tags.
        structures = set(safety.special_structures).union(source.lost_structures)
        if not structures.issubset({'无障碍标签结构'}):
            return copy_only
    if any(edit.kind in ('page_geometry', 'seam_stamp', 'seam_remove', 'color_cleanup')
           for ref in pages for edit in ref.edits):
        return copy_only
    return ''


def is_marker(page, annot):
    hidden = p.PDF_ANNOT_IS_HIDDEN | p.PDF_ANNOT_IS_INVISIBLE | p.PDF_ANNOT_IS_NO_VIEW
    return (annot.type[0] == p.PDF_ANNOT_SQUARE and not annot.flags & hidden
            and not is_watermark(page, annot))


def collect_markers(page):
    """页面上的矩形批注标记，返回未旋转坐标系的 Rect 列表。"""
    markers = []
    for annot in iter_annotations(page):
        if not is_marker(page, annot):
            continue
        rect = p.Rect(annot.rect)
        if rect.is_empty or rect.width <= 0 or rect.height <= 0:
            continue
        markers.append(rect)
    return markers


def visible_matrix(page, ref):
    """未旋转批注坐标 → 用户可见坐标（含页面 /Rotate 与工作区旋转）。"""
    extra = p.Matrix(1, 1).prerotate(ref.rotation)
    rotated = page.rect * extra
    extra *= p.Matrix(1, 0, 0, 1, -rotated.x0, -rotated.y0)
    return page.rotation_matrix * extra


def layout_flow(regions):
    """拼版排版：区域流式排到 A4 上，返回 [(页宽, 页高, [放置项])]。

    放置项 = (区域序号, 目标 Rect)。小区域原样大小，大区域缩小到可用范围。
    注意 PyMuPDF 页面坐标是左上原点、y 向下：从页顶向下逐行排列。
    """
    page_w, page_h = FLOW_PAGE
    margin, gap = MARGIN, FLOW_GAP
    avail_w, avail_h = page_w - 2 * margin, page_h - 2 * margin
    pages = []
    current = []
    cursor_x, cursor_y = margin, margin
    row_height = 0.0
    for index, region in enumerate(regions):
        width, height = region.width, region.height
        scale = min(1.0, avail_w / width, avail_h / height)
        item_w, item_h = width * scale, height * scale
        if cursor_x + item_w > page_w - margin + .01 and cursor_x > margin:
            cursor_x = margin
            cursor_y += row_height + gap
            row_height = 0.0
        if current and cursor_y + item_h > page_h - margin + .01:
            pages.append((page_w, page_h, current))
            current = []
            cursor_x, cursor_y = margin, margin
            row_height = 0.0
        target = p.Rect(cursor_x, cursor_y, cursor_x + item_w, cursor_y + item_h)
        current.append((index, target))
        cursor_x += item_w + gap
        row_height = max(row_height, item_h)
    if current or not pages:
        pages.append((page_w, page_h, current))
    return pages


def layout_per_region(regions):
    """独立分页：一区域一页，页面尺寸 = 区域尺寸。"""
    return [(region.width, region.height, [(index, p.Rect(0, 0, region.width, region.height))])
            for index, region in enumerate(regions)]


def crop_regions(store, ref, row, source, manual_regions=(), cancel=None):
    bounds = p.Rect(0, 0, *store.page_size(ref))
    if source == 'annot':
        with store._render_page(ref, cancel) as page:
            matrix = visible_matrix(page, ref)
            markers = [area * matrix for area in collect_markers(page)]
    elif source == 'margin':
        markers = [bounds + (MARGIN, MARGIN, -MARGIN, -MARGIN)]
    else:
        markers = manual_regions
    regions = []
    for marker in markers:
        area = p.Rect(marker)
        if not all(math.isfinite(value) for value in area):
            raise AnnotationCropError(f'第 {row + 1} 页的选区坐标无效。')
        area &= bounds
        if area.width >= 1 and area.height >= 1:
            regions.append(area)
    return regions


class CropPlacement(NamedTuple):
    row: int
    number: int
    clip: tuple
    target: tuple

    def at_position(self, position, paper_width, paper_height):
        try:
            x, y = map(float, position)
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError
        except (TypeError, ValueError, OverflowError) as exc:
            raise AnnotationCropError('摘录区域的位置无效。') from exc
        left, top, right, bottom = self.target
        width, height = right - left, bottom - top
        x = max(0.0, min(x, paper_width - width))
        y = max(0.0, min(y, paper_height - height))
        return self._replace(target=(x, y, x + width, y + height))


class CropSheet(NamedTuple):
    width: float
    height: float
    placements: tuple[CropPlacement, ...]
    remove_markers: bool

    def with_positions(self, positions):
        if not positions:
            return self
        placements = []
        for item in self.placements:
            key = (item.row, item.number)
            if key in positions:
                item = item.at_position(positions[key], self.width, self.height)
            placements.append(item)
        return self._replace(placements=tuple(placements))


def crop_sheets(regions_by_row, layout, expand, source):
    origins, regions = [], []
    for row, areas in regions_by_row:
        areas = [p.Rect(area) for area in areas]
        if expand and areas:
            merged = areas[0]
            for area in areas[1:]:
                merged |= area
            areas = [merged]
        for number, area in enumerate(areas):
            origins.append((row, number))
            regions.append(area)
    if not regions:
        return []
    layouts = layout_flow(regions) if layout == 'flow' else layout_per_region(regions)
    sheets = []
    for width, height, positions in layouts:
        placements = tuple(CropPlacement(*origins[index], tuple(regions[index]), tuple(target))
                           for index, target in positions)
        sheets.append(CropSheet(width, height, placements, source == 'annot'))
    return sheets


@contextmanager
def _crop_sources(store, pages, remove_markers, cancel):
    with ExitStack() as stack:
        @cache
        def load(row):
            ref = pages[row]
            normalized = stack.enter_context(p.open())
            with p.open() as copy:
                with store._render_page(ref, cancel) as page:
                    copy.insert_pdf(page.parent, from_page=page.number, to_page=page.number,
                                    links=False, annots=True, widgets=True)
                    rotation = (page.rotation + ref.rotation) % 360
                copied = copy[0]
                if remove_markers:
                    for marker in [item for item in iter_annotations(copied) if is_marker(copied, item)]:
                        copied.delete_annot(marker)
                copied.set_rotation(rotation)
                copy.bake(annots=True, widgets=True)
                bounds = copy[0].rect
                copy[0].set_rotation(0)
                visible = normalized.new_page(width=bounds.width, height=bounds.height)
                if copy[0].get_contents():
                    visible.show_pdf_page(visible.rect, copy, 0, rotate=-rotation)
            return normalized
        yield load


def _append_crop_sheet(output, sheet, load_source, cancel):
    target = output.new_page(width=sheet.width, height=sheet.height)
    for placement in sheet.placements:
        check_cancel(cancel)
        document = load_source(placement.row)
        if document[0].get_contents():
            target.show_pdf_page(p.Rect(placement.target), document, 0, clip=p.Rect(placement.clip))
    return target


def render_crop_sheet(store, pages, sheet, width, cancel=None, *, transparent=False):
    """Render just this output page in memory, using the same clipped PDF content as saving."""
    from app.pdfio import _to_qimage
    with cancellable_lock(store._native_lock, cancel), p.open() as output, _crop_sources(
            store, pages, sheet.remove_markers, cancel) as load:
        page = _append_crop_sheet(output, sheet, load, cancel)
        check_cancel(cancel)
        scale = min(max(1, width) / sheet.width, 2400 / max(sheet.width, sheet.height))
        pix = page.get_pixmap(matrix=p.Matrix(scale, scale), colorspace=p.csRGB, alpha=transparent)
        if transparent:
            from PyQt6.QtGui import QImage
            return QImage(pix.samples_mv, pix.width, pix.height, pix.stride,
                          QImage.Format.Format_RGBA8888_Premultiplied).copy()
        return _to_qimage(pix)


def export_annotation_crop(store, pages, options, dest, progress=None, cancel=None, *, overwrite_path=None):
    """执行批注裁剪导出。

    options: dict(source='regions'|'annot'|'margin', layout='flow'|'per', expand=bool,
                  range='1-3,5', regions={页面序号: [可见页面坐标 Rect]},
                  positions={(页面序号, 区域序号): (A4 左上角起算的 x, y 坐标，单位为磅)})
    仅在确认覆盖后传入当前文档的路径；覆盖成功时额外返回可用于更新标签的 pages。
    """
    pages = tuple(pages)
    total_pages = len(pages)
    if not total_pages:
        raise AnnotationCropError("没有打开的页面。")
    source = options.get("source", "annot")
    layout = options.get("layout", "flow")
    expand = bool(options.get("expand"))
    if source not in ("regions", "annot", "margin"):
        raise AnnotationCropError("未知的裁剪来源。")
    if layout not in ("flow", "per"):
        raise AnnotationCropError("未知的排版方式。")

    text = (options.get("range") or "").strip()
    if text:
        indices = parse_page_range(text, total_pages)
    else:
        indices = list(range(total_pages))
    if not indices:
        raise AnnotationCropError("页码范围没有匹配到任何页面。")
    if source == 'regions':
        indices = [index for index in indices if options.get('regions', {}).get(index)]
        if not indices:
            raise AnnotationCropError('请先在需要的页面上画出摘录区域。')
    dest = Path(dest).resolve()
    if dest.suffix.lower() != '.pdf' or not dest.parent.is_dir():
        raise AnnotationCropError('请选择已有文件夹中的 PDF 输出位置。')
    if overwrite_path is not None:
        if Path(overwrite_path).resolve() != dest:
            raise AnnotationCropError(tr('覆盖目标已改变，请重新选择。'))
        reason = crop_overwrite_reason(store, pages, overwrite_path)
        if reason:
            raise AnnotationCropError(reason)
    elif store.is_source_destination(str(dest)):
        raise AnnotationCropError('区域摘录不能覆盖已打开的原文件，请另存新文件。')
    expected = store._check_destination(str(dest))
    require_writable_directory(dest.parent, cancel=cancel)
    if overwrite_path is not None and expected is None:
        raise AnnotationCropError(tr('磁盘上的文件已改变，请另存副本。'))
    chosen = [pages[index] for index in indices]
    for ref in chosen:
        while not store.prepare_safety_step(ref):
            check_cancel(cancel)
    store.require_operation(chosen, "copy")
    encryption = options.get('encryption')
    if overwrite_path is not None and encryption is not None:
        raise AnnotationCropError('更改输出保护时请另存副本。')
    if (needs_output_protection(store, chosen)
            and encryption is None and not options.get('unencrypted_confirmed')):
        raise AnnotationCropError('来源文档有密码保护，请先选择新 PDF 的输出保护方式。')

    def report(current, message):
        if progress is not None:
            progress(current, 100, message)
        check_cancel(cancel)

    regions_by_row = []
    for position, row in enumerate(indices):
        report(round(45 * position / len(indices)), f"正在读取第 {row + 1} 页…")
        areas = crop_regions(store, pages[row], row, source, options.get('regions', {}).get(row, ()), cancel)
        regions_by_row.append((row, areas))
    report(50, "正在排版区域…")
    sheets = crop_sheets(regions_by_row, layout, expand, source)
    if layout == 'flow' and options.get('positions'):
        sheets = [sheet.with_positions(options['positions']) for sheet in sheets]
    if not sheets:
        raise AnnotationCropError("没有找到可摘录的区域。请在预览里画框，或选择已有矩形批注、页边距来源。")
    count = sum(len(sheet.placements) for sheet in sheets)
    report(50, "正在生成 PDF…")
    temporary = None
    try:
        with cancellable_lock(store._native_lock, cancel), p.open() as result, _crop_sources(
                store, pages, source == 'annot', cancel) as load:
            completed = 0
            for sheet in sheets:
                _append_crop_sheet(result, sheet, load, cancel)
                completed += len(sheet.placements)
                report(50 + round(40 * completed / count), f'已排版 {completed} / {count} 个区域')
            report(95, '正在保存新 PDF…')
            fd, temporary = output_mkstemp(dest.parent, prefix='.zhixu-extract-', suffix='.pdf', cancel=cancel)
            os.close(fd)
            protection = dict(encryption=encryption.algorithm, user_pw=encryption.user_password,
                              owner_pw=encryption.owner_password, permissions=encryption.permissions) if encryption else {}
            result.save(temporary, garbage=4, deflate=True, **protection)
        summary = dict(regions=count, out_pages=len(sheets), path=str(dest))
        if overwrite_path is not None:
            summary['pages'] = store.commit_pdf_replacement(temporary, str(dest), expected, len(sheets), cancel=cancel)
        else:
            if store.is_source_destination(str(dest)):
                raise AnnotationCropError('输出位置已变成来源文件，请另存新文件。')
            commit_file(temporary, dest, expected, cancel=cancel)
        temporary = None
        if progress is not None:
            progress(100, 100, '区域摘录已完成')
        return summary
    finally:
        if temporary:
            Path(temporary).unlink(missing_ok=True)
