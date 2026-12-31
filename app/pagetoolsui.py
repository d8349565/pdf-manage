"""Page size controls and a shared, bounded preview for page tools."""
from html import escape

from app.i18n import tr
from app.themes import ui_color

from PyQt6.QtCore import QEvent, QPointF, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (QAbstractSpinBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                             QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy, QSpinBox, QToolTip,
                             QStyle, QStyleOptionComboBox, QStyleOptionFrame, QStyleOptionSpinBox,
                             QVBoxLayout, QWidget)

from app.pagegeometry import PT_PER_MM
from app.pagepreviewlist import ScrollablePagePreview, draw_fitted_page
from app.workspace import parse_page_range


# Name differing B-series standards and 16K variants explicitly instead of guessing.
PAPER_SIZES = {
    'a4': ('A4', 210, 297),
    'a3': ('A3', 297, 420),
    'a5': ('A5', 148, 210),
    'a6': ('A6', 105, 148),
    'b5_jis': ('B5（JIS）', 182, 257),
    'b4_jis': ('B4（JIS）', 257, 364),
    '16k': ('16 开', 195, 270),
    '16k_small': ('16 开', 184, 260),
    'letter': ('Letter', 215.9, 279.4),
    'legal': ('Legal', 215.9, 355.6),
    'b5_iso': ('B5（ISO）', 176, 250),
    'b4_iso': ('B4（ISO）', 250, 353),
}


class ClearComboBox(QComboBox):
    """Keep an explicit dropdown indicator with the application's stylesheet."""
    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()

    def paintEvent(self, event):
        super().paintEvent(event)
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is not None and getattr(app.style(), "_draws_combo_arrow", False):
            return
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        area = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                          QStyle.SubControl.SC_ComboBoxArrow, self)
        center = area.center()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(ui_color('#3B6654' if self.isEnabled() else '#9BAAA1')), 1.6))
        painter.drawPolyline(QPolygonF([QPointF(center.x() - 4, center.y() - 2),
            QPointF(center.x(), center.y() + 2), QPointF(center.x() + 4, center.y() - 2)]))


class ElidedComboBox(ClearComboBox):
    def __init__(self):
        super().__init__()
        self._full_placeholder = ''
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)

    def initStyleOption(self, option):  # noqa: N802 - Qt 回调
        super().initStyleOption(option)
        option.currentText = self._elided(option, option.currentText)

    def _elided(self, option, text):
        text_rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxEditField, self)
        return option.fontMetrics.elidedText(
            " ".join(text.splitlines()), Qt.TextElideMode.ElideRight, max(0, text_rect.width() - 4))

    def setPlaceholderText(self, text):  # noqa: N802 - Qt API
        self._full_placeholder = text
        option = QStyleOptionComboBox()
        super().initStyleOption(option)
        super().setPlaceholderText(self._elided(option, text))

    def resizeEvent(self, event):  # noqa: N802 - Qt 回调
        super().resizeEvent(event)
        if self._full_placeholder:
            self.setPlaceholderText(self._full_placeholder)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip and (value := self.currentText()):
            option = QStyleOptionComboBox()
            self.initStyleOption(option)
            if option.currentText != value:
                parts = [escape(value)]
                if self.toolTip():
                    parts.append(escape(self.toolTip()))
                QToolTip.showText(event.globalPos(), "<qt>" + "<br>".join(parts) + "</qt>", self)
                return True
        return super().event(event)

    def showPopup(self):  # noqa: N802 - Qt 回调
        view = self.view()
        selected_font = QFont(view.font())
        selected_font.setWeight(max(selected_font.weight(), QFont.Weight.DemiBold))
        metrics = QFontMetrics(selected_font)
        widest = max((metrics.horizontalAdvance(self.itemText(row)) for row in range(self.count())), default=0)
        # 选中项加粗，右侧还要为勾选标记、边框和滚动条预留空间。
        width = widest + 46 + view.verticalScrollBar().sizeHint().width()
        view.setMinimumWidth(min(width, self.screen().availableGeometry().width()))
        super().showPopup()


