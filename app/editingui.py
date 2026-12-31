"""Lazily created outline and review controls for the existing reader."""
from __future__ import annotations
from app.i18n import tr, mark_text
from app.themes import CommandMenu, set_theme_style, ui_color

from dataclasses import dataclass, replace
from bisect import bisect_right
import math
import uuid
from time import perf_counter

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QItemSelection, QItemSelectionModel, QPointF, QRect, QRectF, QSignalBlocker, QSize, QTimer, Qt
from PyQt6.QtGui import QAction, QActionGroup, QColor, QContextMenuEvent, QIcon, QFont, QFontMetrics, QImage, QPainterPath, QPen, QPixmap, QPolygonF, QShortcut
from PyQt6.QtWidgets import (
    QApplication, QBoxLayout, QButtonGroup, QColorDialog, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFrame, QGraphicsDropShadowEffect, QGraphicsPathItem, QGraphicsView, QHeaderView, QHBoxLayout, QInputDialog, QLabel,
    QMenu, QMessageBox, QPlainTextEdit, QProxyStyle, QPushButton, QSizePolicy, QStyle, QStyleOptionButton, QTextEdit, QToolBar, QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QWidgetAction,
)

from app.icons import toolbar_icon
from app.output import OperationCancelled, check_cancel
from app.pdfio import PdfError
from app.progress import run_operation
from app.rendering import RenderSignals
from app.workspace import OutlineEntry, PageEdit, PageRef


_NO_EDITABLE_TEXT = mark_text('这里没有可直接修改的文字。扫描件可用「转换 → PDF 转 Word」编辑，或用「文本框」添加说明。')


@dataclass(frozen=True)
class _AnnotationSelection:
    index: int
    ref: PageRef
    active_index: int
    annot: dict
    local_rect: QRectF


def _map_text_box_rect(src_rect, src_size, dst_size):
    import pymupdf as p
    src_w, src_h = src_size
    dst_w, dst_h = dst_size
    w = min(src_rect.width, dst_w)
    h = min(src_rect.height, dst_h)
    if abs(dst_w - src_w) < 0.5:
        x0 = src_rect.x0
    elif abs((src_rect.x0 + src_rect.x1) / 2 - src_w / 2) <= src_w * 0.05:
        x0 = (dst_w - w) / 2
    elif (src_rect.x0 + src_rect.x1) / 2 <= src_w / 2:
        x0 = src_rect.x0
    else:
        x0 = dst_w - (src_w - src_rect.x1) - w
    if abs(dst_h - src_h) < 0.5:
        y0 = src_rect.y0
    elif (src_rect.y0 + src_rect.y1) / 2 <= src_h / 2:
        y0 = src_rect.y0
    else:
        y0 = dst_h - (src_h - src_rect.y1) - h
    x0 = max(0.0, min(x0, dst_w - w))
    y0 = max(0.0, min(y0, dst_h - h))
    return p.Rect(x0, y0, x0 + w, y0 + h)


def _near_segment(point, start, end, tolerance):
    dx, dy = end[0] - start[0], end[1] - start[1]
    px, py = point.x - start[0], point.y - start[1]
    length_squared = dx * dx + dy * dy
    along = max(0, min(1, (px * dx + py * dy) / length_squared)) if length_squared else 0
    return math.hypot(px - along * dx, py - along * dy) <= tolerance


def _on_arrowhead(point, item, tolerance):
    import pymupdf as p
    from app.arrows import geometry
    vertices = item['vertices']
    if not item.get('arrow_style') or len(vertices) != 2 or abs(p.Point(vertices[1]) - p.Point(vertices[0])) < .01:
        return False
    _, tips = geometry(*vertices, item['width'], item['arrow_style']['head'])
    for left, tip, right, filled in tips:
        if _near_segment(point, left, tip, tolerance) or _near_segment(point, tip, right, tolerance):
            return True
        if filled and QPolygonF([QPointF(*v) for v in (left, tip, right)]).containsPoint(QPointF(*point), Qt.FillRule.OddEvenFill):
            return True
    return False


