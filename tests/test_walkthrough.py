from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest
from PyQt6.QtCore import QItemSelectionModel, QMimeData, QPoint, QSize, QThreadPool, QTimer, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtGui import QColor, QDesktopServices, QDragLeaveEvent, QDragMoveEvent, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QLabel,
    QListView,
    QMenu,
    QMessageBox,
    QTabBar,
    QToolButton,
)

from app.ui import (
    ARRANGE_ZOOM_MAX,
    ARRANGE_ZOOM_MIN,
    MIME,
    MainWindow,
    THUMB_ITEM_H_PAD,
    THUMB_ITEM_W_PAD,
    THUMB_LIST_SPACING,
    THUMB_MIN_H,
    THUMB_MIN_W,
    THUMB_PAD,
    THUMB_RATIO_DEFAULT,
    THUMB_RATIO_MAX,
    THUMB_RATIO_MIN,
    THUMB_W,
    ZOOM_MAX,
    ZOOM_STEP,
    sidebar_thumb_width,
    thumb_ratio,
    wheel_zoom_steps,
)


@pytest.mark.parametrize('ending', ['complete', 'cancel', 'close'])
def test_excel_preparation_keeps_ui_responsive(window, qapp, tmp_path, monkeypatch, ending):
    import threading
    import time
    from app.pdf2excel.models import ConversionResult
    from app.pdf2excel.quality import assess_conversion
    import app.pdf2excel.converter as converter

    source = tmp_path / 'input.pdf'
    _make_pdf(source, 2, 'test')
    assert window._load_one(str(source))
    window.ws.select_index(0)
    window.ws.rotate(90)
    entered, release = threading.Event(), threading.Event()
    observed = {}
    def save_dialog(*args, **kwargs):
        observed['options'] = kwargs.get('options')
        return str(tmp_path / 'output.xlsx'), ''
    def prepare(store, pages, dest, *, progress_callback=None, options=None, cancel=None):
        observed['thread'] = threading.get_ident()
        observed['temp'] = dest
        observed['rotation'] = pages[0].rotation
        observed['progress'] = progress_callback
        entered.set()
        assert release.wait(5), 'Test did not release preparation'
    def convert(*args, **kwargs):
        result = ConversionResult([], 2, 0, 0, [])
        return result, assess_conversion(result)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', save_dialog)
    from app import pdfworker
    monkeypatch.setattr(pdfworker, 'write_pdf', prepare)
    monkeypatch.setattr(converter, 'convert_pdf_to_excel', convert)
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: None)
    ticks = []
    timer = QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start()
    worker = None
    try:
        window.convert_to_excel()
        worker = window._conv_thread
        deadline = time.monotonic() + 3
        while (not entered.is_set() or len(ticks) < 3) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(.002)
        assert entered.is_set()
        assert len(ticks) >= 3
        assert worker.isRunning()
        assert observed['thread'] != threading.get_ident()
        assert observed['rotation'] == 90
        assert callable(observed['progress'])
        assert not (observed['options'] or QFileDialog.Option(0)) & QFileDialog.Option.DontUseNativeDialog
        window.convert_to_excel()
        assert window._conv_thread is worker
        if ending == 'cancel':
            window._conv_prog.canceled.emit()
            assert worker._cancelled
        elif ending == 'close':
            window.close()
            assert window._conv_thread is worker
            assert worker._cancelled
        release.set()
        deadline = time.monotonic() + 3
        while window._conv_thread is not None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(.002)
        assert window._conv_thread is None
        assert not __import__('os').path.exists(observed['temp'])
    finally:
        timer.stop()
        release.set()
        if getattr(window, '_conv_thread', None) is not None:
            window._conv_thread.wait(5000)
            qapp.processEvents()


@pytest.fixture
def opened_export_folders(monkeypatch):
    opened = []

    def open_url(url):
        opened.append(Path(url.toLocalFile()))
        return True

    monkeypatch.setattr(QDesktopServices, 'openUrl', open_url)
    monkeypatch.setattr(QMessageBox, 'exec', lambda box: pytest.fail(f'Unexpected modal: {box.text()}'))
    return opened


def _watch_export_success(window, output, monkeypatch):
    shown = []
    show = window._show_export_success

    def show_after_write(folder, *, path):
        assert output.stat().st_size > 0
        assert Path(path) == output
        shown.append(Path(folder))
        show(folder, path=path)

    monkeypatch.setattr(window, '_show_export_success', show_after_write)
    return shown


def _export_folder_button(window):
    button = window.findChild(QAbstractButton, 'exportOpenFolder')
    assert button is not None and button.isVisible()
    return button


@pytest.mark.parametrize('selected,from_menu', [(False, False), (True, False), (True, True)])
def test_excel_real_worker_exports(window, qapp, tmp_path, monkeypatch, selected, from_menu, opened_export_folders):
    import time
    import openpyxl
    from PyQt6.QtCore import QStandardPaths
    from app import storage

    source, output = tmp_path / 'table.pdf', tmp_path / 'out.xlsx'
    shown = _watch_export_success(window, output, monkeypatch)
    downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    expected_folder = Path(downloads) if downloads else Path.home() / 'Downloads'
    if selected and not from_menu:
        expected_folder = tmp_path / 'chosen-exports'
        expected_folder.mkdir()
        storage.save_directory('output', expected_folder)
    with pymupdf.open() as doc:
        for price in (123, 124):
            page = doc.new_page(width=400, height=400)
            for x in (50, 150, 250):
                page.draw_line((x, 50), (x, 150))
            for y in (50, 100, 150):
                page.draw_line((50, y), (250, y))
            for r, row in enumerate([['Name', 'Price'], ['ABC', str(price)]]):
                for c, value in enumerate(row):
                    page.insert_text((55 + c * 100, 75 + r * 50), value)
        doc.save(source)
    if from_menu:
        from app import pdfstructure

        signature_steps = pdfstructure.signature_steps

        def deferred_signature_steps(doc):
            yield
            return (yield from signature_steps(doc))

        monkeypatch.setattr(pdfstructure, 'signature_steps', deferred_signature_steps)
    assert window.open_files_in_tabs([str(source)])
    suggested_paths = []

    def choose_output(parent, title, suggested, file_filter, **kwargs):
        suggested_paths.append(Path(suggested))
        return str(output), ''

    monkeypatch.setattr(QFileDialog, 'getSaveFileName', choose_output)
    messages = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a: messages.append(a[-1]))
    if from_menu:
        from app.exportdialogs import ExcelExportDialog

        assert window.convert_action.isEnabled()
        window._ensure_tools()
        assert window.convert_content.currentData() == 'layout'
        window.convert_content.setCurrentIndex(window.convert_content.findData('tables'))
        window.convert_range_mode.setChecked(True)
        window.convert_range.setText('1')
        values = window.shortcut_manager.values()
        values['export_excel.apply'] = ['F7']
        assert not window.shortcut_manager.apply(values)
        panel_state = (window.act_tools.isChecked(), window._tool_index, window.stack.currentIndex())
        settings_opened = []
        errors = []

        def choose_settings(dialog):
            settings_opened.append(True)
            try:
                assert QApplication.activeModalWidget() is dialog
                assert dialog.options.content.currentData() == 'tables'
                assert dialog.options.range_mode.isChecked()
                assert dialog.options.range.text() == '1'
                dialog.options.range.setText('99')
                assert not dialog.start.isEnabled()
                if len(settings_opened) == 1:
                    dialog.options.content.setCurrentIndex(dialog.options.content.findData('layout'))
                    dialog.options.all.click()
                    dialog.reject()
                    return
                dialog.options.range.setText('2')
                assert dialog.start.isEnabled()
                dialog.activateWindow()
                dialog.options.range.setFocus()
                qapp.processEvents()
                QTest.keyClick(dialog.options.range, Qt.Key.Key_F7)
                assert dialog.result() == QDialog.DialogCode.Accepted
            except Exception as exc:
                errors.append(exc)
                dialog.reject()

        def exec_settings(dialog):
            # Drive this window only after its own modal loop has opened.
            QTimer.singleShot(0, lambda: choose_settings(dialog))
            timeout = QTimer(dialog)
            timeout.setSingleShot(True)
            timeout.timeout.connect(dialog.reject)
            timeout.start(5000)
            try:
                return QDialog.exec(dialog)
            finally:
                timeout.stop()

        monkeypatch.setattr(ExcelExportDialog, 'exec', exec_settings)
        assert window.store._source(window.ws.pages[0].source_id).safety.signature == 'pending'
        window.convert_action.trigger()
        assert len(settings_opened) == 1 and not errors, errors
        assert getattr(window, '_conv_thread', None) is None
        assert window.convert_range_mode.isChecked() and window.convert_range.text() == '1'
        assert window.convert_content.currentData() == 'tables'
        window.convert_action.trigger()
        assert len(settings_opened) == 2 and not errors, errors
        assert window.convert_range_mode.isChecked() and window.convert_range.text() == '2'
        assert (window.act_tools.isChecked(), window._tool_index, window.stack.currentIndex()) == panel_state
    else:
        window.open_export_tool(2)
        assert window.convert_content.currentData() == 'layout'
        if selected:
            window.convert_content.setCurrentIndex(window.convert_content.findData('tables'))
            window.ws.select_index(0)
            window.convert_selected.setChecked(True)
        window.convert_to_excel()
    worker = getattr(window, '_conv_thread', None)
    assert worker is not None
    assert worker.content_mode == ('tables' if selected else 'layout')
    try:
        deadline = time.monotonic() + 10
        while window._conv_thread is not None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(.002)
        assert window._conv_thread is None
        assert not messages and shown == [output.parent]
        assert not opened_export_folders
        _export_folder_button(window).click()
        assert opened_export_folders == [output.parent]
        assert suggested_paths == [expected_folder / 'table.xlsx']
        wb = openpyxl.load_workbook(output)
        try:
            prices = [124] if from_menu else [123] if selected else [123, 124]
            assert [list(sheet.values) for sheet in wb.worksheets] == [
                [('Name', 'Price'), ('ABC', price)] for price in prices
            ]
        finally:
            wb.close()
    finally:
        if getattr(window, '_conv_thread', None) is not None:
            worker.cancel()
            worker.wait(10000)
            qapp.processEvents()


