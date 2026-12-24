"""Issue #121: invalid markup input must not open a blocking modal dialog."""
import pymupdf as p
import pytest
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox

from app.pdfio import PdfError
from test_review_ui import qapp, reader, settle  # noqa: F401  (fixtures)

NO_TEXT = "选区没有文字层；扫描图片或已转为线条的工程图纸可用画笔、文本框或便签标注。"
NO_RANGE = "请拖出一个有效的标注范围。"


class Modals:
    def __init__(self):
        self.calls = []

    def __call__(self, parent, title, text, *args, **kwargs):
        self.calls.append((title, text))
        return QMessageBox.StandardButton.Ok


class TopLevelModals:
    """Count real modal dialogs that become visible (e.g. dialog.exec())."""

    def __init__(self, qapp):
        self.qapp = qapp
        self.seen = []

    def check(self):
        for widget in self.qapp.topLevelWidgets():
            if isinstance(widget, QMessageBox) and widget.isVisible() and widget not in self.seen:
                self.seen.append(widget)


@pytest.fixture
def modals(monkeypatch):
    recorder = Modals()
    monkeypatch.setattr(QMessageBox, "information", staticmethod(recorder))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(recorder))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(recorder))
    return recorder


def setup_tool(win, qapp, kind):
    win.open_annotation_tools()
    tools = win.annotation_tools
    tools.tool.setCurrentIndex(tools.tool.findData(kind))
    settle(qapp)
    win._apply_view_zoom()
    settle(qapp)
    return tools


def page_point(win, x, y):
    view = win.preview_view
    return view.mapFromScene(view.page_rects[0].topLeft() + QPointF(x, y))


def click(win, qapp, x, y):
    QTest.mouseClick(win.preview_view.viewport(), Qt.MouseButton.LeftButton, pos=page_point(win, x, y))
    settle(qapp)


def drag(win, qapp, x1, y1, x2, y2):
    view = win.preview_view
    a, b = page_point(win, x1, y1), page_point(win, x2, y2)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=a)
    QTest.mouseMove(view.viewport(), b)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=b)
    settle(qapp)


def annot_count(win):
    return len(win.ws.pages[0].edits)


INVALID = {
    "highlight": (NO_TEXT, [(300, 500, None, None), (250, 450, 420, 560)]),
    "underline": (NO_TEXT, [(300, 500, None, None), (250, 450, 420, 560)]),
    "rect": (NO_RANGE, [(300, 500, None, None), (300, 500, 420, 500)]),
    "ellipse": (NO_RANGE, [(300, 500, None, None), (300, 500, 300, 620)]),
}


@pytest.mark.parametrize("kind", list(INVALID))
def test_invalid_markup_input_uses_feedback_not_modal(reader, qapp, modals, kind):
    reason, actions = INVALID[kind]
    tools = setup_tool(reader, qapp, kind)
    before = annot_count(reader)
    visible = TopLevelModals(qapp)
    for _ in range(3):  # consecutive failures must never block
        for x1, y1, x2, y2 in actions:
            if x2 is None:
                click(reader, qapp, x1, y1)
            else:
                drag(reader, qapp, x1, y1, x2, y2)
            visible.check()
            assert modals.calls == [], modals.calls
            assert tools.feedback.text() == reason
            assert reader.statusBar().currentMessage() == reason
            assert tools.tool.currentData() == kind
    assert visible.seen == []
    assert annot_count(reader) == before


@pytest.mark.parametrize("kind, action", [
    ("highlight", (50, 70, 260, 95)),
    ("underline", (50, 70, 260, 95)),
    ("rect", (250, 450, 420, 560)),
    ("ellipse", (250, 450, 420, 560)),
])
def test_valid_markup_still_applies_after_invalid_attempts(reader, qapp, modals, kind, action):
    tools = setup_tool(reader, qapp, kind)
    click(reader, qapp, 300, 500)
    before = annot_count(reader)
    drag(reader, qapp, *action)
    assert modals.calls == []
    assert annot_count(reader) == before + 1
    assert reader.ws.pages[0].edits[-1].kind == kind


def test_real_failure_while_marking_still_shows_modal(reader, qapp, modals, monkeypatch):
    tools = setup_tool(reader, qapp, "rect")

    def broken(*args, **kwargs):
        raise PdfError("页面数据损坏，无法渲染。")

    monkeypatch.setattr(reader.store, "render_qimage", broken)
    drag(reader, qapp, 250, 450, 420, 560)
    assert [text for _, text in modals.calls] == ["页面数据损坏，无法渲染。"]
    assert modals.calls[0][0] == "本次操作未应用"


@pytest.mark.parametrize("kind, reason", [
    ("arrow", "请拖动绘制箭头。"),
    ("mosaic", "请拖出一个马赛克区域，不能只点击页面。"),
])
def test_other_tools_keep_their_modal_prompt(reader, qapp, modals, kind, reason):
    setup_tool(reader, qapp, kind)
    click(reader, qapp, 300, 500)
    assert [text for _, text in modals.calls] == [reason]
