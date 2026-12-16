"""Reader gestures, fit modes and editable images; all inputs are generated here."""
import base64
import io
from types import SimpleNamespace

import pymupdf as p
import pytest
from PIL import Image
from PyQt6.QtCore import QEvent, QObject, QPoint, QPointF, QThreadPool, Qt
from PyQt6.QtGui import QImage
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QLineEdit, QMessageBox

from app.pdfedits import apply_edits
from app.pdfimages import IMAGE_SOURCE, fit_image, image_bounds, image_settings
from app.pdfio import PdfError, PdfStore, WriteOptions
from app.ui import MainWindow, PDF_LOGICAL_SCALE
from app.workspace import PageEdit


def image_data(transparent=False):
    stream = io.BytesIO()
    image = Image.new('RGBA' if transparent else 'RGB', (24, 16), (240, 40, 30, 0) if transparent else (240, 40, 30))
    if transparent:
        image.putpixel((12, 8), (20, 180, 40, 255))
    image.save(stream, format='PNG')
    return base64.b64encode(stream.getvalue()).decode('ascii')


def image_edit(kind='image', **changes):
    settings = dict(cx=100, cy=120, width=72, height=48, angle=0, locked=True)
    settings.update(changes)
    if kind == 'image':
        settings.setdefault('image', image_data())
    return PageEdit(kind, annotation_id='zhixu-image-regression', details=tuple(settings.items()))


def image_xrefs(doc):
    return [xref for xref in range(1, doc.xref_length()) if doc.xref_get_key(xref, 'Subtype') == ('name', '/Image')]


@pytest.mark.parametrize('rotation', [0, 90, 180, 270])
def test_image_transforms_reuse_source_and_survive_save_and_reopen(rotation):
    with p.open() as doc:
        page = doc.new_page(width=240, height=320)
        page.set_rotation(rotation)
        apply_edits(page, [image_edit()])
        first = next(page.annots())
        source = doc.xref_get_key(first.xref, IMAGE_SOURCE)
        count = len(image_xrefs(doc))
        for angle in (23, -47, 90, 179):
            apply_edits(page, [image_edit('image_update', angle=angle)])
            annot = next(page.annots())
            assert doc.xref_get_key(annot.xref, IMAGE_SOURCE) == source
            assert len(image_xrefs(doc)) == count
            assert page.rotation == rotation
        saved = doc.tobytes(garbage=4, deflate=True)
    with p.open(stream=saved, filetype='pdf') as reopened:
        page = reopened[0]
        annot = next(page.annots())
        assert image_settings(page, annot)['angle'] == 179
        assert annot.flags & p.PDF_ANNOT_IS_PRINT
        assert page.get_pixmap().samples != bytes([255]) * len(page.get_pixmap().samples)
        apply_edits(page, [image_edit('image_update', angle=12, width=80)])
        assert image_settings(page, next(page.annots()))['width'] == 80
        apply_edits(page, [image_edit('image_delete')])
        clean = reopened.tobytes(garbage=4, deflate=True)
    with p.open(stream=clean, filetype='pdf') as reopened:
        assert not image_xrefs(reopened)
        assert not list(reopened[0].annots() or ())


def test_rotated_image_fits_page_without_changing_ratio():
    result = fit_image(dict(cx=-200, cy=800, width=800, height=400, angle=37), (0, 0, 240, 320))
    left, top, right, bottom = image_bounds(result)
    assert left >= -.001 and top >= -.001 and right <= 240.001 and bottom <= 320.001
    assert result['width'] / result['height'] == pytest.approx(2)
    with pytest.raises(ValueError):
        fit_image(dict(result, angle=float('nan')), (0, 0, 240, 320))


def test_transparent_image_preview_and_image_free_backdrop(tmp_path):
    path = tmp_path / 'generated.pdf'
    with p.open() as doc:
        doc.new_page(width=240, height=320)
        doc.save(path)
    store = PdfStore()
    try:
        ref = store.load(str(path))[0].edited(image_edit(image=image_data(transparent=True)))
        image, background = store.image_editor_preview(ref, 'zhixu-image-regression', 240)
        assert image.hasAlphaChannel() and image.pixelColor(0, 0).alpha() == 0
        assert background.pixelColor(100, 120).red() == 255
    finally:
        store.close_except(set())


