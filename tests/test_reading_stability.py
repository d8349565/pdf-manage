"""Actual Qt reading frames, using generated pages and isolated settings only."""
import json
from pathlib import Path

import pymupdf
import pytest
from PyQt6.QtCore import QThreadPool
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.ui import MainWindow
from app.readingcache import native_width_matches


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def settle(window, qapp, capture=None):
    timers = (window._reading_timer, window._reading_settle_timer,
              window._preview_timer, window._view_zoom_timer, window._detail_timer,
              window._preparation_timer, window.rendering._background_timer)
    for _ in range(600):
        qapp.processEvents()
        if capture is not None:
            capture()
        if (window.rendering.active is None and not window.rendering.pending
                and not window._reading_cache.busy
                and not any(timer.isActive() for timer in timers)):
            return
        QTest.qWait(10)
    pytest.fail(str(dict(active=window.rendering.active, pending=len(window.rendering.pending),
                         cache_loads=len(window._reading_cache._loads),
                         cache_write=bool(window._reading_cache._writing),
                         cache_pending=len(window._reading_cache._pending),
                         timers=[timer.interval() for timer in timers if timer.isActive()],
                         page=window.ws.preview_index(), cached_pages=len(window._page_images),
                         neighbors=list(window.preview_view.neighbors))))


@pytest.fixture
def reader(tmp_path, qapp, request):
    source = tmp_path / 'generated-reading.pdf'
    with pymupdf.open() as document:
        sizes = getattr(request, 'param', [(300, 400)] * 9)
        for number, (width, height) in enumerate(sizes):
            page = document.new_page(width=width, height=height)
            page.draw_rect(page.rect, color=None, fill=(.96, .97, 1))
            page.insert_text((22, 30), f'Reading page {number + 1}', fontsize=15)
            for line in range(30):
                y = 50 + line * 10
                page.insert_text((22, y), f'Line {line + 1:02} | The reading frame stays steady.', fontsize=7)
                page.draw_line((22, y + 2), (275, y + 2), color=(.65, .7, .75), width=.25)
        document.save(source)
    window = MainWindow()
    window.resize(1100, 740)
    window.act_pages.setChecked(False)
    window.act_tools.setChecked(False)
    window.ws.open_replace(window.store.load(str(source)), str(source))
    window.refresh()
    window.show()
    settle(window, qapp)
    yield window
    window.rendering.close()
    window.ws.reset()
    QThreadPool.globalInstance().waitForDone(10000)
    window.close()
    qapp.processEvents()


def check_frame(window, first, tmp_path, qapp):
    first.save(str(tmp_path / 'first-frame.png'))
    samples = dict(frames=0, changed=0)
    def capture():
        frame = window.preview_view.viewport().grab().toImage()
        samples['frames'] += 1
        if frame != first:
            samples['changed'] += 1
            if samples['changed'] == 1:
                frame.save(str(tmp_path / 'changed-frame.png'))
    settle(window, qapp, capture)
    final = window.preview_view.viewport().grab().toImage()
    final.save(str(tmp_path / 'settled-frame.png'))
    info = dict(page=window.ws.preview_index(), zoom=window._zoom,
                preview_width=window._preview_image.width(),
                detail_width=window.preview_view._detail.pixmap().width(),
                scale=window.preview_view.transform().m11(), samples=samples)
    (tmp_path / 'frame-info.json').write_text(json.dumps(info), encoding='utf-8')
    assert first == final and samples['changed'] == 0, f'The warmed page changed after it was shown: {info}'


def test_warmed_page_does_not_change_after_page_button(reader, tmp_path, qapp):
    assert reader.ws.pages[1].render_key in reader._page_images
    reader.go_to_page(2)
    first = reader.preview_view.viewport().grab().toImage()
    check_frame(reader, first, tmp_path, qapp)


