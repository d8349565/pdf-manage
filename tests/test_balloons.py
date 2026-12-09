"""Balloon annotations: numbering, geometry, artwork and reader interaction.

All documents are generated in the test directory; no user file is touched.
"""
import pymupdf as p
import pytest
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog

from app import balloons
from app.pdfedits import annotation_summary, apply_edits
from app.ui import MainWindow
from app.workspace import PageEdit


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def make_settings(**overrides):
    base = dict(number=1, sub_number=None, number_format='arabic', size=30.0,
                color=(0.855, 0.204, 0.043), filled=True, plain_number=False,
                leader_style='straight', note='', bubble=(100.0, 100.0), target=(50.0, 150.0))
    base.update(overrides)
    return balloons.normalize_settings(base)


def new_page(rotation=0, width=420, height=300):
    doc = p.open()
    page = doc.new_page(width=width, height=height)
    page.set_rotation(rotation)
    return doc, page


def balloons_on(page):
    return [item['balloon'] for item in annotation_summary(page) if item.get('balloon')]


# ------------------------------------------------------------------ numbering
def test_number_formats_follow_the_letter_convention():
    assert balloons.format_number(1) == '1'
    assert balloons.format_number(27) == '27'
    assert balloons.format_number(1, 'letter-upper') == 'A'
    assert balloons.format_number(26, 'letter-upper') == 'Z'
    assert balloons.format_number(27, 'letter-upper') == 'AA'
    assert balloons.format_number(27, 'letter-lower') == 'aa'
    assert balloons.display_text(3, 2) == '3-2'
    assert balloons.display_text(3, None, 'letter-upper') == 'C'


def test_long_labels_shrink_to_stay_inside_the_circle():
    assert balloons.font_size_ratio('1') == 0.55
    assert balloons.font_size_ratio('12') == 0.55
    assert balloons.font_size_ratio('123') == 0.42
    assert balloons.font_size_ratio('1234') == 0.38
    assert balloons.font_size_ratio('12345') == 0.32
    assert balloons.font_size_ratio('123456') == 0.28


def test_contrast_ink_flips_between_dark_and_light():
    assert balloons.contrast_color((1.0, 1.0, 1.0))[0] < 0.5
    assert balloons.contrast_color((0.0, 0.0, 0.0))[0] == 1.0


# ------------------------------------------------------------------- geometry
def test_leader_stops_at_the_bubble_edge():
    settings = make_settings(bubble=(100, 100), target=(40, 100), size=24, leader_style='straight')
    ((start, end),) = balloons.leader_geometry(settings)
    assert start == (40.0, 100.0)
    assert end == pytest.approx((88.0, 100.0))  # 100 - radius 12


def test_every_leader_style_produces_segments():
    for style in balloons.LEADER_STYLES:
        segments = balloons.leader_geometry(make_settings(leader_style=style))
        assert segments, style
        assert all(segment[0] == 'dot' or len(segment) == 2 for segment in segments)


def test_arrow_and_elbow_arrow_carry_two_barbs():
    assert len(balloons.leader_geometry(make_settings(leader_style='arrow'))) == 3
    assert len(balloons.leader_geometry(make_settings(leader_style='elbow'))) == 2
    assert len(balloons.leader_geometry(make_settings(leader_style='elbow-arrow'))) == 4


def test_leader_is_omitted_when_target_sits_inside_the_bubble():
    settings = make_settings(bubble=(100, 100), target=(100, 100), leader_style='arrow')
    assert balloons.leader_geometry(settings) == []
    assert balloons.leader_geometry(make_settings(leader_style=None)) == []


def test_plain_numbers_use_a_quarter_radius():
    plain = make_settings(plain_number=True, size=40)
    assert balloons.radius_of(plain) == pytest.approx(10.0)
    assert balloons.radius_of(make_settings(size=40)) == pytest.approx(20.0)


def test_bounds_cover_bubble_and_target():
    area = balloons.bounds(make_settings(bubble=(100, 100), target=(40, 160), size=24))
    assert area.x0 <= 40 and area.y1 >= 160
    assert area.x1 >= 112 and area.y0 <= 88


# ---------------------------------------------------------------- validation
@pytest.mark.parametrize('overrides', [
    dict(number=0), dict(number=10000), dict(number='3'), dict(sub_number=0),
    dict(number_format='roman'), dict(size=1.0), dict(size=100.0),
    dict(color=(1, 0)), dict(color=(2, 0, 0)), dict(bubble=(1,)),
    dict(target=(float('nan'), 0)), dict(leader_style='zigzag'), dict(note='x' * 5000),
])
def test_invalid_state_is_rejected(overrides):
    with pytest.raises(ValueError):
        make_settings(**overrides)


