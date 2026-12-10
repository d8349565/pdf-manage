"""Region sharing checks; all documents are generated inside the test directory."""
import hashlib

import pymupdf as p
import pytest
from PyQt6.QtCore import QEvent, QObject, QPointF, QRectF, QThreadPool, Qt
from PyQt6.QtGui import QFont, QImage
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLabel

from app.output import OperationCancelled
from app.pdfedits import annotation_summary
from app.pdfio import PdfError, PdfStore
from app.regioncapture import (CapturePreview, comment_document, comment_markers,
                               render_capture, save_capture, selected_comments)
from app.workspace import PageEdit


@pytest.fixture(scope='module')
def capture_app():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize('rotation', [0, 90, 180, 270])
def test_comment_selection_uses_displayed_position_and_includes_partial_marks(rotation):
    annotations = [
        dict(kind=4, rect=(20, 90, 70, 110), content='下方备注'),
        dict(kind=4, rect=(20, 20, 70, 40), content='上方备注'),
        dict(kind=4, rect=(210, 20, 250, 40), content='区域外备注'),
        dict(kind=4, rect=(20, 50, 70, 70), content=''),
        dict(kind=2, rect=(20, 50, 70, 70), content='页面上的文本框'),
        dict(kind=4, rect=(20, 50, 70, 70), content='水印', watermark=True),
        dict(kind=4, rect=(20, 50, 70, 70), content='图片', image_settings={'angle': 0}),
    ]
    matrix = p.Matrix(1, 1).prerotate(rotation)
    # Both included annotations cross the left edge of the selected region.
    area = p.Rect(40, 10, 180, 130) * matrix
    notes = selected_comments(annotations, matrix, area)
    assert {item['content'] for item in notes} == {'上方备注', '下方备注'}
    expected = '下方备注' if rotation in (90, 180) else '上方备注'
    assert notes[0]['content'] == expected
    assert all(area.contains(item['rect']) for item in notes)


def test_long_comments_wrap_as_plain_text_without_truncation(capture_app):
    content = '<原文> 金额修改意见\n' + '连续长编号0123456789' * 100
    font = QFont('Microsoft YaHei UI')
    font.setPixelSize(20)
    document = comment_document(content, 240, font)
    assert document.toPlainText() == content
    assert document.size().height() > 200


@pytest.mark.parametrize('scale', [1, 2.3])
def test_comment_numbers_avoid_each_other_and_point_to_their_own_mark(scale):
    # Overlapping notes, an edge note, and another mark require distinct positions.
    notes = [dict(rect=p.Rect(12, 23, 30, 41)) for _ in range(5)]
    notes.append(dict(rect=p.Rect(180, 100, 210, 130)))
    origin = (10.25, 20.5)
    points = comment_markers(notes, origin, scale, 44, 44, 760, 500, 14, 6)
    assert len(points) == len(notes)
    occupied = []
    for note, (point, anchor) in zip(notes, points):
        source = note['rect']
        mark = QRectF(44 + (source.x0 - origin[0]) * scale, 44 + (source.y0 - origin[1]) * scale,
                      source.width * scale, source.height * scale)
        badge = QRectF(point.x() - 16, point.y() - 16, 32, 32)
        assert QRectF(0, 0, 760, 500).contains(badge)
        assert mark.contains(anchor) and not mark.contains(point)
        assert not badge.intersects(mark)
        assert not any(badge.intersects(other) for other in occupied)
        occupied.append(badge)


@pytest.mark.parametrize('dpr', [1, 1.5, 2])
def test_preview_keeps_source_pixels_and_can_fit_zoom_and_inspect_actual_size(capture_app, monkeypatch, dpr):
    image = QImage(1000, 1400, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.white)
    view = CapturePreview(image)
    monkeypatch.setattr(view, 'devicePixelRatioF', lambda: dpr)
    try:
        view.resize(800, 600)
        view.show()
        capture_app.processEvents()
        assert view.item.pixmap().size() == image.size()
        view.set_mode('actual')
        assert view.transform().m11() * dpr == pytest.approx(1)
        view.zoom_by(1.2)
        assert view.transform().m11() * dpr == pytest.approx(1.2)
        view.resize(900, 650)
        capture_app.processEvents()
        assert view.transform().m11() * dpr == pytest.approx(1.2)
        view.set_mode('whole')
        capture_app.processEvents()
        displayed = view.mapFromScene(view.item.boundingRect()).boundingRect()
        assert view.viewport().rect().adjusted(-2, -2, 2, 2).contains(displayed)
    finally:
        view.close()
        view.deleteLater()
        capture_app.processEvents()


