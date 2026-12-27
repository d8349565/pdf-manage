"""Generated PDF samples for the default, continuously editable Word export."""
from dataclasses import replace
import os
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pymupdf as p
import pytest

from app.ocr.word_export import W, WP, picture
from app.wordconvert import convert_batch
from test_word_fidelity_office import create_sample
from test_word_native_export import native_word_document


def export(source, target):
    results, cancelled, _ = convert_batch([(str(source), str(target))], False, lambda *_: None, lambda: False,
                                          direction='pdf_to_word')
    assert not cancelled and results[0]['state'] == 'success', results
    with ZipFile(target) as archive:
        root = ET.fromstring(archive.read('word/document.xml'))
    assert root.find(f'.//{{{W}}}framePr') is None
    assert root.find(f'.//{{{W}}}txbxContent') is None
    assert root.find(f'.//{{{W}}}tblpPr') is None
    return root, results[0]['message']


def text(node):
    return ''.join(entry.text or '' for entry in node.iter(f'{{{W}}}t'))


def make_report(path):
    with p.open() as doc:
        for index in range(4):
            page = doc.new_page(width=430, height=370)
            page.insert_text((40, 20), 'Generated report header', fontsize=8)
            if index == 0:
                page.insert_text((42, 59), 'Editable project report', fontsize=19, fontname='hebo')
                page.insert_text((42, 87), 'The conversion keeps this continuous sentence together', fontsize=12)
                page.insert_text((42, 102), 'even where a printed line ends.', fontsize=12)
                page.insert_text((42, 320), 'This sentence continues across the PDF page boundary', fontsize=12)
            elif index == 1:
                page.insert_text((42, 59), 'with the rest of the same paragraph.', fontsize=12)
            for row in range(6):
                page.insert_text((42, 128+row*28), f'Report passage {index+1}.{row+1} keeps its reading order.',
                                 fontsize=12)
            page.insert_text((40, 355), str(index+1), fontsize=8)
        doc.save(path)


def make_wrapped_figure(path):
    with p.open() as doc:
        page = doc.new_page(width=460, height=485)
        page.insert_text((45, 58), 'Figure with text wrapping', fontsize=20)
        image = p.Pixmap(p.csRGB, p.IRect(0, 0, 120, 75))
        image.clear_with(100)
        page.insert_image((302, 94, 418, 166), pixmap=image)
        page.insert_text((45, 111), 'This description runs beside the picture', fontsize=12)
        page.insert_text((45, 127), 'and continues within the same paragraph.', fontsize=12)
        page.insert_text((45, 196), 'The next section goes below the picture.', fontsize=12)
        doc.save(path)


def make_stamped_scan(path):
    labels = [
        ((45, 47), 'Scanned equipment table', 19),
        ((65, 131), 'Description', 13), ((277, 131), 'Amount', 13),
        ((65, 210), 'Projector', 13), ((277, 210), '1280.50', 13),
        ((65, 285), 'Cables', 13), ((277, 285), '42.75', 13),
        ((45, 350), 'The note below the table remains editable.', 12),
    ]
    with p.open() as drawing, p.open() as doc:
        page = drawing.new_page(width=460, height=428)
        for y in (100, 150, 236, 310):
            page.draw_line((45,y), (415,y), color=(.1,.1,.1), width=.75)
        for x in (45, 246, 415):
            page.draw_line((x,100), (x,310), color=(.1,.1,.1), width=.75)
        for point, label, size in labels:
            page.insert_text(point, label, fontsize=size)
        page.draw_circle((323, 199), 28, color=(.85,.06,.08), width=3)
        # Draw recognizable stamp ink across the printed amount.
        page.draw_line((304, 205), (343, 195), color=(.85,.06,.08), width=2)
        page = doc.new_page(width=460, height=428)
        page.insert_image(page.rect, pixmap=drawing[0].get_pixmap(dpi=180))
        for point, label, size in labels:
            page.insert_text(point, label, fontsize=size, render_mode=3)
        doc.save(path)


