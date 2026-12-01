"""Windows updater and Gitee publication tests with no live writes or installer execution."""
import base64
from dataclasses import asdict, replace
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import zipfile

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


@pytest.fixture(scope='module')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def fake_signature(monkeypatch):
    monkeypatch.setattr(mirror, 'GITEE_SIGNING_MODULUS', 'a' * 768)
    monkeypatch.setattr(mirror, 'verify_signature', lambda _payload, signature: signature == b'valid fixture')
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


def stable(tag=LATEST):
    def file(name):
        return mirror.ReleaseFile(tag, name, len(INSTALLER), SHA256)
    return mirror.StableRelease(tag, file(mirror.INSTALLER_NAME), file(mirror.portable_name(tag)),
                                file(mirror.OCR_NAME), file(mirror.CHECKSUMS_NAME),
                                mirror.OCR_COMPATIBILITY, '发行说明')


def gitee_response(*rows, signature=b'valid fixture'):
    content = mirror.json_bytes({'schema': 1, 'project': mirror.GITEE_REPOSITORY, 'github': updates.APP_PROJECT_URL,
                                 'platform': mirror.PLATFORM,
                                 'releases': [asdict(row) if isinstance(row, mirror.StableRelease) else row for row in rows]})
    return mirror.json_bytes({'type': 'file', 'encoding': 'base64',
                              'content': base64.b64encode(mirror.signed_index(content, signature)).decode()})


def github_response(tag):
    return json.dumps(dict(tag_name=tag, draft=False, prerelease=False, assets=[
        dict(name=mirror.INSTALLER_NAME, state='uploaded', size=len(INSTALLER), digest='sha256:' + SHA256),
    ])).encode()


@pytest.fixture
def checker(tmp_path, qapp, monkeypatch, fake_signature):
    settings = QSettings(str(tmp_path / 'updates.ini'), QSettings.Format.IniFormat)
    instance = updates.UpdateChecker(settings)
    instance._manager = Network()
    instance.check()
    yield instance, instance._manager
    instance.stop()


@pytest.mark.parametrize('tag, newer', [(LATEST, True), (OLDER, False)])
def test_valid_github_result_never_requests_gitee(checker, tag, newer):
    instance, network = checker
    network.replies[0].respond(github_response(tag))
    assert network.urls == [updates.LATEST_RELEASE_API]
    assert instance.last_check_succeeded and instance.update_available == newer
    assert instance.release_source == 'GitHub'
    if not newer:
        assert '已是最新版本' in instance.message


@pytest.mark.parametrize('failure', ['timeout', 'limit', 'html'])
def test_github_version_failure_checks_signed_stable_catalog(checker, failure):
    instance, network = checker
    if failure == 'timeout':
        instance._timeout()
    elif failure == 'limit':
        network.replies[0].respond(status=429)
    else:
        network.replies[0].respond(b'<html>Verification page</html>')
    preview = dict(asdict(stable('v2.0.0')), prerelease=True)
    incomplete = asdict(stable('v1.9.0'))
    incomplete.pop('portable')
    network.replies[1].respond(gitee_response(preview, incomplete, stable()))
    assert network.urls == [updates.LATEST_RELEASE_API, mirror.index_url()]
    assert instance.last_check_succeeded and instance.latest_tag == LATEST
    assert instance.installer.from_mirror and instance.installer.sha256 == SHA256


@pytest.mark.parametrize('mirror_result', ['older', 'missing', 'html', 'unsigned', 'unreachable'])
def test_failed_check_does_not_claim_latest(checker, mirror_result):
    instance, network = checker
    network.replies[0].respond(status=503)
    if mirror_result == 'unreachable':
        network.replies[1].respond(status=404)
    elif mirror_result == 'html':
        network.replies[1].respond(b'<html>Login required</html>')
    elif mirror_result == 'unsigned':
        network.replies[1].respond(gitee_response(stable(), signature=b'forged'))
    elif mirror_result == 'missing':
        missing = asdict(stable())
        missing.pop('installer')
        network.replies[1].respond(gitee_response(missing))
    else:
        network.replies[1].respond(gitee_response(stable(OLDER)))
    assert not instance.last_check_succeeded and not instance.busy and instance.installer is None
    assert 'GitHub' in instance.error and 'Gitee' in instance.error and '重试' in instance.error
    assert '已是最新版本' not in instance.message


