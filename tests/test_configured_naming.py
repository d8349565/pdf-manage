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
