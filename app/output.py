"""File commit helpers shared by PDF, image and Word exporters."""
from __future__ import annotations

from hashlib import sha256
import os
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
