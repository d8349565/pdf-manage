"""Reading-first preparation and local handoff, using generated documents only."""
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import pymupdf as p
import pytest
from PyQt6.QtWidgets import QApplication

from app.pdfio import PdfError, PdfStore
from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def pdf(path, *, objects=0, signed=False):
    with p.open() as doc:
        doc.new_page().insert_text((50, 80), 'Readable document 12345')
        for _ in range(objects):
            doc.update_object(doc.get_new_xref(), '<< /Unused true >>')
        if signed:
            doc.update_object(doc.get_new_xref(),
                '<< /Type /Sig /ByteRange [0 1 2 3] /Contents <12345678> >>')
        doc.save(path)
    return path


def wait_until(qapp, condition, seconds=8):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(.005)
    assert condition()


@pytest.mark.parametrize('signed', [False, True])
def test_incremental_check_preserves_complete_scan_and_blocks_writes(tmp_path, signed):
    from app.pdfstructure import signature_state
    path = pdf(tmp_path / 'generated.pdf', objects=600, signed=signed)
    store = PdfStore()
    try:
        pages = store.load(str(path), defer_safety=True)
        ref = pages[0]
        source = store._source(ref.source_id)
        assert source.safety.signature == 'pending'
        assert store.operation_reason(pages, 'modify')
        assert store.operation_reason(pages, 'editable_copy')
        assert not store.render_preview(ref, 500).isNull()
        target = tmp_path / 'must-not-write.pdf'
        with pytest.raises(PdfError):
            store.write(pages, str(target))
        assert not target.exists()
        assert not store.prepare_safety_step(ref), 'large object scan must yield'
        while not store.prepare_safety_step(ref):
            pass
        assert source.safety.signature == signature_state(source.doc)
        assert source.safety.signature == ('present' if signed else 'none')
    finally:
        store.close_all()


def test_first_image_does_not_wait_for_text_metadata_and_reuses_displaylist(tmp_path, monkeypatch):
    store = PdfStore()
    calls = []
    original = p.Page.get_displaylist
    monkeypatch.setattr(p.Page, 'get_displaylist',
        lambda page, *args, **kw: calls.append(page.number) or original(page, *args, **kw))
    try:
        ref = store.load(str(pdf(tmp_path / 'generated.pdf')))[0]
        assert not store.render_preview(ref, 500).isNull()
        assert store.cached_annotations(ref) is None
        assert not store.render_preview(ref, 800).isNull()
        store.render_region(ref, (0, 0, 200, 200), 2)
        assert len(calls) == 1
        summary = store.prepare_annotations(ref)
        assert summary['text_boxes']
        assert len(calls) == 1
        store.render_preview(ref.rotated(90), 600)
        assert len(calls) == 2
    finally:
        store.close_all()
    assert store._display_list is None


def test_small_pdf_finishes_the_bounded_check_without_transient_readonly(tmp_path):
    store = PdfStore()
    try:
        pages = store.load(str(pdf(tmp_path / 'small.pdf')), defer_safety=True)
        assert store._source(pages[0].source_id).safety.signature == 'none'
        assert not store.operation_reason(pages, 'modify')
        assert store.cached_annotations(pages[0]) is None
    finally:
        store.close_all()


def test_reading_keeps_hidden_panels_unbuilt_and_creates_them_on_demand(tmp_path, qapp):
    window = MainWindow()
    try:
        window.show()
        assert not window._tools_ready and not window._arrange_ready
        assert window.open_files_in_tabs([str(pdf(tmp_path / 'generated.pdf'))])
        wait_until(qapp, lambda: window._readable_painted
                   and window.store._source(window.ws.pages[0].source_id).safety.signature != 'pending')
        assert not window._tools_ready and not window._arrange_ready
        window.open_export_tool(1)
        assert window._tools_ready and window.export_tools.currentIndex() == 1
        assert not window._arrange_ready
        window.stack.setCurrentIndex(1)
        assert window._arrange_ready and window.arrange_preview is not None
        assert window.arrange_view.model() is window.model
    finally:
        window.ws.reset()
        window.close()
        qapp.processEvents()


