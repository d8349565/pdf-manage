"""Desktop entry points and local template lifecycle, with the HTML host offline."""
from copy import deepcopy
import json
from pathlib import Path

import pymupdf
import pytest
from PyQt6.QtCore import QMimeData, QSettings, QUrl, Qt
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QInputDialog, QMessageBox

from app import APP_SLUG, namingconfig, workflowlibrary, workflowui
from app.i18n import tr
from app.recentui import HomeTask
from app.ui import MainWindow
from app.workfloweditor import WorkflowEditor
from app.workflowui import WorkflowDialog


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def host(qapp, tmp_path, monkeypatch):
    # Keep this in-process fixture off the real desktop worker boundary.
    from app import workflowhost, workflowrun
    monkeypatch.setattr(workflowhost, 'launch', lambda owner, files, shortcut:
                        workflowrun.open_workflow(owner, files, shortcut=shortcut))
    # Keep the isolated LOCALAPPDATA from conftest: the recognition worker
    # starts a fresh interpreter and cannot inherit Python monkeypatches.
    monkeypatch.setattr(WorkflowEditor, '_start', lambda self: None)
    window = MainWindow(resume_last=False, standby=True)
    window._window_settings = QSettings(str(tmp_path / 'workflow.ini'), QSettings.Format.IniFormat)
    window.resize(1220, 800)
    window.show()
    window.activateWindow()
    qapp.processEvents()
    yield window
    for dialog in window.findChildren(WorkflowDialog):
        dialog.done(QDialog.DialogCode.Rejected)
        dialog.deleteLater()
    for tab in window._tabs:
        tab.ws.reset()
    window.close()
    window.deleteLater()
    qapp.processEvents()


@pytest.fixture
def paths(tmp_path):
    files = []
    for name in ('first.pdf', 'second.PDF'):
        path = tmp_path / name
        with pymupdf.open() as doc:
            doc.new_page().insert_text((24, 50), name)
            doc.save(path)
        files.append(path.as_posix())
    return files


def ready(dialog):
    dialog.editor.ready = True
    dialog.editor.availabilityChanged.emit()


def config(tmp_path, name, *keys):
    path = tmp_path / APP_SLUG / 'naming' / (name + '.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [dict(name=k, keywords=[k], filenamePattern='{' + k + '}',
                    fields=[dict(key=k)]) for k in keys]
    path.write_text(json.dumps(payload), encoding='utf-8')
    return path


def add_reader(dialog, *, rename=False):
    data = workflowui.workflow.template()
    data['steps'].append(workflowui.workflow.new_step('read'))
    if rename:
        data['steps'].append(dict(workflowui.workflow.new_step('rename'), use_profile=True))
    dialog.editor.set_data(data)
    dialog.changed()


def bind(dialog, monkeypatch, path, *, rotate=True, replace=True):
    def choose(picker):
        picker.set_path(str(path))
        picker.auto_rotate.setChecked(rotate)
        picker.accept()
        return picker.result()

    reply = QMessageBox.StandardButton.Yes if replace else QMessageBox.StandardButton.No
    monkeypatch.setattr(QMessageBox, 'question', lambda *args, **kwargs: reply)
    monkeypatch.setattr(workflowui._ProfileDialog, 'exec', choose)
    dialog.editor.chooseProfile.emit()


def test_home_menu_and_command_search_open_same_dialog(host, qapp, monkeypatch):
    opened = []
    monkeypatch.setattr(WorkflowDialog, 'exec', lambda self: opened.append((self.parent(), self.paths)))
    task = next(t for t in host.findChildren(HomeTask) if t.task == 'workflow')
    assert task.isVisible()
    task.click()
    assert host._shortcut_actions['app.workflow'] == host.workflow_action
    host.workflow_action.trigger()
    QTest.keyClick(host, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
    qapp.processEvents()
    palette = host.command_search
    assert palette.isVisible()
    palette.query.setText(tr('我的工作流'))
    assert palette.list.currentItem().data(Qt.ItemDataRole.UserRole) == 'app.workflow'
    QTest.keyClick(palette.query, Qt.Key.Key_Return)
    qapp.processEvents()
    assert not palette.isVisible()
    assert opened == [(host, [])] * 3


def test_drop_pdf_batch_preserves_order_deduplicates_and_never_runs(
        host, qapp, paths, monkeypatch):
    opened = []
    monkeypatch.setattr(WorkflowDialog, 'exec', lambda self: opened.append(list(self.paths)))
    monkeypatch.setattr(WorkflowDialog, 'start', lambda *a, **kw: pytest.fail('drop started a workflow'))
    task = next(t for t in host.findChildren(HomeTask) if t.task == 'workflow')
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(p) for p in (paths[1], paths[0], paths[1])])
    args = Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    enter = QDragEnterEvent(task.rect().center(), *args)
    task.dragEnterEvent(enter)
    assert enter.isAccepted()
    task.dropEvent(QDropEvent(task.rect().center().toPointF(), *args))
    qapp.processEvents()
    assert opened == [[paths[1], paths[0]]]
    mime.setUrls(mime.urls() + [QUrl.fromLocalFile(paths[0]+'.txt')])
    bad = QDragEnterEvent(task.rect().center(), *args)
    task.dragEnterEvent(bad)
    assert not bad.isAccepted()


