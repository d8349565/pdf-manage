"""Per-source workflow output, using only PDFs created for these tests."""
from copy import deepcopy
import os
from pathlib import Path

import pymupdf
import pytest

from app import workflow, workflowlibrary
from app.pdfio import PdfError
from app.workflowcommit import commit_pending
from app.workflowjobs import WorkflowBatch


@pytest.fixture
def batch():
    job = WorkflowBatch()
    try:
        yield job
    finally:
        job.close()


def sources(tmp_path, subfolder=''):
    files = [tmp_path / company / subfolder / '申报表.pdf' for company in ('甲公司', '乙公司')]
    for index, path in enumerate(files):
        path.parent.mkdir(parents=True)
        with pymupdf.open() as doc:
            doc.new_page().insert_text((72, 80), f'Company {index}')
            doc.save(path)
    return files


def submission():
    data = workflow.template('submission')
    data['output'].update(beside=True, root='')
    return data


def test_round_trip_location_policy_without_private_paths(tmp_path):
    from app import workflowtemplates
    data = submission()
    data['output'].update(remember=True, root=str(tmp_path / 'private'))
    path, _ = workflowlibrary.save(data)
    saved, _ = workflowlibrary.load(path)
    assert saved['output']['beside'] and not saved['output']['remember']
    assert not saved['output']['root'] and 'private' not in path.read_text('utf-8')
    item, = workflowlibrary.saved_workflows()
    assert item.step_labels[-1] == '各自原文件夹'
    assert '保存到「申报材料」' not in item.summary
    shared = tmp_path / 'compress.workflow.json'
    workflowtemplates.export(saved, shared)
    imported = workflowtemplates.read(shared).data
    assert imported['output']['beside'] and not imported['output']['root']
    assert 'private' not in shared.read_text('utf8')
    assert imported['steps'][1]['pattern'] == '申报材料'
    del data['output']['beside']
    assert workflowlibrary.definition(data)['output']['root'] == str(tmp_path / 'private')
    data['output']['beside'] = 'false'
    with pytest.raises(ValueError):
        workflowlibrary.definition(data)


def test_beside_copies_use_their_own_folders_and_retry_only_failures(batch, tmp_path):
    files = sources(tmp_path)
    originals = [p.read_bytes() for p in files]
    data = submission()
    before = deepcopy(data)
    records = batch.prepare(files, data, (), None, None)
    rows = workflow.plan(data, records, exists=os.path.lexists)
    expected = [p.with_name('申报表_压缩.pdf') for p in files]
    assert [Path(row['dest']) for row in rows] == expected
    assert all(not row['folders'] for row in rows)
    assert data == before and workflowlibrary.definition(data)['output']['beside'] is True
    assert data['steps'][-1]['kind'] == 'folder'

    def run(parent, title, task, **kwargs):
        return task(lambda *_: None, None)

    # A second writer claimed the destination between planning and commit.
    expected[1].write_bytes(b'occupied')
    done, errors = {}, {}
    assert commit_pending(None, batch, rows, '', done, errors, run=run)
    assert list(done) == [rows[0]['id']] and list(errors) == [rows[1]['id']]
    assert expected[1].read_bytes() == b'occupied'
    retry = workflow.plan(data, records, exists=os.path.lexists)
    assert commit_pending(None, batch, retry, '', done, errors, run=run)
    assert not errors and expected[1].read_bytes() == b'occupied'
    expected[1] = expected[1].with_name('申报表_压缩 (2).pdf')
    assert list(map(Path, done.values())) == expected
    assert [p.read_bytes() for p in files] == [p.read_bytes() for p in expected] == originals
    assert all(not entry.is_dir() for p in files for entry in p.parent.iterdir())
    assert not list(files[0].parent.glob('*(2).pdf'))


def test_beside_cannot_redirect_to_another_source_or_create_folders(batch, tmp_path):
    first, second = sources(tmp_path)
    data = submission()
    row, _ = workflow.plan(data, batch.prepare([first, second], data, (), None, None))
    forged = dict(row, path=str(second), dest=str(second.parent / row['name']))
    nested = dict(row, folders=('nested',), dest=str(first.parent / 'nested' / row['name']))
    for changed in (forged, nested):
        with pytest.raises(ValueError):
            batch.save(changed, '', None, None)
    with pytest.raises(PdfError):
        batch.save(dict(row, name=first.name, dest=str(first)), '', None, None)
    first.write_bytes(b'changed during processing')
    with pytest.raises(PdfError, match='发生变化'):
        batch.save(row, '', None, None)
    assert list(first.parent.iterdir()) == [first] and list(second.parent.iterdir()) == [second]


