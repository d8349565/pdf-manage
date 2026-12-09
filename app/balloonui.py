"""Balloon tool: numbered bubbles with optional leader lines on the reader canvas.

Mirrors the standalone balloon tool's interaction model: click to drop a
balloon, or click twice to place one with a leader (target first, bubble
second). Balloons are ordinary page annotations, so they undo, save and print
through the existing workspace pipeline.
"""
from __future__ import annotations

from app.i18n import tr, mark_text
from app.themes import set_theme_style

import math
import uuid

from PyQt6.QtCore import QEvent, QObject, QPointF, QRectF, Qt
from PyQt6.QtGui import QAction, QActionGroup, QColor, QFont, QFontMetricsF, QPainter, QPen
from PyQt6.QtWidgets import (QApplication, QCheckBox, QColorDialog, QComboBox, QDialog,
                             QDialogButtonBox, QDoubleSpinBox, QFormLayout, QFrame,
                             QGraphicsObject, QHBoxLayout, QLabel, QMessageBox, QPushButton,
                             QSpinBox, QToolButton, QVBoxLayout, QWidget)

from app import balloons
from app.workspace import PageEdit

LEADER_LABELS = (
    ("straight", mark_text("直线")),
    ("dot", mark_text("圆点")),
    ("arrow", mark_text("箭头")),
    ("elbow", mark_text("折弯线")),
    ("elbow-arrow", mark_text("箭头折弯")),
    ("elbow-cad", mark_text("CAD 引线")),
)
FORMAT_LABELS = (
    ("arabic", mark_text("数字")),
    ("letter-upper", mark_text("大写字母")),
    ("letter-lower", mark_text("小写字母")),
)


