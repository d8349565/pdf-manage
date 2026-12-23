"""Keep naming rules in the installed or portable profile, separate from OCR and cache."""
import json
import os
from pathlib import Path

from PyQt6.QtCore import QSettings

from app.i18n import tr
from app.ocr.naming import parse_profiles, read_config, safe_stem
from app.output import commit_file, output_mkstemp
from app.storage import check_directory, data_directory


def config_directory():
    return data_directory() / 'naming'


def saved_configs():
    folder = config_directory()
    return sorted((p for p in folder.glob('*.json') if not p.is_symlink() and p.is_file()),
                  key=lambda p: p.name.casefold())


def _write(target, raw, expected=None):
    if expected is None and os.path.lexists(target):
        raise FileExistsError(tr('该文件已存在，请选择新的文件名。'))
    fd, temp = output_mkstemp(target.parent, prefix='.naming-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
        commit_file(temp, target, expected)
    finally:
        Path(temp).unlink(missing_ok=True)


def _encode(data, single):
    parse_profiles(data)
    value = data[0] if single and len(data) == 1 else data
    raw = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode('utf8')
    if len(raw) > 2_000_000:
        raw = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf8')
    if len(raw) > 2_000_000:
        raise ValueError(tr('配置过大，请减少方案或字段后再保存。'))
    return raw


def save_copy(target, data, single):
    """Exports are always new files and never change the active configuration."""
    target = Path(target)
    check_directory('output', target.parent)
    _write(target, _encode(data, single))


def update_config(path, data, single, expected):
    target = Path(path)
    if target.parent != config_directory() or target.is_symlink() or expected is None:
        raise ValueError(tr('配置文件已变化，请另存配置。'))
    _write(target, _encode(data, single), expected)


def create_config(name, data, single, *, reuse=False):
    folder = config_directory()
    stem = safe_stem(name) or tr('命名配置')
    raw = _encode(data, single)
    number = 1
    while True:
        target = folder / (stem + (f' ({number})' if number > 1 else '') + '.json')
        try:
            _write(target, raw)
            return str(target)
        except FileExistsError:
            if not os.path.lexists(target):
                raise  # A parent directory could not be created.
            if reuse and not target.is_symlink() and target.is_file():
                with target.open('rb') as stream:
                    if stream.read(len(raw) + 1) == raw:
                        return str(target)
            number += 1


def import_config(path):
    source = Path(path)
    if source.parent == config_directory() and source.suffix.lower() == '.json' and not source.is_symlink():
        return str(source)
    data, single, _ = read_config(source)
    return create_config(source.stem, data, single, reuse=True)


def remember_config(prefs, path):
    # A filename survives moving a portable installation to another drive.
    name = Path(path).name
    previous = prefs.value('split/profile', '', type=str)
    if previous == name:
        return
    prefs.setValue('split/profile', name)
    prefs.sync()
    if prefs.status() != QSettings.Status.NoError:
        prefs.setValue('split/profile', previous)
        raise OSError(tr('无法同步设置，请稍后重试。'))


def current_config(prefs):
    name = prefs.value('split/profile', '', type=str)
    if not name:
        return ''
    if Path(name).is_absolute():
        # Older versions kept only the external path. Migrate before forgetting it.
        try:
            path = import_config(name)
        except FileNotFoundError:
            prefs.remove('split/profile')
            raise
        remember_config(prefs, path)
        return path
    path = config_directory() / name
    if path.name != name or path.suffix.lower() != '.json' or path.is_symlink():
        raise FileNotFoundError(path)
    return str(path)
