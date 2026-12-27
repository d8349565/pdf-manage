"""Independent geometry checks for scanned records and their Word round trip."""
from dataclasses import replace
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pymupdf as p
import pytest
from PIL import Image, ImageDraw

from app.documentlayout import _decorated_folios, _identify_page_margins, _note_markers, _paragraphs, page_layout
from app.ocr.contracts import OCRLine
from app.ocr.rule_fields import respect_column_rules
from app.ocr.scan_layout import _join_graphic_fragments
from app.ocr.spacing import tighten_numeric_fields
from app.ocr.word_columns import plan_scan_columns
from app.ocr.word_export import W as WORD_NS, document_styles, write_table
from app.ocr.word_flow import _section_key, adaptive_scan_styles
from app.pdf2excel.detector import _record_bands, _record_rows, _verified_lattice
from app.pdf2excel.models import CellModel, CellStyle, TableModel
from app.pdf2excel.raster_grid import _complete_rule_ends
from app.pdf2excel.record_grid import record_grids, supplement_tables

W = '{' + WORD_NS + '}'


def line(text, x=10, y=20, slope=0, confidence=.65):
    polygon=(x,y,x+80,y+slope,x+80,y+30+slope,x,y+30)
    return OCRLine(text,(x,y,x+80,y+30+slope),polygon,confidence,0)


@pytest.mark.parametrize('slope',[0,2])
def test_shortening_a_field_uses_the_original_baseline_and_preserves_text(slope):
    image=Image.new('RGB',(365,172),'white')
    draw=ImageDraw.Draw(image)
    original=[]
    for y in [15,80]:
        for x in [17,137,257]:
            original.append(line('1,234',x,y,slope))
            draw.line((x+6,y-2,x+6,y+32),fill='grey',width=2)
            for u in range(12,66,10):
                draw.rectangle((x+u,y+6,x+u+5,y+22),fill='black')
    pix=p.Pixmap(p.csRGB,image.width,image.height,image.tobytes(),False)
    result=tighten_numeric_fields(pix,original)
    assert len(result)==len(original)
    for old,new in zip(original,result):
        assert old.text==new.text and old.confidence==new.confidence
        assert old.bbox[0]<new.bbox[0] and new.bbox[2]<old.bbox[2]
        q=new.polygon
        assert (q[3]-q[1])/(q[2]-q[0]) == pytest.approx(slope/80)
    assert tighten_numeric_fields(pix,original[:3])==original[:3]


def test_field_padding_never_reinterprets_a_blank_scan_or_glyph_boxes():
    pix=p.Pixmap(p.csRGB,p.IRect(0,0,420,150),False)
    pix.clear_with(255)
    lines=[line('29.1', x, y) for y in [12,76] for x in [12,123,240]]
    assert tighten_numeric_fields(pix,lines)==lines
    pieces=[replace(v,word_box=True) for v in lines]
    assert tighten_numeric_fields(pix,pieces)==pieces


def test_scanned_field_direction_is_not_rotated_when_neighbouring_columns_overlap():
    original=[line('12.3',x,y,6) for x in (0,76,152) for y in (15,66)]
    assert tighten_numeric_fields(None,original)==original


def field(x,y,label,w=25):
    return {'bbox':(x,y,x+w,y+12),'text':label,'alpha':0}


@pytest.mark.parametrize('offsets', [(-7, 7), (-9, 0, 9)])
def test_record_label_is_centered_on_its_own_values(offsets):
    fields = [field(x, y + jitter, str(y + x))
              for y in (20, 43, 66) for x, jitter in ((102, -.4), (161, .4))]
    fields += [field(4, 20, '上条'), field(4, 66, '下条')]
    fields += [field(4, 43 + d, f'第{i}行', 80) for i, d in enumerate(offsets)]
    rows = _record_rows(fields[::-1], 90)
    assert [[s['text'] for s in r] for r in rows] == [
        ['上条', '122', '181'], [*[f'第{i}行' for i in range(len(offsets))], '145', '204'], ['下条', '168', '227']]


def test_bilingual_year_number_stays_numeric_in_a_separate_cell():
    fields = [s for y in (20, 50, 80) for s in (
        field(4, y - 10, '本年'), field(5, y, '底 End of'), field(8, y + 10, '2020'),
        field(100, y, str(y)), field(160, y, '2'))]
    rows = _record_rows(fields, 90)
    assert [len(row) for row in rows] == [4, 1] * 3
    assert all(row[0]['text'] == '2020' for row in rows[1::2])


