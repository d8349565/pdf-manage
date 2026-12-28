"""The built-in PDF workflow modules and their public editor contract.

Definitions contain parameters and stable identifiers only. Implementations and
file access stay in the host. The editor receives a JSON catalogue of the same
definitions used to validate, prepare and render the workflow.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Callable
from uuid import uuid4

from app.i18n import tr
from app.workflowoutput import check_pages, effective_steps
from app.workspace import parse_range_segments


VERSION = 2


@dataclass(frozen=True)
class Parameter:
    default: object
    choices: tuple = ()
    optional: bool = False

    def parse(self, value):
        # In particular, a bool must never count as a page number.
        if type(value) is not type(self.default) or self.choices and value not in self.choices:
            raise ValueError
        return deepcopy(value)


@dataclass(frozen=True)
class Module:
    kind: str
    title: Callable
    hint: Callable
    editor: str
    output: str
    parameters: dict
    before: tuple = ()
    requires: tuple = ()
    repeatable: bool = False
    in_branch: bool = False
    partition: Callable | None = None
    prepare: Callable | None = None
    compose: Callable | None = None
    check: Callable | None = None

    def defaults(self):
        values = {key: deepcopy(param.default) for key, param in self.parameters.items()}
        if self.compose:
            values.update(conditional=False, mode='all', rules=[dict(key='页数', op='gt', value='1')])
        return values

    def parse(self, raw):
        return {key: param.parse(raw.get(key, param.default) if param.optional else raw[key])
                for key, param in self.parameters.items()}

    def public(self):
        return dict(kind=self.kind, title=self.title(), hint=self.hint(), editor=self.editor,
                    input='pdf', output=self.output, defaults=self.defaults(),
                    choices={k: v.choices for k, v in self.parameters.items() if v.choices},
                    before=self.before, requires=self.requires, repeatable=self.repeatable,
                    branch=self.in_branch)


def new_branch(name):
    return dict(id=uuid4().hex, name=name, mode='all', steps=[],
                rules=[dict(key='类型', op='eq', value=name)])


def _range_groups(spec, count):
    used, result = set(), []
    for part in re.split('[,，;；]', spec):
        if not part.strip():
            continue
        segment, = parse_range_segments(part, count)
        if not used.isdisjoint(segment):
            raise ValueError(tr('页码范围不能重叠。'))
        result.append(segment)
        used.update(segment)
    if not result:
        raise ValueError(tr('请输入页码范围，例如 1-3,5'))
    return result, [i for i in range(count) if i not in used]


def groups(settings, count):
    """Partition one source, never continue a group into the next source."""
    if count < 1:
        raise ValueError(tr('工作区没有页面'))
    mode = settings.get('mode', 'file')
    if mode == 'range':
        return _range_groups(settings['range'], count)
    size = {'file': count, 'page': 1, 'count': settings.get('n')}.get(mode)
    if type(size) is not int or size < 1:
        raise ValueError(tr('每份页数须为正整数。'))
    return [list(range(start, min(start+size, count))) for start in range(0, count, size)], []


def _check_split(step):
    mode = step.get('mode')
    if mode == 'count' and (type(step.get('n')) is not int or not 1 <= step['n'] <= 1_000_000):
        return tr('每份页数须为正整数。')
    if mode == 'range':
        # Validate syntax and overlaps without allocating a list of user-supplied size.
        intervals = []
        for part in re.split('[,，;；]', step.get('range', '')):
            if not part.strip():
                continue
            match = re.fullmatch(r'\s*(\d{1,9})\s*(?:-\s*(\d{1,9})\s*)?', part)
            if not match:
                return tr('无法识别页码「{p0}」', p0=part)
            start, end = int(match[1]), int(match[2] or match[1])
            if start < 1 or end < start:
                return tr('无法识别页码「{p0}」', p0=part)
            intervals.append((start, end))
        if not intervals:
            return tr('请输入页码范围，例如 1-3,5')
        intervals.sort()
        if any(end >= following for (_, end), (following, _) in zip(intervals, intervals[1:])):
            return tr('页码范围不能重叠。')
    elif mode not in ('page', 'count'):
        return tr('请选择拆分方式。')


def _check_compress(step):
    profile = step.get('profile_mode', 'target')
    if profile == 'custom':
        if not 72 <= step['dpi'] <= 600 or not 40 <= step['quality'] <= 100:
            return tr('分辨率须为 72–600 DPI，图片质量须为 40–100。')
    if profile != 'target':
        return
    limit = step.get('limit_bytes')
    # Match the standalone size field: decimal MB with up to two fractional digits.
    if type(limit) is not int or not 0 < limit < 10_000_000_000 or limit % 10_000:
        return tr('请输入 0.01 到 9999.99 之间的 MB 数值，最多两位小数。')


def _check_ocr(step):
    return check_pages(step.get('scope', 'all'), step.get('range', ''))


def _ocr(context, step):
    from app.workflowocr import make_searchable
    make_searchable(context, step)


def _extract(context, step):
    context.extract_fields(step)


def _rename(output, step):
    output.stem = output.profile_name() if step.get('use_profile') else output.expand(step['pattern'])


def _affix(output, step):
    text = output.expand(step['pattern'])
    output.stem = output.stem + text if step['side'] == 'suffix' else text + output.stem


def _folder(output, step):
    output.append_folder(output.expand(step['pattern']))


def _registry(*items):
    modules = {item.kind: item for item in items}
    if len(modules) != len(items) or modules.keys() & {'input', 'output', 'branch', 'other'}:
        raise ValueError('Duplicate or reserved module kind')
    for item in items:
        if not set(item.before + item.requires) <= modules.keys():
            raise ValueError('Unknown module dependency')
    return MappingProxyType(modules)


_NUMBERING = dict(start=Parameter(1, optional=True), digits=Parameter(2, optional=True),
                  restart=Parameter(False, optional=True))


def _check_numbering(step):
    if step.get('use_profile') or '{序号}' not in step.get('pattern', ''):
        return
    if not 1 <= step.get('start', 1) <= 999999999 or not 1 <= step.get('digits', 2) <= 9:
        return tr('起始序号须为 1 到 999999999，最少位数须为 1 到 9。')


# The split and OCR operations are page-local and can appear in either order.
# Fields, duplicate checks and routes relate to a final document, not a source.
MODULES = _registry(
    Module('split', lambda: tr('拆分 PDF'), lambda: tr('每页一份、每几页一份，或按指定页码拆开。'),
           'split', 'parts', dict(mode=Parameter('page', ('page', 'count', 'range')),
                                  n=Parameter(2), range=Parameter(''),
                                  tail=Parameter('review', ('review','keep'), optional=True),
                                  naming=Parameter('keep', ('keep','number','pages'), optional=True)),
           before=('read', 'dedup', 'classify', 'compress'), partition=groups, check=_check_split),
    Module('ocr', lambda: tr('让扫描件可搜索'), lambda: tr('识别整页文字，让你能在 PDF 里搜索和复制文字。'),
           'ocr', 'searchable_pdf', dict(skip_text=Parameter(True), rotate=Parameter(True),
                                         scope=Parameter('all', ('all','first','last','range'), optional=True),
                                         range=Parameter('', optional=True)),
           before=('read', 'dedup', 'classify', 'compress'), prepare=_ocr, check=_check_ocr),
    Module('read', lambda: tr('识别指定内容'), lambda: tr('选择一套 OCR 配置，自动判断单据类型，读出日期、单位、编号等内容。'),
           'fields', 'fields', dict(profile=Parameter(''), digest=Parameter(''), mapping=Parameter({}),
                                    rotate=Parameter(True)),
           before=('dedup', 'classify', 'compress'), prepare=_extract),
    Module('rename', lambda: tr('重命名'), lambda: tr('用原文件名、序号或识别出的内容给 PDF 取名。'),
           'pattern', 'name', dict(pattern=Parameter('{原文件名}_{序号}'), use_profile=Parameter(False), **_NUMBERING),
           in_branch=True, compose=_rename, check=_check_numbering),
    Module('affix', lambda: tr('给文件名加字'), lambda: tr('保留当前文件名，在开头或末尾加字，例如「已审核_」。'),
           'pattern', 'name', dict(pattern=Parameter('1_'), side=Parameter('prefix', ('prefix', 'suffix')), **_NUMBERING),
           repeatable=True, in_branch=True, compose=_affix, check=_check_numbering),
    Module('folder', lambda: tr('保存到子文件夹'), lambda: tr('指定一个文件夹名，或按单位、月份等分文件夹保存。'),
           'pattern', 'folder', dict(pattern=Parameter('{原文件名}'), **_NUMBERING),
           repeatable=True, in_branch=True, compose=_folder, check=_check_numbering),
    Module('dedup', lambda: tr('检查重复项'), lambda: tr('对比这批文件的编号等信息，发现重复时请你核对。'),
           'dedup', 'batch', dict(keys=Parameter(['类型', '编号'])),
           before=('classify',)),
    Module('classify', lambda: tr('按条件分开处理'), lambda: tr('按识别出的单据类型或自定条件，分别设置文件名和保存位置。'),
           'classify', 'route', dict(on_multiple=Parameter('review', ('review','first'), optional=True))),
    Module('compress', lambda: tr('按大小压缩 PDF'),
           lambda: tr('逐份检查大小，已达标的保留原画质。只保存小于上限的副本。'),
           'compress', 'bounded_pdf', dict(limit_bytes=Parameter(3_000_000),
               profile_mode=Parameter('target', ('target','quality','high','balanced','send','small','custom'), optional=True),
               dpi=Parameter(300, optional=True), quality=Parameter(92, optional=True),
               grayscale=Parameter(False, optional=True)),
           check=_check_compress),
)


def catalogue():
    return [spec.public() for spec in MODULES.values()]


def new_step(kind):
    spec = MODULES[kind]
    step = dict(id=uuid4().hex, kind=kind, on=True, **spec.defaults())
    if kind == 'classify':
        branch = new_branch(tr('未命名'))
        branch['rules'] = [dict(key='页数', op='gt', value='1')]
        step.update(branches=[branch],
                    other=dict(id=uuid4().hex, review=True, steps=[]))
    return step


def split_step(source):
    """Convert the settings from the existing rule editor or the v1 input."""
    if source.get('mode', 'file') == 'file':
        return None
    step = new_step('split')
    step.update(MODULES['split'].parse({**step, **source}))
    return step


def split_settings(data):
    """Exposes the same read-only group settings to preview and output."""
    step = next((s for s in data['steps'] if s['kind'] == 'split' and s.get('on', True)), None)
    if step:
        return {k: step[k] for k in MODULES['split'].parameters}
    if data.get('version') == 1:
        return dict(data['input'])
    return dict(mode='file', n=2, range='')


@dataclass(frozen=True)
class Pipeline:
    """Compiled once per batch. Disabled steps never supply data or run work."""
    steps: tuple
    splitter: dict | None
    preparation: tuple

    def find(self, kind):
        return next((s for s in self.steps if s['kind'] == kind), None)

    def partition(self, count):
        if self.splitter is None:
            return groups({}, count)
        return MODULES[self.splitter['kind']].partition(self.splitter, count)

    def prepare(self, context):
        for spec, step in self.preparation:
            spec.prepare(context, step)


def compile_pipeline(data):
    enabled = tuple(effective_steps(data))
    if data.get('version') == 1:
        legacy = split_step(data['input'])
        if legacy:
            legacy['id'] = 'input'
            enabled = (legacy, *enabled)
    splitter = next((s for s in enabled if MODULES[s['kind']].partition), None)
    preparation = tuple((MODULES[s['kind']], s) for s in enabled if MODULES[s['kind']].prepare)
    return Pipeline(enabled, splitter, preparation)
