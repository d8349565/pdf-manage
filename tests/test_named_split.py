"""Locally constructed sheets, independent of installed OCR and personal configurations."""
import json
from pathlib import Path

import pymupdf as pdf
import pytest
from PyQt6.QtCore import QThreadPool, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from app.namedsplitui import NamingSettings, ReviewNames, open_named_split
from app.namingconfig import config_directory, current_config, saved_configs
from app.ocr.contracts import OCRLine
from app.ocr.named_split import recognize_groups, unique_stems
from app.ocr.naming import Line, load_profiles, match_profile, safe_stem, suggest
from app.output import OperationCancelled
from app.pdfio import PdfError, PdfStore
from app.pdfworker import write_pdf_groups
from app.storage import data_directory
from app.ui import MainWindow


def profile():
    return dict(name='入库单', keywords=['入库单'], pages='1', dpi=200, threshold=.75,
                filenamePattern='清单（{日期}）_{客户名称}_{产品名称}',
                fields=[
                    dict(key='客户名称', anchors=['客户：', '买方:'], pattern='([^:：]{2,45})'),
                    dict(key='日期', kind='date', anchors=['日期', '登记日期'], format='%Y%m%d',
                         pattern=r'(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)'),
                    dict(key='产品名称', anchors=['品名', '产品名称'], multiple=True, maxItems=3),
                ],
                regions=[dict(fieldKey='客户名称', page=1, x=0, y=0, width=.55, height=.4),
                         dict(fieldKey='日期', page=1, x=.56, y=0, width=.44, height=.3),
                         dict(fieldKey='产品名称', page=1, x=0, y=.24, width=.55, height=.62)],
                noiseMarkers=['建议总结'])


def save_config(tmp_path, *profiles):
    path = tmp_path / 'rules.json'
    path.write_text(json.dumps(profiles, ensure_ascii=False), encoding='utf-8-sig')
    return path


def line(text, x, y, score=1, page=1):
    return Line(text, x-.03, y-.01, x+.03, y+.01, score, page)


def sheet():
    result = [line('入库单', .5, .07), line('供应商:红星工厂', .12, .1),
              line('客户:', .08, .17), line('小春机械厂', .26, .168),
              line('截止日期:2024-06-01', .78, .1), line('登记日期:2024-2-29', .78, .16),
              line('打印时间:2024-03-04', .78, .24), line('序号', .05, .3),
              line('产品名称', .18, .3), line('规格型号', .4, .3)]
    for i, item in enumerate(('螺钉', '螺钉', '螺母', '弹簧', '夹具')):
        y = .34+i*.04
        result.extend([line(str(i), .05, y), line(item, .17, y), line('大号', .39, y)])
    return result


def test_table_column_and_role_priority_do_not_depend_on_ocr_order(tmp_path):
    p, = load_profiles(save_config(tmp_path, profile()))
    result = suggest(p, reversed(sheet()), '样例')
    assert result.stem == '清单（20240229）_小春机械厂_螺钉、螺母、弹簧'
    assert not result.review


def test_merged_sequence_heading_never_consumes_an_item_slot(tmp_path):
    p, = load_profiles(save_config(tmp_path, profile()))
    lines = [line('序号品名', .15, .3), line('甲件', .15, .38),
             line('乙件', .15, .45), line('丙件', .15, .52)]
    item = suggest(p, lines, 'example')
    assert item.stem.endswith('_甲件、乙件、丙件')
    assert '产品名称' in item.review


@pytest.mark.parametrize('key,heading,peer', [
    ('产品名称', '产品名称', '产品编码'), ('输出', '产品名称', '产品编码'),
    ('客户名称', '课程名称', '课程编号'), ('Title', 'Task', 'Ref'),
])
def test_detail_uses_configured_column_not_the_neighbor_heading(tmp_path, key, heading, peer):
    rule = dict(name='表格', filenamePattern='{'+key+'}',
                fields=[dict(key=key, anchors=[heading], multiple=True, maxItems=3)],
                regions=[dict(fieldKey=key, x=.05, y=.18, width=.35, height=.6)])
    p, = load_profiles(save_config(tmp_path, rule))
    header = [line(heading, .13, .31), line(peer, .30, .31)]
    cells = [line('甲项', .13, .36), line('A01', .30, .36),
             line('乙项', .13, .42), line('B02', .30, .42)]
    item = suggest(p, reversed(header+cells), '')
    assert item.stem == '甲项、乙项' and not item.review
    # The same layout, with only the configured column changed.
    rule['fields'][0]['anchors'] = [peer]
    other, = load_profiles(save_config(tmp_path, rule))
    item = suggest(other, header+cells, '')
    assert item.stem == 'A01、B02' and not item.review


def test_empty_and_competing_columns_cannot_supply_a_name(product_box):
    for lines in ([line('产品名称', .07, .30), line('产品编码', .17, .30)],
                  [line('产品编码', .10, .30)],
                  [line('产品编码', .10, .30), line('AX-72', .10, .38)],
                  [line('上方文字', .09, .26), line('产品名称', .09, .30)]):
        result = suggest(product_box, lines, '', recheck=lambda _: [[line(v.text, v.x, v.y) for v in lines]])
        assert not result.stem and result.review


@pytest.mark.parametrize('anchor,wrong', [('品名', '产品编码'), ('产品编码', '产品名称')])
def test_a_competing_column_cannot_replace_a_missing_target(tmp_path, anchor, wrong):
    rule = dict(name='示例', filenamePattern='{结果}',
                fields=[dict(key='结果', anchors=[anchor], multiple=True)],
                regions=[dict(fieldKey='结果', x=.05, y=.18, width=.35, height=.6)])
    p, = load_profiles(save_config(tmp_path, rule))
    def read():
        return [line(wrong, .18, .32), line('A', .18, .4), line('B', .18, .46)]
    item = suggest(p, read(), '', recheck=lambda _: [read()])
    assert not item.stem and item.review
    # Only the final, wider reading reveals the competing heading.
    item = suggest(p, read()[1:], '', recheck=lambda _: [read()[1:], read()])
    assert not item.stem and item.review


def test_excluded_peer_does_not_erase_the_target_heading(tmp_path):
    p, = load_profiles(save_config(tmp_path, dict(profile(), noiseMarkers=['产品编码'])))
    lines = [line('产品名称', .13, .31), line('产品编码', .30, .31),
             line('甲项', .13, .36), line('A01', .30, .36)]
    item = suggest(p, lines, '')
    assert dict(item.values)['产品名称'] == '甲项' and '产品名称' not in item.review


def test_exact_configured_header_wins_and_data_ending_with_an_anchor_is_kept(tmp_path):
    rule = dict(name='清单', filenamePattern='{明细}',
                fields=[dict(key='明细', anchors=['项目', '工作项目'], multiple=True)],
                regions=[dict(fieldKey='明细', x=.05, y=.18, width=.35, height=.6)])
    p, = load_profiles(save_config(tmp_path, rule))
    lines = [line('预算项目', .12, .3), line('工作项目', .30, .3),
             line('项目:旁列', .12, .35), line('保养项目', .30, .35)]
    result = suggest(p, lines, '')
    assert result.stem == '保养项目' and not result.review


def test_only_the_profile_defines_its_extra_headers_and_exclusions(tmp_path):
    rule = dict(name='样例', filenamePattern='{结果}',
                fields=[dict(key='结果', anchors=['项目'], multiple=True)],
                regions=[dict(fieldKey='结果', x=.05, y=.18, width=.35, height=.6)])
    data = [line('项目', .12, .3), line('组别', .27, .3), line('甲', .12, .36)]
    configured, plain = load_profiles(save_config(tmp_path, dict(rule, extraHeaders=['组别']), rule))
    assert suggest(configured, data, '').stem == '甲'
    assert suggest(plain, data, '').stem == '甲'
    p, = load_profiles(save_config(tmp_path, dict(rule, noiseMarkers=['跳过'], extraTitles=['分节'])))
    data = [line('项目', .12, .30), line('序号', .27, .30), line('甲', .12, .36),
            line('跳过此行', .12, .41), line('分节', .12, .45), line('乙', .12, .50),
            line('02', .27, .50)]
    item = suggest(p, data, '')
    assert item.stem == '甲' and not item.review
    data.insert(-2, line('项目', .12, .48))
    assert suggest(p, data, '').stem == '甲、乙'


def test_merged_heading_separates_preamble_even_with_no_literal_field_name(product_box):
    lines = [line('附页文字', .09, .25), line('序号品名', .09, .30),
             line('甲', .09, .35), line('乙', .09, .40), line('丙', .09, .45)]
    item = suggest(product_box, lines, '')
    assert item.stem == '甲、乙、丙' and item.review
    lines[1] = line('产品名称及规格', .09, .30)
    lines.append(line('数量', .18, .30))
    item = suggest(product_box, lines, '')
    assert item.stem == '甲、乙、丙' and not item.review


@pytest.mark.parametrize('heading,left,right', [
    ('序号品名', '1', '甲'), ('产品名称产品编码', '甲', 'A01'), ('产品编码产品名称', 'A01', '甲'),
])
def test_merged_headings_never_turn_into_values(product_box, heading, left, right):
    lines = [Line(heading, .03, .29, .19, .31), line(left, .06, .36), line(right, .16, .36)]
    result = suggest(product_box, lines, '')
    assert result.stem == '甲' and result.review


def test_preamble_cannot_be_confirmed_as_a_cell_even_before_regex(product_box):
    def read():
        return [line('大家好!请阅读以下内容,谢谢。', .10, .26)]
    item = suggest(product_box, read(), '', recheck=lambda _: [read(), read()])
    assert not item.stem and item.review


def test_recheck_locating_the_column_supersedes_text_above_it_but_not_conflicting_cells(product_box):
    introduction = line('上方文字', .09, .26)
    full = [introduction, line('品名', .09, .30), line('甲', .09, .35), line('乙', .09, .40)]
    for first in ([introduction], [introduction, line('甲', .09, .35)]):
        item = suggest(product_box, first, '', recheck=lambda _: [full])
        assert item.stem == '甲、乙' and not item.review
    initial = [line('丙', .09, .35), line('乙', .09, .40)]
    item = suggest(product_box, initial, '', recheck=lambda _: [full])
    assert item.issues == (('产品名称', 'conflict'),)


@pytest.mark.parametrize('prefix', ['1.客户：', '（一）买方:', ''])
@pytest.mark.parametrize('price_x', [.05, .35])
def test_analysis_form_keeps_pricing_headers_out_of_the_product_column(tmp_path, prefix, price_x):
    rule = profile()
    rule['fields'][0]['pattern'] = r'([^\s：:]{2,60})'
    p, = load_profiles(save_config(tmp_path, rule))
    lines = [line(prefix+'示例制造有限公司', .19, .12), line('日期:2026-03-18', .79, .1),
             line('折扣', price_x, .3), line('产品名称', .18, .3),
             line('甲零件', .18, .4), line('乙零件', .18, .5), line('丙零件', .18, .6)]
    item = suggest(p, lines, 'example')
    assert item.stem == '清单（20260318）_示例制造有限公司_甲零件、乙零件、丙零件'
    assert not item.review


@pytest.fixture
def product_box(tmp_path):
    rule = profile()
    rule['fields'] = [dict(rule['fields'][2], pattern=r'([^\s,:，：;；|]+)')]
    rule['regions'] = [dict(rule['regions'][2], x=.01, width=.21, height=.64)]
    rule['filenamePattern'] = '{产品名称}'
    return load_profiles(save_config(tmp_path, rule))[0]


