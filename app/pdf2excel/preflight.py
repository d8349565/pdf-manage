"""Identify scan candidates in the exact workspace pages selected for Excel."""
from app.i18n import tr
from app.ocr.page_detector import has_effective_text, has_large_image_area
from app.output import check_cancel


def is_blank_raster(page):
    """A white scanned separator has no body to recognize or extract."""
    import pymupdf

    scale = min(1, 384 / max(page.rect.width, page.rect.height))
    gray = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale),
                           colorspace=pymupdf.csGRAY, annots=False)
    return min(gray.samples, default=255) >= 235


def needs_scan_text(page):
    if not has_large_image_area(page) or has_effective_text(page, image_dominant=True):
        return False
    # External OCR may be short, but a lone hidden page number is not a text layer.
    hidden = [chr(char[0]) for span in page.get_texttrace()
              if span['type'] == 3 or span['opacity'] == 0 for char in span['chars']]
    if sum(char.isalpha() for char in hidden) >= 2 or sum(char.isalnum() for char in hidden) >= 8:
        return False
    return not is_blank_raster(page)


def scan_pages(store, pages, progress, cancel):
    store.require_operation(pages, 'copy')
    candidates = []
    for index, ref in enumerate(pages):
        check_cancel(cancel)
        progress(index, len(pages), tr('正在检查扫描页 · {p0}/{p1}',
                                      p0=index + 1, p1=len(pages)))
        with store._render_page(ref, cancel) as page:
            if needs_scan_text(page):
                candidates.append(index)
    check_cancel(cancel)
    return candidates
