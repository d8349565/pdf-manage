"""Issue #121: invalid markup input must not open a blocking modal dialog."""
import pytest
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox

from app.pdfio import PdfError
from test_review_ui import qapp, reader, settle  # noqa: F401  (fixtures)

NO_TEXT = "未选中文字，请拖动框选文字。"
NO_RANGE = "请拖动绘制图形。"


class Modals:
    def __init__(self):
        self.calls = []

    def __call__(self, parent, title, text, *args, **kwargs):
        self.calls.append((title, text))
        return QMessageBox.StandardButton.Ok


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
    "replace": ("这里没有可直接修改的文字。扫描件可用「转换 → PDF 转 Word」编辑，或用「文本框」添加说明。",
                [(300, 500, None, None), (250, 450, 420, 560)]),
    "highlight": (NO_TEXT, [(300, 500, None, None), (250, 450, 420, 560)]),
    "underline": (NO_TEXT, [(300, 500, None, None), (250, 450, 420, 560)]),
    "rect": (NO_RANGE, [(300, 500, None, None), (300, 500, 420, 500)]),
    "ellipse": (NO_RANGE, [(300, 500, None, None), (300, 500, 300, 620)]),
}


@pytest.mark.parametrize("kind", list(INVALID))
def test_invalid_markup_input_uses_feedback_not_modal(reader, qapp, modals, kind, monkeypatch):
    reason, actions = INVALID[kind]
    tools = setup_tool(reader, qapp, kind)
    before = annot_count(reader)
    calls = []
    show = tools._set_feedback

    def record(text):
        calls.append(text)
        show(text)

    monkeypatch.setattr(tools, "_set_feedback", record)
    for _ in range(2):
        for x1, y1, x2, y2 in actions:
            if x2 is None:
                click(reader, qapp, x1, y1)
            else:
                drag(reader, qapp, x1, y1, x2, y2)
            assert modals.calls == [], modals.calls
            assert tools.feedback.text() == reason
            assert reader.statusBar().currentMessage() == reason
            assert tools.tool.currentData() == kind
    assert calls == [reason]
    assert annot_count(reader) == before


def test_multiline_selection_allows_retry_without_a_dialog(reader, qapp, modals):
    tools = setup_tool(reader, qapp, "replace")
    for _ in range(2):
        drag(reader, qapp, 45, 55, 300, 178)
        assert "仅支持一行横排可见文字" in reader.statusBar().currentMessage()
        assert not getattr(tools, "_inline_replace", None)
        assert not reader.ws.dirty and not modals.calls
    click(reader, qapp, 60, 84)
    assert tools._inline_replace["original"] == "附件一：系统技术规格"
    assert not modals.calls


def test_multiline_over_background_image_does_not_mask_single_line_safety_check(reader, qapp, tmp_path, modals):
    import pymupdf as p

    source = tmp_path / 'background.pdf'
    with p.open() as doc:
        page = doc.new_page()
        bg = p.Pixmap(p.csRGB, p.IRect(0, 0, 8, 8), False)
        bg.clear_with(245)
        page.insert_image(page.rect, pixmap=bg, keep_proportion=False)
        page.insert_text((50, 90), 'First line', fontsize=18)
        page.insert_text((50, 160), 'Second line', fontsize=18)
        doc.save(source)
    reader.open_files_in_tabs([str(source)])
    tools = setup_tool(reader, qapp, 'replace')
    for _ in range(2):
        drag(reader, qapp, 40, 55, 200, 180)
        assert '仅支持一行横排可见文字' in reader.statusBar().currentMessage()
        assert not modals.calls
    click(reader, qapp, 60, 84)
    assert len(modals.calls) == 1 and '与图片重叠' in modals.calls[0][1]
    assert not reader.ws.dirty and not getattr(tools, '_inline_replace', None)


def test_replacement_source_failure_still_shows_modal(reader, qapp, modals, monkeypatch):
    setup_tool(reader, qapp, "replace")

    def broken(*args):
        raise ValueError("选区与表单重叠，不能安全修改。")

    monkeypatch.setattr(reader.store, "check_replacement_source", broken)
    click(reader, qapp, 60, 84)
    assert modals.calls == [("无法直接修改此处文字", "选区与表单重叠，不能安全修改。")]


def test_page_without_text_offers_alternative_markup(reader, qapp, modals):
    tools = setup_tool(reader, qapp, "highlight")
    assert tools.ensure_snapshot()
    tools.snapshot = dict(tools.snapshot, raw={"blocks": []})
    click(reader, qapp, 300, 500)
    assert not modals.calls
    assert "画笔、文本框或便签" in reader.statusBar().currentMessage()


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
    click(reader, qapp, 300, 650)
    assert reader.statusBar().currentMessage() == INVALID[kind][0]
    assert not modals.calls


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
