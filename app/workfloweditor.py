"""State and undo for the local HTML editor. Files and jobs stay in the Qt host."""
from __future__ import annotations

from copy import deepcopy
from time import monotonic

from PyQt6.QtCore import QEventLoop, QTimer, pyqtSignal

from app import workflow
from app.i18n import current_language
from app.themes import current_font_scale, current_theme, theme_manager
from app.workflowlibrary import definition
from app.workflowmodules import catalogue
from app.workflowweb import WorkflowWebView


def _steps(data):
    for step in data['steps']:
        yield step
        if step['kind'] == 'classify':
            for branch in [*step['branches'], step['other']]:
                yield branch
                yield from branch['steps']


def _read(data):
    return next((s for s in data['steps'] if s['kind'] == 'read'), None)


class WorkflowEditor(WorkflowWebView):
    changed = pyqtSignal()
    chooseProfile = pyqtSignal()
    startFromProfile = pyqtSignal()
    newBlank = pyqtSignal()
    openTemplate = pyqtSignal(str)
    importTemplate = pyqtSignal()
    choosePrinter = pyqtSignal()
    printDelivery = pyqtSignal(str)
    previewSheets = pyqtSignal()
    entryAction = pyqtSignal(str, int, object)
    chooseFiles = pyqtSignal()
    manageFiles = pyqtSignal()
    profileAction = pyqtSignal(str, int)
    saveRequested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.revision = 0
        self._request = 0
        self._waiting = None
        self._history, self._future = [], []
        self._typing = None
        self._last = 0.
        self.file_names = []
        self.printer_papers = {}
        self.sample = 0
        self.entry = None
        self.set_data(workflow.template('empty'))
        theme_manager().changed.connect(self._reset)

    def set_data(self, data, profiles=(), *, processing=False):
        self.data = deepcopy(data)
        self.profiles = profiles
        self._history.clear()
        self._future.clear()
        self._typing = None
        self.errors = {}
        self.selected = ''
        self._reset(processing=processing, opened=True)

    def show_entry(self, info):
        self.entry = info
        self._reset(processing=info is not None)

    def set_profiles(self, profiles):
        self.profiles = profiles
        self._reset()

    def select(self, key, *, open_editor=False):
        self.selected = key
        self._reset(opened=open_editor)

    def set_files(self, names, sample=0):
        # Send display names only. A sample index is resolved by the host.
        self.file_names = names
        self.sample = sample
        self.post(dict(event='files', revision=self.revision, files=names, sample=self.sample))

    def _feedback(self):
        return dict(revision=self.revision, errors=self.errors,
                    typeAliases=workflow.type_aliases(self.data, self.profiles),
                    fields={step['id']: workflow.fields_for(self.data, self.profiles, step['id'])
                            for step in _steps(self.data)})

    def show_errors(self, errors):
        self.errors = dict(errors)
        if self.ready:
            self.post(dict(event='feedback', **self._feedback()))

    def page_ready(self):
        self._reset()

    def _reset(self, *_, processing=False, opened=False):
        self.revision += 1
        if not self.ready:
            return
        theme = current_theme()
        data = deepcopy(self.data)
        data['output']['root'] = ''
        profiles = [dict(name=p.name, pattern=p.template, keywords=p.keywords,
                         fields=[dict(key=f.key, kind=f.kind, required=f.required) for f in p.fields])
                    for p in self.profiles]
        suggested = []
        if not data['steps'] and not self.entry:
            from app.workflowlibrary import builtin_workflows
            for item in builtin_workflows():
                if item.featured:
                    first = next(s for s in workflow.template(item.key)['steps'] if s['on'])
                    suggested.append(dict(key=item.key, name=item.name, kind=first['kind'], hint=item.summary))
        self.post(dict(event='reset', data=data, selected=self.selected, profiles=profiles,
                       types=workflow.document_types(self.profiles), processing=processing, opened=opened,
                       entry=self.entry, modules=catalogue(), templates=suggested,
                       papers=self.printer_papers.get(data['output']['print']['printer'], {}),
                       files=self.file_names, sample=self.sample,
                       theme=dict(key=theme.key, colors=theme.colors, scale=current_font_scale()),
                       lang=current_language(), i18n=self.messages, **self._feedback()))

    @property
    def can_undo(self):
        return bool(self._history)

    @property
    def can_redo(self):
        return bool(self._future)

    def checkpoint(self):
        self._history.append((deepcopy(self.data), self.selected))
        del self._history[:-50]
        self._future.clear()
        self._typing = None

    def _restore(self, source, target):
        if not source:
            return
        self._typing = None
        target.append((self.data, self.selected))
        name, root = self.data['name'], self.data['output']['root']
        self.data, self.selected = source.pop()
        self.data['name'] = name
        self.data['output']['root'] = root
        self.changed.emit()
        self._reset()

    def undo(self):
        self._restore(self._history, self._future)

    def redo(self):
        self._restore(self._future, self._history)

    def flush(self):
        """Drain edits before a native action snapshots or discards the form.

        This is called on the Qt side, outside the queued COM callback. Never
        start a job with a stale template when the renderer doesn't respond.
        """
        if self.failed:
            return False
        if not self.ready or not self.handle:
            return True
        if self._waiting is not None:
            return False
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        self._waiting = loop
        self._request += 1
        self._synced = False
        try:
            self.post(dict(event='flush', revision=self.revision, request=self._request))
            timer.start(3000)
            loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            return self._synced
        finally:
            self._waiting = None
            timer.stop()

    def on_message(self, payload):
        event = payload.get('event')
        if payload.get('revision') != self.revision:
            return
        if event == 'flushed':
            if self._waiting and payload.get('request') == self._request:
                self._change(payload)
                self._synced = payload['revision'] == self.revision
                self._waiting.quit()
        elif event == 'change':
            self._change(payload)
        elif self._waiting is not None:
            return
        elif event == 'importTemplate':
            self.importTemplate.emit()
        elif event == 'choosePrinter':
            self.choosePrinter.emit()
        elif event == 'printDelivery' and payload.get('mode') in ('preview', 'direct'):
            self.printDelivery.emit(payload['mode'])
        elif event == 'previewSheets':
            self.previewSheets.emit()
        elif event == 'openTemplate':
            key = payload.get('key')
            if isinstance(key, str) and key in workflow.ready_templates():
                self.openTemplate.emit(key)
        elif event == 'entry':
            action, index = payload.get('action'), payload.get('index', -1)
            if (action in ('start', 'exit', 'pick', 'import', 'installed', 'choose', 'preview', 'create',
                           'clear', 'archive', 'settings', 'pin', 'done')
                    and type(index) is int):
                self.entryAction.emit(action, index, payload.get('options'))
        elif event == 'undo':
            self.undo()
        elif event == 'redo':
            self.redo()
        elif event == 'blank':
            self.newBlank.emit()
        elif event == 'startFromProfile':
            self.startFromProfile.emit()
        elif event == 'chooseProfile':
            self.chooseProfile.emit()
        elif event == 'chooseFiles':
            self.chooseFiles.emit()
        elif event == 'manageFiles':
            self.manageFiles.emit()
        elif event in ('newProfile', 'editProfile', 'testProfile', 'sample'):
            index = payload.get('sample')
            if type(index) is int and 0 <= index < max(1, len(self.file_names)):
                self.sample = index
                if event != 'sample':
                    self.profileAction.emit(event, index)
        elif event == 'save':
            self.saveRequested.emit()

    def _change(self, payload):
        if payload.get('revision') != self.revision:
            return
        try:
            data = definition(payload['data'])
        except (ValueError, KeyError, TypeError):
            self._reset()
            return
        # A page may only edit parameters. It cannot select a profile, change
        # the output root, start processing, or choose arbitrary files.
        data['name'] = self.data['name']
        data['output']['root'] = self.data['output']['root']
        data['output']['print']['printer'] = self.data['output']['print']['printer']
        data['output']['print']['delivery'] = self.data['output']['print']['delivery']
        binding = _read(self.data)
        for step in data['steps']:
            if step['kind'] == 'read':
                saved = binding if binding and binding['id'] == step['id'] else {}
                step.update(profile=saved.get('profile', ''), digest=saved.get('digest', ''))
        if data == self.data:
            return
        now, typing = monotonic(), payload.get('mergeKey')
        if not typing or typing != self._typing or now - self._last > 1.5:
            self.checkpoint()
        self._typing = typing if isinstance(typing, str) else None
        self._last = now
        self.data = data
        selected = payload.get('selected')
        if isinstance(selected, str):
            self.selected = selected
        self.changed.emit()
