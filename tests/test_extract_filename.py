"""提取文件名可在侧栏和应用设置中选择，默认带本地时间戳。"""
import json
import os
import re
import time
from pathlib import Path

import pytest
import pymupdf
from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QFileDialog

from app import i18n
from app.savesettings import (
    DEFAULT_EXTRACT_NAME_PRESET, EXTRACT_NAME_KEY, EXTRACT_NAME_PRESETS, EXTRACT_TEXT_KEY,
    EXTRACT_PATTERN_KEY, compact_page_label, extract_filename, extract_name_preset,
    safe_filename_stem, translate_pattern,
)
from app.ui import MainWindow
from test_review_ui import qapp  # noqa: F401  离屏 Qt 需要显式加载界面字体

LOCALES = Path(__file__).resolve().parents[1] / 'app' / 'locales'
LANGUAGES = ['zh-CN', 'zh-TW', 'en', 'de', 'es', 'fr', 'ja', 'ko']
STAMP = r'\d{8}_\d{6}'
MOMENT = time.mktime((2026, 12, 24, 11, 39, 0, 0, 0, -1))


def use_language(monkeypatch, language):
    load = lambda code: json.loads((LOCALES / f'{code}.json').read_text(encoding='utf-8'))
    monkeypatch.setattr(i18n, '_language', language)
    monkeypatch.setattr(i18n, '_english', {} if language == 'zh-CN' else load('en'))
    monkeypatch.setattr(i18n, '_catalogue', {} if language in ('zh-CN', 'en') else load(language))


def catalogue(language):
    return {} if language == 'zh-CN' else json.loads((LOCALES / f'{language}.json').read_text(encoding='utf-8'))


def word(language, key):
    return catalogue(language).get(key, key)


def stem(language):
    return os.path.splitext(word(language, '抽取.pdf'))[0]


def settings_at(tmp_path):
    return QSettings(str(tmp_path / 'extract-name.ini'), QSettings.Format.IniFormat)


# --- 预设与持久化 -----------------------------------------------------------

def test_default_preset_is_extract_timestamp(tmp_path):
    assert DEFAULT_EXTRACT_NAME_PRESET == 'extract_timestamp'
    assert extract_name_preset(settings_at(tmp_path)) == 'extract_timestamp'
    assert len(EXTRACT_NAME_PRESETS) == 6


@pytest.mark.parametrize('preset', EXTRACT_NAME_PRESETS)
def test_preset_persists_in_qsettings(tmp_path, preset):
    settings_at(tmp_path).setValue(EXTRACT_NAME_KEY, preset)
    settings_at(tmp_path).sync()
    assert extract_name_preset(settings_at(tmp_path)) == preset


@pytest.mark.parametrize('bad', ['', 'nonsense', 'EXTRACT_TIMESTAMP', 3, True])
def test_invalid_preset_falls_back_to_default(tmp_path, bad):
    settings = settings_at(tmp_path)
    settings.setValue(EXTRACT_NAME_KEY, bad)
    assert extract_name_preset(settings) == 'extract_timestamp'
    assert extract_filename(bad, '合同.pdf', [0], MOMENT) == '抽取_20261224_113900.pdf'


# --- 五种预设 ---------------------------------------------------------------

def test_five_presets_chinese_examples():
    src, pages = 'D:/docs/合同.pdf', [0, 1, 2, 4]
    assert extract_filename('extract_timestamp', src, pages, MOMENT) == '抽取_20261224_113900.pdf'
    assert extract_filename('source_extract_timestamp', src, pages, MOMENT) == '合同_抽取_20261224_113900.pdf'
    assert extract_filename('source_pages', src, pages, MOMENT) == '合同_第1-3,5页.pdf'
    assert extract_filename('source_extract', src, pages, MOMENT) == '合同_抽取.pdf'
    assert extract_filename('fixed', src, pages, MOMENT) == '抽取.pdf'


def test_default_timestamp_uses_current_local_time():
    before = time.strftime('%Y%m%d_%H%M%S', time.localtime())
    name = extract_filename('extract_timestamp')
    after = time.strftime('%Y%m%d_%H%M%S', time.localtime())
    assert re.fullmatch(rf'抽取_{STAMP}\.pdf', name)
    assert name[3:-4] in (before, after)


