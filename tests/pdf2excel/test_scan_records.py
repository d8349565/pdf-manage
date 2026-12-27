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
