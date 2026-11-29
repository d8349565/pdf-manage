"""Region extraction works without writing document annotations."""
import hashlib

import pymupdf as p
import pytest
from PyQt6.QtCore import QPointF, QRectF, Qt, QThreadPool
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from app.annotcrop import export_annotation_crop
from app.annotcropui import AnnotationCropDialog
from app.savesettings import OverwriteDialog
from app.ui import MainWindow
from test_annotcrop import make_annotated_pdf


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def opened(qapp, tmp_path):
    source = make_annotated_pdf(tmp_path / 'source.pdf', pages=3)
    window = MainWindow()
    window.ws.open_replace(window.store.load(str(source)), str(source))
    try:
        yield window, source
    finally:
        QThreadPool.globalInstance().waitForDone(10000)
        qapp.processEvents()
        window.ws.reset()
        window.store.close_all()
        window.close()
        qapp.processEvents()


@pytest.fixture
def editor(opened):
    window, source = opened
    dialog = AnnotationCropDialog(window)
    dialog.resize(1100, 760)
    dialog.show()
    try:
        yield window, dialog, source
    finally:
        dialog.reject()


@pytest.mark.parametrize('mode', ['overwrite', 'open_copy', 'keep_source'])
def test_save_from_region_tool(opened, tmp_path, monkeypatch, mode):
    window, source = opened
    original = source.read_bytes()
    original_tab = window.ws
    copy = tmp_path / 'excerpt.pdf'
    warnings = []
    placed_words = {}
    with p.open(source) as original_pdf:
        source_words = [next(word[:4] for word in page.get_text('words') if word[4].startswith('TARGET'))
                        for page in original_pdf]
    monkeypatch.setattr(QMessageBox, 'warning', lambda parent, title, text: warnings.append(text))
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: (str(copy), 'PDF'))
    confirmations = iter((QDialog.DialogCode.Rejected, QDialog.DialogCode.Accepted))

    def confirm(dialog):
        assert dialog.path_label.text() == str(source)
        return next(confirmations)

    def complete(box):
        role = QMessageBox.ButtonRole.ActionRole if mode == 'open_copy' else QMessageBox.ButtonRole.RejectRole
        next(button for button in box.buttons() if box.buttonRole(button) == role).click()
        return 0

    def save(dialog):
        dialog.resize(1100, 760)
        dialog.show()
        dialog.source.setCurrentIndex(dialog.source.findData('annot'))
        panel = dialog.output_preview
        for index, fraction in enumerate((.25, .75)):
            if index:
                panel.enlarge.click()
            wait_for_sheet(panel.view)
            sheet = panel.view.sheet
            drag_output(panel.view, index, (sheet.width / 2, sheet.height * fraction))
            item = panel.view.sheet.placements[index]
            delta = p.Point(item.target[:2]) - p.Point(item.clip[:2])
            placed_words[f'TARGET{index}'] = tuple(p.Rect(source_words[index]) + (delta.x, delta.y, delta.x, delta.y))
            assert _size(item.clip) == pytest.approx(_size(item.target))
        assert panel.expanded and len(dialog.options()['positions']) == 2
        if mode == 'overwrite':
            dialog.overwrite.click()
            assert dialog.saved_result is None and dialog.region_list.count() == 3
            assert source.read_bytes() == original
            dialog.overwrite.click()
        else:
            dialog.start.click()
        assert dialog.saved_result is not None, warnings
        return dialog.result()

    monkeypatch.setattr(OverwriteDialog, 'exec', confirm)
    monkeypatch.setattr(QMessageBox, 'exec', complete)
    monkeypatch.setattr(AnnotationCropDialog, 'exec', save)
    window.open_annotation_crop()
    assert not warnings and not window._saving
    result = source if mode == 'overwrite' else copy
    with p.open(result) as saved:
        assert len(saved) == 1 and 'TARGET2' in saved[0].get_text()
        words = {word[4]: word[:4] for word in saved[0].get_text('words')}
        for label, expected in placed_words.items():
            assert words[label] == pytest.approx(expected, abs=.02)
        assert words['TARGET0'][3] < saved[0].rect.height / 2 < words['TARGET1'][1]
    if mode == 'overwrite':
        assert not copy.exists() and window.ws is original_tab and len(window._tabs) == 1
        assert len(window.ws.pages) == 1 and not window.ws.dirty
        assert not window.store.has_external_change(str(source))
        window.ws.undo_stack.undo()
        assert len(window.ws.pages) == 3 and window.ws.dirty
        window.ws.undo_stack.redo()
        assert len(window.ws.pages) == 1 and not window.ws.dirty
        window.ws.undo_stack.undo()
        assert window.save(), (window.ws.last_error, window.statusBar().currentMessage(), warnings)
        with p.open(source) as restored:
            assert len(restored) == 3 and 'OTHER' in restored[0].get_text()
    else:
        assert source.read_bytes() == original and len(original_tab.pages) == 3
        assert window.ws.path == str(copy if mode == 'open_copy' else source)
        assert len(window._tabs) == (2 if mode == 'open_copy' else 1)