@pytest.mark.parametrize('source', [None, ''])
def test_no_source_filename_fallbacks(source):
    pages = [0, 1, 2, 4]
    assert extract_filename('source_extract_timestamp', source, pages, MOMENT) == '抽取_20261224_113900.pdf'
    assert extract_filename('source_pages', source, pages, MOMENT) == '抽取_第1-3,5页.pdf'
    assert extract_filename('source_extract', source, pages, MOMENT) == '抽取.pdf'


def test_only_consecutive_pages_are_compressed_in_export_order():
    assert compact_page_label([0, 1, 2, 4]) == '1-3,5'
    assert compact_page_label([4, 0, 2, 1]) == '5,1,3,2'
    assert compact_page_label([2, 0, 0]) == '3,1,1'
    assert compact_page_label([6]) == '7'
    assert compact_page_label([0, 1]) == '1-2'
    assert compact_page_label([0, 2, 4, 6]) == '1,3,5,7'


def test_long_page_list_is_truncated_at_comma():
    label = compact_page_label(range(0, 400, 2))
    assert len(label) <= 40
    assert label.endswith('…')
    assert re.fullmatch(r'(\d+,)+\d+…', label)
    name = extract_filename('source_pages', '合同.pdf', range(0, 400, 2))
    assert len(name) < 120 and name.startswith('合同_第1,3,5,') and name.endswith('…页.pdf')


def test_windows_illegal_characters_are_sanitized():
    assert safe_filename_stem('a<b>c:d"e/f\\g|h?i*j\x01k') == 'a_b_c_d_e_f_g_h_i_j_k'
    assert safe_filename_stem('报告. . ') == '报告'
    assert safe_filename_stem('...  ') == ''
    long_name = '长' * 200
    assert len(safe_filename_stem(long_name)) == 60
    name = extract_filename('source_extract', 'C:/x/合:同*?. .pdf', [0])
    assert name == '合_同___抽取.pdf'
    assert not re.search(r'[<>:"/\\\\|?*\x00-\x1f]', name)
    # 原文件名只剩非法字符时按没有原文件名处理
    assert extract_filename('source_extract', 'C:/x/... .pdf', [0]) == '抽取.pdf'


@pytest.mark.parametrize('language', LANGUAGES)
def test_presets_follow_translations(monkeypatch, language):
    use_language(monkeypatch, language)
    base = stem(language)
    src, pages = '合同.pdf', [0, 1, 2, 4]
    assert extract_filename('extract_timestamp', src, pages, MOMENT) == f'{base}_20261224_113900.pdf'
    assert extract_filename('source_extract_timestamp', src, pages, MOMENT) == f'合同_{base}_20261224_113900.pdf'
    assert extract_filename('source_pages', src, pages, MOMENT) == '合同_' + word(language, '第{p0}页').format(p0='1-3,5') + '.pdf'
    assert extract_filename('source_extract', src, pages, MOMENT) == f'合同_{base}.pdf'
    assert extract_filename('fixed', src, pages, MOMENT) == f'{base}.pdf'
    assert i18n.tr('抽取.pdf').endswith('.pdf')


# --- 界面 ---------------------------------------------------------------

@pytest.fixture
def loaded_window(qapp, tmp_path):
    win = MainWindow(resume_last=False)
    win.resize(1100, 900)
    win.show()
    path = tmp_path / '合同.pdf'
    with pymupdf.open() as doc:
        for i in range(8):
            doc.new_page().insert_text((50, 60), str(i + 1))
        doc.save(path)
    win._ingest([str(path)], replace=True)
    qapp.processEvents()
    win.export_tools
    yield win
    win.ws.reset()
    win.store.close_all()
    win.close()
    win.deleteLater()
    qapp.processEvents()


def capture_dialog_default(monkeypatch):
    seen = {}

    def fake_dialog(parent, title, default, *args, **kwargs):
        seen['default'] = default
        return '', ''

    monkeypatch.setattr(QFileDialog, 'getSaveFileName', staticmethod(fake_dialog))
    return seen


EXPECTED = {
    'extract_timestamp': re.compile(rf'^抽取_{STAMP}\.pdf$'),
    'source_extract_timestamp': re.compile(rf'^合同_抽取_{STAMP}\.pdf$'),
    'source_pages': re.compile(r'^合同_第1-3,5页\.pdf$'),
    'source_extract': re.compile(r'^合同_抽取\.pdf$'),
    'fixed': re.compile(r'^抽取\.pdf$'),
    'custom': re.compile(r'^抽取\.pdf$'),
}