@pytest.mark.parametrize('kind', ['txt', 'pdf'])
def test_simple_conversions_open_the_output_folder(window, tmp_path, monkeypatch, kind, opened_export_folders):
    output_dir = tmp_path / 'out'
    output_dir.mkdir()
    output = output_dir / f'converted.{kind}'
    shown = _watch_export_success(window, output, monkeypatch)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args, **kwargs: (str(output), ''))
    if kind == 'txt':
        source = tmp_path / 'source.pdf'
        _make_pdf(source, 1, 'Generated text')
        assert window._load_one(str(source))
        window.export_text()
        assert 'Generated text' in output.read_text(encoding='utf-8-sig')
    else:
        from PIL import Image
        from app.exportdialogs import ImageImportDialog

        source = tmp_path / 'source.png'
        Image.new('RGB', (16, 16), 'white').save(source)

        def select_image(dialog):
            dialog.add_paths([str(source)])
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(ImageImportDialog, 'exec', select_image)
        window.images_to_pdf()
        with pymupdf.open(output) as document:
            assert len(document) == 1
    assert shown == [output_dir] and not opened_export_folders
    _export_folder_button(window).click()
    assert opened_export_folders == [output_dir]


def test_export_notice_persists_without_stealing_focus_and_uses_latest_folder(
        window, qapp, tmp_path, monkeypatch, opened_export_folders):
    source = tmp_path / 'source.pdf'
    _make_pdf(source, 1, 'Generated text')
    assert window.open_files_in_tabs([str(source)])
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    destinations = iter((first / 'out.txt', second / 'out.txt'))
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kw: (str(next(destinations)), ''))
    window.activateWindow()
    window.preview_view.setFocus()
    qapp.processEvents()
    assert qapp.focusWidget() is window.preview_view
    initial_reader_size = window.centralWidget().size()

    show = window._show_export_success

    def show_without_stealing_focus(folder, *, path):
        focus = qapp.focusWidget()
        show(folder, path=path)
        assert qapp.focusWidget() is focus

    monkeypatch.setattr(window, '_show_export_success', show_without_stealing_focus)
    window.export_text()
    open_folder = _export_folder_button(window)
    assert window.focusWidget() is window.preview_view
    open_folder.click()
    assert opened_export_folders == [first]
    window.export_text()
    open_folder = _export_folder_button(window)
    assert window.focusWidget() is window.preview_view
    QTest.qWait(6200)  # Even after TXT's ordinary status message expires.
    assert open_folder.isVisible() and qapp.activeModalWidget() is None
    assert window.centralWidget().size() == initial_reader_size
    position = open_folder.mapTo(window, open_folder.rect().center())
    assert window.rect().contains(position)
    assert position.x() > window.width() // 2 and position.y() > window.height() // 2

    # Offscreen Qt can deactivate the parent when its progress dialog closes.
    window.activateWindow()
    qapp.processEvents()
    assert qapp.focusWidget() is window.preview_view
    for _ in range(len(window.findChildren(QAbstractButton))):
        if qapp.focusWidget() is open_folder:
            break
        QTest.keyClick(qapp.focusWidget(), Qt.Key.Key_Tab)
    assert qapp.focusWidget() is open_folder
    QTest.keyClick(open_folder, Qt.Key.Key_Space)
    assert opened_export_folders == [first, second]
    assert open_folder.isVisible()
    QTest.keyClick(open_folder, Qt.Key.Key_Tab)
    dismiss = window.findChild(QAbstractButton, 'exportCloseNotice')
    assert qapp.focusWidget() is dismiss and dismiss.accessibleName() == '关闭'
    QTest.keyClick(dismiss, Qt.Key.Key_Space)
    qapp.processEvents()
    assert not open_folder.isVisible()
    assert window.centralWidget().size() == initial_reader_size


def test_excel_export_with_structure_warning_keeps_details(window, tmp_path, monkeypatch):
    source, output = tmp_path / 'scan.pdf', tmp_path / 'scan.xlsx'
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=180)
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 10, 10), 0)
        pix.clear_with(100)
        page.insert_image(page.rect, pixmap=pix)
        doc.save(source)
    assert window.open_files_in_tabs([str(source)])
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kwargs: (str(output), ''))
    details = []

    def capture_box(box):
        if box.windowTitle() == '发现扫描页':
            skip = next(button for button in box.buttons() if button.text() == '忽略并直接转换')
            QTimer.singleShot(0, skip.click)
            return original_exec(box)
        details.append((box.windowTitle(), box.detailedText()))
        return QMessageBox.StandardButton.Ok.value

    original_exec = QMessageBox.exec
    monkeypatch.setattr(QMessageBox, 'exec', capture_box)
    window.convert_to_excel()
    worker = window._conv_thread
    try:
        assert worker.wait(10000)
    finally:
        QApplication.processEvents()
    assert window._conv_thread is None and output.stat().st_size > 0
    assert not any(button.isVisible() for button in window.findChildren(QAbstractButton, 'exportOpenFolder'))
    [(title, detail)] = details
    assert title == '转换提示' and '没有可用文本层' in detail


def test_excel_preparation_failure_cleans_up(window, qapp, tmp_path, monkeypatch):
    import os
    import time
    source = tmp_path / 'input.pdf'
    _make_pdf(source, 1, 'test')
    assert window._load_one(str(source))
    window.ws.select_index(0)
    window.ws.rotate(90)
    paths, messages = [], []
    def fail(store, pages, dest, *, progress_callback=None, options=None, cancel=None):
        assert callable(progress_callback)
        paths.append(dest)
        raise OSError('preparation failed')
    from app import pdfworker
    monkeypatch.setattr(pdfworker, 'write_pdf', fail)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(tmp_path / 'out.xlsx'), ''))
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a: messages.append(a[-1]))
    window.convert_to_excel()
    worker = window._conv_thread
    try:
        deadline = time.monotonic() + 3
        while window._conv_thread is not None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(.002)
        assert window._conv_thread is None
        assert messages and 'preparation failed' in messages[0]
        assert paths and not os.path.exists(paths[0])
    finally:
        if getattr(window, '_conv_thread', None) is not None:
            worker.wait(5000)
            qapp.processEvents()


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    return app


def _make_pdf(path, n, label, rotation=0, w=300, h=400):
    doc = pymupdf.open()
    for i in range(n):
        page = doc.new_page(width=w, height=h)
        page.insert_text((40, 80), f"{label}-{i + 1}", fontsize=24)
        if rotation:
            page.set_rotation(rotation)
    doc.save(path)
    doc.close()


