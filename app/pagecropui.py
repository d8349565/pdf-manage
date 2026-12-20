"""Crop the visible rectangle of multiple PDF pages without rasterizing them."""
from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QBoxLayout, QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QLabel,
    QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from app.i18n import tr
from app.output import OperationCancelled
from app.pagegeometry import PT_PER_MM, crop_edit
from app.pagepreviewlist import ScrollablePagePreview, draw_fitted_page
from app.pagetoolsui import ClearDoubleSpinBox, PageScope, prepare_geometry
from app.pdfio import PdfError
from app.progress import run_operation
from app.themes import current_theme
from app.workspace import preferred_scope


class CropPreview(ScrollablePagePreview):
    margins_changed = pyqtSignal(tuple)

    def __init__(self, store, pages):
        super().__init__(store, pages, draw_content=self.draw_crop)
        self.insets = (0., 0., 0., 0.)
        self.drag = None
        self.set_fit_page(True)
        self.viewport().setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def frame(self, area):
        left, top, right, bottom = self.insets
        return area.adjusted(left * area.width(), top * area.height(),
                             -right * area.width(), -bottom * area.height())

    def draw_crop(self, painter, area, row, image):
        draw_fitted_page(painter, area, image)
        painter.save()
        frame = self.frame(area)
        shade = QPainterPath()
        shade.addRect(area)
        shade.addRect(frame)
        painter.fillPath(shade, QColor(0, 0, 0, 125))
        colors = current_theme().colors
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(colors['on_accent']), 4))
        painter.drawRect(frame)
        painter.setPen(QPen(QColor(colors['accent']), 2))
        painter.drawRect(frame)
        painter.setBrush(QColor(colors['on_accent']))
        for x in (frame.left(), frame.center().x(), frame.right()):
            for y in (frame.top(), frame.center().y(), frame.bottom()):
                if x != frame.center().x() or y != frame.center().y():
                    painter.drawEllipse(QPointF(x, y), 5, 5)
        painter.restore()

    def hit_test(self, pos):
        index = self.indexAt(pos.toPoint())
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        area = self.paper_rect(row, self.visualRect(index))
        frame = self.frame(area)
        if frame.adjusted(-10, -10, 10, 10).contains(pos):
            edges = tuple(i for i, d in enumerate((pos.x() - frame.left(), pos.y() - frame.top(),
                                                   pos.x() - frame.right(), pos.y() - frame.bottom()))
                          if abs(d) <= min(10, (frame.width() if i % 2 == 0 else frame.height()) / 3))
            if edges:
                return area, edges
        return (area, ()) if area.contains(pos) else None

    def mousePressEvent(self, event):
        hit = self.hit_test(event.position())
        if event.button() != Qt.MouseButton.LeftButton or not hit:
            return super().mousePressEvent(event)
        self.drag = (*hit, event.position(), self.insets)
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        event.accept()

    def mouseMoveEvent(self, event):
        if not self.drag:
            hit = self.hit_test(event.position())
            edges = hit[1] if hit else ()
            cursor = Qt.CursorShape
            if len(edges) == 2:
                shape = cursor.SizeFDiagCursor if edges in ((0, 1), (2, 3)) else cursor.SizeBDiagCursor
            elif edges:
                shape = cursor.SizeHorCursor if edges[0] % 2 == 0 else cursor.SizeVerCursor
            else:
                shape = cursor.CrossCursor
            self.setCursor(shape)
            return super().mouseMoveEvent(event)
        self.drag_to(event.position())
        event.accept()

    def drag_to(self, pos):
        area, edges, start, original = self.drag
        dx, dy = (pos.x() - start.x()) / area.width(), (pos.y() - start.y()) / area.height()
        if edges:
            values = list(original)
            for edge in edges:
                delta = (dx, dy, -dx, -dy)[edge]
                values[edge] = max(0, min(.95 - original[(edge + 2) % 4], original[edge] + delta))
        else:
            rect = QRectF(start, pos).normalized().intersected(area)
            if rect.width() < area.width() * .05 or rect.height() < area.height() * .05:
                return
            values = ((rect.left() - area.left()) / area.width(), (rect.top() - area.top()) / area.height(),
                      (area.right() - rect.right()) / area.width(), (area.bottom() - rect.bottom()) / area.height())
        self.margins_changed.emit(tuple(values))

    def mouseReleaseEvent(self, event):
        if not self.drag or event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        self.drag_to(event.position())
        self.drag = None
        event.accept()


