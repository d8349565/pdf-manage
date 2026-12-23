"""Keep naming rules in the installed or portable profile, separate from OCR and cache."""
import json
import os
import stat
import time
from uuid import uuid4
from pathlib import Path

from PyQt6.QtCore import QSettings

from app.i18n import tr
from app.ocr.naming import parse_profiles, read_config, safe_stem
from app.output import commit_file, output_mkstemp, stamp
from app.storage import check_directory, data_directory


def _plain_directory(folder):
    if os.path.lexists(folder):
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(tr('配置文件已变化，请刷新后重试。'))
    return folder


def config_directory():
    return _plain_directory(data_directory() / 'naming')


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


def _managed(path, expected):
    source = Path(path)
    folder = config_directory()
    if (source.parent != folder or source.suffix.lower() != '.json' or source.is_symlink()
            or not source.is_file() or expected is None or stamp(source) != expected):
        raise ValueError(tr('配置文件已变化，请刷新后重试。'))
    return source


def _move(source, target, expected, prefs, new_name):
    if os.path.lexists(target):
        raise FileExistsError(tr('该文件已存在，请选择新的文件名。'))
    if stamp(source) != expected:
        raise ValueError(tr('配置文件已变化，请刷新后重试。'))
    active = prefs.value('split/profile', '', type=str) == source.name
    commit_file(source, target, None)
    if active:
        try:
            remember_config(prefs, new_name)
        except OSError:
            commit_file(target, source, None)
            raise
    return str(target)


def _name(text):
    text = text.strip()
    if not text or text != safe_stem(text) or text in ('.', '..'):
        raise ValueError(tr('请输入有效的配置名称。'))
    return text


def rename_config(path, name, expected, prefs):
    source = _managed(path, expected)
    target = source.with_name(_name(name)+'.json')
    if source.name == target.name:
        return str(source)
    return _move(source, target, expected, prefs, target.name)


def _trash():
    return _plain_directory(config_directory()/'.deleted')


def delete_config(path, expected, prefs):
    """Remove only the managed copy. Keep a recoverable file across restarts."""
    source = _managed(path, expected)
    folder = _trash()
    folder.mkdir(exist_ok=True)
    target = folder / f'{time.time_ns()}-{uuid4().hex}-{source.name}'
    return _move(source, target, expected, prefs, '')


def deleted_configs():
    return sorted((p for p in _trash().glob('*-*-*.json') if p.is_file() and not p.is_symlink()), reverse=True)


def restore_config(path):
    source = Path(path)
    if source not in deleted_configs():
        raise ValueError(tr('配置文件已变化，请刷新后重试。'))
    name = source.name.split('-', 2)[2]
    target = config_directory()/name
    if target.name != name or os.path.lexists(target):
        raise FileExistsError(tr('该文件已存在，请选择新的文件名。'))
    commit_file(source, target, None)
    return str(target)


def combine_configs(entries, name):
    """Copy selected profiles into a new file. Leave all originals untouched."""
    entries = list(entries)
    if not entries:
        raise ValueError(tr('请选择配置。'))
    profiles, names, ids = [], set(), set()
    for path, expected in entries:
        source = _managed(path, expected)
        items, single, _ = read_config(source)
        _managed(source, expected)
        for item in items:
            if len(profiles) >= 64:
                raise ValueError(tr('最多 64 套方案。'))
            base = item['name']
            i = 1
            while item['name'].casefold() in names:
                i += 1
                item['name'] = f'{base} ({i})'
            names.add(item['name'].casefold())
            if 'id' in item:
                if str(item['id']) in ids:
                    item['id'] = str(uuid4())
                ids.add(str(item['id']))
            profiles.append(item)
    return create_config(_name(name), profiles, len(entries) == 1 and single)
