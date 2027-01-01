"""Normal imposition, manual passes and standalone batch additions. No physical printer."""
from dataclasses import replace
from pathlib import Path
from time import monotonic

import pymupdf
import pytest
from PyQt6.QtCore import QEvent, QMimeData, QPointF, Qt, QThreadPool, QUrl
from PyQt6.QtGui import QDropEvent, QPageSize
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

from app.pdfio import PdfError, PdfStore
from app.printing import PrintDialog, PrintOptions, _build_print_faces
from app.workspace import Workspace


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def documents(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr('app.printing.QPrinterInfo.availablePrinterNames', lambda: ['Test'])
    monkeypatch.setattr('app.printing.QPrinterInfo.defaultPrinterName', lambda: 'Test')
    monkeypatch.setattr('app.printing.QPrinterInfo.isNull', lambda self: True)
    paths = [tmp_path / f'{letter}.pdf' for letter in 'ABCDEF']
    for path in paths:
        with pymupdf.open() as doc:
            for number in range(9):
                page = doc.new_page(width=450, height=640)
                page.insert_text((16, 36), str(number))
            doc.save(path)
    yield list(map(str, paths))
    QThreadPool.globalInstance().waitForDone(5000)
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('reverse_front', [True, False])
@pytest.mark.parametrize('reverse_back', [True, False])
def test_reversing_manual_pass_keeps_nup_pairs(reverse_front, reverse_back):
    options = PrintOptions(page_indices=list(range(9)), pages_per_face=2, duplex='long_edge',
                           manual_side='front', reverse_front=reverse_front, reverse_back=reverse_back)
    pages = list(range(9))
    sheets, front, mode = _build_print_faces(pages, options, None)
    other, back, other_mode = _build_print_faces(pages, replace(options, manual_side='back'), None)
    assert sheets == other and len(sheets) == 3
    assert mode == other_mode == 'none'
    assert [f for f, _ in front] == [(0, 1), (4, 5), (8,)][::-1 if reverse_front else 1]
    assert [f for f, _ in back] == [(2, 3), (6, 7)][::-1 if reverse_back else 1]
    with pytest.raises(PdfError):
        _build_print_faces(pages, replace(options, manual_side='both'), None)


def _wait_ready(dialog):
    end = monotonic() + 10
    while dialog._batch_reader and monotonic() < end:
        QTest.qWait(10)
    assert dialog._batch_reader is None and dialog.btn_print.isEnabled()


def test_picker_then_drop_preserves_existing_files_and_settings(documents, monkeypatch):
    dialog = PrintDialog.for_files(None, documents[:2])
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
    try:
        dialog.resize(880, 600)
        dialog.show()
        _wait_ready(dialog)
        original = list(dialog._batch_files)
        dialog.batch_list.setCurrentRow(1)
        dialog.combo_scale.setCurrentIndex(dialog.combo_scale.findData('custom'))
        dialog.spin_scale.setValue(90)
        dialog.radio_double.setChecked(True)
        dialog.check_manual.setChecked(True)
        dialog.combo_nup.setCurrentIndex(1)
        dialog.spin_copies.setValue(2)
        dialog.check_reverse.setChecked(True)
        settings = dialog._collect_options()
        assert not settings.reverse and settings.manual_side == 'both'
        monkeypatch.setattr(QFileDialog, 'getOpenFileNames', lambda *args: (documents[2:4], ''))
        dialog.btn_batch_add.click()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in documents[4:] + documents[:1]] + [QUrl('https://example.org/test.pdf')])
        drop = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime,
                          Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        dialog.dropEvent(drop)
        assert drop.isAccepted()
        _wait_ready(dialog)
        assert [f.path for f in dialog._batch_files] == documents
        assert dialog.batch_list.count() == 6 and dialog.batch_list.currentRow() == 1
        assert all(a is b for a, b in zip(original, dialog._batch_files))
        assert len(dialog._batch_jobs(settings)) == 6
        assert dialog._collect_options() == settings
        assert dialog.spin_scale.height() == dialog.combo_scale.height()
        assert dialog.spin_scale.y() == dialog.combo_scale.y()
        assert dialog.btn_batch_add.text()
        assert dialog.canvas.options.scale_percent == 90
        dialog.combo_layout.setCurrentIndex(1)
        assert not dialog._collect_options().manual_side and dialog._collect_options().scale_mode == 'fit'
        dialog.combo_layout.setCurrentIndex(0)
        assert dialog._collect_options() == settings
        dialog.btn_reset_settings.click()
        assert not dialog.check_manual.isChecked() and dialog.spin_scale.value() == 100
    finally:
        dialog.reject()
        dialog.deleteLater()


