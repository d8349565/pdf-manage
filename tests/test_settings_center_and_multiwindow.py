"""Tests for multi-window opening preferences, tab window actions, and the unified Settings Center."""
from __future__ import annotations

from uuid import uuid4

import pymupdf as fitz
import pytest
from PyQt6.QtCore import QPoint, QSettings, Qt
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox

from app import instance
from app.i18n import LANGUAGE_KEY
from app.savesettings import MODE_KEY, SKIP_CONFIRMATION_KEY, default_save_mode, skips_overwrite_confirmation
from app.settingsui import SECTION_KEYS, SettingsCenterDialog
from app.themes import FONT_SCALES, FONT_SCALE_SETTING, current_font_scale, current_theme, theme_manager
from app.ui import MainWindow
from app.updates import GITEE_SOURCE, GITHUB_SOURCE


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


def _make_pdf(path, text="Sample page"):
    with fitz.open() as doc:
        doc.new_page().insert_text((40, 60), text)
        doc.save(path)
    return str(path)


def test_window_open_mode_preference_and_command(tmp_path):
    settings = QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat)
    assert instance.window_open_mode(settings) == "tab"
    assert not instance.opens_in_new_window(settings)

    settings.setValue(instance.WINDOW_OPEN_MODE_KEY, "window")
    assert instance.window_open_mode(settings) == "window"
    assert instance.opens_in_new_window(settings)

    settings.setValue(instance.WINDOW_OPEN_MODE_KEY, "unexpected")
    assert instance.window_open_mode(settings) == "tab"

    sample = tmp_path / "doc.pdf"
    cmd = instance.new_window_command([str(sample)])
    assert "--new-window" in cmd
    assert cmd[-1] == str(sample.resolve())


