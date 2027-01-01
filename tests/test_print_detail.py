"""Printed pages keep fine lines at device resolution, independent of printer and paper."""
import ctypes
from ctypes import wintypes
import sys

import numpy as np
import pymupdf
import pytest
from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QImage, QPainter

from app import pdfio, winprint
from app.output import OperationCancelled
from app.pdfio import PdfStore
from app.printing import MAX_IMAGE_PRINT_DPI, MAX_PRINT_DPI, print_tiles


def _load(tmp_path, draw, size=(2400, 1700), rotation=0):
    path = tmp_path / 'source.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page(width=size[0], height=size[1])
        draw(page)
        page.set_rotation(rotation)
        doc.save(path)
    store = PdfStore()
    return store, store.load(str(path))[0]


def _drawing(page):
    for i in range(40):
        page.draw_line((100 + i * 53.7, 90), (140 + i * 53.7, 1600), width=.3)
    page.draw_line((50, 50), (2350, 1650), color=(1, 0, 0), width=2)
    page.insert_text((300, 800), 'A-1024', fontsize=90)


def _compose(tiles, width, height):
    canvas = QImage(width, height, QImage.Format.Format_RGB32)
    canvas.fill(Qt.GlobalColor.white)
    painter = QPainter(canvas)
    for image, area, clip in tiles:
        painter.setClipRect(clip)
        painter.drawImage(area, image)
    painter.end()
    return canvas


def _assert_same(first, second):
    # MuPDF rounds antialiasing of long slanted lines slightly differently when clipped.
    assert first.size() == second.size()
    a, b = (image.convertToFormat(QImage.Format.Format_RGB32) for image in (first, second))
    a, b = (np.frombuffer(image.constBits().asstring(image.sizeInBytes()), np.uint8).reshape(-1, 4)[:, :3]
            .astype(np.int16) for image in (a, b))
    assert np.abs(a - b).max() <= 20


@pytest.mark.parametrize('rotation', [0, 90, 180, 270])
def test_bands_join_without_seams_or_overlap(tmp_path, monkeypatch, rotation):
    store, ref = _load(tmp_path, _drawing, rotation=rotation)
    try:
        width, height = store.page_size(ref)
        target = QRectF(7.4, 11.6, 1201.3, 1201.3 * height / width)
        args = store, ref, 1, target, target, 600, 'color'
        whole = list(print_tiles(*args))
        assert len(whole) == 1
        monkeypatch.setattr(pdfio, 'PRINT_BAND_PIXELS', 90_000)
        bands = list(print_tiles(*args))
        assert len(bands) > 5
        for (_, _, upper), (_, _, lower) in zip(bands, bands[1:]):
            assert upper.bottom() == lower.top()
        size = 1230, round(target.height()) + 30
        _assert_same(_compose(bands, *size), _compose(whole, *size))
    finally:
        store.close_all()


@pytest.mark.parametrize('dpi', [203, 300, 600, 720, 1200, 2400])
@pytest.mark.parametrize('paper_mm', [297, 420])
def test_shrunk_hairlines_stay_dark_and_separate(tmp_path, dpi, paper_mm):
    """缩印后不足一个像素的线仍须够深，相邻线之间仍须留白。"""
    def draw(page):
        for i in range(60):
            page.draw_line((200 + i * 37.3, 200), (200 + i * 37.3, 4000), width=.7)

    store, ref = _load(tmp_path, draw, (5919, 4201))
    try:
        width = paper_mm / 25.4 * dpi
        scale = width / 5919
        target = QRectF(0, 0, width, width * 4201 / 5919)
        cell = QRectF(0, round(2000 * scale), width, 8)
        (image, area, _), = print_tiles(store, ref, 1, target, cell, dpi, 'color')
        step = area.width() / image.width()
        assert dpi / step <= MAX_PRINT_DPI and step == int(step)
        row = [image.pixelColor(x, 0).red() for x in range(image.width())]
        for i in range(60):
            center = int((200 + i * 37.3) * scale / step)
            assert min(row[center - 1:center + 2]) < 130
            middle = int((200 + (i + .5) * 37.3) * scale / step)
            assert row[middle] == 255
    finally:
        store.close_all()


def test_thicker_lines_keep_their_width(tmp_path):
    def draw(page):
        page.draw_line((100, 0), (100, 800), width=.1)
        page.draw_line((300, 0), (300, 800), width=2)

    store, ref = _load(tmp_path, draw, (600, 800))
    try:
        target = QRectF(0, 0, 5000, 5000 * 800 / 600)
        (image, _, _), = print_tiles(store, ref, 1, target, QRectF(0, 3000, 5000, 4), 600, 'color')
        row = [255 - image.pixelColor(x, 0).red() for x in range(image.width())]
        thin, thick = sum(row[780:890]) / 255, sum(row[2400:2600]) / 255
        assert thin == pytest.approx(1.5, abs=.15)
        assert thick == pytest.approx(2 * 5000 / 600, abs=.15)
    finally:
        store.close_all()


