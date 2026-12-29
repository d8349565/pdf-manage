"""The reader and the workflow own independent Qt event loops and PDF stores.

Only local child handles are inherited. No documents, passwords or paths are
placed in command line options. The reader stays the sole Explorer open target.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import sys
from threading import Event, Thread

from PyQt6.QtCore import QEventLoop, QTimer

from app.i18n import tr


def unsaved_paths(host):
    paths = set()
    for tab in host._tabs:
        ws = tab.ws
        if ws.dirty:
            if ws.path:
                paths.add(str(ws.path))
            paths.update(str(page.source_path) for page in ws.pages if page.source_path)
    return paths


def launch(host, paths, shortcut):
    """One workflow process per reader, including launches from home buttons."""
    from PyQt6.QtWidgets import QMessageBox

    if getattr(host, '_closing', False) or getattr(host, '_workflow_waiting', False):
        return
    host._window_settings.sync()
    current = str(host.ws.path) if host.ws.pages and host.ws.path else ''
    opts = getattr(host, 'split_options', None)
    split = (opts.mode_group.checkedId(), opts.count.value(), opts.range.text()) if opts else None
    request = (current, split, list(paths), shortcut)
    session = getattr(host, '_workflow_session', None)
    if session is not None and session.process.is_alive():
        session.forward(request)
        return
    if session is not None:
        session.retire()
    try:
        host._workflow_session = _Session(host, request)
    except (OSError, RuntimeError) as exc:
        QMessageBox.warning(host, tr('我的工作流'), str(exc))


class _Session:
    """Coordinate owner shutdown without joining a worker on the reader UI thread."""

    def __init__(self, host, request):
        from PyQt6.QtWidgets import QApplication

        self.host = host
        self.intent = None
        self.retired = False
        self._sending = None
        self._send_failed = Event()
        ctx = multiprocessing.get_context('spawn')
        self.stop = ctx.Event()
        self.server, client = ctx.Pipe()
        incoming, self.commands = ctx.Pipe(duplex=False)
        self.process = ctx.Process(target=_window, args=(client, *request, incoming, self.stop),
                                   name='ZhiXuWorkflow')
        try:
            self.process.start()
        except Exception:
            self.server.close()
            self.commands.close()
            raise
        finally:
            incoming.close()
            client.close()
        self.timer = QTimer(host)
        self.timer.setInterval(90)
        self.timer.timeout.connect(self.poll)
        self.timer.destroyed.connect(self.disconnect)
        self.shutdown = QApplication.instance().aboutToQuit.connect(self.disconnect)
        self.timer.start()

    def forward(self, request):
        if self.intent is not None:
            return
        if self._sending is not None and self._sending.is_alive():
            # Do not queue a second drop behind a slow or modal child: the
            # earlier request may already be on its way to a printer.
            self.host.statusBar().showMessage(tr('当前工作流仍在使用，本次未添加文件。'), 6000)
            return
        try:
            if sys.platform == 'win32':
                import ctypes
                ctypes.windll.user32.AllowSetForegroundWindow(self.process.pid)
            # A large path list may exceed the pipe buffer. Keep serialization
            # and the blocking write out of the reader's GUI thread.
            self._sending = Thread(target=self._send_request,
                                   args=(self.commands, request, self._send_failed),
                                   daemon=True, name='WorkflowForward')
            self._sending.start()
        except (OSError, RuntimeError, ValueError):
            self.host.statusBar().showMessage(tr('工作流正在关闭，请稍后再打开。'), 4500)

    @staticmethod
    def _send_request(commands, request, failed):
        try:
            commands.send(request)
        except (OSError, EOFError, ValueError):
            failed.set()

    def request_close(self):
        # Window close also runs when quick start parks the reader in the tray.
        if not self.process.is_alive():
            self.retire()
            return False
        host = self.host
        self.intent = (getattr(host, '_exiting', False), getattr(host, '_pending_installer', None))
        host._workflow_waiting = True
        host.setEnabled(False)
        self.stop.set()
        return True

    def disconnect(self):
        # Also covers session shutdown and destruction of the owning window.
        self.stop.set()
        self.commands.close()
        self.server.close()

    def refresh(self):
        host = self.host
        host._window_settings.sync()
        if host.preview_empty is not None and host.preview_empty.isVisible():
            host.preview_empty.refresh_workflows()

    def poll(self):
        if self.retired:
            return
        if self._send_failed.is_set():
            self._send_failed.clear()
            self.host.statusBar().showMessage(tr('工作流正在关闭，请稍后再打开。'), 4500)
        try:
            if not self.server.closed and self.server.poll():
                request = self.server.recv_bytes(32)
                if request.startswith(b'dirty:'):
                    raw = json.dumps(sorted(unsaved_paths(self.host))).encode('utf-8')
                    self.server.send_bytes(request + b'\n' + raw)
                elif request == b'changed':
                    self.refresh()
                elif request == b'keep' and self.intent is not None:
                    self.intent = None
                    self.host._workflow_waiting = False
                    self.host.setEnabled(True)
                elif request == b'busy':
                    self.host.statusBar().showMessage(tr('当前工作流仍在使用，本次未添加文件。'), 6000)
        except (EOFError, OSError):
            self.server.close()
        if not self.process.is_alive():
            self.retire()

    def retire(self):
        from PyQt6.QtWidgets import QApplication

        if self.retired:
            return
        self.retired = True
        self.timer.stop()
        host = self.host
        host._workflow_session = None
        failed = self.process.exitcode != 0
        self.process.close()
        QApplication.instance().aboutToQuit.disconnect(self.shutdown)
        self.disconnect()
        self.timer.deleteLater()
        if self.intent is not None:
            # PyQt keeps only a weak reference to a bound method. Retain this
            # retired session until the deferred reader close has run.
            QTimer.singleShot(0, lambda: self.finish_close())
        else:
            self.refresh()
            if failed:
                host.statusBar().showMessage(tr('工作流窗口意外关闭，请检查输出文件后再重试。'), 8000)

    def finish_close(self):
        from PyQt6 import sip
        host = self.host
        if sip.isdeleted(host):
            return
        exiting, package = self.intent
        host._workflow_waiting = False
        host.setEnabled(True)
        host._workflow_resume_close = True
        try:
            if package is not None:
                host.install_update(package)
            elif exiting:
                host.exit_reader()
            else:
                host.close()
        finally:
            host._workflow_resume_close = False


def _window(channel, current, split, paths, shortcut, incoming=None, stop=None):
    # A spawned helper must not start a second reader, register a file router
    # or restore documents from the reading history.
    from app.__main__ import _window_icon
    from app import APP_NAME, APP_ORGANIZATION, __version__
    from app.i18n import initialize_language
    from app.runtime import preferences, prepare_profile
    from app.themes import initialize_theme, themed_stylesheet
    from PyQt6.QtCore import QEvent, QUrl
    from PyQt6.QtGui import QDesktopServices
    from PyQt6.QtWidgets import QApplication, QMessageBox, QPushButton, QWidget

    app = QApplication([sys.executable])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_ORGANIZATION)
    app.setApplicationVersion(__version__)
    app.setQuitOnLastWindowClosed(False)
    app.setStyle('Fusion')
    prepare_profile()
    settings = preferences()
    initialize_language(settings, app)
    app.setApplicationDisplayName(tr(APP_NAME))
    initialize_theme(settings)
    app.setWindowIcon(_window_icon())
    from app.filesplitui import SplitOptions
    from app.ui import STYLESHEET
    from app.workflowrun import WorkflowRunner, open_workflow
    from app.workflowui import WorkflowDialog
    from app.windowactivation import show_requested_window
    app.setStyleSheet(themed_stylesheet(STYLESHEET))
    reader = multiprocessing.parent_process()

    class Host(QWidget):
        # Supply shared services without making an invisible widget the
        # native owner of the visible top-level workflow window.
        standalone = True

        def __init__(self):
            super().__init__()
            self._window_settings = settings
            self.current_pdf = current
            self._query_id = 0
            self.split_options = SplitOptions(QPushButton())
            self.split_options.setParent(self)
            self.set_split(split)
            self.monitor = QTimer(self)
            self.monitor.setInterval(90)
            self.monitor.timeout.connect(self.dispatch)

        def set_split(self, split):
            if split:
                index, count, page_range = split
                self.split_options.count.setValue(count)
                self.split_options.range.setText(page_range)
                radio = self.split_options.mode_group.button(index)
                if radio is not None:
                    radio.setChecked(True)

        @property
        def closing(self):
            return (channel.closed or (stop is not None and stop.is_set())
                    or (reader is not None and not reader.is_alive()))

        def dispatch(self):
            active = app.activeModalWidget() or app.activeWindow()
            if self.closing:
                # Do not reenter discard prompts or the editor's flush event loop.
                self.monitor.stop()
                try:
                    self.close_layer(active)
                finally:
                    self.monitor.start()
                return
            try:
                if incoming is None or not incoming.poll():
                    return
                path, options, files, target = incoming.recv()
            except (EOFError, OSError):
                channel.close()
                return
            if active is not None:
                show_requested_window(active)
            if isinstance(active, WorkflowDialog) and target and not files:
                active.edit_output(target.key)
                return
            if isinstance(active, WorkflowRunner) and not active.busy and not active.picking:
                self.current_pdf = path
                self.set_split(options)
                if active.reopen(files, target):
                    return
            if files:
                try:
                    channel.send_bytes(b'busy')
                except OSError:
                    channel.close()

        def close_layer(self, active):
            popup = app.activePopupWidget()
            if popup:
                popup.close()
                return
            if active is None or active is self:
                return
            task = getattr(active, '_task_dialog', None)
            if task is not None:
                task.request_cancel()
                return
            if hasattr(active, 'request_cancel'):
                active.request_cancel()
                return
            if isinstance(active, WorkflowRunner):
                active.stop_for_exit()
                return
            if getattr(active, 'busy', False):
                return
            if not active.close() and not channel.closed and stop is not None:
                # A real editor or review close was vetoed by the user.
                stop.clear()
                try:
                    channel.send_bytes(b'keep')
                except OSError:
                    channel.close()

        def unsaved_paths(self):
            if self.closing:
                return None
            self._query_id += 1
            request = f'dirty:{self._query_id}'.encode('ascii')
            loop = QEventLoop()
            poll = QTimer()
            timeout = QTimer()
            timeout.setSingleShot(True)
            reply = []

            def receive():
                try:
                    if channel.poll():
                        token, _, raw = channel.recv_bytes().partition(b'\n')
                        if token == request:
                            reply.append(json.loads(raw.decode('utf-8')))
                            loop.quit()
                except (EOFError, OSError):
                    channel.close()
                    loop.quit()

            try:
                channel.send_bytes(request)
                poll.timeout.connect(receive)
                timeout.timeout.connect(loop.quit)
                poll.start(25)
                timeout.start(3000)
                loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
                if self.closing:
                    return None
                if reply:
                    return reply[0]
                if not channel.closed:
                    raise ValueError(tr('阅读窗口正忙，请稍后重试。'))
                return None
            except (EOFError, OSError):
                channel.close()
                return None
            finally:
                poll.stop()
                timeout.stop()

        def refresh_workflows(self):
            settings.sync()
            if not channel.closed:
                try:
                    channel.send_bytes(b'changed')
                except OSError:
                    channel.close()

        def _open_output_folder(self, folder):
            if self.closing:
                return
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(folder))):
                QMessageBox.information(self, tr('输出文件夹'), str(folder))

    host = Host()
    host.monitor.start()
    try:
        if not host.closing:
            open_workflow(host, paths, shortcut=shortcut)
    finally:
        host.monitor.stop()
        settings.sync()
        if incoming is not None:
            incoming.close()
        channel.close()
        # Release WebView parents and finished Qt workers before the Windows
        # graphics environment and Python bindings begin tearing down.
        host.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
