"""File commit helpers shared by PDF, image and Word exporters."""
from __future__ import annotations

from hashlib import sha256
import errno
import os
import shutil
import stat
import time
from pathlib import Path
from contextlib import contextmanager


class OperationCancelled(Exception):
    pass


class OutputPermissionError(PermissionError):
    """A destination cannot safely create, replace or clean up an output."""

    def __init__(self):
        from app.i18n import tr

        super().__init__(tr('这个位置没有写入权限，请换一个位置保存'))


def check_cancel(cancel):
    if cancel and cancel():
        raise OperationCancelled("任务已取消，未完成的临时文件已清理。")


def available_path(source, suffix, *, tag='', folder=None, cancel=None):
    source = Path(source)
    parent = Path(folder) if folder else source.parent
    stem = source.stem + tag
    target = parent / (stem + suffix)
    number = 2
    while os.path.lexists(target):
        check_cancel(cancel)
        target = parent / f'{stem} ({number}){suffix}'
        number += 1
    return target


@contextmanager
def cancellable_lock(lock, cancel=None):
    while not lock.acquire(timeout=.05):
        check_cancel(cancel)
    try:
        check_cancel(cancel)
        yield
    finally:
        lock.release()


def stamp(path):
    try:
        stat = os.stat(path)
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def commit_file(temp, target, expected, *, cancel=None):
    if expected is None:
        _commit_file(temp, target, expected, cancel)
        return

    from PyQt6.QtCore import QLockFile

    from app.i18n import tr

    check_cancel(cancel)
    path = Path(target).resolve()
    key = sha256(os.path.normcase(str(path)).encode('utf-8')).hexdigest()[:24]
    lock = QLockFile(str(path.parent / f'.zhixu-write-{key}.lock'))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        if lock.error() == QLockFile.LockError.LockFailedError:
            raise OSError(tr("另一个窗口正在保存到此文件，请稍后重试或另存为新文件。"))
        raise OSError(tr("无法锁定目标文件以安全覆盖，请检查保存位置或另存为新文件。"))
    try:
        _commit_file(temp, target, expected, cancel)
    finally:
        lock.unlock()


def _commit_file(temp, target, expected, cancel):
    # 新文件采用排他创建，避免检查之后出现的同名文件被替换。
    # Windows readers briefly hold newly closed files; retry handles transient locks.
    for attempt in range(20):
        check_cancel(cancel)
        if stamp(target) != expected:
            error = FileExistsError if expected is None else OSError
            raise error("目标文件在处理期间发生变化，未覆盖，请重新选择输出文件。")
        try:
            if expected is None:
                if os.name == "nt":
                    os.rename(temp, target)  # Windows rename refuses an existing target.
                else:
                    os.link(temp, target)
                    Path(temp).unlink()
            else:
                os.replace(temp, target)
            return
        except PermissionError as exc:
            code = getattr(exc, 'winerror', None)
            # MoveFileEx can return ACCESS_DENIED both for an ACL and for a
            # temporarily opened destination. Probe DELETE access without changing it.
            if os.name == 'nt' and code == 5 and expected is not None and _windows_replace_denied(target):
                raise OutputPermissionError() from exc
            if attempt == 19:
                if code not in (32, 33):  # sharing or byte-range lock violation
                    raise OutputPermissionError() from exc
                raise
            time.sleep(.05)
        except OSError as exc:
            if exc.errno == errno.EROFS:
                raise OutputPermissionError() from exc
            raise


def _windows_replace_denied(target):
    try:
        if os.lstat(target).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            return True
    except OSError:
        return False
    return _windows_delete_is_denied(target)


def _windows_delete_is_denied(target):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    delete_access = 0x00010000
    share_all = 7  # READ | WRITE | DELETE
    open_existing = 3
    open_reparse_point = 0x00200000
    handle = open_file(os.fsdecode(target), delete_access, share_all, None,
                       open_existing, open_reparse_point, None)
    if handle == ctypes.c_void_p(-1).value:
        return ctypes.get_last_error() == 5  # ACCESS_DENIED, not SHARING_VIOLATION
    kernel.CloseHandle(wintypes.HANDLE(handle))
    return False


