"""Batch destinations, safe retries and named split output using generated files."""
from pathlib import Path

import pymupdf as pdf
import pytest
from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl
from PyQt6.QtGui import QDropEvent
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

from app import batchresults, markdownconvert, storage
from app.namedsplitui import NamingSettings, open_named_split
from app.ocr.naming import Suggestion
from app.output import OperationCancelled
from app.outputui import MarkdownDialog, PageNumbersDialog
from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def _pdf(path, count=1):
    with pdf.open() as doc:
        for index in range(count):
            doc.new_page().insert_text((60, 60), f'Sheet {index}')
        doc.save(path)


def test_markdown_switch_back_and_only_retry_the_bad_input(tmp_path, qapp, monkeypatch):
    a, b, out = [tmp_path / name for name in ('a', 'b', 'out')]
    for folder in a, b, out:
        folder.mkdir()
    first, second = a / 'list.md', b / 'list.md'
    first.write_text('# First', encoding='utf-8')
    second.write_text('', encoding='utf-8')
    storage.save_directory('output', out)
    dialog = MarkdownDialog(paths=[first, second])
    try:
        assert dialog.folder == out
        dialog.convert()
        assert not list(out.iterdir()) and not dialog.retry_button.isHidden()
        dialog.reset_button.click()
        assert dialog.folder is None and storage.output_directory() == out
        dialog.retry_button.click()
        assert dialog._pending == [str(second)]
        old = first.with_suffix('.pdf')
        assert old.is_file()
        second.write_text('# Second', encoding='utf-8')
        dialog.overwrite.setChecked(True)
        before = old.stat().st_mtime_ns
        dialog.retry_button.click()
        assert dialog.retry_button.isHidden() and old.stat().st_mtime_ns == before
        shown = []
        monkeypatch.setattr(batchresults, 'view_outputs', lambda parent, paths: shown.extend(map(Path, paths)))
        dialog.view_button.click()
        assert shown == [old, second.with_suffix('.pdf')]
        assert all(f.is_file() for f in shown)
        assert not list(out.iterdir())
    finally:
        dialog.close()


def test_markdown_cancellation_keeps_success_and_skips_existing(tmp_path, qapp, monkeypatch):
    inputs = [tmp_path / f'{i}.md' for i in range(4)]
    for source in inputs:
        source.write_text('# Generated', encoding='utf-8')
    existing = inputs[0].with_suffix('.pdf')
    existing.write_bytes(b'already here')
    convert = markdownconvert.markdown_to_pdf
    writes = []

    def stop(source, *args, **kwargs):
        writes.append(Path(source))
        if len(writes) == 2:
            raise OperationCancelled()
        return convert(source, *args, **kwargs)

    monkeypatch.setattr(markdownconvert, 'markdown_to_pdf', stop)
    dialog = MarkdownDialog(paths=inputs)
    try:
        dialog.convert()
        assert dialog._pending == list(map(str, inputs[2:]))
        assert dialog._outputs == [str(tmp_path / '1.pdf')]
        dialog.retry_button.click()
        assert writes == [inputs[i] for i in (1, 2, 2, 3)]
        assert not dialog._pending and existing.read_bytes() == b'already here'
        assert len(dialog._outputs) == 3 and not any(p.is_dir() for p in tmp_path.glob('.zhixu-*'))
        dialog.convert()
        assert dialog._skipped == [str(p.with_suffix('.pdf')) for p in inputs]
        assert not dialog.open_folder.isHidden() and dialog.view_button.isHidden()
    finally:
        dialog.close()


def test_markdown_late_collision_does_not_overwrite(tmp_path, qapp, monkeypatch):
    source = tmp_path / 'notice.md'
    source.write_text('# Generated', encoding='utf-8')
    target = source.with_suffix('.pdf')
    convert = markdownconvert.markdown_to_pdf

    def create_other_file(*args, **kwargs):
        target.write_bytes(b'another writer')
        return convert(*args, **kwargs)

    monkeypatch.setattr(markdownconvert, 'markdown_to_pdf', create_other_file)
    dialog = MarkdownDialog(paths=[source])
    try:
        dialog.convert()
        assert dialog._pending == [str(source)] and not dialog._outputs
        assert target.read_bytes() == b'another writer'
    finally:
        dialog.close()


