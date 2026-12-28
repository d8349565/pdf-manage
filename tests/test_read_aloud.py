"""Reader speech behavior with generated pages, isolated preferences and a silent audio device."""
import pytest
import pymupdf
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app import readaloudui
from app.readaloud import page_sentences, speech_start
from app.ui import MainWindow


class SilentVoice:
    voices = {'cn': 'Chinese', 'en': 'English'}

    def __init__(self):
        self.spoken = []
        self.active = self.paused = self.done = False

    def speak(self, text, voice, rate):
        self.spoken.append((text, voice, rate))
        self.active = True
        self.done = False

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def stop(self):
        self.active = self.paused = False

    def finished(self):
        return self.done


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def make_book(path):
    with pymupdf.open() as doc:
        for line in ('First line. Next sentence!', 'Read page two.'):
            page = doc.new_page(width=430, height=600)
            page.insert_text((40, 90), line, fontsize=18)
        image = doc[0].get_pixmap()
        page = doc.new_page(width=430, height=600)
        page.insert_image(page.rect, stream=image.tobytes('png'))
        page = doc.new_page(width=430, height=600)
        page.insert_text((40, 90), 'Last page.', fontsize=18)
        doc.save(path)
    return str(path)


@pytest.fixture
def reader(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(readaloudui, 'WindowsVoice', SilentVoice)
    window = MainWindow(resume_last=False)
    window.resize(1280, 850)
    window.show()
    assert window.open_files_in_tabs([make_book(tmp_path / 'book.pdf')])
    window._set_zoom(1)
    QTest.qWait(100)
    yield window
    for tab in window._tabs:
        tab.ws.reset()
    window.close()
    qapp.processEvents()


def wait_ready(player):
    for _ in range(200):
        if player.state != 'loading':
            return
        QTest.qWait(10)
    pytest.fail('No response to read-aloud request')


def start(window):
    button = window.aloud_button
    assert button.isVisible() and button.accessibleName() == '朗读'
    assert button.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
    assert not button.text() and not button.icon().isNull()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    player = window._aloud
    wait_ready(player)
    return player


def finish_sentence(player):
    player.speaker.done = True
    player._poll()
    wait_ready(player)


def test_single_click_starts_here_then_follows_pages_and_stops_at_image(reader):
    pages = reader.ws.pages
    player = start(reader)
    assert player.speaker.spoken == [('First line.', '', 0)]
    assert player.bar.isVisible() and player.bar.play.text() == '暂停'
    assert not player.bar.previous.isEnabled()
    first = reader.preview_view.spoken_line[1].boundingRect()
    assert first.left() == pytest.approx(40, abs=1)
    finish_sentence(player)
    assert player.speaker.spoken[-1][0] == 'Next sentence!'
    assert reader.preview_view.spoken_line[1].boundingRect().left() > first.right()
    finish_sentence(player)
    assert player.speaker.spoken[-1][0] == 'Read page two.'
    assert reader.ws.preview_index() == 1
    finish_sentence(player)
    assert player.state == 'empty' and player.bar.ocr.isVisible() and player.bar.skip.isVisible()
    assert reader.preview_view.spoken_line is None
    player.bar.skip.click()
    wait_ready(player)
    assert player.speaker.spoken[-1][0] == 'Last page.'
    finish_sentence(player)
    assert player.state == 'idle' and not player.bar.isVisible()
    assert reader.ws.pages is pages and not reader.ws.dirty


def test_current_page_pause_resume_step_back_and_stop(reader):
    reader.go_to_page(2)
    player = start(reader)
    assert player.speaker.spoken[0][0] == 'Read page two.'
    reader.aloud_button.click()
    assert player.paused and player.speaker.paused and not player.timer.isActive()
    assert player.bar.play.text() == '继续'
    player.bar.play.click()
    assert not player.paused and len(player.speaker.spoken) == 1
    player.bar.previous.click()
    wait_ready(player)
    assert reader.ws.preview_index() == 0 and player.speaker.spoken[-1][0] == 'Next sentence!'
    player.bar.play.click()
    player.bar.previous.click()
    assert not player.speaker.active and player.paused
    player.bar.play.click()
    assert player.speaker.spoken[-1][0] == 'First line.'
    speaker = player.speaker
    player.bar.stop.click()
    assert not player.timer.isActive() and not speaker.active
    assert reader.aloud_button.accessibleName() == '朗读' and reader.preview_view.spoken_line is None
    assert not reader.aloud_button.text() and reader._active_aloud() is None


def test_selected_text_never_leaks_into_surrounding_document(reader):
    view = reader.preview_view
    reader.store.text_snapshot(reader.ws.pages[0], include_tables=False)
    vp = view.viewport()
    start_pt, end_pt = [view.mapFromScene(view.page_rects[0].topLeft() + QPointF(x, 85))
                        for x in (39, 110)]
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, pos=start_pt)
    QTest.mouseMove(vp, end_pt)
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=end_pt)
    selected = reader.text_selection.text
    assert selected and 'Next' not in selected
    player = start(reader)
    assert player.selection and player.speaker.spoken[0][0] == selected.strip()
    assert not player.bar.next.isEnabled()
    speaker = player.speaker
    finish_sentence(player)
    assert len(speaker.spoken) == 1 and not player.bar.isVisible()
    assert reader.ws.preview_index() == 0 and not reader.ws.dirty


