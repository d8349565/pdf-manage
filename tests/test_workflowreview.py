"""Exercise the native review window with generated, local PDFs only."""
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pymupdf
import pytest
from PyQt6.QtCore import QThreadPool
from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget

from app.ocr.naming import parse_profiles
from app.output import OperationCancelled
from app.pdfio import PdfError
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

    def create(first_only=False, *, close_on_success=False):
        dialog = WorkflowResults(owner, task, data, profiles, first_only=first_only,
                                 close_on_success=close_on_success)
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
    dialog.skip.click()
    dialog._jump(batch.two['id'])
    dialog.skip.click()
    assert dialog.finish.isHidden() and not batch.root.exists() and not batch.opened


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
    dialog = batch.create(close_on_success=True)
    dialog.fields['Number'].setText('A01')
    dialog._jump(batch.two['id'])
    assert not dialog.save.isEnabled()
    dialog._jump(batch.one['id'])
    assert dialog.fields['Number'].text() == 'A01'
    dialog.skip.click()
    assert dialog.save.isEnabled()
    dialog.save.click()
    assert set(dialog.written) == {batch.two['id']}
    assert not batch.opened and dialog.focused == batch.one['id']
    dialog.skip.click()
    assert not dialog.save.isEnabled()
    dialog.apply.click()
    dialog.save.click()
    assert (batch.root/'A01.pdf').is_file()
    assert not dialog.isVisible() and not batch.opened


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


@pytest.mark.parametrize('auto_open', [True, False])
def test_final_skip_waits_for_explicit_finish(batch, auto_open):
    batch.data['output']['open'] = auto_open
    batch.one['item'] = replace(batch.one['item'], values=(('ID', ''),))
    dialog = batch.create(close_on_success=True)
    dialog.save.click()
    assert set(dialog.written) == {batch.two['id']}
    assert not batch.opened and dialog.finish.isHidden()
    dialog.skip.click()
    assert dialog.isVisible() and dialog.finish.isVisible() and not batch.opened
    assert [r['id'] for r in dialog.model.visible] == [batch.one['id']]
    dialog.finish.click()
    assert not dialog.isVisible() and dialog.result() == dialog.DialogCode.Accepted
    assert list(batch.root.iterdir()) == [batch.root/'0018.pdf']
    assert batch.opened == ([str(batch.root)] if auto_open else [])


@pytest.mark.parametrize('auto_open', [True, False])
@pytest.mark.parametrize('restore', [True, False])
def test_manual_folder_open_counts_once_even_after_restoring(batch, auto_open, restore):
    batch.data['output']['open'] = auto_open
    dialog = batch.create(close_on_success=True)
    dialog.skip.click()
    dialog.save.click()
    assert not batch.opened and dialog.open_button.isEnabled()
    dialog.open_button.click()
    dialog.open_button.click()
    assert batch.opened == [str(batch.root)] and not dialog.open_button.isEnabled()
    if restore:
        dialog.skip.click()
        assert not dialog.open_button.isEnabled()
        dialog.save.click()
    else:
        dialog.finish.click()
    assert dialog.result() == dialog.DialogCode.Accepted and not dialog.isVisible()
    assert len(list(batch.root.glob('*.pdf'))) == (2 if restore else 1)
    assert batch.opened == [str(batch.root)]