@pytest.mark.parametrize('peer', ['返利金', '单价(元', '其他费'])
def test_partial_neighbor_heading_is_not_a_product_value(product_box, peer):
    lines = [line('产品名称', .09, .30), line(peer, .207, .30),
             line('KT-50', .09, .35), line('蓝色面漆', .10, .39),
             line('合计', .19, .82), line('除有注明，均按每件计价', .13, .86)]
    item = suggest(product_box, reversed(lines), 'sample')
    assert item.stem == 'KT-50、蓝色面漆' and not item.review


def test_empty_product_column_does_not_use_a_clipped_heading(product_box):
    lines = [line('产品名称', .09, .30), line('返利金', .207, .30), line('合计', .09, .82)]
    item = suggest(product_box, lines, 'sample')
    assert not dict(item.values)['产品名称'] and item.review
    explicit = [line('品名:', .12, .3), line('密封圈', .207, .3)]
    assert suggest(product_box, explicit, 'sample').stem == '密封圈'


def test_product_subtotal_does_not_hide_another_table_or_a_new_explicit_label(product_box):
    lines = [line('合计', .09, .34), line('产品名称:拉手', .11, .40)]
    assert suggest(product_box, lines, 'sample').stem == '拉手'
    lines = [line('产品品名', .09, .30), line('垫圈', .09, .35), line('小计', .09, .41),
             line('产品名称', .09, .47), line('压板', .09, .52)]
    assert suggest(product_box, lines, 'sample').stem == '垫圈、压板'


def test_product_table_does_not_consume_terms_or_restart_after_total(product_box):
    lines = [line('产品名称', .09, .30), line('云杉绿', .09, .35),
             line('除另有说明，报价含税', .14, .86)]
    assert suggest(product_box, lines, 'sample').stem == '云杉绿'
    lines = [line('云杉绿', .09, .35), line('合计', .09, .82),
             line('额外费用另计', .11, .86)]
    item = suggest(product_box, lines, 'sample')
    assert dict(item.values)['产品名称'] == '云杉绿'
    assert item.issues == (('产品名称', 'position'),)
    lines += [line('产品名称', .09, .31)]
    assert suggest(product_box, lines, 'sample').stem == '云杉绿'


def test_product_inline_label_and_multiple_tables_still_work(product_box):
    inline = [line('品名:', .06, .29), line('密封圈', .16, .29), line('附加项目', .06, .4)]
    assert suggest(product_box, inline, 'sample').stem == '密封圈'
    plain = [line('品名', .06, .29), line('密封圈', .16, .29), line('第二批', .06, .34)]
    assert suggest(product_box, plain, 'sample').stem == '密封圈'
    tables = [line('品名', .09, .3), line('支架', .09, .4), line('小计', .09, .5),
              line('品名', .09, .6), line('垫圈', .09, .7)]
    assert suggest(product_box, tables, 'sample').stem == '支架、垫圈'


def test_missing_header_prefers_complete_cells_but_still_requires_review(product_box):
    cells = [line('相邻列', .21, .30), line('蓝色面漆', .09, .35),
             line('除有注明，另行计费', .12, .86)]
    item = suggest(product_box, cells, 'sample')
    assert dict(item.values)['产品名称'] == '蓝色面漆'
    assert item.issues == (('产品名称', 'position'),)
    only_edge = suggest(product_box, cells[:1], 'sample')
    assert only_edge.issues == (('产品名称', 'position'),)
    # A long name aligned with the main column can legitimately cross the box.
    cells.insert(2, Line('耐磨防护涂料', .06, .38, .25, .40))
    assert dict(suggest(product_box, cells, 'sample').values)['产品名称'] == '蓝色面漆、耐磨防护涂料'


def test_product_recheck_distinguishes_unlocated_text_from_a_real_conflict(product_box):
    first = [line('产品名称', .09, .3, .73), line('AB-42', .09, .4)]
    weak = [line('其他费', .20, .30), line('除有注明，均按每件计价', .1, .86)]
    valid = [line('产品名称', .09, .3), line('AB-42', .09, .4)]
    item = suggest(product_box, first, 'sample', recheck=lambda _: [weak, valid])
    assert item.stem == 'AB-42' and not item.review
    different = [line('产品名称', .09, .3), line('AB-43', .09, .4)]
    item = suggest(product_box, first, 'sample', recheck=lambda _: [different, valid])
    assert item.issues == (('产品名称', 'conflict'),)
    assert suggest(product_box, first, 'sample', recheck=lambda _: [weak]).review


@pytest.mark.parametrize('text,expected', [('AB-42', 'AB-42'), ('AB-42,样品', 'AB-42'), ('垫片', '垫片')])
def test_bound_product_box_can_confirm_the_same_cell_without_a_heading(product_box, text, expected):
    first = [line(text, .09, .36), line('合计', .09, .80)]
    crop = [line(text, .091, .362, .98)]
    full = [line(text, .09, .361, .97), line('除有注明，另行计费', .1, .86)]
    assert suggest(product_box, first, 'sample').review
    result = suggest(product_box, first, 'sample', recheck=lambda _: [crop, full])
    assert result.stem == expected and not result.issues


def test_product_box_confirmation_preserves_order_and_rejects_mismatches(product_box):
    first = [line('垫片', .09, .35), line('AB-42', .09, .40)]
    crop = [line('AB-42', .09, .401), line('垫片', .09, .351)]
    full = [line('垫片', .09, .35), line('AB-42', .09, .40)]
    item = suggest(product_box, first, 'sample', recheck=lambda _: [crop, full])
    assert item.stem == '垫片、AB-42' and not item.review
    for bad in ([line('垫片', .09, .35), line('AB-43', .09, .40)],
                [line('垫片', .09, .35)], [line('垫片', .09, .35), line('AB-42', .09, .40, .67)]):
        assert suggest(product_box, first, 'sample', recheck=lambda _: [crop, bad]).review


def test_repeated_ocr_must_confirm_the_product_location_not_just_the_text(product_box):
    first = [line('AB-42', .09, .36)]
    for retry in (first, [line('AB-42', .09, .7)], [line('AB-42', .185, .36)],
                  [line('AB-42', .3, .36)], [line('AB-42', .09, .36, .76)],
                  [line('规格型号', .09, .30), line('AB-42', .09, .36)]):
        assert suggest(product_box, first, 'sample', recheck=lambda _: [retry, retry]).review
    for label in ('规格型号', '型号', '规格'):
        def model_column():
            return [line(label, .09, .30), line('AB-42', .09, .36)]
        assert suggest(product_box, model_column(), 'sample',
                       recheck=lambda _: [model_column(), model_column()]).review


def test_unbound_area_is_not_proof_of_a_product_column(tmp_path):
    rule = profile()
    rule['fields'] = [rule['fields'][2]]
    rule['filenamePattern'] = '{产品名称}'
    rule['regions'] = [dict(page=1, x=.01, y=.24, width=.21, height=.64)]
    p, = load_profiles(save_config(tmp_path, rule))
    read = lambda: [line('垫片', .09, .36)]
    assert suggest(p, read(), 'sample', recheck=lambda _: [read(), read()]).review


def test_dense_rows_use_their_centers_even_if_ocr_boxes_overlap(product_box):
    def read(dy):
        return [line('材质甲(浅色)', .09, .34+dy), line('材质乙(深色)', .10, .356+dy)]
    result = suggest(product_box, read(0), '', recheck=lambda _: [read(.001), read(-.001)])
    assert result.stem == '材质甲(浅色)、材质乙(深色)' and not result.review
    # Two cells on the same baseline must not be misread as two item rows.
    side_by_side = [line('甲', .07, .34), line('乙', .10, .343)]
    assert suggest(product_box, side_by_side, '', recheck=lambda _: [list(side_by_side)]).review


@pytest.mark.parametrize('reverse', [False, True])
def test_column_compares_original_cells_before_regex_and_joining(product_box, reverse):
    def read(first, second):
        return [line(first, .09, .36), line(second, .09, .40)]
    a = read('ZX-71 陶瓷件', '卡扣(深色)')
    b = read('ZX-71陶瓷件', '卡扣 (深色)')
    if reverse:
        a, b = b, a
    item = suggest(product_box, a, '', recheck=lambda _: [b, read('ZX-71陶瓷件', '卡扣(深色)')])
    assert item.stem == 'ZX-71陶瓷件、卡扣(深色)' and not item.review
    # The opposite boundary can also be real. Resolve each physical row separately.
    item = suggest(product_box, a, '', recheck=lambda _: [b, read('ZX-71 陶瓷件', '卡扣(深色)')])
    assert item.stem == 'ZX-71、卡扣(深色)' and not item.review
    assert suggest(product_box, a, '', recheck=lambda _: [b]).review
    assert suggest(product_box, a, '', recheck=lambda _: [b, b]).review
    for different in ('ZX-72陶瓷件', 'ZX-71塑料件', 'ZX71陶瓷件'):
        other = read(different, '卡扣(深色)')
        item = suggest(product_box, a, '', recheck=lambda _: [b, other])
        assert item.issues == (('产品名称', 'conflict'),)


def test_configured_detail_column_starts_below_its_heading(tmp_path):
    rule = dict(name='出库清单', filenamePattern='{物料名称}',
                fields=[dict(key='物料名称', anchors=['物料名称'], multiple=True, maxItems=2, separator=' + ')],
                regions=[dict(fieldKey='物料名称', x=.2, y=.14, width=.3, height=.65)])
    p, = load_profiles(save_config(tmp_path, rule))

    def read():
        return [line('1、按件计量', .28, .16), line('2、发货须知', .28, .20),
                line('物料型号', .35, .26), line('支撑杆', .27, .30),
                line('连接套', .27, .34), line('垫圈', .27, .38)]

    item = suggest(p, read(), '', recheck=lambda _: [read(), read()])
    assert item.stem == '支撑杆 + 连接套' and not item.review


@pytest.mark.parametrize('multiple,limit,expected,conflict', [
    (False, 3, '门框', True), (True, 1, '门框', False), (True, 2, '门框 + 把手', False),
    (True, 3, '门框 + 把手 + 玻璃', False),
])
def test_multi_value_cap_is_not_a_single_value_conflict(tmp_path, multiple, limit, expected, conflict):
    rule = dict(name='清单', filenamePattern='{配件}',
                fields=[dict(key='配件', anchors=['配件'], multiple=multiple, maxItems=limit, separator=' + ')],
                regions=[dict(fieldKey='配件', x=.2, y=.14, width=.3, height=.65)])
    p, = load_profiles(save_config(tmp_path, rule))
    values = [line('配件:'+v, .33, .27+.04*i) for i, v in enumerate(['门框','门框','把手','玻璃'])]
    item = suggest(p, values, 'sample')
    assert item.stem == expected and bool(item.review) == conflict


@pytest.mark.parametrize('full_text,expected', [
    ('BX-17 深色', 'BX-17'), ('BX-17深色', 'BX-17深色'), ('BX-12深色', None),
])
def test_full_page_preserves_delimiters_only_for_the_same_ocr_characters(
        product_box, full_text, expected, monkeypatch):
    from PIL import Image
    from app.ocr import named_split

    reader = named_split._Reader(None, None, None, None)
    prepared = named_split._Scan(Image.new('L', (1000, 1000), 255))

    def scan(png, size, number):
        if size == (1000, 1000):
            return [line('入库单', .4, .08), line(full_text, .09, .36)]
        # The independent crop has origin (0, 220) in the original page.
        return [Line('BX-17深色', 60/size[0], 130/size[1], 120/size[0], 150/size[1], .99)]

    monkeypatch.setattr(reader, 'scan', scan)
    retry = reader._rechecks(prepared, [product_box], product_box)
    item = suggest(product_box, [line('BX-17深色', .09, .36)], '', recheck=retry)
    if expected:
        assert item.stem == expected and not item.review
    else:
        assert item.issues == (('产品名称', 'conflict'),)


