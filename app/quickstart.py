"""Keep one empty reader available between normal launches, never the closed document."""
import gc
import sys

from PyQt6.QtCore import QObject, QSignalBlocker, QTimer, QThreadPool, Qt
from PyQt6.QtGui import QPixmapCache
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from app import APP_NAME
from app.i18n import tr
from app.instance import InstanceRouter, opens_in_new_window
from app.startup import BENCHMARK, next_reader, observation
from app.windowactivation import show_requested_window


def park_reader(window):
    """Called only after all close checks, saves and document cleanup succeeded."""
    app = QApplication.instance()
    if app.closingDown() or not QSystemTrayIcon.isSystemTrayAvailable():
        return
    router = window._instance_router
    if router is None:
        # Independent windows may share at most one idle instance.
        try:
            router = InstanceRouter(app)
            if not router.try_attach_if_available(window):
                router.deleteLater()
                return
        except (OSError, RuntimeError):
            return
    if router.window is not window or not router.server or not router.server.isListening():
        return
    # Keep the endpoint open while Qt destroys the old reader and its children.
    standby = _Standby(router, getattr(window, '_shell_controller', None))
    router.standby = standby
    if standby.shell is not None:
        standby.shell.standby = standby
    window.destroyed.disconnect(router.close)
    window.destroyed.connect(standby.retired)
    router.window = None
    window._instance_router = None
    # A queued Qt callback can keep a deleted widget's Python wrapper alive. Release
    # its edit history and page references now, without signalling another refresh.
    for tab in window._tabs:
        with QSignalBlocker(tab.ws.undo_stack):
            tab.ws.reset()
    window._page_copy = None
    window._layout_pages = None
    window.rendering.pages = None
    window.model._indexed_pages = None
    window._page_images.clear()
    window._preview_image = None
    window.model.thumbs.clear()
    window.model.shown.clear()
    app.setQuitOnLastWindowClosed(False)
    standby.tray.show()
    if BENCHMARK:
        observation("reader_released", documents=len(window.store._sources),
                    pages=sum(len(tab.ws.pages) for tab in window._tabs),
                    undo=sum(tab.ws.undo_stack.count() for tab in window._tabs),
                    cache_entries=len(window._reading_cache.entries), page_images=len(window._page_images))


class _Standby(QObject):
    def __init__(self, router, shell):
        super().__init__(router)
        self.router = router
        self.shell = shell
        self.app = QApplication.instance()
        self.quit_on_close = self.app.quitOnLastWindowClosed()
        self.window = None
        self.menu = QMenu()
        self.tray = QSystemTrayIcon(self.app.windowIcon(), self)
        self.tray.setToolTip(tr(APP_NAME) + ' · ' + tr('快速启动'))
        self.open_action = self.menu.addAction(tr('打开纸序 PDF'))
        self.menu.setDefaultAction(self.open_action)
        self.menu.addSeparator()
        self.quit_action = self.menu.addAction(tr('完全退出'))
        self.open_action.triggered.connect(self.open)
        self.quit_action.triggered.connect(self.quit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.activated)

    def retired(self):
        # Do not construct widgets in the middle of the previous window's destructor.
        QTimer.singleShot(0, self.prepare)

    def prepare(self):
        if self.router.standby is not self:
            return
        from app.ui import MainWindow
        # Let deferred deletes and any in-flight raster job finish before collection.
        QTimer.singleShot(250, self.trim_cache)
        next_reader()
        window = MainWindow(resume_last=False, standby=True)
        window._allow_quick_start = True
        # The regular first document constructs these controls synchronously.
        # Only prepare the empty controls; never load the last file in standby.
        window._ensure_annotation_tools()
        window.ensurePolished()
        window.layout().activate()
        self.window = window
        if BENCHMARK:
            observation('standby_ready', tray=self.tray.isVisible(), documents=len(window.store._sources),
                        cache_entries=len(window._reading_cache.entries), visible=window.isVisible())
        if self.router.pending:
            self.wake()

    def trim_cache(self):
        if self.router.standby is not self:
            return
        if QThreadPool.globalInstance().activeThreadCount():
            QTimer.singleShot(500, self.trim_cache)
            return
        gc.collect()
        QPixmapCache.clear()
        tools = getattr(sys.modules.get('pymupdf'), 'TOOLS', None)
        if tools is not None:
            try:
                tools.store_shrink(100)
            except (RuntimeError, ValueError):
                pass  # The document store and the per-window caches have already closed.

    def activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.open()

    def open(self):
        if self.router.standby is self:
            self.router.enqueue([])

    def finish(self):
        self.tray.hide()
        self.menu.close()
        self.menu.deleteLater()
        self.router.standby = None
        if self.shell is not None:
            self.shell.standby = None
        self.app.setQuitOnLastWindowClosed(self.quit_on_close)
        self.deleteLater()

    def wake(self):
        if self.window is None or self.router.standby is not self:
            return
        router, window = self.router, self.window
        self.window = None
        self.finish()
        router.bind_window(window)
        if self.shell is not None:
            self.shell.track(window)
        window._instance_router = router
        window._window_settings.sync()
        if opens_in_new_window(window._window_settings):
            window.sync_window_open_mode()
        # Restore the normal startup path. A passed document takes precedence over resume.
        paths, requested_from = router.pending.popleft()
        window._opening_paths = tuple(paths)
        if paths:
            window.refresh()
        else:
            window._resume_last = True
        window.schedule_startup_tasks()
        show_requested_window(window, requested_from=requested_from)
        window.updates.start()
        if BENCHMARK:
            observation('reader_woken')
        if paths:
            window.open_startup_files(paths)

    def quit(self):
        if self.router.standby is not self:
            return
        if self.router.pending:
            self.wake()
            return
        self.router.close()
        self.finish()
        if self.window is not None:
            self.window.exit_reader()
        self.app.closeAllWindows()
        if not any(w.isVisible() and w.isWindow() and w.windowType() != Qt.WindowType.ToolTip
                   for w in self.app.topLevelWidgets()):
            self.app.quit()
