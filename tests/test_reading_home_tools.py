"""Reader history, tools and shortcut behavior with generated files and isolated settings."""
import os

import pymupdf as p
import pytest
from PyQt6 import sip
from PyQt6.QtCore import QPoint, QPointF, QSettings, QThread, Qt
from PyQt6.QtGui import QDesktopServices, QKeySequence
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLineEdit

from app.readinghistory import ReadingHistory
from app.shortcutui import ShortcutDialog
from app.recentui import ReadingHistoryDialog
from app.ui import MainWindow
from app import ui


@pytest.fixture(scope='session')
def app():
    return QApplication.instance() or QApplication([])


def generated(path, pages=6):
    with p.open() as doc:
        for number in range(pages):
            page = doc.new_page(width=300, height=600)
            page.insert_text((30, 60), f'Generated reader page {number + 1}')
        page = doc[0]
        page.insert_link(dict(kind=p.LINK_URI, **{'from': p.Rect(25, 40, 220, 70)},
                              uri='https://example.invalid/generated-only'))
        doc.save(path)
    return str(path)


def dispose(window):
    if sip.isdeleted(window):
        return
    for tab in window._tabs:
        tab.ws.reset()
    window.close()
    QApplication.processEvents()


@pytest.fixture
def reader(app, tmp_path):
    window = MainWindow()
    window.resize(1200, 850)
    window.show()
    window.activateWindow()
    assert window.open_files_in_tabs([generated(tmp_path / 'generated.pdf')])
    app.processEvents()
    yield window
    dispose(window)


def test_history_is_bounded_deduplicated_and_checks_missing_off_the_ui_thread(app, tmp_path, monkeypatch):
    settings = QSettings(str(tmp_path / 'history.ini'), QSettings.Format.IniFormat)
    history = ReadingHistory(settings)
    paths = [str(tmp_path / f'generated-{number}.pdf') for number in range(51)]
    for path in paths:
        history.touch(path)
    assert len(history.entries) == 50
    assert history.find(paths[0]) is None
    history.remember(paths[10], 4, .35)
    history.touch(paths[10])
    assert len(history.entries) == 50 and history.entries[0]['page'] == 4
    reopened = ReadingHistory(settings)
    assert reopened.entries == history.entries
    existing = generated(tmp_path / 'exists.pdf', 1)
    unavailable = str(tmp_path / 'temporarily-unavailable.pdf')
    share = r'\\unavailable.invalid\generated\document.pdf'
    history.remove(paths)
    for path in (existing, paths[0], unavailable, share):
        history.touch(path)
    original_stat = os.stat
    visited = []

    def stat(path, *args, **kwargs):
        if str(path) in (str(existing), paths[0], unavailable, share):
            visited.append(QThread.currentThread() != app.thread())
        if str(path) == unavailable:
            raise PermissionError('Generated unavailable-path case')
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr('app.readinghistory.os.stat', stat)
    history.check_missing()
    for _ in range(100):
        app.processEvents()
        if not history._checking:
            break
        QTest.qWait(10)
    assert not history._checking
    assert history.find(paths[0]) is None
    assert history.find(existing) and history.find(unavailable) and history.find(share)
    assert visited and all(visited)


