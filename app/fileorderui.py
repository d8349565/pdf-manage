"""One ordered list for both file names and draggable first-page thumbnails."""
from collections import OrderedDict
from pathlib import Path
from threading import Event

from PyQt6.QtCore import QEvent, QModelIndex, QPoint, QRect, QRectF, QSize, QThreadPool, QTimer, Qt
from PyQt6.QtGui import QColor, QIcon, QImageReader, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication, QCheckBox, QListWidget, QStyle, QStyledItemDelegate, QStyleOptionButton

from app.i18n import tr
from app.pagepreviewlist import PreviewRender, PreviewSignals, draw_fitted_page
from app.themes import ui_color


def _read_image(path, width, cancel):
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and max(size.width(), size.height()) > width:
        reader.setScaledSize(size.scaled(width, width, Qt.AspectRatioMode.KeepAspectRatio))
    return reader.read()


class _ImageNames(QStyledItemDelegate):
    def paint(self, painter, option, index):
        if index.data(Qt.ItemDataRole.DecorationRole) is None:
            self.parent().thumbnail(index.data(Qt.ItemDataRole.UserRole), index.row())
        super().paint(painter, option, index)

    def sizeHint(self, option, index):
        return super().sizeHint(option, index).expandedTo(self.parent().iconSize())


class _Thumbnails(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return self.parent().gridSize()

    @staticmethod
    def check_rect(rect):
        return QRect(rect.left() + 10, rect.top() + 10, 18, 18)

    def editorEvent(self, event, model, option, index):
        if index.data(Qt.ItemDataRole.CheckStateRole) is None or not index.flags() & Qt.ItemFlag.ItemIsEnabled:
            return False
        if event.type() == QEvent.Type.KeyPress:
            return super().editorEvent(event, model, option, index)
        if (event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton
                and self.check_rect(option.rect).adjusted(-4, -4, 4, 4).contains(event.position().toPoint())):
            item = self.parent().item(index.row())
            item.setCheckState(Qt.CheckState.Unchecked if item.checkState() == Qt.CheckState.Checked
                               else Qt.CheckState.Checked)
            return True
        return False

    def paint(self, painter, option, index):
        view = self.parent()
        # Locking the list during export does not make its files unreadable.
        enabled = bool(index.flags() & Qt.ItemFlag.ItemIsEnabled)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        tile = option.rect.adjusted(4, 4, -4, -4)
        title, _, detail = index.data().partition('\n')
        check = index.data(Qt.ItemDataRole.CheckStateRole)
        painter.save()
        painter.setClipRect(tile)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(ui_color('accent' if selected else 'border')), 2 if selected else 1))
        painter.setBrush(QColor(ui_color('selected' if selected else 'hover' if hovered else 'surface')))
        painter.drawRoundedRect(tile.adjusted(1, 1, -1, -1), 7, 7)
        line = option.fontMetrics.height() + 3
        area = tile.adjusted(8, 8, -8, -line - 10)
        if check is not None:
            area.adjust(18, 0, -18, 0)
            box = QStyleOptionButton()
            box.rect = self.check_rect(option.rect)
            box.state = QStyle.StateFlag.State_On if check else QStyle.StateFlag.State_Off
            if enabled:
                box.state |= QStyle.StateFlag.State_Enabled
            view.style().drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorCheckBox, box, painter, view)
        painter.setPen(QColor(ui_color('muted')))
        if detail:
            area.adjust(0, 0, 0, -line)
            footer = tile.adjusted(6, tile.height() - line - 6, -6, -6)
            painter.drawText(footer, Qt.AlignmentFlag.AlignCenter,
                             option.fontMetrics.elidedText(detail, Qt.TextElideMode.ElideRight, footer.width()))
        label = QRect(tile.left() + 6, area.bottom() + 4, tile.width() - 12, line)
        painter.setPen(QColor(ui_color('text' if enabled else 'muted')))
        painter.drawText(label, Qt.AlignmentFlag.AlignCenter, option.fontMetrics.elidedText(
            Path(title).name, Qt.TextElideMode.ElideMiddle, label.width()))
        key = index.data(Qt.ItemDataRole.UserRole)
        image = view.thumbnail(key, index.row()) if enabled else None
        if image is not None and not image.isNull():
            draw_fitted_page(painter, QRectF(area), image)
        else:
            message = tr('无法预览页面') if not enabled or key in view.images else tr('正在生成缩略图')
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, message)
        painter.restore()


