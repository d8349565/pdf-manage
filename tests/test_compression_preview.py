"""Exercise the real shared viewport, wheel dispatch and asynchronous PDF previews."""
from pathlib import Path
from time import monotonic, sleep

import pymupdf
import pytest
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QImage, QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.compressionpreview import CompressionPreview
from app.pdfio import PdfStore


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def wait_for(qapp, predicate):
    deadline = monotonic() + 12
    while not predicate() and monotonic() < deadline:
        qapp.processEvents()
        sleep(.01)
    assert predicate()


@pytest.fixture
def preview(qapp, tmp_path, request):
    path = tmp_path / 'generated-comparison.pdf'
    with pymupdf.open() as doc:
        for index in range(8):
            width, height = getattr(request, 'param', (420, 594))
            page = doc.new_page(width=width, height=height)
            page.insert_text((40, 60), f'PAGE {index + 1}  |  Generated comparison', fontsize=18)
            for y in range(100, 550, 35):
                page.insert_text((40, y), 'Sharp text 1234567890 - same location', fontsize=11)
        doc.save(path)
    store = PdfStore()
    refs = store.load(str(path))
    view = CompressionPreview()
    view.resize(1000, 620)
    view.show()
    view.set_documents(store, refs, refs)
    qapp.processEvents()
    yield view, store, refs
    view.shutdown()
    wait_for(qapp, lambda: not view.busy)
    view.close()
    view.deleteLater()
    qapp.processEvents()
    store.close_all()


def wheel(qapp, view, *, right=False, ctrl=False, delta=-120):
    local = QPointF(view.viewport().width() * (.75 if right else .25), view.viewport().height() / 2)
    event = QWheelEvent(local, local, QPoint(), QPoint(0, delta), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.ControlModifier if ctrl else Qt.KeyboardModifier.NoModifier,
                        Qt.ScrollPhase.NoScrollPhase, False)
    qapp.sendEvent(view.viewport(), event)
    qapp.processEvents()


def test_full_page_default_and_wheel_from_either_column_share_one_position(qapp, preview):
    view, _, _ = preview
    wait_for(qapp, lambda: bool(view.images))
    assert view.mode == 'page'
    assert view.horizontalScrollBar().maximum() == 0
    assert view.sizes[0][1] * view.scales[0] <= view.viewport().height() - 44
    for right in (False, True):
        view.verticalScrollBar().setValue(0)
        wheel(qapp, view, right=right)
        assert view.verticalScrollBar().value() > 0
    view.verticalScrollBar().setValue(view.offsets[3])
    assert view.current_page == 3
    assert view.visible_pages()[0] == 3
    key = next(iter(view.images))
    assert view.images[key][0] == view.images[key][1]


def test_ctrl_wheel_zoom_and_drag_keep_same_pair_and_page(qapp, preview):
    view, _, _ = preview
    view.scroll_to_page(2)
    wheel(qapp, view, right=True, ctrl=True, delta=120)
    assert isinstance(view.mode, int) and view.current_page == 2
    view.set_zoom(200)
    qapp.processEvents()
    assert view.horizontalScrollBar().maximum() > 0
    position = QPoint(view.viewport().width() // 4, 180)
    old = view.verticalScrollBar().value()
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=position)
    QTest.mouseMove(view.viewport(), position - QPoint(90, 80))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=position - QPoint(90, 80))
    assert view.horizontalScrollBar().value() >= 80
    assert view.verticalScrollBar().value() >= old + 70
    # One pair render at one scale supplies both columns; there is no independent pan state.
    wait_for(qapp, lambda: view.image_key(view.current_page) in view.images)
    pair = view.images[view.image_key(view.current_page)]
    assert pair[0].size() == pair[1].size()