# ------------------------------------------------------------------- artwork
@pytest.mark.parametrize('rotation', [0, 90, 180, 270])
def test_balloon_state_roundtrips_on_rotated_pages(rotation):
    doc, page = new_page(rotation)
    settings = make_settings(number=12, sub_number=3, leader_style='arrow')
    balloons.add_balloon(page, PageEdit('balloon', details=tuple(settings.items()),
                                        annotation_id='zhixu-b1'))
    annot = next(a for a in page.annots() if a.info.get('id') == 'zhixu-b1')
    assert balloons.balloon_settings(page, annot) == settings


def test_balloon_artwork_is_printable_and_has_an_appearance():
    doc, page = new_page()
    balloons.add_balloon(page, PageEdit('balloon', details=tuple(make_settings().items()),
                                        annotation_id='zhixu-b1'))
    annot = page.first_annot
    assert doc.xref_get_key(annot.xref, 'AP/N')[0] == 'xref'
    assert annot.flags & p.PDF_ANNOT_IS_PRINT


def test_artwork_matches_a_directly_drawn_reference():
    """The appearance stream must land exactly where a plain drawing would."""
    settings = make_settings(number=12, size=40, bubble=(150, 120), target=(60, 210),
                             leader_style='arrow')
    doc, page = new_page()
    balloons.add_balloon(page, PageEdit('balloon', details=tuple(settings.items()),
                                        annotation_id='zhixu-b1'))
    annotated = page.get_pixmap(matrix=p.Matrix(2, 2))

    doc2, page2 = new_page()
    shape = page2.new_shape()
    shape.draw_circle(p.Point(150, 120), 20)
    shape.finish(color=settings['color'], fill=settings['color'], width=1.5)
    shape.draw_line(p.Point(60, 210), p.Point(150, 120))
    shape.finish(color=settings['color'], width=1.5)
    shape.commit()
    reference = page2.get_pixmap(matrix=p.Matrix(2, 2))

    def red_bbox(pix):
        xs, ys = [], []
        for y in range(pix.height):
            for x in range(pix.width):
                red, green, blue = pix.pixel(x, y)
                if red > 150 and green < 110 and blue < 110:
                    xs.append(x)
                    ys.append(y)
        return min(xs), min(ys), max(xs), max(ys)

    left, top, right, bottom = red_bbox(annotated)
    ref_left, ref_top, ref_right, ref_bottom = red_bbox(reference)
    assert abs(left - ref_left) <= 4 and abs(top - ref_top) <= 4
    assert abs(right - ref_right) <= 4 and abs(bottom - ref_bottom) <= 4


def test_move_keeps_target_unless_the_balloon_has_no_leader():
    doc, page = new_page()
    settings = make_settings(bubble=(100, 100), target=(50, 150), leader_style='arrow')
    balloons.add_balloon(page, PageEdit('balloon', details=tuple(settings.items()),
                                        annotation_id='zhixu-b1'))
    balloons.move_balloon(page, PageEdit('balloon_move', annotation_id='zhixu-b1',
                                         details=(('bubble', (200, 120)),)))
    moved = balloons_on(page)[0]
    assert moved['bubble'] == (200.0, 120.0)
    assert moved['target'] == (50.0, 150.0)


def test_update_rewrites_number_colour_and_style():
    doc, page = new_page()
    balloons.add_balloon(page, PageEdit('balloon', details=tuple(make_settings().items()),
                                        annotation_id='zhixu-b1'))
    changed = make_settings(number=9, color=(0.0, 0.0, 1.0), filled=False, leader_style='elbow')
    balloons.update_balloon(page, PageEdit('balloon_update', annotation_id='zhixu-b1',
                                           details=tuple(changed.items())))
    stored = balloons_on(page)[0]
    assert (stored['number'], stored['color'], stored['filled']) == (9, (0.0, 0.0, 1.0), False)
    assert stored['leader_style'] == 'elbow'


def test_note_is_kept_as_annotation_content_across_updates():
    doc, page = new_page()
    settings = make_settings(note='检查此处尺寸')
    balloons.add_balloon(page, PageEdit('balloon', details=tuple(settings.items()),
                                        annotation_id='zhixu-b1'))
    annot = page.first_annot
    assert annot.info.get('content') == '检查此处尺寸'
    # An update that leaves the note untouched must not blank it out.
    changed = dict(settings)
    changed['number'] = 4
    balloons.update_balloon(page, PageEdit('balloon_update', annotation_id='zhixu-b1',
                                           details=tuple(changed.items())))
    assert balloons_on(page)[0]['note'] == '检查此处尺寸'
    assert page.first_annot.info.get('content') == '检查此处尺寸'


