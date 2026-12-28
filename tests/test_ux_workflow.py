"""Cross-tool selection, keyboard access and recoverable operations on generated pages."""
from pathlib import Path

import pytest
import pymupdf
from PyQt6.QtCore import QEvent, QMimeData, QSettings, QThreadPool, QUrl, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog

from app import ocrui
from app.exportdialogs import ImageExportDialog, ImageImportDialog
from app.recentui import HomeTask
from app.savesettings import OverwriteDialog, SKIP_CONFIRMATION_KEY, MODE_KEY
from app.ui import MainWindow
from app.watermarkui import WatermarkDialog
from app.workspace import page_intervals


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp, tmp_path):
    host = MainWindow(resume_last=False)
    host.resize(1240, 800)
    host.show()
    host.activateWindow()
    qapp.processEvents()
    yield host
    for tab in host._tabs:
        tab.ws.reset()
    host.close()
    qapp.processEvents()


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'example.pdf'
    with pymupdf.open() as doc:
        for n in range(5):
            doc.new_page().insert_text((30, 50), f'Page {n+1}')
        doc.save(path)
    return path


@pytest.fixture
def arranged(window, source, qapp):
    assert window.open_files_in_tabs([str(source)])
    window.ws.set_selection([1, 3], 1)
    window.refresh()
    window.set_work_mode(1)
    qapp.processEvents()
    return window


def test_scope_follows_explicit_selection(arranged, source, monkeypatch, tmp_path):
    w = arranged
    runtime = tmp_path / 'component'
    runtime.mkdir()
    (runtime / 'manifest.json').write_text('{}')
    monkeypatch.setattr(ocrui, 'default_runtime_dir', lambda: runtime)
    ocr = ocrui.OCRDialog(source, 5, 1, w)
    images = ImageExportDialog(w.store, w.ws.pages, 1, [1, 3], w)
    marks = WatermarkDialog(w)
    try:
        assert images.indices() == marks.indices() == ocr.indices() == [1, 3]
        marks.tile.toggle()
        assert marks.apply_button.text() == '为 2 页添加水印'
        assert ocr.component_panel.isHidden()
        ocr.manage.click()
        assert not ocr.component_panel.isHidden()
        ocr.scope.setCurrentIndex(ocr.scope.findData('range'))
        ocr.range.setText('1-2，5')
        assert ocr.indices() == [0, 1, 4]
        w.open_export_tool(2)
        assert w.excel_options.indices(w.ws) == [1, 3]
    finally:
        for dlg in (images, ocr, marks):
            dlg.reject()
            dlg.deleteLater()


def test_cleanup_preview_stays_in_selected_pages_after_scrolling(arranged):
    from app.colorcleanupui import ColorCleanupDialog

    arranged.ws.last_preview_index = 4
    dialog = ColorCleanupDialog(arranged)
    try:
        assert dialog.scope.indices() == [1, 3]
        assert dialog.scope.mode.toolTip() == '2, 4'
        assert dialog.current == 1 and not dialog.previous.isEnabled()
        dialog.navigate(1)
        assert dialog.current == 3 and not dialog.next.isEnabled()
        dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('all'))
        assert dialog.scope.indices() == list(range(5))
        assert not dialog.scope.mode.toolTip()
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_selected_page_delete_and_restore(arranged, qapp):
    w = arranged
    assert page_intervals([0, 1, 2, 4]) == '1–3, 5'
    assert '2, 4' in w.arrange_sel.fullText()
    before = list(w.ws.pages)
    w.delete_pages()
    qapp.processEvents()
    assert w.ws.pages == [before[i] for i in (0, 2, 4)] and w.undo_delete.isVisible()
    assert w.save_state.isVisible() and w.statusBar().rect().contains(w.save_state.geometry())
    assert w.undo_delete.geometry().right() < w.save_state.geometry().left()
    w.undo_delete.click()
    qapp.processEvents()
    assert w.ws.pages == before and not w.undo_delete.isVisible()
    w.select_all_pages()
    assert not w.arrange_delete.isEnabled() and not w.delete_action.isEnabled()
    w.delete_pages()
    assert len(w.ws.pages) == 5


def test_change_overwrite_to_copy_does_not_record_skip(arranged, source, monkeypatch, tmp_path):
    w = arranged
    w._window_settings.setValue(MODE_KEY, 'overwrite')
    w.ws.rotate(90)
    original = source.read_bytes()
    output = tmp_path / 'copy.pdf'
    def switch(dlg):
        dlg.skip.setChecked(True)
        dlg._request_copy()
        return dlg.result()
    monkeypatch.setattr(OverwriteDialog, 'exec', switch)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kw: (str(output), ''))
    monkeypatch.setattr(w, '_open_output_folder', lambda *_: None)
    assert w.save()
    assert source.read_bytes() == original
    assert not w._window_settings.value(SKIP_CONFIRMATION_KEY, False, type=bool)
    with pymupdf.open(output) as doc:
        assert [page.rotation for page in doc] == [0, 90, 0, 90, 0]


