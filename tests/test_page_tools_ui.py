"""Real Qt dialogs and atomic apply paths, using generated files exclusively."""
import base64
import io

import pymupdf as p
import pytest
from PIL import Image
from PyQt6.QtCore import QPoint, QPointF, QTimer, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (QApplication, QDialog, QDialogButtonBox, QFileDialog,
                             QMessageBox, QStyle, QStyleOptionComboBox, QStyleOptionSpinBox)

from app.deskewui import DeskewDialog, open_deskew
from app.pagecropui import PageCropDialog
from app.pagetoolsui import PageSizeDialog, resize_pages
from app.seamstamp import list_groups
from app.seamstampui import SeamStampDialog, open_seam_stamps
from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    from pathlib import Path
    from PyQt6.QtGui import QFontDatabase
    app = QApplication.instance() or QApplication([])
    font = Path('C:/Windows/Fonts/msyh.ttc')
    if font.exists():
        QFontDatabase.addApplicationFont(str(font))
    return app


@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    path = tmp_path / 'generated.pdf'
    with p.open() as doc:
        for width, height in ((300, 400), (420, 300), (300, 400)):
            doc.new_page(width=width, height=height).insert_text((50, 90), 'Generated UI check')
        doc.save(path)
    host = MainWindow()
    host.ws.open_replace(host.store.load(str(path)), str(path))
    host.resize(1180, 800)
    host.refresh()
    host.show()
    qapp.processEvents()
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: warnings.append(args[2]))
    yield host, warnings
    host.ws.reset()
    monkeypatch.setattr(host, '_confirm_leave_all_tabs', lambda: True)
    host.close()
    qapp.processEvents()


def asset(size=(80, 80)):
    image = Image.new('RGBA', size, (200, 20, 20, 170))
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    return buffer.getvalue()


def wait_for(qapp, condition):
    from time import monotonic
    deadline = monotonic() + 5
    while not condition() and monotonic() < deadline:
        qapp.processEvents()
        QTest.qWait(10)
    assert condition()


def populated_seam_dialog(host):
    from PyQt6.QtGui import QImage
    dialog = SeamStampDialog(host, {}, [0, 1, 2])
    data = asset()
    dialog.image, dialog.asset = base64.b64encode(data).decode('ascii'), QImage.fromData(data)
    dialog.resize_asset(True)
    dialog.show()
    return dialog


def test_saved_stamps_reopen_without_source_images(window, tmp_path, monkeypatch):
    host, warnings = window
    source_folder = tmp_path / 'source'
    source_folder.mkdir()
    sources = [source_folder / 'seal.png', tmp_path / 'seal.png']
    images = [asset((80, 80)), asset((96, 64))]
    dialog = SeamStampDialog(host, {})
    try:
        for source, image in zip(sources, images):
            source.write_bytes(image)
            monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *args: (str(source), ''))
            dialog.choose.click()
            assert base64.b64decode(dialog.options()['image']) == image
            source.rename(source.with_suffix('.moved'))
        # Also find an existing numbered copy after re-encoding and renaming it.
        renamed = tmp_path / 'renamed.png'
        with Image.open(io.BytesIO(images[1])) as image:
            image.save(renamed, compress_level=0)
        monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *args: (str(renamed), ''))
        dialog.choose.click()
        assert dialog.saved_stamps.currentText() == 'seal (2).png'
        assert dialog.saved_stamps.count() == 2
    finally:
        dialog.reject()
        dialog.deleteLater()

    reopened = SeamStampDialog(host, {})
    try:
        assert reopened.saved_stamps.currentText() == 'seal (2).png'
        assert base64.b64decode(reopened.options()['image']) == images[1]
        reopened.saved_stamps.setCurrentIndex(reopened.saved_stamps.findText('seal.png'))
        assert base64.b64decode(reopened.options()['image']) == images[0]
        assert not warnings
    finally:
        reopened.reject()
        reopened.deleteLater()

    reopened = SeamStampDialog(host, {})
    try:
        assert reopened.saved_stamps.currentText() == 'seal.png'
        assert reopened.apply_button.isEnabled()
    finally:
        reopened.reject()
        reopened.deleteLater()