def test_cancelled_save_as_and_failed_replacement_keep_selections(editor, monkeypatch):
    window, dialog, source = editor
    before = source.read_bytes()
    sources = set(window.store._sources)
    dialog.source.setCurrentIndex(dialog.source.findData('annot'))
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: ('', 'PDF'))
    dialog.start.click()
    assert dialog.isVisible() and dialog.region_list.count() == 3
    monkeypatch.setattr(OverwriteDialog, 'exec', lambda self: QDialog.DialogCode.Accepted)
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda parent, title, text: warnings.append(text))

    def fail_commit(*args, **kwargs):
        raise OSError('generated write failure')

    monkeypatch.setattr('app.pdfio.commit_file', fail_commit)
    dialog.overwrite.click()
    assert warnings == ['generated write failure']
    assert dialog.isVisible() and dialog.region_list.count() == 3 and dialog.start.isEnabled()
    assert dialog.saved_result is None and source.read_bytes() == before
    assert set(window.store._sources) == sources and not window.ws.dirty


def ready(dialog, row=0):
    view = dialog.preview
    view.scroll_to_page(row)
    for _ in range(200):
        if view.image_key(row) in view.images:
            return
        QTest.qWait(10)
    pytest.fail('Generated page preview did not finish')


def position(dialog, row, x, y):
    view = dialog.preview
    item = view.page_model.index(view.rows.index(row))
    paper = view.paper_rect(row, view.visualRect(item))
    width, height = view.store.page_size(view.pages[row])
    return (paper.topLeft() + QPointF(x * paper.width() / width, y * paper.height() / height)).toPoint()


def draw(dialog, row=0, click=False):
    ready(dialog, row)
    viewport = dialog.preview.viewport()
    first, second = position(dialog, row, 80, 20), position(dialog, row, 240, 100)
    assert viewport.rect().contains(first) and viewport.rect().contains(second)
    if click:
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=first)
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=second)
    else:
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=first)
        QTest.mouseMove(viewport, second)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=second)


def _size(bounds):
    return bounds[2] - bounds[0], bounds[3] - bounds[1]


def wait_for_sheet(view, *, final=False):
    for _ in range(250):
        if view.sheet:
            key = view.image_key(0)
            if final:
                key = (*key, view.placement_revision)
            if key in view.images:
                return view.images[key]
        QTest.qWait(10)
    pytest.fail('Output sheet did not finish rendering')


def output_point(view, x, y):
    paper = view.paper_rect(0, view.visualRect(view.page_model.index(0)))
    return (paper.topLeft() + QPointF(x * paper.width() / view.sheet.width, y * paper.height() / view.sheet.height)).toPoint()


def drag_output(view, index, center, *, release=True):
    left, top, right, bottom = view.sheet.placements[index].target
    start = output_point(view, (left + right) / 2, (top + bottom) / 2)
    end = output_point(view, *center)
    assert view.viewport().rect().contains(start)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view.viewport(), end)
    assert view.moving
    if release:
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    return end


