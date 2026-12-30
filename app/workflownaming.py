"""Workflow-only PDF samples. The split tool's configuration and open tabs stay untouched."""
from pathlib import Path
import os
from threading import Event
from types import SimpleNamespace

from PyQt6.QtCore import QEvent, QObject, QRunnable, QSignalBlocker, QThreadPool, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import QFileDialog, QLabel, QLineEdit, QMessageBox, QSizePolicy, QStyle, QWidget

from app import workflow
from app.exportdialogs import hint
from app.filesplitui import SPLIT_MODES
from app.i18n import tr
from app.namingstudio import NamingStudio, _AutoMatch, _button, _combo, _line, _row
from app.output import OperationCancelled
from app.pagetoolsui import ClearSpinBox, ElidedComboBox
from app.pdfio import NeedPassword, PdfError, PdfStore
from app.progress import FileProgress, file_report, run_operation
from app.themes import set_theme_style
from app.workflowjobs import source_message


class _SamplePicker(ElidedComboBox):
    def _elided(self, option, text):
        # Keep both the position in the list and the identifying file suffix.
        available = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox, option,
            QStyle.SubControl.SC_ComboBoxEditField, self)
        return option.fontMetrics.elidedText(text, Qt.TextElideMode.ElideMiddle, max(0, available.width()-6))


def _key(path):
    return os.path.normcase(os.path.realpath(path))


def sample_files(parent):
    return QFileDialog.getOpenFileNames(parent, tr('选择样本 PDF'), '', 'PDF (*.pdf)')[0]


class PdfDrop(QObject):
    """File drops are always copies. Never pass a path to the HTML renderer."""
    def __init__(self, dialog, receive):
        super().__init__(dialog)
        self.dialog, self.receive = dialog, receive
        dialog.setAcceptDrops(True)
        # Inputs and item views can eat Explorer drops before the window sees them.
        for widget in [dialog, *dialog.findChildren(QWidget)]:
            if widget.acceptDrops():
                widget.installEventFilter(self)
        self.overlay = QLabel(tr('松开鼠标，用这些 PDF 试读当前配置'), dialog)
        self.overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.overlay.setWordWrap(True)
        set_theme_style(self.overlay, '''
            QLabel { background: #F0FDFA; color: #134E4A; border: 2px dashed #0F766E;
                     border-radius: 12px; font-weight: 600; padding: 12px; }
        ''')
        self.overlay.hide()
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self._open)
        self.pending = []

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QEvent.Type.DragLeave:
            self.overlay.hide()
        if kind not in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            return False
        mime = event.mimeData()
        if not mime.hasUrls():
            return False
        urls = mime.urls()
        if (not urls or self.timer.isActive() or not (event.possibleActions() & Qt.DropAction.CopyAction)
                or any(not url.isLocalFile() or Path(url.toLocalFile()).suffix.lower() != '.pdf' for url in urls)):
            self.overlay.hide()
            event.ignore()
            return True
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        if kind == QEvent.Type.DragEnter:
            self.overlay.setGeometry(self.dialog.rect().adjusted(18, 18, -18, -18))
            self.overlay.raise_()
            self.overlay.show()
        elif kind == QEvent.Type.Drop:
            self.overlay.hide()
            self.pending = [url.toLocalFile() for url in urls]
            self.timer.start(0)
        return True

    def _open(self):
        if self.dialog.isVisible():
            self.receive(self.pending)


def _open_sample(parent, owner, path):
    """Load and check the candidate before retiring the working sample."""
    if not owner.sources_saved([path]):
        return None
    store = PdfStore()
    password = None
    try:
        while True:
            try:
                name = Path(path).name
                pages = run_operation(parent, FileProgress(tr('正在打开 PDF'), name),
                                      lambda cb, stop: store.load(path, password, progress_callback=file_report(cb, name),
                                                                  cancel=stop), cancellable=True)
                break
            except NeedPassword:
                from PyQt6.QtWidgets import QInputDialog
                password, ok = QInputDialog.getText(parent, tr('加密 PDF'),
                                                    tr('{p0} 需要密码', p0=Path(path).name),
                                                    QLineEdit.EchoMode.Password)
                if not ok:
                    raise OperationCancelled()
        if not pages:
            raise PdfError(tr('工作区没有页面'))
        store.require_operation(pages, 'copy')
        store.require_operation(pages, 'modify')
    except OperationCancelled:
        store.close_all()
        return None
    except (PdfError, ValueError, OSError, RuntimeError) as exc:
        store.close_all()
        message = source_message(path, exc)
        if isinstance(parent, NamingStudio):
            message += '\n' + tr('当前样本和框选已保留。')
        QMessageBox.warning(parent, tr('选择样本 PDF'), message)
        return None
    return store, pages


