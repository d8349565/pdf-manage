"""Local PDF workflow definitions and side-effect-free output planning.

Step order and a single exclusive classification describe all paths. Stable
field tokens live in the template; localized labels belong to the editor.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import re
from unicodedata import normalize

from app.i18n import tr
from app.ocr.naming_rules import safe_stem
from app.workspace import page_intervals
from app.workflowoutput import PRINT_DEFAULTS, check_output, effective_steps, print_only
from app.workflowmodules import (MODULES, VERSION, compile_pipeline, groups, new_branch, new_step,
                                 split_settings, split_step)


_BASE = {'原文件名': 'text', '原页范围': 'text', '页数': 'number', '序号': 'number'}
_RESERVED = {*_BASE, '类型', '年月'}
_ACTIONS = frozenset(kind for kind, spec in MODULES.items() if spec.compose)
_TOKEN = re.compile(r'\{([^{}]+)\}')
_DATES = ('交易日期', '日期')


def ready_templates():
    """Only recipes which can run without a file binding or setup."""
    from app.workflowtemplates import names
    return names()


def template(mode='empty'):
    """A blank document has no processing steps. Presets use the same factories."""
    steps = []
    name = tr('未命名')
    if mode in ('page', 'count', 'range'):
        steps.append(dict(new_step('split'), mode=mode))
    elif mode == 'file':
        steps.extend([new_step('read'), new_step('rename')])
    elif mode != 'empty':
        from app.workflowtemplates import builtin
        if mode in ready_templates():
            return builtin(mode)
        raise ValueError(tr('工作流配置无效。'))
    return dict(version=VERSION, name=name, input=dict(id='input'), steps=steps,
                output=dict(id='output', root='', open=True, conflict='number', action='save', print=dict(PRINT_DEFAULTS),
                            review_all=False, remember=False))


def _text(value):
    return normalize('NFKC', str(value)).strip().casefold()


def _date(value):
    parts = re.fullmatch(r'(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})日?|(\d{4})(\d\d)(\d\d)', value)
    if not parts:
        raise ValueError
    return date(*(int(p) for p in parts.groups() if p))


def _typed(value, kind):
    text = _text(value)
    if kind == 'date':
        return _date(text)
    if kind == 'number':
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError from exc
        if not result.is_finite():
            raise ValueError
        return result
    return text


def _compare(value, rule, kind):
    op = rule['op']
    if op in ('empty', 'filled'):
        return bool(str(value).strip()) == (op == 'filled')
    left, right = _typed(value, kind), _typed(rule['value'], kind)
    if op == 'contains':
        return right in left
    return {'eq': left == right, 'neq': left != right, 'lt': left < right,
            'lte': left <= right, 'gt': left > right, 'gte': left >= right}[op]


def profile_workflow(read, profiles, source, name):
    """Create an independent draft, using the matched rule's own name format."""
    data = template()
    data['name'] = name
    split = split_step(source)
    map_profile_fields(read, profiles)
    data['steps'] = ([split] if split else []) + [read, dict(new_step('rename'), use_profile=True)]
    return data


def _type_index(profiles):
    names = {}
    for profile in profiles:
        names.setdefault(_text(profile.name), profile.name)
    return names


def document_types(profiles):
    """Several recognition layouts can return the same type. Route them only once."""
    return list(_type_index(profiles).values())


def type_aliases(data, profiles):
    """Use the same Unicode and case matching as the executor for existing rules."""
    names = _type_index(profiles)
    labels = {profile.name for profile in profiles}
    for step in data['steps']:
        if step['kind'] == 'classify':
            labels.update(r['value'] for b in step['branches'] for r in b['rules']
                          if r['key'] == '类型' and r['op'] == 'eq')
    return {v: names[_text(v)] for v in labels if _text(v) in names and names[_text(v)] != v}


def prepare_archive(data, profiles):
    """Fill only the untouched placeholder of the archive starter, never a user's routes."""
    steps = data['steps']
    group = next((s for s in steps if s['kind'] == 'classify'), None)
    if (not profiles or not group or not group['on'] or group['branches']
            or group['other']['steps'] or not group['other']['review']):
        return
    index = steps.index(group)
    if not any(s['kind'] == 'read' and s['on'] for s in steps[:index]):
        return
    existing = {s['kind'] for s in steps}

    def actions():
        items = []
        if 'rename' not in existing:
            items.append(dict(new_step('rename'), use_profile=True))
        if 'folder' not in existing:
            items.append(dict(new_step('folder'), pattern='{类型}'))
        return items

    names = document_types(profiles)
    if len(names) == 1:
        steps[index:index + 1] = actions()
    else:
        group['branches'] = [dict(new_branch(name), steps=actions()) for name in names]


