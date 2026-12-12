"""Bookmark editing regressions using generated PDFs and isolated preferences."""
import pymupdf as p
import pytest
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QInputMethodEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QMenu, QPlainTextEdit

from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def reader(qapp, tmp_path):
    path = tmp_path / 'bookmarks.pdf'
    with p.open() as doc:
        for _ in range(4):
            doc.new_page(width=360, height=520)
        doc.set_toc([[1, 'A', 1], [2, 'A.1', 1], [3, 'A.1.a', 2],
                     [2, 'A.2', 3], [1, 'B', 4], [2, 'B.1', 4]])
        doc.save(path)
    window = MainWindow()
    window.ws.open_replace(window.store.load(str(path)), str(path))
    window.refresh()
    window.open_outline()
    yield window
    window.ws.reset()
    window.close()
    window.deleteLater()
    qapp.processEvents()


def rows(reader):
    return [(entry.level, entry.title) for entry in reader.outline_panel.entries]


def select(reader, title):
    panel = reader.outline_panel
    panel.tree.setCurrentItem(next(item for item in panel._items if item.text(0) == title))


def name_editor(reader):
    tree = reader.outline_panel.tree
    editor = tree.itemWidget(tree.currentItem(), 0)
    assert isinstance(editor, QPlainTextEdit)
    return editor


def test_add_inserts_sibling_after_selected_subtree_and_is_undoable(reader):
    before = tuple(reader.outline_panel.entries)
    reader.ws.select_index(1)
    select(reader, 'A.1')
    reader._shortcut_actions['outline.add'].trigger()
    editor = name_editor(reader)
    assert editor.toPlainText() == '' and not reader.ws.dirty
    editor.setPlainText('Inserted')
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert rows(reader) == [(1, 'A'), (2, 'A.1'), (3, 'A.1.a'), (2, 'Inserted'),
                            (2, 'A.2'), (1, 'B'), (2, 'B.1')]
    assert reader.ws.outline[3].target_id == reader.ws.pages[1].page_id
    assert reader.outline_panel.tree.currentItem().text(0) == 'Inserted'
    assert reader.ws.dirty
    reader.ws.undo_stack.undo()
    reader.refresh()
    assert reader.outline_panel.entries == before and not reader.ws.dirty
    reader.ws.undo_stack.redo()
    reader.refresh()
    assert rows(reader)[3] == (2, 'Inserted')


def test_add_child_uses_selected_parent_and_saves_hierarchy(reader, monkeypatch, tmp_path):
    original = (tmp_path / 'bookmarks.pdf').read_bytes()
    select(reader, 'A')
    reader._shortcut_actions['outline.add_child'].trigger()
    editor = name_editor(reader)
    tree = reader.outline_panel.tree
    name = '新书签\n第二行\n第三行'
    initial_height = tree.visualItemRect(tree.currentItem()).height()
    editor.insertPlainText('新书签')
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert name_editor(reader) is editor and not reader.ws.dirty
    editor.insertPlainText('第二行')
    QTest.keyClick(editor, Qt.Key.Key_Enter,
                   Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.KeypadModifier)
    editor.insertPlainText('第三行')
    assert editor.toPlainText() == name
    assert tree.visualItemRect(tree.currentItem()).height() > initial_height
    QTest.keyClick(editor, Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)
    assert tree.currentItem().text(0) == name
    assert tree.visualItemRect(tree.currentItem()).height() > initial_height
    output = tmp_path / 'edited.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: (str(output), 'PDF'))
    assert reader.save(save_as=True)
    assert rows(reader) == [(1, 'A'), (2, 'A.1'), (3, 'A.1.a'), (2, 'A.2'),
                            (2, name), (1, 'B'), (2, 'B.1')]
    with p.open(output) as doc:
        assert doc.get_toc() == [[1, 'A', 1], [2, 'A.1', 1], [3, 'A.1.a', 2],
                                 [2, 'A.2', 3], [2, name, 1], [1, 'B', 4], [2, 'B.1', 4]]
    assert (tmp_path / 'bookmarks.pdf').read_bytes() == original


