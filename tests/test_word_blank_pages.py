"""Regression tests preventing blank pages after every page in PDF-to-Word exports (#76)."""
from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET
import zipfile

import pymupdf
import pytest

from app.ocr.word_export import W, convert_ocr_pdf_to_docx
from app.ocr.word_flow import _footer_runs
from app.wordconvert import word_available


@pytest.mark.parametrize("text, index, expected_fields", [
    ("- 1 -", 0, ["PAGE"]),
    ("— 2 —", 1, ["PAGE"]),
    ("（3）", 2, ["PAGE"]),
    ("[4]", 3, ["PAGE"]),
    ("共 5 页  第 2 页", 1, ["NUMPAGES", "PAGE"]),
    ("第 3 页 共 5 页", 2, ["PAGE", "NUMPAGES"]),
    ("第 4 页 / 共 5 页", 3, ["PAGE", "NUMPAGES"]),
    ("Page 2 of 5", 1, ["PAGE", "NUMPAGES"]),
])
def test_footer_runs_recognizes_common_chinese_and_decorated_page_numbers(text, index, expected_fields):
    runs = _footer_runs(text, index)
    fields = [field for field, _ in runs if field is not None]
    assert fields == expected_fields
    assert "".join(chunk for _, chunk in runs) == text


def test_auto_reflow_merges_sections_for_common_chinese_footers_and_attaches_sectpr_to_last_paragraph(tmp_path):
    # 1) Common Chinese footer "共 3 页  第 N 页" must produce a single continuous section, not 3 forced page breaks.
    pdf_same = tmp_path / "chinese_footer_3p.pdf"
    with pymupdf.open() as doc:
        for pg in range(3):
            page = doc.new_page(width=595, height=842)
            for ln in range(10):
                page.insert_text((50, 70 + ln * 24), f"Page {pg + 1} line {ln + 1}: body paragraph text.", fontsize=11)
            page.insert_text((240, 818), f"共 3 页  第 {pg + 1} 页", fontname="china-s", fontsize=9)
        doc.save(pdf_same)

    docx_same = tmp_path / "chinese_footer_3p.docx"
    convert_ocr_pdf_to_docx(str(pdf_same), str(docx_same), True, None, None,
                            preserve_layout=False, editable_ocr=True, reflow=True)
    with zipfile.ZipFile(docx_same) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    assert len(list(root.iter(f"{{{W}}}sectPr"))) == 1

    # 2) Distinct chapter headers per page DO create sections, and <w:sectPr> must attach directly to the last
    # content paragraph rather than appending a trailing empty boundary paragraph.
    pdf_distinct = tmp_path / "distinct_headers_3p.pdf"
    with pymupdf.open() as doc:
        for pg in range(3):
            page = doc.new_page(width=595, height=842)
            page.insert_text((50, 28), f"Chapter {pg + 1} Header", fontsize=9)
            for ln in range(8):
                page.insert_text((50, 70 + ln * 24), f"Chapter {pg + 1} paragraph {ln + 1}.", fontsize=11)
        doc.save(pdf_distinct)

    docx_distinct = tmp_path / "distinct_headers_3p.docx"
    convert_ocr_pdf_to_docx(str(pdf_distinct), str(docx_distinct), True, None, None,
                            preserve_layout=False, editable_ocr=True, reflow=True)
    with zipfile.ZipFile(docx_distinct) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    body = root.find(f"{{{W}}}body")
    sect_paragraphs = [node for node in body if node.tag == f"{{{W}}}p" and node.find(f"{{{W}}}pPr/{{{W}}}sectPr") is not None]
    assert len(sect_paragraphs) == 2
    for para in sect_paragraphs:
        text = "".join(t.text or "" for t in para.iter(f"{{{W}}}t")).strip()
        assert text, "Section break should attach to the section's last text paragraph instead of an empty paragraph"


def test_layout_mode_table_pages_do_not_stack_multiple_trailing_empty_paragraphs(tmp_path):
    pdf = tmp_path / "tables_3p.pdf"
    with pymupdf.open() as doc:
        for pg in range(3):
            page = doc.new_page(width=595, height=842)
            page.insert_text((40, 28), f"Table {pg + 1}", fontsize=9)
            top, rows, rh = 44, 26, 29.0
            for r in range(rows + 1):
                page.draw_line((36, top + r * rh), (559, top + r * rh), width=0.5)
            for x in (36, 150, 559):
                page.draw_line((x, top), (x, top + rows * rh), width=0.5)
            for r in range(rows):
                page.insert_text((44, top + r * rh + 19), f"A{pg + 1}-{r + 1:02d}", fontsize=10)
                page.insert_text((158, top + r * rh + 19), f"Row {r + 1} description", fontsize=10)
        doc.save(pdf)

    docx = tmp_path / "tables_3p_layout.docx"
    convert_ocr_pdf_to_docx(str(pdf), str(docx), True, None, None,
                            preserve_layout=True, editable_ocr=False, reflow=False)
    with zipfile.ZipFile(docx) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    body = root.find(f"{{{W}}}body")
    # After any table, there must be at most ONE trailing empty paragraph before the next section starts.
    children = list(body)
    for idx, child in enumerate(children):
        if child.tag == f"{{{W}}}tbl":
            next_one = children[idx + 1]
            assert next_one.tag == f"{{{W}}}p"
            if idx + 2 < len(children) and children[idx + 2].tag == f"{{{W}}}p":
                # The next paragraph is the start of the NEXT page (next_one already hosted sectPr).
                assert next_one.find(f"{{{W}}}pPr/{{{W}}}sectPr") is not None