def test_default_reflow_joins_lines_and_drops_source_page_breaks(tmp_path):
    source, target = tmp_path / 'report.pdf', tmp_path / 'report.docx'
    make_report(source)
    original = source.read_bytes()
    root, _ = export(source, target)
    paragraphs = [text(node) for node in root.findall(f'.//{{{W}}}body/{{{W}}}p')]
    assert 'The conversion keeps this continuous sentence together even where a printed line ends.' in paragraphs
    assert 'This sentence continues across the PDF page boundary with the rest of the same paragraph.' in paragraphs
    assert len(list(root.iter(f'{{{W}}}sectPr'))) == 1
    assert root.find(f'.//{{{W}}}br') is None
    assert source.read_bytes() == original
    with ZipFile(target) as archive:
        assert b'Generated report header' in archive.read('word/header1.xml')
        assert b'instr="PAGE"' in archive.read('word/footer1.xml')


def test_default_reflow_keeps_word_columns_tables_and_wrapped_images(tmp_path):
    source, target = tmp_path / 'layout.pdf', tmp_path / 'layout.docx'
    create_sample(source)
    root, _ = export(source, target)
    assert any(node.get(f'{{{W}}}num') == '2' for node in root.iter(f'{{{W}}}cols'))
    assert text(root).index('Left column paragraph 6.') < text(root).index('Right column paragraph 1.')
    heading = next(node for node in root.iter(f'{{{W}}}p') if text(node) == 'Table and merged cells')
    assert heading.find(f'.//{{{W}}}pStyle').get(f'{{{W}}}val').startswith('Heading')
    table = root.find(f'.//{{{W}}}tbl')
    assert table is not None and table.find(f'.//{{{W}}}gridSpan').get(f'{{{W}}}val') == '3'
    rows = [[text(cell) for cell in row.findall(f'{{{W}}}tc')] for row in table.findall(f'{{{W}}}tr')]
    assert rows[2][1:] == ['3', '120.00']
    assert rows[3] == ['Beta', '7', '980.50']
    assert table.find(f'.//{{{W}}}shd') is not None
    assert all(node.get(f'{{{W}}}hRule') == 'atLeast' for node in table.iter(f'{{{W}}}trHeight'))

    source, target = tmp_path / 'wrap.pdf', tmp_path / 'wrap.docx'
    make_wrapped_figure(source)
    root, _ = export(source, target)
    anchor = root.find(f'.//{{{WP}}}anchor')
    assert anchor is not None and anchor.find(f'{{{WP}}}wrapSquare') is not None
    assert anchor.find(f'{{{WP}}}positionV').get('relativeFrom') == 'paragraph'


def test_default_reflow_keeps_inseparable_stamp_in_its_cell(tmp_path):
    source, target = tmp_path / 'scanned.pdf', tmp_path / 'scanned.docx'
    make_stamped_scan(source)
    root, message = export(source, target)
    rows = list(root.iter(f'{{{W}}}tr'))
    cells = rows[1].findall(f'{{{W}}}tc')
    assert text(cells[0]) == 'Projector'
    assert text(cells[1]).strip() == ''
    drawing = cells[1].find(f'.//{{{WP}}}docPr')
    assert drawing is not None and drawing.get('descr') == '1280.50'
    assert text(rows[2].findall(f'{{{W}}}tc')[1]) == '42.75'
    assert '原 PDF 第 1 页' in message and '局部原图' in message


