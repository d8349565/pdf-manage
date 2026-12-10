"""Balloon tool: numbered bubbles with optional leader lines on the reader canvas.

Mirrors the standalone balloon tool's interaction model: click to drop a
balloon, or click twice to place one with a leader (target first, bubble
second). Balloons are ordinary page annotations, so they undo, save and print
through the existing workspace pipeline.
"""
from __future__ import annotations

from app.i18n import tr, mark_text
from app.themes import current_theme, set_theme_style, theme_manager

import math
import time
import uuid

from PyQt6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import (QBrush, QColor, QConicalGradient, QCursor, QFont, QFontMetricsF, QIcon,
                         QKeySequence, QPainter, QPen, QPixmap, QShortcut)
from PyQt6.QtWidgets import (QApplication, QCheckBox, QColorDialog, QComboBox, QDialog,
                             QDialogButtonBox, QDoubleSpinBox, QFormLayout, QFrame,
                             QGraphicsObject, QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton,
                             QLineEdit, QSpinBox, QTableWidget, QTableWidgetItem,
                             QToolButton, QVBoxLayout, QWidget, QWidgetAction)

from app import balloons
from app.workspace import PageEdit

LEADER_LABELS = tuple((kind, label) for kind, label in (
    ("straight", mark_text("直线")),
    ("dot", mark_text("圆点")),
    ("arrow", mark_text("箭头")),
    ("elbow", mark_text("折弯线")),
    ("elbow-arrow", mark_text("箭头折弯")),
) if kind in balloons.BALLOON_LEADER_STYLES)
SHAPE_LABELS = (
    ("circle-filled", mark_text("实心")),
    ("circle-ring", mark_text("实心+圆环")),
    ("circle-hollow", mark_text("空心")),
    ("circle-plain", mark_text("纯文本")),
    ("square", mark_text("方块形")),
    ("pin", mark_text("图钉")),
)
# Opening the tool starts on a solid circle in the first preset red, so the
# badge, the checked style icon and the ghost on the canvas all agree.
DEFAULT_STYLE_KEY = 'circle-filled'
PRESET_SWATCHES = ("#E74C3C", "#E67E22", "#F1C40F", "#2ECC71",
                   "#3498DB", "#111111", "#FFFFFF")
FORMAT_LABELS = (
    ("arabic-dot", mark_text("1-2-3")),
    ("roman-upper", mark_text("I.II.III")),
    ("roman-lower", mark_text("i.ii.iii")),
    ("letter-upper", mark_text("A.B.C")),
    ("letter-lower", mark_text("a.b.c")),
)
# Legacy formats that older PDFs may still carry. They are no longer offered
# in the toolbar (the bare "1" and "—·—·—" samples had no recognisable name),
# but they must stay readable and round-trip unchanged. The labels are
# resolved through tr() at runtime rather than registered as new catalogue
# keys, so they only appear when editing such an old balloon.
LEGACY_FORMAT_LABELS = {
    "arabic": "原有格式（纯数字）",
    "dash": "原有格式（破折号）",
}


def _surface_qss():
    """Stylesheet derived from the live UI theme for every balloon surface.

    The settings row is docked inside the review toolbar's main row (flat,
    transparent, no nested rounded frame), while the hover palette keeps its
    own small floating panel. All of them share one palette, so nothing
    renders with a hard-coded black or a default white panel, and a theme
    switch recolours them together.
    """
    c = current_theme().colors
    return f"""
    QFrame#balloonBar {{
        background: transparent;
        border: none;
        border-left: 1px solid {c['border']};
        border-radius: 0;
    }}
    QFrame#balloonPopup {{
        background: {c['surface']};
        border: 1px solid {c['border']};
        border-radius: 10px;
    }}
    QFrame#balloonExtras {{ background: transparent; border: none; }}
    QLabel#balloonCaption {{ color: {c['muted']}; font-size: 12px; background: transparent; }}
    QComboBox, QSpinBox {{
        background: {c['subtle']};
        color: {c['text']};
        border: 1px solid {c['border']};
        border-radius: 6px;
        min-height: 24px;
        padding: 0 6px;
        font-size: 12px;
    }}
    QComboBox:disabled, QSpinBox:disabled {{
        background: {c['surface']};
        color: {c['muted']};
        border-color: {c['border']};
    }}
    QComboBox::drop-down {{ border: none; width: 14px; }}
    QComboBox QAbstractItemView {{
        background: {c['surface']};
        color: {c['text']};
        border: 1px solid {c['border']};
        selection-background-color: {c['hover']};
        selection-color: {c['accent']};
    }}
    QSpinBox::up-button, QSpinBox::down-button {{ width: 0; border: none; }}
    QPushButton {{
        background: {c['subtle']};
        color: {c['text']};
        border: 1px solid {c['border']};
        border-radius: 6px;
        min-height: 24px;
        padding: 0 8px;
        font-size: 12px;
    }}
    QPushButton:hover {{ background: {c['hover']}; }}
    QPushButton:checked {{
        background: {c['accent']};
        color: {c['on_accent']};
        border-color: {c['accent']};
    }}
    QToolButton {{
        background: transparent;
        color: {c['text']};
        border: none;
        padding: 0;
        min-width: 0;
        min-height: 0;
    }}
    """


def _menu_qss():
    """QMenu styling, including the QWidgetAction-based number editor."""
    c = current_theme().colors
    return f"""
    QMenu {{
        background: {c['surface']};
        color: {c['text']};
        border: 1px solid {c['border']};
        border-radius: 8px;
        padding: 4px;
        font-size: 13px;
    }}
    QMenu::item {{ padding: 6px 14px; border-radius: 4px; }}
    QMenu::item:selected {{ background: {c['hover']}; color: {c['accent']}; }}
    QMenu QToolButton#balloonStyleChoice {{
        background: transparent;
        border: 1px solid transparent;
        border-radius: 6px;
        padding: 0;
        min-width: 0;
        min-height: 0;
    }}
    QMenu QToolButton#balloonStyleChoice:hover {{
        background: {c['hover']}; border-color: {c['border']};
    }}
    QMenu QToolButton#balloonStyleChoice:checked {{
        background: {c['hover']}; border-color: {c['accent']};
    }}
    QMenu QSpinBox {{
        background: {c['subtle']};
        color: {c['text']};
        border: 1px solid {c['border']};
        border-radius: 6px;
        min-height: 26px;
        padding: 0 8px;
        font-size: 13px;
    }}
    """


