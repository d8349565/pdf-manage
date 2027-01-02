"""#132 阅读侧栏缩略图：Ctrl+滚轮缩放，栏宽与缩略图大小分离后可多列。"""
from __future__ import annotations

import pytest
import pymupdf
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QListView

from app.ui import ARRANGE_ZOOM_STEP, MainWindow, PageListView, THUMB_MIN_W


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp):
    win = MainWindow()
    win.resize(1200, 900)
    win.show()
    qapp.processEvents()
    yield win
    win.ws.reset()
    win.close()
    qapp.processEvents()


def _make_pdf(path, pages=8, size=(300, 400)):
    with pymupdf.open() as doc:
        for i in range(pages):
            page = doc.new_page(width=size[0], height=size[1])
            page.insert_text((40, 80), f"Page {i + 1}")
        doc.save(path)


def _ctrl_wheel(view, delta=120):
    event = QWheelEvent(
        QPointF(20, 20),
        QPointF(20, 20),
        QPoint(0, 0),
        QPoint(0, delta),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.ControlModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    view.wheelEvent(event)


def _plain_wheel(view, delta=120):
    event = QWheelEvent(
        QPointF(20, 20),
        QPointF(20, 20),
        QPoint(0, 0),
        QPoint(0, delta),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    view.wheelEvent(event)


def _prepare_sidebar(window, qapp, tmp_path, *, width=520, pages=8, size=(300, 400)):
    src = tmp_path / "sidebar-grid.pdf"
    _make_pdf(src, pages, size)
    assert window._load_one(str(src))
    window.immersive.auto_action.setChecked(False)
    window.act_pages.setChecked(True)
    window.refresh()
    window.resize(1400, 1000)
    qapp.processEvents()
    split = window.reader_split
    total = sum(split.sizes()) or 1000
    split.setSizes([width, max(200, total - width)])
    qapp.processEvents()
    window._fit_thumbs()
    qapp.processEvents()
    return window.left_view


def _first_row(view):
    rects = [view.visualRect(view.model().index(i)) for i in range(view.model().rowCount())]
    return [rect for rect in rects if rect.top() == rects[0].top()]


def _assert_filled_row(view):
    row = _first_row(view)
    right = view.viewport().width() - row[-1].right() - 1
    assert abs(row[0].left() - right) <= 1
    assert max(rect.width() for rect in row) - min(rect.width() for rect in row) <= 1
    assert view.horizontalScrollBar().maximum() == 0
    return len(row)


def test_sidebar_list_starts_single_column_while_arrange_wraps(qapp):
    side = PageListView(False)
    arrange = PageListView(True)
    assert side.flow() == QListView.Flow.TopToBottom
    assert not side.isWrapping()
    assert arrange.flow() == QListView.Flow.LeftToRight
    assert arrange.isWrapping()


def test_narrow_sidebar_zooms_one_column_and_centers_cards(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=166)
    full = view.iconSize().width()
    assert full > THUMB_MIN_W
    _ctrl_wheel(view, -120)
    qapp.processEvents()
    width = view.iconSize().width()
    assert THUMB_MIN_W <= width < full
    assert not view.isWrapping()
    rect = view.visualRect(window.model.index(0))
    card = view.itemDelegate().card_rect(rect)
    assert abs(card.center().x() - view.viewport().rect().center().x()) <= 1
    assert card.width() < rect.width() - 6
    _ctrl_wheel(view)
    qapp.processEvents()
    assert abs(view.iconSize().width() - full) <= 1


def test_ctrl_wheel_zooms_sidebar_thumbs_plain_wheel_does_not(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=520)
    before = view.iconSize().width()
    columns = _assert_filled_row(view)
    arrange_before = window._arrange_zoom

    _plain_wheel(view, delta=-480)
    qapp.processEvents()
    assert view.iconSize().width() == before
    assert view.verticalScrollBar().value() > 0

    _ctrl_wheel(view, delta=-120)
    qapp.processEvents()
    assert _assert_filled_row(view) == columns + 1
    assert view.iconSize().width() < before
    assert window._arrange_zoom == arrange_before


def test_widening_sidebar_fills_rows_without_overwriting_preference(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=280)
    _ctrl_wheel(view, -480)
    qapp.processEvents()
    columns = _assert_filled_row(view)
    preferred = window._sidebar_thumb_w

    split = window.reader_split
    total = sum(split.sizes()) or 1000
    split.setSizes([560, max(200, total - 560)])
    qapp.processEvents()
    window._fit_thumbs()
    qapp.processEvents()

    assert window._sidebar_thumb_w == preferred
    assert view.iconSize().width() == preferred
    assert view.isWrapping()
    assert view.flow() == QListView.Flow.LeftToRight
    assert _assert_filled_row(view) > columns


def test_sidebar_grid_equal_gaps_and_zoom_from_outer_margin(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=420, size=(595, 842))
    window._sidebar_thumb_w = 150
    window._apply_thumb_size()
    qapp.processEvents()

    def card_width():
        assert _assert_filled_row(view) == 2
        delegate = view.itemDelegate()
        first, second, below = (
            delegate.card_rect(view.visualRect(window.model.index(i))) for i in range(3)
        )
        assert second.left() - first.right() == below.top() - first.bottom() - delegate.label_height
        return first.width()

    def wheel_over_margin(modifiers):
        pos = QPoint(1, 30)
        assert not view.viewport().geometry().contains(pos)
        event = QWheelEvent(
            QPointF(pos), QPointF(view.mapToGlobal(pos)), QPoint(), QPoint(0, -120),
            Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False,
        )
        qapp.sendEvent(view, event)
        qapp.processEvents()

    before = card_width()
    wheel_over_margin(Qt.KeyboardModifier.NoModifier)
    assert view.verticalScrollBar().value() > 0
    assert card_width() == before
    # 同为两列时，鼠标停在视口外的留白处也能缩放。
    wheel_over_margin(Qt.KeyboardModifier.ControlModifier)
    assert card_width() < before
    _ctrl_wheel(view)
    qapp.processEvents()
    assert card_width() == before


def test_sidebar_grid_keeps_label_below_preview_across_rotation(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=478, pages=3, size=(842, 595))
    window._sidebar_thumb_w = 88
    window._apply_thumb_size()
    qapp.processEvents()
    assert _assert_filled_row(view) == 3
    delegate = view.itemDelegate()
    first, second = _first_row(view)[:2]
    frame = delegate.card_rect(second)
    assert frame.width() > frame.height()
    assert frame.left() - delegate.card_rect(first).right() - 1 == view.spacing() + 2 * delegate.inset
    assert second.bottom() - frame.bottom() == delegate.inset + delegate.label_height
    label = QPoint(frame.center().x(), frame.bottom() + delegate.label_height // 2)
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=label)
    assert window.ws.preview_index() == 1
    assert not window.ws.dirty

    window.rotate(90)
    window.refresh()
    qapp.processEvents()
    portrait = view.visualRect(window.model.index(1))
    portrait_frame = delegate.card_rect(portrait)
    assert portrait.bottom() - portrait_frame.bottom() == delegate.inset + delegate.label_height
    portrait_label = QPoint(portrait_frame.center().x(), portrait_frame.bottom() + delegate.label_height // 2)
    assert view.indexAt(portrait_label).row() == 1
    assert delegate.card_rect(view.visualRect(window.model.index(0))) == delegate.card_rect(first)


def test_five_landscape_pages_fill_three_columns_and_align_last_row(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=361, pages=5, size=(620, 400))
    _ctrl_wheel(view, -1440)
    qapp.processEvents()
    assert _assert_filled_row(view) == 3
    for i in (0, 1):
        first = view.visualRect(window.model.index(i))
        last = view.visualRect(window.model.index(i + 3))
        assert (last.left(), last.right()) == (first.left(), first.right())
        assert last.top() > first.bottom()
    for delta, count in ((240, 2), (240, 1), (-240, 2), (-240, 3)):
        _ctrl_wheel(view, delta)
        qapp.processEvents()
        assert _assert_filled_row(view) == count
    assert not window.ws.dirty


def test_splitter_drag_reflows_while_held_then_keeps_the_same_cards(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=324, pages=5, size=(620, 400))
    split = window.reader_split
    handle = split.handle(1)
    center = handle.rect().center()
    window.go_to_page(2)
    view.scrollToTop()
    QTest.qWait(160)
    assert _assert_filled_row(view) == 1
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
    try:
        for width in (420, 624, 350, 624):
            target = handle.mapFrom(split, QPoint(width + center.x(), center.y()))
            QTest.mouseMove(handle, target)
            QTest.qWait(65)
            assert split.sizes()[0] == width and window.immersive._resizing
            assert _assert_filled_row(view) == (2 if width == 624 else 1)
        held = [view.visualRect(window.model.index(i)) for i in range(5)]
    finally:
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=center)
    QTest.qWait(150)
    assert not window.immersive._resizing
    assert [view.visualRect(window.model.index(i)) for i in range(5)] == held
    assert window.ws.preview_index() == 1 and not window.ws.dirty


def test_splitter_reuses_loaded_page_until_release(window, qapp, tmp_path, monkeypatch):
    # 用户选择的大缩略图暂时受栏宽限制，拉宽后才需要更高分辨率。
    view = _prepare_sidebar(window, qapp, tmp_path, width=300, pages=1, size=(620, 400))
    window._sidebar_thumb_w = 500
    window._apply_thumb_size()
    model = window.model
    key = model._thumb_key(window.ws.pages[0])
    for _ in range(100):
        if key in model.thumbs:
            break
        QTest.qWait(10)
    assert key in model.thumbs
    requests = []
    request = window.rendering.request

    def record(page, width, job_key, signals, *args, **kwargs):
        if signals is model.signals:
            requests.append(width)
        return request(page, width, job_key, signals, *args, **kwargs)

    monkeypatch.setattr(window.rendering, 'request', record)
    split = window.reader_split
    handle = split.handle(1)
    center = handle.rect().center()
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
    try:
        for width in (460, 530, 600):
            QTest.mouseMove(handle, handle.mapFrom(split, QPoint(width + center.x(), center.y())))
            QTest.qWait(60)
            assert _assert_filled_row(view) == 1
        assert not requests
    finally:
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=center)
    QTest.qWait(160)
    assert view.iconSize().width() == 500
    assert requests == [model._thumb_render_width(window.ws.pages[0])]


def test_dragging_inward_does_not_flicker_between_column_counts(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=324, pages=5, size=(620, 400))
    _ctrl_wheel(view, -120)
    qapp.processEvents()
    split = window.reader_split
    handle = split.handle(1)
    center = handle.rect().center()
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
    try:
        QTest.mouseMove(handle, handle.mapFrom(split, QPoint(624 + center.x(), center.y())))
        QTest.qWait(80)
        assert _assert_filled_row(view) == 2
        for width in range(620, 539, -4):
            QTest.mouseMove(handle, handle.mapFrom(split, QPoint(width + center.x(), center.y())))
            QTest.qWait(4)
            # 这段宽度足够放两列，不能先用上一次的卡片宽度挤掉第二列。
            assert len(_first_row(view)) == 2
        QTest.qWait(60)
        assert _assert_filled_row(view) == 2
    finally:
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=center)


