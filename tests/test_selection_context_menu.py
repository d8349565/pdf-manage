"""Right-click targets in the reader, using generated documents and local preferences."""
import pymupdf as p
import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QPointF, Qt
from PyQt6.QtGui import QColor, QContextMenuEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu, QToolButton

from app.textselection import _single_paragraph
from app.themes import CommandMenu
from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def reader(qapp, tmp_path):
    path = tmp_path / 'selection.pdf'
    with p.open() as doc:
        page = doc.new_page()
        for i, text in enumerate(('Project review', 'and meeting notes.', 'Final approval', 'Archive copies')):
            page.insert_text((52, 108 + i * 26), text, fontsize=18)
            page.insert_text((352, 108 + i * 26), f'Other column {i}', fontsize=18)
        page.add_text_annot((94, 232), 'Dates')
        page.add_freetext_annot((260, 228, 425, 254), 'Details')
        doc.new_page()
        doc.save(path)
    window = MainWindow(resume_last=False)
    window.resize(1280, 880)
    window.ws.open_replace(window.store.load(str(path)), str(path))
    window.refresh()
    window.act_pages.setChecked(False)
    window.show()
    window._set_zoom(1.0)
    window.store.text_snapshot(window.ws.pages[0], include_tables=False)
    window.store.prepare_annotations(window.ws.pages[0])
    QTest.qWait(80)
    window.preview_view.verticalScrollBar().setValue(window.preview_view.verticalScrollBar().minimum())
    try:
        yield window
    finally:
        if window.annotation_tools._inline_note is not None:
            window.annotation_tools._inline_note.dismiss()
        window.ws.reset()
        window.close()
        qapp.processEvents()


def point(reader, x, y):
    view = reader.preview_view
    return view.mapFromScene(view.page_rects[0].topLeft() + QPointF(x, y))


def select(reader):
    vp = reader.preview_view.viewport()
    assert vp.rect().contains(point(reader, 49, 102)) and vp.rect().contains(point(reader, 227, 128))
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, pos=point(reader, 49, 102))
    QTest.mouseMove(vp, point(reader, 227, 128))
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=point(reader, 227, 128))
    assert reader.text_selection.text == 'Project review\nand meeting notes.'


def menu_at(reader, monkeypatch, x, y, click=None):
    vp = reader.preview_view.viewport()
    pos = point(reader, x, y)
    captured = {}

    def choose(menu, where):
        actions = {a.text().split('\t')[0]: a for a in menu.actions() if not a.isSeparator()}
        captured.update({key: a.isEnabled() for key, a in actions.items()})
        if isinstance(click, tuple):
            row, name = click
            button = next(b for b in actions[row].defaultWidget().findChildren(QToolButton)
                          if b.accessibleName() == name)
            captured[click] = button.isEnabled()
            button.click()
            return None
        if click in actions:
            actions[click].trigger()
            return actions[click]

    monkeypatch.setattr(QMenu, 'exec', choose)
    QApplication.sendEvent(vp, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, vp.mapToGlobal(pos)))
    if click:
        assert captured.get(click), captured
    return captured


@pytest.mark.parametrize('text,expected', [
    ('第一行\r\n第二行，\n继续。', '第一行第二行，继续。'),
    ('Project   review\n\n  and notes.', 'Project   review and notes.'),
    ('soft\u00ad\nware\nwell-\nknown', 'software well-known'),
    ('费用\t金额\n合计\t123', '费用 金额 合计 123'),
])
def test_paragraph_copy_preserves_words_and_punctuation(text, expected):
    assert _single_paragraph(text) == expected


def test_copy_paragraph_keeps_original_and_releases_menu(reader, monkeypatch):
    select(reader)
    view = reader.preview_view
    before = len(view.findChildren(CommandMenu))
    menu_at(reader, monkeypatch, 92, 102, '复制为单段文字')
    assert QApplication.clipboard().text() == 'Project review and meeting notes.'
    menu_at(reader, monkeypatch, 92, 102, '复制文字')
    assert QApplication.clipboard().text() == 'Project review\nand meeting notes.'
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert len(view.findChildren(CommandMenu)) == before
    assert not reader.ws.dirty