def test_warmed_page_is_drawn_before_the_scroll_update_timer(reader, tmp_path, qapp):
    assert reader.ws.pages[1].render_key in reader._page_images
    reader.preview_view.jump_to_page(1)
    first = reader.preview_view.viewport().grab().toImage()
    check_frame(reader, first, tmp_path, qapp)


@pytest.mark.parametrize('layout', ['spread', 'four'])
def test_warmed_page_group_does_not_change_after_turning(reader, tmp_path, qapp, layout):
    reader.resize(1400, 900)
    reader._set_reading_layout(layout)
    settle(reader, qapp)
    reader.step_page(1)
    first = reader.preview_view.viewport().grab().toImage()
    check_frame(reader, first, tmp_path, qapp)


@pytest.mark.parametrize('reader', [[(300, 400), (520, 360), (300, 800)] * 3], indirect=True)
def test_mixed_page_sizes_are_prepared_for_their_fitted_size(reader, tmp_path, qapp):
    reader.go_to_page(2)
    first = reader.preview_view.viewport().grab().toImage()
    check_frame(reader, first, tmp_path, qapp)


def test_forward_and_backward_reading_keep_every_sampled_frame_stable(reader, tmp_path, qapp):
    for step, number in enumerate((2, 3, 4, 3, 2)):
        assert reader.ws.pages[number - 1].render_key in reader._page_images
        reader.go_to_page(number)
        first = reader.preview_view.viewport().grab().toImage()
        output = tmp_path / f'turn-{step}-{number}'
        output.mkdir()
        check_frame(reader, first, output, qapp)


@pytest.mark.parametrize('reader', [[(300, 400)] * 36], indirect=True)
def test_seen_pages_are_reused_during_fast_scroll_after_memory_eviction(reader, qapp, monkeypatch, tmp_path):
    monkeypatch.setattr('app.ui.READING_CACHE_BYTES', 2 * 1024 * 1024)
    for number in range(1, 37):
        reader.go_to_page(number)
        settle(reader, qapp)
    assert reader.ws.pages[0].render_key not in reader._page_images
    renders = []
    presentations = []
    original = reader.store.render_preview
    def rendered(ref, width):
        renders.append((ref.source_page, width))
        return original(ref, width)
    monkeypatch.setattr(reader.store, 'render_preview', rendered)
    show = reader.preview_view.set_photo
    def presented(pixmap, dpr, page_size=None):
        presentations.append((pixmap.width(), reader._preview_render_width()))
        return show(pixmap, dpr, page_size)
    monkeypatch.setattr(reader.preview_view, 'set_photo', presented)
    for number in (1, 12, 5, 30, 2, 35, 3):
        reader.preview_view.jump_to_page(number - 1)
        reader._reading_scrolled()
        QTest.qWait(35)
    settle(reader, qapp)
    (tmp_path / 'cache-return-metrics.json').write_text(json.dumps(dict(
        pages_read=36, memory_limit=2 * 1024 * 1024, native_renders=len(renders),
        presentations=presentations,
        low_quality_presentations=sum(not native_width_matches(width, target) for width, target in presentations)
    )), encoding='utf-8')
    assert not renders, f'Already read pages were rendered again: {renders}'
    assert presentations and all(native_width_matches(width, target) for width, target in presentations), presentations


def test_final_sharp_region_is_restored_from_disk_after_returning(reader, qapp, monkeypatch):
    reader._reading_cache.detail_limit = 0
    reader._set_zoom(8)
    reader.preview_view.jump_to_page(0)
    settle(reader, qapp)
    assert not reader.preview_view._detail.pixmap().isNull()
    first_page = reader.ws.pages[0].render_key
    assert first_page in reader._reading_cache.regions
    assert all(entry.image is None for entry in reader._reading_cache.regions[first_page].values())
    reader.go_to_page(2)
    settle(reader, qapp)
    renders = []
    original = reader.store.render_region
    def rendered(*args, **kwargs):
        renders.append(args[0].source_page)
        return original(*args, **kwargs)
    monkeypatch.setattr(reader.store, 'render_region', rendered)
    reader.go_to_page(1)
    settle(reader, qapp)
    assert not renders, f'The final sharp region was rendered again: {renders}'
    assert not reader.preview_view._detail.pixmap().isNull()