class InlineNoteEditor(QFrame):
    def __init__(self, tools, index, ref, area, matrix, edit, *, read_only=False):
        super().__init__(tools.view.viewport())
        self.tools, self.workspace = tools, tools.host.ws
        self.index, self.ref = index, ref
        self.area, self.matrix, self.edit = area, matrix, edit
        self.saving = self.preedit = False
        self.setObjectName('inlineNote')
        set_theme_style(self, '''
            QFrame#inlineNote { background: #FFFFFF; border: 1px solid #D7E8E4; border-radius: 8px; }
            QFrame#inlineNote QTextEdit { min-height: 0; padding: 4px; }
            QFrame#inlineNote QPushButton { min-height: 24px; min-width: 0; padding: 0 9px; }
        ''')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(5)
        title = tr('便签备注')
        layout.addWidget(QLabel(title, self))
        self.editor = QTextEdit(self)
        self.editor.setPlainText(edit.text)
        self.editor.setAcceptRichText(False)
        self.editor.setTabChangesFocus(True)
        self.editor.setReadOnly(read_only)
        self.editor.installEventFilter(self)
        self.editor.setAccessibleName(title)
        self.editor.setPlaceholderText(tr('请输入便签内容…'))
        layout.addWidget(self.editor, 1)
        row = QHBoxLayout()
        row.setSpacing(5)
        row.addStretch()
        self.cancel_btn = QPushButton(tr('关闭') if read_only else tr('取消'), self)
        self.cancel_btn.clicked.connect(self.dismiss)
        row.addWidget(self.cancel_btn)
        self.hint = '' if read_only else tr('Enter 换行 · Ctrl+Enter 保存 · Esc 取消')
        self.help_label = QLabel(self.hint, self)
        self.help_label.setObjectName('hint')
        self.help_label.setWordWrap(True)
        layout.addWidget(self.help_label)
        self.help_label.setVisible(bool(self.hint))
        self.editor.setAccessibleDescription(self.hint)
        if not read_only:
            self.save_btn = QPushButton(tr('保存'), self)
            self.save_btn.setProperty('primary', True)
            self.save_btn.clicked.connect(self.apply)
            self.editor.textChanged.connect(self.sync_save)
            self.sync_save()
            row.addWidget(self.save_btn)
            for key in ('Ctrl+Return', 'Ctrl+Enter'):
                QShortcut(key, self, self.apply, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        layout.addLayout(row)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.InputMethod:
            self.preedit = bool(event.preeditString())
        elif event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            key = event.key()
            escape = key == Qt.Key.Key_Escape
            submit = (key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not self.editor.isReadOnly()
                      and event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            if escape or submit:
                event.accept()
                if event.type() == QEvent.Type.KeyPress and not self.preedit:
                    if escape:
                        self.dismiss()
                    else:
                        self.apply()
                return True
        return super().eventFilter(watched, event)

    def show_hint(self, message):
        self.help_label.setText(message)
        self.help_label.setVisible(bool(message))
        self.editor.setAccessibleDescription(message)
        self.position()

    def sync_save(self):
        self.save_btn.setEnabled(self.edit.kind != 'note' or bool(self.editor.toPlainText().strip()))

    def page_index(self):
        if self.tools.host.ws is not self.workspace:
            return None
        pages = self.workspace.pages
        if self.index < len(pages) and pages[self.index] is self.ref:
            return self.index
        before = self.ref
        for index, ref in enumerate(pages):
            if ref.page_id != before.page_id:
                continue
            if (ref.source_id, ref.source_page, ref.rotation) != (before.source_id, before.source_page, before.rotation):
                return None
            common = min(len(ref.edits), len(before.edits))
            moves = (*ref.edits[common:], *before.edits[common:])
            if ref.edits[:common] != before.edits[:common] or any(edit.kind != 'move' for edit in moves):
                return None
            # Moving an annotation leaves the page and other note anchors intact.
            if any(edit.annotation_id == self.edit.annotation_id for edit in moves):
                summary = self.tools.host.store.cached_annotations(ref)
                annot = next((item for item in (summary or {}).get('annotations', ())
                              if item['id'] == self.edit.annotation_id), None)
                if annot is None:
                    return None
                self.area = annot['rect']
            self.index, self.ref = index, ref
            return index
        return None

    def anchor(self, index):
        import pymupdf as p
        area = p.Rect(self.area) * p.Matrix(self.matrix)
        bounds = QRectF(area.x0, area.y0, area.width, area.height)
        return bounds.translated(self.tools.view.page_rects[index].topLeft())

    def position(self):
        view = self.tools.view
        if self.workspace is not self.tools.host.ws or not view.isVisible():
            self.hide()
            return
        index = self.page_index()
        if index is None:
            # Keep an invalidated draft copyable, but never apply it to a different page revision.
            anchor = QRect(8, 8, 1, 1)
        elif index >= len(view.page_rects):
            self.hide()
            return
        else:
            area = self.anchor(index)
            anchor = view.mapFromScene(area).boundingRect().united(QRect(view.mapFromScene(area.topLeft()), QSize(1, 1)))
            if not view.viewport().rect().intersects(anchor):
                self.hide()
                return
        bounds = view.viewport().rect().adjusted(6, 6, -6, -6)
        if bounds.width() < self.minimumSizeHint().width() or bounds.height() < self.minimumSizeHint().height():
            self.hide()
            return
        w, h = min(320, bounds.width()), min(max(172, self.minimumSizeHint().height()), bounds.height())
        x, y = anchor.right() + 8, anchor.top()
        if x + w > bounds.right() + 1:
            x = anchor.left() - w - 8
            if x < bounds.left():
                x, y = anchor.left(), anchor.bottom() + 8
                if y + h > bounds.bottom() + 1:
                    y = anchor.top() - h - 8
        self.setGeometry(max(bounds.left(), min(x, bounds.right() + 1 - w)),
                         max(bounds.top(), min(y, bounds.bottom() + 1 - h)), w, h)
        if self.isHidden():
            self.show()
        self.raise_()

    def apply(self):
        if self.saving or self.preedit or not self.save_btn.isEnabled():
            return
        index = self.page_index()
        if index is None:
            self.show_hint(tr('便签所在页已改变，草稿未保存。'))
            return
        text = self.editor.toPlainText()
        if self.edit.kind == 'note_text' and text == self.edit.text:
            self.dismiss()
            return
        self.saving = True
        try:
            if self.tools.commit(replace(self.edit, text=text), page_index=index, expected_ref=self.ref,
                                 on_error=self.tools._set_feedback):
                self.saving = False
                self.dismiss()
        finally:
            self.saving = False

    def has_changes(self):
        if self.editor.isReadOnly():
            return False
        text = self.editor.toPlainText()
        return bool(text.strip()) if self.edit.kind == 'note' else text != self.edit.text

    def dismiss(self, *, restore_focus=True):
        if self.saving:
            return
        self.tools._inline_note = None
        self.hide()
        self.deleteLater()
        if restore_focus:
            self.tools.view.setFocus()


@dataclass
class _OutlineNameEdit:
    editor: QPlainTextEdit
    item: QTreeWidgetItem
    index: int
    previous: QTreeWidgetItem | None
    new_entry: OutlineEntry | None
    previous_feedback: str
    preedit: bool = False


class OutlinePanel(QWidget):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self._key = None
        self.entries = ()
        self._items = []
        self._chapter_pages = []
        self._chapters = {}
        self._following_item = None
        self._collapsed = set()
        self._multiple = False
        self._name_edit = None
        self._name_blur_timer = QTimer(self)
        self._name_blur_timer.setSingleShot(True)
        self._name_blur_timer.timeout.connect(self._finish_name_on_blur)
        self.expand_all_action = QAction(tr('展开全部'), self)
        self.expand_all_action.triggered.connect(lambda: self.set_all_expanded(True))
        self.collapse_all_action = QAction(tr('折叠全部'), self)
        self.collapse_all_action.triggered.connect(lambda: self.set_all_expanded(False))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.add_button = host._icon_btn('bookmark-plus', tr('添加书签'), self.add, primary=True, sidebar=True)
        self.host.shortcut_manager.watch_hint('outline.add', self.add_button, tr('在当前阅读页添加书签。'))
        row.addWidget(self.add_button)

        self.add_child_button = host._icon_btn('subtask', tr('添加子书签'), self.add_child, sidebar=True)
        self.host.shortcut_manager.watch_hint('outline.add_child', self.add_child_button,
                                              self.add_child_button.accessibleName())
        row.addWidget(self.add_child_button)

        row.addStretch(1)
        self.manage_button = host._icon_btn(
            'more-horizontal', tr('管理…'),
            lambda: self.menu(self.manage_button.mapToGlobal(self.manage_button.rect().bottomLeft())),
            sidebar=True,
        )
        row.addWidget(self.manage_button)
        layout.addLayout(row)

        self.tree = QTreeWidget()
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.tree.setObjectName('outlineTree')
        self.tree.setFrameShape(QTreeWidget.Shape.NoFrame)
        self.tree.setHeaderLabels([tr('目录'), tr('页')])
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(1, 44)
        self.tree.setAccessibleName(tr('文档大纲书签'))
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.context_menu)
        self.tree.itemClicked.connect(self.jump)
        self.tree.itemSelectionChanged.connect(self.sync_actions)
        self.tree.itemCollapsed.connect(lambda item: self._collapsed.add(item.data(0, Qt.ItemDataRole.UserRole)))
        self.tree.itemExpanded.connect(lambda item: self._collapsed.discard(item.data(0, Qt.ItemDataRole.UserRole)))
        self.tree.viewport().installEventFilter(self)
        self.tree.installEventFilter(self)
        self.tree.verticalScrollBar().installEventFilter(self)
        self._follow_timer = QTimer(self)
        self._follow_timer.setSingleShot(True)
        self._follow_timer.setInterval(1600)
        self._follow_timer.timeout.connect(self.sync_position)
        layout.addWidget(self.tree, 1)

        self.feedback = QLabel(tr('在当前阅读页添加书签。'))
        self.feedback.setObjectName("hint")
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        self.refresh()

    def refresh(self, *, preserve_expansion=False):
        key = (id(self.host.ws.pages), id(self.host.ws.outline))
        if key == self._key:
            self.sync_position()
            self.sync_actions()
            return
        self.finish_name_edit(accept=False)
        entries = self.host.ws.outline
        if entries is None:
            try:
                entries = run_operation(self.host, "读取大纲", lambda progress: self.host.store.outline_entries(self.host.ws.pages))
            except PdfError as exc:
                self.feedback.setText(str(exc))
                entries = ()
        self._key = key
        if preserve_expansion:
            # Unchanged entries keep their identity even when an insertion shifts
            # their indexes. A rename replaces the entry in the same position.
            previous = {id(entry): i for i, entry in enumerate(self.entries)}
            expanded = {i for i, item in enumerate(self._items) if item.isExpanded()}
            collapsed = self._collapsed
            same_size = len(entries) == len(self.entries)
        self._collapsed = set()
        self.entries = entries
        targets = {ref.page_id: i + 1 for i, ref in enumerate(self.host.ws.pages)}
        self.tree.clear()
        self._items = []
        self._chapters = {}
        self._following_item = None
        parents = []
        for index, entry in enumerate(self.entries):
            while len(parents) >= entry.level:
                parents.pop()
            target = targets.get(entry.target_id)
            item = QTreeWidgetItem([entry.title, str(target) if target else "—"])
            item.setToolTip(0, entry.title)
            item.setData(0, Qt.ItemDataRole.UserRole, index)
            self._items.append(item)
            if target:
                self._chapters.setdefault(target - 1, []).append(index)
            if entry.target_id is not None and target is None:
                item.setToolTip(0, tr('目标页已删除；撤销删除可恢复跳转。'))
                item.setForeground(0, QColor(ui_color("warning")))
            if parents:
                parents[-1].addChild(item)
            else:
                self.tree.addTopLevelItem(item)
            parents.append(item)
        if preserve_expansion:
            for i, (entry, item) in enumerate(zip(self.entries, self._items)):
                old = previous.get(id(entry), i if same_size else None)
                if old in expanded:
                    item.setExpanded(True)
                elif old in collapsed:
                    self._collapsed.add(i)
        else:
            self.tree.expandToDepth(1)
        self._chapter_pages = sorted(self._chapters)
        self._show_hint()
        self.sync_position()
        self.sync_actions()

    def eventFilter(self, watched, event):
        edit = self._name_edit
        if edit is not None and watched is edit.editor:
            kind = event.type()
            if kind == QEvent.Type.InputMethod:
                edit.preedit = bool(event.preeditString())
            elif kind == QEvent.Type.FocusOut and event.reason() != Qt.FocusReason.PopupFocusReason:
                self._name_blur_timer.start(0)
            elif (kind in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress)
                    and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape)):
                event.accept()
                if kind == QEvent.Type.KeyPress and not edit.preedit:
                    if event.key() == Qt.Key.Key_Escape:
                        self.finish_name_edit(accept=False, focus_tree=True)
                    elif event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                        edit.editor.insertPlainText('\n')
                    else:
                        self.finish_name_edit(focus_tree=True)
                return True
        if event.type() in (QEvent.Type.Wheel, QEvent.Type.MouseButtonPress,
                            QEvent.Type.MouseButtonRelease, QEvent.Type.KeyPress):
            self._follow_timer.start()
        return super().eventFilter(watched, event)

    def sync_position(self, *, force=False):
        if (self._name_edit is not None or self._multiple or not self.isVisible()
                or self._key != (id(self.host.ws.pages), id(self.host.ws.outline))):
            return
        if not force and (self._follow_timer.isActive() or QApplication.mouseButtons()
                          or QApplication.activePopupWidget() or QApplication.activeModalWidget()):
            if not self._follow_timer.isActive():
                self._follow_timer.start()
            return
        current = self.host.ws.preview_index()
        slot = bisect_right(self._chapter_pages, current) - 1 if current is not None else -1
        target = None
        if slot >= 0:
            page = self._chapter_pages[slot]
            candidates = self._chapters[page]
            # 没有可靠的页内坐标时，稳定选中该页第一个条目。
            target = candidates[0]
            view = self.host.preview_view
            summary = self.host.store.cached_annotations(self.host.ws.pages[page])
            if summary and page < len(view.page_rects):
                import pymupdf as p
                matrix = p.Matrix(summary['source_pdf_matrix'])
                positions = []
                for index in candidates:
                    point = dict(self.entries[index].destination).get('to')
                    if (isinstance(point, (tuple, list)) and len(point) == 2
                            and all(isinstance(v, (int, float)) and math.isfinite(v) for v in point)):
                        positions.append(((p.Point(point) * matrix).y, index))
                if len(positions) == len(candidates):
                    visible = view.mapToScene(view.viewport().rect()).boundingRect()
                    y = (visible.top() + min(visible.height() / 4, 100)
                         - view.page_rects[page].top())
                    eligible = [(offset, index) for offset, index in positions
                                if page < current or offset <= y]
                    target = max(eligible)[1] if eligible else (
                        self._chapters[self._chapter_pages[slot - 1]][-1] if slot > 0 else None)
        item = self._items[target] if target is not None else None
        if item is not None and self._collapsed:
            ancestor = item.parent()
            while ancestor is not None:
                if ancestor.data(0, Qt.ItemDataRole.UserRole) in self._collapsed:
                    item = ancestor
                ancestor = ancestor.parent()
        if not force and item is self._following_item and item is self.tree.currentItem():
            return
        self._following_item = item
        self._select_item(item)
        if item is None:
            return
        ancestor = item.parent()
        while ancestor is not None:
            ancestor.setExpanded(True)
            ancestor = ancestor.parent()
        self.tree.scrollToItem(item)

    def set_all_expanded(self, expanded):
        self.finish_name_edit()
        current = self.tree.currentItem()
        following = current is self._following_item
        self._follow_timer.stop()
        if expanded:
            self._collapsed.clear()
            self.tree.expandAll()
        else:
            self._collapsed = {i for i, item in enumerate(self._items) if item.childCount()}
            self.tree.collapseAll()
        if self._multiple:
            return
        if following:
            self.sync_position(force=True)
        else:
            if not expanded and current is not None:
                while current.parent() is not None:
                    current = current.parent()
                self._select_item(current)
            self._follow_timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_position(force=True)

    def _select_item(self, item):
        # A Ctrl/Shift shortcut may still be held during a programmatic selection.
        flags = QItemSelectionModel.SelectionFlag
        self.tree.setCurrentItem(item, 0, flags.ClearAndSelect | flags.Rows)

    def selected(self):
        items = self.tree.selectedItems()
        return items[0].data(0, Qt.ItemDataRole.UserRole) if len(items) == 1 else None

    def select_all(self):
        self.finish_name_edit()
        # Qt's tree selectAll only covers visible rows. Select every sibling
        # range in one update, including descendants of collapsed chapters.
        selection = QItemSelection()
        for parent in (self.tree.invisibleRootItem(), *self._items):
            count = parent.childCount()
            if count:
                selection.select(self.tree.indexFromItem(parent.child(0), 0),
                                 self.tree.indexFromItem(parent.child(count - 1), 1))
        self.tree.selectionModel().select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        self.tree.setFocus()

    def jump(self, item, column):
        if self._multiple or QApplication.keyboardModifiers() & (
                Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            return
        index = item.data(0, Qt.ItemDataRole.UserRole)
        entry = self.entries[index] if index is not None else None
        self.finish_name_edit()
        if entry is None:
            return
        for index, page in enumerate(self.host.ws.pages):
            if page.page_id == entry.target_id:
                self.host.go_to_page(index + 1)
                return
        self.feedback.setText(tr('此书签目标已删除，可修改或撤销页面删除。'))

    def commit(self, entries, *, selected=None):
        if not self.host._allow_operation("outline"):
            return
        try:
            self._follow_timer.start()
            self.host.ws.set_outline(entries)
            self.refresh(preserve_expansion=True)
            self.host.refresh()
            if selected is not None and 0 <= selected < len(self._items):
                item = self._items[selected]
                self._select_item(item)
                self.tree.scrollToItem(item)
        except ValueError as exc:
            QMessageBox.information(self, tr('大纲未修改'), str(exc))

    def add(self, *, child=False):
        self.finish_name_edit()
        index = self.host.ws.preview_index()
        if self._multiple or index is None or not self.host._allow_operation("outline"):
            return
        selected = self.selected()
        if child and selected is None:
            self.feedback.setText(tr('请先选择上级书签。'))
            return
        at = self.subtree_end(selected) if selected is not None else len(self.entries)
        level = self.entries[selected].level + int(child) if selected is not None else 1
        target = self.host.ws.pages[index].page_id
        previous = self._items[selected] if selected is not None else None
        item = QTreeWidgetItem(['', str(index + 1)])
        if child:
            previous.addChild(item)
        elif previous is not None:
            parent = previous.parent() or self.tree.invisibleRootItem()
            parent.insertChild(parent.indexOfChild(previous) + 1, item)
        else:
            self.tree.addTopLevelItem(item)
        self._start_name_edit(item, at, new_entry=OutlineEntry(level, '', target), previous=previous)

    def add_child(self):
        self.add(child=True)

    def subtree_end(self, index):
        end = index + 1
        while end < len(self.entries) and self.entries[end].level > self.entries[index].level:
            end += 1
        return end

    def rename(self):
        self.finish_name_edit()
        index = self.selected()
        if index is None or not self.host._allow_operation('outline'):
            return
        self._start_name_edit(self._items[index], index)

    def _start_name_edit(self, item, index, *, new_entry=None, previous=None):
        editor = QPlainTextEdit(item.text(0), self.tree)
        editor.setObjectName('outlineNameEditor')
        editor.setTabChangesFocus(True)
        editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        label = tr('书签名称')
        hint = tr('Enter 确认 · Ctrl+Enter 换行 · Esc 取消')
        editor.setAccessibleName(label)
        editor.setAccessibleDescription(hint)
        editor.setPlaceholderText(label)
        editor.installEventFilter(self)
        self._name_edit = _OutlineNameEdit(editor, item, index, previous, new_entry, self.feedback.text())
        self.feedback.setText(hint)
        ancestor = item.parent()
        while ancestor is not None:
            ancestor.setExpanded(True)
            ancestor = ancestor.parent()
        self._select_item(item)

        def resize_editor(block_count):
            lines = min(block_count, 4)
            margins = 2 * (math.ceil(editor.document().documentMargin()) + editor.frameWidth())
            height = editor.fontMetrics().lineSpacing() * lines + margins
            editor.setFixedHeight(height)
            item.setSizeHint(0, QSize(0, height))
            self.tree.scrollToItem(item)

        editor.ensurePolished()
        resize_editor(editor.blockCount())
        editor.blockCountChanged.connect(resize_editor)
        self.tree.setItemWidget(item, 0, editor)
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        editor.selectAll()

    def _finish_name_on_blur(self):
        edit = self._name_edit
        if edit is None or edit.editor.hasFocus():
            return
        # Keep the rows in place until the mouse target has handled its click.
        if QApplication.mouseButtons():
            self._name_blur_timer.start(16)
        else:
            self.finish_name_edit()

    def has_name_edit_focus(self):
        return self._name_edit is not None and self._name_edit.editor.hasFocus()

    def finish_name_edit(self, *, accept=True, focus_tree=False):
        edit = self._name_edit
        if edit is None:
            return
        self._name_edit = None
        self._name_blur_timer.stop()
        if accept and edit.preedit and edit.editor.hasFocus():
            QApplication.inputMethod().commit()
        raw = edit.editor.toPlainText()
        title = raw.strip()
        selected = self.selected()
        self.tree.removeItemWidget(edit.item, 0)
        edit.item.setSizeHint(0, QSize())
        self.feedback.setText(edit.previous_feedback)
        if edit.new_entry is not None:
            if self.tree.currentItem() is edit.item:
                self._select_item(edit.previous)
            parent = edit.item.parent() or self.tree.invisibleRootItem()
            parent.removeChild(edit.item)
        if focus_tree:
            self.tree.setFocus()
        if not accept or not title or self._key != (id(self.host.ws.pages), id(self.host.ws.outline)):
            return
        entries = list(self.entries)
        if edit.new_entry is not None:
            entries.insert(edit.index, replace(edit.new_entry, title=title))
            if selected is not None and selected >= edit.index:
                selected += 1
        else:
            entry = entries[edit.index]
            if entry.title in (raw, title):
                return
            entries[edit.index] = replace(entry, title=title)
        self.commit(entries, selected=edit.index if selected is None else selected)

    def delete(self):
        self.finish_name_edit()
        indices = sorted(item.data(0, Qt.ItemDataRole.UserRole) for item in self.tree.selectedItems())
        if not indices:
            return
        entries = []
        end = 0
        for index in indices:
            if index >= end:  # A selected parent already includes its descendants.
                entries.extend(self.entries[end:index])
                end = self.subtree_end(index)
        entries.extend(self.entries[end:])
        self.commit(entries, selected=min(indices[0], len(entries) - 1) if entries else None)

    def sibling(self, index, delta):
        level = self.entries[index].level
        other = self.subtree_end(index) if delta > 0 else index - 1
        while 0 <= other < len(self.entries) and self.entries[other].level > level:
            other -= 1
        return other if 0 <= other < len(self.entries) and self.entries[other].level == level else None

    def move(self, delta):
        self.finish_name_edit()
        index = self.selected()
        if index is None:
            return
        other = self.sibling(index, delta)
        if other is None:
            return
        start, middle = sorted((index, other))
        end = self.subtree_end(middle)
        entries = (*self.entries[:start], *self.entries[middle:end],
                   *self.entries[start:middle], *self.entries[end:])
        self.commit(entries, selected=start if delta < 0 else start + end - middle)

    def shift(self, delta):
        self.finish_name_edit()
        index = self.selected()
        if index is None:
            return
        level = self.entries[index].level
        if level + delta < 1 or (delta > 0 and self.sibling(index, -1) is None):
            self.feedback.setText(tr('请选择可调整层级的书签。'))
            return
        end = self.subtree_end(index)
        shifted = tuple(replace(entry, level=entry.level + delta) for entry in self.entries[index:end])
        if delta > 0:
            entries = (*self.entries[:index], *shifted, *self.entries[end:])
            selected = index
        else:
            parent = index - 1
            while self.entries[parent].level >= level:
                parent -= 1
            parent_end = self.subtree_end(parent)
            entries = (*self.entries[:index], *self.entries[end:parent_end], *shifted, *self.entries[parent_end:])
            selected = parent_end - (end - index)
        self.commit(entries, selected=selected)

    def _show_hint(self):
        self.feedback.setText(tr('选中书签后可添加同级或子书签；在“管理”中调整顺序。') if self.entries else tr('暂无大纲，可为关键页面添加书签。'))

    def sync_actions(self):
        editable = (bool(self.host.ws.pages) and not self.host._saving
                    and not getattr(self.host, '_task_dialog', None)
                    and not self.host.store.operation_reason(self.host.ws.pages, "outline"))
        items = self.tree.selectedItems()
        index = items[0].data(0, Qt.ItemDataRole.UserRole) if len(items) == 1 else None
        selected = index is not None
        if self._name_edit is None:
            if len(items) > 1:
                self.feedback.setText(tr('已选 {count} 条书签', count=len(items)))
            elif self._multiple:
                self._show_hint()
        self._multiple = len(items) > 1
        has_children = any(entry.level > 1 for entry in self.entries)
        enabled = {'add': not self._multiple, 'add_child': selected, 'rename': selected, 'delete': selected or self._multiple,
                   'child': selected and self.sibling(index, -1) is not None,
                   'raise': selected and self.entries[index].level > 1,
                   'move_up': selected and self.sibling(index, -1) is not None,
                   'move_down': selected and self.sibling(index, 1) is not None}
        self.add_button.setEnabled(editable and not self._multiple)
        self.add_child_button.setEnabled(editable and selected)
        self.expand_all_action.setEnabled(has_children)
        self.collapse_all_action.setEnabled(has_children)
        for key, available in enabled.items():
            action = getattr(self.host, '_shortcut_actions', {}).get('outline.' + key)
            if action is not None:
                action.setEnabled(editable and available)

    def context_menu(self, position):
        item = self.tree.itemAt(position)
        if item is None or not item.isSelected():
            self._select_item(item)
        self._follow_timer.start()
        self.menu(self.tree.viewport().mapToGlobal(position))

    def menu(self, position):
        self.finish_name_edit()
        self.sync_actions()
        menu = QMenu(self)
        select_all = menu.addAction(tr('全选书签'), self.select_all)
        select_all.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        select_all.setShortcuts(self.host.shortcut_manager.sequences('edit.select_all'))
        select_all.setEnabled(bool(self.entries))
        menu.addAction(self.expand_all_action)
        menu.addAction(self.collapse_all_action)
        menu.addSeparator()
        for key, title in (('add', '添加同级书签' if self.selected() is not None else '在当前页添加书签'),
                           ('add_child', '添加子书签'), ('rename', '重命名'), ('delete', '删除（含子项）'),
                           ('move_up', '上移'), ('move_down', '下移'),
                           ('child', '设为子项'), ('raise', '提升层级')):
            action = self.host._shortcut_actions['outline.' + key]
            action.setText(title)
            menu.addAction(action)
        menu.exec(position)
        menu.deleteLater()


class MoveHandleButton(QToolButton):
    def __init__(self, hover_bar):
        super().__init__(hover_bar)
        self.hover_bar = hover_bar
        self._drag_start_pos = None
        self._dragging = False
        self._drag_cancelled = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setToolTip(tr('按住拖动以移动批注，或点击后点选新位置'))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.hover_bar._hide_timer.stop()
            self._drag_start_pos = event.globalPosition().toPoint()
            self._drag_scene_start = self.hover_bar.tools.view.mapToScene(
                self.hover_bar.tools.view.viewport().mapFromGlobal(self._drag_start_pos))
            self._dragging = False
            self._drag_cancelled = False
            self._bar_start_pos = self.hover_bar.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and self._drag_start_pos:
            delta = event.globalPosition().toPoint() - self._drag_start_pos
            tools = self.hover_bar.tools
            if not self._dragging and delta.manhattanLength() >= QApplication.startDragDistance():
                self._dragging = tools.start_move_annot(self.hover_bar.annot_id,
                    page_index=self.hover_bar.page_index, anchor=self._drag_scene_start)
                if not self._dragging:
                    self._drag_cancelled = True
                    self._drag_start_pos = None
                    self.setDown(False)
                    event.accept()
                    return
            if self._dragging:
                point = tools.view.mapToScene(tools.view.viewport().mapFromGlobal(event.globalPosition().toPoint()))
                offset = tools.update_move_preview(point)
                if offset is not None:
                    self.hover_bar.move(self._bar_start_pos + offset)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._drag_cancelled:
                self._drag_start_pos = None
                self._drag_cancelled = False
                self.setDown(False)
                event.accept()
                return
            if self._dragging:
                self._dragging = False
                self._drag_start_pos = None
                tools = self.hover_bar.tools
                scene_pt = tools.view.mapToScene(tools.view.viewport().mapFromGlobal(event.globalPosition().toPoint()))
                self.setDown(False)
                tools.finish_move_annot(scene_pt)
                event.accept()
                return
            self._drag_start_pos = None
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        tools = self.hover_bar.tools
        if event.key() == Qt.Key.Key_Escape and tools._move_committing:
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and (tools._move_state or self._drag_start_pos is not None):
            tools.cancel_move_annot()
            self._drag_cancelled = True
            self._drag_start_pos = None
            self.setDown(False)
            tools._set_feedback("已取消移动。")
            event.accept()
            return
        if self._dragging:
            event.accept()
            return
        super().keyPressEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
            tools = self.hover_bar.tools
            if self._drag_start_pos is not None or tools._move_state or tools._move_committing:
                event.accept()
                return True
        return super().event(event)


class AnnotationHoverBar(QFrame):
    def __init__(self, parent_viewport, tools):
        vp = parent_viewport if isinstance(parent_viewport, QWidget) else None
        super().__init__(vp)
        self.tools = tools
        self.annot = None
        self.annot_id = None
        self.page_index = self.page_ref = None

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

        self.setObjectName("annotHoverBar")
        set_theme_style(self, """
            QFrame#annotHoverBar {
                background: #FFFFFF;
                border: 1px solid #D7E8E4;
                border-radius: 8px;
            }
            QLabel#hoverTitle {
                font-size: 12px;
                font-weight: 600;
                color: #0F766E;
            }
            QLabel#hoverContent {
                font-size: 13px;
                color: #134E4A;
                background: transparent;
                border: none;
                padding: 2px 0;
            }
            QToolButton {
                min-width: 28px;
                min-height: 28px;
                padding: 0;
                border-radius: 5px;
                background: transparent;
                border: 1px solid transparent;
            }
            QToolButton:hover { background: #F0FDFA; }
            QToolButton#deleteBtn:hover {
                background: #FEF2F2;
            }
        """)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(12)
        shadow.setColor(QColor(0, 0, 0, 40))
        shadow.setOffset(0, 2)
        self.setGraphicsEffect(shadow)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        self.content_box = QWidget(self)
        set_theme_style(self.content_box, "background: transparent;")
        c_layout = QVBoxLayout(self.content_box)
        c_layout.setContentsMargins(0, 0, 0, 0)
        c_layout.setSpacing(4)

        self.title_label = QLabel(tr('便签备注'), self.content_box)
        self.title_label.setObjectName("hoverTitle")
        c_layout.addWidget(self.title_label)

        self.content_label = QLabel(self.content_box)
        self.content_label.setObjectName("hoverContent")
        self.content_label.setWordWrap(True)
        self.content_label.setTextFormat(Qt.TextFormat.PlainText)
        self.content_label.setFixedWidth(240)
        self.content_label.setMaximumHeight(180)
        c_layout.addWidget(self.content_label)

        layout.addWidget(self.content_box)

        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(4)

        self.edit_btn = QToolButton(self)
        self.edit_btn.setObjectName("editBtn")
        self.edit_btn.clicked.connect(self._on_edit)
        btn_layout.addWidget(self.edit_btn)

        self.move_btn = MoveHandleButton(self)
        self.move_btn.setObjectName("moveBtn")
        self.move_btn.clicked.connect(self._on_move_click)
        btn_layout.addWidget(self.move_btn)

        self.delete_btn = QToolButton(self)
        self.delete_btn.setObjectName("deleteBtn")
        self.delete_btn.clicked.connect(self._on_delete)
        manager = tools.host.shortcut_manager
        for key, button, label in (('note_text', self.edit_btn, '查看／修改批注备注'),
                ('move', self.move_btn, '移动当前批注'),
                ('delete', self.delete_btn, '删除批注')):
            manager.watch_hint('annotation.' + key, button, label)
        btn_layout.addWidget(self.delete_btn)
        btn_layout.addStretch()
        for button, icon, title in (
            (self.edit_btn, "pen", "编辑备注"), (self.move_btn, "move", "移动批注"),
            (self.delete_btn, "trash", "删除批注"),
        ):
            button.setFixedSize(28, 28)
            button.setIconSize(QSize(16, 16))
            button.setIcon(toolbar_icon(icon, "#B91C1C" if icon == "trash" else "#0F766E", 16))
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            button.setToolTip(title)
            button.setAccessibleName(title)

        layout.addLayout(btn_layout)
        self.hide()

    def enterEvent(self, event):
        if self._hide_timer.isActive():
            self._hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self.move_btn._drag_start_pos is None:
            self._hide_timer.start(250)
        super().leaveEvent(event)

    def show_for_annot(self, annot, page_index):
        import pymupdf as p
        if annot.get("watermark") or annot['kind'] != 0:
            self.hide()
            return
        self._hide_timer.stop()
        ref = self.tools.host.ws.pages[page_index]
        if self.isVisible() and self.annot_id == annot['id'] and self.page_ref is ref:
            return
        self.annot = annot
        self.annot_id = annot['id']
        self.page_index, self.page_ref = page_index, ref

        content = (annot.get("content") or "").strip()
        self.content_label.setText(content or tr('（暂无备注内容，点击编辑添加）'))
        self.move_btn.setToolTip(self.tools.host.shortcut_manager.hint('annotation.move',
            tr('拖动可实时预览位置；也可点击后选位置，Esc 取消')))

        self.adjustSize()
        self.layout().activate()

        matrix = p.Matrix(self.tools.snapshot["matrix"])
        local_rect = p.Rect(annot["rect"]) * matrix
        page_top = self.tools.view.page_rects[page_index].topLeft()
        scene_rect = QRectF(page_top.x() + local_rect.x0, page_top.y() + local_rect.y0,
                            max(local_rect.width, 16), max(local_rect.height, 16))
        v_tl = self.tools.view.mapFromScene(scene_rect.topLeft())
        v_br = self.tools.view.mapFromScene(scene_rect.bottomRight())
        annot_vp_rect = QRect(v_tl, v_br).normalized()

        w = self.sizeHint().width()
        h = self.sizeHint().height()
        bar_x = annot_vp_rect.center().x() - w // 2
        bar_y = annot_vp_rect.top() - h - 6
        if bar_y < 8:
            bar_y = annot_vp_rect.bottom() + 6

        vp_width = self.tools.view.viewport().width()
        vp_height = self.tools.view.viewport().height()
        bar_x = max(8, min(bar_x, vp_width - w - 8))
        bar_y = max(8, min(bar_y, vp_height - h - 8))

        self.move(bar_x, bar_y)
        self.show()
        self.raise_()

    def _on_edit(self):
        self.hide()
        self.tools.open_note_editor(self.annot_id, page_index=self.page_index, expected_ref=self.page_ref)

    def _on_move_click(self):
        self.hide()
        self.tools.start_move_annot(self.annot_id, page_index=self.page_index)

    def _on_delete(self):
        self.hide()
        self.tools.delete_annot(self.annot_id, page_index=self.page_index, expected_ref=self.page_ref)


class _ReviewToolbarStyle(QProxyStyle):
    def pixelMetric(self, metric, option=None, widget=None):
        if metric == QStyle.PixelMetric.PM_ToolBarExtensionExtent:
            return 32
        return super().pixelMetric(metric, option, widget)


class _ArrowGalleryButton(QPushButton):
    def initStyleOption(self, option):
        super().initStyleOption(option)
        option.features |= QStyleOptionButton.ButtonFeature.HasMenu

    def sizeHint(self):
        hint = super().sizeHint()
        # QPushButton normally reserves this space only for an attached QMenu.
        return hint + QSize(self.style().pixelMetric(QStyle.PixelMetric.PM_MenuButtonIndicator, None, self), 0)


class AnnotationTools(QWidget):
    TOOL_DEFS = (
        ("browse", "review-pointer", "浏览／移动"),
        ("select", "review-annotation-select", "选择页面批注"),
        ("highlight", "highlighter", "文字高亮"),
        ("underline", "underline", "下划线"),
        ("ink", "ink-pen", mark_text("自由画笔（按住 Shift 画直线）")),
        ("note", "note-comment", "便签备注"),
        ("freetext", "review-text-box", "页面文本框"),
        ("rect", "review-rectangle", mark_text("矩形框（按住 Shift 画正方形）")),
        ("ellipse", "review-ellipse", mark_text("椭圆（按住 Shift 画正圆）")),
        ("arrow", "arrow-up-right", "箭头"),
        ("replace", "text-edit", "单行文字修正"),
        ("mosaic", "mosaic", "马赛克（像素块／模糊／纯色遮盖）"),
    )

    def __init__(self, host):
        super().__init__()
        self.host = host
        self.view = host.preview_view
        self.snapshot = None
        self.snapshot_key = None
        self.snapshot_index = None
        self._inline_note = None
        self.stroke = []
        self.stroke_page = None
        self.overlay = None
        self._move_state = None
        self.selection = self.selection_border = None
        self._annotation_press = None
        self._drag_preparation = None
        self._replace_hover = None
        self._replace_hover_signals = RenderSignals(self)
        self._replace_hover_signals.done.connect(self._replace_hover_ready, Qt.ConnectionType.QueuedConnection)
        self._move_preview = None
        self._move_committing = False
        self.color = QColor("#EAB308")
        saved = host._window_settings.value('annotations/highlightColor', '#EAB308')
        self.highlight_color = QColor(saved) if isinstance(saved, str) else QColor()
        if not self.highlight_color.isValid():
            self.highlight_color = QColor('#EAB308')
        from app.mosaic import DEFAULTS
        self.mosaic_settings = dict(DEFAULTS)

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.bar = QFrame(self)
        self.bar.setObjectName("annotationBar")
        bar_layout = QHBoxLayout(self.bar)
        bar_layout.setContentsMargins(10, 4, 10, 4)
        bar_layout.setSpacing(6)

        # Underlying QComboBox kept for full API & test compatibility
        self.tool = QComboBox(self)
        self.tool.hide()
        for kind, icon_name, name in self.TOOL_DEFS:
            self.tool.addItem(tr(name), kind)
        self.tool.setAccessibleName(tr('审阅工具'))
        self.tool.currentIndexChanged.connect(self._on_tool_combo_changed)

        # Native toolbar keeps one row and provides its own overflow menu.
        self.tool_bar = QToolBar(self.bar)
        self.tool_bar.setObjectName('reviewTools')
        self._toolbar_style = _ReviewToolbarStyle(QApplication.style().objectName())
        self._toolbar_style.setParent(self.tool_bar)
        self.tool_bar.setStyle(self._toolbar_style)
        self.tool_bar.setAccessibleName(tr('审阅工具'))
        self.tool_bar.setMovable(False)
        self.tool_bar.setFloatable(False)
        self.tool_bar.setIconSize(QSize(16, 16))
        self.tool_bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.tool_bar.setMinimumWidth(0)
        self.tool_bar.setFixedHeight(36)
        self.tool_bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.tool_group = QActionGroup(self)
        self.tool_actions = []
        short_names = {"browse": "浏览", "select": "选批注", "highlight": "高亮", "underline": "下划线",
                       "ink": "画笔", "note": "便签", "freetext": "文本框", "rect": "矩形",
                       "ellipse": "椭圆", "arrow": "箭头", "replace": "改原文", "mosaic": "马赛克"}
        for idx, (kind, icon_name, name) in enumerate(self.TOOL_DEFS):
            action = QAction(toolbar_icon(icon_name, '#526B63', 16), short_names[kind], self)
            action.setToolTip(tr(name))
            self.host.shortcut_manager.watch_hint('review.' + kind, action, tr(name))
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, i=idx: self.tool.setCurrentIndex(i))
            self.tool_group.addAction(action)
            self.tool_actions.append(action)
        self.insert_image_action = QAction(toolbar_icon('image', '#526B63', 16), tr('图片'), self)
        self.host.shortcut_manager.watch_hint('review.image', self.insert_image_action,
                                              tr('插入图片（点击选择文件，下拉从剪贴板插入）'))
        self.insert_image_action.triggered.connect(lambda: self.host.image_tools.choose_image())
        image_sources = QMenu(self.tool_bar)
        image_sources.addAction(tr('从文件插入'), self.insert_image_action.trigger)
        image_sources.addAction(tr('从剪贴板插入'), lambda: self.host.image_tools.paste_image())
        self.insert_image_action.setMenu(image_sources)
        copy_capture = self.host.capture_copy_action
        self.capture_split_action = QAction(toolbar_icon('annotation-select', '#526B63', 16), self.host.capture_menu.title(), self)
        self.capture_split_action.setToolTip(copy_capture.toolTip())
        self.capture_split_action.setEnabled(copy_capture.isEnabled())
        copy_capture.changed.connect(lambda: self.capture_split_action.setEnabled(copy_capture.isEnabled()))
        self.capture_split_action.triggered.connect(copy_capture.trigger)
        capture_options = QMenu(self.tool_bar)
        capture_options.addActions([copy_capture, self.host.capture_action])
        self.capture_split_action.setMenu(capture_options)

        actions = {kind: action for (kind, _, _), action in zip(self.TOOL_DEFS, self.tool_actions)}
        actions['image'] = self.insert_image_action
        actions['capture'] = self.capture_split_action
        groups = (('browse', 'select', 'capture'), ('highlight', 'underline', 'arrow', 'note'),
                  ('replace', 'mosaic', 'image', 'freetext'), ('ink', 'rect', 'ellipse'))
        for group_index, group in enumerate(groups):
            if group_index:
                self.tool_bar.addSeparator()
            for kind in group:
                self.tool_bar.addAction(actions[kind])
        self.tool_buttons = [self.tool_bar.widgetForAction(action) for action in self.tool_actions]
        for button, (_, _, name) in zip(self.tool_buttons, self.TOOL_DEFS):
            button.setAccessibleName(tr(name))
        self.capture_button = self.tool_bar.widgetForAction(self.capture_split_action)
        self.capture_button.setAccessibleName(copy_capture.text())
        self.insert_image_button = self.tool_bar.widgetForAction(self.insert_image_action)
        self.insert_image_button.setAccessibleName(tr('插入图片'))
        # 马赛克按钮旁的样式下拉：框选前选定样式，松开鼠标即按此样式应用。
        from app.mosaic import STYLES
        mosaic_index = [kind for kind, _, _ in self.TOOL_DEFS].index('mosaic')
        self.mosaic_button = self.tool_buttons[mosaic_index]
        self.mosaic_style_menu = QMenu(self.mosaic_button)
        self.mosaic_style_menu.addSection(tr('样式'))
        self.mosaic_style_group = QActionGroup(self.mosaic_style_menu)
        self.mosaic_style_actions = {}
        for style, title in STYLES:
            action = self.mosaic_style_menu.addAction(tr(title))
            action.setCheckable(True)
            action.setData(style)
            self.mosaic_style_group.addAction(action)
            action.triggered.connect(lambda checked=False, s=style: self.choose_mosaic_style(s))
            self.mosaic_style_actions[style] = action
        # 同一下拉里补回原预览窗口的形状、强度和遮盖颜色；只改后续框选使用的设置，不弹确认窗。
        from app.mosaic import SHAPES
        self.mosaic_style_menu.addSection(tr('形状'))
        self.mosaic_shape_group = QActionGroup(self.mosaic_style_menu)
        self.mosaic_shape_actions = {}
        for shape, title in SHAPES:
            action = self.mosaic_style_menu.addAction(tr(title))
            action.setCheckable(True)
            action.setData(shape)
            self.mosaic_shape_group.addAction(action)
            action.triggered.connect(lambda checked=False, s=shape: self.choose_mosaic_shape(s))
            self.mosaic_shape_actions[shape] = action
        self.mosaic_style_menu.addSeparator()
        self.mosaic_strength_action = self.mosaic_style_menu.addAction(tr('马赛克强度'))
        self.mosaic_strength_action.triggered.connect(self.choose_mosaic_strength)
        self.mosaic_color_action = self.mosaic_style_menu.addAction(tr('遮盖颜色…'))
        self.mosaic_color_action.triggered.connect(self.choose_mosaic_color)
        # The default action provides the split-button menu and keeps it
        # available in the toolbar overflow at narrow widths.
        actions['mosaic'].setMenu(self.mosaic_style_menu)
        for button in (self.capture_button, self.mosaic_button, self.insert_image_button):
            button.setProperty('reviewSplit', True)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            QShortcut('Alt+Down', button, button.showMenu, context=Qt.ShortcutContext.WidgetShortcut)
        self._sync_mosaic_style_menu()
        self.tool_actions[0].setChecked(True)
        bar_layout.addWidget(self.tool_bar)

        sep1 = self.options_separator = QFrame()
        sep1.setFrameShape(QFrame.Shape.VLine)
        sep1.setFixedSize(1, 20)
        set_theme_style(sep1, 'background: #DCE5DF; border: none;')
        bar_layout.addWidget(sep1)

        # Color picker swatch button
        self.color_button = QToolButton(self.bar)
        self.color_button.setToolTip(tr('选择批注颜色'))
        self.color_button.setAccessibleName(tr('选择批注颜色'))
        self.color_button.setFixedSize(36, 32)
        self.color_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.color_button.setIconSize(QSize(16, 16))
        self.color_button.clicked.connect(self.choose_color)
        bar_layout.addWidget(self.color_button)

        self.width = QDoubleSpinBox(self.bar)
        self.width.setRange(0.1, 30.0)
        self.width.setValue(2.0)
        self.width.setDecimals(1)
        self.width.setSuffix(" pt")
        self.width.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        self.width.setAccessibleName(tr('批注线宽'))
        self.width.setToolTip(tr('批注线宽（pt）'))
        self.width.setFixedSize(62, 32)
        bar_layout.addWidget(self.width)
        self.arrow_style = dict(head='filled', line='solid')
        self.arrow_color = QColor('#DC2626')
        self.arrow_options = _ArrowGalleryButton(tr('箭头样式'))
        self.arrow_options.setObjectName('arrowGalleryTrigger')
        self.arrow_options.setAccessibleName(tr('箭头样式'))
        self.arrow_options.setIconSize(QSize(30, 16))
        self.arrow_options.setFixedHeight(32)
        self.arrow_options.clicked.connect(lambda: self.choose_arrow_style())
        bar_layout.addWidget(self.arrow_options)

        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.VLine)
        set_theme_style(sep2, "color: #E2EEEC; margin: 4px 2px;")
        sep2.hide()
        bar_layout.addWidget(sep2)

        # Annotation picker & actions (hidden to keep toolbar minimal; actions shown on hover)
        self.annotations = QComboBox(self.bar)
        self.annotations.addItem(tr('当前页批注'), None)
        self.annotations.setAccessibleName(tr('当前页面批注'))
        self.annotations.setMinimumWidth(140)
        self.annotations.setFixedHeight(30)
        self.annotations.currentIndexChanged.connect(self.sync_annotation_actions)
        self.annotations.hide()
        bar_layout.addWidget(self.annotations)

        self.annotation_actions = []
        for title, callback in (("应用样式", self.style), ("查看/改备注", self.note_text), ("删除", self.delete)):
            button = QPushButton(title, self.bar)
            button.setFixedHeight(30)
            button.clicked.connect(callback)
            button.setEnabled(False)
            button.setToolTip(tr('先在页面或下拉框中选中批注'))
            button.hide()
            self.annotation_actions.append(button)
            bar_layout.addWidget(button)

        self.feedback = QLabel(tr('拖选或点击操作；Ctrl+Z 撤销'), self.bar)
        self._feedback_source = '拖选或点击操作；Ctrl+Z 撤销'
        self.host.shortcut_manager.changed.connect(self._refresh_shortcut_hints)
        self._refresh_shortcut_hints()
        self.feedback.setObjectName("hint")
        self.feedback.hide()

        bar_layout.addStretch(1)
        close = QToolButton(self.bar)
        close.setFixedSize(32, 32)
        close.setIconSize(QSize(16, 16))
        close.setIcon(toolbar_icon("x", "#4D6B67", 16))
        close.setToolTip(tr('收起审阅工具'))
        close.setAccessibleName(tr('收起审阅工具'))
        close.clicked.connect(self.deactivate)
        bar_layout.addWidget(close)

        root_layout.addWidget(self.bar)
        self._update_color_button_style()
        self._update_options()
        self.view.viewport().installEventFilter(self)
        if isinstance(self.view, QWidget):
            self.view.setMouseTracking(True)
            self.view.viewport().setMouseTracking(True)
        self.hover_bar = AnnotationHoverBar(self.view.viewport(), self)
        self.text_delete_button = QToolButton(self.view.viewport())
        self.text_delete_button.setFixedSize(24, 24)
        self.text_delete_button.setIcon(toolbar_icon('trash', '#B91C1C', 16))
        self.text_delete_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.text_delete_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.text_delete_button.setAccessibleName(tr('删除文本框'))
        self.host.shortcut_manager.watch_hint('annotation.delete', self.text_delete_button, tr('删除文本框'))
        set_theme_style(self.text_delete_button, '''
            QToolButton { min-width: 0; min-height: 0; padding: 0; background: #FFFFFF;
                          border: 1px solid #CBD5E1; border-radius: 5px; }
            QToolButton:hover { background: #FEF2F2; border-color: #B91C1C; }
        ''')
        self.text_delete_button.clicked.connect(self._on_text_delete_clicked)
        self.text_delete_button.hide()
        self.selected_arrow_button = QToolButton(self.view.viewport())
        self.selected_arrow_button.setFixedSize(28, 26)
        self.selected_arrow_button.setIcon(toolbar_icon('pen', '#0F766E', 16))
        self.selected_arrow_button.setToolTip(tr('箭头样式'))
        self.selected_arrow_button.setAccessibleName(tr('箭头样式'))
        self.selected_arrow_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        set_theme_style(self.selected_arrow_button, '''
            QToolButton { min-width: 0; min-height: 0; padding: 0; background: #FFFFFF;
                          border: 1px solid #D7E8E4; border-radius: 5px; }
            QToolButton:hover, QToolButton:focus { background: #E4F2ED; border-color: #72A699; }
        ''')
        self.selected_arrow_button.clicked.connect(lambda: self.selected_operation('style'))
        self.selected_arrow_button.hide()
        if hasattr(self.view, "installEventFilter"):
            self.view.installEventFilter(self)
        if hasattr(self.view, "view_changed"):
            self.view.view_changed.connect(self.hover_bar.hide)
            self.view.view_changed.connect(self._position_inline_replace)
            self.view.view_changed.connect(self._position_inline_note)
            self.view.view_changed.connect(self._move_view_changed)
            self.view.view_changed.connect(self.position_selection)

    def showEvent(self, event):
        super().showEvent(event)
        for button in (*self.tool_buttons, self.capture_button, self.insert_image_button):
            button.ensurePolished()
            # 先完整显示标签，再由原生工具栏把放不下的操作收进菜单。
            button.setMinimumWidth(button.sizeHint().width() + 2)
        more = self.tool_bar.findChild(QToolButton, 'qt_toolbar_ext_button')
        if more is not None:
            more.setIcon(toolbar_icon('more-horizontal', '#526B63', 16))
            more.setIconSize(QSize(16, 16))
            more.setToolTip(tr('更多审阅工具'))
            more.setAccessibleName(tr('更多审阅工具'))

    def _set_feedback(self, text):
        self._feedback_source = text
        text = self._refresh_shortcut_hints()
        if hasattr(self.host, "statusBar"):
            self.host.statusBar().showMessage(text, 6000)

    def _refresh_shortcut_hints(self):
        text = self._feedback_source
        manager = self.host.shortcut_manager
        for original, identifier, label in (('Ctrl+Z 撤销', 'edit.undo', '撤销'),
                ('Ctrl+S 保存', 'file.save', '保存'), ('Ctrl+Enter 完成', 'textbox.apply', '完成文本框')):
            text = text.replace(original, manager.hint(identifier, tr(label)))
        self.feedback.setText(text)
        return text

    def _update_options(self):
        kind = self.tool.currentData()
        color_visible = kind in ("highlight", "underline", "ink", "note", "rect", "ellipse", "arrow")
        self.options_separator.setVisible(color_visible)
        self.color_button.setVisible(color_visible)
        self.color_button.setText(tr('颜色') if kind == 'arrow' else '')
        self.color_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon if kind == 'arrow'
                                           else Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.color_button.setFixedWidth(max(36, self.color_button.sizeHint().width() + 6) if kind == 'arrow' else 36)
        self.width.setVisible(kind in ("ink", "rect", "ellipse", "arrow"))
        self.arrow_options.setVisible(kind == 'arrow')
        if kind == 'arrow':
            self.update_arrow_icon()

    def update_arrow_icon(self):
        from app.arrowstyleui import arrow_icon
        self.arrow_options.setIcon(arrow_icon(**self.arrow_style, color=self.color,
            ratio=self.devicePixelRatioF(), size=self.arrow_options.iconSize()))

    def choose_arrow_style(self, annot=None, *, advanced=False):
        import pymupdf as p
        from app.arrowstyleui import ArrowStyleDialog
        color, style, width = self.color, self.arrow_style, self.width.value()
        if annot is not None:
            index, ref = self.snapshot_index, self.host.ws.pages[self.snapshot_index]
            matrix, workspace = self.snapshot['matrix'], self.host.ws
            if not self.host._allow_operation('annotate'):
                return
            if self.host.ws is not workspace or index >= len(workspace.pages) or workspace.pages[index] is not ref:
                return
            style, width = annot['arrow_style'], annot['width']
            components = annot['color']
            if len(components) == 1:
                color = QColor.fromRgbF(*components * 3)
            elif len(components) == 4:
                color = QColor.fromCmykF(*components)
            else:
                color = QColor.fromRgbF(*components)
        dialog = ArrowStyleDialog(self, style, color, width, quick=not advanced,
                                  separate=annot is not None and not advanced)
        if annot is None:
            dialog.anchor_to(self.arrow_options)
        elif not advanced:
            area = p.Rect(annot['rect']) * p.Matrix(matrix)
            top = self.view.page_rects[index].topLeft()
            rect = self.view.mapFromScene(QRectF(top.x() + area.x0, top.y() + area.y0,
                                                  area.width, area.height)).boundingRect()
            dialog.anchor_to(self.view.viewport(), rect.intersected(self.view.viewport().rect()))
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            picked = (QColorDialog.getColor(dialog.color, self, tr('选择批注颜色'))
                      if dialog.custom_requested else dialog.color)
            if not picked.isValid():
                return
            if annot is None:
                self.arrow_style = dialog.chosen
                self.color = self.arrow_color = picked
                self._update_color_button_style()
                return
            changes = {key: value for key, value in dialog.chosen.items() if value != style[key]}
            if picked.toRgb() != color.toRgb():
                changes['color'] = True
            if advanced and dialog.stroke_width != min(30, max(.1, width)):
                changes['width'] = True
            if not changes or self.host.ws is not workspace:
                return
            edit = PageEdit('style', annotation_id=annot['id'], color=picked.getRgbF()[:3],
                            width=dialog.stroke_width, details=(('partial', True), *changes.items()))
            if self.commit(edit, page_index=index, expected_ref=ref) and self.ensure_annotation_summary(index):
                updated = next((item for item in self.snapshot['annotations'] if item['id'] == annot['id']), None)
                self.select_annotation(updated, index)
        finally:
            dialog.deleteLater()
            if annot is not None:
                self.view.setFocus()

    def _on_tool_combo_changed(self, index):
        if 0 <= index < len(self.tool_buttons):
            self.tool_actions[index].setChecked(True)
        self.choose_tool()

    def _update_color_button_style(self):
        name = self.color.name()
        if self.tool.currentData() == 'arrow':
            from app.arrowstyleui import ink_icon
            self.color_button.setIcon(ink_icon(self.color, self.devicePixelRatioF(), size=16))
            self.color_button.setToolTip(tr('选择批注颜色') + ' · ' + name.upper())
            self.update_arrow_icon()
        else:
            self.color_button.setIcon(toolbar_icon("circle", name, 18, themed=False))
            self.color_button.setToolTip(tr('选择批注颜色'))

    def choose_color(self):
        color = QColorDialog.getColor(self.color, self, tr('选择批注颜色'))
        if color.isValid():
            self.color = color
            if self.tool.currentData() == 'arrow':
                self.arrow_color = color
            elif self.tool.currentData() == 'highlight':
                self._remember_highlight_color(color)
            self._update_color_button_style()

    def _ensure_filter(self):
        self.remove_view_filters()
        self.view.viewport().installEventFilter(self)
        if hasattr(self.view, "installEventFilter"):
            self.view.installEventFilter(self)
        promote = getattr(self.host, "_promote_reader_filters", None)
        if promote is not None:
            promote()

    def remove_view_filters(self):
        try:
            self.view.viewport().removeEventFilter(self)
            if hasattr(self.view, "removeEventFilter"):
                self.view.removeEventFilter(self)
        except RuntimeError:
            pass

    def _set_view_cursor(self, cursor):
        vp = self.view.viewport() if hasattr(self.view, "viewport") else None
        if vp and hasattr(vp, "setCursor"):
            vp.setCursor(cursor)

    def deactivate(self):
        if not self.finish_text_box():
            return False
        self.cancel_move_annot()
        self._set_view_cursor(Qt.CursorShape.ArrowCursor)
        if hasattr(self, "hover_bar"):
            self.hover_bar.hide()
        self._close_inline_replace()
        self.tool.setCurrentIndex(0)
        self.clear_overlay()
        self.view.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.hide()
        if hasattr(self.host, "review_button"):
            self.host.review_button.setChecked(False)
        return True

    def closeEvent(self, event):
        if not self.finish_text_box():
            event.ignore()
            return
        self.cancel_move_annot()
        self._close_inline_replace()
        self.remove_view_filters()
        super().closeEvent(event)

    def choose_tool(self):
        try:
            self._replace_hover = None
            self._ocr_warned_pages = set()
            if hasattr(self.host, 'image_tools'):
                self.host.image_tools.clear()
            if not self.finish_text_box():
                return
            self.cancel_move_annot()
            self._set_view_cursor(Qt.CursorShape.ArrowCursor)
            if hasattr(self, "hover_bar"):
                self.hover_bar.hide()
            self._close_inline_replace()
            kind = self.tool.currentData()
            self._update_options()
            self.clear_overlay()
            self.view.setDragMode(QGraphicsView.DragMode.NoDrag)
            if kind == "browse":
                self._set_feedback("悬浮查看便签；双击或点击浮层中的编辑按钮修改备注。")
                return
            if not self.host._allow_operation("content_edit" if kind in ("replace", "mosaic") else "annotate"):
                self.tool.setCurrentIndex(0)
                return
            self._ensure_filter()
            self.color = QColor("#EAB308" if kind in ("underline", "note") else "#DC2626")
            if kind == "highlight":
                self.color = QColor(self.highlight_color)
            elif kind == "arrow":
                self.color = QColor(self.arrow_color)
                self.width.setValue(1.5)
            self._update_color_button_style()
            if not self.ensure_snapshot(geometry_only=kind not in ("highlight", "underline", "replace")):
                return
            if kind == 'replace':
                from app.pdfedits import has_visible_replacement_text
                self._set_feedback(tr('点击或框选一行可见文字来修改。扫描图片上的文字可转 Word 编辑。')
                                   if has_visible_replacement_text(self.snapshot['raw']) else tr(_NO_EDITABLE_TEXT))
                return
            self._set_feedback(tr("在马赛克按钮旁的下拉中选定样式，在一页内框选区域，松开即应用；Esc 取消工具。") if kind == "mosaic" else
                               tr("点一下添加便签；Esc 取消工具。") if kind == "note" else
                               tr("拖动绘制椭圆；按住 Shift 画正圆；Esc 取消工具。") if kind == "ellipse" else
                               tr("拖动使用画笔；按住 Shift 画直线；Esc 取消工具。") if kind == "ink" else
                               tr("拖动绘制矩形；按住 Shift 画正方形；Esc 取消工具。") if kind == "rect" else
                               tr("在当前页拖选或绘制；Esc 取消工具。"))
            if kind == "mosaic":
                self._sync_mosaic_style_menu()
                self._set_view_cursor(Qt.CursorShape.CrossCursor)
        except Exception as exc:
            self._set_feedback(f"工具切换失败：{exc}")

    def _sync_mosaic_style_menu(self):
        style = self.mosaic_settings.get("style")
        for key, action in self.mosaic_style_actions.items():
            action.setChecked(key == style)
        shape = self.mosaic_settings.get("shape")
        for key, action in self.mosaic_shape_actions.items():
            action.setChecked(key == shape)
        strength = self.mosaic_settings["strength"]
        # Strength applies to the pixel/blur modes, color only to solid cover.
        solid = style == "solid"
        self.mosaic_strength_action.setEnabled(not solid)
        self.mosaic_strength_action.setText(f'{self._mosaic_strength_title()}…  {strength}')
        color = QColor.fromRgbF(*self.mosaic_settings.get("color", (0., 0., 0.)))
        swatch = QPixmap(16, 16)
        swatch.fill(color)
        self.mosaic_color_action.setIcon(QIcon(swatch))
        self.mosaic_color_action.setText(tr('遮盖颜色…') + '  ' + color.name().upper())
        self.mosaic_color_action.setEnabled(solid)

    def _mosaic_strength_title(self):
        style = self.mosaic_settings["style"]
        if style == "blur":
            return tr('模糊强度')
        return tr('马赛克强度') if style == "solid" else tr('像素块大小')

    def _activate_mosaic_tool(self):
        index = self.tool.findData("mosaic")
        if self.tool.currentIndex() != index:
            self.tool.setCurrentIndex(index)

    def choose_mosaic_style(self, style):
        """Pick the style used by later mosaic selections; never edits the document."""
        self.mosaic_settings["style"] = style
        self._sync_mosaic_style_menu()
        self._activate_mosaic_tool()

    def choose_mosaic_shape(self, shape):
        """Pick rectangle or ellipse for later mosaic selections; never edits the document."""
        self.mosaic_settings["shape"] = shape
        self._sync_mosaic_style_menu()
        self._activate_mosaic_tool()

    def choose_mosaic_strength(self):
        """Change the strength before drawing, not when each selection is applied."""
        if self.mosaic_settings["style"] == "solid":
            return
        value, accepted = QInputDialog.getInt(
            self.host, self._mosaic_strength_title(),
            tr('数值越大，遮挡越强；效果按页面尺寸计算，不受阅读缩放影响。'),
            self.mosaic_settings["strength"], 2, 40, 1)
        if accepted:
            self.mosaic_settings["strength"] = value
            self._sync_mosaic_style_menu()
            self._activate_mosaic_tool()

    def choose_mosaic_color(self):
        """Pick the solid cover color for later mosaic selections; never edits the document."""
        current = QColor.fromRgbF(*self.mosaic_settings.get("color", (0., 0., 0.)))
        color = QColorDialog.getColor(current, self.host, tr('选择马赛克遮盖颜色'))
        if color.isValid():
            self.mosaic_settings["color"] = (color.redF(), color.greenF(), color.blueF())
            self._sync_mosaic_style_menu()
            self._activate_mosaic_tool()

    def ensure_snapshot(self, index=None, *, geometry_only=False):
        started = perf_counter()
        if index is None:
            index = self.host.ws.preview_index()
        if index is None or not 0 <= index < len(self.host.ws.pages):
            return False
        ref = self.host.ws.pages[index]
        if self.snapshot_key == ref.render_key and self.snapshot is not None and (geometry_only or "raw" in self.snapshot):
            self.snapshot_index = index
            self.host.rendering.diagnostics.record("annotation_snapshot", duration_ms=round((perf_counter() - started) * 1000, 2),
                                                  geometry_only=geometry_only, cache_hit=True)
            return True
        if geometry_only:
            summary = self.host.store.cached_annotations(ref)
            if summary is not None:
                self.host.rendering.diagnostics.record("annotation_snapshot", duration_ms=round((perf_counter() - started) * 1000, 2),
                                                      geometry_only=True, cache_hit=True)
                return self._use_snapshot(ref, index, summary)
        snapshot = None if geometry_only else self.host.store.cached_text_snapshot(ref, include_tables=False)
        if snapshot is not None:
            self.host.rendering.diagnostics.record("annotation_snapshot", duration_ms=round((perf_counter() - started) * 1000, 2),
                                                  geometry_only=False, cache_hit=True)
            return self._use_snapshot(ref, index, snapshot)
        pages, kind = self.host.ws.pages, self.tool.currentData()
        active_index = self.host.ws.preview_index()
        generation = self.view.layout_generation
        try:
            snapshot = run_operation(self.host, "准备当前页批注",
                lambda progress: self.host.store.prepare_annotations(ref) if geometry_only
                    else self.host.store.text_snapshot(ref, include_tables=False),
                show_dialog=kind != 'note')
        except Exception as exc:
            self._set_feedback(str(exc))
            return False
        finally:
            self.host.rendering.diagnostics.record("annotation_snapshot",
                duration_ms=round((perf_counter() - started) * 1000, 2),
                geometry_only=geometry_only, cache_hit=False)
        if (self.host.ws.pages is not pages or self.host.ws.preview_index() != active_index
                or self.tool.currentData() != kind or self.view.layout_generation != generation
                or index >= len(pages) or pages[index] is not ref):
            self._set_feedback("页面或工具已改变，请重新选择。")
            return False
        return self._use_snapshot(ref, index, snapshot)

    def ensure_annotation_summary(self, index):
        """Hover only consumes metadata prepared by rendering, never PDF parsing."""
        if not 0 <= index < len(self.host.ws.pages):
            return False
        ref = self.host.ws.pages[index]
        if self.snapshot_key == ref.render_key and self.snapshot is not None:
            self.snapshot_index = index
            return True
        summary = self.host.store.cached_annotations(ref)
        if summary is None:
            self.hover_bar.hide()
            return False
        return self._use_snapshot(ref, index, summary)

    def _use_snapshot(self, ref, index, snapshot):
        self.snapshot, self.snapshot_key = snapshot, ref.render_key
        self.snapshot_index = index
        self.annotations.blockSignals(True)
        self.annotations.clear()
        annots = [item for item in snapshot.get("annotations", ())
                  if not item.get('image_settings') and not item.get("watermark")]
        if annots:
            self.annotations.addItem(tr('选择当前页批注…'), None)
            self.annotations.setEnabled(True)
        else:
            self.annotations.addItem(tr('当前页暂无批注'), None)
            self.annotations.setEnabled(False)
        for item in annots:
            names = {0: "便签", 2: "文本", 3: "线条／箭头", 4: "矩形", 5: "椭圆", 8: "高亮", 9: "下划线", 15: "画笔"}
            title = names.get(item["kind"], "批注")
            content = item.get("content") or ""
            if content:
                title += " · " + content[:20]
            self.annotations.addItem(title, item["id"])
        self.annotations.blockSignals(False)
        self.sync_annotation_actions()
        return True

    def sync_annotation_actions(self):
        selected_id = self.annotations.currentData()
        selected = selected_id is not None
        for button in getattr(self, "annotation_actions", ()):
            button.setEnabled(selected)
            button.setToolTip("" if selected else tr('先在页面中选中批注'))

    def find_annotation_at(self, point, *, only_kind=None):
        import pymupdf as p
        if not self.snapshot or not self.snapshot.get("annotations"):
            return None
        local = self.canonical(point)
        for item in reversed(self.snapshot["annotations"]):
            if only_kind is not None and item['kind'] != only_kind:
                continue
            if item.get('image_settings') or item.get("watermark"):
                continue
            rect = p.Rect(item["rect"])
            padding = max(6, 12 / max(self.view.transform().m11(), .001)) if item['kind'] == 0 else 6
            expanded = p.Rect(rect.x0 - padding, rect.y0 - padding,
                              rect.x1 + padding, rect.y1 + padding)
            if not expanded.contains(local):
                continue
            kind = item['kind']
            pad = max(3 / max(self.view.transform().m11(), .1), (item.get('width') or 1) / 2 + 2)
            vertices = item.get('vertices')
            if kind in (3, 15) and vertices:
                strokes = [vertices] if kind == 3 else vertices
                if not any(_near_segment(local, a, b, pad) for stroke in strokes
                           for a, b in zip(stroke, stroke[1:])):
                    if kind == 3 and _on_arrowhead(local, item, pad):
                        return item
                    continue
            elif kind in (8, 9) and vertices:
                if not any(p.Quad(vertices[i:i + 4]).rect.contains(local)
                           for i in range(0, len(vertices) - 3, 4)):
                    continue
            elif kind == 4 and not item.get('filled'):
                if (rect + (pad, pad, -pad, -pad)).contains(local):
                    continue
            elif kind == 5 and rect.width > 0 and rect.height > 0:
                cx, cy = (rect.tl + rect.br) / 2
                radius = math.hypot(2 * (local.x - cx) / rect.width, 2 * (local.y - cy) / rect.height)
                tolerance = 2 * pad / min(rect.width, rect.height)
                if radius > 1 + tolerance or not item.get('filled') and radius < 1 - tolerance:
                    continue
            elif kind == 2 and not rect.contains(local):
                continue
            return item
        return None

    def open_note_editor(self, identifier: str, *, page_index=None, expected_ref=None):
        index = self.snapshot_index if page_index is None else page_index
        pages = self.host.ws.pages
        if (index is None or not 0 <= index < len(pages)
                or expected_ref is not None and pages[index] is not expected_ref
                or not self.ensure_annotation_summary(index)):
            return
        annot = next((a for a in self.snapshot['annotations'] if a['id'] == identifier), None)
        if not annot:
            return
        ref = pages[index]
        if annot.get('watermark'):
            self._set_feedback(tr('水印请在「工具 → 水印」中选择后调整或删除。'))
            return
        if annot['kind'] == 2:
            self.edit_text_box(annot, index, ref)
            return
        edit = PageEdit('note_text', annotation_id=identifier, text=annot.get('content') or '')
        self._start_inline_note(index, ref, annot['rect'], self.snapshot['matrix'], edit,
                                read_only=bool(self.host.store.operation_reason(pages, 'annotate')))

    def _start_inline_note(self, index, ref, area, matrix, edit, *, read_only=False):
        if not self.finish_text_box():
            return
        self._close_inline_replace()
        self.hover_bar.hide()
        self.clear_selection()
        note = self._inline_note
        if (note is not None and note.workspace is not self.host.ws
                and not any(tab.ws is note.workspace for tab in self.host._tabs)):
            note.dismiss()
            note = None
        if note is None:
            note = self._inline_note = InlineNoteEditor(self, index, ref, area, matrix, edit, read_only=read_only)
        elif (note.workspace is not self.host.ws or note.ref.page_id != ref.page_id
              or note.edit.annotation_id != edit.annotation_id):
            message = tr('请先保存或取消正在编辑的便签。')
            if note.workspace is self.host.ws:
                note.show_hint(message)
            self._set_feedback(message)
            return
        note.show_hint(note.hint)
        if note.isVisible():
            note.editor.setFocus()

    def _position_inline_note(self):
        if self._inline_note is not None and not self._inline_note.saving:
            self._inline_note.position()

    def confirm_leave_note(self, workspace=None):
        note = self._inline_note
        if note is None or (workspace is not None and note.workspace is not workspace) or not note.has_changes():
            return True
        discard, cancel = QMessageBox.StandardButton.Discard, QMessageBox.StandardButton.Cancel
        return QMessageBox.question(self.host, tr('未保存的更改'), tr('便签还未保存。关闭将丢弃草稿。'),
                                    discard | cancel, cancel) == discard

    def discard_note_for(self, workspace):
        note = self._inline_note
        if note is not None and note.workspace is workspace:
            note.dismiss(restore_focus=False)

    def annotation_at_position(self, position, *, only_kind=None):
        """Use cached annotation metadata, including in hand mode."""
        point = self.view.mapToScene(position)
        index = self.view.page_at_point(point)
        if (0 <= index < len(self.view.page_rects) and self.view.page_rects[index].contains(point)
                and self.ensure_annotation_summary(index)):
            return self.find_annotation_at(point, only_kind=only_kind)
        return None

    def _replace_cursor_at(self, position, prepared=None):
        """Hit-test cached text while hovering, leaving source validation to the click."""
        from app.pdfedits import line_at_point

        previous, self._replace_hover = self._replace_hover, None
        arrow = Qt.CursorShape.ArrowCursor
        point = self.view.mapToScene(position)
        index = self.view.page_at_point(point)
        if not 0 <= index < min(len(self.host.ws.pages), len(self.view.page_rects)):
            return arrow
        bounds = self.view.page_rects[index]
        ref = self.host.ws.pages[index]
        store = self.host.store
        if not bounds.contains(point) or store.operation_reason([ref], 'content_edit'):
            return arrow
        snapshot = self.snapshot if self.snapshot_key == ref.render_key else None
        if prepared is not None and prepared[0] is ref:
            snapshot = prepared[1]
        if not snapshot or 'raw' not in snapshot:
            snapshot = store.cached_text_snapshot(ref, include_tables=False)
        if snapshot is not None:
            local = self.canonical(point, index, snapshot['matrix'])
            return Qt.CursorShape.IBeamCursor if line_at_point(snapshot['raw'], local, visible_only=True) else arrow

        # The reader's word boxes also include hidden OCR text. Use them to
        # request a text snapshot, and show the I-beam only after checking it.
        summary = store.cached_annotations(ref)
        local = point - bounds.topLeft()
        if summary is None or any(x0 <= local.x() <= x1 and y0 <= local.y() <= y1
                                  for x0, y0, x1, y1 in summary.get('text_boxes', ())):
            generation = self.host.rendering.generation
            if previous and previous['ref'] is ref and previous['generation'] == generation:
                self._replace_hover = previous
                previous['position'] = position
            else:
                pending = self._replace_hover = dict(ref=ref, index=index, position=position, generation=generation)
                pending['key'] = ('replace_hover', id(pending))
                self.host.rendering.request(ref, None, pending['key'], self._replace_hover_signals,
                    lambda: self._replace_hover is not pending, 25, kind='text')
        return arrow

    def _replace_hover_ready(self, key, result):
        pending = self._replace_hover
        if pending is None or key != pending['key']:
            return
        self._replace_hover = None
        if (result.cancelled or result.error or not result.value
                or result.generation != self.host.rendering.generation
                or not self.isVisible() or not self.view.isVisible() or self.tool.currentData() != 'replace'):
            return
        position = pending['position']
        index = self.view.page_at_point(self.view.mapToScene(position))
        if index == pending['index'] and index < len(self.host.ws.pages) and self.host.ws.pages[index] is pending['ref']:
            self._set_view_cursor(self._replace_cursor_at(position, (pending['ref'], result.value)))

    def can_drag_annotation(self, annot):
        return (annot and annot['kind'] in (0, 2, 3, 4)
                and not self.host.store.operation_reason([self.host.ws.pages[self.snapshot_index]], 'annotate'))

    def clear_selection(self):
        self.selection = None
        self.text_delete_button.hide()
        self.selected_arrow_button.hide()
        if self.selection_border is not None:
            self.view._scene.removeItem(self.selection_border)
            self.selection_border = None
            self.annotations.setCurrentIndex(0)

    def select_annotation(self, annot, index):
        import pymupdf as p
        self.clear_selection()
        if annot is None:
            return
        area = p.Rect(annot['rect']) * p.Matrix(self.snapshot['matrix'])
        self.selection = _AnnotationSelection(index, self.host.ws.pages[index], self.host.ws.preview_index(),
            annot, QRectF(area.x0, area.y0, area.width, area.height))
        pen = QPen(QColor(ui_color('#0F766E')), 1, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        self.selection_border = self.view._scene.addRect(QRectF(), pen)
        self.selection_border.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.selection_border.setZValue(4)
        self.position_selection()
        self.annotations.setCurrentIndex(self.annotations.findData(annot['id']))

    def position_selection(self):
        selection = self.selection
        if selection is None:
            return
        index = selection.index
        if (index >= len(self.host.ws.pages) or self.host.ws.pages[index] is not selection.ref
                or self.host.ws.preview_index() != selection.active_index or index >= len(self.view.page_rects)):
            self.clear_selection()
            return
        scene_rect = selection.local_rect.translated(self.view.page_rects[index].topLeft())
        self.selection_border.setRect(scene_rect)
        button = (self.text_delete_button if selection.annot['kind'] == 2 else
                  self.selected_arrow_button if selection.annot.get('arrow_style') else None)
        if button is None:
            return
        viewport = self.view.viewport().rect()
        rect = self.view.mapFromScene(scene_rect).boundingRect()
        if (self._move_state or not viewport.intersects(rect)
                or self.host.store.operation_reason([selection.ref], 'annotate')):
            button.hide()
            return
        # Keep even a one-character box clear for double-clicking and dragging.
        x = min(rect.right() + 1, viewport.width() - button.width())
        y = rect.top() - button.height()
        if y < 0 and x <= rect.right():
            y = rect.bottom() + 1
        button.move(max(0, x), max(0, min(y, viewport.height() - button.height())))
        button.show()
        button.raise_()

    def _on_text_delete_clicked(self):
        selected = self.selection
        group_id = (selected.annot.get('text_settings') or {}).get('group') if selected else None
        if group_id and len(self.host.ws.pages) > 1:
            menu = QMenu(self.text_delete_button)
            single = menu.addAction(tr('仅删除当前页'))
            all_pages = menu.addAction(tr('删除全部页同组文本框'))
            chosen = menu.exec(self.text_delete_button.mapToGlobal(self.text_delete_button.rect().bottomLeft()))
            menu.deleteLater()
            if chosen is single:
                self.selected_operation('delete')
            elif chosen is all_pages:
                self.selected_operation('delete_group')
        else:
            self.selected_operation('delete')

    def selected_operation(self, name):
        self.position_selection()
        selected = self.selection
        if selected is None or not self.ensure_annotation_summary(selected.index):
            return
        identifier = selected.annot['id']
        if name == 'delete':
            self.commit(PageEdit('delete', annotation_id=identifier), page_index=selected.index, expected_ref=selected.ref)
        elif name == 'delete_group':
            self.delete_text_box_group((selected.annot.get('text_settings') or {}).get('group'), selected.index)
        elif name == 'style':
            self.apply_style_to(identifier)
        elif name == 'arrow_advanced':
            self.choose_arrow_style(selected.annot, advanced=True)
        elif name == 'move':
            self.start_move_annot(identifier, page_index=selected.index)
        else:
            self.open_note_editor(identifier)

    def delete_text_box_group(self, group_id, current_index):
        if not group_id:
            return
        if getattr(self.host, "_task_dialog", None) is not None:
            self._set_feedback(tr('正在处理本次操作，请稍候。'))
            return
        if not self.host._allow_operation("annotate"):
            return
        from app.pdfmarks import group_text_box_ids
        before = self.host.ws.pages
        preview_width = self.host._preview_render_width()
        title = tr('删除全部页同组文本框')
        def work(progress, cancelled):
            changes = {}
            current_image = None
            for index, ref in enumerate(before):
                check_cancel(cancelled)
                with self.host.store._render_page(ref, cancel=cancelled) as page:
                    matched_ids = list(group_text_box_ids(page, group_id))
                if matched_ids:
                    candidate = ref
                    for aid in matched_ids:
                        candidate = candidate.edited(PageEdit("delete", annotation_id=aid))
                    if index == current_index:
                        current_image = self.host.store.render_qimage(candidate, preview_width, reader=True)
                    else:
                        with self.host.store._render_page(candidate, cancel=cancelled):
                            pass
                    changes[index] = candidate
                progress(index + 1, len(before), title)
            check_cancel(cancelled)
            return changes, current_image
        try:
            changes, current_image = run_operation(self.host, title, work, cancellable=True)
            if self.host.ws.pages is not before:
                raise ValueError(tr('工作区已改变，请重新应用修改。'))
            if not changes:
                self._set_feedback(tr('未找到需要删除的同组文本框。'))
                return
            self.clear_selection()
            if current_image is not None and current_index in changes:
                self.host._cache_page_image(changes[current_index].render_key, current_image)
            self.host.ws.edit_pages(changes, title)
            self.snapshot_key = None
            self.host.refresh()
            self.ensure_snapshot(geometry_only=True)
            self._text_box_feedback(tr('已从 {count} 页删除同组文本框。', count=len(changes)))
        except OperationCancelled:
            self._set_feedback(tr('已取消任务。'))
        except (ValueError, PdfError, RuntimeError) as exc:
            QMessageBox.information(self, tr('本次操作未应用'), str(exc))

    def _new_note_at(self, index, ref, matrix, point):
        if not self.host._allow_operation('annotate'):
            return
        if not self.view.viewport().rect().contains(self.view.mapFromScene(point)):
            # The selected line can be clipped, or wider than the zoomed viewport.
            self.view.ensureVisible(QRectF(point.x(), point.y(), 1, 1), 24, 24)
        location = tuple(self.canonical(point, index, matrix))
        edit = PageEdit('note', (location,), color=QColor('#EAB308').getRgbF()[:3],
                        annotation_id='zhixu-' + uuid.uuid4().hex)
        self._start_inline_note(index, ref, (*location, *location), matrix, edit)

    def _remember_highlight_color(self, color):
        self.highlight_color = QColor(color)
        self.host._window_settings.setValue('annotations/highlightColor', color.name())

    def add_highlight_colors(self, menu, ref, position, editable):
        from app.arrowstyleui import ink_icon

        row = QWidget(menu)
        row.setObjectName('highlightRow')
        row.setAccessibleName(tr('高亮颜色'))
        outer = QHBoxLayout(row)
        panel = QFrame(row)
        panel.setObjectName('highlightColors')
        outer.addWidget(panel)
        group = QButtonGroup(row)
        group.setExclusive(False)
        # 颜色是上一行高亮命令的快捷选项。色块左边缘与菜单文字对齐。
        button_size = max(28, menu.fontMetrics().height() + 8)
        swatch_size = 18
        padding = 4
        inset = menu.content_margin + menu.check_column - (button_size - swatch_size) // 2
        outer.setContentsMargins(inset - padding - 1, 0, menu.content_margin, 8)
        row.setFixedHeight(button_size + 16)
        layout = QHBoxLayout(panel)
        layout.setContentsMargins(padding, 3, padding, 3)
        layout.setSpacing(2)
        set_theme_style(row, """
            QWidget#highlightRow { background: transparent; }
            QFrame#highlightColors { background: #EEF4F2; border: 1px solid #CBDCD4; border-radius: 6px; }
            QFrame#colorDivider { background: #C5D5D2; border: none; }
            QToolButton { padding: 0 3px; min-width: 0; min-height: 0; font-size: 12px;
                color: #4D6B67; background: transparent; border: 1px solid transparent; border-radius: 4px; }
            QToolButton:hover { color: #0F766E; background: #DCEDE2; }
            QToolButton:pressed { background: #CCFBF1; }
            QToolButton:focus { border: 2px solid #0F766E; }
        """)

        def apply_color(value):
            menu.close()
            color = (QColor(value) if value else
                     QColorDialog.getColor(self.highlight_color, self.host, tr('高亮颜色')))
            if color.isValid():
                self.mark_selection('highlight', ref, position, color=color)

        for value, label in (('#eab308', tr('金黄')), ('#ffff00', tr('亮黄')),
                             ('#60e685', tr('绿色')), ('#ff6969', tr('红色')), (None, tr('自定义颜色'))):
            button = QToolButton(panel)
            group.addButton(button)
            button.setFixedHeight(button_size)
            button.setAccessibleName(label)
            button.setToolTip(label)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            if value:
                color = QColor(value)
                button.setFixedWidth(button_size)
                button.setIconSize(QSize(swatch_size, swatch_size))
                current = color == self.highlight_color
                if current:
                    button.setAccessibleDescription(tr('高亮所选文字'))
                button.setIcon(ink_icon(color, self.devicePixelRatioF(), checked=current))
            else:
                divider = QFrame(panel)
                divider.setObjectName('colorDivider')
                divider.setFixedSize(1, swatch_size)
                layout.addSpacing(4)
                layout.addWidget(divider)
                layout.addSpacing(4)
                button.setText(label)
                button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.clicked.connect(lambda checked=False, v=value: apply_color(v))
            layout.addWidget(button, 0 if value else 1)
        row.setFocusProxy(group.buttons()[0])
        row.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        action = QWidgetAction(menu)
        action.setText(tr('高亮颜色'))
        action.setDefaultWidget(row)
        action.setEnabled(editable)
        menu.addAction(action)

    def mark_selection(self, kind, ref, position, *, color=None):
        import pymupdf as p
        selection = self.host.text_selection
        selection.sync()
        index = selection.page_index
        if (index is None or self.host.ws.pages[index] is not ref or not selection.active()
                or selection.selecting_translation or not selection.quads or not selection.text):
            return
        if kind == 'note':
            # Anchor next to the selected line nearest the click, in the displayed orientation.
            matrix = selection.snapshot['matrix']
            page = self.view.page_rects[index]
            cursor = self.view.mapToScene(position) - page.topLeft()
            transform = p.Matrix(matrix)
            bands = (p.Quad(q).rect * transform for q in selection.quads)
            line = min(bands, key=lambda r: abs(r.y0 + r.y1 - 2 * cursor.y()) +
                       max(0, r.x0 - cursor.x(), cursor.x() - r.x1))
            x = line.x1 + 4 if line.x1 + 24 <= page.width() else max(0, line.x0 - 24)
            y = max(0, min(line.y0, page.height() - 20))
            self._new_note_at(index, ref, matrix, page.topLeft() + QPointF(x, y))
        elif kind in ('highlight', 'underline'):
            ink = (color or self.highlight_color) if kind == 'highlight' else QColor('#EAB308')
            edit = PageEdit(kind, selection.quads, color=ink.getRgbF()[:3],
                            annotation_id='zhixu-' + uuid.uuid4().hex)
            if self.commit(edit, page_index=index, expected_ref=ref) and color is not None:
                self._remember_highlight_color(color)

    def _page_menu(self, event):
        point = self.view.mapToScene(event.pos())
        index = self.view.page_at_point(point)
        pages = self.host.ws.pages
        if not (0 <= index < len(pages) and index < len(self.view.page_rects)
                and self.view.is_page_shown(index) and self.view.page_rects[index].contains(point)):
            return False
        self.hover_bar.hide()
        group = self.view.pages_in_spread(index)
        ref = pages[index]
        local = point - self.view.page_rects[index].topLeft()
        menu = CommandMenu(self.view)
        read = None
        if self.host._active_aloud() is not None:
            read = menu.addAction(tr('从这里朗读'))
            read.setEnabled(not self.host.store.operation_reason(pages, 'copy'))
            menu.addSeparator()
        previous = menu.addAction(tr('上一组页面') if self.view.spread else tr('上一页'))
        following = menu.addAction(tr('下一组页面') if self.view.spread else tr('下一页'))
        previous.setEnabled(group.start > 0)
        following.setEnabled(group.stop < len(pages))
        menu.addSeparator()
        menu.addAction(self.host.reading_zoom_actions['width'])
        menu.addAction(self.host.reading_zoom_actions['page'])
        actual = menu.addAction(tr('实际大小（100%）'))
        menu.addSeparator()
        menu.addAction(self.host.find_action)
        note = menu.addAction(tr('添加便签'))
        note.setEnabled(not self.host.store.operation_reason(pages, 'annotate'))
        try:
            chosen = menu.exec(event.globalPos())
        finally:
            menu.deleteLater()
        if self.host.ws.pages is not pages or index >= len(pages) or pages[index] is not ref:
            return True
        if read is not None and chosen is read:
            reader = self.host._active_aloud()
            if reader is not None:
                reader.read_from(index, local)
        elif chosen is previous:
            self.host.go_to_page(self.view.pages_in_spread(group.start - 1).start + 1)
        elif chosen is following:
            self.host.go_to_page(group.stop + 1)
        elif chosen is actual:
            self.host._set_zoom(1.0)
        elif chosen is note and self.ensure_snapshot(index, geometry_only=True):
            self._new_note_at(index, pages[index], self.snapshot['matrix'], point)
        return True

    def annotation_menu(self, event):
        browse = not self.isVisible() or self.tool.currentData() == 'browse'
        text = self.host.text_selection
        if browse and text.handles_menu(event):
            return False
        if event.reason() != QContextMenuEvent.Reason.Keyboard:
            hit = self.annotation_at_position(event.pos())
            if browse and text.text:
                text.clear()
            self.select_annotation(hit, self.snapshot_index)
            if hit is None and browse:
                return self._page_menu(event)
        selected = self.selection
        if selected is None:
            return False
        self.hover_bar.hide()
        self.view.setFocus(Qt.FocusReason.MouseFocusReason)
        info = selected.annot
        editable = not self.host.store.operation_reason([selected.ref], 'annotate')
        menu = CommandMenu(self.view)
        actions = {}
        def add(name, title, enabled=True):
            action = menu.addAction(title)
            action.setEnabled(enabled)
            actions[action] = name
        if info['kind'] == 2:
            add('note_text', tr('编辑文本框'), editable)
        else:
            add('note_text', tr('查看／修改批注备注'))
            if info.get('arrow_style'):
                add('style', tr('箭头样式'), editable)
                add('arrow_advanced', tr('箭头高级设置…'), editable)
            elif info['kind'] != 0:
                add('style', tr('应用当前选择的颜色与线宽'), editable)
        if info['kind'] in (3, 4):
            add('move', tr('移动批注'), editable)
        menu.addSeparator()
        add('delete', self.host.shortcut_manager.hint('annotation.delete', tr('删除')), editable)
        if info['kind'] == 2 and (info.get('text_settings') or {}).get('group') and len(self.host.ws.pages) > 1:
            add('delete_group', tr('删除全部页同组文本框'), editable)
        where = event.globalPos()
        if event.reason() == QContextMenuEvent.Reason.Keyboard:
            where = self.view.viewport().mapToGlobal(self.view.mapFromScene(self.selection_border.rect().center()))
        chosen = menu.exec(where)
        if chosen in actions and self.selection is selected:
            self.selected_operation(actions[chosen])
        menu.deleteLater()
        return True

    def _stroke_is_current(self, state):
        index, ref, _, generation = state
        pages = self.host.ws.pages
        return (0 <= index < len(pages) and pages[index] is ref
                and self.view.layout_generation == generation)

    def sync_page(self):
        self.position_selection()
        self._position_inline_note()
        stroke = self.stroke_page
        if stroke and self.stroke and not self._stroke_is_current(stroke):
            self.clear_overlay()
            self._set_feedback("所选页面已改变，已取消本次绘制。")
        box = getattr(self, "_inline_text_box", None)
        if box and not box.committing and (box.index >= len(self.host.ws.pages)
                                          or self.host.ws.pages[box.index] is not box.ref):
            box.close()
            self._set_feedback("页面已改变，未完成的文本框输入已退出。")
        move = self._move_state
        if move and (move["index"] >= len(self.host.ws.pages)
                     or self.host.ws.pages[move["index"]] is not move["ref"]
                     or self.host.ws.preview_index() != move["active_index"]):
            self.cancel_move_annot()
            if not self._move_committing:
                self._set_feedback("页面已改变，移动已取消。")
        state = getattr(self, "_inline_replace", None)
        if state and self.host._scroll_navigation:
            # 滚动只更新阅读位置；主动跳页仍按原有行为退出输入。
            state["active_index"] = self.host.ws.preview_index()
        if state and (state["active_index"] != self.host.ws.preview_index()
                      or state["index"] >= len(self.host.ws.pages)
                      or self.host.ws.pages[state["index"]] is not state["ref"]):
            self._close_inline_replace()
        if self.snapshot_index is not None and (self.snapshot_index >= len(self.host.ws.pages)
                or self.host.ws.pages[self.snapshot_index].render_key != self.snapshot_key):
            self.hover_bar.hide()
            self.snapshot_key = None
        if not self.host.ws.pages:
            self.deactivate()

    def edit_text_box(self, annot, index, ref):
        self.start_text_box(annot["rect"], index, ref, annot.get("content", ""),
                             annot.get("text_settings"), annot["id"])

    def start_text_box(self, area, index, ref, text="", settings=None, identifier=None):
        from app.textboxui import InlineTextBox, load_textbox_style
        if not self.host._allow_operation("annotate"):
            return
        if not self.finish_text_box():
            return
        self._close_inline_replace()
        self.hover_bar.hide()
        self.clear_selection()
        self.view.setDragMode(QGraphicsView.DragMode.NoDrag)
        if settings is None and identifier is None:
            settings = load_textbox_style(getattr(self.host, '_window_settings', None))
        backdrop = None
        if identifier:
            import pymupdf as p
            if getattr(self.host, '_task_dialog', None) is not None:
                return
            pages, active = self.host.ws.pages, self.host.ws.preview_index()
            generation, kind = self.view.layout_generation, self.tool.currentData()
            visible = p.Rect(area) * p.Matrix(self.snapshot['matrix'])
            region = tuple(visible + (-2, -2, 2, 2))
            scale = max(2.0, self.view.transform().m11() * self.view.devicePixelRatioF())
            # Start the nested event loop before creating widgets or installing event filters.
            try:
                backdrop = run_operation(self.host, tr('正在准备预览…'),
                    lambda progress: self.host.store.annotation_backdrop(ref, identifier, region, scale))
            except (PdfError, ValueError, RuntimeError) as exc:
                self._set_feedback(str(exc))
                return
            if (self.host.ws.pages is not pages or self.host.ws.preview_index() != active
                    or self.view.layout_generation != generation or self.tool.currentData() != kind
                    or index >= len(pages) or pages[index] is not ref or self.snapshot_key != ref.render_key
                    or getattr(self, '_inline_text_box', None) or self.host._closing):
                return
        self._inline_text_box = InlineTextBox(self, area, index, ref, text, settings, identifier, backdrop=backdrop)
        self._set_feedback(tr('输入文字，拖动边框移动，拖动控制点调整大小。{apply}，Esc 取消。',
                              apply='Ctrl+Enter 完成'))

    def _remember_text_box_style(self, box, style):
        if box.identifier is None or any(
            style.get(key) != box.original_settings.get(key) for key in ('font', 'fontsize', 'color')
        ):
            from app.textboxui import save_textbox_style
            save_textbox_style(getattr(self.host, '_window_settings', None), style)

    def apply_text_box(self, box, text, settings):
        style_to_remember = dict(settings)
        scope = box.scope_mode() if hasattr(box, 'scope_mode') else 'current'
        before = self.host.ws.pages
        indices = range(len(before)) if scope == 'all' else range(box.index, len(before))
        if scope == 'current' or len(indices) == 1:
            settings = dict(settings)
            settings["rotation"] = (self.host.store._source(box.ref.source_id).page_rotation(box.ref.source_page) + box.ref.rotation) % 360
            edit = PageEdit("freetext_update" if box.identifier else "freetext", tuple(box.area),
                           text=text, color=settings.pop("color"),
                           annotation_id=box.identifier or "zhixu-text-" + uuid.uuid4().hex,
                           details=tuple(settings.items()))
            committed = self.commit(edit, page_index=box.index, expected_ref=box.ref, on_error=box.show_error)
            if committed:
                self._remember_text_box_style(box, style_to_remember)
            return committed
        if getattr(self.host, "_task_dialog", None) is not None:
            message = tr('正在处理本次操作，请稍候。')
            self._set_feedback(message)
            box.show_error(message)
            return False
        if not self.host._allow_operation("annotate"):
            return False
        if not 0 <= box.index < len(before) or before[box.index] is not box.ref:
            message = tr('工作区已改变，请重新应用修改。')
            self._set_feedback(message)
            box.show_error(message)
            return False
        import pymupdf as p
        from app.pdfmarks import TextBoxDoesNotFit, group_text_box_ids
        src_visible = box.area * box.matrix
        src_size = self.host.store.page_size(box.ref)
        box_index = box.index
        box_area = tuple(box.area)
        box_id = box.identifier
        box_group = getattr(box, "group", None)
        base_settings = dict(settings)
        color = base_settings.pop("color")
        group_id = base_settings.get("group") or ("zhixu-textgroup-" + uuid.uuid4().hex)
        base_settings["group"] = group_id
        preview_width = self.host._preview_render_width()
        title = tr('同步文本框') if box_id else tr('插入文本框')
        scope_label = tr('全部页面') if scope == 'all' else tr('当前页及之后')
        def work(progress, cancelled):
            changes = {}
            skipped = 0
            current_image = None
            for pos, target_index in enumerate(indices):
                check_cancel(cancelled)
                target_ref = before[target_index]
                if target_index == box_index:
                    target_area = box_area
                    eff_rotation = (self.host.store._source(target_ref.source_id).page_rotation(target_ref.source_page) + target_ref.rotation) % 360
                    edit_kind = "freetext_update" if box_id else "freetext"
                    annot_id = box_id or ("zhixu-text-" + uuid.uuid4().hex)
                else:
                    existing_id = None
                    with self.host.store._render_page(target_ref, cancel=cancelled) as target_page:
                        eff_rotation = (target_page.rotation + target_ref.rotation) % 360
                        extra = p.Matrix(1, 1).prerotate(target_ref.rotation)
                        rotated = target_page.rect * extra
                        extra *= p.Matrix(1, 0, 0, 1, -rotated.x0, -rotated.y0)
                        matrix = target_page.rotation_matrix * extra
                        bounds = target_page.rect * target_page.derotation_matrix
                        mapped = _map_text_box_rect(src_visible, src_size, (rotated.width, rotated.height))
                        rect = (mapped * ~matrix) & bounds
                        target_area = tuple(rect)
                        if box_group:
                            existing_id = next(group_text_box_ids(target_page, group_id), None)
                    edit_kind = "freetext_update" if existing_id else "freetext"
                    annot_id = existing_id or ("zhixu-text-" + uuid.uuid4().hex)
                edit_settings = dict(base_settings, rotation=eff_rotation)
                edit = PageEdit(edit_kind, target_area, text=text, color=color,
                                annotation_id=annot_id,
                                details=tuple(edit_settings.items()))
                candidate = target_ref.edited(edit)
                try:
                    if target_index == box_index:
                        current_image = self.host.store.render_qimage(candidate, preview_width, reader=True)
                    else:
                        # Applying the edits checks the fit. Other pages prepare their
                        # word boxes and annotation summaries when they are displayed.
                        with self.host.store._render_page(candidate, cancel=cancelled):
                            pass
                    changes[target_index] = candidate
                except TextBoxDoesNotFit:
                    if target_index == box_index:
                        raise
                    skipped += 1
                progress(pos + 1, len(indices), title)
            check_cancel(cancelled)
            return changes, skipped, current_image
        try:
            changes, skipped, current_image = run_operation(self.host, title, work, cancellable=True)
            if self.host.ws.pages is not before:
                raise ValueError(tr('工作区已改变，请重新应用修改。'))
            if not changes:
                box.show_error(tr('未能在所选页面插入文本框。'))
                return False
            if current_image is not None and box_index in changes:
                self.host._cache_page_image(changes[box_index].render_key, current_image)
            action = tr('{action}（{scope}）', action=title, scope=scope_label)
            self.host.ws.edit_pages(changes, action)
            self.snapshot_key = None
            self.host.refresh()
            self.ensure_snapshot(geometry_only=True)
            summary = (tr('已在 {count} 页同步文本框。', count=len(changes)) if box_id
                       else tr('已在 {count} 页插入文本框。', count=len(changes)))
            if skipped:
                summary += ' ' + tr('{count} 页因页面过小未插入。', count=skipped)
            self._text_box_feedback(summary)
            self._remember_text_box_style(box, style_to_remember)
            return True
        except OperationCancelled:
            box.show_error(tr('已取消任务。'))
            return False
        except (ValueError, PdfError, RuntimeError) as exc:
            box.show_error(str(exc))
            return False

    def _text_box_feedback(self, summary):
        self._set_feedback(summary + ' Ctrl+Z 撤销 · Ctrl+S 保存')

    def finish_text_box(self):
        box = getattr(self, "_inline_text_box", None)
        return box is None or box.apply()

    def text_box_closed(self, box):
        if getattr(self, "_inline_text_box", None) is box:
            self._inline_text_box = None
        if self.tool.currentData() == "freetext":
            self.tool.blockSignals(True)
            self.tool.setCurrentIndex(0)
            self.tool.blockSignals(False)
            self.tool_actions[0].setChecked(True)
            self._update_options()
        self.view.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.view.setFocus()

    def clear_overlay(self):
        self.clear_selection()
        self.cancel_move_annot()
        if hasattr(self, "hover_bar"):
            self.hover_bar.hide()
        if self.overlay is not None:
            self.view._scene.removeItem(self.overlay)
        self.overlay = None
        self.stroke = []
        self.stroke_page = None

    def cancel_tool(self, event):
        note = self._inline_note
        if (note is not None and note.isVisible() and not (self.stroke or self._move_state
                or getattr(self, '_inline_text_box', None) or getattr(self, '_inline_replace', None))):
            event.accept()
            if event.type() == QEvent.Type.KeyPress and not note.preedit:
                note.dismiss()
            return True
        if self._drag_preparation is not None:
            event.accept()
            if event.type() == QEvent.Type.KeyPress:
                self._drag_preparation['cancelled'] = True
            return True
        box = getattr(self, '_inline_text_box', None)
        replacement = getattr(self, '_inline_replace', None)
        if ((box is not None and box.preedit)
                or (replacement and replacement['input']._preedit)):
            event.accept()  # Do not discard the editor during input method composition.
            return True
        if not (self.selection or self._annotation_press or self._move_state or self._move_committing or self.stroke or box or replacement
                or self.isVisible() and self.tool.currentData() != 'browse'):
            return False
        event.accept()
        if event.type() == QEvent.Type.ShortcutOverride or self._move_committing:
            return True
        if box is not None:
            box.close()
        self._close_inline_replace()
        self.clear_overlay()
        self.tool.setCurrentIndex(self.tool.findData('browse'))
        self.annotations.setCurrentIndex(0)
        self._set_view_cursor(Qt.CursorShape.ArrowCursor)
        self.view.setFocus()
        self._set_feedback(tr('已取消当前工具，返回浏览。'))
        return True

    def eventFilter(self, watched, event):
        # Inline editor controls may receive deferred events during window teardown.
        if getattr(self, "view", None) is None or sip.isdeleted(self.view):
            return False
        preparing = self._drag_preparation
        if preparing is not None and watched in (self.view, self.view.viewport()):
            released = event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton
            if released or (event.type() == QEvent.Type.MouseMove and event.buttons() & Qt.MouseButton.LeftButton):
                pos = self.view.viewport().mapFromGlobal(event.globalPosition().toPoint())
                preparing['position'] = pos
                if released:
                    preparing['drop'] = self.view.mapToScene(pos)
                return True
            if event.type() == QEvent.Type.Hide:
                preparing['cancelled'] = True
            if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                preparing['cancelled'] = True
                return True
        if (watched in (self.view, self.view.viewport()) and self.selection and
                event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress) and
                QApplication.focusWidget() in (self.view, self.view.viewport()) and
                not (self.host._saving or getattr(self.host, '_task_dialog', None) or self._move_state
                     or self._move_committing or self.stroke or getattr(self, '_inline_text_box', None)
                     or getattr(getattr(self.host, 'image_tools', None), 'engaged', False)) and
                self.host.shortcut_manager.matches('annotation.delete', event)):
            event.accept()
            if event.type() == QEvent.Type.KeyPress:
                self.selected_operation('delete')
            return True
        if (getattr(self.host, "_task_dialog", None) is not None
                and watched in (self.view, self.view.viewport())
                and event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                                     QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseMove)):
            return True
        if watched in (self.view, self.view.viewport()) and event.type() == QEvent.Type.ShortcutOverride:
            if event.key() == Qt.Key.Key_Escape and (self._annotation_press or self._move_state or self._move_committing or self.stroke):
                event.accept()
                return True
        if watched in (self.view, self.view.viewport()) and self.stroke and self.tool.currentData() == "mosaic":
            if (event.type() == QEvent.Type.Hide
                    or event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape
                    or event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.RightButton):
                self.clear_overlay()
                self._set_feedback("已取消马赛克框选。")
                return event.type() != QEvent.Type.Hide
            self.sync_page()
        if watched is self.view and event.type() == QEvent.Type.Hide:
            self.cancel_move_annot()
            self.clear_selection()
            if self._inline_note is not None:
                self._inline_note.hide()
        if watched is self.view and event.type() == QEvent.Type.Show:
            QTimer.singleShot(0, self._position_inline_note)
        state = getattr(self, "_inline_replace", None)
        if state and (watched is state["input"] or state['actions'].isAncestorOf(watched)):
            if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                if state['input']._preedit:
                    return False
                self._close_inline_replace()
                self.view.setFocus()
                return True
            return False
        if (self.stroke and self.overlay is not None and watched in (self.view, self.view.viewport())
                and event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                and event.key() == Qt.Key.Key_Shift and self.tool.currentData() in ("ink", "rect", "ellipse")):
            # 拖动中按下／松开 Shift：鼠标不动也立即切换直线／正方形／正圆预览。
            self._refresh_stroke_for_shift(event.type() == QEvent.Type.KeyPress)
        if watched is self.view and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape and self._move_committing:
                return True
            if event.key() == Qt.Key.Key_Escape and (self._annotation_press or self._move_state):
                self.cancel_move_annot()
                self._set_feedback("已取消移动。")
                return True
            if event.key() == Qt.Key.Key_Escape and self.stroke:
                self.clear_overlay()
                self._set_feedback("已取消本次绘制。")
                return True
            return False
        if watched is not self.view.viewport():
            return False
        if event.type() in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.MouseButtonPress):
            self._replace_hover = None
        box = getattr(self, "_inline_text_box", None)
        if box and not box.closed and event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove,
                                                       QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            return True
        if event.type() == QEvent.Type.Resize:
            QTimer.singleShot(0, self._position_inline_replace)
            QTimer.singleShot(0, self._position_inline_note)
            if self.selection:
                QTimer.singleShot(0, self.position_selection)
        if event.type() == QEvent.Type.Leave and not self._move_state:
            self.hover_bar._hide_timer.start(250)
        if not self.host.ws.pages or not self.view.isVisible():
            return False
        kind = self.tool.currentData() if self.isVisible() else "browse"
        if (event.type() == QEvent.Type.ContextMenu and not (box or self.stroke or self._move_state
                or getattr(self, '_inline_replace', None) or getattr(self.host, '_task_dialog', None)
                or getattr(getattr(self.host, 'image_tools', None), 'engaged', False))):
            return self.annotation_menu(event)
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            if self._move_committing:
                return True
            if self._move_state:
                self.cancel_move_annot()
                self._set_feedback("已取消移动。")
                return True
            self._close_inline_replace()
            self.clear_overlay()
            return True

        if self._move_committing:
            return event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseMove)
        if self._move_state:
            if event.type() == QEvent.Type.MouseMove:
                point = self.view.mapToScene(event.position().toPoint())
                self.update_move_preview(point)
                return True
            if (self._move_state.get('direct') and event.type() == QEvent.Type.MouseButtonRelease
                    and event.button() == Qt.MouseButton.LeftButton):
                self.finish_move_annot(self.view.mapToScene(event.position().toPoint()))
                return True
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self.sync_page()
                if not self._move_state:
                    return True
                point = self.view.mapToScene(event.position().toPoint())
                bounds = self.view.page_rects[self._move_state["index"]]
                if not bounds.contains(point):
                    self._set_feedback("请在原页面内放置批注；Esc 取消。")
                    return True
                self.finish_move_annot(point)
                return True
            return False

        inline_rep = getattr(self, "_inline_replace", None)
        if inline_rep and not self.stroke:
            w = inline_rep.get("widget")
            if w and w.isVisible() and hasattr(event, "position"):
                pos = event.position().toPoint()
                if w.geometry().contains(pos) or inline_rep['actions'].geometry().contains(pos):
                    return False
                if event.type() not in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove):
                    return False
                # A viewport press starts a selection or finishes this edit on
                # blank space. Always let the matching move/release through.

        hover_bar = getattr(self, "hover_bar", None)
        if self._annotation_press:
            pos = self._annotation_press[0]
            if event.type() == QEvent.Type.MouseMove and event.buttons() & Qt.MouseButton.LeftButton:
                position = event.position().toPoint()
                if (position - pos).manhattanLength() >= QApplication.startDragDistance():
                    self._begin_direct_move({'position': position})
                return True
            if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                self._annotation_press = None
                return True
            if event.type() in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseButtonPress):
                self._annotation_press = None
        if hover_bar and hover_bar.isVisible() and hasattr(event, "position"):
            pos = event.position().toPoint()
            if hover_bar.geometry().contains(pos):
                hover_bar._hide_timer.stop()
                return False

        hover = (event.type() == QEvent.Type.MouseMove and not event.buttons()
                 and (kind in ('replace', 'note') or not self.host._scrolling))
        click = (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                 and event.button() == Qt.MouseButton.LeftButton)
        if hover and not self.stroke and kind == 'replace':
            self._set_view_cursor(self._replace_cursor_at(event.position().toPoint()))
            return True
        note_preparation = None
        if (hover or click) and not self.stroke and kind in ('browse', 'select', 'freetext', 'arrow', 'note'):
            pos = event.position().toPoint()
            point = self.view.mapToScene(pos)
            if click and kind == 'note':
                # Prepare a cold visible page before deciding whether this is a note or blank paper.
                index = self.view.page_at_point(point)
                if not 0 <= index < len(self.view.page_rects) or not self.view.page_rects[index].contains(point):
                    return True
                note_preparation = self._drag_preparation = {}
                try:
                    ready = self.ensure_snapshot(index, geometry_only=True)
                finally:
                    self._drag_preparation = None
                if not ready or note_preparation.get('cancelled'):
                    return True
                annot = self.find_annotation_at(point, only_kind=0)
            else:
                annot = self.annotation_at_position(pos, only_kind=0 if kind == 'note' else None)
            if annot and (kind == 'arrow' and annot['kind'] != 3 or kind == 'freetext' and annot['kind'] != 2):
                annot = None
            movable = not event.modifiers() and self.can_drag_annotation(annot)
            if hover:
                if annot and annot['kind'] == 0 and kind != 'freetext':
                    self.hover_bar.show_for_annot(annot, self.snapshot_index)
                elif annot and self.hover_bar.isVisible():
                    self.hover_bar.hide()
                elif self.hover_bar.isVisible() and not self.hover_bar._hide_timer.isActive():
                    self.hover_bar._hide_timer.start(250)
                if movable:
                    self._set_view_cursor(Qt.CursorShape.SizeAllCursor)
                    return True
                if kind != 'browse' and self.view.viewport().cursor().shape() == Qt.CursorShape.SizeAllCursor:
                    self._set_view_cursor(Qt.CursorShape.ArrowCursor)
            elif annot and (movable or kind != 'freetext'):
                index = self.snapshot_index
                self.select_annotation(annot, index)
                self.view.setFocus(Qt.FocusReason.MouseFocusReason)
                if event.type() == QEvent.Type.MouseButtonDblClick:
                    self.hover_bar.hide()
                    self.selected_operation('style' if annot.get('arrow_style') else 'note_text')
                else:
                    self.hover_bar.show_for_annot(annot, index)
                    if movable:
                        self._annotation_press = (pos, index, self.host.ws.pages[index], self.view.layout_generation,
                                                  annot['id'], point)
                        if note_preparation and 'position' in note_preparation:
                            moved = (note_preparation['position'] - pos).manhattanLength()
                            if moved >= QApplication.startDragDistance():
                                self._begin_direct_move(note_preparation)
                            elif 'drop' in note_preparation:
                                self._annotation_press = None
                    elif kind == 'browse' and annot['kind'] in (8, 9):
                        # The reader still owns a text-selection drag over marked words.
                        return False
                return True
            elif click:
                self.clear_selection()

        if kind == "browse":
            return False

        if event.type() not in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease):
            return False
        try:
            if event.type() == QEvent.Type.MouseButtonPress:
                if event.button() != Qt.MouseButton.LeftButton or not self.host.ws.pages:
                    return False
                if note_preparation is None:
                    point = self.view.mapToScene(event.position().toPoint())
                index = self.view.page_at_point(point)
                if not 0 <= index < len(self.view.page_rects) or not self.view.page_rects[index].contains(point):
                    if kind == 'replace' and inline_rep:
                        inline_rep['apply'](quiet=True)
                    return True
                # 落笔页就是这次批注的归属页。连续阅读时上一页／下一页的可见部分
                # 也能直接标注，所以不再为了落笔去切换当前页（切页会打断阅读位置）。
                pressed = bool(QApplication.mouseButtons() & Qt.MouseButton.LeftButton)
                if not self.ensure_snapshot(index, geometry_only=kind not in ("highlight", "underline", "replace")):
                    return True
                owner = (index, self.host.ws.pages[index], self.snapshot, self.view.layout_generation)
                if kind == 'note':
                    self.finish(kind, [point], owner)
                    return True
                if pressed and not QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
                    self._set_feedback("本页批注已准备好，请重新点击或拖动以添加批注。")
                    return True
                self.stroke = [point]
                self._stroke_cursor = point
                self.stroke_page = owner
                if kind == "mosaic":
                    self.view.setFocus(Qt.FocusReason.MouseFocusReason)
                if kind == "select":
                    self.select_at(point)
                    self.stroke = []
                    self.stroke_page = None
                    return True
                self.overlay = QGraphicsPathItem()
                self.overlay.setZValue(4)
                self.overlay.setPen(QPen(self.color, self.width.value(), Qt.PenStyle.SolidLine,
                                        Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                if kind == "mosaic":
                    pen = QPen(QColor("#0F766E"), 1.5, Qt.PenStyle.DashLine)
                    pen.setCosmetic(True)
                    self.overlay.setPen(pen)
                    self.overlay.setBrush(QColor(15, 118, 110, 35))
                if kind == "arrow":
                    from app.arrows import dash_pattern
                    if self.arrow_style['head'] in ('filled', 'double_filled'):
                        self.overlay.setBrush(self.color)
                    shaft = QGraphicsPathItem(self.overlay)
                    pen = self.overlay.pen()
                    dashes = dash_pattern(self.arrow_style['line'], self.width.value())
                    if dashes:
                        pen.setDashPattern([v / self.width.value() for v in dashes])
                    shaft.setPen(pen)
                self.view._scene.addItem(self.overlay)
                return True
            if not self.stroke:
                return False
            point = self.view.mapToScene(event.position().toPoint())
            owner = self.stroke_page[0] if self.stroke_page else self.host.ws.preview_index()
            if (self.stroke_page and not self._stroke_is_current(self.stroke_page)) \
                    or not 0 <= owner < len(self.view.page_rects):
                self.clear_overlay()
                self._set_feedback("所选页面已改变，已取消本次绘制。")
                return True
            bounds = self.view.page_rects[owner]
            point = QPointF(max(bounds.left(), min(bounds.right(), point.x())), max(bounds.top(), min(bounds.bottom(), point.y())))
            self._stroke_cursor = point
            shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if event.type() == QEvent.Type.MouseMove:
                if kind == "ink":
                    last = self.stroke[-1]
                    distance = math.hypot(point.x() - last.x(), point.y() - last.y()) * self.view.transform().m11() * self.view.devicePixelRatioF()
                    if distance >= 1:
                        self.stroke.append(point)
                self._draw_stroke_preview(kind, point, bounds, shift)
                return True
            if event.button() != Qt.MouseButton.LeftButton:
                return False
            points = self._stroke_commit_points(kind, point, bounds, shift)
            state = self.stroke_page
            if kind == "ink":
                # Keep the final stroke visible while the edited PDF page renders.
                self._draw_stroke_preview(kind, point, bounds, shift)
                self.stroke = []
                self.stroke_page = None
            else:
                self.clear_overlay()
            try:
                self.finish(kind, points, state)
            except (ValueError, PdfError) as exc:
                title = tr('无法直接修改此处文字') if kind == 'replace' else tr('本次操作未应用')
                QMessageBox.information(self, title, str(exc))
            except Exception as exc:
                self._set_feedback(f"操作未完成：{exc}")
            finally:
                if kind == "ink" and self.overlay is not None:
                    self.clear_overlay()
            return True
        except Exception as exc:
            self.clear_overlay()
            self._set_feedback(f"操作异常：{exc}")
            return False

    def _constrained_end(self, kind, point, bounds, shift):
        # Shift：椭圆→正圆、矩形→正方形，按拖动方向取等边外框并限制在落笔页内。
        if shift and kind in ("ellipse", "rect"):
            start = self.stroke[0]
            dx, dy = point.x() - start.x(), point.y() - start.y()
            side = min(max(abs(dx), abs(dy)),
                       bounds.right() - start.x() if dx >= 0 else start.x() - bounds.left(),
                       bounds.bottom() - start.y() if dy >= 0 else start.y() - bounds.top())
            return start + QPointF(math.copysign(side, dx), math.copysign(side, dy))
        return point

    def _stroke_commit_points(self, kind, point, bounds, shift):
        end = self._constrained_end(kind, point, bounds, shift)
        if kind == "ink" and shift:
            # Shift：画笔从落笔点到当前点画直线。
            return [self.stroke[0], end]
        return [*self.stroke, end]

    def _refresh_stroke_for_shift(self, shift):
        cursor = getattr(self, "_stroke_cursor", None)
        if cursor is None or not self.stroke_page:
            return
        owner = self.stroke_page[0]
        if not self._stroke_is_current(self.stroke_page) or not 0 <= owner < len(self.view.page_rects):
            return
        self._draw_stroke_preview(self.tool.currentData(), cursor, self.view.page_rects[owner], shift)

    def _draw_stroke_preview(self, kind, point, bounds, shift):
        if self.overlay is None:
            return
        point = self._constrained_end(kind, point, bounds, shift)
        path = QPainterPath(self.stroke[0])
        if kind == "ink":
            if not shift:
                for pos in self.stroke[1:]:
                    path.lineTo(pos)
            path.lineTo(point)
        elif kind == "arrow":
            from app.arrows import geometry
            if point == self.stroke[0]:
                return
            shaft, tips = geometry((self.stroke[0].x(), self.stroke[0].y()), (point.x(), point.y()),
                                   self.width.value(), self.arrow_style['head'])
            shaft_path = QPainterPath(QPointF(*shaft[0]))
            shaft_path.lineTo(QPointF(*shaft[1]))
            self.overlay.childItems()[0].setPath(shaft_path)
            for left, tip, right, filled in tips:
                path.moveTo(QPointF(*left))
                path.lineTo(QPointF(*tip))
                path.lineTo(QPointF(*right))
                if filled:
                    path.closeSubpath()
        else:
            from PyQt6.QtCore import QRectF
            rectangle = QRectF(self.stroke[0], point).normalized()
            path.addEllipse(rectangle) if kind == "ellipse" else path.addRect(rectangle)
        self.overlay.setPath(path)

    def canonical(self, point, index=None, matrix=None):
        import pymupdf as p
        state = self.stroke_page
        if index is None:
            index = state[0] if state else self.snapshot_index
        if matrix is None:
            snapshot = state[2] if state and state[0] == index else self.snapshot
            matrix = snapshot["matrix"]
        top = self.view.page_rects[index].topLeft()
        return p.Point(point.x() - top.x(), point.y() - top.y()) * ~p.Matrix(matrix)

    def select_at(self, point):
        self.select_annotation(self.find_annotation_at(point), self.snapshot_index)

    def _close_inline_replace(self):
        replace_state = getattr(self, "_inline_replace", None)
        if replace_state:
            for control in replace_state["filtered_controls"]:
                if not sip.isdeleted(control):
                    control.removeEventFilter(self)
            for widget in (replace_state["widget"], replace_state["actions"]):
                widget.hide()
                widget.deleteLater()
            self._inline_replace = None

    def _position_inline_replace(self):
        import pymupdf as p
        state = getattr(self, "_inline_replace", None)
        if not state:
            return
        self.sync_page()
        if getattr(self, "_inline_replace", None) is not state:
            return
        index = state["index"]
        if index >= len(self.view.page_rects):
            return
        matrix = p.Matrix(state["matrix"])
        local_rect = state["area"] * matrix
        page_top = self.view.page_rects[index].topLeft()
        scene_rect = QRectF(page_top.x() + local_rect.x0, page_top.y() + local_rect.y0,
                            local_rect.width, local_rect.height)
        rect = self.view.mapFromScene(scene_rect).boundingRect()
        viewport = self.view.viewport()
        if not viewport.rect().intersects(rect):
            state["widget"].hide()
            state["actions"].hide()
            return

        span = state["span"]
        from app.systemfonts import font_face
        family, bold, italic = font_face(span.get('font', ''), span.get('flags', 0))
        style = state['style']
        pixels = max(8, round(style.get('fontsize', span.get("size", 12)) * math.hypot(matrix.a, matrix.b) * self.view.transform().m11()))
        font = QFont(style.get('font', family) or self.view.font().family())
        font.setPixelSize(pixels)
        font.setBold(style.get('bold', bold))
        font.setItalic(style.get('italic', italic))
        edit_input = state["input"]
        edit_input.setFont(font)
        color = (QColor.fromRgbF(*style['color']) if 'color' in style else QColor.fromRgb(span.get('color', 0))).name()
        display_family = font.family().replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ').replace('\r', ' ')
        show_source = edit_input.text() == state['original'] and not style and not edit_input._preedit
        edit_input.show_source(show_source)
        input_blocker = QSignalBlocker(edit_input)
        edit_input.setStyleSheet(
            f"QTextEdit {{ min-height: 0; padding: 0; border: none; border-radius: 0; background: transparent; "
            f'font-family: "{display_family}"; font-size: {pixels}px; font-weight: {700 if font.bold() else 400}; '
            f"font-style: {'italic' if font.italic() else 'normal'}; color: {color}; "
            "selection-background-color: #CCFBF1; selection-color: #134E4A; }"
        )
        from app.pdfedits import _replacement_runs, _styled_replacement_span
        segments = list(_replacement_runs(state['chars'], edit_input.text())) if state['chars'] and edit_input.text() else [(edit_input.text(), span, 0, 0)]
        preview = []
        for value, source, _, _ in segments:
            source = _styled_replacement_span(source, style) if style else source
            run_family, run_bold, run_italic = font_face(source.get('font', ''), source.get('flags', 0))
            run_font = QFont(run_family or self.view.font().family())
            run_font.setPixelSize(max(8, round(source.get('size', 12) * math.hypot(matrix.a, matrix.b) * self.view.transform().m11())))
            run_font.setBold(run_bold)
            run_font.setItalic(run_italic)
            run_color = QColor.fromRgbF(*style['color']) if 'color' in style else QColor.fromRgb(source.get('color', 0))
            preview.append((value, run_font, run_color))
        edit_input.preview(preview)
        text_width = sum(QFontMetrics(face).horizontalAdvance(value) for value, face, _ in preview) + 14
        page_right = self.view.mapFromScene(self.view.page_rects[index].topRight()).x()
        width = max(rect.width() + 10, min(text_width, max(72, page_right - rect.left())))
        height = max(28, rect.height() + 4, max(QFontMetrics(face).height() for _, face, _ in preview) + 6)
        widget, actions = state["widget"], state["actions"]
        if state.get('show_source') != show_source:
            state['show_source'] = show_source
            widget.setStyleSheet('QFrame#inlineReplace { background: ' + ('transparent' if show_source else '#FFFFFF') +
                                 '; border: 1px solid #0F766E; border-radius: 3px; }')
            widget.ensurePolished()
            edit_input.viewport().setAutoFillBackground(False)
        left = max(4, min(rect.left() - 5, viewport.width() - 36))
        width = max(24, min(width, min(page_right + 5, viewport.width() - 4) - left))
        height = min(height, viewport.height() - 8)
        top = max(4, min(round(rect.center().y() - height / 2), viewport.height() - height - 4))
        padding_left, padding_top = 5, 1
        if state['chars'] and matrix.b == matrix.c == 0 and matrix.d > 0:
            # Qt's line height and the PDF glyph box use different font metrics.
            # Anchor the draft to the same origin used when writing the PDF.
            source_origin = p.Point(state['chars'][0][0]['origin']) * matrix
            origin = self.view.mapFromScene(page_top + QPointF(*source_origin))
            border = widget.frameWidth()
            # Keep the editor usable when the beginning of the line is offscreen.
            if left + border <= origin.x() <= left + width - 12:
                padding_left = origin.x() - left - border
            document = edit_input.document()
            document.documentLayout().documentSize()
            line = document.begin().layout().lineAt(0)
            if line.isValid():
                line_top = origin.y() - round(line.y() + line.ascent())
                line_bottom = line_top + math.ceil(line.height()) + 1 + border
                if 5 + border <= line_top and line_bottom <= viewport.height() - 4:
                    bottom = max(top + height, line_bottom)
                    top = min(top, line_top - 1 - border)
                    height = bottom - top
                    padding_top = line_top - top - border
        widget.layout().setContentsMargins(padding_left, padding_top, 5, 1)
        widget.setGeometry(left, top, width, height)
        available = viewport.rect().adjusted(8, 8, -8, -8)
        top_row, bottom_row, bottom_layout, font_choice, format_group, command_group = state['toolbar_layout']
        narrow = available.width() < 434
        if state.get('narrow') != narrow:
            row = bottom_layout if narrow else top_row
            row.insertWidget(0 if narrow else 1, format_group)
            row.addWidget(command_group)
            bottom_row.setVisible(narrow)
            format_group.show()
            command_group.show()
            state['narrow'] = narrow
        bottom_layout.setDirection(QBoxLayout.Direction.TopToBottom if available.width() < 172 else QBoxLayout.Direction.LeftToRight)
        panel_width = min(280 if narrow else 434, available.width())
        font_choice.setFixedWidth(max(40, panel_width - 82) if narrow else 136)
        for button in actions.findChildren(QToolButton):
            edge = 32 if not narrow else 28 if available.width() >= 196 else 24
            button.setFixedSize(edge, edge)
        actions.setFixedWidth(panel_width)
        actions.layout().activate()
        actions.adjustSize()
        anchor = widget.geometry()
        text_boxes = []
        for box in state['text_bounds']:
            box = p.Rect(box) * matrix
            scene = QRectF(page_top.x() + box.x0, page_top.y() + box.y0, box.width, box.height)
            text_boxes.append(self.view.mapFromScene(scene).boundingRect())
        positions = [(anchor.left(), anchor.top() - actions.height() - 8),
                     (anchor.left(), anchor.bottom() + 9),
                     (anchor.right() + 9, anchor.top()),
                     (anchor.left() - actions.width() - 8, anchor.top())]
        # At high zoom or in dense text, use the nearest clear gap rather than
        # laying the toolbar over the neighbouring line.
        for box in text_boxes:
            if abs(box.center().y() - anchor.center().y()) < actions.height() * 2:
                positions.extend(((anchor.left(), box.top() - actions.height() - 8),
                                  (anchor.left(), box.bottom() + 9)))
        candidates = [QRect(max(available.left(), min(x, available.right() - actions.width() + 1)),
                            max(available.top(), min(y, available.bottom() - actions.height() + 1)),
                            actions.width(), actions.height()) for x, y in positions]
        def score(candidate):
            def overlap(box):
                intersection = candidate.intersected(box)
                return intersection.width() * intersection.height() if not intersection.isEmpty() else 0
            distance = max(anchor.left() - candidate.right(), candidate.left() - anchor.right(), 0)
            distance += max(anchor.top() - candidate.bottom(), candidate.top() - anchor.bottom(), 0)
            return overlap(anchor), sum(overlap(box) for box in text_boxes), distance
        actions.move(min(candidates, key=score).topLeft())
        widget.show()
        actions.show()
        widget.raise_()
        actions.raise_()

    def _start_inline_replace(self, ref, area, original, span=None, index=None, matrix=None, raw=None):
        self._close_inline_replace()
        self.hover_bar.hide()
        if index is None:
            index = self.host.ws.preview_index()
        if matrix is None:
            matrix = self.snapshot["matrix"]
        if index is None or index >= len(self.view.page_rects):
            return
        container = QFrame(self.view.viewport())
        container.setObjectName("inlineReplace")
        layout = QHBoxLayout(container)
        layout.setContentsMargins(5, 1, 5, 1)
        layout.setSpacing(0)

        from app.replacementui import ReplacementInput
        edit_input = ReplacementInput(original, container)
        edit_input.setAccessibleName(tr('原处文字修改'))
        edit_input.setToolTip(tr('Enter 应用修改 · Esc 取消'))
        layout.addWidget(edit_input, 1)

        actions = QFrame(self.view.viewport())
        actions.setObjectName("inlineReplaceActions")
        set_theme_style(actions,
            "QFrame#inlineReplaceActions { background: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 6px; } "
            "QWidget#replacementFontGroup, QWidget#replacementFormatGroup, QWidget#replacementCommandGroup, QWidget#replacementBottomRow { background: transparent; border: none; }"
            "QToolButton { min-width: 0; min-height: 0; padding: 0; border: 1px solid transparent; border-radius: 4px; color: #1F2937; } "
            "QToolButton:hover { background: #F0FDFA; } QToolButton:pressed { background: #CCFBF1; } "
            "QToolButton#apply { background: #0F766E; border: none; } "
            "QToolButton#apply:hover { background: #0D9488; }"
            "QToolButton:checked { background: #CCFBF1; color: #134E4A; }"
            "QToolButton:disabled { color: #94A3B8; }"
            "QComboBox, QDoubleSpinBox { min-height: 0; max-height: 30px; padding: 0 6px; border: 1px solid #CBD5E1; border-radius: 4px; font-size: 13px; color: #1F2937; background: #FFFFFF; }"
            "QComboBox::drop-down { width: 20px; }"
            "QComboBox:hover, QDoubleSpinBox:hover { border-color: #99B2AC; }"
            "QComboBox:focus, QDoubleSpinBox:focus, QToolButton:focus { border: 1px solid #0F766E; }"
        )
        actions.setToolTip(tr('样式设置作用于当前框选的已有文字；可直接应用，无需重新输入'))
        controls = QVBoxLayout(actions)
        controls.setContentsMargins(6, 6, 6, 6)
        controls.setSpacing(4)
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        controls.addLayout(top_row)
        bottom_row = QWidget(actions)
        bottom_row.setObjectName('replacementBottomRow')
        bottom_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, bottom_row)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(8)
        bottom_layout.addStretch(1)
        controls.addWidget(bottom_row)
        bottom_row.hide()
        font_group = QWidget(actions)
        font_group.setObjectName('replacementFontGroup')
        font_row = QHBoxLayout(font_group)
        font_row.setContentsMargins(0, 0, 0, 0)
        font_row.setSpacing(6)
        top_row.addWidget(font_group, 1)
        span = span or {}
        from app.systemfonts import font_face
        family, bold, italic = font_face(span.get('font', ''), span.get('flags', 0))
        from app.replacementui import FontChoice, FontSize, TextColorButton
        font_choice = FontChoice(actions)
        font_choice.setObjectName('replacementFont')
        font_choice.setMinimumWidth(40)
        font_choice.setFixedHeight(30)
        font_choice.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        font_choice.setCurrentIndex(font_choice.findText(family))
        source_font_available = font_choice.findText(family) >= 0
        if not source_font_available:
            font_choice.setPlaceholderText(tr('沿用原字体'))
            font_choice.setCurrentIndex(-1)
            font_choice.lineEdit().setPlaceholderText(tr('沿用原字体'))
        font_choice.setAccessibleName(tr('原文字体'))
        font_choice.setToolTip(tr('从本机字体中选择，应用于当前框选的文字'))
        font_row.addWidget(font_choice, 1)
        size_choice = FontSize(actions)
        size_choice.setObjectName('replacementSize')
        size_choice.setRange(6, 144)
        size_choice.setDecimals(1)
        size_choice.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        size_choice.setSuffix(' pt')
        size_choice.setValue(span.get('size', 12))
        size_choice.setFixedSize(64, 30)
        size_choice.setToolTip(tr('字号（pt）'))
        size_choice.setAccessibleName(tr('原文字号'))
        font_row.addWidget(size_choice)
        format_group = QWidget(actions)
        format_group.setObjectName('replacementFormatGroup')
        action_layout = QHBoxLayout(format_group)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(2)
        bold_choice = QToolButton(actions)
        italic_choice = QToolButton(actions)
        for button, name, label, checked in (
                (bold_choice, 'replacementBold', mark_text('加粗'), bold),
                (italic_choice, 'replacementItalic', mark_text('斜体'), italic)):
            button.setObjectName(name)
            button.setText('B' if label == '加粗' else 'I')
            button.setCheckable(True)
            button.setChecked(checked)
            button.setToolTip(tr(label))
            button.setAccessibleName(label)
            face = QFont(button.font())
            face.setBold(label == '加粗')
            face.setItalic(label == '斜体')
            button.setFont(face)
            action_layout.addWidget(button)
        color_choice = TextColorButton(actions)
        color_choice.setObjectName('replacementColor')
        color_choice.setText('A')
        color_choice.setToolTip(tr('文字颜色'))
        def show_color(color):
            color_choice.setColor(color)
        show_color(QColor.fromRgb(span.get('color', 0)).name())
        color_choice.setAccessibleName(tr('原文颜色'))
        action_layout.addWidget(color_choice)
        command_group = QWidget(actions)
        command_group.setObjectName('replacementCommandGroup')
        command_layout = QHBoxLayout(command_group)
        command_layout.setContentsMargins(0, 0, 0, 0)
        command_layout.setSpacing(2)
        reset_choice = QToolButton(actions)
        reset_choice.setObjectName('replacementReset')
        reset_choice.setIcon(toolbar_icon('rotate-ccw', '#4D6B67', 16))
        reset_choice.setToolTip(tr('恢复原样式'))
        reset_choice.setAccessibleName(tr('恢复原样式'))
        reset_choice.setEnabled(False)
        command_layout.addWidget(reset_choice)
        apply_btn = QToolButton(actions)
        apply_btn.setObjectName("apply")
        apply_btn.setIcon(toolbar_icon("check", "#FFFFFF", 16))
        apply_btn.setIconSize(QSize(16, 16))
        apply_btn.setAccessibleName(tr('应用文字修改'))
        apply_btn.setToolTip(tr('应用修改 (Enter)'))
        command_layout.addWidget(apply_btn)

        cancel_btn = QToolButton(actions)
        cancel_btn.setObjectName("cancel")
        cancel_btn.setIcon(toolbar_icon("x", "#4D6B67", 16))
        cancel_btn.setIconSize(QSize(16, 16))
        cancel_btn.setAccessibleName(tr('取消文字修改'))
        cancel_btn.setToolTip(tr('取消 (Esc)'))
        command_layout.addWidget(cancel_btn)
        raw = raw or (self.snapshot or {}).get('raw', {})
        from app.pdfedits import selected_lines
        selected = selected_lines(raw, area)
        chars = selected[0][1] if len(selected) == 1 else []
        if len({(source['font'], source['size'], source['color'], source.get('flags', 0)) for _, source in chars}) > 1:
            font_choice.setCurrentIndex(-1)
            font_choice.clearEditText()
            font_choice.lineEdit().setPlaceholderText(tr('保留混合样式'))
            font_choice.setToolTip(tr('选区含不同样式；只调整需要改变的属性，其余保留'))
            size_choice.setToolTip(tr('当前选区包含不同样式；调整字号将统一当前选区的字号（pt）'))
        original_font_index = font_choice.currentIndex()

        self._inline_replace = {
            "widget": container,
            "actions": actions,
            "input": edit_input,
            "ref": ref,
            "index": index,
            "active_index": self.host.ws.preview_index(),
            "matrix": matrix,
            "span": span or {},
            "area": area,
            "original": original,
            'style': {},
            'toolbar_layout': (top_row, bottom_row, bottom_layout, font_choice, format_group, command_group),
            'text_bounds': [line['bbox'] for block in raw.get('blocks', ()) for line in block.get('lines', ())],
            'chars': chars,
        }
        state = self._inline_replace

        def update_style(key, value):
            if key in state['style'] and state['style'][key] == value:
                return
            state['style'][key] = value
            reset_choice.setEnabled(True)
            self._position_inline_replace()

        def choose_text_color():
            current = state['style'].get('color')
            color = QColorDialog.getColor(QColor.fromRgbF(*current) if current else QColor.fromRgb(span.get('color', 0)), self, '选择文字颜色')
            if color.isValid():
                update_style('color', (color.redF(), color.greenF(), color.blueF()))
                show_color(color.name())

        def reset_style():
            blockers = [QSignalBlocker(control) for control in (font_choice, size_choice, bold_choice, italic_choice)]
            font_choice.setCurrentIndex(original_font_index)
            if original_font_index < 0:
                font_choice.clearEditText()
            size_choice.setValue(span.get('size', 12))
            bold_choice.setChecked(bold)
            italic_choice.setChecked(italic)
            state['style'].clear()
            reset_choice.setEnabled(False)
            show_color(QColor.fromRgb(span.get('color', 0)).name())
            self._position_inline_replace()

        font_choice.textActivated.connect(lambda name: update_style('font', name))
        font_choice.currentIndexChanged.connect(lambda index: update_style('font', font_choice.itemText(index)) if index >= 0 else None)
        font_choice.completer().activated[str].connect(lambda name: update_style('font', name))

        def finish_font_search():
            if font_choice.lineEdit().isModified():
                index = font_choice.findText(font_choice.currentText().strip(), Qt.MatchFlag.MatchFixedString)
                if index >= 0:
                    update_style('font', font_choice.itemText(index))
                else:
                    blocker = QSignalBlocker(font_choice)
                    font_choice.setCurrentIndex(font_choice.findText(state['style']['font']) if 'font' in state['style'] else original_font_index)
                    if font_choice.currentIndex() < 0:
                        font_choice.clearEditText()
                font_choice.lineEdit().setModified(False)

        font_choice.lineEdit().editingFinished.connect(finish_font_search)
        size_choice.valueChanged.connect(lambda value: update_style('fontsize', value))
        bold_choice.toggled.connect(lambda value: update_style('bold', value))
        italic_choice.toggled.connect(lambda value: update_style('italic', value))
        color_choice.clicked.connect(choose_text_color)
        reset_choice.clicked.connect(reset_style)
        state["filtered_controls"] = (edit_input, font_choice, font_choice.lineEdit(), size_choice,
                                      size_choice.lineEdit(), bold_choice, italic_choice, color_choice,
                                      reset_choice, apply_btn, cancel_btn)
        for control in state["filtered_controls"]:
            control.installEventFilter(self)
        self._position_inline_replace()
        edit_input.setFocus()
        edit_input.selectAll()
        edit_input.textChanged.connect(self._position_inline_replace)
        edit_input.compositionChanged.connect(self._position_inline_replace)

        def commit(*, quiet=False):
            if getattr(self, '_inline_replace', None) is not state or state.get('applying'):
                return
            if edit_input._preedit:
                if quiet:
                    QApplication.inputMethod().commit()
                if edit_input._preedit:
                    edit_input.setFocus()
                    return
            text = edit_input.text()
            if text == original and not state['style']:
                self._close_inline_replace()
                return
            if not text.strip():
                self._set_feedback("请输入一行非空文字；Esc 可取消修改。")
                edit_input.setFocus()
                return
            if index >= len(self.host.ws.pages) or self.host.ws.pages[index] is not ref:
                self._close_inline_replace()
                self._set_feedback("页面已改变，请重新选择需要修改的文字。")
                return
            state['applying'] = True
            try:
                replacement_edit = run_operation(
                    self.host, "检查文字修正",
                    lambda progress: self.host.store.prepare_replacement(ref, area, text, style=state['style'])
                )
                on_error = self._set_feedback if quiet else None
                if self.commit(replacement_edit, page_index=index, expected_ref=ref, on_error=on_error):
                    if getattr(self, '_inline_replace', None) is state:
                        self._close_inline_replace()
                    if dict(replacement_edit.details).get("font_fallback"):
                        self._set_feedback("文字已修改；所选或原字体缺少所需字形，已使用替代字体。Ctrl+Z 撤销，Ctrl+S 保存。")
                    else:
                        self._set_feedback("文字修改已应用；Ctrl+Z 撤销，Ctrl+S 保存。")
            except (ValueError, PdfError) as exc:
                if quiet:
                    self._set_feedback(f"{tr('修改未应用')}：{exc}")
                else:
                    QMessageBox.information(self, tr('修改未应用'), str(exc))
                if getattr(self, '_inline_replace', None) is state:
                    edit_input.setFocus()
            except Exception as exc:
                self._set_feedback(f"修改未应用：{exc}")
            finally:
                state['applying'] = False

        def cancel():
            self._close_inline_replace()

        state['apply'] = commit
        edit_input.returnPressed.connect(commit)
        apply_btn.clicked.connect(lambda: commit())
        cancel_btn.clicked.connect(cancel)

    def _markup_hint(self, message):
        # 连续误点不重置状态栏计时。切换工具或成功标注后可再次提示。
        if self.tool.currentData() == "replace":
            # 单行修正的文字提示只显示在状态栏，超时消失后允许再次提示。
            if self.host.statusBar().currentMessage() != message:
                self._set_feedback(message)
        elif message != self._feedback_source:
            self._set_feedback(message)

    def finish(self, kind, points, state=None):
        import pymupdf as p
        from app.pdfedits import selection_quads
        pages = self.host.ws.pages
        if state is None:
            state = self.stroke_page
        if state is not None:
            # 以落笔页为归属页：拖拽过程中「当前页」怎么变都不影响本次批注。
            index, ref, snapshot, _ = state
            if not self._stroke_is_current(state):
                raise ValueError("所选页面已改变，请重新标注。")
        else:
            index = self.host.ws.preview_index()
            ref = pages[index]
            snapshot = self.snapshot
            if ref.render_key != self.snapshot_key:
                raise ValueError("当前页已改变，请重新操作。")
        matrix = snapshot["matrix"]
        canonical = [self.canonical(pos, index, matrix) for pos in points]
        area = p.Rect(canonical[0], canonical[-1]).normalize()
        color = (self.color.redF(), self.color.greenF(), self.color.blueF())
        identifier = "zhixu-" + uuid.uuid4().hex
        if kind == "mosaic":
            if area.width < 2 or area.height < 2:
                raise ValueError("请拖出一个马赛克区域，不能只点击页面。")
            if not self.host._allow_operation("content_edit"):
                return
            from app.mosaic import mosaic_edit
            # 松开即应用：只写入当前编辑会话（可撤销），不保存、不覆盖原文件。
            edit = mosaic_edit(tuple(area), **self.mosaic_settings)
            self.commit(edit, page_index=index, expected_ref=ref)
            return
        if kind == "freetext":
            visible = self.view.page_rects[index]
            if area.width < 16 or area.height < 8:
                from app.textboxui import InlineTextBox
                start = points[0] - visible.topLeft()
                width = min(InlineTextBox.initial_width, visible.width())
                height = min(InlineTextBox.initial_height, visible.height())
                x, y = min(start.x(), visible.width() - width), min(start.y(), visible.height() - height)
                area = p.Rect(x, y, x + width, y + height) * ~p.Matrix(matrix)
            if area.width < 16 or area.height < 8:
                raise ValueError("请在页面内留出文本框空间。")
            self.start_text_box(area, index, ref)
            return
        if kind == "note":
            location = tuple(canonical[0])
            self._start_inline_note(index, ref, (*location, *location), matrix,
                                    PageEdit('note', (location,), color=color, annotation_id=identifier))
            return
        if kind == "replace":
            from app.pdfedits import InvalidReplacementSelection, ScannedOcrText, line_at_point, selected_lines
            raw_data = snapshot.get("raw") if isinstance(snapshot, dict) else {}
            click = max(area.width, area.height) < 3
            if click:
                # A plain click: resolve the one line under the pointer, without
                # picking a neighbouring line from overlapping boxes.
                hit = line_at_point(raw_data, canonical[0])
                selected = [hit] if hit else []
            else:
                selected = selected_lines(raw_data, area)
            if not selected:
                active = getattr(self, '_inline_replace', None)
                if click and active:
                    active['apply'](quiet=True)
                elif active:
                    active['input'].setFocus()
                else:
                    self._markup_hint(tr(_NO_EDITABLE_TEXT))
                return
            chars = [item for _, line_chars in selected for item in line_chars]
            line_area = p.Rect()
            for char_item, _ in chars:
                line_area |= p.Rect(char_item["bbox"])
            try:
                run_operation(self.host, tr('单行文字修正'),
                              lambda progress: self.host.store.check_replacement_source(ref, line_area, raw_data))
            except ScannedOcrText as exc:
                if ref.page_id not in self._ocr_warned_pages:
                    self._ocr_warned_pages.add(ref.page_id)
                    raise
                self._markup_hint(str(exc))
                return
            except InvalidReplacementSelection as exc:
                self._markup_hint(str(exc))
                return
            if (self.tool.currentData() != kind or index >= len(self.host.ws.pages)
                    or self.host.ws.pages[index] is not ref or state is not None and not self._stroke_is_current(state)):
                return
            original = "".join(char["c"] for char, _ in chars)
            self._start_inline_replace(ref, line_area, original, chars[0][1], index=index, matrix=matrix, raw=raw_data)
            return
        elif kind in ("highlight", "underline"):
            quads = selection_quads(snapshot["raw"], area)
            if not quads:
                if any(block.get("lines") for block in snapshot["raw"].get("blocks", ())):
                    self._markup_hint(tr("未选中文字，请拖动框选文字。"))
                else:
                    self._markup_hint(tr("选区没有文字层；扫描图片或已转为线条的工程图纸可用画笔、文本框或便签标注。"))
                return
            edit = PageEdit(kind, quads, color=color, width=self.width.value(), annotation_id=identifier)
        elif kind in ("rect", "ellipse"):
            if area.is_empty:
                self._markup_hint(tr("请拖动绘制图形。"))
                return
            edit = PageEdit(kind, tuple(area), color=color, width=self.width.value(), annotation_id=identifier)
        else:
            chosen = canonical if kind == "ink" else [canonical[0], canonical[-1]]
            edit = PageEdit(kind, tuple(tuple(pos) for pos in chosen), color=color, width=self.width.value(),
                            annotation_id=identifier, details=tuple(self.arrow_style.items()) if kind == 'arrow' else ())
        self.commit(edit, confirm=kind == "replace", page_index=index, expected_ref=ref)

    def commit(self, edit, *, confirm=False, page_index=None, expected_ref=None, on_error=None, prepared_preview=None):
        if getattr(self.host, "_task_dialog", None) is not None:
            self._set_feedback("正在处理本次操作，请稍候。")
            return False
        index = self.host.ws.preview_index() if page_index is None else page_index
        if index is None or not 0 <= index < len(self.host.ws.pages) or not self.host._allow_operation(edit.operation):
            return False
        ref = self.host.ws.pages[index]
        if expected_ref is not None and ref is not expected_ref:
            message = "页面已改变，请关闭预览并重新选择操作区域。"
            self._set_feedback(message)
            if on_error:
                on_error(message)
            return False
        candidate = ref.edited(edit) if prepared_preview is None else prepared_preview[0]
        store = self.host.store
        snapshot = self.snapshot if self.snapshot_key == ref.render_key else store.cached_annotations(ref)
        old_note = None
        if edit.kind in ('move', 'note_text'):
            old_note = next((item for item in (snapshot or {}).get('annotations', ())
                             if item['kind'] == 0 and item['id'] == edit.annotation_id), None)
        note_only = prepared_preview is None and not confirm and (edit.kind == 'note' or old_note is not None)
        started = perf_counter()
        try:
            if note_only:
                self._set_feedback(tr('正在处理本次操作，请稍候。'))
                # Validate the PDF edit and get the new icon positions without painting the whole page.
                summary = run_operation(self.host, tr('便签备注'),
                    lambda progress: store.prepare_annotations(candidate), show_dialog=False)
                if summary is None:
                    raise PdfError(tr('页面暂时无法加载，请重新选择该页重试。'))
            elif prepared_preview is None:
                width = self.host._preview_render_width(index)
                image = run_operation(self.host, "预览本次修改",
                    lambda progress: store.render_qimage(candidate, width, reader=not confirm))
            else:
                image = prepared_preview[1]
            self.host.rendering.diagnostics.record("annotation_preview",
                duration_ms=round((perf_counter() - started) * 1000, 2), prepared=prepared_preview is not None)
            if confirm:
                dialog = QDialog(self)
                dialog.setWindowTitle(tr('文字修正预览'))
                dialog.resize(640, 520)
                layout = QVBoxLayout(dialog)
                layout.setContentsMargins(20, 20, 20, 20)
                layout.setSpacing(12)
                label = QLabel(tr('保存时会移除所选旧文字并写入新文字。请核对字体和位置。'))
                label.setObjectName("hint")
                label.setWordWrap(True)
                layout.addWidget(label)

                card = QFrame()
                card.setObjectName("card")
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(12, 12, 12, 12)
                preview = QLabel()
                preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
                preview.setPixmap(QPixmap.fromImage(image).scaled(580, 500, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
                card_layout.addWidget(preview)
                layout.addWidget(card, 1)

                box = QDialogButtonBox(QDialogButtonBox.StandardButton.Apply | QDialogButtonBox.StandardButton.Cancel)
                apply_btn = box.button(QDialogButtonBox.StandardButton.Apply)
                apply_btn.setText(tr('应用修改'))
                apply_btn.setProperty("primary", True)
                box.button(QDialogButtonBox.StandardButton.Cancel).setText(tr('取消'))
                apply_btn.clicked.connect(dialog.accept)
                box.rejected.connect(dialog.reject)
                layout.addWidget(box)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return False
            if index >= len(self.host.ws.pages) or self.host.ws.pages[index] is not ref:
                raise ValueError("工作区已改变，请重新应用修改。")
            if not note_only:
                cached = perf_counter()
                reader_image = prepared_preview is None and not confirm
                if not reader_image:
                    metadata = store.cached_annotations(candidate)
                    reader_image = metadata is not None and not metadata['note_rects']
                # The next stroke evicts this revision. Keep its full-resolution
                # frame in memory without writing a temporary PNG on every stroke.
                self.host._cache_page_image(candidate.render_key, image, reader=reader_image,
                                            persist=edit.kind != 'mosaic')
                self.host.rendering.diagnostics.record("annotation_cache",
                    duration_ms=round((perf_counter() - cached) * 1000, 2))
            applied = perf_counter()
            self.host.ws.edit_page(index, edit, "马赛克" if edit.kind == "mosaic" else "文字修正" if edit.kind == "replace" else "修改批注", prepared=candidate)
            self.host.rendering.diagnostics.record("annotation_apply",
                duration_ms=round((perf_counter() - applied) * 1000, 2))
            refreshed = perf_counter()
            if note_only:
                # The undo stack already queues a reader refresh. Update the icon and hit tests now.
                if (old_note is None or old_note.get('note_marker_color')) and any(
                    item['id'] == edit.annotation_id and item.get('note_marker_color')
                    for item in summary['annotations']
                ):
                    self.host._reuse_note_page_image(index, ref.render_key, candidate.render_key)
                self.view.set_note_markers(index, summary['note_rects'])
                self._use_snapshot(candidate, index, summary)
            else:
                self.snapshot_key = None
                # edit_page queued this same refresh on the undo stack.
                self.host._undo_refresh_timer.stop()
                self.host.refresh()
                if edit.kind == "ink":
                    if index != self.host.ws.preview_index():
                        self.host._show_cached_visible_pages()
                    self.clear_overlay()
                self.ensure_snapshot(geometry_only=True)
            self.host.rendering.diagnostics.record("annotation_refresh",
                duration_ms=round((perf_counter() - refreshed) * 1000, 2))
            where = f"第 {index + 1} 页" if index != self.host.ws.preview_index() else ""
            self._set_feedback(f"{where}修改已应用；Ctrl+Z 撤销，Ctrl+S 保存。")
            return True
        except (ValueError, PdfError) as exc:
            if on_error:
                on_error(str(exc))
            else:
                QMessageBox.information(self, tr('本次操作未应用'), str(exc))
            return False

    def delete_annot(self, identifier: str, *, page_index=None, expected_ref=None):
        if identifier:
            self.commit(PageEdit('delete', annotation_id=identifier), expected_ref=expected_ref,
                        page_index=self.snapshot_index if page_index is None else page_index)

    def apply_style_to(self, identifier: str):
        annot = next((a for a in self.snapshot.get("annotations", ()) if a["id"] == identifier), None) if self.snapshot else None
        if annot and annot.get("kind") == 2:
            self.open_note_editor(identifier)
            return
        if annot and annot.get('arrow_style'):
            self.choose_arrow_style(annot)
            return
        if annot and annot.get("watermark"):
            self._set_feedback(tr('水印请在「工具 → 水印」中调整。'))
            return
        if identifier:
            self.commit(PageEdit("style", annotation_id=identifier,
                                 color=(self.color.redF(), self.color.greenF(), self.color.blueF()),
                                 width=self.width.value()), page_index=self.snapshot_index)

    def move_annot_to(self, identifier: str, canonical_pt, *, page_index=None, expected_ref=None, on_error=None):
        if identifier:
            return self.commit(PageEdit("move", points=(tuple(canonical_pt),), annotation_id=identifier),
                               page_index=self.snapshot_index if page_index is None else page_index,
                               expected_ref=expected_ref, on_error=on_error)

    def _begin_direct_move(self, pending):
        _, index, ref, generation, identifier, anchor = self._annotation_press
        self._annotation_press = None
        if (index >= len(self.host.ws.pages) or self.host.ws.pages[index] is not ref
                or self.view.layout_generation != generation):
            return
        # Artwork preparation can itself run an event loop. Keep any newer release.
        self._drag_preparation = pending
        try:
            started = self.start_move_annot(identifier, page_index=index, anchor=anchor)
        finally:
            self._drag_preparation = None
        if not started:
            return
        self._move_state['direct'] = True
        self.hover_bar.hide()
        if pending.get('cancelled') or self.view.layout_generation != generation:
            self.cancel_move_annot()
        elif 'drop' in pending:
            self.finish_move_annot(pending['drop'])
        elif QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            self.update_move_preview(self.view.mapToScene(pending['position']))
        else:
            self.cancel_move_annot()

    def start_move_annot(self, identifier: str, *, page_index=None, anchor=None):
        import pymupdf as p
        if self._move_committing:
            return False
        index = self.snapshot_index if page_index is None else page_index
        if index is None:
            index = self.host.ws.preview_index()
        if not self.host._allow_operation("annotate") or not self.ensure_snapshot(index, geometry_only=True):
            return False
        annot = next((a for a in self.snapshot["annotations"] if a["id"] == identifier), None)
        if not self.can_drag_annotation(annot):
            self._set_feedback("当前批注不支持移动。")
            return False
        self.cancel_move_annot()
        matrix = p.Matrix(self.snapshot["matrix"])
        rect = p.Rect(annot["rect"])
        page = self.view.page_rects[index]
        bounds = p.Rect(0, 0, page.width(), page.height()) * ~matrix
        if rect.width > bounds.width or rect.height > bounds.height:
            self._set_feedback("批注大于页面，无法在页内移动。")
            return False
        ref = self.host.ws.pages[index]
        layers = None
        if annot['kind'] in (2, 3):
            region = tuple(rect * matrix)
            scale = max(1, self.view.transform().m11() * self.view.devicePixelRatioF())
            try:
                layers = run_operation(self.host, tr('正在准备预览…'),
                    lambda progress: self.host.store.annotation_move_preview(ref, identifier, region, scale))
            except (PdfError, ValueError, RuntimeError) as exc:
                self._set_feedback(str(exc))
                return False
            if index >= len(self.host.ws.pages) or self.host.ws.pages[index] is not ref:
                return False
        self._move_state = dict(id=identifier, index=index, active_index=self.host.ws.preview_index(),
            ref=self.host.ws.pages[index], rect=rect, matrix=matrix, bounds=bounds,
            anchor=None if anchor is None else p.Point(anchor.x() - page.x(), anchor.y() - page.y()) * ~matrix,
            target=p.Point(rect.top_left), drag_mode=self.view.dragMode(),
            viewport_update_mode=self.view.viewportUpdateMode())
        self.view.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.MinimalViewportUpdate)
        self._move_preview = QGraphicsPathItem()
        self._move_preview.setZValue(5)
        initial_box = rect * matrix
        initial_path = QPainterPath()
        initial_path.addRect(QRectF(0, 0, initial_box.width, initial_box.height))
        self._move_preview.setPath(initial_path)
        components = annot.get("color", ())
        color = QColor.fromRgbF(*components) if len(components) == 3 else QColor("#0F766E")
        self._move_preview.setPen(QPen(color, max(.5, annot.get("width") or 1), Qt.PenStyle.DashLine))
        self._move_preview.setOpacity(.85)
        if annot["kind"] == 0:
            fill = QColor(color)
            fill.setAlpha(45)
            self._move_preview.setBrush(fill)
        self.view._scene.addItem(self._move_preview)
        if self.selection_border is not None:
            self.selection_border.hide()
            self.text_delete_button.hide()
        if layers:
            for key, (image, origin, factor) in zip(('backdrop', 'artwork'), layers):
                if self.view.reading_colors.enabled:
                    mapped = self.view.reading_colors.map_image(image.convertToFormat(QImage.Format.Format_RGB32))
                    if image.hasAlphaChannel():
                        mapped = mapped.convertToFormat(QImage.Format.Format_ARGB32)
                        mapped.setAlphaChannel(image.convertToFormat(QImage.Format.Format_Alpha8))
                    image = mapped
                item = self.view._scene.addPixmap(QPixmap.fromImage(image))
                item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
                item.setPos(page.topLeft() + QPointF(*origin))
                item.setScale(1 / factor)
                item.setZValue(4 if key == 'backdrop' else 5)
                self._move_state[key] = item
            self._move_state['artwork_origin'] = self._move_state['artwork'].pos()
        self.hover_bar._hide_timer.stop()
        self.view.setDragMode(QGraphicsView.DragMode.NoDrag)
        self._set_view_cursor(Qt.CursorShape.SizeAllCursor if anchor is not None else Qt.CursorShape.CrossCursor)
        self._set_feedback("拖动预览位置，松开鼠标放置；Esc 取消。" if anchor is not None else
                           "移动鼠标预览位置，点击放置；Esc 取消。")
        origin = rect.top_left * matrix
        self.update_move_preview(anchor if anchor is not None else QPointF(origin.x + page.x(), origin.y + page.y()))
        if anchor is None:
            self.view.setFocus()
        return self._move_state is not None

    def update_move_preview(self, point):
        import pymupdf as p
        state = self._move_state
        if not state:
            return None
        if (state["index"] >= len(self.host.ws.pages)
                or self.host.ws.pages[state["index"]] is not state["ref"]
                or self.host.ws.preview_index() != state["active_index"]):
            self.cancel_move_annot()
            return None
        page = self.view.page_rects[state["index"]]
        local = p.Point(point.x() - page.x(), point.y() - page.y()) * ~state["matrix"]
        rect = state["rect"]
        target = local if state["anchor"] is None else rect.top_left + local - state["anchor"]
        bounds = state["bounds"]
        target = p.Point(max(bounds.x0, min(bounds.x1 - rect.width, target.x)),
                         max(bounds.y0, min(bounds.y1 - rect.height, target.y)))
        state["target"] = target
        moved = p.Rect(target.x, target.y, target.x + rect.width, target.y + rect.height) * state["matrix"]
        self._move_preview.setPos(moved.x0 + page.x(), moved.y0 + page.y())
        original = rect.top_left * state["matrix"]
        destination = target * state["matrix"]
        if 'artwork' in state:
            state['artwork'].setPos(state['artwork_origin'] + QPointF(destination.x - original.x, destination.y - original.y))
        return self.view.mapFromScene(QPointF(destination.x + page.x(), destination.y + page.y())) - self.view.mapFromScene(
            QPointF(original.x + page.x(), original.y + page.y()))

    def finish_move_annot(self, point):
        self.update_move_preview(point)
        state = self._move_state
        if not state:
            return
        self._move_committing = True
        self.hover_bar.hide()
        try:
            if abs(state["target"] - state["rect"].top_left) < .01:
                self._set_feedback("位置未改变。")
            elif self.move_annot_to(state["id"], state["target"], page_index=state["index"], expected_ref=state["ref"]):
                if state.get('direct') and self.ensure_annotation_summary(state['index']):
                    item = next((item for item in self.snapshot['annotations'] if item['id'] == state['id']), None)
                    self.select_annotation(item, state['index'])
                self._set_feedback("批注已移动；Ctrl+Z 撤销，Ctrl+S 保存。")
        except Exception as exc:
            self._set_feedback(f"移动未完成，请检查当前页面：{exc}")
        finally:
            self._move_committing = False
            self.cancel_move_annot()

    def cancel_move_annot(self):
        self._annotation_press = None
        state = self._move_state
        self._move_state = None
        if self._move_preview is not None:
            self.view._scene.removeItem(self._move_preview)
            self._move_preview = None
        if state:
            if self.selection_border is not None:
                self.selection_border.show()
                self.position_selection()
            for key in ('backdrop', 'artwork'):
                if key in state:
                    self.view._scene.removeItem(state[key])
            if 'viewport_update_mode' in state:
                self.view.setViewportUpdateMode(state['viewport_update_mode'])
            self.view.setDragMode(state["drag_mode"])
            self._set_view_cursor(Qt.CursorShape.ArrowCursor)
            button = self.hover_bar.move_btn
            if button._dragging:
                button._drag_cancelled = True
            button._dragging = False
            button._drag_start_pos = None
            button.setDown(False)
            self.hover_bar.hide()

    def _move_view_changed(self):
        if self._move_state and self._move_state["anchor"] is not None and not self._move_committing:
            self.cancel_move_annot()
            self._set_feedback("视图已改变，移动已取消。")

    def delete(self):
        identifier = self.annotations.currentData()
        if identifier:
            self.delete_annot(identifier)

    def style(self):
        identifier = self.annotations.currentData()
        if identifier:
            self.apply_style_to(identifier)

    def note_text(self):
        identifier = self.annotations.currentData()
        if not identifier:
            return
        self.open_note_editor(identifier)
