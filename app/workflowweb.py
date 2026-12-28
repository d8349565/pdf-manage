"""Windows host for the workflow editor. Only a fixed, bundled local page is loaded."""
from __future__ import annotations

import base64
import ctypes
from functools import lru_cache
from hashlib import sha256
import itertools
import json
import os
from pathlib import Path
import re
import sys
from weakref import WeakValueDictionary

from PyQt6.QtCore import QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from app.i18n import tr
from app.storage import data_directory

_ASSETS = Path(__file__).resolve().parent / 'workflow_web'
_VIEWERS = WeakValueDictionary()
_TOKENS = itertools.count(1)
_CALLBACK = ctypes.CFUNCTYPE(None, ctypes.c_size_t, ctypes.c_char_p)


@_CALLBACK
def _message(token, raw):
    # Never enter a nested Qt event loop inside a WebView2 COM callback.
    view = _VIEWERS.get(token)
    if view is not None and raw:
        view.received.emit(raw if len(raw) <= 2_000_000 else b'{"event":"oversize"}')


@lru_cache(maxsize=1)
def _native():
    path = (_ASSETS if getattr(sys, 'frozen', False) else
            _ASSETS.parents[1] / 'build' / 'workflow-webview' / 'release')
    dll = ctypes.CDLL(str(path / 'zhixu_webview.dll'))
    ptr, string = ctypes.c_void_p, ctypes.c_char_p
    dll.zx_create.argtypes = [ctypes.c_size_t, string, string, _CALLBACK, ctypes.c_size_t]
    dll.zx_create.restype = ptr
    dll.zx_resize.argtypes = [ptr, ctypes.c_int, ctypes.c_int]
    dll.zx_post.argtypes = [ptr, string]
    dll.zx_focus.argtypes = [ptr]
    dll.zx_destroy.argtypes = [ptr]
    for fn in (dll.zx_resize, dll.zx_post, dll.zx_focus, dll.zx_destroy):
        fn.restype = None
    return dll


def interface_messages(js):
    """Literal calls only. The same keys are used by packaging/sync_translations.py."""
    return {m[1]: js.count('\n', 0, m.start()) + 1
            for m in re.finditer(r"""\bt\(\s*['"]([^'"\n]+)['"]\s*[,)]""", js)}


def local_page():
    html, css, js = ((_ASSETS / ('editor.' + ext)).read_text('utf-8')
                     for ext in ('html', 'css', 'js'))
    # Keep user values out of HTML and executable JavaScript. All dynamic data
    # is delivered separately with PostWebMessageAsJson.
    digest = base64.b64encode(sha256(js.encode()).digest()).decode('ascii')
    policy = (f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; "
              "img-src data:; base-uri 'none'; form-action 'none'; frame-src 'none'")
    html = html.replace('<head>', '<head><meta http-equiv="Content-Security-Policy" content="' + policy + '">', 1)
    if html.count('<!--STYLE-->') != 1 or html.count('<!--SCRIPT-->') != 1 or policy not in html:
        raise ValueError('Invalid editor resources')
    page = html.replace('<!--STYLE-->', '<style>' + css + '</style>').replace(
        '<!--SCRIPT-->', '<script>' + js + '</script>')
    return page.encode('utf-8'), {key: tr(key) for key in interface_messages(js)}


def _release(token, handle):
    _VIEWERS.pop(token, None)
    if handle:
        _native().zx_destroy(handle)


class WorkflowWebView(QWidget):
    received = pyqtSignal(bytes)
    availabilityChanged = pyqtSignal()
    filesDropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.ready = False
        self.failed = False
        self.handle = None
        self.token = next(_TOKENS)
        self.messages = {}
        self.setMinimumSize(640, 400)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.message = QLabel(tr('正在加载…'), self)
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        QVBoxLayout(self).addWidget(self.message)
        self.received.connect(self._receive, Qt.ConnectionType.QueuedConnection)
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(self._failed)
        self._started = False

    def showEvent(self, event):
        super().showEvent(event)
        if not self._started:
            self._started = True
            QTimer.singleShot(0, self._start)

    def _start(self):
        if not self.isVisible():
            self._started = False
            return
        if os.name != 'nt' or QApplication.platformName() != 'windows':
            self._failed()
            return
        try:
            page, self.messages = local_page()
            directory = data_directory() / 'workflow-webview'
            directory.mkdir(parents=True, exist_ok=True)
            self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
            _VIEWERS[self.token] = self
            self.handle = _native().zx_create(int(self.winId()), str(directory).encode('utf-8'),
                                              page, _message, self.token)
        except (OSError, ValueError, AttributeError, RuntimeError, ctypes.ArgumentError):
            self._failed()
            return
        if not self.handle:
            self._failed()
            return
        # Do not capture self: the C++ widget can be destroyed with its parent.
        token, handle = self.token, self.handle
        self.destroyed.connect(lambda: _release(token, handle))
        self.timeout.start(20000)
        self._resize()

    def shutdown(self):
        self.timeout.stop()
        _release(self.token, self.handle)
        self.handle = None
        self.ready = False

    def _failed(self):
        self.failed = True
        self.shutdown()
        self.message.setText(tr('工作流界面未能启动。请安装或修复 Microsoft Edge WebView2 运行时，并检查程序文件。'))
        self.message.show()
        self.availabilityChanged.emit()

    def _receive(self, raw):
        if not self.handle:
            return
        # The bridge emits this non-JSON frame exclusively for OS file objects.
        # A page message containing a path is never a file selection.
        if raw.startswith(b'\x1ePDF'):
            if self.ready and self.isVisible() and self.isEnabled() and self.window().isEnabled():
                try:
                    files = raw.decode('utf-8').split('\n')[1:]
                except UnicodeError:
                    files = []
                if files and all(Path(p).is_absolute() and Path(p).suffix.lower() == '.pdf' for p in files):
                    self.filesDropped.emit(files)
                else:
                    self.post(dict(event='badDrop'))
            return
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(payload, dict):
            return
        if payload.get('event') == 'oversize':
            self.page_ready()
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, tr('我的工作流'), tr('配置过大，请减少方案或字段后再保存。'))
        elif payload.get('event') == 'fatal':
            self._failed()
        elif payload.get('event') == 'ready':
            self.timeout.stop()
            self.ready = True
            self.message.hide()
            self._resize()
            self.page_ready()
            self.availabilityChanged.emit()
        elif self.ready and self.isVisible() and self.isEnabled():
            self.on_message(payload)

    def post(self, payload):
        if self.ready and self.handle:
            _native().zx_post(self.handle, json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8'))

    def _resize(self):
        if self.handle:
            scale = self.devicePixelRatioF()
            _native().zx_resize(self.handle, round(self.width()*scale), round(self.height()*scale))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if self.handle and self.ready:
            _native().zx_focus(self.handle)
