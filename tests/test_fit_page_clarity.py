"""Regression tests for fit-page / low-magnification rendering clarity (#75)."""
from __future__ import annotations

import pymupdf
import pytest
from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QPainter, QPixmap, QTransform
from PyQt6.QtWidgets import QApplication

from app.pdfio import PdfStore
from app.readingcolors import ReadingColors, ReadingPixmapItem
from app.ui import PreviewView


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


def test_reading_pixmap_item_snaps_native_1to1_without_subpixel_blur(qapp):
    """Drawing a 1:1 native-density pixmap at a half-pixel offset must stay razor sharp."""
    view = PreviewView()
    try:
        # 1px vertical black/white stripes: bilinear at +0.5px would smear to uniform ~128 gray.
        src = QImage(64, 40, QImage.Format.Format_RGB32)
        for y in range(40):
            for x in range(64):
                src.setPixelColor(x, y, QColor(0, 0, 0) if x % 2 == 0 else QColor(255, 255, 255))

        item = ReadingPixmapItem(view)
        assert item.transformationMode() == Qt.TransformationMode.SmoothTransformation
        item.setPixmap(QPixmap.fromImage(src))

        for dpr in (1.0, 1.5, 2.0):
            canvas = QImage(int(round(100 * dpr)), int(round(80 * dpr)), QImage.Format.Format_RGB32)
            canvas.setDevicePixelRatio(dpr)
            canvas.fill(QColor(255, 255, 255))
            painter = QPainter(canvas)
            # Half-pixel physical offset + tiny 0.05% scale mismatch (just like centered fit-page).
            painter.setTransform(QTransform(1.0 / dpr * 0.9995, 0, 0, 1.0 / dpr * 0.9995, 10.5 / dpr, 8.5 / dpr))
            item.paint(painter, None, None)
            painter.end()

            # Verify exact snapped landing position: round(10.5) = 10, round(8.5) = 8 (Python banker's rounding).
            px0 = round(10.5)
            py0 = round(8.5)
            assert canvas.pixelColor(px0 - 1, py0 + 20).red() == 255
            assert canvas.pixelColor(px0, py0 + 20).red() == 0
            assert canvas.pixelColor(px0 + 1, py0 + 20).red() == 255
            assert canvas.pixelColor(px0, py0 - 1).red() == 255
            assert canvas.pixelColor(px0, py0).red() == 0

            # Read physical pixel row across the middle of the drawn stripes: must preserve crisp 0 and 255!
            py = py0 + 20
            values = [canvas.pixelColor(px0 + dx, py).red() for dx in range(10, 50)]
            assert min(values) == 0 and max(values) == 255
            # Pure 1:1 alternating columns should have zero blurred mid-gray pixels.
            assert all(v in (0, 255) for v in values)
    finally:
        view.close()


@pytest.mark.parametrize("dpr, zoom", [(1.25, .70), (1.35, .85), (1.5, .85)])
def test_a4_text_is_not_filtered_again_after_width_and_height_rounding(qapp, tmp_path, dpr, zoom):
    import math
    from app.ui import PDF_LOGICAL_SCALE

    path = tmp_path / "text.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((48, 167), "Readable small text at fractional scale", fontsize=10)
        doc.save(path)
    store, view = PdfStore(), PreviewView()
    try:
        scale = PDF_LOGICAL_SCALE * zoom * dpr
        image = store.render_preview(store.load(str(path))[0], math.ceil(595 * scale))
        view.set_photo(QPixmap.fromImage(image), dpr, (595, 842))
        canvas = QImage(image.size(), QImage.Format.Format_RGB32)
        canvas.setDevicePixelRatio(dpr)
        canvas.fill(Qt.GlobalColor.white)
        painter = QPainter(canvas)
        painter.setTransform(QTransform.fromScale(scale / dpr, scale / dpr) * view._item.transform())
        view._item.paint(painter, None)
        painter.end()
        box = (round(45 * scale), round(153 * scale), round(200 * scale), round(20 * scale))
        assert canvas.copy(*box) == image.copy(*box)
    finally:
        view.close()
        store.close_all()


def test_reading_pixmap_item_uses_smooth_filtering_when_downscaling_cached_image(qapp):
    """When displaying a 2x larger cached image during zoom transition, odd-row 1px lines must not disappear."""
    view = PreviewView()
    try:
        src = QImage(200, 200, QImage.Format.Format_RGB32)
        src.fill(QColor(255, 255, 255))
        # Draw 10 horizontal 1px black lines on odd rows; nearest-neighbor 2x downscale drops all odd rows,
        # whereas smooth filtering preserves every single line.
        for row in range(1, 200, 20):
            for x in range(200):
                src.setPixelColor(x, row, QColor(0, 0, 0))

        item = ReadingPixmapItem(view)
        item.setPixmap(QPixmap.fromImage(src))

        canvas = QImage(100, 100, QImage.Format.Format_RGB32)
        canvas.fill(QColor(255, 255, 255))
        painter = QPainter(canvas)
        painter.setTransform(QTransform.fromScale(0.5, 0.5))
        item.paint(painter, None, None)
        painter.end()

        dark_rows = [y for y in range(100) if canvas.pixelColor(50, y).red() < 240]
        assert len(dark_rows) >= 10
    finally:
        view.close()


def test_pixel_rounding_does_not_hide_stale_or_oversized_images():
    from app.readingcache import native_page_matches

    assert native_page_matches(911, 1290, 910.35, 1288.26)
    assert not native_page_matches(911, 1290, 911, 1288)
    assert not native_page_matches(911, 1290, 909, 1288)
    assert not native_page_matches(300, 3000, 299.5, 2995)