def test_record_standalone_headings_never_attach_to_complete_nearby_rows():
    fields = [field(x, y, str(y)) for x in (31, 102, 161) for y in (30, 50, 60)]
    fields += [field(4, 20, '分组'), field(15, 40, '比例')]
    assert [[s['text'] for s in r] for r in _record_rows(fields, 90)] == [
        ['分组'], ['30'] * 3, ['比例'], ['50'] * 3, ['60'] * 3]


def test_bilingual_stub_accepts_translation_continuation_only_with_repeated_evidence():
    fields = [s for y in (20, 54, 88) for s in
              (field(4, y - 9, '地名'), field(5, y, 'Place'), field(100, y, str(y)), field(160, y, '2'))]
    fields.append(field(5, 29, 'Name'))
    rows = _record_rows(fields, 90)
    assert len(rows) == 3
    assert [s['text'] for s in rows[0]] == ['地名', 'Place', 'Name', '20', '2']


@pytest.mark.parametrize('raw,mark,expected', [
    ('26|', 100, 26), ('| 1,234', 50, 1234), ('26|', 95, None),
    ('026|', 100, None), ('2|6', 100, None), ('| 13', 100, None), ('26||', 100, None)])
def test_noise_must_be_separate_and_on_the_correct_measured_divider(raw, mark, expected):
    from app.pdf2excel.detector import _number_between_rules
    bar = field(mark - 1, 0, '|', 2)
    rect = (50, 0, 100, 12)
    result = _number_between_rules(raw, [bar], rect, {50, 100})
    assert (result[0] if result else None) == expected
    assert not _number_between_rules(raw, [bar], rect, set())
    assert not _number_between_rules(raw, [dict(bar, alpha=255)], rect, {50, 100})


def sparse_data(base):
    result=[]
    for row in range(5):
        y=base+row*22
        if row<=2:result.append(field(16,y,str(200+row)))
        if row>=2:result.append(field(71,y,str(row-1),12))
        for i,x in enumerate([155,240,325]):
            s=str(40+i+row)+' '+str(420+i*2+row)
            w=26+row
            result.append(field(x-w,y,s,w))
    return result


@pytest.mark.parametrize('top',[20,112,230])
def test_regular_record_gutters_preserve_empty_fields_and_spaced_numbers(top):
    spans=sparse_data(top)
    grids=list(record_grids(spans[::-1],400,500))
    assert len(grids)==1
    grid=grids[0]
    assert (grid.row_count,grid.col_count)==(5,5)
    for item in spans:
        x,y,r,b=item['bbox']
        assert sum(a<=(x+r)/2<c and d<=(y+b)/2<e for a,d,c,e in grid.cells)==1


def test_bilingual_label_and_rate_follow_their_original_record():
    spans=[]
    for row in range(4):
        y=28+row*33
        if row%2==0:
            spans.extend([field(13,y,'Abc'),field(67,y,'Example')])
        for i,x in enumerate([160,226,298]):
            spans.append(field(x,y,f'({row+i}.6)' if row%2 else f'{row+i}.4'))
    grid,=list(record_grids(spans,360,330))
    assert grid.row_count==4 and grid.col_count==5


