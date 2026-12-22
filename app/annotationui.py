from html import escape
from itertools import groupby

from PyQt6.QtCore import QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import QLabel, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget

from app.i18n import tr
from app.icons import toolbar_icon
from app.progress import OperationThread
from app.themes import set_theme_style, theme_manager, ui_color


_ICON_ROLE = Qt.ItemDataRole.UserRole + 1
_ICON_SIZE = 16


class AnnotationPanel(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.setObjectName('sidebarAnnotationPanel')
        self.host = host
        self._pages = None
        self._loading_pages = None
        self._worker = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.message = QLabel()
        self.message.setObjectName('hint')
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)

        self.tree = QTreeWidget()
        self.tree.setObjectName('sidebarAnnotationList')
        self.tree.setAccessibleName(tr('批注'))
        self.tree.setColumnCount(1)
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(False)
        self.tree.setIndentation(0)
        self.tree.setItemsExpandable(False)
        self.tree.setIconSize(QSize(_ICON_SIZE, _ICON_SIZE))
        self.tree.setUniformRowHeights(True)
        self.tree.setWordWrap(False)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        set_theme_style(self, '''
            QWidget#sidebarAnnotationPanel { background: #FFFFFF; }
            QTreeWidget#sidebarAnnotationList {
                background: #FFFFFF; border: 0; border-radius: 0; padding: 0; color: #1E293B;
            }
            QTreeWidget#sidebarAnnotationList::item {
                height: 30px; padding: 0 7px; border-radius: 6px;
            }
            QTreeWidget#sidebarAnnotationList::item:hover { background: #F0F6F3; color: #1E293B; }
            QTreeWidget#sidebarAnnotationList::item:has-children:hover { background: transparent; }
            QTreeWidget#sidebarAnnotationList::item:selected {
                background: #DDF1EA; color: #134E4A; font-weight: normal;
            }
        ''')
        layout.addWidget(self.tree, 1)
        self.tree.itemClicked.connect(self._jump)
        self.tree.itemActivated.connect(self._jump)
        theme_manager().changed.connect(self._sync_row_style)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def hideEvent(self, event):
        if self._worker:
            self._worker.cancel_event.set()
        super().hideEvent(event)

    def refresh(self):
        pages = self.host.ws.pages
        if self.host._closing or not self.isVisible() or pages is self._pages or pages is self._loading_pages:
            return
        self._pages = None
        self.tree.clear()
        self.message.setText(tr('正在查找批注…') if pages else tr('请先打开 PDF'))
        self.message.show()
        if self._worker:
            self._worker.cancel_event.set()
        elif pages:
            self._loading_pages = pages
            self._worker = OperationThread(lambda progress, cancel:
                self.host.store.list_annotations(pages, progress, cancel), self, cancellable=True)
            self._worker.progress.connect(self._show_progress, Qt.ConnectionType.QueuedConnection)
            self._worker.finished.connect(self._finish_load, Qt.ConnectionType.QueuedConnection)
            self._worker.start()

    def _show_progress(self, current, total, message):
        if self._loading_pages is self.host.ws.pages:
            self.message.setText(f'{message} {current}/{total}')

    def _finish_load(self):
        worker, pages = self._worker, self._loading_pages
        self._worker = self._loading_pages = None
        worker.deleteLater()
        if self.host._closing:
            return
        if self.host.ws.pages is not pages or worker.cancel_event.is_set():
            self.refresh()
            return
        if worker.error:
            self.message.setText(tr('无法读取批注。'))
            return
        self._pages = pages
        if not worker.result:
            self.message.setText(tr('当前文档没有批注。'))
            return

        import pymupdf as p

        kinds = {
            p.PDF_ANNOT_TEXT: (tr('便签备注'), 'note-comment'),
            p.PDF_ANNOT_FREE_TEXT: (tr('文本'), 'review-text-box'),
            p.PDF_ANNOT_LINE: (tr('直线'), 'arrow-up-right'),
            p.PDF_ANNOT_SQUARE: (tr('矩形'), 'review-rectangle'),
            p.PDF_ANNOT_CIRCLE: (tr('椭圆'), 'review-ellipse'),
            p.PDF_ANNOT_POLYGON: (tr('多边形'), 'note-comment'),
            p.PDF_ANNOT_HIGHLIGHT: (tr('高亮'), 'highlighter'),
            p.PDF_ANNOT_UNDERLINE: (tr('下划线'), 'underline'),
            p.PDF_ANNOT_SQUIGGLY: (tr('波浪线'), 'underline'),
            p.PDF_ANNOT_STRIKE_OUT: (tr('删除线'), 'text-edit'),
            p.PDF_ANNOT_INK: (tr('画笔'), 'ink-pen'),
        }
        fallback = tr('批注'), 'note-comment'
        groups = []
        for number, entries in groupby(worker.result, key=lambda entry: entry.page_number):
            page = tr('第 {p0} 页', p0=number)
            group = QTreeWidgetItem([page])
            group.setFlags(Qt.ItemFlag.ItemIsEnabled)
            children = []
            for entry in entries:
                kind, icon = kinds.get(entry.kind, fallback)
                preview = ' '.join(entry.content.split())
                item = QTreeWidgetItem([preview or kind])
                item.setData(0, Qt.ItemDataRole.UserRole, entry)
                item.setData(0, _ICON_ROLE, icon)
                label = f'{kind} · {page}'
                item.setData(0, Qt.ItemDataRole.AccessibleTextRole, f'{label} · {preview}' if preview else label)
                detail = escape(entry.content.strip()).replace('\n', '<br>')
                item.setToolTip(0, f'<qt>{escape(label)}<br>{detail}</qt>' if detail else label)
                children.append(item)
            group.addChildren(children)
            groups.append(group)
        self.tree.addTopLevelItems(groups)
        self._sync_row_style()
        self.tree.expandAll()
        self.message.hide()

    def _sync_row_style(self):
        font = self.tree.font()
        font.setWeight(QFont.Weight.DemiBold)
        color = QColor(ui_color('muted'))
        icons = {}
        for index in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(index)
            group.setFont(0, font)
            group.setForeground(0, color)
            for row in range(group.childCount()):
                item = group.child(row)
                name = item.data(0, _ICON_ROLE)
                if name not in icons:
                    icons[name] = toolbar_icon(name, 'muted', _ICON_SIZE)
                item.setIcon(0, icons[name])

    def _jump(self, item, _column):
        if self._pages is not self.host.ws.pages:
            return
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is None:
            return
        self.host.go_to_page(entry.page_number)
        view = self.host.preview_view
        index = entry.page_number - 1
        if index < len(view.page_rects):
            page = view.page_rects[index]
            x0, y0, x1, y1 = entry.rect
            region = QRectF(x0, y0, x1 - x0, y1 - y0).translated(page.topLeft()) & page
            if not region.isEmpty():
                view.ensureVisible(region, 48, 72)

    def stop_loading(self):
        if self._worker:
            self._worker.cancel_event.set()
            self._worker.wait()
