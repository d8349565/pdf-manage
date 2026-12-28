"""Public naming API exercises on generated layouts, no user configurations."""
from dataclasses import replace

import pymupdf as pdf
import pytest

from app.ocr.naming import Line, parse_profiles, suggest
from app.ocr.named_split import recognize_groups
from app.ocr.naming_layout import Grid
from app.pdfio import PdfStore


def word(text, x=.2, y=.3, *, page=1, grid=None, score=1):
    return Line(text, x-.04, y-.01, x+.04, y+.01, score, page, grid=grid)


def rule(mode, anchors=('Title',), **options):
    return dict(key='Value', extractionMode=mode, anchors=list(anchors), **options)


def config(field, *, pages='1', box=True, **kwargs):
    key = field['key']
    areas = [dict(fieldKey=key, page=1, x=.1, y=.15, width=.75, height=.68)] if box else []
    return parse_profiles([dict(name='Demo', pages=pages, fields=[field], regions=areas,
                                filenamePattern='{'+key+'}', **kwargs)])[0]


@pytest.mark.parametrize('mode,expected', [
    ('inline', 'Beside'), ('column', 'Below'), ('below', 'Below'), ('region', 'Title'),
])
def test_explicit_modes_change_the_same_input(mode, expected):
    p = config(rule(mode, multiple=True, maxItems=1))
    result = suggest(p, [word('Title'), word('Beside', .62), word('Below', y=.40)], '')
    assert result.stem == expected and not result.review


@pytest.mark.parametrize('mode', ['inline', 'column', 'below'])
def test_wrong_mode_never_borrows_a_value(mode):
    p = config(rule(mode))
    lines = [word('Title'), word('Below', y=.4)] if mode == 'inline' else [word('Title: Beside')]
    result = suggest(p, lines, '', recheck=lambda _: [lines])
    assert not result.stem and result.review


@pytest.mark.parametrize('key', ['客户名称', '乙方', 'Hospital', 'Recipient'])
def test_generic_role_is_independent_of_field_name(key):
    p = config(dict(rule('inline', ['To']), key=key))
    assert dict(suggest(p, [word('To: Lee and Sons Ltd.')], '').values)[key] == 'Lee and Sons Ltd.'
    assert suggest(p, [word('To'), word('总价', .48)], '').stem == '总价'
    assert suggest(p, [word('To: 张三')], '').stem == '张三'


@pytest.mark.parametrize('legacy', [False, True])
def test_low_label_keeps_text_score_and_successful_retry_clears_warning(legacy):
    from app.namedsplitui import review_detail
    field = rule('inline')
    if legacy:
        del field['extractionMode']
    p = config(field)
    lines = [word('Title:', score=.64), word('Example', .48, score=.99994)]
    item = suggest(p, lines, '', diagnose=True)
    assert item.issues == (('Value', 'low'),)
    weak = next(e for e in item.diagnostics[0][1] if e.reason == 'low')
    assert weak.scores.text == .99994 and weak.scores.label == .64 and weak.scores.threshold == .85
    assert weak.scores == dict(item.low_scores)['Value']
    assert all(x in review_detail(item) for x in ('64%', '99.99%', '85%'))
    good = [replace(lines[0], score=.88), lines[1]]
    retry = suggest(p, lines, '', diagnose=True, recheck=lambda _: [good])
    assert not retry.low_scores and not retry.issues
    assert any(e.reason == 'low' and e.scores == weak.scores for e in retry.diagnostics[0][1])


def test_column_score_and_threshold_rounding_do_not_hide_failure():
    from app.namedsplitui import review_detail
    p = config(rule('column'), threshold=.92)
    item = suggest(p, [word('Title', score=.919999), word('Entry', y=.42)], '')
    scores = dict(item.low_scores)['Value']
    assert scores.header == .919999 and scores.text == 1 and scores.threshold == .92
    assert '<92%' in review_detail(item)
    item = suggest(p, [word('Title'), word('Entry', y=.42, score=.7)], '')
    assert dict(item.low_scores)['Value'].text == .7


