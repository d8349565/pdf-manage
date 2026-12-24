"""Default save policy and the explicit, source-only overwrite confirmation."""
from app.i18n import tr
import os
import re
import time
from PyQt6.QtCore import QSettings, Qt
from PyQt6.QtGui import QTextOption
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QLabel, QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QVBoxLayout,
)

from app.exportdialogs import COMPACT_QSS, hint
from app.themes import set_theme_style

MODE_KEY = 'saving/default_mode'
SKIP_CONFIRMATION_KEY = 'saving/skip_overwrite_confirmation'
SAVE_COPY = object()


def default_save_mode(settings):
    mode = settings.value(MODE_KEY, 'copy')
    return mode if mode in ('copy', 'overwrite') else 'copy'


def skips_overwrite_confirmation(settings):
    return str(settings.value(SKIP_CONFIRMATION_KEY, False)).lower() == 'true'


def save_preferences(settings, values):
    old = {key: settings.value(key) for key in values}
    for key, value in values.items():
        settings.setValue(key, value)
    settings.sync()
    if settings.status() == QSettings.Status.NoError:
        return True
    for key, value in old.items():
        if value is None:
            settings.remove(key)
        else:
            settings.setValue(key, value)
    settings.sync()
    return False


class SaveSettingsDialog(QDialog):
    def __init__(self, parent, settings):
        super().__init__(parent)
        self.settings = settings
        self.restore_requested = False
        self.setWindowTitle(tr('保存设置'))
        self.setMinimumWidth(500)
        set_theme_style(self, COMPACT_QSS)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        self.mode = QComboBox()
        self.mode.setAccessibleName(tr('默认保存方式'))
        self.mode.addItem(tr('另存为新文件（默认）'), 'copy')
        self.mode.addItem(tr('覆盖源文件'), 'overwrite')
        self.mode.setCurrentIndex(self.mode.findData(default_save_mode(settings)))
        form = QFormLayout()
        form.addRow(tr('默认保存方式'), self.mode)
        layout.addLayout(form)
        hint(layout, tr('用于每份文档第一次保存。另存成功后，后续保存沿用该副本的位置。'))
        hint(layout, tr('把其他文件插入当前文档时，覆盖保存到当前文档。“合并已打开文件”默认另存，也可选择覆盖目标；其他源文件保留。'))
        row = QHBoxLayout()
        self.reminder = QLabel()
        self.restore = QPushButton(tr('重新开启覆盖提醒'))
        self.restore.setEnabled(skips_overwrite_confirmation(settings))
        self.restore.clicked.connect(self.restore_confirmation)
        self.reminder.setText(tr('首次覆盖提醒已关闭') if self.restore.isEnabled() else tr('首次覆盖前会提醒'))
        row.addWidget(self.reminder, 1)
        row.addWidget(self.restore)
        layout.addLayout(row)
        hint(layout, tr('同一文档保存成功后，本次打开期间不再重复确认。勾选后，其他文档及重启后的首次覆盖也不再提示。'))
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText(tr('保存设置'))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr('取消'))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def restore_confirmation(self):
        self.restore_requested = True
        self.reminder.setText(tr('首次覆盖前会提醒（保存设置后生效）'))
        self.restore.setEnabled(False)

    def accept(self):
        values = {MODE_KEY: self.mode.currentData()}
        if self.restore_requested:
            values[SKIP_CONFIRMATION_KEY] = False
        if not save_preferences(self.settings, values):
            QMessageBox.warning(self, tr('设置未保存'), tr('无法保存设置，请检查当前用户的写入权限。'))
            return
        super().accept()


