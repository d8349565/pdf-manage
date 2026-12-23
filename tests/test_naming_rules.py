"""Regression cases for interpreting OCR lines, independent of the recognition engine."""
from dataclasses import replace

import pytest

from app.ocr.naming import Line, parse_profiles, suggest


def cell(text, x=.12, y=.38, width=.06):
    return Line(text, x-width/2, y-.01, x+width/2, y+.01, .99)


def column(*anchors, key='结果', pattern='', **settings):
    return parse_profiles([dict(
        name='示例', filenamePattern='{'+key+'}',
        fields=[dict(key=key, anchors=list(anchors), multiple=True, maxItems=3, pattern=pattern)],
        regions=[dict(fieldKey=key, x=.01, y=.24, width=.39, height=.62)], **settings)])[0]


def reread(profile, first, full=None):
    # Each pass has independent OCR line identities, even for identical text.
    def retry(_):
        for lines in (first, first if full is None else full):
            yield [replace(v) for v in lines]
    return suggest(profile, first, '', recheck=retry)


@pytest.mark.parametrize('label,value,peer,other', [
    ('报价单号', 'BJ-2026-001', '报价日期', '2026-03-18'),
    ('送货单号', 'SH-202601', '备注', '加急'),
    ('Reference', 'AA-27', 'Task', 'Welding'),
])
def test_scalar_inline_value_survives_another_label_on_its_row(label, value, peer, other):
    date = peer == '报价日期'
    fields = [dict(key='单号', anchors=[label]), dict(key='另项', anchors=[peer], kind='date' if date else 'text')]
    p, = parse_profiles([dict(name='横排', fields=fields, filenamePattern='{另项}_{单号}')])
    lines = [cell(label), cell(value, .32), cell(peer, .56), cell(other, .8)]
    result = suggest(p, reversed(lines), '')
    assert result.stem == ('20260318' if date else other)+'_'+value and not result.review


@pytest.mark.parametrize('peer', [
    '折扣', '返利', '含税价', '总价', '编码', '料号', '品号', '新编码', '单价(元)', '单价（元）', '产品编码', '组别',
])
def test_one_row_table_does_not_use_the_adjacent_header(peer):
    p = column('产品名称')
    header = [cell('产品名称', y=.30), cell(peer, .30, .30)]
    result = reread(p, header+[cell('云朵白')])
    assert result.stem == '云朵白' and not result.review
    empty = reread(p, header)
    assert not empty.stem and empty.review


def test_single_data_row_after_subheading_and_configured_peer_outside_box():
    p = column('Grade', pattern='(G-[0-9]+)', extraHeaders=['Batch Ref'])
    lines = [cell('Grade', y=.3), cell('Batch Ref', .47, .3), cell('等级', y=.34),
             cell('G-16'), cell('G-32', .47)]
    result = reread(p, lines)
    assert result.stem == 'G-16' and not result.review


def test_profile_controls_unknown_peers_and_inline_values():
    lines = [cell('Task', y=.3), cell('Phase', .30, .3), cell('Assembly')]
    assert reread(column('Task'), lines).review
    located = reread(column('Task', extraHeaders=['Phase']), lines)
    assert located.stem == 'Assembly' and not located.review
    lines[0] = cell('Task:', y=.3)
    inline = reread(column('Task'), lines)
    assert inline.stem == 'Phase' and not inline.review


@pytest.mark.parametrize('label', ['品名', '品名:', '品名：'])
def test_key_value_rows_are_not_table_columns(label):
    lines = [cell(label, y=.30), cell('密封圈', .30, .30),
             cell('规格', y=.36), cell('DN50', .30, .36),
             cell('颜色', y=.42), cell('白色', .30, .42)]
    result = reread(column('品名'), lines)
    assert result.stem == '密封圈' and not result.review


@pytest.mark.parametrize('text', [
    '感谢各位参与，现列明如下：', '感谢贵司长期支持！', '感谢贵司长期支持!', '请阅读以下文字。',
    '感谢各位参与,十分感谢!按照本次要求,现将相关', 'Please see the following:',
])
def test_preamble_cannot_be_validated_by_its_position(text):
    p = column('品名', pattern=r'([^\s,:，：;；|]+)')
    result = reread(p, [cell(text, y=.27)])
    assert not result.stem and result.review


