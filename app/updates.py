"""Check stable public releases and select the matching distribution asset."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices

from app import APP_IS_PRERELEASE, APP_PROJECT_URL, APP_SLUG, APP_VERSION_PARTS, __version__
from app import release_mirror as mirror
from app.i18n import tr
from app.runtime import installed_directory, portable_root

RELEASES_URL = f"{APP_PROJECT_URL}/releases"
LATEST_RELEASE_URL = f"{RELEASES_URL}/latest"
LATEST_RELEASE_API = "https://api.github.com/repos/" + APP_PROJECT_URL.split("github.com/", 1)[1] + "/releases/latest"
CHECK_INTERVAL = 24 * 60 * 60
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_NOTES_CHARS = 64 * 1024


@dataclass(frozen=True)
class InstallerAsset:
    tag: str
    name: str
    size: int = 0
    sha256: str = ""
    from_mirror: bool = False


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    notes: str = ""
    published_at: str = ""
    installer: InstallerAsset | None = None


def _notes_text(value) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) > MAX_NOTES_CHARS:
        return text[:MAX_NOTES_CHARS] + "\n\n内容较长，请打开完整发布说明继续阅读。"
    return text


def version_parts(tag: str) -> tuple[int, int, int]:
    if not isinstance(tag, str) or not re.fullmatch(r"v?[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", tag):
        raise ValueError("发布版本号格式不受支持，请打开发布页查看。")
    return tuple(map(int, tag.removeprefix("v").split(".")))


def installer_names(tag):
    version_parts(tag)
    number = tag.removeprefix('v')
    return (f'{APP_SLUG}-Setup.exe', f'{APP_SLUG}-Setup v{number}.exe',
            f'{APP_SLUG}-Setup.v{number}.exe', f'{APP_SLUG}-Setup.{number}.exe')


def newer_than_current(tag):
    latest = version_parts(tag)
    return latest > APP_VERSION_PARTS or (APP_IS_PRERELEASE and latest == APP_VERSION_PARTS)


def anonymous_request(url, timeout):
    from PyQt6.QtNetwork import QNetworkRequest

    request = QNetworkRequest(QUrl(url))
    request.setRawHeader(b"User-Agent", f"{APP_SLUG}/{__version__}".encode("ascii"))
    request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                         QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
    for attribute in (QNetworkRequest.Attribute.CookieLoadControlAttribute,
                      QNetworkRequest.Attribute.CookieSaveControlAttribute,
                      QNetworkRequest.Attribute.AuthenticationReuseAttribute):
        request.setAttribute(attribute, QNetworkRequest.LoadControl.Manual)
    request.setTransferTimeout(timeout)
    return request


def release_info(payload: bytes, *, portable=None) -> ReleaseInfo:
    """Only accept a stable release with a completed Windows installer upload."""
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("更新信息过大，请打开发布页查看。")
    try:
        release = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("无法读取更新信息，请稍后重试或打开发布页。") from exc
    if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
        raise ValueError("暂未获取到正式版本，请打开发布页查看。")
    tag = release.get("tag_name")
    # Older Releases used a version suffix; GitHub replaces spaces with dots on upload.
    names = installer_names(tag)
    portable = portable_root() is not None if portable is None else portable
    if portable:
        names = (f'{APP_SLUG}-Portable-v{tag.removeprefix("v")}.zip',)
    assets = release.get("assets")
    selected = next((asset for asset in assets if isinstance(asset, dict) and asset.get("name") in names
                     and asset.get("state") == "uploaded" and type(asset.get("size")) is int
                     and asset["size"] > 0), None) if isinstance(assets, list) else None
    if selected is None:
        raise ValueError("正式版" + ('绿色 ZIP' if portable else '安装包') + "尚未就绪，请稍后重试或打开发布页。")
    published_at = release.get("published_at")
    digest = selected.get('digest')
    sha256 = digest[7:].lower() if isinstance(digest, str) and re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest) else ''
    return ReleaseInfo(tag, _notes_text(release.get("body")),
                       published_at if isinstance(published_at, str) and len(published_at) <= 40 else "",
                       None if portable else InstallerAsset(tag, selected['name'], selected['size'], sha256))


def release_tag(payload: bytes, *, portable=None) -> str:
    return release_info(payload, portable=portable).tag


def release_tag_from_redirect(location: str | QUrl | None) -> str:
    """Extract and validate a stable release tag from GitHub's /releases/latest redirect."""
    target = location.toString() if isinstance(location, QUrl) else (location if isinstance(location, str) else "")
    if target.startswith("/"):
        target = "https://github.com" + target
    if target.rstrip("/") == RELEASES_URL:
        raise ValueError("暂未找到正式发布版本，请打开发布页查看。")
    prefix = f"{RELEASES_URL}/tag/"
    if not target.startswith(prefix):
        raise ValueError("GitHub 暂时限制了请求，请稍后重试或打开发布页。")
    tag = target[len(prefix):]
    version_parts(tag)
    return tag


