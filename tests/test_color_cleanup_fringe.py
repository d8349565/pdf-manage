"""Compression fringes must be tested against blank answers, not the old mask."""
from io import BytesIO
import json
import os
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw
import pytest

from app.colorcleanup import CleanupSettings, CleanupZones, clean_image, erasure_mask, zone_masks


def compressed_answers():
    image = Image.new('RGB', (960, 720), 'white')
    draw = ImageDraw.Draw(image)
    draw.text((40, 35), 'Question 1: (12 + 38) / 5 = ____', fill='black', font_size=25)
    draw.line((40, 100, 850, 100), fill='black', width=1)
    draw.text((100, 155), '10 - 4 = 6', fill=(165, 9, 25), font_size=48)
    draw.text((180, 330), '12 / 3 = 4', fill=(232, 139, 151), font_size=48)
    draw.text((80, 560), 'PRINT / KEEP', fill=(205, 20, 35), font_size=28)
    draw.text((550, 560), 'blue / KEEP', fill=(30, 65, 195), font_size=28)
    # The near-black colored dots are compression-like pen tips, not black text.
    tips = [(x, y) for y in range(155, 230) for x in range(100, 430)
            if image.getpixel((x, y)) == (165, 9, 25)]
    tip_x, tip_y = max(tips, key=lambda point: point[1])
    draw.point((tip_x, tip_y + 1), fill=(23, 0, 2))
    stream = BytesIO()
    image.save(stream, format='WEBP', quality=66)
    return Image.open(BytesIO(stream.getvalue())).convert('RGB'), (tip_x, tip_y + 1)


def test_compressed_handwritten_answers_leave_no_visible_fringe(tmp_path):
    image, (x, y) = compressed_answers()
    zones = CleanupZones(erased=(((x - 3) / image.width, (y - 3) / image.height,
                                  (x + 4) / image.width, (y + 4) / image.height),))
    result, mask = clean_image(image, CleanupSettings(remove_fringe=True), erase=erasure_mask(image.size, zones))
    result.save(tmp_path / 'cleaned.png')
    for box in ((75, 140, 420, 225), (155, 315, 490, 400)):
        pixels = list(result.crop(box).get_flattened_data())
        assert not [rgb for rgb in pixels if min(rgb) < 245], 'Colored / gray / dark pen fringe still visible'


def test_fringe_cleanup_keeps_black_symbols_blue_and_explicit_protection():
    image, _ = compressed_answers()
    allowed, protected = zone_masks(image.size, CleanupZones(protected=((.04, .76, .45, .86),)))
    result, mask = clean_image(image, CleanupSettings(remove_fringe=True), allowed=allowed)
    diff = ImageChops.difference(image, result)
    assert not ImageChops.multiply(diff, Image.merge('RGB', [ImageChops.invert(mask)] * 3)).getbbox()
    assert not ImageChops.multiply(diff, Image.merge('RGB', [protected] * 3)).getbbox()
    assert image.crop((30, 25, 880, 115)).tobytes() == result.crop((30, 25, 880, 115)).tobytes()
    assert image.crop((535, 550, 880, 610)).tobytes() == result.crop((535, 550, 880, 610)).tobytes()


@pytest.mark.parametrize('fringe', [False, True])
def test_manual_eraser_is_explicit_scoped_and_protected(fringe):
    image = Image.new('RGB', (240, 240), 'white')
    ImageDraw.Draw(image).rectangle((20, 20, 220, 220), fill='black')
    zones = CleanupZones(region=(.1, .1, .7, .8), protected=((.3, .3, .4, .4),), erased=((.15, .15, .9, .9),))
    allowed, protected = zone_masks(image.size, zones)
    result, mask = clean_image(image, CleanupSettings(remove_fringe=fringe), allowed=allowed,
                               erase=erasure_mask(image.size, zones))
    assert result.getpixel((50, 50)) == (255, 255, 255)
    assert result.getpixel((80, 80)) == (0, 0, 0)
    assert result.getpixel((210, 210)) == (0, 0, 0)
    diff = ImageChops.difference(image, result)
    assert not ImageChops.multiply(diff, Image.merge('RGB', [protected] * 3)).getbbox()
    assert not ImageChops.multiply(diff, Image.merge('RGB', [ImageChops.invert(allowed)] * 3)).getbbox()


