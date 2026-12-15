"""Cross-tool selection, keyboard access and recoverable operations on generated pages."""
import pytest
import pymupdf
from PyQt6.QtCore import Qt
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
    tasks = {b.task: b for b in window.findChildren(HomeTask)}
    assert set(tasks) == {'merge', 'split', 'images', 'print', 'compress', 'ocr', 'more'}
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
    assert 'F7' in tasks['more'].text() and 'F7' in tasks['more'].toolTip()
    tasks['more'].click()
    assert palette.isVisible()
    palette.reject()
    bindings['app.find_command'] = []
    assert not window.shortcut_manager.apply(bindings)
    assert tasks['more'].text() == tasks['more'].accessibleName()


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
    bar.recognize.click()
    assert calls == [{'query': 'invoice'}]
    bar.receive(bar.token, ([], 5, 5, 1, 0, True, False))
    assert bar.recognize.isHidden()
    bar.close_search()


def test_image_preview_tracks_order(window, tmp_path):
    from PyQt6.QtGui import QImage, QColor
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
            if not dialog.files.item(1).icon().isNull():
                break
        assert all(not dialog.files.item(i).icon().isNull() for i in (0, 1))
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


def test_settings_search_finds_storage_and_can_restore_all_sections(window):
    from app.settingsui import SettingsCenterDialog
    dialog = SettingsCenterDialog(window)
    try:
        dialog.search.setText('缓存')
        assert dialog.nav.currentItem().data(Qt.ItemDataRole.UserRole) == 'storage'
        dialog.search.clear()
        assert all(not dialog.nav.item(i).isHidden() for i in range(dialog.nav.count()))
    finally:
        dialog.reject()
        dialog.deleteLater()
