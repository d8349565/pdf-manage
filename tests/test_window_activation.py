"""Windows refuses activation in some Explorer launches. Test only our own Qt window."""
import sys

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Explorer")


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("state", ["covered", "foreground", "pinned", "unavailable", "reset_error",
                                   "twice", "stuck", "unchanged", "modal"])
def test_batch_print_first_show_does_not_leave_a_pinned_window(qapp, monkeypatch, state):
    pytest.importorskip("pythoncom")
    import win32con as con
    import win32gui
    from app.pdfshell import _ShellController
    from app.printing import PrintDialog

    window = QDialog()
    controller = _ShellController(qapp, "print")
    monkeypatch.setattr(PrintDialog, "for_files", lambda parent, paths: window)
    monkeypatch.setattr(QApplication, "platformName", staticmethod(lambda: "windows"))
    if state == "modal":
        modal = QDialog()
        monkeypatch.setattr(QApplication, "activeModalWidget", staticmethod(lambda: modal))
    events = []
    monkeypatch.setattr(window, "raise_", lambda: events.append(("raise", window.isVisible())))
    monkeypatch.setattr(window, "activateWindow", lambda: events.append(("activate", window.isVisible())))
    monkeypatch.setattr(win32gui, "GetForegroundWindow",
                        lambda: int(window.winId()) if state == "foreground" else -1)
    pinned = state == "pinned"
    monkeypatch.setattr(win32gui, "GetWindowLong", lambda hwnd, index: con.WS_EX_TOPMOST if pinned else 0)
    monkeypatch.setattr(win32gui, "IsWindow", lambda hwnd: hwnd == int(window.winId()))

    def position(hwnd, after, x, y, width, height, flags):
        nonlocal pinned
        assert hwnd == int(window.winId())
        required = con.SWP_NOACTIVATE | con.SWP_NOMOVE | con.SWP_NOSIZE
        assert flags & required == required
        if state == "unavailable":
            raise win32gui.error(5, "SetWindowPos", "Access denied")
        events.append(after)
        if after == con.HWND_NOTOPMOST:
            if state == "unchanged":
                return
            if state == "stuck" or events.count(after) <= {"reset_error": 1, "twice": 2}.get(state, 0):
                raise win32gui.error(5, "SetWindowPos", "Access denied")
        pinned = after == con.HWND_TOPMOST

    monkeypatch.setattr(win32gui, "SetWindowPos", position)
    try:
        controller.requested.emit(["generated.pdf"])
        qapp.processEvents()
        assert controller.windows == [window] and window.isVisible()
        if state in ("twice", "stuck", "unchanged"):
            for _ in range(50):
                if not pinned:
                    break
                QTest.qWait(10)
            assert not pinned and events.count(con.HWND_TOPMOST) == 1
            return
        assert pinned == (state == "pinned")
        expected = [] if state == "modal" else [("raise", True), ("activate", True)]
        if state in ("covered", "reset_error"):
            expected.extend([con.HWND_TOPMOST, con.HWND_NOTOPMOST])
        if state == "reset_error":
            expected.append(con.HWND_NOTOPMOST)
        assert events == expected
    finally:
        window.close()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        controller.idle_timer.stop()
        controller.deleteLater()


@pytest.mark.parametrize("initial", ["visible", "minimized", "hidden"])
def test_queued_files_follow_the_foreground_at_each_request(qapp, tmp_path, monkeypatch, initial):
    win32gui = pytest.importorskip("win32gui")
    from app import instance

    monkeypatch.setattr(instance, "instance_scope", lambda: instance._scope_for(tmp_path))
    router = instance.InstanceRouter(qapp)
    window = QDialog()
    window._opening_paths = ()
    window._saving = True
    router.bind_window(window)
    if initial == "minimized":
        window.showMinimized()
    elif initial == "visible":
        window.show()
    foreground = 123
    events = []
    monkeypatch.setattr(QApplication, "platformName", staticmethod(lambda: "windows"))
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: foreground)
    monkeypatch.setattr(QApplication, "alert", staticmethod(lambda *args: events.append("alert")))
    monkeypatch.setattr(window, "raise_", lambda: events.append("raise"))
    monkeypatch.setattr(window, "activateWindow", lambda: events.append("activate"))
    monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args: events.append("move"))
    monkeypatch.setattr(win32gui, "GetWindowLong", lambda *args: 0)
    window.open_files_in_tabs = events.extend
    try:
        router.enqueue(["first.pdf"])
        router._drain()
        assert not events
        foreground = 456
        router.enqueue(["second.pdf"])
        window._saving = False
        router._drain()
        assert window.isVisible() and window.isMinimized() == (initial != "visible")
        assert events == ["alert", "first.pdf"]
        router._drain()
        assert events[2:4] == ["raise", "activate"] and events[-1] == "second.pdf"
        assert not window.isMinimized()
    finally:
        router.close()
        window.close()
        window.deleteLater()
        router.deleteLater()

