"""Unified multi-section Application Settings center."""
from __future__ import annotations

import sys
from contextlib import nullcontext

from PyQt6.QtCore import QSettings, QSignalBlocker, QSize, Qt
from PyQt6.QtGui import QShortcut
from PyQt6.QtWidgets import (
    QButtonGroup, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPushButton, QRadioButton, QScrollArea, QSizePolicy, QStackedWidget,
    QVBoxLayout, QWidget,
)

from app.exportdialogs import CARD_QSS, hint
from app.i18n import LANGUAGE_KEY, LANGUAGES, mark_text, tr
from app.icons import brand_icon, toolbar_icon
from app.instance import QUICK_START_KEY, WINDOW_OPEN_MODE_KEY, quick_start_enabled, window_open_mode
from app.readinghistory import HISTORY_ENABLED_KEY
from app.runtime import portable_root, preferences, settings_lock
from app.savesettings import (
    EXTRACT_NAME_KEY, EXTRACT_PATTERN_KEY, EXTRACT_TEXT_KEY, MODE_KEY, SKIP_CONFIRMATION_KEY,
    default_save_mode, extract_filename, extract_name_preset, extract_preset_labels, extract_text,
    save_preferences, skips_overwrite_confirmation,
)
from app.settingwidgets import SettingSwitch
from app.shortcuts import bind_window, conflicts as shortcut_conflicts
from app.themes import (
    FONT_SCALES, FONT_SCALE_SETTING, THEMES, THEME_SETTING,
    current_theme, saved_font_scale, scaled_font_pixels, set_theme_style, theme_manager, theme_swatch,
)
from app.translation.config import SELECTION_BAR_KEY
from app.updates import (
    AUTOMATIC_UPDATES_KEY, UPDATE_APIS, UPDATE_REMINDERS_KEY, UPDATE_SOURCE_KEY, update_check_disclosure,
)

RESUME_LAST_KEY = 'reading/resumeLast'

SETTINGS_SECTIONS: tuple[tuple[str, str, str, str], ...] = (
    ('general', mark_text('常规'), mark_text('界面字号、窗口打开方式、阅读交互、语言与主题'), 'sliders'),
    ('saving', mark_text('保存与备份'), mark_text('默认保存策略与覆盖原文件前的安全提醒'), 'save'),
    ('storage', mark_text('存储管理'), mark_text('管理 OCR 组件、任务缓存、默认输出位置与磁盘空间'), 'hard-drive'),
    ('translation', mark_text('翻译设置'), mark_text('配置翻译服务商、接口模型、密钥与阅读翻译偏好'), 'translate'),
    ('shortcuts', mark_text('快捷键'), mark_text('查看常用快捷键与自定义状态，进入完整按键管理'), 'keyboard'),
    ('system', mark_text('更新与系统集成'), mark_text('版本更新策略、默认 PDF 打开方式与右键快捷工具'), 'refresh-cw'),
)
SECTION_KEYS = tuple(item[0] for item in SETTINGS_SECTIONS)

SETTINGS_CENTER_QSS = CARD_QSS + """
QLineEdit QToolButton { min-width: 16px; min-height: 16px; padding: 0; border: none; }
QDialog#settingsCenter {
    background: #F3F6F5;
}
QFrame#settingsSidebar {
    background: #EEF3F0;
    border-right: 1px solid #D7E8E4;
}
QLabel#settingsSidebarTitle {
    color: #134E4A;
    font-size: 16px;
    font-weight: 700;
    padding: 4px 8px 6px 8px;
    background: transparent;
}
QListWidget#settingsNav {
    background: transparent;
    border: none;
    outline: 0;
    font-size: 13.5px;
    color: #134E4A;
}
QListWidget#settingsNav::item {
    height: 40px;
    padding: 0 12px;
    margin: 2px 0;
    border-radius: 9px;
    color: #4D6B67;
    border: 1px solid transparent;
}
QListWidget#settingsNav::item:hover {
    background: #F0FDFA;
    color: #134E4A;
}
QListWidget#settingsNav::item:selected {
    background: #CCFBF1;
    color: #134E4A;
    font-weight: 600;
    border: 1px solid #99B2AC;
}
QLabel#settingsPageTitle {
    color: #134E4A;
    font-size: 17px;
    font-weight: 700;
    background: transparent;
}
QLabel#settingsPageSubtitle {
    color: #4D6B67;
    font-size: 12.5px;
    background: transparent;
}
QFrame#settingsDivider {
    background: #D7E8E4;
    max-height: 1px;
    min-height: 1px;
}
QLabel#settingsCardTitle {
    color: #134E4A;
    font-size: 14px;
    font-weight: 600;
    background: transparent;
}
QLabel#settingsOptionDesc {
    color: #4D6B67;
    font-size: 12px;
    padding-left: 24px;
    background: transparent;
}
QFrame#settingsFooter {
    background: #F3F6F5;
    border-top: 1px solid #D7E8E4;
}
QLabel#settingsStatus {
    color: #4D6B67;
    font-size: 12.5px;
    background: transparent;
}
QPushButton[themeChip="true"] {
    min-height: 32px;
    padding: 4px 8px;
    border-radius: 8px;
    background: #FFFFFF;
    border: 1px solid #D7E8E4;
    color: #134E4A;
}
QPushButton[themeChip="true"]:hover {
    background: #F0FDFA;
    border-color: #99B2AC;
}
QPushButton[themeChip="true"]:checked {
    background: #CCFBF1;
    border: 1.5px solid #0F766E;
    color: #134E4A;
    font-weight: 600;
}
QFrame#segmentedTrack[fontScalePicker="true"] QPushButton {
    min-height: 28px;
    padding: 2px 8px 3px 8px;
    border: 1px solid transparent;
}
QFrame#segmentedTrack[fontScalePicker="true"] QPushButton:hover {
    background: transparent;
    color: #134E4A;
}
QFrame#segmentedTrack[fontScalePicker="true"] QPushButton:pressed { background: #E6F1EB; }
QFrame#segmentedTrack[fontScalePicker="true"] QPushButton:checked {
    background: #FFFFFF;
    border-color: #D5E2DE;
    border-bottom: 2px solid #0F766E;
    padding-bottom: 2px;
    font-weight: 400;
}
QFrame#segmentedTrack[fontScalePicker="true"] QPushButton:focus { border-color: #4D6B67; }
QFrame#segmentedTrack[fontScalePicker="true"] QPushButton:checked:focus {
    border-bottom-color: #0F766E;
}
QLabel#fontScalePreviewCaption {
    color: #4D6B67;
    font-size: 12px;
    background: transparent;
}
QLabel#fontScalePreview {
    color: #134E4A;
    background: transparent;
    min-height: 24px;
}
QLabel#shortcutBadge {
    background: #EEF3F0;
    color: #134E4A;
    border: 1px solid #D7E8E4;
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 12px;
    font-weight: 600;
}
QDialog#settingsCenter QComboBox {
    min-height: 26px;
    padding: 5px 10px;
}
"""