def test_overwrite_hint_tracks_remaining_sources(window, source, tmp_path):
    second = tmp_path / 'second.pdf'
    second.write_bytes(source.read_bytes())
    window._window_settings.setValue(MODE_KEY, 'overwrite')
    window.ws.merge_pages(window.store.load(str(source)) + window.store.load(str(second)))
    window.refresh()
    assert window.save_state.fullText() == '请选择要覆盖的源文件'
    window.ws.set_selection(list(range(4, 10)), 4)
    window.delete_pages()
    window.refresh()
    assert window.save_state.fullText() == '覆盖源文件 · ' + source.name
    assert str(source) in window.save_state.toolTip()


def test_required_copy_rejects_reselecting_source(arranged, source, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    before = source.read_bytes()
    arranged.ws.rotate(90)
    arranged._window_settings.setValue(SKIP_CONFIRMATION_KEY, True)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kw: (str(source), ''))
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda _, title, text: warnings.append(title))
    assert not arranged.save(True, require_copy=True)
    assert warnings == ['不能覆盖原件'] and source.read_bytes() == before


def test_home_actions_and_keyboard_search(window, qapp, monkeypatch):
    buttons = window.findChildren(HomeTask)
    tasks = {b.task: b for b in buttons if b.task != 'saved_workflow'}
    assert any(b.isVisible() and getattr(b.item, 'featured', False)
               for b in buttons if b.task == 'saved_workflow')
    assert set(tasks) == {'merge', 'split', 'images', 'print', 'compress', 'ocr', 'more', 'named_split', 'workflow'}
    assert not window.workbench_bar.isVisible()
    calls = []
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *a: calls.append(a[1]) or ('', ''))
    QTest.keyClick(window, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
    qapp.processEvents()
    palette = window.command_search
    assert palette.isVisible()
    palette.query.setText('打印')
    assert palette.list.currentRow() == 0
    assert '批量打印' in palette.list.currentItem().text()
    palette.query.setText('压缩 PDF')
    QTest.keyClick(palette.query, Qt.Key.Key_Return)
    qapp.processEvents()
    assert calls == ['压缩 PDF'] and not palette.isVisible()

    bindings = window.shortcut_manager.values()
    bindings['app.find_command'] = ['F7']
    assert not window.shortcut_manager.apply(bindings)
    assert tasks['more'].key_label.isVisible() and tasks['more'].key_label.text() == 'F7'
    assert 'F7' in tasks['more'].toolTip()
    tasks['more'].click()
    assert palette.isVisible()
    palette.reject()
    bindings['app.find_command'] = []
    assert not window.shortcut_manager.apply(bindings)
    assert tasks['more'].key_label.isHidden()
    assert tasks['more'].text() == tasks['more'].accessibleName()


def test_naming_studio_opens_from_home_search_and_tools(window, source, monkeypatch, qapp):
    from app import namedsplitui
    calls = []
    monkeypatch.setattr(namedsplitui, 'open_studio', lambda host: calls.append(len(host.ws.pages)))
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *a: (str(source), 'PDF'))
    window.show_command_search()
    search = window.command_search
    search.query.setText('MTO')
    assert search.list.currentItem().data(Qt.ItemDataRole.UserRole) == 'scan.named_split'
    QTest.keyClick(search.query, Qt.Key.Key_Return)
    qapp.processEvents()
    assert window.ws.pages and calls == [len(window.ws.pages)]
    assert window._shortcut_actions['scan.named_split'] == window.named_split_action
    window.named_split_action.trigger()
    assert calls == [len(window.ws.pages)] * 2


def test_command_search_respects_conversion_direction(window):
    window.show_command_search()
    dialog = window.command_search
    role = Qt.ItemDataRole.UserRole
    for query, expected in (
        ('PDF转Word', 'convert.pdf_word'), ('PDF 转 Word', 'convert.pdf_word'),
        ('pdf　转  WORD', 'convert.pdf_word'), ('PDF Word', 'convert.pdf_word'),
        ('Word转PDF', 'convert.word_pdf'), ('Word 转 PDF', 'convert.word_pdf'),
        ('打印', 'file.batch_print'), ('扫描识别', 'scan.ocr'), ('Ctrl+O', 'file.open'),
    ):
        dialog.query.setText(query)
        assert dialog.list.currentItem().data(role) == expected, query
    dialog.query.setText('PDF 转 图片')
    assert dialog.list.item(0).data(role) == 'convert.pdf_images'
    assert dialog.list.currentItem() is None
    dialog.reject()


