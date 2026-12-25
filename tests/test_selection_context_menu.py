"""Right-click targets in the reader, using generated documents and local preferences."""
import pymupdf as p
import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QPointF, Qt
from PyQt6.QtGui import QContextMenuEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu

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
    assert all(not actions[key] for key in ('高亮所选文字', '下划线', '添加便签'))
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