@pytest.mark.parametrize('label,kind', [('高亮所选文字', p.PDF_ANNOT_HIGHLIGHT), ('下划线', p.PDF_ANNOT_UNDERLINE)])
def test_markup_uses_the_painted_bands_and_can_be_undone(reader, monkeypatch, tmp_path, label, kind):
    select(reader)
    bands = reader.text_selection.quads
    assert len(bands) == 2
    before = reader.ws.pages[0]
    menu_at(reader, monkeypatch, 92, 102, label)
    assert reader.ws.pages[0].edits[-1].points == bands
    assert not reader.text_selection.text
    dest = tmp_path / 'marked.pdf'
    reader.store.write(reader.ws.pages, str(dest))
    with p.open(dest) as doc:
        page = doc[0]
        mark = next(a for a in page.annots() if a.type[0] == kind)
        assert len(mark.vertices) == 8
        assert max(x for x, _ in mark.vertices) < 300
    reader.ws.undo_stack.undo()
    assert reader.ws.pages[0] is before


def test_word_and_note_target_the_selected_text(reader, monkeypatch):
    vp = reader.preview_view.viewport()
    pos = point(reader, 78, 102)
    QTest.mouseDClick(vp, Qt.MouseButton.LeftButton, pos=pos)
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=pos)
    assert reader.text_selection.text == 'Project'
    band = p.Quad(reader.text_selection.quads[0]).rect
    menu_at(reader, monkeypatch, 78, 102, '添加便签')
    draft = reader.annotation_tools._inline_note
    assert draft and draft.isVisible() and draft.editor.hasFocus() and not reader.ws.dirty
    assert draft.edit.points[0][0] == pytest.approx(band.x1 + 4)
    draft.editor.setPlainText('Follow up')
    draft.apply()
    assert reader.ws.pages[0].edits[-1].text == 'Follow up'
    reader.ws.undo_stack.undo()
    assert not reader.ws.dirty


def test_note_beside_partially_clipped_selection_is_visible(reader, monkeypatch):
    select(reader)
    view = reader.preview_view
    scroll = view.verticalScrollBar()
    scroll.setValue(scroll.value() + point(reader, 92, 102).y() - 6)
    assert point(reader, 92, 102).y() > 0
    assert point(reader, 92, reader.text_selection.quads[0][0][1]).y() < 0
    menu_at(reader, monkeypatch, 92, 102, '添加便签')
    draft = reader.annotation_tools._inline_note
    assert draft.isVisible() and draft.editor.hasFocus()
    draft.dismiss()
    assert not reader.ws.dirty


def test_old_selection_does_not_steal_other_context_menus(reader, monkeypatch):
    for x, y, label in ((100, 240, '查看／修改批注备注'), (280, 238, '编辑文本框'), (245, 335, '适合页面')):
        select(reader)
        actions = menu_at(reader, monkeypatch, x, y)
        assert label in actions and '复制文字' not in actions
        assert not reader.text_selection.text
    page = menu_at(reader, monkeypatch, 245, 335, '添加便签')
    assert not page['上一页'] and page['下一页']
    note = reader.annotation_tools._inline_note
    assert note.edit.points[0] == pytest.approx((245, 335), abs=1)
    note.dismiss()
    assert not reader.ws.dirty
    menu_at(reader, monkeypatch, 245, 335, '下一页')
    assert reader.ws.preview_index() == 1


def test_read_only_menu_disables_writing_but_keeps_copy_and_search(reader, monkeypatch):
    select(reader)
    original = reader.store.operation_reason
    monkeypatch.setattr(reader.store, 'operation_reason',
                        lambda pages, op: '只读' if op == 'annotate' else original(pages, op))
    actions = menu_at(reader, monkeypatch, 92, 102)
    assert all(not actions[key] for key in ('高亮所选文字', '高亮颜色', '下划线', '添加便签'))
    assert actions['复制文字'] and actions['在文档中查找']
    assert not menu_at(reader, monkeypatch, 245, 335)['添加便签']
    assert not reader.ws.dirty