def test_image_edits_require_content_permission(tmp_path):
    path = tmp_path / 'annotation-only.pdf'
    with p.open() as doc:
        doc.new_page()
        doc.save(path, encryption=p.PDF_ENCRYPT_AES_256, owner_pw='owner-generated',
                 user_pw='reader-generated', permissions=p.PDF_PERM_ANNOTATE)
    store = PdfStore()
    try:
        ref = store.load(str(path), 'reader-generated')[0].edited(image_edit())
        assert ref.edits[0].operation == 'content_edit'
        assert store.write_operation([ref], WriteOptions()) == 'modify'
        with pytest.raises(PdfError):
            store.write([ref], str(tmp_path / 'must-not-exist.pdf'))
        assert not (tmp_path / 'must-not-exist.pdf').exists()
    finally:
        store.close_except(set())


@pytest.fixture(scope='session')
def reader_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def reader_window(reader_app, tmp_path):
    path = tmp_path / 'generated-reader.pdf'
    with p.open() as doc:
        doc.new_page(width=240, height=480).insert_text((24, 64), 'Selectable generated words')
        doc.new_page(width=480, height=240)
        doc.save(path)
    window = MainWindow()
    refs = window.store.load(str(path))
    window.ws.open_replace(refs, str(path))
    window.resize(1100, 850)
    window.show()
    window.refresh()
    reader_app.processEvents()
    yield window
    window.ws.reset()
    window.close()
    QThreadPool.globalInstance().waitForDone(30000)
    reader_app.processEvents()


def test_review_image_menu_places_clipboard_bitmap_on_current_page(reader_window, monkeypatch):
    win = reader_window
    win.open_annotation_tools()
    win.go_to_page(2)
    before = tuple(win.ws.pages)
    image = QImage.fromData(base64.b64decode(image_data(transparent=True)))
    clipboard = SimpleNamespace(image=lambda: image)
    monkeypatch.setattr(QApplication, 'clipboard', lambda: clipboard)
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: pytest.fail(args[-1]))

    paste = win.annotation_tools.insert_image_button.defaultAction().menu().actions()[1]
    paste.trigger()
    tools = win.image_tools
    assert tools.pending and tools.ref is before[1]
    assert tuple(win.ws.pages) == before
    QTest.keyClick(tools.view, Qt.Key.Key_Escape)
    assert not tools.engaged and tuple(win.ws.pages) == before

    paste.trigger()
    assert tools.pending
    clipboard.image = QImage
    QTest.mouseClick(tools.view.viewport(), Qt.MouseButton.LeftButton,
                     pos=tools.view.mapFromScene(tools.overlay.pos()))
    assert len(win.ws.pages) == 2 and win.ws.pages[0] is before[0]
    edit, = win.ws.pages[1].edits
    assert edit.kind == 'image'
    embedded = QImage.fromData(base64.b64decode(dict(edit.details)['image']))
    assert embedded.pixelColor(0, 0).alpha() == 0
    assert embedded.pixelColor(12, 8) == image.pixelColor(12, 8)

    win.ws.undo_stack.undo()
    paste.trigger()
    assert tuple(win.ws.pages) == before and tools.pending is None


def test_mosaic_strokes_then_image_do_not_replay_previous_masks(reader_window, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QFileDialog
    from app import mosaic

    win = reader_window
    win.open_annotation_tools()
    win._set_zoom(.8)
    tools = win.annotation_tools
    tools.tool.setCurrentIndex(tools.tool.findData('mosaic'))
    view = win.preview_view
    QTest.qWait(250)
    view.verticalScrollBar().setValue(0)
    path = tmp_path / 'insert.png'
    path.write_bytes(base64.b64decode(image_data()))
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *args: (str(path), ''))
    applied = []
    original = mosaic.apply_mosaic

    def track(page, edit):
        applied.append(edit.points)
        return original(page, edit)

    monkeypatch.setattr(mosaic, 'apply_mosaic', track)
    for y in (50, 65, 220):
        start = view.page_rects[0].topLeft() + QPointF(20, y)
        end = view.mapFromScene(start + QPointF(170, 30))
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=view.mapFromScene(start))
        QTest.mouseMove(view.viewport(), end)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        QApplication.processEvents()
    masks = win.ws.pages[0].edits
    assert [e.kind for e in masks] == ['mosaic'] * 3
    before = win._preview_image
    tools.insert_image_action.trigger()
    image = win.image_tools
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.mapFromScene(image.overlay.pos()))
    assert win.ws.pages[0].edits[-1].kind == 'image'
    assert image.backdrop.pixmap().toImage() == before
    placed = win.ws.pages[0]
    # Re-selecting without a cached backdrop must hide just the stamp
    # and leave the active draft available for the next edit.
    _, backdrop = win.store.image_editor_preview(placed, image.identifier, win._preview_render_width())
    assert backdrop == before
    assert applied == [e.points for e in masks]
    image.clear()
    stamped = win.store.render_qimage(placed, 240)
    assert stamped.pixelColor(120, 240).getRgb()[:3] == (240, 40, 30)
    mask = mosaic.mosaic_edit((90, 200, 150, 270), style='solid')
    assert tools.commit(mask)
    covered = win.ws.pages[0]
    assert applied == [e.points for e in masks] + [mask.points]
    assert win.store.render_qimage(covered, 240).pixelColor(120, 240).value() == 0
    win.ws.undo_stack.undo()
    assert win.store.render_qimage(win.ws.pages[0], 240) == stamped
    win.ws.undo_stack.redo()
    assert win.ws.pages[0] is covered
    target = tmp_path / 'covered.pdf'
    win.store.write(win.ws.pages, str(target))
    with p.open(target) as doc:
        assert doc[0].get_pixmap().pixel(120, 240) == (0, 0, 0)
        assert not list(doc[0].annots())
        assert not doc[0].get_text().strip()
        assert all(p.Pixmap(doc, xref).samples != bytes((240, 40, 30)) * (24 * 16)
                   for xref in image_xrefs(doc))


