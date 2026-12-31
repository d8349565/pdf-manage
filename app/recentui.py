"""Recent files on the existing welcome page and a small history manager."""
from app.i18n import tr
from html import escape
from math import ceil, floor
import os
from pathlib import Path

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QRect, QRectF, QSignalBlocker, QSize, QTimer, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPen, QPixmap, QShortcut
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QAbstractItemView, QBoxLayout, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QLabel, QLayout, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QStyle, QStyledItemDelegate, QVBoxLayout, QWidget, QMenu,
)
from app.icons import brand_icon, toolbar_icon
from app.settingwidgets import SettingSwitch
from app.themes import CommandMenu, current_font_scale, current_theme, scaled_font_pixels, set_theme_style, ui_color, theme_manager
from app import APP_NAME


HOME_STYLE = '''
QWidget#readingHome { background:#F3F6F5; }
QWidget#readingHome QLabel, QWidget#readingHome QPushButton, QListWidget#homeRecentList {
    font-family:"Microsoft YaHei UI","Segoe UI",sans-serif;
}
QFrame#homeContent, QWidget#homeShortcuts, QWidget#homeFooter,
QScrollArea#workflowScroll, QWidget#workflowList, QScrollArea#workflowScroll > QWidget {
    background:transparent; border:none;
}
QFrame#homeRecentPanel, QFrame#homeDropPanel, QFrame#homeToolsPanel, QWidget#homeWorkflows {
    background:#FFFFFF; border:none; border-radius:14px;
}
QLabel#homeTitle { color:#1E293B; font-size:23px; font-weight:600; }
QLabel#homeSectionTitle {
    color:#1E293B; font-size:17px; font-weight:600; padding:0;
}
QLabel#homeSubtitle, QLabel#homePrivacy, QLabel#workflowDetails, QLabel#workflowEmpty, QLabel#flowDropHelp {
    color:#536762; font-size:12px;
}
QLabel#homeKey {
    color:#536762; background:#F3F6F5; padding:1px 6px; border-radius:4px; font-size:12px;
}
QLabel#homeDropText { color:#536762; font-size:15px; }
QPushButton#homeOpen, QPushButton#homeFind, QPushButton[homeTask="true"] {
    color:#1E293B; background:transparent; border:1px solid transparent;
    padding:0 10px; border-radius:8px; min-height:0; font-size:14px;
}
QPushButton#homeOpen {
    color:#FFFFFF; background:#0F766E; font-weight:600;
}
QPushButton#homeOpen:hover { background:#0E8076; }
QPushButton#homeOpen:pressed { background:#115E59; }
QPushButton#homeOpen:focus { border-color:#134E4A; }
QPushButton#homeFind {
    background:#FFFFFF; border-color:#D7E8E4; color:#536762; text-align:left; font-size:14px;
}
QPushButton[homeTask="true"] { padding:0; }
QPushButton#homeWorkflowsAction {
    font-size:17px; font-weight:600; padding:0 4px; text-align:left;
}
QLabel#workflowCount { color:#536762; background:#EEF3F0; font-size:12px; font-weight:600; border-radius:6px; padding:2px 7px; }
QPushButton[workflowShortcut="true"] { background:transparent; border:1px solid transparent; border-radius:9px; }
QLabel#workflowMark { background:#F0FDFA; border-radius:8px; }
QLabel#workflowName { color:#1E293B; font-size:14px; font-weight:600; }
QPushButton#expandedTarget { background:transparent; border:1px solid transparent; }
QPushButton#expandedTarget[pairedFlow="true"] { margin:4px 0; }
QPushButton[expandedFlow="true"] QLabel#workflowName { font-size:16px; }
QPushButton[expandedFlow="true"] QLabel#workflowMark { background:#0F766E; }
QWidget#workflowSteps { background:transparent; border:none; }
QLabel#workflowStep { font-size:14px; color:#1E293B; }
QLabel#workflowIndex { font-size:12px; font-weight:500; color:#536762; background:#EEF3F0; border-radius:12px; }
QFrame#flowDropZone { background:transparent; border:none; }
QLabel#flowDropTitle { color:#1E293B; font-size:16px; font-weight:600; }
QLabel#homeToolName { color:#1E293B; font-size:14px; font-weight:500; }
QPushButton[homeTask="true"]:hover, QPushButton#homeFind:hover { background:#F0FDFA; }
QPushButton[homeTask="true"]:focus, QPushButton#homeFind:focus,
QPushButton[homeTask="true"][drop="true"] { background:#F0FDFA; border-color:#0F766E; }
QPushButton[homeTask="true"]:pressed, QPushButton#homeFind:pressed { background:#CCFBF1; }
QPushButton[workflowShortcut="true"]:hover, QPushButton[workflowShortcut="true"]:pressed,
QPushButton[workflowShortcut="true"]:focus { background:transparent; border:1px solid #0F766E; }
QPushButton[workflowShortcut="true"][drop="true"] { background:transparent; border:2px solid #0F766E; }
QPushButton#homeWorkflowsAction[standalone="true"] {
    background:#0F766E; color:#FFFFFF; border-radius:8px; padding:0 16px; text-align:center; font-size:15px;
}
QPushButton#homeWorkflowsAction[standalone="true"]:hover { background:#0E8076; }
QPushButton#homeWorkflowsAction[standalone="true"]:focus { border:2px solid #1E293B; }
QPushButton#homeWorkflowsAction[standalone="true"][drop="true"] { background:#115E59; }
QFrame#homeFooterLine { background:#D7E8E4; border:none; }
QPushButton[homeLink="true"], QPushButton#homeManage {
    border:1px solid transparent; border-radius:7px; background:transparent;
    min-height:0; padding:0 7px; color:#536762; font-size:13px;
}
QPushButton#homeSupport {
    background:#F0FDFA; color:#0F766E; font-weight:600; border:1px solid #99B2AC; padding:0 14px;
}
QPushButton#homeOfficial, QPushButton#homeUpdate { font-size:12px; color:#0F766E; }
QPushButton#homeOfficial { text-align:left; padding-left:1px; }
QPushButton[homeLink="true"]:hover, QPushButton#homeManage:hover { background:#EEF3F0; color:#134E4A; }
QPushButton#homeOfficial:hover { text-decoration:underline; }
QPushButton#homeSupport:hover { background:#CCFBF1; }
QPushButton[homeLink="true"]:focus, QPushButton#homeSupport:focus,
QPushButton#homeManage:focus { border-color:#0F766E; }
QPushButton[homeLink="true"]:pressed, QPushButton#homeManage:pressed { background:#CCFBF1; }
QPushButton#homeManage:disabled { color:#94A3B8; }
QListWidget#homeRecentList { background:transparent; border:none; border-radius:0; padding:0; }
QListWidget#homeRecentList::item { padding:0; border:none; }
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


def _history_text_width(painter, index, start, end, center_y):
    """Keep the filename column flush left, with only meaningful marks by the page."""
    if index.data(Qt.ItemDataRole.UserRole + 2):
        glyph, color = 'pinned-filled', '#0F766E'
    elif index.data(Qt.ItemDataRole.UserRole).lower().endswith('.ofd'):
        glyph, color = 'folder-open', '#526B63'
    else:
        return max(0, end - start)
    toolbar_icon(glyph, color, 18).paint(painter, QRect(end - 18, center_y - 9, 18, 18))
    return max(0, end - 26 - start)


def _menu_anchor(button, menu):
    """Keep the popup under the right edge of its trigger, clear of the focus ring."""
    point = button.mapToGlobal(button.rect().bottomRight())
    point.setX(point.x() + 1 - menu.sizeHint().width())
    point.setY(point.y() + 5)
    return point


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
        text_x = bounds.left() + 12
        text_width = _history_text_width(painter, index, text_x, page_box.left() - 12, center_y)
        painter.setFont(title_font)
        painter.setPen(QColor(ui_color('text')))
        title_metrics = painter.fontMetrics()
        name = title_metrics.elidedText(os.path.basename(path), Qt.TextElideMode.ElideMiddle, text_width)
        top = center_y - (title_metrics.height() + 2 + small_metrics.height()) // 2
        painter.drawText(QRect(text_x, top, text_width, title_metrics.height()), Qt.AlignmentFlag.AlignVCenter, name)
        painter.setFont(small_font)
        painter.setPen(QColor(ui_color('text' if selected or hovered else 'muted')))
        # Show the end of long paths. The full path is in the tooltip.
        directory = small_metrics.elidedText(os.path.dirname(path), Qt.TextElideMode.ElideLeft,
                                              min(text_width, small_metrics.averageCharWidth() * 56))
        location = QRect(text_x, top + title_metrics.height() + 2, text_width, small_metrics.height())
        painter.drawText(location, Qt.AlignmentFlag.AlignVCenter, directory)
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
        self._cache_key = None
        self._cache_pixmap = None
        self.setFixedSize(180, 112)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        dpr = max(1.0, self.devicePixelRatioF())
        key = (self.width(), self.height(), dpr, current_theme().key)
        if key != self._cache_key or self._cache_pixmap is None:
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
            pm = QPixmap(max(1, round(self.width() * dpr)), max(1, round(self.height() * dpr)))
            pm.fill(Qt.GlobalColor.transparent)
            p = QPainter(pm)
            QSvgRenderer(svg.encode()).render(p, QRectF(0, 0, pm.width(), pm.height()))
            p.end()
            pm.setDevicePixelRatio(dpr)
            self._cache_pixmap = pm
            self._cache_key = key
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._cache_pixmap)
        painter.end()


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
        self._title_cache = None
        self.setAccessibleName(title)
        if task == 'more':
            self.setObjectName('homeFind')
            key_layout = QHBoxLayout(self)
            key_layout.setContentsMargins(0, 0, 10, 0)
            key_layout.addStretch()
            self.key_label = QLabel()
            self.key_label.setObjectName('homeKey')
            self.key_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            key_layout.addWidget(self.key_label, 0, Qt.AlignmentFlag.AlignVCenter)
            host.shortcut_manager.watch_hint('app.find_command', self, title)
            host.shortcut_manager.changed.connect(self.update_title)
        else:
            self.setProperty('homeTask', True)
            self.setToolTip(title)
        self.setAcceptDrops(task not in ('more', 'print'))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(44)
        # Let the containing layout determine the width, even for long translations.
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
        if self.task not in ('more', 'workflow'):
            return  # Saved workflows and quick tools use their own eliding labels.
        title = self.accessibleName()
        shortcut = self.host.shortcut_manager.label('app.find_command') if self.task == 'more' else ''
        key = (self.width(), self.LABEL_INSET, title, shortcut, self.font().key())
        if key == self._title_cache:
            return
        self._title_cache = key
        available = max(1, self.width() - self.LABEL_INSET)
        metrics = self.fontMetrics()
        if self.task == 'more':
            if self.key_label.text() != shortcut:
                self.key_label.setText(shortcut)
            space = available - metrics.horizontalAdvance(title)
            want_vis = bool(shortcut) and self.key_label.sizeHint().width() + 10 <= space
            if self.key_label.isHidden() == want_vis:
                self.key_label.setVisible(want_vis)
        elided = metrics.elidedText(title, Qt.TextElideMode.ElideRight, available)
        if self.text() != elided:
            self.setText(elided)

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
        if paths and valid and (len(paths) == 1 or self.task in ('images', 'merge', 'workflow', 'saved_workflow')):
            self.highlight(True)
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dragLeaveEvent(self, event):
        self.highlight(False)
        event.accept()

    def dropEvent(self, event):
        self.highlight(False)
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        if self.task == 'saved_workflow' and (not paths or not all(
                os.path.isabs(path) and path.lower().endswith('.pdf') for path in paths)):
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        QTimer.singleShot(0, lambda: self.run(paths))

    def run(self, paths):
        host = self.host
        if self.task == 'workflow':
            host.open_workflow(paths)
            return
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


class _QuickTool(HomeTask):
    """The whole tool is a native button, including its icon and caption."""

    def __init__(self, host, task, symbol, title):
        from app.ui import ElidedTitleLabel
        super().__init__(host, task, symbol, title)
        self.setText('')
        content = QVBoxLayout(self)
        content.setContentsMargins(2, 2, 2, 2)
        content.setSpacing(4)
        self.mark = QLabel()
        self.mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mark.setFixedSize(24, 24)
        self.name = ElidedTitleLabel()
        self.name.setTextFormat(Qt.TextFormat.PlainText)
        self.name.setObjectName('homeToolName')
        self.name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.name.setMinimumWidth(0)
        self.name.setFullText(title)
        for part in (self.name, self.mark):
            part.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        content.addStretch()
        content.addWidget(self.mark, 0, Qt.AlignmentFlag.AlignCenter)
        content.addWidget(self.name)
        content.addStretch()
        self.refresh_icon()

    def refresh_icon(self):
        if hasattr(self, 'mark'):
            self.mark.setPixmap(toolbar_icon(self.symbol, '#536762', 20).pixmap(
                QSize(20, 20), self.devicePixelRatioF()))


class _DropPaper(QWidget):
    """Show the application's document mark without opening a user's file."""

    def __init__(self):
        super().__init__()
        self._pdf = QSvgRenderer(str(Path(__file__).with_name('assets') / 'pdf.svg'), self)
        self._cache_key = None
        self._cache_pixmap = None
        self.setFixedSize(60, 60)

    def paintEvent(self, event):
        dpr = max(1.0, self.devicePixelRatioF())
        key = (self.width(), self.height(), dpr)
        if key != self._cache_key or self._cache_pixmap is None:
            pm = QPixmap(max(1, round(self.width() * dpr)), max(1, round(self.height() * dpr)))
            pm.fill(Qt.GlobalColor.transparent)
            p = QPainter(pm)
            self._pdf.render(p, QRectF(0, 0, pm.width(), pm.height()))
            p.end()
            pm.setDevicePixelRatio(dpr)
            self._cache_pixmap = pm
            self._cache_key = key
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._cache_pixmap)
        painter.end()


class _WorkflowButton(HomeTask):
    """One native target per saved workflow, including its steps and drop area."""

    def __init__(self, bar, item):
        from app.ui import ElidedTitleLabel
        self._height = 64
        super().__init__(bar.host, 'saved_workflow', 'workflow-run', item.name)
        self.bar, self.item = bar, item
        self.direct_printer = getattr(item, 'direct_printer', '')
        self.expanded = len(bar.shown) <= 2
        self.solo = len(bar.shown) == 1
        if self.expanded:
            self.setObjectName('expandedTarget')
            self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setProperty('workflowShortcut', True)
        self.setProperty('expandedFlow', self.expanded)
        self.setProperty('pairedFlow', len(bar.shown) == 2)
        self.setText('')
        tip = tr('拖入 PDF 立即执行，也可以点击选择文件。')
        if self.direct_printer:
            tip = tr('拖入直接打印，点击选文件可先预览。') + ' · ' + self.direct_printer
            self.setAccessibleName(tr('直接打印') + ' · ' + item.name)
        elif getattr(item, 'printing', False):
            tip = tr('拖入 PDF，预览后打印')
        self.setAccessibleDescription(' '.join(filter(None, (item.summary, tip))))
        self.setToolTip('<qt>' + '<br>'.join(escape(t) for t in (item.name, item.summary, tip) if t) + '</qt>')

        self.body = QVBoxLayout(self)
        if self.solo:
            self.body.setContentsMargins(8, 8, 8, 8)
        elif self.expanded:
            self.body.setContentsMargins(16, 8, 16, 8)
            self.body.addStretch()
        else:
            self.body.setContentsMargins(8, 2, 8, 2)
        self.body.setSpacing(0)
        content = QHBoxLayout()
        content.setSpacing(12)
        self.body.addLayout(content)
        self.mark = QLabel()
        self.mark.setObjectName('workflowMark')
        self.mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mark.setFixedSize(32, 32)
        content.addWidget(self.mark)
        lines = QVBoxLayout()
        lines.setSpacing(2)
        lines.addStretch()
        self.title_label = ElidedTitleLabel()
        self.description = ElidedTitleLabel()
        for label, name, value in ((self.title_label, 'workflowName', self.accessibleName()),
                                   (self.description, 'workflowDetails', item.summary)):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setObjectName(name)
            label.setFullText(value)
            lines.addWidget(label)
        lines.addStretch()
        content.addLayout(lines, 1)
        if self.expanded:
            self._add_steps()
            if self.solo:
                self._add_drop_zone()
            else:
                self.body.addStretch()
        # The whole row accepts the same click and drop actions.
        for child in self.findChildren(QWidget):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.refresh_icon()

    def _add_steps(self):
        from app.ui import ElidedTitleLabel
        self.step_list = QWidget()
        self.step_list.setObjectName('workflowSteps')
        steps = QVBoxLayout(self.step_list)
        steps.setContentsMargins(4, 0, 0, 0)
        steps.setSpacing(0)
        labels = self.item.step_labels
        # Long flows keep their existing one-line summary and full tooltip.
        if len(labels) <= 6:
            for i, name in enumerate(labels, 1):
                row = QHBoxLayout()
                row.setSpacing(16)
                index = QLabel(str(i))
                index.setObjectName('workflowIndex')
                index.setAlignment(Qt.AlignmentFlag.AlignCenter)
                index.setFixedSize(24, 24)
                title = ElidedTitleLabel()
                title.setTextFormat(Qt.TextFormat.PlainText)
                title.setObjectName('workflowStep')
                title.setFullText(name)
                row.addWidget(index, 0, Qt.AlignmentFlag.AlignVCenter)
                row.addWidget(title, 1)
                steps.addLayout(row)
        self.body.addWidget(self.step_list)

    def _add_drop_zone(self):
        from app.ui import ElidedTitleLabel
        self.zone = QFrame()
        self.zone.setObjectName('flowDropZone')
        zone = QVBoxLayout(self.zone)
        zone.setContentsMargins(8, 4, 8, 4)
        zone.setSpacing(8)
        zone.addStretch()
        self.paper = _DropPaper()
        zone.addWidget(self.paper, 0, Qt.AlignmentFlag.AlignHCenter)
        self.drop_title = ElidedTitleLabel()
        self.drop_help = ElidedTitleLabel()
        title = tr('拖入 PDF，预览后打印') if getattr(self.item, 'printing', False) else tr('拖入 PDF 立即执行')
        if self.direct_printer:
            title = tr('拖入 PDF 直接打印')
        detail = tr('点击选文件可先预览') if self.direct_printer else tr('或点击选择文件')
        for widget, name, title in ((self.drop_title, 'flowDropTitle', title),
                                    (self.drop_help, 'flowDropHelp', detail)):
            widget.setObjectName(name)
            widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
            widget.setFullText(title)
            zone.addWidget(widget)
        zone.addStretch()
        self.body.addWidget(self.zone, 1)

    def paintEvent(self, event):
        if not self.expanded:
            super().paintEvent(event)
            return
        # Child widgets draw all of the content. Give both layouts one outline,
        # with the same geometry for idle, hover, keyboard focus and file drag.
        area = self.zone.geometry() if self.solo else self.rect().adjusted(0, 4, 0, -4)
        role = 'strong_border'
        if self.property('drop') or self.isDown():
            role = 'accent_pressed'
        elif self.underMouse() or self.hasFocus():
            role = 'accent'
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Align both boundaries to physical pixels. At fractional DPI, snapping
        # only the origin leaves different coverage on the opposite edges.
        device = painter.deviceTransform()
        outer = device.mapRect(QRectF(area))
        outer.setCoords(ceil(outer.left()), ceil(outer.top()), floor(outer.right()), floor(outer.bottom()))
        width = max(1, round(self.devicePixelRatioF()))
        radius = min(round(12 * self.devicePixelRatioF()), outer.width() / 2, outer.height() / 2)
        if radius > width:
            ring = QPainterPath()
            ring.setFillRule(Qt.FillRule.OddEvenFill)
            ring.addRoundedRect(outer, radius, radius)
            ring.addRoundedRect(outer.adjusted(width, width, -width, -width), radius - width, radius - width)
            painter.fillPath(device.inverted()[0].map(ring), QColor(ui_color(role)))
        painter.end()

    def refresh_icon(self):
        if hasattr(self, 'mark'):
            color = '#FFFFFF' if self.expanded else '#0F766E'
            self.mark.setPixmap(toolbar_icon(self.symbol, color, 20).pixmap(
                QSize(20, 20), self.devicePixelRatioF()))

    def fit_height(self, height):
        cache_key = (height, self.title_label.font().key())
        if getattr(self, '_fit_height_key', None) == cache_key and self.minimumHeight() == height and self.maximumHeight() == height:
            return
        self._fit_height_key = cache_key
        self._height = height
        text_height = self.title_label.fontMetrics().height() + self.description.fontMetrics().height() + 2
        show_summary = bool(self.item.summary) and height >= text_height + 8
        if self.expanded:
            gap = 16 if self.solo else 12
            if self.body.spacing() != gap:
                self.body.setSpacing(gap)
            count = self.step_list.layout().count()
            # Allow space for the title, padding, and (only for a single workflow)
            # the separate file-drop cue. Never compress individual text rows.
            available = height - 32 - gap - (20 if self.solo else 32)
            budget = available - (gap + 96 if self.solo else 0)
            line = min(40 if self.solo else 36, budget // max(1, count))
            show_steps = count > 0 and line >= 28
            if self.step_list.isHidden() == show_steps:
                self.step_list.setVisible(show_steps)
            show_summary = show_summary and not show_steps
            if show_steps:
                step_h = count * line
                if self.step_list.minimumHeight() != step_h or self.step_list.maximumHeight() != step_h:
                    self.step_list.setFixedHeight(step_h)
                available -= step_h + gap
            elif show_summary:
                available -= max(0, text_height - 32)
            if self.solo:
                want_paper = available >= 160
                want_help = available >= 80
                if self.paper.isHidden() == want_paper:
                    self.paper.setVisible(want_paper)
                if self.drop_help.isHidden() == want_help:
                    self.drop_help.setVisible(want_help)
        if self.description.isHidden() == show_summary:
            self.description.setVisible(show_summary)
        if self.minimumHeight() != height or self.maximumHeight() != height:
            self.setFixedHeight(height)

    def sizeHint(self):
        return QSize(100, self._height)

    def minimumSizeHint(self):
        return self.sizeHint()

    def run(self, paths):
        if self.bar.running:
            return
        self.bar.running = True
        try:
            shortcut = self.item
            if paths and self.direct_printer:
                from dataclasses import replace
                shortcut = replace(self.item, home_drop=True)
            if not paths:
                paths, _ = QFileDialog.getOpenFileNames(self.host, self.item.name, '', 'PDF (*.pdf)')
            if paths:
                self.host.open_workflow(paths, shortcut=shortcut)
        finally:
            self.bar.running = False

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        choose = menu.addAction(tr('选择 PDF…'))
        edit = menu.addAction(tr('输出设置') + '…')
        export = menu.addAction(tr('导出分享…'))
        hide = menu.addAction(tr('从首页隐藏'))
        action = menu.exec(event.globalPos())
        menu.deleteLater()
        if action is choose:
            self.run([])
        elif action is edit:
            self.host.open_workflow([], shortcut=self.item)
        elif action is export:
            from app.workflowtransfer import export_shortcut
            export_shortcut(self.bar.host, self.item)
        elif action is hide:
            self.bar.set_shown(self.item, False)


class _HomeWorkflows(QWidget):
    """Keep the launcher fixed and scroll only the user's saved drop targets."""
    VISIBLE_TARGETS = 6

    def __init__(self, host, launcher):
        from app.ui import ElidedTitleLabel
        super().__init__()
        self.host = host
        self.setObjectName('homeWorkflows')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
        self.setMinimumWidth(350)
        self.setMaximumWidth(460)
        self.running = False
        self.items, self.shown = [], []
        self.setAccessibleName(tr('常用工作流'))
        layout = QVBoxLayout(self)
        layout.setSpacing(0)
        layout.setContentsMargins(14, 12, 14, 14)
        self.launcher = launcher
        launcher.setObjectName('homeWorkflowsAction')
        self.amount = QLabel()
        self.amount.setObjectName('workflowCount')
        self.amount.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.manage = QPushButton(tr('选择常用流程'))
        self.manage.setAccessibleName(self.manage.text())
        self.manage.setFixedHeight(34)
        self.manage.setObjectName('homeManage')
        self.manage.setCursor(Qt.CursorShape.PointingHandCursor)
        self.manage.setToolTip(tr('选择要在首页显示的工作流。隐藏不会删除流程。'))
        self.manage.clicked.connect(self.show_menu)
        layout.addStretch()
        heading = QHBoxLayout()
        heading.setSpacing(2)
        heading.addStretch(0)
        heading.addWidget(launcher)
        heading.addWidget(self.amount, 0, Qt.AlignmentFlag.AlignVCenter)
        heading.addStretch()
        heading.addWidget(self.manage)
        layout.addLayout(heading)
        self.heading = heading
        self.hint = ElidedTitleLabel()
        self.hint.setObjectName('homeSubtitle')
        self.hint.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.hint)
        layout.addSpacing(8)
        self.empty = QLabel(tr('在「我的工作流」里保存常用操作，下次把 PDF 拖到这里就能运行。'))
        self.empty.setObjectName('workflowEmpty')
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setContentsMargins(14, 10, 14, 10)
        layout.addWidget(self.empty)
        self.scroll = QScrollArea()
        self.scroll.setObjectName('workflowScroll')
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.scroll.setAccessibleName(tr('常用工作流'))
        self.list_body = QWidget()
        self.list_body.setObjectName('workflowList')
        self.row = QVBoxLayout(self.list_body)
        self.row.setContentsMargins(0, 0, 0, 0)
        # No uncovered strips between drop targets. Spacing belongs inside each row.
        self.row.setSpacing(0)
        self.row.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.scroll.setWidget(self.list_body)
        layout.addWidget(self.scroll)
        layout.addStretch()
        self._fit_key = None
        self._launcher_icon_key = None
        self._manage_compact = None
        theme_manager().changed.connect(self._fit)

    def refresh(self):
        from app import workflowlibrary
        old_keys = {item.key for item in self.items}
        try:
            saved = workflowlibrary.saved_workflows()
        except (OSError, ValueError):
            saved = []
        self.items = [*saved, *workflowlibrary.builtin_workflows()]
        prefs = self.host._window_settings
        if self.items:
            prefs.sync()
        previous_items = self.shown
        self.shown = [item for item in self.items
                      if workflowlibrary.show_shortcut(prefs, item, has_saved=bool(saved))]
        self.amount.setText(str(len(self.shown)))
        self.amount.setVisible(bool(self.shown))
        self.hint.setVisible(len(self.shown) >= 2)
        self.empty.setVisible(not self.shown)
        self.empty.setText(tr('选择要在首页显示的工作流。隐藏不会删除流程。'))
        self.manage.setVisible(True)
        alone = not self.items
        if self.launcher.property('standalone') != alone:
            self.launcher.setProperty('standalone', alone)
            self.launcher.style().unpolish(self.launcher)
            self.launcher.style().polish(self.launcher)
        self.layout().setStretch(0, 1 if alone else 0)
        self.layout().setStretch(self.layout().count() - 1, 1)
        self.heading.setStretch(0, 1 if alone else 0)
        self.heading.setStretch(3, 1)
        self.scroll.setVisible(bool(self.shown))
        if self.shown != previous_items:
            self._fit_key = None
            while self.row.count():
                previous = self.row.takeAt(0).widget()
                previous.hide()
                previous.deleteLater()
            for item in self.shown:
                self.row.addWidget(_WorkflowButton(self, item))
            # A refresh creates new native buttons. Keep them ahead of the footer.
            if self.shown:
                previous = self.manage
                for i in range(self.row.count()):
                    button = self.row.itemAt(i).widget()
                    QWidget.setTabOrder(previous, button)
                    previous = button
            if old_keys:
                added = next((item for item in self.shown if item.key not in old_keys), None)
                if added:
                    self.reveal(added)
        self._fit()

    def reveal(self, item):
        def scroll_to_item():
            if item in self.shown:
                self.scroll.verticalScrollBar().setValue(self.shown.index(item) * self._row_height)
        QTimer.singleShot(0, scroll_to_item)

    def set_shown(self, item, shown):
        prefs = self.host._window_settings
        from app import workflowlibrary
        if not workflowlibrary.set_shortcut_visible(prefs, item, shown):
            QMessageBox.warning(self, tr('常用工作流'), tr('无法保存首页显示设置。'))
        self.refresh()
        if shown:
            self.reveal(item)

    def show_menu(self):
        menu = CommandMenu(self)
        menu.setToolTipsVisible(True)
        add = menu.addAction(tr('导入工作流…'))
        share = CommandMenu.add_to(menu, tr('导出分享'))
        share.setEnabled(bool(self.items))
        share.setToolTipsVisible(True)
        exports = {}
        selected = {item.key for item in self.shown}
        entries = {}
        section = None
        for item in self.items:
            builtin = item.path is None
            if builtin != section:
                menu.addSection(tr('内置模板') if builtin else tr('勾选要在首页显示的工作流'))
                share.addSection(tr('内置模板') if builtin else tr('我的工作流'))
                section = builtin
            label = item.name + ' · ' + item.step_labels[0] if builtin and len(item.step_labels) > 1 else item.name
            title = menu.fontMetrics().elidedText(label, Qt.TextElideMode.ElideMiddle, 410)
            action = menu.addAction(title.replace('&', '&&'))
            action.setToolTip('<qt>' + escape(label) + '</qt>')
            action.setCheckable(True)
            action.setChecked(item.key in selected)
            entries[action] = item
            export = share.addAction(title.replace('&', '&&'))
            export.setToolTip(action.toolTip())
            exports[export] = item
        action = menu.exec(_menu_anchor(self.manage, menu))
        if action is add:
            from app.workflowtransfer import import_template
            path = import_template(self.host)
            if path:
                self.refresh()
                added = next((item for item in self.shown if item.path == path), None)
                if added:
                    self.reveal(added)
        elif action in exports:
            from app.workflowtransfer import export_shortcut
            export_shortcut(self.host, exports[action])
        elif action in entries:
            self.set_shown(entries[action], action.isChecked())
        menu.deleteLater()

    def _fit(self):
        # Allocate the viewport first. A larger font must never push the sixth
        # named workflow below the fold just to make room for a description.
        w, h = self.width(), self.height()
        count = self.row.count()
        has_items = bool(self.items)
        theme_key = current_theme().key
        font_scale = current_font_scale()
        hint_visible = not self.hint.isHidden()
        fit_key = (w, h, count, has_items, theme_key, font_scale, hint_visible)
        if fit_key == self._fit_key:
            return
        self._fit_key = fit_key
        compact = h < 460
        inset = 12 if compact else 16
        top_m = 10 if compact else 16
        lay = self.layout()
        m = lay.contentsMargins()
        if (m.left(), m.top(), m.right(), m.bottom()) != (inset, top_m, inset, inset):
            lay.setContentsMargins(inset, top_m, inset, inset)
        width = w - 2 * inset
        self.launcher.LABEL_INSET = 32 if has_items else 58
        icon_key = (has_items, theme_key)
        if icon_key != self._launcher_icon_key:
            self._launcher_icon_key = icon_key
            self.launcher.setIcon(toolbar_icon('layout-grid', '#0F766E' if has_items else '#FFFFFF', 18))
        title_width = self.launcher.fontMetrics().horizontalAdvance(self.launcher.accessibleName())
        title_width += self.launcher.LABEL_INSET + 2
        launcher_h = 34 if has_items else 44
        self.launcher.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if self.launcher.minimumWidth() != title_width or self.launcher.maximumWidth() != title_width or self.launcher.minimumHeight() != launcher_h or self.launcher.maximumHeight() != launcher_h:
            self.launcher.setFixedSize(title_width, launcher_h)
        self.launcher.update_title()
        if self.manage.minimumHeight() != 34 or self.manage.maximumHeight() != 34:
            self.manage.setFixedHeight(34)
        manage_width = self.manage.fontMetrics().horizontalAdvance(self.manage.accessibleName()) + 20
        manage_compact = (title_width + self.amount.sizeHint().width() + manage_width + 8 > width)
        if self._manage_compact != (manage_compact, theme_key):
            self._manage_compact = (manage_compact, theme_key)
            if manage_compact:
                self.manage.setText('')
                self.manage.setIcon(toolbar_icon('more-horizontal', '#0F766E', 18))
            else:
                self.manage.setText(self.manage.accessibleName())
                self.manage.setIcon(QIcon())
        long_hint = tr('拖入 PDF 立即执行，右键可改输出设置。')
        hint_width = self.hint.fontMetrics().horizontalAdvance(long_hint) + 20
        self.hint.setFullText(long_hint if hint_width <= width else tr('拖入 PDF 立即执行'))
        hint_h = max(21, self.hint.fontMetrics().height() + 4)
        if self.hint.contentsMargins().left() != 4:
            self.hint.setContentsMargins(4, 0, 0, 0)
        if self.hint.minimumHeight() != hint_h or self.hint.maximumHeight() != hint_h:
            self.hint.setFixedHeight(hint_h)
        room = h - top_m - inset - launcher_h - 8
        if hint_visible:
            room -= hint_h
        preferred = max(64, scaled_font_pixels(72))
        capacity = max(self.VISIBLE_TARGETS, room // preferred)
        visible = min(count, capacity)
        # One or two workflows share the entire drop area. For larger lists
        # cap row height to keep the list scannable, reserving six slots first.
        self._row_height = max(38, room // max(1, visible))
        if count > 2:
            self._row_height = min(self._row_height, max(88, preferred) if count < 6 else preferred)
        for i in range(count):
            self.row.itemAt(i).widget().fit_height(self._row_height)
        body_h = count * self._row_height
        scroll_h = visible * self._row_height
        if self.list_body.minimumHeight() != body_h or self.list_body.maximumHeight() != body_h:
            self.list_body.setFixedHeight(body_h)
        if self.scroll.minimumHeight() != scroll_h or self.scroll.maximumHeight() != scroll_h:
            self.scroll.setFixedHeight(scroll_h)
        vbar = self.scroll.verticalScrollBar()
        if vbar.singleStep() != self._row_height:
            vbar.setSingleStep(self._row_height)
        if count <= visible and vbar.value() != 0:
            vbar.setValue(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size() != event.oldSize():
            parent = self.parentWidget()
            home = parent.parentWidget() if parent is not None else None
            if not getattr(home, '_fitting', False):
                self._fit()


class ReadingHome(QWidget):
    """A document list and a separate workspace for tools and saved workflows."""

    def __init__(self, host):
        super().__init__()
        self.setObjectName('readingHome')
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        set_theme_style(self, HOME_STYLE)
        self.host = host
        outer = QVBoxLayout(self)
        outer.setSpacing(0)

        self.header = QHBoxLayout()
        self.header.setSpacing(12)
        self._brand = brand_icon()
        self.logo = QLabel()
        self.logo.setFixedSize(36, 36)
        self.header.addWidget(self.logo)
        self.title = QLabel(APP_NAME)
        self.title.setObjectName('homeTitle')
        self.header.addWidget(self.title)
        self.header.addStretch()
        self.find_button = HomeTask(host, 'more', 'search', tr('查找功能'))
        self.find_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.open_button = QPushButton(tr('打开文件'))
        self.open_button.setObjectName('homeOpen')
        self.open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_button.setIconSize(QSize(18, 18))
        self.open_button.setAccessibleName(tr('打开 PDF、OFD 和图片'))
        host.shortcut_manager.watch_hint('file.open', self.open_button, tr('打开或拖入 PDF、OFD 和图片'))
        self.open_button.clicked.connect(host.open_files)
        self.header.addWidget(self.find_button)
        self.header.addWidget(self.open_button)
        outer.addLayout(self.header)

        self.toolbox = QFrame()
        self.toolbox.setObjectName('homeToolsPanel')
        self.toolbox.setAccessibleName(tr('快捷工具'))
        self.shortcuts = self.toolbox
        self.task_rows = QHBoxLayout(self.toolbox)
        self.task_rows.setSpacing(2)
        self.tasks = []
        for task, symbol, title in (
                ('merge', 'merge-files', tr('合并文件')),
                ('split', 'split-file', tr('拆分文件')),
                ('compress', 'compress-pdf', tr('压缩 PDF')),
                ('images', 'image', tr('图片转 PDF')),
                ('ocr', 'scan-text', tr('文字识别')),
                ('print', 'print', tr('批量打印'))):
            button = _QuickTool(host, task, symbol, title)
            self.tasks.append(button)
            self.task_rows.addWidget(button)
        self.named_split = _QuickTool(host, 'named_split', 'text-edit', tr('识别命名并拆分'))
        self.task_rows.addWidget(self.named_split)
        outer.addWidget(self.toolbox)

        self.content = QFrame()
        self.content.setObjectName('homeContent')
        body = QHBoxLayout(self.content)
        body.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.content, 1)
        self.recent = RecentFiles(host)
        body.addWidget(self.recent, 61)
        self.empty_view = QFrame()
        self.empty_view.setObjectName('homeDropPanel')
        empty = QVBoxLayout(self.empty_view)
        empty.setSpacing(20)
        empty.addStretch()
        self.picture = _PaperFolder()
        empty.addWidget(self.picture, 0, Qt.AlignmentFlag.AlignHCenter)
        self.subtitle = QLabel(tr('打开或拖入 PDF、OFD 和图片'))
        self.subtitle.setObjectName('homeDropText')
        self.subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle.setWordWrap(True)
        empty.addWidget(self.subtitle)
        empty.addStretch()
        body.addWidget(self.empty_view, 61)
        self.workflow = HomeTask(host, 'workflow', 'layout-grid', tr('我的工作流'))
        self.saved_workflows = _HomeWorkflows(host, self.workflow)
        body.addWidget(self.saved_workflows, 39)

        # All five links stay on the page, including at minimum window size.
        from app.pagetoolsui import ElidedButton
        self.footer = QWidget()
        self.footer.setObjectName('homeFooter')
        self.footer.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        links = QHBoxLayout(self.footer)
        links.setSpacing(8)
        self.footer_actions = []
        for action in (host.about_action, host.quick_start_action, host.feature_overview_action,
                       host.contribution_action, host.support_action):
            official = action is host.about_action
            button = ElidedButton(tr('免费开源 · 无需激活 · 官方下载') if official else action.text())
            if official:
                self.official_link = button
                button.setObjectName('homeOfficial')
            if action is host.support_action:
                button.setObjectName('homeSupport')
            button.setProperty('homeLink', True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(action.trigger)
            self.footer_actions.append(button)
            links.addWidget(button, 1)
            if official:
                self.update_link = QPushButton()
                self.update_link.setObjectName('homeUpdate')
                self.update_link.setProperty('homeLink', True)
                self.update_link.setCursor(Qt.CursorShape.PointingHandCursor)
                self.update_link.clicked.connect(host.show_updates)
                self.update_link.hide()
                links.addWidget(self.update_link)
                links.addStretch()
        outer.addWidget(self.footer)
        self._fitting = False
        self._brand_icon_key = None
        self._actions_fit_key = None
        self._tools_fit_key = None
        self._footer_fit_key = None
        host.reading_history.enabled_changed.connect(self.sync_home)
        host.reading_history.changed.connect(self.sync_home)
        theme_manager().changed.connect(self._on_theme_changed)
        self._watcher = _history_watcher(self, host.reading_history)
        self._sync_brand_icons()
        self.sync_home()

    def _on_theme_changed(self, *_args):
        self._actions_fit_key = None
        self._tools_fit_key = None
        self._footer_fit_key = None
        self._sync_brand_icons()
        self._fit_actions()

    def _sync_brand_icons(self):
        key = (self.devicePixelRatioF(), current_theme().key)
        if key == self._brand_icon_key:
            return
        self._brand_icon_key = key
        self.logo.setPixmap(self._brand.pixmap(QSize(36, 36), key[0]))
        self.open_button.setIcon(toolbar_icon('document-open', '#FFFFFF', 18))

    def changeEvent(self, event):
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            self._sync_brand_icons()
        super().changeEvent(event)

    def sync_home(self):
        history = self.host.reading_history
        empty = not (history.enabled and history.entries)
        if self.content.property('empty') == empty:
            return
        self.content.setProperty('empty', empty)
        self.empty_view.setVisible(empty)
        self.recent.setVisible(not empty)
        self._actions_fit_key = None
        self._fit_actions()

    def _fit_actions(self):
        if self._fitting:
            return
        w, h = self.width(), self.height()
        font_scale = current_font_scale()
        theme_key = current_theme().key
        update_vis = not self.update_link.isHidden()
        key = (w, h, font_scale, theme_key, update_vis, self.update_link.accessibleName() if update_vis else '')
        if key == self._actions_fit_key:
            return
        self._actions_fit_key = key
        self._fitting = True
        try:
            short = h < 665
            margin = max(20 if short else 28, (w - 1240) // 2)
            usable = w - 2 * margin
            outer = self.layout()
            om = outer.contentsMargins()
            if om.left() != margin or om.right() != margin or om.top() != 0 or om.bottom() != 0:
                outer.setContentsMargins(margin, 0, margin, 0)
            pad = 12 if short else 18
            hm = self.header.contentsMargins()
            if hm.top() != pad or hm.bottom() != pad:
                self.header.setContentsMargins(0, pad, 0, pad)
            size = 40 if short else 42
            open_w = max(144, self.open_button.sizeHint().width() + 16)
            if (self.open_button.minimumWidth() != open_w or self.open_button.maximumWidth() != open_w
                    or self.open_button.minimumHeight() != size or self.open_button.maximumHeight() != size):
                self.open_button.setFixedSize(open_w, size)
            find_w = min(usable // 3, max(208, scaled_font_pixels(210)))
            if (self.find_button.minimumWidth() != find_w or self.find_button.maximumWidth() != find_w
                    or self.find_button.minimumHeight() != size or self.find_button.maximumHeight() != size):
                self.find_button.setFixedSize(find_w, size)
            self.find_button.update_title()

            gap = 12 if short else 16
            body = self.content.layout()
            if body.spacing() != gap:
                body.setSpacing(gap)
            if body.contentsMargins().top() != gap:
                body.setContentsMargins(0, gap, 0, 0)
            wf_min = max(350, scaled_font_pixels(315))
            if self.saved_workflows.minimumWidth() != wf_min:
                self.saved_workflows.setMinimumWidth(wf_min)
            if self.saved_workflows.maximumWidth() != 460:
                self.saved_workflows.setMaximumWidth(460)
            self._fit_footer(short, usable)
            self._fit_tools(short, usable)
            rec_lay = self.recent.layout()
            rec_top = 10 if short else 16
            rec_sp = 6 if short else 8
            if rec_lay.contentsMargins().top() != rec_top:
                rec_lay.setContentsMargins(16, rec_top, 16, 10)
            if rec_lay.spacing() != rec_sp:
                rec_lay.setSpacing(rec_sp)
            # 同步激活外层与内容区布局，确保 Windows WM_SIZE 同步绘制首帧即落位，消除居中留白回弹晃动。
            outer.activate()
            body.activate()
            if self.toolbox.layout() is not None:
                self.toolbox.layout().activate()
            if self.footer.layout() is not None:
                self.footer.layout().activate()
            self.saved_workflows._fit()
            self.recent.fit_options()
            self.recent.files.fit_rows()
            if self.saved_workflows.layout() is not None:
                self.saved_workflows.layout().activate()
            if self.recent.layout() is not None:
                self.recent.layout().activate()
        finally:
            self._fitting = False

    def _fit_tools(self, short, usable):
        # One line of tools. Give longer captions their share first, then
        # distribute the remaining space evenly across the shorter actions.
        t_key = (short, usable, current_font_scale())
        if t_key == self._tools_fit_key:
            return
        self._tools_fit_key = t_key
        v_pad = 4 if short else 6
        if self.task_rows.contentsMargins().top() != v_pad:
            self.task_rows.setContentsMargins(8, v_pad, 8, v_pad)
        tools = [*self.tasks, self.named_split]
        room = usable - 16 - self.task_rows.spacing() * (len(tools) - 1)
        titles = [b.accessibleName() for b in tools]
        metrics = tools[0].name.fontMetrics()
        widths = [metrics.horizontalAdvance(name) + 18 for name in titles]
        if sum(widths) > room:
            brief = [tr('合并'), tr('拆分'), tr('压缩'), tr('图片转 PDF'), tr('文字识别'),
                     tr('批量打印'), tr('命名并拆分')]
            for i in sorted(range(len(tools)), key=lambda i: widths[i], reverse=True):
                smaller = metrics.horizontalAdvance(brief[i]) + 18
                if smaller < widths[i]:
                    titles[i], widths[i] = brief[i], smaller
                if sum(widths) <= room:
                    break
        fits = sum(widths) <= room
        left = len(tools)
        tool_h = max(58 if short else 66, metrics.height() + 38)
        uniform = fits and max(widths) <= room // left
        if uniform:
            for i in range(left):
                if self.task_rows.stretch(i) != 1:
                    self.task_rows.setStretch(i, 1)
                tools[i].name.setFullText(titles[i])
                if tools[i].minimumHeight() != tool_h or tools[i].maximumHeight() != tool_h:
                    tools[i].setFixedHeight(tool_h)
        else:
            for i in sorted(range(left), key=lambda i: widths[i], reverse=True):
                share = max(room // left, widths[i]) if fits else widths[i]
                if self.task_rows.stretch(i) != share:
                    self.task_rows.setStretch(i, share)
                room -= share
                left -= 1
                tools[i].name.setFullText(titles[i])
                if tools[i].minimumHeight() != tool_h or tools[i].maximumHeight() != tool_h:
                    tools[i].setFixedHeight(tool_h)

    def _fit_footer(self, short, usable):
        update = self.update_link
        show_update = not update.isHidden()
        f_key = (short, usable, show_update, update.accessibleName() if show_update else '', current_font_scale(), current_theme().key)
        if f_key == self._footer_fit_key:
            return
        self._footer_fit_key = f_key
        links = self.footer.layout()
        top_m, bot_m = (8, 6) if short else (12, 9)
        fm = links.contentsMargins()
        if fm.top() != top_m or fm.bottom() != bot_m:
            links.setContentsMargins(0, top_m, 0, bot_m)
        titles = [button.toolTip() for button in self.footer_actions]
        available = usable - fm.left() - fm.right()
        available -= links.spacing() * (len(titles) - 1)

        def footer_width():
            return sum(b.fontMetrics().horizontalAdvance(t) + (42 if b.objectName() == 'homeSupport' else 24)
                       for b, t in zip(self.footer_actions, titles))

        update_width = update.fontMetrics().horizontalAdvance(update.accessibleName()) + 20 if show_update else 0
        if show_update:
            available -= update_width + links.spacing()
        # Keep all five destinations visible, including on narrow translations.
        if footer_width() > available:
            titles[0] = tr('官方下载')
        if footer_width() > available:
            titles[2] = tr('全部功能')
        btn_h = 34 if short else 36
        if show_update:
            compact = footer_width() > available
            if compact:
                available += update_width - 34
            want_text = '' if compact else update.accessibleName()
            if update.text() != want_text:
                update.setText(want_text)
            update.setIcon(toolbar_icon('refresh-cw', '#0F766E', 17) if compact else QIcon())
            uw = 34 if compact else update_width
            if update.minimumWidth() != uw or update.maximumWidth() != uw or update.minimumHeight() != btn_h:
                update.setFixedSize(uw, btn_h)
        if footer_width() > available:
            titles[1] = tr('帮助')
        if footer_width() > available:
            titles[2] = tr('功能')
        for button, title in zip(self.footer_actions, titles):
            if button.accessibleName() != title:
                button.setAccessibleName(title)
            padding = 42 if button.objectName() == 'homeSupport' else 24
            natural = button.fontMetrics().horizontalAdvance(title) + padding
            if button.maximumWidth() != natural:
                button.setMaximumWidth(natural)
            if button.minimumHeight() != btn_h or button.maximumHeight() != btn_h:
                button.setFixedHeight(btn_h)
            idx = links.indexOf(button)
            if idx >= 0 and links.stretch(idx) != natural:
                links.setStretch(idx, natural)
            button.fit_text()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size() != event.oldSize():
            self._fit_actions()

    def refresh_workflows(self):
        self.saved_workflows.refresh()
        self._actions_fit_key = None
        self._fit_actions()

    def _set_home_notice(self, active):
        notice = getattr(self.host, 'update_notice_button', None)
        if notice is not None and not sip.isdeleted(notice):
            available = getattr(self.host, '_update_notice_available', False)
            notice.setVisible(available and not active)
            if notice.property('onHome') != active:
                notice.setProperty('onHome', active)
                notice.style().unpolish(notice)
                notice.style().polish(notice)
                notice.updateGeometry()
            self.update_link.setAccessibleName(notice.text())
            self.update_link.setToolTip(notice.text())
            self.update_link.setVisible(available and active)
            if active:
                self._fit_footer(self.height() < 665, self.contentsRect().width())

    def showEvent(self, event):
        self._set_home_notice(True)
        self.host.reading_history.refresh()
        self.sync_home()
        self.refresh_workflows()
        self._watcher.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._set_home_notice(False)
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


class _HomeFileDelegate(QStyledItemDelegate):
    """Use the cached metadata. Painting the home page never opens a document."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._font_cache = None
        self._color_cache = None

    def _fonts(self, base_font):
        key = (base_font.key(), current_font_scale())
        if self._font_cache is not None and self._font_cache[0] == key:
            return self._font_cache[1]
        f13 = QFont(base_font)
        f13.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        f13.setPixelSize(scaled_font_pixels(13, key[1]))
        f13.setWeight(QFont.Weight.Normal)
        m13 = QFontMetrics(f13)
        f12 = QFont(f13)
        f12.setPixelSize(scaled_font_pixels(12, key[1]))
        m12 = QFontMetrics(f12)
        f15 = QFont(f13)
        f15.setPixelSize(scaled_font_pixels(15, key[1]))
        f15.setWeight(QFont.Weight.Medium)
        m15 = QFontMetrics(f15)
        bundle = (f13, m13, f12, m12, f15, m15)
        self._font_cache = (key, bundle)
        return bundle

    def _colors(self):
        key = current_theme().key
        if self._color_cache is not None and self._color_cache[0] == key:
            return self._color_cache[1]
        bundle = (
            QColor(ui_color('#1E293B')),
            QColor(ui_color('#536762')),
            QPen(QColor(ui_color('accent')), 1.5),
            QColor(ui_color('selected')),
            QColor(ui_color('hover')),
        )
        self._color_cache = (key, bundle)
        return bundle

    def paint(self, painter, option, index):
        path = index.data(Qt.ItemDataRole.UserRole)
        if not path:
            return
        painter.save()
        painter.setClipRect(option.rect)
        area = option.rect.adjusted(2, 2, -2, -2)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        focus = bool(option.state & QStyle.StateFlag.State_HasFocus)
        ink, muted, focus_pen, selected_bg, hover_bg = self._colors()
        if selected or hovered or focus:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(focus_pen if focus else Qt.PenStyle.NoPen)
            painter.setBrush(selected_bg if selected else hover_bg)
            painter.drawRoundedRect(QRectF(area), 8, 8)
        bounds = area.adjusted(6, 0, -8, 0)
        cy = bounds.center().y()
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        f13, page_metrics, f12, metrics, f15, title_metrics = self._fonts(option.font)
        painter.setFont(f13)
        page = tr('第 {p0} 页', p0=(index.data(Qt.ItemDataRole.UserRole + 1) or 0) + 1)
        page_width = min(max(60, page_metrics.horizontalAdvance(page) + 4), bounds.width() // 3)
        page_rect = QRect(bounds.right() - page_width + 1, bounds.top(), page_width, bounds.height())
        painter.setPen(ink if selected else muted)
        painter.drawText(page_rect, right, page_metrics.elidedText(page, Qt.TextElideMode.ElideRight, page_width))

        name = os.path.basename(path)
        x = bounds.left()
        width = _history_text_width(painter, index, x, page_rect.left() - 12, cy)
        painter.setFont(f15)
        top = cy - (title_metrics.height() + metrics.height() + 2) // 2
        title_rect = QRect(x, top, width, title_metrics.height())
        painter.setPen(ink)
        painter.drawText(title_rect, left, title_metrics.elidedText(name, Qt.TextElideMode.ElideMiddle, width))
        painter.setFont(f12)
        painter.setPen(ink if selected else muted)
        folder = index.data(Qt.ItemDataRole.UserRole + 3) or os.path.dirname(path)
        location = QRect(x, title_rect.bottom()+3, width, metrics.height())
        painter.drawText(location, left, metrics.elidedText(folder, Qt.TextElideMode.ElideLeft, width))
        painter.restore()


class _HomeFiles(QListWidget):
    def __init__(self):
        super().__init__()
        self._fit_rows_key = None
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)

    def fit_rows(self):
        count = self.count()
        if not count:
            return
        # Fit a whole number of rows. Short lists keep a normal rhythm.
        height = self.viewport().height()
        scale = current_font_scale()
        key = (height, count, scale)
        if key == self._fit_rows_key:
            return
        self._fit_rows_key = key
        minimum = max(48, scaled_font_pixels(50, scale))
        slots = max(1, height // minimum)
        step = min(max(minimum, scaled_font_pixels(66, scale)), max(minimum, height // min(slots, count)))
        if self.item(0).sizeHint().height() != step:
            hint = QSize(0, step)
            for i in range(count):
                self.item(i).setSizeHint(hint)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_rows()


class RecentFiles(QFrame):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setObjectName('homeRecentPanel')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 18, 26, 12)
        layout.setSpacing(8)
        header = QHBoxLayout()
        title = QLabel(tr('最近阅读'))
        title.setObjectName('homeSectionTitle')
        title.setFixedHeight(34)
        title.setContentsMargins(6, 0, 0, 0)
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
        for action in (self.pin, self.manage):
            action.setFixedHeight(34)
            action.setCursor(Qt.CursorShape.PointingHandCursor)
        self.files = _HomeFiles()
        self.files.setObjectName('homeRecentList')
        self.files.setItemDelegate(_HomeFileDelegate(self.files))
        self.files.setUniformItemSizes(True)
        self.files.setMouseTracking(True)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.files.setAccessibleName(tr('最近阅读，单击打开，最多显示 10 条'))
        self.files.setCursor(Qt.CursorShape.PointingHandCursor)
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
        self.options = footer = QHBoxLayout()
        self.resume = SettingSwitch(tr('启动时继续上次阅读'))
        self.resume.setObjectName('homeResume')
        self.resume.toggled.connect(lambda enabled: host._window_settings.setValue('reading/resumeLast', enabled))
        footer.addWidget(self.resume)
        footer.addStretch()
        self.privacy = privacy = QLabel(tr('本机处理文件，在线翻译会发送待译文字'))
        privacy.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        privacy.setWordWrap(True)
        privacy.setObjectName('homePrivacy')
        footer.addWidget(privacy, 2)
        layout.addLayout(footer)
        self._options_stacked = None
        host.reading_history.changed.connect(self.refresh_if_visible)
        self.refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        parent = self.parentWidget()
        home = parent.parentWidget() if parent is not None else None
        if not getattr(home, '_fitting', False):
            self.fit_options()

    def fit_options(self):
        available = self.contentsRect().width() - 32
        opt_key = (available, current_font_scale())
        if getattr(self, '_options_key', None) == opt_key:
            return
        self._options_key = opt_key
        width = self.privacy.fontMetrics().horizontalAdvance(self.privacy.text())
        stacked = self.resume.sizeHint().width() + width + 24 > available
        if stacked == self._options_stacked:
            return
        self._options_stacked = stacked
        self.options.setDirection(QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight)
        self.options.setSpacing(2 if stacked else 8)
        self.privacy.setAlignment(Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft if stacked
                                  else Qt.AlignmentFlag.AlignRight))

    def show_pins(self):
        menu = CommandMenu(self)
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
        menu.exec(_menu_anchor(self.pin, menu))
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
        fill_recent_list(self.files, entries, row_height=48)
        # Distinguish same-named documents even if their immediate folders match.
        locations = {}
        for i in range(self.files.count()):
            item = self.files.item(i)
            path = item.data(Qt.ItemDataRole.UserRole)
            parent = os.path.dirname(path)
            folder = os.path.basename(parent) or parent
            key = (os.path.normcase(os.path.basename(path)), os.path.normcase(folder))
            if key in locations:
                previous = locations[key]
                previous.setData(Qt.ItemDataRole.UserRole + 3, os.path.dirname(previous.data(Qt.ItemDataRole.UserRole)))
                folder = parent
            locations[key] = item
            item.setData(Qt.ItemDataRole.UserRole + 3, folder)
            item.setToolTip(path + '\n' + tr('第 {p0} 页', p0=item.data(Qt.ItemDataRole.UserRole + 1) + 1))
        self.files.setVisible(bool(entries))
        self.files.fit_rows()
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
