"""Saving into a directory the user cannot write must fail immediately.

On Windows, CPython tempfile retries PermissionError up to TMP_MAX while
os.access reports the directory writable. That check ignores ACLs, so C:\\
looks writable and the save worker never returns. Use real ACLs on Windows
and a mode 0555 directory on POSIX to reproduce creation denial.
"""
from contextlib import ExitStack, contextmanager
import csv
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import tempfile
import time

import pymupdf
import pytest

MESSAGE = '这个位置没有写入权限，请换一个位置保存'


@pytest.fixture
def chinese_ui():
    from app import i18n
    previous = i18n._language
    i18n._language = 'zh-CN'
    yield
    i18n._language = previous


@contextmanager
def windows_deny(path, root, *rights):
    path = path.resolve(strict=True)
    assert path != root.resolve() and path.is_relative_to(root.resolve())
    user = subprocess.check_output(['whoami', '/user', '/fo', 'csv', '/nh'], text=True)
    sid = '*' + next(csv.reader(user.splitlines()))[1]
    try:
        subprocess.run(['icacls', str(path), '/deny', *(f'{sid}:{right}' for right in rights)],
                       check=True, capture_output=True)
        yield
    finally:
        subprocess.run(['icacls', str(path), '/remove:d', sid], check=True, capture_output=True)


@contextmanager
def readonly_dir(path, root):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        with windows_deny(path, root, '(WD,AD)'):
            yield path
        return
    path.chmod(0o555)
    try:
        yield path
    finally:
        path.chmod(0o755)


def _pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=240, height=320)
        page.insert_text((72, 72), 'Permission test')
        document.save(path)


def _under(path, root):
    candidate = Path(path)
    try:
        candidate.resolve().relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False
    return True


def _cap_creates(monkeypatch, root, limit=3):
    """Fail the test if Windows-style tempfile retries start."""
    counts = {'open': 0, 'mkdir': 0}
    real_open = os.open
    real_mkdir = os.mkdir

    def open_(path, flags, mode=0o777, *args, **kwargs):
        if _under(path, root):
            counts['open'] += 1
            if counts['open'] > limit:
                raise RuntimeError(f'写入探测被重复尝试：{path}')
        return real_open(path, flags, mode, *args, **kwargs)

    def mkdir(path, mode=0o777, *args, **kwargs):
        if _under(path, root):
            counts['mkdir'] += 1
            if counts['mkdir'] > limit:
                raise RuntimeError(f'目录创建被重复尝试：{path}')
        return real_mkdir(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, 'open', open_)
    monkeypatch.setattr(os, 'mkdir', mkdir)
    return counts


def _assert_denied(blocked, exc):
    assert str(exc) == MESSAGE
    assert not list(blocked.glob('.zhixu-perm-*'))
    assert not list(blocked.glob('.zhixu-write-*'))
    assert not list(blocked.glob('.pdfasm-*'))
    assert not list(blocked.glob('.zhixu-*'))


class _WindowsTempfileOs:
    """Show tempfile the Windows retry condition without switching pathlib to WindowsPath."""

    name = 'nt'

    def __getattr__(self, item):
        return getattr(os, item)


def _pretend_windows_tempfile(monkeypatch):
    monkeypatch.setattr(os, 'access', lambda *args, **kwargs: True)
    monkeypatch.setattr(tempfile, '_os', _WindowsTempfileOs())


def test_windows_tempfile_retries_when_access_lies(tmp_path, monkeypatch):
    blocked = tmp_path / 'denied'
    with readonly_dir(blocked, tmp_path):
        _pretend_windows_tempfile(monkeypatch)
        monkeypatch.setattr(tempfile, 'TMP_MAX', 6)
        attempts = _cap_creates(monkeypatch, blocked, limit=8)
        with pytest.raises(FileExistsError):
            tempfile.mkdtemp(prefix='.loop-', dir=blocked)
        assert attempts['mkdir'] == 6


