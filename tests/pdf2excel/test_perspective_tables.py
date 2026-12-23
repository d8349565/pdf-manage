"""Regression tests for perspective/skew rectification and grid extraction in pdf2excel."""
from __future__ import annotations

import math
from pathlib import Path

import openpyxl
import pymupdf
import pytest
from PIL import Image, ImageDraw

from app.pdf2excel.converter import convert_pdf_to_excel
from app.pdf2excel.perspective import (
    apply_homography,
    cells_from_raster_lines,
    find_perspective_coeffs,
    transform_spans,
)


def _draw_merged_table(w: int = 1000, h: int = 640, *, double_border: bool = False):
    """Draw a 5x4 ruled table with merged header (row 0, colspan 4) and merged left block (rows 3-4, col 0)."""
    img = Image.new("L", (w, h), 246)
    draw = ImageDraw.Draw(img)
    xs = [120, 320, 520, 700, 880]
    ys = [100, 190, 290, 390, 490, 580]
    if double_border:
        draw.rectangle([xs[0] - 10, ys[0] - 10, xs[-1] + 10, ys[-1] + 10], outline=20, width=3)
    draw.rectangle([xs[0], ys[0], xs[-1], ys[-1]], outline=20, width=3)
    for y in ys[1:-1]:
        if y == ys[4]:
            draw.line([(xs[1], y), (xs[-1], y)], fill=25, width=2)
        else:
            draw.line([(xs[0], y), (xs[-1], y)], fill=25, width=2)
    for x in xs[1:-1]:
        draw.line([(x, ys[1]), (x, ys[-1])], fill=25, width=2)
    return img, xs, ys


def _sample_ocr_items():
    return [
        (360, 155, "Header"),
        (160, 245, "Item"),
        (360, 245, "Qty"),
        (560, 245, "Unit"),
        (740, 245, "Total"),
        (160, 345, "Bolt"),
        (360, 345, "10"),
        (560, 345, "2.50"),
        (740, 345, "25.00"),
        (160, 485, "Group"),
        (360, 445, "5"),
        (560, 445, "4.00"),
        (740, 445, "20.00"),
        (360, 540, "3"),
        (560, 540, "6.00"),
        (740, 540, "18.00"),
    ]


def _save_image_pdf(img: Image.Image, path: Path, ocr_items=None):
    png_path = path.with_suffix(".tmp.png")
    img.save(png_path)
    w, h = img.size
    with pymupdf.open() as doc:
        page = doc.new_page(width=w * 0.5, height=h * 0.5)
        page.insert_image(page.rect, filename=str(png_path))
        if ocr_items:
            for x_px, y_px, text in ocr_items:
                page.insert_text((x_px * 0.5, y_px * 0.5), text, fontsize=11, render_mode=3)
        doc.save(path)
    png_path.unlink(missing_ok=True)


def test_homography_roundtrip_and_span_transform():
    src = [(100.0, 80.0), (500.0, 95.0), (530.0, 410.0), (70.0, 390.0)]
    dst = [(90.0, 85.0), (510.0, 85.0), (510.0, 400.0), (90.0, 400.0)]
    fwd = find_perspective_coeffs(src, dst)
    inv = find_perspective_coeffs(dst, src)
    assert fwd is not None and inv is not None
    for s, d in zip(src, dst):
        mx, my = apply_homography(fwd, *s)
        assert mx == pytest.approx(d[0], abs=1e-4)
        assert my == pytest.approx(d[1], abs=1e-4)
        rx, ry = apply_homography(inv, mx, my)
        assert rx == pytest.approx(s[0], abs=1e-4)
        assert ry == pytest.approx(s[1], abs=1e-4)

    spans = [{"text": "A", "bbox": (100.0, 80.0, 110.0, 90.0), "chars": [{"c": "A", "bbox": (100.0, 80.0, 110.0, 90.0)}]}]
    mapped = transform_spans(spans, fwd)
    assert mapped[0]["bbox"][0] == pytest.approx(90.0, abs=1.5)
    assert mapped[0]["chars"][0]["c"] == "A"


def test_cells_from_raster_lines_preserves_merges_without_text():
    # 3x3 grid with row 0 merged across all 3 cols
    lines = [
        ((0.0, 0.0), (300.0, 0.0)),
        ((0.0, 100.0), (300.0, 100.0)),
        ((0.0, 200.0), (300.0, 200.0)),
        ((0.0, 300.0), (300.0, 300.0)),
        ((0.0, 0.0), (0.0, 300.0)),
        ((100.0, 100.0), (100.0, 300.0)),
        ((200.0, 100.0), (200.0, 300.0)),
        ((300.0, 0.0), (300.0, 300.0)),
    ]
    spec = cells_from_raster_lines(lines)
    assert spec is not None
    assert (spec.row_count, spec.col_count) == (3, 3)
    assert (0.0, 0.0, 300.0, 100.0) in spec.cells
    assert len(spec.cells) == 7  # 1 merged header + 6 body cells


@pytest.mark.parametrize("content_mode", ["tables", "editable", "layout"])
def test_rotated_scanned_table_with_ocr_and_merges(tmp_path, content_mode):
    base, _, _ = _draw_merged_table()
    angle = 4.5
    rotated = base.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=246)
    cx, cy = base.width / 2.0, base.height / 2.0
    rad = math.radians(-angle)
    ocr = [
        (
            cx + (x - cx) * math.cos(rad) - (y - cy) * math.sin(rad),
            cy + (x - cx) * math.sin(rad) + (y - cy) * math.cos(rad),
            text,
        )
        for x, y, text in _sample_ocr_items()
    ]
    src = tmp_path / "rotated.pdf"
    out = tmp_path / f"rotated_{content_mode}.xlsx"
    _save_image_pdf(rotated, src, ocr_items=ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode=content_mode)
    assert len(result.tables) == 1
    table = result.tables[0]
    assert table.detection_strategy == "rectified_raster_grid"
    assert (table.row_count, table.col_count) == (5, 4)
    merges = {(c.row, c.col, c.row_span, c.col_span) for c in table.cells if c.row_span > 1 or c.col_span > 1}
    assert (0, 0, 1, 4) in merges
    assert (3, 0, 2, 1) in merges
    cell_texts = {(c.row, c.col): c.text for c in table.cells}
    assert cell_texts[(0, 0)] == "Header"
    assert cell_texts[(2, 0)] == "Bolt"
    assert cell_texts[(2, 3)] == "25.00"
    assert cell_texts[(3, 0)] == "Group"
    assert cell_texts[(4, 3)] == "18.00"


