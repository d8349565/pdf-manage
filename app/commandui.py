"""Search existing main-window actions, respecting shortcut remaps and availability."""
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import QDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout

from app.i18n import tr
from app.shortcutcommands import COMMANDS
from app.themes import set_theme_style


def _in_order(text, words):
    for word in words:
        _, match, text = text.partition(word)
        if not match:
            return False
    return True


class CommandSearch(QDialog):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.home_tasks = {}
        self.setWindowTitle(tr('查找功能'))
        set_theme_style(self, """
            QLineEdit QToolButton { min-width: 16px; min-height: 16px; padding: 0; border: none; }
            QListWidget#commandResults { background: #FFFFFF; border: 1px solid #D7E8E4; border-radius: 8px; padding: 4px; }
            QListWidget#commandResults::item:selected { background: #CCFBF1; color: #134E4A; border-radius: 5px; }
            QListWidget#commandResults::item:disabled { color: #84958F; }
        """)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(560, 440)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        self.query = QLineEdit()
        self.query.setClearButtonEnabled(True)
        self.query.setAccessibleName(tr('查找功能'))
        self.query.setPlaceholderText(tr('输入功能名称或快捷键'))
        layout.addWidget(self.query)
        self.list = QListWidget()
        self.list.setObjectName('commandResults')
        self.list.setAccessibleName(tr('全部命令'))
        self.list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setUniformItemSizes(True)
        layout.addWidget(self.list)
        self.status = QLabel()
        self.status.setObjectName('hint')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.list.itemClicked.connect(self.run)
        self.list.itemActivated.connect(self.run)
        self.query.textChanged.connect(self.rebuild)
        self.query.returnPressed.connect(lambda: self.run(self.list.currentItem()))
        for key, delta in [('Up', -1), ('Down', 1)]:
            shortcut = QShortcut(QKeySequence(key), self.query)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(lambda step=delta: self.step(step))

    def showEvent(self, event):
        super().showEvent(event)
        self.query.clear()
        if not self.host.ws.pages and self.host.preview_empty:
            from app.recentui import HomeTask
            tasks = {b.task: b for b in self.host.preview_empty.findChildren(HomeTask)}
            self.home_tasks = {'scan.ocr': tasks['ocr'], 'document.compress': tasks['compress'],
                               'pages.split': tasks['split'], 'scan.named_split': tasks['named_split']}
        else:
            self.home_tasks.clear()
        self.rebuild()
        self.query.setFocus()

    def step(self, delta):
        row = self.list.currentRow() + delta
        while 0 <= row < self.list.count():
            if self.list.item(row).flags() & Qt.ItemFlag.ItemIsEnabled:
                self.list.setCurrentRow(row)
                return
            row += delta

    def rebuild(self):
        self.list.clear()
        query = self.query.text().casefold().split()
        phrase = ''.join(query)
        aliases = {'document.watermark': tr('去水印 删除水印 加水印'), 'scan.ocr': tr('OCR 扫描识别'),
                   'app.support': tr('赞赏 打赏 赞助 鸣谢'),
                   'pages.split_page': ' '.join((tr('分割单页'), tr('网格分割'))),
                   'scan.named_split': tr('OCR 重命名 扫描件拆分 命名设置 配置编辑') + ' MTO',
                   'convert.pdf_images': tr('转图片 长图'), 'pages.resize': tr('纸张大小'),
                   'document.seam_stamp': tr('骑缝章 印章'), 'pages.split': tr('拆分PDF'),
                   'view.toggle_selection_bar': tr('划词 浮条 快捷浮条 提示框 选择文字 选字')}
        records = []
        for key, action in self.host._shortcut_actions.items():
            command = COMMANDS[key]
            if not command.menu or command.scope not in ('main', 'reader', 'pages'):
                continue
            path = ' → '.join(tr(part) for part in command.menu)
            label = ''.join((action.text() or tr(command.label)).casefold().split())
            binding = self.host.shortcut_manager.label(key)
            text = ' '.join((label, ''.join(path.split()), binding, aliases.get(key, ''))).casefold()
            if not all(word in text for word in query):
                continue
            enabled = key in self.home_tasks or (action.isEnabled() and action.isVisible())
            if command.scope != 'main' and not self.host.ws.pages:
                enabled = False
            # A reverse conversion must not win by being enabled when the requested one is disabled.
            in_label = all(word in label for word in query)
            out_of_order = in_label and not _in_order(label, query)
            rank = (out_of_order, not enabled, label != phrase, phrase not in label, not in_label)
            records.append((rank, enabled, key, path, binding))
        records.sort(key=lambda row: row[0])
        for _, enabled, key, path, binding in records:
            text = path + ('    ·    ' + binding if binding else '')
            item = QListWidgetItem(text)
            item.setToolTip(text)
            item.setData(Qt.ItemDataRole.UserRole, key)
            if not enabled:
                item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list.addItem(item)
        if records and records[0][1]:
            self.list.setCurrentRow(0)
        self.status.setText(tr('未找到匹配') if not records else
                            tr('当前不可用，请检查文档和选择范围。') if not records[0][1] else
                            tr('↑ ↓ 选择，Enter 打开，Esc 关闭'))

    def run(self, item):
        if item is None or not self.isVisible() or not item.flags() & Qt.ItemFlag.ItemIsEnabled:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if key in self.home_tasks and not self.host.ws.pages:
            self.accept()
            self.home_tasks[key].click()
            return
        action = self.host._shortcut_actions.get(key)
        if action and action.isEnabled() and action.isVisible():
            self.accept()
            action.trigger()