def test_transparent_gif_first_frame_keeps_previous_stamp_and_shows_inline_error(window, tmp_path, monkeypatch):
    from app.stampimages import saved_stamp_names

    host, warnings = window
    blank = tmp_path / 'blank.gif'
    first = Image.new('RGBA', (60, 60), (0, 0, 0, 0))
    first.save(blank, save_all=True, append_images=[Image.new('RGBA', first.size, 'red')])
    visible = tmp_path / 'visible.gif'
    Image.new('RGB', first.size, 'red').save(visible)
    choices = iter([visible, blank, visible])
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *args: (str(next(choices)), ''))
    dialog = SeamStampDialog(host, {})
    try:
        dialog.show()
        dialog.choose.click()
        previous = dialog.options()
        dialog.choose.click()
        assert not warnings and dialog.image_feedback.isVisible()
        assert '第一帧' in dialog.image_feedback.text() and '透明' in dialog.image_feedback.text()
        assert dialog.options() == previous and saved_stamp_names() == ['visible.png']
        dialog.choose.click()
        assert dialog.image_feedback.isHidden() and dialog.saved_stamps.count() == 1
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_stamp_white_background_preview_and_pdf_are_reversible(window, tmp_path, monkeypatch):
    from app.seamstamp import prepare_group
    from app.stampimages import saved_stamp_path

    host, warnings = window
    source = tmp_path / 'paper.bmp'
    stamp = Image.new('RGB', (80, 80), 'white')
    stamp.paste((210, 20, 30), (20, 20, 60, 60))
    stamp.save(source)
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *args: (str(source), ''))
    dialog = SeamStampDialog(host, {}, [0])
    try:
        dialog.choose.click()
        original = dialog.options()
        assert not dialog.remove_white.isChecked() and dialog.asset.pixelColor(0, 0).alpha() == 255
        before = dialog.seal_preview.pixmap().toImage()
        dialog.remove_white.click()
        assert dialog.asset.pixelColor(0, 0).alpha() == 0
        assert dialog.seal_preview.pixmap().toImage() != before
        assert dialog.preview_options == dict(original, remove_white=True)
        assert saved_stamp_path('paper.png').read_bytes() == base64.b64decode(original['image'])
        changes = prepare_group(host.store, host.ws.pages, [0], dialog.options(), 'zhixu-seam-remove-white')
    finally:
        dialog.reject()
        dialog.deleteLater()

    output = tmp_path / 'stamp.pdf'
    host.store.write([changes[0]], str(output))
    with p.open(output) as doc:
        page = doc[0]
        pixels = page.get_pixmap(clip=page.first_annot.rect, alpha=True)
        assert pixels.pixel(5, 5)[3] == 0
        assert pixels.pixel(pixels.width // 2, pixels.height // 2) == (210, 20, 30, 255)
    saved = list_groups(host.store, host.store.load(str(output)))
    reopened = SeamStampDialog(host, saved, [0])
    try:
        assert reopened.remove_white.isChecked() and reopened.asset.pixelColor(0, 0).alpha() == 0
        reopened.remove_white.click()
        assert reopened.options() == original and reopened.asset.pixelColor(0, 0).alpha() == 255
        assert not warnings
    finally:
        reopened.reject()
        reopened.deleteLater()


def test_stamp_library_renames_and_removes_without_changing_document(window, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog

    from app.seamstamp import prepare_group
    from app.stampimages import save_stamp_image, saved_stamp_names
    from app.stampimagesui import StampLibraryDialog

    host, warnings = window
    source = tmp_path / 'office.png'
    data = asset()
    source.write_bytes(data)
    save_stamp_image(source, data)
    save_stamp_image(tmp_path / 'review.png', asset((60, 40)))
    encoded = base64.b64encode(data).decode('ascii')
    options = dict(image=encoded, width=90, height=90, edge='right', position=.5, mode='per_page')
    changes = prepare_group(host.store, host.ws.pages, [0], options, 'zhixu-seam-library-test')
    host.ws.edit_pages(changes, '盖章')
    before = tuple(host.ws.pages)
    dialog = SeamStampDialog(host, list_groups(host.store, before), [0])
    dialog.group.setCurrentIndex(0)
    dialog.saved_stamps.setCurrentIndex(dialog.saved_stamps.findText('office.png'))

    def manage(library):
        assert not library.preview.pixmap().isNull()
        monkeypatch.setattr(QInputDialog, 'getText', lambda *args, **kwargs: ('review', True))
        library.rename_button.click()
        assert len(warnings) == 1 and saved_stamp_names() == ['office.png', 'review.png']
        monkeypatch.setattr(QInputDialog, 'getText', lambda *args, **kwargs: ('company', True))
        library.rename_button.click()
        assert dialog.saved_stamps.currentText() == 'company.png'
        assert dialog.options()['image'] == encoded

        monkeypatch.setattr(QMessageBox, 'question', lambda *args, **kwargs: QMessageBox.StandardButton.No)
        library.remove_button.click()
        assert saved_stamp_names() == ['company.png', 'review.png']

        def confirm(*args, **kwargs):
            assert kwargs['defaultButton'] == QMessageBox.StandardButton.No
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(QMessageBox, 'question', confirm)
        library.remove_button.click()
        assert library.selected_stamp() is None and not library.remove_button.isEnabled()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(StampLibraryDialog, 'exec', manage)
    try:
        dialog.manage_stamps.click()
        assert saved_stamp_names() == ['review.png']
        assert not dialog.apply_button.isEnabled()
        assert tuple(host.ws.pages) == before and source.read_bytes() == data
        dialog.group.setCurrentIndex(1)
        assert dialog.options()['image'] == encoded
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_stamp_library_selection_states(window, qapp, tmp_path):
    from app.stampimages import save_stamp_image, saved_stamp_names
    from app.stampimagesui import StampLibraryDialog

    save_stamp_image(tmp_path / 'review.png', asset((180, 90)))
    save_stamp_image(tmp_path / 'archive.png', asset())

    host, _ = window
    library = StampLibraryDialog(host, saved_stamp_names(), '')
    try:
        library.show()
        qapp.processEvents()
        assert library.selected_stamp() is None
        assert library.preview.text() and library.preview.pixmap().isNull()
        assert not library.rename_button.isEnabled() and not library.remove_button.isEnabled()

        stamps = library.stamps
        item, = stamps.findItems('review.png', Qt.MatchFlag.MatchExactly)
        QTest.mouseClick(stamps.viewport(), Qt.MouseButton.LeftButton, pos=stamps.visualItemRect(item).center())
        assert library.selected_stamp() is item and not library.preview.pixmap().isNull()
        assert library.rename_button.isEnabled() and library.remove_button.isEnabled()
        library.rename_button.setFocus()
        qapp.processEvents()
        assert library.selected_stamp() is item

        blank = QPoint(12, stamps.viewport().height() - 12)
        assert not stamps.indexAt(blank).isValid()
        QTest.mouseClick(stamps.viewport(), Qt.MouseButton.LeftButton, pos=blank)
        assert library.selected_stamp() is None and library.preview.pixmap().isNull()
        assert not library.rename_button.isEnabled() and not library.remove_button.isEnabled()
        QTest.keyClick(stamps, Qt.Key.Key_Up)
        assert library.selected_stamp() is not None
    finally:
        library.reject()
        library.deleteLater()


def test_seam_simple_defaults_and_visible_native_controls(window, qapp):
    from app.pagegeometry import PT_PER_MM

    host, warnings = window
    dialog = populated_seam_dialog(host)
    assert dialog.group.isHidden() and dialog.remove.isHidden()
    assert dialog.advanced.isHidden() and dialog.scope.range.isHidden()
    assert dialog.stamp_mode.currentData() == 'single'
    assert dialog.options()['mode'] == 'per_page' and dialog.options()['placement'] == 'free'
    assert dialog.page_indices() == [0] and dialog.apply_button.isEnabled()
    assert '至少选择两页' not in dialog.status.text()
    dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('seam'))
    assert dialog.advanced.isHidden() and dialog.scope.isVisible()
    QTest.mouseClick(dialog.advanced_toggle, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert dialog.advanced.isVisible()
    assert dialog.height() <= 650 and dialog.buttons.isVisible()
    combo_option = QStyleOptionComboBox()
    dialog.edge.initStyleOption(combo_option)
    arrow = dialog.edge.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, combo_option,
                                               QStyle.SubControl.SC_ComboBoxArrow, dialog.edge)
    QTest.mouseClick(dialog.edge, Qt.MouseButton.LeftButton, pos=arrow.center())
    assert dialog.edge.view().isVisible()
    QTest.keyClick(dialog.edge, Qt.Key.Key_Escape)
    spin_option = QStyleOptionSpinBox()
    dialog.width_input.initStyleOption(spin_option)
    up = dialog.width_input.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, spin_option,
                                                  QStyle.SubControl.SC_SpinBoxUp, dialog.width_input)
    before = dialog.width_input.value()
    QTest.mouseClick(dialog.width_input, Qt.MouseButton.LeftButton, pos=up.center())
    assert dialog.width_input.value() == before + 1
    assert dialog.options()['height'] == pytest.approx((before + 1) * PT_PER_MM)
    assert not warnings
    dialog.reject()
    dialog.deleteLater()


