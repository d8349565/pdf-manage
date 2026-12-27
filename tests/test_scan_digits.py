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
