"""Windows updater and Gitee publication tests with isolated settings and transfers."""
import hashlib
import importlib.util
import json
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from PyQt6.QtCore import QObject, QSettings, QUrl, pyqtSignal
from PyQt6.QtNetwork import QNetworkReply, QNetworkRequest
from PyQt6.QtWidgets import QApplication

from app import installerupdate as transfer
from app import release_mirror as mirror
from app import updates

LATEST = 'v1.3.1'
OLDER = 'v1.3.0'
INSTALLER = b'MZ' + b'official fixture bytes only'
SHA256 = hashlib.sha256(INSTALLER).hexdigest()


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def installed_version(monkeypatch):
    monkeypatch.setattr(updates, 'APP_VERSION_PARTS', (1, 3, 0))


class Reply(QObject):
    readyRead = pyqtSignal()
    finished = pyqtSignal()

    def __init__(self, url):
        super().__init__()
        self.address = url
        self.status = 200
        self.network_error = QNetworkReply.NetworkError.NoError
        self.location = None
        self.content_type = None
        self.data = b''
        self.finished_reading = False

    def url(self):
        return self.address

    def setReadBufferSize(self, _size):
        pass

    def bytesAvailable(self):
        return len(self.data)

    def readAll(self):
        data, self.data = self.data, b''
        return data

    def error(self):
        return self.network_error

    def isFinished(self):
        return self.finished_reading

    def attribute(self, key):
        if key == QNetworkRequest.Attribute.HttpStatusCodeAttribute:
            return self.status
        if key == QNetworkRequest.Attribute.RedirectionTargetAttribute and self.location:
            return QUrl(self.location)

    def header(self, key):
        if key == QNetworkRequest.KnownHeaders.ContentTypeHeader:
            return self.content_type

    def feed(self, data):
        self.data = data
        self.readyRead.emit()

    def respond(self, data=b'', *, status=200, location=None, content_type=None):
        self.status, self.location, self.content_type = status, location, content_type
        self.data = data
        self.finished_reading = True
        self.finished.emit()

    def abort(self):
        self.network_error = QNetworkReply.NetworkError.OperationCanceledError
        self.respond(status=None)


class Network:
    def __init__(self):
        self.replies = []

    @property
    def urls(self):
        return [reply.address.toString() for reply in self.replies]

    def get(self, request):
        for attribute in (QNetworkRequest.Attribute.CookieLoadControlAttribute,
                          QNetworkRequest.Attribute.CookieSaveControlAttribute,
                          QNetworkRequest.Attribute.AuthenticationReuseAttribute):
            assert request.attribute(attribute) == QNetworkRequest.LoadControl.Manual
        assert request.attribute(QNetworkRequest.Attribute.RedirectPolicyAttribute) == QNetworkRequest.RedirectPolicy.ManualRedirectPolicy
        assert not request.hasRawHeader(b'Authorization')
        reply = Reply(request.url())
        self.replies.append(reply)
        return reply


def release_payload(source, tag=LATEST, *, include_checksums=True):
    name = mirror.INSTALLER_NAME
    if source == updates.GITEE_SOURCE:
        names = (name, mirror.CHECKSUMS_NAME) if include_checksums else (name,)
        assets = [{'name': name, 'browser_download_url': mirror.gitee_download_url(tag, name)} for name in names]
        return json.dumps(dict(tag_name=tag, prerelease=False, created_at='2026-12-05T11:59:45Z', assets=assets)).encode()
    assets = [dict(name=name, state='uploaded', size=len(INSTALLER), digest=f'sha256:{SHA256}')]
    return json.dumps(dict(tag_name=tag, draft=False, prerelease=False, assets=assets)).encode()