class _SwatchButton(QToolButton):
    """Round colour chip; the current one carries a soft theme-tinted ring."""

    def __init__(self, color, parent=None):
        super().__init__(parent)
        self.setObjectName('balloonColorButton')
        self.setFixedSize(24, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setCheckable(True)
        # Widget-scoped (no #id): the button is renamed to balloonStartBadge
        # when reused as the start-number badge, and the app's global
        # "QToolButton { min-width: 40px; min-height: 40px }" must not win.
        self.setStyleSheet(
            "QToolButton { border: none; background: transparent; "
            "padding: 0; min-width: 0; min-height: 0; }")
        self._color = QColor(color)
        self.on_hover = None
        self._draw_icon()

    def set_color(self, color):
        self._color = QColor(color)
        self._draw_icon()

    def enterEvent(self, event):
        super().enterEvent(event)
        if self.on_hover is not None:
            self.on_hover()

    def _draw_icon(self):
        pixmap = QPixmap(52, 52)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.isChecked():
            ring = QConicalGradient(QPointF(26, 26), 0)
            for position, shade in ((0, '#FF3B30'), (.16, '#FF9500'), (.33, '#FFCC00'),
                                    (.5, '#34C759'), (.66, '#007AFF'), (.83, '#AF52DE'),
                                    (1, '#FF3B30')):
                ring.setColorAt(position, QColor(shade))
            painter.setPen(QPen(QBrush(ring), 4))
            painter.drawEllipse(2, 2, 48, 48)
        elif self._color.lightness() > 200:
            painter.setPen(QPen(QColor('#777777'), 2))
            painter.drawEllipse(5, 5, 42, 42)
        painter.setPen(QPen(self._color, 1))
        painter.setBrush(QBrush(self._color))
        painter.drawEllipse(7, 7, 38, 38)
        painter.end()
        icon = QIcon(pixmap)
        self.setIcon(icon)
        self.setIconSize(pixmap.size() / 2)


class _CustomColorButton(QToolButton):
    """First chip in the palette: a rainbow dial opening the native picker."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('balloonCustomColorButton')
        self.setFixedSize(24, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setCheckable(False)
        self.setStyleSheet(
            "QToolButton { border: none; background: transparent; "
            "padding: 0; min-width: 0; min-height: 0; }")
        self.setAccessibleName(tr('自定义颜色'))
        self.setToolTip(tr('自定义颜色（打开系统取色器）'))
        self._draw_icon()

    def _draw_icon(self):
        pixmap = QPixmap(52, 52)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        ring = QConicalGradient(QPointF(26, 26), 0)
        for position, shade in ((0, '#FF3B30'), (.16, '#FF9500'), (.33, '#FFCC00'),
                                (.5, '#34C759'), (.66, '#007AFF'), (.83, '#AF52DE'),
                                (1, '#FF3B30')):
            ring.setColorAt(position, QColor(shade))
        painter.setPen(QPen(QBrush(ring), 6))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(6, 6, 40, 40)
        painter.setPen(QPen(QBrush(ring), 5, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap))
        painter.drawLine(19, 26, 33, 26)
        painter.drawLine(26, 19, 26, 33)
        painter.end()
        self.setIcon(QIcon(pixmap))
        self.setIconSize(pixmap.size() / 2)


STYLE_CHOICE_SIZE = 40


class _StyleButton(QToolButton):
    """Icon-only shape selector; its choices sit in one horizontal row."""

    def __init__(self, parent=None, style=DEFAULT_STYLE_KEY):
        super().__init__(parent)
        self.setObjectName('balloonStyleButton')
        self.setFixedSize(30, 30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setStyleSheet("QToolButton { border: none; background: transparent; "
                           "padding: 0; min-width: 0; min-height: 0; border-radius: 15px; }")
        self.menu = QMenu(self)
        # A non-Popup floating window: QMenu.popup() would grab the mouse and
        # swallow the click that is meant to open the start-number editor. As
        # a plain tool window it also lets Leave events reach both surfaces.
        self.menu.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.menu.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        # One widget action holds a horizontal strip of icon buttons, so the
        # picker carries no Chinese labels and reads left-to-right.
        self.choice_widget = QWidget(self.menu)
        self.choice_layout = QHBoxLayout(self.choice_widget)
        self.choice_layout.setContentsMargins(2, 2, 2, 2)
        self.choice_layout.setSpacing(3)
        self.choice_action = QWidgetAction(self.menu)
        self.choice_action.setDefaultWidget(self.choice_widget)
        self.menu.addAction(self.choice_action)
        self.choices = []
        self.style = style
        # Preview ink mirrors the colour chosen for the next balloon, so the
        # badge and every icon in the strip show the colour that will be used.
        self.ink = QColor(PRESET_SWATCHES[0])
        self.number = 1
        self.number_format = 'arabic-dot'
        self.sub_number = None
        self.on_change = None
        self.on_hover = None

    def add_choice(self, kind, label):
        button = QToolButton(self.choice_widget)
        button.setObjectName('balloonStyleChoice')
        button.setFixedSize(STYLE_CHOICE_SIZE, STYLE_CHOICE_SIZE)
        button.setIconSize(QSize(STYLE_CHOICE_SIZE, STYLE_CHOICE_SIZE))
        button.setIcon(QIcon(self._preview(kind, STYLE_CHOICE_SIZE)))
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        # The descriptive Chinese name is a tooltip only; the row is icon-only.
        button.setToolTip(tr(label))
        button.setAccessibleName(tr(label))
        button.clicked.connect(lambda checked=False, value=kind: self.choose(value))
        self.choice_layout.addWidget(button)
        self.choices.append((kind, button))
        self._sync_checked()

    def enterEvent(self, event):
        super().enterEvent(event)
        if self.choices and self.on_hover is not None:
            self.on_hover()

    def mousePressEvent(self, event):
        # The badge also opens the start-number editor on click; close the
        # style strip first so the two surfaces never overlap.
        self.menu.hide()
        super().mousePressEvent(event)

    def choose(self, kind):
        self.style = kind
        self.menu.hide()
        self.refresh()
        if self.on_change:
            self.on_change(kind)

    def _sync_checked(self):
        for kind, button in self.choices:
            button.setChecked(kind == self.style)

    def _refresh_choice_icons(self):
        for kind, button in self.choices:
            button.setIcon(QIcon(self._preview(kind, STYLE_CHOICE_SIZE)))

    def set_number(self, number):
        self.number = int(number)
        self.refresh()

    def set_format(self, number_format):
        # The label format is part of the preview: A / a / I / i must show up
        # in the badge and in all five style icons, not just a plain digit.
        self.number_format = number_format
        self.refresh()

    def set_sub_number(self, sub_number):
        self.sub_number = sub_number
        self.refresh()

    def set_color(self, color):
        # Follow the marker ink: filled shapes, outlines and plain numbers all
        # switch to the colour just picked for the next balloon.
        self.ink = QColor(color)
        self.refresh()

    def apply_theme(self):
        # Only the hairline outline is theme-derived; the ink stays the user's
        # chosen colour, so a theme switch must not repaint the icons grey.
        self.refresh()

    def refresh(self):
        self.setIcon(QIcon(self._preview(self.style, 30)))
        self.setToolTip(tr('球标样式：') + tr(dict(SHAPE_LABELS).get(self.style, '')) +
                        tr('（悬停切换）'))
        self._sync_checked()
        self._refresh_choice_icons()

    def _preview(self, style, size):
        scale = 2
        pixmap = QPixmap(size * scale, size * scale)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        palette = current_theme().colors
        unit = size * scale
        centre = unit / 2
        radius = unit * 0.30
        ink = QColor(self.ink)
        filled = style in ('circle-filled', 'circle-ring', 'square', 'pin')
        if filled:
            painter.setBrush(QBrush(ink))
            # A hairline theme border keeps pale inks (white / yellow) visible
            # against a light menu surface; the fill itself is the chosen ink.
            painter.setPen(QPen(QColor(palette['border']), 1))
        else:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ink, 2))
        if style == 'circle-plain':
            pass
        elif style == 'square':
            painter.drawRoundedRect(QRectF(centre - radius, centre - radius,
                                           radius * 2, radius * 2),
                                    radius * 0.22, radius * 0.22)
        else:
            if style == 'pin':
                painter.drawPolygon([QPointF(centre - radius / 2, centre + radius / 2),
                                     QPointF(centre, unit - 2),
                                     QPointF(centre + radius / 2, centre + radius / 2)])
            painter.drawEllipse(QRectF(centre - radius, centre - radius,
                                       radius * 2, radius * 2))
        if style == 'circle-ring':
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor('#111111'), 2))
            outer = radius + 4
            painter.drawEllipse(QRectF(centre - outer, centre - outer,
                                       outer * 2, outer * 2))
        # Match draw_balloon(): a filled bubble gets a contrasting label,
        # hollow and plain-text styles draw the number in the chosen ink.
        if filled:
            text_ink = QColor.fromRgbF(*balloons.contrast_color(
                tuple(ink.getRgbF()[:3])))
        else:
            text_ink = ink
        painter.setPen(QPen(text_ink, 1))
        text = balloons.display_text(self.number, self.sub_number,
                                     self.number_format)
        font = QFont('Arial')
        font.setBold(True)
        font.setPixelSize(int(radius * 1.25))
        # Roman, letter and sub-number labels are longer than a single digit;
        # shrink the type so the whole label stays inside the shape.
        metrics = QFontMetricsF(font)
        available = radius * 2 * 0.86
        width = metrics.horizontalAdvance(text)
        if width > available > 0:
            font.setPixelSize(max(6, int(font.pixelSize() * available / width)))
        painter.setFont(font)
        painter.drawText(QRectF(centre - radius, centre - radius,
                                radius * 2, radius * 2), Qt.AlignmentFlag.AlignCenter,
                         text)
        painter.end()
        return pixmap


class _StartNumberControl(QFrame):
    """PixPin-style number badge with a stacked up/down stepper."""

    def __init__(self, spin, style_button=None, parent=None):
        super().__init__(parent)
        self.setObjectName('balloonStartControl')
        self.spin = spin
        self.on_editor_open = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.badge = style_button or QToolButton(self)
        self.badge.setObjectName('balloonStartBadge')
        self.badge.setFixedSize(30, 30)
        self.badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.badge.setToolTip(tr('悬停切换球标样式；点击设置起始编号'))
        self.badge.setAccessibleName(tr('起始编号'))
        if style_button is None:
            self.badge.clicked.connect(self._show_editor)
        layout.addWidget(self.badge)
        if style_button is not None:
            # The style button's menu already opens on hover and click; reuse
            # its click signal for the numeric editor as well.
            self.badge.clicked.connect(self._show_editor)

        arrows = QFrame(self)
        arrows.setFixedWidth(14)
        arrows.setStyleSheet('QFrame { background: transparent; border: none; }')
        self.arrows = arrows
        arrow_layout = QVBoxLayout(arrows)
        arrow_layout.setContentsMargins(0, 0, 0, 0)
        arrow_layout.setSpacing(0)
        self.up = QToolButton(arrows)
        self.down = QToolButton(arrows)
        for button, glyph, step in ((self.up, '▲', 1), (self.down, '▼', -1)):
            button.setText(glyph)
            button.setFixedSize(14, 15)
            button.clicked.connect(lambda checked=False, delta=step: self.spin.stepBy(delta))
            arrow_layout.addWidget(button)
        layout.addWidget(arrows)

        self.menu = QMenu(self)
        editor = QWidgetAction(self.menu)
        editor.setDefaultWidget(spin)
        self.menu.addAction(editor)
        spin.valueChanged.connect(self.refresh)
        self.apply_theme()
        self.refresh()

    def apply_theme(self):
        """Recolour the stepper and the popup editor for the active UI theme."""
        c = current_theme().colors
        for button in (self.up, self.down):
            button.setStyleSheet('border: none; padding: 0; font-size: 7px; '
                                 'min-width: 0; min-height: 0; '
                                 f"color: {c['muted']}; background: transparent;")

    def _show_editor(self):
        """Open the numeric editor ABOVE the badge.

        The style strip is a hover surface below the badge, so putting the
        click editor above it keeps the two from ever occupying one space.
        """
        if self.on_editor_open is not None:
            self.on_editor_open()
        badge_menu = getattr(self.badge, 'menu', None)
        if badge_menu is not None and badge_menu.isVisible():
            badge_menu.hide()
        self.menu.adjustSize()
        height = self.menu.height() or self.menu.sizeHint().height()
        above = self.badge.mapToGlobal(QPoint(0, -height - 6))
        screen = QApplication.screenAt(above) or QApplication.primaryScreen()
        if screen is not None and above.y() < screen.availableGeometry().top() + 8:
            above = self.badge.mapToGlobal(QPoint(0, self.badge.height() + 6))
        self.menu.exec(above)

    def refresh(self):
        if hasattr(self.badge, 'set_number'):
            self.badge.set_number(self.spin.value())


def style_state(kind):
    """Map a toolbar style key to the persisted balloon flags."""
    return dict(
        shape=kind if kind in ('square', 'pin') else 'circle',
        filled=kind not in ('circle-hollow', 'circle-plain'),
        ring=kind == 'circle-ring', plain_number=kind == 'circle-plain')


def style_key(settings):
    """Inverse of style_state, used by the edit dialog."""
    if settings.get('plain_number'):
        return 'circle-plain'
    if settings.get('shape') in ('square', 'pin'):
        return settings['shape']
    if settings.get('ring'):
        return 'circle-ring'
    return 'circle-filled' if settings.get('filled') else 'circle-hollow'


class BalloonOverlay(QGraphicsObject):
    """Live preview of the balloon being placed or dragged."""

    def __init__(self, tools):
        super().__init__()
        self.tools = tools
        self.bounds = QRectF()
        self._dirty = QRectF()
        self.setZValue(7)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

    def boundingRect(self):
        return self.bounds

    def mark(self, rect):
        """Invalidate only the ghost's old+new area, not every page rect."""
        if rect is None or rect.isEmpty():
            self.update()
            self._dirty = QRectF()
            return
        area = self._dirty.united(rect) if not self._dirty.isEmpty() else rect
        self.update(area)
        self._dirty = QRectF(rect)

    def update_geometry(self):
        self.prepareGeometryChange()
        view = self.tools.view
        self.bounds = QRectF()
        for rect in view.page_rects:
            self.bounds = self.bounds.united(rect)
        if self.bounds.isEmpty():
            self.bounds = QRectF(0, 0, 1, 1)
        self._dirty = QRectF()
        self.update()

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self.tools.paint_preview(painter)


class BalloonDialog(QDialog):
    """Edit one balloon's number, size, colour, fill and leader style."""

    def __init__(self, parent, settings, *, title=None):
        super().__init__(parent)
        self.setWindowTitle(title or tr('编辑球标'))
        self.result_settings = None
        self.delete_requested = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        form = QFormLayout()
        form.setSpacing(8)

        self.number = QSpinBox()
        self.number.setRange(1, balloons.MAX_NUMBER)
        self.number.setValue(settings["number"])
        self.number.setAccessibleName(tr('球标编号'))
        form.addRow(tr('编号'), self.number)

        self.sub_enabled = QCheckBox(tr('子编号'))
        self.sub_enabled.setChecked(settings["sub_number"] is not None)
        self.sub_number = QSpinBox()
        self.sub_number.setRange(1, balloons.MAX_SUB_NUMBER)
        self.sub_number.setValue(settings["sub_number"] or 1)
        self.sub_number.setEnabled(self.sub_enabled.isChecked())
        self.sub_number.setAccessibleName(tr('球标子编号'))
        self.sub_enabled.toggled.connect(self.sub_number.setEnabled)
        sub_row = QHBoxLayout()
        sub_row.addWidget(self.sub_enabled)
        sub_row.addWidget(self.sub_number)
        sub_row.addStretch(1)
        form.addRow(tr('子编号'), sub_row)

        self.number_format = QComboBox()
        for kind, label in FORMAT_LABELS:
            self.number_format.addItem(tr(label), kind)
        current_format = settings["number_format"]
        if current_format in LEGACY_FORMAT_LABELS:
            # Keep an old file's format visible and selectable instead of
            # silently rewriting it to the first entry on save.
            self.number_format.addItem(tr(LEGACY_FORMAT_LABELS[current_format]), current_format)
        self.number_format.setCurrentIndex(self.number_format.findData(current_format))
        self.number_format.setAccessibleName(tr('编号格式'))
        form.addRow(tr('编号格式'), self.number_format)

        self.size = QDoubleSpinBox()
        self.size.setRange(balloons.MIN_SIZE, balloons.MAX_SIZE)
        self.size.setDecimals(1)
        self.size.setSuffix(" pt")
        self.size.setValue(settings["size"])
        self.size.setAccessibleName(tr('球标大小'))
        form.addRow(tr('大小'), self.size)

        self.color = QColor.fromRgbF(*settings["color"])
        self.color_button = QPushButton()
        self.color_button.setFixedHeight(28)
        self.color_button.setAccessibleName(tr('球标颜色'))
        self.color_button.clicked.connect(self._choose_color)
        self._refresh_color()
        form.addRow(tr('颜色'), self.color_button)
        # Expose the current colour through a small read-only menu-like API so
        # callers can inspect the palette without needing a dialog instance.
        self.swatches = [QColor(value) for value in PRESET_SWATCHES]

        self.style_combo = QComboBox()
        for kind, label in SHAPE_LABELS:
            self.style_combo.addItem(tr(label), kind)
        self.style_combo.setCurrentIndex(self.style_combo.findData(style_key(settings)))
        self.style_combo.setAccessibleName(tr('球标样式'))
        form.addRow(tr('样式'), self.style_combo)

        self.leader_style = QComboBox()
        self.leader_style.addItem(tr('无引线'), None)
        for kind, label in LEADER_LABELS:
            self.leader_style.addItem(tr(label), kind)
        index = self.leader_style.findData(settings["leader_style"])
        self.leader_style.setCurrentIndex(index if index >= 0 else 0)
        self.leader_style.setAccessibleName(tr('引线样式'))
        form.addRow(tr('引线'), self.leader_style)
        layout.addLayout(form)

        buttons = QDialogButtonBox()
        self.delete_button = buttons.addButton(tr('删除球标'), QDialogButtonBox.ButtonRole.DestructiveRole)
        buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        save = buttons.addButton(tr('保存'), QDialogButtonBox.ButtonRole.AcceptRole)
        save.setProperty("primary", True)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        self.delete_button.clicked.connect(self._delete)
        layout.addWidget(buttons)

    def _choose_color(self):
        chosen = QColorDialog.getColor(self.color, self, tr('球标颜色'))
        if chosen.isValid():
            self.color = chosen
            self._refresh_color()

    def _refresh_color(self):
        self.color_button.setText(self.color.name().upper())
        set_theme_style(self.color_button, f"QPushButton {{ background: {self.color.name()}; "
                                           f"color: {'#222222' if balloons.contrast_color(
                                               self.color.getRgbF()[:3])[0] < .5 else '#FFFFFF'}; }}")

    def _save(self):
        self.result_settings = dict(
            number=self.number.value(),
            sub_number=self.sub_number.value() if self.sub_enabled.isChecked() else None,
            number_format=self.number_format.currentData(),
            size=self.size.value(),
            color=tuple(self.color.getRgbF()[:3]),
            **style_state(self.style_combo.currentData()),
            leader_style=self.leader_style.currentData())
        self.accept()

    def _delete(self):
        self.delete_requested = True
        self.accept()