class UpdateChecker(QObject):
    changed = pyqtSignal()

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.busy = False
        self.message = "点击检查最新正式版。"
        self.error = ""
        self.last_check_succeeded = False
        self.installer = None  # A live GitHub response or a verified catalog is required.
        self.release_source = "GitHub"
        self.downloading = False
        self.downloaded = None
        self.latest_tag = str(settings.value("updates/latestTag", ""))
        try:
            version_parts(self.latest_tag)
        except ValueError:
            self.latest_tag = ""
        self.release_notes = ""
        self.published_at = ""
        cached = settings.value("updates/releaseDetails", "")
        if self.latest_tag and isinstance(cached, str) and len(cached) <= MAX_RESPONSE_BYTES:
            try:
                details = json.loads(cached)
                if isinstance(details, dict) and details.get("tag") == self.latest_tag:
                    self.release_notes = _notes_text(details.get("notes"))
                    date = details.get("published_at")
                    self.published_at = date if isinstance(date, str) and len(date) <= 40 else ""
            except (ValueError, RecursionError):
                pass
        self._manager = None
        self._reply = None
        self._buffer = bytearray()
        self._failure = ""
        self._fallback = False
        self._checking_mirror = False
        self._github_error = ""
        self._stopping = False
        self._automatic_timer = QTimer(self)
        self._automatic_timer.setInterval(60 * 60 * 1000)
        self._automatic_timer.timeout.connect(self.check_if_due)
        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.setInterval(15000)
        self._startup_timer.timeout.connect(self.check_if_due)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.setInterval(15000)
        self._deadline.timeout.connect(self._timeout)

    @property
    def update_available(self) -> bool:
        if not self.latest_tag:
            return False
        return newer_than_current(self.latest_tag)

    @property
    def can_self_update(self):
        return callable(getattr(self.parent(), 'install_update', None)) and installed_directory() is not None

    @property
    def automatic(self) -> bool:
        return self.settings.value("updates/automatic", True, type=bool)

    def set_automatic(self, enabled: bool) -> None:
        self.settings.setValue("updates/automatic", enabled)
        self.settings.sync()
        if enabled:
            self.start()
        else:
            self._startup_timer.stop()
            self._automatic_timer.stop()
        self.changed.emit()

    @property
    def reminders_enabled(self) -> bool:
        return self.settings.value("updates/reminders", True, type=bool)

    def set_reminders_enabled(self, enabled: bool) -> None:
        self.settings.setValue("updates/reminders", enabled)
        self.settings.sync()
        self.changed.emit()

    def start(self) -> None:
        if installed_directory() is not None:
            from app.installerupdate import clear_installed_packages
            QTimer.singleShot(0, clear_installed_packages)
        # Called by production entry points, never implicitly by a test window.
        if not self.automatic:
            return
        self._startup_timer.start()
        self._automatic_timer.start()

    def stop(self) -> None:
        self._startup_timer.stop()
        self._automatic_timer.stop()
        self._stopping = True
        if self._reply is not None:
            self._reply.abort()

    def check_if_due(self) -> None:
        if not self.automatic or self.busy:
            return
        try:
            last = float(self.settings.value("updates/lastAttempt", 0))
        except (TypeError, ValueError):
            last = 0
        elapsed = time.time() - last
        if 0 <= elapsed < CHECK_INTERVAL:
            return
        self.check()

    def check(self) -> None:
        if self.busy or self.downloading:
            return
        self.settings.setValue("updates/lastAttempt", time.time())
        self.settings.sync()
        self.busy = True
        self.message = tr("正在检查更新…")
        self.error = ""
        self.installer = None
        self._fallback = False
        self._checking_mirror = False
        self._github_error = ""
        self._stopping = False
        self._start_request(LATEST_RELEASE_API, head=False)
        self.changed.emit()

    def _start_request(self, url: str, *, head: bool) -> None:
        # Lazy import keeps the first window light; Qt uses Windows Schannel TLS.
        from PyQt6.QtNetwork import QNetworkAccessManager

        if self._manager is None:
            self._manager = QNetworkAccessManager(self)
        request = anonymous_request(url, 10000)
        if url == LATEST_RELEASE_API:
            request.setRawHeader(b"Accept", b"application/vnd.github+json")
            request.setRawHeader(b"X-GitHub-Api-Version", b"2026-03-10")
        elif self._checking_mirror:
            request.setRawHeader(b"Accept", b"application/json")
        self._buffer.clear()
        self._failure = ""
        self._reply = self._manager.head(request) if head else self._manager.get(request)
        self._reply.setReadBufferSize(64 * 1024)
        self._reply.readyRead.connect(self._read_response)
        self._reply.finished.connect(self._finished)
        self._deadline.start()

    def _read_response(self) -> None:
        if self._reply.bytesAvailable():
            self._buffer.extend(bytes(self._reply.readAll()))
        if len(self._buffer) > MAX_RESPONSE_BYTES:
            self._failure = "更新信息过大，请打开发布页查看。"
            if not self._reply.isFinished():
                self._reply.abort()

    def _timeout(self) -> None:
        if self._reply is not None:
            self._failure = "检查超时，请稍后重试或打开发布页。"
            self._reply.abort()

    def _finished(self) -> None:
        from PyQt6.QtNetwork import QNetworkReply, QNetworkRequest

        self._deadline.stop()
        self._read_response()
        reply = self._reply
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        self._reply = None
        reply.deleteLater()
        if self._stopping:
            self._buffer.clear()
            self.busy = False
            return
        if (not self._failure and not self._fallback and not self._checking_mirror and not mirror.gitee_enabled()
                and status in (403, 429) and self._manager is not None):
            self._fallback = True
            self._start_request(LATEST_RELEASE_URL, head=True)
            return
        try:
            if self._failure:
                raise ValueError(self._failure)
            if self._checking_mirror:
                if reply.error() != QNetworkReply.NetworkError.NoError or status != 200:
                    raise ValueError(tr("无法连接 Gitee 或读取备用发布清单。"))
                try:
                    releases = mirror.read_index(mirror.index_file(self._buffer))
                except ValueError:
                    raise ValueError(tr("Gitee 备用发布清单未通过校验。")) from None
                latest = next((item for item in releases if version_parts(item.tag) > APP_VERSION_PARTS
                               and (not self.latest_tag or version_parts(item.tag) >= version_parts(self.latest_tag))),
                              None)
                if latest is None:
                    raise ValueError(tr("Gitee 暂无可用的已校验新版。"))
                file = latest.installer
                info = ReleaseInfo(latest.tag, _notes_text(latest.notes), latest.published_at,
                                   None if portable_root() else InstallerAsset(
                                       file.tag, file.name, file.size, file.sha256, from_mirror=True))
            elif self._fallback:
                if reply.error() == QNetworkReply.NetworkError.SslHandshakeFailedError:
                    raise ValueError("安全连接验证失败，请检查系统时间或网络，或打开发布页。")
                if status == 404:
                    raise ValueError("暂未找到正式发布版本，请打开发布页查看。")
                if reply.error() != QNetworkReply.NetworkError.NoError or status not in (301, 302, 303, 307, 308):
                    raise ValueError("GitHub 暂时限制了请求，请稍后重试或打开发布页。")
                location = reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute)
                if not location and hasattr(reply, "rawHeader"):
                    location = bytes(reply.rawHeader(b"Location")).decode("ascii", "replace")
                tag = release_tag_from_redirect(location)
                same_tag = tag == self.latest_tag
                info = ReleaseInfo(tag, self.release_notes if same_tag else "", self.published_at if same_tag else "",
                                   None if portable_root() else InstallerAsset(tag, mirror.INSTALLER_NAME))
            else:
                if status in (403, 429):
                    raise ValueError("GitHub 暂时限制了请求，请稍后重试或打开发布页。")
                if status == 404:
                    raise ValueError("暂未找到正式发布版本，请打开发布页查看。")
                if reply.error() == QNetworkReply.NetworkError.SslHandshakeFailedError:
                    raise ValueError("安全连接验证失败，请检查系统时间或网络，或打开发布页。")
                if reply.error() != QNetworkReply.NetworkError.NoError or status != 200:
                    raise ValueError("无法连接 GitHub，请检查网络后重试，或打开发布页。")
                info = release_info(bytes(self._buffer))
            self.latest_tag = info.tag
            self.release_notes = info.notes
            self.published_at = info.published_at
            self.installer = info.installer
            self.release_source = "Gitee" if self._checking_mirror else "GitHub"
            self.settings.setValue("updates/latestTag", self.latest_tag)
            self.settings.setValue("updates/releaseDetails", json.dumps({
                "tag": self.latest_tag, "notes": self.release_notes, "published_at": self.published_at,
            }, ensure_ascii=False))
            self.settings.sync()
            self.error = ""
            self.last_check_succeeded = True
            if self.update_available:
                self.message = f"发现新版本 {self.latest_tag}。"
            elif APP_IS_PRERELEASE:
                self.message = f"当前为预览版（v{__version__}），最新正式版为 {self.latest_tag}。"
            else:
                self.message = f"当前已是最新版本（v{__version__}）。"
        except ValueError as exc:
            self.installer = None
            self.last_check_succeeded = False
            if not self._checking_mirror and mirror.gitee_enabled():
                self._checking_mirror = True
                self._github_error = str(exc)
                self.message = tr("正在检查 Gitee 备用源…")
                self._start_request(mirror.index_url(), head=False)
                self.changed.emit()
                return
            details = f'{self._github_error} {exc}' if self._checking_mirror else str(exc)
            self.message = details + ' ' + tr("可检查网络后重试，或从蓝奏云手动更新。")
            self.error = self.message
        self._buffer.clear()
        self._checking_mirror = self._fallback = False
        self.busy = False
        self.changed.emit()

    def open_release_page(self) -> bool:
        # Construct from the fixed repository and a validated tag, not html_url.
        release_base = mirror.gitee_releases_url() if self.release_source == "Gitee" else RELEASES_URL
        url = f"{release_base}/tag/{self.latest_tag}" if self.latest_tag else LATEST_RELEASE_URL
        if QDesktopServices.openUrl(QUrl(url)):
            return True
        self.message = f"无法打开浏览器，请手动访问：{url}"
        self.error = self.message
        self.changed.emit()
        return False