def test_arrange_ctrl_wheel_zoom_still_independent(window, qapp, tmp_path):
    _prepare_sidebar(window, qapp, tmp_path, width=400)
    window.set_work_mode(1)
    qapp.processEvents()
    window._ensure_arrange()
    before_sidebar = window.left_view.iconSize()
    before_arrange = window._arrange_zoom
    before_icon = window.arrange_view.iconSize().width()

    _ctrl_wheel(window.arrange_view, delta=120)
    qapp.processEvents()
    assert window._arrange_zoom == pytest.approx(before_arrange * ARRANGE_ZOOM_STEP)
    assert window.arrange_view.iconSize().width() > before_icon
    assert window.left_view.iconSize() == before_sidebar


def test_default_sidebar_reaches_two_columns_and_reverses_at_limits(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=300)
    assert not view.isWrapping()
    for _ in range(15):
        _ctrl_wheel(view, -120)
    qapp.processEvents()
    smallest = view.iconSize().width()
    assert smallest >= THUMB_MIN_W
    columns = _assert_filled_row(view)
    assert columns >= 2
    _ctrl_wheel(view, 120)
    qapp.processEvents()
    assert view.iconSize().width() > smallest
    assert _assert_filled_row(view) == columns - 1
    for _ in range(15):
        _ctrl_wheel(view, 120)
    assert view.iconSize().width() == window._sidebar_w
    assert not view.isWrapping()
    _ctrl_wheel(view, -120)
    qapp.processEvents()
    assert _assert_filled_row(view) == 1
    assert view.iconSize().width() < window._sidebar_w
    _ctrl_wheel(view, -480)
    qapp.processEvents()
    assert _assert_filled_row(view) >= 2
    assert not window.ws.dirty