def test_restore_duplicate_from_long_batch_only_adds_the_corrected_page(batch, tmp_path, qapp):
    source = tmp_path/('synthetic_receipts_' + 'long_'*7 + '.pdf')
    with pymupdf.open() as doc:
        for page in range(1, 51):
            sheet = doc.new_page()
            sheet.insert_text((70, 83), f'Receipt ID: {8 if page == 17 else page:04}')
            sheet.insert_text((70, 150), f'Original page: {page}')
        doc.save(source)
    batch.data['steps'].insert(2, dict(new_step('dedup'), keys=['Number']))
    rows = batch.task.prepare([str(source)], batch.data, batch.profiles, None, None)
    key, peer = rows[16]['id'], rows[7]['id']
    dialog = batch.create(close_on_success=True)
    dialog.resize(935, 630)
    dialog._jump(key)
    dialog.skip.click()
    dialog.save.click()

    def snapshot():
        return {p: (sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns) for p in batch.root.iterdir()}

    before = snapshot()
    assert set(before) == {batch.root/f'{i:04}.pdf' for i in range(1, 51) if i != 17}
    assert dialog.isVisible() and not batch.opened and dialog.focused == key
    assert [r['fields']['原页范围'] for r in dialog.model.visible] == ['17']
    assert dialog.model.visible[0]['path'] == str(source)
    assert '已保存 49 份副本' in dialog.summary.text() and '已跳过 1 份' in dialog.summary.text()
    dialog.skip.click()
    qapp.processEvents()
    assert dialog.focused == key and dialog.table.currentIndex().row() == 16
    assert dialog.table.viewport().rect().contains(dialog.table.visualRect(dialog.table.currentIndex()))
    assert dialog.records[key]['peers'] == [peer] and '重复值' in dialog.records[key]['detail']
    assert dialog.records[peer]['state'] == 'done' and not dialog.save.isEnabled()
    dialog.save.click()
    assert snapshot() == before and not batch.opened
    dialog.fields['Number'].setText('0017')
    dialog.apply.click()
    assert dialog.save.isEnabled() and dialog.save.accessibleName() == '保存 1 份副本'
    assert '已完成' not in dialog.notice.text()
    dialog.save.click()
    assert dialog.result() == dialog.DialogCode.Accepted and not dialog.isVisible()
    assert batch.opened == [str(batch.root)]
    after = snapshot()
    new = batch.root/'0017.pdf'
    assert set(after) - set(before) == {new}
    after.pop(new)
    assert after == before
    with pymupdf.open(new) as doc:
        assert len(doc) == 1 and 'Original page: 17' in doc[0].get_text()


@pytest.mark.parametrize('restore', [False, True])
def test_all_skipped_can_finish_empty_or_restore_in_stages(batch, restore):
    dialog = batch.create(close_on_success=True)
    dialog.skip.click()
    dialog._jump(batch.two['id'])
    dialog.skip.click()
    assert dialog.finish.isVisible() and not dialog.open_button.isEnabled()
    assert len(dialog.model.visible) == 2 and not batch.root.exists() and not batch.opened
    if restore:
        dialog.table.setCurrentIndex(dialog.model.index(1, 0))
        dialog.skip.click()
        dialog.save.click()
        assert dialog.isVisible() and not batch.opened and dialog.focused == batch.one['id']
        assert list(batch.root.iterdir()) == [batch.root/'0018.pdf']
        dialog.skip.click()
        dialog.save.click()
        assert set(batch.root.iterdir()) == {batch.root/'0017.pdf', batch.root/'0018.pdf'}
        assert batch.opened == [str(batch.root)]
    else:
        dialog.finish.click()
        assert not batch.root.exists() and not batch.opened
    assert not dialog.isVisible() and dialog.result() == dialog.DialogCode.Accepted


@pytest.mark.parametrize('occupied', [False, True])
def test_no_manual_skip_closes_as_usual(batch, occupied):
    if occupied:
        batch.data['output']['conflict'] = 'skip'
        batch.root.mkdir()
        (batch.root/'0017.pdf').write_bytes(b'keep')
    dialog = batch.create(close_on_success=True)
    if occupied:
        assert not dialog.skip.isEnabled()
    dialog.save.click()
    assert not dialog.isVisible() and dialog.result() == dialog.DialogCode.Accepted
    assert batch.opened == [str(batch.root)] and (batch.root/'0018.pdf').is_file()
    if occupied:
        assert (batch.root/'0017.pdf').read_bytes() == b'keep'
    else:
        assert (batch.root/'0017.pdf').is_file()


def test_mixed_skips_restore_only_manual_choice_and_clear_filter(batch, tmp_path):
    batch.data['output']['conflict'] = 'skip'
    batch.root.mkdir()
    occupied = batch.root/'0017.pdf'
    occupied.write_bytes(b'keep')
    extra = tmp_path/'extra.pdf'
    with pymupdf.open() as doc:
        doc.new_page().insert_text((70, 83), 'Receipt ID: 0019')
        doc.save(extra)
    one, two, _ = batch.task.prepare([batch.one['path'], str(extra)], batch.data, batch.profiles, None, None)
    dialog = batch.create(close_on_success=True)
    dialog._jump(two['id'])
    dialog.skip.click()
    dialog.filter.setCurrentIndex(dialog.filter.findData('skip'))
    dialog.filter.activated.emit(dialog.filter.currentIndex())
    assert [r['id'] for r in dialog.model.visible] == [one['id'], two['id']]
    assert dialog.finish.isHidden()
    dialog.save.click()
    assert [r['id'] for r in dialog.model.visible] == [two['id']]
    assert '已跳过 2 份' in dialog.summary.text() and '可恢复 1 份' in dialog.notice.text()
    assert (batch.root/'0019.pdf').is_file() and not batch.opened
    dialog.skip.click()
    assert not dialog.filter.currentData() and dialog.focused == two['id']
    assert dialog.skip.isEnabled() and dialog.save.isEnabled()
    dialog.save.click()
    assert occupied.read_bytes() == b'keep' and (batch.root/'0018.pdf').is_file()
    assert not dialog.isVisible() and batch.opened == [str(batch.root)]