@pytest.mark.parametrize('label', ['品名', '产品名称及规格', '品名（规格）', '产品品名'])
def test_wide_preamble_does_not_dispute_a_better_located_reread(label):
    p = column('产品名称', '品名', pattern=r'([^\s,:，：;；|]+)')
    values = [cell('云朵白'), cell('松石绿', y=.44), cell('AB液', y=.5)]
    full = [cell(label, y=.31), cell('数量', .32, .31), *values]
    for text in ('感谢各位参与，现列明如下：', '无标点的表前介绍文字'):
        first = [cell(text, .26, .26, .46), *values]
        result = reread(p, first, full)
        assert result.stem == '云朵白、松石绿、AB液'
        assert bool(result.review) == (label == '产品品名')
    first[1] = cell('另一种')
    assert reread(p, first, full).review


@pytest.mark.parametrize('heading', [
    '序号品名', '序号品名规格', '品名(规格)', '品名（规格）', '品名、规格', '产品名称(型号)',
])
@pytest.mark.parametrize('neighbor', ['85.00', 'A01'])
def test_joined_heading_cannot_confirm_an_unrelated_cell(heading, neighbor):
    p = column('品名', '产品名称')
    lines = [cell('表前说明文字', y=.26), cell(heading, y=.30), cell('云朵白'), cell(neighbor, .30)]
    item = reread(p, lines)
    assert item.stem == '云朵白' and item.review
    empty = reread(p, lines[:2]+lines[3:])
    assert not empty.stem and empty.review


@pytest.mark.parametrize('tail', [
    '付款方式:月结30天', '交货期：7天', '有效期:30天', '运费说明:到付', '条款:另议', 'Destination: London',
])
def test_subsequent_labeled_section_ends_the_list_even_without_a_total(tail):
    lines = [cell('项目', y=.3), cell('运费测算'), cell('交货计划', y=.43),
             cell(tail, y=.5), cell('无关正文', y=.56)]
    item = reread(column('项目'), lines)
    assert item.stem == '运费测算、交货计划' and not item.review


def test_profile_section_boundary_requires_a_fresh_header():
    lines = [cell('品名', y=.3), cell('云朵白'), cell('建议总结', y=.46), cell('优先采购A方案', y=.52)]
    p = column('品名', noiseMarkers=['建议总结'])
    assert reread(p, lines).stem == '云朵白'
    assert reread(column('品名'), lines).stem == '云朵白、建议总结、优先采购A方案'
    lines += [cell('品名', y=.62), cell('松石绿', y=.69)]
    assert reread(p, lines).stem == '云朵白、松石绿'


@pytest.mark.parametrize('anchor,other', [('品名', '客户品名'), ('项目', '预算项目'), ('编号', '客户编号')])
def test_suffix_alone_is_never_confirmation(anchor, other):
    lines = [cell(other, y=.3), cell('A01')]
    assert reread(column(anchor), lines).review
    configured = reread(column(anchor, other), lines)
    assert configured.stem == 'A01' and not configured.review


@pytest.mark.parametrize('label', ['产品编码', '规格型号', 'Other column'])
@pytest.mark.parametrize('top', [.21, .27])
def test_recheck_uses_the_same_header_band_for_competing_columns(label, top):
    p = column('品名', extraHeaders=['Other column'])
    values = [cell('A01'), cell('B02', y=.44)]
    full = [cell(label, y=top), *values]
    for first in (values, full):
        result = reread(p, first, full)
        assert result.review and not result.stem
    valid = reread(p, [cell('品名', y=top), *values])
    assert valid.stem == 'A01、B02' and not valid.review


@pytest.mark.parametrize('label', ['致：', 'TO:'])
def test_existing_single_customer_field_keeps_contact_and_supplier_boundaries(label):
    p, = parse_profiles([dict(name='表单', filenamePattern='{客户名称}',
                              fields=[dict(key='客户名称', anchors=['致：', 'TO:'])],
                              regions=[dict(fieldKey='客户名称', x=0, y=0, width=.9, height=.8)])])
    lines = [cell('供应商:示例商贸有限公司', y=.20), cell(label+'示例制造有限公司 联系人:示例')]
    result = reread(p, lines)
    assert result.stem == '示例制造有限公司' and not result.review
    missing = reread(p, lines[:1])
    assert missing.review and not missing.stem