def test_live_window_mode_switch_releases_and_reattaches_instance_router(tmp_path, qapp, monkeypatch):
    endpoint = "ZhiXuPDF-test-mode-" + uuid4().hex
    lock = tmp_path / "mode.lock"
    monkeypatch.setattr(instance, "instance_scope", lambda: (endpoint, lock))

    settings = QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat)
    window = MainWindow()
    window._window_settings = settings
    router = instance.InstanceRouter(qapp)
    modal = QDialog(window)
    try:
        assert router.start_or_forward([])
        router.attach(window)
        window._instance_router = router
        assert router.lock.isLocked() and router.server.isListening()

        # Keep a previously acknowledged open until the modal closes.
        paths = [str(tmp_path / "queued.pdf")]
        delivered = []
        monkeypatch.setattr(window, 'open_files_in_tabs', lambda files: delivered.append(files))
        modal.setModal(True)
        modal.show()
        router.pending.append(paths)
        router._drain()
        assert not delivered
        settings.setValue(instance.WINDOW_OPEN_MODE_KEY, "window")
        window.sync_window_open_mode()
        assert window._instance_router is None
        assert not router.lock.isLocked()
        assert not router.server.isListening()
        assert not delivered
        modal.close()
        router._drain()
        assert delivered == [paths]

        # Switch back to tab mode: re-acquires and listens without restart.
        settings.setValue(instance.WINDOW_OPEN_MODE_KEY, "tab")
        window.sync_window_open_mode()
        assert window._instance_router is not None
        assert window._instance_router.lock.isLocked()
        assert window._instance_router.server.isListening()
    finally:
        modal.close()
        if window._instance_router is not None:
            window._instance_router.close()
        router.close()
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_new_window_action_and_tab_move_operations(tmp_path, qapp, monkeypatch):
    launched = []
    monkeypatch.setattr(instance, "launch_new_window", lambda paths=None: launched.append(paths))

    first = _make_pdf(tmp_path / "first.pdf", "First")
    second = _make_pdf(tmp_path / "second.pdf", "Second")
    window = MainWindow()
    try:
        # Triggering the menu action passes Qt's checked=False; must still launch with paths=None.
        window.new_window_action.trigger()
        assert launched == [None]

        assert window.open_files_in_tabs([first, second])
        assert len(window._tabs) == 2
        first_tab_id = window._tabs[0].tab_id
        second_tab_id = window._tabs[1].tab_id

        # Open copy in new window keeps both tabs open.
        assert window.open_tab_in_new_window(first_tab_id, close_source=False)
        assert launched[-1] == [first]
        assert len(window._tabs) == 2

        # Dirty tab refuses move-to-new-window to avoid losing unsaved edits.
        window.activate_tab(second_tab_id)
        window.rotate(90)
        assert window._tabs[1].ws.dirty
        assert not window.open_tab_in_new_window(second_tab_id, close_source=True)
        assert len(window._tabs) == 2

        # Clean tab moves to new window and closes source tab.
        window.undo_action.trigger()
        assert not window._tabs[1].ws.dirty
        assert window.open_tab_in_new_window(second_tab_id, close_source=True)
        assert launched[-1] == [second]
        assert len(window._tabs) == 1
        assert window._tabs[0].tab_id == first_tab_id
    finally:
        window.ws.reset()
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_settings_center_applies_drafts_across_sections(tmp_path, qapp, monkeypatch):
    settings = QSettings(str(tmp_path / "center.ini"), QSettings.Format.IniFormat)
    settings.setValue(SKIP_CONFIRMATION_KEY, True)
    synced = []
    previous_theme = current_theme().key

    monkeypatch.setattr('app.ui.QSettings', lambda *_args: settings)
    window = MainWindow()
    window._portable_menu_enabled = True
    monkeypatch.setattr(window, "sync_window_open_mode", lambda: synced.append(instance.window_open_mode(settings)))

    dialog = SettingsCenterDialog(window, initial_tab="general")
    try:
        assert dialog.nav.count() == len(SECTION_KEYS)
        assert dialog.current_tab == "general"
        assert not dialog.apply_button.isEnabled()

        dialog.open_in_window_radio.setChecked(True)
        dialog.resume_last_switch.setChecked(True)
        dialog.language_combo.setCurrentIndex(dialog.language_combo.findData('en'))
        active_theme = current_theme().key
        target_theme = "mountain" if active_theme != "mountain" else "graphite"
        dialog._theme_buttons[target_theme].click()
        assert instance.window_open_mode(settings) == "tab" and not synced
        assert not settings.value("reading/resumeLast", False, type=bool)
        assert not settings.contains(LANGUAGE_KEY)
        assert current_theme().key == active_theme

        dialog.select_tab("saving")
        assert dialog.current_tab == "saving"
        dialog.save_mode_combo.setCurrentIndex(dialog.save_mode_combo.findData("overwrite"))
        assert dialog.restore_overwrite_btn.isEnabled()
        dialog.restore_overwrite_btn.click()
        assert default_save_mode(settings) == "copy"
        assert skips_overwrite_confirmation(settings)

        # Visit remaining sections to ensure lazy builders work cleanly
        for tab in ("storage", "translation", "shortcuts", "system"):
            dialog.select_tab(tab)
            assert dialog.current_tab == tab
            qapp.processEvents()
        assert dialog._storage_panel is not None
        assert dialog._translation_panel is not None
        assert dialog._shortcut_summary_label is not None
        assert dialog._update_source is not None
        dialog._translation_panel.auto_selection_check.setChecked(True)
        dialog._update_source.setCurrentText(GITEE_SOURCE)
        dialog._auto_updates.setChecked(False)
        dialog._update_reminders.setChecked(False)
        assert window.updates.preferred_source == GITHUB_SOURCE and window.updates.automatic
        assert not dialog.check_updates_btn.isEnabled()
        assert not window._translation.config.auto_translate_selection

        assert dialog.apply_button.isEnabled()
        dialog.apply_button.click()
        assert not dialog.apply_button.isEnabled()
        assert settings.value("reading/resumeLast", False, type=bool)
        assert settings.value(LANGUAGE_KEY) == 'en'
        assert instance.window_open_mode(settings) == "window" and synced == ["window"]
        assert current_theme().key == target_theme
        assert default_save_mode(settings) == "overwrite"
        assert not skips_overwrite_confirmation(settings)
        assert not dialog.restore_overwrite_btn.isEnabled()
        assert window._translation.config.auto_translate_selection
        assert window.updates.release_source == GITEE_SOURCE and not window.updates.automatic
        assert not window.updates.reminders_enabled
        assert dialog.check_updates_btn.isEnabled()
    finally:
        dialog.reject()
        dialog.deleteLater()
        window.change_theme(previous_theme)
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_font_scale_previews_and_applies_from_settings(tmp_path, qapp, monkeypatch):
    settings = QSettings(str(tmp_path / 'appearance.ini'), QSettings.Format.IniFormat)
    settings.setValue(FONT_SCALE_SETTING, 'invalid')
    settings.setValue('appearance/uiScale', 90)
    monkeypatch.setattr('app.ui.QSettings', lambda *_args: settings)
    previous_theme, previous_font_scale = current_theme().key, current_font_scale()
    window = MainWindow()
    window.show()
    dialog = SettingsCenterDialog(window)
    try:
        dialog.setMinimumWidth(640)
        dialog.resize(640, 480)
        dialog.show()
        qapp.processEvents()
        viewport = dialog._page_widgets['general'].viewport()
        largest = dialog.font_scale_group.button(FONT_SCALES[-1])
        assert largest.mapTo(viewport, QPoint(largest.width(), 0)).x() <= viewport.width()
        assert dialog.font_scale_group.checkedId() == 100
        buttons = [dialog.font_scale_group.button(percent) for percent in FONT_SCALES]
        assert [button.font().pixelSize() for button in buttons] == [10, 12, 13, 14, 16]
        original_size = window.render_label.font().pixelSize()
        assert dialog.font_scale_preview.font().pixelSize() == original_size

        dialog.font_scale_group.button(80).click()
        assert dialog.font_scale_group.checkedId() == 80
        assert dialog.font_scale_preview.font().pixelSize() == 10
        assert window.render_label.font().pixelSize() == original_size
        dialog.apply_button.click()
        assert window.render_label.font().pixelSize() == dialog.font_scale_preview.font().pixelSize() == 10
        assert [button.font().pixelSize() for button in buttons] == [10, 12, 13, 14, 16]
        stored = QSettings(settings.fileName(), settings.format())
        assert stored.value(FONT_SCALE_SETTING, type=int) == 80

        dialog.font_scale_group.button(100).click()
        assert dialog.font_scale_group.checkedId() == 100
        assert dialog.font_scale_preview.font().pixelSize() == original_size
        dialog.apply_button.click()
        assert window.render_label.font().pixelSize() == original_size
        assert stored.value(FONT_SCALE_SETTING, type=int) == 100
        assert stored.value('appearance/uiScale', type=int) == 90
    finally:
        dialog.deleteLater()
        window.close()
        qapp.processEvents()
        theme_manager().apply(previous_theme, font_scale=previous_font_scale)


