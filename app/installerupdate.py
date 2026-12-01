"""Download and verify a Windows installer or OCR add-on using Qt's TLS backend."""
import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtSignal
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from app import APP_SLUG
from app.i18n import tr
from app import release_mirror as mirror
from app.runtime import installed_directory
from app.storage import data_directory
from app.updates import InstallerAsset, RELEASES_URL, anonymous_request, installer_names, newer_than_current

MAX_INSTALLER = 512 * 1024 * 1024
CDN_HOSTS = {'release-assets.githubusercontent.com', 'objects.githubusercontent.com', 'github-releases.githubusercontent.com'}
# Location and digest of the official package for OCR_COMPATIBILITY, independent of the app version.
OCR_PACKAGE = InstallerAsset('v1.3.1', mirror.OCR_NAME, 95_931_328,
                             'c7ac06998402d0e8a2bf77f52eb477e29f3dcba153db1422c9a6397390989218')


def asset_url(tag, name):
    allowed = installer_names(tag)
    if name not in (*allowed, mirror.CHECKSUMS_NAME, mirror.OCR_NAME):
        raise ValueError(tr('安装包信息不完整。'))
    return QUrl(f'{RELEASES_URL}/download/{tag}/{quote(name)}')


def allowed_redirect(url, original):
    return (url.isValid() and url.scheme() == 'https' and not url.userInfo() and url.port(443) == 443
            and not url.hasFragment() and (url.host() in CDN_HOSTS or url == original))


def manifest_digest(data, name):
    try:
        return mirror.checksum_from_text(data, name)
    except ValueError:
        raise ValueError(tr('无法核对安装包的 SHA-256 校验值。')) from None


def installer_cache():
    return data_directory() / 'updates'


def open_for_launch(path):
    if os.name != 'nt':
        return path.open('rb')
    import _winapi
    import msvcrt
    # FILE_SHARE_READ alone prevents replacement or writes between hashing and CreateProcess.
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, 'rb')


def clear_installed_packages():
    """After a successful update, remove only this updater's obsolete packages."""
    if installed_directory() is None:
        return
    try:
        for file in installer_cache().glob(f'{APP_SLUG}-Setup-v*.exe'):
            match = re.fullmatch(re.escape(APP_SLUG) + r'-Setup-(v[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5})\.exe', file.name)
            if match and not newer_than_current(match[1]):
                file.unlink(missing_ok=True)
    except OSError:
        pass  # Setup may still hold the executable while the new reader starts.


@dataclass(frozen=True)
class DownloadedInstaller:
    asset: InstallerAsset
    path: Path
    digest: str
    size: int

    def launch(self):
        location = installed_directory()
        if location is None or not newer_than_current(self.asset.tag):
            raise ValueError(tr('此更新仅适用于已安装的旧版本。'))
        expected = installer_cache() / f'{APP_SLUG}-Setup-v{self.asset.tag.removeprefix("v")}.exe'
        if self.path != expected or self.path.is_symlink():
            raise ValueError(tr('安装包校验失败，请重新下载。'))
        with open_for_launch(self.path) as stream:
            if os.fstat(stream.fileno()).st_size != self.size or stream.read(2) != b'MZ':
                raise ValueError(tr('安装包校验失败，请重新下载。'))
            stream.seek(0)
            if hashlib.file_digest(stream, 'sha256').hexdigest() != self.digest:
                raise ValueError(tr('安装包校验失败，请重新下载。'))
            subprocess.Popen([str(self.path), '/SP-', '/SILENT', '/NORESTART', '/NOCLOSEAPPLICATIONS',
                              '/NORESTARTAPPLICATIONS', f'/DIR={location}', f'/ZhiXuUpdatePid={os.getpid()}'],
                             cwd=str(self.path.parent), close_fds=True,
                             env={**os.environ, 'PYINSTALLER_RESET_ENVIRONMENT': '1'})


