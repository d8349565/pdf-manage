"""Balloon annotations: numbering, geometry, artwork and reader interaction.

All documents are generated in the test directory; no user file is touched.
"""
import pymupdf as p
import pytest
from PyQt6.QtCore import QPoint, QPointF, Qt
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
    base = dict(number=1, sub_number=None, number_format='arabic', size=30.0, shape='circle',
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


def test_additional_numbering_formats_follow_the_reference():
    assert balloons.format_number(1, 'arabic-dot') == '1'
    assert balloons.display_text(1, 2, 'arabic-dot') == '1-2'
    assert balloons.format_number(1, 'roman-upper') == 'I'
    assert balloons.format_number(4, 'roman-upper') == 'IV'
    assert balloons.format_number(9, 'roman-lower') == 'ix'
    assert balloons.display_text(2, 3, 'roman-upper') == 'II.III'
    assert balloons.format_number(7, 'dash') == '—'
    assert balloons.display_text(7, 2, 'dash') == '—'
    for fmt in balloons.NUMBER_FORMATS:
        settings = make_settings(number=4, sub_number=2, number_format=fmt)
        assert balloons.display_text(settings['number'], settings['sub_number'], fmt)


def test_ring_and_square_state_roundtrips_and_renders():
    for shape, ring, plain in (('circle', True, False), ('square', False, False),
                               ('circle', False, True)):
        settings = make_settings(shape=shape, ring=ring, plain_number=plain, size=36,
                                 bubble=(150, 120), target=(150, 120), leader_style=None)
        doc, page = new_page()
        balloons.add_balloon(page, PageEdit('balloon', details=tuple(settings.items()),
                                            annotation_id='zhixu-style'))
        stored = balloons_on(page)[0]
        assert stored['shape'] == shape and stored['ring'] == ring
        assert stored['plain_number'] == plain
        page.get_pixmap(matrix=p.Matrix(2, 2))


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


def test_pin_marker_has_a_filled_triangular_tail():
    settings = make_settings(shape='pin', size=40, bubble=(120, 120), target=(120, 120),
                             leader_style=None)
    left, tip, right = balloons.pin_triangle(settings)
    assert tip[1] > settings['bubble'][1]
    assert left[0] < tip[0] < right[0]
    assert balloons.point_in_triangle((120, 145), (left, tip, right))
    assert not balloons.point_in_triangle((120, 60), (left, tip, right))


def test_pin_tail_aims_at_the_target():
    settings = make_settings(shape='pin', size=40, bubble=(120, 120), target=(120, 200),
                             leader_style=None)
    assert balloons.pin_triangle(settings)[1] == (120.0, 200.0)
    settings['leader_style'] = 'elbow-arrow'
    assert balloons.leader_geometry(settings) == []


def test_pin_bounds_include_the_tail():
    settings = make_settings(shape='pin', size=40, bubble=(120, 120), target=(120, 120),
                             leader_style=None)
    area = balloons.bounds(settings)
    assert area.y1 > balloons.pin_triangle(settings)[1][1]


def test_pin_state_roundtrips_and_renders():
    doc, page = new_page()
    settings = make_settings(number=12, shape='pin', leader_style=None)
    balloons.add_balloon(page, PageEdit('balloon', details=tuple(settings.items()),
                                        annotation_id='zhixu-pin'))
    assert balloons_on(page)[0] == settings
    assert doc.xref_get_key(page.first_annot.xref, 'AP/N')[0] == 'xref'


def test_cad_leader_is_not_offered_for_balloons():
    from app.balloonui import LEADER_LABELS
    assert 'elbow-cad' not in [kind for kind, _ in LEADER_LABELS]
    assert 'elbow-cad' not in balloons.BALLOON_LEADER_STYLES


def test_batch_clear_removes_all_balloons_but_keeps_other_annotations():
    doc, page = new_page()
    for number in range(4):
        settings = make_settings(number=number + 1)
        balloons.add_balloon(page, PageEdit('balloon', details=tuple(settings.items()),
                                            annotation_id=f'zhixu-{number}'))
    page.add_text_annot(p.Point(30, 30), 'keep me')
    assert len(balloons_on(page)) == 4
    apply_edits(page, [PageEdit('balloon_clear')])
    assert balloons_on(page) == []
    assert len(list(page.annots())) == 1


def test_invalid_shape_is_rejected():
    with pytest.raises(ValueError):
        make_settings(shape='star')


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


def wait_annotation_cache(reader, qapp, index=0):
    """The render worker fills cached_annotations asynchronously."""
    ref = reader.ws.pages[index]
    for _ in range(40):
        if reader.store.cached_annotations(ref) is not None:
            return
        QTest.qWait(25)
        qapp.processEvents()
    assert False, 'annotation cache never became ready'


def scene_point(reader, index, x, y):
    """Visible-page coordinates -> viewport position."""
    import pymupdf as p
    ref = reader.ws.pages[index]
    summary = reader.store.cached_annotations(ref)
    # The annotation cache is filled by the render worker; in a cold process
    # it may not exist yet when a test starts clicking right after opening.
    for _ in range(40):
        if summary is not None:
            break
        QTest.qWait(25)
        application = QApplication.instance()
        if application is not None:
            application.processEvents()
        summary = reader.store.cached_annotations(ref)
    assert summary is not None, 'annotation cache never became ready'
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


def test_escape_exits_balloon_mode(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    assert tools.active and tools.bar.isVisible()
    QTest.qWait(40)
    tools.leader_toggle.setChecked(True)
    view = reader.preview_view
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     scene_point(reader, 0, 80, 200))
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       scene_point(reader, 0, 80, 200))
    assert tools.leader_start is not None
    QTest.keyPress(view, Qt.Key.Key_Escape)
    # ESC now leaves balloon mode entirely and drops any pending leader.
    assert not tools.active
    assert not tools.bar.isVisible()
    assert tools.leader_start is None
    assert not tools.color_popup.isVisible() and not tools.advanced.isVisible()
    assert balloons_on_page(reader, 0) == []


