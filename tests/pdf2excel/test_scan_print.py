"""Print geometry must prevent scan clipping without forcing hard page breaks."""
from io import BytesIO

import openpyxl
import pymupdf
import pytest
from openpyxl.styles import Alignment, Font

from app.pdf2excel.converter import convert_pdf_to_excel
from app.pdf2excel.excel_builder import build_workbook
from app.pdf2excel.models import CellModel, CellStyle, TableModel
from app.pdf2excel.scan_print import fit_scan_sheet


def native_table(count, row_height=20):
    cells = []
    for row in range(count):
        for col in range(3):
            value = ('ID', 'Description', 'Qty')[col] if not row else (
                f'{row:04d}', 'First\nSecond' if row == 2 else 'Unit', row * 3)[col]
            cells.append(CellModel(row, col, str(value), value, style=CellStyle(font_size=12)))
    return TableModel(1, (0, 0, 300, count * row_height), count, 3, cells,
                      [row_height] * count, [80, 120, 100], 1)


def reopen(book):
    stream = BytesIO()
    book.save(stream)
    book.close()
    return openpyxl.load_workbook(stream).active


def heights(sheet):
    return [sheet.row_dimensions[r].height for r in range(1, sheet.max_row + 1)]


@pytest.mark.parametrize('rows', [5, 28, 65])
def test_extra_space_only_reclaimed_for_small_overrun(rows):
    grid = native_table(rows, row_height=25 if rows == 28 else 20)
    original = reopen(build_workbook([grid]))
    scan = reopen(build_workbook([grid], scan_sizes={1: (595, 842)}))
    assert list(scan.values) == list(original.values)
    assert scan['A2'].data_type == 's' and scan['A2'].value == '0001'
    assert scan['C2'].data_type == 'n' and scan['C2'].font.sz == 12
    assert scan.page_setup.fitToHeight in (0, None)
    assert scan.page_setup.paperSize == int(scan.PAPERSIZE_A4)
    assert original.page_setup.paperSize is None
    assert not scan.row_breaks.brk
    # A single multiline body cell must only expand its own row, not all rows.
    assert heights(original)[2] > heights(original)[1]
    if rows == 28:
        assert sum(heights(scan)) < 682 < sum(heights(original))
        assert heights(scan)[0] == heights(original)[0]
        assert heights(scan)[2] == heights(original)[2] > heights(scan)[1] >= 19
    else:
        assert heights(scan) == heights(original)
    assert bool(scan.print_title_rows) == (rows == 65)


def test_landscape_and_narrow_print_height_do_not_force_a_long_table_onto_one_page():
    ws = reopen(build_workbook([native_table(32)], scan_sizes={1: (842, 595)}))
    assert ws.page_setup.orientation == 'landscape'
    assert sum(heights(ws)) > 595
    assert ws.print_title_rows == '$1:$1'
    assert not ws.row_breaks.brk


def test_long_note_keeps_right_aligned_units_and_numbered_neighbours():
    book = openpyxl.Workbook()
    ws = book.active
    for col in 'ABCDEFG':
        ws.column_dimensions[col].width = 12
    long = 'Long independent printed title with several words ' * 3
    ws['A1'], ws['G1'] = long, 'Units in kilograms'
    ws['G1'].alignment = Alignment(horizontal='right')
    ws['A2'], ws['B2'], ws['F2'] = '001', long, 12.25
    for c in (ws['A1'], ws['B2'], ws['G1']):
        c.font = Font(name='微软雅黑', sz=12, bold=True)
    fit_scan_sheet(ws, (595, 842), [], [1, 2])
    ws = reopen(book)
    ranges = {r.min_row: r for r in ws.merged_cells.ranges}
    assert ranges[1].max_col <= 5 and ranges[2].bounds == (2, 2, 5, 2)
    assert ws['A1'].value == ws['B2'].value == long
    assert ws['A1'].alignment.wrap_text and ws['B2'].alignment.wrap_text
    assert ws['G1'].value == 'Units in kilograms' and ws['G1'].alignment.horizontal == 'right'
    assert ws['A2'].value == '001' and ws['F2'].value == 12.25
    assert all(h > 36 for h in heights(ws))


def test_tilted_scan_labels_rotate_without_clipping():
    page = dict(
        page_no=1, width=300, height=200,
        items=[
            dict(kind='text', bbox=(10, 120, 45, 134), text='2025', size=10, angle=0),
            dict(kind='text', bbox=(60, 110, 95, 145), text='Category One', size=10, angle=-45),
        ],
    )
    ws = reopen(build_workbook([], pages=[page], scan_sizes={1: (300, 200)}))
    rotated = [c for row in ws for c in row if c.value == 'Category One'][0]
    assert rotated.alignment.textRotation == 45
    assert not rotated.alignment.shrink_to_fit
    assert ws.page_setup.fitToHeight == ws.page_setup.fitToWidth == 1
    assert not ws.print_title_rows and '$A$2:' in ws.print_area


