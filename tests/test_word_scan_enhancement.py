"""Enhanced Word checks made from local, invented pages and measurements."""

from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pymupdf as p
import pytest

from app.documentlayout import prepare_export_page
from app.ocr import word_scan
from app.ocr.contracts import OCRLine
from app.ocr.word_export import W, convert_ocr_pdf_to_docx
from app.output import OperationCancelled


NS = {'w': W}
ROWS = (('Item', 'Code', 'Cost'), ('Tape', 'A17', '18.50'), ('Clips', 'A23', '18.50'), ('Tray', 'B12', ''))
X = (12, 106, 206, 310)
Y = (12, 42, 72, 102, 132)
IMAGE = p.Rect(35, 105, 357, 249)


def make_pdf(path, *, weak=False, merge=False, known=0, compact=False):
    fields = []
    expected = [list(row) for row in ROWS]
    ys = (12, 29, 46, 63, 80) if compact else Y
    if compact:
        expected[1][1] = '6'
    with p.open() as paper, p.open() as source:
        scan = paper.new_page(width=IMAGE.width, height=IMAGE.height)
        for y in (ys[0], ys[1], ys[-1]) if weak else ys:
            scan.draw_line((X[0], y), (X[-1], y), width=1)
        if not weak:
            for col, x in enumerate(X):
                scan.draw_line((x, ys[1] if merge and col in (1, 2) else ys[0]), (x, ys[-1]), width=1)
        if merge:
            expected[0] = ['Supply ledger']
        for row, values in enumerate(expected):
            for col, text in enumerate(values):
                if text:
                    scan.insert_text((X[col] + 10, ys[row] + (13 if compact else 21)), text, fontsize=13)
        page = source.new_page(width=390, height=560)
        page.insert_image(IMAGE, stream=scan.get_pixmap(dpi=216, alpha=False).tobytes('png'))
        for index, word in enumerate(scan.get_text('words')):
            if index < known:
                page.insert_text((word[0] + IMAGE.x0, word[3] - 13 * .299 + IMAGE.y0), word[4], fontsize=13, render_mode=3)
        for span in scan.get_texttrace():
            fields.append((p.Rect(span['bbox']) + (IMAGE.x0, IMAGE.y0, IMAGE.x0, IMAGE.y0),
                           ''.join(chr(char[0]) for char in span['chars'])))
        page.insert_text((35, 510), 'Electronic folio 8', fontsize=13)
        source.save(path)
    return fields, expected


def recognition_from_fields(monkeypatch, fields, *, during_ocr=None, amount_score=.99):
    """Stub the external recognizer, using the production crop and mapping."""
    calls = []
    render = word_scan._recognition_image

    def track(*args):
        image, pix, scale = render(*args)
        calls.append((p.Rect(args[1]), p.Matrix(scale, 0, 0, scale, -pix.x, -pix.y)))
        return image, pix, scale

    class Engine:
        def __init__(self, *_args):
            self.closed = False

        def recognize(self, image, page_index, *, word_boxes, stabilize_numeric):
            assert Path(image).is_file() and not word_boxes
            if during_ocr:
                during_ocr()
            crop, matrix = calls[-1]
            result = []
            for bounds, text in fields:
                if crop.contains(bounds):
                    box = bounds * matrix
                    polygon = tuple(value for point in (box.tl, box.tr, box.br, box.bl) for value in point)
                    score = amount_score if text == '18.50' else .99
                    result.append(OCRLine(text, tuple(box), polygon, score, page_index))
            return result

        def close(self):
            self.closed = True

    monkeypatch.setattr(word_scan, '_recognition_image', track)
    monkeypatch.setattr(word_scan, 'validate_runtime', lambda *args, **kwargs: (Path('.'), {}))
    monkeypatch.setattr(word_scan, 'OCREngine', Engine)
    return calls


def read_docx(path):
    with ZipFile(path) as archive:
        xml = ET.fromstring(archive.read('word/document.xml'))
    text = lambda node: ''.join(part.text or '' for part in node.findall('.//w:t', NS))
    tables = [[[text(cell) for cell in row.findall('w:tc', NS)] for row in table.findall('w:tr', NS)]
              for table in xml.findall('.//w:tbl', NS)]
    return xml, text(xml), tables


def export(source, target, *, cancelled=lambda: False, **options):
    return convert_ocr_pdf_to_docx(source, target, options.pop('overwrite', False), lambda *_: None,
                                   cancelled, preserve_layout=True, **options)


