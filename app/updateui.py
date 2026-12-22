"""In-app release notes with literal text and user-activated HTTPS links."""
from __future__ import annotations
from app.i18n import mark_text, tr

from datetime import datetime
from html import escape
import re

from PyQt6.QtCore import QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

from app import APP_IS_PRERELEASE, APP_NAME, __version__
from app.icons import brand_icon, toolbar_icon
from app.runtime import portable_root
from app.themes import current_theme, set_theme_style, theme_manager
from app.updates import GITEE_SOURCE, GITHUB_SOURCE, UPDATE_APIS, UpdateChecker, update_check_disclosure

LANZOU_URL = "https://leezfy.lanzouq.com/b02qtfd77g"
LANZOU_PASSWORD = "atxq"
_NOTE_LINK = re.compile(r'(?<![!\\])\[([^\[\]\r\n]+)\]\(([^()\s<>]+(?:\([^()\s<>]*\)[^()\s<>]*)*)\)')
_MIRROR_FOOTER_LABELS = {
    '下载本版兼容的 OCR 包', '下载本版兼容的 OCR 增强包', 'GitHub 正式发布',
}
# Display order, icon, then foreground/background pairs for light and dark themes.
_NOTE_SECTIONS = {
    mark_text('新增'): ("plus", ("#126E5B", "#E0F2EB"), ("#A5E1CC", "#28433F")),
    mark_text('优化'): ("sliders", ("#435F99", "#E7EDF9"), ("#BBCFF5", "#303E55")),
    mark_text('修复'): ("check", ("#905425", "#F9EDE0"), ("#EBCAAA", "#483B32")),
}


def open_lanzou_download() -> str:
    clipboard = QApplication.clipboard()
    clipboard.setText(LANZOU_PASSWORD)
    if clipboard.text() == LANZOU_PASSWORD:
        message = tr('密码 {p0} 已复制，可在蓝奏云网页中粘贴。', p0=f'{LANZOU_PASSWORD}')
    else:
        message = tr('未能复制密码，请手动输入：{p0}。', p0=f'{LANZOU_PASSWORD}')
    if not QDesktopServices.openUrl(QUrl(LANZOU_URL)):
        message += tr('\n无法打开浏览器，请手动访问：{p0}', p0=f'{LANZOU_URL}')
    return message


def release_entries(notes: str) -> list[tuple[str, str]]:
    # Keep unfamiliar Markdown and continuation lines readable instead of dropping them.
    blocks = re.split(r"\n(?=\s*(?:[-*+]\s+|#{1,6}\s+))|\n\s*\n", notes.strip(), maxsplit=199)
    entries = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        match = re.fullmatch(r'(?:[-*+]\s+)?(新增|优化|修复|说明)[：:]\s*(.*)', block, re.S)
        if match:
            entries.append((match[1], match[2]))
        else:
            text = re.sub(r"^(?:[-*+]\s+|#{1,6}\s+)", "", block)
            link = _NOTE_LINK.fullmatch(text)
            if link and link[1] in _MIRROR_FOOTER_LABELS:
                continue
            entries.append(("", text))
    return entries


def _release_link_url(target: str) -> QUrl | None:
    url = QUrl(target, QUrl.ParsingMode.StrictMode)
    if url.isValid() and url.scheme() == 'https' and url.host() and not url.userInfo():
        return url
    return None


def _note_parts(text: str):
    start = 0
    for match in _NOTE_LINK.finditer(text):
        url = _release_link_url(match[2])
        if url is not None:
            yield text[start:match.start()], None
            yield match[1], url
            start = match.end()
    yield text[start:], None


def update_action_row(leading: QHBoxLayout, trailing: QHBoxLayout) -> QFormLayout:
    """Keep each group together when longer translations need a second line."""
    row = QFormLayout()
    # Include the gap in the leading group's minimum width for Qt's wrap calculation.
    leading.setContentsMargins(0, 0, 8, 0)
    row.setHorizontalSpacing(0)
    row.setVerticalSpacing(8)
    row.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    row.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    row.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    row.setLayout(0, QFormLayout.ItemRole.LabelRole, leading)
    row.setLayout(0, QFormLayout.ItemRole.FieldRole, trailing)
    return row


