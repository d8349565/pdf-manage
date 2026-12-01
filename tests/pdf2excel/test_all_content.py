"""Focused all-content export checks; run only when simulation tests are requested."""
from io import BytesIO
from threading import Event

import openpyxl
import pymupdf as p
import pytest
from PIL import Image, ImageChops

from app.output import OperationCancelled
from app.pdf2excel.converter import convert_pdf_to_excel
from app.pdf2excel.excel_builder import build_workbook
from app.pdf2excel.models import CellModel, CellStyle, TableModel


@pytest.mark.parametrize('content_mode', ['editable', 'layout', 'tables'])
def test_alternating_cell_fills_and_inset_paint_keep_one_row_per_record(tmp_path, content_mode):
    source, target = tmp_path / 'report.pdf', tmp_path / 'report.xlsx'
    values = [('Code', 'Service', 'Price', 'Growth'), ('01', 'Support', '$1,500.00', '+8.2%'),
              ('02', 'Tools', '$2,300.00', '+1.1%'), ('03', 'Review', '$870.00', '-2.5%')]
    with p.open() as doc:
        page = doc.new_page(width=500, height=420)
        page.draw_rect((40, 40, 460, 102), fill=(.89, .94, .97), color=None)
        for index, line in enumerate(('Scope of report', 'One note below the scope', 'Another note for the team')):
            y = 44 + 18 * index
            page.draw_rect((48, y, 450, y + 18), fill=(.89, .94, .97), color=None)
            page.insert_text((48, y + 12), line)
        for row, entries in enumerate(values):
            y = 150 + row * 30
            tint = (.12, .22, .55) if row == 0 else ((.94, .96, .98) if row % 2 == 0 else (1, 1, 1))
            for col, value in enumerate(entries):
                x = 40 + col * 105
                page.draw_rect((x, y, x + 105, y + 30), fill=tint, color=None)
                page.draw_rect((x + 4, y + 5, x + 101, y + 25), fill=tint, color=None)
                page.insert_text((x + 8, y + 18), value, fontsize=10, color=(1, 1, 1) if row == 0 else (0, 0, 0))
        doc.save(source)

    result, _ = convert_pdf_to_excel(source, target, content_mode=content_mode)
    table, = result.tables
    assert (table.row_count, table.col_count) == (4, 4)
    book = openpyxl.load_workbook(target)
    try:
        table_sheet = book.active
        header = next(c.row for c in table_sheet['A'] if c.value == 'Code')
        body = list(table_sheet.iter_rows(min_row=header + 1, max_row=header + 3, max_col=4))
        assert [tuple(c.value for c in row) for row in body] == [
            ('01', 'Support', 1500, .082), ('02', 'Tools', 2300, .011), ('03', 'Review', 870, -.025)]
        assert len({c.font.sz for row in body for c in row}) == 1
        assert len({table_sheet.row_dimensions[row[0].row].height for row in body}) == 1
        assert not table_sheet.merged_cells.ranges
    finally:
        book.close()


def test_page_content_keeps_text_tables_and_blank_pages():
    table = TableModel(
        page_no=4, bbox=(50, 70, 250, 130), row_count=2, col_count=2,
        cells=[CellModel(0, 0, text='Merged header', col_span=2,
                         style=CellStyle(bold=True, fill_color='#336699')),
               CellModel(1, 0, text='00123', value='00123'),
               CellModel(1, 1, text='12.30', value=12.3, number_format='0.00')],
        row_heights=[30, 30], col_widths=[100, 100],
    )
    pages = [
        dict(page_no=4, width=300, height=400, items=[
            dict(kind='text', text='Title before table', bbox=(50, 20, 250, 40), size=14),
            dict(kind='table', table=table, bbox=table.bbox),
            dict(kind='text', text='=Original note', bbox=(50, 150, 250, 170), size=11),
        ]),
        dict(page_no=7, width=300, height=400, items=[
            dict(kind='text', text='No table, still exported', bbox=(30, 20, 250, 40), size=11),
        ]),
        dict(page_no=8, width=300, height=400, items=[]),
    ]
    workbook = build_workbook([table], pages=pages)
    try:
        assert workbook.sheetnames == ['第4页', '第7页', '第8页']
        ws = workbook.worksheets[0]
        cells = {cell.value: cell for row in ws for cell in row if cell.value is not None}
        assert cells['Title before table'].row < cells['Merged header'].row < cells['=Original note'].row
        assert cells['Merged header'].fill.fgColor.rgb.endswith('336699')
        assert cells['00123'].data_type == 's'
        assert cells[12.3].number_format == '0.00'
        assert cells['=Original note'].data_type == 's'
        assert any(cells['Merged header'].coordinate in merged for merged in ws.merged_cells.ranges)
        assert workbook.worksheets[1]['B2'].value == 'No table, still exported'
        assert workbook.worksheets[2].max_row == 1
        assert ws.max_row < 20
    finally:
        workbook.close()