def test_one_source_page_prints_its_table_and_notes_together_without_forcing_native_pdfs():
    table = native_table(38, 18)
    note = dict(kind='text', bbox=(0, 712, 290, 730), text='Last line', size=10, bold=False)
    page = dict(page_no=1, width=595, height=842, structured=True,
                items=[dict(kind='table', table=table, bbox=table.bbox), note])
    for scanned in (True, False):
        sheet = reopen(build_workbook([], pages=[page], scan_sizes={1: (595, 842)} if scanned else {}))
        assert sheet.page_setup.fitToWidth == 1
        assert sheet.page_setup.fitToHeight == (1 if scanned else 0)
        assert sheet.cell(sheet.max_row, 1).value == 'Last line'
        assert sheet.print_area.endswith(f'${sheet.max_row}') and not sheet.row_breaks.brk
        assert not sheet.print_title_rows


def test_combined_multi_page_table_does_not_inherit_single_page_scaling():
    table = native_table(65)
    table.continuation_of = 0
    ws = reopen(build_workbook([table], scan_sizes={1: (595, 842)}, source_tables=True))
    assert ws.page_setup.fitToHeight in (0, None)
    assert ws.print_title_rows == '$1:$1'


def test_period_label_keeps_year_numeric_and_never_merges_over_a_value():
    from app.pdf2excel.scan_print import _align_period_rows
    table = native_table(8)
    table.detection_strategy = 'record_bands'
    ws = openpyxl.Workbook().active
    table.cells = []
    for i in range(4):
        ws.append(['年度\nYear', 144 + i, 220 + i])
        ws.append([2018 + i, None, 0 if i == 3 else None])
    for row in ws.rows:
        for c in row:
            table.cells.append(CellModel(c.row-1, c.column-1, '' if c.value is None else str(c.value), c.value))
    _align_period_rows(ws, 1, table)
    assert 'B1:B2' in ws.merged_cells and 'C5:C6' in ws.merged_cells
    assert 'B7:B8' not in ws.merged_cells and ws['C8'].value == 0
    assert ws['A2'].data_type == 'n' and ws['A2'].value == 2018


def test_dense_wrapped_rows_use_available_width_without_changing_values():
    table = native_table(35)
    page = dict(page_no=1, width=595, height=842, structured=True,
                items=[dict(kind='table', table=table, bbox=table.bbox)])
    from dataclasses import replace
    text = 'Long bilingual record label'
    table.cells = [replace(c, text=text, value=text) if c.col == 1 and c.row > 0 else c
                   for c in table.cells]
    base = reopen(build_workbook([], pages=[page]))
    after = reopen(build_workbook([], pages=[page], scan_sizes={1: (595, 842)}))
    assert list(base.values) == list(after.values)
    assert after.column_dimensions['B'].width > base.column_dimensions['B'].width
    assert sum(heights(after)) < sum(heights(base))


@pytest.mark.parametrize('mode', ['layout', 'editable', 'tables'])
@pytest.mark.parametrize('scanned', [False, True])
def test_actual_pdf_scan_only_print_path(tmp_path, mode, scanned):
    source, target = tmp_path / 'form.pdf', tmp_path / 'out.xlsx'
    # Both versions have a page-size image. Native text must retain its settings.
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        blank = page.get_pixmap()
        page.insert_image(page.rect, pixmap=blank)
        for x in (40, 160, 280, 400):
            page.draw_line((x, 80), (x, 200))
        for y in (80, 110, 140, 170, 200):
            page.draw_line((40, y), (400, y))
        for r in range(4):
            for c, label in enumerate(('Code', 'Count', 'Total')):
                page.insert_text((52 + c * 120, 100 + r * 30), label if not r else str(r * 10 + c),
                                 render_mode=3 if scanned else 0)
        if not scanned:
            page.insert_text((40, 40), 'Hidden watermark', render_mode=3)
        doc.save(source)
    convert_pdf_to_excel(str(source), str(target), content_mode=mode)
    book = openpyxl.load_workbook(target)
    try:
        ws = book.active
        assert ws.page_setup.paperSize == (int(ws.PAPERSIZE_A4) if scanned else None)
        if scanned:
            assert ws.page_setup.fitToHeight == ws.page_setup.fitToWidth == 1
        assert [x.value for row in ws for x in row if x.data_type == 'n' and x.value is not None] == [
            10, 11, 12, 20, 21, 22, 30, 31, 32]
        assert not ws.row_breaks.brk
    finally:
        book.close()
