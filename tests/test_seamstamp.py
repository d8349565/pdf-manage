"""Reconstruct generated transparent seal slices after save and rotation."""
import base64
import hashlib
import io

import pymupdf as p
import pytest
from PIL import Image, ImageChops, ImageDraw
from PyQt6.QtWidgets import QApplication

from app.output import OperationCancelled
from app.pdfio import PdfError, PdfStore
from app.seamstamp import (date_label, edge_travel, list_groups, move_travel, page_delta, prepare_group,
                           resize_delta, resize_travel, slice_rect, stamp_date, stamp_layout)
from app.workspace import Workspace


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def seal_image():
    image = Image.new('RGBA', (120, 80), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    for x in range(120):
        draw.line((x, 3, x, 76), fill=(x * 2, 30, 240 - x * 2, 255))
    draw.rectangle((20, 25, 100, 55), fill=(0, 0, 0, 0))
    draw.rectangle((3, 3, 12, 12), fill=(0, 180, 0, 255))
    stream = io.BytesIO()
    image.save(stream, format='PNG')
    return image, base64.b64encode(stream.getvalue()).decode('ascii')


def create_pages(path, count):
    with p.open() as doc:
        for index in range(count):
            page = doc.new_page(width=300 + index * 20, height=400 + index * 20)
            page.draw_rect(page.rect, fill=(.8, .9, 1), color=None)
            page.insert_text((45, 85), f'Generated page {index + 1}')
            page.set_cropbox(p.Rect(10, 20, page.rect.width - 10, page.rect.height - 20))
            page.set_rotation(index % 4 * 90)
        doc.save(path)


@pytest.mark.parametrize('edge', ['left', 'right', 'top', 'bottom'])
@pytest.mark.parametrize('mode,count', [('seam', 2), ('seam', 4), ('seam', 5), ('per_page', 1), ('per_page', 4)])
def test_seal_image_with_alpha_on_mixed_rotated_pages(tmp_path, qapp, edge, mode, count):
    path, output = tmp_path / 'generated.pdf', tmp_path / 'sealed.pdf'
    create_pages(path, count)
    original_hash = hashlib.sha256(path.read_bytes()).digest()
    original_image, encoded = seal_image()
    options = dict(image=encoded, width=120, height=80, edge=edge, position=.5)
    if mode == 'per_page':
        options['mode'] = mode
    store = PdfStore()
    try:
        refs = store.load(str(path))
        changes = prepare_group(store, refs, range(count), options, 'zhixu-seam-generated')
        ws = Workspace()
        ws.open_replace(refs, str(path))
        ws.edit_pages(changes, '骑缝章')
        with pytest.raises(PdfError, match='副本'):
            store.write(ws.pages, str(path))
        store.write(ws.pages, str(output))
        with p.open(output) as doc:
            for index, page in enumerate(doc):
                width, height = page.rect.width, page.rect.height
                area, fraction = slice_rect(120, 80, count, index, edge, .5, width, height, mode=mode)
                if mode == 'per_page':
                    assert fraction == (0, 0, 1, 1)
                    assert area.width == pytest.approx(120) and area.height == pytest.approx(80)
                pixels = page.get_pixmap(clip=area, alpha=False)
                actual = Image.frombytes('RGB', (pixels.width, pixels.height), pixels.samples)
                crop = (fraction[0] * 120, fraction[1] * 80, fraction[2] * 120, fraction[3] * 80)
                expected_rgba = original_image.crop(tuple(round(v) for v in crop))
                expected = Image.new('RGB', expected_rgba.size, (204, 229, 255))
                expected.paste(expected_rgba, mask=expected_rgba.getchannel('A'))
                if actual.size != expected.size:
                    expected = expected.resize(actual.size)
                # Exclude antialiased slice edges; compare every interior pixel.
                diff = ImageChops.difference(actual, expected).crop((2, 2, actual.width - 2, actual.height - 2))
                error = sum(sum(channel * count for channel, count in enumerate(diff.histogram()[i:i + 256]))
                            for i in (0, 256, 512)) / max(1, diff.width * diff.height * 3)
                assert error < 5, (edge, index, error)
                assert f'Generated page {index + 1}' in page.get_text()
                assert len(list(page.annots())) == 1
        group = list_groups(store, store.load(str(output)))['zhixu-seam-generated']
        assert group.get('mode', 'seam') == mode
        assert group['members'] == list(range(count)) and group['count'] == count
        assert hashlib.sha256(path.read_bytes()).digest() == original_hash
        ws.undo_stack.undo()
        assert ws.pages == refs
        ws.undo_stack.redo()
        assert ws.pages == [changes[i] for i in range(count)]
    finally:
        store.close_all()


@pytest.mark.parametrize('initial_mode,updated_mode,indices', [
    ('seam', 'seam', [1, 3, 4]), ('seam', 'per_page', [2]),
    ('per_page', 'seam', [1, 3, 4]), ('per_page', 'per_page', [2]),
])
def test_saved_group_can_change_mode_range_and_be_deleted(tmp_path, qapp, initial_mode, updated_mode, indices):
    path, output, updated = (tmp_path / name for name in ('generated.pdf', 'sealed.pdf', 'updated.pdf'))
    create_pages(path, 5)
    _, encoded = seal_image()
    options = dict(image=encoded, width=120, height=80, edge='right', position=.4)
    if initial_mode == 'per_page':
        options['mode'] = initial_mode
    store = PdfStore()
    try:
        refs = store.load(str(path))
        changes = prepare_group(store, refs, [0, 1, 2, 3], options, 'zhixu-seam-generated')
        store.write([changes.get(i, ref) for i, ref in enumerate(refs)], str(output))
        reopened = store.load(str(output))
        group = list_groups(store, reopened)['zhixu-seam-generated']
        assert group['image'] == encoded
        assert group['members'] == [0, 1, 2, 3]
        assert group.get('mode', 'seam') == initial_mode
        changes = prepare_group(store, reopened, indices, dict(options, edge='top', mode=updated_mode),
                                group['group'], previous=group['members'])
        pages = [changes.get(i, ref) for i, ref in enumerate(reopened)]
        store.write(pages, str(updated))
        with p.open(updated) as doc:
            assert [len(list(page.annots() or ())) for page in doc] == [int(i in indices) for i in range(5)]
            for index in indices:
                page = doc[index]
                area = next(page.annots()).rect * page.rotation_matrix
                assert area.width == pytest.approx(120, abs=.002)
                assert area.height == pytest.approx(80 if updated_mode == 'per_page' else 80 / len(indices), abs=.002)
        pages = store.load(str(updated))
        groups = list_groups(store, pages)
        assert groups[group['group']]['mode'] == updated_mode
        assert groups[group['group']]['members'] == indices
        changes = prepare_group(store, pages, [], {}, group['group'], previous=groups[group['group']]['members'], remove=True)
        assert not list_groups(store, [changes.get(i, ref) for i, ref in enumerate(pages)])
    finally:
        store.close_all()


def test_cancel_single_page_and_oversize_leave_workspace_unchanged(tmp_path, qapp):
    path = tmp_path / 'generated.pdf'
    create_pages(path, 4)
    _, encoded = seal_image()
    options = dict(image=encoded, width=120, height=80, edge='right', position=.5)
    store = PdfStore()
    try:
        pages = store.load(str(path))
        ws = Workspace()
        ws.open_replace(pages, str(path))
        with pytest.raises(ValueError, match='至少两页'):
            prepare_group(store, pages, [0], options, 'generated')
        with pytest.raises(ValueError, match='至少选择一页'):
            prepare_group(store, pages, [], dict(options, mode='per_page'), 'generated')
        with pytest.raises(ValueError, match='超出'):
            prepare_group(store, pages, [0], dict(options, mode='per_page', width=300), 'generated')
        with pytest.raises(ValueError, match='超出'):
            prepare_group(store, pages, [0, 1], dict(options, height=10000), 'generated')
        calls = []
        def progress(*args):
            calls.append(args)
        with pytest.raises(OperationCancelled):
            prepare_group(store, pages, range(4), options, 'generated', progress=progress, cancel=lambda: bool(calls))
        assert ws.pages == pages and not ws.dirty
        assert not list_groups(store, ws.pages)
    finally:
        store.close_all()


def test_many_narrow_slices_remain_one_manageable_group(tmp_path, qapp):
    path, output = tmp_path / 'many-generated.pdf', tmp_path / 'many-sealed.pdf'
    create_pages(path, 64)
    _, encoded = seal_image()
    store = PdfStore()
    try:
        pages = store.load(str(path))
        options = dict(image=encoded, width=120, height=80, edge='right', position=.5)
        changes = prepare_group(store, pages, range(64), options, 'zhixu-seam-many')
        store.write([changes[i] for i in range(64)], str(output))
        reopened = store.load(str(output))
        group = list_groups(store, reopened)['zhixu-seam-many']
        assert group['members'] == list(range(64)) and group['count'] == 64
        with p.open(output) as doc:
            for page in doc:
                annot = next(page.annots())
                area = annot.rect * page.rotation_matrix
                assert area.width == pytest.approx(120 / 64, abs=.002)
                assert area.x1 == pytest.approx(page.rect.width, abs=.002)
    finally:
        store.close_all()


@pytest.mark.parametrize('edge', ['left', 'right', 'top', 'bottom'])
@pytest.mark.parametrize('position', [0, .37, 1])
@pytest.mark.parametrize('page', [(280, 360), (500, 320), (420, 420)])
def test_legacy_edge_placement_matches_free_travel_on_every_page_size(edge, position, page):
    x, y = edge_travel(edge, position)
    edge_area, edge_clip = slice_rect(80, 50, 1, 0, edge, position, *page, mode='per_page')
    free_area, free_clip = slice_rect(80, 50, 1, 0, edge, position, *page, mode='per_page',
                                      placement='free', x=x, y=y)
    assert edge_clip == free_clip == (0, 0, 1, 1)
    assert (free_area.x0, free_area.y0, free_area.x1, free_area.y1) == pytest.approx(
        (edge_area.x0, edge_area.y0, edge_area.x1, edge_area.y1))


def test_drag_delta_matches_pdf_rect_at_every_widget_scale():
    base = page_delta(20, 30, 200, 300, 400, 600)
    scaled = page_delta(30, 45, 300, 450, 400, 600)
    assert base == pytest.approx(scaled)
    x, y = move_travel(.5, .5, *base, 400, 600, 80, 40)
    start, _ = slice_rect(80, 40, 1, 0, 'right', .5, 400, 600, mode='per_page', placement='free', x=.5, y=.5)
    moved, _ = slice_rect(80, 40, 1, 0, 'right', .5, 400, 600, mode='per_page', placement='free', x=x, y=y)
    assert (moved.x0 - start.x0, moved.y0 - start.y0) == pytest.approx(base)
    nx, ny, width, height = resize_travel(.3, .4, 80, 40, 20, 400, 600, .5, minimum=10, maximum=1000)
    assert height == pytest.approx(width * .5)
    assert (400 - width) * nx == pytest.approx((400 - 80) * .3)
    assert (600 - height) * ny == pytest.approx((600 - 40) * .4)


def test_corner_resize_projects_drag_onto_the_stamp_diagonal():
    aspect = .5
    # A mostly downward drag used to contribute only its tiny horizontal part.
    assert resize_delta(2, 40, aspect) == pytest.approx((2 + 40 * aspect) / (1 + aspect * aspect))
    assert resize_delta(2, 40, aspect) > 10
    # Movement along the corner diagonal changes the width by the horizontal component.
    assert resize_delta(24, 24 * aspect, aspect) == pytest.approx(24)
    assert resize_delta(-18, -18 * aspect, aspect) == pytest.approx(-18)
    assert resize_delta(30, 30, 1) == pytest.approx(30)
    delta = resize_delta(0, 36, 1)
    nx, ny, width, height = resize_travel(.25, .4, 80, 80, delta, 400, 600, 1, minimum=10, maximum=1000)
    assert width == pytest.approx(80 + delta) and height == pytest.approx(width)
    assert (400 - width) * nx == pytest.approx((400 - 80) * .25)
    assert (600 - height) * ny == pytest.approx((600 - 80) * .4)


def test_free_stamp_persists_on_rotated_pages_of_different_sizes(tmp_path, qapp):
    path, output = tmp_path / 'generated.pdf', tmp_path / 'placed.pdf'
    create_pages(path, 3)
    original, encoded = seal_image()
    options = dict(image=encoded, width=90, height=60, edge='right', position=.5,
                   mode='per_page', placement='free', x=.2, y=.75)
    store = PdfStore()
    try:
        refs = store.load(str(path))
        changes = prepare_group(store, refs, range(3), options, 'zhixu-seam-free')
        ws = Workspace()
        ws.open_replace(refs, str(path))
        ws.edit_pages(changes, '盖章')
        store.write(ws.pages, str(output))
        with p.open(output) as doc:
            for index, page in enumerate(doc):
                width, height = page.rect.width, page.rect.height
                area, fraction = slice_rect(90, 60, 3, index, 'right', .5, width, height,
                                             mode='per_page', placement='free', x=.2, y=.75)
                assert fraction == (0, 0, 1, 1)
                assert area.x0 > 1 and area.y0 > 1
                assert area.x1 < width - 1 and area.y1 < height - 1
                pixels = page.get_pixmap(clip=area, alpha=False)
                actual = Image.frombytes('RGB', (pixels.width, pixels.height), pixels.samples)
                expected_rgba = original.resize((pixels.width, pixels.height))
                expected = Image.new('RGB', expected_rgba.size, (204, 229, 255))
                expected.paste(expected_rgba, mask=expected_rgba.getchannel('A'))
                diff = ImageChops.difference(actual, expected).crop((2, 2, actual.width - 2, actual.height - 2))
                error = sum(sum(channel * count for channel, count in enumerate(diff.histogram()[i:i + 256]))
                            for i in (0, 256, 512)) / max(1, diff.width * diff.height * 3)
                assert error < 5, (index, error, page.rotation)
        group = list_groups(store, store.load(str(output)))['zhixu-seam-free']
        assert group['placement'] == 'free' and group['mode'] == 'per_page'
        assert group['x'] == pytest.approx(.2) and group['y'] == pytest.approx(.75)
        assert group['members'] == [0, 1, 2]
        ws.undo_stack.undo()
        assert ws.pages == refs
        ws.undo_stack.redo()
        assert ws.pages == [changes[i] for i in range(3)]
    finally:
        store.close_all()


@pytest.mark.parametrize('position,style,label', [
    ('below', 'cn', '2024年2月29日'), ('right', 'dash', '2024-02-29'), ('below', 'dot', '2024.02.29')])
def test_dated_stamp_roundtrip_and_fix_only_selected_group(tmp_path, qapp, position, style, label):
    src, marked, fixed = (tmp_path / name for name in ('source.pdf', 'marked.pdf', 'fixed.pdf'))
    create_pages(src, 4)
    store = PdfStore()
    _, encoded = seal_image()
    options = dict(mode='per_page', placement='free', x=.8, y=.75, width=90, height=60,
                   date='2024-02-29', date_format=style, date_position=position, image=encoded)
    assert stamp_date(options) == label
    full_w, full_h, date_box = stamp_layout(90, 60, label, position)
    assert date_box.y0 > 60 if position == 'below' else date_box.x0 > 90
    try:
        pages = store.load(str(src))
        other = dict(image=encoded, width=30, height=20, mode='per_page', placement='free', x=.05, y=.05)
        pages[0] = prepare_group(store, pages, [0], other, 'other')[0]
        edits = prepare_group(store, pages, range(4), options, 'dated')
        store.write([edits[i] for i in range(4)], str(marked))
        reopened = store.load(str(marked))
        saved = list_groups(store, reopened)['dated']
        assert saved['members'] == list(range(4)) and saved['date_position'] == position
        assert stamp_date(saved) == label and saved['image'] == encoded
        changes = prepare_group(store, reopened, range(4), dict(options, fixed=True), 'dated',
                                previous=saved['members'])
        ws = Workspace()
        ws.open_replace(reopened, str(marked))
        ws.edit_pages(changes, '固定到页面')
        assert list_groups(store, ws.pages).keys() == {'other'}
        ws.undo_stack.undo()
        assert list_groups(store, ws.pages).keys() == {'other', 'dated'}
        ws.undo_stack.redo()
        with pytest.raises(PdfError, match='副本'):
            store.write(ws.pages, str(marked))
        store.write(ws.pages, str(fixed))
        assert list_groups(store, store.load(str(fixed))).keys() == {'other'}
        with p.open(marked) as before, p.open(fixed) as after:
            for index, page in enumerate(after):
                assert f'Generated page {index+1}' in page.get_text()
                assert len(list(page.annots())) == int(index == 0)
                area, _ = slice_rect(full_w, full_h, 4, index, 'right', .5, page.rect.width,
                                     page.rect.height, mode='per_page', placement='free', x=.8, y=.75)
                def render(source, box, annots):
                    pix = source.get_pixmap(clip=box, matrix=p.Matrix(3, 3), annots=annots)
                    return Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
                original = render(before[index], area, True)
                result = render(page, area, False)
                diff = ImageChops.difference(result, original).convert('L')
                assert sum(i * count for i, count in enumerate(diff.histogram())) < 2 * diff.width * diff.height
                pixels = render(page, date_box + (area.x0, area.y0, area.x0, area.y0), False)
                assert pixels.convert('L').getextrema()[0] < 80
    finally:
        store.close_all()


def test_fixed_seam_has_no_editable_stamp_or_extra_asset(tmp_path, qapp):
    src, fixed = tmp_path / 'source.pdf', tmp_path / 'fixed.pdf'
    create_pages(src, 4)
    store = PdfStore()
    _, encoded = seal_image()
    options = dict(image=encoded, width=120, height=80, edge='right', position=.5, fixed=True)
    try:
        pages = store.load(str(src))
        edits = prepare_group(store, pages, range(4), options, 'seal')
        store.write([edits[i] for i in range(4)], str(fixed))
        assert not list_groups(store, store.load(str(fixed)))
        with p.open(fixed) as doc:
            for page in doc:
                assert not list(page.annots()) and page.get_image_info()
            assert all('ZhiXuSeam' not in doc.xref_object(x) for x in range(1, doc.xref_length()))
        with pytest.raises(ValueError):
            stamp_date(dict(options, date='2024-02-29', date_position='below', date_format='cn'))
        with pytest.raises(ValueError):
            date_label('2023-02-29', 'cn')
    finally:
        store.close_all()


def test_fixing_existing_stamp_keeps_other_page_objects(tmp_path, qapp):
    src, marked, fixed = (tmp_path / name for name in ('form.pdf', 'marked.pdf', 'fixed.pdf'))
    with p.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 50), 'Selectable text')
        page.add_text_annot((50, 80), 'Keep this comment')
        page.insert_link({'kind': p.LINK_URI, 'uri': 'https://example.com/', 'from': p.Rect(40, 30, 120, 50)})
        field = p.Widget()
        field.field_type = p.PDF_WIDGET_TYPE_TEXT
        field.field_name, field.field_value = 'reference', 'Editable'
        field.rect = p.Rect(40, 110, 200, 130)
        page.add_widget(field)
        doc.save(src)
    store = PdfStore()
    _, encoded = seal_image()
    options = dict(mode='per_page', placement='free', x=.5, y=.5, width=90, height=60, image=encoded)
    try:
        pages = store.load(str(src))
        old = prepare_group(store, pages, [0], options, 'old')
        store.write([old[0]], str(marked))
        reopened = store.load(str(marked))
        options.update(fixed=True, date='2027-01-01', date_position='below', date_format='cn')
        changes = prepare_group(store, reopened, [0], options, 'old', previous=[0])
        store.write([changes[0]], str(fixed))
        with p.open(fixed) as doc:
            page = doc[0]
            assert 'Selectable text' in page.get_text()
            assert [a.info['content'] for a in page.annots()] == ['Keep this comment']
            assert [f.field_value for f in page.widgets()] == ['Editable']
            assert [link['uri'] for link in page.get_links()] == ['https://example.com/']
            assert all('ZhiXuSeam' not in doc.xref_object(x) for x in range(1, doc.xref_length()))
            assert all(doc.xref_stream(x) != base64.b64decode(encoded)
                       for x in range(1, doc.xref_length()) if doc.xref_is_stream(x))
    finally:
        store.close_all()


