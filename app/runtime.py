"""Portable profiles are explicitly marked and never read the installed profile."""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import sys
from uuid import uuid4

from PyQt6.QtCore import QLockFile, QSettings, QStandardPaths

from app import APP_EXE_NAME, APP_IS_PRERELEASE, APP_NAME, APP_ORGANIZATION, APP_SLUG

PORTABLE_MARKER = 'portable.ini'
PORTABLE_DATA_ERROR = '绿色版的数据目录无法写入，请把整个程序文件夹移到允许写入的位置。'


def application_directory():
    return (Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False)
            else Path(__file__).resolve().parent.parent)


def portable_root(executable=None):
    folder = Path(executable).resolve().parent if executable else application_directory()
    return folder if (folder / PORTABLE_MARKER).is_file() else None


def portable_data():
    root = portable_root()
    return root / 'Data' if root else None


def is_msix() -> bool:
    """Whether the frozen app runs with a Windows package identity."""
    if sys.platform != 'win32' or not getattr(sys, 'frozen', False):
        return False
    import ctypes
    length = ctypes.c_uint32()
    error_insufficient_buffer = 122
    return ctypes.windll.kernel32.GetCurrentPackageFullName(ctypes.byref(length), None) == error_insufficient_buffer


def installed_directory():
    """Only the frozen executable at this product's registered Inno Setup location."""
    if sys.platform != 'win32' or not getattr(sys, 'frozen', False) or portable_root() is not None:
        return None
    exe = Path(sys.executable).resolve()
    if exe.name.casefold() != APP_EXE_NAME.casefold():
        return None
    import winreg
    key = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\{0E4A38D0-8475-4A57-98C2-1AD3F468A0E8}_is1'
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as entry:
                folder, _ = winreg.QueryValueEx(entry, 'InstallLocation')
            if folder and Path(folder).resolve() == exe.parent:
                return exe.parent
        except (OSError, ValueError):
            continue
    return None


def display_name():
    from app.i18n import tr
    return tr(APP_NAME) + (tr('（绿色版）') if portable_root() else '') + (tr('（预览版）') if APP_IS_PRERELEASE else '')


def prepare_profile():
    folder = portable_data()
    if folder is not None and not directory_accepts_files(folder):
        raise OSError(PORTABLE_DATA_ERROR)


def directory_accepts_files(folder: Path) -> bool:
    """当前进程能否在该目录创建并删除文件。"""
    probe = folder / f'.zhixu-write-probe-{uuid4().hex}'
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # Windows ACL may deny creation even when os.access reports writable.
        # Try an exclusive create once; tempfile may retry that denial as a collision.
        with probe.open('xb'):
            pass
        probe.unlink()
        return True
    except OSError:
        return False


def process_is_running(pid) -> bool:
    """当前用户能否确认该进程仍在运行。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        import ctypes
        # 管理员进程常常拒绝这个权限。看不到就不要继续等它的锁，否则普通启动会卡住。
        synchronize = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def settings_fallback_directory() -> Path:
    local = os.environ.get('LOCALAPPDATA')
    if local:
        return Path(local) / APP_SLUG
    return Path.home() / f'.{APP_SLUG}'


def _ini_lock_blocks(path: Path) -> bool:
    """这个 ini 的锁会不会让 QSettings.sync() 在界面线程上一直等。

    写入前 Qt 会调用没有超时的 QLockFile.lock()。锁文件删不掉时（目录只读，
    或管理员运行留下的高完整性文件）这个调用不会返回。能看到的活动进程持有锁时则继续用原文件。
    """
    if not directory_accepts_files(path.parent):
        return True
    lock_path = Path(str(path) + '.lock')
    if not lock_path.exists():
        return False
    probe = QLockFile(str(lock_path))
    probe.setStaleLockTime(0)
    if probe.tryLock(0):
        probe.unlock()
        return False
    if probe.error() != QLockFile.LockError.LockFailedError:
        return True
    try:
        locked, pid, _hostname, _application = probe.getLockInfo()
    except (TypeError, ValueError):
        return True
    if locked and process_is_running(pid):
        return False
    return True


def _copy_ini(source: Path, dest: Path) -> None:
    if dest.exists() or not source.is_file():
        return
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(source.read_bytes())
    except OSError:
        return


def _settings_file(settings: QSettings):
    """设置实际使用的 ini/conf；Windows 注册表返回 None。"""
    if sys.platform == 'win32' and settings.format() == QSettings.Format.NativeFormat:
        return None
    name = settings.fileName()
    if not name:
        return None
    path = Path(name)
    if path.suffix.lower() not in ('.ini', '.conf'):
        return None
    return path


def _usable_ini(path: Path, *, allow_external: bool) -> Path:
    alternate = path.with_name(path.stem + '.user' + path.suffix)
    if not _ini_lock_blocks(path):
        if alternate.is_file() and not _ini_lock_blocks(alternate):
            return alternate
        return path
    if not _ini_lock_blocks(alternate):
        _copy_ini(path, alternate)
        return alternate
    if not allow_external:
        return path
    fallback = settings_fallback_directory() / path.name
    if not _ini_lock_blocks(fallback):
        _copy_ini(path, fallback)
        return fallback
    return path


def preferences(factory=QSettings):
    folder = portable_data()
    if folder is not None:
        ini = _usable_ini(folder / 'preferences.ini', allow_external=False)
        settings = factory(str(ini), QSettings.Format.IniFormat)
        settings.setFallbacksEnabled(False)
        return settings
    settings = factory(QSettings.defaultFormat(), QSettings.Scope.UserScope, APP_ORGANIZATION, APP_SLUG)
    current = _settings_file(settings)
    if current is None:
        return settings
    safe = _usable_ini(current, allow_external=True)
    if os.path.normcase(str(safe)) == os.path.normcase(str(current)):
        return settings
    relocated = factory(str(safe), settings.format())
    relocated.setFallbacksEnabled(settings.fallbacksEnabled())
    return relocated


@contextmanager
def settings_lock(settings: QSettings, section: str):
    """Serialize reads and writes that must stay together across windows."""
    from app.i18n import tr

    name = settings.fileName()
    if sys.platform == 'win32' and settings.format() == QSettings.Format.NativeFormat:
        folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)) / APP_SLUG
    else:
        path = Path(name).resolve()
        folder, name = path.parent, str(path)
    folder.mkdir(parents=True, exist_ok=True)
    digest = sha256(os.path.normcase(name).encode('utf-8')).hexdigest()[:24]
    lock = QLockFile(str(folder / f'.{APP_SLUG}-{section}-{digest}.lock'))
    lock.setStaleLockTime(0)
    if not lock.tryLock(300):
        raise OSError(tr('无法同步设置，请稍后重试。'))
    try:
        yield
    finally:
        lock.unlock()