class ElidedLineEdit(QLineEdit):
    def paintEvent(self, event):
        opt = QStyleOptionFrame()
        self.initStyleOption(opt)
        rect = self.style().subElementRect(QStyle.SubElement.SE_LineEditContents, opt, self).adjusted(2, 0, -2, 0)
        if self.hasFocus() or not self.text() or self.fontMetrics().horizontalAdvance(self.text()) <= rect.width():
            return super().paintEvent(event)
        painter = QPainter(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelLineEdit, opt, painter, self)
        painter.setPen(self.palette().text().color())
        painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideMiddle, rect.width()))


class ElidedButton(QPushButton):
    """Keep a full accessible label when a translated action is wider than its slot."""
    def __init__(self, text):
        super().__init__(text)
        self._fit_cache = None
        self.setAccessibleName(text)
        self.setToolTip(text)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setAutoDefault(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_text()

    def changeEvent(self, event):
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit_cache = None
        super().changeEvent(event)

    def fit_text(self):
        name = self.accessibleName()
        key = (self.width(), name, self.font().key())
        if key == self._fit_cache:
            return
        self._fit_cache = key
        metrics = self.fontMetrics()
        padding = max(0, self.sizeHint().width() - metrics.horizontalAdvance(self.text()))
        elided = metrics.elidedText(name, Qt.TextElideMode.ElideRight, max(0, self.width() - padding))
        if elided != self.text():
            self.setText(elided)


def _draw_spin_controls(widget):
    if widget.buttonSymbols() == QAbstractSpinBox.ButtonSymbols.NoButtons:
        return
    option = QStyleOptionSpinBox()
    widget.initStyleOption(option)
    up_area = widget.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, QStyle.SubControl.SC_SpinBoxUp, widget)
    down_area = widget.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, QStyle.SubControl.SC_SpinBoxDown, widget)
    if up_area.isEmpty() and down_area.isEmpty():
        return
    painter = QPainter(widget)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    # Subtle vertical hairline separating the numeric value from the up/down chevrons
    sep_x = min(up_area.left(), down_area.left()) - 0.5
    painter.setPen(QPen(QColor(ui_color('#E5EEEC')), 1.0))
    painter.drawLine(QPointF(sep_x, 5.0), QPointF(sep_x, widget.height() - 5.0))
    color = ui_color('#526B65' if widget.isEnabled() else '#9BAAA1')
    painter.setPen(QPen(QColor(color), 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    for area, up in ((up_area, True), (down_area, False)):
        if area.isEmpty():
            continue
        cx, cy = area.center().x() + 0.5, area.center().y() + (0.8 if up else -0.4)
        dy = -1.6 if up else 1.6
        painter.drawPolyline(QPolygonF([
            QPointF(cx - 3.0, cy - dy),
            QPointF(cx, cy + dy),
            QPointF(cx + 3.0, cy - dy),
        ]))


class ClearSpinBox(QSpinBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        _draw_spin_controls(self)


class ClearDoubleSpinBox(QDoubleSpinBox):
    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()

    def paintEvent(self, event):
        super().paintEvent(event)
        _draw_spin_controls(self)


class PageScope(QWidget):
    def __init__(self, pages, selected, parent=None):
        super().__init__(parent)
        self.pages, self.selected = pages, selected
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.mode = ClearComboBox()
        if selected:
            self.mode.addItem(tr('所选页面（{p0} 页）', p0=f'{len(selected)}'), 'selected')
        self.mode.addItem(tr('全部页面（{p0} 页）', p0=f'{len(pages)}'), 'all')
        self.mode.addItem(tr('指定页码'), 'range')
        self.mode.setAccessibleName(tr('处理页面范围'))
        self.range = QLineEdit()
        self.range.setPlaceholderText(tr('例如 1-3，5'))
        self.range.setAccessibleName(tr('指定页码'))
        layout.addWidget(self.mode)
        layout.addWidget(self.range)
        self.mode.currentIndexChanged.connect(self.sync)
        self.sync()

    def sync(self):
        self.range.setEnabled(self.mode.currentData() == 'range')
        self.range.setVisible(self.mode.currentData() == 'range')

    def indices(self):
        mode = self.mode.currentData()
        if mode == 'selected':
            return list(self.selected)
        if mode == 'all':
            return list(range(len(self.pages)))
        return sorted(set(parse_page_range(self.range.text(), len(self.pages))))


def spin_mm(value=210):
    spin = ClearDoubleSpinBox()
    spin.setRange(3.53, 5080)
    spin.setDecimals(2)
    spin.setSuffix(' mm')
    spin.setValue(value)
    return spin


class PageSizeDialog(QDialog):
    def __init__(self, host, image, selected=None):
        super().__init__(host)
        self.host, self.pages = host, tuple(host.ws.pages)
        self.setWindowTitle(tr('调整页面大小'))
        layout = QVBoxLayout(self)
        selected = host.ws.target_indices() if selected is None else selected
        self.scope = PageScope(self.pages, selected)
        form = QFormLayout()
        form.addRow(tr('处理范围'), self.scope)
        self.preset = ClearComboBox()
        self.preset.setAccessibleName(tr('目标纸张大小'))
        self.preset.setMaxVisibleItems(10)
        for key, (name, width, height) in PAPER_SIZES.items():
            self.preset.addItem(f'{name} · {width:g} × {height:g} mm', key)
        self.preset.insertSeparator(self.preset.count())
        for text, value in (('匹配参考页', 'reference'), ('自定义尺寸', 'custom')):
            self.preset.addItem(text, value)
        form.addRow(tr('纸张大小'), self.preset)
        self.reference = ClearSpinBox()
        self.reference.setRange(0, len(self.pages))
        self.reference.setSpecialValueText('请选择参考页')
        self.reference.setPrefix(tr('第 '))
        self.reference.setSuffix(tr(' 页'))
        chosen = selected
        self.reference.setValue(min(chosen) if chosen and min(chosen) > 0 else 0)
        form.addRow(tr('参考页面'), self.reference)
        self.orientation = ClearComboBox()
        self.orientation.addItem(tr('纵向'), False)
        self.orientation.addItem(tr('横向'), True)
        form.addRow(tr('纸张方向'), self.orientation)
        sizes = QHBoxLayout()
        self.width_input, self.height_input = spin_mm(), spin_mm(297)
        self.width_input.setAccessibleName(tr('目标页面宽度'))
        self.height_input.setAccessibleName(tr('目标页面高度'))
        sizes.addWidget(QLabel(tr('宽')))
        sizes.addWidget(self.width_input)
        sizes.addWidget(QLabel(tr('高')))
        sizes.addWidget(self.height_input)
        form.addRow(tr('实际宽高'), sizes)
        self.form = form
        body = QHBoxLayout()
        form.setFormAlignment(Qt.AlignmentFlag.AlignTop)
        body.addLayout(form)
        self.preview = ScrollablePagePreview(host.store, self.pages, paper_size=self.preview_size,
                                             draw_content=self.draw_preview)
        body.addWidget(self.preview, 1)
        layout.addLayout(body)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        hint = QLabel(tr('滚轮查看上下页。只处理所选范围，内容等比居中，可能留白；可撤销，保存时另存副本。'))
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr('应用到页面'))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr('取消'))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        for control in (self.preset, self.orientation, self.scope.mode):
            control.currentIndexChanged.connect(self.sync)
        for control in (self.reference, self.width_input, self.height_input):
            control.valueChanged.connect(self.sync)
        self.scope.range.textChanged.connect(self.sync)
        self.sync()

    def target_size(self):
        preset = self.preset.currentData()
        if preset == 'reference':
            if not self.reference.value():
                raise ValueError('请选择用来匹配尺寸的参考页。')
            return self.host.store.page_size(self.pages[self.reference.value() - 1])
        if preset in PAPER_SIZES:
            _, width, height = PAPER_SIZES[preset]
            size = (width, height)
            if self.orientation.currentData():
                size = size[::-1]
            return tuple(value * PT_PER_MM for value in size)
        return self.width_input.value() * PT_PER_MM, self.height_input.value() * PT_PER_MM

    def sync(self, *_):
        preset = self.preset.currentData()
        self.form.setRowVisible(2, preset == 'reference')
        self.form.setRowVisible(3, preset in PAPER_SIZES)
        self.form.setRowVisible(4, preset == 'custom')
        self.reference.setEnabled(preset == 'reference')
        self.orientation.setEnabled(preset in PAPER_SIZES)
        self.width_input.setEnabled(preset == 'custom')
        self.height_input.setEnabled(preset == 'custom')
        try:
            indices = self.scope.indices()
            self.preview.set_rows(indices)
            size = self.target_size()
            if not indices:
                raise ValueError('请至少选择一页。')
            if preset != 'custom':
                for spin, value in zip((self.width_input, self.height_input), size):
                    spin.blockSignals(True)
                    spin.setValue(value / PT_PER_MM)
                    spin.blockSignals(False)
            self.status.setText(tr('将调整 {p0} 页 · {p1} × {p2} mm', p0=f'{len(indices)}', p1=f'{size[0] / PT_PER_MM:.2f}', p2=f'{size[1] / PT_PER_MM:.2f}'))
            self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(True)
        except ValueError as exc:
            self.status.setText(str(exc))
            self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        self.preview.refresh_pages(layout=True)

    def preview_size(self, row):
        try:
            return self.target_size()
        except ValueError:
            return self.host.store.page_size(self.pages[row])

    def draw_preview(self, painter, rectangle, row, image):
        draw_fitted_page(painter, rectangle, image)

    def done(self, result):
        self.preview.shutdown()
        super().done(result)


def prepare_geometry(store, pages, indices, make_edit, progress, cancel):
    """Replay every candidate before committing a single undoable batch."""
    from app.output import check_cancel
    from app.pdfio import PdfError
    changes = {}
    for step, row in enumerate(indices):
        check_cancel(cancel)
        ref = pages[row]
        try:
            candidate = ref.edited(make_edit(ref))
            with store._render_page(candidate, cancel):
                pass
        except (ValueError, PdfError) as exc:
            raise ValueError(tr('第 {p0} 页：{p1}', p0=row + 1, p1=str(exc))) from exc
        changes[row] = candidate
        progress(step + 1, len(indices), tr('第 {p0} 页 · {p1}', p0=row + 1, p1=f'{step + 1} / {len(indices)}'))
    check_cancel(cancel)
    return changes


def resize_pages(host):
    from app.output import OperationCancelled
    from app.pagegeometry import geometry_edit
    from app.pdfio import PdfError
    from app.progress import run_operation
    from PyQt6.QtWidgets import QMessageBox
    if not host.ws.pages or not host._allow_operation('content_edit'):
        return
    before = tuple(host.ws.pages)
    selected = host.ws.target_indices()
    try:
        dialog = PageSizeDialog(host, None, selected)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return
        indices, size = dialog.scope.indices(), dialog.target_size()
        dialog.deleteLater()
        def prepare(progress, cancel):
            return prepare_geometry(host.store, before, indices,
                                    lambda ref: geometry_edit(host.store, ref, size), progress, cancel)
        changes = run_operation(host, '调整页面大小', prepare, cancellable=True)
        if tuple(host.ws.pages) != before:
            raise ValueError('工作区已改变，请重新选择页面。')
        host.ws.edit_pages(changes, '调整页面大小')
        host.refresh()
        host.statusBar().showMessage(host.shortcut_manager.describe(tr('已调整 {p0} 页；Ctrl+Z 可撤销，保存时另存副本。', p0=f'{len(changes)}')), 6500)
    except OperationCancelled:
        host.statusBar().showMessage(tr('已取消，页面未修改。'), 5000)
    except (ValueError, PdfError) as exc:
        QMessageBox.warning(host, tr('无法调整页面大小'), str(exc))