def test_empty_home_actions_and_return_from_history(app, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QDialog, QFileDialog
    from app.exportdialogs import ImageImportDialog

    source = generated(tmp_path / 'first.pdf')
    calls = []
    monkeypatch.setattr(QFileDialog, 'getOpenFileNames', lambda host, title, *_: (calls.append(title) or [], ''))
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *_: (source, 'PDF'))
    monkeypatch.setattr(ImageImportDialog, 'exec', lambda d: calls.append(d.windowTitle()) or QDialog.DialogCode.Rejected)
    window = MainWindow(resume_last=False)
    monkeypatch.setattr(window, 'open_shell_files', lambda paths, mode: calls.append((paths, mode)))
    try:
        window.resize(980, 680)
        window.show()
        app.processEvents()
        home = window.preview_empty
        assert home.open_button.isVisible() and home.recent.isHidden()
        assert home.picture.isVisible() and home.shortcuts.isVisible()
        assert home.open_button.height() == home.find_button.height()
        assert home.open_button.y() == home.find_button.y()
        assert home.find_button.geometry().right() < home.open_button.x()
        assert len(home.footer_actions) == 5
        assert all(b.isVisible() and b.text() == b.accessibleName() for b in home.footer_actions)
        assert home.footer_actions[-1].text() == window.support_action.text()
        assert len(home.tasks) == 6
        tools = [home.task_rows.itemAt(i).widget() for i in range(home.task_rows.count())]
        assert set(tools) == {*home.tasks, home.named_split}
        for i, button in enumerate(tools):
            assert button.name.text() == button.accessibleName()
            assert button.rect().contains(button.name.geometry())
            assert all(not button.geometry().intersects(other.geometry()) for other in tools[i+1:])
        for left, right in zip(tools, tools[1:]):
            assert left.y() == right.y() and left.height() == right.height()
            assert left.geometry().right() < right.x()
        assert home.toolbox.geometry().bottom() < home.content.geometry().top() + home.saved_workflows.y()
        for button in home.tasks:
            assert button.isVisible() and button.accessibleName() == button.toolTip()
            if button.task not in ('merge', 'split', 'images', 'print'):
                continue
            button.setFocus()
            QTest.keyClick(button, Qt.Key.Key_Space)
        assert calls == ['合并 PDF / 图片', ([source], 'split'), '图片转 PDF', '批量打印']
        window.reading_history.touch(source)
        assert home.recent.isVisible() and home.recent.files.count() == 1
        assert home.shortcuts.isVisible()
        window.reading_history.clear()
        assert home.shortcuts.isVisible() and home.recent.isHidden()
        assert home.recent.files.count() == 0
        app.processEvents()
        assert home.tasks[0].y() == home.named_split.y()
    finally:
        dispose(window)


@pytest.mark.parametrize('count', [1, 2, 6])
def test_saved_drop_targets_fit_the_minimum_window(app, tmp_path, monkeypatch, count):
    from app import workflowlibrary
    entries = [workflowlibrary.SavedWorkflow(tmp_path / f'{i}.json', f'单据归档 {i}',
                                            (0, 0, 0, 0), '自动转正 → 识别指定内容 → 重命名')
               for i in range(count)]
    monkeypatch.setattr(workflowlibrary, 'saved_workflows', lambda: entries)
    window = MainWindow(resume_last=False, standby=True)
    try:
        window.resize(980, 680)
        window.show()
        app.processEvents()
        home = window.preview_empty
        flows = home.saved_workflows
        assert flows.amount.text() == str(count)
        assert flows.manage.text() == '选择常用流程'
        if count < 3:
            assert flows.scroll.viewport().height() >= flows.height() * .77
        assert flows.scroll.verticalScrollBar().maximum() == 0
        assert home.rect().contains(flows.mapTo(home, flows.rect().bottomRight()))
        for i, entry in enumerate(entries):
            target = flows.row.itemAt(i).widget()
            assert target.isVisible() and target.isEnabled() and target.acceptDrops()
            assert target.item is entry and target.height() >= 44
            assert flows.scroll.viewport().rect().contains(target.geometry())
            if count < 3:
                assert target.step_list.isVisible()
                assert target.step_list.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert all(button.isVisible() for button in home.footer_actions)
    finally:
        dispose(window)


def test_disabling_history_hides_existing_entries_and_suspends_recording_and_resume(app, tmp_path):
    from app.settingsui import SettingsCenterDialog
    first, second = (generated(tmp_path / name) for name in ('first.pdf', 'second.pdf'))
    window = MainWindow(resume_last=False)
    window.show()
    window.reading_history.touch(first)
    window.reading_history.remember(first, 3)
    window.recent_files.resume.setChecked(True)
    other = ReadingHistory(window._window_settings)
    dialog = SettingsCenterDialog(window)
    try:
        dialog.history_switch.click()
        assert not dialog.resume_last_switch.isEnabled()
        assert window.reading_history.entries
        dialog.apply_button.click()
        assert window.recent_files.isHidden() and not window.recent_files.files.count()
        assert window.preview_empty.shortcuts.isVisible()
        assert not window.reading_history.entries
        other.touch(second)
        other.remember(first, 1)
        other.clear()
        assert not other.entries
    finally:
        dialog.close()
        dispose(window)
    restarted = MainWindow()
    restarted.show()
    app.processEvents()
    dialog = SettingsCenterDialog(restarted)
    try:
        assert not restarted.ws.pages and restarted.recent_files.isHidden()
        assert not dialog.history_switch.isChecked()
        assert restarted.reading_history.find(first) is None
        dialog.history_switch.click()
        dialog.apply_button.click()
        assert restarted.recent_files.isVisible()
        assert restarted.preview_empty.shortcuts.isVisible()
        assert restarted.preview_empty.empty_view.isHidden()
        assert not restarted.preview_empty.picture.isVisible()
        assert restarted.reading_history.find(first)['page'] == 3
        assert restarted.reading_history.find(second) is None
    finally:
        dialog.close()
        dispose(restarted)


