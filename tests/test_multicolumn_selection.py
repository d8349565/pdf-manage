"""Regression tests for multi-column and mixed-band text selection reading order."""
from __future__ import annotations

import pymupdf as p
import pytest
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.documentlayout import selection_text
from app.pdfedits import SelectionLayout, selection_quads, selection_range
from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def _add_lines(page, x, y_start, leading, lines, *, fontsize=10.5, fontname='helv'):
    y = y_start
    for text in lines:
        page.insert_text((x, y), text, fontsize=fontsize, fontname=fontname)
        y += leading
    return y


def _selected_lines(raw, start, end, *, layout=None):
    selected, area = selection_range(raw, start, end, layout=layout)
    text = selection_text(selected, area, ())
    quads = selection_quads(selected, area)
    lines = [' '.join(line.replace('\u2022', '\u00b7').split()) for line in text.splitlines() if line.strip()]
    return lines, text, quads


def test_two_column_same_and_cross_column_forward_and_reverse():
    left_lines = [f'L{i}: Left column line {i} text.' for i in range(1, 9)]
    right_lines = [f'R{i}: Right column line {i} text.' for i in range(1, 9)]
    with p.open() as doc:
        page = doc.new_page(width=595, height=320)
        _add_lines(page, 42, 60, 22, left_lines)
        _add_lines(page, 318, 60, 22, right_lines)
        raw = page.get_text('rawdict')

    layout = SelectionLayout(raw)
    assert len(layout.gutters) == 1

    # Same-column drag (left)
    lines, _, _ = _selected_lines(raw, (40, 78), (240, 166), layout=layout)
    assert lines == left_lines[1:6]

    # Same-column drag (right)
    lines, _, _ = _selected_lines(raw, (316, 78), (520, 166), layout=layout)
    assert lines == right_lines[1:6]

    # Cross-column drag forward (L3 -> R4) and reverse (R4 -> L3)
    expected = left_lines[2:] + right_lines[:4]
    for a, b in (((40, 100), (520, 122)), ((520, 122), (40, 100))):
        lines, _, quads = _selected_lines(raw, a, b, layout=layout)
        assert lines == expected
        assert len(quads) == len(expected)


def test_three_column_cross_selection_finishes_middle_column():
    c1 = [f'C1-{i}: First col line {i}' for i in range(1, 7)]
    c2 = [f'C2-{i}: Second col line {i}' for i in range(1, 7)]
    c3 = [f'C3-{i}: Third col line {i}' for i in range(1, 7)]
    with p.open() as doc:
        page = doc.new_page(width=595, height=280)
        _add_lines(page, 36, 65, 22, c1)
        _add_lines(page, 218, 65, 22, c2)
        _add_lines(page, 400, 65, 22, c3)
        raw = page.get_text('rawdict')

    layout = SelectionLayout(raw)
    assert len(layout.gutters) == 2
    expected = c1[2:] + c2 + c3[:3]
    for a, b in (((35, 105), (550, 105)), ((550, 105), (35, 105))):
        lines, _, _ = _selected_lines(raw, a, b, layout=layout)
        assert lines == expected


def test_fullwidth_title_and_abstract_above_two_columns():
    title = 'Adaptive Column Reading Order in Multi-Region PDF Documents'
    abstract = [
        'Abstract: Full-width summary paragraph above two text columns',
        'that should flow cleanly into the left column and then right.',
    ]
    left = [f'BL{i}: Left body line {i} content.' for i in range(1, 6)]
    right = [f'BR{i}: Right body line {i} content.' for i in range(1, 6)]
    with p.open() as doc:
        page = doc.new_page(width=595, height=340)
        page.insert_text((42, 48), title, fontsize=14, fontname='hebo')
        _add_lines(page, 42, 78, 18, abstract)
        _add_lines(page, 42, 134, 22, left)
        _add_lines(page, 318, 134, 22, right)
        raw = page.get_text('rawdict')

    layout = SelectionLayout(raw)
    # From abstract into right column -> includes full left column first.
    lines, _, _ = _selected_lines(raw, (40, 74), (520, 174), layout=layout)
    assert lines == abstract + left + right[:3]

    # From title into left column -> does NOT touch right column.
    lines, _, _ = _selected_lines(raw, (40, 44), (240, 174), layout=layout)
    assert lines == [title] + abstract + left[:3]