class FileOrderList(QListWidget):
    def __init__(self, *, store=None, covers=None, list_delegate=None, compact=False, image_icons=False):
        super().__init__()
        self.store, self.covers = store, covers
        self.compact = compact
        self.images = OrderedDict()
        self.closed = False
        self._icon_item = None
        self._rendering = None
        # The worker still emits its completion signal after cancellation.
        self.signals = PreviewSignals()
        self.signals.ready.connect(self._rendered)
        if image_icons:
            list_delegate = _ImageNames
        self._list = list_delegate(self) if list_delegate else self.itemDelegate()
        self._tiles = _Thumbnails(self)
        self._press = self._drag_pos = self._ghost = None
        self._scroll = QTimer(self)
        self._scroll.setInterval(35)
        self._scroll.timeout.connect(self._scroll_drag)
        self.model().rowsAboutToBeRemoved.connect(self._invalidate_images)
        self.model().modelAboutToBeReset.connect(self._invalidate_images)
        self.setUniformItemSizes(True)
        self.setDragDropMode(self.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(self.ScrollMode.ScrollPerPixel)
        self.setResizeMode(self.ResizeMode.Adjust)
        self.view_button = QCheckBox(tr('缩略图'))
        self.view_button.toggled.connect(self.set_thumbnails)
        self.view_button.setChecked(True)

    def set_thumbnails(self, enabled):
        self._cancel_drag()
        self.setItemDelegate(self._tiles if enabled else self._list)
        self.setFlow(self.Flow.LeftToRight if enabled else self.Flow.TopToBottom)
        self.setWrapping(enabled)
        self.setDropIndicatorShown(not enabled)
        self._update_grid()
        self.doItemsLayout()
        if self.currentRow() >= 0:
            self.scrollToItem(self.currentItem())

    def _update_grid(self):
        if not self.view_button.isChecked():
            self.setGridSize(QSize())
            return
        # QListView reserves a scrollbar even while it is still deciding whether
        # to wrap. Leave room for it so the last column does not jump to a new row.
        width = max(1, self.maximumViewportSize().width() - self.verticalScrollBar().sizeHint().width() - 2)
        columns = max(1, width // 144)
        line = self.fontMetrics().height() + 3
        height = (116 if self.compact else 132) + line * (2 if self.store else 1)
        if self.compact and self.count() > columns:
            # Fit two rows of file names and page counts in shorter merge dialogs.
            height = min(height, max(80 + 2 * line, self.viewport().height() // 2))
        self.setGridSize(QSize(width // columns, height))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_grid()

    def _invalidate_images(self, parent=None, first=0, last=None):
        # The same path can be added again before the old decode returns.
        self._cancel_drag()
        if self._rendering is not None:
            self._rendering.set()
        if last is None:
            self.images.clear()
        else:
            for row in range(first, last + 1):
                self.images.pop(self.item(row).data(Qt.ItemDataRole.UserRole), None)

    def shutdown(self):
        self.closed = True
        self._scroll.stop()
        if self._rendering is not None:
            self._rendering.set()
        self._icon_item = None
        self.images.clear()

    def thumbnail(self, key, row=None):
        # Request only a painted item. Completion repaints the current viewport,
        # so fast scrolling never leaves a queue of offscreen decodes.
        if self.closed:
            return None
        if key in self.images:
            self.images.move_to_end(key)
        elif self._rendering is None:
            ref, width, decode = key, 320, _read_image
            if self.store is not None:
                ref = self.covers.get(key)
                if ref is None:
                    self.images[key] = None
                    return None
                w, h = self.store.page_size(ref)
                width, decode = max(1, round(min(320, 320 * w / max(h, 1)))), None
            if isinstance(self._list, _ImageNames) and row is not None:
                self._icon_item = self.item(row)
            self._rendering = Event()
            QThreadPool.globalInstance().start(
                PreviewRender(self.store, ref, width, (key,), self.signals, self._rendering, decode))
        return self.images.get(key)

    def _rendered(self, key, image, error):
        if self.closed:
            return
        item, self._icon_item = self._icon_item, None
        if not self._rendering.is_set():
            self.images[key[0]] = image
            if item is not None and image is not None and not image.isNull():
                thumb = image.scaled(self.iconSize() * 2, Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
                item.setIcon(QIcon(QPixmap.fromImage(thumb)))
        self._rendering = None
        # On large screens the cache must cover every visible tile, otherwise
        # repainting would keep evicting and requesting the same thumbnails.
        limit = 96
        grid = self.gridSize()
        if grid.isValid() and not grid.isEmpty():
            columns = self.viewport().width() // grid.width()
            rows = self.viewport().height() // grid.height() + 2
            limit = max(limit, columns * rows)
        while len(self.images) > limit:
            self.images.popitem(last=False)
        self.viewport().update()

    def _boundary(self, pos):
        index = self.indexAt(pos)
        if not index.isValid():
            last = self.indexAt(QPoint(self.viewport().width() - self.gridSize().width() // 2, pos.y()))
            return last.row() + 1 if last.isValid() else self.count()
        return index.row() + int(pos.x() > self.visualRect(index).center().x())

    def mousePressEvent(self, event):
        self._cancel_drag()
        super().mousePressEvent(event)
        pos = event.position().toPoint()
        if (self.view_button.isChecked() and event.button() == Qt.MouseButton.LeftButton
                and self.currentRow() >= 0 and self.indexAt(pos) == self.currentIndex()):
            self._press = pos

    def mouseMoveEvent(self, event):
        if self._press is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return super().mouseMoveEvent(event)
        pos = event.position().toPoint()
        if self._drag_pos is None:
            if (pos - self._press).manhattanLength() < QApplication.startDragDistance():
                return
            self._ghost = self.viewport().grab(self.visualRect(self.currentIndex())).scaledToHeight(84)
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            self._scroll.start()
        self._drag_pos = pos
        self.viewport().update()

    def _scroll_drag(self):
        y = self._drag_pos.y()
        step = -18 if y < 24 else 18 if y >= self.viewport().height() - 24 else 0
        if step:
            bar = self.verticalScrollBar()
            bar.setValue(bar.value() + step)
            self.viewport().update()

    def _cancel_drag(self):
        self._scroll.stop()
        self._press = self._drag_pos = self._ghost = None
        self.viewport().unsetCursor()
        self.viewport().update()

    def dragging(self):
        return self._drag_pos is not None

    def focusOutEvent(self, event):
        self._cancel_drag()
        super().focusOutEvent(event)

    def keyPressEvent(self, event):
        if self._drag_pos is not None:
            if event.key() == Qt.Key.Key_Escape:
                self._cancel_drag()
            event.accept()
            return
        super().keyPressEvent(event)

    def mouseReleaseEvent(self, event):
        dragging = self._drag_pos is not None
        self._cancel_drag()
        if not dragging:
            return super().mouseReleaseEvent(event)
        pos = event.position().toPoint()
        if event.button() == Qt.MouseButton.LeftButton and self.viewport().rect().contains(pos):
            self.move_to(self._boundary(pos))

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._drag_pos is not None and self.count() and self.viewport().rect().contains(self._drag_pos):
            boundary = self._boundary(self._drag_pos)
            rect = self.visualItemRect(self.item(min(boundary, self.count() - 1)))
            x = rect.left() + 1 if boundary < self.count() else rect.right() - 1
            painter = QPainter(self.viewport())
            painter.setPen(QPen(QColor(ui_color('accent')), 3))
            painter.drawLine(x, rect.top() + 6, x, rect.bottom() - 6)
            painter.setOpacity(.75)
            painter.drawPixmap(self._drag_pos + QPoint(10, 10), self._ghost)
            painter.end()

    def move_to(self, boundary):
        row = self.currentRow()
        if row >= 0 and self.model().moveRow(QModelIndex(), row, QModelIndex(), boundary):
            self.scrollToItem(self.currentItem())

    def move_selected(self, delta):
        row = self.currentRow()
        if row >= 0 and 0 <= row + delta < self.count():
            self.move_to(row + delta + int(delta > 0))
