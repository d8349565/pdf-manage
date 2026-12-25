"""Fit invisible search text to OCR quadrilaterals, in unrotated page coordinates."""
from io import BytesIO
from itertools import chain, pairwise
import hashlib
import math
import re
import unicodedata

import pymupdf as p

from app.ocr.contracts import OCRError


_COMPACT_FRAGMENT = re.compile(r'[A-Za-z0-9._+/%-]+')


def _small_fragment_gap(line, following):
    if (following is None or not line.word_box or following.word_box is not True
            or line.page_index != following.page_index
            or not _COMPACT_FRAGMENT.fullmatch(line.text) or not _COMPACT_FRAGMENT.fullmatch(following.text)):
        return 0.0
    left, top, right, bottom = line.bbox
    next_left, next_top, next_right, next_bottom = following.bbox
    if abs(top - next_top) >= 2 or abs(bottom - next_bottom) >= 2:
        return 0.0
    advance = min((right - left) / len(line.text), (next_right - next_left) / len(following.text))
    gap = next_left - right
    return gap if 0 < gap <= advance / 2 else 0.0


def _search_font(page, texts, font):
    """Embed only character codes and advances for lines outside the CJK font."""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.ttLib.tables._g_l_y_f import Glyph

    chars = sorted(set(chain.from_iterable(texts)))
    tag = hashlib.sha256(''.join(chars).encode('utf-8')).hexdigest()[:16]
    name = 'ZhiXuOCRExtra' + tag
    # Invisible OCR needs one distinct, searchable glyph per character, no outlines.
    codes = {char: f'{i:04x}' for i, char in enumerate(chars, 1)}
    cmap = {ord(char): 'g' + code for char, code in codes.items()}
    glyphs = ['.notdef', *cmap.values()]
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(glyphs)
    builder.setupCharacterMap(cmap)
    builder.setupGlyf({key: Glyph() for key in glyphs})
    # Match the usual advances. A variation selector must not open a gap in a word.
    widths = {c: 0 if unicodedata.category(c) in ('Mn', 'Me', 'Cf')
              else round(1000 * font.glyph_advance(ord(c))) or 1000 for c in chars}
    metrics = {cmap[ord(c)]: (widths[c], 0) for c in chars}
    builder.setupHorizontalMetrics({'.notdef': (1000, 0), **metrics})
    builder.setupHorizontalHeader(ascent=850, descent=-150)
    builder.setupNameTable({'familyName': name, 'styleName': 'Regular', 'psName': name})
    builder.setupOS2(sTypoAscender=850, sTypoDescender=-150, usWinAscent=850, usWinDescent=150)
    builder.setupPost()
    data = BytesIO()
    builder.save(data)
    xref = page.insert_font(fontname=name, fontbuffer=data.getvalue())
    if ord(chars[-1]) > 0xffff:
        # MuPDF emits raw supplementary code points here. PDF ToUnicode needs
        # UTF-16BE surrogate pairs, including when several such characters adjoin.
        doc = page.parent
        ref = int(doc.xref_get_key(xref, 'ToUnicode')[1].split()[0])
        header, separator, _ = doc.xref_stream(ref).partition(b'endcodespacerange')
        if not separator:
            raise OCRError('无法生成搜索文字的字符映射，该页未写入。')
        entries = [f'<{codes[c]}> <{c.encode("utf-16-be").hex()}>' for c in chars]
        blocks = []
        for i in range(0, len(entries), 100):
            batch = entries[i:i + 100]
            blocks.extend([f'{len(batch)} beginbfchar', *batch, 'endbfchar'])
        doc.update_stream(ref, header + b'endcodespacerange\n' + '\n'.join(blocks).encode('ascii')
                          + b'\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n')
    return name, codes, widths


