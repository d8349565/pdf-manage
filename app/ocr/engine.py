"""Cancellable local IPC. The main application never imports inference packages."""
import atexit
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Queue
import struct
import subprocess
import sys
from threading import Lock, Thread, Timer
from time import monotonic
import weakref

from app.ocr.contracts import OCRError, OCRLine
from app.output import check_cancel


def write_raw_image(path, width, height, channels, samples):
    """Write uncompressed ZXRAW pixmap for native OCR workers (~0.3 ms vs ~45 ms PNG)."""
    header = struct.pack('<4sIIB', b'ZXRW', width, height, channels)
    with Path(path).open('wb') as stream:
        stream.write(header)
        stream.write(samples)


# Idle native/Python workers can be lent cleanly between completed jobs.
# Never share an in-flight pipe, page, cancellation callback or an OCR result between jobs.
_idle = {}
_lock = Lock()
_IDLE_SECONDS = 45
_MAX_IDLE = 3
_hooked_apps = weakref.WeakSet()


def release_idle(root=None):
    with _lock:
        for engine, (directory, timer) in list(_idle.items()):
            if root is None or directory == root:
                del _idle[engine]
                timer.cancel()
                engine.close()


atexit.register(release_idle)


def _borrow(directory, cancel):
    from app.ocr.model_manager import default_runtime_dir
    if not _idle:
        return None
    root = (Path(directory) if directory else default_runtime_dir()).resolve()
    with _lock:
        for engine, (path, timer) in list(_idle.items()):
            if path != root:
                continue
            del _idle[engine]
            timer.cancel()
            if engine.process.poll() is None and engine.messages.empty():
                engine.cancel = cancel
                return engine
            engine.close()


def _qt_app_for_parking(engine):
    """Park real engines (holding QLockFile leases) only when a Qt app owns the lifecycle."""
    if getattr(engine, 'lease', None) is None:
        return True
    qt_core = sys.modules.get('PyQt6.QtCore')
    if qt_core is None:
        return False
    app = qt_core.QCoreApplication.instance()
    if app is None:
        return False
    if app not in _hooked_apps:
        _hooked_apps.add(app)
        app.aboutToQuit.connect(release_idle)
    return True


def _park(engine):
    def expire():
        with _lock:
            # A cancelled timer may wake after a subsequent loan.
            if engine in _idle and _idle[engine][1] is timer:
                del _idle[engine]
                engine.close()

    with _lock:
        if (len(_idle) < _MAX_IDLE and engine.process is not None
                and engine.process.poll() is None and _qt_app_for_parking(engine)):
            engine.cancel = None
            timer = Timer(_IDLE_SECONDS, expire)
            timer.daemon = True
            _idle[engine] = engine.root, timer
            timer.start()
            # Keep release_idle at the top of Python's LIFO atexit stack so
            # parked leases unlock before TemporaryDirectory's weakref finalizer.
            atexit.unregister(release_idle)
            atexit.register(release_idle)
            return True
    return False


@contextmanager
def acquire_engine(directory, validated_root, cancel, *, engine_cls=None):
    """Borrow an idle verified OCR worker for this root or start a new one.
    Bypass the pool whenever a caller or test supplies a custom engine class."""
    custom = engine_cls is not None and engine_cls is not OCREngine
    if custom:
        engine = engine_cls(validated_root(), cancel)
        try:
            yield engine
        finally:
            engine.close()
        return
    engine = _borrow(directory, cancel)
    if engine is None:
        engine = OCREngine(validated_root(), cancel)
    try:
        yield engine
    except BaseException:
        engine.close()
        raise
    else:
        if not getattr(engine, 'reusable', False) or not _park(engine):
            engine.close()


@contextmanager
def naming_engine(directory, validated_root, cancel):
    with acquire_engine(directory, validated_root, cancel) as engine:
        yield engine


