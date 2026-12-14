"""Merge opened workspaces through the real writer and keep source tabs intact."""
from dataclasses import replace

import pymupdf
import pytest
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from app.mergeopenui import MergeOpenDialog
from app.output import OperationCancelled
from app.pdfio import PdfError
from app.ui import MainWindow
from app.themes import ui_color
from app.workspace import OutlineEntry


@pytest.fixture(scope='session')
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def opened(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: QMessageBox.StandardButton.Ok)
    paths = []
    for name, count in (('A', 2), ('B', 1), ('C', 1)):
        path = tmp_path / f'{name}.pdf'
        with pymupdf.open() as doc:
            for number in range(count):
                page = doc.new_page(width=240, height=320)
                page.insert_text((30, 60), f'{name}-{number + 1}')
            doc.set_toc([[1, f'{name} chapter', 1]])
            doc.save(path)
        paths.append(path)
    window = MainWindow()
    # Tab merging still defaults to a new file, regardless of the global save mode.
    window._window_settings.setValue('saving/default_mode', 'overwrite')
    window._window_settings.setValue('saving/skip_overwrite_confirmation', True)
    window.resize(1300, 850)
    window.show()
    assert window.open_files_in_tabs([str(path) for path in paths])
    qapp.processEvents()
    yield window, paths
    for tab in window._tabs:
        tab.ws.reset()
    window.close()
    window.deleteLater()
    qapp.processEvents()


def interact_with_dialog(monkeypatch, interaction):
    real_exec = MergeOpenDialog.exec
    def execute(dialog):
        errors = []
        def interact():
            try:
                interaction(dialog)
            except BaseException as exc:
                errors.append(f'{type(exc).__name__}: {exc}')
                dialog.reject()
        QTimer.singleShot(0, interact)
        result = real_exec(dialog)
        assert not errors, errors
        return result
    monkeypatch.setattr(MergeOpenDialog, 'exec', execute)


def test_merge_uses_selected_order_current_edits_and_current_bookmarks(opened, tmp_path, monkeypatch):
    window, paths = opened
    tabs = list(window._tabs)
    first = tabs[0].ws
    first.select_index(0)
    first.rotate(90)
    first.move_page(0, 1)
    first.set_outline((OutlineEntry(1, 'Edited A bookmark', first.pages[1].page_id),))
    before = [tab.ws._fingerprint() for tab in tabs]
    history = [tab.ws.undo_stack.count() for tab in tabs]
    originals = [path.read_bytes() for path in paths]
    output = tmp_path / 'merged.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args, **kwargs: (str(output), 'PDF'))
    monkeypatch.setattr(QFileDialog, 'getOpenFileNames', lambda *args, **kwargs: pytest.fail('Must use opened workspaces'))
    def choose(dialog):
        assert dialog.save_mode.currentData() == 'copy'
        assert dialog.selected_ids() == [tab.tab_id for tab in tabs]
        assert '未保存修改' in dialog.files.item(0).text()
        dialog.files.item(1).setCheckState(Qt.CheckState.Unchecked)
        dialog.files.setCurrentRow(2)
        dialog.move_up.click()
        dialog.move_up.click()
        assert dialog.selected_ids() == [tabs[2].tab_id, tabs[0].tab_id]
        dialog.start.click()
    interact_with_dialog(monkeypatch, choose)
    assert window.merge_open_files()
    with pymupdf.open(output) as doc:
        assert [page.get_text().strip() for page in doc] == ['C-1', 'A-2', 'A-1']
        assert doc[2].rotation == 90
        toc = doc.get_toc()
        assert [row[1] for row in toc] == ['C', 'C chapter', 'A', 'Edited A bookmark']
        assert toc[-1][2] == 3
    assert window._tabs[:3] == tabs
    assert len(window._tabs) == 4
    assert window.ws.path == str(output)
    assert [tab.ws._fingerprint() for tab in tabs] == before
    assert [tab.ws.undo_stack.count() for tab in tabs] == history
    assert [path.read_bytes() for path in paths] == originals
    assert first.dirty


