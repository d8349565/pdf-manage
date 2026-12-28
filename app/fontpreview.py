"""Adapt PDF fonts for MuPDF previews without changing source PDFs."""
from functools import lru_cache
from io import BytesIO
import re
import struct


def cff_identity_map(data, unicode_for_gid=None):
    """Translate OpenType glyph indices to the CIDs expected by FreeType."""
    if not data.startswith(b"OTTO"):
        return None
    from fontTools.ttLib import TTFont, TTLibError
    try:
        with TTFont(BytesIO(data), lazy=True) as font:
            if "CFF " not in font:
                return None
            top = font["CFF "].cff.topDictIndex[0]
            if not hasattr(top, "ROS"):
                return None
            charset = top.charset
            if not charset or charset[0] != ".notdef" or len(charset) > 65536:
                return None
            if any(not name.startswith("cid") or not name[3:].isdigit() for name in charset[1:]):
                return None
            cids = [0, *(int(name[3:]) for name in charset[1:])]
            if any(cid > 65535 for cid in cids) or all(gid == cid for gid, cid in enumerate(cids)):
                return None
            if unicode_for_gid is not None:
                by_gid = {}
                for codepoint, name in (font.getBestCmap() or {}).items():
                    by_gid.setdefault(font.getGlyphID(name), set()).add(codepoint)
                confirmed = False
                for gid, codepoints in by_gid.items():
                    codepoint = unicode_for_gid(gid)
                    if codepoint < 0:
                        continue
                    if codepoint not in codepoints or gid >= len(cids):
                        return None
                    confirmed |= cids[gid] != gid
                if not confirmed:
                    return None
            return struct.pack(f">{len(cids)}H", *cids)
    except (TTLibError, ValueError, KeyError, IndexError, AssertionError, EOFError, struct.error):
        # Unrecognised or damaged fonts retain the normal renderer's behaviour.
        return None


def page_font_maps(page, checked):
    """Return preview-only mappings for explicitly identity-mapped CFF fonts."""
    doc = page.parent
    mappings = []
    for xref, extension, kind, *_ in page.get_fonts(full=True):
        if not xref or xref in checked:
            continue
        checked.add(xref)
        if extension != "otf" or kind != "Type0":
            continue
        if doc.xref_get_key(xref, "Encoding")[1] not in ("/Identity-H", "/Identity-V"):
            continue
        value_kind, value = doc.xref_get_key(xref, "DescendantFonts")
        if value_kind == "xref":
            value = doc.xref_object(int(value.split()[0]))
        match = re.fullmatch(r"\[\s*(\d+)\s+\d+\s+R\s*\]", value)
        if match is None:
            continue
        descendant = int(match[1])
        if (doc.xref_get_key(descendant, "Subtype")[1] != "/CIDFontType0"
                or doc.xref_get_key(descendant, "CIDToGIDMap")[1] != "/Identity"):
            continue
        if doc.xref_get_key(xref, "ToUnicode")[0] != "xref":
            continue
        import pymupdf
        pdf = pymupdf._as_pdf_document(doc)
        font_object = pymupdf.mupdf.pdf_load_object(pdf, xref)
        unicode_ref = pymupdf.mupdf.pdf_dict_gets(font_object, "ToUnicode")
        try:
            cmap = pymupdf.mupdf.pdf_load_embedded_cmap(pdf, unicode_ref)
            mapping = cff_identity_map(doc.extract_font(xref)[3],
                lambda gid: pymupdf.mupdf.pdf_lookup_cmap(cmap, gid))
        except (RuntimeError, pymupdf.mupdf.FzErrorBase):
            continue
        if mapping is not None:
            mappings.append((descendant, mapping))
    return mappings


def apply_font_maps(doc, mappings):
    for descendant, mapping in mappings:
        xref = doc.get_new_xref()
        doc.update_object(xref, "<<>>")
        doc.update_stream(xref, mapping)
        doc.xref_set_key(descendant, "CIDToGIDMap", f"{xref} 0 R")


