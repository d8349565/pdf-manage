"""Reader sidebar overlay and reversible full-screen presentation."""
from app.i18n import tr, mark_text
from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, QPropertyAnimation, QEasingCurve, QSize, QTimer, Qt
from PyQt6.QtGui import QAction, QCursor, QIcon, QRegion
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QSplitterHandle, QStyle, QStyleOptionTab, QStylePainter, QTabBar,
    QToolButton, QWidget,
)

from app.icons import toolbar_icon
from app.themes import set_theme_style, theme_manager


class SidebarModeBar(QTabBar):
    def __init__(self):
        super().__init__()
        self.setObjectName('readerSidebarModes')
        self.setAccessibleName(tr('侧栏视图'))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setDrawBase(False)
        self.setExpanding(False)
        self.setUsesScrollButtons(False)
        self.setFixedHeight(32)
        self.setIconSize(QSize(18, 18))
        for label, icon in (
            (tr('页面缩略图'), 'layout-grid'),
            (tr('大纲书签'), 'bookmark'),
            (tr('附件'), 'paperclip'),
            (tr('批注'), 'note-comment'),
        ):
            index = self.addTab('')
            self.setTabToolTip(index, label)
            self.setAccessibleTabName(index, label)
            self.setTabData(index, icon)
        set_theme_style(self, '''
            QTabBar#readerSidebarModes { background: transparent; }
            QTabBar#readerSidebarModes::tab {
                width: 30px; height: 30px; padding: 0;
                border: 1px solid transparent; border-radius: 6px; background: transparent;
            }
            QTabBar#readerSidebarModes::tab:hover { background: #F0F6F3; }
            QTabBar#readerSidebarModes::tab:selected { background: #CCFBF1; }
            QTabBar#readerSidebarModes::tab:selected:focus { border-color: #0F766E; }
        ''')
        theme_manager().changed.connect(self._sync_icons)
        self._sync_icons()

    def tabSizeHint(self, index):
        # 侧栏只有图标，点击区域始终是与栏高相同的正方形。
        return QSize(self.height(), self.height())

    def _sync_icons(self):
        for index in range(self.count()):
            self.setTabIcon(index, toolbar_icon(self.tabData(index), 'text', self.iconSize().width()))

    def paintEvent(self, event):
        # Qt's standard tab label reserves space for text after the icon.
        painter = QStylePainter(self)
        for index in range(self.count()):
            option = QStyleOptionTab()
            self.initStyleOption(option, index)
            painter.drawControl(QStyle.ControlElement.CE_TabBarTabShape, option)
            mode = QIcon.Mode.Normal if self.isTabEnabled(index) else QIcon.Mode.Disabled
            icon_rect = QRect(QPoint(), self.iconSize())
            icon_rect.moveCenter(option.rect.center())
            option.icon.paint(painter, icon_rect, Qt.AlignmentFlag.AlignCenter, mode)