def _label_reading(source, value='North Harbour', label='- Site:', score=.64, confidence=.999):
    return [replace(line, source=source, full_page=source == 'full') for line in
            (word(label, .2, .24, score=score), word(value, .45, .24, score=confidence))]


@pytest.mark.parametrize('mode', ['legacy', 'auto', 'inline'])
def test_confirm_repeated_high_quality_text_without_relaxing_label_threshold(mode):
    rule_data = rule(mode, ['Site'])
    if mode == 'legacy':
        del rule_data['extractionMode']
    p = config(rule_data)
    first = _label_reading('ocr')
    crop = _label_reading('crop', label='• Site：')
    full = _label_reading('full', label='Site:')
    assert suggest(p, first, '').issues == (('Value', 'low'),)
    item = suggest(p, first, '', diagnose=True, recheck=lambda _: [crop, full])
    assert not item.issues and not item.low_scores and item.stem == 'North Harbour'
    events = item.diagnostics[0][1]
    assert [e.reason for e in events].count('low') == 3
    assert events[-1].reason == 'agreed' and events[-1].source == 'full'
    assert not suggest(p, first, '', recheck=lambda _: [crop]).issues
    changed = _label_reading('full', value='South Harbour')
    assert suggest(p, first, '', recheck=lambda _: [crop, changed]).issues == (('Value', 'conflict'),)


def test_label_consensus_rejects_replays_weak_text_unrelated_labels_and_moved_cells():
    p = config(rule('inline', ['Site', 'Office']))
    first, crop = _label_reading('ocr'), _label_reading('crop')
    for retries in ([first], [_label_reading('ocr')], [crop, []],
                    [_label_reading('crop', confidence=.84)], [_label_reading('crop', score=.3)],
                    [_label_reading('crop', label='Office:')], [crop, _label_reading('full', confidence=.93)],
                    [[word('Site:', .32, .24, score=.64), crop[1]]],
                    [[crop[0], replace(crop[1], left=.6, right=.68)]]):
        assert suggest(p, first, '', recheck=lambda _: retries).issues == (('Value', 'low'),)
    full = _label_reading('full')
    assert suggest(p, full, '', recheck=lambda _: [full]).issues
    assert suggest(config(rule('inline', ['Site']), box=False), first, '', recheck=lambda _: [crop]).issues
    assert suggest(config(rule('inline', ['Site'], fieldRole='identifier')), first, '',
                   recheck=lambda _: [crop]).issues


@pytest.mark.parametrize('value', ['-12.50', 'ABC-23', '2026/10/01', '€99', '－ABC', '三十二'])
def test_repeated_weak_labels_do_not_clear_sensitive_values(value):
    p = config(rule('inline', ['Site']))
    assert suggest(p, _label_reading('ocr', value), '',
                   recheck=lambda _: [_label_reading('crop', value)]).issues == (('Value', 'low'),)


def test_legacy_blocked_column_offers_evidence_without_silently_taking_it():
    p = config(dict(key='Destination', anchors=['Project'], multiple=True))
    lines = [word('仓库代号', y=.22), word('P24', y=.28)]
    item = suggest(p, lines, '', diagnose=True)
    assert item.headers == (('Destination', '仓库代号'),) and not item.stem
    assert ('Destination', 'missing') in item.issues
    assert any(e.reason == 'unknown_header' and e.text == '仓库代号' for e in item.diagnostics[0][1])
    assert not suggest(p, lines, '', recheck=lambda _: [[word('仓库编号', y=.22), lines[1]]]).headers
    assert not suggest(p, [replace(lines[0], score=.6), lines[1]], '').headers
    assert not suggest(replace(p, headers=('仓库代号',)), lines, '').headers
    assert not suggest(p, lines, '', recheck=lambda _: [[word('Project', y=.22), lines[1]]]).headers


