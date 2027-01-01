"""Tests for Windows printer properties (DEVMODE) dialog integration and GDI printing."""
from __future__ import annotations

import base64
import ctypes
from pathlib import Path
import sys

import pymupdf
import pytest
from PyQt6.QtCore import QEvent, QPoint
from PyQt6.QtGui import QPageSize
from PyQt6.QtPrintSupport import QPrinter, QPrinterInfo
from PyQt6.QtWidgets import QApplication, QMessageBox

from app import winprint
from app.pdfio import PdfStore
from app.printing import PrintDialog, PrintOptions, render_pages_to_printer
from app.workspace import Workspace


def _make_devmode(
    *,
    device_name: str = "Mock Printer",
    form_name: str = "A4",
    paper_id: int = 9,
    paper_width_mm: float | None = None,
    paper_length_mm: float | None = None,
    orientation: int = winprint.DMORIENT_PORTRAIT,
    copies: int = 1,
    duplex: int = winprint.DMDUP_SIMPLEX,
    color: int = winprint.DMCOLOR_COLOR,
    default_source: int = 7,
    media_type: int = 259,
    print_quality: int = -3,
    driver_extra: bytes = b"VENDOR-PRIVATE-TRAY-STAPLE-PAYLOAD-1234",
) -> bytes:
    dm = winprint.DEVMODEW()
    dm.dmDeviceName = device_name
    dm.dmSpecVersion = 0x0401
    dm.dmDriverVersion = 1
    dm.dmSize = ctypes.sizeof(winprint.DEVMODEW)
    dm.dmDriverExtra = len(driver_extra)
    fields = (
        winprint.DM_ORIENTATION
        | winprint.DM_COPIES
        | winprint.DM_DUPLEX
        | winprint.DM_COLOR
        | winprint.DM_DEFAULTSOURCE
        | winprint.DM_MEDIATYPE
        | winprint.DM_PRINTQUALITY
    )
    if paper_id > 0:
        dm.dmPaperSize = paper_id
        fields |= winprint.DM_PAPERSIZE
    if paper_width_mm is not None and paper_length_mm is not None:
        dm.dmPaperWidth = int(round(paper_width_mm * 10))
        dm.dmPaperLength = int(round(paper_length_mm * 10))
        fields |= winprint.DM_PAPERWIDTH | winprint.DM_PAPERLENGTH
    dm.dmFormName = form_name
    dm.dmOrientation = orientation
    dm.dmCopies = copies
    dm.dmDuplex = duplex
    dm.dmColor = color
    dm.dmDefaultSource = default_source
    dm.dmMediaType = media_type
    dm.dmPrintQuality = print_quality
    dm.dmFields = fields
    return bytes(dm) + driver_extra


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def dialog_case(qapp, tmp_path, monkeypatch):
    source = tmp_path / "sample.pdf"
    with pymupdf.open() as doc:
        for index in range(2):
            page = doc.new_page(width=595, height=842)
            page.draw_rect(page.rect, color=(0.95, 0.98, 0.96), fill=(0.95, 0.98, 0.96))
            page.insert_text((36, 60), f"Printer Properties Test Page {index + 1}", fontsize=18)
        doc.save(source)

    monkeypatch.setattr("app.printing.QPrinterInfo.availablePrinterNames", lambda: ["Printer Alpha", "Printer Beta"])
    monkeypatch.setattr("app.printing.QPrinterInfo.defaultPrinterName", lambda: "Printer Alpha")
    monkeypatch.setattr("app.printing.winprint.is_supported", lambda: True)

    store, ws = PdfStore(), Workspace()
    ws.open_replace(store.load(str(source)), str(source))
    yield ws, store, source
    for dialog in qapp.topLevelWidgets():
        if isinstance(dialog, PrintDialog) and dialog.store is store:
            dialog.deleteLater()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    ws.reset()
    store.close_all()