def test_default_reflow_repairs_a_table_with_misassigned_fields(tmp_path, monkeypatch):
    from app.pdf2excel import detector

    source, target = tmp_path / 'table.pdf', tmp_path / 'table.docx'
    create_sample(source)
    detect = detector.detect_tables

    def misassigned(*args, **kwargs):
        tables = detect(*args, **kwargs)
        return [replace(table, cells=[replace(cell, text={'120.00': '980.50', '980.50': '120.00'}.get(cell.text, cell.text))
                                      for cell in table.cells]) for table in tables]

    monkeypatch.setattr(detector, 'detect_tables', misassigned)
    root, message = export(source, target)
    assert root.find(f'.//{{{W}}}tbl') is None
    assert text(root).index('120.00') < text(root).index('980.50')
    assert '原 PDF 第 2 页表格行列待核对' in message


def make_recognized_pages(path, pages, *, artwork=None, fontname='china-s'):
    """Model the OCR search layer over a rendered scan for fast regressions."""
    with p.open() as artwork_doc, p.open() as recognized:
        for index, labels in enumerate(pages):
            original = artwork_doc.new_page(width=500, height=700)
            original.draw_rect(original.rect, color=None, fill=(.97,.965,.945))
            if artwork:
                artwork(original, index)
            for point, phrase, size in labels:
                original.insert_text(point, phrase, fontsize=size, fontname=fontname)
            page = recognized.new_page(width=500, height=700)
            page.insert_image(page.rect, pixmap=original.get_pixmap(dpi=180))
            for point, phrase, size in labels:
                page.insert_text(point, phrase, fontsize=size, fontname=fontname, render_mode=3)
        recognized.save(path)


def test_scan_reflow_keeps_page_spanning_prose_on_separate_pages_with_running_footer(tmp_path):
    source, target = tmp_path / 'scan.pdf', tmp_path / 'scan.docx'
    make_recognized_pages(source, [
        [((45, 94), '夜班交接', 20), ((430, 36), '值班记录', 10), ((45, 36), '公园办公室', 10),
         ((45, 628), '请完成核对并确认走廊', 12), ((45, 673), '夜班记录', 9), ((419, 673), '01/02', 9)],
        [((45, 74), '通道无阻后再离开。', 12), ((45, 36), '公园办公室', 10), ((430, 36), '值班记录', 10),
         ((45, 182), '备用钥匙留在抽屉中。', 12), ((45, 675), '夜班记录', 9), ((419, 672), '02 ／02', 9)],
    ])
    root, _ = export(source, target)
    body = root.find(f'{{{W}}}body')
    paragraphs = body.findall(f'{{{W}}}p')
    last = next(i for i, node in enumerate(paragraphs) if '确认走廊' in text(node))
    assert text(paragraphs[last]).endswith('确认走廊')
    assert text(paragraphs[last + 1]).startswith('通道无阻后')
    assert paragraphs[last].find(f'{{{W}}}pPr/{{{W}}}sectPr') is not None
    assert '夜班记录' not in text(body)
    sections = list(root.iter(f'{{{W}}}sectPr'))
    assert [s.find(f'{{{W}}}type').get(f'{{{W}}}val') for s in sections] == ['continuous', 'nextPage']
    with ZipFile(target) as archive:
        footer = ET.fromstring(archive.read('word/footer1.xml'))
        assert 'word/footer2.xml' not in archive.namelist()
    assert '夜班记录' in text(footer)
    assert [node.get(f'{{{W}}}instr') for node in footer.iter(f'{{{W}}}fldSimple')] == ['PAGE', 'NUMPAGES']