@pytest.mark.parametrize('key,anchor,x,y,values', [
    ('零件编码', '零件号', .55, .18, ('PZ-173', 'BZ-300')),
    ('项目名称', '项目', .32, .44, ('设备调试', '日常维护')),
    ('工作内容', '任务', .13, .29, ('运费测算', '交货计划')),
    ('Parts', 'Part No.', .11, .52, ('K67', 'R/02')),
])
def test_column_confirmation_uses_bound_rules_not_specific_names(tmp_path, key, anchor, x, y, values):
    rule = dict(name='清单', fields=[dict(key=key, anchors=[anchor], multiple=True)],
                regions=[dict(fieldKey=key, x=x, y=y, width=.32, height=.35)],
                extraHeaders=['Other column'], filenamePattern='{'+key+'}')
    p, = load_profiles(save_config(tmp_path, rule))

    def read(offset=0):
        return [line(text, x+.09+offset, y+.1+i*.07) for i, text in enumerate(values)]

    item = suggest(p, read(), 'doc', recheck=lambda _: [read(.001), read(-.002)])
    assert dict(item.values)[key] == '、'.join(values) and not item.issues
    assert item.stem == safe_stem('、'.join(values))
    different = [line('X72', x+.09, y+.1), read()[1]]
    assert suggest(p, read(), 'doc', recheck=lambda _: [read(.001), different]).issues == ((key, 'conflict'),)
    for wrong in ([line('Other column', x+.09, y+.04), *read()],
                  [read()[0], line(values[1], x+.24, y+.17)],
                  [read()[0], line(values[1], x+.24, y+.10)]):
        assert suggest(p, read(), 'doc', recheck=lambda _: [read(.001), wrong]).review


def test_region_confirmation_does_not_trust_competing_names_or_a_supplier(tmp_path):
    p, = load_profiles(save_config(tmp_path, profile()))
    data = [v for v in sheet() if v.y > .2 or '日期' in v.text]
    one = line('示例商贸有限公司', .18, .12)
    other = line('另一家商贸有限公司', .19, .18)
    assert '客户名称' in suggest(p, data+[one, other], '').review
    supplier = suggest(p, data+[line('供方：', .15, .09), one], '')
    assert '客户名称' in supplier.review
    assert one.text not in supplier.stem


def test_field_retry_repairs_only_the_bad_values_and_keeps_conflicts_flagged(tmp_path):
    p, = load_profiles(save_config(tmp_path, profile()))
    data = [v for v in sheet() if '日期' not in v.text and '打印' not in v.text]
    calls = []
    def retry(field):
        calls.append(field.key)
        yield [line('日期:2024-02-29', .78, .15)]
    assert suggest(p, data, 'x', recheck=retry).stem == '清单（20240229）_小春机械厂_螺钉、螺母、弹簧'
    assert calls == ['日期']
    item = suggest(p, data + [line('日期:2024-03-09', .78, .15, .6)], 'x', recheck=retry)
    assert item.review == '日期'
    assert ('日期', 'conflict') in item.issues
    invalid = suggest(p, data+[line('日期:2024-02-30', .78, .15)], 'x')
    assert ('日期', 'missing') in invalid.issues


def test_header_above_box_sets_column_but_low_score_requires_review(tmp_path):
    p, = load_profiles(save_config(tmp_path, profile()))
    lines = [v for v in sheet() if v.text not in ('序号', '规格型号', '产品名称')]
    lines += [line('序号', .05, .23), line('产品名称', .18, .23, .55), line('规格型号', .4, .23)]
    result = suggest(p, lines, '样例')
    assert result.stem.endswith('螺钉、螺母、弹簧')
    assert result.review == '产品名称'


def test_hard_regions_calendar_confidence_and_ambiguous_titles(tmp_path):
    p, q = load_profiles(save_config(tmp_path, profile(), dict(profile(), name='其他', keywords=['出库单'])))
    text = [line('入库单', .5, .1, .5)]
    assert match_profile([p, q], text) is None
    assert match_profile([p, q], sheet()+[line('出库单', .4, .09)]) is None
    assert match_profile([p, q], sheet()) == p
    changed = [v for v in sheet() if not v.text.startswith('登记日期')]
    changed += [line('日期:2023-02-29', .83, .18), line('日期:2024-01-18', .35, .18),
                line('日期:2024-02-20', .8, .05, page=2)]
    assert suggest(p, changed, '').review == '日期'
    changed += [line('日期:2024-3-10', .78, .18, .6)]
    assert suggest(p, changed, '').review == '日期'


@pytest.mark.parametrize('text,expected', [
    ('打印时间：2025/04/17', '20250417'), ('打印时间: 2026/3/8 15:30:00', '20260308'),
    ('2026-03-1 14:20', '20260301'), ('打印日期：2024年2月29日', '20240229')])
def test_boxed_footer_print_date_is_a_fallback_and_time_cannot_change_the_day(tmp_path, text, expected):
    rule = profile()
    rule['regions'][1].update(y=.88, height=.12)
    p, = load_profiles(save_config(tmp_path, rule))
    lines = sheet() + [line(text, .87, .95)]
    item = suggest(p, lines, '')
    assert expected in item.stem and not item.review
    assert '20241125' in suggest(p, lines+[line('登记日期:2024-11-25', .82, .90)], '').stem
    assert suggest(p, sheet()+[line('截止日期:2025-02-10', .81, .91)], '').review == '日期'
    rule['regions'].pop(1)
    unscoped, = load_profiles(save_config(tmp_path, rule))
    assert '日期' in suggest(unscoped, [line('打印时间：2025/04/17', .88, .95)], '').review.split('、')


def test_invalid_json_and_rules_never_silently_change_the_template(tmp_path):
    for invalid in (dict(profile(), filenamePattern='{未知}'), dict(profile(), dpi=1),
                    dict(profile(), regions=[dict(x=.9, y=0, width=.2, height=.5)]),
                    dict(profile(), fields=[dict(key='字段', pattern='(')])):
        with pytest.raises(ValueError):
            load_profiles(save_config(tmp_path, invalid))


def test_names_are_windows_safe_and_duplicates_do_not_overwrite():
    assert safe_stem('../COM1.pdf') == '_COM1'
    assert safe_stem('NUL.txt') == '_NUL.txt'
    assert safe_stem('资料:一/二?') == '资料_一_二_'
    assert len(safe_stem('🎵'*200)) == 70
    assert unique_stems(['a', 'A (2)', 'A', 'a.pdf']) == ['a', 'A (2)', 'A (3)', 'a (4)']


def _native_source(tmp_path):
    path = tmp_path / 'mixed.pdf'
    with pdf.open() as doc:
        for title in ['SHEET', 'FORM', 'SHEET']:
            page = doc.new_page(width=400, height=550)
            page.insert_text((40, 50), title)
            page.insert_text((40, 120), 'Ref:ZX-1')
            page.insert_text((40, 300), f'page-{page.number}')
            page.set_rotation(90)
        doc.save(path)
    return path


def _native_rules(tmp_path):
    def rule(name):
        return dict(name=name, keywords=[name], filenamePattern=name+'_{编号}',
                    fields=[dict(key='编号', anchors=['Ref:'], pattern=r'(ZX-\d+)')],
                    regions=[dict(fieldKey='编号', page=1, x=0, y=.1, width=.5, height=.2)])
    return save_config(tmp_path, rule('FORM'), rule('SHEET'))


def test_scan_follows_both_rotations_and_reuses_one_ocr_process(tmp_path, monkeypatch):
    from app.ocr import engine, model_manager
    source = tmp_path / 'scan.pdf'
    with pdf.open() as doc:
        page = doc.new_page(width=400, height=550)
        for rect in ((30, 20, 99, 45), (30, 95, 120, 113)):
            page.draw_rect(rect, fill=(0, 0, 0))
        page.set_rotation(90)
        doc.save(source)
    events = []
    class LocalOCR:
        def __init__(self, *args):
            events.append('start')

        def recognize(self, path, index, **kwargs):
            from PIL import Image
            with Image.open(path) as image:
                w, h = image.size
            events.append('page')
            return [OCRLine(text, (w*.2, h*y, w*.6, h*y+10), (), .96, index)
                    for text, y in [('SHEET', .18), ('Ref:ZX-1', .8)]]

        def close(self):
            events.append('close')

    monkeypatch.setattr(engine, 'OCREngine', LocalOCR)
    monkeypatch.setattr(model_manager, 'validate_runtime', lambda *a, **k: (tmp_path, {}))
    store = PdfStore()
    pages = [store.load(str(source))[0].rotated(270)]
    result = recognize_groups(store, pages, [[0], [0]], load_profiles(_native_rules(tmp_path)))
    assert [r.stem for r in result] == ['SHEET_ZX-1'] * 2
    assert events == ['start', 'page', 'page', 'close']
    store.close_except(set())


def test_direct_reader_auto_selects_each_group_and_retries_untrusted_fields(tmp_path, monkeypatch):
    from PIL import Image
    from app.ocr import engine, model_manager, service
    from app.ocr.contracts import OCRError
    source = tmp_path / 'raster.pdf'
    with pdf.open() as doc:
        for i in range(7):
            doc.new_page(width=400, height=550).draw_rect((30, 30, 120, 80), fill=(0, 0, 0))
        doc.save(source)
    store = PdfStore()
    pages = store.load(str(source))
    events = []
    headings = ['FORM', 'SHEET', 'FORM', 'SHEET', 'FORM', 'SHEET', 'FORM']

    class Reader:
        field_reader = True

        def __init__(self, *args):
            self.index = -1

        def recognize(self, path, index, *, word_boxes, fields=None):
            assert not word_boxes
            with Image.open(path) as image:
                w, h = image.size

            def item(text, y, score=.99):
                return OCRLine(text, (w*.1, h*y, w*.22, h*(y+.02)), (), score, index)

            if fields == []:
                self.index += 1
                events.append('title')
                if self.index == 3:
                    return [item('FORM', .04), item('SHEET', .06)]
                return [item(headings[self.index], .04, .75 if self.index == 4 else .999)]
            if fields is None:
                events.append(self.index)
                return [item(headings[self.index], .04), item('Ref:ZX-7', .19)]
            events.append('boxes')
            assert fields[0][0][0] == (0 if headings[self.index] == 'FORM' else .05)
            if self.index == 5:
                raise OCRError('Unreadable crop')
            if self.index == 6:
                return [item('Ref:ZX-8', .8)]
            return [item('Ref:ZX-1', .19, .72 if self.index == 2 else .99)]

        def close(self):
            pass

    path = _native_rules(tmp_path)
    rules = json.loads(path.read_text(encoding='utf-8-sig'))
    rules[1]['regions'][0]['x'] = .05
    profiles = load_profiles(save_config(tmp_path, *reversed(rules)))
    monkeypatch.setattr(engine, 'OCREngine', Reader)
    monkeypatch.setattr(model_manager, 'validate_runtime', lambda *a, **k: (tmp_path, {}))
    monkeypatch.setattr(service, '_can_parallelize', lambda: False)
    items = recognize_groups(store, pages, [[i] for i in range(7)], profiles)
    assert [i.profile for i in items] == headings
    assert [i.stem for i in items] == [f'{t}_ZX-{1 if n < 2 else 7}' for n, t in enumerate(headings)]
    assert events.count('title') == 7 and events.count('boxes') == 5
    # The fallback may retry a second time on the uncropped page.
    assert {v for v in events if isinstance(v, int)} == {2, 3, 4, 5, 6}
    store.close_except(set())


