from __future__ import annotations

import tempfile
import hashlib
import math
from pathlib import Path
import pymupdf
import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QThreadPool, QTimer
from PyQt6.QtGui import QFontDatabase, QImage, QPageSize
from PyQt6.QtPrintSupport import QPrinter
from PyQt6.QtWidgets import QApplication

from app.pdfio import PdfError, PdfStore
from app.printing import (
    DUPLEX_MODES,
    PRINT_DPI,
    PrintDialog,
    PrintOptions,
    apply_sheet_layout,
    back_binding_edge,
    back_is_upside_down,
    binding_flip_axis,
    build_sheets,
    face_pages,
    front_binding_edge,
    render_pages_to_printer,
)
from app.ui import MainWindow
from app.workspace import Workspace


_printing_test_app = None


@pytest.fixture(scope="session")
def qapp():
    global _printing_test_app
    app = QApplication.instance() or QApplication([])
    # Qt objects may outlive the session fixture and still need the application during teardown.
    _printing_test_app = app
    font = Path('C:/Windows/Fonts/msyh.ttc')
    if font.is_file():
        QFontDatabase.addApplicationFont(str(font))
    return app


def _make_pdf(path, pages_wh: list[tuple[int, int]], label: str = "P") -> None:
    doc = pymupdf.open()
    for i, (w, h) in enumerate(pages_wh):
        p = doc.new_page(width=w, height=h)
        p.insert_text((40, 60), f"{label}-{i + 1}", fontsize=20)
    doc.save(path)
    doc.close()


def test_duplex_modes_mapping():
    assert DUPLEX_MODES["none"] == QPrinter.DuplexMode.DuplexNone
    assert DUPLEX_MODES["long_edge"] == QPrinter.DuplexMode.DuplexLongSide
    assert DUPLEX_MODES["short_edge"] == QPrinter.DuplexMode.DuplexShortSide


def test_duplex_is_requested_with_the_selected_paper(qapp, tmp_path):
    requested = []

    class ObservedPrinter(QPrinter):
        def setDuplex(self, mode):
            requested.append((self.pageLayout().pageSize().id(), mode))
            super().setDuplex(mode)

    printer = ObservedPrinter()
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(tmp_path / "printed.pdf"))
    printer.setPageSize(QPageSize(QPageSize.PageSizeId.A5))
    source = tmp_path / "pages.pdf"
    _make_pdf(source, [(100, 140)] * 4)
    store = PdfStore()
    try:
        pages = store.load(str(source))
        options = PrintOptions(page_indices=list(range(4)), paper=QPageSize.PageSizeId.A4,
                               duplex="long_edge", color_mode="grayscale")
        render_pages_to_printer(printer, store, pages, options)
        assert requested == [(QPageSize.PageSizeId.A4, QPrinter.DuplexMode.DuplexLongSide)]
    finally:
        store.close_all()


def test_windows_rejected_orientation_stops_before_spooling(qapp, tmp_path, monkeypatch):
    import sys
    if sys.platform != "win32":
        pytest.skip("需要 Windows 打印驱动")

    class PortraitPrinter(QPrinter):
        def outputFormat(self):
            return QPrinter.OutputFormat.NativeFormat

        def setPageOrientation(self, orientation):
            return False

    printer = PortraitPrinter()
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    monkeypatch.setattr("app.printing.QPainter", lambda: pytest.fail("驱动未接受方向仍尝试启动打印"))
    source = tmp_path / "direction.pdf"
    _make_pdf(source, [(140, 100)])
    store = PdfStore()
    try:
        pages = store.load(str(source))
        with pytest.raises(PdfError, match="纸张方向"):
            render_pages_to_printer(printer, store, pages, PrintOptions(page_indices=[0], orientation='landscape'))
    finally:
        store.close_all()


def test_windows_rejected_duplex_stops_before_spooling(qapp, tmp_path, monkeypatch):
    import sys

    if sys.platform != "win32":
        pytest.skip("需要 Windows 打印驱动")

    class SingleSidedPrinter(QPrinter):
        def outputFormat(self):
            return QPrinter.OutputFormat.NativeFormat

        def duplex(self):
            return QPrinter.DuplexMode.DuplexNone

    printer = SingleSidedPrinter()
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    monkeypatch.setattr("app.printing.QPainter", lambda: pytest.fail("驱动未接受双面仍尝试启动打印"))
    source = tmp_path / "pages.pdf"
    _make_pdf(source, [(100, 140)] * 2)
    store = PdfStore()
    try:
        pages = store.load(str(source))
        with pytest.raises(PdfError, match="未接受.*双面"):
            render_pages_to_printer(printer, store, pages, PrintOptions(page_indices=[0, 1], duplex="long_edge"))
    finally:
        store.close_all()