def test_selection_search_leaves_borderless_mode(reader, monkeypatch):
    reader.immersive.set_borderless(True)
    QTest.qWait(100)
    reader.preview_view.verticalScrollBar().setValue(reader.preview_view.verticalScrollBar().minimum())
    select(reader)
    menu_at(reader, monkeypatch, 92, 102, '在文档中查找')
    reader.immersive.sync()
    assert not reader.immersive.borderless and reader.search_bar.isVisible()
    assert reader.search_bar.input.text() == 'Project review and meeting notes.'


def test_page_menu_opens_full_text_search(reader, monkeypatch):
    menu_at(reader, monkeypatch, 245, 335, '全文搜索')
    assert reader.search_bar.isVisible()
    assert not reader.ws.dirty


def test_idle_and_voice_picker_hide_reading_actions(reader, monkeypatch):
    for initialized in (False, True):
        if initialized:
            reader._ensure_aloud()
        assert '从这里朗读' not in menu_at(reader, monkeypatch, 92, 102)
        select(reader)
        assert '从选区开头往下读' not in menu_at(reader, monkeypatch, 92, 102)
        reader.text_selection.clear()
        assert (reader._aloud is not None) == initialized


@pytest.mark.parametrize('label,value', [('金黄', '#eab308'), ('亮黄', '#ffff00'),
                                         ('绿色', '#60e685'), ('红色', '#ff6969')])
def test_highlight_palette_writes_selected_color_and_keeps_it_after_undo(reader, monkeypatch, tmp_path, label, value):
    select(reader)
    menu_at(reader, monkeypatch, 92, 102, ('高亮颜色', label))
    expected = QColor(value).getRgbF()[:3]
    assert reader.ws.pages[0].edits[-1].color == pytest.approx(expected)
    path = tmp_path / 'color.pdf'
    reader.store.write(reader.ws.pages, str(path))
    with p.open(path) as doc:
        page = doc[0]
        annot = next(a for a in page.annots() if a.type[0] == p.PDF_ANNOT_HIGHLIGHT)
        assert annot.colors['stroke'] == pytest.approx(expected, abs=.001)
        assert annot.blendmode == 'Multiply'
        assert annot.opacity == pytest.approx(.70)
    reader.ws.undo_stack.undo()
    select(reader)
    menu_at(reader, monkeypatch, 92, 102, '高亮所选文字')
    assert reader.ws.pages[0].edits[-1].color == pytest.approx(expected)
    reader.open_annotation_tools()
    tools = reader.annotation_tools
    tools.tool.setCurrentIndex(tools.tool.findData('highlight'))
    assert tools.color.name() == value
    tools.tool.setCurrentIndex(tools.tool.findData('underline'))
    assert tools.color.name() == '#eab308'


def test_dark_custom_highlight_preserves_black_text_on_reopen(reader, monkeypatch, tmp_path):
    select(reader)
    monkeypatch.setattr('app.editingui.QColorDialog.getColor', lambda *_: QColor('#000000'))
    menu_at(reader, monkeypatch, 92, 102, ('高亮颜色', '自定义颜色'))
    path = tmp_path / 'dark.pdf'
    reader.store.write(reader.ws.pages, str(path))
    with p.open(path) as doc:
        page = doc[0]
        annot = next(a for a in page.annots() if a.type[0] == p.PDF_ANNOT_HIGHLIGHT)
        assert annot.blendmode == 'Multiply'
        clip = p.Quad(annot.vertices[:4]).rect
        clip += (2, 2, -2, -2)  # Exclude antialiasing at the rounded edges.
        pixels = page.get_pixmap(clip=clip, colorspace=p.csGRAY).samples
        assert min(pixels) < 15 and 120 <= max(pixels) < 180