@pytest.fixture
def checker(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(updates, 'APP_VERSION_PARTS', (1, 3, 0))
    monkeypatch.setattr(updates, 'portable_root', lambda: None)
    monkeypatch.setattr(updates, 'period_store_path', lambda: tmp_path / 'shared-periods.json')
    settings = QSettings(str(tmp_path / 'preferences.ini'), QSettings.Format.IniFormat)
    instance = updates.UpdateChecker(settings)
    network = instance._manager = Network()
    yield instance, network
    instance.stop()


@pytest.mark.parametrize('source', updates.UPDATE_APIS)
@pytest.mark.parametrize('tag', [OLDER, LATEST])
def test_check_starts_at_the_saved_source(checker, source, tag):
    instance, network = checker
    assert instance.preferred_source == updates.GITHUB_SOURCE
    instance.set_preferred_source(source)
    assert updates.UpdateChecker(instance.settings).preferred_source == source

    instance.check()
    network.replies[0].respond(release_payload(source, tag))
    assert len(network.urls) == 1
    assert network.urls[0].split('?', 1)[0] == updates.EDGE_UPDATE_APIS[source]
    assert 'n=1' in network.urls[0] and 'd=1' in network.urls[0] and 'w=1' in network.urls[0] and 'm=1' in network.urls[0]
    assert instance.last_check_succeeded and instance.release_source == source
    assert instance.installer.source == source
    assert instance.update_available == (tag == LATEST)


def _flags(network):
    return set(parse_qs(urlsplit(network.urls[-1]).query))


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=datetime(2026, 12, 6, 23, 59, tzinfo=updates.STATS_TZ).timestamp())
    monkeypatch.setattr(updates, 'time', SimpleNamespace(time=lambda: clock.now))
    return clock


def test_automatic_check_uses_beijing_midnight_and_iso_week(checker, clock):
    instance, network = checker
    instance.check_if_due()
    network.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    clock.now += 59
    instance.check_if_due()
    assert len(network.urls) == 1
    clock.now += 1
    instance.check_if_due()
    assert _flags(network) == {'mode', 'd', 'w'}
    network.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    clock.now += 3600
    instance.check_if_due()
    assert len(network.urls) == 2


@pytest.mark.parametrize('status', [None, 403, 429, 503, 200], ids=['offline', 'blocked', 'limited', 'error', 'html'])
def test_unconfirmed_first_check_survives_direct_success_and_restart(checker, clock, status):
    instance, network = checker
    clock.now += 120
    instance.check_if_due()
    network.replies[-1].respond(b'<html>Login required</html>', status=status)
    network.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    assert instance.last_check_succeeded
    assert not instance.settings.value('updates/seenEver', False, type=bool)
    instance.stop()

    restored = updates.UpdateChecker(QSettings(instance.settings.fileName(), QSettings.Format.IniFormat))
    restored._manager = network
    clock.now += updates.CHECK_RETRY_DELAY - 1
    restored.check_if_due()
    assert len(network.urls) == 2
    clock.now += 1
    restored.check_if_due()
    assert _flags(network) == {'mode', 'n', 'd', 'w', 'm'}
    network.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    assert not restored.settings.contains(updates.FIRST_PENDING)
    restored.check()
    assert _flags(network) == {'mode'}
    restored.stop()


def test_retry_is_bounded_respects_opt_out_and_does_not_lose_first_use(checker, clock):
    instance, network = checker
    clock.now += 120
    instance.check_if_due()
    network.replies[-1].respond(status=None)
    network.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    instance.set_automatic(False)
    clock.now += updates.CHECK_RETRY_DELAY
    instance.check_if_due()
    assert len(network.urls) == 2
    instance.set_automatic(True)
    instance.check_if_due()
    network.replies[-1].respond(status=None)
    network.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    clock.now += 7200
    instance.check_if_due()
    assert len(network.urls) == 4
    clock.now += 86400
    instance.check_if_due()
    assert _flags(network) == {'mode', 'n', 'd', 'w', 'm'}


@pytest.mark.parametrize('finish_first', [True, False])
def test_overlapping_folders_have_one_claim_and_release_it_on_exit(checker, tmp_path, finish_first):
    first, network = checker
    second = updates.UpdateChecker(QSettings(str(tmp_path / 'second.ini'), QSettings.Format.IniFormat))
    second._manager = other = Network()
    first.check()
    assert _flags(network) == {'mode', 'n', 'd', 'w', 'm'}
    second.check()
    assert _flags(other) == {'mode'}
    other.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    assert second.last_check_succeeded and not updates.period_store_path().exists()
    if finish_first:
        network.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    else:
        first.stop()
    second.check()
    assert _flags(other) == ({'mode'} if finish_first else {'mode', 'n', 'd', 'w', 'm'})
    second.stop()


