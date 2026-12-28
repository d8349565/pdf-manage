"""Protect real blanks and recorded values during optional numeric rereads."""
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from app.ocr import scan_digits
from app.pdf2excel.models import CellModel


@pytest.mark.parametrize('mark', ['empty', 'dash', 'rule', 'dot', 'one'])
def test_isolated_digit_requires_two_rules_and_ink_separate_from_them(mark):
    mask = Image.new('L', (100, 54))
    draw = ImageDraw.Draw(mask)
    cell = CellModel(5, 2, bbox=(3.6, 0, 32.4, 18))
    draw.line((10, 0, 10, 50), fill=255)
    if mark == 'dash':
        draw.line((50, 25, 70, 25), fill=255)
    elif mark == 'rule':
        draw.line((65, 11, 65, 38), fill=255)
    elif mark == 'dot':
        draw.rectangle((62, 24, 65, 27), fill=255)
    elif mark == 'one':
        draw.line((61, 18, 68, 13, 68, 35), width=3, fill=255)
    assert not scan_digits._isolated_ink(cell, mask, (0, 0))
    draw.line((90, 0, 90, 50), fill=255)
    assert bool(scan_digits._isolated_ink(cell, mask, (0, 0))) == (mark == 'one')


def test_confirmed_digit_never_overwrites_existing_text_or_zero(monkeypatch):
    cells = [CellModel(4, 1, '—', '—'), CellModel(4, 2, '', 0), CellModel(4, 3)]
    table = SimpleNamespace(cells=list(cells))
    monkeypatch.setattr(scan_digits, 'recover_missing_digits',
                        lambda *args: {(4, 1): '1', (4, 2): '2', (4, 3): '3'})
    scan_digits.fill_missing_digits(None, [table], None, None)
    assert table.cells[:2] == cells[:2]
    assert table.cells[2].value == 3 and table.cells[2].text == '3'


def test_unbalanced_candidate_group_stays_inside_retry_crop(monkeypatch):
    cells = {(r, c): CellModel(r, c, bbox=(c*20, r*20, c*20+20, r*20+20))
             for r in range(8) for c in range(1, 7)}
    targets = {k: (cells[k], None, None) for k in ((2, 2), (2, 3), (5, 4))}
    checked = set()

    def read(page, engine, image_path, box, dpi, group, cancel):
        for key, (cell, _, _) in group.items():
            assert box.contains((cell.bbox[0]+10, cell.bbox[1]+10))
            checked.add(key)
        return {k: '1' if dpi == 300 else '7' for k in group}

    monkeypatch.setattr(scan_digits, '_digit_reads', read)
    assert scan_digits._confirm_digits(None, None, None, cells, [], targets.copy(), None, None, None) == {}
    assert checked == set(targets)


def test_second_label_must_match_existing_first_line_and_use_its_own_baseline():
    import pymupdf as p
    top = (SimpleNamespace(text='AcmeCo', confidence=.999), p.Rect(4, 1, 80, 13))
    bottom = (SimpleNamespace(text='公司名称', confidence=.995), p.Rect(4, 12, 80, 25))
    cell = p.Rect(0, 0, 120, 26)
    assert scan_digits._second_line([bottom, top], cell, 'Acme Co') == '公司名称'
    assert scan_digits._second_line([top, bottom], cell, 'Other') is None
    assert scan_digits._second_line([top, (bottom[0], top[1])], cell, 'AcmeCo') is None
    assert scan_digits._second_line([top, bottom, bottom], cell, 'AcmeCo') is None
    bottom[0].confidence = .8
    assert scan_digits._second_line([top, bottom], cell, 'AcmeCo') is None


def test_replace_one_only_with_matching_diagonal_and_same_table_reference():
    import pymupdf as p
    cells = []
    with p.open() as pdf:
        page = pdf.new_page(width=100, height=180)
        for i in range(5):
            y = 10 + i*30
            page.draw_line((42, y+7), (37 if i != 3 else 42, y+22), width=1.4)
            if i == 4:
                page.draw_line((36, y+22), (45, y+22), width=1.4)
            cells.append(CellModel(i, 1, '1', 1, bbox=(20,y,60,y+30)))
        grid = SimpleNamespace(cells=cells, detection_strategy='raster_grid')
        scan_digits.restore_slashes(page, [grid], None)
        assert [c.value for c in cells] == [1]*5
        cells[0] = CellModel(0, 1, '/', '/', bbox=cells[0].bbox)
        scan_digits.restore_slashes(page, [grid], None)
        assert [c.value for c in cells] == ['/', '/', '/', 1, 1]


@pytest.mark.parametrize('mode', ['tables', 'editable', 'layout'])
def test_previously_recognized_scan_rechecks_cells_in_each_export_mode(tmp_path, monkeypatch, mode):
    import pymupdf as p
    from openpyxl import load_workbook
    from app import documentlayout
    from app.pdf2excel import converter
    from app.pdf2excel.models import TableModel

    source, target = tmp_path / 'recognized.pdf', tmp_path / 'out.xlsx'
    cells = []
    with p.open() as paper, p.open() as pdf:
        scan = paper.new_page(width=100, height=180)
        for i in range(5):
            y = 10 + i*30
            scan.draw_line((42, y+7), (37 if i < 3 else 42, y+22), width=1.4)
            cells.append(CellModel(i, 0, '1' if i else '/', 1 if i else '/', bbox=(20,y,60,y+30)))
        page = pdf.new_page(width=100, height=180)
        page.insert_image(page.rect, stream=scan.get_pixmap(dpi=240).tobytes('png'))
        page.insert_text((22, 25), 'Hidden OCR layer', fontsize=8, render_mode=3)
        pdf.save(source)

    table = TableModel(1, (20, 10, 60, 160), 5, 1, cells, [30]*5, [40], detection_strategy='raster_grid')
    monkeypatch.setattr(converter, 'detect_tables', lambda *a, **k: [table])
    block = dict(kind='table', bbox=table.bbox, table=table, cell_runs={})
    monkeypatch.setattr(documentlayout, 'page_layout', lambda *a, **k: ([block], []))
    reread = []
    monkeypatch.setattr(scan_digits, 'fill_missing_digits',
                        lambda page, tables, runtime, cancel: reread.append((page.number, runtime)))
    converter.convert_pdf_to_excel(str(source), str(target), content_mode=mode, ocr_runtime=tmp_path)
    workbook = load_workbook(target)
    try:
        values = [c.value for row in workbook.active for c in row if c.value is not None]
        assert values == ['/', '/', '/', 1, 1]
    finally:
        workbook.close()
    assert reread == [(0, tmp_path)]