def test_empty_document_commands_and_ocr_permissions(window, source):
    from dataclasses import replace

    window.show_command_search()
    dialog = window.command_search
    for term, key in (('TXT', 'convert.pdf_text'), ('大纲', 'view.outline'), ('全选', 'edit.select_all')):
        dialog.query.setText(term)
        row = next(dialog.list.item(i) for i in range(dialog.list.count())
                   if dialog.list.item(i).data(Qt.ItemDataRole.UserRole) == key)
        assert not row.flags() & Qt.ItemFlag.ItemIsEnabled
        assert not window._shortcut_actions[key].isEnabled()
    dialog.reject()
    assert window.open_files_in_tabs([str(source)])
    window._finish_document_checks(window.ws.pages)
    assert window.outline_action.isEnabled() and window.select_all_action.isEnabled()
    bar = window.search_bar
    bar.open_search()
    bar.input.setText('invoice')
    bar.timer.stop()
    bar.receive(bar.token, ([], 5, 5, 0, 0, True, False))
    assert bar.recognize.isVisible()
    original = window.store._source(window.ws.pages[0].source_id)
    for permissions, text_enabled in ((pymupdf.PDF_PERM_ASSEMBLE | pymupdf.PDF_PERM_COPY, True),
                                      (pymupdf.PDF_PERM_MODIFY, False)):
        original.safety = replace(original.safety, owner_authenticated=False, permissions=permissions)
        window._sync_controls()
        assert window.text_export_action.isEnabled() == text_enabled
        assert not window.ocr_action.isEnabled() and bar.recognize.isHidden()
    original.safety = replace(original.safety, owner_authenticated=True)
    window._sync_controls()
    assert window.ocr_action.isEnabled() and bar.recognize.isVisible()


