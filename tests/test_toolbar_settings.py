"""The dialog edits visibility only. Actual menu actions remain reachable."""
import pymupdf
import pytest
from PyQt6.QtCore import QEvent, QTimer
from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QApplication

from app.ui import MainWindow


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


def _open(qapp, path):
    window = MainWindow(resume_last=False)
    window.resize(1260, 800)
    window.show()
    assert window.open_files_in_tabs([str(path)])
    qapp.processEvents()
    return window


def _choose(qapp, window, *, hide=(), restore=False, cancel=False):
    def choose():
        dialog = qapp.activeModalWidget()
        if restore:
            dialog.reset_button.click()
        for key in hide:
            dialog.checks[key].click()
        dialog.reject() if cancel else dialog.accept()

    QTimer.singleShot(0, choose)
    window.customize_toolbar_action.trigger()
    qapp.processEvents()


def _close(qapp, window):
    for tab in window._tabs:
        tab.ws.reset()
    window.close()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_hidden_buttons_survive_refresh_and_restart_without_running_commands(qapp, tmp_path):
    paths = [tmp_path / name for name in ('one.pdf', 'two.pdf')]
    for path in paths:
        with pymupdf.open() as doc:
            doc.new_page()
            doc.save(path)
    window = _open(qapp, paths[0])
    try:
        buttons = window._toolbar_buttons
        deleted = QSignalSpy(buttons['delete-page'].clicked)
        printed = QSignalSpy(window.print_action.triggered)
        _choose(qapp, window, hide=['print'], cancel=True)
        assert buttons['print'].isVisible()
        _choose(qapp, window, hide=['print', 'delete-page', 'merge-open', 'read-aloud', 'page-layout'])
        assert not buttons['print'].isVisible() and window.print_action.isVisible()
        assert not len(deleted) and not len(printed) and len(window.ws.pages) == 1
        assert window.open_files_in_tabs([str(paths[1])])
        assert window.merge_open_action.isEnabled() and window.merge_open_button.isHidden()
        for width in (980, 1260):
            window.resize(width, 720)
            window.refresh()
            qapp.processEvents()
            assert all(buttons[key].isHidden() for key in window._hidden_toolbar_buttons)
            assert window.reading_layout_strip.isHidden()
            assert buttons['save'].isVisible()
        _choose(qapp, window, hide=['print'])
        assert buttons['print'].isVisible() and not len(printed)
        _choose(qapp, window, hide=list(buttons), restore=True)
        assert all(b.isHidden() for b in buttons.values())
        assert window.customize_toolbar_action in window.view_menu.actions()
        assert window.customize_toolbar_action.isEnabled()
    finally:
        _close(qapp, window)

    reopened = _open(qapp, paths[0])
    try:
        assert all(b.isHidden() for b in reopened._toolbar_buttons.values())
        _choose(qapp, reopened, restore=True)
        assert not reopened._hidden_toolbar_buttons
        assert reopened._toolbar_buttons['delete-page'].isVisible()
        assert reopened.merge_open_button.isHidden()
    finally:
        _close(qapp, reopened)

    default = _open(qapp, paths[0])
    try:
        assert not default._hidden_toolbar_buttons
        assert default._toolbar_buttons['print'].isVisible()
    finally:
        _close(qapp, default)
