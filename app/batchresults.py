"""Locate files actually produced by a batch, including per-file destinations."""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

from PyQt6.QtCore import QProcess, Qt
from PyQt6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout,
)

from app.i18n import tr
from app.storageui import _open_folder


def output_labels(paths):
    """Include the parent folder and only as many ancestors as needed to disambiguate."""
    files = list(map(Path, paths))
    labels = {}
    pending = set(files)
    depth = 2
    while pending:
        tails = {p: Path(*p.parts[-depth:]) for p in pending}
        counts = Counter(tails.values())
        pending = set()
        for path, tail in tails.items():
            if counts[tail] > 1 and depth < len(path.parts):
                pending.add(path)
            else:
                labels[path] = str(tail)
        depth += 1
    return [labels[path] for path in files]


def reveal_output(parent, path):
    """Select a local result in Explorer without launching the document."""
    path = Path(path)
    if not path.is_file():
        QMessageBox.information(parent, tr('查看结果'), tr('此位置尚未创建、已清理或暂时不可访问：\n{p0}', p0=str(path)))
        return
    if os.name == 'nt':
        explorer = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'explorer.exe'
        started, _ = QProcess.startDetached(str(explorer), ['/select,', str(path.absolute())])
        if started:
            return
    _open_folder(parent, path.parent)


def show_outputs(parent, paths):
    paths = tuple(paths)
    if not paths:
        return
    folders = {Path(path).parent for path in paths}
    if len(folders) == 1:
        _open_folder(parent, folders.pop())
    else:
        view_outputs(parent, paths)


def view_outputs(parent, paths):
    if files := list(dict.fromkeys(map(Path, paths))):
        dialog = OutputList(parent, files)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()


class OutputList(QDialog):
    """One tree for all destinations, with no per-row widgets or disk probes."""

    def __init__(self, parent, files):
        super().__init__(parent)
        self.setWindowTitle(tr('查看结果'))
        self.resize(660, 424)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        groups = {}
        for path in files:
            groups.setdefault(path.parent, []).append(path)
        layout.addWidget(QLabel(tr('{p0} 个文件 · {p1} 个文件夹', p0=len(files), p1=len(groups))))
        tree = self.tree = QTreeWidget()
        tree.setAccessibleName(tr('查看结果'))
        tree.setHeaderHidden(True)
        tree.setUniformRowHeights(True)
        tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        tree.setWordWrap(False)
        tree.setIndentation(22)
        tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for folder, targets in groups.items():
            group = QTreeWidgetItem(tree, [str(folder)])
            group.setToolTip(0, str(folder))
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            for path in targets:
                child = QTreeWidgetItem(group, [path.name])
                child.setToolTip(0, str(path))
            group.setExpanded(True)
        layout.addWidget(tree, 1)
        row = QHBoxLayout()
        layout.addLayout(row)
        folder_button = QPushButton(tr('打开文件夹'))
        folder_button.clicked.connect(self.open_folder)
        row.addWidget(folder_button)
        row.addStretch()
        close = QPushButton(tr('关闭'))
        close.clicked.connect(self.reject)
        row.addWidget(close)
        self.locate = QPushButton(tr('定位文件'))
        self.locate.setProperty('primary', True)
        self.locate.clicked.connect(self.reveal)
        row.addWidget(self.locate)
        for button in (folder_button, close, self.locate):
            button.setAutoDefault(False)
        tree.currentItemChanged.connect(lambda item: self.locate.setEnabled(bool(item and item.parent())))
        tree.itemActivated.connect(lambda item: self.reveal() if item.parent() else None)
        tree.setCurrentItem(tree.topLevelItem(0).child(0))

    def open_folder(self):
        item = self.tree.currentItem()
        if item:
            _open_folder(self, (item.parent() or item).text(0))

    def reveal(self):
        item = self.tree.currentItem()
        if item and item.parent():
            reveal_output(self, Path(item.parent().text(0)) / item.text(0))
