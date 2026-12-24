"""Issue #122: 提取结果的默认文件名可在「应用设置 → 保存与备份」选择预设，默认带本地时间戳。"""
import json
import os
import re
import time
from pathlib import Path

import pytest
import pymupdf
from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication, QFileDialog

from app import i18n
from app.savesettings import (
    DEFAULT_EXTRACT_NAME_PRESET, EXTRACT_NAME_KEY, EXTRACT_NAME_PRESETS, compact_page_label,
    extract_filename, extract_name_preset, safe_filename_stem,
)
from app.ui import MainWindow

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
    assert len(EXTRACT_NAME_PRESETS) == 5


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


def test_consecutive_pages_are_compressed_in_document_order():
    assert compact_page_label([0, 1, 2, 4]) == '1-3,5'
    assert compact_page_label([4, 0, 2, 1]) == '1-3,5'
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

@pytest.fixture(scope='module')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def loaded_window(qapp, tmp_path):
    win = MainWindow()
    win.resize(1100, 900)
    win.show()
    path = tmp_path / '合同.pdf'
    with pymupdf.open() as doc:
        for _ in range(8):
            doc.new_page()
        doc.save(path)
    win._ingest([str(path)], replace=True)
    qapp.processEvents()
    win.export_tools
    yield win
    win.ws.reset()
    win.close()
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
}


@pytest.mark.parametrize('preset', EXTRACT_NAME_PRESETS)
@pytest.mark.parametrize('delete_after', [False, True])
def test_dialog_default_and_sidebar_hint_follow_preset(loaded_window, monkeypatch, preset, delete_after):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, preset)
    seen = capture_dialog_default(monkeypatch)
    window.extract_range.setText('1-3,5')
    window._update_export_controls()
    hint = window.extract_feedback.text()
    assert hint.startswith('已选 4 页\n'), hint
    assert ' · ' not in hint
    shown = hint.split('\n', 1)[1]
    assert EXPECTED[preset].fullmatch(shown), hint
    window._extract_pages('5,1-3', delete_after=delete_after)
    default = Path(seen['default']).name
    assert EXPECTED[preset].fullmatch(default), default
    if 'timestamp' not in preset:
        assert default == shown


def test_sidebar_hint_uses_selected_pages_when_range_is_empty(loaded_window):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, 'source_pages')
    window.extract_range.clear()
    window.ws.set_selection({1, 2, 6}, None) if hasattr(window.ws, 'set_selection') else None
    window._update_export_controls()
    hint = window.extract_feedback.text()
    indices = window.ws.extract_indices('')
    assert hint.endswith('\n合同_第' + compact_page_label(indices) + '页.pdf'), hint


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
        assert re.fullmatch(rf'示例：抽取_{STAMP}\.pdf', dialog.extract_name_preview.text())
        combo.setCurrentIndex(combo.findData('source_pages'))
        assert dialog.extract_name_preview.text() == '示例：合同_第1-3,5页.pdf'
        assert dialog._pending.get(EXTRACT_NAME_KEY) == 'source_pages'
        combo.setCurrentIndex(combo.findData('fixed'))
        assert dialog.extract_name_preview.text() == '示例：抽取.pdf'
        assert dialog._apply_changes()
        assert extract_name_preset(window._window_settings) == 'fixed'
        window.extract_range.setText('1-3')
        assert window.extract_feedback.text().endswith('\n抽取.pdf')
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()


# --- 打磨：侧栏两行显示与设置搜索别名 ---------------------------------------


def test_sidebar_feedback_puts_filename_on_second_line(loaded_window):
    window = loaded_window
    window._window_settings.setValue(EXTRACT_NAME_KEY, 'extract_timestamp')
    window.extract_range.setText('1-3,5')
    window._update_export_controls()
    lines = window.extract_feedback.text().split('\n')
    assert len(lines) == 2, lines
    assert lines[0] == '已选 4 页'
    assert re.fullmatch(rf'抽取_{STAMP}\.pdf', lines[1]), lines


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
