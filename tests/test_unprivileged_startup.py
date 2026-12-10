"""普通权限启动不能因为锁或设置目录不可写而停在界面线程上。

Windows 测试对独立临时目录设置 ACL；其他系统用只读目录。锁文件路径上的非空目录
则模拟“锁已存在，但当前用户不能替换它”。
"""
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='session', autouse=True)
def qapp():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture
def readonly_directory(request):
    def make(path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform == 'win32':
            # chmod on Windows does not prevent creating children of a directory.
            account = subprocess.check_output(['whoami.exe', '/user', '/fo', 'csv', '/nh'], timeout=5)
            sid = '*' + re.search(rb'S-1-[\d-]+', account).group().decode('ascii')
            command = ['icacls.exe', str(path)]
            subprocess.run([*command, '/deny', f'{sid}:(WD,AD)'], check=True, capture_output=True, timeout=5)
            request.addfinalizer(lambda: subprocess.run(
                [*command, '/remove:d', sid], check=True, capture_output=True, timeout=5))
        else:
            original_mode = path.stat().st_mode & 0o777
            path.chmod(0o555)
            request.addfinalizer(lambda: path.chmod(original_mode))
            if os.access(path, os.W_OK):
                pytest.skip('执行账户可绕过目录写入权限')
        with pytest.raises(PermissionError):
            (path / 'permission-probe').write_bytes(b'probe')
        return path
    return make


def test_readonly_data_location_opens_without_waiting(tmp_path, qapp, monkeypatch, readonly_directory):
    from app import instance

    blocked = readonly_directory(tmp_path / 'blocked')
    monkeypatch.setattr(instance, 'portable_data', lambda: None)
    monkeypatch.setattr(instance, 'app_local_data_folder', lambda: blocked)
    router = None
    try:
        router = instance.InstanceRouter(qapp)
        started = time.monotonic()
        assert router.start_or_forward([]) is True
        elapsed = time.monotonic() - started
        assert elapsed < 1.5, elapsed
        assert router.lock.isLocked()
        lock_path = Path(router.lock.fileName())
        assert not lock_path.is_relative_to(blocked)
        assert lock_path.is_relative_to(tmp_path)
    finally:
        if router is not None:
            router.close()
        os.chmod(blocked, 0o755)


def test_empty_standard_location_does_not_lock_in_the_working_directory(tmp_path, qapp, monkeypatch):
    from app import instance

    monkeypatch.setattr(instance, 'portable_data', lambda: None)
    monkeypatch.setattr(instance.QStandardPaths, 'writableLocation', lambda *_args, **_kwargs: '')
    router = None
    try:
        router = instance.InstanceRouter(qapp)
        started = time.monotonic()
        assert router.start_or_forward([]) is True
        elapsed = time.monotonic() - started
        assert elapsed < 1.5, elapsed
        lock_path = Path(router.lock.fileName()).resolve()
        assert lock_path.is_relative_to(tmp_path)
        assert Path.cwd().resolve() not in lock_path.parents
    finally:
        if router is not None:
            router.close()


def test_undeletable_instance_lock_does_not_stall_launch(tmp_path, qapp, monkeypatch):
    from app import instance

    folder = tmp_path / 'local'
    monkeypatch.setattr(instance, 'portable_data', lambda: None)
    monkeypatch.setattr(instance, 'app_local_data_folder', lambda: folder)
    _name, wedged = instance.instance_scope()
    wedged.mkdir()
    (wedged / 'keep').write_text('x', encoding='utf-8')
    os.chmod(wedged, 0o555)
    router = None
    try:
        router = instance.InstanceRouter(qapp)
        started = time.monotonic()
        assert router.start_or_forward([]) is True
        elapsed = time.monotonic() - started
        assert elapsed < 1.5, elapsed
        assert router.lock.isLocked()
        assert Path(router.lock.fileName()) != wedged
        assert Path(router.lock.fileName()).is_relative_to(folder)
    finally:
        if router is not None:
            router.close()
        os.chmod(wedged, 0o755)


def test_live_peer_is_still_forwarded(tmp_path, qapp, monkeypatch):
    from app import instance

    folder = tmp_path / 'shared'
    monkeypatch.setattr(instance, 'portable_data', lambda: None)
    monkeypatch.setattr(instance, 'app_local_data_folder', lambda: folder)
    # 转发发生在另一个进程里：同一个进程里等待应答会堵住服务端的事件循环。
    command = '''
import sys
from pathlib import Path
from PyQt6.QtWidgets import QApplication
from app import instance
app = QApplication([])
instance.portable_data = lambda: None
instance.app_local_data_folder = lambda: Path(sys.argv[1])
router = instance.InstanceRouter(app)
raise SystemExit(0 if router.start_or_forward([]) is False else 2)
'''
    from PyQt6.QtWidgets import QWidget
    first = None
    host = QWidget()
    host._closing = False
    host._saving = False
    host._opening_paths = ()
    host._task_dialog = None
    process = None
    try:
        first = instance.InstanceRouter(qapp)
        assert first.start_or_forward([]) is True
        first.attach(host)
        started = time.monotonic()
        process = subprocess.Popen(
            [sys.executable, '-c', command, str(folder)],
            cwd=ROOT,
            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen', 'PYTHONPATH': str(ROOT)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 8
        while process.poll() is None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        out, err = process.communicate(timeout=2)
        assert process.returncode == 0, (out + err).decode(errors='replace')
        assert time.monotonic() - started < 3
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        if first is not None:
            first.close()


def test_unwritable_portable_data_reports_immediately(tmp_path, monkeypatch, readonly_directory):
    from app import instance, runtime

    root = tmp_path / 'portable'
    root.mkdir()
    (root / 'portable.ini').write_text('', encoding='utf-8')
    readonly_directory(root / 'Data')
    command = '''
import sys
from pathlib import Path
from PyQt6.QtWidgets import QMessageBox
from app import runtime, __main__

runtime.application_directory = lambda: Path(sys.argv[1])
QMessageBox.critical = lambda _parent, _title, text: print(text)
__main__.main()
'''
    result = subprocess.run(
        [sys.executable, '-c', command, str(root)], cwd=ROOT, capture_output=True,
        encoding='utf-8', env={**os.environ, 'PYTHONUTF8': '1'}, timeout=6,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert '数据目录无法写入' in result.stdout
    monkeypatch.setattr(runtime, 'application_directory', lambda: root)
    with pytest.raises(OSError, match='数据目录无法写入'):
        instance.instance_scope()


def test_readonly_settings_directory_saves_without_blocking(tmp_path, qapp, monkeypatch, readonly_directory):
    from PyQt6.QtCore import QSettings
    from app import runtime

    blocked = readonly_directory(tmp_path / 'cfg')
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(blocked))
    monkeypatch.setattr(runtime, 'portable_data', lambda: None)
    monkeypatch.setattr(runtime, 'settings_fallback_directory', lambda: tmp_path / 'fallback')
    try:
        started = time.monotonic()
        settings = runtime.preferences()
        settings.setValue('probe/edition', 'saved')
        settings.sync()
        elapsed = time.monotonic() - started
        assert elapsed < 1.5, elapsed
        assert settings.status() == QSettings.Status.NoError
        saved = Path(settings.fileName())
        assert not saved.is_relative_to(blocked)
        assert saved.is_relative_to(tmp_path)
        assert settings.value('probe/edition') == 'saved'
    finally:
        os.chmod(blocked, 0o755)


def test_undeletable_settings_lock_does_not_hang_sync(tmp_path):
    root = tmp_path / 'portable'
    root.mkdir()
    (root / 'portable.ini').write_text('', encoding='utf-8')
    data = root / 'Data'
    data.mkdir()
    ini = data / 'preferences.ini'
    ini.write_text('[General]\nkept=yes\n', encoding='utf-8')
    wedge = Path(str(ini) + '.lock')
    wedge.mkdir()
    (wedge / 'keep').write_text('x', encoding='utf-8')
    os.chmod(wedge, 0o555)
    env = {**os.environ, 'QT_QPA_PLATFORM': 'offscreen', 'PYTHONPATH': str(ROOT)}
    try:
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__)), str(root)],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=8,
            )
        except subprocess.TimeoutExpired:
            pytest.fail('QSettings.sync 在无法删除的设置锁上一直等待')
        assert result.returncode == 0, result.stdout + result.stderr
        lines = result.stdout.strip().splitlines()
        assert lines[0].endswith('preferences.user.ini')
        assert lines[1] == 'relocated'
        assert float(lines[2]) < 2
        assert ini.read_text(encoding='utf-8') == '[General]\nkept=yes\n'
        relocated = (data / 'preferences.user.ini').read_text(encoding='utf-8')
        assert 'kept' in relocated and 'relocated' in relocated
    finally:
        os.chmod(wedge, 0o755)


