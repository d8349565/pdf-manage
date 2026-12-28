"""Exercise the native review window with generated, local PDFs only."""
from dataclasses import replace
from types import SimpleNamespace

import pymupdf
import pytest
from PyQt6.QtCore import QThreadPool
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from app.ocr.naming import parse_profiles
from app.workflow import new_branch, new_step, template
from app.workflowjobs import WorkflowBatch
from app.workflowreview import WorkflowResults


@pytest.fixture(scope='session')
def qapp():
    # Qt's native event filters must live on one application across GUI modules.
    return QApplication.instance() or QApplication([])


@pytest.fixture
def batch(tmp_path, monkeypatch, qapp):
    app = qapp
    monkeypatch.setattr(QMessageBox, 'question', lambda *_a, **_k: QMessageBox.StandardButton.Yes)
    opened = []
    owner = QWidget()
    owner.host = SimpleNamespace(_open_output_folder=opened.append)
    source = tmp_path/'source.pdf'
    with pymupdf.open() as doc:
        for code in ('0017', '0018'):
            doc.new_page().insert_text((70, 83), f'Receipt ID: {code}')
        doc.save(source)
    profiles = parse_profiles([dict(name='Receipt', filenamePattern='{ID}',
                                    fields=[dict(key='ID', anchors=['Receipt ID'], pattern='[0-9]+',
                                                 extractionMode='inline')])])
    data = template('page')
    data['steps'].extend([dict(new_step('read'), mapping={'0': {'ID': 'Number'}}),
                          dict(new_step('rename'), pattern='{Number}')])
    data['output'].update(root=str(tmp_path/'output'), review_all=False)
    task = WorkflowBatch()
    one, two = task.prepare([str(source)], data, profiles, None, None)
    assert not one['error'] and not two['error']
    dialogs = []

    def create(first_only=False):
        dialog = WorkflowResults(owner, task, data, profiles, first_only=first_only)
        dialogs.append(dialog)
        dialog.show()
        app.processEvents()
        return dialog

    try:
        yield SimpleNamespace(one=one, two=two, task=task, profiles=profiles, data=data,
                              create=create, opened=opened, root=tmp_path/'output')
    finally:
        for dialog in dialogs:
            dialog.reject()
            dialog.deleteLater()
        app.processEvents()
        QThreadPool.globalInstance().waitForDone(5000)
        task.close()
        owner.deleteLater()


def test_repair_then_archive_and_no_duplicate_save(batch):
    first, second = batch.one['id'], batch.two['id']
    batch.one['item'] = replace(batch.one['item'], values=(('ID', ''),), issues=(('ID', 'missing'),))
    dialog = batch.create()
    assert dialog.records[first]['status'] == 'review'
    assert dialog.records[second]['name'] == '0018.pdf'
    dialog.fields['Number'].setText('  0007  ')
    assert not dialog.save.isEnabled()
    dialog.apply.click()
    assert dialog.records[first]['name'] == '0007.pdf'
    assert dialog.save.isEnabled()
    dialog.save.click()
    assert set(dialog.written) == {first, second}
    assert not dialog.save.isEnabled()
    assert batch.opened == [str(batch.root)]
    assert set(batch.root.iterdir()) == {batch.root/'0007.pdf', batch.root/'0018.pdf'}
    dialog._save()
    assert len(list(batch.root.iterdir())) == 2
    dialog.reject()
    assert dialog.preview.closed


def test_no_name_bypass_for_business_duplicates(batch):
    batch.data['steps'].insert(2, dict(new_step('dedup'), keys=['Number']))
    batch.two['item'] = replace(batch.two['item'], values=batch.one['item'].values)
    dialog = batch.create()
    assert not dialog.save.isEnabled()
    dialog.filename.setText('file.pdf')
    dialog.name_button.click()
    assert all('duplicate' in dict(r['issues']) for r in dialog.records.values())
    assert not dialog.save.isEnabled()
    dialog.fields['Number'].setText('1001')
    dialog.apply.click()
    assert dialog.records[batch.one['id']]['name'] == 'file.pdf'
    assert dialog.records[batch.two['id']]['status'] == 'ok'
    assert not dialog.save.isEnabled()
    dialog.apply.click()
    assert dialog.save.isEnabled()