def test_scan_reflow_keeps_route_diagram_with_labels_and_editable_caption(tmp_path):
    source, target = tmp_path / 'map.pdf', tmp_path / 'map.docx'

    def draw_route(page, _):
        page.draw_rect((43, 208, 454, 345), color=(.55,.60,.62), fill=(.89,.92,.92), width=1)
        page.draw_polyline([(93, 285), (210, 285), (210, 258), (388, 258)], color=(.14,.33,.39), width=4)
        page.draw_polyline([(382, 250), (395, 258), (382, 266)], color=(.14,.33,.39), width=3)
        for x, y in ((93, 285), (210, 285), (388, 258)):
            page.draw_circle((x,y), 5, color=None, fill=(.55,.22,.16))

    make_recognized_pages(source, [
        [((45, 60), '前往工具室', 18), ((45, 162), '从入口沿指引到库房。', 11),
         ((61, 315), '入口', 12), ((229, 286), '过道', 12), ((380, 315), '库房', 12),
         ((45, 374), '图一　领用工具路线', 10)]
    ], artwork=draw_route)
    root, _ = export(source, target)
    body = root.find(f'{{{W}}}body')
    captions = [node for node in body.findall(f'{{{W}}}p') if '领用工具路线' in text(node)]
    assert len(captions) == 1
    visuals = list(body.iter(f'{{{WP}}}docPr'))
    assert any(all(label in node.get('descr', '') for label in ('入口', '过道', '库房')) for node in visuals)
    assert sum(text(body).count(label) for label in ('入口', '库房')) == 2


def test_scan_reflow_joins_a_ragged_print_line_before_the_page_boundary(tmp_path):
    source, target = tmp_path / 'scan.pdf', tmp_path / 'scan.docx'
    make_recognized_pages(source, [
        [((45, 125), 'The floor crew checked the windows and confirmed both exit signs were clearly visible.', 11),
         ((45, 608), 'After turning off the corridor lights, please leave the recorded key', 11),
         ((45, 625), 'with the building attendant in the main lobby', 11),
         ((45, 675), 'Night log', 9), ((420, 675), 'Page 1 of 2', 9)],
        [((45, 70), 'until the cleanup team returns from its break.', 11),
         ((45, 675), 'Night log', 9), ((420, 675), 'Page 2 of 2', 9)],
    ], fontname='Times-Roman')
    root, _ = export(source, target)
    paragraphs = root.findall(f'.//{{{W}}}body/{{{W}}}p')
    assert any(text(node).endswith('the recorded key with the building attendant in the main lobby')
               for node in paragraphs)
    assert any(text(node).startswith('until the cleanup team') for node in paragraphs)


def test_scan_reflow_keeps_paired_titles_inside_their_columns(tmp_path):
    source, target = tmp_path / 'columns.pdf', tmp_path / 'columns.docx'
    labels = [((42, 60), '交接清单', 24), ((42, 104), '每个区的记录独立阅读', 11),
              ((42, 150), '东区', 19), ((268, 149), '西区', 19)]
    labels.extend([((42, y), phrase, 11) for y, phrase in (
        (209, '东侧窗扣已经检查完毕。请关好后门'),
        (229, '再把晚间记录交给门口值班员。'),
        (249, '柜子里的钥匙还剩两把。'),
        (310, '北墙的插座更换以后需要重新登记。'),
        (330, '记录本放到门口第三层。'),
        (350, '纸箱留给次日值班员检查。'),
    )])
    labels.extend([((268, y), phrase, 11) for y, phrase in (
        (208, '西侧工具已经交到值班处。把延长线'),
        (228, '收到大柜下层并贴好新标签。'),
        (248, '拖把已经晾干。'),
        (309, '西墙的应急灯已经连续亮了两分钟。'),
        (329, '抄下设备号留在检查卡上。'),
        (349, '右手边的纸袋需要补一个。'),
    )])

    def draw_divider(page, _):
        page.draw_line((245, 132), (245, 384), color=(.56,.57,.58), width=1)
        page.draw_line((42, 384), (458, 384), color=(.56,.57,.58), width=1)

    make_recognized_pages(source, [labels], artwork=draw_divider)
    root, _ = export(source, target)
    columns = root.find(f'.//{{{W}}}cols[@{{{W}}}num="2"]')
    assert columns is not None
    body = text(root)
    assert body.index('东区') < body.index('东侧窗扣') < body.index('西区') < body.index('西侧工具')
    assert root.find(f'.//{{{W}}}drawing') is None
    first_column = next(node for node in root.iter(f'{{{W}}}p') if text(node).startswith('东侧窗扣'))
    assert first_column.find(f'.//{{{W}}}keepNext') is not None


