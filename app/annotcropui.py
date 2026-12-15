"""Independent region extraction; selections never become document edits."""
from __future__ import annotations
from collections import defaultdict
from pathlib import Path

from app.i18n import tr

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPen
from PyQt6.QtWidgets import (QApplication, QCheckBox, QDialog, QDialogButtonBox,
    QFormLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout, QWidget)

from app.annotcrop import crop_overwrite_reason, crop_regions, crop_sheets, export_annotation_crop, needs_output_protection
from app.annotcroppreview import CropOutputPreview
from app.output import OperationCancelled, check_cancel
from app.pagepreviewlist import ScrollablePagePreview, draw_fitted_page
from app.pagetoolsui import ClearComboBox, PageScope
from app.pdfio import PdfError
from app.progress import run_operation
from app.themes import ui_color
from app.workspace import preferred_scope


class RegionPreview(ScrollablePagePreview):
    changed = pyqtSignal()
    draft_changed = pyqtSignal()
    before_edit = pyqtSignal()
    region_removed = pyqtSignal(int, int)

    def __init__(self, store, pages, parent=None):
        super().__init__(store, pages, parent, draw_content=self.draw_regions)
        self.regions, self.reference_regions = {}, {}
        self.selected = self.drag = self.draft = None
        self.editable = True
        self.click_selection = False
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        self.setAccessibleName(tr('区域摘录预览，拖动或点击两个角画框；拖动框内移动，拖动角点调整大小'))
        self.verticalScrollBar().valueChanged.connect(self.cancel_drag)

    def shown_regions(self):
        return self.regions if self.editable else self.reference_regions

    def draw_regions(self, painter, paper, row, image):
        draw_fitted_page(painter, paper, image)
        width, height = self.store.page_size(self.pages[row])
        painter.save()
        painter.setClipRect(paper)
        for index, area in enumerate(self.shown_regions().get(row, ())):
            if self.drag and self.drag[:2] == (row, index):
                continue
            rectangle = QRectF(paper.x() + area.x() * paper.width() / width,
                paper.y() + area.y() * paper.height() / height,
                area.width() * paper.width() / width, area.height() * paper.height() / height)
            painter.setPen(QPen(QColor(ui_color('#0F766E')), 2))
            painter.fillRect(rectangle, QColor(15, 118, 110, 26))
            painter.drawRect(rectangle)
            painter.drawText(rectangle.adjusted(5, 3, -3, -3), Qt.AlignmentFlag.AlignTop, str(index + 1))
            if self.editable and self.selected == (row, index):
                for corner in (rectangle.topLeft(), rectangle.topRight(), rectangle.bottomLeft(), rectangle.bottomRight()):
                    painter.fillRect(QRectF(corner.x() - 4, corner.y() - 4, 8, 8), QColor(ui_color('#0F766E')))
        if self.drag and self.drag[0] == row and self.draft is not None:
            area = self.draft
            painter.setPen(QPen(QColor(ui_color('#0F766E')), 2, Qt.PenStyle.DashLine))
            painter.drawRect(QRectF(paper.x() + area.x() * paper.width() / width,
                paper.y() + area.y() * paper.height() / height,
                area.width() * paper.width() / width, area.height() * paper.height() / height))
        painter.restore()

    def cancel_drag(self, *_):
        active = self.drag is not None
        self.drag = self.draft = None
        self.click_selection = False
        self.viewport().update()
        if active:
            self.changed.emit()

    def set_rows(self, rows, remove_group=''):
        self.cancel_drag()
        super().set_rows(rows, remove_group)

    def local_point(self, row, position):
        index = self.page_model.index(self.rows.index(row))
        paper = self.paper_rect(row, self.visualRect(index))
        width, height = self.store.page_size(self.pages[row])
        return QPointF(max(0, min(width, (position.x() - paper.x()) * width / paper.width())),
                       max(0, min(height, (position.y() - paper.y()) * height / paper.height())))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.cancel_drag()
            return
        if not self.editable or event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        if self.drag and self.click_selection:
            self.update_draft(event.position())
            return
        index = self.indexAt(event.position().toPoint())
        if not index.isValid():
            return
        row = self.rows[index.row()]
        paper = self.paper_rect(row, self.visualRect(index))
        if not paper.contains(event.position()) or self.image_key(row) not in self.images:
            return
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        point = self.local_point(row, event.position())
        radius = 9 * self.store.page_size(self.pages[row])[0] / paper.width()
        for number in reversed(range(len(self.regions.get(row, ())))):
            area = self.regions[row][number]
            corners = ((area.topLeft(), area.bottomRight()), (area.topRight(), area.bottomLeft()),
                       (area.bottomLeft(), area.topRight()), (area.bottomRight(), area.topLeft()))
            for corner, opposite in corners:
                if (point - corner).manhattanLength() <= radius:
                    self.drag = (row, number, opposite, QRectF(area), 'resize')
                    break
            if self.drag:
                break
            if area.contains(point):
                self.drag = (row, number, point, QRectF(area), 'move')
                break
        if self.drag is None:
            self.drag = (row, None, point, QRectF(), 'new')
        self.selected = (row, self.drag[1]) if self.drag[1] is not None else None
        self.update_draft(event.position())
        self.changed.emit()

    def update_draft(self, position):
        row, _, anchor, original, mode = self.drag
        point = self.local_point(row, position)
        if mode == 'move':
            area = original.translated(point - anchor)
            width, height = self.store.page_size(self.pages[row])
            area.moveLeft(max(0, min(width - area.width(), area.left())))
            area.moveTop(max(0, min(height - area.height(), area.top())))
        else:
            area = QRectF(anchor, point).normalized()
        if self.draft != area:
            self.draft = area
            self.viewport().update()
            self.draft_changed.emit()

    def mouseMoveEvent(self, event):
        if self.drag:
            self.update_draft(event.position())
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if not self.drag or event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        self.update_draft(event.position())
        row, number, _, original, mode = self.drag
        area = QRectF(self.draft)
        if (area.width() < 2 or area.height() < 2) and mode == 'new':
            self.click_selection = True
            return
        self.cancel_drag()
        if area.width() < 2 or area.height() < 2 or area == original:
            return
        self.before_edit.emit()
        areas = self.regions.setdefault(row, [])
        if number is None:
            number = len(areas)
            areas.append(area)
        else:
            areas[number] = area
        self.selected = row, number
        self.changed.emit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.drag:
            self.cancel_drag()
            event.accept()
        else:
            super().keyPressEvent(event)

    def delete_selected(self):
        self.cancel_drag()
        if self.editable and self.selected:
            row, number = self.selected
            self.before_edit.emit()
            self.regions[row].pop(number)
            self.region_removed.emit(row, number)
            self.selected = None
            self.changed.emit()