@pytest.mark.skipif(not word_available(), reason="Requires Microsoft Word for real pagination verification")
def test_word_pagination_does_not_create_blank_pages_for_full_page_tables(tmp_path):
    import win32com.client

    pdf = tmp_path / "full_tables_3p.pdf"
    with pymupdf.open() as doc:
        for pg in range(3):
            page = doc.new_page(width=595, height=842)
            page.insert_text((40, 28), f"Schedule {pg + 1}", fontsize=9)
            top, rows, rh = 42, 27, 765 / 27
            for r in range(rows + 1):
                page.draw_line((36, top + r * rh), (559, top + r * rh), width=0.5)
            for x in (36, 150, 559):
                page.draw_line((x, top), (x, top + rows * rh), width=0.5)
            for r in range(rows):
                page.insert_text((44, top + r * rh + rh * 0.7), f"P{pg + 1}-{r + 1:02d}", fontsize=10)
                page.insert_text((158, top + r * rh + rh * 0.7), f"Entry {r + 1}", fontsize=10)
        doc.save(pdf)

    word = win32com.client.DispatchEx("Word.Application")
    word.Visible = False
    word.DisplayAlerts = 0
    try:
        for mode, kw in [
            ("auto", dict(preserve_layout=False, editable_ocr=True, reflow=True)),
            ("layout", dict(preserve_layout=True, editable_ocr=False, reflow=False)),
        ]:
            out_docx = tmp_path / f"full_tables_{mode}.docx"
            out_pdf = tmp_path / f"full_tables_{mode}.pdf"
            convert_ocr_pdf_to_docx(str(pdf), str(out_docx), True, None, None, **kw)
            wdoc = word.Documents.Open(str(out_docx), ReadOnly=True, ConfirmConversions=False)
            try:
                wdoc.ExportAsFixedFormat(str(out_pdf), 17)
            finally:
                wdoc.Close(False)
            with pymupdf.open(out_pdf) as rendered:
                assert rendered.page_count == 3, f"{mode} exported {rendered.page_count} pages instead of 3"
    finally:
        word.Quit(False)


def test_can_host_section_rejects_explicit_page_break_paragraph():
    from app.ocr.word_export import W, _can_host_section, attach_section, element, paragraph

    body = ET.Element(f"{{{W}}}body")
    p = paragraph(body, "正文末尾")
    element(element(p, "r"), "br", type="page")
    assert not _can_host_section(p)

    attach_section(body, 595, 842, break_type="nextPage")
    # Must not attach sectPr directly onto the paragraph that already has a page break.
    assert len(body) == 2
    assert p.find(f"{{{W}}}pPr/{{{W}}}sectPr") is None
    assert body[-1].find(f"{{{W}}}pPr/{{{W}}}sectPr") is not None


def test_reflow_table_gentle_row_scale_keeps_all_text_and_uses_at_least_rule():
    from app.ocr.word_export import W, write_table
    from app.pdf2excel.models import CellModel, CellStyle, TableModel

    rows = 20
    cells = [
        CellModel(row=r, col=c, text=f"行{r + 1}-列{c + 1}", style=CellStyle())
        for r in range(rows)
        for c in range(2)
    ]
    # Total row height = 20 * 21 = 420pt, slightly over available_height=400pt (within 1.08x).
    table = TableModel(
        page_no=0,
        bbox=(36, 36, 559, 456),
        cells=cells,
        col_widths=[260.0, 260.0],
        row_heights=[21.0] * rows,
        row_count=rows,
        col_count=2,
    )
    body = ET.Element(f"{{{W}}}body")
    node = write_table(body, table, available=520.0, available_height=400.0, reflow=True)
    tr_heights = node.findall(f"{{{W}}}tr/{{{W}}}trPr/{{{W}}}trHeight")
    assert len(tr_heights) == rows
    # Row heights are compressed slightly below 21pt (~420 dxa), and hRule='atLeast' prevents text clipping.
    assert all(int(el.get(f"{{{W}}}val")) < 410 for el in tr_heights)
    assert all(el.get(f"{{{W}}}hRule") == "atLeast" for el in tr_heights)
    extracted = ["".join(t.text or "" for t in tc.iter(f"{{{W}}}t")) for tc in node.findall(f"{{{W}}}tr/{{{W}}}tc")]
    assert len(extracted) == rows * 2
    assert extracted[0] == "行1-列1" and extracted[-1] == f"行{rows}-列2"