def test_scan_reflow_keeps_staggered_titles_and_later_sections_in_their_columns():
    from app.documentlayout import _column_cuts, _reading_order

    fragments = [
        dict(kind='text', text='巡查记录', bbox=(41,42,433,61), size=20, heading=True),
        dict(kind='text', text='东区', bbox=(45,147,82,168), size=19, heading=True),
        dict(kind='text', text='西区', bbox=(310,115,347,136), size=19, heading=True),
    ]
    for column, x in (('东', 45), ('西', 310)):
        for y, length in ((207, 170), (229, 155), (250, 141), (373, 210), (395, 189), (417, 178)):
            fragments.append(dict(kind='text', text=f'{column}栏记录 {y}', bbox=(x,y,x+length,y+14), size=12))
    cuts, region = _column_cuts(fragments, pair_headings=True)
    order = [item['text'] for item in _reading_order(fragments, cuts, region)]
    pieces = ['东区', '东栏记录 417', '西区', '西栏记录 417']
    assert [order.index(value) for value in pieces] == sorted(order.index(value) for value in pieces)


def test_scan_reflow_recovers_running_headers_and_displaced_footer_sequence(tmp_path):
    source, target = tmp_path / 'report.pdf', tmp_path / 'report.docx'
    split_header = [((45, 21), '设备巡查班', 10), ((386, 21), '夜间设备记', 10), ((45, 40), '录', 10)]
    make_recognized_pages(source, [
        [*split_header, ((45, 123), '结束当班工作', 19), ((45, 278), '离开前请确认走廊', 12),
         ((45, 299), '夜班交接记录', 9), ((411, 299), '01/02', 9),
         ((45, 332), '通道无阻后再离开。', 12)],
        [*split_header, ((45, 127), '柜门要锁好。', 12)],
        [((45, 21), '设备巡查班', 10), ((386, 38), '夜间设备记录', 10),
         ((45, 125), '交接单存入上层。', 12), ((45, 342), '夜班交接记录', 9), ((411, 342), '02 ／02', 9)],
    ])
    root, _ = export(source, target)
    assert '离开前请确认走廊通道无阻后再离开。' in text(root)
    assert '夜班交接记录' not in text(root) and '夜间设备记' not in text(root)
    with ZipFile(target) as archive:
        header = ET.fromstring(archive.read('word/header1.xml'))
        footer = ET.fromstring(archive.read('word/footer1.xml'))
    assert text(header) == '设备巡查班夜间设备记录'
    assert '夜班交接记录' in text(footer)
    assert [field.get(f'{{{W}}}instr') for field in footer.iter(f'{{{W}}}fldSimple')] == ['PAGE', 'NUMPAGES']


def test_scan_reflow_rejoins_prose_at_the_observed_wide_line_spacing(tmp_path):
    source, target = tmp_path / 'report.pdf', tmp_path / 'report.docx'
    make_recognized_pages(source, [
        [((45, 68), '值守记录', 21),
         ((45, 180), '今晚关门前请核对走廊的门禁和钥匙登记表，先把记录单夹在北门', 12),
         ((45, 212), '旁边的工具架上，再协助接班同事登记。交接时应先取出备', 12),
         ((45, 244), '用钥匙，检查标签后把它放回原位。', 12),
         ((45, 319), '第二天继续核对晚班登记册。', 12)],
    ])
    root, _ = export(source, target)
    paragraphs = [text(p) for p in root.findall(f'.//{{{W}}}body/{{{W}}}p')]
    assert any('北门旁边的工具架' in value and '备用钥匙' in value for value in paragraphs)
    assert '第二天继续核对晚班登记册。' in paragraphs


