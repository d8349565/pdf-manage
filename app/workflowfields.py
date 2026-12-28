"""Workflow-only region picker. Keep the marked text visible while choosing its field."""
from html import escape

from PyQt6.QtCore import QEvent, QPoint, QRect, QSize, Qt
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                             QVBoxLayout, QWidget)

from app.i18n import tr
from app.icons import toolbar_icon
from app.themes import scaled_font_pixels, set_theme_style
from app.workflow import valid_field_key
from app.workflowcontrols import label, line, note, row, stack


def popup_position(anchor, size, bounds):
    """All coordinates are device-independent, including negative monitor origins."""
    gap = 9
    w, h = size.width(), size.height()
    x = min(max(anchor.left(), bounds.left()), bounds.right()+1-w)
    y = min(max(anchor.top()-12, bounds.top()), bounds.bottom()+1-h)
    for point in (QPoint(anchor.right()+gap, y), QPoint(anchor.left()-w-gap, y),
                  QPoint(x, anchor.bottom()+gap), QPoint(x, anchor.top()-h-gap)):
        if bounds.contains(QRect(point, size)):
            return point
    return QPoint(x, y)


def _action(text, slot):
    action = QPushButton(text)
    action.setAutoDefault(False)
    action.setAccessibleName(text)
    action.setCursor(Qt.CursorShape.PointingHandCursor)
    action.clicked.connect(slot)
    return action


class _FieldChoice(QPushButton):
    def __init__(self, key, icon, existing, value):
        super().__init__()
        self.setObjectName('fieldChoice')
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        caption = tr('改用此框') if existing else tr('添加')
        self.setAccessibleName(key + ' · ' + caption)
        self.setAccessibleDescription(value)
        self.setMinimumHeight(max(42, self.fontMetrics().height()+20))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        content = QHBoxLayout(self)
        content.setSpacing(9)
        content.setContentsMargins(10, 4, 10, 4)
        mark = QLabel()
        side = scaled_font_pixels(18)
        mark.setPixmap(toolbar_icon(icon, size=side).pixmap(QSize(side, side), self.devicePixelRatioF()))
        title = QLabel(key)
        title.setTextFormat(Qt.TextFormat.PlainText)
        suffix = QLabel(caption)
        suffix.setObjectName('fieldVerb')
        for widget in (mark, title, label(value, 'fieldValue'), suffix):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            content.addWidget(widget, 1 if widget.objectName() == 'fieldValue' else 0)
        if value:
            self.setToolTip('<qt>' + escape(value) + '</qt>')

    def sizeHint(self):
        return self.layout().sizeHint().expandedTo(QSize(0, self.minimumHeight()))


