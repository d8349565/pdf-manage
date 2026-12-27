"""Sparse-line retries must use stronger image evidence and preserve coordinates."""
from dataclasses import replace

from PIL import Image

from app.ocr.contracts import OCRLine
from app.ocr.service import retry_sparse_lines


def test_retry_requires_better_confidence_and_matching_region(tmp_path):
    image=tmp_path/'page.png';Image.new('RGB',(300,100),'white').save(image)
    line=OCRLine('ab        ',(20,20,180,40),(20,20,180,20,180,40,20,40),.6,0)
    good=OCRLine('Recovered content',(10,10,170,30),(10,10,170,10,170,30,10,30),.98,0)
    class Engine:
        def recognize(self,path,index,*,word_boxes):
            assert not word_boxes
            return [replace(good,confidence=.62),replace(good,bbox=(0,0,4,4)),good]
    result=retry_sparse_lines(Engine(),image,[line],0)
    assert result[0].text==good.text
    assert result[0].bbox==line.bbox and result[0].polygon==line.polygon


def test_ordinary_identifiers_do_not_trigger_rewriting(tmp_path):
    image=tmp_path/'page.png';Image.new('RGB',(300,100),'white').save(image)
    line=OCRLine('Code A1 0042',(20,20,180,40),(20,20,180,20,180,40,20,40),.65,0)
    class Engine:
        def recognize(self,*args,**kwargs):
            raise AssertionError('No retry for ordinary word separators or identifiers')
    assert retry_sparse_lines(Engine(),image,[line],0)==[line]


def test_duplicate_retry_boxes_keep_repeated_words_at_distinct_positions(tmp_path):
    image = tmp_path / 'page.png'
    Image.new('RGB', (300, 100), 'white').save(image)
    bad = OCRLine('ab        ', (20, 20, 180, 40), (20, 20, 180, 20, 180, 40, 20, 40), .6, 0)
    word = replace(bad, text='test', bbox=(36, 40, 72, 60), confidence=.98)

    class Engine:
        def recognize(self, *args, **kwargs):
            return [word, replace(word, confidence=.62), replace(word, bbox=(80, 40, 116, 60))]

    assert retry_sparse_lines(Engine(), image, [bad], 0)[0].text == 'test test'


def test_low_confidence_sparse_line_uses_geometry_even_without_many_spaces(tmp_path):
    image=tmp_path/'page.png';Image.new('RGB',(1000,100),'white').save(image)
    line=OCRLine('Ab c d ef',(20,20,900,40),(20,20,900,20,900,40,20,40),.65,0)
    candidate=OCRLine('Longer recognized words from the actual crop',(10,10,890,30),
                      (10,10,890,10,890,30,10,30),.97,0)
    class Engine:
        def recognize(self,*args,**kwargs):return [candidate]
    assert retry_sparse_lines(Engine(),image,[line],0)[0].text==candidate.text


def test_sparse_retry_does_not_join_widely_spaced_amount_to_label(tmp_path):
    from PIL import ImageDraw, ImageOps

    path = tmp_path / 'columns.png'
    image = Image.new('RGB', (520, 90), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((12, 25, 54, 44), fill='black')
    draw.rectangle((390, 25, 479, 44), fill='black')
    image.save(path)
    original = OCRLine('利润          -120.0', (10, 25, 480, 45),
                       (10, 25, 480, 25, 480, 45, 10, 45), .80, 0)

    class Reader:
        def __init__(self, amount):
            self.amount = amount

        def recognize(self, path, index, *, word_boxes):
            with Image.open(path) as sheet:
                ink = ImageOps.invert(sheet.convert('L'))
            # The batched reader receives two separate, vertically stacked crops.
            mid = ink.height // 2
            top = ink.crop((0, 0, ink.width, mid)).getbbox()
            x, y, r, b = ink.crop((0, mid, ink.width, ink.height)).getbbox()
            return [replace(original, text='利润', bbox=top, confidence=.99),
                    replace(original, text=self.amount, bbox=(x, y+mid, r, b+mid), confidence=.98)]

    assert retry_sparse_lines(Reader('-120.0'), path, [original], 0) == [original]
    result = retry_sparse_lines(Reader('-120.00'), path, [original], 0)
    assert [line.text for line in result] == ['利润', '-120.00']
    assert [line.bbox for line in result] == [(12, 25, 55, 45), (390, 25, 480, 45)]
    assert result[1].polygon == (390, 25, 480, 25, 480, 45, 390, 45)