def _fixed_latin_fonts(page):
    """Find missing simple fonts with equal advances for narrow and wide letters."""
    import pymupdf as p
    m = p.mupdf
    doc = page.parent
    for xref, ext, kind, name, _, encoding in page.get_fonts():
        if not xref or (ext, kind, encoding) != ("n/a", "TrueType", "WinAnsiEncoding"):
            continue
        if doc.xref_get_key(xref, "Encoding") != ("name", "/WinAnsiEncoding"):
            continue
        flag_type, flags = doc.xref_get_key(xref, "FontDescriptor/Flags")
        if flag_type != "int" or int(flags) & (1 | 4):  # FixedPitch or Symbolic
            continue
        font = m.pdf_load_object(p._as_pdf_document(doc), xref)
        first = m.pdf_to_int(m.pdf_dict_gets(font, "FirstChar"))
        last = m.pdf_to_int(m.pdf_dict_gets(font, "LastChar"))
        widths = m.pdf_dict_gets(font, "Widths")
        if not (0 <= first < last <= 255 and m.pdf_array_len(widths) == last - first + 1):
            continue
        # Zero entries are common for unused characters in sparse width tables.
        used = {chr(code): width for code in range(max(first, 32), min(last, 126) + 1)
                if (width := m.pdf_array_get_real(widths, code - first)) > 0}
        if (used.keys().isdisjoint("Iiljt") or used.keys().isdisjoint("MWmw")
                or len(set(used.values())) != 1):
            continue
        yield xref, name, int(flags), next(iter(used.values())), last


@lru_cache(maxsize=8)
def _latin_subset(name, width):
    """Use the exact installed face only when its Latin metrics match the PDF."""
    import pymupdf as p
    from app.systemfonts import installed_font_buffer
    data = installed_font_buffer(name)
    if not data or not data.startswith(b"\x00\x01\x00\x00"):
        return None
    face = p.Font(fontbuffer=data)
    if any(not face.has_glyph(code) or abs(face.glyph_advance(code) * 1000 - width) > 1
           for code in range(32, 127)):
        return None
    # Keep only the printable ASCII glyphs, even for multi-megabyte CJK faces.
    with p.open() as scratch:
        page = scratch.new_page()
        font = page.insert_font(fontname="Latin", fontbuffer=data, set_simple=True)
        page.insert_text((10, 20), "".join(map(chr, range(32, 127))), fontsize=6,
                         fontname="Latin", set_simple=True)
        scratch.subset_fonts()
        return scratch.extract_font(font)[3]


def _set_fixed_font(doc, xref, name, flags, width, last):
    # Descriptors can be shared with proportional fonts. Change a private copy.
    kind, descriptor = doc.xref_get_key(xref, "FontDescriptor")
    if kind == "xref":
        descriptor = doc.xref_object(int(descriptor.split()[0]))
        doc.xref_set_key(xref, "FontDescriptor", descriptor)
    doc.xref_set_key(xref, "FontDescriptor/Flags", str(flags | 1))
    # Without a matching face, let MuPDF use its fixed-pitch substitute.
    try:
        data = _latin_subset(name, width) if last < 127 else None
    except (OSError, RuntimeError, ValueError):
        return  # Keep the fixed-pitch flag even if the local font cannot be read.
    if data:
        stream = doc.get_new_xref()
        doc.update_object(stream, f"<< /Length1 {len(data)} >>")
        doc.update_stream(stream, data)
        doc.xref_set_key(xref, "FontDescriptor/FontFile2", f"{stream} 0 R")


def fixed_font_display(page, source, draw):
    """Build just the reader display list on a private copy. Never export local fonts."""
    import pymupdf as p
    try:
        fixes = list(_fixed_latin_fonts(page))
        if not fixes:
            return None
        # An edited page lives in a one-page draft. Reopen unedited documents
        # from the original bytes instead of serializing the entire document.
        draft = page.parent is not source.doc and page.parent is not source.preview_doc
        data = page.parent.tobytes() if draft else source.data
        with p.open(stream=data, filetype="pdf") as preview:
            if preview.is_encrypted and not preview.authenticate(source.password or ""):
                return None
            if page.parent is source.preview_doc:
                apply_font_maps(preview, page_font_maps(source.doc[page.number], set()))
            for fix in fixes:
                _set_fixed_font(preview, *fix)
            return draw(preview[page.number])
    except (ValueError, RuntimeError, OSError, p.mupdf.FzErrorBase):
        # A damaged resource must not prevent an otherwise readable page opening.
        return None
