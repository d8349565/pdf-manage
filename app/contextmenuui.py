"""An explicit opt-in control for this copy's Explorer shortcuts."""
from app.i18n import tr, mark_text
from app.themes import set_theme_style
from pathlib import Path
import sys

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from app.contextmenus import ContextMenus
from app.imagequick import STYLE
from app.progress import run_operation


class ContextMenuWidget(QWidget):
    def __init__(self, parent=None, *, manager=None, show_heading: bool = True, show_close: bool = False, on_close=None):
        super().__init__(parent)
        self.manager = manager
        if self.manager is None and getattr(sys, 'frozen', False):
            self.manager = ContextMenus(sys.executable)
        self._task_dialog = None
        self.busy = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10 if not show_heading else 14)
        if show_heading:
            heading = QLabel(tr('右键快捷工具'))
            heading.setObjectName('heading')
            layout.addWidget(heading)
        edition = (tr('绿色版') if self.manager.plan.portable else tr('安装版')) if self.manager else tr('源码运行')
        layout.addWidget(QLabel(tr('当前版本：') + edition))
        self.path = QLineEdit(self.manager.plan.executable if self.manager else str(Path(sys.argv[0]).resolve()))
        self.path.setReadOnly(True)
        self.path.setAccessibleName(tr('此版本的程序位置'))
        self.path.setCursorPosition(0)
        self.path.setToolTip(self.path.text())
        layout.addWidget(self.path)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        description = QLabel(tr('打开、拆分、合并或批量打印 PDF，压缩图片，将图片、Word 或 Markdown 转为 PDF。\n仅管理这份程序的菜单，其他版本独立；Windows 11 中可能在“显示更多选项”内。'))
        description.setObjectName('detail')
        description.setWordWrap(True)
        layout.addWidget(description)
        self.feedback = QLabel()
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        buttons = QHBoxLayout()
        self.actions = {}
        for action, title in (('enable', mark_text('启用')), ('repair', mark_text('修复此版本右键菜单')), ('remove', mark_text('移除'))):
            button = QPushButton(tr(title))
            button.setAutoDefault(False)
            button.setAccessibleName(tr(title))
            button.clicked.connect(lambda checked=False, command=action: self.apply(command))
            self.actions[action] = button
            buttons.addWidget(button)
        self.actions['enable'].setObjectName('primary')
        buttons.addStretch()
        if show_close and on_close is not None:
            close = QPushButton(tr('关闭'))
            close.clicked.connect(on_close)
            buttons.addWidget(close)
        layout.addLayout(buttons)
        self.refresh()

    def refresh(self):
        for button in self.actions.values():
            button.setEnabled(False)
        if self.manager is None:
            self.status.setText(tr('请运行安装版或绿色版程序，再管理右键菜单。'))
            return
        try:
            state = self.manager.status()
            self.status.setText({'off': tr('当前状态：未启用。需要时点击“启用”。'),
                                 'enabled': tr('当前状态：已启用。移动程序或菜单失效时可点“修复”。'),
                                 'repair': tr('当前状态：登记不完整或程序位置已改变，请点击“修复”。')}[state])
            self.actions['enable'].setEnabled(state == 'off' and not self.busy)
            self.actions['repair'].setEnabled(state != 'off' and not self.busy)
            self.actions['remove'].setEnabled(state != 'off' and not self.busy)
        except OSError as exc:
            self.status.setText(tr('无法读取右键菜单状态：') + str(exc))

    def apply(self, action):
        if self.busy or self.manager is None:
            return
        self.busy = True
        self.feedback.setText(tr('正在更新此版本的菜单…'))
        self.refresh()
        try:
            run_operation(self, '更新右键快捷工具', lambda report: getattr(self.manager, action)())
            self.feedback.setText({'enable': tr('已启用此版本的右键菜单。'), 'repair': tr('已修复此版本的右键菜单。'),
                                   'remove': tr('已移除此版本的右键菜单。')}[action])
        except (OSError, ValueError) as exc:
            self.feedback.setText(tr('操作未完成：') + str(exc))
        finally:
            self.busy = False
            self.refresh()


class ContextMenuDialog(QDialog):
    def __init__(self, parent=None, *, manager=None):
        super().__init__(parent)
        self.setWindowTitle(tr('右键快捷工具 - 纸序 PDF'))
        set_theme_style(self, STYLE)
        self.resize(580, 350)
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        self.panel = ContextMenuWidget(self, manager=manager, show_heading=True, show_close=True, on_close=self.accept)
        self.manager = self.panel.manager
        self.path = self.panel.path
        self.status = self.panel.status
        self.feedback = self.panel.feedback
        self.actions = self.panel.actions
        layout.addWidget(self.panel)

    def __getattr__(self, name):
        return getattr(self.panel, name)

    def done(self, result):
        if not self.panel.busy:
            super().done(result)