def test_balloon_position_is_clamped_to_the_page():
    doc, page = new_page()
    settings = make_settings(bubble=(9000, 9000), target=(-500, -500))
    balloons.add_balloon(page, PageEdit('balloon', details=tuple(settings.items()),
                                        annotation_id='zhixu-b1'))
    stored = balloons_on(page)[0]
    assert 0 <= stored['bubble'][0] <= page.rect.x1
    assert 0 <= stored['bubble'][1] <= page.rect.y1


def test_non_balloon_annotations_are_not_treated_as_balloons():
    doc, page = new_page()
    page.add_rect_annot(p.Rect(10, 10, 60, 60))
    assert balloons_on(page) == []
    with pytest.raises(ValueError):
        balloons.update_balloon(page, PageEdit(
            'balloon_update', annotation_id=page.first_annot.info['id'],
            details=tuple(make_settings().items())))


# ------------------------------------------------------------------- pipeline
def test_apply_edits_creates_updates_moves_and_deletes():
    doc, page = new_page()
    settings = make_settings()
    apply_edits(page, [PageEdit('balloon', details=tuple(settings.items()),
                                annotation_id='zhixu-b1')])
    assert balloons_on(page)[0]['number'] == 1

    changed = make_settings(number=7)
    apply_edits(page, [PageEdit('balloon_update', annotation_id='zhixu-b1',
                                details=tuple(changed.items()))])
    assert balloons_on(page)[0]['number'] == 7

    apply_edits(page, [PageEdit('balloon_move', annotation_id='zhixu-b1',
                                details=(('bubble', (220, 140)),))])
    assert balloons_on(page)[0]['bubble'] == (220.0, 140.0)

    apply_edits(page, [PageEdit('delete', annotation_id='zhixu-b1')])
    assert balloons_on(page) == []


@pytest.mark.parametrize('kind,points', [('style', ()), ('move', ((10, 10),))])
def test_generic_edits_refuse_to_corrupt_a_balloon(kind, points):
    doc, page = new_page()
    apply_edits(page, [PageEdit('balloon', details=tuple(make_settings().items()),
                                annotation_id='zhixu-b1')])
    before = balloons_on(page)[0]
    with pytest.raises(ValueError):
        apply_edits(page, [PageEdit(kind, annotation_id='zhixu-b1',
                                    color=(0, 1, 0), width=2, points=points)])
    assert balloons_on(page)[0] == before


def test_balloon_survives_save_and_reload():
    doc, page = new_page()
    settings = make_settings(number=5, leader_style='elbow-arrow')
    apply_edits(page, [PageEdit('balloon', details=tuple(settings.items()),
                                annotation_id='zhixu-b1')])
    reloaded = p.open(stream=doc.tobytes(), filetype='pdf')
    assert balloons_on(reloaded[0])[0] == settings


def test_balloon_metadata_scales_with_page_geometry():
    from app.pagegeometry import apply_geometry
    doc, page = new_page()
    settings = make_settings(size=30, bubble=(100, 100), target=(50, 150))
    apply_edits(page, [PageEdit('balloon', details=tuple(settings.items()),
                                annotation_id='zhixu-b1')])
    edit = PageEdit('page_geometry', details=(('width', 210.0), ('height', 150.0), ('angle', 0)))
    apply_geometry(page, edit)
    scaled = balloons_on(page)[0]
    assert scaled['size'] == pytest.approx(15.0, abs=0.01)
    assert scaled['bubble'][0] == pytest.approx(50.0, abs=0.01)


# --------------------------------------------------------------------- reader
@pytest.fixture
def reader(qapp, tmp_path):
    path = tmp_path / 'generated.pdf'
    with p.open() as doc:
        for number in range(3):
            page = doc.new_page(width=360, height=520)
            page.insert_text((40, 60), f'Generated page {number + 1}')
        doc.save(path)
    window = MainWindow()
    window.resize(1100, 760)
    window.show()
    assert window.open_files_in_tabs([str(path)])
    QTest.qWait(80)
    yield window
    for tab in window._tabs:
        tab.ws.reset()
    window.close()
    qapp.processEvents()


