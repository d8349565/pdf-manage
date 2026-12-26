import os
from pathlib import Path
from threading import get_ident
from time import monotonic, sleep

import openpyxl
import pymupdf
import pytest
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from app.exportdialogs import ExcelExportDialog
from app.pdf2excel.preflight import needs_scan_text
from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp):
    win = MainWindow()
    win.show()
    qapp.processEvents()
    yield win
    worker = getattr(win, '_conv_thread', None)
    if worker is not None:
        worker.cancel()
        assert worker.wait(10000)
        qapp.processEvents()
    win.ws.reset()
    win.store.close_all()
    win.close()


def make_scans(path, kinds):
    with pymupdf.open() as artwork, pymupdf.open() as doc:
        table = artwork.new_page(width=480, height=360)
        for x in (50, 240, 430):
            table.draw_line((x, 60), (x, 270), width=1.5)
        for y in (60, 130, 200, 270):
            table.draw_line((50, y), (430, y), width=1.5)
        for row, values in enumerate((('Item', 'Amount'), ('Apples', '123'), ('Oranges', '456'))):
            for col, value in enumerate(values):
                table.insert_text((68 + col * 190, 108 + row * 70), value, fontsize=25)
        raster = table.get_pixmap(dpi=160)
        for kind in kinds:
            page = doc.new_page(width=480, height=360)
            if kind in ('scan', 'external', 'header', 'hidden-number'):
                page.insert_image(page.rect, pixmap=raster)
            if kind == 'external':
                page.insert_text((68, 108), 'Item', render_mode=3)
            elif kind == 'hidden-number':
                page.insert_text((30, 23), '1', render_mode=3)
            elif kind == 'header':
                page.insert_text((30, 23), 'Page 4')
            elif kind == 'electronic':
                page.show_pdf_page(page.rect, artwork, 0)
            elif kind == 'small-image':
                page.insert_image(pymupdf.Rect(40, 40, 130, 110), pixmap=raster)
            elif kind == 'tiled':
                for x in (0, 240):
                    for y in (0, 180):
                        tile = pymupdf.Rect(x, y, x + 240, y + 180)
                        page.insert_image(tile, pixmap=table.get_pixmap(clip=tile))
                page.insert_text((30, 23), 'Page 4')
            elif kind == 'overlap':
                for _ in range(4):
                    page.insert_image(pymupdf.Rect(0, 0, 240, 180), pixmap=raster)
            elif kind == 'white-raster':
                pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 10, 10), 0)
                pix.clear_with(255)
                page.insert_image(page.rect, pixmap=pix)
        doc.save(path)


def wait_for_export(window, timeout=10):
    deadline = monotonic() + timeout
    while getattr(window, '_conv_thread', None) is not None and monotonic() < deadline:
        QApplication.processEvents()
        sleep(.003)
    assert getattr(window, '_conv_thread', None) is None


def choose_scan_action(monkeypatch, label, events):
    def choose(box):
        assert box.windowTitle() == '发现扫描页'
        events.append(box.text())
        if isinstance(label, QMessageBox.StandardButton):
            button = box.button(label)
            assert button is not None
        else:
            button = next(b for b in box.buttons() if b.text() == label)
        monkeypatch.setattr(QMessageBox, 'clickedButton', lambda self: button)
        return 0

    monkeypatch.setattr(QMessageBox, 'exec', choose)


def test_scan_candidates_include_tiled_scans_but_ignore_blank_images_and_existing_ocr(tmp_path):
    path = tmp_path / 'examples.pdf'
    make_scans(path, ('electronic', 'scan', 'external', 'blank', 'small-image', 'white-raster',
                      'header', 'tiled', 'overlap', 'hidden-number'))
    with pymupdf.open(path) as doc:
        doc[1].set_rotation(90)
        doc[7].set_rotation(270)
        assert [needs_scan_text(page) for page in doc] == [False, True, False, False, False, False, True, True, False, True]