def start_transfer(tmp_path, asset, kind=transfer.InstallerTransfer):
    task = kind(asset, tmp_path)
    network = task.manager = Network()
    task.start()
    return task, network


@pytest.mark.parametrize('fallback_case', ['partial', 'html', 'checksum-file-unreachable'])
def test_download_restarts_with_the_exact_github_version_and_digest(qapp, tmp_path, fake_signature, fallback_case):
    asset = updates.InstallerAsset(LATEST, mirror.INSTALLER_NAME, len(INSTALLER),
                                   '' if fallback_case == 'checksum-file-unreachable' else SHA256)
    task, network = start_transfer(tmp_path, asset)
    if fallback_case == 'partial':
        network.replies[0].feed(INSTALLER[:4])
        old_partial = task.partial
        assert old_partial.is_file()
        network.replies[0].abort()
        assert not old_partial.exists()
    elif fallback_case == 'html':
        network.replies[0].respond(b'<html>verification</html>', content_type='text/html; charset=utf-8')
    else:
        network.replies[0].respond(status=503)
    assert network.urls[-1] == mirror.index_url()
    network.replies[1].respond(gitee_response(stable()))
    network.replies[2].respond(status=302, location=(
        f'https://gitee.com/{mirror.GITEE_REPOSITORY}/attach_files/42/download/{asset.name}'))
    network.replies[3].respond(status=302, location=(
        f'https://foruda.gitee.com/attach_file/12345678/{asset.name.lower()}?fixture=1'))
    network.replies[4].respond(INSTALLER)
    assert task.result and task.result.path.read_bytes() == INSTALLER and task.result.digest == SHA256
    assert not list(tmp_path.glob('*.part'))


@pytest.mark.parametrize('problem', ['older', 'wrong-digest', 'missing', 'html', 'corrupt', 'untrusted-redirect'])
def test_download_fails_closed_without_leaving_an_executable(qapp, tmp_path, fake_signature, problem):
    asset = updates.InstallerAsset(LATEST, mirror.INSTALLER_NAME, len(INSTALLER), SHA256)
    task, network = start_transfer(tmp_path, asset)
    network.replies[0].respond(status=403)
    latest = stable()
    if problem == 'older':
        network.replies[1].respond(gitee_response(stable(OLDER)))
    elif problem == 'wrong-digest':
        network.replies[1].respond(gitee_response(replace(latest, installer=replace(latest.installer, sha256='f' * 64))))
    else:
        network.replies[1].respond(gitee_response(latest))
        if problem == 'missing':
            network.replies[2].respond(status=404)
        elif problem == 'html':
            network.replies[2].respond(b'<html>login</html>', content_type='text/html')
        elif problem == 'corrupt':
            network.replies[2].respond(b'MZ' + b'x' * (len(INSTALLER) - 2))
        else:
            network.replies[2].respond(status=302, location=f'https://lookalike.example/{asset.name}')
    assert task.done and task.result is None and 'GitHub' in task.error and 'Gitee' in task.error
    assert not list(tmp_path.iterdir())


def test_gitee_discovery_can_start_directly_without_contacting_github(qapp, tmp_path, fake_signature):
    asset = updates.InstallerAsset(LATEST, mirror.INSTALLER_NAME, len(INSTALLER), SHA256, from_mirror=True)
    task, network = start_transfer(tmp_path, asset)
    assert network.urls == [mirror.gitee_file_url(asset)]
    network.replies[0].respond(INSTALLER)
    assert task.result and task.result.asset == asset


def test_ocr_fallback_can_reuse_older_compatible_release_attachment(qapp, tmp_path, fake_signature, monkeypatch):
    source = tmp_path / 'fixture.zip'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('manifest.json', json.dumps(dict(zip(mirror.OCR_FIELDS, mirror.OCR_COMPATIBILITY))))
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    expected = updates.InstallerAsset(LATEST, mirror.OCR_NAME, len(data), digest)
    monkeypatch.setattr(transfer, 'OCR_PACKAGE', expected)
    ocr = mirror.ReleaseFile(OLDER, mirror.OCR_NAME, len(data), digest)
    task, network = start_transfer(tmp_path, expected, transfer.OcrTransfer)
    network.replies[0].respond(status=504)
    incompatible = replace(stable('v1.3.2'), ocr=ocr, ocr_compatibility=(2, *mirror.OCR_COMPATIBILITY[1:]))
    network.replies[1].respond(gitee_response(incompatible, replace(stable(), ocr=ocr)))
    assert network.urls[-1] == mirror.gitee_file_url(ocr)
    network.replies[2].respond(data)
    assert task.result, task.error
    assert task.result.read_bytes() == data