def test_move_swaps_whole_sibling_subtrees_and_preserves_destinations(reader):
    before = tuple(reader.outline_panel.entries)
    select(reader, 'A')
    reader._shortcut_actions['outline.move_down'].trigger()
    assert tuple(reader.outline_panel.entries) == before[4:] + before[:4]
    assert reader.outline_panel.tree.currentItem().text(0) == 'A'
    reader._shortcut_actions['outline.move_up'].trigger()
    assert reader.outline_panel.entries == before
    reader.ws.undo_stack.undo()
    reader.refresh()
    assert tuple(reader.outline_panel.entries) == before[4:] + before[:4]
    reader.ws.undo_stack.undo()
    reader.refresh()
    assert reader.outline_panel.entries == before and not reader.ws.dirty


def test_move_nested_branch_stays_within_parent(reader):
    before = tuple(reader.outline_panel.entries)
    select(reader, 'A.1')
    reader._shortcut_actions['outline.move_down'].trigger()
    assert reader.outline_panel.entries == (before[0], before[3], *before[1:3], *before[4:])
    assert reader.outline_panel.tree.currentItem().text(0) == 'A.1'
    reader._shortcut_actions['outline.move_up'].trigger()
    assert reader.outline_panel.entries == before


def test_raising_child_keeps_remaining_siblings_under_original_parent(reader):
    before = tuple(reader.outline_panel.entries)
    select(reader, 'A.1')
    reader._shortcut_actions['outline.raise'].trigger()
    assert rows(reader) == [(1, 'A'), (2, 'A.2'), (1, 'A.1'), (2, 'A.1.a'),
                            (1, 'B'), (2, 'B.1')]
    assert reader.outline_panel.tree.currentItem().text(0) == 'A.1'
    reader.ws.undo_stack.undo()
    reader.refresh()
    assert reader.outline_panel.entries == before


def test_indent_moves_selected_branch_under_previous_sibling(reader):
    before = tuple(reader.outline_panel.entries)
    select(reader, 'B')
    reader._shortcut_actions['outline.child'].trigger()
    assert rows(reader) == [(1, 'A'), (2, 'A.1'), (3, 'A.1.a'), (2, 'A.2'),
                            (2, 'B'), (3, 'B.1')]
    assert reader.outline_panel.tree.currentItem().text(0) == 'B'
    assert [(entry.target_id, entry.destination) for entry in reader.ws.outline] == [
        (entry.target_id, entry.destination) for entry in before]


@pytest.mark.parametrize('title, up, down, child, promote', [
    ('A', False, True, False, False), ('A.1', False, True, False, True),
    ('A.1.a', False, False, False, True), ('A.2', True, False, True, True),
    ('B', True, False, True, False), ('B.1', False, False, False, True),
])
def test_actions_respect_sibling_boundaries(reader, title, up, down, child, promote):
    select(reader, title)
    for key, enabled in [('move_up', up), ('move_down', down), ('child', child), ('raise', promote)]:
        assert reader._shortcut_actions['outline.' + key].isEnabled() == enabled
    before = tuple(reader.outline_panel.entries)
    reader.outline_panel.move(-1 if not up else 1)
    assert reader.outline_panel.entries == before
    assert not reader.ws.dirty


@pytest.mark.parametrize('empty', [False, True])
def test_add_without_selection_appends_root_and_child_is_unavailable(reader, empty):
    panel = reader.outline_panel
    if empty:
        reader.ws.set_outline(())
        reader.refresh()
    panel.tree.setCurrentItem(None)
    before = rows(reader)
    assert not panel.add_child_button.isEnabled()
    assert not reader._shortcut_actions['outline.add_child'].isEnabled()
    panel.add_button.click()
    editor = name_editor(reader)
    assert panel.tree.currentItem().parent() is None
    editor.setPlainText('Root')
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert rows(reader) == before + [(1, 'Root')]


@pytest.mark.parametrize('action, text, key', [
    ('add_child', 'Cancelled', Qt.Key.Key_Escape), ('add_child', '   ', Qt.Key.Key_Return),
    ('rename', 'Cancelled', Qt.Key.Key_Escape), ('rename', '   ', Qt.Key.Key_Return),
    ('rename', 'A', Qt.Key.Key_Return),
])
def test_cancel_empty_or_unchanged_name_leaves_bookmarks_unchanged(reader, action, text, key):
    before = tuple(reader.outline_panel.entries)
    select(reader, 'A')
    tree = reader.outline_panel.tree
    original_row = tree.currentItem()
    child_count = original_row.childCount()
    reader._shortcut_actions['outline.' + action].trigger()
    editor = name_editor(reader)
    editor.setPlainText(text)
    QTest.keyClick(editor, key)
    assert tree.currentItem() is original_row and original_row.childCount() == child_count
    assert tree.itemWidget(original_row, 0) is None and reader.outline_panel.entries == before
    assert not reader.ws.dirty