def _make_shaped_pdf(path, shapes):
    """每页给一组 (宽, 高)，用来试横竖混排。"""
    doc = pymupdf.open()
    for i, (w, h) in enumerate(shapes):
        page = doc.new_page(width=w, height=h)
        page.insert_text((40, 80), f"S-{i + 1}", fontsize=24)
    doc.save(path)
    doc.close()


@pytest.fixture
def window(qapp):
    win = MainWindow()
    win.show()
    qapp.processEvents()
    yield win
    win.ws.reset()
    win.store.close_all()
    win.close()


def test_open_arrange_save(window, tmp_path):
    window._window_settings.setValue('saving/default_mode', 'overwrite')
    window._window_settings.setValue('saving/skip_overwrite_confirmation', True)
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 5, "C")
    original = src.read_bytes()
    assert window._load_one(str(src))
    window.ws.select_index(2)
    window.ws.move_page(2, 0)
    window.ws.rotate(90)
    assert window.ws.dirty
    assert src.read_bytes() == original
    assert window.save()
    assert not window.ws.dirty
    assert src.read_bytes() != original
    with pymupdf.open(src) as written:
        assert written.page_count == 5
        assert written[0].rotation == 90


@pytest.mark.parametrize("permissions", [4095, 0])
def test_decrypt_entry_and_owner_prompt(window, tmp_path, monkeypatch, permissions):
    from app import exportdialogs
    from app.pdfio import WriteResult
    source, target = tmp_path / "encrypted.pdf", tmp_path / "decrypted.pdf"
    assert not window.decrypt_action.isEnabled()
    with pymupdf.open() as doc:
        doc.new_page()
        doc.save(source, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                 user_pw="", owner_pw="owner", permissions=permissions)
    assert window._load_one(str(source))
    window.open_export_tool(6)
    window.refresh()
    assert window.decrypt_action.isEnabled() and window.decrypt_button.isEnabled()
    assert window.decrypt_action.text() == "解密另存"
    prompts, writes = [], []
    def password(*args):
        prompts.append(args)
        return "owner", True
    def write(pages, path, title, **kwargs):
        writes.append((pages, path, kwargs["options"]))
        return WriteResult(path)
    monkeypatch.setattr(QInputDialog, "getText", password)
    monkeypatch.setattr(exportdialogs, "new_pdf_path", lambda *args: str(target))
    monkeypatch.setattr(window, "_write_pdf", write)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    window.decrypt_action.trigger()
    assert len(prompts) == (0 if permissions == 4095 else 1)
    assert len(writes) == 1
    pages, path, options = writes[0]
    assert tuple(pages) == tuple(window.ws.pages) and path == str(target)
    assert not options.preserve_encryption and options.encryption is None
    assert options.operation == "decrypt"
    assert window.ws.path == str(source) and not window.ws.dirty
    assert window.store._source(pages[0].source_id).safety.encrypted


def test_details_separate_source_rotation_from_this_session(window, tmp_path):
    """源文件自带 /Rotate 时，面板要把「本次旋转」和「源文件旋转」分开说清楚。"""
    src = tmp_path / "scan.pdf"
    _make_pdf(src, 1, "S", rotation=90)
    assert window._load_one(str(src))
    window.ws.select_index(0)
    window.refresh()
    assert "本次旋转 0°" in window.details.text()
    assert "源文件已旋转 90°" in window.details.text()

    window.ws.rotate(90)
    window.refresh()
    assert "本次旋转 90°" in window.details.text()
    assert "源文件已旋转 90°" in window.details.text()

    index = window.model.index(0)
    tip = window.model.data(index, Qt.ItemDataRole.ToolTipRole)
    assert "本次旋转 90°" in tip
    assert "源文件已旋转 90°" in tip


def test_details_omit_source_rotation_when_it_is_zero(window, tmp_path):
    src = tmp_path / "plain.pdf"
    _make_pdf(src, 1, "P")
    assert window._load_one(str(src))
    window.ws.select_index(0)
    window.refresh()
    assert "本次旋转 0°" in window.details.text()
    assert "源文件" not in window.details.text()


def test_merge_keeps_a_and_can_still_save_a_copy(window, tmp_path):
    a = tmp_path / "A.pdf"
    b = tmp_path / "B.pdf"
    _make_pdf(a, 1, "A")
    _make_pdf(b, 1, "B")
    a_bytes, b_bytes = a.read_bytes(), b.read_bytes()
    assert window._load_one(str(a))
    assert window._load_one(str(b))
    assert window.ws.path == str(a)
    assert window.ws.dirty
    out = tmp_path / "合订.pdf"
    window.store.write(window.ws.pages, str(out))
    window.ws.rebase_to_saved_file(str(out), window.store.load(str(out)))
    assert a.read_bytes() == a_bytes
    assert b.read_bytes() == b_bytes
    assert pymupdf.open(out).page_count == 2


def test_split_keeps_dirty_workspace(window, tmp_path):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 3, "C")
    assert window._load_one(str(src))
    window.ws.select_index(0)
    window.ws.delete_selected()
    out = tmp_path / "parts"
    out.mkdir()
    groups = [[i] for i in range(len(window.ws.pages))]
    dests = [str(out / f"p{i}.pdf") for i in range(len(groups))]
    window.store.write_groups(window.ws.pages, groups, dests)
    assert len(list(out.glob("*.pdf"))) == 2
    assert window.ws.dirty
    assert window.ws.path.endswith("合同.pdf")


def test_confirm_leave_when_clean(window, tmp_path):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 1, "C")
    assert window._load_one(str(src))
    assert window.confirm_leave() is True


def test_zero_pages_save_blocked(window, tmp_path, monkeypatch):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 1, "C")
    assert window._load_one(str(src))
    window.ws.select_every_page()
    window.ws.delete_selected()
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    assert window.save() is False


def test_preview_and_thumbs_render(window, tmp_path, qapp):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 2, "C")
    assert window._load_one(str(src))
    window.refresh()
    for i in range(window.model.rowCount()):
        window.model.data(window.model.index(i), Qt.ItemDataRole.DecorationRole)
    _settled_thumb(window, qapp)
    assert window._preview_image is not None
    assert not window._preview_image.isNull()
    assert not window.preview_view.photo().isNull()
    assert window.model.thumbs


def test_zoom_in_renders_wider(window, tmp_path, qapp):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 1, "C")
    assert window._load_one(str(src))
    window.refresh()
    window.resize(1100, 720)
    window._set_zoom(1.0)
    base = window._preview_render_width()
    window.zoom_in()
    assert window._zoom > 1
    assert window._preview_render_width() > base
    window.zoom_fit()
    window._zoom_animation.setCurrentTime(window._zoom_animation.duration())
    QTest.qWait(30)
    qapp.processEvents()
    assert window._zoom_mode == 'width'
    width = window.preview_view.page_rects[window.ws.preview_index()].width()
    assert window.preview_view.transform().m11() * width == pytest.approx(
        window.preview_view.viewport().width() - 24, abs=2)


def test_wheel_zoom_is_debounced(window, tmp_path):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 1, "C")
    assert window._load_one(str(src))
    window.refresh()
    calls = {"n": 0}
    orig = window._update_preview

    def wrapped():
        calls["n"] += 1
        orig()

    window._update_preview = wrapped
    calls["n"] = 0
    window._set_zoom(1.0)
    for _ in range(8):
        window._set_zoom(min(ZOOM_MAX, window._zoom * ZOOM_STEP))
    assert calls["n"] == 0
    assert window._preview_timer.isActive()
    assert window._zoom <= ZOOM_MAX


def _enter_arrange(window, tmp_path, name="合同.pdf"):
    """进入编排视图。窗口得真的显示过，分栏和网格尺寸才算得准。"""
    src = tmp_path / name
    _make_pdf(src, 4, "C")
    assert window._load_one(str(src))
    window.resize(1100, 720)
    window.show()
    app = QApplication.instance()
    if app is not None:
        app.processEvents()
    window._fit_thumbs()
    window.refresh()
    window.stack.setCurrentIndex(1)


def test_arrange_zoom_scales_only_the_arrange_view(window, tmp_path):
    _enter_arrange(window, tmp_path)
    sidebar = window.left_view.iconSize()
    assert window.model.icon_w == THUMB_W

    window.arrange_zoom_in()
    assert window._arrange_zoom > 1.0
    assert window.model.icon_w > THUMB_W
    assert window.arrange_view.iconSize().width() == window.model.icon_w
    assert window.left_view.iconSize() == sidebar