def map_profile_fields(read, profiles):
    """Keep valid overrides when a field is added or removed in the visual editor."""
    overrides = read.get('mapping', {})
    read['mapping'] = {}
    for i, profile in enumerate(profiles):
        previous = overrides.get(str(i), {})
        kept = {f.key: previous[f.key] for f in profile.fields if previous.get(f.key)}
        if kept:
            read['mapping'][str(i)] = kept
        # An existing split rule may legitimately have a field named 类型, etc.
        occupied = {f.key for f in profile.fields} | set(kept.values())
        for f in profile.fields:
            if f.key in _RESERVED and f.key not in kept:
                alias = tr('{p0}（识别值）', p0=f.key)
                while alias in occupied:
                    alias += '_'
                read['mapping'].setdefault(str(i), {})[f.key] = alias
                occupied.add(alias)


def ocr_summary(row):
    return tr('新识别 {p0} 页，沿用文字层 {p1} 页', p0=row['ocr_processed'], p1=row['ocr_skipped'])


def _mapping(step, index, profile):
    overrides = step.get('mapping', {}).get(str(index), {})
    return {field.key: str(overrides.get(field.key, '')).strip() or field.key
            for field in profile.fields}


def _schemas(step, profiles):
    """One set of typed output fields per recognized layout."""
    result = []
    for index, profile in enumerate(profiles):
        mapping = _mapping(step, index, profile)
        kinds = {mapping[f.key]: f.kind for f in profile.fields}
        if any(k in kinds for k in _DATES):
            kinds['年月'] = 'text'
        result.append((profile.name, {**_BASE, '类型': 'text', **kinds}))
    return result


def _shared(schemas, union=False):
    if not schemas:
        return dict(_BASE)
    kinds = {k: v for _, fields in schemas for k, v in fields.items()}
    if union:
        return kinds
    return {k: v for k, v in kinds.items() if all(f.get(k) == v for _, f in schemas)}


def _branch_fields(schemas, branch):
    """Narrow by proven type constraints only, never by a sample's chosen route."""
    rules = branch.get('rules', ())
    typed = [r for r in rules if r.get('key') == '类型']
    if not typed or (branch.get('mode') == 'any' and len(typed) != len(rules)):
        return _shared(schemas)
    match = any if branch.get('mode') == 'any' else all
    try:
        subset = [s for s in schemas if match(_compare(s[0], r, 'text') for r in typed)]
    except KeyError:
        subset = []
    return _shared(subset or schemas)


def fields_for(data, profiles, step_id):
    """Offer the names available on entry to a step (including inside a branch)."""
    schemas = []
    for step in data['steps']:
        kind = step['kind']
        if step_id == step['id']:
            return list(_shared(schemas, union=kind == 'dedup'))
        if not step.get('on', True):
            continue
        if kind == 'read':
            schemas = _schemas(step, profiles)
        if kind == 'classify':
            for branch in [*step['branches'], step['other']]:
                if step_id == branch['id']:
                    return list(_shared(schemas))
                if any(s['id'] == step_id for s in branch['steps']):
                    return list(_branch_fields(schemas, branch))
    return list(_shared(schemas))