def test_escape_from_toolbar_field_also_exits(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools.size_spin.setFocus()
    assert tools.active
    QTest.keyPress(tools.size_spin, Qt.Key.Key_Escape)
    assert not tools.active
    assert not tools.bar.isVisible()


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


def test_renumber_reorders_the_current_page(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    monkeypatch.setattr(tools, '_confirm_renumber', lambda *_: True)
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


def test_toolbar_has_no_collapse_button_and_narrow_fields(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    bar = tools.bar
    assert bar.findChild(__import__('PyQt6.QtWidgets', fromlist=['QPushButton']).QPushButton,
                         'closeBtn') is None
    assert tools.start_number.width() <= 52
    assert tools.size_spin.width() <= 50
    # Integer-only size field with no decimals.
    assert not hasattr(tools.size_spin, 'setDecimals')


def test_bar_follows_theme_and_stays_compact(reader, qapp):
    from app.themes import current_theme, theme_manager
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    bar = tools.bar
    colors = current_theme().colors
    # The pill, the hover palette and the options panel all share the live
    # theme surface: no hard-coded black pill and no default white panel.
    for surface in (bar, tools.color_popup, tools.advanced):
        assert colors['surface'] in surface.styleSheet()
        assert '#1F1F1F' not in surface.styleSheet()
        assert 'background: white' not in surface.styleSheet().lower()
    assert colors['border'] in bar.styleSheet()
    assert bar.sizeHint().height() <= 48
    assert bar.sizeHint().width() <= 620
    assert tools.advanced_button.isVisible()
    assert tools.advanced.parent() is tools.advanced_button
    assert tools.leader_toggle.isVisible() and tools.special_toggle.isVisible()
    # Neutral theme badge with the current start number, stepper arrows beside it.
    assert tools.start_control.badge is tools.style_button
    assert tools.style_button.number == tools.start_number.value()
    assert tools.start_control.up.isVisible() and tools.start_control.down.isVisible()
    # Format pill defaults to the hierarchical arabic sample shown by PixPin.
    assert tools.format_combo.currentData() == 'arabic-dot'


def test_theme_switch_recolours_every_balloon_surface(reader, qapp):
    from app.themes import current_theme, theme_manager
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    manager = theme_manager()
    original = current_theme().key
    before = tools.bar.styleSheet()
    try:
        manager.apply('night')
        night = tools.bar.styleSheet()
        assert '#262D36' in night  # night surface
        assert night != before
        for surface in (tools.color_popup, tools.advanced, tools.style_button.menu,
                        tools.start_control.menu):
            assert '#262D36' in surface.styleSheet()
        manager.apply('graphite')
        assert '#FCFCFD' in tools.bar.styleSheet()
        assert tools.bar.styleSheet() != night
    finally:
        manager.apply(original)


def test_start_number_stepper_and_popup_editor(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    control = tools.start_control
    assert control.badge.icon().isNull() is False
    control.up.click()
    assert tools.start_number.value() == 2
    control.down.click()
    assert tools.start_number.value() == 1
    tools.start_number.setValue(9)
    assert tools.next_number == 9
    assert len(control.menu.actions()) == 1


def test_format_dropdown_has_only_named_styles(reader, qapp):
    from app.balloonui import FORMAT_LABELS, BalloonDialog
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    visible = [tools.format_combo.itemData(i) for i in range(tools.format_combo.count())]
    # The unnamed first ("1") and last ("—·—·—") samples are gone.
    assert visible == ['arabic-dot', 'roman-upper', 'roman-lower',
                       'letter-upper', 'letter-lower']
    assert 'arabic' not in visible and 'dash' not in visible
    assert all(label not in ('1', '—·—·—') for _, label in FORMAT_LABELS)
    assert tools.format_combo.count() == 5
    dialog = BalloonDialog(None, make_settings())
    assert [dialog.style_combo.itemData(i)
            for i in range(dialog.style_combo.count())] == [
        'circle-filled', 'circle-ring', 'circle-hollow', 'circle-plain', 'square', 'pin']
    # A legacy format stored in an older PDF stays selected and readable.
    assert dialog.number_format.currentData() == 'arabic'
    assert dialog.number_format.itemText(dialog.number_format.currentIndex())
    dialog._save()
    assert dialog.result_settings['number_format'] == 'arabic'
    dialog.deleteLater()


def test_legacy_format_round_trips_in_dialog(reader, qapp):
    from app.balloonui import BalloonDialog
    dialog = BalloonDialog(None, make_settings(number_format='dash'))
    assert dialog.number_format.currentData() == 'dash'
    label = dialog.number_format.itemText(dialog.number_format.currentIndex())
    assert label and label not in ('1', '—·—·—')
    dialog._save()
    assert dialog.result_settings['number_format'] == 'dash'
    dialog.deleteLater()


def test_page_actions_live_in_the_advanced_menu(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    assert tools.active
    assert tools.advanced_button.menu() is tools.advanced
    assert not tools.advanced.isVisible()
    assert tools.advanced.actions() == [tools.renumber_action, tools.clear_action]
    assert tools.leader_toggle.isVisible() and tools.leader_combo.isVisible()
    assert not tools.leader_combo.isEnabled()
    tools.leader_toggle.setChecked(True)
    assert tools.leader_combo.isEnabled()
    tools.leader_toggle.setChecked(False)
    assert not tools.leader_combo.isEnabled()


def test_balloon_settings_dock_inside_review_toolbar(reader, qapp):
    """No floating pill: settings live on the main tool row's option slot."""
    from PyQt6.QtGui import QResizeEvent
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    panel = reader.annotation_tools
    bar = tools.bar
    # Activating the tool reveals the review panel and shows the settings row.
    assert panel.isVisible()
    assert reader.review_button.isChecked()
    assert bar.parent() is panel.bar
    assert bar.parent() is not reader.preview_view.viewport()
    layout = panel.bar.layout()
    assert layout.indexOf(bar) > layout.indexOf(panel.tool_bar)
    assert layout.indexOf(bar) == layout.indexOf(panel.options_separator) + 1
    assert bar.isVisible()
    assert not panel.color_button.isVisible() and not panel.width.isVisible()
    assert not panel.arrow_options.isVisible()
    # No second row underneath the tools, and nothing centred over the canvas.
    assert panel.layout().count() == 1
    centred = max(8, (reader.preview_view.viewport().width() - bar.width()) // 2)
    assert bar.x() != centred
    # Resizing the canvas no longer re-centres anything over the document.
    QApplication.sendEvent(reader.preview_view,
                           QResizeEvent(reader.preview_view.size(), reader.preview_view.size()))
    assert bar.parent() is panel.bar


def test_review_panel_collapse_also_leaves_balloon_mode(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    assert tools.active and tools.bar.isVisible()
    assert reader.annotation_tools.deactivate() is True
    assert not tools.active
    assert not tools.bar.isVisible()
    assert not reader.annotation_tools.isVisible()


def test_switching_review_tool_leaves_balloon_mode(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    panel = reader.annotation_tools
    assert tools.active
    panel.tool.setCurrentIndex(panel.tool.findData('arrow'))
    assert not tools.active
    assert not tools.bar.isVisible()
    assert panel.isVisible()
    # The newly chosen tool keeps its own checked state.
    assert panel.tool_actions[panel.tool.findData('arrow')].isChecked()


def test_balloon_excludes_other_review_tools(reader, qapp):
    """Selecting freetext first must not leave both tools armed at once."""
    reader.open_annotation_tools()
    panel = reader.annotation_tools
    ft = panel.tool.findData('freetext')
    panel.tool.setCurrentIndex(ft)
    assert panel.tool.currentData() == 'freetext'
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    assert tools.active and tools.bar.isVisible()
    assert panel.balloon_action.isChecked()
    # The current review tool owns the canvas and is the only checked action.
    assert panel.tool.currentData() == 'balloon'
    assert [action for action in panel.tool_actions if action.isChecked()] == [panel.balloon_action]
    assert not panel.tool_actions[ft].isChecked()


def test_balloon_mode_blocks_text_box_creation(reader, qapp):
    """A stale freetext kind must not create a text box under balloon mode."""
    reader.open_annotation_tools()
    panel = reader.annotation_tools
    panel.tool.setCurrentIndex(panel.tool.findData('freetext'))
    reader.open_balloon_tools()
    assert reader.balloon_tools.active
    assert panel.tool.currentData() == 'balloon'
    view = reader.preview_view
    point = scene_point(reader, 0, 120, 180)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, point)
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier, point)
    QTest.qWait(60)
    box = getattr(panel, '_inline_text_box', None)
    assert box is None or box.closed
    # The click belongs to the balloon tool, which places one numbered bubble.
    assert len(balloons_on_page(reader, 0)) == 1


def test_leaving_balloon_mode_restores_one_selected_tool(reader, qapp):
    reader.open_balloon_tools()
    panel = reader.annotation_tools
    assert [action for action in panel.tool_actions if action.isChecked()] == [panel.balloon_action]
    reader.balloon_tools.deactivate()
    assert sum(action.isChecked() for action in panel.tool_actions) == 1
    assert panel.tool_actions[0].isChecked()   # back to 浏览
    assert not panel.balloon_action.isChecked()


def test_review_toolbar_exposes_balloon_after_freetext(reader, qapp):
    reader.open_annotation_tools()
    tools = reader.annotation_tools
    text = tools.tool.findData('freetext')
    assert text >= 0
    assert not hasattr(reader, 'balloon_tools')
    assert tools.balloon_action.toolTip()
    actions = tools.tool_bar.actions()
    assert actions.index(tools.balloon_action) == actions.index(tools.tool_actions[text]) + 1
    tools.balloon_action.trigger()
    assert reader.balloon_tools.active


def test_balloon_shortcut_is_unbound_until_the_user_customizes_it(reader, qapp):
    settings = reader.shortcut_manager.values()
    assert not settings['review.balloons']
    settings['review.balloons'] = ['F7']
    assert not reader.shortcut_manager.apply(settings)
    QTest.keyClick(reader.preview_view, Qt.Key.Key_F7)
    assert reader.balloon_tools.active
    assert reader.annotation_tools.balloon_action.isChecked()


def test_balloon_button_is_a_toggle_with_checked_state(reader, qapp):
    """① behaves like the other review tools: checked, click again = off."""
    reader._ensure_annotation_tools()
    action = reader.annotation_tools.balloon_action
    assert action.isCheckable()
    assert not action.isChecked()
    action.trigger()
    assert reader.balloon_tools.active
    assert action.isChecked()
    assert reader.balloon_tools.bar.isVisible()
    # Clicking the armed button again turns the whole mode off.
    action.trigger()
    assert not reader.balloon_tools.active
    assert not action.isChecked()
    assert not reader.balloon_tools.bar.isVisible()


def test_all_balloon_entry_points_keep_the_toggle_in_sync(reader, qapp):
    reader.open_balloon_tools()
    action = reader.annotation_tools.balloon_action
    assert action.isChecked()
    QTest.keyPress(reader.preview_view, Qt.Key.Key_Escape)
    assert not reader.balloon_tools.active
    assert not action.isChecked()
    # The menu entry and the active tool share the same toggle state.
    reader.open_balloon_tools()
    assert action.isChecked()
    reader.balloon_tools.deactivate()
    assert not action.isChecked()


def test_esc_once_exits_even_with_the_style_strip_open(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools._show_style_menu()
    assert tools.style_button.menu.isVisible()
    QTest.keyPress(reader.preview_view, Qt.Key.Key_Escape)
    assert not tools.active
    assert not tools.style_button.menu.isVisible()
    assert not tools.bar.isVisible()
    assert not reader.annotation_tools.balloon_action.isChecked()


def test_start_number_editor_opens_above_the_badge(reader, qapp, monkeypatch):
    from PyQt6.QtWidgets import QMenu
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools._show_style_menu()
    assert tools.style_button.menu.isVisible()
    positions = []
    monkeypatch.setattr(QMenu, 'exec',
                        lambda self, pos, *args, **kwargs: positions.append((self, pos)))
    QTest.mouseClick(tools.style_button, Qt.MouseButton.LeftButton)
    assert positions and positions[0][0] is tools.start_control.menu
    badge_top = tools.style_button.mapToGlobal(QPoint(0, 0)).y()
    assert positions[0][1].y() < badge_top
    assert not tools.style_button.menu.isVisible()


def test_hover_surfaces_are_mutually_exclusive_and_anchored(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools._show_style_menu()
    assert tools.style_button.menu.isVisible()
    tools._show_color_popup()
    assert tools.color_popup.isVisible()
    assert not tools.style_button.menu.isVisible()
    # The round trigger lives in the docked review toolbar ABOVE the canvas,
    # so the palette is a parentless tool window anchored in global
    # coordinates. A viewport child used to be pinned ~160px down inside the
    # PDF canvas, nowhere near the button.
    assert tools.color_popup.parent() is None
    popup = tools.color_popup.mapToGlobal(QPoint(0, 0))
    below = tools.color_button.mapToGlobal(QPoint(0, tools.color_button.height()))
    # The palette hangs directly below the round trigger. The old viewport
    # child landed ~160px lower, inside the PDF canvas.
    assert abs(popup.y() - below.y()) <= 12
    # Clamped to the SCREEN, not to the canvas viewport. The offscreen virtual
    # screen can be narrower than the 1400px test window, which pushes the
    # trigger off-screen; assert the clamped x in that case.
    width = tools.color_popup.width()
    screen = QApplication.screenAt(below) or QApplication.primaryScreen()
    if screen is not None:
        geo = screen.availableGeometry()
        expected_x = min(below.x(), max(geo.left() + 8, geo.right() - width - 8))
        assert popup.x() == expected_x
        assert geo.left() <= popup.x()
        assert popup.x() + width <= geo.right()
        assert popup.y() + tools.color_popup.height() <= geo.bottom()
    else:
        assert abs(popup.x() - below.x()) <= 8
    viewport_top = reader.preview_view.viewport().mapToGlobal(QPoint(0, 0)).y()
    assert popup.y() < viewport_top + 60


def test_color_palette_poll_closes_it_after_pointer_leaves(reader, qapp):
    """A top-level tool window has no reliable Leave event, so poll instead."""
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools._show_color_popup()
    assert tools.color_popup.isVisible()
    assert tools.color_hover_timer.isActive()
    # Skip the pointer-travel grace period; the offscreen cursor sits at 0,0,
    # well outside both the trigger and the palette.
    tools._color_popup_opened_at = 0.0
    tools._maybe_hide_color_popup()
    assert not tools.color_popup.isVisible()
    assert not tools.color_hover_timer.isActive()


def test_number_editor_dismisses_the_colour_palette(reader, qapp, monkeypatch):
    """The editor opens above the badge, never on top of the hover palette."""
    from PyQt6.QtWidgets import QMenu
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools._show_color_popup()
    assert tools.color_popup.isVisible()
    monkeypatch.setattr(QMenu, 'exec', lambda self, pos, *args, **kwargs: None)
    QTest.mouseClick(tools.style_button, Qt.MouseButton.LeftButton)
    assert not tools.color_popup.isVisible()
    assert not tools.color_hover_timer.isActive()


def test_clicking_a_swatch_in_the_floating_palette_applies_it(reader, qapp):
    """The parentless tool window still receives real clicks on its chips."""
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools._show_color_popup()
    assert tools.color_popup.isVisible()
    blue = tools.swatches[4]
    QTest.mouseClick(blue, Qt.MouseButton.LeftButton)
    assert tools.default_color.name().lower() == blue.toolTip().lower()
    assert not tools.color_popup.isVisible()


def test_style_picker_is_icon_only_and_horizontal(reader, qapp):
    from PyQt6.QtWidgets import QBoxLayout, QToolButton, QWidgetAction
    from app.balloonui import STYLE_CHOICE_SIZE
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    button = tools.style_button

    # One horizontal strip instead of five vertical, Chinese-labelled items.
    assert button.choice_layout.direction() == QBoxLayout.Direction.LeftToRight
    actions = button.menu.actions()
    assert len(actions) == 1 and isinstance(actions[0], QWidgetAction)
    assert len(button.choices) == 6
    for kind, choice in button.choices:
        assert isinstance(choice, QToolButton)
        assert choice.text() == ''          # no Chinese description in the row
        assert choice.toolTip()             # name is still available on hover
        assert not choice.icon().isNull()
        assert choice.iconSize().width() == STYLE_CHOICE_SIZE
        assert choice.width() == STYLE_CHOICE_SIZE
    assert STYLE_CHOICE_SIZE >= 36         # larger than the old ~20px icons
    # The active style is highlighted, and choosing one moves the highlight.
    assert [kind for kind, item in button.choices if item.isChecked()] == [button.style]
    button.choose('circle-hollow')
    assert [kind for kind, item in button.choices if item.isChecked()] == ['circle-hollow']


def test_toolbar_is_a_single_row(reader, qapp):
    from PyQt6.QtCore import QPoint
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    qapp.processEvents()
    bar = tools.bar
    assert bar.height() <= 48
    # Visible controls share one horizontal strip.
    centres = {widget.mapTo(bar, QPoint(0, 0)).y() + widget.height() // 2
               for widget in (tools.start_control, tools.format_combo, tools.size_spin,
                              tools.color_button, tools.leader_toggle, tools.leader_combo,
                              tools.special_toggle, tools.advanced_button)}
    assert max(centres) - min(centres) <= 6


def test_style_icons_follow_the_selected_colour(reader, qapp):
    from PyQt6.QtGui import QColor
    reader.open_balloon_tools()
    tools = reader.balloon_tools

    def ink_pixels(kind, expected):
        button = dict(tools.style_button.choices)[kind]
        image = button.icon().pixmap(40, 40).toImage()
        count = 0
        for y in range(image.height()):
            for x in range(image.width()):
                colour = QColor(image.pixelColor(x, y))
                if colour.alpha() > 150 and close(colour, expected):
                    count += 1
        return count

    def close(actual, expected):
        return all(abs(a - b) <= 16 for a, b in
                   zip(actual.getRgb()[:3], expected.getRgb()[:3]))

    blue = QColor('#3498DB')
    yellow = QColor('#F1C40F')
    tools._choose_color(blue)
    assert tools.style_button.ink.name() == blue.name()
    assert ink_pixels('square', blue) > 100
    assert ink_pixels('circle-filled', blue) > 100
    assert ink_pixels('square', yellow) == 0

    tools._choose_color(yellow)
    assert tools.style_button.ink.name() == yellow.name()
    assert ink_pixels('square', yellow) > 100
    assert ink_pixels('square', blue) == 0
    assert tools.style_button.icon().isNull() is False


def test_style_icons_follow_the_number_format(reader, qapp, monkeypatch):
    from app import balloons as data
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    button = tools.style_button
    choice = dict(button.choices)['square']
    # Offscreen CI exposes no font families, so single glyphs ("1" vs "A")
    # rasterise to the same placeholder. Spy on display_text and compare QIcon
    # cache keys instead of raw pixels.
    original = data.display_text
    seen = []

    def spy(number, sub_number=None, number_format='arabic'):
        value = original(number, sub_number, number_format)
        seen.append((number_format, value))
        return value

    monkeypatch.setattr(data, 'display_text', spy)
    assert button.number_format == 'arabic-dot'
    assert data.display_text(1, None, 'arabic-dot') == '1'
    arabic_key = button.icon().cacheKey()
    arabic_choice_key = choice.icon().cacheKey()

    tools.format_combo.setCurrentIndex(tools.format_combo.findData('letter-upper'))
    assert button.number_format == 'letter-upper'
    assert ('letter-upper', 'A') in seen          # the preview renders 'A'
    assert button.icon().cacheKey() != arabic_key
    assert choice.icon().cacheKey() != arabic_choice_key

    seen.clear()
    tools.format_combo.setCurrentIndex(tools.format_combo.findData('letter-lower'))
    assert ('letter-lower', 'a') in seen
    seen.clear()
    tools.format_combo.setCurrentIndex(tools.format_combo.findData('roman-upper'))
    assert ('roman-upper', 'I') in seen

    tools.format_combo.setCurrentIndex(tools.format_combo.findData('arabic-dot'))
    tools.special_toggle.setChecked(True)
    assert button.sub_number is not None
    assert '-' in data.display_text(button.number, button.sub_number,
                                    button.number_format)


def test_style_menu_opens_on_hover_and_closes_on_leave(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    button = tools.style_button
    menu = button.menu
    view = reader.preview_view
    assert not menu.isVisible()

    # Entering the badge opens the strip (no blocking modal exec).
    QTest.mouseMove(view.viewport(), QPoint(5, 5))
    QTest.qWait(30)
    QTest.mouseMove(button, button.rect().center())
    QTest.qWait(30)
    assert menu.isVisible()

    # Travelling onto the strip itself must keep it open.
    QTest.mouseMove(menu, menu.rect().center())
    QTest.qWait(250)
    assert menu.isVisible()

    # Leaving both surfaces closes it after the grace period + poll tick.
    QTest.mouseMove(view.viewport(), QPoint(60, 300))
    QTest.qWait(500)
    assert not menu.isVisible()


def test_style_menu_closes_when_moving_to_another_toolbar_control(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    menu = tools.style_button.menu
    tools._show_style_menu()
    assert menu.isVisible()
    # The colour trigger sits on the same row but well to the right; the
    # picker must not stay open just because the pointer is still on the bar.
    QTest.mouseMove(tools.color_button, tools.color_button.rect().center())
    QTest.qWait(650)
    assert not menu.isVisible()


def test_clicking_style_badge_still_opens_the_start_editor(reader, qapp, monkeypatch):
    from PyQt6.QtWidgets import QMenu
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    button = tools.style_button
    opened = []
    # The editor uses a blocking QMenu.exec(); stub it so the click is observable.
    monkeypatch.setattr(QMenu, 'exec', lambda self, *args, **kwargs: opened.append(self))
    tools._show_style_menu()
    assert button.menu.isVisible()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    assert not button.menu.isVisible()
    assert opened and opened[0] is tools.start_control.menu


def test_clicking_a_style_choice_still_applies_it(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools._show_style_menu()
    assert tools.style_button.menu.isVisible()
    choice = dict(tools.style_button.choices)['circle-hollow']
    QTest.mouseClick(choice, Qt.MouseButton.LeftButton)
    assert tools.default_shape == 'circle-hollow'
    assert tools._default_settings(0, (100, 120), (100, 120))['filled'] is False
    assert tools.style_button.style == 'circle-hollow'
    assert not tools.style_button.menu.isVisible()


def test_pending_preview_is_hidden_in_move_mode(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools._add(0, (140.0, 160.0), (140.0, 160.0))
    QTest.qWait(60)
    view = reader.preview_view
    index = reader.ws.preview_index()

    # Away from any marker the ghost of the next balloon is present.
    QTest.mouseMove(view.viewport(), scene_point(reader, 0, 260, 300))
    QTest.qWait(30)
    assert tools.hover_hit is None
    assert tools._pending_preview(index) is not None

    # Resting on a marker means "move it", not "place another one".
    QTest.mouseMove(view.viewport(), scene_point(reader, 0, 140, 160))
    QTest.qWait(30)
    assert tools.hover_hit is not None
    assert tools._pending_preview(index) is None

    # During an actual drag only the dragged ghost is drawn.
    start = scene_point(reader, 0, 140, 160)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, start)
    assert tools.drag is not None
    assert tools._pending_preview(index) is None
    moved = scene_point(reader, 0, 200, 210)
    QTest.mouseMove(view.viewport(), moved)
    assert tools.drag.get('preview')
    assert tools._pending_preview(index) is None
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier, moved)
    QTest.qWait(30)

    # Only after the pointer leaves the marker does the ghost come back.
    QTest.mouseMove(view.viewport(), scene_point(reader, 0, 300, 340))
    QTest.qWait(30)
    assert tools.hover_hit is None
    assert tools._pending_preview(index) is not None


def test_balloon_tool_opens_on_a_red_filled_circle(reader, qapp):
    """With no interaction the first marker is a solid red circle, not a square."""
    from app import balloonui
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    # Badge, the checked icon in the hover strip and the stored default agree.
    assert tools.default_shape == 'circle-filled'
    assert tools.style_button.style == 'circle-filled'
    assert [kind for kind, button in tools.style_button.choices
            if button.isChecked()] == ['circle-filled']
    # The default ink is the first (red) preset and is the selected swatch.
    assert tools.default_color.name().lower() == \
        balloonui.PRESET_SWATCHES[0].lower()
    assert tools.swatches[0].isChecked()
    assert tools.default_color.red() > tools.default_color.green()
    # Placing a marker without touching any control yields a red solid circle.
    QTest.qWait(60)
    tools._add(0, (100.0, 100.0), (100.0, 100.0))
    QTest.qWait(60)
    placed = balloons_on_page(reader, 0)[0]
    assert placed['shape'] == 'circle'
    assert placed['filled'] is True
    assert placed['ring'] is False
    assert placed['plain_number'] is False
    assert placed['color'] == pytest.approx(tools.default_color.getRgbF()[:3])


def test_shape_choices_update_the_next_balloon(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    assert [kind for kind, _ in tools.style_button.choices] == [
        'circle-filled', 'circle-ring', 'circle-hollow', 'circle-plain', 'square', 'pin']
    from app import balloonui
    assert [swatch.toolTip() for swatch in tools.swatches] == \
        [color.upper() for color in balloonui.PRESET_SWATCHES]
    assert tools.swatches[0].isChecked()

    tools.style_button.choose('circle-filled')
    tools._add(0, (100.0, 100.0), (100.0, 100.0))
    QTest.qWait(60)
    first = balloons_on_page(reader, 0)[0]
    assert first['shape'] == 'circle' and first['filled'] is True and first['ring'] is False

    tools.style_button.choose('circle-ring')
    tools._add(0, (180.0, 180.0), (180.0, 180.0))
    QTest.qWait(60)
    second = balloons_on_page(reader, 0)[1]
    assert second['shape'] == 'circle' and second['filled'] is True and second['ring'] is True

    tools.style_button.choose('circle-plain')
    tools._add(0, (240.0, 100.0), (240.0, 100.0))
    QTest.qWait(60)
    third = balloons_on_page(reader, 0)[2]
    assert third['plain_number'] is True

    tools.style_button.choose('square')
    tools._add(0, (240.0, 180.0), (240.0, 180.0))
    QTest.qWait(60)
    fourth = balloons_on_page(reader, 0)[3]
    assert fourth['shape'] == 'square' and fourth['filled'] is True


def test_clear_page_uses_one_batch_edit(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    for x in (100.0, 160.0, 220.0):
        tools._add(0, (x, 120.0), (x, 120.0))
    QTest.qWait(60)
    assert len(balloons_on_page(reader, 0)) == 3
    from PyQt6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, 'question',
                        lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
    edits = []
    original = reader.annotation_tools.commit
    def record(edit, **kwargs):
        edits.append(edit)
        return original(edit, **kwargs)
    monkeypatch.setattr(reader.annotation_tools, 'commit', record)
    tools.clear_current_page()
    QTest.qWait(60)
    assert len(edits) == 1
    assert edits[0].kind == 'balloon_clear'
    assert balloons_on_page(reader, 0) == []


def test_hover_cursor_changes_over_existing_balloon(reader, qapp):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools._add(0, (140.0, 160.0), (140.0, 160.0))
    QTest.qWait(60)
    view = reader.preview_view
    QTest.mouseMove(view.viewport(), scene_point(reader, 0, 20, 20))
    QTest.qWait(30)
    assert view.viewport().cursor().shape() == Qt.CursorShape.CrossCursor
    QTest.mouseMove(view.viewport(), scene_point(reader, 0, 140, 160))
    QTest.qWait(30)
    assert view.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    # Qt suppresses a move back to a previously visited position, so use a
    # third point to prove the cursor returns to the pre-add style.
    QTest.mouseMove(view.viewport(), scene_point(reader, 0, 260, 300))
    QTest.qWait(30)
    assert view.viewport().cursor().shape() == Qt.CursorShape.CrossCursor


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
    # The thin crosshair stays while dragging; the open-hand cursor is large
    # enough to cover the marker being moved.
    assert view.viewport().cursor().shape() == Qt.CursorShape.CrossCursor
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


# ------------------------------------------------- follow-up fixes (2026-12-10)
def test_ghost_uses_the_page_matrix_not_the_view_zoom(reader, qapp, monkeypatch):
    """At any zoom the ghost circle must match the committed PDF balloon."""
    import math
    from PyQt6.QtGui import QColor, QPainter, QPixmap
    from app import balloonui

    reader.open_balloon_tools()
    tools = reader.balloon_tools
    index = reader.ws.preview_index()
    QTest.qWait(60)
    wait_annotation_cache(reader, qapp, index)
    scale = tools._scene_scale(index)
    origin = tools._to_scene(index, (0.0, 0.0))
    unit = tools._to_scene(index, (1.0, 0.0))
    assert scale == pytest.approx(
        math.hypot(unit.x() - origin.x(), unit.y() - origin.y()), abs=1e-6)
    # Pull the two scales apart: an implementation still using
    # view.transform().m11() would draw the ghost 1.75x too large here.
    reader.preview_view.scale(1.75, 1.75)
    qapp.processEvents()
    assert reader.preview_view.transform().m11() != pytest.approx(scale, abs=0.01)

    settings = make_settings(number=7, size=24.0, color=(1.0, 0.0, 0.0),
                             bubble=(150.0, 150.0), target=(150.0, 150.0),
                             leader_style=None, shape='circle', filled=True)
    centre = tools._to_scene(index, (150.0, 150.0))
    pixmap = QPixmap(360, 360)
    pixmap.fill(QColor('white'))
    painter = QPainter(pixmap)
    painter.translate(-centre.x() + 180, -centre.y() + 180)
    calls = []
    real_scale = tools._scene_scale
    monkeypatch.setattr(tools, '_scene_scale',
                        lambda i: calls.append(real_scale(i)) or calls[-1])
    balloonui.draw_balloon(painter, tools, index, settings)
    painter.end()
    assert calls, 'draw_balloon must scale with the page matrix'
    image = pixmap.toImage()
    reds = [x for x in range(360)
            if image.pixelColor(x, 180).red() > 180
            and image.pixelColor(x, 180).green() < 90]
    assert reds, 'a filled red circle should be visible'
    assert (max(reds) - min(reds) + 1) == pytest.approx(
        balloons.radius_of(settings) * 2 * scale, abs=4)


def test_clicking_a_balloon_selects_it_and_del_deletes(reader, qapp, monkeypatch):
    from PyQt6.QtGui import QPainter, QPixmap

    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools._add(0, (120.0, 140.0), (120.0, 140.0))
    QTest.qWait(60)
    assert len(balloons_on_page(reader, 0)) == 1
    view = reader.preview_view
    point = scene_point(reader, 0, 120, 140)
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, point)
    assert tools.selected
    assert tools.delete_shortcut.isEnabled()
    # The selection ring is part of the overlay paint.
    painted = []
    original = tools._paint_selection
    monkeypatch.setattr(tools, '_paint_selection',
                        lambda painter, index: painted.append(index)
                        or original(painter, index))
    pixmap = QPixmap(200, 200)
    painter = QPainter(pixmap)
    tools.paint_preview(painter)
    painter.end()
    assert painted
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier, point)
    # Del works even when the canvas itself does not own keyboard focus.
    monkeypatch.setattr(QApplication, 'focusWidget', lambda: None)
    tools.delete_shortcut.activated.emit()
    QTest.qWait(80)
    assert balloons_on_page(reader, 0) == []
    assert tools.selected is None


def test_renumber_closes_gaps_in_one_batch(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    monkeypatch.setattr(tools, '_confirm_renumber', lambda *_: True)
    QTest.qWait(60)
    for x in (80.0, 120.0):
        tools._add(0, (x, 140.0), (x, 140.0))
    tools.start_number.setValue(4)       # deliberately leave a gap at 3
    for x in (200.0, 240.0):
        tools._add(0, (x, 140.0), (x, 140.0))
    QTest.qWait(60)
    assert sorted(it['number'] for it in balloons_on_page(reader, 0)) == [1, 2, 4, 5]
    tools.start_number.setValue(1)
    commits = []
    original = tools._commit
    monkeypatch.setattr(tools, '_commit',
                        lambda kind, index, settings=None, **kw:
                        commits.append(kind) or original(kind, index, settings, **kw))
    tools.renumber_current_page()
    QTest.qWait(80)
    assert commits == ['balloon_renumber']      # one render, one undo step
    assert sorted(it['number'] for it in balloons_on_page(reader, 0)) == [1, 2, 3, 4]


def test_renumber_keeps_each_number_format_independent(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    monkeypatch.setattr(tools, '_confirm_renumber', lambda *_: True)
    QTest.qWait(60)
    tools._add(0, (80.0, 140.0), (80.0, 140.0))
    tools._add(0, (120.0, 140.0), (120.0, 140.0))
    tools.format_combo.setCurrentIndex(tools.format_combo.findData('letter-upper'))
    QTest.qWait(30)
    tools._add(0, (180.0, 140.0), (180.0, 140.0))
    tools._add(0, (220.0, 140.0), (220.0, 140.0))
    QTest.qWait(60)
    tools.start_number.setValue(1)
    tools.renumber_current_page()
    QTest.qWait(80)
    grouped = {}
    for item in balloons_on_page(reader, 0):
        grouped.setdefault(item['number_format'], []).append(item['number'])
    assert sorted(grouped['arabic-dot']) == [1, 2]
    assert sorted(grouped['letter-upper']) == [1, 2]


def test_first_palette_chip_opens_the_system_picker(reader, qapp, monkeypatch):
    from PyQt6.QtGui import QColor
    from PyQt6.QtWidgets import QColorDialog
    from app import balloonui

    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools._show_color_popup()
    assert tools.color_popup.isVisible()
    first = tools.color_popup.layout().itemAt(0).widget()
    assert first is tools.custom_color_button
    # Presets are untouched: still seven chips, default red still selected.
    assert len(tools.swatches) == len(balloonui.PRESET_SWATCHES)
    assert tools.swatches[0].isChecked()
    monkeypatch.setattr(QColorDialog, 'getColor',
                        lambda *args, **kwargs: QColor('#123456'))
    QTest.mouseClick(first, Qt.MouseButton.LeftButton)
    assert tools.default_color.name().lower() == '#123456'
    assert not tools.color_popup.isVisible()


def test_light_overlay_refresh_does_not_rebuild_every_page(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    wait_annotation_cache(reader, qapp, 0)
    overlay = tools.overlay
    assert overlay is not None
    rebuilt = []
    monkeypatch.setattr(overlay, 'update_geometry', lambda: rebuilt.append(True))
    tools.cursor = tools._to_scene(0, (200.0, 260.0))
    tools._sync_overlay(light=True)
    assert not rebuilt
    assert not overlay._dirty.isEmpty()

def test_renumber_keeps_sub_number_structure(reader, qapp):
    # 1.1 / 1.2 / 1.3 is already continuous: renumbering must leave it as-is
    # rather than flattening the main numbers into 1.1 / 2.2 / 3.3 (or 2.x).
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    QTest.qWait(60)
    tools.special_toggle.setChecked(True)
    for x in (80.0, 120.0, 160.0):
        tools._add(0, (x, 140.0), (x, 140.0))
    QTest.qWait(60)
    before = [(it['number'], it['sub_number']) for it in balloons_on_page(reader, 0)]
    assert before == [(1, 1), (1, 2), (1, 3)]
    tools.start_number.setValue(1)
    tools.renumber_current_page()
    QTest.qWait(60)
    after = [(it['number'], it['sub_number']) for it in balloons_on_page(reader, 0)]
    assert after == before


def test_renumber_closes_sub_number_gap(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    monkeypatch.setattr(tools, '_confirm_renumber', lambda *_: True)
    QTest.qWait(60)
    tools.special_toggle.setChecked(True)
    tools._add(0, (80.0, 140.0), (80.0, 140.0))
    tools._add(0, (120.0, 140.0), (120.0, 140.0))
    QTest.qWait(60)
    items = tools._page_balloons(0)
    target = sorted(items, key=lambda it: it['balloon']['sub_number'])[1]
    settings = dict(target['balloon'])
    settings['sub_number'] = 5          # leave 1.1, 1.5
    tools._commit('balloon_update', 0, settings, annotation_id=target['id'])
    QTest.qWait(60)
    tools.start_number.setValue(1)
    tools.renumber_current_page()
    QTest.qWait(60)
    pairs = sorted((it['number'], it['sub_number']) for it in balloons_on_page(reader, 0))
    assert pairs == [(1, 1), (1, 2)]


def test_appended_balloon_edits_reuse_draft(reader, qapp, monkeypatch):
    # Appending one balloon must replay only that balloon, not the whole history,
    # or placing the Nth marker costs N redraws and the UI stalls.
    store = reader.store
    calls = []
    original = balloons.add_balloon

    def counting(page, edit):
        calls.append(edit.annotation_id)
        return original(page, edit)

    monkeypatch.setitem(balloons.EDIT_HANDLERS, 'balloon', counting)
    current = reader.ws.pages[0]
    for i in range(5):
        settings = make_settings(number=i + 1,
                                 bubble=(60.0 + i * 12, 90.0),
                                 target=(60.0 + i * 12, 90.0))
        edit = PageEdit('balloon', details=tuple(sorted(settings.items())),
                        annotation_id=f'reuse-{i}')
        current = current.edited(edit)
        calls.clear()
        image = store.render_qimage(current, 200)
        assert not image.isNull()
        assert len(calls) == 1


# ----------------------------------------------- maintainer hardening checks
def test_balloon_metadata_rejects_overflowing_coordinates():
    import json
    settings = make_settings()
    settings['bubble'] = (10**1000, 3)
    assert balloons.decode_balloon_settings('string', json.dumps(settings)) is None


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


@pytest.mark.parametrize(('native_rotation', 'workspace_rotation'),
                         [(90, 0), (270, 0), (0, 90), (0, 270)])
def test_rotated_cropped_page_keeps_balloon_and_target_near_edge(
        qapp, tmp_path, native_rotation, workspace_rotation):
    from app.pdfio import PdfStore

    origin = tmp_path / 'wide-cropped.pdf'
    out = tmp_path / 'edge-mark.pdf'
    with p.open() as doc:
        page = doc.new_page(width=450, height=320)
        page.set_cropbox(p.Rect(15, 10, 425, 310))
        page.set_rotation(native_rotation)
        doc.save(origin)
    store = PdfStore()
    ref = store.load(str(origin))[0].rotated(workspace_rotation)
    settings = make_settings(bubble=(390, 115), target=(375, 185), leader_style='arrow')
    ref = ref.edited(PageEdit('balloon', annotation_id='edge-mark', details=tuple(settings.items())))
    image = store.render_qimage(ref, 600)
    summary = store.cached_annotations(ref)
    preview = next(item['balloon'] for item in summary['annotations'] if item['balloon'])
    assert preview == settings
    matrix = p.Matrix(summary['matrix'])
    point = p.Point(382, 115) * matrix  # Filled part of the circle, away from the number.
    scale = image.width() / ((410 if not (native_rotation + workspace_rotation) % 180 else 300))
    pixel = image.pixelColor(round(point.x * scale), round(point.y * scale))
    assert pixel.red() > pixel.green() + 60

    store.write([ref], str(out))
    with p.open(out) as doc:
        page = doc[0]
        assert balloons_on(page) == [settings]
        point = p.Point(382, 115) * page.rotation_matrix
        red, green, _ = page.get_pixmap().pixel(round(point.x), round(point.y))
        assert red > green + 60


def test_waits_for_geometry_before_remembering_leader_start(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools.leader_toggle.setChecked(True)
    viewport = reader.preview_view.viewport()
    position = scene_point(reader, 0, 80, 175)
    ref = reader.ws.pages[0]
    with monkeypatch.context() as unavailable:
        unavailable.setattr(reader.store, 'cached_annotations', lambda _ref: None)
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=position)
        assert tools.leader_start is None
        assert reader.ws.pages[0] is ref
        assert '正在准备页面' in reader.statusBar().currentMessage()
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=position)
    assert tools.leader_start is not None
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=scene_point(reader, 0, 220, 175))
    assert len(balloons_on_page(reader, 0)) == 1


def test_switching_pdf_discards_a_half_placed_leader(reader, qapp, tmp_path):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools.leader_toggle.setChecked(True)
    viewport = reader.preview_view.viewport()
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=scene_point(reader, 0, 60, 160))
    assert tools.leader_start is not None

    other = tmp_path / 'another.pdf'
    with p.open() as doc:
        doc.new_page(width=360, height=520)
        doc.save(other)
    assert reader.open_files_in_tabs([str(other)])
    assert tools.active and tools.leader_start is None
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=scene_point(reader, 0, 160, 160))
    assert tools.leader_start is not None
    assert balloons_on_page(reader, 0) == []
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=scene_point(reader, 0, 235, 160))
    marker, = balloons_on_page(reader, 0)
    assert marker['target'] == pytest.approx((160, 160), abs=2)


def test_delete_uses_the_selected_page_in_spread_view(reader, qapp):
    reader._set_reading_layout('spread')
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    assert tools._add(1, (140, 160), (140, 160))
    viewport = reader.preview_view.viewport()
    point = scene_point(reader, 1, 140, 160)
    assert viewport.rect().contains(point)
    assert reader.ws.preview_index() == 0
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=point)
    assert tools._selection_index() == 1
    QTest.keyClick(reader.preview_view, Qt.Key.Key_Delete)
    assert balloons_on_page(reader, 1) == []


def test_reopen_keeps_deleted_numbers_and_allows_explicit_gap_fill(reader, qapp, tmp_path):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    for offset in (80, 140, 200):
        assert tools._add(0, (offset, 160), (offset, 160))
    wait_annotation_cache(reader, qapp)
    for number in (2, 3):
        item = next(item for item in tools._page_balloons(0) if item['balloon']['number'] == number)
        assert tools._commit('delete', 0, annotation_id=item['id'])
        wait_annotation_cache(reader, qapp)
    destination = tmp_path / 'reopened.pdf'
    reader.store.write(reader.ws.pages, str(destination))
    assert reader.open_files_in_tabs([str(destination)])
    wait_annotation_cache(reader, qapp)
    assert tools._add(0, (200, 160), (200, 160))
    assert [item['number'] for item in balloons_on_page(reader, 0)] == [1, 4]
    tools.start_number.setValue(2)
    assert tools._add(0, (140, 160), (140, 160))
    assert sorted(item['number'] for item in balloons_on_page(reader, 0)) == [1, 2, 4]


def test_page_copy_keeps_sequence_after_deleting_last_marker(reader, qapp, tmp_path):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    tools.start_number.setValue(7)
    assert tools._add(0, (100, 160), (100, 160))
    wait_annotation_cache(reader, qapp)
    item, = tools._page_balloons(0)
    assert tools._commit('delete', 0, annotation_id=item['id'])
    ref = reader.ws.pages[0]
    destination = tmp_path / 'duplicated-page.pdf'
    reader.store.write([ref, ref], str(destination))
    with p.open(destination) as doc:
        assert [balloons.read_sequence(page) for page in doc] == [{'arabic-dot': 7}] * 2
        assert all(not list(page.annots()) for page in doc)


def test_renumber_preflight_and_cancel_leave_the_page_untouched(reader, qapp, monkeypatch):
    reader.open_balloon_tools()
    tools = reader.balloon_tools
    for offset in (80, 140):
        assert tools._add(0, (offset, 160), (offset, 160))
    wait_annotation_cache(reader, qapp)
    ref = reader.ws.pages[0]
    previews = []
    monkeypatch.setattr(tools, '_confirm_renumber',
                        lambda index, rows: previews.append((index, rows)) or False)
    tools.start_number.setValue(balloons.MAX_NUMBER)
    tools.renumber_current_page()
    assert not previews and reader.ws.pages[0] is ref
    assert '超出上限' in reader.statusBar().currentMessage()
    tools.start_number.setValue(7)
    tools.renumber_current_page()
    assert previews == [(0, [('1', '7'), ('2', '8')])]
    assert reader.ws.pages[0] is ref