def test_insertion_keeps_its_parent_and_target_page_while_editing(reader):
    panel = reader.outline_panel
    reader.show()
    QApplication.processEvents()
    reader.ws.select_index(3)
    select(reader, 'A.1')

    panel.add_child_button.click()
    editor = name_editor(reader)
    temporary = panel.tree.currentItem()
    assert temporary.parent().text(0) == 'A.1'
    reader.ws.select_index(1)
    panel.sync_position(force=True)
    assert panel.tree.currentItem() is temporary
    editor.setPlainText('Child')
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert rows(reader)[3] == (3, 'Child')
    assert reader.ws.outline[3].target_id == reader.ws.pages[3].page_id
    assert panel.tree.currentItem().text(0) == 'Child'


def test_rename_selects_old_name_and_ime_enter_does_not_end_edit(reader):
    select(reader, 'A')
    before = tuple(reader.outline_panel.entries)
    reader._shortcut_actions['outline.rename'].trigger()
    editor = name_editor(reader)
    assert editor.textCursor().selectedText() == 'A'
    QApplication.sendEvent(editor, QInputMethodEvent('zhong', []))
    QTest.keyClick(editor, Qt.Key.Key_Return)
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert name_editor(reader) is editor and not reader.ws.dirty
    committed = QInputMethodEvent()
    committed.setCommitString('中文书签')
    QApplication.sendEvent(editor, committed)
    assert not reader.ws.dirty
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    editor.insertPlainText('第二行')
    QTest.keyClick(editor, Qt.Key.Key_Return)
    after = tuple(reader.outline_panel.entries)
    assert after[0].title == '中文书签\n第二行' and after[1:] == before[1:]
    assert (after[0].target_id, after[0].level, after[0].destination) == (
        before[0].target_id, before[0].level, before[0].destination)
    assert reader.ws.undo_stack.count() == 1


@pytest.mark.parametrize('use_keyboard', [True, False])
def test_rename_preserves_each_collapsed_branch_and_follow_mode(reader, use_keyboard):
    reader.show()
    panel = reader.outline_panel
    panel.set_all_expanded(False)
    panel._items[0].setExpanded(True)
    select(reader, 'A.1')
    panel.rename()
    editor = name_editor(reader)
    editor.setPlainText('Renamed')
    if use_keyboard:
        QTest.keyClick(editor, Qt.Key.Key_Return)
    else:
        panel.finish_name_edit()
    assert rows(reader)[1] == (2, 'Renamed')
    reader.ws.select_index(1)
    panel.sync_position(force=True)
    assert [item.isExpanded() for item in panel._items if item.childCount()] == [True, False, False]


def test_insertion_keeps_unrelated_branches_closed(reader):
    panel = reader.outline_panel
    panel._items[4].setExpanded(False)
    select(reader, 'A')
    panel.add_child()
    editor = name_editor(reader)
    editor.setPlainText('Added')
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert panel.tree.currentItem().text(0) == 'Added'
    assert panel._items[0].isExpanded() and not panel._items[5].isExpanded()


