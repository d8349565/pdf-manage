"""File commit helpers shared by PDF, image and Word exporters."""
from __future__ import annotations

from hashlib import sha256
import errno
import os
import shutil
import time
from pathlib import Path
from contextlib import contextmanager


class OperationCancelled(Exception):
    pass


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
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(.05)


# Windows tempfile treats PermissionError as "that random name is already a
# directory" and retries up to TMP_MAX (10000) while os.access says the parent
# is writable. os.access only sees the read-only attribute, not the ACL, so
# C:\ and other denied folders look writable and the save worker never returns.
_CREATE_ATTEMPTS = 8


def _unwritable_location():
    from app.i18n import tr

    return OSError(tr('这个位置没有写入权限，请换一个位置保存'))


def _name_is_directory(path):
    try:
        return path.is_dir()
    except OSError:
        return False


def require_writable_directory(directory, *, cancel=None):
    """Prove the folder accepts one new file, without tempfile or os.access."""
    check_cancel(cancel)
    directory = Path(directory or '.')
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise _unwritable_location() from exc
    except OSError as exc:
        if exc.errno == errno.EROFS:
            raise _unwritable_location() from exc
        raise
    for attempt in range(_CREATE_ATTEMPTS):
        check_cancel(cancel)
        probe = directory / f'.zhixu-perm-{os.getpid()}-{time.time_ns()}-{attempt}'
        try:
            fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            continue
        except PermissionError as exc:
            if _name_is_directory(probe):
                continue
            raise _unwritable_location() from exc
        except OSError as exc:
            if exc.errno == errno.EROFS:
                raise _unwritable_location() from exc
            raise
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(probe)
        except OSError:
            pass
        return directory
    raise _unwritable_location()


def output_mkstemp(directory, *, prefix='.zhixu-', suffix='', cancel=None):
    """Create one exclusive file. A denied folder raises immediately."""
    directory = require_writable_directory(directory, cancel=cancel)
    for attempt in range(_CREATE_ATTEMPTS):
        check_cancel(cancel)
        path = directory / f'{prefix}{os.getpid()}-{time.time_ns()}-{attempt}{suffix}'
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            continue
        except PermissionError as exc:
            if _name_is_directory(path):
                continue
            raise _unwritable_location() from exc
        except OSError as exc:
            if exc.errno == errno.EROFS:
                raise _unwritable_location() from exc
            raise
        return fd, str(path)
    raise _unwritable_location()


def output_mkdtemp(directory, *, prefix, cancel=None):
    directory = require_writable_directory(directory, cancel=cancel)
    for attempt in range(_CREATE_ATTEMPTS):
        check_cancel(cancel)
        path = directory / f'{prefix}{os.getpid()}-{time.time_ns()}-{attempt}'
        try:
            path.mkdir()
        except FileExistsError:
            continue
        except PermissionError as exc:
            if _name_is_directory(path):
                continue
            raise _unwritable_location() from exc
        except OSError as exc:
            if exc.errno == errno.EROFS:
                raise _unwritable_location() from exc
            raise
        return str(path)
    raise _unwritable_location()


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