@pytest.mark.parametrize('preset', EXTRACT_NAME_PRESETS)
@pytest.mark.parametrize('delete_after', [False, True])
def test_dialog_default_and_sidebar_hint_follow_preset(loaded_window, monkeypatch, preset, delete_after):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, preset)
    seen = capture_dialog_default(monkeypatch)
    window.extract_range.setText('1-3,5')
    window._update_export_controls()
    assert window.extract_feedback.text() == '已选 4 页'
    shown = window.extract_name_hint.fullText()
    window._extract_pages('1-3,5', delete_after=delete_after)
    default = Path(seen['default']).name
    assert EXPECTED[preset].fullmatch(default), default
    if 'timestamp' in preset:
        assert shown == ('抽取 + 时间戳' if preset == 'extract_timestamp' else '合同_抽取 + 时间戳')
    else:
        assert default == shown
    assert len(window.ws.pages) == 8  # 取消提取并删除也要保留原文档


def test_sidebar_hint_uses_selected_pages_when_range_is_empty(loaded_window):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, 'source_pages')
    window.extract_range.clear()
    window.ws.set_selection({1, 2, 6})
    window._update_export_controls()
    assert window.extract_name_hint.fullText() == '合同_第2-3,7页.pdf'


def test_unsaved_document_falls_back_in_ui(loaded_window, monkeypatch):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, 'source_extract_timestamp')
    monkeypatch.setattr(window.ws, 'path', None)
    seen = capture_dialog_default(monkeypatch)
    window._extract_pages('1-2')
    assert re.fullmatch(rf'抽取_{STAMP}\.pdf', Path(seen['default']).name)


def test_settings_page_has_preset_selector_with_live_preview(loaded_window, qapp):
    from app.settingsui import SettingsCenterDialog
    window = loaded_window
    dialog = SettingsCenterDialog(window, initial_tab='saving')
    try:
        combo = dialog.extract_name_combo
        assert [combo.itemData(i) for i in range(combo.count())] == list(EXTRACT_NAME_PRESETS)
        assert combo.currentData() == 'extract_timestamp'
        assert re.fullmatch(rf'示例：抽取_{STAMP}\.pdf', dialog.extract_name_preview.fullText())
        combo.setCurrentIndex(combo.findData('source_pages'))
        assert dialog.extract_name_preview.fullText() == '示例：合同_第1-3,5页.pdf'
        assert dialog._pending.get(EXTRACT_NAME_KEY) == 'source_pages'
        combo.setCurrentIndex(combo.findData('fixed'))
        assert dialog.extract_name_preview.fullText() == '示例：抽取.pdf'
        assert window.extract_name_combo.currentData() == DEFAULT_EXTRACT_NAME_PRESET
        assert dialog._apply_changes()
        assert extract_name_preset(window._window_settings) == 'fixed'
        assert window.extract_name_combo.currentData() == 'fixed'
        window.extract_range.setText('1-3')
        assert window.extract_name_hint.fullText() == '抽取.pdf'
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()


def test_fixed_text_and_custom_fields():
    assert extract_filename('fixed', text='归档.pdf') == '归档.pdf'
    assert extract_filename('fixed', text='  .  ') == '抽取.pdf'
    assert extract_filename('fixed', text='CON') == '_CON.pdf'
    assert extract_filename('source_extract_timestamp', '合同.pdf', [0], MOMENT,
                            text='签字页') == '合同_签字页_20261224_113900.pdf'
    assert extract_filename('source_pages', '合同.pdf', [2, 0, 0], text='附件') == '合同_第3,1,1页.pdf'
    pattern = '{date}_{source}_{text}_{pages}_共{count}页_{time}'
    assert extract_filename('custom', '合同.pdf', [2, 0, 0], MOMENT, text='签字页', pattern=pattern) == (
        '20261224_合同_签字页_第3,1,1页_共3页_113900.pdf')
    assert extract_filename('custom', None, [0], MOMENT, pattern='{source}_{timestamp}.PDF') == (
        '未命名_20261224_113900.pdf')
    assert extract_filename('custom', '{date}.pdf', [0], pattern='{source}:/归档') == '{date}__归档.pdf'
    assert len(extract_filename('custom', pattern='字' * 300)) <= 144