def test_output_click_drag_cancel_bounds_and_undo(editor):
    _, dialog, _ = editor
    panel, view = dialog.output_preview, dialog.output_preview.view
    draw(dialog)
    wait_for_sheet(view)
    first = view.sheet.placements[0]
    left, top, right, bottom = first.target
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                     pos=output_point(view, (left + right) / 2, (top + bottom) / 2))
    assert panel.expanded and not dialog.options()['positions']
    wait_for_sheet(view)
    end = drag_output(view, 0, (view.sheet.width / 2, view.sheet.height * .75), release=False)
    assert not dialog.start.isEnabled() and not dialog.options()['positions']
    QTest.keyClick(view, Qt.Key.Key_Escape)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    assert panel.expanded and dialog.start.isEnabled() and view.sheet.placements[0] == first
    drag_output(view, 0, (view.sheet.width, view.sheet.height))
    moved = view.sheet.placements[0]
    assert moved.target[2:] == pytest.approx((view.sheet.width, view.sheet.height))
    assert _size(moved.target) == pytest.approx(_size(first.target))
    wait_for_sheet(view, final=True)
    QTest.keyClick(view, Qt.Key.Key_Left)
    assert view.sheet.placements[0].target[0] == pytest.approx(moved.target[0] - 72 / 25.4)
    QTest.keyClick(view, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert view.sheet.placements[0] == moved
    panel.fit_width.click()
    wait_for_sheet(view)
    view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
    assert view.verticalScrollBar().value() > 0
    x0, y0, x1, y1 = moved.target
    drag_output(view, 0, ((x0 + x1) / 2 - 55, (y0 + y1) / 2 - 30))
    assert view.sheet.placements[0].target[:2] == pytest.approx((x0 - 55, y0 - 30), abs=1.5)
    dialog.undo_button.click()
    assert view.sheet.placements[0] == moved
    dialog.undo_button.click()
    assert view.sheet.placements[0] == first and not dialog.options()['positions']


def test_positions_follow_boxes_through_delete_undo_and_layout_changes(editor):
    _, dialog, _ = editor
    dialog.preview.regions = {0: [QRectF(10, 10, 50, 30), QRectF(90, 10, 50, 30)]}
    dialog.refresh()
    dialog.move_output_region(0, 1, 95, 535)
    dialog.pick_output_region(0, 0)
    dialog.delete.click()
    remaining = dialog.output_preview.sheets[0].placements
    assert len(remaining) == 1 and remaining[0].clip[:2] == (90, 10) and remaining[0].target[:2] == (95, 535)
    dialog.undo_button.click()
    assert dialog.options()['positions'] == {(0, 1): (95, 535)}
    dialog.layout_mode.setCurrentIndex(dialog.layout_mode.findData('per'))
    assert not dialog.output_preview.view.movable and not dialog.options()['positions']
    assert all(sheet.placements[0].target[:2] == (0, 0) for sheet in dialog.output_preview.sheets)
    dialog.layout_mode.setCurrentIndex(dialog.layout_mode.findData('flow'))
    dialog.expand.setChecked(True)
    assert not dialog.options()['positions']
    dialog.expand.setChecked(False)
    dialog.source.setCurrentIndex(dialog.source.findData('annot'))
    dialog.move_output_region(0, 0, 125, 345)
    dialog.source.setCurrentIndex(dialog.source.findData('regions'))
    assert dialog.options()['positions'] == {(0, 1): (95, 535)}
    assert dialog.output_preview.sheets[0].placements[1].target[:2] == (95, 535)


def test_crop_preview_updates_during_drawing_and_opens_in_place(editor):
    window, dialog, source = editor
    original = source.read_bytes()
    panel = dialog.output_preview
    assert not panel.sheets and not panel.enlarge.isEnabled()
    ready(dialog)
    viewport = dialog.preview.viewport()
    first, second = position(dialog, 0, 80, 20), position(dialog, 0, 240, 100)
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=first)
    QTest.mouseMove(viewport, second)
    for _ in range(150):
        if panel.sheets and panel.view.image_key(0) in panel.view.images:
            break
        QTest.qWait(10)
    assert panel.sheets and panel.view.image_key(0) in panel.view.images
    assert not dialog.start.isEnabled() and not dialog.preview.regions
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=second)
    assert dialog.start.isEnabled()
    box = dialog.preview.regions[0][0].getCoords()
    assert panel.sheets[0].placements[0].clip == box
    QTest.mouseClick(panel.view.viewport(), Qt.MouseButton.LeftButton, pos=panel.view.viewport().rect().center())
    assert panel.expanded and not dialog.preview.isVisible() and panel.view.isVisible()
    panel.fit_width.click()
    assert not panel.view.fit_page
    QTest.keyClick(panel.view, Qt.Key.Key_Escape)
    assert not panel.expanded and dialog.preview.isVisible() and panel.view.fit_page
    assert dialog.preview.regions[0][0].getCoords() == box
    assert len(window.store._sources) == 1 and source.read_bytes() == original and not window.ws.dirty


def test_result_paging_follows_selected_region_and_clears_invalid_range(editor):
    _, dialog, _ = editor
    panel = dialog.output_preview
    draw(dialog)
    draw(dialog, 1)
    assert len(panel.sheets) == 1 and len(panel.sheets[0].placements) == 2
    dialog.layout_mode.setCurrentIndex(dialog.layout_mode.findData('per'))
    assert len(panel.sheets) == 2 and panel.page.value() == 2
    panel.previous.click()
    assert panel.view.pages[0].placements[0].row == 0
    panel.next.click()
    assert panel.view.pages[0].placements[0].row == 1
    dialog.region_list.setCurrentRow(0)
    assert panel.page.value() == 1
    dialog.delete.click()
    assert len(panel.sheets) == 1 and panel.view.pages[0].placements[0].row == 1
    dialog.undo_button.click()
    assert len(panel.sheets) == 2
    dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('range'))
    dialog.scope.range.setText('999')
    assert not panel.sheets and not panel.view.rows and not panel.enlarge.isEnabled()
    assert not dialog.start.isEnabled()