def test_select_all_reaches_folded_bookmarks_and_delete_is_undoable(reader, qapp):
    reader.show()
    reader.activateWindow()
    reader.open_outline()
    qapp.processEvents()
    panel = reader.outline_panel
    panel.set_all_expanded(False)
    panel.tree.setFocus()
    pages = set(reader.ws.selected)
    original = rows(reader)
    QTest.keyClick(panel.tree, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    panel.sync_position(force=True)
    assert len(panel.tree.selectedItems()) == len(original)
    assert not any(item.isExpanded() for item in panel._items if item.childCount())
    assert reader.ws.selected == pages and not reader.ws.dirty
    assert not reader._shortcut_actions['outline.rename'].isEnabled()
    assert reader._shortcut_actions['outline.delete'].isEnabled()
    QTest.keyClick(panel.tree, Qt.Key.Key_Delete)
    assert not rows(reader) and reader.ws.undo_stack.count() == 1
    QTest.keyClick(panel.tree, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    QTest.keyRelease(panel.tree, Qt.Key.Key_Control)
    qapp.processEvents()
    assert rows(reader) == original and not reader.ws.dirty


def test_ctrl_and_shift_select_without_jumping_or_losing_selection_on_right_click(reader, qapp, monkeypatch):
    reader.show()
    reader.activateWindow()
    reader.open_outline()
    qapp.processEvents()
    panel = reader.outline_panel
    tree = panel.tree
    jumps = []
    monkeypatch.setattr(reader, 'go_to_page', jumps.append)
    def center(index):
        return tree.visualItemRect(panel._items[index]).center()

    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=center(1))
    assert jumps == [1]
    jumps.clear()
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, center(2))
    QTest.keyRelease(tree, Qt.Key.Key_Shift)
    assert {item.text(0) for item in tree.selectedItems()} == {'A.1', 'A.1.a'}
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, center(4))
    QTest.keyRelease(tree, Qt.Key.Key_Control)
    monkeypatch.setattr(QMenu, 'exec', lambda *args: None)
    panel.context_menu(center(1))
    assert {item.text(0) for item in tree.selectedItems()} == {'A.1', 'A.1.a', 'B'}
    assert not jumps
    panel.delete()
    assert rows(reader) == [(1, 'A'), (2, 'A.2')]
    assert reader.ws.undo_stack.count() == 1