@pytest.mark.parametrize('language', LANGUAGES)
def test_field_ids_survive_language_switch(monkeypatch, language):
    use_language(monkeypatch, language)
    pattern = 'A_{source}_{pages}_{text}_{date}_{time}_{timestamp}_{count}'
    assert translate_pattern(translate_pattern(pattern), for_storage=True) == pattern


def test_custom_name_draft_sidebar_and_save_dialog(loaded_window, qapp, monkeypatch):
    from app.settingsui import SettingsCenterDialog
    window = loaded_window
    window.open_export_tool(0)
    window.extract_range.setText('3,1,1')
    dialog = SettingsCenterDialog(window, initial_tab='saving')
    try:
        dialog.extract_name_combo.setCurrentIndex(dialog.extract_name_combo.findData('fixed'))
        editor = dialog.extract_name_editor
        editor.edit.setText('签字页')
        assert dialog.extract_name_preview.fullText() == '示例：签字页.pdf'
        assert not window._window_settings.contains(EXTRACT_TEXT_KEY)
        dialog.extract_name_combo.setCurrentIndex(dialog.extract_name_combo.findData('custom'))
        editor.edit.setText('归档_{固定文字}_')
        next(a for a in editor.insert_button.menu().actions() if a.data() == 'pages').trigger()
        assert dialog.extract_name_preview.fullText() == '示例：归档_签字页_第1-3,5页.pdf'
        assert dialog._apply_changes()
        assert window.extract_name_hint.fullText() == '归档_签字页_第3,1,1页.pdf'
        assert window._window_settings.value(EXTRACT_PATTERN_KEY) == '归档_{text}_{pages}'
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()
    field = window.extract_name_editor.edit
    field.setText('{原文件名}_归档_{页数}')
    assert window.extract_name_hint.fullText() == '合同_归档_3.pdf'
    field.editingFinished.emit()
    seen = capture_dialog_default(monkeypatch)
    window.extract()
    assert Path(seen['default']).name == '合同_归档_3.pdf'
    window.extract_name_combo.setCurrentIndex(window.extract_name_combo.findData('fixed'))
    assert field.text() == '签字页'
    assert window.extract_name_hint.fullText() == '签字页.pdf'
    saved = QSettings(window._window_settings.fileName(), QSettings.Format.IniFormat)
    assert saved.value(EXTRACT_PATTERN_KEY) == '{source}_归档_{count}'
    assert saved.value(EXTRACT_TEXT_KEY) == '签字页'


def test_failed_sidebar_text_write_restores_previous_name(loaded_window, monkeypatch):
    window = loaded_window
    window.open_export_tool(0)
    window.extract_name_combo.setCurrentIndex(window.extract_name_combo.findData('fixed'))
    field = window.extract_name_editor.edit
    field.setText('附件')
    field.editingFinished.emit()
    monkeypatch.setattr('app.savesettings.save_preferences', lambda *_: False)
    field.setText('未保存')
    field.editingFinished.emit()
    assert field.text() == '附件'
    assert window._extract_default_name([0]) == '附件.pdf'


def test_sidebar_commits_on_enter_and_updates_after_settings_change(loaded_window, qapp):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from app.settingsui import SettingsCenterDialog

    win = loaded_window
    win.open_export_tool(0)
    win.extract_range.setText('1,3')
    field = win.extract_name_editor.edit
    field.setFocus()
    QTest.keyClicks(field, 'Invoice')
    QTest.keyClick(field, Qt.Key.Key_Return)
    assert win._window_settings.value(EXTRACT_TEXT_KEY) == 'Invoice'
    assert win.extract_name_hint.fullText() == 'Invoice + 时间戳'
    assert win.extract_name_hint.isVisible()
    dlg = SettingsCenterDialog(win, initial_tab='saving')
    try:
        assert dlg.extract_name_editor.edit.text() == 'Invoice'
        dlg.extract_name_editor.edit.setText('收据')
        assert win.extract_name_hint.fullText() == 'Invoice + 时间戳'
        assert dlg._apply_changes()
        assert win.extract_name_hint.fullText() == '收据 + 时间戳'
        assert field.text() == '收据'
    finally:
        dlg.close()
        dlg.deleteLater()
        qapp.processEvents()


