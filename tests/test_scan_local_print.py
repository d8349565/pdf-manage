"""Offline contracts for scan-only geometry correction. No Office or network."""
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from openpyxl import Workbook
from PIL import Image, ImageDraw
import pymupdf as pdf
import pytest

from app.ocr.scan_typography import body_pitch, mark_letterhead, format_scan_paragraph
from app.ocr.word_export import W, paragraph
from app.pdf2excel.detector import _restore_decimal_tail
from app.pdf2excel.models import TableModel
from app.pdf2excel.raster_grid import _shaded_grid
from app.pdf2excel.scan_print import _place_ruled_table, fit_scan_page


def test_center_grid_with_same_print_area_and_keep_notes():
    book = Workbook()
    ws = book.active
    ws.append(['Heading'])
    for n in range(4):
        ws.append(['category', n, n * .2])
    ws.append(['Note'])
    ws.print_area = 'A1:C6'
    for col in 'ABC':
        ws.column_dimensions[col].width = 24
    for row in range(1, 7):
        ws.row_dimensions[row].height = 25
    table = TableModel(1, (85, 220, 510, 350), 4, 3, [], [32.5] * 4, [150, 125, 150],
                       detection_strategy='raster_grid')
    size = (595, 842)
    before = list(ws.values), ws.print_area
    fit_scan_page(ws, size)
    rows = [(2, table)]
    height = lambda i: ws.row_dimensions[i].height
    _place_ruled_table(ws, size, rows * 2, height)
    assert ws.page_margins.top == .25
    _place_ruled_table(ws, size, rows, height)
    assert 190 <= ws.page_margins.top * 72 <= 200
    assert height(1) == height(6) == 25 and height(3) >= 25
    assert ws.page_setup.fitToWidth == ws.page_setup.fitToHeight == 1
    assert (list(ws.values), ws.print_area) == before


@pytest.mark.parametrize('shade,closed', [(True, True), (True, False), (False, True)])
def test_shaded_projection_requires_closed_edges_and_retains_spanning_header(shade, closed):
    im = Image.new('L', (400, 560), 255)
    pen = ImageDraw.Draw(im)
    if shade:
        pen.rectangle((45, 60, 355, 110), fill=105)
    for y in range(60, 461, 50):
        pen.line((45, y, 355, y), fill=15, width=2)
    for x in [45, 140, 230, 355]:
        pen.line((x, 110 if x == 140 else 60, x, 370 if x == 45 and not closed else 460), fill=15, width=2)
    pix = SimpleNamespace(width=400, height=560, samples=im.tobytes(), x=0, y=0)
    lines = _shaded_grid(pix, 2)
    if not shade or not closed:
        assert not lines
    else:
        assert len(lines) == 13
        assert any(abs(a[0] - 70) < 1 and abs(a[1] - 55) < 1 for a, b in lines if a[0] == b[0])


def test_tail_needs_direct_contact_and_consistent_precision_on_both_sides():
    def span(text, start, stop):
        return dict(text=text, alpha=0, bbox=(start, 2, stop, 10))
    boxes = [(0, i*12, 60, i*12+12) if j == 0 else (60, i*12, 120, i*12+12)
             for i in range(5) for j in range(2)]
    fields = {i: [span('122.47', 12, 55)] for i in range(6)}
    fields[6] = [span('6,745.8', 16, 59)]
    fields[7] = [span('0', 60, 64), span('8,000.30', 72, 116)]
    fields[8] = [span('6,745.8', 16, 59)]
    fields[9] = [span('0', 64, 68), span('8,000.30', 72, 116)]
    _restore_decimal_tail(boxes, fields)
    assert [s['text'] for s in fields[6]] == ['6,745.8', '0']
    assert [s['text'] for s in fields[7]] == ['8,000.30']
    assert len(fields[8]) == 1 and len(fields[9]) == 2


@pytest.mark.parametrize('line', [True, False])
def test_red_separator_requires_visible_red_ink_not_just_a_red_title(line):
    with pdf.open() as d:
        page = d.new_page(width=360, height=500)
        if line:
            page.draw_line((35, 104), (325, 104), color=(.85, 0, 0), width=2)
        rows = [dict(kind='text', line_count=1, bbox=(40, y, 320, y+18)) for y in (45, 75, 148)]
        rows[0].update(scan_style='ScanTitle', colour='#c01010')
        mark_letterhead(page, rows)
        assert ('rule_gap' in rows[1]) == line
        node = paragraph(ET.Element('body'), '27', style='ScanBody', reflow=True, line_multiple=1)
        format_scan_paragraph(node, rows[1], 'ScanBody', 14, None, 1, 280)
        assert (node.find(f'.//{{{W}}}bottom') is not None) == line
        assert ''.join(node.itertext()) == '27'


def test_scan_rule_reuses_shaded_border_and_scales_with_last_line():
    from app.ocr.word_export import scaled_layout

    item = dict(kind='text', bbox=(20, 10, 340, 70), last_line_box=(20, 50, 100, 70), rule_gap=9)
    body = ET.Element('body')
    node = paragraph(body, 'Title', reflow=True, style='ScanTitle',
                     fill_colour='#DDDDDD', shading_padding=(2, 0, 4, 0))
    format_scan_paragraph(node, item, 'ScanTitle', 22, None, 1.15, 360)
    borders = node.findall(f'{{{W}}}pPr/{{{W}}}pBdr')
    assert len(borders) == 1
    assert [edge.tag.split('}')[-1] for edge in borders[0]] == ['top', 'left', 'bottom', 'right']
    bottom = borders[0].find(f'{{{W}}}bottom')
    assert bottom.get(f'{{{W}}}color') == 'B51F22' and bottom.get(f'{{{W}}}space') == '9'
    assert borders[0].find(f'{{{W}}}top').get(f'{{{W}}}color') == 'DDDDDD'
    scaled, = scaled_layout([item], .5)
    assert scaled['last_line_box'] == (10, 25, 50, 35)
    assert scaled['rule_gap'] == 4.5 and item['rule_gap'] == 9


def test_spacing_uses_prose_evidence_and_excludes_tables_and_columns():
    item = dict(kind='text', text='段落正文' * 25, scanned=True, size=15, line_count=5,
                bbox=(20, 100, 430, 240))
    assert 29 < body_pitch([item], 14) < 31
    assert body_pitch([dict(item, column_count=2)], 14) is None
    assert body_pitch([item, dict(kind='table')], 14) is None
    assert body_pitch([dict(item, text='A' * 100)], 14) is None