class AnnotationCropDialog(QDialog):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.workspace = host, host.ws
        self.snapshot = self.workspace._fingerprint()
        self.pages = self.snapshot[0]
        self.current_path = self.workspace.last_saved_path or self.workspace.path
        self.overwrite_reason = crop_overwrite_reason(host.store, self.pages, self.current_path)
        self.saved_result = None
        self.loaded, self.annotation_regions = None, {}
        self.positions = defaultdict(dict)
        self.undo_history = defaultdict(list)
        self.setWindowTitle(tr('区域摘录'))
        self.setMinimumSize(820, 540)
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1120, round(screen.width() * .9)), min(800, round(screen.height() * .9)))
        outer = QVBoxLayout(self)
        self.instructions = QLabel(tr('在右侧逐页画框，摘出需要的内容。拖动或点击两个角画框；拖动框内可移动，拖动角点可调整大小。'))
        self.instructions.setWordWrap(True)
        outer.addWidget(self.instructions)
        body = QHBoxLayout()
        controls = QWidget()
        controls.setMaximumWidth(340)
        sidebar = QVBoxLayout(controls)
        sidebar.setContentsMargins(0, 0, 8, 0)
        self.scope = PageScope(self.pages, sorted(host.ws.selected), self)
        self.scope.mode.setCurrentIndex(self.scope.mode.findData(preferred_scope(host.ws.selected, len(self.pages))))
        form = QFormLayout()
        form.addRow(tr('页面范围'), self.scope)
        self.source = ClearComboBox()
        for label, value in ((tr('手动画框'), 'regions'), (tr('已有矩形批注'), 'annot'), (tr('页边距（每边 12.7 mm）'), 'margin')):
            self.source.addItem(label, value)
        self.source.setAccessibleName(tr('摘录选区来源'))
        form.addRow(tr('选区来源'), self.source)
        self.layout_mode = ClearComboBox()
        self.layout_mode.addItem(tr('拼到 A4 上，便于打印'), 'flow')
        self.layout_mode.addItem(tr('每个区域单独一页'), 'per')
        self.layout_mode.setAccessibleName(tr('新 PDF 的排版方式'))
        form.addRow(tr('输出排版'), self.layout_mode)
        sidebar.addLayout(form)
        self.expand = QCheckBox(tr('合并同页选区'))
        self.expand.setToolTip(tr('同页的多个框合并为一个区域，会包含框之间的内容。'))
        sidebar.addWidget(self.expand)
        self.output_preview = CropOutputPreview(host.store, self.pages, self)
        self.output_position = sidebar.count()
        sidebar.addWidget(self.output_preview, 2)
        self.sidebar, self.body = sidebar, body
        self.output_preview.toggle_size.connect(self.toggle_output_size)
        sidebar.addWidget(QLabel(tr('已选区域')))
        self.region_list = QListWidget()
        self.region_list_full_height = self.region_list.maximumHeight()
        self.region_list.setMinimumHeight(42)
        self.region_list.setMaximumHeight(115)
        self.region_list.setAccessibleName(tr('已选区域，选择后可删除或调整'))
        sidebar.addWidget(self.region_list, 1)
        actions = QHBoxLayout()
        self.delete = QPushButton(tr('删除所选'))
        self.undo_button = QPushButton(tr('撤销选区操作'))
        actions.addWidget(self.delete)
        actions.addWidget(self.undo_button)
        sidebar.addLayout(actions)
        note = QLabel(self.overwrite_reason or tr('仅保存摘录的区域。覆盖当前 PDF 会替换整份文件。'))
        note.setWordWrap(True)
        sidebar.addWidget(note)
        self.preview = RegionPreview(host.store, self.pages, self)
        body.addWidget(controls)
        body.addWidget(self.preview, 1)
        outer.addLayout(body, 1)
        self.feedback = QLabel()
        self.feedback.setWordWrap(True)
        outer.addWidget(self.feedback)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.start = buttons.button(QDialogButtonBox.StandardButton.Save)
        self.start.setText(tr('另存为…'))
        self.start.setObjectName('primary')
        self.start.setDefault(True)
        self.overwrite = buttons.addButton(tr('覆盖当前 PDF…'), QDialogButtonBox.ButtonRole.DestructiveRole)
        self.overwrite.setAutoDefault(False)
        self.overwrite.setProperty('danger', True)
        self.overwrite.setToolTip(self.overwrite_reason or self.current_path)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr('取消'))
        buttons.accepted.connect(self.save_result)
        self.overwrite.clicked.connect(lambda: self.save_result(overwrite=True))
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)
        self.scope.mode.currentIndexChanged.connect(self.sync_range)
        self.scope.range.textChanged.connect(self.sync_range)
        self.source.currentIndexChanged.connect(self.sync_range)
        self.layout_mode.currentIndexChanged.connect(self.layout_changed)
        self.expand.toggled.connect(self.layout_changed)
        self.draft_timer = QTimer(self)
        self.draft_timer.setSingleShot(True)
        self.draft_timer.setInterval(90)
        self.draft_timer.timeout.connect(self.update_output_preview)
        self.preview.draft_changed.connect(self.schedule_draft_preview)
        self.preview.changed.connect(self.refresh)
        self.preview.before_edit.connect(lambda: self.remember_edit(include_regions=True))
        self.preview.region_removed.connect(self.remove_region_position)
        self.output_preview.view.picked.connect(self.pick_output_region)
        self.output_preview.view.moved.connect(self.move_output_region)
        self.output_preview.view.move_state_changed.connect(self.update_save_status)
        self.region_list.currentItemChanged.connect(self.select_region)
        self.delete.clicked.connect(self.preview.delete_selected)
        self.undo_button.clicked.connect(self.undo_edit)
        from app.shortcuts import bind_window
        bind_window(self)
        self.sync_range()

    def indices(self):
        return self.scope.indices()

    def current_positions(self):
        if self.layout_mode.currentData() != 'flow':
            return {}
        source = self.source.currentData()
        merged = self.expand.isChecked()
        return {(row, number): point for (grouped, row, number), point in self.positions[source].items()
                if grouped == merged}

    def remember_edit(self, *, include_regions=False):
        source = self.source.currentData()
        # Committed boxes are replaced, not mutated, when the user moves or resizes them.
        regions = {row: list(areas) for row, areas in self.preview.regions.items()} if include_regions else None
        self.undo_history[source].append((regions, self.positions[source].copy()))

    def undo_edit(self):
        if self.output_preview.view.cancel_move():
            return
        source = self.source.currentData()
        if self.undo_history[source]:
            self.preview.cancel_drag()
            regions, self.positions[source] = self.undo_history[source].pop()
            if regions is not None:
                self.preview.regions = regions
                self.preview.selected = None
            self.refresh()

    def remove_region_position(self, row, number):
        # Deletion shifts the following box numbers on this input page only.
        positions = {}
        for (merged, page, index), point in self.positions['regions'].items():
            if page == row:
                if (merged and not self.preview.regions[row]) or (not merged and index == number):
                    continue
                if not merged and index > number:
                    index -= 1
            positions[merged, page, index] = point
        self.positions['regions'] = positions

    def pick_output_region(self, row, number):
        if self.preview.selected != (row, number):
            self.preview.selected = (row, number)
            self.preview.scroll_to_page(row)
            self.refresh()

    def move_output_region(self, row, number, x, y):
        if self.layout_mode.currentData() != 'flow' or self.preview.drag:
            return
        self.remember_edit()
        self.positions[self.source.currentData()][self.expand.isChecked(), row, number] = (x, y)
        self.preview.selected = (row, number)
        self.refresh()

    def toggle_output_size(self):
        panel = self.output_preview
        panel.view.cancel_move()
        expand = not panel.expanded
        if expand:
            if self.preview.drag or not panel.sheets:
                return
            self.body.addWidget(panel, 1)
            self.region_list.setMaximumHeight(self.region_list_full_height)
        else:
            self.sidebar.insertWidget(self.output_position, panel, 2)
            self.region_list.setMaximumHeight(115)
        panel.set_expanded(expand)
        self.preview.setVisible(not expand)
        self.instructions.setVisible(not expand)
        panel.show()
        (panel.view if expand else self.preview).setFocus(Qt.FocusReason.OtherFocusReason)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.output_preview.view.cancel_move():
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and self.output_preview.expanded:
            self.toggle_output_size()
            event.accept()
            return
        super().keyPressEvent(event)

    def sync_range(self, *_):
        self.output_preview.view.cancel_move()
        try:
            indices = self.indices()
            self.preview.set_rows(indices)
            self.preview.selected = None
            source = self.source.currentData()
            self.preview.editable = source == 'regions'
            self.output_preview.empty.setText(tr('框选后，这里会显示保存效果。') if self.preview.editable
                                              else tr('所选范围内没有可摘录区域。'))
            if source == 'annot':
                if self.loaded != tuple(indices):
                    def read(progress, cancel):
                        regions = {}
                        for number, row in enumerate(indices):
                            check_cancel(cancel)
                            areas = crop_regions(self.host.store, self.pages[row], row, source, cancel=cancel)
                            regions[row] = [QRectF(area.x0, area.y0, area.width, area.height) for area in areas]
                            progress(number + 1, len(indices), '正在读取已有矩形批注…')
                        return regions
                    self.annotation_regions = run_operation(self, '读取矩形批注', read, cancellable=True)
                    self.loaded = tuple(indices)
                self.preview.reference_regions = self.annotation_regions
            elif source == 'margin':
                self.preview.reference_regions = {}
                for row in indices:
                    areas = crop_regions(self.host.store, self.pages[row], row, source)
                    self.preview.reference_regions[row] = [QRectF(area.x0, area.y0, area.width, area.height) for area in areas]
            self.preview.viewport().setCursor(Qt.CursorShape.CrossCursor if self.preview.editable else Qt.CursorShape.ArrowCursor)
            self.refresh()
        except (ValueError, PdfError, RuntimeError, OperationCancelled) as exc:
            self.preview.set_rows([])
            self.result_regions = {}
            self.output_preview.set_sheets([], None)
            self.feedback.setText(str(exc))
            self.set_save_enabled(False)

    def set_save_enabled(self, enabled):
        self.start.setEnabled(enabled)
        self.overwrite.setEnabled(enabled and not self.overwrite_reason)

    def layout_changed(self):
        self.output_preview.view.cancel_move()
        self.refresh()

    def schedule_draft_preview(self):
        if not self.draft_timer.isActive():
            self.draft_timer.start()

    def update_output_preview(self):
        view = self.preview
        selected = view.selected
        regions = self.result_regions
        if view.drag and view.draft is not None and min(view.draft.width(), view.draft.height()) >= 2:
            row, number = view.drag[:2]
            areas = list(regions.get(row, ()))
            if number is None:
                number = len(areas)
                areas.append(view.draft.getCoords())
            else:
                areas[number] = view.draft.getCoords()
            regions = {**regions, row: areas}
            selected = (row, number)
        merge = self.expand.isChecked()
        layout = self.layout_mode.currentData()
        sheets = crop_sheets(sorted(regions.items()), layout, merge, self.source.currentData())
        self.output_preview.set_sheets(sheets, (selected[0], 0) if merge and selected else selected,
                                      movable=layout == 'flow' and view.drag is None, positions=self.current_positions())
        if view.drag:
            self.output_preview.enlarge.setEnabled(False)

    def refresh(self, *_):
        self.draft_timer.stop()
        try:
            self.indices()
        except ValueError as exc:
            self.result_regions = {}
            self.output_preview.set_sheets([], None)
            self.feedback.setText(str(exc))
            self.set_save_enabled(False)
            return
        selected = self.preview.selected
        self.region_list.blockSignals(True)
        self.region_list.clear()
        self.result_regions = {}
        shown = self.preview.shown_regions()
        for row in self.preview.rows:
            areas = shown.get(row, ())
            if areas:
                self.result_regions[row] = [area.getCoords() for area in areas]
            for number, area in enumerate(areas):
                item = QListWidgetItem(tr('第 {p0} 页 · 区域 {p1}', p0=f'{row + 1}', p1=f'{number + 1}'))
                item.setData(Qt.ItemDataRole.UserRole, (row, number))
                self.region_list.addItem(item)
                if selected == (row, number):
                    self.region_list.setCurrentItem(item)
        self.region_list.blockSignals(False)
        self.delete.setEnabled(self.preview.editable and self.region_list.currentItem() is not None)
        self.undo_button.setEnabled(bool(self.undo_history[self.source.currentData()]))
        self.update_output_preview()
        self.update_save_status()
        self.preview.viewport().update()

    def update_save_status(self):
        sheets = self.output_preview.sheets
        count = sum(len(sheet.placements) for sheet in sheets)
        if self.output_preview.view.moving:
            self.feedback.setText(tr('松开鼠标放置选区，按 Esc 取消这次移动。'))
        elif count and self.layout_mode.currentData() == 'flow':
            self.feedback.setText(tr('已选 {p0} 个区域，预计保存 {p1} 页。可在成品预览里拖动选区调整位置。', p0=count, p1=len(sheets)))
        elif count:
            self.feedback.setText(tr('已选 {p0} 个区域，预计保存 {p1} 页。', p0=count, p1=len(sheets)))
        else:
            self.feedback.setText(tr('请在右侧需要的页面上画框；每个页面分别选择区域。') if self.preview.editable else tr('所选范围内没有可摘录区域。'))
        if self.preview.drag:
            self.feedback.setText(tr('请完成当前选区后导出；按 Esc 可取消当前绘制。'))
        self.set_save_enabled(bool(count) and self.preview.drag is None and not self.output_preview.view.moving)

    def select_region(self, item, _):
        if item is not None:
            self.preview.selected = item.data(Qt.ItemDataRole.UserRole)
            self.preview.scroll_to_page(self.preview.selected[0])
            self.preview.viewport().update()
            self.update_output_preview()
        self.delete.setEnabled(self.preview.editable and item is not None)

    def options(self):
        return dict(source=self.source.currentData(), layout=self.layout_mode.currentData(),
            expand=self.expand.isChecked(), range=','.join(str(index + 1) for index in self.indices()),
            positions=self.current_positions(),
            regions={row: [area.getCoords() for area in areas] for row, areas in self.preview.regions.items()})

    def save_result(self, *, overwrite=False):
        from app.exportdialogs import EncryptionDialog, new_pdf_path
        from app.savesettings import OverwriteDialog

        if not self.start.isEnabled() or (overwrite and not self.overwrite.isEnabled()) or getattr(self, '_task_dialog', None):
            return
        options = self.options()
        if overwrite:
            path = self.current_path
            confirm = OverwriteDialog(self, [path], show_reminder=False, message=tr(
                '整份 PDF 将替换为摘录结果，只显示选中的区域。原有的书签、附件和辅助阅读信息将丢失。'))
            try:
                if confirm.exec() != QDialog.DialogCode.Accepted:
                    return
            finally:
                confirm.deleteLater()
        else:
            if needs_output_protection(self.host.store, self.pages):
                protection = EncryptionDialog(self, allow_plain=True)
                try:
                    if protection.exec() != QDialog.DialogCode.Accepted:
                        return
                    options.update(encryption=protection.setting, unencrypted_confirmed=protection.setting is None)
                finally:
                    protection.setting = None
                    protection.deleteLater()
            stem = Path(self.current_path or tr('文档')).stem
            path = new_pdf_path(self, self.host.store, tr('区域摘录导出'), tr('{p0}_区域摘录.pdf', p0=stem))
            if not path:
                return
        if self.host.ws is not self.workspace or self.workspace._fingerprint() != self.snapshot:
            QMessageBox.information(self, tr('区域摘录未完成'), tr('文档已改变，请重新选择区域。'))
            return
        try:
            self.saved_result = run_operation(self, tr('区域摘录'), lambda progress, cancel:
                export_annotation_crop(self.host.store, self.pages, options, path, progress, cancel,
                                       overwrite_path=self.current_path if overwrite else None),
                cancellable=True, show_delay_ms=0)
        except OperationCancelled:
            self.feedback.setText(tr('已取消保存，可以继续调整选区。'))
            return
        except Exception as exc:
            QMessageBox.warning(self, tr('区域摘录未完成'), str(exc))
            return
        self.accept()

    def done(self, result):
        if result == QDialog.DialogCode.Accepted and (not self.start.isEnabled() or self.preview.drag or self.output_preview.view.moving):
            return
        self.draft_timer.stop()
        self.output_preview.view.shutdown()
        self.preview.shutdown()
        super().done(result)