def test_portable_auto_check_stays_with_computer_without_a_tracking_id(checker, clock, tmp_path, monkeypatch):
    instance, network = checker
    monkeypatch.setattr(updates, 'portable_root', lambda: tmp_path)
    portable = json.loads(release_payload(updates.GITHUB_SOURCE))
    portable['assets'][0]['name'] = f'{updates.APP_SLUG}-Portable-{LATEST}.zip'
    payload = json.dumps(portable).encode()
    # Legacy portable flags are imported once on the original computer.
    instance.settings.setValue('updates/seenEver', True)
    instance.settings.setValue('updates/latestTag', LATEST)
    instance.check_if_due()
    assert _flags(network) == {'mode', 'd', 'w', 'm'}
    network.replies[-1].respond(payload)
    assert instance.last_check_succeeded
    instance.stop()
    home = updates.period_store_path()
    assert set(json.loads(home.read_text())) == {'seenEver', 'seenDay', 'seenWeek', 'seenMonth'}
    away = tmp_path / 'another-computer.json'
    monkeypatch.setattr(updates, 'period_store_path', lambda: away)
    moved = updates.UpdateChecker(instance.settings)
    moved._manager = other = Network()
    moved.check_if_due()
    assert _flags(other) == {'mode', 'n', 'd', 'w', 'm'}
    other.replies[-1].respond(payload)
    assert moved.last_check_succeeded
    clock.now += 120
    moved.check_if_due()
    assert _flags(other) == {'mode', 'd', 'w'}
    other.replies[-1].respond(payload)
    moved.stop()
    monkeypatch.setattr(updates, 'period_store_path', lambda: home)
    returned = updates.UpdateChecker(instance.settings)
    returned._manager = back = Network()
    returned.check_if_due()
    assert _flags(back) == {'mode', 'd', 'w'}
    back.replies[-1].respond(payload)
    assert returned.last_check_succeeded
    clock.now += 300
    returned.check_if_due()
    assert len(back.urls) == 1
    returned.stop()


def test_portable_clock_correction_does_not_trigger_repeated_checks(checker, clock, tmp_path, monkeypatch):
    instance, network = checker
    monkeypatch.setattr(updates, 'portable_root', lambda: tmp_path)
    instance.check_if_due()
    network.replies[-1].respond(status=502)
    instance.stop()
    clock.now -= 365 * 86400
    corrected = updates.UpdateChecker(instance.settings)
    corrected._manager = other = Network()
    corrected.check_if_due()
    assert _flags(other) == {'mode', 'd', 'w', 'm'}
    other.replies[-1].respond(status=502)
    corrected.stop()
    restored = updates.UpdateChecker(instance.settings)
    restored._manager = Network()
    clock.now += 10
    restored.check_if_due()
    assert not restored._manager.urls
    restored.stop()


def test_old_folder_and_delayed_response_cannot_rewind_periods(checker, clock, tmp_path):
    instance, network = checker
    old = QSettings(str(tmp_path / 'old.ini'), QSettings.Format.IniFormat)
    _, stale = updates.edge_check_url(updates.GITHUB_SOURCE, old,
                                     now=datetime.fromtimestamp(clock.now, updates.STATS_TZ))
    updates.save_period_marks(old, stale)
    clock.now += 31 * 86400
    instance.check()
    assert _flags(network) == {'mode', 'd', 'w', 'm'}
    network.replies[-1].respond(release_payload(updates.GITHUB_SOURCE))
    saved = updates.period_store_path().read_bytes()
    updates.save_period_marks(old, {})
    updates.save_period_marks(old, stale)
    assert updates.period_store_path().read_bytes() == saved