def validate(data, profiles=(), *, allow_unbound=False):
    """Return one actionable message per invalid control. No filesystem queries."""
    errors = {}
    if data.get('version') not in (1, VERSION):
        return {'input': tr('不支持的工作流版本。')}
    source, output = data['input'], data['output']
    if data.get('version') == 1 and source.get('mode') != 'file':
        message = MODULES['split'].check(source)
        if message:
            errors['input'] = message
    if output.get('conflict') not in ('number', 'review', 'skip'):
        errors['output'] = tr('输出文件名冲突')
    if problem := check_output(output):
        errors['output'] = problem

    def fail(s, reason):
        errors.setdefault(s['id'], reason)

    def need(s, key, known):
        if key not in known:
            if 'read' in seen and not profiles:
                # The reader already blocks execution. Its fields do not exist yet.
                return False
            if 'read' in seen:
                fail(s, tr('请在「{p0}」中检查能否读到「{p1}」。', p0=MODULES['read'].title(), p1=key))
            else:
                fail(s, tr('要使用「{p0}」，请先添加「{p1}」并检查配置。', p0=key, p1=MODULES['read'].title()))
            return False
        return True

    def rules(s, known):
        if s.get('mode') not in ('all', 'any') or not s.get('rules'):
            fail(s, tr('请填写有效的判断条件。'))
        for rule in s.get('rules', []):
            key, op = rule['key'], rule['op']
            if not need(s, key, known) or op in ('filled', 'empty'):
                continue
            allowed = ('contains',) if known[key] == 'text' else ('lt', 'lte', 'gt', 'gte')
            try:
                if op not in ('eq', 'neq', *allowed) or not str(rule['value']).strip():
                    raise ValueError
                _typed(rule['value'], known[key])
            except (ValueError, KeyError):
                fail(s, tr('请填写有效的判断条件。'))

    def action(s, known, named):
        if (print_only(data) or output.get('beside')) and s['kind'] == 'folder':
            return named
        if s['kind'] not in _ACTIONS:
            fail(s, tr('此处不能添加该步骤。'))
            return named
        if MODULES[s['kind']].check and (problem := MODULES[s['kind']].check(s)):
            fail(s, problem)
        if s.get('conditional'):
            rules(s, known)
        if s['kind'] == 'rename' and s.get('use_profile'):
            if not schemas and 'read' not in seen:
                fail(s, tr('请先在「{p0}」中选择命名配置。', p0=MODULES['read'].title()))
            if named:
                fail(s, tr('每条路径只能重命名一次。'))
            return True
        pattern = s.get('pattern', '')
        if not pattern.strip(' .') or re.search(r'[{}\\/]', _TOKEN.sub('', pattern)):
            fail(s, tr('请填写单个名称，不能包含路径。'))
        for key in _TOKEN.findall(pattern):
            need(s, key, known)
        if s['kind'] == 'rename':
            if named:
                fail(s, tr('每条路径只能重命名一次。'))
            return True
        return named

    schemas, seen, named = [], set(), False
    processed = output.get('action','save') != 'save' or data['version'] == 1 and source.get('mode') != 'file'
    for step in effective_steps(data):
        kind = step['kind']
        spec = MODULES.get(kind)
        if not spec:
            fail(step, tr('此处不能添加该步骤。'))
            continue
        processed = True
        if not spec.repeatable and not spec.in_branch and kind in seen:
            fail(step, tr('此步骤只能添加一次。'))
        for later in spec.before:
            if later in seen:
                fail(step, tr('请将「{p0}」放在「{p1}」之前。', p0=spec.title(), p1=MODULES[later].title()))
        for required in spec.requires:
            if required not in seen:
                fail(step, tr('请先添加并启用「{p0}」。', p0=MODULES[required].title()))
        if spec.check:
            message = spec.check(step)
            if message:
                fail(step, message)
        if kind == 'read':
            if not profiles and not allow_unbound:
                fail(step, tr('请先选择 OCR 配置或新建配置。'))
            for i, profile in enumerate(profiles):
                mapping = _mapping(step, i, profile)
                if (len(set(mapping.values())) != len(mapping) or
                        any(not valid_field_key(k) for k in mapping.values()) or
                        step.get('mapping', {}).get(str(i), {}).keys() - mapping.keys()):
                    fail(step, tr('请检查字段映射，有重名、保留名称或失效字段。'))
            schemas = _schemas(step, profiles)
        elif kind == 'dedup':
            if not step.get('keys'):
                fail(step, tr('请至少选择一项要对比的内容。'))
            for key in step.get('keys', []):
                need(step, key, _shared(schemas, union=True))
        elif kind == 'classify':
            if not step.get('branches') and not ('read' in seen and not profiles):
                fail(step, tr('请至少添加一个分支。'))
            names, paths = set(), []
            for branch in [*step['branches'], step['other']]:
                if branch is not step['other']:
                    name = _text(branch['name'])
                    if not name or name in names:
                        fail(branch, tr('请填写不同的分支名称。'))
                    names.add(name)
                    rules(branch, _shared(schemas))
                known, path_named = _branch_fields(schemas, branch), named
                for sub in branch['steps']:
                    if sub.get('on', True):
                        processed = True
                        path_named = action(sub, known, path_named)
                paths.append(path_named)
            named = any(paths)
        elif spec.compose:
            named = action(step, _shared(schemas), named)
        seen.add(kind)
    if not processed:
        fail(source, tr('请添加并启用至少一个模块。'))
    return errors