def test_configured_header_requires_layout_and_usable_values():
    p = config(rule('column', columnHeaders=['Count'], pattern=r'^D\d+$'))
    title, adjacent = word('Location', y=.2), word('Count', .7, .2)
    data = word('D34', y=.32)
    result = suggest(p, [title, adjacent, data], '')
    assert result.headers == (('Value', 'Location'),) and result.issues
    for lines in ([title, data], [title, adjacent], [title, adjacent, word('X', y=.32)],
                  [title, adjacent, word('Depot', .4, .2), data], [title, adjacent, data, word('Title', y=.45)]):
        assert not suggest(p, lines, '').headers
    assert not suggest(config(rule('inline', columnHeaders=['Count'])), [title, adjacent, data], '').headers


def test_field_roles_and_exclusions_are_local():
    a = dict(rule('inline', ['To'], fieldRole='entity', columnHeaders=['Contact']), key='Party')
    b = dict(rule('inline', ['No'], fieldRole='identifier'), key='Code')
    p, = parse_profiles([dict(name='Form', fields=[a, b], filenamePattern='{Party}_{Code}')])
    assert suggest(p, [word('To: Example Inc. Contact: Bob'), word('No: 00 17', y=.4)], '').stem == 'Example Inc._0017'
    lines = [word('BEGIN'), word('X', y=.37), word('Y', y=.44), word('END', y=.5), word('Z', y=.6)]
    a = dict(rule('region', [], startMarkers=['BEGIN'], endMarkers=['END'], excludeMarkers=['Y'], multiple=True), key='A')
    b = dict(a, key='B', excludeMarkers=['X'])
    p, = parse_profiles([dict(name='Form', fields=[a, b], filenamePattern='{A}-{B}',
                              regions=[dict(x=.1, y=.1, width=.4, height=.7)])])
    assert suggest(p, lines, '').stem == 'X-Y'


def test_region_requires_a_box_and_respects_boundaries():
    assert suggest(config(rule('region'), box=False), [word('Data')], '').review
    p = config(rule('region', multiple=True))
    assert suggest(p, [word('Inside'),word('Outside', .9)], '').stem == 'Inside'


def test_column_stops_at_configured_word_only_and_records_why():
    p = config(rule('column', multiple=True, columnHeaders=['Qty'], endMarkers=['Total'],
                    excludeMarkers=['ignore'], pattern='([A-Z][0-9])'))
    lines = [word('Title'),word('Qty',.54),word('T3',y=.35),word('22',.54,.35),
             word('ignore',y=.41),word('xxx',y=.48),word('Total',y=.55),word('C0',y=.61)]
    item = suggest(p, lines, '', diagnose=True)
    assert item.stem == 'T3'
    assert {'selected','header','neighbor','excluded','pattern','end'} <= {e.reason for e in item.diagnostics[0][1]}
    assert not suggest(p, lines, '').diagnostics


def test_only_fold_lines_in_the_same_measured_cell():
    grid = Grid(((.1,.2,.7),(.35,.2,.7),(.65,.2,.7)), tuple((y,.1,.65) for y in (.2,.32,.45,.58,.7)), 'test')
    lines = [word('Title',grid=grid),word('A',y=.36,grid=grid),word('B',y=.41,grid=grid),
             word('别列',.5,.41,grid=grid),word('C',y=.51,grid=grid)]
    assert suggest(config(rule('column', multiple=True, joinWrapped=True)), lines, '').stem == 'A B、C'
    assert suggest(config(rule('column', multiple=True)), lines, '').stem == 'A、B、C'


def test_continuation_requires_consecutive_pages_and_opt_in():
    first = [word('Title'),word('Ref',.56),word('Part A',y=.39)]
    second = [word('Part B',y=.32,page=2),word('RX',.56,.32,page=2)]
    for carry, value in ((False, 'Part A'), (True, 'Part A、Part B')):
        p = config(rule('column', multiple=True, continueTable=carry), pages='all')
        assert suggest(p, first+second, '').stem == value
        assert suggest(p, first+[replace(v,page=3) for v in second], '').stem == 'Part A'


@pytest.mark.parametrize('options', [dict(extractionMode='bad'),dict(fieldRole='bad'),dict(joinWrapped=1),
                                     dict(startMarkers='foo'),dict(extractionMode='below',continueTable=True)])
def test_invalid_modes_and_options_do_not_fall_back(options):
    with pytest.raises(ValueError):
        config(dict(rule('auto'), **options))