def test_save_cancel_returns_to_selection_and_leaves_tabs_unchanged(opened, monkeypatch):
    window, paths = opened
    before = [tab.ws._fingerprint() for tab in window._tabs]
    active = window._active_tab_id
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args, **kwargs: ('', ''))
    def cancel(dialog):
        dialog.start.click()
        assert dialog.isVisible()
        assert dialog.output_path is None
        dialog.select_all_button.click()
        assert not dialog.start.isEnabled()
        assert '至少选择 2 份' in dialog.summary.text()
        dialog.reject()
    interact_with_dialog(monkeypatch, cancel)
    assert not window.merge_open_files()
    assert window._active_tab_id == active
    assert [tab.ws._fingerprint() for tab in window._tabs] == before
    assert not window._saving


@pytest.mark.parametrize('disk,reverse', [(False, False), (True, True)])
def test_interleave_alternates_actual_pages_and_keeps_remainder_and_bookmarks(opened, tmp_path, monkeypatch, disk, reverse):
    window, paths = opened
    second = tmp_path / 'backs.pdf'
    with pymupdf.open() as doc:
        for n in range(3):
            doc.new_page().insert_text((40, 60), f'back-{n + 1}')
        doc.set_toc([[1, 'back bookmark', 2]])
        doc.save(second)
    assert window.open_files_in_tabs([str(second)])
    output = tmp_path / 'alternating.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(output), 'PDF'))
    monkeypatch.setattr(QFileDialog, 'getOpenFileNames', lambda *a, **k: ([str(paths[0]), str(second)], 'PDF'))
    def choose(dialog):
        if not disk:
            dialog.page_order.setCurrentIndex(1)
            assert not dialog.start.isEnabled()
            for row in (1, 2):
                dialog.files.item(row).setCheckState(Qt.CheckState.Unchecked)
        assert dialog.page_order.currentData() and dialog.start.isEnabled()
        if reverse:
            dialog.files.setCurrentRow(1)
            dialog.move_up.click()
        preview = dialog.preview
        first = 'backs.pdf' if reverse else 'A.pdf'
        second = 'A.pdf' if reverse else 'backs.pdf'
        assert [preview.page_caption(row) for row in preview.rows] == [
            f'{first} · 第 1 页', f'{second} · 第 1 页', f'{first} · 第 2 页',
            f'{second} · 第 2 页', 'backs.pdf · 第 3 页']
        dialog.next_page.click()
        assert dialog.preview_page.value() == 2
        hint = dialog.order_hint.text()
        assert (hint.index('backs.pdf') < hint.index('A.pdf')) == reverse
        dialog.start.click()
    interact_with_dialog(monkeypatch, choose)
    merge = window.interleave_files if disk else window.merge_open_files
    assert merge()
    with pymupdf.open(output) as doc:
        sequence = [pg.get_text().strip() for pg in doc]
        assert sequence == (['back-1', 'A-1', 'back-2', 'A-2', 'back-3'] if reverse else
                            ['A-1', 'back-1', 'A-2', 'back-2', 'back-3'])
        assert dict((title, number) for _, title, number in doc.get_toc())['back bookmark'] == sequence.index('back-2') + 1


def test_cannot_overwrite_even_an_unselected_source(opened, monkeypatch):
    window, paths = opened
    original = paths[1].read_bytes()
    warnings = []
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args, **kwargs: (str(paths[1]), 'PDF'))
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: warnings.append(args[2]))
    def choose(dialog):
        dialog.files.item(1).setCheckState(Qt.CheckState.Unchecked)
        dialog.start.click()
        assert dialog.output_path is None
        assert dialog.isVisible()
        dialog.reject()
    interact_with_dialog(monkeypatch, choose)
    assert not window.merge_open_files()
    assert warnings and '不能覆盖' in warnings[0]
    assert paths[1].read_bytes() == original