@pytest.mark.parametrize('count,expected',[
    (1,[((None,0),(None,None))]),
    (4,[((3,0),(1,2))]),
    (5,[((None,0),(1,None)),((None,2),(3,4))]),
    (8,[((7,0),(1,6)),((5,2),(3,4))]),
])
@pytest.mark.parametrize('binding',['left','right'])
def test_booklet_imposition_retains_blank_positions_and_binding(count,expected,binding):
    pages=list(range(count))
    options=PrintOptions(booklet=True,booklet_binding=binding,page_indices=list(range(count)))
    sheets=build_sheets(pages,options,None)
    if binding=='right':expected=[(front[::-1],back[::-1]) for front,back in expected]
    assert [(face_pages(sheet),face_pages(sheet,True)) for sheet in sheets]==expected
    assert all(not sheet.front_portrait and not sheet.back_portrait for sheet in sheets)
    options.reverse=True
    assert build_sheets(pages,options,None)==sheets[::-1]


@pytest.mark.parametrize('sides',['both','front','back'])
@pytest.mark.parametrize('count',[1,5])
def test_booklet_pdf_print_has_the_same_slots_as_preview(qapp,tmp_path,sides,count):
    source=tmp_path/'generated-booklet.pdf';output=tmp_path/'printed-booklet.pdf'
    colors=[(1,0,0),(0,1,0),(0,0,1),(1,1,0),(1,0,1)]
    with pymupdf.open() as doc:
        for i in range(count):
            page=doc.new_page(width=300,height=400)
            page.draw_rect(page.rect,color=colors[i],fill=colors[i])
        doc.save(source)
    original=source.read_bytes()
    store=PdfStore()
    try:
        pages=store.load(str(source))
        options=PrintOptions(booklet=True,booklet_sides=sides,page_indices=list(range(count)),
                             paper=QPageSize.PageSizeId.A4)
        sheets=build_sheets(pages,options,store)
        expected=[]
        for sheet in sheets:
            if sides in ('both','front'):expected.append(face_pages(sheet))
            if sides in ('both','back'):expected.append(face_pages(sheet,True))
        printer=QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        printer.setOutputFileName(str(output))
        render_pages_to_printer(printer,store,pages,options)
        with pymupdf.open(output) as printed:
            assert len(printed)==len(expected)
            for page,indices in zip(printed,expected):
                assert page.rect.width>page.rect.height
                pix=page.get_pixmap(colorspace=pymupdf.csRGB,alpha=False)
                for half,index in enumerate(indices):
                    actual=pix.pixel(round(pix.width*(.25+.5*half)),pix.height//2)
                    wanted=(255,255,255) if index is None else tuple(255*c for c in colors[index])
                    assert max(abs(a-b) for a,b in zip(actual,wanted))<5
        assert source.read_bytes()==original
    finally:
        store.close_all()


def test_booklet_controls_reuse_range_grayscale_and_restore_regular_print_settings(qapp,tmp_path):
    source=tmp_path/'generated.pdf';_make_pdf(source,[(300,400)]*8)
    store=PdfStore();ws=Workspace()
    ws.load_first_or_merge(store.load(str(source)),str(source))
    dialog=PrintDialog(None,ws,store)
    try:
        dialog.combo_nup.setCurrentIndex(dialog.combo_nup.findData(4))
        dialog.radio_custom.setChecked(True)
        dialog.edit_range.setText('2-6')
        dialog.combo_color.setCurrentIndex(dialog.combo_color.findData('grayscale'))
        dialog.combo_layout.setCurrentIndex(dialog.combo_layout.findData('booklet'))
        options=dialog._collect_options()
        assert options.booklet and options.pages_per_face==2 and options.duplex=='short_edge'
        assert options.page_indices==list(range(1,6)) and options.color_mode=='grayscale'
        assert dialog.combo_nup.isHidden() and not dialog.booklet_controls.isHidden()
        assert len(dialog.canvas.sheets)==2 and '3 个空白页' in dialog.label_summary.text()
        dialog.show();qapp.processEvents()
        from PyQt6.QtTest import QTest
        for _ in range(500):
            qapp.processEvents()
            if not dialog.canvas._pending:break
            QTest.qWait(10)
        assert dialog.grab().save(str(tmp_path/'booklet-preview.png'))
        dialog.combo_booklet_sides.setCurrentIndex(dialog.combo_booklet_sides.findData('back'))
        assert dialog._collect_options().duplex=='none' and dialog.canvas.duplex=='short_edge'
        dialog.combo_layout.setCurrentIndex(dialog.combo_layout.findData('normal'))
        assert not dialog._collect_options().booklet and dialog._collect_options().pages_per_face==4
        assert dialog.booklet_controls.isHidden() and not ws.dirty
    finally:
        dialog.close();ws.reset();store.close_all()


def test_render_pages_to_printer_auto_orientation(qapp, tmp_path):
    """自动横纵向：竖页出竖版纸张，横页出横版纸张。"""
    src = tmp_path / "mixed.pdf"
    # 第 1 页竖向 (300x400)，第 2 页横向 (400x300)
    _make_pdf(src, [(300, 400), (400, 300)])
    store = PdfStore()
    pages = store.load(str(src))

    printer = QPrinter()
    out_pdf = tmp_path / "printed_auto.pdf"
    printer.setOutputFileName(str(out_pdf))
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)

    options = PrintOptions(
        orientation="auto",
        duplex="none",
        copies=1,
        page_indices=[0, 1],
    )
    render_pages_to_printer(printer, store, pages, options)

    with pymupdf.open(out_pdf) as written:
        assert len(written) == 2
        # 第 1 页应为纵向（高 > 宽）
        p0 = written[0].rect
        assert p0.height > p0.width
        # 第 2 页应为横向（宽 > 高）
        p1 = written[1].rect
        assert p1.width > p1.height

    store.close_all()