def test_custom_no_temporary_source_or_duplicate_extension(loaded_window, monkeypatch):
    window = loaded_window
    window.open_export_tool(0)
    window.extract_range.setText('1-3')
    monkeypatch.setattr(window.store, 'is_temporary_source', lambda _: True)
    window.extract_name_combo.setCurrentIndex(window.extract_name_combo.findData('custom'))
    window.extract_name_editor.edit.setText('{原文件名}_附件_{页数}.PDF')
    seen = capture_dialog_default(monkeypatch)
    window.extract()
    assert window.extract_name_hint.fullText() == Path(seen['default']).name == '未命名_附件_3.pdf'


def test_sidebar_selects_and_remembers_name_without_opening_settings(loaded_window, qapp, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from app.settingsui import SettingsCenterDialog
    window = loaded_window
    window.open_export_tool(0)
    window.extract_range.setText('3,1,1')
    qapp.processEvents()
    combo = window.extract_name_combo
    assert combo.isVisible() and combo.size() == window.extract_range.size()
    assert [combo.itemData(i) for i in range(combo.count())] == list(EXTRACT_NAME_PRESETS)
    assert combo.currentData() == DEFAULT_EXTRACT_NAME_PRESET
    combo.setFocus()
    QTest.keyClick(combo, Qt.Key.Key_Down)
    QTest.keyClick(combo, Qt.Key.Key_Down)
    assert combo.currentData() == 'source_pages'
    assert window.extract_name_hint.fullText() == '合同_第3,1,1页.pdf'
    seen = capture_dialog_default(monkeypatch)
    window.extract()
    assert Path(seen['default']).name == '合同_第3,1,1页.pdf'
    assert window.extract_range.text() == '3,1,1'
    saved = QSettings(window._window_settings.fileName(), QSettings.Format.IniFormat)
    assert extract_name_preset(saved) == 'source_pages'
    dialog = SettingsCenterDialog(window, initial_tab='saving')
    try:
        assert dialog.extract_name_combo.currentData() == 'source_pages'
        assert not dialog.apply_button.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_sidebar_rolls_back_name_if_saving_fails(loaded_window, monkeypatch):
    window = loaded_window
    window.open_export_tool(0)
    window.extract_range.setText('1-2')
    monkeypatch.setattr('app.savesettings.save_preferences', lambda *_: False)
    combo = window.extract_name_combo
    combo.setCurrentIndex(combo.findData('fixed'))
    assert combo.currentData() == DEFAULT_EXTRACT_NAME_PRESET
    assert window.extract_name_hint.fullText() == '抽取 + 时间戳'
    assert '无法保存设置' in window.statusBar().currentMessage()
    assert window.extract_button.isEnabled()


def test_sidebar_syncs_other_window_without_writing_back(loaded_window, monkeypatch):
    from PyQt6.QtCore import QEvent
    window = loaded_window
    window.open_export_tool(0)
    window.extract_range.setText('1-2')
    other = QSettings(window._window_settings.fileName(), QSettings.Format.IniFormat)
    other.setValue(EXTRACT_NAME_KEY, 'source_pages')
    other.sync()
    monkeypatch.setattr(window, 'isActiveWindow', lambda: True)
    monkeypatch.setattr('app.savesettings.save_preferences', lambda *_: pytest.fail('unexpected write'))
    window.changeEvent(QEvent(QEvent.Type.ActivationChange))
    assert window.extract_name_combo.currentData() == 'source_pages'
    assert window.extract_name_hint.fullText() == '合同_第1-2页.pdf'


def test_page_name_matches_exported_order_and_repetitions(loaded_window, monkeypatch, tmp_path):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, 'source_pages')
    window.extract_range.setText('3,1,1')
    target = tmp_path / '合同_第3,1,1页.pdf'
    assert window.extract_name_hint.fullText() == target.name

    def save(parent, title, suggested, *args):
        assert Path(suggested).name == target.name
        return str(target), ''

    monkeypatch.setattr(QFileDialog, 'getSaveFileName', staticmethod(save))
    monkeypatch.setattr(window, '_show_export_success', lambda *a, **kw: None)
    window.extract()
    with pymupdf.open(target) as doc:
        assert [page.get_text().strip() for page in doc] == ['3', '1', '1']