@pytest.mark.parametrize('from_menu', [False, True])
def test_mixed_reordered_selection_warns_before_save_and_skip_keeps_mode(window, tmp_path, monkeypatch, from_menu):
    from app.pdf2excel import converter, preflight
    from app.pdf2excel.models import ConversionResult
    from app.pdf2excel.quality import assess_conversion

    source, output = tmp_path / 'mixed.pdf', tmp_path / 'out.xlsx'
    make_scans(source, ('scan', 'electronic', 'scan'))
    assert window._load_one(str(source))
    window.ws.move_page(0, 2)
    window._ensure_tools()
    settings = window.excel_options
    if from_menu:
        settings.range_mode.setChecked(True)
        settings.range.setText('1-2')
        monkeypatch.setattr(ExcelExportDialog, 'exec', lambda self: QDialog.DialogCode.Accepted)
    else:
        window.ws.set_selection([0, 1])
        settings.selected.setChecked(True)
    settings.content.setCurrentIndex(settings.content.findData('tables'))
    events, tested = [], []
    ui_thread = get_ident()
    detect = preflight.needs_scan_text

    def observed(page):
        assert get_ident() != ui_thread
        tested.append(page.number)
        return detect(page)

    def save(*args, **kwargs):
        events.append('save')
        return str(output), ''

    def convert(path, dest, **kwargs):
        events.append(kwargs['content_mode'])
        with pymupdf.open(path) as snapshot:
            assert len(snapshot) == 2 and 'Apples' in snapshot[0].get_text()
        result = ConversionResult([], 2, 0, 0, [])
        return result, assess_conversion(result)

    monkeypatch.setattr(preflight, 'needs_scan_text', observed)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', save)
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: events.append(args[-1]))
    monkeypatch.setattr(converter, 'convert_pdf_to_excel', convert)
    choose_scan_action(monkeypatch, '忽略并直接转换', events)
    window.convert_to_excel(choose_settings=from_menu)
    wait_for_export(window)
    assert tested == [1, 2]
    assert events[:3] == ['所选 2 页中有 1 页可能是扫描件。', 'save', 'tables']


def test_cancel_scan_notice_does_not_open_save_dialog(window, tmp_path, monkeypatch):
    source = tmp_path / 'scan.pdf'
    make_scans(source, ('scan',))
    assert window._load_one(str(source))
    events = []
    choose_scan_action(monkeypatch, QMessageBox.StandardButton.Cancel, events)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: pytest.fail('opened save dialog'))
    window.convert_to_excel()
    assert events == ['所选 1 页中有 1 页可能是扫描件。']
    assert getattr(window, '_conv_thread', None) is None


def choose_ocr_export(window, tmp_path, monkeypatch, runtime, *, existing_output=False,
                      kinds=('scan',), content_mode='tables'):
    from app.ocr import model_manager

    source, output = tmp_path / 'scan.pdf', tmp_path / 'scan.xlsx'
    make_scans(source, kinds)
    assert window._load_one(str(source))
    window._ensure_tools()
    settings = window.excel_options
    settings.content.setCurrentIndex(settings.content.findData(content_mode))
    events = []
    choose_scan_action(monkeypatch, 'OCR 后转换（推荐）', events)
    monkeypatch.setattr(model_manager, 'default_runtime_dir', lambda: runtime)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kw: (str(output), ''))
    if existing_output:
        output.write_bytes(b'previous workbook contents')
        monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: QMessageBox.StandardButton.Yes)
    errors = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: errors.append(args[-1]))
    return source, output, events, errors


def test_install_declined_leaves_scan_and_destination_untouched(window, tmp_path, monkeypatch):
    from app import ocrui

    runtime = tmp_path / 'missing'
    source, output, events, errors = choose_ocr_export(window, tmp_path, monkeypatch, runtime)
    previous = source.read_bytes()
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(ocrui, 'install_local_runtime', lambda _parent: events.append('install') or False)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **kw: pytest.fail('opened save dialog'))
    window.convert_to_excel()
    assert events[-1] == 'install' and not errors
    assert not output.exists() and source.read_bytes() == previous
    assert '未安装' in window.statusBar().currentMessage()