def edit_sample(picker, paths, initial):
    owner = picker.parent()
    visible_parent = picker if picker.isVisible() else owner
    opened = _open_sample(visible_parent, owner, paths[initial])
    if not opened:
        return False
    store, pages = opened
    host = SimpleNamespace(store=store, ws=SimpleNamespace(pages=pages),
                           _window_settings=owner._window_settings, screen=visible_parent.screen)
    try:
        if not hasattr(owner.host, 'split_options'):
            owner.host._ensure_tools()
        host.split_options = owner.host.split_options
        studio = WorkflowStudio(host, picker, paths, initial)
        try:
            if not studio.exec() or not studio.saved_path:
                return False
            picker.set_path(studio.saved_path)
            if picker.config != studio.saved_path:
                return False
            picker.auto_rotate.setChecked(studio.auto_rotate.isChecked())
            picker.source = dict(studio.workflow_input)
            picker.paths, picker.sample = studio.output_selection()
            return True
        finally:
            studio.deleteLater()
    finally:
        host.store.close_all()


def _estimate(paths, source, known, cancel):
    """Read page counts only, without OCR, rendering, or password prompts."""
    from app.pdfio import prepare_pdf_engine
    total = pending = 0
    for path in paths:
        if cancel.is_set():
            return
        try:
            count = known.get(path)
            if count is None:
                prepare_pdf_engine()
                import pymupdf
                with pymupdf.open(path) as document:
                    if document.needs_pass or not document.is_pdf:
                        pending += 1
                        continue
                    count = document.page_count
            total += len(workflow.groups(source, count)[0])
        except (OSError, ValueError, RuntimeError, PdfError):
            pending += 1
    return total, pending


class _EstimateSignal(QObject):
    finished = pyqtSignal(object, object)


class _EstimateJob(QRunnable):
    def __init__(self, paths, source, known):
        super().__init__()
        self.paths, self.source, self.known = paths, source, known
        self.cancel = Event()
        self.signal = _EstimateSignal()

    def run(self):
        try:
            result = _estimate(self.paths, self.source, self.known, self.cancel)
        except Exception:
            result = None
        if not self.cancel.is_set():
            self.signal.finished.emit(self.cancel, result)