def test_stamp_date_preview_size_position_and_mode_switch(window, qapp):
    from PyQt6.QtCore import QDate
    from app.pagegeometry import PT_PER_MM
    host, warnings = window
    dialog = populated_seam_dialog(host)
    try:
        wait_for(qapp, lambda: dialog.preview.image_key(0) in dialog.preview.images)
        dialog.width_input.setValue(30)
        original = dialog.options()
        assert not dialog.add_date.isChecked() and not dialog.fix_to_page.isChecked()
        assert dialog.date_fields.isHidden() and 'date' not in original and 'fixed' not in original
        start = dialog.stamp_geometry(0)['area']
        dialog.add_date.click()
        assert dialog.date_edit.date() == QDate.currentDate()
        dialog.date_edit.setDate(QDate(2024, 2, 29))
        qapp.processEvents()
        assert dialog.date_edit.height() == dialog.date_format.height()
        QTest.mouseClick(dialog.date_edit, Qt.MouseButton.LeftButton,
                         pos=QPoint(dialog.date_edit.width() - 12, dialog.date_edit.height() // 2))
        calendar = dialog.date_edit.calendarWidget()
        assert calendar.isVisible()
        QTest.keyClick(calendar, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert not calendar.isVisible()
        assert [dialog.date_format.itemText(i) for i in range(3)] == ['2024年2月29日', '2024-02-29', '2024.02.29']
        below = dialog.stamp_geometry(0)['area']
        assert (below.x0, below.y0, below.width) == pytest.approx((start.x0, start.y0, start.width))
        assert below.height > start.height
        dialog.date_right.click()
        dialog.date_format.setCurrentIndex(2)
        dialog.fix_to_page.click()
        right = dialog.stamp_geometry(0)['area']
        assert (right.x0, right.y0, right.height) == pytest.approx((start.x0, start.y0, start.height))
        assert right.width > start.width
        assert dialog.options()['date_position'] == 'right' and dialog.options()['date_format'] == 'dot'
        assert dialog.options()['fixed'] and dialog.options()['width'] == original['width']
        geometry = dialog.stamp_geometry(0)
        viewport = dialog.preview.viewport()
        handle = geometry['stamp'].bottomRight().toPoint() - QPoint(2, 2)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=handle)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=handle + QPoint(40, 12))
        resized = dialog.stamp_geometry(0)['area']
        assert resized.width > right.width
        assert (resized.x0, resized.y0) == pytest.approx((right.x0, right.y0))
        assert dialog.width_input.value() * PT_PER_MM == pytest.approx(dialog.options()['width'])
        dialog.add_date.setChecked(False)
        dialog.free_x = 1.0
        dialog.sync()
        dialog.add_date.setChecked(True)
        assert dialog.stamp_geometry(0)['area'].x1 == pytest.approx(geometry['page'][0])
        dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('seam'))
        assert dialog.date_row.isHidden() and dialog.date_fields.isHidden()
        assert 'date' not in dialog.options() and dialog.options()['fixed']
        dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('per_page'))
        assert dialog.options()['date'] == '2024-02-29' and dialog.apply_button.isEnabled()
        dialog.add_date.click()
        assert 'date' not in dialog.options() and dialog.date_fields.isHidden()
        assert not warnings
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_stamp_existing_date_restored_and_new_group_uses_defaults(window, qapp):
    host, _ = window
    existing = dict(version=1, width=90, height=90, rotation=0, image=base64.b64encode(asset()).decode(),
                    mode='per_page', placement='free', x=.2, y=.4, count=1, ordinal=0, members=[0],
                    date='2025-06-07', date_format='dash', date_position='right')
    dialog = SeamStampDialog(host, {'old':existing}, [0])
    try:
        assert dialog.add_date.isChecked() and dialog.date_right.isChecked()
        assert dialog.date_format.currentText() == '2025-06-07'
        assert dialog.options()['date'] == '2025-06-07'
        dialog.fix_to_page.setChecked(True)
        dialog.group.setCurrentIndex(0)
        assert not dialog.fix_to_page.isChecked() and not dialog.add_date.isChecked()
        dialog.group.setCurrentIndex(1)
        assert dialog.options()['date'] == '2025-06-07' and 'fixed' not in dialog.options()
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_seam_wheel_scrolls_pages_and_reuses_backgrounds(window, qapp):
    host, warnings = window
    dialog = populated_seam_dialog(host)
    dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('seam'))
    preview = dialog.preview
    wait_for(qapp, lambda: len(preview.images) >= 2 and not preview.busy)
    original_keys = {key: id(image) for key, image in preview.images.items()}
    generation = preview.generation
    dialog.width_input.setValue(44)
    dialog.position.setValue(65)
    qapp.processEvents()
    assert preview.generation == generation
    assert all(id(preview.images[key]) == value for key, value in original_keys.items())
    assert not hasattr(dialog, 'page')
    point = preview.viewport().rect().center()
    for _ in range(8):
        event = QWheelEvent(QPointF(point), QPointF(preview.viewport().mapToGlobal(point)), QPoint(),
                            QPoint(0, -120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.ScrollUpdate, False)
        QApplication.sendEvent(preview.viewport(), event)
    wait_for(qapp, lambda: preview.current_source_row is not None and preview.current_source_row > 0)
    assert preview.verticalScrollBar().value() > 0 and '滚轮' in dialog.preview_caption.text()
    assert len(preview.images) <= 8 and not warnings
    dialog.reject()
    dialog.deleteLater()


def test_continuous_preview_cache_is_bounded_and_closing_cancels(window, qapp, tmp_path):
    from app.pagepreviewlist import ScrollablePagePreview
    host, _ = window
    path = tmp_path / 'generated-preview-pages.pdf'
    with p.open() as doc:
        for index in range(12):
            doc.new_page(width=300, height=400).insert_text((30, 60), f'Page {index + 1}')
        doc.save(path)
    pages = host.store.load(str(path))
    preview = ScrollablePagePreview(host.store, pages)
    preview.set_rows(range(12))
    preview.resize(500, 400)
    preview.show()
    for row in range(12):
        preview.scroll_to_page(row)
        wait_for(qapp, lambda row=row: preview.image_key(row) in preview.images)
        assert len(preview.images) <= 8
    preview.shutdown()
    assert preview.cancel.is_set()
    preview.close()
    preview.deleteLater()


def test_batch_crop_drag_scope_and_undo(window, qapp, monkeypatch):
    host, warnings = window
    original = tuple(host.ws.pages)
    host.set_work_mode(1)
    host.ws.set_selection([0, 1], 0)
    host._sync_selection()
    assert host.arrange_crop_button.defaultAction() is host._shortcut_actions['pages.crop']

    def configure(dialog):
        dialog.show()
        view = dialog.preview
        wait_for(qapp, lambda: bool(view.images))
        assert view.rows == [0, 1] and not dialog.apply.isEnabled()
        area = view.paper_rect(0, view.visualRect(view.page_model.index(0)))
        def point(u, v):
            return QPoint(round(area.x() + area.width() * u), round(area.y() + area.height() * v))
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=point(.10, .12))
        QTest.mouseMove(view.viewport(), point(.86, .88))
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=point(.86, .88))
        assert dialog.margins() == pytest.approx((.10, .12, .14, .12), abs=.005)
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=point(.86, .5))
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=point(.80, .5))
        assert dialog.margins()[2] == pytest.approx(.2, abs=.005)
        dialog.next.click()
        wait_for(qapp, lambda: view.current_source_row == 1)
        assert view.insets == dialog.margins()
        dialog.reset.click()
        assert not dialog.apply.isEnabled()
        dialog.set_margins((.1, .1, .1, .1))
        dialog.apply.click()
        return dialog.result()

    monkeypatch.setattr(PageCropDialog, 'exec', configure)
    host.arrange_crop_button.click()
    assert not warnings and host.ws.path is None
    assert host.store.page_size(host.ws.pages[0]) == pytest.approx((240, 320))
    assert host.store.page_size(host.ws.pages[1]) == pytest.approx((336, 240))
    assert host.ws.pages[2] is original[2]
    host.ws.undo_stack.undo()
    assert tuple(host.ws.pages) == original
    host.ws.undo_stack.redo()
    assert host.store.page_size(host.ws.pages[0]) == pytest.approx((240, 320))