def test_settings_center_keeps_failed_draft_and_confirms_discard(qapp, monkeypatch):
    from app import settingsui

    window = MainWindow()
    dialog = SettingsCenterDialog(window)
    dialog.show()
    decisions = iter([QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Discard])
    monkeypatch.setattr(QMessageBox, 'question', lambda *_args: next(decisions))
    monkeypatch.setattr(settingsui, 'save_preferences', lambda *_args: False)
    try:
        dialog.resume_last_switch.setChecked(True)
        dialog.apply_button.click()
        assert dialog.apply_button.isEnabled()
        assert dialog.resume_last_switch.isChecked()
        assert not window._window_settings.value('reading/resumeLast', False, type=bool)
        dialog.close()
        assert dialog.isVisible()
        dialog.close()
        assert not dialog.isVisible()
        assert not window._window_settings.value('reading/resumeLast', False, type=bool)
    finally:
        dialog.deleteLater()
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_new_window_skips_auto_resume_last_reading(tmp_path, qapp):
    sample = _make_pdf(tmp_path / "recent.pdf", "Recent")
    window = MainWindow(resume_last=False)
    try:
        window._window_settings.setValue("reading/resumeLast", True)
        window.reading_history.touch(sample)
        assert window.reading_history.entries[0]['path'] == sample
        window._continue_last_reading()
        assert not window.ws.pages
    finally:
        window.ws.reset()
        window.close()
        window.deleteLater()
        qapp.processEvents()