class WorkflowStudio(NamingStudio):
    """Same visual rules as the native naming tool, with a temporary sample list."""
    def __init__(self, host, picker, paths, initial):
        self.inputs = list(paths)
        self.samples = list(paths)
        self.initial = self.index = initial
        self._switching = False
        self._last_group = None
        super().__init__(host, settings=picker, workflow_input=dict(picker.source))
        if not picker.isVisible():
            # The inline and new-profile paths use a hidden settings model.
            # Keep the studio above the visible editor and return focus to it.
            self.setParent(picker.parentWidget(), self.windowFlags())
        self._count_token = None
        self._count_timer = QTimer(self, interval=120, singleShot=True)
        self._count_timer.timeout.connect(self._start_count)
        self.drop_target = PdfDrop(self, self.add_samples)
        self._sync_samples()
        self.source_mode.activated.connect(self._split_changed)
        self.size_per_file.valueChanged.connect(self._split_changed)
        self.page_ranges.editingFinished.connect(self._split_changed)
        self.sample_picker.activated.connect(self.switch_sample)
        QShortcut(QKeySequence('Ctrl+PgUp'), self, activated=self.previous_sample.click)
        QShortcut(QKeySequence('Ctrl+PgDown'), self, activated=self.next_sample.click)
        # Binding a field profile never inserts or edits a naming or split step.
        self.use_format.hide()
        if not picker.starter and not picker.follow_names:
            self.composer.setToolTip(tr('这里预览配置的命名格式。实际文件名由重命名模块决定。'))

    def build_footer(self, layout):
        super().build_footer(layout)
        if self.settings.starter:
            self.go = _button(tr('打开执行窗口'), self._continue)
            self.go.setProperty('primary', not self.settings.inline)
            self.apply_button.setProperty('primary', self.settings.inline)
            self.apply_button.setText(tr('用这套规则') if self.settings.inline else tr('只生成流程'))
            self.apply_button.setAccessibleName(self.apply_button.text())
            self.apply_button.setToolTip(self.apply_button.text())
            controls = layout.itemAt(layout.count()-1).layout()
            controls.addWidget(self.go)

    def _continue(self):
        self._split_changed()
        if not self.validate() or not self._groups:
            return
        self.settings.use_now = True
        self.apply_workflow()
        if not self.result():
            self.settings.use_now = False

    def _schedule_estimate(self):
        if not hasattr(self, '_count_timer'):
            return
        self._count_timer.stop()
        if self._count_token:
            self._count_token.set()
            self._count_token = None
        if not self._groups:
            return
        paths, _ = self.output_selection()
        if len(paths) == 1 and paths[0] == self.samples[self.index]:
            self._show_estimate(None, (len(self._groups), 0))
        else:
            self.count.setFullText(tr('正在统计本批输出份数…'))
            self._count_timer.start()

    def _start_count(self):
        paths, _ = self.output_selection()
        job = _EstimateJob(paths, dict(self.workflow_input), {self.samples[self.index]: len(self.pages)})
        self._count_token = job.cancel
        job.signal.finished.connect(self._show_estimate, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def _show_estimate(self, token, result):
        if token is not self._count_token:
            return
        self._count_token = None
        paths, _ = self.output_selection()
        total, pending = result if result is not None else (0, len(paths))
        if pending:
            message = tr('已统计 {p0} 份 · 另有 {p1} 个 PDF 待核对', p0=total, p1=pending)
        else:
            message = tr('本批 {p0} 个 PDF，预计输出 {p1} 份', p0=len(paths), p1=total)
        self.count.setFullText(message)

    def change_page(self, *_):
        super().change_page()
        self._schedule_estimate()

    def done(self, result):
        self._count_timer.stop()
        if self._count_token:
            self._count_token.set()
        super().done(result)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'save_status'):
            # The file picker must retain enough room for useful identification.
            self.save_status.setVisible(event.size().width() > 960 or not self.path
                                        or self.original != self.data)

    def build_workflow_header(self, layout):
        self.sample_picker = _SamplePicker()
        self.sample_picker.setAccessibleName(tr('样本 PDF'))
        self.sample_picker.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.sample_picker.setMinimumWidth(140)
        self.previous_sample = _button(tr('上一个样本'), lambda: self.switch_sample(self.index-1), 'chevron-left')
        self.next_sample = _button(tr('下一个样本'), lambda: self.switch_sample(self.index+1), 'chevron-right')
        self.choose_samples = _button(tr('换样本…'), lambda: self.add_samples(sample_files(self)))
        self.choose_samples.setToolTip(tr('选择样本 PDF'))
        heading = QLabel(tr('样本 PDF'))
        heading.setObjectName('namingHeading')
        heading.setBuddy(self.sample_picker)
        layout.addLayout(_row(heading, self.previous_sample, (self.sample_picker, 5), self.next_sample,
                              self.choose_samples, self.save_status, self.auto_rotate, self.undo, self.redo))
        self.source_mode = _combo(tr('拆分方式'))
        for key, caption in (('file', tr('不拆分（整份输出）')), ('page', tr('每页一份')),
                             ('count', tr('按固定页数')), ('range', tr('按页码范围'))):
            self.source_mode.addItem(caption, key)
        source = self.workflow_input
        self.source_mode.setCurrentIndex(self.source_mode.findData(source['mode']))
        self.size_per_file = ClearSpinBox()
        self.size_per_file.setRange(1, 1000000)
        self.size_per_file.setValue(source['n'])
        self.size_per_file.setKeyboardTracking(False)
        self.size_per_file.setSuffix(tr(' 页'))
        self.size_per_file.setAccessibleName(tr('每个拆分文件的页数'))
        self.page_ranges = _line(source['range'])
        self.page_ranges.setPlaceholderText(tr('例如 1-3,5'))
        self.page_ranges.setAccessibleName(tr('按页码范围'))
        self.size_per_file.setVisible(source['mode'] == 'count')
        self.page_ranges.setVisible(source['mode'] == 'range')
        self.scope_picker = _combo(tr('应用后处理'))
        self.scope_picker.addItem(tr('原列表（{p0} 个 PDF）', p0=len(self.inputs)), 'original')
        self.scope_picker.addItem(tr('仅当前样本'), 'current')
        self.scope_picker.addItem(tr('全部样本'), 'all')
        if self.settings.starter and len(self.inputs) == 1:
            self.scope_picker.setCurrentIndex(1)
        splitting = QWidget()
        controls = _row(QLabel(tr('拆分方式')), (self.source_mode, 3), self.size_per_file, (self.page_ranges, 3))
        controls.setContentsMargins(0, 0, 0, 0)
        splitting.setLayout(controls)
        splitting.setVisible(self.settings.starter)
        layout.addLayout(_row((splitting, 4), QLabel(tr('保留测试样本')), (self.scope_picker, 4)))
        self.instructions = hint(layout, '')
        self.instructions.setTextFormat(Qt.TextFormat.PlainText)
        self.scope_picker.currentIndexChanged.connect(self._scope_hint)

    def _scope_hint(self):
        message = tr('样本只用于预览，不会自动执行。')
        if not self.settings.starter and not self.settings.follow_names:
            message += ' ' + tr('这里预览配置的命名格式。实际文件名由重命名模块决定。')
        self.instructions.setText(tr('拖入 PDF 即可换样本，框选和格式会保留。') + ' ' + message)
        self._schedule_estimate()

    def _sync_samples(self):
        count = len(self.samples)
        with QSignalBlocker(self.sample_picker):
            self.sample_picker.clear()
            for i, path in enumerate(self.samples):
                self.sample_picker.addItem(f'{i+1} / {count}   {Path(path).name}')
                self.sample_picker.setItemData(i, path, Qt.ItemDataRole.ToolTipRole)
            self.sample_picker.setCurrentIndex(self.index)
            self.sample_picker.setToolTip(self.samples[self.index])
        self.previous_sample.setEnabled(self.index > 0)
        self.next_sample.setEnabled(self.index+1 < count)
        self.scope_picker.setItemText(2, tr('全部样本（{p0} 个 PDF）', p0=count))
        self._scope_hint()

    def output_selection(self):
        path = self.samples[self.index]
        scope = self.scope_picker.currentData()
        if scope == 'current':
            return [path], 0
        if scope == 'all':
            return list(self.samples), self.index
        return self.inputs, self.inputs.index(path) if path in self.inputs else self.initial

    def _split_changed(self, *_):
        if not self.settings.starter:
            return
        mode = self.source_mode.currentData()
        self.size_per_file.setVisible(mode == 'count')
        self.page_ranges.setVisible(mode == 'range')
        updated = dict(self.workflow_input, mode=mode, n=self.size_per_file.value(),
                       range=self.page_ranges.text().strip())
        if updated == self.workflow_input:
            return
        self.flush()
        self.workflow_input = updated
        self._cancel_match(invalidate=True)
        self._set_grouping()

    def _set_grouping(self):
        src = self.workflow_input
        with QSignalBlocker(self.mode), QSignalBlocker(self.step), QSignalBlocker(self.ranges), QSignalBlocker(self.page):
            self.mode.setCurrentIndex(SPLIT_MODES.index(src['mode']))
            self.step.setValue(src['n'])
            self.ranges.setText(src['range'])
            self.page.setValue(1)
        self._scope, self._groups, self.current_group = None, [], []
        self._copies.clear()
        self._last_group = None
        self.sample = None
        self._pick_match = True
        self._refresh_sample = False
        self.region = -1
        self.change_page()
        if self._groups:
            self.page.setValue(self._groups[0][0]+1)
        else:
            self.refresh()

    def apply_workflow(self):
        self._split_changed()
        try:
            workflow.groups(self.workflow_input, len(self.pages))
        except ValueError as exc:
            self.message(str(exc))
            self.page_ranges.setFocus()
            return
        super().apply_workflow()

    def _match_current(self):
        key = tuple(self.current_group)
        if key != self._last_group:
            self._pick_match = True
            self._last_group = key
        super()._match_current()

    def _display_rule_sample(self, result):
        # Test the current (possibly unsaved) layouts on every new document.
        if self._pick_match and result.profile_index is not None:
            if self.selected != result.profile_index:
                self.field, self.region = 0, -1
            self.selected = result.profile_index
            self._pick_match = False
        super()._display_rule_sample(result)

    def _display_match(self, result):
        self._pick_match = True
        self._display_rule_sample(result)

    def _save_state(self, dirty):
        super()._save_state(dirty)
        self.save_status.setVisible(self.width() > 960 or dirty)
        if self.settings.starter:
            dirty = not self.path or dirty
            if self.settings.inline:
                self.apply_button.setText(tr('另存规则并返回') if dirty else tr('用这套规则'))
                self.apply_button.setAccessibleName(self.apply_button.text())
                self.apply_button.setToolTip(self.apply_button.text())
            self.go.setText(tr('另存配置并使用') if dirty else tr('打开执行窗口'))
            self.go.setAccessibleName(self.go.text())
            self.go.setToolTip(tr('在执行窗口拖入要处理的 PDF。'))
            if self.path:
                self.setWindowTitle(tr('识别命名并拆分') + ' · ' + Path(self.path).stem)
        elif self.path:
            name = tr('另存并使用') if dirty else tr('应用到工作流')
            self.apply_button.setText(name)
            self.apply_button.setAccessibleName(name)
            self.apply_button.setToolTip(name)
            self.setWindowTitle(tr('识别命名并拆分') + ' · ' + Path(self.path).stem)

    def add_samples(self, paths):
        if not paths or self._switching:
            return
        unique = {_key(p): p for p in self.samples}
        for path in paths:
            unique.setdefault(_key(path), path)
        samples = list(unique.values())
        index = samples.index(unique[_key(paths[0])])
        self.switch_sample(index, samples)

    def switch_sample(self, index, samples=None):
        samples = self.samples if samples is None else samples
        if self._switching or not 0 <= index < len(samples):
            return
        if samples[index] == self.samples[self.index]:
            self.samples = samples
            self._sync_samples()
            return
        self._switching = True
        try:
            self.flush()
            opened = _open_sample(self, self.settings.parent(), samples[index])
            if opened:
                self._replace_document(*opened)
                self.samples, self.index = samples, index
        finally:
            self._switching = False
            self._sync_samples()

    def _replace_document(self, store, pages):
        # Do not reuse a worker, image, cached match or page turn from another PDF.
        self._cancel_match(invalidate=True)
        self._matcher.shutdown()
        self.destroyed.disconnect(self._matcher.shutdown)
        self.preview.cancel_drag()
        self.preview.set_rows([], force=True)
        previous = self.host.store
        self.host.store, self.host.ws.pages = store, pages
        self.pages = tuple(pages)
        self._matcher = _AutoMatch(store, self.pages)
        self._matcher.ready.connect(self._matched, Qt.ConnectionType.QueuedConnection)
        self._matcher.reading.connect(self._reading_page, Qt.ConnectionType.QueuedConnection)
        self.destroyed.connect(self._matcher.shutdown)
        preview = self.preview
        preview.store, preview.pages = store, list(self.pages)
        rendered_pages = preview.pages
        preview.paper_size = lambda row: store.page_size(rendered_pages[row])
        preview.verticalScrollBar().setValue(0)
        previous.close_all()
        self.manual_turns.clear()
        with QSignalBlocker(self.page):
            n = len(pages)
            self.page.setRange(1, n)
            self.page.setSuffix(f' / {n}')
            self.page.setFixedWidth(max(80, self.page.fontMetrics().horizontalAdvance(f'{n} / {n}')+47))
        self._set_grouping()