def test_batch_crop_invalid_scope_and_no_partial_apply(window, monkeypatch):
    host, warnings = window
    original = tuple(host.ws.pages)

    def configure(dialog):
        assert dialog.scope.mode.currentData() == 'all'
        dialog.inputs[0].setValue(10)
        dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('range'))
        dialog.scope.range.setText('1-9')
        assert not dialog.apply.isEnabled() and not dialog.preview.rows
        dialog.scope.range.setText('3,1,1')
        assert dialog.apply.isEnabled() and dialog.preview.rows == [0, 2]
        dialog.accept()
        return dialog.result()

    from app.pagegeometry import crop_edit
    def fail_last(store, ref, margins):
        if ref == original[2]:
            raise ValueError('failed')
        return crop_edit(store, ref, margins)

    monkeypatch.setattr(PageCropDialog, 'exec', configure)
    monkeypatch.setattr('app.pagecropui.crop_edit', fail_last)
    host.crop_pages()
    assert warnings and '3' in warnings[0] and 'failed' in warnings[0]
    assert tuple(host.ws.pages) == original and not host.ws.dirty
    monkeypatch.setattr(PageCropDialog, 'exec', lambda self: QDialog.DialogCode.Rejected)
    host.crop_pages()
    assert tuple(host.ws.pages) == original


def test_size_dialog_reference_and_real_apply_cancel(window, qapp, monkeypatch):
    host, warnings = window
    host.ws.set_selection([1])
    host._sync_selection()
    original = tuple(host.ws.pages)
    def configure(dialog):
        dialog.preset.setCurrentIndex(dialog.preset.findData('reference'))
        assert dialog.reference.value() == 1
        assert dialog.target_size() == (300, 400)
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(PageSizeDialog, 'exec', configure)
    resize_pages(host)
    assert not warnings
    assert host.store.page_size(host.ws.pages[1]) == (300, 400)
    assert host.ws.pages[0] is original[0] and host.ws.pages[2] is original[2]
    host.ws.undo_stack.undo()
    assert tuple(host.ws.pages) == original
    monkeypatch.setattr(PageSizeDialog, 'exec', lambda self: QDialog.DialogCode.Rejected)
    resize_pages(host)
    assert tuple(host.ws.pages) == original


def test_size_dialog_defaults_to_a4_and_reference_remains_explicit(window):
    host, _ = window
    host.ws.set_selection([0])
    host._sync_selection()
    image = host.store.render_qimage(host.ws.pages[0], 500)
    dialog = PageSizeDialog(host, image)
    assert dialog.preset.currentData() == 'a4' and dialog.reference.isHidden()
    assert dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled()
    assert dialog.width_input.value() == 210
    dialog.preset.setCurrentIndex(dialog.preset.findData('reference'))
    assert not dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled()
    assert '请选择' in dialog.status.text()
    dialog.reject()
    dialog.deleteLater()


def test_office_presets_show_mm_and_drive_orientation_preview_and_custom_size(window, qapp):
    from app.pagegeometry import PT_PER_MM
    host, warnings = window
    dialog = PageSizeDialog(host, None, [0])
    dialog.show()
    try:
        for key, expected in (
            ('a4', (210, 297)), ('a3', (297, 420)), ('a5', (148, 210)), ('a6', (105, 148)),
            ('b5_jis', (182, 257)), ('b4_jis', (257, 364)),
            ('16k', (195, 270)), ('16k_small', (184, 260)),
            ('letter', (215.9, 279.4)), ('legal', (215.9, 355.6)),
            ('b5_iso', (176, 250)), ('b4_iso', (250, 353)),
        ):
            index = dialog.preset.findData(key)
            assert index >= 0 and 'mm' in dialog.preset.itemText(index)
            dialog.preset.setCurrentIndex(index)
            for landscape in (False, True):
                dialog.orientation.setCurrentIndex(dialog.orientation.findData(landscape))
                width, height = expected[::-1] if landscape else expected
                target = (width * PT_PER_MM, height * PT_PER_MM)
                assert dialog.target_size() == pytest.approx(target)
                assert dialog.preview.paper_size(0) == pytest.approx(target)
                assert (dialog.width_input.value(), dialog.height_input.value()) == (width, height)
                assert dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled()
                assert dialog.reference.isHidden() and dialog.orientation.isVisible()
        dialog.preset.setCurrentIndex(dialog.preset.findData('letter'))
        dialog.preset.setCurrentIndex(dialog.preset.findData('custom'))
        assert dialog.orientation.isHidden() and dialog.width_input.isVisible()
        assert (dialog.width_input.value(), dialog.height_input.value()) == (279.4, 215.9)
        dialog.width_input.setValue(230.5)
        dialog.height_input.setValue(150.25)
        assert dialog.target_size() == pytest.approx((230.5 * PT_PER_MM, 150.25 * PT_PER_MM))
        assert not warnings
    finally:
        dialog.reject()
        dialog.deleteLater()
        qapp.processEvents()


