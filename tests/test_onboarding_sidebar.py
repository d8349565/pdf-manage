"""Sidebar and first-use preferences, with isolated settings and no user documents."""
import pymupdf
import pytest
from PyQt6 import sip
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel

from app.ui import MainWindow


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def windows(qapp):
    opened = []

    def create():
        window = MainWindow()
        opened.append(window)
        window.show()
        qapp.processEvents()
        return window

    yield create
    for window in reversed(opened):
        if not sip.isdeleted(window):
            intro = getattr(window, '_contribution_intro', None)
            if intro is not None:
                intro.reject()
            dialog = getattr(window, '_quick_start_dialog', None)
            if dialog is not None:
                dialog.reject()
            for tab in window._tabs:
                tab.ws.reset()
            window.close()
    qapp.processEvents()


@pytest.mark.parametrize('entry', ['pin', 'menu'])
def test_sidebar_remembers_both_explicit_choices_after_restart(windows, qapp, entry):
    first = windows()
    assert first.immersive.auto_action.isChecked()
    if entry == 'pin':
        first.immersive.pin.click()
    else:
        first.immersive.auto_action.trigger()
    first.close()
    qapp.processEvents()
    fixed = windows()
    assert not fixed.immersive.auto_action.isChecked()
    assert fixed.immersive.pin.isChecked() and fixed.act_pages.isChecked()
    assert fixed.reader_split.widget(0) is fixed.left_panel
    if entry == 'pin':
        fixed.immersive.pin.click()
    else:
        fixed.immersive.auto_action.trigger()
    fixed.close()
    qapp.processEvents()
    automatic = windows()
    assert automatic.immersive.auto_action.isChecked()
    assert not automatic.immersive.pin.isChecked()
    assert automatic.left_panel.parent() is automatic.immersive.overlay


@pytest.mark.parametrize('visible', [False, True])
@pytest.mark.parametrize('fullscreen', [False, True])
def test_pinned_sidebar_remembers_visibility_after_restart(windows, qapp, tmp_path, visible, fullscreen):
    source = tmp_path / 'sidebar.pdf'
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), 'Generated sidebar sample')
        document.save(source)
    window = windows()
    assert window.open_files_in_tabs([str(source)])
    window.immersive.pin.click()
    window.act_pages.setChecked(visible)
    window.immersive.fullscreen_action.setChecked(fullscreen)
    for tab in window._tabs:
        tab.ws.reset()
    window.close()
    qapp.processEvents()
    restored = windows()
    assert restored.immersive.pin.isChecked()
    assert not restored.immersive.auto_action.isChecked()
    assert restored.act_pages.isChecked() == visible
    assert restored.reader_split.widget(0) is restored.left_panel
    assert restored.open_files_in_tabs([str(source)])
    qapp.processEvents()
    assert restored.left_panel.isVisible() == visible
    restored.act_pages.trigger()
    assert restored.left_panel.isVisible() != visible
    assert restored.immersive.pin.isChecked()


def test_closing_in_fullscreen_does_not_replace_the_saved_sidebar_choice(windows, qapp):
    window = windows()
    window.immersive.pin.click()
    window.immersive.fullscreen_action.setChecked(True)
    assert window.immersive.auto_action.isChecked()
    window.close()
    qapp.processEvents()
    restored = windows()
    assert not restored.immersive.auto_action.isChecked()
    assert restored.immersive.pin.isChecked() and restored.act_pages.isChecked()


def test_outline_width_follows_user_across_restart_and_auto_hide(windows, qapp, tmp_path):
    source = tmp_path / 'outline.pdf'
    with pymupdf.open() as document:
        document.new_page()
        document.set_toc([[1, 'A long chapter title', 1]])
        document.save(source)
    window = windows()
    # Leave room for both the requested width and the reading controls.
    window.resize(1350, 850)
    assert window.open_files_in_tabs([str(source)])
    window.open_outline()
    window.immersive.pin.click()
    qapp.processEvents()
    window.reader_split.moveSplitter(390, 1)
    assert window.left_panel.width() == 390
    window.act_pages.setChecked(False)
    window.close()
    qapp.processEvents()
    restored = windows()
    restored.resize(1350, 850)
    assert restored.open_files_in_tabs([str(source)])
    restored.open_outline()
    qapp.processEvents()
    assert restored.left_panel.width() == 390
    restored.act_tools.setChecked(True)
    qapp.processEvents()
    assert restored.reader_split.sizes()[2] >= restored.tools_panel.minimumWidth()
    restored.act_tools.setChecked(False)
    restored.immersive.pin.click()
    restored.immersive.reveal()
    assert restored.immersive.overlay.width() == 390
    restored.reset_ui_preferences()
    assert restored.immersive.overlay.width() == 300