def _issue(row, code, message):
    if (code, message) not in row['issues']:
        row['issues'].append((code, message))
    row['status'] = 'review'


def _read_fields(row, read, profiles, fix):
    item = row['item']
    index = item.profile_index if item else None
    if item and index is None and item.profile:
        hits = [i for i, p in enumerate(profiles) if p.name == item.profile]
        if len(hits) == 1:
            index = hits[0]
    if index is None or not 0 <= index < len(profiles):
        _issue(row, 'profile', tr('未匹配到唯一规则'))
        return
    profile = profiles[index]
    mapping = _mapping(read, index, profile)
    values, fields = dict(item.values), row['fields']
    edits = fix.get('values', {})
    fields['类型'] = profile.name
    for f in profile.fields:
        key = mapping[f.key]
        value = str(edits.get(key, values.get(f.key, ''))).strip()
        fields[key] = value
        if not value and f.required:
            _issue(row, 'field', tr('没有读到「{p0}」，请对照原文补填。', p0=key))
        if value:
            try:
                _typed(value, f.kind)
            except ValueError:
                _issue(row, 'field', tr('请检查字段「{p0}」的格式。', p0=key))
    for key in _DATES:
        if key in fields:
            try:
                fields['年月'] = _date(fields[key]).isoformat()[:7]
            except ValueError:
                fields['年月'] = ''
            break
    # The old naming template should not block a valid workflow-specific name.
    for raw, code in item.issues:
        if code == 'direction':
            _issue(row, 'direction', f"{raw} · {tr('方向待核对')}")
            continue
        key = mapping.get(raw, raw)
        if code == 'filename' or fix.get('ack') or (
                key in edits and fields.get(key) and fields[key] != values.get(raw)):
            continue
        if code == 'low':
            _issue(row, 'low', f"{key} · {tr('识别分数偏低')}")
        elif code == 'missing':
            if fields.get(key):
                _issue(row, 'field', f"{key} · {tr('没有找到符合规则的值')}")
        else:
            reason = tr('有多个不同的读数') if code == 'conflict' else tr('无法确认对应的标签或列')
            _issue(row, 'field', f'{key} · {reason}')
    if not item.issues and item.review and not fix.get('ack'):
        _issue(row, 'field', item.review)
    if any(angle is None for _, angle in item.turns) and not any(k == 'direction' for k, _ in row['issues']):
        _issue(row, 'direction', tr('方向待核对'))


def _deduplicate(rows, keys, fixes):
    buckets = defaultdict(list)
    for row in rows:
        if row['status'] != 'ok':
            continue
        values = row['fields']
        for key in keys:
            if not values.get(key):
                _issue(row, 'field', f"{key} · {tr('必填')}")
        if row['status'] == 'ok':
            buckets[tuple(_text(values[k]) for k in keys)].append(row)
    for bucket in buckets.values():
        if len(bucket) > 1:
            ids = [r['id'] for r in bucket]
            for row in bucket:
                row['peers'] = [i for i in ids if i != row['id']]
                if not fixes.get(row['id'], {}).get('duplicate'):
                    _issue(row, 'duplicate', tr('重复值') + ' · ' + ' + '.join(keys))


def _matches(row, group, kinds, fix, *, fields=None):
    values = row['fields'] if fields is None else fields
    passed = []
    for rule in group['rules']:
        key = rule['key']
        value = values.get(key, '')
        if not value and not (rule['op'] in ('empty', 'filled') and
                              (key in fix.get('values', {}) or fix.get('ack'))):
            _issue(row, 'field', f"{key} · {tr('待核对')}")
            return False
        try:
            passed.append(_compare(value, rule, kinds[key]))
        except ValueError:
            _issue(row, 'field', tr('请检查字段「{p0}」的格式。', p0=key))
            return False
    return any(passed) if group['mode'] == 'any' else all(passed)


