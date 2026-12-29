import ctypes
import sys

import pytest
import pymupdf
from PyQt6.QtCore import QPoint, QSettings, Qt, QTimer
from PyQt6.QtGui import QFontDatabase, QKeySequence
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QToolButton

from app.ui import MainWindow


@pytest.fixture(scope='session')
def input_app():
    app = QApplication.instance() or QApplication([])
    if sys.platform == 'win32':
        from pathlib import Path
        QFontDatabase.addApplicationFont(str(Path('C:/Windows/Fonts/msyh.ttc')))
    return app


@pytest.fixture
def window(input_app):
    app = input_app
    win = MainWindow()
    win.resize(1100, 900)
    win.show()
    app.processEvents()
    yield win
    win.ws.reset()
    win.close()
    app.processEvents()


@pytest.mark.parametrize('layout',['single','spread','four'])
@pytest.mark.parametrize('count',[0,1,7])
def test_first_last_page_buttons_follow_current_document(window,input_app,tmp_path,layout,count):
    if count:
        source=tmp_path/'generated-navigation.pdf'
        with pymupdf.open() as doc:
            for i in range(count):doc.new_page().insert_text((50,80),f'Page {i+1}')
            doc.save(source)
        window.open_files_in_tabs([str(source)])
    window.resize(1500,950)
    window.act_tools.setChecked(False)
    window._set_reading_layout(layout)
    input_app.processEvents()
    assert window.first_page.accessibleName()=='第一页'
    assert window.last_page.accessibleName()=='最后一页'
    assert not window.first_page.isEnabled()
    assert window.last_page.isEnabled()==(count>1)
    undo_count=window.ws.undo_stack.count()
    window.last_page.click();input_app.processEvents()
    assert window.ws.preview_index()==(count-1 if count else None)
    assert not window.last_page.isEnabled()
    window.first_page.click();input_app.processEvents()
    assert window.ws.preview_index()==(0 if count else None)
    assert window.ws.undo_stack.count()==undo_count


@pytest.mark.parametrize('width', [1000, 1400])
@pytest.mark.parametrize('layout', ['single', 'spread'])
def test_right_click_page_steps_keeps_reading_position(loaded_window, input_app, width, layout):
    win = loaded_window
    win.resize(width, 750)
    win._set_reading_layout(layout)
    win.go_to_page(3)
    input_app.processEvents()
    assert win.first_page.isVisible() == (width >= 1050)
    for button in (win.previous_page, win.next_page):
        assert button.isEnabled() and '右键' not in button.toolTip()
        QTest.mouseClick(button, Qt.MouseButton.RightButton)
        assert win.ws.preview_index() == 2


def test_first_last_page_buttons_use_the_activated_tab_page_count(window,input_app,tmp_path):
    tabs=[]
    for count in (7,2):
        source=tmp_path/f'generated-{count}.pdf'
        with pymupdf.open() as doc:
            for i in range(count):doc.new_page().insert_text((50,80),f'Generated {i}')
            doc.save(source)
        window.open_files_in_tabs([str(source)])
        tabs.append(window._active_tab_id)
        window.last_page.click();input_app.processEvents()
        assert window.ws.preview_index()==count-1 and not window.last_page.isEnabled()
    window.activate_tab(tabs[0]);input_app.processEvents()
    assert window.ws.preview_index()==6 and not window.last_page.isEnabled()
    window.first_page.click();assert window.ws.preview_index()==0


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows native hit testing')
@pytest.mark.parametrize('scale', [1.0, 1.25, 1.5, 2.0])
@pytest.mark.parametrize('origin', [(0, 0), (-1920, -300), (1920, 200)])
def test_native_toolbar_points_are_client_area(window, monkeypatch, scale, origin):
    import ctypes.wintypes as wt
    width, height = window.width(), window.height()
    def screen_to_client(hwnd, point):
        point = ctypes.cast(point, ctypes.POINTER(wt.POINT)).contents
        point.x -= origin[0]
        point.y -= origin[1]
        return 1
    def client_rect(hwnd, rect):
        rect = ctypes.cast(rect, ctypes.POINTER(wt.RECT)).contents
        rect.left = rect.top = 0
        rect.right, rect.bottom = round(width * scale), round(height * scale)
        return 1
    monkeypatch.setattr(ctypes.windll.user32, 'ScreenToClient', screen_to_client)
    monkeypatch.setattr(ctypes.windll.user32, 'GetClientRect', client_rect)
    monkeypatch.setattr(window, 'devicePixelRatioF', lambda: scale)
    # Qt 接收逻辑屏幕坐标；旧代码错误地把原生物理坐标传给这里。
    monkeypatch.setattr(window, 'mapFromGlobal', lambda p: QPoint(
        p.x() - round(origin[0] / scale), p.y() - round(origin[1] / scale)))

    def hit(x, y):
        sx, sy = origin[0] + round(x * scale), origin[1] + round(y * scale)
        msg = wt.MSG()
        msg.hWnd = 1
        msg.message = 0x0084
        msg.lParam = (sx & 0xffff) | ((sy & 0xffff) << 16)
        return window.nativeEvent(b'windows_generic_MSG', ctypes.addressof(msg))

    for x, y in [(width - 100, 100), (width - 100, height - 100), (width / 2, height / 2)]:
        assert hit(x, y) == (False, 0), '内容区点击不应被窗口拉伸截获'
    assert hit(1, 100) == (True, 10)
    assert hit(width - 1, 100) == (True, 11)
    assert hit(1, 1) == (True, 13)
    assert hit(width - 1, height - 1) == (True, 17)


def test_startup_toolbar_accepts_mouse_and_keyboard(window, monkeypatch):
    opened = []
    def choose(*args, **kwargs):
        opened.append(True)
        return [], ''
    monkeypatch.setattr(QFileDialog, 'getOpenFileNames', choose)
    assert QApplication.activeModalWidget() is None
    assert window.welcome_open.isVisible()
    assert window.tools_panel.isHidden()
    assert not window.save_action.isEnabled()
    assert not window.print_action.isEnabled()
    QTest.mouseClick(window.welcome_open, Qt.MouseButton.LeftButton)
    QTest.keyClick(window, Qt.Key.Key_O, Qt.KeyboardModifier.ControlModifier)
    assert len(opened) == 2


@pytest.fixture
def loaded_window(window, tmp_path):
    path = tmp_path / 'sample.pdf'
    with pymupdf.open() as doc:
        for _ in range(5):
            doc.new_page()
        doc.save(path)
    window._ingest([str(path)], replace=True)
    QApplication.processEvents()
    return window


@pytest.mark.parametrize('language, title', [
    ('zh-CN', '项目预算与最终验收报告及附表'), ('en', 'Project budget and final acceptance report'),
    ('de', 'Projektbudget und Abnahmeprotokoll für die abschließende Dokumentenprüfung'),
])
def test_help_button_keyboard_and_minimum_width(input_app, tmp_path, language, title):
    from app.i18n import LANGUAGE_KEY, current_language, initialize_language, tr
    previous = current_language()
    settings = QSettings(str(tmp_path / 'help-language.ini'), QSettings.Format.IniFormat)
    settings.setValue(LANGUAGE_KEY, language)
    initialize_language(settings, input_app)
    win = MainWindow()
    try:
        win.resize(980, 680)
        win.show()
        win.setWindowTitle((title + ' ') * 4 + '.pdf')
        win.activateWindow()
        QApplication.setActiveWindow(win)
        input_app.processEvents()
        assert (win.width(), win.height()) == (980, 680)
        icon_space = win.title_label.width()
        assert win.title_label.text() != win.title_label.fullText()
        assert win.title_label.toolTip() == win.windowTitle()
        assert win.title_label.geometry().right() < win.help_button.x() < win.btn_min.x()
        assert win.help_button.accessibleName() == tr('帮助与关于')
        win._menubar.setFocus(Qt.FocusReason.TabFocusReason)
        QTest.keyClick(win._menubar, Qt.Key.Key_Tab)
        assert win.help_button.hasFocus()
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Space):
            QTest.keyClick(win.help_button, key)
            input_app.processEvents()
            menu = QApplication.activePopupWidget()
            assert menu is win.help_menu and menu.activeAction() is win.quick_start_action
            QTest.keyClick(menu, Qt.Key.Key_Down)
            assert menu.activeAction() is win.feature_overview_action
            QTest.keyClick(menu, Qt.Key.Key_Down)
            assert menu.activeAction() is win.contribution_action
            QTest.keyClick(menu, Qt.Key.Key_Escape)
            input_app.processEvents()
            assert not menu.isVisible() and win.help_button.hasFocus()
        win.help_button.hide()
        win._menubar.addMenu(win.help_menu)
        input_app.processEvents()
        text_space = win.title_label.width()
        win._menubar.removeAction(win.help_menu.menuAction())
        win.help_button.show()
        assert icon_space > text_space, (language, icon_space, text_space)
        print(f'{language}: text help {text_space}px, icon help {icon_space}px')
    finally:
        win.close()
        input_app.processEvents()
        settings.setValue(LANGUAGE_KEY, previous)
        initialize_language(settings, input_app)