def test_preview_replaces_rendered_page_after_file_order_changes(opened, monkeypatch):
    from PyQt6.QtCore import QElapsedTimer
    from PyQt6.QtTest import QTest
    window, paths = opened
    def inspect(dialog):
        view = dialog.preview
        def first_image():
            row = view.rows[0]
            key = view.image_key(row)
            timer = QElapsedTimer()
            timer.start()
            while key not in view.images and timer.elapsed() < 5000:
                QTest.qWait(10)
            assert key in view.images
            return view.images[key]
        assert first_image() == window.store.render_qimage(window._tabs[0].ws.pages[0], 650)
        dialog.files.setCurrentRow(1)
        dialog.move_up.click()
        assert first_image() == window.store.render_qimage(window._tabs[1].ws.pages[0], 650)
        dialog.page_order.setCurrentIndex(1)
        assert dialog.empty_preview.isVisible() and not dialog.start.isEnabled()
        dialog.files.item(2).setCheckState(Qt.CheckState.Unchecked)
        assert view.isVisible() and dialog.start.isEnabled()
        dialog.reject()
    interact_with_dialog(monkeypatch, inspect)
    assert not window.merge_open_files()


@pytest.mark.parametrize('error', [OperationCancelled('已取消'), PdfError('目标写入失败')])
@pytest.mark.parametrize('overwrite', [False, True])
def test_writer_cancel_or_failure_preserves_workspaces_and_has_no_output(opened, tmp_path, monkeypatch, error, overwrite):
    import app.pdfworker
    window, paths = opened
    before = [tab.ws._fingerprint() for tab in window._tabs]
    originals = [path.read_bytes() for path in paths]
    output = tmp_path / 'not-written.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args, **kwargs: (str(output), 'PDF'))
    def stop(*args, **kwargs):
        raise error
    monkeypatch.setattr(app.pdfworker, 'write_pdf', stop)
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: warnings.append(args[2]))
    def choose(dialog):
        if overwrite:
            dialog.save_mode.setCurrentIndex(1)
            dialog.target.setCurrentIndex(dialog.target.findData(window._tabs[1].tab_id))
        dialog.start.click()
    interact_with_dialog(monkeypatch, choose)
    assert not window.merge_open_files()
    assert [tab.ws._fingerprint() for tab in window._tabs] == before
    assert [path.read_bytes() for path in paths] == originals
    assert len(window._tabs) == 3
    assert not output.exists()
    assert not window._saving
    assert bool(warnings) == isinstance(error, PdfError)


def test_protected_sources_are_visible_with_reasons_and_not_selected(opened, monkeypatch):
    window, paths = opened
    window._finish_document_checks([page for tab in window._tabs for page in tab.ws.pages])
    ref = window._tabs[1].ws.pages[0]
    source = window.store._source(ref.source_id)
    source.safety = replace(source.safety, signature='unknown')
    def inspect(dialog):
        item = dialog.files.item(1)
        assert 'B.pdf' in item.text()
        assert not item.flags() & Qt.ItemFlag.ItemIsEnabled
        assert item.checkState() == Qt.CheckState.Unchecked
        assert dialog.sources[window._tabs[1].tab_id]['reason']
        dialog.select_all(True)
        assert window._tabs[1].tab_id not in dialog.selected_ids()
        dialog.reject()
    interact_with_dialog(monkeypatch, inspect)
    assert not window.merge_open_files()


def test_merge_entry_requires_two_pdf_tabs_and_explains_image_source(opened, tmp_path, monkeypatch):
    window, paths = opened
    assert window.merge_open_button.isVisible() and window.merge_open_action.isEnabled()
    assert window.close_tab(window._tabs[-1].tab_id)
    image_path = tmp_path / 'generated.png'
    image = QImage(80, 100, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.white)
    assert image.save(str(image_path))
    assert window.open_files_in_tabs([str(image_path)])
    def inspect(dialog):
        image_row = dialog.files.item(dialog.files.count() - 1)
        assert not image_row.flags() & Qt.ItemFlag.ItemIsEnabled
        assert '先另存为 PDF' in image_row.text()
        assert len(dialog.selected_ids()) == 2
        dialog.reject()
    interact_with_dialog(monkeypatch, inspect)
    assert not window.merge_open_files()
    assert window.close_tab(window._tabs[1].tab_id)
    assert not window.merge_open_button.isVisible()
    assert not window.merge_open_action.isEnabled()


