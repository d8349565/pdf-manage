"""One-click reading controls. Speech and its highlight never become PDF edits."""
from PyQt6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import QPainterPath, QTransform
from PyQt6.QtWidgets import QBoxLayout, QFrame, QHBoxLayout, QLabel, QToolButton

from app.i18n import tr
from app.icons import toolbar_icon
from app.readaloud import WindowsVoice, selection_sentences, speech_start
from app.rendering import RenderSignals
from app.themes import CommandMenu, set_theme_style
from app import voicepack
from app.naturalvoice import NaturalVoice


class SpeechBar(QFrame):
    def __init__(self, reader):
        super().__init__(reader.view.viewport())
        self.hide()
        self.setObjectName('speechBar')
        self.setAccessibleName(tr('朗读'))
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(8, 7, 8, 7)
        self.row.setSpacing(4)
        set_theme_style(self, """
            QFrame#speechBar { background: #FFFFFF; border: 1px solid #C5D5D2; border-radius: 12px; }
            QFrame#speechBar QToolButton {
                min-height: 36px; min-width: 0; padding: 0 7px; border-radius: 7px; font-size: 14px;
            }
            QFrame#speechBar QToolButton:focus { border: 2px solid #0D9488; }
            QFrame#speechBar QToolButton[primary="true"]:focus { border: 2px solid #134E4A; }
            QFrame#speechBar QToolButton::menu-indicator { width: 0; height: 0; }
            QFrame#speechBar QLabel { color: #134E4A; padding: 0 6px; font-size: 14px; }
            QFrame#speechBar QFrame#speechDivider { background: #D5E2DE; border: none; }
        """)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.row.addWidget(self.message)
        self.transport = self._group()
        self.previous = self._button(self.transport, tr('上一句'), 'skip-back', lambda: reader.step(-1))
        self.play = self._button(self.transport, tr('暂停'), 'speech-pause', reader.toggle, primary=True)
        self.next = self._button(self.transport, tr('下一句'), 'skip-forward', lambda: reader.step(1))
        self.line = QFrame()
        self.line.setObjectName('speechDivider')
        self.line.setFixedSize(1, 22)
        self.row.addWidget(self.line)
        self.options = self._group()
        self.speed = self._button(self.options, tr('语速'), 'chevron-down')
        self.voice = self._button(self.options, tr('音色'), 'chevron-down')
        self.sleep = self._button(self.options, tr('定时'), 'chevron-down')
        for button, populate in ((self.speed, reader.speed_menu), (self.voice, reader.voice_menu),
                                 (self.sleep, reader.sleep_menu)):
            menu = CommandMenu(button)
            menu.aboutToShow.connect(populate)
            button.setMenu(menu)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
            button.setIconSize(QSize(15, 15))
        self.ocr = self._button(self.options, tr('识别文字'), '', reader.open_ocr, primary=True)
        self.skip = self._button(self.options, tr('下一页'), '', lambda: reader.step(1))
        self.restart = self._button(self.options, tr('从头听'), '', reader.restart)
        self.stop = self._button(self.options, tr('停止'), 'speech-stop', reader.stop)
        self.controls = (self.previous, self.play, self.next, self.speed, self.voice, self.sleep)
        self.view = reader.view
        self.view.view_changed.connect(self.place)
        self.parentWidget().installEventFilter(self)

    def _group(self):
        group = QHBoxLayout()
        group.setSpacing(4)
        self.row.addLayout(group)
        return group

    def _button(self, group, text, icon, slot=None, *, primary=False):
        button = QToolButton(self)
        button.setProperty('primary', primary)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFixedHeight(38)
        button.setIconSize(QSize(20, 20))
        self.label(button, text, icon)
        if slot is not None:
            button.clicked.connect(slot)
        group.addWidget(button)
        return button

    @staticmethod
    def label(button, text, icon):
        button.setText(text)
        button.setToolTip(text)
        button.setAccessibleName(text)
        if icon:
            button.setIcon(toolbar_icon(icon, '#FFFFFF' if button.property('primary') else '#0F766E',
                                        button.iconSize().width()))

    def display(self, reader):
        active = reader.state == 'playing'
        empty = reader.state == 'empty'
        for button in (*self.controls, self.line):
            button.setVisible(active)
        self.voice.setVisible(active or reader.state == 'error')
        self.restart.setVisible(active and reader.resumed)
        label = tr('定时中') if reader.sleep_timer.isActive() or reader.end_page is not None else tr('定时')
        self.sleep.setText(label)
        self.sleep.setAccessibleName(label)
        self.sleep.setToolTip(label)
        self.ocr.setVisible(empty)
        self.ocr.setEnabled(reader.host.ocr_action.isEnabled())
        self.skip.setVisible(empty and reader.page + 1 < len(reader.pages))
        self.message.setVisible(not active)
        if active:
            self.label(self.play, tr('继续') if reader.paused else tr('暂停'),
                       'speech-play' if reader.paused else 'speech-pause')
            self.previous.setEnabled(reader.pos > 0 or (not reader.selection and reader.page > 0))
            self.next.setEnabled(reader.pos + 1 < len(reader.sentences)
                                 or (not reader.selection and reader.page + 1 < len(reader.pages)))
        else:
            self.message.setToolTip(reader.notice)
        self.label(self.stop, tr('关闭') if empty or reader.state == 'error' else tr('停止'),
                   'x' if empty or reader.state == 'error' else 'speech-stop')
        self.position()
        self.show()
        self.raise_()

    def position(self):
        viewport = self.parentWidget()
        available = max(1, viewport.width() - 16)
        self.row.setDirection(QBoxLayout.Direction.LeftToRight)
        self.line.setVisible(not self.play.isHidden())
        self.play.setFixedWidth(max(self.play.fontMetrics().horizontalAdvance(s)
                                    for s in (tr('暂停'), tr('继续'))) + 56)
        for button in self.findChildren(QToolButton, options=Qt.FindChildOption.FindDirectChildrenOnly):
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly if button.icon().isNull()
                                      else Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.message.setText('')
        def needed():
            self.transport.invalidate()
            self.options.invalidate()
            self.row.invalidate()
            return self.row.sizeHint().width()

        # Give the two groups a row each before removing labels. On a small
        # laptop the user must still be able to find Pause, Resume and Stop.
        stacked = needed() + (0 if self.message.isHidden() else 160) > available
        if stacked:
            self.row.setDirection(QBoxLayout.Direction.TopToBottom)
            self.line.hide()
            for button in (self.speed, self.voice, self.sleep, self.stop, self.previous, self.next):
                if needed() <= available:
                    break
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            for button in (self.previous, self.next, self.stop, self.play):
                if needed() <= available:
                    break
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
                if button is self.play:
                    self.play.setFixedWidth(44)
        if not self.message.isHidden():
            occupied = 18 if stacked else self.row.sizeHint().width()
            space = max(0, available - occupied - 18)
            self.message.setText(self.message.fontMetrics().elidedText(
                self.message.toolTip(), Qt.TextElideMode.ElideRight, space))
        self.row.invalidate()
        size = self.row.sizeHint()
        self.resize(min(available, size.width()), max(54, size.height()))
        self.place()

    def place(self):
        if self.isHidden() and self.view.spoken_line is None and self.message.isHidden():
            return
        viewport = self.parentWidget()
        x = max(0, (viewport.width() - self.width()) // 2)
        y = max(0, viewport.height() - self.height() - 18)
        # At fit-page zoom the last line cannot scroll above the player.
        if self.view.spoken_line and not self.play.isHidden():
            page, path = self.view.spoken_line
            if page < len(self.view.page_rects):
                rect = path.boundingRect().translated(self.view.page_rects[page].topLeft())
                if self.view.mapFromScene(rect).boundingRect().intersects(self.rect().translated(x, y)):
                    y = 12
        self.move(x, y)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize and not self.isHidden():
            self.position()
        return False


class ReadAloud(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.view = host.preview_view
        self.settings = host._window_settings
        self.bar = SpeechBar(self)
        self.timer = QTimer(self)
        self.timer.setInterval(40)
        self.timer.timeout.connect(self._poll)
        self.sleep_timer = QTimer(self)
        self.sleep_timer.setSingleShot(True)
        self.sleep_timer.timeout.connect(self._sleep_done)
        self.end_page = self.minutes = None
        self.checkpoint = None
        self.resumed = False
        self.resume_pos = None
        self.offset = 0
        self.fallback = False
        self.signals = RenderSignals(self)
        self.signals.done.connect(self._ready)
        self.next_signals = RenderSignals(self)
        self.next_signals.done.connect(self._next_ready)
        self.ahead = None
        self.margins = set()
        self.generation = 0
        self.speaker = None
        self.pages = None
        self.state = 'idle'
        self.sentences = []
        self.notice = ''
        self.paused = False
        self.voice = self.settings.value('reading/speechVoice', '', type=str)
        try:
            self.rate = self.settings.value('reading/speechRate', 0, type=int)
        except (ValueError, TypeError):
            self.rate = 0
        self.rates = {-5: tr('慢速'), -2: tr('较慢'), 0: tr('正常') + ' (1.0×)', 2: tr('较快'), 5: tr('快速')}
        if self.rate not in self.rates:
            self.rate = 0

    def _current(self):
        return self.pages is self.host.ws.pages and not self.host._in_arrange() and not self.host._closing

    def _update(self):
        visible = self.state != 'idle' and self._current()
        if visible:
            self.bar.display(self)
        else:
            self.bar.hide()
        if visible and self.state == 'playing':
            label = tr('继续') if self.paused else tr('暂停')
            icon = 'speech-play' if self.paused else 'speech-pause'
            tip = label if self.selection else label + '\n' + tr('单击正文可跳到该处朗读')
        else:
            label, icon = tr('朗读'), 'read-aloud'
            tip = tr('点击朗读，右键下载或切换音色')
        button = self.host.aloud_button
        button.setAccessibleName(label)
        button.setIcon(toolbar_icon(icon, '#0F766E', button.iconSize().width()))
        button.setToolTip(tip)
        button.setStatusTip(tip.replace('\n', ' · '))

    def sync(self):
        if self.state == 'idle':
            return
        if not self._current():
            if self.state != 'playing' or not any(t.ws.pages is self.pages for t in self.host._tabs):
                self.stop()
                return
            if not self.paused:
                self._pause()
            if not self.bar.isHidden() or self.view.spoken_line:
                self._clear_highlight()
                self._update()
        elif self.bar.isHidden():
            self._update()
            self._highlight(follow=False)

    def toggle(self):
        if not self.host.ws.pages or self.host._in_arrange():
            return
        selection = self.host.text_selection
        selection.sync()
        if self._current() and self.state == 'playing':
            if not self.paused:
                self._pause()
            elif self.speaker and self.speaker.paused:
                try:
                    self.speaker.resume()
                except Exception:
                    self._voice_error()
                    return
                self.paused = False
                self.timer.start()
                self._highlight()
                self._update()
            else:
                self.paused = False
                self._speak()
            return
        if self.state == 'loading' and self._current():
            self.stop()
            return
        self.stop()
        pages = self.host.ws.pages
        if not self.host._allow_operation('copy') or self.host.ws.pages is not pages:
            return
        selection.sync()
        self.pages = pages
        self.fallback = False
        self.selection = bool(selection.text.strip() and selection.page_index is not None)
        if self.selection:
            self.page = selection.page_index
            self.sentences = selection_sentences(selection)
            self.page_offset = 0
            self.matrix = selection.snapshot['matrix']
            selection.clear()
            self.pos = 0
            self._speak()
        else:
            self._load(self._start_page())

    def jump_to_text(self, index, point, snapshot):
        if self.state != 'playing' or self.selection or not self._current():
            return
        transform, ok = QTransform(*snapshot['matrix']).inverted()
        if not ok:
            return
        pos = transform.map(point)
        if index == self.page:
            found = speech_start(self.sentences, pos.x(), pos.y(), strict=True)
            if found is not None:
                self._silence()
                self.pos, self.offset = found
                self.paused = False
                self.resumed = True
                self._speak()
                self._remember()
            return
        # A click in the margin on a neighbouring page must not restart playback.
        from app.pdfedits import selection_word
        _, area = selection_word(snapshot['raw'], (pos.x(), pos.y()))
        if not area.is_empty:
            self.read_from(index, point)

    def read_from(self, index, point):
        """Start continuous reading at a point in the displayed page, ignoring saved progress."""
        pages = self.host.ws.pages
        if (not 0 <= index < len(pages) or self.host._in_arrange() or self.host._closing
                or not self.host._allow_operation('copy') or self.host.ws.pages is not pages):
            return
        if self._current() and self.state == 'playing' and not self.selection:
            self._silence()
            if self.end_page is not None and index > self.end_page:
                self._set_sleep()
        else:
            self.stop()
            self.fallback = False
        self.host.text_selection.clear()
        self.pages = pages
        self.selection = self.paused = False
        self.resumed = True
        self.resume_pos = None
        self.margins.clear()
        self._load(self._start_page(index), origin=point)

    def _start_page(self, explicit=None):
        from app.output import stamp
        ws = self.host.ws
        page = (ws.preview_index() or 0) if explicit is None else explicit
        history = self.host.reading_history
        self.checkpoint = None
        if (not ws.path or ws.dirty or not history.enabled
                or self.host.store.is_temporary_source(ws.path)):
            return page
        try:
            fingerprint = stamp(ws.path)
        except OSError:
            return page
        if not fingerprint:
            return page
        self.checkpoint = (ws.path, *fingerprint[-2:])
        saved = (history.find(ws.path) or {}).get('speech') if explicit is None else None
        if (saved and saved[2:4] == list(fingerprint[-2:]) and saved[0] < len(self.pages)
                and page in (0, saved[0])):
            self.resumed = True
            self.resume_pos = (saved[1], saved[4] if len(saved) == 5 else 0)
            return saved[0]
        return page

    def _remember(self, *, clear=False):
        if not self.checkpoint or (not clear and self.state != 'playing'):
            return
        path, size, modified = self.checkpoint
        value = None if clear else (self.page, self.page_offset + self.pos, size, modified)
        if value and self.offset:
            value += (self.offset,)
        self.host.reading_history.remember_speech(path, value)

    def restart(self):
        self._silence()
        self._remember(clear=True)
        self.resumed = self.paused = False
        self._set_sleep()
        self._load(0)

    def _load(self, page, *, last=False, origin=None):
        if not 0 <= page < len(self.pages):
            self._complete()
            return
        cached, self.ahead = self.ahead, None
        if not cached or cached[0] != page:
            cached = None
        if page != getattr(self, 'page', -1) + 1:
            self.margins.clear()
        self.page = page
        self.pos = -1 if last else 0
        self.origin = origin
        self.offset = 0
        self.state = 'loading'
        self.notice = tr('正在准备朗读…')
        self.sentences = []
        self._clear_highlight()
        if page != self.host.ws.preview_index():
            self.host.go_to_page(page + 1)
        self.generation += 1
        key = ('read_aloud', self.generation)
        if cached and cached[1] is not None:
            self._ready(key, cached[1])
            return
        self._update()
        self.host.rendering.request(self.pages[page], None, key, self.signals,
                                    lambda: key[1] != self.generation or not self._current(),
                                    30, kind='read_aloud')

    def _ready(self, key, result):
        if key[1] != self.generation or not self._current() or self.state != 'loading':
            return
        if result.error or result.cancelled or result.value is None:
            self._error(tr('当前页文字暂时无法读取，请重试。'))
            return
        items, self.matrix = result.value
        self.sentences = self._without_repeated_edges(items)
        self.margins = {(s.margin, s.text) for s in items if s.margin}
        if not self.sentences:
            self.state = 'empty'
            self.notice = tr('本页没有可朗读的文字')
            self._update()
            return
        self.page_offset = items.index(self.sentences[0])
        if self.origin is not None:
            transform, ok = QTransform(*self.matrix).inverted()
            point = transform.map(self.origin)
            found = speech_start(self.sentences, point.x(), point.y()) if ok else None
            if found is not None:
                self.pos, self.offset = found
        elif self.resume_pos is not None:
            pos, offset = self.resume_pos
            self.pos = max(0, min(pos - self.page_offset, len(self.sentences) - 1))
            if self.pos == pos - self.page_offset and offset < len(self.sentences[self.pos].text):
                self.offset = offset
            self.resume_pos = None
        elif self.pos < 0:
            self.pos = len(self.sentences) - 1
        self._speak()
        if self.pos == 0 or self.origin is not None:
            self._remember()

    def _without_repeated_edges(self, items):
        return [s for s in items if (s.margin, s.text) not in self.margins] or items

    def _prefetch(self):
        following = self.sentences[self.pos + 1:self.pos + 3]
        page = self.page + 1
        if (len(following) < 2 and not self.selection and page < len(self.pages)
                and (self.end_page is None or page <= self.end_page)):
            if self.ahead is None:
                self.ahead = (page, None)
                key = ('speech_next', self.generation)
                self.host.rendering.request(self.pages[page], None, key, self.next_signals,
                                            lambda: key[1] != self.generation or not self._current(),
                                            5, kind='read_aloud')
            elif self.ahead[1] is not None:
                following.extend(self._without_repeated_edges(self.ahead[1].value[0])[:2-len(following)])
        self.speaker.prefetch(following, self.rate)

    def _next_ready(self, key, result):
        if (key[1] != self.generation or not self._current() or self.ahead is None
                or result.cancelled or result.error or result.value is None):
            return
        self.ahead = (self.page + 1, result)
        if not self.paused and isinstance(self.speaker, NaturalVoice):
            try:
                self._prefetch()
            except Exception:
                self._voice_error()

    def _clear_highlight(self):
        self.view.spoken_line = None
        self.view.viewport().update()

    def _highlight(self, *, follow=True):
        if not self.sentences or self.page >= len(self.view.page_rects):
            return
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.WindingFill)
        for x, y, right, bottom in self.sentences[self.pos].from_offset(self.offset).boxes:
            path.addRect(QRectF(x, y, right - x, bottom - y))
        path = QTransform(*self.matrix).map(path)
        self.view.spoken_line = self.page, path
        self.view.viewport().update()
        if follow and not path.isEmpty():
            if not self.view.is_page_shown(self.page):
                self.host.go_to_page(self.page + 1)
            rect = path.boundingRect().translated(self.view.page_rects[self.page].topLeft())
            visible = self.view.viewport().rect().adjusted(0, 0, 0, -self.bar.height() - 24)
            if not visible.contains(self.view.mapFromScene(rect).boundingRect()):
                self.view.ensureVisible(rect, 16, self.bar.height() + 24)
        self.bar.place()

    def _speak(self):
        if not self._current() or not self.sentences:
            self.stop()
            return
        if not self.paused:
            try:
                if self.speaker is None:
                    if (not self.fallback and self.voice in ('', voicepack.NATURAL)
                            and voicepack.installed()):
                        try:
                            self.speaker = NaturalVoice()
                            self.host.statusBar().showMessage(tr('正在准备朗读…'), 2500)
                        except Exception:
                            self._fallback()
                    if self.speaker is None:
                        self.speaker = WindowsVoice()
                sentence = self.sentences[self.pos]
                text = sentence.text[self.offset:]
                if isinstance(self.speaker, NaturalVoice):
                    self.speaker.speak(text, self.voice, self.rate, sentence.boundary)
                    self._prefetch()
                else:
                    self.speaker.speak(text, self.voice, self.rate)
            except Exception:
                self._voice_error()
                return
            self.timer.start()
        self.state = 'playing'
        self._update()
        self._highlight()

    def _pause(self):
        self.timer.stop()
        try:
            self.speaker.pause()
        except Exception:
            self._voice_error()
            return
        self.paused = True
        self._remember()
        self._update()

    def _poll(self):
        if not self._current():
            self.sync()
            return
        try:
            if not self.speaker.finished():
                return
        except Exception:
            self._voice_error()
            return
        self.timer.stop()
        if self.pos + 1 < len(self.sentences):
            self.pos += 1
            self.offset = 0
            self._speak()
        elif self.end_page is not None and self.page >= self.end_page:
            self._sleep_done()
        elif self.selection or self.page + 1 == len(self.pages):
            self._complete()
        else:
            self._load(self.page + 1)

    def step(self, delta):
        if not self._current() or self.state not in ('playing', 'empty'):
            return
        target = self.pos + delta
        if 0 <= target < len(self.sentences):
            self._silence()
            self.pos = target
            self.offset = 0
            self._speak()
        elif not self.selection and 0 <= self.page + delta < len(self.pages):
            self._silence()
            self._load(self.page + delta, last=delta < 0)

    def _silence(self):
        self.timer.stop()
        if self.speaker:
            try:
                self.speaker.stop()
            except Exception:
                self._release()

    def _release(self):
        speaker, self.speaker = self.speaker, None
        if isinstance(speaker, NaturalVoice):
            speaker.close()

    def stop(self):
        self.generation += 1
        self.ahead = None
        self.margins.clear()
        self._remember()
        self.checkpoint = None
        self.resumed = False
        self.resume_pos = None
        self.offset = 0
        self.sleep_timer.stop()
        self.end_page = self.minutes = None
        self._silence()
        self._release()
        self.state = 'idle'
        self.pages = None
        self.sentences = []
        self.paused = False
        self._clear_highlight()
        self._update()

    def _complete(self):
        self._remember(clear=True)
        self.checkpoint = None
        self.stop()
        self.host.statusBar().showMessage(tr('朗读完成'), 4000)

    def _error(self, message):
        self._silence()
        self.state = 'error'
        self.notice = message
        self._clear_highlight()
        self._update()

    def _voice_error(self):
        if isinstance(self.speaker, NaturalVoice) and self._current() and not self.fallback:
            self._silence()
            self._release()
            self._fallback()
            self._speak()
            return
        self._error(tr('无法朗读，请检查 Windows 语音包和音频设备。'))
        self._release()

    def _fallback(self):
        self.fallback = True
        self.host.statusBar().showMessage(tr('自然女声暂时不可用，已切换到 Windows 语音。'), 6000)

    def open_ocr(self):
        self.stop()
        self.host.open_ocr()

    def speed_menu(self):
        self._menu(self.bar.speed.menu(), self.rates, self.rate, 'speechRate')

    def sleep_menu(self):
        menu = self.bar.sleep.menu()
        menu.clear()
        for minutes in (15, 30, 60):
            action = menu.addAction(tr('{p0} 分钟后停止', p0=minutes))
            action.setCheckable(True)
            action.setChecked(self.minutes == minutes)
            action.triggered.connect(lambda checked, m=minutes: self._set_sleep(m))
        if not self.selection:
            menu.addAction(tr('读完本页停止')).triggered.connect(lambda: self._set_sleep(end=self.page))
            menu.addAction(tr('读完本章停止')).triggered.connect(self._until_chapter)
        menu.addSeparator()
        off = menu.addAction(tr('关闭定时'))
        off.setEnabled(self.sleep_timer.isActive() or self.end_page is not None)
        off.triggered.connect(lambda: self._set_sleep())

    def _set_sleep(self, minutes=None, *, end=None):
        self.sleep_timer.stop()
        self.minutes, self.end_page = minutes, end
        if minutes:
            self.sleep_timer.start(minutes * 60000)
        self._update()

    def _until_chapter(self):
        from app.progress import run_operation
        pages = self.pages
        outline = self.host.ws.outline
        if outline is None:
            try:
                outline = run_operation(self.host, tr('读取大纲'),
                                        lambda progress: self.host.store.outline_entries(pages))
            except Exception:
                outline = ()
        if not self._current() or pages is not self.pages:
            return
        indices = {ref.page_id: i for i, ref in enumerate(pages)}
        chapters = [indices[e.target_id] for e in outline if e.level == 1 and e.target_id in indices]
        if not chapters:
            self.host.statusBar().showMessage(tr('没有章节书签，可选择按时间或本页停止。'), 5000)
            return
        self._set_sleep(end=min((i for i in chapters if i > self.page), default=len(pages)) - 1)

    def _sleep_done(self):
        if self.end_page is not None and self.checkpoint and self.page == self.end_page:
            path, size, modified = self.checkpoint
            next_page = self.page + 1
            value = (next_page, 0, size, modified) if next_page < len(self.pages) else None
            self.host.reading_history.remember_speech(path, value)
            self.checkpoint = None
        self.stop()
        self.host.statusBar().showMessage(tr('已按定时设置停止朗读'), 5000)

    def voice_menu(self):
        menu = self.bar.voice.menu()
        installed = voicepack.installed()
        choices = {voicepack.NATURAL: tr('自然女声（离线）')} if installed else {}
        choices[voicepack.SYSTEM] = tr('Windows 自动选择')
        try:
            system = self.speaker if isinstance(self.speaker, WindowsVoice) else WindowsVoice()
            for key, name in system.voices.items():
                if 'Huihui Desktop' in name:
                    name = tr('慧慧（普通话）')
                elif 'Zira Desktop' in name:
                    name = tr('Zira（英语）')
                choices[key] = name
        except Exception:
            pass
        current = self.voice or (voicepack.NATURAL if installed else voicepack.SYSTEM)
        if current not in choices or self.fallback:
            current = voicepack.SYSTEM
        self._menu(menu, choices, current, 'speechVoice')
        menu.addSeparator()
        download = tr('重新下载自然女声') if installed else tr('下载自然女声')
        menu.addAction(download + ' (151 MB)').triggered.connect(lambda: self._install_voice(False))
        menu.addAction(tr('导入离线语音包…')).triggered.connect(lambda: self._install_voice(True))

    def _install_voice(self, local):
        from app.voicepackui import install_voice
        running = self.state == 'playing' and not self.paused
        if running:
            self._pause()
        if isinstance(self.speaker, NaturalVoice):
            self._silence()
            self._release()
        ok = install_voice(self.host, local=local)
        if ok:
            self.host.statusBar().showMessage(tr('自然女声已安装'), 4000)
            if running:
                self.paused = False
            self._change('speechVoice', voicepack.NATURAL)
            if self.state == 'error' and self._current():
                self.toggle()
        elif running and self._current() and self.paused:
            self.toggle()

    def _menu(self, menu, choices, current, key):
        menu.clear()
        for value, label in choices.items():
            action = menu.addAction(label.replace('&', '&&'))
            action.setCheckable(True)
            action.setChecked(current == value)
            action.triggered.connect(lambda checked, v=value: self._change(key, v))

    def _change(self, key, value):
        if key == 'speechRate':
            self.rate = value
        else:
            self.voice = value
            self.fallback = False
        self.settings.setValue('reading/' + key, value)
        if self.state == 'playing' and self._current():
            self._silence()
            if key == 'speechVoice':
                self._release()
            self._speak()