def test_local_handoff_grants_foreground_and_queues_while_busy(tmp_path, qapp, monkeypatch):
    from app import instance
    endpoint = 'ZhiXuPDF-test-' + uuid4().hex
    lock = tmp_path / 'reader.lock'
    monkeypatch.setattr(instance, 'instance_scope', lambda: (endpoint, lock))
    router = instance.InstanceRouter(qapp)
    first = str(pdf(tmp_path / 'first.pdf'))
    second = str(pdf(tmp_path / 'second.pdf'))
    window = MainWindow(opening_paths=[first])
    command = '''
import sys
from pathlib import Path
from PyQt6.QtWidgets import QApplication
from app import instance
app = QApplication([])
instance.instance_scope = lambda: (sys.argv[1], Path(sys.argv[2]))
router = instance.InstanceRouter(app)
if sys.platform == 'win32':
    from ctypes import windll
    from PyQt6.QtNetwork import QLocalSocket
    granted = []
    windll.user32.AllowSetForegroundWindow = lambda pid: granted.append(pid) or 1
    send = QLocalSocket.write

    def write_after_foreground_grant(sock, data):
        assert granted == [int(sys.argv[3])], 'the reader must receive permission before IPC'
        return send(sock, data)

    QLocalSocket.write = write_after_foreground_grant
assert not router.start_or_forward(sys.argv[4:])
'''

    def forward(*paths):
        process = subprocess.Popen([sys.executable, '-c', command, endpoint, str(lock), str(os.getpid()), *paths],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            wait_until(qapp, lambda: process.poll() is not None)
            out, err = process.communicate()
            assert process.returncode == 0, (out + err).decode(errors='replace')
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    try:
        assert router.start_or_forward([first])
        router.attach(window)
        window.show()
        window.open_startup_files([first])
        window.showMaximized()
        window.showMinimized()
        window._task_dialog = object()
        forward(second)
        assert [paths for paths, _ in router.pending] == [[second]] and window.ws.path == first
        window._task_dialog = None
        window._saving = True
        router._drain()
        assert [paths for paths, _ in router.pending] == [[second]] and window.isMinimized()
        window._saving = False
        wait_until(qapp, lambda: window.ws.path == second)
        assert window.isMaximized() and not window.isMinimized()
        forward(second, first)
        wait_until(qapp, lambda: window.ws.path == first)
        assert [tab.ws.path for tab in window._tabs] == [first, second]
    finally:
        router.close()
        window._task_dialog = None
        window._saving = False
        window.close()
    assert not lock.exists()


@pytest.mark.parametrize("accepted", [True, False])
def test_lost_handoff_reply_only_checks_the_original_receipt(tmp_path, qapp, monkeypatch, accepted):
    from PyQt6.QtNetwork import QLocalSocket
    from app import instance

    endpoint = 'ZhiXuPDF-receipt-' + uuid4().hex
    lock = tmp_path / 'reader.lock'
    monkeypatch.setattr(instance, 'instance_scope', lambda: (endpoint, lock))
    router = instance.InstanceRouter(qapp)
    path = str(pdf(tmp_path / '测试.pdf'))
    window = MainWindow()
    window._task_dialog = object()  # Keep accepted requests queued during the check.
    replies = []
    write = QLocalSocket.write

    def drop_first_reply(socket, data):
        replies.append(data)
        if len(replies) == 1:
            socket.abort()
            return len(data)
        return write(socket, data)

    monkeypatch.setattr(QLocalSocket, 'write', drop_first_reply)
    command = '''
import json, sys, time
from PyQt6.QtCore import QLockFile
from PyQt6.QtNetwork import QLocalSocket
from app import instance
requests = []
write = QLocalSocket.write
def record(socket, data):
    requests.append(json.loads(data))
    return write(socket, data)
QLocalSocket.write = record
sock = QLocalSocket()
sock.connectToServer(sys.argv[1])
assert sock.waitForConnected(1000)
accepted = sys.argv[4] == 'True'
try:
    result = instance._send(sock, QLockFile(sys.argv[2]), [sys.argv[3]], time.monotonic()+2,
                            standby_only=not accepted)
except RuntimeError:
    assert not accepted
else:
    assert accepted and result
first, check = requests
assert first['paths'] == [sys.argv[3]]
assert check['id'] == first['id'] and 'paths' not in check
'''
    try:
        assert router.start_or_forward([])
        router.attach(window)
        with subprocess.Popen([sys.executable, '-c', command, endpoint, str(lock), path, str(accepted)],
                              cwd=Path(__file__).resolve().parents[1], stderr=subprocess.PIPE) as process:
            wait_until(qapp, lambda: process.poll() is not None)
            assert process.returncode == 0, process.stderr.read().decode(errors='replace')
        assert len(replies) == 2
        assert [paths for paths, _ in router.pending] == ([[path]] if accepted else [])
    finally:
        router.close()
        window._task_dialog = None
        window.close()


def test_closing_reader_releases_handoff_while_converter_stays_open(tmp_path, qapp, monkeypatch):
    from PyQt6 import sip
    from app import instance
    endpoint = 'ZhiXuPDF-test-close-' + tmp_path.name
    lock = tmp_path / 'reader-close.lock'
    monkeypatch.setattr(instance, 'instance_scope', lambda: (endpoint, lock))
    router = instance.InstanceRouter(qapp)
    replacement = instance.InstanceRouter(qapp)
    window = MainWindow()
    next_window = None
    converter = None
    try:
        assert router.start_or_forward([])
        router.attach(window)
        window.show()
        window.open_word_converter()
        converter = window._word_windows[-1]
        qapp.processEvents()
        monkeypatch.setattr(window, '_confirm_leave_all_tabs', lambda: False)
        assert not window.close()
        assert router.lock.isLocked() and router.server.isListening()
        monkeypatch.setattr(window, '_confirm_leave_all_tabs', lambda: True)
        assert window.close()
        qapp.processEvents()
        assert converter.isVisible()
        assert not router.lock.isLocked()
        assert not router.server.isListening()
        assert replacement.start_or_forward([])
        next_window = MainWindow()
        replacement.attach(next_window)
        next_window.show()
        assert next_window.open_files_in_tabs([str(pdf(tmp_path / 'reopened.pdf'))])
        assert len(next_window.ws.pages) == 1 and converter.isVisible()
        router.close()  # Later application shutdown must not release the new reader's lock.
        assert replacement.lock.isLocked() and replacement.server.isListening()
    finally:
        router.close()
        replacement.close()
        if next_window is not None:
            next_window.ws.reset()
            next_window.close()
        if converter is not None:
            converter.close()
        if not sip.isdeleted(window):
            window.close()
        qapp.processEvents()