def test_merge_can_replace_a_selected_file_and_update_only_its_tab(opened, monkeypatch):
    window, paths = opened
    tabs = list(window._tabs)
    before = [tab.ws._fingerprint() for tab in tabs]
    originals = [path.read_bytes() for path in paths]
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: pytest.fail('Overwrite must use the specified target'))
    def choose(dialog):
        assert dialog.save_mode.currentData() == 'copy'
        dialog.save_mode.setCurrentIndex(1)
        dialog.target.setCurrentIndex(dialog.target.findData(tabs[1].tab_id))
        dialog.files.setCurrentRow(2)
        dialog.move_up.click()
        dialog.move_up.click()
        assert dialog.start.text() == '合并并覆盖'
        assert dialog.target_path.text() == str(paths[1])
        dialog.start.click()
    interact_with_dialog(monkeypatch, choose)
    assert window.merge_open_files()
    assert len(window._tabs) == 3 and window.ws is tabs[1].ws
    assert not window.ws.dirty and window.ws.path == str(paths[1])
    assert [tabs[index].ws._fingerprint() for index in (0, 2)] == [before[index] for index in (0, 2)]
    assert [paths[index].read_bytes() for index in (0, 2)] == [originals[index] for index in (0, 2)]
    with pymupdf.open(paths[1]) as saved:
        assert [page.get_text().strip() for page in saved] == ['C-1', 'A-1', 'A-2', 'B-1']
    window.ws.undo_stack.undo()
    assert window.ws.path == str(paths[1]) and window.ws.dirty
    assert len(window.ws.pages) == 1
    assert window.save()
    with pymupdf.open(paths[1]) as saved:
        assert [page.get_text().strip() for page in saved] == ['B-1']


def test_canceling_merge_overwrite_confirmation_keeps_the_dialog_and_sources(opened, monkeypatch):
    from app.savesettings import OverwriteDialog
    window, paths = opened
    originals = [path.read_bytes() for path in paths]
    window._window_settings.setValue('saving/skip_overwrite_confirmation', False)
    def cancel_confirmation(dialog):
        dialog.skip.setChecked(True)
        dialog.reject()
        return QDialog.DialogCode.Rejected
    monkeypatch.setattr(OverwriteDialog, 'exec', cancel_confirmation)
    def choose(dialog):
        dialog.save_mode.setCurrentIndex(1)
        dialog.target.setCurrentIndex(dialog.target.findData(window._tabs[0].tab_id))
        dialog.start.click()
        assert dialog.isVisible() and dialog.output_path is None
        dialog.reject()
    interact_with_dialog(monkeypatch, choose)
    assert not window.merge_open_files()
    assert [path.read_bytes() for path in paths] == originals
    assert not window._window_settings.value('saving/skip_overwrite_confirmation', type=bool)


def test_drag_pdf_cover_preserves_checks_and_updates_page_preview(opened, monkeypatch):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtTest import QTest
    window, _ = opened
    ids = [tab.tab_id for tab in window._tabs]

    def choose(dialog):
        view = dialog.files
        dialog.resize(1000, 770)
        QTest.qWait(50)
        middle = view.visualItemRect(view.item(1)).topLeft() + QPoint(18, 18)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=middle)
        assert dialog.selected_ids() == [ids[0], ids[2]]
        first = view.visualItemRect(view.item(0)).center()
        last = view.visualItemRect(view.item(2)).center() + QPoint(25, 0)
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=first)
        QTest.mouseMove(view.viewport(), last)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=last)
        view.view_button.click()
        assert dialog.selected_ids() == [ids[2], ids[0]]
        assert dialog.preview.rows == [3, 0, 1]
        dialog.reject()

    interact_with_dialog(monkeypatch, choose)
    assert not window.merge_open_files()


def test_file_name_and_metadata_both_render_on_separate_lines(opened, qapp):
    window, paths = opened
    sources = [dict(tab_id=index, name='Visible filename.pdf', path=str(path), pages=7,
                    dirty=True, reason='') for index, path in enumerate(paths)]
    dialog = MergeOpenDialog(window, sources)
    try:
        dialog.show()
        qapp.processEvents()
        image = dialog.files.viewport().grab().toImage()
        row = dialog.files.visualItemRect(dialog.files.item(0))
        ratio = image.devicePixelRatio()
        muted = ui_color('#4D6B67').lower()
        assert any(image.pixelColor(x, y).name() == muted
                   for y in range(round((row.top() + 30) * ratio), round((row.top() + 50) * ratio))
                   for x in range(round(75 * ratio), round((row.right() - 10) * ratio)))
    finally:
        dialog.close()