def test_sidebar_size_survives_tabs_restart_and_reset(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=300)
    _ctrl_wheel(view, -600)
    first = view.iconSize().width()
    other = tmp_path / "second.pdf"
    _make_pdf(other)
    assert window.open_files_in_tabs([str(other)])
    qapp.processEvents()
    assert view.iconSize().width() == first
    _ctrl_wheel(view, 120)
    second = view.iconSize().width()
    assert second > first
    window.step_tab(-1)
    assert view.iconSize().width() == first
    window._window_settings.sync()
    reopened = MainWindow()
    try:
        reopened.show()
        qapp.processEvents()
        assert reopened._load_one(str(other))
        reopened.immersive.auto_action.setChecked(False)
        reopened.act_pages.setChecked(True)
        qapp.processEvents()
        reopened._fit_thumbs()
        assert reopened.left_view.iconSize().width() == second
    finally:
        reopened.ws.reset()
        reopened.close()
    window.reset_ui_preferences()
    window.step_tab(1)
    window.immersive.reveal()
    qapp.processEvents()
    assert view.iconSize().width() == window._sidebar_w
    assert not view.isWrapping()


def test_sidebar_grid_click_and_gap_drop_match_visible_cards(window, qapp, tmp_path):
    from PyQt6.QtGui import QDragMoveEvent, QDropEvent

    view = _prepare_sidebar(window, qapp, tmp_path, width=400)
    _ctrl_wheel(view, -600)
    qapp.processEvents()
    first, second = (view.visualRect(window.model.index(i)) for i in (0, 1))
    assert first.top() == second.top()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=second.center())
    assert window.ws.preview_index() == 1
    gap = QPoint((first.right() + second.left()) // 2, first.center().y())
    assert view._gap_at(gap) == 1
    mime = window.model.mimeData([window.model.index(3)])
    args = (Qt.DropAction.MoveAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    move = QDragMoveEvent(gap, *args)
    view.dragMoveEvent(move)
    assert move.isAccepted() and view._drop_row == 1 and not view._drop_after
    start, _ = view._arrange_insertion_line(view._highlight_rect, False)
    assert abs(start.x() - gap.x()) <= 1
    drop = QDropEvent(QPointF(gap), *args)
    view.dropEvent(drop)
    assert drop.isAccepted()
    assert [page.source_page for page in window.ws.pages] == [0, 3, 1, 2, 4, 5, 6, 7]
    window.ws.undo_stack.undo()
    assert [page.source_page for page in window.ws.pages] == list(range(8))