def test_header_footer_and_fullwidth_footnote_with_two_columns():
    header = 'Journal of Document Engineering - Vol. 18 (2026)'
    footnote = ['Footnote 1: Spans the full page width below both columns.']
    footer = 'Page 12 of 24'
    left = [f'HL{i}: Left section line {i}.' for i in range(1, 5)]
    right = [f'HR{i}: Right section line {i}.' for i in range(1, 5)]
    with p.open() as doc:
        page = doc.new_page(width=595, height=340)
        page.insert_text((42, 34), header, fontsize=9)
        page.draw_line((42, 42), (553, 42), width=0.5)
        _add_lines(page, 42, 74, 22, left)
        _add_lines(page, 318, 74, 22, right)
        page.draw_line((42, 185), (553, 185), width=0.5)
        _add_lines(page, 42, 204, 18, footnote, fontsize=9.5)
        page.insert_text((42, 290), footer, fontsize=9)
        raw = page.get_text('rawdict')

    lines, _, _ = _selected_lines(raw, (40, 92), (520, 200))
    assert lines == left[1:] + right + footnote


def test_narrow_gutter_two_columns_detected_without_splitting():
    left = [
        'NL1: Narrow gutter layout keeps columns',
        'NL2: separated by roughly nine points of',
        'NL3: clear white space down the middle.',
        'NL4: Compact magazines and exam sheets',
        'NL5: often use tight horizontal margins.',
        'NL6: Selection should still follow cols.',
    ]
    right = [
        'NR1: Right column begins right after the',
        'NR2: slim nine-point channel so readers',
        'NR3: fit maximum text onto every page.',
        'NR4: Cross-column drag must finish NL6',
        'NR5: before moving up to NR1 and below.',
        'NR6: No horizontal row interleaving.',
    ]
    with p.open() as doc:
        page = doc.new_page(width=595, height=280)
        max_w = max(p.get_text_length(s, fontname='helv', fontsize=10.5) for s in left)
        right_x = round(42 + max_w + 9.0, 1)
        _add_lines(page, 42, 60, 22, left)
        _add_lines(page, right_x, 60, 22, right)
        raw = page.get_text('rawdict')

    layout = SelectionLayout(raw)
    assert len(layout.gutters) == 1
    lines, _, _ = _selected_lines(raw, (40, 78), (right_x + 220, 100), layout=layout)
    assert lines == left[1:] + right[:3]


@pytest.mark.parametrize('left_n, right_n', [(5, 2), (2, 2)])
def test_short_columns_keep_column_reading_order(left_n, right_n):
    left = [f'SL{i}: Short column left line {i}.' for i in range(1, left_n + 1)]
    right = [f'SR{i}: Short column right line {i}.' for i in range(1, right_n + 1)]
    with p.open() as doc:
        page = doc.new_page(width=595, height=250)
        _add_lines(page, 42, 60, 22, left)
        _add_lines(page, 318, 60, 22, right)
        raw = page.get_text('rawdict')

    layout = SelectionLayout(raw)
    assert len(layout.gutters) == 1
    lines, _, _ = _selected_lines(raw, (40, 78), (520, 60 + (right_n - 1) * 22 - 4), layout=layout)
    assert lines == left[1:] + right


def test_center_divider_and_figure_box_do_not_break_column_order():
    left_top = ['ML1: Figure 1 below illustrates the', 'ML2: processing pipeline stages.']
    left_cap = ['Fig 1: Signal flow block diagram.', 'ML3: Notice the center rule line.']
    right = [f'MR{i}: Right commentary line {i} text.' for i in range(1, 7)]
    with p.open() as doc:
        page = doc.new_page(width=595, height=290)
        _add_lines(page, 42, 55, 20, left_top)
        page.draw_rect((48, 88, 250, 148), color=(0.2, 0.4, 0.7), width=1.2)
        _add_lines(page, 42, 168, 20, left_cap)
        page.draw_line((296, 42), (296, 225), color=(0.5, 0.5, 0.5), width=0.8)
        _add_lines(page, 316, 55, 22, right)
        raw = page.get_text('rawdict')

    lines, _, _ = _selected_lines(raw, (40, 51), (520, 95))
    assert lines == left_top + left_cap + right[:3]


