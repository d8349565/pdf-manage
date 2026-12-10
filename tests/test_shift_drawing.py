"""Shift 约束：画笔→直线，矩形→正方形，椭圆→正圆；拖动中按下／松开 Shift 实时更新预览。"""
import pymupdf as p
import pytest
from PyQt6.QtCore import QEvent, QPointF, Qt
from PyQt6.QtGui import QImage, QMouseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app import editingui
from tests.test_review_ui import qapp, reader, settle  # noqa: F401

SHIFT = Qt.KeyboardModifier.ShiftModifier
NONE = Qt.KeyboardModifier.NoModifier


def _setup(reader, kind):
    reader.open_annotation_tools()
    tools, view = reader.annotation_tools, reader.preview_view
    tools.tool.setCurrentIndex(tools.tool.findData(kind))
    top = view.page_rects[0].topLeft()
    return tools, view, top


def _move(view, pos, modifiers):
    QApplication.sendEvent(view.viewport(), QMouseEvent(
        QEvent.Type.MouseMove, QPointF(pos), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, modifiers))


def _shift_key(view, pressed):
    QTest.keyPress(view, Qt.Key.Key_Shift, SHIFT) if pressed else QTest.keyRelease(view, Qt.Key.Key_Shift, NONE)


def _preview_points(tools):
    path = tools.overlay.path()
    return [path.elementAt(i) for i in range(path.elementCount())]


def _zigzag_drag(view, top, modifiers):
    first = view.mapFromScene(top + QPointF(100, 200))
    mids = [view.mapFromScene(top + QPointF(160, 260)), view.mapFromScene(top + QPointF(220, 210))]
    last = view.mapFromScene(top + QPointF(300, 280))
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, modifiers, pos=first)
    for pos in mids:
        _move(view, pos, modifiers)
    _move(view, last, modifiers)
    return last


@pytest.mark.parametrize("shift", [True, False])
def test_pen_shift_draws_straight_line_and_without_shift_is_freehand(reader, shift):
    tools, view, top = _setup(reader, "ink")
    mods = SHIFT if shift else NONE
    last = _zigzag_drag(view, top, mods)
    preview = _preview_points(tools)
    assert (len(preview) == 2) == shift
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, mods, pos=last)
    edit = reader.ws.pages[0].edits[-1]
    assert edit.kind == "ink"
    if shift:
        assert len(edit.points) == 2
        (x0, y0), (x1, y1) = edit.points
        assert (x1 - x0, y1 - y0) == (pytest.approx(200, abs=.5), pytest.approx(80, abs=.5))
    else:
        assert len(edit.points) >= 4


def test_pen_shift_pressed_and_released_mid_drag_updates_preview(reader):
    tools, view, top = _setup(reader, "ink")
    last = _zigzag_drag(view, top, NONE)
    freehand = len(_preview_points(tools))
    assert freehand >= 4
    _shift_key(view, True)
    assert len(_preview_points(tools)) == 2  # 鼠标没动，预览已变成直线
    _shift_key(view, False)
    assert len(_preview_points(tools)) == freehand
    _shift_key(view, True)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, SHIFT, pos=last)
    assert len(reader.ws.pages[0].edits[-1].points) == 2


@pytest.mark.parametrize("mods", [NONE, SHIFT])
def test_pen_shows_the_released_stroke_before_page_rendering(reader, monkeypatch, mods):
    tools, view, top = _setup(reader, "ink")
    tools.width.setValue(6)
    viewport = view.viewport()
    start, middle, sample, end = [view.mapFromScene(top + QPointF(x, 200)) for x in (100, 140, 200, 260)]
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, mods, pos=start)
    _move(view, middle, mods)
    assert viewport.grab().toImage().pixelColor(sample) != tools.color

    painted = []
    run_operation = editingui.run_operation

    def inspect_preview(parent, title, work, **kwargs):
        if title == "预览本次修改":
            painted.append(viewport.grab().toImage().pixelColor(sample))
        return run_operation(parent, title, work, **kwargs)

    monkeypatch.setattr(editingui, "run_operation", inspect_preview)
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, mods, pos=end)

    assert painted == [tools.color]
    assert tools.overlay is None and not tools.stroke
    assert reader.ws.pages[0].edits[-1].kind == "ink"


def test_neighbor_pen_drops_the_old_detail_image_when_its_new_page_appears(reader, qapp):
    tools, view, _ = _setup(reader, "ink")
    reader._set_reading_layout('spread')
    reader._set_zoom(.7)
    settle(qapp)
    assert view.active_page == 0 and view.spread
    neighbor = reader.ws.pages[1]
    region = (90., 170., 230., 270.)
    old_detail = QImage(280, 200, QImage.Format.Format_RGB32)
    old_detail.fill(Qt.GlobalColor.white)
    view.set_detail(old_detail, region[:2], 2., 1)
    reader._other_detail_keys[1] = (*neighbor.render_key, region, 2.)

    top = view.page_rects[1].topLeft()
    start, end = [view.mapFromScene(top + QPointF(x, 200)) for x in (100., 200.)]
    assert view.viewport().rect().contains(start) and view.viewport().rect().contains(end)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    _move(view, end, NONE)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    assert reader.ws.pages[1].edits[-1].kind == 'ink'
    assert tools.overlay is None
    assert view.detail_item(1) is None


@pytest.mark.parametrize("kind", ["rect", "ellipse"])
@pytest.mark.parametrize("shift", [True, False])
def test_rect_and_ellipse_shift_constrain_to_square_or_circle(reader, kind, shift):
    tools, view, top = _setup(reader, kind)
    mods = SHIFT if shift else NONE
    first = view.mapFromScene(top + QPointF(120, 200))
    last = view.mapFromScene(top + QPointF(280, 270))
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, mods, pos=first)
    _move(view, last, mods)
    bounds = tools.overlay.path().boundingRect()
    assert (bounds.width() == pytest.approx(bounds.height(), abs=.01)) == shift
    if not shift:
        assert bounds.width() > bounds.height() * 2
    _shift_key(view, not shift)
    bounds = tools.overlay.path().boundingRect()
    assert (bounds.width() == pytest.approx(bounds.height(), abs=.01)) != shift
    _shift_key(view, shift)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, mods, pos=last)
    edit = reader.ws.pages[0].edits[-1]
    assert edit.kind == kind
    area = p.Rect(edit.points)
    assert (area.width == pytest.approx(area.height, abs=.01)) == shift