def test_sidebar_resize_does_not_overwrite_arrange_zoom(window, tmp_path, qapp):
    """阅读侧栏变宽或收起后，F6 返回整理页面时卡片尺寸和缩放读数都保持不变。"""
    _enter_arrange(window, tmp_path)
    window.activateWindow()
    qapp.processEvents()
    view = window.arrange_view
    window.arrange_zoom_in()
    zoomed = view.iconSize()
    card = view.visualRect(window.model.index(0)).size()
    for width in (260, 560, 0):
        QTest.keyClick(window, Qt.Key.Key_F6)
        window.immersive.auto_action.setChecked(False)
        window.act_pages.setChecked(bool(width))
        qapp.processEvents()
        if width:
            split = window.reader_split
            split.setSizes([width, sum(split.sizes()) - width])
            qapp.processEvents()
            window._fit_thumbs()
            assert split.sizes()[0] == width
        assert window.left_view.isVisible() == bool(width)
        QTest.keyClick(window, Qt.Key.Key_F6)
        qapp.processEvents()
        assert view.isVisible() and window.arrange_zoom_label.text() == "125%"
        assert view.iconSize() == zoomed
        assert window.model.icon_w == zoomed.width()
        assert view.visualRect(window.model.index(0)).size() == card

    QTest.keyClick(window, Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier)
    assert window.arrange_zoom_label.text() == "100%"
    assert window.model.icon_w == view.iconSize().width() == THUMB_W
    assert not window.ws.dirty


def test_arrange_zoom_follows_the_tab_after_widening_reader_sidebar(window, tmp_path, qapp):
    _enter_arrange(window, tmp_path)
    window.arrange_zoom_in()
    first = window.arrange_view.iconSize()
    window.set_work_mode(0)
    other = tmp_path / "second.pdf"
    _make_pdf(other, 4, "B")
    assert window.open_files_in_tabs([str(other)])
    window.immersive.auto_action.setChecked(False)
    window.act_pages.setChecked(True)
    qapp.processEvents()
    split = window.reader_split
    split.setSizes([560, sum(split.sizes()) - 560])
    window._fit_thumbs()
    window.set_work_mode(1)
    assert window.model.icon_w == THUMB_W
    window.arrange_zoom_out()
    second = window.arrange_view.iconSize()
    assert second.width() < THUMB_W < first.width()
    for step, expected in ((-1, first), (1, second)):
        window.step_tab(step)
        qapp.processEvents()
        assert window.arrange_view.iconSize() == expected
        assert window.model.icon_w == expected.width()
        assert not window.ws.dirty


def test_rotating_one_thumbnail_preserves_other_portrait_card_sizes(window, tmp_path, qapp):
    _enter_arrange(window, tmp_path)
    qapp.processEvents()
    view = window.arrange_view
    before = [view.visualRect(window.model.index(i)).size() for i in range(3)]
    window.ws.select_index(3)
    window.rotate(90)
    window.refresh()
    qapp.processEvents()
    after = [view.visualRect(window.model.index(i)).size() for i in range(3)]
    assert after == before
    assert not view.uniformItemSizes()
    portrait = view.visualRect(window.model.index(0))
    landscape = view.visualRect(window.model.index(3))
    assert portrait.height() == landscape.height()
    assert portrait.width() < landscape.width()


def test_arrange_zoom_clamps_and_resets(window, tmp_path):
    _enter_arrange(window, tmp_path)
    for _ in range(30):
        window.arrange_zoom_in()
    assert window._arrange_zoom == ARRANGE_ZOOM_MAX
    for _ in range(60):
        window.arrange_zoom_out()
    assert window._arrange_zoom == ARRANGE_ZOOM_MIN
    window.arrange_zoom_fit()
    assert window._arrange_zoom == 1.0
    assert window.arrange_zoom_label.text() == "100%"
    assert window.model.icon_w == THUMB_W


def test_arrange_wheel_zoom_uses_the_same_steps(window, tmp_path):
    _enter_arrange(window, tmp_path)
    window._on_arrange_zoom_steps(1)
    zoomed = window._arrange_zoom
    assert zoomed > 1.0
    window._on_arrange_zoom_steps(-1)
    assert window._arrange_zoom == 1.0


def test_zoom_shortcuts_follow_the_visible_view(window, tmp_path):
    _enter_arrange(window, tmp_path)
    reading_zoom = window._zoom
    window.zoom_in()
    assert window._arrange_zoom > 1.0
    assert window._zoom == reading_zoom

    window.stack.setCurrentIndex(0)
    before = window._zoom
    window.zoom_out()
    assert window._zoom < before
    assert window._arrange_zoom > 1.0


def test_switching_views_renders_at_that_view_size(window, tmp_path):
    _enter_arrange(window, tmp_path)
    window.arrange_zoom_in()
    zoomed = window._arrange_width()
    assert window.model.icon_w == zoomed

    window.stack.setCurrentIndex(0)
    assert window.model.icon_w == window.left_view.iconSize().width()


def test_wheel_zoom_steps_accumulate_small_deltas():
    acc, steps = wheel_zoom_steps(0, 40)
    assert (acc, steps) == (40, 0)
    acc, steps = wheel_zoom_steps(acc, 40)
    assert (acc, steps) == (80, 0)
    acc, steps = wheel_zoom_steps(acc, 40)
    assert (acc, steps) == (0, 1)
    acc, steps = wheel_zoom_steps(0, -240)
    assert (acc, steps) == (0, -2)


def _settled_thumb(window, qapp, row=0):
    """Drain the serial render queue and its GUI completion deliveries."""
    window.refresh()
    window.act_pages.setChecked(True)
    qapp.processEvents()
    window.left_view.scrollTo(window.model.index(row))
    role = Qt.ItemDataRole.DecorationRole
    for _ in range(400):
        window.model.data(window.model.index(row), role)
        QTest.qWait(5)
        qapp.processEvents()
        if not window.rendering.active and not window.rendering.pending and not window.model.inflight:
            break
    else:
        pytest.fail('Thumbnail rendering did not settle')
    return window.model.data(window.model.index(row), role)


def test_thumbnails_render_at_device_pixel_ratio(window, tmp_path, qapp, monkeypatch):
    """高分屏上按物理像素出图，但位图的逻辑尺寸仍要落在条目框里。"""
    src = tmp_path / "dpr.pdf"
    _make_pdf(src, 3, "D")
    assert window._load_one(str(src))
    window.model.set_icon_width(200)

    ratio = [1.0]
    monkeypatch.setattr(window, 'devicePixelRatioF', lambda: ratio[0])
    window.model.set_device_pixel_ratio(1.0)
    plain = _settled_thumb(window, qapp)
    ratio[0] = 2.0
    window.model.set_device_pixel_ratio(2.0)
    crisp = _settled_thumb(window, qapp)
    box = window.model._thumb_box(window.ws.pages[0])

    assert crisp.devicePixelRatio() == 2.0, (
        window.model.dpr, len(window.model.thumbs), len(window.model.shown),
        window.left_view.isVisible(), window.left_view.visualRect(window.model.index(0)),
    )
    assert crisp.width() > plain.width(), "dpr=2 必须渲染更大的位图"
    assert crisp.deviceIndependentSize().width() <= box.width() + 0.5
    assert crisp.deviceIndependentSize().height() <= box.height() + 0.5


def test_thumb_ratio_follows_page_shape():
    assert thumb_ratio(595, 842) == pytest.approx(842 / 595)
    assert thumb_ratio(842, 595) == pytest.approx(595 / 842)
    assert thumb_ratio(100, 1000) == THUMB_RATIO_MAX, "超长页不能把卡片拉成一根线"
    assert thumb_ratio(1000, 100) == THUMB_RATIO_MIN, "超宽页不能把卡片压扁到看不见"
    assert thumb_ratio(0, 0) == THUMB_RATIO_DEFAULT


def test_landscape_page_thumbnail_is_wide_and_short(window, tmp_path, qapp):
    """横页的框按横的来：宽 200 的框，高应当按 300/400 出 150，而不是 1.35 倍的 270。"""
    src = tmp_path / "wide.pdf"
    _make_pdf(src, 1, "W", w=400, h=300)
    assert window._load_one(str(src))
    window.model.set_icon_width(200)
    page = window.ws.pages[0]

    assert window.model._thumb_box(page) == QSize(200, 150)
    hint = window.model.data(window.model.index(0), Qt.ItemDataRole.SizeHintRole)
    assert hint.height() == 150 + THUMB_ITEM_H_PAD

    pix = _settled_thumb(window, qapp)
    visible_box = window.model._thumb_box(page)
    assert pix.deviceIndependentSize().width() == pytest.approx(visible_box.width(), abs=0.5)
    assert pix.deviceIndependentSize().height() == pytest.approx(visible_box.height(), abs=0.5)

    # 转过 90° 的横页就成了竖页，框也得跟着翻过来。
    window.ws.select_index(0)
    window.ws.rotate(90)
    window.refresh()
    window.model.set_icon_width(200)
    assert window.model._thumb_box(window.ws.pages[0]) == QSize(200, 267)


