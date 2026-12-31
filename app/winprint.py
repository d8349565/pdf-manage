"""Windows 原生打印机属性（DEVMODE）读写与 GDI 落纸辅助模块。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import math
import sys

from app import APP_NAME

DM_ORIENTATION = 0x00000001
DM_PAPERSIZE = 0x00000002
DM_PAPERLENGTH = 0x00000004
DM_PAPERWIDTH = 0x00000008
DM_COPIES = 0x00000100
DM_DEFAULTSOURCE = 0x00000200
DM_PRINTQUALITY = 0x00000400
DM_COLOR = 0x00000800
DM_DUPLEX = 0x00001000
DM_FORMNAME = 0x00010000
DM_MEDIATYPE = 0x02000000

DM_OUT_BUFFER = 2
DM_IN_PROMPT = 4
DM_IN_BUFFER = 8

IDOK = 1
IDCANCEL = 2

DMORIENT_PORTRAIT = 1
DMORIENT_LANDSCAPE = 2

DMDUP_SIMPLEX = 1
DMDUP_VERTICAL = 2
DMDUP_HORIZONTAL = 3

DMCOLOR_MONOCHROME = 1
DMCOLOR_COLOR = 2

HORZRES = 8
VERTRES = 10
LOGPIXELSX = 88
LOGPIXELSY = 90
PHYSICALWIDTH = 110
PHYSICALHEIGHT = 111
PHYSICALOFFSETX = 112
PHYSICALOFFSETY = 113

HALFTONE = 4
DIB_RGB_COLORS = 0
SRCCOPY = 0x00CC0020
BI_RGB = 0
PS_SOLID = 0
NULL_BRUSH = 5

_DUPLEX_TO_WIN = {
    "none": DMDUP_SIMPLEX,
    "long_edge": DMDUP_VERTICAL,
    "short_edge": DMDUP_HORIZONTAL,
}
_WIN_TO_DUPLEX = {value: key for key, value in _DUPLEX_TO_WIN.items()}

_COLOR_TO_WIN = {
    "grayscale": DMCOLOR_MONOCHROME,
    "color": DMCOLOR_COLOR,
}
_WIN_TO_COLOR = {value: key for key, value in _COLOR_TO_WIN.items()}

_ORIENT_TO_WIN = {
    "portrait": DMORIENT_PORTRAIT,
    "landscape": DMORIENT_LANDSCAPE,
}
_WIN_TO_ORIENT = {value: key for key, value in _ORIENT_TO_WIN.items()}


def is_supported() -> bool:
    return sys.platform == "win32"


class _PrinterFields(ctypes.Structure):
    _fields_ = [
        ("dmOrientation", ctypes.c_short),
        ("dmPaperSize", ctypes.c_short),
        ("dmPaperLength", ctypes.c_short),
        ("dmPaperWidth", ctypes.c_short),
        ("dmScale", ctypes.c_short),
        ("dmCopies", ctypes.c_short),
        ("dmDefaultSource", ctypes.c_short),
        ("dmPrintQuality", ctypes.c_short),
    ]


class _DisplayFields(ctypes.Structure):
    _fields_ = [
        ("dmPositionX", ctypes.c_long),
        ("dmPositionY", ctypes.c_long),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
    ]


class _DevModeUnion1(ctypes.Union):
    _anonymous_ = ("printer",)
    _fields_ = [
        ("printer", _PrinterFields),
        ("display", _DisplayFields),
    ]


class _DevModeUnion2(ctypes.Union):
    _fields_ = [
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmNup", wintypes.DWORD),
    ]


class DEVMODEW(ctypes.Structure):
    _anonymous_ = ("u1", "u2")
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("u1", _DevModeUnion1),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("u2", _DevModeUnion2),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


class DOCINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_int),
        ("lpszDocName", wintypes.LPCWSTR),
        ("lpszOutput", wintypes.LPCWSTR),
        ("lpszDatatype", wintypes.LPCWSTR),
        ("fwType", wintypes.DWORD),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


@dataclass(frozen=True)
class DevModeInfo:
    device_name: str = ""
    form_name: str = ""
    paper_windows_id: int = 0
    paper_width_mm: float | None = None
    paper_length_mm: float | None = None
    orientation: str | None = None
    copies: int | None = None
    duplex: str | None = None
    color_mode: str | None = None


_WINSPOOL = None
_GDI32 = None


def _winspool():
    global _WINSPOOL
    if _WINSPOOL is None:
        if not is_supported():
            raise RuntimeError("当前平台不支持 Windows 打印机属性设置。")
        dll = ctypes.WinDLL("winspool.drv", use_last_error=True)
        dll.OpenPrinterW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
        dll.OpenPrinterW.restype = wintypes.BOOL
        dll.ClosePrinter.argtypes = [wintypes.HANDLE]
        dll.ClosePrinter.restype = wintypes.BOOL
        dll.DocumentPropertiesW.argtypes = [
            wintypes.HWND,
            wintypes.HANDLE,
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dll.DocumentPropertiesW.restype = ctypes.c_long
        _WINSPOOL = dll
    return _WINSPOOL


def _gdi32():
    global _GDI32
    if _GDI32 is None:
        if not is_supported():
            raise RuntimeError("当前平台不支持 Windows 打印输出。")
        dll = ctypes.WinDLL("gdi32.dll", use_last_error=True)
        dll.CreateICW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]
        dll.CreateICW.restype = wintypes.HDC
        dll.CreateDCW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]
        dll.CreateDCW.restype = wintypes.HDC
        dll.ResetDCW.argtypes = [wintypes.HDC, ctypes.c_void_p]
        dll.ResetDCW.restype = wintypes.HDC
        dll.DeleteDC.argtypes = [wintypes.HDC]
        dll.DeleteDC.restype = wintypes.BOOL
        dll.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
        dll.GetDeviceCaps.restype = ctypes.c_int
        dll.StartDocW.argtypes = [wintypes.HDC, ctypes.POINTER(DOCINFOW)]
        dll.StartDocW.restype = ctypes.c_int
        dll.EndDoc.argtypes = [wintypes.HDC]
        dll.EndDoc.restype = ctypes.c_int
        dll.AbortDoc.argtypes = [wintypes.HDC]
        dll.AbortDoc.restype = ctypes.c_int
        dll.StartPage.argtypes = [wintypes.HDC]
        dll.StartPage.restype = ctypes.c_int
        dll.EndPage.argtypes = [wintypes.HDC]
        dll.EndPage.restype = ctypes.c_int
        dll.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
        dll.SetStretchBltMode.restype = ctypes.c_int
        dll.SetBrushOrgEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        dll.SetBrushOrgEx.restype = wintypes.BOOL
        dll.SaveDC.argtypes = [wintypes.HDC]
        dll.SaveDC.restype = ctypes.c_int
        dll.RestoreDC.argtypes = [wintypes.HDC, ctypes.c_int]
        dll.RestoreDC.restype = wintypes.BOOL
        dll.IntersectClipRect.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.IntersectClipRect.restype = ctypes.c_int
        dll.StretchDIBits.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(BITMAPINFO),
            wintypes.UINT,
            wintypes.DWORD,
        ]
        dll.StretchDIBits.restype = ctypes.c_int
        dll.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.DWORD]
        dll.CreatePen.restype = wintypes.HGDIOBJ
        dll.GetStockObject.argtypes = [ctypes.c_int]
        dll.GetStockObject.restype = wintypes.HGDIOBJ
        dll.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        dll.SelectObject.restype = wintypes.HGDIOBJ
        dll.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        dll.DeleteObject.restype = wintypes.BOOL
        dll.Rectangle.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.Rectangle.restype = wintypes.BOOL
        _GDI32 = dll
    return _GDI32


def _header_size() -> int:
    return ctypes.sizeof(DEVMODEW)


def _min_header_size() -> int:
    # 所有需要读写的标准打印字段均位于 dmFormName（含）之前，兼容旧驱动较短的 dmSize（如 188/212 字节）。
    return DEVMODEW.dmFormName.offset + DEVMODEW.dmFormName.size


def _read_header(data: bytes | bytearray) -> tuple[DEVMODEW, int]:
    min_size = _min_header_size()
    if not isinstance(data, (bytes, bytearray)) or len(data) < min_size:
        raise ValueError("打印机属性数据无效。")
    full = bytearray(_header_size())
    head_len = min(len(data), _header_size())
    full[:head_len] = data[:head_len]
    dm = DEVMODEW.from_buffer_copy(full)
    if dm.dmSize < min_size or dm.dmSize > len(data):
        raise ValueError("打印机属性头长度异常。")
    if dm.dmSize < head_len:
        full = bytearray(_header_size())
        full[:dm.dmSize] = data[:dm.dmSize]
        dm = DEVMODEW.from_buffer_copy(full)
    return dm, min(int(dm.dmSize), _header_size())


def parse_devmode(data: bytes) -> DevModeInfo:
    dm, _ = _read_header(data)
    fields = int(dm.dmFields)
    paper_id = int(dm.dmPaperSize) if (fields & DM_PAPERSIZE) and dm.dmPaperSize > 0 else 0
    width_mm = dm.dmPaperWidth / 10.0 if (fields & DM_PAPERWIDTH) and dm.dmPaperWidth > 0 else None
    length_mm = dm.dmPaperLength / 10.0 if (fields & DM_PAPERLENGTH) and dm.dmPaperLength > 0 else None
    orient = _WIN_TO_ORIENT.get(int(dm.dmOrientation)) if (fields & DM_ORIENTATION) else None
    copies = int(dm.dmCopies) if (fields & DM_COPIES) and dm.dmCopies >= 1 else None
    duplex = _WIN_TO_DUPLEX.get(int(dm.dmDuplex)) if (fields & DM_DUPLEX) else None
    color = _WIN_TO_COLOR.get(int(dm.dmColor)) if (fields & DM_COLOR) else None
    return DevModeInfo(
        device_name=dm.dmDeviceName.strip(),
        form_name=dm.dmFormName.strip(),
        paper_windows_id=paper_id,
        paper_width_mm=width_mm,
        paper_length_mm=length_mm,
        orientation=orient,
        copies=copies,
        duplex=duplex,
        color_mode=color,
    )


def patch_devmode(
    data: bytes,
    *,
    paper_windows_id: int | None = None,
    paper_size_mm: tuple[float, float] | None = None,
    orientation: str | None = None,
    copies: int | None = None,
    duplex: str | None = None,
    color_mode: str | None = None,
) -> bytes:
    """在保留驱动私有段（dmDriverExtra）的前提下，仅更新指定的标准 DEVMODE 字段。"""
    dm, copy_len = _read_header(data)
    raw = bytearray(data)

    if paper_windows_id is not None and paper_windows_id > 0:
        dm.dmPaperSize = int(paper_windows_id)
        dm.dmFields = (int(dm.dmFields) | DM_PAPERSIZE) & ~(DM_PAPERWIDTH | DM_PAPERLENGTH | DM_FORMNAME)
        dm.dmFormName = ""
    elif paper_windows_id == 0 and paper_size_mm is not None:
        width_mm, height_mm = paper_size_mm
        if width_mm > 0 and height_mm > 0:
            dm.dmPaperSize = 0
            dm.dmPaperWidth = max(1, int(round(width_mm * 10.0)))
            dm.dmPaperLength = max(1, int(round(height_mm * 10.0)))
            dm.dmFields = (int(dm.dmFields) & ~(DM_PAPERSIZE | DM_FORMNAME)) | DM_PAPERWIDTH | DM_PAPERLENGTH
            dm.dmFormName = ""

    if orientation in _ORIENT_TO_WIN:
        dm.dmOrientation = _ORIENT_TO_WIN[orientation]
        dm.dmFields = int(dm.dmFields) | DM_ORIENTATION

    if copies is not None and copies >= 1:
        dm.dmCopies = max(1, min(int(copies), 32767))
        dm.dmFields = int(dm.dmFields) | DM_COPIES

    if duplex in _DUPLEX_TO_WIN:
        dm.dmDuplex = _DUPLEX_TO_WIN[duplex]
        dm.dmFields = int(dm.dmFields) | DM_DUPLEX

    if color_mode in _COLOR_TO_WIN:
        dm.dmColor = _COLOR_TO_WIN[color_mode]
        dm.dmFields = int(dm.dmFields) | DM_COLOR

    raw[:copy_len] = bytes(dm)[:copy_len]
    return bytes(raw)


def _open_printer(printer_name: str):
    spool = _winspool()
    handle = wintypes.HANDLE()
    if not spool.OpenPrinterW(printer_name, ctypes.byref(handle), None) or not handle.value:
        raise RuntimeError(f"无法打开打印机「{printer_name}」，请检查打印机连接与驱动状态。")
    return spool, handle


def _trim_devmode(raw: bytes) -> bytes:
    min_size = _min_header_size()
    if len(raw) < min_size:
        return raw
    try:
        dm, _ = _read_header(raw)
    except ValueError:
        return raw
    total = int(dm.dmSize) + int(dm.dmDriverExtra)
    if min_size <= total <= len(raw):
        return raw[:total]
    return raw


def _prepare_buffer(spool, handle, printer_name: str, devmode_bytes: bytes | None) -> tuple[ctypes.Array, int]:
    min_size = _min_header_size()
    required = int(spool.DocumentPropertiesW(None, handle, printer_name, None, None, 0))
    if required < min_size:
        raise RuntimeError(f"无法读取打印机「{printer_name}」的属性结构。")
    if devmode_bytes and len(devmode_bytes) >= min_size:
        try:
            dm, _ = _read_header(devmode_bytes)
            if int(dm.dmSize) + int(dm.dmDriverExtra) == len(devmode_bytes) and len(devmode_bytes) == required:
                return ctypes.create_string_buffer(devmode_bytes, required), required
        except ValueError:
            pass
    buf = ctypes.create_string_buffer(required)
    ret = int(spool.DocumentPropertiesW(None, handle, printer_name, buf, None, DM_OUT_BUFFER))
    if ret < 0:
        raise RuntimeError(f"无法获取打印机「{printer_name}」的默认属性。")
    return buf, required


def get_default_devmode(printer_name: str) -> bytes:
    spool, handle = _open_printer(printer_name)
    try:
        buf, _ = _prepare_buffer(spool, handle, printer_name, None)
        return _trim_devmode(buf.raw)
    finally:
        spool.ClosePrinter(handle)


def merge_devmode(
    printer_name: str,
    devmode_bytes: bytes | None,
    *,
    paper_windows_id: int | None = None,
    paper_size_mm: tuple[float, float] | None = None,
    orientation: str | None = None,
    copies: int | None = None,
    duplex: str | None = None,
    color_mode: str | None = None,
) -> bytes:
    spool, handle = _open_printer(printer_name)
    try:
        in_buf, size = _prepare_buffer(spool, handle, printer_name, devmode_bytes)
        patched = patch_devmode(
            in_buf.raw,
            paper_windows_id=paper_windows_id,
            paper_size_mm=paper_size_mm,
            orientation=orientation,
            copies=copies,
            duplex=duplex,
            color_mode=color_mode,
        )
        in_buf = ctypes.create_string_buffer(patched, size)
        out_buf = ctypes.create_string_buffer(size)
        ret = int(spool.DocumentPropertiesW(None, handle, printer_name, out_buf, in_buf, DM_IN_BUFFER | DM_OUT_BUFFER))
        if ret < 0:
            raise RuntimeError(f"打印机「{printer_name}」拒绝了所选的属性配置。")
        return _trim_devmode(out_buf.raw)
    finally:
        spool.ClosePrinter(handle)


def open_printer_properties(
    printer_name: str,
    hwnd: int = 0,
    devmode_bytes: bytes | None = None,
    *,
    paper_windows_id: int | None = None,
    paper_size_mm: tuple[float, float] | None = None,
    orientation: str | None = None,
    copies: int | None = None,
    duplex: str | None = None,
    color_mode: str | None = None,
) -> tuple[bytes, DevModeInfo, DevModeInfo] | None:
    """打开系统打印机属性/首选项窗口；确认后返回 (新 DEVMODE, 打开前信息, 确认后信息)，取消返回 None。

    注：DocumentPropertiesW(DM_IN_PROMPT) 为 Windows 模态属性页，阻塞期间由驱动自带消息循环托管父窗口。
    """
    spool, handle = _open_printer(printer_name)
    try:
        in_buf, size = _prepare_buffer(spool, handle, printer_name, devmode_bytes)
        patched = patch_devmode(
            in_buf.raw,
            paper_windows_id=paper_windows_id,
            paper_size_mm=paper_size_mm,
            orientation=orientation,
            copies=copies,
            duplex=duplex,
            color_mode=color_mode,
        )
        before_info = parse_devmode(patched)
        in_buf = ctypes.create_string_buffer(patched, size)
        out_buf = ctypes.create_string_buffer(size)
        parent = wintypes.HWND(int(hwnd)) if hwnd else None
        ret = int(
            spool.DocumentPropertiesW(
                parent,
                handle,
                printer_name,
                out_buf,
                in_buf,
                DM_IN_BUFFER | DM_IN_PROMPT | DM_OUT_BUFFER,
            )
        )
        if ret == IDCANCEL:
            return None
        if ret != IDOK:
            raise RuntimeError(f"无法打开打印机「{printer_name}」的属性窗口（错误码：{ret}）。")
        out_bytes = _trim_devmode(out_buf.raw)
        return out_bytes, before_info, parse_devmode(out_bytes)
    finally:
        spool.ClosePrinter(handle)


def query_dc_metrics(
    hdc: int, portrait: bool, margin_mm: float
) -> tuple[tuple[float, float, float, float, float, float], tuple[float, float, float, float]]:
    gdi = _gdi32()
    dpi_x = max(1, int(gdi.GetDeviceCaps(hdc, LOGPIXELSX)))
    dpi_y = max(1, int(gdi.GetDeviceCaps(hdc, LOGPIXELSY)))
    horz_res = max(1, int(gdi.GetDeviceCaps(hdc, HORZRES)))
    vert_res = max(1, int(gdi.GetDeviceCaps(hdc, VERTRES)))
    phys_w = max(horz_res, int(gdi.GetDeviceCaps(hdc, PHYSICALWIDTH)))
    phys_h = max(vert_res, int(gdi.GetDeviceCaps(hdc, PHYSICALHEIGHT)))
    off_x = max(0, int(gdi.GetDeviceCaps(hdc, PHYSICALOFFSETX)))
    off_y = max(0, int(gdi.GetDeviceCaps(hdc, PHYSICALOFFSETY)))

    width_mm = phys_w * 25.4 / dpi_x
    height_mm = phys_h * 25.4 / dpi_y
    hw_left = off_x * 25.4 / dpi_x
    hw_top = off_y * 25.4 / dpi_y
    hw_right = max(0.0, (phys_w - off_x - horz_res) * 25.4 / dpi_x)
    hw_bottom = max(0.0, (phys_h - off_y - vert_res) * 25.4 / dpi_y)

    margin = max(float(margin_mm), 0.0)
    left_mm = max(hw_left, margin)
    top_mm = max(hw_top, margin)
    right_mm = max(hw_right, margin)
    bottom_mm = max(hw_bottom, margin)

    # 额外边距换算为可打印区（HORZRES x VERTRES）内的像素缩进
    extra_left_px = max(0.0, left_mm - hw_left) * dpi_x / 25.4
    extra_top_px = max(0.0, top_mm - hw_top) * dpi_y / 25.4
    extra_right_px = max(0.0, right_mm - hw_right) * dpi_x / 25.4
    extra_bottom_px = max(0.0, bottom_mm - hw_bottom) * dpi_y / 25.4
    draw_w = max(1.0, horz_res - extra_left_px - extra_right_px)
    draw_h = max(1.0, vert_res - extra_top_px - extra_bottom_px)

    if portrait and width_mm > height_mm:
        width_mm, height_mm = height_mm, width_mm
        left_mm, top_mm, right_mm, bottom_mm = top_mm, right_mm, bottom_mm, left_mm
        draw_w, draw_h = draw_h, draw_w
    elif not portrait and height_mm > width_mm:
        width_mm, height_mm = height_mm, width_mm
        left_mm, top_mm, right_mm, bottom_mm = top_mm, right_mm, bottom_mm, left_mm
        draw_w, draw_h = draw_h, draw_w

    return (width_mm, height_mm, left_mm, top_mm, right_mm, bottom_mm), (extra_left_px, extra_top_px, draw_w, draw_h)


def query_devmode_geometry(
    printer_name: str,
    devmode_bytes: bytes,
    portrait: bool | None,
    margin_mm: float,
    *,
    paper_windows_id: int | None = None,
    paper_size_mm: tuple[float, float] | None = None,
) -> tuple[float, float, float, float, float, float]:
    """通过 CreateICW 在不发起打印任务的前提下读取当前 DEVMODE 的纸张尺寸与硬件边距（毫米）。"""
    if portrait is None:
        # Inspect the confirmed driver output before overriding paper or orientation.
        merged = devmode_bytes
    else:
        merged = merge_devmode(
            printer_name,
            devmode_bytes,
            paper_windows_id=paper_windows_id,
            paper_size_mm=paper_size_mm,
            orientation="portrait" if portrait else "landscape",
        )
    buf = ctypes.create_string_buffer(merged, len(merged))
    gdi = _gdi32()
    hic = gdi.CreateICW("WINSPOOL", printer_name, None, buf)
    if not hic:
        raise RuntimeError(f"无法读取打印机「{printer_name}」的纸张信息。")
    try:
        geometry, _ = query_dc_metrics(hic, portrait is not False, margin_mm)
        return geometry
    finally:
        gdi.DeleteDC(hic)


def _draw_qimage_to_dc(gdi, hdc, image, target_rect, clip_rect) -> None:
    from PyQt6.QtGui import QImage

    rgb32 = image if image.format() == QImage.Format.Format_RGB32 else image.convertToFormat(QImage.Format.Format_RGB32)
    src_w = rgb32.width()
    src_h = rgb32.height()
    if src_w <= 0 or src_h <= 0:
        return
    dst_x = int(round(target_rect.x()))
    dst_y = int(round(target_rect.y()))
    dst_w = max(1, int(round(target_rect.width())))
    dst_h = max(1, int(round(target_rect.height())))

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = src_w
    bmi.bmiHeader.biHeight = -src_h  # 顶向下位图，与 QImage 内存行序一致
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    bmi.bmiHeader.biSizeImage = src_w * src_h * 4

    ptr = rgb32.constBits()
    bits_addr = int(ptr)
    saved = gdi.SaveDC(hdc)
    try:
        gdi.IntersectClipRect(
            hdc,
            int(math.floor(clip_rect.left())),
            int(math.floor(clip_rect.top())),
            int(math.ceil(clip_rect.right())),
            int(math.ceil(clip_rect.bottom())),
        )
        gdi.SetStretchBltMode(hdc, HALFTONE)
        gdi.SetBrushOrgEx(hdc, 0, 0, None)
        copied = int(
            gdi.StretchDIBits(
                hdc,
                dst_x,
                dst_y,
                dst_w,
                dst_h,
                0,
                0,
                src_w,
                src_h,
                ctypes.c_void_p(bits_addr),
                ctypes.byref(bmi),
                DIB_RGB_COLORS,
                SRCCOPY,
            )
        )
        if copied <= 0:
            raise RuntimeError("向 Windows 打印驱动写入页面图像失败。")
    finally:
        if saved:
            gdi.RestoreDC(hdc, saved)


def _draw_border_to_dc(gdi, hdc, rect, width_px: int, grayscale: bool) -> None:
    # COLORREF 格式为 0x00BBGGRR
    colorref = 0x00737373 if grayscale else 0x008B7464
    pen = gdi.CreatePen(PS_SOLID, max(1, int(width_px)), colorref)
    if not pen:
        return
    old_pen = gdi.SelectObject(hdc, pen)
    old_brush = gdi.SelectObject(hdc, gdi.GetStockObject(NULL_BRUSH))
    try:
        gdi.Rectangle(
            hdc,
            int(round(rect.left())),
            int(round(rect.top())),
            int(round(rect.right())),
            int(round(rect.bottom())),
        )
    finally:
        gdi.SelectObject(hdc, old_pen)
        gdi.SelectObject(hdc, old_brush)
        gdi.DeleteObject(pen)


def require_orientation(portrait: bool, reported: str | None) -> None:
    """A driver may omit orientation, but an explicit opposite result is unsafe."""
    from app.i18n import tr
    from app.pdfio import PdfError
    if reported is not None and reported != ("portrait" if portrait else "landscape"):
        raise PdfError(tr("打印机未接受所选的纸张方向。请检查纸张大小和打印机属性后重试。"))


def print_faces_with_devmode(
    printer_name: str,
    devmode_bytes: bytes,
    faces: list[tuple[tuple[int | None, ...], bool]],
    store,
    pages,
    options,
    *,
    paper_windows_id: int | None = None,
    paper_size_mm: tuple[float, float] | None = None,
    duplex: str = "none",
    doc_name: str = APP_NAME,
    output_path: str | None = None,
    progress_callback=None,
    cancel_check=None,
) -> None:
    """使用用户确认的 Windows DEVMODE 通过原生 GDI 执行打印，完整保留驱动私有设置。"""
    from PyQt6.QtCore import QRectF
    from app.i18n import tr
    from app.output import check_cancel
    from app.pdfio import PdfError
    from app.printing import (
        MAX_PRINT_PIXELS,
        MAX_PRINT_PX,
        PRINT_DPI,
        SheetGeometry,
        _render_print_image,
        face_cells,
        print_content_rect,
    )

    check_cancel(cancel_check)
    if not faces:
        return

    requested_copies = max(1, int(options.copies))

    def prepare_modes(copies):
        modes = {}
        for portrait in dict.fromkeys(portrait for _, portrait in faces):
            check_cancel(cancel_check)
            try:
                mode = merge_devmode(
                    printer_name, devmode_bytes,
                    paper_windows_id=paper_windows_id,
                    paper_size_mm=paper_size_mm,
                    orientation="portrait" if portrait else "landscape",
                    copies=copies, duplex=duplex, color_mode=options.color_mode,
                )
                info = parse_devmode(mode)
            except Exception as exc:
                raise PdfError(str(exc)) from exc
            require_orientation(portrait, info.orientation)
            if options.manual_side and info.duplex not in (None, "none"):
                raise PdfError(tr('请在打印机属性中关闭自动双面打印。'))
            if duplex != "none" and info.duplex != duplex:
                raise PdfError("打印机未接受所选的双面装订方式。请检查纸张大小和打印机驱动中的双面设置后重试。")
            if copies > 1 and info.copies != copies:
                return None
            modes[portrait] = mode
        return modes

    # Validate both orientations before StartDoc, including any software-copy fallback.
    modes = prepare_modes(requested_copies)
    copy_passes = 1
    if modes is None:
        modes = prepare_modes(1)
        copy_passes = requested_copies
    merged = modes[faces[0][1]]
    gdi = _gdi32()
    dm_buf = ctypes.create_string_buffer(merged, len(merged))
    hdc = gdi.CreateDCW("WINSPOOL", printer_name, None, dm_buf)
    if not hdc:
        raise PdfError("无法启动打印任务，请检查打印机连接和驱动。")

    doc_started = False
    page_started = False
    total_faces = len(faces) * copy_passes
    try:
        geo_tuple, draw_tuple = query_dc_metrics(hdc, faces[0][1], options.margin_mm)
        geometry = SheetGeometry(*geo_tuple)
        draw_rect = QRectF(*draw_tuple)

        doc_info = DOCINFOW()
        doc_info.cbSize = ctypes.sizeof(DOCINFOW)
        doc_info.lpszDocName = doc_name
        doc_info.lpszOutput = output_path if output_path else None
        if int(gdi.StartDocW(hdc, ctypes.byref(doc_info))) <= 0:
            raise PdfError("无法启动打印任务，请检查打印机连接和驱动。")
        doc_started = True

        applied_portrait = faces[0][1]
        face_counter = 0
        for _copy in range(copy_passes):
            for indices, portrait in faces:
                check_cancel(cancel_check)
                if progress_callback:
                    progress_callback(face_counter, total_faces, f"正在发送第 {face_counter + 1} / {total_faces} 面")
                if portrait != applied_portrait:
                    merged = modes[portrait]
                    dm_buf = ctypes.create_string_buffer(merged, len(merged))
                    if not gdi.ResetDCW(hdc, dm_buf):
                        raise PdfError("切换页面打印方向失败，请检查打印机驱动状态。")
                    geo_tuple, draw_tuple = query_dc_metrics(hdc, portrait, options.margin_mm)
                    geometry = SheetGeometry(*geo_tuple)
                    draw_rect = QRectF(*draw_tuple)
                    applied_portrait = portrait

                if int(gdi.StartPage(hdc)) <= 0:
                    raise PdfError(f"发送第 {face_counter + 1} 页失败，请检查打印机状态。")
                page_started = True

                for page_index, cell in face_cells(draw_rect, indices, options):
                    check_cancel(cancel_check)
                    width_pt, height_pt = store.page_size(pages[page_index])
                    target = print_content_rect(
                        cell,
                        (width_pt, height_pt),
                        draw_rect.width() / geometry.content_width,
                        "fit" if options.booklet else options.scale_mode,
                        options.scale_percent,
                    )
                    wanted = int(geometry.content_width / 25.4 * PRINT_DPI * target.width() / draw_rect.width())
                    render_w = max(1, min(wanted, int(target.width()), MAX_PRINT_PX))
                    render_w = min(render_w, max(1, int(math.sqrt(MAX_PRINT_PIXELS * width_pt / max(height_pt, 1)))))
                    try:
                        if progress_callback:
                            progress_callback(
                                face_counter,
                                total_faces,
                                f"正在渲染第 {face_counter + 1} / {total_faces} 面（工作区第 {page_index + 1} 页）",
                            )
                        image = _render_print_image(store, pages[page_index], render_w, options.color_mode)
                    except Exception as exc:
                        raise PdfError(f"工作区第 {page_index + 1} 页渲染失败：{exc}") from exc
                    if image.isNull():
                        raise PdfError(f"工作区第 {page_index + 1} 页无法渲染，打印已停止。")
                    check_cancel(cancel_check)
                    try:
                        _draw_qimage_to_dc(gdi, hdc, image, target, cell)
                    except Exception as exc:
                        raise PdfError(str(exc)) from exc
                    if options.borders:
                        _draw_border_to_dc(
                            gdi,
                            hdc,
                            cell,
                            max(1, int(round(draw_rect.width() * 0.0007))),
                            options.color_mode == "grayscale",
                        )
                    del image

                if int(gdi.EndPage(hdc)) <= 0:
                    raise PdfError(f"提交第 {face_counter + 1} 页失败，请检查打印机状态。")
                page_started = False
                face_counter += 1
                if progress_callback and face_counter < total_faces:
                    progress_callback(face_counter, total_faces, f"已发送 {face_counter} / {total_faces} 面")

        check_cancel(cancel_check)
        if progress_callback:
            progress_callback(0, 0, "正在提交打印队列，请稍候")
        if int(gdi.EndDoc(hdc)) <= 0:
            raise PdfError("结束打印任务失败，请检查打印机队列。")
        doc_started = False
        if progress_callback:
            progress_callback(total_faces, total_faces, f"已发送 {total_faces} / {total_faces} 面")
    except Exception:
        if page_started:
            try:
                gdi.EndPage(hdc)
            except Exception:
                pass
        if doc_started:
            try:
                gdi.AbortDoc(hdc)
            except Exception:
                pass
        raise
    finally:
        gdi.DeleteDC(hdc)