def test_real_resize_relayouts_reader_and_survives_undo_redo_and_save(window, qapp, tmp_path, monkeypatch):
    from app.pagegeometry import PT_PER_MM
    host, warnings = window
    host._set_reading_layout('single')
    host.ws.set_selection([0])
    host._sync_selection()
    before = tuple(host.ws.pages)
    original = host.store._source(before[0].source_id).data
    generation = host.preview_view.layout_generation
    target = (210 * PT_PER_MM, 297 * PT_PER_MM)
    def configure(dialog):
        dialog.preset.setCurrentIndex(dialog.preset.findData('a4'))
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(PageSizeDialog, 'exec', configure)
    resize_pages(host)
    view = host.preview_view
    assert not warnings and view.layout_generation > generation
    assert (view.page_rects[0].width(), view.page_rects[0].height()) == pytest.approx(target)
    assert view.page_rects[1].top() == pytest.approx(target[1] + 16)
    wait_for(qapp, lambda: host._preview_image is not None and not host._preview_busy)
    primary = view._item.sceneBoundingRect()
    paper = view.page_rects[0]
    assert (primary.x(), primary.y(), primary.width(), primary.height()) == pytest.approx(
        (paper.x(), paper.y(), paper.width(), paper.height()))
    output = tmp_path / 'resized-reader.pdf'
    host.store.write(host.ws.pages, str(output))
    with p.open(output) as doc:
        assert (doc[0].rect.width, doc[0].rect.height) == pytest.approx(target, abs=.001)
        assert all(page.get_text().count('Generated UI check') == 1 for page in doc)
        assert (doc[1].rect.width, doc[1].rect.height) == (420, 300)
    host.ws.undo_stack.undo()
    host.refresh()
    assert (view.page_rects[0].width(), view.page_rects[0].height()) == (300, 400)
    host.ws.undo_stack.redo()
    host.refresh()
    assert (view.page_rects[0].width(), view.page_rects[0].height()) == pytest.approx(target)
    assert host.store._source(before[0].source_id).data == original


def test_stamp_modes_keep_single_page_ready_and_full_preview(window, qapp):
    host, warnings = window
    dialog = populated_seam_dialog(host)
    assert dialog.stamp_mode.currentData() == 'single'
    assert dialog.apply_button.isEnabled() and dialog.page_indices() == [0]
    assert '至少选择两页' not in dialog.status.text()
    dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('per_page'))
    assert dialog.apply_button.isEnabled() and dialog.options()['mode'] == 'per_page'
    assert dialog.options()['placement'] == 'free'
    assert '每页一枚完整印章' in dialog.status.text()
    expected = dialog.asset.scaled(240, 110, Qt.AspectRatioMode.KeepAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
    actual = dialog.seal_preview.pixmap().toImage()
    assert actual == expected.convertToFormat(actual.format())
    dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('range'))
    dialog.scope.range.setText('2')
    assert dialog.preview.rows == [1] and dialog.apply_button.isEnabled()
    dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('seam'))
    assert not dialog.apply_button.isEnabled() and '至少选择两页' in dialog.status.text()
    dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('single'))
    assert dialog.apply_button.isEnabled() and dialog.preview_options['mode'] == 'per_page'
    assert dialog.page_indices() == [0] and '至少选择两页' not in dialog.status.text()
    assert not warnings
    dialog.reject()
    dialog.deleteLater()


def test_seam_status_translates_slice_width_and_invalid_page_count(window, monkeypatch):
    from app import i18n

    host, _ = window
    monkeypatch.setattr(i18n, '_language', 'en')
    translations = i18n._load('en')
    monkeypatch.setattr(i18n, '_catalogue', translations)
    monkeypatch.setattr(i18n, '_english', translations)
    dialog = populated_seam_dialog(host)
    try:
        dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('seam'))
        dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('all'))
        dialog.width_input.setValue(2.4)
        assert '0.8 mm' in dialog.status.text() and 'narrow' in dialog.status.text()
        assert not any('\u4e00' <= letter <= '\u9fff' for letter in dialog.status.text())
        assert 'Right' in dialog.advanced_toggle.text()
        dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('range'))
        dialog.scope.range.setText('1')
        assert not dialog.apply_button.isEnabled()
        assert 'Select at least two pages' in dialog.status.text()
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_single_selected_page_stays_selected_when_choosing_stamp_mode(window, qapp, tmp_path, monkeypatch, request):
    host, _ = window
    dialog = SeamStampDialog(host, {}, [1])
    request.addfinalizer(dialog.reject)
    image_path = tmp_path / 'stamp.png'
    image_path.write_bytes(asset())
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *args, **kwargs: (str(image_path), ''))
    dialog.show()
    QTest.mouseClick(dialog.choose, Qt.MouseButton.LeftButton)
    assert not dialog.seal_preview.pixmap().isNull(), '导入图片后，即使页数不足也应显示印章图片'
    assert dialog.choose.text() == '导入并保存…'
    assert dialog.saved_stamps.currentText() == 'stamp.png'
    assert dialog.stamp_mode.currentData() == 'single'
    assert dialog.page_indices() == [1] and dialog.apply_button.isEnabled()
    assert dialog.preview_options['mode'] == 'per_page' and '至少选择两页' not in dialog.status.text()
    dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('seam'))
    assert dialog.scope.mode.currentData() == 'selected'
    assert not dialog.apply_button.isEnabled()
    assert dialog.preview_options is None and '至少选择两页' in dialog.status.text()
    dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('per_page'))
    assert dialog.page_indices() == [1] and dialog.apply_button.isEnabled()
    assert dialog.preview_options['mode'] == 'per_page'
    dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('all'))
    assert dialog.page_indices() == [0, 1, 2]
    dialog.reject()
    dialog.deleteLater()