def test_sidebar_cards_follow_each_page_orientation(window, tmp_path, qapp):
    """侧栏里一横一竖两页，条目框高度必须各按自己的比例，不能都被竖版框套住。"""
    src = tmp_path / "mixed.pdf"
    _make_shaped_pdf(src, [(300, 400), (400, 300)])
    assert window._load_one(str(src))
    window.resize(1100, 720)
    window.show()
    qapp.processEvents()
    window._fit_thumbs()

    portrait = window.model.data(window.model.index(0), Qt.ItemDataRole.SizeHintRole)
    landscape = window.model.data(window.model.index(1), Qt.ItemDataRole.SizeHintRole)
    assert landscape.width() == portrait.width()
    assert portrait.height() > landscape.height() * 1.5

    # 视图真的按逐条目的尺寸排：横页那一格比竖页矮，两格都占满侧栏宽度。
    left = window.left_view
    portrait_rect = left.visualRect(window.model.index(0, 0))
    landscape_rect = left.visualRect(window.model.index(1, 0))
    assert portrait_rect.isValid() and landscape_rect.isValid()
    assert landscape_rect.height() < portrait_rect.height()
    assert landscape_rect.width() == portrait_rect.width()
    assert landscape_rect.y() > portrait_rect.y()


def test_extreme_page_shape_still_leaves_room_for_the_label(window, tmp_path, qapp):
    src = tmp_path / "banner.pdf"
    _make_pdf(src, 1, "B", w=2000, h=100)
    assert window._load_one(str(src))
    window.model.set_icon_width(64)
    page = window.ws.pages[0]

    assert window.model._thumb_box(page).height() == THUMB_MIN_H
    assert window.model.item_height(page) - THUMB_ITEM_H_PAD >= THUMB_MIN_H


def test_drop_row_matches_the_slot_under_the_pointer(window, tmp_path, qapp):
    """拖拽时高亮的那一格，必须就是松手后页面落到的那一格。"""
    _enter_arrange(window, tmp_path)
    qapp.processEvents()
    view = window.arrange_view
    count = window.model.rowCount()
    assert count > 1

    seen = 0
    for row in range(count):
        rect = view.visualRect(window.model.index(row, 0))
        if rect.isEmpty():
            continue
        view._preview_drop(rect.center())
        assert view._drop_row == row
        seen += 1
    assert seen == count, "网格里每一格都要能算回自己"

    blank = QPoint(view.viewport().width() - 2, view.viewport().height() - 2)
    view._preview_drop(blank)
    assert view._drop_row == count - 1 and view._drop_after, "拖到空白处按落到末尾算"


