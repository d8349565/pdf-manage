"""资源管理器多选入口：进程外 COM 接收完整文件列表，不加载进 Explorer。"""
from __future__ import annotations
from app.i18n import tr

import pythoncom
import win32con
from win32com.shell import shell, shellcon
from win32com.server import factory
from PyQt6.QtCore import QObject, QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import QMessageBox

from app.windowactivation import show_requested_window
from app.windows_integration import IMAGE_PDF_CLSID, PDF_MERGE_CLSID, PDF_OPEN_CLSID, PDF_PRINT_CLSID, WORD_PDF_CLSID

_controller = None
_FORMAT = (win32con.CF_HDROP, None, pythoncom.DVASPECT_CONTENT, -1, pythoncom.TYMED_HGLOBAL)


class MergeDropTarget:
    _reg_clsid_ = PDF_MERGE_CLSID
    _com_interfaces_ = [pythoncom.IID_IDropTarget]
    _public_methods_ = ["DragEnter", "DragOver", "DragLeave", "Drop"]

    def __init__(self):
        self._supported = False

    @staticmethod
    def _effect(effect):
        # 文件只读入工作区，绝不从资源管理器移动或删除来源。
        return (effect & shellcon.DROPEFFECT_COPY) or (effect & shellcon.DROPEFFECT_LINK)

    def DragEnter(self, data, key_state, point, effect):
        try:
            data.QueryGetData(_FORMAT)
            self._supported = True
        except pythoncom.com_error:
            self._supported = False
        return self._effect(effect) if self._supported else 0

    def DragOver(self, key_state, point, effect):
        return self._effect(effect) if self._supported else 0

    def DragLeave(self):
        self._supported = False

    def Drop(self, data, key_state, point, effect):
        if _controller is None:
            return 0
        try:
            medium = data.GetData(_FORMAT)
            paths = [shell.DragQueryFile(medium.data_handle, i)
                     for i in range(shell.DragQueryFile(medium.data_handle, -1))]
            if not paths:
                raise ValueError("没有收到所选文件，请重新选择文件。")
        except Exception as exc:
            _controller.failed.emit(f"无法接收资源管理器所选文件：{exc}")
            return 0
        _controller.requested.emit(paths)
        return self._effect(effect)


class _ShellController(QObject):
    requested = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, application, mode="merge"):
        super().__init__(application)
        self.application = application
        self.mode = mode
        self.windows = []
        self.standby = None
        self.requested.connect(self.open_files, Qt.ConnectionType.QueuedConnection)
        self.failed.connect(self.show_error, Qt.ConnectionType.QueuedConnection)
        self.idle_timer = QTimer(self)
        self.idle_timer.setSingleShot(True)
        self.idle_timer.setInterval(60000)
        self.idle_timer.timeout.connect(application.quit)
        self.idle_timer.start()

    def _open_in_tabs(self, paths):
        from app.instance import InstanceRouter, opens_in_new_window
        from app.runtime import preferences

        if self.standby is not None:
            # Never block this GUI thread waiting for its own local server.
            self.standby.router.enqueue(paths)
            return None
        router = None
        prefs = preferences()
        if not opens_in_new_window(prefs):
            # A previous Explorer invocation can itself own the single-instance lock.
            for window in self.windows:
                if window._instance_router is not None and not window._closing:
                    window._instance_router.enqueue(paths)
                    return None
            router = InstanceRouter(self.application)
            if not router.start_or_forward(paths):
                router.deleteLater()
                return None
        else:
            from app.instance import forward_if_running, quick_start_enabled
            if quick_start_enabled(prefs) and forward_if_running(paths):
                return None
        from app.ui import MainWindow
        window = MainWindow(opening_paths=paths)
        if router:
            try:
                router.attach(window)
            except RuntimeError:
                window.close()
                router.deleteLater()
                raise
            window._instance_router = router
        return window

    def open_files(self, paths):
        self.idle_timer.stop()
        if self.mode == "open":
            try:
                window = self._open_in_tabs(paths)
            except (OSError, RuntimeError) as exc:
                self.show_error(str(exc))
                return
            if window is None:
                if not self.windows and self.standby is None:
                    self.idle_timer.start()
                return
        elif self.mode == "images":
            from app.imagequick import ImageQuickDialog
            window = ImageQuickDialog(paths, "pdf")
        elif self.mode == "word":
            from app.wordui import WordConverterWindow
            window = WordConverterWindow(paths)
        elif self.mode == "print":
            from app.printing import PrintDialog
            window = PrintDialog.for_files(None, paths)
        else:
            from app.ui import MainWindow
            window = MainWindow(opening_paths=paths)
        self.track(window)
        show_requested_window(window)
        if self.mode in ("merge", "open"):
            window.updates.start()
            # COM 回调立即返回，读取和错误反馈交给窗口的正常加载流程。
            QTimer.singleShot(0, lambda: window.open_startup_files(paths, "merge" if self.mode == "merge" else ""))

    def track(self, window):
        if self.mode == "open":
            window._allow_quick_start = True
            window._shell_controller = self
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.windows.append(window)
        window.destroyed.connect(lambda _=None, w=window: self.forget(w))

    def forget(self, window):
        self.windows.remove(window)
        if not self.windows and self.standby is None:
            self.idle_timer.start()

    def show_error(self, message):
        title = tr('右键入口无法启动') if self.mode in ("open", "word", "print") else tr('无法打开合并入口')
        QMessageBox.warning(None, title, message)
        if not self.windows and self.standby is None:
            self.idle_timer.start()


def serve(application, *, clsid=None, mode="merge") -> int:
    global _controller
    pythoncom.CoInitialize()
    clsid = clsid or {"images": IMAGE_PDF_CLSID, "word": WORD_PDF_CLSID,
                      "print": PDF_PRINT_CLSID, "open": PDF_OPEN_CLSID}.get(mode, PDF_MERGE_CLSID)
    MergeDropTarget._reg_clsid_ = clsid
    registrations = []
    application.setQuitOnLastWindowClosed(False)
    _controller = _ShellController(application, mode)
    pump = QTimer(_controller)
    pump.setInterval(20)
    pump.timeout.connect(pythoncom.PumpWaitingMessages)
    try:
        registrations = factory.RegisterClassFactories([clsid])
        pythoncom.CoResumeClassObjects()
        pump.start()
        return application.exec()
    finally:
        pump.stop()
        factory.RevokeClassFactories(registrations)
        _controller = None
        pythoncom.CoUninitialize()
