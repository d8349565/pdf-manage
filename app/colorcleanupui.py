"""A focused cleanup workbench; draft marks never change the source workspace."""
from app.i18n import tr
from dataclasses import replace
import math
from pathlib import Path
from threading import Event

from PIL import Image, ImageChops, ImageStat
from PyQt6.QtCore import (QEvent, QObject, QPoint, QPointF, QRect, QRectF, QRunnable,
                         QSize, Qt, QThreadPool, QTimer, pyqtSignal)
from PyQt6.QtGui import (QBrush, QColor, QCursor, QFontMetrics, QIcon, QImage, QPainter,
                         QPainterPath, QPen, QPixmap, QPolygonF)
from PyQt6.QtWidgets import (QAbstractSpinBox, QApplication, QButtonGroup, QCheckBox, QDialog,
    QFrame, QHBoxLayout, QLabel, QLayout, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPushButton, QScrollArea, QSizePolicy, QSlider, QStyle, QStyleOptionButton, QStylePainter,
    QVBoxLayout, QWidget)

from app.colorcleanup import (ANNOT_TYPES, CleanupSettings, CleanupZones, PreviewSession, plan_page,
                             prepare_cleanup, resolve_cleanup_mode, validate_color, zone_masks)
from app.icons import toolbar_icon
from app.output import OperationCancelled, check_cancel
from app.pagetoolsui import ClearComboBox, PageScope
from app.pdfio import PdfError, WriteOptions
from app.progress import run_operation
from app.themes import scaled_font_pixels, set_theme_style, ui_color
from app.workspace import page_intervals, preferred_scope


PRESET_RED = (210, 25, 45)
PRESET_BLUE = (30, 65, 210)
LOUPE_GRID = 11
LOUPE_CELL = 11
_ALT_BLOCKING_MODIFIERS = (
    Qt.KeyboardModifier.ControlModifier
    | Qt.KeyboardModifier.ShiftModifier
    | Qt.KeyboardModifier.MetaModifier
)


def _annot_type_label(kind):
    labels = {
        '直线': tr('直线'), '方框': tr('方框'), '圆圈': tr('圆圈'),
        '多边形': tr('多边形'), '折线': tr('折线'), '高亮': tr('高亮'),
        '下划线': tr('下划线'), '波浪线': tr('波浪线'), '删除线': tr('删除线'),
        '墨迹': tr('墨迹'),
    }
    return labels.get(kind, kind)


class _ElidedLabel(QLabel):
    """Single-line label that elides overflow with an ellipsis while keeping the full tooltip."""

    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self._full_text = text
        if text:
            self.setToolTip(text)

    def setFullText(self, text):
        self._full_text = text
        self.setToolTip(text)
        self._apply_elide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_elide()

    def _apply_elide(self):
        avail = self.contentsRect().width()
        if avail <= 0:
            super().setText(self._full_text)
        else:
            super().setText(QFontMetrics(self.font()).elidedText(
                self._full_text, Qt.TextElideMode.ElideRight, avail))


def _color_hex(color):
    return f'#{color[0]:02X}{color[1]:02X}{color[2]:02X}'


def _colors_close(first, second, threshold=3):
    return all(abs(a - b) <= threshold for a, b in zip(first, second))


def _is_chromatic(color):
    return max(color) - min(color) >= 12


def _swatch_icon(rgb, size=14):
    dpr = 2
    canvas = QPixmap(size * dpr, size * dpr)
    canvas.setDevicePixelRatio(dpr)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    fill = QColor(*rgb)
    luminance = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
    rim = QColor(0, 0, 0, 90) if luminance > 155 else QColor(255, 255, 255, 165)
    margin = 1.5
    painter.setPen(QPen(rim, 1.2))
    painter.setBrush(fill)
    painter.drawEllipse(QRectF(margin, margin, size - margin * 2, size - margin * 2))
    painter.end()
    return QIcon(canvas)