@pytest.mark.parametrize('theme', ['forest', 'night'])
def test_help_button_shows_focus_cue_only_for_keyboard(window, input_app, tmp_path, theme):
    window.change_theme(theme)
    window.activateWindow()
    QApplication.setActiveWindow(window)
    button, menu = window.help_button, window.help_menu
    bar = window._menubar
    assert not button.hasFocus()
    source = tmp_path / 'help-focus.pdf'
    with pymupdf.open() as doc:
        doc.new_page()
        doc.save(source)
    assert window.open_files_in_tabs([str(source)])
    input_app.processEvents()
    assert window.preview_view.hasFocus()
    QTest.mouseMove(bar, QPoint(1, 1))

    def appearance():
        input_app.processEvents()
        return button.grab().toImage()

    bar.setFocus(Qt.FocusReason.OtherFocusReason)
    idle = appearance()
    button.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
    assert button.hasFocus() and appearance() == idle

    bar.setFocus(Qt.FocusReason.OtherFocusReason)
    QTest.keyClick(bar, Qt.Key.Key_Tab)
    keyboard = appearance()
    assert button.hasFocus() and keyboard != idle
    # Only the short underline changes. The icon and the surrounding edges stay flat.
    body = keyboard.rect().adjusted(0, 0, 0, -round(4 * keyboard.devicePixelRatio()))
    assert keyboard.copy(body) == idle.copy(body)
    QTest.keyClick(button, Qt.Key.Key_Return)
    input_app.processEvents()
    assert QApplication.activePopupWidget() is menu
    QTest.keyClick(menu, Qt.Key.Key_Escape)
    input_app.processEvents()
    assert button.hasFocus() and appearance() == keyboard

    def dismiss_menu():
        QTest.qWaitForWindowExposed(menu, 1000)
        input_app.processEvents()
        QTest.keyClick(menu, Qt.Key.Key_Escape)

    menu.aboutToShow.connect(lambda: QTimer.singleShot(0, dismiss_menu))
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    QTest.mouseMove(bar, QPoint(1, 1))
    assert not menu.isVisible() and appearance() == idle
    window.preview_view.setFocus()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    input_app.processEvents()
    assert window.preview_view.hasFocus()


def test_view_shortcuts_keep_reading_and_arranging_independent(loaded_window, input_app):
    win = loaded_window
    win.activateWindow()
    QApplication.setActiveWindow(win)
    win.preview_view.setFocus()
    input_app.processEvents()
    win.reading_zoom_actions['page'].trigger()
    QTest.keyClick(win.preview_view, Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier)
    assert win.reading_zoom_actions['width'].isChecked()
    win.reading_zoom_actions['page'].trigger()
    QTest.keyClick(win.preview_view, Qt.Key.Key_F6)
    assert win.arrange_mode_action.isChecked() and win.fit_view_action in win.view_menu.actions()
    win.arrange_zoom_in()
    QTest.keyClick(win.arrange_view, Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier)
    assert win._arrange_zoom == 1.0 and win._zoom_mode == 'page'

    keys = {'reader.mode': 'Ctrl+Alt+M', 'view.fit': 'Ctrl+Alt+0', 'reader.fit_width': 'Ctrl+Alt+8',
            'reader.hide_orb': 'Ctrl+Alt+7', 'reader.show_orb': 'Ctrl+Alt+9'}
    bindings = win.shortcut_manager.values()
    bindings.update({key: [value] for key, value in keys.items()})
    assert win.shortcut_manager.apply(bindings) == ''
    def press(identifier):
        QTest.keySequence(win, QKeySequence(keys[identifier]))
        input_app.processEvents()
    win.arrange_zoom_in()
    press('reader.fit_width')
    assert win._arrange_zoom != 1.0 and win._zoom_mode == 'width'
    press('view.fit')
    assert win._arrange_zoom == 1.0
    assert keys['reader.mode'] in win.mode_section.text() and keys['view.fit'] in win.zoom_section.text()
    assert win.reading_orb.visibility_action.isChecked() and not win.reading_orb.isVisible()
    for _ in range(2):
        press('reader.hide_orb')
        assert not win.reading_orb.visibility_action.isChecked()
    for _ in range(2):
        press('reader.show_orb')
        assert win.reading_mode_action.isChecked() and win.reading_orb.isVisible()
    assert win.fit_view_action not in win.view_menu.actions()
    press('reader.mode')
    press('reader.mode')
    assert win.reading_mode_action.isChecked()
    for _ in range(2):
        win.outline_action.trigger()
        assert win.act_pages.isChecked() and win.sidebar_mode.currentIndex() == 1
    bindings.update({'reader.mode': [], 'view.fit': []})
    assert win.shortcut_manager.apply(bindings) == ''
    assert win.mode_section.text() == '工作模式' and win.zoom_section.text() == '页面适配与缩放'


def click_thumbnail(window, row, modifiers=Qt.KeyboardModifier.NoModifier):
    window.act_pages.setChecked(True)
    QApplication.processEvents()
    view = window.left_view
    assert view.isVisible()
    index = window.model.index(row)
    view.scrollTo(index)
    QApplication.processEvents()
    point = view.visualRect(index).intersected(view.viewport().rect()).center()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, modifiers, point)
    # Reader/resize timers must not replace the user's selection after release.
    QTest.qWait(300)


def test_left_thumbnail_standard_clicks_keep_both_views_in_sync_without_flicker(loaded_window):
    window = loaded_window
    changes = []
    window.left_view.selectionModel().selectionChanged.connect(
        lambda *_: changes.append(set(i.row() for i in window.left_view.selectedIndexes())))
    for row, modifiers, expected in (
        (1, Qt.KeyboardModifier.NoModifier, {1}),
        (2, Qt.KeyboardModifier.ControlModifier, {1, 2}),
        (1, Qt.KeyboardModifier.ControlModifier, {2}),
        (2, Qt.KeyboardModifier.ControlModifier, set()),
        (0, Qt.KeyboardModifier.NoModifier, {0}),
    ):
        changes.clear()
        click_thumbnail(window, row, modifiers)
        assert window.ws.selected == expected
        assert set(window.ws.target_indices()) == expected
        assert set(i.row() for i in window.left_view.selectedIndexes()) == expected
        assert set(i.row() for i in window.arrange_view.selectedIndexes()) == expected
        assert changes == [expected], 'One click must not briefly clear or replace the selection'
        assert window.ws.preview_index() == row
        assert window.delete_action.isEnabled() == bool(expected)
    assert not window.ws.dirty


def test_left_thumbnail_shift_ctrl_and_plain_click_remain_compatible(loaded_window):
    window = loaded_window
    click_thumbnail(window, 1)
    assert window.ws.selected == {1}
    click_thumbnail(window, 3, Qt.KeyboardModifier.ShiftModifier)
    assert window.ws.selected == {1, 2, 3}
    click_thumbnail(window, 2, Qt.KeyboardModifier.ControlModifier)
    assert window.ws.selected == {1, 3}
    click_thumbnail(window, 4)
    assert window.ws.selected == {4}
    click_thumbnail(window, 4)
    assert window.ws.selected == {4}, 'An ordinary click must not unselect the current page'
    window.stack.setCurrentIndex(1)
    QApplication.processEvents()
    view = window.arrange_view
    view.scrollTo(window.model.index(4))
    QApplication.processEvents()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                     pos=view.visualRect(window.model.index(4)).center())
    assert window.ws.selected == {4}, 'The arrange view retains its existing single-click behavior'


def test_pressing_an_already_selected_thumbnail_keeps_the_group_until_release(loaded_window):
    window = loaded_window
    click_thumbnail(window, 1, Qt.KeyboardModifier.ControlModifier)
    view = window.left_view
    point = view.visualRect(window.model.index(1)).center()
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert window.ws.selected == {0, 1}, 'Pressing a selected page must keep the group available to drag'
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    QTest.qWait(300)
    assert window.ws.selected == {1}


