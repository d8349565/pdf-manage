"""Portable workflow recipes. Only module parameters cross the file boundary."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

from app import workflow, workflowlibrary as library
from app.i18n import tr
from app.namingconfig import config_directory, create_config
from app.ocr.naming import parse_profiles
from app.output import commit_file, output_mkstemp, stamp
from app.storage import check_directory
from app.workflowmodules import MODULES, new_step

FORMAT = 'zhixu.workflow'
VERSION = 1
SUFFIX = '.workflow.json'
_DIRECTORY = Path(__file__).with_name('workflow_templates')
_LIMIT = 4_000_000
_PROFILE = frozenset('name filenamePattern keywords pages dpi threshold extraHeaders noiseMarkers extraTitles'.split())
_FIELD = frozenset('key kind anchors stripPrefixes pattern format maxItems extractionMode fieldRole required '
                   'multiple separator fallback joinWrapped continueTable isolateRegion startMarkers endMarkers '
                   'excludeMarkers columnHeaders'.split())
_REGION = frozenset('page fieldKey x y width height'.split())


def _invalid():
    raise ValueError(tr('无法读取工作流模板。请选择纸序导出的工作流 JSON 文件。'))


def _only(value, keys):
    if not isinstance(value, dict) or value.keys() - keys:
        _invalid()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        _invalid()
    return obj


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode('utf-8')


def _read(path):
    path = Path(path)
    if (path.suffix.lower() != '.json' or ':' in path.name or not library._regular(path, stat.S_ISREG)):
        _invalid()
    before = stamp(path)
    with path.open('rb') as source:
        raw = source.read(_LIMIT + 1)
    if len(raw) > _LIMIT or not before or stamp(path) != before:
        _invalid()
    return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique)


def _rulesets(raw):
    """Copy only inputs used by the OCR parser. Never forward arbitrary config metadata."""
    def select(item, keys):
        result = {}
        for key, value in item.items():
            if key not in keys:
                continue
            if isinstance(value, dict) or (isinstance(value, list) and not all(isinstance(s, str) for s in value)):
                _invalid()
            result[key] = value
        return result

    if isinstance(raw, dict):
        raw = [raw]
    parse_profiles(raw)
    result = []
    for profile in raw:
        item = select(profile, _PROFILE)
        item['fields'] = [select(field, _FIELD) for field in profile['fields']]
        if 'regions' in profile:
            item['regions'] = [select(area, _REGION) for area in profile['regions']]
        result.append(item)
    if len(_encoded(result)) > 2_000_000:
        _invalid()
    return result


def _portable_steps(steps):
    result = []
    for step in steps:
        item = {k: v for k, v in step.items() if k not in ('id', 'profile', 'digest')}
        # Keep the original on-disk vocabulary for recipes which have not
        # opted into any new parameters. New behavior must always be explicit.
        for key, param in MODULES[step['kind']].parameters.items():
            if param.optional and item.get(key) == param.default:
                item.pop(key, None)
        if step['kind'] == 'classify':
            def route(branch):
                return {**{k: v for k, v in branch.items() if k != 'id'},
                        'steps': _portable_steps(branch['steps'])}
            item['branches'] = [route(b) for b in step['branches']]
            item['other'] = route(step['other'])
        result.append(item)
    return result


def _steps(steps, *, inside=False):
    if not isinstance(steps, list):
        _invalid()
    result = []
    for item in steps:
        kind = item['kind']
        if kind not in MODULES:
            raise ValueError(tr('当前版本不支持模板中的某个步骤，请检查软件版本。'))
        if inside and not MODULES[kind].in_branch:
            _invalid()
        step = new_step(kind)
        _only(item, step.keys() - {'id', 'profile', 'digest'})
        step.update(item)
        if kind == 'classify':
            if not isinstance(item['branches'], list) or not item['branches']:
                _invalid()
            branches = []
            for branch in item['branches']:
                _only(branch, {'name', 'mode', 'rules', 'steps'})
                branches.append(dict(branch, id=uuid4().hex, steps=_steps(branch['steps'], inside=True)))
            other = item['other']
            _only(other, {'review', 'steps'})
            step.update(branches=branches, other=dict(other, id=uuid4().hex,
                                                       steps=_steps(other['steps'], inside=True)))
        result.append(step)
    return result


@dataclass
class Template:
    data: dict
    rules: list | None = None

    @property
    def reader(self):
        return next((s for s in self.data['steps'] if s['kind'] == 'read'), None)

    @property
    def summary(self):
        return library._home_summary(self.data)

    def check(self, profiles=()):
        if self.rules:
            profiles = parse_profiles(self.rules)
        # A shared recipe may deliberately omit its private OCR dependency.
        errors = workflow.validate(self.data, profiles, allow_unbound=True)
        if errors:
            raise ValueError(next(iter(errors.values())))


def _decode(value):
    if not isinstance(value, dict) or value.get('format') != FORMAT:
        _invalid()
    if type(value.get('version')) is not int or value['version'] != VERSION:
        raise ValueError(tr('不支持的工作流版本。'))
    _only(value, {'format', 'version', 'name', 'steps', 'output', 'ocr'})
    output = value.get('output', {})
    _only(output, {'open', 'conflict', 'review_all', 'action', 'print', 'beside'})
    if 'print' in output and (not isinstance(output['print'], dict) or 'printer' in output['print']):
        _invalid()
    if 'print' in output:
        # Sending without a preview requires an explicit local choice.
        output = dict(output, print={**output['print'], 'delivery': 'preview'})
    data = workflow.template()
    data['name'] = value['name'].strip()
    if any(ord(c) < 32 for c in data['name']):
        _invalid()
    data['steps'] = _steps(value['steps'])
    data['output'].update(output)
    plan = library.definition(data)
    readers = [s for s in plan['steps'] if s['kind'] == 'read']
    if len(readers) > 1 or ('ocr' in value and not readers):
        _invalid()
    if len(_encoded(plan)) > 2_000_000:
        _invalid()
    result = Template(plan, _rulesets(value['ocr']) if 'ocr' in value else None)
    result.check()
    return result


def read(path):
    """Validate before asking for confirmation. No writes or lookups by imported names."""
    try:
        return _decode(_read(path))
    except (UnicodeError, json.JSONDecodeError, TypeError, KeyError, AttributeError, RecursionError,
            OverflowError, IndexError):
        _invalid()


def export(data, path, *, include_ocr=False):
    plan = library.definition(data)
    value = dict(format=FORMAT, version=VERSION, name=plan['name'], steps=_portable_steps(plan['steps']),
                 output={k: plan['output'][k] for k in ('open', 'conflict', 'review_all')})
    if plan['output'].get('beside') and plan['output']['action'] != 'print':
        value['output']['beside'] = True
    if plan['output']['action'] != 'save':
        value['output'].update(action=plan['output']['action'],
                               print={k: v for k, v in plan['output']['print'].items()
                                      if k not in ('printer', 'delivery')})
    if include_ocr:
        reader = next((s for s in plan['steps'] if s['kind'] == 'read'), None)
        if not reader or not reader['profile']:
            _invalid()
        library.load_profiles(reader)
        raw, _ = library._read(config_directory() / reader['profile'], config_directory())
        if sha256(raw).hexdigest() != reader['digest']:
            raise ValueError(tr('配置文件已变化，请刷新后重试。'))
        value['ocr'] = _rulesets(json.loads(raw.decode('utf-8-sig')))
    _decode(value)
    raw = _encoded(value)
    if len(raw) > _LIMIT:
        raise ValueError(tr('配置过大，请减少方案或字段后再保存。'))
    path = Path(path)
    if path.suffix.lower() != '.json' or ':' in path.name:
        _invalid()
    check_directory('output', path.parent)
    if os.path.lexists(path):
        raise FileExistsError(tr('该文件已存在，请选择新的文件名。'))
    fd, temp = output_mkstemp(path.parent, prefix='.workflow-')
    try:
        with os.fdopen(fd, 'wb') as target:
            target.write(raw)
        commit_file(temp, path, None)
    finally:
        Path(temp).unlink(missing_ok=True)


def available_name(name):
    used = {title.strip().casefold() for _, title in library.labels()}
    used.update(title.casefold() for title in workflow.ready_templates().values())
    candidate = name
    i = 2
    while candidate.casefold() in used:
        candidate = f'{name} ({i})'
        i += 1
    return candidate


def install(template, name, *, local_profile=None):
    """Create a new local flow only after confirmation. Never overwrite another user's rules."""
    plan = deepcopy(template)
    plan.data['name'] = name.strip()
    if not plan.data['name'] or any(ord(c) < 32 for c in plan.data['name']):
        _invalid()
    if any(title.strip().casefold() == plan.data['name'].casefold() for _, title in library.labels()):
        raise ValueError(tr('工作流名称已存在，请换一个名称。'))
    if local_profile and plan.reader and not plan.rules:
        profiles = library.bind(plan.reader, local_profile)
        workflow.map_profile_fields(plan.reader, profiles)
        plan.check(profiles)
    else:
        plan.check()
    created = version = None
    try:
        if plan.rules:
            created = Path(create_config(plan.data['name'], plan.rules, False))
            version = stamp(created)
            library.bind(plan.reader, created)
        return library.save(plan.data)
    except Exception:
        if created and version and stamp(created) == version:
            created.unlink(missing_ok=True)
        raise


@lru_cache(maxsize=1)
def _builtins():
    # Only bundled resources contribute to automatic discovery. Externally
    # shared files enter via read() and explicit user confirmation.
    items = {}
    for path in sorted(_DIRECTORY.glob('*' + SUFFIX)):
        key = path.name[:-len(SUFFIX)]
        if (not key.isascii() or not key.replace('-', '').isalnum()
                or key in {'empty', 'file', 'page', 'range', 'count', 'profile-draft'}):
            continue
        try:
            item = read(path)
            if item.reader or not item.data['steps']:
                continue
            items[key] = item.data
        except (OSError, ValueError):
            continue
    return items


def builtin(key):
    data = deepcopy(_builtins()[key])
    data['name'] = tr(data['name'])
    for step in data['steps']:
        if step['kind'] == 'folder' and '{' not in step['pattern']:
            step['pattern'] = tr(step['pattern'])
    return data


def names():
    return {key: tr(item['name']) for key, item in _builtins().items()}