def test_width_preview_stays_stable_near_scrollbar_threshold(capture_app):
    image = QImage(1000, 755, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.white)
    view = CapturePreview(image)
    try:
        view.resize(800, 600)
        view.show()
        view.set_mode('width')
        QTest.qWait(100)
        assert not view.horizontalScrollBar().isVisible()
        stable = (view.viewport().size(), view.transform().m11())
        for _ in range(5):
            QTest.qWait(20)
            assert (view.viewport().size(), view.transform().m11()) == stable
        assert not view._fit_timer.isActive()
        view.zoom_by(1.2)
        assert view.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
        assert view.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    finally:
        view.close()
        view.deleteLater()
        capture_app.processEvents()


@pytest.mark.parametrize('source_rotation,extra_rotation', [(0, 0), (90, 0), (0, 270), (270, 180)])
def test_capture_uses_unsaved_notes_and_saves_whole_png_without_changing_source(
        capture_app, tmp_path, source_rotation, extra_rotation):
    path = tmp_path / 'generated.pdf'
    with p.open() as document:
        page = document.new_page(width=220, height=180)
        page.insert_text((30, 45), 'Original amount: 10,000')
        first = page.add_rect_annot((20, 25, 195, 55))
        first.set_info(content='原备注')
        first.update()
        second = page.add_text_annot((30, 100), '第二条备注')
        second.update()
        page.set_rotation(source_rotation)
        document.save(path)
    before = hashlib.sha256(path.read_bytes()).digest()
    store = PdfStore()
    try:
        ref = store.load(str(path))[0].rotated(extra_rotation)
        with store._render_page(ref) as page:
            identifier = annotation_summary(page)[0]['id']
        ref = ref.edited(PageEdit('note_text', annotation_id=identifier, text='尚未保存的新备注\n请核对金额。'))
        width, height = store.page_size(ref)
        image, count = render_capture(store, ref, (0, 0, width, height), lambda *args: None, lambda: False)
        assert count == 2 and not image.isNull()
        plain, _, _ = store.render_region(ref, (0, 0, width, height), 200 / 72)
        assert image.height() > plain.height() + 100
        with store._render_page(ref) as page:
            assert annotation_summary(page)[0]['content'] == '尚未保存的新备注\n请核对金额。'
        target = tmp_path / 'region.png'
        save_capture(image, str(target), None)
        reopened = QImage(str(target))
        assert reopened.size() == image.size() and reopened == image
        with pytest.raises(OSError, match='发生变化'):
            save_capture(image, str(target), None)
        assert not list(tmp_path.glob('.zhixu-capture-*'))
        assert hashlib.sha256(path.read_bytes()).digest() == before
    finally:
        store.close_all()


def test_capture_respects_copy_permission_and_cancellation(capture_app, tmp_path):
    plain = tmp_path / 'plain.pdf'
    protected = tmp_path / 'protected.pdf'
    with p.open() as document:
        document.new_page(width=200, height=200)
        document.save(plain)
        document.save(protected, encryption=p.PDF_ENCRYPT_AES_256, owner_pw='test-owner',
                      user_pw='', permissions=p.PDF_PERM_PRINT)
    store = PdfStore()
    try:
        ref = store.load(str(protected))[0]
        with pytest.raises(PdfError, match='不允许导出'):
            render_capture(store, ref, (10, 10, 100, 100), lambda *args: None, lambda: False)
        ref = store.load(str(plain))[0]
        image, count = render_capture(store, ref, (10, 10, 100, 100), lambda *args: None, lambda: False)
        assert count == 0 and not image.isNull()
        assert image.pixelColor(10, image.height() - 10).name() == '#ffffff'
        with pytest.raises(OperationCancelled):
            render_capture(store, ref, (10, 10, 100, 100), lambda *args: None, lambda: True)
        with pytest.raises(PdfError, match='太小'):
            render_capture(store, ref, (10, 10, 10, 10), lambda *args: None, lambda: False)
    finally:
        store.close_all()