def test_drag_events_track_and_clear_the_landing_slot(window, tmp_path, qapp):
    _enter_arrange(window, tmp_path)
    qapp.processEvents()
    view = window.arrange_view

    mime = QMimeData()
    mime.setData(MIME, b"2")
    rect = view.visualRect(window.model.index(3, 0))
    event = QDragMoveEvent(
        rect.center(),
        Qt.DropAction.MoveAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    view.dragMoveEvent(event)
    assert event.isAccepted()
    assert view._drop_row == 3

    view.dragLeaveEvent(QDragLeaveEvent())
    assert view._drop_row is None


def test_drag_highlight_paints_the_landing_slot(window, tmp_path, qapp):
    from app.themes import ui_color

    _enter_arrange(window, tmp_path)
    qapp.processEvents()
    view = window.arrange_view
    assert view._drop_row is None

    def shot() -> QPixmap:
        canvas = QPixmap(view.viewport().size())
        canvas.fill(QColor("#FFFFFF"))
        painter = QPainter(canvas)
        view.render(painter)
        painter.end()
        return canvas

    plain = shot().toImage()
    view._set_drop_row(1)
    assert view._drop_row == 1
    marked = shot().toImage()

    def accent(image) -> int:
        target = QColor(ui_color("#0D9488"))
        hits = 0
        for y in range(image.height()):
            for x in range(image.width()):
                c = image.pixelColor(x, y)
                if abs(c.red() - target.red()) < 30 and abs(c.green() - target.green()) < 30 and abs(c.blue() - target.blue()) < 30:
                    hits += 1
        return hits

    assert accent(marked) > accent(plain), "落点高亮没有被画出来"

    view._set_drop_row(None)
    assert view._drop_row is None


@pytest.mark.parametrize("arrange", [False, True])
@pytest.mark.parametrize("sources, target, modifiers, after", [
    ([0], 2, Qt.KeyboardModifier.NoModifier, True),
    ([3], 1, Qt.KeyboardModifier.NoModifier, False),
    ([0, 2], 3, Qt.KeyboardModifier.NoModifier, True),
    ([0], 2, Qt.KeyboardModifier.ControlModifier, False),
    ([0], None, Qt.KeyboardModifier.NoModifier, True),
])
def test_drag_marker_matches_insertion_side(window, tmp_path, qapp, arrange, sources, target, modifiers, after):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QDropEvent
    from app.themes import ui_color

    _enter_arrange(window, tmp_path)
    window.stack.setCurrentIndex(1 if arrange else 0)
    if not arrange:
        window.immersive.auto_action.setChecked(False)
        window.act_pages.setChecked(True)
    window.ws.set_selection(set(sources), sources[-1])
    window._sync_selection()
    qapp.processEvents()
    view = window.arrange_view if arrange else window.left_view
    assert view.isVisible()
    row = window.model.rowCount() - 1 if target is None else target
    view.scrollTo(window.model.index(row))
    qapp.processEvents()
    rect = view.visualRect(window.model.index(row))
    point = rect.center() if target is not None else QPoint(view.viewport().width() - 2, view.viewport().height() - 2)
    if target is None:
        assert not view.indexAt(point).isValid()
    before = list(window.ws.pages)
    mime = window.model.mimeData([window.model.index(row) for row in sources])
    actions = Qt.DropAction.MoveAction | Qt.DropAction.CopyAction
    move = QDragMoveEvent(point, actions, mime, Qt.MouseButton.LeftButton, modifiers)
    view.dragMoveEvent(move)
    assert move.isAccepted()
    marked = view.viewport().grab().toImage()
    if arrange:
        half_gap = view.spacing() // 2
        marker = QPoint(rect.right() + 1 + half_gap if after else rect.left() - half_gap, rect.center().y())
        delegate = view.itemDelegate()
        label_y = rect.bottom() - delegate.footer_height - delegate.inset - delegate.label_height // 2
        assert view.indexAt(QPoint(rect.center().x(), label_y)).row() == row
        assert marked.pixelColor(marker.x(), label_y) != QColor(ui_color("#0D9488"))
        footer_y = rect.bottom() - delegate.footer_height // 2
        assert marked.pixelColor(marker.x(), footer_y) != QColor(ui_color("#0D9488"))
    else:
        marker = QPoint(rect.center().x(), rect.bottom() - 4 if after else rect.top() + 4)
    assert marked.pixelColor(marker) == QColor(ui_color("#0D9488")), "插入标记必须与松手后的前后位置一致"

    drop = QDropEvent(QPointF(point), actions, mime, Qt.MouseButton.LeftButton, modifiers)
    view.dropEvent(drop)
    assert drop.isAccepted()
    incoming = [window.ws.pages[index] for index in sorted(window.ws.selected)]
    anchor = window.ws.pages.index(before[row])
    if after:
        assert window.ws.pages[anchor + 1:anchor + 1 + len(sources)] == incoming
    else:
        assert window.ws.pages[anchor - len(sources):anchor] == incoming


@pytest.mark.parametrize("sources, modifiers, expected", [
    ([0], Qt.KeyboardModifier.NoModifier, [1, 0, 2, 3]),
    ([3], Qt.KeyboardModifier.NoModifier, [0, 1, 3, 2]),
    ([1, 3], Qt.KeyboardModifier.NoModifier, [0, 1, 3, 2]),
    ([0], Qt.KeyboardModifier.ControlModifier, [0, 1, 0, 2, 3]),
])
def test_drag_between_thumbnails_previews_and_uses_that_gap(window, tmp_path, qapp, sources, modifiers, expected):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QDropEvent

    _enter_arrange(window, tmp_path)
    qapp.processEvents()
    view = window.arrange_view
    left, right = (view.visualRect(window.model.index(i)) for i in (1, 2))
    point = QPoint((left.right() + right.left()) // 2, left.center().y())
    assert not view.indexAt(point).isValid()
    window.ws.set_selection(sources, sources[-1])
    window._sync_selection()
    mime = window.model.mimeData([window.model.index(row) for row in sources])
    actions = Qt.DropAction.MoveAction | Qt.DropAction.CopyAction
    move = QDragMoveEvent(point, actions, mime, Qt.MouseButton.LeftButton, modifiers)
    view.dragMoveEvent(move)
    assert move.isAccepted() and view._drop_row + int(view._drop_after) == 2
    drop = QDropEvent(QPointF(point), actions, mime, Qt.MouseButton.LeftButton, modifiers)
    view.dropEvent(drop)
    assert drop.isAccepted()
    assert [page.source_page for page in window.ws.pages] == expected


def test_drag_highlight_tracks_card_immediately_without_relayout(window, tmp_path, qapp):
    from PyQt6.QtTest import QTest
    from PyQt6.QtCore import QAbstractAnimation, QRectF
    _enter_arrange(window, tmp_path)
    qapp.processEvents()
    view = window.arrange_view
    resets = []
    window.model.modelReset.connect(lambda: resets.append('reset'))
    window.model.layoutChanged.connect(lambda: resets.append('layout'))
    delegate = view.itemDelegate()
    pad = delegate.inset
    for row in (0, 2, 1):
        view._set_drop_row(row)
        slot = view.visualRect(window.model.index(row))
        card = QRectF(slot.adjusted(pad, pad, -pad, -pad - delegate.label_height - delegate.footer_height))
        assert view._highlight_rect == card
    assert resets == []
    view._set_drop_row(None)
    assert view._highlight_rect.isEmpty()
    view._show_landing(1)
    assert view._highlight_rect == card
    QTest.qWait(280)
    assert view._highlight_rect.isEmpty()
    assert view._drop_fade.state() == QAbstractAnimation.State.Stopped


def test_animated_drop_moves_page_and_supports_undo(window, tmp_path, qapp):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QDropEvent
    _enter_arrange(window, tmp_path)
    qapp.processEvents()
    view = window.arrange_view
    before = list(window.ws.pages)
    mime = window.model.mimeData([window.model.index(0)])
    event = QDropEvent(QPointF(view.visualRect(window.model.index(2)).center()),
                       Qt.DropAction.MoveAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    view.dropEvent(event)
    assert event.isAccepted()
    assert window.ws.pages == [before[1], before[2], before[0], before[3]]
    assert window.ws.preview_index() == 2
    window.undo_action.trigger()
    qapp.processEvents()
    assert window.ws.pages == before


@pytest.mark.parametrize("arrange", [False, True])
@pytest.mark.parametrize("rows, order", [
    ([0], [1, 2, 3, 0]),
    ([0, 1], [2, 3, 0, 1]),
    ([0, 2], [1, 3, 0, 2]),
])
def test_page_drag_moves_whole_selection(window, tmp_path, qapp, monkeypatch, arrange, rows, order):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QDrag, QDropEvent
    import app.ui as ui

    _enter_arrange(window, tmp_path)
    window.stack.setCurrentIndex(1 if arrange else 0)
    qapp.processEvents()
    view = window.arrange_view if arrange else window.left_view
    assert view.dragEnabled() and view.acceptDrops()
    window.ws.set_selection(set(rows), rows[-1])
    window._sync_selection()
    before = list(window.ws.pages)
    payloads = []

    class CaptureDrag(QDrag):
        def exec(self, *_args):
            payloads.append(bytes(self.mimeData().data(MIME)))
            return Qt.DropAction.IgnoreAction

    monkeypatch.setattr(ui, "QDrag", CaptureDrag)
    view.startDrag(Qt.DropAction.MoveAction)
    assert payloads == [",".join(map(str, rows)).encode("utf-8")]
    mime = QMimeData()
    mime.setData(MIME, payloads[0])
    target = window.model.index(3)
    view.scrollTo(target)
    qapp.processEvents()
    event = QDropEvent(QPointF(view.visualRect(target).center()),
                      Qt.DropAction.MoveAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    view.dropEvent(event)
    qapp.processEvents()
    assert event.isAccepted()
    assert window.ws.pages == [before[row] for row in order]
    expected_selection = {order.index(row) for row in rows}
    assert window.ws.selected == expected_selection
    assert window.ws.pages[window.ws.preview_index()] is before[rows[-1]]
    for page_view in (window.left_view, window.arrange_view):
        assert {index.row() for index in page_view.selectedIndexes()} == expected_selection
    window.undo_action.trigger()
    qapp.processEvents()
    assert window.ws.pages == before


def test_arrange_extended_selection_writes_workspace(window, tmp_path, qapp):
    _enter_arrange(window, tmp_path)
    view = window.arrange_view
    assert view.selectionMode() == QListView.SelectionMode.ExtendedSelection
    sm = view.selectionModel()
    sm.select(
        window.model.index(0),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Current,
    )
    sm.select(window.model.index(2), QItemSelectionModel.SelectionFlag.Select)
    sm.setCurrentIndex(window.model.index(2), QItemSelectionModel.SelectionFlag.Current)
    qapp.processEvents()
    assert window.ws.selected == {0, 2}
    assert window.ws.selected_index == 2
    assert window.ws.target_indices() == [0, 2]
    assert "已选 2 页" in window.arrange_sel.text()
    assert "已选 2 页" in window.statusBar().currentMessage()
    left = {
        idx.row()
        for idx in window.left_view.selectionModel().selectedIndexes()
        if idx.isValid()
    }
    assert left == {0, 2}


def test_arrange_selected_thumbs_are_visibly_stronger(window, tmp_path, qapp):
    from app.themes import current_theme
    _enter_arrange(window, tmp_path)
    window.ws.set_selection({0, 2}, current=0)
    window._sync_selection()
    qapp.processEvents()
    view = window.arrange_view
    canvas = QPixmap(view.viewport().size())
    canvas.fill(QColor("#FFFFFF"))
    painter = QPainter(canvas)
    view.render(painter)
    painter.end()
    image = canvas.toImage()

    accent = QColor(current_theme().colors['accent'])
    def teal_hits(rect) -> int:
        hits = 0
        for y in range(max(0, rect.y()), min(image.height(), rect.y() + rect.height())):
            for x in range(max(0, rect.x()), min(image.width(), rect.x() + rect.width())):
                c = image.pixelColor(x, y)
                if abs(c.red() - accent.red()) < 25 and abs(c.green() - accent.green()) < 25 and abs(c.blue() - accent.blue()) < 25:
                    hits += 1
        return hits

    selected = teal_hits(view.visualRect(window.model.index(0)))
    idle = teal_hits(view.visualRect(window.model.index(1)))
    assert selected > idle * 3 + 20, f"选中态不够明显：选中 {selected} 未选 {idle}"


def test_select_all_notifies_and_paints_without_extra_input(window, tmp_path, qapp):
    from PyQt6.QtTest import QSignalSpy
    from PyQt6.QtWidgets import QStyle
    from app.ui import PageThumbDelegate

    _enter_arrange(window, tmp_path)
    view = window.arrange_view
    painted = {}

    class ObservedDelegate(PageThumbDelegate):
        def paint(self, painter, option, index):
            super().paint(painter, option, index)
            painted[index.row()] = bool(option.state & QStyle.StateFlag.State_Selected)

    view.setItemDelegate(ObservedDelegate(view))
    window.activateWindow()
    view.setFocus()
    QTest.qWait(100)
    painted.clear()
    notifications = [QSignalSpy(v.selectionModel().selectionChanged)
                     for v in (window.left_view, view)]
    QTest.keyClick(view, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyRelease(view, Qt.Key.Key_Control)

    assert window.ws.target_indices() == [0, 1, 2, 3]
    assert all(len(spy) > 0 for spy in notifications), "两个视图都需要收到选择变化通知"
    assert window.arrange_sel.text() == "已选全部 4 页"
    assert "已选 4 页" in window.statusBar().currentMessage()
    QTest.qWait(50)
    assert all(painted.get(row) for row in (1, 2, 3)), "无额外点击或强制重绘时也应显示选中"


@pytest.mark.parametrize("count", [10, 1000])
@pytest.mark.parametrize("loaded", [False, True], ids=["loading", "loaded"])
def test_select_all_feedback_while_thumbnails_load(window, tmp_path, qapp, monkeypatch, count, loaded):
    import threading
    from time import perf_counter
    from PyQt6.QtWidgets import QStyle
    from app.ui import PageThumbDelegate

    source = tmp_path / "generated.pdf"
    _make_pdf(source, count, "P")
    release = threading.Event()
    entered = threading.Event()
    render = window.store.render_preview

    def wait_for_release(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("Test did not release thumbnail rendering")
        return render(*args, **kwargs)

    if not loaded:
        monkeypatch.setattr(window.store, "render_preview", wait_for_release)
    try:
        assert window._load_one(str(source))
        window.resize(1100, 720)
        window.stack.setCurrentIndex(1)
        view = window.arrange_view
        painted = {}

        class ObservedDelegate(PageThumbDelegate):
            def paint(self, painter, option, index):
                super().paint(painter, option, index)
                painted[index.row()] = (bool(option.state & QStyle.StateFlag.State_Selected), perf_counter())

        view.setItemDelegate(ObservedDelegate(view))
        window.activateWindow()
        view.setFocus()
        QTest.qWait(100)
        if loaded:
            deadline = perf_counter() + 5
            while window.model.inflight and perf_counter() < deadline:
                QTest.qWait(10)
            assert window.model.thumbs and not window.model.inflight
        else:
            assert entered.is_set() and not window.model.thumbs
        visible = {row for row in range(min(count, 40))
                   if view.visualRect(window.model.index(row)).intersects(view.viewport().rect())}
        painted.clear()
        started = perf_counter()
        QTest.keyClick(view, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        QTest.keyRelease(view, Qt.Key.Key_Control)
        handled_ms = (perf_counter() - started) * 1000
        assert len(window.ws.target_indices()) == count
        assert window.arrange_sel.text() == f"已选全部 {count} 页"
        assert f"已选 {count} 页" in window.statusBar().currentMessage()
        assert not window.delete_action.isEnabled()
        assert not window.ws.dirty
        deadline = perf_counter() + 2
        while not visible.issubset(painted) and perf_counter() < deadline:
            QTest.qWait(5)
        assert visible and visible.issubset(painted)
        assert all(painted[row][0] for row in visible)
        paint_ms = (min(painted[row][1] for row in visible) - started) * 1000
        print(f"selection pages={count} loaded={loaded} handler_ms={handled_ms:.2f} first_paint_ms={paint_ms:.2f}")
    finally:
        window.rendering.close()
        release.set()
        QThreadPool.globalInstance().waitForDone(5000)
        qapp.processEvents()


@pytest.mark.parametrize("entry", ["menu", "button"])
def test_select_all_entries_and_selection_recovery(window, tmp_path, qapp, entry):
    from PyQt6.QtGui import QAction
    from PyQt6.QtWidgets import QPushButton

    _enter_arrange(window, tmp_path)
    window.activateWindow()
    qapp.processEvents()
    if entry == "menu":
        select = next(action.trigger for action in window.findChildren(QAction)
                      if action.text() == "全选")
    else:
        select = next(button.click for button in window.findChildren(QPushButton)
                      if button.text() == "全选" and button.isVisible())
    window.ws.set_selection({1, 3}, current=3)
    window._sync_selection()
    select()
    assert window.ws.target_indices() == [0, 1, 2, 3]
    assert window.ws.preview_index() == 3
    window.arrange_view.selectionModel().clearSelection()
    assert window.ws.target_indices() == []
    select()
    select()
    for view in (window.left_view, window.arrange_view):
        assert {index.row() for index in view.selectedIndexes()} == {0, 1, 2, 3}
    window.stack.setCurrentIndex(0)
    number_text = window.page_number.lineEdit().text()
    window.page_number.setFocus()
    QTest.keyClick(window.page_number, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyRelease(window.page_number, Qt.Key.Key_Control)
    assert window.page_number.lineEdit().selectedText() == number_text
    assert window.ws.target_indices() == [0, 1, 2, 3]
    window.ws.set_selection({0, 2}, current=2)
    window._syncing = True
    window._sync_selection(reading_only=True)
    assert window._syncing
    window._syncing = False
    assert {index.row() for index in window.left_view.selectedIndexes()} == {0, 2}
    assert len(window.arrange_view.selectedIndexes()) == 4
    window._sync_selection()
    assert {index.row() for index in window.arrange_view.selectedIndexes()} == {0, 2}
    assert window.ws.preview_index() == 2


def test_selection_sync_preserves_ctrl_and_shift_clicks(window, tmp_path, qapp):
    _enter_arrange(window, tmp_path)
    window.activateWindow()
    qapp.processEvents()
    view = window.arrange_view
    for row, modifiers in ((1, Qt.KeyboardModifier.NoModifier), (3, Qt.KeyboardModifier.ControlModifier)):
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, modifiers,
                         view.visualRect(window.model.index(row)).center())
    QTest.keyRelease(view, Qt.Key.Key_Control)
    assert window.ws.target_indices() == [1, 3]
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier,
                     view.visualRect(window.model.index(0)).center())
    QTest.keyRelease(view, Qt.Key.Key_Shift)
    assert window.ws.target_indices() == [0, 1, 2, 3]
    assert {index.row() for index in window.left_view.selectedIndexes()} == {0, 1, 2, 3}


def test_select_all_empty_workspace_keeps_selection_empty(window):
    window.select_all_pages()
    assert not window.ws.target_indices()
    assert not window.left_view.selectedIndexes()
    assert not window.arrange_view.selectedIndexes()
    assert not window.delete_action.isEnabled()
    assert not window._syncing


def test_open_failure_keeps_workspace(window, tmp_path, monkeypatch):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 2, "C")
    assert window._load_one(str(src))
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not-a-pdf")
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    window._ingest([str(bad)], replace=True)
    assert len(window.ws.pages) == 2
    assert window.ws.path.endswith("合同.pdf")


def test_cancel_password_keeps_workspace(window, tmp_path, monkeypatch):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 2, "C")
    assert window._load_one(str(src))
    enc = tmp_path / "enc.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(enc, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="pw", owner_pw="owner")
    doc.close()
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("", False))
    window._ingest([str(enc)], replace=True)
    assert len(window.ws.pages) == 2
    assert window.ws.path.endswith("合同.pdf")


def test_append_failure_keeps_pages(window, tmp_path, monkeypatch):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 2, "C")
    assert window._load_one(str(src))
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not-a-pdf")
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    window._ingest([str(bad)], replace=False)
    assert len(window.ws.pages) == 2


def test_merge_save_rejects_source_path(window, tmp_path, monkeypatch):
    a = tmp_path / "A.pdf"
    b = tmp_path / "B.pdf"
    _make_pdf(a, 1, "A")
    _make_pdf(b, 1, "B")
    a_bytes = a.read_bytes()
    assert window._load_one(str(a))
    assert window._load_one(str(b))
    assert window.ws.path == str(a)
    assert window.ws.blocks_save_to(str(b))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(a), "PDF (*.pdf)"))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    assert window.save() is False
    assert a.read_bytes() == a_bytes