def test_page_numbers_drop_confirms_before_writing(tmp_path, qapp, monkeypatch):
    inputs = [tmp_path / folder / 'source.pdf' for folder in ('a', 'b')]
    for source in inputs:
        source.parent.mkdir()
        _pdf(source)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(source)) for source in inputs])
    dialog = PageNumbersDialog(None)
    try:
        def drop():
            dialog.dropEvent(QDropEvent(QPointF(), Qt.DropAction.CopyAction, mime,
                                        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))

        monkeypatch.setattr(QMessageBox, 'exec', lambda box: 0)
        drop()
        assert not dialog._outputs and not list(tmp_path.glob('*/*_页码.pdf'))

        def confirm(box):
            assert list(map(Path, box.detailedText().splitlines())) == inputs
            next(b for b in box.buttons() if box.buttonRole(b) == QMessageBox.ButtonRole.AcceptRole).click()

        monkeypatch.setattr(QMessageBox, 'exec', confirm)
        drop()
        assert set(map(Path, dialog._outputs)) == set(tmp_path.glob('*/*_页码.pdf'))
        assert len(dialog._outputs) == 2
    finally:
        dialog.close()


def test_page_numbers_same_names_and_repair_then_retry(tmp_path, qapp, monkeypatch):
    paths = [tmp_path / name / 'sheet.pdf' for name in ('x', 'y')]
    for path in paths:
        path.parent.mkdir()
    _pdf(paths[0])
    paths[1].write_bytes(b'bad')
    original = paths[0].read_bytes()
    monkeypatch.setattr(QFileDialog, 'getOpenFileNames', lambda *a: (list(map(str, paths)), ''))
    monkeypatch.setattr(QFileDialog, 'getExistingDirectory', lambda *a: pytest.fail('unexpected folder prompt'))
    dialog = PageNumbersDialog(None)
    try:
        dialog.batch()
        assert dialog._pending == [str(paths[1])]
        targets = [p.with_name('sheet_页码.pdf') for p in paths]
        assert targets[0].is_file() and not targets[1].exists()
        before = targets[0].stat().st_mtime_ns
        _pdf(paths[1])
        dialog.retry_button.click()
        assert list(map(Path, dialog._outputs)) == targets
        assert targets[0].stat().st_mtime_ns == before
        assert paths[0].read_bytes() == original
        for target in targets:
            with pdf.open(target) as doc:
                assert len(doc) == 1 and '1' in doc[0].get_text()
    finally:
        dialog.close()


def test_named_split_direct_reserves_original_and_existing_outputs(tmp_path, qapp, monkeypatch):
    source = tmp_path / 'form.pdf'
    _pdf(source, 2)
    original = source.read_bytes()
    previous = tmp_path / 'form (2).pdf'
    previous.write_bytes(b'older version')
    host = MainWindow(resume_last=False)
    opened = []
    monkeypatch.setattr(host, '_open_output_folder', opened.append)
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a: pytest.fail(str(a[2])))
    try:
        assert host.open_shell_files([str(source)], 'split')
        settings = NamingSettings(host)
        assert settings.new_folder.isChecked()
        settings.reject()
        host._window_settings.setValue('split/newFolder', False)
        previews = {(0,): Suggestion('form', 'file'), (1,): Suggestion('form (3)', 'file')}
        open_named_split(host, profiles=(object(),), groups=[[0], [1]], previews=previews)
        assert opened == [str(tmp_path)] and not (tmp_path / 'form_拆分').exists()
        assert source.read_bytes() == original and previous.read_bytes() == b'older version'
        for index, number in enumerate((4, 3)):
            with pdf.open(tmp_path / f'form ({number}).pdf') as doc:
                assert f'Sheet {index}' in doc[0].get_text()
        chosen = tmp_path / 'chosen'
        chosen.mkdir()
        host._window_settings.setValue('split/chooseParent', True)
        monkeypatch.setattr(QFileDialog, 'getExistingDirectory', lambda *a: str(chosen))
        monkeypatch.setattr(host, '_write_pdf', lambda *a, **k: None)
        open_named_split(host, profiles=(object(),), groups=[[0], [1]], previews=previews)
        assert chosen.is_dir() and not list(chosen.iterdir())
    finally:
        host.ws.reset()
        host.close()
