"""Offer a one-time, opt-in cleanup after the main window has opened."""
from PyQt6.QtCore import QLocale, QObject, QThreadPool, QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout

from app.i18n import current_language, tr
from app.runtime import settings_lock
from app.themes import set_theme_style

_DECISION = 'maintenance/retiredVoiceV1'


class CleanupDialog(QDialog):
    def __init__(self, window, package):
        super().__init__(window)
        self.setWindowTitle(tr('清理旧版语音包'))
        set_theme_style(self, """
            QDialog { background: #FFFFFF; }
            QLabel { color: #36564F; font-size: 14px; }
            QLabel#title { color: #1E293B; font-size: 16px; font-weight: 600; }
            QPushButton { min-height: 22px; padding: 5px 15px; font-size: 13px; border-radius: 6px; }
            QPushButton#keep { color: #FFFFFF; background: #0F766E; border: 1px solid #0F766E; }
            QPushButton#keep:hover { background: #0E8076; }
            QPushButton#remove { color: #B91C1C; background: #FFFFFF; border: 1px solid #FECACA; }
            QPushButton#remove:hover { background: #FEF2F2; }
            QPushButton#remove:focus { border-color: #B91C1C; }
            QPushButton#keep:focus { border-color: #134E4A; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)
        size = QLocale(current_language()).toString(package.size / 1_000_000, 'f', 1) + ' MB'
        title = QLabel(tr('删除旧版语音包可释放约 {p0}', p0=size))
        title.setObjectName('title')
        title.setWordWrap(True)
        layout.addWidget(title)
        message = QLabel(tr('新版已内置朗读音色，删除旧包不影响朗读。\n'
                            '只删除已核验的 {p0} 个文件，其他文件会保留。删除后无法撤销。',
                            p0=len(package.identities)))
        message.setWordWrap(True)
        layout.addWidget(message)
        layout.addSpacing(6)
        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addStretch()
        self.remove = QPushButton(tr('删除旧语音包'))
        self.remove.setObjectName('remove')
        self.remove.setAutoDefault(False)
        self.remove.clicked.connect(self.accept)
        buttons.addWidget(self.remove)
        self.keep = QPushButton(tr('保留，不再提醒'))
        self.keep.setObjectName('keep')
        self.keep.setDefault(True)
        self.keep.clicked.connect(self.reject)
        buttons.addWidget(self.keep)
        layout.addLayout(buttons)
        self.ensurePolished()
        self.setFixedWidth(max(500, buttons.sizeHint().width() + 48))
        self.setFixedHeight(layout.totalHeightForWidth(self.width()))
        self.keep.setFocus()


def _question(window, package):
    dialog = CleanupDialog(window, package)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def _offer(window, package):
    from app.oldvoice import remove_package
    from app.progress import run_operation

    settings = window._window_settings
    try:
        # A second instance may have prompted while this one was verifying the files.
        with settings_lock(settings, 'retired-voice'):
            settings.sync()
            if settings.value(_DECISION, '', type=str):
                return
            approved = _question(window, package)
            if window._closing:
                return
            if approved:
                try:
                    run_operation(window, tr('正在核验并删除旧语音包…'), lambda progress: remove_package(package))
                except OSError:
                    QMessageBox.warning(window, tr('未能完成清理'),
                                        tr('旧语音文件可能已更改或正在使用。请关闭旧版纸序 PDF 后重试。'))
                    return
                window.statusBar().showMessage(tr('旧语音包已删除。'), 5000)
            settings.setValue(_DECISION, 'removed' if approved else 'keep')
            settings.sync()
    except OSError:
        return  # The other instance owns this prompt, or this profile is not writable.


class _Reminder(QObject):
    checked = pyqtSignal(object)

    def __init__(self, window):
        super().__init__(window)
        self.checked.connect(self._ready, Qt.ConnectionType.QueuedConnection)
        QTimer.singleShot(1200, self._start)

    def _start(self):
        if not self.parent()._closing:
            QThreadPool.globalInstance().start(self._inspect, -1)

    def _inspect(self):
        from app.oldvoice import inspect_package
        package = inspect_package()
        try:
            self.checked.emit(package)
        except RuntimeError:
            pass  # The user closed the window during the background scan.

    def _ready(self, package):
        self.package = package
        self._when_idle()

    def _when_idle(self):
        window = self.parent()
        if not self.package or window._closing:
            self.deleteLater()
            return
        if (not window.isActiveWindow() or window.isMinimized() or window._opening_paths
                or window._saving or getattr(window, '_task_dialog', None)
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                or getattr(getattr(window, '_aloud', None), 'state', '') == 'playing'):
            QTimer.singleShot(1500, self._when_idle)
            return
        _offer(window, self.package)
        self.deleteLater()


def schedule(window):
    if not window._window_settings.value(_DECISION, '', type=str):
        _Reminder(window)