def test_voice_rate_remembered_and_switches_never_autoplay(reader, tmp_path):
    player = start(reader)
    player.speed_menu()
    player.bar.speed.menu().actions()[-1].trigger()
    player.voice_menu()
    player.bar.voice.menu().actions()[1].trigger()
    assert player.speaker.spoken[-1] == ('First line.', 'cn', 5)
    reader.set_work_mode(1)
    assert player.speaker.paused and player.bar.isHidden()
    reader.set_work_mode(0)
    assert player.bar.isVisible() and player.paused
    reader.aloud_button.click()
    assert reader.open_files_in_tabs([make_book(tmp_path / 'second.pdf')])
    assert player.bar.isHidden() and player.speaker.paused
    assert reader._active_aloud() is None
    assert reader.preview_view.spoken_line is None
    reader.step_tab(-1)
    assert player.paused and reader.aloud_button.accessibleName() == '继续'
    assert reader._active_aloud() is player
    reader._window_settings.sync()
    reopened = MainWindow(resume_last=False)
    try:
        reopened.show()
        assert reopened.open_files_in_tabs([make_book(tmp_path / 'third.pdf')])
        new = start(reopened)
        assert new.speaker.spoken == [('First line.', 'cn', 5)]
    finally:
        reopened.ws.reset()
        reopened.close()


def test_image_page_offers_ocr_without_automatically_changing_file(reader, monkeypatch):
    calls = []
    reader.go_to_page(3)
    monkeypatch.setattr(reader, 'open_ocr', lambda: calls.append(reader.ws.preview_index()))
    player = start(reader)
    assert player.speaker is None and not calls
    player.bar.ocr.click()
    assert calls == [2] and player.state == 'idle' and not reader.ws.dirty


def test_failed_voice_can_retry_and_closing_cancels(reader, monkeypatch):
    def unavailable():
        raise OSError('unavailable')

    monkeypatch.setattr(readaloudui, 'WindowsVoice', unavailable)
    player = start(reader)
    assert player.state == 'error' and 'Windows' in player.bar.message.toolTip()
    assert reader.preview_view.spoken_line is None
    monkeypatch.setattr(readaloudui, 'WindowsVoice', SilentVoice)
    start(reader)
    speaker = player.speaker
    reader.close_current_file()
    assert not speaker.active and player.state == 'idle'


def test_stop_while_loading_discards_late_text(reader, monkeypatch):
    from app.rendering import RenderResult

    requests = []
    monkeypatch.setattr(reader.rendering, 'request', lambda *a, **kw: requests.append(a))
    reader.aloud_button.click()
    player = reader._aloud
    assert player.state == 'loading'
    key = requests[-1][2]
    player.stop()
    player._ready(key, RenderResult(reader.rendering.generation, value=([], None)))
    assert player.state == 'idle' and player.speaker is None


