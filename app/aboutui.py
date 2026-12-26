"""Product information, suggestions and the optional author support page."""
from __future__ import annotations
from app.i18n import tr
from app.themes import set_theme_style

from pathlib import Path
from urllib.parse import urlencode

from PyQt6.QtCore import QSettings, QSize, Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QToolButton, QVBoxLayout, QWidget,
)

from app import APP_EDGE_URL, APP_IS_PRERELEASE, APP_NAME, APP_PROJECT_URL, APP_SLUG, __version__
from app.icons import brand_icon, toolbar_icon
from app.release_mirror import gitee_releases_url
from app.updates import LATEST_RELEASE_URL, UpdateChecker
from app.updateui import LANZOU_PASSWORD, open_lanzou_download, show_update_dialog, update_action_row
from app.runtime import portable_root, preferences


def suggestion_url() -> QUrl:
    """Open an editable draft using only translated prompts and the public app version."""
    body = (
        f"<!-- {tr('请在标题中概括建议。内容公开，请勿附上含隐私的文件或截图。')} -->\n\n"
        f"### {tr('你想完成什么操作？')}\n\n\n"
        f"### {tr('目前哪一步不方便？')}\n\n\n"
        f"### {tr('希望新增或改进什么？')}\n\n\n"
        f"---\n{tr(APP_NAME)} v{__version__}"
    )
    query = urlencode({'title': tr('[建议]') + ' ', 'body': body})
    return QUrl(f'{APP_PROJECT_URL}/issues/new?{query}')


