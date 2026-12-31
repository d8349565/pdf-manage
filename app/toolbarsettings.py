"""Choose visible workbench buttons without triggering their commands."""
from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from app.i18n import tr
from app.themes import set_theme_style


class _ButtonChoice(QCheckBox):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        padding = self.sizeHint().width() - self.fontMetrics().horizontalAdvance(self.text())
        self.setText(self.fontMetrics().elidedText(
            self.accessibleName(), Qt.TextElideMode.ElideRight, max(0, self.width() - padding)))


class ToolbarSettings(QDialog):
    def __init__(self, parent, buttons, hidden):
        super().__init__(parent)
        self.setWindowTitle(tr('自定义工具栏'))
        self.resize(570, min(684, self.screen().availableGeometry().height() - 60))
        self.setMinimumSize(420, 320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        hint = QLabel(tr('勾选要显示的按钮。隐藏按钮不影响菜单和快捷键。'))
        hint.setWordWrap(True)
        layout.addWidget(hint)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(scroll, 1)
        panel = QWidget()
        set_theme_style(panel, '''
            QCheckBox { border: 1px solid transparent; border-radius: 4px; padding: 1px 3px; }
            QCheckBox:focus { border-color: #0F766E; }
            QCheckBox:hover { background: #E4F2ED; }
        ''')
        grid = QGridLayout(panel)
        grid.setContentsMargins(0, 0, 4, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        scroll.setWidget(panel)
        # Labels for buttons that change their accessible names while in use.
        labels = {'theme': tr('主题'), 'zoom-fit': tr('页面适配与缩放'),
                  'page-layout': tr('页面布局'), 'read-aloud': tr('朗读')}
        sections = {'document-open': tr('文件'), 'review': tr('阅读'),
                    'page-rotate-left': tr('整理页面'), 'first': tr('翻页与缩放'),
                    'commands': tr('视图')}
        self.checks = {}
        row = col = 0
        for key, button in buttons.items():
            if key in sections:
                row += col
                title = QLabel(sections[key])
                set_theme_style(title, 'font-size: 13px; font-weight: 600; color: #0F766E;')
                title.setContentsMargins(0, 4 if row else 0, 0, 2)
                grid.addWidget(title, row, 0, 1, 2)
                row, col = row + 1, 0
            text = labels.get(key, button.accessibleName())
            check = _ButtonChoice(text)
            check.setAccessibleName(text)
            check.setToolTip(text)
            check.setIcon(button.icon())
            check.setIconSize(QSize(18, 18))
            check.setChecked(key not in hidden)
            check.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            check.setMinimumHeight(26)
            self.checks[key] = check
            grid.addWidget(check, row, col)
            row, col = row + col, 1 - col
        grid.setRowStretch(grid.rowCount(), 1)
        actions = QHBoxLayout()
        self.reset_button = QPushButton(tr('恢复默认'))
        self.reset_button.setAutoDefault(False)
        self.reset_button.clicked.connect(self._restore_defaults)
        actions.addWidget(self.reset_button)
        actions.addStretch()
        cancel = QPushButton(tr('取消'))
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        save = QPushButton(tr('保存并应用'))
        save.setObjectName('primary')
        save.setDefault(True)
        save.clicked.connect(self.accept)
        actions.addWidget(save)
        layout.addLayout(actions)

    def _restore_defaults(self):
        for check in self.checks.values():
            check.setChecked(True)