def test_multicolumn_ocr_and_page_number():
    with pymupdf.open() as doc:
        page = doc.new_page()
        for row in range(8):
            for x, label in [(36, 'Left'), (336, 'Right')]:
                page.insert_text((x, 95 + row * 20), f'{label} line {row} costs 3.14.', render_mode=3)
        page.insert_text((290, 830), '1')
        sentences, _ = page_sentences(dict(raw=page.get_text('rawdict'), matrix=tuple(page.rotation_matrix)))
    assert [s.text for s in sentences] == [f'{k} line {i} costs 3.14.' for k in ('Left', 'Right') for i in range(8)]


def wrapped_book(path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=530, height=600)
        for x, y, text in [(88, 90, '前一句。稳'), (40, 144, '步向前。'),
                           (88, 217, '二楼将采用新制定的图书管理制度'), (40, 271, '规范。'),
                           (88, 344, '最后一句。')]:
            page.insert_text((x, y), text, fontname='china-s', fontsize=19)
        doc.new_page().insert_text((42, 90), '下一页。', fontname='china-s', fontsize=19)
        doc.save(path)
    return str(path)


def test_double_spaced_indented_chinese_wraps_keep_one_highlight_per_line(tmp_path):
    with pymupdf.open(wrapped_book(tmp_path / 'wrapped.pdf')) as doc:
        items, _ = page_sentences(dict(raw=doc[0].get_text('rawdict'), matrix=(1, 0, 0, 1, 0, 0)))
    assert [s.text for s in items] == ['前一句。', '稳步向前。', '二楼将采用新制定的图书管理制度规范。', '最后一句。']
    assert [len(s.boxes) for s in items] == [1, 2, 2, 1]
    assert speech_start(items, 49, 136, strict=True) == (1, 1)
    assert speech_start(items, 410, 136, strict=True) is None
    assert items[1].from_offset(1).boxes == items[1].boxes[1:]


def test_wrapped_selection_clipped_to_last_glyph_never_adds_other_text(reader, tmp_path):
    assert reader.open_files_in_tabs([wrapped_book(tmp_path / 'clipped.pdf')])
    reader.store.text_snapshot(reader.ws.pages[0], include_tables=False)
    view = reader.preview_view
    vp = view.viewport()
    a, b = [view.mapFromScene(view.page_rects[0].topLeft() + point)
            for point in (QPointF(164, 82), QPointF(78, 136))]
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, pos=b)
    QTest.mouseMove(vp, a)
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=a)
    p = start(reader)
    assert p.selection and [s.text for s in p.sentences] == ['稳步向']
    assert p.speaker.spoken[0][0] == '稳步向'
    assert len(p.sentences[0].boxes) == 2


def test_read_here_overrides_history_and_resumes_mid_sentence(reader, tmp_path):
    assert reader.open_files_in_tabs([wrapped_book(tmp_path / 'start.pdf')])
    player = start(reader)
    finish_sentence(player)
    player.stop()
    player.read_from(0, QPointF(138, 210))
    wait_ready(player)
    expected = '将采用新制定的图书管理制度规范。'
    assert player.speaker.spoken[0][0] == expected
    assert player.view.spoken_line[1].boundingRect().top() > 185
    player.stop()
    player = start(reader)
    assert player.speaker.spoken[0][0] == expected
    finish_sentence(player)
    assert player.speaker.spoken[-1][0] == '最后一句。'
    finish_sentence(player)
    assert player.speaker.spoken[-1][0] == '下一页。'
    assert not reader.ws.dirty