class _InfoDialog(QDialog):
    def __init__(self, parent, title_text, close_label):
        super().__init__(parent)
        self.setObjectName("aboutDialog")
        self.setWindowTitle(title_text)
        self.setWindowIcon(brand_icon())
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        set_theme_style(self, """
            QDialog#aboutDialog, QDialog#aboutDialog QWidget {
                background: transparent; color: #173C36; border: none;
                font-family: "Segoe UI", "Microsoft YaHei UI"; font-size: 14px;
            }
            QDialog#aboutDialog QFrame#aboutPanel {
                background: #FBFCFA; border: 1px solid #D6E3DD; border-radius: 16px;
            }
            QDialog#aboutDialog QLabel#aboutTitle { font-size: 24px; font-weight: 600; }
            QDialog#aboutDialog QLabel#aboutName { font-size: 22px; font-weight: 600; }
            QDialog#aboutDialog QLabel#aboutMuted { color: #65796E; }
            QDialog#aboutDialog QLabel#supportNote, QDialog#aboutDialog QLabel#aboutFreeNotice {
                color: #4D6B67; font-size: 13px;
            }
            QDialog#aboutDialog QFrame#supportCodeCard {
                background: rgb(255, 255, 255); border: 1px solid #D7E8E4; border-radius: 12px;
            }
            QDialog#aboutDialog QLabel#aboutUpdateHint { color: #4D6B67; font-size: 12px; }
            QDialog#aboutDialog QLabel#aboutSection { font-size: 18px; font-weight: 600; }
            QDialog#aboutDialog QLabel#aboutVersion, QDialog#aboutDialog QLabel#aboutNoticeTitle {
                font-size: 16px; font-weight: 600;
            }
            QDialog#aboutDialog QFrame#aboutCard {
                background: #F0F4EF; border: 1px solid #DCE4D8; border-radius: 10px;
            }
            QDialog#aboutDialog QFrame#aboutDivider { background: #DCE4D8; }
            QDialog#aboutDialog QToolButton {
                min-width: 32px; min-height: 32px; padding: 0; border-radius: 6px;
            }
            QDialog#aboutDialog QToolButton:hover { background: #E6F1EB; }
            QDialog#aboutDialog QToolButton:focus { border: 2px solid #0F766E; }
            QDialog#aboutDialog QPushButton {
                background: #0F766E; color: white; border: 1px solid #0F766E;
                border-radius: 7px; padding: 4px 16px; min-height: 24px;
                font-size: 13px; font-weight: 500;
            }
            QDialog#aboutDialog QPushButton:hover { background: #0D9488; }
            QDialog#aboutDialog QPushButton:focus { border: 2px solid #173C36; }
            QDialog#aboutDialog QPushButton:disabled {
                background: #E3EBE6; color: #65796E; border-color: #D6E3DD;
            }
            QDialog#aboutDialog QPushButton[aboutUpdateAction="true"] {
                background: transparent; color: #0F766E; border: 1px solid #C5D5D2;
                padding: 4px 10px; min-height: 20px; font-size: 12px;
            }
            QDialog#aboutDialog QPushButton[aboutUpdateAction="true"]:hover {
                background: #E6F1EB;
            }
            QDialog#aboutDialog QPushButton#aboutViewUpdates {
                background: #0F766E; color: white; border-color: #0F766E;
            }
            QDialog#aboutDialog QPushButton#aboutViewUpdates:hover { background: #0D9488; }
            QDialog#aboutDialog QPushButton#aboutSuggest {
                background: transparent; color: #0F766E; border-color: #99B2AC; padding: 4px 12px;
            }
            QDialog#aboutDialog QPushButton#aboutSuggest:hover { background: #E6F1EB; }
            QDialog#aboutDialog QPushButton#aboutSuggest:focus { border-color: #0F766E; }
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        panel = QFrame()
        panel.setObjectName("aboutPanel")
        root.addWidget(panel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)

        header = self.header = QHBoxLayout()
        header.setContentsMargins(24, 14, 18, 14)
        title = QLabel(title_text)
        title.setObjectName("aboutTitle")
        header.addWidget(title, 1)
        close_icon = QToolButton()
        close_icon.setIcon(toolbar_icon("win-close", "#536762"))
        close_icon.setIconSize(QSize(20, 20))
        close_icon.setToolTip(tr('关闭'))
        close_icon.setAccessibleName(close_label)
        close_icon.clicked.connect(self.reject)
        header.addWidget(close_icon)
        layout.addLayout(header)
        divider = QFrame()
        divider.setObjectName("aboutDivider")
        divider.setFixedHeight(1)
        layout.addWidget(divider)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        content = self.content = QVBoxLayout(body)
        content.setContentsMargins(24, 18, 24, 18)
        content.setSpacing(14)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)

        divider = QFrame()
        divider.setObjectName("aboutDivider")
        divider.setFixedHeight(1)
        layout.addWidget(divider)
        footer = self.footer = QHBoxLayout()
        footer.setContentsMargins(24, 14, 24, 14)
        footer.addStretch()
        close_button = QPushButton(tr('关闭'))
        close_button.setObjectName("aboutClose")
        close_button.setDefault(True)
        close_button.clicked.connect(self.accept)
        footer.addWidget(close_button)
        layout.addLayout(footer)
        close_button.setFocus()

    def _fit_content(self, width):
        self.ensurePolished()
        screen = self.screen().availableGeometry()
        width = min(width, screen.width() - 48)
        # Account for panel borders, layout margins and both dividers.
        body = self.content.heightForWidth(width - 4)
        frame = self.header.sizeHint().height() + self.footer.sizeHint().height() + 6
        self.resize(width, min(body + frame, screen.height() - 48))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() < 68:
            handle = self.windowHandle()
            if handle is not None and handle.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)


class AboutDialog(_InfoDialog):
    def __init__(self, parent=None, updates=None):
        super().__init__(parent, tr('关于'), tr('关闭关于窗口'))
        self.setWindowTitle(tr('关于 {p0}', p0=tr(APP_NAME)))
        self.updates = updates if updates is not None else UpdateChecker(preferences(QSettings), self)
        content = self.content
        brand = QHBoxLayout()
        brand.setSpacing(14)
        logo = QLabel()
        logo.setPixmap(brand_icon().pixmap(QSize(56, 56), self.devicePixelRatioF()))
        brand.addWidget(logo)
        identity = QVBoxLayout()
        identity.setSpacing(4)
        name = QLabel(f"{tr(APP_NAME)} · {APP_SLUG}")
        name.setObjectName("aboutName")
        identity.addWidget(name)
        tagline = QLabel(tr('让散落的页面有处可归。'))
        tagline.setObjectName("aboutMuted")
        identity.addWidget(tagline)
        brand.addLayout(identity, 1)
        content.addLayout(brand)

        info = QFrame()
        info.setObjectName("aboutCard")
        details = QGridLayout(info)
        details.setContentsMargins(16, 12, 16, 12)
        details.setHorizontalSpacing(20)
        details.setVerticalSpacing(10)
        details.setColumnStretch(1, 1)
        for row, caption in enumerate((tr('当前版本'), tr('项目地址'), tr('官方下载'), tr('开源协议'))):
            label = QLabel(caption)
            label.setObjectName("aboutMuted")
            details.addWidget(label, row, 0)
        version = QLabel(f"v{__version__}" + (tr('（预览版）') if APP_IS_PRERELEASE else ''))
        version.setObjectName("aboutVersion")
        details.addWidget(version, 0, 1, Qt.AlignmentFlag.AlignRight)
        project = QLabel(
            f'<a href="{APP_EDGE_URL}/go/repo" style="text-decoration: none;">'
            f'{APP_PROJECT_URL.removeprefix("https://")} ↗</a>'
        )
        project.setObjectName("aboutProjectLink")
        project.setAlignment(Qt.AlignmentFlag.AlignRight)
        project.setWordWrap(True)
        project.setOpenExternalLinks(True)
        project.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        project.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        project.setToolTip(APP_PROJECT_URL)
        project.setAccessibleName(tr('打开{p0} 项目地址', p0=tr(APP_NAME)))
        details.addWidget(project, 1, 1)
        downloads = QLabel(
            f'<a href="{LATEST_RELEASE_URL}">GitHub ↗</a>&nbsp;&nbsp;&nbsp;'
            f'<a href="{gitee_releases_url()}">Gitee ↗</a>'
        )
        downloads.setObjectName('aboutDownloads')
        license_link = QLabel('<a href="https://www.gnu.org/licenses/agpl-3.0.html">AGPL-3.0-only ↗</a>')
        license_link.setObjectName('aboutLicense')
        for row, link in enumerate((downloads, license_link), start=2):
            link.setOpenExternalLinks(True)
            link.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
            link.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            details.addWidget(link, row, 1, Qt.AlignmentFlag.AlignRight)

        divider = QFrame()
        divider.setObjectName('aboutDivider')
        divider.setFixedHeight(1)
        details.addWidget(divider, 4, 0, 1, 2)
        notice_title = QLabel(tr('免费开源声明'))
        notice_title.setObjectName('aboutNoticeTitle')
        details.addWidget(notice_title, 5, 0, 1, 2)
        notice = QLabel(tr('个人和企业均可免费使用全部功能，无需注册、订阅或激活。') + '\n'
                        + tr('如果你因卖家声称“必须付费才能使用”而付款，请联系卖家核实并申请退款。'))
        notice.setObjectName('aboutFreeNotice')
        notice.setWordWrap(True)
        details.addWidget(notice, 6, 0, 1, 2)
        content.addWidget(info)

        if self.updates.managed_by_store:
            update_source = QLabel(tr('应用更新由 Microsoft Store 提供。'))
            update_source.setObjectName("aboutMuted")
            update_source.setWordWrap(True)
            details.addWidget(update_source, 7, 0, 1, 2)
        else:
            content.addWidget(self._build_update_card())

        feedback = QGridLayout()
        feedback.setContentsMargins(0, 4, 0, 4)
        feedback.setHorizontalSpacing(16)
        feedback.setVerticalSpacing(6)
        feedback.setColumnStretch(0, 1)
        heading = QLabel(tr('欢迎提建议'))
        heading.setObjectName("aboutSection")
        feedback.addWidget(heading, 0, 0)
        self.suggestion_text = tr('想加什么功能，或改进哪一步？按模板告诉我们。')
        self.suggestion_hint = QLabel(self.suggestion_text)
        self.suggestion_hint.setObjectName("aboutMuted")
        self.suggestion_hint.setWordWrap(True)
        self.suggestion_hint.linkActivated.connect(self._copy_suggestion_link)
        feedback.addWidget(self.suggestion_hint, 1, 0)
        suggest = QPushButton(tr('前往 GitHub Issues'))
        suggest.setObjectName("aboutSuggest")
        suggest.setIcon(toolbar_icon("arrow-up-right"))
        suggest.setIconSize(QSize(16, 16))
        suggest.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        suggest.setToolTip(tr('在浏览器中打开建议模板，填写后由你提交。'))
        suggest.setAccessibleDescription(suggest.toolTip())
        suggest.clicked.connect(self._open_suggestion)
        feedback.addWidget(suggest, 0, 1, 2, 1, Qt.AlignmentFlag.AlignVCenter)
        content.addLayout(feedback)

        content.addStretch()
        support = QPushButton(tr('支持作者'))
        support.setObjectName('aboutSuggest')
        support.setCursor(Qt.CursorShape.PointingHandCursor)
        support.clicked.connect(lambda: show_support(self))
        self.footer.insertWidget(0, support)
        self._fit_content(620)

    def _open_suggestion(self) -> None:
        if QDesktopServices.openUrl(suggestion_url()):
            self.suggestion_hint.setText(self.suggestion_text)
        else:
            self.suggestion_hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
            self.suggestion_hint.setText(
                f"{tr('无法打开浏览器。')} <a href='copy'>{tr('复制建议链接')}</a>"
            )

    def _copy_suggestion_link(self) -> None:
        QApplication.clipboard().setText(suggestion_url().toString(QUrl.ComponentFormattingOption.FullyEncoded))
        self.suggestion_hint.setText(tr('链接已复制，请粘贴到浏览器中打开。'))

    def _build_update_card(self) -> QFrame:
        self.installed_updates = self.updates.can_self_update
        updates_card = QFrame()
        updates_card.setObjectName("aboutCard")
        updates_layout = QVBoxLayout(updates_card)
        updates_layout.setContentsMargins(16, 12, 16, 12)
        updates_layout.setSpacing(10)
        self.update_status = QLabel()
        self.update_status.setObjectName("aboutUpdateStatus")
        self.update_status.setTextFormat(Qt.TextFormat.PlainText)
        self.update_status.setWordWrap(True)
        updates_layout.addWidget(self.update_status)
        update_buttons = QHBoxLayout()
        update_buttons.setSpacing(8)
        self.view_updates_button = QPushButton(tr('查看更新内容'))
        self.view_updates_button.setObjectName("aboutViewUpdates")
        self.view_updates_button.clicked.connect(lambda: show_update_dialog(self, self.updates))
        update_buttons.addWidget(self.view_updates_button)
        self.check_update_button = QPushButton(tr('检查更新'))
        self.check_update_button.setObjectName("aboutCheckUpdates")
        self.check_update_button.clicked.connect(self.updates.check)
        update_buttons.addWidget(self.check_update_button)
        self.get_update_button = QPushButton(tr('打开绿色版发布页') if portable_root() else tr('打开发布页'))
        self.get_update_button.setObjectName("aboutGetUpdate")
        self.get_update_button.clicked.connect(self._get_update)
        downloads = QHBoxLayout()
        downloads.setSpacing(8)
        downloads.addWidget(self.get_update_button)
        self.lanzou_button = QPushButton(tr('蓝奏云 ↗'))
        self.lanzou_button.setObjectName("aboutLanzouDownload")
        self.lanzou_button.setIcon(toolbar_icon("cloud-download", "#0F766E"))
        self.lanzou_button.setIconSize(QSize(16, 16))
        self.lanzou_button.setToolTip(tr('打开蓝奏云下载，自动复制密码 {p0}', p0=f'{LANZOU_PASSWORD}'))
        self.lanzou_button.setAccessibleName(tr('蓝奏云下载，复制密码并打开网盘'))
        self.lanzou_button.clicked.connect(self._open_lanzou_download)
        downloads.addWidget(self.lanzou_button)
        for button in (self.view_updates_button, self.check_update_button,
                       self.get_update_button, self.lanzou_button):
            button.setProperty("aboutUpdateAction", True)
        downloads.addStretch()
        updates_layout.addLayout(update_action_row(update_buttons, downloads))
        self.lanzou_status = QLabel(tr('蓝奏云密码：{p0}（点击“蓝奏云”自动复制）', p0=f'{LANZOU_PASSWORD}'))
        self.lanzou_status.setObjectName("aboutUpdateHint")
        self.lanzou_status.setTextFormat(Qt.TextFormat.PlainText)
        self.lanzou_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                                  | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.lanzou_status.setWordWrap(True)
        updates_layout.addWidget(self.lanzou_status)

        self.updates.changed.connect(self._refresh_updates)
        self._refresh_updates()
        return updates_card

    def _refresh_updates(self) -> None:
        message = self.updates.message
        if self.updates.update_available and not self.updates.busy and not message.startswith(tr('发现新版本')):
            message = tr('可获取新版本 {p0}。\n{p1}', p0=f'{self.updates.latest_tag}', p1=f'{message}')
        self.update_status.setText(message)
        self.check_update_button.setEnabled(not self.updates.busy)
        self.check_update_button.setText(tr('正在检查…') if self.updates.busy else tr('检查更新'))
        if self.installed_updates:
            self.get_update_button.setText(tr('确定更新'))
            self.get_update_button.setVisible(self.updates.update_available)
            self.get_update_button.setEnabled(not self.updates.busy and not self.updates.downloading)
            if self.updates.error:
                self.update_status.setText(message + '\n' + tr('可重试，或前往蓝奏云手动更新。'))
        elif portable_root():
            self.get_update_button.setText(tr('打开绿色版发布页'))
        else:
            self.get_update_button.setText(tr('打开发布页'))

    def _get_update(self):
        if self.installed_updates:
            show_update_dialog(self, self.updates, confirm=True)
        else:
            self.updates.open_release_page()

    def _open_lanzou_download(self) -> None:
        self.lanzou_status.setText(open_lanzou_download())


def show_support(parent):
    dialog = SupportDialog(parent)
    dialog.exec()
    dialog.deleteLater()


class SupportDialog(_InfoDialog):
    def __init__(self, parent=None):
        super().__init__(parent, tr('支持作者'), tr('关闭'))
        from app.projecthistory import project_age, commit_snapshot
        from app.supporters import supporter_grid

        self.content.setContentsMargins(24, 16, 24, 16)
        self.content.setSpacing(12)

        def text(value, style=''):
            label = QLabel(value)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setObjectName(style)
            return label

        started, days = project_age()
        history = tr('始于 {p0}，已走过 {p1} 天', p0=started, p1=days)
        snapshot = commit_snapshot()
        if snapshot:
            history += '   ·   ' + tr('截至 {p0}，共 {p1} 次代码提交', p0=snapshot[0], p1=snapshot[1])
        self.footer.insertWidget(0, text(history, 'supportNote'), 1)

        row = QHBoxLayout()
        row.setSpacing(16)
        letter = QVBoxLayout()
        letter.setSpacing(10)
        letter.addWidget(text(tr('开发者的话'), 'aboutSection'))
        for paragraph in (
            tr('你好，我是纸序 PDF 的开发者。'),
            tr('从最初的想法、界面设计、功能开发，到每一次更新和反复测试，纸序一直由我一个人完成。'),
            tr('我希望每个人都能用上一款简单、干净、好用的 PDF 工具。这也是我选择免费和开源的初衷。'),
            tr('持续维护纸序需要投入不少时间，也会产生 AI 辅助开发和测试等费用。'),
            tr('如果纸序曾经帮你省下了一些时间，你的支持，也能让我更有底气把它一直做下去。'),
            tr('当然，一次推荐、一条建议，甚至一句「挺好用的」，对我来说都是很大的鼓励。'),
        ):
            letter.addWidget(text(paragraph))
        row.addLayout(letter, 1)

        # The private QR image is optional and is never distributed with the source.
        pixmap = QPixmap(str(Path(__file__).parent / 'assets' / 'donation.png'))
        if not pixmap.isNull():
            donation = QVBoxLayout()
            donation.setSpacing(6)
            card = QFrame()
            card.setObjectName('supportCodeCard')
            padding = QVBoxLayout(card)
            padding.setContentsMargins(8, 8, 8, 8)
            code = QLabel()
            code.setObjectName('aboutDonationCode')
            code.setAccessibleName(tr('微信赞赏码，使用微信扫一扫'))
            ratio = self.devicePixelRatioF()
            size = round(208 * ratio)
            image = pixmap.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                                  Qt.TransformationMode.SmoothTransformation)
            image.setDevicePixelRatio(ratio)
            code.setPixmap(image)
            padding.addWidget(code, 0, Qt.AlignmentFlag.AlignCenter)
            donation.addWidget(card, 0, Qt.AlignmentFlag.AlignHCenter)
            caption = text(tr('微信赞赏'), 'supportNote')
            caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
            donation.addWidget(caption)
            donation.addStretch(1)
            row.addLayout(donation)
        self.content.addLayout(row)
        self.content.addWidget(text(tr('赞赏完全自愿，不影响任何功能的使用，也不代表购买软件或获得优先技术支持。'), 'supportNote'))
        divider = QFrame()
        divider.setObjectName('aboutDivider')
        divider.setFixedHeight(1)
        self.content.addWidget(divider)
        self.content.addWidget(text(tr('特别鸣谢'), 'aboutSection'))
        self.content.addWidget(text(tr('感谢每一位支持纸序的朋友，每一份心意都让我倍感温暖。'), 'supportNote'))
        self.content.addLayout(supporter_grid())
        note = tr('昵称部分隐藏，头像随机搭配，名单不分先后。')
        if not pixmap.isNull():
            note += '\n' + tr('赞赏时如有留言选项，愿意署名的朋友可以留下希望公开的昵称。')
        self.content.addWidget(text(note, 'supportNote'))
        self.content.addStretch()
        self._fit_content(752)
