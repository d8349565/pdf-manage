"""Recent files on the existing welcome page and a small history manager."""
from app.i18n import tr
import os

from PyQt6.QtCore import QRect, QRectF, QSignalBlocker, QSize, QTimer, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QShortcut
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QAbstractItemView, QBoxLayout, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QLabel, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QSizePolicy,
    QStyle, QStyledItemDelegate, QVBoxLayout, QWidget, QMenu,
)
from app.icons import toolbar_icon
from app.settingwidgets import SettingSwitch
from app.themes import scaled_font_pixels, set_theme_style, ui_color, theme_manager
from app import APP_NAME


HOME_STYLE = '''
QWidget#readingHome { background: #F3F6F5; }
QWidget#homeContent, QWidget#homeShortcuts, QWidget#homeActions { background: transparent; }
QFrame#homeContent[empty="true"] {
    background: #FFFFFF; border: 1px solid #D7E8E4; border-radius: 16px;
}
QPushButton[homeTask="true"], QPushButton#homeFind {
    background: #F8FAFA; color: #134E4A; border: 1px solid #D7E8E4;
    border-radius: 8px; min-height: 42px; padding: 0 8px; font-weight: 500;
}
QPushButton#homeFind {
    background: #FFFFFF; border-color: #99B2AC;
}
QPushButton[homeTask="true"]:hover, QPushButton[homeTask="true"]:focus, QPushButton[homeTask="true"][drop="true"],
QPushButton#homeFind:hover, QPushButton#homeFind:focus {
    background: #F0FDFA; border-color: #0F766E;
}
QPushButton[homeTask="true"]:pressed, QPushButton#homeFind:pressed { background: #CCFBF1; }
QPushButton[homeLink="true"] { border: 1px solid transparent; background: transparent; padding: 2px 6px; color: #4D6B67; }
QPushButton[homeLink="true"]:hover, QPushButton[homeLink="true"]:focus { border-color: #0F766E; }
QPushButton#homeOfficial { font-size: 12px; color: #0F766E; }
QLabel#homeTitle { font-size: 26px; font-weight: 600; color: #134E4A; }
QLabel#homeSubtitle { font-size: 13px; color: #4D6B67; }
QPushButton#homeOpen {
    min-height: 24px; padding: 9px 18px; border-radius: 8px;
    background: #0F766E; color: #FFFFFF; border: 1px solid #0F766E; font-weight: 600;
}
QPushButton#homeOpen:hover { background: #0E8076; border-color: #0E8076; }
QPushButton#homeOpen:pressed { background: #115E59; border-color: #115E59; }
QPushButton#homeOpen:focus { border: 2px solid #99B2AC; padding: 8px 17px; }
QFrame#homeRecentPanel {
    background: #FFFFFF; border: 1px solid #D7E8E4; border-radius: 12px;
}
QLabel#homeSectionTitle { font-size: 16px; font-weight: 600; color: #134E4A; }
QPushButton#homeManage {
    min-height: 20px; padding: 4px 8px; border: 1px solid transparent;
    border-radius: 6px; color: #4D6B67; background: transparent; font-size: 13px;
}
QPushButton#homeManage:hover { background: #F0FDFA; color: #134E4A; }
QPushButton#homeManage:focus { border-color: #0F766E; }
QPushButton#homeManage:disabled { color: #94A3B8; }
QListWidget#homeRecentList {
    background: transparent; border: none; border-radius: 0; padding: 0;
}
QListWidget#homeRecentList::item { padding: 0; border: none; height: 64px; }
QFrame#homeFooterLine { border: none; background: #D7E8E4; }
QLabel#homePrivacy { font-size: 12px; color: #4D6B67; }
'''