def test_context_menu_from_selection_continues_after_it(reader, tmp_path, monkeypatch):
    from PyQt6.QtGui import QContextMenuEvent
    from PyQt6.QtWidgets import QMenu

    assert reader.open_files_in_tabs([wrapped_book(tmp_path / 'menu.pdf')])
    reader.store.text_snapshot(reader.ws.pages[0], include_tables=False)
    reader.store.prepare_annotations(reader.ws.pages[0])
    player = start(reader)
    player.bar.play.click()
    assert player.paused
    view = reader.preview_view
    vp = view.viewport()
    a, b = [view.mapFromScene(view.page_rects[0].topLeft() + QPointF(x, 210)) for x in (126, 183)]
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, pos=b)
    QTest.mouseMove(vp, a)
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=a)
    assert reader.text_selection.text == '将采用'

    def invoke(label, point):
        def choose(menu, where):
            action = next(a for a in menu.actions() if a.text() == label)
            assert action.isEnabled()
            action.trigger()
            return action

        monkeypatch.setattr(QMenu, 'exec', choose)
        QApplication.sendEvent(vp, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point,
                                                      vp.mapToGlobal(point)))
        wait_ready(reader._aloud)

    invoke('从选区开头往下读', b - (b - a) / 4)
    p = reader._aloud
    assert not p.paused
    assert not p.selection and p.speaker.spoken[-1][0] == '将采用新制定的图书管理制度规范。'
    finish_sentence(p)
    assert p.speaker.spoken[-1][0] == '最后一句。'
    invoke('从这里朗读', view.mapFromScene(view.page_rects[0].topLeft() + QPointF(49, 136)))
    assert p.speaker.spoken[-1][0] == '步向前。'
    assert not reader.ws.dirty


def test_rotated_read_here_does_not_bypass_copy_restriction(reader, monkeypatch):
    from PyQt6.QtGui import QTransform

    reader.rotate(90)
    reader.refresh()
    p = reader._ensure_aloud()
    matrix = reader.store.text_snapshot(reader.ws.pages[0], include_tables=False)['matrix']
    point = QTransform(*matrix).map(QPointF(124, 85))
    with monkeypatch.context() as patch:
        patch.setattr(reader, '_allow_operation', lambda op: False)
        p.read_from(0, point)
        assert p.state == 'idle' and p.speaker is None
    p.read_from(0, point)
    wait_ready(p)
    assert p.speaker.spoken[0][0] == 'Next sentence!'
    assert p.view.spoken_line[1].contains(point)
    p.stop()
    reader.ws.undo_stack.undo()


def test_playing_single_click_jumps_drag_double_click_and_whitespace_do_not(reader, monkeypatch):
    monkeypatch.setattr(QApplication, 'doubleClickInterval', lambda: 50)
    reader.store.text_snapshot(reader.ws.pages[0], include_tables=False)
    p = start(reader)
    view = reader.preview_view
    vp = view.viewport()

    def at(x):
        return view.mapFromScene(view.page_rects[0].topLeft() + QPointF(x, 85))

    QTest.mouseClick(vp, Qt.MouseButton.LeftButton, pos=at(350))
    QTest.qWait(100)
    assert len(p.speaker.spoken) == 1
    QTest.mouseClick(vp, Qt.MouseButton.LeftButton, pos=at(124))
    QTest.mouseDClick(vp, Qt.MouseButton.LeftButton, pos=at(124))
    QTest.qWait(100)
    assert reader.text_selection.text and len(p.speaker.spoken) == 1
    QTest.mousePress(vp, Qt.MouseButton.LeftButton, pos=at(40))
    QTest.mouseMove(vp, at(110))
    QTest.mouseRelease(vp, Qt.MouseButton.LeftButton, pos=at(110))
    QTest.qWait(100)
    assert reader.text_selection.text and len(p.speaker.spoken) == 1
    p.bar.play.click()
    assert p.paused
    QTest.mouseClick(vp, Qt.MouseButton.LeftButton, pos=at(124))
    QTest.qWait(100)
    assert not p.paused and p.speaker.spoken[-1][0] == 'Next sentence!'
    assert len(p.speaker.spoken) == 2


def test_reject_protected_text_and_stop_for_document_edit(reader, monkeypatch):
    calls = []
    with monkeypatch.context() as patch:
        patch.setattr(reader, '_allow_operation', lambda operation: calls.append(operation) or False)
        reader.aloud_button.click()
        assert calls == ['copy'] and reader._aloud.speaker is None
    player = start(reader)
    speaker = player.speaker
    reader.rotate(90)
    reader.refresh()
    assert player.state == 'idle' and not speaker.active
    assert reader.preview_view.spoken_line is None
    reader.ws.undo_stack.undo()


