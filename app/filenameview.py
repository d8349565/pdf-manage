"""Read-only file names with selectable, soft-wrapped text."""
from html import escape

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QTextOption
from PyQt6.QtWidgets import QFrame, QPlainTextEdit, QSizePolicy

from app.i18n import tr


class FileNameView(QPlainTextEdit):
    """Selectable original text with soft wrapping, including unbroken identifiers."""
    def __init__(self, *, reserve=1, limit=5, stable=False):
        super().__init__()
        self.reserve, self.limit, self.stable = reserve, limit, stable
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setObjectName('fileNameView')
        self.setAccessibleName(tr('文件名'))
        self.setReadOnly(True)
        self.setTabChangesFocus(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)
        self.setMinimumWidth(45)
        self.setFixedHeight(self.fontMetrics().height()*reserve+6)

    def fullText(self):
        return self.toPlainText()

    def setFullText(self, name):
        if self.toPlainText() == name:
            return
        self.setPlainText(name)
        self.setAccessibleDescription(name)
        self.setToolTip('<qt>' + escape(name) + '</qt>')
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        # Use the actual QTextDocument layout, not a character count. A long
        # name may soft-wrap differently at each font/DPI and in each script.
        doc = self.document()
        doc.documentLayout().documentSize()
        rows = max(1, doc.lineCount())
        line = max(self.fontMetrics().height(), self.fontMetrics().lineSpacing())
        target = min(max(rows, self.reserve), self.limit) * (line + 2) + 5
        if self.stable:
            # A progress window should not jump between files in a batch.
            target = max(target, self.minimumHeight())
        if target != self.minimumHeight():
            self.setFixedHeight(target)