def test_require_writable_directory_stops_on_the_first_denial(tmp_path, monkeypatch, chinese_ui):
    from app.output import require_writable_directory
    blocked = tmp_path / 'denied'
    with readonly_dir(blocked, tmp_path):
        _pretend_windows_tempfile(monkeypatch)
        attempts = _cap_creates(monkeypatch, blocked)
        started = time.monotonic()
        with pytest.raises(OSError) as caught:
            require_writable_directory(blocked)
        assert time.monotonic() - started < 2
        assert str(caught.value) == MESSAGE
        assert attempts['open'] == 1
        assert attempts['mkdir'] <= 2
        assert not list(blocked.glob('.zhixu-perm-*'))


def test_helpers_round_trip_a_writable_directory(tmp_path):
    from app.output import output_mkstemp, output_named_temp, output_tempdir, require_writable_directory
    created = require_writable_directory(tmp_path / 'nested' / 'out')
    assert created.is_dir()
    binary = b'\x00\n\r\n\x1a\xff'
    fd, path = output_mkstemp(tmp_path, prefix='.zhixu-ok-', suffix='.pdf')
    try:
        assert os.write(fd, binary) == len(binary)
    finally:
        os.close(fd)
    assert Path(path).read_bytes() == binary
    os.unlink(path)
    with output_named_temp(tmp_path, prefix='.download-', suffix='.part', delete=False) as handle:
        assert handle.write(binary) == len(binary)
        name = Path(handle.name)
    assert name.read_bytes() == binary
    name.unlink()
    with output_tempdir(tmp_path, prefix='.zhixu-dir-') as folder:
        assert Path(folder).is_dir()
        held = Path(folder)
    assert not held.exists()
    assert not list(tmp_path.rglob('.zhixu-perm-*'))


@pytest.mark.parametrize('entry', ['store', 'worker', 'groups', 'text', 'images', 'excel'])
def test_save_entries_reject_a_readonly_directory(tmp_path, chinese_ui, entry):
    from app.documentlayout import pdf_to_text
    from app.imaging import pdf_to_images
    from app.pdf2excel.converter import convert_pdf_to_excel
    from app.pdfio import PdfError, PdfStore
    from app.pdfworker import write_pdf, write_pdf_groups
    source = tmp_path / 'source.pdf'
    _pdf(source)
    store = PdfStore()
    blocked = tmp_path / 'denied'
    try:
        pages = store.load(str(source))
        with readonly_dir(blocked, tmp_path):
            started = time.monotonic()
            with pytest.raises((PdfError, OSError)) as caught:
                if entry == 'store':
                    store.write(pages, str(blocked / 'out.pdf'))
                elif entry == 'worker':
                    write_pdf(store, pages, str(blocked / 'out.pdf'))
                elif entry == 'groups':
                    write_pdf_groups(store, pages, [[0]], [str(blocked / 'part.pdf')])
                elif entry == 'text':
                    pdf_to_text(str(source), str(blocked / 'out.txt'))
                elif entry == 'images':
                    pdf_to_images(store, pages, [0], str(blocked), 'doc', 'png', 72, False,
                                  lambda *args: None, lambda: False)
                else:
                    convert_pdf_to_excel(str(source), str(blocked / 'out.xlsx'))
            assert time.monotonic() - started < 3
            _assert_denied(blocked, caught.value)
            assert source.read_bytes()  # source stays readable
    finally:
        store.close_all()


def test_worker_save_does_not_retry_when_windows_access_lies(tmp_path, monkeypatch, chinese_ui):
    from app.pdfio import PdfError, PdfStore
    from app.pdfworker import write_pdf
    source = tmp_path / 'source.pdf'
    _pdf(source)
    store = PdfStore()
    blocked = tmp_path / 'denied'
    try:
        pages = store.load(str(source))
        with readonly_dir(blocked, tmp_path):
            _pretend_windows_tempfile(monkeypatch)
            attempts = _cap_creates(monkeypatch, blocked)
            started = time.monotonic()
            with pytest.raises(PdfError) as caught:
                write_pdf(store, pages, str(blocked / 'out.pdf'))
            assert time.monotonic() - started < 3
            assert str(caught.value) == MESSAGE
            assert attempts['open'] <= 2
            assert attempts['mkdir'] <= 2
            _assert_denied(blocked, caught.value)
    finally:
        store.close_all()


