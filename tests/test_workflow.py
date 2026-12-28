"""Workflow invariants on in-memory templates and synthetic recognition results."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from app.ocr.naming import Suggestion, parse_profiles
from app.workflow import fields_for, groups, new_branch, new_step, plan, template, validate


def make(*steps):
    data = template('empty')
    data['output'].update(root='outputs', review_all=False)
    data['steps'] = list(steps)
    return data


def step(kind, **changes):
    return {**new_step(kind), **changes}


def record(key='a', item=None, group=(0,)):
    return dict(id=key, path=key+'.pdf', item=item, group=list(group), error='')


def codes(row):
    return {c for c, _ in row['issues']}


@pytest.fixture
def profiles():
    return parse_profiles([
        dict(name='回单', filenamePattern='{流水号}', fields=[
            dict(key='流水号'), dict(key='日期', kind='date', format='YYYY-MM-DD'),
            dict(key='单位'), dict(key='备注', required=False), dict(key='金额', kind='number')]),
        dict(name='合同', filenamePattern='{合同号}', fields=[dict(key='合同号')]),
    ])


def receipt(number='0017', **changes):
    return replace(Suggestion('', '回单', profile_index=0, values=(
        ('流水号', number), ('日期', '2026-12-09'), ('单位', '北辰科技'), ('金额', '81.07'), ('备注', '')
    )), **changes)


def classify():
    bank, contract = new_branch('回单'), new_branch('合同')
    bank['steps'] = [step('folder', pattern='{年月}'), step('rename', pattern='{日期}_{单位}_{编号}')]
    contract['steps'] = [step('rename', pattern='{合同号}')]
    return make(step('read', mapping={'0': {'流水号': '编号'}}),
                step('classify', branches=[bank, contract]))


def test_groups_and_tail_per_source():
    data = make(step('rename', pattern='{序号}_{原文件名}_{原页范围}'))
    assert groups(data['input'], 5) == ([[0, 1, 2, 3, 4]], [])
    split = new_step('split')
    data['steps'].insert(0, split)
    assert groups(split, 2) == ([[0], [1]], [])
    split.update(mode='count', n=2)
    items = []
    for name in ('A', 'B'):
        parts, omitted = groups(split, 3)
        assert parts == [[0, 1], [2]] and omitted == []
        items.extend(record(name+str(i), group=g) for i, g in enumerate(parts))
    rows = plan(data, items)
    assert [codes(r) for r in rows] == [set(), {'tail'}, set(), {'tail'}]
    assert rows[2]['name'] == '03_B0_1-2.pdf'
    rows = plan(data, items, fixes={'A1': {'tail': True}, 'B1': {'skip': True}})
    assert [r['status'] for r in rows] == ['ok', 'ok', 'ok', 'skip']
    split.update(mode='range', range='2-3，5')
    assert groups(split, 5) == ([[1, 2], [4]], [0, 3])
    for invalid in ('2-3，3', '1-7', '3-1', '0', '', ','):
        split['range'] = invalid
        with pytest.raises(ValueError):
            groups(split, 5)


def test_corrections_flow_through_mapping_and_menu(profiles):
    data = classify()
    original = receipt('', issues=(('流水号', 'missing'),))
    records = [record(item=original)]
    assert codes(plan(data, records, profiles, {'a': {'ack': True}})[0]) == {'field'}
    edits = {'a': {'values': {'编号': 'HD0308'}}}
    fixed = plan(data, records, profiles, edits)[0]
    assert fixed['status'] == 'ok'
    assert Path(fixed['dest']).parts[-2:] == ('2026-12', '2026-12-09_北辰科技_HD0308.pdf')
    edits['a']['values']['日期'] = '2026-11-08'
    changed = plan(data, records, profiles, edits)[0]
    assert changed['folders'] == ('2026-11',)
    assert changed['name'] == '2026-11-08_北辰科技_HD0308.pdf'
    assert records[0]['item'] is original and 'name' not in records[0]


def test_branch_field_availability_before_and_after_join(profiles):
    data = classify()
    read, split = data['steps']
    bank, contract = split['branches']
    joined = step('folder', pattern='{编号}')
    data['steps'].append(joined)
    assert '编号' in fields_for(data, profiles, bank['steps'][0]['id'])
    assert '编号' not in fields_for(data, profiles, contract['steps'][0]['id'])
    assert '编号' not in fields_for(data, profiles, joined['id'])
    assert set(validate(data, profiles)) == {joined['id']}
    joined['pattern'] = '{类型}'
    assert not validate(data, profiles)
    con = Suggestion('', '合同', values=(('合同号', '008'),), profile_index=1)
    one, two = plan(data, [record('a', receipt()), record('b', con)], profiles)
    assert one['folders'] == ('2026-12', '回单')
    assert two['name'] == '008.pdf' and two['folders'] == ('合同',)
    assert two['branch'] == contract['id'] and two['status'] == 'ok'
    read['on'] = False
    assert bank['id'] in validate(data, profiles)


def test_missing_profile_direction_and_required_value_are_not_acknowledgeable(profiles):
    data = classify()
    low = receipt(issues=(('流水号', 'low'),))
    rows = [record('a', low), record('b', Suggestion('', '')),
            record('c', receipt(turns=((0, None),))), record('d', receipt(''))]
    assert codes(plan(data, rows, profiles)[0]) == {'low'}
    approved = plan(data, rows, profiles, {r['id']: {'ack': True} for r in rows})
    assert [codes(r) for r in approved] == [set(), {'profile'}, {'direction'}, {'field'}]
    assert low.issues == (('流水号', 'low'),)


def test_ambiguous_no_match_and_unknown_do_not_pick_first(profiles):
    data = make(new_step('read'), new_step('classify'))
    block = data['steps'][-1]
    a, b = new_branch('A'), new_branch('B')
    a['rules'][0]['value'] = b['rules'][0]['value'] = '回单'
    block['branches'] = [a, b]
    docs = [record(item=receipt())]
    ambiguous = plan(data, docs, profiles)[0]
    assert ambiguous['matches'] == [a['id'], b['id']]
    assert codes(ambiguous) == {'route'} and not ambiguous['dest']
    assert plan(data, docs, profiles, {'a': {'route': b['id']}})[0]['branch'] == b['id']
    a['rules'][0]['value'] = b['rules'][0]['value'] = '合同'
    assert codes(plan(data, docs, profiles)[0]) == {'route'}
    block['other']['review'] = False
    assert plan(data, docs, profiles)[0]['branch'] == block['other']['id']
    a['rules'] = [dict(key='备注', op='neq', value='X')]
    assert codes(plan(data, docs, profiles[:1])[0]) == {'field'}
    a['rules'][0]['op'] = 'empty'
    assert plan(data, docs, profiles[:1], {'a': {'ack': True}})[0]['branch'] == a['id']


def test_conditional_arithmetic_and_required_output(profiles):
    profiles = profiles[:1]
    action = step('rename', pattern='{流水号}', conditional=True,
                  rules=[dict(key='金额', op='gte', value='81.0700'),
                         dict(key='日期', op='lt', value='2025-12-09')])
    data = make(new_step('read'), action)
    docs = [record(item=receipt())]
    assert plan(data, docs, profiles)[0]['name'] == 'a.pdf'
    action['mode'] = 'any'
    assert plan(data, docs, profiles)[0]['name'] == '0017.pdf'
    action['pattern'] = '{备注}'
    assert codes(plan(data, docs, profiles)[0]) == {'field'}
    action['rules'][0]['value'] = 'NaN'
    assert action['id'] in validate(data, profiles)


def test_business_duplicate_distinct_from_filename_collision(profiles):
    data = classify()
    data['steps'].insert(1, new_step('dedup'))
    records = [record('a', receipt()), record('b', receipt())]
    fixes = {'a': dict(name='单独命名.pdf')}
    rows = plan(data, records, profiles, fixes)
    assert [codes(r) for r in rows] == [{'duplicate'}, {'duplicate'}]
    assert rows[0]['peers'] == ['b']
    fixes['a']['values'] = {'编号': '0018'}
    one, two = plan(data, records, profiles, fixes)
    assert one['name'] == '单独命名.pdf' and two['name'].endswith('_0017.pdf')
    assert not one['peers'] and not two['peers']


def test_user_fields_cannot_escape_root():
    action = step('folder', pattern='{原文件名}')
    naming = step('rename', pattern='CON.pdf.pdf')
    data = make(action, naming)
    row = plan(data, [record()])[0]
    assert row['name'] == '_CON.pdf'
    for bad in ('..', '../out', 'c:\\archive', '/root'):
        action['pattern'] = bad
        assert action['id'] in validate(data)
    action['pattern'] = '{原文件名}'
    assert codes(plan(data, [record()], fixes={'a': {'name': '../escape'}})[0]) == {'name'}


def test_occupancy_and_errors_do_not_change_source_order():
    data = make(step('rename', pattern='归档.pdf'))
    docs = [record('a'), record('b'), dict(record('c'), group=[], error='blocked')]
    existing = lambda path: Path(path).name == '归档.pdf'
    before = deepcopy(data)
    rows = plan(data, docs, exists=existing)
    assert [r['name'] for r in rows] == ['归档 (2).pdf', '归档 (3).pdf', '']
    assert rows[-1]['status'] == 'error' and before == data
    data['output'].update(conflict='review', review_all=True)
    fixes = {'a': {'confirmed': True, 'confirm_name': True}, 'c': {'skip': True}}
    rows = plan(data, docs, fixes=fixes, exists=existing)
    assert [r['status'] for r in rows] == ['ok', 'review', 'skip']
    assert codes(rows[1]) == {'name'}


def test_invalid_order_and_disabled_steps(profiles):
    assert validate(template('empty'))
    data = template('file')
    assert validate(data)
    data['steps'][0]['on'] = False
    assert not validate(data)
    data['steps'].append(new_step('rename'))
    assert data['steps'][-1]['id'] in validate(data)
    data = make(new_step('dedup'), new_step('read'))
    assert validate(data, profiles)
    data = classify()
    data['steps'][-1]['branches'][0]['steps'].append(new_step('classify'))
    assert validate(data, profiles)


def test_profile_workflow_uses_index_not_label_and_rebuilds_name_after_correction():
    from app.workflow import profile_workflow
    from app.workflowlibrary import definition

    rules = parse_profiles([
        dict(name='Same', keywords=['A'], filenamePattern='A-{类型}-{原文件名}',
             fields=[dict(key='类型'), dict(key='类型（识别值）')]),
        dict(name='Same', keywords=['B'], filenamePattern='B-{ID}', fields=[dict(key='ID')]),
    ])
    src = dict(template()['input'], mode='count', n=2)
    flow = definition(profile_workflow(new_step('read'), rules, src, 'Split'))
    split, read, rename = flow['steps']
    assert [s['kind'] for s in flow['steps']] == ['split', 'read', 'rename']
    assert not validate(flow, rules)
    assert flow['input'] == {'id': 'input'}
    assert (split['mode'], split['n']) == ('count', 2)
    a = Suggestion('stale', 'Same', values=(('类型', 'X1'), ('类型（识别值）', 'Y')), profile_index=0)
    b = Suggestion('stale', 'Same', values=(('ID', ''),), issues=(('ID', 'missing'),), profile_index=1)
    inputs = [record('a', a, (0, 1)), record('b', b, (2, 3))]
    one, two = plan(flow, inputs, rules)
    assert one['fields']['类型'] == 'Same' and one['name'] == 'A-X1-a.pdf'
    assert not two['name'] and 'field' in codes(two)
    fixed = {'a': {'confirmed': True}, 'b': {'values': {'ID': '00024'}, 'confirmed': True}}
    one, two = plan(flow, inputs, rules, fixed)
    assert two['name'] == 'B-00024.pdf' and not two['folders']
    assert one['status'] == two['status'] == 'ok'
    read['on'] = False
    assert rename['id'] in validate(flow, rules)
    rename['use_profile'] = 1
    with pytest.raises(ValueError):
        definition(flow)