def test_starter_requires_binding_and_webview_before_run(host, tmp_path, monkeypatch):
    dlg = WorkflowDialog(host)
    assert not dlg.editor.ready
    assert dlg.key == 'empty' and not dlg.source
    assert dlg.editor.entry is None and not dlg.editor.data['steps']
    ready(dlg)
    assert dlg.errors and not dlg.test_button.isEnabled() and not dlg.start_button.isEnabled()
    assert not dlg.message.fullText()
    add_reader(dlg)
    assert dlg.message.fullText() == tr('请先选择 OCR 配置或新建配置。')
    bind(dlg, monkeypatch, config(tmp_path, 'two', '回单号', '合同号'))
    reader, = dlg.editor.data['steps']
    assert reader['kind'] == 'read' and reader['profile'] == 'two.json'
    assert [p.name for p in dlg.profiles] == ['回单号', '合同号']
    assert not dlg.editor.data['output']['review_all']
    assert not dlg.errors and dlg.start_button.isEnabled() and dlg.test_button.isEnabled()
    dlg.editor.undo()
    assert dlg.errors and not dlg.start_button.isEnabled()
    dlg.editor.redo()
    assert not dlg.errors and dlg.start_button.isEnabled()
    dlg.editor.ready = False
    dlg.editor.availabilityChanged.emit()
    assert not dlg.start_button.isEnabled() and not dlg.test_button.isEnabled()


def test_save_reopen_and_copy_keep_template_not_runtime_data(
        host, tmp_path, paths, monkeypatch):
    dlg = WorkflowDialog(host, paths)
    ready(dlg)
    add_reader(dlg)
    host._window_settings.setValue('split/autoRotate', True)
    path = config(tmp_path, 'forms', '编号')
    bind(dlg, monkeypatch, path, rotate=False)
    assert host._window_settings.value('split/autoRotate', type=bool) is True
    assert not dlg.editor.data['steps'][0]['rotate']
    assert not dlg.errors
    root = tmp_path / 'result'
    dlg.root.setText(str(root))
    names = iter(('Archive', 'Copy'))
    monkeypatch.setattr(QInputDialog, 'getText', lambda *a, **kw: (next(names), True))
    assert dlg.save()
    first = dlg.source
    assert first.parent == tmp_path / APP_SLUG / 'workflows'
    original = first.read_text(encoding='utf-8')
    assert all(Path(p).name not in original for p in paths)
    assert json.loads(original)['output']['root'] == ''
    assert not dlg.dirty()
    reopen = WorkflowDialog(host)
    ready(reopen)
    assert reopen.source == first and not reopen.paths and not reopen.root.text()
    assert reopen.editor.data == dlg.editor.data and reopen.start_button.isEnabled()
    reopen.editor.data['output']['remember'] = True
    reopen.root.setText(str(root))
    reopen.changed()
    assert reopen.save(copy=True)
    assert first != reopen.source and first.read_text(encoding='utf-8') == original
    saved_copy = WorkflowDialog(host)
    assert saved_copy.source == reopen.source and saved_copy.root.text() == str(root)
    assert saved_copy.editor.data['name'] == 'Copy' and not saved_copy.paths
    saved_copy.change_template('empty')
    assert not saved_copy.editor.data['steps'] and not saved_copy.source
    assert not saved_copy.start_button.isEnabled()