def show_update_dialog(parent, updates: UpdateChecker, *, confirm=False, check_now=False) -> None:
    if updates.managed_by_store:
        return
    dialog = UpdateDialog(updates, parent)
    if confirm and updates.update_available:
        dialog.confirmed_tag = updates.latest_tag
    if dialog.confirmed_tag and dialog.can_download():
        dialog.confirmed_tag = None
        QTimer.singleShot(0, dialog.confirm_update)
    elif not updates.busy and (check_now or (dialog.installed and not updates.last_check_succeeded)
                               or (not dialog.installed and not updates.release_notes)):
        QTimer.singleShot(0, updates.check)
    dialog.exec()
    package = dialog.package
    dialog.deleteLater()
    if package is None:
        return
    confirmation = InstallUpdateDialog(package.asset.tag, parent)
    try:
        if confirmation.exec() != QDialog.DialogCode.Accepted:
            return
    finally:
        confirmation.deleteLater()
    host = updates.parent()
    if isinstance(parent, QDialog) and parent is not host:
        parent.accept()
    QTimer.singleShot(0, lambda: host.install_update(package))


class InstallUpdateDialog(QDialog):
    def __init__(self, tag, parent=None):
        super().__init__(parent)
        self.setObjectName("installUpdateDialog")
        self.setWindowTitle(tr('安装更新'))
        self.setWindowIcon(brand_icon())
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        set_theme_style(self, """
            QDialog#installUpdateDialog { background: transparent; }
            QFrame#installUpdatePanel {
                background: #FBFCFA; border: 1px solid #DCE5DF; border-radius: 16px;
            }
            QLabel, QPushButton {
                font-family: "Segoe UI", "Microsoft YaHei UI"; font-size: 14px; color: #173C36;
            }
            QLabel { background: transparent; border: none; }
            QLabel#installUpdateTitle { font-size: 20px; font-weight: 600; }
            QLabel#installUpdateDetail { color: #4D6B67; }
            QPushButton {
                background: #FBFCFA; border: 1px solid #DCE5DF; border-radius: 8px;
                min-height: 24px; padding: 6px 16px;
            }
            QPushButton:hover { background: #F0F4EF; }
            QPushButton:pressed { background: #E2F2E9; }
            QPushButton:focus { border-color: #0F766E; }
            QPushButton#installUpdateConfirm {
                background: #0F766E; border-color: #0F766E; color: #FFFFFF; font-weight: 600;
            }
            QPushButton#installUpdateConfirm:hover { background: #115E59; }
            QPushButton#installUpdateConfirm:pressed { background: #115E59; border-color: #99B2AC; }
            QPushButton#installUpdateConfirm:focus { border-color: #FFFFFF; }
            QToolButton#installUpdateClose {
                background: transparent; border: none; border-radius: 6px; padding: 0;
            }
            QToolButton#installUpdateClose:hover { background: #F0F4EF; }
            QToolButton#installUpdateClose:pressed { background: #E2F2E9; }
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        panel = QFrame()
        panel.setObjectName("installUpdatePanel")
        root.addWidget(panel)
        body = QVBoxLayout(panel)
        body.setContentsMargins(24, 18, 24, 20)
        body.setSpacing(0)

        header = QHBoxLayout()
        header.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(brand_icon().pixmap(QSize(24, 24), self.devicePixelRatioF()))
        header.addWidget(logo)
        title = QLabel(tr('安装更新'))
        title.setObjectName("installUpdateTitle")
        header.addWidget(title, 1)
        close = QToolButton()
        close.setObjectName("installUpdateClose")
        close.setIcon(toolbar_icon("win-close", current_theme().colors["muted"]))
        close.setIconSize(QSize(16, 16))
        close.setFixedSize(28, 28)
        close.setToolTip(tr('关闭'))
        close.setAccessibleName(tr('关闭'))
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.clicked.connect(self.reject)
        header.addWidget(close)
        body.addLayout(header)
        body.addSpacing(14)
        detail = QLabel(tr('{tag} 已下载并通过校验。\n安装完成后，软件会自动重新打开。', tag=tag))
        detail.setObjectName("installUpdateDetail")
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setWordWrap(True)
        body.addWidget(detail)
        body.addSpacing(20)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch()
        self.later_button = QPushButton(tr('稍后再说'))
        self.later_button.clicked.connect(self.reject)
        actions.addWidget(self.later_button)
        self.install_button = QPushButton(tr('立即安装'))
        self.install_button.setObjectName("installUpdateConfirm")
        self.install_button.clicked.connect(self.accept)
        actions.addWidget(self.install_button)
        body.addLayout(actions)
        self.later_button.setDefault(True)
        self.later_button.setFocus()
        self.setFixedWidth(min(432, self.screen().availableGeometry().width() - 32))


class UpdateDialog(QDialog):
    def __init__(self, updates: UpdateChecker, parent=None):
        super().__init__(parent)
        self.updates = updates
        self.installed = updates.can_self_update
        self.confirmed_tag = None
        self.package = None
        self.download_error = ''
        self._rendered_notes = None
        self.setObjectName("releaseDialog")
        self.setWindowTitle(tr('{p0} · 版本更新', p0=tr(APP_NAME)))
        self.setWindowIcon(brand_icon())
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # Use the application's source palette so open dialogs follow theme switches.
        colors = dict(
            paper="#FBFCFA", ink="#173C36", muted="#536762", edge="#DCE5DF",
            soft="#F0F4EF", accent="#0F766E", hover="#0E8076", on_accent="#FFFFFF", error="#B91C1C",
        )
        set_theme_style(self, f"""
            QDialog#releaseDialog, QDialog#releaseDialog QWidget {{
                background: transparent; color: {colors['ink']}; border: none;
                font-family: "Segoe UI", "Microsoft YaHei UI"; font-size: 14px;
            }}
            QDialog#releaseDialog QFrame#releasePanel {{
                background: {colors['paper']}; border: 1px solid {colors['edge']}; border-radius: 16px;
            }}
            QDialog#releaseDialog QLabel#releaseTitle {{ font-size: 24px; font-weight: 600; }}
            QDialog#releaseDialog QLabel#releaseState {{ color: {colors['accent']}; font-size: 12px; }}
            QDialog#releaseDialog QLabel[muted="true"] {{ color: {colors['muted']}; font-size: 12px; }}
            QDialog#releaseDialog QLabel#releaseLatest {{ font-size: 16px; font-weight: 600; }}
            QDialog#releaseDialog QLabel#releaseSection {{ font-size: 16px; font-weight: 600; }}
            QDialog#releaseDialog QLabel#releaseEntry {{
                color: {colors['ink']}; font-size: 14px; font-weight: 400;
            }}
            QDialog#releaseDialog QLabel#releaseBadge {{ border-radius: 6px; }}
            QDialog#releaseDialog QLabel#releaseBullet {{ color: {colors['muted']}; }}
            QDialog#releaseDialog QLabel#releaseError {{ color: {colors['error']}; font-size: 12px; }}
            QDialog#releaseDialog QFrame#releaseDivider {{ background: {colors['edge']}; }}
            QDialog#releaseDialog QFrame#releasePrecautions {{
                background: transparent; border-top: 1px solid {colors['edge']};
            }}
            QDialog#releaseDialog QScrollBar:vertical {{ background: transparent; width: 6px; margin: 4px 0; }}
            QDialog#releaseDialog QScrollBar::handle:vertical {{
                background: {colors['edge']}; border-radius: 3px; min-height: 28px;
            }}
            QDialog#releaseDialog QScrollBar::add-line:vertical,
            QDialog#releaseDialog QScrollBar::sub-line:vertical {{ height: 0; }}
            QDialog#releaseDialog QScrollBar::add-page:vertical,
            QDialog#releaseDialog QScrollBar::sub-page:vertical {{ background: transparent; }}
            QDialog#releaseDialog QPushButton {{
                background: {colors['paper']}; border: 1px solid {colors['edge']};
                border-radius: 7px; padding: 5px 16px; min-height: 24px; font-size: 13px; font-weight: 500;
            }}
            QDialog#releaseDialog QPushButton:hover {{ background: {colors['soft']}; }}
            QDialog#releaseDialog QPushButton:pressed {{ border-color: {colors['accent']}; }}
            QDialog#releaseDialog QPushButton#releaseDownload,
            QDialog#releaseDialog QPushButton#releaseClose {{
                background: {colors['accent']}; color: {colors['on_accent']}; border-color: {colors['accent']};
            }}
            QDialog#releaseDialog QPushButton#releaseDownload:hover,
            QDialog#releaseDialog QPushButton#releaseClose:hover {{ background: {colors['hover']}; }}
            QDialog#releaseDialog QPushButton#releaseDownload:disabled {{
                color: {colors['muted']}; background: {colors['soft']}; border-color: {colors['edge']};
            }}
            QDialog#releaseDialog QPushButton[manualFallback="true"] {{
                color: {colors['accent']}; background: {colors['soft']}; border-color: {colors['accent']};
            }}
            QDialog#releaseDialog QPushButton#releaseLater {{
                color: {colors['muted']}; border-color: transparent; background: transparent; font-weight: 400;
            }}
            QDialog#releaseDialog QToolButton {{
                color: {colors['accent']}; padding: 3px 6px; min-height: 24px; border-radius: 6px; font-size: 12px;
            }}
            QDialog#releaseDialog QToolButton#releaseAction {{ min-width: 0; padding: 3px 0; }}
            QDialog#releaseDialog QToolButton:hover {{ background: {colors['soft']}; }}
            QDialog#releaseDialog QToolButton:disabled {{ color: {colors['muted']}; }}
            QDialog#releaseDialog QToolButton#releasePrecautionsToggle {{ padding: 0; }}
            QDialog#releaseDialog QToolButton:focus,
            QDialog#releaseDialog QPushButton:focus {{ border: 2px solid {colors['accent']}; }}
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        panel = QFrame()
        panel.setObjectName("releasePanel")
        root.addWidget(panel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(24, 18, 24, 16)
        layout.setSpacing(0)

        header = QHBoxLayout()
        header.setSpacing(12)
        logo = QLabel()
        logo.setPixmap(brand_icon().pixmap(QSize(32, 32), self.devicePixelRatioF()))
        header.addWidget(logo)
        self.title_label = self._label(tr('正式版更新') if APP_IS_PRERELEASE else tr('更新内容'), "releaseTitle")
        self.title_label.setWordWrap(False)
        header.addWidget(self.title_label)
        self.state_label = self._label("", "releaseState")
        self.state_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.state_label, 1)
        close = QToolButton()
        close.setIcon(toolbar_icon("win-close", colors["muted"]))
        close.setIconSize(QSize(18, 18))
        close.setToolTip(tr('关闭'))
        close.setAccessibleName(tr('关闭版本更新窗口'))
        close.clicked.connect(self.reject)
        header.addWidget(close)
        layout.addLayout(header)
        layout.addSpacing(8)
        versions = QHBoxLayout()
        versions.setSpacing(8)
        self.current_label = self._label(tr('当前 v{p0}', p0=f'{__version__}'), muted=True)
        versions.addWidget(self.current_label)
        self.version_arrow = self._label("→", muted=True)
        versions.addWidget(self.version_arrow)
        self.latest_label = self._label("", "releaseLatest")
        versions.addWidget(self.latest_label)
        self.date_label = self._label("", muted=True)
        versions.addWidget(self.date_label)
        for label in (self.current_label, self.version_arrow, self.latest_label, self.date_label):
            label.setWordWrap(False)
        tools = QHBoxLayout()
        tools.setSpacing(8)
        tools.addStretch()
        self.refresh_button = QToolButton()
        self.refresh_button.clicked.connect(self.updates.check)
        full_notes = QToolButton()
        full_notes.setText(tr('完整发布说明'))
        full_notes.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        full_notes.clicked.connect(self.updates.open_release_page)
        for button, icon in ((self.refresh_button, "refresh-cw"), (full_notes, "arrow-up-right")):
            button.setObjectName("releaseAction")
            button.setIcon(toolbar_icon(icon))
            button.setIconSize(QSize(16, 16))
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            tools.addWidget(button)
        layout.addLayout(update_action_row(versions, tools))
        layout.addSpacing(12)
        self._divider(layout)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 16, 8, 16)
        body_layout.setSpacing(20)
        entries_widget = QWidget()
        self.entries_layout = QVBoxLayout(entries_widget)
        self.entries_layout.setContentsMargins(0, 0, 0, 0)
        self.entries_layout.setSpacing(20)
        body_layout.addWidget(entries_widget)
        self.precautions = QFrame()
        self.precautions.setObjectName("releasePrecautions")
        precautions_layout = QVBoxLayout(self.precautions)
        precautions_layout.setContentsMargins(0, 10, 0, 0)
        precautions_layout.setSpacing(6)
        self.precautions_button = QToolButton()
        self.precautions_button.setObjectName("releasePrecautionsToggle")
        self.precautions_button.setText(tr('使用前须知'))
        self.precautions_button.setCheckable(True)
        self.precautions_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.precautions_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.precautions_button.toggled.connect(self._toggle_precautions)
        precautions_layout.addWidget(self.precautions_button)
        self.precautions_preview = self._label("", muted=True)
        precautions_layout.addWidget(self.precautions_preview)
        self.precautions_body = QWidget()
        self.precautions_layout = QVBoxLayout(self.precautions_body)
        self.precautions_layout.setContentsMargins(0, 0, 0, 0)
        self.precautions_layout.setSpacing(13)
        precautions_layout.addWidget(self.precautions_body)
        self._toggle_precautions(False)
        body_layout.addWidget(self.precautions)
        body_layout.addStretch()
        self.scroll.setWidget(body)
        layout.addWidget(self.scroll, 1)

        self.empty = QWidget()
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setContentsMargins(20, 36, 20, 36)
        empty_layout.setSpacing(12)
        empty_layout.addStretch()
        self.empty_title = self._label("", "releaseSection")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_title)
        self.empty_detail = self._label("", muted=True)
        self.empty_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_detail)
        empty_layout.addStretch()
        layout.addWidget(self.empty, 1)

        self.error_label = self._label("", "releaseError")
        layout.addWidget(self.error_label)
        layout.addSpacing(8)
        self._divider(layout)
        footer = QVBoxLayout()
        footer.setContentsMargins(0, 14, 0, 0)
        footer.setSpacing(10)
        portable = portable_root() is not None
        footer_note = (tr('校验通过后，由你确认是否安装。') if self.installed else
                       tr('绿色版 · 下载 ZIP，退出软件后解压到新文件夹。') if portable
                       else tr('安装版 · 下载完成后，请关闭软件再运行安装包。'))
        self.footer_note = self._label(footer_note, muted=True)
        footer.addWidget(self.footer_note)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.later_button = QPushButton(tr('稍后再说'))
        self.later_button.setObjectName("releaseLater")
        self.later_button.clicked.connect(self.reject)
        actions.addWidget(self.later_button)
        actions.addStretch()
        self.github_button = QPushButton(tr('确定更新') if self.installed else tr('GitHub 下载'))
        self.github_button.setAccessibleName(tr('确定更新') if self.installed else
                                            tr('打开 GitHub 绿色版发布页') if portable else tr('打开 GitHub 安装版发布页'))
        if self.installed:
            self.github_button.clicked.connect(self.confirm_update)
        else:
            self.github_button.clicked.connect(lambda: self.updates.open_release_page(source=GITHUB_SOURCE))
        self.gitee_button = QPushButton(tr('Gitee 手动更新') if self.installed else tr('Gitee 下载'))
        (self.github_button if self.installed else self.gitee_button).setObjectName("releaseDownload")
        self.gitee_button.clicked.connect(lambda: self.updates.open_release_page(source=GITEE_SOURCE))
        for button in ((self.gitee_button, self.github_button) if self.installed else
                       (self.github_button, self.gitee_button)):
            actions.addWidget(button)
        self.close_button = QPushButton(tr('关闭'))
        self.close_button.setObjectName("releaseClose")
        self.close_button.clicked.connect(self.reject)
        actions.addWidget(self.close_button)
        footer.addLayout(actions)
        layout.addLayout(footer)
        theme_manager().changed.connect(self._refresh_badge_colors)
        self.updates.changed.connect(self._refresh)
        self._refresh()
        bounds = self.screen().availableGeometry()
        self.resize(min(720, bounds.width() - 40), min(720, bounds.height() - 48))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFocus(Qt.FocusReason.OtherFocusReason)

    @staticmethod
    def _label(text: str, name: str = "", *, muted=False) -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setText(text)
        label.setWordWrap(True)
        label.setMinimumWidth(0)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if name:
            label.setObjectName(name)
        if muted:
            label.setProperty("muted", True)
        return label

    def _entry_label(self, text: str) -> QLabel:
        parts = list(_note_parts(text))
        if all(url is None for _, url in parts):
            return self._label(text, "releaseEntry")
        label = self._label("", "releaseEntry")
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                      | Qt.TextInteractionFlag.LinksAccessibleByMouse
                                      | Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
        label.setOpenExternalLinks(False)
        label.linkActivated.connect(self._open_note_link)
        html = []
        for part, url in parts:
            escaped = escape(part)
            if url is None:
                html.append(escaped.replace('\n', '<br>'))
            else:
                href = escape(url.toString(QUrl.ComponentFormattingOption.FullyEncoded))
                html.append(f'<a href="{href}">{escaped}</a>')
        label.setText(''.join(html))
        return label

    @staticmethod
    def _divider(layout) -> None:
        line = QFrame()
        line.setObjectName("releaseDivider")
        line.setFixedHeight(1)
        layout.addWidget(line)

    def _render_notes(self, notes: str) -> None:
        for layout in (self.entries_layout, self.precautions_layout):
            while layout.count():
                item = layout.takeAt(0)
                if item.widget() is not None:
                    item.widget().deleteLater()
        precautions = []
        groups = {kind: [] for kind in _NOTE_SECTIONS}
        for kind, text in release_entries(notes):
            if kind == "说明":
                precautions.append(text)
                self.precautions_layout.addWidget(self._entry_label(text))
            elif kind in groups:
                groups[kind].append(text)
            else:
                self.entries_layout.addWidget(self._entry_label(text))
        for kind, texts in groups.items():
            if texts:
                self.entries_layout.addWidget(self._notes_section(kind, texts))
        self._refresh_badge_colors()
        self.precautions.setVisible(bool(precautions))
        if precautions:
            plain = ''.join(part for part, _ in _note_parts(precautions[0]))
            first_sentence = plain.split("。", 1)[0]
            preview = first_sentence[:110] + ("…" if len(first_sentence) > 110 else "。")
            self.precautions_preview.setText(preview)
        self.precautions_button.setChecked(False)
        self._toggle_precautions(False)
        self.scroll.verticalScrollBar().setValue(0)

    def _notes_section(self, kind: str, texts: list[str]) -> QWidget:
        section = QWidget()
        grid = QGridLayout(section)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(9)
        grid.setColumnStretch(1, 1)
        badge = QLabel()
        badge.setObjectName("releaseBadge")
        badge.setProperty("kind", kind)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(22, 22)
        grid.addWidget(badge, 0, 0)
        heading = QHBoxLayout()
        heading.setSpacing(8)
        heading.addWidget(self._label(tr(kind), "releaseSection"))
        heading.addWidget(self._label(f"({len(texts)})", muted=True))
        heading.addStretch()
        grid.addLayout(heading, 0, 1)
        for row, text in enumerate(texts, 1):
            bullet = QLabel("•")
            bullet.setObjectName("releaseBullet")
            grid.addWidget(bullet, row, 0, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            grid.addWidget(self._entry_label(text), row, 1)
        return section

    def _refresh_badge_colors(self, *_args) -> None:
        dark = QColor(current_theme().colors["surface"]).lightness() < 128
        for badge in self.findChildren(QLabel, "releaseBadge"):
            icon, light_colors, dark_colors = _NOTE_SECTIONS[badge.property("kind")]
            foreground, background = dark_colors if dark else light_colors
            graphic = toolbar_icon(icon, foreground, themed=False)
            badge.setPixmap(graphic.pixmap(QSize(16, 16), self.devicePixelRatioF()))
            badge.setStyleSheet(f"QLabel#releaseBadge {{ background: {background}; }}")

    def _toggle_precautions(self, expanded: bool) -> None:
        self.precautions_button.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.precautions_button.setAccessibleDescription(tr('收起使用说明') if expanded else tr('展开完整使用说明'))
        self.precautions_body.setVisible(expanded)
        self.precautions_preview.setVisible(not expanded)

    def _refresh(self) -> None:
        updates = self.updates
        if self._rendered_notes != updates.release_notes:
            self._render_notes(updates.release_notes)
            self._rendered_notes = updates.release_notes
        has_notes = bool(self.entries_layout.count() or self.precautions_layout.count())
        if updates.busy:
            state = tr(updates.message)
        elif updates.error:
            state = tr('当前显示已保存的更新说明') if has_notes else tr('更新内容尚未获取')
        elif updates.update_available:
            state = tr('有新版本可下载')
        elif APP_IS_PRERELEASE:
            state = tr('预览版：仅检查正式版更新')
        elif updates.latest_tag:
            state = tr('当前已是最新版本') if updates.last_check_succeeded else tr('已保存的发布说明')
        else:
            state = tr('查看正式版更新')
        self.state_label.setText(state)
        self.current_label.setVisible(updates.update_available)
        self.version_arrow.setVisible(updates.update_available)
        self.latest_label.setText((tr('新版 ') if updates.update_available else "") + updates.latest_tag
                                 if updates.latest_tag else tr('当前 v{p0}', p0=f'{__version__}'))
        try:
            date = datetime.fromisoformat(updates.published_at.replace("Z", "+00:00"))
            self.date_label.setText(date.astimezone().strftime("·  %Y-%m-%d"))
            self.date_label.show()
        except (ValueError, OverflowError, OSError):
            self.date_label.hide()
        self.refresh_button.setEnabled(not updates.busy)
        self.refresh_button.setText(tr('正在获取…') if updates.busy else
                                    tr('检查更新') if has_notes and not updates.error else tr('重新获取'))
        self.scroll.setVisible(has_notes)
        self.empty.setVisible(not has_notes)
        if updates.busy:
            self.empty_title.setText(tr('正在获取更新内容'))
            self.empty_detail.setText(tr(updates.message))
        elif updates.error:
            self.empty_title.setText(tr('暂时无法获取更新内容'))
            self.empty_detail.setText(updates.error)
        else:
            self.empty_title.setText(tr('暂未获取到更新说明'))
            self.empty_detail.setText(tr('可点击“重新获取”，或打开“完整发布说明”查看。'))
        self.error_label.setText(updates.error + tr('\n当前显示已保存的同版更新说明。') if updates.error and has_notes else "")
        self.error_label.setVisible(bool(updates.error and has_notes))
        reading = self.installed and not updates.update_available
        self.footer_note.setVisible(not reading)
        self.later_button.setVisible(not reading)
        self.close_button.setVisible(reading)
        self.close_button.setDefault(reading)
        if self.installed:
            if updates.busy:
                self.download_error = ''
            self.github_button.setEnabled(self.can_download())
            self.github_button.setVisible(updates.update_available)
            if self.confirmed_tag and not updates.busy:
                if self.confirmed_tag == updates.latest_tag and self.can_download():
                    QTimer.singleShot(0, self.confirm_update)
                self.confirmed_tag = None
            fallback = bool(self.download_error or updates.error or
                            (updates.update_available and not updates.busy and not updates.installer))
            if self.gitee_button.property('manualFallback') != fallback:
                self.gitee_button.setProperty('manualFallback', fallback)
                self.gitee_button.style().unpolish(self.gitee_button)
                self.gitee_button.style().polish(self.gitee_button)
            if fallback:
                message = updates.error or tr('请重新检查更新，或前往 Gitee 手动更新。')
                if self.download_error:
                    message = self.download_error + ' ' + tr('可重试，或前往 Gitee 手动更新。')
                if self.empty.isHidden():
                    self.error_label.setText(message)
                    self.error_label.show()
                else:
                    self.empty_detail.setText(message)

    def can_download(self):
        updates = self.updates
        return bool(self.installed and updates.update_available and updates.last_check_succeeded
                    and not (updates.busy or updates.downloading) and updates.installer
                    and updates.installer.tag == updates.latest_tag)

    def confirm_update(self):
        if not self.isVisible() or not self.can_download():
            return
        from app.installerupdate import InstallerTransfer, download_with_progress, installer_cache
        updates = self.updates
        if updates.downloaded and updates.downloaded.asset == updates.installer and updates.downloaded.path.is_file():
            self.package = updates.downloaded
            self.accept()
            return
        self.download_error = ''
        updates.downloading = True
        try:
            package, self.download_error = download_with_progress(
                InstallerTransfer, updates.installer, installer_cache(), self,
                tr('正在远程下载更新包'), tr('校验通过后，由你确认是否安装。'))
            if package is not None:
                self.package = updates.downloaded = package
                self.accept()
        except OSError as exc:
            self.download_error = str(exc)
        finally:
            updates.downloading = False
            self._refresh()

    def _open_note_link(self, target: str) -> None:
        url = _release_link_url(target)
        if url is not None and not QDesktopServices.openUrl(url):
            self.error_label.setText(tr('\n无法打开浏览器，请手动访问：{p0}', p0=url.toString()).lstrip())
            self.error_label.show()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() < 62:
            handle = self.windowHandle()
            if handle is not None and handle.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)