def test_writable_save_still_commits(tmp_path):
    from app.pdfio import PdfStore
    from app.pdfworker import write_pdf
    source = tmp_path / 'source.pdf'
    target = tmp_path / 'saved.pdf'
    _pdf(source)
    store = PdfStore()
    try:
        result = write_pdf(store, store.load(str(source)), str(target))
        assert result.path == str(target)
        assert target.is_file() and target.stat().st_size > 0
        assert not list(tmp_path.glob('.zhixu-perm-*'))
        assert not list(tmp_path.glob('.zhixu-write-*'))
        assert not list(tmp_path.glob('.pdfasm-*'))
    finally:
        store.close_all()


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows ACLs')
@pytest.mark.parametrize('entry', ['save', 'text'])
def test_create_without_delete_refuses_output_without_leaving_files(tmp_path, chinese_ui, entry):
    from app.documentlayout import pdf_to_text
    from app.pdfio import PdfError, PdfStore
    from app.pdfworker import write_pdf

    source = tmp_path / 'source.pdf'
    _pdf(source)
    original = sha256(source.read_bytes()).digest()
    blocked = tmp_path / 'create-only'
    blocked.mkdir()
    marker = blocked / 'acl-check'
    store = PdfStore()
    try:
        pages = store.load(str(source))
        if entry == 'save':
            target = tmp_path / 'out.pdf'

            def export(destination):
                write_pdf(store, pages, str(destination))
        else:
            target = tmp_path / 'out.txt'

            def export(destination):
                pdf_to_text(str(source), str(destination))

        with windows_deny(blocked, tmp_path, '(DC)', '(OI)(IO)(DE)'):
            marker.write_bytes(b'create works')
            with pytest.raises(PermissionError):
                marker.unlink()
            with pytest.raises((PdfError, OSError)) as caught:
                export(blocked / target.name)
            assert list(blocked.iterdir()) == [marker]
            assert str(caught.value) == MESSAGE
        marker.unlink()

        export(target)
        if entry == 'save':
            with pymupdf.open(target) as saved:
                assert saved[0].get_text().strip() == 'Permission test'
        else:
            assert target.read_text(encoding='utf-8-sig').strip() == 'Permission test'
        assert sha256(source.read_bytes()).digest() == original
    finally:
        store.close_all()


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows overwrite semantics')
@pytest.mark.parametrize('protection', ['readonly', 'acl'])
def test_overwrite_denial_keeps_original_and_can_save_elsewhere(tmp_path, monkeypatch, chinese_ui, protection):
    from app.pdfio import PdfError, PdfStore
    from app.pdfworker import write_pdf

    folder = tmp_path / 'protected'
    folder.mkdir()
    source = folder / 'source.pdf'
    later = tmp_path / 'later.pdf'
    _pdf(source)
    original = sha256(source.read_bytes()).digest()
    store = PdfStore()
    real_replace = os.replace
    failures = []

    def track_replace(temp, target):
        try:
            return real_replace(temp, target)
        except PermissionError as exc:
            if Path(target) == source:
                failures.append(exc.winerror)
            raise

    monkeypatch.setattr(os, 'replace', track_replace)
    try:
        pages = [store.load(str(source))[0].rotated(90)]
        with ExitStack() as protection_scope:
            if protection == 'readonly':
                source.chmod(0o444)
                protection_scope.callback(source.chmod, 0o666)
            else:
                protection_scope.enter_context(windows_deny(folder, tmp_path, '(DC)'))
                protection_scope.enter_context(windows_deny(source, tmp_path, '(DE)'))
            with pytest.raises(PdfError) as caught:
                write_pdf(store, pages, str(source))
            assert failures == [5]
            assert str(caught.value) == MESSAGE
            assert list(folder.iterdir()) == [source]

            write_pdf(store, pages, str(later))
            with pymupdf.open(later) as saved:
                assert saved[0].rotation == 90
            assert sha256(source.read_bytes()).digest() == original
    finally:
        store.close_all()


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows overwrite semantics')
def test_group_save_keeps_completed_count_when_later_overwrite_is_denied(tmp_path, chinese_ui):
    from app.pdfio import PdfError, PdfStore
    from app.pdfworker import write_pdf_groups

    source, first, protected = (tmp_path / name for name in ('source.pdf', 'first.pdf', 'protected.pdf'))
    _pdf(source)
    _pdf(protected)
    original = sha256(protected.read_bytes()).digest()
    store = PdfStore()
    protected.chmod(0o444)
    try:
        pages = [store.load(str(source))[0].rotated(90)]
        with pytest.raises(PdfError) as caught:
            write_pdf_groups(store, pages, [[0], [0]], [str(first), str(protected)])
        assert str(caught.value) == f'已完整写出 1 个文件。\n{MESSAGE}'
        with pymupdf.open(first) as saved:
            assert saved[0].rotation == 90
        assert sha256(protected.read_bytes()).digest() == original
        assert set(tmp_path.glob('*.pdf')) == {source, first, protected}
        assert not list(tmp_path.glob('.zhixu-*'))
    finally:
        protected.chmod(0o666)
        store.close_all()


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows file sharing')
def test_worker_overwrites_after_existing_reader_releases_target(tmp_path, monkeypatch):
    from app.pdfio import PdfStore
    from app.pdfworker import write_pdf

    source = tmp_path / 'source.pdf'
    _pdf(source)
    real_replace = os.replace
    failures = []
    store = PdfStore()
    try:
        pages = [store.load(str(source))[0].rotated(90)]
        with source.open('rb') as reader:
            def replace_after_one_conflict(temp, target):
                if Path(target) == source and failures:
                    reader.close()
                try:
                    return real_replace(temp, target)
                except PermissionError as exc:
                    if Path(target) == source:
                        failures.append(exc.winerror)
                    raise

            monkeypatch.setattr(os, 'replace', replace_after_one_conflict)
            write_pdf(store, pages, str(source))
        assert failures in ([5], [32])
        with pymupdf.open(source) as saved:
            assert saved[0].rotation == 90
        assert not list(tmp_path.glob('.zhixu-*'))
    finally:
        store.close_all()


