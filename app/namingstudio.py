"""Visual naming rule editor. Only explicit exports write outside the local profile."""
from collections import Counter, OrderedDict
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from queue import Empty, SimpleQueue
import re
from threading import Event
from uuid import uuid4

from PyQt6.QtCore import QSignalBlocker, QThread, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPixmap
from PyQt6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QFileDialog, QFrame,
                             QGridLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QMenu,
                             QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSplitter,
                             QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

from app.exportdialogs import buttons, hint
from app.filesplitui import SPLIT_MODES, output_groups
from app.i18n import tr
from app.icons import toolbar_icon
from app.namedsplitui import (ConfigPicker, add_header, config_error, field_reason, orientation_box,
                              review_detail, split_folder_box)
from app.namingconfig import (create_config, current_config, import_config, remember_config,
                              save_copy, update_config)
from app.namingcomposer import FilenameComposer, append_token, remove_token
from app.namingpreview import BOX_COLORS, NamingPreview, region_rect
from app.naminglibrary import manage_configs
from app.ocr.named_split import preview_reader, recognize_groups
from app.ocr.naming import parse_profiles, read_config, safe_stem
from app.ocr.naming_rules import MODES, ROLES, OPTIONS
from app.output import OperationCancelled, stamp
from app.pagetoolsui import ClearDoubleSpinBox, ClearSpinBox, ElidedComboBox, ElidedLineEdit
from app.pdfio import PdfError
from app.progress import TaskProgressDialog, run_operation
from app.storage import export_path
from app.storageui import settings_form
from app.themes import set_theme_style
from app.ui import ElidedTitleLabel
from app.workflow import preview_stem, valid_field_key
from app.workspace import parse_range_segments


def _list(text):
    return [word.strip() for word in re.split('[,，、\n]', text) if word.strip()]


def _button(text, slot, icon=None):
    b = QPushButton(text if not icon else '')
    b.setAccessibleName(text)
    b.setToolTip(text)
    b.setAutoDefault(False)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    if icon:
        b.setIcon(toolbar_icon(icon))
        b.setFixedWidth(36)
    if slot:
        b.clicked.connect(slot)
    return b