def test_dispatch_failure_releases_the_claim(checker, monkeypatch):
    instance, network = checker
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError('unavailable transport')

        patch.setattr(instance, '_start_request', fail)
        with pytest.raises(OSError):
            instance.check()
    assert not instance.busy
    instance.check()
    assert _flags(network) == {'mode', 'n', 'd', 'w', 'm'}


@pytest.mark.parametrize('source', updates.UPDATE_APIS)
def test_edge_failure_falls_back_to_direct_source_before_other_source(checker, source, monkeypatch):
    instance, network = checker
    instance.set_preferred_source(source)
    instance.check()

    network.replies[0].respond(status=502)
    network.replies[1].respond(release_payload(source))
    assert [u.split('?', 1)[0] for u in network.urls] == [updates.EDGE_UPDATE_APIS[source], updates.UPDATE_APIS[source]]
    assert '?' not in network.urls[1]
    assert instance.last_check_succeeded and instance.release_source == source
    assert instance.update_available and instance.installer.source == source
    if source == updates.GITHUB_SOURCE:
        opened = []
        monkeypatch.setattr(updates.QDesktopServices, 'openUrl', lambda url: opened.append(url.toString()) or True)
        assert instance.open_release_page()
        assert updates.UpdateChecker(instance.settings).open_release_page()
        assert opened == [f'{updates.RELEASES_URL}/tag/{LATEST}'] * 2


@pytest.mark.parametrize('source', updates.UPDATE_APIS)
def test_failed_check_uses_the_other_release_source(checker, source):
    instance, network = checker
    other = next(name for name in updates.UPDATE_APIS if name != source)
    instance.set_preferred_source(source)
    instance.check()

    network.replies[0].respond(status=502)
    network.replies[1].respond(status=503)
    network.replies[2].respond(release_payload(other))
    assert [u.split('?', 1)[0] for u in network.urls] == [
        updates.EDGE_UPDATE_APIS[source], updates.UPDATE_APIS[source], updates.UPDATE_APIS[other],
    ]
    assert '?' not in network.urls[1] and '?' not in network.urls[2]
    assert instance.update_available and instance.installer.source == other
    assert instance.preferred_source == source


@pytest.mark.parametrize('problem', ['unreachable', 'html', 'missing checksum', 'stale', 'foreign URL'])
def test_invalid_gitee_release_does_not_claim_latest(checker, problem):
    instance, network = checker
    instance.latest_tag = LATEST
    instance.check()
    network.replies[0].respond(status=502)
    network.replies[1].respond(status=503)
    if problem == 'unreachable':
        network.replies[2].respond(status=404)
    elif problem == 'html':
        network.replies[2].respond(b'<html>Login required</html>')
    elif problem == 'missing checksum':
        network.replies[2].respond(release_payload(updates.GITEE_SOURCE, include_checksums=False))
    elif problem == 'stale':
        network.replies[2].respond(release_payload(updates.GITEE_SOURCE, OLDER))
    else:
        network.replies[2].respond(release_payload(updates.GITEE_SOURCE).replace(
            b'https://gitee.com/', b'https://example.org/'))
    assert not instance.last_check_succeeded and not instance.busy and instance.installer is None
    assert 'GitHub' in instance.error and 'Gitee' in instance.error and '重试' in instance.error
    assert '已是最新版本' not in instance.message


def test_update_settings_save_the_source_and_switches(checker):
    from app.updateui import UpdateSettingsDialog

    instance, network = checker
    dialog = UpdateSettingsDialog(instance)
    assert dialog.update_source.currentText() == updates.GITHUB_SOURCE
    dialog.update_source.setCurrentText(updates.GITEE_SOURCE)
    dialog.auto_updates.setChecked(False)
    dialog.update_reminders.setChecked(False)
    restored = updates.UpdateChecker(instance.settings)
    assert restored.preferred_source == updates.GITEE_SOURCE
    assert not restored.automatic and not restored.reminders_enabled
    assert not network.urls
    dialog.deleteLater()


def start_transfer(tmp_path, asset, kind=transfer.InstallerTransfer):
    task = kind(asset, tmp_path)
    network = task.manager = Network()
    task.start()
    return task, network