def test_native_grid_wrap_and_continuation(tmp_path):
    f = tmp_path/'cells.pdf'
    with pdf.open() as doc:
        for i in range(2):
            page = doc.new_page(width=600,height=800)
            for x in (75,300,470):
                page.draw_line((x,160),(x,440),width=.8)
            for y in (160,220,300,380,440):
                page.draw_line((75,y),(470,y),width=.8)
            if i == 0:
                page.insert_text((165,197),'Title')
                page.insert_text((362,197),'Ref')
                page.insert_text((84,245),'Left')
                page.insert_text((84,273),'aligned')
            else:
                page.insert_text((84,251),'Page 2')
            page.insert_text((320,251),'Wrong')
        doc.save(f)
    store=PdfStore()
    try:
        pages=store.load(str(f))
        profile = config(rule('column', multiple=True, joinWrapped=True, continueTable=True),pages='all')
        item,=recognize_groups(store,pages,[[0,1]],[profile],auto_rotate=False,diagnose=True)
        assert item.stem == 'Left aligned、Page 2' and not item.review
        assert {'grid','continued','joined'} <= {e.reason for e in item.diagnostics[0][1]}
    finally:
        store.close_except(set())


def test_scanned_grid_respects_local_segments_and_wrapped_cells():
    from PIL import Image, ImageDraw
    from app.ocr.naming_layout import raster_grid
    image = Image.new('L', (1000,1000), 255)
    draw = ImageDraw.Draw(image)
    for x in [100,350,650]:
        draw.line((x,200,x,700),fill=35,width=2)
    for y in [200,320,450,580,700]:
        draw.line((100,y,650,y),fill=35,width=2)
    g = raster_grid(image)
    assert not g.column(.22,.8)
    lines = [word('Title',grid=g),word('First',y=.36,grid=g),word('row',y=.41,grid=g),
             word('other',x=.53,y=.41,grid=g),word('Second',y=.54,grid=g)]
    result = suggest(config(rule('column', multiple=True, joinWrapped=True)), lines, '')
    assert result.stem == 'First row、Second'


def test_multiple_direct_columns_split_worker_calls_and_validate_counts(monkeypatch):
    from PIL import Image
    from types import SimpleNamespace
    from app.ocr import named_split as ns
    fields = [dict(rule('column', [key], multiple=True),key=key) for key in ['Task','Ref']]
    regions = [dict(fieldKey=f['key'], x=x, y=.18,width=.3,height=.5) for f,x in zip(fields,[.05,.47])]
    profile, = parse_profiles([dict(name='Record',fields=fields,regions=regions,filenamePattern='{Task}_{Ref}')])
    reader = ns._Reader(None,None,None,None)
    reader.engine=SimpleNamespace(field_reader=True,supports_raw=True)
    image=Image.new('L',(800,1200),255)
    prepared=reader._scan_input(image,1,[profile])
    calls=[]
    def scan(frame, size, number, *, fields):
        calls.append((frame is image,fields[0][2]))
        if fields[0][2] == ('Task',):
            return [word('Task'),word('Cut',y=.38),word('Fit',y=.44)]
        return [word('Ref',.62),word('003',.62,.38)]
    monkeypatch.setattr(reader,'scan',scan)
    assert reader._direct(prepared,[profile],'demo')
    assert calls == [(True,('Task',)),(False,('Ref',))]
    assert prepared.verified.stem == 'Cut、Fit_003' and not prepared.verified.review