def test_native_window_drag_reaches_capture_instead_of_cancelling(capture_app, tmp_path, monkeypatch):
    """Send through QWindow, not straight to the viewport, to cover native forwarding."""
    from app.ui import MainWindow

    path = tmp_path / 'blank-region.pdf'
    with p.open() as document:
        document.new_page(width=300, height=220)
        document.save(path)
    window = MainWindow()
    try:
        refs = window.store.load(str(path))
        window.ws.open_replace(refs, str(path))
        window.resize(1100, 850)
        window.show()
        window.refresh()
        capture_app.processEvents()
        capture = window.region_capture
        exported = []
        monkeypatch.setattr(capture, 'export', lambda *args: exported.append(args))
        window.capture_action.trigger()
        capture_app.processEvents()
        assert capture.active
        view = window.preview_view
        bounds = view.page_rects[0]
        start = view.mapFromScene(bounds.topLeft() + QPointF(30, 30))
        end = view.mapFromScene(bounds.topLeft() + QPointF(180, 130))
        native = window.windowHandle()
        QTest.mousePress(native, Qt.MouseButton.LeftButton, pos=view.viewport().mapTo(window, start))
        assert capture.active and capture.start is not None
        QTest.mouseMove(native, view.viewport().mapTo(window, end))
        assert capture.overlay.rect().width() > 100
        assert capture.overlay.rect().height() > 60
        QTest.mouseRelease(native, Qt.MouseButton.LeftButton, pos=view.viewport().mapTo(window, end))
        capture_app.processEvents()
        assert not capture.active and capture.overlay is None
        assert len(exported) == 1 and exported[0][1] == 0
        assert exported[0][2] == pytest.approx((30, 30, 180, 130), abs=2)
        assert not window.ws.dirty
        window.capture_action.trigger()
        capture_app.processEvents()
        QTest.keyClick(view, Qt.Key.Key_Escape)
        assert not capture.active
        window.capture_action.trigger()
        capture_app.processEvents()
        QTest.mouseClick(window.review_button, Qt.MouseButton.LeftButton)
        assert not capture.active
    finally:
        window.ws.reset()
        window.close()
        QThreadPool.globalInstance().waitForDone(30000)
        capture_app.processEvents()


@pytest.fixture
def capture_window(capture_app, tmp_path, monkeypatch):
    from app.ui import MainWindow
    from app import regioncapture

    path = tmp_path / 'copy-region.pdf'
    with p.open() as document:
        page = document.new_page(width=300, height=220)
        page.insert_text((30, 45), 'Amount: 10,000')
        note = page.add_rect_annot((20, 25, 195, 55))
        note.set_info(content='核对金额')
        note.update()
        document.save(path)
    previews = []

    class FakeDialog:
        DialogCode = regioncapture.CaptureDialog.DialogCode

        def __init__(self, host, image, count, index, source_path):
            previews.append(image)

        def exec(self):
            return self.DialogCode.Rejected

        def deleteLater(self):
            pass

    monkeypatch.setattr(regioncapture, 'CaptureDialog', FakeDialog)
    window = MainWindow()
    refs = window.store.load(str(path))
    window.ws.open_replace(refs, str(path))
    window.resize(1100, 850)
    window.show()
    window.refresh()
    capture_app.processEvents()
    sentinel = QImage(7, 5, QImage.Format.Format_RGB32)
    sentinel.fill(Qt.GlobalColor.red)
    QApplication.clipboard().setImage(sentinel)
    try:
        yield window, previews, sentinel
    finally:
        window.region_capture.cancel()
        window.ws.reset()
        window.close()
        QThreadPool.globalInstance().waitForDone(30000)
        capture_app.processEvents()


