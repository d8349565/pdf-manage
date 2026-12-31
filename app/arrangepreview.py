"""Selection actions and enlarged previews in the page organizer."""
from app.i18n import tr
from app.themes import set_theme_style, theme_manager
from PyQt6.QtCore import QEvent, QObject, QPoint, QSize, QTimer, Qt
from PyQt6.QtGui import QColor, QCursor, QPixmap
from PyQt6.QtWidgets import QApplication, QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QLabel, QMenu

from app.rendering import RenderSignals


class ArrangeSelectionBar(QFrame):
    """One toolbar follows the active selected page, even when rotation reflows the grid."""

    def __init__(self, host, view):
        super().__init__(view.viewport())
        self.host, self.view = host, view
        self.page_id = None
        self.hide()
        self.setObjectName('arrangeSelectionBar')
        set_theme_style(self, """
            QFrame#arrangeSelectionBar {
                background: #FFFFFF; border: 1px solid #D5E2DE; border-radius: 8px;
            }
            QToolButton {
                min-width: 28px; min-height: 26px; padding: 0; border: 1px solid transparent;
                border-radius: 5px; background: transparent;
            }
            QToolButton:hover { background: #E6F7F4; }
            QToolButton:pressed { background: #CCFBF1; }
            QToolButton:focus { border-color: #0F766E; }
            QToolButton[danger="true"]:hover { background: #FEF2F2; }
            QFrame#divider { background: #D5E2DE; border: none; }
        """)
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(8)
        shadow.setOffset(0, 2)
        shadow.setColor(QColor(0, 0, 0, 38))
        self.setGraphicsEffect(shadow)
        row = QHBoxLayout(self)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(2)
        left, right = host.page_rotate_actions
        for icon, tip, action, slot in (
            ('page-rotate-left', left.text(), left, left.trigger),
            ('page-rotate-right', right.text(), right, right.trigger),
            ('extract-pages', tr('提取所选页'), host.extract_action, host.extract_selected),
            ('cut-pages', tr('提取并删除页面'), host.extract_action, host.extract_and_delete_selected),
            ('delete-page', host.delete_action.text(), host.delete_action, host.delete_action.trigger),
        ):
            if icon in ('extract-pages', 'delete-page'):
                divider = QFrame(self)
                divider.setObjectName('divider')
                divider.setFixedSize(1, 16)
                row.addWidget(divider)
            button = host._icon_btn(icon, tip, slot, danger=icon == 'delete-page')
            button.setFixedSize(30, 28)
            button.setIconSize(QSize(18, 18))
            if icon == 'cut-pages':
                def sync_cut(*_, target=button):
                    target.setEnabled(host.extract_action.isEnabled() and host.delete_action.isEnabled())
                host.extract_action.enabledChanged.connect(sync_cut)
                host.delete_action.enabledChanged.connect(sync_cut)
                sync_cut()
            else:
                button.setEnabled(action.isEnabled())
                action.enabledChanged.connect(button.setEnabled)
            row.addWidget(button)

        # Reserve the same space in every row so selecting a page never moves the next row.
        self.adjustSize()
        view.itemDelegate().footer_height = self.height() + 1
        self.relayout = QTimer(self)
        self.relayout.setSingleShot(True)
        self.relayout.timeout.connect(self.reposition)
        self.reveal = False
        view.clicked.connect(self.show_for_selection)
        view.box_selection_updated.connect(self.show_for_selection)
        view.model().modelReset.connect(self.grid_changed)
        view.model().layoutChanged.connect(self.grid_changed)
        view.selectionModel().selectionChanged.connect(self.schedule)
        view.selectionModel().currentChanged.connect(self.schedule)
        view.verticalScrollBar().valueChanged.connect(self.schedule)
        view.horizontalScrollBar().valueChanged.connect(self.schedule)
        theme_manager().changed.connect(self.schedule)

    def dismiss(self):
        self.page_id = None
        self.reveal = False
        self.hide()

    def show_for_selection(self):
        ws = self.host.ws
        row = ws.selected_index
        if row not in ws.selected:
            self.dismiss()
            return
        # 框选时跟随当前页，松手后再滚动，避免拖动中的选区移位。
        dragging = self.view.state() == self.view.State.DragSelectingState
        page_id = ws.pages[row].page_id
        if dragging and page_id == self.page_id:
            return
        self.page_id = page_id
        self.reveal = not dragging
        self.reposition()

    def grid_changed(self, *_):
        self.reveal = self.isVisible()
        self.schedule()

    def schedule(self, *_):
        if self.page_id is not None:
            self.relayout.start(0)

    def reposition(self):
        ws = self.host.ws
        row = ws.selected_index
        if (self.page_id is None or row not in ws.selected or not self.view.isVisible()
                or ws.pages[row].page_id != self.page_id):
            self.dismiss()
            return
        index = self.view.model().index(row)
        bounds = self.parentWidget().rect()
        if self.reveal:
            self.reveal = False
            self.view.scrollTo(index)
            # QListView aligns an oversized thumbnail to the top, leaving its actions offscreen.
            overflow = self.view.visualRect(index).bottom() - bounds.bottom()
            if overflow > 0:
                scroll = self.view.verticalScrollBar()
                scroll.setValue(scroll.value() + overflow + 5)
        rect = self.view.visualRect(index)
        self.adjustSize()
        y = rect.bottom() + 1 - self.height()
        if not bounds.intersects(rect) or y < 0 or rect.bottom() > bounds.bottom():
            self.hide()
            return
        x = max(5, min(rect.center().x() - self.width() // 2, bounds.width() - self.width() - 5))
        self.move(x, y)
        self.show()
        self.raise_()


class ArrangePreview(QObject):
    def __init__(self, host, view):
        super().__init__(host)
        self.host, self.view = host, view
        self.selection_bar = ArrangeSelectionBar(host, view)
        self.key = None
        self.pinned = False
        self.alt = False
        self.popup = QLabel(host, Qt.WindowType.ToolTip | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.popup.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.popup.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        set_theme_style(self.popup, "background: white; border: 1px solid #94A3B8; padding: 6px;")
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(140)
        self.timer.timeout.connect(self.show_hover)
        self.signals = RenderSignals()
        self.signals.done.connect(self.rendered)
        view.setMouseTracking(True)
        view.viewport().setMouseTracking(True)
        view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        view.customContextMenuRequested.connect(self.context_menu)
        self._global_filter = False
        view.installEventFilter(self)
        view.viewport().installEventFilter(self)
        if view.isVisible():
            self._set_global_filter(True)
        view.verticalScrollBar().valueChanged.connect(self.hide)
        view.horizontalScrollBar().valueChanged.connect(self.hide)

    def _set_global_filter(self, active):
        if self._global_filter == active:
            return
        app = QApplication.instance()
        if app is None:
            self._global_filter = False
            return
        if active:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
        self._global_filter = active

    def shutdown(self):
        self.hide()
        self._set_global_filter(False)
        for target in (self.view, self.view.viewport()):
            try:
                target.removeEventFilter(self)
            except RuntimeError:
                pass

    def hide(self, *_):
        self.timer.stop()
        self.key = None
        self.pinned = False
        self.popup.hide()
        self.host.rendering.prune()

    def show_hover(self):
        if self.alt and self.view.isVisible() and not QApplication.mouseButtons():
            point = self.view.viewport().mapFromGlobal(QCursor.pos())
            self.show(self.view.indexAt(point))

    def show(self, index, pinned=False):
        if not index.isValid() or not 0 <= index.row() < len(self.host.ws.pages):
            self.hide()
            return
        ref = self.host.ws.pages[index.row()]
        key = (ref.render_key, index.row(), pinned)
        if self.key == key:
            return
        self.key, self.pinned = key, pinned
        screen = self.view.screen().availableGeometry()
        width, height = self.host.store.page_size(ref)
        scale = min(640 / max(width, 1), (screen.height() - 100) / max(height, 1),
                    (screen.width() - 40) / max(width, 1))
        self.image_size = QSize(max(1, int(width * scale)), max(1, int(height * scale)))
        self.popup.setFixedSize(self.image_size + QSize(14, 14))
        self.popup.clear()
        self.popup.setText(tr('正在生成清晰预览…'))
        anchor = self.view.viewport().mapToGlobal(self.view.visualRect(index).topRight()) + QPoint(12, 0)
        x = min(max(screen.left(), anchor.x()), screen.right() - self.popup.width() + 1)
        y = min(max(screen.top(), anchor.y()), screen.bottom() - self.popup.height() + 1)
        self.popup.move(x, y)
        self.popup.show()
        generation = self.host.rendering.generation
        def stale():
            return (self.key != key or not self.view.isVisible()
                    or self.host.rendering.generation != generation
                    or index.row() >= len(self.host.ws.pages)
                    or self.host.ws.pages[index.row()] is not ref)
        pixels = min(1600, max(200, int(self.image_size.width() * self.view.devicePixelRatioF())))
        self.host.rendering.request(ref, pixels, key, self.signals, stale, 50)

    def rendered(self, key, result):
        if self.key != key:
            return
        if result.cancelled:
            self.hide()
        elif result.value is None or result.error:
            self.popup.setText(tr('预览未完成，请重试'))
        else:
            ratio = self.view.devicePixelRatioF()
            pixmap = QPixmap.fromImage(result.value).scaled(
                self.image_size * ratio, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation)
            pixmap.setDevicePixelRatio(ratio)
            self.popup.setPixmap(pixmap)

    def context_menu(self, point):
        index = self.view.indexAt(point)
        if not index.isValid():
            index = self.view.currentIndex()
        menu = QMenu(self.view)
        preview = menu.addAction(tr('放大预览（Esc 关闭）')) if index.isValid() else None
        self.view.add_page_paste_action(menu, point)
        chosen = menu.exec(self.view.viewport().mapToGlobal(point))
        menu.deleteLater()
        if chosen is preview and preview is not None:
            self.show(index, pinned=True)

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self.view:
            if kind == QEvent.Type.Show:
                self._set_global_filter(True)
            elif kind == QEvent.Type.Hide:
                self._set_global_filter(False)
                self.alt = False
                if self.key is not None:
                    self.hide()
                return False
        if watched is self.view.viewport():
            if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.Hide):
                self.selection_bar.dismiss()
            elif kind == QEvent.Type.Resize:
                self.selection_bar.grid_changed()
        if kind == QEvent.Type.ApplicationDeactivate:
            self.alt = False
            self.hide()
        if not self.view.isVisible() or QApplication.activeModalWidget() is not None:
            self.alt = False
            if self.key is not None:
                self.hide()
            return False
        if kind == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Alt:
                point = self.view.viewport().mapFromGlobal(QCursor.pos())
                if self.view.indexAt(point).isValid():
                    self.alt = True
                    self.timer.start()
                    return True
            elif event.key() == Qt.Key.Key_Escape and self.key is not None:
                self.hide()
                return True
        elif kind == QEvent.Type.KeyRelease and event.key() == Qt.Key.Key_Alt:
            claimed = self.alt
            self.alt = False
            if not self.pinned:
                self.hide()
            return claimed
        elif kind == QEvent.Type.MouseButtonPress:
            self.hide()
        elif watched is self.view.viewport():
            if kind == QEvent.Type.MouseMove and not self.pinned:
                if event.buttons():
                    self.hide()
                elif event.modifiers() & Qt.KeyboardModifier.AltModifier:
                    self.alt = True
                    self.timer.start()
                else:
                    self.hide()
            elif kind in (QEvent.Type.Leave, QEvent.Type.Hide) and not self.pinned:
                self.hide()
        return False