@pytest.mark.parametrize('failure', [PdfError, OperationCancelled])
def test_restore_rechecks_permissions_and_retries_only_the_remaining_copy(batch, monkeypatch, failure):
    dialog = batch.create(close_on_success=True)
    dialog.skip.click()
    dialog.save.click()
    dialog.skip.click()
    check = batch.task.store.require_operation
    calls = []

    def interrupted(pages, operation):
        calls.append(operation)
        if len(calls) == 1:
            raise failure('interrupted')
        return check(pages, operation)

    monkeypatch.setattr(batch.task.store, 'require_operation', interrupted)
    dialog.save.click()
    assert dialog.isVisible() and dialog.finish.isHidden() and not batch.opened
    assert dialog.records[batch.one['id']]['state'] == ('cancelled' if failure is OperationCancelled else 'error')
    assert dialog.save.isEnabled() and dialog.save.accessibleName() == '重试未完成项'
    assert list(batch.root.iterdir()) == [batch.root/'0018.pdf']
    dialog.save.click()
    assert calls[:3] == ['copy', 'copy', 'modify']
    assert set(batch.root.iterdir()) == {batch.root/'0017.pdf', batch.root/'0018.pdf'}
    assert dialog.result() == dialog.DialogCode.Accepted and not dialog.cancelled
    assert batch.opened == [str(batch.root)]


def test_excluded_pages_need_explicit_consent(batch, monkeypatch):
    batch.data['steps'][0].update(mode='range', range='1')
    one, = batch.task.prepare([batch.one['path']], batch.data, batch.profiles, None, None)
    assert one['omitted'] == [1]
    dialog = batch.create(close_on_success=True)
    dialog.skip.click()
    assert [r['fields']['原页范围'] for r in dialog.model.visible] == ['1']
    dialog.skip.click()
    monkeypatch.setattr(QMessageBox, 'exec', lambda self: QMessageBox.StandardButton.No)
    dialog.save.click()
    assert not batch.root.exists() and not batch.opened
    monkeypatch.setattr(QMessageBox, 'exec', lambda self: QMessageBox.StandardButton.Yes)
    dialog.save.click()
    assert set(dialog.written) == {one['id']}
    assert list(batch.root.iterdir()) == [batch.root/'0017.pdf']


def test_changed_saved_copy_blocks_supplement_without_overwrite(batch, monkeypatch):
    dialog = batch.create(close_on_success=True)
    dialog.skip.click()
    dialog.save.click()
    existing = batch.root/'0018.pdf'
    existing.write_bytes(b'changed outside')
    dialog.skip.click()
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda parent, title, message: warnings.append(message))
    dialog.save.click()
    assert warnings and str(existing) in warnings[0]
    assert existing.read_bytes() == b'changed outside' and list(batch.root.iterdir()) == [existing]
    assert dialog.isVisible() and not batch.opened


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


@pytest.mark.parametrize('delivery', ['preview', 'direct'])
def test_skip_before_print_only_does_not_offer_file_recovery(batch, delivery):
    batch.data['output'].update(action='print', open=False)
    batch.data['output']['print'].update(delivery=delivery, printer='Test printer')
    dialog = batch.create(close_on_success=True)
    dialog.skip.click()
    assert dialog.finish.isHidden() and dialog.save.accessibleName() == '打印预览'
    dialog.save.click()
    assert dialog.result() == dialog.DialogCode.Accepted
    assert [r['state'] for r in dialog.print_rows] == ['skip', 'ok']
    assert not batch.root.exists() and not batch.opened


@pytest.mark.parametrize('delivery', ['preview', 'direct'])
def test_final_skip_continues_to_print_preview_after_partial_success(batch, delivery):
    batch.data['output'].update(action='both', open=False)
    batch.data['output']['print'].update(delivery=delivery, printer='Test printer')
    batch.one['item'] = replace(batch.one['item'], values=(('ID', ''),))
    dialog = batch.create(close_on_success=True)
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
