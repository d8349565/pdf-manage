from __future__ import annotations
from app.i18n import mark_text, tr
from app.themes import UI_FONT_FAMILIES, ensure_chevron_icons, scaled_font_pixels, set_theme_style, ui_color

from collections import OrderedDict
from bisect import bisect_left
import base64
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
import json
import math
import os
import sys

from PyQt6.QtCore import (
    QEvent, QMarginsF, QObject, QPointF, QRunnable, QRectF, QSignalBlocker, QSize, QSizeF,
    QThreadPool, QTimer, Qt, pyqtSignal, qInstallMessageHandler,
)
from PyQt6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QImage,
    QPageLayout,
    QPageSize,
    QPainter,
    QPen,
    QWheelEvent,
)
from PyQt6.QtPrintSupport import QPrinter, QPrinterInfo
from PyQt6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyledItemDelegate,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.icons import toolbar_icon
from app.pagetoolsui import ElidedComboBox, ClearSpinBox, ElidedButton
from app.pdfio import NeedPassword, PdfError, PdfStore
from app.output import OperationCancelled, check_cancel
from app.progress import OperationThread, run_operation
from app.runtime import preferences
from app.savesettings import save_preferences
from app import APP_NAME, winprint
from app.workspace import PageRef, Workspace, parse_page_range, preferred_scope

DUPLEX_MODES = {
    "none": QPrinter.DuplexMode.DuplexNone,
    "long_edge": QPrinter.DuplexMode.DuplexLongSide,
    "short_edge": QPrinter.DuplexMode.DuplexShortSide,
}

# 送印图像与打印机像素一一对应，避免先降低精度再放大，使细线发灰、断续。
# 精度更高的设备按整数倍降低，条带边界仍落在设备像素上。纯图片页提高精度没有收益。
MAX_PRINT_DPI = 720
MAX_IMAGE_PRINT_DPI = 360
# 缩印后仍能稳定印出的最小线宽（磅），约 0.064 毫米，且不少于一个像素。
MIN_PRINT_LINE_PT = 0.18
MAX_PREVIEW_PX = 1400
MAX_PREVIEW_PIXELS = 2_000_000
PREVIEW_CACHE_SIZE = 48
PREVIEW_CACHE_BYTES = 64 * 1024 * 1024
PRINT_SETTINGS_KEY = "printing/lastSettings"
MAX_SCALE_PERCENT = 400

BATCH_PRINT_STYLE = """
QWidget { background: transparent; }
QDialog#batchPrintDialog, QFrame#batchFiles, QFrame#sidebar, QWidget#sidebarInner,
QFrame#batchPreviewHeader, QFrame#batchPrintFooter { background: #FFFFFF; }
QFrame#batchFiles { border-right: 1px solid #D7E8E4; }
QFrame#batchPreviewHeader { border-bottom: 1px solid #D7E8E4; }
QFrame#batchPrintFooter { border-top: 1px solid #D7E8E4; }
QComboBox QAbstractItemView { background: #FFFFFF; border: 1px solid #C5D5D2; border-radius: 8px; padding: 4px 0px; }
QListWidget#batchPrintFiles { border: none; padding: 0; }
QListWidget#batchPrintFiles::item { border: none; padding: 0; margin: 0; }
QToolButton#previewBtn {
    background: transparent;
    border: 2px solid transparent;
    border-radius: 6px;
    min-width: 0;
    min-height: 0;
    padding: 0;
}
QToolButton#previewBtn:hover { background: #F0FDFA; border-color: transparent; }
QToolButton#previewBtn:pressed, QToolButton#previewBtn:checked { background: #CCFBF1; }
QToolButton#previewBtn:checked:hover { background: #CCFBF1; border-color: transparent; }
QToolButton#previewBtn:focus { border-color: #0F766E; }
QPushButton#batchListButton {
    background: transparent;
    border: 2px solid transparent;
    border-radius: 6px;
    color: #134E4A;
    min-width: 0;
    min-height: 20px;
    padding: 4px 8px;
}
QPushButton#batchListButton:hover { background: #F0FDFA; }
QPushButton#batchListButton:pressed { background: #CCFBF1; }
QPushButton#batchListButton:focus { border-color: #0F766E; }
QPushButton#batchListButton:disabled { color: #94A3B8; background: transparent; }
QFrame#batchPrintFooter QPushButton#secondaryBtn { border: 2px solid #D7E8E4; min-height: 18px; }
QFrame#batchPrintFooter QPushButton#primaryBtn { border: 2px solid transparent; min-height: 18px; }
QFrame#batchPrintFooter QPushButton#secondaryBtn:focus { border-color: #0F766E; }
QFrame#batchPrintFooter QPushButton#primaryBtn:focus { border-color: #1E293B; }
"""

FALLBACK_PAPERS = (
    QPageSize.PageSizeId.A4,
    QPageSize.PageSizeId.A3,
    QPageSize.PageSizeId.A5,
    QPageSize.PageSizeId.B5,
    QPageSize.PageSizeId.Letter,
    QPageSize.PageSizeId.Legal,
)

MARGIN_PRESETS = (
    (mark_text('无边距（充满可打印区）'), 0.0),
    (mark_text('窄边距 5 毫米'), 5.0),
    (mark_text('常规边距 10 毫米'), 10.0),
    (mark_text('宽边距 20 毫米'), 20.0),
)


@dataclass
class PrintOptions:
    printer_name: str = ""
    duplex: str = "none"  # "none" | "long_edge" | "short_edge"
    orientation: str = "auto"  # "auto" | "portrait" | "landscape"
    copies: int = 1
    page_indices: list[int] = field(default_factory=list)
    paper: QPageSize.PageSizeId | None = None  # None = 跟随打印机当前纸张
    margin_mm: float = 0.0
    pages_per_face: int = 1
    cell_order: str = "row"
    borders: bool = False
    reverse: bool = False
    color_mode: str = "color"  # "color" | "grayscale"
    booklet: bool = False
    booklet_binding: str = "left"  # "left" | "right"
    booklet_sides: str = "both"  # "both" | "front" | "back"
    two_page_layout: str = "horizontal"  # "horizontal" | "vertical"
    scale_mode: str = "fit"  # "fit" | "shrink" | "actual" | "custom"
    devmode_b64: str = ""  # Windows 打印机属性窗口返回的序列化 DEVMODE（含驱动私有段）
    scale_percent: int = 100
    manual_side: str = ""  # "both" for preview only, "front" or "back" for a single pass
    reverse_front: bool = False
    reverse_back: bool = False


@dataclass
class _BatchPrintFile:
    path: str
    pages: list[PageRef] = field(default_factory=list)
    issue: str = ""
    needs_password: bool = False
    submission: str = ""

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


@dataclass(frozen=True)
class SheetGeometry:
    """一张纸的真实尺寸与四边空白，单位毫米，已按方向摆好。"""

    width: float
    height: float
    left: float
    top: float
    right: float
    bottom: float

    @property
    def content_width(self) -> float:
        return max(self.width - self.left - self.right, 1.0)

    @property
    def content_height(self) -> float:
        return max(self.height - self.top - self.bottom, 1.0)

    @property
    def portrait(self) -> bool:
        return self.height >= self.width


@dataclass(frozen=True)
class Sheet:
    """一张物理纸：正面一页、背面一页（单面或末张可能没有背面）。"""

    front: int | None
    back: int | None
    front_portrait: bool
    back_portrait: bool
    front_pages: tuple[int | None, ...] = ()
    back_pages: tuple[int | None, ...] = ()

    @property
    def mixed(self) -> bool:
        return self.back is not None and self.front_portrait != self.back_portrait


def print_content_rect(outer: QRectF, page_size: tuple[float, float],
                       units_per_mm: float, scale_mode: str, scale_percent: int = 100) -> QRectF:
    """按 PDF 的物理尺寸计算内容区域；预览与打印只需提供各自的毫米比例。"""
    if scale_mode not in ("shrink", "fit", "actual", "custom"):
        raise ValueError("不支持的打印缩放方式。")
    width, height = (value * 25.4 / 72 * units_per_mm for value in page_size)
    if min(width, height, outer.width(), outer.height()) <= 0:
        return QRectF(outer)
    factor = min(outer.width() / width, outer.height() / height)
    if scale_mode == "shrink":
        factor = min(factor, 1.0)
    elif scale_mode == "actual":
        factor = 1.0
    elif scale_mode == "custom":
        if type(scale_percent) is not int or not 1 <= scale_percent <= MAX_SCALE_PERCENT:
            raise ValueError(tr('缩放比例应为 1% 到 {p0}%。', p0=MAX_SCALE_PERCENT))
        factor = scale_percent / 100
    width, height = width * factor, height * factor
    return QRectF(
        outer.x() + (outer.width() - width) / 2,
        outer.y() + (outer.height() - height) / 2,
        width,
        height,
    )


def page_is_portrait(ref: PageRef, orientation_opt: str, store: PdfStore) -> bool:
    if orientation_opt == "portrait":
        return True
    if orientation_opt == "landscape":
        return False
    try:
        wpt, hpt = store.page_size(ref)
    except Exception:
        wpt, hpt = 595.0, 842.0
    return hpt >= wpt