def _combo(name, options=()):
    c = ElidedComboBox()
    c.setAccessibleName(name)
    c.setMinimumWidth(60)
    c.setSizeAdjustPolicy(c.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    c.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    c.addItems(options)
    c.currentTextChanged.connect(c.setToolTip)
    c.setToolTip(c.currentText())
    return c


def _row(*items):
    row = QHBoxLayout()
    row.setSpacing(8)
    for item in items:
        if item is None:
            row.addStretch()
        elif isinstance(item, tuple):
            row.addWidget(*item)
        else:
            row.addWidget(item)
    return row


def _line(text=''):
    edit = ElidedLineEdit(text)
    edit.setToolTip(text)
    edit.textChanged.connect(edit.setToolTip)
    edit.setMinimumWidth(65)
    return edit


class RuleDialog(QDialog):
    """Edit only exposed properties. Preserve unknown fields on round trip."""
    def __init__(self, parent, profile, index=None):
        super().__init__(parent)
        self.base = profile
        self.profile = deepcopy(profile)
        self.index = index
        self.setWindowTitle(tr('方案设置') if index is None else tr('字段规则'))
        self.setMinimumWidth(470)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        self.workflow_rules = getattr(parent, 'workflow_input', None) is not None
        form = settings_form()
        if self.workflow_rules:
            form.setVerticalSpacing(7)
        if index is None:
            if self.workflow_rules:
                body = QWidget()
                body.setLayout(form)
                layout.addWidget(self._scroll_body(body), 1)
            else:
                layout.addLayout(form)
        else:
            self.tabs = QTabWidget()
            layout.addWidget(self.tabs)
            basic = QWidget()
            basic.setLayout(form)
            self.tabs.addTab(self._scroll_body(basic) if self.workflow_rules else basic, tr('基本规则'))
            self.setMinimumWidth(520)
        self.widgets = {}
        if index is None:
            raw = self.profile
            self.name = _line(raw['name'])
            form.addRow(tr('方案名称'), self.name)
            self.pages = _line(raw.get('pages', '1'))
            self.pages.setPlaceholderText('1, 3-5 / all')
            form.addRow(tr('每份识别页码'), self.pages)
            self.dpi = ClearSpinBox()
            self.dpi.setRange(100, 400)
            self.dpi.setValue(raw.get('dpi', 200))
            form.addRow('DPI', self.dpi)
            self.threshold = ClearDoubleSpinBox()
            self.threshold.setRange(0, 1)
            self.threshold.setSingleStep(.05)
            self.threshold.setValue(raw.get('threshold', .75))
            form.addRow(tr('复核阈值'), self.threshold)
            lists = [('extraTitles', tr('附加标题')), ('extraHeaders', tr('附加表头')),
                     ('noiseMarkers', tr('排除词'))]
        else:
            fields = self.profile['fields']
            if index == len(fields):
                fields.append({'key': ''})
            raw = fields[index]
            self.name = _line(raw['key'])
            form.addRow(tr('字段名称'), self.name)
            self.legacy = index < len(self.base['fields']) and not any(k in raw for k in OPTIONS)
            self.mode = _combo(tr('提取模式'), [tr('自动'), tr('行内标签'), tr('表格列'), tr('区域文本'), tr('标签下方')])
            if self.legacy:
                self.mode.addItem(tr('自动（兼容旧配置）'))
            self.mode.setCurrentIndex(len(MODES) if self.legacy else MODES.index(raw.get('extractionMode', 'auto')))
            form.addRow(tr('提取模式'), self.mode)
            self.kind = _combo(tr('类型'), [tr('文本'), tr('日期'), tr('数字')])
            self.kind.setCurrentIndex(['text', 'date', 'number'].index(raw.get('kind', 'text')))
            form.addRow(tr('类型'), self.kind)
            self.required, self.multiple = QCheckBox(tr('必填')), QCheckBox(tr('提取多项'))
            self.required.setChecked(raw.get('required', True))
            self.multiple.setChecked(raw.get('multiple', False))
            form.addRow('', _row(self.required, self.multiple, None))
            self.limit = ClearSpinBox()
            self.limit.setRange(1, 20)
            self.limit.setValue(raw.get('maxItems', 5))
            self.separator = _line(raw.get('separator', '、'))
            for widget in (self.limit, self.separator):
                self.multiple.toggled.connect(widget.setEnabled)
                widget.setEnabled(self.multiple.isChecked())
            self.separator.setAccessibleName(tr('分隔符'))
            form.addRow(tr('最多提取'), _row(self.limit, QLabel(tr('分隔符')), (self.separator, 1)))
            lists = [('anchors', tr('定位标签或表头')), ('stripPrefixes', tr('去掉前缀'))]
        self.raw = raw
        for key, title in lists:
            edit = self.widgets[key] = _line('、'.join(raw.get(key, [])))
            edit.setPlaceholderText(tr('多项用顿号分隔'))
            form.addRow(title, edit)
        if index is not None:
            self.pattern = _line(raw.get('pattern', ''))
            form.addRow(tr('正则表达式'), self.pattern)
            self.fmt = _line(raw.get('format', ''))
            self.fmt.setPlaceholderText(tr('日期用 YYYYMMDD，数字填 0–6 位小数'))
            form.addRow(tr('输出格式'), self.fmt)
            self.fallback = _line(raw.get('fallback', ''))
            form.addRow(tr('缺省值'), self.fallback)
            self.prompt = _line(raw.get('prompt') if isinstance(raw.get('prompt'), str) else '')
            self.prompt.setPlaceholderText(tr('仅随配置保存，不参与识别。'))
            form.addRow(tr('字段备注'), self.prompt)
            self._advanced(raw)
        else:
            hint(layout, tr('附加标题和附加表头按整格匹配。排除词按片段匹配，遇到后停止当前列，直到下一个表头。'))
        self.error = hint(layout, '')
        self.error.hide()
        buttons(self, layout, tr('应用'))
        if self.workflow_rules:
            self.setObjectName('workflowRules')
            set_theme_style(self, '''
                QDialog#workflowRules QScrollArea { background: transparent; border: none; }
                QDialog#workflowRules QDialogButtonBox QPushButton { min-width: 76px; }
                QDialog#workflowRules QTabBar::tab { padding: 8px 15px; }
            ''')
            limit = min(self.screen().availableGeometry().height()-64, parent.height()-20)
            self.resize(566, min(660 if index is not None else 540, max(360, limit)))

    def _scroll_body(self, widget):
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setMinimumHeight(146)
        area.setWidget(widget)
        return area

    def _advanced(self, raw):
        page = QWidget()
        self.tabs.addTab(self._scroll_body(page) if self.workflow_rules else page, tr('高级规则'))
        layout = QVBoxLayout(page)
        form = settings_form()
        layout.addLayout(form)
        self.role = _combo(tr('字段角色'), [tr('通用'), tr('名称（截到下一标签）'), tr('编号（去掉字母数字间的空格）')])
        self.role.setCurrentIndex(ROLES.index(raw.get('fieldRole', 'value')))
        form.addRow(tr('字段角色'), self.role)
        for key, title, tip in (
                ('startMarkers', tr('开始标记'), tr('从匹配行开始查找标签')),
                ('endMarkers', tr('结束标记'), tr('到匹配行前停止')),
                ('excludeMarkers', tr('跳过内容'), tr('仅跳过含这些文字的值')),
                ('columnHeaders', tr('相邻标签或列头'), tr('填写相邻标签或表头原文'))):
            edit = self.widgets[key] = _line('、'.join(raw.get(key, [])))
            edit.setPlaceholderText(tip)
            edit.setAccessibleName(title)
            edit.setAccessibleDescription(tip)
            if not edit.text():
                edit.setToolTip(tip)
            form.addRow(title, edit)
        self.wrapped = QCheckBox(tr('合并同一单元格内的换行'))
        self.wrapped.setChecked(raw.get('joinWrapped', False))
        self.continuation = QCheckBox(tr('续页无表头时沿用上一页的列'))
        self.continuation.setChecked(raw.get('continueTable', False))
        form.addRow('', self.wrapped)
        form.addRow('', self.continuation)
        hint(layout, tr('这些设置只影响当前字段。多项用顿号分隔。跨页时，请在方案设置中包含续页。'))
        self.mode_tip = hint(layout, '')
        layout.addStretch()
        self.mode.currentIndexChanged.connect(self._sync_mode)
        self.kind.currentIndexChanged.connect(self._sync_mode)
        self._sync_mode()

    def _sync_mode(self):
        i = self.mode.currentIndex()
        old = i == len(MODES)
        self.role.setEnabled(not old and self.kind.currentIndex() == 0)
        self.wrapped.setEnabled(not old and MODES[i] in ('auto', 'column', 'region', 'below'))
        self.continuation.setEnabled(not old and MODES[i] in ('auto', 'column'))
        for key in ('startMarkers', 'endMarkers', 'excludeMarkers', 'columnHeaders'):
            self.widgets[key].setEnabled(not old)
        self.mode_tip.setText(tr('旧字段保留原有判断。要使用高级规则，请先在基本规则中切换提取模式。') if old else '')
        self.mode_tip.setVisible(old)

    def accept(self):
        name = self.name.text().strip()
        self.profile = deepcopy(self.base)
        if self.index is not None and self.index == len(self.profile['fields']):
            self.profile['fields'].append({'key': ''})
        self.raw = self.profile if self.index is None else self.profile['fields'][self.index]
        old = self.raw['name' if self.index is None else 'key']
        if self.index is None:
            self.raw.update(name=name, pages=self.pages.text().strip(), dpi=self.dpi.value(),
                            threshold=self.threshold.value())
        else:
            self.raw.update(key=name, kind=('text', 'date', 'number')[self.kind.currentIndex()],
                            required=self.required.isChecked(), multiple=self.multiple.isChecked(),
                            maxItems=self.limit.value(), separator=self.separator.text(),
                            pattern=self.pattern.text(), format=self.fmt.text(), fallback=self.fallback.text())
            if self.prompt.isModified():
                self.raw['prompt'] = self.prompt.text()
            if self.mode.currentIndex() < len(MODES):
                mode = MODES[self.mode.currentIndex()]
                if mode in ('column', 'inline', 'below') and not _list(self.widgets['anchors'].text()):
                    self.tabs.setCurrentIndex(0)
                    self.error.setText(tr('请填写定位标签或表头。'))
                    self.error.show()
                    self.widgets['anchors'].setFocus()
                    return
                self.raw.update(extractionMode=mode,
                                fieldRole=ROLES[self.role.currentIndex()] if self.role.isEnabled() else 'value',
                                joinWrapped=self.wrapped.isEnabled() and self.wrapped.isChecked(),
                                continueTable=self.continuation.isEnabled() and self.continuation.isChecked())
        for key, widget in self.widgets.items():
            if widget.isModified() and widget.isEnabled():
                self.raw[key] = _list(widget.text())
        if self.index is not None and old and name != old:
            for region in self.profile.get('regions', []):
                if region.get('fieldKey') == old:
                    region['fieldKey'] = name
            self.profile['filenamePattern'] = self.profile['filenamePattern'].replace('{'+old+'}', '{'+name+'}')
        try:
            parse_profiles([self.profile])
        except ValueError:
            self.error.setText(tr('请检查名称、页码、字段引用、正则表达式和输出格式。'))
            self.error.show()
            return
        super().accept()


def _new_profile():
    return dict(id=str(uuid4()), name=tr('新方案'), keywords=[], fields=[], regions=[],
                pages='1', dpi=200, filenamePattern='{原文件名}', threshold=.75)


class _AutoMatch(QThread):
    """Serialize preview jobs and release the optional OCR process when idle."""
    ready = pyqtSignal(object, object, object)
    reading = pyqtSignal(object, int)

    def __init__(self, store, pages):
        super().__init__()
        self.store, self.pages = store, pages
        self.requests = SimpleQueue()

    def run(self):
        while not self.isInterruptionRequested():
            request = self.requests.get()
            if request is None:
                return
            # An interrupted pipe can contain a late reply. Dispose of that
            # reader instead of handing the next group the previous page's text.
            def cancelled():
                return self.isInterruptionRequested() or request[0].is_set()

            with preview_reader(self.store, self.pages, cancelled) as read:
                while not cancelled():
                    token, group, profiles, auto_rotate, manual = request
                    try:
                        result = read(group, profiles, auto_rotate, manual,
                                      report=lambda page: self.reading.emit(token, page))
                    except OperationCancelled:
                        break
                    except Exception as exc:
                        self.ready.emit(token, None, exc)
                        break
                    if cancelled():
                        break
                    self.ready.emit(token, result, None)
                    try:
                        request = self.requests.get(timeout=15)
                    except Empty:
                        break
                    if request is None:
                        return

    def shutdown(self):
        if self.isRunning():
            self.requestInterruption()
            self.requests.put(None)
            self.wait()


class NamingStudio(QDialog):
    def __init__(self, host, *, settings=None, workflow_input=None):
        super().__init__(settings or host)
        self.host, self.settings = host, settings
        self.workflow_input = workflow_input
        self._pick_match = workflow_input is not None
        self._refresh_sample = False
        self._live_index = None
        self.pages = tuple(host.ws.pages)
        self.saved_path = ''
        self.path = ''
        self._source_stamp = None
        self.data, self.single = [_new_profile()], False
        self.selected = self.field = 0
        self.region = -1
        self.relative, self.current_group = 1, []
        self.history, self.future = [], []
        self.sample = None
        self.matches = {}
        self._other_matches = {}
        self.manual_turns = {}
        self._turns = {}
        self._scope = None
        self._groups = []
        self._copies = Counter()
        self._pending = OrderedDict()
        self._completed = 0
        self._show_group = self._active = None
        self._batch_profiles = None
        self._finishing = None
        self._request = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._start_match)
        self._deferred = None
        self._resume = QTimer(self, singleShot=True, interval=70)
        self._resume.timeout.connect(self._resume_match)
        self._matcher = _AutoMatch(host.store, self.pages)
        self._matcher.ready.connect(self._matched, Qt.ConnectionType.QueuedConnection)
        self._matcher.reading.connect(self._reading_page, Qt.ConnectionType.QueuedConnection)
        self.destroyed.connect(self._matcher.shutdown)
        self.setWindowTitle(tr('识别命名并拆分'))
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setObjectName('namingStudio')
        screen = host.screen().availableGeometry()
        self.resize(min(1120, max(780, screen.width()-48)), min(780, max(560, screen.height()-60)))
        set_theme_style(self, '''
            QDialog#namingStudio QPushButton, QDialog#namingStudio QLineEdit,
            QDialog#namingStudio QComboBox, QDialog#namingStudio QSpinBox,
            QDialog#namingStudio QDoubleSpinBox {
                min-height: 24px; padding: 4px 8px; border-width: 2px;
            }
            QDialog#namingStudio QComboBox { padding-right: 28px; }
            QDialog#namingStudio QSpinBox, QDialog#namingStudio QDoubleSpinBox { padding-right: 16px; }
            QLabel#namingHeading { color: #134E4A; font-weight: 600; font-size: 14px; }
            QPlainTextEdit#namingResult { color: #134E4A; font-weight: 600; border: none;
                                           background: transparent; padding: 0; }
            QLabel#namingResult { color: #134E4A; font-weight: 600; padding: 6px 0; }
            QScrollArea#namingPanel { background: transparent; border: none; }
        ''')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        self.filename = ConfigPicker()
        self.filename.activated.connect(self.switch_config)
        self.save_status = QLabel()
        self.save_status.setObjectName('hint')
        self.undo = _button(tr('撤销'), lambda: self.restore(self.history, self.future), 'undo')
        self.redo = _button(tr('重做'), lambda: self.restore(self.future, self.history), 'redo')
        self.auto_rotate = orientation_box(host._window_settings)
        if settings is not None:
            self.auto_rotate.setChecked(settings.auto_rotate.isChecked())
        self.save_button = _button(tr('保存修改'), self.save_changes)
        self.library = _button(tr('管理配置'), self.manage_configs)
        if workflow_input is None:
            layout.addLayout(_row(_button(tr('导入配置…'), self.choose), (self.filename, 1), self.library,
                                  self.save_status, self.auto_rotate, self.undo, self.redo, self.save_button,
                                  _button(tr('另存配置…'), self.save)))
        else:
            self.setWindowTitle(tr('预览与调整') if settings.config else tr('新建 OCR 识别配置'))
            self.build_workflow_header(layout)
        split = QSplitter()
        layout.addWidget(split, 1)
        left = QWidget()
        paper = QVBoxLayout(left)
        paper.setContentsMargins(0, 0, 5, 0)
        self.page = ClearSpinBox()
        self.page.setRange(1, len(self.pages))
        self.page.setKeyboardTracking(False)
        self.page.setSuffix(f' / {len(self.pages)}')
        digits = str(len(self.pages))
        self.page.setFixedWidth(max(80, self.page.fontMetrics().horizontalAdvance(f'{digits} / {digits}')+47))
        self.page.setAccessibleName(tr('预览页码'))
        self.prev = _button(tr('上一页'), self.page.stepDown, 'chevron-left')
        self.next = _button(tr('下一页'), self.page.stepUp, 'chevron-right')
        self.zoom = _combo(tr('缩放'), [tr('适合整页'), tr('适合宽度')])
        self.zoom.setFixedWidth(140 if workflow_input is not None else 120)
        self.turn_left = _button(tr('向左旋转 90°'), lambda: self.turn(-90), 'page-rotate-left')
        self.turn_right = _button(tr('向右旋转 90°'), lambda: self.turn(90), 'page-rotate-right')
        navigation = _row(self.prev, self.page, self.next, None, self.turn_left, self.turn_right, self.zoom)
        navigation.setSpacing(6)
        paper.addLayout(navigation)
        self.preview = NamingPreview(host.store, list(self.pages))
        self.preview.page_caption = self._page_caption
        self.zoom.currentIndexChanged.connect(lambda i: self.preview.set_fit_page(i == 0))
        self.zoom.currentIndexChanged.connect(lambda: QTimer.singleShot(0, self.preview.show_selected))
        self.preview.picked.connect(self.pick)
        self.preview.edited.connect(self.box_changed)
        paper.addWidget(self.preview, 1)
        split.addWidget(left)
        scroll = QScrollArea()
        scroll.setObjectName('namingPanel')
        if self.workflow_input is not None:
            self.settings_scroll = scroll
            self._reveal_timer = QTimer(self, singleShot=True)
            self._reveal_timer.timeout.connect(self._reveal_settings)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(375)
        self.panel = QWidget()
        controls = QVBoxLayout(self.panel)
        controls.setContentsMargins(10, 0, 3, 0)
        controls.setSpacing(9)
        if workflow_input is None:
            self.name_preview = ElidedTitleLabel()
            self.name_preview.setTextFormat(Qt.TextFormat.PlainText)
            self.name_preview.setMinimumHeight(34)
        else:
            from app.filenameview import FileNameView
            self.name_preview = FileNameView(limit=4)
        self.name_preview.setObjectName('namingResult')
        self.build_controls(controls)
        scroll.setWidget(self.panel)
        right = QWidget()
        side = QVBoxLayout(right)
        side.setContentsMargins(0, 0, 0, 0)
        side.addWidget(scroll, 1)
        if workflow_input is None:
            side.addWidget(self.name_preview)
        self.feedback = hint(side, '')
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        self.feedback.setVisible(False)
        split.addWidget(right)
        split.setChildrenCollapsible(False)
        split.setSizes([580, 480] if workflow_input is not None else [610, 450])
        self.build_footer(layout)
        self.page.valueChanged.connect(self.change_page)
        self.auto_rotate.toggled.connect(self._toggle_orientation)
        self.original = deepcopy(self.data)
        self.load(selected=max(0, settings.rules.currentRow()) if settings else 0)
        self.change_page()
        # Start a new batch at its first output, independent of the last
        # thumbnail selected in the workspace. Later page changes take priority.
        if self._groups:
            self.page.setValue(self._groups[0][0]+1)

    @property
    def profile(self):
        return self.data[self.selected]

    def build_workflow_header(self, layout):
        title = ElidedTitleLabel()
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setObjectName('namingHeading')
        title.setFullText(Path(self.pages[0].source_path).name)
        layout.addLayout(_row((title, 1), self.save_status, self.auto_rotate, self.undo, self.redo))
        hint(layout, tr('在左侧拖框选中文字，松手选择字段。只框要保留的值，避开左边的标签。'))

    def build_controls(self, layout):
        self.profiles_box = _combo(tr('方案名称'))
        self.profiles_box.activated.connect(self.select_profile)
        self.manage = manage = _button(tr('管理方案'), None)
        menu = QMenu(manage)
        menu.addAction(tr('方案设置…'), lambda: self.rule(None))
        menu.addAction(tr('仅试读当前方案'), lambda: self.try_read(force=True))
        menu.addSeparator()
        menu.addAction(tr('导出当前方案…'), lambda: self.export_profiles(True))
        menu.addAction(tr('导出全部方案…'), lambda: self.export_profiles(False))
        menu.addSeparator()
        menu.addAction(tr('新建方案'), lambda: self.add_profile(False))
        menu.addAction(tr('复制方案'), lambda: self.add_profile(True))
        menu.addAction(tr('删除方案'), self.remove_profile)
        manage.setMenu(menu)
        self.match_label = heading = QLabel(tr('匹配方案'))
        heading.setObjectName('namingHeading')
        profile_controls = [heading, (self.profiles_box, 1)]
        layout.addLayout(_row(*profile_controls, manage))
        self.notice = hint(layout, '')
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.notice.hide()
        self.rule_body = QWidget()
        layout.addWidget(self.rule_body, 1)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout = QVBoxLayout(self.rule_body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)
        if self.workflow_input is not None:
            layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            self.composer = FilenameComposer(self.name_preview)
            self.composer.changed.connect(self._set_pattern)
            self.composer.picked.connect(self._select_key)
            layout.addWidget(self.composer)
            self.first_field = QFrame()
            self.first_field.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            quick = QVBoxLayout(self.first_field)
            quick.setContentsMargins(0, 6, 0, 6)
            quick.setSpacing(10)
            title = QLabel(tr('在左侧直接框选日期、单位或编号'))
            title.setObjectName('namingHeading')
            quick.addWidget(title)
            hint(quick, tr('每画一个框，选择字段或自定义名称，识别结果会自动加入文件名。'))
            self.quick_box = _button(tr('在原页框选取名'), self._begin_box)
            self.quick_box.setProperty('primary', True)
            quick.addWidget(self.quick_box)
            hint(quick, tr('如果位置会变，输入左边的标签。例如输入“发票号码”，提取它右边的值。'))
            self.quick_label = _line()
            self.quick_label.setPlaceholderText(tr('例如：发票号码'))
            self.quick_label.setAccessibleName(tr('定位标签或表头'))
            self.quick_label.returnPressed.connect(self._add_label)
            quick.addLayout(_row((self.quick_label, 1), _button(tr('添加并测试'), self._add_label)))
            layout.addWidget(self.first_field)
        form = settings_form()
        self.keywords, self.pattern = _line(), _line()
        self.keywords.setPlaceholderText(tr('多项用顿号分隔'))
        form.addRow(tr('匹配关键词'), self.keywords)
        form.addRow(tr('命名格式'), self.pattern)
        if self.workflow_input is None:
            layout.addLayout(form)
        else:
            options = QWidget()
            options.setLayout(form)
            options.hide()
            self.composer.manual.toggled.connect(options.setVisible)
            self.composer.manual.toggled.connect(lambda _: self._queue_reveal(self.composer.manual,
                                                                             options))
            layout.addWidget(options)
        for widget in (self.keywords, self.pattern):
            widget.editingFinished.connect(self.flush)
            widget.textEdited.connect(lambda: self._save_state(True))
        if self.workflow_input is not None:
            self.pattern.textEdited.connect(lambda: self.use_format.setChecked(True))
            self.pattern.textEdited.connect(self._update_filename)
        heading = QLabel(tr('识别字段'))
        heading.setObjectName('namingHeading')
        self.change_field = _button(tr('编辑规则'), lambda: self.rule(self.field))
        self.remove_field = _button(tr('删除'), self.delete_field)
        self.inspect_field = _button(tr('提取诊断'), self.diagnose)
        add_field = _button(tr('添加字段'), lambda: self.rule(len(self.profile['fields'])))
        if self.workflow_input is not None:
            self.more_options = _button(tr('更多设置'), None)
            self.more_options.setObjectName('workflowDetails')
            self.more_options.setCheckable(True)
            field_bar = _row(heading, None, self.change_field, self.remove_field, self.more_options)
            field_bar.setSpacing(5)
            layout.addLayout(field_bar)
        else:
            layout.addLayout(_row(heading, None, self.inspect_field, add_field, self.change_field, self.remove_field))
        if self.workflow_input is not None:
            self.field_tools = QWidget()
            layout.addWidget(self.field_tools)
            layout = QVBoxLayout(self.field_tools)
            layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(9)
        self.table = QTableWidget(0, 2)
        self.table.setAccessibleName(tr('识别字段'))
        self.table.setHorizontalHeaderLabels([tr('字段名称'), tr('试读结果')])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.setColumnWidth(0, 128)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.currentCellChanged.connect(self.select_field)
        self.table.cellDoubleClicked.connect(lambda row, _: self.rule(row))
        layout.addWidget(self.table)
        if self.workflow_input is not None:
            extras = QWidget()
            extras.hide()
            self.more_options.toggled.connect(extras.setVisible)
            self.more_options.toggled.connect(lambda _: self._queue_reveal(self.more_options, extras))
            self.more_options.toggled.connect(lambda b: self.field_tools.setVisible(b or bool(self.profile['fields'])))
            layout.addWidget(extras)
            hint(layout, tr('继续在左侧框选可添加字段。拖动已有框移动，拖动边角调整大小。'))
            layout.addStretch()
            layout = QVBoxLayout(extras)
            layout.setContentsMargins(0, 0, 0, 0)
            tools = _row(add_field, self.inspect_field, _button(tr('方案设置…'), lambda: self.rule(None)))
            tools.setSpacing(5)
            layout.addLayout(tools)
        self.insert = _button(tr('插入到文件名'), self.insert_name)
        self.box = _combo(tr('识别区域'))
        self.box.activated.connect(lambda i: self.pick(self.box.itemData(i)))
        self.draw = _button(tr('给当前字段加框') if self.workflow_input is not None else tr('新增框'), self.draw_box)
        self.draw.setCheckable(True)
        self.erase = _button(tr('删除框'), self.delete_box)
        layout.addLayout(_row((self.box, 1), self.draw, self.erase))
        self.coords = []
        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        for i, label in enumerate((tr('左边距'), tr('上边距'), tr('宽度'), tr('高度'))):
            number = ClearDoubleSpinBox()
            number.setAccessibleName(label)
            number.setDecimals(2)
            number.setRange(0 if i < 2 else .5, 100)
            number.setSingleStep(.5)
            number.setKeyboardTracking(False)
            number.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            number.valueChanged.connect(lambda value, idx=i: self.adjust_coord(idx, value))
            grid.setColumnStretch(i, 1)
            caption = ElidedTitleLabel()
            caption.setFullText(label+' %')
            caption.setBuddy(number)
            grid.addWidget(caption, 0, i)
            grid.addWidget(number, 1, i)
            self.coords.append(number)
        self.coord_grid = grid
        layout.addLayout(grid)
        self.all_pages = QCheckBox(tr('每份的所有页'))
        self.all_pages.toggled.connect(self.scope)
        self.bind_button = _button(tr('绑定字段'), self.rebind)
        if self.workflow_input is not None:
            layout.addWidget(self.all_pages)
            layout.addLayout(_row(self.bind_button, self.insert))
        else:
            layout.addLayout(_row(self.all_pages, None, self.bind_button, self.insert))
        self.help = hint(layout, tr('拖动方框移动，拖动边角调整大小。'))
        layout.addStretch()

    def _queue_reveal(self, toggle, options):
        if toggle is self.more_options:
            title = tr('收起设置') if toggle.isChecked() else tr('更多设置')
            toggle.setText(title)
            toggle.setAccessibleName(title)
            toggle.setToolTip(title)
        self._reveal = toggle, options
        self._reveal_timer.start(0)

    def _reveal_settings(self):
        toggle, options = self._reveal
        scroll = self.settings_scroll
        if not toggle.isChecked():
            scroll.ensureWidgetVisible(toggle, 0, 8)
            return
        # Wait for the scroll area's new range. Reveal the first option even
        # when the whole advanced block will not fit on the current screen.
        top = toggle.mapTo(self.panel, toggle.rect().topLeft()).y()
        bottom = options.mapTo(self.panel, options.rect().bottomLeft()).y()
        available = scroll.viewport().height()
        bar = scroll.verticalScrollBar()
        if top < bar.value() or bottom > bar.value()+available-8:
            bar.setValue(max(0, min(top-8, bottom-available+12)))

    def build_footer(self, layout):
        opts = self.host.split_options
        self.mode = _combo(tr('拆分方式'), [opts.mode_group.button(i).text() for i in range(len(SPLIT_MODES))])
        self.mode.setFixedWidth(206)
        self.mode.setCurrentIndex(opts.mode_group.checkedId())
        self.step = ClearSpinBox()
        self.step.setRange(1, 1000000)
        self.step.setValue(opts.count.value())
        self.step.setSuffix(tr(' 页'))
        self.step.setAccessibleName(tr('每个拆分文件的页数'))
        self.ranges = _line(opts.range.text())
        self.ranges.setPlaceholderText(tr('例如 1-3,5'))
        self.ranges.setAccessibleName(tr('拆分页码范围'))
        self.ranges.setMaximumWidth(180)
        self.count = ElidedTitleLabel()
        self.try_button = _button(tr('试识别'), self.try_read)
        self.try_button.setToolTip(tr('按当前页所在文件的首页自动匹配，只预览，不写出 PDF。'))
        self.run_button = _button(tr('开始拆分'), self.run)
        self.run_button.setProperty('primary', True)
        self.run_button.setVisible(self.settings is None)
        if self.workflow_input is not None:
            source = self.workflow_input
            self.mode.setCurrentIndex(SPLIT_MODES.index(source['mode']))
            self.step.setValue(max(1, source['n']))
            self.ranges.setText(source['range'])
            self.try_button.setText(tr('测试识别'))
            self.try_button.setToolTip(tr('先试一份，不写出文件'))
            self.try_button.setAccessibleName(self.try_button.text())
            self.use_format = QCheckBox(tr('将命名格式应用到流程'))
            self.use_format.setChecked(not self.settings.config)
            self.apply_button = apply = _button(tr('保存并使用'), self.apply_workflow)
            apply.setProperty('primary', True)
            layout.addLayout(_row((self.count, 1), self.use_format, _button(tr('取消'), self.reject),
                                  self.try_button, apply))
        else:
            self.new_folder = split_folder_box(self.host._window_settings)
            self.new_folder.setVisible(self.settings is None)
            layout.addLayout(_row(self.mode, self.step, self.ranges, (self.count, 1),
                                  self.new_folder, _button(tr('关闭'), self.reject), self.try_button, self.run_button))
        self.mode.currentIndexChanged.connect(self.change_page)
        self.step.valueChanged.connect(self.change_page)
        self.ranges.textChanged.connect(self.change_page)

    def apply_workflow(self):
        if not self.validate():
            return
        if self.data != self.original or not self.path:
            self.save()
            if self.data != self.original or not self.path:
                return
        self.saved_path = self.path
        self.accept()

    def message(self, text):
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def _page_caption(self, row):
        if len(self.current_group) > 1:
            caption = tr('第 {p0} 页 · 按第 {p1} 页匹配', p0=row+1, p1=self.current_group[0]+1)
        else:
            caption = tr('第 {p0} 页', p0=row+1)
        if row in self.manual_turns:
            return caption+' · '+tr('已手动旋转')
        if self._turns.get(row, 0) is None:
            return caption+' · '+tr('方向待核对')
        if self._turns.get(row):
            return caption+' · '+tr('已自动转正')
        return caption

    def _display_page(self):
        row = self.page.value()-1
        delta = self.manual_turns.get(row, self._turns.get(row)) or 0
        ref = self.pages[row].rotated(delta)
        changed = self.preview.pages[row] != ref
        self.preview.pages[row] = ref
        self.preview.set_rows([row], force=changed)
        self.preview.viewport().update()

    @property
    def output_turns(self):
        # The preview widget renders only visited pages. Keep the same deltas
        # for the whole batch, including explicit manual corrections back to 0.
        return {i: angle for i, angle in self._turns.items() if angle is not None} | self.manual_turns

    def _sync_matches(self):
        self._completed = sum(self._copies[key] for key in self.matches)
        self._turns = {i: angle for item in self.matches.values() for i, angle in item.turns}

    def _toggle_orientation(self):
        self._cancel_match()
        # Each side retains its own rotated pages and review results. Only
        # share a result across modes when the reader verified the orientation.
        self.matches, self._other_matches = self._other_matches, self.matches
        for key, item in self._other_matches.items():
            if item.orientation_independent:
                self.matches.setdefault(key, item)
        self._sync_matches()
        self.sample = None
        self._display_page()
        self.refresh()
        self._match_current()

    def turn(self, delta):
        row = self.page.value()-1
        angle = self.manual_turns.get(row, self._turns.get(row)) or 0
        self.manual_turns[row] = (angle+delta) % 360
        if self._active and row in self._active:
            self._cancel_match()
        for key in self.matches.keys() | self._other_matches.keys():
            if row in key:
                self.matches.pop(key, None)
                self._other_matches.pop(key, None)
                if self._active is not None or self._pending:
                    self._pending[key] = None
        self._sync_matches()
        self.sample = None
        self._display_page()
        self.refresh()
        self._match_current()

    def showEvent(self, event):
        super().showEvent(event)
        self._match_current()

    def _cancel_match(self, *, invalidate=False):
        self._timer.stop()
        if self.workflow_input is not None:
            self.preview.setEnabled(True)
            self.quick_box.setEnabled(bool(self.current_group))
        self._resume.stop()
        self._deferred = None
        if self._request is not None:
            self._request.set()
            self._request = None
        self._active = self._show_group = None
        self._pending.clear()
        if invalidate:
            self.matches.clear()
            self._other_matches.clear()
            self._turns.clear()
            self._completed = 0
            self._batch_profiles = None
        self.try_button.setEnabled(bool(self.current_group))

    def _reading_page(self, token, page):
        if token is not self._request:
            return
        self._active_page = page
        if self.settings is not None:
            self.message(tr('正在处理第 {p0} 页', p0=page+1))
        else:
            self._progress()

    def _progress(self):
        total = len(self._groups)
        if not total or self.settings is not None or not self.path:
            return
        if self._active and len(self._active) > 1:
            status = tr('正在处理第 {p0} 页', p0=self._active_page+1)
            self.count.setFullText(status)
            if self._show_group == self._active:
                self.notice.setText(status)
        elif self._active or self._pending:
            self.count.setFullText(tr('后台识别 {p0} / {p1} 份', p0=self._completed, p1=total))
        else:
            self.count.setFullText(tr('已识别 {p0} / {p1} 份', p0=self._completed, p1=total))
        if self._finishing:
            if self._active is None:
                self._finishing.complete()
            else:
                done, size = (self._active_page, len(self.pages)) if self.whole else (self._completed, total)
                self._finishing.update_progress(done, size, tr('正在处理第 {p0} 页', p0=self._active_page+1))

    def _schedule(self, delay=120):
        if self.settings is not None or not self.isVisible() or not self.path or not self._groups:
            return
        if not self._pending and self._active is None and self._completed < len(self._groups):
            # Start with the visible document, then read ahead to the end and wrap.
            first = self._groups.index(self.current_group) if self.current_group else 0
            self._pending = OrderedDict.fromkeys(tuple(g) for g in self._groups[first:]+self._groups[:first]
                                                 if tuple(g) not in self.matches)
        key = tuple(self.current_group)
        if key in self._pending:
            self._pending.move_to_end(key, last=False)
        if self._pending and self._active is None:
            self._timer.start(delay)
        self._progress()

    def _no_selection(self, status, description=''):
        self.match_label.setText(tr('自动匹配'))
        self.profiles_box.setPlaceholderText(status)
        self.profiles_box.setCurrentIndex(-1)
        self.profiles_box.setToolTip(status)
        self.manage.setEnabled(False)
        self.rule_body.hide()
        self.notice.setText(description)
        self.notice.setVisible(bool(description))
        self.preview.display([], -1)
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
        self.name_preview.setFullText(status)
        self.message('')

    def _match_current(self):
        if not self.isVisible() or (not self.path and self.workflow_input is None):
            return
        key = tuple(self.current_group)
        if self.settings is not None:
            # Read the visible group only. The workflow can pick the initial
            # profile, but must never override a manual selection.
            self._cancel_match()
            if key in self.matches:
                self._display_rule_sample(self.matches[key])
            elif key and (self.auto_rotate.isChecked() or self._pick_match or
                          self.workflow_input is not None and self.profile['fields']):
                self._show_group = key
                self._pending[key] = None
                self.try_button.setEnabled(False)
                self.message(tr('正在识别第 {p0} 页文字', p0=key[0]+1))
                if self.workflow_input is not None and self.auto_rotate.isChecked() and self.page.value()-1 not in self.output_turns:
                    self.preview.setEnabled(False)
                    self.quick_box.setEnabled(False)
                self._timer.start(65 if self.workflow_input is not None else 120)
            return
        self._show_group = key
        self._schedule()
        if not key:
            self._no_selection(tr('当前页不在拆分范围内。'))
            return
        if key in self.matches:
            self._display_match(self.matches[key])
            return
        self.try_button.setEnabled(False)
        self._no_selection(tr('正在匹配…'), tr('正在识别第 {p0} 页文字', p0=key[0]+1))

    def _start_match(self):
        if not self.isVisible() or self._request is not None or not self._pending:
            self._progress()
            return
        # Live edits preview the selected layout. Test and export still match all layouts.
        self._live_index = self.selected if self.workflow_input is not None and not self._pick_match else None
        try:
            if self._live_index is not None:
                profiles = parse_profiles([dict(self.profile, keywords=[], filenamePattern='{原文件名}')])
            else:
                if self._batch_profiles is None:
                    self._batch_profiles = parse_profiles(self.data)
                profiles = self._batch_profiles
        except ValueError:
            self._cancel_match()
            self.refresh()
            self.message(tr('请检查名称、页码、字段引用、正则表达式和输出格式。'))
            return
        self._active, _ = self._pending.popitem(last=False)
        self._active_page = self._active[0]
        self._request = Event()
        if not self._matcher.isRunning():
            self._matcher.start()
        manual = {i: self.manual_turns[i] for i in self._active if i in self.manual_turns}
        group = self._active
        if self.workflow_input is not None:
            # With auto-rotation the preview needs all pages, even for a
            # cover-only naming rule. Empty layouts still preview one sheet.
            if not self.auto_rotate.isChecked() and all(p.pages for p in profiles):
                last = max(end for p in profiles for _, end in p.pages)
                group = group[:max(last, self.relative)]
            if self._live_index is not None and self.auto_rotate.isChecked():
                manual.update({i: self._turns[i] for i in group
                               if i not in manual and self._turns.get(i) is not None})
            if len(profiles) == 1 and not profiles[0].fields and not profiles[0].keywords and not self.path:
                profiles, group = None, (self.page.value()-1,)
        self._matcher.requests.put((self._request, group, profiles, self.auto_rotate.isChecked(), manual))
        self._progress()

    def _resume_match(self):
        pending, self._deferred = self._deferred, None
        if pending:
            self._matched(*pending)

    def _matched(self, token, result, error):
        if token is not self._request:
            return
        if self.workflow_input is not None and (self.preview.drag or self.composer.source is not None
                                                 or self.keywords.isModified() or self.pattern.isModified()):
            self._deferred = token, result, error
            self._resume.start()
            return
        key, self._active = self._active, None
        self._request = None
        if self.settings is not None:
            self.try_button.setEnabled(bool(self.current_group))
            if self.workflow_input is not None:
                self.preview.setEnabled(True)
                self.quick_box.setEnabled(bool(self.current_group))
            if key == self._show_group:
                if result is None:
                    if self.workflow_input is not None:
                        self.name_preview.setFullText(tr('请核对识别结果和命名格式'))
                    self.message(str(error))
                else:
                    if self._live_index is not None:
                        self._turns.update(result.turns)
                        result = replace(result, profile_index=self._live_index)
                    else:
                        self._record(key, result)
                    self._display_rule_sample(result)
            return
        if result is None:
            # Skip a damaged page, but don't keep launching a broken runtime.
            if not isinstance(error, PdfError):
                self._pending.clear()
            if self._show_group == key or (not self._pending and self._show_group
                                           and self._show_group not in self.matches):
                self.try_button.setEnabled(True)
                self._no_selection(tr('自动匹配失败'), str(error))
            elif not self._pending:
                self.message(str(error))
            self._start_match()
            return
        self._record(key, result)
        if key == self._show_group:
            self._display_match(result)
        self._start_match()

    def _record(self, key, result):
        if key not in self.matches:
            self._completed += self._copies[key]
        self.matches[key] = result
        self._turns.update(result.turns)
        if key != self._show_group and self.page.value()-1 in key:
            # Two ranges may share the visible page.
            self._display_page()
        self._pending.pop(key, None)

    def _display_rule_sample(self, result):
        if self._pick_match and result.profile_index is not None and self.data == self.original:
            self.selected = result.profile_index
            self._pick_match = False
        self.sample = result if result.profile_index == self.selected else None
        self._display_page()
        self.refresh()
        if self.workflow_input is not None:
            if not self.profile['fields']:
                self.message('')
            elif not self.sample:
                self.name_preview.setFullText(tr('未匹配到唯一规则'))
                self.message(tr('请选择方案后重新测试。'))

    def _display_match(self, result):
        self._display_page()
        self.try_button.setEnabled(True)
        self.sample = result
        if result.profile_index is None:
            self._no_selection(tr('未匹配到唯一规则'), tr('可选择方案查看规则，拆分时仍按每份首页自动匹配。'))
            self.name_preview.setFullText(result.stem+'.pdf')
            return
        if self.selected != result.profile_index:
            self.selected, self.field, self.region = result.profile_index, 0, -1
        self.refresh()

    def load(self, path=None, selected=0):
        error = ''
        try:
            if path is None:
                saved = self.settings.config if self.settings else current_config(self.host._window_settings)
            else:
                saved = import_config(path)
            if saved:
                expected = stamp(saved)
                data, single, _ = read_config(saved)
                if path is not None:
                    self._activate(saved)
                self.data, self.single, self.path = data, single, saved
                self._source_stamp = expected
        except (ValueError, OSError) as exc:
            error = config_error(exc)
            if path is not None:
                self.filename.setCurrentIndex(self.filename.findData(self.path))
                QMessageBox.warning(self, tr('导入配置…'), error)
                return
        self.filename.reload(self.path, error)
        self._cancel_match(invalidate=True)
        self.original = deepcopy(self.data)
        self.history.clear()
        self.future.clear()
        self.select_profile(min(selected, len(self.data)-1))
        self._match_current()

    def switch_config(self, index):
        path = self.filename.itemData(index)
        if path and path != self.path:
            self.filename.setCurrentIndex(self.filename.findData(self.path))
            if self.discard():
                self.load(path)

    def manage_configs(self):
        if not self.discard():
            return
        path = manage_configs(self, self.host._window_settings, self.path)
        if not path and self.path:
            self.data, self.single = [_new_profile()], False
            self._source_stamp = None
            self.path = self.saved_path = ''
            self.history.clear()
            self.future.clear()
            self.original = deepcopy(self.data)
            self._cancel_match(invalidate=True)
            self.select_profile(0)
        elif path and path != self.path:
            self.load(path)
        self.filename.reload(self.path)

    def choose(self):
        path, _ = QFileDialog.getOpenFileName(self, tr('选择配置…'), '', tr('命名配置') + ' (*.json)')
        if path and self.discard():
            self.load(path)

    def snapshot(self):
        return deepcopy(self.data), self.selected, self.field, self.region

    def _edit_history(self):
        self.history.append(self.snapshot())
        del self.history[:-30]
        self.future.clear()

    def _reset_read(self):
        # Editing a box does not change which way the displayed sheet is facing.
        turns = dict(self._turns) if self.workflow_input is not None else {}
        self._cancel_match(invalidate=True)
        self._turns.update(turns)
        self._refresh_sample = self.workflow_input is not None
        self.sample = None

    def remember(self):
        self._edit_history()
        self._reset_read()
        self._schedule(500)

    def restore(self, source, destination):
        self.flush()
        if source:
            destination.append(self.snapshot())
            data, selected, field, region = source.pop()
            only_format = (self.workflow_input is not None and selected == self.selected
                           and data == [dict(p, filenamePattern=data[selected]['filenamePattern'])
                                        if i == selected else p for i, p in enumerate(self.data)])
            if not only_format:
                self._reset_read()
            self.data, self.selected, self.field, self.region = data, selected, field, region
            self.refresh()
            self._schedule(500)

    def _select_key(self, key):
        for row, field in enumerate(self.profile['fields']):
            if field['key'] == key:
                self.table.setCurrentCell(row, 0)
                self.preview.show_selected()
                break

    def _update_filename(self, pattern):
        if not self.profile['fields']:
            name = tr('框选文字后，文件名会显示在这里')
        elif not self.sample:
            name = tr('正在识别…') if self.current_group else tr('当前页不在拆分范围内。')
        else:
            values = dict(self.sample.values)
            values['原文件名'] = Path(self.pages[self.current_group[0]].source_path).stem
            stem = preview_stem(pattern.strip(), values)
            name = stem+'.pdf' if stem else tr('请核对识别结果和命名格式')
        self.name_preview.setFullText(name)

    def _set_pattern(self, pattern):
        # A filename-only edit must neither restart recognition nor lose a pending result.
        if self.profile['filenamePattern'] != pattern:
            self._edit_history()
            self.profile['filenamePattern'] = pattern
        if self.pattern.text() != pattern:
            self.pattern.setText(pattern)
        self.pattern.setModified(False)
        self.composer.display(pattern, not self.profile['fields'])
        self.use_format.setChecked(True)
        self.undo.setEnabled(bool(self.history))
        self.redo.setEnabled(bool(self.future))
        self._save_state(self.data != self.original)
        self._update_filename(pattern)

    def flush(self):
        changed = {}
        if self.pattern.isModified():
            changed['filenamePattern'] = self.pattern.text()
        if self.keywords.isModified():
            changed['keywords'] = _list(self.keywords.text())
        if changed:
            if self.workflow_input is not None and 'keywords' not in changed:
                self._set_pattern(changed['filenamePattern'])
                return
            self.remember()
            self.profile.update(changed)
            self.pattern.setModified(False)
            self.keywords.setModified(False)
            self.refresh()

    def select_profile(self, index):
        if self.isVisible():
            self._pick_match = False
        self._show_group = None
        self.try_button.setEnabled(bool(self.current_group))
        self.selected, self.field, self.region = index, 0, -1
        if self.workflow_input is not None:
            self.composer.display(self.profile['filenamePattern'], not self.profile['fields'], reset=True)
            if self.isVisible():
                self._reset_read()
        self.sample = None
        self.refresh()

    def _save_state(self, dirty):
        self.save_button.setEnabled(dirty)
        self.save_status.setText(tr('未保存') if dirty else tr('已存入纸序 PDF') if self.path else '')

    def refresh(self):
        self.notice.hide()
        self.rule_body.show()
        self.manage.setEnabled(True)
        matched = (self.settings is None and self.sample is not None
                   and self.sample is self.matches.get(tuple(self.current_group)))
        self.match_label.setText(tr('自动匹配') if matched else tr('编辑方案'))
        self.undo.setEnabled(bool(self.history))
        self.redo.setEnabled(bool(self.future))
        self._save_state(self.data != self.original)
        self.profiles_box.clear()
        self.profiles_box.addItems([p['name'] for p in self.data])
        self.profiles_box.setCurrentIndex(self.selected)
        self.keywords.setText('、'.join(self.profile.get('keywords', [])))
        self.pattern.setText(self.profile['filenamePattern'])
        fields = self.profile['fields']
        if self.workflow_input is not None:
            self.first_field.setVisible(not fields)
            self.field_tools.setVisible(bool(fields) or self.more_options.isChecked())
            self.composer.display(self.pattern.text(), not fields)
            self.quick_box.setEnabled(bool(self.current_group))
            self.table.setVisible(bool(fields))
            for control in (self.change_field, self.remove_field, self.inspect_field):
                control.setVisible(bool(fields))
        self.field = max(0, min(len(fields)-1, self.field))
        values = dict(self.sample.values) if self.sample else {}
        issues = dict(self.sample.issues) if self.sample else {}
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(fields))
            for i, field in enumerate(fields):
                key = field['key']
                dot = QPixmap(10, 10)
                dot.fill(QColor(BOX_COLORS[i % len(BOX_COLORS)]))
                title = QTableWidgetItem(QIcon(dot), key)
                title.setToolTip(key)
                self.table.setItem(i, 0, title)
                text = values.get(key) or '—'
                if key in issues:
                    text += ' · '+field_reason(self.sample, key, issues[key])
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(i, 1, item)
            self.table.setFixedHeight(36*min(5, max(2, len(fields)))+self.table.horizontalHeader().sizeHint().height()+4)
            if fields:
                self.table.setCurrentCell(self.field, 0)
        for btn in (self.change_field, self.remove_field, self.insert):
            btn.setEnabled(bool(fields))
        self.inspect_field.setEnabled(bool(fields and self.current_group))
        if self.workflow_input is not None:
            self._update_filename(self.pattern.text())
        else:
            self.name_preview.setFullText(self.sample.stem+'.pdf' if self.sample else tr('试识别后在这里预览文件名'))
        self.message(review_detail(self.sample) if self.sample else '')
        if self.settings is None and self.path and not matched and not self.feedback.text():
            self.message(tr('手动选择只影响预览，拆分时仍按每份首页自动匹配。'))
        self.sync_boxes()
        if self._refresh_sample:
            self._refresh_sample = False
            self._pick_match = False
            self._match_current()

    def change_page(self, *_):
        self.flush()
        previous = self.current_group
        mode = SPLIT_MODES[self.mode.currentIndex()]
        self.step.setVisible(self.workflow_input is None and mode == 'count')
        self.ranges.setVisible(self.workflow_input is None and mode == 'range')
        label = tr('识别并重命名') if mode == 'file' else tr('开始拆分')
        self.run_button.setText(label)
        self.run_button.setAccessibleName(label)
        self.run_button.setToolTip(label)
        index = self.page.value()-1
        self.prev.setEnabled(index > 0)
        self.next.setEnabled(index+1 < len(self.pages))
        self.relative = 1
        self.current_group = []
        n = len(self.pages)
        step = self.step.value() if mode == 'count' else 1
        scope = (mode, self.ranges.text() if mode == 'range' else step)
        changed = scope != self._scope
        try:
            if changed:
                groups = output_groups(mode, n, step, self.ranges.text())
                self._scope, self._groups = scope, groups
                self._copies = Counter(map(tuple, groups))
                self.matches = {k: v for k, v in self.matches.items() if k in self._copies}
                self._other_matches = {k: v for k, v in self._other_matches.items() if k in self._copies}
                self._sync_matches()
                if self._active not in self._copies:
                    self._cancel_match()
                self._pending.clear()
                if self._active is not None:
                    self._pending = OrderedDict.fromkeys(k for k in self._copies
                                                        if k not in self.matches and k != self._active)
            if mode == 'range':
                self.current_group = next((g for g in self._groups if index in g), [])
                if self.current_group:
                    self.relative = self.current_group.index(index)+1
            else:
                self.current_group = self._groups[0 if mode == 'file' else index//step]
                self.relative = index - self.current_group[0] + 1
            self.count.setFullText(tr('预计输出 {p0} 个文件', p0=len(self._groups)))
            self.run_button.setEnabled(True)
        except ValueError as exc:
            self._scope, self._groups = None, []
            self._cancel_match()
            self.count.setFullText(str(exc))
            self.run_button.setEnabled(False)
        self._display_page()
        if self.current_group == previous and self.current_group and not changed:
            self.try_button.setEnabled(self._show_group is None or tuple(previous) in self.matches
                                       or (self.workflow_input is not None and not self._pending and not self._active))
            if (self.workflow_input is not None and self.auto_rotate.isChecked()
                    and index not in self.output_turns and self.relative > 1):
                self._reset_read()
                self.refresh()
                return
            self._progress()
            if self.profiles_box.currentIndex() >= 0:
                self.region = -1
                self.sync_boxes()
            return
        self._show_group = None
        self.try_button.setEnabled(bool(self.current_group))
        self.sample = None
        self.region = -1
        self.refresh()
        self._match_current()
        if not self.current_group and self.profiles_box.currentIndex() >= 0:
            self.message(tr('当前页不在拆分范围内。'))

    def select_field(self, row, *_):
        if row >= 0:
            self.field, self.region = row, -1
            self.sync_boxes()
            self.preview.show_selected()

    def pick(self, index):
        self.region = index
        if index >= 0:
            key = self.profile['regions'][index].get('fieldKey')
            self.field = next((i for i, f in enumerate(self.profile['fields']) if f['key'] == key), self.field)
            with QSignalBlocker(self.table):
                self.table.setCurrentCell(self.field, 0)
        self.sync_boxes()

    def sync_boxes(self):
        fields = self.profile['fields']
        key = fields[self.field]['key'] if fields else None
        boxes, matching = [], []
        self.box.clear()
        regions = self.profile.get('regions', [])
        for i, area in enumerate(regions):
            if area.get('page', 1) not in (0, self.relative):
                continue
            label = area.get('fieldKey')
            color = next((BOX_COLORS[j % len(BOX_COLORS)] for j, f in enumerate(fields)
                          if f['key'] == label), '#555555')
            boxes.append((i, region_rect(area), label or tr('未绑定'), color))
            self.box.addItem(f"{i+1} · {label or tr('未绑定')}", i)
            if label == key:
                matching.append(i)
        if self.region < 0 or self.box.findData(self.region) < 0:
            self.region = matching[0] if matching else -1
        self.box.setCurrentIndex(self.box.findData(self.region))
        self.box.setPlaceholderText(tr('未框选'))
        self.draw.setChecked(False)
        self.draw.setEnabled(bool(fields and self.current_group) and len(regions) < 20)
        self.preview.direct = self.workflow_input is not None and bool(self.current_group)
        self.preview.display(boxes, self.region)
        area = regions[self.region] if self.region >= 0 else None
        self.erase.setEnabled(area is not None)
        if self.workflow_input is not None:
            for i in range(self.coord_grid.count()):
                self.coord_grid.itemAt(i).widget().setVisible(area is not None)
            for control in (self.all_pages, self.bind_button, self.erase):
                control.setVisible(area is not None)
        self.bind_button.setEnabled(area is not None and bool(fields))
        self.all_pages.setEnabled(area is not None)
        with QSignalBlocker(self.all_pages):
            self.all_pages.setChecked(bool(area and area.get('page') == 0))
        for edit, part in zip(self.coords, ('x', 'y', 'width', 'height')):
            with QSignalBlocker(edit):
                edit.setEnabled(area is not None)
                edit.setValue(100*area[part] if area else 0)
        if self.workflow_input is not None:
            self.help.setVisible(self.preview.drawing or area is None and bool(fields))
        if self.workflow_input is not None and area is None and fields:
            self.help.setText(tr('直接框选会新建字段。要为现有字段指定区域，请点「给当前字段加框」。'))
        else:
            self.help.setText(tr('拖动方框移动，拖动边角调整大小。') if fields else tr('请先添加字段，再框选识别区域。'))

    def _begin_box(self):
        self.flush()
        if self.current_group:
            self._cancel_match()
            self.draw_box(True)
            self.message(tr('在预览上单击或拖动添加方框，按 Esc 取消。'))

    def _add_label(self):
        self.flush()
        key = self.quick_label.text().strip().rstrip('：:').strip()
        if not valid_field_key(key):
            self.message(tr('请填写定位标签或表头。'))
            self.quick_label.setFocus()
            return
        if not self.profile['fields']:
            self.remember()
            self.profile['fields'].append(dict(key=key, extractionMode='inline', required=True,
                                               anchors=[key], stripPrefixes=[':']))
            self.field = 0
            self.profile['filenamePattern'] = '{' + key + '}'
            self.use_format.setChecked(True)
            self._refresh_sample = False
            self.refresh()
            self.try_read(force=True)

    def draw_box(self, checked):
        if not checked:
            self.sync_boxes()
            return
        self.preview.display(self.preview.boxes, -1, True)
        self.preview.setFocus()
        self.help.show()
        self.help.setText(tr('在预览上单击或拖动添加方框，按 Esc 取消。'))

    def rebind(self):
        menu = QMenu(self)
        unbound = menu.addAction(tr('未绑定'))
        for f in self.profile['fields']:
            action = menu.addAction(f['key'])
            action.setCheckable(True)
            action.setChecked(self.profile['regions'][self.region].get('fieldKey') == f['key'])
            action.setData(f['key'])
        selected = menu.exec(self.bind_button.mapToGlobal(self.bind_button.rect().bottomLeft()))
        if selected:
            self.remember()
            self.profile['regions'][self.region]['fieldKey'] = selected.data()
            if selected != unbound:
                self.field = next(i for i, f in enumerate(self.profile['fields']) if f['key'] == selected.data())
            self.refresh()
        menu.deleteLater()

    def _choose_field(self, rect):
        from app.workflowfields import FieldPicker
        area = self.preview.scaled(region_rect(rect), self.preview.paper()).toAlignedRect()
        area.moveTopLeft(self.preview.viewport().mapToGlobal(area.topLeft()))
        picker = FieldPicker(self, area, {f['key'] for f in self.profile['fields']},
                             dict(self.sample.values) if self.sample else {})
        try:
            return picker.choice if picker.exec() else None
        finally:
            picker.deleteLater()

    def box_changed(self, index, rect):
        field = None
        replace_key = None
        if self.workflow_input is not None and index < 0:
            if not self.draw.isChecked() or not self.profile['fields']:
                field = self._choose_field(rect)
                if not field:
                    self.sync_boxes()
                    return
                if field[1] == 'replace':
                    replace_key = field[0]
                elif len(self.profile['fields']) >= 40:
                    self.message(tr('每套方案最多可添加 40 个字段。'))
                    self.sync_boxes()
                    return
            count = sum(1 for r in self.profile.get('regions', [])
                        if not replace_key or r.get('fieldKey') != replace_key)
            if count >= 20:
                self.message(tr('每套方案最多可添加 20 个识别框。'))
                self.sync_boxes()
                return
        self.remember()
        if replace_key is not None:
            # Only the confirmed field changes. Its filename tokens, formatting,
            # type and validation stay in place. The history contains the old rule.
            fields = self.profile['fields']
            self.field = next(i for i, f in enumerate(fields) if f['key'] == replace_key)
            fields[self.field].update(extractionMode='region', isolateRegion=True,
                                      startMarkers=[], endMarkers=[], continueTable=False)
            self.profile['regions'] = [r for r in self.profile.get('regions', [])
                                       if r.get('fieldKey') != replace_key]
        elif field:
            key, kind = field
            data = dict(key=key, extractionMode='region', isolateRegion=True, required=True, stripPrefixes=[':'])
            if kind == 'date':
                data.update(kind='date', format='YYYY-MM-DD')
            else:
                data.update(kind='text', fieldRole=kind)
            self.field = len(self.profile['fields'])
            self.profile['fields'].append(data)
            self.profile['filenamePattern'] = append_token(self.profile['filenamePattern'], key,
                                                           self.composer.delimiter)
            self.use_format.setChecked(True)
        regions = self.profile.setdefault('regions', [])
        if index < 0:
            self.region = len(regions)
            regions.append(dict(rect, page=self.relative, fieldKey=self.profile['fields'][self.field]['key']))
            pages = self.profile.get('pages', '1')
            if pages != 'all' and not any(self.relative-1 in g for g in parse_range_segments(pages, 10000)):
                self.profile['pages'] = f'{pages},{self.relative}'
        else:
            regions[index].update(rect)
        self.refresh()

    def adjust_coord(self, index, value):
        if self.region < 0:
            return
        coords = self.profile['regions'][self.region]
        keys = ('x', 'y', 'width', 'height')
        name = keys[index]
        amount = min(value/100, 1-coords[keys[(index+2)%4]])
        if abs(amount-coords[name]) > .000001:
            self.box_changed(self.region, {name: amount})
        else:
            self.sync_boxes()

    def scope(self, all_pages):
        if self.region >= 0:
            self.remember()
            if all_pages:
                self.profile['pages'] = 'all'
            self.profile['regions'][self.region]['page'] = 0 if all_pages else self.relative
            self.refresh()

    def delete_box(self):
        if self.region >= 0:
            self.remember()
            self.profile['regions'].pop(self.region)
            self.region = -1
            self.refresh()

    def insert_name(self):
        if self.workflow_input is not None:
            self.use_format.setChecked(True)
        key = self.profile['fields'][self.field]['key']
        if self.workflow_input is not None and not self.composer.manual.isChecked():
            self._set_pattern(append_token(self.profile['filenamePattern'], key, self.composer.delimiter))
            return
        self.pattern.insert('{'+key+'}')
        self.pattern.setModified(True)
        self.flush()

    def rule(self, index):
        self.flush()
        dlg = RuleDialog(self, self.profile, index)
        if dlg.exec():
            self.remember()
            self.data[self.selected] = dlg.profile
            if index is not None:
                self.field, self.region = index, -1
            self.refresh()
        dlg.deleteLater()

    def delete_field(self):
        field = self.profile['fields'][self.field]
        if not self.confirm(tr('删除字段及其识别框和命名占位符？')):
            return
        self.remember()
        self.profile['fields'].pop(self.field)
        self.profile['regions'] = [v for v in self.profile.get('regions', []) if v.get('fieldKey') != field['key']]
        token = '{'+field['key']+'}'
        if self.workflow_input is not None:
            self.profile['filenamePattern'] = remove_token(self.profile['filenamePattern'], field['key'])
            self.use_format.setChecked(True)
        else:
            self.profile['filenamePattern'] = self.profile['filenamePattern'].replace(token, '') or '{原文件名}'
        self.region = -1
        self.refresh()

    def add_profile(self, duplicate):
        if len(self.data) >= 64:
            self.message(tr('最多 64 套方案。'))
            return
        self.remember()
        p = deepcopy(self.profile) if duplicate else _new_profile()
        p.update(id=str(uuid4()), keywords=[])
        if duplicate:
            number = 2
            while any(item['name'] == f"{p['name']} ({number})" for item in self.data):
                number += 1
            p['name'] += f' ({number})'
        self.data.append(p)
        self.select_profile(len(self.data)-1)

    def remove_profile(self):
        if self.confirm(tr('从当前配置中移除这套方案？')):
            self.remember()
            self.data.pop(self.selected)
            if not self.data:
                self.data.append(_new_profile())
            self.select_profile(min(self.selected, len(self.data)-1))

    def validate(self):
        self.flush()
        if not self.path and not any(p['fields'] for p in self.data):
            self.message(tr('请导入配置或添加识别字段。'))
            return False
        try:
            self.profiles = parse_profiles(self.data)
        except ValueError:
            self.message(tr('请检查名称、页码、字段引用、正则表达式和输出格式。'))
            return False
        return True

    def diagnose(self):
        from app.namingdiagnostics import FieldDiagnostics
        if not self.current_group or not self.validate():
            return
        group = tuple(self.current_group)
        chosen_index = self.selected
        chosen = self.profiles[chosen_index]
        automatic = self.sample is not None and self.matches.get(group) is self.sample
        profiles = self.profiles if automatic else (replace(chosen, keywords=()),)
        selected = self.field
        try:
            result, = run_operation(self, tr('提取诊断'), lambda progress, cancel:
                recognize_groups(self.host.store, self.pages, [group], profiles,
                                 progress, cancel, auto_rotate=self.auto_rotate.isChecked(),
                                 manual_turns=self.manual_turns, diagnose=True),
                cancellable=True, show_delay_ms=0)
        except (OSError, ValueError, PdfError, OperationCancelled, RuntimeError) as exc:
            self.message(str(exc))
            return
        if not result.diagnostics:
            self.message(review_detail(result))
            return
        dialog = FieldDiagnostics(self, group, result, min(selected, len(result.diagnostics)-1))
        try:
            if dialog.exec() and dialog.requested_header:
                key, header = dialog.requested_header
                index = result.profile_index if automatic else chosen_index
                self.remember()
                add_header(self.data, index, key, header)
                self.selected, self.region = index, -1
                self.field = next(i for i, f in enumerate(self.profile['fields']) if f['key'].strip() == key)
                self.refresh()
                if automatic:
                    self._match_current()
                else:
                    self.try_read(force=True)
        finally:
            dialog.deleteLater()

    def try_read(self, _checked=False, *, force=False):
        if not self.current_group or not self.validate():
            return
        key = tuple(self.current_group)
        if self.workflow_input is not None:
            self._cancel_match()
        self._show_group = None
        profiles = self.profiles
        if force:
            profiles = (replace(profiles[self.selected], keywords=()),)
        elif key == self._active:
            self._match_current()
            return
        else:
            self._pending.pop(key, None)
            self._other_matches.pop(key, None)
            if self.matches.pop(key, None) is not None:
                self._sync_matches()
        try:
            result = run_operation(self, tr('试识别'), lambda progress, cancel:
                recognize_groups(self.host.store, self.pages, [self.current_group], profiles, progress, cancel,
                                 auto_rotate=self.auto_rotate.isChecked(), manual_turns=self.manual_turns),
                cancellable=True, show_delay_ms=0)[0]
        except (OSError, ValueError, PdfError, OperationCancelled, RuntimeError) as exc:
            if self.profiles_box.currentIndex() < 0:
                self._no_selection(tr('自动匹配失败'), str(exc))
            else:
                self.message(str(exc))
            return
        if force:
            self.sample = result
            self._turns.update(result.turns)
            self._display_page()
            self.refresh()
        else:
            self._show_group = key
            self._record(key, result)
            self._display_match(result)
            self._schedule()

    def _save_new(self, title, current=False):
        source = Path(self.path).name if self.path else tr('命名配置') + '.json'
        if current:
            source = (safe_stem(self.profile['name']) or tr('命名配置')) + '.json'
        try:
            path, _ = QFileDialog.getSaveFileName(self, title, export_path(source), tr('命名配置') + ' (*.json)',
                                                   options=QFileDialog.Option.DontConfirmOverwrite)
            if not path:
                return
            if not path.lower().endswith('.json'):
                path += '.json'
            save_copy(path, [self.profile] if current else self.data, current or self.single)
        except (OSError, ValueError) as exc:
            self.message(str(exc))
            return
        return path

    def export_profiles(self, current):
        self.flush()
        title = tr('导出当前方案…') if current else tr('导出全部方案…')
        if self._save_new(title, current):
            self.message(tr('已导出'))

    def save(self):
        if not self.validate():
            return
        default = Path(self.path).stem + tr('_副本') if self.path else self.profile['name']
        name, ok = QInputDialog.getText(self, tr('另存配置…'), tr('配置名称'), text=default)
        if ok and name.strip():
            self._save_local(name.strip())

    def save_changes(self):
        if self.validate() and self.data != self.original:
            self._save_local(None if self.path else self.profile['name'])

    def _activate(self, path):
        if self.settings is None:
            remember_config(self.host._window_settings, path)
        self.saved_path = path

    def _save_local(self, name):
        path, expected = self.path, self._source_stamp
        try:
            if name is not None:
                path = create_config(name, self.data, self.single)
            elif not expected or stamp(path) != expected:
                self.message(tr('配置文件已变化，请另存配置。'))
                return
            else:
                update_config(path, self.data, self.single, expected)
            self._activate(path)
            self._source_stamp = stamp(path)
        except (OSError, ValueError) as exc:
            self.message(str(exc))
            return
        self.path = path
        self.filename.reload(path)
        self.original = deepcopy(self.data)
        self.refresh()
        self.message(tr('已保存'))
        self._schedule()

    def confirm(self, text):
        return QMessageBox.question(self, self.windowTitle(), text, defaultButton=QMessageBox.StandardButton.No
                                    ) == QMessageBox.StandardButton.Yes

    def discard(self):
        self.flush()
        return self.original == self.data or self.confirm(tr('放弃未保存的配置修改？'))

    def run(self):
        if not self.validate():
            return
        if self.data != self.original and not self.confirm(tr('仅本次输出使用这些修改？如需保留，请先保存修改。')):
            return
        if not self._groups:
            return
        self.output_groups = self._groups
        self.whole = SPLIT_MODES[self.mode.currentIndex()] == 'file'
        if self._timer.isActive() and self._pending:
            self._timer.stop()
            self._start_match()
        if self._active is not None and not self._finish_recognition():
            return
        if self.settings is None:
            self.host._window_settings.setValue('split/autoRotate', self.auto_rotate.isChecked())
            self.host._window_settings.setValue('split/newFolder', self.new_folder.isChecked())
        self.accept()

    def _finish_recognition(self):
        # Keep the current process and in-flight document; the modal loop
        # continues to receive queued results without starting a second job.
        title = tr('识别并重命名') if self.whole else tr('识别命名并拆分')
        dialog = self._finishing = TaskProgressDialog(title, self, cancellable=True)
        cancelled = False

        def stop():
            nonlocal cancelled
            cancelled = True
            self._cancel_match()
            self._progress()
            self.refresh()
            self.message(tr('已取消'))
        dialog.canceled.connect(stop)
        try:
            self._progress()
            dialog.exec()
        finally:
            self._finishing = None
            dialog.deleteLater()
        return not cancelled

    def reject(self):
        if self.discard():
            super().reject()

    def done(self, result):
        self._cancel_match()
        self._matcher.shutdown()
        self.preview.shutdown()
        super().done(result)
