"""One private, lower-priority recognition process per workflow batch.

The window keeps the source checks and the final writer. The worker can only
make a scratch OCR copy or return field readings. No credentials in job files.
"""
from __future__ import annotations

from dataclasses import replace
import multiprocessing
import os
import sys
import threading
from time import monotonic
from uuid import uuid4

from app.i18n import tr
from app.ocr.contracts import OCRError
from app.output import OperationCancelled, check_cancel
from app.pdfio import PdfError


class RecognitionUnavailable(PdfError):
    """A worker failure applies to the entire request, not an individual page."""


def _recognize(args, report, cancel):
    from app.ocr.named_split import recognize_groups
    from app.pdfio import PdfStore
    from app.workflowlibrary import load_profiles
    path, password, read, groups, manual, index = args
    profiles = load_profiles(read)
    if index is not None:
        profiles = (replace(profiles[index], keywords=()),)
    store = PdfStore()
    try:
        pages = store.load(path, password, cancel=cancel)
        return recognize_groups(store, pages, groups, profiles, report, cancel,
                                auto_rotate=read['rotate'], manual_turns=manual)
    finally:
        store.close_all()


def _serve(pipe, stopped):
    from PyQt6.QtCore import QCoreApplication
    from app.runtime import preferences
    from app.i18n import initialize_language
    from app.ocr.engine import release_idle
    from app.ocr.service import run_ocr
    # Keep the existing OCR engine pool alive between files of this batch.
    app = QCoreApplication.instance() or QCoreApplication([sys.executable])
    initialize_language(preferences(), app)
    if os.name == 'nt':
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        kernel.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
        # BELOW_NORMAL_PRIORITY_CLASS lets interactive reader work take precedence.
        kernel.SetPriorityClass(kernel.GetCurrentProcess(), 0x4000)
    lock = threading.Lock()
    last = 0.

    def report(current, total, message):
        nonlocal last
        with lock:
            now = monotonic()
            if now - last >= .08 or (total and current == total):
                pipe.send(('progress', (current, total, str(message))))
                last = now

    try:
        while True:
            operation, args = pipe.recv()
            last = 0.
            try:
                check_cancel(stopped.is_set)
                if operation == 'ocr':
                    result = run_ocr(*args, progress_callback=report, cancel_check=stopped.is_set)
                elif operation == 'fields':
                    result = _recognize(args, report, stopped.is_set)
                else:
                    raise ValueError(tr('工作流配置无效。'))
                pipe.send(('result', result))
                del result
            except OperationCancelled:
                pipe.send(('cancelled', ''))
            except OCRError as exc:
                pipe.send(('ocr_error', str(exc)))
            except (OSError, ValueError, RuntimeError, PdfError) as exc:
                pipe.send(('error', str(exc)))
            finally:
                del args
    except (EOFError, BrokenPipeError):
        pass
    finally:
        release_idle()
        pipe.close()


def _reap(child, job):
    try:
        child.join(3)
        if child.is_alive():
            child.terminate()
            child.join()
        child.close()
    finally:
        if job is not None:
            job.Close()


class RecognitionWorker:
    def __init__(self):
        self.pipe = self.child = self.job = self.stopped = None

    def _start(self):
        ctx = multiprocessing.get_context('spawn')
        parent, child = ctx.Pipe()
        stopped = ctx.Event()
        proc = ctx.Process(target=_serve, args=(child, stopped), name='ZhiXuRecognition')
        try:
            proc.start()
        except Exception:
            parent.close()
            raise
        finally:
            child.close()
        self.pipe, self.child, self.stopped = parent, proc, stopped
        if os.name == 'nt':
            # As with the PDF worker, an interrupted task must not orphan an OCR engine.
            import win32api
            import win32con
            import win32job
            job = None
            try:
                # pywin32 requires a string for the name. Each OCR process
                # needs a distinct job so closing one batch cannot kill another.
                job = win32job.CreateJobObject(None, 'ZhiXuWorkflowOCR-' + uuid4().hex)
                info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
                info['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
                handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, proc.pid)
                try:
                    win32job.AssignProcessToJobObject(job, handle)
                finally:
                    handle.Close()
                self.job = job
            except (OSError, win32api.error):
                # Some packaged hosts already constrain children to an outer job.
                if job is not None:
                    job.Close()
                self.job = None

    def run(self, operation, args, progress, cancel):
        check_cancel(cancel)
        if self.child is None:
            try:
                self._start()
            except Exception as exc:
                # Never leave a half-started worker or let a platform binding
                # error escape into the Qt event dispatcher.
                self.close(wait=True)
                raise RecognitionUnavailable(tr('无法启动识别进程，请重试。原文件已保留。')) from exc
        try:
            self.pipe.send((operation, args))
            while True:
                check_cancel(cancel)
                if not self.pipe.poll(.06):
                    if not self.child.is_alive():
                        raise EOFError
                    continue
                kind, value = self.pipe.recv()
                if kind == 'progress':
                    if progress:
                        progress(*value)
                elif kind == 'result':
                    return value
                elif kind == 'cancelled':
                    raise OperationCancelled(tr('已取消'))
                elif kind == 'ocr_error':
                    raise OCRError(value)
                else:
                    raise PdfError(value)
        except OperationCancelled:
            self.stopped.set()
            self.close(wait=True)
            raise
        except (EOFError, OSError) as exc:
            self.close(wait=True)
            raise RecognitionUnavailable(tr('识别进程已退出。请重试，原文件已保留。')) from exc

    def close(self, *, wait=False):
        if self.child is None:
            return
        self.pipe.close()
        args = self.child, self.job
        self.pipe = self.child = self.job = self.stopped = None
        if wait:
            _reap(*args)
        else:
            # The final reader/writer has finished. Do not join a retiring
            # model process in the user interface's event loop.
            threading.Thread(target=_reap, args=args, daemon=True).start()