def _drag(window, start, end):
    # Entering capture hides the review bar; let the view geometry settle before mapping PDF coordinates.
    QTest.qWait(40)
    view = window.preview_view
    bounds = view.page_rects[0]
    a = view.mapFromScene(bounds.topLeft() + QPointF(*start))
    b = view.mapFromScene(bounds.topLeft() + QPointF(*end))
    native = window.windowHandle()
    QTest.mousePress(native, Qt.MouseButton.LeftButton, pos=view.viewport().mapTo(window, a))
    QTest.mouseMove(native, view.viewport().mapTo(window, b))
    QTest.mouseRelease(native, Qt.MouseButton.LeftButton, pos=view.viewport().mapTo(window, b))
    QTest.qWait(50)


def _hint_visible(window):
    hint = window.preview_view.viewport().findChild(QLabel, 'captureCopiedHint')
    return hint is not None and hint.isVisible()


def _capture_button(window, app):
    from PyQt6.QtWidgets import QStyle, QStyleOptionToolButton, QToolButton

    window.open_annotation_tools()
    app.processEvents()
    tools = window.annotation_tools
    action = tools.capture_split_action
    bar = tools.tool_bar
    assert action in bar.actions()
    assert window.capture_action not in bar.actions() and window.capture_copy_action not in bar.actions()
    assert action.menu().actions() == [window.capture_copy_action, window.capture_action]
    button = bar.widgetForAction(action)
    assert button.isVisible() and button.popupMode() == QToolButton.ToolButtonPopupMode.MenuButtonPopup
    option = QStyleOptionToolButton()
    button.initStyleOption(option)
    zone = QStyle.ComplexControl.CC_ToolButton
    arrow = button.style().subControlRect(zone, option, QStyle.SubControl.SC_ToolButtonMenu, button)
    main = button.rect()
    main.setRight(arrow.left() - 1)
    assert main.width() >= 26 and arrow.width() >= 16 and button.rect().contains(arrow)
    # Qt's stylesheet reports the whole widget as SC_ToolButton. Exercise the
    # two positions with real button events rather than relying on hitTest.
    return button, main, arrow


def test_select_and_copy_copies_on_release_without_preview_and_stays_active(capture_app, capture_window):
    window, previews, sentinel = capture_window
    capture = window.region_capture
    regions = []
    original_export = capture.export

    def spy(ref, index, region, copy_only=False):
        regions.append(region)
        original_export(ref, index, region, copy_only)

    capture.export = spy
    button, main, _ = _capture_button(window, capture_app)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=main.center())
    capture_app.processEvents()
    assert capture.active and capture.copy_only
    unparented_windows = []

    class WindowObserver(QObject):
        def eventFilter(self, watched, event):
            if (event.type() == QEvent.Type.Show and watched.isWidgetType() and watched.isWindow()
                    and watched.parentWidget() is None):
                unparented_windows.append(watched.metaObject().className())
            return False

    observer = WindowObserver()
    capture_app.installEventFilter(observer)
    try:
        _drag(window, (20, 20), (200, 120))
        capture_app.processEvents()
    finally:
        capture_app.removeEventFilter(observer)
    assert not unparented_windows
    copied = QApplication.clipboard().image()
    assert previews == []
    assert copied != sentinel and not copied.isNull()
    # Same generation as the preview entry: identical pixels for the same region.
    ref = window.ws.pages[0]
    assert regions[0] == pytest.approx((20, 20, 200, 120), abs=2)
    expected, _ = render_capture(window.store, ref, regions[0], lambda *a: None, lambda: False)
    assert copied == expected
    hint = window.preview_view.viewport().findChild(QLabel, 'captureCopiedHint')
    assert hint is not None and hint.isVisible() and hint.text() == '已复制'
    # Continuous selection: still in copy mode for the next drag.
    assert capture.active and capture.copy_only
    assert window.stack.currentIndex() == 0
    _drag(window, (30, 30), (150, 100))
    capture_app.processEvents()
    assert previews == [] and QApplication.clipboard().image() != sentinel
    QTest.keyClick(window.preview_view, Qt.Key.Key_Escape)
    assert not capture.active