def test_patch_and_parse_devmode_preserves_driver_extra_and_non_overlapping_fields():
    extra = b"\x01\x02VENDOR-DRIVER-EXTRA-STAPLE-TRAY2\xff"
    original = bytearray(_make_devmode(default_source=4, media_type=261, print_quality=600, driver_extra=extra))
    winprint.DEVMODEW.from_buffer(original).dmFields |= winprint.DM_FORMNAME

    patched = winprint.patch_devmode(
        original,
        paper_windows_id=8,  # A3
        orientation="landscape",
        copies=3,
        duplex="short_edge",
        color_mode="grayscale",
    )
    assert len(patched) == len(original)
    assert patched[ctypes.sizeof(winprint.DEVMODEW):] == extra

    dm = winprint.DEVMODEW.from_buffer_copy(patched[:ctypes.sizeof(winprint.DEVMODEW)])
    assert not dm.dmFormName and not dm.dmFields & winprint.DM_FORMNAME
    assert dm.dmDefaultSource == 4
    assert dm.dmMediaType == 261
    assert dm.dmPrintQuality == 600

    info = winprint.parse_devmode(patched)
    assert info.paper_windows_id == 8
    assert info.orientation == "landscape"
    assert info.copies == 3
    assert info.duplex == "short_edge"
    assert info.color_mode == "grayscale"

    # paper_windows_id=None must keep custom paper intact
    custom = _make_devmode(paper_id=0, paper_width_mm=120.0, paper_length_mm=200.0, form_name="CustomReceipt", driver_extra=extra)
    kept = winprint.patch_devmode(custom, paper_windows_id=None, copies=2)
    kept_info = winprint.parse_devmode(kept)
    assert kept_info.paper_width_mm == pytest.approx(120.0)
    assert kept_info.paper_length_mm == pytest.approx(200.0)
    assert kept_info.copies == 2
    assert kept[ctypes.sizeof(winprint.DEVMODEW):] == extra


def test_printer_properties_cancel_and_error_keep_dialog_unchanged(dialog_case, monkeypatch):
    ws, store, _ = dialog_case
    dialog = PrintDialog(None, ws, store)
    try:
        assert dialog.btn_printer_props.isEnabled()
        before = dialog._collect_options()
        assert before.devmode_b64 == ""

        calls = []

        def fake_cancel(printer_name, **kwargs):
            calls.append((printer_name, kwargs))
            return None

        monkeypatch.setattr("app.printing.winprint.open_printer_properties", fake_cancel)
        dialog._open_printer_properties()
        assert len(calls) == 1
        assert calls[0][0] == "Printer Alpha"
        assert dialog._collect_options() == before

        warnings = []
        monkeypatch.setattr("app.printing.winprint.open_printer_properties",
                            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("driver busy")))
        monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: warnings.append((title, text)))
        dialog._open_printer_properties()
        assert warnings and "driver busy" in warnings[0][1]
        assert dialog._collect_options() == before
    finally:
        dialog.close()


def test_printer_properties_apply_syncs_controls_and_resets_on_printer_switch(dialog_case, qapp, monkeypatch):
    ws, store, _ = dialog_case
    dialog = PrintDialog(None, ws, store)
    dialog.resize(880, 600)
    dialog.show()
    qapp.processEvents()
    try:
        # Properties button stays visible inline next to printer combo without scrolling at 880x600.
        viewport = dialog.sidebar_scroll.viewport()
        top = dialog.btn_printer_props.mapTo(viewport, QPoint(0, 0))
        assert 0 <= top.y() and top.y() + dialog.btn_printer_props.height() <= viewport.height()

        extra = b"HUAWEI-PRIVATE-SETTINGS"
        before_dm = _make_devmode(paper_id=9, orientation=winprint.DMORIENT_PORTRAIT, copies=1,
                                  duplex=winprint.DMDUP_SIMPLEX, color=winprint.DMCOLOR_COLOR, driver_extra=extra)
        after_dm = _make_devmode(paper_id=8, orientation=winprint.DMORIENT_LANDSCAPE, copies=4,
                                 duplex=winprint.DMDUP_HORIZONTAL, color=winprint.DMCOLOR_MONOCHROME, driver_extra=extra)

        monkeypatch.setattr(
            "app.printing.winprint.open_printer_properties",
            lambda *args, **kwargs: (after_dm, winprint.parse_devmode(before_dm), winprint.parse_devmode(after_dm)),
        )
        monkeypatch.setattr(
            "app.printing.winprint.query_devmode_geometry",
            lambda printer, dm, portrait, margin_mm, **kw: (
                (297.0, 420.0, margin_mm, margin_mm, margin_mm, margin_mm)
                if portrait
                else (420.0, 297.0, margin_mm, margin_mm, margin_mm, margin_mm)
            ),
        )

        dialog._open_printer_properties()
        options = dialog._collect_options()
        assert options.paper == QPageSize.PageSizeId.A3
        assert options.orientation == "landscape"
        assert options.copies == 4
        assert options.duplex == "short_edge"
        assert options.color_mode == "grayscale"
        assert base64.b64decode(options.devmode_b64) == after_dm
        assert "已应用打印机属性" in dialog.label_summary.text()

        # Switching printer must discard previous printer's DEVMODE.
        dialog.combo_printer.setCurrentText("Printer Beta")
        switched = dialog._collect_options()
        assert switched.printer_name == "Printer Beta"
        assert switched.devmode_b64 == ""
        assert "已应用打印机属性" not in dialog.label_summary.text()
    finally:
        dialog.close()


