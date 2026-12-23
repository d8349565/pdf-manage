"""Managed configuration operations. All visible rows refer to the app's own copies."""
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView,
                             QInputDialog, QMessageBox, QTableWidget, QTableWidgetItem, QVBoxLayout)

from app.exportdialogs import buttons, hint
from app.i18n import tr
from app.namingconfig import (combine_configs, delete_config, deleted_configs, import_config,
                              rename_config, restore_config, saved_configs)
from app.ocr.naming import read_config
from app.output import stamp
from app.pagetoolsui import ElidedButton
from app.storageui import SETTINGS_QSS
from app.themes import set_theme_style


class ConfigLibrary(QDialog):
    def __init__(self, parent, prefs, current):
        super().__init__(parent)
        self.prefs = prefs
        self.original = self.active = current
        self.setWindowTitle(tr('管理配置'))
        self.setObjectName('ocrSettings')
        set_theme_style(self, SETTINGS_QSS)
        self.setMinimumSize(560, 390)
        self.resize(700, 460)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        hint(layout, tr('勾选多份配置可合并为新文件。重命名和删除只影响应用内的副本。'))
        actions = QHBoxLayout()
        layout.addLayout(actions)
        def button(text, slot):
            b = ElidedButton(text)
            b.clicked.connect(lambda: self.perform(slot))
            actions.addWidget(b, 1)
            return b
        self.import_button = button(tr('批量导入…'), self.import_many)
        self.duplicate = button(tr('复制'), lambda: self.save_new(False))
        self.rename = button(tr('重命名'), self.rename_current)
        self.remove = button(tr('删除'), self.remove_current)
        self.restore = button(tr('恢复删除…'), self.recover)
        self.merge = button(tr('合并配置…'), lambda: self.save_new(True))
        self.table = table = QTableWidget(0, 3)
        table.setAccessibleName(tr('管理配置'))
        table.setHorizontalHeaderLabels([tr('配置名称'), tr('方案名称'), tr('匹配关键词')])
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setWordWrap(False)
        table.setShowGrid(False)
        table.setTextElideMode(Qt.TextElideMode.ElideRight)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(38)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.currentCellChanged.connect(self.update_buttons)
        table.itemChanged.connect(self.update_buttons)
        table.cellDoubleClicked.connect(lambda *_: self.accept())
        layout.addWidget(table, 1)
        self.message = hint(layout, '')
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.use = buttons(self, layout, tr('使用配置'))
        self.reload(current)

    def perform(self, fn):
        try:
            fn()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))

    def reload(self, selected=''):
        files = saved_configs()
        self.entries = []
        self.table.blockSignals(True)
        self.table.clearContents()
        self.table.setRowCount(len(files))
        target = 0
        for row, path in enumerate(files):
            expected = stamp(path)
            try:
                _, _, profiles = read_config(path)
            except (ValueError, OSError):
                profiles = ()
            self.entries.append((str(path), expected, profiles))
            if str(path) == selected:
                target = row
            names = '、'.join(p.name for p in profiles) or tr('无法读取')
            keys = ' / '.join('、'.join(p.keywords) or '—' for p in profiles)
            for col, text in enumerate((path.stem, names, keys)):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if col == 0 and profiles:
                    item.setCheckState(Qt.CheckState.Unchecked)
                self.table.setItem(row, col, item)
        self.table.setCurrentCell(target, 0)
        self.table.blockSignals(False)
        self.restore.setEnabled(bool(deleted_configs()))
        self.message.setText(tr('共 {p0} 份配置', p0=len(files)))
        self.update_buttons()

    def marked(self):
        return [v[:2] for i, v in enumerate(self.entries) if v[2] and
                self.table.item(i, 0).checkState() == Qt.CheckState.Checked]

    def update_buttons(self, *_):
        row = self.table.currentRow()
        exists = 0 <= row < len(self.entries)
        self.use.setEnabled(exists and bool(self.entries[row][2]))
        self.duplicate.setEnabled(self.use.isEnabled())
        self.rename.setEnabled(exists)
        self.remove.setEnabled(exists)
        self.merge.setEnabled(len(self.marked()) > 1)

    def import_many(self):
        files, _ = QFileDialog.getOpenFileNames(self, tr('批量导入…'), '', tr('命名配置')+' (*.json)')
        if not files:
            return
        paths, errors = [], []
        for path in files:
            try:
                paths.append(import_config(path))
            except (ValueError, OSError) as exc:
                errors.append(Path(path).name+' — '+str(exc))
        self.reload(paths[0] if paths else self.active)
        for i, entry in enumerate(self.entries):
            if entry[0] in paths:
                self.table.item(i, 0).setCheckState(Qt.CheckState.Checked)
        if errors:
            QMessageBox.warning(self, self.windowTitle(), '\n'.join(errors[:10]))

    def save_new(self, merge):
        entry = self.entries[self.table.currentRow()]
        entries = self.marked() if merge else [entry[:2]]
        default = tr('合并配置') if merge else Path(entry[0]).stem+tr('_副本')
        name, ok = QInputDialog.getText(self, self.windowTitle(), tr('配置名称'), text=default)
        if ok:
            path = combine_configs(entries, name)
            self.reload(path)
            profiles = self.entries[self.table.currentRow()][2]
            keys = [frozenset(k.casefold() for k in p.keywords) for p in profiles]
            if len(keys) > 1 and (not all(keys) or len(set(keys)) < len(keys)):
                self.message.setText(tr('部分方案缺少关键词或关键词相同，请在方案设置中区分后再混扫。'))

    def rename_current(self):
        path, expected, _ = self.entries[self.table.currentRow()]
        name, ok = QInputDialog.getText(self, tr('重命名'), tr('配置名称'), text=Path(path).stem)
        if ok:
            new = rename_config(path, name, expected, self.prefs)
            if self.active == path:
                self.active = new
            self.reload(new)

    def remove_current(self):
        path, expected, _ = self.entries[self.table.currentRow()]
        if QMessageBox.question(self, tr('删除'), tr('删除配置“{p0}”？可在管理配置中恢复。', p0=Path(path).stem),
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        delete_config(path, expected, self.prefs)
        if self.active == path:
            self.active = ''
        self.reload(self.active)

    def recover(self):
        paths = deleted_configs()
        labels = [f'{i+1} · {p.name.split("-", 2)[2]}' for i, p in enumerate(paths)]
        label, ok = QInputDialog.getItem(self, tr('恢复删除…'), tr('配置名称'), labels, editable=False)
        if ok:
            self.reload(restore_config(paths[labels.index(label)]))

    def accept(self):
        if self.use.isEnabled():
            self.active = self.entries[self.table.currentRow()][0]
            super().accept()


def manage_configs(parent, prefs, current):
    try:
        dialog = ConfigLibrary(parent, prefs, current)
    except (ValueError, OSError) as exc:
        QMessageBox.warning(parent, tr('管理配置'), str(exc))
        return current
    dialog.exec()
    selected = dialog.active
    dialog.deleteLater()
    return selected