def test_custom_highlight_cancel_and_review_color_persistence(reader, monkeypatch):
    select(reader)
    choice = QColor()
    monkeypatch.setattr('app.editingui.QColorDialog.getColor', lambda *_: choice)
    menu_at(reader, monkeypatch, 92, 102, ('高亮颜色', '自定义颜色'))
    assert not reader.ws.dirty and reader.text_selection.text
    assert not reader._window_settings.contains('annotations/highlightColor')
    choice = QColor('#72b4ff')
    menu_at(reader, monkeypatch, 92, 102, ('高亮颜色', '自定义颜色'))
    assert reader.ws.pages[0].edits[-1].color == pytest.approx(choice.getRgbF()[:3])
    reader.open_annotation_tools()
    tools = reader.annotation_tools
    tools.tool.setCurrentIndex(tools.tool.findData('highlight'))
    assert tools.color == choice
    choice = QColor('#5add93')
    tools.choose_color()
    reader._window_settings.sync()
    reopened = MainWindow(resume_last=False)
    try:
        assert reopened._ensure_annotation_tools().highlight_color == choice
    finally:
        reopened.close()


def test_reading_buttons_and_notice_keep_status_bar_compact(reader, qapp):
    from PyQt6.QtWidgets import QStyle

    reader.change_theme('forest')
    qapp.processEvents()
    for action in (reader.find_command_action, reader.act_pages, reader.act_tools):
        button = next(b for b in reader.findChildren(QToolButton) if b.defaultAction() is action and b.isVisible())
        assert button.style().styleHint(QStyle.StyleHint.SH_ToolTip_WakeUpDelay, None, button) <= 300
        assert not button.icon().isNull()
    status = reader.statusBar()
    before = status.height()
    assert before <= max(36, status.fontMetrics().height() + 12)
    reader.update_notice_button.setText('查看更新')
    reader.update_notice_button.show()
    qapp.processEvents()
    assert reader.update_notice_button.height() >= reader.update_notice_button.fontMetrics().height()
    assert status.rect().contains(reader.update_notice_button.geometry())
    reader.update_notice_button.hide()
    qapp.processEvents()
    assert status.height() == before


def test_highlight_colors_work_with_keyboard_in_large_dark_menu(reader, qapp, monkeypatch):
    from app.themes import current_font_scale, current_theme, theme_manager

    theme, scale = current_theme().key, current_font_scale()
    try:
        theme_manager().apply('night', font_scale=120)
        qapp.processEvents()
        select(reader)

        def choose(menu, where):
            menu.popup(where)
            qapp.processEvents()
            highlight = next(a for a in menu.actions() if a.text() == '高亮所选文字')
            palette = next(a for a in menu.actions() if a.text() == '高亮颜色').defaultWidget()
            buttons = palette.findChildren(QToolButton)
            assert len({(b.y(), b.height()) for b in buttons}) == 1
            first = buttons[0]
            ink_left = first.mapTo(menu, first.rect().topLeft()).x() + (first.width() - first.iconSize().width()) // 2
            assert ink_left == menu.actionGeometry(highlight).left() + menu.content_margin + menu.check_column
            menu.setActiveAction(highlight)
            QTest.keyClick(menu, Qt.Key.Key_Down)
            for label in ('金黄', '亮黄', '绿色'):
                assert qapp.focusWidget().accessibleName() == label
                if label != '绿色':
                    QTest.keyClick(qapp.focusWidget(), Qt.Key.Key_Right)
            QTest.keyClick(qapp.focusWidget(), Qt.Key.Key_Space)
            assert not menu.isVisible()

        monkeypatch.setattr(QMenu, 'exec', choose)
        reader.text_selection.menu(point(reader, 92, 102))
        assert reader.ws.pages[0].edits[-1].color == pytest.approx(QColor('#60e685').getRgbF()[:3])
    finally:
        theme_manager().apply(theme, font_scale=scale)