class OverwriteDialog(QDialog):
    def __init__(self, parent, paths, *, show_reminder=True, message=None, allow_copy=True):
        super().__init__(parent)
        self.setWindowTitle(tr('确认覆盖源文件'))
        self.setMinimumWidth(520)
        self.resize(620, 260)
        set_theme_style(self, COMPACT_QSS)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        hint(layout, message or tr('此次保存将覆盖源文件，原文件内容将被修改。其他源文件保留。'))
        self.target = QComboBox(self)
        self.target.setAccessibleName(tr('要覆盖的源文件'))
        self.target.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.target.setMinimumContentsLength(24)
        self.target.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.target.setVisible(len(paths) > 1)
        if len(paths) > 1:
            self.target.addItem(tr('请选择要覆盖的源文件'), None)
        for path in paths:
            self.target.addItem(path, path)
        form = QFormLayout()
        if len(paths) > 1:
            form.addRow(tr('目标文件'), self.target)
        else:
            form.addRow(QLabel(tr('目标文件')))
        layout.addLayout(form)
        self.path_label = QLabel()
        self.path_label.setTextFormat(Qt.TextFormat.PlainText)
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.path_label.setWordWrap(True)
        layout.addWidget(self.path_label)
        self.skip = QCheckBox(tr('今后所有文件首次覆盖时都不再提醒'), self)
        self.skip.setToolTip(tr('同一文档保存成功后，本次打开期间不再重复确认。勾选后，其他文档及重启后的首次覆盖也不再提示。'))
        self.skip.setVisible(show_reminder)
        layout.addWidget(self.skip)
        note = hint(layout, tr('重启后仍生效。可在应用设置中重新开启。'))
        note.setVisible(show_reminder)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.cancel = self.buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self.cancel.setText(tr('取消'))
        self.confirm = self.buttons.addButton(tr('确认覆盖'), QDialogButtonBox.ButtonRole.AcceptRole)
        self.confirm.setProperty('danger', True)
        self.confirm.setAutoDefault(False)
        self.copy_requested = False
        if allow_copy and not message:
            copy = self.buttons.addButton(tr('改为另存副本'), QDialogButtonBox.ButtonRole.ActionRole)
            copy.clicked.connect(self._request_copy)
        self.cancel.setDefault(True)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.target.currentIndexChanged.connect(self.update_target)
        self.update_target()

    def _request_copy(self):
        self.copy_requested = True
        self.accept()

    def update_target(self):
        path = self.target.currentData()
        self.path_label.setText(path or tr('本次仅覆盖您明确选择的一个文件。'))
        self.target.setToolTip(path or '')
        self.confirm.setEnabled(bool(path))

    def accept(self):
        if self.copy_requested or self.target.currentData():
            super().accept()


def confirm_overwrite(parent, paths, settings, *, allow_copy=False):
    skip = skips_overwrite_confirmation(settings)
    # Even after opting out, an ambiguous merge destination must be selected.
    if len(paths) == 1 and skip:
        return paths[0], False
    dialog = OverwriteDialog(parent, paths, show_reminder=not skip, allow_copy=allow_copy)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None, False
        if dialog.copy_requested:
            return SAVE_COPY, False
        return dialog.target.currentData(), dialog.skip.isChecked() and not skip
    finally:
        dialog.deleteLater()


class TagLossDialog(QDialog):
    def __init__(self, parent, path, allow_overwrite):
        super().__init__(parent)
        self.choice = 'cancel'
        self.setWindowTitle(tr('辅助阅读信息可能丢失'))
        self.setMinimumWidth(520)
        self.resize(620, 320)
        set_theme_style(self, COMPACT_QSS)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        self.message = hint(layout, tr('辅助朗读信息帮助屏幕阅读器识别标题、段落和阅读顺序。\n这次合并可能无法完整保留这些信息。\n这不是正文损坏提示。'))
        caption = QLabel(tr('保存位置：') + os.path.basename(path))
        caption.setTextFormat(Qt.TextFormat.PlainText)
        caption.setWordWrap(True)
        layout.addWidget(caption)
        self.full_path = QPlainTextEdit(path)
        self.full_path.setAccessibleName(tr('完整保存路径'))
        self.full_path.setReadOnly(True)
        self.full_path.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        self.full_path.setTabChangesFocus(True)
        self.full_path.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.full_path.setFixedHeight(self.full_path.fontMetrics().lineSpacing() * 3 + 12)
        layout.addWidget(self.full_path)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.cancel = self.buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self.cancel.setText(tr('取消'))
        self.buttons.rejected.connect(self.reject)
        self.copy = self.buttons.addButton(tr('改为另存副本') if allow_overwrite else tr('确认并保存副本'),
                                           QDialogButtonBox.ButtonRole.ActionRole)
        self.copy.setAutoDefault(False)
        self.copy.clicked.connect(lambda: self.select('copy'))
        self.overwrite = None
        if allow_overwrite:
            self.overwrite = self.buttons.addButton(tr('仍覆盖原文件'), QDialogButtonBox.ButtonRole.DestructiveRole)
            self.overwrite.setAutoDefault(False)
            self.overwrite.clicked.connect(lambda: self.select('overwrite'))
        self.cancel.setDefault(True)
        self.cancel.setFocus()
        layout.addWidget(self.buttons)

    def select(self, choice):
        self.choice = choice
        self.accept()