def test_enlarged_page_renders_only_the_visible_cell(tmp_path):
    store, ref = _load(tmp_path, _drawing)
    try:
        cell = QRectF(0, 0, 500, 400)
        tiles = list(print_tiles(store, ref, 1, QRectF(-9000, -6000, 24000, 17000), cell, 600, 'color'))
        assert tiles
        for _, area, _ in tiles:
            assert cell.adjusted(-1, -1, 1, 1).contains(area)
        target = QRectF(-900, -500, 2400, 1700)
        part = _compose(print_tiles(store, ref, 1, target, cell, 600, 'color'), 500, 400)
        full = _compose(print_tiles(store, ref, 1, target, target, 600, 'color'), 500, 400)
        _assert_same(part, full)
    finally:
        store.close_all()


def test_scanned_page_keeps_moderate_resolution_and_blank_bands_are_skipped(tmp_path):
    def scan(page):
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 80))
        pix.clear_with(120)
        page.insert_image(page.rect, pixmap=pix)

    store, ref = _load(tmp_path, scan, (600, 800))
    try:
        target = QRectF(0, 0, 5000, 5000 * 800 / 600)
        for image, area, _ in print_tiles(store, ref, 1, target, target, 600, 'color'):
            assert 600 * image.width() / area.width() <= MAX_IMAGE_PRINT_DPI
    finally:
        store.close_all()
    store, ref = _load(tmp_path, lambda page: None, (600, 800))
    try:
        assert not list(print_tiles(store, ref, 1, target, target, 600, 'color'))
    finally:
        store.close_all()


def test_gray_content_uses_one_channel_and_color_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(pdfio, 'PRINT_BAND_PIXELS', 100_000)

    def draw(page):
        page.draw_rect((50, 50, 550, 300), color=0, fill=0)
        page.draw_rect((50, 500, 550, 750), color=(1, 0, 0), fill=(1, 0, 0))

    store, ref = _load(tmp_path, draw, (600, 800))
    try:
        target = QRectF(0, 0, 1000, 1000 * 800 / 600)
        gray = QImage.Format.Format_Grayscale8
        formats = {image.format() for image, _, _ in print_tiles(store, ref, 1, target, target, 300, 'color')}
        assert gray in formats and len(formats) == 2
        formats = {image.format() for image, _, _ in print_tiles(store, ref, 1, target, target, 300, 'grayscale')}
        assert formats == {gray}
    finally:
        store.close_all()


def test_cancel_between_bands_is_not_reported_as_a_render_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(pdfio, 'PRINT_BAND_PIXELS', 100_000)
    store, ref = _load(tmp_path, _drawing)
    cancelled = []
    try:
        target = QRectF(0, 0, 1200, 850)
        tiles = print_tiles(store, ref, 1, target, target, 600, 'color', lambda: bool(cancelled))
        next(tiles)
        cancelled.append(True)
        with pytest.raises(OperationCancelled):
            next(tiles)
        assert not store.render_qimage(ref, 200).isNull()
    finally:
        store.close_all()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows GDI')
@pytest.mark.parametrize('step, band', [(1, 13_000), (1, 60_000), (2, 300_000), (4, 300_000)])
@pytest.mark.parametrize('mode', ['color', 'grayscale'])
def test_gdi_bands_match_a_single_image(tmp_path, monkeypatch, step, mode, band):
    store, ref = _load(tmp_path, _drawing)
    gdi = winprint._gdi32()
    native = ctypes.WinDLL('gdi32')
    native.CreateCompatibleDC.restype = wintypes.HDC
    native.CreateCompatibleDC.argtypes = [wintypes.HDC]
    native.CreateDIBSection.restype = wintypes.HBITMAP
    native.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                                        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
    width, height = 1200 * step, 850 * step
    target = QRectF(0, 0, width, height)

    def draw():
        info = winprint.BITMAPINFO()
        header = info.bmiHeader
        header.biSize, header.biWidth, header.biHeight = ctypes.sizeof(header), width, -height
        header.biPlanes, header.biBitCount = 1, 32
        bits = ctypes.c_void_p()
        dc = native.CreateCompatibleDC(None)
        bitmap = native.CreateDIBSection(dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        old = gdi.SelectObject(dc, bitmap)
        ctypes.memset(bits, 255, width * height * 4)
        for image, area, clip in print_tiles(store, ref, 1, target, target, 600 * step, mode):
            winprint._draw_qimage_to_dc(gdi, dc, image, area, clip)
        native.GdiFlush()
        result = QImage(ctypes.string_at(bits, width * height * 4), width, height,
                        QImage.Format.Format_RGB32).copy()
        gdi.SelectObject(dc, old)
        gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)
        return result

    try:
        whole = draw()
        assert whole.allGray() == (mode == 'grayscale')
        assert whole != QImage(whole.size(), whole.format())
        monkeypatch.setattr(pdfio, 'PRINT_BAND_PIXELS', band)
        _assert_same(draw(), whole)
    finally:
        store.close_all()