@pytest.mark.parametrize('source', updates.UPDATE_APIS)
@pytest.mark.parametrize('problem', ['partial', 'checksum unavailable'])
def test_download_switches_sources_for_the_same_tag(qapp, tmp_path, installed_version, source, problem, monkeypatch):
    # On Windows both attempts can see exactly the same system time.
    monkeypatch.setattr('app.output.time', SimpleNamespace(time_ns=lambda: 12340000))
    other = next(name for name in updates.UPDATE_APIS if name != source)
    checksum = '' if problem == 'checksum unavailable' else SHA256
    asset = updates.InstallerAsset(LATEST, mirror.INSTALLER_NAME, len(INSTALLER), checksum, source)
    task, network = start_transfer(tmp_path, asset)
    if problem == 'partial':
        network.replies[0].feed(INSTALLER[:4])
        partial = task.partial
        network.replies[0].abort()
        assert not partial.exists()
        assert task.partial != partial and task.partial.is_file()
        assert network.urls == [transfer.asset_url(LATEST, asset.name, origin).toString() for origin in (source, other)]
    else:
        network.replies[0].respond(status=503)
        assert network.urls == [
            transfer.asset_url(LATEST, mirror.CHECKSUMS_NAME, origin).toString() for origin in (source, other)
        ]
        network.replies[1].respond(f'{SHA256}  {asset.name}\n'.encode())
    assert network.urls[-1] == transfer.asset_url(LATEST, asset.name, other).toString()
    network.replies[-1].respond(INSTALLER)
    assert task.result and task.result.path.read_bytes() == INSTALLER and task.result.digest == SHA256
    assert not list(tmp_path.glob('*.part'))


def test_gitee_release_downloads_its_checksum_before_the_installer(qapp, tmp_path, installed_version):
    asset = updates.release_info(release_payload(updates.GITEE_SOURCE), source=updates.GITEE_SOURCE,
                                 portable=False).installer
    task, network = start_transfer(tmp_path, asset)
    assert network.urls == [mirror.gitee_download_url(LATEST, mirror.CHECKSUMS_NAME)]
    network.replies[0].respond(status=302, location=(
        f'https://foruda.gitee.com/attach_file/12345678/{mirror.CHECKSUMS_NAME.lower()}'))
    network.replies[1].respond(f'{SHA256}  {asset.name}\n'.encode())
    assert network.urls[-1] == mirror.gitee_file_url(asset)
    network.replies[2].respond(INSTALLER)
    assert task.result and task.result.digest == SHA256 and task.result.size == len(INSTALLER)


