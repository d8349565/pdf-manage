"""Weak-rule grids use unrelated fields and include negative narrative controls."""
from zipfile import ZipFile
from xml.etree import ElementTree as ET

import openpyxl
import pymupdf as p
import pytest

from app.documentlayout import page_layout,pdf_to_text
from app.ocr.word_export import W,convert_ocr_pdf_to_docx
from app.pdf2excel.converter import convert_pdf_to_excel


def make_table(path,columns,*,shading=False,numeric=True,wrap=False,rotation=0):
    expected=[]
    with p.open() as original:
        page=original.new_page(width=620,height=700)
        page.insert_text((45,65),'Workshop reference',fontsize=24)
        page.insert_text((45,100),'Narrative remains outside aligned fields.',fontsize=12)
        for row in range(4):
            values=[]
            top=180+row*50
            if shading and row==0:
                page.draw_rect(p.Rect(40,top,40+columns*105,top+50),fill=(.88,.94,.97),color=None)
            for column in range(columns):
                value=f'Label {column}' if row==0 else (f'{row*37+column}' if numeric and column else f'Item {row}{column}')
                if not numeric and row:
                    value=f'Group {chr(65+row)}{chr(65+column)}'
                if wrap and row==2 and column==1:
                    value+='\ncontinuation'
                for offset,line in enumerate(value.splitlines()):
                    page.insert_text((48+column*105,top+24+offset*14),line,fontsize=10)
                values.append(value)
            expected.append(values)
        page.insert_text((45,480),'Independent closing statement.',fontsize=12)
        raw=page.get_text('dict'); image=page.get_pixmap(dpi=120).tobytes('jpg',jpg_quality=85)
    with p.open() as scanned:
        page=scanned.new_page(width=620,height=700)
        page.insert_image(page.rect,stream=image)
        for block in raw['blocks']:
            for line in block.get('lines',()):
                for span in line['spans']:
                    page.insert_text(span['origin'],span['text'],fontsize=span['size'],render_mode=3)
        page.set_rotation(rotation)
        scanned.save(path)
    return expected


@pytest.mark.parametrize('columns,shading,numeric,wrap,rotation',[(3,False,True,False,0),(4,True,False,False,0),(5,True,True,True,0),(3,True,True,False,90)])
def test_weak_rule_tables_keep_cells_and_wrapped_content(tmp_path,columns,shading,numeric,wrap,rotation):
    source=tmp_path/'aligned.pdf'; expected=make_table(source,columns,shading=shading,numeric=numeric,wrap=wrap,rotation=rotation)
    with p.open(source) as doc:
        layout,_=page_layout(doc[0]); tables=[item['table'] for item in layout if item['kind']=='table']
        assert len(tables)==1
        table=tables[0]; actual=[['' for _ in range(columns)] for _ in range(4)]
        for cell in table.cells:actual[cell.row][cell.col]=cell.text
        assert actual==expected
    word=tmp_path/'result.docx'; txt=tmp_path/'result.txt'
    convert_ocr_pdf_to_docx(source,word,False,None,lambda:False); pdf_to_text(source,txt)
    with ZipFile(word) as archive:
        root=ET.fromstring(archive.read('word/document.xml'))
        table=list(root.iter(f'{{{W}}}tbl'))[0]
        actual=[[''.join(node.text or '' for node in cell.iter(f'{{{W}}}t')) for cell in row.findall(f'{{{W}}}tc')] for row in table.findall(f'{{{W}}}tr')]
        assert actual==[[value.replace('\n','') for value in row] for row in expected]
        assert 'Workshop reference' in ''.join(node.text or '' for node in root.iter(f'{{{W}}}t'))
    assert '\t'.join(expected[1]) in txt.read_text(encoding='utf-8-sig')
    if not rotation:
        excel=tmp_path/'result.xlsx'; convert_pdf_to_excel(str(source),str(excel))
        workbook=openpyxl.load_workbook(excel,data_only=True)
        try:assert [[str(value) for value in row] for row in workbook.active.values]==expected
        finally:workbook.close()


def test_short_nonnumeric_parallel_prose_is_not_a_table(tmp_path):
    source=tmp_path/'prose.pdf'
    make_table(source,3,numeric=False)
    with p.open(source) as doc:
        layout,_=page_layout(doc[0])
        assert not any(item['kind']=='table' for item in layout)