def test_home_merge_accepts_same_files_as_picker(window, source, tmp_path, monkeypatch):
    from PyQt6.QtGui import QDragEnterEvent, QDropEvent

    task = next(b for b in window.findChildren(HomeTask) if b.task == 'merge')
    paths = [source.as_posix(), (tmp_path / 'scan.OFD').as_posix(), (tmp_path / 'photo.png').as_posix()]
    calls = []
    monkeypatch.setattr(window, 'insert_dropped_files', lambda files, **kw: calls.append((files, kw)))
    monkeypatch.setattr(QFileDialog, 'getOpenFileNames', lambda *args: (paths, ''))
    task.click()
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(path) for path in paths])
    args = (Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    event = QDragEnterEvent(task.rect().center(), *args)
    task.dragEnterEvent(event)
    assert event.isAccepted()
    task.dropEvent(QDropEvent(task.rect().center().toPointF(), *args))
    QApplication.processEvents()
    assert calls == [(paths, {'signed_merge': False})] * 2
    mime.setUrls(mime.urls() + [QUrl.fromLocalFile(str(tmp_path / 'invalid.txt'))])
    event = QDragEnterEvent(task.rect().center(), *args)
    task.dragEnterEvent(event)
    assert not event.isAccepted()


def test_recent_resume_and_open_gestures(window, source, monkeypatch):
    window.reading_history.touch(str(source))
    recent = window.recent_files
    settings = window._window_settings
    other = QSettings(settings.fileName(), settings.format())
    other.setValue('reading/resumeLast', True)
    other.sync()
    toggles = []
    recent.resume.toggled.connect(toggles.append)
    monkeypatch.setattr(window, 'isActiveWindow', lambda: True)
    window.changeEvent(QEvent(QEvent.Type.ActivationChange))
    assert recent.resume.isChecked() and not toggles
    calls = []
    monkeypatch.setattr(window, 'open_recent_file', calls.append)
    view = recent.files
    view.setFocus()
    QApplication.processEvents()
    point = view.visualItemRect(view.item(0)).center()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert calls == [str(source)]
    QTest.keyClick(view, Qt.Key.Key_Return)
    assert calls == [str(source)] * 2


def test_pin_does_not_change_resume_order(window, source, tmp_path):
    h = window.reading_history
    h.touch(str(source))
    assert h.toggle_pin(str(source))
    for i in range(54):
        h.touch(str(tmp_path / f'{i}.pdf'))
    h.refresh()
    assert len(h.entries) == 50 and h.entries[0]['path'].endswith('53.pdf')
    assert h.find(str(source))['pinned']
    assert window.recent_files.files.item(0).data(Qt.ItemDataRole.UserRole) == str(source)
    assert h.toggle_pin(str(source))
    assert not h.find(str(source)).get('pinned')


def test_empty_search_offers_ocr_and_preserves_query(arranged, monkeypatch):
    w = arranged
    calls = []
    monkeypatch.setattr(ocrui, 'open_ocr', lambda host, **kw: calls.append(kw))
    bar = w.search_bar
    bar.open_search()
    bar.input.setText('invoice')
    bar.timer.stop()
    bar.receive(bar.token, ([], 5, 5, 0, 0, True, False))
    assert bar.recognize.isVisible()
    QApplication.processEvents()
    assert len({(b.y(), b.height()) for b in (bar.input, bar.recognize, bar.close_button)}) == 1
    bar.recognize.click()
    assert calls == [{'query': 'invoice'}]
    bar.receive(bar.token, ([], 5, 5, 1, 0, True, False))
    assert bar.recognize.isHidden()
    bar.close_search()


def test_image_preview_tracks_order(window, tmp_path, monkeypatch):
    from PyQt6.QtGui import QImage, QImageReader, QColor
    from app import exportdialogs, fileorderui

    reads = []
    class Reader(QImageReader):
        def read(self):
            reads.append(str(Path(self.fileName())))
            return super().read()

    monkeypatch.setattr(fileorderui, 'QImageReader', Reader)
    monkeypatch.setattr(exportdialogs, 'QImageReader', Reader)
    dialog = ImageImportDialog(window)
    try:
        images = []
        for color in ('blue', 'red'):
            image = QImage(40, 60, QImage.Format.Format_RGB32)
            image.fill(QColor(color))
            file = tmp_path / (color + '.png')
            assert image.save(str(file))
            images.append(str(file))
        dialog.add_paths(images)
        dialog.show()
        for _ in range(100):
            QTest.qWait(15)
            if not dialog.files.item(1).icon().isNull() and dialog.page_image.toolTip() == images[0]:
                break
        assert all(not dialog.files.item(i).icon().isNull() for i in (0, 1))
        assert sorted(reads) == sorted([*images, images[0]])
        dialog.files.view_button.click()
        QApplication.processEvents()
        assert len(reads) == 3
        assert [dialog.files.item(i).data(Qt.ItemDataRole.UserRole) for i in range(2)] == images
        dialog.files.setCurrentRow(1)
        dialog.move(-1)
        for _ in range(100):
            QTest.qWait(15)
            if dialog.page_image.toolTip() == images[1]:
                break
        assert dialog.paths() == images[::-1]
        assert dialog.page_image.toolTip() == images[1]
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_close_while_thumbnail_is_decoding(window, tmp_path, monkeypatch):
    from threading import Event
    from PyQt6.QtGui import QImage
    from app import fileorderui

    started, finish = Event(), Event()
    def wait_for_close(path, width, cancelled):
        started.set()
        finish.wait(5)
        return QImage()

    monkeypatch.setattr(fileorderui, '_read_image', wait_for_close)
    path = tmp_path / 'page.png'
    image = QImage(40, 50, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.blue)
    assert image.save(str(path))
    dialog = ImageImportDialog(window)
    dialog.add_paths([str(path)])
    view = dialog.files
    dialog.show()
    try:
        QApplication.processEvents()
        assert started.wait(3)
        dialog.reject()
        assert view.closed and view._rendering.is_set()
        dialog.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    finally:
        finish.set()
    assert QThreadPool.globalInstance().waitForDone(5000)
    QApplication.processEvents()
    assert not view.images


def test_settings_search_finds_storage_and_can_restore_all_sections(window):
    from app.settingsui import SettingsCenterDialog
    dialog = SettingsCenterDialog(window)
    try:
        dialog.show()
        dialog.activateWindow()
        dialog.search.setFocus()
        QApplication.processEvents()
        dialog.search.setText('no-such-setting')
        QTest.keyClick(dialog.search, Qt.Key.Key_Return)
        assert dialog.no_match.isVisible() and dialog.search.hasFocus()
        assert not dialog.details.isVisible()
        dialog.search.setText('缓存')
        assert dialog.details.isVisible() and not dialog.no_match.isVisible()
        assert dialog.nav.currentItem().data(Qt.ItemDataRole.UserRole) == 'storage'
        dialog.search.clear()
        assert all(not dialog.nav.item(i).isHidden() for i in range(dialog.nav.count()))
    finally:
        dialog.reject()
        dialog.deleteLater()
