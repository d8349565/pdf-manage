"""Balloon tool: numbered bubbles with optional leader lines on the reader canvas.

Mirrors the standalone balloon tool's interaction model: click to drop a
balloon, or click twice to place one with a leader (target first, bubble
second). Balloons are ordinary page annotations, so they undo, save and print
through the existing workspace pipeline.
"""
from __future__ import annotations

from app.i18n import tr, mark_text
from app.themes import current_theme, set_theme_style, theme_manager, ui_color

import math
from time import monotonic
import uuid

from PyQt6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QTimer, Qt
from PyQt6.QtGui import (QAction, QActionGroup, QBrush, QColor, QCursor, QFont, QFontMetricsF, QIcon,
                         QKeySequence, QPainter, QPen, QPixmap, QShortcut)
from PyQt6.QtWidgets import (QApplication, QCheckBox, QColorDialog, QComboBox, QDialog,
                             QDialogButtonBox, QDoubleSpinBox, QFormLayout,
                             QGraphicsObject, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox,
                             QPushButton, QSizePolicy, QSpinBox, QStyle, QStyleOptionToolButton,
                             QTableWidget, QTableWidgetItem, QVBoxLayout, QWidgetAction)

from app import balloons
from app.icons import refresh_theme_icon, toolbar_icon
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


SHAPE_ICONS = {
    'circle-filled': 'balloon-circle-filled',
    'circle-ring': 'balloon-circle-ring',
    'circle-hollow': 'balloon-circle-hollow',
    'circle-plain': 'balloon-text',
    'square': 'balloon-square',
    'pin': 'balloon-pin',
}
def _review_icon(name):
    return toolbar_icon(name, '#526B63', 16)


def _draw_icon(draw):
    scale = max(2.0, QApplication.instance().devicePixelRatio())
    pixmap = QPixmap(round(16 * scale), round(16 * scale))
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(scale)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    draw(painter)
    painter.end()
    return QIcon(pixmap)