class UpdateSettingsDialog(QDialog):
    def __init__(self, updates: UpdateChecker, parent=None):
        super().__init__(parent)
        from app.exportdialogs import COMPACT_QSS, hint
        from app.settingwidgets import SettingSwitch

        self.updates = updates
        self.setWindowTitle(tr('更新设置'))
        self.setWindowIcon(brand_icon())
        self.setMinimumWidth(420)
        set_theme_style(self, COMPACT_QSS)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        source_label = tr('默认更新来源')
        self.update_source = QComboBox()
        self.update_source.setAccessibleName(source_label)
        self.update_source.setToolTip(tr('优先从所选来源检查和下载更新，失败时尝试另一来源。'))
        self.update_source.addItems(list(UPDATE_APIS))
        self.update_source.setCurrentText(updates.preferred_source)
        self.update_source.currentTextChanged.connect(updates.set_preferred_source)
        form = QFormLayout()
        form.addRow(source_label, self.update_source)
        layout.addLayout(form)

        self.auto_updates = SettingSwitch(tr('自动检查更新'), tr('每天后台检查一次，连接失败后最多重试一次。'))
        self.auto_updates.setChecked(updates.automatic)
        self.auto_updates.toggled.connect(updates.set_automatic)
        layout.addWidget(self.auto_updates)
        self.update_reminders = SettingSwitch(tr('新版本提醒'), tr('在主窗口显示「查看更新」，关闭后仍可手动检查。'))
        self.update_reminders.setChecked(updates.reminders_enabled)
        self.update_reminders.toggled.connect(updates.set_reminders_enabled)
        layout.addWidget(self.update_reminders)
        hint(layout, update_check_disclosure())

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(tr('关闭'))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        updates.changed.connect(self._refresh_source)
        self._refresh_source()

    def _refresh_source(self) -> None:
        self.update_source.setEnabled(not self.updates.busy and not self.updates.downloading)
        self.update_source.setCurrentText(self.updates.preferred_source)