def test_authorized_real_sample_has_no_visible_answer_marks(tmp_path):
    source = os.environ.get('ZHIXU_COLOR_CLEANUP_SAMPLE')
    regions = os.environ.get('ZHIXU_COLOR_CLEANUP_BLANK_REGIONS')
    if not source or not regions:
        pytest.skip('Real sample is opt-in and is never stored in the public repository')
    source = Path(source)
    original = source.read_bytes()
    image = Image.open(source).convert('RGB')
    erased = json.loads(os.environ.get('ZHIXU_COLOR_CLEANUP_ERASE_REGIONS', '[]'))
    zones = CleanupZones(erased=tuple(tuple(value / (image.width if i % 2 == 0 else image.height)
        for i, value in enumerate(box)) for box in erased))
    automatic, _ = clean_image(image, CleanupSettings(remove_fringe=True))
    automatic.save(tmp_path / 'real-automatic.png')
    result, mask = clean_image(image, CleanupSettings(remove_fringe=True), erase=erasure_mask(image.size, zones))
    result.save(tmp_path / 'real-cleaned.png')
    mask.save(tmp_path / 'real-mask.png')
    report = []
    for box in json.loads(regions):
        pixels = list(result.crop(tuple(box)).get_flattened_data())
        visible = sum(min(rgb) < 245 for rgb in pixels)
        report.append({'box': box, 'remaining_visible_pixels': visible})
    (tmp_path / 'real-result.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    assert all(item['remaining_visible_pixels'] == 0 for item in report), report
    printed_regions = json.loads(os.environ.get('ZHIXU_COLOR_CLEANUP_PRINTED_REGIONS', '[]'))
    printed_report = []
    for box in printed_regions:
        before = image.crop(tuple(box))
        after = result.crop(tuple(box))
        originals = list(before.get_flattened_data())
        old_gray = list(before.convert('L').get_flattened_data())
        new_gray = list(after.convert('L').get_flattened_data())
        lost = sum(max(rgb) - min(rgb) <= 6 and gray < 160 and after_gray != gray
                   for rgb, gray, after_gray in zip(originals, old_gray, new_gray))
        added = sum(old >= 160 and new < 160 for old, new in zip(old_gray, new_gray))
        printed_report.append({'box': box, 'changed_black_pixels': lost, 'added_black_pixels': added})
    (tmp_path / 'real-printed-result.json').write_text(json.dumps(printed_report, indent=2), encoding='utf-8')
    assert not any(item['changed_black_pixels'] or item['added_black_pixels'] for item in printed_report), printed_report
    # Exercise the application's actual PDF edit and subprocess export, too.
    from PyQt6.QtWidgets import QApplication
    import pymupdf as p
    from app.colorcleanup import prepare_cleanup
    from app.pdfio import PdfStore
    from app.pdfworker import write_pdf
    application = QApplication.instance() or QApplication([])
    store = PdfStore()
    try:
        pages = store.load(str(source))
        changes = prepare_cleanup(store, pages, [0], CleanupSettings(remove_fringe=True), zones={0: zones})
        output = tmp_path / 'real-cleaned.pdf'
        write_pdf(store, [changes.get(i, ref) for i, ref in enumerate(pages)], str(output))
        with p.open(output) as document:
            pix = p.Pixmap(document, document[0].get_images()[0][0])
            assert (pix.width, pix.height) == image.size
            assert pix.samples == result.tobytes()
    finally:
        store.close_all()
    assert source.read_bytes() == original


def test_colored_page_edges_do_not_protect_the_answer_between_them():
    image = Image.new('RGB', (320, 180), (218, 215, 216))
    draw = ImageDraw.Draw(image)
    for x in (0, 310):
        draw.rectangle((x, 0, x + 9, 179), fill=(60, 156, 198))
    draw.line((50, 88, 270, 88), fill=(72, 56, 59), width=2)
    draw.line((104, 61, 127, 113), fill=(175, 92, 108), width=3)
    draw.line((193, 61, 216, 113), fill=(185, 75, 100), width=3)
    draw.rectangle((155, 65, 173, 78), fill=(162, 163, 161))
    result, mask = clean_image(image, CleanupSettings(remove_fringe=True))
    for x in (104, 193):
        assert mask.getpixel((x, 61)) and result.getpixel((x, 61)) == (218, 215, 216)
    for box in ((0, 0, 10, 180), (310, 0, 320, 180), (155, 65, 174, 79), (100, 88, 112, 90)):
        assert result.crop(box).tobytes() == image.crop(box).tobytes()


@pytest.mark.parametrize('tolerance,faint', [(30, 45), (100, 94)])
def test_muted_handwriting_on_gray_paper_keeps_rules_and_equals_sign(tolerance, faint):
    paper = (185, 183, 184)
    image = Image.new('RGB', (420, 210), paper)
    draw = ImageDraw.Draw(image)
    draw.rectangle((25, 28, 390, 155), outline=(72, 56, 59), width=2)
    draw.line((45, 88, 58, 88), fill=(57, 48, 51), width=2)
    draw.line((45, 94, 58, 94), fill=(57, 48, 51), width=2)
    draw.text((60, 72), '13', (114, 102, 106), font_size=38)
    draw.text((191, 72), '5', (85, 72, 76), font_size=38)
    draw.line((285, 93, 370, 93), fill=(74, 63, 67), width=2)
    allowed, _ = zone_masks(image.size, CleanupZones(protected=((.65, .3, .9, .65),)))
    result, _ = clean_image(image, CleanupSettings(tolerance=tolerance, faint=faint, remove_fringe=True),
                            allowed=allowed)
    for box in ((62, 70, 114, 120), (186, 70, 223, 120)):
        assert result.crop(box).getextrema() == tuple((v, v) for v in paper)
    for box in ((44, 85, 60, 99), (25, 28, 391, 30), (285, 90, 371, 98)):
        assert result.crop(box) == image.crop(box)


@pytest.mark.parametrize('scale', [1, 3])
@pytest.mark.parametrize('compressed', [False, True])
@pytest.mark.parametrize('paper,selected,muted,other', [
    ((234, 220, 207), (25, 70, 205), (86, 91, 112), (184, 35, 26)),
    ((188, 203, 212), (206, 32, 54), (122, 94, 96), (38, 68, 186)),
    ((238, 238, 238), (35, 166, 80), (89, 114, 95), (162, 44, 145)),
])
def test_cleanup_adapts_to_paper_cast_resolution_and_target_hue(scale, compressed, paper, selected, muted, other):
    def box(*coords):
        return tuple(c * scale for c in coords)

    def encode(image):
        if not compressed:
            return image
        stream = BytesIO()
        image.save(stream, 'JPEG', quality=80)
        return Image.open(BytesIO(stream.getvalue())).convert('RGB')

    image = Image.new('RGB', box(360, 245), paper)
    draw = ImageDraw.Draw(image)
    draw.text(box(20, 15), 'Print  2 x 6 =', (38,)*3, font_size=21*scale)
    draw.line(box(16, 64, 338, 64), (66,)*3, width=scale)
    draw.line(box(16, 64, 16, 226), (66,)*3, width=scale)
    draw.text(box(59, 183), 'Keep', other, font_size=24*scale)
    blank = encode(image.copy())
    ink = tuple(round(c * p / paper[1]) for c, p in zip(muted, paper))
    draw.text(box(65, 98), 'Check', ink, font_size=31*scale)
    original = encode(image)
    cleaned, _ = clean_image(original, CleanupSettings(color=selected, remove_fringe=True))
    region = box(45, 88, 184, 144)

    def error(im):
        return sum(ImageChops.difference(im.crop(region), blank.crop(region)).convert('L').get_flattened_data())

    assert error(cleaned) < error(original) * .2
    for area in (box(12, 8, 232, 73), box(10, 60, 24, 226), box(40, 173, 176, 233)):
        diff = ImageChops.difference(cleaned.crop(area), original.crop(area))
        assert diff.convert('L').getextrema()[1] < 25