def test_bar_avoids_last_line_and_rotated_pages_use_display_coordinates(reader, tmp_path):
    path = tmp_path / 'bottom.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page(width=420, height=600)
        page.insert_text((132, 583), 'At the bottom.', fontsize=18)
        doc.save(path)
    assert reader.open_files_in_tabs([str(path)])
    reader._set_zoom_mode('page')
    QTest.qWait(100)
    player = start(reader)
    view = reader.preview_view
    line = view.spoken_line[1].boundingRect().translated(view.page_rects[0].topLeft())
    assert not player.bar.geometry().intersects(view.mapFromScene(line).boundingRect())
    player.stop()
    reader.rotate(90)
    reader.refresh()
    QTest.qWait(100)
    player = start(reader)
    box = view.spoken_line[1].boundingRect()
    assert box.height() > box.width() and box.center().x() < 60
    assert player.speaker.spoken[0][0] == 'At the bottom.'
    player.stop()
    reader.ws.undo_stack.undo()


def test_read_aloud_uses_stable_icons_and_accessible_names_with_large_font(reader, qapp):
    from app.themes import current_theme, current_font_scale, theme_manager
    from PyQt6.QtCore import QPoint, QRect

    theme, scale = current_theme().key, current_font_scale()
    try:
        theme_manager().apply('night', font_scale=120)
        reader.resize(980, 680)
        qapp.processEvents()
        player = start(reader)
        button = reader.aloud_button
        assert button.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
        assert not button.text() and button.accessibleName() == '暂停' and '暂停' in button.toolTip()
        assert button.size() == reader.search_button.size()
        playing = button.geometry()
        assert player.bar.play.height() >= 36
        before = player.bar.play.mapTo(reader, QPoint())
        player.bar.play.click()
        qapp.processEvents()
        assert button.geometry() == playing and not button.text() and button.accessibleName() == '继续'
        assert player.bar.play.mapTo(reader, QPoint()) == before
        reader.immersive.auto_action.setChecked(False)
        reader.act_pages.setChecked(True)
        reader.act_tools.setChecked(True)
        QTest.qWait(100)
        bar = player.bar
        rects = []
        for button in (*bar.controls, bar.stop):
            assert button.isVisible() and button.accessibleName()
            rect = QRect(button.mapTo(bar, QPoint()), button.size())
            assert bar.rect().contains(rect) and not any(r.intersects(rect) for r in rects)
            rects.append(rect)
        assert reader.preview_view.viewport().rect().contains(bar.geometry())
    finally:
        theme_manager().apply(theme, font_scale=scale)


class MockNatural(SilentVoice):
    closed = False

    def speak(self, text, voice, rate, boundary=''):
        self.boundary = boundary
        super().speak(text, voice, rate)

    def prefetch(self, items, rate):
        self.pending = [item.text for item in items]

    def close(self):
        self.closed = True


def test_pack_default_single_click_prefetch_fallback_and_choice(reader, monkeypatch):
    monkeypatch.setattr(readaloudui.voicepack, 'installed', lambda: True)
    monkeypatch.setattr(readaloudui, 'NaturalVoice', MockNatural)
    player = start(reader)
    natural = player.speaker
    assert isinstance(natural, MockNatural)
    assert natural.spoken[0][0] == 'First line.'
    for _ in range(150):
        if len(natural.pending) == 2:
            break
        QTest.qWait(10)
    assert natural.pending == ['Next sentence!', 'Read page two.']
    natural.finished = lambda: 1 / 0
    player._poll()
    assert natural.closed and player.fallback
    assert type(player.speaker) is SilentVoice
    assert player.speaker.spoken[0][0] == 'First line.'
    player.voice_menu()
    player.bar.voice.menu().actions()[0].trigger()
    assert isinstance(player.speaker, MockNatural) and not player.fallback
    player.voice_menu()
    player.bar.voice.menu().actions()[1].trigger()
    assert type(player.speaker) is SilentVoice
    player.stop()
    assert type(start(reader).speaker) is SilentVoice