def test_changed_or_missing_config_never_falls_back_and_requires_rebinding(
        host, monkeypatch, tmp_path):
    path = config(tmp_path, 'forms', '编号')
    dlg = WorkflowDialog(host)
    ready(dlg)
    add_reader(dlg, rename=True)
    dlg.editor.data['steps'][1].update(use_profile=False, pattern='{编号}')
    bind(dlg, monkeypatch, path)
    dlg.editor.data['output']['review_all'] = False
    monkeypatch.setattr(QInputDialog, 'getText', lambda *a, **kw: ('Archive', True))
    assert dlg.save()
    profile, rename = dlg.editor.data['steps']
    old_digest = profile['digest']
    config(tmp_path, 'forms', '流水号')
    config(tmp_path, 'other', '编号')
    dlg._profiles(force=True)
    dlg.changed()
    assert dlg.errors and not dlg.test_button.isEnabled() and not dlg.profiles
    reopened = WorkflowDialog(host)
    ready(reopened)
    assert reopened.errors and not reopened.start_button.isEnabled()
    bind(reopened, monkeypatch, path)
    read, current = reopened.editor.data['steps']
    assert read['digest'] != old_digest
    assert current['pattern'] == rename['pattern'] == '{编号}'
    assert current['id'] in reopened.errors
    assert not reopened.start_button.isEnabled()
    assert not reopened.editor.data['output']['review_all']
    read['mapping'] = {'0': {'流水号': '编号'}}
    reopened.changed()
    assert not reopened.errors and reopened.start_button.isEnabled()
    path.unlink()
    reopened._profiles(force=True)
    reopened.changed()
    assert read['id'] in reopened.errors and not reopened.profiles
    assert not reopened.start_button.isEnabled() and not reopened.test_button.isEnabled()


def test_archive_starter_uses_only_bound_types_and_is_undoable(host, tmp_path, monkeypatch):
    dlg = WorkflowDialog(host)
    ready(dlg)
    dlg.load('file')
    reader, group = dlg.editor.data['steps']
    assert not group['branches'] and set(dlg.errors) == {reader['id']}
    bind(dlg, monkeypatch, config(tmp_path, 'forms', 'Receipt', 'Contract'))
    assert not dlg.errors and dlg.editor.can_undo
    routes = dlg.editor.data['steps'][1]['branches']
    assert [b['name'] for b in routes] == ['Receipt', 'Contract']
    assert routes[0]['steps'][0]['id'] != routes[1]['steps'][0]['id']
    for route in routes:
        assert route['rules'] == [dict(key='类型', op='eq', value=route['name'])]
        rename, folder = route['steps']
        assert rename['use_profile'] and folder['pattern'] == '{类型}'
    dlg.editor.undo()
    assert not dlg.editor.data['steps'][1]['branches']
    dlg.editor.redo()
    assert dlg.editor.data['steps'][1]['branches'] == routes


def test_archive_entry_can_start_without_samples_and_preserves_a_single_path(host, tmp_path):
    config(tmp_path, 'single', 'Receipt')
    dlg = WorkflowDialog(host)
    ready(dlg)
    dlg._entry_action('start')
    dlg._entry_action('pick', 0)
    dlg._entry_action('archive')
    assert dlg.editor.entry is None and not dlg.paths and dlg.dirty()
    assert [s['kind'] for s in dlg.editor.data['steps']] == ['read', 'rename', 'folder']
    assert not dlg.errors and not dlg.source


def test_output_settings_from_home_save_with_the_selected_flow(host, tmp_path, monkeypatch):
    from app import workflowrun
    data = workflowui.workflow.template('submission')
    data['name'] = '一份一份压缩'
    path, _ = workflowlibrary.save(data)
    item, = workflowlibrary.saved_workflows()
    opened = []

    def edit(dialog):
        ready(dialog)
        assert dialog.source == path and dialog.editor.selected == 'output'
        changed = deepcopy(dialog.editor.data)
        changed['output']['beside'] = True
        dialog.editor.on_message(dict(event='change', revision=dialog.editor.revision,
                                      selected='output', data=changed))
        assert dialog.dirty() and dialog.bottom_bar.isHidden()
        dialog.editor.undo()
        assert not dialog.editor.data['output'].get('beside')
        dialog.editor.redo()
        assert dialog.editor.data['output']['beside']
        assert dialog.save()
        opened.append(dialog.key)

    monkeypatch.setattr(WorkflowDialog, 'exec', edit)
    monkeypatch.setattr(workflowrun.WorkflowRunner, 'exec', lambda _: pytest.fail('unexpected run window'))
    workflowrun.open_workflow(host, [], shortcut=item)
    assert opened == [path.name]
    assert workflowlibrary.load(path)[0]['output']['beside']
    fresh, = workflowlibrary.saved_workflows()
    runner = workflowrun.WorkflowRunner(host, choices=workflowrun._choices(fresh), shortcut=fresh)
    assert runner.beside and not runner.problem and not runner.folder
    runner.close()


def test_fixed_location_requires_a_folder_and_quick_entry_can_save_beside(host, tmp_path):
    config(tmp_path, '单据', 'Receipt')
    dlg = WorkflowDialog(host)
    ready(dlg)
    dlg.load('submission')
    dlg.editor.data['output']['remember'] = True
    dlg.changed()
    assert 'output' in dlg.errors and not dlg.save_button.isEnabled()
    dlg.root.setText(str(tmp_path))
    dlg.changed()
    assert 'output' not in dlg.errors
    dlg._entry_action('start')
    dlg._entry_action('pick', 0)
    assert dlg._entry_options(dict(mode='file', n=1, range='', rotate=False, folder=False, beside=True))
    entry, _ = dlg._entry_plan()
    assert entry['output']['beside'] and not any(s['kind'] == 'folder' for s in entry['steps'])
    assert not dlg._entry_options(dict(mode='file', n=1, range='', rotate=False, folder=True, beside=True))


