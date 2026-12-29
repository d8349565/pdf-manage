"""Read selections through real mouse gestures, visible highlights, and Ctrl+C."""
import pymupdf as p
import pytest
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(params=[0, 90, 180, 270])
def reader(qapp, tmp_path, request):
    source = tmp_path / 'generated-lines.pdf'
    with p.open() as document:
        page = document.new_page(width=360, height=240)
        for baseline, text in ((60, 'HEAD1 START1 END1'), (90, 'HEAD2 MIDDLE2 END2'), (120, 'HEAD3 STOP3 TAIL3')):
            page.insert_text((40, baseline), text, fontname='cour', fontsize=16)
        page.set_rotation(request.param)
        document.save(source)
    window = MainWindow()
    try:
        window.resize(1100, 800)
        window.show()
        assert window.open_files_in_tabs([str(source)])
        snapshot = window.store.text_snapshot(window.ws.pages[0], include_tables=False)
        for _ in range(300):
            if not window.preview_view.photo().isNull() and not window.rendering.active and not window.rendering.pending:
                break
            QTest.qWait(10)
        assert not window.preview_view.photo().isNull()
        QTest.qWait(30)
        yield window, snapshot
    finally:
        window.ws.reset()
        window.close()
        qapp.processEvents()


def position(window, snapshot, x, y):
    mapped = p.Point(x, y) * p.Matrix(snapshot['matrix'])
    return window.preview_view.mapFromScene(window.preview_view.page_rects[0].topLeft() + QPointF(*mapped))


@pytest.mark.parametrize('columns, target', [(2, 0), (2, 1), (3, 1)])
def test_drag_and_copy_stay_in_the_start_column(qapp, tmp_path, columns, target):
    source = tmp_path / 'columns.pdf'
    x = 30 + target * 175
    with p.open() as doc:
        page = doc.new_page(width=columns * 175 + 30, height=230)
        page.insert_text((30, 32), 'A heading spanning the columns below', fontsize=18)
        for col in range(columns):
            left = 30 + col * 175
            if col == target:
                lines = [(80, 'SKIP Start here'), (105, 'All of this line'),
                         (130, 'Short'), (155, 'Another full line'), (180, 'End STOP')]
            elif col < target:
                lines = [(101, 'West one'), (138, 'West two')]
            else:
                lines = [(95, 'East one'), (124, 'East two'), (153, 'East three')]
            for y, text in lines:
                page.insert_text((left + (36 if y == 80 else 0), y), text, fontname='cour', fontsize=12)
        doc.save(source)

    window = MainWindow()
    try:
        window.resize(1100, 800)
        window.show()
        assert window.open_files_in_tabs([str(source)])
        snapshot = window.store.text_snapshot(window.ws.pages[0], include_tables=False)
        view = window.preview_view
        for _ in range(300):
            if not view.photo().isNull() and not window.rendering.active and not window.rendering.pending:
                break
            QTest.qWait(10)
        first = position(window, snapshot, x + 72, 76)
        last = position(window, snapshot, x + 22, 176)
        expected = 'Start here All of this line Short Another full line End'
        for start, end in ((first, last), (last, first)):
            QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(view.viewport(), end)
            selection = window.text_selection
            assert ' '.join(selection.text.split()) == expected
            path = selection.overlay.path()
            # Check each painted character, including both partial rows and all neighbours.
            chars = (char for block in snapshot['raw']['blocks'] for line in block.get('lines', ())
                     for span in line['spans'] for char in span['chars'])
            for char in chars:
                box = p.Rect(char['bbox'])
                pt = (box.tl + box.br) / 2
                want = (x <= pt.x < x + 175 and 60 < pt.y < 190
                        and (pt.y > 90 or pt.x > x + 72)
                        and (pt.y < 165 or pt.x < x + 22))
                assert path.contains(view.mapToScene(position(window, snapshot, *pt))) == want
            QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
            preview = selection.text
            assert ' '.join(preview.split()) == expected
            QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
            assert qapp.clipboard().text() == preview
            assert selection.overlay.path() == path
    finally:
        window.ws.reset()
        window.close()
        qapp.processEvents()


