"""Quick-start lifecycle with isolated reader settings and generated PDFs."""
from pathlib import Path
from uuid import uuid4

import pymupdf
import pytest
from PyQt6.QtCore import QEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

from app import instance
from app.settingsui import SettingsCenterDialog
from app.ui import MainWindow


@pytest.fixture(scope='session')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def reader(app, monkeypatch, tmp_path):
    old = app.quitOnLastWindowClosed()
    name = 'ZhiXuPDF-test-' + uuid4().hex
    path = tmp_path / 'reader.lock'
    monkeypatch.setattr(instance, 'instance_scope', lambda: (name, path))
    monkeypatch.setattr(QSystemTrayIcon, 'isSystemTrayAvailable', staticmethod(lambda: True))
    window = MainWindow(resume_last=False)
    window._allow_quick_start = True
    router = instance.InstanceRouter(app)
    assert router.start_or_forward([])
    router.attach(window)
    window._instance_router = router
    window.show()
    app.processEvents()
    try:
        yield window, router
    finally:
        if router.standby:
            standby = router.standby
            if standby.window:
                standby.window.exit_reader()
            standby.finish()
        if router.window and not router.window._closing:
            router.window.exit_reader()
        router.close()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        app.setQuitOnLastWindowClosed(old)


def wait_for(app, condition):
    for _ in range(300):
        if condition():
            return
        QTest.qWait(10)
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert condition()


def enable(window):
    window._window_settings.setValue(instance.QUICK_START_KEY, True)
    window._window_settings.sync()


def document(folder, filename):
    path = folder / filename
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((20, 80), 'Quick start regression')
        pdf.save(path)
    return str(path)


def test_switch_is_opt_in_and_only_committed_on_apply(reader):
    window, router = reader
    dialog = SettingsCenterDialog(window)
    try:
        field = dialog.quick_start_switch
        assert not field.isChecked() and field.accessibleName()
        field.click()
        assert dialog.apply_button.isEnabled()
        assert not instance.quick_start_enabled(window._window_settings)
        dialog.apply_button.click()
        assert instance.quick_start_enabled(window._window_settings)
        field.click()
        dialog.apply_button.click()
        assert not instance.quick_start_enabled(window._window_settings)
    finally:
        dialog.close()
    assert window.close()
    assert router.standby is None


def test_close_releases_pages_and_opens_only_new_document(reader, app, tmp_path):
    window, router = reader
    enable(window)
    first = document(tmp_path, 'first.pdf')
    second = document(tmp_path, '第二份.pdf')
    assert window.open_files_in_tabs([first])
    wait_for(app, lambda: window._readable_painted)
    store, cache = window.store, window._reading_cache
    source = next(iter(store._sources.values()))
    assert window.close()
    Path(first).rename(tmp_path / 'renamed.pdf')
    assert not store._sources and source.closed and not source.data and source.password is None
    assert not window.ws.pages and not window.ws.path and window.ws.undo_stack.count() == 0
    assert window.ws._dirty_pages is None and window.ws._dirty_saved is None
    assert window.rendering.pages is None and window.model._indexed_pages is None
    assert not cache.entries and not cache.pages and not window._page_images
    # A handoff during destruction must survive transfer to the new window.
    router.enqueue([second])
    wait_for(app, lambda: router.window is not None and router.window._readable_painted)
    fresh = router.window
    assert router.standby is None and fresh is not window
    assert fresh.isVisible() and fresh.ws.path == second and len(fresh._tabs) == 1
    assert router.lock.isLocked() and router.server.isListening()
    assert fresh.close()
    wait_for(app, lambda: router.standby is not None and router.standby.window is not None)
    assert not router.standby.window.isVisible()
    assert not router.standby.window.ws.pages
    assert not router.standby.window.store._sources
    router.standby.open_action.trigger()
    wait_for(app, lambda: router.window is not None and router.window.isVisible())
    assert not router.window.ws.pages
    assert router.window.exit_reader()
    wait_for(app, lambda: not router.lock.isLocked())


def test_cancel_and_explicit_exit_never_park(reader, app, monkeypatch):
    window, router = reader
    enable(window)
    monkeypatch.setattr(window, '_confirm_leave_all_tabs', lambda: False)
    assert not window.close() and not window.exit_reader()
    assert not window._exiting and router.standby is None
    assert window.isVisible() and router.server.isListening()
    monkeypatch.setattr(window, '_confirm_leave_all_tabs', lambda: True)
    assert window.exit_reader()
    wait_for(app, lambda: not router.lock.isLocked())
    assert router.standby is None


def test_tray_unavailable_exits_normally(reader, app, monkeypatch):
    window, router = reader
    enable(window)
    monkeypatch.setattr(QSystemTrayIcon, 'isSystemTrayAvailable', staticmethod(lambda: False))
    assert window.close()
    wait_for(app, lambda: not router.lock.isLocked())
    assert router.standby is None


def test_independent_window_only_uses_socket_while_parked(reader, app):
    window, original = reader
    enable(window)
    window._window_settings.setValue(instance.WINDOW_OPEN_MODE_KEY, 'window')
    window.sync_window_open_mode()
    assert not original.lock.isLocked() and window._instance_router is None
    assert window.close()
    router = next(r for r in app.findChildren(instance.InstanceRouter) if r.standby is not None)
    wait_for(app, lambda: router.standby.window is not None)
    router.enqueue([])
    wait_for(app, lambda: router.window is not None and router.window.isVisible())
    assert router.window._instance_router is None and not router.lock.isLocked()
    router.window.exit_reader()
    router.close()