HISTORY_STYLE = '''
QDialog#readingHistory { background: #F3F6F5; }
QLabel#historyTitle { font-size: 22px; font-weight: 600; color: #134E4A; }
QLabel#historyEmptyTitle { font-size: 16px; font-weight: 600; color: #134E4A; }
QLabel#historyHint { font-size: 13px; color: #4D6B67; }
QFrame#historyPanel {
    background: #FFFFFF; border: 1px solid #D7E8E4; border-radius: 12px;
}
QWidget#historyEmpty { background: transparent; }
QListWidget#historyList {
    background: #FFFFFF; border: none; padding: 0; outline: none;
}
QListWidget#historyList::item { padding: 0; border: none; }
QListWidget#historyList QScrollBar::handle:vertical { background: #4D6B67; }
QListWidget#historyList QScrollBar::handle:vertical:hover { background: #0F766E; }
QPushButton#historyClear { background: transparent; border-color: transparent; color: #B91C1C; }
QPushButton#historyClear:hover:enabled { background: #FEF2F2; }
QPushButton#historyClear:pressed:enabled, QPushButton#historyClear:focus:enabled { border-color: #B91C1C; }
QPushButton#historyClear:disabled { color: #94A3B8; }
QPushButton#primary:hover:enabled { background: #115E59; border-color: #115E59; }
QPushButton#primary:pressed:enabled { border-color: #134E4A; }
QPushButton#primary:focus:enabled { border: 2px solid #134E4A; padding: 5px 13px; }
QPushButton#primary:disabled { background: #EEF3F0; border-color: #D7E8E4; color: #94A3B8; }
'''


class RecentFileDelegate(QStyledItemDelegate):
    """Paint cached file metadata, with no thumbnail or document loading."""
    def paint(self, painter, option, index):
        path = index.data(Qt.ItemDataRole.UserRole)
        if not path:
            return
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        bounds = option.rect.adjusted(0, 1, -1, -1)
        center_y = bounds.center().y()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(ui_color('selected' if selected else 'hover')))
            painter.drawRoundedRect(QRectF(bounds), 8, 8)
        if selected:
            painter.setBrush(QColor(ui_color('accent')))
            painter.drawRoundedRect(QRectF(bounds.left() + 3, center_y - 10, 3, 20), 1.5, 1.5)
        if option.state & QStyle.StateFlag.State_HasFocus:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(ui_color('accent')), 2))
            painter.drawRoundedRect(QRectF(bounds.adjusted(1, 1, -1, -1)), 8, 8)
        icon_box = QRect(bounds.left() + 12, center_y - 18, 36, 36)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ui_color('subtle')))
        painter.drawRoundedRect(QRectF(icon_box), 8, 8)
        toolbar_icon('bookmark' if index.data(Qt.ItemDataRole.UserRole + 2) else 'folder-open',
                     '#526B63', 20).paint(painter, icon_box.adjusted(8, 8, -8, -8))
        title_font = QFont(option.font)
        title_font.setPixelSize(scaled_font_pixels(14))
        title_font.setWeight(QFont.Weight.Medium)
        small_font = QFont(option.font)
        small_font.setPixelSize(scaled_font_pixels(12))
        small_font.setWeight(QFont.Weight.Normal)
        small_metrics = QFontMetrics(small_font)
        page = index.data(Qt.ItemDataRole.UserRole + 1) or 0
        page_text = tr('第 {p0} 页', p0=page + 1)
        page_width = min(max(76, small_metrics.horizontalAdvance(page_text) + 16), bounds.width() // 3)
        page_box = QRect(bounds.right() - page_width - 11, center_y - 13, page_width, 26)
        text_x = icon_box.right() + 13
        text_width = max(0, page_box.left() - text_x - 16)
        painter.setFont(title_font)
        painter.setPen(QColor(ui_color('text')))
        name = QFontMetrics(title_font).elidedText(os.path.basename(path), Qt.TextElideMode.ElideMiddle, text_width)
        painter.drawText(QRect(text_x, center_y - 19, text_width, 22), Qt.AlignmentFlag.AlignVCenter, name)
        painter.setFont(small_font)
        painter.setPen(QColor(ui_color('text' if selected or hovered else 'muted')))
        directory = small_metrics.elidedText(os.path.dirname(path), Qt.TextElideMode.ElideMiddle, text_width)
        painter.drawText(QRect(text_x, center_y + 5, text_width, 17), Qt.AlignmentFlag.AlignVCenter, directory)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ui_color('subtle')))
        painter.drawRoundedRect(QRectF(page_box), 5, 5)
        painter.setPen(QColor(ui_color('muted')))
        page_text = small_metrics.elidedText(page_text, Qt.TextElideMode.ElideRight, max(0, page_width - 16))
        painter.drawText(page_box, Qt.AlignmentFlag.AlignCenter, page_text)
        painter.restore()


