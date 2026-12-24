"""Shared extraction name editor. The settings dialog and sidebar own their save policy."""
import os
from html import escape

from PyQt6.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSizePolicy, QWidget

from app.i18n import tr
from app.pagetoolsui import ElidedLineEdit
from app.savesettings import (
    EXTRACT_PATTERN_KEY, EXTRACT_TEXT_KEY, SOURCE_STEM_LIMIT, extract_fields,
    extract_text, translate_pattern,
)
from app.themes import CommandMenu, set_theme_style


class ExtractNameEditor(QWidget):
    changed = pyqtSignal()
    committed = pyqtSignal()

    def __init__(self, parent=None, *, compact=False):
        super().__init__(parent)
        self.key = EXTRACT_TEXT_KEY
        self.label = QLabel(parent)
        self.edit = ElidedLineEdit()
        self.edit.setMinimumWidth(60)
        self.edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.label.setBuddy(self.edit)
        self.insert_button = QPushButton(tr('插入') if compact else tr('插入字段'))
        self.insert_button.setAutoDefault(False)
        self.insert_button.setAccessibleName(tr('插入字段'))
        self.insert_button.setToolTip(tr('插入字段'))
        menu = CommandMenu(self.insert_button)
        for key, title in extract_fields().items():
            action = menu.addAction(title)
            action.setData(key)
        menu.triggered.connect(self._insert)
        self.insert_button.setMenu(menu)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(self.edit, 1)
        row.addWidget(self.insert_button)
        set_theme_style(self, """
            QLineEdit, QPushButton { min-height: 26px; padding: 4px 8px; }
            QPushButton { padding-right: 20px; }
        """)
        self.edit.textChanged.connect(self._changed)
        self.edit.editingFinished.connect(self.committed)

    def _changed(self):
        self._sync_tip()
        self.changed.emit()

    def _sync_tip(self):
        self.edit.setToolTip('<qt>' + escape(self.edit.text()) + '</qt>' if self.edit.text() else '')

    def _insert(self, action):
        self.edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self.edit.insert('{' + action.text() + '}')
        self.committed.emit()

    def load(self, preset, settings, pending=None):
        custom = preset == 'custom'
        self.key = EXTRACT_PATTERN_KEY if custom else EXTRACT_TEXT_KEY
        value = extract_text(settings, self.key)
        if pending is not None:
            value = pending.get(self.key, value)
        self.label.setText(tr('自定义内容') if custom else tr('固定文字'))
        self.edit.setAccessibleName(self.label.text())
        self.edit.setPlaceholderText(tr('输入文字或插入字段') if custom else os.path.splitext(tr('抽取.pdf'))[0])
        self.insert_button.setVisible(custom)
        with QSignalBlocker(self.edit):
            self.edit.setMaxLength(512 if custom else SOURCE_STEM_LIMIT)
            self.edit.setText(translate_pattern(value) if custom else value)
        self._sync_tip()
        self.label.setVisible(preset != 'source_pages')
        self.setVisible(preset != 'source_pages')

    def value(self):
        text = self.edit.text()
        return translate_pattern(text, for_storage=True) if self.key == EXTRACT_PATTERN_KEY else text
