"""Verify editor resource selection without launching the application or the installer."""
from hashlib import sha256
import importlib
from pathlib import Path

import pytest


@pytest.fixture
def builder(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'packaging'))
    return importlib.import_module('build_workflow')


def test_editor_assets_must_match_and_no_stale_files_are_shipped(builder, tmp_path, monkeypatch):
    target = tmp_path / builder.WEB_DIR
    target.mkdir(parents=True)
    for name in builder.ASSETS:
        (target / name).write_bytes((builder.ROOT / builder.WEB_DIR / name).read_bytes())
    monkeypatch.setattr(builder, '_inspect', lambda _: set())
    templates = Path('app/workflow_templates')
    (tmp_path / templates).mkdir(parents=True)
    for recipe in (builder.ROOT / templates).glob('*.workflow.json'):
        (tmp_path / templates / recipe.name).write_bytes(recipe.read_bytes())
    with pytest.raises(FileNotFoundError):
        builder.verify_workflow(tmp_path)
    (target / builder.BRIDGE).touch()
    builder.verify_workflow(tmp_path)
    original = next((builder.ROOT / templates).glob('*.workflow.json'))
    packaged = tmp_path / templates / original.name
    packaged.unlink()
    with pytest.raises(FileNotFoundError):
        builder.verify_workflow(tmp_path)
    packaged.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='Workflow template differs'):
        builder.verify_workflow(tmp_path)
    packaged.write_bytes(original.read_bytes())
    (target / builder.LOADER).touch()
    with pytest.raises(ValueError, match='Unexpected workflow resources'):
        builder.verify_workflow(tmp_path)
    (target / 'editor.js').write_text('stale')
    with pytest.raises(ValueError, match='differs from source'):
        builder.verify_workflow(tmp_path)


def test_gnu_loader_is_required_only_when_imported_and_verified(builder, tmp_path, monkeypatch):
    bridge = tmp_path / builder.BRIDGE
    bridge.touch()
    source = tmp_path / 'sdk'
    source.write_bytes(b'pinned')
    loader = tmp_path / builder.LOADER
    monkeypatch.setattr(builder, '_loader', lambda *args: source)
    monkeypatch.setattr(builder, 'LOADER_SHA256', sha256(source.read_bytes()).hexdigest())
    monkeypatch.setattr(builder, '_inspect', lambda p: {builder.LOADER.lower()} if p == bridge else set())
    with pytest.raises(FileNotFoundError):
        builder._runtime(tmp_path)
    assert builder._runtime(tmp_path, cargo=['cargo']) == [bridge, loader]
    loader.write_bytes(b'wrong')
    with pytest.raises(ValueError, match='Unexpected loader'):
        builder._runtime(tmp_path)
    monkeypatch.setattr(builder, '_inspect', lambda p: {'unbundled.dll'})
    with pytest.raises(ValueError, match='Unexpected workflow DLL dependency'):
        builder._runtime(tmp_path)