def test_boxed_table_fails_closed_on_gaps_or_disagreeing_recognition():
    from types import SimpleNamespace

    np = pytest.importorskip('numpy')
    pytest.importorskip('rapidocr')
    from app.ocr import field_reader

    ink = np.zeros((360, 600), dtype='uint8')
    for x in (40, 180, 320):
        ink[50:291, x:x+2] = 255
    for y in (50, 110, 170, 230, 290):
        ink[y:y+2, 40:322] = 255
    for y in (65, 125, 185, 245):
        ink[y:y+25, 65:145] = 255
    image = 255-ink
    fields = [((.04, .1, .52, .85), 3, ['品名'])]

    def run(last):
        predictions = iter([['品名'], ['甲件', '乙件', '丙件'], ['品名', '甲件', '乙件', last]])
        def recognize(request):
            labels = next(predictions)
            assert len(request.img) == len(labels)
            return SimpleNamespace(txts=labels, scores=[.999]*len(labels))
        return field_reader._fields(SimpleNamespace(text_rec=recognize), image, ink, fields)

    assert [r[1] for r in run('丙件')] == ['品名', '甲件', '乙件', '丙件']
    assert run('丁件') == []
    ink[185:210, 65:145] = 0
    assert run('丙件') == []


@pytest.mark.parametrize('groups, names', [
    ([[0, 1, 2, 3]], ['SHEET_ZX-1']),
    ([[0, 1], [2, 3]], ['SHEET_ZX-1', 'FORM_ZX-3']),
    ([[2, 0, 3], [1]], ['FORM_ZX-3', 'SHEET_ZX-2']),
])
def test_native_names_use_upright_boxes_and_turn_every_page(tmp_path, groups, names):
    source = tmp_path / 'rotated.pdf'
    with pdf.open() as doc:
        for n, angle in enumerate((90, 180, 270, 0)):
            page = doc.new_page(width=400, height=550)
            page.insert_text((40, 50), 'SHEET' if n < 2 else 'FORM')
            page.insert_text((40, 120), f'Ref:ZX-{n+1}')
            page.set_rotation(angle)
        doc.save(source)
    store = PdfStore()
    pages = store.load(str(source))
    rules = load_profiles(_native_rules(tmp_path))
    try:
        items = recognize_groups(store, pages, groups, rules)
        assert [item.stem for item in items] == names
        assert dict(pair for item in items for pair in item.turns) == {0: 270, 1: 180, 2: 90, 3: 0}
        assert not any(item.review for item in items)
        locked, = recognize_groups(store, pages, [[0, 1, 2]], rules, manual_turns={1: 0, 2: 180})
        assert dict(locked.turns) == {0: 270, 1: 0, 2: 180}
        off, = recognize_groups(store, pages, [[3, 0, 2]], rules, auto_rotate=False)
        assert not off.turns and not off.orientation_independent
    finally:
        store.close_all()


def test_group_relative_pages_and_cancel(tmp_path):
    p = dict(name='form', keywords=['SHEET'], filenamePattern='{原文件名}_{页号}',
             pages='2', fields=[dict(key='页号', kind='number', anchors=['page-'], format='2')])
    profiles = load_profiles(save_config(tmp_path, p))
    store = PdfStore()
    pages = [r.rotated(-90) for r in store.load(str(_native_source(tmp_path)))]
    result = recognize_groups(store, pages, [[0, 1], [2, 0]], profiles)
    assert [r.stem for r in result] == ['mixed_1.00', 'mixed_0.00']
    with pytest.raises(OperationCancelled):
        recognize_groups(store, pages, [[0]], profiles, cancel=lambda: True)
    store.close_except(set())


def test_parallel_names_stay_in_group_order_and_never_start_ocr_for_text(tmp_path, monkeypatch):
    from app.ocr import service, model_manager
    monkeypatch.setattr(service, '_can_parallelize', lambda: True)
    monkeypatch.setattr(model_manager, 'validate_runtime', lambda *a, **k: pytest.fail('text only'))
    store = PdfStore()
    pages = [r.rotated(270) for r in store.load(str(_native_source(tmp_path)))]
    groups = [[i] for i in [1, 0, 2, 0, 1, 2, 1, 2, 1, 1]]
    ticks = []
    results = recognize_groups(store, pages, groups, load_profiles(_native_rules(tmp_path)),
                               lambda n, *_: ticks.append(n))
    assert [r.profile for r in results] == ['FORM' if g == [1] else 'SHEET' for g in groups]
    assert ticks == sorted(ticks) and ticks[-1] == len(groups)
    store.close_except(set())