@pytest.mark.parametrize('layout_change', ['reopen', 'pin', 'borderless', 'drag_closed'])
@pytest.mark.parametrize('panel_name', ['tools', 'translation'])
def test_right_sidebar_reopens_at_readable_width(windows, qapp, tmp_path, layout_change, panel_name):
    source = tmp_path / 'sidebars.pdf'
    with pymupdf.open() as document:
        document.new_page()
        document.save(source)
    window = windows()
    # Leave room for both the requested width and the reading controls.
    window.resize(1350, 850)
    assert window.open_files_in_tabs([str(source)])
    action = window.act_tools if panel_name == 'tools' else window.act_translation
    action.trigger()
    qapp.processEvents()
    panel = window.tools_panel if panel_name == 'tools' else window._translation.panel
    split = window.reader_split
    assert panel.visibleRegion().boundingRect().width() >= panel.minimumWidth()
    if layout_change == 'reopen':
        split.moveSplitter(split.width() - split.handleWidth() - 315, split.indexOf(panel))
        assert split.sizes()[split.indexOf(panel)] == 315
    if layout_change == 'drag_closed':
        split.moveSplitter(split.width(), split.indexOf(panel))
        assert split.sizes()[split.indexOf(panel)] == 0
    action.trigger()
    qapp.processEvents()
    if layout_change == 'pin':
        window.immersive.pin.click()
    elif layout_change == 'borderless':
        window.immersive.borderless_action.trigger()
        window.immersive.borderless_action.trigger()
    action.trigger()
    qapp.processEvents()
    assert action.isChecked() and panel.isVisible()
    assert panel.visibleRegion().boundingRect().width() >= panel.minimumWidth()
    if layout_change == 'reopen':
        assert split.sizes()[split.indexOf(panel)] == 315
    assert window.reader_frame.visibleRegion().boundingRect().width() > 0


def test_restoring_interface_layout_resets_the_sidebar_preference(windows, qapp):
    window = windows()
    window.immersive.pin.click()
    window.reset_ui_preferences()
    window.close()
    qapp.processEvents()
    restored = windows()
    assert restored.immersive.auto_action.isChecked()
    assert not restored.immersive.pin.isChecked()


def test_an_explicit_sidebar_choice_in_fullscreen_also_applies_after_leaving(windows):
    window = windows()
    window.immersive.fullscreen_action.setChecked(True)
    window.immersive.pin.click()
    window.immersive.fullscreen_action.setChecked(False)
    assert not window.immersive.auto_action.isChecked()
    assert window.immersive.pin.isChecked() and window.act_pages.isChecked()
    restored = windows()
    assert not restored.immersive.auto_action.isChecked()


