"""Printing settings regressions use independent samples and PDF output only."""
import json
from pathlib import Path

import pymupdf
import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QThreadPool
from PyQt6.QtGui import QColor, QFontDatabase, QHelpEvent, QPageSize, QPainter, QWheelEvent
from PyQt6.QtPrintSupport import QPrinter, QPrinterInfo
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QComboBox, QStyle, QStyleOptionComboBox, QStyleOptionSpinBox, QToolTip, QWidget

from app.output import OperationCancelled
from app.pdfio import PdfStore
from app.printing import (
    PRINT_SETTINGS_KEY, PrintDialog, PrintOptions, build_sheets, face_cells, face_pages, render_pages_to_printer,
)
from app.runtime import preferences
from app.workspace import Workspace


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    font = Path("C:/Windows/Fonts/msyh.ttc")
    if font.is_file():
        QFontDatabase.addApplicationFont(str(font))
    return app


@pytest.fixture
def printing_case(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("app.printing.QPrinterInfo.availablePrinterNames", lambda: [])
    source = tmp_path / "synthetic-invoices.pdf"
    colors = [(0.83, 0.91, 0.98), (0.87, 0.94, 0.86), (0.98, 0.91, 0.82)]
    with pymupdf.open() as document:
        for index, color in enumerate(colors):
            page = document.new_page(width=600, height=240)
            page.draw_rect(page.rect, color=color, fill=color)
            page.insert_text((24, 42), f"SYNTHETIC INVOICE {index + 1}", fontsize=22)
            page.insert_text((24, 72), "Independent layout sample - no valid tax information", fontsize=12)
            page.insert_text((24, 204), "Source file must remain unchanged", fontsize=12)
        document.save(source)
    store, workspace = PdfStore(), Workspace()
    workspace.open_replace(store.load(str(source)), str(source))
    yield workspace, store, source, colors
    QThreadPool.globalInstance().waitForDone(5000)
    # The test owns these parentless dialogs. Dispose of them before their store and QApplication.
    for dialog in qapp.topLevelWidgets():
        if isinstance(dialog, PrintDialog) and dialog.store is store:
            dialog.deleteLater()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    workspace.reset()
    store.close_all()


@pytest.fixture
def print_session(printing_case, monkeypatch):
    workspace, store, *_ = printing_case
    monkeypatch.setattr(QPrinterInfo, "availablePrinterNames", lambda: ["Office", "Studio"])
    monkeypatch.setattr(QPrinterInfo, "defaultPrinterName", lambda: "Office")
    monkeypatch.setattr(QPrinterInfo, "isNull", lambda self: True)  # 固定使用内置纸张列表
    monkeypatch.setattr("app.printing.run_operation", lambda *args, **kwargs: None)
    return workspace, store


def test_next_document_reuses_output_settings_but_not_copies_pages_or_driver_data(print_session):
    workspace, store = print_session
    first = PrintDialog(None, workspace, store)
    first.combo_printer.setCurrentText("Studio")
    first.combo_paper.setCurrentIndex(first.combo_paper.findData(QPageSize.PageSizeId.A5))
    first.combo_orient.setCurrentIndex(1)
    first.combo_scale.setCurrentIndex(first.combo_scale.findData("shrink"))
    first.combo_color.setCurrentIndex(first.combo_color.findData("grayscale"))
    first.combo_nup.setCurrentIndex(first.combo_nup.findText("2 页（上下）"))
    first.radio_double.setChecked(True)
    first.combo_duplex_mode.setCurrentIndex(1)
    first.combo_margin.setCurrentIndex(2)
    first.check_borders.setChecked(True)
    first.check_reverse.setChecked(True)
    first.spin_copies.setValue(8)
    first.radio_custom.setChecked(True)
    first.edit_range.setText("1-2")
    first.combo_page_subset.setCurrentIndex(first.combo_page_subset.findData("odd"))
    first._devmode_printer, first._devmode = "Studio", b"private"
    first.do_print()
    assert first.result() == first.DialogCode.Accepted
    saved = json.loads(preferences().value(PRINT_SETTINGS_KEY))
    assert not ({"devmode_b64", "copies", "page_indices", "page_subset"} & saved.keys())

    other = Workspace()
    other.open_replace(list(reversed(workspace.pages)), "")
    other.set_selection({1, 2}, 1)
    second = PrintDialog(None, other, store)
    assert second.canvas.options == second._collect_options() == PrintOptions(
        printer_name="Studio", paper=QPageSize.PageSizeId.A5, orientation="portrait",
        scale_mode="shrink", color_mode="grayscale", pages_per_face=2, two_page_layout="vertical",
        duplex="short_edge", margin_mm=10, borders=True, reverse=True, copies=1, page_indices=[1, 2])
    assert second.advanced_toggle.isChecked() and second.combo_duplex_mode.isEnabled()
    assert second.radio_sel.isChecked() and not second.edit_range.text()
    second.btn_reset_settings.click()
    assert second._collect_options() == PrintOptions(
        printer_name="Studio", paper=QPageSize.PageSizeId.A4, page_indices=[1, 2])
    second.reject()
    assert json.loads(preferences().value(PRINT_SETTINGS_KEY)) == saved


def test_booklet_overrides_and_manual_pass_do_not_replace_normal_choices(print_session):
    workspace, store = print_session
    first = PrintDialog(None, workspace, store)
    first.combo_scale.setCurrentIndex(first.combo_scale.findData("actual"))
    first.combo_nup.setCurrentIndex(first.combo_nup.findData(4))
    first.combo_cell_order.setCurrentIndex(1)
    first.combo_layout.setCurrentIndex(first.combo_layout.findData("booklet"))
    first.combo_booklet_binding.setCurrentIndex(1)
    first.combo_booklet_sides.setCurrentIndex(1)
    first.do_print()
    second = PrintDialog(None, workspace, store)
    booklet = second.canvas.options
    assert booklet.booklet and booklet.booklet_binding == "right" and booklet.booklet_sides == "both"
    assert booklet.scale_mode == "fit" and booklet.pages_per_face == 2
    second.combo_layout.setCurrentIndex(0)
    normal = second.canvas.options
    assert normal.scale_mode == "actual" and normal.duplex == "none"
    assert normal.pages_per_face == 4 and normal.cell_order == "column"


@pytest.mark.parametrize("error", [OperationCancelled(), RuntimeError("queue stopped")])
def test_cancelled_or_failed_print_keeps_previous_success(print_session, monkeypatch, error):
    workspace, store = print_session
    first = PrintDialog(None, workspace, store)
    first.combo_color.setCurrentIndex(1)
    first.do_print()

    def interrupted(*args, **kwargs):
        raise error

    monkeypatch.setattr("app.printing.run_operation", interrupted)
    monkeypatch.setattr("app.printing.QMessageBox.information", lambda *args: None)
    monkeypatch.setattr("app.printing.QMessageBox.critical", lambda *args: None)
    second = PrintDialog(None, workspace, store)
    second.combo_color.setCurrentIndex(0)
    second.do_print()
    assert second.result() != second.DialogCode.Accepted
    assert PrintDialog(None, workspace, store).canvas.options.color_mode == "grayscale"


def test_unavailable_printer_or_paper_requires_a_new_choice(print_session):
    workspace, store = print_session
    settings = preferences()
    settings.setValue(PRINT_SETTINGS_KEY, json.dumps({"printer_name": "Removed", "paper": "A5"}))
    settings.sync()
    dialog = PrintDialog(None, workspace, store)
    assert not dialog.combo_printer.currentText() and not dialog.btn_print.isEnabled()
    dialog.combo_printer.setCurrentText("Office")
    assert dialog.btn_print.isEnabled() and not dialog.combo_printer.toolTip()

    settings.setValue(PRINT_SETTINGS_KEY, json.dumps({"printer_name": "Office", "paper": None}))
    settings.sync()
    dialog = PrintDialog(None, workspace, store)
    assert dialog.combo_paper.currentIndex() < 0 and not dialog.btn_print.isEnabled()
    dialog.combo_paper.setCurrentIndex(0)
    assert dialog.btn_print.isEnabled() and not dialog.combo_paper.toolTip()


def test_bad_settings_and_failed_save_do_not_block_printing(print_session, monkeypatch):
    workspace, store = print_session
    settings = preferences()
    settings.setValue(PRINT_SETTINGS_KEY, "broken")
    settings.sync()
    dialog = PrintDialog(None, workspace, store)
    assert dialog.canvas.options.scale_mode == "fit" and dialog.btn_print.isEnabled()
    notices = []
    monkeypatch.setattr("app.printing.save_preferences", lambda *_: False)
    monkeypatch.setattr("app.printing.QMessageBox.information", lambda *args: notices.append(args[-1]))
    dialog.do_print()
    assert dialog.result() == dialog.DialogCode.Accepted
    assert len(notices) == 1 and "已提交" in notices[0]


@pytest.mark.parametrize('batch', [False, True])
def test_orientation_buttons_follow_current_sheet_and_manual_override(printing_case, qapp, batch):
    from app.printing import _BatchPrintFile

    ws, store, source, _ = printing_case
    ws.pages[1] = ws.pages[1].rotated(90)
    files = [_BatchPrintFile(str(source), list(ws.pages))] if batch else None
    dialog = PrintDialog(None, None if batch else ws, store, files=files)
    try:
        if batch:
            dialog._batch_read_on_show = False
            dialog.batch_list.setCurrentRow(0)
            dialog._select_batch_file()
        dialog.radio_double.setChecked(True)
        dialog._set_sheet_counter(0)
        assert dialog.canvas.sheets[0].mixed
        assert '正面横向，背面纵向' in dialog.orientation_caption.text()
        buttons = dialog.combo_orient.group
        buttons.button(1).click()
        assert not buttons.button(1).icon().isNull() and buttons.button(0).icon().isNull()
        assert dialog._collect_options().orientation == 'portrait'
        assert all(s.front_portrait and s.back_portrait for s in dialog.canvas.sheets)
        buttons.button(2).click()
        assert all(not s.front_portrait and not s.back_portrait for s in dialog.canvas.sheets)
        buttons.button(0).click()
        assert not buttons.button(0).icon().isNull() and buttons.button(2).icon().isNull()
        dialog._set_sheet_counter(1)
        assert '当前横向' in dialog.orientation_caption.text()
        assert dialog.canvas.sheets[0].mixed
    finally:
        dialog.close()


def send_wheel(widget, delta):
    point = widget.rect().center()
    event = QWheelEvent(QPointF(point), QPointF(widget.mapToGlobal(point)), QPoint(), QPoint(0, delta),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                        Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)


@pytest.mark.parametrize("scope, subset, expected", [
    ("all", "odd", [0, 2]), ("all", "even", [1]),
    ("selected", "odd", [2]), ("selected", "even", [1]),
    ("custom", "odd", [2]), ("custom", "even", [1]),
])
def test_print_page_subset_uses_document_numbers(printing_case, scope, subset, expected):
    workspace, store, *_ = printing_case
    workspace.set_selection({1, 2}, 1)
    dialog = PrintDialog(None, workspace, store)
    try:
        assert dialog.radio_sel.isChecked()
        if scope == "all":
            dialog.radio_all.setChecked(True)
        elif scope == "custom":
            dialog.radio_custom.setChecked(True)
            dialog.edit_range.setText("2-3")
        dialog.combo_page_subset.setCurrentIndex(dialog.combo_page_subset.findData(subset))
        assert dialog._collect_options().page_indices == expected
        assert [sheet.front for sheet in dialog.canvas.sheets] == expected
        dialog.check_reverse.setChecked(True)
        assert [sheet.front for sheet in dialog.canvas.sheets] == expected[::-1]
        dialog.combo_page_subset.setCurrentIndex(0)
        assert dialog._collect_indices() == ([0, 1, 2] if scope == "all" else [1, 2])
    finally:
        dialog.close()


def test_print_page_subset_empty_range_and_invalid_input(printing_case):
    workspace, store, *_ = printing_case
    dialog = PrintDialog(None, workspace, store)
    try:
        dialog.radio_custom.setChecked(True)
        dialog.edit_range.setText("1")
        dialog.combo_page_subset.setCurrentIndex(dialog.combo_page_subset.findData("even"))
        assert dialog._collect_options().page_indices == []
        assert not dialog.canvas.sheets and not dialog.btn_print.isEnabled()
        assert dialog.label_range_error.text() == "所选范围内没有偶数页"
        dialog.edit_range.clear()
        assert dialog._collect_indices() == []
        assert dialog.label_range_error.text() == "请输入页码范围"
    finally:
        dialog.close()


@pytest.mark.parametrize("orientation", ["auto", "portrait", "landscape"])
@pytest.mark.parametrize("order", ["row", "column"])
@pytest.mark.parametrize("reverse", [False, True])
def test_two_page_vertical_grid_preserves_order_and_partial_sheet(orientation, order, reverse):
    options = PrintOptions(page_indices=[0, 1, 2], pages_per_face=2, two_page_layout="vertical",
                           orientation=orientation, cell_order=order, reverse=reverse)
    sheets = build_sheets([None] * 3, options, None)
    assert [face_pages(sheet) for sheet in sheets] == ([(2, 1), (0,)] if reverse else [(0, 1), (2,)])
    assert all(sheet.back is None and not sheet.back_pages for sheet in sheets)
    assert all(sheet.front_portrait == (orientation != "landscape") for sheet in sheets)
    area = QRectF(10, 20, 200, 280)
    first = list(face_cells(area, face_pages(sheets[0]), options))
    last = list(face_cells(area, face_pages(sheets[1]), options))
    assert first[0][1].center().x() == first[1][1].center().x()
    assert first[0][1].bottom() < first[1][1].top()
    assert first[0][1] == last[0][1]
    assert all(area.contains(cell) for _, cell in first + last)


def test_vertical_invoice_pdf_output_matches_preview_slots(printing_case, tmp_path):
    workspace, store, source, colors = printing_case
    original = source.read_bytes()
    options = PrintOptions(page_indices=[0, 1, 2], pages_per_face=2, two_page_layout="vertical",
                           paper=QPageSize.PageSizeId.A4, margin_mm=5)
    output = tmp_path / "two-per-a4.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(output))
    render_pages_to_printer(printer, store, workspace.pages, options)
    with pymupdf.open(output) as printed:
        assert len(printed) == 2
        for index, page in enumerate(printed):
            assert page.rect.width == pytest.approx(210 / 25.4 * 72, abs=1)
            assert page.rect.height == pytest.approx(297 / 25.4 * 72, abs=1)
            image = page.get_pixmap(colorspace=pymupdf.csRGB, alpha=False)
            expected = colors[:2] if index == 0 else [colors[2], (1, 1, 1)]
            for slot, color in enumerate(expected):
                pixel = image.pixel(image.width // 2, round(image.height * (.25 + .5 * slot)))
                assert max(abs(actual - round(wanted * 255)) for actual, wanted in zip(pixel, color)) < 5
            slots = {}
            for info in page.get_image_info():
                band = pymupdf.Rect(info["bbox"])
                slot = band.y0 > page.rect.height / 2
                slots[slot] = slots.get(slot, band) | band
            assert len(slots) == (2 if index == 0 else 1)
            for rectangle in slots.values():
                assert rectangle.width / rectangle.height == pytest.approx(2.5, rel=.02)
                assert page.rect.contains(rectangle)
    assert source.read_bytes() == original


@pytest.mark.parametrize("booklet", [False, True])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("delta", [-120, 120])
def test_sidebar_wheel_scrolls_without_changing_focused_or_unfocused_controls(printing_case, qapp, booklet, focused, delta):
    workspace, store, _, _ = printing_case
    dialog = PrintDialog(None, workspace, store)
    dialog.resize(880, 600)
    dialog.advanced_toggle.setChecked(True)
    dialog.radio_double.setChecked(True)
    dialog.combo_nup.setCurrentIndex(dialog.combo_nup.findData(4))
    dialog.combo_layout.setCurrentIndex(dialog.combo_layout.findData("booklet" if booklet else "normal"))
    dialog.show()
    qapp.processEvents()
    moved = False
    try:
        initial = dialog._collect_options()
        bar = dialog.sidebar_scroll.verticalScrollBar()
        assert bar.maximum() > 0
        for control in dialog._wheel_controls:
            if not control.isVisible():
                continue
            dialog.sidebar_scroll.ensureWidgetVisible(control)
            control.setFocus() if focused else dialog.canvas.setFocus()
            qapp.processEvents()
            signal = control.currentIndexChanged if isinstance(control, QComboBox) else control.valueChanged
            spy = QSignalSpy(signal)
            old_scroll = bar.value()
            send_wheel(control, delta)
            moved |= bar.value() != old_scroll
            assert not spy
            assert dialog._collect_options() == initial
        assert moved
    finally:
        dialog.close()


@pytest.mark.parametrize("batch", [False, True])
def test_binding_stays_next_to_duplex_without_advanced_settings(printing_case, qapp, batch):
    workspace, store, *_ = printing_case
    dialog = PrintDialog.for_files(None, []) if batch else PrintDialog(None, workspace, store)
    dialog.resize(880, 600)
    dialog.show()
    try:
        qapp.processEvents()
        assert not dialog.duplex_field.isVisible()
        dialog.sidebar_scroll.ensureWidgetVisible(dialog.radio_double)
        dialog.radio_double.click()
        QTest.qWait(60)
        assert dialog.combo_duplex_mode.isVisible() and not dialog.advanced.isVisible()
        assert dialog.sides_field.y() < dialog.duplex_field.y() < dialog.advanced_toggle.y()
        view = dialog.sidebar_scroll.viewport()
        bottom = dialog.combo_duplex_mode.mapTo(view, dialog.combo_duplex_mode.rect().bottomLeft())
        assert view.rect().contains(bottom)
        dialog.combo_duplex_mode.setCurrentIndex(dialog.combo_duplex_mode.findData('short_edge'))
        assert dialog._collect_options().duplex == 'short_edge'
        dialog.radio_single.click()
        assert not dialog.duplex_field.isVisible() and dialog._collect_options().duplex == 'none'
        dialog.radio_double.click()
        assert dialog._collect_options().duplex == 'short_edge'
        dialog.combo_layout.setCurrentIndex(dialog.combo_layout.findData('booklet'))
        assert not dialog.sides_field.isVisible() and not dialog.duplex_field.isVisible()
        dialog.combo_layout.setCurrentIndex(dialog.combo_layout.findData('normal'))
        assert dialog.duplex_field.isVisible() and dialog._collect_options().duplex == 'short_edge'
    finally:
        dialog.close()


@pytest.mark.parametrize("size", [(1120, 760), (880, 600)])
def test_common_controls_and_vertical_layout_remain_discoverable(printing_case, qapp, size):
    workspace, store, _, _ = printing_case
    dialog = PrintDialog(None, workspace, store)
    dialog.resize(*size)
    dialog.show()
    qapp.processEvents()
    try:
        viewport = dialog.sidebar_scroll.viewport()
        assert not dialog.advanced.isVisible()
        assert dialog.combo_color.height() == dialog.spin_copies.height()
        assert dialog.combo_color.mapTo(viewport, QPoint()).y() == dialog.spin_copies.mapTo(viewport, QPoint()).y()
        for control in (dialog.combo_printer, dialog.edit_range, dialog.spin_copies,
                        dialog.combo_paper, dialog.combo_orient, dialog.combo_scale, dialog.combo_nup):
            top = control.mapTo(viewport, QPoint(0, 0))
            bottom = top.y() + control.height()
            assert 0 <= top.y() and bottom <= viewport.height(), control.accessibleName()
        index = dialog.combo_nup.findText("2 页（上下）")
        dialog.combo_nup.setCurrentIndex(index)
        options = dialog._collect_options()
        assert options.pages_per_face == 2 and options.two_page_layout == "vertical"
        assert all(sheet.front_portrait for sheet in dialog.canvas.sheets)
        assert "上下两页" in dialog.label_summary.text() and "纵向 A4" in dialog.label_summary.text()
        assert dialog.btn_print.isVisible()
        dialog.combo_layout.setCurrentIndex(dialog.combo_layout.findData("booklet"))
        assert dialog._collect_options().two_page_layout == "horizontal"
        dialog.combo_layout.setCurrentIndex(dialog.combo_layout.findData("normal"))
        assert dialog._collect_options().two_page_layout == "vertical"
    finally:
        dialog.close()


def test_open_popup_keyboard_and_copy_steps_keep_working(printing_case, qapp):
    workspace, store, _, _ = printing_case
    dialog = PrintDialog(None, workspace, store)
    dialog.show()
    qapp.processEvents()
    try:
        combo = dialog.combo_paper
        combo.setMaxVisibleItems(2)
        combo.view().setFixedHeight(54)
        combo.showPopup()
        qapp.processEvents()
        assert combo.view().isVisible()
        scrollbar = combo.view().verticalScrollBar()
        assert scrollbar.maximum() > 0
        send_wheel(combo.view().viewport(), -120)
        assert scrollbar.value() > 0
        combo.hidePopup()
        before = combo.currentIndex()
        QTest.keyClick(combo, Qt.Key.Key_Down)
        assert combo.currentIndex() == before + 1
        dialog.spin_copies.setValue(2)
        dialog.spin_copies.stepUp()
        assert dialog.spin_copies.value() == 3
        option = QStyleOptionSpinBox()
        dialog.spin_copies.initStyleOption(option)
        up = dialog.spin_copies.style().subControlRect(
            QStyle.ComplexControl.CC_SpinBox, option,
            QStyle.SubControl.SC_SpinBoxUp, dialog.spin_copies)
        QTest.mouseClick(dialog.spin_copies, Qt.MouseButton.LeftButton, pos=up.center())
        assert dialog.spin_copies.value() == 4
    finally:
        dialog.close()


@pytest.mark.parametrize("theme", ["forest", "night"])
@pytest.mark.parametrize("from_main_window", [False, True], ids=["explorer", "main-window"])
def test_batch_print_paper_popup_has_opaque_surface(qapp, monkeypatch, theme, from_main_window):
    from app.themes import current_theme, set_theme_style, theme_manager
    from app.ui import STYLESHEET

    monkeypatch.setattr(QPrinterInfo, "availablePrinterNames", lambda: [])
    previous_theme = current_theme().key
    theme_manager().apply(theme)
    owner = QWidget() if from_main_window else None
    if owner is not None:
        set_theme_style(owner, STYLESHEET)
    dialog = PrintDialog.for_files(owner, [])
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
    combo = dialog.combo_paper
    try:
        dialog.show()
        qapp.processEvents()
        QTest.mouseClick(combo, Qt.MouseButton.LeftButton, pos=combo.rect().center())
        qapp.processEvents()
        assert combo.view().isVisible()
        popup = combo.view().window().grab().toImage()
        x = int(popup.width() * .82)
        inset = round(12 * popup.devicePixelRatio())
        samples = [popup.pixelColor(x, y) for y in range(inset, popup.height() - inset)]
        assert samples and all(color.alpha() == 255 for color in samples)
        assert QColor(current_theme().colors["surface"]) in samples
    finally:
        combo.hidePopup()
        dialog.close()
        dialog.deleteLater()
        if owner is not None:
            owner.deleteLater()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        theme_manager().apply(previous_theme)


@pytest.mark.parametrize("size", [(880, 600), (1120, 760)])
def test_single_print_keeps_properties_visible_and_passes_full_name(printing_case, qapp, monkeypatch, size):
    workspace, store, *_ = printing_case
    name = "Kyocera TASKalfa MZ2300 GX - Network Office Printer " * 2
    opened = []
    monkeypatch.setattr(QPrinterInfo, "availablePrinterNames", lambda: [name])
    monkeypatch.setattr("app.printing.winprint.is_supported", lambda: True)
    monkeypatch.setattr("app.printing.winprint.open_printer_properties", lambda device, **kw: opened.append(device))
    dialog = PrintDialog(None, workspace, store)
    dialog.combo_paper.addItem("Custom extra long paper name " * 4)
    dialog.resize(*size)
    dialog.show()
    try:
        for expanded in (False, True):
            dialog.advanced_toggle.setChecked(expanded)
            qapp.processEvents()
            view = dialog.sidebar_scroll
            button = dialog.btn_printer_props
            combo = dialog.combo_printer
            assert view.widget().width() <= view.viewport().width()
            assert button.visibleRegion().contains(button.rect())
            assert (button.y(), button.height()) == (combo.y(), combo.height())
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert opened == [name, name]
    finally:
        dialog.close()


def test_long_translated_print_options_wrap_before_clipping_properties(printing_case, qapp, monkeypatch):
    from app import i18n
    from app.themes import current_font_scale, current_theme, theme_manager

    workspace, store, *_ = printing_case
    workspace.pages = workspace.pages[:1] * 1000
    workspace.select_every_page()
    previous = current_font_scale()
    theme = current_theme().key
    theme_manager().apply(theme, font_scale=120)
    try:
        for language in ('es', 'de', 'fr', 'ja'):
            monkeypatch.setattr(i18n, '_language', language)
            monkeypatch.setattr(i18n, '_catalogue', i18n._load(language))
            dialog = PrintDialog(None, workspace, store)
            try:
                dialog.resize(880, 600)
                dialog.advanced_toggle.setChecked(True)
                dialog.show()
                for mode in ('normal', 'booklet'):
                    dialog.combo_layout.setCurrentIndex(dialog.combo_layout.findData(mode))
                    qapp.processEvents()
                    sidebar = dialog.sidebar_scroll
                    assert sidebar.widget().width() <= sidebar.viewport().width(), (language, mode)
                    props = dialog.btn_printer_props
                    assert props.visibleRegion().boundingRect() == props.rect(), (language, mode)
                    reset = dialog.btn_reset_settings
                    assert reset.text().strip("…") and reset.accessibleName() in reset.toolTip()
            finally:
                dialog.close()
                dialog.deleteLater()
    finally:
        theme_manager().apply(theme, font_scale=previous)


def test_batch_print_printer_row_stays_aligned_and_full_name_is_available(qapp, monkeypatch):
    from app.themes import current_theme, theme_manager

    name = "HP LaserJet Enterprise MFP M528 (Floor 2)"
    monkeypatch.setattr(QPrinterInfo, "availablePrinterNames", lambda: [name, "Canon iR-ADV C3530"])
    monkeypatch.setattr(QPrinterInfo, "defaultPrinterName", lambda: name)
    previous_theme = current_theme().key
    theme_manager().apply("forest")
    dialog = PrintDialog.for_files(None, [])
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
    combo = dialog.combo_printer
    properties = dialog.btn_printer_props
    combo.setFixedWidth(170)
    try:
        dialog.show()
        qapp.processEvents()
        option = QStyleOptionComboBox()
        combo.initStyleOption(option)
        assert "\n" not in option.currentText and option.currentText.endswith("…")
        field_rect, button_rect = combo.geometry(), properties.geometry()
        assert (field_rect.top(), field_rect.height()) == (button_rect.top(), button_rect.height())
        combo.setCurrentIndex(1)
        qapp.processEvents()
        assert combo.geometry() == field_rect and properties.geometry() == button_rect
        combo.setCurrentIndex(0)
        qapp.processEvents()

        point = combo.rect().center()
        qapp.sendEvent(combo, QHelpEvent(QEvent.Type.ToolTip, point, combo.mapToGlobal(point)))
        assert name in QToolTip.text()
        QToolTip.hideText()

        QTest.mouseClick(combo, Qt.MouseButton.LeftButton, pos=combo.rect().center())
        qapp.processEvents()
        assert combo.view().isVisible()
        labels = []
        draw_text = QPainter.drawText

        def capture_label(painter, *args):
            if args and isinstance(args[-1], str):
                labels.append(args[-1])
            return draw_text(painter, *args)

        with monkeypatch.context() as popup_paint:
            popup_paint.setattr(QPainter, "drawText", capture_label)
            combo.view().window().grab()
        assert name in labels
    finally:
        combo.hidePopup()
        dialog.close()
        dialog.deleteLater()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        theme_manager().apply(previous_theme)