def test_continuous_scroll_updates_page_and_bounds_cache(qapp, preview):
    view, _, _ = preview
    events = []
    view.page_changed.connect(events.append)
    for index in (0, 2, 4, 6, 7):
        view.scroll_to_page(index)
        wait_for(qapp, lambda: view.image_key(index) in view.images)
        assert view.current_page == index
        assert len(view.images) <= 4
    assert 7 in events
    assert all(image.width() <= 2400 and image.width() * image.height() <= 4_010_000
               for pair in view.images.values() for image in pair)


def test_old_render_cannot_fill_new_document_or_closed_view(qapp, preview):
    view, store, refs = preview
    old = view.image_key(0)
    view.set_documents(store, refs[:2], refs[:2])
    view.pump.stop()
    wait_for(qapp, lambda: not view.busy)
    view.pump.stop()
    image = QImage(40, 50, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.red)
    view.rendered(old, (image, image), '')
    assert old not in view.images
    view.shutdown()
    current = view.image_key(0)
    view.rendered(current, (image, image), '')
    assert current not in view.images


def test_resize_retains_current_page_and_fit_without_horizontal_scroll(qapp, preview):
    view, _, _ = preview
    view.scroll_to_page(5)
    view.resize(850, 500)
    qapp.processEvents()
    assert view.current_page == 5 and view.horizontalScrollBar().maximum() == 0


@pytest.mark.parametrize('preview', [(420, 80)], indirect=True)
def test_many_visible_short_pages_do_not_create_a_render_loop(qapp, preview, monkeypatch):
    from app import compressionpreview
    view, _, _ = preview
    original_render = compressionpreview.render_preview
    calls = []
    def tracked(*args, **kwargs):
        calls.append(1)
        return original_render(*args, **kwargs)
    monkeypatch.setattr(compressionpreview, 'render_preview', tracked)
    visible = view.visible_pages()
    assert len(visible) > 3
    wanted = visible + ([visible[-1] + 1] if visible[-1] + 1 < len(view.pages) else [])
    wait_for(qapp, lambda: not view.busy and all(view.image_key(page) in view.images for page in wanted))
    count = len(calls)
    QTest.qWait(250)
    assert len(calls) == count
    assert len(view.images) <= max(4, len(visible) + 1)


def test_preview_does_not_block_event_loop_and_close_cancels_process(qapp, preview):
    from PyQt6.QtCore import QTimer
    view, _, _ = preview
    ticks = []
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start(5)
    wait_for(qapp, lambda: view.busy)
    view.shutdown()
    wait_for(qapp, lambda: not view.busy)
    timer.stop()
    assert ticks and view.cancel.is_set() and not view.pump.isActive()


def test_dialog_controls_work_at_small_desktop_size(qapp, tmp_path):
    from app.compression import CompressionDialog
    from app.ui import MainWindow
    path = tmp_path / 'dialog.pdf'
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 80), 'First page')
        doc.new_page().insert_text((50, 80), 'Second page')
        doc.save(path)
    window = MainWindow()
    dialog = None
    try:
        window.ws.open_replace(window.store.load(str(path)), str(path))
        dialog = CompressionDialog(window)
        dialog.resize(860, 620)
        dialog.show()
        dialog.prepare()
        wait_for(qapp, lambda: bool(dialog.comparison.images))
        assert dialog.profile.currentData() == 'quality'
        assert dialog.baseline is not dialog.result
        assert dialog.rect().contains(dialog.export.geometry())
        assert dialog.export.isEnabled() and dialog.comparison.viewport().height() >= 260
        QTest.mouseClick(dialog.zoom_in, Qt.MouseButton.LeftButton)
        assert isinstance(dialog.comparison.mode, int)
        dialog.page.setValue(2)
        assert dialog.comparison.current_page == 1
        dialog.comparison.scroll_to_page(0)
        assert dialog.page.value() == 1
        dialog.profile.setCurrentIndex(dialog.profile.findData('custom'))
        assert dialog.advanced.isVisible() and not dialog.export.isEnabled()
        assert not dialog.comparison.pages
    finally:
        if dialog:
            dialog.reject()
            wait_for(qapp, lambda: not dialog.folder._temp._finalizer.alive)
            dialog.deleteLater()
        window.ws.reset()
        window.store.close_all()
        window.close()


