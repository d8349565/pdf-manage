"""Issue #87: 单行修正 must edit the clicked line only, and blank clicks must be silent."""
from types import SimpleNamespace

import pymupdf as p
import pytest
from PyQt6.QtCore import QRectF

from app.editingui import AnnotationTools

FIRST, SECOND = 'A. 第一行', 'b. 第二行'


def make_snapshot(tmp_path, size=12.0, gap=None):
    """Two tightly stacked CJK lines; line boxes of tight lines overlap vertically."""
    from app.pdfedits import cjk_font_buffer
    gap = size * 1.05 if gap is None else gap
    with p.open() as doc:
        page = doc.new_page(width=400, height=300)
        page.insert_font(fontname='SourceCJK', fontbuffer=cjk_font_buffer())
        page.insert_text((60, 100), FIRST, fontname='SourceCJK', fontsize=size)
        page.insert_text((60, 100 + gap), SECOND, fontname='SourceCJK', fontsize=size)
        raw = page.get_text('rawdict')
    lines = [line for block in raw['blocks'] for line in block['lines']]
    assert [''.join(c['c'] for s in line['spans'] for c in s['chars']) for line in lines] == [FIRST, SECOND]
    return raw, lines


def click(raw, point, *, zoom=1.0, scroll=(0, 0), drag_to=None):
    """Drive the real AnnotationTools.finish('replace', ...) with a stub widget; return what it opened."""
    started, errors = [], []
    page_top = (13.0, 27.0)  # page offset inside the scene (layout margin)
    matrix = p.Matrix(zoom, zoom)

    def to_scene(pt):
        return p.Point(pt.x * zoom + page_top[0] + scroll[0], pt.y * zoom + page_top[1] + scroll[1])

    snapshot = {'raw': raw, 'matrix': tuple(matrix)}
    top = SimpleNamespace(x=lambda: page_top[0] + scroll[0], y=lambda: page_top[1] + scroll[1])
    fake = SimpleNamespace(
        stroke_page=(0, 'ref', snapshot, 1), snapshot=snapshot, snapshot_key='k', snapshot_index=0,
        host=SimpleNamespace(ws=SimpleNamespace(pages=['ref'], preview_index=lambda: 0)),
        view=SimpleNamespace(layout_generation=1, page_rects=[QRectF(0, 0, 4000, 4000)]),
        color=SimpleNamespace(redF=lambda: 0, greenF=lambda: 0, blueF=lambda: 0),
        width=SimpleNamespace(value=lambda: 1),
    )
    fake._stroke_is_current = lambda state: True
    fake.tool = SimpleNamespace(currentData=lambda: 'replace')
    checked = []

    def check_source(ref, rect, data):
        assert ref is fake.stroke_page[1] and data is raw
        checked.append(tuple(rect))

    fake.host.store = SimpleNamespace(check_replacement_source=check_source)
    # canonical(): scene point -> PDF coordinates, as AnnotationTools.canonical does.
    fake.canonical = lambda pos, index=None, matrix_=None: p.Point(
        (pos.x - top.x()) , (pos.y - top.y())) * ~matrix
    fake._start_inline_replace = lambda ref, area, original, span=None, **kw: started.append((original, tuple(area)))
    fake._set_feedback = lambda *a, **k: errors.append(('feedback', a))
    start = to_scene(p.Point(point))
    end = to_scene(p.Point(drag_to)) if drag_to else start
    from app import editingui
    shown = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(editingui.QMessageBox, 'information', staticmethod(lambda *a, **k: shown.append(a[2])))
        patch.setattr(editingui, 'run_operation', lambda host, title, work: work(None))
        try:
            AnnotationTools.finish(fake, 'replace', [start, end], fake.stroke_page)
        except ValueError as exc:
            shown.append(str(exc))
    assert checked == [area for _, area in started]
    return started, shown


@pytest.mark.parametrize('zoom', [0.5, 1.0, 2.5])
@pytest.mark.parametrize('scroll', [(0, 0), (0, -900)])
@pytest.mark.parametrize('size', [9.0, 12.0, 24.0])
def test_click_on_lower_line_edits_only_lower_line(tmp_path, zoom, scroll, size):
    raw, lines = make_snapshot(tmp_path, size)
    for line, expected in zip(lines, (FIRST, SECOND)):
        x0, y0, x1, y1 = line['bbox']
        # a few points on the glyph body of this line: on its baseline-centre band
        base = line['spans'][0]['origin'][1]
        for dy in (-size * 0.2, -size * 0.35):
            started, shown = click(raw, (x0 + 4, base + dy), zoom=zoom, scroll=scroll)
            assert [s[0] for s in started] == [expected], (expected, dy, started)
            assert not shown


def test_blank_click_is_silent(tmp_path):
    raw, lines = make_snapshot(tmp_path)
    right = max(line['bbox'][2] for line in lines)
    blanks = [(300, 250), (380, 10), (200, 100)]
    # The empty space immediately after the line is also blank, not an
    # editable target within an expanded hit box.
    blanks.extend((right + 1.5, (line['bbox'][1] + line['bbox'][3]) / 2) for line in lines)
    for blank in blanks:
        started, shown = click(raw, blank)
        assert started == [] and shown == [], blank