def test_legacy_edge_metadata_loads_displays_and_deletes(tmp_path, qapp):
    path, output = tmp_path / 'generated.pdf', tmp_path / 'legacy.pdf'
    create_pages(path, 3)
    _, encoded = seal_image()
    options = dict(image=encoded, width=120, height=80, edge='left', position=.25, mode='per_page')
    store = PdfStore()
    try:
        refs = store.load(str(path))
        changes = prepare_group(store, refs, [0, 2], options, 'zhixu-seam-legacy')
        store.write([changes.get(i, ref) for i, ref in enumerate(refs)], str(output))
        pages = store.load(str(output))
        group = list_groups(store, pages)['zhixu-seam-legacy']
        assert 'placement' not in group and 'x' not in group and 'y' not in group
        assert group['edge'] == 'left' and group['position'] == pytest.approx(.25)
        assert group['members'] == [0, 2]
        with p.open(output) as doc:
            for index in (0, 2):
                page = doc[index]
                area, _ = slice_rect(120, 80, 2, 0 if index == 0 else 1, 'left', .25,
                                     page.rect.width, page.rect.height, mode='per_page')
                assert area.x0 == pytest.approx(0, abs=.01)
                shown = next(page.annots()).rect * page.rotation_matrix
                assert shown.x0 == pytest.approx(area.x0, abs=.02)
                assert shown.y0 == pytest.approx(area.y0, abs=.02)
        removed = prepare_group(store, pages, [], {}, group['group'], previous=group['members'], remove=True)
        assert not list_groups(store, [removed.get(i, ref) for i, ref in enumerate(pages)])
    finally:
        store.close_all()