def test_merged_lines_keep_gutter_drags_local_but_allow_cross_column_selection():
    from app.documentlayout import selection_text
    from app.pdfedits import selection_quads, selection_range

    with p.open() as doc:
        page = doc.new_page()
        for row, word in enumerate(('Alpha', 'Bravo', 'Delta')):
            page.insert_text((40, 80 + row * 24), f'{word}          Other{row}', fontname='cour', fontsize=10)
        raw = page.get_text('rawdict')
    assert len([line for block in raw['blocks'] for line in block['lines']]) == 3
    for start, end, expected, left, right in (
            ((46, 76), (125, 124), 'lpha Bravo Delta', 40, 70),
            ((46, 76), (125, 135), 'lpha Bravo Delta', 40, 70),
            ((154, 124), (77, 76), 'Other0 Other1 Othe', 130, 166)):
        selected, area = selection_range(raw, start, end)
        assert ' '.join(selection_text(selected, area, ()).split()) == expected
        quads = selection_quads(selected, area)
        assert len(quads) == 3
        assert all(left - .1 <= x <= right + .1 for quad in quads for x, _ in quad)
    for start, end in (((40, 76), (166, 76)), ((166, 76), (40, 76))):
        selected, area = selection_range(raw, start, end)
        assert ' '.join(selection_text(selected, area, ()).split()) == 'Alpha Bravo Delta Other0'


def test_highlight_bands_follow_baselines_in_both_selection_modes():
    from app.pdfedits import selection_range, selection_quads

    with p.open() as doc:
        page = doc.new_page()
        for y in (84, 102, 120):
            page.insert_text((48, y), 'Highlight text', fontsize=16)
        raw = page.get_text('rawdict')
    selected, area = selection_range(raw, (47, 97), (170, 97))
    dragged = selection_quads(selected, area)
    boxed = selection_quads(raw, (40, 92, 180, 103))
    assert len(boxed) == len(dragged) == 1
    band = p.Quad(dragged[0]).rect
    assert tuple(p.Quad(boxed[0]).rect) == pytest.approx(tuple(band), abs=.01)
    assert 88 <= band.y0 <= 90 and 105 <= band.y1 <= 107
    assert band.height <= 18


def test_close_lines_do_not_receive_two_layers_of_highlight():
    from app.pdfedits import selection_range, selection_quads

    with p.open() as doc:
        page = doc.new_page()
        for y in (80, 96, 112):
            page.insert_text((48, y), 'Page review', fontsize=16)
        raw = page.get_text('rawdict')
    for args in ((raw, (40, 64, 180, 120)), selection_range(raw, (47, 75), (160, 107))):
        bands = [p.Quad(q).rect for q in selection_quads(*args)]
        assert len(bands) == 3
        for prev, curr in zip(bands, bands[1:]):
            assert 0 <= curr.y0 - prev.y1 < 1
        assert all(band.height >= 15 for band in bands)


def test_deep_indent_between_short_lines_does_not_create_another_column():
    from app.documentlayout import selection_text
    from app.pdfedits import selection_range

    with p.open() as doc:
        page = doc.new_page()
        for x, y, word in ((40, 80, 'Start'), (96, 104, 'Indented line'), (40, 128, 'Stop')):
            page.insert_text((x, y), word, fontname='cour', fontsize=12)
        raw = page.get_text('rawdict')
    selected, area = selection_range(raw, (40, 76), (70, 124))
    assert ' '.join(selection_text(selected, area, ()).split()) == 'Start Indented line Stop'