def test_single_column_document_is_not_misclassified_as_multicolumn():
    with p.open() as doc:
        page = doc.new_page(width=595, height=340)
        page.insert_text((195, 50), 'Quarterly Project Memo', fontsize=14, fontname='hebo')
        page.insert_text((72, 84), 'Indented opening line introducing quarterly milestones.', fontsize=10.5)
        page.insert_text((42, 106), 'Second line wraps back to the normal left margin.', fontsize=10.5)
        page.insert_text((56, 134), '\u2022', fontsize=10.5)
        page.insert_text((72, 134), 'Milestone A: Complete layout verification.', fontsize=10.5)
        page.insert_text((56, 156), '\u2022', fontsize=10.5)
        page.insert_text((72, 156), 'Milestone B: Ship release notes.', fontsize=10.5)
        page.insert_text((42, 184), 'Short line.', fontsize=10.5)
        page.insert_text((42, 206), 'Final paragraph wraps across the full width of the page.', fontsize=10.5)
        page.insert_text((420, 240), 'December 20, 2026', fontsize=10.5)
        raw = page.get_text('rawdict')

    layout = SelectionLayout(raw)
    assert layout.gutters == ()
    lines, _, _ = _selected_lines(raw, (190, 46), (540, 236), layout=layout)
    assert lines == [
        'Quarterly Project Memo',
        'Indented opening line introducing quarterly milestones.',
        'Second line wraps back to the normal left margin.',
        '\u00b7 Milestone A: Complete layout verification.',
        '\u00b7 Milestone B: Ship release notes.',
        'Short line.',
        'Final paragraph wraps across the full width of the page.',
        'December 20, 2026',
    ]


def test_cjk_english_mixed_two_column_single_space_does_not_create_fake_gutters():
    left = [
        '左1：在 PDF 多栏排版场景中，',
        '左2：中文与 English 混排非常常见。',
        '左3：用户拖选时应先选完左栏全文，',
        '左4：包括标点符号（如逗号、句号），',
        '左5：再自动衔接到右栏第一行开头。',
    ]
    right = [
        '右1：如果直接按整页水平扫描，',
        '右2：PyMuPDF 的原始行序会导致',
        '右3：左右两栏内容交错拼接出错，',
        '右4：严重影响复制与翻译体验。',
        '右5：修复后顺序应当完全自然。',
    ]
    with p.open() as doc:
        page = doc.new_page(width=595, height=280)
        _add_lines(page, 42, 65, 24, left, fontsize=11, fontname='china-s')
        _add_lines(page, 318, 65, 24, right, fontsize=11, fontname='china-s')
        raw = page.get_text('rawdict')

    layout = SelectionLayout(raw)
    assert len(layout.gutters) == 1
    lines, _, _ = _selected_lines(raw, (40, 85), (510, 109), layout=layout)
    assert lines == left[1:] + right[:3]


def test_banded_alternating_fullwidth_and_two_column_sections():
    title = 'Part I: Multi-Band Alternating Document Structure'
    u_left = ['UL1: Upper left 1.', 'UL2: Upper left 2.', 'UL3: Upper left 3.']
    u_right = ['UR1: Upper right 1.', 'UR2: Upper right 2.', 'UR3: Upper right 3.']
    banner = 'Part II: Full-Width Section Heading Separating Two Column Bands'
    d_left = ['DL1: Lower left 1.', 'DL2: Lower left 2.', 'DL3: Lower left 3.']
    d_right = ['DR1: Lower right 1.', 'DR2: Lower right 2.', 'DR3: Lower right 3.']
    with p.open() as doc:
        page = doc.new_page(width=595, height=380)
        page.insert_text((42, 42), title, fontsize=13, fontname='hebo')
        _add_lines(page, 42, 76, 20, u_left)
        _add_lines(page, 318, 76, 20, u_right)
        page.insert_text((42, 162), banner, fontsize=12, fontname='hebo')
        _add_lines(page, 42, 196, 20, d_left)
        _add_lines(page, 318, 196, 20, d_right)
        raw = page.get_text('rawdict')

    layout = SelectionLayout(raw)
    assert len(layout.gutters) == 2
    lines, _, _ = _selected_lines(raw, (40, 92), (520, 212), layout=layout)
    assert lines == u_left[1:] + u_right + [banner] + d_left + d_right[:2]


def test_partial_heading_does_not_interrupt_the_independent_third_column():
    with p.open() as doc:
        page = doc.new_page(width=540, height=240)
        for i in range(5):
            y = 42 + i * 26
            if i == 2:
                page.insert_text((30, y), 'A heading across the first two columns', fontsize=14)
            else:
                page.insert_text((30, y), f'Left {i}')
                page.insert_text((190, y), f'Middle {i}')
            page.insert_text((360, y), f'Right {i}')
        raw = page.get_text('rawdict')

    first = (29, 38)
    body = ['Left 0', 'Left 1', 'Middle 0', 'Middle 1', 'A heading across the first two columns',
            'Left 3', 'Left 4', 'Middle 3', 'Middle 4']
    for last, expected in [((255, 142), body), ((440, 142), body + [f'Right {i}' for i in range(5)])]:
        for a, b in ((first, last), (last, first)):
            lines, _, quads = _selected_lines(raw, a, b)
            assert lines == expected
            assert len(quads) == len(expected)