@pytest.mark.parametrize('weak,merge,known', [(False, True, 0), (True, False, 0), (False, False, 4)])
def test_mixed_page_only_enhanced_path_fills_native_cells(tmp_path, monkeypatch, weak, merge, known):
    source, off, on = (tmp_path / name for name in ('mixed.pdf', 'off.docx', 'on.docx'))
    fields, expected = make_pdf(source, weak=weak, merge=merge, known=known)
    before = sha256(source.read_bytes()).digest()
    calls = recognition_from_fields(monkeypatch, fields)
    assert export(source, off)[0] == 'success'
    assert '18.50' not in read_docx(off)[1]
    assert not calls
    assert export(source, on, enhance_scan=True)[0] == 'success'
    xml, text, tables = read_docx(on)
    assert tables == [expected]
    assert text.count('18.50') == 2 and text.count('Electronic folio 8') == 1
    assert sha256(source.read_bytes()).digest() == before
    assert len(calls) == 1 and IMAGE.contains(calls[0][0])
    if merge:
        assert xml.find('.//w:gridSpan', NS).attrib[f'{{{W}}}val'] == '3'


@pytest.mark.parametrize('score', [.49, .64])
def test_conflicting_amount_keeps_original_table_image(tmp_path, monkeypatch, score):
    source, target = tmp_path / 'amount.pdf', tmp_path / 'amount.docx'
    fields, _ = make_pdf(source)
    recognition_from_fields(monkeypatch, fields, amount_score=score)
    status, message, _ = export(source, target, enhance_scan=True)
    assert status == 'success' and '待核对' in message
    xml, text, tables = read_docx(target)
    assert not tables and '18.50' not in text
    assert 'Electronic folio 8' in text and xml.find('.//w:drawing', NS) is not None


def test_complete_layer_and_electronic_page_do_not_start_ocr(tmp_path, monkeypatch):
    scanned, electronic = (tmp_path / name for name in ('covered.pdf', 'electronic.pdf'))
    make_pdf(scanned, known=100)
    with p.open() as doc:
        page = doc.new_page(width=390, height=560)
        page.insert_text((35, 55), 'Selectable electronic paragraph', fontsize=15)
        decoration = p.Pixmap(p.csRGB, p.IRect(0, 0, 20, 17), False)
        decoration.clear_with(128)
        page.insert_image((35, 100, 55, 117), stream=decoration.tobytes('png'))
        doc.save(electronic)
    calls = recognition_from_fields(monkeypatch, ())
    for source in (scanned, electronic):
        target = source.with_suffix('.docx')
        assert export(source, target, enhance_scan=True)[0] == 'success'
        _, text, tables = read_docx(target)
        if source == scanned:
            assert tables == [[list(row) for row in ROWS]]
        else:
            assert 'Selectable electronic paragraph' in text
    assert not calls


def test_compact_weak_grid_keeps_narrow_digit_and_blank_final_cell(tmp_path, monkeypatch):
    source, target = (tmp_path / name for name in ('compact.pdf', 'compact.docx'))
    fields, expected = make_pdf(source, weak=True, compact=True)
    recognition_from_fields(monkeypatch, fields)
    assert export(source, target, enhance_scan=True)[0] == 'success'
    _, _, tables = read_docx(target)
    assert tables == [expected]


@pytest.mark.parametrize('turn', [90, 180, 270])
def test_enhanced_image_only_scan_orients_before_measuring_crops(tmp_path, monkeypatch, turn):
    source, target = tmp_path / 'turned.pdf', tmp_path / 'upright.docx'
    with p.open() as paper, p.open() as doc:
        upright = paper.new_page(width=320, height=400)
        upright.insert_text((40, 86), 'Reference 210', fontsize=14)
        field = p.Rect(upright.get_texttrace()[0]['bbox'])
        w, h = (400, 320) if turn != 180 else (320, 400)
        page = doc.new_page(width=w, height=h)
        page.insert_image(page.rect, stream=upright.get_pixmap(dpi=180).tobytes('png'), rotate=turn)
        doc.save(source)
    before = source.read_bytes()
    calls = recognition_from_fields(monkeypatch, [(field, 'Reference 210')])
    probes = []
    monkeypatch.setattr(word_scan.OCREngine, 'supports_turn', True, raising=False)
    monkeypatch.setattr(word_scan.OCREngine, 'page_turn',
                        lambda self, path: probes.append(path.is_file()) or turn, raising=False)
    assert export(source, target, enhance_scan=True)[0] == 'success'
    xml, text, _ = read_docx(target)
    assert probes == [True] and len(calls) == 1 and text.count('Reference 210') == 1
    size = xml.find('.//w:pgSz', NS)
    assert [int(size.get(f'{{{W}}}{key}')) for key in ('w', 'h')] == [6400, 8000]
    assert source.read_bytes() == before


def test_narrow_digit_without_horizontal_peers_keeps_its_orientation():
    box = p.Rect(50, 25, 56, 37)
    line = OCRLine('6', tuple(box), (50, 25, 56, 25, 56, 37, 50, 37), .99, 0)
    assert word_scan._horizontal_digits([(line, box)]) == set()