def test_render_pages_to_printer_forced_orientation(qapp, tmp_path):
    """强制全部横向或全部纵向。"""
    src = tmp_path / "mixed.pdf"
    _make_pdf(src, [(300, 400), (400, 300)])
    store = PdfStore()
    pages = store.load(str(src))

    # 强制全部纵向
    printer = QPrinter()
    out_portrait = tmp_path / "forced_portrait.pdf"
    printer.setOutputFileName(str(out_portrait))
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    render_pages_to_printer(
        printer,
        store,
        pages,
        PrintOptions(orientation="portrait", page_indices=[0, 1]),
    )
    with pymupdf.open(out_portrait) as doc_p:
        assert doc_p[0].rect.height > doc_p[0].rect.width
        assert doc_p[1].rect.height > doc_p[1].rect.width

    # 强制全部横向
    printer_l = QPrinter()
    out_landscape = tmp_path / "forced_landscape.pdf"
    printer_l.setOutputFileName(str(out_landscape))
    printer_l.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    render_pages_to_printer(
        printer_l,
        store,
        pages,
        PrintOptions(orientation="landscape", page_indices=[0, 1]),
    )
    with pymupdf.open(out_landscape) as doc_l:
        assert doc_l[0].rect.width > doc_l[0].rect.height
        assert doc_l[1].rect.width > doc_l[1].rect.height

    store.close_all()


def test_render_pages_to_printer_page_subset(qapp, tmp_path):
    src = tmp_path / "five.pdf"
    _make_pdf(src, [(300, 400)] * 5)
    store = PdfStore()
    pages = store.load(str(src))

    printer = QPrinter()
    out_pdf = tmp_path / "subset.pdf"
    printer.setOutputFileName(str(out_pdf))
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)

    # 抽取第 1、3、5 页（索引 0, 2, 4）
    options = PrintOptions(
        orientation="portrait",
        duplex="none",
        copies=1,
        page_indices=[0, 2, 4],
    )
    render_pages_to_printer(printer, store, pages, options)

    with pymupdf.open(out_pdf) as written:
        assert len(written) == 3

    store.close_all()


def test_print_dialog_options_and_duplex_toggle(qapp, tmp_path):
    src = tmp_path / "doc.pdf"
    _make_pdf(src, [(300, 400)] * 3)
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))

    dlg = PrintDialog(None, ws, store)
    # 单面模式时，双面翻转方式置灰
    assert dlg.radio_single.isChecked()
    assert not dlg.combo_duplex_mode.isEnabled()
    opts = dlg._collect_options()
    assert opts.duplex == "none"

    # 切换为双面模式
    dlg.radio_double.setChecked(True)
    assert dlg.combo_duplex_mode.isEnabled()
    dlg.combo_duplex_mode.setCurrentIndex(1)  # 短边
    opts = dlg._collect_options()
    assert opts.duplex == "short_edge"

    dlg.combo_duplex_mode.setCurrentIndex(0)  # 长边
    opts = dlg._collect_options()
    assert opts.duplex == "long_edge"

    # 方向切换
    dlg.combo_orient.setCurrentIndex(2)  # landscape
    opts = dlg._collect_options()
    assert opts.orientation == "landscape"

    # 份数
    dlg.spin_copies.setValue(3)
    opts = dlg._collect_options()
    assert opts.copies == 3

    dlg.close()
    store.close_all()