def _card(parent=None, title: str = '') -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame(parent)
    frame.setObjectName('card')
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(10)
    if title:
        heading = QLabel(title, frame)
        heading.setObjectName('settingsCardTitle')
        layout.addWidget(heading)
    return frame, layout


def _scrollable_page(content: QWidget) -> QScrollArea:
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setWidget(content)
    return scroll


class SettingsCenterDialog(QDialog):
    """Single tabbed settings center hosting all application preferences."""

    def __init__(self, host, *, initial_tab: str = 'general', parent=None):
        super().__init__(parent or host)
        self.host = host
        self.settings = getattr(host, '_window_settings', None) or preferences(QSettings)
        self._sections = SETTINGS_SECTIONS
        if self.host.updates.managed_by_store:
            system_section = ('system', mark_text('系统集成'),
                              mark_text('应用更新由 Microsoft Store 提供。'), 'document-open')
            self._sections = tuple(system_section if section[0] == 'system' else section
                                   for section in SETTINGS_SECTIONS)
        self._saved: dict[str, str | bool | int] = {}
        self._pending: dict[str, str | bool | int] = {}
        self._page_widgets: dict[str, QWidget] = {}
        self._page_builders = {
            'general': self._build_general_page,
            'saving': self._build_saving_page,
            'storage': self._build_storage_page,
            'translation': self._build_translation_page,
            'shortcuts': self._build_shortcuts_page,
            'system': self._build_system_page,
        }
        self._storage_panel = None
        self._translation_panel = None
        self._context_panel = None
        self.selection_bar_switch = None
        self._theme_buttons: dict[str, QPushButton] = {}
        self._shortcut_summary_label = None
        self._shortcut_notice_label = None
        self._shortcut_preview_grid = None
        self._update_source = None
        self._auto_updates = None
        self._update_reminders = None

        self.setObjectName('settingsCenter')
        self.setWindowTitle(tr('应用设置'))
        self.setWindowIcon(brand_icon())
        available = self.screen().availableGeometry()
        width = min(920, max(760, available.width() - 64), available.width() - 32)
        height = min(680, max(520, available.height() - 80), available.height() - 48)
        self.setMinimumSize(min(740, width), min(480, height))
        self.resize(width, height)
        set_theme_style(self, SETTINGS_CENTER_QSS)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        # Left sidebar
        sidebar = QFrame(self)
        sidebar.setObjectName('settingsSidebar')
        sidebar.setFixedWidth(192)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(12, 16, 12, 14)
        side_layout.setSpacing(8)
        title = QLabel(tr('应用设置'), sidebar)
        title.setObjectName('settingsSidebarTitle')
        side_layout.addWidget(title)
        self.search = QLineEdit(sidebar)
        self.search.setPlaceholderText(tr('搜索设置'))
        self.search.setAccessibleName(tr('搜索设置'))
        self.search.setClearButtonEnabled(True)
        side_layout.addWidget(self.search)

        self.nav = QListWidget(sidebar)
        self.nav.setObjectName('settingsNav')
        self.nav.setAccessibleName(tr('设置分类'))
        self.nav.setIconSize(QSize(16, 16))
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for key, label, _subtitle, icon_name in self._sections:
            item = QListWidgetItem(toolbar_icon(icon_name, '#134E4A', 16), tr(label))
            item.setData(Qt.ItemDataRole.UserRole, key)
            self.nav.addItem(item)
        side_layout.addWidget(self.nav, 1)
        self.search.textChanged.connect(self.filter_sections)
        for key in ('Return', 'Enter'):
            QShortcut(key, self.search, self.focus_match, context=Qt.ShortcutContext.WidgetShortcut)
        body.addWidget(sidebar)

        # Right content area
        self.details = right = QWidget(self)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(22, 18, 22, 12)
        right_layout.setSpacing(10)

        self.page_title = QLabel(right)
        self.page_title.setObjectName('settingsPageTitle')
        self.page_subtitle = QLabel(right)
        self.page_subtitle.setObjectName('settingsPageSubtitle')
        self.page_subtitle.setWordWrap(True)
        right_layout.addWidget(self.page_title)
        right_layout.addWidget(self.page_subtitle)

        divider = QFrame(right)
        divider.setObjectName('settingsDivider')
        right_layout.addWidget(divider)

        self.stack = QStackedWidget(right)
        self.stack.setObjectName('settingsPages')
        self._placeholders: dict[str, QWidget] = {}
        for key in SECTION_KEYS:
            placeholder = QWidget(self.stack)
            self._placeholders[key] = placeholder
            self.stack.addWidget(placeholder)
        right_layout.addWidget(self.stack, 1)
        body.addWidget(right, 1)
        self.no_match = QWidget(self)
        empty = QVBoxLayout(self.no_match)
        empty.setContentsMargins(right_layout.contentsMargins())
        empty.setSpacing(right_layout.spacing())
        for text, name in ((tr('未找到匹配'), 'settingsPageTitle'),
                           (tr('换个关键词，或清空搜索框查看全部设置。'), 'settingsPageSubtitle')):
            label = QLabel(text)
            label.setObjectName(name)
            label.setWordWrap(True)
            empty.addWidget(label)
        empty.addStretch()
        self.no_match.hide()
        body.addWidget(self.no_match, 1)
        root.addLayout(body, 1)

        # Footer
        footer = QFrame(self)
        footer.setObjectName('settingsFooter')
        foot_layout = QHBoxLayout(footer)
        foot_layout.setContentsMargins(20, 10, 20, 10)
        foot_layout.setSpacing(12)
        self.status_label = QLabel(footer)
        self.status_label.setObjectName('settingsStatus')
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        foot_layout.addWidget(self.status_label, 1)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, footer)
        self.apply_button = box.addButton(tr('保存并应用'), QDialogButtonBox.ButtonRole.ApplyRole)
        self.apply_button.setObjectName('primary')
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self._apply_changes)
        box.button(QDialogButtonBox.StandardButton.Close).setText(tr('关闭'))
        box.rejected.connect(self.reject)
        foot_layout.addWidget(box)
        root.addWidget(footer)

        self.nav.currentRowChanged.connect(self._on_nav_changed)
        theme_manager().changed.connect(self._on_theme_changed)
        self.finished.connect(self._on_finished)

        self.select_tab(initial_tab)

    @property
    def current_tab(self) -> str:
        row = self.nav.currentRow()
        if 0 <= row < len(SECTION_KEYS):
            return SECTION_KEYS[row]
        return 'general'

    def focus_match(self):
        if self.nav.isEnabled():
            self.nav.setFocus()

    def filter_sections(self, text):
        aliases = (tr('默认打开 窗口 继续阅读 界面大小') + ' ' + tr('快速启动') + ' ' + tr('系统托盘') + ' ' + tr('划词 浮条 快捷浮条 提示框 选择文字 选字 复制 阅读交互'),
                   ' '.join((tr('保存方式 保存位置 另存 备份'), tr('提取文件名 文件名 时间戳 抽取 extract filename timestamp'),
                             tr('固定文字'), tr('自定义组合'), tr('插入字段'))),
                   tr('保存位置 输出目录 缓存 OCR'), tr('API Key 翻译 模型') + ' ' + tr('划词 浮条 快捷浮条 阅读偏好'), tr('快捷键 按键'),
                   tr('默认打开 默认程序 右键菜单 更新 下载'))
        query = text.casefold().split()
        matches = []
        for row, (_, label, detail, _) in enumerate(self._sections):
            haystack = ' '.join((tr(label), tr(detail), aliases[row])).casefold()
            match = all(term in haystack for term in query)
            self.nav.item(row).setHidden(not match)
            if match:
                matches.append(row)
        self.no_match.setVisible(not matches)
        self.details.setVisible(bool(matches))
        self.nav.setEnabled(bool(matches))
        if matches and self.nav.currentRow() not in matches:
            self.nav.setCurrentRow(matches[0])

    def select_tab(self, tab: str) -> None:
        self.search.clear()
        key = tab if tab in SECTION_KEYS else 'general'
        row = SECTION_KEYS.index(key)
        if self.nav.currentRow() == row:
            self._on_nav_changed(row)
        else:
            self.nav.setCurrentRow(row)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)

    def _stage_preference(self, key: str, value: str | bool | int) -> None:
        if value == self._saved[key]:
            self._pending.pop(key, None)
        else:
            self._pending[key] = value
        self._draft_changed()

    def _has_changes(self) -> bool:
        return bool(self._pending) or (self._translation_panel is not None and self._translation_panel.has_changes())

    def _draft_changed(self) -> None:
        pending = self._has_changes()
        self.apply_button.setEnabled(pending)
        self._set_status(tr('有未保存的设置。') if pending else '')
        if self._update_source is not None:
            self._refresh_update_controls()

    def _apply_changes(self) -> bool:
        changes = self._pending.copy()
        update_keys = changes.keys() & {UPDATE_SOURCE_KEY, AUTOMATIC_UPDATES_KEY, UPDATE_REMINDERS_KEY}
        if UPDATE_SOURCE_KEY in changes and (self.host.updates.busy or self.host.updates.downloading):
            self.select_tab('system')
            self._set_status(tr('请等检查或下载结束后再保存更新来源。'))
            return False

        translation_message = ''
        panel = self._translation_panel
        if panel is not None and panel.has_changes():
            prepared = panel.prepare_save()
            if prepared is None:
                self.select_tab('translation')
                self._set_status(panel.feedback.text())
                return False
            draft, preferences_only, reading_preferences = prepared
            controller = self.host._ensure_translation()
            ok, translation_message = controller.apply_settings(
                draft, preferences_only=preferences_only, reading_preferences=reading_preferences,
            )
            if ok:
                panel.reset_initial(controller.config, selection_bar_hidden=controller.selection_bar_hidden_for_session)
                saved_bar = controller.config.show_selection_bar and not controller.selection_bar_hidden_for_session
                if SELECTION_BAR_KEY in self._saved:
                    self._saved[SELECTION_BAR_KEY] = saved_bar
                self._pending.pop(SELECTION_BAR_KEY, None)
                changes.pop(SELECTION_BAR_KEY, None)
                self._sync_selection_bar_switch(saved_bar)
            panel._set_feedback(translation_message, 'ok' if ok else 'error')
            if not ok:
                self.select_tab('translation')
                self._set_status(translation_message)
                return False

        if changes:
            # Serialize disabling history with any in-flight history edit in another window.
            lock = settings_lock(self.settings, 'reading-history') if HISTORY_ENABLED_KEY in changes else nullcontext()
            try:
                with lock:
                    self.settings.sync()
                    saved = save_preferences(self.settings, changes)
            except OSError:
                saved = False
            if not saved:
                message = (tr('翻译设置已保存。其他设置写入失败，请检查写入权限后重试。') if translation_message
                           else tr('无法保存设置，请检查当前用户的写入权限。'))
                self._set_status(message)
                return False
            self._saved.update(changes)
            self._pending.clear()
            if THEME_SETTING in changes or FONT_SCALE_SETTING in changes:
                theme_manager().apply(
                    changes.get(THEME_SETTING, current_theme().key),
                    font_scale=changes.get(FONT_SCALE_SETTING),
                )
            if WINDOW_OPEN_MODE_KEY in changes and hasattr(self.host, 'sync_window_open_mode'):
                self.host.sync_window_open_mode()
            if HISTORY_ENABLED_KEY in changes:
                self.host.reading_history.refresh()
            if RESUME_LAST_KEY in changes:
                recent = getattr(self.host, 'recent_files', None)
                if recent is not None:
                    with QSignalBlocker(recent.resume):
                        recent.resume.setChecked(changes[RESUME_LAST_KEY])
            if SELECTION_BAR_KEY in changes:
                self.host._apply_selection_bar_preference(bool(changes[SELECTION_BAR_KEY]))
                if self._translation_panel is not None:
                    controller = self.host._ensure_translation()
                    self._translation_panel.reset_initial(
                        controller.config, selection_bar_hidden=controller.selection_bar_hidden_for_session,
                    )
                self._sync_selection_bar_switch(bool(changes[SELECTION_BAR_KEY]))
            if MODE_KEY in changes and hasattr(self.host, '_sync_controls'):
                self.host._sync_controls()
            if SKIP_CONFIRMATION_KEY in changes:
                self._sync_overwrite_reminder()
            if changes.keys() & {EXTRACT_NAME_KEY, EXTRACT_TEXT_KEY, EXTRACT_PATTERN_KEY} and getattr(self.host, '_tools_ready', False):
                self.host._sync_extract_name()
            if update_keys:
                self.host.updates.apply_preferences(update_keys)
        self.apply_button.setEnabled(False)
        if LANGUAGE_KEY in changes:
            self._set_status(tr('设置已保存。界面语言将在下次启动时生效。'))
        elif changes or self.current_tab != 'translation':
            self._set_status(tr('设置已保存并应用。'))
        else:
            self._set_status(translation_message)
        return True

    def _on_nav_changed(self, row: int) -> None:
        if not 0 <= row < len(self._sections):
            return
        key, label, subtitle, _icon = self._sections[row]
        self.page_title.setText(tr(label))
        self.page_subtitle.setText(tr(subtitle))
        if key not in self._page_widgets:
            widget = self._page_builders[key]()
            self._page_widgets[key] = widget
            placeholder = self._placeholders[key]
            index = self.stack.indexOf(placeholder)
            self.stack.removeWidget(placeholder)
            placeholder.deleteLater()
            self.stack.insertWidget(index, widget)
        self.stack.setCurrentWidget(self._page_widgets[key])
        if key == 'storage' and self._storage_panel is not None:
            bind_window(self, panel=self._storage_panel, command_owner='StorageDialog')
        elif key == 'shortcuts':
            self._refresh_shortcut_summary()
        elif key == 'system':
            self._refresh_update_controls()
            if self._context_panel is not None:
                self._context_panel.refresh()
                bind_window(self, panel=self._context_panel, command_owner='ContextMenuDialog')

    def _on_theme_changed(self, *_args) -> None:
        for idx, (_key, _label, _subtitle, icon_name) in enumerate(self._sections):
            item = self.nav.item(idx)
            if item is not None:
                item.setIcon(toolbar_icon(icon_name, '#134E4A', 16))
        active = self._pending.get(THEME_SETTING, current_theme().key)
        for key, btn in self._theme_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == active)
            btn.blockSignals(False)

    def _on_finished(self, *_args) -> None:
        if self._translation_panel is not None:
            self._translation_panel.cancel_connection_test()
        try:
            theme_manager().changed.disconnect(self._on_theme_changed)
        except (TypeError, RuntimeError):
            pass
        if self._update_source is not None and hasattr(self.host, 'updates'):
            try:
                self.host.updates.changed.disconnect(self._refresh_update_controls)
            except (TypeError, RuntimeError):
                pass

    def done(self, result: int) -> None:
        if self._context_panel is not None and self._context_panel.busy:
            return
        if self._has_changes():
            decision = QMessageBox.question(
                self, self.windowTitle(), tr('关闭前要保存并应用修改吗？'),
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if decision == QMessageBox.StandardButton.Save:
                if not self._apply_changes():
                    return
            elif decision != QMessageBox.StandardButton.Discard:
                return
        super().done(result)

    # --- Section 1: General ---

    def _add_font_scale_options(self, card: QFrame, layout: QVBoxLayout) -> None:
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

        track = QFrame(card)
        track.setObjectName('segmentedTrack')
        track.setProperty('fontScalePicker', True)
        row = QHBoxLayout(track)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(3)
        self.font_scale_group = QButtonGroup(track)
        saved = saved_font_scale(self.settings)
        self._saved[FONT_SCALE_SETTING] = saved
        names = (tr('最小'), tr('小'), tr('标准'), tr('大'), tr('最大'))
        for percent, name in zip(FONT_SCALES, names, strict=True):
            button = QPushButton(name, track)
            button.setCheckable(True)
            button.setAutoDefault(False)
            button.setAccessibleName(tr('界面字号：{p0}', p0=name))
            button.setStyleSheet(f'font-size: {scaled_font_pixels(13, percent)}px;')
            self.font_scale_group.addButton(button, percent)
            row.addWidget(button, 1)
        self.font_scale_group.button(saved).setChecked(True)
        title = QLabel(tr('界面字号'), card)
        title.setObjectName('settingsCardTitle')
        form.addRow(title, track)

        caption = QLabel(tr('字号预览'), card)
        caption.setObjectName('fontScalePreviewCaption')
        self.font_scale_preview = QLabel(tr('打开文件'), card)
        self.font_scale_preview.setObjectName('fontScalePreview')
        form.addRow(caption, self.font_scale_preview)
        layout.addLayout(form)
        self._update_font_scale_preview(saved)
        self.font_scale_group.idToggled.connect(self._on_font_scale_changed)

    def _update_font_scale_preview(self, percent: int) -> None:
        self.font_scale_preview.setStyleSheet(f'font-size: {scaled_font_pixels(13, percent)}px;')

    def _on_font_scale_changed(self, percent: int, checked: bool) -> None:
        if checked:
            self._update_font_scale_preview(percent)
            self._stage_preference(FONT_SCALE_SETTING, percent)

    def _build_general_page(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 4, 6, 8)
        layout.setSpacing(12)

        display_card, display_layout = _card(content)
        self._add_font_scale_options(display_card, display_layout)
        layout.addWidget(display_card)

        # Window opening mode
        win_card, win_layout = _card(content, tr('窗口与打开方式'))
        self.window_mode_group = QButtonGroup(win_card)
        self.open_in_tab_radio = QRadioButton(tr('在当前窗口新建标签页（默认）'), win_card)
        self.open_in_tab_radio.setAccessibleName(tr('在当前窗口新建标签页'))
        tab_desc = QLabel(tr('双击打开多个 PDF 时合并在同一窗口的不同标签页中，方便拖页和合并。'), win_card)
        tab_desc.setObjectName('settingsOptionDesc')
        tab_desc.setWordWrap(True)

        self.open_in_window_radio = QRadioButton(tr('每次在新窗口中打开'), win_card)
        self.open_in_window_radio.setAccessibleName(tr('每次在新窗口中打开'))
        win_desc = QLabel(tr('双击打开 PDF 时各自独立成窗，方便左右分屏或双屏核对不同文档。'), win_card)
        win_desc.setObjectName('settingsOptionDesc')
        win_desc.setWordWrap(True)

        self.window_mode_group.addButton(self.open_in_tab_radio, 0)
        self.window_mode_group.addButton(self.open_in_window_radio, 1)
        current_mode = window_open_mode(self.settings)
        self._saved[WINDOW_OPEN_MODE_KEY] = current_mode
        self.open_in_window_radio.setChecked(current_mode == 'window')
        self.open_in_tab_radio.setChecked(current_mode != 'window')
        self.open_in_tab_radio.toggled.connect(lambda checked: checked and self._stage_preference(WINDOW_OPEN_MODE_KEY, 'tab'))
        self.open_in_window_radio.toggled.connect(lambda checked: checked and self._stage_preference(WINDOW_OPEN_MODE_KEY, 'window'))

        win_layout.addWidget(self.open_in_tab_radio)
        win_layout.addWidget(tab_desc)
        win_layout.addWidget(self.open_in_window_radio)
        win_layout.addWidget(win_desc)
        hint(win_layout, tr('无论默认方式如何，随时可用“文件 → 新建窗口”或右键标签页打开独立窗口。'))

        self.quick_start_switch = SettingSwitch(
            tr('快速启动'),
            tr('关闭窗口后释放文档，在系统托盘待命以加快下次打开。待命会占用内存，可从托盘完全退出。'),
            win_card,
        )
        self.quick_start_switch.setChecked(quick_start_enabled(self.settings))
        self._saved[QUICK_START_KEY] = self.quick_start_switch.isChecked()
        self.quick_start_switch.toggled.connect(lambda enabled: self._stage_preference(QUICK_START_KEY, enabled))
        win_layout.addWidget(self.quick_start_switch)
        self.history_switch = SettingSwitch(
            tr('显示并记录最近阅读'),
            tr('关闭后隐藏已有记录，暂停记录阅读位置和启动续读。重新开启可恢复原记录。'),
            win_card,
        )
        self.history_switch.setChecked(self.settings.value(HISTORY_ENABLED_KEY, True, type=bool))
        self._saved[HISTORY_ENABLED_KEY] = self.history_switch.isChecked()
        self.history_switch.toggled.connect(lambda enabled: self._stage_preference(HISTORY_ENABLED_KEY, enabled))
        win_layout.addWidget(self.history_switch)
        self.resume_last_switch = SettingSwitch(
            tr('启动时继续上次阅读'),
            tr('直接打开程序且未指定文件时，自动打开上次最后阅读的文档。'),
            win_card,
        )
        self.resume_last_switch.setChecked(self.settings.value(RESUME_LAST_KEY, False, type=bool))
        self.resume_last_switch.setEnabled(self.history_switch.isChecked())
        self.history_switch.toggled.connect(self.resume_last_switch.setEnabled)
        self._saved[RESUME_LAST_KEY] = self.resume_last_switch.isChecked()
        self.resume_last_switch.toggled.connect(lambda enabled: self._stage_preference(RESUME_LAST_KEY, enabled))
        win_layout.addWidget(self.resume_last_switch)
        layout.addWidget(win_card)

        # Reading interaction
        reading_card, reading_layout = _card(content, tr('阅读交互'))
        saved_selection_bar = self.host.selection_bar_enabled()
        self._saved[SELECTION_BAR_KEY] = saved_selection_bar
        self.selection_bar_switch = SettingSwitch(
            tr('划词时显示快捷浮条'),
            self._selection_bar_detail_text(),
            reading_card,
        )
        initial_bar = (self._translation_panel.show_selection_bar_check.isChecked()
                       if self._translation_panel is not None else saved_selection_bar)
        self.selection_bar_switch.setChecked(initial_bar)
        self.selection_bar_switch.toggled.connect(self._on_general_selection_bar_toggled)
        reading_layout.addWidget(self.selection_bar_switch)
        layout.addWidget(reading_card)

        # Language
        lang_card, lang_layout = _card(content, tr('界面语言 / Language'))
        self.language_combo = QComboBox(lang_card)
        self.language_combo.setAccessibleName(tr('界面语言'))
        for code, name in LANGUAGES.items():
            self.language_combo.addItem(tr(name) if code == 'auto' else name, code)
        saved_lang = self.settings.value(LANGUAGE_KEY, 'auto')
        self.language_combo.setCurrentIndex(max(0, self.language_combo.findData(saved_lang)))
        self._saved[LANGUAGE_KEY] = self.language_combo.currentData()
        self.language_combo.currentIndexChanged.connect(
            lambda _index: self._stage_preference(LANGUAGE_KEY, self.language_combo.currentData()),
        )
        lang_form = QFormLayout()
        lang_form.setContentsMargins(0, 0, 0, 0)
        lang_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        lang_form.addRow(tr('界面语言'), self.language_combo)
        lang_layout.addLayout(lang_form)
        hint(lang_layout, tr('下次启动时生效。跟随系统会自动选择支持的语言，其他语言使用英语。'))
        hint(lang_layout, tr('部分高级工具和错误提示可能显示英语或简体中文。'))
        layout.addWidget(lang_card)

        # Theme
        theme_card, theme_layout = _card(content, tr('界面主题'))
        chips = QGridLayout()
        chips.setSpacing(8)
        chips.setColumnStretch(3, 1)
        theme_group = QButtonGroup(theme_card)
        active_key = current_theme().key
        self._saved[THEME_SETTING] = active_key
        for index, theme in enumerate(THEMES):
            btn = QPushButton(tr(theme.name), theme_card)
            btn.setProperty('themeChip', True)
            btn.setCheckable(True)
            btn.setAutoDefault(False)
            btn.setIcon(theme_swatch(theme))
            btn.setToolTip(tr(theme.description))
            btn.setAccessibleName(tr('界面主题：{p0}', p0=tr(theme.name)))
            theme_group.addButton(btn)
            btn.setChecked(theme.key == active_key)
            btn.toggled.connect(lambda checked, k=theme.key: checked and self._stage_preference(THEME_SETTING, k))
            self._theme_buttons[theme.key] = btn
            row, column = divmod(index, 3)
            chips.addWidget(btn, row, column)
        theme_layout.addLayout(chips)
        layout.addWidget(theme_card)

        layout.addStretch(1)
        return _scrollable_page(content)

    # --- Section 2: Saving ---

    def _build_saving_page(self) -> QWidget:
        from app.extractnameui import ExtractNameEditor
        from app.pagetoolsui import ElidedComboBox
        from app.ui import ElidedTitleLabel

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 4, 6, 8)
        layout.setSpacing(12)

        mode_card, mode_layout = _card(content, tr('默认保存方式'))
        self.save_mode_combo = ElidedComboBox()
        self.save_mode_combo.setAccessibleName(tr('默认保存方式'))
        self.save_mode_combo.addItem(tr('另存为新文件（默认）'), 'copy')
        self.save_mode_combo.addItem(tr('覆盖源文件'), 'overwrite')
        self.save_mode_combo.setCurrentIndex(max(0, self.save_mode_combo.findData(default_save_mode(self.settings))))
        self._saved[MODE_KEY] = self.save_mode_combo.currentData()
        self.save_mode_combo.currentIndexChanged.connect(
            lambda _index: self._stage_preference(MODE_KEY, self.save_mode_combo.currentData()),
        )
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.addRow(tr('默认保存方式'), self.save_mode_combo)
        mode_layout.addLayout(form)
        hint(mode_layout, tr('用于每份文档第一次保存。另存成功后，后续保存沿用该副本的位置。'))
        hint(mode_layout, tr('把其他文件插入当前文档时，覆盖保存到当前文档。“合并已打开文件”默认另存，也可选择覆盖目标；其他源文件保留。'))
        layout.addWidget(mode_card)

        remind_card, remind_layout = _card(content, tr('首次覆盖提醒'))
        row = QFormLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        row.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        row.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.overwrite_reminder_label = QLabel(remind_card)
        self.restore_overwrite_btn = QPushButton(tr('重新开启覆盖提醒'), remind_card)
        self.restore_overwrite_btn.setAutoDefault(False)
        self.restore_overwrite_btn.clicked.connect(self._restore_overwrite_confirmation)
        row.addRow(self.overwrite_reminder_label, self.restore_overwrite_btn)
        row.setAlignment(self.restore_overwrite_btn, Qt.AlignmentFlag.AlignRight)
        remind_layout.addLayout(row)
        hint(remind_layout, tr('同一文档保存成功后，本次打开期间不再重复确认。勾选后，其他文档及重启后的首次覆盖也不再提示。'))
        layout.addWidget(remind_card)

        self._saved[SKIP_CONFIRMATION_KEY] = skips_overwrite_confirmation(self.settings)
        self._sync_overwrite_reminder()

        name_card, name_layout = _card(content, tr('提取文件名'))
        self.extract_name_combo = ElidedComboBox()
        self.extract_name_combo.setAccessibleName(tr('提取后的默认文件名'))
        for preset, label in extract_preset_labels():
            self.extract_name_combo.addItem(label, preset)
        self.extract_name_combo.setCurrentIndex(
            max(0, self.extract_name_combo.findData(extract_name_preset(self.settings))))
        self._saved[EXTRACT_NAME_KEY] = self.extract_name_combo.currentData()
        self.extract_name_combo.currentIndexChanged.connect(self._extract_name_changed)
        name_form = QFormLayout()
        name_form.setContentsMargins(0, 0, 0, 0)
        name_form.addRow(tr('命名格式'), self.extract_name_combo)
        for key in (EXTRACT_TEXT_KEY, EXTRACT_PATTERN_KEY):
            self._saved[key] = extract_text(self.settings, key)
        self.extract_name_editor = editor = ExtractNameEditor(name_card)
        name_form.addRow(editor.label, editor)
        editor.load(self.extract_name_combo.currentData(), self.settings)
        editor.changed.connect(self._extract_text_changed)
        name_layout.addLayout(name_form)
        self.extract_name_preview = ElidedTitleLabel(parent=name_card)
        self.extract_name_preview.setTextFormat(Qt.TextFormat.PlainText)
        self.extract_name_preview.setObjectName('hint')
        name_layout.addWidget(self.extract_name_preview)
        self._update_extract_name_preview()
        layout.addWidget(name_card)

        layout.addStretch(1)
        return _scrollable_page(content)

    def _extract_name_changed(self, _index: int) -> None:
        self._stage_preference(EXTRACT_NAME_KEY, self.extract_name_combo.currentData())
        self.extract_name_editor.load(self.extract_name_combo.currentData(), self.settings, self._pending)
        self._update_extract_name_preview()
        if self.isVisible() and self.current_tab == 'saving':
            self._page_widgets['saving'].ensureWidgetVisible(self.extract_name_preview)

    def _extract_text_changed(self):
        editor = self.extract_name_editor
        self._stage_preference(editor.key, editor.value())
        self._update_extract_name_preview()

    def _update_extract_name_preview(self) -> None:
        name = extract_filename(self.extract_name_combo.currentData(), tr('合同') + '.pdf', [0, 1, 2, 4],
                                text=self._pending.get(EXTRACT_TEXT_KEY, self._saved[EXTRACT_TEXT_KEY]),
                                pattern=self._pending.get(EXTRACT_PATTERN_KEY, self._saved[EXTRACT_PATTERN_KEY]))
        self.extract_name_preview.setFullText(tr('示例：{p0}', p0=name))
        self.extract_name_preview.setAccessibleName(self.extract_name_preview.fullText())

    def _sync_overwrite_reminder(self) -> None:
        skipped = skips_overwrite_confirmation(self.settings)
        self.restore_overwrite_btn.setEnabled(skipped)
        self.overwrite_reminder_label.setWordWrap(False)
        self.overwrite_reminder_label.setMinimumWidth(0)
        self.overwrite_reminder_label.setText(
            tr('首次覆盖提醒已关闭') if skipped else tr('首次覆盖前会提醒')
        )

    def _restore_overwrite_confirmation(self) -> None:
        self._stage_preference(SKIP_CONFIRMATION_KEY, False)
        self.restore_overwrite_btn.setEnabled(False)
        # 待保存的说明更长，保留原状态的宽度，允许说明换行。
        self.overwrite_reminder_label.setMinimumWidth(self.overwrite_reminder_label.sizeHint().width())
        self.overwrite_reminder_label.setWordWrap(True)
        self.overwrite_reminder_label.setText(tr('首次覆盖前会提醒（保存设置后生效）'))

    # --- Section 3: Storage ---

    def _build_storage_page(self) -> QWidget:
        from app.storageui import StorageSettingsWidget

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 4, 6, 8)
        layout.setSpacing(12)
        try:
            self._storage_panel = StorageSettingsWidget(content, embedded=True)
            layout.addWidget(self._storage_panel)
        except OSError as exc:
            error_card, err_layout = _card(content, tr('存储管理'))
            hint(err_layout, str(exc))
            layout.addWidget(error_card)
        layout.addStretch(1)
        return _scrollable_page(content)

    def _selection_bar_detail_text(self) -> str:
        if self.host.selection_bar_hidden_for_session():
            return tr('本次运行已临时隐藏，重新开启并保存可恢复。')
        return tr('默认关闭，选中文字后可用 Ctrl+C 复制或右键操作；开启后会在选区旁显示快捷浮条。')

    def _sync_selection_bar_switch(self, checked: bool) -> None:
        if self.selection_bar_switch is None:
            return
        with QSignalBlocker(self.selection_bar_switch):
            self.selection_bar_switch.setChecked(bool(checked))
        self.selection_bar_switch.setDetail(self._selection_bar_detail_text())

    def _on_general_selection_bar_toggled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self._stage_preference(SELECTION_BAR_KEY, enabled)
        if self._translation_panel is not None:
            with QSignalBlocker(self._translation_panel.show_selection_bar_check):
                self._translation_panel.show_selection_bar_check.setChecked(enabled)
            self._draft_changed()

    def _on_translation_selection_bar_toggled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self.selection_bar_switch is not None:
            with QSignalBlocker(self.selection_bar_switch):
                self.selection_bar_switch.setChecked(enabled)
            self._stage_preference(SELECTION_BAR_KEY, enabled)

    # --- Section 4: Translation ---

    def _build_translation_page(self) -> QWidget:
        from app.translation.ui import TranslationSettingsWidget

        controller = self.host._ensure_translation()
        controller.refresh_service_settings()
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(8)
        self._translation_panel = TranslationSettingsWidget(
            controller.config, controller.client, container, initial_tab=0, show_save=False,
            selection_bar_hidden=controller.selection_bar_hidden_for_session,
        )
        if SELECTION_BAR_KEY in self._pending:
            with QSignalBlocker(self._translation_panel.show_selection_bar_check):
                self._translation_panel.show_selection_bar_check.setChecked(bool(self._pending[SELECTION_BAR_KEY]))
        self._translation_panel.show_selection_bar_check.toggled.connect(self._on_translation_selection_bar_toggled)
        self._translation_panel.draft_changed.connect(self._draft_changed)
        layout.addWidget(self._translation_panel, 1)
        return container

    # --- Section 5: Shortcuts (Summary + Launch Full Manager) ---

    def _build_shortcuts_page(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 4, 6, 8)
        layout.setSpacing(12)

        summary_card, sum_layout = _card(content, tr('快捷键概览'))
        self._shortcut_summary_label = QLabel(summary_card)
        self._shortcut_summary_label.setWordWrap(True)
        sum_layout.addWidget(self._shortcut_summary_label)

        self._shortcut_notice_label = QLabel(summary_card)
        self._shortcut_notice_label.setObjectName('hint')
        self._shortcut_notice_label.setWordWrap(True)
        self._shortcut_notice_label.hide()
        sum_layout.addWidget(self._shortcut_notice_label)

        action_row = QHBoxLayout()
        self.open_shortcuts_btn = QPushButton(tr('打开快捷键管理…'), summary_card)
        self.open_shortcuts_btn.setObjectName('primary')
        self.open_shortcuts_btn.setAutoDefault(False)
        self.open_shortcuts_btn.clicked.connect(self._open_shortcut_manager)
        action_row.addWidget(self.open_shortcuts_btn)
        action_row.addStretch(1)
        sum_layout.addLayout(action_row)
        hint(sum_layout, tr('在独立大窗口中可按名称或按键搜索、检测冲突，以及导入或导出快捷键方案。'))
        layout.addWidget(summary_card)

        preview_card, prev_layout = _card(content, tr('常用快捷键'))
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        self._shortcut_badges: dict[str, QLabel] = {}
        featured = (
            ('file.open', tr('打开 PDF / OFD / 图片')),
            ('file.new_window', tr('新建窗口')),
            ('file.save', tr('保存')),
            ('file.print', tr('打印')),
            ('search.open', tr('全文搜索')),
            ('app.settings', tr('应用设置')),
        )
        for row_idx, (cmd_id, label) in enumerate(featured):
            name = QLabel(label, preview_card)
            badge = QLabel('', preview_card)
            badge.setObjectName('shortcutBadge')
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self._shortcut_badges[cmd_id] = badge
            grid.addWidget(name, row_idx, 0)
            grid.addWidget(badge, row_idx, 1, Qt.AlignmentFlag.AlignRight)
        prev_layout.addLayout(grid)
        layout.addWidget(preview_card)

        layout.addStretch(1)
        return _scrollable_page(content)

    def _refresh_shortcut_summary(self) -> None:
        if self._shortcut_summary_label is None:
            return
        manager = self.host.shortcut_manager
        values = manager.values()
        from app.shortcuts import default_values
        defaults = default_values()
        modified = sum(1 for k, v in values.items() if v != defaults.get(k, ()))
        conflict_count = len(shortcut_conflicts(values))
        if conflict_count:
            summary = tr('共 {p0} 项可配置操作 · 已自定义 {p1} 项 · 存在 {p2} 处冲突',
                         p0=str(len(values)), p1=str(modified), p2=str(conflict_count))
        else:
            summary = tr('共 {p0} 项可配置操作 · 已自定义 {p1} 项 · 当前无快捷键冲突',
                         p0=str(len(values)), p1=str(modified))
        self._shortcut_summary_label.setText(summary)
        if manager.notices:
            self._shortcut_notice_label.setText('\n'.join(manager.notices[:3]))
            self._shortcut_notice_label.show()
        else:
            self._shortcut_notice_label.hide()

        for cmd_id, badge in self._shortcut_badges.items():
            badge.setText(manager.label(cmd_id) or tr('未设置'))

    def _open_shortcut_manager(self) -> None:
        from app.shortcutui import ShortcutDialog

        dialog = ShortcutDialog(self.host.shortcut_manager, self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._refresh_shortcut_summary()
                self._set_status(tr('快捷键已保存，当前窗口立即生效。'))
        finally:
            dialog.deleteLater()

    # --- Section 6: Updates & System Integration ---

    def _build_system_page(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 4, 6, 8)
        layout.setSpacing(12)

        if not self.host.updates.managed_by_store:
            layout.addWidget(self._build_update_card(content))

        if sys.platform == 'win32':
            # Default PDF application card
            default_card, def_layout = _card(content, tr('默认 PDF 应用'))
            hint(def_layout, tr('在 Windows 系统设置中将纸序 PDF 设为 .pdf 文件的默认打开程序。'))
            def_row = QHBoxLayout()
            self.default_pdf_btn = QPushButton(tr('设为默认 PDF 应用…'), default_card)
            self.default_pdf_btn.setAutoDefault(False)
            self.default_pdf_btn.clicked.connect(self.host.choose_default_application)
            def_row.addWidget(self.default_pdf_btn)
            def_row.addStretch(1)
            def_layout.addLayout(def_row)
            layout.addWidget(default_card)

            # Portable context menus card
            if getattr(self.host, '_portable_menu_enabled', portable_root() is not None):
                from app.contextmenuui import ContextMenuWidget

                ctx_card, ctx_layout = _card(content, tr('右键快捷工具'))
                self._context_panel = ContextMenuWidget(ctx_card, show_heading=False, show_close=False)
                ctx_layout.addWidget(self._context_panel)
                layout.addWidget(ctx_card)

        self._refresh_update_controls()
        layout.addStretch(1)
        return _scrollable_page(content)

    def _build_update_card(self, parent) -> QFrame:
        upd_card, upd_layout = _card(parent, tr('更新设置'))
        updates = self.host.updates
        source_label = tr('默认更新来源')
        self._update_source = QComboBox(upd_card)
        self._update_source.setAccessibleName(source_label)
        self._update_source.setToolTip(tr('优先从所选来源检查和下载更新，失败时尝试另一来源。'))
        self._update_source.addItems(list(UPDATE_APIS))
        self._update_source.setCurrentText(updates.preferred_source)
        self._saved[UPDATE_SOURCE_KEY] = updates.preferred_source
        self._update_source.currentTextChanged.connect(lambda source: self._stage_preference(UPDATE_SOURCE_KEY, source))
        upd_form = QFormLayout()
        upd_form.setContentsMargins(0, 0, 0, 0)
        upd_form.addRow(source_label, self._update_source)
        upd_layout.addLayout(upd_form)

        self._auto_updates = SettingSwitch(tr('自动检查更新'), tr('每天后台检查一次，连接失败后最多重试一次。'), upd_card)
        self._auto_updates.setChecked(updates.automatic)
        self._saved[AUTOMATIC_UPDATES_KEY] = updates.automatic
        self._auto_updates.toggled.connect(lambda enabled: self._stage_preference(AUTOMATIC_UPDATES_KEY, enabled))
        upd_layout.addWidget(self._auto_updates)

        self._update_reminders = SettingSwitch(
            tr('新版本提醒'), tr('在主窗口显示「查看更新」，关闭后仍可手动检查。'), upd_card,
        )
        self._update_reminders.setChecked(updates.reminders_enabled)
        self._saved[UPDATE_REMINDERS_KEY] = updates.reminders_enabled
        self._update_reminders.toggled.connect(lambda enabled: self._stage_preference(UPDATE_REMINDERS_KEY, enabled))
        upd_layout.addWidget(self._update_reminders)

        upd_btn_row = QHBoxLayout()
        self.check_updates_btn = QPushButton(tr('检查更新'), upd_card)
        self.check_updates_btn.setAutoDefault(False)
        self.check_updates_btn.clicked.connect(self._check_updates_now)
        upd_btn_row.addWidget(self.check_updates_btn)
        upd_btn_row.addStretch(1)
        upd_layout.addLayout(upd_btn_row)
        hint(upd_layout, update_check_disclosure())
        updates.changed.connect(self._refresh_update_controls)
        return upd_card

    def _refresh_update_controls(self) -> None:
        if self._update_source is None:
            return
        updates = self.host.updates
        source = updates.preferred_source
        if UPDATE_SOURCE_KEY not in self._pending:
            self._saved[UPDATE_SOURCE_KEY] = source
        self._update_source.setEnabled(not updates.busy and not updates.downloading)
        with QSignalBlocker(self._update_source):
            self._update_source.setCurrentText(self._pending.get(UPDATE_SOURCE_KEY, source))
        self.check_updates_btn.setEnabled(UPDATE_SOURCE_KEY not in self._pending)

    def _check_updates_now(self) -> None:
        from app.updateui import show_update_dialog
        show_update_dialog(self, self.host.updates, check_now=True)