@pytest.mark.parametrize('conflict, status', [('skip', 'skip'), ('review', 'review'), ('number', 'ok')])
def test_beside_keeps_conflict_policy_local_to_each_folder(batch, tmp_path, conflict, status):
    files = sources(tmp_path)
    files[0].with_name('申报表_压缩.pdf').write_bytes(b'occupied')
    data = submission()
    data['output']['conflict'] = conflict
    first, second = workflow.plan(data, batch.prepare(files, data, (), None, None), exists=os.path.lexists)
    assert first['status'] == status and second['status'] == 'ok'
    assert second['name'] == '申报表_压缩.pdf'
    assert first['name'] == ('申报表_压缩.pdf' if conflict == 'skip' else '申报表_压缩 (2).pdf')


def test_beside_suppresses_nested_folders_but_preserves_names_and_template(batch, tmp_path):
    first, _ = sources(tmp_path)
    data = submission()
    classify = workflow.new_step('classify')
    branch = classify['branches'][0]
    branch['rules'] = [dict(key='页数', op='gt', value='0')]
    branch['steps'] = [dict(workflow.new_step('folder'), pattern='资料'),
                       dict(workflow.new_step('rename'), pattern='已审核_{原文件名}')]
    data['steps'].append(classify)
    records = batch.prepare([first], data, (), None, None)
    row, = workflow.plan(data, records)
    assert Path(row['dest']) == first.parent / '已审核_申报表.pdf' and not row['folders']
    edited, = workflow.plan(data, records, fixes={row['id']: {'name': '确认件'}})
    assert Path(edited['dest']) == first.parent / '确认件.pdf'

    # Switching the saved recipe back to a fixed folder restores its folder rules.
    folder = tmp_path / 'archive'
    saved = workflowlibrary.definition(data)
    saved['output'].update(root=str(folder), remember=True, beside=False)
    row, = workflow.plan(saved, batch.prepare([first], saved, (), None, None))
    target = batch.save(row, str(folder), None, None)
    assert Path(target) == folder / '申报材料' / '资料' / '已审核_申报表.pdf'


@pytest.mark.parametrize('manual', [False, True])
def test_beside_review_shows_distinct_sources_and_only_opens_on_request(batch, tmp_path, monkeypatch, manual):
    from PyQt6.QtWidgets import QApplication, QWidget
    from app import batchresults
    from app.workflowreview import WorkflowResults

    app = QApplication.instance() or QApplication([])
    files = sources(tmp_path, '合同')
    data = submission()
    data['output']['review_all'] = True
    batch.prepare([*files, tmp_path / 'missing.pdf'], data, (), None, None)
    shown = []
    monkeypatch.setattr(batchresults, 'show_outputs', lambda parent, paths: shown.append(list(paths)))
    parent = QWidget()
    parent.host = parent
    dialog = WorkflowResults(parent, batch, data, (), close_on_success=True)
    try:
        dialog.show()
        app.processEvents()
        labels = [r['source_label'] for r in dialog.model.visible[:2]]
        assert labels == [str(p.relative_to(tmp_path)) for p in files]
        assert '各自原文件夹' in dialog.result_summary.text()
        dialog.skip.click()  # Missing third input is initially selected.
        dialog.save.click()
        assert dialog.finish.isVisible() and dialog.open_button.isEnabled()
        assert dialog.open_button.accessibleName() == '查看结果'
        assert not shown
        if manual:
            dialog.open_button.click()
        dialog.finish.click()
        expected = [str(p.with_name('申报表_压缩.pdf')) for p in files]
        assert list(dialog.written.values()) == expected
        assert shown == ([expected] if manual else [])
    finally:
        dialog.preview.shutdown()
        dialog.hide()
        dialog.deleteLater()
        parent.deleteLater()
        app.processEvents()