def test_group_save_does_not_treat_matching_error_text_as_a_permission_error(tmp_path, chinese_ui):
    from app.pdfio import PdfError, PdfStore
    from app.pdfworker import write_pdf_groups

    source = tmp_path / 'source.pdf'
    target = tmp_path / 'part.pdf'
    _pdf(source)
    store = PdfStore()

    def fail_progress(*args):
        raise OSError(MESSAGE)

    try:
        with pytest.raises(PdfError) as caught:
            write_pdf_groups(store, store.load(str(source)), [[0]], [str(target)],
                             progress_callback=fail_progress)
        assert str(caught.value) == f'已完整写出 0 个文件。\n{MESSAGE}'
        assert not target.exists()
    finally:
        store.close_all()


@pytest.fixture(scope='session')
def qapp():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _load_window(qapp, source):
    from PyQt6.QtCore import QThreadPool
    from PyQt6.QtTest import QTest
    from app.ui import RENDER_HIDE_DELAY_MS, RENDER_SHOW_DELAY_MS, MainWindow
    window = MainWindow()
    window._window_settings.setValue('saving/default_mode', 'overwrite')
    window._window_settings.setValue('saving/skip_overwrite_confirmation', True)
    assert window._load_one(str(source))
    window.resize(900, 640)
    window.show()
    window.refresh()
    QThreadPool.globalInstance().waitForDone(30000)
    qapp.processEvents()
    QTest.qWait(RENDER_SHOW_DELAY_MS + RENDER_HIDE_DELAY_MS + 80)
    QThreadPool.globalInstance().waitForDone(30000)
    qapp.processEvents()
    window._preview_timer.stop()
    window._detail_timer.stop()
    window._reading_timer.stop()
    return window


