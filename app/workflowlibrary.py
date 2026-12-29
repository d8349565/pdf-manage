"""Local workflow templates. Job inputs, passwords and review data are never persisted."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

from PyQt6.QtCore import QLockFile, QSettings

from app.i18n import tr
from app.namingconfig import config_directory
from app.output import commit_file, output_mkstemp, stamp
from app.workflowmodules import MODULES, VERSION, split_step
from app.workflowoutput import settings, effective_steps, direct_printer
from app.storage import data_directory


_LIMIT = 2_000_000


def _regular(path, mode):
    info = path.lstat()
    return mode(info.st_mode) and not (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _folder():
    folder = data_directory() / 'workflows'
    if os.path.lexists(folder) and not _regular(folder, stat.S_ISDIR):
        raise ValueError(tr('配置文件已变化，请刷新后重试。'))
    return folder


def files():
    return sorted(p for p in _folder().glob('*.json') if _regular(p, stat.S_ISREG))


def _read(path, folder):
    path = Path(path)
    if (path.parent != folder or path.suffix.lower() != '.json' or ':' in path.name
            or not _regular(path, stat.S_ISREG)):
        raise ValueError(tr('配置文件已变化，请刷新后重试。'))
    before = stamp(path)
    with path.open('rb') as stream:
        raw = stream.read(_LIMIT + 1)
    if not before or stamp(path) != before:
        raise ValueError(tr('配置文件已变化，请刷新后重试。'))
    if len(raw) > _LIMIT:
        raise ValueError(tr('配置过大，请减少方案或字段后再保存。'))
    return raw, before


def _profiles(path):
    from app.ocr.naming import parse_profiles
    try:
        raw, _ = _read(path, config_directory())
        value = json.loads(raw.decode('utf-8-sig'))
        profiles = parse_profiles([value] if isinstance(value, dict) else value)
        return profiles, sha256(raw).hexdigest()
    except (ValueError, TypeError, RecursionError, OSError) as exc:
        raise ValueError(tr('无法读取命名规则，请选择有效的命名配置文件（JSON）。')) from exc


def bind(read_step, path):
    profiles, digest = _profiles(path)
    read_step.update(profile=Path(path).name, digest=digest)
    return profiles


def load_profiles(read_step):
    name = read_step.get('profile', '')
    if not name or Path(name).name != name or any(c in name for c in '/\\:'):
        raise ValueError(tr('无法读取命名规则，请选择有效的命名配置文件（JSON）。'))
    profiles, digest = _profiles(config_directory() / name)
    if digest != read_step.get('digest'):
        raise ValueError(tr('命名配置已变化，请重新选择并检查字段映射。'))
    return profiles


def definition(data):
    """Only copy versioned editor fields. Missing profile bindings can be repaired after load."""
    if not isinstance(data, dict) or type(data.get('version')) is not int or data['version'] not in (1, VERSION):
        raise ValueError(tr('不支持的工作流版本。'))
    seen = set()

    def require(ok):
        if not ok:
            raise ValueError

    def take(s, names, kind=str):
        values = {k: s[k] for k in names.split()}
        for value in values.values():
            require(type(value) is kind)
        if 'id' in values:
            key = values['id']
            require(key and key not in seen)
            seen.add(key)
        return values

    def rules(s):
        require(isinstance(s['rules'], list) and s['mode'] in ('all', 'any'))
        return dict(mode=s['mode'], rules=[take(r, 'key op value') for r in s['rules']])

    def sequence(items, inside=False):
        require(isinstance(items, list))
        result = []
        for s in items:
            step = {**take(s, 'id kind'), **take(s, 'on', bool)}
            kind = s['kind']
            spec = MODULES[kind]
            require((not inside or spec.in_branch)
                    and (data['version'] == VERSION or kind not in ('split', 'ocr', 'compress')))
            # V1 custom name formats omitted the optional profile flag.
            if kind == 'rename' and 'use_profile' not in s:
                s = dict(s, use_profile=False)
            step.update(spec.parse(s))
            if spec.compose:
                step.update(**take(s, 'conditional', bool), **rules(s))
            elif kind == 'read':
                require(not any(c in s['profile'] for c in '/\\:'))
                for key, mapping in s['mapping'].items():
                    require(str(key).isdigit() and isinstance(mapping, dict))
                    require(all(isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()))
            elif kind == 'dedup':
                require(isinstance(s['keys'], list) and all(isinstance(k, str) for k in s['keys']))
            elif kind == 'classify':
                require(isinstance(s['branches'], list))
                step['branches'] = [{**take(b, 'id name'), **rules(b), 'steps': sequence(b['steps'], True)}
                                    for b in s['branches']]
                other = s['other']
                step['other'] = {**take(other, 'id'), **take(other, 'review', bool),
                                 'steps': sequence(other['steps'], True)}
            result.append(step)
        return result

    try:
        source, output = data['input'], data['output']
        require(source['id'] == 'input')
        if data['version'] == 1:
            require(source['mode'] in ('file', 'count', 'page', 'range'))
            take(source, 'n', int)
            take(source, 'range')
        require(output['id'] == 'output' and output['conflict'] in ('number', 'review','skip'))
        require(type(output.get('beside', False)) is bool)
        action = output.get('action', 'save')
        require(action in ('save', 'print', 'both') and (action == 'save' or data['version'] == VERSION))
        plan = dict(version=VERSION, **take(data, 'name'),
                    input=take(source, 'id'),
                    output={**take(output, 'id conflict root'), **take(output, 'open review_all remember', bool),
                            'action': action, 'print': settings(output.get('print', {}))},
                    steps=sequence(data['steps']))
        if data['version'] == 1:
            # Upgrade in memory. Opening or listing a legacy flow never writes it back.
            split = split_step(source)
            if split:
                key = 'split-v1'
                while key in seen:
                    key += '_'
                split['id'] = key
                plan['steps'].insert(0, split)
        require(plan['name'].strip())
        # This is a destination policy, never a path derived from a previous batch.
        if output.get('beside'):
            plan['output'].update(beside=True, remember=False)
        if not plan['output']['remember'] or action == 'print':
            plan['output']['root'] = ''
        return plan
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError(tr('工作流配置无效。')) from exc


def load(path):
    raw, expected = _read(path, _folder())
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except (ValueError, RecursionError) as exc:
        raise ValueError(tr('工作流配置无效。')) from exc
    return definition(data), expected


_STEP_SEPARATOR = ' → '


@dataclass(frozen=True)
class SavedWorkflow:
    """Keep the actual selection stable across renames and multiple open windows."""
    path: Path
    name: str
    version: tuple
    summary: str = ''
    direct_printer: str = ''
    home_drop: bool = False
    printing: bool = False

    @property
    def key(self):
        return self.path.name

    @property
    def step_labels(self):
        """Presentation only. The workflow definition remains the source of execution."""
        return self.summary.split(_STEP_SEPARATOR) if self.summary else []

    def check_current(self):
        _current(_folder(), self.path, self.version)


@dataclass(frozen=True)
class BuiltinWorkflow:
    """A ready-to-run button has a stable key, never a fabricated file path."""
    key: str
    name: str
    summary: str
    featured: bool = False
    path = None

    @property
    def step_labels(self):
        return self.summary.split(_STEP_SEPARATOR)


def builtin_workflows():
    from app.workflow import ready_templates, template
    return [BuiltinWorkflow(key, name, _home_summary(template(key)), featured=index == 0)
            for index, (key, name) in enumerate(ready_templates().items())]


def _home_summary(data):
    """A display-only description from enabled steps. Never read sample PDFs or OCR configs."""
    actions = []
    oriented = False
    for step in effective_steps(data):
        if step.get('rotate') and not oriented:
            actions.append(tr('自动转正'))
            oriented = True
        if step['kind'] == 'compress' and step.get('profile_mode', 'target') == 'target' and not MODULES['compress'].check(step):
            mb = f"{step['limit_bytes'] / 1_000_000:.2f}".rstrip('0').rstrip('.')
            actions.append(tr('每份压到 {p0} MB 以下', p0=mb))
            continue
        if step['kind'] == 'folder' and not step.get('conditional') and '{' not in step['pattern']:
            actions.append(tr('保存到「{p0}」', p0=step['pattern']))
            continue
        actions.append(MODULES[step['kind']].title())
    output = data['output']
    if output.get('beside') and output['action'] != 'print':
        actions.append(tr('各自原文件夹'))
    if output.get('action', 'save') != 'save':
        if output['action'] == 'both':
            actions.append(tr('保存副本'))
        preset = output['print']
        layout = tr('跨文件连续排版') if preset['combine'] else tr('每份另起一张纸')
        if preset['layout'] == 'booklet':
            layout += ' · ' + tr('小册子（对折）')
        elif preset['nup'] in ('2', 'vertical'):
            layout += ' · ' + (tr('2 页（上下）') if preset['nup']=='vertical' else tr('2 页（左右）'))
        actions.append(layout)
        actions.append(tr('直接打印') if direct_printer(output) else tr('预览后打印'))
    return _STEP_SEPARATOR.join(actions)


def saved_workflows():
    values = []
    for path in files():
        try:
            data, version = load(path)
        except (ValueError, OSError):
            continue
        values.append(SavedWorkflow(path, data['name'], version, _home_summary(data),
                                    direct_printer=direct_printer(data['output']),
                                    printing=data['output']['action'] != 'save'))
    return sorted(values, key=lambda item: item.name.casefold())


def labels():
    return [(item.path, item.name) for item in saved_workflows()]


def on_home(prefs, path):
    # Managed filenames survive renaming. Never store source PDFs or output
    # paths in the home preferences, and keep existing workflows discoverable.
    return not prefs.value('workflow/homeHidden/' + path.name, False, type=bool)


def show_shortcut(prefs, item, *, has_saved):
    if isinstance(item, BuiltinWorkflow):
        # Existing users keep their own selection and order, including an empty selection.
        return prefs.value('workflow/homeTemplates/' + item.key, item.featured and not has_saved, type=bool)
    return on_home(prefs, item.path)


def keep_home_template(prefs, item):
    prefs.sync()
    key = 'workflow/homeTemplates/' + item.key
    if not prefs.contains(key):
        prefs.setValue(key, True)
        prefs.sync()


def set_shortcut_visible(prefs, item, shown):
    if isinstance(item, BuiltinWorkflow):
        prefs.setValue('workflow/homeTemplates/' + item.key, shown)
        prefs.sync()
        return prefs.status() == QSettings.Status.NoError
    return set_on_home(prefs, item.path, shown)


def set_on_home(prefs, path, shown):
    key = 'workflow/homeHidden/' + path.name
    if shown:
        clear_home_preference(prefs, path)
    else:
        prefs.setValue(key, True)
        prefs.sync()
    return prefs.status() == QSettings.Status.NoError


def clear_home_preference(prefs, path):
    prefs.remove('workflow/homeHidden/' + path.name)
    prefs.sync()


@contextmanager
def _locked():
    folder = _folder()
    folder.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(folder / '.workflows.lock'))
    if not lock.tryLock(0):
        raise OSError(tr('另一个窗口正在保存到此文件，请稍后重试或另存为新文件。'))
    try:
        yield folder
    finally:
        lock.unlock()


def _current(folder, path, expected):
    target = Path(path)
    if (target.parent != folder or target.suffix.lower() != '.json' or ':' in target.name
            or not expected or stamp(target) != expected or not _regular(target, stat.S_ISREG)):
        raise ValueError(tr('配置文件已变化，请刷新后重试。'))
    return target


def save(data, path=None, expected=None):
    plan = definition(data)
    raw = json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
    if len(raw) > _LIMIT:
        raise ValueError(tr('配置过大，请减少方案或字段后再保存。'))
    with _locked() as folder:
        target = _current(folder, path, expected) if path is not None else folder / (uuid4().hex + '.json')
        if any(p != target and name.strip().casefold() == plan['name'].strip().casefold() for p, name in labels()):
            raise ValueError(tr('工作流名称已存在，请换一个名称。'))
        fd, temp = output_mkstemp(folder, prefix='.workflow-')
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
            commit_file(temp, target, expected if path is not None else None)
        finally:
            Path(temp).unlink(missing_ok=True)
        return target, stamp(target)


def delete(path, expected):
    with _locked() as folder:
        _current(folder, path, expected).unlink()