def test_auto_preview_target_export_and_reuse(qapp, tmp_path, monkeypatch):
    from io import BytesIO
    import random
    from PIL import Image
    from PyQt6.QtWidgets import QMessageBox
    from app import pdfworker
    from app.compression import CompressionDialog, target_bytes
    from app.pdfio import PdfError
    from app.ui import MainWindow

    assert target_bytes('3') == 3_000_000
    assert target_bytes('1,25') == target_bytes('1.25') == 1_250_000
    for invalid in ('', '0', '-1', '3.', '3.001', 'nan', '1e3', '1,000'):
        assert not target_bytes(invalid)
    source, target = tmp_path / 'scan.pdf', tmp_path / 'upload.pdf'
    stream = BytesIO()
    image = Image.frombytes('RGB', (800, 1000), random.Random(42).randbytes(800 * 1000 * 3))
    image.save(stream, 'JPEG', quality=90)
    with pymupdf.open() as doc:
        page = doc.new_page(width=288, height=360)
        page.insert_image(page.rect, stream=stream.getvalue())
        page.insert_text((35, 62), 'Generated scan')
        doc.new_page().insert_text((10, 20), 'Second page')
        doc.save(source)
    original = source.read_bytes()
    window = MainWindow()
    window.ws.open_replace(window.store.load(str(source)), str(source))
    calls = []
    write_pdf = pdfworker.write_pdf
    def record(*args, **kwargs):
        calls.append(kwargs['options'].compression)
        return write_pdf(*args, **kwargs)
    monkeypatch.setattr(pdfworker, 'write_pdf', record)
    monkeypatch.setattr('app.compression.new_pdf_path', lambda *args: str(target))
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: None)
    dialog = CompressionDialog(window)
    try:
        dialog.show()
        wait_for(qapp, lambda: bool(dialog.comparison.images))
        assert dialog.export.isEnabled() and dialog.result is dialog.lossless
        assert dialog.target_mb.text() == '3'
        dialog.page.setValue(2)
        dialog.target_mb.setFocus()
        dialog.target_mb.selectAll()
        QTest.keyClicks(dialog.target_mb, '0.15')
        assert dialog.by_size.isChecked() and not dialog.export.isEnabled()
        view = dialog.comparison
        wait_for(qapp, lambda: bool(view.pages and view.image_key(1) in view.images))
        assert dialog.page.value() == 2
        assert calls == ['quality', 'target']
        assert dialog.export.isEnabled()
        result = dialog.result
        data = Path(result.path).read_bytes()
        assert len(data) < 150_000 < len(original)
        dialog.by_profile.click()
        assert dialog.result is dialog.lossless
        dialog.by_size.click()
        assert dialog.result is result and dialog.comparison.images
        dialog.save_result()
        assert target.read_bytes() == data and source.read_bytes() == original
        assert calls == ['quality', 'target']
        with pymupdf.open(target) as doc:
            assert len(doc) == 2 and 'Generated scan' in doc[0].get_text()
        with pytest.raises(PdfError):
            window.store.export_compression(result, str(source))
        with pytest.raises(PdfError):
            window.store.export_compression(result, str(target), limit=len(data))
        dialog.target_mb.clear()
        assert not dialog.export.isEnabled() and not dialog.calculate.isEnabled()
        dialog.target_mb.setText('0.01')
        wait_for(qapp, lambda: dialog.result is not None)
        assert not dialog.export.isEnabled() and '未达标' in dialog.summary.text()
        dialog.save_result()
        assert target.read_bytes() == data
        dialog.reject()
        wait_for(qapp, lambda: not dialog.isVisible())
        dialog.deleteLater()
        dialog = CompressionDialog(window)
        assert dialog.by_size.isChecked() and not dialog.by_profile.isChecked()
        assert dialog.target_mb.text() == '0.15'
    finally:
        dialog.reject()
        wait_for(qapp, lambda: not dialog.folder._temp._finalizer.alive)
        dialog.deleteLater()
        window.ws.reset()
        window.store.close_all()
        window.close()