class FieldPicker(QDialog):
    def __init__(self, parent, anchor, keys, values):
        # A Qt popup grabs keys while Windows keeps the IME focus on its owner.
        # Use a real, activating dialog owned by the visible selection studio.
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setObjectName('fieldPicker')
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle(tr('选择识别字段'))
        self.keys, self.anchor = keys, anchor
        self.choice = None
        screen = QGuiApplication.screenAt(anchor.center()) or parent.screen()
        self.bounds = screen.availableGeometry().adjusted(8, 8, -8, -8)
        panel = QFrame()
        panel.setObjectName('fieldPanel')
        stack(self, 0, 0).addWidget(panel)
        layout = stack(panel, 12, 6)
        title = QLabel(self.windowTitle())
        title.setObjectName('pickerHeading')
        close = _action('', self.reject)
        close.setAccessibleName(tr('取消'))
        close.setToolTip(tr('取消') + ' (Esc)')
        close.setObjectName('dismissField')
        close.setIcon(toolbar_icon('x', size=16))
        layout.addLayout(row((title, 1), close))

        self.choices = QWidget()
        self.choices.setObjectName('fieldLayout')
        options = stack(self.choices, 0, 3)
        layout.addWidget(self.choices)
        self.buttons = []
        fields = (('日期', tr('日期'), 'date', 'field-date'), ('单位', tr('单位'), 'entity', 'field-entity'),
                  ('编号', tr('编号'), 'identifier', 'field-id'))
        for original, translated, kind, icon in fields:
            key = original if original in keys and translated not in keys else translated
            button = _FieldChoice(key, icon, key in keys, values.get(key, ''))
            button.clicked.connect(lambda _, k=key, v=kind: self._select(k, v))
            options.addWidget(button)
            self.buttons.append(button)

        divider = QFrame()
        divider.setObjectName('fieldDivider')
        divider.setFixedHeight(1)
        options.addSpacing(5)
        options.addWidget(divider)
        options.addSpacing(6)
        custom = QLabel(tr('自定义字段'))
        custom.setObjectName('customLabel')
        self.name = line('', custom.text())
        self._preediting = False
        self.name.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self.name.setInputMethodHints(Qt.InputMethodHint.ImhNone)
        self.name.installEventFilter(self)
        custom.setBuddy(self.name)
        self.name.setPlaceholderText(tr('例如：项目名称'))
        self.name.returnPressed.connect(self._create)
        self.name.textChanged.connect(self._clear_error)
        self.add = _action(tr('添加'), self._create)
        self.add.setProperty('primary', True)
        height = max(36, self.name.fontMetrics().height()+15)
        for w in (self.add, self.name):
            w.setFixedHeight(height)
        options.addWidget(custom)
        options.addSpacing(3)
        options.addLayout(row((self.name, 1), self.add))
        self.error = note('')
        self.error.setObjectName('fieldError')
        self.error.hide()
        options.addWidget(self.error)

        self.confirmation = QWidget()
        self.confirmation.setObjectName('fieldLayout')
        replace = stack(self.confirmation, 3, 14)
        self.explain = note('')
        replace.addWidget(self.explain)
        self.back = _action(tr('返回'), self._back)
        self.confirm = _action(tr('确认更换'), self.accept)
        self.confirm.setProperty('primary', True)
        replace.addLayout(row(self.back, None, self.confirm))
        self.confirmation.hide()
        layout.addWidget(self.confirmation)
        set_theme_style(self, '''
            QDialog#fieldPicker, QWidget#fieldLayout { background: transparent; }
            QFrame#fieldPanel QLineEdit { placeholder-text-color: #4D6B67; }
            QFrame#fieldPanel { background: #FFFFFF; border: 1px solid #99B2AC; border-radius: 12px; }
            QFrame#fieldPanel QLabel { background: transparent; padding: 0; border: none; color: #134E4A; }
            QFrame#fieldPanel QLabel#pickerHeading { font-weight: 600; font-size: 15px; padding-left: 5px; }
            QFrame#fieldPanel QLabel#fieldValue { color: #4D6B67; }
            QFrame#fieldPanel QLabel#fieldVerb { color: #0F766E; font-weight: 600; }
            QFrame#fieldPanel QLabel#customLabel { font-weight: 600; }
            QFrame#fieldPanel QLabel#fieldError { color: #B91C1C; }
            QFrame#fieldDivider { background: #D7E8E4; }
            QDialog#fieldPicker QPushButton#fieldChoice, QDialog#fieldPicker QPushButton#dismissField {
                background: transparent; border: 1px solid transparent; border-radius: 7px; padding: 0; }
            QDialog#fieldPicker QPushButton#fieldChoice { min-height: 40px; }
            QDialog#fieldPicker QPushButton#dismissField { min-height: 28px; max-height: 28px; min-width: 28px; max-width: 28px; }
            QDialog#fieldPicker QPushButton#fieldChoice:hover, QDialog#fieldPicker QPushButton#dismissField:hover {
                background: #F0FDFA; }
            QDialog#fieldPicker QPushButton#fieldChoice:focus, QDialog#fieldPicker QPushButton#dismissField:focus {
                border-color: #0F766E; background: #F0FDFA; }
            QDialog#fieldPicker QPushButton#fieldChoice:pressed { background: #CCFBF1; }
        ''')
        self.ensurePolished()
        self.setFixedWidth(min(self.bounds.width(), max(316, scaled_font_pixels(306),
                               self.minimumSizeHint().width()+4)))
        self._place()
        self.name.setFocus(Qt.FocusReason.OtherFocusReason)

    def eventFilter(self, obj, event):
        if obj is getattr(self, 'name', None):
            if event.type() == QEvent.Type.InputMethod:
                self._preediting = bool(event.preeditString())
            elif self._preediting and event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
                # Native candidate handling happens before Qt dispatch. Do not
                # reinterpret its remaining keys as navigation, submit or cancel.
                if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape,
                                   Qt.Key.Key_Up, Qt.Key.Key_Down):
                    event.accept()
                    return True
            elif event.type() == QEvent.Type.FocusIn:
                QGuiApplication.inputMethod().update(Qt.InputMethodQuery.ImEnabled |
                                                      Qt.InputMethodQuery.ImCursorRectangle)
        return super().eventFilter(obj, event)

    def _place(self):
        self.layout().activate()
        self.adjustSize()
        self.move(popup_position(self.anchor, self.size(), self.bounds))

    def _select(self, key, kind):
        if key not in self.keys:
            self.choice = (key, kind)
            self.accept()
            return
        self.choice = (key, 'replace')
        self.explain.setText(tr('用这个框替换「{p0}」原来的识别方式和区域？文件名顺序不变，可撤销。', p0=key))
        self.choices.hide()
        self.confirmation.show()
        self._place()
        self.back.setFocus()

    def _back(self):
        self.choice = None
        self.confirmation.hide()
        self.choices.show()
        self._place()
        self.name.setFocus()

    def _clear_error(self):
        if self.error.isVisible():
            self.error.hide()
            self._place()

    def _create(self):
        if self._preediting:
            QGuiApplication.inputMethod().commit()
            if self._preediting:
                self.name.setFocus()
                return
        key = self.name.text().strip()
        if key in self.keys or not valid_field_key(key):
            self.error.setText(tr('名称重复、无效或已被系统占用，请换一个名称。') if key
                               else tr('请输入字段名称。'))
            self.error.show()
            self.name.setFocus()
            self.name.selectAll()
            self._place()
            return
        self.choice = (key, 'value')
        self.accept()

    def mousePressEvent(self, event):
        if not self.rect().contains(event.position().toPoint()):
            self.reject()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
        elif event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self.choices.isVisible():
            targets = [*self.buttons, self.name]
            i = targets.index(self.focusWidget()) if self.focusWidget() in targets else -1
            targets[(i + (1 if event.key() == Qt.Key.Key_Down else -1)) % len(targets)].setFocus()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and isinstance(self.focusWidget(), QPushButton):
            self.focusWidget().click()
        else:
            super().keyPressEvent(event)