class OCREngine:
    def __init__(self, root, cancel=None):
        self.root = root.resolve()
        self.reusable = False
        self.cancel = cancel
        self.messages = Queue()
        self.process = None
        self.lease = None
        try:
            from app.storage import TemporaryWorkspace
            self.lease = TemporaryWorkspace('runtime')
            (Path(self.lease.name) / 'runtime-path.txt').write_text(str(root.resolve()), encoding='utf-8')
            self.process = subprocess.Popen(
                [str(root / 'runtime' / 'ZhiXuOCR.exe'), '--models', str(root / 'models')],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding='utf-8', creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                cwd=str(root), env={k: v for k, v in os.environ.items()
                                   if k not in ('PYTHONPATH', 'PYTHONHOME')})
            self.reader = Thread(target=self._read, daemon=True)
            self.reader.start()
            hello = self._receive()
            if hello.get('ready') is not True:
                raise OCRError('OCR 运行组件未就绪，请重新安装 OCR 包。')
            self.field_reader = hello.get('field_reader') == 1
            self.supports_turn = hello.get('page_turn') == 1
            self.supports_raw = hello.get('raw_input') == 1
        except Exception:
            self.close()
            raise

    def _read(self):
        try:
            while line := self.process.stdout.readline(8 * 1024 * 1024):
                self.messages.put(line)
        finally:
            self.messages.put(None)

    def _receive(self):
        # An interrupted receive can leave a late reply queued. Only a
        # successfully consumed response makes the worker lendable again.
        self.reusable = False
        deadline = monotonic() + 300
        while monotonic() < deadline:
            check_cancel(self.cancel)
            try:
                line = self.messages.get(timeout=.1)
            except Empty:
                continue
            if not line:
                raise OCRError('OCR 推理进程意外退出，请检查 OCR 包。')
            try:
                data = json.loads(line)
            except (ValueError, TypeError):
                raise OCRError('OCR 推理结果无效，请重新安装 OCR 包。') from None
            if not isinstance(data, dict):
                raise OCRError('OCR 推理结果格式不兼容。')
            self.reusable = True
            if data.get('error'):
                message = data['error']
                if isinstance(message, str):
                    # Installed workers from earlier releases can still use the old package name.
                    message = (message.replace('OCR 增强包', 'OCR 包')
                               .replace('离线增强包', '离线 OCR 包')
                               .replace('增强包', ' OCR 包').lstrip())
                raise OCRError(message)
            return data
        raise OCRError('OCR 单页处理超过 5 分钟，已停止任务。')

    def _request(self, request):
        check_cancel(self.cancel)
        if not self.reusable:
            # The previous call was interrupted before consuming its response.
            # A fallback on that pipe could pair the old text with a new page.
            raise OCRError('OCR 组件通信失败，请重新安装 OCR 包。')
        self.reusable = False
        self.process.stdin.write(json.dumps(request) + '\n')
        self.process.stdin.flush()
        return self._receive()

    def page_turn(self, image):
        try:
            turn = self._request({'image': str(image), 'page_turn': True}).get('turn')
            return turn if type(turn) is int and turn in (0, 90, 180, 270) else None
        except (OSError, TypeError):
            raise OCRError('OCR 组件通信失败，请重新安装 OCR 包。') from None

    def recognize(self, image, page_index, *, word_boxes=True, stabilize_numeric=False, fields=None):
        check_cancel(self.cancel)
        try:
            request = {'image': str(image), 'page_index': page_index, 'word_boxes': word_boxes}
            if fields is not None:
                if not self.field_reader:
                    return []
                request['fields'] = fields
            if stabilize_numeric:
                request['stabilize_numeric'] = True
            result = self._request(request)
            return [OCRLine(item['text'], tuple(item['bbox']), tuple(item['polygon']),
                            item['confidence'], item['page_index'], item.get('word_box', False))
                    for item in result['lines']]
        except (OSError, KeyError, TypeError):
            raise OCRError('OCR 组件通信失败，请重新安装 OCR 包。') from None

    def close(self):
        self.reusable = False
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            for stream in (self.process.stdin, self.process.stdout):
                if stream:
                    stream.close()
            reader = getattr(self, 'reader', None)
            if reader:
                reader.join(timeout=1)
            self.process = None
        if self.lease:
            self.lease.cleanup()
            self.lease = None
