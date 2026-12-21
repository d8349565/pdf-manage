"""Shell entry, split output and normal window shutdown use synthetic PDFs only."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pymupdf
import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QThreadPool
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

from app.ui import MainWindow


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp):
    win = MainWindow()
    yield win
    win.ws.reset()
    win.close()
    QThreadPool.globalInstance().waitForDone(10000)
    qapp.processEvents()


def make_pdf(path, count=2, *, permissions=None):
    with pymupdf.open() as doc:
        for index in range(count):
            doc.new_page(width=300, height=400).insert_text((40, 80), f"{path.stem}-{index + 1}")
        options = {} if permissions is None else dict(
            encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="", owner_pw="owner", permissions=permissions)
        doc.save(path, **options)
    return str(path)


def test_shell_entry_loads_and_opens_requested_mode(window, tmp_path):
    first = make_pdf(tmp_path / "一 空格.pdf")
    second = make_pdf(tmp_path / "二.pdf", count=3)
    assert window.open_shell_files([first], "split")
    assert window.ws.path == first
    assert window.stack.currentIndex() == 0
    assert window.export_tools.currentIndex() == 1
    assert window.act_tools.isChecked()
    assert window.open_shell_files([second, first], "merge")
    assert window.stack.currentIndex() == 1
    assert [page.source_path for page in window.ws.pages] == [second] * 3 + [first] * 2
    assert window.ws.path is None
    assert all(window.ws.blocks_save_to(path) for path in (first, second))


def test_file_order_moves_whole_documents_and_undo_restores_pages(window, qapp, tmp_path, monkeypatch):
    from app.mergeopenui import FileOrderDialog
    first = make_pdf(tmp_path / "first.pdf")
    second = make_pdf(tmp_path / "second.pdf", count=3)
    assert window.open_shell_files([first, second], "merge")
    assert not window.file_order_button.isHidden()
    window.ws.move_page(0, 1)
    original = list(window.ws.pages)
    def reorder(dialog):
        files = dialog.files
        assert files.view_button.isChecked()
        assert [files.item(i).text().splitlines()[1] for i in range(2)] == ['2 页', '3 页']
        files.move_selected(1)
        files.view_button.click()
        assert files.currentRow() == 1
        return dialog.DialogCode.Accepted
    monkeypatch.setattr(FileOrderDialog, 'exec', reorder)
    window.order_by_file()
    assert window.ws.pages == original[2:] + original[:2]
    assert all(window.ws.blocks_save_to(path) for path in (first, second))
    window.ws.undo_stack.undo()
    assert window.ws.pages == original


def test_explorer_open_uses_tabs_and_reuses_the_active_router(qapp, tmp_path, monkeypatch):
    pytest.importorskip('pythoncom')
    from PyQt6.QtTest import QTest
    from app import instance
    from app.pdfshell import _ShellController
    from app.updates import UpdateChecker

    monkeypatch.setattr(instance, 'instance_scope', lambda: instance._scope_for(tmp_path))
    monkeypatch.setattr(UpdateChecker, 'start', lambda self: None)
    paths = [make_pdf(tmp_path / f'第 {i} 份.pdf') for i in range(3)]
    controller = _ShellController(qapp, 'open')
    monkeypatch.setattr(controller, 'show_error', pytest.fail)
    try:
        controller.open_files(paths[:2])
        controller.open_files(paths[2:])
        for _ in range(100):
            QTest.qWait(20)
            if len(controller.windows[0]._tabs) == 3:
                break
        assert len(controller.windows) == 1
        assert [tab.ws.path for tab in controller.windows[0]._tabs] == paths
        assert all(len(tab.ws.pages) == 2 for tab in controller.windows[0]._tabs)
    finally:
        for win in list(controller.windows):
            win.close()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        controller.idle_timer.stop()
        qapp.processEvents()


def test_installer_registers_open_only_with_context_tools():
    from app.windows_integration import PDF_OPEN_CLSID
    lines = (Path(__file__).resolve().parents[1] / 'packaging/pdf-manage.iss').read_text(encoding='utf-8').splitlines()
    entries = [line for line in lines if 'PDFManageOpen' in line or PDF_OPEN_CLSID in line]
    assert any('用纸序 PDF 打开' in line and 'uninsdeletekey' in line for line in entries)
    assert any('MultiSelectModel' in line and '"Player"' in line for line in entries)
    assert any('DropTarget' in line and PDF_OPEN_CLSID in line for line in entries)
    assert any('LocalServer32' in line and '--pdf-open-shell-server' in line for line in entries)
    assert sum('deletekey; Tasks: not contextmenus' in line for line in entries) == 2


def test_shell_controller_opens_independent_windows_and_cleans_up(qapp, tmp_path):
    pytest.importorskip("pythoncom")
    from app.pdfshell import _ShellController
    first = make_pdf(tmp_path / "one.pdf")
    second = make_pdf(tmp_path / "two.pdf", count=3)
    controller = _ShellController(qapp)
    try:
        controller.requested.emit([first, second])
        for _ in range(3):
            qapp.processEvents()
        assert len(controller.windows) == 1
        assert len(controller.windows[0].ws.pages) == 5
        assert not controller.idle_timer.isActive()
        controller.requested.emit([second, first])
        for _ in range(3):
            qapp.processEvents()
        assert len(controller.windows) == 2
        assert controller.windows[0].ws.pages[0].source_path == first
        assert controller.windows[1].ws.pages[0].source_path == second
    finally:
        for win in list(controller.windows):
            win.ws.reset()
            win.close()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
        controller.idle_timer.stop()
    assert not controller.windows


def test_image_shell_collects_one_mixed_batch_and_opens_the_complete_pdf(qapp,tmp_path,monkeypatch):
    pytest.importorskip('pythoncom')
    from PIL import Image
    from PyQt6.QtGui import QDesktopServices
    from PyQt6.QtTest import QTest
    from app.pdfshell import _ShellController
    first,second,third=[tmp_path/name for name in ('图1.tiff','图2.png','图10.jpg')]
    Image.new('RGB',(80,100),'blue').save(first,'TIFF',save_all=True,
        append_images=[Image.new('RGB',(80,100),'green')])
    Image.new('RGB',(90,140),'yellow').save(second)
    Image.new('RGB',(100,60),'red').save(third)
    original={path:path.read_bytes() for path in (first,second,third)}
    opened=[]
    monkeypatch.setattr(QDesktopServices,'openUrl',lambda url:opened.append(url.toLocalFile()) or False)
    controller=_ShellController(qapp,'images')
    try:
        controller.requested.emit([str(third),str(second),str(first)])
        qapp.processEvents()
        assert len(controller.windows)==1
        dialog=controller.windows[0]
        assert dialog.worker is None and not opened
        assert [dialog.order_list.item(i).text() for i in range(3)]==[first.name,second.name,third.name]
        up, down = dialog.order_buttons
        assert not up.isEnabled() and down.isEnabled()
        dialog.order_list.setCurrentRow(2)
        assert up.isEnabled() and not down.isEnabled()
        dialog.move_image(-1)
        assert up.isEnabled() and down.isEnabled()
        dialog.finish.click()
        for _ in range(1000):
            qapp.processEvents()
            if dialog.finish.text()=='完成':break
            QTest.qWait(10)
        assert dialog.worker.error is None and len(opened)==1
        assert not up.isEnabled() and not down.isEnabled()
        from app import fileorderui
        drawn = []
        monkeypatch.setattr(fileorderui, 'draw_fitted_page', lambda painter, area, image: drawn.append(image))
        for _ in range(100):
            if len(dialog.order_list.images) == 3:
                break
            QTest.qWait(10)
        dialog.order_list.viewport().grab()
        assert len(drawn) >= 3
        assert dialog.paths==list(map(str,(first,third,second)))
        assert Path(opened[0])==Path(dialog.output) and '重试' in dialog.detail.text()
        with pymupdf.open(dialog.output) as doc:
            assert len(doc)==4
            assert [page.rect.width>page.rect.height for page in doc]==[False,False,True,False]
        dialog.open_pdf.click();assert len(opened)==2
        assert all(path.read_bytes()==data for path,data in original.items())
    finally:
        for dialog in list(controller.windows):dialog.reject()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        qapp.processEvents();controller.idle_timer.stop()
    assert not controller.windows


@pytest.mark.parametrize("mode, invalid", [("merge", "missing.pdf"), ("split", "notes.txt"), ("unknown", "valid.pdf")])
def test_shell_invalid_request_keeps_open_document(window, tmp_path, monkeypatch, mode, invalid):
    source = make_pdf(tmp_path / "original.pdf")
    assert window._load_one(source)
    before = list(window.ws.pages)
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args[-1]))
    assert not window.open_shell_files([str(tmp_path / invalid)], mode)
    assert window.ws.pages == before and window.ws.path == source
    assert messages


def test_merge_readonly_reports_file_and_preserves_workspace(window, tmp_path, monkeypatch):
    original = make_pdf(tmp_path / "original.pdf")
    incoming = make_pdf(tmp_path / "incoming.pdf")
    protected = make_pdf(tmp_path / "restricted.pdf", permissions=pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_COPY)
    assert window._load_one(original)
    before = list(window.ws.pages)
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args[-1]))
    assert not window.open_shell_files([incoming, protected], "merge")
    assert window.ws.pages == before and window.ws.path == original
    assert "restricted.pdf" in messages[0] and "不允许" in messages[0]
    assert "制作可编辑副本" not in messages[0]


@pytest.mark.parametrize("size, expected", [(1, [1, 1, 1, 1, 1, 1]), (2, [2, 2, 2]), (4, [4, 2]), (10, [6])])
def test_split_every_writes_correct_groups_without_changing_source(window, tmp_path, monkeypatch, size, expected):
    source = make_pdf(tmp_path / "source.pdf", count=6)
    original = Path(source).read_bytes()
    assert window._load_one(source)
    window.open_export_tool(1)
    before = list(window.ws.pages)
    window.split_every.setChecked(True)
    window.split_count.setValue(size)
    assert window.split_feedback.text() == f"预计输出 {len(expected)} 个文件"
    output = tmp_path / "output"
    output.mkdir()
    opened_folders = []
    monkeypatch.setattr(window, "_open_output_folder", opened_folders.append)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(output))
    window.split()
    assert opened_folders == [str(output)]
    text = []
    for index, count in enumerate(expected, 1):
        with pymupdf.open(output / f"source_{index}.pdf") as doc:
            assert len(doc) == count
            text.extend(page.get_text().strip() for page in doc)
    assert text == [f"source-{index}" for index in range(1, 7)]
    assert window.ws.pages == before and not window.ws.dirty
    assert Path(source).read_bytes() == original


def test_merge_save_opens_output_folder_once(window, tmp_path, monkeypatch):
    window._window_settings.setValue('saving/skip_overwrite_confirmation', True)
    first = make_pdf(tmp_path / "first.pdf")
    second = make_pdf(tmp_path / "second.pdf", count=3)
    target = tmp_path / "merged.pdf"
    opened_folders = []
    monkeypatch.setattr(window, "_open_output_folder", opened_folders.append)
    # Close merge navigation notes in this output-folder behavior check.
    monkeypatch.setattr(window, "_show_write_notes", lambda results: None)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(target), ""))
    assert window.open_shell_files([first, second], "merge")
    assert opened_folders == []
    assert window.save()
    assert opened_folders == [str(tmp_path)]
    with pymupdf.open(target) as doc:
        assert len(doc) == 5
    assert window.save()
    assert opened_folders == [str(tmp_path)]


def test_windows_exit_normally_after_loading_and_garbage_collection(tmp_path):
    source = make_pdf(tmp_path / "synthetic.pdf")
    result = subprocess.run([sys.executable, "-c", """
import gc, sys
from PyQt6.QtCore import QSettings, QThreadPool
from PyQt6.QtWidgets import QApplication
from app.ui import MainWindow
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, sys.argv[2])
app = QApplication([])
for _ in range(3):
    win = MainWindow()
    assert win.open_shell_files([sys.argv[1]], 'split')
    QThreadPool.globalInstance().waitForDone(10000)
    app.processEvents()
    win.close()
    del win
    gc.collect()
    app.processEvents()
""", source, str(tmp_path)], cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