def test_guide_shows_real_ui_images_finishes_once_and_can_be_replayed(windows, qapp, monkeypatch):
    from app import ocrui
    downloads = []
    gitee_downloads = []
    monkeypatch.setattr(ocrui, 'download_and_install_runtime', lambda host: downloads.append(host) or False)
    monkeypatch.setattr(ocrui, 'open_ocr_gitee_download', gitee_downloads.append)
    window = windows()
    window._window_settings.setValue('onboarding/contributionsV1Seen', True)
    window.show_first_run_guide()
    qapp.processEvents()
    dialog = window._quick_start_dialog
    assert dialog.isVisible() and dialog.progress.text() == '1 / 9'
    assert not dialog.back_button.isEnabled()
    for index in range(len(dialog.steps)):
        assert dialog.step == index
        assert not dialog.preview.source.isNull(), 'Each step needs a packaged current-UI capture'
        pixmap = dialog.preview.pixmap()
        assert not pixmap.isNull()
        assert pixmap.devicePixelRatioF() == dialog.preview.devicePixelRatioF()
        assert pixmap.width() <= dialog.preview.source.width()
        assert dialog.import_ocr_button.isVisible() == (index in (0, 5))
        assert dialog.ocr_download.isVisible() == (index == 5)
        assert dialog.feature_overview_button.isVisible()
        if index == 5:
            assert '工具 → 文字识别（OCR）' in dialog.description.text()
            assert '安装本地 OCR 增强包' in dialog.description.text()
            assert not dialog.ocr_download.openExternalLinks()
            assert 'ZhiXuPDF-OCR-win-x64.zip' in dialog.ocr_download.text()
            assert dialog.ocr_download.text().index('GitHub') < dialog.ocr_download.text().index('Gitee')
            dialog.ocr_download.linkActivated.emit('download')
            assert downloads == [dialog]
            dialog.ocr_download.linkActivated.emit('gitee')
            assert gitee_downloads == [dialog]
        if index == 6:
            assert '识别范围' in dialog.description.text() and '开始识别' in dialog.description.text()
        if index == 7:
            assert '编辑 → 区域摘录' in dialog.description.text() and 'Ctrl+Shift+R' in dialog.description.text()
            assert dialog.steps[index][1] == 'crop-select.png'
        if index == 8:
            assert all(term in dialog.description.text() for term in ('成品预览', '上半页', '下半页', '另存为', '覆盖当前 PDF'))
            assert dialog.steps[index][1] == 'crop-place.png' and dialog.next_button.text() == '开始使用'
        dialog.next_button.click()
    assert window._quick_start_dialog is None
    window.close()
    qapp.processEvents()
    restarted = windows()
    restarted.show_first_run_guide()
    assert getattr(restarted, '_quick_start_dialog', None) is None
    restarted.quick_start_action.trigger()
    assert restarted._quick_start_dialog is not None
    restarted._quick_start_dialog.skip_button.click()


@pytest.mark.parametrize('assigned', [['F7'], []])
def test_region_guide_uses_current_shortcut(windows, assigned):
    window = windows()
    values = window.shortcut_manager.values()
    values['document.crop'] = assigned
    assert not window.shortcut_manager.apply(values)
    window.quick_start_action.trigger()
    guide = window._quick_start_dialog
    guide._show_step(7)
    text = guide.description.text()
    assert '编辑 → 区域摘录' in text and 'Ctrl+Shift+R' not in text
    assert ('F7' in text) == bool(assigned)


@pytest.mark.parametrize('method, assigned', [('click', []), ('key', []), ('key', ['F7'])])
def test_open_overview_from_guide(windows, qapp, monkeypatch, method, assigned):
    from pathlib import Path
    from PyQt6.QtGui import QDesktopServices, QKeySequence
    from PyQt6.QtTest import QSignalSpy

    opened = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(url) or True)
    window = windows()
    values = window.shortcut_manager.values()
    values['app.feature_overview'] = assigned
    assert not window.shortcut_manager.apply(values)
    window.quick_start_action.trigger()
    qapp.processEvents()
    guide = window._quick_start_dialog
    shortcut = QKeySequence(assigned[0] if assigned else 'Alt+F')
    assert guide.feature_overview_button.shortcut() == shortcut
    if method == 'click':
        guide.feature_overview_button.click()
    else:
        clicked = QSignalSpy(guide.feature_overview_button.clicked)
        QTest.keySequence(guide.next_button, shortcut)
        assert len(clicked) or clicked.wait(1000)
    qapp.processEvents()
    assert len(opened) == 1 and opened[0].isLocalFile()
    assert Path(opened[0].toLocalFile()) == Path(__file__).resolve().parents[1] / 'docs' / 'features.html'
    assert guide.isVisible() and guide.step == 0


@pytest.mark.parametrize('step', [0, 5])
def test_guide_opens_ocr_zip_picker_without_a_document(windows, monkeypatch, step):
    from PyQt6.QtWidgets import QFileDialog
    from app import ocrui

    window = windows()
    assert not window.ws.pages
    window.quick_start_action.trigger()
    guide = window._quick_start_dialog
    for _ in range(step):
        guide.next_button.click()
    assert guide.import_ocr_button.isVisible()
    opened = []

    def cancel_picker(parent, title, directory, file_filter):
        opened.append((parent, file_filter))
        return '', ''

    monkeypatch.setattr(QFileDialog, 'getOpenFileName', cancel_picker)
    guide.import_ocr_button.click()
    assert opened == [(guide, 'OCR 增强包 (*.zip)')]
    assert guide.step == step and guide.isVisible()
    monkeypatch.setattr(ocrui, 'install_local_runtime', lambda parent: True)
    guide.import_ocr_button.click()
    assert guide.step == 6 and not guide.import_ocr_button.isVisible()