def test_existing_branches_and_unsaved_source_are_not_silently_replaced(
        host, tmp_path, paths, monkeypatch):
    dlg = WorkflowDialog(host, paths)
    ready(dlg)
    dlg.load('file')
    bind(dlg, monkeypatch, config(tmp_path, 'initial', '回单', '合同'))
    step = dlg.editor.data['steps'][1]['branches'][0]['steps'][0]
    step.update(use_profile=False, pattern='{回单}')
    original = deepcopy(dlg.editor.data['steps'][1])
    bind(dlg, monkeypatch, config(tmp_path, 'docs', '自定义'), replace=False)
    assert dlg.editor.data['steps'][1] == original
    assert dlg.errors and not dlg.start_button.isEnabled()
    assert host.open_files_in_tabs([paths[0]])
    host.ws.rotate(90)
    messages = []
    monkeypatch.setattr(QMessageBox, 'information', lambda _, title, text: messages.append(text))
    assert not dlg.sources_saved() and messages
    dlg.set_paths(paths[1:])
    assert dlg.sources_saved()


def test_guided_sample_creates_a_separate_config_and_tests_selected_file(host, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio

    paths = []
    for i in (1, 2):
        path = tmp_path / f'sample-{i}.pdf'
        with pymupdf.open() as doc:
            doc.new_page().insert_text((72, 100), f'Reference: AB00{i}')
            doc.save(path)
        paths.append(str(path))
    dlg = WorkflowDialog(host, paths)
    ready(dlg)
    add_reader(dlg, rename=True)
    original = config(tmp_path, 'original', 'Ref')
    before = original.read_bytes()
    bind(dlg, monkeypatch, original)
    monkeypatch.setattr(QInputDialog, 'getText', lambda *args, **kw: ('New', True))
    events = []
    monkeypatch.setattr(dlg.editor, 'post', events.append)

    def create(studio):
        assert not studio.path and not studio.profile['fields']
        assert studio.pages[0].source_path == paths[1]
        studio.quick_label.setText('Reference')
        studio._add_label()
        assert studio.name_preview.fullText() == 'AB002.pdf'
        studio.apply_workflow()
        return studio.result()

    monkeypatch.setattr(NamingStudio, 'exec', create)
    dlg.editor.on_message(dict(event='newProfile', revision=dlg.editor.revision, sample=1))
    step, rename = dlg.editor.data['steps']
    assert step['profile'] == 'New.json' and rename['use_profile']
    assert dlg.profiles[0].template == '{Reference}'
    assert original.read_bytes() == before
    assert dlg.paths == paths
    dlg.root.setText(str(tmp_path / 'destination'))
    dlg.editor.on_message(dict(event='testProfile', revision=dlg.editor.revision, sample=1))
    response = events[-1]
    assert response['event'] == 'trial' and response['name'] == 'AB002.pdf'
    assert response['sample'] == 1 and response['image'] and not response['issue']
    assert str(tmp_path) not in json.dumps(response, ensure_ascii=False)
    assert not (tmp_path / 'destination').exists()
    dlg.set_paths(list(reversed(paths)))
    assert dlg.editor.sample == 0


def wait_for_sample(studio):
    for _ in range(200):
        if studio.sample is not None and not studio._request and not studio._timer.isActive():
            return
        QTest.qWait(10)
    pytest.fail(studio.feedback.text())


def test_first_box_creates_a_field_and_cancel_leaves_no_profile(host, paths, monkeypatch):
    from app.namingstudio import NamingStudio

    dlg = WorkflowDialog(host, paths)
    ready(dlg)
    add_reader(dlg)
    before = deepcopy(dlg.editor.data)

    def draw(studio):
        studio.show()
        monkeypatch.setattr(studio, '_choose_field', lambda area: ('Ref', 'value'))
        studio._begin_box()
        studio.box_changed(-1, dict(x=.01, y=.01, width=.30, height=.13))
        wait_for_sample(studio)
        assert studio.profile['fields'][0]['extractionMode'] == 'region'
        assert studio.sample.values[0][1] == Path(paths[0]).name
        assert studio.profile['regions'][0]['fieldKey'] == studio.profile['fields'][0]['key']
        studio.reject()
        return studio.result()

    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(NamingStudio, 'exec', draw)
    dlg.editor.on_message(dict(event='newProfile', revision=dlg.editor.revision, sample=0))
    assert dlg.editor.data == before


def test_workflow_draw_and_reorder_then_test_saved_profile(host, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio
    from app.namingpreview import fractions
    from PyQt6.QtCore import QRectF

    path = tmp_path / 'input.pdf'
    rects = []
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=500)
        for i, (prefix, value) in enumerate([('Date', '2026/02/03'), ('Org', 'Acme'), ('Reference', '00071')]):
            page.insert_text((48, 90+80*i), prefix+':'+value, fontsize=16)
            rect = page.search_for(value)[0]
            rects.append(QRectF(rect.x0/400, rect.y0/500, rect.width/400, rect.height/500))
        doc.save(path)
    dlg = WorkflowDialog(host, [str(path)])
    ready(dlg)
    add_reader(dlg, rename=True)
    events = []
    monkeypatch.setattr(dlg.editor, 'post', events.append)
    monkeypatch.setattr(QInputDialog, 'getText', lambda *a, **kw: ('NewLayout', True))
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **kw: QMessageBox.StandardButton.Yes)

    def draw(studio):
        studio.show()
        QApplication.processEvents()
        studio.auto_rotate.setChecked(False)
        preview = studio.preview
        assert preview.direct
        choices = iter([None, ('Date', 'date'), ('Org', 'entity'), ('ID', 'identifier')])
        monkeypatch.setattr(studio, '_choose_field', lambda area: next(choices))
        studio.box_changed(-1, fractions(rects[0]))
        assert not studio.profile['fields'] and not studio.history
        for i, rect in enumerate(rects):
            area = preview.scaled(rect, preview.paper())
            QTest.mousePress(preview.viewport(), Qt.MouseButton.LeftButton, pos=area.topLeft().toPoint())
            QTest.mouseMove(preview.viewport(), area.bottomRight().toPoint())
            QTest.mouseRelease(preview.viewport(), Qt.MouseButton.LeftButton, pos=area.bottomRight().toPoint())
            assert len(studio.profile['fields']) == i+1
        wait_for_sample(studio)
        assert studio.name_preview.fullText() == '2026-02-03_Acme_00071.pdf'
        sample = studio.sample
        c = studio.composer
        assert c.track.height() >= c.chips[0].height() > 16
        assert c.strip.width() >= sum(w.width() for w in c.chips)
        c.move_chip(2, 0)
        assert studio.name_preview.fullText() == '00071_2026-02-03_Acme.pdf'
        c.separator.lineEdit().selectAll()
        QTest.keyClicks(c.separator.lineEdit(), '--')
        assert studio.name_preview.fullText() == '00071--2026-02-03--Acme.pdf'
        assert studio.sample is sample and not studio._timer.isActive()
        studio.undo.click()
        assert studio.sample is sample and studio.name_preview.fullText() == '00071-2026-02-03-Acme.pdf'
        studio.redo.click()
        assert studio.name_preview.fullText() == '00071--2026-02-03--Acme.pdf'
        c.set_separator('')
        assert studio.name_preview.fullText() == '000712026-02-03Acme.pdf'
        c.set_separator(' · ')
        assert studio.name_preview.fullText() == '00071 · 2026-02-03 · Acme.pdf'
        studio.apply_workflow()
        return studio.result()

    monkeypatch.setattr(NamingStudio, 'exec', draw)
    dlg.editor.on_message(dict(event='newProfile', revision=dlg.editor.revision, sample=0))
    assert dlg.editor.data['steps'][1]['use_profile']
    assert dlg.profiles[0].template == '{ID} · {Date} · {Org}'
    dlg.root.setText(str(tmp_path / 'out'))
    dlg.editor.on_message(dict(event='testProfile', revision=dlg.editor.revision, sample=0))
    assert events[-1]['name'] == '00071 · 2026-02-03 · Acme.pdf'
    assert not (tmp_path / 'out').exists()