class _PaperFolder(QWidget):
    """A scale-independent document illustration using the active theme."""
    def __init__(self):
        super().__init__()
        self.setFixedSize(180, 112)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        accent, tint, line = (ui_color(role) for role in ('accent', 'selected', 'strong_border'))
        cover = 'M43 110 29 66Q27 59 34 59H88L100 69H175Q182 69 180 76L168 111Q166 117 159 117H53Q45 117 43 110Z'
        svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 212 132">
          <defs>
            <linearGradient id="cover" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0" stop-color="{tint}" stop-opacity=".3"/>
              <stop offset="1" stop-color="{tint}" stop-opacity=".05"/>
            </linearGradient>
          </defs>
          <ellipse cx="105" cy="118" rx="78" ry="6" fill="{accent}" opacity=".09"/>
          <path d="M42 107 33 44Q32 36 40 36H78L89 46H169Q177 46 176 54L169 109Z" fill="{accent}"/>
          <g transform="rotate(-12 90 75)">
            <rect x="54" y="22" width="76" height="86" rx="5" fill="{tint}" stroke="{line}"/>
            <rect x="63" y="34" width="48" height="30" rx="3" fill="{accent}" opacity=".18"/>
            <path d="M63 62 77 47 86 56 95 50 111 64H63Z" fill="{accent}" opacity=".6"/>
            <circle cx="89" cy="42" r="4" fill="{accent}"/>
          </g>
          <g transform="rotate(10 124 65)">
            <path d="M91 11H143L159 27V99H86V16Q86 11 91 11Z" fill="{ui_color('surface')}" stroke="{line}"/>
            <path d="M143 11V23Q143 27 147 27H159" fill="{tint}" stroke="{line}"/>
            <path d="M98 27H121" stroke="{accent}" stroke-width="5" stroke-linecap="round"/>
            <path d="M98 39H145M98 47H145M98 55H128" stroke="{line}" stroke-width="3" stroke-linecap="round"/>
          </g>
          <path d="{cover}" fill="{accent}"/>
          <path d="{cover}" fill="url(#cover)"/>
          <path d="M92 91H117M96 98H113" stroke="{ui_color('on_accent')}" stroke-width="3.5" stroke-linecap="round"/>
        </svg>'''
        QSvgRenderer(svg.encode()).render(QPainter(self))


def _history_watcher(parent, history):
    # Independent reader processes share the same preference, even when the
    # window showing the list never gets focus back.
    timer = QTimer(parent)
    timer.setInterval(600)
    timer.timeout.connect(history.sync_enabled)
    return timer


class HomeTask(QPushButton):
    # Reserve the same horizontal space for the icon, padding and border in every column.
    LABEL_INSET = 44

    def __init__(self, host, task, icon, title):
        super().__init__(title)
        self.host, self.task, self.symbol = host, task, icon
        self.setAccessibleName(title)
        if task == 'more':
            self.setObjectName('homeFind')
            host.shortcut_manager.watch_hint('app.find_command', self, title)
            host.shortcut_manager.changed.connect(self.update_title)
        else:
            self.setProperty('homeTask', True)
            self.setToolTip(title)
        self.setAcceptDrops(task not in ('more', 'print'))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(44)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setIconSize(QSize(18, 18))
        self.refresh_icon()
        theme_manager().changed.connect(self.refresh_icon)
        self.clicked.connect(lambda: self.run([]))

    def refresh_icon(self):
        self.setIcon(toolbar_icon(self.symbol, '#0F766E', 18))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_title()

    def update_title(self):
        title = self.accessibleName()
        available = max(1, self.width() - self.LABEL_INSET)
        if self.task == 'more':
            shortcut = self.host.shortcut_manager.label('app.find_command')
            with_key = f'{title}   {shortcut}'
            if shortcut and self.fontMetrics().horizontalAdvance(with_key) <= available:
                title = with_key
        self.setText(self.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, available))

    def highlight(self, active):
        self.setProperty('drop', active)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def dragEnterEvent(self, event):
        from app.ui import _document_paths_from_mime, _is_image_path
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        if self.task == 'merge':
            valid = paths == _document_paths_from_mime(event.mimeData())
        elif self.task == 'images':
            valid = all(_is_image_path(p) for p in paths)
        else:
            valid = all(p.lower().endswith('.pdf') for p in paths)
        if paths and valid and (len(paths) == 1 or self.task in ('images', 'merge')):
            self.highlight(True)
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dragLeaveEvent(self, event):
        self.highlight(False)
        event.accept()

    def dropEvent(self, event):
        self.highlight(False)
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        QTimer.singleShot(0, lambda: self.run(paths))

    def run(self, paths):
        host = self.host
        if self.task == 'print':
            host.batch_print_documents()
            return
        if self.task == 'more':
            host.show_command_search()
            return
        if self.task == 'images':
            host.images_to_pdf(initial_paths=paths)
            return
        if self.task == 'merge':
            host.append_files(initial_paths=paths or None)
            return
        if not paths:
            path, _ = QFileDialog.getOpenFileName(host, self.accessibleName(), '', 'PDF (*.pdf)')
            if not path:
                return
            paths = [path]
        if self.task == 'split':
            host.open_shell_files(paths, 'split')
        elif host.open_files_in_tabs(paths):
            if self.task == 'compress':
                host.compress_pdf()
            elif self.task == 'named_split':
                host.open_naming_studio()
            else:
                host.open_ocr()


class ReadingHome(QWidget):
    def __init__(self, host):
        super().__init__()
        self.setObjectName('readingHome')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        set_theme_style(self, HOME_STYLE)
        self.host = host
        outer = QHBoxLayout(self)
        outer.setContentsMargins(32, 28, 32, 24)
        content = QFrame()
        content.setObjectName('homeContent')
        self.content = content
        content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(22)
        self.picture = _PaperFolder()
        layout.addWidget(self.picture, 0, Qt.AlignmentFlag.AlignHCenter)
        header = self.header = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        headings = QVBoxLayout()
        headings.setSpacing(7)
        title = self.title = QLabel(APP_NAME)
        title.setObjectName('homeTitle')
        headings.addWidget(title)
        subtitle = self.subtitle = QLabel(tr('打开或拖入 PDF、OFD 和图片'))
        subtitle.setObjectName('homeSubtitle')
        headings.addWidget(subtitle)
        header.addLayout(headings, 1)
        self.open_button = QPushButton(tr('打开文件'))
        self.open_button.setObjectName('homeOpen')
        self.open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_button.setIconSize(QSize(18, 18))
        self.open_button.setAccessibleName(tr('打开 PDF、OFD 或图片'))
        host.shortcut_manager.watch_hint('file.open', self.open_button, '打开 PDF、OFD 或图片，也可直接拖入窗口')
        self.open_button.clicked.connect(host.open_files)
        self.find_button = HomeTask(host, 'more', 'document-search', tr('查找功能'))
        actions_row = QWidget()
        actions_row.setObjectName('homeActions')
        actions = QHBoxLayout(actions_row)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(12)
        actions.addWidget(self.open_button)
        actions.addWidget(self.find_button)
        header.addWidget(actions_row, 0, Qt.AlignmentFlag.AlignCenter)
        layout.addLayout(header)
        self.tool_divider = QFrame()
        self.tool_divider.setObjectName('homeFooterLine')
        self.tool_divider.setFixedHeight(1)
        layout.addWidget(self.tool_divider)
        self.shortcuts = QWidget()
        self.shortcuts.setObjectName('homeShortcuts')
        self.task_rows = QBoxLayout(QBoxLayout.Direction.TopToBottom, self.shortcuts)
        self.task_rows.setContentsMargins(0, 0, 0, 0)
        self.task_rows.setSpacing(12)
        self.tasks = []
        for group in (
            (('merge', 'merge-files', tr('合并文件')), ('split', 'split-file', tr('拆分文件')),
             ('compress', 'compress-pdf', tr('压缩 PDF'))),
            (('images', 'image', tr('图片转 PDF')), ('ocr', 'scan-text', tr('文字识别')),
             ('print', 'print', tr('批量打印'))),
        ):
            row = QHBoxLayout()
            row.setSpacing(self.task_rows.spacing())
            for task, icon, title in group:
                button = HomeTask(host, task, icon, title)
                self.tasks.append(button)
                row.addWidget(button, 1)
            self.task_rows.addLayout(row, 1)
        layout.addWidget(self.shortcuts)
        self.named_split = HomeTask(host, 'named_split', 'text-edit', tr('识别命名并拆分'))
        layout.addWidget(self.named_split)
        self.recent = RecentFiles(host)
        layout.addWidget(self.recent, 1)
        links = self.footer_links = QHBoxLayout()
        links.setSpacing(16)
        links.addStretch()
        from app.pagetoolsui import ElidedButton
        for action in (host.quick_start_action, host.feature_overview_action,
                       host.contribution_action, host.support_action):
            button = ElidedButton(action.text())
            button.setProperty('homeLink', True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(action.trigger)
            links.addWidget(button)
        links.addStretch()
        footer = QVBoxLayout()
        footer.setSpacing(4)
        footer.addLayout(links)
        self.official_link = ElidedButton(tr('免费开源 · 无需激活 · 官方下载'))
        self.official_link.setObjectName('homeOfficial')
        self.official_link.setProperty('homeLink', True)
        self.official_link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.official_link.clicked.connect(host.about_action.trigger)
        footer.addWidget(self.official_link, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addLayout(footer)
        outer.addStretch()
        outer.addWidget(content, 1)
        outer.addStretch()
        host.reading_history.enabled_changed.connect(self.sync_home)
        host.reading_history.changed.connect(self.sync_home)
        theme_manager().changed.connect(self._fit_actions)
        self._watcher = _history_watcher(self, host.reading_history)
        self.sync_home()

    def sync_home(self):
        history = self.host.reading_history
        empty = not (history.enabled and history.entries)
        content = self.content
        if content.property('empty') == empty:
            return
        content.setProperty('empty', empty)
        content.style().unpolish(content)
        content.style().polish(content)
        self.layout().setAlignment(content, Qt.AlignmentFlag.AlignVCenter if empty else Qt.AlignmentFlag(0))
        margins = (24, 32, 24, 16) if empty else (0, 0, 0, 0)
        content.layout().setContentsMargins(*margins)
        content.layout().setSpacing(12 if empty else 16)
        self.header.setDirection(QBoxLayout.Direction.TopToBottom if empty else QBoxLayout.Direction.LeftToRight)
        self.header.setSpacing(22 if empty else 24)
        self.open_button.setIcon(toolbar_icon('document-open' if empty else 'folder-open', '#FFFFFF', 18))
        for label in (self.title, self.subtitle):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter if empty else Qt.AlignmentFlag.AlignLeft)
        self.picture.setVisible(empty)
        self.tool_divider.setVisible(empty)
        self._fit_actions()
        self.recent.setVisible(not empty)

    def _fit_actions(self):
        empty = self.content.property('empty')
        find_width = self.find_button.fontMetrics().horizontalAdvance(self.find_button.accessibleName())
        width = max(168, self.open_button.sizeHint().width(), find_width + HomeTask.LABEL_INSET)
        self.open_button.setFixedWidth(width)
        self.find_button.setFixedWidth(width)
        cell = max(b.fontMetrics().horizontalAdvance(b.accessibleName()) for b in self.tasks) + HomeTask.LABEL_INSET
        gap = self.task_rows.spacing()
        margins = self.content.layout().contentsMargins()
        grid_width = 3 * cell + 2 * gap + margins.left() + margins.right() + 2 * self.content.frameWidth()
        # Size links from their full labels, even after a narrow window elided them.
        official = self.official_link
        official.setMaximumWidth(official.fontMetrics().horizontalAdvance(official.accessibleName()) + 16)
        links = self.footer_links
        link_width = 0
        for index in range(1, links.count() - 1):
            button = links.itemAt(index).widget()
            # Text, 6 px padding and a border per side, with room for font rounding.
            natural = button.fontMetrics().horizontalAdvance(button.accessibleName()) + 16
            button.setMaximumWidth(natural)
            links.setStretch(index, natural)
            link_width += natural
        link_width += (links.count() - 3) * links.spacing() + margins.left() + margins.right() + 2
        self.content.setMaximumWidth(min(920, max(640, grid_width, link_width)) if empty else 920)
        outer = self.layout().contentsMargins()
        usable = min(self.content.maximumWidth(), self.width() - outer.left() - outer.right())
        two_rows = empty or 6 * cell + 5 * gap > usable
        self.task_rows.setDirection(QBoxLayout.Direction.TopToBottom if two_rows else QBoxLayout.Direction.LeftToRight)
        for button in self.tasks + [self.find_button]:
            button.update_title()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.content.property('empty') and event.size().width() != event.oldSize().width():
            self._fit_actions()

    def showEvent(self, event):
        self.host.reading_history.refresh()
        self.sync_home()
        self._fit_actions()
        self._watcher.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._watcher.stop()
        super().hideEvent(event)


def fill_recent_list(widget, entries, *, row_height):
    widget.clear()
    for entry in entries:
        path = entry['path']
        item = QListWidgetItem(tr('{p0}  ·  第 {p1} 页', p0=f'{os.path.basename(path)}', p1=f"{entry['page'] + 1}"))
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setData(Qt.ItemDataRole.UserRole + 1, entry['page'])
        item.setData(Qt.ItemDataRole.UserRole + 2, bool(entry.get('pinned')))
        item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, path)
        item.setToolTip(path)
        item.setSizeHint(QSize(0, row_height))
        widget.addItem(item)


class RecentFiles(QFrame):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setObjectName('homeRecentPanel')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 12)
        layout.setSpacing(8)
        header = QHBoxLayout()
        title = QLabel(tr('最近阅读'))
        title.setObjectName('homeSectionTitle')
        header.addWidget(title)
        header.addStretch()
        self.pin = QPushButton(tr('固定文件'))
        self.pin.setProperty('homeLink', True)
        self.pin.clicked.connect(self.show_pins)
        header.addWidget(self.pin)
        self.manage = QPushButton(tr('全部记录'))
        self.manage.setObjectName('homeManage')
        self.manage.setToolTip(tr('查看和管理最近 50 条记录'))
        self.manage.clicked.connect(host.manage_reading_history)
        header.addWidget(self.manage)
        layout.addLayout(header)
        self.files = QListWidget()
        self.files.setObjectName('homeRecentList')
        self.files.setItemDelegate(RecentFileDelegate(self.files))
        self.files.setUniformItemSizes(True)
        self.files.setMouseTracking(True)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.files.setAccessibleName(tr('最近阅读，单击打开，最多显示 10 条'))
        self.files.setMinimumHeight(78)
        self.files.itemClicked.connect(self.open_item)
        # itemActivated can follow itemClicked on the same mouse gesture.
        for key in ('Return', 'Enter'):
            shortcut = QShortcut(key, self.files, self.open_current, context=Qt.ShortcutContext.WidgetShortcut)
            shortcut.setAutoRepeat(False)
        layout.addWidget(self.files, 1)
        line = QFrame()
        line.setObjectName('homeFooterLine')
        line.setFixedHeight(1)
        layout.addWidget(line)
        footer = QHBoxLayout()
        self.resume = SettingSwitch(tr('启动时继续上次阅读'))
        self.resume.setObjectName('homeResume')
        self.resume.toggled.connect(lambda enabled: host._window_settings.setValue('reading/resumeLast', enabled))
        footer.addWidget(self.resume)
        footer.addStretch()
        privacy = QLabel(tr('本机处理文件，在线翻译会发送待译文字'))
        privacy.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        privacy.setWordWrap(True)
        privacy.setObjectName('homePrivacy')
        footer.addWidget(privacy, 2)
        layout.addLayout(footer)
        host.reading_history.changed.connect(self.refresh_if_visible)
        self.refresh()

    def show_pins(self):
        menu = QMenu(self)
        entries = self.host.reading_history.entries
        menu.addSection(tr('最多固定 9 份文件'))
        count = sum(bool(entry.get('pinned')) for entry in entries)
        for entry in entries:
            path = entry['path']
            name = self.fontMetrics().elidedText(path, Qt.TextElideMode.ElideMiddle, 400)
            action = menu.addAction(name.replace('&', '&&'))
            action.setToolTip(path)
            action.setCheckable(True)
            action.setChecked(bool(entry.get('pinned')))
            action.setEnabled(count < self.host.reading_history.PIN_LIMIT or action.isChecked())
            action.triggered.connect(lambda checked=False, p=path: self.host.reading_history.toggle_pin(p))
        menu.setToolTipsVisible(True)
        menu.exec(self.pin.mapToGlobal(self.pin.rect().bottomLeft()))
        menu.deleteLater()

    def open_current(self):
        item = self.files.currentItem()
        if item is not None:
            self.open_item(item)

    def open_item(self, item):
        self.host.open_recent_file(item.data(Qt.ItemDataRole.UserRole))

    def refresh_if_visible(self):
        if self.isVisible() or not self.host.reading_history.enabled:
            self.refresh()

    def sync_resume(self):
        with QSignalBlocker(self.resume):
            self.resume.setChecked(self.host._window_settings.value('reading/resumeLast', False, type=bool))

    def refresh(self):
        self.sync_resume()
        entries = sorted(self.host.reading_history.entries, key=lambda e: not e.get('pinned'))[:10]
        self.pin.setVisible(bool(entries))
        fill_recent_list(self.files, entries, row_height=64)
        self.files.setVisible(bool(entries))
        self.manage.setEnabled(bool(entries))

    def showEvent(self, event):
        self.host.reading_history.refresh()
        self.refresh()
        super().showEvent(event)


class ReadingHistoryDialog(QDialog):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setWindowTitle(tr('最近阅读记录'))
        self.setObjectName('readingHistory')
        self.resize(660, 520)
        set_theme_style(self, HISTORY_STYLE)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(12)

        header = QVBoxLayout()
        header.setSpacing(4)
        heading = QHBoxLayout()
        title = QLabel(tr('继续阅读'))
        title.setObjectName('historyTitle')
        heading.addWidget(title, 1)
        self.count = QLabel()
        self.count.setObjectName('historyHint')
        heading.addWidget(self.count)
        header.addLayout(heading)
        self.hint = QLabel(tr('双击文件，或选中后按 Enter，回到上次阅读的位置。'))
        self.hint.setObjectName('historyHint')
        self.hint.setWordWrap(True)
        header.addWidget(self.hint)
        layout.addLayout(header)

        panel = QFrame()
        panel.setObjectName('historyPanel')
        body = QVBoxLayout(panel)
        body.setContentsMargins(7, 7, 7, 7)
        self.files = QListWidget()
        self.files.setObjectName('historyList')
        self.files.setAccessibleName(tr('全部最近阅读记录'))
        self.files.setItemDelegate(RecentFileDelegate(self.files))
        self.files.setUniformItemSizes(True)
        self.files.setMouseTracking(True)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.files.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.files.itemActivated.connect(self.open_item)
        body.addWidget(self.files, 1)

        self.empty = QWidget()
        self.empty.setObjectName('historyEmpty')
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setSpacing(6)
        empty_layout.addStretch()
        empty_title = QLabel(tr('还没有阅读记录'))
        empty_title.setObjectName('historyEmptyTitle')
        empty_hint = QLabel(tr('打开一份文档，下次可以从这里继续。'))
        empty_hint.setObjectName('historyHint')
        for label in (empty_title, empty_hint):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            empty_layout.addWidget(label)
        empty_layout.addStretch()
        body.addWidget(self.empty, 1)
        layout.addWidget(panel, 1)

        footer = QVBoxLayout()
        footer.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.remove_button = QPushButton(tr('移除所选'))
        self.remove_button.clicked.connect(self.remove_selected)
        self.clear_button = QPushButton(tr('清空记录'))
        self.clear_button.setObjectName('historyClear')
        self.clear_button.clicked.connect(self.clear_history)
        row.addWidget(self.remove_button)
        row.addWidget(self.clear_button)
        row.addStretch()
        close_button = QPushButton(tr('关闭'))
        close_button.clicked.connect(self.reject)
        row.addWidget(close_button)
        self.open_button = QPushButton(tr('打开'))
        self.open_button.setObjectName('primary')
        self.open_button.setMinimumWidth(92)
        self.open_button.setDefault(True)
        self.open_button.clicked.connect(lambda: self.open_item())
        row.addWidget(self.open_button)
        footer.addLayout(row)
        self.note = QLabel(tr('清理记录后仍可打开原文件。'))
        self.note.setObjectName('historyHint')
        self.note.setWordWrap(True)
        footer.addWidget(self.note)
        layout.addLayout(footer)

        self.files.itemSelectionChanged.connect(self.sync_buttons)
        host.reading_history.refresh()
        host.reading_history.changed.connect(self.refresh)
        host.reading_history.enabled_changed.connect(self._on_history_enabled)
        self._watcher = _history_watcher(self, host.reading_history)
        self._watcher.start()
        self.finished.connect(self._watcher.stop)
        self.refresh()
        if self.files.count():
            self.files.setCurrentRow(0)
            self.files.setFocus()

    def _on_history_enabled(self, enabled):
        if not enabled:
            self.files.clear()
            self.reject()

    def refresh(self):
        history = self.host.reading_history
        fill_recent_list(self.files, history.entries, row_height=52)
        count = self.files.count()
        has_entries = count > 0
        self.count.setText(tr('{p0} / {p1} 条记录', p0=count, p1=history.LIMIT))
        self.files.setVisible(has_entries)
        self.empty.setVisible(not has_entries)
        self.hint.setVisible(has_entries)
        self.note.setVisible(has_entries)
        self.sync_buttons()

    def sync_buttons(self):
        selected_count = len(self.files.selectedItems())
        self.open_button.setEnabled(selected_count == 1)
        self.remove_button.setEnabled(selected_count > 0)
        self.clear_button.setEnabled(bool(self.files.count()))

    def open_item(self, item=None):
        selected = self.files.selectedItems()
        if len(selected) == 1 and (item is None or item.isSelected()):
            path = selected[0].data(Qt.ItemDataRole.UserRole)
            self.accept()
            self.host.open_recent_file(path)

    def remove_selected(self):
        if not self.host.reading_history.remove([item.data(Qt.ItemDataRole.UserRole) for item in self.files.selectedItems()]):
            QMessageBox.warning(self, self.windowTitle(), tr('无法同步设置，请稍后重试。'))

    def clear_history(self):
        decision = QMessageBox.question(
            self, tr('清空阅读记录'), tr('只清空本机阅读记录，原文件保留。是否继续？'),
            defaultButton=QMessageBox.StandardButton.No,
        )
        if decision == QMessageBox.StandardButton.Yes and not self.host.reading_history.clear():
            QMessageBox.warning(self, self.windowTitle(), tr('无法同步设置，请稍后重试。'))