@pytest.mark.parametrize('selection', [{0, 2}, set(), set(range(5))])
def test_reader_scroll_does_not_replace_an_explicit_multiple_or_empty_selection(loaded_window, selection):
    window = loaded_window
    window.act_pages.setChecked(True)
    window.ws.set_selection(selection, 0 if selection else None)
    window.ws.last_preview_index = 0
    window._sync_selection()
    window._set_zoom(1.0)
    QApplication.processEvents()
    view = window.preview_view
    rectangle = view.page_rects[3]
    view.centerOn(rectangle.center().x(), rectangle.top() + view.viewport().height() / 2 - 4)
    QTest.qWait(350)
    window._reading_scrolled()
    assert window.ws.preview_index() == 3
    assert window.ws.selected == selection
    assert set(i.row() for i in window.left_view.selectedIndexes()) == selection


def test_ctrl_click_selection_is_used_by_batch_rotate_and_survives_refresh(loaded_window):
    window = loaded_window
    before = tuple(window.ws.pages)
    click_thumbnail(window, 1, Qt.KeyboardModifier.ControlModifier)
    window.rotate(90)
    assert [page.rotation for page in window.ws.pages] == [90, 90, 0, 0, 0]
    assert window.ws.selected == {0, 1}
    assert set(i.row() for i in window.left_view.selectedIndexes()) == {0, 1}
    window.ws.undo_stack.undo()
    window.refresh()
    assert tuple(window.ws.pages) == before and window.ws.selected == {0, 1}
    assert not window.ws.dirty