@pytest.mark.parametrize('case', ['github', 'gitee', 'wrong-digest'])
def test_pinned_ocr_zip_prefers_github_and_accepts_a_verified_mirror(qapp, tmp_path, monkeypatch, case):
    source = tmp_path / 'fixture.zip'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('manifest.json', json.dumps(dict(zip(mirror.OCR_FIELDS, mirror.OCR_COMPATIBILITY))))
    data = source.read_bytes()
    pinned = updates.InstallerAsset(LATEST, mirror.OCR_NAME, len(data), hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(transfer, 'OCR_PACKAGE', pinned)
    monkeypatch.setattr(mirror, 'GITEE_SIGNING_MODULUS', '')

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
        assert task.result is None and 'Gitee' in task.error and '校验失败' in task.error
    assert not list(tmp_path.glob('*.part'))


@pytest.mark.skipif(os.name != 'nt', reason='Windows BCrypt signature verification')
def test_real_signing_and_native_verification_reject_tampering(monkeypatch):
    # Public test vector generated by .NET RSA.SignData. Its private key was discarded.
    modulus = (
        'BB5D95123DDDE4BF413ACBCDC6515DC032FE9C36E31687006CB9C1904C19EDFFC0A1B600D8716403AD2342738B672AE3'
        'C447020D2281B4E94D7AC39ED746DFEE6516134331ADC7C67F1E0EC1F2C710D88344858BCFFC364D65B8139641AB3CE4'
        '5366F0983F64F4235DEA673CB2FFD6C9D1B23508098303D318C89DD2ACEC7CA04B9F392FE0CA6F69D1260A51DDA52540'
        '7691100CC078FFC82245C552CD5AD9AD7B150D18156EF9F6D9D7C300CE7AB1AC36F02F2269889C21820E39D568DF99B3'
        '4BCE2AE747D41036BAF7FA2F24CD71BB070B67FCA33BE8878B76FF7F615F247EB26FCF7886C284F83ADF51CC745E1FFD'
        '9719E1D7B09132503CD9BA0BCB0BD90F45417E21F95F66931C78055896C6FE1642B7FE10DAFC0EF53DB0E8C4C4967207'
        'B18A9987A38031C81164D6D1AE55A60310A8B2C64DC3F121FD4F98192AEFA2035FFC88D587A925E0C09C5BB9814C6D2C'
        'FAB386ECAEDACE8E0A57784FA7C73F1DE49A9031DDBDE598A37B26D9C438EE7A2D129D5260160F6AB589126EBAEC9541'
    )
    signature = bytes.fromhex(
        '99BFAB6C1685D12429038580C3CE708409AFDDB55406F82F25AC9216C1B7216B0203731E487F8A45DC2FF9A80BC7C875'
        'E0629BFFD2810E013664C6FD25D52E2EA55FB633022C7D391B8814825D8A53AAA4B892213FF765F1DF4A93F72D6AE99D'
        'D78D4914322B194F00D6D2CDDACD3F5117B18A245B90F85828F5A4821D2DEC567B52AB4BC452F394DFE033FF940E4CE3'
        'A367AFFBA823A71350B02A5A9890024B6937D1D97F5FA549A498FE13C4617A980B226CEAAD619B30FB4B437E1F8B9AE0'
        '60AB1C03512B0F8BC7F3FE380485F6D703DD9C28B4679220784E23BE74A72BBFF82BF4769963C12E3D8FCE4A58926CE2'
        '31EA9ECF73B234B165C0CAAFB5FBE76D5744478C3229B81AF2B1592D50D3CE8AFD6B9717003F6CCDE19EF1C7C4DF8BDC'
        '7925DBF5A07B71C6EECA726CE173AF71CB3F4398194E0B94F0FFAA3881979B70DBF26453680D674D98E4CD9DFB7F0169'
        'B3DA590E0ED07F7EBB0E32656B014C50536F5F5C3DDC9A021725924B066BFF20017202A6E6AB2E0622AD2BBB783E4B43'
    )
    monkeypatch.setattr(mirror, 'GITEE_SIGNING_MODULUS', modulus)
    payload = b'ZhiXuPDF release signature test vector'
    assert mirror.verify_signature(payload, signature)
    assert not mirror.verify_signature(payload + b' ', signature)
    with pytest.raises(ValueError, match='signature'):
        mirror.read_index(mirror.signed_index(payload + b' ', signature))


@pytest.fixture
def publisher():
    spec = importlib.util.spec_from_file_location('sync_gitee', Path(__file__).parents[1] / 'packaging/sync_gitee.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_publication_keeps_old_catalog_on_failed_verification(publisher, monkeypatch, fake_signature):
    events = []
    older = stable(OLDER)
    monkeypatch.setattr(publisher, 'api', lambda *_args: ({'public': True, 'full_name': mirror.GITEE_REPOSITORY}, b''))
    monkeypatch.setattr(publisher, 'github_originals', lambda *_: stable())
    monkeypatch.setattr(publisher, 'require_matching_tag', lambda *_: 'commit-fixture')
    monkeypatch.setattr(publisher, 'previous_index', lambda: ([older], 'old-blob'))
    monkeypatch.setattr(publisher, 'public_gitee_releases', lambda: [])
    monkeypatch.setattr(publisher, 'existing_ocr', lambda file, *_: older.ocr)
    monkeypatch.setattr(publisher, 'promote', lambda *args: events.append(args))

    def download_failure(candidate):
        assert candidate.ocr == older.ocr
        raise publisher.ReleaseError('Incomplete download')
    monkeypatch.setattr(publisher, 'verify_staged', download_failure)
    with pytest.raises(publisher.ReleaseError, match='Incomplete download'):
        publisher.sync(LATEST, 'publish')
    assert not events

    monkeypatch.setattr(publisher, 'verify_staged', lambda candidate: events.append(candidate))
    publisher.sync(LATEST, 'publish')
    candidate, promotion = events
    assert promotion[:4] == (LATEST, [candidate, older], [older], 'old-blob')


@pytest.mark.parametrize('missing', [None, []])
def test_publisher_handles_gitee_missing_catalog_responses(publisher, monkeypatch, missing):
    monkeypatch.setattr(publisher, 'api', lambda *args, **kwargs: (missing, b'[]'))
    assert publisher.previous_index() == ([], '')


def test_retention_report_leaves_staged_versions_and_referenced_ocr_out_of_cleanup(publisher, capsys):
    older = stable('v1.2.9')
    retained = [replace(stable(tag), ocr=older.ocr) for tag in ('v1.3.3', 'v1.3.2', LATEST)]
    rows = [dict(tag_name=tag, prerelease=False, assets=[
        {'name': mirror.INSTALLER_NAME}, {'name': mirror.OCR_NAME},
    ]) for tag in (older.tag, LATEST, 'v1.3.4')]
    publisher.retention_report(rows, retained)
    output = capsys.readouterr().out
    assert 'OCR locations still referenced: v1.2.9' in output
    assert 'Candidate for manual cleanup: v1.2.9/ZhiXuPDF-Setup.exe' in output
    assert 'Candidate for manual cleanup: v1.3.4/' not in output
    assert 'candidate for manual cleanup: v1.2.9/zhixupdf-ocr' not in output.lower()


def test_publisher_rejects_a_wrong_ocr_attachment_on_the_release_it_is_promoting(publisher, monkeypatch):
    candidate = stable()
    older = stable(OLDER)
    current = dict(tag_name=LATEST, prerelease=False, assets=[
        dict(name=mirror.OCR_NAME, browser_download_url=mirror.gitee_file_url(candidate.ocr)),
    ])

    def wrong_bytes(file):
        assert file == candidate.ocr
        raise publisher.ReleaseError('wrong checksum')
    monkeypatch.setattr(publisher, 'verify_gitee_file', wrong_bytes)
    with pytest.raises(publisher.ReleaseError, match='wrong checksum'):
        publisher.existing_ocr(candidate.ocr, [current], [older])