def test_fragmented_words_use_column_margins_once_and_copy_in_row_order(monkeypatch):
    from app import pdfedits
    from app.documentlayout import selection_text
    from app.pdf2excel.models import TableModel

    with p.open() as doc:
        page = doc.new_page(width=660, height=620)
        shape = page.new_shape()
        for col, prefix in enumerate('LMR'):
            for row in range(40):
                x = 24 + 212 * col + row * .02
                for word in (f'{prefix}{row:03}', 'blue', 'bird', 'flew', 'east'):
                    shape.insert_text((x, 40 + row * 14), word, fontsize=8, fontname='cour')
                    x += 31  # 19.2 pt of text and 11.8 pt of whitespace
        shape.commit()
        raw = page.get_text('rawdict')

    scans = []
    original = pdfedits._gutter_runs

    def record_scan(boxes, edge, height):
        scans.append(edge)
        return original(boxes, edge, height)

    monkeypatch.setattr(pdfedits, '_gutter_runs', record_scan)
    layout = pdfedits.SelectionLayout(raw)
    # Small variations in horizontal position must not cause a scan per word.
    assert len(scans) <= 4
    first, last = (241, 37), (375, 583)
    expected = [f'M{i:03} blue bird flew east' for i in range(40)]
    expected[0], expected[-1] = expected[0][1:], expected[-1][:-1]
    inferred = TableModel(1, (0, 0, 660, 620), 40, 3, [], [], [], detection_strategy='alignment_grid')

    def unexpected_layout(*args, **kwargs):
        pytest.fail('Already ordered words should not trigger another layout pass')

    monkeypatch.setattr('app.documentlayout.layout_from_raw', unexpected_layout)
    for a, b in ((first, last), (last, first)):
        selected, area = pdfedits.selection_range(raw, a, b, layout=layout)
        assert selection_text(selected, area, ()) == '\n'.join(expected)
        assert selection_text(selected, area, [inferred]) == '\n'.join(expected)
        quads = pdfedits.selection_quads(selected, area)
        assert len(quads) == 200
        assert all(236 <= x < 400 for quad in quads for x, _ in quad)
    assert len(scans) <= 4


@pytest.mark.parametrize('leaders', [False, True])
def test_contents_keeps_page_numbers_in_place_until_the_last_partial_title(leaders):
    from app.documentlayout import selection_text
    from app.pdfedits import selection_quads, selection_range

    with p.open() as doc:
        page = doc.new_page(width=480, height=280)
        for i, number in enumerate(('8', '12', '105', '120')):
            y = 60 + i * 26
            page.insert_text((40, y), f'Section {i} name', fontsize=10, fontname='cour')
            if leaders:
                page.insert_text((160, y), '.' * 35, fontsize=10, fontname='cour')
            page.insert_text((440 - 6 * len(number), y), number, fontsize=10, fontname='cour')
        raw = page.get_text('rawdict')
    first, last = (88, 56), (82, 134)
    for a, b in ((first, last), (last, first)):
        selected, area = selection_range(raw, a, b)
        copied = selection_text(selected, area, ()).replace('.' * 35, '')
        assert ' '.join(copied.split()) == '0 name 8 Section 1 name 12 Section 2 name 105 Section'
        pages = [q for q in selection_quads(selected, area) if q[0][0] > 410]
        assert len(pages) == 3


def test_tightly_spaced_columns_and_nearby_numeric_fields_are_not_joined():
    from app.documentlayout import selection_text
    from app.pdfedits import selection_range

    with p.open() as doc:
        page = doc.new_page(width=620, height=400)
        for i in range(4):
            for x, col in zip((30, 165, 300), 'LMR'):
                page.insert_text((x, 80 + 22 * i), f'{col} row {i} facing north', fontsize=10, fontname='cour')
            page.insert_text((30, 250 + 22 * i), f'Item {i}', fontsize=10, fontname='cour')
            page.insert_text((160, 250 + 22 * i), str(100 + i), fontsize=10, fontname='cour')
        raw = page.get_text('rawdict')
    for a, b, template in (((165, 76), (284, 142), 'M row {} facing north'),
                           ((30, 246), (68, 312), 'Item {}')):
        selected, area = selection_range(raw, a, b)
        assert selection_text(selected, area, ()).splitlines() == [template.format(i) for i in range(4)]


@pytest.mark.parametrize('backwards', [False, True])
@pytest.mark.parametrize('end_x, expected', [
    (146, 'START1 END1 HEAD2 MIDDLE2 END2 HEAD3 STOP3'),
    (98, 'START1 END1 HEAD2 MIDDLE2 END2 HEAD3'),
    (69, 'START1 END1 HEAD2 MIDDLE2 END2 HEA'),
])
def test_multiline_drag_selects_line_end_whole_middle_line_and_last_line_start(reader, qapp, backwards, end_x, expected):
    window, snapshot = reader
    view = window.preview_view
    first = position(window, snapshot, 98, 54)
    last = position(window, snapshot, end_x, 114)
    if backwards:
        first, last = last, first
    middle_start = position(window, snapshot, 44, 84)
    excluded_start = position(window, snapshot, 44, 54)
    line_gap = position(window, snapshot, 44, 76)
    before = view.viewport().grab().toImage()
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=first)
    QTest.mouseMove(view.viewport(), last)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=last)
    qapp.processEvents()
    QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    copied = ' '.join(qapp.clipboard().text().split())
    assert copied == expected
    after = view.viewport().grab().toImage()
    assert after.pixelColor(middle_start) != before.pixelColor(middle_start)
    assert after.pixelColor(excluded_start) == before.pixelColor(excluded_start)
    assert after.pixelColor(line_gap) == before.pixelColor(line_gap)
    assert not window.ws.dirty


