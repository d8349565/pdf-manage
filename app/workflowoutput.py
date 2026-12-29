"""Workflow destinations and portable print options. No print driver access here."""
from __future__ import annotations

from app.i18n import tr
from app.workspace import parse_page_range


PRINT_DEFAULTS = dict(printer='', delivery='preview', copies=1, paper='', orientation='auto', scale_mode='fit',
                      color_mode='color', duplex='none', layout='normal', nup='1', margin_mm=0,
                      cell_order='row', borders=False, reverse=False, booklet_binding='left',
                      booklet_sides='both', combine=False, order='input', scope='all',
                      range='', subset='all')

_CHOICES = {
    'delivery': ('preview', 'direct'),
    'orientation': ('auto', 'portrait', 'landscape'),
    'scale_mode': ('fit', 'shrink', 'actual'),
    'color_mode': ('color', 'grayscale'),
    'duplex': ('none', 'long_edge', 'short_edge'),
    'layout': ('normal', 'booklet'),
    'nup': ('1', '2', 'vertical', '4', '6', '9', '16'),
    'margin_mm': (0, 5, 10, 20),
    'cell_order': ('row', 'column'),
    'booklet_binding': ('left', 'right'),
    'booklet_sides': ('both', 'front', 'back'),
    'order': ('input', 'name'),
    'scope': ('all', 'first', 'last', 'range'),
    'subset': ('all', 'odd', 'even'),
}


def settings(raw):
    if not isinstance(raw, dict) or raw.keys() - PRINT_DEFAULTS.keys():
        raise ValueError(tr('工作流配置无效。'))
    for key, value in raw.items():
        if type(value) is not type(PRINT_DEFAULTS[key]) or (key in _CHOICES and value not in _CHOICES[key]):
            raise ValueError(tr('工作流配置无效。'))
    if raw.get('paper'):
        from PyQt6.QtGui import QPageSize
        paper = QPageSize.PageSizeId.__members__.get(raw['paper'])
        if paper is None or paper == QPageSize.PageSizeId.Custom:
            raise ValueError(tr('请重新选择纸张大小'))
    result = {**PRINT_DEFAULTS, **raw}
    if not result['printer'].strip():
        result['delivery'] = 'preview'
    return result


def direct_printer(output):
    preset = output.get('print', {})
    if output.get('action') in ('print', 'both') and preset.get('delivery') == 'direct':
        return preset.get('printer', '')
    return ''


def pages_for(count, scope, spec):
    if count < 1:
        raise ValueError(tr('工作区没有页面'))
    if scope == 'first':
        return [0]
    if scope == 'last':
        return [count - 1]
    if scope == 'range':
        return list(dict.fromkeys(parse_page_range(spec, count)))
    return list(range(count))


def check_pages(scope, spec):
    if scope != 'range':
        return
    from app.workflowmodules import _check_split
    return _check_split(dict(mode='range', range=spec))


def check_output(output):
    action = output.get('action', 'save')
    if action not in ('save', 'print', 'both'):
        return tr('工作流配置无效。')
    if action != 'save':
        config = settings(output.get('print', {}))
        if not 1 <= config['copies'] <= 999:
            return tr('请输入 1 到 999 之间的打印份数。')
        return check_pages(config['scope'], config['range'])


def print_only(data):
    return data['output'].get('action') == 'print'


def effective_steps(data):
    # Keep inactive folder rules intact so changing the destination is reversible.
    paper = print_only(data)
    for step in data['steps']:
        if not step.get('on', True) or (paper and step['kind'] == 'compress'):
            continue
        if step['kind'] == 'folder' and (paper or data['output'].get('beside')):
            continue
        yield step