@pytest.mark.parametrize('problem',['few','numbered prose','visible','unrelated','misaligned'])
def test_do_not_invent_numeric_records(problem):
    spans=sparse_data(30)
    if problem=='few':spans=spans[:8]
    if problem=='numbered prose':
        for i,s in enumerate(spans):s['text']=f'{i}. Check the next page'
    if problem=='visible':
        for s in spans:s['alpha']=255
    if problem=='unrelated':
        spans.append(field(10,62,'Important change in terms and conditions',356))
    if problem=='misaligned':
        for s in spans:
            x,y,r,b=s['bbox']
            offset=17*((y-30)//22) if x>180 else 0
            s['bbox']=(x+offset,y,r+offset,b)
    assert not list(record_grids(spans,450,500))


def test_existing_table_with_more_columns_or_separate_blocks_is_protected():
    spans=sparse_data(30)
    current=SimpleNamespace(bbox=(8,25,352,128),col_count=7)
    assert supplement_tables([current],spans,400,500)==[current]
    a=SimpleNamespace(bbox=(8,23,360,79),col_count=5)
    b=SimpleNamespace(bbox=(8,80,360,135),col_count=5)
    assert supplement_tables([a,b],spans,400,500)==[a,b]


def test_repeated_records_restore_body_only_and_preserve_the_merged_header():
    xs=[0,90,190,288];ys=[0,30,120]
    top=[(0,0,90,30),(90,0,288,30)]
    combined=top+[(0,30,90,120),(90,30,288,120)]
    rows=[field(x,40+i*30,t) for i in range(3)
          for x,t in [(10,chr(65+i)),(122,str(100+i)),(232,str(928+i))]]
    cells=_record_bands(combined,xs,ys,rows)
    assert cells[:2]==top and len(cells)==11
    assert not _record_bands(combined,xs,ys,rows[:-1])
    crossing=[(0,0,90,120),top[1],combined[-1]]
    assert not _record_bands(crossing,xs,ys,rows)


def test_record_bands_splits_statistical_tables_with_group_gaps_wrapped_stubs_and_subcolumns():
    from app.pdf2excel.detector import _parse_column_spaced_numbers

    # Vertical-ruled, horizontal-open body band with 6 records, a blank group gap, a col-0 section heading,
    # a 3-row wrapped stub label, and 2 unruled numeric sub-columns inside col 1.
    xs = [0, 120, 320, 420]
    ys = [0, 30, 310]
    header = [(0, 0, 120, 30), (120, 0, 320, 30), (320, 0, 420, 30)]
    body = [(0, 30, 120, 310), (120, 30, 320, 310), (320, 30, 420, 310)]
    spans = [
        field(10, 40, '类别一', 50),  # section header (col 0 only)
        # 4 normal rows (with 2 sub-columns in col 1: x=135..175 and x=245..295)
        *[item for i, y in enumerate((65, 90, 140, 165)) for item in (
            field(10, y, f'项目{i+1}', 50),
            field(135, y, f'1 {100+i}', 38),
            field(245, y, f'2 {200+i}', 38),
            field(345, y, str(300 + i), 30),
        )],
        # 3-row wrapped stub straddling row y=215
        field(10, 204, '电力燃气及水的生', 95),
        field(135, 215, '1 500', 38),
        field(245, 215, '2 600', 38),
        field(345, 215, '900', 30),
        field(10, 226, '产和供应业', 60),
    ]
    cells = _record_bands(header + body, xs, ys, spans)
    assert cells is not None
    # Header preserved untouched; body split into 6 logical rows x 4 columns (col 1 split into 2 sub-columns)
    assert cells[:3] == header
    body_cells = cells[3:]
    assert len(body_cells) == 6 * 4

    # Space-grouped numbers parsed ONLY in numeric columns, never on leading-zero codes
    numeric_col = [
        CellModel(1, 1, text='1 643', value='1 643', style=CellStyle()),
        CellModel(2, 1, text='11 278', value='11 278', style=CellStyle()),
        CellModel(3, 1, text='92', value=92, style=CellStyle()),
        CellModel(1, 2, text='012 345', value='012 345', style=CellStyle()),
        CellModel(2, 2, text='123 456', value='123 456', style=CellStyle()),
        CellModel(3, 2, text='234 567', value='234 567', style=CellStyle()),
    ]
    _parse_column_spaced_numbers(numeric_col, 3)
    assert numeric_col[0].value == 1643 and numeric_col[0].number_format == '#,##0'
    assert numeric_col[1].value == 11278
    assert numeric_col[3].value == '012 345' and numeric_col[4].value == '123 456'

    # Complete already-ruled lattice table with wrapped multi-line cells MUST NOT be overwritten
    ruled_xs = [0, 80, 180, 260, 340]
    ruled_ys = [0, 24, 54, 84, 114, 144, 174]
    ruled_rects = [(x0, y0, x1, y1) for y0, y1 in zip(ruled_ys, ruled_ys[1:])
                   for x0, x1 in zip(ruled_xs, ruled_xs[1:])]
    ruled_spans = [
        *[item for idx, y in enumerate((30, 60, 90, 120, 150)) for item in (
            field(10, y, f'油类{idx}', 40),
            field(90, y, '金龙鱼一级桶', 60),
            field(90, y + 12, '/5L', 25),
            field(195, y, f'{70 + idx}.5', 30),
            field(275, y, f'{80 + idx}.5', 30),
        )]
    ]
    assert _record_bands(ruled_rects, ruled_xs, ruled_ys, ruled_spans) is None


def test_scan_boundaries_do_not_depend_on_numbering_or_table_captions():
    from app.ocr.word_flow import _page_groups
    heading = dict(kind='text', text='3、进度', scanned=True)
    caption = dict(heading, text='表 3 项目进度')
    table = dict(kind='table', scanned=True)
    native = dict(heading, scanned=False)
    pages = [dict(width=595, height=842, items=items) for items in
             ([native], [native], [heading, caption, table], [table], [heading], [native])]
    assert [[i for i, _ in group] for _, group, _ in _page_groups(pages)] == [[0, 1], [2], [3], [4], [5]]


def test_open_table_columns_require_matching_rules_at_both_ends(monkeypatch):
    from app.ocr.word_columns import restore_open_columns
    from app.pdf2excel import raster_grid
    edges = [(20, 0, 200), (40, 50, 200), (60, 50, 200), (80, 0, 200)]
    monkeypatch.setattr(raster_grid, 'raster_grid_lines',
                        lambda page, horizontal_support: horizontal_support.extend(edges))
    table = TableModel(1, (50, 20, 150, 80), 3, 2,
                       [CellModel(r, c, '值') for r in range(3) for c in range(2)],
                       [20]*3, [50]*2, detection_strategy='raster_grid')
    grid = dict(kind='table', table=table, bbox=table.bbox, scanned=True, cell_runs={})

    def label(x, y, value):
        return dict(kind='text', scanned=True, text=value, column_count=2,
                    runs=[dict(text=value)], bbox=(x, y, x+25, y+10))

    note = label(155, 90, '尾注')
    items = [grid, label(5, 40, '组别'), label(155, 25, '数量'),
             label(155, 45, '四'), label(155, 65, '五'), note]
    expanded, rest = restore_open_columns(None, items)
    assert rest is note and expanded['table'].col_count == 4
    cells = {(c.row, c.col): c for c in expanded['table'].cells}
    assert cells[0, 0].row_span == 3 and cells[2, 3].text == '五'
    assert table.col_count == 2
    edges[-1] = (80, 0, 150)
    assert restore_open_columns(None, items) == items


def test_scan_page_adjustments_are_bounded_and_local():
    from app.ocr.word_flow import _scan_spacing, SCAN_STYLES
    body = dict(kind='text', text='正文' * 30, line_count=2, bbox=(45, 50, 455, 90))
    art = dict(kind='image', bbox=(45, 110, 455, 630))
    roomy = _scan_spacing([body], SCAN_STYLES, 560, 410)
    tight = _scan_spacing([body, art], SCAN_STYLES, 560, 410)
    assert roomy[2] == 1 and tight[2] >= .85
    assert .9 <= tight[0] < roomy[0]
    assert _scan_spacing([body], SCAN_STYLES, 560, 410) == roomy


def test_scan_spacing_shares_concurrent_columns_but_counts_each_section():
    from app.ocr.word_flow import _scan_spacing, SCAN_STYLES

    def column(i, n, y=30):
        left = 210*i
        return dict(kind='text', text='文'*n, line_count=n, bbox=(left, y, left+190, y+n*19),
                    column=i, column_count=2, column_bounds=((0, 190), (210, 400)))

    def scale(items, height):
        return _scan_spacing(items, SCAN_STYLES, height, 400)[2]

    pair = [column(0, 20), column(1, 20)]
    assert scale(pair, 505) == 1
    assert scale([column(0, 20), column(1, 6)], 300) < 1
    # A full-width divider ends one group of parallel columns and starts another.
    divider = dict(kind='image', bbox=(20, 412, 420, 482))
    assert scale([*pair, divider, column(0, 3, 484), column(1, 20, 484)], 610) < 1
    assert scale([dict(column(0, 1), text='文'*350), column(1, 2)], 250) < 1


@pytest.mark.parametrize('dash', ['－', '−'])
def test_scan_decorated_folios_keep_original_marks_and_dynamic_page(dash):
    from app.ocr.word_flow import _footer_runs
    from app.documentlayout import _header_folios

    pages = [dict(width=600, height=800, items=[
        dict(kind='text', text=f'{dash} {n} {dash}', bbox=(270, 740, 330, 756))]) for n in (81, 82)]
    _decorated_folios(pages)
    assert all(pg.get('folio_start') == 81 for pg in pages)
    headers = [dict(items=[dict(kind='text', role='header', text=f'年度报告\t{dash} {n} {dash}')])
               for n in (81, 82)]
    _header_folios(headers)
    assert all(pg.get('folio_start') == 81 for pg in headers)
    for text in (f'{dash} 81 {dash}', f'年度报告\t{dash} 81 {dash}', f'{dash}81{dash}\t年度报告'):
        runs = _footer_runs(text, 0, 81)
        assert ('PAGE', '81') in runs and ''.join(t for _, t in runs) == text
        assert _footer_runs(text, 0, 82) == ((None, text),)


def test_caption_stroke_does_not_hide_a_complete_two_row_table():
    from app.pdf2excel.raster_grid import _supported_frame
    rules = [(1, 60, 68), (10, 0, 120), (35, 0, 120), (60, 0, 120)]
    columns = [(0, 10, 60), (40, 10, 60), (65, 1, 60), (120, 10, 60)]
    assert _supported_frame(rules, columns, 1, None)
    assert not _supported_frame(rules, columns[1:], 1, None)
    rules[2] = (35, 0, 70)
    assert not _supported_frame(rules, columns, 1, None)


@pytest.mark.parametrize('present',[True,False])
def test_partial_rule_needs_continuous_pixel_evidence(present):
    image=Image.new('L',(330,130),0)
    if present:ImageDraw.Draw(image).line((221,72,300,72),fill=120)
    out=list(_complete_rule_ends([(70,5,244),(100,5,200)],[(x,0,120)for x in (5,120,200,300)],image,2))
    assert out==[(70,5,300 if present else 244),(100,5,200)]


def model(values, widths):
    cells=[CellModel(r,c,text=text,style=CellStyle())
           for r,row in enumerate(values) for c,text in enumerate(row)]
    h=[18]*len(values)
    return TableModel(1,(0,0,sum(widths),sum(h)),len(h),len(widths),cells,h,widths)


def test_table_width_rebalances_slack_instead_of_splitting_amounts():
    t=model([['Name','Units','Rate'],['Supply','13,705','+1.2%'],['Bus','67,245','-0.8%']],[100,24,77])
    widths,_=plan_scan_columns(t,t.col_widths,1,1,10,10.5)
    assert sum(widths)==pytest.approx(sum(t.col_widths))
    assert widths[1]>t.col_widths[1] and min(widths)>0
    body=ET.Element(W+'body')
    tbl=write_table(body,t,available=201,reflow=True,structured=True,standard_scan=True)
    assert not list(tbl.iter(W+'fitText'))
    assert all(z.get(W+'hRule')=='atLeast' for z in tbl.iter(W+'trHeight'))
    assert all(z.get(W+'lineRule')=='auto' for z in tbl.iter(W+'spacing'))
    assert sum(int(z.get(W+'w'))for z in tbl.iter(W+'gridCol'))==pytest.approx(201*20,abs=1)


def test_scan_print_reserves_short_latin_words_only_for_stacked_headings():
    import openpyxl
    from app.pdf2excel.scan_print import fit_scan_sheet
    t = model([['区域\nDistricts', '单列', '金额'], ['南', 'A', '3']], [36, 36, 36])
    t = replace(t, detection_strategy='record_bands')
    ws = openpyxl.Workbook().active
    for c in t.cells:
        ws.cell(c.row + 1, c.col + 1).value = c.text
    for col in 'ABC':
        ws.column_dimensions[col].width = 7
    fit_scan_sheet(ws, (595, 842), [(1, t)], [])
    assert 7 < ws.column_dimensions['A'].width <= 7 * 1.65
    assert ws.column_dimensions['B'].width == 7


def test_no_room_never_borrows_from_other_long_numbers():
    t=model([['17,638','516,980','875,009']]*4,[24,25,25])
    assert plan_scan_columns(t,t.col_widths,1,0,10,10.5)[0]==t.col_widths


@pytest.mark.parametrize('alignment',['left','center','right'])
def test_positioned_single_line_keeps_only_necessary_indentation(alignment):
    t=model([['Alpha']],[171])
    t.cells[0]=replace(t.cells[0],bbox=t.bbox,style=CellStyle(horizontal=alignment))
    runs={(0,0):[dict(text='Alpha',size=10,bbox=(30,1,70,16),scanned=True)]}
    node=write_table(ET.Element(W+'body'),t,positioned=True,cell_runs=runs)
    ind=next(node.iter(W+'ind'))
    a=int(ind.get(W+'left'));b=int(ind.get(W+'right'))
    assert min(a,b)==0
    if alignment=='left':assert a==600
    elif alignment=='right':assert b==1980
    else:assert b-a==1380


def test_artwork_word_is_not_broken_into_letter_sized_images():
    pictures=[dict(image_role='figure',bbox=(8+i*18,22,23+i*18,43))for i in range(6)]
    def crop(rect,role):return dict(bbox=tuple(rect),image_role=role)
    groups=_join_graphic_fragments(pictures[:],crop,[])
    assert len(groups)==1 and groups[0]['bbox']==(8,22,113,43)
    assert len(_join_graphic_fragments(pictures[:],crop,[dict(bbox=(33,25,49,39))]))==6


def test_notes_are_not_an_independent_prose_lane():
    left=[dict(field(12,42+row*20,str(row),9),ocr_glyphs=[{}]) for row in range(5)]
    right=[field(42,42+row*20,'Note text',180) for row in range(5)]
    assert _note_markers(left,right,35,150,12)
    assert not _note_markers([dict(c,text='Other column') for c in left],right,35,150,12)


def test_decorated_folios_require_full_ordinal_and_margin_agreement():
    items=[dict(kind='text',text=t,bbox=(x,707,x+42,724))for x,t in [(500,'-1-'),(58,'—2—'),(500,'–3—')]]
    pages=[dict(width=600,height=800,items=[q])for q in items]
    _decorated_folios(pages)
    assert all(q.get('role')=='footer' for q in items)
    for q in items:q.pop('role')
    items[1]['text']='—42—'
    _decorated_folios(pages)
    assert not any(q.get('role') for q in items)


def test_local_hanging_indent_and_overlapping_ocr_boxes_preserve_a_clause():
    def sentence(x,y,text,w):
        return dict(field(x,y,text,w),kind='text',scanned=True,size=10,bold=False)
    lines=[sentence(18,22,'2.4 Review the changes and attach',350),
           sentence(52,31,'existing reports for this year.',198),sentence(18,63,'A separate paragraph.',139)]
    blocks=_paragraphs(lines,reflow=True)
    assert len(blocks)==2
    assert blocks[0]['list_indent']==34 and 'attach existing' in blocks[0]['text']


def _word_box(text, x0, x1, y, *, fine=False):
    return OCRLine(text,(x0,y,x1,y+21),(x0,y,x1,y,x1,y+21,x0,y+21),.98,0,fine)


def _test_pix(lines):
    im=Image.new('RGB',(280,180),'white')
    draw=ImageDraw.Draw(im)
    for x,top,bottom in lines:
        draw.line((x,top,x,bottom),fill='#777777',width=2)
    return p.Pixmap(p.csRGB,im.width,im.height,im.tobytes(),False)


@pytest.mark.parametrize('x',[90,117,150])
def test_two_value_columns_do_not_send_the_last_digit_outside_the_table(x):
    lines=[_word_box(str(2000+i),x-66,x+6,22+i*34) for i in range(3)]
    # Last rule stops at the bottom edge rather than continuing into the margin.
    out=respect_column_rules(_test_pix([(x,1,111)]),lines,lambda:pytest.fail('unexpected fine pass'))
    assert [r.text for r in out]==[r.text for r in lines]
    assert all(r.bbox[2]<=x for r in out)


def test_a_measured_rule_splits_amount_and_code_only_on_exact_character_agreement():
    image=_test_pix([(128,10,136)])
    raw=[_word_box('845.00034 Details',45,231,y) for y in (26,65,103)]
    calls=[]
    def read():
        calls.append(True)
        return [_word_box(label,x,x+52,y,fine=True) for y in (26,65,103)
                for label,x in [('845.00',55),('034 Details',144)]]
    out=respect_column_rules(image,raw,read)
    assert len(calls)==1
    assert [r.text for r in out]==['845.00','034 Details']*3
    assert all(a.bbox[2]<128<b.bbox[0] for a,b in zip(out[::2],out[1::2]))
    disagree=[replace(v,text=v.text.replace('034','036'))for v in read()]
    assert respect_column_rules(image,raw,lambda:disagree)==raw


def test_a_short_glyph_is_not_a_column_divider():
    image=_test_pix([(68,42,53),(134,40,54)])
    raw=[_word_box('741035',28,193,36)]
    assert respect_column_rules(image,raw,lambda:pytest.fail('unexpected retry'))==raw


def test_a_genuine_rectangular_lattice_excludes_short_strokes_inside_a_number():
    frame=SimpleNamespace(bbox=(5,20,305,140),row_count=5,col_count=6)
    # The recorded short strokes cannot replace measured full-width rules.
    lines=[((x,20),(x,140))for x in (5,105,205,305)]
    lines.extend(((5,y),(305,y))for y in (20,50,80,110,140))
    lines.extend([((149,60),(149,82)),((154,62),(154,80))])
    fields=[field(24+i*100,28+j*30,(str(250+i+j) if i else 'Label'))
            for i in range(3)for j in range(4)]
    result=_verified_lattice(frame,lines,fields)
    assert (result.row_count,result.col_count)==(4,3)
    # With a real header merge, the interior line starts one row later.
    lines[1]=((105,50),(105,140))
    assert _verified_lattice(frame,lines,fields) is frame


def test_margin_cropped_scan_with_hidden_ocr_does_not_emit_duplicate_full_figure():
    with p.open() as doc:
        page = doc.new_page(width=595, height=842)
        # Image covers ~60% of page area (< 65% threshold) like a margin-cropped scan.
        scan_box = p.Rect(65, 80, 530, 725)
        img = Image.new('RGB', (465, 645), 'white')
        draw = ImageDraw.Draw(img)
        for i in range(6):
            y_pdf = 140 + i * 70
            y_img = int(y_pdf - scan_box.y0)
            # Draw thin character-like strokes directly under the hidden OCR text.
            for x in range(25, 155, 10):
                draw.rectangle((x, y_img - 11, x + 5, y_img + 1), fill='#222222')
        import io
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        page.insert_image(scan_box, stream=buf.getvalue())
        for i in range(6):
            page.insert_text((90, 140 + i * 70), f'Sample scanned OCR line {i + 1}', fontsize=12, render_mode=3)
        items, _warnings = page_layout(page, include_images=True, reflow=True)
        images = [item for item in items if item['kind'] == 'image']
        texts = [item for item in items if item['kind'] == 'text']
        assert len(texts) >= 1
        assert all((it['bbox'][2] - it['bbox'][0]) * (it['bbox'][3] - it['bbox'][1]) < scan_box.get_area() * 0.5
                   for it in images)
        assert images == []


def test_adaptive_scan_styles_scales_font_size_and_line_spacing_from_measured_body():
    def body_para(y, size, pitch, lines=3):
        return dict(kind='text', text='中文正文内容' * lines, scanned=True, size=size,
                    line_count=lines, bbox=(72, y, 520, y + pitch * lines), bold=False)

    # Dense small-font report (10pt / 15pt pitch)
    dense_pages = [dict(width=595, height=842, items=[
        body_para(80, 10.0, 15.0, 4),
        body_para(144, 10.0, 15.0, 4),
        body_para(208, 10.0, 15.0, 4),
    ])]
    dense = adaptive_scan_styles(dense_pages)
    assert dense['ScanBody'].size == 9.5
    assert 1.1 <= dense['ScanBody'].line_spacing <= 1.25
    assert dense['ScanBody'].after <= 2.0
    assert dense['ScanHeading3'].size > dense['ScanBody'].size

    # Large official document (15pt / 28pt pitch)
    large_pages = [dict(width=595, height=842, items=[
        body_para(80, 15.0, 28.0, 3),
        body_para(174, 15.0, 28.0, 3),
        body_para(268, 15.0, 28.0, 3),
    ])]
    large = adaptive_scan_styles(large_pages)
    assert large['ScanBody'].size == 14.0
    assert 1.4 <= large['ScanBody'].line_spacing <= 1.45
    assert large['ScanHeading3'].size > large['ScanBody'].size
    assert large['ScanHeading2'].size > large['ScanHeading3'].size

    # Condensed narrow font (tall 13.5pt box, dense 38 CJK chars across 448pt -> ~11.8pt advance)
    condensed_pages = [dict(width=595, height=842, items=[
        dict(kind='text', text='一' * 100, scanned=True, size=13.5, line_count=3,
             bbox=(72, 80, 520, 80 + 24 * 3), bold=False),
    ])]
    condensed = adaptive_scan_styles(condensed_pages)
    assert condensed['ScanBody'].size <= 11.5

    styles_xml = document_styles(reflow=True, scan_styles=large)
    body_style = next(el for el in styles_xml.findall(f'{W}style') if el.get(f'{W}styleId') == 'ScanBody')
    assert body_style.find(f'{W}rPr/{W}sz').get(f'{W}val') == '28'


def test_excerpted_folios_and_mirrored_running_headers_merge_into_single_section():
    # Excerpted pages 7, 8, (9 missed by OCR) with mirrored odd/even running standard headers.
    pages = [
        dict(width=595, height=842, items=[
            dict(kind='text', text='GB/T 18972—2017', size=10.5, bold=False, scanned=True, bbox=(440, 72, 535, 85)),
            dict(kind='text', text='正文第一页内容', size=10.0, bold=False, scanned=True, bbox=(72, 120, 520, 700)),
            dict(kind='text', text='-7-', size=12.0, bold=False, scanned=True, bbox=(450, 740, 495, 756)),
        ]),
        dict(width=595, height=842, items=[
            dict(kind='text', text='GB/T 18972-2017', size=10.5, bold=False, scanned=True, bbox=(60, 70, 155, 83)),
            dict(kind='text', text='正文第二页内容', size=10.0, bold=False, scanned=True, bbox=(72, 100, 520, 700)),
            dict(kind='text', text='—8—', size=12.0, bold=False, scanned=True, bbox=(100, 742, 145, 758)),
        ]),
        dict(width=595, height=842, items=[
            dict(kind='text', text='GB/T 18972—2017', size=10.5, bold=False, scanned=True, bbox=(440, 72, 535, 85)),
            dict(kind='text', text='正文第三页内容', size=10.0, bold=False, scanned=True, bbox=(72, 100, 520, 700)),
        ]),
    ]
    _identify_page_margins(pages, reflow=True)
    assert all(pg['items'][0].get('role') == 'header' for pg in pages)
    assert pages[0]['items'][2].get('role') == 'footer'
    assert pages[1]['items'][2].get('role') == 'footer'
    assert all(pg.get('folio_start') == 7 for pg in pages)
    assert pages[2]['running_folio']['text'] == '-9-'
    keys = {_section_key((i, pg)) for i, pg in enumerate(pages)}
    assert len(keys) == 1

    # Bare numeric excerpted folios (15, 16, 17) also collapse to one section starting at 15.
    bare_pages = [
        dict(width=595, height=842, items=[
            dict(kind='text', text=f'正文第 {i + 1} 页', size=10.0, bold=False, scanned=True, bbox=(72, 100, 520, 750)),
            dict(kind='text', text=str(15 + i), size=10.5, bold=False, scanned=True, bbox=(290, 780, 305, 795)),
        ])
        for i in range(3)
    ]
    _identify_page_margins(bare_pages, reflow=True)
    assert all(pg['items'][1].get('role') == 'footer' and pg.get('folio_start') == 15 for pg in bare_pages)
    assert len({_section_key((i, pg)) for i, pg in enumerate(bare_pages)}) == 1

    # Odd/even mirrored running headers carrying excerpted folios ('制度 - 81 -' / '-82- 制度')
    mirrored = [
        dict(width=595, height=842, items=[
            dict(kind='text', text='能源统计报表制度\t- 81 -' if i % 2 == 0 else f'-{81+i}-\t能源统计报表制度',
                 size=9.5, bold=False, scanned=True, bbox=(60, 42, 530, 56)),
            dict(kind='text', text=f'正文第 {i+1} 页', size=10.5, bold=False, scanned=True, bbox=(72, 110, 520, 740)),
        ])
        for i in range(4)
    ]
    mirrored[2]['items'][0]['text'] = '能源统计报表制度\t-83-'
    _identify_page_margins(mirrored, reflow=True)
    assert all(pg['items'][0].get('role') == 'header' and pg.get('folio_start') == 81 for pg in mirrored)
    assert len({_section_key((i, pg)) for i, pg in enumerate(mirrored)}) == 1