def test_inactive_home_and_open_history_stop_showing_files_when_another_window_opts_out(app, tmp_path, monkeypatch):
    from app.readinghistory import HISTORY_ENABLED_KEY

    first = generated(tmp_path / 'first.pdf')
    window = MainWindow(resume_last=False)
    window.show()
    window.reading_history.touch(first)
    dialog = ReadingHistoryDialog(window)
    dialog.show()
    app.processEvents()
    try:
        assert window.recent_files.files.count() == dialog.files.count() == 1
        settings = window._window_settings
        other = QSettings(settings.fileName(), settings.format())
        other.setValue(HISTORY_ENABLED_KEY, False)
        other.sync()
        for _ in range(50):
            if not dialog.isVisible():
                break
            QTest.qWait(30)
        assert not dialog.isVisible() and not dialog.files.count()
        assert window.recent_files.isHidden() and not window.recent_files.files.count()
        assert window.preview_empty.shortcuts.isVisible()
        other.setValue(HISTORY_ENABLED_KEY, True)
        other.sync()
        for _ in range(50):
            if window.recent_files.isVisible():
                break
            QTest.qWait(30)
        assert window.recent_files.files.count() == 1
        # A click on stale UI before the next refresh must not open a document.
        monkeypatch.setattr(window, 'open_files_in_tabs', lambda *_: pytest.fail('stale record opened'))
        other.setValue(HISTORY_ENABLED_KEY, False)
        other.sync()
        assert not window.open_recent_file(first)
    finally:
        dialog.close()
        dispose(window)


def test_shared_history_merges_positions_and_respects_removals(app, tmp_path):
    profile = str(tmp_path / 'shared-history.ini')
    first = ReadingHistory(QSettings(profile, QSettings.Format.IniFormat))
    second = ReadingHistory(QSettings(profile, QSettings.Format.IniFormat))
    a, b = str(tmp_path / 'a.pdf'), str(tmp_path / 'b.pdf')

    first.touch(a)
    second.touch(b)
    second.remember(b, 2, .5)
    first.remember(a, 4, .25)
    assert [entry['path'] for entry in first.entries] == [b, a]
    assert second.find(a)['page'] == 4
    assert first.find(b)['offset'] == .5

    assert second.remove([a])
    first.remember(a, 6)
    first.touch(a, existing_only=True)
    assert first.find(a) is None
    assert first.find(b)['page'] == 2


def test_home_shows_ten_records_and_management_removes_only_records(reader, tmp_path, app):
    path = reader.ws.path
    for number in range(12):
        reader.reading_history.touch(generated(tmp_path / f'other-{number}.pdf', 1))
    reader.close_current_file()
    app.processEvents()
    assert reader.preview_empty.isVisible()
    assert reader.recent_files.files.count() == 10
    dialog = ReadingHistoryDialog(reader)
    assert dialog.files.count() == 13
    dialog.files.setCurrentRow(12)
    dialog.remove_selected()
    assert reader.reading_history.find(path) is None
    assert os.path.isfile(path)
    dialog.deleteLater()


