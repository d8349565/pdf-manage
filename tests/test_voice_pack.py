"""Voice-package validation uses only locally generated, non-executable fixtures."""
import hashlib
import zipfile

import pytest

from app import voicepack
from app.naturalvoice import spoken_text
from app.output import OperationCancelled


def test_normalize_only_spoken_copy():
    assert spoken_text('价格为￥12,580.50，增长35.6%。') == '价格为12580元5角，增长百分之35.6。'
    assert spoken_text('线路220kV，全长1.5km。') == '线路220千伏，全长1.5公里。'
    assert 'P D F' in spoken_text('这份PDF共有三页。')


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    sample = {'model.onnx': b'model', 'runtime.dll': b'fixture'}
    monkeypatch.setattr(voicepack, 'FILES', {k:hashlib.sha256(v).hexdigest() for k,v in sample.items()})
    return sample, tmp_path / 'voice.zip', tmp_path / '中文语音'


def write_pack(path, files):
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in files.items():
            archive.writestr(name, data)


def test_verified_import_and_failed_repair_preserves_working_installation(bundle):
    files, archive, target = bundle
    write_pack(archive, files)
    voicepack.install(archive, target=target)
    assert (target / 'model.onnx').read_bytes() == b'model'
    write_pack(archive, dict(files, **{'runtime.dll':b'changed'}))
    with pytest.raises(ValueError):
        voicepack.install(archive, target=target)
    assert (target / 'runtime.dll').read_bytes() == b'fixture'


@pytest.mark.parametrize('extra', ['../escape', '/absolute', 'runtime.DLL', 'unlisted', 'manifest.json'])
def test_extra_member_not_installed(bundle, extra):
    files, archive, target = bundle
    write_pack(archive, {**files, extra:b'changed'})
    with pytest.raises(ValueError):
        voicepack.install(archive, target=target)
    assert not target.exists()


def test_cancel_does_not_publish(bundle):
    files, archive, target = bundle
    write_pack(archive, files)
    with pytest.raises(OperationCancelled):
        voicepack.install(archive, target=target, cancel=lambda: True)
    assert not target.exists()


def test_official_component_download_cannot_be_retargeted():
    from dataclasses import replace
    from app.voicepackui import VoiceTransfer

    assert all(p.url.startswith('https://') and len(p.sha256) == 64 for p in voicepack.PARTS)
    from types import SimpleNamespace
    fixture = SimpleNamespace(asset=voicepack.PARTS[0])
    assert VoiceTransfer.valid_asset(fixture)
    fixture.asset = replace(fixture.asset, url='https://example.org/voice')
    assert not VoiceTransfer.valid_asset(fixture)


def test_worker_failure_uses_exit_status_instead_of_gui_traceback(monkeypatch):
    import sys
    from app import __main__, speechworker

    def unavailable(directory):
        raise ValueError('incomplete voice')

    monkeypatch.setattr(sys, 'argv', ['reader', '--speech-worker', 'voice'])
    monkeypatch.setattr(speechworker, 'worker', unavailable)
    with pytest.raises(SystemExit) as exc:
        __main__.main()
    assert exc.value.code == 1