@pytest.mark.parametrize('backwards', [False, True])
def test_horizontal_drag_keeps_single_line_character_selection(reader, qapp, backwards):
    window, snapshot = reader
    view = window.preview_view
    first = position(window, snapshot, 98, 54)
    last = position(window, snapshot, 155, 54)
    if backwards:
        first, last = last, first
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=first)
    QTest.mouseMove(view.viewport(), last)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=last)
    QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert qapp.clipboard().text().strip() == 'START1'
    assert not window.ws.dirty


def test_double_click_selects_only_the_word_for_copy(reader, qapp):
    window, snapshot = reader
    window.set_reading_tool('select')
    view = window.preview_view
    hit = position(window, snapshot, 125, 54)
    qapp.clipboard().setText('Clipboard before selection')
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=hit)
    QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton, pos=hit)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=hit)
    QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert qapp.clipboard().text() == 'START1'
    assert not window.ws.dirty


def test_chinese_multiline_copy_keeps_the_complete_intermediate_line(reader, qapp, tmp_path):
    window, _ = reader
    with p.open(window.ws.path) as original:
        rotation = original[0].rotation
    source = tmp_path / 'generated-chinese.pdf'
    with p.open() as document:
        page = document.new_page(width=360, height=240)
        for baseline, text in ((60, '甲乙丙丁戊己庚辛壬癸'), (90, '第二行内容需要完整选中'), (120, '末行从头选到终点位置')):
            page.insert_text((40, baseline), text, fontname='china-s', fontsize=16)
        page.set_rotation(rotation)
        document.save(source)
    assert window.open_files_in_tabs([str(source)])
    snapshot = window.store.text_snapshot(window.ws.pages[0], include_tables=False)
    for _ in range(300):
        if not window.preview_view.photo().isNull() and not window.rendering.active and not window.rendering.pending:
            break
        QTest.qWait(10)
    view = window.preview_view
    first = position(window, snapshot, 121, 54)
    last = position(window, snapshot, 121, 114)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=first)
    QTest.mouseMove(view.viewport(), last)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=last)
    QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert ''.join(qapp.clipboard().text().split()) == '己庚辛壬癸第二行内容需要完整选中末行从头选'
    assert not window.ws.dirty


def test_bullet_list_drag_selection_keeps_visual_reading_order(qapp, tmp_path):
    from app.pdfedits import selection_range
    from app.documentlayout import selection_text
    from app.pdfio import PdfStore

    source = tmp_path / 'bullet-list.pdf'
    with p.open() as document:
        page = document.new_page(width=595, height=320)
        # Separate bullet glyph (smaller, vertically centered -> larger bbox y0) from bold+regular body on the same row.
        page.insert_text((40, 100), '\u2022', fontname='helv', fontsize=8)
        page.insert_text((56, 100), 'Included', fontname='hebo', fontsize=12)
        page.insert_text((112, 100), 'Stock balances, bin locations, open transfers.', fontname='helv', fontsize=12)
        page.insert_text((40, 124), '\u2022', fontname='helv', fontsize=8)
        page.insert_text((56, 124), 'Separate work', fontname='hebo', fontsize=12)
        page.insert_text((146, 124), 'Carrier integrations and pricing rules.', fontname='helv', fontsize=12)
        document.save(source)

    store = PdfStore()
    try:
        ref, = store.load(str(source))
        snapshot = store.text_snapshot(ref, include_tables=False)
        raw = snapshot['raw']
        # Drag from mid-line-1 ("balances") to mid-line-2 ("Carrier"): line 1's bullet must NOT be selected.
        start = (148, 96)
        end = (192, 120)
        selected_raw, area = selection_range(raw, start, end)
        text = ' '.join(selection_text(selected_raw, area, ()).split())
        assert text.startswith('alances,') or text.startswith('balances,')
        assert not text.startswith(('\u2022', '\u00b7'))
        assert 'Separate work' in text
        # Dragging from line 1's bullet through line 2 includes both items in natural order.
        full_raw, full_area = selection_range(raw, (39, 96), (192, 120))
        full_text = ' '.join(selection_text(full_raw, full_area, ()).split())
        assert full_text.startswith(('\u2022', '\u00b7'))
        assert full_text.index('Included') < full_text.index('Separate work')
    finally:
        store.close_all()