class PackageTransfer(QObject):
    progress = pyqtSignal(int, int)
    source_changed = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, asset, folder, parent=None):
        super().__init__(parent)
        self.asset, self.folder = asset, Path(folder)
        self.manager = QNetworkAccessManager(self)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(lambda: self.fail(tr('下载超时。')))
        self.reply = self.stream = self.partial = self.result = None
        self.received = self.redirects = 0
        self.expected = asset.size
        self.digest = asset.sha256
        self.hash = hashlib.sha256()
        self.metadata = bytearray()
        self.mode = ''
        self.source = 'Gitee' if asset.from_mirror else 'GitHub'
        self.github_error = ''
        self.error = ''
        self.done = self.cancelled = False

    def start(self):
        if self.done or self.reply is not None:
            return
        try:
            if not self.valid_asset() or not 0 <= self.expected <= MAX_INSTALLER:
                raise ValueError(tr('安装包信息不完整。'))
            if self.digest and not mirror.digest_valid(self.digest):
                raise ValueError(tr('无法核对安装包的 SHA-256 校验值。'))
            self.source_changed.emit(self.source)
            if self.asset.from_mirror:
                if not mirror.gitee_enabled() or not self.digest or not self.expected:
                    raise ValueError(tr('Gitee 安装包缺少可信校验信息。'))
                self.begin_file(mirror.gitee_file_url(self.asset))
            else:
                self.begin_github()
        except (OSError, ValueError) as exc:
            self.finish(str(exc))

    def begin_github(self):
        if self.digest:
            self.begin_file(asset_url(self.asset.tag, self.asset.name))
        else:
            self.begin_request('checksums', asset_url(self.asset.tag, mirror.CHECKSUMS_NAME))

    def begin_file(self, url):
        self.folder.mkdir(parents=True, exist_ok=True)
        stream = tempfile.NamedTemporaryFile(prefix='.download-', suffix='.part', dir=self.folder, delete=False)
        self.stream, self.partial = stream, Path(stream.name)
        self.begin_request('package', url)

    def begin_request(self, mode, url):
        self.mode = mode
        self.redirects = 0
        self.metadata.clear()
        self.original = QUrl(url)
        self.deadline.start(20 * 60 * 1000 if mode == 'package' else 15000)
        self.request(self.original)

    def request(self, url):
        request = anonymous_request(url, 30000 if self.mode == 'package' else 10000)
        request.setRawHeader(b'Accept-Encoding', b'identity')
        reply = self.reply = self.manager.get(request)
        reply.setReadBufferSize(256 * 1024)
        reply.readyRead.connect(lambda: self.read(reply))
        reply.finished.connect(lambda: self.complete_request(reply))

    def read(self, reply):
        if reply is not self.reply or self.done:
            return
        try:
            data = bytes(reply.readAll())
            if reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) != 200:
                return
            content_type = reply.header(QNetworkRequest.KnownHeaders.ContentTypeHeader)
            if isinstance(content_type, str) and content_type.split(';', 1)[0].strip().lower() in (
                    'text/html', 'application/xhtml+xml'):
                raise ValueError(tr('下载地址返回了网页，请稍后重试。'))
            if self.mode != 'package':
                limit = mirror.MAX_INDEX_RESPONSE if self.mode == 'index' else mirror.MAX_CHECKSUM_BYTES
                if len(self.metadata) + len(data) > limit:
                    raise ValueError(tr('下载清单超出大小限制。'))
                self.metadata.extend(data)
                return
            length = reply.header(QNetworkRequest.KnownHeaders.ContentLengthHeader)
            if length is not None:
                length = int(length)
                if not 0 < length <= MAX_INSTALLER or self.expected and length != self.expected:
                    raise ValueError(tr('安装包大小与发布记录不符。'))
                self.expected = length
            self.received += len(data)
            if self.received > (self.expected or MAX_INSTALLER):
                raise ValueError(tr('安装包大小与发布记录不符。'))
            if self.stream.write(data) != len(data):
                raise OSError(tr('无法写入下载文件。'))
            self.hash.update(data)
            self.progress.emit(self.received, self.expected)
        except ValueError as exc:
            self.fail(str(exc))
        except OSError as exc:
            self.finish(str(exc))

    def complete_request(self, reply):
        if reply is not self.reply or self.done:
            return
        self.read(reply)
        if reply is not self.reply or self.done:
            return
        self.reply = None
        try:
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if reply.error() != QNetworkReply.NetworkError.NoError:
                raise ValueError(tr('无法获取下载文件。'))
            if status in (301, 302, 303, 307, 308):
                location = reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute)
                url = reply.url().resolved(location) if location else QUrl()
                self.redirects += 1
                allowed = (allowed_redirect(url, self.original) if self.source == 'GitHub' else
                           self.mode == 'package' and mirror.gitee_redirect_allowed(
                               bytes(url.toEncoded()).decode('ascii'), bytes(self.original.toEncoded()).decode('ascii')))
                if self.redirects > 5 or not allowed:
                    raise ValueError(tr('下载地址无效。'))
                self.request(url)
            elif status != 200:
                raise ValueError(tr('无法获取下载文件。'))
            elif self.mode == 'checksums':
                self.digest = manifest_digest(self.metadata, self.asset.name)
                self.begin_github()
            elif self.mode == 'index':
                try:
                    releases = mirror.read_index(mirror.index_file(self.metadata))
                except ValueError:
                    raise ValueError(tr('Gitee 备用发布清单未通过校验。')) from None
                file = self.mirror_asset(releases)
                if (file is None or self.asset.size and file.size != self.asset.size
                        or self.digest and file.sha256 != self.digest):
                    raise ValueError(tr('Gitee 缺少同一版本且校验值一致的下载文件。'))
                self.expected, self.digest = file.size, self.digest or file.sha256
                self.begin_file(mirror.gitee_file_url(file))
            else:
                if not self.received or self.expected and self.received != self.expected or self.hash.hexdigest() != self.digest:
                    raise ValueError(tr('安装包校验失败，请重新下载。'))
                self.stream.close()
                self.stream = None
                self.result = self.publish_file()
                self.partial = None
                self.finish()
        except ValueError as exc:
            self.fail(str(exc))
        except OSError as exc:
            self.finish(str(exc))
        finally:
            reply.deleteLater()

    def cancel(self):
        if not self.done:
            self.cancelled = True
            self.finish()

    def gitee_request(self):
        if mirror.gitee_enabled():
            return 'index', mirror.index_url()
        return None

    def fail(self, error):
        backup = self.gitee_request() if self.source == 'GitHub' else None
        if backup is not None:
            self.github_error = error
            try:
                self.discard_attempt()
                self.source = 'Gitee'
                self.received, self.expected = 0, self.asset.size
                self.hash = hashlib.sha256()
                self.source_changed.emit(self.source)
                mode, url = backup
                if mode == 'package':
                    self.begin_file(url)
                else:
                    self.begin_request(mode, url)
                return
            except OSError as exc:
                error = str(exc)
        if self.github_error:
            error = f'GitHub · {self.github_error} Gitee · {error}'
        elif self.source == 'Gitee':
            error = f'Gitee · {error}'
        self.finish(error)

    def discard_attempt(self):
        self.deadline.stop()
        reply, self.reply = self.reply, None
        if reply is not None:
            reply.abort()
            reply.deleteLater()
        stream, self.stream = self.stream, None
        try:
            if stream is not None:
                stream.close()
        finally:
            if self.partial is not None:
                self.partial.unlink(missing_ok=True)
                self.partial = None

    def finish(self, error=''):
        if self.done:
            return
        self.done, self.error = True, error
        try:
            self.discard_attempt()
        except OSError as exc:
            self.error = self.error or str(exc)
        finally:
            self.finished.emit()


