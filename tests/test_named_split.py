"""Locally constructed sheets, independent of installed OCR and personal configurations."""
import json

import pymupdf as pdf
import pytest
from PyQt6.QtCore import QThreadPool, Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from app.namedsplitui import NamingSettings, ReviewNames, open_named_split
from app.ocr.contracts import OCRLine
from app.ocr.named_split import recognize_groups, unique_stems
from app.ocr.naming import Line, load_profiles, match_profile, safe_stem, suggest
from app.output import OperationCancelled
from app.pdfio import PdfError, PdfStore
from app.pdfworker import write_pdf_groups
from app.ui import MainWindow


def profile():
    return dict(name='报价单', keywords=['报价单'], pages='1', dpi=200, threshold=.75,
                filenamePattern='清单（{日期}）_{客户名称}_{产品名称}',
                fields=[
                    dict(key='客户名称', anchors=['客户：', '买方:'], pattern='([^:：]{2,45})'),
                    dict(key='日期', kind='date', anchors=['日期', '报价日期'], format='%Y%m%d',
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
    result = [line('报价单', .5, .07), line('供应商:红星工厂', .12, .1),
              line('客户:', .08, .17), line('小春机械厂', .26, .168),
              line('截止日期:2024-06-01', .78, .1), line('报价日期:2024-2-29', .78, .16),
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


def test_header_above_box_sets_column_but_low_score_requires_review(tmp_path):
    p, = load_profiles(save_config(tmp_path, profile()))
    lines = [v for v in sheet() if v.text not in ('序号', '规格型号', '产品名称')]
    lines += [line('序号', .05, .23), line('产品名称', .18, .23, .55), line('规格型号', .4, .23)]
    result = suggest(p, lines, '样例')
    assert result.stem.endswith('螺钉、螺母、弹簧')
    assert result.review == '产品名称'


def test_hard_regions_calendar_confidence_and_ambiguous_titles(tmp_path):
    p, q = load_profiles(save_config(tmp_path, profile(), dict(profile(), name='其他', keywords=['分析表'])))
    text = [line('报价单', .5, .1, .5)]
    assert match_profile([p, q], text) is None
    assert match_profile([p, q], sheet()+[line('分析表', .4, .09)]) is None
    assert match_profile([p, q], sheet()) == p
    changed = [v for v in sheet() if not v.text.startswith('报价日期')]
    changed += [line('日期:2023-02-29', .83, .18), line('日期:2024-01-18', .35, .18),
                line('日期:2024-02-20', .8, .05, page=2)]
    assert suggest(p, changed, '').review == '日期'
    changed += [line('日期:2024-3-10', .78, .18, .6)]
    assert suggest(p, changed, '').review == '日期'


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


def test_named_split_writes_current_order_to_one_new_sibling_folder(window, tmp_path, monkeypatch):
    setup = NamingSettings(window)
    setup.set_path(str(_native_rules(tmp_path)))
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
    assert not list(previous.iterdir())
    assert len(list(target.iterdir())) == 3
    for name, index in [('SHEET_ZX-1', 2), ('SHEET_ZX-1 (2)', 0), ('FORM_ZX-1', 1)]:
        with pdf.open(target / f'{name}.pdf') as doc:
            assert len(doc) == 1 and doc[0].rotation == 0
            assert f'page-{index}' in doc[0].get_text()
    assert window.ws.pages == before and window.ws.dirty
    assert (tmp_path / 'mixed.pdf').read_bytes() == original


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
