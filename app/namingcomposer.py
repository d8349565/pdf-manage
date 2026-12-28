"""Visual editing of the same filename pattern used by recognition and export."""
import re

from PyQt6.QtCore import QPoint, QRegularExpression, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QRegularExpressionValidator
from PyQt6.QtWidgets import (QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton,
                             QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from app.i18n import tr
from app.icons import toolbar_icon
from app.pagetoolsui import ElidedButton, ElidedLineEdit
from app.themes import set_theme_style
from app.workflowcontrols import label as elided_label

TOKEN = re.compile(r'\{([^{}]+)\}')
ORIGINAL = '{原文件名}'


def append_token(pattern, key, separator):
    return (pattern + separator if pattern and pattern != ORIGINAL else '') + '{' + key + '}'


def remove_token(pattern, key):
    """Remove one neighbouring delimiter, keeping literal prefixes and suffixes."""
    parts = TOKEN.split(pattern)
    for i in reversed(range(1, len(parts), 2)):
        if parts[i] != key:
            continue
        if i > 1:
            del parts[i-1:i+1]
        elif len(parts) > 3:
            del parts[i:i+2]
        else:
            return (parts[0]+parts[-1]) or ORIGINAL
    return ''.join('{' + v + '}' if i % 2 else v for i, v in enumerate(parts)) or ORIGINAL


class _Chip(QPushButton):
    def __init__(self, owner):
        super().__init__(owner.strip)
        self.owner = owner
        self.setAutoDefault(False)
        self.setObjectName('nameChip')
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setIcon(toolbar_icon('grip-vertical'))
        self.clicked.connect(lambda: owner.picked.emit(self.accessibleName()))

    def set_key(self, key):
        if self.accessibleName() == key:
            return
        self.setAccessibleName(key)
        self.setToolTip(key + ' · ' + tr('拖动排序，也可按 Alt + ← / →'))
        self.setText(self.fontMetrics().elidedText(key, Qt.TextElideMode.ElideRight, 118).replace('&', '&&'))
        self.ensurePolished()
        self.setFixedWidth(self.sizeHint().width()+3)
        self.show()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.start = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if not event.buttons() & Qt.MouseButton.LeftButton or (self.owner.source is None and not self.isDown()):
            return super().mouseMoveEvent(event)
        pos = event.position().toPoint()
        if self.owner.source is None and (pos-self.start).manhattanLength() < QApplication.startDragDistance():
            return
        self.owner.drag(self, self.mapTo(self.owner.track.viewport(), pos))

    def mouseReleaseEvent(self, event):
        if self.owner.source is None or event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        self.owner.drag(self, self.mapTo(self.owner.track.viewport(), event.position().toPoint()))
        self.owner.finish(True)
        event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.owner.source is not None:
            self.owner.finish(False)
        elif event.modifiers() == Qt.KeyboardModifier.AltModifier and event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            pos = self.owner.chips.index(self)
            self.owner.move_chip(pos, pos+(1 if event.key() == Qt.Key.Key_Right else -1))
        else:
            super().keyPressEvent(event)


class FilenameComposer(QFrame):
    changed = pyqtSignal(str)
    picked = pyqtSignal(str)

    def __init__(self, preview):
        super().__init__()
        self.setObjectName('composer')
        set_theme_style(self, '''
            QFrame#composer { background: #F0FDFA; border: 1px solid #99B2AC; border-radius: 9px; }
            QScrollArea#nameTrack, QWidget#nameStrip { background: transparent; border: none; }
            QPushButton#nameChip { background: #FFFFFF; border: 1px solid #99B2AC; border-radius: 7px;
                                   color: #134E4A; font-weight: 600; }
            QPushButton#nameChip:hover, QPushButton#nameChip:focus { border-color: #0F766E; }
            QPushButton#nameChip:pressed { background: #CCFBF1; }
            QFrame#insertHere { background: #0F766E; border-radius: 1px; }
        ''')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(13, 10, 13, 12)
        layout.setSpacing(5)
        row = QHBoxLayout()
        title = QLabel(tr('文件名预览'))
        title.setObjectName('namingHeading')
        row.addWidget(title)
        self.guide = elided_label(tr('拖动字段调整顺序'), 'hint')
        self.guide.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.guide, 1)
        layout.addLayout(row)
        layout.addWidget(preview)
        self.track = QScrollArea()
        self.track.setObjectName('nameTrack')
        self.track.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.track.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.track.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.strip = QWidget()
        self.strip.setObjectName('nameStrip')
        self.row = QHBoxLayout(self.strip)
        self.row.setContentsMargins(2, 1, 2, 1)
        self.row.setSpacing(5)
        self.track.setWidget(self.strip)
        layout.addWidget(self.track)
        self.marker = QFrame(self.track.viewport())
        self.marker.setObjectName('insertHere')
        self.marker.hide()
        self.ghost = QLabel(self.track.viewport())
        self.ghost.hide()
        self.pan = QTimer(self, interval=24)
        self.pan.timeout.connect(self._scroll)
        self.source = self.target = None
        self.chips, self.literals = [], []
        self.parts = ['']
        self._separator = '_'
        self.separator = QComboBox()
        self.separator.setAccessibleName(tr('分隔符'))
        self.separator.setEditable(True)
        self.separator.setLineEdit(ElidedLineEdit())
        self.separator.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.separator.setCompleter(None)
        self.separator.setMinimumWidth(76)
        self.separator.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.separator.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.separator.setToolTip(tr('可直接输入自定义分隔符，留空表示不分隔。'))
        for name, value in (('_', '_'), ('-', '-'), (' · ', ' · '), (tr('空格'), ' '), (tr('无'), '')):
            self.separator.addItem(name, value)
        self.separator.addItem(tr('自定义…'))
        self.separator.lineEdit().setPlaceholderText(tr('无'))
        self.separator.lineEdit().setValidator(QRegularExpressionValidator(
            QRegularExpression(r'[^{}\\/:*?"<>|\x00-\x1F\x7F-\x9F\x{200B}-\x{200F}\x{202A}-\x{202E}\x{2066}-\x{2069}\x{FEFF}]*'),
            self.separator))
        self.separator.activated.connect(self._choose_separator)
        self.separator.lineEdit().textEdited.connect(self.set_separator)
        self.manual = ElidedButton(tr('手动编辑格式'))
        self.manual.setObjectName('editPattern')
        self.manual.setMinimumWidth(110)
        self.manual.setMaximumWidth(174)
        self.manual.setAutoDefault(False)
        self.manual.setCheckable(True)
        bottom = QHBoxLayout()
        bottom.addWidget(QLabel(tr('分隔符')))
        bottom.addWidget(self.separator, 1)
        bottom.addWidget(self.manual, 1)
        layout.addLayout(bottom)
        self.error = QLabel(tr('分隔符不能包含路径符号、花括号或文件名禁用字符。'))
        self.error.setWordWrap(True)
        self.error.hide()
        layout.addWidget(self.error)
        self.separator.lineEdit().inputRejected.connect(self.error.show)
        self.separator.lineEdit().editingFinished.connect(self.error.hide)
        self.separator.lineEdit().textChanged.connect(self.separator.lineEdit().setToolTip)

    @property
    def delimiter(self):
        return self._separator

    def _choose_separator(self, index):
        value = self.separator.itemData(index)
        if value is None:
            self.separator.setEditText(self._separator)
            self.separator.setFocus()
            self.separator.lineEdit().selectAll()
        else:
            self.set_separator(value)

    def set_separator(self, text):
        self.error.hide()
        self._separator = text
        if self.separator.currentText() != text:
            self.separator.setEditText(text)
        self.separator.lineEdit().setPlaceholderText(tr('无'))
        self.separator.lineEdit().setToolTip(tr('空格') if text == ' ' else text)
        parts = self.parts[:]
        parts[2:-1:2] = [text] * max(0, len(self.chips)-1)
        if parts != self.parts:
            self._emit(parts)

    def _emit(self, parts):
        self.changed.emit(''.join('{' + v + '}' if i % 2 else v for i, v in enumerate(parts)))

    def reorder(self, order):
        parts = self.parts[:]
        parts[1::2] = [self.parts[2*i+1] for i in order]
        if parts != self.parts:
            self._emit(parts)

    def move_chip(self, source, target):
        if target is None or not 0 <= target < len(self.chips) or source == target:
            return
        order = list(range(len(self.chips)))
        order.insert(target, order.pop(source))
        self.reorder(order)
        self.chips[target].setFocus()
        self.track.ensureWidgetVisible(self.chips[target], 6, 0)

    def drag(self, chip, pos):
        if self.source is None:
            self.source = self.chips.index(chip)
            chip.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.ghost.setPixmap(chip.grab())
            self.ghost.resize(chip.size())
            self.ghost.show()
        self.pointer = pos
        view = self.track.viewport()
        if not view.rect().adjusted(-12, -12, 12, 12).contains(pos):
            self.target = None
            self.ghost.hide()
            self.marker.hide()
            self.pan.stop()
            return
        self.ghost.move(max(0, min(view.width()-chip.width(), pos.x()-chip.start.x())), chip.y())
        self.ghost.show()
        x = self.strip.mapFrom(view, pos).x()
        self.target = sum(c.geometry().center().x() < x for c in self.chips if c is not chip)
        dest = self.chips[self.target]
        at = dest.mapTo(view, QPoint()).x() + (dest.width() if self.target > self.source else -2)
        self.marker.setGeometry(at, 1, 3, chip.height())
        self.marker.setVisible(self.source != self.target)
        self.marker.raise_()
        self.direction = -1 if pos.x() < 18 else 1 if pos.x() > view.width()-18 else 0
        if self.direction and not self.pan.isActive():
            self.pan.start()
        elif not self.direction:
            self.pan.stop()

    def _scroll(self):
        bar = self.track.horizontalScrollBar()
        old = bar.value()
        bar.setValue(old+self.direction*12)
        if bar.value() == old:
            self.pan.stop()
        else:
            self.drag(self.chips[self.source], self.pointer)

    def finish(self, commit):
        self.pan.stop()
        self.marker.hide()
        self.ghost.hide()
        source, target = self.source, self.target
        self.source = self.target = None
        if source is not None:
            self.chips[source].setDown(False)
            self.chips[source].setCursor(Qt.CursorShape.OpenHandCursor)
            if commit:
                self.move_chip(source, target)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._size_track()

    def _size_track(self):
        extra = self.track.horizontalScrollBar().sizeHint().height() if self.strip.width() > self.track.width() else 0
        self.track.setFixedHeight(self.strip.height()+extra)

    def display(self, pattern, blank=False, reset=False):
        parts = TOKEN.split(pattern) if not blank else ['']
        keys = parts[1::2]
        separators = set(parts[2:-1:2])
        if reset:
            self._separator = '_'
        if len(separators) == 1:
            self._separator = next(iter(separators))
        mixed = len(separators) > 1
        text = '' if mixed else self._separator
        if self.separator.currentText() != text:
            self.separator.setEditText(text)
        self.separator.lineEdit().setPlaceholderText(tr('混合') if mixed else tr('无'))
        self.track.setVisible(bool(keys))
        self.guide.setVisible(len(keys) > 1)
        if parts == self.parts:
            return
        self.finish(False)
        if len(keys) != len(self.chips):
            while self.row.count():
                w = self.row.takeAt(0).widget()
                w.hide()
                w.deleteLater()
            self.chips, self.literals = [], []
            for i in range(len(parts)):
                if i % 2:
                    w = _Chip(self)
                    self.chips.append(w)
                else:
                    w = QLabel(self.strip)
                    w.setTextFormat(Qt.TextFormat.PlainText)
                    self.literals.append(w)
                self.row.addWidget(w)
        for chip, key in zip(self.chips, keys):
            chip.set_key(key)
        for label, value in zip(self.literals, parts[::2]):
            label.setText(label.fontMetrics().elidedText(value, Qt.TextElideMode.ElideRight, 72))
            label.setToolTip(value)
            label.setVisible(bool(value))
        self.parts = parts
        self.row.activate()
        self.strip.resize(self.row.sizeHint())
        self._size_track()