def test_closing_the_document_removes_its_temporary_reading_images(reader, qapp):
    directory = Path(reader._reading_cache._files.workspace.name)
    assert directory.is_dir() and reader._reading_cache.entries
    reader.close_current_file()
    settle(reader, qapp)
    assert not directory.exists() and not reader._reading_cache.entries


def test_closing_paint_does_not_access_released_sources(reader, qapp):
    reader._set_zoom(.5)
    view = reader.preview_view
    view.centerOn(view.page_rects[0].center().x(), view.page_rects[0].bottom())
    settle(reader, qapp)
    visible = view.mapToScene(view.viewport().rect()).boundingRect()
    assert any(index != view.active_page for index in view.visible_pages(visible))
    reader._closing = True
    reader.rendering.close()
    reader._reading_cache.close()
    reader.store.close_all()
    try:
        reader._show_cached_visible_pages()
    finally:
        reader._closing = False


def test_rotating_a_page_invalidates_its_old_reading_images(reader, qapp):
    page = reader.ws.pages[0]
    entry = reader._reading_cache.page(page.render_key, reader._preview_render_width())
    assert entry is not None and entry.path.exists()
    reader.ws.rotate(90)
    settle(reader, qapp)
    assert reader.ws.pages[0].render_key != page.render_key
    assert reader._reading_cache.page(page.render_key, entry.width) is None
    assert not entry.path.exists()


def test_failed_disk_restore_falls_back_to_rendering_without_getting_stuck(reader, qapp, monkeypatch):
    page = reader.ws.pages[0]
    entry = reader._reading_cache.page(page.render_key, reader._preview_render_width())
    reader.go_to_page(2)
    settle(reader, qapp)
    reader._page_images.clear()
    reader._page_image_bytes = 0
    entry.path.write_bytes(b'corrupt generated cache image')
    rendered = []
    original = reader.store.render_preview
    def render(ref, width):
        rendered.append(ref.source_page)
        return original(ref, width)
    monkeypatch.setattr(reader.store, 'render_preview', render)
    reader.go_to_page(1)
    settle(reader, qapp)
    assert 0 in rendered and not reader.preview_view.photo().isNull()
    assert not entry.path.exists()


def test_available_final_region_is_present_in_the_first_returning_frame(reader, qapp, tmp_path):
    reader._set_zoom(8)
    reader.preview_view.jump_to_page(0)
    settle(reader, qapp)
    reader.go_to_page(2)
    settle(reader, qapp)
    reader.go_to_page(1)
    first = reader.preview_view.viewport().grab().toImage()
    assert not reader.preview_view._detail.pixmap().isNull()
    check_frame(reader, first, tmp_path, qapp)


@pytest.mark.parametrize('reader', [[(300, 400)] * 2, [(300, 400)] * 9], indirect=True)
@pytest.mark.parametrize('zoom_mode', ['page', 'width', 'custom'])
def test_fullscreen_forward_and_returning_pages_have_stable_first_frames(reader, qapp, tmp_path, zoom_mode):
    reader.immersive.fullscreen_action.setChecked(True)
    reader.resize(1920, 1080)
    if zoom_mode == 'custom':
        reader._set_zoom(1.19)
    else:
        reader._set_zoom_mode(zoom_mode)
    settle(reader, qapp)
    turns = (2, 3, 2, 1) if len(reader.ws.pages) > 2 else (2, 1, 2, 1)
    for step, number in enumerate(turns):
        reader.go_to_page(number)
        first = reader.preview_view.viewport().grab().toImage()
        assert native_width_matches(reader._preview_image.width(), reader._preview_render_width())
        output = tmp_path / f'fullscreen-turn-{step}-{number}'
        output.mkdir()
        check_frame(reader, first, output, qapp)
    reader.immersive.fullscreen_action.setChecked(False)
    reader.resize(1100, 740)
    settle(reader, qapp)
    for step, number in enumerate((2, 1)):
        reader.go_to_page(number)
        first = reader.preview_view.viewport().grab().toImage()
        assert native_width_matches(reader._preview_image.width(), reader._preview_render_width())
        output = tmp_path / f'window-return-{step}-{number}'
        output.mkdir()
        check_frame(reader, first, output, qapp)