def add_text_layer(page, lines, pixmap, dpi=200, *, protect_existing=True, horizontal_lines=()):
    font = p.Font('cjk')
    lines = tuple(lines)
    texts = {line.text for line in lines if line.text.strip()}
    fallback = {text for text in texts if any(c == '\ufffd' or not font.has_glyph(ord(c)) for c in text)}
    if len(texts) > len(fallback):
        page.insert_font(fontname='ZhiXuOCR', fontbuffer=font.buffer)
    if fallback:
        extra_name, codes, widths = _search_font(page, fallback, font)
    shape = page.new_shape()
    inverse = p.Matrix(72 / dpi, 72 / dpi) * page.derotation_matrix
    existing = [p.Rect(w[:4]) for w in page.get_text('words')] if protect_existing else []
    written = []
    for line, following in pairwise(chain(lines, (None,))):
        if not line.text.strip():
            continue
        if (len(line.polygon) != 8 or not all(math.isfinite(v) for v in line.polygon)
                or '\n' in line.text or '\r' in line.text
                or type(line.word_box) is not bool
                or not math.isfinite(line.confidence) or not 0 <= line.confidence <= 1):
            raise OCRError('识别结果含无效文字或坐标，该页未写入。')
        points = [p.Point(line.polygon[i] + pixmap.x, line.polygon[i + 1] + pixmap.y) * inverse
                  for i in range(0, 8, 2)]
        tl, tr, br, bl = points
        # RapidOCR rotates tall text crops 90 degrees counterclockwise before recognition.
        # Restore that reading direction for scans whose pixels, rather than /Rotate, are rotated.
        # Word boxes already follow the reading direction; a narrow digit is not a rotated crop.
        if not line.word_box and line not in horizontal_lines and abs(bl - tl) >= abs(tr - tl) * 1.5:
            tl, tr, br, bl = tr, br, bl, tl
        area = p.Quad(tl, tr, bl, br).rect
        bounds = page.rect * page.derotation_matrix
        # Raster bounds round outward to whole pixels; PDF page sizes do not.
        tolerance = 72 / dpi + 1e-4
        if area.is_empty or not (bounds + (-tolerance, -tolerance, tolerance, tolerance)).contains(area):
            raise OCRError('识别框超出页面，该页未写入。')
        if not bounds.contains(area):
            tl, tr, br, bl = (p.Point(min(bounds.x1, max(bounds.x0, point.x)),
                                      min(bounds.y1, max(bounds.y0, point.y)))
                              for point in (tl, tr, br, bl))
            area = p.Quad(tl, tr, bl, br).rect
            if area.is_empty:
                raise OCRError('识别框超出页面，该页未写入。')
        if protect_existing and any((area & word).get_area() >= min(area.get_area(), word.get_area()) * .6
                                    for word in existing):
            continue
        # Per-character OCR boxes have small gaps the PDF reader can interpret
        # as spaces inside amounts or IDs. Extend only the adjacent advance.
        gap = _small_fragment_gap(line, following)
        if gap:
            extension = p.Point(gap * inverse.a, gap * inverse.b)
            gap_area = p.Quad(tr, tr + extension, br, br + extension).rect
            if bounds.contains(gap_area) and not any(gap_area.intersects(word) for word in existing):
                tr += extension
                br += extension
                area = p.Quad(tl, tr, bl, br).rect
        if line.text in fallback:
            # Pass the font's glyph IDs directly, without a Unicode-sized lookup table.
            text = '[<' + ''.join(codes[c] for c in line.text) + '>]'
            width = sum(widths[c] for c in line.text) / 1000
            fontname, ascent, descent = extra_name, .85, -.15
        else:
            text, fontname = line.text, 'ZhiXuOCR'
            width = font.text_length(text, fontsize=1)
            ascent, descent = font.ascender, font.descender
        if width <= 0:
            # A standalone zero-width mark has no searchable area of its own.
            continue
        horizontal = (tr - tl) / width
        vertical = (bl - tl) / (ascent - descent)
        # morph uses PDF's upward Y axis; page/OCR points use downward Y.
        matrix = p.Matrix(horizontal.x, -horizontal.y, -vertical.x, vertical.y, 0, 0)
        if abs(matrix.a * matrix.d - matrix.b * matrix.c) < 1e-6:
            raise OCRError('识别框无法映射到文字层，该页未写入。')
        origin = tl + vertical * ascent
        shape.insert_text(origin, text, fontname=fontname, fontsize=1,
                          morph=(origin, matrix), render_mode=3)
        written.append((line.text, area))
    if written:
        shape.commit()
    return written