def test_cross_cell_field_keeps_local_picture_and_other_text(tmp_path, monkeypatch):
    source, target = tmp_path / 'ambiguous.pdf', tmp_path / 'ambiguous.docx'
    fields, _ = make_pdf(source)
    fields[4:6] = [(fields[4][0] | fields[5][0], 'A17 18.50')]
    recognition_from_fields(monkeypatch, fields)
    state, message, _ = export(source, target, enhance_scan=True)
    assert state == 'success' and '原 PDF 第 1 页有表格' in message
    xml, text, tables = read_docx(target)
    assert text == 'Electronic folio 8' and not tables
    assert xml.find('.//w:drawing', NS) is not None


def test_wrapped_scan_lines_share_one_editable_paragraph(tmp_path, monkeypatch):
    source, target = tmp_path / 'wrapped.pdf', tmp_path / 'wrapped.docx'
    sentences = ('The storage bins were counted at the end of the shift',
                 'and recorded in the shared inventory log.')
    fields = []
    with p.open() as paper, p.open() as document:
        scan = paper.new_page(width=400, height=200)
        for row, text in enumerate(sentences):
            scan.insert_text((30, 80 + row * 15), text, fontsize=12)
        for span, text in zip(scan.get_texttrace(), sentences):
            fields.append((p.Rect(span['bbox']), text))
        page = document.new_page(width=400, height=400)
        page.insert_image((0, 0, 400, 200), stream=scan.get_pixmap(dpi=216).tobytes('png'))
        page.insert_text((35, 380), 'Independent page number', fontsize=13)
        document.save(source)
    recognition_from_fields(monkeypatch, fields)
    assert export(source, target, enhance_scan=True)[0] == 'success'
    xml, _, _ = read_docx(target)
    paragraphs = [node for node in xml.findall('.//w:p', NS) if node.find('.//w:br', NS) is not None]
    assert any([part.text for part in node.findall('.//w:t', NS)] == list(sentences) for node in paragraphs)


def test_short_scanned_columns_keep_their_own_paragraphs_and_reading_order(tmp_path, monkeypatch):
    source, target = (tmp_path / name for name in ('columns.pdf', 'columns.docx'))
    columns = [
        [('Left section one', 'The boxes were counted at the close of day', 'and placed back into the storage area.'),
         ('Left section two', 'All empty shelves were marked for the team', 'and each location was carefully recorded.')],
        [('Right section one', 'The labels were checked before the delivery', 'and sorted into a new stack for the team.'),
         ('Right section two', 'Some clips were left on the long central table', 'while the remaining stock was transferred.')],
    ]
    fields = []
    with p.open() as paper, p.open() as document:
        scan = paper.new_page(width=575, height=275)
        for column, sections in enumerate(columns):
            for block, (title, first, second) in enumerate(sections):
                x, y = (25, 310)[column], 35 + 100 * block
                scan.insert_text((x, y), title, fontsize=15, fontname='hebo')
                scan.insert_text((x, y + 25), first, fontsize=11)
                scan.insert_text((x, y + 42), second, fontsize=11)
        for span in scan.get_texttrace():
            fields.append((p.Rect(span['bbox']), ''.join(chr(char[0]) for char in span['chars'])))
        page = document.new_page(width=575, height=340)
        page.insert_image((0, 0, 575, 275), stream=scan.get_pixmap(dpi=216).tobytes('png'))
        page.insert_text((25, 315), 'Electronic folio 8', fontsize=10)
        document.save(source)
    recognition_from_fields(monkeypatch, fields)
    assert export(source, target, enhance_scan=True)[0] == 'success'
    xml, text, tables = read_docx(target)
    assert not tables and text.index('Left section two') < text.index('Right section one')
    paragraphs = [[t.text for t in node.findall('.//w:t', NS)] for node in xml.findall('.//w:p', NS)]
    for sections in columns:
        for _, first, second in sections:
            assert any(first in runs and second in runs for runs in paragraphs)


@pytest.mark.parametrize('row_step', [24, 38])
def test_scanned_form_frame_and_parallel_lists_do_not_make_a_table(tmp_path, monkeypatch, row_step):
    source, target = tmp_path / 'parallel.pdf', tmp_path / 'parallel.docx'
    fields = []
    with p.open() as paper, p.open() as document:
        scan = paper.new_page(width=400, height=200)
        scan.draw_rect((22, 30, 378, 170))
        for column, prefix in enumerate(('Inspect', 'Verify')):
            for row, label in enumerate(('Cable', 'Socket', 'Switch')):
                scan.insert_text((40 + 185 * column, 62 + row * row_step), f'[ ] {prefix} {label}', fontsize=11)
        for span in scan.get_texttrace():
            fields.append((p.Rect(span['bbox']), ''.join(chr(char[0]) for char in span['chars'])))
        page = document.new_page(width=400, height=300)
        page.insert_image((0, 0, 400, 200), stream=scan.get_pixmap(dpi=216).tobytes('png'))
        page.insert_text((35, 280), 'Checklist folio', fontsize=13)
        document.save(source)
    recognition_from_fields(monkeypatch, fields)
    assert export(source, target, enhance_scan=True)[0] == 'success'
    _, text, tables = read_docx(target)
    assert not tables and all(label in text for _, label in fields)
    if row_step == 24:
        assert text.index('Inspect Switch') < text.index('Verify Cable')


