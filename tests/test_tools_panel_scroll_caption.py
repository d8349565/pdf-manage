"""工具面板「已选第 N 页」在滚轮翻页后应跟随当前页。"""
import pymupdf
import pytest
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.i18n import tr
from app.ui import MainWindow
from test_reading_stability import settle


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def _wheel(view, dy=-40):
    pos = view.viewport().rect().center()
    event = QWheelEvent(QPointF(pos), QPointF(view.viewport().mapToGlobal(pos)), QPoint(0, dy), QPoint(0, dy * 3),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(view.viewport(), event)
    QTest.qWait(150)


def _wheel_until_page(window, target, dy=-40):
    for _ in range(60):
        if window.page_number.value() == target:
            return
        _wheel(window.preview_view, dy)
    pytest.fail(f'wheel did not reach page {target}; at {window.page_number.value()}')


@pytest.fixture
def tools_window(qapp, tmp_path):
    path = tmp_path / 'tools-scroll.pdf'
    with pymupdf.open() as doc:
        for i in range(8):
            doc.new_page().insert_text((50, 120), f'Page {i + 1} text', fontsize=12)
        doc.save(path)
    window = MainWindow()
    window.resize(1200, 900)
    window.show()
    try:
        assert window.open_files_in_tabs([str(path)])
        settle(window, qapp)
        window.act_tools.setChecked(True)
        QTest.qWait(150)
        assert window.tools_panel.isVisible() and window._tools_ready
        yield window
    finally:
        window.close()
        window.deleteLater()


def test_tools_panel_selected_page_follows_wheel_scroll(tools_window, qapp):
    window = tools_window
    assert window.page_number.value() == 1
    assert window.tool_selection.text() == tr('已选第 {p0} 页', p0='1')
    for target in (2, 3):
        _wheel_until_page(window, target)
        settle(window, qapp)
        assert window.tools_panel.isVisible()
        assert sorted(window.ws.selected) == [target - 1]
        assert window.tool_selection.text() == tr('已选第 {p0} 页', p0=str(target))
    _wheel_until_page(window, 1, dy=40)
    settle(window, qapp)
    assert window.tool_selection.text() == tr('已选第 {p0} 页', p0='1')


def test_tools_panel_multi_selection_caption_unchanged_by_wheel_scroll(tools_window, qapp):
    window = tools_window
    window.ws.set_selection([1, 2, 3], 2)
    window._sync_selection()
    window._sync_controls()
    QTest.qWait(100)
    assert window.tool_selection.text() == tr('已选 {p0} 页', p0='3')
    for _ in range(8):
        _wheel(window.preview_view)
    settle(window, qapp)
    assert sorted(window.ws.selected) == [1, 2, 3]
    assert window.tool_selection.text() == tr('已选 {p0} 页', p0='3')

    window.select_all_pages()
    QTest.qWait(100)
    assert window.tool_selection.text() == tr('已选全部 {p0} 页', p0='8')
    for _ in range(8):
        _wheel(window.preview_view, 40)
    settle(window, qapp)
    assert window.ws.select_all
    assert window.tool_selection.text() == tr('已选全部 {p0} 页', p0='8')


def test_lightweight_refresh_preserves_read_only_reason(tools_window, monkeypatch):
    window = tools_window
    original = window.store.operation_reason
    calls = []

    def reason(pages, operation):
        if operation == 'modify':
            calls.append(operation)
            return 'Read-only document'
        return original(pages, operation)

    monkeypatch.setattr(window.store, 'operation_reason', reason)
    window._sync_controls()
    calls.clear()
    window.ws.select_index(1)
    window._update_preview(lightweight=True)
    assert window.tool_selection.text() == 'Read-only document'
    assert not calls
