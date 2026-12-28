"""Generate sparse CID fonts; never depend on the user's sample or fonts."""
from io import BytesIO
import struct

import pymupdf
import pytest
from fontTools.cffLib import FDArrayIndex, FDSelect, FontDict
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.t2CharStringPen import T2CharStringPen
from PyQt6.QtCore import QRect

from app.fontpreview import cff_identity_map
from app.pdfio import PdfStore, _to_qimage
from app.workspace import PageEdit


def cid_font(cids=(0, 5, 9)):
    names = [".notdef", *(f"cid{cid:05d}" for cid in cids[1:])]
    builder = FontBuilder(1000, isTTF=False)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({ord("甲"): names[1], ord("乙"): names[2]})
    builder.setupHorizontalMetrics({name: (1000, 0) for name in names})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "GeneratedCID", "styleName": "Regular",
                            "psName": "GeneratedCID-Regular"})
    builder.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    builder.setupPost()
    charstrings = {}
    for index, name in enumerate(names):
        pen = T2CharStringPen(1000, None)
        if index:
            pen.moveTo((100, 100))
            pen.lineTo((100 + index * 200, 100))
            pen.lineTo((100 + index * 200, 700))
            pen.lineTo((100, 700))
            pen.closePath()
        charstrings[name] = pen.getCharString()
    builder.setupCFF("GeneratedCID-Regular", {}, charstrings, {})
    top = builder.font["CFF "].cff.topDictIndex[0]
    top.ROS = ("Adobe", "Identity", 0)
    top.CIDCount = max(cids) + 1
    font_dict = FontDict()
    font_dict.Private = top.Private
    top.FDArray = FDArrayIndex()
    top.FDArray.append(font_dict)
    top.FDSelect = FDSelect()
    top.FDSelect.gidArray = [0] * len(names)
    top.CharStrings.fdArray = top.FDArray
    top.CharStrings.fdSelect = top.FDSelect
    for charstring in charstrings.values():
        charstring.fdSelectIndex = 0
    del top.Private
    output = BytesIO()
    builder.font.save(output)
    return output.getvalue()


def cid_pdf(path, *, cids=(0, 5, 9), encrypted=False):
    with pymupdf.open() as doc:
        page = doc.new_page(width=240, height=180)
        xref = page.insert_font(fontname="GeneratedCID", fontbuffer=cid_font(cids))
        page.insert_text((20, 60), "甲乙", fontsize=32, fontname="GeneratedCID")
        descendant = int(doc.xref_get_key(xref, "DescendantFonts")[1].split()[0][1:])
        doc.xref_set_key(descendant, "CIDToGIDMap", "/Identity")
        options = dict(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="reader", owner_pw="owner") if encrypted else {}
        doc.save(path, **options)


def test_sparse_cff_mapping_and_unsupported_fonts():
    assert cff_identity_map(cid_font()) == struct.pack(">3H", 0, 5, 9)
    assert cff_identity_map(cid_font(), lambda gid: {5: ord("甲"), 9: ord("乙")}.get(gid, -1)) is None
    assert cff_identity_map(cid_font(), lambda gid: ord("错")) is None
    assert cff_identity_map(cid_font((0, 1, 2))) is None
    assert cff_identity_map(pymupdf.Font("cjk").buffer) is None
    assert cff_identity_map(b"OTTO damaged font") is None


@pytest.mark.parametrize("encrypted", [False, True])
def test_cff_preview_matches_identity_font_without_changing_source(tmp_path, encrypted):
    source = tmp_path / "sparse.pdf"
    reference = tmp_path / "identity.pdf"
    cid_pdf(source, encrypted=encrypted)
    cid_pdf(reference, cids=(0, 1, 2))
    before = source.read_bytes()
    with pymupdf.open(reference) as doc:
        expected = _to_qimage(doc[0].get_pixmap(alpha=False))
    store = PdfStore()
    try:
        ref = store.load(str(source), "reader" if encrypted else None)[0]
        source_handle = store._source(ref.source_id)
        assert source_handle.preview_doc is None
        assert store.render_qimage(ref, 240) == expected
        preview = source_handle.preview_doc
        assert preview is not None and preview is not source_handle.doc
        xref_count = preview.xref_length()
        assert store.render_qimage(ref, 240) == expected
        assert preview.xref_length() == xref_count
        assert store.search_page(ref, "甲乙")[0]
        snapshot = store.text_snapshot(ref)
        text = "".join(char["c"] for block in snapshot["raw"]["blocks"] if block["type"] == 0
                       for line in block["lines"] for span in line["spans"] for char in span["chars"])
        assert text == "甲乙"
        edited = ref.edited(PageEdit(kind="rect", points=(20, 120, 80, 160)))
        assert store.render_qimage(edited, 240).copy(QRect(0, 0, 240, 100)) == expected.copy(QRect(0, 0, 240, 100))
        region, (x, y), scale = store.render_region(ref, (0, 0, 240, 100), 1)
        assert region == expected.copy(round(x), round(y), region.width(), region.height())
        assert source_handle.data == before
        with pymupdf.open(stream=source_handle.data, filetype="pdf") as original:
            if encrypted:
                original.authenticate("reader")
            xref = original[0].get_fonts()[0][0]
            descendant = int(original.xref_get_key(xref, "DescendantFonts")[1].split()[0][1:])
            assert original.xref_get_key(descendant, "CIDToGIDMap")[1] == "/Identity"
    finally:
        store.close_all()
    assert preview.is_closed
    assert source.read_bytes() == before