@pytest.mark.parametrize('pages', ['1-2','all'])
def test_mixed_group_rechecks_only_the_affected_scan(monkeypatch, pages):
    from PIL import Image
    from types import SimpleNamespace
    from app.ocr import named_split as ns
    f = rule('column', multiple=True, continueTable=True)
    profile = config(f, pages=pages)
    reader = ns._Reader(None,None,None,None)
    reader.auto_rotate = False
    reader.diagnose = True
    image=Image.new('L',(900,1200),255)
    refs = [SimpleNamespace(source_path='demo.pdf', rotation=0) for _ in range(2)]
    original = [word('Title'),word('Alpha',y=.41)]
    prepared = ns._Scan(image)
    monkeypatch.setattr(reader,'prepare',lambda *args: prepared)
    monkeypatch.setattr(reader,'read',lambda _,n,*args: (profile, original if n==1 else
                                                        [word('Beta',page=2,y=.42,score=.6)]))
    calls=[]
    monkeypatch.setattr(ns,'_pixels',lambda *args:image)
    def scan(frame,size,number):
        calls.append(number)
        if size==image.size:
            return [word('Beta',page=2,y=.42)]
        return []
    monkeypatch.setattr(reader,'scan',scan)
    result = reader.group(refs,[0,1],[profile],lambda _:None,(profile,original))
    assert result.stem == 'Alpha、Beta' and not result.review
    assert set(calls)=={2}
    assert any(e.source=='full' and e.page==2 for e in result.diagnostics[0][1])


def test_legacy_rules_and_advanced_rules_round_trip(tmp_path):
    import json
    from app.ocr.naming import read_config
    from app.namingconfig import save_copy
    fields = [dict(key='Original',anchors=['To'],extension='untouched'),
              rule('column',joinWrapped=True,continueTable=True,startMarkers=['BEGIN'],excludeMarkers=['N/A'])]
    raw = dict(name='Original', fields=fields, pages='all', filenamePattern='{Value}')
    file = tmp_path/'rules.json'
    save_copy(file, [raw], True)
    data, single, parsed = read_config(file)
    assert single and data == [raw] and json.loads(file.read_text(encoding='utf8'))==raw
    a,b = parsed[0].fields
    assert a.legacy and not b.legacy and b.join_wrapped and b.continuation and b.exclude==('N/A',)


def test_library_move_copy_merge_restore_and_external_changes(tmp_path):
    from app import namingconfig as store
    from app.output import stamp
    from app.ocr.naming import read_config
    from PyQt6.QtCore import QSettings
    prefs = QSettings(str(tmp_path/'current.ini'), QSettings.Format.IniFormat)
    raw = dict(id='same',name='Form',keywords=['A'],fields=[rule('inline')],filenamePattern='{Value}')
    a=store.create_config('Left',[raw],True)
    b=store.create_config('Right',[dict(raw,keywords=['B'])],True)
    store.remember_config(prefs,a)
    merged=store.combine_configs([(a,stamp(a)),(b,stamp(b))],'Both')
    data,single,profiles=read_config(merged)
    assert not single and len(profiles)==2 and data[0]['id']!=data[1]['id']
    assert data[1]['name']=='Form (2)' and read_config(b)[0][0]['name']=='Form'
    with pytest.raises(FileExistsError):
        store.rename_config(a,'Right',stamp(a),prefs)
    a=store.rename_config(a,'After',stamp(a),prefs)
    assert store.current_config(prefs)==a
    expected=stamp(a)
    hidden=store.delete_config(a,expected,prefs)
    assert not store.current_config(prefs) and hidden not in map(str,store.saved_configs())
    assert store.restore_config(hidden)==a and read_config(a)[0]==[raw]
    from pathlib import Path
    saved=stamp(a)
    Path(a).write_text('[]',encoding='utf8')
    with pytest.raises(ValueError):
        store.delete_config(a,saved,prefs)
    for name in ('../escape', 'D:/outside', 'CON'):
        with pytest.raises(ValueError):
            store.rename_config(a,name,stamp(a),prefs)
    assert Path(a).read_text(encoding='utf8')=='[]'