class _FullscreenBar(QFrame):
    """Observe the fullscreen window's top edge without putting a hit target over the PDF."""

    def __init__(self, control):
        super().__init__(control.host)
        self.control = control
        self.host = control.host
        self._window = None
        self._shown = False
        self._keyboard_focus = False
        self.hide()
        self.hint = QLabel(tr('按 Esc 退出全屏，鼠标移至顶部显示工具栏'), self.host)
        self.hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hint.hide()
        set_theme_style(self.hint, '''
            QLabel { background: #FFFFFF; color: #334155; border: 1px solid #D7E3DF;
                     border-radius: 6px; padding: 5px 10px; font-size: 12px; }
        ''')
        self.reveal_timer = QTimer(self, singleShot=True, interval=150)
        self.reveal_timer.timeout.connect(self._reveal)
        self.hide_timer = QTimer(self, singleShot=True)
        self.hide_timer.timeout.connect(self._hide_if_away)
        self.slide = QPropertyAnimation(self, b'pos', self)
        self.slide.finished.connect(self._finish_slide)

    def sync(self, enabled):
        window = self.host.windowHandle() if enabled else None
        if self._window is window:
            return
        if self._window is not None:
            self._window.removeEventFilter(self)
            self._dismiss()
        self._window = window
        if window is not None:
            window.installEventFilter(self)
            self._shown = True
            self.reposition()
            self.show()
            self.hint.show()
            self.hide_timer.start(2000)

    def _dismiss(self):
        self.reveal_timer.stop()
        self.hide_timer.stop()
        self.slide.stop()
        self._shown = self._keyboard_focus = False
        self.hint.hide()
        self.hide()

    def reposition(self):
        if self._window is None:
            return
        self.adjustSize()
        self.hint.adjustSize()
        if self.slide.state() == QPropertyAnimation.State.Running:
            self.slide.stop()
            self._finish_slide()
        self.move((self.host.width() - self.width()) // 2, 8)
        self.hint.move((self.host.width() - self.hint.width()) // 2, self.height() + 14)
        self.raise_()
        self.hint.raise_()

    def _move_bar(self, shown):
        self.slide.stop()
        self._shown = shown
        if shown and self.isHidden():
            self.move(self.x(), -self.height())
            self.show()
            self.raise_()
        target = QPoint(self.x(), 8 if shown else -self.height())
        duration = min(150, self.control._animation_duration())
        if duration <= 0 or self.pos() == target:
            self.move(target)
            self._finish_slide()
            return
        self.slide.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.slide.setDuration(max(1, round(duration * abs(self.y() - target.y()) / (self.height() + 8))))
        self.slide.setStartValue(self.pos())
        self.slide.setEndValue(target)
        self.slide.start()

    def _finish_slide(self):
        if not self._shown:
            self.hide()

    def _at_edge(self, pos):
        return 0 <= pos.y() < 6 and 0 <= pos.x() < self.host.width()

    def _near(self, pos):
        # Keep the path from the screen edge to the buttons open, including the top gap.
        return self._at_edge(pos) or QRect(self.x() - 6, 0, self.width() + 12, self.height() + 14).contains(pos)

    def _busy(self):
        return (self.control._page_dragging or QApplication.activePopupWidget()
                or QApplication.activeModalWidget() or getattr(self.host, '_task_dialog', None)
                or self.host.reader_interaction.busy_gesture())

    def _reveal(self):
        if (self._window is not None and self.host.isActiveWindow() and not self._busy()
                and self._at_edge(self.host.mapFromGlobal(QCursor.pos()))):
            self._move_bar(True)

    def _hide_if_away(self):
        self.hint.hide()
        if self._keyboard_focus or self._near(self.host.mapFromGlobal(QCursor.pos())):
            return
        self._move_bar(False)

    def _pointer(self, pos):
        if self._shown:
            if not self.hint.isHidden() or self._keyboard_focus:
                return
            if self._near(pos):
                self.hide_timer.stop()
            elif not self.hide_timer.isActive():
                self.hide_timer.start(800)
        elif not self.isHidden() and self._near(pos) and not self._busy():
            # Reverse an in-flight dismissal if the pointer comes straight back.
            self._move_bar(True)
        elif not self._at_edge(pos) or self._busy():
            self.reveal_timer.stop()
        elif not self.reveal_timer.isActive():
            self.reveal_timer.start()

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self._window:
            if kind == QEvent.Type.MouseMove and event.buttons() and not self._shown:
                self.reveal_timer.stop()
            elif kind in (QEvent.Type.MouseMove, QEvent.Type.Enter):
                self._pointer(event.position().toPoint())
            elif kind == QEvent.Type.MouseButtonPress:
                self.reveal_timer.stop()
                self._keyboard_focus = False
            elif kind == QEvent.Type.Leave:
                self._pointer(QPoint(-1, -1))
            elif kind == QEvent.Type.WindowDeactivate:
                self._dismiss()
            elif kind == QEvent.Type.Resize:
                self.reposition()
        elif self._window is not None and kind in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self._keyboard_focus = (kind == QEvent.Type.FocusIn and event.reason() in
                                    (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason))
            if self._shown:
                self._pointer(self.host.mapFromGlobal(QCursor.pos()))
        return False


class ImmersiveReading(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self._active = False
        self.panel = host.left_panel
        self.surface = host.preview_stack
        self.expanded = False
        self.fullscreen = False
        self.borderless = False
        self._borderless_chrome = []
        self._keyboard_reveal = False
        self._syncing_visibility = False
        self._page_dragging = False
        self._document = None
        self._saved_chrome = []
        try:
            self._preferred_width = max(0, host._window_settings.value('reading/sidebarWidth', 0, type=int))
        except (TypeError, ValueError):
            self._preferred_width = 0
        self._resizing = False
        self._global_filter = False
        self._split_handle = None
        host.reader_split.setOpaqueResize(True)
        host.reader_split.splitterMoved.connect(self._remember_width)
        self.overlay = QWidget(self.surface)
        self.overlay.hide()
        self.edge = QToolButton(self.surface)
        self.edge.setObjectName('readerSidebarHandle')
        self.edge.setAccessibleName(tr('展开页面与大纲侧栏'))
        self.edge.setToolTip(host.shortcut_manager.hint('view.pages', tr('页面与大纲侧栏')))
        self.edge.setFixedSize(28, 42)
        self.edge.setIconSize(QSize(16, 16))
        self.edge.setCursor(Qt.CursorShape.PointingHandCursor)
        set_theme_style(self.edge, '''
            QToolButton#readerSidebarHandle {
                min-width: 0; min-height: 0; padding: 0;
                background: #FFFFFF; color: #134E4A;
                border: 1px solid #D7E3DF; border-left: none;
                border-top-left-radius: 0; border-bottom-left-radius: 0;
                border-top-right-radius: 8px; border-bottom-right-radius: 8px;
            }
            QToolButton#readerSidebarHandle:hover { background: #F0FDFA; border-color: #99B2AC; }
            QToolButton#readerSidebarHandle:pressed { background: #CCFBF1; }
            QToolButton#readerSidebarHandle:focus { border-color: #0F766E; }
        ''')
        self.edge.clicked.connect(lambda: self._toggle())
        self.auto_action = QAction(tr('侧栏自动隐藏'), host)
        self.auto_action.setCheckable(True)
        self.auto_action.setChecked(True)
        self.auto_action.setToolTip(tr('触碰左侧边缘展开；取消勾选可固定侧栏，下次打开沿用选择'))
        self.auto_action.toggled.connect(self._change_auto)
        header = QFrame(self.panel)
        header.setObjectName('readerSidebarHeader')
        set_theme_style(header, '''
            QFrame#readerSidebarHeader { background: transparent; border: 0; border-bottom: 1px solid #E2EEEC; }
        ''')
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 8)
        header_layout.setSpacing(6)
        header_layout.addWidget(host.sidebar_mode)
        header_layout.addStretch(1)
        self.pin = QToolButton(header)
        self.pin.setObjectName('readerSidebarPin')
        self.pin.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.pin.setIconSize(host.sidebar_mode.iconSize())
        self.pin.setCheckable(True)
        size = host.sidebar_mode.height()
        self.pin.setFixedSize(size, size)
        self.pin.setAccessibleName(tr('固定'))
        self.pin.setCursor(Qt.CursorShape.PointingHandCursor)
        set_theme_style(self.pin, '''
            QToolButton#readerSidebarPin {
                min-width: 30px; min-height: 30px; padding: 0; border-radius: 6px;
                background: transparent; border: 1px solid transparent;
            }
            QToolButton#readerSidebarPin:hover { background: #F0FDFA; border-color: #D7E3DF; }
            QToolButton#readerSidebarPin:checked { background: #F0F6F3; border-color: #D7E3DF; }
            QToolButton#readerSidebarPin:checked:hover { border-color: #99B2AC; }
            QToolButton#readerSidebarPin:focus { border-color: #0F766E; }
        ''')
        self.pin.toggled.connect(lambda fixed: self.auto_action.setChecked(not fixed))
        header_layout.addWidget(self.pin)
        self.panel.layout().insertWidget(0, header)
        self.fullscreen_action = QAction(tr('全屏阅读'), host)
        self.fullscreen_action.setCheckable(True)
        self.fullscreen_action.toggled.connect(self.set_fullscreen)
        host.addAction(self.fullscreen_action)
        self.borderless_action = QAction(tr('无边框模式'), host)
        self.borderless_action.setCheckable(True)
        self.borderless_action.setToolTip(tr('只显示页面，页面外背景跟随纸面颜色；按 Esc 退出'))
        self.borderless_action.toggled.connect(self.set_borderless)
        host.addAction(self.borderless_action)
        self.fullscreen_bar = _FullscreenBar(self)
        self.fullscreen_bar.setObjectName('fullscreenReaderBar')
        set_theme_style(self.fullscreen_bar, '''
            QFrame#fullscreenReaderBar {
                background: #FFFFFF; border: 1px solid #D7E3DF; border-radius: 8px;
            }
            QFrame#fullscreenDivider { background: #D7E3DF; border: none; }
            QToolButton#exitFullscreen { min-width: 26px; min-height: 26px; padding: 0; border-radius: 6px; }
        ''')
        row = QHBoxLayout(self.fullscreen_bar)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(4)
        self.layout_strip = host._make_reading_layout_strip(self.fullscreen_bar)
        row.addWidget(self.layout_strip)
        self.fullscreen_divider = QFrame(self.fullscreen_bar)
        self.fullscreen_divider.setObjectName('fullscreenDivider')
        self.fullscreen_divider.setFixedSize(1, 16)
        row.addWidget(self.fullscreen_divider)
        self.exit_button = QToolButton(self.fullscreen_bar)
        self.exit_button.setObjectName('exitFullscreen')
        self.exit_button.setFixedSize(28, 28)
        self.exit_button.setIcon(toolbar_icon('exit-fullscreen', '#526B63', 18))
        self.exit_button.setIconSize(QSize(18, 18))
        self.exit_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.exit_button.setAccessibleName(tr('退出全屏阅读'))
        self.exit_button.clicked.connect(lambda: self.fullscreen_action.setChecked(False))
        row.addWidget(self.exit_button)
        for button in self.fullscreen_bar.findChildren(QToolButton):
            button.installEventFilter(self.fullscreen_bar)
        self.animation = QPropertyAnimation(self.panel, b'pos', self)
        self.animation.valueChanged.connect(self._sync_edge)
        self.animation.finished.connect(self._finished)
        self.reveal_timer = QTimer(self)
        self.reveal_timer.setSingleShot(True)
        self.reveal_timer.setInterval(80)
        self.reveal_timer.timeout.connect(self.reveal)
        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.setInterval(450)
        self.hide_timer.timeout.connect(self._hide_if_away)
        self._active = True
        self.edge.installEventFilter(self)
        self.surface.installEventFilter(self)
        self.panel.installEventFilter(self)
        host.installEventFilter(self)
        host.stack.currentChanged.connect(self.sync)
        host.act_pages.toggled.connect(self.request_visible)
        self._change_auto(True)
        # Only explicit choices persist; full-screen temporarily changes this action.
        self.auto_action.triggered.connect(self._remember_auto)
        self.pin.clicked.connect(lambda fixed: self._remember_auto(not fixed))

    def _remember_auto(self, enabled):
        if self.fullscreen:
            self._auto = enabled
            self._pages_visible = not enabled
        self.host._window_settings.setValue('reading/sidebarAutoHide', enabled)
        self.host._window_settings.sync()

    def _remember_width(self, _position, index):
        if self._resizing or index != 1 or self.host.reader_split.widget(0) is not self.panel:
            return
        width = self.host.reader_split.sizes()[0]
        if self.panel.isVisible() and width > 0:
            self._preferred_width = width
            self.host._window_settings.setValue('reading/sidebarWidth', width)
            if self.host.left_view.isVisible() and self.host._sidebar_thumb_w:
                self.host._window_settings.setValue('reading/sidebarThumbWidth', self.host._sidebar_thumb_w)

    def _sync_global_filter(self):
        need = self._active and (self.expanded or self._resizing)
        if self._global_filter == need:
            return
        app = QApplication.instance()
        if app is None:
            self._global_filter = False
            return
        if need:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
        self._global_filter = need

    def _sync_split_handle(self):
        split = self.host.reader_split
        handle = split.handle(1) if split.count() > 1 and split.widget(0) is self.panel else None
        if handle is self._split_handle:
            return
        if self._split_handle is not None:
            try:
                self._split_handle.removeEventFilter(self)
            except RuntimeError:
                pass
        self._split_handle = handle
        if handle is not None:
            handle.installEventFilter(self)

    def _finish_resize(self):
        self._resizing = False
        self._sync_global_filter()
        self._remember_width(0, 1)
        self.host.left_view.finish_sidebar_resize()
        if self.host._preview_timer.isActive():
            self.host._preview_timer.stop()
            QTimer.singleShot(0, self.host._update_preview)

    def reset_width(self):
        self.host._window_settings.remove('reading/sidebarWidth')
        self._preferred_width = 0
        self._position()

    def _change_auto(self, enabled):
        self.animation.stop()
        self.reveal_timer.stop()
        self.hide_timer.stop()
        self.expanded = False
        self._keyboard_reveal = False
        self.overlay.hide()
        self.pin.blockSignals(True)
        self.pin.setChecked(not enabled)
        self.pin.blockSignals(False)
        icon, color = ('pinned', 'muted') if enabled else ('pinned-filled', 'accent')
        self.pin.setIcon(toolbar_icon(icon, color, self.pin.iconSize().width()))
        self.pin.setToolTip(tr('取消固定，回到正文后自动收起；下次打开沿用选择') if not enabled
                            else tr('固定侧栏，阅读时保持展开；下次打开沿用选择'))
        if enabled:
            self.panel.setParent(self.overlay)
            self._position()
        else:
            split = self.host.reader_split
            sizes = split.sizes()
            sizes[0] = max(1, sizes[0])  # Keep the reading area open during startup layout.
            split.insertWidget(0, self.panel)
            split.setSizes([self._preferred_width or self.overlay.width(), *sizes])
            self.host.act_pages.setChecked(True)
        self._sync_split_handle()
        self._sync_global_filter()
        self.sync()
        self._sync_pages_action()
        self.host._thumb_timer.start(0)

    def _available(self):
        return (bool(self.host.ws.pages) or self._page_dragging) and self.host.stack.currentIndex() == 0

    def begin_page_drag(self):
        self._page_dragging = True
        self.reveal()
        self.hide_timer.stop()

    def end_page_drag(self):
        self._page_dragging = False
        if not self._active:
            return
        self.sync()
        if self.auto_action.isChecked() and self.expanded:
            self.hide_timer.start()

    def sync(self, *_):
        if not self._active or self._syncing_visibility:
            return
        available = self._available()
        self.borderless_action.setEnabled(bool(self.host.ws.pages))
        if self.borderless:
            if not self.host.ws.pages:
                self.set_borderless(False)
                return
            self.overlay.hide()
            self.panel.hide()
            self.edge.hide()
            self.fullscreen_bar.sync(False)
            for widget, _ in self._borderless_chrome:
                widget.hide()
            translation = getattr(self.host, '_translation', None)
            if translation is not None:
                translation.mini_bar.hide()
                translation.set_panel_visible(self.host.act_translation.isChecked())
            return
        document = (id(self.host.ws.pages), self.host.ws.path)
        if document != self._document or not available:
            self.collapse(animate=False)
            self._document = document
        auto = self.auto_action.isChecked()
        self.edge.setVisible(available and auto)
        if not auto:
            self.panel.setVisible(available and self.host.act_pages.isChecked())
        self.layout_strip.setVisible(available)
        self.fullscreen_divider.setVisible(available)
        self.fullscreen_bar.sync(self.fullscreen and self.host.isFullScreen())
        if self.fullscreen:
            for widget, _ in self._saved_chrome:
                widget.hide()
        translation = getattr(self.host, '_translation', None)
        if translation is not None:
            if self.fullscreen:
                translation.mini_bar.hide()
            translation.set_panel_visible(self.host.act_translation.isChecked())
        self._position()
        self._edge_icon()

    def request_visible(self, on):
        if self._syncing_visibility or self.borderless:
            return
        if self.auto_action.isChecked():
            self.reveal(keyboard=True) if on else self.collapse()
        else:
            self.sync()

    def _sync_pages_action(self):
        if not self.auto_action.isChecked() or self.host.act_pages.isChecked() == self.expanded:
            return
        self._syncing_visibility = True
        try:
            self.host.act_pages.setChecked(self.expanded)
        finally:
            self._syncing_visibility = False

    def _position(self):
        if self.fullscreen:
            self.fullscreen_bar.reposition()
        if self.auto_action.isChecked():
            minimum = max(180, self.panel.minimumSizeHint().width())
            width = max(minimum, min(self._preferred_width or 300, self.surface.width() - 48))
            changed = self.overlay.width() != width or self.overlay.height() != self.surface.height()
            running = self.animation.state() == QPropertyAnimation.State.Running
            progress = 1 + self.panel.x() / max(1, self.overlay.width())
            self.overlay.setGeometry(0, 0, width, self.surface.height())
            self.panel.resize(self.overlay.size())
            if changed and running:
                self.animation.stop()
                self.panel.move(round((progress - 1) * width), 0)
                self._move(True)
            elif not running:
                self.panel.move(0 if self.expanded else -width, 0)
        self._sync_edge()

    def _sync_edge(self, *_):
        x = max(0, self.panel.x() + self.panel.width()) if self.auto_action.isChecked() and self.overlay.isVisible() else 0
        self.edge.move(x, max(0, (self.surface.height() - self.edge.height()) // 2))
        self.edge.raise_()
        if self.auto_action.isChecked():
            visible = self.panel.geometry().intersected(self.overlay.rect())
            mask = QRegion(visible) if not visible.isEmpty() else QRegion(0, 0, 1, max(1, self.overlay.height()))
            self.overlay.setMask(mask)

    def _edge_icon(self):
        self.edge.setIcon(toolbar_icon('chevron-left' if self.expanded else 'panel-left', size=16))
        self.edge.setAccessibleName(tr('收起页面与大纲侧栏') if self.expanded else tr('展开页面与大纲侧栏'))
        self.sync_shortcut_hints()

    def sync_shortcut_hints(self):
        manager = self.host.shortcut_manager
        self.edge.setToolTip(manager.hint('view.pages', tr('收起侧栏') if self.expanded else tr('页面与大纲侧栏')))
        self.exit_button.setToolTip(manager.hint('view.fullscreen', tr('退出全屏')))

    def _toggle(self, *, keyboard=False):
        self.collapse() if self.expanded else self.reveal(keyboard=keyboard)

    def _animation_duration(self):
        duration = QApplication.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration)
        # Respect the Windows system animation preference as well as Qt's style.
        if duration > 0:
            import sys
            if sys.platform == 'win32':
                import ctypes
                enabled = ctypes.c_int(1)
                if ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0) and not enabled.value:
                    duration = 0
        return duration

    def _move(self, animate):
        self.animation.stop()
        target = QPoint(0 if self.expanded else -self.overlay.width(), 0)
        duration = self._animation_duration()
        self._edge_icon()
        if animate and duration > 0 and self.panel.pos() != target:
            distance = abs(self.panel.x() - target.x()) / max(1, self.overlay.width())
            self.animation.setEasingCurve(QEasingCurve.Type.OutQuart if self.expanded else QEasingCurve.Type.OutCubic)
            self.animation.setDuration(max(1, int(min(220 if self.expanded else 150, duration) * distance)))
            self.animation.setStartValue(self.panel.pos())
            self.animation.setEndValue(target)
            self.animation.start()
        else:
            self.panel.move(target)
            self._sync_edge()
            self._finished()

    def reveal(self, *, keyboard=False):
        if not self._active or not self._available() or self.borderless:
            return
        if not self.auto_action.isChecked():
            self.host.act_pages.setChecked(True)
            return
        self.hide_timer.stop()
        self.reveal_timer.stop()
        self._keyboard_reveal |= keyboard
        if not self.expanded:
            self._position()
            self.expanded = True
            self._sync_global_filter()
            # A hidden panel starts outside its clipping container.
            if self.overlay.isHidden():
                self.panel.move(-self.overlay.width(), 0)
            self.overlay.show()
            self.panel.show()
            self.overlay.raise_()
            self.panel.layout().activate()
            self.host.sidebar_stack.layout().activate()
            self.host._fit_thumbs()
            self._move(True)
            self._sync_edge()
            self._sync_pages_action()
        outline = getattr(self.host, 'outline_panel', None)
        if outline and self.host.sidebar_mode.currentIndex() == 1:
            outline.refresh()
            outline.sync_position(force=True)
        if keyboard:
            (outline.tree if outline and self.host.sidebar_mode.currentIndex() == 1
             else self.host.sidebar_mode).setFocus()
        self.hide_timer.start()

    def collapse(self, *, animate=True):
        # A native page drag can leave/deactivate this window and switch documents.
        if self._page_dragging and self._available() and not self.borderless:
            return
        self.hide_timer.stop()
        self.reveal_timer.stop()
        if not self.expanded and animate:
            return
        self.expanded = False
        self._keyboard_reveal = False
        self._sync_pages_action()
        if self.auto_action.isChecked():
            self._move(animate)

    def _finished(self):
        if not self.expanded:
            self.overlay.hide()
            self._sync_global_filter()
        self._sync_edge()

    def _hide_if_away(self):
        if not self.expanded:
            return
        focus = QApplication.focusWidget()
        point = QCursor.pos()
        outline = getattr(self.host, 'outline_panel', None)
        interacting = (QApplication.activePopupWidget() or QApplication.activeModalWidget()
                       or QApplication.mouseButtons()
                       or (outline is not None and outline.has_name_edit_focus())
                       or (self._keyboard_reveal and (focus is self.panel
                           or (focus and self.panel.isAncestorOf(focus))))
                       or self.panel.rect().contains(self.panel.mapFromGlobal(point))
                       or self.edge.rect().contains(self.edge.mapFromGlobal(point)))
        if interacting:
            self.hide_timer.start()
        else:
            self.collapse()

    def set_borderless(self, enabled, *, fit_width=True):
        if enabled == self.borderless:
            self.borderless_action.setChecked(enabled)
            return
        host = self.host
        if enabled and (not host.ws.pages or host._saving or getattr(host, '_task_dialog', None)):
            self.borderless_action.setChecked(False)
            return
        if enabled:
            tools = getattr(host, 'annotation_tools', None)
            if tools is not None and tools.deactivate() is False:
                self.borderless_action.setChecked(False)
                return
            self._borderless_mode = host.stack.currentIndex()
            self._borderless_pages = host.act_pages.isChecked()
            self._borderless_split = host.reader_split.sizes()
            widgets = [host.menuWidget(), host.workbench_bar, host.tab_bar, host.statusBar(),
                       host.tools_panel, host.navigation_bar, host.banner, host.search_bar]
            self._borderless_chrome = [(widget, not widget.isHidden()) for widget in widgets]
        self.borderless = enabled
        if enabled:
            self.collapse(animate=False)
            translation = getattr(host, '_translation', None)
            if translation is not None:
                translation.mini_bar.hide()
                translation.region_tool.cancel()
                translation.set_panel_visible(False)
        host.preview_view.set_borderless(enabled)
        host.setProperty('borderlessReader', enabled)
        frame = host.reader_frame
        frame.setProperty('borderlessReader', enabled)
        # Reapply inherited QSS so the reader frame also drops its cached border margins.
        host.setStyleSheet(host.styleSheet())
        if enabled:
            host.stack.setCurrentIndex(0)
        else:
            for widget, visible in self._borderless_chrome:
                widget.setVisible(visible)
            self._borderless_chrome = []
            host.act_pages.setChecked(self._borderless_pages)
            host.stack.setCurrentIndex(self._borderless_mode)
            host.reader_split.setSizes(self._borderless_split)
            host._sync_tab_bar()
            host._fit_workbench()
        self.borderless_action.setChecked(enabled)
        self.sync()
        if enabled and fit_width:
            host._set_zoom_mode('width')
        host.reading_orb.sync()
        (host.arrange_view if host._in_arrange() else host.preview_view).setFocus()

    def set_fullscreen(self, enabled):
        if enabled == self.fullscreen:
            return
        borderless = self.borderless
        if borderless:
            self.set_borderless(False)
        host = self.host
        self.fullscreen = enabled
        self.collapse(animate=False)
        if enabled:
            self._window_state = host.windowState()
            self._geometry = host.saveGeometry()
            self._normal_rect = host.geometry()
            self._mode = host.stack.currentIndex()
            self._auto = self.auto_action.isChecked()
            self._pages_visible = host.act_pages.isChecked()
            widgets = [host.menuWidget(), host.workbench_bar, host.tab_bar, host.statusBar(), host.tools_panel]
            self._saved_chrome = [(widget, not widget.isHidden()) for widget in widgets]
            translation = getattr(host, '_translation', None)
            if translation is not None:
                translation.mini_bar.hide()
                translation.region_tool.cancel()
                translation.set_panel_visible(False)
            host.stack.setCurrentIndex(0)
            self.auto_action.setChecked(True)
            for widget, _ in self._saved_chrome:
                widget.hide()
            host.showFullScreen()
        else:
            host.setWindowState(self._window_state)
            host.restoreGeometry(self._geometry)
            if not self._window_state & Qt.WindowState.WindowMaximized:
                host.setGeometry(self._normal_rect)
            for widget, visible in self._saved_chrome:
                widget.setVisible(visible)
            self.auto_action.setChecked(self._auto)
            host.act_pages.setChecked(self._pages_visible)
            host.stack.setCurrentIndex(self._mode)
            host._sync_tab_bar()
            host._fit_workbench()
            self._saved_chrome = []
        self.fullscreen_action.setChecked(enabled)
        self.sync()
        if enabled:
            host._set_zoom_mode('width')
        if borderless:
            # Returning from F11 restores the existing borderless session, including manual zoom.
            self.set_borderless(True, fit_width=False)

    def eventFilter(self, watched, event):
        if not self._active:
            return False
        kind = event.type()
        if (kind == QEvent.Type.MouseButtonPress and isinstance(watched, QSplitterHandle)
                and event.button() == Qt.MouseButton.LeftButton
                and watched is self.host.reader_split.handle(1)
                and self.host.reader_split.widget(0) is self.panel):
            self._resizing = True
            self._sync_global_filter()
            self.host.left_view.begin_sidebar_resize()
        elif self._resizing and (
                (kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton)
                or (kind == QEvent.Type.WindowDeactivate and watched is self.host)
                or (kind == QEvent.Type.Hide and watched is self.panel)):
            self._finish_resize()
        if (watched is self.edge and kind == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter)):
            if not event.isAutoRepeat():
                self._toggle(keyboard=True)
            return True
        if self.auto_action.isChecked():
            if isinstance(watched, QWidget) and (watched is self.panel or self.panel.isAncestorOf(watched)):
                if kind == QEvent.Type.KeyPress:
                    self._keyboard_reveal = True
                elif kind == QEvent.Type.MouseButtonPress:
                    self._keyboard_reveal = False
            if kind == QEvent.Type.MouseButtonPress:
                view = self.host.preview_view
                main_click = isinstance(watched, QWidget) and (watched is view or view.isAncestorOf(watched))
                if watched is self.host.windowHandle():
                    point = event.globalPosition().toPoint()
                    main_click = (view.rect().contains(view.mapFromGlobal(point))
                        and not self.panel.geometry().intersected(self.overlay.rect()).contains(self.overlay.mapFromGlobal(point))
                        and not self.edge.rect().contains(self.edge.mapFromGlobal(point)))
                if main_click:
                    self.collapse()
        if watched is self.edge and kind == QEvent.Type.Enter:
            if not self.expanded:
                self.reveal_timer.start()
            self.hide_timer.stop()
        elif watched is self.edge and kind == QEvent.Type.Leave:
            self.reveal_timer.stop()
        elif watched is self.panel and kind == QEvent.Type.Leave:
            self.hide_timer.start()
        elif watched is self.surface and kind == QEvent.Type.Resize:
            self._position()
        elif watched is self.surface and kind == QEvent.Type.Hide:
            self.collapse(animate=False)
        elif (watched is self.host and kind == QEvent.Type.WindowDeactivate
              and not QApplication.activePopupWidget() and not QApplication.activeModalWidget()):
            self.collapse(animate=False)
        return False

    def shutdown(self):
        self._active = False
        self._resizing = False
        self._sync_global_filter()
        if self._split_handle is not None:
            try:
                self._split_handle.removeEventFilter(self)
            except RuntimeError:
                pass
            self._split_handle = None
        self.fullscreen_bar.sync(False)
        QApplication.instance().removeEventFilter(self)
        for widget in (self.edge, self.surface, self.panel, self.host):
            widget.removeEventFilter(self)
        self.animation.stop()
        self.reveal_timer.stop()
        self.hide_timer.stop()