def test_default_scan_export_uses_named_adaptive_word_styles(tmp_path):
    source, target = tmp_path / 'scan.pdf', tmp_path / 'scan.docx'
    make_recognized_pages(source, [[
        ((164,75), '馆藏巡检记录', 28),
        ((44,125), '一、交接检查', 22),
        ((44,159), '先在登记册上记录接班人和到岗时间。', 10),
        ((44,180), '工具如有损坏，按编号登记后归还。', 10),
        ((44,227), '设备检查', 18),
        ((44,259), '核对北门闭锁状态和夜间巡查记录。', 10),
        ((44,279), '门禁灯变色时，写明发现时间。', 10),
        ((44,325), '备用钥匙', 15),
        ((44,356), '钥匙存放在第二个抽屉内。', 10),
        ((44,378), '试用以后及时把钥匙放回去。', 10),
        ((44,399), '标签磨损时附上一张新的登记条。', 10),
    ]])
    root, _ = export(source, target)
    with ZipFile(target) as archive:
        styles = ET.fromstring(archive.read('word/styles.xml'))
    # This narrow scan reaches the 8.5 pt body floor. The heading hierarchy
    # and auto line pitch belong to the named styles, never to individual runs.
    specimens = (
        ('馆藏巡检记录', 'ScanTitle', 'SimHei', 32),
        ('交接检查', 'ScanHeading1', 'SimHei', 28),
        ('设备检查', 'ScanHeading2', 'Microsoft YaHei', 24),
        ('备用钥匙', 'ScanHeading3', 'Microsoft YaHei', 21),
        ('先在登记册上记录', 'ScanBody', 'Microsoft YaHei', 17),
    )
    for phrase, identity, font, size in specimens:
        node = next(entry for entry in root.findall(f'.//{{{W}}}body/{{{W}}}p') if phrase in text(entry))
        assert node.find(f'{{{W}}}pPr/{{{W}}}pStyle').get(f'{{{W}}}val') == identity
        assert not node.findall(f'{{{W}}}r/{{{W}}}rPr/{{{W}}}sz')
        style = next(entry for entry in styles.findall(f'{{{W}}}style') if entry.get(f'{{{W}}}styleId') == identity)
        rpr = style.find(f'{{{W}}}rPr')
        assert rpr.find(f'{{{W}}}rFonts').get(f'{{{W}}}eastAsia') == font
        assert rpr.find(f'{{{W}}}sz').get(f'{{{W}}}val') == str(size)
    assert style.find(f'{{{W}}}pPr/{{{W}}}spacing').get(f'{{{W}}}line') == '348'


def test_reflow_picture_fits_content_height_without_stretching():
    body = ET.Element(f'{{{W}}}body')
    drawing = dict(bbox=(0,0,100,400))
    picture(body, drawing, 'rId1', 1, 200, available_height=280)
    picture(body, drawing, 'rId2', 2, 300, available_height=550)
    sizes = [(int(node.get('cx')), int(node.get('cy'))) for node in body.iter(f'{{{WP}}}extent')]
    assert sizes == [(70*12700,280*12700), (100*12700,400*12700)]


@pytest.mark.skipif(os.environ.get('ZHIXU_WORD_FIDELITY_OFFICE') != '1',
                    reason='Requires explicit real Word sample validation')
