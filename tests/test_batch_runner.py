"""Exercise real workflow writes, with only the native WebView2 bridge detached."""
from pathlib import Path

import pymupdf
import pytest
from PyQt6.QtCore import QSettings, QTimer, Qt
from PyQt6.QtGui import QContextMenuEvent
from PyQt6.QtWidgets import QApplication, QMenu, QWidget

from app import batchresults, workflow, workflowlibrary
from app.output import OperationCancelled
from app.workflowjobs import WorkflowBatch
from app.workflowrun import WorkflowRunner


@pytest.fixture(scope='session')
def qapp(tmp_path_factory):
    # Match the desktop host: install the Qt proxy style before any dialogs exist.
    app = QApplication.instance()
    if app is None:
        from app.themes import initialize_theme
        app = QApplication([])
        app.setStyle('Fusion')
        path = tmp_path_factory.mktemp('runner-theme') / 'preferences.ini'
        initialize_theme(QSettings(str(path), QSettings.Format.IniFormat))
    return app


@pytest.fixture
def runner(qapp, tmp_path):
    host = QWidget()
    host._window_settings = QSettings(str(tmp_path / 'runner.ini'), QSettings.Format.IniFormat)
    host.current_pdf = ''
    host.opened = []
    host.unsaved_paths = lambda: set()
    host._open_output_folder = host.opened.append
    win = WorkflowRunner(host, choices=[('submission', '申报材料压缩', None)])
    win.view.ready = True
    win.messages = []
    win.view.post = win.messages.append
    win.render_runner()
    yield win
    win.close()
    host.deleteLater()


def pdf(folder, name='合同.pdf', *, broken=False):
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / name
    if broken:
        path.write_bytes(b'bad input')
    else:
        with pymupdf.open() as doc:
            doc.new_page().insert_text((30, 60), name)
            doc.save(path)
    return path


def send(win, event, **fields):
    win.action(dict(event=event, revision=win.revision, **fields))


def select_saved_source_folders(win):
    data = workflow.template('submission')
    data['name'] = '按项目保存'
    data['output']['beside'] = True
    path, _ = workflowlibrary.save(data)
    win.choices.append((path.name, data['name'], path))
    send(win, 'selectFlow', index=len(win.choices)-1)
    assert win.beside


def test_results_locate_and_retry_without_overwriting(runner, tmp_path, monkeypatch):
    a, b, c = [pdf(tmp_path / name / '资料', broken=name=='丙') for name in ('甲', '乙', '丙')]
    stale = runner.revision
    select_saved_source_folders(runner)
    runner.action(dict(event='selectFlow', revision=stale, index=0))
    assert runner.beside and all(step['kind'] != 'folder' for step in runner.messages[-1]['steps'])
    runner.run_files([a, b, c])
    assert runner.retry_paths == [str(c)]
    assert runner.outcome['retry'] == 1 and runner.outcome['listResults']
    assert not runner.host.opened and runner.data['output']['beside']
    assert len(set(runner.outcome['names'])) == 2
    expected = [p.with_name('合同_压缩.pdf') for p in [a, b]]
    assert list(map(Path, runner.saved)) == expected
    before = [p.stat().st_mtime_ns for p in expected]
    located = []
    monkeypatch.setattr(batchresults, 'reveal_output', lambda _, path: located.append(Path(path)))
    send(runner, 'locate', index=-1)
    send(runner, 'locate', index=True)
    send(runner, 'locate', index=1, path='ignored.pdf')
    assert located == expected[1:]
    pdf(c.parent)
    send(runner, 'retryFailed', paths=[str(a)])
    assert not runner.retry_paths and runner.outcome['saved'] == 3 and runner.outcome['ok']
    assert [p.stat().st_mtime_ns for p in expected] == before
    assert all(len(list(p.parent.iterdir())) == 2 for p in (a, b, c))
    assert all(not p.is_dir() for source in (a, b, c) for p in source.parent.iterdir())
    viewed = []
    monkeypatch.setattr(batchresults, 'view_outputs', lambda _, paths: viewed.extend(paths))
    send(runner, 'showFolder')
    assert viewed == runner.saved
    send(runner, 'retryFailed')
    assert len(runner.saved) == 3


def test_default_retry_keeps_first_folder_and_new_batch_resets(runner, tmp_path):
    good = pdf(tmp_path / 'first')
    bad = pdf(tmp_path / 'last', broken=True)
    runner.run_files([good, bad])
    root = good.parent / '工作流输出' / '申报材料'
    assert Path(runner.saved[0]).parent == root
    assert runner.retry_paths == [str(bad)]
    pdf(bad.parent)
    send(runner, 'retryFailed')
    assert len(runner.saved) == 2
    assert all(Path(p).parent == root for p in runner.saved)
    send(runner, 'showFolder')
    assert Path(runner.host.opened[-1]) == root
    select_saved_source_folders(runner)
    runner.run_files([bad])
    assert len(runner.saved) == 1 and Path(runner.saved[0]).parent == bad.parent