def test_mosaic_displays_one_frame_and_keeps_detail_for_non_native_zoom(reader_window, monkeypatch):
    from app.mosaic import mosaic_edit

    win = reader_window
    win.open_annotation_tools()
    win._set_zoom(1.25)
    view = win.preview_view
    view.verticalScrollBar().setValue(0)
    QTest.qWait(250)
    frames = []
    show = view.set_photo

    def record(pix, *args):
        frames.append(pix.width())
        show(pix, *args)

    monkeypatch.setattr(view, 'set_photo', record)
    assert win.annotation_tools.commit(mosaic_edit((20, 45, 190, 75)))
    assert frames == [win._preview_render_width()]
    win._request_detail(cached_only=True)
    assert not win._detail_timer.isActive()

    # A lower density preview still needs the pending sharp render.
    win._preview_image = win._preview_image.scaledToWidth(frames[0] // 2)
    win._detail_timer.start()
    win._request_detail(cached_only=True)
    assert win._detail_timer.isActive()


def test_fit_modes_show_whole_page_and_preserve_manual_scale(reader_window, reader_app):
    win = reader_window
    for number in (1, 2):
        win.go_to_page(number)
        win._set_zoom_mode('page')
        rect = win.preview_view.page_rects[number - 1]
        visible = win.preview_view.mapFromScene(rect).boundingRect()
        assert win.preview_view.viewport().rect().adjusted(-1, -1, 1, 1).contains(visible)
        win._reading_scrolled()
        assert win.ws.preview_index() == number - 1
    win.zoom_fit()
    win._zoom_animation.setCurrentTime(win._zoom_animation.duration())
    assert win._zoom_mode == 'width'
    assert win.preview_view.transform().m11() * rect.width() == pytest.approx(
        win.preview_view.viewport().width() - 24, abs=2)
    win._set_zoom(1)
    win.resize(1000, 760)
    reader_app.processEvents()
    assert win._zoom_mode == 'custom'
    assert win.preview_view.transform().m11() == pytest.approx(PDF_LOGICAL_SCALE)


def test_space_drag_keeps_working_after_space_release(reader_window, reader_app):
    win = reader_window
    win._set_zoom(4)
    view = win.preview_view
    view.setFocus()
    reader_app.processEvents()
    QTest.keyPress(view, Qt.Key.Key_Space)
    assert win.reader_interaction.space
    origin = QPoint(180, 180)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=origin)
    assert win.reader_interaction.origin is not None
    QTest.keyRelease(view, Qt.Key.Key_Space)
    assert win.reader_interaction.panning
    previous = view.verticalScrollBar().value()
    QTest.mouseMove(view.viewport(), origin - QPoint(20, 40))
    assert view.verticalScrollBar().value() > previous
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=origin - QPoint(20, 40))
    assert not win.reader_interaction.panning


