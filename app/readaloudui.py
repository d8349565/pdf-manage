"""One-click reading controls. Speech and its highlight never become PDF edits."""
from PyQt6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import QPainterPath, QTransform
from PyQt6.QtWidgets import QBoxLayout, QFrame, QHBoxLayout, QLabel, QToolButton

from app.i18n import tr
from app.icons import toolbar_icon
from app.readaloud import WindowsVoice, selection_sentences
from app.rendering import RenderSignals
from app.themes import CommandMenu, set_theme_style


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
        for button, populate in ((self.speed, reader.speed_menu), (self.voice, reader.voice_menu)):
            menu = CommandMenu(button)
            menu.aboutToShow.connect(populate)
            button.setMenu(menu)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
            button.setIconSize(QSize(15, 15))
        self.ocr = self._button(self.options, tr('识别文字'), '', reader.open_ocr, primary=True)
        self.skip = self._button(self.options, tr('下一页'), '', lambda: reader.step(1))
        self.stop = self._button(self.options, tr('停止'), 'speech-stop', reader.stop)
        self.controls = (self.previous, self.play, self.next, self.speed, self.voice)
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
        self.transport.invalidate()
        self.options.invalidate()
        self.row.invalidate()
        for button in (self.previous, self.next, self.speed, self.voice, self.stop, self.play):
            if self.row.sizeHint().width() <= available:
                break
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly if button.menu()
                                      else Qt.ToolButtonStyle.ToolButtonIconOnly)
            if button is self.play:
                self.play.setFixedWidth(44)
            self.transport.invalidate()
            self.options.invalidate()
            self.row.invalidate()
        stacked = self.row.sizeHint().width() + (0 if self.message.isHidden() else 160) > available
        if stacked:
            self.row.setDirection(QBoxLayout.Direction.TopToBottom)
            self.line.hide()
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
        self.timer.setInterval(60)
        self.timer.timeout.connect(self._poll)
        self.signals = RenderSignals(self)
        self.signals.done.connect(self._ready)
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
            tip = label
        else:
            label, icon = tr('朗读'), 'read-aloud'
            tip = tr('朗读选中文字，未选中时从当前页开始')
        button = self.host.aloud_button
        self.bar.label(button, label, icon)
        button.setToolTip(tip)
        button.setStatusTip(tip)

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
        self.selection = bool(selection.text.strip() and selection.page_index is not None)
        if self.selection:
            self.page = selection.page_index
            self.sentences = selection_sentences(selection)
            self.matrix = selection.snapshot['matrix']
            selection.clear()
            self.pos = 0
            self._speak()
        else:
            self._load(self.host.ws.preview_index() or 0)

    def _load(self, page, *, last=False):
        if not 0 <= page < len(self.pages):
            self._complete()
            return
        self.page = page
        self.pos = -1 if last else 0
        self.state = 'loading'
        self.notice = tr('正在准备朗读…')
        self.sentences = []
        self._clear_highlight()
        if page != self.host.ws.preview_index():
            self.host.go_to_page(page + 1)
        self._update()
        self.generation += 1
        key = ('read_aloud', self.generation)
        self.host.rendering.request(self.pages[page], None, key, self.signals,
                                    lambda: key[1] != self.generation or not self._current(),
                                    30, kind='read_aloud')

    def _ready(self, key, result):
        if key[1] != self.generation or not self._current() or self.state != 'loading':
            return
        if result.error or result.cancelled or result.value is None:
            self._error(tr('当前页文字暂时无法读取，请重试。'))
            return
        self.sentences, self.matrix = result.value
        if not self.sentences:
            self.state = 'empty'
            self.notice = tr('本页没有可朗读的文字')
            self._update()
            return
        if self.pos < 0:
            self.pos = len(self.sentences) - 1
        self._speak()

    def _clear_highlight(self):
        self.view.spoken_line = None
        self.view.viewport().update()

    def _highlight(self, *, follow=True):
        if not self.sentences or self.page >= len(self.view.page_rects):
            return
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.WindingFill)
        for x, y, right, bottom in self.sentences[self.pos].boxes:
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
                    self.speaker = WindowsVoice()
                self.speaker.speak(self.sentences[self.pos].text, self.voice, self.rate)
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
            self._speak()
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
                self.speaker = None

    def stop(self):
        self.generation += 1
        self._silence()
        self.speaker = None
        self.state = 'idle'
        self.pages = None
        self.sentences = []
        self.paused = False
        self._clear_highlight()
        self._update()

    def _complete(self):
        self.stop()
        self.host.statusBar().showMessage(tr('朗读完成'), 4000)

    def _error(self, message):
        self._silence()
        self.state = 'error'
        self.notice = message
        self._clear_highlight()
        self._update()

    def _voice_error(self):
        self._error(tr('无法朗读，请检查 Windows 语音包和音频设备。'))
        self.speaker = None

    def open_ocr(self):
        self.stop()
        self.host.open_ocr()

    def speed_menu(self):
        self._menu(self.bar.speed.menu(), self.rates, self.rate, 'speechRate')

    def voice_menu(self):
        choices = {'': tr('自动选择')}
        if self.speaker:
            choices.update(self.speaker.voices)
        self._menu(self.bar.voice.menu(), choices, self.voice if self.voice in choices else '', 'speechVoice')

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
        self.settings.setValue('reading/' + key, value)
        if self.state == 'playing' and self._current():
            self._silence()
            self._speak()
