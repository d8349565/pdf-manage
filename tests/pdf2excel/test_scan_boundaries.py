"""A page with repeated row borders must not dissolve into one row per OCR line."""
from datetime import datetime

import pytest

from app.pdf2excel.detector import _close_scan_markers, _scan_date_columns
from app.pdf2excel.models import CellModel
from app.pdf2excel.raster_grid import _stepped_grid


@pytest.mark.parametrize('inset', ['top', 'base'])
def test_inset_header_or_open_merged_stub_preserves_partial_crossings(inset):
    hs = [(y, 0 if y in (0, 30, 60, 90, 120) else 40, 250) for y in range(0, 121, 15)]
    vs = [(x, 0, 120) for x in (0, 40, 70, 130, 190, 250)]
    if inset == 'top':
        hs[0] = (0, 40, 250)
        vs[0] = (0, 30, 120)
    else:
        hs[-1] = (120, 40, 250)
    edges = _stepped_grid(hs, vs, 1)
    assert ((0, 0), (250, 0)) in edges and ((0, 120), (250, 120)) in edges
    assert ((40, 15), (250, 15)) in edges and ((0, 15), (250, 15)) not in edges
    assert not _stepped_grid(hs[2:5], vs, 1)
    assert not _stepped_grid(hs, [*vs[:-1], (250, 0, 111)], 1)


def test_dates_use_column_consensus_and_preserve_ambiguity_as_text():
    cells = [CellModel(i, 0, text=t, value=datetime(2022, 1, 1)) for i,t in enumerate(
        ('21/03/2022', '14/02/2022', '04/06/2022'))]
    _scan_date_columns(cells)
    assert cells[2].value == datetime(2022, 6, 4) and cells[2].number_format == 'dd/mm/yyyy'
    mixed = [*cells, CellModel(3, 0, text='02/17/2022', value=datetime(2022, 2, 17))]
    _scan_date_columns(mixed)
    assert all(c.value == c.text for c in mixed)


def test_bracket_is_returned_only_to_an_adjacent_unclosed_marker():
    cells = [(0, 0, 100, 20), (100, 0, 200, 20)]
    def run(char, start):
        return dict(text=char, bbox=(start, 4, start+4, 16), alpha=0)
    for text, x, expected in (('[*7', 99, '[*7]'), ('[*7', 110, '[*7'), ('AB', 99, 'AB')):
        fields = {0: [run(text, 95)], 1: [run(']', x), run('42', 125)]}
        _close_scan_markers(cells, fields)
        assert ''.join(f['text'] for f in fields[0]) == expected
        assert ''.join(f['text'] for col in fields.values() for f in col) == text+']42'