def test_current_changed_syncs_selection(window, tmp_path):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 3, "C")
    assert window._load_one(str(src))
    window.ws.select_index(0)
    window._on_current_changed(window.model.index(2), window.model.index(0))
    assert window.ws.selected_index == 2
    assert window.ws.target_indices() == [2]
    window.ws.select_index(0)
    window._syncing = False
    window.left_view.selectionModel().setCurrentIndex(
        window.model.index(1),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Current,
    )
    assert window.ws.selected_index == 1


def test_encrypted_save_preserves_protection(window, tmp_path, monkeypatch):
    window._window_settings.setValue('saving/default_mode', 'overwrite')
    window._window_settings.setValue('saving/skip_overwrite_confirmation', True)
    path = tmp_path / "enc.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((40, 80), "secret")
    doc.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="pw", owner_pw="owner")
    doc.close()
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("pw", True))
    assert window._load_one(str(path))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Cancel)
    assert window.save() is True
    with pymupdf.open(path) as saved:
        assert saved.needs_pass
        assert saved.authenticate("wrong") == 0
        assert saved.authenticate("pw") == 2
        assert saved[0].get_text().strip() == "secret"
        assert saved.authenticate("owner") == 4


def test_sidebar_thumb_width_fills_bar():
    # 缩略图宽度 = 控件宽度 - 竖向滚动条 - 条目横向占位（含左右间距）。
    assert sidebar_thumb_width(220, 17) == 220 - 17 - THUMB_PAD
    assert sidebar_thumb_width(20, 17) == THUMB_MIN_W
    # 条目占位必须把间距算进去，否则条目比 viewport 宽，会多出一条横向滚动条。
    assert THUMB_PAD == THUMB_ITEM_W_PAD + 2 * THUMB_LIST_SPACING