@pytest.mark.parametrize('ending', ('failure', 'partial', 'cancel', 'changed-output'))
def test_ocr_abort_or_changed_target_preserves_outputs(window, tmp_path, monkeypatch, ending):
    from app.ocr import service
    from app.ocr.contracts import OCRError, OCRJobResult
    from app.output import check_cancel
    from app.pdf2excel import converter

    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    (runtime / 'manifest.json').touch()
    source, output, events, errors = choose_ocr_export(window, tmp_path, monkeypatch, runtime, existing_output=True)
    previous = source.read_bytes()
    scratch = []
    cancel_requested = []

    def recognize(pdf, destination, indices, options, progress, cancel):
        scratch.append(Path(pdf).parent)
        assert Path(pdf) != source and list(indices) == [0]
        assert options.runtime_dir == runtime
        if ending == 'failure':
            raise OCRError('test recognition failure')
        if ending == 'partial':
            return OCRJobResult(str(destination), (), (), ((0, 'test page failure'),))
        if ending == 'cancel':
            deadline = monotonic() + 5
            while not cancel() and monotonic() < deadline:
                sleep(.005)
            assert cancel()
            cancel_requested.append(True)
            check_cancel(cancel)
        output.write_bytes(b'workbook changed by another operation')
        # Reproduce a successful private OCR output so the real Excel writer can check the target.
        Path(destination).write_bytes(Path(pdf).read_bytes())
        return OCRJobResult(str(destination), (0,), (), ())

    monkeypatch.setattr(service, 'run_ocr', recognize)
    if ending != 'changed-output':
        monkeypatch.setattr(converter, 'convert_pdf_to_excel', lambda *a, **kw: pytest.fail('started Excel after failed OCR'))
    window.convert_to_excel()
    if ending == 'cancel':
        deadline = monotonic() + 5
        while not scratch and monotonic() < deadline:
            QApplication.processEvents()
            sleep(.005)
        assert scratch and window._conv_prog is not None
        window._conv_prog.canceled.emit()
    wait_for_export(window)
    assert source.read_bytes() == previous and len(errors) == 1 and len(scratch) == 1
    assert not scratch[0].exists() and not list(tmp_path.glob('.pdf2excel-*'))
    assert output.read_bytes() == (b'workbook changed by another operation' if ending == 'changed-output'
                                   else b'previous workbook contents')
    assert bool(cancel_requested) == (ending == 'cancel')
    assert {'failure': 'test recognition failure', 'partial': 'test page failure', 'cancel': '取消',
            'changed-output': '未覆盖'}[ending] in errors[0]


@pytest.mark.parametrize('mode, pages', [('tables', ('scan',)), ('editable', ('scan', 'white-raster'))])
def test_one_click_with_real_offline_ocr_exports_searchable_table(window, tmp_path, monkeypatch, mode, pages):
    value = os.environ.get('ZHIXU_TEST_OCR_RUNTIME')
    if not value:
        pytest.skip('set ZHIXU_TEST_OCR_RUNTIME to a verified offline OCR package')
    runtime = Path(value)
    assert (runtime / 'manifest.json').is_file()
    source, output, events, errors = choose_ocr_export(window, tmp_path, monkeypatch, runtime,
                                                       kinds=pages, content_mode=mode)
    previous = source.read_bytes()
    window.convert_to_excel()
    stages = []
    window._conv_thread.progress.connect(lambda cur, tot, text: stages.append(text))
    wait_for_export(window, timeout=60)
    assert not errors and source.read_bytes() == previous
    assert events == [f'所选 {len(pages)} 页中有 1 页可能是扫描件。']
    assert any('识别扫描页' in text for text in stages)
    assert any('转换为 Excel' in text for text in stages)
    with output.open('rb') as stream:
        workbook = openpyxl.load_workbook(stream)
        try:
            actual = [tuple(cell for cell in row if cell is not None) for row in workbook.active.values]
            assert [row for row in actual if row] == [('Item', 'Amount'), ('Apples', 123), ('Oranges', 456)]
            assert len(workbook.worksheets) == len(pages)
            if mode == 'editable':
                assert not any(cell is not None for row in workbook.worksheets[1].values for cell in row)
        finally:
            workbook.close()