def _swatch_icon(color):
    def draw(painter):
        painter.setBrush(QColor(color))
        painter.setPen(QPen(QColor(ui_color('#526B63', foreground=True)), 1))
        painter.drawEllipse(QRectF(2.5, 2.5, 11, 11))

    return _draw_icon(draw)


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

    _DROPDOWN_HOVER_DELAY = 0.15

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
        self.menus = []
        self._dropdowns = {}
        self._hover_button = None
        self._hover_candidate = None
        self._hover_pressed = False
        self._hover_since = 0.0
        self._hover_timer = QTimer(self, interval=40)
        self._hover_timer.timeout.connect(self._poll_dropdown_hover)
        # One annotation-cache lookup per mouse event and a small repaint
        # region keep the placement preview responsive while moving.
        self._frame_generation = 0
        self._frame_cache = None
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
        self._apply_theme()
        self.view.view_changed.connect(self._sync_overlay)
        # AnnotationTools handles the canvas. These filters make Escape
        # available when a review menu or its numeric field has focus.
        for widget in self._popup_filters():
            widget.installEventFilter(self)
        self.host.installEventFilter(self)
        theme_manager().changed.connect(self._apply_theme)

    def _popup_filters(self):
        return (self.bar, *self._dropdowns, *self.menus, self.start_number, self.start_number.lineEdit(),
                self.size_spin, self.size_spin.lineEdit())

    def _apply_theme(self, _key=None):
        for action in self.bar.actions():
            refresh_theme_icon(action)
        for action in (*self.shape_choices.values(), *self.format_choices.values(), *self.leader_choices.values()):
            refresh_theme_icon(action)
        self._refresh_number_icon()
        self._refresh_color_icon()
        self._refresh_leader_options()

    def _add_tool(self, bar, text, *, icon=None, menu=None, toggle=None, run=None):
        action = QAction(text, bar)
        action.setToolTip(text)
        if icon is not None:
            action.setIcon(_review_icon(icon))
        if menu is not None:
            action.setMenu(menu)
        bar.addAction(action)
        button = bar.widgetForAction(action)
        button.setAccessibleName(text)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        if menu is not None:
            self.host.annotation_tools.configure_review_dropdown(button)
            self._dropdowns[button] = menu
            menu.aboutToHide.connect(lambda current=menu: self._on_dropdown_hidden(current))
        if toggle is not None:
            action.setCheckable(True)
            action.toggled.connect(toggle)
        elif run is not None:
            action.triggered.connect(run)
        elif menu is not None:
            action.triggered.connect(button.showMenu)
        return action

    def _menu(self, bar):
        menu = QMenu(bar)
        menu.setToolTipsVisible(True)
        self.menus.append(menu)
        return menu

    def _number_menu(self, bar, label, minimum, maximum, value):
        menu = self._menu(bar)
        spin = QSpinBox(menu)
        spin.setRange(minimum, maximum)
        spin.setValue(value)
        spin.setMinimumWidth(92)
        spin.setAccessibleName(label)
        entry = QWidgetAction(menu)
        entry.setDefaultWidget(spin)
        menu.addAction(entry)
        return menu, spin

    def _choice_menu(self, bar, choices, current, icon_for, on_choice):
        menu = self._menu(bar)
        group = QActionGroup(menu)
        actions = {}
        for key, label in choices:
            name = tr(label)
            action = menu.addAction(icon_for(key), name)
            action.setToolTip(name)
            action.setData(key)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, selected=key: on_choice(selected))
            group.addAction(action)
            actions[key] = action
        actions[current].setChecked(True)
        return menu, actions

    def _build_bar(self):
        bar = self.host.annotation_tools.make_review_toolbar(tr('球标设置'))
        bar.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        label = tr('起始编号')
        self.start_menu, self.start_number = self._number_menu(bar, label, 1, balloons.MAX_NUMBER, 1)
        self.start_action = self._add_tool(bar, label, icon='balloon-start', menu=self.start_menu)
        self.start_number.valueChanged.connect(self._on_start_number)
        self.start_number.returnPressed.connect(lambda: self._on_start_number(self.start_number.value()))
        self.start_number.returnPressed.connect(self.start_menu.hide)

        self.format_menu, self.format_choices = self._choice_menu(
            bar, FORMAT_LABELS, self.number_format,
            lambda kind: _review_icon(f'balloon-format-{kind}'), self._on_format_changed)
        self.format_action = self._add_tool(bar, tr('编号格式'), menu=self.format_menu)

        self.style_menu, self.shape_choices = self._choice_menu(
            bar, SHAPE_LABELS, self.default_shape,
            lambda kind: _review_icon(SHAPE_ICONS[kind]), self._on_shape_changed)
        self.style_action = self._add_tool(bar, tr('球标样式'), menu=self.style_menu)

        label = tr('球标大小')
        self.size_menu, self.size_spin = self._number_menu(
            bar, label, int(balloons.MIN_SIZE), int(balloons.MAX_SIZE), int(self.default_size))
        self.size_action = self._add_tool(bar, label, icon='balloon-size', menu=self.size_menu)
        self.size_spin.valueChanged.connect(self._on_size_changed)
        self.size_spin.returnPressed.connect(self.size_menu.hide)

        self.color_menu = self._menu(bar)
        self.custom_color_action = self.color_menu.addAction(
            _review_icon('eyedropper'), tr('自定义颜色'), lambda: self._choose_color())
        self.color_menu.addSeparator()
        self.swatches = {}
        for color in PRESET_SWATCHES:
            action = self.color_menu.addAction(color, lambda checked=False, value=color: self._choose_color(value))
            action.setCheckable(True)
            action.setToolTip(color)
            self.swatches[color] = action
        self.color_action = self._add_tool(bar, tr('球标颜色'), menu=self.color_menu)

        self.leader_menu, self.leader_choices = self._choice_menu(
            bar, LEADER_LABELS, self.leader_style,
            lambda kind: _review_icon(f'balloon-leader-{kind}'), self._on_leader_style)
        self.leader_toggle = self._add_tool(
            bar, tr('引线'), menu=self.leader_menu, toggle=self._on_leader_toggled)
        self.special_toggle = self._add_tool(
            bar, tr('子编号'), icon='balloon-subnumber', toggle=self._on_special_toggled)
        self.special_toggle.setToolTip(tr('球标编号显示为 X-1、X-2…；关闭后主编号自动递增'))

        bar.addSeparator()
        self.renumber_action = self._add_tool(
            bar, tr('重新编号'), icon='balloon-renumber', run=self.renumber_current_page)
        self.clear_action = self._add_tool(
            bar, tr('清除本页球标'), icon='trash', run=self.clear_current_page)
        return bar

    @staticmethod
    def _show_choice(action, choice):
        action.setIcon(choice.icon())
        action.setToolTip(f'{action.text()} · {choice.text()}')

    def _refresh_number_icon(self):
        self.start_action.setToolTip(f'{self.start_action.text()} · {self.start_number.value()}')
        self.size_action.setToolTip(f'{self.size_action.text()} · {self.size_spin.value()} pt')
        self._show_choice(self.format_action, self.format_choices[self.number_format])
        self._show_choice(self.style_action, self.shape_choices[self.default_shape])

    def _refresh_color_icon(self):
        color = self.default_color.name().upper()
        self.color_action.setIcon(_swatch_icon(color))
        self.color_action.setToolTip(f'{self.color_action.text()} · {color}')
        for value, action in self.swatches.items():
            action.setIcon(_swatch_icon(value))
            action.setChecked(color == value)

    def _choose_color(self, value=None):
        color = QColorDialog.getColor(self.default_color, self.host, tr('球标颜色')) if value is None else QColor(value)
        if color.isValid():
            self.default_color = color
        self._refresh_color_icon()
        self._sync_overlay()

    def _on_shape_changed(self, kind):
        self.default_shape = kind
        self._show_choice(self.style_action, self.shape_choices[kind])
        self._refresh_leader_options()
        self._sync_overlay()

    def _on_start_number(self, value):
        self.next_number = value
        self.manual_start = True
        self._refresh_number_icon()
        self._sync_overlay()

    def _refresh_leader_options(self):
        pin = self.default_shape == 'pin'
        for action in self.leader_choices.values():
            action.setEnabled(self.leader_enabled and not pin)
        choice = self.leader_choices[self.leader_style]
        self._show_choice(self.leader_toggle, choice)
        if pin:
            self.leader_toggle.setToolTip(tr('图钉以尖端指向目标。'))

    def _on_leader_toggled(self, checked):
        self.leader_enabled = checked
        self._refresh_leader_options()
        self.leader_start = None
        self._sync_overlay()

    def _on_leader_style(self, kind):
        self.leader_style = kind
        self._refresh_leader_options()
        self._sync_overlay()

    def _on_special_toggled(self, checked):
        self.special_mode = checked
        if not checked:
            self.next_number += 1
        self._sync_overlay()

    def _on_format_changed(self, kind):
        self.number_format = kind
        self._show_choice(self.format_action, self.format_choices[kind])
        self._sync_overlay()

    def _on_size_changed(self, value):
        self.default_size = float(value)
        self._refresh_number_icon()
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
        self.manual_start = False
        self._frame_cache = None
        self._frame_generation += 1
        self._close_menus()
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

    def _close_menus(self):
        self._stop_dropdown_hover()
        for menu in self.menus:
            menu.hide()

    def _stop_dropdown_hover(self):
        self._hover_timer.stop()
        if self._hover_pressed:
            self._hover_button.setDown(False)
        self._hover_pressed = False
        self._hover_button = self._hover_candidate = None

    def _on_dropdown_hidden(self, menu):
        if self._dropdowns.get(self._hover_button) is menu:
            self._stop_dropdown_hover()

    def _poll_dropdown_hover(self):
        opened = self._dropdowns.get(self._hover_button)
        popup = QApplication.activePopupWidget()
        if (not self.active or not self.bar.isVisible() or QApplication.activeModalWidget()
                or (popup is not None and popup is not opened)):
            # A menu opened with the mouse or keyboard keeps its normal Qt behavior.
            self._stop_dropdown_hover()
            return

        # Native menus grab the mouse, so siblings may stop receiving Enter.
        pos = QCursor.pos()
        button = next((item for item in self._dropdowns if item.isVisible() and item.isEnabled()
                       and item.rect().contains(item.mapFromGlobal(pos))), None)
        if opened is not None and opened.rect().contains(opened.mapFromGlobal(pos)):
            button = self._hover_button
        now = monotonic()
        if button is not self._hover_candidate:
            self._hover_candidate = button
            self._hover_since = now
        if (now - self._hover_since < self._DROPDOWN_HOVER_DELAY
                or self._hover_pressed or QApplication.mouseButtons()):
            return
        if opened is not None and button is self._hover_button:
            return
        if opened is not None:
            self._hover_button = None
            opened.hide()
        if button is None:
            self._stop_dropdown_hover()
        else:
            self._hover_button = button
            self._dropdowns[button].popup(button.mapToGlobal(QPoint(0, button.height())))

    def _handle_hovered_split_click(self, watched, event):
        button = self._hover_button
        if (button is None or watched is not self._dropdowns[button]
                or event.button() != Qt.MouseButton.LeftButton):
            return False
        action = button.defaultAction()
        if not action.isCheckable():
            return False

        # The hover menu receives the click meant for the split button.
        # Keep the primary toggle usable while its menu is already open.
        option = QStyleOptionToolButton()
        option.initFrom(button)
        option.features = (QStyleOptionToolButton.ToolButtonFeature.MenuButtonPopup
                           | QStyleOptionToolButton.ToolButtonFeature.HasMenu)
        arrow = button.style().subControlRect(QStyle.ComplexControl.CC_ToolButton, option,
                                              QStyle.SubControl.SC_ToolButtonMenu, button)
        pos = button.mapFromGlobal(event.globalPosition().toPoint())
        on_primary = button.rect().contains(pos) and not arrow.contains(pos)
        if event.type() == QEvent.Type.MouseButtonPress and on_primary:
            self._hover_pressed = True
            button.setDown(True)
            return True
        if event.type() == QEvent.Type.MouseButtonRelease and self._hover_pressed:
            self._hover_pressed = False
            button.setDown(False)
            if on_primary:
                action.trigger()
            return True
        return False

    def _on_escape_shortcut(self):
        if self.active and not QApplication.activeModalWidget():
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

    def _remove_overlay(self):
        if self.overlay is not None and self.overlay.scene() is not None:
            self.overlay.scene().removeItem(self.overlay)
        self.overlay = None

    def shutdown(self):
        """Detach from the canvas before the window tears its widgets down."""
        self.active = False
        self.reset_document()
        self._remove_overlay()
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
        self.bar.hide()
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
            if not self.special_mode:
                self.next_number = settings['number'] + 1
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
        if (kind in (QEvent.Type.Enter, QEvent.Type.MouseMove) and watched in self._dropdowns
                and not self._hover_timer.isActive()
                and QApplication.activePopupWidget() is None and not QApplication.mouseButtons()):
            self._hover_candidate = watched
            self._hover_since = monotonic()
            self._hover_timer.start()
        if (kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease)
                and self._handle_hovered_split_click(watched, event)):
            return True
        if kind in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress,
                    QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            self._frame_generation += 1
        if kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            if QApplication.activeModalWidget():
                return False
            self.deactivate()
            return True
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
