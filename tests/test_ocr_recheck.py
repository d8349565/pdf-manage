"""Small-print recovery and numeric field boundaries on searchable scans."""
from dataclasses import replace

import pymupdf as p
import pytest

from app.ocr.contracts import OCRLine
from app.ocr.pdf_export import add_text_layer
from app.ocr.spacing import refine_spacing
from app.ocr.tiles import merge_tiles, tile_lines


def _line(text, x, top, width, height, confidence=.99):
    right, bottom = x + width, top + height
    return OCRLine(text, (x, top, right, bottom), (x, top, right, top, right, bottom, x, bottom),
                   confidence, 0, word_box=True)


def test_large_amount_survives_tile_merge_as_one_searchable_value():
    # The detector underestimated the width of a digit. The ink still has a
    # regular pitch, and the complete amount exceeds the tile overlap.
    text = '72,194.80'
    pix = p.Pixmap(p.csRGB, p.IRect(0, 0, 860, 200))
    pix.clear_with(255)
    boxes = []
    for i, char in enumerate(text):
        x = 45 + 78 * i
        pix.set_rect(p.IRect(x, 42, x + 55, 147), (0, 0, 0))
        boxes.append(_line(char, x, 18, 40 if i == 3 else 72, 160))
    rect = p.IRect(pix.irect)
    lines = merge_tiles(tile_lines(list(refine_spacing(pix, boxes)), rect, rect, 450))
    with p.open() as doc:
        page = doc.new_page(width=330, height=100)
        add_text_layer(page, lines, pix)
        assert page.get_text().strip() == text
        assert len(page.search_for(text)) == 1


def test_real_space_between_numbers_is_preserved():
    pix = p.Pixmap(p.csRGB, p.IRect(0, 0, 300, 80))
    pix.clear_with(255)
    for x in (20, 50, 80, 135, 165, 195):
        pix.set_rect(p.IRect(x, 20, x+24, 60), (0, 0, 0))
    row = [_line('123', 20, 10, 85, 60), _line('456', 133, 10, 85, 60)]
    assert list(refine_spacing(pix, row)) == row
    explicit = [_line('123 456', 20, 10, 198, 60)]
    assert list(refine_spacing(pix, explicit)) == explicit


def test_narrow_digits_with_regular_pitch_can_be_joined():
    pix = p.Pixmap(p.csRGB, p.IRect(0, 0, 220, 80))
    pix.clear_with(255)
    for i, width in enumerate((22, 20, 10, 10, 20, 22)):
        x = 25 + i * 28
        pix.set_rect(p.IRect(x-width//2, 20, x+width//2, 60), (0, 0, 0))
    value = _line('291 147', 10, 10, 170, 60)
    assert next(refine_spacing(pix, [value])).text == '291147'


def test_only_ambiguous_padded_numeric_slash_is_normalized():
    pix = p.Pixmap(p.csRGB, p.IRect(0, 0, 220, 80))
    pix.clear_with(255)
    for x in (20, 48, 88, 128, 156):
        pix.set_rect(p.IRect(x, 20, x+22, 60), (0, 0, 0))
    value = _line('10／31', 10, 10, 180, 60)
    assert next(refine_spacing(pix, [value])) == value
    assert next(refine_spacing(pix, [replace(value, confidence=.75)])).text == '10 / 31'


@pytest.mark.parametrize('first,alternate,confidence,expected', [
    ('近期安排', '近期安排', .999, '近期安排'),
    ('近期安排', '进期安排', .999, '进期安排'),
    ('近期安排', '近期安排', .81, '进期安排'),
    ('近日安排', '近日安排', .999, '进期安排'),
    ('近7安排', '近7安排', .999, '进期安排'),
])
def test_small_text_needs_two_strong_matching_views(tmp_path, first, alternate, confidence, expected):
    from app.ocr.recheck import recheck_small_text

    original = _line('进期安排', 100, 100, 80, 28, .82)
    number = _line('233.45', 100, 170, 80, 28, .71)

    class Reader:
        def recognize(self, image, index, **kwargs):
            sheet = p.Pixmap(str(image))
            assert sheet.width * sheet.height < 1_000_000
            return [_line(first, 27, 27, 120, 42, .999),
                    _line(alternate, sheet.width // 2 + 34, 34, 160, 56, confidence)]

    with p.open() as doc:
        page = doc.new_page()
        result = recheck_small_text(page, [original, number], 200, Reader(), tmp_path/'page.png')
    assert result == [replace(original, text=expected), number]


def test_review_respects_cancellation_and_ignores_unrelated_text(tmp_path):
    from app.ocr.recheck import recheck_small_text
    from app.output import OperationCancelled

    lines = [_line('临时站点', 100, 100, 80, 28, .8)]

    class Reader:
        def recognize(self, image, index):
            return [_line('零时站点', 0, 0, 98, 10), _line('零时站点', 240, 0, 100, 10)]

    with p.open() as doc:
        page = doc.new_page()
        path = tmp_path / 'page.png'
        with pytest.raises(OperationCancelled):
            recheck_small_text(page, lines, 200, Reader(), path, cancel=lambda: True)
        assert not list(tmp_path.glob('*.png'))
        assert recheck_small_text(page, lines, 200, Reader(), path) == lines