def test_select_and_copy_keeps_clipboard_on_invalid_selection_and_escape(capture_app, capture_window):
    window, previews, sentinel = capture_window
    capture = window.region_capture
    window.capture_copy_action.trigger()
    _drag(window, (50, 50), (50, 50))
    capture_app.processEvents()
    assert capture.active and capture.copy_only
    QTest.keyClick(window.preview_view, Qt.Key.Key_Escape)
    capture_app.processEvents()
    assert not capture.active
    assert previews == [] and QApplication.clipboard().image() == sentinel
    assert not _hint_visible(window)


def test_select_and_copy_keeps_clipboard_when_generation_fails(capture_app, capture_window, monkeypatch):
    from app import regioncapture
    window, previews, sentinel = capture_window
    warnings = []
    monkeypatch.setattr(regioncapture.QMessageBox, 'warning', lambda *a, **k: warnings.append(a[2]))

    def fail(*args, **kwargs):
        raise PdfError('生成失败')

    monkeypatch.setattr(regioncapture, 'render_capture', fail)
    window.capture_copy_action.trigger()
    _drag(window, (20, 20), (200, 120))
    capture_app.processEvents()
    assert warnings == ['生成失败']
    assert previews == [] and QApplication.clipboard().image() == sentinel
    assert not _hint_visible(window)


@pytest.mark.parametrize('keyboard', [False, True])
def test_capture_dropdown_opens_preview_without_copying(capture_app, capture_window, keyboard):
    from PyQt6.QtCore import QTimer

    window, previews, sentinel = capture_window
    capture = window.region_capture
    button, _, arrow = _capture_button(window, capture_app)
    menu = button.defaultAction().menu()
    states = []
    triggered = []
    window.capture_action.triggered.connect(lambda: triggered.append(True))

    def choose_preview():
        states.append(capture.active)
        if keyboard:
            menu.setActiveAction(window.capture_copy_action)
            QTest.keyClick(menu, Qt.Key.Key_Down)
            if menu.activeAction() is window.capture_action:
                QTest.keyClick(menu, Qt.Key.Key_Return)
        else:
            target = menu.actionGeometry(window.capture_action).center()
            QTest.mouseMove(menu, target)
            QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=target)
        menu.hide()

    def on_popup():
        QTimer.singleShot(0, choose_preview)

    menu.aboutToShow.connect(on_popup)
    try:
        if keyboard:
            QApplication.setActiveWindow(window)
            button.setFocus()
            QTest.keyClick(button, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        else:
            QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=arrow.center())
        capture_app.processEvents()
    finally:
        menu.aboutToShow.disconnect(on_popup)
        menu.hide()
    assert states == [False] and triggered == [True]
    assert capture.active and not capture.copy_only
    _drag(window, (20, 20), (200, 120))
    capture_app.processEvents()
    assert len(previews) == 1
    assert QApplication.clipboard().image() == sentinel
    assert not capture.active


def test_select_and_copy_is_blocked_for_a_pdf_without_copy_permission(capture_app, capture_window, tmp_path, monkeypatch):
    from app import regioncapture
    window, previews, sentinel = capture_window
    path = tmp_path / 'copy-not-allowed.pdf'
    with p.open() as doc:
        page = doc.new_page(width=300, height=250)
        page.insert_text((30, 45), 'Printing only')
        doc.save(path, encryption=p.PDF_ENCRYPT_AES_256, owner_pw='test-owner',
                 user_pw='', permissions=p.PDF_PERM_PRINT)
    original = hashlib.sha256(path.read_bytes()).digest()
    button, _, _ = _capture_button(window, capture_app)
    assert button.isEnabled()
    window.ws.open_replace(window.store.load(str(path)), str(path))
    window.refresh()
    capture_app.processEvents()
    assert not window.capture_copy_action.isEnabled() and not window.capture_action.isEnabled()
    assert not window.capture_menu.menuAction().isEnabled() and not button.isEnabled()

    notices = []
    monkeypatch.setattr(regioncapture.QMessageBox, 'information', lambda *args: notices.append(args[1:3]))
    window.region_capture.begin(copy_only=True)
    assert not window.region_capture.active and not previews
    assert len(notices) == 1 and notices[0][0] == '文件保护' and notices[0][1]
    assert QApplication.clipboard().image() == sentinel and not _hint_visible(window)
    assert hashlib.sha256(path.read_bytes()).digest() == original
