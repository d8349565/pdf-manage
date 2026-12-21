"""Batch page splitting, with per-page cuts in displayed-page coordinates."""
from dataclasses import replace

from PyQt6.QtCore import QPointF, QSignalBlocker, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPen
from PyQt6.QtWidgets import (
    QBoxLayout, QDialog, QDialogButtonBox, QGridLayout, QHBoxLayout, QLabel,
    QMessageBox, QScrollArea, QVBoxLayout, QWidget,
)

from app.i18n import tr
from app.output import OperationCancelled
from app.pagegeometry import PT_PER_MM, SplitGrid
from app.pagepreviewlist import ScrollablePagePreview, draw_fitted_page
from app.pagetoolsui import (
    ClearDoubleSpinBox, ClearSpinBox, ElidedButton, ElidedComboBox, PAPER_SIZES, PageScope, spin_mm,
)
from app.pdfio import PdfError
from app.progress import run_operation
from app.themes import set_theme_style
from app.workspace import preferred_scope


class _GridCount(ClearSpinBox):
    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class SplitPreview(ScrollablePagePreview):
    cut_selected = pyqtSignal(str, int)
    cut_moved = pyqtSignal(int, str, int, float)

    def __init__(self, store, pages, grid_for, caption):
        super().__init__(store, pages, draw_content=self.draw_split, page_caption=caption)
        self.grid_for = grid_for
        self.drag = None
        self.selected_line = None
        self.set_fit_page(True)
        self.viewport().setMouseTracking(True)
        self.setAccessibleName(tr('页面分割线预览'))
        self.setToolTip(tr('拖动橙色分割线调整位置，也可输入百分比。'))

    def paper_rect(self, row, rectangle):
        area = super().paper_rect(row, rectangle)
        area.translate(0, max(0, (rectangle.height() - 58 - area.height()) / 2))
        return area

    def draw_split(self, painter, area, row, image):
        draw_fitted_page(painter, area, image)
        grid = self.grid_for(row)
        painter.save()
        painter.translate(area.topLeft())
        painter.setPen(QPen(QColor('#D97706'), 2))
        w, h = area.width(), area.height()
        handles = []
        for i, x in enumerate(grid.x):
            at = round(x * w)
            painter.drawLine(at, 0, at, round(h))
            if self.selected_line == ('x', i):
                handles = [QPointF(at, 6), QPointF(at, h - 6)]
        for i, y in enumerate(grid.y):
            at = round(y * h)
            painter.drawLine(0, at, round(w), at)
            if self.selected_line == ('y', i):
                handles = [QPointF(6, at), QPointF(w - 6, at)]
        painter.setPen(QColor('white'))
        fm = painter.fontMetrics()
        for number, (left, top, right, bottom) in enumerate(grid.cells() if not self.drag else (), 1):
            label = str(number)
            width = fm.horizontalAdvance(label) + 10
            height = fm.height() + 4
            if width + 6 <= (right - left) * w and height + 6 <= (bottom - top) * h:
                box = QRectF(left * w + 3, top * h + 3, width, height)
                painter.fillRect(box, QColor(28, 40, 52, 195))
                painter.drawText(box, Qt.AlignmentFlag.AlignCenter, label)
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        painter.setBrush(QColor('#FFFFFF'))
        painter.setPen(QPen(QColor('#B45309'), 2))
        for point in handles:
            painter.drawEllipse(point, 4, 4)
        painter.restore()

    def hit_test(self, pos):
        index = self.indexAt(pos.toPoint())
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        area = self.paper_rect(row, self.visualRect(index))
        if not area.contains(pos):
            return None
        grid = self.grid_for(row)
        hits = []
        for axis, coord, start, length, cuts in (
                ('x', pos.x(), area.left(), area.width(), grid.x),
                ('y', pos.y(), area.top(), area.height(), grid.y)):
            for i, value in enumerate(cuts):
                offset = coord - start - value * length
                if abs(offset) <= 9:
                    hits.append((abs(offset), row, axis, i, start + offset, length))
        return min(hits)[1:] if hits else None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag = self.hit_test(event.position())
            if self.drag:
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                _, axis, i, _, _ = self.drag
                self.cut_selected.emit(axis, i)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.drag:
            self.drag_to(event.position())
            event.accept()
            return
        hit = self.hit_test(event.position())
        if hit:
            self.setCursor(Qt.CursorShape.SizeHorCursor if hit[1] == 'x' else Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def drag_to(self, pos):
        row, axis, i, origin, length = self.drag
        self.cut_moved.emit(row, axis, i, ((pos.x() if axis == 'x' else pos.y()) - origin) / length)

    def mouseReleaseEvent(self, event):
        if self.drag and event.button() == Qt.MouseButton.LeftButton:
            self.drag_to(event.position())
            self.drag = None
            self.viewport().update()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class _SinglePage:
    """Support a standalone dialog initialized with a single rendered page."""
    def __init__(self, image, size):
        self.image = image
        self.size = size or (image.width(), image.height())

    def page_size(self, ref):
        return self.size

    def render_qimage(self, ref, width):
        return self.image


class PageSplitDialog(QDialog):
    def __init__(self, parent, image=None, page_size=None):
        super().__init__(parent)
        if image is None:
            self.pages = tuple(parent.ws.pages)
            store = parent.store
            selected = parent.ws.target_indices()
            current = parent.ws.preview_index()
        else:
            self.pages = (0,)
            store = _SinglePage(image, page_size)
            selected, current = [0], 0
        self.row = current if not selected or current in selected else selected[0]
        self.page_size = store.page_size(self.pages[self.row])
        self.setWindowTitle(tr('分割页面'))
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        screen = self.screen().availableGeometry()
        self.resize(min(1000, round(screen.width() * .93)), min(800, round(screen.height() * .9)))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        body = QHBoxLayout()
        layout.addLayout(body, 1)
        sidebar = QScrollArea()
        sidebar.setFrameShape(QScrollArea.Shape.NoFrame)
        sidebar.setWidgetResizable(True)
        sidebar.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        panel = QWidget()
        controls = QVBoxLayout(panel)
        controls.setContentsMargins(0, 0, 10, 0)
        controls.setSpacing(10)
        sidebar.setWidget(panel)
        sidebar.setFixedWidth(350)
        settings = QVBoxLayout()
        settings.addWidget(sidebar, 1)
        body.addLayout(settings)
        self.preview = SplitPreview(store, self.pages, self.grid_for, self.caption)
        body.addWidget(self.preview, 1)

        def label(text, style='caption'):
            item = QLabel(text)
            item.setObjectName(style)
            item.setWordWrap(True)
            controls.addWidget(item)
            return item

        label(tr('处理范围'))
        self.scope = PageScope(self.pages, selected)
        self.scope.layout().setDirection(QBoxLayout.Direction.TopToBottom)
        mode = preferred_scope(selected, len(self.pages), default='selected')
        self.scope.mode.setCurrentIndex(self.scope.mode.findData(mode))
        controls.addWidget(self.scope)
        self.range_error = label('', 'hint')
        self.range_error.setTextFormat(Qt.TextFormat.PlainText)
        set_theme_style(self.range_error, 'QLabel#hint { color: #B91C1C; }')

        label(tr('分割方式'))
        self.direction = ElidedComboBox()
        self.direction.addItem(tr('左右分割'), 'vertical')
        self.direction.addItem(tr('上下分割'), 'horizontal')
        self.direction.addItem(tr('网格分割'), 'grid')
        self.direction.setCurrentIndex(0 if self.page_size[0] >= self.page_size[1] else 1)
        self.direction.setAccessibleName(tr('分割方向'))
        self.parts = ElidedComboBox()
        self.parts.addItem(tr('分成 2 页'), 2)
        self.parts.addItem(tr('分成 3 页'), 3)
        self.parts.setAccessibleName(tr('分割后页数'))
        modes = QHBoxLayout()
        modes.addWidget(self.direction, 1)
        modes.addWidget(self.parts, 1)
        controls.addLayout(modes)
        self.grid_fields = QWidget()
        form = QGridLayout(self.grid_fields)
        form.setContentsMargins(0, 0, 0, 0)
        self.rows, self.columns = _GridCount(), _GridCount()
        for i, (name, spin) in enumerate(((tr('行数'), self.rows), (tr('列数'), self.columns))):
            spin.setRange(1, 20)
            spin.setValue(2)
            spin.setKeyboardTracking(False)
            spin.setAccessibleName(name)
            form.addWidget(QLabel(name), 0, 2 * i)
            form.addWidget(spin, 0, 2 * i + 1)
        self.order = ElidedComboBox()
        self.order.setAccessibleName(tr('出页顺序'))
        self.order.addItem(tr('先横向，后纵向'), False)
        self.order.addItem(tr('先纵向，后横向'), True)
        form.addWidget(self.order, 1, 0, 1, 4)
        controls.addWidget(self.grid_fields)
        label(tr('分割线位置'))
        cuts = QHBoxLayout()
        self.line = ElidedComboBox()
        self.line.setAccessibleName(tr('分割线位置'))
        cuts.addWidget(self.line, 1)
        self.cut1, self.cut2 = ClearDoubleSpinBox(), ClearDoubleSpinBox()
        for spin, name in ((self.cut1, tr('第一条分割线的位置')), (self.cut2, tr('第二条分割线的位置'))):
            spin.setSuffix(' %')
            spin.setDecimals(1)
            spin.setSingleStep(.5)
            spin.setKeyboardTracking(False)
            spin.setAccessibleName(name)
            cuts.addWidget(spin, 1)
        controls.addLayout(cuts)
        self.help = label(tr('拖动橙色分割线微调本页。'), 'hint')
        actions = QHBoxLayout()
        self.share = ElidedButton(tr('应用到其他页'))
        self.reset = ElidedButton(tr('还原本页'))
        actions.addWidget(self.share, 1)
        actions.addWidget(self.reset, 1)
        controls.addLayout(actions)
        self.share.clicked.connect(self.apply_common)
        self.reset.clicked.connect(self.reset_page)
        self.paper = ElidedComboBox()
        self.paper.setAccessibleName(tr('分割后的纸张大小'))
        self.paper.setMaxVisibleItems(10)
        self.paper.addItem(tr('保持切后实际尺寸（不缩放）'), "original")
        for key, (name, width, height) in PAPER_SIZES.items():
            self.paper.addItem(f"{name} · {width:g} × {height:g} mm", key)
        self.paper.insertSeparator(self.paper.count())
        self.paper.addItem(tr('自定义尺寸'), "custom")
        self.orientation = ElidedComboBox()
        self.orientation.setAccessibleName(tr('分割后的纸张方向'))
        self.orientation.addItem(tr('自动（按切后形状）'), "auto")
        self.orientation.addItem(tr('纵向'), "portrait")
        self.orientation.addItem(tr('横向'), "landscape")
        self.width_input, self.height_input = spin_mm(), spin_mm(297)
        self.width_input.setAccessibleName(tr('分割后页面宽度'))
        self.height_input.setAccessibleName(tr('分割后页面高度'))
        self.size_form = QGridLayout()
        self.size_form.setColumnStretch(1, 1)
        self.size_labels = (QLabel(tr('分割后尺寸')), QLabel(tr('纸张方向')), QLabel(tr('宽')), QLabel(tr('高')))
        self.size_fields = (self.paper, self.orientation, self.width_input, self.height_input)
        for row, (caption, field) in enumerate(zip(self.size_labels, self.size_fields)):
            self.size_form.addWidget(caption, row, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.size_form.addWidget(field, row, 1)
        controls.addLayout(self.size_form)
        self.result_summary = label('', '')
        self.result_summary.setAccessibleName(tr('分割后的页面尺寸'))
        self.size_hint = label('', 'hint')
        controls.addStretch()
        nav = QHBoxLayout()
        self.previous = ElidedButton(tr('上一页'))
        self.next = ElidedButton(tr('下一页'))
        self.previous.clicked.connect(lambda: self.step(-1))
        self.next.clicked.connect(lambda: self.step(1))
        nav.addWidget(self.previous)
        nav.addWidget(self.next)
        settings.addLayout(nav)
        footer = QHBoxLayout()
        summary = QVBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        summary.addWidget(self.status)
        note = QLabel(tr('可撤销。原有批注和表单保留可见外观，链接与表单不再可点击或填写；原 PDF 在保存前不变。'))
        note.setObjectName('hint')
        note.setWordWrap(True)
        summary.addWidget(note)
        footer.addLayout(summary, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        self.apply = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.apply.setText(tr('分割页面'))
        self.apply.setObjectName('primary')
        self.apply.setDefault(True)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr('取消'))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        footer.addWidget(buttons)
        layout.addLayout(footer)

        # Keep edits by original workspace row, even across range and layout changes.
        self.templates = {}
        self.adjustments = {}
        self.scope.mode.currentIndexChanged.connect(self.reset_rows)
        self.scope.range.textChanged.connect(self.reset_rows)
        for control in (self.direction, self.parts):
            control.currentIndexChanged.connect(self.shape_changed)
        for spin in (self.rows, self.columns):
            spin.valueChanged.connect(self.shape_changed)
        self.line.currentIndexChanged.connect(self.sync_positions)
        self.cut1.valueChanged.connect(lambda value: self.input_cut(0, value))
        self.cut2.valueChanged.connect(lambda value: self.input_cut(1, value))
        for control in (self.order, self.paper, self.orientation):
            control.currentIndexChanged.connect(self.update_preview)
        for spin in (self.width_input, self.height_input):
            spin.valueChanged.connect(self.update_preview)
        self.preview.cut_selected.connect(self.select_cut)
        self.preview.cut_moved.connect(self.move_cut)
        self.preview.page_changed.connect(self.change_page)
        self.preview.verticalScrollBar().valueChanged.connect(self.position_changed)
        self.shape_changed()
        self.reset_rows()

    def reset_rows(self):
        self.preview.drag = None
        try:
            rows = self.scope.indices()
        except ValueError as exc:
            self.preview.set_rows([])
            self.range_error.setText(str(exc))
            self.scope.range.setAccessibleDescription(str(exc))
            self.range_error.show()
            self.update_preview()
            return
        self.range_error.hide()
        self.scope.range.setAccessibleDescription('')
        row = self.row if self.row in rows else rows[0] if rows else self.row
        self.preview.set_rows(rows)
        self.change_page(row)
        if rows:
            self.preview.scroll_to_page(row)

    def step(self, delta):
        bar = self.preview.verticalScrollBar()
        bar.setValue(bar.value() + delta)

    def position_changed(self, position):
        if 0 <= position < len(self.preview.rows):
            self.change_page(self.preview.rows[position])

    def change_page(self, row):
        if row != self.row:
            # Wheel navigation leaves focus in the editor. Commit on the old row first.
            for spin in (self.cut1, self.cut2):
                if spin.hasFocus():
                    spin.interpretText()
            self.preview.drag = None
        self.row = row
        self.page_size = self.preview.paper_size(row)
        self.sync_positions()

    def shape_changed(self):
        self.preview.drag = None
        mode = self.direction.currentData()
        grid = mode == 'grid'
        self.parts.setVisible(not grid)
        self.grid_fields.setVisible(grid)
        if self.rows.value() == self.columns.value() == 1:
            other = self.columns if self.sender() is self.rows else self.rows
            with QSignalBlocker(other):
                other.setValue(2)
        rows, cols = self.rows.value(), self.columns.value()
        if not grid:
            rows, cols = ((1, self.parts.currentData()) if mode == 'vertical'
                          else (self.parts.currentData(), 1))
        self.shape = rows, cols
        self.equal = SplitGrid(tuple(i / cols for i in range(1, cols)),
                               tuple(i / rows for i in range(1, rows)))
        self.common = self.templates.setdefault(self.shape, {})
        self.overrides = self.adjustments.setdefault(self.shape, {})
        self.order.setEnabled(rows > 1 and cols > 1)
        self.line.setVisible(grid)
        self.cut2.setVisible(not grid and self.parts.currentData() == 3)
        with QSignalBlocker(self.line):
            self.line.clear()
            for i in range(cols - 1):
                self.line.addItem(tr('竖线 {p0}', p0=i + 1), ('x', i))
            for i in range(rows - 1):
                self.line.addItem(tr('横线 {p0}', p0=i + 1), ('y', i))
        self.sync_positions()

    def grid_for(self, row):
        grid = self.overrides.get(row, self.common.get(row, self.equal))
        return replace(grid, column_first=self.order.currentData())

    @property
    def cuts(self):
        grid = self.grid_for(self.row)
        return tuple(value * 100 for value in grid.x + grid.y)

    def caption(self, row):
        text = tr('第 {p0} 页', p0=row + 1) + '  ·  ' + self.size_text(self.preview.paper_size(row))
        if row in self.overrides:
            text += '  ·  ' + tr('本页已微调')
        return text

    def sync_positions(self):
        grid = self.grid_for(self.row)
        is_grid = self.direction.currentData() == 'grid'
        self.preview.selected_line = self.line.currentData() if is_grid else None
        self.cut1.setAccessibleName(self.line.currentText() if is_grid else tr('第一条分割线的位置'))
        fields = [(self.cut1, self.line.currentData())]
        if not self.cut2.isHidden():
            fields.append((self.cut2, self.line.itemData(1)))
        for spin, (axis, i) in fields:
            stops = (0., *getattr(grid, axis), 1.)
            with QSignalBlocker(spin):
                spin.setRange(stops[i] * 100 + 5, stops[i + 2] * 100 - 5)
                spin.setValue(stops[i + 1] * 100)
        self.update_preview()

    def input_cut(self, field, percent):
        axis, i = self.line.itemData(1) if field else self.line.currentData()
        self.move_cut(self.row, axis, i, percent / 100)

    def select_cut(self, axis, index):
        if self.direction.currentData() == 'grid':
            self.line.setCurrentIndex(index if axis == 'x' else len(self.equal.x) + index)
        else:
            (self.cut1, self.cut2)[index].setFocus(Qt.FocusReason.MouseFocusReason)

    def move_cut(self, row, axis, index, value):
        if row != self.row or not self.preview.rows:
            return
        grid = self.grid_for(row)
        cuts = list(getattr(grid, axis))
        stops = [0., *cuts, 1.]
        value = max(stops[index] + .05, min(stops[index + 2] - .05, round(value, 3)))
        if abs(value - cuts[index]) < .0005:
            return
        cuts[index] = value
        changed = replace(grid, **{axis: tuple(cuts)}, column_first=False)
        if changed == self.common.get(row, self.equal):
            self.overrides.pop(row, None)
        else:
            self.overrides[row] = changed
        self.sync_positions()

    def apply_common(self):
        grid = replace(self.grid_for(self.row), column_first=False)
        self.overrides.pop(self.row, None)
        kept = 0
        for row in self.preview.rows:
            if row in self.overrides:
                kept += 1
            else:
                self.common[row] = grid
        self.update_preview()
        self.help.setText(tr('已应用到 {p0} 页，保留 {p1} 页微调。', p0=len(self.preview.rows) - kept, p1=kept))

    def reset_page(self):
        self.overrides.pop(self.row, None)
        self.sync_positions()

    def update_preview(self):
        rows = self.preview.rows
        self.preview.viewport().update()
        self.apply.setEnabled(bool(rows))
        self.share.setVisible(len(rows) > 1)
        current = self.overrides.get(self.row, self.common.get(self.row, self.equal))
        self.share.setEnabled(any(row != self.row and row not in self.overrides
                                  and self.common.get(row, self.equal) != current for row in rows))
        for control in (self.line, self.cut1, self.cut2):
            control.setEnabled(bool(rows))
        self.reset.setEnabled(bool(rows) and self.row in self.overrides)
        self.help.setVisible(bool(rows))
        self.status.setVisible(bool(rows))
        self.help.setText(tr('拖动只调整本页。应用到其他页时，保留已微调的页面。')
                          if len(rows) > 1 else tr('拖动橙色分割线微调本页。'))
        self.previous.setEnabled(bool(rows) and self.row != rows[0])
        self.next.setEnabled(bool(rows) and self.row != rows[-1])
        if rows:
            self.status.setText(tr('选中 {p0} 页，分割为 {p1} 页', p0=len(rows), p1=len(rows) * self.equal.count))
        preset = self.paper.currentData()
        for i, visible in ((1, preset in PAPER_SIZES), (2, preset == 'custom'), (3, preset == 'custom')):
            self.size_labels[i].setVisible(visible)
            self.size_fields[i].setVisible(visible)
        target = self.target_size()
        self.size_hint.setText(tr('保持内容实际大小，不缩放；打印时选择“实际大小”或“100%”。')
                               if target is None else tr('每部分内容等比缩放、居中到所选纸张，可能留白。'))
        self.result_summary.setVisible(bool(rows))
        width, height = self.page_size
        sizes = []
        for left, top, right, bottom in self.grid_for(self.row).cells():
            content = (width * (right - left), height * (bottom - top))
            size = target or content
            if self.auto_orient and (size[0] > size[1]) != (content[0] > content[1]):
                size = size[::-1]
            sizes.append(self.size_text(size))
        if len(set(sizes)) == 1:
            text = tr('分割后：{p0} 张 · 每张 {p1}', p0=len(sizes), p1=sizes[0])
        else:
            text = '\n'.join(tr('第 {p0} 张 · {p1}', p0=i, p1=size)
                             for i, size in enumerate(sizes[:3], 1))
            if len(sizes) > 3:
                text += '\n…'
        self.result_summary.setText(text)
        self.result_summary.setToolTip('\n'.join(f'{i}  {size}' for i, size in enumerate(sizes, 1)))

    def accept(self):
        if self.apply.isEnabled():
            super().accept()

    def done(self, result):
        self.preview.shutdown()
        super().done(result)

    @staticmethod
    def size_text(size):
        width, height = (value / PT_PER_MM for value in size)
        ordered = sorted((width, height))
        match = next(((name, w, h) for name, w, h in PAPER_SIZES.values()
                      if abs(ordered[0] - w) <= .75 and abs(ordered[1] - h) <= .75), None)
        name = match[0] if match else ""
        if match and max(abs(ordered[0] - match[1]), abs(ordered[1] - match[2])) > .1:
            name = f'≈ {name}'
        shape = tr('横向') if width > height else tr('纵向')
        prefix = f"{name}（{shape}）· " if name else ""
        return f"{prefix}{width:.1f} × {height:.1f} mm"

    def target_size(self):
        preset = self.paper.currentData()
        if preset == "original":
            return None
        if preset == "custom":
            return self.width_input.value() * PT_PER_MM, self.height_input.value() * PT_PER_MM
        _, width, height = PAPER_SIZES[preset]
        if self.orientation.currentData() == "landscape":
            width, height = height, width
        return width * PT_PER_MM, height * PT_PER_MM

    @property
    def auto_orient(self):
        return self.paper.currentData() in PAPER_SIZES and self.orientation.currentData() == "auto"


def split_pages(host):
    ws = host.ws
    if not ws.target_indices() or not host._allow_operation('modify') or not host._allow_operation('copy'):
        return
    before, outline = tuple(ws.pages), ws.outline
    try:
        dialog = PageSplitDialog(host)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            plan = {row: dialog.grid_for(row) for row in dialog.scope.indices()}
            size, orient = dialog.target_size(), dialog.auto_orient
        finally:
            dialog.preview.shutdown()
            dialog.deleteLater()

        def work(progress, cancel):
            entries = outline if outline is not None else host.store.outline_entries(before)
            changes = host.store.split_grids(before, plan, target_size=size, auto_orient=orient,
                                             progress=progress, cancel=cancel)
            return changes, entries

        changes, entries = run_operation(host, tr('分割页面'), work, cancellable=True)
        if host.ws is not ws or tuple(ws.pages) != before or ws.outline != outline:
            raise ValueError(tr('工作区已改变，请重新选择页面。'))
        ws.replace_pages_with(changes, outline=entries)
        host.refresh()
        host.statusBar().showMessage(host.shortcut_manager.hint(
            'edit.undo', tr('已分割为 {p0} 页；可撤销。', p0=sum(map(len, changes.values())))), 6000)
    except OperationCancelled:
        host._release_unused_docs()
        host.statusBar().showMessage(tr('已取消，页面未修改。'), 5000)
    except (ValueError, PdfError, RuntimeError, OSError) as exc:
        host._release_unused_docs()
        QMessageBox.warning(host, tr('分割失败'), str(exc))