@pytest.mark.parametrize('space', [False, True], ids=['alt', 'space'])
def test_short_pan_moves_on_first_pixel_and_reuses_painted_page(reader_window, reader_app, space):
    from test_reading_stability import settle

    win = reader_window
    view = win.preview_view
    canvas = view.viewport()
    win._set_zoom(4)
    view.setFocus()
    settle(win, reader_app)
    position = canvas.rect().center()
    painted = []

    class PaintObserver(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint:
                painted.append(event.region())
            return False

    observer = PaintObserver()
    canvas.installEventFilter(observer)
    modifier = Qt.KeyboardModifier.NoModifier if space else Qt.KeyboardModifier.AltModifier
    if space:
        QTest.keyPress(view, Qt.Key.Key_Space)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, modifier, position)
    reader_app.processEvents()
    painted.clear()
    notifications = QSignalSpy(view.view_changed)
    anchor = view.mapFromScene(QPointF(0, 0))
    controls = (win.immersive.edge.pos(), win.reading_orb.pos())
    step = QPoint(-1, -1)
    QTest.mouseMove(canvas, position + step)
    try:
        assert view.mapFromScene(QPointF(0, 0)) == anchor + step
        assert len(notifications) == 1
        reader_app.processEvents()
        assert (win.immersive.edge.pos(), win.reading_orb.pos()) == controls
        assert painted
        if canvas.devicePixelRatioF().is_integer():
            assert not any(region.contains(position) for region in painted)
    finally:
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, modifier, position + step)
        if space:
            QTest.keyRelease(view, Qt.Key.Key_Space)


def test_pan_reverses_on_first_pixel_at_page_edge(reader_window):
    view = reader_window.preview_view
    reader_window._set_zoom(4)
    bar = view.verticalScrollBar()
    bar.setValue(bar.minimum())
    canvas = view.viewport()
    start = canvas.rect().center()
    beyond = start + QPoint(0, 30)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.AltModifier, start)
    try:
        QTest.mouseMove(canvas, beyond)
        assert bar.value() == bar.minimum()
        QTest.mouseMove(canvas, beyond - QPoint(0, 1))
        assert bar.value() == bar.minimum() + 1
    finally:
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=beyond - QPoint(0, 1))


def test_canvas_space_does_not_steal_text_editor_input(reader_window, reader_app):
    edit = QLineEdit(reader_window.preview_view.viewport())
    edit.show()
    edit.setFocus()
    reader_app.processEvents()
    QTest.keyClicks(edit, 'one two')
    assert edit.text() == 'one two'
    assert not reader_window.reader_interaction.panning


def test_deactivation_resets_temporary_pan(reader_window, reader_app):
    view = reader_window.preview_view
    view.setFocus()
    reader_app.processEvents()
    QTest.keyPress(view, Qt.Key.Key_Space)
    assert reader_window.reader_interaction.panning
    QApplication.sendEvent(reader_window, QEvent(QEvent.Type.WindowDeactivate))
    assert not reader_window.reader_interaction.panning
    QTest.keyRelease(view, Qt.Key.Key_Space)


def test_text_cursor_uses_cached_geometry(reader_window, monkeypatch):
    win = reader_window
    ref = win.ws.pages[0]
    win.store.render_qimage(ref, 480)
    summary = win.store.cached_annotations(ref)
    box = p.Rect(summary['text_boxes'][0])
    page = win.preview_view.page_rects[0]
    point = win.preview_view.mapFromScene(page.topLeft() + QPointF(box.tl.x + box.width / 2, box.tl.y + box.height / 2))
    def forbidden(*args):
        raise AssertionError('Hover must not build a text/table snapshot')
    monkeypatch.setattr(win.store, 'text_snapshot', forbidden)
    win.reader_interaction.text_cursor(point)
    assert win.preview_view.viewport().cursor().shape() == Qt.CursorShape.IBeamCursor


def test_drag_preview_does_not_render_or_append_edits(reader_window, monkeypatch):
    win = reader_window
    edit = image_edit()
    candidate = win.ws.pages[0].edited(edit)
    win.store.render_qimage(candidate, 480)
    win.ws.edit_page(0, edit, '插入图片', prepared=candidate)
    win.refresh()
    tools = win.image_tools
    assert tools.select_image(0, dict(id=edit.annotation_id, image_settings=dict(edit.details)))
    previous = dict(tools.settings)
    center = tools.overlay.scenePos()
    tools.drag = dict(kind='move', settings=previous, point=tools.canonical(center))
    def forbidden(*args, **kwargs):
        raise AssertionError('Dragging must only transform the Qt overlay')
    monkeypatch.setattr(win.store, 'render_qimage', forbidden)
    monkeypatch.setattr(win.store, 'image_editor_preview', forbidden)
    for distance in (5, 10, 15):
        tools.update_drag(center + QPointF(distance, 0))
    assert tools.settings['cx'] != previous['cx']
    assert len(win.ws.pages[0].edits) == 1
    tools.clear()