def test_print_dialog_range_filtering(qapp, tmp_path):
    src = tmp_path / "doc.pdf"
    _make_pdf(src, [(300, 400)] * 4)
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))
    ws.selected = {1, 2}  # 选了第 2、3 页

    dlg = PrintDialog(None, ws, store)

    # Explicit multi-selection takes precedence on opening. All remains available.
    assert dlg.radio_sel.isChecked() and dlg._collect_indices() == [1, 2]
    dlg.radio_all.setChecked(True)
    assert dlg.radio_all.isChecked()
    assert dlg._collect_indices() == [0, 1, 2, 3]

    # 2. 已选页面
    dlg.radio_sel.setChecked(True)
    assert dlg._collect_indices() == [1, 2]

    # 3. 自定义有效范围
    dlg.radio_custom.setChecked(True)
    dlg.edit_range.setText("1, 4")
    assert dlg._collect_indices() == [0, 3]
    assert dlg.label_range_error.isHidden()

    # 4. 自定义无效范围
    dlg.edit_range.setText("abc")
    assert dlg._collect_indices() == []
    assert not dlg.label_range_error.isHidden()

    dlg.close()
    store.close_all()


def test_build_sheets_pairs_pages_per_physical_sheet(qapp, tmp_path):
    src = tmp_path / "five.pdf"
    _make_pdf(src, [(300, 400)] * 5)
    store = PdfStore()
    pages = store.load(str(src))

    single = build_sheets(
        pages, PrintOptions(duplex="none", page_indices=list(range(5))), store
    )
    assert [(s.front, s.back) for s in single] == [
        (0, None), (1, None), (2, None), (3, None), (4, None)
    ]

    double = build_sheets(
        pages, PrintOptions(duplex="long_edge", page_indices=list(range(5))), store
    )
    # 5 页要 3 张纸，最后一张背面空白
    assert [(s.front, s.back) for s in double] == [(0, 1), (2, 3), (4, None)]

    store.close_all()


def test_build_sheets_duplex_keeps_each_face_orientation(qapp, tmp_path):
    """双面时正反各自保留朝向：正面竖、背面横可以印在同一张纸上。"""
    src = tmp_path / "mixed.pdf"
    _make_pdf(src, [(300, 400), (400, 300)])
    store = PdfStore()
    pages = store.load(str(src))

    sheets = build_sheets(
        pages, PrintOptions(duplex="long_edge", orientation="auto", page_indices=[0, 1]), store
    )
    assert len(sheets) == 1
    assert sheets[0].front_portrait is True
    assert sheets[0].back_portrait is False
    assert sheets[0].mixed is True

    sheets = build_sheets(
        pages, PrintOptions(duplex="long_edge", orientation="auto", page_indices=[1, 0]), store
    )
    assert sheets[0].front_portrait is False
    assert sheets[0].back_portrait is True

    store.close_all()


def test_binding_flip_axis_matches_paper_geometry():
    # 纵向纸的长边在左右两侧，沿长边装订就是像翻书一样左右翻
    assert binding_flip_axis("long_edge", portrait=True) == "lr"
    assert binding_flip_axis("short_edge", portrait=True) == "ud"
    # 横向纸长短边互换，翻法跟着换
    assert binding_flip_axis("long_edge", portrait=False) == "ud"
    assert binding_flip_axis("short_edge", portrait=False) == "lr"
    assert binding_flip_axis("none", portrait=True) == ""


def test_back_face_upside_down_only_when_flip_mismatches_binding():
    # 长边装订左右翻 = 背面正立；同一张纸上下翻就是倒的
    assert not back_is_upside_down("long_edge", True, "lr")
    assert back_is_upside_down("long_edge", True, "ud")
    # 短边装订正好相反
    assert back_is_upside_down("short_edge", True, "lr")
    assert not back_is_upside_down("short_edge", True, "ud")
    assert not back_is_upside_down("none", True, "lr")