class _FlowLayout(QLayout):
    """Single-row-aligned wrapping layout so color chips never widen compact dialogs."""

    def __init__(self, parent=None, *, spacing=6):
        super().__init__(parent)
        self._items = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._layout(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._layout(rect, apply=True)

    def sizeHint(self):
        margins = self.contentsMargins()
        width = margins.left() + margins.right()
        height = 0
        visible = [item for item in self._items if not item.isEmpty()]
        for i, item in enumerate(visible):
            hint = item.sizeHint()
            width += hint.width() + (self._spacing if i else 0)
            height = max(height, hint.height())
        return QSize(width, height + margins.top() + margins.bottom())

    def minimumSize(self):
        margins = self.contentsMargins()
        min_w, min_h = 0, 0
        for item in self._items:
            if item.isEmpty():
                continue
            size = item.minimumSize()
            min_w = max(min_w, size.width())
            min_h = max(min_h, size.height())
        return QSize(min_w + margins.left() + margins.right(), min_h + margins.top() + margins.bottom())

    def _layout(self, rect, *, apply):
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        rows, current_row = [], []
        x = area.x()
        for item in self._items:
            if item.isEmpty():
                continue
            hint = item.sizeHint()
            if current_row and x + hint.width() > area.right() + 1:
                rows.append(current_row)
                current_row = []
                x = area.x()
            current_row.append((item, hint))
            x += hint.width() + self._spacing
        if current_row:
            rows.append(current_row)
        y = area.y()
        for row_index, row in enumerate(rows):
            if row_index:
                y += self._spacing
            row_height = max(hint.height() for _, hint in row)
            x = area.x()
            for item, hint in row:
                if apply:
                    widget = item.widget()
                    if isinstance(widget, QLabel):
                        top = y + (row_height - hint.height()) // 2
                        item.setGeometry(QRect(x, top, hint.width(), hint.height()))
                    else:
                        item.setGeometry(QRect(x, y, hint.width(), row_height))
                x += hint.width() + self._spacing
            y += row_height
        return (y - rect.y()) + margins.bottom()


class _ColorChipButton(QPushButton):
    """Compact picked-color chip with filled swatch, hex value and vector remove glyph."""

    def __init__(self, rgb, parent=None):
        self.rgb = tuple(rgb)
        self._hex = _color_hex(self.rgb)
        super().__init__(self._hex, parent)
        self.setObjectName('colorChip')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        tip = tr('点击移除已取颜色 {p0}（RGB {p1}）', p0=self._hex, p1=f'{self.rgb[0]}, {self.rgb[1]}, {self.rgb[2]}')
        self.setToolTip(tip)
        self.setAccessibleName(tip)

    def sizeHint(self):
        base = super().sizeHint()
        return QSize(base.width() + 34, base.height())

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, event):
        painter = QStylePainter(self)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ''
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        cy = rect.height() / 2
        dot = 11.0
        dot_x = 9.0
        fill = QColor(*self.rgb)
        luminance = 0.299 * self.rgb[0] + 0.587 * self.rgb[1] + 0.114 * self.rgb[2]
        rim = QColor(0, 0, 0, 90) if luminance > 155 else QColor(255, 255, 255, 165)
        painter.setPen(QPen(rim, 1.1))
        painter.setBrush(fill)
        painter.drawEllipse(QRectF(dot_x, cy - dot / 2, dot, dot))

        text_x = round(dot_x + dot + 6)
        close_size = 7.0
        close_x = rect.width() - 10.0 - close_size
        text_rect = QRectF(text_x, 0, max(0.0, close_x - 6 - text_x), rect.height())
        painter.setPen(QColor(ui_color('text')))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self._hex)

        close_color = QColor(ui_color('text') if self.underMouse() else ui_color('muted'))
        pen = QPen(close_color, 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        top = cy - close_size / 2
        painter.drawLine(QPointF(close_x, top), QPointF(close_x + close_size, top + close_size))
        painter.drawLine(QPointF(close_x + close_size, top), QPointF(close_x, top + close_size))


def _qimage(image):
    image = image.convert('RGB')
    data = image.tobytes()
    return QImage(data, image.width, image.height, image.width * 3,
                  QImage.Format.Format_RGB888).copy()


def _pil(image):
    image = image.convertToFormat(QImage.Format.Format_RGB888)
    return Image.frombytes('RGB', (image.width(), image.height()),
        image.constBits().asstring(image.sizeInBytes()), 'raw', 'RGB', image.bytesPerLine(), 1)


class CleanupCanvas(QWidget):
    zone_added = pyqtSignal(str, object)
    picked = pyqtSignal(object)
    pan_delta = pyqtSignal(object)
    gesture_changed = pyqtSignal(bool)

    def __init__(self):
        super().__init__()
        self.image, self.source, self.pick_image = QImage(), QImage(), QImage()
        self.zones = CleanupZones()
        self.page_size, self.scale = (595., 842.), 1.
        self.role, self.shape, self.radius = 'move', 'brush', .01
        self.drag, self.pan_position, self.hover = [], None, None
        self.live, self.clip, self.clip_key = QImage(), QImage(), None
        self._has_clip = False
        self.live_color = QColor('white')
        self.live_brush_image = QImage()
        self.editable, self.show_live, self.temp_pick = False, True, False
        self._scaled_key, self._scaled = None, QPixmap()
        self._last_hover_rect = QRect()
        self._last_drag_rect = QRect()
        self.setMinimumSize(1, 1)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(tr('清理画布，可移动、擦除或标记保留；Ctrl 加滚轮缩放'))

    def is_picking(self):
        return self.role == 'pick' or self.temp_pick

    def sync_hover_dirty(self):
        self._last_hover_rect = self._last_hover_rect.united(self._hover_dirty_rect(self.hover))

    def set_temp_pick(self, active):
        active = bool(active)
        if self.temp_pick == active:
            return
        self.temp_pick = active
        if active:
            visible = self.visibleRegion()
            global_pos = QCursor.pos()
            cursor_local = QPointF(self.mapFromGlobal(global_pos))
            if not visible.isEmpty() and visible.contains(cursor_local.toPoint()):
                self.hover = cursor_local
            else:
                under = QApplication.widgetAt(global_pos)
                over_sibling = under is not None and under.window() is self.window() and under is not self
                if over_sibling or (self.hover is not None and (visible.isEmpty() or not visible.contains(self.hover.toPoint()))):
                    self.hover = None
        self.sync_hover_dirty()
        self._sync_cursor(self.hover)
        self.update()

    def _pick_source(self):
        return self.pick_image if not self.pick_image.isNull() else self.source

    def _sample_pixel(self, position):
        source = self._pick_source()
        area = self.area()
        if source.isNull() or position is None or not area.contains(position):
            return None
        point = self.point(position)
        px = min(source.width() - 1, max(0, int(point[0] * source.width())))
        py = min(source.height() - 1, max(0, int(point[1] * source.height())))
        color = source.pixelColor(px, py)
        return px, py, (color.red(), color.green(), color.blue())

    def _sync_cursor(self, position=None):
        if self.pan_position is not None:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        inside = position is not None and self.area().contains(position)
        if self.editable and self.is_picking():
            self.setCursor(Qt.CursorShape.CrossCursor)
        elif self.editable and self.role in ('erase', 'keep') and self.shape == 'brush' and inside:
            self.setCursor(Qt.CursorShape.BlankCursor)
        elif self.role == 'move':
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.CrossCursor)

    def area(self):
        width, height = (value * self.scale for value in self.page_size)
        return QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height)

    def point(self, position):
        area = self.area()
        return (max(0., min(1., (position.x() - area.x()) / area.width())),
                max(0., min(1., (position.y() - area.y()) / area.height())))

    def clear_live(self):
        self.live = QImage()
        self.update()

    def cancel_gesture(self):
        active = bool(self.drag)
        self.drag, self.pan_position = [], None
        self.clear_live()
        if active:
            self.gesture_changed.emit(False)
        return active

    def _image_point(self, point):
        return QPointF(point[0] * self.image.width(), point[1] * self.image.height())

    def _prepare_live(self):
        if self.live.size() != self.image.size():
            self.live = QImage(self.image.size(), QImage.Format.Format_ARGB32_Premultiplied)
            self.live.fill(Qt.GlobalColor.transparent)
        has_clip = (
            self.zones.region != (0., 0., 1., 1.)
            or (self.role == 'erase' and bool(self.zones.protected or self.zones.protected_ellipses or self.zones.strokes))
        )
        self._has_clip = has_clip
        if not has_clip:
            self.clip, self.clip_key = QImage(), None
            return
        key = (self.image.width(), self.image.height(), self.role, self.zones.region,
               self.zones.protected, self.zones.protected_ellipses, self.zones.strokes)
        if key != self.clip_key:
            zones = self.zones if self.role == 'erase' else CleanupZones(region=self.zones.region)
            allowed, _ = zone_masks((self.image.width(), self.image.height()), zones)
            alpha = Image.new('RGBA', allowed.size, (255, 255, 255, 0))
            alpha.putalpha(allowed)
            data = alpha.tobytes()
            self.clip = QImage(data, alpha.width, alpha.height, alpha.width * 4,
                               QImage.Format.Format_RGBA8888).convertToFormat(
                                   QImage.Format.Format_ARGB32_Premultiplied)
            self.clip_key = key

    def _image_to_widget_rect(self, img_rect):
        if self.image.isNull():
            return self.rect()
        area = self.area()
        sx = area.width() / max(1, self.image.width())
        sy = area.height() / max(1, self.image.height())
        return QRect(
            math.floor(area.x() + img_rect.x() * sx) - 4,
            math.floor(area.y() + img_rect.y() * sy) - 4,
            math.ceil(img_rect.width() * sx) + 8,
            math.ceil(img_rect.height() * sy) + 8,
        ).intersected(self.rect())

    def _paint_live(self, previous=None, rectangle=None):
        self._prepare_live()
        painter = QPainter(self.live)
        use_texture = (self.role == 'erase' and not self.live_brush_image.isNull()
                       and self.live_brush_image.size() == self.live.size())
        brush = QBrush(self.live_brush_image) if use_texture else QBrush(
            self.live_color if self.role == 'erase' else QColor(20, 101, 192, 75))
        bounds = self.live.rect()
        if rectangle is not None:
            x0, y0, x1, y1 = rectangle
            box = QRectF(x0 * self.image.width(), y0 * self.image.height(),
                         (x1 - x0) * self.image.width(), (y1 - y0) * self.image.height())
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(brush)
            painter.drawEllipse(box) if self.shape == 'ellipse' else painter.drawRect(box)
            dirty_img = box.toAlignedRect().adjusted(-3, -3, 3, 3).intersected(bounds)
        else:
            pen_width = max(1., 2 * self.radius * min(self.image.width(), self.image.height()))
            pen = QPen(brush, pen_width) if use_texture else QPen(brush.color(), pen_width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            end = self._image_point(self.drag[-1])
            if previous:
                start = self._image_point(previous)
                painter.drawLine(start, end)
                pad = math.ceil(pen_width / 2) + 4
                dirty_img = QRect(
                    math.floor(min(start.x(), end.x())) - pad,
                    math.floor(min(start.y(), end.y())) - pad,
                    math.ceil(abs(end.x() - start.x())) + 2 * pad + 1,
                    math.ceil(abs(end.y() - start.y())) + 2 * pad + 1,
                ).intersected(bounds)
            else:
                painter.drawPoint(end)
                pad = math.ceil(pen_width / 2) + 4
                dirty_img = QRect(
                    math.floor(end.x()) - pad, math.floor(end.y()) - pad,
                    2 * pad + 1, 2 * pad + 1,
                ).intersected(bounds)
        if self._has_clip and not self.clip.isNull() and not dirty_img.isEmpty():
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            painter.drawImage(dirty_img, self.clip, dirty_img)
        painter.end()
        if not dirty_img.isEmpty():
            self.update(self._image_to_widget_rect(dirty_img))
        else:
            self.update()

    def drag_rect(self):
        start, end = self.drag[0], self.drag[-1]
        if self.shape == 'ellipse' and self.role != 'region':
            width, height = self.page_size
            side = min(abs(end[0] - start[0]) * width, abs(end[1] - start[1]) * height)
            end = (start[0] + math.copysign(side / width, end[0] - start[0]),
                   start[1] + math.copysign(side / height, end[1] - start[1]))
        return min(start[0], end[0]), min(start[1], end[1]), max(start[0], end[0]), max(start[1], end[1])

    @staticmethod
    def draw_stroke(painter, area, radius, points):
        pen = QPen(QColor(20, 101, 192, 85), radius * min(area.width(), area.height()) * 2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        line = QPolygonF([QPointF(area.x() + x * area.width(), area.y() + y * area.height()) for x, y in points])
        painter.drawPoint(line[0]) if len(points) == 1 else painter.drawPolyline(line)

    def paintEvent(self, event):
        painter = QPainter(self)
        dirty = QRectF(event.rect())
        painter.fillRect(event.rect(), QColor(ui_color('canvas')))
        area = self.area()
        target = area.intersected(dirty)
        if not target.isEmpty():
            painter.fillRect(target, QColor('white'))
        if self.image.isNull():
            painter.setPen(QColor(ui_color('muted')))
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, tr('正在生成清理预览…'))
            return
        if not target.isEmpty():
            painter.save()
            painter.setClipRect(target)
            dpr = painter.device().devicePixelRatioF()
            key = (self.image.cacheKey(), round(area.width() * dpr), round(area.height() * dpr), dpr)
            if key[1] * key[2] > 8_000_000:
                self._scaled, self._scaled_key = QPixmap(), None
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(area, self.image)
            else:
                if key != self._scaled_key:
                    scaled_img = self.image.scaled(max(1, key[1]), max(1, key[2]),
                        Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
                    self._scaled = QPixmap.fromImage(scaled_img)
                    self._scaled.setDevicePixelRatio(dpr)
                    self._scaled_key = key
                if not self._scaled.isNull():
                    painter.drawPixmap(area, self._scaled, QRectF(0, 0, self._scaled.width(), self._scaled.height()))
            if self.show_live and not self.live.isNull():
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(area, self.live)
            painter.restore()
        painter.setPen(QPen(QColor(ui_color('border')), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(area)
        def box(values):
            x0, y0, x1, y1 = values
            return QRectF(area.x() + x0 * area.width(), area.y() + y0 * area.height(),
                          (x1 - x0) * area.width(), (y1 - y0) * area.height())
        if self.zones.region != (0., 0., 1., 1.):
            painter.setPen(QPen(QColor('#0F766E'), 1, Qt.PenStyle.DashLine))
            painter.drawRect(box(self.zones.region))
        if self.role == 'keep':
            painter.setPen(QPen(QColor('#1465c0'), 1.5))
            painter.setBrush(QColor(20, 101, 192, 35))
            for rect in self.zones.protected:
                painter.drawRect(box(rect))
            for rect in self.zones.protected_ellipses:
                painter.drawEllipse(box(rect))
            for radius, points in self.zones.strokes:
                self.draw_stroke(painter, area, radius, points)
        if self.drag and (self.shape != 'brush' or self.role == 'region'):
            painter.setPen(QPen(QColor('#0F766E'), 1.5, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            selection = box(self.drag_rect())
            painter.drawEllipse(selection) if self.shape == 'ellipse' and self.role != 'region' else painter.drawRect(selection)
        if self.editable and not self.temp_pick and self.hover is not None and area.contains(self.hover) and self.role in ('erase', 'keep') and self.shape == 'brush':
            radius = max(1., self.radius * min(area.width(), area.height()))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            for color, width in ((QColor('white'), 3), (QColor('#0F766E'), 1)):
                painter.setPen(QPen(color, width))
                painter.drawEllipse(self.hover, radius, radius)
            self._last_hover_rect = self._hover_dirty_rect(self.hover)
        if self.editable and self.is_picking() and self.hover is not None and area.contains(self.hover):
            self._paint_loupe(painter)
            self._last_hover_rect = self._hover_dirty_rect(self.hover)

    def _paint_loupe(self, painter):
        sampled = self._sample_pixel(self.hover)
        if sampled is None:
            return
        px, py, rgb = sampled
        source = self._pick_source()
        hex_text = _color_hex(rgb)
        chromatic = _is_chromatic(rgb)
        note = '' if chromatic else tr('需彩色')

        font = self.font()
        font.setPixelSize(scaled_font_pixels(12))
        painter.setFont(font)
        fm = QFontMetrics(font)

        grid_side = LOUPE_GRID * LOUPE_CELL
        pad = 6
        swatch_size = 13
        footer_h = max(24, fm.height() + 8)
        footer_content_w = swatch_size + 6 + fm.horizontalAdvance(hex_text)
        if note:
            footer_content_w += 6 + fm.horizontalAdvance(note)
        card_w = max(grid_side + pad * 2, footer_content_w + pad * 2 + 2)
        card_h = pad + grid_side + 4 + footer_h + 2

        visible = QRectF(self.visibleRegion().boundingRect())
        if visible.isEmpty():
            visible = QRectF(self.rect())
        margin = 10.0
        offset = 18.0
        lx = self.hover.x() + offset
        ly = self.hover.y() + offset
        if lx + card_w > visible.right() - margin:
            lx = self.hover.x() - offset - card_w
        if ly + card_h > visible.bottom() - margin:
            ly = self.hover.y() - offset - card_h
        lx = max(visible.left() + margin, min(lx, visible.right() - margin - card_w))
        ly = max(visible.top() + margin, min(ly, visible.bottom() - margin - card_h))
        card = QRectF(round(lx), round(ly), card_w, card_h)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for spread, y_off, alpha in ((2.0, 3.0, 24), (1.0, 1.5, 16)):
            shadow = QPainterPath()
            shadow.addRoundedRect(card.adjusted(-spread, y_off - spread / 2, spread, y_off + spread), 9, 9)
            painter.fillPath(shadow, QColor(0, 0, 0, alpha))
        body = QPainterPath()
        body.addRoundedRect(card, 8, 8)
        painter.fillPath(body, QColor(ui_color('surface')))
        painter.setPen(QPen(QColor(ui_color('strong_border')), 1))
        painter.drawPath(body)

        grid_x = card.x() + (card_w - grid_side) / 2
        grid_y = card.y() + pad
        grid_rect = QRectF(grid_x, grid_y, grid_side, grid_side)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        half = LOUPE_GRID // 2
        width, height = source.width(), source.height()
        fallback = QColor(ui_color('canvas'))
        for dy in range(-half, half + 1):
            sy = py + dy
            for dx in range(-half, half + 1):
                sx = px + dx
                cell_color = source.pixelColor(sx, sy) if 0 <= sx < width and 0 <= sy < height else fallback
                painter.fillRect(
                    QRectF(grid_x + (dx + half) * LOUPE_CELL, grid_y + (dy + half) * LOUPE_CELL, LOUPE_CELL, LOUPE_CELL),
                    cell_color,
                )
        painter.setPen(QPen(QColor(128, 128, 128, 46), 1))
        for i in range(1, LOUPE_GRID):
            gx = grid_x + i * LOUPE_CELL
            gy = grid_y + i * LOUPE_CELL
            painter.drawLine(QPointF(gx, grid_y), QPointF(gx, grid_y + grid_side))
            painter.drawLine(QPointF(grid_x, gy), QPointF(grid_x + grid_side, gy))
        painter.setPen(QPen(QColor(ui_color('border')), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(grid_rect)

        center = QRectF(grid_x + half * LOUPE_CELL, grid_y + half * LOUPE_CELL, LOUPE_CELL, LOUPE_CELL)
        painter.setPen(QPen(QColor('#111827'), 2))
        painter.drawRect(center.adjusted(-0.5, -0.5, 0.5, 0.5))
        painter.setPen(QPen(QColor('#FFFFFF'), 1))
        painter.drawRect(center.adjusted(0.5, 0.5, -0.5, -0.5))

        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        footer_y = grid_rect.bottom() + 4
        sw_x = card.x() + pad + 1
        sw_y = footer_y + (footer_h - swatch_size) / 2
        luminance = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
        rim = QColor(0, 0, 0, 90) if luminance > 155 else QColor(255, 255, 255, 165)
        painter.setPen(QPen(rim, 1.1))
        painter.setBrush(QColor(*rgb))
        painter.drawRoundedRect(QRectF(sw_x, sw_y, swatch_size, swatch_size), 3, 3)

        hex_x = sw_x + swatch_size + 6
        hex_w = fm.horizontalAdvance(hex_text)
        painter.setPen(QColor(ui_color('text') if chromatic else ui_color('muted')))
        painter.drawText(QRectF(hex_x, footer_y, hex_w + 2, footer_h),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, hex_text)
        if note:
            note_x = hex_x + hex_w + 6
            painter.setPen(QColor(ui_color('warning')))
            painter.drawText(QRectF(note_x, footer_y, card.right() - pad - note_x, footer_h),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, note)
        painter.restore()

    def mousePressEvent(self, event):
        if self.image.isNull() or not self.area().contains(event.position()):
            return super().mousePressEvent(event)
        mods = event.modifiers()
        alt_pick = bool(mods & Qt.KeyboardModifier.AltModifier) and not bool(mods & _ALT_BLOCKING_MODIFIERS)
        if event.button() == Qt.MouseButton.LeftButton and self.editable and (self.is_picking() or alt_pick):
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            sampled = self._sample_pixel(event.position())
            if sampled is not None:
                self.picked.emit(sampled[2])
            return
        if event.button() == Qt.MouseButton.MiddleButton or event.button() == Qt.MouseButton.LeftButton and self.role == 'move':
            self.pan_position = event.globalPosition()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if event.button() != Qt.MouseButton.LeftButton or not self.editable:
            return super().mousePressEvent(event)
        point = self.point(event.position())
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        if self.role in ('erase', 'keep', 'region'):
            self.drag = [point]
            self.gesture_changed.emit(True)
            if self.shape == 'brush' and self.role != 'region':
                self._paint_live()
            self.update()

    def _hover_dirty_rect(self, pos):
        if pos is None:
            return QRect()
        area = self.area()
        if not area.contains(pos):
            return QRect()
        if self.is_picking():
            return self.visibleRegion().boundingRect() or self.rect()
        if self.role in ('erase', 'keep') and self.shape == 'brush':
            r = math.ceil(max(1., self.radius * min(area.width(), area.height()))) + 6
            return QRect(math.floor(pos.x()) - r, math.floor(pos.y()) - r, 2 * r + 2, 2 * r + 2)
        return QRect()

    def _drag_selection_widget_rect(self):
        if not self.drag or (self.shape == 'brush' and self.role != 'region'):
            return QRect()
        area = self.area()
        x0, y0, x1, y1 = self.drag_rect()
        return QRectF(area.x() + x0 * area.width(), area.y() + y0 * area.height(),
                      (x1 - x0) * area.width(), (y1 - y0) * area.height()).toAlignedRect().adjusted(-6, -6, 6, 6)

    def mouseMoveEvent(self, event):
        self.hover = event.position()
        if self.pan_position is not None:
            self.pan_delta.emit(event.globalPosition() - self.pan_position)
            self.pan_position = event.globalPosition()
            return
        dirty = QRect(self._last_hover_rect)
        new_hover = self._hover_dirty_rect(self.hover)
        self._last_hover_rect = new_hover
        dirty = dirty.united(new_hover)
        if self.drag:
            point = self.point(event.position())
            if self.shape == 'brush' and self.role != 'region':
                previous = self.drag[-1]
                area = self.area()
                step_px = math.hypot((point[0] - previous[0]) * area.width(),
                                     (point[1] - previous[1]) * area.height())
                min_step = max(1.5, 0.2 * self.radius * min(area.width(), area.height()))
                if step_px >= min_step:
                    self.drag.append(point)
                    self._paint_live(previous)
            else:
                dirty = dirty.united(self._last_drag_rect)
                if len(self.drag) == 1:
                    self.drag.append(point)
                else:
                    self.drag[-1] = point
                self._last_drag_rect = self._drag_selection_widget_rect()
                dirty = dirty.united(self._last_drag_rect)
        self._sync_cursor(event.position())
        if not dirty.isEmpty():
            self.update(dirty.intersected(self.rect()))

    def mouseReleaseEvent(self, event):
        if self.pan_position is not None:
            self.pan_position = None
            self._sync_cursor(event.position())
            return
        if event.button() != Qt.MouseButton.LeftButton or not self.drag:
            return super().mouseReleaseEvent(event)
        end_point = self.point(event.position())
        brush = self.shape == 'brush' and self.role != 'region'
        if brush:
            previous = self.drag[-1]
            if end_point != previous:
                self.drag.append(end_point)
                self._paint_live(previous)
        else:
            if len(self.drag) == 1:
                self.drag.append(end_point)
            else:
                self.drag[-1] = end_point
        value = (self.radius, tuple(self.drag)) if brush else self.drag_rect()
        valid = brush or value[2] - value[0] > .0001 and value[3] - value[1] > .0001
        if valid:
            if self.role == 'erase' and not brush:
                self._paint_live(rectangle=value)
            self.zone_added.emit(self.role, (self.shape if self.role != 'region' else 'rect', value))
        dirty = QRect(self._last_drag_rect)
        self._last_drag_rect = QRect()
        self.drag = []
        if self.role != 'erase':
            self.clear_live()
        self.gesture_changed.emit(False)
        if not dirty.isEmpty():
            self.update(dirty.intersected(self.rect()))
        elif self.role != 'erase':
            self.update()

    def leaveEvent(self, event):
        dirty = QRect(self._last_hover_rect)
        self._last_hover_rect = QRect()
        self.hover = None
        self.unsetCursor()
        if not dirty.isEmpty():
            self.update(dirty.intersected(self.rect()))
        super().leaveEvent(event)


class _Scope(PageScope):
    def __init__(self, pages, selected, current):
        super().__init__(pages, selected)
        self.current = current
        self.mode.insertItem(0, tr('当前页（第 {p0} 页）', p0=f'{current + 1}'), 'current')
        self.mode.setCurrentIndex(self.mode.findData(preferred_scope(selected, len(pages))))
        self.range.setMaximumWidth(120)

    def sync(self):
        super().sync()
        self.mode.setToolTip(page_intervals(self.selected) if self.mode.currentData() == 'selected' else '')

    def indices(self):
        return [self.current] if self.mode.currentData() == 'current' else super().indices()


class _Signals(QObject):
    ready = pyqtSignal(int, object, str)


class _Preview(QRunnable):
    def __init__(self, store, ref, settings, zones, options, width, token, signals, cancel,
                 cached=None, session=None):
        super().__init__()
        self.store, self.ref, self.settings, self.zones = store, ref, settings, zones
        self.options, self.width, self.token = options, width, token
        self.signals, self.cancel, self.cached, self.session = signals, cancel, cached, session

    def run(self):
        result, error = {}, ''
        mode = self.options['mode']
        try:
            check_cancel(self.cancel.is_set)
            if self.cached and self.cached.get('prepared') is not None:
                result = dict(self.cached)
                result.pop('highlight', None)
                result['original'] = self.store.render_qimage(self.ref, self.width, prepare_annotations=False)
                check_cancel(self.cancel.is_set)
                result['cleaned'] = self.store.render_qimage(result['prepared'], self.width, prepare_annotations=False)
                before, after = _pil(result['original']), _pil(result['cleaned'])
                diff = ImageChops.difference(before, after)
                r, g, b = diff.split()
                result['mask'] = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v else 0)
            else:
                mode = resolve_cleanup_mode(self.store, self.ref, mode, self.cancel.is_set)
                if mode == 'annotations' or self.session is None:
                    selected = self.options['selected']
                    if mode == 'annotations':
                        scan = plan_page(self.store, self.ref, self.settings, self.zones, mode=mode,
                            ocr=self.options['ocr'], cancel=self.cancel.is_set)
                        selected = set(selected) & {a['id'] for a in scan['candidates']}
                    result = plan_page(self.store, self.ref, self.settings, self.zones, mode=mode,
                        selected=selected, ocr=self.options['ocr'], preview=True, preview_width=self.width,
                        cancel=self.cancel.is_set)
                    before, after = result.pop('before'), result.pop('after')
                    result['original'], result['cleaned'] = _qimage(before), _qimage(after)
                    result['selected'] = selected
                    result['prepared'] = self.ref.edited(result['edit']) if result['edit'] else self.ref
                else:
                    result = self.session.preview(self.store, self.ref, self.settings, self.zones,
                        mode=mode, ocr=self.options['ocr'], preview_width=self.width, cancel=self.cancel.is_set)
                    before, after = result.pop('before'), result.pop('after')
                    paper_fill = result.pop('paper_fill', None)
                    result['original'], result['cleaned'] = _qimage(before), _qimage(after)
                    result['paper_fill'] = _qimage(paper_fill) if paper_fill is not None else QImage()
                    result['selected'] = set()
                    result['prepared'] = None
            result['paper_color'] = tuple(ImageStat.Stat(before.resize((64, 64))).median)
            if self.options.get('show_mask'):
                result['highlight'] = _qimage(Image.composite(Image.new('RGB', before.size, '#e6379d'), before, result['mask']))
            check_cancel(self.cancel.is_set)
        except OperationCancelled:
            result = {}
        except Exception as exc:
            error = str(exc)
            result = dict(mode=mode)
            if not self.cancel.is_set():
                try:
                    result['original'] = self.store.render_qimage(self.ref, min(self.width, 1100), prepare_annotations=False)
                except Exception:
                    pass
        self.signals.ready.emit(self.token, result, error)


class ColorCleanupDialog(QDialog):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.workspace, self.pages = host, host.ws, tuple(host.ws.pages)
        self.outline = host.ws.outline
        self.current = host.ws.preview_index() or 0
        self.zones, self.selected, self.history, self.redo_history = {}, {}, [], []
        self.result, self.busy, self.closed, self.saving = {}, False, False, False
        self.generation, self.sample_ready, self.force_ocr = 0, False, False
        self.cancel, self.saved_result = Event(), None
        self.preview_session = PreviewSession()
        self.preset_colors = [PRESET_RED]
        self.picked_colors = []
        self.color = PRESET_RED
        self.current_tool, self.current_shape, self.current_view = 'move', 'brush', 'cleaned'
        self._tool_before_pick = 'move'
        self.zoom_mode, self.zoom_percent, self.render_width = 'page', 100., 1100
        self._zoom_only = False
        self._app_filter_installed = False
        self.setObjectName('colorCleanup')
        self.setWindowTitle(tr('去除彩色笔迹 - 纸序 PDF'))
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        screen = host.screen().availableGeometry()
        self.resize(min(1480, round(screen.width() * .94)), round(screen.height() * .92))
        set_theme_style(self, '''
            QDialog#colorCleanup QPushButton { min-height: 1.2em; padding: 5px 12px; border: 1px solid #D5E2DE; border-radius: 6px; font-size: 13px; }
            QDialog#colorCleanup QPushButton:checked { background: #CCFBF1; border: 1px solid #99B2AC; }
            QDialog#colorCleanup QPushButton#colorChip { min-height: 0px; padding: 4px 10px; border-radius: 6px; font-size: 12px; background: #EEF3F0; border: 1px solid #D7E8E4; }
            QDialog#colorCleanup QPushButton#colorChip:hover { background: #F0FDFA; border: 1px solid #99B2AC; }
            QDialog#colorCleanup QPushButton#colorChipClear { min-height: 0px; padding: 4px 10px; border-radius: 6px; font-size: 12px; }
            QDialog#colorCleanup QComboBox { min-height: 1.2em; padding: 5px 26px 5px 10px; border: 1px solid #D5E2DE; border-radius: 6px; font-size: 13px; }
            QDialog#colorCleanup QLineEdit { min-height: 1.2em; padding: 5px 10px; border: 1px solid #D5E2DE; border-radius: 6px; font-size: 13px; }
            QFrame#cleanupBar { background: #FFFFFF; border: 1px solid #D7E8E4; border-radius: 7px; }
            QLabel#cleanupTitle { font-size: 23px; font-weight: 600; }
            QLabel#cleanupHint { color: #4D6B67; font-size: 12px; }
        ''')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        heading = QHBoxLayout()
        text = QVBoxLayout()
        title = QLabel(tr('去除彩色笔迹')); title.setObjectName('cleanupTitle')
        subtitle = QLabel(tr('先自动清理，再用橡皮擦补一补')); subtitle.setObjectName('cleanupHint')
        text.addWidget(title); text.addWidget(subtitle)
        heading.addLayout(text); heading.addStretch()
        self.previous = self.button(tr('上一页'), 'chevron-left', lambda: self.navigate(-1))
        self.next = self.button(tr('下一页'), 'chevron-right', lambda: self.navigate(1))
        for button in (self.previous, self.next):
            button.setToolTip(button.text()); button.setText(''); button.setFixedWidth(34)
        self.page_label = QLabel()
        for widget in (self.previous, self.page_label, self.next): heading.addWidget(widget)
        heading.addSpacing(14); heading.addWidget(QLabel(tr('处理页码')))
        self.scope = _Scope(self.pages, host.ws.target_indices(), self.current)
        heading.addWidget(self.scope)
        layout.addLayout(heading)
        bar = self.toolbar = QFrame(); bar.setObjectName('cleanupBar')
        bar_layout = QVBoxLayout(bar); bar_layout.setContentsMargins(10, 8, 10, 8); bar_layout.setSpacing(7)
        choices = QHBoxLayout()
        choices.addWidget(QLabel(tr('笔迹颜色')))
        self.red = self.button(tr('红色'), '', lambda: self.toggle_preset_color(PRESET_RED), checkable=True)
        self.blue = self.button(tr('蓝色'), '', lambda: self.toggle_preset_color(PRESET_BLUE), checkable=True)
        for button, rgb in ((self.red, PRESET_RED), (self.blue, PRESET_BLUE)):
            button.setIcon(_swatch_icon(rgb, 14)); choices.addWidget(button)
        self.red.setChecked(True)
        self.pick = self.button(tr('取色'), 'eyedropper', self.toggle_pick_tool, checkable=True)
        self.pick.setToolTip(tr('从页面取色，支持连续添加多种颜色；操作时按住 Alt 可临时取色'))
        choices.addWidget(self.pick)
        self.advanced = self.button(tr('调整效果'), '', self.show_adjustments)
        choices.addWidget(self.advanced); choices.addStretch()
        self.view_buttons = {}
        group = QButtonGroup(self)
        for key, label in (('original', tr('原图')), ('cleaned', tr('清理后'))):
            button = self.button(label, '', lambda checked=False, key=key: self.set_view(key), checkable=True)
            self.view_buttons[key] = button; group.addButton(button); choices.addWidget(button)
        self.view_buttons['cleaned'].setChecked(True)
        self.fit = ClearComboBox()
        self.fit.addItem(tr('适合页面'), 'page'); self.fit.addItem(tr('适合宽度'), 'width'); self.fit.addItem(tr('实际大小'), 'actual')
        self.fit.setAccessibleName(tr('页面适配方式'))
        self.zoom_out = self.button(tr('缩小'), 'zoom-out', lambda: self.set_zoom(self.zoom_percent / 1.25))
        self.zoom_label = QLabel('100%'); self.zoom_label.setMinimumWidth(46); self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.zoom_in = self.button(tr('放大'), 'zoom-in', lambda: self.set_zoom(self.zoom_percent * 1.25))
        for button in (self.zoom_out, self.zoom_in):
            button.setToolTip(button.text()); button.setText(''); button.setFixedWidth(34)
        bar_layout.addLayout(choices)
        self.picked_bar = QWidget(); self.picked_bar.setObjectName('cleanupPickedBar')
        set_theme_style(self.picked_bar, 'QWidget#cleanupPickedBar {background: transparent; border: none;}')
        self.picked_layout = _FlowLayout(self.picked_bar, spacing=6)
        self.picked_label = QLabel(tr('已取颜色'), self.picked_bar); self.picked_label.setObjectName('cleanupHint')
        self.picked_label.hide()
        self.picked_chips = []
        self.clear_picked = QPushButton(tr('清空取色'), self.picked_bar)
        self.clear_picked.setObjectName('colorChipClear')
        self.clear_picked.setAccessibleName(tr('清空取色'))
        self.clear_picked.clicked.connect(self.clear_picked_colors)
        self.clear_picked.hide()
        bar_layout.addWidget(self.picked_bar); self.picked_bar.hide()
        tools = QHBoxLayout()
        self.tool_buttons = {}; self.tool_group = QButtonGroup(self)
        for key, label, icon in (('move', tr('移动'), 'hand'), ('erase', tr('擦除'), 'eraser'), ('keep', tr('保留内容'), 'pen')):
            button = self.button(label, icon, lambda checked=False, key=key: self.set_tool(key), checkable=True)
            self.tool_buttons[key] = button; self.tool_group.addButton(button); tools.addWidget(button)
        self.tool_buttons['move'].setChecked(True)
        tools.addSpacing(14)
        self.undo_zone = self.button(tr('撤销'), 'undo', self.undo_zones)
        self.redo_zone = self.button(tr('重做'), 'redo', self.redo_zones)
        tools.addWidget(self.undo_zone); tools.addWidget(self.redo_zone); tools.addStretch()
        for widget in (self.fit, self.zoom_out, self.zoom_label, self.zoom_in): tools.addWidget(widget)
        self.tool_hint = _ElidedLabel(tr('可放大后检查细节')); self.tool_hint.setObjectName('cleanupHint')
        self.tool_hint.setMinimumWidth(0)
        self.tool_hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.tool_hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        bar_layout.addLayout(tools)
        self.context = QWidget(); self.context.setObjectName('cleanupContext')
        set_theme_style(self.context, 'QWidget#cleanupContext {background: transparent; border: none;}')
        contextual = QHBoxLayout(self.context); contextual.setContentsMargins(0, 0, 0, 0)
        self.shape_label = QLabel(tr('擦除方式')); contextual.addWidget(self.shape_label)
        self.shape_buttons = {}; shapes = QButtonGroup(self)
        for key, label, icon in (('brush', tr('画笔'), 'pen'), ('rect', tr('矩形'), 'square'), ('ellipse', tr('圆形'), 'circle')):
            button = self.button(label, icon, lambda checked=False, key=key: self.set_shape(key), checkable=True)
            self.shape_buttons[key] = button; shapes.addButton(button); contextual.addWidget(button)
        self.shape_buttons['brush'].setChecked(True)
        self.size_label = QLabel(tr('大小')); contextual.addWidget(self.size_label)
        self.brush = QSlider(Qt.Orientation.Horizontal); self.brush.setRange(3, 200); self.brush.setValue(20)
        self.brush.setMaximumWidth(150); self.brush.setAccessibleName(tr('笔刷直径，单位十分之一毫米'))
        self.brush_value = QLabel('2 mm'); self.brush_value.setMinimumWidth(48)
        contextual.addWidget(self.brush); contextual.addWidget(self.brush_value)
        self.fill = ClearComboBox(); self.fill.addItem(tr('白色'), 'white'); self.fill.addItem(tr('匹配纸面'), 'paper')
        self.fill.setAccessibleName(tr('手工擦除填充')); contextual.addWidget(self.fill); contextual.addSpacing(10)
        contextual.addWidget(self.tool_hint, 1)
        bar_layout.addWidget(self.context); self.context.hide()
        layout.addWidget(bar)
        self.adjustments = QDialog(self, Qt.WindowType.Popup)
        self.adjustments.setWindowTitle(tr('调整清理效果'))
        panel_layout = QVBoxLayout(self.adjustments)
        advanced_scroll = QScrollArea(); advanced_scroll.setWidgetResizable(True)
        advanced_scroll.setFrameShape(QFrame.Shape.NoFrame)
        panel = QWidget(); advanced = QVBoxLayout(panel)
        self.method = ClearComboBox()
        for name, key in ((tr('自动选择（推荐）'), 'auto'), (tr('只清理扫描图片'), 'images'), (tr('只清理彩色批注'), 'annotations'),
                          (tr('转图片处理（原生文字将转为图像）'), 'raster')): self.method.addItem(name, key)
        advanced.addWidget(QLabel(tr('处理内容'))); advanced.addWidget(self.method)
        self.tolerance, self.faint = QSlider(Qt.Orientation.Horizontal), QSlider(Qt.Orientation.Horizontal)
        for slider, name, value in ((self.tolerance, tr('颜色容差'), 30), (self.faint, tr('浅色笔迹识别强度'), 45)):
            slider.setRange(0, 100); slider.setValue(value); slider.setAccessibleName(name)
            label = QLabel(tr('{p0}：{p1}', p0=name, p1=f'{value}'))
            slider.valueChanged.connect(lambda v, label=label, name=name: label.setText(tr('{p0}：{p1}', p0=name, p1=f'{v}')))
            advanced.addWidget(label); advanced.addWidget(slider)
        self.fringe = QCheckBox(tr('清除边缘残影（白纸打印）')); self.fringe.setChecked(True)
        self.smooth = QCheckBox(tr('平滑估计邻近背景'))
        self.show_mask = QCheckBox(tr('显示清除范围（粉色高亮）'))
        for widget in (self.fringe, self.smooth, self.show_mask): advanced.addWidget(widget)
        self.region_button = self.button(tr('只清理框选区域'), 'square', lambda: self.set_tool('region'))
        self.whole = self.button(tr('恢复整页清理范围'), '', lambda: self.change_zones(replace(self.page_zones(), region=(0., 0., 1., 1.))))
        self.copy_zones = self.button(tr('范围与保护区用于所选页'), '', self.copy_page_zones)
        self.clear_manual = self.button(tr('清空本页手工修改'), '', self.clear_page_marks)
        self.reset = self.button(tr('恢复默认清理参数'), '', self.reset_parameters)
        self.help = self.button(tr('处理说明'), '', self.show_help)
        for button in (self.region_button, self.whole, self.copy_zones, self.clear_manual, self.reset, self.help): advanced.addWidget(button)
        advanced_scroll.setWidget(panel); panel_layout.addWidget(advanced_scroll)
        self.adjustments.resize(380, min(600, round(screen.height() * .72)))
        self.annotation_panel = QWidget(); annotation_layout = QVBoxLayout(self.annotation_panel)
        annotation_layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout(); row.addWidget(QLabel(tr('本页可删除的彩色批注：勾选后预览')))
        self.annotation_type = ClearComboBox(); self.annotation_type.addItem(tr('全部类型'), '')
        for kind in dict.fromkeys(ANNOT_TYPES.values()): self.annotation_type.addItem(_annot_type_label(kind), kind)
        row.addWidget(self.annotation_type)
        self.select_annotations = self.button(tr('勾选筛选结果'), '', lambda: self.check_annotations(True))
        self.clear_annotations = self.button(tr('取消本页勾选'), '', lambda: self.check_annotations(False))
        row.addWidget(self.select_annotations); row.addWidget(self.clear_annotations); row.addStretch()
        annotation_layout.addLayout(row)
        self.annotations = QListWidget(); self.annotations.setMaximumHeight(100)
        self.annotations.setAccessibleName(tr('本页待删除的彩色批注，默认不勾选'))
        annotation_layout.addWidget(self.annotations); layout.addWidget(self.annotation_panel); self.annotation_panel.hide()
        self.scroll = QScrollArea(); self.scroll.setWidgetResizable(False); self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas = CleanupCanvas(); self.scroll.setWidget(self.canvas)
        self.scroll.setMinimumSize(280, 220)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._app_filter_installed = True
        else:
            self.scroll.viewport().installEventFilter(self)
            self.canvas.installEventFilter(self)
        layout.addWidget(self.scroll, 1)
        self.ocr_box = QWidget(); ocr_row = QHBoxLayout(self.ocr_box); ocr_row.setContentsMargins(0, 0, 0, 0)
        ocr_label = QLabel(tr('检测到旧识别文字；清理后，旧答案仍可能被搜索。')); ocr_label.setWordWrap(True)
        ocr_row.addWidget(ocr_label, 1)
        self.ocr = ClearComboBox(); self.ocr.addItem(tr('请选择文字层处理方式'), 'ask')
        self.ocr.addItem(tr('移除旧识别文字（保留可见正文）'), 'remove')
        self.ocr.addItem(tr('保留旧识别文字（旧答案可能仍可搜索）'), 'keep')
        self.ocr.setToolTip(tr('移除后原 OCR 不能再搜索；此处不会自动重做识别。与可见正文重叠时会停止处理。'))
        ocr_row.addWidget(self.ocr); layout.addWidget(self.ocr_box); self.ocr_box.hide()
        self.risk = QLabel(); self.risk.setWordWrap(True); self.risk.setObjectName('cleanupHint')
        layout.addWidget(self.risk); self.risk.hide()
        bottom = QHBoxLayout()
        self.status = QLabel(tr('正在生成清理预览…')); self.status.setWordWrap(True); self.status.setObjectName('cleanupHint')
        bottom.addWidget(self.status, 1)
        self.fallback = self.button(tr('选择转图片处理'), '', self.choose_raster)
        bottom.addWidget(self.fallback); self.fallback.hide()
        reassurance = QLabel(tr('原文件保留，另存为新的 PDF')); reassurance.setObjectName('cleanupHint')
        bottom.addWidget(reassurance)
        self.cancel_button = self.button(tr('取消'), '', self.reject)
        self.apply = self.button(tr('另存清理副本'), '', self.accept)
        self.apply.setObjectName('primary'); self.apply.setEnabled(False); self.apply.setDefault(True)
        bottom.addWidget(self.cancel_button); bottom.addWidget(self.apply); layout.addLayout(bottom)
        self.timer = QTimer(self); self.timer.setSingleShot(True); self.timer.timeout.connect(self.start_preview)
        self.zoom_timer = QTimer(self); self.zoom_timer.setSingleShot(True); self.zoom_timer.timeout.connect(self.refine_preview)
        self.signals = _Signals(); self.signals.ready.connect(self.preview_ready)
        self.scope.mode.currentIndexChanged.connect(self.scope_changed); self.scope.range.textChanged.connect(self.scope_changed)
        self.method.currentIndexChanged.connect(self.method_changed)
        for slider in (self.tolerance, self.faint): slider.valueChanged.connect(self.invalidate)
        for checkbox in (self.fringe, self.smooth): checkbox.toggled.connect(self.invalidate)
        self.ocr.currentIndexChanged.connect(self.invalidate); self.fill.currentIndexChanged.connect(self.invalidate)
        self.show_mask.toggled.connect(self.show_result)
        self.fit.currentIndexChanged.connect(self.fit_changed)
        self.brush.valueChanged.connect(self.update_brush)
        self.canvas.picked.connect(self.pick_color); self.canvas.zone_added.connect(self.add_zone)
        self.canvas.pan_delta.connect(self.pan); self.canvas.gesture_changed.connect(self.gesture_changed)
        self.annotation_type.currentIndexChanged.connect(self.fill_annotations)
        self.annotations.itemChanged.connect(self.annotation_changed)
        from app.shortcuts import bind_window
        bind_window(self)
        self.update_history_buttons()
        self.scope_changed()
        QTimer.singleShot(0, self.fit_zoom)

    def button(self, text, icon='', callback=None, *, checkable=False):
        button = QPushButton(text)
        button.setAccessibleName(text)
        if icon: button.setIcon(toolbar_icon(icon, size=19))
        button.setCheckable(checkable)
        if callback: button.clicked.connect(callback)
        return button

    def active_colors(self):
        return tuple(dict.fromkeys((*self.preset_colors, *self.picked_colors)))

    def settings(self):
        active = self.active_colors()
        if len(active) == 1:
            return CleanupSettings(active[0], self.tolerance.value(), self.faint.value(),
                self.smooth.isChecked(), self.fringe.isChecked(), self.fill.currentData())
        if not active:
            return CleanupSettings(self.color, self.tolerance.value(), self.faint.value(),
                self.smooth.isChecked(), self.fringe.isChecked(), self.fill.currentData(), colors=())
        return CleanupSettings(active[0], self.tolerance.value(), self.faint.value(),
            self.smooth.isChecked(), self.fringe.isChecked(), self.fill.currentData(), colors=active)

    def page_zones(self):
        return self.zones.get(self.current, CleanupZones())

    def show_adjustments(self):
        self.canvas.set_temp_pick(False)
        point = self.advanced.mapToGlobal(QPoint(0, self.advanced.height() + 3))
        available = self.screen().availableGeometry()
        self.adjustments.move(min(point.x(), available.right() - self.adjustments.width()),
            min(point.y(), available.bottom() - self.adjustments.height()))
        self.adjustments.show()

    def _sync_color_controls(self):
        active = self.active_colors()
        if active:
            self.color = active[0]
        self.red.setChecked(PRESET_RED in self.preset_colors)
        self.blue.setChecked(PRESET_BLUE in self.preset_colors)
        self.rebuild_color_chips()

    def rebuild_color_chips(self):
        while self.picked_layout.count():
            item = self.picked_layout.takeAt(0)
            widget = item.widget()
            if widget is not None and widget not in (self.picked_label, self.clear_picked):
                widget.hide()
                widget.deleteLater()
        self.picked_chips = []
        if not self.picked_colors:
            self.picked_label.hide()
            self.clear_picked.hide()
            self.picked_bar.hide()
            return
        self.picked_label.show()
        self.picked_layout.addWidget(self.picked_label)
        for rgb in self.picked_colors:
            chip = _ColorChipButton(rgb, self.picked_bar)
            chip.clicked.connect(lambda checked=False, c=rgb: self.remove_picked_color(c))
            self.picked_chips.append(chip)
            self.picked_layout.addWidget(chip)
        if len(self.picked_colors) >= 2:
            self.clear_picked.show()
            self.picked_layout.addWidget(self.clear_picked)
        else:
            self.clear_picked.hide()
        self.picked_bar.show()
        self.picked_layout.invalidate()
        self.picked_bar.updateGeometry()

    def toggle_preset_color(self, color):
        color = tuple(color)
        self.push_history()
        if color in self.preset_colors:
            self.preset_colors = [c for c in self.preset_colors if c != color]
        else:
            self.preset_colors.append(color)
        self._sync_color_controls()
        self.invalidate()

    def choose_color(self, color):
        color = tuple(color)
        validate_color(color)
        self.push_history()
        self.preset_colors = [color] if color in (PRESET_RED, PRESET_BLUE) else []
        self.picked_colors = [] if color in (PRESET_RED, PRESET_BLUE) else [color]
        self._sync_color_controls()
        if self.current_tool == 'pick':
            self.set_tool(self._tool_before_pick)
        self.invalidate()

    def pick_color(self, color):
        color = tuple(color)
        try:
            validate_color(color)
        except ValueError as exc:
            self.status.setText(str(exc)); return
        if any(_colors_close(color, existing) for existing in self.active_colors()):
            self.status.setText(tr('该颜色已在清理列表中'))
            return
        self.push_history()
        self.picked_colors.append(color)
        self._sync_color_controls()
        total = len(self.active_colors())
        self.invalidate()
        self.status.setText(tr('已添加颜色 {p0}（共 {p1} 种），可继续取色或直接擦除', p0=_color_hex(color), p1=f'{total}'))

    def remove_picked_color(self, color):
        color = tuple(color)
        if color not in self.picked_colors:
            return
        self.push_history()
        self.picked_colors = [c for c in self.picked_colors if c != color]
        self._sync_color_controls()
        self.invalidate()

    def clear_picked_colors(self):
        if not self.picked_colors:
            return
        self.push_history()
        self.picked_colors = []
        self._sync_color_controls()
        self.invalidate()

    def toggle_pick_tool(self):
        if self.current_tool == 'pick':
            self.set_tool(self._tool_before_pick)
        else:
            self.set_tool('pick')

    def method_changed(self, *_):
        self.selected.clear()
        self.invalidate()

    def scope_changed(self, *_):
        try:
            rows = self.scope.indices()
        except ValueError as exc:
            self.invalidate(); self.status.setText(str(exc)); return
        if self.current not in rows: self.go_to(rows[0])
        else: self.invalidate()

    def go_to(self, row):
        self.canvas.cancel_gesture()
        self.canvas.set_temp_pick(False)
        self.current = row
        self.result = {}
        self.preview_session = PreviewSession()
        self.canvas.image, self.canvas.source, self.canvas.pick_image = QImage(), QImage(), QImage()
        self.canvas.live_brush_image = QImage()
        self.canvas.editable = False
        self.canvas.page_size = self.host.store.page_size(self.pages[row])
        self.fit_zoom()
        self.invalidate()

    def navigate(self, delta):
        try:
            rows = self.scope.indices(); position = rows.index(self.current) + delta
            if 0 <= position < len(rows): self.go_to(rows[position])
        except ValueError:
            pass

    def update_brush(self, *_):
        width, height = self.canvas.page_size
        radius = self.brush.value() / 10 * 72 / 25.4 / 2 / min(width, height)
        self.canvas.radius = min(.2, radius)
        self.brush_value.setText(f'{self.canvas.radius * min(width, height) * 2 * 25.4 / 72:g} mm')
        self.canvas.sync_hover_dirty()
        self.canvas.update()

    def set_tool(self, tool):
        if self.saving: return
        if tool == 'erase' and not self.tool_buttons['erase'].isEnabled():
            tool = 'move'
        self.canvas.cancel_gesture()
        self.canvas.set_temp_pick(False)
        if tool == 'pick' and self.current_tool != 'pick':
            self._tool_before_pick = self.current_tool
        self.current_tool = self.canvas.role = tool
        self.adjustments.hide()
        self.tool_group.setExclusive(False)
        for key, button in self.tool_buttons.items(): button.setChecked(key == tool)
        self.tool_group.setExclusive(True)
        self.pick.setChecked(tool == 'pick')
        self.context.setVisible(tool in ('erase', 'keep'))
        self.shape_label.setText(tr('保留方式') if tool == 'keep' else tr('擦除方式'))
        self.fill.setVisible(tool == 'erase')
        hints = {
            'move': tr('拖动查看，Ctrl 加滚轮缩放；按住 Alt 可临时取色'),
            'erase': tr('涂到的内容会被擦除，每笔可撤销；按住 Alt 可临时取色'),
            'keep': tr('在原图上标记要保留的内容，保护区优先；按住 Alt 可临时取色'),
            'pick': tr('点击彩色笔迹可连续添加多种颜色，按 Esc 退出取色'),
            'region': tr('框选自动清理范围，其他区域保留；按住 Alt 可临时取色'),
        }
        self.tool_hint.setFullText(hints[tool])
        self.tool_hint.setVisible(self.width() >= 960)
        self.status.setText(hints[tool])
        if tool in ('keep', 'region'):
            self.set_view('original')
        elif tool in ('move', 'erase'):
            self.set_view('cleaned')
        if tool == 'erase': self.show_mask.setChecked(False)
        self.canvas._sync_cursor(self.canvas.hover)
        self.update_brush()

    def set_shape(self, shape):
        if self.canvas.drag:
            self.canvas.cancel_gesture()
        self.current_shape = self.canvas.shape = shape
        self.shape_buttons[shape].setChecked(True)
        for widget in (self.brush, self.brush_value, self.size_label): widget.setVisible(shape == 'brush')
        self.canvas.sync_hover_dirty()
        self.canvas.update()

    def set_view(self, view):
        self.current_view = view
        self.view_buttons[view].setChecked(True)
        if view == 'original': self.show_mask.setChecked(False)
        self.show_result()

    def _ensure_highlight(self):
        if 'highlight' in self.result:
            return self.result['highlight']
        original = self.result.get('original', QImage())
        mask = self.result.get('mask')
        if original.isNull() or mask is None:
            return original
        before = _pil(original)
        highlight = _qimage(Image.composite(Image.new('RGB', before.size, '#e6379d'), before, mask))
        self.result['highlight'] = highlight
        return highlight

    def show_result(self, *_):
        self.canvas.source = self.result.get('original', QImage())
        self.canvas.pick_image = (self.result.get('cleaned', self.canvas.source)
                                  if self.current_view == 'cleaned' else self.canvas.source)
        if self.show_mask.isChecked() and self.current_view == 'cleaned':
            self.canvas.image = self._ensure_highlight()
        else:
            self.canvas.image = self.result.get(self.current_view, self.canvas.source)
        self.canvas.zones = self.page_zones()
        self.canvas.show_live = self.current_view == 'cleaned' or self.current_tool == 'keep'
        if self.fill.currentData() == 'white':
            self.canvas.live_color = QColor('white')
            self.canvas.live_brush_image = QImage()
        else:
            self.canvas.live_color = QColor(*self.result.get('paper_color', (255, 255, 255)))
            self.canvas.live_brush_image = self.result.get('paper_fill', QImage())
        self.canvas.update()

    def gesture_changed(self, active):
        if active:
            self.generation += 1; self.cancel.set(); self.timer.stop(); self.zoom_timer.stop()
            self.sample_ready = False; self.apply.setEnabled(False)
        elif not self.closed and not self.timer.isActive():
            self.timer.start(16 if self._is_fast_preview_hit() else 180)

    def _is_fast_preview_hit(self):
        mode = self.result.get('mode') or self.method.currentData()
        if mode not in ('images', 'raster'):
            return False
        return self.preview_session.has_auto_cache(
            self.pages[self.current], mode, self.settings(), self.page_zones())

    def invalidate(self, *_, keep_live=False):
        if self.closed: return
        self.generation += 1; self.cancel.set(); self._zoom_only = False
        self.sample_ready = False; self.apply.setEnabled(False)
        if not keep_live: self.canvas.clear_live()
        self.canvas.zones = self.page_zones()
        self.canvas.page_size = self.host.store.page_size(self.pages[self.current])
        self.update_brush()
        self.status.setText(tr('正在更新清理预览…'))
        self.update_navigation()
        self.timer.start(16 if self._is_fast_preview_hit() else 180)

    def update_navigation(self):
        self.scope.current = self.current
        self.scope.mode.setItemText(self.scope.mode.findData('current'), tr('当前页（第 {p0} 页）', p0=f'{self.current + 1}'))
        try:
            rows = self.scope.indices()
            index = rows.index(self.current)
            self.page_label.setText(tr('第 {p0} / {p1} 页', p0=f'{self.current + 1}', p1=f'{len(self.pages)}'))
            self.previous.setEnabled(index > 0 and not self.saving)
            self.next.setEnabled(index < len(rows) - 1 and not self.saving)
        except ValueError:
            self.previous.setEnabled(False); self.next.setEnabled(False)

    def requested_width(self):
        width, height = self.canvas.page_size
        requested = max(1100, math.ceil(self.canvas.area().width() * self.devicePixelRatioF()))
        return max(64, round(min(3600, requested, math.sqrt(12_000_000 * width / height), 6000 * width / height)))

    def start_preview(self):
        if self.closed or self.saving or self.busy or self.canvas.drag: return
        try:
            self.scope.indices(); self.settings().validate()
        except ValueError as exc:
            self.status.setText(str(exc)); return
        self.cancel = Event(); self.busy = True
        self.render_width = self.requested_width()
        cached = self.result if self._zoom_only and self.result.get('prepared') else None
        self._zoom_only = False
        self.task = _Preview(self.host.store, self.pages[self.current], self.settings(), self.page_zones(),
            dict(mode=self.method.currentData(), selected=tuple(self.selected.get(self.current, ())),
                 ocr=self.ocr.currentData(), show_mask=self.show_mask.isChecked()),
            self.render_width, self.generation, self.signals, self.cancel, cached, self.preview_session)
        QThreadPool.globalInstance().start(self.task)

    def preview_ready(self, token, result, error):
        self.busy = False
        if self.closed or self.saving: return
        if token != self.generation:
            if not self.canvas.drag: self.timer.start(1)
            return
        self.result = result
        self.sample_ready = 'cleaned' in result and not error
        self.canvas.editable = self.sample_ready
        self.canvas.clear_live()
        native = result.get('mode') == 'annotations'
        self.annotation_panel.setVisible(native)
        self.tool_buttons['erase'].setEnabled(not native)
        self.fringe.setEnabled(not native)
        if native and self._tool_before_pick == 'erase': self._tool_before_pick = 'move'
        if native and self.current_tool == 'erase': self.set_tool('move')
        if native and 'selected' in result: self.selected[self.current] = set(result['selected'])
        self.ocr_box.setVisible(not native and (result.get('hidden', False) or self.force_ocr))
        raster = self.method.currentData() == 'raster'
        self.risk.setVisible(raster)
        self.risk.setText(tr('所选页将转为图片，原生文字和矢量不保留；请核对细线与符号。其他页保持原样。'))
        self.fallback.setVisible(bool(error) and not raster and ('图片' in error or '矢量' in error))
        self.fill_annotations()
        self.show_result()
        if error: self.status.setText(error)
        elif native: self.status.setText(tr('本页可选 {p0} 条批注，已勾选 {p1} 条', p0=f"{len(result.get('candidates', ()))}", p1=f'{len(self.selected.get(self.current, ()))}'))
        elif result.get('changed'): self.status.setText(tr('本页预览已更新'))
        elif not self.active_colors(): self.status.setText(tr('未选择笔迹颜色，可点选颜色、取色或直接手工擦除'))
        else: self.status.setText(tr('未发现所选颜色的笔迹，可手工补擦或直接另存'))
        self.update_apply()

    def update_apply(self):
        unresolved = (self.force_ocr or self.result.get('hidden', False) and self.result.get('changed', 0)) and self.result.get('mode') != 'annotations' and self.ocr.currentData() == 'ask'
        self.apply.setEnabled(self.sample_ready and not self.saving and not unresolved and not self.canvas.drag)

    def choose_raster(self):
        self.method.setCurrentIndex(self.method.findData('raster'))

    def _snapshot_state(self):
        return (dict(self.zones), {row: set(values) for row, values in self.selected.items()},
                self.current, list(self.preset_colors), list(self.picked_colors))

    def push_history(self):
        self.history.append(self._snapshot_state())
        self.redo_history.clear(); self.update_history_buttons()

    def change_zones(self, zones, *, keep_live=False):
        self.push_history(); self.zones[self.current] = zones
        self.selected.pop(self.current, None)
        self.invalidate(keep_live=keep_live)

    def add_zone(self, role, mark):
        shape, value = mark
        zones = self.page_zones()
        field = ('region' if role == 'region' else
                 'erased_strokes' if role == 'erase' and shape == 'brush' else
                 'erased_ellipses' if role == 'erase' and shape == 'ellipse' else
                 'erased' if role == 'erase' else
                 'strokes' if shape == 'brush' else 'protected_ellipses' if shape == 'ellipse' else 'protected')
        update = value if field == 'region' else (*getattr(zones, field), value)
        self.change_zones(replace(zones, **{field: update}), keep_live=role == 'erase')

    def restore_history(self, source, destination):
        if self.saving: return
        if self.canvas.cancel_gesture(): return
        if not source: return
        destination.append(self._snapshot_state())
        self.zones, self.selected, row, self.preset_colors, self.picked_colors = source.pop()
        self._sync_color_controls()
        try:
            if row in self.scope.indices() and row != self.current:
                self.canvas.set_temp_pick(False)
                self.canvas.editable = False
                self.current = row; self.result = {}; self.preview_session = PreviewSession()
                self.canvas.image, self.canvas.source, self.canvas.pick_image = QImage(), QImage(), QImage()
                self.canvas.live_brush_image = QImage()
        except ValueError:
            pass
        self.update_history_buttons(); self.fit_zoom(); self.invalidate()

    def undo_zones(self):
        self.restore_history(self.history, self.redo_history)

    def redo_zones(self):
        self.restore_history(self.redo_history, self.history)

    def update_history_buttons(self):
        self.undo_zone.setEnabled(bool(self.history) and not self.saving)
        self.redo_zone.setEnabled(bool(self.redo_history) and not self.saving)

    def clear_page_marks(self):
        self.change_zones(CleanupZones(region=self.page_zones().region))

    def copy_page_zones(self):
        try:
            rows = self.scope.indices()
        except ValueError as exc:
            self.status.setText(str(exc)); return
        self.push_history(); zones = self.page_zones()
        for row in rows:
            local = self.zones.get(row, CleanupZones())
            self.zones[row] = replace(zones, erased=local.erased, erased_strokes=local.erased_strokes,
                                       erased_ellipses=local.erased_ellipses)
            self.selected.pop(row, None)
        self.invalidate()

    def reset_parameters(self):
        self.tolerance.setValue(30); self.faint.setValue(45)
        self.smooth.setChecked(False); self.fringe.setChecked(True)
        self.invalidate()

    def fill_annotations(self, *_):
        self.annotations.blockSignals(True); self.annotations.clear()
        for annot in self.result.get('candidates', ()):
            if self.annotation_type.currentData() and annot['kind'] != self.annotation_type.currentData(): continue
            item = QListWidgetItem(f"{_annot_type_label(annot['kind'])} · {annot['content'] or annot['id']}")
            item.setData(Qt.ItemDataRole.UserRole, annot['id'])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if annot['id'] in self.selected.get(self.current, ()) else Qt.CheckState.Unchecked)
            self.annotations.addItem(item)
        self.annotations.blockSignals(False)

    def annotation_changed(self, item):
        self.push_history(); chosen = self.selected.setdefault(self.current, set())
        token = item.data(Qt.ItemDataRole.UserRole)
        chosen.add(token) if item.checkState() == Qt.CheckState.Checked else chosen.discard(token)
        self.invalidate()

    def check_annotations(self, checked):
        self.push_history(); chosen = self.selected.setdefault(self.current, set())
        chosen.update(self.annotations.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.annotations.count())) if checked else chosen.clear()
        self.invalidate()

    def fit_changed(self, *_):
        mode = self.fit.currentData()
        if mode == 'actual': self.set_zoom(100.)
        else:
            self.zoom_mode = mode; self.fit_zoom(); self.zoom_timer.start(250)

    def fit_zoom(self):
        if self.closed or not hasattr(self, 'scroll'): return
        width, height = self.host.store.page_size(self.pages[self.current])
        self.canvas.page_size = (width, height)
        available_w, available_h = max(80, self.scroll.viewport().width() - 48), max(80, self.scroll.viewport().height() - 48)
        if self.zoom_mode != 'manual':
            scale = available_w / width
            if self.zoom_mode == 'page': scale = min(scale, available_h / height)
            self.zoom_percent = scale / (96 / 72) * 100
        self.canvas.scale = self.zoom_percent / 100 * 96 / 72
        canvas_width = self.scroll.viewport().width() if self.zoom_mode in ('page', 'width') else max(self.scroll.viewport().width(), math.ceil(width * self.canvas.scale + 48))
        canvas_height = self.scroll.viewport().height() if self.zoom_mode == 'page' else max(self.scroll.viewport().height(), math.ceil(height * self.canvas.scale + 48))
        self.canvas.resize(canvas_width, canvas_height)
        self.zoom_label.setText(f'{self.zoom_percent:.0f}%')
        self.update_brush(); self.canvas.update()
        if self.sample_ready and not self.saving and hasattr(self, 'zoom_timer'):
            self.zoom_timer.start(250)

    def set_zoom(self, percent, anchor=None):
        if self.canvas.drag or self.saving: return
        anchor = anchor or self.scroll.viewport().rect().center()
        previous = self.canvas.mapFrom(self.scroll.viewport(), anchor)
        normal = self.canvas.point(QPointF(previous))
        self.zoom_mode, self.zoom_percent = 'manual', max(10., min(600., percent))
        self.fit_zoom()
        area = self.canvas.area()
        self.scroll.horizontalScrollBar().setValue(round(area.x() + normal[0] * area.width() - anchor.x()))
        self.scroll.verticalScrollBar().setValue(round(area.y() + normal[1] * area.height() - anchor.y()))
        self.zoom_timer.start(250)

    def refine_preview(self):
        image = self.result.get('original', QImage())
        if not self.sample_ready or image.isNull() or self.requested_width() <= image.width() * 1.2: return
        self.generation += 1; self.cancel.set(); self._zoom_only = True
        self.timer.start(1)

    def pan(self, delta):
        self.scroll.horizontalScrollBar().setValue(self.scroll.horizontalScrollBar().value() - round(delta.x()))
        self.scroll.verticalScrollBar().setValue(self.scroll.verticalScrollBar().value() - round(delta.y()))

    def _can_alt_pick(self):
        focus = QApplication.focusWidget()
        return (
            not self.closed and not self.saving and self.isVisible()
            and not self.adjustments.isVisible()
            and self.canvas.editable and not self.canvas._pick_source().isNull()
            and not self.canvas.drag and self.canvas.pan_position is None
            and not isinstance(focus, (QLineEdit, QAbstractSpinBox))
        )

    def eventFilter(self, watched, event):
        if not self.closed and hasattr(self, 'scroll'):
            kind = event.type()
            if watched in (self.scroll.viewport(), self.canvas):
                if kind == QEvent.Type.Resize and watched is self.scroll.viewport():
                    QTimer.singleShot(0, self.fit_zoom)
                elif kind == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    point = event.position().toPoint()
                    if watched is self.canvas: point = self.canvas.mapTo(self.scroll.viewport(), point)
                    self.set_zoom(self.zoom_percent * 1.25 ** (event.angleDelta().y() / 120), point)
                    return True
            if kind in (QEvent.Type.WindowDeactivate, QEvent.Type.ApplicationDeactivate):
                if self.canvas.temp_pick:
                    self.canvas.set_temp_pick(False)
            elif kind == QEvent.Type.KeyPress and isinstance(watched, QWidget) and watched.window() is self:
                key = event.key()
                if key == Qt.Key.Key_Alt:
                    if event.modifiers() & _ALT_BLOCKING_MODIFIERS:
                        if self.canvas.temp_pick:
                            self.canvas.set_temp_pick(False)
                        return False
                    if not event.isAutoRepeat() and self._can_alt_pick():
                        self.canvas.set_temp_pick(True)
                        return True
                    return self.canvas.temp_pick
                if key == Qt.Key.Key_Escape:
                    if self.canvas.temp_pick:
                        self.canvas.set_temp_pick(False)
                        return True
                    if self.canvas.cancel_gesture():
                        return True
                    if self.current_tool == 'pick':
                        self.set_tool(self._tool_before_pick)
                        return True
                elif self.canvas.temp_pick:
                    self.canvas.set_temp_pick(False)
            elif kind == QEvent.Type.KeyRelease and event.key() == Qt.Key.Key_Alt:
                if self.canvas.temp_pick:
                    self.canvas.set_temp_pick(False)
                    return True
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        if hasattr(self, 'tool_hint'): self.tool_hint.setVisible(self.width() >= 960)
        super().resizeEvent(event)

    def show_help(self):
        QMessageBox.information(self, tr('清理与补擦'),
            tr('可同时勾选红色、蓝色并多次取色，连续叠加清除多种彩色笔迹；点选已取颜色标签可单独移除，也可全部取消后仅使用手工擦除。操作时按住 Alt 键可临时取色并显示像素放大镜，松开后直接继续当前操作。\n\n擦除：画笔可直接涂抹，矩形或圆形拖出范围后填补形状内部；大小按纸面毫米计算。默认涂白，也可匹配纸面。保留内容：在原图上标记不允许改动的内容。保护区始终优先。每一笔和颜色调整均可撤销、重做，换页保留修改。手工擦除只作用于当前页，不复制到其他页。\n\n调整效果中可改颜色容差、浅色识别、清除残影和局部范围。原生批注须逐项勾选，链接和表单保留。复杂图片/矢量页可能不支持，转图片须明确选择，会失去处理页的原生正文和矢量，其他页保留。\n\n有旧 OCR 文字时必须选择保留或移除；保留可能仍能搜索旧答案，移除不会自动重做 OCR。近黑笔尾与正文无法可靠区分，可手工补擦。被完全遮挡的内容无法恢复，同色印刷字和印章需保护。\n\n全程本机处理，另存新的 PDF。取消或保存失败时修改仍留在窗口，原件不变。此功能不是安全脱敏工具。'))

    def snapshot_valid(self):
        return self.host.ws is self.workspace and tuple(self.workspace.pages) == self.pages and self.workspace.outline == self.outline

    def accept(self):
        if not self.sample_ready or not self.apply.isEnabled() or self.saving: return
        if not self.snapshot_valid():
            self.status.setText(tr('原工作区已改变，请关闭后重新打开清理工具。')); return
        from app.exportdialogs import new_pdf_path
        self.adjustments.hide()
        suggested = Path(self.workspace.path or self.pages[0].source_path or '文档.pdf').stem + '_清理副本.pdf'
        path = new_pdf_path(self, self.host.store, tr('另存清理副本'), suggested)
        if not path: return
        self.saving = True; self.cancel.set(); self.timer.stop(); self.zoom_timer.stop(); self.generation += 1
        self.canvas.set_temp_pick(False)
        self.apply.setEnabled(False); self.canvas.editable = False
        self.scope.setEnabled(False); self.annotation_panel.setEnabled(False); self.ocr_box.setEnabled(False)
        self.toolbar.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.update_history_buttons(); self.update_navigation()
        try:
            settings, rows = self.settings(), self.scope.indices()
            zones = dict(self.zones); selected = {row: tuple(values) for row, values in self.selected.items()}
            mode, ocr = self.method.currentData(), self.ocr.currentData()
            def prepare(progress, cancel):
                changes = prepare_cleanup(self.host.store, self.pages, rows, settings, zones=zones,
                    selected=selected, mode=mode, ocr=ocr, progress=progress, cancel=cancel)
                return changes, cancel
            changes, cancelled = run_operation(self, tr('准备清理副本'), prepare, cancellable=True)
            check_cancel(cancelled)
            if not self.snapshot_valid(): raise ValueError(tr('原工作区已改变，未保存，请重新打开清理工具。'))
            pages = [changes.get(row, ref) for row, ref in enumerate(self.pages)]
            result = self.host._write_pdf(pages, path, tr('另存清理副本'), options=WriteOptions(outline=self.outline))
            if result is None:
                self.status.setText(tr('保存已取消，修改仍保留，可继续编辑。')); return
            self.saved_result = result
            super().accept()
        except OperationCancelled:
            self.status.setText(tr('已取消保存，修改仍保留，可继续编辑。'))
        except (ValueError, PdfError, OSError, RuntimeError) as exc:
            if '隐藏文字层' in str(exc):
                self.force_ocr = True; self.ocr_box.show()
            self.status.setText(str(exc))
            QMessageBox.warning(self, tr('清理副本未保存'), str(exc) + tr('\n修改仍保留在当前窗口，原件未改动。'))
        finally:
            self.saving = False
            self.canvas.editable = self.sample_ready
            self.scope.setEnabled(True); self.annotation_panel.setEnabled(True); self.ocr_box.setEnabled(True)
            self.toolbar.setEnabled(True)
            self.cancel_button.setEnabled(True)
            self.update_history_buttons(); self.update_navigation(); self.update_apply()

    def done(self, result):
        if self.saving and result != QDialog.DialogCode.Accepted: return
        self.closed = True; self.cancel.set(); self.timer.stop(); self.zoom_timer.stop()
        if self._app_filter_installed and QApplication.instance() is not None:
            QApplication.instance().removeEventFilter(self)
            self._app_filter_installed = False
        self.adjustments.hide(); self.canvas.set_temp_pick(False); self.canvas.cancel_gesture()
        self.preview_session = PreviewSession()
        super().done(result)


def open_color_cleanup(host):
    if not host.ws.pages or not host._allow_operation('copy'): return
    dialog = ColorCleanupDialog(host)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted or dialog.saved_result is None: return
        result = dialog.saved_result
        host._show_write_notes((result,))
        host.open_files_in_tabs([result.path])
        host.statusBar().showMessage(tr('清理副本已保存，原文件与原工作区保留。'), 7000)
    finally:
        dialog.deleteLater()
