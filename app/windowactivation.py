"""仅用于用户从外部打开或唤醒的窗口。"""
import sys

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QApplication


def foreground_window() -> int | None:
    if sys.platform != "win32" or QApplication.platformName() != "windows":
        return None
    try:
        import win32gui
    except ImportError:
        return None
    try:
        return win32gui.GetForegroundWindow()
    except win32gui.error:
        return None


def show_requested_window(window, *, requested_from: int | None = None) -> None:
    if requested_from is not None:
        current = foreground_window()
        if current and current != requested_from and current != int(window.effectiveWinId() or 0):
            # 等待期间用户已切走。现有窗口保持原状，托盘唤醒只在任务栏出现。
            if not window.isVisible():
                # Windows 下隐藏窗口直接最小化即可，WA_ShowWithoutActivating 会覆盖最小化。
                window.showMinimized()
            QApplication.alert(window, 3000)
            return
    if window.isMinimized():
        window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
    window.show()
    if (not window.isVisible() or window.isMinimized()
            or QApplication.activeModalWidget() not in (None, window)):
        return
    window.raise_()
    window.activateWindow()
    if sys.platform == "win32" and QApplication.platformName() == "windows":
        _raise_if_inactive(window)


def _raise_if_inactive(window) -> None:
    # 资源管理器冷启动时 Windows 可能拒绝激活。此时只调整一次层叠顺序，
    # 不抢键盘焦点，不留下“始终置顶”，也不延时打断用户后续的切换。
    try:
        import win32con as con
        import win32gui
    except ImportError:
        return
    hwnd = int(window.winId())
    try:
        foreground = win32gui.GetForegroundWindow()
        if (foreground == hwnd
                or win32gui.GetWindowLong(hwnd, con.GWL_EXSTYLE) & con.WS_EX_TOPMOST):
            return
        flags = con.SWP_NOMOVE | con.SWP_NOSIZE | con.SWP_NOACTIVATE | con.SWP_NOOWNERZORDER
        win32gui.SetWindowPos(hwnd, con.HWND_TOPMOST, 0, 0, 0, 0, flags)
    except win32gui.error:
        return

    def restore(position=con.HWND_NOTOPMOST) -> bool:
        try:
            if not win32gui.GetWindowLong(hwnd, con.GWL_EXSTYLE) & con.WS_EX_TOPMOST:
                return True
            win32gui.SetWindowPos(hwnd, position, 0, 0, 0, 0, flags)
            return not win32gui.GetWindowLong(hwnd, con.GWL_EXSTYLE) & con.WS_EX_TOPMOST
        except win32gui.error:
            return not win32gui.IsWindow(hwnd)

    for _ in range(2):
        if restore():
            return

    # 两次还原都未生效时，只清理这个窗口的临时置顶。HWND_BOTTOM 也会取消置顶。
    retry = QTimer(window)

    def recover():
        # 等待还原时又切到了别的窗口，直接退到后面。
        switched = foreground_window() not in (None, 0, foreground, hwnd)
        if (int(window.effectiveWinId() or 0) != hwnd
                or window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
                or (not switched and restore()) or restore(con.HWND_BOTTOM)):
            retry.stop()
            retry.deleteLater()
        else:
            retry.setInterval(min(5000, retry.interval() * 5))

    retry.timeout.connect(recover)
    retry.start(100)
