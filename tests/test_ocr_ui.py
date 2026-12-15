from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from app.ocrui import OCRDialog, open_ocr, unused_output
from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def test_range_and_nonconflicting_output(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    source = tmp_path / 'scan.pdf'
    (tmp_path / 'scan_OCR.pdf').write_bytes(b'existing')
    dialog = OCRDialog(source, 8, 3)
    try:
        assert dialog.output.text().endswith('scan_OCR_2.pdf')
        assert dialog.indices() == list(range(8))
        assert not dialog.start.isEnabled()
        dialog.runtime_ready = True
        dialog.scope.setCurrentIndex(0)
        assert dialog.indices() == [3] and dialog.start.isEnabled()
        dialog.scope.setCurrentIndex(2)
        assert not dialog.start.isEnabled()
        dialog.range.setText('1-3,5,8')
        assert dialog.indices() == [0, 1, 2, 4, 7] and dialog.start.isEnabled()
        dialog.range.setText('9')
        assert not dialog.start.isEnabled()
        dialog.range.setText('1')
        dialog.output.setText(str(source))
        assert not dialog.start.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_download_entry_is_available_with_an_installed_ocr_component(qapp, tmp_path, monkeypatch):
    from app import ocrui

    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    (runtime / 'manifest.json').write_text('{}', encoding='utf-8')
    monkeypatch.setattr(ocrui, 'default_runtime_dir', lambda: runtime)

    dialog = OCRDialog(tmp_path / 'scan.pdf', 1, 0)
    try:
        assert dialog.runtime_ready
        assert not dialog.download_button.isHidden()
        assert not dialog.gitee_download_button.isHidden()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_store_ocr_download_buttons_open_the_same_zip_via_both_sites(qapp, tmp_path, monkeypatch):
    from app import installerupdate, ocrui, release_mirror

    opened = []
    monkeypatch.setattr(ocrui, 'is_msix', lambda: True)
    monkeypatch.setattr(ocrui.QDesktopServices, 'openUrl', lambda url: opened.append(url.toString()) or True)
    monkeypatch.setattr(ocrui, 'default_runtime_dir', lambda: tmp_path)
    dialog = OCRDialog(tmp_path / 'scan.pdf', 1, 0)
    try:
        dialog.download_button.click()
        dialog.gitee_download_button.click()
        asset = installerupdate.OCR_PACKAGE
        assert opened == [installerupdate.asset_url(asset.tag, asset.name).toString(),
                          release_mirror.gitee_file_url(asset)]
    finally:
        dialog.close()
        dialog.deleteLater()


def test_dirty_workspace_requires_save(qapp, tmp_path, monkeypatch):
    import pymupdf as p
    source = tmp_path / 'source.pdf'
    with p.open() as doc:
        doc.new_page()
        doc.save(source)
    window = MainWindow()
    messages = []
    def cancel_before_saving(box):
        messages.append(box.text())
        assert any('另存副本并继续' in b.text() for b in box.buttons())
        box.reject()
    monkeypatch.setattr(QMessageBox, 'exec', cancel_before_saving)
    try:
        window.ws.open_replace(window.store.load(str(source)), str(source))
        window.ws.select_index(0)
        window.ws.rotate(90)
        assert window.ws.dirty
        open_ocr(window)
        assert messages and '保存' in messages[0]
    finally:
        window.ws.reset()
        window.store.close_all()
        window.close()
        qapp.processEvents()


@pytest.mark.parametrize('save_succeeds', [True, False])
def test_ofd_ocr_uses_saved_pdf_or_stops_on_cancel(tmp_path, monkeypatch, save_succeeds):
    from types import SimpleNamespace
    import pymupdf
    from app import ocrui
    from app.ocr import service
    from app.output import stamp

    pdf = tmp_path / 'saved.pdf'
    with pymupdf.open() as doc:
        doc.new_page()
        doc.save(pdf)
    workspace = SimpleNamespace(path=str(tmp_path / 'generated.OFD'), dirty=False,
                                pages=[SimpleNamespace(source_id='original')], preview_index=lambda: 0)
    saves, inputs, results = [], [], []
    source = SimpleNamespace(path=str(pdf), disk_stamp=stamp(pdf), password=None)
    def save(save_as):
        saves.append(save_as)
        if save_succeeds:
            workspace.path = str(pdf)
            workspace.pages = [SimpleNamespace(source_id='saved')]
        return save_succeeds
    def get_source(identifier):
        assert identifier == 'saved', 'OCR must use the source registered after saving'
        return source
    host = SimpleNamespace(ws=workspace, save=save, _allow_operation=lambda operation: True,
                           store=SimpleNamespace(_source=get_source))
    def make_dialog(path, count, current, parent):
        assert path == str(pdf)
        return SimpleNamespace(exec=lambda: ocrui.QDialog.DialogCode.Accepted,
            indices=lambda: [0], output=SimpleNamespace(text=lambda: str(tmp_path / 'ocr.pdf')),
            skip=SimpleNamespace(isChecked=lambda: True), deleteLater=lambda: None)
    def recognize(path, output, indices, options, progress, cancel):
        inputs.append(path)
        return 'recognized'
    monkeypatch.setattr(ocrui, 'OCRDialog', make_dialog)
    monkeypatch.setattr(ocrui, 'run_operation', lambda parent, title, work, **kwargs:
                        work(lambda *args: None, lambda: False))
    monkeypatch.setattr(service, 'run_ocr', recognize)
    monkeypatch.setattr(ocrui, 'show_result', lambda parent, result: results.append(result))

    open_ocr(host)

    assert saves == [True]
    assert inputs == ([str(pdf)] if save_succeeds else [])
    assert results == (['recognized'] if save_succeeds else [])


def test_word_conversion_exposes_local_component_install(qapp,monkeypatch):
    from app.wordui import WordConverterWindow
    from app import ocrui
    called=[]
    monkeypatch.setattr(ocrui,'install_local_runtime',lambda parent:called.append(parent) or True)
    window=WordConverterWindow(direction='pdf_to_word')
    try:
        assert not window.ocr_install.isHidden()
        window.ocr_install.click()
        assert called==[window] and '已安装' in window.summary.text()
        window.switch_direction('word_to_pdf')
        assert window.ocr_install.isHidden()
    finally:window.close()


def test_component_picker_cancel_does_not_start_install(qapp,monkeypatch):
    from app import ocrui
    from PyQt6.QtWidgets import QFileDialog
    monkeypatch.setattr(QFileDialog,'getOpenFileName',lambda *args:('',''))
    def never_run(*args,**kwargs):
        raise AssertionError('Cancelled file picker must not create an install task')
    monkeypatch.setattr(ocrui,'run_operation',never_run)
    assert not ocrui.install_local_runtime(None)