def test_dragging_a_stamp_updates_free_coordinates(window, qapp):
    from app.seamstamp import move_travel, page_delta
    host, warnings = window
    dialog = populated_seam_dialog(host)
    dialog.resize(1040, 620)
    dialog.show()
    row = dialog.page_indices()[0]
    wait_for(qapp, lambda: dialog.preview.image_key(row) in dialog.preview.images)
    geometry = dialog.stamp_geometry(row)
    assert geometry is not None and geometry['stamp'].width() > 8
    start = dialog.options()
    center = geometry['stamp'].center()
    origin = QPoint(int(center.x()), int(center.y()))
    target = QPoint(origin.x() + 36, origin.y() + 28)
    viewport = dialog.preview.viewport()
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=origin)
    QTest.mouseMove(viewport, target)
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=target)
    moved = dialog.options()
    dx, dy = page_delta(target.x() - origin.x(), target.y() - origin.y(),
                        geometry['paper'].width(), geometry['paper'].height(), *geometry['page'])
    expected = move_travel(start['x'], start['y'], dx, dy, *geometry['page'], start['width'], start['height'])
    assert moved['placement'] == 'free'
    assert (moved['x'], moved['y']) == pytest.approx(expected)
    assert moved['x'] != pytest.approx(start['x']) and moved['y'] != pytest.approx(start['y'])
    assert not warnings
    dialog.reject()
    dialog.deleteLater()


def test_downward_handle_drag_resizes_with_the_stamp_diagonal(window, qapp):
    from app.pagegeometry import PT_PER_MM
    from app.seamstamp import page_delta, resize_delta, resize_travel
    host, warnings = window
    dialog = populated_seam_dialog(host)
    dialog.resize(1040, 620)
    dialog.show()
    row = dialog.page_indices()[0]
    wait_for(qapp, lambda: dialog.preview.image_key(row) in dialog.preview.images)
    geometry = dialog.stamp_geometry(row)
    stamp = geometry['stamp']
    origin = QPoint(int(stamp.right()) - 2, int(stamp.bottom()) - 2)
    target = QPoint(origin.x() + 3, origin.y() + 46)
    assert dialog._hit(QPointF(origin)).get('kind') == 'resize'
    start = dialog.options()
    viewport = dialog.preview.viewport()
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=origin)
    QTest.mouseMove(viewport, target)
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=target)
    moved = dialog.options()
    dx, dy = page_delta(target.x() - origin.x(), target.y() - origin.y(),
                        geometry['paper'].width(), geometry['paper'].height(), *geometry['page'])
    aspect = start['height'] / start['width']
    delta = resize_delta(dx, dy, aspect)
    _, _, width, height = resize_travel(start['x'], start['y'], start['width'], start['height'], delta,
                                        *geometry['page'], aspect, minimum=PT_PER_MM, maximum=1000 * PT_PER_MM)
    dialog.reject()
    dialog.deleteLater()
    qapp.processEvents()
    # The size box keeps one decimal millimetre; the downward drag still sets that size.
    assert dy > dx * 5 and delta > dx * 2
    assert moved['width'] == pytest.approx(round(width / PT_PER_MM, 1) * PT_PER_MM)
    assert moved['height'] == pytest.approx(moved['width'] * aspect)
    assert moved['width'] > start['width'] + 8
    assert not warnings