def test_chevron_icons_fail_open_when_temp_cannot_be_written(tmp_path, monkeypatch, readonly_directory):
    from app import themes

    blocked = readonly_directory(tmp_path / 'icons')
    previous = themes._CHEVRON_ICON_DIR
    monkeypatch.setattr(themes.tempfile, 'gettempdir', lambda: str(blocked))
    themes._CHEVRON_ICON_DIR = None
    try:
        started = time.monotonic()
        default_url, disabled_url = themes.ensure_chevron_icons()
        assert time.monotonic() - started < 1.5
        assert default_url and disabled_url
    finally:
        themes._CHEVRON_ICON_DIR = previous
        os.chmod(blocked, 0o755)


def _sync_wedged_portable(folder: str) -> None:
    from PyQt6.QtCore import QSettings
    from PyQt6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from app import runtime

    runtime.application_directory = lambda: Path(folder)
    started = time.monotonic()
    settings = runtime.preferences()
    settings.setValue('probe/edition', 'relocated')
    settings.sync()
    if settings.status() != QSettings.Status.NoError:
        raise SystemExit(f'bad status {settings.status()} file={settings.fileName()}')
    print(settings.fileName())
    print(settings.value('probe/edition'))
    print(f'{time.monotonic() - started:.3f}')


if __name__ == '__main__':
    _sync_wedged_portable(sys.argv[1])