def test_explicit_cid_mapping_is_used_without_a_preview_copy(tmp_path):
    source = tmp_path / "mapped.pdf"
    cid_pdf(source)
    with pymupdf.open(source) as doc:
        xref = doc[0].get_fonts()[0][0]
        descendant = int(doc.xref_get_key(xref, "DescendantFonts")[1].split()[0][1:])
        mapping = doc.get_new_xref()
        doc.update_object(mapping, "<<>>")
        doc.update_stream(mapping, struct.pack(">3H", 0, 5, 9))
        doc.xref_set_key(descendant, "CIDToGIDMap", f"{mapping} 0 R")
        data = doc.tobytes()
    source.write_bytes(data)
    store = PdfStore()
    try:
        ref = store.load(str(source))[0]
        with pymupdf.open(source) as doc:
            expected = _to_qimage(doc[0].get_pixmap(alpha=False))
        assert store.render_qimage(ref, 240) == expected
        assert store._source(ref.source_id).preview_doc is None
    finally:
        store.close_all()


def _latin_pdf(path, family, *, proportional=False, encrypted=False, embedded=False):
    with pymupdf.open() as doc:
        page = doc.new_page(width=240, height=100)
        font = page.insert_font(fontname="helv")
        page.insert_text((20, 50), "bi Initial Width (ij-42)", fontname="helv", fontsize=18)
        descriptor = doc.get_new_xref()
        doc.update_object(descriptor, f"""<< /Type /FontDescriptor /FontName /{family}
            /Flags 32 /FontBBox [-550 -300 1200 1000] /Ascent 900 /Descent -250
            /CapHeight 700 /ItalicAngle 0 /StemV 80 >>""")
        widths = [500] * 95
        if proportional:
            widths[ord("i") - 32] = 222
        table = doc.get_new_xref()
        doc.update_object(table, "[" + " ".join(map(str, widths)) + "]")
        doc.xref_set_key(font, "Subtype", "/TrueType")
        doc.xref_set_key(font, "BaseFont", "/" + family)
        doc.xref_set_key(font, "FontDescriptor", f"{descriptor} 0 R")
        doc.xref_set_key(font, "FirstChar", "32")
        doc.xref_set_key(font, "LastChar", "126")
        doc.xref_set_key(font, "Widths", f"{table} 0 R")
        if embedded:
            stream = doc.get_new_xref()
            doc.update_object(stream, "<<>>")
            doc.update_stream(stream, pymupdf.Font("cjk").buffer)
            doc.xref_set_key(descriptor, "FontFile2", f"{stream} 0 R")
        options = dict(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="reader", owner_pw="owner") if encrypted else {}
        doc.save(path, **options)


@pytest.mark.parametrize("family, encrypted", [("SimHei", False), ("UnavailableMonoForPreview", True)])
def test_reader_keeps_uniform_stems_in_missing_fixed_pitch_font(tmp_path, family, encrypted):
    path = tmp_path / "latin.pdf"
    _latin_pdf(path, family, encrypted=encrypted)
    original = path.read_bytes()
    store = PdfStore()
    try:
        ref = store.load(str(path), "reader" if encrypted else None)[0]
        page = store.render_preview(ref, 480)
        # At 2 px/pt each letter occupies 18 pixels. Compare the upright of
        # 'b' with the stem of 'i', excluding the bowl, dot and baseline.
        def ink(start, stop):
            return sum(255 - page.pixelColor(x, 92).red() for x in range(start, stop)) / 255

        b, i = ink(40, 50), ink(58, 76)
        assert min(b, i) > 1 and 0.7 < i / b < 1.4, (b, i)
        detail, _, _ = store.render_region(ref, (0, 0, 240, 70), 2, reader=True)
        assert detail == page.copy(0, 0, 480, 140)
        edited = ref.edited(PageEdit("note", ((20., 75.),), text="Note"))
        assert store.render_preview(edited, 480) == page
        assert store.cached_note_markers(edited)
        assert store.search_page(ref, "Width")[0]
        with store._render_page(ref) as source:
            xref = source.get_fonts()[0][0]
            assert source.parent.xref_get_key(xref, "FontDescriptor/Flags") == ("int", "32")
            assert source.parent.xref_get_key(xref, "FontDescriptor/FontFile2")[0] == "null"
    finally:
        store.close_all()
    assert path.read_bytes() == original


@pytest.mark.parametrize("embedded", [False, True])
def test_reader_preserves_embedded_and_proportional_fonts(tmp_path, embedded):
    path = tmp_path / "preserved.pdf"
    _latin_pdf(path, "SimHei", proportional=not embedded, embedded=embedded)
    store = PdfStore()
    try:
        ref = store.load(str(path))[0]
        with pymupdf.open(path) as doc:
            expected = _to_qimage(doc[0].get_pixmap(matrix=pymupdf.Matrix(2, 2)))
        assert store.render_preview(ref, 480) == expected
    finally:
        store.close_all()