class BalloonTools(QObject):
    """Toolbar, preview overlay and mouse handling for balloon placement."""

    def __init__(self, host):
        super().__init__(host)
        self.host, self.view = host, host.preview_view
        self.active = False
        self.leader_enabled = False
        self.leader_style = 'straight'
        self.number_format = 'arabic-dot'
        self.default_size = 24.0
        self.default_color = QColor(PRESET_SWATCHES[0])
        self.default_shape = DEFAULT_STYLE_KEY
        self.special_mode = False
        self.next_number = 1
        self.next_sub_number = 1
        self.manual_start = False
        self.leader_start = None
        self.cursor = None
        self.selected = None
        self.selected_page = None
        self.selection_visible = False
        self.drag = None
        # Non-None while the pointer rests on an existing balloon. In that
        # "move" state the ghost preview for a *new* balloon stays hidden.
        self.hover_hit = None
        self.overlay = None
        self.color_popup = None
        self.advanced = None
        # One annotation-cache lookup per mouse event (instead of several) and
        # a small dirty rect for the ghost (instead of repainting every page).
        self._frame_generation = 0
        self._frame_cache = None
        # Top-level tool windows do not always deliver a reliable Leave event,
        # so both hover surfaces are closed by polling QCursor.pos() instead.
        self.style_hover_timer = QTimer(self)
        self.style_hover_timer.setInterval(120)
        self.style_hover_timer.timeout.connect(self._maybe_hide_style_menu)
        self.color_hover_timer = QTimer(self)
        self.color_hover_timer.setInterval(120)
        self.color_hover_timer.timeout.connect(self._maybe_hide_color_popup)
        self.bar = self._build_bar()
        # ESC must leave balloon mode even while a toolbar field has focus.
        # WidgetWithChildrenShortcut outranks the app's WindowShortcut ESC
        # handlers, and stays disabled whenever the tool is inactive.
        self.escape_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.host)
        self.escape_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.escape_shortcut.activated.connect(self._on_escape_shortcut)
        self.escape_shortcut.setEnabled(False)
        # Del removes the balloon the user just clicked. WidgetWithChildren
        # reaches the reader even when the canvas does not own keyboard focus.
        self.delete_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.host)
        self.delete_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.delete_shortcut.activated.connect(self._on_delete_shortcut)
        self.delete_shortcut.setEnabled(False)
        # _build_bar() styles the floating surfaces; the pill itself only
        # exists once this assignment completes, so recolour once more here.
        self._apply_theme()
        self.view.view_changed.connect(self._sync_overlay)
        # AnnotationTools owns the canvas. The remaining filters cover the
        # tool's local popup surfaces and the window-level Escape shortcut.
        for widget in self._popup_filters():
            widget.installEventFilter(self)
        self.host.installEventFilter(self)
        theme_manager().changed.connect(self._apply_theme)

    def _popup_filters(self):
        style = getattr(self, 'style_button', None)
        return [widget for widget in (self.bar, getattr(self, 'color_button', None),
                                      self.color_popup, self.advanced,
                                      self.start_control.menu, style, getattr(style, 'menu', None))
                if widget is not None]

    def _apply_theme(self, _key=None):
        """Recolour every floating balloon surface after a theme switch."""
        surface = _surface_qss()
        menu = _menu_qss()
        for widget in (getattr(self, 'bar', None), self.color_popup):
            if widget is not None:
                widget.setStyleSheet(surface)
        for popup_menu in (self.style_button.menu, self.start_control.menu, self.advanced):
            popup_menu.setStyleSheet(menu)
        self.style_button.apply_theme()
        self.start_control.apply_theme()
        self._refresh_color_button()

    # ---------------------------------------------------------------- toolbar
    def _build_bar(self):
        """Single settings row; the review toolbar owns its position.

        The frame is created parentless on purpose: ``_ensure_annotation_tools``
        docks it into ``AnnotationTools``' main tool row (the options slot after
        the ellipse/arrow group), so it is never a floating pill centred over
        the PDF canvas and never a second row under the tools.
        """
        bar = QFrame()
        bar.setObjectName('balloonBar')
        row = QHBoxLayout(bar)
        row.setContentsMargins(10, 4, 10, 4)
        row.setSpacing(5)

        self.style_button = _StyleButton(bar, self.default_shape)
        for kind, label in SHAPE_LABELS:
            self.style_button.add_choice(kind, tr(label))
        self.style_button.on_change = self._on_shape_changed
        self.style_button.on_hover = self._show_style_menu
        self.style_button.refresh()
        self.style_button.setAccessibleName(tr('球标样式'))
        self.style_button.setToolTip(tr('球标样式'))

        self.start_number = QSpinBox()
        self.start_number.setRange(1, balloons.MAX_NUMBER)
        self.start_number.setValue(1)
        self.start_number.setFixedWidth(46)
        self.start_number.setAccessibleName(tr('起始编号'))
        self.start_number.valueChanged.connect(self._on_start_number)
        self.start_number.returnPressed.connect(lambda: self._on_start_number(self.start_number.value()))
        self.start_control = _StartNumberControl(
            self.start_number, self.style_button, bar)
        self.start_control.on_editor_open = self._dismiss_hover_surfaces
        self.start_control.setStyleSheet(
            'QFrame#balloonStartControl { background: transparent; border: none; }')
        self.style_button.setIconSize(self.style_button.size())
        self.start_control.setAccessibleName(tr('起始编号'))
        row.addWidget(self.start_control)

        self.format_combo = QComboBox()
        for kind, label in FORMAT_LABELS:
            self.format_combo.addItem(tr(label), kind)
        self.format_combo.setCurrentIndex(self.format_combo.findData('arabic-dot'))
        self.format_combo.setFixedWidth(74)
        self.format_combo.setAccessibleName(tr('编号格式'))
        self.format_combo.currentIndexChanged.connect(self._on_format_changed)
        row.addWidget(self.format_combo)

        size_label = QLabel(tr('大小'))
        size_label.setObjectName('balloonCaption')
        row.addWidget(size_label)
        self.size_spin = QSpinBox()
        self.size_spin.setRange(int(balloons.MIN_SIZE), int(balloons.MAX_SIZE))
        self.size_spin.setFixedWidth(44)
        self.size_spin.setValue(int(self.default_size))
        self.size_spin.setAccessibleName(tr('球标大小'))
        self.size_spin.valueChanged.connect(self._on_size_changed)
        row.addWidget(self.size_spin)

        # One round trigger instead of seven chips strung across the pill.
        self.color_button = _SwatchButton(self.default_color, bar)
        self.color_button.setCheckable(False)
        self.color_button.setAccessibleName(tr('球标颜色'))
        self.color_button.setToolTip(tr('球标颜色（悬停选择）'))
        self.color_button.on_hover = self._show_color_popup
        self.color_button.clicked.connect(self._show_color_popup)
        row.addWidget(self.color_button)

        # Preset swatches live in a separate hover surface, never in the pill.
        # The trigger now sits in the docked review toolbar, ABOVE the canvas
        # viewport, so the palette must be a top-level tool window positioned
        # in global coordinates. A viewport child would be clipped to the
        # canvas and pinned inside it, far below the round colour button.
        self.color_popup = QFrame()
        self.color_popup.setWindowFlags(
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.color_popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.color_popup.setObjectName('balloonPopup')
        popup_layout = QHBoxLayout(self.color_popup)
        popup_layout.setContentsMargins(7, 6, 7, 6)
        popup_layout.setSpacing(5)
        self.swatches = []
        # The very first chip is the native colour picker; the seven presets
        # follow it. Keeping it out of self.swatches preserves the checked
        # swatch and the "default red" contract.
        self.custom_color_button = _CustomColorButton(self.color_popup)
        self.custom_color_button.clicked.connect(
            lambda checked=False: self._choose_color())
        popup_layout.addWidget(self.custom_color_button)
        for swatch in PRESET_SWATCHES:
            button = _SwatchButton(swatch, self.color_popup)
            button.setAccessibleName(tr('球标颜色'))
            button.setToolTip(swatch.upper())
            button.clicked.connect(lambda checked=False, value=swatch: self._choose_color(value))
            popup_layout.addWidget(button)
            self.swatches.append(button)
        self.color_popup.adjustSize()
        self.color_popup.hide()

        self.leader_toggle = QPushButton(tr('引线'))
        self.leader_toggle.setCheckable(True)
        self.leader_toggle.setToolTip(tr('开启后先点目标点、再点球标位置，生成带引线的球标'))
        self.leader_toggle.setAccessibleName(tr('引线开关'))
        self.leader_toggle.toggled.connect(self._on_leader_toggled)
        row.addWidget(self.leader_toggle)

        self.leader_combo = QComboBox()
        for kind, label in LEADER_LABELS:
            self.leader_combo.addItem(tr(label), kind)
        self.leader_combo.setFixedWidth(96)
        self.leader_combo.setAccessibleName(tr('引线样式'))
        self.leader_combo.currentIndexChanged.connect(self._on_leader_style)
        # Always visible; only the leader toggle decides whether it is usable.
        self.leader_combo.setEnabled(False)
        row.addWidget(self.leader_combo)

        self.special_toggle = QPushButton(tr('特殊编号'))
        self.special_toggle.setCheckable(True)
        self.special_toggle.setToolTip(tr('球标编号显示为 X-1、X-2…；关闭后主编号自动递增'))
        self.special_toggle.setAccessibleName(tr('特殊编号模式'))
        self.special_toggle.toggled.connect(self._on_special_toggled)
        row.addWidget(self.special_toggle)

        self.advanced_button = QToolButton(bar)
        self.advanced_button.setText(tr('高级'))
        self.advanced_button.setAccessibleName(tr('球标高级设置'))
        self.advanced_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.advanced = QMenu(self.advanced_button)
        self.renumber_action = self.advanced.addAction(tr('重新编号'), self.renumber_current_page)
        self.clear_action = self.advanced.addAction(tr('清除本页'), self.clear_current_page)
        self.advanced_button.setMenu(self.advanced)
        row.addWidget(self.advanced_button)
        # The docked row stretches to the panel width; absorb the spare space
        # at the end so the controls stay packed and left aligned instead of
        # being spread across the whole window.
        row.addStretch(1)

        self._apply_theme()
        bar.hide()
        return bar

    def _show_color_popup(self):
        if not self.active or self.color_popup is None:
            return
        # Only one surface at a time: the palette must never sit on top of the
        # style strip (below the badge) or the start-number editor (above it).
        menu = getattr(getattr(self, 'style_button', None), 'menu', None)
        if menu is not None and menu.isVisible():
            menu.hide()
        if getattr(self, 'style_hover_timer', None) is not None:
            self.style_hover_timer.stop()
        editor = getattr(getattr(self, 'start_control', None), 'menu', None)
        if editor is not None and editor.isVisible():
            editor.hide()
        self._position_popups()
        self.color_popup.show()
        self.color_popup.raise_()
        self._color_popup_opened_at = time.monotonic()
        self.color_hover_timer.start()

    def _maybe_hide_color_popup(self):
        if not self.active or self.color_popup is None or not self.color_popup.isVisible():
            # A hidden palette stops the poller too, so no timer keeps firing
            # after the tool is switched off or the window is closed.
            if getattr(self, 'color_hover_timer', None) is not None:
                self.color_hover_timer.stop()
            return
        # Grace period for the pointer to travel from the round trigger down
        # into the palette; a top-level tool window's Leave event is unreliable.
        if time.monotonic() - getattr(self, '_color_popup_opened_at', 0.0) < 0.4:
            return
        cursor = QCursor.pos()
        for widget in (self.color_button, self.color_popup):
            if widget is None:
                continue
            top_left = widget.mapToGlobal(QPoint(0, 0))
            if QRect(top_left, widget.size()).adjusted(-6, -6, 6, 6).contains(cursor):
                return
        self.color_popup.hide()
        self.color_hover_timer.stop()

    def _show_style_menu(self):
        """Open the icon strip directly below its badge.

        Anchoring in global coordinates keeps the strip under the badge even
        when the settings row is docked in the review toolbar, and clamping to
        the screen stops it from sliding off the right/bottom edge. The colour
        palette and the click editor are dismissed so no two surfaces overlap.
        """
        if not self.active or self.style_button is None:
            return
        menu = self.style_button.menu
        if menu.isVisible():
            return
        if getattr(self, 'color_popup', None) is not None and self.color_popup.isVisible():
            self.color_popup.hide()
        if getattr(self, 'color_hover_timer', None) is not None:
            self.color_hover_timer.stop()
        editor = getattr(getattr(self, 'start_control', None), 'menu', None)
        if editor is not None and editor.isVisible():
            editor.hide()
        menu.adjustSize()
        badge = self.style_button
        below = badge.mapToGlobal(QPoint(0, badge.height() + 6))
        width = menu.width() or menu.sizeHint().width()
        height = menu.height() or menu.sizeHint().height()
        screen = QApplication.screenAt(below) or QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            if below.y() + height > geo.bottom() - 8:
                below.setY(badge.mapToGlobal(QPoint(0, -height - 6)).y())
            below = QPoint(min(max(geo.left() + 8, below.x()), geo.right() - width - 8),
                           min(max(geo.top() + 8, below.y()), geo.bottom() - height - 8))
        menu.move(below)
        menu.show()
        menu.raise_()
        self._style_menu_opened_at = time.monotonic()
        self.style_hover_timer.start()

    def _maybe_hide_style_menu(self):
        """Close the strip once the pointer has left both it and its badge."""
        menu = getattr(getattr(self, 'style_button', None), 'menu', None)
        if not self.active or menu is None or not menu.isVisible():
            if getattr(self, 'style_hover_timer', None) is not None:
                self.style_hover_timer.stop()
            return
        cursor = QCursor.pos()
        badge = QRect(self.style_button.mapToGlobal(QPoint(0, 0)),
                      self.style_button.size()).adjusted(-6, -6, 6, 6)
        strip = QRect(menu.mapToGlobal(QPoint(0, 0)),
                      menu.size()).adjusted(-6, -6, 6, 6)
        if badge.contains(cursor) or strip.contains(cursor):
            return
        # A short grace period lets the pointer travel from the badge down
        # into the strip. Afterwards, anywhere else - including the other
        # toolbar buttons - closes the picker. Check the two real rectangles
        # rather than their union, which would cover half the toolbar.
        if time.monotonic() - getattr(self, '_style_menu_opened_at', 0.0) < 0.4:
            return
        menu.hide()
        self.style_hover_timer.stop()

    def _position_popups(self):
        """Anchor the palette below its trigger in GLOBAL coordinates.

        The settings row is docked in the review toolbar, which sits outside
        (above) the canvas viewport. A viewport-relative anchor would be
        clipped and pinned inside the canvas, far from the colour button, so
        the palette is a top-level tool window positioned on the screen and
        clamped to the available geometry instead.
        """
        if not self.active or self.bar is None or self.color_popup is None:
            return
        self.color_popup.adjustSize()
        width = self.color_popup.width() or self.color_popup.sizeHint().width()
        height = self.color_popup.height() or self.color_popup.sizeHint().height()
        below = self.color_button.mapToGlobal(
            QPoint(0, self.color_button.height() + 6))
        screen = QApplication.screenAt(below) or QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            if below.y() + height > geo.bottom() - 8:
                below.setY(self.color_button.mapToGlobal(QPoint(0, -height - 6)).y())
            below = QPoint(
                min(max(geo.left() + 8, below.x()), geo.right() - width - 8),
                min(max(geo.top() + 8, below.y()), geo.bottom() - height - 8))
        self.color_popup.move(below)

    # ------------------------------------------------------------- settings
    def _refresh_color_button(self):
        # The round trigger always shows the live ink; the checked state lives
        # on the swatches inside the hover palette.
        self.color_button.set_color(self.default_color)
        selected = next((button for button in self.swatches
                         if QColor(button._color.name()) == self.default_color), None)
        for button in self.swatches:
            checked = button is selected
            if button.isChecked() != checked:
                button.blockSignals(True)
                button.setChecked(checked)
                button.blockSignals(False)
            button._draw_icon()
        self.style_button.set_color(self.default_color)

    def _choose_color(self, value=None):
        chosen = QColor(value) if value is not None else QColorDialog.getColor(
            self.default_color, self.host, tr('球标颜色'))
        if chosen.isValid():
            self.default_color = chosen
            self.color_popup.hide()
            self._refresh_color_button()
            self._sync_overlay()

    def _on_shape_changed(self, kind):
        self.default_shape = kind
        self._refresh_leader_options()
        self._sync_overlay()

    def _on_start_number(self, value):
        self.next_number = value
        self.next_sub_number = 1
        self.manual_start = True
        self._sync_overlay()

    def _refresh_leader_options(self):
        pin = self.default_shape == 'pin'
        self.leader_combo.setEnabled(self.leader_enabled and not pin)
        self.leader_combo.setToolTip(tr('图钉以尖端指向目标。') if pin else tr('引线样式'))

    def _on_leader_toggled(self, checked):
        self.leader_enabled = checked
        self._refresh_leader_options()
        self.leader_start = None
        self._sync_overlay()

    def _on_leader_style(self, _index):
        self.leader_style = self.leader_combo.currentData()
        self._sync_overlay()

    def _on_special_toggled(self, checked):
        self.special_mode = checked
        if checked:
            self.next_sub_number = self._next_free_sub_number(self.next_number) or 1
        else:
            self.next_number += 1
            self.next_sub_number = 1
        self.style_button.set_sub_number(
            self.next_sub_number if checked else None)
        self._sync_overlay()

    def _on_format_changed(self, _index):
        self.number_format = self.format_combo.currentData()
        self.style_button.set_format(self.number_format)
        self._sync_overlay()

    def _on_size_changed(self, value):
        self.default_size = float(value)
        self._sync_overlay()

    # ------------------------------------------------------------ page state
    def _page_balloons(self, index):
        summary = self._frame_summary(index)
        if summary is None:
            return []
        return [item for item in summary.get('annotations', ()) if item.get('balloon')]

    def _sequence(self, index):
        return (self._frame_summary(index) or {}).get('balloon_sequence', {})

    def _next_free_number(self, index):
        if self.special_mode:
            return self.next_number if self.next_number <= balloons.MAX_NUMBER else None
        used = {item['balloon']['number'] for item in self._page_balloons(index)
                if item['balloon']['number_format'] == self.number_format}
        number = self.next_number
        if self.manual_start:
            while number <= balloons.MAX_NUMBER and number in used:
                number += 1
        else:
            high = max(max(used, default=0), self._sequence(index).get(self.number_format, 0))
            number = max(number, high + 1)
        return number if number <= balloons.MAX_NUMBER else None

    def _next_free_sub_number(self, number, index=None):
        if index is None:
            index = self.host.ws.preview_index()
        present = (item['balloon']['sub_number'] for item in self._page_balloons(index)
                   if item['balloon']['number'] == number and item['balloon']['sub_number'] is not None)
        sub = max(max(present, default=0), self._sequence(index).get(str(number), 0)) + 1
        return sub if sub <= balloons.MAX_SUB_NUMBER else None

    def _fit_preview(self, index, settings):
        bounds = (self._frame_summary(index) or {}).get('page_bounds')
        return balloons.fit_to_bounds(settings, bounds) if bounds is not None else settings

    def _default_settings(self, index, bubble, target):
        number = self._next_free_number(index)
        if number is None:
            return None
        sub_number = None
        if self.special_mode:
            sub_number = self._next_free_sub_number(number, index)
            if sub_number is None:
                return None
        settings = balloons.normalize_settings(dict(
            number=number, sub_number=sub_number, number_format=self.number_format,
            size=self.default_size, color=tuple(self.default_color.getRgbF()[:3]),
            **style_state(self.default_shape), bubble=bubble, target=target,
            leader_style=self.leader_style if self.leader_enabled else None))
        return self._fit_preview(index, settings)

    # ------------------------------------------------------------- activation
    def reset_document(self):
        self.leader_start = self.cursor = self.selected = self.selected_page = None
        self.drag = self.hover_hit = None
        self.selection_visible = False
        self.next_number = self.start_number.value()
        self.next_sub_number = 1
        self.manual_start = False
        self.style_button.set_sub_number(self.next_sub_number if self.special_mode else None)
        self._frame_cache = None
        self._frame_generation += 1
        self._dismiss_hover_surfaces()
        self.advanced.hide()
        if self.overlay is not None:
            self.overlay.update()

    def set_active(self, active):
        if self.view is None:
            return
        self.active = active
        self.reset_document()
        self.escape_shortcut.setEnabled(active)
        self.delete_shortcut.setEnabled(active)
        self.bar.setVisible(active)
        if active:
            self._refresh_leader_options()
            self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.view.viewport().unsetCursor()
        self._sync_overlay()

    def _dismiss_hover_surfaces(self):
        """Close every balloon hover/click surface at once."""
        menu = getattr(getattr(self, 'style_button', None), 'menu', None)
        if menu is not None and menu.isVisible():
            menu.hide()
        if getattr(self, 'style_hover_timer', None) is not None:
            self.style_hover_timer.stop()
        if getattr(self, 'color_popup', None) is not None:
            self.color_popup.hide()
        if getattr(self, 'color_hover_timer', None) is not None:
            self.color_hover_timer.stop()
        editor = getattr(getattr(self, 'start_control', None), 'menu', None)
        if editor is not None and editor.isVisible():
            editor.hide()

    def _on_escape_shortcut(self):
        # One press leaves balloon mode outright. Hover strips and palettes
        # are closed in the same press instead of consuming the first ESC.
        if not self.active or QApplication.activeModalWidget():
            return
        self._dismiss_hover_surfaces()
        self.deactivate()

    def _on_delete_shortcut(self):
        """Del removes the clicked balloon; text fields keep their own Del."""
        if not self.active or not self.selected or not self.selection_visible:
            return
        focus = QApplication.focusWidget()
        if isinstance(focus, (QSpinBox, QComboBox, QLineEdit)):
            return
        if self.delete_selected():
            self._sync_overlay(light=True)

    def deactivate(self):
        """Leave balloon mode (used by ESC and the toolbar toggle)."""
        if self.active:
            tools = self.host.annotation_tools
            tools.tool.setCurrentIndex(tools.tool.findData('browse'))

    def _position_bar(self):
        """The settings row is laid out by the review toolbar, not the canvas.

        Only the floating hover surfaces still need viewport coordinates, so
        a resize re-anchors those instead of re-centring a pill.
        """
        if not self.active or self.bar is None:
            return
        if self.color_popup is not None and self.color_popup.isVisible():
            self._position_popups()

    def _remove_overlay(self):
        if self.overlay is not None and self.overlay.scene() is not None:
            self.overlay.scene().removeItem(self.overlay)
        self.overlay = None

    def shutdown(self):
        """Detach from the canvas before the window tears its widgets down."""
        self.active = False
        self.reset_document()
        self._remove_overlay()
        if getattr(self, 'style_hover_timer', None) is not None:
            self.style_hover_timer.stop()
        style = getattr(self, 'style_button', None)
        if style is not None:
            style.menu.hide()
        if getattr(self, 'escape_shortcut', None) is not None:
            self.escape_shortcut.setEnabled(False)
            self.escape_shortcut.setParent(None)
            self.escape_shortcut.deleteLater()
            self.escape_shortcut = None
        if getattr(self, 'delete_shortcut', None) is not None:
            self.delete_shortcut.setEnabled(False)
            self.delete_shortcut.setParent(None)
            self.delete_shortcut.deleteLater()
            self.delete_shortcut = None
        try:
            theme_manager().changed.disconnect(self._apply_theme)
        except (RuntimeError, TypeError):
            pass
        try:
            self.view.view_changed.disconnect(self._sync_overlay)
        except (RuntimeError, TypeError):
            pass
        for widget in (self.host, *self._popup_filters()):
            if widget is not None:
                try:
                    widget.removeEventFilter(self)
                except (RuntimeError, TypeError):
                    pass
        # The settings row belongs to the review toolbar's layout and is
        # destroyed with the window; reparenting it to None on close used to
        # delete the C++ object out from under live wrappers. The palette is
        # now a parentless top-level tool window, so it is explicitly hidden
        # and scheduled for deletion here.
        if self.bar is not None:
            try:
                self.bar.hide()
            except RuntimeError:
                pass
        if self.color_popup is not None:
            try:
                self.color_popup.hide()
                self.color_popup.deleteLater()
            except RuntimeError:
                pass
        if getattr(self, 'color_hover_timer', None) is not None:
            self.color_hover_timer.stop()
        self.bar = self.color_popup = self.advanced = None
        self.view = None

    def _sync_overlay(self, *, light=False):
        if not self.active or self.view is None or not self.view.isVisible():
            self._remove_overlay()
            return
        if self.leader_start and not self._matches_page(self.leader_start[0], self.leader_start[1]):
            self.leader_start = None
        if self.drag and not self._matches_page(self.drag['index'], self.drag['page']):
            self.drag = None
        if self.selected_page and self._selection_index() is None:
            self._clear_selection()
        if self.overlay is None:
            self.overlay = BalloonOverlay(self)
            self.view.scene().addItem(self.overlay)
            self.overlay.update_geometry()
        elif light:
            # Only the ghost / selection moved while the pointer travelled.
            # Repainting a small union of rectangles is far cheaper than
            # invalidating the bounding rect of every page in the scene.
            self.overlay.mark(self._overlay_dirty_rect())
        else:
            self._frame_generation += 1
            self.overlay.update_geometry()
        self._position_bar()

    def _overlay_dirty_rect(self):
        """Include both ends of the leader when repainting a moved preview."""
        rect = QRectF()

        def include(index, point, size):
            nonlocal rect
            scale = self._scene_scale(index)
            if point is not None and scale is not None:
                pad = (size + 14) * scale
                rect = rect.united(QRectF(point.x() - pad, point.y() - pad, pad * 2, pad * 2))

        index = self._page_at(self.cursor)
        if index is not None:
            include(index, self.cursor, self.default_size)
            if self.leader_start and self.leader_start[0] == index:
                include(index, self._to_scene(index, self.leader_start[2]), self.default_size)
        selection_index = self._selection_index()
        preview = self.drag.get('preview') if self.drag else None
        settings = (self._settings_of(selection_index, self.selected)
                    if selection_index is not None and self.selection_visible else None)
        for index, ball in ((self.drag['index'] if self.drag else None, preview),
                            (selection_index, settings)):
            if ball is not None:
                for key in ('bubble', 'target'):
                    include(index, self._to_scene(index, ball[key]), ball['size'])
        return rect if not rect.isNull() else None

    def _page_context(self, index):
        workspace = self.host.ws
        if index is not None and 0 <= index < len(workspace.pages):
            return workspace, workspace.pages[index]
        return None

    def _matches_page(self, index, expected):
        current = self._page_context(index)
        return (current is not None and expected is not None
                and current[0] is expected[0] and current[1] is expected[1])

    def _selection_index(self):
        if self.selected_page is not None:
            index, expected = self.selected_page
            if self._matches_page(index, expected):
                return index
        return None

    def _clear_selection(self):
        self.selected = self.selected_page = None
        self.selection_visible = False

    # ------------------------------------------------------------ coordinates
    def _frame_summary(self, index):
        """Reuse one annotation-cache lookup for the whole mouse event."""
        context = self._page_context(index)
        if context is None:
            return None
        ref = context[1]
        key = (index, ref.render_key, self._frame_generation)
        cached = self._frame_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        summary = self.host.store.cached_annotations(ref)
        # The render worker fills this cache asynchronously. Never pin a
        # "not ready yet" None into the frame cache, or coordinates keep
        # resolving to None until the next mouse event.
        self._frame_cache = (key, summary) if summary is not None else None
        return summary

    def _matrix(self, index):
        import pymupdf as p
        summary = self._frame_summary(index)
        if summary is None:
            return None
        return p.Matrix(summary['matrix'])

    def _scene_scale(self, index):
        """Scene units per visible-page point, exactly matching _to_scene."""
        matrix = self._matrix(index)
        if matrix is None:
            return None
        return math.hypot(matrix.a, matrix.b) or 1.0

    def _canonical(self, index, scene_point):
        """Scene position -> visible-page coordinates of one page."""
        import pymupdf as p
        matrix = self._matrix(index)
        if matrix is None:
            return None
        local = scene_point - self.view.page_rects[index].topLeft()
        point = p.Point(local.x(), local.y()) * ~matrix
        return (point.x, point.y)

    def _to_scene(self, index, point):
        import pymupdf as p
        matrix = self._matrix(index)
        if matrix is None:
            return None
        mapped = p.Point(*point) * matrix
        return self.view.page_rects[index].topLeft() + QPointF(mapped.x, mapped.y)

    def _page_at(self, scene_point):
        if scene_point is None:
            return None
        index = self.view.page_at_point(scene_point)
        if not 0 <= index < len(self.view.page_rects):
            return None
        if not self.view.page_rects[index].contains(scene_point):
            return None
        return index

    # ---------------------------------------------------------------- commit
    def _commit(self, kind, index, settings=None, *, annotation_id="", expected_page=None):
        if expected_page is None:
            expected_page = self._page_context(index)
        if not self._matches_page(index, expected_page):
            self.host.statusBar().showMessage(tr('页面已改变，请重新选择球标。'), 4000)
            return False
        details = tuple(sorted((settings or {}).items()))
        edit = PageEdit(kind, details=details, annotation_id=annotation_id)
        result = self.host.annotation_tools.commit(edit, page_index=index, expected_ref=expected_page[1])
        self._frame_generation += 1
        return result

    def _add(self, index, bubble, target):
        settings = self._default_settings(index, bubble, target)
        if settings is None:
            notice = (tr('子编号已达上限，请选择其他主编号。') if self.special_mode
                      else tr('编号已达上限，请调整起始编号。'))
            self.host.statusBar().showMessage(notice, 4000)
            return False
        identifier = "zhixu-balloon-" + uuid.uuid4().hex
        if self._commit('balloon', index, settings, annotation_id=identifier):
            if self.special_mode:
                self.next_sub_number = settings['sub_number'] + 1 if settings['sub_number'] else 1
                self.style_button.set_sub_number(self.next_sub_number)
            else:
                self.next_number = settings['number'] + 1
                self.next_sub_number = 1
            self._clear_selection()
            self.selected = identifier
            return True
        return False

    # ----------------------------------------------------------------- mouse
    def _hit(self, index, scene_point):
        """Return (annotation id, part) for the balloon under a scene position."""
        point = self._canonical(index, scene_point)
        if point is None:
            return None
        for item in reversed(self._page_balloons(index)):
            settings = item['balloon']
            bx, by = settings['bubble']
            radius = max(balloons.radius_of(settings), settings['size'] / 2)
            if math.hypot(point[0] - bx, point[1] - by) <= radius + 3:
                return item['id'], 'bubble'
            if settings.get('shape') == 'pin' and balloons.point_in_triangle(
                    point, balloons.pin_triangle(settings)):
                return item['id'], 'bubble'
            tx, ty = settings['target']
            if settings['leader_style'] and math.hypot(point[0] - tx, point[1] - ty) <= 6:
                return item['id'], 'target'
        return None

    def eventFilter(self, watched, event):
        if not self.active or self.view is None:
            return False
        kind = event.type()
        if kind in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress,
                    QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            self._frame_generation += 1
        # A single ESC leaves balloon mode from anywhere in the reader window:
        # hover strips are dismissed in the same press, not given their own
        # first-ESC step. Only a real modal dialog keeps its own ESC handling.
        if kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            if QApplication.activeModalWidget():
                return False
            self._dismiss_hover_surfaces()
            self.deactivate()
            return True
        # Re-anchor the hover surfaces when the canvas or viewport changes
        # size; the docked settings row needs no repositioning.
        if kind == QEvent.Type.Resize and watched in (self.view, self.view.viewport()):
            self._position_bar()
            return False
        if watched not in (self.view, self.view.viewport()):
            return False
        if watched is not self.view.viewport():
            return False
        if kind == QEvent.Type.MouseMove:
            scene = self.view.mapToScene(event.position().toPoint())
            self.cursor = scene
            if self.drag is not None:
                # Keep the tool's thin crosshair while dragging: the open-hand
                # cursor is large and covers the marker being repositioned.
                self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
                self._drag_to(scene)
                return True
            index = self._page_at(scene)
            hit = self._hit(index, scene) if index is not None else None
            self.hover_hit = hit
            self.view.viewport().setCursor(
                Qt.CursorShape.PointingHandCursor if hit else Qt.CursorShape.CrossCursor)
            self._sync_overlay(light=True)
            return False
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            scene = self.view.mapToScene(event.position().toPoint())
            self.cursor = scene
            index = self._page_at(scene)
            if index is None:
                return False
            point = self._canonical(index, scene)
            if point is None:
                self.host.statusBar().showMessage(tr('正在准备页面，请稍候再放置球标。'), 3000)
                return True
            context = self._page_context(index)
            hit = self._hit(index, scene)
            self.hover_hit = hit
            if hit is not None:
                self.selected = hit[0]
                self.selected_page = (index, context)
                self.selection_visible = True
                self.drag = dict(index=index, page=context, identifier=hit[0], part=hit[1],
                                 start=point, original=self._settings_of(index, hit[0]))
                self._sync_overlay(light=True)
                return True
            if self.leader_enabled:
                if self.leader_start is None:
                    self.leader_start = (index, context, point)
                    self._sync_overlay(light=True)
                    return True
                start_index, start_page, target = self.leader_start
                self.leader_start = None
                if start_index != index or not self._matches_page(index, start_page):
                    self.host.statusBar().showMessage(tr('引线起点与球标须在同一页。'), 4000)
                    self._sync_overlay(light=True)
                    return True
                offset = self.default_size / 2 if point[0] >= target[0] else -self.default_size / 2
                self._add(index, (point[0] + offset, point[1]), target)
            else:
                self._add(index, point, point)
            self._sync_overlay(light=True)
            return True
        if kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            if self.drag is not None:
                drag, self.drag = self.drag, None
                self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
                self._finish_drag(drag)
                return True
        if kind == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
            scene = self.view.mapToScene(event.position().toPoint())
            index = self._page_at(scene)
            if index is None:
                return False
            hit = self._hit(index, scene)
            if hit is not None and hit[1] == 'bubble':
                self.edit_balloon(index, hit[0])
                return True
        return False

    def _settings_of(self, index, identifier):
        for item in self._page_balloons(index):
            if item['id'] == identifier:
                return dict(item['balloon'])
        return None

    def _drag_to(self, scene_point):
        drag = self.drag
        if not self._matches_page(drag['index'], drag['page']):
            self.drag = None
            self._sync_overlay(light=True)
            return
        point = self._canonical(drag['index'], scene_point)
        if point is None or drag['original'] is None:
            return
        start = drag['start']
        dx, dy = point[0] - start[0], point[1] - start[1]
        original = drag['original']
        details = {}
        if drag['part'] == 'bubble':
            details['bubble'] = (original['bubble'][0] + dx, original['bubble'][1] + dy)
            if original['leader_style'] is None:
                # Without a leader the target travels with the bubble.
                details['target'] = (original['target'][0] + dx, original['target'][1] + dy)
        else:
            details['target'] = (original['target'][0] + dx, original['target'][1] + dy)
        preview = self._fit_preview(drag['index'], {**original, **details})
        drag['details'] = {key: preview[key] for key in details}
        drag['preview'] = preview
        self._sync_overlay(light=True)

    def _finish_drag(self, drag):
        details = drag.get('details')
        if not details or drag['original'] is None:
            return
        if all(math.isclose(details[key][0], drag['original'][key][0], abs_tol=0.01)
               and math.isclose(details[key][1], drag['original'][key][1], abs_tol=0.01)
               for key in details):
            return
        index = drag['index']
        if self._commit('balloon_move', index, details, annotation_id=drag['identifier'],
                        expected_page=drag['page']):
            self.selected = drag['identifier']
            self.selected_page = (index, self._page_context(index))
            self.selection_visible = True
        self._sync_overlay(light=True)

    # ----------------------------------------------------------------- edit
    def edit_balloon(self, index, identifier):
        context = self._page_context(index)
        settings = self._settings_of(index, identifier)
        if settings is None:
            return
        dialog = BalloonDialog(self.host, settings)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if dialog.delete_requested:
                if self._commit('delete', index, annotation_id=identifier, expected_page=context):
                    self._clear_selection()
            elif dialog.result_settings:
                edited = {**settings, **dialog.result_settings}
                self._commit('balloon_update', index, edited, annotation_id=identifier,
                             expected_page=context)
        dialog.deleteLater()

    def delete_selected(self):
        index = self._selection_index()
        if index is None or not self.selected:
            self._clear_selection()
            return False
        expected_page = self.selected_page[1]
        if not self._commit('delete', index, annotation_id=self.selected, expected_page=expected_page):
            return False
        self._clear_selection()
        return True

    # ------------------------------------------------------------- bulk ops
    def renumber_current_page(self):
        index = self.host.ws.preview_index()
        context = self._page_context(index)
        if context is None:
            return
        items = self._page_balloons(index)
        if not items:
            self.host.statusBar().showMessage(tr('本页没有球标。'), 3000)
            return
        start = self.start_number.value()
        # "同类型" means the same numbering format: each format keeps its own
        # independent 1..N sequence instead of colliding with another format.
        groups = {}
        for item in items:
            groups.setdefault(item['balloon']['number_format'], []).append(item)
        plan = []
        for group in groups.values():
            next_number = start
            # Plain markers (no sub number) each take one main number, in their
            # existing order, so a gap like 1,2,4,5 closes to 1,2,3,4.
            plain = sorted((it for it in group if it['balloon']['sub_number'] is None),
                           key=lambda it: it['balloon']['number'])
            for item in plain:
                settings = item['balloon']
                plan.append((item['id'], next_number, None,
                             settings['number'] != next_number
                             or settings['sub_number'] is not None))
                next_number += 1
            # Sub-numbered markers (1.1, 1.2, 1.3 …) keep the "<main>.<sub>"
            # structure: every existing main number stays one group whose sub
            # numbers are renumbered 1..k, and the groups themselves run on
            # consecutively. This leaves an already-continuous 1.1/1.2/1.3 set
            # untouched instead of flattening it into 1.1/2.2/3.3 or 2.x.
            by_main = {}
            for item in group:
                if item['balloon']['sub_number'] is not None:
                    by_main.setdefault(item['balloon']['number'], []).append(item)
            for main in sorted(by_main):
                members = sorted(by_main[main], key=lambda it: it['balloon']['sub_number'])
                for offset, item in enumerate(members, start=1):
                    settings = item['balloon']
                    plan.append((item['id'], next_number, offset,
                                 settings['number'] != next_number
                                 or settings['sub_number'] != offset))
                next_number += 1
        if any(number > balloons.MAX_NUMBER or (sub or 0) > balloons.MAX_SUB_NUMBER
               for _, number, sub, _ in plan):
            self.host.statusBar().showMessage(tr('重新编号会超出上限，请调整起始编号。'), 4000)
            return
        numbers = tuple((identifier, number, sub) for identifier, number, sub, changed in plan if changed)
        if not numbers:
            self.host.statusBar().showMessage(tr('编号已是连续的。'), 3000)
            return
        old_settings = {item['id']: item['balloon'] for item in items}
        rows = []
        for identifier, number, sub in numbers:
            old = old_settings[identifier]
            fmt = old['number_format']
            rows.append((balloons.display_text(old['number'], old['sub_number'], fmt),
                         balloons.display_text(number, sub, fmt)))
        if not self._confirm_renumber(index, rows):
            return
        if self._commit('balloon_renumber', index, {'numbers': numbers}, expected_page=context):
            self.next_number = max(number for _, number, _, _ in plan) + 1
            self.next_sub_number = 1
            self.manual_start = False
            self.host.statusBar().showMessage(
                tr('已将 {p0} 个球标重新编号。', p0=len(numbers)), 3000)

    def _confirm_renumber(self, index, rows):
        dialog = QDialog(self.host)
        dialog.setWindowTitle(tr('重新编号'))
        dialog.resize(360, min(420, 145 + 32 * len(rows)))
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(tr('第 {p0} 页将更改 {p1} 个球标。', p0=index + 1, p1=len(rows))))
        table = QTableWidget(len(rows), 2, dialog)
        table.setHorizontalHeaderLabels([tr('原编号'), tr('新编号')])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setStretchLastSection(True)
        for row, (old, new) in enumerate(rows):
            table.setItem(row, 0, QTableWidgetItem(old))
            table.setItem(row, 1, QTableWidgetItem(new))
        layout.addWidget(table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Apply | QDialogButtonBox.StandardButton.Cancel)
        apply_button = buttons.button(QDialogButtonBox.StandardButton.Apply)
        apply_button.setText(tr('应用修改'))
        apply_button.clicked.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        confirmed = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        return confirmed

    def clear_current_page(self):
        index = self.host.ws.preview_index()
        context = self._page_context(index)
        if context is None:
            return
        items = self._page_balloons(index)
        if not items:
            self.host.statusBar().showMessage(tr('本页没有球标。'), 3000)
            return
        answer = QMessageBox.question(
            self.host, tr('清除本页球标'),
            tr('删除第 {p0} 页的 {p1} 个球标，并从 {p2} 重新起号？',
               p0=index + 1, p1=len(items), p2=self.start_number.value()))
        if answer == QMessageBox.StandardButton.Yes and self._commit('balloon_clear', index, expected_page=context):
            self._clear_selection()
            self.next_number = self.start_number.value()
            self.next_sub_number = 1
            self.manual_start = False

    # ----------------------------------------------------------------- paint
    def paint_preview(self, painter):
        """Render the pointer preview in the page that actually owns it."""
        if not self.active or self.view is None:
            return
        if self.drag is not None:
            if self.drag.get('preview'):
                draw_balloon(painter, self, self.drag['index'], self.drag['preview'], alpha=150)
        else:
            index = self._page_at(self.cursor)
            if index is not None:
                preview = self._pending_preview(index)
                if preview is not None:
                    draw_balloon(painter, self, index, preview, alpha=140)
        selection_index = self._selection_index()
        if selection_index is not None:
            self._paint_selection(painter, selection_index)

    def _paint_selection(self, painter, index):
        """Dashed accent ring + handles on the balloon the user clicked."""
        if not self.selected or not self.selection_visible:
            return
        settings = self._settings_of(index, self.selected)
        if settings is None:
            return
        centre = self._to_scene(index, settings['bubble'])
        scale = self._scene_scale(index)
        if centre is None or scale is None:
            return
        radius = balloons.radius_of(settings) * scale
        outer = radius + 5 * scale
        accent = QColor(current_theme().colors['accent'])
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(accent, max(1.5, 1.6 * scale), Qt.PenStyle.DashLine))
        painter.drawEllipse(centre, outer, outer)
        handle = max(3.0, 2.5 * scale)
        painter.setPen(QPen(accent, 1))
        painter.setBrush(QBrush(accent))
        for dx, dy in ((-outer, 0.0), (outer, 0.0), (0.0, -outer), (0.0, outer)):
            painter.drawRect(QRectF(centre.x() + dx - handle,
                                    centre.y() + dy - handle,
                                    handle * 2, handle * 2))

    def _pending_preview(self, index):
        """Ghost of the next balloon to place, or None while in move mode."""
        # Hovering an existing balloon means "move it", not "place another":
        # hide the ghost until the pointer leaves the marker again.
        if self.hover_hit is not None or self.cursor is None:
            return None
        point = self._canonical(index, self.cursor)
        if point is None:
            return None
        if self.leader_enabled:
            if self.leader_start is None:
                return None
            start_index, context, target = self.leader_start
            if start_index != index or not self._matches_page(index, context):
                return None
            size = self.default_size
            dx = point[0] - target[0]
            bubble = (point[0] + (size / 2 if dx >= 0 else -size / 2), point[1])
            return self._default_settings(index, bubble, target)
        return self._default_settings(index, point, point)