@pytest.mark.parametrize('click', [False, True])
def test_manual_regions_export_without_editing_source(editor, tmp_path, click):
    window, dialog, source = editor
    before = hashlib.sha256(source.read_bytes()).digest()
    assert dialog.source.currentData() == 'regions' and not dialog.start.isEnabled()
    assert dialog.indices() == [0, 1, 2]
    draw(dialog, click=click)
    assert dialog.start.isEnabled() and dialog.region_list.count() == 1
    assert not window.ws.dirty and not any(ref.edits for ref in window.ws.pages)
    output = tmp_path / 'extracted.pdf'
    result = export_annotation_crop(window.store, dialog.pages, dialog.options(), str(output))
    assert result['regions'] == 1
    with p.open(output) as saved:
        assert 'TARGET0' in saved[0].get_text() and 'OTHER' not in saved[0].get_text()
    assert hashlib.sha256(source.read_bytes()).digest() == before


def test_subset_uses_original_page_number_and_keeps_other_page_regions(editor):
    _, dialog, _ = editor
    draw(dialog)
    dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('range'))
    dialog.scope.range.setText('2')
    assert dialog.indices() == [1]
    draw(dialog, 1)
    assert set(dialog.preview.regions) == {0, 1}
    assert dialog.options()['range'] == '2'
    assert dialog.region_list.count() == 1
    dialog.scope.range.setText('9')
    assert not dialog.start.isEnabled()
    dialog.layout_mode.setCurrentIndex(1)
    assert not dialog.start.isEnabled()


def test_move_resize_delete_and_undo_are_local(editor):
    window, dialog, _ = editor
    draw(dialog)
    view = dialog.preview
    original = view.regions[0][0]
    first, second = position(dialog, 0, 160, 60), position(dialog, 0, 185, 90)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=first)
    QTest.mouseMove(view.viewport(), second)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=second)
    moved = view.regions[0][0]
    assert moved.x() > original.x() + 20 and moved.y() > original.y() + 25
    assert moved.size() == original.size()
    corner = position(dialog, 0, moved.right(), moved.bottom())
    end = position(dialog, 0, moved.right() + 30, moved.bottom() + 20)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=corner)
    QTest.mouseMove(view.viewport(), end)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    assert view.regions[0][0].width() > moved.width() + 25
    dialog.delete.click()
    assert dialog.region_list.count() == 0 and not dialog.start.isEnabled()
    dialog.undo_button.click()
    assert dialog.region_list.count() == 1
    assert not window.ws.dirty and not any(ref.edits for ref in window.ws.pages)


def test_import_and_margin_switch_keep_their_own_regions(editor):
    _, dialog, _ = editor
    dialog.source.setCurrentIndex(dialog.source.findData('annot'))
    assert dialog.start.isEnabled() and dialog.region_list.count() == 3
    annotation = dialog.preview.reference_regions[0][0]
    dialog.source.setCurrentIndex(dialog.source.findData('margin'))
    assert dialog.preview.reference_regions[0][0] != annotation
    dialog.source.setCurrentIndex(dialog.source.findData('annot'))
    assert dialog.preview.reference_regions[0][0] == annotation
    dialog.source.setCurrentIndex(dialog.source.findData('regions'))
    assert not dialog.start.isEnabled()


def test_escape_cancels_unfinished_region_without_closing_tool(editor):
    _, dialog, _ = editor
    ready(dialog)
    view = dialog.preview
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=position(dialog, 0, 80, 20))
    assert view.drag is not None
    QTest.keyClick(view, Qt.Key.Key_Escape)
    assert view.drag is None and dialog.isVisible() and not dialog.preview.regions


def test_delete_during_move_cancels_old_mouse_release(editor):
    _, dialog, _ = editor
    draw(dialog)
    view = dialog.preview
    first, second = position(dialog, 0, 160, 60), position(dialog, 0, 190, 80)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=first)
    QTest.mouseMove(view.viewport(), second)
    assert view.drag is not None
    dialog.delete.click()
    assert view.drag is None and not view.regions[0]
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=second)
    assert not view.regions[0]
    dialog.undo_button.click()
    assert len(view.regions[0]) == 1


def test_unfinished_second_region_prevents_export(editor):
    _, dialog, _ = editor
    draw(dialog)
    view = dialog.preview
    assert dialog.start.isEnabled()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=position(dialog, 0, 310, 160))
    assert view.drag is not None and not dialog.start.isEnabled()
    dialog.accept()
    assert dialog.isVisible() and not view.closed
    QTest.keyClick(view, Qt.Key.Key_Escape)
    assert dialog.start.isEnabled() and len(view.regions[0]) == 1