def test_binding_edge_moves_when_sheet_is_flipped():
    assert front_binding_edge("long_edge", True) == "left"
    # 左右翻过来，原来在左边的装订边看上去到了右边
    assert back_binding_edge("long_edge", True, "lr") == "right"
    # 上下翻不动左右，装订边还在左边
    assert back_binding_edge("long_edge", True, "ud") == "left"
    assert front_binding_edge("short_edge", True) == "top"
    assert back_binding_edge("short_edge", True, "ud") == "bottom"
    assert back_binding_edge("short_edge", True, "lr") == "top"


def test_apply_sheet_layout_reports_real_paper_and_margins(qapp, tmp_path):
    printer = QPrinter()
    printer.setOutputFileName(str(tmp_path / "layout.pdf"))
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)

    options = PrintOptions(paper=QPageSize.PageSizeId.A4, margin_mm=10.0)
    portrait = apply_sheet_layout(printer, options, True)
    assert round(portrait.width) == 210 and round(portrait.height) == 297
    assert round(portrait.left) == 10 and round(portrait.bottom) == 10
    assert round(portrait.content_width) == 190

    landscape = apply_sheet_layout(printer, options, False)
    assert round(landscape.width) == 297 and round(landscape.height) == 210
    assert landscape.portrait is False

    a5 = apply_sheet_layout(
        printer, PrintOptions(paper=QPageSize.PageSizeId.A5, margin_mm=0.0), True
    )
    assert round(a5.width) == 148 and round(a5.height) == 210
    assert a5.left == 0.0


def test_duplex_output_keeps_each_face_orientation(qapp, tmp_path):
    """双面 + 自动方向：正反两面按各自朝向出纸，不把背面强行扭成正面的方向。"""
    src = tmp_path / "mixed.pdf"
    _make_pdf(src, [(300, 400), (400, 300), (300, 400)])
    store = PdfStore()
    pages = store.load(str(src))

    printer = QPrinter()
    out_pdf = tmp_path / "duplex.pdf"
    printer.setOutputFileName(str(out_pdf))
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    render_pages_to_printer(
        printer,
        store,
        pages,
        PrintOptions(duplex="long_edge", orientation="auto", page_indices=[0, 1, 2]),
    )

    with pymupdf.open(out_pdf) as written:
        assert len(written) == 3
        assert written[0].rect.height > written[0].rect.width
        assert written[1].rect.width > written[1].rect.height
        assert written[2].rect.height > written[2].rect.width

    store.close_all()


def test_printed_page_is_rasterized_at_print_dpi(qapp, tmp_path):
    """回归：默认 QPrinter 按屏幕分辨率作画，纸面会发虚。这里锁住 300 dpi 的位图密度。"""
    src = tmp_path / "one.pdf"
    _make_pdf(src, [(595, 842)])
    store = PdfStore()
    pages = store.load(str(src))

    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    out_pdf = tmp_path / "dpi.pdf"
    printer.setOutputFileName(str(out_pdf))
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    render_pages_to_printer(
        printer,
        store,
        pages,
        PrintOptions(
            paper=QPageSize.PageSizeId.A4,
            margin_mm=0.0,
            orientation="portrait",
            page_indices=[0],
        ),
    )

    with pymupdf.open(out_pdf) as written:
        widths = [info["width"] for info in written[0].get_image_info()]
    # A4 宽 210 毫米，300 dpi 下约 2480 像素；留足余量只防「掉回屏幕分辨率」
    assert widths and max(widths) >= 210 / 25.4 * PRINT_DPI * 0.9

    store.close_all()


def test_print_dialog_preview_shows_physical_sheets(qapp, tmp_path):
    src = tmp_path / "doc.pdf"
    _make_pdf(src, [(300, 400)] * 5)
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))

    dlg = PrintDialog(None, ws, store)
    # Check resolution with the test PDF engine even when no permitted printer exists.
    dlg.printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    # 回归：默认的 QPrinter 只有屏幕分辨率（本机 144 dpi），打出来是虚的
    assert dlg.printer.resolution() > 200

    # 单面：5 页 5 张纸
    assert len(dlg.canvas.sheets) == 5
    assert "5 张纸" in dlg.label_summary.text()

    # 双面：5 页 3 张纸，省 2 张。竖版 + 长边装订只能左右翻，没有第二种翻面可选。
    dlg.radio_double.setChecked(True)
    assert len(dlg.canvas.sheets) == 3
    assert dlg.canvas.sheets[-1].back is None
    assert "3 张纸" in dlg.label_summary.text()
    assert "省 2 张" in dlg.label_summary.text()
    assert "左右翻开" in dlg.label_hint.text()
    assert not hasattr(dlg, "btn_flip_lr")
    assert not hasattr(dlg, "btn_flip_ud")

    dlg.close()
    store.close_all()


