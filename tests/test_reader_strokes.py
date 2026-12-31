"""Dense linework should be legible at low zoom without altering output paths."""
import pymupdf
import pytest

from app import pdfio


@pytest.mark.parametrize("size, count, enhanced", [((2400, 1800), 180, True),
                                                   ((2400, 1800), 8, False),
                                                   ((595, 842), 180, False)])
def test_only_dense_large_sheets_receive_reader_strokes(tmp_path, size, count, enhanced, monkeypatch):
    path = tmp_path / 'lines.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page(width=size[0], height=size[1])
        for i in range(count):
            y = 20 + (size[1] - 40) * i / count
            page.draw_line((20, y), (size[0] - 20, y), width=.25)
        doc.save(path)
    checked = []
    sample = pdfio._has_dense_thin_strokes

    def inspect(display):
        checked.append(id(display))
        return sample(display)

    monkeypatch.setattr(pdfio, '_has_dense_thin_strokes', inspect)
    store = pdfio.PdfStore()
    try:
        ref = store.load(str(path))[0]
        source = store.render_qimage(ref, 960)
        reader = store.render_qimage(ref, 960, reader=True)
        assert (source != reader) == enhanced
        if enhanced:
            assert reader.pixelColor(160, 8).red() < source.pixelColor(160, 8).red()
            assert store.render_region(ref, (0, 0, 1200, 900), .4, reader=True)[0] == reader.copy(0, 0, 480, 360)
        assert store.render_qimage(ref, 960, reader=True) == reader
        assert len(checked) == (1 if min(size) >= 1000 else 0)
        assert store.render_qimage(ref, 160, reader=True) == store.render_qimage(ref, 160)
        assert store.render_qimage(ref, 960, for_print=True) == source
        assert store.render_qimage(ref, 960) == source
    finally:
        store.close_all()
