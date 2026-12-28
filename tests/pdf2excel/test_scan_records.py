"""A recovered scan record must keep all its original fields together."""
from app.pdf2excel.scan_records import _block, _contents, recover_records


def field(x, y, text, w=40):
    return dict(kind='text', text=text, bbox=(x, y, x+w, y+12), size=9, positioned=True)


def test_split_year_table_preserves_missing_amount_and_signed_change():
    header = _block(1, [0, 65, 130, 195, 260],
                    [(0,20,['地点','Name','2021','2022']),
                     (20,40,['一','One','210','430']), (40,60,['二','Two','18','50'])], 2, 10)
    body = _block(1, [0, 65, 120, 130, 195, 260],
                  [(80,100,['四','Four','','1','2']), (100,120,['五','Five','','37','4']),
                   (120,145,['合计','Total','','300\n(-2.3)','486\n(+1.2)'])], 3, 10)
    for block in (header, body):
        block['table'].detection_strategy = 'alignment_grid'
    original = [header, field(4,64,'三'), field(74,64,'Three'), field(140,64,'34'), body]
    fixed = recover_records(None, original)
    assert _contents(fixed) == _contents(original)
    assert len(fixed) == 1
    cells = {(c.row,c.col): c.value for c in fixed[0]['table'].cells}
    assert cells[3,2] == 34 and cells[3,3] == ''
    assert cells[6,2] == 300 and cells[7,2] == '(-2.3)'
    assert recover_records(None, original[:-1] + [field(142,64,'19'), body]) == original[:-1] + [field(142,64,'19'), body]


def test_rates_share_the_ruled_row_and_two_unrelated_descriptions_stay_separate(monkeypatch):
    from types import SimpleNamespace
    from app.pdf2excel import raster_grid
    grid = [(y, 0, 300) for y in range(0, 141, 20)]
    monkeypatch.setattr(raster_grid, 'raster_grid_lines',
                        lambda page, horizontal_support: horizontal_support.extend(grid))
    page = SimpleNamespace(number=0, rect=SimpleNamespace(width=320))
    items = [field(10, 1, 'upper'), field(10, 8, 'limit')]
    for i in range(7):
        if i:
            items.append(field(10, i*20+3, 'group'))
        items.extend([field(160, i*20+4, '1.20%'), field(260, i*20+4, '2.00%')])
    recovered = recover_records(page, items)
    assert _contents(recovered) == _contents(items)
    assert len(recovered) == 1
    table = recovered[0]['table']
    assert table.row_count == 7
    assert table.cells[0].text == 'upper\nlimit'
    assert table.cells[1].value == .012 and table.cells[2].number_format == '0.00%'
    grid.clear()
    assert recover_records(page, items) is items


def test_wrapped_label_recheck_needs_agreement_and_protects_numbers():
    from types import SimpleNamespace
    from app.ocr.scan_digits import _wrapped_label
    original = 'a b c\ncomparison 10\nper year'
    def read(s, y):
        return SimpleNamespace(text=s, confidence=.995), SimpleNamespace(y0=y)
    readings = [read('adjusted earnings', 3), read('comparison 10', 14), read('per year', 26)]
    assert _wrapped_label(readings, original) == 'adjusted earnings\ncomparison 10\nper year'
    assert _wrapped_label(readings, original.replace('10', '11')) is None
    assert _wrapped_label(readings[:2], original) is None


def test_wrapped_description_and_partial_numeric_row_keep_column_positions():
    from types import SimpleNamespace
    from app.pdf2excel.scan_records import _coded_ledger
    page = SimpleNamespace(number=0)
    items = []
    for i in range(5):
        y = 12+i*32
        items.extend([field(10, y, f'003{i}AB'), field(65, y, 'Item'),
                      field(68, y+13, 'continued'), field(170, y+13, '10'),
                      field(280, y+13, '25')])
        if i != 2:
            items.append(field(225, y+13, '14'))
    grid, = _coded_ledger(page, items)
    cells = {(c.row,c.col): c.value for c in grid['table'].cells}
    assert cells[2,0] == '0032AB' and cells[2,1] == 'Item\ncontinued'
    assert cells[2,2] == 10 and cells[2,3] == '' and cells[2,4] == 25
    assert _contents([grid]) == _contents(items)
    assert not _coded_ledger(page, items[:9])


def test_only_matching_bilingual_quarters_can_split_a_compound_heading():
    from types import SimpleNamespace
    from app.pdf2excel.scan_records import _quarter_grid
    page = SimpleNamespace(number=1)
    positions = [160, 210, 260, 310]
    fields = [field(x, 20, '2025') for x in positions]
    fields += [field(x, 35, f'第{j}季') for j,x in enumerate(positions,1)]
    fields += [field(5, 50, '类别'), field(65, 50, 'Type'), field(160, 50, '1st qtr2nd qtr 3rd qtr 4th qtr', 190)]
    for y in (70, 90, 110):
        fields.extend([field(5, y, '合计'), field(65, y, 'Total')])
        fields.extend(field(x, y, v) for x,v in zip(positions, ('+2.0', '-0.3', '+1.2', '-9.6')))
    block, = _quarter_grid(page, fields)
    assert _contents([block]) == _contents(fields)
    values = [c.value for c in block['table'].cells]
    assert values[2] == '2025' and values[14:18] == ['1st qtr', '2nd qtr', '3rd qtr', '4th qtr']
    assert values[-4:] == [2, -.3, 1.2, -9.6]
    fields[4]['text'] = '第3季'
    assert not _quarter_grid(page, fields)