@pytest.mark.parametrize('confirm', [False, True])
def test_back_pass_requires_confirmation_before_every_copy(documents, monkeypatch, confirm):
    store, workspace = PdfStore(), Workspace()
    workspace.open_replace(store.load(documents[0]), documents[0])
    dialog = PrintDialog(None, workspace, store)
    events = []

    def submit(_store, pages, job, **kwargs):
        events.append(job.manual_side)
        assert job.copies == 1 and job.scale_percent == 90
        assert _build_print_faces(pages, job, _store)[2] == 'none'

    def turn(pages, options, title):
        events.append('prompt')
        assert Path(documents[0]).name in title
        return confirm

    monkeypatch.setattr('app.pdfworker.print_pdf', submit)
    monkeypatch.setattr(dialog, '_confirm_manual_turn', turn)
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: None)
    monkeypatch.setattr(QMessageBox, 'critical', lambda *args: pytest.fail(str(args[-1])))
    try:
        dialog.radio_double.setChecked(True)
        dialog.check_manual.setChecked(True)
        dialog.spin_copies.setValue(2)
        dialog.combo_scale.setCurrentIndex(dialog.combo_scale.findData('custom'))
        dialog.spin_scale.setValue(90)
        dialog.do_print()
        assert events == (['front', 'prompt', 'back'] * 2 if confirm else ['front', 'prompt'])
        assert (dialog.result() == dialog.DialogCode.Accepted) == confirm
        if not confirm:
            monkeypatch.setattr(QMessageBox, 'question', lambda *args: QMessageBox.StandardButton.No)
            dialog.do_print()
            assert events == ['front', 'prompt']
        reopened = PrintDialog(None, workspace, store)
        assert reopened._collect_options().manual_side == ('both' if confirm else '')
        assert reopened._collect_options().scale_percent == (90 if confirm else 100)
        assert reopened.spin_copies.value() == 1
        reopened.deleteLater()
    finally:
        dialog.deleteLater()
        store.close_all()


def test_manual_batch_skips_blank_backs_and_stops_before_next_file(documents, monkeypatch):
    dialog = PrintDialog.for_files(None, documents[:3])
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
    calls = []
    confirmations = iter([True, False])
    monkeypatch.setattr('app.pdfworker.print_pdf',
                        lambda store, pages, job, **kw: calls.append((kw['doc_name'], job.manual_side)))
    monkeypatch.setattr(dialog, '_confirm_manual_turn', lambda *args: next(confirmations))
    monkeypatch.setattr(QMessageBox, 'information', lambda *args: None)
    try:
        dialog.show()
        _wait_ready(dialog)
        dialog.radio_double.setChecked(True)
        dialog.check_manual.setChecked(True)
        dialog.do_print()
        assert calls == [('A.pdf', 'front'), ('A.pdf', 'back'), ('B.pdf', 'front')]
        assert [f.submission for f in dialog._batch_files] == ['submitted', 'interrupted', '']
        monkeypatch.setattr(QMessageBox, 'question', lambda *args: QMessageBox.StandardButton.Yes)
        dialog.combo_nup.setCurrentIndex(dialog.combo_nup.findData(16))
        dialog.do_print()
        assert calls[3:] == [('B.pdf', 'front'), ('C.pdf', 'front')]
        assert dialog.result() == dialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def test_workflow_preview_cannot_add_files_or_start_manual_passes(documents, monkeypatch):
    from app.printing import _BatchPrintFile
    from app.workflowoutput import PRINT_DEFAULTS
    from app.workflowprint import WorkflowPrintDialog

    store = PdfStore()
    files = [_BatchPrintFile('A.pdf', store.load(documents[0]))]
    dialog = WorkflowPrintDialog(None, store, files, PRINT_DEFAULTS, preview_only=True)
    calls = []
    monkeypatch.setattr('app.pdfworker.print_pdf', lambda *args, **kwargs: calls.append(args))
    try:
        dialog.radio_double.setChecked(True)
        dialog.check_manual.setChecked(True)
        assert not dialog.acceptDrops() and not hasattr(dialog, 'btn_batch_add')
        dialog._append_batch_files(documents[1:])
        assert len(dialog._batch_files) == 1
        assert dialog.btn_print.isHidden() and not dialog.btn_print.isEnabled()
        dialog.do_print()
        dialog._print_batch(dialog._collect_options())
        assert not calls and not dialog.submitted
    finally:
        dialog.reject()
        dialog.deleteLater()


def test_worker_custom_percent_matches_preview_and_center(qapp, tmp_path):
    from app.pdfworker import print_pdf
    from app.printing import print_content_rect
    from PyQt6.QtCore import QRectF

    path = tmp_path / 'size.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page(width=150 * 72 / 25.4, height=100 * 72 / 25.4)
        page.draw_rect(page.rect, fill=(.1, .8, .2))
        doc.save(path)
    store = PdfStore()
    try:
        pages = store.load(str(path))
        for percent in (90, 100):
            out = tmp_path / f'print-{percent}.pdf'
            options = PrintOptions(page_indices=[0], paper=QPageSize.PageSizeId.A4,
                                   orientation='portrait', scale_mode='custom', scale_percent=percent)
            print_pdf(store, pages, options, output_path=str(out))
            preview = print_content_rect(QRectF(0, 0, 210, 297), store.page_size(pages[0]), 1, 'custom', percent)
            assert preview.width() == pytest.approx(150 * percent / 100, abs=.01)
            with pymupdf.open(out) as result:
                actual = pymupdf.Rect(pymupdf.EMPTY_RECT())
                for image in result[0].get_image_info():
                    actual |= pymupdf.Rect(image['bbox'])
                actual *= 25.4 / 72
                assert tuple(actual) == pytest.approx(preview.getCoords(), abs=.25)
    finally:
        store.close_all()
