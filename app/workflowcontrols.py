"""Small Qt controls shared by the native workflow window and review dialogs."""
from html import escape

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout

from app.icons import toolbar_icon
from app.pagetoolsui import ElidedButton, ElidedComboBox, ElidedLineEdit
from app.themes import scaled_font_pixels


def label(text, role=''):
    from app.ui import ElidedTitleLabel
    w = ElidedTitleLabel()
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setFullText(str(text))
    w.setToolTip('<qt>' + escape(str(text)) + '</qt>')
    if role:
        w.setObjectName(role)
    return w


def note(text):
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setObjectName('flowNote')
    w.setWordWrap(True)
    w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return w


def button(text, callback, icon=None, *, enabled=True):
    if icon:
        w = QPushButton()
        w.setAutoDefault(False)
        w.setAccessibleName(text)
        w.setToolTip(text)
        w.setIcon(toolbar_icon(icon, size=18))
        w.setIconSize(QSize(18, 18))
        w.setObjectName('flowIcon')
        w.setFixedSize(28, 28)
    else:
        w = ElidedButton(text)
        w.setFixedHeight(control_height())
    w.setCursor(Qt.CursorShape.PointingHandCursor)
    w.setEnabled(enabled)
    w.clicked.connect(lambda: callback())
    return w


def control_height():
    return max(34, scaled_font_pixels(19) + 14)


def line(text, name):
    w = ElidedLineEdit(str(text))
    w.setAccessibleName(name)
    w.setToolTip('<qt>' + escape(str(text)) + '</qt>')
    w.textChanged.connect(lambda value: w.setToolTip('<qt>' + escape(value) + '</qt>'))
    w.setFixedHeight(control_height())
    w.setMinimumWidth(42)
    w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    return w


def combo(name, options, value, callback):
    w = ElidedComboBox()
    w.setAccessibleName(name)
    w.setFixedHeight(control_height())
    w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    w.setMinimumWidth(48)
    for key, title in options.items():
        w.addItem(title, key)
    w.setCurrentIndex(w.findData(value))
    w.activated.connect(lambda: callback(w.currentData()))
    return w


def row(*items):
    layout = QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    for item in items:
        if item is None:
            layout.addStretch()
        elif isinstance(item, tuple):
            layout.addWidget(*item)
        else:
            layout.addWidget(item)
    return layout


def stack(parent, margin=0, gap=6):
    layout = QVBoxLayout(parent)
    layout.setContentsMargins(margin, margin, margin, margin)
    layout.setSpacing(gap)
    return layout


def panel():
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    return area


def replace_panel(area, widget, reset=False):
    bar = area.verticalScrollBar()
    pos = 0 if reset else bar.value()
    old = area.takeWidget()
    if old is not None:
        old.hide()
        old.deleteLater()
    area.setWidget(widget)
    widget.show()
    bar.setValue(pos)
