"""Spoken forms of document text for the bundled Chinese and English voices."""
import pytest

from app.speechtext import bilingual_text


def test_mixed_language_and_amounts():
    mixed = '明天 9:30 在 Coffee Lab 见，带上新版 DeepSeek API 的 PDF。'
    assert bilingual_text(mixed) == mixed
    assert bilingual_text('金额￥12,580.50，占比35.6%。') == '金额￥12580.50，占比35.6%。'


def test_builtin_years_in_prose_do_not_turn_quantities_into_dates():
    assert bilingual_text('对比2019-2020年度的记录。') == '对比二零一九至二零二零年度的记录。'
    assert bilingual_text('2019 — 2020 年度') == '二零一九至二零二零年度'
    assert bilingual_text('计划于 2021 年实施。') == '计划于 二零二一年实施。'
    assert bilingual_text('２０１９～２０２０年') == '二零一九至二零二零年'
    assert bilingual_text('从2019年到2020年') == '从二零一九年到二零二零年'
    raw = '2019元，2019-2020件，第2019页，2020-02-01，电话 555-2019。'
    assert bilingual_text(raw) == raw


def test_builtin_list_one_isolated_from_title_not_running_text():
    for mark in ('（一）', '（ 一 ） ', '(1) ', '1、', '一、', '１．'):
        assert bilingual_text(mark + '节能措施') == '一\n节能措施'
    for text in ('一家公司', '另一方面，一次办好。', '第（一）项', '1.25万元', '1.pdf', '1. Contents', '(1) Overview'):
        assert bilingual_text(text) == text


@pytest.mark.parametrize('text,expected', [
    ('已有两百多年历史', '已有两百多年历史'),
    ('历时1506年', '历时一千五百零六年'),
    ('距今约1,300年', '距今约一千三百年'),
    ('更新于2018年', '更新于二零一八年'),
    ('复核了2024年度账目', '复核了二零二四年度账目'),
    ('到了2023年12月', '到了二零二三年12月'),
    ('持续了1800年', '持续了一千八百年'),
    ('第3章使用方法', '第三章\n使用方法'),
    ('第十二条规定了义务。', '第十二条规定了义务。'),
    ('第三部分 使用手册', '第三部分\n使用手册'),
    ('序列号: 00351', '序列号: 零零三五一'),
    ('工程编号：00701', '工程编号：零零七零一'),
    ('实付￥52,600.25', '实付￥52600.25'),
    ('（六）其他', '六\n其他'),
    ('10、成果', '十\n成果'),
    ('第28节 基本假设', '第二十八节\n基本假设'),
    ('1.3.2 配置文件', '一点三点二\n配置文件'),
    ('1.05元', '1.05元'),
    ('2023-11-02', '2023-11-02'),
    ('3.14 kg', '3.14 kg'),
    ('3.50 km 的路程', '3.50 km 的路程'),
    ('2.5 公里长的路', '2.5 公里长的路'),
    ('1.50 万元已入账', '1.50 万元已入账'),
    ('1.2.3.zip 是文件名', '1.2.3.zip 是文件名'),
    # A two-part number without an explicit list marker can be a decimal.
    ('2.1 章节概览', '2.1 章节概览'),
    ('3.14 倍', '3.14 倍'),
    ('0.25 个百分点', '0.25 个百分点'),
    ('12.50 平方米', '12.50 平方米'),
    ('12.报告.pdf', '12.报告.pdf'),
    ('（2）记录.xlsx', '（2）记录.xlsx'),
    ('端口80，443和8080', '端口80，443和8080'),
    ('区号1234,567', '区号1234,567'),
    ('实付￥１，２３４.５６元', '实付￥１２３４.５６元'),
    ('报告见 1.pdf', '报告见 1.pdf'),
])
def test_builtin_number_context(text, expected):
    assert bilingual_text(text) == expected