def test_single_multi_and_seam_modes_switch_without_losing_the_group(tmp_path, qapp):
    path, output, updated = (tmp_path / name for name in ('generated.pdf', 'single.pdf', 'switched.pdf'))
    create_pages(path, 4)
    _, encoded = seal_image()
    single = dict(image=encoded, width=100, height=70, edge='right', position=.5,
                  mode='per_page', placement='free', x=.15, y=.62)
    store = PdfStore()
    try:
        refs = store.load(str(path))
        changes = prepare_group(store, refs, [1], single, 'zhixu-seam-modes')
        store.write([changes.get(i, ref) for i, ref in enumerate(refs)], str(output))
        pages = store.load(str(output))
        group = list_groups(store, pages)['zhixu-seam-modes']
        assert group['members'] == [1] and group['placement'] == 'free'
        seam = dict(single, mode='seam', placement='edge', edge='bottom', position=.3)
        seam.pop('x', None)
        seam.pop('y', None)
        changes = prepare_group(store, pages, [0, 2, 3], seam, group['group'], previous=group['members'])
        pages = [changes.get(i, ref) for i, ref in enumerate(pages)]
        group = list_groups(store, pages)[group['group']]
        assert group['mode'] == 'seam' and group.get('placement', 'edge') == 'edge'
        assert group['members'] == [0, 2, 3] and group['edge'] == 'bottom'
        assert group['position'] == pytest.approx(.3)
        multi = dict(single, x=.4, y=.1)
        changes = prepare_group(store, pages, [0, 1], multi, group['group'], previous=group['members'])
        store.write([changes.get(i, ref) for i, ref in enumerate(pages)], str(updated))
        reopened = store.load(str(updated))
        group = list_groups(store, reopened)[group['group']]
        assert group['mode'] == 'per_page' and group['placement'] == 'free'
        assert group['members'] == [0, 1]
        assert group['x'] == pytest.approx(.4) and group['y'] == pytest.approx(.1)
        with p.open(updated) as doc:
            assert [len(list(page.annots() or ())) for page in doc] == [1, 1, 0, 0]
            for index in (0, 1):
                page = doc[index]
                area, _ = slice_rect(100, 70, 2, index, 'right', .5, page.rect.width, page.rect.height,
                                     mode='per_page', placement='free', x=.4, y=.1)
                shown = next(page.annots()).rect * page.rotation_matrix
                assert (shown.x0, shown.y0, shown.width, shown.height) == pytest.approx(
                    (area.x0, area.y0, area.width, area.height), abs=.02)
    finally:
        store.close_all()