@pytest.mark.parametrize("content_mode", ["tables", "editable", "layout"])
def test_strong_trapezoid_perspective_table_with_ocr_and_merges(tmp_path, content_mode):
    base, _, _ = _draw_merged_table(double_border=True)
    src_rect = [(120.0, 100.0), (880.0, 100.0), (880.0, 580.0), (120.0, 580.0)]
    dst_trap = [(210.0, 95.0), (790.0, 120.0), (910.0, 585.0), (90.0, 555.0)]
    pil_coeffs = find_perspective_coeffs(dst_trap, src_rect)
    fwd_coeffs = find_perspective_coeffs(src_rect, dst_trap)
    assert pil_coeffs is not None and fwd_coeffs is not None

    warped = base.transform(base.size, Image.Transform.PERSPECTIVE, pil_coeffs, Image.Resampling.BICUBIC, fillcolor=200)
    ocr = [(*apply_homography(fwd_coeffs, x, y), txt) for x, y, txt in _sample_ocr_items()]
    src = tmp_path / "trapezoid.pdf"
    out = tmp_path / f"trapezoid_{content_mode}.xlsx"
    _save_image_pdf(warped, src, ocr_items=ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode=content_mode)
    assert len(result.tables) == 1
    table = result.tables[0]
    assert table.detection_strategy == "rectified_raster_grid"
    assert (table.row_count, table.col_count) == (5, 4)
    cell_texts = {(c.row, c.col): c.text for c in table.cells}
    assert cell_texts[(0, 0)] == "Header"
    assert cell_texts[(2, 3)] == "25.00"
    assert cell_texts[(3, 0)] == "Group"

    wb = openpyxl.load_workbook(out)
    try:
        ws = wb.active
        merges = {str(r) for r in ws.merged_cells.ranges}
        assert "A1:D1" in merges
        assert "A4:A5" in merges
    finally:
        wb.close()


@pytest.mark.parametrize("content_mode", ["tables", "editable", "layout"])
def test_perspective_table_without_ocr_exports_structure_with_hint(tmp_path, content_mode):
    base, _, _ = _draw_merged_table(double_border=True)
    src_rect = [(120.0, 100.0), (880.0, 100.0), (880.0, 580.0), (120.0, 580.0)]
    dst_trap = [(175.0, 96.0), (825.0, 114.0), (895.0, 580.0), (105.0, 560.0)]
    pil_coeffs = find_perspective_coeffs(dst_trap, src_rect)
    assert pil_coeffs is not None
    warped = base.transform(base.size, Image.Transform.PERSPECTIVE, pil_coeffs, Image.Resampling.BICUBIC, fillcolor=210)
    src = tmp_path / "no_ocr_photo.pdf"
    out = tmp_path / f"no_ocr_{content_mode}.xlsx"
    _save_image_pdf(warped, src)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode=content_mode)
    assert out.is_file()
    assert len(result.tables) == 1
    assert (result.tables[0].row_count, result.tables[0].col_count) == (5, 4)
    assert any("OCR" in w and "表格结构" in w for w in result.warnings)


def test_straight_scan_keeps_raster_grid_without_overwarping(tmp_path):
    base, _, _ = _draw_merged_table()
    src = tmp_path / "straight.pdf"
    out = tmp_path / "straight.xlsx"
    _save_image_pdf(base, src, ocr_items=_sample_ocr_items())

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    assert result.tables[0].detection_strategy == "raster_grid"
    assert (result.tables[0].row_count, result.tables[0].col_count) == (5, 4)


def test_non_table_photo_and_blank_page_do_not_hallucinate_tables(tmp_path):
    photo = Image.new("L", (800, 600), 185)
    draw = ImageDraw.Draw(photo)
    for i in range(0, 800, 20):
        draw.line([(i, 0), (i + 80, 600)], fill=140, width=2)
    draw.ellipse([200, 150, 600, 450], outline=50, width=5)

    src_photo = tmp_path / "nontable.pdf"
    _save_image_pdf(photo, src_photo)

    res_t, _ = convert_pdf_to_excel(str(src_photo), str(tmp_path / "nt_t.xlsx"), content_mode="tables")
    assert len(res_t.tables) == 0 and res_t.pages_skipped == 1
    assert any("OCR" in w for w in res_t.warnings)

    with pytest.raises(ValueError, match="OCR"):
        convert_pdf_to_excel(str(src_photo), str(tmp_path / "nt_e.xlsx"), content_mode="editable")

    res_l, _ = convert_pdf_to_excel(str(src_photo), str(tmp_path / "nt_l.xlsx"), content_mode="layout")
    assert len(res_l.tables) == 0 and res_l.images_exported == 1

    src_blank = tmp_path / "blank.pdf"
    _save_image_pdf(Image.new("L", (600, 400), 255), src_blank)
    res_b, _ = convert_pdf_to_excel(str(src_blank), str(tmp_path / "blank.xlsx"), content_mode="tables")
    assert len(res_b.tables) == 0