@pytest.mark.parametrize('dismissal', ['skip', 'escape', 'close'])
def test_dismissing_the_guide_is_remembered(windows, qapp, dismissal):
    window = windows()
    window._window_settings.setValue('onboarding/contributionsV1Seen', True)
    window.show_first_run_guide()
    qapp.processEvents()
    dialog = window._quick_start_dialog
    dialog.next_button.click()
    dialog.back_button.click()
    assert dialog.step == 0
    if dismissal == 'skip':
        dialog.skip_button.click()
    elif dismissal == 'escape':
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
    else:
        dialog.close()
    assert window._quick_start_dialog is None
    window.show_first_run_guide()
    assert window._quick_start_dialog is None


@pytest.mark.parametrize('dismissal', ['start', 'escape', 'close'])
def test_contribution_intro_reaches_existing_users_once_and_survives_layout_reset(windows, qapp, monkeypatch, dismissal):
    window = windows()
    window._window_settings.setValue('onboarding/quickStartSeen', True)
    window.updates.set_automatic(False)
    window.updates.set_reminders_enabled(False)
    window.show_first_run_guide()
    intro = window._contribution_intro
    window.show_first_run_guide()
    assert window._contribution_intro is intro and intro.isVisible()
    assert not window._window_settings.value('onboarding/contributionsV1Seen', False, type=bool)
    names = [label.text() for label in intro.findChildren(QLabel) if label.objectName() == 'contributorName']
    assert len(names) == len(set(names)) == 49
    button = intro.findChild(QDialogButtonBox).buttons()[0]
    assert button.text() == '开始使用'
    if dismissal == 'start':
        button.click()
    elif dismissal == 'escape':
        QTest.keyClick(intro, Qt.Key.Key_Escape)
    else:
        intro.close()
    qapp.processEvents()
    assert window._contribution_intro is None
    assert window._window_settings.value('onboarding/contributionsV1Seen', False, type=bool)
    assert getattr(window, '_quick_start_dialog', None) is None
    window.reset_ui_preferences()
    window.close()
    qapp.processEvents()
    import app
    monkeypatch.setattr(app, '__version__', '1.0.1')
    restarted = windows()
    restarted.show_first_run_guide()
    assert getattr(restarted, '_contribution_intro', None) is None
    assert getattr(restarted, '_quick_start_dialog', None) is None


def test_new_user_sees_contributions_before_the_existing_guide(windows, qapp):
    window = windows()
    window.show_first_run_guide()
    intro = window._contribution_intro
    assert QApplication.activeModalWidget() is intro
    assert getattr(window, '_quick_start_dialog', None) is None
    intro.reject()
    qapp.processEvents()
    guide = window._quick_start_dialog
    assert guide.isVisible() and QApplication.activeModalWidget() is guide
    guide.skip_button.click()
    window.show_first_run_guide()
    assert window._contribution_intro is None and window._quick_start_dialog is None


@pytest.mark.parametrize('busy', ['opening', 'saving', 'task', 'modal'])
def test_contribution_intro_waits_until_the_main_window_is_idle(windows, qapp, busy):
    window = windows()
    window._window_settings.setValue('onboarding/quickStartSeen', True)
    modal = QDialog(window)
    if busy == 'opening': window._opening_paths = ['pending startup path']
    elif busy == 'saving': window._saving = True
    elif busy == 'task': window._task_dialog = modal
    else: modal.open()
    window.show_first_run_guide()
    assert getattr(window, '_contribution_intro', None) is None
    assert not window._window_settings.value('onboarding/contributionsV1Seen', False, type=bool)
    window._opening_paths = []
    window._saving = False
    window._task_dialog = None
    modal.reject()
    QTest.qWait(450)
    assert window._contribution_intro.isVisible()
    window._contribution_intro.reject()


def test_manual_contributions_also_record_the_milestone_receipt(windows, qapp):
    window = windows()
    window._window_settings.setValue('onboarding/quickStartSeen', True)
    seen = []
    def dismiss():
        dialog = QApplication.activeModalWidget()
        seen.append(dialog.windowTitle())
        dialog.reject()
    QTimer.singleShot(0, dismiss)
    window.contribution_action.trigger()
    assert seen == ['贡献']
    assert window._window_settings.value('onboarding/contributionsV1Seen', False, type=bool)
    window.show_first_run_guide()
    assert getattr(window, '_contribution_intro', None) is None