def _route(row, classify, kinds, fix):
    matched = [b for b in classify['branches'] if _matches(row, b, kinds, fix)]
    row['matches'] = [b['id'] for b in matched]
    if row['issues']:
        return None
    if len(matched) == 1 or matched and classify.get('on_multiple') == 'first':
        return matched[0]
    choices = matched or [*classify['branches'], classify['other']]
    for branch in choices:
        if branch['id'] == fix.get('route'):
            return branch
    if not matched and not classify['other'].get('review', True):
        return classify['other']
    _issue(row, 'route', tr('符合多个分支，请选择其中一个。') if matched else tr('没有匹配的分支，请选择处理方式。'))
    return None


def valid_field_key(key):
    return bool(key and key not in _RESERVED and not re.search(r'[{}\x00-\x1f]', key))


def preview_stem(pattern, fields):
    """Preview a single rename step. Never render missing values as a valid filename."""
    if re.search('[{}]', _TOKEN.sub('', pattern)) or any(not fields.get(k) for k in _TOKEN.findall(pattern)):
        return ''
    return _stem(_TOKEN.sub(lambda m: fields[m[1]], pattern))


def _stem(raw):
    # Never silently truncate an identifier or a disambiguating suffix.
    text = re.sub(r'(?i)(?:\.pdf)+$', '', raw.strip(' .'))
    if len(text.encode('utf-16-le', 'surrogatepass')) > 280:
        return ''
    return safe_stem(text)


class _Output:
    """Replay pure name and folder transforms on the selected route after review."""
    def __init__(self, row, read, profile, index):
        self.row = row
        self.fields = row['fields']
        self.read, self.profile, self.index = read, profile, index
        self.folders, self.stem = [], self.fields['原文件名']

    def expand(self, pattern):
        def substitute(match):
            key = match[1]
            if not self.fields.get(key):
                _issue(self.row, 'field', f"{key} · {tr('必填')}")
            return self.fields.get(key, '')
        return _TOKEN.sub(substitute, pattern)

    def profile_name(self):
        mapping = _mapping(self.read, self.index, self.profile)
        return _TOKEN.sub(lambda m: self.fields[mapping.get(m[1], m[1])], self.profile.template)

    def append_folder(self, text):
        folder = _stem(text)
        if folder:
            self.folders.append(folder)
        elif not self.row['issues']:
            _issue(self.row, 'name', tr('请检查输出文件名和目录。'))


def _compose(row, pipeline, kinds, fix, read, profiles, index, *, skip_folders, beside):
    """A name preceding a split is inherited. After splitting, tokens refer to the part."""
    output = _Output(row, read, profiles[index] if read else None, index)
    if pipeline.splitter:
        count = row.get('source_pages') or len(row.get('pages', ())) or len(row['group'])
        output.fields = dict(row['fields'], 页数=str(count), 原页范围='1' if count == 1 else f'1-{count}',
                             序号=f"{row.get('source_number', 1):02d}")

    def run(step):
        if skip_folders and step['kind'] == 'folder':
            return
        if step.get('conditional') and not _matches(row, step, kinds, fix, fields=output.fields):
            return
        original = output.fields
        if '{序号}' in step.get('pattern', ''):
            sequence = int(original['序号'])
            if step.get('restart') and original is row['fields']:
                sequence = row['part_number']
            value = str(step.get('start', 1) + sequence - 1).zfill(step.get('digits', 2))
            output.fields = dict(original, 序号=value)
        MODULES[step['kind']].compose(output, step)
        output.fields = original

    for step in pipeline.steps:
        if step is pipeline.splitter:
            output.fields = row['fields']
            if step.get('naming') == 'number':
                output.stem += '_' + str(row['part_number'])
            elif step.get('naming') == 'pages':
                output.stem += '_' + row['fields']['原页范围']
        elif step['kind'] == 'classify':
            branch = _route(row, step, kinds, fix)
            if branch is None:
                return
            row['branch'] = branch['id']
            for sub in branch['steps']:
                if sub.get('on', True):
                    run(sub)
                    if row['issues']:
                        return
        elif step['kind'] in _ACTIONS:
            run(step)
        if row['issues']:
            return

    folders, stem = output.folders, output.stem
    if fix.get('name'):
        stem = fix['name']
        if re.search(r'[/\\]', stem):
            _issue(row, 'name', tr('请填写单个名称，不能包含路径。'))
            return
    elif beside and _text(stem) == _text(row['fields']['原文件名']):
        # A source and its copy share the same directory. Give an otherwise
        # unchanged name a useful suffix before reserving numbered variants.
        stem += tr('_压缩.pdf') if pipeline.find('compress') else tr('_副本.pdf')
    stem = _stem(stem)
    if not stem:
        _issue(row, 'name', tr('文件名为空或过长'))
        return
    row.update(folders=tuple(folders), name=stem + '.pdf')