def scene_point(reader, index, x, y):
    """Visible-page coordinates -> viewport position."""
    import pymupdf as p
    summary = reader.store.cached_annotations(reader.ws.pages[index])
    mapped = p.Point(x, y) * p.Matrix(summary['matrix'])
    top = reader.preview_view.page_rects[index].topLeft()
    return reader.preview_view.mapFromScene(top + QPointF(mapped.x, mapped.y))


def test_balloon_tool_adds_a_balloon_on_click(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    assert tools.active
    QTest.qWait(60)
    tools._add(0, (120.0, 140.0), (120.0, 140.0))
    QTest.qWait(60)
    stored = balloons_on_page(reader, 0)
    assert len(stored) == 1
    assert stored[0]['number'] == 1
    assert stored[0]['leader_style'] is None


def balloons_on_page(reader, index):
    summary = reader.store.cached_annotations(reader.ws.pages[index])
    if not summary:
        return []
    return [item['balloon'] for item in summary.get('annotations', ()) if item.get('balloon')]


def test_numbers_increment_and_skip_existing_values(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools._add(0, (100.0, 100.0), (100.0, 100.0))
    tools._add(0, (160.0, 100.0), (160.0, 100.0))
    QTest.qWait(60)
    assert [item['number'] for item in balloons_on_page(reader, 0)] == [1, 2]
    assert tools.next_number == 3


def test_special_mode_numbers_sub_items(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools.special_toggle.setChecked(True)
    tools._add(0, (100.0, 100.0), (100.0, 100.0))
    tools._add(0, (160.0, 100.0), (160.0, 100.0))
    QTest.qWait(60)
    stored = balloons_on_page(reader, 0)
    assert [(item['number'], item['sub_number']) for item in stored] == [(1, 1), (1, 2)]


def test_leader_mode_uses_two_clicks_and_offsets_the_bubble(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools.leader_toggle.setChecked(True)
    tools.leader_combo.setCurrentIndex(tools.leader_combo.findData('arrow'))
    view = reader.preview_view
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     scene_point(reader, 0, 80, 200))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       scene_point(reader, 0, 80, 200))
    assert tools.leader_start is not None
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     scene_point(reader, 0, 200, 200))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       scene_point(reader, 0, 200, 200))
    QTest.qWait(60)
    stored = balloons_on_page(reader, 0)
    assert len(stored) == 1
    assert stored[0]['leader_style'] == 'arrow'
    assert stored[0]['target'] == pytest.approx((80.0, 200.0), abs=1.0)
    # The bubble sits half a size beyond the click, away from the target.
    assert stored[0]['bubble'][0] == pytest.approx(200.0 + tools.default_size / 2, abs=1.0)


def test_escape_cancels_a_pending_leader(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools.leader_toggle.setChecked(True)
    view = reader.preview_view
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     scene_point(reader, 0, 80, 200))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       scene_point(reader, 0, 80, 200))
    assert tools.leader_start is not None
    QTest.keyPress(view, Qt.Key.Key_Escape)
    assert tools.leader_start is None
    assert balloons_on_page(reader, 0) == []