def test_a_later_confirmed_column_does_not_erase_a_real_character_conflict():
    p = column('Name')
    result = suggest(p, [cell('AX-33')], '', recheck=lambda _: [
        [cell('AX-38')], [cell('Name', y=.30), cell('AX-33')]])
    assert result.issues == (('结果', 'conflict'),)


@pytest.mark.parametrize('labels', [
    ('品名', '密封圈', '规格', 'DN50'), ('规格', 'DN50', '品名', '密封圈'),
    ('规格', 'DN50', '品名', '密封圈', '数量', '2'),
])
def test_multiple_inline_fields_on_a_row_precede_a_second_label(labels):
    lines = [cell(text, .035+.06*i, width=.05) for i, text in enumerate(labels)]
    result = reread(column('品名'), lines)
    assert result.stem == '密封圈' and not result.review


@pytest.mark.parametrize('heading,peer,anchor,expected,headers', [
    ('序号品名', '单价', '品名', '云朵白汽车面漆', []),
    ('序号任务', '工时', '任务', '设备定期检修', ['工时']),
])
def test_joined_left_heading_keeps_the_boundary_of_the_next_column(heading, peer, anchor, expected, headers):
    p = column(anchor, extraHeaders=headers)
    lines = [cell(heading, .09, .30, .10), cell(peer, .43, .30),
             cell('1', .04, width=.03), cell(expected, .17, width=.16), cell('85.00', .34)]
    result = reread(p, lines)
    assert result.stem == expected and result.review
    empty = reread(p, lines[:3]+lines[4:])
    assert not empty.stem and empty.review


def test_joined_right_heading_keeps_the_left_side_open():
    lines = [cell('序号', .04, .30), cell('品名规格', .29, .30, .12),
             cell('1', .04, width=.03), cell('左侧项目', .19, width=.08), cell('DN50', .34)]
    result = reread(column('品名'), lines)
    assert result.stem == '左侧项目' and result.review


@pytest.mark.parametrize('heading', ['产品品名', '产品名称（规格）', '产品名称及规格'])
def test_centered_inferred_title_does_not_limit_a_column_to_the_width_of_its_text(heading):
    lines = [cell(heading, .17, .30), cell('AB液', .08), cell('双组份高光汽车专用面漆', .21, .44, .24)]
    result = reread(column('产品名称', '品名'), lines)
    assert result.stem == 'AB液、双组份高光汽车专用面漆' and result.review
    configured = column(heading)
    explicit = reread(configured, [replace(lines[0], text=configured.fields[0].anchors[0]), *lines[1:]])
    assert explicit.stem == result.stem and not explicit.review


@pytest.mark.parametrize('heading,anchor', [
    ('品名(中文)', '品名'), ('产品名称（含规格）', '产品名称'), ('产品编码(旧)', '产品编码'),
    ('产品名称/规格/单位', '产品名称'), ('Task (local)', 'Task'),
])
def test_qualifiers_on_a_heading_never_turn_into_a_field_value(heading, anchor):
    p = column(anchor)
    header = cell(heading, .17, .30)
    result = reread(p, [header, cell('AX-23', .08)])
    assert result.stem == 'AX-23' and result.review
    empty = reread(p, [header])
    assert not empty.stem and empty.review
    inline = reread(p, [cell(anchor+':AX-23 (old)')])
    assert inline.stem == 'AX-23 (old)' and not inline.review


@pytest.mark.parametrize('value', [
    '环氧底漆 4:1', '环氧底漆A:B', '涂层 2：1', 'Mix A : B', 'Blend 10 : 3', 'Mix 1.5:1',
])
@pytest.mark.parametrize('first', [True, False])
def test_ratio_is_data_not_a_section_break(value, first):
    names = ['云朵白', 'AB液']
    names.insert(0 if first else 1, value)
    lines = [cell('项目', y=.30)] + [cell(name, y=.38+i*.05) for i, name in enumerate(names)]
    result = reread(column('项目'), lines)
    assert dict(result.values)['结果'] == '、'.join(names)
    assert result.stem == '、'.join(names).replace(':', '_')
    assert not result.review