def test_trial_can_review_but_never_save(batch):
    batch.data['output']['review_all'] = True
    batch.one['item'] = replace(batch.one['item'], values=(('ID', ''),), issues=(('ID', 'missing'),))
    dialog = batch.create(first_only=True)
    assert not dialog.save.isVisible()
    dialog.fields['Number'].setText('   ')
    assert not dialog.apply.isEnabled()
    assert dialog.records[batch.one['id']]['status'] == 'review'
    dialog.fields['Number'].setText('0017')
    assert dialog.apply.isEnabled()
    dialog.apply.click()
    assert dialog.records[batch.one['id']]['status'] == 'ok'
    assert not dialog.save.isEnabled()
    dialog._save()
    assert not batch.root.exists()


def test_rotation_and_branch_ambiguity(batch):
    branches = [new_branch(name) for name in ('one', 'two')]
    for b in branches:
        b['rules'][0]['value'] = 'Receipt'
    batch.data['steps'].append(dict(new_step('classify'), branches=branches))
    dialog = batch.create()
    key = batch.one['id']
    assert dialog.records[key]['matches'] == [b['id'] for b in branches]
    dialog.route.setCurrentIndex(2)
    dialog.apply.click()
    assert dialog.records[key]['category'] == 'two'
    dialog._jump(key)
    untouched = batch.two['item']
    dialog.cw.click()
    assert batch.one['turns'][0] == 90
    assert batch.two['item'] is untouched
    assert not dialog.fixes[key].get('route')


def test_interrupted_output_retry(batch, monkeypatch):
    dialog = batch.create()
    calls = []
    save = batch.task.save

    def flaky(r, *args, **kwargs):
        calls.append(r['id'])
        if len(calls) == 2:
            raise OSError('Interrupted')
        return save(r, *args, **kwargs)

    monkeypatch.setattr(batch.task, 'save', flaky)
    dialog.save.click()
    assert len(dialog.written) == 1
    assert not batch.opened
    dialog.save.click()
    assert calls == [batch.one['id'], batch.two['id'], batch.two['id']]
    assert len(dialog.written) == 2
    assert batch.opened == [str(batch.root)]


def test_new_filename_does_not_approve_a_disk_collision(batch):
    batch.root.mkdir()
    existing = batch.root/'chosen.pdf'
    existing.write_bytes(b'keep')
    batch.data['output']['conflict'] = 'review'
    dialog = batch.create()
    dialog.filename.setText(existing.name)
    dialog.name_button.click()
    row = dialog.records[batch.one['id']]
    assert row['name'] == 'chosen (2).pdf'
    assert 'name' in dict(row['issues'])
    dialog.apply.click()
    assert dialog.records[batch.one['id']]['status'] == 'ok'
    dialog.save.click()
    assert existing.read_bytes() == b'keep'
    assert (batch.root/'chosen (2).pdf').is_file()


def test_draft_survives_row_switch_and_skip_allows_a_partial_save(batch):
    batch.data['output']['open'] = False
    dialog = batch.create()
    dialog.fields['Number'].setText('A01')
    dialog._jump(batch.two['id'])
    assert not dialog.save.isEnabled()
    dialog._jump(batch.one['id'])
    assert dialog.fields['Number'].text() == 'A01'
    dialog.skip.click()
    assert dialog.save.isEnabled()
    dialog.save.click()
    assert set(dialog.written) == {batch.two['id']}
    assert not batch.opened
    dialog._jump(batch.one['id'])
    dialog.skip.click()
    assert not dialog.save.isEnabled()
    dialog.apply.click()
    dialog.save.click()
    assert (batch.root/'A01.pdf').is_file()


def test_batch_confirmation_does_not_mark_clean_documents_as_issues(batch):
    batch.data['output']['review_all'] = True
    dialog = batch.create()
    assert all(r['status'] == 'ok' and not r['issues'] for r in dialog.records.values())
    assert dialog.apply.isHidden()
    assert dialog.save.isEnabled()
    assert not batch.root.exists()


def test_direction_approval_requires_a_new_read(batch):
    batch.one['item'] = replace(batch.one['item'], turns=((0, None),), issues=(('page 1', 'direction'),))
    dialog = batch.create()
    assert not dialog.apply.isEnabled()
    dialog._rotate(0)
    assert batch.one['turns'] == {0: 0}
    assert dialog.records[batch.one['id']]['status'] == 'ok'