class BalloonOverlay(QGraphicsObject):
    """Live preview of the balloon being placed or dragged."""

    def __init__(self, tools):
        super().__init__()
        self.tools = tools
        self.bounds = QRectF()
        self.setZValue(7)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

    def boundingRect(self):
        return self.bounds

    def update_geometry(self):
        self.prepareGeometryChange()
        view = self.tools.view
        self.bounds = QRectF()
        for rect in view.page_rects:
            self.bounds = self.bounds.united(rect)
        if self.bounds.isEmpty():
            self.bounds = QRectF(0, 0, 1, 1)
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
        self.number_format.setCurrentIndex(self.number_format.findData(settings["number_format"]))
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

        self.filled = QCheckBox(tr('实心（取消则为空心圆）'))
        self.filled.setChecked(settings["filled"])
        form.addRow(tr('样式'), self.filled)

        self.plain = QCheckBox(tr('仅显示编号（不画圆）'))
        self.plain.setChecked(settings["plain_number"])
        form.addRow('', self.plain)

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
            filled=self.filled.isChecked(),
            plain_number=self.plain.isChecked(),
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
        self.number_format = 'arabic'
        self.default_size = 24.0
        self.default_color = QColor('#E74C3C')
        self.default_filled = False
        self.default_plain = False
        self.special_mode = False
        self.next_number = 1
        self.next_sub_number = 1
        self.leader_start = None
        self.cursor = None
        self.selected = None
        self.drag = None
        self.overlay = None
        self.bar = self._build_bar()
        self.view.view_changed.connect(self._sync_overlay)
        # Watch only the canvas: an application-wide filter would outlive the
        # window and leave a dangling reference into the next session.
        self.view.installEventFilter(self)
        self.view.viewport().installEventFilter(self)

    # ---------------------------------------------------------------- toolbar
    def _build_bar(self):
        bar = QFrame(self.view.viewport())
        bar.setObjectName('balloonBar')
        set_theme_style(bar, """
            QFrame#balloonBar {
                background: #FFFFFF;
                border: 1px solid #D7E8E4;
                border-radius: 8px;
            }
            QLabel { font-size: 12px; color: #0F766E; font-weight: 500; }
            QComboBox, QSpinBox, QDoubleSpinBox {
                min-height: 24px; padding: 0 6px; font-size: 12px;
                border-radius: 6px; border: 1px solid #D7E8E4; background: #F8FAFA;
            }
            QPushButton { min-height: 24px; padding: 2px 10px; font-size: 12px;
                          border-radius: 6px; border: 1px solid #D7E8E4; background: #F8FAFA; }
            QPushButton:checked { background: #0F766E; color: #FFFFFF; border-color: #0F766E; }
            QPushButton#closeBtn { border-color: #FECACA; color: #DC2626; background: #FEF2F2; }
        """)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(6)

        self.toggle = QPushButton(tr('球标'))
        self.toggle.setCheckable(True)
        self.toggle.setToolTip(tr('点击页面放置球标；再次点击收起球标工具'))
        self.toggle.setAccessibleName(tr('球标工具'))
        self.toggle.toggled.connect(self.set_active)
        layout.addWidget(self.toggle)

        layout.addWidget(QLabel(tr('起始编号')))
        self.start_number = QSpinBox()
        self.start_number.setRange(1, balloons.MAX_NUMBER)
        self.start_number.setValue(1)
        self.start_number.setAccessibleName(tr('起始编号'))
        self.start_number.valueChanged.connect(self._on_start_number)
        layout.addWidget(self.start_number)

        self.leader_toggle = QPushButton(tr('引线'))
        self.leader_toggle.setCheckable(True)
        self.leader_toggle.setToolTip(tr('开启后先点目标点、再点球标位置，生成带引线的球标'))
        self.leader_toggle.setAccessibleName(tr('引线开关'))
        self.leader_toggle.toggled.connect(self._on_leader_toggled)
        layout.addWidget(self.leader_toggle)

        self.leader_combo = QComboBox()
        for kind, label in LEADER_LABELS:
            self.leader_combo.addItem(tr(label), kind)
        self.leader_combo.setAccessibleName(tr('引线样式'))
        self.leader_combo.currentIndexChanged.connect(self._on_leader_style)
        self.leader_combo.hide()
        layout.addWidget(self.leader_combo)

        self.special_toggle = QPushButton(tr('特殊编号'))
        self.special_toggle.setCheckable(True)
        self.special_toggle.setToolTip(tr('球标编号显示为 X-1、X-2…；关闭后主编号自动递增'))
        self.special_toggle.setAccessibleName(tr('特殊编号模式'))
        self.special_toggle.toggled.connect(self._on_special_toggled)
        layout.addWidget(self.special_toggle)

        self.format_combo = QComboBox()
        for kind, label in FORMAT_LABELS:
            self.format_combo.addItem(tr(label), kind)
        self.format_combo.setAccessibleName(tr('编号格式'))
        self.format_combo.currentIndexChanged.connect(self._on_format_changed)
        layout.addWidget(self.format_combo)

        self.size_spin = QDoubleSpinBox()
        self.size_spin.setRange(balloons.MIN_SIZE, balloons.MAX_SIZE)
        self.size_spin.setDecimals(1)
        self.size_spin.setSuffix(" pt")
        self.size_spin.setValue(self.default_size)
        self.size_spin.setAccessibleName(tr('球标大小'))
        self.size_spin.valueChanged.connect(self._on_size_changed)
        layout.addWidget(self.size_spin)

        self.color_button = QPushButton()
        self.color_button.setFixedWidth(64)
        self.color_button.setAccessibleName(tr('球标颜色'))
        self.color_button.clicked.connect(self._choose_color)
        self._refresh_color_button()
        layout.addWidget(self.color_button)

        self.filled_toggle = QPushButton(tr('实心'))
        self.filled_toggle.setCheckable(True)
        self.filled_toggle.setAccessibleName(tr('实心球标'))
        self.filled_toggle.toggled.connect(self._on_filled_toggled)
        layout.addWidget(self.filled_toggle)

        self.renumber_button = QPushButton(tr('重新编号'))
        self.renumber_button.setToolTip(tr('把本页球标按现有顺序重新编号'))
        self.renumber_button.clicked.connect(self.renumber_current_page)
        layout.addWidget(self.renumber_button)

        self.clear_button = QPushButton(tr('清除本页'))
        self.clear_button.setToolTip(tr('删除本页全部球标'))
        self.clear_button.clicked.connect(self.clear_current_page)
        layout.addWidget(self.clear_button)

        close = QPushButton(tr('收起'))
        close.setObjectName('closeBtn')
        close.setAccessibleName(tr('收起球标工具'))
        close.clicked.connect(lambda: self.set_active(False))
        layout.addWidget(close)
        bar.hide()
        return bar

    # ------------------------------------------------------------- settings
    def _refresh_color_button(self):
        self.color_button.setText(self.default_color.name().upper())
        dark = balloons.contrast_color(self.default_color.getRgbF()[:3])[0] < .5
        set_theme_style(self.color_button, f"QPushButton {{ background: {self.default_color.name()}; "
                                           f"color: {'#222222' if dark else '#FFFFFF'}; }}")

    def _choose_color(self):
        chosen = QColorDialog.getColor(self.default_color, self.host, tr('球标颜色'))
        if chosen.isValid():
            self.default_color = chosen
            self._refresh_color_button()
            self._sync_overlay()

    def _on_start_number(self, value):
        self.next_number = value
        self.next_sub_number = 1

    def _on_leader_toggled(self, checked):
        self.leader_enabled = checked
        self.leader_combo.setVisible(checked)
        self.leader_start = None
        self._sync_overlay()

    def _on_leader_style(self, _index):
        self.leader_style = self.leader_combo.currentData()
        self._sync_overlay()

    def _on_special_toggled(self, checked):
        self.special_mode = checked
        if checked:
            self.next_sub_number = self._next_free_sub_number(self.next_number)
        else:
            self.next_number += 1
            self.next_sub_number = 1
        self._sync_overlay()

    def _on_format_changed(self, _index):
        self.number_format = self.format_combo.currentData()
        self._sync_overlay()

    def _on_size_changed(self, value):
        self.default_size = value
        self._sync_overlay()

    def _on_filled_toggled(self, checked):
        self.default_filled = checked
        self._sync_overlay()

    # ------------------------------------------------------------ page state
    def _page_balloons(self, index):
        """Balloons already stored on one workspace page."""
        if index is None or not 0 <= index < len(self.host.ws.pages):
            return []
        summary = self.host.store.cached_annotations(self.host.ws.pages[index])
        if not summary:
            return []
        return [item for item in summary.get('annotations', ()) if item.get('balloon')]

    def _next_free_number(self, index):
        if self.special_mode:
            # Sub-numbering keeps the main number fixed: 1-1, 1-2, 1-3 …
            return self.next_number if self.next_number <= balloons.MAX_NUMBER else None
        used = {item['balloon']['number'] for item in self._page_balloons(index)
                if item['balloon']['number_format'] == self.number_format}
        number = self.next_number
        while number <= balloons.MAX_NUMBER and number in used:
            number += 1
        return number if number <= balloons.MAX_NUMBER else None

    def _next_free_sub_number(self, number, index=None):
        if index is None:
            index = self.host.ws.preview_index()
        used = {item['balloon']['sub_number'] for item in self._page_balloons(index)
                if item['balloon']['number'] == number and item['balloon']['sub_number'] is not None}
        sub = 1
        while sub <= balloons.MAX_SUB_NUMBER and sub in used:
            sub += 1
        return sub if sub <= balloons.MAX_SUB_NUMBER else None

    def _default_settings(self, index, bubble, target):
        number = self._next_free_number(index)
        if number is None:
            return None
        sub_number = self._next_free_sub_number(number, index) if self.special_mode else None
        if self.special_mode and sub_number is None:
            return None
        return balloons.normalize_settings(dict(
            number=number, sub_number=sub_number, number_format=self.number_format,
            size=self.default_size, color=tuple(self.default_color.getRgbF()[:3]),
            filled=self.default_filled, plain_number=self.default_plain,
            leader_style=self.leader_style if self.leader_enabled else None,
            bubble=bubble, target=target))

    # ------------------------------------------------------------- activation
    def set_active(self, active):
        if self.view is None:
            return
        active = bool(active) and bool(self.host.ws.pages)
        if active and not self.host._allow_operation("annotate"):
            self.toggle.blockSignals(True)
            self.toggle.setChecked(False)
            self.toggle.blockSignals(False)
            return
        self.active = active
        self.leader_start = self.cursor = self.selected = self.drag = None
        if self.toggle.isChecked() != active:
            self.toggle.blockSignals(True)
            self.toggle.setChecked(active)
            self.toggle.blockSignals(False)
        if active:
            index = self.host.ws.preview_index()
            self.next_number = self.start_number.value()
            self.next_sub_number = 1 if not self.special_mode else self._next_free_sub_number(self.next_number)
            self.bar.adjustSize()
            self._position_bar()
            self.bar.show()
            self.bar.raise_()
            self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.bar.hide()
            self.view.viewport().unsetCursor()
            self._remove_overlay()
        self._sync_overlay()

    def _position_bar(self):
        if not self.active or self.bar is None:
            return
        self.bar.adjustSize()
        self.bar.move(8, 8)

    def _remove_overlay(self):
        if self.overlay is not None and self.overlay.scene() is not None:
            self.overlay.scene().removeItem(self.overlay)
        self.overlay = None

    def shutdown(self):
        """Detach from the canvas before the window tears its widgets down."""
        self.active = False
        self.leader_start = self.cursor = self.selected = self.drag = None
        self._remove_overlay()
        try:
            self.view.view_changed.disconnect(self._sync_overlay)
            self.view.removeEventFilter(self)
            self.view.viewport().removeEventFilter(self)
        except (RuntimeError, TypeError):
            pass
        if self.bar is not None:
            self.bar.hide()
            self.bar.setParent(None)
            self.bar.deleteLater()
            self.bar = None
        self.view = None

    def _sync_overlay(self):
        if not self.active or self.view is None or not self.view.isVisible():
            self._remove_overlay()
            return
        if self.overlay is None:
            self.overlay = BalloonOverlay(self)
            self.view.scene().addItem(self.overlay)
        self.overlay.update_geometry()
        self._position_bar()

    # ------------------------------------------------------------ coordinates
    def _matrix(self, index):
        import pymupdf as p
        summary = self.host.store.cached_annotations(self.host.ws.pages[index])
        if summary is None:
            return None
        return p.Matrix(summary['matrix'])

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
        index = self.view.page_at_point(scene_point)
        if not 0 <= index < len(self.view.page_rects):
            return None
        if not self.view.page_rects[index].contains(scene_point):
            return None
        return index

    # ---------------------------------------------------------------- commit
    def _commit(self, kind, index, settings=None, *, annotation_id="", text=""):
        if getattr(self.host, "_task_dialog", None) is not None:
            return False
        if not self.host._allow_operation("annotate"):
            return False
        ref = self.host.ws.pages[index]
        details = tuple(sorted((settings or {}).items()))
        edit = PageEdit(kind, details=details, annotation_id=annotation_id, text=text)
        return self.host.annotation_tools.commit(edit, page_index=index, expected_ref=ref)

    def _add(self, index, bubble, target):
        settings = self._default_settings(index, bubble, target)
        if settings is None:
            self.host.statusBar().showMessage(tr('编号已达上限，请调整起始编号。'), 4000)
            return False
        identifier = "zhixu-balloon-" + uuid.uuid4().hex
        if self._commit('balloon', index, settings, annotation_id=identifier):
            if self.special_mode:
                self.next_sub_number = settings['sub_number'] + 1 if settings['sub_number'] else 1
            else:
                self.next_number = settings['number'] + 1
                self.next_sub_number = 1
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
            tx, ty = settings['target']
            if settings['leader_style'] and math.hypot(point[0] - tx, point[1] - ty) <= 6:
                return item['id'], 'target'
        return None

    def eventFilter(self, watched, event):
        if not self.active or self.view is None:
            return False
        if watched not in (self.view, self.view.viewport()):
            return False
        kind = event.type()
        if kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            if self.leader_start is not None or self.drag is not None:
                self.leader_start = self.drag = None
                self._sync_overlay()
                return True
            return False
        if watched is not self.view.viewport():
            return False
        if kind == QEvent.Type.MouseMove:
            scene = self.view.mapToScene(event.position().toPoint())
            self.cursor = scene
            if self.drag is not None:
                self._drag_to(scene)
                return True
            self._sync_overlay()
            return False
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            scene = self.view.mapToScene(event.position().toPoint())
            index = self._page_at(scene)
            if index is None:
                return False
            hit = self._hit(index, scene)
            if hit is not None:
                # Grabbing an existing balloon always wins over placing a new
                # one, so balloons stay adjustable while leader mode is on.
                self.selected = hit[0]
                self.drag = dict(index=index, identifier=hit[0], part=hit[1],
                                 start=self._canonical(index, scene),
                                 original=self._settings_of(index, hit[0]))
                return True
            point = self._canonical(index, scene)
            if point is None:
                return True  # The page's annotation geometry is not ready yet.
            if self.leader_enabled:
                if self.leader_start is None:
                    self.leader_start = (index, point)
                    return True
                start_index, target = self.leader_start
                self.leader_start = None
                if start_index != index:
                    self.host.statusBar().showMessage(tr('引线起点与球标须在同一页。'), 4000)
                    return True
                size = self.default_size
                dx = point[0] - target[0]
                bubble = (point[0] + (size / 2 if dx >= 0 else -size / 2), point[1])
                self._add(index, bubble, target)
                return True
            self._add(index, point, point)
            return True
        if kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            if self.drag is not None:
                drag, self.drag = self.drag, None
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
        drag['details'] = details
        drag['preview'] = {**original, **details}
        self._sync_overlay()

    def _finish_drag(self, drag):
        details = drag.get('details')
        if not details or drag['original'] is None:
            return
        if all(math.isclose(details[key][0], drag['original'][key][0], abs_tol=0.01)
               and math.isclose(details[key][1], drag['original'][key][1], abs_tol=0.01)
               for key in details):
            return
        self._commit('balloon_move', drag['index'], details, annotation_id=drag['identifier'])

    # ----------------------------------------------------------------- edit
    def edit_balloon(self, index, identifier):
        settings = self._settings_of(index, identifier)
        if settings is None:
            return
        dialog = BalloonDialog(self.host, settings)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return
        if dialog.delete_requested:
            self.host.annotation_tools.commit(
                PageEdit('delete', annotation_id=identifier), page_index=index)
        elif dialog.result_settings:
            merged = dict(settings)
            merged.update(dialog.result_settings)
            merged.setdefault('note', settings.get('note', ''))
            self._commit('balloon_update', index, merged, annotation_id=identifier)
        dialog.deleteLater()

    def delete_selected(self):
        if not self.selected:
            return False
        index = self.host.ws.preview_index()
        if index is None or self._settings_of(index, self.selected) is None:
            self.selected = None
            return False
        identifier, self.selected = self.selected, None
        return self.host.annotation_tools.commit(
            PageEdit('delete', annotation_id=identifier), page_index=index)

    # ------------------------------------------------------------- bulk ops
    def renumber_current_page(self):
        index = self.host.ws.preview_index()
        if index is None:
            return
        items = self._page_balloons(index)
        if not items:
            self.host.statusBar().showMessage(tr('本页没有球标。'), 3000)
            return
        start = self.start_number.value()
        order = sorted(items, key=lambda item: (item['balloon']['number'],
                                                item['balloon']['sub_number'] or 0))
        numbers = sorted({item['balloon']['number'] for item in order})
        if start + len(numbers) - 1 > balloons.MAX_NUMBER:
            self.host.statusBar().showMessage(tr('编号已达上限，请调整起始编号。'), 4000)
            return
        mapping = {number: start + offset for offset, number in enumerate(numbers)}
        for item in order:
            settings = dict(item['balloon'])
            if settings['number'] == mapping[settings['number']]:
                continue
            settings['number'] = mapping[settings['number']]
            self._commit('balloon_update', index, settings, annotation_id=item['id'])
        self.next_number = start + len(numbers)
        self.next_sub_number = 1

    def clear_current_page(self):
        index = self.host.ws.preview_index()
        if index is None:
            return
        items = self._page_balloons(index)
        if not items:
            self.host.statusBar().showMessage(tr('本页没有球标。'), 3000)
            return
        answer = QMessageBox.question(self.host, tr('清除本页球标'),
                                      tr('确定删除本页的 {n} 个球标？').format(n=len(items)))
        if answer != QMessageBox.StandardButton.Yes:
            return
        for item in items:
            self.host.annotation_tools.commit(
                PageEdit('delete', annotation_id=item['id']), page_index=index)
        self.selected = None
        self.next_number = self.start_number.value()
        self.next_sub_number = 1

    # ----------------------------------------------------------------- paint
    def paint_preview(self, painter):
        """Draw the pending balloon and leader while the user aims."""
        if not self.active or self.view is None:
            return
        index = self.host.ws.preview_index()
        if index is None:
            return
        if self.drag is not None and self.drag.get('preview'):
            # Show the dragged balloon where it would land; the committed
            # annotation underneath stays put until the mouse is released.
            draw_balloon(painter, self, self.drag['index'], self.drag['preview'], alpha=150)
            return
        if self.cursor is None:
            return
        point = self._canonical(index, self.cursor)
        if point is None:
            return
        preview = None
        if self.leader_enabled and self.leader_start is not None:
            start_index, target = self.leader_start
            if start_index == index:
                size = self.default_size
                dx = point[0] - target[0]
                bubble = (point[0] + (size / 2 if dx >= 0 else -size / 2), point[1])
                preview = self._default_settings(index, bubble, target)
        elif not self.leader_enabled:
            preview = self._default_settings(index, point, point)
        if preview is None:
            return
        draw_balloon(painter, self, index, preview, alpha=140)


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
    scale = tools.view.transform().m11()
    radius = balloons.radius_of(settings) * scale
    if not settings['plain_number']:
        if settings['filled']:
            fill = QColor(color)
            fill.setAlpha(alpha)
            painter.setBrush(fill)
        else:
            painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(centre, radius, radius)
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
    if not settings['plain_number'] and settings['filled']:
        ink = QColor.fromRgbF(*balloons.contrast_color(settings['color']))
    ink.setAlpha(alpha)
    painter.setPen(QPen(ink))
    painter.drawText(QPointF(centre.x() - width / 2,
                             centre.y() + metrics.capHeight() / 2), text)