@pytest.mark.parametrize('amounts', [('57.50', '80.00'), ('(57.50)', '(80.00)')])
def test_numeric_table_keeps_one_row_before_and_after_deferred_detection(amounts):
    from app.documentlayout import page_layout

    with p.open() as doc:
        page = doc.new_page(width=460, height=210)
        _add_lines(page, 40, 50, 26, ['Item', 'Pencil', 'Pen'])
        _add_lines(page, 202, 50, 26, ['Amount', *amounts])
        raw = page.get_text('rawdict')
        items, _ = page_layout(page, infer_aligned_tables=True)
        tables = [item['table'] for item in items if item['kind'] == 'table']
    assert tables and tables[0].detection_strategy == 'alignment_grid'
    first, last = (39, 72), (260, 72)
    for a, b in ((first, last), (last, first)):
        for cached in ((), tables):
            selected, area = selection_range(raw, a, b, cached)
            assert len(selection_quads(selected, area)) == 2
            assert selection_text(selected, area, tables) == f'Pencil\t{amounts[0]}'
    selected, area = selection_range(raw, (39, 46), (260, 98))
    assert selection_text(selected, area, tables) == f'Item\tAmount\nPencil\t{amounts[0]}\nPen\t{amounts[1]}'


@pytest.mark.parametrize('ruled', [True, False])
def test_single_row_drag_in_ruled_text_or_sparse_number_table(tmp_path, ruled):
    from app.pdfio import PdfStore

    source = tmp_path / 'fields.pdf'
    with p.open() as doc:
        page = doc.new_page(width=450, height=200)
        if ruled:
            for x in (25, 155, 285, 415):
                page.draw_line((x, 20), (x, 140))
            for y in (20, 50, 80, 110, 140):
                page.draw_line((25, y), (415, y))
            rows = [('Item', 'Color', 'Size'), ('Pencil', 'Grey', 'Medium'),
                    ('Pen', 'Blue', 'Small'), ('Book', 'Red', 'Large')]
        else:
            rows = [('Item', 'Qty', 'Amount'), ('Pencil', '23', '57.50'),
                    ('Pen', '', '80.00'), ('Book', '12', '120.00')]
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                if value:
                    page.insert_text((40 + j * 130, 40 + i * 30), value)
        doc.save(source)
    store = PdfStore()
    try:
        ref, = store.load(str(source))
        for cached in (False, True):
            snapshot = store.text_snapshot(ref, include_tables=cached, infer_aligned_tables=cached)
            tables = snapshot.get('tables', ())
            selected, area = selection_range(snapshot['raw'], (38, 66), (360, 66), tables)
            assert len(selection_quads(selected, area)) == 3
            assert selection_text(selected, area, tables) == '\t'.join(rows[1])
    finally:
        store.close_all()


def test_reader_ui_cross_column_drag_copies_and_highlights_in_column_order(qapp, tmp_path):
    source = tmp_path / 'ui-two-col.pdf'
    left = [f'L{i}: Left col text {i}' for i in range(1, 6)]
    right = [f'R{i}: Right col text {i}' for i in range(1, 6)]
    with p.open() as doc:
        page = doc.new_page(width=595, height=280)
        _add_lines(page, 42, 60, 24, left)
        _add_lines(page, 318, 60, 24, right)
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

        def pos(x, y):
            mapped = p.Point(x, y) * p.Matrix(snapshot['matrix'])
            return view.mapFromScene(view.page_rects[0].topLeft() + QPointF(*mapped))

        start = pos(40, 80)   # L2 start
        end = pos(480, 80)    # R2 end
        expected = '\n'.join(left[1:] + right[:2])
        for a, b in ((start, end), (end, start)):
            QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=a)
            QTest.mouseMove(view.viewport(), b)
            QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=b)
            QApplication.processEvents()
            assert window.text_selection.text == expected
            QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
            assert qapp.clipboard().text() == expected
    finally:
        window.ws.reset()
        window.close()
        qapp.processEvents()