# Windows tempfile treats PermissionError as "that random name is already a
# directory" and retries up to TMP_MAX (10000) while os.access says the parent
# is writable. os.access only sees the read-only attribute, not the ACL, so
# C:\ and other denied folders look writable and the save worker never returns.
_CREATE_ATTEMPTS = 8
_OPEN_EXCLUSIVE = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, 'O_BINARY', 0)
_DELETE_ON_CLOSE = getattr(os, 'O_TEMPORARY', 0)


def _is_permission_denial(exc):
    return isinstance(exc, PermissionError) or exc.errno == errno.EROFS


def _create_unique(directory, prefix, suffix, create, cancel):
    for attempt in range(_CREATE_ATTEMPTS):
        check_cancel(cancel)
        path = directory / f'{prefix}{os.getpid()}-{time.time_ns()}-{attempt}{suffix}'
        try:
            return path, create(path)
        except FileExistsError:
            continue
        except OSError as exc:
            if _is_permission_denial(exc):
                raise OutputPermissionError() from exc
            raise
    raise FileExistsError('Could not allocate an unused temporary path')


def require_writable_directory(directory, *, cancel=None):
    """Require create and cleanup before staging; do not leave a Windows probe."""
    check_cancel(cancel)
    directory = Path(directory or '.')
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # On Windows request DELETE at creation so failure won't leave a name
        # that the current user has no right to remove.
        probe, fd = _create_unique(directory, '.zhixu-perm-', '',
                                  lambda path: os.open(path, _OPEN_EXCLUSIVE | _DELETE_ON_CLOSE, 0o600), cancel)
        try:
            if _DELETE_ON_CLOSE:
                # The creating handle may be granted DELETE even if an inherited
                # ACL denies it on later opens. Keep automatic cleanup while
                # checking the permission a future rename/unlink actually needs.
                if _windows_delete_is_denied(probe):
                    raise OutputPermissionError()
            else:
                probe.unlink()
        finally:
            os.close(fd)
    except OutputPermissionError:
        raise
    except OSError as exc:
        if _is_permission_denial(exc):
            raise OutputPermissionError() from exc
        raise
    return directory


def output_mkstemp(directory, *, prefix='.zhixu-', suffix='', cancel=None):
    """Create one exclusive binary file. A denied folder raises immediately."""
    directory = require_writable_directory(directory, cancel=cancel)
    path, fd = _create_unique(directory, prefix, suffix, lambda path: os.open(path, _OPEN_EXCLUSIVE, 0o600), cancel)
    return fd, str(path)


def output_mkdtemp(directory, *, prefix, cancel=None):
    directory = require_writable_directory(directory, cancel=cancel)
    path, _ = _create_unique(directory, prefix, '', Path.mkdir, cancel)
    return str(path)


@contextmanager
def output_tempdir(directory, *, prefix, cancel=None):
    path = output_mkdtemp(directory, prefix=prefix, cancel=cancel)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


class _OutputTempFile:
    """The slice of NamedTemporaryFile used by download and attachment saves."""

    def __init__(self, fd, name, delete):
        self._file = os.fdopen(fd, 'w+b')
        self.name = name
        self._delete = delete
        self._closed = False

    def write(self, data):
        written = self._file.write(data)
        self._file.flush()
        return written

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._file.close()
        if self._delete:
            try:
                os.unlink(self.name)
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def output_named_temp(directory, *, prefix='', suffix='', delete=False, cancel=None):
    fd, path = output_mkstemp(directory, prefix=prefix or '.zhixu-', suffix=suffix, cancel=cancel)
    return _OutputTempFile(fd, path, delete)