class InstallerTransfer(PackageTransfer):
    def valid_asset(self):
        return self.asset.name in installer_names(self.asset.tag) and newer_than_current(self.asset.tag)

    def mirror_asset(self, releases):
        return next((item.installer for item in releases
                     if item.tag == self.asset.tag and item.installer.name == self.asset.name), None)

    def publish_file(self):
        with self.partial.open('rb') as package:
            if package.read(2) != b'MZ':
                raise ValueError(tr('安装包校验失败，请重新下载。'))
        target = self.folder / f'{APP_SLUG}-Setup-v{self.asset.tag.removeprefix("v")}.exe'
        self.partial.replace(target)
        return DownloadedInstaller(self.asset, target, self.digest, self.received)


class OcrTransfer(PackageTransfer):
    def valid_asset(self):
        return self.asset == OCR_PACKAGE

    def gitee_request(self):
        request = super().gitee_request()
        if request is not None or not self.valid_asset():
            return request
        # The OCR ZIP's size and SHA-256 are pinned in OCR_PACKAGE.
        return 'package', mirror.gitee_file_url(OCR_PACKAGE)

    def mirror_asset(self, releases):
        return next((item.ocr for item in releases
                     if item.ocr_compatibility == mirror.OCR_COMPATIBILITY and item.ocr.sha256 == self.digest), None)

    def publish_file(self):
        try:
            if mirror.zip_ocr_compatibility(self.partial) != mirror.OCR_COMPATIBILITY:
                raise ValueError('Unexpected OCR protocol')
        except ValueError:
            raise ValueError(tr('OCR 增强包与当前程序不兼容，请安装对应版本。')) from None
        target = self.folder / mirror.OCR_NAME
        self.partial.replace(target)
        return target


def download_with_progress(transfer_type, asset, folder, parent, title, hint):
    from app.progress import TaskProgressDialog

    dialog = TaskProgressDialog(title, parent, cancellable=True)
    dialog.hint.setText(hint)
    transfer = transfer_type(asset, folder, dialog)

    def connecting(source):
        dialog.update_progress(0, 0, tr('正在连接 {site}…', site=source))
        dialog.detail.setText(asset.name)

    def report(received, total):
        dialog.update_progress(received, total, tr('正在从 {site} 下载…', site=transfer.source))
        mib = 1024 * 1024
        dialog.detail.setText(f'{received / mib:.1f} / {total / mib:.1f} MiB' if total else f'{received / mib:.1f} MiB')

    transfer.source_changed.connect(connecting)
    transfer.progress.connect(report)
    dialog.canceled.connect(transfer.cancel)
    transfer.finished.connect(dialog.complete)
    QTimer.singleShot(0, transfer.start)
    try:
        dialog.exec()
        return transfer.result, transfer.error
    finally:
        transfer.cancel()
        dialog.deleteLater()