def test_full_stamp_resize_stays_visible_at_rotated_crop_limit(window, qapp, tmp_path, monkeypatch):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtGui import QMouseEvent
    from app.pagegeometry import PT_PER_MM

    host, warnings = window
    source, image, output = (tmp_path / name for name in ('mixed.pdf', 'stamp.png', 'stamped.pdf'))
    with p.open() as doc:
        doc.new_page(width=420, height=480)
        small = doc.new_page(width=400, height=400)
        small.set_cropbox(p.Rect(20, 30, 232.48, 270))
        small.set_rotation(90)
        doc.save(source)
    image.write_bytes(asset((80, 100)))
    assert host.open_files_in_tabs([str(source)])
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *args, **kwargs: (str(image), ''))

    expected_areas = []

    def open_stamp(check):
        failures = []

        def inspect(dialog):
            dialog.show()
            try:
                check(dialog)
            except Exception as exc:
                failures.append(exc)
            finally:
                if dialog.isVisible():
                    dialog.reject()
            return dialog.result()

        monkeypatch.setattr(SeamStampDialog, 'exec', inspect)
        host.seam_stamp_action.trigger()
        if failures:
            raise failures[0]
        assert not warnings

    def handle(geometry):
        stamp = geometry['stamp']
        return QPoint(int(stamp.right()) - 2, int(stamp.bottom()) - 2)

    def resize(dialog):
        QTest.mouseClick(dialog.choose, Qt.MouseButton.LeftButton)
        dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('per_page'))
        dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('all'))
        wait_for(qapp, lambda: dialog.preview.image_key(0) in dialog.preview.images)
        viewport = dialog.preview.viewport()
        initial = dialog.stamp_geometry(0)
        origin = handle(initial)
        past_limit = origin + QPoint(100, 120)
        pulled_back = origin + QPoint(12, 15)
        left_button = Qt.MouseButton.LeftButton

        QTest.mousePress(viewport, left_button, pos=origin)
        QTest.mouseMove(viewport, past_limit)
        assert dialog.apply_button.isEnabled(), '越界拖动时应保留可应用的印章预览'
        assert viewport.cursor().shape() == Qt.CursorShape.SizeFDiagCursor
        assert dialog.width_input.value() == 59.9
        large, small = (dialog.stamp_geometry(row)['area'] for row in range(2))
        assert (large.x0, large.y0) == pytest.approx((initial['area'].x0, initial['area'].y0))
        assert small.height == pytest.approx(small.width * 1.25)
        assert p.Rect(0, 0, 240, 212.48).contains(small)

        QTest.mouseMove(viewport, pulled_back)
        assert 42 < dialog.width_input.value() < 59.9
        QTest.mouseRelease(viewport, left_button, pos=pulled_back)
        released = dialog.width_input.value()
        # Offscreen QTest may omit unpressed hover events. Deliver a move in
        # the viewport margin explicitly, to check that release ended the drag.
        margin = QPoint(3, 3)
        QApplication.sendEvent(viewport, QMouseEvent(
            QEvent.Type.MouseMove, QPointF(margin), QPointF(viewport.mapToGlobal(margin)),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
        assert dialog.width_input.value() == released
        assert viewport.cursor().shape() == Qt.CursorShape.ArrowCursor

        origin = handle(dialog.stamp_geometry(0))
        QTest.mousePress(viewport, left_button, pos=origin)
        QTest.mouseMove(viewport, past_limit)
        assert dialog.width_input.value() == 59.9
        QTest.keyClick(viewport, Qt.Key.Key_Escape)
        assert dialog.isVisible() and dialog.apply_button.isEnabled()
        assert dialog.width_input.value() == released
        QTest.mouseRelease(viewport, left_button, pos=past_limit)
        assert dialog.width_input.value() == released

        QTest.mousePress(viewport, left_button, pos=origin)
        QTest.mouseRelease(viewport, left_button, pos=past_limit)
        assert dialog.width_input.value() == 59.9
        expected_areas.extend(dialog.stamp_geometry(row)['area'] for row in range(2))
        QTest.mouseClick(dialog.apply_button, left_button)

    open_stamp(resize)
    host.ws.undo_stack.undo()
    assert not list_groups(host.store, host.ws.pages)
    host.ws.undo_stack.redo()
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args, **kwargs: (str(output), ''))
    assert host.save()
    with p.open(output) as doc:
        for page, expected in zip(doc, expected_areas, strict=True):
            stamp, = page.annots()
            assert tuple(stamp.rect * page.rotation_matrix) == pytest.approx(tuple(expected), abs=.001)
    assert host.open_files_in_tabs([str(output)])

    def reopened(dialog):
        assert dialog.stamp_mode.currentData() == 'per_page'
        assert dialog.page_indices() == [0, 1] and dialog.apply_button.isEnabled()
        assert dialog.options()['width'] == pytest.approx(59.9 * PT_PER_MM)

    open_stamp(reopened)


def test_existing_groups_reopen_in_the_matching_stamp_mode(window, qapp):
    from PyQt6.QtGui import QImage
    host, _ = window
    data = asset()
    encoded = base64.b64encode(data).decode('ascii')
    image = QImage.fromData(data)
    shared = dict(version=1, width=90, height=90, edge='right', position=.25, rotation=0, image=encoded)
    single = dict(shared, group='one', mode='per_page', placement='free', x=.2, y=.8, count=1, ordinal=0, members=[1])
    legacy = dict(shared, width=90.12, height=79.98, group='old', mode='per_page', count=3, ordinal=0, members=[0, 1, 2])
    seam = dict(shared, group='seam', mode='seam', count=3, ordinal=0, edge='bottom', position=.4, members=[0, 1, 2])
    dialog = SeamStampDialog(host, {'one': single}, [1])
    dialog.show()
    assert dialog.group.currentData() == 'one'
    assert dialog.stamp_mode.currentData() == 'single' and dialog.page_indices() == [1]
    assert (dialog.options()['x'], dialog.options()['y']) == pytest.approx((.2, .8))
    assert dialog.asset.size() == image.size()
    dialog.reject()
    dialog.deleteLater()
    legacy_dialog = SeamStampDialog(host, {'old': legacy}, [0])
    legacy_dialog.show()
    assert legacy_dialog.stamp_mode.currentData() == 'per_page'
    assert legacy_dialog.page_indices() == [0, 1, 2]
    assert (legacy_dialog.options()['x'], legacy_dialog.options()['y']) == pytest.approx((1, .25))
    assert (legacy_dialog.options()['width'], legacy_dialog.options()['height']) == (90.12, 79.98)
    legacy_dialog.stamp_mode.setCurrentIndex(legacy_dialog.stamp_mode.findData('seam'))
    assert legacy_dialog.options()['mode'] == 'seam'
    legacy_dialog.stamp_mode.setCurrentIndex(legacy_dialog.stamp_mode.findData('single'))
    assert legacy_dialog.page_indices() == [0] and '至少选择两页' not in legacy_dialog.status.text()
    legacy_dialog.reject()
    legacy_dialog.deleteLater()
    seam_dialog = SeamStampDialog(host, {'seam': seam}, [0])
    seam_dialog.show()
    assert seam_dialog.stamp_mode.currentData() == 'seam'
    assert seam_dialog.options()['mode'] == 'seam' and 'placement' not in seam_dialog.options()
    seam_dialog.reject()
    seam_dialog.deleteLater()


@pytest.mark.parametrize('per_page', [False, True])
def test_seam_dialog_apply_reopen_manage_and_cancel(window, qapp, monkeypatch, per_page):
    host, warnings = window
    before = tuple(host.ws.pages)
    def configure(dialog):
        from PyQt6.QtGui import QImage
        data = asset()
        dialog.image, dialog.asset = base64.b64encode(data).decode('ascii'), QImage.fromData(data)
        dialog.stamp_mode.setCurrentIndex(dialog.stamp_mode.findData('per_page' if per_page else 'seam'))
        dialog.scope.mode.setCurrentIndex(dialog.scope.mode.findData('all'))
        dialog.resize_asset(True)
        assert dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled()
        assert dialog.preview.model().rowCount() == 3
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(SeamStampDialog, 'exec', configure)
    open_seam_stamps(host)
    assert not warnings
    groups = list_groups(host.store, host.ws.pages)
    assert len(groups) == 1
    assert next(iter(groups.values()))['members'] == [0, 1, 2]
    assert next(iter(groups.values()))['mode'] == ('per_page' if per_page else 'seam')
    def remove(dialog):
        assert dialog.group.currentData() in groups
        assert dialog.stamp_mode.currentData() == ('per_page' if per_page else 'seam')
        dialog.remove_requested = True
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(SeamStampDialog, 'exec', remove)
    open_seam_stamps(host)
    assert not warnings and not list_groups(host.store, host.ws.pages)
    host.ws.undo_stack.undo()
    assert len(list_groups(host.store, host.ws.pages)) == 1
    host.ws.undo_stack.undo()
    assert tuple(host.ws.pages) == before
    monkeypatch.setattr(SeamStampDialog, 'exec', lambda self: QDialog.DialogCode.Rejected)
    open_seam_stamps(host)
    assert tuple(host.ws.pages) == before


def test_deskew_manual_ui_previews_and_atomic_apply_cancel(window, qapp, monkeypatch):
    host, warnings = window
    before = tuple(host.ws.pages)
    def configure(dialog):
        dialog.controls[dialog.rows[0]].setValue(2.5)
        assert dialog.angles() == {dialog.rows[0]: 2.5}
        assert dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled()
        assert dialog.preview.model().rowCount() >= 1
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(DeskewDialog, 'exec', configure)
    open_deskew(host)
    assert not warnings and host.ws.pages[0].edits[-1].kind == 'page_geometry'
    assert host.store.page_size(host.ws.pages[0]) == (300, 400)
    host.ws.undo_stack.undo()
    assert tuple(host.ws.pages) == before
    monkeypatch.setattr(DeskewDialog, 'exec', lambda self: QDialog.DialogCode.Rejected)
    open_deskew(host)
    assert tuple(host.ws.pages) == before


def test_deskew_automatic_review_requires_confirmation(window, qapp, monkeypatch):
    from app.deskew import DeskewEstimate
    import app.deskewui as module
    host, warnings = window
    host.ws.select_every_page()
    host._sync_selection()
    monkeypatch.setattr(module, 'analyze_pages', lambda *args: {
        0: DeskewEstimate(2, .9, 'ready', '建议旋转 +2°'),
        1: DeskewEstimate(-1.2, .1, 'review', '待确认'),
        2: DeskewEstimate(0, 0, 'unsupported', '含批注，已跳过')})
    dialog = DeskewDialog(host)
    dialog.show()
    dialog.analyze()
    assert dialog.angles() == {0: 2}
    assert not dialog.controls[2].isEnabled()
    dialog.table.item(1, 0).setCheckState(Qt.CheckState.Checked)
    assert dialog.angles() == {0: 2, 1: -1.2}
    assert tuple(host.ws.pages) == dialog.pages
    dialog.reject()
    dialog.deleteLater()
    assert not warnings


def test_real_scan_analysis_reaches_dialog_angle_controls(window, qapp, tmp_path):
    from PIL import ImageDraw, ImageFont
    host, warnings = window
    path = tmp_path / 'generated-scans.pdf'
    with p.open() as doc:
        for angle in (2.8, -2.2):
            image = Image.new('L', (720, 960), 255)
            draw = ImageDraw.Draw(image)
            font = ImageFont.load_default(size=22)
            for row in range(20):
                draw.text((65, 90 + row * 36), f'{row + 1:02} Generated scan for automatic deskew', font=font, fill=20)
            stream = io.BytesIO()
            image.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=255).save(stream, format='PNG')
            page = doc.new_page(width=360, height=480)
            page.insert_image(page.rect, stream=stream.getvalue())
        doc.save(path)
    host.ws.open_replace(host.store.load(str(path)), str(path))
    host.refresh()
    qapp.processEvents()
    host.select_all_pages()
    dialog = DeskewDialog(host)
    dialog.show()
    dialog.analyze()
    assert len(dialog.estimates) == 2 and len(dialog.angles()) == 2
    assert dialog.controls[0].value() == pytest.approx(2.8, abs=.3)
    assert dialog.controls[1].value() == pytest.approx(-2.2, abs=.3)
    assert not warnings
    dialog.reject()
    dialog.deleteLater()


