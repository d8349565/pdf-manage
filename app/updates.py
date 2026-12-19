"""Check stable public releases and select the matching distribution asset."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from PyQt6.QtCore import QLockFile, QObject, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices

from app import APP_EDGE_URL, APP_IS_PRERELEASE, APP_PROJECT_URL, APP_SLUG, APP_VERSION_PARTS, __version__
from app import release_mirror as mirror
from app.i18n import tr
from app.runtime import installed_directory, is_msix, portable_root, settings_fallback_directory

RELEASES_URL = f"{APP_PROJECT_URL}/releases"
LATEST_RELEASE_URL = f"{RELEASES_URL}/latest"
LATEST_RELEASE_API = "https://api.github.com/repos/" + APP_PROJECT_URL.split("github.com/", 1)[1] + "/releases/latest"
GITHUB_SOURCE = "GitHub"
GITEE_SOURCE = "Gitee"
UPDATE_SOURCE_KEY = "updates/source"
AUTOMATIC_UPDATES_KEY = "updates/automatic"
UPDATE_REMINDERS_KEY = "updates/reminders"
UPDATE_APIS = {
    GITHUB_SOURCE: LATEST_RELEASE_API,
    GITEE_SOURCE: f"{mirror.gitee_api_url()}/releases/latest",
}
EDGE_UPDATE_APIS = {
    GITHUB_SOURCE: f"{APP_EDGE_URL}/latest.json",
    GITEE_SOURCE: f"{APP_EDGE_URL}/gitee-latest.json",
}
CHECK_RETRY_DELAY = 30 * 60
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_NOTES_CHARS = 64 * 1024
STATS_TZ = timezone(timedelta(hours=8))
SHARED_PERIODS_FILE = "update-periods.json"
PORTABLE_LOCAL_PERIODS = "updates/portableLocalPeriods"
FIRST_PENDING = "updates/firstPending"
RETRY_AFTER = "updates/retryAfter"
_SHARED_PERIOD_FIELDS = (
    ("updates/seenEver", "seenEver"),
    ("updates/seenDay", "seenDay"),
    ("updates/seenWeek", "seenWeek"),
    ("updates/seenMonth", "seenMonth"),
)


def period_store_path() -> Path:
    return settings_fallback_directory() / SHARED_PERIODS_FILE


def _read_shared_periods(store_path: Path | None = None) -> dict[str, str | bool]:
    path = period_store_path() if store_path is None else store_path
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, str | bool] = {}
    if data.get("seenEver") is True:
        result["updates/seenEver"] = True
    for key, field in _SHARED_PERIOD_FIELDS[1:]:
        value = data.get(field)
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-(?:W[0-9]{2}|[0-9]{2}(?:-[0-9]{2})?)", value):
            result[key] = value
    return result


def _write_shared_periods(snapshot: dict[str, str | bool], store_path: Path | None = None) -> bool:
    path = period_store_path() if store_path is None else store_path
    payload = {field: snapshot[key] for key, field in _SHARED_PERIOD_FIELDS if key in snapshot}
    if not payload:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".periods-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=True, separators=(",", ":"))
            os.replace(temp_name, path)
            return True
        except OSError:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    except OSError:
        pass
    return False


def _uses_local_periods(settings) -> bool:
    # After migration, carrying a portable folder to a different computer must
    # not carry the old computer's activity or first-use history with it.
    return portable_root() is not None and settings.value(PORTABLE_LOCAL_PERIODS, False, type=bool)


def _legacy_profile(settings) -> bool:
    # Only a tag cached before first-use tracking is evidence of an upgrade.
    return (not _uses_local_periods(settings) and not settings.value(FIRST_PENDING, False, type=bool)
            and bool(str(settings.value("updates/latestTag", "")).strip()))


def _period_values(current: datetime) -> tuple[tuple[str, str, str], ...]:
    iso = current.isocalendar()
    return (
        ("updates/seenDay", "d", current.date().isoformat()),
        ("updates/seenWeek", "w", f"{iso.year}-W{iso.week:02d}"),
        ("updates/seenMonth", "m", current.strftime("%Y-%m")),
    )


def save_period_marks(settings, pending: dict[str, str | bool], store_path: Path | None = None) -> None:
    shared = _read_shared_periods(store_path)
    snapshot = shared.copy()
    use_profile = not _uses_local_periods(settings)
    if pending.get("updates/seenEver") or (use_profile and settings.value("updates/seenEver", False, type=bool)):
        snapshot["updates/seenEver"] = True
    for key, _flag, period in _period_values(datetime.fromtimestamp(time.time(), STATS_TZ)):
        value = pending.get(key)
        if value is None and use_profile:
            value = settings.value(key, "")
        # Prefer this period even after correcting a clock set in the future.
        # Otherwise keep the later ISO period across folders and late replies.
        previous = snapshot.get(key, "")
        if isinstance(value, str) and (value > previous or (key in pending and value == period)):
            snapshot[key] = value
    saved = (bool(shared) and shared == snapshot) or _write_shared_periods(snapshot, store_path)
    portable = portable_root() is not None
    if portable:
        settings.setValue(PORTABLE_LOCAL_PERIODS, saved)
    if not saved or not portable:
        for key, value in snapshot.items():
            settings.setValue(key, value)
    settings.remove(FIRST_PENDING)
    settings.remove(RETRY_AFTER)
    settings.sync()


def update_check_disclosure() -> str:
    return tr('自动和手动检查更新优先连接 {p0}，会发送程序版本、安装渠道和首次、日、周、月使用标记。请求不含文档内容、文件路径或设备标识。',
              p0=QUrl(APP_EDGE_URL).host())


def distribution_mode() -> str:
    if is_msix():
        return "msix"
    if portable_root() is not None:
        return "portable"
    if installed_directory() is not None:
        return "setup"
    return "other" if getattr(sys, "frozen", False) else "dev"


def edge_check_url(source: str, settings, *, now: datetime | None = None,
                   store_path: Path | None = None) -> tuple[str, dict[str, str | bool]]:
    """Build the anonymous edge check URL with client-side period dedup flags."""
    current = (now or datetime.now(STATS_TZ)).astimezone(STATS_TZ)
    shared = _read_shared_periods(store_path)
    use_profile = not _uses_local_periods(settings)
    seen_ever = shared.get("updates/seenEver") or (use_profile and settings.value("updates/seenEver", False, type=bool))
    params = [("mode", distribution_mode())]
    pending: dict[str, str | bool] = {}
    if not seen_ever:
        pending["updates/seenEver"] = True
        if not _legacy_profile(settings):
            params.append(("n", "1"))
    for key, flag, value in _period_values(current):
        if shared.get(key) != value and not (use_profile and settings.value(key, "") == value):
            params.append((flag, "1"))
            pending[key] = value
    return f"{EDGE_UPDATE_APIS[source]}?{urlencode(params)}", pending


@dataclass(frozen=True)
class InstallerAsset:
    tag: str
    name: str
    size: int = 0
    sha256: str = ""
    source: str = GITHUB_SOURCE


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


def release_info(payload: bytes, *, portable=None, source=GITHUB_SOURCE) -> ReleaseInfo:
    """Read a stable release from the selected official repository."""
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("更新信息过大，请打开发布页查看。")
    try:
        release = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("无法读取更新信息，请稍后重试或打开发布页。") from exc
    # Gitee's public release API does not have a draft field.
    if (not isinstance(release, dict) or release.get("draft", source != GITEE_SOURCE) is not False
            or release.get("prerelease") is not False):
        raise ValueError("暂未获取到正式版本，请打开发布页查看。")
    tag = release.get("tag_name")
    # Older Releases used a version suffix; GitHub replaces spaces with dots on upload.
    names = installer_names(tag)
    portable = portable_root() is not None if portable is None else portable
    if portable:
        names = (f'{APP_SLUG}-Portable-v{tag.removeprefix("v")}.zip',)
    assets = release.get("assets")
    assets = assets if isinstance(assets, list) else []
    if source == GITEE_SOURCE:
        # Gitee lists names and URLs, with no upload state, size, or digest.
        available = {asset['name'] for asset in assets
                     if isinstance(asset, dict) and asset.get('name') in (*names, mirror.CHECKSUMS_NAME)
                     and asset.get('browser_download_url') == mirror.gitee_download_url(tag, asset['name'])}
        name = next((name for name in names if name in available), None)
        if not name or not portable and mirror.CHECKSUMS_NAME not in available:
            raise ValueError(tr('Gitee 的正式版下载附件尚未就绪。'))
        selected = {'name': name, 'size': 0}
    else:
        selected = next((asset for asset in assets if isinstance(asset, dict) and asset.get("name") in names
                         and asset.get("state") == "uploaded" and type(asset.get("size")) is int
                         and asset["size"] > 0), None)
    if selected is None:
        raise ValueError("正式版" + ('绿色 ZIP' if portable else '安装包') + "尚未就绪，请稍后重试或打开发布页。")
    published_at = release.get("created_at" if source == GITEE_SOURCE else "published_at")
    digest = selected.get('digest')
    sha256 = digest[7:].lower() if isinstance(digest, str) and re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest) else ''
    return ReleaseInfo(tag, _notes_text(release.get("body")),
                       published_at if isinstance(published_at, str) and len(published_at) <= 40 else "",
                       None if portable else InstallerAsset(tag, selected['name'], selected['size'], sha256, source))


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
        self.managed_by_store = is_msix()
        self.busy = False
        self.message = tr("点击检查最新正式版。")
        self.error = ""
        self.last_check_succeeded = False
        self.installer = None  # Cached release notes cannot authorize a download.
        self.release_source = self.preferred_source
        self._latest_tag_source = GITHUB_SOURCE
        self._github_page_uses_edge = True
        self.downloading = False
        self.downloaded = None
        self.latest_tag = "" if self.managed_by_store else str(settings.value("updates/latestTag", ""))
        try:
            version_parts(self.latest_tag)
        except ValueError:
            self.latest_tag = ""
        self.release_notes = ""
        self.published_at = ""
        cached = settings.value("updates/releaseDetails", "") if self.latest_tag else ""
        if self.latest_tag and isinstance(cached, str) and len(cached) <= MAX_RESPONSE_BYTES:
            try:
                details = json.loads(cached)
                if isinstance(details, dict) and details.get("tag") == self.latest_tag:
                    self.release_notes = _notes_text(details.get("notes"))
                    date = details.get("published_at")
                    self.published_at = date if isinstance(date, str) and len(date) <= 40 else ""
                    source = details.get("source")
                    if isinstance(source, str) and source in UPDATE_APIS:
                        self._latest_tag_source = source
                        if source == GITHUB_SOURCE:
                            self._github_page_uses_edge = details.get("via_edge") is not False
            except (ValueError, RecursionError):
                pass
        self._manager = None
        self._reply = None
        self._buffer = bytearray()
        self._failure = ""
        self._fallback = False
        self._using_edge = False
        self._period_lock: QLockFile | None = None
        self._pending_periods: dict[str, str | bool] | None = None
        self._checking_source = self.preferred_source
        self._primary_error = ""
        self._stopping = False
        self._automatic_timer = QTimer(self)
        self._automatic_timer.setInterval(5 * 60 * 1000)
        self._automatic_timer.timeout.connect(self.check_if_due)
        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.setInterval(1500)
        self._startup_timer.timeout.connect(self.check_if_due)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.setInterval(15000)
        self._deadline.timeout.connect(self._timeout)

    @property
    def update_available(self) -> bool:
        return not self.managed_by_store and bool(self.latest_tag) and newer_than_current(self.latest_tag)

    @property
    def can_self_update(self):
        return (not self.managed_by_store and callable(getattr(self.parent(), 'install_update', None))
                and installed_directory() is not None)

    @property
    def automatic(self) -> bool:
        return not self.managed_by_store and self.settings.value(AUTOMATIC_UPDATES_KEY, True, type=bool)

    def set_automatic(self, enabled: bool) -> None:
        self.settings.setValue(AUTOMATIC_UPDATES_KEY, enabled)
        self.settings.sync()
        self.apply_preferences({AUTOMATIC_UPDATES_KEY})

    @property
    def reminders_enabled(self) -> bool:
        return not self.managed_by_store and self.settings.value(UPDATE_REMINDERS_KEY, True, type=bool)

    def set_reminders_enabled(self, enabled: bool) -> None:
        self.settings.setValue(UPDATE_REMINDERS_KEY, enabled)
        self.settings.sync()
        self.apply_preferences({UPDATE_REMINDERS_KEY})

    @property
    def preferred_source(self) -> str:
        source = self.settings.value(UPDATE_SOURCE_KEY, GITHUB_SOURCE, type=str)
        return source if source in UPDATE_APIS else GITHUB_SOURCE

    def set_preferred_source(self, source: str) -> None:
        if source not in UPDATE_APIS or source == self.preferred_source or self.busy or self.downloading:
            return
        self.settings.setValue(UPDATE_SOURCE_KEY, source)
        self.settings.sync()
        self.apply_preferences({UPDATE_SOURCE_KEY})

    def apply_preferences(self, changed_keys) -> None:
        if UPDATE_SOURCE_KEY in changed_keys:
            self.release_source = self.preferred_source
            self.last_check_succeeded = False
            self.installer = None
            self.error = ""
            self.message = tr("点击检查最新正式版。")
        if AUTOMATIC_UPDATES_KEY in changed_keys:
            if self.automatic:
                self.start()
            else:
                self._startup_timer.stop()
                self._automatic_timer.stop()
        self.changed.emit()

    def start(self) -> None:
        if self.managed_by_store:
            return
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
        self._finish_periods()

    def _attempted_today(self, now: float) -> bool:
        try:
            last = float(self.settings.value("updates/lastAttempt", 0))
            if not 0 < last <= now:
                return False
            today = datetime.fromtimestamp(now, STATS_TZ).date()
            if datetime.fromtimestamp(last, STATS_TZ).date() != today:
                return False
        except (TypeError, ValueError, OSError, OverflowError):
            return False
        # A completed portable check on another computer cannot cover this one.
        if _uses_local_periods(self.settings) and not self.settings.contains(RETRY_AFTER):
            return _read_shared_periods().get("updates/seenDay") == today.isoformat()
        return True

    def check_if_due(self) -> None:
        if self.managed_by_store:
            return
        self.settings.sync()
        if not self.automatic or self.busy:
            return
        now = time.time()
        if self._attempted_today(now):
            try:
                retry = float(self.settings.value(RETRY_AFTER, 0))
            except (TypeError, ValueError):
                return
            if not 0 < retry <= now:
                return
            # Another folder may already have completed today's report.
            _, pending = edge_check_url(self.preferred_source, self.settings, now=datetime.fromtimestamp(now, STATS_TZ))
            if not pending:
                self.settings.remove(RETRY_AFTER)
                self.settings.sync()
                return
        self.check()

    def _claim_periods(self) -> bool:
        # The claim must cover reading, the asynchronous request and the save.
        # Never wait on another window in the UI thread.
        path = period_store_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return True  # Same profile-only fallback as an unwritable period file.
        lock = QLockFile(str(path) + ".lock")
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            return lock.error() != QLockFile.LockError.LockFailedError
        self._period_lock = lock
        return True

    def _finish_periods(self, *, confirmed: bool = False) -> None:
        try:
            if confirmed and self._pending_periods is not None:
                save_period_marks(self.settings, self._pending_periods)
        finally:
            self._pending_periods = None
            if self._period_lock is not None:
                self._period_lock.unlock()
                self._period_lock = None

    def _prepare_edge_check(self) -> str:
        claimed = self._claim_periods()
        self.settings.sync()
        now = time.time()
        attempted = self._attempted_today(now)
        url, pending = edge_check_url(self._checking_source, self.settings, now=datetime.fromtimestamp(now, STATS_TZ))
        if pending.get("updates/seenEver") and not _legacy_profile(self.settings):
            # Persist before a direct fallback can cache its release tag.
            self.settings.setValue(FIRST_PENDING, True)
        if claimed:
            self._pending_periods = pending
        else:
            # A manual check can still fetch its selected release independently.
            url = f"{EDGE_UPDATE_APIS[self._checking_source]}?{urlencode({'mode': distribution_mode()})}"
        # Arm once, before dispatch, so a lost connection or shutdown survives
        # restart. Acknowledgement disarms it. A second attempt consumes it.
        if claimed or not attempted:
            self.settings.setValue("updates/lastAttempt", now)
            if pending:
                # Zero means today's retry was spent, even after a restart.
                self.settings.setValue(RETRY_AFTER, 0 if attempted else now + CHECK_RETRY_DELAY)
            else:
                self.settings.remove(RETRY_AFTER)
        self.settings.sync()
        return url

    def check(self) -> None:
        if self.managed_by_store or self.busy or self.downloading:
            return
        self.settings.sync()
        self.busy = True
        self.message = tr("正在检查更新…")
        self.error = ""
        self.installer = None
        self._fallback = False
        self._using_edge = True
        self._checking_source = self.preferred_source
        self._primary_error = ""
        self._stopping = False
        try:
            self._start_request(self._prepare_edge_check(), head=False)
        except Exception:
            self._finish_periods()
            self.busy = False
            raise
        self.changed.emit()

    def _start_request(self, url: str, *, head: bool) -> None:
        # Lazy import keeps the first window light; Qt uses Windows Schannel TLS.
        from PyQt6.QtNetwork import QNetworkAccessManager

        if self._manager is None:
            self._manager = QNetworkAccessManager(self)
        request = anonymous_request(url, 6000 if self._using_edge else 10000)
        if url == LATEST_RELEASE_API:
            request.setRawHeader(b"Accept", b"application/vnd.github+json")
            request.setRawHeader(b"X-GitHub-Api-Version", b"2026-03-10")
        elif self._using_edge or self._checking_source == GITEE_SOURCE:
            request.setRawHeader(b"Accept", b"application/json")
        self._buffer.clear()
        self._failure = ""
        self._reply = self._manager.head(request) if head else self._manager.get(request)
        self._reply.setReadBufferSize(64 * 1024)
        self._reply.readyRead.connect(self._read_response)
        self._reply.finished.connect(self._finished)
        self._deadline.start(8000 if self._using_edge else 15000)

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
            self._finish_periods()
            self._buffer.clear()
            self.busy = False
            return
        source = self._checking_source
        if (not self._failure and not self._fallback and not self._using_edge
                and source == GITHUB_SOURCE and status in (403, 429) and self._manager is not None):
            self._fallback = True
            self._start_request(LATEST_RELEASE_URL, head=True)
            return
        try:
            if self._failure:
                raise ValueError(self._failure)
            if self._fallback:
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
                    raise ValueError(tr("{p0} 暂时限制了请求，请稍后重试或打开发布页。", p0=source))
                if status == 404:
                    raise ValueError("暂未找到正式发布版本，请打开发布页查看。")
                if reply.error() == QNetworkReply.NetworkError.SslHandshakeFailedError:
                    raise ValueError("安全连接验证失败，请检查系统时间或网络，或打开发布页。")
                if reply.error() != QNetworkReply.NetworkError.NoError or status != 200:
                    raise ValueError(tr("无法连接 {p0}，请检查网络后重试，或打开发布页。", p0=source))
                info = release_info(bytes(self._buffer), source=source)
                if self._using_edge:
                    # A 200 from a captive portal is not an acknowledgement.
                    self._finish_periods(confirmed=True)
                if (source == GITEE_SOURCE and self.latest_tag
                        and version_parts(info.tag) < version_parts(self.latest_tag)):
                    raise ValueError(tr("Gitee 尚未同步已发现的新版。"))
            self.latest_tag = info.tag
            self.release_notes = info.notes
            self.published_at = info.published_at
            self.installer = info.installer
            self.release_source = self._latest_tag_source = source
            if source == GITHUB_SOURCE:
                self._github_page_uses_edge = self._using_edge
            self.settings.setValue("updates/latestTag", self.latest_tag)
            self.settings.setValue("updates/releaseDetails", json.dumps({
                "tag": self.latest_tag, "notes": self.release_notes, "published_at": self.published_at,
                "source": source, "via_edge": self._using_edge,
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
            if self._using_edge:
                # The existing worker logs the hit before returning an upstream 502.
                self._finish_periods(confirmed=status == 502 and not self._failure)
            if self._using_edge and self._manager is not None:
                self._using_edge = False
                self._github_page_uses_edge = False
                self._fallback = False
                self._start_request(UPDATE_APIS[source], head=False)
                return
            if not self._primary_error and self._manager is not None:
                self._primary_error = f'{source} · {exc}'
                self._checking_source = GITEE_SOURCE if source == GITHUB_SOURCE else GITHUB_SOURCE
                self._fallback = False
                self._using_edge = False
                self.message = tr("正在检查 {p0} 备用源…", p0=self._checking_source)
                self._start_request(UPDATE_APIS[self._checking_source], head=False)
                self.changed.emit()
                return
            details = f'{self._primary_error} {source} · {exc}' if self._primary_error else str(exc)
            self.message = details + ' ' + tr("可检查网络后重试，或从蓝奏云手动更新。")
            self.error = self.message
        self._buffer.clear()
        self._fallback = False
        self._using_edge = False
        self.busy = False
        self.changed.emit()

    def open_release_page(self) -> bool:
        if self.managed_by_store:
            return False
        # Construct from the fixed repository and a validated tag, not html_url.
        gitee = self.release_source == GITEE_SOURCE
        if gitee:
            release_base = mirror.gitee_releases_url()
            url = release_base
            if self.latest_tag and self.release_source == self._latest_tag_source:
                url = f"{release_base}/tag/{self.latest_tag}"
        elif self._github_page_uses_edge:
            url = f"{APP_EDGE_URL}/go/releases"
            if self.latest_tag and self.release_source == self._latest_tag_source:
                tag = self.latest_tag if self.latest_tag.startswith("v") else f"v{self.latest_tag}"
                url = f"{APP_EDGE_URL}/go/tag/{tag}"
        else:
            url = LATEST_RELEASE_URL
            if self.latest_tag and self.release_source == self._latest_tag_source:
                url = f"{RELEASES_URL}/tag/{self.latest_tag}"
        if QDesktopServices.openUrl(QUrl(url)):
            return True
        self.message = f"无法打开浏览器，请手动访问：{url}"
        self.error = self.message
        self.changed.emit()
        return False
