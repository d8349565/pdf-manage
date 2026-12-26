"""Scan-grid recovery must depend on ink and field geometry, not document identity."""
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from app.pdf2excel.raster_grid import _grid_lines
from app.pdf2excel.type_parser import parse_value


@pytest.mark.parametrize(("raw", "expected"), [
    ("34, 507,891", 34507891),
    ("-7,112, 395.30", -7112395.30),
    ("(9,\u2009817.20)", -9817.20),
    ("￥ 87， 654.30", 87654.3),
    ("−4.3", -4.3),
])
def test_ocr_spaces_at_grouped_separators(raw, expected):
    assert parse_value(raw)[0] == expected


@pytest.mark.parametrize(("raw", "expected", "fmt"), [
    ("+6.6", 6.6, "+0.0;-0.0;0.0"),
    ("＋2.0", 2.0, "+0.0;-0.0;0.0"),
    ("+1,234", 1234, "+#,##0;-#,##0;#,##0"),
    ("+1, 234.50", 1234.5, "+#,##0.00;-#,##0.00;#,##0.00"),
])
def test_explicit_plus_signed_decimals_and_grouped_numbers(raw, expected, fmt):
    assert parse_value(raw) == (expected, fmt)


@pytest.mark.parametrize("raw", ["00, 438", "05, 123.00", "6, 42", "1 2,345", "984, 1032.40", "12,\t987",
                                 "001257", "12,\n300", "45,  000 55", "2,012,345,678,901,234",
                                 "+86", "+852", "+8613800138000"])
def test_malformed_grouping_and_identifiers_are_not_rewritten(raw):
    assert parse_value(raw) == (raw, None)


def _pixels(xs, ys, *, overshoot=False, open_bottom=False, merged=False):
    image = Image.new("L", (540, 430), 255)
    draw = ImageDraw.Draw(image)
    for i, y in enumerate(ys):
        if open_bottom and y == ys[-1]:
            continue
        left, right = (0, 539) if overshoot and i == 2 else (xs[0], xs[-1])
        draw.line((left, y, right, y), fill=0, width=2)
    for i, x in enumerate(xs):
        draw.line((x, ys[1] if merged and i == 1 else ys[0], x, ys[-1]), fill=0, width=2)
    return SimpleNamespace(width=image.width, height=image.height, samples=image.tobytes(), x=0, y=0)


@pytest.mark.parametrize("xs,ys", [
    ([65, 122, 211, 332, 440], [72, 132, 169, 206, 243, 280, 317]),
    ([90, 199, 381, 486], [61, 122, 155, 188, 221, 254, 287, 320]),
])
def test_crossing_stroke_does_not_enlarge_a_ruled_table(xs, ys):
    lines = _grid_lines(_pixels(xs, ys, overshoot=True), 1)
    assert len(lines) == len(xs) + len(ys)
    assert all(xs[0]-2 <= x <= xs[-1]+2 for line in lines for x, y in line)


def test_recovery_preserves_intentional_merged_heading():
    xs, ys = [60, 155, 245, 425], [70, 140, 180, 220, 260, 300, 340]
    lines = _grid_lines(_pixels(xs, ys, overshoot=True, merged=True), 1)
    assert any(abs(x-155)<2 and abs(y-140)<2 and abs(end-x)<2 for (x,y),(end,_) in lines)
    assert not any(abs(x-155)<2 and y<110 and abs(end-x)<2 for (x,y),(end,_) in lines)


def test_no_invented_bottom_border_on_an_open_frame():
    xs, ys = [60, 155, 245, 425], [70, 140, 180, 220, 260, 300, 340]
    lines = _grid_lines(_pixels(xs, ys, overshoot=True, open_bottom=True), 1)
    assert all(max(y for x,y in line)<330 for line in lines)


def _field(x, y, text, width):
    return dict(text=text, bbox=(x, y, x+width, y+12), alpha=0)


@pytest.mark.parametrize("offset", [0, 24])
def test_numeric_gutters_support_right_alignment_and_a_section_row(offset):
    import pymupdf
    from app.pdf2excel.alignment_grid import alignment_grid_lines

    spans = [_field(21, 80, "Group", 41)]
    for y, name, a, b in [(60, "Selection", "Previous", "Current"),
                          (101, "First", "10.15", "1458.25"), (125, "Next", "100008.00", "30.49")]:
        spans.append(_field(21, y, name, 58))
        for text, end in [(a, 210+offset), (b, 327+offset)]:
            width = 6*len(text)
            spans.append(_field(end-width, y, text, width))
    with pymupdf.open() as doc:
        page = doc.new_page(width=410, height=380)
        lines,_ = alignment_grid_lines(page, spans)
        assert sum(a[0]==b[0] for a,b in lines) == 4
        assert sum(a[1]==b[1] for a,b in lines) == 5
        # One record under a heading cannot establish a table.
        assert not alignment_grid_lines(page, spans[:-3])[0]


def test_two_lines_of_a_range_heading_do_not_split_records():
    import pymupdf
    from app.pdf2excel.alignment_grid import alignment_grid_lines

    spans = [_field(20 + col*90, 40 + row*18, text, 40)
             for row, fields in enumerate([("Distance", "10–", "20–"), ("km", "19", "29"),
                                            ("Alpha", "325", "67"), ("Beta", "99", "78")])
             for col, text in enumerate(fields)]
    with pymupdf.open() as doc:
        page = doc.new_page()
        lines,_ = alignment_grid_lines(page, spans)
        assert sum(a[1]==b[1] for a,b in lines) == 4
        # Ordinary records with numeric cells must not be joined.
        for span in spans:
            span['text'] = span['text'].replace("–", "")
        lines,_ = alignment_grid_lines(page, spans)
        assert sum(a[1]==b[1] for a,b in lines) == 5


def test_facing_lists_and_year_labels_do_not_make_a_numeric_table():
    import pymupdf
    from app.pdf2excel.alignment_grid import alignment_grid_lines

    spans = [_field(10+col*110, 20+row*28, label, 78)
             for row in range(5) for col,label in enumerate(["[ ] Audit", "[ ] Safety", "[ ] Other"])]
    with pymupdf.open() as doc:
        assert not alignment_grid_lines(doc.new_page(), spans)[0]


@pytest.mark.parametrize("band, separate, expect_header", [
    (True, True, True), (False, True, False), (True, False, False),
])
def test_tight_header_needs_distinct_spans_and_a_band(band, separate, expect_header):
    import pymupdf
    from app.pdf2excel.alignment_grid import alignment_grid_lines

    spans = ([_field(20, 40, "Ref", 30), _field(58, 40, "Team", 31)]
             if separate else [_field(20, 40, "Ref Team", 69)])
    spans.append(_field(130, 40, "Sum", 23))
    for i in range(3):
        y = 66 + 26*i
        spans.extend([_field(20, y, str(i), 10), _field(58, y, "ABC", 32),
                      _field(130, y, str(i+8), 15)])
    with pymupdf.open() as doc:
        page = doc.new_page()
        if band:
            page.draw_rect((15, 33, 163, 60), color=None, fill=(.2, .3, .5))
        lines, _ = alignment_grid_lines(page, spans)
        assert sum(a[1] == b[1] for a, b in lines) == (5 if expect_header else 4)