def test_recent_reopen_and_opt_in_resume_keep_last_page_without_overriding_explicit_open(app, tmp_path):
    first = generated(tmp_path / 'first.pdf')
    second = generated(tmp_path / 'second.pdf')
    window = MainWindow()
    window.show()
    assert window.open_files_in_tabs([first])
    window.go_to_page(4)
    window.recent_files.resume.setChecked(True)
    window.close_current_file()
    assert window.open_recent_file(first)
    assert window.ws.preview_index() == 3
    window.close()
    app.processEvents()
    resumed = MainWindow()
    resumed.show()
    app.processEvents()
    assert resumed.ws.path == first and resumed.ws.preview_index() == 3
    resumed.close()
    app.processEvents()
    explicit = MainWindow(opening_paths=[second])
    explicit.show()
    app.processEvents()
    assert explicit.ws.path is None
    explicit.open_startup_files([second])
    assert explicit.ws.path == second
    dispose(explicit)


def test_shortcut_conflicts_focus_space_paging_and_restart_persistence(reader, app):
    controller = reader.shortcut_manager
    values = controller.values()
    assert values['reader.mode'] == ['F6'] and values['reader.read'] == values['reader.arrange'] == []
    assert controller.error(dict(values, **{'reader.next': ['Ctrl+S']}))
    assert controller.error(dict(values, **{'reader.next': ['H']}))
    dialog = ShortcutDialog(controller, reader)
    dialog.search.setText('下一页／下一组')
    dialog._editors[0].setKeySequence(QKeySequence('Ctrl+S'))
    assert not dialog.save_button.isEnabled() and dialog.feedback.text()
    dialog.restore_selected()
    assert dialog.save_button.isEnabled()
    dialog.show()
    dialog.search.setText('切换阅读')
    dialog._editors[0].setFocus()
    app.processEvents()
    QTest.keyClick(dialog._editors[0], Qt.Key.Key_F7)
    assert dialog._editors[0].keySequence() == QKeySequence('F7')
    dialog.reject()
    dialog.deleteLater()
    assert controller.apply(dict(values, **{'reader.next': ['Space']})) == ''
    view = reader.preview_view
    view.setFocus()
    reader.activateWindow()
    app.processEvents()
    QTest.keyClick(view, Qt.Key.Key_Space)
    assert reader.ws.preview_index() == 1
    assert not reader.reader_interaction.panning
    editor = QLineEdit(view.viewport())
    editor.show()
    editor.setFocus()
    app.processEvents()
    QTest.keyClicks(editor, 'v h two words')
    assert editor.text() == 'v h two words'
    assert reader.ws.preview_index() == 1 and reader._reading_tool == 'select'
    restarted = MainWindow()
    assert restarted.shortcut_manager.values()['reader.next'] == ['Space']
    assert restarted.shortcut_manager.values()['reader.mode'] == ['F6']
    dispose(restarted)


def test_mode_switch_leaves_fullscreen_and_tools_do_not_change_document(reader, app):
    before = tuple(reader.ws.pages)
    reader.immersive.fullscreen_action.setChecked(True)
    reader.activateWindow()
    QApplication.setActiveWindow(reader)
    reader.preview_view.setFocus()
    app.processEvents()
    QTest.keyClick(reader.preview_view, Qt.Key.Key_F6)
    app.processEvents()
    assert reader.arrange_view.isVisible() and not reader.immersive.fullscreen
    QTest.keyClick(reader.arrange_view, Qt.Key.Key_F6)
    app.processEvents()
    assert reader.preview_view.isVisible()
    QTest.keyClick(reader.preview_view, Qt.Key.Key_H)
    assert reader._reading_tool == 'hand'
    QTest.keyClick(reader.preview_view, Qt.Key.Key_V)
    assert reader._reading_tool == 'select'
    assert tuple(reader.ws.pages) == before and not reader.ws.dirty


def test_hand_drag_reuses_pan_does_not_request_text_and_keeps_links(reader, app, monkeypatch):
    view = reader.preview_view
    reader.store.render_qimage(reader.ws.pages[0], 600)
    reader.set_reading_tool('hand')
    assert not reader.text_selection.active()
    opened = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(url.toString()) or True)
    app.processEvents()
    position = view.mapFromScene(view.page_rects[0].topLeft() + QPointF(80, 55))
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=position)
    assert opened == ['https://example.invalid/generated-only']
    reader._set_zoom(4)
    app.processEvents()
    view.setFocus()
    original = view.verticalScrollBar().value()
    position = QPoint(180, 180)
    requests = []
    original_request = reader.rendering.request

    def request(*args, **kwargs):
        requests.append(kwargs.get('kind'))
        return original_request(*args, **kwargs)

    monkeypatch.setattr(reader.rendering, 'request', request)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=position)
    QTest.mouseMove(view.viewport(), position - QPoint(20, 50))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=position - QPoint(20, 50))
    assert view.verticalScrollBar().value() > original
    assert not reader.reader_interaction.panning
    assert len(opened) == 1 and 'text' not in requests
    reopened = MainWindow()
    reopened.show()
    app.processEvents()
    assert reopened._reading_tool == 'hand'
    assert reopened.preview_empty.isVisible()
    dispose(reopened)
    reader.reader_tool_actions['select'].trigger()
    assert reader.text_selection.active() and reader.reader_tool_actions['select'].isChecked()