def test_selecting_text_on_visible_second_page_preserves_scroll_center(qapp, tmp_path):
    source = tmp_path / 'two-pages.pdf'
    with p.open() as document:
        for i in range(2):
            page = document.new_page(width=420, height=560)
            page.insert_text((50, 120), f'Page {i + 1} visible text line for selection.', fontsize=12)
        document.save(source)

    window = MainWindow()
    try:
        window.resize(1000, 760)
        window.show()
        assert window.open_files_in_tabs([str(source)])
        window._set_zoom_mode('page')
        for _ in range(200):
            if not window.preview_view.photo().isNull() and not window.rendering.active and not window.rendering.pending:
                break
            QTest.qWait(10)
        view = window.preview_view
        bar = view.verticalScrollBar()
        # Scroll so bottom of page 1 and top of page 2 are both visible while page 1 is still active.
        page2_top = view.mapFromScene(view.page_rects[1].topLeft()).y()
        bar.setValue(bar.value() + page2_top - view.viewport().height() // 2)
        QApplication.processEvents()
        before_center = view.mapToScene(view.viewport().rect().center())
        # Selecting on page 2 calls go_to_page(2, reveal=False) and must not snap the viewport center.
        window.go_to_page(2, reveal=False)
        QApplication.processEvents()
        after_center = view.mapToScene(view.viewport().rect().center())
        assert abs(after_center.y() - before_center.y()) < 2.0
    finally:
        window.ws.reset()
        window.close()
        qapp.processEvents()


@pytest.mark.parametrize('tight', [False, True])
@pytest.mark.parametrize('backwards', [False, True])
def test_drag_to_empty_space_after_short_line_includes_that_line(qapp, tmp_path, tight, backwards):
    source = tmp_path / 'short-line.pdf'
    sentences = ('FIRST a long preceding sentence.', 'OK', 'NEXT another long sentence.')
    with p.open() as doc:
        page = doc.new_page(width=390, height=275)
        for row, text in enumerate(sentences):
            page.insert_text((40, 90 + row * (15 if tight else 30)), text, fontsize=14)
        doc.save(source)
    window = MainWindow()
    try:
        window.resize(1000, 760)
        window.show()
        assert window.open_files_in_tabs([str(source)])
        snapshot = window.store.text_snapshot(window.ws.pages[0], include_tables=False)
        view = window.preview_view
        QApplication.processEvents()
        QTest.qWait(80)
        boxes = [p.Rect(line['bbox']) for block in snapshot['raw']['blocks'] for line in block.get('lines', ())]
        first, short, following = [(box.tl + box.br) / 2 for box in boxes]
        # In tight leading, stop just inside the short row's half of the overlap.
        y = (first.y + short.y) / 2 + 1 if tight else short.y
        inside = position(window, snapshot, boxes[0].x0, first.y)
        margin = position(window, snapshot, 260, y)
        start, end = (margin, inside) if backwards else (inside, margin)
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(view.viewport(), end)
        selected = window.text_selection
        assert ' '.join(selected.text.split()) == ' '.join(sentences[:2])
        path = selected.overlay.path()
        assert path.contains(view.mapToScene(position(window, snapshot, short.x, short.y)))
        assert not path.contains(view.mapToScene(position(window, snapshot, following.x, following.y)))
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert ' '.join(QApplication.clipboard().text().split()) == ' '.join(sentences[:2])
    finally:
        window.ws.reset()
        window.close()
        qapp.processEvents()
