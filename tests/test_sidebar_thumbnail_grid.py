"""#132 阅读侧栏缩略图：Ctrl+滚轮缩放，栏宽与缩略图大小分离后可多列。"""
from __future__ import annotations

import pytest
import pymupdf
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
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


def _make_pdf(path, pages=8):
    with pymupdf.open() as doc:
        for i in range(pages):
            page = doc.new_page(width=300, height=400)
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


def _prepare_sidebar(window, qapp, tmp_path, *, width=520):
    src = tmp_path / "sidebar-grid.pdf"
    _make_pdf(src)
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


def test_sidebar_list_starts_single_column_while_arrange_wraps(qapp):
    side = PageListView(False)
    arrange = PageListView(True)
    assert side.flow() == QListView.Flow.TopToBottom
    assert not side.isWrapping()
    assert arrange.flow() == QListView.Flow.LeftToRight
    assert arrange.isWrapping()


def test_ctrl_wheel_zooms_sidebar_thumbs_plain_wheel_does_not(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=520)
    before = view.iconSize().width()
    arrange_before = window._arrange_zoom

    _plain_wheel(view, delta=-480)
    qapp.processEvents()
    assert view.iconSize().width() == before
    assert view.verticalScrollBar().value() > 0

    _ctrl_wheel(view, delta=-120)
    qapp.processEvents()
    assert view.iconSize().width() == round(before / ARRANGE_ZOOM_STEP)
    assert view.iconSize().width() < before
    assert window._arrange_zoom == arrange_before


def test_widening_sidebar_keeps_thumb_size_and_adds_columns(window, qapp, tmp_path):
    view = _prepare_sidebar(window, qapp, tmp_path, width=280)
    _ctrl_wheel(view, -480)
    qapp.processEvents()
    thumb = view.iconSize().width()
    assert thumb < window._sidebar_w

    split = window.reader_split
    total = sum(split.sizes()) or 1000
    split.setSizes([560, max(200, total - 560)])
    qapp.processEvents()
    window._fit_thumbs()
    qapp.processEvents()

    assert view.iconSize().width() == thumb
    assert view.isWrapping()
    assert view.flow() == QListView.Flow.LeftToRight
    first = view.visualRect(window.model.index(0))
    second = view.visualRect(window.model.index(1))
    assert first.top() == second.top(), "zoomed-out wide sidebar should place page 2 on the same row"
    wide_cols = max(1, view.viewport().width() // max(1, first.width()))
    assert wide_cols >= 2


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
    assert view.iconSize().width() == THUMB_MIN_W
    assert view.visualRect(window.model.index(0)).top() == view.visualRect(window.model.index(1)).top()
    _ctrl_wheel(view, 120)
    assert view.iconSize().width() > THUMB_MIN_W
    for _ in range(15):
        _ctrl_wheel(view, 120)
    assert view.iconSize().width() == window._sidebar_w
    assert not view.isWrapping()
    _ctrl_wheel(view, -120)
    assert view.iconSize().width() < window._sidebar_w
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
    from PyQt6.QtTest import QTest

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