def test_select_all_in_name_editor_only_selects_text(reader, qapp):
    reader.show()
    reader.activateWindow()
    reader.open_outline()
    qapp.processEvents()
    panel = reader.outline_panel
    select(reader, 'A.1')
    panel.rename()
    editor = name_editor(reader)
    editor.setPlainText('Title')
    QTest.keyClick(editor, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert editor.textCursor().selectedText() == 'Title'
    assert len(panel.tree.selectedItems()) == 1 and not reader.ws.select_all
    QTest.keyClick(editor, Qt.Key.Key_Delete)
    assert not editor.toPlainText() and not reader.ws.dirty
    QTest.keyClick(editor, Qt.Key.Key_Escape)


def test_select_all_follows_focus_and_uses_the_users_shortcut(reader, qapp, monkeypatch):
    reader.show()
    reader.activateWindow()
    reader.open_outline()
    qapp.processEvents()
    panel = reader.outline_panel
    values = reader.shortcut_manager.values()
    values['edit.select_all'] = ['Ctrl+Alt+J']
    assert reader.shortcut_manager.apply(values) == ''
    panel.tree.setFocus()
    QTest.keyClick(panel.tree, Qt.Key.Key_J, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
    QTest.keyRelease(panel.tree, Qt.Key.Key_Alt)
    QTest.keyRelease(panel.tree, Qt.Key.Key_Control)
    assert len(panel.tree.selectedItems()) == 6 and not reader.ws.select_all
    panel.tree.clearSelection()
    menus = []
    monkeypatch.setattr(QMenu, 'exec', lambda menu, pos: menus.append(menu))
    panel.menu(QPoint())
    action = next(action for action in menus[0].actions() if action.text() == '全选书签')
    assert action.shortcut().toString() == 'Ctrl+Alt+J'
    action.trigger()
    assert len(panel.tree.selectedItems()) == 6 and not reader.ws.select_all
    reader.preview_view.setFocus()
    reader._shortcut_actions['edit.select_all'].trigger()
    assert reader.ws.select_all


@pytest.mark.parametrize('name', ['Sibling', '   '])
def test_click_another_bookmark_finishes_edit_and_still_jumps(reader, name):
    reader.resize(1100, 760)
    reader.show()
    reader.activateWindow()
    reader.immersive.auto_action.setChecked(False)
    reader.open_outline()
    QApplication.processEvents()
    panel = reader.outline_panel
    tree = panel.tree
    select(reader, 'A')
    panel.add_child_button.click()
    editor = name_editor(reader)
    assert editor.hasFocus()
    editor.setPlainText(name)
    target = next(item for item in panel._items if item.text(0) == 'B')
    point = tree.viewport().mapTo(reader, tree.visualItemRect(target).center())
    QTest.mousePress(reader.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
    QTest.qWait(35)
    QTest.mouseRelease(reader.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
    QTest.qWait(30)
    assert reader.ws.preview_index() == 3 and tree.currentItem().text(0) == 'B'
    assert len(panel.entries) == (7 if name.strip() else 6)
    assert reader.ws.undo_stack.count() == bool(name.strip())


def test_click_in_reader_commits_rename_without_reclaiming_focus(reader):
    reader.resize(1100, 760)
    reader.show()
    reader.activateWindow()
    reader.open_outline()
    QTest.qWait(250)
    select(reader, 'B')
    reader._shortcut_actions['outline.rename'].trigger()
    editor = name_editor(reader)
    editor.setPlainText('New title')
    viewport = reader.preview_view.viewport()
    point = viewport.mapTo(reader, viewport.rect().center())
    QTest.mouseClick(reader.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
    QTest.qWait(35)
    assert rows(reader)[4] == (1, 'New title')
    assert QApplication.focusWidget() in (reader.preview_view, viewport)


def test_move_can_use_configured_keyboard_shortcut(reader):
    reader.show()
    reader.activateWindow()
    QApplication.processEvents()
    values = reader.shortcut_manager.values()
    values['outline.move_down'] = ['Ctrl+Alt+Down']
    assert reader.shortcut_manager.apply(values) == ''
    select(reader, 'A')
    reader.outline_panel.tree.setFocus()
    QTest.keyClick(reader.outline_panel.tree, Qt.Key.Key_Down,
                   Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
    QTest.keyRelease(reader.outline_panel.tree, Qt.Key.Key_Alt)
    QTest.keyRelease(reader.outline_panel.tree, Qt.Key.Key_Control)
    assert rows(reader)[0] == (1, 'B')
    assert reader.outline_panel.tree.currentItem().text(0) == 'A'


def test_context_menu_targets_clicked_bookmark(reader, monkeypatch):
    reader.show()
    QApplication.processEvents()
    panel = reader.outline_panel
    select(reader, 'A')
    menus = []
    monkeypatch.setattr(QMenu, 'exec', lambda menu, pos: menus.append(menu))
    item = next(item for item in panel._items if item.text(0) == 'A.2')
    panel.context_menu(panel.tree.visualItemRect(item).center())
    assert panel.tree.currentItem() is item
    actions = {action.text(): action for action in menus[0].actions()}
    assert actions['添加子书签'].isEnabled() and actions['上移'].isEnabled()
    assert not actions['下移'].isEnabled()
    assert not reader.ws.dirty


def test_read_only_menu_and_buttons_block_edits_but_allow_expansion(reader, monkeypatch):
    panel = reader.outline_panel
    select(reader, 'A')
    menus = []
    monkeypatch.setattr(QMenu, 'exec', lambda menu, pos: menus.append(menu))
    monkeypatch.setattr(reader.store, 'operation_reason', lambda *args: 'Generated read-only document')
    panel.menu(QPoint(0, 0))
    assert not panel.add_button.isEnabled() and not panel.add_child_button.isEnabled()
    actions = {action.text(): action for action in menus[0].actions() if not action.isSeparator()}
    view_actions = {'全选书签', '展开全部', '折叠全部'}
    assert all(actions[title].isEnabled() for title in view_actions)
    assert all(not action.isEnabled() for title, action in actions.items() if title not in view_actions)
    assert not reader.ws.dirty


def test_controls_can_refresh_while_bookmarks_are_being_loaded(reader, monkeypatch):
    from app import editingui
    run_operation = editingui.run_operation

    def load_with_control_refresh(host, title, work, **kwargs):
        host._sync_controls()
        return run_operation(host, title, work, **kwargs)

    monkeypatch.setattr(editingui, 'run_operation', load_with_control_refresh)
    reader.outline_panel._key = None
    reader.outline_panel.refresh()
    assert rows(reader) == [(1, 'A'), (2, 'A.1'), (3, 'A.1.a'), (2, 'A.2'), (1, 'B'), (2, 'B.1')]
    assert reader.outline_panel.add_button.isEnabled()
