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


def _rotate_image_and_ocr(img: Image.Image, angle_deg: float, ocr_items, *, fillcolor: int = 240):
    """Rotate image by angle_deg (PIL CCW) and map OCR anchor points accordingly."""
    w, h = img.size
    cx, cy = w / 2.0, h / 2.0
    rotated = img.rotate(angle_deg, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=fillcolor)
    rad = math.radians(-angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    mapped = []
    for x, y, text in ocr_items:
        dx, dy = x - cx, y - cy
        rx = cx + dx * ca - dy * sa
        ry = cy + dx * sa + dy * ca
        mapped.append((rx, ry, text))
    return rotated, mapped


def _save_image_pdf_cjk(img: Image.Image, path: Path, ocr_items=None):
    png_path = path.with_suffix(".tmp.png")
    img.save(png_path)
    w, h = img.size
    with pymupdf.open() as doc:
        page = doc.new_page(width=w * 0.5, height=h * 0.5)
        page.insert_image(page.rect, filename=str(png_path))
        if ocr_items:
            for x_px, y_px, text in ocr_items:
                page.insert_text(
                    (x_px * 0.5, y_px * 0.5),
                    text,
                    fontsize=10,
                    fontname="china-ss",
                    render_mode=3,
                )
        doc.save(path)
    png_path.unlink(missing_ok=True)


def test_uneven_shadow_skewed_table_does_not_create_false_grid_splits(tmp_path):
    """Audit #1: Strong uneven lighting/shadow on a skewed table must keep exact 5x4 structure."""
    base, _, _ = _draw_merged_table()
    rot, mapped_ocr = _rotate_image_and_ocr(base, 5.0, _sample_ocr_items())
    w, h = rot.size
    # Overlay strong diagonal shadow gradient + dark corner blotch
    px = rot.load()
    for y in range(h):
        for x in range(w):
            shade = 0.45 + 0.55 * (x / max(1, w - 1)) * (0.6 + 0.4 * (y / max(1, h - 1)))
            d2 = (x - w * 0.35) ** 2 + (y - h * 0.55) ** 2
            shade *= 1.0 - 0.38 * math.exp(-d2 / (2.0 * (w * 0.22) ** 2))
            px[x, y] = max(0, min(255, int(px[x, y] * shade)))

    src = tmp_path / "shadow_rot5.pdf"
    out = tmp_path / "shadow_rot5.xlsx"
    _save_image_pdf(rot, src, ocr_items=mapped_ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    t = result.tables[0]
    assert (t.row_count, t.col_count) == (5, 4)
    cell_map = {(c.row, c.col): c.text.strip() for c in t.cells if c.text.strip()}
    assert cell_map.get((0, 0)) == "Header"
    assert cell_map.get((2, 0)) == "Bolt"
    assert cell_map.get((4, 3)) == "18.00"


@pytest.mark.parametrize("angle_deg", [15.0, -12.0])
def test_steep_skew_chinese_multiline_ocr_lands_in_exact_cells(tmp_path, angle_deg):
    """Audit #2 & #3: Steep +15/-12 deg skewed Chinese tables preserve header and exact cell mapping."""
    img = Image.new("L", (1400, 960), 248)
    draw = ImageDraw.Draw(img)
    xs = [180, 420, 740, 1000, 1220]
    ys = [150, 250, 360, 480, 600, 720, 820]
    draw.rectangle([xs[0], ys[0], xs[-1], ys[-1]], outline=20, width=3)
    for y in ys[1:-1]:
        draw.line([(xs[0], y), (xs[-1], y)], fill=25, width=2)
    for x in xs[1:-1]:
        draw.line([(x, ys[1]), (x, ys[-1])], fill=25, width=2)

    # Multi-line Chinese entries in distinct rows/cols
    ocr_items = [
        (560, 205, "年度设备巡检记录表"),
        (240, 310, "检查项目"),
        (500, 310, "检查标准"),
        (820, 310, "结果"),
        (1060, 310, "备注"),
        (230, 415, "第1项电机"),
        (230, 445, "温度巡检"),
        (480, 425, "小于65度"),
        (820, 425, "正常"),
        (1060, 425, "无异常"),
        (230, 540, "第2项油压"),
        (480, 540, "压力稳定"),
        (820, 540, "合格"),
        (1060, 540, "已复核"),
        (230, 660, "第3项冷却"),
        (480, 660, "液位达标"),
        (820, 660, "正常"),
        (1060, 660, "待保养"),
        (230, 775, "总结备注"),
        (480, 775, "全部通过"),
    ]
    rot, mapped_ocr = _rotate_image_and_ocr(img, angle_deg, ocr_items, fillcolor=248)
    src = tmp_path / f"cn_skew_{int(angle_deg)}.pdf"
    out = tmp_path / f"cn_skew_{int(angle_deg)}.xlsx"
    _save_image_pdf_cjk(rot, src, ocr_items=mapped_ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    t = result.tables[0]
    assert (t.row_count, t.col_count) == (6, 4)

    cell_map = {(c.row, c.col): c.text for c in t.cells}
    assert "年度设备巡检记录表" in cell_map.get((0, 0), "")
    assert "检查项目" in cell_map.get((1, 0), "")
    assert "第1项" not in cell_map.get((1, 0), "")
    assert "第1项电机" in cell_map.get((2, 0), "")
    assert "温度巡检" in cell_map.get((2, 0), "")
    assert "第2项油压" in cell_map.get((3, 0), "")
    assert "第3项冷却" in cell_map.get((4, 0), "")
    assert "总结备注" in cell_map.get((5, 0), "")
    assert "第3项" not in cell_map.get((5, 0), "")


def test_skewed_table_with_external_title_above_preserves_both(tmp_path):
    """Audit #2: An independent title outside a -6 deg table must not cause 0-table failure."""
    img = Image.new("L", (1200, 820), 248)
    draw = ImageDraw.Draw(img)
    xs = [150, 380, 620, 850, 1050]
    ys = [210, 310, 420, 530, 640, 740]
    draw.rectangle([xs[0], ys[0], xs[-1], ys[-1]], outline=20, width=3)
    for y in ys[1:-1]:
        draw.line([(xs[0], y), (xs[-1], y)], fill=25, width=2)
    for x in xs[1:-1]:
        draw.line([(x, ys[0]), (x, ys[-1])], fill=25, width=2)
    # Thick dark visual title bar above the table to simulate raster title strokes
    draw.rectangle([380, 95, 820, 118], fill=35)

    ocr_items = [
        (460, 115, "外部独立文档标题"),
        (210, 265, "编号"),
        (440, 265, "名称"),
        (680, 265, "数量"),
        (900, 265, "金额"),
        (210, 370, "001"),
        (440, 370, "零件甲"),
        (680, 370, "12"),
        (900, 370, "360"),
        (210, 480, "002"),
        (440, 480, "零件乙"),
        (680, 480, "8"),
        (900, 480, "240"),
    ]
    rot, mapped_ocr = _rotate_image_and_ocr(img, -6.0, ocr_items, fillcolor=248)
    src = tmp_path / "ext_title_m6.pdf"
    out = tmp_path / "ext_title_m6.xlsx"
    _save_image_pdf_cjk(rot, src, ocr_items=mapped_ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    assert (result.tables[0].row_count, result.tables[0].col_count) == (5, 4)

    wb = openpyxl.load_workbook(out)
    ws = wb.active
    all_text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value is not None)
    wb.close()
    assert "外部独立文档标题" in all_text
    assert "零件甲" in all_text and "零件乙" in all_text


def test_skewed_three_line_table_auto_deskews_and_extracts(tmp_path):
    """Audit #4: A skewed three-line table (no left/right borders) is deskewed and extracted."""
    img = Image.new("L", (1100, 760), 250)
    draw = ImageDraw.Draw(img)
    # Only horizontal rules (top, header, bottom) — no vertical borders
    for y, width in ((160, 4), (240, 2), (600, 4)):
        draw.line([(120, y), (980, y)], fill=25, width=width)
    ocr_items = [
        (160, 205, "科目"), (420, 205, "一季度"), (640, 205, "二季度"), (840, 205, "合计"),
        (160, 300, "主营收入"), (420, 300, "1200"), (640, 300, "1350"), (840, 300, "2550"),
        (160, 380, "主营成本"), (420, 380, "780"), (640, 380, "820"), (840, 380, "1600"),
        (160, 460, "销售费用"), (420, 460, "110"), (640, 460, "125"), (840, 460, "235"),
        (160, 540, "净利润"), (420, 540, "310"), (640, 540, "405"), (840, 540, "715"),
    ]
    rot, mapped_ocr = _rotate_image_and_ocr(img, -5.0, ocr_items, fillcolor=250)
    src = tmp_path / "three_line_rot.pdf"
    out = tmp_path / "three_line_rot.xlsx"
    _save_image_pdf_cjk(rot, src, ocr_items=mapped_ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    assert result.tables[0].col_count == 4
    assert result.tables[0].row_count >= 5
    assert any("倾斜三线表" in w for w in result.warnings)


@pytest.mark.parametrize("angle_deg", [-20.0, 25.0])
def test_extreme_skew_emits_clear_user_warning(tmp_path, angle_deg):
    """Audit #4: Tables tilted beyond +-18 deg emit an explicit guidance warning."""
    base, _, _ = _draw_merged_table(w=1200, h=800)
    rot, mapped_ocr = _rotate_image_and_ocr(base, angle_deg, _sample_ocr_items(), fillcolor=246)
    src = tmp_path / f"extreme_{int(angle_deg)}.pdf"
    out = tmp_path / f"extreme_{int(angle_deg)}.xlsx"
    _save_image_pdf(rot, src, ocr_items=mapped_ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert any("±18°" in w or "扫描纠偏" in w for w in result.warnings)


def test_no_ocr_layout_mode_includes_visible_ocr_hint_in_workbook(tmp_path):
    """Audit #4: No-OCR scanned table in layout mode writes a visible OCR hint in the sheet."""
    base, _, _ = _draw_merged_table()
    rot = base.rotate(5.0, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=240)
    src = tmp_path / "no_ocr_layout_hint.pdf"
    out = tmp_path / "no_ocr_layout_hint.xlsx"
    _save_image_pdf(rot, src)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="layout")
    assert len(result.tables) == 1
    wb = openpyxl.load_workbook(out)
    ws = wb.active
    first_texts = [str(c.value) for row in ws.iter_rows(max_row=3) for c in row if c.value not in (None, "")]
    wb.close()
    assert any("提示：" in t and "OCR" in t for t in first_texts)


def test_border_adjacent_continuous_ocr_span_does_not_bleed_into_neighbor_column(tmp_path):
    """A continuous OCR phrase overhanging a vertical border stays in its majority column."""
    img = Image.new("L", (1100, 640), 248)
    draw = ImageDraw.Draw(img)
    xs = [120, 200, 620, 820, 980]
    ys = [100, 190, 290, 390, 490, 580]
    draw.rectangle([xs[0], ys[0], xs[-1], ys[-1]], outline=20, width=3)
    for y in ys[1:-1]:
        draw.line([(xs[0], y), (xs[-1], y)], fill=25, width=2)
    for x in xs[1:-1]:
        draw.line([(x, ys[1]), (x, ys[-1])], fill=25, width=2)

    # Col 1 text starts slightly left of xs[1]=200 (at x=182, overhanging by ~18px into col 0)
    ocr_items = [
        (460, 150, "巡检项目汇总表"),
        (140, 245, "序号"), (360, 245, "检查项目"), (680, 245, "结果"), (860, 245, "备注"),
        (150, 345, "1"), (182, 345, "第1项检查内容是否正常"), (680, 345, "合格"), (860, 345, "无"),
        (150, 445, "2"), (182, 445, "第2项压力读数是否稳定"), (680, 445, "合格"), (860, 445, "无"),
    ]
    rot, mapped_ocr = _rotate_image_and_ocr(img, 7.0, ocr_items, fillcolor=248)
    src = tmp_path / "border_bleed_p7.pdf"
    out = tmp_path / "border_bleed_p7.xlsx"
    _save_image_pdf_cjk(rot, src, ocr_items=mapped_ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    t = result.tables[0]
    assert (t.row_count, t.col_count) == (5, 4)
    cell_map = {(c.row, c.col): c.text.strip() for c in t.cells}
    assert cell_map.get((2, 0)) == "1"
    assert cell_map.get((2, 1)) == "第1项检查内容是否正常"
    assert cell_map.get((3, 0)) == "2"
    assert cell_map.get((3, 1)) == "第2项压力读数是否稳定"


def test_trapezoid_table_on_gray_background_trims_false_paper_edge_top_row(tmp_path):
    """Warped trapezoid table on a gray background must not turn the paper edge into a blank top row."""
    base, xs, ys = _draw_merged_table(w=1100, h=760)
    src_pts = [(0, 0), (1100, 0), (1100, 760), (0, 760)]
    dst_pts = [(110, 45), (1010, 95), (1060, 720), (45, 690)]
    pil_coeffs = find_perspective_coeffs(dst_pts, src_pts)
    fwd = find_perspective_coeffs(src_pts, dst_pts)
    assert pil_coeffs is not None and fwd is not None
    warped = base.transform(base.size, Image.Transform.PERSPECTIVE, pil_coeffs, Image.Resampling.BICUBIC, fillcolor=190)
    mapped_ocr = [(*apply_homography(fwd, x, y), txt) for x, y, txt in _sample_ocr_items()]

    src = tmp_path / "trap_paper_edge.pdf"
    out = tmp_path / "trap_paper_edge.xlsx"
    _save_image_pdf(warped, src, ocr_items=mapped_ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    t = result.tables[0]
    assert (t.row_count, t.col_count) == (5, 4)
    r0_texts = [c.text.strip() for c in t.cells if c.row == 0 and c.text.strip()]
    assert r0_texts == ["Header"]


@pytest.mark.parametrize("angle_deg", [13.0, -14.0])
def test_steep_skewed_table_with_external_title_preserves_full_grid_and_title(tmp_path, angle_deg):
    """Steep +13/-14 deg tables with an external title keep all rows/cols and do not fail layout verification."""
    img = Image.new("L", (1300, 920), 248)
    draw = ImageDraw.Draw(img)
    xs = [130, 340, 620, 880, 1140]
    ys = [180, 290, 410, 530, 650, 770, 880]
    draw.rectangle([xs[0], ys[0], xs[-1], ys[-1]], outline=20, width=3)
    for y in ys[1:-1]:
        draw.line([(xs[0], y), (xs[-1], y)], fill=25, width=2)
    for x in xs[1:-1]:
        draw.line([(x, ys[0]), (x, ys[-1])], fill=25, width=2)

    ocr_items = [
        (480, 105, "外部大角度独立标题"),
        (200, 240, "编号"), (440, 240, "项目"), (710, 240, "数量"), (970, 240, "备注"),
        (200, 355, "A1"), (440, 355, "电机检查"), (710, 355, "10"), (970, 355, "正常"),
        (200, 475, "A2"), (440, 475, "油压检查"), (710, 475, "8"), (970, 475, "正常"),
        (200, 595, "A3"), (440, 595, "温度检查"), (710, 595, "6"), (970, 595, "正常"),
        (200, 715, "A4"), (440, 715, "液位检查"), (710, 715, "4"), (970, 715, "正常"),
        (200, 830, "A5"), (440, 830, "总计复核"), (710, 830, "28"), (970, 830, "通过"),
    ]
    rot, mapped_ocr = _rotate_image_and_ocr(img, angle_deg, ocr_items, fillcolor=248)
    src = tmp_path / f"steep_titleout_{int(angle_deg)}.pdf"
    out = tmp_path / f"steep_titleout_{int(angle_deg)}.xlsx"
    _save_image_pdf_cjk(rot, src, ocr_items=mapped_ocr)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    assert (result.tables[0].row_count, result.tables[0].col_count) == (6, 4)

    wb = openpyxl.load_workbook(out)
    ws = wb.active
    all_text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value is not None)
    wb.close()
    assert "外部大角度独立标题" in all_text
    assert "电机检查" in all_text and "总计复核" in all_text


@pytest.mark.parametrize("angle_deg", [9.0, -7.0])
def test_tight_single_char_status_column_stays_separate_from_description(tmp_path, angle_deg):
    """A single-letter status column separated by a vertical border must not be absorbed
    into the neighbouring description column, even when the OCR layer stores both in one
    rotated text span."""
    img = Image.new("L", (1300, 950), 250)
    draw = ImageDraw.Draw(img)
    xs = [110, 190, 660, 720, 900, 1200]
    ys = [110 + 80 * i for i in range(10)]
    draw.rectangle([xs[0], ys[0], xs[-1], ys[-1]], outline=10, width=3)
    for y in ys[1:-1]:
        draw.line([(xs[0], y), (xs[-1], y)], fill=15, width=2)
    for x in xs[1:-1]:
        draw.line([(x, ys[0]), (x, ys[-1])], fill=15, width=2)

    def width_px(text, size):
        return sum(size if ord(ch) > 255 else size * 0.5 for ch in text)

    # (cx, cy, text, size) in the unrotated image; text is rotated with the page.
    items = []
    def centre(x, y, text, size):
        items.append((x, y, text, size))

    for c, h in enumerate(["序号", "检查内容", "状态", "责任人", "备注"]):
        centre((xs[c] + xs[c + 1]) / 2, (ys[0] + ys[1]) / 2, h, 28)
    descs = ["消防通道畅通无阻", "应急照明灯正常", "灭火器压力在绿区", "安全出口标志完好",
             "配电箱无杂物堆放", "疏散指示灯正常", "防火门闭门器正常", "烟感报警器正常"]
    codes = "YNYABYYN"
    for r, (desc, code) in enumerate(zip(descs, codes)):
        y = (ys[r + 1] + ys[r + 2]) / 2
        centre((xs[0] + xs[1]) / 2, y, str(r + 1), 26)
        centre(xs[2] - 5 - width_px(desc, 26) / 2, y, desc, 26)   # ends just left of the border
        centre(xs[2] + 5 + width_px(code, 26) / 2, y, code, 26)   # starts just right of the border
        centre((xs[3] + xs[4]) / 2, y, ["张三", "李四", "王五"][r % 3], 26)
        centre((xs[4] + xs[5]) / 2, y, "无" if r % 3 else "已整改", 26)

    rot = img.rotate(angle_deg, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=250)
    png = tmp_path / "tight_code.png"
    rot.save(png)
    src = tmp_path / f"tight_code_{int(angle_deg)}.pdf"
    out = tmp_path / f"tight_code_{int(angle_deg)}.xlsx"
    w, h = rot.size
    cx0, cy0 = w / 2.0, h / 2.0
    rad = math.radians(-angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    with pymupdf.open() as doc:
        page = doc.new_page(width=w * 0.5, height=h * 0.5)
        page.insert_image(page.rect, filename=str(png))
        for x, y, text, size in items:
            dx, dy = x - cx0, y - cy0
            rx, ry = cx0 + dx * ca - dy * sa, cy0 + dx * sa + dy * ca
            tw = width_px(text, size)
            page.insert_text(((rx - tw / 2) * 0.5, (ry + size * 0.35) * 0.5), text,
                             fontsize=size * 0.5, fontname="china-s", render_mode=3,
                             morph=(pymupdf.Point(rx * 0.5, ry * 0.5), pymupdf.Matrix(angle_deg)))
        doc.save(src)
    png.unlink(missing_ok=True)

    # Precondition: the OCR layer really stores description + status letter as one span.
    with pymupdf.open(src) as doc:
        raw = doc[0].get_text("rawdict")
    span_texts = ["".join(ch["c"] for ch in s["chars"]) for b in raw["blocks"]
                  for ln in b.get("lines", []) for s in ln["spans"]]
    assert any(descs[0] + codes[0] in txt for txt in span_texts)

    result, _ = convert_pdf_to_excel(str(src), str(out), content_mode="editable")
    assert len(result.tables) == 1
    assert result.tables[0].col_count == 5
    wb = openpyxl.load_workbook(out)
    ws = wb.active
    rows = [[str(c.value) if c.value is not None else "" for c in row] for row in ws.iter_rows()]
    wb.close()
    found = 0
    for row in rows:
        for desc, code in zip(descs, codes):
            if desc in row:
                found += 1
                assert row[row.index(desc) + 1] == code, (desc, row)
            assert desc + code not in row
    assert found == len(descs)