def open_annotation_crop(host):
    if host._saving or getattr(host, '_task_dialog', None) or not host.ws.pages:
        return
    tools = getattr(host, 'annotation_tools', None)
    if tools is not None and not tools.finish_text_box():
        return
    if not host._allow_operation('copy'):
        return
    host._saving = True
    try:
        dialog = AnnotationCropDialog(host)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.saved_result is None:
                return
            result, workspace, snapshot = dialog.saved_result, dialog.workspace, dialog.snapshot
        finally:
            dialog.deleteLater()
        path = result['path']
        try:
            if 'pages' in result:
                pages = result['pages']
                if workspace._fingerprint() == snapshot:
                    workspace._push(pages, path, tr('区域摘录'), outline=None)
                    workspace.rebase_to_saved_file(path, pages)
                else:
                    workspace.record_saved_snapshot(path, pages, None)
                host.refresh()
                host._release_unused_docs()
                host.reading_history.touch(path)
            else:
                box = QMessageBox(QMessageBox.Icon.Information, tr('区域摘录完成'),
                    tr('已导出 {p0} 个区域，共 {p1} 页：\n{p2}', p0=result['regions'], p1=result['out_pages'], p2=path), parent=host)
                box.setTextFormat(Qt.TextFormat.PlainText)
                open_file = box.addButton(tr('打开新 PDF'), QMessageBox.ButtonRole.ActionRole)
                close = box.addButton(tr('完成'), QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(close)
                box.setEscapeButton(close)
                box.exec()
                open_result = box.clickedButton() is open_file
                box.deleteLater()
                if open_result and host._open_files_in_tabs([path]):
                    host.ws.last_saved_path = path
            host.statusBar().showMessage(tr('已保存到 {p0}', p0=path), 8000)
        except Exception:
            QMessageBox.warning(host, tr('文件已保存'), tr('文件已成功保存到：\n{p0}\n界面刷新未完成，请重新打开该文件查看。', p0=path))
    finally:
        host._saving = False