def test_selection_repaint_matches_full_frame_at_fractional_zoom(qapp):
    from PyQt6.QtCore import QRectF, Qt
    from PyQt6.QtGui import QColor, QImage, QPainterPath, QPen, QPixmap
    from PyQt6.QtWidgets import QGraphicsPathItem
    from app.ui import PreviewView

    if qapp.platformName() != 'offscreen':
        pytest.skip('This test reads the isolated offscreen window backing store')
    view = PreviewView()
    try:
        page_rect = QRectF(0, 0, 425.3, 578.4)
        with pymupdf.open() as doc:
            page = doc.new_page(width=page_rect.width(), height=page_rect.height())
            for y in range(20, 570, 14):
                page.insert_text((18, y), 'Keep each stroke in the same position throughout the selection.', fontsize=10)
            raster = page.get_pixmap(matrix=pymupdf.Matrix(1.72, 1.72), alpha=False)
            image = QImage(raster.samples, raster.width, raster.height, raster.stride, QImage.Format.Format_RGB888).copy()
        view.resize(360, 245)
        view.page_rects = [page_rect]
        view.scene().setSceneRect(page_rect)
        view.set_photo(QPixmap.fromImage(image), 1, (page_rect.width(), page_rect.height()))
        view.scale(1.31, 1.31)
        view.centerOn(175, 177)
        view.show()
        view.centerOn(175, 177)

        def displayed_frame():
            # QWidget.grab() would repaint the widget and conceal partial-update jitter.
            QTest.qWait(25)
            frame = view.screen().grabWindow(view.winId()).toImage()
            assert not frame.isNull()
            return frame

        view.viewport().update()
        original = displayed_frame()
        highlight = QGraphicsPathItem()
        highlight.setZValue(6)
        highlight.setBrush(QColor(20, 149, 135, 70))
        highlight.setPen(QPen(Qt.PenStyle.NoPen))
        view.scene().addItem(highlight)
        for rect in (QRectF(140.2, 122.8, 44.9, 19.1), QRectF(61.7, 118.2, 120.8, 66.3),
                     QRectF(37, 105, 172.75, 76), QRectF(132.4, 120.6, 52, 23)):
            path = QPainterPath()
            path.addRect(rect)
            highlight.setPath(path)
            selected = displayed_frame()
            assert selected != original
            view.viewport().update()
            assert selected == displayed_frame()
        view.scene().removeItem(highlight)
        assert displayed_frame() == original
    finally:
        view.close()


@pytest.mark.parametrize('reader', [[(595, 842)]], indirect=True)
@pytest.mark.parametrize('zoom', [.5, .75, 1.0])
def test_small_zoom_change_replaces_rescaled_cached_text_on_settle(reader, qapp, zoom):
    reader._set_zoom(round(zoom * 1.008, 3))
    settle(reader, qapp)
    old_width = reader._preview_image.width()
    reader._set_zoom(zoom)
    settle(reader, qapp)
    target = reader._preview_render_width()
    assert 1 < old_width - target <= old_width * .01
    assert abs(reader._preview_image.width() - target) <= 1
    assert abs(reader.preview_view.photo().width() - target) <= 1
    assert not reader.ws.dirty