@pytest.mark.parametrize("source", ["dimensions", "device", "form", "form_with_old_size", "no_id"])
def test_properties_sync_a3_short_edge_even_without_an_updated_paper_id(dialog_case, monkeypatch, source):
    ws, store, _ = dialog_case
    monkeypatch.setattr(QPrinterInfo, "isNull", lambda self: True)
    dialog = PrintDialog(None, ws, store)
    before = _make_devmode(paper_id=9, form_name="")
    after = _make_devmode(
        paper_id=0 if source == "no_id" else 9,
        form_name="A3" if source.startswith("form") else "",
        paper_width_mm=420 if source == "dimensions" else None,
        paper_length_mm=297 if source == "dimensions" else None,
        orientation=winprint.DMORIENT_LANDSCAPE, duplex=winprint.DMDUP_HORIZONTAL,
    )
    monkeypatch.setattr(winprint, "open_printer_properties", lambda *args, **kw:
                        (after, winprint.parse_devmode(before), winprint.parse_devmode(after)))

    def geometry(printer, mode, portrait, margin, *, paper_windows_id=None, **kwargs):
        assert mode == after
        if paper_windows_id is None and source in ("dimensions", "form"):
            raise RuntimeError("Driver size unavailable")
        if paper_windows_id is None:
            assert portrait is None  # Probe the driver's original mode, without overriding orientation.
        old_size = paper_windows_id == 9 or (paper_windows_id is None and source == "form_with_old_size")
        size = (210, 297) if old_size else (297.1, 419.9)
        return (*(size if portrait else size[::-1]), 4, 4, 4, 4)

    monkeypatch.setattr(winprint, "query_devmode_geometry", geometry)
    routed = []
    monkeypatch.setattr(winprint, "print_faces_with_devmode", lambda *args, **kw: routed.append(kw))
    monkeypatch.setattr("app.printing.sys.platform", "win32")
    monkeypatch.setattr(QPrinter, "outputFormat", lambda self: QPrinter.OutputFormat.NativeFormat)
    try:
        assert dialog._collect_options().paper == QPageSize.PageSizeId.A4
        dialog._open_printer_properties()
        options = dialog._collect_options()
        assert options.paper == QPageSize.PageSizeId.A3
        assert options.duplex == "short_edge"
        assert "横向 A3" in dialog.label_summary.text()
        assert dialog.canvas.geometries[False].width == pytest.approx(420, abs=0.2)
        assert base64.b64decode(options.devmode_b64) == after
        render_pages_to_printer(dialog.printer, store, ws.pages, options)
        assert routed[0]["paper_windows_id"] == 8 and routed[0]["duplex"] == "short_edge"

        dialog.combo_paper.setCurrentIndex(dialog.combo_paper.findData(QPageSize.PageSizeId.A4))
        assert "横向 A4" in dialog.label_summary.text()
        assert dialog.canvas.geometries[False].width == 297
    finally:
        dialog.close()


@pytest.mark.parametrize("width, height", [(120., 200.), (297., 420.)])
def test_printer_properties_keeps_auto_orientation_when_unchanged_and_supports_custom_driver_paper(
        dialog_case, monkeypatch, width, height):
    ws, store, _ = dialog_case
    dialog = PrintDialog(None, ws, store)
    try:
        assert dialog.combo_orient.currentData() == "auto"
        before_dm = _make_devmode(paper_id=9, orientation=winprint.DMORIENT_PORTRAIT)
        after_dm = _make_devmode(
            paper_id=256,
            paper_width_mm=width,
            paper_length_mm=height,
            form_name="自定义票据",
            orientation=winprint.DMORIENT_PORTRAIT,
        )
        monkeypatch.setattr(
            "app.printing.winprint.open_printer_properties",
            lambda *args, **kwargs: (after_dm, winprint.parse_devmode(before_dm), winprint.parse_devmode(after_dm)),
        )
        monkeypatch.setattr(
            "app.printing.winprint.query_devmode_geometry",
            lambda printer, dm, portrait, margin_mm, **kw: (
                (width, height, 4.0, 4.0, 4.0, 4.0) if portrait else (height, width, 4.0, 4.0, 4.0, 4.0)
            ),
        )

        dialog._open_printer_properties()
        options = dialog._collect_options()
        assert options.orientation == "auto"
        assert options.paper is None
        assert "自定义票据" in dialog.combo_paper.currentText()
        assert "自定义票据" in dialog.label_summary.text()
        assert dialog.canvas.geometries[True].width == pytest.approx(width)
        assert dialog.canvas.geometries[True].height == pytest.approx(height)
    finally:
        dialog.close()