def test_auto_cancel_change_and_close_keep_edited_workspace(qapp, tmp_path):
    from app.compression import CompressionDialog
    from app.ui import MainWindow
    path = tmp_path / 'rotated.pdf'
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 80), 'Original')
        doc.save(path)
    window = MainWindow()
    pages = window.store.load(str(path))
    window.ws.open_replace(pages, str(path))
    window.ws.pages = [pages[0].rotated(90)]
    dialog = CompressionDialog(window)
    try:
        dialog.show()
        wait_for(qapp, lambda: dialog._worker is not None)
        dialog.cancel.click()
        wait_for(qapp, lambda: dialog._worker is None)
        assert '取消' in dialog.summary.text() and not dialog.export.isEnabled()
        dialog.by_size.click()
        wait_for(qapp, lambda: dialog.export.isEnabled())
        with pymupdf.open(dialog.result.path) as doc:
            assert doc[0].rotation == 90
        dialog.profile.setCurrentIndex(dialog.profile.findData('balanced'))
        wait_for(qapp, lambda: dialog._worker is not None)
        dialog.by_size.click()
        wait_for(qapp, lambda: dialog.export.isEnabled())
        assert dialog.by_size.isChecked() and dialog.result in (dialog.baseline, dialog.lossless)
        dialog.by_profile.click()
        wait_for(qapp, lambda: dialog._worker is not None)
        dialog.reject()
        wait_for(qapp, lambda: not dialog.isVisible())
        assert not Path(dialog.folder.name).exists()
        assert window.ws.dirty and window.ws.pages[0].rotation == 90
        assert set(window.store._sources) == window.ws.live_sources()
    finally:
        if dialog.isVisible():
            dialog.reject()
            wait_for(qapp, lambda: not dialog.isVisible())
        dialog.deleteLater()
        window.ws.reset()
        window.store.close_all()
        window.close()