def test_dialog_edits_a_balloon(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools._add(0, (120.0, 140.0), (120.0, 140.0))
    QTest.qWait(60)
    identifier = next(item['id'] for item in
                      reader.store.cached_annotations(reader.ws.pages[0])['annotations']
                      if item.get('balloon'))

    from app import balloonui

    class StubDialog:
        def __init__(self, *args, **kwargs):
            self.result_settings = dict(number=42, sub_number=2, number_format='letter-upper',
                                        size=36.0, color=(0.0, 0.4, 0.9), filled=True,
                                        plain_number=False, leader_style='elbow')
            self.delete_requested = False

        def exec(self):
            return QDialog.DialogCode.Accepted

        def deleteLater(self):
            pass

    monkeypatch.setattr(balloonui, 'BalloonDialog', StubDialog)
    tools.edit_balloon(0, identifier)
    QTest.qWait(60)
    stored = balloons_on_page(reader, 0)[0]
    assert stored['number'] == 42
    assert stored['sub_number'] == 2
    assert stored['number_format'] == 'letter-upper'
    assert stored['leader_style'] == 'elbow'


def test_renumber_reorders_the_current_page(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools.start_number.setValue(10)
    tools._add(0, (100.0, 100.0), (100.0, 100.0))
    tools._add(0, (160.0, 100.0), (160.0, 100.0))
    QTest.qWait(60)
    assert sorted(item['number'] for item in balloons_on_page(reader, 0)) == [10, 11]
    tools.start_number.setValue(1)
    tools.renumber_current_page()
    QTest.qWait(60)
    assert sorted(item['number'] for item in balloons_on_page(reader, 0)) == [1, 2]


def test_clear_removes_balloons_on_the_current_page(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools._add(0, (100.0, 100.0), (100.0, 100.0))
    tools._add(0, (160.0, 100.0), (160.0, 100.0))
    QTest.qWait(60)
    assert len(balloons_on_page(reader, 0)) == 2
    from PyQt6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, 'question',
                        lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
    tools.clear_current_page()
    QTest.qWait(60)
    assert balloons_on_page(reader, 0) == []


def test_tool_deactivates_and_hides_its_bar(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    assert tools.active and tools.bar.isVisible()
    tools.set_active(False)
    assert not tools.active and not tools.bar.isVisible()


def test_dragging_a_balloon_moves_it_and_keeps_the_target(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools.leader_toggle.setChecked(True)
    tools.leader_combo.setCurrentIndex(tools.leader_combo.findData('arrow'))
    tools._add(0, (200.0, 200.0), (120.0, 240.0))
    QTest.qWait(60)
    stored = balloons_on_page(reader, 0)[0]
    view = reader.preview_view
    start = scene_point(reader, 0, *stored['bubble'])
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, start)
    assert tools.drag is not None and tools.drag['part'] == 'bubble'
    moved = scene_point(reader, 0, stored['bubble'][0] + 60, stored['bubble'][1] + 30)
    QTest.mouseMove(view.viewport(), moved)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier, moved)
    QTest.qWait(60)
    after = balloons_on_page(reader, 0)[0]
    assert after['bubble'] == pytest.approx((stored['bubble'][0] + 60,
                                             stored['bubble'][1] + 30), abs=1.5)
    assert after['target'] == pytest.approx(stored['target'], abs=1.5)
    assert after['number'] == stored['number']


def test_generic_review_tools_leave_balloons_alone(reader, qapp):
    reader.open_balloon_tools()
    reader.balloon_tools._add(0, (120.0, 140.0), (120.0, 140.0))
    QTest.qWait(60)
    tools = reader.annotation_tools
    assert tools.ensure_snapshot(geometry_only=True)
    assert tools.find_annotation_at(reader.preview_view.mapToScene(
        scene_point(reader, 0, 120, 140))) is None
    balloon = next(item for item in tools.snapshot['annotations'] if item.get('balloon'))
    assert not tools.can_drag_annotation(balloon)
    # The balloon must not appear in the generic annotation picker either.
    listed = [tools.annotations.itemData(row) for row in range(tools.annotations.count())]
    assert balloon['id'] not in listed


@pytest.mark.parametrize('bad', ['{', '{}', '[' * 1500 + ']' * 1500, ' ' * 17000])
def test_invalid_balloon_data_does_not_break_page_resize(bad):
    from app.pagegeometry import apply_geometry
    doc, page = new_page()
    annotation = page.add_rect_annot(p.Rect(10, 10, 40, 40))
    doc.xref_set_key(annotation.xref, balloons.BALLOON_DATA, p.get_pdf_str(bad))
    assert balloons.balloon_settings(page, annotation) is None
    edit = PageEdit('page_geometry', details=(('width', 210.0), ('height', 150.0), ('angle', 0)))
    apply_geometry(page, edit)
    assert page.rect.width == pytest.approx(210.0)


def test_balloon_metadata_rejects_overflowing_coordinates():
    import json
    settings = make_settings()
    settings['bubble'] = (10**1000, 3)
    assert balloons.decode_balloon_settings('string', json.dumps(settings)) is None


def test_number_exhaustion_does_not_apply_an_edit(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools.start_number.setValue(balloons.MAX_NUMBER)
    assert tools._add(0, (110.0, 140.0), (110.0, 140.0))
    assert not tools._add(0, (180.0, 140.0), (180.0, 140.0))
    assert [item['number'] for item in balloons_on_page(reader, 0)] == [balloons.MAX_NUMBER]


def test_sub_number_is_checked_on_the_page_being_edited(reader, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools.special_toggle.setChecked(True)
    monkeypatch.setattr(tools, '_page_balloons', lambda index: [
        {'balloon': make_settings(number=1, sub_number=i)}
        for i in range(1, balloons.MAX_SUB_NUMBER + 1)
    ] if index == 1 else [])
    assert tools._default_settings(1, (30, 30), (30, 30)) is None
    assert tools._default_settings(0, (30, 30), (30, 30))['sub_number'] == 1