def confirm_tag_loss(parent, path, allow_overwrite):
    dialog = TagLossDialog(parent, path, allow_overwrite)
    try:
        return dialog.choice if dialog.exec() == QDialog.DialogCode.Accepted else 'cancel'
    finally:
        dialog.deleteLater()


def remember_overwrite_choice(parent, settings, remember, requested_path, result_path):
    if (remember and os.path.normcase(os.path.abspath(requested_path)) == os.path.normcase(os.path.abspath(result_path))
            and not save_preferences(settings, {SKIP_CONFIRMATION_KEY: True})):
        QMessageBox.warning(parent, tr('文件已保存'), tr('PDF 已保存，但未能记住“不再提示”的选择，下次首次覆盖仍会提醒。'))


# --- 提取页面的默认文件名（issue #122） ---
EXTRACT_NAME_KEY = 'saving/extract_filename'
EXTRACT_NAME_PRESETS = (
    'extract_timestamp', 'source_extract_timestamp', 'source_pages', 'source_extract', 'fixed',
)
DEFAULT_EXTRACT_NAME_PRESET = 'extract_timestamp'
SOURCE_STEM_LIMIT = 60   # 原文件名部分最多保留的字符数
PAGE_LABEL_LIMIT = 40   # 页码部分最多保留的字符数


def extract_name_preset(settings) -> str:
    preset = settings.value(EXTRACT_NAME_KEY, DEFAULT_EXTRACT_NAME_PRESET)
    return preset if preset in EXTRACT_NAME_PRESETS else DEFAULT_EXTRACT_NAME_PRESET


def extract_preset_labels() -> list[tuple[str, str]]:
    return [
        ('extract_timestamp', tr('抽取 + 时间戳（默认）')),
        ('source_extract_timestamp', tr('原文件名 + 抽取 + 时间戳')),
        ('source_pages', tr('原文件名 + 页码范围')),
        ('source_extract', tr('原文件名 + 抽取')),
        ('fixed', tr('固定名称（旧默认）')),
    ]


def safe_filename_stem(name: str, limit: int = SOURCE_STEM_LIMIT) -> str:
    """去掉 Windows 文件名不允许的字符、控制字符和结尾的点/空格，并限制长度。"""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(name or ''))
    cleaned = cleaned.strip().strip('. ')[:limit]
    return cleaned.strip('. ')


def compact_page_label(indices, limit: int = PAGE_LABEL_LIMIT) -> str:
    """0 起的页索引 -> '1-3,5'；连续页合并，过长时在逗号处截断并加省略号。"""
    pages = sorted({int(i) + 1 for i in indices})
    parts: list[str] = []
    start = previous = None
    for page in pages:
        if previous is not None and page == previous + 1:
            previous = page
            continue
        if start is not None:
            parts.append(str(start) if start == previous else f'{start}-{previous}')
        start = previous = page
    if start is not None:
        parts.append(str(start) if start == previous else f'{start}-{previous}')
    label = ','.join(parts)
    if len(label) <= limit:
        return label
    kept: list[str] = []
    length = 0
    for part in parts:
        extra = len(part) + (1 if kept else 0)
        if length + extra > limit - 1:
            break
        kept.append(part)
        length += extra
    return (','.join(kept) if kept else parts[0][:limit - 1]) + '…'


def extract_filename(preset: str, source_path: str | None = None, indices=(), now: float | None = None) -> str:
    """按设置的预设生成提取结果的默认文件名（已翻译、已清理非法字符）。"""
    if preset not in EXTRACT_NAME_PRESETS:
        preset = DEFAULT_EXTRACT_NAME_PRESET
    base, ext = os.path.splitext(tr('抽取.pdf'))
    ext = ext or '.pdf'
    source = ''
    if source_path:
        source = safe_filename_stem(os.path.splitext(os.path.basename(str(source_path)))[0])
    stamp = time.strftime('%Y%m%d_%H%M%S', time.localtime(now))
    if preset == 'fixed':
        return base + ext
    if preset == 'extract_timestamp' or (preset == 'source_extract_timestamp' and not source):
        return f'{base}_{stamp}{ext}'
    if preset == 'source_extract_timestamp':
        return f'{source}_{base}_{stamp}{ext}'
    if preset == 'source_extract':
        return f'{source}_{base}{ext}' if source else base + ext
    pages = compact_page_label(indices) if indices else ''
    page_part = tr('第{p0}页', p0=pages) if pages else base
    return f'{source or base}_{page_part}{ext}'