def test_filename_composer_preserves_custom_text_and_order(qapp):
    from app.namingcomposer import FilenameComposer, append_token, remove_token
    from app.ui import ElidedTitleLabel
    from app.workflow import valid_field_key

    c = FilenameComposer(ElidedTitleLabel())
    c.changed.connect(c.display)
    c.display('Pre-{A}_{B} · {C}-post')
    c.move_chip(0, 2)
    assert c.parts == ['Pre-', 'B', '_', 'C', ' · ', 'A', '-post']
    c.set_separator('+')
    assert c.parts == ['Pre-', 'B', '+', 'C', '+', 'A', '-post']
    QTest.keyClick(c.chips[2], Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    assert c.parts[1::2] == ['B', 'A', 'C']
    assert remove_token('P-{A}_{B}_{C}-S', 'B') == 'P-{A}_{C}-S'
    assert remove_token('{A} · {B}', 'A') == '{B}'
    assert remove_token('{A}_{A}', 'A') == '{原文件名}'
    assert append_token('{原文件名}', 'Org', '--') == '{Org}'
    assert append_token('{Org}', 'ID', '--') == '{Org}--{ID}'
    assert valid_field_key('项目名称')
    assert not any(map(valid_field_key, ['', '原文件名', '类型', '年月', '页数', '{日期}', '序号']))
    c.separator.lineEdit().selectAll()
    QTest.keyClicks(c.separator.lineEdit(), '/*|?')
    assert c.delimiter == '+'
    c.close()
    c.deleteLater()


def test_preview_preserves_branch_rules_and_rejects_unknown_samples(host, tmp_path, paths, monkeypatch):
    dlg = WorkflowDialog(host, paths)
    ready(dlg)
    dlg.load('file')
    path = config(tmp_path, 'rules', 'Receipt', 'Contract')
    bind(dlg, monkeypatch, path)
    before = deepcopy(dlg.editor.data)
    for number in (-1, len(paths), 1.0, '0', None, False):
        dlg.editor.on_message(dict(event='newProfile', revision=dlg.editor.revision, sample=number))
    assert dlg.editor.data == before
    steps = dlg.editor.data['steps']
    steps[0]['mapping'] = {'0': {'Receipt': 'No'}}
    bind(dlg, monkeypatch, path)
    assert dlg.editor.data['steps'][0]['mapping'] == {'0': {'Receipt': 'No'}}
    assert dlg.editor.data['steps'][1] == before['steps'][1]


def test_start_from_split_profile_switch_samples_and_save_new_workflow(host, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio

    files = [tmp_path / name for name in ('left.pdf', 'right.pdf', 'bad.pdf')]
    for file, code in zip(files, ('001', '002')):
        with pymupdf.open() as doc:
            for page in range(2):
                doc.new_page().insert_text((50, 60), f'ID: {code}{page}')
            doc.save(file)
    left, right, bad = (str(f) for f in files)
    src = namingconfig.create_config('Split rules', [
        dict(name='Example', filenamePattern='Doc-{ID}', fields=[
            dict(key='ID', fieldRole='identifier', anchors=['ID'], extractionMode='inline')])], False)
    digest = Path(src).read_bytes()
    namingconfig.remember_config(host._window_settings, src)
    dlg = WorkflowDialog(host, [left])
    ready(dlg)
    before = deepcopy(dlg.editor.data)
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: warnings.append(args[2]))
    monkeypatch.setattr(QInputDialog, 'getText', lambda *a, **kw: ('My copy', True))

    def choose(picker):
        assert picker.config == src and picker.starter
        assert picker.rules.item(0, 2).text() == 'Doc-{ID}'
        picker.accept()
        return picker.result()

    def drop(studio, paths):
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        args = (mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        area = studio.preview.viewport()
        enter = QDragEnterEvent(area.rect().center(), Qt.DropAction.CopyAction, *args)
        QApplication.sendEvent(area, enter)
        if not enter.isAccepted():
            return False
        ev = QDropEvent(area.rect().center().toPointF(), Qt.DropAction.CopyAction, *args)
        QApplication.sendEvent(area, ev)
        QTest.qWait(20)
        return ev.isAccepted()

    def preview(studio):
        studio.show()
        wait_for_sample(studio)
        assert studio.name_preview.fullText() == 'Doc-0010.pdf'
        studio._set_pattern('Ref-{ID}')
        assert not drop(studio, [right, 'invalid.txt'])
        assert studio.samples == [left]
        assert drop(studio, [right, right])
        wait_for_sample(studio)
        assert len(studio.samples) == 2 and studio.index == 1
        assert studio.name_preview.fullText() == 'Ref-0020.pdf'
        assert dlg.paths == [left] and dlg.editor.data == before
        studio.add_samples([bad])
        assert warnings and len(studio.samples) == 2 and studio.index == 1
        assert studio.name_preview.fullText() == 'Ref-0020.pdf'
        studio.previous_sample.click()
        wait_for_sample(studio)
        assert studio.name_preview.fullText() == 'Ref-0010.pdf'
        studio.source_mode.setCurrentIndex(studio.source_mode.findData('page'))
        studio.source_mode.activated.emit(studio.source_mode.currentIndex())
        studio.page.setValue(2)
        wait_for_sample(studio)
        assert studio._groups == [[0], [1]]
        assert studio.name_preview.fullText() == 'Ref-0011.pdf'
        studio.next_sample.click()
        wait_for_sample(studio)
        assert studio.page.value() == 1 and studio.name_preview.fullText() == 'Ref-0020.pdf'
        studio.scope_picker.setCurrentIndex(studio.scope_picker.findData('original'))
        assert studio.output_selection() == ([left], 0)
        studio.scope_picker.setCurrentIndex(studio.scope_picker.findData('current'))
        studio.apply_workflow()
        return studio.result()

    monkeypatch.setattr(NamingStudio, 'exec', preview)
    monkeypatch.setattr(workflowui._ProfileDialog, 'exec', choose)
    dlg.editor.on_message(dict(event='startFromProfile', revision=dlg.editor.revision))
    assert not dlg.source and dlg.dirty() and not dlg.errors
    split, read, rename = dlg.editor.data['steps']
    assert split['kind'] == 'split' and split['mode'] == 'page'
    assert read['profile'] == 'My copy.json' and rename['use_profile']
    assert list(map(Path, dlg.paths)) == [files[1]]
    assert host._window_settings.value('split/profile') == Path(src).name and Path(src).read_bytes() == digest
    assert dlg.save()
    other = WorkflowDialog(host)
    assert other.editor.data['steps'][0] == split
    assert other.profiles[0].template == 'Ref-{ID}'
    assert not other.paths and other.editor.data['steps'][2]['use_profile']


def test_abandon_sample_does_not_replace_the_active_flow_or_files(host, tmp_path, paths, monkeypatch):
    from app.namingstudio import NamingStudio

    src = config(tmp_path, 'sample', 'first')
    namingconfig.remember_config(host._window_settings, str(src))
    dlg = WorkflowDialog(host, paths[:1])
    ready(dlg)
    before = deepcopy(dlg.editor.data)

    def cancel(studio):
        studio.show()
        studio.add_samples(paths[1:])
        assert studio.index == 1
        studio.reject()
        return studio.result()

    def choose(picker):
        picker.accept()
        return picker.result()

    monkeypatch.setattr(NamingStudio, 'exec', cancel)
    monkeypatch.setattr(workflowui._ProfileDialog, 'exec', choose)
    dlg.start_from_profile()
    assert dlg.editor.data == before and dlg.paths == paths[:1] and not dlg.dirty()


def test_start_screen_preselects_rules_and_drops_pdf_directly_to_preview(host, paths, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio
    path = config(tmp_path, 'Existing', 'first')
    namingconfig.remember_config(host._window_settings, str(path))
    dlg = WorkflowDialog(host)
    ready(dlg)
    dlg._entry_action('start')
    assert dlg.editor.entry['names'] == ['Existing']
    assert dlg.editor.entry['selected'] == 0
    assert dlg.top_bar.isHidden() and dlg.bottom_bar.isHidden()
    seen = []

    def preview(studio):
        seen.append(studio.pages[0].source_path)
        assert studio.path == str(path) and studio.settings.starter
        studio.apply_workflow()
        return studio.result()

    monkeypatch.setattr(NamingStudio, 'exec', preview)
    dlg._receive_pdfs([paths[0], paths[0]])
    assert list(map(Path, seen)) == [Path(paths[0])]
    assert dlg.editor.entry['samples'] == [Path(paths[0]).name]
    assert dlg.top_bar.isHidden() and not dlg.paths
    data, _ = dlg._entry_plan()
    assert next(s for s in data['steps'] if s['kind'] == 'rename')['use_profile']


def test_save_to_home_uses_displayed_settings_without_changing_the_open_draft(
        host, tmp_path, monkeypatch):
    config(tmp_path, 'Forms', 'Receipt', 'Invoice')
    dlg = WorkflowDialog(host)
    ready(dlg)
    add_reader(dlg, rename=True)
    original = deepcopy(dlg.editor.data)
    dlg._entry_action('start')
    settings = dict(mode='count', n=2, range='', rotate=False, folder=True)
    monkeypatch.setattr(QInputDialog, 'getText', lambda *args, **kw: ('My receipts', True))
    dlg._entry_action('pin', options=settings)
    assert dlg.editor.entry['saved'] == 'My receipts'
    path, = workflowlibrary.files()
    data, _ = workflowlibrary.load(path)
    split, reader, routes = data['steps']
    assert split['mode'] == 'count' and split['n'] == 2
    assert not reader['rotate'] and len(routes['branches']) == 2
    assert workflowlibrary.on_home(host._window_settings, path)
    dlg._entry_action('done')
    assert dlg.editor.data == original and dlg.dirty()


def test_estimate_by_selected_scope_and_bad_file_message(paths, tmp_path):
    from threading import Event
    from app.workflownaming import _estimate
    from app.workflowjobs import source_message
    from app.pdfio import PdfError
    src = {'mode': 'page', 'n': 2, 'range': ''}
    assert _estimate(paths, src, {paths[0]: 3}, Event()) == (4, 0)
    assert _estimate(paths, dict(src, mode='count'), {paths[0]: 3}, Event()) == (3, 0)
    bad = tmp_path / 'bad.pdf'
    bad.write_bytes(b'incomplete')
    assert _estimate([paths[0], str(bad)], src, {paths[0]: 3}, Event()) == (3, 1)
    message = source_message(str(bad), PdfError('无法打开：Failed to open stream'))
    assert 'bad.pdf' in message and 'Failed' not in message


def test_field_picker_layout_keyboard_and_custom_validation(qapp):
    from PyQt6.QtCore import QRect
    from PyQt6.QtWidgets import QLabel
    from app.workflowfields import FieldPicker

    area = QRect(180, 240, 180, 30)
    owner = QDialog()
    owner.show()
    picker = FieldPicker(owner, area, {'日期', '单位', '编号'}, {'编号': 'A'*80})
    picker.show()
    QTest.qWait(30)
    title = picker.findChild(QLabel, 'pickerHeading')
    assert title.height() >= title.fontMetrics().height()
    assert all(button.isEnabled() and button.height() >= 40 for button in picker.buttons)
    assert picker.name.height() == picker.add.height()
    assert picker.bounds.contains(picker.geometry())
    picker.buttons[2].click()
    assert picker.confirmation.isVisible() and picker.result() == 0
    picker.back.click()
    assert picker.choice is None
    for key in ('', '日期', '{编号}', '原文件名'):
        picker.name.setText(key)
        picker.add.click()
        assert picker.error.isVisible() and picker.result() == 0
    picker.name.setText('来源')
    QTest.keyClick(picker.name, Qt.Key.Key_Return)
    assert picker.result() and picker.choice == ('来源', 'value')
    fresh = FieldPicker(owner, area, set(), {})
    fresh.show()
    QTest.keyClick(fresh.buttons[0], Qt.Key.Key_Escape)
    assert not fresh.result() and not fresh.isVisible()
    owner.close()
    owner.deleteLater()


def test_picker_stays_on_screen_at_page_edges_and_negative_origins():
    from PyQt6.QtCore import QRect, QSize
    from app.workflowfields import popup_position

    for monitor in (QRect(8, 8, 1200, 710), QRect(-1660, -130, 1610, 910)):
        for point in (monitor.topLeft(), monitor.topRight(), monitor.bottomLeft(),
                      monitor.bottomRight(), monitor.center()):
            box = QRect(0, 0, 115, 30)
            box.moveCenter(point)
            size = QSize(350, 294)
            popup = QRect(popup_position(box, size, monitor), size)
            assert monitor.contains(popup)
            assert not popup.intersects(box)


def test_reassign_field_updates_only_the_draft_and_can_be_undone(host, tmp_path, monkeypatch):
    from app.namingstudio import NamingStudio

    path = tmp_path/'reference.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page(width=600, height=800)
        page.insert_text((40, 90), 'ID: 00127')
        page.insert_text((40, 250), '00086')
        doc.save(path)
    raw = [dict(name='Invoice', filenamePattern='No-{编号}', fields=[
        dict(key='编号', fieldRole='identifier', anchors=['ID'], extractionMode='inline')])]
    source = namingconfig.create_config('Receipts', raw, False)
    before = Path(source).read_bytes()
    namingconfig.remember_config(host._window_settings, source)
    dlg = WorkflowDialog(host)
    ready(dlg)
    dlg._entry_action('start')

    def edit(studio):
        studio.show()
        wait_for_sample(studio)
        assert studio.name_preview.fullText() == 'No-00127.pdf'
        original = deepcopy(studio.data)
        monkeypatch.setattr(studio, '_choose_field', lambda _: ('编号', 'replace'))
        studio.box_changed(-1, dict(x=.05, y=.26, width=.3, height=.08))
        wait_for_sample(studio)
        assert studio.name_preview.fullText() == 'No-00086.pdf'
        assert studio.profile['filenamePattern'] == 'No-{编号}' and len(studio.profile['fields']) == 1
        studio.box_changed(-1, dict(x=.04, y=.25, width=.36, height=.1))
        wait_for_sample(studio)
        assert len(studio.profile['regions']) == 1
        studio.undo.click()
        studio.undo.click()
        wait_for_sample(studio)
        assert studio.data == original and studio.name_preview.fullText() == 'No-00127.pdf'
        studio.reject()
        return 0

    monkeypatch.setattr(NamingStudio, 'exec', edit)
    dlg._receive_pdfs([str(path)])
    assert Path(source).read_bytes() == before and not dlg.paths