def test_real_word_reflow_and_layout(tmp_path, native_word_document):
    word, _ = native_word_document
    for name, generate in (('report', make_report), ('layout', create_sample),
                           ('wrap', make_wrapped_figure), ('stamp', make_stamped_scan)):
        source, target = tmp_path / f'{name}.pdf', tmp_path / f'{name}.docx'
        generate(source)
        export(source, target)
        opened = word.Documents.Open(str(target), ReadOnly=False, AddToRecentFiles=False, Visible=False)
        try:
            assert all(shape.Type == 13 for shape in opened.Shapes)
            if name == 'wrap':
                assert opened.Shapes.Count == 1
            assert opened.Tables.Count == (1 if name in ('layout', 'stamp') else 0)
            opened.Repaginate()
            opened.ExportAsFixedFormat(str(tmp_path / f'{name}-word.pdf'), 17)
            if name == 'report':
                start = opened.Content.Duplicate
                end = opened.Content.Duplicate
                assert start.Find.Execute(FindText='Report passage 1.1')
                assert end.Find.Execute(FindText='Report passage 4.6')
                final_page = end.Information(3)
                assert final_page > start.Information(3)
                selected = opened.Range(start.Start, end.End)
                assert 'Report passage 2.1' in selected.Text and 'Report passage 3.1' in selected.Text
                found = opened.Content.Duplicate
                assert found.Find.Execute(FindText='keeps this continuous sentence together even')
                found.Text = 'makes the joined paragraph editable even'
                assert 'makes the joined paragraph editable' in opened.Content.Text
                inserted = 'Additional editable text flows to the next page. ' * 150
                position = start.Start
                start.InsertBefore(inserted)
                opened.Repaginate()
                tail = opened.Content.Duplicate
                assert tail.Find.Execute(FindText='Report passage 4.6')
                assert tail.Information(3) > final_page
                opened.ExportAsFixedFormat(str(tmp_path / 'report-edited.pdf'), 17)
                opened.Range(position, position+len(inserted)).Delete()
                opened.Repaginate()
                assert tail.Information(3) == final_page
            elif name in ('layout', 'wrap'):
                target_range = opened.Tables(1).Range if name == 'layout' else opened.Shapes(1).Anchor
                page_before = target_range.Information(3)
                inserted = ('An editable paragraph added before the related content.\r' * 36)
                opened.Range(0, 0).InsertBefore(inserted)
                opened.Repaginate()
                target_range = opened.Tables(1).Range if name == 'layout' else opened.Shapes(1).Anchor
                assert target_range.Information(3) > page_before
                opened.Range(0, len(inserted)).Delete()
                opened.Repaginate()
                assert target_range.Information(3) == page_before
        finally:
            opened.Close(SaveChanges=False)


@pytest.mark.skipif(os.environ.get('ZHIXU_WORD_FIDELITY_OFFICE') != '1' or not os.environ.get('ZHIXU_WORD_TEST_OCR'),
                    reason='Requires real Word and a local offline OCR test component')
def test_real_word_reflow_from_image_only_pdf(tmp_path, native_word_document, monkeypatch):
    from PyQt6.QtCore import QCoreApplication
    from generate_scan_word_scenario import make_reference

    qt_app = QCoreApplication.instance() or QCoreApplication([])
    word, _ = native_word_document
    runtime = Path(os.environ['ZHIXU_WORD_TEST_OCR']).resolve()
    monkeypatch.setattr('app.ocr.model_manager.default_runtime_dir', lambda: runtime)
    monkeypatch.setattr('app.storage.directory', lambda kind: tmp_path / kind)
    reference, source, target = (tmp_path / name for name in ('reference.pdf', 'scan.pdf', 'scan.docx'))
    make_reference(reference)
    with p.open(reference) as original, p.open() as scan:
        for page in original:
            image_page = scan.new_page(width=page.rect.width, height=page.rect.height)
            image_page.insert_image(image_page.rect, pixmap=page.get_pixmap(dpi=220, alpha=False))
            assert not image_page.get_text().strip()
        scan.save(source)
    original = source.read_bytes()
    root, message = export(source, target)
    assert len(list(root.iter(f'{{{W}}}tbl'))) == 3
    assert '局部原图' in message and source.read_bytes() == original
    opened = word.Documents.Open(str(target), ReadOnly=True, AddToRecentFiles=False, Visible=False)
    try:
        assert opened.Tables.Count == 3
        assert '14,040.00' in opened.Tables(2).Cell(3, 5).Range.Text
        assert '48,000.00' in opened.Content.Text
        assert opened.InlineShapes.Count > 0
        opened.ExportAsFixedFormat(str(tmp_path / 'scan-word.pdf'), 17)
    finally:
        opened.Close(SaveChanges=False)
