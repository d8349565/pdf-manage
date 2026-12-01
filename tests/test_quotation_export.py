from io import BytesIO
from datetime import datetime
from zipfile import ZipFile
from xml.etree import ElementTree as ET

import openpyxl
import pymupdf as p
import pytest
from PIL import Image

from app.ocr.word_export import W
from app.pdf2excel.converter import convert_pdf_to_excel
from app.wordconvert import convert_batch


def make_quotation(path, *, visible_text=False):
    """A fictional form with a centered heading, two right-hand dates and unused ruled rows."""
    labels = []
    with p.open() as source:
        page = source.new_page(width=581, height=610)

        def label(x, y, text, size=9, *, center=False):
            font = 'china-s' if not text.isascii() else 'helv'
            if center:
                x -= p.get_text_length(text, fontname=font, fontsize=size) / 2
            labels.append(((x, y), text, size, font))
            page.insert_text((x, y), text, fontsize=size, fontname=font)

        label(298, 39, '示例材料有限公司', 17, center=True)
        label(298, 55, '示例工业园  业务部', 9, center=True)
        label(510, 56, '内部', 11)
        label(298, 95, '报价单', 25, center=True)
        label(418, 116, '报价日期')
        label(490, 116, '2026/12/01')
        label(418, 129, '有效期至')
        label(490, 129, '2026/12/31')
        label(38, 147, '客户：示例客户')
        label(38, 168, '以下为本次报价，金额及产品名称仅用于展示。')
        xs = (36, 80, 313, 395, 478, 560)
        ys = [175 + i * 16.6 for i in range(22)]
        for x in xs:
            page.draw_line((x, ys[0]), (x, ys[-1]), width=.65)
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y), width=.65)
        for x, heading in zip(xs, ('序号', '产品名称', '规格', '单价', '备注')):
            label(x + 5, 187, heading, 9)
        for r in range(1, 21):
            baseline = ys[r] + 12
            label(52, baseline, str(r), 8 + r % 3)
            if r <= 5:
                label(84, baseline, f'示例材料 {r}', 8 + r % 3)
                label(347, baseline, '18.0', 9)
                label(420, baseline, '29.90', 8 if r % 2 else 10)
        label(38, 550, '备注：本页数据仅供演示。')
        pix = page.get_pixmap(matrix=p.Matrix(2, 2))
        im = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
        stream = BytesIO()
        im.rotate(.32, Image.Resampling.BICUBIC, fillcolor='white').save(stream, format='PNG')
    with p.open() as scan:
        page = scan.new_page(width=581, height=610)
        page.insert_image(page.rect, stream=stream.getvalue())
        for point, text, size, font in labels:
            page.insert_text(point, text, fontname=font, fontsize=size, render_mode=0 if visible_text else 3)
        scan.save(path)


@pytest.mark.parametrize('visible_text', [False, True])
def test_quotation_exports_editable_header_and_full_grid(tmp_path, visible_text):
    pdf, docx, xlsx = (tmp_path / name for name in ('example.pdf', 'example.docx', 'example.xlsx'))
    make_quotation(pdf, visible_text=visible_text)
    result, _, _ = convert_batch([(str(pdf), str(docx))], False, lambda *args: None,
                                  lambda: False, direction='pdf_to_word')
    assert result[0]['state'] == 'success', result
    with ZipFile(docx) as archive:
        assert not any(n.startswith('word/media/') for n in archive.namelist())
        root = ET.fromstring(archive.read('word/document.xml'))
        table, = root.iter(f'{{{W}}}tbl')
        assert len(table.findall(f'{{{W}}}tr')) == 21
        assert all(len(row.findall(f'{{{W}}}tc')) == 5 for row in table.findall(f'{{{W}}}tr'))
        assert not list(table.iter(f'{{{W}}}gridSpan'))
    result, _ = convert_pdf_to_excel(str(pdf), str(xlsx), content_mode='editable')
    table, = result.tables
    assert (table.row_count, table.col_count) == (21, 5)
    book = openpyxl.load_workbook(xlsx)
    try:
        ws = book.active
        cells = {c.value: c for row in ws for c in row if c.value is not None}
        assert ws.max_column == 5 and not ws.merged_cells.ranges
        assert cells['报价单'].alignment.horizontal == 'centerContinuous'
        assert cells[datetime(2026, 12, 1)].column == cells[datetime(2026, 12, 31)].column == 5
        header = cells['序号'].row
        assert sum(c.font.bold for c in ws[header]) == 5
        assert ws.cell(header + 1, 4).value == 29.9
        assert ws.cell(header + 1, 4).number_format == '0.00'
        assert len({ws.row_dimensions[header + r].height for r in range(1, 21)}) == 1
        assert len({(c.font.name, c.font.sz) for row in ws.iter_rows(min_row=header + 1, max_row=header + 20)
                    for c in row}) == 1
        assert all(ws.cell(header + r, 5).border.bottom.style for r in range(1, 21))
        assert ws.cell(header + 20, 1).value == 20
        assert ws.auto_filter.ref == f'A{header}:E{header + 5}'
    finally:
        book.close()


def test_unrelated_tables_use_their_own_schema_on_one_page(tmp_path):
    pdf, xlsx = tmp_path / 'records.pdf', tmp_path / 'records.xlsx'
    with p.open() as doc:
        page = doc.new_page(width=500, height=560)
        for top, rows in [(65, [('Batch', 'Date', 'Progress', 'Team'),
                                ('0028', '2026-07-01', '12.50%', 'North'),
                                ('0031', '2026-07-03', '97.00%', 'West')]),
                          (290, [('Blue', 'Indigo'), ('Green', 'Mint'), ('Red', 'Coral')])]:
            count = len(rows[0])
            for step in range(count + 1):
                page.draw_line((40 + 100 * step, top), (40 + 100 * step, top + 72))
            for r in range(len(rows) + 1):
                page.draw_line((40, top + r * 24), (40 + count * 100, top + r * 24))
            for r, values in enumerate(rows):
                for c, text in enumerate(values):
                    page.insert_text((47 + 100 * c, top + 16 + r * 24), text, fontsize=10)
        doc.save(pdf)
    result, _ = convert_pdf_to_excel(str(pdf), str(xlsx), content_mode='editable')
    assert [(t.row_count, t.col_count) for t in result.tables] == [(3, 4), (3, 2)]
    word = tmp_path / 'records.docx'
    result, _, _ = convert_batch([(str(pdf), str(word))], False, lambda *args: None,
                                  lambda: False, direction='pdf_to_word')
    assert result[0]['state'] == 'success', result
    with ZipFile(word) as archive:
        assert not any(n.startswith('word/media/') for n in archive.namelist())
        root = ET.fromstring(archive.read('word/document.xml'))
        assert len(list(root.iter(f'{{{W}}}tbl'))) == 2
    book = openpyxl.load_workbook(xlsx)
    try:
        cells = {c.value: c for row in book.active for c in row if c.value is not None}
        assert cells['0028'].data_type == 's'
        assert cells[datetime(2026, 7, 1)].data_type == 'd'
        assert cells[.125].number_format == '0.00%' and cells[.125].alignment.horizontal == 'right'
        assert cells['Batch'].font.bold and not cells['Blue'].font.bold
        assert cells['Green'].row == cells['Blue'].row + 1
    finally:
        book.close()