def _reserve(row, output, fix, used, counters, exists):
    parent = Path(row['path']).parent if output.get('beside') else Path(output['root']).joinpath(*row['folders'])
    original = parent / row['name']
    target = original
    while _text(target) in used or (exists and exists(str(target))):
        if output['conflict'] == 'skip' and _text(target) not in used:
            used.add(_text(target))
            row.update(status='skip', auto_skipped=True, dest=str(target), name=target.name)
            return
        key = _text(original)
        counters[key] += 1
        part = _stem(f'{original.stem} ({counters[key] + 1})')
        if not part or counters[key] > 10000:
            _issue(row, 'name', tr('输出文件名冲突'))
            return
        target = parent / (part + '.pdf')
    used.add(_text(target))
    row.update(dest=str(target), name=target.name)
    if len(str(target).encode('utf-16-le', 'surrogatepass')) > 518:
        _issue(row, 'name', tr('请检查输出文件名和目录。'))
    if target != original and output['conflict'] == 'review' and not fix.get('confirm_name'):
        _issue(row, 'name', tr('文件名重复，请核对自动编号后的名称。'))
    elif fix.get('name') and fix.get('confirm_name') is False:
        _issue(row, 'name', tr('已修改识别内容，请核对手动填写的文件名。'))
    # A preference to see the completed batch is not a problem with a document.
    # The runner asks once, after every destination has been checked.


def plan(data, records, profiles=(), fixes=None, *, exists=None, first_sequence=1):
    """Recompute from original evidence, not from filenames or a previous plan.

    Never writes to disk. The caller may supply a read-only probe for occupied
    targets. The writer must still commit exclusively.
    """
    fixes = fixes or {}
    invalid = validate(data, profiles)
    pipeline = compile_pipeline(data) if not invalid else None
    output = data['output']
    read = pipeline.find('read') if pipeline else None
    dedup = pipeline.find('dedup') if pipeline else None
    splitter = pipeline.splitter if pipeline else None
    schemas = _schemas(read, profiles) if read else []
    rows = []
    parts = defaultdict(int)
    paper_only = print_only(data)
    beside = not paper_only and output.get('beside', False)
    for seq, record in enumerate(records, first_sequence):
        fix, group = fixes.get(record['id'], {}), record['group']
        fields = {'原文件名': Path(record['path']).stem, '原页范围': page_intervals(group).replace('–', '-'),
                  '页数': str(len(group)), '序号': f'{seq:02d}'}
        parts[record['path']] += 1
        # Reviewing a single part must preserve its ordinal within its source.
        row = {**record, 'fields': fields, 'part_number': record.get('part_number', parts[record['path']]),
               'status': 'ok', 'issues': [], 'peers': [],
               'branch': '', 'matches': [], 'name': '', 'dest': '', 'folders': ()}
        rows.append(row)
        if fix.get('skip'):
            row['status'] = 'skip'
            continue
        error = record.get('error') or next(iter(invalid.values()), '')
        if error or not group:
            row.update(status='error', error=error or tr('工作区没有页面'))
            continue
        if (splitter and splitter['mode'] == 'count' and len(group) < splitter['n']
                and splitter.get('tail', 'review') == 'review' and not fix.get('tail')):
            _issue(row, 'tail', tr('末组不足 {p0} 页，请核对。', p0=splitter['n']))
        if read:
            _read_fields(row, read, profiles, fix)

    if dedup:
        _deduplicate(rows, dedup['keys'], fixes)
    used = {_text(Path(r['path'])) for r in rows}
    counters = defaultdict(int)
    for row in rows:
        if row['status'] == 'ok':
            fix = fixes.get(row['id'], {})
            if read:
                index = row['item'].profile_index
                if index is None:
                    index = next(i for i, p in enumerate(profiles) if p.name == row['item'].profile)
                kinds = schemas[index][1]
            else:
                kinds = _BASE
            _compose(row, pipeline, kinds, fix, read, profiles, index if read else None,
                     skip_folders=paper_only or beside, beside=beside)
            if row['status'] == 'ok' and not paper_only:
                _reserve(row, output, fix, used, counters, exists)
    return rows