@pytest.mark.parametrize('problem', ['not found', 'html', 'corrupt', 'untrusted redirect'])
def test_failed_sources_never_expose_an_unverified_exe(qapp, tmp_path, installed_version, problem):
    asset = updates.InstallerAsset(LATEST, mirror.INSTALLER_NAME, len(INSTALLER), SHA256)
    task, network = start_transfer(tmp_path, asset)
    network.replies[0].respond(status=403)
    assert network.urls[-1] == mirror.gitee_file_url(asset)
    if problem == 'not found':
        network.replies[1].respond(status=404)
    elif problem == 'html':
        network.replies[1].respond(b'<html>login</html>', content_type='text/html')
    elif problem == 'corrupt':
        network.replies[1].respond(b'MZ' + b'x' * (len(INSTALLER) - 2))
    else:
        network.replies[1].respond(status=302, location=f'https://lookalike.example/{asset.name}')
    assert task.done and task.result is None and 'GitHub' in task.error and 'Gitee' in task.error
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('case', ['github', 'gitee', 'wrong-digest'])
def test_pinned_ocr_zip_prefers_github_and_accepts_a_verified_mirror(qapp, tmp_path, monkeypatch, case):
    source = tmp_path / 'fixture.zip'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('manifest.json', json.dumps(dict(zip(mirror.OCR_FIELDS, mirror.OCR_COMPATIBILITY))))
    data = source.read_bytes()
    pinned = updates.InstallerAsset(LATEST, mirror.OCR_NAME, len(data), hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(transfer, 'OCR_PACKAGE', pinned)

    task, network = start_transfer(tmp_path, pinned, transfer.OcrTransfer)
    assert network.urls == [transfer.asset_url(pinned.tag, pinned.name).toString()]
    if case == 'github':
        network.replies[0].respond(data)
        assert len(network.urls) == 1
    else:
        network.replies[0].respond(status=503)
        assert network.urls[-1] == mirror.gitee_file_url(pinned)
        network.replies[1].respond(data if case == 'gitee' else bytes([data[0] ^ 1]) + data[1:])

    assert task.done
    if case != 'wrong-digest':
        assert task.result.read_bytes() == data and not task.error
    else:
        assert not task.result and task.error


@pytest.fixture
def publisher():
    spec = importlib.util.spec_from_file_location('sync_gitee', Path(__file__).parents[1] / 'packaging/sync_gitee.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('case', ['shared', 'bundled', 'incomplete', 'wrong_hash', 'draft'])
def test_publisher_uses_verified_shared_ocr_only_when_omitted(publisher, tmp_path, monkeypatch, case):
    tag = 'v1.5.4'
    shared = publisher.OCR_COMPATIBILITY_TAG
    files = {mirror.INSTALLER_NAME: b'setup', mirror.portable_name(tag): b'portable', mirror.OCR_NAME: b'ocr'}
    files[mirror.CHECKSUMS_NAME] = ''.join(
        f'{hashlib.sha256(data).hexdigest()}  {name}\n' for name, data in files.items()).encode()
    urls = []

    def metadata(url, **kwargs):
        version = url.rsplit('/', 1)[1]
        keys = [mirror.OCR_NAME] if version == shared else [mirror.INSTALLER_NAME, mirror.portable_name(tag),
                                                           mirror.CHECKSUMS_NAME]
        if version == tag and case in ('bundled', 'incomplete'):
            keys.append(mirror.OCR_NAME)
        assets = [dict(name=k, size=len(files[k]), state='uploaded',
                       digest='sha256:' + hashlib.sha256(files[k]).hexdigest()) for k in keys]
        if version == tag and case == 'incomplete':
            assets[-1]['state'] = 'new'
        if version == shared and case == 'wrong_hash':
            assets[0]['digest'] = 'sha256:' + '0' * 64
        return dict(tag_name=version, prerelease=False, draft=version == shared and case == 'draft',
                    assets=assets), None

    def fetch(url, name, limit, digest, *, size, output, **kwargs):
        urls.append(url)
        assert digest == hashlib.sha256(files[name]).hexdigest()
        output.write(files[name])
        return size, digest, b''

    monkeypatch.setattr(publisher, 'api', metadata)
    monkeypatch.setattr(publisher, 'fetch', fetch)
    monkeypatch.setattr(mirror, 'zip_ocr_compatibility', lambda path: mirror.OCR_COMPATIBILITY)
    if case in ('incomplete', 'wrong_hash', 'draft'):
        with pytest.raises(publisher.ReleaseError):
            publisher.github_originals(tag, tmp_path, '')
        return
    result = publisher.github_originals(tag, tmp_path, '')
    expected = tag if case == 'bundled' else shared
    assert result.ocr.tag == expected
    assert urls[-1].endswith(f'/download/{expected}/{mirror.OCR_NAME}')
    uploaded = []
    monkeypatch.setattr(publisher, 'upload_file', lambda _, path, token: uploaded.append(path.name))
    publisher.stage_release(result, tmp_path, dict(id=1, assets=[]), 'commit', 'test')
    assert (mirror.OCR_NAME in uploaded) == (case == 'bundled')


def test_publisher_rejects_a_wrong_ocr_attachment_on_the_current_release(publisher, monkeypatch):
    ocr = mirror.ReleaseFile(LATEST, mirror.OCR_NAME, len(INSTALLER), SHA256)
    current = dict(tag_name=LATEST, prerelease=False, assets=[
        dict(name=mirror.OCR_NAME, browser_download_url=mirror.gitee_file_url(ocr)),
    ])

    def wrong_bytes(file):
        assert file == ocr
        raise publisher.ReleaseError('wrong checksum')

    monkeypatch.setattr(publisher, 'verify_gitee_file', wrong_bytes)
    with pytest.raises(publisher.ReleaseError, match='wrong checksum'):
        publisher.existing_ocr(ocr, [current])


def test_publisher_reuses_ocr_only_from_a_release_that_will_be_kept(publisher, monkeypatch):
    from dataclasses import replace

    ocr = mirror.ReleaseFile('v1.5.4', mirror.OCR_NAME, len(INSTALLER), SHA256)
    retiring = replace(ocr, tag='v1.4.0')
    compatibility = replace(ocr, tag=publisher.OCR_COMPATIBILITY_TAG)

    def release(file):
        return dict(tag_name=file.tag, prerelease=False, assets=[
            dict(name=file.name, browser_download_url=mirror.gitee_file_url(file)),
        ])

    requests = []

    def fetch(url, *args, **kwargs):
        requests.append(url)
        return ocr.size, ocr.sha256, b''

    monkeypatch.setattr(publisher, 'fetch', fetch)
    assert publisher.existing_ocr(ocr, [release(retiring)]) == ocr
    assert requests == []
    assert publisher.existing_ocr(ocr, [release(retiring), release(compatibility)]) == compatibility
    assert requests == [mirror.gitee_file_url(compatibility)]


def test_publisher_notes_render_as_plain_update_entries(publisher):
    from types import SimpleNamespace
    from app.updateui import release_entries

    candidate = SimpleNamespace(tag='v1.5.4', notes='- 新增：优化发布流程。\n',
                                ocr=SimpleNamespace(tag=publisher.OCR_COMPATIBILITY_TAG))
    notes = publisher.gitee_release_notes(candidate)
    assert release_entries(notes) == [
        ('新增', '优化发布流程。'),
        ('说明', f'兼容的离线 OCR 包可从 Gitee 的 {publisher.OCR_COMPATIBILITY_TAG} 发行版下载。'),
    ]
    candidate.ocr.tag = candidate.tag
    assert publisher.gitee_release_notes(candidate) == candidate.notes.rstrip()


@pytest.mark.parametrize('verified', [True, False])
def test_publisher_only_prunes_after_verifying_the_new_release(publisher, monkeypatch, verified):
    latest = publisher.OCR_COMPATIBILITY_TAG
    package = mirror.ReleaseFile(latest, mirror.INSTALLER_NAME, len(INSTALLER), SHA256)
    candidate = mirror.StableRelease(latest, package, package, package, package, mirror.OCR_COMPATIBILITY)
    monkeypatch.setattr(publisher, 'github_originals', lambda *_: candidate)
    monkeypatch.setattr(publisher, 'api', lambda *_: (
        dict(full_name=mirror.GITEE_REPOSITORY, public=True), None,
    ))
    monkeypatch.setattr(publisher, 'require_matching_tag', lambda _: 'candidate-commit')
    monkeypatch.setattr(publisher, 'public_gitee_releases', lambda: [
        dict(tag_name=tag, prerelease=False) for tag in publisher.LEGACY_OCR_TAGS
    ])
    monkeypatch.setattr(publisher, 'existing_ocr', lambda *_: pytest.fail('new OCR must be published here'))
    monkeypatch.setattr(publisher, 'public_gitee_release', lambda *_, **__: None)
    calls = []
    monkeypatch.setattr(publisher, 'stage_release', lambda *_: calls.append('staged'))

    def verify(_):
        calls.append('verified')
        if not verified:
            raise publisher.ReleaseError('incomplete download')
        return 123

    def prune(tag, verified_id, token):
        assert (tag, verified_id, token) == (latest, 123, 'test-token')
        calls.append('pruned')

    monkeypatch.setattr(publisher, 'verify_staged', verify)
    monkeypatch.setattr(publisher, 'prune_old_releases', prune)
    if verified:
        publisher.sync(latest, gitee_token='test-token', prune=True)
        assert calls == ['staged', 'verified', 'pruned']
    else:
        with pytest.raises(publisher.ReleaseError, match='incomplete download'):
            publisher.sync(latest, gitee_token='test-token', prune=True)
        assert calls == ['staged', 'verified']


def test_gitee_pruning_preserves_the_verified_release_and_legacy_ocr(publisher, monkeypatch):
    tag = publisher.OCR_COMPATIBILITY_TAG
    compatibility, previous = publisher.LEGACY_OCR_TAGS
    rows = [dict(tag_name=name, id=identifier, prerelease=preview) for name, identifier, preview in (
        (compatibility, 3, False), ('v1.5.2', 4, False), (tag, 5, False), ('v1.5.5-preview', 6, True),
        (previous, 7, False),
    )]
    uploads = [dict(name=name, id=identifier) for name, identifier in (
        (mirror.OCR_NAME, 11), (mirror.INSTALLER_NAME, 12), (mirror.portable_name(compatibility), 13),
    )]
    monkeypatch.setattr(publisher, 'public_gitee_releases', lambda: rows.copy())
    deleted = []

    def api(url, *, method='GET', **kwargs):
        path = url.split('?', 1)[0]
        if method == 'GET':
            if path.endswith('/releases/7/attach_files'):
                return [dict(name=mirror.OCR_NAME, id=14)], None
            assert path.endswith('/releases/3/attach_files')
            return uploads.copy(), None
        assert method == 'DELETE'
        endpoint = path.split('/releases/', 1)[1]
        deleted.append(endpoint)
        if endpoint == '4':
            rows[:] = [row for row in rows if row['id'] != 4]
        else:
            uploads[:] = [file for file in uploads if file['id'] != int(endpoint.rsplit('/', 1)[-1])]
        return None, None

    monkeypatch.setattr(publisher, 'api', api)
    publisher.prune_old_releases(tag, 5, 'test-token')
    assert deleted == ['4', '3/attach_files/12', '3/attach_files/13']
    assert {row['tag_name'] for row in rows} == {tag, compatibility, previous, 'v1.5.5-preview'}
    assert uploads == [dict(name=mirror.OCR_NAME, id=11)]
    publisher.prune_old_releases(tag, 5, 'test-token')
    assert deleted == ['4', '3/attach_files/12', '3/attach_files/13']


def test_gitee_pruning_refuses_a_stale_target(publisher, monkeypatch):
    monkeypatch.setattr(publisher, 'public_gitee_releases', lambda: [
        dict(tag_name=publisher.OCR_COMPATIBILITY_TAG, id=3, prerelease=False),
        dict(tag_name='v1.6.2', id=4, prerelease=False),
        dict(tag_name='v1.6.3', id=5, prerelease=False),
    ])

    def forbidden(*args, **kwargs):
        pytest.fail('A stale release must not write to Gitee.')

    monkeypatch.setattr(publisher, 'api', forbidden)
    with pytest.raises(publisher.ReleaseError, match='newer Gitee'):
        publisher.prune_old_releases('v1.6.2', 4, 'test-token')


def test_future_release_preserves_all_ocr_downloads(publisher, monkeypatch):
    tags = ('v1.3.4', 'v1.6.0', 'v1.6.1', 'v1.6.2')
    rows = [dict(tag_name=tag, id=i, prerelease=False) for i, tag in enumerate(tags, 1)]
    assert publisher.protected_ocr_tags(tags[-1]) == set(tags[:-1])
    monkeypatch.setattr(publisher, 'public_gitee_releases', lambda: rows.copy())
    seen = []

    def api(url, *, method='GET', **kwargs):
        assert method == 'GET'
        seen.append(url.split('?', 1)[0].split('/releases/', 1)[1])
        return [dict(name=mirror.OCR_NAME, id=1)], None

    monkeypatch.setattr(publisher, 'api', api)
    publisher.prune_old_releases(tags[-1], 4, 'test-token')
    assert sorted(seen) == ['1/attach_files'] * 2 + ['2/attach_files'] * 2 + ['3/attach_files'] * 2
    rows.pop(0)
    with pytest.raises(publisher.ReleaseError, match='missing the protected'):
        publisher.prune_old_releases(tags[-1], 4, 'test-token')