def test_print_dialog_flip_follows_landscape_binding(qapp, tmp_path):
    """横版：短边装订只能左右翻，长边装订只能上下翻。"""
    src = tmp_path / "land.pdf"
    _make_pdf(src, [(400, 300)] * 2)
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))

    dlg = PrintDialog(None, ws, store)
    dlg.radio_double.setChecked(True)

    dlg.combo_duplex_mode.setCurrentIndex(1)  # 短边
    assert "左右翻开" in dlg.label_hint.text()
    assert "上下翻开" not in dlg.label_hint.text()

    dlg.combo_duplex_mode.setCurrentIndex(0)  # 长边
    assert "上下翻开" in dlg.label_hint.text()
    assert "左右翻开" not in dlg.label_hint.text()

    dlg.close()
    store.close_all()


def test_print_dialog_duplex_mixed_orientation_keeps_both_shapes(qapp, tmp_path):
    src = tmp_path / "mixed.pdf"
    _make_pdf(src, [(300, 400), (400, 300)])
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))

    dlg = PrintDialog(None, ws, store)
    dlg.radio_double.setChecked(True)
    assert len(dlg.canvas.sheets) == 1
    sheet = dlg.canvas.sheets[0]
    assert sheet.mixed is True
    row = dlg.canvas._rows[0]
    assert row.front_h > row.front_w
    assert row.back_w > row.back_h
    assert "转 90°" in dlg.label_hint.text()

    dlg.close()
    store.close_all()


def test_print_dialog_paper_and_margin_reach_options(qapp, tmp_path):
    src = tmp_path / "doc.pdf"
    _make_pdf(src, [(300, 400)] * 2)
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))

    dlg = PrintDialog(None, ws, store)
    assert dlg.combo_paper.count() > 0
    assert dlg._collect_options().paper == dlg.combo_paper.currentData()
    assert dlg._collect_options().margin_mm == 0.0

    dlg.combo_margin.setCurrentIndex(2)
    assert dlg._collect_options().margin_mm == 10.0
    assert "10.0 毫米" in dlg.label_summary.text()

    dlg.close()
    store.close_all()


def test_print_dialog_blocks_print_without_pages(qapp, tmp_path):
    src = tmp_path / "doc.pdf"
    _make_pdf(src, [(300, 400)] * 2)
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))

    dlg = PrintDialog(None, ws, store)
    has_printer = bool(dlg._collect_options().printer_name)
    assert dlg.btn_print.isEnabled() == has_printer
    # 页码范围写错时直接禁用打印，而不是等点了再报错
    dlg.radio_custom.setChecked(True)
    dlg.edit_range.setText("99")
    assert not dlg.btn_print.isEnabled()
    dlg.edit_range.setText("1")
    assert dlg.btn_print.isEnabled() == has_printer

    dlg.close()
    store.close_all()


@pytest.mark.parametrize("names, default, expected", [
    (["Microsoft Print to PDF", "Office Printer"], "Microsoft Print to PDF", "Office Printer"),
    (["Office Printer", "Backup Printer"], "Backup Printer", "Backup Printer"),
    (["microsoft print to pdf"], "microsoft print to pdf", ""),
    ([], "", ""),
])
def test_print_dialog_excludes_microsoft_pdf_printer(qapp, tmp_path, monkeypatch, names, default, expected):
    monkeypatch.setattr("app.printing.QPrinterInfo.availablePrinterNames", lambda: names)
    monkeypatch.setattr("app.printing.QPrinterInfo.defaultPrinterName", lambda: default)
    src = tmp_path / "doc.pdf"
    _make_pdf(src, [(300, 400)])
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))
    dlg = PrintDialog(None, ws, store)
    try:
        assert all(dlg.combo_printer.itemText(i).casefold() != "microsoft print to pdf"
                   for i in range(dlg.combo_printer.count()))
        assert dlg._collect_options().printer_name == expected
        assert dlg.btn_print.isEnabled() == bool(expected)
        if not expected:
            assert dlg.combo_printer.placeholderText() == "未找到可用打印机"
            assert not dlg.combo_printer.isEnabled()
            warnings = []
            monkeypatch.setattr("app.printing.QMessageBox.warning", lambda *args: warnings.append(args))
            monkeypatch.setattr("app.printing.run_operation", lambda *args, **kwargs: pytest.fail("不应提交打印任务"))
            dlg.do_print()
            assert len(warnings) == 1
            assert "另存为" in warnings[0][-1]
            assert not dlg._printing
    finally:
        dlg.close()
        dlg.deleteLater()
        store.close_all()


