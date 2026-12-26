"""Overlapping ink on adjacent baselines must not create overlapping worksheet cells."""
from io import BytesIO
from itertools import combinations

import openpyxl
import pymupdf
import pytest

from app.pdf2excel import converter
from app.pdf2excel.excel_builder import build_workbook
from app.pdf2excel.models import CellModel, TableModel


def _text(text, box):
    return dict(kind="text", bbox=box, text=text, size=10)


def _roundtrip(items):
    page = dict(page_no=1, width=250, height=120, items=items)
    book = build_workbook([], pages=[page])
    stream = BytesIO()
    book.save(stream)
    book.close()
    stream.seek(0)
    return openpyxl.load_workbook(stream)


@pytest.mark.parametrize("reverse", [False, True])
def test_offset_lines_keep_both_anchors_and_separate_merges(reverse):
    items = [_text("Upper right", (122, 10, 180, 26)),
             _text("Lower left", (15, 20, 85, 38))]
    book = _roundtrip(items[::-1] if reverse else items)
    sheet = book.active
    for first, second in combinations(sheet.merged_cells.ranges, 2):
        assert first.isdisjoint(second), (first.coord, second.coord)
    assert sheet["D2"].value == "Upper right"
    assert sheet["B3"].value == "Lower left"
    assert "D2:E3" in sheet.merged_cells
    assert "B3:C4" in sheet.merged_cells
    assert len(sheet.merged_cells.ranges) > 1
    book.close()


def test_staggered_rows_only_limit_the_shared_whitespace():
    items = [_text("top", (174, 10, 213, 29)),
             _text("middle", (90, 24, 129, 44)),
             _text("bottom", (15, 39, 51, 61)),
             _text("separate", (15, 78, 51, 90))]
    book = _roundtrip(items)
    sheet = book.active
    assert {m.coord for m in sheet.merged_cells.ranges} == {
        "A1:G1", "F2:G3", "D3:E5", "B5:C6", "B8:G8"}
    assert [c.value for row in sheet for c in row if c.value] == [
        "PDF 第 1 页", "top", "middle", "bottom", "separate"]
    book.close()


def test_same_anchor_retains_both_literals():
    book = _roundtrip([_text("=2+1", (15, 20, 65, 38)),
                       _text("0003", (15, 20, 100, 40))])
    cell = book.active["B2"]
    assert cell.value == "=2+1\n0003" and cell.data_type == "s"
    assert len(book.active.merged_cells.ranges) == 2
    book.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_table_merge_must_not_erase_nonempty_field(reverse):
    cells = [CellModel(0, 0, text="Heading", col_span=2),
             CellModel(0, 1, text="0", value=0)]
    table = TableModel(1, (0, 0, 100, 20), 1, 2, cells[::-1] if reverse else cells, [20], [50, 50])
    with pytest.raises(ValueError, match="合并"):
        build_workbook([table])


def test_precommit_rejects_crossing_ranges_without_touching_destination(tmp_path, monkeypatch):
    source = tmp_path / "sample.pdf"
    target = tmp_path / "output.xlsx"
    target.write_bytes(b"previous file")
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 70), "Source")
        doc.save(source)

    def conflicting_sheet(*args, **kwargs):
        book = openpyxl.Workbook()
        book.active.merge_cells("D2:F5")
        book.active.merge_cells("B4:E7")
        return book

    monkeypatch.setattr(converter, "build_workbook", conflicting_sheet)
    with pytest.raises(ValueError, match="重叠"):
        converter.convert_pdf_to_excel(str(source), str(target), content_mode="layout")
    assert target.read_bytes() == b"previous file"
    assert not list(tmp_path.glob(".pdf2excel-*"))


def test_text_extension_stops_at_native_table_and_blank_cells():
    table = TableModel(1, (133, 10, 240, 60), 2, 2,
                       [CellModel(0, 0, text="Label", col_span=2),
                        CellModel(0, 1), CellModel(1, 1, text="0", value=0)],
                       [25, 25], [50, 57])
    book = _roundtrip([_text("Left", (10, 29, 80, 48)),
                       dict(kind="table", table=table, bbox=table.bbox)])
    sheet = book.active
    assert {c.value for row in sheet for c in row if c.value is not None} == {
        "PDF 第 1 页", "Left", "Label", 0}
    for first, second in combinations(sheet.merged_cells.ranges, 2):
        assert first.isdisjoint(second)
    book.close()