def test_final_skip_opens_root_only_once_after_pending_review(batch):
    batch.one['item'] = replace(batch.one['item'], values=(('ID', ''),))
    dialog = batch.create()
    dialog.save.click()
    assert set(dialog.written) == {batch.two['id']}
    assert not batch.opened
    dialog.skip.click()
    assert batch.opened == [str(batch.root)]
    dialog._jump(batch.one['id'])
    dialog.skip.click()
    dialog.skip.click()
    assert batch.opened == [str(batch.root)]


def test_excluded_pages_need_explicit_consent(batch, monkeypatch):
    batch.one['omitted'] = [1]
    batch.task.records.pop()
    dialog = batch.create()
    monkeypatch.setattr(QMessageBox, 'exec', lambda self: QMessageBox.StandardButton.No)
    dialog.save.click()
    assert not batch.root.exists()
    monkeypatch.setattr(QMessageBox, 'exec', lambda self: QMessageBox.StandardButton.Yes)
    dialog.save.click()
    assert set(dialog.written) == {batch.one['id']}


def test_missing_id_live_preview_confirm_once_and_disk_conflict_requires_recheck(batch):
    batch.data['output']['review_all'] = True
    # The starter keeps the normal sequence pattern as a dormant fallback.
    batch.data['steps'][2].update(use_profile=True, pattern='{原文件名}_{序号}')
    batch.one['item'] = replace(batch.one['item'], values=(('ID', ''),), issues=(('ID', 'missing'),))
    key = batch.one['id']
    dialog = batch.create()
    dialog.fields['Number'].setText('0029')
    assert dialog.filename.text() == '0029.pdf' and not dialog.save.isEnabled()
    assert dialog._previewed_dest and not dialog.fixes.get(key, {}).get('confirmed')
    dialog.apply.click()
    assert dialog.records[key]['status'] == 'ok'
    assert dialog.records[key]['name'] == '0029.pdf'
    dialog._jump(batch.two['id'])
    dialog.fields['Number'].setText('0029')
    assert dialog.filename.text() == '0029.pdf'
    dialog.apply.click()
    second = dialog.records[batch.two['id']]
    assert second['name'] == '0029 (2).pdf'
    assert second['status'] == 'review' and not dialog.save.isEnabled()
    dialog.apply.click()
    assert dialog.save.isEnabled() and not batch.root.exists()


@pytest.mark.parametrize('restart', [False, True])
def test_live_preview_uses_original_sequence_on_second_item(batch, restart):
    batch.data['output']['review_all'] = True
    batch.data['steps'][2].update(pattern='{序号}_{Number}', restart=restart)
    dialog = batch.create()
    dialog._jump(batch.two['id'])
    dialog.fields['Number'].setText('0074')
    assert dialog.filename.text() == '02_0074.pdf'
    dialog.apply.click()
    assert dialog.save.isEnabled() and dialog.records[batch.two['id']]['name'] == '02_0074.pdf'


def test_final_skip_continues_to_print_preview_after_partial_success(batch):
    batch.data['output'].update(action='both', open=False)
    batch.one['item'] = replace(batch.one['item'], values=(('ID', ''),))
    dialog = batch.create()
    dialog.close_on_success = True
    dialog.save.click()
    assert set(dialog.written) == {batch.two['id']}
    dialog._jump(batch.one['id'])
    dialog.skip.click()
    assert dialog.result() == dialog.DialogCode.Accepted
    assert not batch.opened


def test_review_switches_columns_without_losing_selection_or_field_input(batch, qapp):
    dialog = batch.create()
    table = dialog.table
    dialog.resize(935, 630)
    qapp.processEvents()
    assert table.compact and table.isColumnHidden(4)
    assert table.columnWidth(0) >= 145
    assert dialog.clear_name.height() == dialog.filename.height()
    dialog.clear_name.click()
    assert not dialog.filename.text()
    dialog.fields['Number'].setText('00032')
    key = dialog.focused
    table.parentWidget().setSizes([820, 250, 260])
    dialog.resize(1510, 820)
    qapp.processEvents()
    assert not table.compact and not table.isColumnHidden(4)
    assert dialog.focused == key and dialog.fields['Number'].text() == '00032'