def test_scalar_recheck_allows_same_cell_spacing_variance_and_rejects_real_conflicts():
    legacy = parse_profiles([dict(
        name='分析表', keywords=['分析表'], filenamePattern='{客户名称}',
        fields=[dict(key='客户名称', anchors=['客户'])],
        regions=[dict(fieldKey='客户名称', page=1, x=.08, y=.10, width=.26, height=.08)],
    )])[0]
    first = [Line('示例制造有限公司AB003', .10, .12, .28, .15, .72, 1, source='ocr')]
    crop = [Line('示例制造有限公司AB003', .101, .121, .281, .151, 1.0, 1, source='crop')]
    full_anchored = [
        Line('客户：', .04, .12, .09, .15, 1.0, 1, full_page=True, source='full'),
        Line('示例制造有限公司 AB003', .10, .12, .28, .15, 1.0, 1, full_page=True, source='full'),
    ]
    item = suggest(legacy, first, '', recheck=lambda _: [crop, full_anchored])
    assert dict(item.values)['客户名称'] == '示例制造有限公司 AB003' and not item.issues

    # Without an anchor on the full page, spacing alone still must not become a false conflict
    # or retain a stale low-score issue after high-confidence retries.
    full_unanchored = [full_anchored[1]]
    item = suggest(legacy, first, '', recheck=lambda _: [crop, full_unanchored])
    assert dict(item.values)['客户名称'] == '示例制造有限公司 AB003'
    assert item.issues == (('客户名称', 'position'),)

    # Real character differences or shifted positions remain conflicts.
    typo = [Line('示例制造有限公司AB008', .10, .12, .28, .15, 1.0, 1, full_page=True, source='full')]
    assert suggest(legacy, first, '', recheck=lambda _: [crop, typo]).issues == (('客户名称', 'conflict'),)
    moved = [Line('示例制造有限公司 AB003', .10, .165, .28, .175, 1.0, 1, full_page=True, source='full')]
    assert suggest(legacy, first, '', recheck=lambda _: [crop, moved]).issues == (('客户名称', 'conflict'),)

    # Explicit region mode: full-page spacing wins when available, and delimiter-sensitive
    # patterns require full-page context before resolving a split-boundary space.
    region = config(dict(rule('region', ()), key='客户名称'))
    low_full = [Line('示例制造有限公司 AB003', .18, .28, .42, .32, .72, 1, full_page=True, source='full')]
    hi_crop = [Line('示例制造有限公司AB003', .181, .281, .421, .321, 1.0, 1, source='crop')]
    resolved = suggest(region, low_full, '', recheck=lambda _: [hi_crop])
    assert dict(resolved.values)['客户名称'] == '示例制造有限公司 AB003' and not resolved.issues

    delimited = config(dict(rule('region', (), pattern=r'([^\s]+)'), key='型号'))
    low_spaced = [Line('BX-17 深色', .18, .28, .34, .32, .72, 1, source='ocr')]
    crop_joined = [Line('BX-17深色', .181, .281, .341, .321, 1.0, 1, source='crop')]
    assert suggest(delimited, low_spaced, '', recheck=lambda _: [crop_joined]).issues == (('型号', 'conflict'),)
    full_spaced = [Line('BX-17 深色', .18, .28, .34, .32, 1.0, 1, full_page=True, source='full')]
    full_joined = [Line('BX-17深色', .18, .28, .34, .32, 1.0, 1, full_page=True, source='full')]
    assert suggest(delimited, low_spaced, '', recheck=lambda _: [crop_joined, full_spaced]).stem == 'BX-17'
    assert suggest(delimited, low_spaced, '', recheck=lambda _: [crop_joined, full_joined]).stem == 'BX-17深色'

    # A crop retry that already passed every check and only waited for full-page spacing
    # arbitration resolves cleanly once full-page confirms the value at high confidence.
    anchored = parse_profiles([dict(
        name='分析表', keywords=['分析表'], filenamePattern='{客户名称}',
        fields=[dict(key='客户名称', anchors=['客户'], pattern=r'([^\s：:]{2,60})')],
        regions=[dict(fieldKey='客户名称', page=1, x=.02, y=.05, width=.38, height=.15)],
    )])[0]
    first_low = [
        Line('- 客户:', .05, .11, .09, .13, .83, 1, source='ocr'),
        Line('示例制造有限公司 AB003', .20, .11, .36, .13, .97, 1, source='ocr'),
    ]
    crop_ok = [
        Line('-客户:', .05, .11, .09, .13, .90, 1, source='crop'),
        Line('示例制造有限公司AB003', .20, .11, .36, .13, 1.0, 1, source='crop'),
    ]
    full_soft_label = [
        Line('- 客户:', .05, .11, .09, .13, .84, 1, full_page=True, source='full'),
        Line('示例制造有限公司 AB003', .20, .11, .36, .13, .99, 1, full_page=True, source='full'),
    ]
    arbitrated = suggest(anchored, first_low, '', recheck=lambda _: [crop_ok, full_soft_label])
    assert dict(arbitrated.values)['客户名称'] == '示例制造有限公司' and not arbitrated.issues
    # If full-page value confidence itself is low, still require review.
    full_weak_val = [
        Line('- 客户:', .05, .11, .09, .13, .84, 1, full_page=True, source='full'),
        Line('示例制造有限公司 AB003', .20, .11, .36, .13, .70, 1, full_page=True, source='full'),
    ]
    assert suggest(anchored, first_low, '', recheck=lambda _: [crop_ok, full_weak_val]).issues == (('客户名称', 'low'),)