def test_close_during_deskew_analysis_requests_cancellation(window, qapp, monkeypatch):
    import time
    import app.deskewui as module
    from app.output import check_cancel
    host, warnings = window
    before = tuple(host.ws.pages)
    def slow_analysis(store, pages, indices, progress, cancel):
        for _ in range(500):
            check_cancel(cancel)
            time.sleep(.002)
        raise AssertionError('Cancellation did not reach the worker')
    monkeypatch.setattr(module, 'analyze_pages', slow_analysis)
    dialog = DeskewDialog(host)
    dialog.show()
    QTimer.singleShot(30, dialog.reject)
    dialog.analyze()
    assert '取消' in dialog.status.text()
    assert tuple(host.ws.pages) == before and not warnings
    dialog.reject()
    dialog.deleteLater()


def test_seal_save_defaults_to_copy_and_keeps_original(window, tmp_path, monkeypatch):
    from app.seamstamp import prepare_group
    host, warnings = window
    source = host.ws.path
    with open(source, 'rb') as stream:
        original = stream.read()
    options = dict(image=base64.b64encode(asset()).decode('ascii'), width=90, height=90,
                   edge='right', position=.5)
    changes = prepare_group(host.store, host.ws.pages, [0, 1, 2], options, 'zhixu-seam-ui-save')
    host.ws.edit_pages(changes, '骑缝章')
    output = tmp_path / 'saved-copy.pdf'
    suggestions = []
    def choose(*args):
        suggestions.append(args[2])
        return str(output), 'PDF (*.pdf)'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', choose)
    assert host.save()
    assert suggestions and suggestions[0].endswith('_副本.pdf')
    assert output.exists() and not warnings
    assert len(list_groups(host.store, host.ws.pages)) == 1
    with open(source, 'rb') as stream:
        assert stream.read() == original


def test_dialogs_fit_a_desktop_and_capture_generated_previews(window, qapp, tmp_path):
    from PyQt6.QtGui import QImage
    host, warnings = window
    host.ws.select_every_page()
    host._sync_selection()
    image = host.store.render_qimage(host.ws.pages[0], 600)
    dialogs = [('page-size', PageSizeDialog(host, image)),
               ('seam-stamp', SeamStampDialog(host, {})), ('deskew', DeskewDialog(host))]
    dialogs[0][1].preset.setCurrentIndex(1)
    seam = dialogs[1][1]
    data = asset()
    seam.image, seam.asset = base64.b64encode(data).decode('ascii'), QImage.fromData(data)
    seam.resize_asset(True)
    for name, dialog in dialogs:
        dialog.resize(1040, 620)
        dialog.show()
        qapp.processEvents()
        if dialog.preview.rows:
            row = dialog.preview.rows[0]
            wait_for(qapp, lambda: dialog.preview.image_key(row) in dialog.preview.images)
        assert dialog.width() <= 1060 and dialog.height() <= 650, (name, dialog.size())
        assert dialog.buttons.isVisible() and dialog.preview.isVisible()
        assert dialog.grab().save(str(tmp_path / f'{name}.png'))
        dialog.reject()
        dialog.deleteLater()
    assert not warnings