def test_render_preview_supersamples_low_zoom_and_improves_scanned_pdf_sharpness(tmp_path):
    """Low-magnification render_preview should produce sharper edges on scanned/image PDFs than 1x render_qimage."""
    vector_pdf = tmp_path / "vector.pdf"
    scan_pdf = tmp_path / "scan.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        for i in range(12):
            y = 60 + i * 24
            page.draw_line((40, y), (550, y), width=0.5, color=(0, 0, 0))
            page.insert_text((44, y - 4), f"Line {i + 1:02d}: 100/200 C35 GB50010 600x600mm", fontsize=9)
        doc.save(vector_pdf)

    with pymupdf.open(vector_pdf) as src, pymupdf.open() as dst:
        pix300 = src[0].get_pixmap(dpi=300, alpha=False)
        sp = dst.new_page(width=595, height=842)
        sp.insert_image(sp.rect, stream=pix300.tobytes("png"))
        dst.save(scan_pdf)

    store = PdfStore()
    try:
        ref_vec = store.load(str(vector_pdf))[0]
        ref_scan = store.load(str(scan_pdf))[0]

        # Fit-page width (~600px on A4 -> zoom ~ 1.0 < 1.5)
        vec_preview = store.render_preview(ref_vec, 604)
        assert vec_preview.width() == 604
        assert vec_preview.format() == QImage.Format.Format_RGB32
        assert not vec_preview.isNull()

        # Rotated page keeps matching dimensions
        rot_preview = store.render_preview(ref_vec.rotated(90), 604)
        assert rot_preview.width() == 604 and rot_preview.height() < rot_preview.width()

        # On 300-DPI scan at fit-page zoom, 2x Lanczos preview must have higher edge gradient energy than 1x MuPDF.
        scan_1x = store.render_qimage(ref_scan, 604, prepare_annotations=False)
        scan_preview = store.render_preview(ref_scan, 604)
        assert scan_preview.size() == scan_1x.size()

        def edge_energy(img: QImage) -> float:
            total = 0
            # Measure vertical+horizontal contrast over the text/line region
            for y in range(40, 340, 2):
                prev = img.pixelColor(40, y).red()
                for x in range(41, 540):
                    cur = img.pixelColor(x, y).red()
                    total += abs(cur - prev)
                    prev = cur
            return float(total)

        assert edge_energy(scan_preview) > edge_energy(scan_1x) * 1.05
    finally:
        store.close_all()


def test_reading_pixmap_item_preserves_reading_colors_when_snapped(qapp):
    from PyQt6.QtCore import QThreadPool

    view = PreviewView()
    try:
        src = QImage(80, 60, QImage.Format.Format_RGB32)
        src.fill(QColor(255, 255, 255))
        colors = ReadingColors(True, "#F5F0E5", "#252A25", "#D9DEDA")
        view.set_reading_colors(colors)
        item = ReadingPixmapItem(view)
        pix = QPixmap.fromImage(src)
        item.setPixmap(pix)

        # First paint triggers async ReadingColorJob; wait for cache population then paint again.
        canvas = QImage(100, 80, QImage.Format.Format_RGB32)
        canvas.fill(QColor(255, 255, 255))
        painter = QPainter(canvas)
        painter.setTransform(QTransform.fromTranslate(10.5, 10.5))
        item.paint(painter, None, None)
        painter.end()

        assert QThreadPool.globalInstance().waitForDone(5000)
        qapp.processEvents()
        assert pix.cacheKey() in view._reading_color_cache

        canvas.fill(QColor(255, 255, 255))
        painter = QPainter(canvas)
        painter.setTransform(QTransform.fromTranslate(10.5, 10.5))
        item.paint(painter, None, None)
        painter.end()

        px0, py0 = round(10.5), round(10.5)
        tinted = canvas.pixelColor(px0 + 20, py0 + 20)
        expected = QColor("#F5F0E5")
        assert (tinted.red(), tinted.green(), tinted.blue()) == (expected.red(), expected.green(), expected.blue())
    finally:
        view.close()


def test_render_preview_supersampling_boundaries(tmp_path, monkeypatch):
    """Verify render_preview skips supersampling at zoom>=1.5 or width<200 and uses 1.5x fallback on huge sheets."""
    a4_pdf = tmp_path / "a4.pdf"
    a1_pdf = tmp_path / "a1.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=595, height=842).insert_text((40, 80), "A4", fontsize=14)
        doc.save(a4_pdf)
    with pymupdf.open() as doc:
        doc.new_page(width=2384, height=1684).insert_text((40, 80), "A1", fontsize=24)
        doc.save(a1_pdf)

    store = PdfStore()
    calls = []
    orig_render = store.render_qimage

    def spy_render(ref, width, **kwargs):
        calls.append(width)
        return orig_render(ref, width, **kwargs)

    monkeypatch.setattr(store, "render_qimage", spy_render)
    try:
        ref_a4 = store.load(str(a4_pdf))[0]
        ref_a1 = store.load(str(a1_pdf))[0]

        # width < 200 -> no supersampling
        calls.clear()
        thumb = store.render_preview(ref_a4, 150)
        assert thumb.width() == 150
        assert calls == [150]

        # zoom >= 1.5 (1000 / 595 = 1.68) -> no supersampling
        calls.clear()
        zoomed = store.render_preview(ref_a4, 1000)
        assert zoomed.width() == 1000
        assert calls == [1000]

        # Huge A1 sheet at 2500px wide (zoom=1.05 < 1.5):
        # 2500*1766*4 = 17.6M > 8M (skips 2x), 2500*1766*2.25 = 9.9M <= 16M (uses 1.5x fallback).
        calls.clear()
        a1_img = store.render_preview(ref_a1, 2500)
        assert a1_img.width() == 2500
        assert calls == [round(2500 * 1.5)]
    finally:
        store.close_all()
