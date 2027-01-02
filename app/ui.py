from __future__ import annotations
from app.i18n import tr
from app.themes import (
    CommandMenu, THEMES, UI_FONT_FAMILIES, current_font_scale, current_theme, ensure_chevron_icons,
    initialize_theme, scaled_font_pixels, set_theme_style, theme_manager, theme_swatch, ui_color,
)

import ctypes
import math
import os
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from itertools import count, groupby
from pathlib import Path
from bisect import bisect_left, bisect_right

from PyQt6 import sip
from PyQt6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QCoreApplication,
    QEvent,
    QItemSelection,
    QItemSelectionModel,
    QMargins,
    QModelIndex,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    Qt,
    QSettings,
    QSignalBlocker,
    QSize,
    QThreadPool,
    QThread,
    QTimer,
    QMimeData,
    QRect,
    pyqtSignal,
    pyqtSlot,
    QVariantAnimation,
    QEasingCurve,
)
from PyQt6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QPixmap,
    QRegion,
    QTransform,
    QUndoGroup,
    QWheelEvent,
    QDrag,
)
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMainWindow,
    QMenu,
    QMenuBar,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QStyle,
    QStyledItemDelegate,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from app import APP_NAME, APP_EXE_NAME
from app.runtime import portable_root, preferences
from app.icons import brand_icon, note_marker, toolbar_icon
from app.progress import TaskProgressDialog, run_operation
from app.output import OperationCancelled, check_cancel
from app.pdfio import (NeedPassword, PdfError, PdfRecoveryError, PdfStore, WriteNeedsConfirmation,
                       WriteOptions, apply_output_conflicts, is_encrypted_file)
from app.workspace import Workspace, page_intervals, preferred_scope
from app.startup import mark
from app.storage import TemporaryWorkspace, export_path, output_directory
from app.rendering import RenderResult, RenderScheduler, RenderSignals
from app.readingcache import ReadingCache, native_page_matches, native_width_matches
from app.readingcolors import ReadingColorJob, ReadingColors, ReadingPixmapItem
from app.mergeopenui import is_pdf_workspace

THUMB_W = 96
THUMB_MIN_W = 64
THUMB_RENDER_STEP = 64
THUMB_CACHE_BYTES = 128 * 1024 * 1024
READING_CACHE_BYTES = 64 * 1024 * 1024
THUMB_RATIO_DEFAULT = 1.35
THUMB_RATIO_MIN = 0.3
THUMB_RATIO_MAX = 3.0
THUMB_MIN_H = 28
THUMB_ITEM_W_PAD = 12
THUMB_ITEM_H_PAD = 36
THUMB_LIST_SPACING = 8
# 一条缩略图横向要占的地：条目比缩略图框宽出的部分，加上左右两份间距。
THUMB_PAD = THUMB_ITEM_W_PAD + 2 * THUMB_LIST_SPACING
PREVIEW_MAX_W = 4000
PREVIEW_REUSE_RATIO = 2.0
PREVIEW_UPSCALE_SLACK = 1.1
READING_SETTLE_MS = 120
READING_DRAFT_W = 640
READING_PRELOAD_PAGES = 3
RENDER_SHOW_DELAY_MS = 200
RENDER_HIDE_DELAY_MS = 120
ZOOM_MIN = 0.1
ZOOM_MAX = 64.0
ZOOM_STEP = 1.25
PDF_LOGICAL_SCALE = 96 / 72
SPREAD_MIN_WIDTH = 720
SPREAD_WIDTH_HYSTERESIS = 32
ARRANGE_ZOOM_MIN = 0.5
ARRANGE_ZOOM_MAX = 10.0
ARRANGE_ZOOM_STEP = 1.25
WHEEL_ZOOM_UNIT = 120
RESIZE_BORDER = 6
_INPUT_EVENTS = frozenset((
    QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick,
    QEvent.Type.Wheel, QEvent.Type.KeyPress, QEvent.Type.ShortcutOverride,
    QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate, QEvent.Type.TouchEnd,
    QEvent.Type.TabletPress, QEvent.Type.TabletMove, QEvent.Type.TabletRelease,
))
_MAIN_EVENTS = _INPUT_EVENTS | {QEvent.Type.MouseMove}
_EV_SHORTCUT_OVERRIDE = QEvent.Type.ShortcutOverride
_EV_KEY_PRESS = QEvent.Type.KeyPress
_EV_MOUSE_PRESS = QEvent.Type.MouseButtonPress
_EV_TABLET_PRESS = QEvent.Type.TabletPress
_EV_TOUCH_BEGIN = QEvent.Type.TouchBegin
_EV_MOUSE_MOVE = QEvent.Type.MouseMove
_EV_PAINT = QEvent.Type.Paint
_EV_RESIZE = QEvent.Type.Resize
_EV_SHOW = QEvent.Type.Show
_EV_UPDATE_REQUEST = QEvent.Type.UpdateRequest


class _ViewportEventFilter(QObject):
    """Handle Paint/Resize/Show directly on preview & sidebar viewports without QApplication overhead."""

    def __init__(self, host: MainWindow) -> None:
        super().__init__(host)
        self._host = host

    def eventFilter(self, obj, event) -> bool:
        kind = event.type()
        if kind not in (_EV_PAINT, _EV_RESIZE, _EV_SHOW):
            return False
        return self._host._handle_viewport_event(obj, kind)


def resize_hit_test(x: int, y: int, width: int, height: int, border: int) -> int:
    """返回 Windows 缩放边缘编码；参数必须使用同一种像素坐标。"""
    if not (0 <= x < width and 0 <= y < height):
        return 0
    left, right = x < border, x >= width - border
    top, bottom = y < border, y >= height - border
    if top and left:
        return 13
    if top and right:
        return 14
    if bottom and left:
        return 16
    if bottom and right:
        return 17
    if left:
        return 10
    if right:
        return 11
    if top:
        return 12
    if bottom:
        return 15
    return 0
MIME = "application/x-pdfpage-index"
ICON_BTN = 40
ICON_PX = 22
# 标题栏按钮的字形只占 24px 画布的中间一半，名义尺寸要和工具栏图标同级，
# 落到屏幕上才是系统窗口按钮那种约 10px 的笔画。
CAPTION_PX = 22
WM_ERASEBKGND = 0x0014
WM_MOUSEMOVE = 0x0200
WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCMOUSEMOVE = 0x00A0
WM_NCLBUTTONDOWN = 0x00A1
WM_NCLBUTTONUP = 0x00A2
WM_NCLBUTTONDBLCLK = 0x00A3
WM_ENTERSIZEMOVE = 0x0231
WM_EXITSIZEMOVE = 0x0232
HTCAPTION = 2
HTMAXBUTTON = 9
WVR_ALIGNTOP = 0x0010
WVR_ALIGNLEFT = 0x0020
WVR_ALIGNBOTTOM = 0x0040
WVR_ALIGNRIGHT = 0x0080
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
_HANDLED_WIN32_MSGS = frozenset((
    WM_ERASEBKGND,
    WM_NCCALCSIZE,
    WM_MOUSEMOVE,
    WM_NCMOUSEMOVE,
    WM_NCLBUTTONDOWN,
    WM_NCLBUTTONUP,
    WM_NCLBUTTONDBLCLK,
    WM_NCHITTEST,
    WM_ENTERSIZEMOVE,
    WM_EXITSIZEMOVE,
))
if sys.platform == "win32":
    import ctypes.wintypes as _wintypes

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", _wintypes.DWORD),
            ("rcMonitor", _wintypes.RECT),
            ("rcWork", _wintypes.RECT),
            ("dwFlags", _wintypes.DWORD),
        ]

    class _MARGINS(ctypes.Structure):
        _fields_ = [
            ("cxLeftWidth", ctypes.c_int),
            ("cxRightWidth", ctypes.c_int),
            ("cyTopHeight", ctypes.c_int),
            ("cyBottomHeight", ctypes.c_int),
        ]

    class _NCCALCSIZE_PARAMS(ctypes.Structure):
        _fields_ = [
            ("rgrc", _wintypes.RECT * 3),
            ("lppos", ctypes.c_void_p),
        ]

    _MSG_ID_OFFSET = _wintypes.MSG.message.offset
    _FRAME_MARGINS = _MARGINS(1, 1, 1, 1)
    try:
        _u32 = ctypes.windll.user32
        _u32.ShowWindow.argtypes = [_wintypes.HWND, ctypes.c_int]
        _u32.ShowWindow.restype = _wintypes.BOOL
        _u32.GetWindowLongPtrW.argtypes = [_wintypes.HWND, ctypes.c_int]
        _u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        _u32.SetWindowLongPtrW.argtypes = [_wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        _u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        _u32.SetWindowPos.argtypes = [
            _wintypes.HWND, _wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, _wintypes.UINT,
        ]
        _u32.SetWindowPos.restype = _wintypes.BOOL
        _u32.IsZoomed.argtypes = [_wintypes.HWND]
        _u32.IsZoomed.restype = _wintypes.BOOL
        _u32.MonitorFromWindow.argtypes = [_wintypes.HWND, _wintypes.DWORD]
        _u32.MonitorFromWindow.restype = _wintypes.HANDLE
        _u32.GetMonitorInfoW.argtypes = [_wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
        _u32.GetMonitorInfoW.restype = _wintypes.BOOL
        _u32.ScreenToClient.argtypes = [_wintypes.HWND, ctypes.POINTER(_wintypes.POINT)]
        _u32.ScreenToClient.restype = _wintypes.BOOL
        _u32.GetClientRect.argtypes = [_wintypes.HWND, ctypes.POINTER(_wintypes.RECT)]
        _u32.GetClientRect.restype = _wintypes.BOOL
        _dwm_extend = ctypes.windll.dwmapi.DwmExtendFrameIntoClientArea
        _dwm_extend.argtypes = [_wintypes.HWND, ctypes.POINTER(_MARGINS)]
        _dwm_extend.restype = ctypes.c_long
    except Exception:
        pass


def sidebar_thumb_width(view_w: int, scrollbar_w: int) -> int:
    """侧栏缩略图框的宽度。

    宽度必须钉在视图控件宽度上，并且预留竖向滚动条的位置，原因见下：
    条目高度取决于缩略图宽度，而滚动条要不要出现又取决于所有条目加起来有多高。
    如果拿 viewport().width() 当依据，滚动条一出现 viewport 就变窄 → 缩略图变矮 →
    内容变矮 → 滚动条又消失 → 缩略图变回去，两边互相追，整个侧栏就一直在抖。
    用控件宽度就断掉了这个环；再减掉滚动条宽度，条目在滚动条出现时也放得下，
    不会另外冒出一条横向滚动条。
    """
    return max(THUMB_MIN_W, int(view_w) - int(scrollbar_w) - THUMB_PAD)


def thumb_ratio(width_pt: float, height_pt: float) -> float:
    """缩略图框的高宽比，横页出横卡片、竖页出竖卡片。取不到尺寸时用兜底比例。"""
    if width_pt <= 0 or height_pt <= 0:
        return THUMB_RATIO_DEFAULT
    return max(THUMB_RATIO_MIN, min(THUMB_RATIO_MAX, height_pt / width_pt))


def wheel_zoom_steps(acc: int, delta: int) -> tuple[int, int]:
    """滚轮角度累积成整数步长，返回 (剩余角度, 步数)；触控板的小幅滚动也走这里。"""
    acc += delta
    steps = 0
    while acc >= WHEEL_ZOOM_UNIT:
        acc -= WHEEL_ZOOM_UNIT
        steps += 1
    while acc <= -WHEEL_ZOOM_UNIT:
        acc += WHEEL_ZOOM_UNIT
        steps -= 1
    return acc, steps


def zoom_by_steps(zoom: float, steps: int, step: float) -> float:
    for _ in range(abs(steps)):
        zoom = zoom * step if steps > 0 else zoom / step
    return zoom


def pixmap_bytes(pix: QPixmap) -> int:
    return pix.width() * pix.height() * 4

_CHEVRON_DOWN_URL, _CHEVRON_DOWN_DISABLED_URL = ensure_chevron_icons()

STYLESHEET = """
QMainWindow {
    background: #F3F6F5;
    color: #1E293B;
    border: 1px solid #C5D5D2;
}
QMainWindow[maximized="true"], QMainWindow[borderlessReader="true"] { border: none; border-radius: 0; }
QMainWindow, QWidget {
    background: #F3F6F5;
    color: #1E293B;
    font-family: __UI_FONT_FAMILIES__;
    font-size: 13px;
}
QFrame#card, QFrame#exportSidebar {
    background: #FFFFFF;
    border: 1px solid #E2EEEC;
    border-radius: 10px;
}
QFrame#dialogCard {
    background: #FFFFFF;
    border: 1px solid #DFE8E3;
    border-radius: 10px;
}
QFrame#card[borderlessReader="true"] { border: none; border-radius: 0; }
QLabel#hint {
    color: #526B65;
    font-size: 12px;
}
QLabel#sectionTitle {
    color: #526B65;
    font-size: 12px;
    font-weight: 600;
}
QLabel, QRadioButton, QCheckBox { background: transparent; }
QLabel#documentName { font-size: 15px; font-weight: 600; }
QLabel#saveState { color: #526B65; padding: 4px 8px; font-size: 12px; }
QLabel#welcomeTitle { font-size: 24px; font-weight: 600; }
QScrollArea { background: transparent; border: none; }
QLabel#caption {
    color: #1E293B;
    font-size: 13px;
    font-weight: 600;
    padding: 2px 0 4px 0;
}
QLabel#empty {
    color: #526B65;
    font-size: 14px;
}
QLabel#windowTitle {
    color: #1E293B;
    font-size: 13px;
    font-weight: 600;
    padding: 0 12px;
}
QPushButton {
    min-height: 20px;
    padding: 5px 14px;
    background: #FFFFFF;
    color: #1E293B;
    border: 1px solid #D5E2DE;
    border-radius: 6px;
    font-size: 13px;
}
QFrame#workbench {
    background: #FFFFFF; border: 1px solid #E2EEEC; border-radius: 10px;
}
QFrame#workbench QPushButton { min-height: 22px; padding: 4px 12px; border-radius: 6px; }
QFrame#modeSwitch {
    background: #EEF3F0; border: 1px solid #CBDCD4; border-radius: 8px;
}
QFrame#modeSwitch QToolButton {
    background: transparent; border: 1px solid transparent; border-radius: 6px;
}
QFrame#modeSwitch QToolButton:hover { background: #DDE9E2; }
QFrame#modeSwitch QToolButton:checked { background: #0F766E; border-color: #0F766E; color: #FFFFFF; }
QFrame#modeSwitch QToolButton:checked:hover { background: #115E59; }
QFrame#modeSwitch QToolButton:focus { border: 1.5px solid #0F766E; }
QFrame#modeSwitch QToolButton:checked:focus { border: 1.5px dotted #FFFFFF; }
QPushButton:hover { background: #F0F6F3; border-color: #99B2AC; }
QPushButton:pressed { background: #E4F2ED; }
QPushButton:focus { border: 1.5px solid #0F766E; }
QPushButton:disabled { color: #84958F; background: #F7FAF9; border-color: #E5EEEC; }
QPushButton#primary, QPushButton[primary="true"] {
    background: #0F766E;
    color: #FFFFFF;
    border: 1px solid #0F766E;
    font-weight: 600;
    padding: 5px 16px;
}
QPushButton#primary:hover, QPushButton[primary="true"]:hover { background: #0E8076; border-color: #0E8076; }
QPushButton#primary:pressed, QPushButton[primary="true"]:pressed { background: #115E59; border-color: #115E59; }
QPushButton#primary:disabled, QPushButton[primary="true"]:disabled {
    background: #E8F0ED;
    border-color: #D5E2DE;
    color: #84958F;
    font-weight: 500;
}
QPushButton[danger="true"] { color: #B91C1C; border-color: #FECACA; }
QPushButton[danger="true"]:hover { background: #FEF2F2; }
QSpinBox, QDoubleSpinBox {
    background: #FFFFFF;
    border: 1px solid #D5E2DE;
    border-radius: 6px;
    padding: 3px 6px;
    min-height: 22px;
    color: #1E293B;
    font-size: 13px;
}
QSpinBox:hover, QDoubleSpinBox:hover { border-color: #99B2AC; }
QSpinBox:focus, QDoubleSpinBox:focus { border: 1.5px solid #0F766E; }
QSpinBox:disabled, QDoubleSpinBox:disabled { color: #84958F; background: #F7FAF9; border-color: #E5EEEC; }
QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {
    width: 16px;
    border: none;
    background: transparent;
}
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {
    background: #EAF1EE;
    border-radius: 3px;
}
QComboBox {
    min-height: 22px;
    padding: 3px 26px 3px 10px;
    background: #FFFFFF;
    border: 1px solid #D5E2DE;
    border-radius: 6px;
    color: #1E293B;
    font-size: 13px;
}
QComboBox:hover { border-color: #99B2AC; background: #FAFCFB; }
QComboBox:focus { border: 1.5px solid #0F766E; }
QComboBox:disabled { color: #84958F; background: #F7FAF9; border-color: #E5EEEC; }
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 26px;
    border: none;
    background: transparent;
}
QComboBox::down-arrow {
    image: url("__CHEVRON_DOWN_URL__");
    width: 12px;
    height: 12px;
}
QComboBox::down-arrow:disabled {
    image: url("__CHEVRON_DOWN_DISABLED_URL__");
}
QComboBox QAbstractItemView {
    background: #FFFFFF;
    border: 1px solid #C5D5D2;
    border-radius: 8px;
    padding: 4px 0px;
    selection-background-color: #E6F1EB;
    selection-color: #1E293B;
    outline: none;
}
QFrame#segmentedTrack {
    background: #EEF3F0;
    border: none;
    border-radius: 7px;
}
QFrame#segmentedTrack QPushButton {
    min-height: 24px;
    padding: 2px 10px;
    border: 1px solid transparent;
    border-radius: 5px;
    background: transparent;
    color: #526B65;
    font-size: 13px;
    font-weight: 400;
}
QFrame#segmentedTrack QPushButton:hover {
    color: #1E293B;
    background: #E6F1EB;
}
QFrame#segmentedTrack QPushButton:checked {
    background: #FFFFFF;
    border: 1px solid #D5E2DE;
    color: #1E293B;
    font-weight: 600;
}
QFrame#segmentedTrack QPushButton:focus {
    border: 1.5px solid #0F766E;
}
QFrame#segmentedTrack QPushButton:disabled {
    background: transparent;
    border-color: transparent;
    color: #84958F;
}
QFrame#segmentedTrack QPushButton:checked:disabled {
    background: #F7FAF9;
    border: 1px solid #E5EEEC;
    color: #84958F;
}
QCheckBox {
    spacing: 8px;
    color: #1E293B;
    font-size: 13px;
}
QTreeWidget {
    background: #FFFFFF;
    border: 1px solid #E2EEEC;
    border-radius: 10px;
    padding: 4px;
    color: #134E4A;
    outline: none;
}
QTreeWidget::item {
    height: 30px;
    padding: 2px 6px;
    border-radius: 6px;
}
QTreeWidget::item:hover {
    background: #F0FDFA;
    color: #0F766E;
}
QTreeWidget::item:selected {
    background: #CCFBF1;
    color: #0F766E;
    font-weight: 600;
}
QTreeWidget#outlineTree::item {
    height: -1px;
    min-height: 30px;
    border-radius: 0;
}
QTreeWidget#outlineTree::item:hover {
    background: #F8FBFA;
    color: #134E4A;
}
QTreeWidget#outlineTree::item:selected {
    background: #F0FDFA;
    color: #134E4A;
    font-weight: normal;
}
QHeaderView::section {
    background: #F8FBFA;
    color: #4D6B67;
    font-size: 12px;
    font-weight: 600;
    border: none;
    border-bottom: 1px solid #E2EEEC;
    padding: 5px 8px;
}
QTableWidget {
    background: #FFFFFF;
    border: 1px solid #E2EEEC;
    border-radius: 10px;
    gridline-color: #F3F6F5;
    color: #134E4A;
    outline: none;
}
QTableWidget::item {
    padding: 6px 10px;
    border-bottom: 1px solid #F8FBFA;
}
QTableWidget::item:selected {
    background: #CCFBF1;
    color: #0F766E;
}
QTableWidget::item:hover {
    background: #F0FDFA;
}
QListWidget {
    background: #FFFFFF;
    border: 1px solid #E2EEEC;
    border-radius: 10px;
    padding: 6px;
    color: #134E4A;
    outline: none;
}
QListWidget::item {
    height: 32px;
    padding: 4px 8px;
    border-radius: 6px;
}
QListWidget::item:hover { background: #F0FDFA; }
QListWidget::item:selected { background: #CCFBF1; color: #0F766E; font-weight: 600; }
QScrollBar:vertical {
    border: none;
    background: transparent;
    width: 8px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #D7E8E4;
    min-height: 24px;
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background: #99BDB7;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar:horizontal {
    border: none;
    background: transparent;
    height: 8px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #D7E8E4;
    min-width: 24px;
    border-radius: 4px;
}
QScrollBar::handle:horizontal:hover {
    background: #99BDB7;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}
QDialog {
    background: #F3F6F5;
}
QFrame#annotationBar {
    background: #F7FAF9;
    border: none;
    border-bottom: 1px solid #E2EEEC;
    border-radius: 0;
}
QFrame#annotationBar QToolButton {
    min-width: 26px;
    min-height: 30px;
    padding: 0 3px;
    color: #344D42;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    font-size: 13px;
}
QFrame#annotationBar QToolButton:hover { background: #EAF1EE; }
QFrame#annotationBar QToolButton:pressed { background: #DCECE4; }
QFrame#annotationBar QToolButton:checked {
    color: #0F6557; background: #E4F2ED; border-color: #BDD8CA; font-weight: 600;
}
QFrame#annotationBar QToolButton:focus { border-color: #0D9488; }
QFrame#annotationBar QToolButton[reviewSplit="true"] {
    min-width: 24px;
    padding: 0 20px 0 3px;
}
QFrame#annotationBar QToolButton[reviewSplit="true"]::menu-button {
    subcontrol-origin: padding;
    subcontrol-position: right center;
    width: 18px;
    background: transparent;
    border: none;
    border-left: 1px solid #D7E3DF;
    border-top-right-radius: 5px;
    border-bottom-right-radius: 5px;
}
QFrame#annotationBar QToolButton[reviewSplit="true"]::menu-button:disabled { border-color: transparent; }
QFrame#annotationBar QToolButton[reviewSplit="true"]::menu-arrow,
QFrame#annotationBar QPushButton#arrowGalleryTrigger::menu-indicator {
    image: url("__CHEVRON_DOWN_URL__");
    width: 10px;
    height: 10px;
}
QFrame#annotationBar QToolButton[reviewSplit="true"]::menu-arrow:disabled {
    image: url("__CHEVRON_DOWN_DISABLED_URL__");
}
QFrame#annotationBar QToolButton#qt_toolbar_ext_button { min-width: 24px; padding: 0; }
QToolBar#reviewTools { background: transparent; border: 1px solid transparent; padding: 0; spacing: 2px; }
QToolBar#reviewTools::separator { background: #DCE5DF; width: 1px; margin: 8px 6px; }
QToolBar#reviewTools QMenu::item:checked { color: #0F6557; background: #E4F2ED; font-weight: 600; }
QFrame#annotationBar QDoubleSpinBox {
    min-height: 28px;
    padding: 0 7px;
    font-size: 12px;
    background: #FFFFFF;
    border: 1px solid #D7E3DF;
    border-radius: 6px;
}
QFrame#annotationBar QComboBox {
    min-height: 28px;
    max-height: 30px;
    padding: 2px 26px 2px 8px;
    font-size: 13px;
    border-radius: 6px;
}
QFrame#annotationBar QPushButton {
    min-height: 28px;
    max-height: 30px;
    padding: 2px 10px;
    font-size: 13px;
    border-radius: 6px;
}
QFrame#annotationBar QPushButton:disabled {
    color: #94A3B8;
    background: transparent;
    border: 1px solid #E2EEEC;
}
QFrame#annotationBar QPushButton#arrowGalleryTrigger { min-height: 0; padding: 0 8px; }
QToolButton {
    min-width: 40px;
    min-height: 40px;
    padding: 0;
    color: #0F766E;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 10px;
}
QToolButton:hover { background: #E6F7F4; }
QToolButton:pressed { background: #CCFBF1; }
QToolButton:checked { background: #CCFBF1; }
QToolButton:focus { border: 2px solid #0D9488; }
QToolButton:disabled { color: #94A3B8; }
QToolButton[primary="true"] {
    color: #FFFFFF;
    background: #0F766E;
    border: 1px solid #0F766E;
}
QToolButton[primary="true"]:hover { background: #0E8076; }
QToolButton[primary="true"]:pressed { background: #0F766E; }
QToolButton[sidebarAction="true"] {
    min-width: 30px; min-height: 30px; padding: 0; border-radius: 6px; border-color: #D7E3DF;
}
QToolButton[sidebarAction="true"][primary="true"] { border-color: #0F766E; }
QToolButton[sidebarAction="true"]:disabled { background: #F7FAF9; border-color: #E2EEEC; }
QToolButton[sidebarAction="true"]:focus { border: 1px solid #134E4A; }
QToolButton[danger="true"] { color: #B91C1C; }
QToolButton[danger="true"]:hover { background: #FEF2F2; }
QToolButton#helpButton {
    min-width: 28px; min-height: 28px; padding: 0; background: transparent;
    border: none; border-radius: 4px;
}
QToolButton#helpButton:hover { background: #E6F7F4; }
QToolButton#helpButton:pressed { background: #CCFBF1; }
QToolButton#helpButton::menu-indicator { image: none; }
QToolButton#winBtn {
    min-width: 46px;
    min-height: 40px;
    border: none;
    border-radius: 0;
    background: transparent;
}
QToolButton#winBtn:hover { background: #E6F7F4; }
QToolButton#winBtn[captionHover="true"] { background: #E6F7F4; }
QToolButton#winBtn:pressed { background: #CCFBF1; }
QToolButton#winBtn:focus { border: none; }
QToolButton#winClose {
    min-width: 46px;
    min-height: 40px;
    border: none;
    border-radius: 0;
    background: transparent;
}
QToolButton#winClose:hover { background: #E81123; }
QToolButton#winClose:pressed { background: #C50F1F; }
QToolButton#winClose:focus { border: none; }
QToolTip {
    background: #134E4A;
    color: #FFFFFF;
    border: none;
    padding: 6px 10px;
    font-size: 13px;
}
QLineEdit {
    min-height: 22px;
    padding: 4px 10px;
    background: #FFFFFF;
    border: 1px solid #D5E2DE;
    border-radius: 6px;
    font-size: 13px;
    color: #1E293B;
}
QLineEdit:hover {
    border-color: #99B2AC;
}
QLineEdit:focus {
    background: #FFFFFF;
    border: 1.5px solid #0F766E;
}
QLineEdit:disabled {
    color: #84958F;
    background: #F7FAF9;
    border-color: #E5EEEC;
}
QPlainTextEdit#outlineNameEditor {
    min-height: 0;
    padding: 0 5px;
    border: 1px solid #C5D8D5;
    border-radius: 3px;
    background: #FFFFFF;
    color: #1E293B;
}
QPlainTextEdit#outlineNameEditor:focus {
    border: 1px solid #0F766E;
}
QRadioButton {
    spacing: 8px;
    color: #1E293B;
    font-size: 13px;
}
QRadioButton:disabled {
    color: #84958F;
}
QFrame#exportSidebar, QFrame#exportSidebar QWidget {
    font-family: "Microsoft YaHei UI", "Segoe UI";
}
QFrame#exportSidebar QWidget[exportPage="true"],
QWidget#exportToolList { background: transparent; }
QFrame#exportSidebar QLabel, QFrame#exportSidebar QRadioButton { color: #29413D; }
QFrame#exportSidebar QLabel#hint, QFrame#exportSidebar QLabel#exportFeedback {
    color: #526B65; font-size: 13px; font-weight: 400; padding: 0;
}
QFrame#exportSidebar QPushButton {
    min-height: 26px; padding: 5px 8px; border-radius: 7px;
}
QFrame#exportSidebar QPushButton#selectPages {
    min-height: 24px; border-color: transparent; padding: 2px 6px;
}
QFrame#exportSidebar QPushButton[pageAction="true"] {
    border-color: transparent; background: transparent; font-size: 13px;
}
QFrame#exportSidebar QPushButton[pageAction="true"]:hover { background: #F0F6F3; }
QFrame#exportSidebar QPushButton[pageAction="true"][danger="true"]:hover { background: #FEF2F2; }
QFrame#exportSidebar QToolButton[exportSection="true"] {
    color: #33483F; background: transparent; border: 1px solid transparent;
    border-radius: 7px; min-height: 24px; padding: 6px; font-size: 14px; font-weight: 400;
}
QFrame#exportSidebar QToolButton[exportSection="true"]:hover { background: #F1F6F3; }
QFrame#exportSidebar QToolButton[exportSection="true"]:checked {
    color: #0F766E; font-weight: 600;
}
QFrame#exportSidebar QToolButton[exportSection="true"]:pressed { background: #E1EEE7; }
QFrame#exportSidebar QToolButton[exportSection="true"]:focus { border-color: #0F766E; }
QFrame#exportSidebar QToolButton[exportSection="true"]:disabled { color: #84958F; }
QFrame#exportSidebar QPushButton:focus { border: 2px solid #0F766E; }
QFrame#exportSidebar QPushButton:disabled { color: #84958F; border-color: #E3ECE8; }
QFrame#exportSidebar QPushButton[primary="true"]:hover:enabled {
    background: #115E59; border-color: #115E59;
}
QFrame#exportSidebar QRadioButton { min-height: 28px; spacing: 8px; }
QFrame#exportSidebar QRadioButton:checked { color: #115E59; font-weight: 600; }
QFrame#exportSidebar QRadioButton:focus { outline: 1px solid #0F766E; }
QFrame#exportSidebar QLineEdit, QFrame#exportSidebar QSpinBox {
    min-height: 26px; border-radius: 7px;
}
QListView {
    background: transparent;
    border: none;
    outline: none;
}
QListView::item:selected { background: transparent; color: #134E4A; }
QListView::item:hover { background: transparent; }
QListView::item:focus { border: none; }
QStatusBar {
    background: #F3F6F5;
    color: #4D6B67;
    border: none;
    font-size: 13px;
}
QStatusBar::item { border: none; }
QFrame#exportNotice { background: transparent; border: none; }
QFrame#exportNotice QLabel, QPushButton#exportOpenFolder, QPushButton#undoDelete, QPushButton#openExport {
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12px; font-weight: 400;
}
QFrame#exportNotice QLabel { color: #334155; }
QPushButton#exportOpenFolder, QPushButton#undoDelete, QPushButton#openExport, QToolButton#exportCloseNotice {
    background: transparent; border: 1px solid transparent;
    border-radius: 4px; min-height: 0; min-width: 0; padding: 0;
}
QPushButton#exportOpenFolder, QPushButton#undoDelete, QPushButton#openExport { color: #0F766E; padding: 0 5px; }
QPushButton#exportOpenFolder:hover, QPushButton#undoDelete:hover, QPushButton#openExport:hover,
QToolButton#exportCloseNotice:hover { background: #E6F1EB; }
QPushButton#exportOpenFolder:pressed, QPushButton#undoDelete:pressed, QPushButton#openExport:pressed,
QToolButton#exportCloseNotice:pressed { background: #E4F2ED; }
QPushButton#exportOpenFolder:focus, QPushButton#undoDelete:focus, QPushButton#openExport:focus,
QToolButton#exportCloseNotice:focus { border-color: #0F766E; }
QSplitter::handle { background: transparent; }
QSplitter::handle:hover { background: #D1FAE5; }
QWidget#titleBar {
    background: #F3F6F5;
    border: none;
    border-bottom: 1px solid #E2EEEC;
}
QMenuBar {
    background: #F3F6F5;
    color: #1E293B;
    spacing: 2px;
    padding: 2px 6px;
    font-size: 13px;
}
QMenuBar::item {
    padding: 4px 10px;
    background: transparent;
    border-radius: 5px;
}
QMenuBar::item:selected,
QMenuBar::item:pressed {
    background: #E6F1EB;
    color: #1E293B;
}
QMenu {
    background: #FFFFFF;
    color: #1E293B;
    border: 1px solid #D5E2DE;
    padding: 4px;
    border-radius: 8px;
    font-size: 13px;
}
QMenu::item {
    padding: 5px 34px 5px 12px;
    margin: 1px 0;
    background: transparent;
    border-radius: 5px;
}
QMenu::item:selected {
    background: #E6F1EB;
    color: #1E293B;
}
QMenu::item:disabled {
    color: #84958F;
    background: transparent;
}
QMenu::indicator:checked { color: #0F766E; }
QMenu::separator {
    height: 1px;
    background: #E5EEEC;
    margin: 4px 8px;
}
QFrame#documentTabBar {
    background: #EEF4F2;
    border: none;
    border-bottom: 1px solid #DCE8E5;
}
QFrame#docTabPill {
    background: transparent;
    border: none;
    border-bottom: 1px solid transparent;
}
QFrame#docTabPill:hover {
    background: #F3F4F6;
}
QFrame#docTabPill[active="true"] {
    background: #FFFFFF;
    border-bottom-color: #0F766E;
}
QFrame#docTabPill[dropTarget="true"] {
    background: #F0FDFA;
    border: 1.5px dashed #0D9488;
}
QLabel#docTabTitle {
    color: #4D6B67;
    font-size: 12px;
    padding: 0 2px;
    background: transparent;
}
QLabel#docTabTitle[active="true"] {
    color: #134E4A;
    font-weight: 600;
}
QToolButton#docTabClose {
    min-width: 18px;
    max-width: 18px;
    min-height: 18px;
    max-height: 18px;
    padding: 0;
    border: none;
    border-radius: 4px;
    background: transparent;
}
QToolButton#docTabClose:hover {
    background: #DDECE8;
}
QToolButton#docTabNew {
    min-width: 24px;
    max-width: 24px;
    min-height: 24px;
    max-height: 24px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: 6px;
    background: transparent;
}
QToolButton#docTabNew:hover {
    background: #E2EEEB;
}
""".replace("__UI_FONT_FAMILIES__", UI_FONT_FAMILIES).replace(
    "__CHEVRON_DOWN_URL__", _CHEVRON_DOWN_URL).replace("__CHEVRON_DOWN_DISABLED_URL__", _CHEVRON_DOWN_DISABLED_URL)


def _is_image_path(path):
    from app.imaging import IMAGE_SUFFIXES
    return str(path).lower().endswith(IMAGE_SUFFIXES)


def _document_paths_from_mime(mime: QMimeData) -> list[str]:
    if not mime.hasUrls():
        return []
    return [
        u.toLocalFile()
        for u in mime.urls()
        if u.isLocalFile() and (u.toLocalFile().lower().endswith((".pdf", ".ofd")) or _is_image_path(u.toLocalFile()))
    ]


class PageThumbDelegate(QStyledItemDelegate):
    """选中：主题色描边和角标；文档缩略图保持原色。"""
    footer_height = 0
    label_height = 22
    inset = 3

    def __init__(self, parent=None):
        super().__init__(parent)
        self._style_cache = None
        self._font_cache = None

    def _theme_paint_cache(self):
        key = current_theme().key
        if self._style_cache is not None and self._style_cache[0] == key:
            return self._style_cache[1]
        accent = QColor(ui_color("#0F766E"))
        hover_bg = QColor(ui_color("#F0FDFA"))
        check_pen = QPen(QColor(ui_color("on_accent")), 2)
        check_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        check_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        bundle = (
            QPen(accent, 2),
            hover_bg,
            QPen(QColor(ui_color("#5EEAD4")), 2),
            QPen(QColor(ui_color("#E1E7EB")), 1),
            QColor(ui_color("#FFFFFF")),
            accent,
            QColor(ui_color("#4D6B67")),
            check_pen,
            QPen(QColor(ui_color('accent')), 1.5, Qt.PenStyle.DashLine),
        )
        self._style_cache = (key, bundle)
        return bundle

    def _label_font(self, base_font, bold: bool) -> QFont:
        key = (base_font.key(), current_font_scale())
        if self._font_cache is None or self._font_cache[0] != key:
            px = scaled_font_pixels(12, key[1])
            normal = QFont(base_font)
            normal.setPixelSize(px)
            normal.setBold(False)
            heavy = QFont(normal)
            heavy.setBold(True)
            self._font_cache = (key, (normal, heavy))
        return self._font_cache[1][1 if bold else 0]

    def card_rect(self, slot, *, centered=True):
        pad = self.inset
        view = self.parent()
        footer = self.footer_height
        if not view._arrange:
            thumb_w = view.model().icon_w if view.isWrapping() else view.iconSize().width()
            if centered and not view.isWrapping():
                width = min(slot.width(), thumb_w + THUMB_ITEM_W_PAD)
                slot = QRect(slot.x() + (slot.width() - width) // 2, slot.y(), width, slot.height())
            # 横页的页码留在原来的位置，边框只包住预览，避免小横页看起来像方块。
            if slot.height() - THUMB_ITEM_H_PAD < thumb_w:
                footer += self.label_height
        return slot.adjusted(pad, pad, -pad, -pad - footer)

    def paint(self, painter, option, index) -> None:
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        focused = bool(option.state & QStyle.StateFlag.State_HasFocus)
        rect = self.card_rect(option.rect)
        if rect.width() < 8 or rect.height() < 8:
            return
        (sel_pen, hover_bg, hover_pen, idle_pen, idle_bg,
         accent_color, muted_color, check_pen, focus_pen) = self._theme_paint_cache()
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        if selected:
            painter.setPen(sel_pen)
            painter.setBrush(hover_bg)
        elif hover:
            painter.setPen(hover_pen)
            painter.setBrush(hover_bg)
        else:
            painter.setPen(idle_pen)
            painter.setBrush(idle_bg)
        painter.drawRoundedRect(QRectF(rect), 10, 10)

        label_h = self.label_height
        label_y = option.rect.bottom() - self.inset - self.footer_height - label_h
        icon_area = QRect(
            rect.x() + 8,
            rect.y() + 8,
            max(1, rect.width() - 16),
            max(1, label_y + 1 - rect.y() - 16),
        )
        view = self.parent()
        resizing = view._resize_anchor is not None or view._zoom_settling
        pix = index.data(PageListModel.ResizePreviewRole if resizing else Qt.ItemDataRole.DecorationRole)
        if isinstance(pix, QPixmap) and not pix.isNull():
            dpr = pix.devicePixelRatioF() or 1.0
            pw = pix.width() / dpr
            ph = pix.height() / dpr
            scale = min(icon_area.width() / pw, icon_area.height() / ph)
            dw, dh = pw * scale, ph * scale
            target = QRectF(
                icon_area.x() + (icon_area.width() - dw) / 2,
                icon_area.y() + (icon_area.height() - dh) / 2,
                dw,
                dh,
            )
            painter.drawPixmap(target, pix, QRectF(pix.rect()))
            painter.setOpacity(1.0)
            note_data = index.data(PageListModel.NoteMarkersRole)
            if note_data:
                (page_w, page_h), markers = note_data
                sx, sy = dw / page_w, dh / page_h
                painter.save()
                painter.setClipRect(target, Qt.ClipOperation.IntersectClip)
                for (x0, y0, x1, y1), color in markers:
                    marker = QRectF(target.x() + x0 * sx, target.y() + y0 * sy,
                                    (x1 - x0) * sx, (y1 - y0) * sy)
                    note_marker(color).render(painter, marker)
                painter.restore()

        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        painter.setFont(self._label_font(option.font, selected))
        painter.setPen(accent_color if selected else muted_color)
        label_rect = QRect(rect.x() + 4, label_y, rect.width() - 8, label_h)
        painter.drawText(
            label_rect,
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            text,
        )

        if selected:
            r = max(7.0, min(10.0, rect.width() / 10))
            cx = rect.right() - 12
            cy = rect.top() + 12
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent_color)
            painter.drawEllipse(QPointF(cx, cy), r, r)
            painter.setPen(check_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            mark = QPainterPath()
            mark.moveTo(cx - r * 0.45, cy)
            mark.lineTo(cx - r * 0.12, cy + r * 0.38)
            mark.lineTo(cx + r * 0.48, cy - r * 0.35)
            painter.drawPath(mark)
        # Clicking a gap leaves Qt's current index on the previous page.
        # Only the insertion line should mark the active paste location.
        if focused and not (self.parent().isWrapping() and self.parent().paste_gap() is not None):
            painter.setPen(focus_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(rect.adjusted(4, 4, -4, -4)), 8, 8)

        painter.restore()

    def sizeHint(self, option, index):
        hint = index.data(Qt.ItemDataRole.SizeHintRole)
        return hint + QSize(0, self.footer_height) if isinstance(hint, QSize) else super().sizeHint(option, index)


class PageListView(QListView):
    zoom_steps = pyqtSignal(int)
    box_selection_updated = pyqtSignal()

    def __init__(self, arrange: bool, parent=None) -> None:
        super().__init__(parent)
        self._arrange = arrange
        self._host = None
        self._resize_anchor = None
        self._zoom_settling = False
        self._zoom_settle_timer = QTimer(self)
        self._zoom_settle_timer.setSingleShot(True)
        self._zoom_settle_timer.setInterval(120)
        self._zoom_settle_timer.timeout.connect(self._finish_thumb_zoom)
        self._acc = 0
        self._drop_row: int | None = None
        self._drop_after = False
        self._paste_anchor = None
        self._pending_paste_gap = None
        self._highlight_rect = QRectF()
        self._highlight_opacity = 1.0
        self._drop_fade = QVariantAnimation(self)
        self._drop_fade.setDuration(240)
        self._drop_fade.valueChanged.connect(self._fade_highlight)
        self._drop_fade.finished.connect(self._clear_highlight)
        self.verticalScrollBar().valueChanged.connect(self._relocate_highlight)
        self.horizontalScrollBar().valueChanged.connect(self._relocate_highlight)
        self.setUniformItemSizes(False)  # 横竖混排时，各页卡片尺寸不同。
        self.setIconSize(QSize(THUMB_W, int(THUMB_W * THUMB_RATIO_DEFAULT)))
        self.setSelectionMode(QListView.SelectionMode.ExtendedSelection)
        self.setToolTip(tr('单击选择一页；Ctrl+单击加选或取消，Shift+单击连续选择。拖动调整顺序，Ctrl+拖动复制页面。'))
        if not arrange:
            self.setToolTip(self.toolTip() + '\n' + tr('Ctrl+滚轮缩放'))
        self.setItemDelegate(PageThumbDelegate(self))
        self.setMovement(QListView.Movement.Static)
        self.setViewMode(QListView.ViewMode.IconMode)
        # 侧栏始终由 _fit_thumbs 统一更新列数和卡片大小，避免 Qt 先按旧宽度换行。
        # 整理页面的卡片大小独立于窗口宽度，仍由 Qt 自动换行。
        self.setFlow(QListView.Flow.LeftToRight if arrange else QListView.Flow.TopToBottom)
        self.setWrapping(arrange)
        self.setResizeMode(QListView.ResizeMode.Adjust if arrange else QListView.ResizeMode.Fixed)
        self.setSpacing(12 if arrange else THUMB_LIST_SPACING)
        if not arrange:
            # 侧栏滚动条常驻，保证缩略图可用宽度不随内容变化。
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        # 落点由 paintEvent 自己画：Qt 自带的指示器只在 dragMoveEvent 交给基类
        # 处理时才会更新，而这里的落点规则是自己定的。
        self.setDropIndicatorShown(False)
        self.setDragDropMode(QListView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    def indexAt(self, point):
        index = super().indexAt(point)
        # 悬浮条所在行的空白仍可用于取消选择和定位粘贴。
        if (self._arrange and index.isValid()
                and point.y() > self.visualRect(index).bottom() - self.itemDelegate().footer_height):
            return QModelIndex()
        return index

    def _drop_target(self, pos) -> tuple[int, bool]:
        """返回目标页索引或插入位置，以及是否直接指向页间空隙。"""
        hit = self.indexAt(pos)
        if hit.isValid():
            return hit.row(), False
        if self.isWrapping():
            # 只吸附同一行相邻两页之间的窄缝，其余空白仍表示文档末尾。
            offset = QPoint(self.spacing(), 0)
            left, right = self.indexAt(pos - offset), self.indexAt(pos + offset)
            if left.isValid() and right.row() == left.row() + 1:
                return right.row(), True
        return self.model().rowCount(), True

    def _preview_drop(self, pos, moving_from=None):
        row, at_gap = self._drop_target(pos)
        # 向后移动标在前一页右侧，向前移动或复制标在后一页左侧。
        after = (moving_from is not None and row > moving_from) or row == self.model().rowCount()
        self._set_drop_row(row - 1 if at_gap and after else row, after=after)

    def paste_gap(self):
        if self._paste_anchor is not None and self.model() is not None:
            pages,position,selection=self._paste_anchor
            if pages is self.model().ws.pages and selection==self.model().ws.selected:
                return position
        return None

    def clear_paste_gap(self,*_):
        if self._paste_anchor is not None:
            self._paste_anchor=None
            self.viewport().update()

    def selection_paste_changed(self,*_):
        if self._paste_anchor is not None and self.paste_gap() is None:
            self.clear_paste_gap()

    def _gap_at(self,point):
        """Inspect nearby cards only, including gaps in a wrapped page grid."""
        count=self.model().rowCount()
        candidates={}
        for dx,dy in ((0,-12),(0,12),(-12,0),(12,0),(0,-24),(0,24),(-24,0),(24,0)):
            index=self.indexAt(point+QPoint(dx,dy))
            if index.isValid():
                candidates[index.row()]=self.visualRect(index)
        if not candidates:
            if count and point.y()<self.visualRect(self.model().index(0)).top():
                return 0
            return count
        def distance(rect):
            return max(rect.left()-point.x(),0,point.x()-rect.right())+max(rect.top()-point.y(),0,point.y()-rect.bottom())
        row=min(candidates,key=lambda value:distance(candidates[value]))
        rectangle=candidates[row]
        if not self.isWrapping() or point.y()<rectangle.top() or point.y()>rectangle.bottom():
            return row if point.y()<rectangle.center().y() else row+1
        return row if point.x()<rectangle.center().x() else row+1

    def _select_paste_gap(self,position):
        self._paste_anchor=(self.model().ws.pages,position,frozenset(self.model().ws.selected))
        self.viewport().update()
        if self._host is not None:
            caption=tr('第 {p0} 页前', p0=f'{position + 1}') if position<self.model().rowCount() else tr('文档末尾')
            self._host.statusBar().showMessage(self._host.shortcut_manager.hint('edit.paste_pages', tr('粘贴位置：{p0} · 粘贴为页面', p0=f'{caption}')),5000)

    def mousePressEvent(self,event):
        self._pending_paste_gap=None
        if event.button()==Qt.MouseButton.LeftButton:
            self.clear_paste_gap()
            if self.model() is not None and not event.modifiers() and not self.indexAt(event.position().toPoint()).isValid():
                point=event.position().toPoint()
                self._pending_paste_gap=(point,self._gap_at(point))
        super().mousePressEvent(event)

    def mouseMoveEvent(self,event):
        if self._pending_paste_gap is not None:
            if (event.position().toPoint()-self._pending_paste_gap[0]).manhattanLength()>QApplication.startDragDistance():
                self._pending_paste_gap=None
        super().mouseMoveEvent(event)
        if self.state() == self.State.DragSelectingState:
            self.box_selection_updated.emit()

    def mouseReleaseEvent(self,event):
        pending=self._pending_paste_gap
        self._pending_paste_gap=None
        box_selecting = self.state() == self.State.DragSelectingState
        super().mouseReleaseEvent(event)
        if box_selecting:
            self.box_selection_updated.emit()
        if (pending is not None and event.button()==Qt.MouseButton.LeftButton
                and (event.position().toPoint()-pending[0]).manhattanLength()<=QApplication.startDragDistance()):
            self._select_paste_gap(pending[1])

    def add_page_paste_action(self,menu,point):
        if self._host is None:
            return
        hit=self.indexAt(point)
        if hit.isValid():
            if hit.row() not in self.model().ws.target_indices():
                self.setCurrentIndex(hit)
                self.selectionModel().select(hit,QItemSelectionModel.SelectionFlag.ClearAndSelect)
            menu.addAction(self._host.copy_pages_action)
            menu.addSeparator()
            rows=self.model().ws.target_indices()
            position=max(rows)+1 if hit.row() in rows else hit.row()+1
        else:
            position=self._gap_at(point)
        caption=tr('在第 {p0} 页后粘贴为页面', p0=f'{position}') if position else tr('在文档开头粘贴为页面')
        binding=self._host.shortcut_manager.label('edit.paste_pages')
        action=menu.addAction(caption+('\t'+binding if binding else ''))
        action.setEnabled(self._host.paste_pages_action.isEnabled())
        action.triggered.connect(lambda:self._host.paste_pages(at_index=position,target_view=self))
        return action

    def contextMenuEvent(self,event):
        menu=QMenu(self)
        self.add_page_paste_action(menu,event.pos())
        menu.exec(event.globalPos())

    def _arrange_insertion_line(self, card: QRectF, after: bool):
        # The slot also reserves a toolbar below the thumbnail. Never extend
        # a paste or drag marker into that space.
        offset = self.spacing() / 2 + self.itemDelegate().inset
        x = card.right() + offset if after else card.left() - offset
        return QPointF(x, card.top() + 5), QPointF(x, card.bottom() - 5)

    def _paint_paste_gap(self):
        position=self.paste_gap()
        count=self.model().rowCount() if self.model() is not None else 0
        if position is None or not count:
            return
        index=min(position,count-1)
        rectangle=self.visualRect(self.model().index(index))
        if self.isWrapping() and (position==count or position>0 and abs(self.visualRect(self.model().index(position-1)).top()-rectangle.top())<3):
            card = self.itemDelegate().card_rect(rectangle, centered=False)
            start, end = self._arrange_insertion_line(QRectF(card), position == count)
        else:
            y=rectangle.bottom()+4 if position==count else rectangle.top()-4
            start,end=QPointF(rectangle.left()+8,y),QPointF(rectangle.right()-8,y)
        painter=QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(ui_color('#0F766E')),3,Qt.PenStyle.SolidLine,Qt.PenCapStyle.RoundCap))
        painter.drawLine(start,end)
        painter.end()

    def _set_drop_row(self, row: int | None, *, after: bool = False) -> None:
        if row == self._drop_row and after == self._drop_after:
            return
        self._drop_row = row
        self._drop_after = after
        self._drop_fade.stop()
        self._highlight_opacity = 1.0
        if row is None or row < 0 or self.model() is None or row >= self.model().rowCount():
            self._clear_highlight()
            return
        self._move_highlight(self.model().index(row, 0))

    def _drag_rect(self, index):
        rect = self.visualRect(index)
        # 插入线按列槽的边界定位，不能跟着槽内居中的缩略图移动。
        return self.itemDelegate().card_rect(rect, centered=False) if self.isWrapping() else rect

    def _update_highlight(self):
        if not self._highlight_rect.isEmpty() and self.isVisible():
            # 两侧包含页间的插入线。
            pad = self.spacing() // 2 + PageThumbDelegate.inset + 3
            self.viewport().update(self._highlight_rect.adjusted(-pad, -3, pad, 3).toAlignedRect())

    def _move_highlight(self, index) -> None:
        if not self.isVisible():
            return
        self._update_highlight()
        self._highlight_rect = QRectF(self._drag_rect(index))
        self._update_highlight()

    def _fade_highlight(self, opacity) -> None:
        if not self.isVisible():
            return
        self._highlight_opacity = float(opacity)
        self._update_highlight()

    def _clear_highlight(self) -> None:
        self._update_highlight()
        self._highlight_rect = QRectF()

    def _relocate_highlight(self) -> None:
        if self._drop_row is not None and self.model() is not None and 0 <= self._drop_row < self.model().rowCount():
            self._move_highlight(self.model().index(self._drop_row, 0))

    def _show_landing(self, row) -> None:
        if sip.isdeleted(self) or not self.isVisible():
            return
        index = self.model().index(row, 0)
        if not index.isValid():
            return
        self.scrollTo(index)
        self._move_highlight(index)
        self._drop_fade.setStartValue(1.0)
        self._drop_fade.setEndValue(0.0)
        self._drop_fade.start()

    def startDrag(self, supportedActions) -> None:
        indexes = self.selectedIndexes()
        index = self.currentIndex()
        if not indexes:
            return
        if index not in indexes:
            index = indexes[0]
        # 抓取已显示的缩略图，不为拖动重新解析或渲染 PDF。
        rect = self._drag_rect(index).intersected(self.viewport().rect())
        if rect.isEmpty():
            return
        pix = self.viewport().grab(rect)
        if pix.width() > 56 or pix.height() > 72:
            pix = pix.scaled(56, 72, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        drag = QDrag(self)
        drag.setMimeData(self.model().mimeData(indexes))
        drag.setPixmap(pix)
        drag.setHotSpot(QPoint(pix.width() // 2, pix.height() // 2))
        self.model().drag_source_ws = self.model().ws
        sidebar = getattr(self._host, 'immersive', None) if not self._arrange else None
        try:
            if sidebar is not None:
                sidebar.begin_page_drag()
            drag.exec(Qt.DropAction.MoveAction | Qt.DropAction.CopyAction)
        finally:
            if sidebar is not None:
                sidebar.end_page_drag()
            self.model().drag_source_ws = None
            self._set_drop_row(None)
            drag.deleteLater()

    def _accept_page_drag(self, event):
        model = self.model()
        source_ws = getattr(model, 'drag_source_ws', None) or model.ws
        copy = source_ws is not model.ws or bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        mime = event.mimeData()
        first_row = mime.property('firstDraggedPage')
        if first_row is None:
            try:
                first_row = min(int(row) for row in bytes(mime.data(MIME)).decode("utf-8").split(","))
            except (ValueError, UnicodeDecodeError):
                self._set_drop_row(None)
                event.ignore()
                return
        self._preview_drop(event.position().toPoint(), None if copy else first_row)
        event.setDropAction(Qt.DropAction.CopyAction if copy else Qt.DropAction.MoveAction)
        event.accept()

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasFormat(MIME):
            self._accept_page_drag(event)
            return
        if _document_paths_from_mime(event.mimeData()):
            model = self.model()
            if model is not None and not model.store.operation_reason(model.ws.pages, "modify"):
                self._preview_drop(event.position().toPoint())
                event.acceptProposedAction()
                return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasFormat(MIME):
            self._accept_page_drag(event)
            return
        if _document_paths_from_mime(event.mimeData()):
            model = self.model()
            if model is not None and not model.store.operation_reason(model.ws.pages, "modify"):
                self._preview_drop(event.position().toPoint())
                event.acceptProposedAction()
                return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._set_drop_row(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        model = self.model()
        pdf_paths = _document_paths_from_mime(event.mimeData())
        if pdf_paths:
            at_index, _ = self._drop_target(event.position().toPoint())
            self._set_drop_row(None)
            host = self._host or self.window()
            if hasattr(host, "insert_dropped_files") and host.insert_dropped_files(
                pdf_paths, at_index=at_index, target_view=self
            ):
                event.acceptProposedAction()
                return
            event.ignore()
            return
        if not event.mimeData().hasFormat(MIME):
            event.ignore()
            return
        if model.store.operation_reason(model.ws.pages, "modify"):
            self._set_drop_row(None)
            event.ignore()
            return
        try:
            sources = [int(row) for row in bytes(event.mimeData().data(MIME)).decode("utf-8").split(",")]
        except (ValueError, UnicodeDecodeError):
            self._set_drop_row(None)
            event.ignore()
            return
        self._set_drop_row(None)
        source_ws = getattr(model, "drag_source_ws", None) or model.ws
        model.drag_source_ws = None
        if not sources or any(row < 0 or row >= len(source_ws.pages) for row in sources):
            event.ignore()
            return
        dest, at_gap = self._drop_target(event.position().toPoint())
        if source_ws is not model.ws or event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            host = self._host or self.window()
            if hasattr(host, "insert_pages_from_workspace") and host.insert_pages_from_workspace(
                source_ws, sources, at_index=dest, target_view=self
            ):
                event.setDropAction(Qt.DropAction.CopyAction)
                event.accept()
            else:
                event.ignore()
            return
        previous_pages = model.ws.pages
        model.ws.move_pages(sources, dest, at_gap=at_gap)
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()
        if model.ws.pages is previous_pages:
            return
        model.update_reordered_rows(previous_pages)
        model.reordered.emit()
        landing = model.ws.selected_index
        if landing is not None:
            QTimer.singleShot(0, lambda: self._show_landing(landing))

    def begin_sidebar_resize(self):
        if not self.isVisible() or not self.model().rowCount():
            return
        self._host._thumb_timer.stop()
        first = self.indexAt(QPoint(self.spacing(), 0))
        if not first.isValid():
            first = self.indexAt(QPoint(self.spacing(), self.spacing()))
        bar = self.verticalScrollBar()
        at_end = bar.maximum() > 0 and bar.value() == bar.maximum()
        self._resize_anchor = (first.row(), self.visualRect(first).top(), at_end)

    def finish_sidebar_resize(self):
        if self._host is None or not self.isVisible():
            self._resize_anchor = None
            return
        self._host._thumb_timer.stop()
        self._host._fit_thumbs()
        self._resize_anchor = None
        self.viewport().update()

    def restore_sidebar_anchor(self):
        first, top, at_end = self._resize_anchor
        if at_end:
            self.scrollToBottom()
        elif 0 <= first < self.model().rowCount():
            rect = self.visualRect(self.model().index(first))
            bar = self.verticalScrollBar()
            bar.setValue(bar.value() + rect.top() - max(top, 1 - rect.height()))

    def sidebar_width(self):
        return sidebar_thumb_width(self.width(), self.verticalScrollBar().sizeHint().width())

    def begin_thumb_zoom(self):
        self._zoom_settling = True
        self._zoom_settle_timer.start()

    def _finish_thumb_zoom(self):
        if not self._zoom_settling:
            return
        self._zoom_settling = False
        if self.isVisible():
            self.viewport().update()

    def reset(self):
        self._resize_anchor = None
        self._zoom_settling = False
        self._zoom_settle_timer.stop()
        super().reset()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        self._paint_paste_gap()
        rect = self._highlight_rect
        if rect.isEmpty():
            return
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(self._highlight_opacity)
        painter.setPen(QPen(QColor(ui_color("#0D9488")), 2))
        landing = QColor(ui_color("accent"))
        landing.setAlpha(22 if self._arrange else 56)
        painter.setBrush(landing)
        if self._arrange:
            painter.drawRoundedRect(rect, 10, 10)
        else:
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 8, 8)
        if self._drop_row is not None:
            painter.setPen(QPen(QColor(ui_color("#0D9488")), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            if self.isWrapping():
                start, end = self._arrange_insertion_line(rect, self._drop_after)
            else:
                y = rect.bottom() - 4 if self._drop_after else rect.top() + 4
                start, end = QPointF(rect.left() + 12, y), QPointF(rect.right() - 12, y)
            painter.drawLine(start, end)
        painter.end()

    def event(self, event) -> bool:
        # 整行居中后的两侧留白属于列表本身，Qt 只为视口转发滚轮事件。
        if (event.type() == QEvent.Type.Wheel and not self.viewportMargins().isNull()
                and not self.viewport().geometry().contains(event.position().toPoint())):
            self.wheelEvent(event, over_margin=True)
            return True
        return super().event(event)

    def wheelEvent(self, event: QWheelEvent, *, over_margin=False) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._acc, steps = wheel_zoom_steps(self._acc, event.angleDelta().y())
            if steps:
                anchor = QModelIndex() if self._arrange or over_margin else self.indexAt(event.position().toPoint())
                self.zoom_steps.emit(steps)
                if anchor.isValid():
                    self.scrollTo(anchor, self.ScrollHint.EnsureVisible)
            event.accept()
            return
        super().wheelEvent(event)


class PreviewView(QGraphicsView):
    zoom_steps = pyqtSignal(int, QPointF)
    page_step = pyqtSignal(int)
    view_changed = pyqtSignal()
    reading_colors_changed = pyqtSignal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._acc = 0
        self._scene = QGraphicsScene(self)
        self.page_rects = []
        self.fit_page_size = (0, 0)
        self._page_tops = []
        self._page_bottoms = []
        self._rows = []
        self._row_rects = []
        self._page_rows = []
        self.spread = False
        self.page_columns = 1
        self._visibility_signature = None
        self._page_scroll_acc = 0
        self.layout_generation = 0
        self.page_signature = None
        self.active_page = 0
        self.neighbors = {}
        self.search_areas = {}
        self.spoken_line = None
        self.note_markers = {}
        self.current_search = -1
        self.reading_colors = ReadingColors()
        self.borderless = False
        self._reading_color_cache = OrderedDict()
        self._reading_color_pixmaps = OrderedDict()
        self._reading_color_pending = None
        self._bg_cache = None
        self._reading_color_signals = RenderSignals(self)
        self._reading_color_signals.done.connect(self._on_reading_color, Qt.ConnectionType.QueuedConnection)
        self._item = ReadingPixmapItem(self)
        self._scene.addItem(self._item)
        self._detail = ReadingPixmapItem(self)
        self._detail.setZValue(1)
        self._scene.addItem(self._detail)
        self._other_details = {}
        self.setScene(self._scene)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setProperty("themeCanvas", "#F4F7F6")
        self._apply_canvas_background(QColor(ui_color("#F4F7F6")))
        # 画布每帧都填充底色；允许 Qt 在平移时复用屏幕上已有的像素。
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        # 缩放时平滑复用页图；选区变化时整幅刷新视口，避免局部采样取整导致文字偏移一个像素。
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setAcceptDrops(False)
        self.viewport().setAcceptDrops(False)
        self.horizontalScrollBar().valueChanged.connect(self.view_changed)
        self.verticalScrollBar().valueChanged.connect(self.view_changed)

    def photo(self) -> QPixmap:
        return self._item.pixmap()

    def pan_by(self, delta: QPoint) -> None:
        horizontal, vertical = self.horizontalScrollBar(), self.verticalScrollBar()
        old_x, old_y = horizontal.value(), vertical.value()
        rtl = self.isRightToLeft()
        mode = self.viewportUpdateMode()
        with QSignalBlocker(self):
            self.setViewportUpdateMode(self.ViewportUpdateMode.NoViewportUpdate)
            try:
                horizontal.setValue(old_x + (delta.x() if rtl else -delta.x()))
                vertical.setValue(old_y - delta.y())
            finally:
                self.setViewportUpdateMode(mode)
        dx, dy = old_x - horizontal.value(), old_y - vertical.value()
        if not (dx or dy):
            return
        if rtl:
            dx = -dx
        canvas = self.viewport()
        # 仅按实际可见的悬浮按钮收窄滚动矩形，避免无悬浮遮挡时整幅重画。
        left_inset = 0
        right_inset = 0
        host = self.window()
        immersive = getattr(host, 'immersive', None)
        if immersive is not None and immersive.edge.isVisible():
            left_inset = max(left_inset, immersive.edge.x() + immersive.edge.width() + 2)
        orb = getattr(host, 'reading_orb', None)
        if orb is not None and orb.isVisible():
            orb_rect = orb.geometry().translated(-canvas.pos())
            if orb_rect.center().x() < canvas.width() / 2:
                left_inset = max(left_inset, orb_rect.right() + 4)
            else:
                right_inset = max(right_inset, canvas.width() - orb_rect.left() + 4)
        middle = canvas.rect().adjusted(left_inset, 0, -right_inset, 0)
        if middle.isEmpty() or not canvas.childrenRegion().isEmpty():
            canvas.update()
        elif left_inset == 0 and right_inset == 0:
            canvas.scroll(dx, dy)
        else:
            canvas.scroll(dx, dy, middle)
            canvas.update(QRegion(canvas.rect()).subtracted(QRegion(middle)))
        self.view_changed.emit()

    def setBackgroundBrush(self, brush) -> None:
        self._bg_cache = None
        super().setBackgroundBrush(brush)
        color = brush.color() if hasattr(brush, 'color') else QColor(brush)
        if color.isValid():
            pal = self.palette()
            if pal.color(pal.ColorRole.Window) != color or pal.color(pal.ColorRole.Base) != color:
                pal.setColor(pal.ColorRole.Window, color)
                pal.setColor(pal.ColorRole.Base, color)
                self.setPalette(pal)
            if not self.autoFillBackground():
                self.setAutoFillBackground(True)

    def _apply_canvas_background(self, color: QColor) -> None:
        self.setBackgroundBrush(color)

    def set_reading_colors(self, colors):
        if colors != self.reading_colors:
            self.reading_colors = colors
            self._reading_color_cache.clear()
            self._reading_color_pixmaps.clear()
            self.reading_colors_changed.emit()
        self._bg_cache = None
        background = ((colors.paper if colors.enabled else '#FFFFFF') if self.borderless else
                      colors.canvas if colors.enabled else ui_color('#F4F7F6'))
        self._apply_canvas_background(QColor(background))
        self.resetCachedContent()
        self.viewport().update()

    def set_borderless(self, enabled):
        if enabled == self.borderless:
            return
        if enabled:
            self._saved_scroll_policies = (self.horizontalScrollBarPolicy(), self.verticalScrollBarPolicy())
        self.borderless = enabled
        horizontal, vertical = ((Qt.ScrollBarPolicy.ScrollBarAlwaysOff,) * 2 if enabled else self._saved_scroll_policies)
        self.setHorizontalScrollBarPolicy(horizontal)
        self.setVerticalScrollBarPolicy(vertical)
        self.set_reading_colors(self.reading_colors)

    def reading_image(self, pixmap):
        key = pixmap.cacheKey()
        cached = self._reading_color_cache.get(key)
        if cached is not None:
            self._reading_color_cache.move_to_end(key)
            return cached
        image = pixmap.toImage()
        if self._reading_color_pending is None and not image.isNull():
            self._reading_color_pending = (key, self.reading_colors)
            QThreadPool.globalInstance().start(ReadingColorJob(
                self.reading_colors, image, self._reading_color_pending, self._reading_color_signals))
        return image

    def reading_pixmap(self, pixmap):
        """已换色页面缓存为原生 QPixmap，避免每帧对 Indexed8 做软件调色板查表。"""
        key = pixmap.cacheKey()
        pm = self._reading_color_pixmaps.get(key)
        if pm is not None:
            self._reading_color_pixmaps.move_to_end(key)
            return pm
        cached = self._reading_color_cache.get(key)
        if cached is not None:
            self._reading_color_cache.move_to_end(key)
            pm = QPixmap.fromImage(cached)
            pm.setDevicePixelRatio(cached.devicePixelRatio())
            self._reading_color_pixmaps[key] = pm
            while len(self._reading_color_pixmaps) > 6:
                self._reading_color_pixmaps.popitem(last=False)
            return pm
        return self.reading_image(pixmap)

    def _on_reading_color(self, key, image):
        self._reading_color_pending = None
        # Keep the indexed image: Qt draws it directly without a full-page QPixmap conversion.
        if key[1] == self.reading_colors and self.reading_colors.enabled and image.sizeInBytes() <= READING_CACHE_BYTES:
            self._reading_color_cache[key[0]] = image
            self._reading_color_pixmaps.pop(key[0], None)
            while (len(self._reading_color_cache) > 32 or sum(
                    item.sizeInBytes() for item in self._reading_color_cache.values()) > READING_CACHE_BYTES):
                evicted, _ = self._reading_color_cache.popitem(last=False)
                self._reading_color_pixmaps.pop(evicted, None)
        self.viewport().update()

    def set_pages(self, signature, sizes, *, spread=False, columns=None) -> bool:
        # A size edit keeps the source and rotation but invalidates every layer's geometry.
        signature = (signature, tuple(sizes))
        columns = columns if columns is not None else (2 if spread else 1)
        if signature == self.page_signature and columns == self.page_columns:
            return False
        same_geometry = (columns == self.page_columns and self.page_signature is not None
                         and signature[1] == self.page_signature[1])
        self.page_signature = signature
        self.page_columns = columns
        self.spread = spread = columns > 1
        self.layout_generation += 1
        self.clear_photo()
        self.note_markers.clear()
        for item in self.neighbors.values():
            self._scene.removeItem(item)
        self.neighbors.clear()
        if same_geometry:
            # A new page order still invalidates images and annotation hit tests.
            self.resetCachedContent()
            return True
        self.page_rects = []
        self._rows = []
        self._row_rects = []
        self._page_rows = []
        width = max((w for w, h in sizes), default=0)
        self.fit_page_size = (width, max((h for w, h in sizes), default=0))
        if columns == 4:
            cell_width = width
            cell_height = self.fit_page_size[1]
            width = cell_width * 2 + 12 if sizes else 0
            height = cell_height * 2 + 16
            y = 0
            for start in range(0, len(sizes), 4):
                pages = range(start, min(start + 4, len(sizes)))
                for offset, index in enumerate(pages):
                    w, h = sizes[index]
                    x = (offset % 2) * (cell_width + 12) + (cell_width - w) / 2
                    top = y + (offset // 2) * (cell_height + 16) + (cell_height - h) / 2
                    self.page_rects.append(QRectF(x, top, w, h))
                    self._page_rows.append(len(self._rows))
                self._rows.append(pages)
                self._row_rects.append(QRectF(0, y, width, height))
                y += height + 16
            self._page_tops = [r.top() for r in self._row_rects]
            self._page_bottoms = [r.bottom() for r in self._row_rects]
            self._scene.setSceneRect(QRectF(0, 0, width, max(0, y - 16)))
            self.resetCachedContent()
            return True
        # 双页从第 1、2 页开始配对；只有一页时仍居中显示。
        paired = spread and len(sizes) > 1
        left = max((w for w, h in sizes[::2]), default=0)
        right = max((w for w, h in sizes[1::2]), default=left)
        if paired:
            if len(sizes) % 2:
                right = max(right, sizes[-1][0])
            width = max(width, left + 12 + right)
        spine = (width + left - right - 12) / 2
        y = 0
        index = 0
        while index < len(sizes):
            row = range(index, min(index + (2 if paired else 1), len(sizes)))
            height = max(sizes[i][1] for i in row)
            for i in row:
                w, h = sizes[i]
                x = (width - w) / 2
                if paired:
                    x = spine - w if i == index else spine + 12
                self.page_rects.append(QRectF(x, y, w, h))
                self._page_rows.append(len(self._rows))
            self._rows.append(row)
            bounds = self.page_rects[index].united(self.page_rects[row.stop - 1])
            if paired and len(row) == 1:
                # 末尾未配对页保留右侧空位，维持左右页的位置。
                w, h = sizes[index]
                bounds = bounds.united(QRectF(spine + 12, y, w, h))
            self._row_rects.append(bounds)
            y += height + 16
            index = row.stop
        # 按整行索引，混合横竖页的左右页底边不一定有序。
        self._page_tops = [r.top() for r in self._row_rects]
        self._page_bottoms = [r.bottom() for r in self._row_rects]
        self._scene.setSceneRect(QRectF(0, 0, width, max(0, y - 16)))
        self.resetCachedContent()
        return True

    def visible_pages(self, rect):
        start = bisect_left(self._page_bottoms, rect.top())
        end = bisect_right(self._page_tops, rect.bottom())
        return (i for row in self._rows[start:end] for i in row
                if self.is_page_shown(i) and self.page_rects[i].intersects(rect))

    def _row_at_y(self, y):
        index = min(bisect_left(self._page_bottoms, y), len(self._rows) - 1)
        if index > 0 and y < self._page_tops[index]:
            if y - self._page_bottoms[index - 1] <= self._page_tops[index] - y:
                index -= 1
        return index

    def page_at_y(self, y):
        row = self._row_at_y(y)
        if row < 0:
            return -1
        pages = self._rows[row]
        return self.active_page if self.active_page in pages else pages.start

    def page_at_point(self, point):
        row = self._row_at_y(point.y())
        if row >= 0:
            for index in self._rows[row]:
                if self.is_page_shown(index) and self.page_rects[index].contains(point):
                    return index
        return -1

    def pages_in_spread(self, index):
        return self._rows[self._page_rows[index]] if 0 <= index < len(self.page_rects) else range(0)

    def spread_rect(self, index):
        return self._row_rects[self._page_rows[index]]

    def is_page_shown(self, index):
        return (not (self.spread and getattr(self, 'fit_page', False))
                or index in self.pages_in_spread(self.active_page))

    def update_page_visibility(self):
        isolated = self.spread and getattr(self, 'fit_page', False)
        pages = self.pages_in_spread(self.active_page)
        signature = (self.layout_generation, isolated, pages.start if isolated else None)
        if signature == self._visibility_signature:
            return
        if self._visibility_signature is None or self._visibility_signature[:2] != signature[:2]:
            self._page_scroll_acc = 0
        self._visibility_signature = signature
        for index, item in self.neighbors.items():
            item.setVisible(self.is_page_shown(index))
        self.resetCachedContent()
        self.viewport().update()

    def _page_has_opaque_pixmap(self, index: int) -> bool:
        item = self._item if index == self.active_page else self.neighbors.get(index)
        if item is None or not item.isVisible():
            return False
        pm = item.pixmap()
        return not pm.isNull() and not pm.hasAlphaChannel()

    def _bg_paint_cache(self):
        key = (current_theme().key, self.reading_colors)
        if self._bg_cache is not None and self._bg_cache[0] == key:
            return self._bg_cache[1]
        paper = QColor(self.reading_colors.paper) if self.reading_colors.enabled else QColor(Qt.GlobalColor.white)
        shadow = QColor(ui_color("#E4EAE7"))
        pen = QPen(QColor(ui_color("#D7E3DF")))
        pen.setCosmetic(True)
        bundle = (paper, shadow, pen)
        self._bg_cache = (key, bundle)
        return bundle

    def drawBackground(self, painter, rect) -> None:
        visible = list(self.visible_pages(rect))
        # 放大浏览时若单页不透明位图已完全覆盖曝光区域，跳过背景、阴影和白底四重过度绘制。
        if len(visible) == 1:
            only = visible[0]
            page = self.page_rects[only]
            if page.contains(rect) and self._page_has_opaque_pixmap(only):
                return
        paper_color, shadow_color, border_pen = self._bg_paint_cache()
        bg_brush = self.backgroundBrush()
        # 单页占据视口主体时，只填充页外四周留白，跳过已被页面位图覆盖的中心区域。
        if len(visible) == 1 and self._page_has_opaque_pixmap(visible[0]):
            page = self.page_rects[visible[0]]
            if rect.top() < page.top():
                painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), page.top() - rect.top()), bg_brush)
            if rect.bottom() > page.bottom():
                painter.fillRect(QRectF(rect.left(), page.bottom(), rect.width(), rect.bottom() - page.bottom()), bg_brush)
            mid_top = max(rect.top(), page.top())
            mid_bot = min(rect.bottom(), page.bottom())
            if mid_bot > mid_top:
                if rect.left() < page.left():
                    painter.fillRect(QRectF(rect.left(), mid_top, page.left() - rect.left(), mid_bot - mid_top), bg_brush)
                if rect.right() > page.right():
                    painter.fillRect(QRectF(page.right(), mid_top, rect.right() - page.right(), mid_bot - mid_top), bg_brush)
        else:
            super().drawBackground(painter, rect)
        if not visible:
            return
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        scale = max(self.transform().m11(), .001)
        sx, sy = 2.0 / scale, 3.0 / scale
        for index in visible:
            page = self.page_rects[index]
            opaque = self._page_has_opaque_pixmap(index)
            if self.borderless:
                if not opaque:
                    painter.fillRect(page.intersected(rect), paper_color)
                continue
            # 仅绘制右侧与底部可见阴影条，避免填满整页面积后再被页面覆盖。
            right_shadow = QRectF(page.right(), page.top() + sy, sx, page.height())
            if right_shadow.intersects(rect):
                painter.fillRect(right_shadow, shadow_color)
            bottom_shadow = QRectF(page.left() + sx, page.bottom(), page.width(), sy)
            if bottom_shadow.intersects(rect):
                painter.fillRect(bottom_shadow, shadow_color)
            if not opaque:
                painter.fillRect(page.intersected(rect), paper_color)
            painter.setPen(border_pen)
            painter.drawRect(page)
        painter.restore()

    def jump_to_page(self, index) -> None:
        if 0 <= index < len(self.page_rects):
            rect = self.spread_rect(index)
            if getattr(self, 'fit_page', False):
                self.centerOn(rect.center())
                return
            height = self.viewport().height() / self.transform().m11()
            self.centerOn(rect.center().x(), rect.top() + height / 2 - 4)

    def set_neighbor(self, index, image) -> None:
        item = self.neighbors.get(index)
        if item is None:
            item = ReadingPixmapItem(self)
            self._scene.addItem(item)
            self.neighbors[index] = item
        item._neighbor_index = index
        rect = self.page_rects[index]
        item.setPixmap(QPixmap.fromImage(image))
        item.setTransform(QTransform.fromScale(rect.width() / image.width(), rect.height() / image.height()))
        item.setPos(rect.topLeft())
        item.setVisible(self.is_page_shown(index))

    def set_note_markers(self, index, markers) -> None:
        self.note_markers[index] = tuple((QRectF(x0, y0, x1 - x0, y1 - y0), color)
                                         for (x0, y0, x1, y1), color in markers)
        self.viewport().update()

    def set_search_results(self, results, current):
        self.search_areas = {}
        for index, (page, points) in enumerate(results):
            self.search_areas.setdefault(page, []).append((index, points))
        self.current_search = current
        self.viewport().update()

    def jump_to_search(self, page, points):
        if 0 <= page < len(self.page_rects):
            origin = self.page_rects[page].topLeft()
            polygon = QPolygonF([origin + QPointF(x, y) for x, y in points])
            self.ensureVisible(polygon.boundingRect(), 48, 72)

    def drawForeground(self, painter, rect) -> None:
        super().drawForeground(painter, rect)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        scale = max(self.transform().m11(), .001)
        for page in self.visible_pages(rect):
            origin = self.page_rects[page].topLeft()
            if self.spoken_line and self.spoken_line[0] == page:
                painter.fillPath(self.spoken_line[1].translated(origin), QColor(255, 193, 7, 96))
            for index, points in self.search_areas.get(page, ()):
                polygon = QPolygonF([origin + QPointF(x, y) for x, y in points])
                active = index == self.current_search
                painter.setBrush(QColor(255, 153, 0, 105) if active else QColor(255, 224, 70, 75))
                pen = QPen(QColor("#B45309") if active else QColor(220, 175, 0, 100))
                pen.setCosmetic(True)
                painter.setPen(pen)
                painter.drawPolygon(polygon)
            for note, color in self.note_markers.get(page, ()):
                marker = note.translated(origin)
                if max(marker.width(), marker.height()) * scale < 20:
                    center = marker.center()
                    size = 20 / scale
                    marker = QRectF(center.x() - size / 2, center.y() - size / 2, size, size)
                if marker.intersects(rect):
                    note_marker(color).render(painter, marker)
        painter.restore()

    def set_photo(self, pix: QPixmap, dpr: float, page_size=None) -> None:
        self._item.setPixmap(pix)
        width, height = page_size or (pix.width() / max(dpr, 1), pix.height() / max(dpr, 1))
        self._item.setTransform(QTransform.fromScale(width / pix.width(), height / pix.height()))
        # 场景坐标固定为 PDF 点，重绘换分辨率不会改变滚动位置。
        if self.page_rects:
            self._item.setPos(self.page_rects[self.active_page].topLeft())
        else:
            self._scene.setSceneRect(QRectF(0, 0, width, height))
        self._item.setZValue(0.5)

    def detail_item(self, index):
        return self._detail if index == self.active_page else self._other_details.get(index)

    def set_detail(self, image: QImage, position: tuple[float, float], scale: float, index=None) -> None:
        if index is None:
            index = self.active_page
        item = self.detail_item(index)
        if item is None:
            item = ReadingPixmapItem(self)
            item.setZValue(1)
            self._scene.addItem(item)
            self._other_details[index] = item
        item.setPixmap(QPixmap.fromImage(image))
        item.setScale(1 / scale)
        item.setPos(*position)
        if self.page_rects:
            item.setPos(item.pos() + self.page_rects[index].topLeft())

    def clear_detail(self, index=None) -> None:
        if index is None or index == self.active_page:
            self._detail.setPixmap(QPixmap())
        for page in list(self._other_details):
            if index is None or index == page:
                self._scene.removeItem(self._other_details.pop(page))

    def content_width(self) -> float:
        return self._scene.sceneRect().width()

    def clear_photo(self) -> None:
        self.clear_detail()
        self._item.setPixmap(QPixmap())
        if not self.page_rects:
            self.resetTransform()
            self._scene.setSceneRect(QRectF())

    def wheelEvent(self, event: QWheelEvent) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._acc, steps = wheel_zoom_steps(self._acc, event.angleDelta().y())
            if steps:
                # 统一转换为 viewport 坐标作为缩放锚点，避免将来视图加边框时产生坐标偏移。
                anchor = QPointF(event.position()) - QPointF(self.viewport().pos())
                self.zoom_steps.emit(steps, anchor)
            event.accept()
            return
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if (self.spread and getattr(self, 'fit_page', False) and delta
                and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            if not event.buttons():
                self._page_scroll_acc, steps = wheel_zoom_steps(self._page_scroll_acc, delta)
                for _ in range(abs(steps)):
                    self.page_step.emit(-1 if steps > 0 else 1)
            event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event) -> None:
        if self.spread:
            from app.shortcuts import manager_for
            manager = manager_for(self)
            for command, direction in (('reader.previous_group', -1), ('reader.next_group', 1)):
                if manager.matches(command, event):
                    self.page_step.emit(direction)
                    event.accept()
                    return
        super().keyPressEvent(event)


class ConversionThread(QThread):
    progress = pyqtSignal(int, int, str)

    def __init__(
        self,
        pdf_path: str | None,
        output_path: str,
        page_indices: list[int] | None,
        parent: QObject | None = None,
        *,
        store: PdfStore | None = None,
        pages=None,
        content_mode='tables',
        expected_target=None,
        ocr_runtime=None,
        scan_indices=(),
        recheck_existing=True,
    ) -> None:
        super().__init__(parent)
        self.pdf_path = pdf_path
        self.output_path = output_path
        self.page_indices = page_indices
        self._cancelled = False
        self.store = store
        self.pages = list(pages) if pages is not None else None
        self.content_mode = content_mode
        self.expected_target = expected_target
        self.ocr_runtime = ocr_runtime
        self.scan_indices = tuple(scan_indices)
        self.recheck_existing = recheck_existing
        self.result = None
        self.report = None
        self.error_message = None

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        scratch = None
        try:
            from app.output import stamp
            from app.pdf2excel.converter import convert_pdf_to_excel

            def p_cb(cur: int, tot: int, msg: str) -> None:
                self.progress.emit(cur, tot, msg)

            def c_check() -> bool:
                return self._cancelled

            if c_check():
                raise InterruptedError()
            source_pdf = self.pdf_path
            indices = self.page_indices
            expected_source = None
            if source_pdf and self.store is not None and self.pages:
                expected_source = self.store._source(self.pages[0].source_id).disk_stamp
                if stamp(source_pdf) != expected_source:
                    raise PdfError(tr('源 PDF 在检查后发生变化，请重新打开后再转换。'))
            if self.scan_indices:
                candidates = [self.pages[i] for i in self.scan_indices]
                self.store.require_operation(candidates, 'copy')
                self.store.require_operation(candidates, 'content_edit')
            # 文件检查及工作区快照都属于耗时工作，不能放在 GUI 线程。
            if self.scan_indices or source_pdf is None or is_encrypted_file(source_pdf):
                if self.store is None or not self.pages:
                    raise PdfError("缺少转换所需的页面")
                p_cb(0, 0, tr('正在准备转换页面...'))
                scratch = TemporaryWorkspace('excel')
                tmp_pdf = str(Path(scratch.name) / 'workspace.pdf')
                self.store.require_operation(self.pages, "copy")
                from app.pdfworker import write_pdf
                write_pdf(self.store, self.pages, tmp_pdf, progress_callback=p_cb,
                                 options=WriteOptions(preserve_encryption=False, operation="copy"), cancel=c_check)
                source_pdf = tmp_pdf
                expected_source = None
                indices = None
            if c_check():
                raise InterruptedError()
            if self.scan_indices:
                from app.ocr.contracts import OCROptions, OCRError
                from app.ocr.service import run_ocr

                def ocr_progress(cur, tot, msg):
                    p_cb(cur, tot, tr('识别扫描页 · {p0}', p0=msg))

                ocr_progress(0, 0, tr('准备离线 OCR'))
                try:
                    recognized = run_ocr(
                        source_pdf, Path(scratch.name) / 'recognized.pdf', self.scan_indices,
                        OCROptions(runtime_dir=self.ocr_runtime, auto_orient=True), ocr_progress, c_check,
                    )
                except OCRError as exc:
                    raise PdfError(tr('OCR 未完成，未生成 Excel。\n{p0}', p0=str(exc))) from exc
                if recognized.failed_pages or set(recognized.processed_pages) != set(self.scan_indices):
                    details = '\n'.join(tr('所选第 {p0} 页：{p1}', p0=i + 1, p1=reason)
                                        for i, reason in recognized.failed_pages)
                    raise PdfError(tr('部分扫描页未完成识别，未生成 Excel。') + ('\n' + details if details else ''))
                source_pdf = recognized.output_path
            if c_check():
                raise InterruptedError()

            def excel_progress(cur, tot, msg):
                p_cb(cur, tot, tr('转换为 Excel · {p0}', p0=msg))

            excel_progress(0, 0, tr('正在准备工作簿'))
            self.result, self.report = convert_pdf_to_excel(
                source_pdf,
                self.output_path,
                page_indices=indices,
                progress_callback=excel_progress,
                cancel_check=c_check,
                content_mode=self.content_mode,
                expected_target=self.expected_target,
                expected_source=expected_source, scan_indices=self.scan_indices, ocr_runtime=self.ocr_runtime,
                recheck_existing=self.recheck_existing,
            )
        except (InterruptedError, OperationCancelled):
            self.error_message = tr('转换已被取消')
        except Exception as exc:
            self.error_message = tr('转换失败：{p0}', p0=f'{exc}')
        finally:
            if scratch:
                try:
                    scratch.cleanup()
                except OSError:
                    pass


class PageListModel(QAbstractListModel):
    NoteMarkersRole = Qt.ItemDataRole.UserRole + 1
    ResizePreviewRole = Qt.ItemDataRole.UserRole + 2
    reordered = pyqtSignal()
    busy = pyqtSignal()

    def __init__(self, ws: Workspace, store: PdfStore, parent=None, *, rendering=None) -> None:
        super().__init__(parent)
        self.ws = ws
        self.store = store
        self.rendering = rendering or RenderScheduler(store, self)
        self.thumb_visible = lambda key: True
        self.live_keys = lambda: {page.render_key for page in self.ws.pages}
        self.drag_source_ws: Workspace | None = None
        # 按最近使用排序，超出预算就从最久没用过的那头丢，防止放大后一直占着内存。
        self.thumbs: OrderedDict[tuple, tuple[QPixmap, int, tuple]] = OrderedDict()
        self._thumb_bytes = 0
        self._shown_bytes = 0
        self.shown: dict[tuple, QPixmap] = {}
        self.inflight: set[tuple] = set()
        self.signals = RenderSignals()
        self.signals.done.connect(self._on_thumb)
        self.icon_w = THUMB_W
        self._sidebar_widths = ()
        self.arrange = False
        self.dpr = 1.0
        # 比例同样按 (源文件, 原页码, 旋转) 缓存：转过之后 key 变了，比例自然重算。
        self._ratios: dict[tuple, float] = {}
        self._placeholders: dict[tuple[int, int], QPixmap] = {}
        self._rows_by_key = {}
        self._indexed_pages = None
        self._max_ratio = None

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        if parent is not None and parent.isValid():
            return 0
        return len(self.ws.pages)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        page = self.ws.pages[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return f"{index.row() + 1}"
        if role == Qt.ItemDataRole.DecorationRole:
            return self._thumb(page)
        if role == self.ResizePreviewRole:
            # 拖动中由委托直接把缓存图画进新卡片，只有首次露出的页面需要取图。
            cached = self.thumbs.get(self._thumb_key(page))
            return cached[0] if cached is not None else self._thumb(page)
        if role == self.NoteMarkersRole:
            cached = self.thumbs.get(self._thumb_key(page))
            if cached is not None and cached[2]:
                return self.store.page_size(page), cached[2]
        if role == Qt.ItemDataRole.ToolTipRole:
            name = os.path.basename(page.source_path)
            try:
                source_rotation = self.store.source_rotation(page)
            except PdfError:
                source_rotation = 0
            note = tr(' · 源文件已旋转 {p0}°', p0=f'{source_rotation}') if source_rotation else ""
            return tr('{p0} 原第 {p1} 页 · 本次旋转 {p2}°{p3}', p0=f'{name}', p1=f'{page.source_page + 1}', p2=f'{page.rotation}', p3=f'{note}')
        if role == Qt.ItemDataRole.SizeHintRole:
            box = self._thumb_box(page)
            width = (self._sidebar_widths[index.row() % len(self._sidebar_widths)]
                     if self._sidebar_widths else box.width())
            return QSize(width + THUMB_ITEM_W_PAD, box.height() + THUMB_ITEM_H_PAD)
        return None

    def flags(self, index: QModelIndex):
        flag = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDropEnabled
        if index.isValid():
            flag |= Qt.ItemFlag.ItemIsDragEnabled
        return flag

    def supportedDropActions(self):
        return Qt.DropAction.MoveAction | Qt.DropAction.CopyAction

    def mimeTypes(self):
        return [MIME]

    def mimeData(self, indexes):
        mime = QMimeData()
        rows = sorted({i.row() for i in indexes if i.isValid()})
        if rows:
            self.drag_source_ws = self.ws
            # The hover indicator needs only the first row. Keep the full
            # MIME payload for validating and applying a drop.
            mime.setProperty('firstDraggedPage', rows[0])
            mime.setData(MIME, ",".join(map(str, rows)).encode("utf-8"))
        return mime

    def dropMimeData(self, data, action, row, column, parent):
        return False

    def update_reordered_rows(self, previous_pages):
        """Keep Qt's item layout when a move only replaces the content of existing slots."""
        if self._indexed_pages is not previous_pages:
            return
        changed = [row for row, (old, new) in enumerate(zip(previous_pages, self.ws.pages)) if old is not new]
        if not changed or any(self._ratio(previous_pages[row]) != self._ratio(self.ws.pages[row])
                              for row in changed):
            return  # Let reload() rebuild rows with different dimensions.
        self._index_pages()
        self.dataChanged.emit(self.index(changed[0]), self.index(changed[-1]),
                              [Qt.ItemDataRole.DecorationRole, self.NoteMarkersRole, Qt.ItemDataRole.ToolTipRole])

    def _index_pages(self):
        self._indexed_pages = self.ws.pages
        self.rendering.set_pages(self.ws.pages)
        self.inflight.clear()
        self._rows_by_key = {}
        for row, page in enumerate(self.ws.pages):
            self._rows_by_key.setdefault(self._thumb_key(page), []).append(row)

    def reload(self) -> None:
        if self._indexed_pages is self.ws.pages:
            return
        self.beginResetModel()
        self._index_pages()
        self._max_ratio = None
        live = self.live_keys()
        if any(key not in live for key in self.thumbs):
            self.thumbs = OrderedDict(
                (k, v) for k, v in self.thumbs.items() if k in live
            )
            self.shown = {k: v for k, v in self.shown.items() if k in live}
            self._thumb_bytes = sum(pixmap_bytes(v[0]) for v in self.thumbs.values())
            self._shown_bytes = sum(pixmap_bytes(pix) for pix in self.shown.values())
        if len(self._ratios) > len(live):
            self._ratios = {k: v for k, v in self._ratios.items() if k in live}
        self.endResetModel()

    def set_icon_width(self, width: int, arrange: bool | None = None, *, sidebar_widths=()) -> None:
        width = max(THUMB_MIN_W, int(width))
        arrange = self.arrange if arrange is None else arrange
        if width == self.icon_w and arrange == self.arrange and sidebar_widths == self._sidebar_widths:
            return
        self.icon_w = width
        self.arrange = arrange
        self._sidebar_widths = sidebar_widths
        self.shown.clear()
        self._shown_bytes = 0
        self._placeholders.clear()
        if self.rowCount():
            # layoutChanged also invalidates the visible decorations. A second
            # full-range dataChanged makes QListView measure every page twice.
            self.layoutChanged.emit()

    def set_device_pixel_ratio(self, dpr: float) -> None:
        """位图按物理像素出图，换了缩放比例的屏幕就得重新出一次。"""
        dpr = max(dpr, 1.0)
        if dpr == self.dpr:
            return
        self.dpr = dpr
        self.shown.clear()
        self._shown_bytes = 0
        n = self.rowCount()
        if n <= 0:
            return
        self.dataChanged.emit(self.index(0), self.index(n - 1), [Qt.ItemDataRole.DecorationRole])

    def _thumb_render_width(self, page=None) -> int:
        width = self._thumb_box(page).width() if page is not None else self.icon_w
        target = int(round(width * max(self.dpr, 1.0)))
        steps = -(-target // THUMB_RENDER_STEP)
        return min(1600, max(THUMB_MIN_W, steps * THUMB_RENDER_STEP))

    def _thumb_key(self, page) -> tuple:
        return page.render_key

    def _placeholder(self, page) -> QPixmap:
        box = self._thumb_box(page)
        if max(box.width(), box.height()) > 1600:
            box.scale(QSize(1600, 1600), Qt.AspectRatioMode.KeepAspectRatio)
        key = (box.width(), box.height())
        hit = self._placeholders.get(key)
        if hit is None:
            if len(self._placeholders) > 64:
                self._placeholders.clear()
            hit = QPixmap(box)
            hit.fill(QColor(ui_color("#E8F1F4")))
            self._placeholders[key] = hit
        return hit

    def _ratio(self, page) -> float:
        """页面本身的高宽比（含旋转）。页尺寸在打开文档时已算好，这里只查表。"""
        key = self._thumb_key(page)
        hit = self._ratios.get(key)
        if hit is None:
            try:
                width_pt, height_pt = self.store.page_size(page)
            except PdfError:
                width_pt = height_pt = 0.0
            hit = thumb_ratio(width_pt, height_pt)
            self._ratios[key] = hit
        return hit

    def max_ratio(self) -> float:
        """编排视图共用一种格子，取工作区里最高的比例当格子高度。"""
        if not self.ws.pages:
            return THUMB_RATIO_DEFAULT
        if self._indexed_pages is not self.ws.pages:
            self.reload()
        if self._max_ratio is None:
            self._max_ratio = max(self._ratio(page) for page in self.ws.pages)
        return self._max_ratio

    def sidebar_height(self, page, width):
        return max(THUMB_MIN_H, round(width * self._ratio(page)))

    def _thumb_box(self, page) -> QSize:
        if self.arrange:
            height = max(THUMB_MIN_H, int(round(self.icon_w * THUMB_RATIO_DEFAULT)))
            return QSize(max(1, int(round(height / self._ratio(page)))), height)
        return QSize(self.icon_w, self.sidebar_height(page, self.icon_w))

    def item_height(self, page) -> int:
        """条目框 = 缩略图框 + 卡片内边距与页码标签。"""
        return self._thumb_box(page).height() + THUMB_ITEM_H_PAD

    def _thumb(self, page) -> QPixmap:
        key = self._thumb_key(page)
        shown = self.shown.get(key)
        if shown is not None:
            return shown
        cached = self.thumbs.get(key)
        if cached is not None:
            self.thumbs.move_to_end(key)
        want = self._thumb_render_width(page)
        page_w, page_h = self.store.page_size(page)
        want = min(want, max(1, int(math.sqrt(2_000_000 * page_w / max(page_h, 1)))))
        if cached is None or cached[1] < want:
            if key not in self.inflight and self.thumb_visible(key):
                self.inflight.add(key)
                self.busy.emit()
                self.rendering.request(page, want, key, self.signals,
                    lambda k=key: k not in self.inflight or not self.thumb_visible(k), 0)
            if cached is None:
                return self._placeholder(page)
        # 交给视图的位图必须自己缩到显示尺寸：Qt 拿 DecorationRole 位图的逻辑尺寸
        # 当绘制尺寸，直接丢一张大图过去会被条目框裁掉一部分。位图按物理像素缩放
        # 并打上 dpr 标记，逻辑尺寸才刚好等于下面的框——高分屏上就不必再被拉伸。
        box = self._thumb_box(page)
        dpr = max(self.dpr, 1.0)
        display_size = QSize(int(round(box.width() * dpr)), int(round(box.height() * dpr)))
        if max(display_size.width(), display_size.height()) > 1600:
            display_size.scale(QSize(1600, 1600), Qt.AspectRatioMode.KeepAspectRatio)
        pix = cached[0].scaled(
            display_size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        pix.setDevicePixelRatio(dpr)
        self.shown[key] = pix
        self._shown_bytes += pixmap_bytes(pix)
        self._trim_thumbs()
        return pix

    def _drop_shown(self, key):
        pix = self.shown.pop(key, None)
        if pix is not None:
            self._shown_bytes -= pixmap_bytes(pix)

    def _cache_put(self, key: tuple, hit: tuple) -> None:
        old = self.thumbs.pop(key, None)
        if old is not None:
            self._thumb_bytes -= pixmap_bytes(old[0])
        self.thumbs[key] = hit
        self._thumb_bytes += pixmap_bytes(hit[0])
        self._trim_thumbs()

    def _trim_thumbs(self):
        while self._thumb_bytes + self._shown_bytes > THUMB_CACHE_BYTES and len(self.thumbs) > 1:
            dropped_key, dropped = self.thumbs.popitem(last=False)
            self._drop_shown(dropped_key)
            self._thumb_bytes -= pixmap_bytes(dropped[0])
        self.rendering.diagnostics.record("memory", thumb_cache_bytes=self._thumb_bytes,
                                         thumb_display_bytes=self._shown_bytes)

    def remap(self, before, after) -> dict[tuple, tuple]:
        """保存是把同样的内容写进了新文件，位图没变，缓存换个 key 接着用。"""
        mapping: dict[tuple, tuple] = {}
        for old, new in zip(before, after):
            old_key = self._thumb_key(old)
            new_key = self._thumb_key(new)
            if old_key != new_key:
                mapping[old_key] = new_key
        for old_key, new_key in mapping.items():
            self._ratios.pop(old_key, None)
            hit = self.thumbs.pop(old_key, None)
            if hit is None:
                continue
            self._thumb_bytes -= pixmap_bytes(hit[0])
            self._drop_shown(old_key)
            self._drop_shown(new_key)
            self._cache_put(new_key, hit)
        return mapping

    def _on_thumb(self, key: tuple, image: QImage | None) -> None:
        if isinstance(image, RenderResult):
            if image.generation != self.rendering.generation:
                return
            if image.cancelled and self.rendering.has_request(self.signals, key):
                return
            image = image.value
        self.inflight.discard(key)
        if self._indexed_pages is not self.ws.pages:
            self.reload()
        rows = self._rows_by_key.get(key, ())
        if not rows:
            return
        if image is None or image.isNull():
            return
        # Reader bitmaps omit the original note artwork, so keep markers for the bitmap's lifetime.
        markers = self.store.cached_note_markers(self.ws.pages[rows[0]])
        self._cache_put(key, (QPixmap.fromImage(image), image.width(), markers))
        self._drop_shown(key)
        for row in rows:
            idx = self.index(row)
            self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole, self.NoteMarkersRole])


class _HoverIconButton(QToolButton):
    def __init__(self, name: str, color: str, hover: str, parent=None) -> None:
        super().__init__(parent)
        self._name = name
        self._color = color
        self._hover = hover
        self._paint(color)

    def _paint(self, color: str) -> None:
        self.setIcon(toolbar_icon(self._name, color, CAPTION_PX, themed=color != self._hover))
        self.setIconSize(QSize(CAPTION_PX, CAPTION_PX))

    def enterEvent(self, event) -> None:
        self._paint(self._hover)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._paint(self._color)
        super().leaveEvent(event)


class _ZoomLabel(QLabel):
    reset_requested = pyqtSignal()

    def __init__(self):
        super().__init__('')
        self._zoom_text = '100%'
        self.setObjectName('hint')
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.setFixedWidth(52)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tr('实际大小（100%）'))

    def text(self) -> str:
        return self._zoom_text

    def setText(self, text: str) -> None:
        text = str(text)
        if text == self._zoom_text:
            return
        self._zoom_text = text
        # 仅重绘标签自身，避免每次缩放数字变化都触发工具栏与主窗口级联重排。
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        self.style().drawItemText(
            painter,
            self.contentsRect(),
            int(self.alignment()),
            self.palette(),
            self.isEnabled(),
            self._zoom_text,
            self.foregroundRole(),
        )
        painter.end()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class ElidedTitleLabel(QLabel):
    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__("", parent)
        self._full_text = text
        self._elided_text = ""
        self._elided_width = -1
        self._elided_font_key = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)
        self._update_elided()

    def setFullText(self, text: str) -> None:
        if text == self._full_text:
            return
        self._full_text = text
        if self.toolTip() != text:
            self.setToolTip(text)
        self._elided_width = -1
        self._update_elided()

    def fullText(self) -> str:
        return self._full_text

    def _update_elided(self) -> None:
        avail_w = max(20, self.width() - 8)
        font_key = self.font().key()
        if avail_w == self._elided_width and font_key == self._elided_font_key:
            return
        self._elided_width = avail_w
        self._elided_font_key = font_key
        elided = self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideMiddle, avail_w)
        if elided != self._elided_text:
            self._elided_text = elided
            super().setText(elided)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided()

    def changeEvent(self, event) -> None:
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._elided_width = -1
            self._update_elided()
        super().changeEvent(event)

    def paintEvent(self, event) -> None:
        if self._elided_width < 0:
            self._update_elided()
        super().paintEvent(event)


class _HelpMenuButton(QToolButton):
    def __init__(self, parent):
        super().__init__(parent)
        self._keyboard_cue = False

    def set_keyboard_cue(self, visible):
        if self._keyboard_cue != visible:
            self._keyboard_cue = visible
            self.update()

    def focusInEvent(self, event):
        reason = event.reason()
        if reason != Qt.FocusReason.PopupFocusReason:
            self.set_keyboard_cue(reason in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                                             Qt.FocusReason.ShortcutFocusReason))
        super().focusInEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.hasFocus() and self._keyboard_cue:
            painter = QPainter(self)
            painter.fillRect((self.width() - 14) // 2, self.height() - 4, 14, 2, QColor(ui_color('accent')))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space, Qt.Key.Key_Down):
            self.set_keyboard_cue(True)
            menu = self.menu()
            menu.popup(self.mapToGlobal(QPoint(0, self.height())))
            menu.setActiveAction(menu.actions()[0])
            event.accept()
            return
        super().keyPressEvent(event)


class TitleBar(QWidget):
    def __init__(self, host: MainWindow) -> None:
        super().__init__(host)
        self._host = host
        self.setObjectName("titleBar")
        self.setFixedHeight(40)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 0, 0)
        lay.setSpacing(6)
        mark = QLabel()
        mark.setPixmap(brand_icon().pixmap(QSize(18, 18)))
        mark.setFixedWidth(28)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(mark)
        host._menubar = QMenuBar(self)
        host._menubar.setNativeMenuBar(False)
        host._menubar.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        lay.addWidget(host._menubar)
        host.title_label = ElidedTitleLabel(tr('未命名'), self)
        host.title_label.setObjectName("windowTitle")
        host.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        host.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(host.title_label, 1)
        host.help_button = _HelpMenuButton(self)
        host.help_button.setObjectName('helpButton')
        host.help_button.setFixedSize(28, 28)
        host.help_button.setIcon(toolbar_icon('help', '#134E4A', CAPTION_PX))
        host.help_button.setIconSize(QSize(CAPTION_PX, CAPTION_PX))
        host.help_button.setAccessibleName(tr('帮助与关于'))
        host.help_button.setToolTip(tr('帮助与关于'))
        host.help_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        host.help_button.setCursor(Qt.CursorShape.PointingHandCursor)
        host.help_menu = CommandMenu(tr('帮助'), host.help_button)
        host.help_button.setMenu(host.help_menu)
        host.help_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        lay.addWidget(host.help_button)
        QWidget.setTabOrder(host._menubar, host.help_button)
        host.btn_min = self._win_btn("win-min", tr('最小化'), host.showMinimized)
        host.btn_max = self._win_btn("win-max", tr('最大化'), host._toggle_max)
        host.btn_close = _HoverIconButton("win-close", "#134E4A", "#FFFFFF", self)
        host.btn_close.setObjectName("winClose")
        host.btn_close.setFixedSize(46, 40)
        host.btn_close.setToolTip(tr('关闭'))
        host.btn_close.setStatusTip(tr('关闭'))
        host.btn_close.setAccessibleName(tr('关闭'))
        host.btn_close.clicked.connect(host.close)
        lay.addWidget(host.btn_min)
        lay.addWidget(host.btn_max)
        lay.addWidget(host.btn_close)

    def _win_btn(self, icon: str, label: str, slot) -> QToolButton:
        btn = QToolButton(self)
        btn.setObjectName("winBtn")
        btn.setIcon(toolbar_icon(icon, "#134E4A", CAPTION_PX))
        btn.setIconSize(QSize(CAPTION_PX, CAPTION_PX))
        btn.setFixedSize(46, 40)
        btn.setToolTip(label)
        btn.setStatusTip(label)
        btn.setAccessibleName(label)
        btn.clicked.connect(slot)
        return btn

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._host._toggle_max()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            handle = self.window().windowHandle()
            if handle is not None:
                handle.startSystemMove()
                event.accept()
                return
        super().mousePressEvent(event)


_TAB_ID_COUNTER = count(1)


@dataclass
class _DocumentTab:
    """Document view state; the reading/arranging work mode belongs to the window."""

    ws: Workspace
    tab_id: int = 0
    zoom: float = 1.0
    zoom_mode: str = "page"
    reading_layout: str = "single"
    arrange_zoom: float = 1.0
    sidebar_thumb_width: int = 0
    scroll_position: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if not self.tab_id:
            self.tab_id = next(_TAB_ID_COUNTER)


class _TabPill(QFrame):
    def __init__(self, tab_id: int, bar: DocumentTabBar) -> None:
        super().__init__(bar)
        self.tab_id = tab_id
        self._bar = bar
        self.setObjectName("docTabPill")
        self.setFixedHeight(31)
        self.setMinimumWidth(56)
        self.setMaximumWidth(220)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAcceptDrops(True)
        self.setProperty("active", False)
        self.setProperty("dropTarget", False)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(400)
        self._hover_timer.timeout.connect(self._on_drag_hover_timeout)

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 0, 4, 0)
        row.setSpacing(4)
        self.title_label = ElidedTitleLabel(parent=self)
        self.title_label.setMinimumWidth(12)
        self.title_label.setObjectName("docTabTitle")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.title_label.setProperty("active", False)
        row.addWidget(self.title_label, 1)

        self.close_button = QToolButton(self)
        self.close_button.setObjectName("docTabClose")
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFixedSize(18, 18)
        self.close_button.setIconSize(QSize(11, 11))
        self.close_button.setIcon(toolbar_icon("win-close", "#5E7B73", 11))
        self.close_button.setToolTip(tr('关闭此标签页'))
        self.close_button.setAccessibleName(tr('关闭此标签页'))
        self.close_button.clicked.connect(lambda: self._bar._host.close_tab(self.tab_id))
        row.addWidget(self.close_button)

    def sizeHint(self):
        # 保留标签的常用宽度，右侧工具需要空间时允许缩短文件名。
        text_width = self.title_label.fontMetrics().horizontalAdvance(self.title_label.fullText())
        return QSize(max(96, min(text_width, 152) + 46), 31)

    def _set_drop_target(self, on: bool) -> None:
        if bool(self.property("dropTarget")) == on:
            return
        self.setProperty("dropTarget", on)
        self.style().unpolish(self)
        self.style().polish(self)

    def _restore_title(self) -> None:
        tab = self._bar._host._get_tab(self.tab_id)
        if tab is not None:
            self.update_content(tab.ws, tab.tab_id == self._bar._host._active_tab_id)

    def update_content(self, ws: Workspace, active: bool) -> None:
        raw_name = os.path.basename(ws.path) if ws.path else (tr('未命名文档') if ws.pages or ws.dirty else tr('新标签页'))
        text = f"● {raw_name}" if ws.dirty else raw_name
        if not self.property("dropTarget"):
            self.title_label.setFullText(text)
            self.updateGeometry()
        tip = ws.path or raw_name
        if ws.dirty:
            tip = tr('{p0}（有未保存修改）', p0=f'{tip}')
        self.setToolTip(tip)
        self.setAccessibleName(raw_name)
        if bool(self.property("active")) != active:
            self.setProperty("active", active)
            self.title_label.setProperty("active", active)
            for widget in (self, self.title_label):
                widget.style().unpolish(widget)
                widget.style().polish(widget)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._bar._host.activate_tab(self.tab_id)
            event.accept()
            return
        if event.button() == Qt.MouseButton.MiddleButton:
            self._bar._host.close_tab(self.tab_id)
            event.accept()
            return
        super().mousePressEvent(event)

    def contextMenuEvent(self, event) -> None:
        host = self._bar._host
        tab = host._get_tab(self.tab_id)
        if tab is None:
            return
        has_file = bool(tab.ws.path and os.path.isfile(tab.ws.path))
        attached = host.store.is_temporary_source(tab.ws.path)
        multiple_tabs = len(host._tabs) > 1
        menu = CommandMenu(self)
        open_new = menu.addAction(tr('在新窗口中打开'))
        open_new.setEnabled(has_file and not attached)
        open_new.triggered.connect(lambda: host.open_tab_in_new_window(self.tab_id, close_source=False))
        move_new = menu.addAction(tr('移至新窗口'))
        move_new.setEnabled(has_file and multiple_tabs and not attached)
        move_new.triggered.connect(lambda: host.open_tab_in_new_window(self.tab_id, close_source=True))
        if attached:
            menu.addSection(tr('请先另存附件，再在新窗口中打开。'))
        menu.addSeparator()
        close_self = menu.addAction(tr('关闭此标签页'))
        close_self.triggered.connect(lambda: host.close_tab(self.tab_id))
        close_others = menu.addAction(tr('关闭其他标签页'))
        close_others.setEnabled(multiple_tabs)
        close_others.triggered.connect(lambda: host.close_other_tabs(self.tab_id))
        menu.exec(event.globalPos())
        event.accept()

    def _on_drag_hover_timeout(self) -> None:
        if self._bar._host._active_tab_id != self.tab_id:
            self._bar._host.activate_tab(self.tab_id)

    def dragEnterEvent(self, event) -> None:
        mime = event.mimeData()
        if mime.hasFormat(MIME):
            self._set_drop_target(True)
            try:
                count = len([row for row in bytes(mime.data(MIME)).decode("utf-8").split(",") if row])
            except (ValueError, UnicodeDecodeError):
                count = 1
            self.title_label.setFullText(tr('+{p0}页到此文件', p0=f'{max(1, count)}'))
            self.updateGeometry()
            self._bar.layout().activate()
            if self._bar._host._active_tab_id != self.tab_id:
                self._hover_timer.start()
            event.acceptProposedAction()
            return
        if _document_paths_from_mime(mime):
            self._set_drop_target(True)
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        mime = event.mimeData()
        if mime.hasFormat(MIME) or _document_paths_from_mime(mime):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._hover_timer.stop()
        self._set_drop_target(False)
        self._restore_title()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        self._hover_timer.stop()
        self._set_drop_target(False)
        self._restore_title()
        mime = event.mimeData()
        if mime.hasFormat(MIME):
            try:
                sources = [int(row) for row in bytes(mime.data(MIME)).decode("utf-8").split(",") if row]
            except (ValueError, UnicodeDecodeError):
                event.ignore()
                return
            host = self._bar._host
            source_ws = getattr(host.model, "drag_source_ws", None) or host.ws
            host.model.drag_source_ws = None
            if host.drop_pages_onto_tab(self.tab_id, source_ws, sources):
                event.acceptProposedAction()
            else:
                event.ignore()
            return
        pdf_paths = _document_paths_from_mime(mime)
        if pdf_paths and self._bar._host.open_files_in_tabs(pdf_paths):
            event.acceptProposedAction()
            return
        event.ignore()


class DocumentTabBar(QFrame):
    def __init__(self, host: MainWindow) -> None:
        super().__init__(host)
        self._host = host
        self._pills: dict[int, _TabPill] = {}
        self.setObjectName("documentTabBar")
        self.setFixedHeight(32)
        self.setAcceptDrops(True)
        self.setVisible(False)

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 0, 12, 0)
        row.setSpacing(6)
        self._pills_layout = QHBoxLayout()
        self._pills_layout.setContentsMargins(0, 0, 0, 0)
        self._pills_layout.setSpacing(4)
        row.addLayout(self._pills_layout)

        self.new_tab_button = QToolButton(self)
        self.new_tab_button.setObjectName("docTabNew")
        self.new_tab_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_tab_button.setFixedSize(24, 24)
        self.new_tab_button.setIconSize(QSize(14, 14))
        self.new_tab_button.setIcon(toolbar_icon("plus", "#0F766E", 14))
        self.new_tab_button.setToolTip(tr('打开新 PDF 标签页'))
        self.new_tab_button.setAccessibleName(tr('打开新 PDF 标签页'))
        self.new_tab_button.clicked.connect(self._host.open_files)
        row.addWidget(self.new_tab_button)
        row.addStretch(1)

    @property
    def pills(self) -> list[_TabPill]:
        return [self._pills[tab.tab_id] for tab in self._host._tabs if tab.tab_id in self._pills]

    def pill_for(self, tab_id: int) -> _TabPill | None:
        return self._pills.get(tab_id)

    def sync_tabs(self, tabs: list[_DocumentTab], active_tab_id: int) -> None:
        live_ids = {tab.tab_id for tab in tabs}
        for tid in list(self._pills):
            if tid not in live_ids:
                pill = self._pills.pop(tid)
                self._pills_layout.removeWidget(pill)
                pill.hide()
                pill.deleteLater()
        for idx, tab in enumerate(tabs):
            pill = self._pills.get(tab.tab_id)
            if pill is None:
                pill = _TabPill(tab.tab_id, self)
                self._pills[tab.tab_id] = pill
                self._pills_layout.insertWidget(idx, pill)
            pill.update_content(tab.ws, tab.tab_id == active_tab_id)
        self.setVisible(len(tabs) > 1 or any(tab.ws.pages or tab.ws.path for tab in tabs))

    def dragEnterEvent(self, event) -> None:
        if _document_paths_from_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        if _document_paths_from_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event) -> None:
        pdf_paths = _document_paths_from_mime(event.mimeData())
        if pdf_paths and self._host.open_files_in_tabs(pdf_paths):
            event.acceptProposedAction()
            return
        event.ignore()


class _ExportTools(QScrollArea):
    """One open form, natural row heights and one scrollbar for the tool list."""
    currentChanged = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        self.headers = []
        self.pages = []
        self._current = -1
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewport().setAutoFillBackground(False)
        body = QWidget()
        body.setObjectName("exportToolList")
        self.rows = QVBoxLayout(body)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(4)
        self.rows.addStretch()
        self.setWidget(body)

    def _header(self, title):
        header = QToolButton()
        header.setText(title)
        header.setToolTip(title)
        header.setAccessibleName(title)
        header.setProperty("exportSection", True)
        header.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        header.setArrowType(Qt.ArrowType.RightArrow)
        header.setCursor(Qt.CursorShape.PointingHandCursor)
        header.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        header.setFixedHeight(40)
        self.rows.insertWidget(self.rows.count() - 1, header)
        return header

    def addShortcut(self, title, action):
        # Direct commands don't occupy a saved accordion index.
        header = self._header(title)
        header.clicked.connect(action.trigger)
        return header

    def addItem(self, page, title):
        index = len(self.pages)
        header = self._header(title)
        header.setCheckable(True)
        header.clicked.connect(lambda checked, i=index: self.setCurrentIndex(i if checked else -1))
        self.headers.append(header)
        self.pages.append(page)
        self.rows.insertWidget(self.rows.count() - 1, page)
        page.hide()
        if index == 0:
            self.setCurrentIndex(0)

    def currentIndex(self):
        return self._current

    def setCurrentIndex(self, index):
        if not -1 <= index < len(self.pages):
            return
        changed = index != self._current
        self._current = index
        for row, (header, page) in enumerate(zip(self.headers, self.pages)):
            opened = row == index
            header.setChecked(opened)
            header.setArrowType(Qt.ArrowType.DownArrow if opened else Qt.ArrowType.RightArrow)
            page.setVisible(opened)
        if index >= 0:
            QTimer.singleShot(0, self._reveal_current)
        if changed:
            self.currentChanged.emit(index)

    def _reveal_current(self):
        if self._current >= 0:
            self.ensureWidgetVisible(self.headers[self._current], 0, 8)


_SELECTION_BAR_KEY = 'reading/showSelectionBar'
_AUTO_TRANSLATE_SELECTION_KEY = 'translation/autoTranslateSelection'
_DEFAULT_SHOW_SELECTION_BAR = False


class MainWindow(QMainWindow):
    first_painted = pyqtSignal()

    def __init__(self, *, opening_paths=(), resume_last: bool = True, standby=False) -> None:
        mark("window_init_started")
        super().__init__()
        self._window_settings = preferences(QSettings)
        self._resume_last = resume_last
        self._instance_router = None
        self._portable_menu_enabled = portable_root() is not None
        from app.shortcuts import get_manager
        self.shortcut_manager = get_manager(self._window_settings)
        initialize_theme(self._window_settings)
        self._reading_colors = ReadingColors.load(self._window_settings)
        from app.readinghistory import ReadingHistory
        self.reading_history = ReadingHistory(self._window_settings, self)
        self._reading_tool = self._window_settings.value('reading/tool', 'select')
        if self._reading_tool not in ('select', 'hand'):
            self._reading_tool = 'select'
        self._history_timer = QTimer(self)
        self._history_timer.setSingleShot(True)
        self._history_timer.setInterval(1500)
        self._history_timer.timeout.connect(self._remember_reading_state)
        self._painted = False
        self._readable_painted = False
        self._readable_sources = set()
        self._readable_paint_pending = False
        self._tools_ready = False
        self._arrange_ready = False
        self._tool_index = 0
        self._opening_paths = tuple(opening_paths)
        self._saving = False
        self._closing = False
        self._confirming_leave = False
        self._page_copy = None
        self._clipboard_cleanup_timer = QTimer(self)
        self._clipboard_cleanup_timer.setSingleShot(True)
        self._clipboard_cleanup_timer.timeout.connect(self._release_clipboard_sources)
        self.ws = Workspace()
        self.store = PdfStore()
        self._opened_attachments = []
        self._undo_refresh_timer = QTimer(self)
        self._undo_refresh_timer.setSingleShot(True)
        self._undo_refresh_timer.setInterval(0)
        self._undo_refresh_timer.timeout.connect(self.refresh)
        self.undo_group = QUndoGroup(self)
        self._register_workspace(self.ws)
        self.undo_group.setActiveStack(self.ws.undo_stack)
        self._tabs: list[_DocumentTab] = [_DocumentTab(ws=self.ws)]
        self._active_tab_id: int = self._tabs[0].tab_id
        self._selection_buttons = []
        self._delete_buttons = []
        self._syncing = False
        self._max_hover = False
        self.setAcceptDrops(True)
        self.setMinimumSize(980, 680)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        self.setWindowIcon(brand_icon())
        set_theme_style(self, STYLESHEET)
        self.rendering = RenderScheduler(self.store, self)
        self._reading_cache = ReadingCache(self)
        self.rendering.background_ready = self._reading_preload_ready
        self.model = PageListModel(self.ws, self.store, rendering=self.rendering)
        self.model.live_keys = self._live_render_keys
        self.model.reordered.connect(self._refresh_after_reorder)
        self.preview_signals = RenderSignals()
        self.preview_signals.done.connect(self._on_preview)
        self._preparation_signals = RenderSignals()
        self._preparation_signals.done.connect(self._on_prepared)
        self._preparation_timer = QTimer(self)
        self._preparation_timer.setSingleShot(True)
        self._preparation_timer.setInterval(20)
        self._preparation_timer.timeout.connect(self._prepare_visible_page)
        self.detail_signals = RenderSignals()
        self.detail_signals.done.connect(self._on_detail_preview)
        self._preview_key = None
        self._preview_image = None
        self._shown_page = None
        self._preview_busy = False
        self._detail_key = None
        self._detail_busy = False
        self._other_detail_keys = {}
        self._other_detail_pending = set()
        self._detail_timer = QTimer(self)
        self._detail_timer.setSingleShot(True)
        self._detail_timer.setInterval(90)
        self._detail_timer.timeout.connect(self._request_detail)
        self._reading_timer = QTimer(self)
        self._reading_timer.setSingleShot(True)
        self._reading_timer.setInterval(16)
        self._reading_timer.timeout.connect(self._reading_scrolled)
        self._scroll_navigation = False
        self._scrolling = False
        self._scroll_direction = 1
        self._scroll_y = None
        self._reader_updating = False
        self._controls_read_only_reason = ''
        self._reading_settle_timer = QTimer(self)
        self._reading_settle_timer.setSingleShot(True)
        self._reading_settle_timer.setInterval(READING_SETTLE_MS)
        self._reading_settle_timer.timeout.connect(self._reading_settled)
        self._neighbor_pending = set()
        self._neighbor_keys = {}
        self._layout_pages = None
        self._page_images = OrderedDict()
        self._reader_image_keys = set()
        self._page_image_bytes = 0
        self._neighbor_signals = RenderSignals()
        self._neighbor_signals.done.connect(self._on_neighbor)
        self._zoom = 1.0
        self._reading_layout, self._zoom_mode = self._default_reading_view()
        self._arrange_zoom = 1.0
        self._sidebar_thumb_w = self._saved_sidebar_thumb_width()
        self._sidebar_w = THUMB_W
        self._last_vp_w = 0
        self._last_left_view_w = 0
        self._interactive_size_move = False
        self._deferred_resize_preview = False
        self._deferred_resize_thumbs = False
        if sys.platform == "win32":
            self._ht_point = _wintypes.POINT()
            self._ht_rect = _wintypes.RECT()
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(180)
        self._preview_timer.timeout.connect(self._update_preview)
        self._view_zoom_timer = QTimer(self)
        self._view_zoom_timer.setSingleShot(True)
        self._view_zoom_timer.setInterval(0)
        self._view_zoom_timer.timeout.connect(self._apply_view_zoom)
        self._zoom_animation = QVariantAnimation(self)
        self._zoom_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._zoom_animation.valueChanged.connect(self._animate_view_zoom)
        self._zoom_animation.finished.connect(self._finish_zoom_animation)
        self._zoom_animation_context = None
        self._zoom_anchor = None
        self._custom_zoom_padding = (0.0, 0.0)
        self._custom_zoom_padding_key = None
        self._pending_anchor_pin = None
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.setInterval(120)
        self._thumb_timer.timeout.connect(self._fit_thumbs)
        mark("window_state_ready")
        self._viewport_filter = _ViewportEventFilter(self)
        self._build()
        self.model.thumb_visible = self._thumb_visible
        for view in (self.left_view, self.arrange_view):
            view.verticalScrollBar().valueChanged.connect(self._prune_visible_thumbs)
        mark("window_build_ready")
        self._shortcuts()
        theme_manager().changed.connect(self._sync_theme_controls)
        self._sync_theme_controls()
        geometry = self._window_settings.value("mainWindow/geometry", QByteArray())
        if isinstance(geometry, QByteArray):
            self.restoreGeometry(geometry)
        self._restore_ui_preferences()
        from app.updates import UpdateChecker
        self.updates = UpdateChecker(self._window_settings, self)
        if self.updates.managed_by_store:
            self.about_action.setStatusTip(tr('查看版本、项目地址与赞赏信息'))
            self.settings_action.setStatusTip(tr('应用设置'))
        self._notified_update_message = ""
        self.updates.changed.connect(self._update_release_notice)
        self._update_release_notice()
        for signal in (self.act_pages.toggled, self.act_tools.toggled, self.sidebar_mode.currentChanged):
            signal.connect(self._save_ui_preferences)
        self.refresh()
        # The reading stack transfers focus to the document when its first page opens.
        self.preview_stack.currentWidget().setFocus(Qt.FocusReason.OtherFocusReason)
        # 仅将主窗口输入级过滤器装到 QApplication，阅读交互与侧栏直接挂在目标控件上。
        self._promote_reader_filters()
        QApplication.instance().installEventFilter(self)
        mark("window_ready")
        if not standby:
            self.schedule_startup_tasks()

    def schedule_startup_tasks(self):
        QTimer.singleShot(0, self._continue_last_reading)
        QTimer.singleShot(200, self.reading_history.check_missing)
        if self.shortcut_manager.notices:
            QTimer.singleShot(0, self._notify_shortcut_recovery)

    def _notify_shortcut_recovery(self):
        manager = self.shortcut_manager
        if not self._closing and manager.notices and not getattr(manager, '_recovery_notified', False):
            manager._recovery_notified = True
            self.statusBar().showMessage(
                tr('部分快捷键设置需要检查，请打开“文件 → 应用设置 → 快捷键 → 打开快捷键管理”查看说明。'),
                15000,
            )

    def _continue_last_reading(self):
        if (self._resume_last and not self._closing and not self._opening_paths and not self.ws.pages
                and self._window_settings.value('reading/resumeLast', False, type=bool)):
            self.reading_history.refresh()
            if self.reading_history.entries:
                self.open_recent_file(self.reading_history.entries[0]['path'])

    def open_recent_file(self, path):
        if self._saving or self._confirming_leave or getattr(self, '_task_dialog', None):
            return False
        if not self.reading_history.sync_enabled():
            return False
        opened = self.open_files_in_tabs([path])
        if not opened:
            self.reading_history.check_missing()
        return opened

    def manage_reading_history(self):
        self.reading_history.refresh()
        if not self.reading_history.enabled:
            return
        from app.recentui import ReadingHistoryDialog
        dialog = ReadingHistoryDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def _remember_reading_state(self):
        if not self.ws.path or not self.ws.pages:
            return
        index = self.ws.preview_index()
        if index is None:
            return
        ref = self.ws.pages[index]
        page, offset = index, 0.
        if self.ws.dirty:
            if os.path.normcase(ref.source_path) != os.path.normcase(self.ws.path):
                return
            page = ref.source_page
        elif self._zoom_mode != 'page' and index < len(self.preview_view.page_rects):
            rect = self.preview_view.page_rects[index]
            visible = self.preview_view.mapToScene(self.preview_view.viewport().rect()).boundingRect()
            offset = (visible.top() - rect.top()) / max(1., rect.height())
        self.reading_history.remember(self.ws.path, page, offset)

    def _restore_reading_position(self, path, state):
        if not self.ws.pages:
            return
        index = min(state['page'], len(self.ws.pages) - 1)
        self.go_to_page(index + 1)

        def restore_offset():
            if (self._closing or self.ws.path != path or self.ws.preview_index() != index
                    or self._zoom_mode == 'page' or index >= len(self.preview_view.page_rects)):
                return
            rect = self.preview_view.page_rects[index]
            point = QPointF(rect.center().x(), rect.top() + rect.height() * state['offset'])
            bar = self.preview_view.verticalScrollBar()
            bar.setValue(bar.value() + self.preview_view.mapFromScene(point).y())

        QTimer.singleShot(0, restore_offset)

    def configure_shortcuts(self):
        from app.shortcutui import ShortcutDialog
        dialog = ShortcutDialog(self.shortcut_manager, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.statusBar().showMessage(tr('快捷键已保存，当前窗口立即生效。'), 4000)
        dialog.deleteLater()

    def toggle_reading_mode(self):
        self.set_work_mode(0 if self._in_arrange() else 1)

    def set_work_mode(self, index):
        if (self._saving or self._confirming_leave or getattr(self, '_task_dialog', None)
                or (index == 1 and not self.ws.pages)):
            (self.reading_mode_action, self.arrange_mode_action)[self.stack.currentIndex()].setChecked(True)
            return
        if index == 1:
            if self.immersive.borderless:
                self.immersive.borderless_action.setChecked(False)
            if self.immersive.fullscreen:
                self.immersive.fullscreen_action.setChecked(False)
        self.stack.setCurrentIndex(index)
        (self.arrange_view if self._in_arrange() else self.preview_view).setFocus()

    def set_reading_tool(self, mode):
        tools = getattr(self, 'annotation_tools', None)
        if tools is not None and tools.deactivate() is False:
            self.reader_tool_actions[self._reading_tool].setChecked(True)
            return
        if hasattr(self, 'image_tools'):
            self.image_tools.clear()
        self.region_capture.cancel()
        self.text_selection.clear()
        self.reader_interaction.reset()
        self._reading_tool = mode
        self._window_settings.setValue('reading/tool', mode)
        self.reader_tool_actions[mode].setChecked(True)
        self.preview_view.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.preview_view.viewport().setCursor(Qt.CursorShape.OpenHandCursor if mode == 'hand' else Qt.CursorShape.ArrowCursor)
        self.preview_view.setFocus()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self._painted:
            self._painted = True
            mark("window_painted")
            self.first_painted.emit()

    def _chrome_actions(self) -> None:
        self.find_action = self._act(tr('全文搜索'), self.open_search)
        self.find_action.setIcon(toolbar_icon("document-search", size=ICON_PX))
        self.find_action.setToolTip(tr('全文搜索'))
        self.act_pages = QAction(tr('页面栏'), self)
        self.act_pages.setCheckable(True)
        self.act_pages.setChecked(False)
        self.act_pages.setIcon(toolbar_icon("page-sidebar", size=ICON_PX))
        self.act_pages.setToolTip(tr('页面栏'))
        self.act_pages.setStatusTip(tr('显示或隐藏左侧页面栏'))
        self.act_pages.toggled.connect(self._set_pages_visible)
        self.act_tools = QAction(tr('工具面板'), self)
        self.act_tools.setCheckable(True)
        self.act_tools.setChecked(False)
        self.act_tools.setIcon(toolbar_icon("tools-sidebar", size=ICON_PX))
        self.act_tools.setToolTip(tr('工具面板'))
        self.act_tools.setStatusTip(tr('显示或隐藏右侧工具面板'))
        self.act_tools.toggled.connect(self._set_tools_visible)
        self._translation_ready = None
        self._translation_revision = None
        self.act_translation = QAction(tr('翻译面板'), self)
        self.act_translation.setCheckable(True)
        self.act_translation.setChecked(False)
        self.act_translation.setIcon(toolbar_icon("translate"))
        self.act_translation.setToolTip(tr('文档翻译'))
        self.act_translation.setStatusTip(tr('显示或隐藏右侧文档翻译面板'))
        self.act_translation.toggled.connect(self._set_translation_visible)

    def _sync_translation_button(self) -> None:
        controller = getattr(self, '_translation', None)
        if controller is not None:
            config = controller.config
        elif not self.ws.pages:
            self._translation_ready = None
            self._translation_revision = None
            return
        else:
            # Keep the optional controller lazy. A toolbar check must not migrate old credentials.
            from app.translation.config import load_settings, service_revision
            if self._translation_revision == service_revision(self._window_settings):
                return
            config = load_settings(self._window_settings, migrate_legacy=False)
        # Retry transient credential errors on activation, not on every document refresh.
        self._translation_revision = None if config.key_read_failed else config.service_revision
        ready = config.show_translation_buttons
        if self._translation_ready != ready:
            self._translation_ready = ready
            self._fit_workbench()

    def _ensure_translation(self):
        controller = getattr(self, '_translation', None)
        if controller is None:
            from app.translation.ui import TranslationController
            controller = TranslationController(self)
            self._translation = controller
            controller.service_changed.connect(self._sync_translation_button)
            self._sync_translation_button()
        return controller

    def _set_translation_visible(self, on: bool) -> None:
        if not on and getattr(self, '_translation', None) is None:
            return
        if on and not self.ws.pages:
            self.act_translation.setChecked(False)
            return
        if on:
            self.stack.setCurrentIndex(0)
        self._ensure_translation().set_panel_visible(on)

    def open_translation_settings(self) -> None:
        self.open_settings('translation')

    def begin_region_translate(self) -> None:
        if not self.ws.pages or not self._allow_operation('copy'):
            return
        self._ensure_translation().begin_region_translate()

    def translate_selected_text(self) -> None:
        if not self.ws.pages or not self._allow_operation('copy'):
            return
        self._ensure_translation().translate_current_selection()

    def selection_bar_hidden_for_session(self) -> bool:
        controller = getattr(self, '_translation', None)
        return bool(controller and controller.selection_bar_hidden_for_session)

    def selection_bar_enabled(self) -> bool:
        if self.selection_bar_hidden_for_session():
            return False
        self._window_settings.sync()
        return self._window_settings.value(_SELECTION_BAR_KEY, _DEFAULT_SHOW_SELECTION_BAR, type=bool)

    def _sync_selection_bar_action(self) -> None:
        action = getattr(self, 'selection_bar_action', None)
        if action is not None:
            with QSignalBlocker(action):
                action.setChecked(self.selection_bar_enabled())

    def _apply_selection_bar_preference(self, enabled: bool) -> None:
        enabled = bool(enabled)
        controller = getattr(self, '_translation', None)
        if controller is not None:
            controller._selection_bar_session_hidden = False
            controller._sync_selection_bar_preference()
        else:
            self._sync_selection_bar_action()

    def set_selection_bar_enabled(self, enabled: bool, *, announce: bool = True) -> bool:
        from app.savesettings import save_preferences

        enabled = bool(enabled)
        controller = getattr(self, '_translation', None)
        if controller is not None:
            return controller.set_selection_bar_enabled(enabled, announce=announce)
        if not save_preferences(self._window_settings, {_SELECTION_BAR_KEY: enabled}):
            self._sync_selection_bar_action()
            self.statusBar().showMessage(tr('无法保存设置，请检查当前用户的写入权限。'), 6000)
            return False
        self._sync_selection_bar_action()
        if enabled:
            sel = getattr(self, 'text_selection', None)
            if sel is not None and sel.text and not sel.selecting_translation:
                self._ensure_translation().show_current_selection_bar()
            if announce:
                self.statusBar().showMessage(
                    tr('已开启划词快捷浮条；可在所选文字右键或“视图”菜单中随时关闭。'), 5000)
        elif announce:
            self.statusBar().showMessage(
                tr('已关闭划词快捷浮条；可在所选文字右键或“视图 → 划词时显示快捷浮条”中重新开启。'), 6000)
        return True

    def _on_text_selected(self, text: str, page_index: int, area) -> None:
        if not self.ws.pages or self._in_arrange():
            return
        if getattr(self, '_closing', False) or getattr(self, '_task_dialog', None) is not None:
            return
        controller = getattr(self, '_translation', None)
        if controller is None:
            self._window_settings.sync()
            if not (self._window_settings.value(_SELECTION_BAR_KEY, _DEFAULT_SHOW_SELECTION_BAR, type=bool)
                    or self._window_settings.value(_AUTO_TRANSLATE_SELECTION_KEY, False, type=bool)):
                return
            controller = self._ensure_translation()
        controller.on_text_selected(text, page_index, area)

    def _on_text_selection_cleared(self) -> None:
        controller = getattr(self, '_translation', None)
        if controller is not None:
            controller.on_text_cleared()

    def _set_pages_visible(self, on: bool) -> None:
        if hasattr(self, 'immersive'):
            self.immersive.sync()
            return
        panel = getattr(self, "left_panel", None)
        if panel is not None:
            panel.setVisible(on and bool(self.ws.pages))

    def _set_tools_visible(self, on: bool) -> None:
        panel = getattr(self, "tools_panel", None)
        if panel is not None:
            if on and self.ws.pages and self._readable_painted:
                self._ensure_tools()
            show = on and bool(self.ws.pages) and not (
                hasattr(self, 'immersive') and (self.immersive.fullscreen or self.immersive.borderless))
            if show and getattr(self, 'act_translation', None) is not None and self.act_translation.isChecked():
                self.act_translation.setChecked(False)
            self._set_right_panel_visible(panel, show)
            self._fit_workbench()

    def _set_right_panel_visible(self, panel, show, *, expand=False):
        opening = show and (panel.isHidden() or expand)
        panel.setVisible(show)
        if opening:
            split = self.reader_split
            index = split.indexOf(panel)
            split.refresh()  # Apply the visibility change before checking the pane's width.
            if split.sizes()[index] == 0:
                # Both right panels share the trailing edge; reopen the collapsed handle.
                split.moveSplitter(split.width() - split.handleWidth() - panel.minimumWidth(), index)

    @property
    def export_tools(self):
        self._ensure_tools()
        return self._export_tools

    def _ensure_tools(self):
        if self._tools_ready:
            return
        self._tools_ready = True
        self.tools_panel.layout().addWidget(self._tools())
        self._export_tools.setCurrentIndex(self._tool_index)
        self._export_tools.currentChanged.connect(self._tool_changed)
        if hasattr(self, '_window_settings'):
            self._sync_controls()

    def _tool_changed(self, index):
        self._tool_index = index
        self._save_ui_preferences()

    def _ensure_arrange(self):
        if not self._arrange_ready:
            self._arrange_ready = True
            self._arrange_container.layout().addWidget(self._arrange_view())
            self._sync_controls()

    def _save_ui_preferences(self, *_):
        if hasattr(self, 'immersive') and self.immersive.borderless:
            return
        if not hasattr(self, '_window_settings'):
            return
        if hasattr(self, 'immersive') and self.immersive._syncing_visibility:
            return
        pages_visible = (self.immersive._pages_visible
                         if hasattr(self, 'immersive') and self.immersive.fullscreen
                         else self.act_pages.isChecked())
        for key, value in (('pagesVisible', pages_visible),
                           ('toolsVisible', self.act_tools.isChecked()),
                           ('sidebarMode', self.sidebar_mode.currentIndex()),
                           ('toolIndex', self._tool_index)):
            self._window_settings.setValue('mainWindow/' + key, value)

    def _restore_ui_preferences(self):
        self.act_tools.setChecked(self._window_settings.value('mainWindow/toolsVisible', False, type=bool))
        try:
            self._tool_index = max(-1, min(6, self._window_settings.value('mainWindow/toolIndex', 0, type=int)))
        except (TypeError, ValueError):
            self._tool_index = 0
        for key, widget in (('sidebarMode', self.sidebar_mode),):
            try:
                index = self._window_settings.value('mainWindow/' + key, 0, type=int)
            except (TypeError, ValueError):
                index = 0
            widget.setCurrentIndex(index if 0 <= index < widget.count() else 0)
        self.immersive.auto_action.setChecked(
            self._window_settings.value('reading/sidebarAutoHide', True, type=bool))
        self.act_pages.setChecked(self._window_settings.value('mainWindow/pagesVisible', False, type=bool))

    def _saved_sidebar_thumb_width(self) -> int:
        try:
            width = self._window_settings.value('reading/sidebarThumbWidth', 0, type=int)
        except (TypeError, ValueError):
            return 0
        return width if width >= THUMB_MIN_W else 0

    def _default_reading_view(self):
        layout = self._window_settings.value('reading/defaultLayout', 'single')
        zoom = self._window_settings.value('reading/defaultZoomMode', 'page')
        return (layout if layout in ('single', 'spread', 'four') else 'single',
                zoom if zoom in ('page', 'width') else 'page')

    def save_default_reading_view(self):
        if not self.ws.pages or self._zoom_mode not in ('page', 'width'):
            return
        self._window_settings.setValue('reading/defaultLayout', self._reading_layout)
        self._window_settings.setValue('reading/defaultZoomMode', self._zoom_mode)
        self._window_settings.sync()
        layout = self.reading_layout_actions[self._reading_layout].text()
        zoom = self.reading_zoom_actions[self._zoom_mode].text()
        self.statusBar().showMessage(tr('默认视图已设为：{p0} · {p1}；新打开的文档将使用此设置。', p0=f'{layout}', p1=f'{zoom}'), 6000)

    def reset_ui_preferences(self):
        self._hidden_toolbar_buttons.clear()
        self._window_settings.remove('mainWindow/hiddenToolbarButtons')
        self._fit_workbench()
        self.immersive.auto_action.setChecked(True)
        self.immersive.reset_width()
        self._window_settings.remove('reading/sidebarThumbWidth')
        self._sidebar_thumb_w = 0
        for tab in self._tabs:
            tab.sidebar_thumb_width = 0
        self._window_settings.remove('reading/sidebarAutoHide')
        self.act_pages.setChecked(False)
        self.act_tools.setChecked(False)
        self.act_translation.setChecked(False)
        self.sidebar_mode.setCurrentIndex(0)
        self._tool_index = 0
        if self._tools_ready:
            self._export_tools.setCurrentIndex(0)
        self._window_settings.remove('reading/defaultLayout')
        self._window_settings.remove('reading/defaultZoomMode')
        self._set_reading_layout('single')
        self._set_zoom_mode('page')
        self.reading_orb.restore()
        self.set_selection_bar_enabled(_DEFAULT_SHOW_SELECTION_BAR, announce=False)
        self._save_ui_preferences()
        self.statusBar().showMessage(tr('界面已恢复默认，文档与存储设置保留。'), 5000)

    def _build(self) -> None:
        self._chrome_actions()
        self.stack = QStackedWidget()
        self.stack.addWidget(self._main_view())
        # The model/view are cheap and shared by selection/drag logic. Build the
        # sorting toolbar and preview popup only when its page is first opened.
        self.arrange_view = self._list_view(True)
        self.arrange_zoom_label = _ZoomLabel()
        self.arrange_zoom_label.reset_requested.connect(self.arrange_zoom_fit)
        self.arrange_preview = None
        self._arrange_container = QWidget()
        self.arrange_view.setParent(self._arrange_container)
        self.arrange_view.hide()
        self.arrange_zoom_label.setParent(self._arrange_container)
        self.arrange_zoom_label.hide()
        QVBoxLayout(self._arrange_container).setContentsMargins(0, 0, 0, 0)
        self.stack.addWidget(self._arrange_container)
        self.stack.currentChanged.connect(lambda *_: self._apply_thumb_size())
        self.setStatusBar(QStatusBar())
        status_widgets = QWidget(self.statusBar())
        status_layout = QHBoxLayout(status_widgets)
        status_layout.setContentsMargins(0, 0, 0, 0)
        self.render_progress = QProgressBar(status_widgets)
        self.render_progress.setRange(0, 0)
        self.render_progress.setTextVisible(False)
        self.render_progress.setFixedSize(88, 5)
        set_theme_style(self.render_progress,
            "QProgressBar { border: none; background: #DDEBE5; border-radius: 2px; }"
            "QProgressBar::chunk { background: #149587; border-radius: 2px; }")
        self.render_label = QLabel(tr('正在渲染页面'), status_widgets)
        # Match the status message height so rendering does not resize the reader.
        set_theme_style(self.render_label, "font-size: 13px;")
        self.render_label.ensurePolished()
        # 与主题同步时统一测量，仍在窗口首次显示前固定尺寸。
        for widget in (self.render_label, self.render_progress):
            policy = widget.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            widget.setSizePolicy(policy)
        # addPermanentWidget 会自动显示未显式隐藏的控件并触发布局和字体测量。
        # 空窗口先隐藏，渲染状态需要时再显示。
        self.render_label.hide()
        self.render_progress.hide()
        status_layout.addWidget(self.render_label)
        status_layout.addWidget(self.render_progress)
        # 一次注册，避免 QStatusBar 为每个控件重复重建整个布局。
        self.statusBar().addPermanentWidget(status_widgets)
        self.update_notice_button = QToolButton(self.statusBar())
        self.update_notice_button.setObjectName("updateNotice")
        set_theme_style(self.update_notice_button, '''
            QToolButton#updateNotice { color: #0F766E; background: #E9F3ED;
                border: 1px solid #C8DDD0; border-radius: 6px; min-height: 20px; padding: 1px 10px; }
            QToolButton#updateNotice:hover { background: #DCEDE2; }
            QToolButton#updateNotice:focus { border: 2px solid #0F766E; }
            QToolButton#updateNotice[onHome="true"] { min-height: 0; padding: 0; border: none; }
        ''')
        self.update_notice_button.setAccessibleName(tr('查看新版本的更新内容'))
        self.update_notice_button.setToolTip(tr('在软件内查看本次更新内容与下载入口'))
        self.update_notice_button.clicked.connect(self.show_updates)
        self.update_notice_button.hide()
        self.statusBar().addPermanentWidget(self.update_notice_button)
        self._export_notice = self.undo_delete = self.save_state = None
        # 只在真的忙的时候轮询，空闲就停表。
        self._render_status_timer = QTimer(self)
        self._render_status_timer.setInterval(120)
        self._render_status_timer.timeout.connect(self._update_render_progress)
        self._render_show_timer = QTimer(self)
        self._render_show_timer.setSingleShot(True)
        self._render_show_timer.setInterval(RENDER_SHOW_DELAY_MS)
        self._render_show_timer.timeout.connect(self._show_render_progress)
        self._render_hide_timer = QTimer(self)
        self._render_hide_timer.setSingleShot(True)
        self._render_hide_timer.setInterval(RENDER_HIDE_DELAY_MS)
        self._render_hide_timer.timeout.connect(self._hide_render_progress)
        self.model.busy.connect(self._note_render_busy)
        self.setMenuWidget(TitleBar(self))
        file_menu = CommandMenu.add_to(self._menubar, tr('文件'))
        self.open_action = self._act(tr('打开 PDF / OFD / 图片'), self.open_files)
        file_menu.addAction(self.open_action)
        self.new_window_action = self._act(tr('新建窗口'), lambda: self.open_new_window())
        self.new_window_action.setStatusTip(tr('打开一个独立的纸序 PDF 窗口，便于并排核对不同文档'))
        file_menu.addAction(self.new_window_action)
        recent_action = self._act(tr('最近阅读记录…'), self.manage_reading_history)
        recent_action.setEnabled(self.reading_history.enabled)
        self.reading_history.enabled_changed.connect(recent_action.setEnabled)
        file_menu.addAction(recent_action)
        file_menu.addSeparator()
        self.save_action = self._act(tr('保存'), self.save)
        self.save_as_action = self._act(tr('另存为'), lambda: self.save(True))
        self.close_file_action = self._act(tr('关闭当前文件'), self.close_current_file)
        self.close_file_action.setStatusTip(tr('关闭当前文件并返回首页'))
        for action in (self.save_action, self.save_as_action, self.close_file_action):
            file_menu.addAction(action)
        file_menu.addSeparator()
        self.print_action = self._act(tr('打印'), self.print_document)
        file_menu.addAction(self.print_action)
        file_menu.addAction(self._act(tr('批量打印'), self.batch_print_documents))
        file_menu.addSeparator()
        self.settings_action = self._act(tr('应用设置'), lambda: self.open_settings('general'))
        self.settings_action.setStatusTip(tr('集中管理常规、保存、存储、翻译、快捷键与更新设置'))
        file_menu.addAction(self.settings_action)
        file_menu.addSeparator()
        file_menu.addAction(self._act(tr('退出'), self.exit_reader))
        edit = CommandMenu.add_to(self._menubar, tr('编辑'))
        self.undo_action = self.undo_group.createUndoAction(self, tr('撤销'))
        self.redo_action = self.undo_group.createRedoAction(self, tr('重做'))
        edit.addAction(self.undo_action)
        edit.addAction(self.redo_action)
        edit.addSeparator()
        self.copy_pages_action = self._act(tr('复制页面'), self.copy_pages)
        self.copy_pages_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.copy_pages_action.setStatusTip(tr('复制所选页面，可粘贴到本文件或本窗口的其他标签页。'))
        for page_view in (self.left_view,self.arrange_view):
            page_view.addAction(self.copy_pages_action)
        edit.addAction(self.copy_pages_action)
        self.paste_pages_action = self._act(tr('粘贴为页面'), self.paste_pages)
        self.paste_pages_action.setStatusTip(tr('将复制的 PDF、图片文件或截图粘贴为新页面；可先点击缩略图或页面间隙。'))
        edit.addAction(self.paste_pages_action)
        self.select_all_action = self._act(tr('全选'), self._select_all_in_focus)
        edit.addAction(self.select_all_action)
        edit.addAction(self.find_action)
        edit.addSection(tr('审阅与框选处理'))
        edit.addAction(self._act(tr('审阅与文字修正…'), self.open_annotation_tools))
        self.capture_menu = CommandMenu.add_to(edit, tr('框选图片'))
        self.capture_action = self._act(tr('预览／另存为 PNG'), lambda: self.region_capture.begin_after_menu(copy_only=False))
        self.capture_action.setIcon(toolbar_icon('image'))
        self.capture_action.setToolTip(tr('框选原文，连同批注说明复制或保存为图片'))
        self.capture_copy_action = self._act(tr('框选并复制图片'), lambda: self.region_capture.begin_after_menu(copy_only=True))
        self.capture_copy_action.setIcon(toolbar_icon('copy'))
        self.capture_copy_action.setToolTip(tr('框选原文，连同批注说明直接复制为图片，不打开预览'))
        self.capture_menu.addActions([self.capture_copy_action, self.capture_action])
        self.region_translate_action = self._act(tr('框选翻译…'), self.begin_region_translate)
        self.region_translate_action.setIcon(toolbar_icon('region-translate'))
        self.region_translate_action.setToolTip(tr('框选原文、图表或扫描区域，自动提取文字或本地 OCR 并翻译'))
        edit.addAction(self.region_translate_action)
        self.annot_crop_action = self._act(tr('区域摘录…'), self.open_annotation_crop)
        edit.addAction(self.annot_crop_action)

        self.insert_action = self._act(tr('插入页面…'), self.insert_files)
        self.append_action = self._act(tr('合并文件…'), self.append_files)
        self.merge_open_action = self._act(tr('合并已打开文件'), self.merge_open_files)
        self.merge_open_action.setIcon(toolbar_icon('merge'))
        self.merge_open_action.setToolTip(tr('勾选已打开的 PDF，默认合并另存，也可覆盖指定文件'))
        self.merge_open_action.setEnabled(False)
        self.delete_action = self._act(tr('删除页面'), self.delete_pages)
        pages = CommandMenu.add_to(self._menubar, tr('页面'))
        pages.addSection(tr('合并与插入'))
        pages.addActions([self.insert_action, self.append_action, self.merge_open_action])
        pages.addAction(self._act(tr('交叉合并两个 PDF…'), self.interleave_files))
        pages.addSection(tr('拆分与提取'))
        self.extract_action = self._act(tr('提取页面…'), lambda: self.open_export_tool(0))
        self.split_action = self._act(tr('拆分文件…'), lambda: self.open_export_tool(1))
        self.split_page_action = self._act(tr('分割页面…'), self.split_selected_page)
        pages.addActions([self.extract_action, self.split_action, self.split_page_action])
        pages.addSection(tr('版面与旋转'))
        self.page_crop_action = self._act(tr('批量裁剪…'), self.crop_pages)
        pages.addAction(self.page_crop_action)
        self.page_size_action = self._act(tr('调整页面大小…'), self.resize_pages)
        self.page_numbers_action = self._act(tr('页码处理…'), self.open_page_numbers)
        self.page_rotate_actions = [self._act(tr('向左旋转 90°'), lambda: self.rotate(-90)),
                                    self._act(tr('向右旋转 90°'), lambda: self.rotate(90))]
        pages.addActions([self.page_size_action, self.page_numbers_action, *self.page_rotate_actions])
        pages.addSeparator()
        pages.addAction(self.delete_action)

        tools = CommandMenu.add_to(self._menubar, tr('工具'))
        tools.addSection(tr('扫描件处理与识别'))
        self.whiten_action = self._act(tr('扫描件增强…'), self.open_whitening)
        self.deskew_action = self._act(tr('扫描纠偏…'), self.open_deskew)
        self.color_cleanup_action = self._act(tr('去除彩色笔迹…'), self.open_color_cleanup)
        self.ocr_action = self._act(tr('文字识别（OCR）…'), self.open_ocr)
        self.named_split_action = self._act(tr('识别命名并拆分…'), self.open_naming_studio)
        self.workflow_action = self._act(tr('我的工作流…'), self.open_workflow)
        self.ocr_action.enabledChanged.connect(self.search_bar.update_feedback)
        tools.addActions([self.whiten_action, self.deskew_action, self.color_cleanup_action,
                          self.ocr_action, self.named_split_action, self.workflow_action])
        tools.addSection(tr('印记与核对'))
        self.watermark_action = self._act(tr('水印…'), self.open_watermarks)
        self.seam_stamp_action = self._act(tr('盖章…'), self.open_seam_stamps)
        self.seam_stamp_action.setToolTip(tr('在当前页盖一枚章，也可多页盖章或做骑缝章'))
        self.seam_stamp_action.setStatusTip(tr('在当前页盖一枚章，也可多页盖章或做骑缝章'))
        tools.addActions([self.watermark_action, self.seam_stamp_action])
        tools.addAction(self._act(tr('两份 PDF 对比（实验）…'), self.open_pdf_compare))
        tools.addSection(tr('压缩与安全'))
        self.compress_action = self._act(tr('压缩 PDF…'), self.compress_pdf)
        self.signature_info_action = self._act(tr('签名与保护信息…'), self.show_signature_info)
        tools.addActions([self.compress_action, self.signature_info_action])
        security = CommandMenu.add_to(tools, tr('安全与副本'))
        self.encrypt_action = self._act(tr('加密另存…'), self.encrypt_copy)
        self.decrypt_action = self._act(tr('解密另存…'), self.decrypt_copy)
        self.editable_action = self._act(tr('制作可编辑副本…'), self.editable_copy)
        security.addActions([self.encrypt_action, self.decrypt_action, self.editable_action])

        convert = CommandMenu.add_to(self._menubar, tr('转换'))
        convert.addSection(tr('转为 PDF'))
        convert.addAction(self._act(tr('Word 转 PDF…'), self.open_word_converter))
        convert.addAction(self._act(tr('图片转 PDF…'), self.images_to_pdf))
        convert.addAction(self._act(tr('Markdown 转 PDF…'), self.convert_markdown))
        convert.addSection(tr('从 PDF 导出'))
        self.pdf_word_action = self._act(tr('PDF 转 Word…'), lambda: self.open_word_converter(direction="pdf_to_word"))
        convert.addAction(self.pdf_word_action)
        self.convert_action = self._act(tr('PDF 转 Excel…'), lambda: self.convert_to_excel(choose_settings=True))
        self.image_export_action = self._act(tr('PDF 转图片…'), self.pdf_to_images)
        self.raster_action = self._act(tr('PDF 转图片版…'), self.rasterize_document)
        convert.addAction(self.convert_action)
        self.text_export_action = self._act(tr('PDF 转 TXT…'), self.export_text)
        convert.addAction(self.text_export_action)
        convert.addAction(self.image_export_action)
        convert.addAction(self.raster_action)
        convert.addSection(tr('独立图片工具'))
        self.image_compress_action = self._act(tr('压缩图片…'), self.compress_image_file)
        convert.addAction(self.image_compress_action)

        self.view_menu = view = CommandMenu.add_to(self._menubar, tr('视图'))
        self.mode_section = view.addSection(tr('工作模式'))
        mode_group = QActionGroup(self)
        self.reading_mode_action = self._act(tr('阅读模式'), lambda: self.set_work_mode(0))
        self.arrange_mode_action = self._act(tr('整理页面'), lambda: self.set_work_mode(1))
        for action in (self.reading_mode_action, self.arrange_mode_action):
            action.setCheckable(True)
            mode_group.addAction(action)
            view.addAction(action)
        self.reading_mode_action.setChecked(True)
        self.toggle_mode_action = self._act(tr('切换阅读／整理页面'), self.toggle_reading_mode)
        self.fit_view_action = self._act(tr('恢复缩略图默认大小'), self.zoom_fit)
        view.addSeparator()
        view.addMenu(self.reading_layout_menu)
        view.addActions([self.reading_colors_action, self.restore_reading_colors_action])
        self.theme_menu = CommandMenu.add_to(view, tr('界面主题'))
        self.theme_menu.setObjectName("themeMenu")
        self.theme_menu.setMinimumWidth(220)
        self.theme_menu.setToolTipsVisible(True)
        set_theme_style(self.theme_menu, '''
            QMenu#themeMenu::item:checked {
                background: #CCFBF1; color: #0F766E; font-weight: 600;
            }
        ''')
        self.theme_group = QActionGroup(self)
        self.theme_group.setExclusive(True)
        self.theme_actions = {}
        from app.shortcutcommands import COMMANDS
        for theme in THEMES:
            label = tr(COMMANDS[f'theme.{theme.key}'].label)
            action = QAction(theme_swatch(theme), label, self)
            action.setCheckable(True)
            action.setData(theme.key)
            action.setToolTip(tr(theme.description))
            action.setStatusTip(tr(theme.description) + tr('，点击立即切换并自动保存。'))
            action.triggered.connect(lambda checked=False, key=theme.key: self.change_theme(key))
            self.theme_group.addAction(action)
            self.theme_menu.addAction(action)
            self.theme_actions[theme.key] = action
        view.addSection(tr('侧栏与面板'))
        self.customize_toolbar_action = self._act(tr('自定义工具栏'), self._customize_toolbar)
        view.addAction(self.customize_toolbar_action)
        self.outline_action = self._act(tr('大纲书签'), self.open_outline)
        self.attachments_action = self._act(tr('附件'), self.open_attachments)
        view.addActions([self.act_pages, self.outline_action, self.attachments_action,
                         self.act_tools, self.act_translation])
        help_menu = self.help_menu
        self.quick_start_action = self._act(tr('操作指南'), self.show_quick_start)
        self.quick_start_action.setStatusTip(tr('查看拖入文件、缩放、移动页面与侧栏的常用操作'))
        self.feature_overview_action = self._act(tr('功能全览'), self.show_feature_overview)
        self.contribution_action = self._act(tr('贡献者致谢'), self.show_contributions)
        self.contribution_action.setStatusTip(tr('感谢为项目提供建议和问题反馈的朋友'))
        self.support_action = self._act(tr('支持作者'), self.show_support)
        self.about_action = self._act(tr('关于{p0}', p0=tr(APP_NAME)), self.show_about)
        self.about_action.setStatusTip(tr('查看版本、检查更新、项目地址与赞赏信息'))
        help_menu.addActions([self.quick_start_action, self.feature_overview_action,
                              self.contribution_action, self.support_action])
        help_menu.addSeparator()
        help_menu.addAction(self.about_action)
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.find_command_action = self._act(tr('查找功能'), self.show_command_search)
        self.find_command_action.setIcon(toolbar_icon('command-search', size=ICON_PX))
        self.workbench_bar = self._workbench_bar()
        layout.addWidget(self.workbench_bar)
        self.tab_bar = DocumentTabBar(self)
        layout.addWidget(self.tab_bar)
        layout.addWidget(self.stack, 1)
        self.setCentralWidget(root)
        self.stack.currentChanged.connect(self._sync_mode)
        from app.immersivereading import ImmersiveReading
        self.immersive = ImmersiveReading(self)
        self.selection_bar_action = QAction(tr('划词时显示快捷浮条'), self)
        self.selection_bar_action.setCheckable(True)
        self.selection_bar_action.setStatusTip(tr('选中正文文字后在选区旁显示快捷浮条'))
        self.selection_bar_action.triggered.connect(
            lambda checked=False: self.set_selection_bar_enabled(bool(checked)))
        self._sync_selection_bar_action()
        view.aboutToShow.connect(self._sync_selection_bar_action)
        view.addAction(self.immersive.auto_action)
        view.addSection(tr('专注阅读与界面'))
        view.addActions([self.immersive.fullscreen_action, self.immersive.borderless_action,
                         self.reading_orb.visibility_action, self.selection_bar_action])
        view.addAction(self._act(tr('恢复界面布局'), self.reset_ui_preferences))
        orb_menu = self.reading_orb.settings_menu
        orb_menu.addSeparator()
        orb_menu.addActions([self.immersive.fullscreen_action, self.immersive.borderless_action,
                             self.immersive.auto_action])
        orb_menu.addSeparator()
        orb_menu.addAction(self.reading_orb.hide_action)
        self.addAction(self.act_pages)
        self.addAction(self.outline_action)

    def show_command_search(self):
        if not hasattr(self, 'command_search'):
            from app.commandui import CommandSearch
            self.command_search = CommandSearch(self)
        self.command_search.open()

    def show_first_run_guide(self) -> None:
        if (self._closing or not self.isVisible()
                or getattr(self, '_contribution_intro', None) is not None):
            return
        contributions_seen = self._window_settings.value('onboarding/contributionsV1Seen', False, type=bool)
        if contributions_seen and self._window_settings.value('onboarding/quickStartSeen', False, type=bool):
            return
        if (self._opening_paths or self._saving or getattr(self, '_task_dialog', None)
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            QTimer.singleShot(400, self.show_first_run_guide)
            return
        if not contributions_seen:
            from app.contributionui import ContributionDialog
            self._contribution_intro = ContributionDialog(self, first_run=True)
            self._contribution_intro.finished.connect(self._finish_contribution_intro)
            self._contribution_intro.open()
            return
        self.show_quick_start()

    def _remember_contributions(self) -> None:
        # A milestone receipt, deliberately independent of later app versions.
        self._window_settings.setValue('onboarding/contributionsV1Seen', True)
        self._window_settings.sync()

    def _finish_contribution_intro(self, _result) -> None:
        self._remember_contributions()
        self._contribution_intro.deleteLater()
        self._contribution_intro = None
        QTimer.singleShot(0, self.show_first_run_guide)

    def show_quick_start(self) -> None:
        dialog = getattr(self, '_quick_start_dialog', None)
        if dialog is not None:
            dialog.raise_()
            dialog.activateWindow()
            return
        from app.quickstartui import QuickStartDialog
        self._quick_start_dialog = QuickStartDialog(self)
        self._quick_start_dialog.finished.connect(self._finish_quick_start)
        self._quick_start_dialog.open()

    def _finish_quick_start(self, _result) -> None:
        self._window_settings.setValue('onboarding/quickStartSeen', True)
        self._window_settings.sync()
        self._quick_start_dialog.deleteLater()
        self._quick_start_dialog = None

    def show_feature_overview(self) -> None:
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        overview = Path(__file__).resolve().parents[1] / 'docs' / 'features.html'
        if not overview.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(overview))):
            QMessageBox.warning(self, tr('功能全览'), tr('无法打开功能全览。请检查安装文件和默认浏览器设置。'))

    def show_contributions(self) -> None:
        from app.contributionui import ContributionDialog
        dialog = ContributionDialog(self)
        dialog.exec()
        self._remember_contributions()
        dialog.deleteLater()

    def show_support(self) -> None:
        from app.aboutui import show_support
        show_support(self)

    def show_about(self) -> None:
        from app.aboutui import AboutDialog
        dialog = AboutDialog(self, updates=self.updates)
        dialog.exec()
        dialog.deleteLater()

    def open_settings(self, tab: str = 'general') -> None:
        from app.settingsui import SettingsCenterDialog
        dialog = SettingsCenterDialog(self, initial_tab=tab)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def sync_window_open_mode(self) -> None:
        from app.instance import InstanceRouter, opens_in_new_window
        if opens_in_new_window(self._window_settings):
            if self._instance_router is not None:
                self._instance_router.stop_accepting()
                self._instance_router = None
            return
        if self._instance_router is None and not self._closing:
            app = QApplication.instance()
            if app is not None:
                router = InstanceRouter(app)
                if router.try_attach_if_available(self):
                    self._instance_router = router
                else:
                    router.close()

    def open_new_window(self, paths: list[str] | None = None) -> bool:
        if isinstance(paths, bool):
            paths = None
        from app.instance import launch_new_window
        try:
            launch_new_window(paths)
            return True
        except OSError as exc:
            QMessageBox.warning(self, tr('无法新建窗口'), str(exc))
            return False

    def open_tab_in_new_window(self, tab_id: int, *, close_source: bool = False) -> bool:
        tab = self._get_tab(tab_id)
        if tab is None or not tab.ws.path or not os.path.isfile(tab.ws.path):
            self.statusBar().showMessage(tr('请先保存当前文档，再在新窗口中打开。'), 5000)
            return False
        if self.store.is_temporary_source(tab.ws.path):
            self.statusBar().showMessage(tr('请先另存附件，再在新窗口中打开。'), 5000)
            return False
        if close_source:
            if len(self._tabs) <= 1:
                return False
            if tab.ws.dirty:
                self.statusBar().showMessage(tr('当前标签页有未保存修改，请先保存后再移至新窗口。'), 5000)
                return False
        if not self.open_new_window([tab.ws.path]):
            return False
        if close_source:
            if not self.close_tab(tab_id):
                return False
            self.statusBar().showMessage(tr('已在新窗口中打开此文档。'), 4000)
        elif tab.ws.dirty:
            self.statusBar().showMessage(tr('已在新窗口打开已保存的原文件。'), 5000)
        else:
            self.statusBar().showMessage(tr('已在新窗口中打开此文档。'), 4000)
        return True

    def close_other_tabs(self, keep_tab_id: int) -> None:
        other_ids = [tab.tab_id for tab in self._tabs if tab.tab_id != keep_tab_id]
        for tid in other_ids:
            if not self.close_tab(tid):
                break

    def configure_language(self):
        self.open_settings('general')

    def configure_updates(self) -> None:
        self.open_settings('system')

    def change_theme(self, key: str) -> None:
        saved = theme_manager().apply(key, self._window_settings)
        theme = current_theme()
        message = tr('已切换为“{p0}”主题，下次打开时继续使用。', p0=tr(theme.name)) if saved else tr('已切换为“{p0}”主题，但无法保存设置，本次运行有效。', p0=tr(theme.name))
        self.statusBar().showMessage(message, 5000)

    def _sync_theme_controls(self, *_args) -> None:
        theme = current_theme()
        for key, action in self.theme_actions.items():
            action.setChecked(key == theme.key)
        self.theme_button.setIcon(theme_swatch(theme))
        self.theme_button.setToolTip(tr('界面主题：{p0}，点击切换', p0=tr(theme.name)))
        self.theme_button.setAccessibleName(tr('界面主题，当前为{p0}', p0=tr(theme.name)))
        if self._export_notice is not None:
            self._export_check.setPixmap(toolbar_icon('check', 'success', 15).pixmap(15))
        self.preview_view.set_reading_colors(self._reading_colors)
        self._sync_reading_view_toolbar()
        self._size_render_label()

    def _size_render_label(self) -> None:
        messages = (tr('正在打开 PDF'), tr('正在渲染页面'), tr('正在生成缩略图'))
        metrics = self.render_label.fontMetrics()
        self.render_label.setFixedSize(
            max(metrics.horizontalAdvance(text) for text in messages) + 2,
            self.render_label.sizeHint().height(),
        )

    def configure_reading_colors(self):
        from app.readingcolors import ReadingColorsDialog
        dialog = ReadingColorsDialog(self, self._reading_colors, self.preview_view.set_reading_colors)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._reading_colors = dialog.colors
                self._reading_colors.save(self._window_settings)
        finally:
            self.preview_view.set_reading_colors(self._reading_colors)
            self.restore_reading_colors_action.setEnabled(self._reading_colors.enabled)
            if getattr(self, '_translation', None) is not None:
                self._translation.refresh_colors()
            dialog.deleteLater()

    def restore_reading_colors(self):
        self._reading_colors = replace(self._reading_colors, enabled=False)
        self._reading_colors.save(self._window_settings)
        self.preview_view.set_reading_colors(self._reading_colors)
        self.restore_reading_colors_action.setEnabled(False)
        if getattr(self, '_translation', None) is not None:
            self._translation.refresh_colors()
        self.statusBar().showMessage(tr('已恢复文档原色。'), 4000)

    def show_updates(self) -> None:
        from app.updateui import show_update_dialog
        show_update_dialog(self, self.updates)

    def _place_update_notice(self, available: bool) -> None:
        # Home has a persistent footer. The reader keeps the status-bar action.
        self._update_notice_available = available
        if self.preview_empty is not None and self.preview_empty.isVisible():
            self.preview_empty._set_home_notice(True)
        else:
            self.update_notice_button.setVisible(available)

    def _update_release_notice(self) -> None:
        show_notice = self.updates.reminders_enabled and self.updates.update_available
        tag = self.updates.latest_tag
        self.update_notice_button.setText(tr('查看更新 {p0}', p0=f'{tag}'))
        self._place_update_notice(show_notice)

        message = tr('发现新版本 {p0}，点击“查看更新”了解更新内容。', p0=f'{tag}') if show_notice else ""
        if message == self._notified_update_message:
            return
        status_bar = self.statusBar()
        if message:
            status_bar.showMessage(message, 15000)
        elif status_bar.currentMessage() == self._notified_update_message:
            status_bar.clearMessage()
        self._notified_update_message = message

    def manage_storage(self) -> None:
        self.open_settings('storage')

    def manage_context_menus(self) -> None:
        self.open_settings('system')

    @staticmethod
    def _workbench_group(bar):
        group = QFrame(bar)
        group.setObjectName("workbenchGroup")
        group.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_theme_style(group, '''
            QFrame#workbenchGroup { background: transparent; }
            QFrame#workbenchGroup QToolButton { padding: 0; min-width: 26px; min-height: 26px; }
        ''')
        row = QHBoxLayout(group)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)
        return group

    def _workbench_bar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("workbench")
        bar.addAction(self.customize_toolbar_action)
        bar.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        hidden = self._window_settings.value('mainWindow/hiddenToolbarButtons', '')
        self._hidden_toolbar_buttons = set(hidden.split()) if isinstance(hidden, str) else set()
        self._toolbar_buttons = {}
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(2)
        bar.setFixedHeight(40)
        set_theme_style(bar, "QFrame#workbench QToolButton { padding: 0; min-width: 26px; min-height: 26px; } QSpinBox { padding: 2px; min-height: 24px; }")
        actions = QHBoxLayout()
        actions.setSpacing(2)
        for action, icon, source_size in (
            (self.open_action, "document-open", ICON_PX), (self.append_action, "merge-files", ICON_PX),
            (self.save_action, "save", ICON_PX), (self.save_as_action, "save-as", 20),
            (self.print_action, "print", ICON_PX),
            (self.undo_action, "undo", 20), (self.redo_action, "redo", 20),
        ):
            button = self._icon_btn(icon, action.text(), action.trigger, source_size=source_size)
            self._toolbar_buttons[icon] = button
            button.setFixedSize(28, 28)
            actions.addWidget(button)
            def sync(a=action, b=button):
                b.setEnabled(a.isEnabled())
                shortcut = a.shortcut().toString()
                b.setToolTip(f"{a.text()} ({shortcut})" if shortcut else a.text())
            action.changed.connect(sync)
            sync()
        layout.addLayout(actions)
        layout.addSpacing(6)
        self.mode_switch = QFrame(bar)
        self.mode_switch.setObjectName('modeSwitch')
        self.mode_switch.setAccessibleName(tr('工作模式'))
        self.mode_switch.setFixedHeight(32)
        modes = QHBoxLayout(self.mode_switch)
        modes.setContentsMargins(2, 1, 2, 1)
        modes.setSpacing(2)
        self._document_actions = document = QHBoxLayout()
        document.setSpacing(2)
        self.mode_group = QButtonGroup(self)
        self.mode_buttons = []
        for index, (label, icon) in enumerate(((tr('阅读'), "book-open"), (tr('整理页面'), "layout-grid"))):
            button = self._icon_btn(icon, label, lambda checked=False, i=index: self.stack.setCurrentIndex(i))
            button.setFixedSize(28, 28)
            button.setCheckable(True)
            button.setIcon(toolbar_icon(icon, '#4D6B67'))
            button.setToolTip(tr('{p0}模式', p0=f'{label}'))
            button.toggled.connect(lambda checked, b=button, name=icon:
                                   b.setIcon(toolbar_icon(name, '#FFFFFF' if checked else '#4D6B67')))
            self.mode_group.addButton(button, index)
            self.mode_buttons.append(button)
            modes.addWidget(button)
        self.mode_buttons[0].setChecked(True)
        layout.addWidget(self.mode_switch)
        layout.addSpacing(6)
        self.review_button = self._icon_btn("pen", tr('审阅与文字修正'), self.toggle_annotation_tools)
        self.review_button.setFixedSize(28, 28)
        self.review_button.setCheckable(True)
        document.addWidget(self.review_button)
        self.search_button = self._action_btn(self.find_action)
        self.search_button.setFixedSize(28, 28)
        document.addWidget(self.search_button)
        self._aloud = None
        self.aloud_button = self._icon_btn('read-aloud', tr('朗读'), self._toggle_read_aloud, source_size=ICON_PX)
        self.aloud_button.setFixedSize(28, 28)
        self.aloud_button.setToolTip(tr('点击朗读，右键切换音色'))
        self.aloud_button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.aloud_button.customContextMenuRequested.connect(self._aloud_voices)
        document.addWidget(self.aloud_button)
        self.translation_button = self._action_btn(self.act_translation)
        self.translation_button.setFixedSize(28, 28)
        document.addWidget(self.translation_button)
        self._toolbar_buttons.update({
            'review': self.review_button, 'search': self.search_button,
            'read-aloud': self.aloud_button, 'translate': self.translation_button,
        })
        self.document_name = QLabel(bar)
        self.document_name.setObjectName("documentName")
        self.document_name.setMinimumWidth(80)
        self.document_name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.document_name.hide()
        layout.addLayout(document)
        layout.addSpacing(6)
        self.top_page_buttons = []
        for icon, label, slot in (
            ("page-rotate-left", tr('左转所选页'), lambda: self.rotate(-90)),
            ("page-rotate-right", tr('右转所选页'), lambda: self.rotate(90)),
            ("delete-page", tr('删除所选页'), self.delete_pages),
            ("extract-pages", tr('提取所选页'), self.extract_selected),
        ):
            button = self._icon_btn(icon, label, slot, danger=icon == "delete-page", source_size=ICON_PX)
            button.setFixedSize(28, 28)
            self.top_page_buttons.append(button)
            self._toolbar_buttons[icon] = button
            self._selection_buttons.append(button)
            if icon == "delete-page":
                self._delete_buttons.append(button)
            layout.addWidget(button)
        self._file_tools = self._workbench_group(bar)
        self.split_tool_button = self._icon_btn("split-file", tr('拆分文件'), self.open_split_popup, source_size=ICON_PX)
        self.split_tool_button.setFixedSize(28, 28)
        self._file_tools.layout().addWidget(self.split_tool_button)
        self.merge_open_button = self._action_btn(self.merge_open_action)
        self.merge_open_button.setFixedSize(28, 28)
        self.merge_open_button.hide()
        self._file_tools.layout().addWidget(self.merge_open_button)
        self._toolbar_buttons.update({
            'split-file': self.split_tool_button, 'merge-open': self.merge_open_button,
            'first': self.first_page, 'previous': self.previous_page, 'next': self.next_page,
            'last': self.last_page, 'zoom-out': self.zoom_out_button, 'zoom-in': self.zoom_in_button,
            'zoom-fit': self.zoom_fit_button, 'page-layout': self.reading_layout_button,
        })
        layout.addWidget(self._file_tools)
        layout.addStretch()
        layout.addWidget(self.navigation_bar)
        self._view_tools = self._workbench_group(bar)
        views = self._view_tools.layout()
        for key, action in (('commands', self.find_command_action), ('pages', self.act_pages),
                            ('tools', self.act_tools)):
            button = self._action_btn(action)
            self._toolbar_buttons[key] = button
            button.setFixedSize(28, 28)
            views.addWidget(button)
        self.theme_button = QToolButton(self._view_tools)
        self.theme_button.setObjectName("themeSwitch")
        self.theme_button.setText(tr('主题'))
        self.theme_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.theme_button.setIconSize(QSize(20, 12))
        self.theme_button.setFixedSize(28, 28)
        self.theme_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.theme_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.theme_button.setMenu(self.theme_menu)
        set_theme_style(self.theme_button, """
            QToolButton#themeSwitch {
                min-width: 26px; min-height: 26px; padding: 0; border: 1px solid transparent;
            }
            QToolButton#themeSwitch:focus { border-color: #0F766E; }
            QToolButton#themeSwitch::menu-indicator { image: none; }
        """)
        views.addWidget(self.theme_button)
        self._toolbar_buttons['theme'] = self.theme_button
        layout.addWidget(self._view_tools)
        return bar

    def _customize_toolbar(self):
        from app.toolbarsettings import ToolbarSettings
        from app.savesettings import save_preferences

        dialog = ToolbarSettings(self, self._toolbar_buttons, self._hidden_toolbar_buttons)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            hidden = {key for key, check in dialog.checks.items() if not check.isChecked()}
            if not save_preferences(self._window_settings, {'mainWindow/hiddenToolbarButtons': ' '.join(sorted(hidden))}):
                QMessageBox.warning(self, tr('设置未保存'), tr('无法保存设置，请检查当前用户的写入权限。'))
                return
            self._hidden_toolbar_buttons = hidden
            self._fit_workbench()
        finally:
            dialog.deleteLater()

    def _ensure_aloud(self):
        if self._aloud is None:
            from app.readaloudui import ReadAloud
            self._aloud = ReadAloud(self)
        return self._aloud

    def _active_aloud(self):
        # Opening the voice picker creates a reader but does not start playback.
        reader = self._aloud
        return reader if reader is not None and reader.state == 'playing' and reader._current() else None

    def _aloud_voices(self, point):
        self._ensure_aloud().bar.voice.menu().popup(self.aloud_button.mapToGlobal(point))

    def _toggle_read_aloud(self):
        self._ensure_aloud().toggle()

    def _fit_workbench(self):
        if not hasattr(self, 'workbench_bar'):
            return
        bar = self.workbench_bar
        if bar.isHidden():
            self._wb_cache_key = None
            return
        w = self.width()
        arrange = self._in_arrange()
        has_pages = bool(self.ws.pages)
        maximized = self.isMaximized()
        hidden = self._hidden_toolbar_buttons
        merge_enabled = self.merge_open_action.isEnabled()
        trans_ready = bool(self._translation_ready)
        font_scale = current_font_scale()
        static_key = (
            arrange, has_pages, maximized, frozenset(hidden), merge_enabled, trans_ready,
            self._arrange_ready, font_scale, self.mode_buttons[0].accessibleName(),
        )
        cached = getattr(self, '_wb_cache_key', None)
        if cached is not None and cached[0] == static_key and cached[1] <= w < cached[2]:
            if arrange and self._arrange_ready and hasattr(self, '_arrange_commands'):
                self._fit_arrange_commands()
            return
        views, files = self._view_tools, self._file_tools

        def row_width():
            # 即使视图按钮已移到标签栏，也按完整工具栏测量，避免反复移入移出。
            width = bar.layout().minimumSize().width()
            for group in (views, files):
                if group.parentWidget() is not bar:
                    width += group.sizeHint().width() + bar.layout().spacing()
            return width

        moved = False

        def place(group, target, index):
            nonlocal moved
            if group.parentWidget() is target:
                return
            moved = True
            focused = group.focusWidget()
            restore_focus = focused is not None and focused.hasFocus()
            target.layout().insertWidget(index, group)
            group.show()
            if restore_focus:
                focused.setFocus()

        # User preferences only filter the toolbar. Menu actions and shortcuts stay available.
        conditional = {
            self.first_page: w >= 1050, self.last_page: w >= 1050,
            self.merge_open_button: merge_enabled,
            self.review_button: not arrange, self.search_button: not arrange,
            self.aloud_button: not arrange and has_pages,
            self.translation_button: not arrange and trans_ready,
            **{button: not arrange for button in self.top_page_buttons},
        }
        vis_changed = False
        for key, button in self._toolbar_buttons.items():
            if key != 'page-layout':
                want = key not in hidden and conditional.get(button, True)
                if button.isHidden() == want:
                    button.setVisible(want)
                    vis_changed = True
        if vis_changed:
            # Invalidate the nested width hints before measuring this resize, not the previous one.
            self._reader_page_controls.updateGeometry()
            self.navigation_bar.updateGeometry()
        if arrange and self._arrange_ready and hasattr(self, '_arrange_commands'):
            self._fit_arrange_commands()
        show_speech = not arrange and has_pages
        compact = show_speech and 'read-aloud' not in hidden and w < 1200
        spacing_changed = False
        bar_sp = 0 if compact else 2
        if bar.layout().spacing() != bar_sp:
            bar.layout().setSpacing(bar_sp)
            spacing_changed = True
        if files.layout().spacing() != bar_sp:
            files.layout().setSpacing(bar_sp)
            spacing_changed = True
        nav_sp = 4 if compact else 8
        if self.navigation_bar.layout().spacing() != nav_sp:
            self.navigation_bar.layout().setSpacing(nav_sp)
            spacing_changed = True
        zoom_sp = 2 if compact else 4
        if self._reader_zoom_controls.layout().spacing() != zoom_sp:
            self._reader_zoom_controls.layout().setSpacing(zoom_sp)
            spacing_changed = True
        if vis_changed or spacing_changed:
            self._document_actions.invalidate()
        expanded = 'page-layout' not in hidden and maximized and not arrange and w >= 1100
        strip_changed = False
        if self.reading_layout_strip.isHidden() == expanded:
            self.reading_layout_strip.setVisible(expanded)
            strip_changed = True
        want_layout_btn = 'page-layout' not in hidden and not expanded
        if self.reading_layout_button.isHidden() == want_layout_btn:
            self.reading_layout_button.setVisible(want_layout_btn)
            strip_changed = True
        if strip_changed or spacing_changed:
            self._reader_zoom_controls.updateGeometry()
            self.navigation_bar.updateGeometry()
        show_text = arrange or w >= 1100
        mode_min_req = 0
        if show_text:
            mode_widths = [b.fontMetrics().horizontalAdvance(b.accessibleName()) + 40 for b in self.mode_buttons]
            base_row_w = row_width()
            delta_mode = sum(mode_widths) - sum(b.minimumWidth() for b in self.mode_buttons) + 6
            mode_min_req = base_row_w + delta_mode
            show_text = w >= mode_min_req
        else:
            mode_widths = [28] * len(self.mode_buttons)
        mode_changed = False
        for button, width in zip(self.mode_buttons, mode_widths):
            want_text = button.accessibleName() if show_text else ''
            want_style = (Qt.ToolButtonStyle.ToolButtonTextBesideIcon if show_text
                          else Qt.ToolButtonStyle.ToolButtonIconOnly)
            want_w = width if show_text else 28
            if button.text() != want_text:
                button.setText(want_text)
                mode_changed = True
            if button.toolButtonStyle() != want_style:
                button.setToolButtonStyle(want_style)
                mode_changed = True
            if button.width() != want_w or button.minimumWidth() != want_w or button.maximumWidth() != want_w:
                button.setFixedSize(want_w, 28)
                mode_changed = True
        if mode_changed:
            self.mode_switch.updateGeometry()
        expanded_req = 0
        expanded_reverted = False
        if expanded:
            expanded_req = row_width()
            if expanded_req > w:
                self.reading_layout_strip.hide()
                self.reading_layout_button.show()
                self._reader_zoom_controls.updateGeometry()
                self.navigation_bar.updateGeometry()
                expanded_reverted = True
        # 窄窗口借用标签栏已有的空位，旋转、删除、提取和朗读仍可直接点击。
        required = row_width()
        views_w = views.sizeHint().width() + bar_sp
        files_req = required - views_w
        if show_speech and required > w:
            place(views, self.tab_bar, -1)
        else:
            place(views, bar, -1)
        if show_speech and files_req > w:
            place(files, self.tab_bar, self.tab_bar.layout().indexOf(views))
        else:
            place(files, bar, bar.layout().indexOf(self.top_page_buttons[-1]) + 1)
        # 同步激活工具栏与主窗口布局，避免 Windows WM_SIZE 同步首帧绘制旧布局后又在 LayoutRequest 跳变。
        if vis_changed or spacing_changed or strip_changed or mode_changed or expanded_reverted or moved:
            if bar.layout() is not None:
                bar.layout().activate()
            if moved and self.tab_bar.layout() is not None:
                self.tab_bar.layout().activate()
            if self.layout() is not None:
                self.layout().activate()
        # 计算本次布局结论保持不变的安全宽度区间，区间内继续拖动缩放直接 O(1) 返回。
        breakpoints = [1050, 1100, 1200]
        if mode_min_req > 0:
            breakpoints.append(mode_min_req)
        if expanded_req > 0:
            breakpoints.append(expanded_req + 1)
        if show_speech:
            breakpoints.append(required + 1)
            breakpoints.append(files_req + 1)
        lo = max((bp for bp in breakpoints if bp <= w), default=0)
        hi = min((bp for bp in breakpoints if bp > w), default=1 << 20)
        self._wb_cache_key = (static_key, lo, hi)

    def open_export_tool(self, index: int) -> None:
        self._ensure_tools()
        if index == 2 and not self.excel_options.range_mode.isChecked():
            scope = preferred_scope(self.ws.target_indices(), len(self.ws.pages))
            getattr(self.excel_options, scope).setChecked(True)
        self.stack.setCurrentIndex(0)
        self.act_tools.setChecked(True)
        self.export_tools.setCurrentIndex(index)

    def open_split_popup(self) -> None:
        if not self.split_tool_button.isEnabled():
            return
        self._ensure_tools()
        if not hasattr(self, '_split_menu'):
            from app.filesplitui import SplitOptions
            self._split_menu = menu = QMenu(self)
            menu.setAccessibleName(tr('拆分文件'))
            options = SplitOptions(self._btn(tr('拆分到文件夹…'), self._split_from_popup, primary=True), self)
            options.setMinimumWidth(320)
            options.setContentsMargins(12, 12, 12, 12)
            action = QWidgetAction(menu)
            action.setDefaultWidget(options)
            menu.addAction(action)
            self._split_popup_options = options
            options.changed.connect(lambda: self.split_options.copy_from(options))

            def resize_popup():
                options.layout().activate()
                # QMenu caches widget action sizes until the action changes.
                action.setData(options.sizeHint())
                menu.adjustSize()

            menu.aboutToShow.connect(resize_popup)
            options.changed.connect(lambda: QTimer.singleShot(0, resize_popup))
        self._split_popup_options.copy_from(self.split_options)
        self._update_export_controls()
        button = self.split_tool_button
        self._split_menu.popup(button.mapToGlobal(QPoint(0, button.height() + 4)))
        self._split_popup_options.mode_group.checkedButton().setFocus(Qt.FocusReason.PopupFocusReason)

    def _split_from_popup(self) -> None:
        self._split_menu.close()
        self.split()

    def _sync_mode(self, index: int) -> None:
        if getattr(self, '_aloud', None):
            self._aloud.sync()
        if index == 1 and hasattr(self, 'immersive') and self.immersive.fullscreen:
            self.stack.setCurrentIndex(0)
            return
        if index == 1:
            if self._zoom_animation_running():
                self._zoom_animation.setCurrentTime(self._zoom_animation.duration())
            self._ensure_arrange()
        self.mode_buttons[index].setChecked(True)
        (self.reading_mode_action, self.arrange_mode_action)[index].setChecked(True)
        # Leave the window action registered in both modes. Only its menu entry changes.
        if index == 1:
            self.view_menu.insertAction(self.reading_layout_menu.menuAction(), self.fit_view_action)
        else:
            self.view_menu.removeAction(self.fit_view_action)
        self.navigation_bar.setVisible(bool(self.ws.pages) and index == 0 and not (
            hasattr(self, 'immersive') and self.immersive.borderless))
        self._fit_workbench()
        if index == 1 and hasattr(self, "annotation_tools"):
            if self.annotation_tools.deactivate() is False:
                self.stack.setCurrentIndex(0)
                return
        if index == 0:
            self._reading_settle_timer.stop()
            self.rendering.scrolling = self._scrolling = False
            self._update_preview(lightweight=True)
            self.rendering._dispatch()
        else:
            self._reading_settle_timer.stop()
            self.rendering.scrolling = self._scrolling = False
            self.rendering.prune()
            self.rendering._dispatch()
        self._prune_visible_thumbs()
        self._sync_selection()
        if getattr(self, '_translation', None) is not None:
            self._translation.set_panel_visible(self.act_translation.isChecked())
            if index == 1:
                self._translation.mini_bar.hide()
                self._translation.region_tool.cancel()
        view = self.arrange_view if index else self.left_view
        current = self.ws.preview_index()
        if current is not None:
            view.scrollTo(self.model.index(current))

    def _ensure_document_status(self) -> None:
        """首页不创建文档专用控件，首次使用时按原顺序注册。"""
        if self._export_notice is not None:
            return
        self._export_notice = self._build_export_notice()
        self.undo_delete = QPushButton(tr('撤销删除'), self.statusBar())
        self.undo_delete.setObjectName('undoDelete')
        self.undo_delete.setCursor(Qt.CursorShape.PointingHandCursor)
        self.undo_delete.setFixedHeight(24)
        self.undo_delete.clicked.connect(self.undo_action_trigger)
        self.save_state = ElidedTitleLabel(parent=self.statusBar())
        self.save_state.setObjectName("saveState")
        self.save_state.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.save_state.setFixedWidth(224)
        self.save_state.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        for widget in (self._export_notice, self.undo_delete, self.save_state):
            widget.hide()
            self.statusBar().addPermanentWidget(widget)

    def _sync_controls(self) -> None:
        count = len(self.ws.pages)
        if count:
            self._ensure_document_status()
            if self._translation_ready is None:
                self._sync_translation_button()
        self.attachments_action.setEnabled(bool(count))
        self.outline_action.setEnabled(bool(count))
        self.select_all_action.setEnabled(bool(count))
        for mode, action in self.reading_layout_actions.items():
            action.setChecked(mode == self._reading_layout)
        for mode, action in self.reading_zoom_actions.items():
            action.setChecked(mode == self._zoom_mode)
        read_only = self.store.operation_reason(self.ws.pages, "modify")
        self._controls_read_only_reason = read_only
        copy_reason = self.store.operation_reason(self.ws.pages, "copy")
        ofd_copy = any(ref.source_path.lower().endswith('.ofd') for ref in self.ws.pages)
        self.signature_info_action.setEnabled(bool(count))
        unknown_signature = any(self.store._source(ref.source_id).safety.signature == 'unknown' for ref in self.ws.pages)
        raster_reason = self.store.operation_reason(self.ws.pages, 'raster_copy')
        self._sync_page_navigation()
        save_reason = read_only
        if read_only and any(page.edits for page in self.ws.pages):
            save_operation = self.store.write_operation(self.ws.pages, WriteOptions(outline=self.ws.outline))
            save_reason = self.store.operation_reason(self.ws.pages, save_operation)
        for action in (self.save_action, self.save_as_action):
            action.setEnabled(bool(count) and not save_reason)
        self.close_file_action.setEnabled(bool(count) or bool(self.ws.path) or self.ws.dirty)
        self.compress_action.setEnabled(bool(count) and not read_only and not copy_reason)
        can_edit_content = bool(count) and not self.store.operation_reason(self.ws.pages, 'content_edit')
        self.ocr_action.setEnabled(can_edit_content and not copy_reason)
        self.watermark_action.setEnabled(bool(count) and not self.store.operation_reason(self.ws.pages, "annotate"))
        # 检查中仍可点击，_allow_operation 会等检查完成。签名结构不明时只允许导出页面外观。
        image_reason = raster_reason if unknown_signature else copy_reason
        self.image_export_action.setEnabled(bool(count) and not image_reason)
        self.text_export_action.setEnabled(bool(count) and not copy_reason)
        can_capture = bool(count) and not copy_reason
        for action in (self.capture_menu.menuAction(), self.capture_action, self.capture_copy_action):
            action.setEnabled(can_capture)
        self.region_translate_action.setEnabled(bool(count) and not copy_reason)
        self.act_translation.setEnabled(bool(count) and not copy_reason)
        if not count or copy_reason:
            self.act_translation.setChecked(False)
        self.annot_crop_action.setEnabled(bool(count) and not copy_reason)
        self.raster_action.setEnabled(bool(count) and not raster_reason)
        self.encrypt_action.setEnabled(bool(count) and not read_only)
        sources = [self.store._source(sid) for sid in dict.fromkeys(ref.source_id for ref in self.ws.pages)]
        encrypted = any(source.safety.encrypted for source in sources)
        signature_reason = next((source.safety.read_only_reason for source in sources
                                 if source.safety.signature in ('pending', 'unknown')), "")
        decrypt_hint = (tr('请先打开加密 PDF。') if not count else
                        signature_reason or (tr('另存未加密副本；有权限限制时需输入管理密码。') if encrypted
                                             else tr('当前文档未加密，无需解密。')))
        self.decrypt_action.setEnabled(encrypted and not signature_reason)
        self.decrypt_action.setToolTip(decrypt_hint)
        self.editable_action.setText(tr('制作影像副本') if unknown_signature else tr('制作可编辑副本'))
        self.editable_action.setEnabled(bool(count) and not (raster_reason if unknown_signature
                                        else self.store.operation_reason(self.ws.pages, 'editable_copy')))
        if self._tools_ready:
            self.editable_button.setText(tr('制作影像副本') if unknown_signature else tr('制作可编辑副本'))
            for button, action in ((self.compress_button, self.compress_action),
                                   (self.image_export_button, self.image_export_action),
                                   (self.encrypt_button, self.encrypt_action),
                                   (self.decrypt_button, self.decrypt_action),
                                   (self.editable_button, self.editable_action)):
                button.setEnabled(action.isEnabled())
            self.decrypt_button.setToolTip(decrypt_hint)
        self.print_action.setEnabled(bool(count) and not self.store.operation_reason(self.ws.pages, "print"))
        self.append_action.setEnabled(not read_only)
        self.paste_pages_action.setEnabled(not read_only)
        if hasattr(self, "insert_action"):
            self.insert_action.setEnabled(not read_only)
        if hasattr(self, "insert_button"):
            self.insert_button.setEnabled(not read_only)
        for view in (self.left_view, self.arrange_view):
            view.setDragEnabled(not read_only)
            view.setAcceptDrops(not read_only)
        selected = bool(self.ws.target_indices())
        self.copy_pages_action.setEnabled(selected and not read_only and not copy_reason)
        for action in self.page_rotate_actions:
            action.setEnabled(selected and not read_only)
        self._sync_page_actions(selected and not read_only)
        if self.undo_delete is not None:
            self.undo_delete.setVisible(self.ws.undo_stack.undoText() == '删除页面')
        if self._tools_ready:
            self._sync_tool_selection()
            self._export_tools.setEnabled(bool(count))
            self.select_pages_button.setEnabled(bool(count) and len(self.ws.target_indices()) < count)
        self.extract_action.setEnabled(bool(count) and not read_only and not copy_reason)
        self.split_action.setEnabled(bool(count) and not read_only and not copy_reason)
        self.named_split_action.setEnabled(not count or self.split_action.isEnabled())
        can_split_page = selected and not read_only and not copy_reason
        self.split_page_action.setEnabled(can_split_page)
        self.page_crop_action.setEnabled(can_edit_content)
        self.page_size_action.setEnabled(can_edit_content)
        self.seam_stamp_action.setEnabled(self.page_size_action.isEnabled())
        self.deskew_action.setEnabled(self.page_size_action.isEnabled())
        self.whiten_action.setEnabled(self.page_size_action.isEnabled() and not copy_reason)
        self.color_cleanup_action.setEnabled(bool(count) and not copy_reason and
            (not self.store.operation_reason(self.ws.pages, 'annotate') or self.page_size_action.isEnabled()))
        if self._arrange_ready:
            self.arrange_size_button.setEnabled(self.page_size_action.isEnabled())
        if self._arrange_ready:
            self.arrange_split_button.setEnabled(can_split_page)
            self.file_order_button.setVisible(bool(count) and any(
                page.source_id != self.ws.pages[0].source_id for page in self.ws.pages))
            self.file_order_button.setEnabled(not read_only)

        self.convert_action.setEnabled(bool(count) and not copy_reason)
        self.split_tool_button.setEnabled(bool(count) and not read_only and not copy_reason)
        self._set_pages_visible(self.act_pages.isChecked())
        self._set_tools_visible(self.act_tools.isChecked())
        if getattr(self, '_translation', None) is not None:
            self._translation.set_panel_visible(self.act_translation.isChecked())
        self.navigation_bar.setVisible(bool(count) and not self._in_arrange() and not self.immersive.borderless)
        if not self.immersive.fullscreen and not self.immersive.borderless:
            self.workbench_bar.setVisible(bool(count) or bool(self._opening_paths))
        self._fit_workbench()
        self._sync_reading_view_toolbar()
        self.reading_orb.sync()
        self.mode_buttons[1].setEnabled(bool(count) or self._in_arrange())
        for action in self.reader_tool_actions.values():
            action.setEnabled(bool(count))
        self.toggle_mode_action.setEnabled(bool(count))
        self.arrange_mode_action.setEnabled(bool(count))
        self.review_button.setEnabled(bool(count))
        for key, action in getattr(self, '_shortcut_actions', {}).items():
            if key.startswith(('review.', 'annotation.', 'tools.')):
                action.setEnabled(bool(count) and not self._saving and not getattr(self, '_task_dialog', None))
            elif key == 'pages.extract_selected':
                action.setEnabled(self.extract_action.isEnabled())
        if hasattr(self, 'outline_panel'):
            self.outline_panel.sync_actions()
        self._update_export_controls()
        name = os.path.basename(self.ws.path) if self.ws.path else (tr('未命名文档') if count or self.ws.dirty else
            os.path.basename(self._opening_paths[0]) if self._opening_paths else tr('尚未打开文档'))
        self.document_name.setText(name)
        self.document_name.setToolTip(self.ws.path or tr('保存时选择新文件位置'))
        destination = ''
        if save_reason:
            state = tr('只读')
        elif self._opening_paths and not count:
            state = tr('正在打开…')
        elif ofd_copy:
            state = tr('OFD 工作副本 · 原件保留')
        elif count and self.ws.dirty:
            from app.savesettings import default_save_mode
            _, copy_only = self._save_constraints(self.ws)
            target = self.ws.last_saved_path
            if copy_only or not target and default_save_mode(self._window_settings) == 'copy':
                state = tr('未保存 · 保存为新文件')
            elif target:
                destination = target
                state = tr('保存到 {p0}', p0=os.path.basename(target))
            else:
                candidates = [self.ws.path] if self.ws.path else self._overwrite_candidates(self.ws)
                if len(candidates) == 1:
                    destination = candidates[0]
                    state = tr('覆盖源文件') + ' · ' + os.path.basename(destination)
                else:
                    state = tr('请选择要覆盖的源文件') if candidates else tr('保存时选择新文件位置')
            self.document_name.setToolTip(destination or state)
        else:
            state = tr('已保存') if self.ws.path else tr('本机处理')
        is_ofd = bool(self.ws.path and self.ws.path.lower().endswith('.ofd'))
        self.save_action.setText(tr('另存为 PDF') if is_ofd else tr('保存'))
        if self.save_state is not None:
            self.save_state.setFullText(state)
            self.save_state.setVisible(bool(count and (self.ws.dirty or save_reason or ofd_copy)))
            self.save_state.setToolTip(tr('当前显示为转换后的 PDF，不提供 OFD 原件签名验证。') if ofd_copy
                                       else save_reason or self.save_state.fullText() +
                                       (('\n' + destination) if destination else ''))
            if self.save_state.isHidden():
                self.save_state.setToolTip('')
        if self.immersive.borderless:
            self.immersive.sync()

    def _sync_page_navigation(self):
        count = len(self.ws.pages)
        current = self.ws.preview_index()
        first = last = current
        if current is not None and self.preview_view.spread and current < len(self.preview_view.page_rects):
            pages = self.preview_view.pages_in_spread(current)
            first, last = pages.start, pages.stop - 1
        self.page_number.blockSignals(True)
        self.page_number.setRange(1 if count else 0, count)
        self.page_number.setValue(first + 1 if first is not None else 0)
        self.page_number.blockSignals(False)
        self.page_number.setEnabled(bool(count))
        paired = first is not None and last != first
        total_text = f'–{last + 1} / {count}' if paired else f'/ {count}'
        if self.page_total.text() != total_text:
            previous_width = self.page_total.sizeHint().width()
            self.page_total.setText(total_text)
            if self.page_total.sizeHint().width() != previous_width:
                self._fit_workbench()
        self.previous_page.setEnabled(first is not None and first > 0)
        self.next_page.setEnabled(last is not None and last < count - 1)
        self.first_page.setEnabled(first is not None and first > 0)
        self.last_page.setEnabled(last is not None and last < count - 1)
        for button, name in (
            (self.previous_page, tr('上一组页面') if self.preview_view.spread else tr('上一页')),
            (self.next_page, tr('下一组页面') if self.preview_view.spread else tr('下一页')),
        ):
            button.setAccessibleName(name)
            key = 'reader.previous' if button is self.previous_page else 'reader.next'
            binding = self.shortcut_manager.label(key)
            button.setToolTip(f'{name} ({binding})' if binding else name)
        self.page_number.setToolTip(tr('输入任意页码，按 Enter 跳转到所在页面组') if self.preview_view.spread
                                    else tr('输入页码，按 Enter 跳转'))
        if hasattr(self, 'outline_panel'):
            self.outline_panel.sync_position()
        if getattr(self, '_translation', None) is not None:
            self._translation.sync_page()

    def go_to_page(self, number: int, *, reveal=True) -> None:
        if not 1 <= number <= len(self.ws.pages):
            return
        self.ws.select_index(number - 1)
        self._sync_selection()
        self.left_view.scrollTo(self.model.index(number - 1))
        navigating = self._scroll_navigation
        self._scroll_navigation = navigating or not reveal
        try:
            self._update_preview()
        finally:
            self._scroll_navigation = navigating
        if reveal:
            self.preview_view.jump_to_page(number - 1)
        view = self.preview_view
        self._scroll_y = view.mapToScene(view.viewport().rect()).boundingRect().top()

    def step_page(self, delta: int) -> None:
        current = self.ws.preview_index()
        if current is not None:
            target = current + delta
            if self.preview_view.spread and not self._in_arrange():
                pages = self.preview_view.pages_in_spread(current)
                target = pages.stop if delta > 0 else pages.start - 1
                if 0 <= target < len(self.ws.pages):
                    target = self.preview_view.pages_in_spread(target).start
            self.go_to_page(target + 1)

    def _set_reading_layout(self, mode: str) -> None:
        if mode not in self.reading_layout_actions:
            return
        self._reading_layout = mode
        if mode in ('spread', 'four'):
            self._zoom_mode = 'page'
            self.reading_zoom_actions['page'].setChecked(True)
        action = self.reading_layout_actions[mode]
        action.setChecked(True)
        if self.ws.pages:
            self.stack.setCurrentIndex(0)
        self._update_preview(lightweight=True)
        if mode in ('spread', 'four'):
            self._apply_view_zoom()
        self._sync_reading_view_toolbar()
        self.reading_orb.sync()

    def open_search(self) -> None:
        if self.immersive.borderless:
            self.immersive.borderless_action.setChecked(False)
        self.search_bar.open_search()

    def _change_extract_name(self) -> None:
        from app.savesettings import EXTRACT_NAME_KEY, extract_text, save_preferences
        preset = self.extract_name_combo.currentData()
        editor = self.extract_name_editor
        changes = {EXTRACT_NAME_KEY: preset}
        if editor.value() != extract_text(self._window_settings, editor.key):
            changes[editor.key] = editor.value()
        saved = save_preferences(self._window_settings, changes)
        self._sync_extract_name()
        if saved:
            self.statusBar().showMessage(tr('设置已保存并应用。'), 3000)
        else:
            self.statusBar().showMessage(tr('无法保存设置，请检查当前用户的写入权限。'), 6000)

    def _commit_extract_text(self):
        from app.savesettings import extract_text, save_preferences
        editor = self.extract_name_editor
        if editor.value() == extract_text(self._window_settings, editor.key):
            return
        if not save_preferences(self._window_settings, {editor.key: editor.value()}):
            self._sync_extract_name()
            self.statusBar().showMessage(tr('无法保存设置，请检查当前用户的写入权限。'), 6000)

    def _sync_extract_name(self):
        from app.savesettings import extract_name_preset
        self.extract_name_editor.load(extract_name_preset(self._window_settings), self._window_settings)
        self._update_export_controls()

    def _update_export_controls(self) -> None:
        if not self._tools_ready:
            return
        from app.savesettings import extract_name_preset
        preset = extract_name_preset(self._window_settings)
        if self.extract_name_combo.currentData() != preset:
            with QSignalBlocker(self.extract_name_combo):
                self.extract_name_combo.setCurrentIndex(self.extract_name_combo.findData(preset))
            self.extract_name_editor.load(preset, self._window_settings)
        count = len(self.ws.pages)
        copy_reason = self.store.operation_reason(self.ws.pages, 'copy')
        split_reason = copy_reason or self.store.operation_reason(self.ws.pages, 'modify')
        self.split_options.set_context(count, split_reason)
        if hasattr(self, '_split_popup_options'):
            self._split_popup_options.set_context(count, split_reason)
        self.excel_options.validate(self.convert_button, self.ws, copy_reason)
        error = split_reason if count else '请先打开 PDF'
        if not error:
            try:
                indices = self.ws.extract_indices(self.extract_range.text())
            except ValueError as exc:
                error = str(exc)
        self.extract_button.setEnabled(not error)
        self.extract_button.setToolTip(error or self.extract_button.accessibleName())
        self.extract_feedback.setWordWrap(bool(error))
        self.extract_feedback.setText(error or tr('已选 {p0} 页', p0=len(indices)))
        self.extract_feedback.setVisible(True)
        name = '' if error else self._extract_default_name(indices, preview=True)
        self.extract_name_hint.setFullText(name)
        self.extract_name_hint.setAccessibleName(name)
        self.extract_name_hint.setVisible(not error and (preset != 'extract_timestamp' or bool(self.extract_name_editor.value())))

    def _act(self, text, slot) -> QAction:
        text=text.removesuffix('…').removesuffix('...')
        action = QAction(text, self)
        action.triggered.connect(slot)
        return action

    def _main_view(self) -> QWidget:
        split = QSplitter()
        self.reader_split = split
        split.setHandleWidth(8)
        split.setChildrenCollapsible(True)
        self.left_panel = QFrame()
        self.left_panel.setObjectName("card")
        left_l = QVBoxLayout(self.left_panel)
        left_l.setContentsMargins(10, 10, 10, 10)
        cap = QLabel(tr('页面'))
        cap.setObjectName("caption")
        self.left_view = self._list_view(False)
        self.left_view.zoom_steps.connect(self._on_sidebar_zoom_steps)
        from app.immersivereading import SidebarModeBar
        self.sidebar_mode = SidebarModeBar()
        self.sidebar_stack = QStackedWidget()
        # The navigation row sets the sidebar's minimum width. Inactive pages
        # can have wider size hints than the controls on the current page.
        self.sidebar_stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.sidebar_stack.addWidget(self.left_view)
        left_l.addWidget(self.sidebar_stack)
        self.sidebar_mode.currentChanged.connect(self.show_sidebar)
        split.addWidget(self.left_panel)
        center = QFrame()
        self.reader_frame = center
        center.setObjectName("card")
        c_l = QVBoxLayout(center)
        self._reader_layout = c_l
        c_l.setContentsMargins(0, 0, 0, 0)
        c_l.setSpacing(0)
        self.banner = QLabel("", center)
        self.banner.setObjectName("hint")
        self.banner.setWordWrap(True)
        self._reader_page_controls = QWidget()
        page_bar = QHBoxLayout(self._reader_page_controls)
        page_bar.setContentsMargins(0, 0, 0, 0)
        page_bar.setSpacing(4)
        self.first_page = self._icon_btn("skip-back", tr('第一页'), lambda: self.go_to_page(1))
        page_bar.addWidget(self.first_page)
        self.previous_page = self._icon_btn("chevron-left", tr('上一页'), lambda: self.step_page(-1))
        page_bar.addWidget(self.previous_page)
        self.page_number = QSpinBox()
        self.page_number.setAccessibleName(tr('跳转到页码'))
        self.page_number.setToolTip(tr('输入页码，按 Enter 跳转'))
        self.page_number.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.page_number.setKeyboardTracking(False)
        self.page_number.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.page_number.setMinimumWidth(32)
        self.page_number.setMaximumWidth(64)
        self.page_number.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        set_theme_style(self.page_number, "padding: 1px 2px; min-height: 22px;")
        self.page_number.valueChanged.connect(self.go_to_page)
        page_bar.addWidget(self.page_number)
        self.page_total = QLabel('/ 0')
        page_bar.addWidget(self.page_total)
        self.next_page = self._icon_btn("chevron-right", tr('下一页'), lambda: self.step_page(1))
        page_bar.addWidget(self.next_page)
        self.last_page = self._icon_btn("skip-forward", tr('最后一页'), lambda: self.go_to_page(len(self.ws.pages)))
        page_bar.addWidget(self.last_page)
        page_bar.addStretch()
        self._reader_zoom_controls = QWidget()
        zoom_bar = QHBoxLayout(self._reader_zoom_controls)
        zoom_bar.setContentsMargins(0, 0, 0, 0)
        zoom_bar.setSpacing(4)
        zoom_bar.addStretch()
        self.zoom_out_button = self._icon_btn("reader-zoom-out", tr('缩小'), self.zoom_out, source_size=ICON_PX)
        zoom_bar.addWidget(self.zoom_out_button)
        self.zoom_label = _ZoomLabel()
        self.zoom_label.reset_requested.connect(lambda: self._set_zoom(1.0))
        zoom_bar.addWidget(self.zoom_label)
        self.zoom_in_button = self._icon_btn("reader-zoom-in", tr('放大'), self.zoom_in, source_size=ICON_PX)
        zoom_bar.addWidget(self.zoom_in_button)
        self.zoom_fit_button = self._icon_btn("reader-fit-width", tr('适合宽度'), self.toggle_zoom_fit, source_size=ICON_PX)
        zoom_bar.addWidget(self.zoom_fit_button)
        self.reading_layout_button = QToolButton()
        self.reading_layout_button.setObjectName("readingLayoutSwitch")
        self.reading_layout_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.reading_layout_button.setIconSize(QSize(ICON_PX, ICON_PX))
        self.reading_layout_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reading_layout_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.reading_layout_button.setAutoRaise(False)
        set_theme_style(self.reading_layout_button, "QToolButton#readingLayoutSwitch::menu-indicator { image: none; }")
        zoom_bar.addWidget(self.reading_layout_button)
        self.preview_empty = None
        self.preview_view = PreviewView()
        self.preview_view.zoom_steps.connect(self._on_zoom_steps)
        self.preview_view.page_step.connect(self.step_page)
        self.preview_view.view_changed.connect(self._detail_timer.start)
        self.preview_view.view_changed.connect(self._reading_view_changed)
        self.preview_view.viewport().installEventFilter(self._viewport_filter)
        self.preview_stack = QStackedWidget()
        self.preview_stack.addWidget(self.preview_view)
        self.preview_loading = QLabel(tr('正在打开 PDF…'))
        self.preview_loading.setObjectName("hint")
        self.preview_loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_loading.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_loading.setWordWrap(True)
        self.preview_stack.addWidget(self.preview_loading)
        self.details = QLabel("", center)
        self.details.setObjectName("hint")
        self.details.setWordWrap(True)
        self.banner.hide()
        self.navigation_bar = QFrame()
        self.navigation_bar.setObjectName("readerToolbar")
        set_theme_style(self.navigation_bar, '''
            QFrame#readerToolbar { background: transparent; border: none; }
            QFrame#readerToolbar QWidget { background: transparent; }
            QFrame#readerToolbar QToolButton { min-width: 26px; min-height: 26px; padding: 0; border-radius: 6px; }
            QFrame#readerToolbar QToolButton[pageStep="true"] { min-width: 38px; }
            QFrame#readerToolbar QLabel { font-size: 13px; }
        ''')
        navigation = QHBoxLayout(self.navigation_bar)
        navigation.setContentsMargins(0, 0, 0, 0)
        navigation.setSpacing(8)
        navigation.addWidget(self._reader_page_controls)
        self.reader_tool_group = QActionGroup(self)
        self.reader_tool_actions = {}
        for mode, label, icon in (('select', tr('选择文字'), 'mouse-pointer'), ('hand', tr('手形拖动'), 'hand')):
            action = QAction(toolbar_icon(icon, '#526B63', 16), label, self)
            action.setCheckable(True)
            action.setChecked(self._reading_tool == mode)
            action.triggered.connect(lambda checked=False, value=mode: self.set_reading_tool(value))
            self.reader_tool_group.addAction(action)
            self.reader_tool_actions[mode] = action
        navigation.addWidget(self._reader_zoom_controls)
        self.navigation_bar.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.reading_layout_menu = layout_menu = CommandMenu(tr('阅读布局与适配'), self)
        layout_menu.setAccessibleName(layout_menu.title())
        layout_menu.setToolTipsVisible(True)
        self.reading_fallback_notice = QAction(tr('阅读区较窄，当前暂用单页'), layout_menu)
        self.reading_fallback_notice.setEnabled(False)
        self.reading_fallback_notice.setVisible(False)
        layout_menu.addAction(self.reading_fallback_notice)
        layout_menu.addSection(tr('交互方式'))
        layout_menu.addActions(list(self.reader_tool_actions.values()))
        layout_menu.addSection(tr('页面布局'))
        self.reading_layout_group = QActionGroup(self)
        self.reading_layout_actions = {}
        for mode, label, icon in (('single', tr('单页连续'), 'page-single'),
                                  ('spread', tr('双页对开'), 'page-spread'),
                                  ('four', tr('四页预览（2×2）'), 'layout-grid')):
            action = self._act(label, lambda checked=False, m=mode: self._set_reading_layout(m))
            action.setIcon(toolbar_icon(icon, '#526B63', 18))
            action.setCheckable(True)
            action.setChecked(mode == self._reading_layout)
            self.reading_layout_group.addAction(action)
            self.reading_layout_actions[mode] = action
            self.addAction(action)
            layout_menu.addAction(action)
        self.zoom_section = layout_menu.addSection(tr('页面适配与缩放'))
        self.reading_zoom_group = QActionGroup(self)
        self.reading_zoom_actions = {}
        for mode, label, icon in (('page', tr('适合页面'), 'reader-fit-page'),
                                   ('width', tr('适合宽度'), 'reader-fit-width'),
                                   ('custom', tr('手动缩放'), 'zoom-in')):
            action = self._act(label, lambda checked=False, m=mode: self._choose_reading_zoom(m))
            action.setIcon(toolbar_icon(icon, '#526B63', 18))
            action.setCheckable(True)
            action.setChecked(mode == self._zoom_mode)
            action.setToolTip(tr('使用顶部加减或 Ctrl+滚轮调整') if mode == 'custom' else label)
            self.reading_zoom_group.addAction(action)
            self.reading_zoom_actions[mode] = action
            layout_menu.addAction(action)
        orb_menu = CommandMenu(tr('阅读设置'), self)
        orb_menu.setAccessibleName(orb_menu.title())
        orb_menu.setToolTipsVisible(True)
        orb_menu.addActions(layout_menu.actions())
        layout_menu.addAction(self._act(tr('放大'), self.zoom_in))
        layout_menu.addAction(self._act(tr('缩小'), self.zoom_out))
        self.default_reading_view_action = self._act(tr('将当前视图设为默认'), self.save_default_reading_view)
        self.default_reading_view_action.setToolTip(tr('保存当前页面布局和适配方式，新打开的文档使用此设置'))
        for menu in (layout_menu, orb_menu):
            menu.addSeparator()
            menu.addAction(self.default_reading_view_action)
        self.reading_colors_action = self._act(tr('阅读配色'), self.configure_reading_colors)
        self.restore_reading_colors_action = self._act(tr('恢复文档原色'), self.restore_reading_colors)
        self.restore_reading_colors_action.setEnabled(self._reading_colors.enabled)
        orb_menu.addSeparator()
        orb_menu.addActions([self.reading_colors_action, self.restore_reading_colors_action])
        self.preview_view.set_reading_colors(self._reading_colors)
        from app.readingsettings import ReadingSettingsOrb
        self.reading_layout_toolbar_menu = CommandMenu(tr('页面布局'), self)
        self.reading_layout_toolbar_menu.setAccessibleName(tr('页面布局'))
        self.reading_layout_toolbar_menu.setToolTipsVisible(True)
        self.reading_layout_toolbar_menu.addAction(self.reading_fallback_notice)
        self.reading_layout_toolbar_menu.addActions(list(self.reading_layout_actions.values()))
        self.reading_layout_button.setMenu(self.reading_layout_toolbar_menu)
        self.reading_layout_strip = self._make_reading_layout_strip(self._reader_zoom_controls)
        self.reading_layout_strip.hide()
        zoom_bar.addWidget(self.reading_layout_strip)
        self._sync_reading_view_toolbar()
        self.reading_orb = ReadingSettingsOrb(self, orb_menu)
        self.page_number.setFixedHeight(28)
        for button in self.navigation_bar.findChildren(QToolButton):
            if button in (self.previous_page, self.next_page):
                button.setProperty('pageStep', True)
                button.setFixedSize(40, 28)
            else:
                button.setFixedSize(28, 28)
        focus_order = (self.previous_page, self.page_number, self.next_page, self.zoom_out_button,
                       self.zoom_in_button, self.zoom_fit_button, self.reading_layout_button)
        for before, after in zip(focus_order, focus_order[1:]):
            QWidget.setTabOrder(before, after)
        from app.searchui import SearchBar
        self.search_bar = SearchBar(self)
        from app.textselection import TextSelection
        self.text_selection = TextSelection(self)
        from app.readerinteraction import ReaderInteraction
        self.reader_interaction = ReaderInteraction(self)
        from app.regioncapture import RegionCapture
        self.region_capture = RegionCapture(self)
        c_l.addWidget(self.preview_stack, 1)
        self.details.hide()
        split.addWidget(center)
        self.tools_panel = QWidget()
        self.tools_panel.setMinimumWidth(280)
        self.tools_panel.setMaximumWidth(320)
        QVBoxLayout(self.tools_panel).setContentsMargins(0, 0, 0, 0)
        split.addWidget(self.tools_panel)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 4)
        split.setStretchFactor(2, 0)
        split.setSizes([170, 760, 280])
        wrap = QWidget()
        lay = QVBoxLayout(wrap)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(split)
        return wrap

    def _arrange_view(self) -> QWidget:
        wrap = QWidget()
        lay = QVBoxLayout(wrap)
        lay.setContentsMargins(12, 10, 12, 12)
        bar = QHBoxLayout()
        bar.setSpacing(4)
        for icon, label, slot in (
            ("page-rotate-left", tr('左转'), lambda: self.rotate(-90)),
            ("page-rotate-right", tr('右转'), lambda: self.rotate(90)),
            ("delete-page", tr('删除页面'), self.delete_pages),
        ):
            button = self._btn(label, slot, icon=icon, danger=icon == "delete-page")
            self._selection_buttons.append(button)
            if icon == "delete-page":
                self._delete_buttons.append(button)
                self.arrange_delete = button
            bar.addWidget(button)
        self.insert_button = self._btn(tr('插入页面…'), self.insert_files, icon="insert-page")
        self.insert_button.setToolTip(tr('插入 PDF 页面（已选页面后或末尾）'))
        bar.addWidget(self.insert_button)
        self.arrange_split_button = self._btn(tr('分割页面…'), self.split_selected_page, icon="split")
        self.arrange_split_button.setToolTip(tr('按分割线或网格切分所选页面，可逐页调整'))
        bar.addWidget(self.arrange_split_button)
        self.arrange_crop_button = QToolButton()
        self.arrange_crop_button.setDefaultAction(self.page_crop_action)
        self.arrange_crop_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        bar.addWidget(self.arrange_crop_button)
        self.arrange_size_button = QToolButton()
        self.arrange_size_button.setDefaultAction(self.page_size_action)
        self.arrange_size_button.setText(tr('页面大小'))
        self.arrange_size_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.arrange_size_button.setToolTip(self.page_size_action.text())
        bar.addWidget(self.arrange_size_button)
        bar.addWidget(self._btn(tr('全选'), self.select_all_pages, icon="select-all"))
        selected_export = self._btn(tr('提取所选页…'), self.extract_selected, icon="extract-pages")
        self._selection_buttons.append(selected_export)
        bar.addWidget(selected_export)
        self._arrange_commands = [bar.itemAt(i).widget() for i in range(bar.count())]
        self.arrange_more = QToolButton()
        self.arrange_more.setIcon(toolbar_icon('more-horizontal'))
        set_theme_style(self.arrange_more, 'QToolButton::menu-indicator { image: none; }')
        self.arrange_more.setAccessibleName(tr('更多操作'))
        self.arrange_more.setToolTip(tr('更多操作'))
        self.arrange_more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.arrange_more.setFixedSize(36, 32)
        self.arrange_more.setMenu(QMenu(self.arrange_more))
        self.arrange_more.menu().aboutToShow.connect(self._populate_arrange_menu)
        bar.addWidget(self.arrange_more)
        self.arrange_sel = ElidedTitleLabel()
        self.arrange_sel.setObjectName("hint")
        bar.addStretch()
        bar.addWidget(self._icon_btn("zoom-out", tr('缩小'), self.arrange_zoom_out))
        bar.addWidget(self.arrange_zoom_label)
        self.arrange_zoom_label.show()
        bar.addWidget(self._icon_btn("zoom-in", tr('放大'), self.arrange_zoom_in))
        bar.addWidget(self._icon_btn("fit-width", tr('适合窗口'), self.arrange_zoom_fit))
        self._arrange_zoom_controls = [bar.itemAt(i).widget() for i in range(bar.count() - 4, bar.count())]
        hint = QLabel(tr('拖动排序，双击阅读。按住 Alt 悬停可放大，或右键选择放大预览。Ctrl 加选，Shift 连选；Ctrl + 滚轮缩放。'))
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        card = QFrame()
        card.setObjectName("card")
        c_l = QVBoxLayout(card)
        self.arrange_view.zoom_steps.connect(self._on_arrange_zoom_steps)
        self.arrange_view.doubleClicked.connect(self.read_arranged_page)
        from app.arrangepreview import ArrangePreview
        self.arrange_preview = ArrangePreview(self, self.arrange_view)
        c_l.addWidget(self.arrange_view)
        self.arrange_view.show()
        lay.addLayout(bar)
        status = QHBoxLayout()
        self.file_order_button = self._btn(tr('按文件排序'), self.order_by_file, icon='layout-grid')
        status.addWidget(self.file_order_button)
        status.addWidget(self.arrange_sel, 1)
        status.addWidget(hint, 3)
        lay.addLayout(status)
        lay.addWidget(card, 1)
        return wrap

    def _fit_arrange_commands(self):
        remaining = self.width() - 30 - sum(
            max(w.minimumWidth(), w.sizeHint().width()) + 4 for w in self._arrange_zoom_controls)
        commands = self._arrange_commands
        widths = {b: b.sizeHint().width() + 4 for b in commands}
        overflow = remaining < sum(widths.values())
        if self.arrange_more.isHidden() == overflow:
            self.arrange_more.setVisible(overflow)
        if overflow:
            remaining -= self.arrange_more.width() + 4
        # Keep the deletion count visible even with large fonts or long translations.
        for button in sorted(commands, key=lambda b: b is not self.arrange_delete):
            fits = widths[button] <= remaining
            if button.isHidden() == fits:
                button.setVisible(fits)
            if fits:
                remaining -= widths[button]

    def _populate_arrange_menu(self):
        menu = self.arrange_more.menu()
        menu.clear()
        for button in self._arrange_commands:
            if button.isHidden():
                action = menu.addAction(button.icon(), button.text())
                action.setEnabled(button.isEnabled())
                action.triggered.connect(button.click)

    def read_arranged_page(self, index: QModelIndex) -> None:
        if not index.isValid() or not 0 <= index.row() < len(self.ws.pages):
            return
        self.ws.select_index(index.row())
        self.stack.setCurrentIndex(0)
        self._update_preview()
        self.preview_view.jump_to_page(index.row())
        self.preview_view.setFocus()

    def open_pdf_compare(self):
        from app.pdfcontentcompareui import PdfContentCompareDialog
        dialog = PdfContentCompareDialog(self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _tools(self) -> QWidget:
        from PyQt6.QtWidgets import QFormLayout
        from app.extractnameui import ExtractNameEditor
        from app.exportdialogs import ExcelExportOptions
        from app.pagetoolsui import ElidedButton, ElidedComboBox
        from app.savesettings import extract_name_preset, extract_preset_labels

        box = QFrame()
        box.setObjectName("exportSidebar")
        box.setMinimumWidth(280)
        box.setMaximumWidth(320)
        lay = QVBoxLayout(box)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        self.tool_selection = self._caption(tr('选择页面后可旋转或删除'))
        self.tool_selection.setWordWrap(True)
        selection = QHBoxLayout()
        selection.addWidget(self.tool_selection, 1)
        self.select_pages_button = self._btn(tr('全选'), self.select_all_pages)
        self.select_pages_button.setObjectName("selectPages")
        selection.addWidget(self.select_pages_button)
        lay.addLayout(selection)
        page = QHBoxLayout()
        page.setSpacing(8)
        for icon, label, slot in (
            ("page-rotate-left", tr('左转'), lambda: self.rotate(-90)),
            ("page-rotate-right", tr('右转'), lambda: self.rotate(90)),
            ("delete-page", tr('删除'), self.delete_pages),
        ):
            button = self._btn(label, slot, icon=icon, danger=icon == "delete-page")
            button.setProperty("pageAction", True)
            self._selection_buttons.append(button)
            if icon == "delete-page":
                self._delete_buttons.append(button)
            page.addWidget(button)
        lay.addLayout(page)
        lay.addWidget(self._sep())
        lay.addWidget(self._caption(tr('快捷工具')))
        self._export_tools = _ExportTools()
        self._export_tools.setAccessibleName(tr('快捷工具面板'))
        lay.addWidget(self._export_tools, 1)

        def section(title):
            content = QWidget()
            content.setProperty("exportPage", True)
            inner = QVBoxLayout(content)
            inner.setContentsMargins(20, 0, 4, 14)
            inner.setSpacing(10)
            # The outer list owns spare space; forms need their full wrapped height.
            self._export_tools.addItem(content, title)
            return inner

        extract = section(tr('提取页面'))
        hint = QLabel(tr('留空使用所选页面，或输入页码范围。'))
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        extract.addWidget(hint)
        self.extract_range = QLineEdit()
        self.extract_range.setPlaceholderText(tr('例如 1-3,5'))
        self.extract_range.setAccessibleName(tr('提取页码范围'))
        hint.setBuddy(self.extract_range)
        extract.addWidget(self.extract_range)
        name_label = QLabel(tr('命名格式'))
        name_label.setObjectName('hint')
        extract.addWidget(name_label)
        self.extract_name_combo = ElidedComboBox()
        set_theme_style(self.extract_name_combo, 'QComboBox { min-height: 28px; border-radius: 7px; }')
        self.extract_name_combo.setAccessibleName(tr('提取后的默认文件名'))
        name_label.setBuddy(self.extract_name_combo)
        for preset, label in extract_preset_labels():
            self.extract_name_combo.addItem(label, preset)
        self.extract_name_combo.currentIndexChanged.connect(self._change_extract_name)
        extract.addWidget(self.extract_name_combo)
        self.extract_name_editor = editor = ExtractNameEditor(compact=True)
        editor.label.setObjectName('hint')
        extract.addWidget(editor.label)
        extract.addWidget(editor)
        editor.load(extract_name_preset(self._window_settings), self._window_settings)
        editor.changed.connect(self._update_export_controls)
        editor.committed.connect(self._commit_extract_text)
        summary = QFormLayout()
        summary.setContentsMargins(0, 0, 0, 0)
        summary.setVerticalSpacing(4)
        summary.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        summary.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.extract_feedback = QLabel("")
        self.extract_feedback.setObjectName("exportFeedback")
        self.extract_name_hint = ElidedTitleLabel()
        self.extract_name_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.extract_name_hint.setObjectName("exportFeedback")
        self.extract_name_hint.setMinimumWidth(112)
        self.extract_name_hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        summary.addRow(self.extract_feedback, self.extract_name_hint)
        extract.addLayout(summary)
        self.extract_button = self._btn(tr('提取到新 PDF…'), self.extract, primary=True, button_type=ElidedButton)
        extract.addWidget(self.extract_button)
        split = section(tr('拆分文件'))
        from app.filesplitui import SplitOptions
        self.split_options = SplitOptions(self._btn(tr('拆分到文件夹…'), self.split, primary=True), self)
        split.addWidget(self.split_options)
        for name in ('each', 'every', 'count', 'range_mode', 'mode_group', 'range', 'feedback', 'button'):
            setattr(self, 'split_' + name, getattr(self.split_options, name))
        self.word_tool_button = self._export_tools.addShortcut(tr('PDF 转 Word'), self.pdf_word_action)
        convert = section(tr('PDF 转 Excel'))
        self.excel_options = ExcelExportOptions()
        convert.addWidget(self.excel_options)
        for name in ('content', 'all', 'selected', 'range_mode', 'range', 'feedback'):
            setattr(self, 'convert_' + name, getattr(self.excel_options, name))
        self.convert_button = self._btn(tr('转换为 Excel…'), self.convert_to_excel, primary=True)
        convert.addWidget(self.convert_button)
        compress = section(tr('压缩 PDF'))
        hint = QLabel(tr('选择画质或设置 MB 上限，自动预览后另存副本。'))
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        compress.addWidget(hint)
        self.compress_button = self._btn(tr('压缩并预览…'), self.compress_pdf, primary=True)
        compress.addWidget(self.compress_button)
        images = section(tr('图片转 PDF'))
        hint = QLabel(tr('按列表顺序生成页面，多帧 TIFF 按帧展开。'))
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        images.addWidget(hint)
        images.addWidget(self._btn(tr('选择与排列图片…'), self.images_to_pdf, primary=True))
        export_images = section(tr('PDF 转图片'))
        hint = QLabel(tr('当前页、所选页或页码范围；PNG / JPEG，150 / 300 DPI。'))
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        export_images.addWidget(hint)
        self.image_export_button = self._btn(tr('选择范围并导出…'), self.pdf_to_images, primary=True)
        export_images.addWidget(self.image_export_button)
        security = section(tr('安全与副本'))
        self.encrypt_button = self._btn(tr('加密另存…'), self.encrypt_copy)
        self.decrypt_button = self._btn(tr('解密另存…'), self.decrypt_copy)
        self.editable_button = self._btn(tr('制作可编辑副本…'), self.editable_copy)
        security.addWidget(self.encrypt_button)
        security.addWidget(self.decrypt_button)
        security.addWidget(self.editable_button)
        hint = QLabel(tr('解密后另存为无需密码的副本，原加密文件保留；解除权限限制需要管理密码。'))
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        security.addWidget(hint)
        hint = QLabel(tr('签名原件只读。可编辑副本保留签名外观，原数字签名效力不会保留。'))
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        security.addWidget(hint)
        self.extract_range.textChanged.connect(self._update_export_controls)
        self.excel_options.changed.connect(self._update_export_controls)
        return box

    def extract_selected(self) -> None:
        self._extract_pages("")

    def extract_and_delete_selected(self) -> None:
        self._extract_pages("", delete_after=True)

    def extract(self) -> None:
        self._ensure_tools()
        self._extract_pages(self.extract_range.text())

    def _list_view(self, arrange: bool) -> QListView:
        view = PageListView(arrange)
        view._host = self
        view.setModel(self.model)
        view.clicked.connect(self._on_click)
        view.selectionModel().currentChanged.connect(self._on_current_changed)
        view.selectionModel().selectionChanged.connect(self._on_selection_changed)
        view.selectionModel().selectionChanged.connect(view.selection_paste_changed)
        if not arrange:
            view.viewport().installEventFilter(self._viewport_filter)
        return view

    def _caption(self, text: str) -> QLabel:
        cap = QLabel(text)
        cap.setObjectName("caption")
        return cap

    def _icon_color(self, primary: bool, danger: bool) -> str:
        if primary:
            return "#FFFFFF"
        if danger:
            return "#B91C1C"
        return "#0F766E"

    def _icon_btn(
        self,
        icon: str,
        label: str,
        slot,
        primary: bool = False,
        danger: bool = False,
        *,
        source_size: int = 20,
        sidebar: bool = False,
    ) -> QToolButton:
        tip = label
        btn = QToolButton()
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        size, icon_size = (32, 18) if sidebar else (ICON_BTN, ICON_PX)
        btn.setFixedSize(size, size)
        btn.setIconSize(QSize(icon_size, icon_size))
        btn.setIcon(toolbar_icon(icon, self._icon_color(primary, danger), icon_size if sidebar else source_size))
        if sidebar:
            btn.setProperty('sidebarAction', True)
        btn.setToolTip(tip)
        btn.setStatusTip(tip)
        btn.setAccessibleName(label)
        btn.setAutoRaise(False)
        if primary:
            btn.setProperty("primary", True)
        if danger:
            btn.setProperty("danger", True)
        btn.clicked.connect(slot)
        from app.shortcuts import link_main_button_hint
        link_main_button_hint(self, btn, label)
        return btn

    def _btn(
        self,
        text: str,
        slot,
        primary: bool = False,
        danger: bool = False,
        icon: str | None = None,
        button_type=QPushButton,
    ) -> QPushButton:
        text=text.removesuffix('…').removesuffix('...')
        btn = button_type(text)
        btn.setAccessibleName(text)
        btn.setToolTip(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if primary:
            btn.setProperty("primary", True)
        if danger:
            btn.setProperty("danger", True)
        if icon:
            btn.setIcon(toolbar_icon(icon, self._icon_color(primary, danger)))
            btn.setIconSize(QSize(18, 18))
        btn.clicked.connect(slot)
        from app.shortcuts import link_main_button_hint
        link_main_button_hint(self, btn, text)
        return btn

    def _action_btn(self, action: QAction) -> QToolButton:
        btn = QToolButton()
        btn.setDefaultAction(action)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        btn.setFixedSize(ICON_BTN, ICON_BTN)
        btn.setIconSize(QSize(ICON_PX, ICON_PX))
        btn.setAutoRaise(False)
        btn.setAccessibleName(action.text())
        return btn

    def _sep(self) -> QFrame:
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        set_theme_style(line, "color: #E2EEEC;")
        return line

    def _shortcuts(self) -> None:
        from app.shortcuts import install_main_shortcuts
        install_main_shortcuts(self)

    def _sync_shortcut_hints(self):
        mode_keys = self.shortcut_manager.label('reader.mode', all_keys=True)
        fit_keys = self.shortcut_manager.label('view.fit', all_keys=True)
        self.mode_section.setText(tr('工作模式 · {key} 切换', key=mode_keys) if mode_keys else tr('工作模式'))
        self.zoom_section.setText(tr('页面适配与缩放 · {key} 适配当前视图', key=fit_keys)
                                  if fit_keys else tr('页面适配与缩放'))
        self.reader_interaction.reset()
        self._sync_page_navigation()
        self._sync_reading_view_toolbar()
        self.reading_orb.sync()
        self.text_selection.sync_shortcut_hint()
        self.search_bar.sync_shortcut_hints()
        self.immersive.sync_shortcut_hints()
        self.tab_bar.new_tab_button.setToolTip(self.shortcut_manager.hint('file.open', tr('打开新 PDF 标签页')))

    def focus_page_number(self) -> None:
        if self.ws.pages:
            self.stack.setCurrentIndex(0)
            self.page_number.setFocus()
            self.page_number.selectAll()

    def refresh(self, *_args) -> None:
        if getattr(self, "_refreshing", False):
            return
        self.reader_interaction.reset()
        self._refreshing = True
        self._syncing = True
        try:
            self._sync_controls()
            self._sync_tab_bar()
            self.model.reload()
            self._fit_thumbs()
            self._sync_selection()
            self._update_preview(lightweight=True)
            if hasattr(self, "outline_panel") and self.sidebar_mode.currentIndex() == 1:
                self.outline_panel.refresh()
            if hasattr(self, 'attachments_panel') and self.sidebar_mode.currentIndex() == 2:
                self.attachments_panel.refresh()
            if hasattr(self, 'annotations_panel') and self.sidebar_mode.currentIndex() == 3:
                self.annotations_panel.refresh()
            name = os.path.basename(self.ws.path) if self.ws.path else (
                os.path.basename(self._opening_paths[0]) if self._opening_paths and not self.ws.pages else tr('未命名'))
            star = " *" if self.ws.dirty else ""
            self.setWindowTitle(f"{name}{star}")
            self.statusBar().showMessage(self._status_line())
        finally:
            self._syncing = False
            self._refreshing = False

    def _status_line(self) -> str:
        if self._opening_paths and not self.ws.pages:
            return tr('正在打开 · {p0}', p0=f'{os.path.basename(self._opening_paths[0])}')
        n = len(self.ws.pages)
        sel = len(self.ws.target_indices())
        if not n and not self.ws.dirty:
            return ''
        parts = [tr('{p0} 页', p0=f'{n}')]
        if sel:
            parts.append(tr('已选 {p0} 页', p0=f'{sel}'))
        if self._in_arrange() and n > 1 and sel == n:
            parts.append(tr('至少保留 1 页才能保存。'))
        if self.ws.dirty:
            parts.append(tr('未保存'))
        if self.ws.last_error:
            parts.append(self.ws.last_error)
        return " · ".join(parts)

    def _sync_tool_selection(self):
        self.tool_selection.setText(self._controls_read_only_reason or self._selection_caption()
                                    or tr('选择页面后可旋转或删除'))

    def _selection_caption(self, *, show_pages=False) -> str:
        n = len(self.ws.pages)
        indices = self.ws.target_indices()
        sel = len(indices)
        if n == 0 or sel == 0:
            return ""
        if sel == n:
            return tr('已选全部 {p0} 页', p0=f'{n}')
        if sel == 1:
            row = indices[0]
            return tr('已选第 {p0} 页', p0=f'{row + 1}')
        return tr('已选 {p0} 页', p0=sel) + (' · ' + page_intervals(indices) if show_pages else '')

    def _sync_page_actions(self, enabled):
        selected = len(self.ws.selected)
        can_remove = enabled and selected < len(self.ws.pages)
        self.delete_action.setEnabled(can_remove)
        for button in self._selection_buttons:
            button.setEnabled(can_remove if button in self._delete_buttons else enabled)
        if self._arrange_ready:
            label = tr('删除 {p0} 页', p0=selected) if selected else tr('删除页面')
            self.arrange_delete.setText(label)
            self.arrange_delete.setAccessibleName(label)
            self.arrange_sel.setFullText(self._selection_caption(show_pages=True))
            self._fit_arrange_commands()
        for button in self._delete_buttons:
            button.setToolTip(tr('至少保留 1 页才能保存。') if enabled and not can_remove else
                              tr('删除 {p0} 页', p0=selected) if selected else tr('删除所选页'))

    def _sync_selection(self, *, reading_only=False, origin=None) -> None:
        n = len(self.ws.pages)
        selection = QItemSelection()
        if self.ws.select_all and n:
            selection.select(self.model.index(0), self.model.index(n - 1))
        else:
            rows = sorted(i for i in self.ws.selected if 0 <= i < n)
            for position, row in enumerate(rows):
                if position == 0 or row != rows[position - 1] + 1:
                    start = row
                if position == len(rows) - 1 or rows[position + 1] != row + 1:
                    selection.select(self.model.index(start), self.model.index(row))
        syncing = self._syncing
        self._syncing = True
        try:
            # 只阻止应用回调递归；视图仍需 selectionChanged 通知来重绘选中样式。
            for view in ((self.left_view,) if reading_only else (self.left_view, self.arrange_view)):
                sm = view.selectionModel()
                if sm is origin:
                    continue
                sm.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)
                current = self.ws.selected_index
                if selection and current is not None and 0 <= current < n:
                    sm.setCurrentIndex(
                        self.model.index(current),
                        QItemSelectionModel.SelectionFlag.NoUpdate,
                    )
        finally:
            self._syncing = syncing

    def _on_selection_changed(self, _selected: QItemSelection, _deselected: QItemSelection) -> None:
        if self._syncing:
            return
        sm = self.sender()
        if not isinstance(sm, QItemSelectionModel):
            return
        rows = [idx.row() for idx in sm.selectedIndexes() if idx.isValid()]
        cur = sm.currentIndex()
        current = cur.row() if cur.isValid() else None
        self.ws.set_selection(rows, current)
        if sm is self.left_view.selectionModel() and current is not None:
            self.ws.last_preview_index = current
        self._sync_selection(origin=sm)
        self._update_preview()

    def _on_click(self, index: QModelIndex) -> None:
        if self._syncing or not index.isValid():
            return
        if self.sender() is self.left_view:
            self.ws.last_preview_index = index.row()
            self._update_preview()
            return
        mods = QGuiApplication.keyboardModifiers()
        if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            self._update_preview()
            return
        if self.ws.selected != {index.row()} or self.ws.selected_index != index.row():
            self.ws.select_index(index.row())
            self._sync_selection()
        self._update_preview()

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if self._syncing or not current.isValid():
            return
        if self.sender() is self.left_view.selectionModel():
            self.ws.last_preview_index = current.row()
            if current.row() in self.ws.selected:
                self.ws.selected_index = current.row()
            self._update_preview()
            return
        mods = QGuiApplication.keyboardModifiers()
        if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            if current.row() in self.ws.selected:
                self.ws.selected_index = current.row()
                self.ws.last_preview_index = current.row()
                self._update_preview()
            return
        sm = self.sender()
        if isinstance(sm, QItemSelectionModel) and len(sm.selectedIndexes()) != 1:
            if current.row() in self.ws.selected:
                self.ws.selected_index = current.row()
                self.ws.last_preview_index = current.row()
                self._update_preview()
            return
        if (
            not self.ws.select_all
            and self.ws.selected_index == current.row()
            and self.ws.selected == {current.row()}
        ):
            return
        self.ws.select_index(current.row())
        self._sync_selection()
        self._update_preview()

    def _select_all_in_focus(self) -> None:
        panel = getattr(self, 'outline_panel', None)
        if panel is not None and panel.tree.hasFocus():
            panel.select_all()
        else:
            self.select_all_pages()

    def select_all_pages(self) -> None:
        # 输入框里的 Ctrl+A 由 QLineEdit 自己经 ShortcutOverride 吃掉，不会走到这里；
        # 而工具栏按钮和菜单项不抢焦点，照着焦点判断反而会把「全选」变成选中框里的文字。
        self.ws.select_every_page()
        self._sync_selection()
        self._update_preview()
        if self._in_arrange() and self.arrange_preview is not None:
            self.arrange_preview.selection_bar.show_for_selection()

    def _handle_viewport_event(self, obj, kind) -> bool:
        view = getattr(self, 'preview_view', None)
        if view is not None and obj is view.viewport():
            if kind == _EV_PAINT:
                self._show_cached_visible_pages()
                if self._preview_image is not None and not self._readable_paint_pending:
                    index = self.ws.preview_index()
                    if index is not None and self.ws.pages[index].source_id not in self._readable_sources:
                        key = self.ws.pages[index].render_key
                        self._readable_paint_pending = True
                        QTimer.singleShot(0, lambda k=key: self._first_readable_painted(k))
                return False
            if kind == _EV_RESIZE and not getattr(self, '_applying_zoom', False):
                self._zoom_animation.stop()
                pending = getattr(self, '_pending_anchor_pin', None)
                if pending is not None:
                    scene_anchor, viewport_anchor, factor, generation, deadline = pending
                    if time.monotonic() > deadline:
                        self._pending_anchor_pin = None
                    elif (view.layout_generation == generation
                            and abs(view.transform().m11() - factor) <= 0.0001):
                        self._pending_anchor_pin = None
                        QTimer.singleShot(0, lambda sa=scene_anchor, va=viewport_anchor, f=factor, g=generation:
                                          self._apply_pending_anchor_pin(sa, va, f, g))
                # 等 Qt 完成本轮滚动条布局再缩放，避免在 Resize 内改变场景后反复触发 Resize。
                # 使用 0ms 在下一拍绘制前即刻落位，消除 16ms 滞后抖动。
                if not self._view_zoom_timer.isActive():
                    self._view_zoom_timer.start()
                width = view.viewport().width()
                if abs(width - self._last_vp_w) >= 40 or self._reading_layout != 'single':
                    self._last_vp_w = width
                    if self._interactive_size_move:
                        self._deferred_resize_preview = True
                        self._preview_timer.stop()
                        self._detail_timer.stop()
                    else:
                        self._preview_timer.start()
            return False
        left_vp = getattr(self, "left_view", None)
        if left_vp is not None and obj is left_vp.viewport() and kind in (_EV_RESIZE, _EV_SHOW):
            if left_vp._resize_anchor is not None:
                # 合并同一帧内的移动并在本帧绘制前落位，避免侧栏缩略图滞后 16ms 晃动。
                if not self._thumb_timer.isActive():
                    self._thumb_timer.start(0)
            else:
                left_w = left_vp.width()
                if kind == _EV_SHOW or left_w != self._last_left_view_w:
                    self._last_left_view_w = left_w
                    if self._interactive_size_move and kind == _EV_RESIZE:
                        self._deferred_resize_thumbs = True
                    else:
                        self._thumb_timer.start(0 if kind == _EV_SHOW else 120)
        return False

    def eventFilter(self, obj, event) -> bool:
        kind = event.type()
        if kind not in _MAIN_EVENTS:
            return False
        if kind in (_EV_SHORTCUT_OVERRIDE, _EV_KEY_PRESS) and self._handle_review_paste(obj, event):
            return True
        if kind in (_EV_MOUSE_PRESS, _EV_TABLET_PRESS, _EV_TOUCH_BEGIN):
            help_button = getattr(self, 'help_button', None)
            if help_button is not None:
                help_button.set_keyboard_cue(False)
        if (kind in (_EV_SHORTCUT_OVERRIDE, _EV_KEY_PRESS)
                and event.key() == Qt.Key.Key_Escape
                and not QApplication.activePopupWidget() and not QApplication.activeModalWidget()):
            tools = getattr(self, 'annotation_tools', None)
            if (tools is not None and isinstance(obj, QWidget)
                    and (obj in (tools.view, tools.view.viewport(), tools)
                         or tools.isAncestorOf(obj) or tools.view.viewport().isAncestorOf(obj))
                    and tools.cancel_tool(event)):
                return True
        if (kind == _EV_KEY_PRESS and event.key() == Qt.Key.Key_Escape
                and hasattr(self, 'immersive') and self.immersive.borderless
                and isinstance(obj, QWidget) and (obj is self or self.isAncestorOf(obj))
                and not QApplication.activePopupWidget() and not QApplication.activeModalWidget()):
            self.immersive.borderless_action.setChecked(False)
            event.accept()
            return True
        if kind in _INPUT_EVENTS or (kind == _EV_MOUSE_MOVE and event.buttons()):
            if isinstance(obj, QWidget) and (obj is self or self.isAncestorOf(obj)):
                self.rendering.defer_background(READING_SETTLE_MS)
        return False

    def setWindowTitle(self, title: str) -> None:
        super().setWindowTitle(title)
        label = getattr(self, "title_label", None)
        if label is not None:
            if hasattr(label, "setFullText"):
                label.setFullText(title)
            else:
                label.setToolTip(title)
                self._elide_title()

    def _elide_title(self) -> None:
        label = getattr(self, "title_label", None)
        if label is None:
            return
        if hasattr(label, "setFullText"):
            label.setFullText(self.windowTitle())
        else:
            label.setText(
                label.fontMetrics().elidedText(
                    self.windowTitle(),
                    Qt.TextElideMode.ElideMiddle,
                    max(48, label.width()),
                )
            )

    def _toggle_max(self) -> None:
        if sys.platform == 'win32' and QGuiApplication.platformName() == 'windows':
            try:
                self._enable_native_frame()
                # Qt 的无边框最大化用 MoveWindow，绕过了系统过渡动画。
                ctypes.windll.user32.ShowWindow(int(self.winId()), 9 if self.isMaximized() else 3)  # SW_RESTORE / SW_MAXIMIZE
                self._sync_chrome()
                return
            except (AttributeError, OSError):
                pass
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self._sync_chrome()

    def _sync_chrome(self) -> None:
        maximized = self.isMaximized()
        self.setProperty("maximized", maximized)
        self.style().unpolish(self)
        self.style().polish(self)
        # 窗口状态一变，之前为非客户区按钮点亮的悬停底色就失效了。
        self._set_max_hover(False)
        btn = getattr(self, "btn_max", None)
        if btn is not None:
            name = "win-restore" if maximized else "win-max"
            label = tr('还原') if maximized else tr('最大化')
            btn.setIcon(toolbar_icon(name, "#134E4A", CAPTION_PX))
            btn.setToolTip(label)
            btn.setStatusTip(label)
            btn.setAccessibleName(label)

    def event(self, event) -> bool:
        if event.type() == _EV_UPDATE_REQUEST:
            timer = getattr(self, '_view_zoom_timer', None)
            if timer is not None and timer.isActive():
                timer.stop()
                self._apply_view_zoom()
            left_vp = getattr(self, 'left_view', None)
            thumb_timer = getattr(self, '_thumb_timer', None)
            if (left_vp is not None and left_vp._resize_anchor is not None
                    and thumb_timer is not None and thumb_timer.isActive()):
                thumb_timer.stop()
                self._fit_thumbs()
        return super().event(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.rendering.defer_background(READING_SETTLE_MS)
        self._enable_native_frame()
        self._sync_chrome()
        self._elide_title()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        label = getattr(self, "title_label", None)
        if label is not None and not hasattr(label, "setFullText"):
            self._elide_title()
        self._fit_workbench()
        # Windows WM_SIZE 结束前会立即同步绘制首帧；在此落位缩放，消除“旧倍率首帧 -> 新倍率二帧”双画晃动。
        timer = getattr(self, '_view_zoom_timer', None)
        if (timer is not None and timer.isActive()
                and hasattr(self, 'preview_view') and self.preview_view.isVisible()
                and not self._in_arrange()):
            timer.stop()
            self._apply_view_zoom()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and not (
                QApplication.activePopupWidget() or QApplication.activeModalWidget()):
            if self.immersive.borderless:
                self.immersive.borderless_action.setChecked(False)
                event.accept()
                return
            if self.immersive.expanded:
                self.immersive.collapse()
                self.preview_view.setFocus()
                event.accept()
                return
            if self.immersive.fullscreen:
                self.immersive.fullscreen_action.setChecked(False)
                event.accept()
                return
        super().keyPressEvent(event)

    def _enable_native_frame(self) -> None:
        if (sys.platform != "win32" or QGuiApplication.platformName() != "windows"
                or self.isFullScreen()):
            return
        try:
            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongPtrW(hwnd, -16)
            # 保留系统动画和拖拽所需的窗口样式；Qt 仍负责隐藏原生标题栏。
            frame_style = WS_CAPTION | WS_THICKFRAME
            if style & frame_style != frame_style:
                user32.SetWindowLongPtrW(hwnd, -16, style | frame_style)
                user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0037)
            ctypes.windll.dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(_FRAME_MARGINS))
        except Exception:
            pass

    def nativeEvent(self, event_type: bytes, message: int) -> tuple[bool, int]:
        if sys.platform != "win32":
            return super().nativeEvent(event_type, message)
        if event_type != b"windows_generic_MSG":
            return False, 0
        try:
            addr = int(message)
            msg_id = ctypes.c_uint.from_address(addr + _MSG_ID_OFFSET).value
            if msg_id not in _HANDLED_WIN32_MSGS:
                return False, 0
            if msg_id == WM_ERASEBKGND:
                return True, 1
            if msg_id == WM_MOUSEMOVE:
                if self._max_hover:
                    self._set_max_hover(False)
                return False, 0
            if msg_id == WM_ENTERSIZEMOVE:
                self._interactive_size_move = True
                self.rendering.defer_background(1000)
                return False, 0
            if msg_id == WM_EXITSIZEMOVE:
                self._interactive_size_move = False
                if self._deferred_resize_preview:
                    self._deferred_resize_preview = False
                    if self.ws.pages and not self._in_arrange():
                        self._preview_timer.start(0)
                if self._deferred_resize_thumbs:
                    self._deferred_resize_thumbs = False
                    self._thumb_timer.start(0)
                if self.ws.pages and not self._in_arrange() and not self._detail_timer.isActive():
                    self._detail_timer.start(30)
                return False, 0
            msg = _wintypes.MSG.from_address(addr)
            if msg_id == WM_NCCALCSIZE:
                if msg.wParam and not self.isFullScreen():
                    user32 = ctypes.windll.user32
                    if user32.IsZoomed(msg.hWnd):
                        # 原生最大化的外框可越过屏幕工作区，内容必须留在任务栏以内。
                        monitor = _MONITORINFO()
                        monitor.cbSize = ctypes.sizeof(_MONITORINFO)
                        if user32.GetMonitorInfoW(user32.MonitorFromWindow(msg.hWnd, 2), ctypes.byref(monitor)):
                            rect = _wintypes.RECT.from_address(msg.lParam)
                            work = monitor.rcWork
                            rect.left, rect.top = max(rect.left, work.left), max(rect.top, work.top)
                            rect.right, rect.bottom = min(rect.right, work.right), min(rect.bottom, work.bottom)
                            return True, 0
                    else:
                        # 拖拽左/上边缘缩放时将保留像素锚定到静止对边，消除左/上拉框时的整屏跳动。
                        params = _NCCALCSIZE_PARAMS.from_address(msg.lParam)
                        new_r, old_r = params.rgrc[0], params.rgrc[1]
                        left_moved = new_r.left != old_r.left and new_r.right == old_r.right
                        top_moved = new_r.top != old_r.top and new_r.bottom == old_r.bottom
                        if left_moved or top_moved:
                            flags = (WVR_ALIGNRIGHT if left_moved else WVR_ALIGNLEFT) | (
                                WVR_ALIGNBOTTOM if top_moved else WVR_ALIGNTOP)
                            return True, flags
                        return True, 0
                return False, 0
            # 最大化按钮交给系统做命中测试后，Qt 收不到这块区域的鼠标移动，
            # 悬停底色得按非客户区消息自己同步，否则三个按钮的反馈会不一致。
            if msg_id == WM_NCMOUSEMOVE:
                self._set_max_hover(msg.wParam == HTMAXBUTTON)
                return False, 0
            # 点击仍由自己执行：交给 DefWindowProc 会进入标题栏按钮的模态循环，
            # 也就无从确认最大化到底有没有发生。
            if msg.wParam == HTMAXBUTTON:
                if msg_id in (WM_NCLBUTTONDOWN, WM_NCLBUTTONDBLCLK):
                    QTimer.singleShot(0, self._toggle_max)
                    return True, 0
                if msg_id == WM_NCLBUTTONUP:
                    return True, 0
            if msg_id == WM_NCLBUTTONDBLCLK and msg.wParam == HTCAPTION:
                QTimer.singleShot(0, self._toggle_max)
                return True, 0
            if msg_id == WM_NCHITTEST and not self.isFullScreen():
                # WM_NCHITTEST 使用原生屏幕像素；Qt mapFromGlobal 使用逻辑像素。
                # 全程在 Win32 客户区物理像素中判断，避免 DPI 缩放把按钮判成边缘。
                lparam = msg.lParam
                point = self._ht_point
                point.x = ctypes.c_short(lparam & 0xFFFF).value
                point.y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                rect = self._ht_rect
                user32 = ctypes.windll.user32
                if user32.ScreenToClient(msg.hWnd, ctypes.byref(point)) and user32.GetClientRect(msg.hWnd, ctypes.byref(rect)):
                    dpr = self.devicePixelRatioF()
                    if not self.isMaximized():
                        hit = resize_hit_test(
                            point.x, point.y, rect.right, rect.bottom,
                            max(1, round(RESIZE_BORDER * dpr)),
                        )
                        if hit:
                            return True, hit
                    # 标题栏高度 40px 以下的客户区直接放行，免去标题栏与最大化按钮坐标换算。
                    if point.y >= round(40 * dpr):
                        return False, 0
                    if not self.isMaximized() and self._over_max_button(point.x, point.y):
                        # 命中最大化按钮：系统据此在悬停时弹出 Win11 贴靠布局，
                        # 这块区域的鼠标消息随之变成非客户区，见上方两个分支。
                        return True, HTMAXBUTTON
                    if self._over_title_drag(point.x, point.y):
                        return True, HTCAPTION
        except Exception:
            pass
        return False, 0

    def _over_title_drag(self, x: int, y: int) -> bool:
        """标题栏空白拖动区域返回 HTCAPTION，由系统 DWM 原生接管拖动与贴靠。"""
        bar = self.menuWidget()
        if bar is None or not bar.isVisible():
            return False
        if QApplication.activePopupWidget() or QApplication.activeModalWidget():
            return False
        dpr = self.devicePixelRatioF() or 1.0
        lx, ly = x / dpr, y / dpr
        geom = bar.geometry()
        if not (geom.left() <= lx < geom.right() + 1 and geom.top() <= ly < geom.bottom() + 1):
            return False
        return bar.childAt(int(lx - geom.left()), int(ly - geom.top())) is None

    def _over_max_button(self, x: int, y: int) -> bool:
        """x/y 为客户区物理像素，与 WM_NCHITTEST 的坐标系一致。"""
        btn = getattr(self, "btn_max", None)
        if btn is None or not btn.isVisible():
            return False
        dpr = self.devicePixelRatioF()
        origin = btn.mapTo(self, QPoint(0, 0))
        left, top = round(origin.x() * dpr), round(origin.y() * dpr)
        right, bottom = left + round(btn.width() * dpr), top + round(btn.height() * dpr)
        return left <= x < right and top <= y < bottom

    def _set_max_hover(self, on: bool) -> None:
        if self._max_hover == on:
            return
        self._max_hover = on
        btn = getattr(self, "btn_max", None)
        if btn is None:
            return
        btn.setProperty("captionHover", on)
        btn.style().unpolish(btn)
        btn.style().polish(btn)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow() and hasattr(self, 'reading_history'):
            self.reading_history.refresh()
            if getattr(self, '_translation', None) is not None:
                self._translation.refresh_service_settings()
            else:
                self._sync_translation_button()
            if getattr(self, '_tools_ready', False):
                from app.savesettings import extract_name_preset, extract_text
                editor = self.extract_name_editor
                if (self.extract_name_combo.currentData() != extract_name_preset(self._window_settings)
                        or editor.value() != extract_text(self._window_settings, editor.key)):
                    self._sync_extract_name()
            if getattr(self, 'recent_files', None) is not None:
                self.recent_files.sync_resume()
        if event.type() == QEvent.Type.WindowStateChange:
            if hasattr(self, '_zoom_animation') and self._zoom_animation_running():
                self._zoom_animation.stop()
                self._view_zoom_timer.start()
            self._sync_chrome()
            self._fit_workbench()
        if event.type() == QEvent.Type.DevicePixelRatioChange and hasattr(self, "arrange_view"):
            self._apply_thumb_size()
            self._preview_timer.start()
        super().changeEvent(event)

    def _fit_thumbs(self) -> None:
        view = getattr(self, "left_view", None)
        if view is None:
            return
        if not view.isVisible():
            # 侧栏收起时保留上次的可用宽度，只更新当前视图的缩略图。
            self._apply_thumb_size()
            return
        view_w = view.width()
        if view_w < 40:
            return
        # 按控件宽度算，不按 viewport 宽度：滚动条一出现 viewport 就变窄，宽度跟着变会
        # 和「滚动条要不要出现」互相追，侧栏会一直抖。详见 sidebar_thumb_width。
        self._sidebar_w = view.sidebar_width()
        # 首次展开以单列为准。栏宽变化只调整排版，不覆盖用户选择的大小。
        if not self._sidebar_thumb_w:
            self._sidebar_thumb_w = self._sidebar_w
        self._apply_thumb_size()
        if view._resize_anchor is not None:
            view.restore_sidebar_anchor()

    def _arrange_width(self) -> int:
        return max(THUMB_MIN_W, int(THUMB_W * self._arrange_zoom))

    def _sidebar_grid(self) -> tuple[tuple[int, ...], QMargins]:
        # _sidebar_w 是单列净宽。加回一份内边距和间距，按每列实际占宽均分。
        pad = THUMB_ITEM_W_PAD + THUMB_LIST_SPACING
        # QListView 换行时会把恰好贴住右边界的末项移到下一行。
        space = self._sidebar_w + pad - 1
        preferred = (self._sidebar_thumb_w or self._sidebar_w) + pad
        columns = max(1, min(self.model.rowCount(), space // preferred))
        if columns == 1:
            return (self._sidebar_w,), QMargins()
        # 把余宽用于放大预览和居中整行，不摊进列缝。保留四分之一给两侧，
        # 同列数下滚轮缩放仍可见；页数不足时最多分配一列的余宽。
        spare = space - columns * preferred
        outside = spare - min(spare, preferred) * 3 // 4
        margins = QMargins(outside // 2, 0, outside - outside // 2, 0)
        pitch, extra = divmod(space - outside, columns)
        width = pitch - pad
        # 余下的像素分给最后几列，每行使用同一组列宽，末行不单独拉伸。
        widths = (width,) * (columns - extra) + (width + 1,) * extra
        return widths, margins

    def _sync_sidebar_grid(self, multi: bool, margins: QMargins) -> None:
        view = self.left_view
        if view.viewportMargins() != margins:
            view.setViewportMargins(margins)
        if multi == view.isWrapping():
            return
        view.setFlow(QListView.Flow.LeftToRight if multi else QListView.Flow.TopToBottom)
        view.setWrapping(multi)

    def _apply_thumb_size(self) -> None:
        self.model.set_device_pixel_ratio(max(self.devicePixelRatioF(), 1.0))
        # 侧栏变窄时临时缩小，拉宽后恢复用户选定的大小。
        max_ratio = self.model.max_ratio()
        columns, margins = self._sidebar_grid()
        multi = len(columns) > 1
        left_w = min(self._sidebar_thumb_w or self._sidebar_w, columns[0])
        left_size = QSize(left_w, int(round(left_w * max_ratio)))
        if self.left_view.iconSize() != left_size:
            self.left_view.setIconSize(left_size)
        self._sync_sidebar_grid(multi, margins)
        width = self._arrange_width()
        arrange_size = QSize(width, int(round(width * THUMB_RATIO_DEFAULT)))
        if self.arrange_view.iconSize() != arrange_size:
            self.arrange_view.setIconSize(arrange_size)
        if self._in_arrange():
            self.model.set_icon_width(width, True)
        else:
            # 滚轮仍按用户选择的大小步进，位图和行高按实际列宽计算。
            render_w = columns[0] if multi else left_w
            self.model.set_icon_width(render_w, False, sidebar_widths=columns)
        self._update_render_progress()

    def _in_arrange(self) -> bool:
        return self.stack.currentIndex() == 1

    def zoom_in(self) -> None:
        if self._in_arrange():
            self.arrange_zoom_in()
            return
        self._set_zoom(self._zoom * ZOOM_STEP, animate=True)

    def zoom_out(self) -> None:
        if self._in_arrange():
            self.arrange_zoom_out()
            return
        self._set_zoom(self._zoom / ZOOM_STEP, animate=True)

    def zoom_fit(self) -> None:
        if self._in_arrange():
            self.arrange_zoom_fit()
            return
        self._choose_reading_zoom('width')

    def toggle_zoom_fit(self) -> None:
        if self._in_arrange():
            self.arrange_zoom_fit()
            return
        self._choose_reading_zoom('page' if self._zoom_mode == 'width' else 'width')

    def _choose_reading_zoom(self, mode: str) -> None:
        # 只记主动选择的适配方式。布局切换、全屏和无边框阅读会临时调整缩放。
        if (mode in ('width', 'page') and self.ws.pages and not self._in_arrange()
                and not self.immersive.fullscreen and not self.immersive.borderless):
            self._window_settings.setValue('reading/defaultZoomMode', mode)
        self._set_zoom_mode(mode, animate=True)

    def _make_reading_layout_strip(self, parent):
        strip = QFrame(parent)
        strip.setObjectName('readingLayoutStrip')
        strip.setAccessibleName(tr('页面布局'))
        row = QHBoxLayout(strip)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        for action in self.reading_layout_actions.values():
            button = self._action_btn(action)
            button.setFixedSize(28, 28)
            row.addWidget(button)
        set_theme_style(strip, '''
            QFrame#readingLayoutStrip { background: transparent; border: none; }
            QFrame#readingLayoutStrip QToolButton {
                min-width: 26px; min-height: 26px; padding: 0; border-radius: 6px;
            }
            QFrame#readingLayoutStrip QToolButton:hover { background: #E6F7F4; }
            QFrame#readingLayoutStrip QToolButton:checked { background: #CCFBF1; border: 1px solid #99B2AC; }
            QFrame#readingLayoutStrip QToolButton:focus { border: 1px solid #0F766E; }
        ''')
        return strip

    def _sync_reading_view_toolbar(self) -> None:
        if not hasattr(self, 'zoom_fit_button') or not hasattr(self, 'reading_layout_button'):
            return
        available = bool(self.ws.pages)
        fallback_vis = self.reading_fallback_notice.isVisible()
        state = (
            available, self._zoom_mode, self._reading_layout, fallback_vis, current_theme().key,
            getattr(self.shortcut_manager, '_revision', 0),
        )
        if getattr(self, '_reading_toolbar_state', None) == state:
            return
        self._reading_toolbar_state = state
        color = self._icon_color(False, False)
        if self._zoom_mode == 'width':
            fit_icon, fit_name = 'reader-fit-page', tr('适合页面')
            fit_tip = tr('切换为适合页面（当前：适合宽度）')
        elif self._zoom_mode == 'page':
            fit_icon, fit_name = 'reader-fit-width', tr('适合宽度')
            fit_tip = tr('切换为适合宽度（当前：适合页面）')
        else:
            fit_icon, fit_name = 'reader-fit-width', tr('适合宽度')
            fit_tip = tr('适合宽度（再次点击切为适合页面）')
        self.zoom_fit_button.setIcon(toolbar_icon(fit_icon, color, ICON_PX))
        self.zoom_fit_button.setAccessibleName(fit_name)
        self.zoom_fit_button.setToolTip(fit_tip)
        self.zoom_fit_button.setStatusTip(fit_tip)
        self.zoom_fit_button.setEnabled(available)

        layout_icons = {'single': 'page-single', 'spread': 'page-spread', 'four': 'layout-grid'}
        layout_label = self.reading_layout_actions[self._reading_layout].text()
        layout_tip = tr('页面布局：{p0}', p0=layout_label)
        if self.reading_fallback_notice.isVisible():
            layout_tip += '\n' + self.reading_fallback_notice.text()
        self.reading_layout_button.setIcon(toolbar_icon(layout_icons[self._reading_layout], color, 20))
        self.reading_layout_button.setAccessibleName(tr('页面布局'))
        self.reading_layout_button.setToolTip(layout_tip)
        self.reading_layout_button.setStatusTip(tr('页面布局：{p0}', p0=layout_label))
        self.reading_layout_button.setEnabled(available)
        self.reading_layout_strip.setEnabled(available)
        for mode, action in self.reading_layout_actions.items():
            tip = self.shortcut_manager.hint('reader.' + mode, action.text())
            if mode == self._reading_layout and self.reading_fallback_notice.isVisible():
                tip += '\n' + self.reading_fallback_notice.text()
            if action.toolTip() != tip:
                action.setToolTip(tip)

    def _set_zoom_mode(self, mode, *, animate=False, anchor: QPointF | None = None) -> None:
        self._zoom_animation.stop()
        self._zoom_anchor = None
        if self._scrolling or self._reading_settle_timer.isActive():
            self._reading_settle_timer.start()
        self._detail_timer.stop()
        self.rendering.defer_background(READING_SETTLE_MS)
        if mode != 'custom':
            self._custom_zoom_padding = (0.0, 0.0)
        self._zoom_mode = mode
        if not self.reading_zoom_actions[mode].isChecked():
            self.reading_zoom_actions[mode].setChecked(True)
        self._sync_reading_view_toolbar()
        self.reading_orb.sync()
        self._apply_view_zoom(animate=animate, anchor=anchor)
        self._preview_timer.start()
        index = self.ws.preview_index()
        if index is not None and mode != 'custom' and not self._zoom_animation_running():
            self.preview_view.jump_to_page(index)

    def _on_zoom_steps(self, steps: int, anchor: QPointF | None = None) -> None:
        base_zoom = self._zoom
        if anchor is not None and self._zoom_animation_running():
            # 若打断正在进行的工具栏缩放动画，从当前可见插值倍率继续算步进，避免画面突然回跳。
            current_scale = self.preview_view.transform().m11()
            if current_scale > 0:
                base_zoom = current_scale / PDF_LOGICAL_SCALE
        # Ctrl+滚轮带鼠标锚点时直接即时落位，避免 160ms 动画拖尾导致连续换位缩放发漂。
        self._set_zoom(zoom_by_steps(base_zoom, steps, ZOOM_STEP), animate=anchor is None, anchor=anchor)

    def _set_zoom(self, value: float, *, animate=False, anchor: QPointF | None = None) -> None:
        zoom = max(ZOOM_MIN, min(ZOOM_MAX, round(value, 3)))
        self._zoom = zoom
        self._set_zoom_mode('custom', animate=animate, anchor=anchor)

    def arrange_zoom_in(self) -> None:
        self._set_arrange_zoom(self._arrange_zoom * ARRANGE_ZOOM_STEP)

    def arrange_zoom_out(self) -> None:
        self._set_arrange_zoom(self._arrange_zoom / ARRANGE_ZOOM_STEP)

    def arrange_zoom_fit(self) -> None:
        self._set_arrange_zoom(1.0)

    def _on_arrange_zoom_steps(self, steps: int) -> None:
        self._set_arrange_zoom(zoom_by_steps(self._arrange_zoom, steps, ARRANGE_ZOOM_STEP))

    def _set_arrange_zoom(self, value: float) -> None:
        zoom = max(ARRANGE_ZOOM_MIN, min(ARRANGE_ZOOM_MAX, round(value, 3)))
        if abs(zoom - self._arrange_zoom) < 0.001:
            return
        self._arrange_zoom = zoom
        self.arrange_zoom_label.setText(f"{int(round(zoom * 100))}%")
        self.arrange_view.begin_thumb_zoom()
        self._apply_thumb_size()

    def _on_sidebar_zoom_steps(self, steps: int) -> None:
        current = self.left_view.iconSize().width()
        width = round(current * ARRANGE_ZOOM_STEP ** max(-32, min(32, steps)))
        width = max(THUMB_MIN_W, min(self._sidebar_w, width))
        if width == current:
            return
        self._sidebar_thumb_w = width
        self._window_settings.setValue('reading/sidebarThumbWidth', width)
        self.left_view.begin_thumb_zoom()
        self._apply_thumb_size()

    def _preview_viewport_width(self) -> int:
        view = getattr(self, "preview_view", None)
        if view is None:
            return 640
        return max(view.viewport().width() - 24, 200)

    def _reading_scale(self, index) -> float:
        view = self.preview_view
        if index is None or not view.page_rects or self._zoom_mode not in ('width', 'page'):
            return self._zoom * PDF_LOGICAL_SCALE
        rect = view._scene.sceneRect() if view.spread and self._zoom_mode == 'width' else view.spread_rect(index)
        # Continuous pages share a scale; changing the current page must not zoom the viewport.
        width, height = (rect.width(), rect.height()) if view.spread else view.fit_page_size
        available_width = view.viewport().width()
        if self._zoom_mode == 'width':
            # 固定预留竖向滚动条空间，避免滚动条显隐反复改变适宽倍率。
            available_width = view.maximumViewportSize().width()
            if not view.borderless:
                available_width -= view.verticalScrollBar().sizeHint().width()
        factor = max(1, available_width - 24) / max(1, width)
        if self._zoom_mode == 'page':
            factor = min(factor, max(1, view.viewport().height() - 24) / max(1, height))
        return factor

    def _preview_render_width(self, index=None) -> int:
        dpr = max(self.devicePixelRatioF(), 1.0)
        if index is None:
            index = self.ws.preview_index()
        page_width = self.store.page_size(self.ws.pages[index])[0] if index is not None else 480
        raw = math.ceil(page_width * self._reading_scale(index) * dpr)
        limit = PREVIEW_MAX_W
        if index is not None:
            width, height = self.store.page_size(self.ws.pages[index])
            limit = min(limit, int(math.sqrt(8_000_000 * width / max(height, 1))))
        return max(1, min(raw, limit))

    def _update_preview(self, *, lightweight=False) -> None:
        updating = self._reader_updating
        self._reader_updating = True
        try:
            self._update_preview_content(lightweight=lightweight)
        finally:
            self._reader_updating = updating

    def _update_preview_content(self, *, lightweight=False) -> None:
        if getattr(self, '_aloud', None):
            self._aloud.sync()
        if not lightweight:
            self._sync_controls()
        else:
            self._sync_page_navigation()
            selected = bool(self.ws.target_indices()) and not self._controls_read_only_reason
            self._sync_page_actions(selected)
            if self._tools_ready:
                self._sync_tool_selection()
        self.find_action.setEnabled(bool(self.ws.pages))
        self.search_bar.sync_document()
        self.text_selection.sync()
        self.region_capture.sync()
        if getattr(self, '_translation', None) is not None:
            if self._layout_pages is not self.ws.pages:
                self._translation.sync_document()
            else:
                self._translation.region_tool.sync()
        if hasattr(self, 'image_tools'):
            self.image_tools.sync()
        if self.ws.pages:
            self._ensure_annotation_tools()
        if hasattr(self, "annotation_tools"):
            self.annotation_tools.sync_page()
        # Workspace 的编辑、撤销、打开和保存均替换页面列表；滚动/缩放不重建布局。
        layout_changed = self._layout_pages is not self.ws.pages
        view = self.preview_view
        threshold = SPREAD_MIN_WIDTH + (0 if view.spread else SPREAD_WIDTH_HYSTERESIS)
        requested_columns = {'single': 1, 'spread': 2, 'four': 4}[self._reading_layout]
        columns = requested_columns if view.viewport().width() >= threshold else 1
        spread = columns > 1
        mode_changed = columns != view.page_columns
        tools = getattr(self, 'annotation_tools', None)
        if mode_changed and (self.reader_interaction.busy_gesture()
                             or (tools and getattr(tools, '_inline_text_box', None))):
            # 拖动、绘制和输入结束后再适配，不能在手势中途移动纸张。
            spread = view.spread
            columns = view.page_columns
            mode_changed = False
            self._preview_timer.start()
        anchor = None
        idx = self.ws.preview_index()
        if mode_changed and idx is not None and idx < len(view.page_rects):
            old_rect = view.page_rects[idx]
            point = view.mapToScene(view.viewport().rect().center()) - old_rect.topLeft()
            anchor = QPointF(max(0, min(old_rect.width(), point.x())),
                             max(0, min(old_rect.height(), point.y())))
        self.reading_fallback_notice.setVisible(bool(self.ws.pages) and requested_columns > 1 and not spread)
        self._sync_reading_view_toolbar()
        self.reading_orb.sync()
        geometry_changed = False
        if layout_changed:
            if self.arrange_preview is not None:
                self.arrange_preview.hide()
            self._layout_pages = self.ws.pages
            self.rendering.set_pages(self.ws.pages)
            # Changing the render generation drops outstanding results without completing them.
            self._preview_busy = False
            if self._detail_busy:
                self._detail_key = None
                self._detail_busy = False
            for index in self._other_detail_keys.keys() | view._other_details.keys():
                detail = self._other_detail_keys.get(index)
                if detail is None or index >= len(self.ws.pages) or detail[:3] != self.ws.pages[index].render_key:
                    view.clear_detail(index)
                    self._other_detail_keys.pop(index, None)
                elif index in self._other_detail_pending:
                    self._other_detail_keys.pop(index)
            self._other_detail_pending.clear()
        if layout_changed or mode_changed:
            signature = tuple((p.source_id, p.source_page, p.rotation) for p in self.ws.pages)
            geometry_changed = view.set_pages(signature, [self.store.page_size(p) for p in self.ws.pages], columns=columns)
            self._neighbor_pending.clear()
            if geometry_changed:
                self._neighbor_keys.clear()
                self._invalidate_detail_requests()
                self._scroll_y = None
                self.text_selection.sync()
                self.region_capture.sync()
                if tools:
                    tools.hover_bar.hide()
                if hasattr(self, 'image_tools') and self.image_tools.engaged:
                    self.image_tools.update_overlay()
            live = self._live_render_keys()
            self._reading_cache.retain(live)
            for index in list(self.preview_view.neighbors):
                if index >= len(self.ws.pages) or self._neighbor_keys.get(index) != self.ws.pages[index].render_key:
                    self.preview_view._scene.removeItem(self.preview_view.neighbors.pop(index))
                    self._neighbor_keys.pop(index, None)
            for key in list(self._page_images):
                if key not in live:
                    self._page_image_bytes -= self._page_images.pop(key).sizeInBytes()
                    self._reader_image_keys.discard(key)
            self._sync_page_navigation()
        arrange_sel = getattr(self, "arrange_sel", None)
        if arrange_sel is not None:
            arrange_sel.setFullText(self._selection_caption(show_pages=True))
        if not self.ws.pages:
            self._zoom_animation.stop()
            self._zoom_mode = 'page'
            self._preview_busy = False
            self._invalidate_detail_requests()
            self._preview_image = None
            self._shown_page = None
            self._preview_key = None
            self._detail_timer.stop()
            self._reading_settle_timer.stop()
            self._scrolling = self.rendering.scrolling = False
            self._scroll_y = None
            self.preview_view.clear_photo()
            if self._opening_paths:
                name = os.path.basename(self._opening_paths[0])
                self.preview_loading.setText(tr('正在打开 PDF…\n{p0}', p0=f'{name}'))
                self.preview_stack.setCurrentWidget(self.preview_loading)
            else:
                if self.preview_empty is None:
                    from app.recentui import ReadingHome
                    self.preview_empty = ReadingHome(self)
                    self.welcome_open = self.preview_empty.open_button
                    self.recent_files = self.preview_empty.recent
                    self.preview_stack.addWidget(self.preview_empty)
                self.preview_stack.setCurrentWidget(self.preview_empty)
            self.details.setText("")
            self.banner.setText("")
            self._update_render_progress()
            self.statusBar().showMessage(self._status_line())
            return
        self.preview_stack.setCurrentWidget(self.preview_view)
        caption = self._selection_caption()
        if caption:
            self.banner.setText(tr('{p0}。旋转、删除、抽取作用于已选页面。', p0=f'{caption}'))
        else:
            self.banner.setText("")
        if not lightweight:
            self.statusBar().showMessage(self._status_line())
        idx = self.ws.preview_index()
        if idx is None:
            return
        page = self.ws.pages[idx]
        changed = geometry_changed or self.preview_view.active_page != idx
        self.preview_view.active_page = idx
        if changed:
            self._invalidate_detail_requests()
            view.clear_detail()
            if view.spread and getattr(view, 'fit_page', False):
                self.text_selection.clear()
        view.update_page_visibility()
        try:
            wpt, hpt = self.store.page_size(page)
            source_rotation = self.store.source_rotation(page)
            note = tr(' · 源文件已旋转 {p0}°', p0=f'{source_rotation}') if source_rotation else ""
            label = self.store.page_label(page)
            if label is not None:
                note += tr(' · 阅读器标签：{p0}', p0=f"{label or '未编号'}")
            self.details.setText(
                tr('工作区第 {p0} / {p1} 页 · 来自 {p2} 原第 {p3} 页 · {p4}×{p5} pt · 本次旋转 {p6}°{p7}', p0=f'{idx + 1}', p1=f'{len(self.ws.pages)}', p2=f'{os.path.basename(page.source_path)}', p3=f'{page.source_page + 1}', p4=f'{wpt:.0f}', p5=f'{hpt:.0f}', p6=f'{page.rotation}', p7=f'{note}')
            )
        except Exception:
            self.details.setText(tr('工作区第 {p0} 页', p0=f'{idx + 1}'))
        self._request_preview(page, redisplay=layout_changed or changed)
        if changed and not self._scroll_navigation:
            self._apply_view_zoom()
            if anchor is not None and self._zoom_mode != 'page':
                rect = view.page_rects[idx]
                x = rect.left() + anchor.x() if self._zoom_mode == 'custom' else view.spread_rect(idx).center().x()
                view.centerOn(x, rect.top() + anchor.y())
            else:
                view.jump_to_page(idx)
            self._scroll_y = view.mapToScene(view.viewport().rect()).boundingRect().top()
        if geometry_changed:
            view.view_changed.emit()
        self._schedule_reading_update()

    def _schedule_reading_update(self) -> None:
        # 节流而非防抖：持续滚动时也更新，不能每次滚轮事件都把执行时间往后推。
        if not self._reading_timer.isActive():
            self._reading_timer.start()

    def _reading_view_changed(self) -> None:
        self.rendering.defer_background(READING_SETTLE_MS)
        if not self._reader_updating and self.ws.pages and not self._in_arrange():
            if not self._scrolling:
                self._neighbor_pending.clear()
            self._scrolling = self.rendering.scrolling = True
            self._detail_timer.stop()
            self._invalidate_detail_requests()
            self._reading_settle_timer.start()
        self._schedule_reading_update()

    def _reading_settled(self) -> None:
        self._scrolling = self.rendering.scrolling = False
        if self.ws.pages and not self._in_arrange():
            self._update_preview(lightweight=True)
            self._reading_scrolled()
            self._detail_timer.start()
        self.rendering._dispatch()
        self._history_timer.start()

    def _reading_preload_ready(self) -> bool:
        return (bool(self.ws.pages) and self.preview_view.isVisible() and not self.isMinimized()
                and not self._in_arrange() and not self._scrolling
                and not getattr(self, '_interactive_size_move', False)
                and not self._preview_busy and not self._detail_busy and not self._other_detail_pending
                and not self._detail_timer.isActive() and not self._view_zoom_timer.isActive()
                and not self._zoom_animation_running()
                and not self._preview_timer.isActive() and not self._reading_settle_timer.isActive()
                and not self._saving and not self._confirming_leave
                and not self.search_bar.busy
                and not getattr(self, '_task_dialog', None) and not self._opening_paths
                and not getattr(self, '_conv_thread', None) and not getattr(self, '_closing', False)
                and not QApplication.activeModalWidget() and not QApplication.activePopupWidget()
                and not self.reader_interaction.busy_gesture())

    def _thumb_visible(self, key) -> bool:
        view = self.arrange_view if self._in_arrange() else self.left_view
        return view.isVisible() and any(
            view.visualRect(self.model.index(row)).intersects(view.viewport().rect())
            for row in self.model._rows_by_key.get(key, ()))

    def _show_cached_visible_pages(self) -> None:
        # 绘制不能等待 16ms 的页码更新：缓存命中的页面在第一帧就放入场景。
        if self._closing or self._layout_pages is not self.ws.pages or self._in_arrange():
            return
        view = self.preview_view
        visible = view.mapToScene(view.viewport().rect()).boundingRect()
        for index in view.visible_pages(visible):
            if index == view.active_page and not view.photo().isNull():
                continue
            page = self.ws.pages[index]
            image = self._page_images.get(page.render_key)
            width = self._preview_render_width(index)
            entry = self._reading_cache.page(page.render_key, width)
            ready = self._reading_cache.value(entry)
            if ready is not None:
                image = ready
            elif entry is not None and image is not None and not native_width_matches(image.width(), width):
                continue
            item = view.neighbors.get(index)
            if image is None or (item is not None and (
                    native_width_matches(item.pixmap().width(), width) if entry is not None
                    else item.pixmap().width() >= image.width())):
                continue
            view.set_neighbor(index, image)
            view.set_note_markers(index, self.store.cached_note_markers(page))
            self._neighbor_keys[index] = page.render_key
        for index in view.visible_pages(visible):
            if not self._reading_cache.regions.get(self.ws.pages[index].render_key):
                continue
            item = view.detail_item(index)
            if (item is None or item.pixmap().isNull()
                    or not item.sceneBoundingRect().contains(visible.intersected(view.page_rects[index]))):
                self._request_detail(cached_only=True)
                break

    def _prune_visible_thumbs(self):
        for key in list(self.model.shown):
            if not self.model.thumb_visible(key):
                self.model._drop_shown(key)
        self.rendering.prune()

    def _reading_scrolled(self) -> None:
        view = self.preview_view
        if (not self.ws.pages or not view.isVisible() or self._in_arrange() or not view.page_rects
                or self._zoom_animation_running()):
            return
        if len(view.page_rects) != len(self.ws.pages):
            return  # A tab switch or page edit can briefly leave the previous layout visible.
        visible = view.mapToScene(view.viewport().rect()).boundingRect()
        if not self._preparation_timer.isActive():
            self._preparation_timer.start()
        moved = self._scroll_y is not None and abs(visible.top() - self._scroll_y) > .1
        if moved:
            self._scroll_direction = 1 if visible.top() > self._scroll_y else -1
        self._scroll_y = visible.top()
        candidates = list(view.visible_pages(visible))
        current = self.ws.preview_index()
        # 整页居中时短页上方可能仍露出上一页，必须按中心判断当前页。
        y = (visible.center().y() if self._zoom_mode == 'page'
             else visible.top() + min(visible.height() / 4, 100))
        index = view.page_at_y(y)
        hit = view.page_at_point(QPointF(visible.center().x(), y))
        if hit >= 0 and not view.page_rects[index].intersects(visible):
            index = hit
        if not view.spread and not moved and current in candidates:
            # 手动跳页或缩放后，即使短页旁还露着邻页，也保留刚定位的页。
            index = current
        elif self._zoom_mode != 'page' and not view.spread:
            if len(candidates) == 1:
                index = candidates[0]
            else:
                index = next((page for page in candidates
                              if visible.intersected(view.page_rects[page]).height() > visible.height() / 2),
                             index)
        if index != current and (self._scrolling or index != view.active_page):
            self._scroll_navigation = True
            try:
                if len(self.ws.selected) == 1 and not self.ws.select_all:
                    self.ws.select_index(index)
                else:
                    self.ws.last_preview_index = index
                self._sync_selection(reading_only=True)
                self._update_preview(lightweight=True)
            finally:
                self._scroll_navigation = False
        if hasattr(self, 'outline_panel'):
            self.outline_panel.sync_position()
        if getattr(self, '_translation', None) is not None:
            self._translation.sync_page()
        # 按当前显示清晰度预备上下各三页；高倍率下优先留住最近的页面。
        wanted = set(candidates)
        widths = {i: self._preview_render_width(i) for i in wanted | {index}}
        group = view.pages_in_spread(index)
        def distance(i):
            pages = max(group.start - i, i - group.stop + 1, 0)
            return (pages + view.page_columns - 1) // view.page_columns
        def order(i):
            return (i not in candidates, distance(i), (i - index) * self._scroll_direction < 0, abs(i - index))
        def image_cost(i):
            rect = view.page_rects[i]
            cached = self._page_images.get(self.ws.pages[i].render_key)
            estimate = widths[i] * (math.ceil(widths[i] * rect.height() / rect.width()) + 1) * 4
            return max(estimate, cached.sizeInBytes() if cached is not None else 0)
        used = sum(image_cost(i) for i in wanted | {index})
        nearby = {i for page_index in range(max(0, group.start - READING_PRELOAD_PAGES),
                                            min(len(self.ws.pages), group.stop + READING_PRELOAD_PAGES))
                  for i in view.pages_in_spread(page_index)}
        for i in sorted(nearby - wanted - {index}, key=order):
            widths[i] = self._preview_render_width(i)
            if self._scrolling and self._reading_cache.page(self.ws.pages[i].render_key, widths[i]) is None:
                continue
            cost = image_cost(i)
            if used + cost <= READING_CACHE_BYTES:
                wanted.add(i)
                used += cost
        for i in set(candidates) | {index}:
            page_key = self.ws.pages[i].render_key
            if page_key in self._page_images:
                self._page_images.move_to_end(page_key)
        wanted = {i for i in wanted if 0 <= i < len(self.ws.pages)}
        wanted.discard(index)
        for i in list(view.neighbors):
            # 预备页只存入有字节上限的缓存，不额外持有屏幕外的大位图。
            if i not in candidates or i == index:
                view._scene.removeItem(view.neighbors.pop(i))
                view.note_markers.pop(i, None)
                self._neighbor_keys.pop(i, None)
        self._neighbor_pending.intersection_update({key for key in self._neighbor_pending
            if key[0] == view.layout_generation and key[1] in wanted
            and key[2] in (widths[key[1]], min(widths[key[1]], READING_DRAFT_W))})
        for i in sorted(wanted, key=order):
            page = self.ws.pages[i]
            if i not in candidates and distance(i) == 1 and (i - index) * self._scroll_direction > 0:
                self._reading_cache.warm_detail(page.render_key,
                    self._reading_scale(i) * max(view.devicePixelRatioF(), 1), i < index,
                    lambda i=i, g=view.layout_generation: (g != view.layout_generation or self._in_arrange()
                        or abs(i - (self.ws.preview_index() or 0)) > READING_PRELOAD_PAGES + view.page_columns))
            width = widths[i]
            entry = self._reading_cache.page(page.render_key, width)
            if self._scrolling and entry is None:
                width = min(width, READING_DRAFT_W)
            key = (view.layout_generation, i, width)
            page_key = page.render_key
            existing = view.neighbors.get(i)
            if existing is not None and (native_width_matches(existing.pixmap().width(), width)
                                         if entry is not None or not self._scrolling else existing.pixmap().width() >= width):
                self._neighbor_pending.discard(key)
                continue
            cached = self._page_images.get(page_key)
            restored = self._reading_cache.value(entry)
            if restored is not None:
                cached = restored
            elif entry is not None and cached is not None and not native_width_matches(cached.width(), width):
                cached = None
            if cached is None and entry is None:
                thumb = self.model.thumbs.get(page_key)
                if thumb is not None:
                    cached = thumb[0].toImage()
            if cached is not None and existing is None and i in candidates:
                view.set_neighbor(i, cached)
                view.set_note_markers(i, self.store.cached_note_markers(page))
                self._neighbor_keys[i] = page_key
            if cached is not None and (native_width_matches(cached.width(), width)
                                       if entry is not None or not self._scrolling else cached.width() >= width):
                if page_key in self._page_images:
                    self._page_images.move_to_end(page_key)
                if i in candidates:
                    view.set_neighbor(i, cached)
                    view.set_note_markers(i, self.store.cached_note_markers(page))
                    self._neighbor_keys[i] = page_key
                self._neighbor_pending.discard(key)
                continue
            self._neighbor_pending.add(key)
            stale = lambda k=key: k not in self._neighbor_pending or self._in_arrange()
            if entry is not None:
                self._reading_cache.request(entry, key, self._neighbor_signals, stale,
                                            self.rendering.generation, 40 if i in candidates else 20)
            else:
                self.rendering.request(page, width, key, self._neighbor_signals, stale,
                    20 if i in candidates else -2 * max(1, distance(i)) + (
                        1 if (i - index) * self._scroll_direction > 0 else 0))
        self._prune_visible_thumbs()
        self._request_detail(cached_only=True)
        self._update_render_progress()

    def _on_neighbor(self, key, image) -> None:
        cache_miss = isinstance(image, RenderResult) and image.error == 'cache_miss'
        if isinstance(image, RenderResult):
            if image.generation != self.rendering.generation:
                return
            if image.cancelled and self.rendering.has_request(self._neighbor_signals, key):
                return
            image = image.value
        if key not in self._neighbor_pending:
            return
        self._neighbor_pending.discard(key)
        if cache_miss:
            self._schedule_reading_update()
        if self._layout_pages is not self.ws.pages:
            return
        if image is not None and not image.isNull() and key[0] == self.preview_view.layout_generation:
            page = self.ws.pages[key[1]]
            self._cache_page_image(page.render_key, image, preferred_width=self._preview_render_width(key[1]))
            view = self.preview_view
            visible = view.mapToScene(view.viewport().rect()).boundingRect()
            if key[1] in view.visible_pages(visible) and key[1] != view.active_page:
                self._neighbor_keys[key[1]] = page.render_key
                best = self._page_images.get(page.render_key, image)
                view.set_neighbor(key[1], best)
                view.set_note_markers(key[1], self.store.cached_note_markers(page))
                self._preparation_timer.start()
                if not self._scrolling:
                    self._detail_timer.start()
        self._update_render_progress()

    def _cache_page_image(self, key, image, *, preferred_width=None, reader=True, persist=True) -> None:
        if reader and persist:
            self._reading_cache.put_page(key, image)
        old = self._page_images.get(key)
        if old is not None and old.width() >= image.width() and (
                preferred_width is None or native_width_matches(old.width(), preferred_width)
                or not native_width_matches(image.width(), preferred_width)):
            self._page_images.move_to_end(key)
            return
        if old is not None:
            self._page_image_bytes -= self._page_images.pop(key).sizeInBytes()
        self._page_images[key] = image
        if reader:
            self._reader_image_keys.add(key)
        else:
            self._reader_image_keys.discard(key)
        self._page_image_bytes += image.sizeInBytes()
        while self._page_image_bytes > READING_CACHE_BYTES:
            dropped_key, dropped = self._page_images.popitem(last=False)
            self._reader_image_keys.discard(dropped_key)
            self._page_image_bytes -= dropped.sizeInBytes()
        self.rendering.diagnostics.record("memory", reading_cache_bytes=self._page_image_bytes,
            displayed_pages=len(self.preview_view.neighbors) + 1)

    def _reuse_note_page_image(self, index, before, after):
        # Reader images leave standard note icons to the foreground layer.
        if before not in self._reader_image_keys:
            return
        image = self._page_images[before]
        self._cache_page_image(after, image, persist=False)
        if index == self.preview_view.active_page:
            if (self._preview_key is not None and self._preview_key[:3] == before
                    and self._preview_image is not None and self._preview_image.cacheKey() == image.cacheKey()):
                self._preview_key = (*after, self._preview_image.width())
                self._preview_busy = False
            if self._detail_key and self._detail_key[:3] == before and not self._detail_busy:
                self._detail_key = (*after, *self._detail_key[3:])
        elif self._neighbor_keys.get(index) == before:
            self.preview_view.set_neighbor(index, image)
            self._neighbor_keys[index] = after
            detail = self._other_detail_keys.get(index)
            if detail and detail[:3] == before and index not in self._other_detail_pending:
                self._other_detail_keys[index] = (*after, *detail[3:])

    def _request_preview(self, page, *, redisplay=False) -> None:
        self.store._active_render_key = page.render_key
        if self._in_arrange():
            self._preview_busy = False
            return
        width = self._preview_render_width()
        entry = self._reading_cache.page(page.render_key, width)
        if self._scrolling and entry is None:
            width = min(width, READING_DRAFT_W)
        key = (*page.render_key, width)
        cached = self._page_images.get(key[:3])
        restored = self._reading_cache.value(entry)
        if restored is not None:
            cached = restored
        if entry is not None and cached is not None and not native_width_matches(cached.width(), width):
            cached = None
        if cached is None and entry is None:
            thumb = self.model.thumbs.get(key[:3])
            if thumb is not None:
                cached = thumb[0].toImage()
        if self._preview_key is None or key[:3] != self._preview_key[:3]:
            self._invalidate_detail_requests()
            self._preview_image = None
            self.preview_view.clear_detail()
            neighbor = self.preview_view.neighbors.get(self.preview_view.active_page)
            if neighbor is not None and not neighbor.pixmap().isNull():
                candidate = neighbor.pixmap().toImage()
                if (entry is None or native_width_matches(candidate.width(), width)) and (
                        cached is None or candidate.width() > cached.width()):
                    cached = candidate
            if cached is None and self._shown_page != (page.page_id, page.rotation):
                self.preview_view.clear_photo()
        if self._preview_image is None and cached is not None:
            if key[:3] in self._page_images:
                self._page_images.move_to_end(key[:3])
            self._preview_key = (*key[:3], cached.width())
            self._preview_image = cached
            self._preview_busy = False
            redisplay = True
            self.rendering.diagnostics.record("cache", hit=True, draft=self._scrolling)
        # A cached edit can also change the layout revision. Show the frame
        # once for both reasons; showing it already applies the view zoom.
        if redisplay and self._preview_image is not None:
            self._show_preview_image()
        if self._preview_image is not None and self._preview_key is not None and key[:3] == self._preview_key[:3]:
            rendered = self._preview_image.width()
            if width > rendered:
                # 放大：只容忍极小的拉伸，否则画面会越来越糊。
                enough = rendered * PREVIEW_UPSCALE_SLACK >= width
            else:
                # 滚动期间可先复用旧图；停稳后仍须匹配实际显示密度，
                # 像素更多的旧图缩放后不一定比原生尺寸清晰。
                enough = self._scrolling or rendered <= width * PREVIEW_REUSE_RATIO
            if enough:
                enough = native_width_matches(rendered, width) or (self._scrolling and entry is None)
            if enough:
                self._preview_key = (*key[:3], rendered)
                self._preview_busy = False
                if not redisplay:
                    self._apply_view_zoom()
                self._update_render_progress()
                return
        if key == self._preview_key and self._preview_busy:
            return
        self._preview_key = key
        self._preview_busy = True
        self.rendering.defer_background(READING_SETTLE_MS)
        self._update_render_progress()
        self.rendering.diagnostics.record("cache", hit=entry is not None,
            draft=self._scrolling and entry is None, disk=entry is not None)
        if entry is not None:
            self._request_detail(cached_only=True)
            self._reading_cache.request(entry, key, self.preview_signals,
                lambda k=key: self._preview_key != k or self._in_arrange(), self.rendering.generation, 60)
        else:
            self.rendering.request(page, width, key, self.preview_signals,
                lambda k=key: (self._preview_key != k or self._in_arrange()
                              or (self._scrolling and k[3] > READING_DRAFT_W)),
                20 if self._scrolling or self._preview_image is None else 10)

    def _on_preview(self, key: tuple, image: QImage | None) -> None:
        error = ""
        if isinstance(image, RenderResult):
            if image.generation != self.rendering.generation:
                return
            if image.cancelled and self.rendering.has_request(self.preview_signals, key):
                return
            error, image = image.error, image.value
        if self._preview_key != key or self._layout_pages is not self.ws.pages:
            return
        self._preview_busy = False
        self._update_render_progress()
        if error == 'cache_miss':
            self._preview_key = None
            index = self.ws.preview_index()
            if index is not None:
                self._request_preview(self.ws.pages[index])
            return
        if image is None or image.isNull():
            if error:
                self.statusBar().showMessage(tr('页面暂时无法加载，请重新选择该页重试。'), 5000)
            return
        self._preview_image = image
        self._cache_page_image(key[:3], image, preferred_width=self._preview_render_width())
        self._show_preview_image()
        self._request_detail(cached_only=True)

    def _invalidate_detail_requests(self) -> None:
        self._detail_key = None
        self._detail_busy = False
        self._other_detail_keys.clear()
        self._other_detail_pending.clear()

    def _page_detail_key(self, index):
        return self._detail_key if index == self.preview_view.active_page else self._other_detail_keys.get(index)

    def _request_detail(self, *, cached_only=False) -> None:
        index = self.ws.preview_index()
        if (index is None or self._in_arrange() or self._zoom_animation_running()
                or (not cached_only and (self._preview_image is None or self._preview_busy or self._scrolling))):
            return
        if self._preview_key is None or self._preview_key[:3] != self.ws.pages[index].render_key:
            return
        view = self.preview_view
        scale = view.transform().m11() * max(view.devicePixelRatioF(), 1.0)
        visible = view.mapToScene(view.viewport().rect()).boundingRect()
        margin = 24 / max(scale, 0.001)
        visible_pages = set(view.visible_pages(visible))
        for page_index in list(view._other_details):
            if page_index not in visible_pages:
                view.clear_detail(page_index)
                self._other_detail_keys.pop(page_index, None)
                self._other_detail_pending.discard(page_index)
        for page_index in sorted(visible_pages):
            page_rect = view.page_rects[page_index]
            if not page_rect.intersects(visible):
                continue
            page_key = self.ws.pages[page_index].render_key
            primary = page_index == index
            neighbor = view.neighbors.get(page_index)
            raster = self._preview_image if primary else (neighbor.pixmap() if neighbor else None)
            if (raster is None or raster.isNull()) and not cached_only:
                continue
            # A larger cached image also needs resampling. Only native-density
            # images can skip the final sharp region after scrolling settles.
            if raster is not None and native_page_matches(
                    raster.width(), raster.height(), page_rect.width() * scale, page_rect.height() * scale):
                view.clear_detail(page_index)
                if primary:
                    self._detail_key, self._detail_busy = None, False
                    # The cache pass has already checked the entire visible
                    # area. No sharper render is due for this settled frame.
                    if cached_only and len(visible_pages) == 1 and not self._preview_busy and not self._scrolling:
                        self._detail_timer.stop()
                else:
                    self._other_detail_keys.pop(page_index, None)
                    self._other_detail_pending.discard(page_index)
                continue
            previous = self._page_detail_key(page_index)
            item = view.detail_item(page_index)
            busy = self._detail_busy if primary else page_index in self._other_detail_pending
            if (previous and not busy and previous[:3] == page_key
                    and math.isclose(previous[-1], scale, rel_tol=.001)
                    and item is not None and not item.pixmap().isNull()
                    and item.sceneBoundingRect().contains(visible.intersected(page_rect))):
                continue
            region = visible.adjusted(-margin, -margin, margin, margin).intersected(page_rect)
            region.translate(-page_rect.topLeft())
            if region.isEmpty():
                continue
            area = visible.intersected(page_rect).translated(-page_rect.topLeft())
            entry = self._reading_cache.detail(page_key, (area.left(), area.top(), area.right(), area.bottom()), scale)
            if cached_only and entry is None:
                continue
            key = (*page_key, (region.left(), region.top(), region.right(), region.bottom()), scale)
            if key == previous:
                continue
            if primary:
                self._detail_key, self._detail_busy = key, True
            else:
                self._other_detail_keys[page_index] = key
                self._other_detail_pending.add(page_index)
            generation = view.layout_generation
            stale = lambda i=page_index, k=key, g=generation: (self._page_detail_key(i) != k
                    or view.layout_generation != g or self._in_arrange())
            if entry is not None:
                self._reading_cache.request(entry, (generation, page_index, key), self.detail_signals,
                                            stale, self.rendering.generation, 60)
            else:
                self.rendering.request(self.ws.pages[page_index], None, (generation, page_index, key), self.detail_signals,
                    lambda s=stale: s() or self._scrolling, 10, region=(key[3], key[4]))
        self._update_render_progress()

    def _on_detail_preview(self, key: tuple, result) -> None:
        cache_miss = isinstance(result, RenderResult) and result.error == 'cache_miss'
        if isinstance(result, RenderResult):
            if result.generation != self.rendering.generation:
                return
            if result.cancelled and self.rendering.has_request(self.detail_signals, key):
                return
            result = result.value
        generation, index, page_key = key
        if (self.preview_view.layout_generation != generation or self._page_detail_key(index) != page_key
                or self._layout_pages is not self.ws.pages):
            return
        primary = index == self.preview_view.active_page
        if primary:
            self._detail_busy = False
        else:
            self._other_detail_pending.discard(index)
        if result is not None:
            image, position, scale = result
            area = (position[0], position[1], position[0] + image.width() / scale,
                    position[1] + image.height() / scale)
            width, height = self.store.page_size(self.ws.pages[index])
            tolerance = 1 / scale
            if (area[0] <= tolerance and area[1] <= tolerance
                    and area[2] >= width - tolerance and area[3] >= height - tolerance
                    and native_width_matches(image.width(), self._preview_render_width(index))):
                self._cache_page_image(page_key[:3], image, preferred_width=self._preview_render_width(index))
            else:
                self._reading_cache.put_detail(page_key[:3], area, page_key[4], result)
            self.preview_view.set_detail(image, position, scale, index)
        else:
            if primary:
                self._detail_key = None
            else:
                self._other_detail_keys.pop(index, None)
            if cache_miss and not self._scrolling:
                self._detail_timer.start()
        self._update_render_progress()

    def _note_render_busy(self) -> None:
        self._update_render_progress()

    def _render_busy_message(self) -> str:
        if self._opening_paths and not self.ws.pages:
            return tr('正在打开 PDF')
        if not self.ws.pages:
            return ""
        if self._in_arrange():
            view = self.arrange_view
            if any(view.visualRect(self.model.index(row)).intersects(view.viewport().rect())
                   for key in self.model.inflight for row in self.model._rows_by_key.get(key, ())):
                return tr('正在生成缩略图')
            return ""
        index = self.ws.preview_index()
        if index is None:
            return ""
        key = self.ws.pages[index].render_key
        if ((self._preview_busy and self._preview_key is not None and self._preview_key[:3] == key)
                or (self._detail_busy and self._detail_key is not None and self._detail_key[:3] == key)):
            return tr('正在渲染页面')
        if self.preview_view.spread:
            visible = set(self.preview_view.visible_pages(
                self.preview_view.mapToScene(self.preview_view.viewport().rect()).boundingRect()))
            if (self._other_detail_pending & visible or any(k[0] == self.preview_view.layout_generation
                    and k[1] in visible for k in self._neighbor_pending)):
                return tr('正在渲染页面')
        return ""

    def _update_render_progress(self) -> None:
        message = self._render_busy_message()
        if message:
            self.render_label.setText(message)
            self._render_hide_timer.stop()
            if self.render_label.isHidden() and not self._render_show_timer.isActive():
                self._render_show_timer.start()
            if self._in_arrange() and not self._render_status_timer.isActive():
                self._render_status_timer.start()
        else:
            self._render_show_timer.stop()
            self._render_status_timer.stop()
            if not self.render_label.isHidden() and not self._render_hide_timer.isActive():
                self._render_hide_timer.start()

    def _show_render_progress(self) -> None:
        if self._render_busy_message():
            self.render_label.show()
            self.render_progress.show()
        else:
            self._update_render_progress()

    def _hide_render_progress(self) -> None:
        if self._render_busy_message():
            self._update_render_progress()
        else:
            self.render_label.hide()
            self.render_progress.hide()

    def _show_preview_image(self) -> None:
        if self._preview_image is None or self._preview_image.isNull():
            return
        pix = QPixmap.fromImage(self._preview_image)
        index = self.ws.preview_index()
        if index is None:
            return
        self.preview_view.set_photo(pix, max(self.devicePixelRatioF(), 1.0), self.store.page_size(self.ws.pages[index]))
        page = self.ws.pages[index]
        self.preview_view.set_note_markers(index, self.store.cached_note_markers(page))
        self._shown_page = (page.page_id, page.rotation)
        self._preparation_timer.start()
        mark("first_page_ready")
        self._apply_view_zoom()
        if not self._scrolling:
            self._detail_timer.start()

    def _first_readable_painted(self, key):
        self._readable_paint_pending = False
        index = self.ws.preview_index()
        if (self._preview_image is None or index is None or getattr(self, '_closing', False)
                or self.ws.pages[index].render_key != key):
            return
        source_id = self.ws.pages[index].source_id
        self._readable_sources.add(source_id)
        self._readable_painted = True
        mark('first_readable_painted')
        mark('document_readable_painted', request_id=int(source_id))
        self._set_tools_visible(self.act_tools.isChecked())

    def _prepare_visible_page(self):
        index = self.ws.preview_index()
        if index is None or getattr(self, '_closing', False):
            return
        view = self.preview_view
        visible = view.mapToScene(view.viewport().rect()).boundingRect()
        tasks = [('metadata', i, 8) for i in view.visible_pages(visible)]
        tasks.append(('safety', index, 4))
        for kind, page_index, priority in tasks:
            if not 0 <= page_index < len(self.ws.pages):
                continue
            ref = self.ws.pages[page_index]
            if kind == 'metadata' and self.store.cached_annotations(ref) is not None:
                continue
            if kind == 'safety' and self.store._source(ref.source_id).safety.signature != 'pending':
                continue
            key = (kind, *ref.render_key)
            self.rendering.request(ref, None, key, self._preparation_signals,
                lambda r=ref, i=page_index: (i >= len(self.ws.pages)
                    or self.ws.pages[i].render_key != r.render_key),
                priority, kind=kind)

    def _on_prepared(self, key, result):
        if (result.generation != self.rendering.generation or result.cancelled
                or result.error or getattr(self, '_closing', False)):
            return
        if key[0] == 'metadata':
            for index in self.model._rows_by_key.get(key[1:], ()):
                self.preview_view.set_note_markers(index, result.value['note_rects'])
            self.preview_view.viewport().update()
            mark('document_metadata_ready', request_id=int(key[1].split(':', 1)[0]))
            return
        index = self.ws.preview_index()
        if index is None or self.ws.pages[index].render_key != key[1:]:
            return
        if result.value:
            self._sync_controls()
            self.statusBar().showMessage(self._status_line())
            mark('document_protection_ready')
        else:
            self._preparation_timer.start()

    def _zoom_animation_running(self) -> bool:
        return self._zoom_animation.state() == QVariantAnimation.State.Running

    def _scene_anchor_at(self, viewport_anchor: QPointF) -> QPointF:
        view = self.preview_view
        inv, invertible = view.viewportTransform().inverted()
        return inv.map(viewport_anchor) if invertible else view.mapToScene(viewport_anchor.toPoint())

    def _zoom_center_for_anchor(self, scene_anchor: QPointF, viewport_anchor: QPointF, factor: float) -> QPointF:
        viewport = self.preview_view.viewport()
        viewport_center = QPointF(viewport.width() / 2.0, viewport.height() / 2.0)
        return scene_anchor - (viewport_anchor - viewport_center) / max(factor, 0.001)

    def _apply_pending_anchor_pin(self, scene_anchor: QPointF, viewport_anchor: QPointF,
                                  factor: float, generation: int) -> None:
        if self._closing or self._zoom_animation_running():
            return
        view = self.preview_view
        if view.layout_generation != generation or abs(view.transform().m11() - factor) > 0.0001:
            return
        updating = self._reader_updating
        self._applying_zoom = self._reader_updating = True
        try:
            self._pin_scene_anchor(scene_anchor, viewport_anchor)
            view.view_changed.emit()
        finally:
            self._reader_updating = updating
            self._applying_zoom = False

    def _clear_pending_anchor_pin(self, token: tuple) -> None:
        if self._pending_anchor_pin == token:
            self._pending_anchor_pin = None

    def _pin_scene_anchor(self, scene_anchor: QPointF, viewport_anchor: QPointF) -> None:
        """按实际视口坐标精确微调滚动条，消除 centerOn 取整与滚动条显隐引起的跳变。"""
        view = self.preview_view
        h = view.horizontalScrollBar()
        v = view.verticalScrollBar()
        rtl = view.isRightToLeft()
        for _ in range(2):
            mapped = view.viewportTransform().map(scene_anchor)
            dx = mapped.x() - viewport_anchor.x()
            dy = mapped.y() - viewport_anchor.y()
            if abs(dx) <= 0.5 and abs(dy) <= 0.5:
                break
            if h.maximum() > h.minimum():
                h.setValue(h.value() + (-round(dx) if rtl else round(dx)))
            if v.maximum() > v.minimum():
                v.setValue(v.value() + round(dy))

    def _custom_padding_for_anchor(self, content: QRectF, scene_anchor: QPointF,
                                   viewport_anchor: QPointF, factor: float) -> tuple[float, float]:
        """计算光标锚点缩放所需的画布余量（像素），避免低倍率下因无滚动余量退化为图纸中心缩放。"""
        viewport = self.preview_view.viewport()
        vp_w = max(1.0, float(viewport.width()))
        vp_h = max(1.0, float(viewport.height()))
        safe_factor = max(factor, 0.001)
        need_left = scene_anchor.x() - viewport_anchor.x() / safe_factor
        need_right = scene_anchor.x() + (vp_w - viewport_anchor.x()) / safe_factor
        need_top = scene_anchor.y() - viewport_anchor.y() / safe_factor
        need_bottom = scene_anchor.y() + (vp_h - viewport_anchor.y()) / safe_factor
        req_x = max(0.0, (content.left() - need_left) * safe_factor, (need_right - content.right()) * safe_factor)
        req_y = max(0.0, (content.top() - need_top) * safe_factor, (need_bottom - content.bottom()) * safe_factor)
        pad_x = min(vp_w * 0.5, max(10.0, req_x + 4.0)) if req_x > 10.0 else 0.0
        pad_y = min(vp_h * 0.5, max(12.0, req_y + 4.0)) if req_y > 12.0 else 0.0
        return (pad_x, pad_y)

    def _animate_view_zoom(self, value) -> None:
        if not self._zoom_animation_running() or self._closing:
            return
        interaction = self.reader_interaction
        if interaction.busy_gesture(buttons=False) or interaction.origin is not None:
            # 落笔、框选或拖动后冻结当前比例，避免内容继续移离鼠标。
            self._zoom = self.preview_view.transform().m11() / PDF_LOGICAL_SCALE
            self._set_zoom_mode('custom')
            return
        animation = self._zoom_animation
        factor = math.exp(value)
        anchor = self._zoom_anchor
        center = None
        if anchor is None:
            progress = (value - animation.startValue()) / (animation.endValue() - animation.startValue())
            center = self._zoom_start_center + (self._zoom_end_center - self._zoom_start_center) * progress
        updating = self._reader_updating
        self._applying_zoom = self._reader_updating = True
        try:
            view = self.preview_view
            view.setTransform(QTransform.fromScale(factor, factor))
            if anchor is not None:
                center = self._zoom_center_for_anchor(anchor[0], anchor[1], factor)
                view.centerOn(center)
                self._pin_scene_anchor(anchor[0], anchor[1])
            else:
                view.centerOn(center)
            view.view_changed.emit()
        finally:
            self._reader_updating = updating
            self._applying_zoom = False

    def _finish_zoom_animation(self) -> None:
        if self._closing:
            return
        self._zoom_anchor = None
        self._apply_view_zoom()
        self.preview_view.view_changed.emit()
        self._detail_timer.start()

    def _apply_view_zoom(self, *, animate=False, anchor: QPointF | None = None) -> None:
        view = self.preview_view
        index = self.ws.preview_index()
        if (getattr(self, '_applying_zoom', False) or index is None
                or not 0 <= index < len(view.page_rects)):
            return
        factor = self._reading_scale(index)
        context = (id(self.ws), view.layout_generation, index, self._zoom_mode, factor)
        if self._zoom_animation_running() and self._zoom_animation_context == context and not animate:
            return  # 新清晰图到达时换图，不打断当前缩放。
        self._zoom_animation.stop()
        self._zoom_anchor = None
        self._applying_zoom = True
        updating = self._reader_updating
        self._reader_updating = True
        try:
            mode = self._zoom_mode
            zoom_anchor = None
            if anchor is not None and mode == 'custom':
                anchor_point = QPointF(anchor)
                zoom_anchor = (self._scene_anchor_at(anchor_point), anchor_point)
            one_page = len(view.page_rects) == 1
            one_page_fit = mode == 'page' and one_page
            one_page_width = mode == 'width' and one_page
            # 连续双页按整份布局适宽，跨组刷新预览时不改变缩放与横向范围。
            rect = view._scene.sceneRect() if view.spread and mode == 'width' else view.spread_rect(index)
            want_hpol = (Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                if view.borderless or one_page_fit or one_page_width or (view.spread and mode in ('page', 'width'))
                else Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            if view.horizontalScrollBarPolicy() != want_hpol:
                view.setHorizontalScrollBarPolicy(want_hpol)
            want_vpol = (Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                if view.borderless or one_page_fit else Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            if view.verticalScrollBarPolicy() != want_vpol:
                view.setVerticalScrollBarPolicy(want_vpol)
            factor = self._reading_scale(index)
            if mode in ('width', 'page'):
                self._zoom = factor / PDF_LOGICAL_SCALE
            view.fit_page = mode == 'page'
            view.update_page_visibility()
            self.zoom_label.setText(f"{self._zoom * 100:.0f}%")
            if not self.reading_zoom_actions[mode].isChecked():
                self.reading_zoom_actions[mode].setChecked(True)
            self._sync_reading_view_toolbar()
            self.reading_orb.sync()
            vp = view.viewport()
            center = self._scene_anchor_at(QPointF(vp.width() / 2.0, vp.height() / 2.0))
            bounds = view._scene.sceneRect()
            if view.spread and mode in ('page', 'width'):
                bounds = QRectF(rect.left(), bounds.top(), rect.width(), bounds.height())
            # 留出取整余量，避免“刚好适宽”也出现横向滚动条。
            horizontal_padding = 10.0
            # 单页完整显示由视图居中；按视口高度反算留白会让场景始终比视口高 4 像素。
            vertical_padding = 10.0 if one_page_fit else 12.0
            if mode == 'page' and not one_page_fit:
                fit_height = rect.height() if view.spread else view.fit_page_size[1]
                vertical_padding = max(vertical_padding, (view.viewport().height() - fit_height * factor) / 2 + 2)
            elif mode == 'custom':
                padding_key = (id(self.ws), view.layout_generation)
                if self._custom_zoom_padding_key != padding_key:
                    self._custom_zoom_padding = (0.0, 0.0)
                    self._custom_zoom_padding_key = padding_key
                if zoom_anchor is not None:
                    self._custom_zoom_padding = self._custom_padding_for_anchor(
                        bounds, zoom_anchor[0], zoom_anchor[1], factor
                    )
                elif abs(view.transform().m11() - factor) > 0.00001:
                    # 同模式下执行无锚点缩放（如工具栏加减）时清空上次光标余量，避免残留多余空白区；
                    # 倍率未变（如滚动条触发的延迟刷新）则保留余量，防止画面被拽回中心。
                    self._custom_zoom_padding = (0.0, 0.0)
                pad_x, pad_y = self._custom_zoom_padding
                horizontal_padding = max(horizontal_padding, pad_x)
                vertical_padding = max(vertical_padding, pad_y)
            else:
                self._custom_zoom_padding = (0.0, 0.0)
                self._custom_zoom_padding_key = None
            horizontal_padding /= max(factor, .001)
            vertical_padding /= max(factor, .001)
            bounds = bounds.adjusted(-horizontal_padding, -vertical_padding,
                                     horizontal_padding, vertical_padding)
            bounds_changed = view.sceneRect() != bounds
            keep_center = self._scroll_navigation or self.reader_interaction.busy_gesture()
            if abs(view.transform().m11() - factor) <= 0.00001:
                if bounds_changed:
                    with QSignalBlocker(view):
                        view.setSceneRect(bounds)
                        QCoreApplication.sendPostedEvents(view, QEvent.Type.MetaCall)
                        if zoom_anchor is not None:
                            view.centerOn(self._zoom_center_for_anchor(zoom_anchor[0], zoom_anchor[1], factor))
                            self._pin_scene_anchor(zoom_anchor[0], zoom_anchor[1])
                        else:
                            view.centerOn(rect.center() if mode == 'page' and not keep_center else center)
                    view.view_changed.emit()
                return
            view.clear_detail()
            self._invalidate_detail_requests()
            duration = (min(160, self.immersive._animation_duration())
                        if animate and view.isVisible() and not self.reader_interaction.busy_gesture(buttons=False) else 0)
            if duration > 0:
                self._detail_timer.stop()
                self._zoom_anchor = zoom_anchor
                self._zoom_start_center = center
                self._zoom_end_center = rect.center() if mode == 'page' and not keep_center else center
                if mode == 'width':
                    self._zoom_end_center = QPointF(rect.center().x(), rect.top() + view.viewport().height() / factor / 2 - 4)
                if bounds_changed:
                    with QSignalBlocker(view):
                        view.setSceneRect(bounds)
                        if zoom_anchor is not None:
                            view.centerOn(self._zoom_center_for_anchor(zoom_anchor[0], zoom_anchor[1], view.transform().m11()))
                            self._pin_scene_anchor(zoom_anchor[0], zoom_anchor[1])
                    view.view_changed.emit()
                self._zoom_animation_context = (id(self.ws), view.layout_generation, index, mode, factor)
                self._zoom_animation.setDuration(duration)
                # 对数插值让大跨度缩放也按相近的视觉速度变化。
                self._zoom_animation.setStartValue(math.log(view.transform().m11()))
                self._zoom_animation.setEndValue(math.log(factor))
                self._zoom_animation.start()
                return
            with QSignalBlocker(view):
                if bounds_changed:
                    view.setSceneRect(bounds)
                view.setTransform(QTransform.fromScale(factor, factor))
                # 同步派发 QAbstractScrollArea 队列中的滚动条显隐 MetaCall，
                # 让 viewport 尺寸在 centerOn 与锚点校准前即刻稳定，消除滚动条显隐造成的 4px 跳动。
                QCoreApplication.sendPostedEvents(view, QEvent.Type.MetaCall)
                if zoom_anchor is not None:
                    view.centerOn(self._zoom_center_for_anchor(zoom_anchor[0], zoom_anchor[1], factor))
                    self._pin_scene_anchor(zoom_anchor[0], zoom_anchor[1])
                    # 滚动条显隐触发的 viewport Resize 可能晚于下一拍到达，保留 180ms 窗口兜底补偿并在超时后清理。
                    token = (zoom_anchor[0], zoom_anchor[1], factor, view.layout_generation, time.monotonic() + 0.18)
                    self._pending_anchor_pin = token
                    QTimer.singleShot(200, lambda t=token: self._clear_pending_anchor_pin(t))
                else:
                    self._pending_anchor_pin = None
                    view.centerOn(rect.center() if mode == 'page' and not keep_center else center)
            view.view_changed.emit()
        finally:
            self._reader_updating = updating
            self._applying_zoom = False
        if not self._scrolling:
            self._detail_timer.start()

    def rotate(self, delta: int) -> None:
        if not self._allow_operation("modify"):
            return
        if not self.ws.target_indices():
            self.statusBar().showMessage(tr('请先选择页面'))
            return
        self.ws.rotate(delta)

    def undo_action_trigger(self):
        if self.ws.undo_stack.undoText() == '删除页面':
            self.undo_action.trigger()

    def delete_pages(self) -> None:
        if not self._allow_operation("modify"):
            return
        if not self.ws.target_indices():
            self.statusBar().showMessage(tr('请先选择页面'))
            return
        if len(self.ws.target_indices()) == len(self.ws.pages):
            self.statusBar().showMessage(tr('至少保留 1 页才能保存。'), 4000)
            return
        self.ws.delete_selected()

    def confirm_leave(self) -> bool:
        if self._saving or self._confirming_leave:
            return False
        self._confirming_leave = True
        try:
            if hasattr(self, 'outline_panel'):
                self.outline_panel.finish_name_edit()
            tools = getattr(self, "annotation_tools", None)
            if tools is not None and not tools.finish_text_box():
                return False
            if not self.ws.dirty:
                return True
            box = QMessageBox(self)
            box.setWindowTitle(tr('未保存的更改'))
            box.setText(tr('当前工作区有未保存的更改。'))
            box.setInformativeText(tr('关闭或打开其他文件前，选择是否写入当前文档。'))
            save_btn = box.addButton(tr('保存'), QMessageBox.ButtonRole.AcceptRole)
            discard_btn = box.addButton(tr('不保存'), QMessageBox.ButtonRole.DestructiveRole)
            cancel = box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(save_btn)
            box.setEscapeButton(cancel)
            box.exec()
            clicked = box.clickedButton()
            box.deleteLater()
            if clicked is save_btn:
                return self.save()
            return clicked is discard_btn
        finally:
            self._confirming_leave = False

    def _register_workspace(self, ws: Workspace) -> None:
        self.undo_group.addStack(ws.undo_stack)
        ws.undo_stack.indexChanged.connect(self._schedule_undo_refresh)

    def _open_prepared_tab(self, ws, layout, zoom):
        """A pending text edit can veto activation. Roll back the whole new tab."""
        self._register_workspace(ws)
        tab = _DocumentTab(ws=ws, reading_layout=layout, zoom_mode=zoom)
        self._tabs.append(tab)
        if self._activate_tab(tab.tab_id):
            return True
        self._tabs.remove(tab)
        self.undo_group.removeStack(ws.undo_stack)
        self._release_unused_docs()
        return False

    @pyqtSlot()
    def _schedule_undo_refresh(self):
        if not self._closing:
            self._undo_refresh_timer.start()

    def _refresh_after_reorder(self):
        self._undo_refresh_timer.stop()
        self.refresh()

    def _live_render_keys(self) -> set[tuple]:
        keys: set[tuple] = set()
        for tab in getattr(self, "_tabs", ()):
            for page in tab.ws.pages:
                keys.add(page.render_key)
        for page in self.ws.pages:
            keys.add(page.render_key)
        return keys

    def _get_tab(self, tab_id: int) -> _DocumentTab | None:
        for tab in self._tabs:
            if tab.tab_id == tab_id:
                return tab
        return None

    def _active_tab(self) -> _DocumentTab | None:
        tab = self._get_tab(self._active_tab_id)
        if tab is not None and tab.ws is not self.ws:
            # 某些单测直接替换 window.ws 时同步回当前标签页引用
            tab.ws = self.ws
            self.model.ws = self.ws
        return tab

    def _sync_tab_bar(self) -> None:
        tab = self._active_tab()
        if tab is not None and hasattr(self, "tab_bar"):
            self.tab_bar.sync_tabs(self._tabs, self._active_tab_id)
            can_merge = sum(is_pdf_workspace(tab.ws) for tab in self._tabs) >= 2
            changed = self.merge_open_action.isEnabled() != can_merge
            self.merge_open_action.setEnabled(can_merge)
            if changed:
                self._file_tools.updateGeometry()
                self._fit_workbench()
            if hasattr(self, 'immersive') and (self.immersive.fullscreen or self.immersive.borderless):
                self.tab_bar.hide()

    def _save_current_tab_state(self) -> None:
        cur = self._active_tab()
        if cur is None:
            return
        if self._zoom_animation_running():
            self._zoom_animation.setCurrentTime(self._zoom_animation.duration())
        cur.zoom = self._zoom
        cur.zoom_mode = self._zoom_mode
        cur.reading_layout = self._reading_layout
        cur.arrange_zoom = self._arrange_zoom
        cur.sidebar_thumb_width = self._sidebar_thumb_w
        if hasattr(self, "preview_view"):
            view = self.preview_view
            cur.scroll_position = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())
        self._remember_reading_state()

    def _allow_document_switch(self) -> bool:
        if getattr(self, '_workflow_waiting', False):
            return False
        if self._saving:
            self.statusBar().showMessage(tr('正在保存，请在保存结束后切换或打开文档。'), 5000)
            return False
        return True

    def activate_tab(self, tab_id: int) -> bool:
        return self._allow_document_switch() and self._activate_tab(tab_id)

    def _activate_tab(self, tab_id: int) -> bool:
        target = self._get_tab(tab_id)
        if target is None:
            return False
        if tab_id == self._active_tab_id and self.ws is target.ws:
            self._sync_tab_bar()
            return True
        if hasattr(self, 'outline_panel'):
            self.outline_panel.finish_name_edit()
        tools = getattr(self, "annotation_tools", None)
        if tools is not None and not tools.finish_text_box():
            return False
        self._save_current_tab_state()
        self.search_bar.cancel()
        self._reading_timer.stop()
        self._reading_settle_timer.stop()
        self._preview_timer.stop()
        self._view_zoom_timer.stop()
        self._zoom_animation.stop()
        self._detail_timer.stop()
        self.arrange_view._drop_fade.stop()
        self._neighbor_pending.clear()
        self._invalidate_detail_requests()
        self._preview_key = None
        self._preview_image = None
        self._shown_page = None
        self._active_tab_id = target.tab_id
        self.ws = target.ws
        self.model.ws = target.ws
        self.undo_group.setActiveStack(target.ws.undo_stack)
        self._zoom = target.zoom
        self._zoom_mode = target.zoom_mode
        if target.zoom_mode in self.reading_zoom_actions:
            self.reading_zoom_actions[target.zoom_mode].setChecked(True)
        self._reading_layout = target.reading_layout
        if target.reading_layout in self.reading_layout_actions:
            self.reading_layout_actions[target.reading_layout].setChecked(True)
        self._arrange_zoom = target.arrange_zoom
        self.arrange_zoom_label.setText(f"{int(round(self._arrange_zoom * 100))}%")
        self._sidebar_thumb_w = target.sidebar_thumb_width or self._saved_sidebar_thumb_width()
        self.refresh()
        if target.scroll_position is not None and target.ws.pages:
            x, y = target.scroll_position
            self.preview_view.horizontalScrollBar().setValue(x)
            self.preview_view.verticalScrollBar().setValue(y)
        elif target.ws.preview_index() is not None:
            self.preview_view.jump_to_page(target.ws.preview_index())
        if not self.store.is_temporary_source(target.ws.path):
            self.reading_history.touch(target.ws.path)
        return True

    def step_tab(self, delta: int) -> None:
        if len(self._tabs) <= 1:
            return
        ids = [tab.tab_id for tab in self._tabs]
        try:
            cur_idx = ids.index(self._active_tab_id)
        except ValueError:
            cur_idx = 0
        next_idx = (cur_idx + delta) % len(ids)
        self.activate_tab(ids[next_idx])

    def _confirm_leave_all_tabs(self) -> bool:
        tools = getattr(self, 'annotation_tools', None)
        if tools is not None and not tools.confirm_leave_note():
            return False
        if not self.confirm_leave():
            return False
        for tab in list(self._tabs):
            if tab.tab_id != self._active_tab_id and tab.ws.dirty:
                if not self.activate_tab(tab.tab_id):
                    return False
                if not self.confirm_leave():
                    return False
        return True

    def close_tab(self, tab_id: int) -> bool:
        if self._saving or self._confirming_leave or getattr(self, "_task_dialog", None) is not None:
            return False
        if getattr(self, "_conv_thread", None) is not None:
            self.statusBar().showMessage(tr('请结束或取消转换后再关闭当前文件'), 5000)
            return False
        tab = self._get_tab(tab_id)
        if tab is None:
            return False
        tools = getattr(self, 'annotation_tools', None)
        if tools is not None and not tools.confirm_leave_note(tab.ws):
            return False
        if tab_id == self._active_tab_id or tab.ws.dirty:
            if self._active_tab_id != tab_id and not self.activate_tab(tab_id):
                return False
            if not self.confirm_leave():
                return False
        if tools is not None:
            tools.discard_note_for(tab.ws)
        if tab_id == self._active_tab_id:
            self._save_current_tab_state()
        if len(self._tabs) <= 1:
            self.search_bar.cancel()
            self._reading_timer.stop()
            self._reading_settle_timer.stop()
            self._preview_timer.stop()
            self._view_zoom_timer.stop()
            self._zoom_animation.stop()
            self._detail_timer.stop()
            self.arrange_view._drop_fade.stop()
            if hasattr(self, "annotation_tools"):
                self.annotation_tools.deactivate()
            self.ws.reset()
            tab.zoom = 1.0
            tab.zoom_mode = "page"
            tab.reading_layout = "single"
            tab.arrange_zoom = 1.0
            tab.sidebar_thumb_width = 0
            self._sidebar_thumb_w = self._saved_sidebar_thumb_width()
            tab.scroll_position = None
            self.refresh()
            self.stack.setCurrentIndex(0)
            self._release_unused_docs()
            if self.preview_empty is not None:
                self.welcome_open.setFocus()
            self.statusBar().showMessage(tr('已关闭当前文件，返回首页'), 5000)
            return True

        idx = self._tabs.index(tab)
        neighbor = self._tabs[idx - 1] if idx > 0 else self._tabs[1]
        self.undo_group.removeStack(tab.ws.undo_stack)
        self._tabs.remove(tab)
        if tab_id == self._active_tab_id:
            self.activate_tab(neighbor.tab_id)
        else:
            self._sync_tab_bar()
        self._release_unused_docs()
        self.statusBar().showMessage(tr('已关闭标签页'), 4000)
        return True

    def close_current_file(self) -> None:
        self.close_tab(self._active_tab_id)

    def open_files(self) -> None:
        if not self._allow_document_switch():
            return
        paths, _ = QFileDialog.getOpenFileNames(self, tr('打开 PDF / OFD / 图片'), "",
            tr('PDF / OFD / 图片 (*.pdf *.ofd *.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff)'))
        if paths:
            self.open_files_in_tabs(paths)

    def open_files_in_tabs(self, paths: list[str], *, temporary=None) -> bool:
        return self._allow_document_switch() and self._open_files_in_tabs(paths, temporary=temporary)

    def _open_files_in_tabs(self, paths: list[str], *, temporary=None) -> bool:
        valid_paths = [os.path.abspath(p) for p in paths if p and (p.lower().endswith((".pdf", ".ofd")) or _is_image_path(p))]
        if not valid_paths:
            return False
        if any(_is_image_path(path) for path in valid_paths):
            return self._open_image_document(valid_paths)
        opened_any = False
        for index, path in enumerate(valid_paths, start=1):
            norm = os.path.normcase(path)
            existing = next(
                (
                    t
                    for t in self._tabs
                    if t.ws.path and os.path.normcase(os.path.abspath(t.ws.path)) == norm
                ),
                None,
            )
            if existing is not None:
                if not self._activate_tab(existing.tab_id):
                    break
                if self.store.has_external_change(path):
                    tools = getattr(self, 'annotation_tools', None)
                    if tools is not None and not tools.finish_text_box():
                        break
                    if self.ws.dirty:
                        self.statusBar().showMessage(
                            tr('磁盘文件已有变化；当前标签保留未保存修改。请先另存副本，再关闭并重新打开文件。'), 10000)
                    else:
                        pages = self._try_load(path, index, len(valid_paths), defer_safety=True)
                        if pages is None:
                            self._release_unused_docs()
                            break
                        page_index = min(self.ws.preview_index() or 0, len(pages) - 1)
                        self.ws.open_replace(pages, path)
                        self.refresh()
                        self.go_to_page(page_index + 1)
                        self.statusBar().showMessage(tr('已重新读取磁盘上的最新文件'), 5000)
                if not self.store.is_temporary_source(path):
                    self.reading_history.touch(path)
                opened_any = True
                continue
            state = self.reading_history.find(path)
            pages = self._try_load(path, index, len(valid_paths), defer_safety=True)
            if pages is None:
                self._release_unused_docs()
                break
            if temporary is not None:
                self.store.own_temporary_source(pages[0], temporary)
            cur_tab = self._active_tab()
            if cur_tab is not None and not self.ws.pages and not self.ws.dirty and not self.ws.path:
                self.ws.reset()
                self._reading_layout, self._zoom_mode = self._default_reading_view()
                self.ws.open_replace(pages, path)
                self.refresh()
                opened_any = True
            else:
                ws = Workspace()
                ws.open_replace(pages, path)
                if not self._open_prepared_tab(ws, *self._default_reading_view()):
                    break
                opened_any = True
            if temporary is None:
                self.reading_history.touch(path)
            if state is not None:
                self._restore_reading_position(path, state)
        self._release_unused_docs()
        self._sync_tab_bar()
        return opened_any

    def _open_image_document(self, paths):
        batches = self._load_file_batches(paths)
        if batches is None:
            return False
        incoming = []
        for path, pages in batches:
            reason = self.store.operation_reason(pages, 'modify')
            if reason:
                self._warn_merge_readonly(path, reason)
                self._release_unused_docs()
                return False
            incoming.extend(pages)
        # Prepare the new document before switching. A pending text edit can
        # veto activation, in which case the current workspace must stay intact.
        ws = Workspace() if self.ws.pages or self.ws.dirty or self.ws.path else self.ws
        ws.insert_pages(incoming, at_index=0)
        ws.select_index(0)
        layout, zoom = self._default_reading_view()
        if ws is self.ws:
            self._reading_layout, self._zoom_mode = layout, zoom
            self.refresh()
        elif not self._open_prepared_tab(ws, layout, zoom):
            return False
        self.statusBar().showMessage(tr('图片已作为页面加入；可继续拖入 PDF 或图片，保存时另存 PDF。'), 6500)
        return True

    def insert_dropped_files(
        self,
        paths: list[str],
        *,
        at_index: int | None = None,
        target_view: PageListView | None = None,
        open_empty_in_tabs: bool = True,
        signed_merge: bool = False,
    ) -> bool:
        valid_paths = [os.path.abspath(p) for p in paths if p and (p.lower().endswith((".pdf", ".ofd")) or _is_image_path(p))]
        if not valid_paths:
            return False
        if not self.ws.pages and open_empty_in_tabs:
            return self.open_files_in_tabs(valid_paths)
        if not self._allow_operation("modify"):
            return False
        base_pos = len(self.ws.pages) if at_index is None else max(0, min(at_index, len(self.ws.pages)))
        target_workspace,before=self.ws,tuple(self.ws.pages)
        batches = self._load_file_batches(valid_paths)
        if batches is None:
            return False
        if self.ws is not target_workspace or tuple(self.ws.pages)!=before:
            self._release_unused_docs()
            self.statusBar().showMessage(tr('工作区已改变，请重新选择插入位置。'),5000)
            return False
        if signed_merge and (self.store.has_signed_pages(before) or any(
                self.store.has_signed_pages(pages) for _, pages in batches)):
            return self._merge_file_batches(batches, include_current=True)
        incoming = []
        for path, pages in batches:
            reason = self.store.operation_reason(pages, 'modify')
            if reason:
                self._warn_merge_readonly(path, reason)
                self._release_unused_docs()
                return False
            incoming.extend(pages)
        return self.insert_prepared_pages(incoming,at_index=base_pos,target_view=target_view)

    def insert_prepared_pages(self,incoming,*,at_index=None,target_view=None):
        if not incoming or self.ws.pages and not self._allow_operation('modify'):
            return False
        base_pos=len(self.ws.pages) if at_index is None else max(0,min(at_index,len(self.ws.pages)))
        incoming_outline = self.store.outline_entries(incoming, group_sources=True) if self.ws.outline is not None else None
        self.ws.insert_pages(incoming, at_index=base_pos, outline=incoming_outline)
        inserted_count = len(incoming)
        if inserted_count > 0:
            inserted_range = list(range(base_pos, base_pos + inserted_count))
            self.ws.set_selection(inserted_range, current=base_pos)
            self.refresh()
            self._sync_selection()
            view = target_view or (self.arrange_view if self._in_arrange() else self.left_view)
            view.scrollTo(self.model.index(base_pos, 0))
            view._show_landing(base_pos)
            self.statusBar().showMessage(self.shortcut_manager.hint('edit.undo', tr('已插入 {p0} 页 · 可拖动调整顺序或撤销', p0=f'{inserted_count}')), 4000)
            return True
        return False

    def _handle_review_paste(self, obj, event):
        tools = getattr(self, 'annotation_tools', None)
        if (tools is None or not tools.isVisible() or not isinstance(obj, QWidget) or obj.window() is not self
                or QApplication.activePopupWidget() or QApplication.activeModalWidget()
                or not self.shortcut_manager.matches('edit.paste_pages', event)):
            return False
        from app.shortcuts import keep_native_text_input
        if keep_native_text_input(event):
            return False
        event.accept()
        if event.type() == QEvent.Type.KeyPress:
            self.paste_pages(from_review=True)
        return True

    def paste_pages(self,checked=False,*,at_index=None,target_view=None,from_review=False):
        if self._saving or getattr(self,'_task_dialog',None) is not None:
            self.statusBar().showMessage(tr('请等待当前任务结束后再粘贴页面。'),5000)
            return False
        try:
            from app.pageclipboard import PageToken, read_pages
            if from_review:
                paths, image = read_pages()
                if isinstance(image, QImage):
                    return self.image_tools.paste_image(image, immediate=True)
            if self.ws.pages and not self._allow_operation('modify'):
                return False
            if target_view is None:
                focus=QApplication.focusWidget()
                target_view=next((view for view in (self.left_view,self.arrange_view)
                                  if focus is view or focus is not None and view.isAncestorOf(focus)),None)
                target_view=target_view or (self.arrange_view if self._in_arrange() else self.left_view)
            if at_index is None:
                at_index=target_view.paste_gap()
                if at_index is None:
                    selected=self.ws.target_indices()
                    at_index=max(selected)+1 if selected else len(self.ws.pages)
            count=len(self.ws.pages)
            if not from_review:
                paths, image = read_pages()
            if isinstance(image,PageToken):
                copied=getattr(self,'_page_copy',None)
                if copied is None or copied.token!=image.token:
                    raise ValueError('页面复制记录已失效，请在当前窗口重新复制页面。')
                pages=Workspace._unique_pages(copied.pages,copied.pages)
                for operation in ('copy','modify'):
                    self.store.require_operation(pages,operation)
                inserted=self.insert_prepared_pages(pages,at_index=at_index,target_view=target_view)
            elif paths:
                self._page_copy=None
                inserted=self.insert_dropped_files(list(paths),at_index=at_index,target_view=target_view,open_empty_in_tabs=False)
            else:
                self._page_copy=None
                target_workspace,before=self.ws,tuple(self.ws.pages)
                pages=run_operation(self,tr('粘贴图片为页面'),lambda progress,cancel:
                    self.store.load_clipboard_image(image,progress_callback=progress,cancel=cancel),cancellable=True)
                if self.ws is not target_workspace or tuple(self.ws.pages)!=before:
                    self._release_unused_docs()
                    self.statusBar().showMessage(tr('工作区已改变，请重新选择粘贴位置。'),5000)
                    return False
                inserted=self.insert_prepared_pages(pages,at_index=at_index,target_view=target_view)
            if inserted:
                target_view.setFocus()
                self.statusBar().showMessage(self.shortcut_manager.hint('edit.undo', tr('已粘贴 {p0} 页 · 可撤销，原文件保留。', p0=f'{len(self.ws.pages) - count}')),6000)
            else:
                self._release_unused_docs()
            return inserted
        except OperationCancelled:
            self.statusBar().showMessage(tr('粘贴已取消，页面未改变。'),5000)
        except (ValueError,PdfError,OSError) as exc:
            self.statusBar().showMessage(str(exc),6500)
        self._release_unused_docs()
        return False

    def _invalidate_page_copy(self, *_):
        self._page_copy = None
        if not self._closing:
            self._clipboard_cleanup_timer.start(0)

    def _release_clipboard_sources(self):
        if self._closing:
            return
        if (self._saving or self._confirming_leave or self._opening_paths
                or getattr(self, '_task_dialog', None) or QApplication.activeModalWidget()):
            self._clipboard_cleanup_timer.start(150)
            return
        self._release_unused_docs()

    def copy_pages(self,checked=False):
        rows=self.ws.target_indices()
        if not rows or self._saving or getattr(self,'_task_dialog',None) is not None:
            return False
        pages=tuple(self.ws.pages[row] for row in rows)
        try:
            self._finish_document_checks(pages)
            for operation in ('copy','modify'):
                self.store.require_operation(pages,operation)
            from app.pageclipboard import write_pages
            self._page_copy=write_pages(pages,on_replaced=self._invalidate_page_copy)
            self._release_unused_docs()
            self.statusBar().showMessage(self.shortcut_manager.hint('edit.paste_pages', tr('已复制 {p0} 页 · 可粘贴到本文件或其他标签页', p0=f'{len(pages)}')),6500)
            return True
        except (ValueError,PdfError,OSError) as exc:
            self.statusBar().showMessage(str(exc),6500)
            return False

    def insert_pages_from_workspace(
        self,
        source_ws: Workspace,
        sources: list[int],
        *,
        at_index: int | None = None,
        target_view: PageListView | None = None,
    ) -> bool:
        if self._saving or getattr(self, '_task_dialog', None) is not None:
            return False
        if self.ws.pages and not self._allow_operation("modify"):
            return False
        rows = sorted({row for row in sources if 0 <= row < len(source_ws.pages)})
        if not rows:
            return False
        source_pages = [source_ws.pages[row] for row in rows]
        self._finish_document_checks(source_pages)
        reason = (self.store.operation_reason(source_pages, "copy")
                  or self.store.operation_reason(source_pages, "modify"))
        if reason:
            self._warn_merge_readonly(source_ws.path or tr('来源文档'), reason)
            return False
        incoming = Workspace._unique_pages(source_pages, source_pages)
        incoming_outline = (
            self.store.outline_entries(incoming, group_sources=True) if self.ws.outline is not None else None
        )
        base_pos = len(self.ws.pages) if at_index is None else max(0, min(at_index, len(self.ws.pages)))
        self.ws.insert_pages(incoming, at_index=base_pos, outline=incoming_outline)
        inserted_range = list(range(base_pos, base_pos + len(incoming)))
        self.ws.set_selection(inserted_range, current=base_pos)
        self.refresh()
        self._sync_selection()
        view = target_view or (self.arrange_view if self._in_arrange() else self.left_view)
        view.scrollTo(self.model.index(base_pos, 0))
        view._show_landing(base_pos)
        self.statusBar().showMessage(self.shortcut_manager.hint('edit.undo', tr('已复制 {p0} 页 · 可撤销', p0=f'{len(incoming)}')), 4000)
        return True

    def drop_pages_onto_tab(self, target_tab_id: int, source_ws: Workspace, sources: list[int]) -> bool:
        target_tab = self._get_tab(target_tab_id)
        if target_tab is None or target_tab.ws is source_ws:
            return False
        if not self.activate_tab(target_tab_id):
            return False
        return self.insert_pages_from_workspace(source_ws, sources, at_index=len(self.ws.pages))

    def append_files(self, *, initial_paths=None) -> None:
        paths = initial_paths
        if paths is None:
            paths, _ = QFileDialog.getOpenFileNames(self, tr('合并 PDF / 图片'), "",
                tr('PDF / OFD / 图片 (*.pdf *.ofd *.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff)'))
        if paths:
            pdfs_only = all(path.lower().endswith('.pdf') for path in paths)
            if not self.ws.pages and len(paths) > 1 and all(_is_image_path(path) for path in paths):
                self.images_to_pdf(initial_paths=paths)
                return
            workspace, count = self.ws, len(self.ws.pages)
            if self.ws.pages or any(_is_image_path(path) for path in paths):
                self.insert_dropped_files(paths, signed_merge=pdfs_only)
            elif pdfs_only and len(paths) > 1:
                self._ingest(paths, replace=True, signed_merge=True)
            else:
                self._ingest(paths, replace=False)
            if pdfs_only and self.ws is workspace and len(self.ws.pages) > count and (count or len(paths) > 1):
                self.stack.setCurrentIndex(1)

    def order_by_file(self):
        from app.mergeopenui import FileOrderDialog
        if self._saving or getattr(self, '_task_dialog', None) or not self._allow_operation('modify'):
            return
        workspace = self.ws
        before = tuple(workspace.pages)
        groups = {}
        for page in before:
            groups.setdefault(page.source_id, []).append(page)
        if len(groups) < 2:
            return
        dialog = FileOrderDialog(self, groups)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            order = dialog.order()
        finally:
            dialog.deleteLater()
        if workspace is not self.ws or tuple(workspace.pages) != before:
            self.statusBar().showMessage(tr('来源工作区已改变，请重新选择合并文件。'), 5000)
            return
        if len(order) != len(groups) or set(order) != groups.keys():
            return
        pages = [page for key in order for page in groups[key]]
        if pages != workspace.pages:
            workspace._push(pages, workspace.path, tr('按文件排序'))
            workspace.select_index(0)
            self.refresh()
            self._sync_selection()
            self.arrange_view.scrollToTop()

    def merge_open_files(self):
        from app.mergeopenui import merge_open_files
        return merge_open_files(self)

    def interleave_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, tr('选择两份 PDF'), '', 'PDF (*.pdf)')
        if not paths:
            return False
        if len(paths) != 2:
            QMessageBox.information(self, tr('交叉合并两个 PDF'), tr('交叉合并需要勾选两份 PDF。'))
            return False
        batches = self._load_file_batches(paths)
        return batches is not None and self._merge_file_batches(batches, interleave=True)

    def _merge_file_batches(self, batches, *, include_current=False, interleave=False):
        from app.mergeopenui import merge_open_files
        tabs = [self._active_tab()] if include_current and self.ws.pages else []
        for path, pages in batches:
            workspace = Workspace()
            workspace.open_replace(pages, path)
            tabs.append(_DocumentTab(ws=workspace))
        try:
            return merge_open_files(self, tabs=tabs, interleave=interleave)
        finally:
            self._release_unused_docs()

    def open_startup_files(self, paths: list[str], mode: str = "") -> None:
        try:
            if mode:
                self.open_shell_files(paths, mode)
            else:
                self.open_files_in_tabs(paths)
        finally:
            self._opening_paths = ()
            if not self.ws.pages:
                self.refresh()
            else:
                self._update_render_progress()

    def open_shell_files(self, paths: list[str], mode: str) -> bool:
        if mode not in ("split", "merge"):
            QMessageBox.warning(self, tr('无法打开右键入口'), tr('无法识别此操作，请重新选择拆分或合并。'))
            return False
        paths = [os.path.abspath(path) for path in paths]
        invalid = [path for path in paths if not path.lower().endswith(".pdf") or not os.path.isfile(path)]
        if not paths or invalid or (mode == "split" and len(paths) != 1):
            message = tr('请选择一个 PDF 进行拆分。') if mode == "split" else tr('请选择有效的 PDF 文件进行合并。')
            if invalid:
                message += tr('\n无法打开：') + "、".join(os.path.basename(path) for path in invalid[:4])
            QMessageBox.warning(self, tr('无法打开右键入口'), message)
            return False
        if mode == 'merge' and len(paths) > 1:
            if not self.confirm_leave():
                return False
            batches = self._load_file_batches(paths)
            if batches is None:
                return False
            if any(self.store.has_signed_pages(pages) for _, pages in batches):
                return self._merge_file_batches(batches)
            if not self._replace_from_batches(batches):
                return False
        elif not self._ingest(paths, replace=True):
            return False
        if mode == "split":
            self._ensure_tools()
            self.split_each.setChecked(True)
            self.open_export_tool(1)
        else:
            self.stack.setCurrentIndex(1)
            self.statusBar().showMessage(tr('已载入 {p0} 个 PDF，共 {p1} 页 · 检查顺序后保存', p0=f'{len(paths)}', p1=f'{len(self.ws.pages)}'), 8000)
        return True

    def insert_files(self) -> None:
        if self.ws.pages and not self._allow_operation("modify"):
            return
        paths, _ = QFileDialog.getOpenFileNames(self, tr('插入 PDF / 图片'), "",
            tr('PDF / OFD / 图片 (*.pdf *.ofd *.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff)'))
        if not paths:
            return
        selected = self.ws.target_indices()
        has_selection = bool(selected)
        base_pos = (max(selected) + 1) if has_selection else len(self.ws.pages)

        if not self.ws.pages and not any(_is_image_path(path) for path in paths):
            self._ingest(paths, replace=True)
            return
        before_count = len(self.ws.pages)
        if self.insert_dropped_files(paths, at_index=base_pos):
            inserted_count = len(self.ws.pages) - before_count
            if has_selection:
                self.statusBar().showMessage(tr('已在第 {p0} 页后插入 {p1} 页 · 可拖动排序，或在「页面工具」中匹配尺寸', p0=f'{max(selected) + 1}', p1=f'{inserted_count}'), 6500)
            else:
                self.statusBar().showMessage(tr('已在末尾插入 {p0} 页 · 可拖动调整顺序', p0=f'{inserted_count}'), 4000)

    def _load_file_batches(self, paths):
        batches = []
        # Keep mixed selections in order. PDFs and OFDs may require UI prompts.
        for images, group in groupby(paths, key=_is_image_path):
            files = list(group)
            if images and len(files) > 1:
                loaded = self._load_image_batch(files)
                if loaded is None:
                    self._release_unused_docs()
                    return None
                batches.extend(loaded)
                continue
            for path in files:
                pages = self._try_load(path, len(batches) + 1, len(paths))
                if pages is None:
                    self._release_unused_docs()
                    return None
                batches.append((os.path.abspath(path), pages))
        return batches

    def _load_image_batch(self, paths):
        def load(progress, cancel):
            loaded = []
            for index, path in enumerate(paths):
                check_cancel(cancel)
                progress(index, len(paths), tr('正在打开 · {p0}', p0=os.path.basename(path)))
                pages = self.store.load(path, cancel=cancel)
                loaded.append((os.path.abspath(path), pages))
            check_cancel(cancel)
            progress(len(paths), len(paths), tr('导入图片'))
            return loaded

        try:
            return run_operation(self, tr('导入图片'), load, cancellable=True)
        except OperationCancelled:
            self.statusBar().showMessage(tr('已取消打开，原文件未修改'), 5000)
        except PdfError as exc:
            QMessageBox.warning(self, tr('无法打开'), str(exc))
        return None

    def _replace_from_batches(self, batches):
        if len(batches) > 1:
            for path, pages in batches:
                reason = self.store.operation_reason(pages, 'modify')
                if reason:
                    self._warn_merge_readonly(path, reason)
                    self._release_unused_docs()
                    return False
        self.ws.reset()
        self._reading_layout, self._zoom_mode = self._default_reading_view()
        for path, pages in batches:
            if len(batches) > 1:
                self.ws.merge_pages(pages)
            else:
                self.ws.load_first_or_merge(pages, path)
        self.refresh()
        self._release_unused_docs()
        return True

    def _ingest(self, paths: list[str], replace: bool, *, signed_merge=False) -> bool:
        if not paths:
            return False
        if not replace and self.ws.pages and not self._allow_operation("modify"):
            return False
        if replace:
            if not self.confirm_leave():
                return False
            batches = self._load_file_batches(paths)
            if batches is None:
                return False
            if signed_merge and len(batches) > 1 and any(self.store.has_signed_pages(pages) for _, pages in batches):
                return self._merge_file_batches(batches)
            return self._replace_from_batches(batches)
        loaded = True
        for index, path in enumerate(paths, start=1):
            if not self._load_one(path, index, len(paths)):
                loaded = False
                break
        self.refresh()
        return loaded

    def _try_load(self, path: str, index: int = 1, total: int = 1, *, defer_safety=False):
        password = None
        is_ofd = path.lower().endswith('.ofd')
        is_image = _is_image_path(path)
        # 多选打开时把批次信息放进标题，否则用户不知道进度条管的是第几个文件。
        title = tr('导入图片') if is_image else (tr('打开 OFD') if is_ofd else tr('打开 PDF'))
        if total > 1:
            title += tr(' · 文件 {p0} / {p1}', p0=f'{index}', p1=f'{total}')
        while True:
            try:
                if is_ofd or is_image:
                    pages = run_operation(self, title, lambda progress, cancel:
                        self.store.load(path, progress_callback=progress, cancel=cancel), cancellable=True)
                    warnings = self.store._source(pages[0].source_id).import_warnings
                    if warnings:
                        QMessageBox.information(self, tr('OFD 转换提示'), '\n'.join(warnings))
                    return pages
                return run_operation(self, title, lambda progress:
                    self.store.load(path, password, progress_callback=progress, defer_safety=defer_safety))
            except OperationCancelled:
                self.statusBar().showMessage(tr('已取消打开，原文件未修改'), 5000)
                return None
            except NeedPassword:
                text, ok = QInputDialog.getText(
                    self,
                    tr('加密 PDF'),
                    tr('{p0} 需要密码', p0=f'{os.path.basename(path)}'),
                    QLineEdit.EchoMode.Password,
                )
                if not ok:
                    return None
                password = text
            except PdfError as exc:
                if "密码不正确" in str(exc):
                    QMessageBox.warning(self, tr('无法打开'), str(exc))
                    password = None
                    continue
                QMessageBox.warning(self, tr('无法打开'), str(exc))
                return None

    def _load_one(self, path: str, index: int = 1, total: int = 1, insert_at: int | None = None) -> list | None:
        if self.ws.pages and not self._allow_operation("modify"):
            return None
        pages = self._try_load(path, index, total)
        if pages is None:
            return None
        reason = self.store.operation_reason(pages, "modify") if self.ws.pages else ""
        if reason:
            self._warn_merge_readonly(path, reason)
            self._release_unused_docs()
            return None
        incoming_outline = self.store.outline_entries(pages, group_sources=True) if self.ws.outline is not None else None
        if not self.ws.pages:
            self._reading_layout, self._zoom_mode = self._default_reading_view()
            if _is_image_path(path):
                self.ws.insert_pages(pages, at_index=0)
            else:
                self.ws.open_replace(pages, os.path.abspath(path))
        elif insert_at is not None:
            self.ws.insert_pages(pages, at_index=insert_at, outline=incoming_outline)
        else:
            self.ws.load_first_or_merge(pages, os.path.abspath(path), outline=incoming_outline)
        return pages

    def _warn_merge_readonly(self, path, reason) -> None:
        message = tr('{p0}\n{p1}\n\n请单独打开阅读。', p0=f'{os.path.basename(path)}', p1=f'{reason}')
        QMessageBox.warning(self, tr('不能合并只读文档'), message)

    def _release_unused_docs(self) -> None:
        self._reading_cache.retain(self._live_render_keys())
        keep = set(self.ws.live_sources())
        copied=getattr(self,'_page_copy',None)
        if copied is not None:
            keep.update(ref.source_id for ref in copied.pages)
        for tab in getattr(self, "_tabs", ()):
            keep |= tab.ws.live_sources()
        if set(self.store._sources) <= keep:
            return
        run_operation(self, tr('整理工作区'), lambda progress: self.store.close_except(keep))

    def _finish_document_checks(self, pages):
        if any(self.store._source(ref.source_id).safety.signature == 'pending' for ref in pages):
            refs = list({ref.source_id: ref for ref in pages}.values())
            def finish_checks(progress):
                for ref in refs:
                    while not self.store.prepare_safety_step(ref):
                        progress(0, 0, tr('正在检查原文件保护信息'))
            run_operation(self, tr('准备编辑功能'), finish_checks)
            self._sync_controls()

    def _allow_operation(self, operation: str) -> bool:
        if operation != 'print':
            self._finish_document_checks(self.ws.pages)
        reason = self.store.operation_reason(self.ws.pages, operation)
        if reason:
            QMessageBox.information(self, tr('文件保护'), reason)
            return False
        return True

    def _write_pdf(self, pages, path, title, *, register_result=False, groups=None, dests=None,
                   options=None, cancellable=True, allow_tag_overwrite=False, create_only=False):
        options = options or WriteOptions()
        if options.outline is None and self.ws.outline is not None:
            options = replace(options, outline=self.ws.outline)
        while True:
            try:
                def work(progress, cancel=None):
                    from app.pdfworker import write_pdf, write_pdf_groups
                    if groups is not None:
                        return write_pdf_groups(self.store, pages, groups, dests,
                            progress_callback=progress, options=options, cancel=cancel, create_only=create_only)
                    return write_pdf(self.store, pages, path, progress_callback=progress, options=options,
                                     register_result=register_result, cancel=cancel)
                return run_operation(self, title, work, cancellable=cancellable)
            except OperationCancelled as exc:
                self.statusBar().showMessage(str(exc), 8000)
                return None
            except WriteNeedsConfirmation as exc:
                if exc.kind == 'accessibility' and groups is None:
                    from app.savesettings import confirm_tag_loss
                    source_target = self.store.is_source_destination(path)
                    choice = confirm_tag_loss(self, path, source_target and allow_tag_overwrite)
                    if choice == 'cancel':
                        return None
                    options = replace(options, allow_tag_loss=True)
                    if source_target and choice != 'overwrite':
                        from app.exportdialogs import new_pdf_path
                        path = new_pdf_path(self, self.store, tr('另存副本'), os.path.splitext(path)[0] + tr('_副本.pdf'))
                        if not path:
                            return None
                    continue
                elif exc.kind == "encryption":
                    from app.exportdialogs import EncryptionDialog
                    dialog = EncryptionDialog(self, allow_plain=True)
                    dialog.setWindowTitle(tr('原加密不能沿用 · 请选择输出保护'))
                    if dialog.exec() != QDialog.DialogCode.Accepted:
                        return None
                    setting = dialog.setting
                    dialog.setting = None
                    dialog.deleteLater()
                    options = replace(options, preserve_encryption=False, encryption=setting)
                else:
                    box = QMessageBox(QMessageBox.Icon.Warning, tr('另存副本前确认'), str(exc), parent=self)
                    proceed = box.addButton(tr('确认并另存副本'), QMessageBox.ButtonRole.AcceptRole)
                    cancel_button = box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole)
                    box.setDefaultButton(cancel_button)
                    box.exec()
                    if box.clickedButton() is not proceed:
                        return None
                    options = replace(options, allow_structure_loss=True)
                if groups is None and self.store.is_source_destination(path):
                    from app.exportdialogs import new_pdf_path
                    path = new_pdf_path(self, self.store, tr('另存副本'), os.path.splitext(path)[0] + tr('_副本.pdf'))
                    if not path:
                        return None

    def compress_pdf(self):
        if not self._allow_operation("modify") or not self._allow_operation("copy") or not self.ws.pages:
            return
        from app.compression import CompressionDialog
        try:
            dialog = CompressionDialog(self)
        except OSError as exc:
            QMessageBox.warning(self, tr('无法创建压缩缓存'), str(exc))
            return
        dialog.exec()
        dialog.deleteLater()

    def open_watermarks(self):
        if not self.ws.pages or not self._allow_operation("annotate"):
            return
        from app.watermarkui import WatermarkDialog
        dialog = WatermarkDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def open_ocr(self):
        from app.ocrui import open_ocr
        open_ocr(self)

    def open_workflow(self, paths=None, *, shortcut=None):
        from app.workflowhost import launch
        launch(self, paths or (), shortcut)

    def open_naming_studio(self):
        if not self.ws.pages:
            self.preview_empty.named_split.click()
            return
        from app.namedsplitui import open_studio
        open_studio(self)

    def export_text(self):
        if not self.ws.pages or not self._allow_operation('copy'):
            return
        if self.ws.path and self.ws.path.lower().endswith('.ofd') and not self.save(True):
            return
        if self.ws.dirty or not self.ws.path:
            QMessageBox.information(self, tr('先保存当前文档'), tr('请先保存或另存当前 PDF，再导出文字。'))
            return
        from app.documentlayout import pdf_to_text
        path, _ = QFileDialog.getSaveFileName(self, tr('导出 TXT'), export_path(os.path.splitext(self.ws.path)[0]+'.txt'),
                                             tr('文本文件 (*.txt)'), options=QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return
        if not path.lower().endswith('.txt'):
            path += '.txt'
        try:
            result = run_operation(self, tr('导出文字'), lambda progress,cancel:
                pdf_to_text(self.ws.path,path,progress,cancel), cancellable=True)
            summary = tr('文字已导出：{p0}', p0=result)
            self.statusBar().showMessage(summary, 6000)
            self._show_export_success(str(Path(result).parent), path=result)
        except OperationCancelled:
            self._clear_export_notice()
            self.statusBar().showMessage(tr('文字导出已取消。'), 4000)
        except (ValueError, OSError) as exc:
            self._clear_export_notice()
            QMessageBox.warning(self, tr('文字未导出'), str(exc))

    def images_to_pdf(self, *, initial_paths=None):
        from app.exportdialogs import ImageImportDialog, new_pdf_path
        from app.imaging import images_to_pdf
        dialog = ImageImportDialog(self)
        if initial_paths:
            dialog.add_paths(initial_paths)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return
        paths = dialog.paths()
        dialog.deleteLater()
        path = new_pdf_path(self, self.store, tr('图片另存为 PDF'), tr('图片合并.pdf'))
        if not path:
            return
        try:
            result = run_operation(self, tr('图片转 PDF'), lambda progress, cancel:
                images_to_pdf(paths, path, self.store, progress, cancel), cancellable=True)
            folder = str(Path(result.path).parent)
            if result.warnings:
                self._show_export_details(tr('文件已写出'), tr('已完整导出 1 个 PDF：\n{p0}', p0=result.path),
                                          folder, details=result.warnings)
            else:
                self._show_export_success(folder, path=result.path)
        except OperationCancelled:
            self._clear_export_notice()
            QMessageBox.information(self, tr('已取消'), tr('已取消，完成 0 个导出文件，原件保留。'))
        except (PdfError, OSError) as exc:
            self._clear_export_notice()
            QMessageBox.warning(self, tr('图片转换未完成'), str(exc))

    def compress_image_file(self):
        from app.imagequick import ImageQuickDialog
        from app.imaging import IMAGE_FILTER
        path, _ = QFileDialog.getOpenFileName(self, tr('选择要压缩的图片'), '', IMAGE_FILTER)
        if path:
            dialog = ImageQuickDialog([path], 'compress', self)
            dialog.exec()
            dialog.deleteLater()

    def pdf_to_images(self):
        if not self.ws.pages or getattr(self, "_task_dialog", None) or not self._allow_operation("raster_copy"):
            return
        tools = getattr(self, "annotation_tools", None)
        if tools is not None and not tools.finish_text_box():
            return
        from app.exportdialogs import ImageExportDialog
        from app.imaging import pdf_to_images, pdf_to_long_image
        store, pages = self.store, tuple(self.ws.pages)
        prefix = Path(self.ws.path or tr('文档.pdf')).stem
        dialog = ImageExportDialog(store, pages, self.ws.preview_index() or 0, sorted(self.ws.selected), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return
        indices = tuple(dialog.indices())
        selected = tuple(pages[i] for i in indices)
        export = pdf_to_long_image if dialog.mode.currentData() else pdf_to_images
        fmt, dpi = dialog.format.currentData(), dialog.dpi.currentData()
        overwrite = dialog.overwrite.isChecked()
        dialog.deleteLater()
        folder = QFileDialog.getExistingDirectory(self, tr('选择图片输出文件夹'), str(output_directory() or ''))
        if not folder:
            return
        try:
            done, renamed, failed, cancelled = run_operation(self, tr('PDF 转图片'), lambda progress, cancel:
                export(store, selected, indices, folder, prefix, fmt, dpi, overwrite, progress, cancel), cancellable=True)
            summary = tr('已完整输出 {p0} 张图片，其中自动改名 {p1} 张，失败 {p2} 张。\n{p3}',
                         p0=len(done), p1=len(renamed), p2=len(failed), p3=done[0] if len(done) == 1 else folder)
            if done and not (failed or cancelled):
                if renamed:
                    self.statusBar().showMessage(summary.splitlines()[0], 6000)
                    renamed_files = '\n'.join(Path(path).name for path in renamed)
                    self._show_export_success(folder, detail=f'{summary}\n{renamed_files}', path=done[0] if len(done) == 1 else '')
                else:
                    self._show_export_success(folder, path=done[0] if len(done) == 1 else '')
                return
            self._clear_export_notice()
            title = tr('已取消') if cancelled else tr('导出结束')
            box = QMessageBox(QMessageBox.Icon.Information, title, summary, QMessageBox.StandardButton.Ok, self)
            if failed:
                box.setInformativeText(failed[0])
            details = list(failed)
            if len(done) > 1:
                details.extend(Path(path).name for path in renamed)
            if details:
                box.setDetailedText('\n'.join(details))
            folder_button = None
            if done:
                folder_button = box.addButton(tr('打开文件夹'), QMessageBox.ButtonRole.ActionRole)
            box.exec()
            if folder_button is not None and box.clickedButton() is folder_button:
                self._open_output_folder(folder)
        except (PdfError, OSError) as exc:
            self._clear_export_notice()
            QMessageBox.warning(self, tr('导出未完成'), str(exc))

    def encrypt_copy(self):
        if not self._allow_operation("modify") or not self.ws.pages:
            return
        from app.exportdialogs import EncryptionDialog, new_pdf_path
        dialog = EncryptionDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return
        setting = dialog.setting
        dialog.setting = None
        dialog.deleteLater()
        path = new_pdf_path(self, self.store, tr('加密另存'), Path(self.ws.path or tr('文档.pdf')).stem + tr('_加密.pdf'))
        if not path:
            return
        try:
            result = self._write_pdf(list(self.ws.pages), path, tr('加密另存'), cancellable=True,
                                     options=WriteOptions(preserve_encryption=False, encryption=setting))
            if result is not None:
                QMessageBox.information(self, tr('加密另存完成'), tr('已使用 {p0} 加密，原件保留：\n{p1}', p0=f'{setting.label}', p1=f'{result.path}'))
                self._show_write_notes((result,))
        except OperationCancelled:
            QMessageBox.information(self, tr('已取消'), tr('已取消，完成 0 个输出文件。'))
        except PdfError as exc:
            QMessageBox.warning(self, tr('加密未完成'), str(exc))

    def decrypt_copy(self):
        if not self.ws.pages:
            return
        sources = [self.store._source(sid) for sid in dict.fromkeys(ref.source_id for ref in self.ws.pages)]
        if not any(source.safety.encrypted for source in sources):
            QMessageBox.information(self, tr('无需解密'), tr('当前文档未加密。'))
            return
        for source in sources:
            if source.safety.signature in ('pending', 'unknown'):
                QMessageBox.information(self, tr('文件保护'), source.safety.read_only_reason)
                return
        for sid in dict.fromkeys(ref.source_id for ref in self.ws.pages):
            source = self.store._source(sid)
            while source.safety.needs_owner_for_decryption:
                password, ok = QInputDialog.getText(self, tr('解密需要管理密码'),
                    tr('{p0} 限制了文档权限，请输入管理密码：', p0=f'{Path(source.path).name}'), QLineEdit.EchoMode.Password)
                if not ok:
                    return
                try:
                    run_operation(self, tr('验证管理密码'), lambda progress:
                                  self.store.authenticate_owner(sid, password))
                except PdfError as exc:
                    QMessageBox.warning(self, tr('密码验证未通过'), str(exc))
                finally:
                    password = None
                self.refresh()
        if not self._allow_operation("decrypt"):
            return
        from app.exportdialogs import new_pdf_path
        path = new_pdf_path(self, self.store, tr('解密另存'), Path(self.ws.path or tr('文档.pdf')).stem + tr('_解密.pdf'))
        if not path:
            return
        try:
            result = self._write_pdf(list(self.ws.pages), path, tr('解密另存'), cancellable=True,
                                     options=WriteOptions(preserve_encryption=False, operation="decrypt"))
            if result is not None:
                QMessageBox.information(self, tr('解密另存完成'), tr('已保存无需密码的 PDF 副本，原加密文件保留：\n{p0}', p0=f'{result.path}'))
                self._show_write_notes((result,))
        except OperationCancelled:
            QMessageBox.information(self, tr('已取消'), tr('已取消解密，原加密文件保留。'))
        except PdfError as exc:
            QMessageBox.warning(self, tr('解密未完成'), str(exc))

    def show_signature_info(self):
        from app.signatureui import open_signature_info
        open_signature_info(self)

    def editable_copy(self):
        if not self.ws.pages or self._saving or getattr(self, '_task_dialog', None) is not None:
            return False
        self._finish_document_checks(self.ws.pages)
        if any(self.store._source(ref.source_id).safety.signature == 'unknown' for ref in self.ws.pages):
            self.rasterize_document(recovery=True)
            return False
        if not self._allow_operation('editable_copy'):
            return False
        self._saving = True
        try:
            box = QMessageBox(QMessageBox.Icon.Information, tr('编辑副本'),
                              tr('原件保留。副本保留签章外观，不含原数字签名。'),
                              parent=self)
            edit = box.addButton(tr('编辑副本'), QMessageBox.ButtonRole.AcceptRole)
            cancel = box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(edit)
            box.setEscapeButton(cancel)
            box.exec()
            proceed = box.clickedButton() is edit
            box.deleteLater()
            if not proceed:
                return False
            from app.exportdialogs import new_pdf_path
            suggested = Path(self.ws.path or tr('文档.pdf')).stem + tr('_可编辑副本.pdf')
            path = new_pdf_path(self, self.store, tr('另存可编辑副本'), suggested)
            if not path:
                return False
            index = self.ws.preview_index()
            result = self._write_pdf(list(self.ws.pages), path, tr('制作可编辑副本'),
                                     options=WriteOptions(operation='editable_copy'))
            if result is None:
                return False
            try:
                if self._open_files_in_tabs([result.path]):
                    self.ws.last_saved_path = result.path
                    if index is not None:
                        self.go_to_page(index + 1)
                    self.statusBar().showMessage(tr('已保存到 {p0}', p0=result.path), 7000)
                    return True
            except Exception:
                pass
            self.statusBar().showMessage(tr('已保存到 {p0}', p0=result.path), 7000)
        except OperationCancelled:
            self.statusBar().showMessage(tr('已取消，完成 0 个输出文件。'), 5000)
        except PdfError as exc:
            QMessageBox.warning(self, tr('副本未完成'), str(exc))
        finally:
            self._saving = False
        return False

    def open_word_converter(self, *, direction="word_to_pdf"):
        from app.wordui import WordConverterWindow
        if direction == 'pdf_to_word' and self.ws.path and self.ws.path.lower().endswith('.ofd'):
            if not self.save(True):
                return
        # 方向以用户点选的菜单为准，不用当前打开的文件类型改写。
        if direction == "pdf_to_word" and self.ws.path and self.ws.dirty and not self.confirm_leave():
            return
        paths = [self.ws.path] if direction == "pdf_to_word" and self.ws.path else []
        window = WordConverterWindow(paths, direction=direction)
        if not hasattr(self, "_word_windows"):
            self._word_windows = []
        self._word_windows.append(window)
        window.destroyed.connect(lambda: self._word_windows.remove(window) if window in self._word_windows else None)
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.show()

    def convert_markdown(self):
        from app.outputui import MarkdownDialog
        dialog = MarkdownDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def open_page_numbers(self):
        from app.outputui import PageNumbersDialog
        dialog = PageNumbersDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def rasterize_document(self, checked=False, *, recovery=False):
        from app.rasterui import open_raster
        open_raster(self, recovery=recovery)

    def show_sidebar(self, index):
        if index == 1:
            if not hasattr(self, "outline_panel"):
                from app.editingui import OutlinePanel
                self.outline_panel = OutlinePanel(self)
                self.sidebar_stack.addWidget(self.outline_panel)
                from app.shortcuts import bind_outline
                bind_outline(self)
            self.sidebar_stack.setCurrentWidget(self.outline_panel)
            self.outline_panel.refresh()
            self.outline_panel.sync_position(force=True)
        elif index == 2:
            if not hasattr(self, 'attachments_panel'):
                from app.attachmentui import AttachmentPanel
                self.attachments_panel = AttachmentPanel(self)
                self.sidebar_stack.addWidget(self.attachments_panel)
            self.sidebar_stack.setCurrentWidget(self.attachments_panel)
            self.attachments_panel.refresh()
        elif index == 3:
            if not hasattr(self, 'annotations_panel'):
                from app.annotationui import AnnotationPanel
                self.annotations_panel = AnnotationPanel(self)
                self.sidebar_stack.addWidget(self.annotations_panel)
            self.sidebar_stack.setCurrentWidget(self.annotations_panel)
        else:
            self.sidebar_stack.setCurrentWidget(self.left_view)
            self._thumb_timer.start(0)

    def open_outline(self):
        self.stack.setCurrentIndex(0)
        self.act_pages.setChecked(True)
        self.sidebar_mode.setCurrentIndex(1)
        self.show_sidebar(1)
        self.immersive.reveal(keyboard=True)

    def open_attachments(self):
        self.stack.setCurrentIndex(0)
        self.act_pages.setChecked(True)
        self.sidebar_mode.setCurrentIndex(2)
        self.show_sidebar(2)
        self.immersive.reveal(keyboard=True)
        self.attachments_panel.tree.setFocus()

    def _promote_reader_filters(self):
        """保持事件过滤器原有优先级：image_tools -> reader_interaction -> annotation_tools -> text_selection。"""
        if hasattr(self, "reader_interaction"):
            self.reader_interaction.attach_filters()
        if hasattr(self, "image_tools"):
            self.image_tools.attach_filters()

    def _ensure_annotation_tools(self):
        if not hasattr(self, "annotation_tools"):
            from app.editingui import AnnotationTools
            self.annotation_tools = AnnotationTools(self)
            from app.imageui import ImageTools
            self.image_tools = ImageTools(self)
            self._reader_layout.insertWidget(0, self.annotation_tools)
            self.annotation_tools.hide()
            self._promote_reader_filters()
        return self.annotation_tools

    def toggle_annotation_tools(self):
        if hasattr(self, "annotation_tools") and self.annotation_tools.isVisible():
            self.annotation_tools.deactivate()
        else:
            self.open_annotation_tools()

    def open_annotation_tools(self):
        if not self.ws.pages:
            QMessageBox.information(self, tr('请先打开 PDF'), tr('打开 PDF 后即可高亮、备注、绘图或修正文字。'))
            return
        self.stack.setCurrentIndex(0)
        tools = self._ensure_annotation_tools()
        tools._ensure_filter()
        tools.show()
        self.review_button.setChecked(True)

    def _show_write_notes(self, results):
        warnings = list(dict.fromkeys(note for result in results for note in result.warnings))
        if warnings:
            box = QMessageBox(QMessageBox.Icon.Information, tr('文件已写出'), tr('保存完成，请留意以下信息：\n') +
                              "\n".join(warnings[:5]), parent=self)
            if len(warnings) > 5:
                box.setDetailedText("\n".join(warnings))
            box.exec()

    def _build_export_notice(self) -> QFrame:
        notice = QFrame(self.statusBar())
        notice.setObjectName('exportNotice')
        notice.setFixedHeight(26)
        row = QHBoxLayout(notice)
        row.setContentsMargins(8, 0, 3, 0)
        row.setSpacing(4)
        self._export_check = QLabel()
        self._export_check.setPixmap(toolbar_icon('check', 'success', 15).pixmap(15))
        row.addWidget(self._export_check)
        self._export_label = QLabel(tr('已导出'))
        row.addWidget(self._export_label)
        self._open_export = QPushButton(tr('打开文件'))
        self._open_export.setObjectName('openExport')
        self._open_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_export.setFixedHeight(24)
        self._open_export.clicked.connect(self._open_exported_file)
        row.addWidget(self._open_export)
        open_folder = QPushButton(tr('打开文件夹'))
        open_folder.setObjectName('exportOpenFolder')
        open_folder.setFixedHeight(24)
        open_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        open_folder.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        open_folder.clicked.connect(lambda: self._open_output_folder(self._export_folder))
        row.addWidget(open_folder)
        dismiss = QToolButton()
        dismiss.setObjectName('exportCloseNotice')
        dismiss.setIcon(toolbar_icon('win-close', 'muted', 13))
        dismiss.setIconSize(QSize(13, 13))
        dismiss.setFixedSize(24, 24)
        dismiss.setCursor(Qt.CursorShape.PointingHandCursor)
        dismiss.setAccessibleName(tr('关闭'))
        dismiss.setToolTip(tr('关闭'))
        dismiss.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        dismiss.clicked.connect(self._clear_export_notice)
        row.addWidget(dismiss)
        notice.hide()
        return notice

    def _open_exported_file(self):
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        path = self._export_path
        if path.lower().endswith('.pdf'):
            self.open_files_in_tabs([path])
        elif path and not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self._open_output_folder(self._export_folder)

    def _show_export_success(self, folder: str, *, detail: str = '', path='') -> None:
        self._ensure_document_status()
        self._export_folder = folder
        self._export_path = str(path)
        self._open_export.setVisible(bool(path))
        self._open_export.setToolTip(str(path))
        self._export_label.setToolTip(detail)
        self._export_notice.show()

    def _clear_export_notice(self) -> None:
        if self._export_notice is not None:
            self._export_notice.hide()

    def _show_export_details(self, title, summary, folder, *, details=()):
        self._clear_export_notice()
        box = QMessageBox(QMessageBox.Icon.Information, title, summary, QMessageBox.StandardButton.Ok, self)
        if details:
            box.setDetailedText('\n'.join(details))
        button = box.addButton(tr('打开文件夹'), QMessageBox.ButtonRole.ActionRole)
        box.exec()
        if box.clickedButton() is button:
            self._open_output_folder(folder)

    def _open_output_folder(self, folder: str) -> None:
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        if not QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(folder))):
            saved = self.statusBar().currentMessage()
            self.statusBar().showMessage(tr('{p0}\n无法自动打开文件夹：{p1}', p0=f'{saved}', p1=f'{folder}'), 10000)

    def configure_save_settings(self):
        self.open_settings('saving')

    def save(self, save_as: bool = False, *, require_copy: bool = False) -> bool:
        # 保存与错误提示都会运行事件循环，期间的重复保存或关闭请求不能再次进入。
        if self._saving or getattr(self, "_task_dialog", None) is not None:
            return False
        if hasattr(self, 'outline_panel'):
            self.outline_panel.finish_name_edit()
        self._saving = True
        try:
            return self._save_document(save_as, require_copy=require_copy)
        finally:
            self._saving = False

    def _save_constraints(self, workspace):
        original = workspace.last_saved_path or workspace.path
        signed = bool(original and self.store.is_source_destination(original, signed_only=True)) or (
            not workspace.last_saved_path and self.store.has_signed_pages(workspace.pages))
        copy_only = signed or any(
            edit.kind in ('page_geometry', 'seam_stamp', 'seam_remove', 'color_cleanup')
            for ref in workspace.pages for edit in ref.edits
        ) or any(self.store._source(ref.source_id).requires_copy for ref in workspace.pages)
        return signed, copy_only

    @staticmethod
    def _overwrite_candidates(workspace):
        return sorted({os.path.abspath(ref.source_path) for ref in workspace.pages
                       if ref.source_path.lower().endswith('.pdf')}, key=os.path.normcase)

    def _save_document(self, save_as: bool, *, require_copy: bool = False) -> bool:
        from app.savesettings import (
            SAVE_COPY, confirm_overwrite, default_save_mode, remember_overwrite_choice,
        )
        workspace = self.ws
        tools = getattr(self, "annotation_tools", None)
        if tools is not None and not tools.finish_text_box():
            return False
        operation = self.store.write_operation(workspace.pages, WriteOptions(outline=workspace.outline))
        if not self._allow_operation(operation):
            return False
        if not workspace.can_save():
            QMessageBox.information(self, tr('无法保存'), tr('至少保留 1 页才能保存。'))
            return False
        merged_output = workspace.path is None and bool(workspace.protected_paths)
        original = workspace.last_saved_path or workspace.path
        signed_copy, requires_copy = self._save_constraints(workspace)
        requires_copy = requires_copy or require_copy
        self._window_settings.sync()
        mode = default_save_mode(self._window_settings)
        while True:
            is_ofd = bool(original and original.lower().endswith('.ofd'))
            path = workspace.last_saved_path or (workspace.path if mode == 'overwrite' else None)
            remember_overwrite = False
            selected_source = False
            if not save_as and not requires_copy and not is_ofd and not path and mode == 'overwrite':
                candidates = self._overwrite_candidates(workspace)
                if candidates:
                    path, remember_overwrite = confirm_overwrite(self, candidates, self._window_settings, allow_copy=True)
                    if path is SAVE_COPY:
                        save_as = requires_copy = True
                        continue
                    if not path:
                        return False
                    selected_source = True
            use_save_target = bool(path) and not (save_as or requires_copy or is_ofd)
            if not use_save_target:
                suggested = (os.path.splitext(original)[0] + '.pdf' if is_ofd else
                             os.path.splitext(original)[0] + tr('_副本.pdf') if original else tr('未命名.pdf'))
                title = tr('另存副本（不含原数字签名）') if signed_copy else tr('另存为 PDF') if is_ofd else tr('保存 PDF')
                path, _ = QFileDialog.getSaveFileName(self, title, export_path(suggested), "PDF (*.pdf)")
                if not path:
                    return False
                if not path.lower().endswith(".pdf"):
                    path += ".pdf"
            initial_copy = mode == 'copy' and not workspace.last_saved_path and not save_as
            if (workspace.blocks_save_to(path) and not use_save_target
                    or (requires_copy or initial_copy) and self.store.is_source_destination(path)):
                QMessageBox.warning(self, tr('不能覆盖原件'), tr('请另选一个新文件，以保留本次用过的原件。'))
                return False
            # A successful save establishes this workspace's current destination.
            # Keep checking permissions and external changes, but do not ask again.
            same_saved_target = (workspace.last_saved_path is not None
                                 and os.path.normcase(os.path.abspath(path))
                                 == os.path.normcase(os.path.abspath(workspace.last_saved_path)))
            if not selected_source and not same_saved_target and os.path.exists(path) and self.store.is_source_destination(path):
                path, remember_overwrite = confirm_overwrite(self, [path], self._window_settings, allow_copy=True)
                if path is SAVE_COPY:
                    save_as = requires_copy = True
                    continue
                if not path:
                    return False
            try:
                snapshot = workspace._fingerprint()
                pages_to_save, _, outline_to_save = snapshot
                result = self._write_pdf(list(pages_to_save), path, tr('保存 PDF'), register_result=True, allow_tag_overwrite=True)
                break
            except PdfError as exc:
                workspace.last_error = str(exc)
                self.refresh()
                if isinstance(exc, PdfRecoveryError):
                    QMessageBox.warning(self, tr('保存失败'),
                                        str(exc) + tr('\n修改仍保留在当前窗口，原件未改动。'))
                    return False
                box = QMessageBox(QMessageBox.Icon.Warning, tr('保存失败'), str(exc), parent=self)
                box.setInformativeText(tr('修改仍保留在当前窗口，可另存到其他位置，或取消后继续编辑。'))
                copy_btn = box.addButton(tr('另存为…'), QMessageBox.ButtonRole.AcceptRole)
                cancel = box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(cancel)
                box.setEscapeButton(cancel)
                box.exec()
                retry = box.clickedButton() is copy_btn
                box.deleteLater()
                if not retry:
                    return False
                # 仅在用户明确选择另存为后重试；取消或关闭提示立即结束保存。
                save_as = True
        if result is None:
            return False
        remember_overwrite_choice(self, self._window_settings, remember_overwrite, path, result.path)
        # 文件已经提交成功。界面或缓存更新出错时，不能再把本次写入报告为失败。
        saved_current = workspace._fingerprint() == snapshot
        try:
            after = list(result.pages)
            if saved_current:
                workspace.rebase_to_saved_file(result.path, after)
                mapping = self.model.remap(pages_to_save, after)
                self.store.remap_annotations(mapping)
                if self._preview_key is not None and self._preview_key[:3] in mapping:
                    self._preview_key = (*mapping[self._preview_key[:3]], self._preview_key[3])
            else:
                workspace.record_saved_snapshot(result.path, after, outline_to_save)
            self.reading_history.touch(result.path)
            self._remember_reading_state()
            self.refresh()
            self._release_unused_docs()
            message = tr('已保存到 {p0}', p0=f'{result.path}')
            if not saved_current:
                message += tr(' · 保存期间的修改仍待保存')
            self.statusBar().showMessage(message, 8000)
            self._show_write_notes((result,))
        except Exception:
            QMessageBox.warning(self, tr('文件已保存'), tr('文件已成功保存到：\n{p0}\n界面刷新未完成，请重新打开该文件查看。', p0=f'{result.path}'))
        if merged_output:
            self._open_output_folder(os.path.dirname(result.path))
        return saved_current

    def print_document(self) -> None:
        if not self._allow_operation("print"):
            return
        if not self.ws.pages:
            self.statusBar().showMessage(tr('工作区没有页面可供打印'))
            return
        # 打印模块包含系统打印支持，按需加载可明显缩短日常双击打开 PDF 的启动时间。
        from app.printing import PrintDialog

        dlg = PrintDialog(self, self.ws, self.store)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.statusBar().showMessage(tr('已发送打印任务'))

    def batch_print_documents(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, tr('批量打印'), "", tr('PDF 文件 (*.pdf)'))
        if paths:
            from app.printing import PrintDialog

            if PrintDialog.for_files(self, paths).exec() == QDialog.DialogCode.Accepted:
                self.statusBar().showMessage(tr('已发送打印任务'))

    def choose_default_application(self) -> None:
        if not getattr(sys, "frozen", False):
            QMessageBox.information(self, tr('默认 PDF 应用'), tr('请运行打包后的 {p0}，再从此菜单设置默认应用。', p0=f'{APP_EXE_NAME}'))
            return
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        from app.windows_integration import default_apps_url, register_pdf_application

        try:
            register_pdf_application(sys.executable)
            if not QDesktopServices.openUrl(QUrl(default_apps_url(sys.executable))):
                raise OSError(f"无法打开 Windows 设置，请在系统设置的「默认应用」中选择{APP_NAME}。")
            self.statusBar().showMessage(tr('请在 Windows 设置中将 .pdf 的默认应用选择为「{p0}」', p0=tr(APP_NAME)), 12000)
        except OSError as exc:
            QMessageBox.warning(self, tr('默认应用设置'), str(exc))

    def _extract_default_name(self, indices, *, preview=False) -> str:
        from app.savesettings import EXTRACT_PATTERN_KEY, EXTRACT_TEXT_KEY, extract_filename, extract_name_preset, extract_text
        preset = extract_name_preset(self._window_settings)
        source = self.ws.path if preset.startswith('source_') or preset == 'custom' else None
        if source and self.store.is_temporary_source(source):
            source = None
        values = {key: extract_text(self._window_settings, key) for key in (EXTRACT_TEXT_KEY, EXTRACT_PATTERN_KEY)}
        if self._tools_ready and self.extract_name_combo.currentData() == preset:
            editor = self.extract_name_editor
            values[editor.key] = editor.value()
        return extract_filename(preset, source, indices, preview=preview,
                                text=values[EXTRACT_TEXT_KEY], pattern=values[EXTRACT_PATTERN_KEY])

    def _extract_pages(self, range_text: str, *, delete_after: bool = False) -> None:
        if not self._allow_operation("modify") or not self._allow_operation("copy"):
            return
        workspace = self.ws
        source_pages = workspace.pages
        try:
            indices = workspace.extract_indices(range_text)
        except ValueError as exc:
            QMessageBox.information(self, tr('抽取'), str(exc))
            return
        if delete_after and len(indices) >= len(source_pages):
            self.statusBar().showMessage(tr('至少保留 1 页才能保存。'), 4000)
            return
        title = tr('提取并删除页面') if delete_after else tr('抽取为')
        suggested = Path(export_path(self._extract_default_name(indices)))
        # 仅在已知输出目录内避让重名。用户另选目录或手动改名时沿用保存框的覆盖确认。
        if suggested.is_absolute():
            from app.output import available_path
            suggested = available_path(suggested, '.pdf')
        path, _ = QFileDialog.getSaveFileName(self, title, str(suggested), "PDF (*.pdf)")
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        if workspace.blocks_export_to(path):
            QMessageBox.warning(
                self,
                tr('不能覆盖来源'),
                tr('抽取写出的是另一个文件，不能覆盖当前文档或本次用过的源文件。请另选位置。'),
            )
            return
        try:
            pages = [source_pages[i] for i in indices]
            result = self._write_pdf(pages, path, tr('抽取页面'))
        except PdfError as exc:
            QMessageBox.warning(self, tr('抽取失败'), str(exc))
            return
        if result is None:
            return

        name = os.path.basename(result.path)
        if not delete_after:
            self.statusBar().showMessage(tr('已抽取到 {p0}', p0=name))
        elif (self.ws is not workspace or workspace.pages is not source_pages
              or workspace.target_indices() != indices or self.store.operation_reason(source_pages, "modify")):
            QMessageBox.information(self, title, tr('已提取到 {p0}。文档或选区已变化，未删除页面。', p0=name))
        else:
            workspace.delete_selected()
            # 立即刷新，避免撤销栈排队的刷新覆盖下方提示。
            self._undo_refresh_timer.stop()
            self.refresh()
            message = tr('已提取到 {p0}，已从当前文档删除所选页，可撤销', p0=name)
            self.statusBar().showMessage(self.shortcut_manager.hint('edit.undo', message), 8000)
        self._show_export_success(str(Path(result.path).parent), path=result.path)
        self._show_write_notes((result,))

    def _split_groups(self) -> list[list[int]]:
        self._ensure_tools()
        return self.split_options.groups(len(self.ws.pages))

    def split_selected_page(self) -> None:
        from app.pagesplitui import split_pages
        split_pages(self)

    def crop_pages(self):
        from app.pagecropui import crop_pages
        crop_pages(self)

    def resize_pages(self):
        from app.pagetoolsui import resize_pages
        resize_pages(self)

    def open_seam_stamps(self):
        from app.seamstampui import open_seam_stamps
        open_seam_stamps(self)

    def open_annotation_crop(self):
        from app.annotcropui import open_annotation_crop
        open_annotation_crop(self)

    def open_deskew(self):
        from app.deskewui import open_deskew
        open_deskew(self)

    def open_whitening(self):
        from app.scanwhiteui import open_whitening
        open_whitening(self)

    def open_color_cleanup(self):
        from app.colorcleanupui import open_color_cleanup
        open_color_cleanup(self)

    def split(self) -> None:
        if not self._allow_operation("modify") or not self._allow_operation("copy"):
            return
        if not self.ws.pages:
            QMessageBox.information(self, tr('拆分'), tr('工作区没有页面'))
            return
        try:
            groups = self._split_groups()
        except ValueError as exc:
            QMessageBox.information(self, tr('拆分'), str(exc))
            return
        folder = QFileDialog.getExistingDirectory(self, tr('选择输出目录'), str(output_directory() or ''))
        if not folder:
            return
        stem = os.path.splitext(os.path.basename(self.ws.path or tr('拆分')))[0]
        dests = [os.path.join(folder, f"{stem}_{i}.pdf") for i in range(1, len(groups) + 1)]
        blocked = [d for d in dests if self.ws.blocks_export_to(d)]
        if blocked:
            names = "、".join(os.path.basename(p) for p in blocked[:4])
            QMessageBox.warning(
                self,
                tr('不能覆盖来源'),
                tr('拆分写出的是新文件，不能覆盖当前文档或本次用过的源文件。\n受阻：{p0}', p0=f'{names}'),
            )
            return
        existing = [d for d in dests if os.path.exists(d)]
        if existing:
            mode = self._ask_split_conflicts(existing)
            planned = apply_output_conflicts(groups, dests, mode)
            if planned is None:
                return
            groups, dests = planned
        try:
            pages = list(self.ws.pages)
            results = self._write_pdf(pages, None, tr('拆分 PDF'), groups=groups, dests=dests)
            if results is not None:
                self.statusBar().showMessage(tr('已写出 {p0} 个文件，工作区未改动', p0=f'{len(results)}'))
                self._show_write_notes(results)
                if results:
                    self._show_export_success(folder, path=results[0].path if len(results) == 1 else '')
                    self._open_output_folder(os.path.dirname(results[0].path))
        except PdfError as exc:
            QMessageBox.warning(self, tr('拆分失败'), str(exc) + tr('\n已完整写出的文件会保留。'))

    def _ask_split_conflicts(self, existing: list[str]) -> str:
        box = QMessageBox(self)
        box.setWindowTitle(tr('文件已存在'))
        names = "、".join(os.path.basename(p) for p in existing[:6])
        extra = "…" if len(existing) > 6 else ""
        box.setText(tr('目标位置已有 {p0} 个同名文件。', p0=f'{len(existing)}'))
        box.setInformativeText(tr('{p0}{p1}\n覆盖会替换这些文件；签名与权限检查不通过的目标不会覆盖。', p0=f'{names}', p1=f'{extra}'))
        overwrite = box.addButton(tr('覆盖'), QMessageBox.ButtonRole.AcceptRole)
        skip = box.addButton(tr('跳过'), QMessageBox.ButtonRole.ActionRole)
        box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(skip)
        box.exec()
        clicked = box.clickedButton()
        if clicked is overwrite:
            return "overwrite"
        if clicked is skip:
            return "skip"
        return "cancel"

    def convert_to_excel(self, *, choose_settings=False) -> None:
        if getattr(self, '_conv_thread', None) is not None or getattr(self, '_task_dialog', None) is not None:
            return
        workspace, store = self.ws, self.store
        if not workspace.pages:
            QMessageBox.information(self, tr('转换为 Excel'), tr('工作区没有页面，请先打开或拖入 PDF。'))
            return

        self._ensure_tools()
        settings = self.excel_options
        dialog = None
        try:
            if choose_settings:
                from app.exportdialogs import ExcelExportDialog
                dialog = ExcelExportDialog(workspace, self)
                dialog.options.copy_from(settings)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                settings = dialog.options
            indices = list(settings.indices(workspace))
            content_mode = settings.content.currentData()
            if dialog is not None:
                self.excel_options.copy_from(settings)
        except ValueError as exc:
            QMessageBox.warning(self, tr('页码错误'), str(exc))
            return
        finally:
            if dialog is not None:
                dialog.deleteLater()
                # Release the shortcut bindings before the dialog's Python references are collected.
                QCoreApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)

        target_pages = [workspace.pages[i] for i in indices]
        from app.pdf2excel.preflight import scan_pages

        self._finish_document_checks(target_pages)
        try:
            scanned = run_operation(
                self, tr('检查 Excel 转换页面'),
                lambda progress, cancel: scan_pages(store, target_pages, progress, cancel),
                cancellable=True,
            )
        except OperationCancelled:
            self.statusBar().showMessage(tr('已取消检查扫描页，未生成 Excel。'), 6000)
            return
        except Exception as exc:
            QMessageBox.warning(self, tr('转换提示'), tr('无法检查转换页面：{p0}', p0=str(exc)))
            return

        ocr_runtime = None
        if scanned:
            box = QMessageBox(QMessageBox.Icon.Warning, tr('发现扫描页'),
                              tr('所选 {p0} 页中有 {p1} 页可能是扫描件。',
                                 p0=len(target_pages), p1=len(scanned)), parent=self)
            box.setInformativeText(tr('直接转换可能无法提取这些页面的表格和可编辑文字。可先在本机识别，原 PDF 不会改动。'))
            recognize = box.addButton(tr('OCR 后转换（推荐）'), QMessageBox.ButtonRole.AcceptRole)
            skip = box.addButton(tr('忽略并直接转换'), QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(recognize)
            box.exec()
            clicked = box.clickedButton()
            box.deleteLater()
            if clicked is recognize:
                from app.ocr.contracts import OCRError
                from app.ocr.model_manager import default_runtime_dir
                from app.ocrui import install_local_runtime

                reason = store.operation_reason([target_pages[i] for i in scanned], 'content_edit')
                if reason:
                    QMessageBox.information(self, tr('无法识别扫描页'), reason)
                    return
                try:
                    ocr_runtime = default_runtime_dir()
                    if not (ocr_runtime / 'manifest.json').is_file():
                        if QMessageBox.question(
                                self, tr('需要 OCR 包'),
                                tr('尚未安装本地 OCR 包。是否选择官方离线 ZIP 安装？安装成功后将继续本次转换。'),
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                QMessageBox.StandardButton.Yes) != QMessageBox.StandardButton.Yes or not install_local_runtime(self):
                            self.statusBar().showMessage(tr('未安装 OCR 包，本次转换未开始。'), 6000)
                            return
                        ocr_runtime = default_runtime_dir()
                except OCRError as exc:
                    QMessageBox.warning(self, tr('无法识别扫描页'), str(exc))
                    return
            elif clicked is not skip:
                return

        source_path = workspace.path
        default_name = tr('表格导出.xlsx') if content_mode == 'tables' else tr('内容导出.xlsx')
        if source_path:
            base = os.path.splitext(os.path.basename(source_path))[0]
            default_name = f"{base}.xlsx"
        # 完整未编辑的 PDF 可由转换线程直接读取，其余情况由工作区页面生成临时副本。
        can_use_source = (
            not workspace.dirty and source_path and not source_path.lower().endswith('.ofd')
            and indices == list(range(len(workspace.pages)))
        )
        source_pdf = source_path if can_use_source else None

        out_path, _ = QFileDialog.getSaveFileName(
            self, tr('导出 Excel'), export_path(default_name, default_to_downloads=True), tr('Excel 工作簿 (*.xlsx)'),
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not out_path:
            return
        if not out_path.lower().endswith('.xlsx'):
            out_path += '.xlsx'

        from app.output import stamp
        try:
            # Pin the version before asking for consent and keep it through OCR and commit.
            expected_target = stamp(out_path)
            if store.is_source_destination(out_path) or workspace.blocks_export_to(out_path):
                QMessageBox.warning(self, tr('不能覆盖来源'), tr('请选择新的 Excel 文件名，不能覆盖源文档。'))
                return
        except OSError as exc:
            QMessageBox.warning(self, tr('转换提示'), str(exc))
            return
        if expected_target is not None and QMessageBox.question(
                self, tr('覆盖现有 Excel？'),
                tr('“{p0}”已存在，是否覆盖？', p0=os.path.basename(out_path)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return

        prog = TaskProgressDialog(tr('PDF 转 Excel'), self, cancellable=True)
        prog.show()

        thread = ConversionThread(source_pdf, out_path, None, self,
                                  store=store, pages=target_pages, content_mode=content_mode,
                                  expected_target=expected_target, ocr_runtime=ocr_runtime,
                                  scan_indices=scanned if ocr_runtime is not None else (),
                                  recheck_existing=(not scanned or ocr_runtime is not None)
                                  and not store.operation_reason(target_pages, 'content_edit'))
        self._conv_thread = thread
        self._conv_prog = prog

        def on_progress(cur: int, tot: int, msg: str):
            if hasattr(self, "_conv_prog") and self._conv_prog is not None:
                self._conv_prog.update_progress(cur, tot, msg)

        def cleanup():
            if hasattr(self, "_conv_prog") and self._conv_prog is not None:
                self._conv_prog.complete()
                self._conv_prog.deleteLater()
                self._conv_prog = None
            held = getattr(self, "_conv_thread", None)
            if held is not None:
                held.deleteLater()
                self._conv_thread = None

        def on_finished():
            result, report = thread.result, thread.report
            error_message = thread.error_message
            cleanup()
            if error_message:
                self._clear_export_notice()
                QMessageBox.warning(self, tr('转换提示'), error_message)
                return
            if not result.tables and not result.pages_exported:
                self._clear_export_notice()
                QMessageBox.warning(
                    self,
                    tr('未检测到表格'),
                    tr('所选页面中未检测到可提取的表格，未生成或覆盖 Excel 文件。\n跳过页面：{p0}。\n可选择“全部内容”保留正文与图片；扫描文字需先完成 OCR。', p0=f'{result.pages_skipped}'),
                )
                return

            folder = str(Path(out_path).parent)
            self.statusBar().showMessage(tr('已导出 Excel: {p0}', p0=f'{os.path.basename(out_path)}'))
            if not report.warning_count and not result.pages_skipped and result.pages_exported == len(target_pages):
                self._show_export_success(folder, path=out_path)
                return

            page_summary = tr('共导出页面：{p0} 页\n', p0=f'{result.pages_exported}') if result.include_all_content else ""
            msg = (
                tr('转换完成！\n已生成：{p0}\n{p1}共提取表格：{p2} 个\n转换摘要：{p3}', p0=f'{os.path.basename(out_path)}', p1=f'{page_summary}', p2=f'{len(result.tables)}', p3=f'{report.summary_text}')
            )
            if report.warning_count > 0:
                msg += tr('\n提示：有 {p0} 条提示，可展开详细信息查看。', p0=f'{report.warning_count}')
            details = list(result.warnings)
            for table_report in report.tables:
                details.extend(
                    tr('第 {p0} 页 / 表格 {p1}：{p2}', p0=f'{table_report.page_no}', p1=f'{table_report.table_index + 1}', p2=f'{warning}')
                    for warning in table_report.warnings
                )
            self._show_export_details(tr('转换提示'), msg, folder, details=details)

        def on_cancel():
            thread.cancel()

        thread.progress.connect(on_progress, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(on_finished, Qt.ConnectionType.QueuedConnection)
        prog.canceled.connect(on_cancel)

        thread.start()

    def dragEnterEvent(self, event) -> None:
        if _document_paths_from_mime(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        paths = _document_paths_from_mime(event.mimeData())
        if paths:
            pos = event.position().toPoint()
            image_document = self.ws.path is None and any(_is_image_path(ref.source_path) for ref in self.ws.pages)
            if self.ws.pages and (any(_is_image_path(path) for path in paths) or image_document
                                  or (self._in_arrange() and self.stack.geometry().contains(pos))):
                self.insert_dropped_files(paths, at_index=len(self.ws.pages), target_view=self.arrange_view)
            else:
                self.open_files_in_tabs(paths)
        event.acceptProposedAction()

    def exit_reader(self):
        self._exiting = True
        try:
            return self.close()
        finally:
            self._exiting = False

    def install_update(self, package):
        if self.updates.managed_by_store:
            return
        self._pending_installer = package
        try:
            if self.close():
                QApplication.instance().quit()
            elif not getattr(self, '_workflow_waiting', False):
                self.statusBar().showMessage(tr('更新尚未安装，可稍后从更新窗口继续。'), 6500)
        finally:
            self._pending_installer = None

    def closeEvent(self, event) -> None:
        if (self._saving or self._confirming_leave or self.updates.downloading
                or getattr(self, '_workflow_waiting', False) or getattr(self, "_task_dialog", None) is not None):
            event.ignore()
            return
        if getattr(self, "_conv_thread", None) is not None:
            self._conv_prog.request_cancel()
            self.statusBar().showMessage(tr('正在取消转换，结束后可关闭窗口'))
            event.ignore()
            return
        reading_tab = self._active_tab()
        self._save_current_tab_state()
        if getattr(self, '_workflow_resume_close', False) or self._confirm_leave_all_tabs():
            # Workflow edits can veto closing. Keep this reader alive while its
            # child unwinds and do not ask twice about the same document edits.
            session = getattr(self, '_workflow_session', None)
            if session is not None and session.request_close():
                event.ignore()
                return
            package = getattr(self, '_pending_installer', None)
            if package is not None:
                try:
                    run_operation(self, tr('正在启动更新安装程序'), lambda progress: package.launch(), show_delay_ms=0)
                except (OSError, ValueError) as exc:
                    self.updates.downloaded = None
                    QMessageBox.warning(self, tr('未能启动更新'), str(exc) + '\n' + tr('可重试，或前往蓝奏云手动更新。'))
                    event.ignore()
                    return
            if reading_tab is not None:
                self.reading_history.touch(reading_tab.ws.path, existing_only=True)
            self._history_timer.stop()
            self._clipboard_cleanup_timer.stop()
            self._closing = True
            if self._aloud is not None:
                self._aloud.stop()
            if hasattr(self, 'attachments_panel'):
                self.attachments_panel.stop_loading()
            if hasattr(self, 'annotations_panel'):
                self.annotations_panel.stop_loading()
            self.reader_interaction.reset()
            QApplication.instance().removeEventFilter(self)
            self._preparation_timer.stop()
            if self.arrange_preview is not None:
                self.arrange_preview.shutdown()
            self.preview_view.viewport().removeEventFilter(self._viewport_filter)
            self.left_view.viewport().removeEventFilter(self._viewport_filter)
            self.updates.stop()
            self.reading_orb.shutdown()
            self.immersive.shutdown()
            self._save_ui_preferences()
            self.search_bar.cancel()
            self._undo_refresh_timer.stop()
            self._reading_timer.stop()
            self._reading_settle_timer.stop()
            self._preview_timer.stop()
            self._view_zoom_timer.stop()
            self._zoom_animation.stop()
            self._detail_timer.stop()
            self._render_status_timer.stop()
            self._render_show_timer.stop()
            self._render_hide_timer.stop()
            if hasattr(self, "arrange_view"):
                self.arrange_view._drop_fade.stop()
                self.arrange_view._zoom_settle_timer.stop()
            if hasattr(self, "left_view"):
                self.left_view._zoom_settle_timer.stop()
            self._neighbor_pending.clear()
            self._preview_key = None
            self._invalidate_detail_requests()
            self.rendering.close()
            self._reading_cache.close()
            self.region_capture.cancel()
            self.text_selection.clear()
            if getattr(self, '_translation', None) is not None:
                self._translation.shutdown()
            for handler in (self.text_selection, self.search_bar):
                self.preview_view.removeEventFilter(handler)
                self.preview_view.viewport().removeEventFilter(handler)
            self.reader_interaction.detach_filters()
            if hasattr(self, 'image_tools'):
                self.image_tools.detach_filters()
            for handler in (self.reader_interaction, getattr(self, 'image_tools', None)):
                if handler is not None:
                    QGuiApplication.instance().removeEventFilter(handler)
            if hasattr(self, "annotation_tools"):
                self.annotation_tools.deactivate()
                self.annotation_tools.remove_view_filters()
            # The store synchronizes its own document locks. Do not wait for other
            # windows' jobs or start a nested event loop during Qt window close.
            self.store.close_all()
            self._opened_attachments.clear()
            self._window_settings.setValue("mainWindow/geometry", self.immersive._geometry
                if self.immersive.fullscreen else self.saveGeometry())
            self._window_settings.sync()
            if (getattr(self, '_allow_quick_start', False) and not getattr(self, '_exiting', False)
                    and package is None and not QApplication.instance().isSavingSession()):
                from app.instance import quick_start_enabled
                if quick_start_enabled(self._window_settings):
                    from app.quickstart import park_reader
                    park_reader(self)
            event.accept()
        else:
            event.ignore()