def test_cleared_history_stays_clear_after_window_close(reader, app):
    settings = reader._window_settings
    reader.reading_history.remove([entry['path'] for entry in reader.reading_history.entries])
    reader.close()
    app.processEvents()
    assert ReadingHistory(settings).entries == []


@pytest.mark.parametrize(('tool', 'zoom'), [('select', 4), ('hand', 5)])
def test_middle_drag_keeps_the_grabbed_point_under_the_pointer(reader, app, tool, zoom):
    view = reader.preview_view
    reader.set_reading_tool(tool)
    reader._set_zoom(zoom)
    app.processEvents()
    canvas = view.viewport()
    horizontal, vertical = view.horizontalScrollBar(), view.verticalScrollBar()
    horizontal.setValue(horizontal.maximum() // 2)
    vertical.setValue(vertical.maximum() // 2)
    anchor = canvas.rect().center()
    grabbed = view.mapToScene(anchor)
    QTest.mousePress(canvas, Qt.MouseButton.MiddleButton, pos=anchor)
    for offset in (QPoint(2, 1), QPoint(70, 90), QPoint(-15, 30)):
        position = anchor + offset
        QTest.mouseMove(canvas, position)
        assert view.mapFromScene(grabbed) == position
    QTest.qWait(60)
    assert view.mapFromScene(grabbed) == position
    QTest.mouseRelease(canvas, Qt.MouseButton.MiddleButton, pos=position)
    QTest.mouseMove(canvas, anchor)
    assert view.mapFromScene(grabbed) == position and not reader.reader_interaction.panning
    assert reader.text_selection.start is None and not reader.ws.dirty


def test_home_with_fifty_records_does_not_load_or_render_documents(app, tmp_path, monkeypatch):
    history = ReadingHistory(ui.preferences(ui.QSettings))
    for number in range(50):
        path = tmp_path / f'not-opened-{number}.pdf'
        path.touch()
        history.touch(str(path))

    def unexpected(*args, **kwargs):
        raise AssertionError('Home history must not open or render document contents')

    monkeypatch.setattr(ui.PdfStore, 'load', unexpected)
    monkeypatch.setattr(ui.PdfStore, 'render_qimage', unexpected)
    window = MainWindow()
    window.show()
    app.processEvents()
    assert window.preview_empty.isVisible() and not window.ws.pages
    assert window.recent_files.files.count() == 10
    assert not window._history_timer.isActive()
    dispose(window)


@pytest.mark.parametrize('opens', [True, False])
def test_explicit_startup_builds_home_only_when_shown(app, tmp_path, monkeypatch, opens):
    from app import recentui

    homes = []
    original_home = recentui.ReadingHome

    def create_home(host):
        home = original_home(host)
        homes.append(home)
        return home

    monkeypatch.setattr(recentui, 'ReadingHome', create_home)
    path = tmp_path / 'startup.pdf'
    if opens:
        generated(path)
    else:
        path.write_bytes(b'invalid synthetic PDF')
        monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *_args, **_kwargs: None)

    window = MainWindow(opening_paths=[str(path)])
    try:
        window.show()
        assert not homes
        window.open_startup_files([str(path)])
        app.processEvents()
        if opens:
            assert window.ws.path == str(path) and not homes
            window.close_current_file()
        app.processEvents()
        assert not window.ws.pages
        assert homes == [window.preview_empty]
        assert window.preview_empty.isVisible()
        assert window.recent_files.files.count() == int(opens)
    finally:
        dispose(window)