@pytest.mark.parametrize('include_all_content', [False, True])
def test_scan_export_keeps_positioned_ocr_digits_in_numeric_cells(tmp_path, include_all_content):
    from app.ocr.contracts import OCRLine
    from app.ocr.pdf_export import add_text_layer

    source, target = tmp_path / 'recognized.pdf', tmp_path / 'recognized.xlsx'
    with p.open() as drawing:
        page = drawing.new_page(width=510, height=310)
        for x in (45, 180, 325):
            page.draw_line((x, 82), (x, 176), width=.75)
        for y in (82, 126, 176):
            page.draw_line((45, y), (325, y), width=.75)
        image = page.get_pixmap(dpi=144).tobytes('png')

    amounts = (("1", 622, 635), ("2", 635, 648), ("5", 651, 665),
               ("0", 669, 682), (".", 682, 693), ("7", 693, 705), ("5", 705, 718))
    ocr = [OCRLine(text, (left, 396, right, 431),
                   (left, 396, right, 396, right, 431, left, 431), .99, 0, word_box=True)
           for text, left, right in amounts]
    with p.open() as scanned:
        page = scanned.new_page(width=510, height=310)
        page.insert_image(page.rect, stream=image)
        page.insert_text((58, 110), 'Item', render_mode=3)
        page.insert_text((223, 110), 'Amount', render_mode=3)
        page.insert_text((58, 152), 'Scanner', render_mode=3)
        add_text_layer(page, ocr, page.get_pixmap(dpi=200))
        scanned.save(source)

    result, _ = convert_pdf_to_excel(str(source), str(target), include_all_content=include_all_content)

    table, = result.tables
    assert (table.row_count, table.col_count) == (2, 2)
    workbook = openpyxl.load_workbook(target)
    try:
        cells = {cell.value: cell for row in workbook.active for cell in row if cell.value is not None}
        assert cells[1250.75].column == cells['Amount'].column
        assert cells[1250.75].row == cells['Scanner'].row
        assert cells[1250.75].data_type == 'n'
    finally:
        workbook.close()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_all_content_keeps_visible_text_boxes_and_original_annotations(tmp_path, rotation):
    from app.pdfedits import apply_edits
    from app.workspace import PageEdit
    source, target = tmp_path / "annotated.pdf", tmp_path / "annotated.xlsx"
    with p.open() as doc:
        page = doc.new_page(width=400, height=600)
        page.insert_text((40, 50), "Original body")
        page.set_rotation(rotation)
        area = tuple(p.Rect(40, 100, 280, 150) * page.derotation_matrix)
        apply_edits(page, (PageEdit("freetext", area, text="Inserted note\nValue 123.45",
            annotation_id="zhixu-text-export", color=(0, 0, 0),
            details=(("font", "Helvetica"), ("fontsize", 12), ("rotation", rotation))),))
        doc.save(source)
    original = source.read_bytes()
    convert_pdf_to_excel(str(source), str(target), include_all_content=True)
    workbook = openpyxl.load_workbook(target)
    try:
        text = " ".join(str(cell.value) for row in workbook.active for cell in row if cell.value is not None)
        assert all(value in text for value in ("Original body", "Inserted note", "Value 123.45"))
        assert text.count("Inserted note") == text.count("Value 123.45") == 1
    finally:
        workbook.close()
    assert source.read_bytes() == original
    with p.open(source) as doc:
        assert list(doc[0].annots())


def test_large_scan_uses_bounded_bitmap_and_reports_downsampling(tmp_path, monkeypatch):
    from app.documentimages import MAX_EXPORT_IMAGE_PIXELS, MAX_EXPORT_IMAGE_SIDE
    source, target = tmp_path / "large.pdf", tmp_path / "large.xlsx"
    stream = BytesIO()
    Image.new("RGB", (8, 8), "white").save(stream, format="PNG")
    with p.open() as doc:
        page = doc.new_page(width=7200, height=7200)
        page.insert_image(page.rect, stream=stream.getvalue())
        doc.save(source)
    render = p.Page.get_pixmap
    sizes = []
    def record(page, *args, **kwargs):
        image = render(page, *args, **kwargs)
        sizes.append((image.width, image.height))
        return image
    monkeypatch.setattr(p.Page, "get_pixmap", record)
    result, _ = convert_pdf_to_excel(str(source), str(target), include_all_content=True)
    assert sizes and all(w * h <= MAX_EXPORT_IMAGE_PIXELS and max(w, h) <= MAX_EXPORT_IMAGE_SIDE for w, h in sizes)
    assert any("降低分辨率" in warning for warning in result.warnings)


def test_background_processing_observes_cancellation_between_native_masks(monkeypatch):
    from app.pdf2excel.page_builder import _backgrounds
    stream = BytesIO()
    Image.new("RGBA", (200, 300), (50, 80, 120, 255)).save(stream, format="PNG")
    page = dict(items=[dict(kind="text", bbox=(0, 0, 100, 30), fill_colour="#325078"),
                       dict(kind="image", bbox=(0, 0, 200, 300), data=stream.getvalue(), image_role="background")])
    stop = Event()
    multiply = ImageChops.multiply
    def cancel_after_mask(*args):
        image = multiply(*args)
        stop.set()
        return image
    monkeypatch.setattr(ImageChops, "multiply", cancel_after_mask)
    with pytest.raises(OperationCancelled):
        _backgrounds(page, stop.is_set)


def test_cancel_during_excel_zip_write_keeps_existing_target(tmp_path, monkeypatch):
    from app.pdf2excel import converter
    source, target = tmp_path / "source.pdf", tmp_path / "target.xlsx"
    with p.open() as doc:
        doc.new_page().insert_text((40, 80), "Keep this content")
        doc.save(source)
    target.write_bytes(b"keep existing export")
    stop = Event()
    write_data = converter.ExcelWriter.write_data
    def cancel_before_first_zip_entry(writer):
        stop.set()
        return write_data(writer)
    monkeypatch.setattr(converter.ExcelWriter, "write_data", cancel_before_first_zip_entry)
    with pytest.raises(OperationCancelled):
        convert_pdf_to_excel(str(source), str(target), include_all_content=True, cancel_check=stop.is_set)
    assert target.read_bytes() == b"keep existing export"
    assert not list(tmp_path.glob(".pdf2excel-*"))