def test_bulleted_labels_match_anchors_in_both_explicit_and_legacy_modes():
    explicit = config(dict(rule('inline', ('客户', 'Date')), key='客户名称'))
    for label in ('- 客户:', '-客户:', '• 客户：', '· 客户:'):
        item = suggest(explicit, [word(label, .15, .20), word('示例制造有限公司', .35, .20)], '')
        assert dict(item.values)['客户名称'] == '示例制造有限公司' and not item.issues
    inline_same = suggest(explicit, [word('- 客户:示例制造有限公司', .25, .20)], '')
    assert dict(inline_same.values)['客户名称'] == '示例制造有限公司' and not inline_same.issues
    # Negative values are never altered as bullets when they do not start with an anchor.
    numeric = config(dict(rule('inline', ('差额',)), key='差额', kind='number'))
    assert suggest(numeric, [word('差额:', .15, .20), word('-12.5', .35, .20)], '').stem == '-12.5'

    legacy = parse_profiles([dict(
        name='分析表', filenamePattern='{客户名称}',
        fields=[dict(key='客户名称', anchors=['客户'], pattern=r'([^\s：:]{2,60})')],
        regions=[dict(fieldKey='客户名称', page=1, x=.02, y=.05, width=.40, height=.20)],
    )])[0]
    for label in ('-客户:', '- 客户:', '• 客户:', '1. 客户:'):
        item = suggest(legacy, [word(label, .08, .12), word('示例制造有限公司 AB003', .28, .12)], '')
        assert dict(item.values)['客户名称'] == '示例制造有限公司' and not item.issues


def test_diagnostics_keeps_decision_events_past_outside_noise_and_marks_unconfirmed_candidates():
    legacy = parse_profiles([dict(
        name='分析表', keywords=['分析表'], filenamePattern='{客户名称}',
        fields=[dict(key='客户名称', anchors=['客户'])],
        regions=[dict(fieldKey='客户名称', page=1, x=.08, y=.10, width=.26, height=.08)],
    )])[0]
    noise = [Line(f'C{i}', .50, .25 + (i % 60) * .01, .56, .258 + (i % 60) * .01, 1.0, 1, source='ocr')
             for i in range(120)]
    first = noise + [Line('示例制造有限公司AB003', .10, .12, .28, .15, .72, 1, source='ocr')]
    crop = [Line('示例制造有限公司AB003', .101, .121, .281, .151, 1.0, 1, source='crop')]
    full = [
        Line('客户：', .04, .12, .09, .15, 1.0, 1, full_page=True, source='full'),
        Line('示例制造有限公司 AB003', .10, .12, .28, .15, 1.0, 1, full_page=True, source='full'),
    ]
    item = suggest(legacy, first, '', recheck=lambda _: [crop, full], diagnose=True)
    _, events, skipped = item.diagnostics[0]
    assert not item.issues and skipped >= 30
    assert sum(e.reason == 'outside' for e in events) == 90
    decision_reasons = [e.reason for e in events if e.reason != 'outside']
    assert decision_reasons == ['low', 'retry', 'ambiguous', 'retry', 'selected']

    # Even when a page has 120 outside cells and no candidate, no_value is still preserved.
    missing = suggest(legacy, noise, '', diagnose=True)
    _, missing_events, missing_skipped = missing.diagnostics[0]
    assert missing_skipped >= 30
    assert any(e.reason == 'no_value' for e in missing_events)


