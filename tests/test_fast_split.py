"""极速拆分只使用合成 PDF，不触碰任何真实文档。"""
from __future__ import annotations

import pymupdf as p
import pytest

from app.fastsplit import fast_split
from app.output import OperationCancelled
from app.pdfio import PdfError


def make_pdf(path, count=6):
    with p.open() as doc:
        for index in range(count):
            page = doc.new_page(width=300, height=400)
            page.insert_text((30, 50), f"page-{index + 1}")
        doc.set_toc([[1, 'first', 1], [1, 'third', 3], [2, 'fourth', 4], [1, 'sixth', 6]])
        doc.save(path)
    return str(path)


def texts(path):
    with p.open(path) as doc:
        return [doc[index].get_text().strip() for index in range(doc.page_count)]


def test_fast_split_by_ranges_keeps_pages_and_bookmarks(tmp_path):
    source = make_pdf(tmp_path / 'source.pdf')
    original = (tmp_path / 'source.pdf').read_bytes()
    first, second = tmp_path / 'a.pdf', tmp_path / 'b.pdf'
    events = []

    results = fast_split(source, [[0, 1, 2], [4, 5]], [str(first), str(second)],
                         progress=lambda cur, total, msg: events.append((cur, total)))

    assert len(results) == 2
    assert texts(first) == ['page-1', 'page-2', 'page-3']
    assert texts(second) == ['page-5', 'page-6']
    assert (tmp_path / 'source.pdf').read_bytes() == original
    with p.open(first) as doc:
        assert [(row[0], row[1], row[2]) for row in doc.get_toc()] == [
            (1, 'first', 1), (1, 'third', 3)]
    with p.open(second) as doc:
        assert [(row[0], row[1], row[2]) for row in doc.get_toc()] == [(1, 'sixth', 2)]
    assert events[-1][0] == events[-1][1] == 2


def test_fast_split_replaces_existing_destination(tmp_path):
    source = make_pdf(tmp_path / 'source.pdf')
    dest = tmp_path / 'old.pdf'
    dest.write_bytes(b'old content')

    results = fast_split(source, [[0]], [str(dest)])

    assert len(results) == 1
    assert texts(dest) == ['page-1']


def test_fast_split_rejects_source_as_destination(tmp_path):
    source = make_pdf(tmp_path / 'source.pdf')
    with pytest.raises(PdfError):
        fast_split(source, [[0]], [source])


def test_fast_split_rejects_non_contiguous_ranges(tmp_path):
    source = make_pdf(tmp_path / 'source.pdf')
    with pytest.raises(PdfError):
        fast_split(source, [[0, 2]], [str(tmp_path / 'out.pdf')])


def test_fast_split_honours_cancellation(tmp_path):
    source = make_pdf(tmp_path / 'source.pdf')
    with pytest.raises(OperationCancelled):
        fast_split(source, [[0]], [str(tmp_path / 'out.pdf')], cancel=lambda: True)
