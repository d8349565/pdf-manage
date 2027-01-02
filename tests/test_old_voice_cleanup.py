"""Only generated files in the test profile are ever eligible for these operations."""
import hashlib
import os
from pathlib import Path

import pytest
from PyQt6.QtCore import QSettings, QTimer, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMainWindow, QMessageBox

from app import oldvoice, oldvoiceui

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows installed voice package')


@pytest.fixture
def package(tmp_path, monkeypatch):
    profile = tmp_path / '独立配置'
    root = profile / 'voices' / 'matcha-zh-en-1'
    root.mkdir(parents=True)
    monkeypatch.setattr(oldvoice.storage, 'data_directory', lambda: profile)
    expected = {}
    for i, name in enumerate(oldvoice.FILES):
        payload = f'generated {i}'.encode()
        (root / name).write_bytes(payload)
        expected[name] = hashlib.sha256(payload).hexdigest()
    # Real names alone are not evidence that a file is part of the application.
    assert oldvoice.inspect_package() is None
    monkeypatch.setattr(oldvoice, 'FILES', expected)
    return root


def test_only_original_files_removed_not_extras_or_other_profiles(package, tmp_path):
    extras = [package / '工作笔记.txt', package / 'files' / 'tokens.txt',
              package.parent / 'personal.onnx', tmp_path / 'ZhiXuPDF-Voice-win-x64.zip',
              tmp_path / 'other' / 'voices' / package.name / 'lexicon.txt']
    for path in extras:
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b'private')
    found = oldvoice.inspect_package()
    assert len(found.identities) == 9
    assert found.size == sum((package / name).stat().st_size for name in oldvoice.FILES)
    oldvoice.remove_package(found)
    assert all(not (package / name).exists() for name in oldvoice.FILES)
    assert all(path.read_bytes() == b'private' for path in extras)
    assert oldvoice.inspect_package() is None


@pytest.mark.parametrize('kind', ['missing', 'changed', 'hardlink', 'stream', 'replaced', 'other-profile'])
def test_changes_after_prompt_prevent_all_deletions(package, tmp_path, monkeypatch, kind):
    approved = oldvoice.inspect_package()
    file = package / 'tokens.txt'
    if kind == 'changed':
        file.write_bytes(b'x' * file.stat().st_size)
    elif kind == 'missing':
        file.rename(package / 'moved.txt')
    elif kind == 'hardlink':
        os.link(file, tmp_path / 'user-link.txt')
    elif kind == 'stream':
        Path(str(file) + ':extra').write_bytes(b'not part of the package')
    elif kind == 'replaced':
        original = file.rename(package / 'backup.txt')
        file.write_bytes(original.read_bytes())
    else:
        monkeypatch.setattr(oldvoice.storage, 'data_directory', lambda: tmp_path / 'other-profile')
    if kind != 'replaced':
        assert oldvoice.inspect_package() is None
    with pytest.raises(OSError):
        oldvoice.remove_package(approved)
    assert all((package / name).is_file() for name in oldvoice.FILES if name != file.name)
    assert file.exists() == (kind != 'missing')


def test_in_use_file_blocks_the_batch(package):
    approved = oldvoice.inspect_package()
    with (package / 'phone-zh.fst').open('rb'):
        with pytest.raises(OSError):
            oldvoice.remove_package(approved)
    assert oldvoice.inspect_package() == approved


@pytest.mark.parametrize('parent', [False, True])
def test_rejects_reparse_points_even_when_the_original_folder_is_the_target(package, parent):
    import _winapi
    approved = oldvoice.inspect_package()
    link = package.parent if parent else package
    real = link.rename(link.with_name('safe-target'))
    _winapi.CreateJunction(str(real), str(link))
    try:
        assert oldvoice.inspect_package() is None
        with pytest.raises(OSError):
            oldvoice.remove_package(approved)
    finally:
        link.rmdir()  # only this test's junction
        real.rename(link)
    assert oldvoice.inspect_package() == approved


def test_cancel_pending_deletions_if_a_later_mark_fails(package, monkeypatch):
    approved = oldvoice.inspect_package()
    original = oldvoice.files.SetFileInformationByHandle
    marked = []

    def fail_late(handle, kind, delete):
        if delete and len(marked) == 4:
            raise OSError('unable to mark')
        original(handle, kind, delete)
        if delete:
            marked.append(handle)

    monkeypatch.setattr(oldvoice.files, 'SetFileInformationByHandle', fail_late)
    with pytest.raises(OSError):
        oldvoice.remove_package(approved)
    assert len(marked) == 4 and oldvoice.inspect_package() == approved


@pytest.fixture
def window(tmp_path):
    app = QApplication.instance() or QApplication([])
    win = QMainWindow()
    win._window_settings = QSettings(str(tmp_path / 'profile.ini'), QSettings.Format.IniFormat)
    win._closing = win._opening_paths = win._saving = False
    win.show()
    QTest.qWait(30)
    yield win
    win.close()
    app.processEvents()


@pytest.mark.parametrize('choice', ['keep', 'escape', 'enter', 'close', 'remove'])
def test_only_explicit_remove_allows_deletion(window, package, choice, monkeypatch):
    approved = oldvoice.inspect_package()
    observations = []

    def choose():
        box = QApplication.activeModalWidget()
        if not isinstance(box, oldvoiceui.CleanupDialog):
            return
        observations.append((box.keep.isDefault(), box.keep.hasFocus(), box.remove.height() == box.keep.height(),
                             box.remove.y() == box.keep.y()))
        if choice in ('keep', 'remove'):
            getattr(box, choice).click()
        elif choice == 'close':
            box.close()
        else:
            QTest.keyClick(box, Qt.Key.Key_Escape if choice == 'escape' else Qt.Key.Key_Return)

    QTimer.singleShot(50, choose)
    oldvoiceui._offer(window, approved)
    assert observations == [(True, True, True, True)]
    assert (oldvoice.inspect_package() is None) == (choice == 'remove')
    expected = 'removed' if choice == 'remove' else 'keep'
    assert window._window_settings.value(oldvoiceui._DECISION) == expected
    monkeypatch.setattr(oldvoiceui, '_question', lambda *_: pytest.fail('repeated question'))
    oldvoiceui._offer(window, approved)


def test_no_prompt_when_missing_or_already_handled(window, monkeypatch):
    monkeypatch.setattr(oldvoiceui, '_question', lambda *_: pytest.fail('unexpected question'))
    reminder = oldvoiceui._Reminder(window)
    reminder._ready(None)
    window._window_settings.setValue(oldvoiceui._DECISION, 'keep')
    monkeypatch.setattr(oldvoiceui, '_Reminder', lambda *_: pytest.fail('unnecessary disk check'))
    oldvoiceui.schedule(window)


def test_change_during_confirmation_warns_and_keeps_all_files(window, package, monkeypatch):
    original = oldvoice.inspect_package()

    def replace_file(*args):
        (package / 'tokens.txt').write_bytes(b'changed after inspection')
        return True

    warnings = []
    monkeypatch.setattr(oldvoiceui, '_question', replace_file)
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a: warnings.append(a))
    oldvoiceui._offer(window, original)
    assert warnings and not window._window_settings.contains(oldvoiceui._DECISION)
    assert all((package / name).exists() for name in oldvoice.FILES)