def test_focus_skips_unused_title_band_and_pack_keeps_landscape_resolution():
    from PIL import Image
    from app.ocr import named_split as ns

    unconditional, = parse_profiles([dict(
        name='无条件框选', filenamePattern='{日期}',
        fields=[dict(key='日期', kind='date', extractionMode='region', format='YYYYMMDD')],
        regions=[dict(fieldKey='日期', page=1, x=.75, y=.86, width=.20, height=.06)],
    )])
    image = Image.new('L', (1000, 1000), 255)
    image.paste(0, (300, 40, 700, 90))  # Top header band ink outside field region.
    focused = ns._focus(image, [unconditional], 1)
    assert focused.crop((300, 40, 700, 90)).getextrema() == (255, 255)

    keyed, = parse_profiles([dict(
        name='有关键词', keywords=['表头'], filenamePattern='{日期}',
        fields=[dict(key='日期', kind='date', extractionMode='region', format='YYYYMMDD')],
        regions=[dict(fieldKey='日期', page=1, x=.75, y=.86, width=.20, height=.06)],
    )])
    assert ns._focus(image, [keyed], 1).crop((300, 40, 700, 90)).getextrema() == (0, 0)

    # Landscape full-page packing keeps 1440px long side instead of crushing width to 980px.
    landscape = Image.new('L', (2400, 1600), 255)
    landscape.paste(0, (20, 20, 2380, 1580))
    packed, _, _ = ns._pack(landscape)
    assert packed.size == (1440, 960)


@pytest.mark.parametrize('pdf_turn, app_turn', [(0, 0), (90, 270), (180, 180), (270, 90)])
def test_region_clips_a_native_word_without_changing_labels(tmp_path, pdf_turn, app_turn):
    file = tmp_path / 'form.pdf'
    with pdf.open() as doc:
        page = doc.new_page(width=600, height=800)
        page.insert_text((70, 90), 'AccountNumber:000427', fontsize=15)
        page.insert_text((70, 116), 'Unrelated text', fontsize=15)
        area = page.search_for('000427')[0]
        page.set_rotation(pdf_turn)
        doc.save(file)
    profile = dict(name='Form', fields=[dict(key='ID', extractionMode='region', fieldRole='identifier', isolateRegion=True),
                                       dict(key='Other', extractionMode='inline', anchors=['AccountNumber'])],
                   regions=[dict(x=area.x0/600, y=area.y0/800, width=area.width/600, height=area.height/800,
                                 fieldKey='ID')], filenamePattern='{ID}-{Other}')
    store = PdfStore()
    try:
        refs = store.load(str(file))
        item, = recognize_groups(store, refs, [[0]], parse_profiles([profile]), manual_turns={0: app_turn})
        assert not item.issues
        assert item.stem == '000427-000427'
    finally:
        store.close_all()


def test_workflow_regions_keep_ocr_labels_out_without_changing_existing_extraction():
    profile, = parse_profiles([dict(name='Bill', filenamePattern='{ID}-{New}',
        fields=[dict(key='ID', extractionMode='inline', anchors=['Receipt']),
                dict(key='Old', extractionMode='region'),
                dict(key='New', extractionMode='region', isolateRegion=True)],
        regions=[dict(fieldKey=name, x=.1, y=.4, width=.6, height=.2) for name in ('Old', 'New')])])
    lines = [word('Receipt: 001', y=.2), word('Source: ACME', y=.5)]
    result = suggest(profile, lines, '', box_reads={1: [word('ACME', y=.5)]})
    assert dict(result.values) == {'ID': '001', 'Old': 'Source: ACME', 'New': 'ACME'}
    box, = profile.fields[-1].boxes(1)
    native = replace(lines[1], left=.05, clips={box: word('ACME', y=.5)})
    assert dict(suggest(profile, [lines[0], native], '').values) == dict(result.values)
    assert result.stem == '001-ACME'
    blank = suggest(profile, lines, '', box_reads={1: []})
    assert dict(blank.issues)['New'] == 'missing'