def test_sidebar_does_not_oscillate_with_its_scrollbars(window, tmp_path, qapp):
    """滚动条一出现 viewport 就变窄；缩略图宽度不能跟着 viewport 走，否则两边互相追，
    每次计时器一到就把卡片重新缩放一遍，看起来就是一直抖。"""
    src = tmp_path / "mixed.pdf"
    _make_shaped_pdf(src, [(802, 555)] * 6)
    assert window._load_one(str(src))
    window.immersive.auto_action.setChecked(False)
    window.act_pages.setChecked(True)
    window.refresh()
    window.resize(1200, 1000)
    window.show()
    qapp.processEvents()
    window._fit_thumbs()
    qapp.processEvents()

    view = window.left_view
    seen = set()
    for _ in range(6):
        window._fit_thumbs()
        qapp.processEvents()
        seen.add(
            (
                window.model.icon_w,
                view.viewport().width(),
                view.horizontalScrollBar().isVisible(),
                view.verticalScrollBar().isVisible(),
            )
        )
    assert len(seen) == 1, f"侧栏在几种尺寸之间来回跳：{sorted(seen)}"

    # 竖向滚动条常驻，viewport 宽度不随内容变，侧栏的卡片尺寸才钉得住。
    assert view.verticalScrollBar().isVisible()
    # 条目要放得进 viewport，横向滚动条不该在缩略图栏里出现。
    assert not view.horizontalScrollBar().isVisible()
    item = view.visualRect(window.model.index(0, 0))
    assert item.x() + item.width() <= view.viewport().width()


def test_thumb_size_hint_follows_icon_w(window, tmp_path):
    src = tmp_path / "合同.pdf"
    _make_pdf(src, 1, "C")
    assert window._load_one(str(src))
    window.model.set_icon_width(160)
    hint = window.model.data(window.model.index(0), Qt.ItemDataRole.SizeHintRole)
    assert hint.width() >= 160


def test_icon_toolbar_has_names_and_tooltips(window):
    window._ensure_arrange()
    window._ensure_tools()
    required = {
        "缩小",
        "放大",
        "适合宽度",
        "适合窗口",
        "上一页",
        "下一页",
    }
    named = [btn for btn in window.findChildren(QToolButton)
             if btn.accessibleName() and btn.toolButtonStyle()==Qt.ToolButtonStyle.ToolButtonIconOnly]
    names = {btn.accessibleName() for btn in named}
    assert required <= names
    assert window.customize_toolbar_action in window.view_menu.actions()
    for btn in named:
        # Qt creates hidden, untranslated scroll arrows even when the sidebar disables scrolling.
        parent = btn.parentWidget()
        if isinstance(parent, QTabBar) and not parent.usesScrollButtons() and btn.isHidden():
            assert btn.objectName() in ('ScrollLeftButton', 'ScrollRightButton')
            continue
        assert btn.toolTip() or btn.text(),(btn.text(),btn.accessibleName(),btn.objectName())
        if btn.accessibleName() in required:
            assert btn.icon() and not btn.icon().isNull()
    from PyQt6.QtWidgets import QPushButton
    labels = {btn.text() for btn in window.findChildren(QPushButton)} | names
    assert {"打开 PDF / OFD / 图片", "保存", "另存为", "阅读", "整理页面", "左转所选页", "右转所选页", "删除所选页", "全选"} <= labels
    assert window.append_action.text() == "合并文件"


def test_toolbar_icon_not_clipped_to_top_left(qapp):
    from app.icons import _pixmap

    pm = _pixmap("zoom-in", "#0F766E", 24)
    img = pm.toImage()
    w, h = img.width(), img.height()
    hits = 0
    for y in range(h // 2, h):
        for x in range(w // 2, w):
            if img.pixelColor(x, y).alpha() > 20:
                hits += 1
    assert hits > 30, "放大镜手柄应画在右下角；若只剩左上角碎片说明 DPI 裁切又出现了"


def test_menu_selected_item_shows_highlight(window, qapp, tmp_path):
    source = tmp_path / 'menu.pdf'
    _make_pdf(source, 1, 'menu')
    assert window._load_one(str(source))
    menu = next(m for m in window.findChildren(QMenu) if m.menuAction().text() == "视图")
    menu = next(action.menu() for action in menu.actions() if action.text() == '阅读布局与适配')
    action = next(a for a in menu.actions() if a.text() == "放大")
    menu.popup(QPoint(80, 80))
    qapp.processEvents()
    # The hover fill is blended from the theme accent, independent of the
    # selected-page color. Compare this row before and after activation.
    menu.setActiveAction(None)
    row = menu.actionGeometry(action)
    plain = menu.grab(row).toImage()
    menu.setActiveAction(action)
    qapp.processEvents()
    assert menu.activeAction() is action
    img = menu.grab(row).toImage()
    menu.hide()
    hits = 0
    for y in range(img.height()):
        for x in range(img.width()):
            before, after = plain.pixelColor(x, y), img.pixelColor(x, y)
            if max(abs(a - b) for a, b in zip(before.getRgb(), after.getRgb())) >= 10:
                hits += 1
    assert hits > img.width() * img.height() // 2, "当前菜单项应有整行高亮"


def test_pages_and_tools_can_hide(window, qapp, tmp_path):
    assert not window.left_panel.isVisible()
    assert not window.tools_panel.isVisible()
    source = tmp_path / "panels.pdf"
    _make_pdf(source, 2, "P")
    window._ingest([str(source)], replace=True)
    window.immersive.auto_action.setChecked(False)
    window.act_pages.setChecked(False)
    assert window.left_panel.isHidden()
    assert window.tools_panel.isHidden()
    window.act_pages.setChecked(True)
    window.act_tools.setChecked(True)
    assert not window.left_panel.isHidden()
    assert not window.tools_panel.isHidden()
    window.act_pages.setChecked(False)
    qapp.processEvents()
    assert window.left_panel.isHidden()
    window.act_tools.setChecked(False)
    qapp.processEvents()
    assert window.tools_panel.isHidden()
    window.act_pages.setChecked(True)
    window.act_tools.setChecked(True)
    qapp.processEvents()
    assert not window.left_panel.isHidden()
    assert not window.tools_panel.isHidden()
    assert window.act_pages.shortcut().toString() == "F8"
    assert window.act_tools.shortcut().toString() == "F9"


def test_tools_panel_keeps_readable_labels(window):
    window.open_export_tool(0)
    # v1.2 uses 13px within the export sidebar, including its locally styled hints.
    for widget in (window.tool_selection, window.select_pages_button, window.split_options.each,
                   window.extract_range, window.tools_panel.findChild(QLabel, "hint")):
        widget.ensurePolished()
        assert widget.font().pixelSize() == 13, widget.objectName()
    texts = {w.text() for w in window.tools_panel.findChildren(QLabel) if w.objectName() == "caption"}
    assert "快捷工具" in texts
    assert [header.text() for header in window.export_tools.headers[:3]] == [
        "提取页面", "拆分文件", "PDF 转 Excel",
    ]


def test_custom_title_bar_matches_app_chrome(window, qapp):
    assert bool(window.windowFlags() & Qt.WindowType.FramelessWindowHint)
    assert window.menuWidget() is not None
    from app import APP_NAME, __version__
    title = f"合同.pdf — {APP_NAME} v{__version__}"
    assert window.windowTitle() == '未命名'
    window.setWindowTitle(title)
    assert window.title_label.toolTip() == title
    assert window.btn_min.accessibleName() == "最小化"
    assert window.btn_close.accessibleName() == "关闭"
    window.show()
    qapp.processEvents()
    bar = window.menuWidget().grab().toImage()
    hits = 0
    for y in range(bar.height()):
        for x in range(bar.width()):
            c = bar.pixelColor(x, y)
            if abs(c.red() - 243) < 20 and abs(c.green() - 246) < 20 and abs(c.blue() - 245) < 20:
                hits += 1
    assert hits > 200, "标题栏应跟窗口同色浅底，而不是系统深色标题"
