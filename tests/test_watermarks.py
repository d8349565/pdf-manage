"""Watermark geometry and selective editing; generated documents only."""
import base64
import io

import pymupdf as p
import pytest
from PIL import Image

from app.pdfedits import apply_edits
from app.pdfmarks import WATERMARK_DATA, is_watermark, list_watermarks, watermark_base, watermark_id, watermark_layout
from app.workspace import PageEdit


def image_data():
    stream = io.BytesIO()
    Image.new("RGBA", (120, 60), (40, 120, 90, 180)).save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode("ascii")


def edit(identifier="zhixu-watermark-first", *, kind="watermark", image="", **options):
    settings = dict(size=50, angle=30, opacity=.15, position="center-center", tile=False, image=image)
    settings.update(options)
    return PageEdit(kind, text="仅供参考", color=(.4, .4, .4), annotation_id=identifier,
                    details=tuple(settings.items()))


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("angle", [0, 30, 90, -45])
@pytest.mark.parametrize("image", [False, True])
def test_saved_bounds_match_preview_after_stamp_update(rotation, angle, image):
    operation = edit(image=image_data() if image else "", rotation=rotation, angle=angle)
    options = dict(operation.details)
    with p.open() as doc:
        page = doc.new_page(width=420, height=600)
        page.set_rotation(rotation)
        _, bw, bh = watermark_base(operation.text, operation.color, options["image"])
        width, height, locations = watermark_layout(page.rect.width, page.rect.height, bw, bh, options)
        apply_edits(page, (operation,))
        data = doc.tobytes(garbage=4, deflate=True)
    with p.open(stream=data, filetype="pdf") as doc:
        page = doc[0]
        marks = [a for a in page.annots() if is_watermark(page, a)]
        assert len(marks) == len(locations)
        for annot, (x, y) in zip(marks, locations):
            visible = annot.rect * page.rotation_matrix
            assert tuple(visible) == pytest.approx((x, y, x + width, y + height), abs=.01)


@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("counts", [(0, 0), (3, 4)])
def test_reopened_tiled_watermark_keeps_settings_and_selective_update(image, counts):
    first = edit(image=image_data() if image else "", tile=True, size=25, offset=(.2, .8),
                 tile_rows=counts[0], tile_columns=counts[1])
    second = edit("zhixu-watermark-second", angle=-20)
    with p.open() as doc:
        page = doc.new_page(width=420, height=600)
        page.add_text_annot((30, 40), "Keep this note")
        apply_edits(page, (first, second))
        marks = [a for a in page.annots() if watermark_id(a) == first.annotation_id]
        assert len(marks) > 1
        if counts != (0, 0):
            assert len(marks) == 12
        assert len({doc.xref_get_key(a.xref, WATERMARK_DATA) for a in marks}) == 1
        data = doc.tobytes(garbage=4, deflate=True)
    with p.open(stream=data, filetype="pdf") as doc:
        page = doc[0]
        records = {entry["id"]: entry for entry in list_watermarks(page)}
        assert records[first.annotation_id]["settings"]["options"]["image"] == dict(first.details)["image"]
        assert records[first.annotation_id]["settings"]["options"]["offset"] == [.2, .8]
        assert records[first.annotation_id]["settings"]["options"]["tile_rows"] == counts[0]
        assert records[first.annotation_id]["settings"]["options"]["tile_columns"] == counts[1]
        replacement = edit("zhixu-watermark-replacement", kind="watermark_update", target=first.annotation_id,
                           size=40, angle=60)
        apply_edits(page, (replacement,))
        data = doc.tobytes(garbage=4, deflate=True)
    # Reopen the bytes users save. PyMuPDF 1.28.2 reload_page asserts while
    # native references from replaced watermark appearances remain alive.
    with p.open(stream=data, filetype="pdf") as doc:
        page = doc[0]
        assert {entry["id"] for entry in list_watermarks(page)} == {replacement.annotation_id, second.annotation_id}
        apply_edits(page, (PageEdit("watermark_remove", annotation_id=replacement.annotation_id),))
        data = doc.tobytes(garbage=4, deflate=True)
    with p.open(stream=data, filetype="pdf") as doc:
        page = doc[0]
        assert [entry["id"] for entry in list_watermarks(page)] == [second.annotation_id]
        assert any(a.info.get("content") == "Keep this note" for a in page.annots())


def test_legacy_watermark_settings_can_be_recovered():
    operation = edit(position="custom", offset=(.25, .7), angle=30)
    with p.open() as doc:
        page = doc.new_page(width=420, height=600)
        apply_edits(page, (operation,))
        page = doc.reload_page(page)
        for annot in page.annots():
            if is_watermark(page, annot):
                doc.xref_set_key(annot.xref, WATERMARK_DATA, "null")
        settings = list_watermarks(page)[0]["settings"]
        assert settings is not None
        assert settings["text"] == operation.text
        assert settings["options"]["angle"] == 30
        assert settings["options"]["offset"] == pytest.approx((.25, .7), abs=.01)


