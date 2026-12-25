"""Conservative heuristic; also protect existing text in partially scanned pages."""


def has_large_image_area(page):
    """Spot a dominant raster, including scans stored as several image strips."""
    from math import ceil
    from pymupdf import Rect

    bounds = page.rect * page.derotation_matrix
    half = bounds.get_area() * .5
    if not half:
        return False
    tiles = []
    area = 0.0
    for item in page.get_image_info():
        tile = bounds & Rect(item['bbox'])
        occupied = tile.get_area()
        if occupied >= half:
            return True
        if occupied:
            tiles.append(tile)
            area += occupied
    if area < half:
        return False

    # Measure the approximate union on a small grid; overlapping graphics or
    # repeated placements of the same image must not count twice.
    size = 32
    rows = [0] * size
    for tile in tiles:
        left = ceil((tile.x0 - bounds.x0) * size / bounds.width - .5)
        right = ceil((tile.x1 - bounds.x0) * size / bounds.width - .5)
        top = ceil((tile.y0 - bounds.y0) * size / bounds.height - .5)
        bottom = ceil((tile.y1 - bounds.y0) * size / bounds.height - .5)
        mask = ((1 << (right - left)) - 1) << left
        for y in range(top, bottom):
            rows[y] |= mask
    return sum(row.bit_count() for row in rows) >= size * size // 2


def has_effective_text(page, *, image_dominant=None):
    text = page.get_text().strip()
    if not any(c.isalnum() for c in text):
        return False
    if image_dominant is None:
        image_dominant = has_large_image_area(page)
    if not image_dominant:
        return True
    area = page.rect.width * page.rect.height
    # A short page produced by this feature is already a complete, validated OCR layer.
    # Do not run it again merely because it falls below the mixed-page text threshold.
    if any(font[4] == 'ZhiXuOCR' or font[4].startswith('ZhiXuOCRExtra') for font in page.get_fonts()):
        if any(span['type'] == 3 and any(chr(char[0]).isalnum() for char in span['chars'])
               for span in page.get_texttrace()):
            return True
    words = page.get_text('words')
    coverage = sum(max(0, w[2] - w[0]) * max(0, w[3] - w[1]) for w in words)
    # ponytail: headers alone are insufficient; real samples may refine this heuristic.
    return sum(c.isalnum() for c in text) >= 80 and coverage >= area * .01
