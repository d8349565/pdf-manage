"""Run a selected workflow. Only the host resolves files and writes PDF copies."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from time import monotonic
import os
from pathlib import Path

from PyQt6.QtCore import QEventLoop, Qt, QTimer
from PyQt6.QtWidgets import QDialog, QFileDialog, QVBoxLayout

from app import workflow, workflowlibrary as library
from app.i18n import current_language, tr
from app.namingconfig import saved_configs
from app.output import OperationCancelled
from app.pdfio import PdfError
from app.progress import FileProgress, OperationThread
from app.storage import check_directory
from app.themes import current_font_scale, current_theme
from app.workflowcommit import commit_pending
from app.workflowjobs import WorkflowBatch
from app.workflowmodules import catalogue
from app.workflowoutput import effective_steps, print_only
from app.workflowui import WorkflowDialog, _password, _read_step, sources_saved
from app.workflowweb import WorkflowWebView


def _independent_attachments(data):
    """Use the same behavior for a template, its saved copy and the editor draft.

    A fixed folder and a size limit never require two inputs to be considered
    together. Anything more complex keeps the full review/approval path.
    """
    enabled = list(effective_steps(data))
    return (not data['output']['review_all'] and any(s['kind'] == 'compress' for s in enabled)
            and all(s['kind'] == 'compress' or (
                s['kind'] == 'folder' and not s['conditional'] and '{' not in s['pattern']
            ) for s in enabled))


def _choices(shortcut=None):
    if shortcut:
        return [(shortcut.key, shortcut.name, shortcut.path)]
    choices = []
    try:
        choices.extend((path.name, name, path) for path, name in library.labels())
    except (ValueError, OSError):
        pass
    try:
        choices.extend(('ocr:' + path.name, tr('识别命名并拆分') + ' · ' + path.stem, path)
                       for path in saved_configs())
    except (ValueError, OSError):
        pass
    if choices:
        # Keep the existing first-use editor when there are no local recipes.
        choices.extend((key, tr('内置模板') + ' · ' + name, None)
                       for key, name in workflow.ready_templates().items())
    return choices


def open_workflow(host, paths, *, shortcut=None):
    """Prefer the drop window for existing workflows. First-time users build one."""
    # A named home button can only run its own definition. Never fall
    # back to the last workflow, another file with the same label, or an OCR preset.
    choices = _choices(shortcut)
    selected = draft = None
    # Home normally supplies PDFs. Its Output settings command supplies just
    # the workflow, so go straight to its final step, without a run window.
    focus_output = bool(shortcut and not paths)
    if focus_output:
        selected = shortcut.key
    elif choices:
        runner = WorkflowRunner(host, choices=choices, incoming=paths, shortcut=shortcut)
        try:
            runner.exec()
            if not runner.edit_requested or getattr(host, 'closing', False):
                return
            selected = 'empty' if runner.new_requested else runner.choices[runner.index][0]
            focus_output = runner.focus_output
            if selected.startswith('ocr:'):
                draft = runner.data
        finally:
            runner.deleteLater()
    editor = WorkflowDialog(host, paths if not choices else ())
    try:
        if focus_output:
            if not editor.edit_output(selected):
                return
        elif draft:
            # Resolve the managed configuration again in the editor. A changed
            # or removed file must open as a repairable draft.
            editor.load_draft(draft, ())
            if not editor.errors:
                editor._show_entry(from_ocr=True)
        elif selected and not selected.startswith('ocr:') and editor.key != selected:
            editor.load(selected)
        editor.exec()
    finally:
        editor.deleteLater()


def _profile_recipe(host, path, name):
    # Use the standalone tool's existing options without writing to its preferences.
    if not hasattr(host, 'split_options'):
        host._ensure_tools()
    opts = host.split_options
    index = opts.mode_group.checkedId()
    mode = {0: 'page', 1: 'count', 2: 'range'}.get(index, 'page')
    source = dict(mode=mode, n=opts.count.value(), range=opts.range.text())
    read = workflow.new_step('read')
    read['rotate'] = host._window_settings.value('split/autoRotate', True, type=bool)
    profiles = library.bind(read, path)
    return workflow.profile_workflow(read, profiles, source, name)


class _RunView(WorkflowWebView):
    def page_ready(self):
        self.window().runner_ready()

    def on_message(self, payload):
        self.window().action(payload)


class WorkflowRunner(QDialog):
    """A run owns its input list and store. Editor samples never enter this window."""
    def __init__(self, host, *, parent=None, workflow_data=None, choices=(), incoming=(), shortcut=None):
        super().__init__(parent or (None if getattr(host, 'standalone', False) else host))
        self.host = host
        self.setWindowTitle(tr('运行工作流'))
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        screen = self.screen().availableGeometry()
        self.resize(min(684, screen.width() - 32), min(472, screen.height() - 64))
        self.setAcceptDrops(True)
        self.draft = deepcopy(workflow_data)
        self.choices = choices or [('', self.draft['name'], None)]
        self.shortcut = shortcut
        self.pending = list(incoming)
        self._run_on_ready = bool(shortcut and self.pending)
        self._home_scheduled = False
        self.edit_requested = self.busy = self.picking = False
        self.new_requested = False
        self.focus_output = False
        self.worker = None
        self.approval = self.approval_loop = None
        self.save_decision = None
        self.recipe_stamp = None
        self._last_update = 0.
        self.read_summary = ''
        self.revision = 0
        self.view = _RunView(self)
        self.view.availabilityChanged.connect(self._check_view)
        self.view.filesDropped.connect(self.drop_files, Qt.ConnectionType.QueuedConnection)
        body = QVBoxLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        body.addWidget(self.view)
        prefs = host._window_settings
        last = prefs.value('workflow/last', '', type=str)
        fallback = 'ocr:' + prefs.value('split/profile', '', type=str)
        keys = [key for key, _, _ in self.choices]
        initial = 0
        if not shortcut and last in keys:
            initial = keys.index(last)
        elif not shortcut and fallback in keys and keys[0].startswith('ocr:'):
            initial = keys.index(fallback)
        self.select(initial)

    def runner_ready(self):
        # A WebView refresh (including recovery from an oversized message)
        # must never replay a previous drop. Start outside the ready callback.
        launch, self._run_on_ready = self._run_on_ready, False
        if launch and not self.problem:
            self._schedule_home()
        else:
            self.render_runner()

    def _check_view(self):
        if not self.view.ready and self.approval_loop is not None:
            self.approval_loop.quit()

    def _schedule_home(self):
        self._home_scheduled = True
        QTimer.singleShot(0, self._run_home_drop)

    def _run_home_drop(self):
        if not self._home_scheduled:
            return
        self._home_scheduled = False
        shortcut = self.shortcut
        dropped = isinstance(shortcut, library.SavedWorkflow) and shortcut.home_drop
        if dropped:
            # A new home gesture is required for every direct dispatch. Retrying
            # or selecting files in this same window always goes to preview.
            self.shortcut = replace(shortcut, home_drop=False)
        if self.isVisible() and self.view.ready and self.pending and not getattr(self.host, 'closing', False):
            self.run_files(self.pending, home_drop=dropped)

    def reopen(self, paths, shortcut):
        """Bring an existing window forward, or explicitly retarget an idle runner."""
        if self.draft or self.busy or self.picking or not self.view.ready or self._run_on_ready or self._home_scheduled:
            return False
        if not paths and not self.shortcut and not shortcut:
            if not self.outcome:
                self.render_runner()
            return True
        options = _choices(shortcut)
        if not options:
            return False
        key = self.choices[self.index][0]
        self.choices, self.shortcut = options, shortcut
        if shortcut and not paths:
            self.index = 0
            self.focus_output = self.edit_requested = True
            self.accept()
            return True
        self._run_on_ready = False
        self.pending = list(paths)
        self.select(next((i for i, item in enumerate(options) if item[0] == key), 0))
        if shortcut and self.pending and not self.problem:
            self._schedule_home()
        return True

    def stop_for_exit(self):
        """Unwind in the same order as a normal cancellation, never during a write."""
        self.stopping = True
        self._run_on_ready = False
        self._home_scheduled = False
        if self.approval_loop is not None:
            self.save_decision = (False, False)
            self.approval_loop.quit()
        if self.worker is not None:
            self.worker.cancel_event.set()
        if not self.busy and not self.picking:
            self.reject()

    def select(self, index):
        self.index = index
        self.data = None
        self.recipe_stamp = None
        self.problem = ''
        self._reset_results()
        key, name, path = self.choices[index]
        self.independent = False
        try:
            if self.draft:
                data = deepcopy(self.draft)
            elif path is None and key in workflow.ready_templates():
                data = workflow.template(key)
            elif key.startswith('ocr:'):
                data = _profile_recipe(self.host, path, name)
            else:
                data, self.recipe_stamp = library.load(path)
            self.data = data
            self.check_recipe()
            self.independent = data['output']['action'] == 'save' and _independent_attachments(data)
        except (OSError, ValueError) as exc:
            self.problem = str(exc)
        self.render_runner()

    @property
    def beside(self):
        return bool(self.data and not print_only(self.data) and self.data['output'].get('beside'))

    @property
    def folder(self):
        output = self.data['output'] if self.data else {}
        return output['root'] if output.get('remember') and not self.beside else ''

    def _reset_results(self):
        self.outcome = None
        self.saved = []
        self.saved_sizes = {}
        self.retry_paths = []
        self.default_root = ''
        self.skipped = 0
        self.duplicates = 0

    def check_recipe(self):
        if self.shortcut and self.shortcut.path is not None:
            self.shortcut.check_current()
        step = _read_step(self.data)
        profiles = library.load_profiles(step) if step and step['on'] and step['profile'] else ()
        errors = workflow.validate(self.data, profiles)
        if errors:
            raise ValueError(next(iter(errors.values())))
        return profiles

    def current_files(self):
        if self.pending:
            return self.pending
        if hasattr(self.host, 'current_pdf'):
            path = self.host.current_pdf
            return [path] if path and Path(path).suffix.lower() == '.pdf' else []
        ws = self.host.ws
        if ws.pages and ws.path and Path(ws.path).suffix.lower() == '.pdf':
            return [ws.path]
        return []

    def render_runner(self):
        if not self.view.ready:
            return
        self.revision += 1
        theme = current_theme()
        files = self.current_files()
        steps = list(effective_steps(self.data)) if self.data else []
        output = self.data['output'] if self.data else {}
        # Only display names and the settings needed for a short, read-only summary.
        summary = [dict(kind=s['kind'], **{k: s[k] for k in (
                       'rotate', 'mode', 'n', 'range', 'scope', 'profile_mode', 'limit_bytes', 'dpi', 'quality', 'grayscale') if k in s})
                   for s in steps]
        folder = (Path(self.folder).name or Path(self.folder).drive) if self.folder else ''
        if self.beside:
            folder = tr('各自原文件夹')
        elif self.independent:
            folder = folder or tr('首个 PDF 旁') + ' / ' + tr('工作流输出')
            for shown, step in zip(summary, steps):
                if step['kind'] == 'folder':
                    shown['folder'] = step['pattern']
                    folder += ' / ' + step['pattern']
        self.view.post(dict(event='runner', revision=self.revision,
                            lang=current_language(), i18n=self.view.messages, modules=catalogue(),
                            theme=dict(key=theme.key, colors=theme.colors, scale=current_font_scale()),
                            choices=[name for _, name, _ in self.choices], index=self.index,
                            steps=summary, editing=bool(self.draft), problem=self.problem,
                            ocr=self.choices[self.index][0].startswith('ocr:'),
                            canCreate=not self.shortcut and not self.draft,
                            review=bool(self.data and self.data['output']['review_all']),
                            current=Path(files[0]).name if files else '', count=len(files),
                            folder=folder, independent=self.independent, destination=output.get('action','save'),
                            printing=output.get('print', {}),
                            busy=self.busy, approval=self.approval, outcome=self.outcome))

    def action(self, payload):
        if (getattr(self.host, 'closing', False) or payload.get('revision') != self.revision
                or self.picking):
            return
        event = payload.get('event')
        if self.approval_loop is not None:
            if event in ('saveCopies', 'cancelSave') and self.save_decision is None:
                self.save_decision = (event == 'saveCopies', payload.get('automatic') is True)
                self.approval_loop.quit()
            return
        if self.busy:
            if event == 'stop':
                self.stopping = True
                if self.worker:
                    self.worker.cancel_event.set()
            return
        if event == 'selectFlow':
            index = payload.get('index')
            if not self.shortcut and type(index) is int and 0 <= index < len(self.choices):
                self.select(index)
        elif event == 'newFlow' and not self.shortcut and not self.draft:
            self.new_requested = self.edit_requested = True
            self.accept()
        elif event in ('editFlow', 'editOutput'):
            self.focus_output = event == 'editOutput'
            self.edit_requested = not self.draft
            self.accept()
        elif event == 'showFolder' and self.saved:
            from app.batchresults import view_outputs
            self.picking = True
            try:
                if self.outcome['listResults']:
                    view_outputs(self, self.saved)
                else:
                    self.host._open_output_folder(str(Path(self.saved[0]).parent))
            finally:
                self.picking = False
        elif event == 'locate':
            from app.batchresults import reveal_output
            index = payload.get('index')
            if type(index) is int and 0 <= index < len(self.saved):
                reveal_output(self, self.saved[index])
        elif event == 'retryFailed' and self.retry_paths and self.independent:
            self.run_files(self.retry_paths, retry=True)
        elif not self.problem and event == 'chooseBatch':
            self.picking = True
            try:
                files, _ = QFileDialog.getOpenFileNames(self, tr('选择 PDF'), '', 'PDF (*.pdf)')
            finally:
                self.picking = False
            if files:
                self.run_files(files)
        elif not self.problem and event == 'useCurrent' and self.current_files():
            self.run_files(self.current_files())

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if (not self.busy and urls and all(u.isLocalFile() and u.toLocalFile().lower().endswith('.pdf')
                                           for u in urls)):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dropEvent(self, event):
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.view.filesDropped.emit([url.toLocalFile() for url in event.mimeData().urls()])

    def drop_files(self, paths):
        if self.view.ready and self.isVisible() and self.isEnabled() and not self.problem:
            self.run_files(paths)

    def _progress(self, current, total, message):
        if self.sender() is not self.worker or not self.busy:
            return
        now = monotonic()
        if now - self._last_update < .09 and not (total > 0 and current == total):
            return
        self._last_update = now
        stage, filename = message if isinstance(message, FileProgress) else (message, '')
        self.view.post(dict(event='runProgress', revision=self.revision, current=current, total=total,
                            stage=str(stage), filename=str(filename)))

    def _work(self, parent, title, work, *, cancellable=True, show_delay_ms=0):
        """Use the same operation thread as other tools, with progress in the drop window."""
        if self.stopping or getattr(self.host, 'closing', False):
            raise OperationCancelled(tr('已取消'))
        thread = self.worker = OperationThread(work, self, cancellable=cancellable)
        self._last_update = 0.
        loop = QEventLoop()
        thread.progress.connect(self._progress, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(loop.quit, Qt.ConnectionType.QueuedConnection)
        stage, filename = title if isinstance(title, FileProgress) else (title, '')
        self.view.post(dict(event='runProgress', revision=self.revision, current=0, total=0,
                            stage=stage, filename=filename))
        try:
            QTimer.singleShot(0, thread.start)
            loop.exec()
            thread.wait()
            self.stopping = thread.cancel_event.is_set() or getattr(self.host, 'closing', False)
            if self.stopping:
                raise OperationCancelled(tr('已取消'))
            if thread.error is not None:
                raise thread.error
            return thread.result
        finally:
            self.worker = None
            thread.deleteLater()

    def _confirm_batch(self, rows, root):
        """One optional save decision, separate from document issues."""
        from app.batchresults import output_labels
        if not self.view.ready:
            raise OperationCancelled(tr('已取消'))
        self.save_decision = None
        self.approval = dict(count=len(rows), canRemember=bool(self.recipe_stamp),
                             summary=self.read_summary,
                             names=([str(Path(r['dest']).relative_to(root)) for r in rows] if root else
                                    output_labels(r['dest'] for r in rows)))
        self.approval_loop = QEventLoop()
        try:
            self.render_runner()
            self.approval_loop.exec()
        finally:
            self.approval = self.approval_loop = None
        accepted, remember = self.save_decision or (False, False)
        if not accepted or getattr(self.host, 'closing', False):
            raise OperationCancelled(tr('已取消'))
        if remember and self.recipe_stamp:
            # Use the persisted definition, never the batch's transient root
            # or files. Respect concurrent edits in another window.
            updated = deepcopy(self.data)
            updated['output']['review_all'] = False
            path = self.choices[self.index][2]
            _, self.recipe_stamp = library.save(updated, path, self.recipe_stamp)
            if self.shortcut:
                self.shortcut = replace(self.shortcut, version=self.recipe_stamp)
            self.data = updated
            if hasattr(self.host, 'refresh_workflows'):
                self.host.refresh_workflows()
        self.render_runner()

    def run_files(self, paths, *, home_drop=False, retry=False):
        if (self.busy or self.picking or self.problem or not self.data or not paths
                or getattr(self.host, 'closing', False)):
            return
        paths = list(dict.fromkeys(map(os.path.abspath, paths)))
        if not all(Path(p).suffix.lower() == '.pdf' for p in paths):
            self.view.post(dict(event='badDrop'))
            return
        self.busy, self.stopping = True, False
        self.read_summary = ''
        previous = self.outcome
        self.outcome = None
        self.render_runner()
        batch = WorkflowBatch()
        done, errors, issues = {}, {}, []
        rows = []
        reviewed = False
        started = False
        try:
            if not sources_saved(self, paths):
                self.outcome = previous
                return
            if not retry:
                self._reset_results()
                self.default_root = str(Path(paths[0]).parent / tr('工作流输出'))
            started = True
            profiles = self.check_recipe()
            data = deepcopy(self.data)
            printing = data['output'].get('action', 'save') != 'save'
            paper_only = print_only(data)
            open_after = printing and not paper_only and data['output']['open']
            if printing:
                data['output']['open'] = False
            root = ''
            if not paper_only and not self.beside:
                # Retrying a later file must not silently change the first file's default directory.
                root = self.folder or self.default_root
                check_directory('output', root)
            data['output']['root'] = root
            if not self.draft:
                prefs = self.host._window_settings
                prefs.setValue('workflow/last', self.choices[self.index][0])
                # A first-use shortcut stays available after the first personal
                # flow is saved. Respect an explicit hide from another window.
                if isinstance(self.shortcut, library.BuiltinWorkflow):
                    library.keep_home_template(prefs, self.shortcut)
            self.pending = []
            self._work(self, FileProgress(tr('正在打开 PDF'), Path(paths[0]).name),
                       lambda cb, stop: batch.prepare(paths, data, profiles, cb, stop))
            declined = set()
            while True:
                locked = next((r for r in batch.records if r.get('need_password')
                               and r['path'] not in declined), None)
                if not locked:
                    break
                password, ok = _password(self, locked['path'])
                if not ok:
                    declined.add(locked['path'])
                    continue
                self._work(self, tr('加密 PDF'),
                           lambda cb, stop: batch.unlock(locked['id'], password, cb, stop))
            rows = self._work(self, tr('正在准备…') if paper_only else tr('正在检查文件名和保存位置'),
                              lambda cb, stop: workflow.plan(data, batch.records, profiles,
                                                             exists=os.path.lexists))
            if not rows or self.stopping:
                raise OperationCancelled(tr('已取消'))
            if any('ocr_processed' in row for row in rows):
                self.read_summary = workflow.ocr_summary({
                    key: sum(row.get(key, 0) for row in rows) for key in ('ocr_processed', 'ocr_skipped')
                })
            # A batch with exclusions or unresolved records needs the review UI.
            # The direct path uses the very same exclusive writer and consent dialogs.
            ready = all(row['status'] in ('ok', 'skip') and not row['omitted'] for row in rows)
            # Each size-limited attachment stands alone. A broken input or a
            # missed limit must not hold up the other, unrelated attachments.
            independent = self.independent and all(r['status'] in ('ok', 'error') and not r['omitted'] for r in rows)
            if not paper_only and (ready or independent):
                active = [r for r in rows if r['status'] == 'ok']
                if data['output']['review_all'] and active:
                    self._confirm_batch(active, root)
                if (any(r['status'] == 'ok' for r in rows)
                        and not commit_pending(self, batch, rows, root, done, errors, run=self._work)):
                    raise OperationCancelled(tr('已取消'))
                if ready and not errors and done and len(done) == len(active) and data['output']['open']:
                    self._open_completed(done, root)
            if getattr(self.host, 'closing', False):
                raise OperationCancelled(tr('已取消'))
            if independent or (ready and errors and errors.keys() <= batch.oversized.keys()):
                from app.batchresults import output_labels
                failed = [r for r in rows if r['id'] not in done and r['status'] != 'skip']
                labels = output_labels(r['path'] for r in failed)
                issues = [(label, errors.get(r['id']) or r['error']) for r, label in zip(failed, labels)]
                skipped = sum(r['status'] == 'skip' for r in rows)
            elif not ready or errors:
                from app.workflowreview import WorkflowResults
                # Review retries can clear the same errors dict. Never restore
                # one-shot direct printing after the user had to resolve a problem.
                reviewed = True
                review = WorkflowResults(self, batch, data, profiles, close_on_success=True,
                                         previous=(rows, done, errors) if ready else None)
                try:
                    accepted = review.exec() == QDialog.DialogCode.Accepted
                    done = review.written
                    if review.cancelled or (printing and not accepted):
                        raise OperationCancelled(tr('已取消'))
                    if paper_only:
                        if not review.print_rows:
                            raise OperationCancelled(tr('已取消打印'))
                        rows = review.print_rows
                    skipped = sum(r['state'] == 'skip' for r in review.records.values())
                finally:
                    review.deleteLater()
            else:
                skipped = sum(r['status'] == 'skip' for r in rows)
            pending = 0 if paper_only else len(rows) - len(done) - skipped
            self.skipped += skipped
            total_saved = len(self.saved) + len(done)
            message = '' if paper_only else tr('已保存 {p0} 份副本', p0=total_saved)
            success = not pending and bool(total_saved)
            if printing and not pending and (paper_only or done):
                from app.workflowprint import confirm_print
                if getattr(self.host, 'closing', False) or self.stopping:
                    raise OperationCancelled(tr('已取消打印'))
                preset = data['output']['print']
                direct = (home_drop and ready and not reviewed and not skipped and not errors and not self.draft
                          and isinstance(self.shortcut, library.SavedWorkflow)
                          and preset['delivery'] == 'direct' and bool(preset['printer'])
                          and self.shortcut.direct_printer == preset['printer'])
                success, result = confirm_print(self, batch, rows, done, preset, direct=direct)
                message = ' · '.join(filter(None, (message, result)))
                if open_after and success and not getattr(self.host, 'closing', False):
                    self._open_completed(done, root)
            if self.skipped:
                skipped_text = tr('已跳过 {p0} 份', p0=self.skipped)
                if not total_saved and skipped == len(rows):
                    message = skipped_text
                    success = True
                else:
                    message += ' · ' + skipped_text
            if pending:
                message += ' · ' + tr('未完成 {p0} 份', p0=pending)
            self.outcome = dict(ok=success, message=message)
        except OperationCancelled:
            self.outcome = dict(ok=False, message=tr('已取消打印') if print_only(self.data) else
                                tr('已取消，已保存 {p0} 份副本。', p0=len(self.saved) + len(done)))
        except (ValueError, OSError, PdfError, RuntimeError) as exc:
            self.outcome = dict(ok=False, message=str(exc) or tr('导出未完成'))
        except Exception as exc:
            # An exception escaping a PyQt callback can end the entire window.
            # Keep previously committed files visible and never retry implicitly.
            frame = exc.__traceback__
            while frame.tb_next:
                frame = frame.tb_next
            origin = Path(frame.tb_frame.f_code.co_filename).name
            self.outcome = dict(ok=False, message=tr('工作流已停止。已保存 {p0} 份副本，原件保留。', p0=len(self.saved) + len(done)),
                                diagnostic=f'{type(exc).__name__} · {origin} · L{frame.tb_lineno}')
        finally:
            try:
                if self.outcome and started:
                    self._record_results(batch, paths, rows, done, issues, reviewed)
            finally:
                batch.close()
                self.busy = False
                if getattr(self.host, 'closing', False):
                    self.reject()
                else:
                    self.render_runner()

    def _open_completed(self, done, root):
        if root and not self.independent:
            self.host._open_output_folder(root)
            return
        folders = {Path(p).parent for p in (*self.saved, *done.values())}
        if len(folders) == 1:
            self.host._open_output_folder(str(folders.pop()))

    def _record_results(self, batch, paths, rows, done, issues, reviewed):
        from app.batchresults import output_labels
        # Only independent, one-input/one-output save jobs can be replayed by
        # source path. Split groups, decisions and print jobs belong to review.
        self.retry_paths = []
        if self.independent and not reviewed:
            finished = set(batch.duplicates)
            finished.update(r['path'] for r in rows if r['id'] in done or r['status'] == 'skip')
            self.retry_paths = [p for p in paths if p not in finished]
        self.duplicates += len(batch.duplicates)
        for key, path in done.items():
            self.saved.append(path)
            if key in batch.output_sizes:
                from app.compression import size_text
                self.saved_sizes[path] = size_text(batch.output_sizes[key], batch.size_limit)
        grouped = len({Path(p).parent for p in self.saved}) > 1
        preview = self.saved[:8]
        self.outcome.update(
            summary=self.read_summary, saved=len(self.saved), retry=len(self.retry_paths),
            issues=issues, duplicates=self.duplicates, listResults=grouped or len(self.saved) > len(preview),
            names=output_labels(preview) if grouped else [Path(p).name for p in preview],
            sizes=[self.saved_sizes.get(p, '') for p in preview],
            warnings=list(dict.fromkeys(msg for messages in batch.warnings.values() for msg in messages))[:4])
        if 'diagnostic' in self.outcome:
            self.outcome['warnings'].append(self.outcome.pop('diagnostic'))

    def done(self, result):
        if self.approval_loop is not None:
            self.save_decision = (False, False)
            self.approval_loop.quit()
            return
        if self.busy or self.picking:
            return
        self.view.shutdown()
        super().done(result)