def _close_window(qapp, window):
    from PyQt6.QtCore import QThreadPool
    QThreadPool.globalInstance().waitForDone(30000)
    qapp.processEvents()
    for tab in window._tabs:
        tab.ws.reset()
    window.close()
    qapp.processEvents()


def _failing_save(monkeypatch, window, choose_path, *, save_as):
    from PyQt6.QtWidgets import QFileDialog, QMessageBox
    from app.progress import TaskProgressDialog
    from app.ui import run_operation
    real = run_operation

    def show_immediately(*args, **kwargs):
        kwargs.setdefault('show_delay_ms', 0)
        return real(*args, **kwargs)

    shown = []
    original_show = TaskProgressDialog.show

    def track_show(dialog):
        shown.append(dialog)
        return original_show(dialog)

    prompts = []

    def respond(box):
        prompts.append((box.windowTitle(), box.text()))
        assert window._task_dialog is None
        assert not any(dialog.isVisible() for dialog in window.findChildren(TaskProgressDialog))
        box.reject()
        return 0

    monkeypatch.setattr('app.ui.run_operation', show_immediately)
    monkeypatch.setattr(TaskProgressDialog, 'show', track_show)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', choose_path)
    monkeypatch.setattr(QMessageBox, 'exec', respond)
    started = time.monotonic()
    saved = window.save(save_as)
    elapsed = time.monotonic() - started
    assert prompts == [('保存失败', MESSAGE)]
    assert saved is False
    assert elapsed < 5
    assert shown, '进度窗应该先出现，失败后关闭'

    def closed(dialog):
        try:
            return not dialog.isVisible()
        except RuntimeError:
            return True  # deleteLater already destroyed the closed dialog.

    assert all(closed(dialog) for dialog in shown)
    assert not window._saving and window._task_dialog is None
    return shown


@pytest.mark.parametrize('mode', ['save_as', 'overwrite'])
def test_ui_save_to_readonly_directory_closes_progress_and_can_continue(
        qapp, tmp_path, monkeypatch, chinese_ui, mode):
    from PyQt6.QtWidgets import QFileDialog, QMessageBox
    if mode == 'save_as':
        source = tmp_path / 'source.pdf'
        blocked = tmp_path / 'denied'
        destination = blocked / 'copy.pdf'
        later = tmp_path / 'later.pdf'
    else:
        blocked = tmp_path / 'locked'
        source = blocked / 'source.pdf'
        destination = source
        later = blocked / 'source.pdf'
    _pdf(tmp_path / 'seed.pdf')
    if mode == 'save_as':
        (tmp_path / 'seed.pdf').replace(source)
    else:
        blocked.mkdir()
        (tmp_path / 'seed.pdf').replace(source)
    window = _load_window(qapp, source)
    original = source.read_bytes()
    try:
        window.ws.select_index(0)
        window.ws.rotate(90)
        with readonly_dir(blocked, tmp_path):
            def choose(*args, **kwargs):
                if mode == 'overwrite':
                    pytest.fail('覆盖保存不应再弹出另存为')
                return str(destination), 'PDF'
            _failing_save(monkeypatch, window, choose, save_as=mode == 'save_as')
            assert source.read_bytes() == original
            assert not list(blocked.glob('.zhixu-*'))
            assert not list(blocked.glob('.pdfasm-*'))
        assert window.ws.dirty
        window.ws.select_index(0)
        window.ws.rotate(90)
        monkeypatch.setattr(QMessageBox, 'exec', lambda box: pytest.fail(box.windowTitle() + box.text()))
        if mode == 'save_as':
            monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args, **kwargs: (str(later), 'PDF'))
            assert window.save(True) is True
            assert later.is_file()
        else:
            monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args, **kwargs: pytest.fail('覆盖保存不应再弹出另存为'))
            assert window.save(False) is True
            assert source.is_file() and source.stat().st_size > 0
        assert not window.ws.dirty
        assert not window._saving and window._task_dialog is None
        window.ws.select_index(0)
        window.ws.rotate(90)
        assert window.ws.dirty
        assert not list(Path(later).parent.glob('.zhixu-perm-*'))
    finally:
        _close_window(qapp, window)