def draw_balloon(painter, tools, index, settings, *, alpha=255):
    """Paint one balloon's leader, circle and label in scene coordinates."""
    color = QColor.fromRgbF(*settings['color'])
    pen = QPen(color)
    pen.setWidthF(1.5)
    painter.setPen(pen)
    for segment in balloons.leader_geometry(settings):
        if segment[0] == 'dot':
            centre = tools._to_scene(index, segment[1])
            if centre is None:
                continue
            painter.setBrush(color)
            painter.drawEllipse(centre, 2.5, 2.5)
            continue
        start = tools._to_scene(index, segment[0])
        end = tools._to_scene(index, segment[1])
        if start is None or end is None:
            continue
        painter.drawLine(start, end)
    centre = tools._to_scene(index, settings['bubble'])
    if centre is None:
        return
    # The committed balloon is a PDF annotation rendered with the page's
    # visible->scene matrix. Use that SAME matrix here: view.transform() is a
    # separate zoom factor, so scaling the ghost by it makes the preview
    # bigger/smaller than the real marker whenever the page is zoomed.
    scale = tools._scene_scale(index)
    if scale is None:
        return
    radius = balloons.radius_of(settings) * scale
    pin = settings.get('shape') == 'pin'
    if not settings['plain_number']:
        if settings['filled'] or pin:
            fill = QColor(color)
            fill.setAlpha(alpha)
            painter.setBrush(fill)
            painter.setPen(QPen(QColor(color), 1))
        else:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(color), balloons.HOLLOW_WIDTH))
        if pin:
            tail = [tools._to_scene(index, point) for point in balloons.pin_triangle(settings)]
            if all(point is not None for point in tail):
                painter.drawPolygon([QPointF(point.x(), point.y()) for point in tail])
        rect = QRectF(centre.x() - radius, centre.y() - radius, radius * 2, radius * 2)
        if settings.get('shape') == 'square':
            painter.drawRoundedRect(rect, radius * 0.2, radius * 0.2)
        else:
            painter.drawEllipse(centre, radius, radius)
        if settings.get('ring'):
            outer = radius + balloons.RING_WIDTH * scale
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor('#111111'), 2))
            painter.drawEllipse(centre, outer, outer)
    text = balloons.display_text(settings['number'], settings['sub_number'],
                                 settings['number_format'])
    font = QFont('Arial')
    font.setBold(True)
    font_size = max(1.0, settings['size'] * scale * balloons.font_size_ratio(text))
    font.setPointSizeF(font_size * 0.75)
    painter.setFont(font)
    metrics = QFontMetricsF(font)
    width = metrics.horizontalAdvance(text)
    ink = QColor(color)
    if not settings['plain_number'] and (settings['filled'] or pin):
        ink = QColor.fromRgbF(*balloons.contrast_color(settings['color']))
    ink.setAlpha(alpha)
    painter.setPen(QPen(ink))
    painter.drawText(QPointF(centre.x() - width / 2,
                             centre.y() + metrics.capHeight() / 2), text)