@pytest.mark.parametrize('tail,width', [
    ('付款方式:月结30天，电汇结算，货到票到付款', .60),
    ('交货期：7天，其他事项另行通知', .82),
    ('Delivery: two weeks after confirmation', .82),
])
def test_spanning_label_ends_a_table_even_when_its_center_is_outside_the_box(tail, width):
    lines = [cell('品名', y=.30), cell('单价', .38, .30), cell('云朵白'),
             cell(tail, .05+width/2, .45, width), cell('含13%增值税', y=.52)]
    item = reread(column('品名'), lines)
    assert item.stem == '云朵白' and not item.review


@pytest.mark.parametrize('note', ['联系:另行确认', '备注:另行确认', '说明:另行确认', '说明：另行确认'])
def test_adjacent_label_does_not_end_an_unrelated_column(note):
    lines = [cell('任务', y=.30), cell('备注', .38, .30), cell('任务一'),
             cell(note, .34, .44), cell('任务二', y=.50)]
    result = reread(column('任务'), lines)
    assert result.stem == '任务一、任务二' and not result.review


def test_closed_table_cannot_restart_from_a_word_with_the_same_prefix():
    lines = [cell('任务', y=.30), cell('维护'), cell('小计', y=.42), cell('任务已结束', y=.49)]
    assert reread(column('任务'), lines).stem == '维护'
    lines.append(cell('任务:补录', y=.55))
    assert reread(column('任务'), lines).stem == '维护、补录'


@pytest.mark.parametrize('punctuation', [',', '，', '；'])
def test_configured_capture_on_headerless_cells_precedes_clause_filter(punctuation):
    p = column('品名', pattern=r'([^\s,:，：;；|]+)')
    lines = [cell('聚氨酯面漆'+punctuation+'试制样品'), cell('环氧底漆'+punctuation+'标准件', y=.45)]
    before = suggest(p, lines, '')
    assert before.stem == '聚氨酯面漆、环氧底漆' and before.review
    result = reread(p, lines)
    assert result.stem == before.stem and not result.review


def test_compound_heading_with_unknown_peer_never_becomes_an_inline_value():
    lines = [cell('品名（规格）', y=.30), cell('Unknown', .29, .30), cell('垫圈')]
    result = reread(column('品名'), lines)
    assert result.stem == '垫圈' and result.review


def test_bilingual_subheaders_and_numeric_values_are_controlled_by_the_profile():
    lines = [cell('品名', y=.30), cell('编码', .30, .30),
             cell('Item', y=.34), cell('SKU', .30, .34), cell('涂层'), cell('0017', .30)]
    for target, peer, expected in [('品名', '编码', '涂层'), ('编码', '品名', '0017')]:
        p = column(target, extraHeaders=[peer, 'Item', 'SKU'])
        result = reread(p, lines)
        assert result.stem == expected and not result.review


def test_profile_switch_on_a_text_pdf_with_swapped_columns(tmp_path):
    import pymupdf as pdf
    from app.ocr.named_split import recognize_groups
    from app.pdfio import PdfStore

    path = tmp_path / 'columns.pdf'
    with pdf.open() as doc:
        for name_x, ref_x in [(64, 162), (162, 64)]:
            page = doc.new_page(width=600, height=800)
            for x, y, text in [(50, 220, '感谢各位支持！'), (name_x, 260, '品名'), (ref_x, 260, '编码'),
                               (name_x, 300, '白色'), (ref_x, 300, '0017'), (50, 355, '说明:其他文字')]:
                page.insert_text((x, y), text, fontname='china-s', fontsize=12)
        doc.save(path)
    store = PdfStore()
    try:
        pages = store.load(str(path))
        for label, expected in [('品名', '白色'), ('编码', '0017')]:
            items = recognize_groups(store, pages, [[0], [1]], [column(label)], auto_rotate=False)
            assert [(item.stem, item.review) for item in items] == [(expected, '')]*2
    finally:
        store.close_except(set())