def test_main_window_print_document_empty_workspace(qapp):
    win = MainWindow()
    win.print_document()
    assert "工作区没有页面可供打印" in win.statusBar().currentMessage()
    win.close()


def test_main_window_releases_finished_print_previews(qapp, tmp_path):
    src = tmp_path / 'print-preview.pdf'
    _make_pdf(src, [(300, 400)])
    win = MainWindow()
    try:
        win.ws.open_replace(win.store.load(str(src)), str(src))
        for result in (PrintDialog.DialogCode.Rejected, PrintDialog.DialogCode.Accepted):
            QTimer.singleShot(0, lambda: qapp.activeModalWidget().done(result))
            win.print_document()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            assert not win.findChildren(PrintDialog)
            assert not win.store.render_qimage(win.ws.pages[0], 200).isNull()
    finally:
        QThreadPool.globalInstance().waitForDone(10000)
        win.ws.reset()
        win.store.close_all()
        win.close()


def test_print_dialog_defaults_to_fit_window_state(qapp, tmp_path):
    """打印预览默认显示适应窗口状态，且随窗口大小与排版设置自动保持适应。"""
    src = tmp_path / "doc.pdf"
    _make_pdf(src, [(300, 400)] * 3)
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(src)), str(src))

    dlg = PrintDialog(None, ws, store)
    assert dlg._auto_fit is True
    assert dlg.btn_fit.isChecked() is True

    dlg.show()
    qapp.processEvents()
    initial_scale = dlg.canvas.scale
    assert initial_scale > 0.4
    assert dlg.btn_fit.isChecked() is True

    # 1. 改变窗口大小时自动重新适应窗口
    dlg.resize(1500, 950)
    qapp.processEvents()
    assert dlg._auto_fit is True
    assert dlg.btn_fit.isChecked() is True
    assert dlg.canvas.scale > initial_scale

    # 2. 更改排版参数（如切换双面）时自动保持适应窗口
    dlg.radio_double.setChecked(True)
    qapp.processEvents()
    assert dlg._auto_fit is True
    assert dlg.btn_fit.isChecked() is True
    assert len(dlg.canvas.sheets) > 1
    dlg.resize(880, 950)
    qapp.processEvents()
    stable = (dlg.scroll.viewport().size(), dlg.canvas.scale)
    for _ in range(4):
        dlg._fit_window()
        qapp.processEvents()
        assert (dlg.scroll.viewport().size(), dlg.canvas.scale) == stable

    # 3. 手动放大缩小后退出适应窗口状态
    dlg._zoom_in()
    assert dlg._auto_fit is False
    assert dlg.btn_fit.isChecked() is False
    manual_scale = dlg.canvas.scale

    # 4. 手动缩放下改变窗口，保留用户自定义倍率
    dlg.resize(1120, 760)
    qapp.processEvents()
    assert dlg.canvas.scale == manual_scale

    # 5. 再次点击适应窗口，恢复适应窗口状态并重新算缩放
    dlg.btn_fit.click()
    qapp.processEvents()
    assert dlg._auto_fit is True
    assert dlg.btn_fit.isChecked() is True
    assert dlg.canvas.scale != manual_scale

    dlg.close()
    store.close_all()


def test_apply_sheet_layout_orientation_robustness(qapp):
    """跨打印机驱动回归测试：横向时 SheetGeometry 宽高比必须为横向，纵向时必须为纵向。"""
    from PyQt6.QtPrintSupport import QPrinterInfo
    printers = QPrinterInfo.availablePrinterNames()
    if not printers:
        printers = [""]

    for name in printers:
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        if name:
            printer.setPrinterName(name)

        opts_landscape = PrintOptions(printer_name=name, orientation="landscape", margin_mm=0.0)
        geo_l = apply_sheet_layout(printer, opts_landscape, False)
        assert geo_l.width >= geo_l.height, f"Printer {name} landscape width must >= height"
        assert geo_l.portrait is False

        opts_portrait = PrintOptions(printer_name=name, orientation="portrait", margin_mm=0.0)
        geo_p = apply_sheet_layout(printer, opts_portrait, True)
        assert geo_p.height >= geo_p.width, f"Printer {name} portrait height must >= width"
        assert geo_p.portrait is True