@pytest.mark.parametrize("image", [False, True])
def test_manual_tile_bounds_match_saved_rotated_page(image):
    operation = edit(image=image_data() if image else "", tile=True, tile_rows=3, tile_columns=4,
                     size=20, rotation=90, tile_offset=(.1, .9))
    options = dict(operation.details)
    _, bw, bh = watermark_base(operation.text, operation.color, options["image"])
    with p.open() as doc:
        page = doc.new_page(width=420, height=600)
        page.set_rotation(90)
        width, height, locations = watermark_layout(page.rect.width, page.rect.height, bw, bh, options)
        assert len(locations) == 12
        apply_edits(page, (operation,))
        page = doc.reload_page(page)
        marks = list(page.annots())
        assert len(marks) == 12
        for annot, (x, y) in zip(marks, locations):
            assert tuple(annot.rect * page.rotation_matrix) == pytest.approx((x, y, x + width, y + height), abs=.01)


@pytest.mark.parametrize("rows,columns", [(201, 1), (1, 201), (15, 15), (-1, 2), (1.5, 2), (True, 1)])
def test_invalid_or_excessive_tile_counts_are_rejected(rows, columns):
    with pytest.raises(ValueError):
        watermark_layout(600, 800, 200, 72, dict(tile=True, tile_rows=rows, tile_columns=columns))


def test_automatic_tiles_keep_existing_layout():
    options = dict(tile=True, size=25, angle=30)
    assert watermark_layout(600, 800, 200, 72, options) == watermark_layout(
        600, 800, 200, 72, dict(options, tile_rows=0, tile_columns=0))


def test_multiline_watermark_alignment_and_line_spacing():
    text = "仅供内部审阅使用\n短行\n2026-12-08"
    short_line_x = {}
    for align in ("left", "center", "right"):
        data, width, height = watermark_base(text, (.4, .4, .4), "", align=align, line_spacing=1.0)
        with p.open(stream=data, filetype="pdf") as doc:
            page = doc[0]
            assert page.rect.width == pytest.approx(width)
            assert page.rect.height == pytest.approx(height)
            lines = [
                line
                for block in page.get_text("dict")["blocks"]
                for line in block.get("lines", ())
            ]
            assert len(lines) == 3
            short = next(line for line in lines if "短行" in "".join(s["text"] for s in line["spans"]))
            short_line_x[align] = short["bbox"][0]
    assert short_line_x["left"] < short_line_x["center"] < short_line_x["right"]

    heights = [
        watermark_base(text, (.4, .4, .4), "", align="center", line_spacing=spacing)[2]
        for spacing in (0.85, 1.0, 1.35)
    ]
    assert heights[0] < heights[1] < heights[2]

    # CRLF normalization, intentional blank lines, and many lines with loose spacing.
    crlf_data, cw, ch = watermark_base("第一行\r\n第二行", (.4, .4, .4))
    lf_data, lw, lh = watermark_base("第一行\n第二行", (.4, .4, .4))
    assert (cw, ch) == pytest.approx((lw, lh))
    _, _, gap_h = watermark_base("第一行\n\n第三行", (.4, .4, .4))
    assert gap_h > lh * 1.3
    many_lines = "\n".join(f"第 {i + 1} 行" for i in range(20))
    _, _, many_h = watermark_base(many_lines, (.4, .4, .4), "", align="left", line_spacing=1.35)
    assert many_h > 1000

    with pytest.raises(ValueError):
        watermark_base(text, (.4, .4, .4), "", align="justify")
    with pytest.raises(ValueError):
        watermark_base(text, (.4, .4, .4), "", line_spacing=5.0)


def test_multiline_watermark_roundtrip_preserves_text_align_and_spacing():
    multiline = "机密文件\n部门：研发部\n日期：2026-12-08"
    operation = PageEdit(
        "watermark",
        text=multiline,
        color=(.3, .3, .3),
        annotation_id="zhixu-watermark-multiline",
        details=(
            ("size", 45), ("angle", 25), ("opacity", .2), ("position", "center-center"),
            ("tile", False), ("image", ""), ("align", "left"), ("line_spacing", 1.35),
        ),
    )
    with p.open() as doc:
        page = doc.new_page(width=420, height=600)
        apply_edits(page, (operation,))
        data = doc.tobytes(garbage=4, deflate=True)
    with p.open(stream=data, filetype="pdf") as doc:
        records = list_watermarks(doc[0])
        assert len(records) == 1
        entry = records[0]
        assert entry["text"] == multiline
        assert entry["settings"]["text"] == multiline
        assert entry["settings"]["options"]["align"] == "left"
        assert entry["settings"]["options"]["line_spacing"] == pytest.approx(1.35)


def test_watermark_settings_falls_back_on_unknown_align_or_line_spacing():
    import json
    operation = edit("zhixu-watermark-fallback")
    with p.open() as doc:
        page = doc.new_page(width=420, height=600)
        apply_edits(page, (operation,))
        annot = next(a for a in page.annots() if is_watermark(page, a))
        _, ref = doc.xref_get_key(annot.xref, WATERMARK_DATA)
        xref = int(ref.split()[0])
        payload = json.loads(doc.xref_stream(xref))
        payload["options"]["align"] = "justify"
        payload["options"]["line_spacing"] = 99.0
        doc.update_stream(xref, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        records = list_watermarks(page)
        assert len(records) == 1
        assert records[0]["settings"]["options"]["align"] == "center"
        assert records[0]["settings"]["options"]["line_spacing"] == pytest.approx(1.0)