def test_natural_voice_startup_failure_is_automatic(reader, monkeypatch):
    class Missing(MockNatural):
        def __init__(self):
            raise OSError('unavailable')

    monkeypatch.setattr(readaloudui.voicepack, 'installed', lambda: True)
    monkeypatch.setattr(readaloudui, 'NaturalVoice', Missing)
    p = start(reader)
    assert p.fallback and type(p.speaker) is SilentVoice
    finish_sentence(p)
    assert p.speaker.spoken[-1][0] == 'Next sentence!'


def test_missing_package_only_downloads_on_request(reader, monkeypatch):
    from app import voicepackui
    calls = []
    monkeypatch.setattr(readaloudui.voicepack, 'installed', lambda: bool(calls))
    monkeypatch.setattr(readaloudui, 'NaturalVoice', MockNatural)
    monkeypatch.setattr(voicepackui, 'install_voice', lambda parent, local: calls.append(local) or True)
    p = start(reader)
    assert type(p.speaker) is SilentVoice and not calls
    p.voice_menu()
    action = next(a for a in p.bar.voice.menu().actions() if '下载自然女声' in a.text())
    assert not calls
    action.trigger()
    assert calls == [False] and isinstance(p.speaker, MockNatural)
    assert not p.paused and p.speaker.spoken[0][0] == 'First line.'


def test_listening_position_and_restart(reader, qapp):
    path = reader.ws.path
    player = start(reader)
    finish_sentence(player)
    player.stop()
    assert reader.reading_history.find(path)['speech'][:2] == [0, 1]
    reopened = MainWindow(resume_last=False)
    try:
        reopened.show()
        assert reopened.open_files_in_tabs([path])
        assert reopened._aloud is None
        p = start(reopened)
        assert p.speaker.spoken[0][0] == 'Next sentence!'
        assert p.bar.restart.isVisible()
        p.bar.restart.click()
        wait_ready(p)
        assert p.speaker.spoken[-1][0] == 'First line.'
        assert not p.bar.restart.isVisible()
        assert not reopened.ws.dirty
    finally:
        reopened.ws.reset()
        reopened.close()
        qapp.processEvents()


def test_no_resume_after_history_cleared_or_disabled(reader):
    p = start(reader)
    finish_sentence(p)
    reader.reading_history.clear()
    p.stop()
    assert not reader.reading_history.entries
    reader._window_settings.setValue('reading/historyEnabled', False)
    reader.reading_history.sync_enabled()
    assert start(reader).speaker.spoken[0][0] == 'First line.'
    p.stop()
    assert not reader.reading_history.entries


def test_sleep_timer_and_end_of_chapter(reader, monkeypatch):
    from app.workspace import OutlineEntry

    p = start(reader)
    p.sleep_menu()
    p.bar.sleep.menu().actions()[0].trigger()
    assert p.sleep_timer.isActive() and p.minutes == 15
    assert p.bar.sleep.text() == '定时中'
    p.sleep_timer.timeout.emit()
    assert p.state == 'idle' and not p.sleep_timer.isActive()
    p = start(reader)
    monkeypatch.setattr(reader.store, 'outline_entries', lambda pages: [
        OutlineEntry(1, 'Start', pages[0].page_id), OutlineEntry(1, 'Second', pages[1].page_id)])
    p._until_chapter()
    assert p.end_page == 0
    finish_sentence(p)
    finish_sentence(p)
    assert p.state == 'idle' and reader.ws.preview_index() == 0


def test_repeat_header_is_skipped_but_body_remains(reader, tmp_path):
    book = tmp_path / 'headers.pdf'
    with pymupdf.open() as doc:
        for i in range(2):
            page = doc.new_page()
            page.insert_text((35, 26), 'Daily report')
            page.insert_text((35, 120), 'Keep this line.')
            page.insert_text((35, 180), f'Amount {i}.')
            page.insert_text((35, 820), 'Confidential')
        doc.save(book)
    assert reader.open_files_in_tabs([str(book)])
    p = start(reader)
    assert [s.text for s in p.sentences] == ['Daily report', 'Keep this line.', 'Amount 0.', 'Confidential']
    for _ in range(4):
        finish_sentence(p)
    assert [s.text for s in p.sentences] == ['Keep this line.', 'Amount 1.']
    assert not reader.ws.dirty