def test_render_pages_to_printer_routes_devmode_to_windows_gdi(dialog_case, monkeypatch):
    ws, store, _ = dialog_case
    dm = _make_devmode(paper_id=9, copies=2, driver_extra=b"TRAY-3-SECRET")
    options = PrintOptions(
        printer_name="Printer Alpha",
        page_indices=[0, 1],
        paper=QPageSize.PageSizeId.A4,
        copies=2,
        devmode_b64=base64.b64encode(dm).decode("ascii"),
    )
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.NativeFormat)
    printer.setPrinterName("Printer Alpha")

    routed = []

    def fake_gdi_print(printer_name, devmode_bytes, faces, st, pgs, opts, **kwargs):
        routed.append((printer_name, devmode_bytes, faces, kwargs))

    monkeypatch.setattr("app.printing.winprint.print_faces_with_devmode", fake_gdi_print)
    monkeypatch.setattr("app.printing.sys.platform", "win32")

    render_pages_to_printer(printer, store, ws.pages, options)
    assert len(routed) == 1
    assert routed[0][0] == "Printer Alpha"
    assert routed[0][1] == dm
    assert len(routed[0][2]) == 2
    assert routed[0][3]["paper_windows_id"] == 9


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only native GDI print verification")
def test_real_windows_gdi_print_with_devmode_to_microsoft_pdf(tmp_path, qapp):
    printers = QPrinterInfo.availablePrinterNames()
    if "Microsoft Print to PDF" not in printers:
        pytest.skip("Microsoft Print to PDF is not installed on this machine")

    source = tmp_path / "gdi-source.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(50, 50, 545, 792), color=(0.1, 0.4, 0.35), fill=(0.1, 0.4, 0.35))
        page = doc.new_page(width=842, height=595)
        page.draw_rect(pymupdf.Rect(50, 50, 792, 545), color=(.7, .1, .1), fill=(.7, .1, .1))
        doc.save(source)

    store, ws = PdfStore(), Workspace()
    ws.open_replace(store.load(str(source)), str(source))
    out_pdf = tmp_path / "gdi-output.pdf"
    try:
        dm = winprint.get_default_devmode("Microsoft Print to PDF")
        geo = winprint.query_devmode_geometry("Microsoft Print to PDF", dm, True, 0.0, paper_windows_id=9)
        assert geo[0] == pytest.approx(210.0, abs=2.0)
        assert geo[1] == pytest.approx(297.0, abs=2.0)

        options = PrintOptions(
            printer_name="Microsoft Print to PDF",
            page_indices=[0, 1, 0],
            paper=QPageSize.PageSizeId.A4,
            borders=True,
        )
        winprint.print_faces_with_devmode(
            "Microsoft Print to PDF",
            dm,
            [((0,), True), ((1,), False), ((0,), True)],
            store,
            ws.pages,
            options,
            paper_windows_id=9,
            output_path=str(out_pdf),
        )
        assert out_pdf.is_file() and out_pdf.stat().st_size > 1000
        with pymupdf.open(out_pdf) as result:
            assert [page.rect.width > page.rect.height for page in result] == [False, True, False]
            landscape = result[1].get_pixmap(colorspace=pymupdf.csRGB, alpha=False)
            r, g, b = landscape.pixel(landscape.width * 3 // 4, landscape.height // 2)
            assert r > g and r > b
            pix = result[0].get_pixmap(colorspace=pymupdf.csRGB, alpha=False)
            # Center pixel should reflect the rendered teal rectangle, proving StretchDIBits drew into the DC.
            r, g, b = pix.pixel(pix.width // 2, pix.height // 2)
            assert g > r and b > r
    finally:
        ws.reset()
        store.close_all()


def test_short_devmode_header_parsing_patching_and_trimming():
    extra = b"LEGACY-DRIVER-EXTRA-99"
    full = bytearray(_make_devmode(paper_id=9, copies=2, duplex=winprint.DMDUP_VERTICAL, driver_extra=extra))
    # Simulate an older NT4-era driver whose dmSize is 188 (< 220) followed directly by dmDriverExtra.
    short_size = 188
    dm = winprint.DEVMODEW.from_buffer(full)
    dm.dmSize = short_size
    dm.dmDriverExtra = len(extra)
    legacy = bytes(full[:short_size]) + extra

    info = winprint.parse_devmode(legacy)
    assert info.paper_windows_id == 9
    assert info.copies == 2
    assert info.duplex == "long_edge"

    patched = winprint.patch_devmode(legacy, paper_windows_id=8, copies=5, orientation="landscape")
    assert len(patched) == len(legacy)
    assert patched[short_size:] == extra
    patched_info = winprint.parse_devmode(patched)
    assert patched_info.paper_windows_id == 8
    assert patched_info.copies == 5
    assert patched_info.orientation == "landscape"

    # _trim_devmode should trim trailing padding beyond dmSize + dmDriverExtra.
    padded = legacy + b"\x00" * 64
    assert winprint._trim_devmode(padded) == legacy

    # Too-short / corrupted headers still raise ValueError.
    with pytest.raises(ValueError):
        winprint.parse_devmode(b"\x00" * 100)


class _FakeGdi:
    def __init__(self, *, fail_start_page=0, fail_end_page=0, fail_end_doc=False):
        self.events = []
        self.start_page_calls = 0
        self.end_page_calls = 0
        self.fail_start_page = fail_start_page
        self.fail_end_page = fail_end_page
        self.fail_end_doc = fail_end_doc

    def CreateDCW(self, driver, device, output, dm_buf):
        self.events.append(("CreateDCW", device))
        return 0x1001

    def ResetDCW(self, hdc, dm_buf):
        self.events.append(("ResetDCW", hdc))
        return hdc

    def DeleteDC(self, hdc):
        self.events.append(("DeleteDC", hdc))
        return 1

    def StartDocW(self, hdc, doc_info_ref):
        self.events.append(("StartDocW", doc_info_ref._obj.lpszDocName))
        return 1

    def EndDoc(self, hdc):
        self.events.append(("EndDoc", hdc))
        return 0 if self.fail_end_doc else 1

    def AbortDoc(self, hdc):
        self.events.append(("AbortDoc", hdc))
        return 1

    def StartPage(self, hdc):
        self.start_page_calls += 1
        self.events.append(("StartPage", self.start_page_calls))
        return 0 if self.fail_start_page and self.start_page_calls == self.fail_start_page else 1

    def EndPage(self, hdc):
        self.end_page_calls += 1
        self.events.append(("EndPage", self.end_page_calls))
        return 0 if self.fail_end_page and self.end_page_calls == self.fail_end_page else 1


def test_print_faces_with_devmode_rejects_unaccepted_duplex(dialog_case, monkeypatch):
    from app.pdfio import PdfError
    ws, store, _ = dialog_case
    base_dm = _make_devmode(paper_id=9, duplex=winprint.DMDUP_SIMPLEX)
    fake_gdi = _FakeGdi()

    # Driver ignores duplex request and returns simplex.
    monkeypatch.setattr(winprint, "merge_devmode", lambda *args, **kwargs: base_dm)
    monkeypatch.setattr(winprint, "_gdi32", lambda: fake_gdi)

    options = PrintOptions(printer_name="Printer Alpha", page_indices=[0, 1], duplex="long_edge")
    with pytest.raises(PdfError, match="双面"):
        winprint.print_faces_with_devmode(
            "Printer Alpha", base_dm, [((0,), True), ((1,), True)], store, ws.pages, options, duplex="long_edge"
        )
    assert not fake_gdi.events


@pytest.mark.parametrize("directions,copies", [([False], 1), ([True, False], 1), ([False], 2)])
def test_rejected_paper_direction_stops_before_spooling(dialog_case, monkeypatch, directions, copies):
    from app.pdfio import PdfError
    ws, store, _ = dialog_case
    original = _make_devmode()
    gdi = _FakeGdi()

    def merge(*args, **options):
        # Hardware accepts only portrait on the final pass. Copies may require software fallback.
        if options['copies'] > 1:
            return winprint.patch_devmode(original, orientation=options['orientation'], copies=1)
        return original

    monkeypatch.setattr(winprint, 'merge_devmode', merge)
    monkeypatch.setattr(winprint, '_gdi32', lambda: gdi)
    monkeypatch.setattr(winprint, 'query_dc_metrics', lambda *_: (
        (210., 297., 4., 4., 4., 4.), (0., 0., 1200., 1700.)))
    monkeypatch.setattr(winprint, '_draw_qimage_to_dc', lambda *_: None)
    faces = [((i,), portrait) for i, portrait in enumerate(directions)]
    with pytest.raises(PdfError, match='纸张方向'):
        winprint.print_faces_with_devmode('Printer Alpha', original, faces, store, ws.pages,
                                         PrintOptions(copies=copies))
    assert not gdi.events


def test_print_faces_with_devmode_software_copies_fallback(dialog_case, monkeypatch):
    ws, store, _ = dialog_case
    base_dm = _make_devmode(paper_id=9, copies=1)
    merge_calls = []

    def fake_merge(printer_name, devmode_bytes, **kwargs):
        merge_calls.append(kwargs)
        # Driver claims it only supports 1 copy regardless of requested copies.
        return winprint.patch_devmode(base_dm, copies=1, orientation=kwargs.get("orientation"))

    fake_gdi = _FakeGdi()
    drawn = []
    monkeypatch.setattr(winprint, "merge_devmode", fake_merge)
    monkeypatch.setattr(winprint, "_gdi32", lambda: fake_gdi)
    monkeypatch.setattr(winprint, "query_dc_metrics", lambda hdc, portrait, margin: (
        (210.0, 297.0, 4.0, 4.0, 4.0, 4.0), (0.0, 0.0, 1200.0, 1700.0)
    ))
    monkeypatch.setattr(winprint, "_draw_qimage_to_dc", lambda gdi, hdc, img, target, cell: drawn.append(img.size()))

    options = PrintOptions(printer_name="Printer Alpha", page_indices=[0, 1], copies=3)
    winprint.print_faces_with_devmode(
        "Printer Alpha", base_dm, [((0,), True), ((1,), True)], store, ws.pages, options
    )
    # 2 faces x 3 software copies = 6 printed pages; second merge_devmode resets driver copies to 1.
    assert fake_gdi.start_page_calls == 6
    assert fake_gdi.end_page_calls == 6
    assert len(drawn) == 6
    assert merge_calls[0]["copies"] == 3
    assert merge_calls[1]["copies"] == 1
    assert ("EndDoc", 0x1001) in fake_gdi.events
    assert ("DeleteDC", 0x1001) in fake_gdi.events
    assert not any(name == "AbortDoc" for name, _ in fake_gdi.events)


@pytest.mark.parametrize("mode", ["start_page", "end_page", "render_error"])
def test_print_faces_with_devmode_aborts_and_deletes_dc_on_failure(dialog_case, monkeypatch, mode):
    from app.pdfio import PdfError
    ws, store, _ = dialog_case
    base_dm = _make_devmode(paper_id=9, copies=1)
    fake_gdi = _FakeGdi(
        fail_start_page=1 if mode == "start_page" else 0,
        fail_end_page=1 if mode == "end_page" else 0,
    )
    monkeypatch.setattr(winprint, "merge_devmode", lambda *args, **kwargs: base_dm)
    monkeypatch.setattr(winprint, "_gdi32", lambda: fake_gdi)
    monkeypatch.setattr(winprint, "query_dc_metrics", lambda hdc, portrait, margin: (
        (210.0, 297.0, 4.0, 4.0, 4.0, 4.0), (0.0, 0.0, 1200.0, 1700.0)
    ))
    if mode == "render_error":
        monkeypatch.setattr(store, "render_print_bands", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    else:
        monkeypatch.setattr(winprint, "_draw_qimage_to_dc", lambda *args, **kwargs: None)

    options = PrintOptions(printer_name="Printer Alpha", page_indices=[0], copies=1)
    with pytest.raises(PdfError):
        winprint.print_faces_with_devmode("Printer Alpha", base_dm, [((0,), True)], store, ws.pages, options)

    event_names = [name for name, _ in fake_gdi.events]
    assert "AbortDoc" in event_names
    assert event_names[-1] == "DeleteDC"
    if mode == "render_error":
        # Page had started before render failed, so EndPage must precede AbortDoc.
        assert event_names.index("EndPage") < event_names.index("AbortDoc")