def test_default_word_and_editable_excel_use_the_source_fields(tmp_path):
    from app.wordconvert import convert_batch

    source, word, excel = (tmp_path / name for name in ('ocr.pdf', 'ocr.docx', 'ocr.xlsx'))
    expected = make_table(source, 3, shading=True)
    original = source.read_bytes()
    results, _, _ = convert_batch([(str(source), str(word))], False, lambda *args: None,
                                   lambda: False, direction='pdf_to_word')
    assert results[0]['state'] == 'success', results
    with ZipFile(word) as archive:
        root = ET.fromstring(archive.read('word/document.xml'))
        assert not any(name.startswith('word/media/') for name in archive.namelist())
        table, = root.iter(f'{{{W}}}tbl')
        assert [[''.join(t.text or '' for t in cell.iter(f'{{{W}}}t')) for cell in row.findall(f'{{{W}}}tc')]
                for row in table.findall(f'{{{W}}}tr')] == expected
        assert not list(table.iter(f'{{{W}}}gridSpan'))
        assert not list(table.iter(f'{{{W}}}vMerge'))
        assert 'Independent closing statement.' in ''.join(t.text or '' for t in root.iter(f'{{{W}}}t'))

    convert_pdf_to_excel(str(source), str(excel), content_mode='editable')
    with ZipFile(excel) as archive:
        assert not any(name.startswith('xl/media/') for name in archive.namelist())
    workbook = openpyxl.load_workbook(excel)
    try:
        ws = workbook.active
        assert ws.max_column == 3 and not ws.merged_cells.ranges
        rows = list(ws.values)
        start = next(index for index, row in enumerate(rows) if row[0] == expected[0][0])
        assert [[str(value) for value in row] for row in rows[start:start + len(expected)]] == expected
        assert isinstance(rows[start + 1][1], int)
        assert rows[0][0] == 'Workshop reference' and rows[-1][0] == 'Independent closing statement.'
    finally:
        workbook.close()
    assert source.read_bytes() == original


@pytest.mark.parametrize('narrow_field', [False, True])
def test_editable_grid_distinguishes_staggered_dividers_from_narrow_fields(narrow_field):
    with p.open() as doc:
        page = doc.new_page(width=400, height=280)
        for y in range(50, 171, 30):
            page.draw_line((30, y), (360, y))
        for row, divider in enumerate((140, 145, 140, 145)):
            y = 50 + 30 * row
            edges = (30, 140, 145, 250, 360) if narrow_field and row == 0 else (30, divider, 250, 360)
            for x in edges:
                page.draw_line((x, y), (x, y + 30))
            for column, x in enumerate((38, 158, 265)):
                page.insert_text((x, y + 20), str(3 * row + column + 10), render_mode=3)
        layout, _ = page_layout(page, editable_text=True)
        table, = [item['table'] for item in layout if item['kind'] == 'table']
        assert (table.row_count, table.col_count) == (4, 4 if narrow_field else 3)
        assert any(cell.col_span > 1 for cell in table.cells) == narrow_field
        assert sorted(int(cell.text) for cell in table.cells if cell.text) == list(range(10, 22))


def test_excel_all_content_keeps_recognized_weak_rule_tables_editable(tmp_path):
    source, target = tmp_path / 'weak-scan.pdf', tmp_path / 'all-content.xlsx'
    expected = make_table(source, 3, shading=True)
    before = source.read_bytes()

    result, _ = convert_pdf_to_excel(str(source), str(target), include_all_content=True)

    table, = result.tables
    assert table.detection_strategy == 'alignment_grid'
    assert (table.row_count, table.col_count) == (4, 3)
    workbook = openpyxl.load_workbook(target)
    try:
        cells = {str(cell.value): cell for row in workbook.active for cell in row if cell.value is not None}
        assert cells['Label 1'].column == cells[expected[1][1]].column
        assert cells[expected[1][1]].data_type == 'n'
        assert cells['Workshop reference'].row < cells['Label 0'].row
        assert cells['Label 0'].row < cells['Independent closing statement.'].row
    finally:
        workbook.close()
    assert source.read_bytes() == before


def test_editable_excel_requires_ocr_before_replacing_output(tmp_path):
    source, target = tmp_path / 'partial.pdf', tmp_path / 'existing.xlsx'
    with p.open() as doc:
        doc.new_page().insert_text((50, 50), 'First page')
        page = doc.new_page()
        pix = p.Pixmap(p.csRGB, p.IRect(0, 0, 20, 20))
        pix.clear_with(200)
        page.insert_image(page.rect, stream=pix.tobytes('png'))
        doc.save(source)
    target.write_bytes(b'existing workbook')
    with pytest.raises(ValueError, match='第 2 页.*OCR'):
        convert_pdf_to_excel(str(source), str(target), content_mode='editable')
    assert target.read_bytes() == b'existing workbook'
