"""Edit the library of reusable stamps separately from PDF annotations."""
from pathlib import Path

from PyQt6.QtCore import QEvent, QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QInputDialog, QLabel,
                             QListWidget, QMessageBox, QVBoxLayout)

from app.i18n import tr
from app.imageui import load_image_asset
from app.stampimages import rename_stamp_image, saved_stamp_path
from app.themes import set_theme_style


_STAMP_LIST_STYLE = '''
QListWidget#stampLibraryList {
    background: #FFFFFF; border: 1px solid #D7E8E4; border-radius: 7px; padding: 5px;
}
QListWidget#stampLibraryList:focus { border-color: #0F766E; }
QListWidget#stampLibraryList::item {
    min-height: 34px; padding: 2px 10px;
    border: 1px solid transparent; border-left: 3px solid transparent; border-radius: 5px;
}
QListWidget#stampLibraryList::item:hover { background: #F0FDFA; }
QListWidget#stampLibraryList::item:selected {
    background: #CCFBF1; color: #134E4A; border-left-color: #0F766E;
}
'''


class StampLibraryDialog(QDialog):
    image_changed = pyqtSignal(str, str)

    def __init__(self, parent, names, selected):
        super().__init__(parent)
        self.setWindowTitle(tr('管理印章'))
        self.resize(560, 320)
        layout = QVBoxLayout(self)
        body = QHBoxLayout()
        self.stamps = QListWidget()
        self.stamps.setObjectName('stampLibraryList')
        self.stamps.setAccessibleName(tr('选择已保存的印章'))
        self.stamps.setSortingEnabled(True)
        self.stamps.viewport().installEventFilter(self)
        set_theme_style(self.stamps, _STAMP_LIST_STYLE)
        self.stamps.addItems(names)
        body.addWidget(self.stamps, 1)
        self.preview = QLabel()
        self.preview.setAccessibleName(tr('完整印章预览'))
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setFixedWidth(200)
        set_theme_style(self.preview, 'background: white; border: 1px solid #D7E8E4; border-radius: 7px; color: #60756A; padding: 12px;')
        body.addWidget(self.preview)
        layout.addLayout(body, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(tr('关闭'))
        self.rename_button = buttons.addButton(tr('重命名…'), QDialogButtonBox.ButtonRole.ActionRole)
        self.remove_button = buttons.addButton(tr('移除'), QDialogButtonBox.ButtonRole.DestructiveRole)
        self.rename_button.clicked.connect(self.rename_selected)
        self.remove_button.clicked.connect(self.remove_selected)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        matches = self.stamps.findItems(selected, Qt.MatchFlag.MatchExactly)
        if matches:
            self.stamps.setCurrentItem(matches[0])
        self.stamps.itemSelectionChanged.connect(self.update_preview)
        self.update_preview()

    def eventFilter(self, watched, event):
        if (watched is self.stamps.viewport() and event.type() == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
                and not self.stamps.indexAt(event.position().toPoint()).isValid()):
            self.stamps.clearSelection()
        return super().eventFilter(watched, event)

    def selected_stamp(self):
        return next(iter(self.stamps.selectedItems()), None)

    def update_preview(self):
        item = self.selected_stamp()
        self.rename_button.setEnabled(item is not None)
        self.remove_button.setEnabled(item is not None)
        if item is None:
            message = tr('选择左侧的印章查看预览。') if self.stamps.count() else tr('还没有已保存的印章。')
            self.preview.setText(message)
            return
        try:
            _, _, _, image = load_image_asset(saved_stamp_path(item.text()))
        except (OSError, ValueError):
            self.preview.setText(tr('无法读取已保存的印章，请重新导入。'))
            return
        preview = image.scaled(172, 172, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self.preview.setPixmap(QPixmap.fromImage(preview))

    def rename_selected(self):
        item = self.selected_stamp()
        if item is None:
            return
        name = item.text()
        title, accepted = QInputDialog.getText(self, self.windowTitle(), tr('印章名称'), text=Path(name).stem)
        if not accepted:
            return
        try:
            renamed = rename_stamp_image(name, title)
        except FileExistsError:
            self.show_error(tr('已有同名印章，请换一个名称。'))
        except ValueError:
            self.show_error(tr('请输入有效的印章名称。'))
        except OSError:
            self.show_error(tr('无法修改已保存的印章，请检查文件是否仍可访问。'))
        else:
            if renamed != name:
                item.setText(renamed)
                self.image_changed.emit(name, renamed)

    def remove_selected(self):
        item = self.selected_stamp()
        if item is None:
            return
        name = item.text()
        answer = QMessageBox.question(self, tr('移除'), tr('从本机移除“{p0}”？PDF 上已经盖好的章会保留。', p0=name),
                                      defaultButton=QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            saved_stamp_path(name).unlink()
        except (OSError, ValueError):
            self.show_error(tr('无法修改已保存的印章，请检查文件是否仍可访问。'))
            return
        with QSignalBlocker(self.stamps):
            self.stamps.takeItem(self.stamps.row(item))
            self.stamps.clearSelection()
        self.update_preview()
        self.image_changed.emit(name, '')

    def show_error(self, message):
        QMessageBox.warning(self, self.windowTitle(), message)