@pytest.mark.parametrize('rotation', [0, 90, 180, 270])
def test_crop_transform_round_trip_with_offset_and_page_rotation(rotation):
    with p.open() as doc:
        page = doc.new_page(width=460, height=580)
        page.set_cropbox((29, 53, 375, 489))
        page.set_rotation(rotation)
        input_size = p.Rect(0, 0, page.cropbox.width, page.cropbox.height)
        expected = page.rotation_matrix
        assert prepare_export_page(page) == expected
        area = p.Rect(41.2, 30.7, page.rect.width - 53.1, page.rect.height - 66.9)
        scale = 200 / 72
        pix = page.get_pixmap(matrix=p.Matrix(scale, scale), clip=area)
        transform = word_scan.CropTransform((pix.x, pix.y), scale, expected)
        for corner in (area.tl, area.tr, area.bl, area.br):
            pixel = p.Point(round(corner.x * scale) - pix.x, round(corner.y * scale) - pix.y)
            source_point = pixel * transform.pixels_to_source
            assert input_size.contains(source_point)
            assert abs(source_point - corner * ~expected) <= 1 / scale


@pytest.mark.parametrize('rotation', [0, 90, 180, 270])
def test_positioned_table_survives_a_rotated_cropped_source(tmp_path, monkeypatch, rotation):
    base, source, target = (tmp_path / name for name in ('base.pdf', 'cropped.pdf', 'cropped.docx'))
    fields, expected = make_pdf(base)
    width, height = (560, 390) if rotation in (90, 270) else (390, 560)
    with p.open(base) as previous, p.open() as pdf:
        page = pdf.new_page(width=width + 50, height=height + 65)
        visible = p.Rect(21, 35, 21 + width, 35 + height)
        page.show_pdf_page(visible, previous, 0, rotate=rotation)
        page.set_cropbox(visible)
        page.set_rotation(rotation)
        pdf.save(source)
    recognition_from_fields(monkeypatch, fields)
    assert export(source, target, enhance_scan=True)[0] == 'success'
    _, text, tables = read_docx(target)
    assert tables == [expected] and text.count('Electronic folio 8') == 1


@pytest.mark.parametrize('failure', ['cancel', 'target changed', 'runtime missing'])
def test_enhanced_scan_protects_source_and_target(tmp_path, monkeypatch, failure):
    source, target = tmp_path / 'input.pdf', tmp_path / 'output.docx'
    fields, _ = make_pdf(source)
    before = source.read_bytes()
    if failure == 'runtime missing':
        with pytest.raises(ValueError, match='安装 OCR 包'):
            export(source, target, enhance_scan=True, runtime_dir=tmp_path / 'unavailable')
        assert not target.exists()
    else:
        target.write_bytes(b'previous')
        cancelled = False

        def during_ocr():
            nonlocal cancelled
            if failure == 'cancel':
                cancelled = True
            else:
                target.write_bytes(b'changed outside conversion')

        recognition_from_fields(monkeypatch, fields, during_ocr=during_ocr)
        with pytest.raises(OperationCancelled if failure == 'cancel' else OSError):
            export(source, target, enhance_scan=True, overwrite=True, cancelled=lambda: cancelled)
        assert target.read_bytes() == (b'previous' if failure == 'cancel' else b'changed outside conversion')
    assert source.read_bytes() == before
    assert not list(tmp_path.glob('.zhixu-ocr-word-*'))


@pytest.fixture(scope='session')
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_enhanced_option_is_visible_only_for_preserved_layout(qapp):
    from PyQt6.QtCore import QCoreApplication, QEvent
    from app.wordui import WordConverterWindow

    window = WordConverterWindow(direction='pdf_to_word')
    try:
        window.show()
        window.advanced.setChecked(True)
        qapp.processEvents()
        assert not window.enhance_scan.isVisible()
        window.pdf_mode.setCurrentIndex(window.pdf_mode.findData('layout'))
        assert window.enhance_scan.isVisible() and not window.enhance_scan.isChecked()
        window.enhance_scan.setChecked(True)
        window.pdf_mode.setCurrentIndex(window.pdf_mode.findData('word'))
        assert not window.enhance_scan.isVisible()
        window.switch_direction('word_to_pdf')
        assert not window.enhance_scan.isVisible()
    finally:
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