def test_retry_after_cancel_skips_committed_files(runner, tmp_path, monkeypatch):
    paths = [pdf(tmp_path / str(i)) for i in range(3)]
    save = WorkflowBatch.save
    def interrupt(self, row, *args, **kwargs):
        if Path(row['path']) == paths[1]:
            raise OperationCancelled()
        return save(self, row, *args, **kwargs)
    monkeypatch.setattr(WorkflowBatch, 'save', interrupt)
    select_saved_source_folders(runner)
    runner.run_files(paths)
    assert runner.retry_paths == list(map(str, paths[1:]))
    assert len(runner.saved) == 1
    monkeypatch.setattr(WorkflowBatch, 'save', save)
    send(runner, 'retryFailed')
    assert len(runner.saved) == 3 and not runner.retry_paths
    assert len(list(paths[0].parent.iterdir())) == 2


def test_more_than_eight_and_approval_keep_all_outputs(runner, tmp_path, monkeypatch):
    files = [pdf(tmp_path, f'{n}.pdf') for n in range(10)]
    select_saved_source_folders(runner)
    runner.run_files(files)
    assert len(runner.outcome['names']) == 8 and runner.outcome['listResults']
    shown = []
    monkeypatch.setattr(batchresults, 'view_outputs', lambda _, paths: shown.extend(paths))
    send(runner, 'showFolder')
    assert len(shown) == 10
    approved = []
    def confirm():
        approved.extend(runner.approval['names'])
        send(runner, 'saveCopies')
    QTimer.singleShot(0, confirm)
    runner._confirm_batch([dict(dest=p, name=Path(p).name) for p in shown], '')
    assert len(approved) == 10


def test_output_tree_uses_parent_paths_and_elides(qapp, tmp_path, monkeypatch):
    paths = [tmp_path / company / '资料' / '合同.pdf' for company in ('甲', '乙')]
    labels = batchresults.output_labels(paths)
    assert labels == [str(p.relative_to(tmp_path)) for p in paths]
    win = batchresults.OutputList(None, paths)
    assert win.tree.topLevelItemCount() == 2
    assert win.tree.textElideMode() == Qt.TextElideMode.ElideMiddle
    calls = []
    monkeypatch.setattr(batchresults, 'reveal_output', lambda _, path: calls.append(path))
    win.tree.setCurrentItem(win.tree.topLevelItem(1).child(0))
    win.locate.click()
    assert calls == [paths[1]]
    win.close()
    win.deleteLater()


def test_home_output_settings_are_in_context_menu_only(qapp, monkeypatch):
    from app.recentui import _WorkflowButton
    shortcut = next(w for w in workflowlibrary.builtin_workflows() if w.key == 'submission')
    calls = []
    host = QWidget()
    host.open_workflow = lambda paths, shortcut: calls.append((paths, shortcut))
    bar = QWidget()
    bar.host, bar.shown = host, [shortcut]
    button = _WorkflowButton(bar, shortcut)
    assert not hasattr(button, 'destination')
    monkeypatch.setattr(QMenu, 'exec', lambda menu, *_: next(a for a in menu.actions() if a.text() == '输出设置…'))
    pos = button.rect().center()
    button.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, pos))
    assert calls == [([], shortcut)]
    button.close()
    button.deleteLater()
    bar.deleteLater()
    host.deleteLater()


def test_reopening_home_uses_location_of_each_saved_flow(runner, monkeypatch, tmp_path):
    select_saved_source_folders(runner)
    data = workflow.template('submission')
    data['name'] = '统一保存'
    data['output'].update(remember=True, root=str(tmp_path))
    workflowlibrary.save(data)
    shortcuts = {w.name: w for w in workflowlibrary.saved_workflows()}
    monkeypatch.setattr(runner, '_schedule_home', lambda: None)
    assert runner.reopen(['first.pdf'], shortcuts['统一保存'])
    assert runner.folder == str(tmp_path) and not runner.beside
    assert runner.reopen(['next.pdf'], shortcuts['按项目保存'])
    assert runner.beside and not runner.folder
    assert runner.reopen([], shortcuts['统一保存'])
    assert runner.focus_output and runner.edit_requested and runner.choices[0][0] == shortcuts['统一保存'].key


def test_archive_still_opens_root_and_print_only_has_no_destination(runner, tmp_path):
    runner.independent = False
    runner._open_completed({1: tmp_path / 'A' / 'a.pdf', 2: tmp_path / 'B' / 'b.pdf'}, str(tmp_path))
    assert runner.host.opened == [str(tmp_path)]
    runner.data['output'].update(action='print', beside=True)
    assert not runner.beside
    runner.data['output']['action'] = 'both'
    assert runner.beside