def test_prefetched_scans_keep_their_own_pixels_and_order(tmp_path, monkeypatch):
    from PIL import Image
    from app.ocr import engine, model_manager, service
    source = tmp_path / 'pages.pdf'
    with pdf.open() as doc:
        for shade in (20, 40, 60, 80, 100, 120):
            page = doc.new_page(width=240, height=320)
            page.draw_rect(page.rect, fill=(shade/255,), color=None)
        doc.save(source)
    store = PdfStore()
    pages = store.load(str(source))
    visits = []

    class Reader:
        def __init__(self, directory, cancel):
            self.path = None

        def recognize(self, path, index, **kwargs):
            with Image.open(path) as image:
                shade = round(image.getpixel((image.width//2, image.height//2))/20)
            self.path = path
            return [OCRLine(f'ID:{shade}', (10, 10, 50, 30), (), .97, index)]

        def close(self):
            visits.append(self.path)

    monkeypatch.setattr(service, '_can_parallelize', lambda: True)
    monkeypatch.setattr(engine, 'OCREngine', Reader)
    monkeypatch.setattr(model_manager, 'validate_runtime', lambda *a, **k: (tmp_path, {}))
    rule = dict(name='Test', keywords=['ID'], filenamePattern='{id}',
                fields=[dict(key='id', anchors=['ID:'])])
    order = [4, 0, 3, 5, 2, 1]
    items = recognize_groups(store, pages, [[i] for i in order], load_profiles(save_config(tmp_path, rule)))
    assert [item.stem for item in items] == [str(i+1) for i in order]
    assert visits and len(set(visits)) == len(visits)
    assert all(not path.exists() for path in visits)
    store.close_except(set())


def test_restricted_copy_permission_blocks_reading_before_ocr(tmp_path):
    source = tmp_path / 'protected.pdf'
    with pdf.open() as doc:
        doc.new_page()
        doc.save(source, encryption=pdf.PDF_ENCRYPT_AES_256, owner_pw='owner',
                 user_pw='', permissions=pdf.PDF_PERM_MODIFY)
    store = PdfStore()
    pages = store.load(str(source))
    with pytest.raises(PdfError):
        recognize_groups(store, pages, [[0]], load_profiles(_native_rules(tmp_path)))
    store.close_except(set())


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    win = MainWindow(resume_last=False)
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: pytest.fail(str(args[2])))
    assert win.open_shell_files([str(_native_source(tmp_path))], 'split')
    win.ws.set_selection({0, 1, 2}, 0)
    win.ws.rotate(-90)
    win.ws.move_page(2, 0)
    yield win
    win.ws.reset()
    win.close()
    QThreadPool.globalInstance().waitForDone(10000)
    qapp.processEvents()


def _sibling_folders(parent):
    # conftest also places the application's LOCALAPPDATA under the test directory.
    return {path for path in parent.iterdir() if path.is_dir()} - {data_directory()}


def test_named_split_writes_current_order_to_one_new_sibling_folder(window, tmp_path, monkeypatch):
    setup = NamingSettings(window)
    source = _native_rules(tmp_path)
    setup.set_path(str(source))
    source.unlink()
    assert setup.rules.rowCount() == 2
    assert setup.rules.item(0, 1).text() == 'FORM'
    assert setup.rules.item(1, 1).text() == 'SHEET'
    setup.accept()
    original = (tmp_path / 'mixed.pdf').read_bytes()
    previous = tmp_path / 'mixed_拆分'
    previous.mkdir()
    opened = []
    monkeypatch.setattr(window, '_open_output_folder', opened.append)
    monkeypatch.setattr(ReviewNames, 'exec', lambda self: pytest.fail('reliable results need no review'))
    before = list(window.ws.pages)
    window.open_split_popup()
    window._split_popup_options.named.click()
    target = tmp_path / 'mixed_拆分 (2)'
    assert opened == [str(target)]
    assert _sibling_folders(tmp_path) == {previous, target}
    assert not list(previous.iterdir())
    assert len(list(target.iterdir())) == 3
    for name, index in [('SHEET_ZX-1', 2), ('SHEET_ZX-1 (2)', 0), ('FORM_ZX-1', 1)]:
        with pdf.open(target / f'{name}.pdf') as doc:
            assert len(doc) == 1 and doc[0].rotation == 0
            assert f'page-{index}' in doc[0].get_text()
    assert window.ws.pages == before and window.ws.dirty
    assert (tmp_path / 'mixed.pdf').read_bytes() == original


def test_whole_document_from_popup_and_studio_preserves_current_order(window, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio
    source = tmp_path / 'mixed.pdf'
    original, pages = source.read_bytes(), list(window.ws.pages)
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    opened = []
    monkeypatch.setattr(window, '_open_output_folder', opened.append)
    window.open_split_popup()
    opts = window._split_popup_options
    opts.range_mode.setChecked(True)
    opts.range.setText('9-10')
    assert not opts.named.isEnabled()
    opts.whole.click()
    assert window.split_options.whole.isChecked() and window._split_groups() == [[0, 1, 2]]
    assert opts.button.isHidden() and opts.range.isHidden() and opts.count.isHidden()
    assert opts.named.isEnabled() and opts.named.text() == '识别并重命名'
    opts.named.click()

    def run(editor):
        editor.show()
        assert editor.mode.currentText() == opts.whole.text()
        editor.mode.setCurrentIndex(1)
        editor.step.setValue(2)
        assert editor._groups == [[0, 1], [2]]
        editor.mode.setCurrentIndex(editor.mode.findText(opts.whole.text()))
        editor.page.setValue(3)
        assert editor.relative == 3 and editor.current_group == [0, 1, 2]
        assert not editor.step.isVisible() and not editor.ranges.isVisible()
        _wait_for(lambda: editor.sample is not None)
        assert editor.sample.stem == 'SHEET_ZX-1'
        editor.run_button.click()
        return editor.result()

    monkeypatch.setattr(NamingStudio, 'exec', run)
    window.named_split_action.trigger()
    assert len(opened) == 2 and len(set(opened)) == 2
    for folder in opened:
        output, = Path(folder).glob('*.pdf')
        assert output.name == 'SHEET_ZX-1.pdf'
        with pdf.open(output) as doc:
            assert len(doc) == 3 and all(f'page-{n}' in page.get_text() for n, page in zip((2, 0, 1), doc))
    assert window.ws.pages == pages and source.read_bytes() == original


def test_import_survives_close_and_same_name_does_not_replace_existing_rules(window, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio
    source = _native_rules(tmp_path)
    monkeypatch.setattr(QFileDialog, 'getOpenFileName', lambda *a: (str(source), ''))
    editor = NamingStudio(window)
    editor.choose()
    first = Path(editor.path)
    assert first.parent == data_directory() / 'naming'
    assert window._window_settings.value('split/profile') == first.name
    editor.choose()
    assert saved_configs() == [first]
    source.write_text(json.dumps(profile()), encoding='utf-8')
    editor.choose()
    second = Path(editor.path)
    assert second != first and editor.single
    assert len(load_profiles(first)) == 2
    source.unlink()
    editor.reject()
    reopened = NamingStudio(window)
    assert reopened.path == str(second) and reopened.data == [profile()]
    reopened.filename.setCurrentIndex(reopened.filename.findData(str(first)))
    reopened.filename.activated.emit(reopened.filename.currentIndex())
    assert reopened.path == str(first) and len(reopened.data) == 2
    reopened.reject()
    settings = NamingSettings(window)
    assert settings.config == str(first) and settings.path.count() == 2
    settings.reject()


def test_toolbar_missing_legacy_config_preserves_the_reimport_message(window, tmp_path, monkeypatch):
    prefs = window._window_settings
    prefs.setValue('split/profile', str(tmp_path / 'missing.json'))
    prompts = []
    def capture(dialog):
        prompts.append(dialog.path.toolTip())
        assert dialog.path.currentIndex() == -1 and not dialog.start.isEnabled()
        return 0
    monkeypatch.setattr(NamingSettings, 'exec', capture)
    open_named_split(window)
    assert len(prompts) == 1 and '找不到上次的命名配置' in prompts[0]
    assert not prefs.value('split/profile')


def test_editor_keeps_legacy_opt_in_and_saves_advanced_options(window):
    from app.namingstudio import RuleDialog
    old = profile()
    dlg = RuleDialog(window,old,2)
    dlg.accept()
    assert 'extractionMode' not in dlg.profile['fields'][2]
    assert 'fieldRole' not in dlg.profile['fields'][2]
    dlg = RuleDialog(window,old,2)
    dlg.mode.setCurrentIndex(2)
    dlg.tabs.setCurrentIndex(1)
    assert dlg.wrapped.isEnabled() and dlg.continuation.isEnabled()
    dlg.wrapped.setChecked(True)
    dlg.continuation.setChecked(True)
    dlg.widgets['endMarkers'].setText('End、Footer')
    dlg.widgets['endMarkers'].setModified(True)
    dlg.accept()
    changed = dlg.profile['fields'][2]
    assert changed['extractionMode']=='column' and changed['endMarkers']==['End','Footer']
    assert changed['joinWrapped'] and changed['continueTable']
    assert old == profile()
    fresh = RuleDialog(window, old, len(old['fields']))
    assert fresh.mode.currentIndex()==0
    fresh.name.setText('Label')
    fresh.mode.setCurrentIndex(1)
    fresh.accept()
    assert not fresh.result() and not fresh.error.isHidden()
    fresh.reject()


def test_configuration_manager_import_merge_rename_delete_and_restore(window, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QInputDialog
    from app.naminglibrary import ConfigLibrary
    from app.namingconfig import deleted_configs
    a = save_config(tmp_path, profile())
    b = tmp_path/'second.json'
    b.write_text(json.dumps(dict(profile(),keywords=['单据乙'])),encoding='utf8')
    originals = a.read_bytes(),b.read_bytes()
    library = ConfigLibrary(window,window._window_settings,'')
    monkeypatch.setattr(QFileDialog,'getOpenFileNames',lambda *a_,**k:([str(a),str(b)],''))
    answers = iter(['Joined','Next','Duplicate'])
    monkeypatch.setattr(QInputDialog,'getText',lambda *a,**k:(next(answers),True))
    library.import_many()
    assert library.merge.isEnabled() and len(library.marked())==2
    library.save_new(True)
    assert library.table.rowCount()==3
    library.rename_current()
    assert (config_directory()/'Next.json').is_file()
    library.save_new(False)
    assert len(load_profiles(config_directory()/'Duplicate.json'))==2
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**k:QMessageBox.StandardButton.No)
    library.remove_current()
    assert not deleted_configs()
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**k:QMessageBox.StandardButton.Yes)
    library.remove_current()
    assert len(deleted_configs())==1
    monkeypatch.setattr(QInputDialog,'getItem',lambda *a,**k:(a[3][0],True))
    library.recover()
    assert not deleted_configs() and (a.read_bytes(),b.read_bytes())==originals
    library.accept()
    assert Path(library.active).name=='Duplicate.json'


def test_diagnostic_command_shows_evidence_without_replacing_cached_results(window,tmp_path,monkeypatch):
    from app.namingstudio import NamingStudio
    from app.namingdiagnostics import FieldDiagnostics
    window._window_settings.setValue('split/profile',str(_native_rules(tmp_path)))
    editor = NamingStudio(window)
    editor.show()
    _wait_for(lambda: editor.sample is not None)
    before = editor.sample
    captured=[]
    def inspect(dialog):
        captured.append(dialog)
        assert dialog.events and any(e.reason=='selected' for e in dialog.events)
        assert dialog.current.rect and dialog.current.page==1
        assert dialog.fields.count()==1
        dialog.reject()
        return 0
    monkeypatch.setattr(FieldDiagnostics,'exec',inspect)
    try:
        editor.diagnose()
        assert captured and editor.sample==before and not editor.sample.diagnostics
    finally:
        editor.reject()


def test_unselected_config_message_elides_on_reload_and_resize(qapp):
    from app.namedsplitui import ConfigPicker
    from app.namingconfig import create_config
    create_config('备用配置', [profile()], True)
    picker = ConfigPicker()
    picker.resize(160, 40)
    picker.show()
    qapp.processEvents()
    message = 'Das letzte Namensprofil wurde nicht gefunden. Importieren Sie es erneut.'
    try:
        picker.reload('', message)
        assert picker.count() == 1 and picker.currentIndex() == -1
        assert picker.placeholderText().endswith('…') and picker.toolTip() == message
        picker.resize(picker.fontMetrics().horizontalAdvance(message)+120, 40)
        qapp.processEvents()
        assert picker.placeholderText() == message
        picker.resize(160, 40)
        qapp.processEvents()
        assert picker.placeholderText().endswith('…') and picker.toolTip() == message
    finally:
        picker.close()


def test_missing_legacy_config_can_be_replaced_without_a_startup_warning(window, tmp_path):
    from app.namingstudio import NamingStudio
    prefs = window._window_settings
    prefs.setValue('split/profile', str(tmp_path / 'missing.json'))
    editor = NamingStudio(window)
    assert not editor.path and '重新导入' in editor.filename.toolTip()
    assert not prefs.value('split/profile')
    editor.profile.update(profile())
    editor.save_changes()
    assert Path(editor.path).parent == config_directory()
    editor.reject()
    assert load_profiles(current_config(prefs))[0].name == '入库单'


def test_bad_import_or_failed_write_keeps_last_saved_rules_and_draft(window, tmp_path, monkeypatch):
    from app import namingconfig
    from app.namingstudio import NamingStudio
    source = _native_rules(tmp_path)
    window._window_settings.setValue('split/profile', str(source))
    editor = NamingStudio(window)
    saved = Path(editor.path)
    source.write_text('[]', encoding='utf-8')
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: warnings.append(args[2]))
    editor.profile['name'] = '草稿'
    editor.load(str(source))
    assert warnings and editor.profile['name'] == '草稿' and editor.data != editor.original
    monkeypatch.setattr(namingconfig, 'config_directory', lambda: source)
    editor.load(str(save_config(tmp_path, profile())))
    assert len(warnings) == 2 and editor.profile['name'] == '草稿'
    assert window._window_settings.value('split/profile') == saved.name
    assert load_profiles(saved)[0].name == 'FORM'
    editor.done(0)


def test_migrated_config_follows_portable_data_directory(window, tmp_path, monkeypatch):
    from app import storage
    source = _native_rules(tmp_path)
    prefs = window._window_settings
    prefs.setValue('split/profile', str(source))
    old = tmp_path / 'portable' / 'Data'
    monkeypatch.setattr(storage, 'portable_data', lambda: old)
    path = Path(current_config(prefs))
    assert path.parent == old / 'naming' and prefs.value('split/profile') == path.name
    source.unlink()
    moved = old.rename(tmp_path / 'moved-data')
    monkeypatch.setattr(storage, 'portable_data', lambda: moved)
    assert len(load_profiles(current_config(prefs))) == 2


def test_review_filter_edit_and_cancel_leave_no_output(window, tmp_path, monkeypatch):
    cfg = _native_rules(tmp_path)
    cfg.write_text(json.dumps(json.loads(cfg.read_text(encoding='utf-8-sig'))[1]), encoding='utf-8')
    window._window_settings.setValue('split/profile', str(cfg))
    viewed = []
    def review(dialog):
        assert dialog.model.data(dialog.model.index(0, 3), Qt.ItemDataRole.DisplayRole) == 'SHEET'
        dialog.only_pending.setChecked(True)
        assert dialog.model.rowCount() == 1
        assert dialog.preview.rows == [2]
        index = dialog.model.index(0, 1)
        assert dialog.model.setData(index, '手动/确认.pdf', Qt.ItemDataRole.EditRole)
        viewed.extend(dialog.model.names)
        dialog.reject()
        return 0
    monkeypatch.setattr(ReviewNames, 'exec', review)
    open_named_split(window)
    assert viewed == ['SHEET_ZX-1', 'SHEET_ZX-1 (2)', '手动_确认']
    assert not list(tmp_path.glob('mixed_拆分*'))
    assert not _sibling_folders(tmp_path)


def _inventory(tmp_path):
    from app.namingconfig import create_config
    raw = dict(name='List', filenamePattern='List_{Shelf}',
               fields=[dict(key='Shelf', anchors=['Rack'], extractionMode='column', columnHeaders=['Qty'])],
               regions=[dict(fieldKey='Shelf', page=1, x=.05, y=.12, width=.35, height=.5)])
    path = create_config('Library', [raw], True)
    source = tmp_path / 'inventory.pdf'
    with pdf.open() as doc:
        for number in range(3):
            page = doc.new_page(width=400, height=550)
            page.insert_text((40, 105), 'Bin')
            page.insert_text((210, 105), 'Qty')
            page.insert_text((40, 145), f'X{number}')
        doc.save(source)
    return path, source


def test_diagnostic_add_header_refreshes_and_supports_undo(window, tmp_path, monkeypatch):
    from app.namingdiagnostics import FieldDiagnostics
    from app.namingstudio import NamingStudio
    path, source = _inventory(tmp_path)
    window.ws.reset()
    assert window.open_shell_files([str(source)], 'split')
    window._window_settings.setValue('split/profile', Path(path).name)
    editor = NamingStudio(window)
    editor.show()

    def add(dialog):
        assert dialog.current.reason == 'unknown_header' and dialog.current.text == 'Bin'
        dialog.add_button.click()
        assert dialog.requested_header == ('Shelf', 'Bin')
        return 1

    monkeypatch.setattr(FieldDiagnostics, 'exec', add)
    try:
        _wait_for(lambda: editor.sample is not None)
        assert editor.sample.headers == (('Shelf', 'Bin'),)
        editor.diagnose()
        _wait_for(lambda: editor.sample is not None)
        assert editor.sample.stem == 'List_X0'
        assert editor.profile['fields'][0]['anchors'] == ['Rack', 'Bin']
        assert load_profiles(path)[0].fields[0].anchors == ('Rack',)
        editor.undo.click()
        assert editor.data == editor.original
    finally:
        editor.reject()


@pytest.mark.parametrize('save', [False, True])
@pytest.mark.parametrize('edited_row, manual, expected', [
    (0, 'Manual', ['Manual', 'List_X1', 'List_X2']),
    (2, 'List_X0', ['List_X0 (2)', 'List_X1', 'List_X0']),
])
def test_retry_header_only_changes_confirmed_unedited_names(
        window, tmp_path, monkeypatch, save, edited_row, manual, expected):
    path, source = _inventory(tmp_path)
    rules = load_profiles(path)
    pages = window.store.load(str(source))
    groups = [[0], [1], [2]]
    items = recognize_groups(window.store, pages, groups, rules)
    assert all(item.headers == (('Shelf', 'Bin'),) for item in items)
    dialog = ReviewNames(window, pages, groups, items, profiles=rules, config_path=path)
    dialog.show()
    try:
        model = dialog.model
        dialog.table.setCurrentIndex(model.index(edited_row, 1))
        assert model.setData(model.index(edited_row, 1), manual, Qt.ItemDataRole.EditRole)
        assert dialog.add_button.isHidden()
        dialog.table.setCurrentIndex(model.index(1, 1))
        assert not dialog.add_button.isHidden() and 'Bin' in dialog.detail.fullText()
        def confirm(box):
            assert not box.checkBox().isChecked()
            box.checkBox().setChecked(save)
            next(b for b in box.buttons() if box.buttonRole(b) == QMessageBox.ButtonRole.AcceptRole).click()

        monkeypatch.setattr(QMessageBox, 'exec', lambda box: box.reject())
        dialog.add_button.click()
        assert model.pending == [0, 1, 2] and load_profiles(path) == rules
        monkeypatch.setattr(QMessageBox, 'exec', confirm)
        dialog.add_button.click()
        assert model.names == expected
        assert model.pending == [edited_row] and not dialog.only_pending.isHidden()
        assert ('Bin' in load_profiles(path)[0].fields[0].anchors) == save
        assert not dialog.profiles[0].fields[0].legacy
    finally:
        dialog.reject()


def test_exclusive_writer_refuses_an_existing_pdf(tmp_path):
    store = PdfStore()
    pages = store.load(str(_native_source(tmp_path)))
    target = tmp_path / 'reserved.pdf'
    with pdf.open() as doc:
        doc.new_page()
        doc.save(target)
    previous = target.read_bytes()
    with pytest.raises(PdfError):
        write_pdf_groups(store, pages, [[0]], [str(target)], create_only=True)
    assert target.read_bytes() == previous
    store.close_except(set())


def test_visual_edit_preview_and_save_copy_preserve_source(window, tmp_path, monkeypatch, qapp):
    from app.namingstudio import NamingStudio, save_copy
    from app.ocr.naming import read_config
    original = _native_rules(tmp_path)
    parsed = json.loads(original.read_text(encoding='utf-8-sig'))
    parsed[1]['fields'][0]['prompt'] = 'preserve this original metadata'
    original.write_text(json.dumps(parsed), encoding='utf8')
    raw = original.read_bytes()
    window._window_settings.setValue('split/profile', str(original))
    editor = NamingStudio(window)
    editor.resize(1020, 730)
    editor.show()
    editor.page.setValue(1)
    QTest.qWait(100)
    editor.try_read()
    _wait_for(lambda: editor.sample is not None)
    assert editor.profile['name'] == 'SHEET'
    assert editor.table.item(0, 1).text() == 'ZX-1'
    assert editor.sample.stem == 'SHEET_ZX-1'
    assert not list(tmp_path.glob('*_拆分*'))
    assert editor.zoom.geometry().right() < editor.preview.width()+10
    assert editor.mode.geometry().right() < editor.count.geometry().left()
    assert editor.region == 0
    editor.coords[0].setValue(2.5)
    assert editor.profile['regions'][0]['x'] == pytest.approx(.025)
    assert editor.sample is None
    editor.undo.click()
    assert editor.profile['regions'][0]['x'] == 0
    editor.redo.click()
    editor.draw.click()
    area = editor.preview.paper()
    center = area.center().toPoint()
    QTest.mouseClick(editor.preview.viewport(), Qt.MouseButton.LeftButton, pos=center)
    assert len(editor.profile['regions']) == 2
    assert editor.profile['regions'][1]['fieldKey'] == '编号'
    editor.erase.click()
    assert len(editor.profile['regions']) == 1
    destination = config_directory() / 'edited.json'
    monkeypatch.setattr(QInputDialog, 'getText', lambda *a, **kw: ('edited', True))
    editor.save()
    assert current_config(window._window_settings) == str(destination)
    copy, single, profiles = read_config(destination)
    assert not single and len(profiles) == 2
    assert copy[1]['regions'][0]['x'] == pytest.approx(.025)
    assert copy[1]['fields'][0]['prompt'] == parsed[1]['fields'][0]['prompt']
    with pytest.raises(FileExistsError):
        save_copy(original, copy, False)
    assert original.read_bytes() == raw
    editor.reject()
    qapp.processEvents()


def test_studio_field_rename_updates_references_and_invalid_regex_stays_open(window, tmp_path):
    from app.namingstudio import NamingStudio, RuleDialog
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    editor = NamingStudio(window)
    field = RuleDialog(editor, editor.profile, 0)
    field.name.setText('新编号')
    field.pattern.setText('(')
    field.accept()
    assert field.result() == 0 and not field.error.isHidden()
    field.pattern.setText('(ZX-[0-9]+)')
    field.accept()
    assert field.result() == 1
    assert field.profile['regions'][0]['fieldKey'] == '新编号'
    assert '{新编号}' in field.profile['filenamePattern']
    assert editor.profile['fields'][0]['key'] == '编号'
    editor.mode.setCurrentIndex(2)
    editor.ranges.setText('1-2,3')
    editor.page.setValue(2)
    assert editor.relative == 2 and editor.preview.boxes == []
    editor.ranges.setText('9')
    assert not editor.try_button.isEnabled() and not editor.run_button.isEnabled()
    editor.reject()


def test_edit_and_export_only_update_the_managed_config_on_save(window, tmp_path, monkeypatch):
    from app.ocr.naming import read_config
    from app.namingstudio import NamingStudio, RuleDialog
    original = _native_rules(tmp_path)
    data = json.loads(original.read_text(encoding='utf-8-sig'))
    data[0]['fields'][0].update(prompt='old', extra='untouched')
    original.write_text(json.dumps(data), encoding='utf-8')
    raw = original.read_bytes()
    window._window_settings.setValue('split/profile', str(original))
    editor = NamingStudio(window)
    managed = Path(editor.path)
    assert managed != original and managed.parent == config_directory()
    dlg = RuleDialog(editor, editor.profile, 0)
    dlg.multiple.setChecked(True)
    dlg.limit.setValue(2)
    dlg.separator.setText(' + ')
    dlg.prompt.selectAll()
    dlg.prompt.insert('New instructions')
    dlg.accept()
    assert dlg.result()
    editor.data[0] = dlg.profile
    editor.refresh()
    one, all_profiles = tmp_path/'one.json', tmp_path/'all.json'
    for target, current in ((one, True), (all_profiles, False)):
        monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(target), ''))
        editor.export_profiles(current)
        exported, single, parsed = read_config(target)
        assert single == current
        assert exported == (editor.data[:1] if current else editor.data)
        assert parsed[0].fields[0].limit == 2 and parsed[0].fields[0].separator == ' + '
        assert exported[0]['fields'][0]['prompt'] == 'New instructions'
        assert exported[0]['fields'][0]['extra'] == 'untouched'
        assert editor.path == str(managed) and editor.data != editor.original
        assert editor.saved_path == '' and original.read_bytes() == raw
        assert read_config(managed)[0] == data
    editor.save_changes()
    assert read_config(managed)[0] == editor.original == editor.data
    assert editor.saved_path == str(managed) and original.read_bytes() == raw
    assert editor.data[1] == data[1]
    editor.data[0]['name'] = 'Changed again'
    managed.write_text('[]', encoding='utf8')
    editor.save_changes()
    assert managed.read_text(encoding='utf8') == '[]' and original.read_bytes() == raw
    assert editor.data != editor.original and editor.feedback.text()
    editor.done(0)