def build_sheets(
    pages: list[PageRef], options: PrintOptions, store: PdfStore
) -> list[Sheet]:
    """把要打的页序列排成物理纸张。双面时两页共用一张纸，正反各自保留朝向。"""
    valid = [i for i in options.page_indices if 0 <= i < len(pages)]
    if not valid:
        return []
    if (options.pages_per_face not in (1, 2, 4, 6, 9, 16)
            or options.cell_order not in ("row", "column")
            or options.two_page_layout not in ("horizontal", "vertical")):
        raise ValueError("不支持的多页排版设置。")
    if options.booklet:
        if options.booklet_binding not in ("left", "right") or options.booklet_sides not in ("both", "front", "back"):
            raise ValueError("不支持的小册子打印设置。")
        padded = [*valid, *([None] * (-len(valid) % 4))]
        portrait = options.orientation == "portrait"
        sheets = []
        for number in range(len(padded) // 4):
            front = (padded[-1 - 2 * number], padded[2 * number])
            back = (padded[2 * number + 1], padded[-2 - 2 * number])
            if options.booklet_binding == "right":
                front, back = front[::-1], back[::-1]
            sheets.append(Sheet(next((i for i in front if i is not None), None),
                                next((i for i in back if i is not None), None),
                                portrait, portrait, front, back))
        return sheets[::-1] if options.reverse else sheets
    if options.reverse and not options.manual_side:
        valid.reverse()
    if options.pages_per_face > 1:
        count = options.pages_per_face
        faces = [tuple(valid[i:i + count]) for i in range(0, len(valid), count)]
        portrait = (options.orientation == "portrait" if options.orientation != "auto"
                    else count not in (2, 6) or count == 2 and options.two_page_layout == "vertical")
        stride = 1 if options.duplex == "none" else 2
        sheets = []
        for i in range(0, len(faces), stride):
            front = faces[i]
            back = faces[i + 1] if stride == 2 and i + 1 < len(faces) else ()
            sheets.append(Sheet(front[0], back[0] if back else None, portrait, portrait, front, back))
        return sheets

    def orient(index: int) -> bool:
        return page_is_portrait(pages[index], options.orientation, store)

    if options.duplex == "none":
        return [Sheet(i, None, orient(i), orient(i)) for i in valid]
    sheets: list[Sheet] = []
    for start in range(0, len(valid), 2):
        front = valid[start]
        back = valid[start + 1] if start + 1 < len(valid) else None
        front_p = orient(front)
        back_p = orient(back) if back is not None else front_p
        sheets.append(Sheet(front, back, front_p, back_p))
    return sheets


def face_pages(sheet, back=False):
    indices = sheet.back_pages if back else sheet.front_pages
    index = sheet.back if back else sheet.front
    return indices or (() if index is None else (index,))


def face_cells(outer, indices, options):
    """The same grid and ordering drive preview and printer output."""
    columns, rows = {1: (1, 1), 2: (2, 1), 4: (2, 2), 6: (3, 2),
                     9: (3, 3), 16: (4, 4)}[2 if options.booklet else options.pages_per_face]
    if not options.booklet and options.pages_per_face == 2 and options.two_page_layout == "vertical":
        columns, rows = 1, 2
    width, height = outer.width() / columns, outer.height() / rows
    gap = min(width, height) * .02 if options.booklet or options.pages_per_face > 1 else 0
    for position, index in enumerate(indices):
        if index is None:
            continue
        row, column = (divmod(position, columns) if options.cell_order == "row"
                       else (position % rows, position // rows))
        yield index, QRectF(outer.x() + column * width + gap / 2,
                           outer.y() + row * height + gap / 2, width - gap, height - gap)


def binding_flip_axis(duplex: str, portrait: bool) -> str:
    """装订边决定纸该往哪边翻：'lr' 左右翻（像翻书），'ud' 上下翻（像翻日历）。

    沿长边装订时轴线在长边上：纵向纸的长边是左右两侧，所以左右翻；横向纸反之。
    """
    if duplex not in ("long_edge", "short_edge"):
        return ""
    return "lr" if (duplex == "long_edge") == portrait else "ud"


def back_is_upside_down(duplex: str, portrait: bool, view_flip: str) -> bool:
    """按 view_flip 的方式翻过来看，背面内容是不是倒着的。"""
    axis = binding_flip_axis(duplex, portrait)
    return bool(axis) and axis != view_flip


def front_binding_edge(duplex: str, portrait: bool) -> str:
    axis = binding_flip_axis(duplex, portrait)
    if not axis:
        return ""
    return "left" if axis == "lr" else "top"


def back_binding_edge(duplex: str, portrait: bool, view_flip: str) -> str:
    """纸翻过来之后，装订边看上去落在背面的哪一边。"""
    edge = front_binding_edge(duplex, portrait)
    if not edge:
        return ""
    if view_flip == "lr":
        return {"left": "right", "right": "left"}.get(edge, edge)
    return {"top": "bottom", "bottom": "top"}.get(edge, edge)


def apply_sheet_layout(
    printer: QPrinter, options: PrintOptions, portrait: bool
) -> SheetGeometry:
    """把纸张、方向、边距写进打印机，并读回真正生效的尺寸（边距会被硬件下限顶上去）。"""
    printer.setFullPage(False)
    # 优先使用 QPrinter 原生配置方法分别设置纸张、朝向与边距。
    # 避免通过整包 printer.setPageLayout(layout) 时因 Windows 物理驱动的边距/单位精度校验
    # 导致 setPageLayout 返回 False，从而使整包设置（包括方向）被驱动丢弃并回滚为默认纵向。
    if options.paper is not None:
        printer.setPageSize(QPageSize(options.paper))

    target_orient = (
        QPageLayout.Orientation.Portrait if portrait else QPageLayout.Orientation.Landscape
    )
    printer.setPageOrientation(target_orient)

    margin = max(float(options.margin_mm), 0.0)
    printer.setPageMargins(
        QMarginsF(margin, margin, margin, margin), QPageLayout.Unit.Millimeter
    )

    final = printer.pageLayout()
    full = final.fullRect(QPageLayout.Unit.Millimeter)
    margins = final.margins(QPageLayout.Unit.Millimeter)

    width = full.width()
    height = full.height()
    left = margins.left()
    top = margins.top()
    right = margins.right()
    bottom = margins.bottom()

    # 驱动防御兜底：部分物理打印机驱动或老旧虚拟驱动，在 Win32 DEVMODE 下可能固定
    # 报告物理纵向纸张尺寸（或未转置 fullRect），导致横向尺寸计算异常。
    # 此处依据所请求的朝向强制校准尺寸与边距方向，确保任何驱动下版面均绝对正确。
    if portrait and width > height:
        width, height = height, width
        left, top, right, bottom = top, right, bottom, left
    elif not portrait and height > width:
        width, height = height, width
        left, top, right, bottom = top, right, bottom, left

    return SheetGeometry(
        width,
        height,
        left,
        top,
        right,
        bottom,
    )


def _render_print_image(store: PdfStore, ref: PageRef, width: int, color_mode: str) -> QImage:
    image = store.render_qimage(ref, width, for_print=True)
    return image.convertToFormat(QImage.Format.Format_Grayscale8) if color_mode == "grayscale" else image


def print_tiles(store: PdfStore, ref: PageRef, page_number: int, target: QRectF, cell: QRectF,
                dpi: float, color_mode: str, cancel_check=None):
    """产出 (图像, 设备位置, 裁切范围)。只渲染落在 cell 内的部分，Qt 与 Windows GDI 共用。"""
    x, y = round(target.x()), round(target.y())
    width, height = max(1, round(target.width())), max(1, round(target.height()))
    visible = cell.intersected(QRectF(x, y, width, height))
    if visible.isEmpty():
        return
    try:
        source = store.print_source(ref, cancel_check)
        step = max(1, math.ceil(dpi / (MAX_IMAGE_PRINT_DPI if source[-1] else MAX_PRINT_DPI) - .01))
        region = (math.floor((visible.left() - x) / step), math.floor((visible.top() - y) / step),
                  math.ceil((visible.right() - x) / step), math.ceil((visible.bottom() - y) / step))
        minimum = max(1.0, MIN_PRINT_LINE_PT / 72 * dpi / step)
        # 放大送印时驱动会插值，条带须多带两行邻近像素，绘制时再裁去。
        bands = store.render_print_bands(source, (width / step, height / step), region, minimum,
                                         2 if step > 1 else 0, cancel_check)
        for image, left, top, start, end in bands:
            # 灰度内容只送一个通道，抵消提高精度后增加的打印数据。
            if color_mode == "grayscale" or image.allGray():
                image = image.convertToFormat(QImage.Format.Format_Grayscale8)
            area = QRectF(x + left * step, y + top * step, image.width() * step, image.height() * step)
            band = QRectF(area.x(), y + start * step, area.width(), (end - start) * step)
            yield image, area, band.intersected(cell)
    except (OperationCancelled, GeneratorExit):
        raise
    except Exception as exc:
        raise PdfError(f"工作区第 {page_number} 页渲染失败：{exc}") from exc


def _paper_win_spec(paper: QPageSize.PageSizeId | None) -> tuple[int | None, tuple[float, float] | None]:
    if paper is None:
        return None, None
    size = QPageSize(paper)
    win_id = size.windowsId()
    if win_id > 0:
        return win_id, None
    mm = size.size(QPageSize.Unit.Millimeter)
    if mm.width() > 0 and mm.height() > 0:
        return 0, (mm.width(), mm.height())
    return None, None


def _paper_from_mm(width: float | None, height: float | None) -> QPageSize.PageSizeId:
    if not (width and height):
        return QPageSize.PageSizeId.Custom
    return QPageSize.id(QSizeF(width, height), QPageSize.Unit.Millimeter,
                        QPageSize.SizeMatchPolicy.FuzzyOrientationMatch)


def _build_print_faces(
    pages: list[PageRef], options: PrintOptions, store: PdfStore
) -> tuple[list[Sheet], list[tuple[tuple[int | None, ...], bool]], str]:
    sheets = build_sheets(pages, options, store)
    if not sheets:
        return [], [], "none"
    if options.manual_side:
        # Keep the original imposition. Reversing a pass reorders sheets only.
        if (options.manual_side not in ('front', 'back') or options.duplex == 'none'
                or options.booklet or options.copies != 1):
            raise PdfError(tr('请分两次提交手动双面打印任务。'))
        back = options.manual_side == 'back'
        reverse = options.reverse_back if back else options.reverse_front
        ordered = reversed(sheets) if reverse else sheets
        faces = [(face_pages(s, back), s.back_portrait if back else s.front_portrait)
                 for s in ordered if face_pages(s, back)]
        return sheets, faces, 'none'
    faces: list[tuple[tuple[int | None, ...], bool]] = []
    for sheet in sheets:
        if face_pages(sheet) and (not options.booklet or options.booklet_sides in ("both", "front")):
            faces.append((face_pages(sheet), sheet.front_portrait))
        if face_pages(sheet, True) and (not options.booklet or options.booklet_sides in ("both", "back")):
            faces.append((face_pages(sheet, True), sheet.back_portrait))
    duplex = options.duplex
    if options.booklet:
        duplex = ("long_edge" if sheets[0].front_portrait else "short_edge") if options.booklet_sides == "both" else "none"
    return sheets, faces, duplex


@contextmanager
def _check_windows_print_errors(native_windows: bool):
    """独立打印进程中，Qt 可能只用警告报告驱动设置或提交失败。"""
    if not native_windows:
        yield
        return
    failure = previous = None

    def capture(kind, context, message):
        nonlocal failure
        if message and message.startswith(("ResetDC() ", "QWin32PrintEngine::newPage: EndPage failed",
                                           "QWin32PrintEngine::end: EndPage failed",
                                           "QWin32PrintEngine::end: EndDoc failed")):
            failure = failure or message
        elif previous:
            previous(kind, context, message)
        elif sys.stderr is not None:
            print(message, file=sys.stderr)

    previous = qInstallMessageHandler(capture)
    try:
        yield
    finally:
        qInstallMessageHandler(previous)
    if failure:
        raise PdfError(tr("Windows 打印驱动报告错误，请检查打印队列。\n{p0}", p0=failure))


def render_pages_to_printer(
    printer: QPrinter,
    store: PdfStore,
    pages: list[PageRef],
    options: PrintOptions,
    painter: QPainter | None = None,
    *,
    progress_callback=None,
    cancel_check=None,
) -> None:
    """按物理纸张的面序把页面画到打印机上。"""
    check_cancel(cancel_check)
    if progress_callback:
        progress_callback(0, 0, "正在准备打印排版")
    sheets, faces, duplex = _build_print_faces(pages, options, store)
    if not sheets or not faces:
        return
    check_cancel(cancel_check)
    store.require_operation(pages, "print")
    if progress_callback:
        progress_callback(0, len(faces), "正在准备打印任务")

    mode = DUPLEX_MODES.get(duplex, QPrinter.DuplexMode.DuplexNone)
    native_windows = sys.platform == "win32" and printer.outputFormat() == QPrinter.OutputFormat.NativeFormat
    if native_windows and painter is None and options.devmode_b64:
        try:
            devmode_bytes = base64.b64decode(options.devmode_b64, validate=True)
        except Exception as exc:
            raise PdfError("打印机属性数据无效，请重新打开打印机属性后重试。") from exc
        paper_win_id, paper_mm = _paper_win_spec(options.paper)
        winprint.print_faces_with_devmode(
            options.printer_name or printer.printerName(),
            devmode_bytes,
            faces,
            store,
            pages,
            options,
            paper_windows_id=paper_win_id,
            paper_size_mm=paper_mm,
            duplex=duplex,
            doc_name=printer.docName() or APP_NAME,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
        )
        return

    def check_direction(portrait):
        if native_windows:
            reported = printer.pageLayout().orientation()
            winprint.require_orientation(portrait,
                "portrait" if reported == QPageLayout.Orientation.Portrait else "landscape")

    with _check_windows_print_errors(native_windows):
        if not printer.docName():
            printer.setDocName(APP_NAME)
        if mode == QPrinter.DuplexMode.DuplexNone:
            printer.setDuplex(mode)
        printer.setCopyCount(options.copies)
        printer.setColorMode(QPrinter.ColorMode.GrayScale if options.color_mode == "grayscale"
                             else QPrinter.ColorMode.Color)
        # 驱动可能只允许部分纸型双面。先应用本次纸张和方向，再请求装订边。
        first_portrait = faces[0][1]
        if native_windows and any(portrait != first_portrait for _, portrait in faces):
            apply_sheet_layout(printer, options, not first_portrait)
            check_direction(not first_portrait)
        geometry = apply_sheet_layout(printer, options, first_portrait)
        if mode != QPrinter.DuplexMode.DuplexNone:
            printer.setDuplex(mode)
        check_direction(first_portrait)
    if native_windows and mode != QPrinter.DuplexMode.DuplexNone and printer.duplex() != mode:
        raise PdfError(tr("打印机未接受所选的双面装订方式。请检查纸张大小和打印机驱动中的双面设置后重试。"))
    if native_windows and options.manual_side and printer.duplex() != QPrinter.DuplexMode.DuplexNone:
        raise PdfError(tr('请在打印机属性中关闭自动双面打印。'))

    should_end = False
    if painter is None:
        painter = QPainter()
        if not painter.begin(printer):
            raise PdfError("无法启动打印任务，请检查打印机连接和驱动。")
        should_end = True

    try:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        applied_portrait = faces[0][1]
        for position, (indices, portrait) in enumerate(faces):
            check_cancel(cancel_check)
            if progress_callback:
                progress_callback(position, len(faces), f"正在发送第 {position + 1} / {len(faces)} 面")
            if position > 0:
                with _check_windows_print_errors(native_windows):
                    # 朝向变了才回写打印机：每次回写都是一趟驱动往返，长文档上很费时间。
                    if portrait != applied_portrait:
                        geometry = apply_sheet_layout(printer, options, portrait)
                        check_direction(portrait)
                        applied_portrait = portrait
                    if not printer.newPage():
                        raise PdfError(f"发送第 {position + 1} 页失败，请检查打印机状态。")

            vp = painter.viewport()
            if vp.width() <= 0 or vp.height() <= 0:
                raise PdfError("打印机没有提供有效的可打印区域。")

            # 跨页切换朝向时，QPainter 的 viewport 可能未同步转置，防御性校准绘制区域
            draw_rect = QRectF(vp)
            if portrait and draw_rect.width() > draw_rect.height():
                draw_rect = QRectF(draw_rect.x(), draw_rect.y(), draw_rect.height(), draw_rect.width())
            elif not portrait and draw_rect.height() > draw_rect.width():
                draw_rect = QRectF(draw_rect.x(), draw_rect.y(), draw_rect.height(), draw_rect.width())

            for page_index, cell in face_cells(draw_rect, indices, options):
                check_cancel(cancel_check)
                width_pt, height_pt = store.page_size(pages[page_index])
                target = print_content_rect(cell, (width_pt, height_pt),
                                            draw_rect.width() / geometry.content_width,
                                            "fit" if options.booklet else options.scale_mode, options.scale_percent)
                if progress_callback:
                    progress_callback(position, len(faces),
                                      f"正在渲染第 {position + 1} / {len(faces)} 面（工作区第 {page_index + 1} 页）")
                for image, area, clip in print_tiles(
                        store, pages[page_index], page_index + 1, target, cell,
                        draw_rect.width() / geometry.content_width * 25.4, options.color_mode, cancel_check):
                    painter.save()
                    painter.setClipRect(clip, Qt.ClipOperation.IntersectClip)
                    painter.drawImage(area, image)
                    painter.restore()
                if options.borders:
                    color = QColor("#737373" if options.color_mode == "grayscale" else "#64748B")
                    painter.setPen(QPen(color, max(1, draw_rect.width() * .0007)))
                    painter.drawRect(cell)
            if progress_callback and position + 1 < len(faces):
                progress_callback(position + 1, len(faces), f"已发送 {position + 1} / {len(faces)} 面")
        check_cancel(cancel_check)
        if progress_callback and should_end:
            progress_callback(0, 0, "正在提交打印队列，请稍候")
        if should_end:
            with _check_windows_print_errors(native_windows):
                if not painter.end():
                    raise PdfError("结束打印任务失败，请检查打印机队列。")
        if progress_callback:
            progress_callback(len(faces), len(faces), f"已发送 {len(faces)} / {len(faces)} 面")
    except Exception:
        printer.abort()
        raise
    finally:
        if should_end and painter.isActive():
            painter.end()


class _PreviewSignals(QObject):
    done = pyqtSignal(tuple, object, str)


class _PreviewJob(QRunnable):
    def __init__(self, store, ref, key, signals, pending, color_mode="color"):
        super().__init__()
        self.store, self.ref, self.key = store, ref, key
        self.signals, self.pending = signals, pending
        self.color_mode = color_mode

    def run(self):
        if self.key not in self.pending:
            return
        try:
            image = _render_print_image(self.store, self.ref, self.key[-1], self.color_mode)
            error = "" if not image.isNull() else "页面图像为空"
        except Exception as exc:
            image, error = QImage(), str(exc)
        self.signals.done.emit(self.key, image, error)


class SheetPreview(QWidget):
    """按物理纸张画预览：一行一张纸，双面时正反并排，翻面方向由装订方式和纸向决定。"""

    zoom_steps = pyqtSignal(int)

    PAD = 26
    HEADER_H = 24
    CAPTION_H = 24
    FACE_GAP = 52

    @dataclass
    class _Row:
        top: float  # 纸面区域上沿（标题在它上方）
        row_h: float
        row_w: float
        front_w: float
        front_h: float
        back_w: float
        back_h: float
        front_geo: SheetGeometry
        back_geo: SheetGeometry

    def __init__(self, store: PdfStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.store = store
        self.pages: list[PageRef] = []
        self.sheets: list[Sheet] = []
        self.geometries: dict[bool, SheetGeometry] = {}
        self.duplex = "none"
        self.options = PrintOptions()
        self.scale = 1.0  # 像素 / 毫米
        self._rows: list[SheetPreview._Row] = []
        self._row_bottoms: list[float] = []
        self._cache: OrderedDict[tuple, QImage] = OrderedDict()
        self._cache_bytes = 0
        self._pending: set[tuple] = set()
        self._errors: dict[tuple, str] = {}
        self._generation = 0
        self._rendering_enabled = True
        # 无 QObject 父节点；关闭窗口后，运行中的任务仍可安全发出完成信号。
        self._signals = _PreviewSignals()
        self._signals.done.connect(self._on_image, Qt.ConnectionType.QueuedConnection)

    # ---- 数据与布局 ----

    def set_data(
        self,
        pages: list[PageRef],
        sheets: list[Sheet],
        geometries: dict[bool, SheetGeometry],
        duplex: str,
        options: PrintOptions | None = None,
    ) -> None:
        if tuple(p.render_key for p in pages) != tuple(p.render_key for p in self.pages):
            self._generation += 1
            self._pending.clear()
            self._cache.clear()
            self._cache_bytes = 0
            self._errors.clear()
        self.pages = list(pages)
        self.sheets = sheets
        self.geometries = geometries
        self.duplex = duplex
        self.options = options or PrintOptions(duplex=duplex)
        self._relayout()

    def set_scale(self, scale: float) -> None:
        scale = max(0.4, min(float(scale), 8.0))
        if abs(scale - self.scale) > 1e-6:
            self.scale = scale
            self._relayout()

    def fit_scale(self, viewport: QSize) -> float:
        if not self.sheets:
            return 1.0
        extra_w = 2 * self.PAD + (self.FACE_GAP if self.duplex != "none" else 0) + 24
        extra_h = 2 * self.PAD + self.HEADER_H + self.CAPTION_H
        avail_w = max(viewport.width() - extra_w, 80)
        avail_h = max(viewport.height() - extra_h, 80)
        max_w = 1.0
        max_h = 1.0
        duplex = self.duplex != "none"
        for sheet in self.sheets:
            front = self.geometries.get(sheet.front_portrait)
            back = self.geometries.get(sheet.back_portrait)
            if front is None:
                continue
            width = front.width
            height = front.height
            if duplex and back is not None:
                width += back.width
                height = max(height, back.height)
            max_w = max(max_w, width)
            max_h = max(max_h, height)
        return min(avail_w / max_w, avail_h / max_h)

    def sheet_top(self, index: int) -> int:
        if not self._rows:
            return 0
        index = max(0, min(index, len(self._rows) - 1))
        return int(self._rows[index].top - self.HEADER_H)

    def sheet_at(self, y: int) -> int:
        return min(bisect_left(self._row_bottoms, y), max(len(self._rows) - 1, 0))

    def _relayout(self) -> None:
        self._rows = []
        self._row_bottoms = []
        y = float(self.PAD)
        widest = 240.0
        duplex = self.duplex != "none"
        for sheet in self.sheets:
            front_geo = self.geometries.get(sheet.front_portrait)
            if front_geo is None:
                continue
            back_geo = self.geometries.get(sheet.back_portrait) or front_geo
            front_w = front_geo.width * self.scale
            front_h = front_geo.height * self.scale
            if duplex:
                back_w = back_geo.width * self.scale
                back_h = back_geo.height * self.scale
                row_w = front_w + self.FACE_GAP + back_w
                row_h = max(front_h, back_h)
            else:
                back_w = back_h = 0.0
                row_w = front_w
                row_h = front_h
            self._rows.append(
                SheetPreview._Row(
                    y + self.HEADER_H,
                    row_h,
                    row_w,
                    front_w,
                    front_h,
                    back_w,
                    back_h,
                    front_geo,
                    back_geo,
                )
            )
            self._row_bottoms.append(y + self.HEADER_H + row_h)
            y += self.HEADER_H + row_h + self.CAPTION_H + self.PAD
            widest = max(widest, row_w)
        self.setMinimumSize(int(widest + 2 * self.PAD), int(y))
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt 回调
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta != 0:
                self.zoom_steps.emit(1 if delta > 0 else -1)
                event.accept()
                return
        super().wheelEvent(event)

    # ---- 绘制 ----

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 回调
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.fillRect(event.rect(), QColor(ui_color("#EDF2F1")))

        if not self._rows:
            painter.setPen(QColor(ui_color("#94A3B8")))
            painter.drawText(
                self.rect(), Qt.AlignmentFlag.AlignCenter, "当前没有要打印的页面"
            )
            return

        dirty = QRectF(event.rect())
        start = bisect_left(self._row_bottoms, dirty.top() - self.CAPTION_H)
        for index in range(start, len(self._rows)):
            row = self._rows[index]
            top = row.top - self.HEADER_H
            if top + self.HEADER_H + row.row_h + self.CAPTION_H < dirty.top():
                continue
            if top > dirty.bottom():
                break
            self._paint_row(painter, index, row)

    def _paint_row(self, painter: QPainter, index: int, row: _Row) -> None:
        sheet = self.sheets[index]
        x0 = (self.width() - row.row_w) / 2
        duplex = self.duplex != "none"

        painter.setPen(QColor(ui_color("#64748B")))
        painter.setFont(self._font(10, bold=True))
        painter.drawText(
            QRectF(x0, row.top - self.HEADER_H, row.row_w, self.HEADER_H),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            f"第 {index + 1} 张纸",
        )

        front_label = self._face_label(face_pages(sheet))
        if self.options.booklet and self.options.booklet_sides == "back":
            front_label += "（本次不打印）"
        front_y = row.top + (row.row_h - row.front_h) / 2
        front_rect = QRectF(x0, front_y, row.front_w, row.front_h)
        self._paint_face(
            painter,
            front_rect,
            row.front_geo,
            sheet.front,
            binding="" if self.options.booklet else front_binding_edge(self.duplex, sheet.front_portrait),
            caption=f"正面 · {front_label}" if duplex else front_label,
            page_indices=face_pages(sheet),
        )

        if not duplex:
            return

        axis = binding_flip_axis(self.duplex, sheet.front_portrait)
        back_y = row.top + (row.row_h - row.back_h) / 2
        back_rect = QRectF(
            front_rect.right() + self.FACE_GAP, back_y, row.back_w, row.back_h
        )
        self._paint_flip_arrow(
            painter,
            QRectF(front_rect.right(), row.top, self.FACE_GAP, row.row_h),
            axis,
        )
        if sheet.mixed:
            back_binding = front_binding_edge(self.duplex, sheet.back_portrait)
        else:
            back_binding = back_binding_edge(self.duplex, sheet.back_portrait, axis)
        back_label = self._face_label(face_pages(sheet, True))
        if self.options.booklet and self.options.booklet_sides == "front":
            back_label += "（本次不打印）"
        self._paint_face(
            painter,
            back_rect,
            row.back_geo,
            sheet.back,
            binding="" if self.options.booklet else back_binding,
            caption=f"背面 · {back_label}",
            page_indices=face_pages(sheet, True),
        )

    def _page_label(self, page_index: int | None) -> str:
        return "空白" if page_index is None else f"第 {page_index + 1} 页"

    def _face_label(self, indices):
        if None in indices:
            return "｜".join(self._page_label(i) for i in indices)
        return "第 " + ", ".join(str(i + 1) for i in indices) + " 页" if indices else "空白"

    def _paint_face(
        self,
        painter: QPainter,
        rect: QRectF,
        geometry: SheetGeometry,
        page_index: int | None,
        *,
        binding: str,
        caption: str,
        page_indices=None,
    ) -> None:
        painter.fillRect(rect.translated(4, 4), QColor(15, 23, 42, 26))
        painter.fillRect(rect, QColor("#FFFFFF"))

        if page_index is None:
            painter.setPen(QColor("#B6C2C0"))
            painter.setFont(self._font(10))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "此面空白")
        else:
            content = QRectF(
                rect.x() + geometry.left * self.scale,
                rect.y() + geometry.top * self.scale,
                geometry.content_width * self.scale,
                geometry.content_height * self.scale,
            )
            if min(geometry.left, geometry.top, geometry.right, geometry.bottom) * self.scale > 2:
                painter.setPen(QPen(QColor("#DCE7E4"), 1, Qt.PenStyle.DashLine))
                painter.drawRect(content)
            indices = (page_index,) if page_indices is None else page_indices
            for index, cell in face_cells(content, indices, self.options):
                self._paint_content(painter, cell, index)
                if self.options.borders:
                    color = QColor("#737373" if self.options.color_mode == "grayscale" else "#64748B")
                    painter.setPen(QPen(color, max(.5, content.width() * .0007)))
                    painter.drawRect(cell)

        painter.setPen(QPen(QColor("#9AA8B2"), 1))
        painter.drawRect(rect)
        if self.options.booklet:
            painter.setPen(QPen(QColor("#0F766E"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(rect.center().x(), rect.top() + 4),
                             QPointF(rect.center().x(), rect.bottom() - 4))
        if binding:
            self._paint_binding_edge(painter, rect, binding)

        painter.setPen(QColor(ui_color("#64748B")))
        painter.setFont(self._font(9))
        painter.drawText(
            QRectF(rect.x(), rect.bottom() + 2, rect.width(), self.CAPTION_H),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            caption,
        )

    def _paint_content(
        self, painter: QPainter, content: QRectF, page_index: int
    ) -> None:
        dpr = max(self.devicePixelRatioF(), 1.0)
        target = print_content_rect(content, self.store.page_size(self.pages[page_index]), self.scale,
                                    "fit" if self.options.booklet else self.options.scale_mode, self.options.scale_percent)
        image = self._image(page_index, int(target.width() * dpr))
        if image is None:
            painter.setPen(QColor("#CBD5E1"))
            painter.setFont(self._font(9))
            key = self._image_key(page_index, int(target.width() * dpr))
            message = "无法预览此页" if key in self._errors else "正在生成预览…"
            painter.drawText(content, Qt.AlignmentFlag.AlignCenter, message)
            return
        painter.save()
        painter.setClipRect(content, Qt.ClipOperation.IntersectClip)
        painter.drawImage(target, image)
        painter.restore()

    def _paint_binding_edge(self, painter: QPainter, rect: QRectF, edge: str) -> None:
        painter.setPen(QPen(QColor("#0F766E"), 3, Qt.PenStyle.DashLine))
        inset = 2.0
        if edge == "left":
            painter.drawLine(
                int(rect.left() + inset), int(rect.top() + 6),
                int(rect.left() + inset), int(rect.bottom() - 6),
            )
        elif edge == "right":
            painter.drawLine(
                int(rect.right() - inset), int(rect.top() + 6),
                int(rect.right() - inset), int(rect.bottom() - 6),
            )
        elif edge == "top":
            painter.drawLine(
                int(rect.left() + 6), int(rect.top() + inset),
                int(rect.right() - 6), int(rect.top() + inset),
            )
        else:
            painter.drawLine(
                int(rect.left() + 6), int(rect.bottom() - inset),
                int(rect.right() - 6), int(rect.bottom() - inset),
            )

    def _paint_flip_arrow(self, painter: QPainter, gap: QRectF, axis: str) -> None:
        cx, cy = gap.center().x(), gap.center().y()
        painter.setPen(QPen(QColor(ui_color("#94A3B8")), 2))
        if axis == "lr":
            painter.drawLine(int(cx - 10), int(cy), int(cx + 10), int(cy))
            painter.drawLine(int(cx + 10), int(cy), int(cx + 4), int(cy - 5))
            painter.drawLine(int(cx + 10), int(cy), int(cx + 4), int(cy + 5))
        else:
            painter.drawLine(int(cx), int(cy - 10), int(cx), int(cy + 10))
            painter.drawLine(int(cx), int(cy + 10), int(cx - 5), int(cy + 4))
            painter.drawLine(int(cx), int(cy + 10), int(cx + 5), int(cy + 4))
        painter.setPen(QColor(ui_color("#94A3B8")))
        painter.setFont(self._font(8))
        painter.drawText(
            QRectF(gap.x(), cy + 14, gap.width(), 16),
            Qt.AlignmentFlag.AlignCenter,
            "左右翻" if axis == "lr" else "上下翻",
        )

    def _font(self, point: int, bold: bool = False) -> QFont:
        font = QFont(self.font())
        font.setPointSize(point)
        font.setBold(bold)
        return font

    def _image_key(self, page_index: int, width: int) -> tuple:
        bucket = max(96, min(((int(width) + 63) // 64) * 64, MAX_PREVIEW_PX))
        ref = self.pages[page_index]
        width_pt, height_pt = self.store.page_size(ref)
        bucket = min(bucket, max(1, int(math.sqrt(MAX_PREVIEW_PIXELS * width_pt / max(height_pt, 1)))))
        return (self._generation, *ref.render_key, self.options.color_mode, bucket)

    def _image(self, page_index: int, width: int) -> QImage | None:
        if not (0 <= page_index < len(self.pages)):
            return None
        key = self._image_key(page_index, width)
        image = self._cache.get(key)
        if image is None:
            if self._rendering_enabled and key not in self._pending:
                self._pending.add(key)
                QThreadPool.globalInstance().start(
                    _PreviewJob(self.store, self.pages[page_index], key, self._signals, self._pending,
                                self.options.color_mode), -1)
            return None
        self._cache.move_to_end(key)
        return None if image.isNull() else image

    def _on_image(self, key, image, error):
        if key not in self._pending:
            return
        self._pending.discard(key)
        old = self._cache.pop(key, None)
        if old is not None:
            self._cache_bytes -= old.sizeInBytes()
        self._cache[key] = image
        self._cache_bytes += image.sizeInBytes()
        if error:
            self._errors[key] = error
            self.setToolTip(tr('预览失败：{p0}。可以尝试打印，失败时会说明具体页码。', p0=f'{error}'))
        while len(self._cache) > PREVIEW_CACHE_SIZE or (self._cache_bytes > PREVIEW_CACHE_BYTES and len(self._cache) > 1):
            dropped_key, dropped = self._cache.popitem(last=False)
            self._cache_bytes -= dropped.sizeInBytes()
            self._errors.pop(dropped_key, None)
        self.update()

    def pause_rendering(self):
        self._rendering_enabled = False
        self._pending.clear()

    def resume_rendering(self):
        self._rendering_enabled = True
        self.update()


class _OrientationButtons(QWidget):
    """One exclusive choice shared by preview, printer properties and output."""
    currentIndexChanged = pyqtSignal(int)
    values = ("auto", "portrait", "landscape")

    def __init__(self):
        super().__init__()
        self.setAccessibleName(tr('纸张方向'))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.group = QButtonGroup(self)
        for index, text in enumerate((tr('自动'), tr('纵向'), tr('横向'))):
            button = ElidedButton(text)
            button.setToolTip(text if index else tr('自动时，单页跟随原页方向；两页根据上下或左右排布决定纸张方向。'))
            button.setCheckable(True)
            button.setIconSize(QSize(16, 16))
            self.group.addButton(button, index)
            button.setChecked(index == 0)
            if button.isChecked():
                button.setIcon(toolbar_icon('check', 'accent', 16))
            layout.addWidget(button, 1)
        self.group.idToggled.connect(self._toggled)
        set_theme_style(self, """
            QPushButton {
                background: #FFFFFF; border: 1px solid #D7E8E4; color: #33483F;
                border-radius: 6px; padding: 5px 2px; min-width: 0;
            }
            QPushButton:hover { background: #F0FDFA; border-color: #5EEAD4; }
            QPushButton:checked { background: #CCFBF1; border-color: #0F766E; color: #115E59; }
            QPushButton:focus { border: 2px solid #0F766E; padding: 4px 1px; }
        """)

    def _toggled(self, index, checked):
        button = self.group.button(index)
        button.setIcon(toolbar_icon('check', 'accent', 16) if checked else QIcon())
        button.fit_text()
        if checked:
            self.currentIndexChanged.emit(index)

    def currentData(self):
        return self.values[self.group.checkedId()]

    def setCurrentIndex(self, index):
        self.group.button(index).setChecked(True)


class _BatchFileDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):  # noqa: N802 - Qt 回调
        return QSize(0, max(46, option.fontMetrics.height() * 2 + 12))

    def paint(self, painter, option, index):
        title, _, detail = index.data().partition("\n")
        row = QRectF(option.rect).adjusted(1, 2, -1, -2)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        focused = bool(option.state & QStyle.StateFlag.State_HasFocus)
        accent = QColor(ui_color("accent"))
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if selected or hovered or focused:
            painter.setBrush(QColor(ui_color("selected" if selected else "hover")))
            painter.setPen(QPen(accent, 2) if focused else Qt.PenStyle.NoPen)
            painter.drawRoundedRect(row.adjusted(1, 1, -1, -1), 6, 6)
        if selected:
            painter.fillRect(QRectF(row.left() + 2, row.top() + 9, 3, row.height() - 18), accent)

        text_rect = row.adjusted(13, 3, -9, -3)
        line_height = text_rect.height() / 2
        font = QFont(option.font)
        font.setWeight(QFont.Weight.Medium)
        painter.setFont(font)
        painter.setPen(QColor(ui_color("text")))
        painter.drawText(QRectF(text_rect.left(), text_rect.top(), text_rect.width(), line_height),
                         int(Qt.AlignmentFlag.AlignVCenter),
                         painter.fontMetrics().elidedText(title, Qt.TextElideMode.ElideMiddle, int(text_rect.width())))
        font.setPixelSize(scaled_font_pixels(12))
        font.setWeight(QFont.Weight.Normal)
        painter.setFont(font)
        painter.setPen(QColor(ui_color("text" if selected or hovered else "muted")))
        painter.drawText(QRectF(text_rect.left(), text_rect.top() + line_height, text_rect.width(), line_height),
                         int(Qt.AlignmentFlag.AlignVCenter),
                         painter.fontMetrics().elidedText(detail, Qt.TextElideMode.ElideRight, int(text_rect.width())))
        painter.restore()


class PrintDialog(QDialog):
    """集成纸张预览与打印设置的一体化对话框。"""

    @classmethod
    def for_files(cls, parent: QWidget | None, paths: list[str]) -> PrintDialog:
        paths_by_key = {}
        for path in paths:
            if path:
                absolute = os.path.abspath(path)
                paths_by_key.setdefault(os.path.normcase(absolute), absolute)
        ordered = sorted(paths_by_key.values(), key=lambda path: (os.path.basename(path).casefold(), path.casefold()))
        dialog = cls(parent, None, PdfStore(), files=[_BatchPrintFile(path) for path in ordered],
                     allow_append=True)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        return dialog

    def __init__(self, parent: QWidget | None, ws: Workspace | None, store: PdfStore, *,
                 files: list[_BatchPrintFile] | None = None, allow_append=False) -> None:
        super().__init__(parent)
        self.ws = ws
        self.store = store
        self.pages = list(ws.pages) if ws is not None else []
        self._batch_files = files or []
        self._allow_append = allow_append and ws is None
        self.setAcceptDrops(self._allow_append)
        self._pending_rows: list[int] = []
        self._batch_read_on_show = bool(self._batch_files)
        self._batch_reader: OperationThread | None = None
        self._close_after_batch_read = False
        # 默认的 QPrinter 按屏幕分辨率作画，纸面会发虚，必须要高分辨率模式。
        self.printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        self._auto_fit = True
        self._sheet_index = 0
        self._geometry_cache: dict[tuple, dict[bool, SheetGeometry]] = {}
        self._printing = False
        self._manual_interrupted = False
        self._devmode: bytes | None = None
        self._devmode_printer = ""
        self._driver_paper_label = ""

        self.setWindowTitle(tr('批量打印') if ws is None else tr('打印'))
        if ws is None:
            self.setObjectName("batchPrintDialog")
        available = self.screen().availableGeometry()
        width, height = min(1120, available.width() - 32), min(760, available.height() - 32)
        self.setMinimumSize(min(880, width), min(600, height))
        self.resize(width, height)
        batch_style = ""
        if ws is None:
            arrow, disabled_arrow = ensure_chevron_icons()
            batch_style = BATCH_PRINT_STYLE + (
                f'QComboBox::down-arrow {{ image: url("{arrow}"); width: 12px; height: 12px; }}\n'
                f'QComboBox::down-arrow:disabled {{ image: url("{disabled_arrow}"); }}\n'
            )
        set_theme_style(self,
            """
            QDialog {
                background: #FFFFFF;
                color: #1E293B;
                font-family: "Microsoft YaHei", sans-serif;
            }
            QLabel {
                color: #1E293B;
            }
            QFrame#sidebar {
                background: #F8FAF9;
                border-left: 1px solid #D7E8E4;
            }
            QWidget#sidebarInner {
                background: #F8FAF9;
            }
            QScrollArea#sidebarScroll {
                background: transparent;
                border: none;
            }
            QPushButton#primaryBtn {
                background: #0F766E;
                color: #FFFFFF;
                font-weight: bold;
                border: none;
                border-radius: 6px;
                padding: 8px 20px;
                min-width: 80px;
            }
            QPushButton#primaryBtn:hover {
                background: #0D9488;
            }
            QPushButton#primaryBtn:pressed {
                background: #115E59;
            }
            QPushButton#primaryBtn:disabled {
                background: #CBD5E1;
                color: #F8FAFC;
            }
            QPushButton#secondaryBtn {
                background: #FFFFFF;
                color: #134E4A;
                border: 1px solid #D7E8E4;
                border-radius: 6px;
                padding: 8px 18px;
                min-width: 80px;
            }
            QPushButton#secondaryBtn:hover {
                background: #F0FDFA;
                border-color: #5EEAD4;
            }
            QPushButton#propsBtn {
                background: #FFFFFF;
                color: #134E4A;
                border: 1px solid #D7E8E4;
                border-radius: 6px;
                padding: 6px 10px;
                min-width: 54px;
            }
            QPushButton#propsBtn:hover {
                background: #F0FDFA;
                border-color: #5EEAD4;
            }
            QPushButton#propsBtn:disabled {
                color: #94A3B8;
                background: #F1F5F9;
                border-color: #E2E8F0;
            }
            QToolButton#previewBtn {
                background: #FFFFFF;
                border: 1px solid #D7E8E4;
                border-radius: 4px;
                padding: 4px;
            }
            QToolButton#previewBtn:hover {
                background: #F0FDFA;
                border-color: #5EEAD4;
            }
            QToolButton#previewBtn:checked {
                background: #CCFBF1;
                border-color: #0F766E;
            }
            QToolButton#previewBtn:checked:hover {
                background: #99F6E4;
                border-color: #0F766E;
            }
            QComboBox, QSpinBox, QLineEdit {
                background: #FFFFFF;
                border: 1px solid #D7E8E4;
                border-radius: 6px;
                padding: 6px 10px;
                color: #1E293B;
            }
            QComboBox:focus, QSpinBox:focus, QLineEdit:focus {
                border-color: #0F766E;
            }
            QComboBox:disabled {
                color: #94A3B8;
                background: #F1F5F9;
            }
            QComboBox::drop-down {
                border: none;
                width: 20px;
            }
            """ + batch_style
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        columns = QHBoxLayout()
        columns.setSpacing(0)
        if ws is None:
            columns.addWidget(self._build_batch_file_list())
        columns.addWidget(self._build_preview_pane(), 1)
        columns.addWidget(self._build_sidebar())
        root.addLayout(columns, 1)
        if ws is None:
            root.addWidget(self._build_batch_footer())

        self._restore_print_settings()
        from app.shortcuts import bind_window
        bind_window(self)
        if ws is None and self._batch_files:
            self.batch_list.setFocus()

    # ---- 纸张预览 ----

    def _build_preview_pane(self) -> QWidget:
        container = QWidget()
        lay = QVBoxLayout(container)
        batch = self.ws is None
        header = lay
        if batch:
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(0)
            header_frame = QFrame()
            header_frame.setObjectName("batchPreviewHeader")
            header = QVBoxLayout(header_frame)
            header.setContentsMargins(16, 16, 16, 8)
            header.setSpacing(6)
            self.label_preview_file = QLabel()
            self.label_preview_file.setTextFormat(Qt.TextFormat.PlainText)
            self.label_preview_file.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            set_theme_style(self.label_preview_file, "font-size: 15px; font-weight: 600; color: #1E293B;")
            self.label_preview_file.installEventFilter(self)
            header.addWidget(self.label_preview_file)
            lay.addWidget(header_frame)
        else:
            lay.setContentsMargins(12, 12, 12, 12)
            lay.setSpacing(8)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(4 if batch else 6)
        zoom_out = self._tool_btn("zoom-out", tr('缩小'), self._zoom_out)
        zoom_in = self._tool_btn("zoom-in", tr('放大'), self._zoom_in)
        self.btn_fit = self._tool_btn("fit-width" if batch else "layout-grid", tr('适应窗口'), self._on_fit_clicked)
        self.btn_fit.setCheckable(True)
        self.btn_fit.setChecked(True)
        if not batch:
            for button in (zoom_out, zoom_in, self.btn_fit):
                toolbar.addWidget(button)
            toolbar.addSpacing(14)

        self.btn_prev = self._tool_btn("chevron-left", tr('上一张纸'), self._prev_sheet)
        self.label_sheet = QLabel(tr('第 1 / 1 张纸'))
        set_theme_style(self.label_sheet, "color: #4D6B67; font-size: 13px;")
        self.btn_next = self._tool_btn("chevron-right", tr('下一张纸'), self._next_sheet)
        toolbar.addWidget(self.btn_prev)
        toolbar.addWidget(self.label_sheet)
        toolbar.addWidget(self.btn_next)

        toolbar.addStretch(1)
        if batch:
            for button in (zoom_out, self.btn_fit, zoom_in):
                toolbar.addWidget(button)
        header.addLayout(toolbar)

        self.label_hint = QLabel("")
        self.label_hint.setWordWrap(True)
        set_theme_style(self.label_hint,
            "background: #F0FDFA; border: 1px solid #CCFBF1; border-radius: 6px;"
            "padding: 7px 10px; color: #134E4A; font-size: 12px;"
        )
        header.addWidget(self.label_hint)

        self.canvas = SheetPreview(self.store)
        self.canvas.zoom_steps.connect(self._on_zoom_steps)
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.canvas)
        self.scroll.setWidgetResizable(True)
        set_theme_style(self.scroll, "QScrollArea { background: #EDF2F1; border: none; }" if batch else
                        "QScrollArea { background: #EDF2F1; border: 1px solid #CBD5E1; border-radius: 4px; }")
        self.scroll.verticalScrollBar().valueChanged.connect(self._update_sheet_counter)
        self.scroll.viewport().installEventFilter(self)
        lay.addWidget(self.scroll, 1)

        if batch:
            self._update_batch_preview_title()
        else:
            self.print_total = QLabel()
            self.print_total.setWordWrap(True)
            set_theme_style(self.print_total, 'font-size: 14px; font-weight: 600; color: #134E4A;')
            lay.addWidget(self.print_total)
            self.label_summary = QLabel("")
            self.label_summary.setWordWrap(True)
            set_theme_style(self.label_summary, "color: #475569; font-size: 12px;")
            lay.addWidget(self.label_summary)
        return container

    def _build_batch_file_list(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("batchFiles")
        panel.setFixedWidth(228)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 16, 12, 10)
        layout.setSpacing(8)
        heading = QLabel(tr('文件顺序'))
        heading.setContentsMargins(4, 0, 0, 0)
        set_theme_style(heading, "font-size: 16px; font-weight: 600; color: #1E293B;")
        header = QHBoxLayout()
        header.addWidget(heading)
        if self._allow_append:
            self.btn_batch_add = ElidedButton(tr('添加文件'))
            self.btn_batch_add.setObjectName("batchListButton")
            self.btn_batch_add.setIcon(toolbar_icon("plus", "#0F766E", 16))
            self.btn_batch_add.setToolTip(tr('添加文件或拖入 PDF，按顺序追加到末尾。'))
            self.btn_batch_add.clicked.connect(self._choose_batch_files)
            header.addWidget(self.btn_batch_add, 1, Qt.AlignmentFlag.AlignRight)
            self._batch_heading = header, heading
        layout.addLayout(header)

        buttons = QHBoxLayout()
        buttons.setSpacing(4)
        self.btn_batch_up = self._tool_btn("arrow-up", tr('上移'), lambda: self._move_batch_file(-1))
        self.btn_batch_down = self._tool_btn("arrow-down", tr('下移'), lambda: self._move_batch_file(1))
        buttons.addWidget(self.btn_batch_up)
        buttons.addWidget(self.btn_batch_down)
        buttons.addStretch(1)
        self.btn_batch_remove = QPushButton(tr('移除'))
        self.btn_batch_unlock = QPushButton(tr('输入密码'))
        self.btn_batch_remove.clicked.connect(self._remove_batch_file)
        self.btn_batch_unlock.clicked.connect(self._unlock_batch_file)
        for button in (self.btn_batch_remove, self.btn_batch_unlock):
            button.setObjectName("batchListButton")
            button.setAutoDefault(False)
        buttons.addWidget(self.btn_batch_remove)
        layout.addLayout(buttons)
        layout.addWidget(self.btn_batch_unlock)

        self.batch_list = QListWidget()
        self.batch_list.setObjectName("batchPrintFiles")
        set_theme_style(self.batch_list, f"font-family: {UI_FONT_FAMILIES}; font-size: 14px;")
        self.batch_list.setAccessibleName(tr('批量文件'))
        self.batch_list.setItemDelegate(_BatchFileDelegate(self.batch_list))
        self.batch_list.setUniformItemSizes(True)
        self.batch_list.setMouseTracking(True)
        self.batch_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.batch_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        for file in self._batch_files:
            self.batch_list.addItem(f"{file.name}\n{tr('正在打开…')}")
        self.batch_list.setCurrentRow(0)
        self.batch_list.currentRowChanged.connect(self._select_batch_file)
        layout.addWidget(self.batch_list, 1)
        return panel

    def _build_batch_footer(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("batchPrintFooter")
        layout = QHBoxLayout(panel)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(16)
        self.label_batch_info = QLabel()
        self.label_batch_info.setWordWrap(True)
        self.label_batch_info.setTextFormat(Qt.TextFormat.PlainText)
        self.label_batch_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        set_theme_style(self.label_batch_info, "font-size: 13px; font-weight: 600; color: #1E293B;")
        layout.addWidget(self.label_batch_info, 1)
        layout.addLayout(self._build_print_actions())
        return panel

    def _selected_batch_file(self) -> _BatchPrintFile | None:
        row = self.batch_list.currentRow()
        return self._batch_files[row] if 0 <= row < len(self._batch_files) else None

    def _select_batch_file(self) -> None:
        file = self._selected_batch_file()
        self.pages = file.pages if file is not None and not file.issue else []
        self.scroll.verticalScrollBar().setValue(0)
        self._update_batch_preview_title()
        self._refresh()

    def _update_batch_preview_title(self) -> None:
        file = self._selected_batch_file()
        title = file.name if file else tr('批量打印')
        label = self.label_preview_file
        label.setText(label.fontMetrics().elidedText(title, Qt.TextElideMode.ElideMiddle, label.width()))
        label.setAccessibleName(title)
        label.setToolTip(file.path if file else "")

    def _move_batch_file(self, offset: int) -> None:
        row = self.batch_list.currentRow()
        target = row + offset
        if row < 0 or not 0 <= target < len(self._batch_files):
            return
        with QSignalBlocker(self.batch_list):
            self._batch_files.insert(target, self._batch_files.pop(row))
            self.batch_list.insertItem(target, self.batch_list.takeItem(row))
            self.batch_list.setCurrentRow(target)
        self._select_batch_file()

    def _choose_batch_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, tr('添加文件'), '', tr('PDF 文件 (*.pdf)'))
        if paths:
            self._append_batch_files(paths)

    def _dropped_pdfs(self, event):
        if not self._allow_append or self._printing or self._close_after_batch_read:
            return []
        return [url.toLocalFile() for url in event.mimeData().urls()
                if url.isLocalFile() and url.toLocalFile().lower().endswith('.pdf')]

    def dragEnterEvent(self, event):
        if self._dropped_pdfs(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        paths = self._dropped_pdfs(event)
        if paths:
            self._append_batch_files(paths)
            event.acceptProposedAction()
        else:
            event.ignore()

    def _append_batch_files(self, paths):
        if not self._allow_append or self._printing or self._close_after_batch_read:
            return
        known = {os.path.normcase(file.path) for file in self._batch_files}
        first = len(self._batch_files)
        for path in paths:
            absolute = os.path.abspath(path)
            key = os.path.normcase(absolute)
            if key in known or not absolute.lower().endswith('.pdf'):
                continue
            known.add(key)
            file = _BatchPrintFile(absolute)
            self._batch_files.append(file)
            self.batch_list.addItem(f"{file.name}\n{tr('正在打开…')}")
        if first == len(self._batch_files):
            self.label_batch_info.setText(tr('所选文件已在列表中。'))
            return
        if not first:
            with QSignalBlocker(self.batch_list):
                self.batch_list.setCurrentRow(0)
        self.batch_list.scrollToItem(self.batch_list.item(first))
        rows = range(first, len(self._batch_files))
        if self._batch_reader is not None:
            self._pending_rows.extend(rows)
        elif not self._batch_read_on_show:
            self._read_batch_files(rows)

    def _remove_batch_file(self) -> None:
        row = self.batch_list.currentRow()
        if row < 0:
            return
        with QSignalBlocker(self.batch_list):
            self._batch_files.pop(row)
            self.batch_list.takeItem(row)
            self.batch_list.setCurrentRow(min(row, len(self._batch_files) - 1))
        self._select_batch_file()

    def _unlock_batch_file(self) -> None:
        file = self._selected_batch_file()
        if file is None or not file.needs_password:
            return
        password, accepted = QInputDialog.getText(
            self, tr('输入密码'), tr('{p0} 需要密码', p0=file.name), QLineEdit.EchoMode.Password)
        if accepted and password:
            self._read_batch_files([self.batch_list.currentRow()], password)

    def _read_batch_files(self, rows, password: str | None = None) -> None:
        requests = [(row, self._batch_files[row].path) for row in rows]

        def read_files(progress, cancelled):
            results = []
            for index, (row, path) in enumerate(requests, 1):
                check_cancel(cancelled)
                file = _BatchPrintFile(path)
                progress(index, len(requests), tr('正在打开 · {p0}', p0=file.name))
                try:
                    if not path.lower().endswith(".pdf"):
                        raise PdfError(tr('请选择 PDF 文件。'))
                    file.pages = self.store.load(path, password, cancel=cancelled, defer_safety=True)
                    file.issue = tr(self.store.operation_reason(file.pages, "print"))
                except NeedPassword:
                    file.issue = tr('需要密码')
                    file.needs_password = True
                except (PdfError, OSError) as exc:
                    file.issue = tr(str(exc))
                    file.needs_password = str(exc) == "密码不正确"
                results.append((row, file))
            return results

        reader = OperationThread(read_files, self, cancellable=True)
        self._batch_reader = reader
        reader.progress.connect(self._batch_read_progress, Qt.ConnectionType.QueuedConnection)
        reader.finished.connect(lambda: self._batch_read_finished(requests), Qt.ConnectionType.QueuedConnection)
        self.label_batch_info.setText(tr('正在打开 PDF…'))
        self._refresh()
        reader.start()

    def _batch_read_progress(self, _current: int, _total: int, message: str) -> None:
        if not self._close_after_batch_read:
            self.label_batch_info.setText(message)

    def _batch_read_finished(self, requests) -> None:
        reader = self._batch_reader
        reader.wait()
        self._batch_reader = None
        reader.deleteLater()
        if self._close_after_batch_read:
            self.reject()
            return

        initial_load = any(not file.issue and not file.pages for file in self._batch_files)
        if reader.error is not None:
            for row, _ in requests:
                file = self._batch_files[row]
                if not file.issue and not file.pages:
                    file.issue = str(reader.error)
        else:
            for row, file in reader.result:
                self._batch_files[row] = file
        if self._pending_rows:
            rows, self._pending_rows = self._pending_rows, []
            self._read_batch_files(rows)
            return
        selected = self._selected_batch_file()
        if initial_load and (selected is None or selected.issue):
            first_ready = next((row for row, file in enumerate(self._batch_files) if file.pages and not file.issue), 0)
            with QSignalBlocker(self.batch_list):
                self.batch_list.setCurrentRow(first_ready)
        self._select_batch_file()

    def _sync_batch_file_labels(self, pending_paths: set[str]) -> None:
        has_submissions = any(file.submission for file in self._batch_files)
        for row, file in enumerate(self._batch_files):
            detail = file.issue
            if not detail:
                detail = tr('{p0} 页', p0=len(file.pages)) if file.pages else tr('正在打开…')
                if file.submission == "submitted":
                    detail += " · " + tr('已提交到打印队列')
                elif file.submission == "interrupted":
                    detail += " · " + tr('请核对打印队列')
                elif file.pages and file.path not in pending_paths:
                    detail += " · " + tr('没有可打印的页面')
                elif has_submissions:
                    detail += " · " + tr('待发送')
            item = self.batch_list.item(row)
            item.setText(f"{file.name}\n{detail}")
            item.setToolTip(f"{file.path}\n{detail}")

    def _batch_jobs(self, options: PrintOptions) -> list[tuple[_BatchPrintFile, PrintOptions]]:
        jobs = []
        for file in self._batch_files:
            if file.issue or file.submission == "submitted":
                continue
            indices = self._filter_page_subset(range(len(file.pages)))
            if indices:
                jobs.append((file, replace(options, page_indices=indices)))
        return jobs

    def _update_batch_controls(self, options: PrintOptions, preview_sheets: list[Sheet]) -> None:
        row = self.batch_list.currentRow()
        selected = self._selected_batch_file()
        reading = self._batch_read_on_show or self._batch_reader is not None
        enabled = not (reading or self._printing)
        self.batch_list.setEnabled(not self._printing)
        if self._allow_append:
            self.btn_batch_add.setEnabled(not self._printing and not self._close_after_batch_read)
        self.btn_batch_up.setEnabled(enabled and row > 0)
        self.btn_batch_down.setEnabled(enabled and 0 <= row < len(self._batch_files) - 1)
        self.btn_batch_remove.setEnabled(enabled and selected is not None)
        self.btn_batch_unlock.setVisible(selected is not None and selected.needs_password)
        self.btn_batch_unlock.setEnabled(enabled)
        if reading:
            self.btn_print.setEnabled(False)
            return

        jobs = self._batch_jobs(options)
        self._sync_batch_file_labels({file.path for file, _ in jobs})
        blocked = any(file.issue for file in self._batch_files)
        self.btn_print.setText(tr('打印 {p0} 个文件', p0=len(jobs)) if jobs else tr('打印'))
        self.btn_print.setEnabled(enabled and bool(options.printer_name) and bool(jobs) and not blocked)
        if blocked:
            message = tr('请处理或移除不可打印的文件。')
            if selected is not None and selected.issue:
                message = f"{selected.issue}\n{message}"
        elif jobs:
            pages = sum(len(job.page_indices) for _, job in jobs)
            sheets = 0
            for file, job in jobs:
                batch = preview_sheets if file is selected else build_sheets(file.pages, job, self.store)
                sheets += len(batch)
                if file is not selected:
                    self._collect_directions(batch)
            message = tr('{p0} 个文件 · {p1} 页 · 预计 {p2} 张纸',
                         p0=len(jobs), p1=pages, p2=sheets * options.copies)
        else:
            message = tr('没有可打印的页面')
        self.label_batch_info.setText(message)

    def _tool_btn(
        self, icon_name: str, tip: str, callback
    ) -> QToolButton:
        btn = QToolButton()
        btn.setObjectName("previewBtn")
        size = 16 if self.ws is None else 18
        btn.setIcon(toolbar_icon(icon_name, "#134E4A", size))
        btn.setIconSize(QSize(size, size))
        if self.ws is None:
            btn.setFixedSize(32, 32)
        btn.setToolTip(tip)
        btn.setAccessibleName(tip)
        btn.clicked.connect(callback)
        return btn

    # ---- 右侧设置 ----

    def _build_sidebar(self) -> QWidget:
        batch = self.ws is None
        # Every field shares the scroll area's minimum width, including paper names.
        combo_type = ElidedComboBox
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(312 if batch else 356)
        outer = QVBoxLayout(sidebar)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.settings_title = QLabel(tr('打印设置'))
        self.settings_title.setToolTip(self.settings_title.text())
        self.settings_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.settings_title.installEventFilter(self)
        set_theme_style(self.settings_title, "font-size: 16px; font-weight: 600; color: #134E4A;")
        header = QHBoxLayout()
        header.addWidget(self.settings_title, 3)
        self.btn_reset_settings = ElidedButton(tr('恢复默认'))
        self.btn_reset_settings.setToolTip(self.btn_reset_settings.accessibleName() + "\n" +
                                           tr('恢复打印设置，保留当前打印机和打印范围。'))
        self.btn_reset_settings.clicked.connect(self._reset_print_settings)
        set_theme_style(self.btn_reset_settings, """
            QPushButton { min-height: 0; padding: 2px 6px; background: transparent;
                          color: #0F766E; border: 1px solid transparent; border-radius: 4px; }
            QPushButton:hover { background: #F0FDFA; }
            QPushButton:focus { border-color: #0F766E; }
            QPushButton:pressed { background: #CCFBF1; }
        """)
        header.addWidget(self.btn_reset_settings, 2, Qt.AlignmentFlag.AlignRight)
        if batch:
            header.setContentsMargins(16, 16, 16, 10)
            outer.addLayout(header)
        self.sidebar_scroll = QScrollArea()
        self.sidebar_scroll.setObjectName("sidebarScroll")
        self.sidebar_scroll.setWidgetResizable(True)
        self.sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("sidebarInner")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(16, 0 if batch else 12, 16, 12)
        lay.setSpacing(8)
        self.sidebar_scroll.setWidget(inner)
        outer.addWidget(self.sidebar_scroll, 1)
        if not batch:
            lay.addLayout(header)

        self.combo_printer = combo_type()
        self.combo_printer.setAccessibleName(tr('打印机'))
        printers = [name for name in QPrinterInfo.availablePrinterNames()
                    if name.casefold() != "microsoft print to pdf"]
        default_name = QPrinterInfo.defaultPrinterName()
        if printers:
            self.combo_printer.addItems(printers)
            if default_name in printers:
                self.combo_printer.setCurrentText(default_name)
        else:
            self.combo_printer.setPlaceholderText(tr('未找到可用打印机'))
            self.combo_printer.setToolTip(self.combo_printer.placeholderText())
            self.combo_printer.setEnabled(False)
        self.combo_printer.currentIndexChanged.connect(self._on_printer_changed)
        self.btn_printer_props = QPushButton(tr('属性…'))
        self.btn_printer_props.setObjectName("propsBtn")
        self.btn_printer_props.setAccessibleName(tr('打印机属性'))
        self.btn_printer_props.setToolTip(tr('打开系统打印机属性/首选项（纸盒、纸张介质、打印质量等）'))
        self.btn_printer_props.setEnabled(bool(printers) and winprint.is_supported())
        self.btn_printer_props.clicked.connect(self._open_printer_properties)
        # Even a translated "no printer" placeholder must fit beside Properties.
        self.combo_printer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.btn_printer_props.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred)
        printer_box = QWidget()
        printer_row = QHBoxLayout(printer_box)
        printer_row.setContentsMargins(0, 0, 0, 0)
        printer_row.setSpacing(8)
        printer_row.addWidget(self.combo_printer, 1)
        printer_row.addWidget(self.btn_printer_props)
        lay.addWidget(self._field(tr('打印机'), printer_box))

        self.btn_range_group = QButtonGroup(self)
        self.radio_all = QRadioButton(tr('全部（{p0} 页）', p0=f'{len(self.pages)}'))
        self.radio_all.setChecked(True)
        selected_count = len(self.ws.target_indices()) if self.ws is not None else 0
        self.radio_sel = QRadioButton(tr('已选（{p0} 页）', p0=f'{selected_count}'))
        self.radio_sel.setEnabled(selected_count > 0)
        self.radio_custom = QRadioButton(tr('指定页码'))
        for radio in (self.radio_all, self.radio_sel, self.radio_custom):
            self.btn_range_group.addButton(radio)
        if self.ws is not None and preferred_scope(self.ws.target_indices(), len(self.pages)) == 'selected':
            self.radio_sel.setChecked(True)
        scope = QWidget()
        scope_layout = QVBoxLayout(scope)
        scope_layout.setContentsMargins(0, 0, 0, 0)
        scope_layout.setSpacing(6)
        scope_row = QHBoxLayout()
        scope_row.addWidget(self.radio_all)
        scope_row.addWidget(self.radio_sel)
        scope_row.addStretch()
        scope_layout.addLayout(scope_row)
        range_row = QHBoxLayout()
        range_row.setSpacing(8)
        self.edit_range = QLineEdit()
        self.edit_range.setAccessibleName(tr('打印页码范围'))
        self.edit_range.setPlaceholderText(tr('例如 1-3, 5'))
        self.edit_range.setEnabled(False)
        range_row.addWidget(self.radio_custom)
        range_row.addWidget(self.edit_range, 1)
        scope_layout.addLayout(range_row)
        if self.ws is None:
            for control in (self.radio_all, self.radio_sel, self.radio_custom, self.edit_range):
                control.hide()
        self.combo_page_subset = combo_type()
        self.combo_page_subset.setAccessibleName(tr('奇偶页筛选'))
        for text, value in ((tr('全部页'), "all"), (tr('仅奇数页'), "odd"), (tr('仅偶数页'), "even")):
            self.combo_page_subset.addItem(text, value)
        self.combo_page_subset.setToolTip(
            tr('按每份 PDF 的页码筛选。') if self.ws is None else
            tr('在所选范围内，按当前文档从 1 开始的页码筛选，不按纸张正反面筛选。'))
        scope_layout.addWidget(self.combo_page_subset)
        self.combo_page_subset.currentIndexChanged.connect(self._refresh)
        lay.addWidget(self._field(tr('打印范围'), scope))
        self.label_range_error = QLabel("")
        self.label_range_error.setWordWrap(True)
        set_theme_style(self.label_range_error, "color: #DC2626; font-size: 11px;")
        self.label_range_error.hide()
        lay.addWidget(self.label_range_error)
        self.btn_range_group.buttonToggled.connect(self._on_range_mode_changed)
        self.edit_range.textChanged.connect(self._on_custom_range_changed)

        self.combo_paper = combo_type()
        self.combo_paper.setAccessibleName(tr('纸张大小'))
        self.combo_paper.currentIndexChanged.connect(self._on_paper_changed)
        self.combo_orient = _OrientationButtons()
        self.orientation_caption = self._caption(tr('纸张方向'))
        self.orientation_caption.setWordWrap(True)
        self.combo_orient.currentIndexChanged.connect(self._on_paper_changed)
        lay.addWidget(self._field(tr('纸张大小'), self.combo_paper))
        lay.addWidget(self._field(self.orientation_caption, self.combo_orient))

        self.combo_scale = combo_type()
        self.combo_scale.setAccessibleName(tr('页面缩放'))
        self.combo_scale.addItem(tr('适合纸张'), "fit")
        self.combo_scale.addItem(tr('缩小过大页面'), "shrink")
        self.combo_scale.addItem(tr('实际大小（100%）'), "actual")
        self.combo_scale.addItem(tr('自定义比例'), "custom")
        self.combo_scale.setToolTip(tr('“适合纸张”会等比放大或缩小页面，使整页落在可打印区域内。多页排列时按每个格子的大小计算。'))
        self.combo_scale.currentIndexChanged.connect(self._refresh)
        self.spin_scale = ClearSpinBox()
        self.spin_scale.setAccessibleName(tr('自定义比例'))
        self.spin_scale.setRange(1, MAX_SCALE_PERCENT)
        self.spin_scale.setSuffix('%')
        self.spin_scale.setValue(100)
        self.spin_scale.valueChanged.connect(self._refresh)
        scale_controls = QWidget()
        scale_row = QHBoxLayout(scale_controls)
        scale_row.setContentsMargins(0, 0, 0, 0)
        scale_row.setSpacing(10)
        scale_row.addWidget(self.combo_scale, 1)
        scale_row.addWidget(self.spin_scale)
        self.scale_field = self._field(tr('页面缩放'), scale_controls)
        lay.addWidget(self.scale_field)
        self.label_scale_hint = QLabel(tr('保持原始尺寸；超出可打印区域的部分不会打印，请核对预览。'))
        self.label_scale_hint.setWordWrap(True)
        set_theme_style(self.label_scale_hint, "color: #92400E; font-size: 11px;")
        self.label_scale_hint.hide()
        lay.addWidget(self.label_scale_hint)

        self.combo_color = combo_type()
        self.combo_color.setAccessibleName(tr('颜色模式'))
        self.combo_color.addItem(tr('彩色'), "color")
        self.combo_color.addItem(tr('灰度（黑白）'), "grayscale")
        self.combo_color.currentIndexChanged.connect(self._refresh)
        self.spin_copies = ClearSpinBox()
        self.spin_copies.setAccessibleName(tr('打印份数'))
        self.spin_copies.setRange(1, 999)
        self.spin_copies.setValue(1)
        self.spin_copies.valueChanged.connect(self._refresh)
        count_row = QHBoxLayout()
        count_row.setSpacing(10)
        count_row.addWidget(self._field(tr('颜色模式'), self.combo_color), 1)
        count_row.addWidget(self._field(tr('打印份数'), self.spin_copies), 1)
        lay.addLayout(count_row)

        self.combo_layout = combo_type()
        self.combo_layout.setAccessibleName(tr('打印排版方式'))
        self.combo_layout.addItem(tr('普通打印'), "normal")
        self.combo_layout.addItem(tr('小册子（对折）'), "booklet")
        self.combo_layout.currentIndexChanged.connect(self._refresh)
        self.label_nup = self._caption(tr('每面排列'))
        self.combo_nup = combo_type()
        self.combo_nup.setAccessibleName(tr('每面页数与排列方式'))
        layouts = [(tr('1 页'), 1, "horizontal"), (tr('2 页（左右）'), 2, "horizontal"),
                   (tr('2 页（上下）'), 2, "vertical"), (tr('4 页'), 4, "horizontal"),
                   (tr('6 页'), 6, "horizontal"), (tr('9 页'), 9, "horizontal"), (tr('16 页'), 16, "horizontal")]
        for text, count, shape in layouts:
            self.combo_nup.addItem(text, count)
            self.combo_nup.setItemData(self.combo_nup.count() - 1, shape, Qt.ItemDataRole.UserRole + 1)
        self.combo_nup.setToolTip(tr('上下两页适合纵向纸张，左右两页适合横向纸张。'))
        self.combo_nup.currentIndexChanged.connect(self._refresh)
        self.nup_field = self._field(self.label_nup, self.combo_nup)
        layout_row = QHBoxLayout()
        layout_row.setSpacing(10)
        layout_row.addWidget(self._field(tr('排版方式'), self.combo_layout), 1)
        layout_row.addWidget(self.nup_field, 1)
        lay.addLayout(layout_row)

        self.booklet_controls = QWidget()
        booklet_layout = QVBoxLayout(self.booklet_controls)
        booklet_layout.setContentsMargins(0, 0, 0, 0)
        booklet_layout.setSpacing(8)
        note = QLabel(tr('每面两页，自动编排对折后的页序。'))
        note.setWordWrap(True)
        booklet_layout.addWidget(note)
        self.combo_booklet_binding = combo_type()
        self.combo_booklet_binding.setAccessibleName(tr('装订方向'))
        self.combo_booklet_binding.addItem(tr('左侧装订'), "left")
        self.combo_booklet_binding.addItem(tr('右侧装订'), "right")
        self.combo_booklet_binding.currentIndexChanged.connect(self._refresh)
        booklet_layout.addWidget(self._field(tr('装订方向'), self.combo_booklet_binding))
        self.combo_booklet_sides = combo_type()
        self.combo_booklet_sides.setAccessibleName(tr('小册子打印面'))
        self.combo_booklet_sides.addItem(tr('双面（自动双面打印机）'), "both")
        self.combo_booklet_sides.addItem(tr('仅正面（手动双面第 1 步）'), "front")
        self.combo_booklet_sides.addItem(tr('仅反面（手动双面第 2 步）'), "back")
        self.combo_booklet_sides.currentIndexChanged.connect(self._refresh)
        booklet_layout.addWidget(self._field(tr('本次打印'), self.combo_booklet_sides))
        self.booklet_controls.hide()
        lay.addWidget(self.booklet_controls)

        self.label_sides = self._caption(tr('纸张面数'))
        self.btn_duplex_group = QButtonGroup(self)
        self.radio_single = QRadioButton(tr('单面') if batch else tr('单面打印'))
        self.radio_single.setChecked(True)
        self.radio_double = QRadioButton(tr('双面') if batch else tr('双面打印'))
        sides = QWidget()
        sides_layout = QHBoxLayout(sides)
        sides_layout.setContentsMargins(0, 0, 0, 0)
        for radio in (self.radio_single, self.radio_double):
            self.btn_duplex_group.addButton(radio)
            sides_layout.addWidget(radio)
        sides_layout.addStretch()
        self._choice_rows = ((scope_row, self.radio_all, self.radio_sel),
                             (sides_layout, self.radio_single, self.radio_double))
        self._sidebar_viewport = self.sidebar_scroll.viewport()
        self._sidebar_viewport.installEventFilter(self)
        self.sides_field = self._field(self.label_sides, sides)
        lay.addWidget(self.sides_field)
        self.combo_duplex_mode = combo_type()
        self.combo_duplex_mode.setAccessibleName(tr('双面装订边'))
        self.combo_duplex_mode.addItem(tr('沿长边装订'), "long_edge")
        self.combo_duplex_mode.addItem(tr('沿短边装订'), "short_edge")
        self.combo_duplex_mode.setEnabled(False)
        self.combo_duplex_mode.currentIndexChanged.connect(self._on_duplex_changed)
        self.duplex_field = self._field(tr('双面装订'), self.combo_duplex_mode)
        lay.addWidget(self.duplex_field)
        self.radio_double.clicked.connect(self._reveal_binding)
        self.check_manual = QCheckBox(tr('手动双面'))
        self.check_manual.toggled.connect(self._refresh)
        self.check_manual.clicked.connect(self._reveal_binding)
        lay.addWidget(self.check_manual)
        self.manual_order = QWidget()
        order = QHBoxLayout(self.manual_order)
        order.setContentsMargins(0, 0, 0, 0)
        self.reverse_front = QCheckBox(tr('正面逆序'))
        self.reverse_back = QCheckBox(tr('背面逆序'))
        self.reverse_back.setChecked(True)
        for control in (self.reverse_front, self.reverse_back):
            control.toggled.connect(self._refresh)
            order.addWidget(control)
        lay.addWidget(self.manual_order)
        self._choice_rows += ((order, self.reverse_front, self.reverse_back),)

        self.label_duplex_warn = QLabel("")
        self.label_duplex_warn.setWordWrap(True)
        set_theme_style(self.label_duplex_warn,
            "background: #FFFBEB; border: 1px solid #FDE68A; border-radius: 6px;"
            "padding: 7px 9px; color: #92400E; font-size: 11px;")
        self.label_duplex_warn.hide()
        lay.addWidget(self.label_duplex_warn)

        self.advanced_toggle = QToolButton()
        self.advanced_toggle.setText(tr('更多设置'))
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.advanced_toggle.setAccessibleName(tr('展开更多打印设置'))
        lay.addWidget(self.advanced_toggle)
        self.advanced = QWidget()
        advanced_layout = QVBoxLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(10)
        self.combo_margin = combo_type()
        self.combo_margin.setAccessibleName(tr('页边距'))
        for text, value in MARGIN_PRESETS:
            self.combo_margin.addItem(tr(text), value)
        self.combo_margin.currentIndexChanged.connect(self._on_paper_changed)
        advanced_layout.addWidget(self._field(tr('页边距'), self.combo_margin))
        self.combo_cell_order = combo_type()
        self.combo_cell_order.setAccessibleName(tr('多页填充顺序'))
        self.combo_cell_order.addItem(tr('先横向，再纵向'), "row")
        self.combo_cell_order.addItem(tr('先纵向，再横向'), "column")
        self.combo_cell_order.currentIndexChanged.connect(self._refresh)
        self.cell_order_field = self._field(tr('填充顺序'), self.combo_cell_order)
        advanced_layout.addWidget(self.cell_order_field)
        self.check_borders = QCheckBox(tr('显示页面边框'))
        self.check_reverse = QCheckBox()
        self.check_borders.toggled.connect(self._refresh)
        self.check_reverse.toggled.connect(self._refresh)
        advanced_layout.addWidget(self.check_borders)
        advanced_layout.addWidget(self.check_reverse)
        self.advanced.hide()
        lay.addWidget(self.advanced)
        self.advanced_toggle.toggled.connect(self.advanced.setVisible)
        self.advanced_toggle.toggled.connect(lambda expanded: self.advanced_toggle.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow))
        self.advanced_toggle.toggled.connect(lambda expanded: self.advanced_toggle.setAccessibleName(
            tr('收起更多打印设置') if expanded else tr('展开更多打印设置')))

        self.btn_duplex_group.buttonToggled.connect(self._on_duplex_changed)
        lay.addStretch(1)
        self._wheel_controls = set(inner.findChildren(QComboBox) + inner.findChildren(QSpinBox))
        for control in self._wheel_controls:
            control.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            control.installEventFilter(self)

        if not batch:
            actions = self._build_print_actions()
            actions.setContentsMargins(16, 8, 16, 16)
            outer.addLayout(actions)
        return sidebar

    def _build_print_actions(self) -> QHBoxLayout:
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_cancel = QPushButton(tr('取消'))
        btn_cancel.setObjectName("secondaryBtn")
        btn_cancel.clicked.connect(self.reject)
        self.btn_print = QPushButton(tr('打印'))
        self.btn_print.setObjectName("primaryBtn")
        self.btn_print.clicked.connect(self.do_print)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(self.btn_print)
        return btn_row

    def _caption(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setWordWrap(self.ws is None)
        set_theme_style(label, "font-size: 12px; font-weight: 500; color: #4D6B67;")
        return label

    def _field(self, caption: str | QLabel, control: QWidget) -> QWidget:
        field = QWidget()
        layout = QVBoxLayout(field)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self._caption(caption) if isinstance(caption, str) else caption)
        layout.addWidget(control)
        return field

    # ---- 交互 ----

    def _fit_choice_rows(self):
        margins = self.sidebar_scroll.widget().layout().contentsMargins()
        available = self._sidebar_viewport.width() - margins.left() - margins.right()
        self.combo_color.setMinimumHeight(self.spin_copies.sizeHint().height())
        self.combo_scale.setMinimumHeight(self.spin_scale.sizeHint().height())
        if self._allow_append:
            header, title = self._batch_heading
            button = self.btn_batch_add
            width = button.sizeHint().width() - button.fontMetrics().horizontalAdvance(button.text())
            width += button.fontMetrics().horizontalAdvance(button.accessibleName())
            needed = title.sizeHint().width() + width + header.spacing()
            stacked = needed > self.batch_list.width()
            header.setDirection(QHBoxLayout.Direction.TopToBottom if stacked else QHBoxLayout.Direction.LeftToRight)
            header.setAlignment(button, Qt.AlignmentFlag(0) if stacked else Qt.AlignmentFlag.AlignRight)
        for row, first, second in self._choice_rows:
            width = first.sizeHint().width() + second.sizeHint().width() + row.spacing()
            row.setDirection(QHBoxLayout.Direction.TopToBottom if width > available
                             else QHBoxLayout.Direction.LeftToRight)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt 回调
        if event.type() == QEvent.Type.Resize:
            if obj is getattr(self, "_sidebar_viewport", None):
                self._fit_choice_rows()
            elif obj is getattr(self, "settings_title", None):
                obj.setText(obj.fontMetrics().elidedText(obj.toolTip(), Qt.TextElideMode.ElideRight, obj.width()))
            elif obj is getattr(self, "label_preview_file", None):
                self._update_batch_preview_title()
            elif isinstance(self.scroll, QScrollArea) and obj is self.scroll.viewport():
                if self.isVisible() and self._auto_fit:
                    self._fit_window()
        if event.type() == QEvent.Type.Wheel and obj in getattr(self, "_wheel_controls", ()):
            if isinstance(obj, QComboBox) and obj.view().isVisible():
                return super().eventFilter(obj, event)
            viewport = self.sidebar_scroll.viewport()
            forwarded = QWheelEvent(
                QPointF(viewport.mapFromGlobal(event.globalPosition().toPoint())), event.globalPosition(),
                event.pixelDelta(), event.angleDelta(), event.buttons(), event.modifiers(),
                event.phase(), event.inverted(), device=event.pointingDevice(),
            )
            QApplication.sendEvent(viewport, forwarded)
            return True
        return super().eventFilter(obj, event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 回调
        super().showEvent(event)
        self._fit_choice_rows()
        if self._batch_read_on_show:
            self._batch_read_on_show = False
            self._read_batch_files(range(len(self._batch_files)))
        if getattr(self, "_auto_fit", False):
            self._fit_window()
            if hasattr(self, "btn_fit"):
                self.btn_fit.setChecked(True)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 回调
        super().resizeEvent(event)
        if getattr(self, "_auto_fit", False) and self.isVisible():
            self._fit_window()

    def _on_fit_clicked(self) -> None:
        self._auto_fit = True
        if hasattr(self, "btn_fit"):
            self.btn_fit.setChecked(True)
        self._fit_window()

    def _on_zoom_steps(self, steps: int) -> None:
        if steps > 0:
            self._zoom_in()
        else:
            self._zoom_out()

    def _zoom_in(self) -> None:
        self._auto_fit = False
        if hasattr(self, "btn_fit"):
            self.btn_fit.setChecked(False)
        self.canvas.set_scale(self.canvas.scale * 1.25)
        self.scroll.verticalScrollBar().setValue(self.canvas.sheet_top(self._sheet_index))
        self._update_sheet_counter()

    def _zoom_out(self) -> None:
        self._auto_fit = False
        if hasattr(self, "btn_fit"):
            self.btn_fit.setChecked(False)
        self.canvas.set_scale(self.canvas.scale / 1.25)
        self.scroll.verticalScrollBar().setValue(self.canvas.sheet_top(self._sheet_index))
        self._update_sheet_counter()

    def _fit_window(self) -> None:
        viewport = self.scroll.viewport().size()
        if len(self.canvas.sheets) > 1 and not self.scroll.verticalScrollBar().isVisible():
            # 多张纸刚好跨过竖条阈值时，预留其宽度以免适配与滚动条相互追逐。
            viewport.setWidth(max(1, viewport.width() - self.scroll.verticalScrollBar().sizeHint().width()))
        self.canvas.set_scale(self.canvas.fit_scale(viewport))
        self.scroll.verticalScrollBar().setValue(self.canvas.sheet_top(self._sheet_index))
        self._update_sheet_counter()

    def _prev_sheet(self) -> None:
        self._goto_sheet(self._sheet_index - 1)

    def _next_sheet(self) -> None:
        self._goto_sheet(self._sheet_index + 1)

    def _goto_sheet(self, index: int) -> None:
        total = len(self.canvas.sheets)
        if total == 0:
            return
        index = max(0, min(index, total - 1))
        self.scroll.verticalScrollBar().setValue(self.canvas.sheet_top(index))
        self._set_sheet_counter(index)

    def _update_sheet_counter(self) -> None:
        """以视口中线所在的那张纸为「当前」，滚到底时计数不会停在上一张。"""
        middle = self.scroll.verticalScrollBar().value() + self.scroll.viewport().height() // 2
        self._set_sheet_counter(self.canvas.sheet_at(middle))

    def _collect_directions(self, sheets):
        for sheet in sheets:
            self._directions.update((sheet.front_portrait, sheet.back_portrait))
            if len(self._directions) == 2:
                break

    def _set_sheet_counter(self, index: int) -> None:
        total = len(self.canvas.sheets)
        self._sheet_index = max(0, min(index, total - 1)) if total else 0
        current = self._sheet_index + 1 if total else 0
        self.label_sheet.setText(
            tr('第 {p0} / {p1} 张纸', p0=f'{current}', p1=f'{total}') if total else tr('没有可打印的纸张')
        )
        self.btn_prev.setEnabled(current > 1)
        self.btn_next.setEnabled(0 < current < total)
        caption = tr('纸张方向')
        if total and self.combo_orient.currentData() == 'auto':
            sheet = self.canvas.sheets[self._sheet_index]
            if not sheet.mixed and len(self._directions) > 1:
                caption += ' · ' + tr('横竖混排')
            front = tr('纵向') if sheet.front_portrait else tr('横向')
            if sheet.mixed:
                back = tr('纵向') if sheet.back_portrait else tr('横向')
                caption += ' · ' + tr('正面{p0}，背面{p1}', p0=front, p1=back)
            else:
                caption += ' · ' + tr('当前{p0}', p0=front)
        self.orientation_caption.setText(caption)

    def _active_devmode(self) -> bytes | None:
        name = self.combo_printer.currentText()
        if self._devmode and name and self._devmode_printer == name:
            return self._devmode
        return None

    def _clear_devmode(self) -> None:
        self._devmode = None
        self._devmode_printer = ""
        self._driver_paper_label = ""
        self._geometry_cache.clear()

    def _on_printer_changed(self) -> None:
        if self.combo_printer.currentIndex() >= 0:
            self.combo_printer.setToolTip("")
        self._configure_printer()
        self._refresh()

    def _configure_printer(self) -> None:
        name = self.combo_printer.currentText()
        if name != self._devmode_printer:
            self._clear_devmode()
        if name:
            self.printer.setPrinterName(name)
        self._reload_papers()

    def _set_driver_paper_item(self, label: str, tooltip: str = "") -> None:
        self._driver_paper_label = label
        index = self.combo_paper.findData(None)
        if index >= 0:
            self.combo_paper.setItemText(index, label)
            if tooltip:
                self.combo_paper.setItemData(index, tooltip, Qt.ItemDataRole.ToolTipRole)
            self.combo_paper.setCurrentIndex(index)
        else:
            self.combo_paper.addItem(label, None)
            index = self.combo_paper.count() - 1
            if tooltip:
                self.combo_paper.setItemData(index, tooltip, Qt.ItemDataRole.ToolTipRole)
            self.combo_paper.setCurrentIndex(index)

    def _remove_driver_paper_item(self) -> None:
        self._driver_paper_label = ""
        index = self.combo_paper.findData(None)
        if index >= 0:
            self.combo_paper.removeItem(index)

    def _sync_driver_paper(self, printer_name: str, devmode_bytes: bytes,
                           before: winprint.DevModeInfo, after: winprint.DevModeInfo) -> None:
        custom = QPageSize.PageSizeId.Custom
        pid = QPageSize.id(after.paper_windows_id) if after.paper_windows_id else custom
        width, height = after.paper_width_mm, after.paper_length_mm
        private_form = pid == custom and after.paper_windows_id > 0 and bool(after.form_name)
        if pid == custom or before.paper_windows_id == after.paper_windows_id:
            # Some drivers leave the old paper ID in place. Check the actual size
            # before the preview has a chance to force the old selection back on it.
            if not (width and height) or (pid != custom and _paper_from_mm(width, height) == pid):
                try:
                    width, height = winprint.query_devmode_geometry(printer_name, devmode_bytes, None, 0.0)[:2]
                except (OSError, RuntimeError, ValueError):
                    pass
            measured = _paper_from_mm(width, height)
            if measured == custom and after.paper_width_mm and after.paper_length_mm:
                pid = custom
            elif measured != custom and measured != pid:
                pid = measured
            elif after.form_name and after.form_name != before.form_name:
                index = self.combo_paper.findText(after.form_name, Qt.MatchFlag.MatchFixedString)
                if index >= 0 and self.combo_paper.itemData(index) is not None:
                    pid = self.combo_paper.itemData(index)

        if not private_form and pid != custom and self.combo_paper.findData(pid) >= 0:
            self._remove_driver_paper_item()
            self.combo_paper.setCurrentIndex(self.combo_paper.findData(pid))
            return

        # Preserve unlisted forms and their private driver settings.
        if not private_form and pid != custom:
            size = QPageSize(pid)
            name = size.name()
            mm = size.size(QPageSize.Unit.Millimeter)
            width, height = mm.width(), mm.height()
        else:
            name = after.form_name or tr('驱动纸张')
        if width and height:
            self._set_driver_paper_item(f"{name} ({width:.0f} × {height:.0f} mm)",
                                        f"{width:.0f} × {height:.0f} 毫米")
        elif after.paper_windows_id or after.form_name:
            self._set_driver_paper_item(name, name)

    def _sync_controls_from_devmode(
        self,
        printer_name: str,
        devmode_bytes: bytes,
        before: winprint.DevModeInfo,
        after: winprint.DevModeInfo,
        previous_options: PrintOptions,
    ) -> None:
        controls = (
            self.combo_paper,
            self.combo_orient,
            self.spin_copies,
            self.combo_color,
            self.radio_single,
            self.radio_double,
            self.combo_duplex_mode,
        )
        for control in controls:
            control.blockSignals(True)
        try:
            self._sync_driver_paper(printer_name, devmode_bytes, before, after)

            if after.orientation in ("portrait", "landscape") and (
                previous_options.orientation != "auto" or after.orientation != before.orientation
            ):
                self.combo_orient.setCurrentIndex(self.combo_orient.values.index(after.orientation))

            if after.copies is not None and after.copies >= 1:
                self.spin_copies.setValue(max(1, min(999, after.copies)))

            if (not previous_options.booklet and not previous_options.manual_side
                    and after.duplex in ("none", "long_edge", "short_edge")):
                if after.duplex == "none":
                    self.radio_single.setChecked(True)
                    self.combo_duplex_mode.setEnabled(False)
                else:
                    self.radio_double.setChecked(True)
                    self.combo_duplex_mode.setEnabled(True)
                    index = self.combo_duplex_mode.findData(after.duplex)
                    if index >= 0:
                        self.combo_duplex_mode.setCurrentIndex(index)

            if after.color_mode in ("color", "grayscale"):
                index = self.combo_color.findData(after.color_mode)
                if index >= 0:
                    self.combo_color.setCurrentIndex(index)
        finally:
            for control in controls:
                control.blockSignals(False)

    def _open_printer_properties(self) -> None:
        if self._printing or not winprint.is_supported():
            return
        options = self._collect_options()
        if not options.printer_name:
            return
        paper_win_id, paper_mm = _paper_win_spec(options.paper)
        orient_override = options.orientation if options.orientation in ("portrait", "landscape") else None
        try:
            result = winprint.open_printer_properties(
                options.printer_name,
                hwnd=int(self.winId()),
                devmode_bytes=self._active_devmode(),
                paper_windows_id=paper_win_id,
                paper_size_mm=paper_mm,
                orientation=orient_override,
                copies=options.copies,
                duplex="none" if options.manual_side else options.duplex,
                color_mode=options.color_mode,
            )
        except Exception as exc:
            QMessageBox.warning(self, tr('无法打开打印机属性'), str(exc))
            return
        if result is None:
            return
        new_devmode, before_info, after_info = result
        self._devmode = new_devmode
        self._devmode_printer = options.printer_name
        self._geometry_cache.clear()
        self._sync_controls_from_devmode(options.printer_name, new_devmode, before_info, after_info, options)
        self._refresh()

    def _on_paper_changed(self) -> None:
        self._refresh()

    def _on_duplex_changed(self) -> None:
        is_double = self.radio_double.isChecked()
        self.combo_duplex_mode.setEnabled(is_double)
        self._refresh()

    def _reveal_binding(self) -> None:
        # Let the scroll area recompute its range after the binding row opens.
        QTimer.singleShot(0, self._scroll_to_binding)

    def _scroll_to_binding(self) -> None:
        if self.duplex_field.isVisible():
            target = self.manual_order if self.manual_order.isVisible() else self.check_manual
            self.sidebar_scroll.ensureWidgetVisible(target, 0, 8)

    def _on_range_mode_changed(self) -> None:
        self.edit_range.setEnabled(self.radio_custom.isChecked())
        self.label_range_error.setVisible(False)
        self._refresh()

    def _on_custom_range_changed(self) -> None:
        if self.radio_custom.isChecked():
            self._refresh()

    def _reload_papers(self) -> None:
        """纸张清单跟着打印机走：只列这台机器认的纸，选不出打不了的组合。"""
        wanted = self.combo_paper.currentData()
        info = QPrinterInfo(self.printer)
        sizes = [] if info.isNull() else info.supportedPageSizes()
        ids: list[QPageSize.PageSizeId] = []
        for size in sizes:
            pid = size.id()
            if pid != QPageSize.PageSizeId.Custom and pid not in ids:
                ids.append(pid)
        if not ids:
            ids = list(FALLBACK_PAPERS)
        default_id = None if info.isNull() else info.defaultPageSize().id()

        self.combo_paper.blockSignals(True)
        self.combo_paper.clear()
        for pid in ids:
            size = QPageSize(pid)
            mm = size.size(QPageSize.Unit.Millimeter)
            self.combo_paper.addItem(size.name(), pid)
            self.combo_paper.setItemData(self.combo_paper.count() - 1,
                                        f"{mm.width():.0f} × {mm.height():.0f} 毫米", Qt.ItemDataRole.ToolTipRole)
        target = wanted if wanted in ids else default_id
        index = self.combo_paper.findData(target) if target is not None else -1
        self.combo_paper.setCurrentIndex(index if index >= 0 else 0)
        self.combo_paper.blockSignals(False)

    # ---- 选项与刷新 ----

    def _collect_indices(self) -> list[int]:
        self.label_range_error.setVisible(False)
        if self.radio_all.isChecked():
            indices = list(range(len(self.pages)))
        elif self.radio_sel.isChecked():
            indices = self.ws.target_indices()
            indices = sorted(indices) if indices else list(range(len(self.pages)))
        else:
            text = self.edit_range.text().strip()
            try:
                if not text:
                    raise ValueError(tr("请输入页码范围"))
                indices = parse_page_range(text, len(self.pages))
            except ValueError as exc:
                self.label_range_error.setText(str(exc))
                self.label_range_error.setVisible(True)
                return []
        indices = self._filter_page_subset(indices)
        subset = self.combo_page_subset.currentData()
        if not indices and subset != "all" and (self.ws is not None or self.pages):
            self.label_range_error.setText(tr('所选范围内没有奇数页') if subset == "odd" else tr('所选范围内没有偶数页'))
            self.label_range_error.setVisible(True)
        return indices

    def _filter_page_subset(self, indices) -> list[int]:
        subset = self.combo_page_subset.currentData()
        if subset in ("odd", "even"):
            return [index for index in indices if (index + 1) % 2 == (1 if subset == "odd" else 0)]
        return list(indices)

    def _collect_options(self) -> PrintOptions:
        printer_name = self.combo_printer.currentText()
        booklet = self.combo_layout.currentData() == "booklet"
        orientation = self.combo_orient.currentData() or "auto"
        sides = self.combo_booklet_sides.currentData() or "both"
        if self.radio_single.isChecked():
            duplex = "none"
        else:
            duplex = self.combo_duplex_mode.currentData() or "long_edge"
        if booklet:
            duplex = ("long_edge" if orientation == "portrait" else "short_edge") if sides == "both" else "none"
        manual = not booklet and duplex != "none" and self.check_manual.isChecked()
        custom = not booklet and self.combo_scale.currentData() == 'custom'
        active_devmode = self._active_devmode()
        return PrintOptions(
            printer_name=printer_name,
            duplex=duplex,
            orientation=orientation,
            copies=self.spin_copies.value(),
            page_indices=self._collect_indices(),
            paper=self.combo_paper.currentData(),
            margin_mm=float(self.combo_margin.currentData() or 0.0),
            pages_per_face=2 if booklet else self.combo_nup.currentData() or 1,
            cell_order=self.combo_cell_order.currentData() or "row",
            borders=self.check_borders.isChecked(),
            reverse=not manual and self.check_reverse.isChecked(),
            manual_side='both' if manual else '',
            reverse_front=manual and self.reverse_front.isChecked(),
            reverse_back=manual and self.reverse_back.isChecked(),
            color_mode=self.combo_color.currentData() or "color",
            booklet=booklet,
            booklet_binding=self.combo_booklet_binding.currentData() or "left",
            booklet_sides=sides,
            two_page_layout=("horizontal" if booklet else
                             self.combo_nup.currentData(Qt.ItemDataRole.UserRole + 1) or "horizontal"),
            scale_mode="fit" if booklet else self.combo_scale.currentData() or "fit",
            scale_percent=self.spin_scale.value() if custom else 100,
            devmode_b64=base64.b64encode(active_devmode).decode("ascii") if active_devmode else "",
        )

    def _geometries(self, options: PrintOptions) -> dict[bool, SheetGeometry]:
        """问打印机要纸张尺寸是一趟驱动往返，同一套设置只问一次，输入页码时才不卡。"""
        devmode = self._active_devmode()
        key = (self.printer.printerName(), options.paper, options.margin_mm, devmode or b"")
        cached = self._geometry_cache.get(key)
        if cached is None:
            if devmode and options.printer_name and winprint.is_supported():
                paper_win_id, paper_mm = _paper_win_spec(options.paper)
                try:
                    cached = {
                        True: SheetGeometry(*winprint.query_devmode_geometry(
                            options.printer_name, devmode, True, options.margin_mm,
                            paper_windows_id=paper_win_id, paper_size_mm=paper_mm)),
                        False: SheetGeometry(*winprint.query_devmode_geometry(
                            options.printer_name, devmode, False, options.margin_mm,
                            paper_windows_id=paper_win_id, paper_size_mm=paper_mm)),
                    }
                except Exception:
                    cached = None
            if cached is None:
                cached = {
                    True: apply_sheet_layout(self.printer, options, True),
                    False: apply_sheet_layout(self.printer, options, False),
                }
            self._geometry_cache[key] = cached
        return cached

    def _refresh(self) -> None:
        options = self._collect_options()
        duplex = options.duplex
        is_double = duplex != "none"
        self.label_hint.setVisible(is_double or options.booklet)
        self.booklet_controls.setVisible(options.booklet)
        self.nup_field.setVisible(not options.booklet)
        self.scale_field.setVisible(not options.booklet)
        custom = options.scale_mode == "custom"
        self.spin_scale.setVisible(custom)
        self.label_scale_hint.setText(tr('按原始尺寸缩放，超出可打印区域的部分会被裁掉。') if custom else
                                     tr('保持原始尺寸；超出可打印区域的部分不会打印，请核对预览。'))
        self.label_scale_hint.setVisible(options.scale_mode in ("actual", "custom"))
        self.sides_field.setVisible(not options.booklet)
        self.duplex_field.setVisible(is_double and not options.booklet)
        self.check_manual.setVisible(is_double and not options.booklet)
        self.manual_order.setVisible(bool(options.manual_side))
        self.check_reverse.setVisible(not options.manual_side)
        for widget in (self.label_nup, self.combo_nup, self.label_sides, self.radio_single,
                       self.radio_double, self.combo_duplex_mode):
            widget.setVisible(not options.booklet)
        reverse_hint = tr('按相反纸张顺序打印') if options.booklet else tr('按相反页序打印')
        self.check_reverse.setText(tr('反转纸序') if options.booklet else tr('反转页序'))
        self.check_reverse.setToolTip(reverse_hint)

        geometries = self._geometries(options)
        sheets = build_sheets(self.pages, options, self.store)
        preview_duplex = ("long_edge" if options.orientation == "portrait" else "short_edge") if options.booklet else duplex
        self._directions = set()
        self._collect_directions(sheets)
        self.canvas.set_data(self.pages, sheets, geometries, preview_duplex, options)
        self.cell_order_field.setVisible(options.pages_per_face > 2 and not options.booklet)
        self.combo_cell_order.setVisible(options.pages_per_face > 2 and not options.booklet)
        self.check_borders.setVisible(options.pages_per_face > 1)
        if getattr(self, "_auto_fit", False) and self.isVisible():
            self._fit_window()

        self.btn_printer_props.setEnabled(bool(options.printer_name) and winprint.is_supported() and not self._printing)
        if self.ws is None:
            self._update_batch_controls(options, sheets)
        else:
            self._update_print_summary(options, sheets, geometries)
            self.btn_print.setEnabled(bool(options.printer_name) and bool(sheets) and not self._printing)
        if self.combo_paper.currentIndex() < 0:
            self.btn_print.setEnabled(False)
        else:
            self.combo_paper.setToolTip("")
        self._update_hint()
        self._update_duplex_warning(options)
        self._update_sheet_counter()

    def _update_print_summary(self, options, sheets, geometries) -> None:
        pages_n = len(options.page_indices)
        sheets_n = len(sheets)
        if sheets_n:
            sides = tr('双面打印') if options.duplex != "none" else tr('单面打印')
            if options.manual_side:
                sides = tr('手动双面')
            if options.booklet and options.booklet_sides != 'both':
                sides = tr('仅正面') if options.booklet_sides == 'front' else tr('仅反面')
            self.print_total.setText(tr('共 {p0} 张纸 · {p1} 份 · {p2}',
                                        p0=sheets_n * options.copies, p1=options.copies, p2=sides))
            text = f"{pages_n} 页内容 → 需要 {sheets_n} 张纸"
            single_sheets = math.ceil(pages_n / options.pages_per_face)
            if options.booklet:
                blank = -pages_n % 4
                text += f"（小册子，补 {blank} 个空白页）"
                if options.booklet_sides != "both":
                    text += " · 本次仅打印" + ("正面" if options.booklet_sides == "front" else "反面")
            elif options.duplex != "none" and single_sheets > sheets_n:
                text += f"（双面，比单面省 {single_sheets - sheets_n} 张）"
            if options.copies > 1:
                text += f" × {options.copies} 份 = {sheets_n * options.copies} 张"
            geometry = geometries[sheets[0].front_portrait]
            paper = (QPageSize(options.paper).name() if options.paper is not None
                     else (self._driver_paper_label or "当前纸张"))
            direction = ("自动方向" if options.orientation == "auto" and options.pages_per_face == 1
                         else "纵向" if sheets[0].front_portrait else "横向")
            text += f" · {direction} {paper}"
            if options.pages_per_face == 2 and not options.booklet:
                text += " · 上下两页" if options.two_page_layout == "vertical" else " · 左右两页"
            scaling = {"shrink": "小页面不放大，过大页面缩小", "fit": "适合纸张", "actual": "实际大小（100%）",
                       "custom": f"{options.scale_percent}%"}
            text += f" · 实际页边距 {geometry.left:.1f} 毫米 · {scaling[options.scale_mode]}"
            if (options.devmode_b64 and winprint.is_supported()
                    and self.printer.outputFormat() == QPrinter.OutputFormat.NativeFormat):
                text += " · 已应用打印机属性"
        else:
            self.print_total.clear()
            text = "还没有选定要打印的页面"
        self.label_summary.setText(text)

    def _update_hint(self) -> None:
        options = self._collect_options()
        if options.manual_side:
            self.label_hint.setText(tr('每份先印正面，翻纸并确认后再印背面。逆序只改变纸张顺序，建议先试印两张。'))
            return
        if options.booklet:
            text = "绿色虚线是对折线。打印后按纸张顺序叠放、对折，沿折线装订。"
            if options.booklet_sides == "both":
                text += " 自动双面使用" + ("纵向长边翻转。" if options.orientation == "portrait" else "横向短边翻转。")
            else:
                text += " 先打正面，按打印机进纸方式放回纸张，再选仅反面；必要时勾选相反纸张顺序。请先少量试打。"
            self.label_hint.setText(text)
            return
        duplex = "none" if self.radio_single.isChecked() else (
            self.combo_duplex_mode.currentData() or "long_edge"
        )
        if duplex == "none":
            return
        mixed = any(sheet.mixed for sheet in self.canvas.sheets)
        axes = set()
        for sheet in self.canvas.sheets:
            axes.add(binding_flip_axis(duplex, sheet.front_portrait))
            if sheet.back is not None:
                axes.add(binding_flip_axis(duplex, sheet.back_portrait))
        axes.discard("")
        if axes == {"lr"}:
            how = "左右翻开（像翻书）"
        elif axes == {"ud"}:
            how = "上下翻开（像翻日历）"
        else:
            how = "竖版左右翻（像翻书）、横版上下翻（像翻日历）"
        text = f"打出来后按{how}，正反两面字都朝上。绿色虚线是装订边。"
        if mixed:
            text += " 同一张纸一面横一面竖时，翻面后把纸转 90° 再看背面。"
        self.label_hint.setText(text)

    def _update_duplex_warning(self, options: PrintOptions) -> None:
        if options.manual_side or options.duplex == "none" or not options.printer_name:
            self.label_duplex_warn.setVisible(False)
            return
        info = QPrinterInfo.printerInfo(options.printer_name)
        supported = [] if info.isNull() else info.supportedDuplexModes()
        mode = DUPLEX_MODES.get(options.duplex)
        if supported and mode not in supported:
            self.label_duplex_warn.setText(
                tr('「{p0}」没有报告支持所选的双面装订方式。请检查打印机驱动中的双面设置，或改选单面打印。', p0=options.printer_name)
            )
            self.label_duplex_warn.setVisible(True)
        else:
            self.label_duplex_warn.setVisible(False)

    def _confirm_manual_turn(self, pages, options, name) -> bool:
        """The driver reports queue submission only. Wait for the person at the printer."""
        sheets = build_sheets(pages, options, self.store)
        paired = [s for s in sheets if s.back is not None]
        if not paired:
            return False
        first, last = (paired[-1], paired[0]) if options.reverse_back else (paired[0], paired[-1])
        lines = [tr('等正面全部出纸后，再放回纸张。')]
        if len(sheets) != len(paired):
            lines.append(tr('先取出正面从第 {p0} 页开始的那张纸，背面留白。', p0=sheets[-1].front + 1))
        lines.append(tr('沿长边翻纸。按纸盒标记放回，让打印机印在空白面上。') if options.duplex == 'long_edge'
                     else tr('沿短边翻纸。按纸盒标记放回，让打印机印在空白面上。'))
        if len(paired) > 1:
            lines.append(tr('放回 {p0} 张。先送入正面从第 {p1} 页开始的纸，最后送入从第 {p2} 页开始的纸。',
                            p0=len(paired), p1=first.front + 1, p2=last.front + 1))
        box = QMessageBox(self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle(tr('手动双面'))
        box.setText(name or tr('手动双面'))
        box.setInformativeText('\n\n'.join(lines))
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        proceed = box.addButton(tr('已放好，打印背面'), QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        confirmed = box.clickedButton() is proceed
        box.deleteLater()
        return confirmed

    def _print_manual(self, pages, options, name):
        from app.pdfworker import print_pdf

        def send(side):
            job = replace(options, copies=1, manual_side=side)

            def work(progress, cancelled):
                print_pdf(self.store, pages, job, doc_name=name, progress_callback=progress, cancel=cancelled)

            run_operation(self, tr('仅正面') if side == 'front' else tr('仅反面'),
                          work, cancellable=True, show_delay_ms=0)

        # Do not rely on driver collation. Each file and copy has its own paper stack.
        has_backs = len(options.page_indices) > options.pages_per_face
        for copy in range(options.copies):
            send('front')
            if has_backs:
                title = f'{name} · {copy + 1}/{options.copies}' if options.copies > 1 else name
                if not self._confirm_manual_turn(pages, options, title):
                    raise OperationCancelled(tr('已取消打印'))
                send('back')

    def _confirm_resubmit(self, names):
        return QMessageBox.question(
            self, tr('重新提交打印'),
            tr('请先在打印队列中核对以下文件。是否重新提交？\n{p0}', p0="\n".join(names)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def do_print(self) -> None:
        if self._printing or self.combo_paper.currentIndex() < 0:
            return
        options = self._collect_options()
        if self.ws is None:
            self._print_batch(options)
            return
        if not options.page_indices:
            QMessageBox.warning(self, tr('没有可打印的页面'), tr('请指定有效的打印页码范围。'))
            return
        if not options.printer_name:
            QMessageBox.warning(self, tr('没有可用的打印机'), tr('请先连接或安装打印机。保存 PDF 请使用“文件 → 另存为”。'))
            return
        name = os.path.basename(self.ws.path or APP_NAME)
        if self._manual_interrupted and not self._confirm_resubmit([name]):
            return
        self._printing = True
        self.btn_printer_props.setEnabled(False)
        self.btn_print.setEnabled(False)
        self.canvas.pause_rendering()
        pages = list(self.pages)

        def work(progress, cancelled):
            from app.pdfworker import print_pdf
            print_pdf(self.store, pages, options, progress_callback=progress, cancel=cancelled)

        try:
            if options.manual_side:
                self._manual_interrupted = True
                self._print_manual(pages, options, name)
                self._manual_interrupted = False
            else:
                run_operation(self, tr('发送打印任务'), work, cancellable=True, show_delay_ms=0)
            self._print_submitted()
            self.accept()
        except OperationCancelled:
            QMessageBox.information(self, tr('已取消打印'), tr('已请求停止发送。已经交给打印机的页面可能仍会打印，可在系统打印队列中取消。'))
        except Exception as exc:
            QMessageBox.critical(self, tr('打印失败'), tr('发送打印任务时出错：{p0}\n\n任务可能已经部分发送，请检查系统打印队列后再重试。', p0=f'{exc}'))
        finally:
            self._printing = False
            if self.result() != QDialog.DialogCode.Accepted:
                self.canvas.resume_rendering()
                self._refresh()

    def _print_batch(self, options: PrintOptions) -> None:
        if not self.btn_print.isEnabled():
            return
        jobs = self._batch_jobs(options)
        retry_names = [file.name for file, _ in jobs if file.submission == "interrupted"]
        if retry_names and not self._confirm_resubmit(retry_names):
            return

        self._printing = True
        self.btn_print.setEnabled(False)
        self.btn_printer_props.setEnabled(False)
        self.canvas.pause_rendering()
        submitted = []
        in_flight = None

        def work(progress, cancelled):
            from app.pdfworker import print_pdf

            nonlocal in_flight
            for index, (file, job) in enumerate(jobs, 1):
                check_cancel(cancelled)
                in_flight = file
                stage = tr('文件 {p0} / {p1}', p0=index, p1=len(jobs))
                title = f"{stage} · {file.name}"
                progress(index - 1, len(jobs), title)

                def report(_current, _total, message):
                    progress(index - 1, len(jobs), f"{title}\n{message}")

                print_pdf(self.store, file.pages, job, doc_name=file.name, progress_callback=report, cancel=cancelled)
                submitted.append(file)
                in_flight = None
                progress(index, len(jobs), title)

        try:
            if options.manual_side:
                for file, job in jobs:
                    in_flight = file
                    self._print_manual(file.pages, job, file.name)
                    submitted.append(file)
                    in_flight = None
            else:
                run_operation(self, tr('发送打印任务'), work, cancellable=True, show_delay_ms=0)
            self._print_submitted()
        except Exception as exc:
            for file in submitted:
                file.submission = "submitted"
            if in_flight is not None:
                in_flight.submission = "interrupted"
            self._printing = False
            self.canvas.resume_rendering()
            self._refresh()
            message = tr('已提交 {p0} 个文件，{p1} 个待发送。',
                         p0=sum(file.submission == "submitted" for file in self._batch_files),
                         p1=sum(not file.submission for file, _ in jobs))
            if in_flight is not None:
                message += "\n" + tr('请在打印队列中核对「{p0}」的提交状态。', p0=in_flight.name)
            if isinstance(exc, OperationCancelled):
                QMessageBox.information(self, tr('已取消打印'), message)
            else:
                QMessageBox.warning(self, tr('打印失败'), f"{message}\n\n{exc}")
        else:
            self._printing = False
            self.accept()

    def done(self, result: int) -> None:
        if self.ws is None:
            self.canvas.pause_rendering()
            self.store.close_all()
        super().done(result)

    def reject(self) -> None:
        if self._printing:
            dialog = getattr(self, "_task_dialog", None)
            if dialog is not None:
                dialog.request_cancel()
            return
        if self._batch_reader is not None:
            self._close_after_batch_read = True
            self._batch_reader.cancel_event.set()
            self.label_batch_info.setText(tr('取消中'))
            return
        self.canvas.pause_rendering()
        super().reject()

    def closeEvent(self, event) -> None:
        if self._printing or self._batch_reader is not None:
            self.reject()
            event.ignore()
            return
        self.canvas.pause_rendering()
        super().closeEvent(event)

    def _reusable_choices(self) -> dict[str, QComboBox]:
        # 保存控件本身的选项，避免小册子强制使用的缩放、排列和装订覆盖普通打印。
        return {
            "scale_mode": self.combo_scale,
            "color_mode": self.combo_color,
            "layout": self.combo_layout,
            "booklet_binding": self.combo_booklet_binding,
            "duplex_mode": self.combo_duplex_mode,
            "margin_mm": self.combo_margin,
            "cell_order": self.combo_cell_order,
        }

    def _print_submitted(self) -> None:
        # 只保留可跨文档复用的选择。份数、页码、奇偶页、手动分面和驱动私有数据仅本次有效。
        values = {key: combo.currentData() for key, combo in self._reusable_choices().items()}
        paper = self.combo_paper.currentData()
        values.update(
            printer_name=self.combo_printer.currentText(),
            paper=paper.name if paper is not None else None,
            orientation=self.combo_orient.currentData(),
            pages_per_face=self.combo_nup.currentData(),
            two_page_layout=self.combo_nup.currentData(Qt.ItemDataRole.UserRole + 1),
            double_sided=self.radio_double.isChecked(),
            manual=self.check_manual.isChecked(),
            reverse_front=self.reverse_front.isChecked(),
            reverse_back=self.reverse_back.isChecked(),
            scale_percent=self.spin_scale.value(),
            borders=self.check_borders.isChecked(),
            reverse=self.check_reverse.isChecked(),
        )
        # 队列已接收任务，偏好写入失败不能让用户以为需要重新打印。
        try:
            saved = save_preferences(preferences(), {PRINT_SETTINGS_KEY: json.dumps(values, ensure_ascii=False)})
        except (OSError, RuntimeError, TypeError, ValueError):
            saved = False
        if not saved:
            QMessageBox.information(self, tr('设置未保存'), tr('打印任务已提交，但未能保存打印设置。无需重复打印。'))

    def _restore_print_settings(self) -> None:
        try:
            settings = preferences()
            settings.sync()
            values = json.loads(settings.value(PRINT_SETTINGS_KEY, '{}', type=str))
        except (OSError, RuntimeError, TypeError, ValueError):
            values = {}
        if not isinstance(values, dict) or not values:
            self._on_printer_changed()
            return
        name = values.get("printer_name")
        if isinstance(name, str) and name and self.combo_printer.count():
            index = self.combo_printer.findText(name)
            with QSignalBlocker(self.combo_printer):
                if index < 0:
                    # 不把原本发往其他设备的文档静默改发到系统默认打印机。
                    self.combo_printer.setPlaceholderText(tr('请重新选择打印机'))
                    self.combo_printer.setToolTip(tr('上次的打印机不可用，请重新选择。'))
                self.combo_printer.setCurrentIndex(index)
        self._configure_printer()
        self._apply_print_settings(values)

    def _reset_print_settings(self) -> None:
        self._clear_devmode()
        with QSignalBlocker(self.combo_paper):
            self.combo_paper.setCurrentIndex(-1)
        self._reload_papers()
        self._apply_print_settings({})

    def _apply_print_settings(self, values: dict) -> None:
        choices = self._reusable_choices()
        with ExitStack() as stack:
            for control in (*choices.values(), self.combo_paper, self.combo_orient, self.combo_nup,
                            self.btn_duplex_group, self.combo_booklet_sides, self.spin_copies,
                            self.check_borders, self.check_reverse, self.check_manual, self.spin_scale,
                            self.reverse_front, self.reverse_back):
                stack.enter_context(QSignalBlocker(control))
            for key, combo in choices.items():
                index = next((i for i in range(combo.count()) if combo.itemData(i) == values.get(key)), 0)
                combo.setCurrentIndex(index)
            if self.combo_printer.currentText() == values.get("printer_name") and "paper" in values:
                # 只恢复当前设备支持的标准纸张，驱动自定义纸张需要重新确认。
                paper = next((i for i in range(self.combo_paper.count())
                              if self.combo_paper.itemData(i).name == values["paper"]), -1)
                if paper < 0:
                    self.combo_paper.setPlaceholderText(tr('请重新选择纸张大小'))
                    self.combo_paper.setToolTip(tr('上次的纸张不可用，请重新选择纸张大小或打开打印机属性。'))
                self.combo_paper.setCurrentIndex(paper)
            directions = self.combo_orient.values
            direction = values.get("orientation")
            self.combo_orient.setCurrentIndex(directions.index(direction) if direction in directions else 0)
            self.combo_nup.setCurrentIndex(next((
                i for i in range(self.combo_nup.count())
                if self.combo_nup.itemData(i) == values.get("pages_per_face")
                and self.combo_nup.itemData(i, Qt.ItemDataRole.UserRole + 1) == values.get("two_page_layout")
            ), 0))
            double = values.get("double_sided") is True
            (self.radio_double if double else self.radio_single).setChecked(True)
            self.combo_duplex_mode.setEnabled(double)
            self.check_borders.setChecked(values.get("borders") is True)
            self.check_reverse.setChecked(values.get("reverse") is True)
            self.check_manual.setChecked(values.get("manual") is True)
            self.reverse_front.setChecked(values.get("reverse_front") is True)
            self.reverse_back.setChecked(values.get("reverse_back") is not False)
            percent = values.get("scale_percent")
            self.spin_scale.setValue(percent if type(percent) is int and 1 <= percent <= MAX_SCALE_PERCENT else 100)
            self.spin_copies.setValue(1)
            self.combo_booklet_sides.setCurrentIndex(0)
        self.advanced_toggle.setChecked(bool(
            self.combo_margin.currentData() or self.check_reverse.isChecked()
            or self.check_borders.isChecked() or self.combo_cell_order.currentData() == "column"))
        self._refresh()