def test_save_time_and_collision_in_configured_folder(loaded_window, monkeypatch, tmp_path):
    from app import savesettings
    from types import SimpleNamespace
    window = loaded_window
    monkeypatch.setattr('app.ui.export_path', lambda name: str(tmp_path / name))
    seen = capture_dialog_default(monkeypatch)
    now = MOMENT
    clock = SimpleNamespace(strftime=time.strftime, localtime=lambda _: time.localtime(now))
    monkeypatch.setattr(savesettings, 'time', clock)
    window.extract_range.setText('1-2')
    assert window.extract_name_hint.fullText() == '抽取 + 时间戳'
    now += 61
    existing = tmp_path / '抽取_20261224_114001.pdf'
    existing.write_bytes(b'preserve')
    window.extract()
    assert Path(seen['default']) == tmp_path / '抽取_20261224_114001 (2).pdf'
    assert existing.read_bytes() == b'preserve'


def test_long_name_and_invalid_range(loaded_window, monkeypatch, qapp):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, 'source_pages')
    monkeypatch.setattr(window.ws, 'path', '合同附件' * 12 + '.pdf')
    window.open_export_tool(0)
    window.extract_range.setText('1,3')
    qapp.processEvents()
    label = window.extract_name_hint
    assert '…' in label.text() and not label.wordWrap()
    assert label.toolTip() == label.accessibleName() == '合同附件' * 12 + '_第1,3页.pdf'
    window.extract_range.setText('99')
    assert label.isHidden() and not label.toolTip()
    assert not window.extract_button.isEnabled()


def test_attachment_does_not_leak_temporary_name(loaded_window, monkeypatch):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, 'source_pages')
    monkeypatch.setattr(window.store, 'is_temporary_source', lambda path: True)
    seen = capture_dialog_default(monkeypatch)
    window.extract_range.setText('1')
    window.extract()
    assert window.extract_name_hint.fullText() == Path(seen['default']).name == '抽取_第1页.pdf'


def test_saving_options_fit_small_window_with_long_translations(loaded_window, monkeypatch, qapp):
    from app.savesettings import SKIP_CONFIRMATION_KEY
    from app.settingsui import SettingsCenterDialog
    from app.themes import current_font_scale, current_theme, theme_manager

    use_language(monkeypatch, 'de')
    loaded_window._window_settings.setValue(SKIP_CONFIRMATION_KEY, True)
    original_scale = current_font_scale()
    theme = current_theme().key
    theme_manager().apply(theme, font_scale=120)
    dialog = SettingsCenterDialog(loaded_window, initial_tab='saving')
    try:
        dialog.resize(740, 480)
        dialog.show()
        scroll = dialog.stack.currentWidget()
        combo = dialog.extract_name_combo
        combo.setCurrentIndex(combo.findData('source_extract_timestamp'))
        for restore in (False, True):
            if restore:
                dialog.restore_overwrite_btn.click()
            qapp.processEvents()
            assert scroll.horizontalScrollBar().maximum() == 0
            assert combo.height() == dialog.save_mode_combo.height()
            assert combo.width() > 0 and combo.isVisible()
            assert dialog.extract_name_preview.toolTip().endswith('.pdf')
    finally:
        dialog.deleteLater()
        qapp.processEvents()
        theme_manager().apply(theme, font_scale=original_scale)


def visible_sections(dialog):
    from PyQt6.QtCore import Qt
    return [dialog.nav.item(row).data(Qt.ItemDataRole.UserRole)
            for row in range(dialog.nav.count()) if not dialog.nav.item(row).isHidden()]


@pytest.mark.parametrize('language', ['zh-CN', 'en'])
@pytest.mark.parametrize('query', ['提取文件名', '文件名', '时间戳', '抽取', 'extract', 'filename', 'timestamp', 'Filename'])
def test_settings_search_finds_saving_by_extract_filename_aliases(loaded_window, monkeypatch, qapp, language, query):
    from app.settingsui import SettingsCenterDialog
    use_language(monkeypatch, language)
    dialog = SettingsCenterDialog(loaded_window, initial_tab='saving')
    try:
        dialog.search.setText(query)
        dialog.filter_sections(query)
        assert 'saving' in visible_sections(dialog), (language, query, visible_sections(dialog))
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()