def _wait_for(check):
    for _ in range(120):
        if check():
            return
        QTest.qWait(20)
    assert check()


def test_studio_matches_on_open_and_page_change_without_try_button(window, tmp_path):
    from app.namingstudio import NamingStudio
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    editor = NamingStudio(window)
    try:
        editor.page.setValue(1)
        editor.show()
        _wait_for(lambda: editor.sample is not None)
        assert editor.sample.profile == editor.profiles_box.currentText() == 'SHEET'
        assert editor.table.item(0, 1).text() == 'ZX-1'
        assert editor.preview.boxes[0][2] == '编号'
        editor.page.setValue(3)
        if editor.sample is None:
            assert not editor.preview.boxes and editor.profiles_box.currentIndex() == -1
        _wait_for(lambda: editor.sample is not None)
        assert editor.sample.profile == editor.profiles_box.currentText() == 'FORM'
        assert editor.name_preview.fullText() == 'FORM_ZX-1.pdf'
        editor.page.setValue(1)
        assert editor.sample.profile == 'SHEET'
        assert not list(tmp_path.glob('mixed_拆分*'))
        editor.mode.setCurrentIndex(2)
        editor.ranges.setText('1,2-3')
        editor.page.setValue(3)
        _wait_for(lambda: editor.sample is not None)
        assert editor.sample.profile == 'SHEET' and editor.relative == 2
        assert not editor.preview.boxes
        editor.page.setValue(2)
        assert editor.sample.profile == 'SHEET' and editor.relative == 1
        assert editor.preview.boxes
    finally:
        editor.reject()


def test_studio_does_not_reuse_a_match_for_unknown_page_or_after_import(window, tmp_path):
    from app.namingstudio import NamingStudio
    config = _native_rules(tmp_path)
    window._window_settings.setValue('split/profile', str(config))
    editor = NamingStudio(window)
    try:
        editor.page.setValue(1)
        editor.show()
        _wait_for(lambda: editor.sample is not None)
        rules = json.loads(config.read_text(encoding='utf-8-sig'))
        editor.load(str(save_config(tmp_path, rules[0])))
        _wait_for(lambda: editor.sample is not None and not editor.sample.profile)
        assert editor.profiles_box.currentIndex() == -1
        assert not editor.preview.boxes and editor.sample.review
        assert editor.table.rowCount() == 0
        editor.page.setValue(3)
        _wait_for(lambda: editor.sample is not None and editor.sample.profile == 'FORM')
        assert editor.profiles_box.currentText() == 'FORM'
    finally:
        editor.reject()


def test_studio_auto_match_rejects_late_results_and_respects_manual_edits(window, tmp_path, monkeypatch):
    from threading import Event
    from app.namingstudio import NamingStudio
    from app.ocr import named_split
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    started, release = Event(), Event()
    original = named_split._Reader.group
    seen = []

    def slow(self, pages, group, *args):
        result = original(self, pages, group, *args)
        seen.append(tuple(group))
        if len(seen) == 1:
            started.set()
            release.wait(3)
        return result

    monkeypatch.setattr(named_split._Reader, 'group', slow)
    editor = NamingStudio(window)
    try:
        editor.page.setValue(1)
        editor.show()
        _wait_for(started.is_set)
        editor.page.setValue(2)
        editor.page.setValue(3)
        release.set()
        _wait_for(lambda: len(editor.matches) == 3)
        assert seen == [(0,), (2,), (1,)]
        assert editor.profiles_box.currentText() == 'FORM'
        editor.page.setValue(2)
        editor.select_profile(0)
        QTest.qWait(200)
        assert editor.sample is None and editor.profiles_box.currentText() == 'FORM'
        assert seen == [(0,), (2,), (1,)]
        editor.try_read(force=True)
        assert editor.sample.profile == 'FORM'
        assert editor.matches[(1,)].profile == 'SHEET'
        editor.page.setValue(3)
        assert editor.sample.profile == 'FORM'
        editor.coords[0].setValue(3)
        assert not editor.matches and not editor.sample
        editor.undo.click()
    finally:
        release.set()
        editor.reject()
    assert not editor._matcher.isRunning()