def _make_color_pdf(path, count=1):
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 16, 16), False)
    pixmap.set_rect(pixmap.irect, (0, 0, 255))
    with pymupdf.open() as document:
        for index in range(count):
            page = document.new_page(width=300, height=400)
            page.insert_text((20, 40), f"Color {index + 1}", fontsize=24, color=(1, 0, 0))
            page.insert_image(pymupdf.Rect(20, 65, 140, 165), stream=pixmap.tobytes("png"))
            annotation = page.add_rect_annot(pymupdf.Rect(175, 65, 260, 150))
            annotation.set_colors(stroke=(0, 1, 0), fill=(0, 1, 0))
            annotation.update()
        document.save(path)


def test_print_preview_color_modes_isolate_late_results(qapp, tmp_path, monkeypatch):
    source = tmp_path / "color.pdf"
    _make_color_pdf(source)
    original = hashlib.sha256(source.read_bytes()).digest()
    store = PdfStore()
    ws = Workspace()
    ws.open_replace(store.load(str(source)), str(source))
    dialog = PrintDialog(None, ws, store)
    jobs = []
    monkeypatch.setattr(QThreadPool.globalInstance(), "start", lambda job, *_: jobs.append(job))
    try:
        assert PrintOptions().color_mode == "color"
        assert dialog._collect_options().color_mode == "color"
        canvas = dialog.canvas
        assert canvas._image(0, 192) is None
        color_key = canvas._image_key(0, 192)
        dialog.combo_color.setCurrentIndex(dialog.combo_color.findData("grayscale"))
        assert dialog._collect_options().color_mode == "grayscale"
        assert canvas._image(0, 192) is None
        gray_key = canvas._image_key(0, 192)
        assert gray_key != color_key and len(jobs) == 2

        # Complete the newer gray request first, then the older color request.
        jobs[1].run()
        qapp.processEvents()
        gray = canvas._image(0, 192)
        assert gray is not None and gray.format() == QImage.Format.Format_Grayscale8
        assert gray.allGray()
        jobs[0].run()
        qapp.processEvents()
        assert canvas._image(0, 192).cacheKey() == gray.cacheKey()
        assert not canvas._cache[color_key].allGray()
        dialog.combo_color.setCurrentIndex(dialog.combo_color.findData("color"))
        assert not canvas._image(0, 192).allGray()
        dialog.combo_color.setCurrentIndex(dialog.combo_color.findData("grayscale"))
        assert canvas._image(0, 192).cacheKey() == gray.cacheKey()
        assert len(jobs) == 2
        assert canvas._cache_bytes == sum(image.sizeInBytes() for image in canvas._cache.values())
        assert hashlib.sha256(source.read_bytes()).digest() == original
        assert not ws.dirty
    finally:
        dialog.close()
        store.close_all()


@pytest.mark.parametrize("color_mode", ["color", "grayscale"])
@pytest.mark.parametrize("nup,duplex", [(1, "none"), (4, "none"), (4, "long_edge")])
def test_printed_colors_match_preview_without_changing_source(qapp, tmp_path, color_mode, nup, duplex):
    source = tmp_path / "color.pdf"
    _make_color_pdf(source, 6)
    original = hashlib.sha256(source.read_bytes()).digest()
    store = PdfStore()
    try:
        pages = store.load(str(source))
        output = tmp_path / "printed.pdf"
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        printer.setOutputFileName(str(output))
        indices = [0, 2, 3, 4, 5]
        options = PrintOptions(color_mode=color_mode, pages_per_face=nup, duplex=duplex,
                               page_indices=indices, borders=True, reverse=True)
        render_pages_to_printer(printer, store, pages, options)
        expected_mode = QPrinter.ColorMode.GrayScale if color_mode == "grayscale" else QPrinter.ColorMode.Color
        assert printer.colorMode() == expected_mode
        with pymupdf.open(output) as document:
            assert len(document) == math.ceil(len(indices) / nup)
            for page in document:
                pixels = page.get_pixmap(colorspace=pymupdf.csRGB, alpha=False).samples
                # RGB color management may round neutral antialiased edges one level apart.
                gray = not any(max(rgb) - min(rgb) > 1
                               for rgb in zip(pixels[0::3], pixels[1::3], pixels[2::3]))
                assert gray == (color_mode == "grayscale")
                if color_mode == "grayscale":
                    assert all(image[5] == "DeviceGray" for image in page.get_images())
        assert hashlib.sha256(source.read_bytes()).digest() == original
        assert not store.render_qimage(pages[0], 192).allGray()
    finally:
        store.close_all()