def test_custom_compression_uses_and_remembers_the_numbers_typed(qapp, tmp_path, monkeypatch):
    from app.compression import CompressionDialog
    from app.ui import MainWindow
    from PyQt6.QtWidgets import QMessageBox
    source, target = tmp_path / 'custom.pdf', tmp_path / 'export.pdf'
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 80), 'Custom settings')
        doc.save(source)
    window = MainWindow()
    window.ws.open_replace(window.store.load(str(source)), str(source))
    used = []
    write_pdf = window._write_pdf

    def record_write(*args, **kwargs):
        options = kwargs.get('options')
        if options and options.compression == 'custom':
            used.append((options.compression_dpi, options.compression_quality))
        return write_pdf(*args, **kwargs)

    monkeypatch.setattr(window, '_write_pdf', record_write)
    monkeypatch.setattr('app.compression.new_pdf_path', lambda *args: str(target))
    monkeypatch.setattr(QMessageBox, 'question', lambda *args: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: None)
    dialog = CompressionDialog(window)
    try:
        dialog.show()
        dialog.profile.setCurrentIndex(dialog.profile.findData('custom'))
        for field, text in ((dialog.dpi, '720'), (dialog.quality, '95')):
            field.setFocus()
            field.selectAll()
            QTest.keyClicks(field, text)
            QTest.keyClick(field, Qt.Key.Key_Tab)
        assert dialog.dpi.text() == '720'
        assert not dialog.calculate.isEnabled() and not dialog.export.isEnabled()
        dialog.prepare()
        assert dialog.baseline is None

        dialog.dpi.setFocus()
        dialog.dpi.selectAll()
        QTest.keyClicks(dialog.dpi, '450')
        for field in (dialog.dpi, dialog.quality):
            position = QPointF(field.rect().center())
            event = QWheelEvent(position, position, QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
            qapp.sendEvent(field, event)
        QTest.mouseClick(dialog.calculate, Qt.MouseButton.LeftButton)
        assert used == [(450, 95)] and dialog.export.isEnabled()
        QTest.mouseClick(dialog.export, Qt.MouseButton.LeftButton)
        with pymupdf.open(target) as exported:
            assert 'Custom settings' in exported[0].get_text()
        dialog.quality.setFocus()
        dialog.quality.selectAll()
        QTest.keyClicks(dialog.quality, '101')
        assert not dialog.export.isEnabled() and not dialog.calculate.isEnabled()
        QTest.keyClick(dialog.quality, Qt.Key.Key_Tab)
        assert dialog.quality.text() == '101'
        dialog.reject()
        wait_for(qapp, lambda: not dialog.isVisible())
        dialog.deleteLater()

        dialog = CompressionDialog(window)
        assert dialog.profile.currentData() == 'quality'
        dialog.profile.setCurrentIndex(dialog.profile.findData('custom'))
        assert (dialog.dpi.value(), dialog.quality.value()) == (450, 95)
    finally:
        dialog.reject()
        wait_for(qapp, lambda: not dialog.folder._temp._finalizer.alive)
        dialog.deleteLater()
        window.ws.reset()
        window.store.close_all()
        window.close()


def test_high_zoom_renders_viewport_detail_tile_beyond_whole_page_cap(qapp, tmp_path):
    path = tmp_path / 'wide-highres.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page(width=720, height=432)
        page.insert_text((36, 60), 'Sharp 400% Detail Check 12345', fontsize=10)
        doc.save(path)
    store = PdfStore()
    refs = store.load(str(path))
    view = CompressionPreview()
    view.resize(960, 600)
    view.show()
    view.set_documents(store, refs, refs)
    view.set_zoom(400)
    qapp.processEvents()
    try:
        wait_for(qapp, lambda: bool(view.images) and bool(view.detail_tiles) and not view.busy)
        (tile_uv, tile_pair) = next(iter(view.detail_tiles.values()))
        u0, v0, u1, v1 = tile_uv
        assert 0.0 <= u0 < u1 < 1.0 and 0.0 <= v0 < v1 < 1.0
        assert tile_pair[0].size() == tile_pair[1].size()
        effective_width = tile_pair[0].width() / (u1 - u0)
        assert effective_width > 3000
    finally:
        view.shutdown()
        wait_for(qapp, lambda: not view.busy)
        view.close()
        view.deleteLater()
        qapp.processEvents()
        store.close_all()


@pytest.mark.parametrize('rotation', [0, 90, 180, 270])
def test_clipped_preview_respects_page_rotation(tmp_path, rotation):
    from dataclasses import replace
    from app.pdfworker import render_preview

    path = tmp_path / f'rot-{rotation}.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=600)
        page.draw_rect(pymupdf.Rect(0, 0, 200, 300), fill=(1, 0, 0), color=None)
        page.draw_rect(pymupdf.Rect(200, 0, 400, 300), fill=(0, 1, 0), color=None)
        page.draw_rect(pymupdf.Rect(0, 300, 200, 600), fill=(0, 0, 1), color=None)
        page.draw_rect(pymupdf.Rect(200, 300, 400, 600), fill=(1, 1, 0), color=None)
        doc.save(path)
    store = PdfStore()
    try:
        ref = replace(store.load(str(path))[0], rotation=rotation)
        full = render_preview([ref], [''], None, width=600)[0]
        tile = render_preview([ref], [''], None, clip=(0.5, 0.0, 1.0, 0.5), scale=3.0)[0]
        full_center = full.pixelColor(int(full.width() * 0.75), int(full.height() * 0.25))
        tile_center = tile.pixelColor(tile.width() // 2, tile.height() // 2)
        assert full_center == tile_center
    finally:
        store.close_all()