def test_studio_error_then_retry_and_duplicate_profile_names(window, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio
    from app.ocr import named_split
    from app.ocr.contracts import OCRError
    config = _native_rules(tmp_path)
    rules = json.loads(config.read_text(encoding='utf-8-sig'))
    for rule in rules:
        rule['name'] = 'Same name'
    window._window_settings.setValue('split/profile', str(save_config(tmp_path, *rules)))
    original = named_split._Reader.group
    def offline(*args):
        raise OCRError('test reader offline')
    monkeypatch.setattr(named_split._Reader, 'group', offline)
    editor = NamingStudio(window)
    try:
        editor.page.setValue(1)
        editor.show()
        _wait_for(lambda: editor.notice.text() == 'test reader offline')
        assert editor.profiles_box.currentIndex() == -1
        assert editor.try_button.isEnabled() and not editor.preview.boxes
        assert not editor.matches
        monkeypatch.setattr(named_split._Reader, 'group', original)
        editor.try_button.click()
        assert editor.profiles_box.currentIndex() == 1
        assert editor.keywords.text() == 'SHEET'
        editor.page.setValue(3)
        _wait_for(lambda: editor.sample is not None)
        assert editor.profiles_box.currentIndex() == 0
        assert editor.keywords.text() == 'FORM'
    finally:
        editor.reject()


def test_studio_reuses_only_matching_groups_when_writing(window, tmp_path, monkeypatch):
    from app.ocr import named_split
    from app.namingstudio import NamingStudio
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    original = named_split._Reader.group
    read = []

    def track(self, pages, group, *args):
        read.append(tuple(group))
        return original(self, pages, group, *args)

    monkeypatch.setattr(named_split._Reader, 'group', track)
    def use_studio(editor):
        editor.page.setValue(1)
        editor.show()
        _wait_for(lambda: editor.sample is not None)
        editor.page.setValue(3)
        _wait_for(lambda: editor.sample is not None)
        editor.run_button.click()
        return editor.result()

    opened = []
    monkeypatch.setattr(NamingStudio, 'exec', use_studio)
    monkeypatch.setattr(window, '_open_output_folder', opened.append)
    window.named_split_action.trigger()
    assert read == [(0,), (1,), (2,)]
    assert len(opened) == 1
    assert {p.name for p in (tmp_path/'mixed_拆分').glob('*.pdf')} == {
        'SHEET_ZX-1.pdf', 'SHEET_ZX-1 (2).pdf', 'FORM_ZX-1.pdf'}


@pytest.mark.parametrize('ranges,expected', [('', [0, 1, 2]), ('2,3', [1, 2])])
def test_studio_starts_at_first_output_despite_last_workspace_preview(
        window, tmp_path, monkeypatch, ranges, expected):
    from app.ocr import named_split
    from app.namingstudio import NamingStudio
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    if ranges:
        window.split_options.range_mode.setChecked(True)
        window.split_options.range.setText(ranges)
    window.ws.set_selection({2}, 2)
    calls = []
    read = named_split._Reader.group

    def track(self, pages, group, *args):
        calls.append(group[0])
        return read(self, pages, group, *args)

    monkeypatch.setattr(named_split._Reader, 'group', track)
    editor = NamingStudio(window)
    try:
        editor.show()
        _wait_for(lambda: len(editor.matches) == len(expected))
        assert editor.page.value() == expected[0]+1
        assert editor.sample == editor.matches[(expected[0],)]
        assert calls == expected
        assert window.ws.last_preview_index == 2
    finally:
        editor.reject()


def test_prefetch_current_first_then_wraps_and_handles_duplicate_ranges(window, tmp_path, monkeypatch):
    from app.ocr import named_split
    from app.namingstudio import NamingStudio
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    calls = []
    real = named_split._Reader.group
    def track(self, pages, group, *a):
        calls.append(tuple(group))
        return real(self, pages, group, *a)
    monkeypatch.setattr(named_split._Reader, 'group', track)
    editor = NamingStudio(window)
    try:
        editor.page.setValue(2)
        editor.show()
        _wait_for(lambda: len(editor.matches) == 3)
        assert calls == [(1,), (2,), (0,)]
        assert editor.sample == editor.matches[(1,)]
        editor.mode.setCurrentIndex(2)
        editor.ranges.setText('1-2,3,1-2')
        _wait_for(lambda: editor._completed == 3)
        assert calls == [(1,), (2,), (0,), (0, 1)]
        assert set(editor.matches) == {(0, 1), (2,)}
        assert editor.current_group == [0, 1] and editor.relative == 2
        assert not list(tmp_path.glob('mixed_拆分*'))
    finally:
        editor.reject()


def test_recognition_keeps_the_whole_batch_and_does_not_redo_work(window, tmp_path, monkeypatch):
    from app.ocr import named_split
    from app.namingstudio import NamingStudio
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    window.ws.pages = list(window.ws.pages) * 25
    editor = NamingStudio(window)
    try:
        editor.page.setValue(7)
        editor.show()
        _wait_for(lambda: len(editor.matches) == 75)
        assert editor._completed == 75
        monkeypatch.setattr(named_split._Reader, 'group', lambda *a: pytest.fail('unexpected second read'))
        editor.page.setValue(1)
        assert editor.sample.profile == 'SHEET'
        assert editor.validate()
        assert recognize_groups(window.store, editor.pages, editor._groups, editor.profiles,
                                previews=editor.matches) == [editor.matches[(i,)] for i in range(75)]
    finally:
        editor.reject()


@pytest.mark.parametrize('abort', [False, True])
def test_start_during_prefetch_joins_the_same_job(window, tmp_path, monkeypatch, abort):
    from threading import Event
    from PyQt6.QtCore import QTimer
    from app.ocr import named_split
    from app.namingstudio import NamingStudio
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    real = named_split._Reader.group
    calls = []
    waiting, release = Event(), Event()
    def block(self, pages, group, *a):
        calls.append(tuple(group))
        if len(calls) == 2:
            waiting.set()
            release.wait(3)
        return real(self, pages, group, *a)
    monkeypatch.setattr(named_split._Reader, 'group', block)
    editor = NamingStudio(window)
    try:
        editor.page.setValue(1)
        editor.show()
        _wait_for(waiting.is_set)
        def proceed():
            if abort:
                editor._finishing.request_cancel()
            release.set()
        QTimer.singleShot(40, proceed)
        editor.run_button.click()
        if abort:
            assert editor.isVisible() and list(editor.matches) == [(0,)]
        else:
            assert editor.result() == 1 and len(editor.matches) == 3
            assert calls == [(0,), (1,), (2,)]
        assert not list(tmp_path.glob('mixed_拆分*'))
    finally:
        release.set()
        editor.reject()


def test_manual_turn_invalidates_only_the_current_file(window, tmp_path):
    from app.namingstudio import NamingStudio
    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    before = tuple(window.ws.pages)
    editor = NamingStudio(window)
    try:
        editor.page.setValue(1)
        editor.show()
        _wait_for(lambda: len(editor.matches) == 3)
        other = editor.matches[(1,)]
        editor.turn_right.click()
        assert editor.preview.pages[0].rotation == (before[0].rotation+90) % 360
        assert (0,) not in editor.matches and editor.matches[(1,)] is other
        editor.turn_left.click()
        _wait_for(lambda: len(editor.matches) == 3)
        assert editor.matches[(1,)] is other
        assert tuple(window.ws.pages) == before
        assert editor.preview.pages[0] == before[0]
    finally:
        editor.reject()


def test_orientation_toggle_reuses_upright_and_keeps_corrected_result_in_its_mode(
        window, tmp_path, monkeypatch):
    from dataclasses import replace
    from app.ocr import named_split
    from app.namingstudio import NamingStudio

    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    window._window_settings.setValue('split/autoRotate', False)
    original = named_split._Reader.group
    read = []

    def track(self, pages, group, *args):
        read.append((group[0], self.auto_rotate))
        item = original(self, pages, group, *args)
        if group[0] != 1 or 1 in self.manual_turns:
            return item
        if self.auto_rotate:
            return replace(item, turns=((1, 90),), orientation_independent=False)
        return replace(item, review='方向待核对', orientation_independent=False)

    monkeypatch.setattr(named_split._Reader, 'group', track)
    editor = NamingStudio(window)
    try:
        editor.show()
        _wait_for(lambda: len(editor.matches) == 3)
        upright = editor.sample
        editor.auto_rotate.click()
        assert editor._completed == 2 and editor.sample is upright
        _wait_for(lambda: len(editor.matches) == 3)
        assert read == [(0, False), (1, False), (2, False), (1, True)]
        editor.page.setValue(2)
        corrected = editor.sample
        assert editor.preview.pages[1] == editor.pages[1].rotated(90)
        editor.auto_rotate.click()
        assert editor.sample.review and editor.preview.pages[1] == editor.pages[1]
        editor.auto_rotate.click()
        assert editor.sample is corrected and editor.output_turns[1] == 90
        assert len(read) == 4 and not editor._pending
        editor.turn_left.click()
        assert editor.output_turns[1] == 0 and (1,) not in editor._other_matches
        _wait_for(lambda: editor._completed == 3)
        editor.auto_rotate.click()
        assert editor.preview.pages[1] == editor.pages[1] and editor.output_turns[1] == 0
        assert len(read) == 5
        editor.remember()
        assert not editor.matches and not editor._other_matches and not editor._turns
    finally:
        editor.reject()


def test_turn_while_switch_is_pending_requeues_changed_cached_page(window, tmp_path, monkeypatch):
    from dataclasses import replace
    from app.ocr import named_split
    from app.namingstudio import NamingStudio

    window._window_settings.setValue('split/profile', str(_native_rules(tmp_path)))
    window._window_settings.setValue('split/autoRotate', False)
    original = named_split._Reader.group
    seen = []

    def read(self, pages, group, *args):
        seen.append(group[0])
        item = original(self, pages, group, *args)
        return replace(item, orientation_independent=False) if group[0] == 1 else item

    monkeypatch.setattr(named_split._Reader, 'group', read)
    editor = NamingStudio(window)
    try:
        editor.show()
        _wait_for(lambda: editor._completed == 3)
        editor.auto_rotate.click()
        assert list(editor._pending) == [(1,)]
        editor.turn_right.click()
        assert list(editor._pending) == [(0,), (1,)]
        _wait_for(lambda: editor._completed == 3)
        assert seen == [0, 1, 2, 0, 1] and editor.output_turns[0] == 90
    finally:
        editor.reject()


def test_export_uses_final_preview_for_overlapping_groups_and_explicit_zero(
        window, tmp_path, monkeypatch):
    from app.ocr.naming import Suggestion

    groups = [[0, 1], [1, 2], [0, 1]]
    items = {(0, 1): Suggestion('one', 'FORM', turns=((0, 90), (1, 90))),
             (1, 2): Suggestion('two', 'FORM', turns=((1, 90), (2, 270)))}
    original = tuple(window.ws.pages)
    opened = []
    monkeypatch.setattr(window, '_open_output_folder', opened.append)
    monkeypatch.setattr('app.namedsplitui.recognize_groups', lambda *a, **k: pytest.fail('cache miss'))
    open_named_split(window, profiles=load_profiles(_native_rules(tmp_path)), groups=groups,
                     previews=items, manual_turns={0: 0, 1: 180})
    assert len(opened) == 1 and tuple(window.ws.pages) == original
    for filename, angles in [('one', [0, 180]), ('two', [180, 270]), ('one (2)', [0, 180])]:
        with pdf.open(tmp_path / 'mixed_拆分' / (filename+'.pdf')) as doc:
            assert [page.rotation for page in doc] == angles


def test_rule_editor_orientation_toggle_reads_only_visible_sheet_and_keeps_selection(
        window, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio
    from app.ocr import named_split

    settings = NamingSettings(window)
    settings.set_path(str(_native_rules(tmp_path)))
    settings.auto_rotate.setChecked(False)
    settings.rules.selectRow(1)
    calls = []
    original = named_split._Reader.group

    def track(self, pages, group, *args):
        calls.append(tuple(group))
        return original(self, pages, group, *args)

    monkeypatch.setattr(named_split._Reader, 'group', track)
    editor = NamingStudio(window, settings=settings)
    try:
        editor.show()
        assert editor.profile['name'] == 'SHEET' and not calls
        editor.auto_rotate.click()
        _wait_for(lambda: editor.sample is not None)
        assert calls == [(0,)] and editor.sample.stem == 'SHEET_ZX-1'
        editor.page.setValue(3)  # The third sheet uses a different template.
        _wait_for(lambda: len(calls) == 2 and editor.try_button.isEnabled())
        assert calls == [(0,), (2,)] and editor.profile['name'] == 'SHEET'
        assert editor.sample is None
        editor.auto_rotate.click()
        assert not editor._pending and editor._request is None
    finally:
        editor.reject()
        settings.reject()


@pytest.mark.parametrize('angle,box', [
    (90, (.03, .50, .08, .82)),
    (180, (.32, .89, .64, .95)),
    (270, (.91, .21, .96, .49)),
])
@pytest.mark.parametrize('initial', [0, None, 90])
def test_edge_title_retries_original_pixels_and_combines_relative_turns(
        tmp_path, monkeypatch, angle, box, initial):
    from types import SimpleNamespace
    from PIL import Image
    from app.ocr import named_split

    rules = load_profiles(save_config(tmp_path, profile()))
    pages = [SimpleNamespace(rotation=0, source_path='s.pdf')]
    reader = named_split._Reader(None, None, None, None)
    image = Image.new('L', (800, 1000), 255)
    image.paste(0, (50, 30, 120, 60))
    first = named_split._Scan(image)
    seen = []

    def read(scan, *args):
        seen.append(scan.original)
        if len(seen) == 1:
            return rules[0], [Line('入库单（副本）', *box)]
        assert scan.title is None and scan.full is None
        return rules[0], sheet()

    monkeypatch.setattr(reader, '_turn', lambda *args: initial)
    monkeypatch.setattr(reader, 'read', read)
    result = reader.group(pages, [0], rules, lambda _: None, first)
    net = ((initial or 0)+angle) % 360
    assert len(seen) == 2 and seen[1] == image.rotate(-net, expand=True)
    assert result.turns == ((0, net),) and not result.review
    assert result.stem == '清单（20240229）_小春机械厂_螺钉、螺母、弹簧'


def test_edge_probe_rejects_conflicts_and_unverified_reread(tmp_path, monkeypatch):
    from PIL import Image
    from app.ocr import named_split

    profiles = load_profiles(save_config(tmp_path, profile()))
    reader = named_split._Reader(None, None, None, None)
    scan = named_split._Scan(Image.new('L', (1000, 1000), 255))
    headings = [line('入库单', .5, .36)]
    monkeypatch.setattr(reader, 'scan', lambda *args: headings)
    assert reader._edge_probe(scan.original, profiles) == 90
    headings.append(line('入库单', .5, .91))
    assert reader._edge_probe(scan.original, profiles) is None
    headings.pop()
    monkeypatch.setattr(reader, 'read', lambda *args: (profiles[0], [line('入库单', .5, .08)]))
    monkeypatch.setattr(reader, '_rechecks', lambda *args: None)
    assert reader._retry_cover(scan, profiles, None, [], 'sample') is None


@pytest.mark.parametrize('with_page_number', [False, True])
def test_rotated_cover_is_read_upright_and_continuation_only_checks_direction(tmp_path, monkeypatch, with_page_number):
    from PIL import Image
    from app.ocr import engine, model_manager
    path = tmp_path / 'sideways.pdf'
    with pdf.open() as doc:
        tile = pdf.Pixmap(pdf.csGRAY, pdf.IRect(0, 0, 40, 25), False)
        tile.clear_with(120)
        for _ in range(2):
            page = doc.new_page(width=550, height=400)
            page.insert_image(page.rect, stream=tile.tobytes('png'), keep_proportion=False)
        if with_page_number:
            page.insert_text((40, 380), '2')
        doc.save(path)

    calls = []
    class Reader:
        supports_turn = field_reader = True

        def __init__(self, *args):
            pass

        def page_turn(self, path):
            calls.append('turn')
            return 90

        def recognize(self, path, index, *, word_boxes, fields=None):
            assert index == 0  # Only the first page supplies a name.
            with Image.open(path) as image:
                w, h = image.size
            if w > h:
                calls.append('sideways')
                return []
            calls.append('value' if fields else 'title')
            label, y = ('Ref:ZX-8', .19) if fields else ('SHEET', .04)
            return [OCRLine(label, (.1*w, y*h, .3*w, (y+.02)*h), (), .999, index)]

        def close(self):
            pass

    monkeypatch.setattr(engine, 'OCREngine', Reader)
    monkeypatch.setattr(model_manager, 'validate_runtime', lambda *a, **k: (tmp_path, {}))
    store = PdfStore()
    pages = store.load(str(path))
    rules = load_profiles(_native_rules(tmp_path))
    result, = recognize_groups(store, pages, [[0, 1]], rules)
    assert result.stem == 'SHEET_ZX-8' and dict(result.turns) == {0: 90, 1: 90}
    assert not result.orientation_independent
    assert calls == ['sideways', 'turn', 'title', 'value', 'turn']
    assert [page.rotation for page in pages] == [0, 0]
    calls.clear()
    fixed = [p.rotated(90) for p in pages]
    result, = recognize_groups(store, fixed, [[0, 1]], rules)
    assert not result.turns and calls == ['title', 'value']
    calls.clear()
    result, = recognize_groups(store, pages, [[0, 1]], rules, auto_rotate=False, manual_turns={0: 90})
    assert dict(result.turns) == {0: 90} and calls == ['title', 'value']
    assert not result.orientation_independent  # Unchecked continuation.
    monkeypatch.setattr(Reader, 'page_turn', lambda *args: None)
    result, = recognize_groups(store, pages, [[0, 1]], rules, manual_turns={0: 90})
    assert dict(result.turns) == {0: 90, 1: None} and '页面方向' in result.review
    assert result.stem == 'SHEET_ZX-8'
    assert ('第 2 页', 'direction') in result.issues
    store.close_except(set())


def test_layout_resolves_only_the_uncertain_cover_without_another_ocr(tmp_path, monkeypatch):
    from PIL import Image
    from types import SimpleNamespace
    from app.ocr import named_split

    profiles = load_profiles(save_config(tmp_path, profile()))
    reader = named_split._Reader(None, None, None, None)
    first = named_split._Scan(Image.new('L', (800, 1000)))
    calls = []

    def read(*args):
        calls.append('read')
        return profiles[0], sheet()

    monkeypatch.setattr(reader, '_turn', lambda *args: None)
    monkeypatch.setattr(reader, '_continuation_turn', lambda *args: None)
    monkeypatch.setattr(reader, 'read', read)
    pages = [SimpleNamespace(source_path='test.pdf', rotation=0)] * 2
    result = reader.group(pages, [0], profiles, lambda _: None, first)
    assert result.stem == '清单（20240229）_小春机械厂_螺钉、螺母、弹簧'
    assert result.turns == ((0, 0),) and not result.review and calls == ['read']
    result = reader.group(pages, [0, 1], profiles, lambda _: None, first)
    assert result.turns == ((0, 0), (1, None))
    assert result.issues == (('第 2 页', 'direction'),)


def test_correct_name_alone_cannot_clear_an_uncertain_direction(tmp_path):
    from dataclasses import replace
    from app.ocr.naming import confirms_upright

    p, = load_profiles(save_config(tmp_path, profile()))
    source = sheet()
    item = suggest(p, source, 'sample')
    size = (800, 1000)
    assert not item.review and confirms_upright([p], p, source, item, size)
    for title in (line('入库单', .5, .89), line('入库单', .5, .07, .80),
                  Line('入库单', .48, .01, .50, .12), line('入库单', .5, .07, page=2)):
        assert not confirms_upright([p], p, [title]+source[1:], item, size)
    assert not confirms_upright([p], p, source, replace(item, review='日期'), size)
    # These boxes overlap. Two field names are insufficient without two
    # independent locations, even when both values can be read correctly.
    overlap = replace(p, fields=tuple(replace(f, regions=((1, 0, 0, 1, 1),)) for f in p.fields))
    assert not confirms_upright([overlap], overlap, source, item, size)
    assert not confirms_upright([p], p, [source[0]]+[replace(l, score=.88) for l in source[1:]], item, size)


def test_naming_workers_are_exclusive_rebound_and_retired(tmp_path, monkeypatch):
    from queue import Queue
    from types import SimpleNamespace
    from app.ocr import engine

    class Worker:
        reusable = True
        closed = False

        def __init__(self, root, cancel):
            self.root, self.cancel = root, cancel
            self.process = SimpleNamespace(poll=lambda: 0 if self.closed else None)
            self.messages = Queue()

        def close(self):
            self.closed = True

    timers = []

    def timer(delay, expire):
        timers.append(expire)
        return SimpleNamespace(start=lambda: None, cancel=lambda: None)

    monkeypatch.setattr(engine, 'Timer', timer)
    monkeypatch.setattr(engine, 'OCREngine', Worker)
    monkeypatch.setattr(engine, '_idle', {})
    root = tmp_path.resolve()
    calls = []

    def borrow(directory=root, cancel=None):
        def validate():
            calls.append(directory)
            return directory
        return engine.naming_engine(directory, validate, cancel)

    with borrow(cancel=lambda: True) as first:
        pass
    assert first.cancel is None
    current = lambda: False
    with borrow(cancel=current) as second:
        assert first is second and second.cancel is current and calls == [root]
        with borrow() as simultaneous:
            assert simultaneous is not first
    timers[0]()  # An expired timer from the previous loan cannot close this loan.
    assert not first.closed
    engine.release_idle(root)
    assert first.closed and simultaneous.closed
    with borrow() as other:
        pass
    with borrow(root / 'other') as different:
        assert different is not other
    timers[-1]()
    assert different.closed and not other.closed
    other.messages.put('late reply')
    with borrow() as fresh:
        assert fresh is not other and other.closed
    fresh.closed = True
    with pytest.raises(OperationCancelled):
        with borrow() as failed:
            assert failed is not fresh
            raise OperationCancelled()
    assert failed.closed and not engine._idle


def test_interrupted_naming_request_cannot_consume_a_late_reply():
    from queue import Queue
    from app.ocr.engine import OCREngine
    from app.ocr.contracts import OCRError

    worker = object.__new__(OCREngine)
    worker.messages = Queue()
    worker.cancel = lambda: True
    with pytest.raises(OperationCancelled):
        worker._receive()
    worker.messages.put('{"turn":90}')
    worker.cancel = None
    with pytest.raises(OCRError):
        worker.page_turn('next.png')
    assert not worker.reusable and worker.messages.qsize() == 1


def test_unmatched_header_and_field_recheck_share_one_upright_fallback(tmp_path, monkeypatch):
    from PIL import Image
    from app.ocr import named_split

    profiles = load_profiles(_native_rules(tmp_path))
    reader = named_split._Reader(None, None, None, None)
    reader.engine = object()
    image = Image.new('L', (800, 1000), 255)
    image.paste(0, (260, 13, 459, 40))
    prepared = named_split._Scan(image)
    calls = []

    def scan(png, size, number):
        calls.append(size)
        if size == image.size:
            return [Line('FORM', .3, .01, .6, .05)]
        return []

    monkeypatch.setattr(reader, 'scan', scan)
    profile, lines = reader.read(prepared, 1, profiles, 'source')
    retry = reader._rechecks(prepared, profiles, profile)
    result = suggest(profile, lines, 'source', recheck=retry)
    assert result.review == '编号'
    assert calls.count(image.size) == 1