def test_split_and_conversion_choices_are_independent(loaded_window):
    window = loaded_window
    window.open_export_tool(1)
    assert window.split_each.isChecked()
    assert window.convert_all.isChecked()
    window.export_tools.setCurrentIndex(1)
    QApplication.processEvents()
    assert not window.split_range.isVisible()
    QTest.mouseClick(window.split_range_mode, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    assert window.split_range_mode.isChecked()
    assert window.split_range.isVisible()
    assert window.convert_all.isChecked()
    window.export_tools.setCurrentIndex(2)
    QApplication.processEvents()
    assert not window.convert_range.isVisible()
    QTest.mouseClick(window.convert_selected, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    assert window.convert_selected.isChecked()
    assert not window.convert_all.isChecked()
    assert window.split_range_mode.isChecked()
    QTest.mouseClick(window.convert_range_mode, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    assert window.convert_range.isVisible()
    QTest.mouseClick(window.convert_range, Qt.MouseButton.LeftButton)
    QTest.keyClicks(window.convert_range, '1-3,5')
    assert window.convert_button.isEnabled()
    assert window.convert_range.text() == '1-3,5'


def test_export_tools_flow_without_stretching_the_open_form(loaded_window):
    window = loaded_window
    window.open_export_tool(1)
    gaps = []
    for height in (680, 1000):
        window.resize(1100, height)
        for _ in range(3):
            QApplication.processEvents()
        tools = window.export_tools
        split_bottom = window.split_button.mapTo(tools.widget(), window.split_button.rect().bottomLeft()).y()
        named = window.split_options.named
        assert named.isVisible() and window.split_options.more.height() == named.height()
        assert 0 < named.mapTo(tools.widget(), QPoint()).y() - split_bottom <= 16
        bottom = named.mapTo(tools.widget(), named.rect().bottomLeft()).y()
        word = window.word_tool_button
        following = word.mapTo(tools.widget(), QPoint()).y()
        excel = tools.headers[2].mapTo(tools.widget(), QPoint()).y()
        assert word.isVisible() and word.height() == tools.headers[2].height()
        assert 0 <= excel - following - word.height() <= 8
        gaps.append(following - bottom)
        assert 0 < gaps[-1] <= 32, '下一项应紧跟设置，不能被空白推到底部'
    assert abs(gaps[0] - gaps[1]) <= 2
    QTest.mouseClick(tools.headers[2], Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window.convert_all.isVisible() and window.export_tools.currentIndex() == 2
    assert tools.headers[2].isChecked()
    QTest.mouseClick(tools.headers[2], Qt.MouseButton.LeftButton)
    assert tools.currentIndex() == -1
    assert all(page.isHidden() for page in tools.pages)
    assert window._tool_index == -1
    window.split_action.trigger()
    assert window.export_tools.currentIndex() == 1
    assert tools.headers[1].isChecked()


def test_export_settings_scroll_only_for_current_form(loaded_window):
    window = loaded_window
    window.resize(1100, 680)
    window.open_export_tool(2)
    window.convert_range_mode.setChecked(True)
    window.convert_range.setText('1-3')
    for _ in range(3):
        QApplication.processEvents()
    tools = window.export_tools
    scrollbar = tools.verticalScrollBar()
    long_form_scroll = scrollbar.maximum()
    assert long_form_scroll > 0
    window.convert_range.setFocus()
    QTest.keyClick(window.convert_range, Qt.Key.Key_Tab)
    QApplication.processEvents()
    assert window.convert_button.hasFocus()
    viewport = tools.viewport()
    assert viewport.rect().contains(window.convert_button.mapTo(viewport, QPoint()))
    assert viewport.rect().contains(window.convert_button.mapTo(viewport, window.convert_button.rect().bottomRight()))
    window.open_export_tool(3)
    for _ in range(3):
        QApplication.processEvents()
    assert window.compress_button.isVisible()
    assert scrollbar.maximum() < long_form_scroll, '短表单不应继承其他工具的高度'
    QTest.mouseClick(tools.headers[3], Qt.MouseButton.LeftButton)
    for _ in range(3):
        QApplication.processEvents()
    assert scrollbar.maximum() == 0, '折叠全部设置后应完整显示工具列表'


def test_translation_button_tracks_service_readiness_without_changing_preferences(loaded_window):
    from dataclasses import replace

    window = loaded_window
    assert window.translation_button.isHidden()
    assert window.act_translation.isEnabled() and window.settings_action.isEnabled()
    assert getattr(window, '_translation', None) is None
    controller = window._ensure_translation()
    configured = replace(controller.config, api_key='synthetic-session-key', privacy_accepted=True,
                         show_selection_bar=False)
    assert controller.apply_settings(configured, reading_preferences={'show_selection_bar': False})[0]
    assert window.translation_button.isVisible()
    window.stack.setCurrentIndex(1)
    assert window.translation_button.isHidden()
    window.stack.setCurrentIndex(0)
    assert window.translation_button.isVisible()
    assert controller.apply_settings(replace(controller.config, privacy_accepted=False))[0]
    assert window.translation_button.isHidden()
    assert controller.apply_settings(replace(controller.config, privacy_accepted=True, api_key=''))[0]
    assert window.translation_button.isHidden()
    assert not controller.config.show_selection_bar


def test_translation_button_retries_failed_key_read_on_activation(window, tmp_path, monkeypatch):
    from app.translation import keystore

    window._window_settings.setValue('translation/privacyAccepted', True)
    window._window_settings.setValue('translation/sessionOnlyKey', False)
    reads = []

    def read_key(*args):
        reads.append(True)
        return None if len(reads) == 1 else 'synthetic-recovered-key'

    monkeypatch.setattr(keystore, 'read_key', read_key)
    path = tmp_path / 'retry-toolbar.pdf'
    with pymupdf.open() as doc:
        doc.new_page()
        doc.save(path)
    window.ws.open_replace(window.store.load(str(path)), str(path))
    window.refresh()
    window._sync_controls()
    assert window.translation_button.isHidden() and len(reads) == 1
    for _ in range(2):
        QApplication.setActiveWindow(None)
        QApplication.processEvents()
        QApplication.setActiveWindow(window)
        QApplication.processEvents()
        assert window.translation_button.isVisible() and len(reads) == 2


def test_navigation_button_outer_edges_turn_one_page(loaded_window):
    window = loaded_window
    for button, expected in ((window.next_page, 1), (window.previous_page, 0)):
        assert button.width() == 40 and button.height() == window.page_number.height()
        assert button.iconSize() == window.first_page.iconSize()
        x = button.width() - 2 if button is window.next_page else 1
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=QPoint(x, button.height() // 2))
        assert window.ws.preview_index() == expected
    assert not window.ws.dirty


def test_zoom_labels_double_click_reset_only_the_current_view(loaded_window):
    from app.ui import PDF_LOGICAL_SCALE

    window = loaded_window
    window.go_to_page(3)
    window._set_zoom(1.5)
    QTest.mouseClick(window.zoom_label, Qt.MouseButton.LeftButton)
    QTest.mouseDClick(window.zoom_label, Qt.MouseButton.RightButton)
    # QTest sends the double-click press only. A held button defers later layout changes.
    QTest.mouseRelease(window.zoom_label, Qt.MouseButton.RightButton)
    assert window._zoom == 1.5
    QTest.mouseDClick(window.zoom_label, Qt.MouseButton.LeftButton)
    QTest.mouseRelease(window.zoom_label, Qt.MouseButton.LeftButton)
    assert window._zoom_mode == 'custom' and window.zoom_label.text() == '100%'
    assert window.preview_view.transform().m11() == pytest.approx(PDF_LOGICAL_SCALE)
    assert window.ws.preview_index() == 2
    window._set_zoom(1.25)
    window.stack.setCurrentIndex(1)
    window._set_arrange_zoom(1.5)
    QTest.mouseDClick(window.arrange_zoom_label, Qt.MouseButton.LeftButton)
    QTest.mouseRelease(window.arrange_zoom_label, Qt.MouseButton.LeftButton)
    assert window._arrange_zoom == 1 and window.arrange_zoom_label.text() == '100%'
    assert window._zoom == 1.25 and not window.ws.dirty


def test_page_navigation_and_modes_keep_document_state(loaded_window):
    window = loaded_window
    window._set_zoom(1.25)
    assert not window.previous_page.isEnabled()
    QTest.mouseClick(window.next_page, Qt.MouseButton.LeftButton)
    assert window.ws.preview_index() == 1
    window.focus_page_number()
    QTest.keyClicks(window.page_number, '4')
    QTest.keyClick(window.page_number, Qt.Key.Key_Return)
    assert window.ws.preview_index() == 3
    assert window.ws.selected == {3}
    window.ws.set_selection({1, 3}, 3)
    window._sync_selection()
    QTest.mouseClick(window.mode_buttons[1], Qt.MouseButton.LeftButton)
    assert window.stack.currentIndex() == 1
    assert [button.isChecked() for button in window.mode_buttons] == [False, True]
    QTest.mouseClick(window.mode_buttons[0], Qt.MouseButton.LeftButton)
    assert [button.isChecked() for button in window.mode_buttons] == [True, False]
    assert window.ws.selected == {1, 3}
    assert window.ws.preview_index() == 3
    assert window._zoom == 1.25
    assert not window.ws.dirty
    window.go_to_page(5)
    assert not window.next_page.isEnabled()
    window.step_page(1)
    assert window.ws.preview_index() == 4


def test_invalid_export_ranges_are_blocked_before_file_dialog(loaded_window):
    window = loaded_window
    window.open_export_tool(0)
    window.extract_range.setText('99')
    assert not window.extract_button.isEnabled()
    assert window.extract_feedback.text()
    window.extract_range.setText('1-3')
    assert window.extract_button.isEnabled()
    window.split_range_mode.setChecked(True)
    assert not window.split_button.isEnabled()
    window.split_range.setText('2-4')
    assert window.split_button.isEnabled()
    window.convert_range_mode.setChecked(True)
    window.convert_range.setText('6')
    assert not window.convert_button.isEnabled()
    window.convert_all.setChecked(True)
    assert window.convert_button.isEnabled()
    window.ws.set_selection(set(), None)
    window.extract_range.clear()
    window.convert_selected.setChecked(True)
    window._update_preview()
    assert not window.extract_button.isEnabled()
    assert not window.convert_button.isEnabled()


def test_delete_in_range_field_does_not_delete_pages(loaded_window):
    window = loaded_window
    window.open_export_tool(0)
    window.act_pages.setChecked(True)
    QApplication.processEvents()
    window.extract_range.setText('123')
    window.extract_range.setFocus()
    window.extract_range.selectAll()
    QTest.keyClick(window.extract_range, Qt.Key.Key_Delete)
    assert window.extract_range.text() == ''
    assert len(window.ws.pages) == 5
    window.left_view.setFocus()
    QTest.keyClick(window.left_view, Qt.Key.Key_Delete)
    assert len(window.ws.pages) == 4
    window.undo_action.trigger()
    QApplication.processEvents()
    assert len(window.ws.pages) == 5


def test_save_state_tracks_edit_undo_merge_and_save(loaded_window, tmp_path, monkeypatch):
    window = loaded_window
    assert window.save_state.text() == '已保存'
    window.rotate(90)
    QApplication.processEvents()
    assert window.save_state.text() == '未保存 · 保存为新文件'
    window.undo_action.trigger()
    QApplication.processEvents()
    assert window.save_state.text() == '已保存'
    window.ws.merge_pages(window.ws.pages[:1])
    window.refresh()
    assert window.save_state.text() == '未保存 · 保存为新文件'
    output = tmp_path / 'combined.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(output), ''))
    assert window.save()
    assert window.save_state.text() == '已保存'
    assert window.document_name.text() == 'combined.pdf'
    assert str(output) in window.statusBar().currentMessage()
    with pymupdf.open(output) as doc:
        assert doc.page_count == 6


def test_arrange_extract_uses_selection_and_restores_range(loaded_window, tmp_path, monkeypatch):
    window = loaded_window
    window.open_export_tool(0)
    window.ws.set_selection({1, 3}, 3)
    window.refresh()
    window.extract_range.setText('1-5')
    window.stack.setCurrentIndex(1)
    output = tmp_path / 'selected.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(output), ''))
    window.extract_selected()
    assert window.extract_range.text() == '1-5'
    assert not window.ws.dirty
    with pymupdf.open(output) as doc:
        assert doc.page_count == 2


def test_reading_toolbar_fits_the_reader_and_top_actions_stay_compact(loaded_window):
    from PyQt6.QtCore import QRect
    from PyQt6.QtWidgets import QFrame
    window = loaded_window
    window.resize(980, 680)
    QApplication.processEvents()
    # Auto-hide uses a hidden overlay parent; the panel itself stays laid out.
    assert not window.left_panel.isVisible()
    assert window.tools_panel.isHidden()
    assert window.banner.isHidden() and window.details.isHidden()
    toolbar = window.findChild(QFrame, 'workbench')
    assert toolbar.height() == 40
    assert window.mode_switch.parentWidget() is toolbar
    assert window.mode_switch.height() == 32
    assert all(button.parentWidget() is window.mode_switch for button in window.mode_buttons)
    assert all(window.mode_switch.rect().contains(button.geometry()) for button in window.mode_buttons)
    assert all(toolbar.rect().contains(QRect(button.mapTo(toolbar, QPoint()), button.size()))
               for button in window.mode_buttons)
    reader_toolbar = window.navigation_bar
    assert reader_toolbar.parentWidget() is toolbar
    assert window.width() == 980
    for widget in (window.page_number, window.zoom_label, window.previous_page, window.next_page):
        assert toolbar.rect().contains(QRect(widget.mapTo(toolbar, QPoint()), widget.size()))
    assert all(not button.text() and button.toolTip() for button in window.mode_buttons)
    canvas_top = window.preview_view.mapTo(window, QPoint()).y()
    toolbar_bottom = toolbar.mapTo(window, QPoint(0, toolbar.height())).y()
    assert window.tab_bar.isVisible() and window.tab_bar.height() == 32
    tabs_top = window.tab_bar.mapTo(window, QPoint()).y()
    tabs_bottom = window.tab_bar.mapTo(window, QPoint(0, window.tab_bar.height())).y()
    assert 0 <= tabs_top - toolbar_bottom <= 3
    assert 0 <= canvas_top - tabs_bottom <= 3


def test_page_tools_stay_one_click_with_two_tabs_and_narrow_toolbar(loaded_window, input_app, tmp_path):
    from PyQt6.QtCore import QRect
    window = loaded_window
    second = tmp_path / 'second.pdf'
    with pymupdf.open() as doc:
        for _ in range(8):
            doc.new_page()
        doc.save(second)
    assert window.open_files_in_tabs([str(second)])
    window._translation_ready = True
    window.reading_layout_actions['spread'].trigger()
    bar = window.workbench_bar
    for width, tools in [(980, False), (1050, True), (1150, False), (1400, True), (980, True)]:
        window.resize(width, 740)
        window.act_tools.setChecked(tools)
        input_app.processEvents()
        assert window.width() == width
        for button in (*window.top_page_buttons, window.aloud_button, window.translation_button,
                       window.split_tool_button, window.merge_open_button, window.theme_button):
            assert button.isVisible(), button.accessibleName()
        for row in (bar, window.tab_bar):
            controls = row.findChildren(QToolButton)
            if row is bar:
                controls.extend([window.page_number, window.page_total, window.zoom_label])
            bounds = [QRect(b.mapTo(row, QPoint()), b.size()) for b in controls if b.isVisible()]
            bounds.sort(key=lambda box: box.left())
            assert all(row.rect().contains(box) for box in bounds)
            assert all(a.right() < b.left() for a, b in zip(bounds, bounds[1:]))
    for button, rotation in zip(window.top_page_buttons, (270, 0)):
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        input_app.processEvents()
        assert window.ws.pages[0].rotation == rotation
        assert window.act_tools.isChecked()


def test_top_toolbar_page_tools_work_without_opening_side_panel(loaded_window, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QFrame
    window = loaded_window
    toolbar = window.findChild(QFrame, 'workbench')
    buttons = {b.accessibleName(): b for b in toolbar.findChildren(QToolButton)}
    for name in ('左转所选页', '右转所选页', '删除所选页', '提取所选页', '拆分文件', '页面布局'):
        assert name in buttons
    assert 'PDF 转 Excel' not in buttons
    assert window.convert_action.isEnabled()
    assert window.tools_panel.isHidden()
    QTest.mouseClick(buttons['右转所选页'], Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window.ws.pages[0].rotation == 90
    QTest.mouseClick(buttons['左转所选页'], Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window.ws.pages[0].rotation == 0
    QTest.mouseClick(buttons['删除所选页'], Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert len(window.ws.pages) == 4
    window.undo_action.trigger()
    QApplication.processEvents()
    assert len(window.ws.pages) == 5
    window.ws.set_selection({1, 3}, 3)
    window.refresh()
    output = tmp_path / 'top-toolbar-selected.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(output), ''))
    QTest.mouseClick(buttons['提取所选页'], Qt.MouseButton.LeftButton)
    with pymupdf.open(output) as doc:
        assert doc.page_count == 2
    QTest.mouseClick(buttons['拆分文件'], Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window.tools_panel.isHidden() and not window.act_tools.isChecked()
    assert window._split_menu.isVisible()
    QTest.keyClick(window._split_menu, Qt.Key.Key_Escape)
    window.act_tools.setChecked(False)
    window.showNormal()
    window.resize(980, 680)
    QApplication.processEvents()
    assert window.width() == 980
    for name in ('左转所选页', '右转所选页', '删除所选页', '提取所选页', '拆分文件', '页面布局'):
        button = buttons[name]
        assert button.isVisible()
        assert button.geometry().right() < toolbar.width()
        assert button.geometry().bottom() < toolbar.height()


@pytest.mark.parametrize('tools_visible', [False, True])
@pytest.mark.parametrize('mode', [0, 1])
def test_split_popup_keeps_sidebar_and_work_mode(loaded_window, tools_visible, mode):
    window = loaded_window
    window.act_tools.setChecked(tools_visible)
    window.stack.setCurrentIndex(mode)
    QApplication.processEvents()
    tool_index = window.export_tools.currentIndex()
    saved_visibility = window._window_settings.value('mainWindow/toolsVisible', False, type=bool)
    QTest.mouseClick(window.split_tool_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    popup = window._split_menu
    assert popup.isVisible() and QApplication.activePopupWidget() is popup
    assert popup.y() >= window.split_tool_button.mapToGlobal(QPoint(0, window.split_tool_button.height())).y()
    assert window.stack.currentIndex() == mode
    assert window.act_tools.isChecked() == tools_visible
    assert window.tools_panel.isVisible() == (tools_visible and mode == 0)
    assert window.export_tools.currentIndex() == tool_index
    if mode == 0:
        QTest.keyClick(popup, Qt.Key.Key_Escape)
    else:
        QTest.mouseClick(popup, Qt.MouseButton.LeftButton, pos=QPoint(-10, popup.height() + 10))
    QApplication.processEvents()
    assert not popup.isVisible()
    assert window._window_settings.value('mainWindow/toolsVisible', False, type=bool) == saved_visibility
    window.act_tools.setChecked(not tools_visible)
    window.stack.setCurrentIndex(0)
    QApplication.processEvents()
    assert window.tools_panel.isVisible() == (not tools_visible)


def test_split_popup_validates_options_and_exports_without_sidebar(loaded_window, tmp_path, monkeypatch):
    window = loaded_window
    QTest.mouseClick(window.split_tool_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    options = window._split_popup_options
    assert options.each.isChecked() and options.feedback.text() == '预计输出 5 个文件'
    options.every.setChecked(True)
    options.count.setValue(2)
    assert options.feedback.text() == '预计输出 3 个文件'
    options.range_mode.setChecked(True)
    options.range.setText('6')
    assert not options.button.isEnabled()
    options.range.setText('1-3,5')
    assert options.button.isEnabled() and options.feedback.text() == '预计输出 2 个文件'
    QApplication.processEvents()
    assert window._split_menu.rect().contains(options.button.mapTo(window._split_menu, options.button.rect().bottomRight()))
    QTest.keyClick(options.range, Qt.Key.Key_Escape)
    QTest.mouseClick(window.split_tool_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert options.range_mode.isChecked() and options.range.text() == '1-3,5'
    monkeypatch.setattr(QFileDialog, 'getExistingDirectory', lambda *args: '')
    options.button.click()
    assert not window._split_menu.isVisible() and window.tools_panel.isHidden()
    output = tmp_path / 'split-popup-output'
    output.mkdir()
    opened = []
    monkeypatch.setattr(QFileDialog, 'getExistingDirectory', lambda *args: str(output))
    monkeypatch.setattr(window, '_open_output_folder', opened.append)
    source = window.ws.path
    pages = list(window.ws.pages)
    QTest.mouseClick(window.split_tool_button, Qt.MouseButton.LeftButton)
    options.button.click()
    assert not window._split_menu.isVisible() and not window.act_tools.isChecked()
    assert window.ws.path == source and window.ws.pages == pages
    assert opened == [str(output)]
    paths = sorted(output.glob('*.pdf'))
    assert len(paths) == 2
    for path, expected in zip(paths, (3, 1)):
        with pymupdf.open(path) as doc:
            assert doc.page_count == expected


def test_continuous_scroll_updates_page_without_jumping(loaded_window):
    window = loaded_window
    view = window.preview_view
    window._set_zoom(0.5)
    window._update_preview()
    QApplication.processEvents()
    assert len(view.page_rects) == 5
    assert view.sceneRect().height() > view.page_rects[0].height() * 5
    # 同一视口同时跨过两页，滚动不把视口强制吸附到页顶。
    scale = view.transform().m11()
    bar = view.verticalScrollBar()
    bar.setValue(round((view.page_rects[1].top() + 120) * scale))
    before = bar.value()
    window._reading_scrolled()
    assert window.ws.preview_index() == 1
    assert window.page_number.value() == 2
    assert abs(bar.value() - before) <= 1
    visible = view.mapToScene(view.viewport().rect()).boundingRect()
    assert sum(r.intersects(visible) for r in view.page_rects) >= 2
    window.go_to_page(4)
    window._reading_scrolled()
    assert window.page_number.value() == 4
    window.step_page(-1)
    window._reading_scrolled()
    assert window.page_number.value() == 3
    assert not window.ws.dirty


@pytest.mark.parametrize('translation_visible', (False, True))
def test_continuous_scroll_uses_the_page_that_dominates_the_viewport(loaded_window, translation_visible):
    from app.translation.config import TranslationSettings

    window = loaded_window
    view = window.preview_view
    window._set_zoom(1.0)
    window.act_translation.setChecked(translation_visible)
    if translation_visible:
        window._translation.config = TranslationSettings(api_key='test-page-key', privacy_accepted=True)
        window._translation.sync_page(force=True)
    window.go_to_page(4)
    QApplication.processEvents()
    last = view.page_rects[4]
    bar = view.verticalScrollBar()
    bar.setValue(round((last.top() - 130) * view.transform().m11()))
    before = bar.value()
    visible = view.mapToScene(view.viewport().rect()).boundingRect()
    assert visible.intersects(view.page_rects[3])
    assert visible.intersected(last).height() > visible.height() / 2

    window._reading_scrolled()
    window._reading_scrolled()  # Settle without reverting to the previous page.
    assert window.ws.preview_index() == 4 and window.page_number.value() == 5
    assert abs(bar.value() - before) <= 1
    if translation_visible:
        assert window._translation.panel.primary_btn.text() == '翻译第 5 页'

    window.go_to_page(4)
    window._reading_scrolled()
    assert window.page_number.value() == 4


def test_continuous_layout_tracks_rotation_and_deletion(loaded_window):
    window = loaded_window
    before = window.preview_view.page_rects[0]
    window.rotate(90)
    window.refresh()
    assert window.preview_view.page_rects[0].width() == before.height()
    window.delete_pages()
    window.refresh()
    assert len(window.preview_view.page_rects) == 4
    window.undo_action.trigger()
    window.refresh()
    assert len(window.preview_view.page_rects) == 5


def test_open_pdf_preserves_normal_window_size(loaded_window):
    window = loaded_window
    window.showNormal()
    window.resize(1100, 900)
    QApplication.processEvents()
    before = window.size()
    window._ingest([window.ws.path], replace=True)
    QApplication.processEvents()
    assert not window.isMaximized() and window.size() == before


@pytest.mark.parametrize('width,height', [(842, 595), (595, 842)])
def test_single_page_fit_does_not_create_scrollbar_resize_loop(window, input_app, tmp_path, width, height):
    source = tmp_path / 'single-page.pdf'
    with pymupdf.open() as doc:
        doc.new_page(width=width, height=height)
        doc.save(source)
    window.resize(980 if width > height else 1400, 1000)
    assert window.open_files_in_tabs([str(source)])
    QTest.qWait(250)

    view = window.preview_view
    assert window._zoom_mode == 'page'
    assert not view.horizontalScrollBar().isVisible()
    assert not view.verticalScrollBar().isVisible()
    assert view.sceneRect().width() * view.transform().m11() <= view.viewport().width() - 2
    assert view.sceneRect().height() * view.transform().m11() <= view.viewport().height() - 2
    stable = (view.viewport().size(), view.transform().m11())
    for _ in range(3):
        input_app.processEvents()
        QTest.qWait(20)
        assert (view.viewport().size(), view.transform().m11()) == stable
    assert not window._view_zoom_timer.isActive()
    window._set_zoom(2)
    assert view.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert view.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    window._set_zoom_mode('width')
    QTest.qWait(250)
    assert not view.horizontalScrollBar().isVisible()
    stable = (view.viewport().size(), view.transform().m11())
    for _ in range(3):
        input_app.processEvents()
        QTest.qWait(20)
        assert (view.viewport().size(), view.transform().m11()) == stable


def test_reopening_recent_multi_page_pdf_keeps_fit_width_stable(window, tmp_path):
    source = tmp_path / 'recent-wide-pages.pdf'
    page_width = 1000
    with pymupdf.open() as doc:
        for _ in range(2):
            doc.new_page(width=page_width, height=350)
        doc.save(source)
    window._window_settings.setValue('reading/defaultZoomMode', 'width')
    assert window.open_files_in_tabs([str(source)])
    QTest.qWait(160)

    view = window.preview_view
    full_viewport = view.maximumViewportSize()
    scrollbar_width = view.verticalScrollBar().sizeHint().width()
    # Place the document height between the two fit sizes produced when the scrollbar toggles.
    available_width = full_viewport.width() - 24 - scrollbar_width / 2
    threshold = round(view.scene().sceneRect().height() * available_width / page_width + 24)
    target_height = window.height() - full_viewport.height() + threshold
    window.close_current_file()
    window.resize(window.width(), target_height)
    QTest.qWait(35)

    recent = window.recent_files.files
    QTest.mouseClick(recent.viewport(), Qt.MouseButton.LeftButton,
                     pos=recent.visualItemRect(recent.item(0)).center())
    assert window.ws.path == str(source)
    assert window._zoom_mode == 'width'
    QTest.qWait(320)
    stable = (view.viewport().size(), view.transform().m11())
    for _ in range(10):
        QTest.qWait(11)
        assert (view.viewport().size(), view.transform().m11()) == stable
    assert not window._view_zoom_timer.isActive()


@pytest.mark.parametrize('mode', ('page', 'width', 'custom'))
def test_sidebar_resize_defers_zoom_until_qt_finishes_layout(loaded_window, monkeypatch, mode):
    from app.ui import PDF_LOGICAL_SCALE

    window = loaded_window
    window.immersive.auto_action.setChecked(False)
    window.act_pages.setChecked(True)
    window._set_zoom(1)
    window._set_zoom_mode(mode)
    QTest.qWait(220)
    view = window.preview_view
    current = window.ws.preview_index()
    calls = []
    resizing = False
    original = window.zoom_label.setText

    def record_zoom(text):
        calls.append(resizing)
        original(text)

    monkeypatch.setattr(window.zoom_label, 'setText', record_zoom)
    splitter = window.left_panel.parentWidget()
    resizing = True
    for width in (170, 240, 185, 250):
        splitter.setSizes([width, 820, 0])
    resizing = False
    assert not calls, '调整侧栏时不能在 Qt 的 Resize 调用栈中修改缩放和滚动范围'

    QTest.qWait(220)
    assert calls and not any(calls)
    rect = view.spread_rect(current)
    factor = PDF_LOGICAL_SCALE
    if mode in ('page', 'width'):
        factor = (view.viewport().width() - 24) / rect.width()
        if mode == 'page':
            factor = min(factor, (view.viewport().height() - 24) / rect.height())
    assert view.transform().m11() == pytest.approx(factor)
    assert window.ws.preview_index() == current
    assert window._zoom_mode == mode
    assert not window.ws.dirty


def test_arrange_can_zoom_past_three_hundred_percent(loaded_window):
    window = loaded_window
    window.stack.setCurrentIndex(1)
    window._set_arrange_zoom(3)
    before = window.arrange_view.iconSize().width()
    window.arrange_zoom_in()
    assert window._arrange_zoom > 3
    assert window.arrange_view.iconSize().width() > before
    window.arrange_zoom_out()
    assert window._arrange_zoom == 3


def test_double_click_arranged_page_opens_it_for_reading(loaded_window):
    window = loaded_window
    window._set_zoom(1.25)
    window.stack.setCurrentIndex(1)
    QApplication.processEvents()
    index = window.model.index(2)
    window.arrange_view.scrollTo(index)
    QApplication.processEvents()
    position = window.arrange_view.visualRect(index).center()
    QTest.mouseClick(window.arrange_view.viewport(), Qt.MouseButton.LeftButton, pos=position)
    QTest.mouseDClick(window.arrange_view.viewport(), Qt.MouseButton.LeftButton, pos=position)
    QTest.mouseRelease(window.arrange_view.viewport(), Qt.MouseButton.LeftButton, pos=position)
    QApplication.processEvents()
    assert window.stack.currentIndex() == 0
    assert window.page_number.value() == 3
    assert window.ws.selected == {2}
    assert window._zoom == 1.25
    window._reading_scrolled()
    assert window.ws.preview_index() == 2
    assert not window.ws.dirty


def test_reading_settings_stay_available_from_the_view_menu(loaded_window):
    window = loaded_window
    view_menu = next(action.menu() for action in window._menubar.actions() if action.text() == '视图')
    assert window.reading_layout_menu.menuAction() in view_menu.actions()
    assert window.reading_layout_menu is not window.reading_orb.settings_menu
    assert window.reading_orb.visibility_action in view_menu.actions()
    assert window.reading_orb.hide_action in window.reading_orb.settings_menu.actions()
    window.reading_zoom_actions['width'].trigger()
    assert window._zoom_mode == 'width'
    assert window.reading_zoom_actions['width'].isChecked()
    window._set_zoom(1.25)
    assert window.reading_zoom_actions['custom'].isChecked()


def test_zoom_below_ten_percent_stays_in_reading_at_minimum(loaded_window):
    window = loaded_window
    window.go_to_page(3)
    window._set_zoom(0.20)
    assert window.stack.currentIndex() == 0
    window._set_zoom(0.10)
    assert window.stack.currentIndex() == 0
    window.zoom_out()
    assert window.stack.currentIndex() == 0
    assert window._zoom == 0.10
    assert window.zoom_label.text() == '10%'
    assert window.ws.preview_index() == 2
    assert not window.ws.dirty
    window.stack.setCurrentIndex(0)
    assert window.stack.currentIndex() == 0
    assert window._zoom == 0.10
    from app.ui import PDF_LOGICAL_SCALE
    expected = PDF_LOGICAL_SCALE * 0.10
    assert abs(window.preview_view.transform().m11() - expected) < 0.001


def test_zoom_motion_retargets_from_the_visible_scale_without_reselecting_pages(loaded_window, monkeypatch):
    from app.ui import PDF_LOGICAL_SCALE

    window = loaded_window
    window.go_to_page(3)
    window._set_zoom(1)
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: 160)
    view = window.preview_view
    window.zoom_in()
    assert window._zoom == 1.25
    assert window._zoom_animation_running()
    assert view.transform().m11() == pytest.approx(PDF_LOGICAL_SCALE)
    window._zoom_animation.setCurrentTime(80)
    midway = view.transform().m11()
    assert PDF_LOGICAL_SCALE < midway < 1.25 * PDF_LOGICAL_SCALE
    window._apply_view_zoom()  # A new preview image must not snap to the target.
    assert window._zoom_animation_running()
    assert view.transform().m11() == pytest.approx(midway)
    window.zoom_in()
    assert window._zoom == 1.562
    assert view.transform().m11() == pytest.approx(midway)
    window._reading_scrolled()
    assert window.ws.preview_index() == 2
    window._zoom_animation.setCurrentTime(window._zoom_animation.duration())
    assert not window._zoom_animation_running()
    assert view.transform().m11() == pytest.approx(window._zoom * PDF_LOGICAL_SCALE)
    assert window.ws.preview_index() == 2
    assert not window.ws.dirty


def test_zoom_respects_disabled_motion_and_cancels_when_leaving_reading(loaded_window, monkeypatch):
    from app.ui import PDF_LOGICAL_SCALE

    window = loaded_window
    window._set_zoom(1)
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: 0)
    window.zoom_in()
    assert not window._zoom_animation_running()
    assert window.preview_view.transform().m11() == pytest.approx(1.25 * PDF_LOGICAL_SCALE)
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: 160)
    window.zoom_in()
    assert window._zoom_animation_running()
    window.stack.setCurrentIndex(1)
    assert not window._zoom_animation_running()
    window.stack.setCurrentIndex(0)
    assert window.preview_view.transform().m11() == pytest.approx(window._zoom * PDF_LOGICAL_SCALE)
    window.zoom_out()
    assert window._zoom_animation_running()
    assert window.close_tab(window._active_tab_id)
    assert not window._zoom_animation_running()
    assert not window.ws.pages


def test_beginning_a_reader_gesture_keeps_the_current_visible_zoom(loaded_window, monkeypatch):
    from app.ui import PDF_LOGICAL_SCALE

    window = loaded_window
    window._set_zoom(1)
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: 160)
    window.zoom_in()
    window._zoom_animation.setCurrentTime(60)
    visible_scale = window.preview_view.transform().m11()
    monkeypatch.setattr(window.reader_interaction, 'busy_gesture', lambda **kwargs: True)
    window._zoom_animation.setCurrentTime(80)
    assert not window._zoom_animation_running()
    assert window.preview_view.transform().m11() == pytest.approx(visible_scale)
    assert window._zoom * PDF_LOGICAL_SCALE == pytest.approx(visible_scale)
    assert not window.ws.dirty


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows native window commands')
def test_caption_maximize_and_restore_use_windows_commands(window, monkeypatch):
    from PyQt6.QtGui import QGuiApplication

    commands = []
    def show(hwnd, command):
        commands.append(command)
        return 1
    monkeypatch.setattr(QGuiApplication, 'platformName', lambda: 'windows')
    monkeypatch.setattr(ctypes.windll.user32, 'ShowWindow', show)
    monkeypatch.setattr(window, '_enable_native_frame', lambda: None)
    monkeypatch.setattr(window, 'isMaximized', lambda: False)
    window._toggle_max()
    monkeypatch.setattr(window, 'isMaximized', lambda: True)
    window._toggle_max()
    assert commands == [3, 9]  # SW_MAXIMIZE, SW_RESTORE


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows maximized client bounds')
@pytest.mark.parametrize('work_area', [(0, 0, 1920, 1040), (-1920, -300, 0, 740), (40, 0, 1920, 1080)])
def test_native_maximized_content_stays_inside_the_monitor_work_area(window, monkeypatch, work_area):
    import ctypes.wintypes as wt
    from app.ui import WM_NCCALCSIZE

    def monitor_info(handle, info):
        info._obj.rcWork = wt.RECT(*work_area)
        return 1
    monkeypatch.setattr(ctypes.windll.user32, 'IsZoomed', lambda hwnd: 1)
    monkeypatch.setattr(ctypes.windll.user32, 'MonitorFromWindow', lambda hwnd, flags: 1)
    monkeypatch.setattr(ctypes.windll.user32, 'GetMonitorInfoW', monitor_info)
    left, top, right, bottom = work_area
    rect = wt.RECT(left - 8, top - 8, right + 8, bottom + 8)
    msg = wt.MSG()
    msg.hWnd, msg.message, msg.wParam = 1, WM_NCCALCSIZE, 1
    msg.lParam = ctypes.addressof(rect)
    assert window.nativeEvent(b'windows_generic_MSG', ctypes.addressof(msg)) == (True, 0)
    assert (rect.left, rect.top, rect.right, rect.bottom) == work_area


def _send_ctrl_wheel(target, pos, delta_y):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QWheelEvent

    pos_f = QPointF(pos)
    global_pos = QPointF(target.mapToGlobal(pos_f.toPoint()))
    event = QWheelEvent(
        pos_f,
        global_pos,
        QPoint(0, 0),
        QPoint(0, delta_y),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.ControlModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(target, event)
    return event


@pytest.mark.parametrize('duration', [0, 160])
def test_ctrl_wheel_zoom_anchors_under_mouse_cursor_in_and_out(loaded_window, monkeypatch, duration):
    from PyQt6.QtCore import QPointF

    window = loaded_window
    window.go_to_page(2)
    window._set_zoom(2.0)
    QApplication.processEvents()
    view = window.preview_view
    view.centerOn(view.page_rects[1].center())
    QApplication.processEvents()
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: duration)

    vp = view.viewport()
    anchor_in = QPointF(vp.width() * 0.78, vp.height() * 0.28)
    scene_before_in = view.viewportTransform().inverted()[0].map(anchor_in)
    center_before_in = view.mapToScene(vp.rect().center())

    _send_ctrl_wheel(vp, anchor_in, 120)
    # Ctrl+滚轮缩放应即时落位，不产生动画拖尾。
    assert not window._zoom_animation_running()
    QApplication.processEvents()
    mapped_in = view.viewportTransform().map(scene_before_in)
    assert abs(mapped_in.x() - anchor_in.x()) <= 1.0
    assert abs(mapped_in.y() - anchor_in.y()) <= 1.0
    center_after_in = view.mapToScene(vp.rect().center())
    assert (center_after_in - center_before_in).manhattanLength() > 20

    anchor_out = QPointF(vp.width() * 0.25, vp.height() * 0.72)
    scene_before_out = view.viewportTransform().inverted()[0].map(anchor_out)
    _send_ctrl_wheel(vp, anchor_out, -120)
    assert not window._zoom_animation_running()
    QApplication.processEvents()
    mapped_out = view.viewportTransform().map(scene_before_out)
    assert abs(mapped_out.x() - anchor_out.x()) <= 1.0
    assert abs(mapped_out.y() - anchor_out.y()) <= 1.0


def test_rapid_ctrl_wheel_retargets_around_live_mouse_position(loaded_window, monkeypatch):
    from PyQt6.QtCore import QPointF

    window = loaded_window
    window.go_to_page(2)
    window._set_zoom(2.0)
    QApplication.processEvents()
    view = window.preview_view
    view.centerOn(view.page_rects[1].center())
    QApplication.processEvents()
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: 160)

    vp = view.viewport()
    # Interrupt an active toolbar zoom animation with Ctrl+wheel at a moved cursor position.
    window.zoom_in()
    assert window._zoom_animation_running()
    window._zoom_animation.setCurrentTime(60)
    moves = [
        (QPointF(vp.width() * 0.72, vp.height() * 0.30), 120),
        (QPointF(vp.width() * 0.24, vp.height() * 0.76), -120),
        (QPointF(vp.width() * 0.80, vp.height() * 0.68), 120),
        (QPointF(vp.width() * 0.28, vp.height() * 0.22), -120),
        (QPointF(vp.width() * 0.62, vp.height() * 0.44), 120),
    ]
    for anchor, delta in moves:
        scene_pt = view.viewportTransform().inverted()[0].map(anchor)
        _send_ctrl_wheel(vp, anchor, delta)
        assert not window._zoom_animation_running()
        QApplication.processEvents()
        QApplication.processEvents()
        mapped = view.viewportTransform().map(scene_pt)
        assert abs(mapped.x() - anchor.x()) <= 1.0
        assert abs(mapped.y() - anchor.y()) <= 1.0


@pytest.mark.parametrize('pages, size', [
    (3, (595, 842)),
    (1, (1191, 842)),
])
def test_ctrl_wheel_zoom_from_fit_page_anchors_from_first_step(window, tmp_path, monkeypatch, pages, size):
    from PyQt6.QtCore import QPointF

    path = tmp_path / f'fit-page-{pages}-{size[0]}x{size[1]}.pdf'
    with pymupdf.open() as doc:
        for _ in range(pages):
            doc.new_page(width=size[0], height=size[1])
        doc.save(path)
    window.resize(1400, 900)
    window._ingest([str(path)], replace=True)
    QApplication.processEvents()
    window._set_zoom_mode('page', animate=False)
    QApplication.processEvents()
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: 160)

    view = window.preview_view
    vp = view.viewport()
    page0 = view.page_rects[0]
    page_pt = QPointF(page0.left() + page0.width() * 0.82, page0.top() + page0.height() * 0.22)
    cursor = view.viewportTransform().map(page_pt)

    for _ in range(5):
        scene_before = view.viewportTransform().inverted()[0].map(cursor)
        _send_ctrl_wheel(vp, cursor, 120)
        assert not window._zoom_animation_running()
        QApplication.processEvents()
        QApplication.processEvents()
        mapped = view.viewportTransform().map(scene_before)
        assert abs(mapped.x() - cursor.x()) <= 1.0
        assert abs(mapped.y() - cursor.y()) <= 1.0

    # A delayed preview refresh calling _apply_view_zoom() must not yank the page back to center.
    scene_after = view.viewportTransform().inverted()[0].map(cursor)
    window._apply_view_zoom()
    QApplication.processEvents()
    mapped_post = view.viewportTransform().map(scene_after)
    assert abs(mapped_post.x() - cursor.x()) <= 1.0
    assert abs(mapped_post.y() - cursor.y()) <= 1.0

    # A late viewport Resize arriving after the initial event tick must still re-pin the anchor.
    from PyQt6.QtGui import QResizeEvent
    scene_late = view.viewportTransform().inverted()[0].map(cursor)
    _send_ctrl_wheel(vp, cursor, 120)
    QApplication.processEvents()
    assert window._pending_anchor_pin is not None
    # Simulate scrollbar-induced scroll drift before a late Resize event arrives.
    if view.verticalScrollBar().maximum() > view.verticalScrollBar().minimum():
        view.verticalScrollBar().setValue(view.verticalScrollBar().value() + 6)
    QApplication.sendEvent(vp, QResizeEvent(vp.size(), vp.size()))
    QApplication.processEvents()
    mapped_late = view.viewportTransform().map(scene_late)
    assert abs(mapped_late.x() - cursor.x()) <= 1.0
    assert abs(mapped_late.y() - cursor.y()) <= 1.0

    # Unanchored toolbar zoom inside custom mode must clear stale cursor padding.
    window._set_zoom_mode('page', animate=False)
    QApplication.processEvents()
    cursor_edge = view.viewportTransform().map(page_pt)
    _send_ctrl_wheel(vp, cursor_edge, 120)
    QApplication.processEvents()
    assert any(pad > 0.0 for pad in window._custom_zoom_padding)
    window.zoom_in()
    if window._zoom_animation_running():
        window._zoom_animation.setCurrentTime(window._zoom_animation.duration())
    QApplication.processEvents()
    assert window._custom_zoom_padding == (0.0, 0.0)


def test_toolbar_zoom_still_anchors_around_viewport_center(loaded_window, monkeypatch):
    from PyQt6.QtCore import QPointF

    window = loaded_window
    window.go_to_page(2)
    window._set_zoom(2.0)
    QApplication.processEvents()
    view = window.preview_view
    view.centerOn(view.page_rects[1].center())
    QApplication.processEvents()
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: 160)

    vp = view.viewport()
    # First perform a cursor-anchored Ctrl+wheel zoom so any stale anchor would show up.
    _send_ctrl_wheel(vp, QPointF(vp.width() * 0.8, vp.height() * 0.2), 120)
    QApplication.processEvents()

    center_before = view.mapToScene(vp.rect().center())
    window.zoom_in()
    assert window._zoom_animation_running()
    window._zoom_animation.setCurrentTime(window._zoom_animation.duration())
    center_after = view.mapToScene(vp.rect().center())
    assert abs(center_after.x() - center_before.x()) <= 1.5
    assert abs(center_after.y() - center_before.y()) <= 1.5


def test_reflow_ctrl_wheel_forwards_viewport_anchored_position(loaded_window, monkeypatch):
    from PyQt6.QtCore import QPointF
    from app.translation.reflow import ReflowedPage

    window = loaded_window
    window.go_to_page(2)
    window._set_zoom(2.0)
    QApplication.processEvents()
    view = window.preview_view
    view.centerOn(view.page_rects[1].center())
    QApplication.processEvents()
    monkeypatch.setattr(window.immersive, '_animation_duration', lambda: 0)

    vp = view.viewport()
    reflow = ReflowedPage(view)
    try:
        reflow.setGeometry(120, 90, 320, 260)
        reflow.show()
        local_pos = QPointF(210.0, 140.0)
        expected_vp_pos = local_pos + QPointF(reflow.pos())
        scene_before = view.viewportTransform().inverted()[0].map(expected_vp_pos)
        _send_ctrl_wheel(reflow, local_pos, 120)
        mapped = view.viewportTransform().map(scene_before)
        assert abs(mapped.x() - expected_vp_pos.x()) <= 1.5
        assert abs(mapped.y() - expected_vp_pos.y()) <= 1.5
    finally:
        reflow.deleteLater()


def test_maximized_and_fullscreen_layout_buttons_share_actions_and_restore_dropdown(loaded_window, monkeypatch):
    window = loaded_window
    window.act_pages.setChecked(False)
    # The default offscreen screen is 800 px wide. Keep a desktop-sized viewport.
    monkeypatch.setattr(window, 'isMaximized', lambda: True)
    window.resize(1440, 900)
    QApplication.processEvents()
    strip = window.reading_layout_strip
    assert strip.isVisible() and window.reading_layout_button.isHidden()
    immersive = window.immersive
    for current in [strip, immersive.layout_strip]:
        if current is immersive.layout_strip:
            immersive.fullscreen_action.setChecked(True)
            QApplication.processEvents()
            assert not window.workbench_bar.isVisible()
            assert immersive.fullscreen_bar.geometry().right() < immersive.surface.width()
            assert immersive.exit_button.isVisible() and not current.geometry().intersects(immersive.exit_button.geometry())
        buttons = current.findChildren(QToolButton)
        assert len(buttons) == 3 and all(b.isVisible() and b.height() == 28 for b in buttons)
        for button, (mode, action) in zip(buttons, window.reading_layout_actions.items()):
            assert button.defaultAction() is action and button.accessibleName() == action.text()
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            QApplication.processEvents()
            assert window._reading_layout == mode
            assert [b for b in buttons if b.isChecked()] == [button]
    immersive.exit_button.click()
    QApplication.processEvents()
    assert not immersive.fullscreen_bar.isVisible() and strip.isVisible()
    window.resize(980, 680)
    QApplication.processEvents()
    assert not strip.isVisible() and window.reading_layout_button.isVisible()
    monkeypatch.setattr(window, 'isMaximized', lambda: False)
    window.resize(1440, 900)
    QApplication.processEvents()
    assert not strip.isVisible() and window.reading_layout_button.isVisible()
    assert '四页预览' in window.reading_layout_button.toolTip() and not window.ws.dirty


def test_toolbar_fit_toggle_layout_dropdown_and_compact_page_total(loaded_window):
    window = loaded_window
    window.act_pages.setChecked(False)
    window.resize(1400, 900)
    QApplication.processEvents()
    assert window.page_total.text() == '/ 5'
    assert window._zoom_mode == 'page'
    assert window.zoom_fit_button.accessibleName() == '适合宽度'

    QTest.mouseClick(window.zoom_fit_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._zoom_mode == 'width'
    assert window.zoom_fit_button.accessibleName() == '适合页面'

    QTest.mouseClick(window.zoom_fit_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._zoom_mode == 'page'
    assert window.zoom_fit_button.accessibleName() == '适合宽度'

    # From manual zoom, clicking returns to fit-width first, then toggles to fit-page.
    window._set_zoom(1.35)
    QApplication.processEvents()
    assert window._zoom_mode == 'custom'
    assert window.zoom_fit_button.accessibleName() == '适合宽度'
    QTest.mouseClick(window.zoom_fit_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._zoom_mode == 'width'

    menu = window.reading_layout_button.menu()
    assert menu is window.reading_layout_toolbar_menu
    for action in window.reading_layout_actions.values():
        assert action in menu.actions()
    window.reading_layout_actions['spread'].trigger()
    QApplication.processEvents()
    assert window._reading_layout == 'spread'
    assert '双页对开' in window.reading_layout_button.toolTip()
    assert window.page_total.text() == '–2 / 5'
    window.reading_layout_actions['four'].trigger()
    QApplication.processEvents()
    assert window._reading_layout == 'four'
    assert '四页预览' in window.reading_layout_button.toolTip()
    window.reading_layout_actions['single'].trigger()
    QApplication.processEvents()
    assert window._reading_layout == 'single'
    assert window.page_total.text() == '/ 5'