class PageCropDialog(QDialog):
    def __init__(self, host):
        super().__init__(host)
        self.pages = tuple(host.ws.pages)
        self.setWindowTitle(tr('批量裁剪'))
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        screen = host.screen().availableGeometry()
        self.resize(min(1000, round(screen.width() * .93)), min(800, round(screen.height() * .9)))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        body = QHBoxLayout()
        sidebar = QScrollArea()
        sidebar.setFrameShape(QScrollArea.Shape.NoFrame)
        sidebar.setWidgetResizable(True)
        sidebar.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        panel = QWidget()
        controls = QVBoxLayout(panel)
        controls.setContentsMargins(0, 0, 10, 0)
        controls.setSpacing(10)
        sidebar.setWidget(panel)
        body.addWidget(sidebar)
        self.preview = CropPreview(host.store, self.pages)
        body.addWidget(self.preview, 1)
        layout.addLayout(body, 1)

        def label(text, style=''):
            item = QLabel(text)
            item.setWordWrap(True)
            item.setObjectName(style)
            controls.addWidget(item)
            return item

        label(tr('处理范围'), 'caption')
        selected = host.ws.target_indices()
        self.scope = PageScope(self.pages, selected)
        self.scope.layout().setDirection(QBoxLayout.Direction.TopToBottom)
        self.scope.mode.setCurrentIndex(self.scope.mode.findData(preferred_scope(selected, len(self.pages))))
        controls.addWidget(self.scope)
        hint = label(tr('框选要保留的部分，拖动边框微调。范围内的页面按相同比例裁剪。'))
        self.preview.setAccessibleName(hint.text())
        controls.addSpacing(4)
        label(tr('各边裁掉的比例'), 'caption')
        grid = QGridLayout()
        self.inputs = []
        for i, name in enumerate((tr('左边'), tr('上边'), tr('右边'), tr('下边'))):
            spin = ClearDoubleSpinBox()
            spin.setRange(0, 95)
            spin.setDecimals(1)
            spin.setSingleStep(.5)
            spin.setSuffix(' %')
            spin.setKeyboardTracking(False)
            spin.setAccessibleName(name)
            caption = QLabel(name)
            caption.setBuddy(spin)
            grid.addWidget(caption, 2 * (i % 2), i // 2)
            grid.addWidget(spin, 2 * (i % 2) + 1, i // 2)
            self.inputs.append(spin)
            spin.valueChanged.connect(self.sync)
        QWidget.setTabOrder(self.inputs[0], self.inputs[2])
        controls.addLayout(grid)
        self.reset = QPushButton(tr('恢复整页'))
        self.reset.clicked.connect(lambda: self.set_margins((0.,) * 4))
        controls.addWidget(self.reset)
        self.status = label('')
        controls.addStretch()
        nav = QHBoxLayout()
        self.previous = QPushButton(tr('上一页'))
        self.next = QPushButton(tr('下一页'))
        self.previous.clicked.connect(lambda: self.step(-1))
        self.next.clicked.connect(lambda: self.step(1))
        nav.addWidget(self.previous)
        nav.addWidget(self.next)
        controls.addLayout(nav)
        sidebar.setFixedWidth(max(265, panel.minimumSizeHint().width() + 20))

        footer = QHBoxLayout()
        note = QLabel(tr('保留文字层。框外内容只是隐藏，不能用于遮盖敏感信息。'))
        note.setObjectName('hint')
        note.setWordWrap(True)
        footer.addWidget(note, 1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.apply = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.apply.setObjectName('primary')
        self.apply.setDefault(True)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr('取消'))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        footer.addWidget(self.buttons)
        layout.addLayout(footer)
        self.scope.mode.currentIndexChanged.connect(self.reset_rows)
        self.scope.range.textChanged.connect(self.reset_rows)
        self.preview.margins_changed.connect(self.set_margins)
        self.preview.page_changed.connect(self.sync)
        self.reset_rows()
        current = host.ws.preview_index()
        if current in self.preview.rows:
            self.preview.scroll_to_page(current)

    def reset_rows(self):
        self.preview.drag = None
        try:
            rows = self.scope.indices()
        except ValueError as exc:
            self.preview.set_rows([])
            self.sync()
            self.status.setText(str(exc))
            return
        self.preview.set_rows(rows)
        self.sync()

    def step(self, delta):
        bar = self.preview.verticalScrollBar()
        bar.setValue(bar.value() + delta)

    def margins(self):
        return tuple(spin.value() / 100 for spin in self.inputs)

    def set_margins(self, margins):
        for spin, value in zip(self.inputs, margins):
            spin.blockSignals(True)
            spin.setMaximum(95)
            spin.setValue(value * 100)
            spin.blockSignals(False)
        self.sync()

    def sync(self):
        left, top, right, bottom = self.preview.insets = self.margins()
        for spin, opposite in zip(self.inputs, (right, bottom, left, top)):
            spin.setMaximum(95 - opposite * 100)
        self.preview.viewport().update()
        rows = self.preview.rows
        position = self.preview.verticalScrollBar().value()
        self.previous.setEnabled(position > 0)
        self.next.setEnabled(position + 1 < len(rows))
        changed = any(self.preview.insets)
        self.reset.setEnabled(changed)
        self.apply.setText(tr('裁剪 {p0} 页', p0=len(rows)))
        self.apply.setEnabled(changed and bool(rows))
        if rows:
            row = rows[min(position, len(rows) - 1)]
            w, h = self.preview.paper_size(row)
            self.status.setText(tr('本页裁后尺寸  {p0} × {p1} mm',
                p0=f'{w * (1-left-right) / PT_PER_MM:.1f}', p1=f'{h * (1-top-bottom) / PT_PER_MM:.1f}'))
        else:
            self.status.clear()

    def accept(self):
        if self.apply.isEnabled():
            super().accept()

    def done(self, result):
        self.preview.shutdown()
        super().done(result)


def crop_pages(host):
    if not host.ws.pages or not host._allow_operation('content_edit'):
        return
    before = tuple(host.ws.pages)
    dialog = PageCropDialog(host)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        indices, margins = dialog.scope.indices(), dialog.margins()
    finally:
        dialog.deleteLater()

    def prepare(progress, cancel):
        return prepare_geometry(host.store, before, indices,
                                lambda ref: crop_edit(host.store, ref, margins), progress, cancel)

    try:
        changes = run_operation(host, tr('批量裁剪'), prepare, cancellable=True)
        if tuple(host.ws.pages) != before:
            raise ValueError(tr('工作区已改变，请重新选择页面。'))
        host.ws.edit_pages(changes, tr('批量裁剪'), as_copy=True)
        host.refresh()
        host.statusBar().showMessage(host.shortcut_manager.describe(
            tr('已裁剪 {p0} 页，Ctrl+Z 可撤销。请另存副本。', p0=len(changes))), 6500)
    except OperationCancelled:
        host.statusBar().showMessage(tr('已取消，页面未修改。'), 5000)
    except (ValueError, PdfError) as exc:
        QMessageBox.warning(host, tr('无法裁剪页面'), str(exc))
