"""End-to-end PDF and template checks use generated files in the isolated test directory."""
from copy import deepcopy
import json
import os
from pathlib import Path

import pymupdf
import pytest

from app import workflowcommit, workflowjobs, workflowlibrary as library
from app.namingconfig import config_directory
from app.ocr.naming import parse_profiles
from app.output import OperationCancelled
from app.pdfio import PdfError, WriteNeedsConfirmation
from app.workflow import new_step, plan, template
from app.workflowjobs import WorkflowBatch


@pytest.fixture
def batch():
    task = WorkflowBatch()
    try:
        yield task
    finally:
        task.close()


def pdf(path, *, count=2, **options):
    with pymupdf.open() as doc:
        for index in range(count):
            doc.new_page().insert_text((72, 80), f'Invoice ID: A00{index}')
        doc.save(path, **options)
    return str(path)


def config(root, *, read=False):
    data = template('page')
    if read:
        data['steps'].append(new_step('read'))
    data['steps'].append(new_step('rename'))
    data['output'].update(root=str(root), review_all=False)
    return data


def profile(title):
    return dict(name=title, keywords=[title], filenamePattern='{code}', fields=[
        dict(key='code', anchors=['Invoice ID'], extractionMode='inline', pattern='A[0-9]+')])


def test_preview_native_read_and_profile_override(batch, tmp_path):
    source = pdf(tmp_path / 'scan.pdf')
    data = config(tmp_path / 'out', read=True)
    profiles = parse_profiles([profile('Invoice'), profile('Second')])
    rows = batch.prepare([source, source], data, profiles, None, None, first_only=True)
    assert len(rows) == 1 and dict(rows[0]['item'].values)['code'] == 'A000'
    preview, = plan(data, rows, profiles)
    with pytest.raises(PdfError):
        batch.save(preview, tmp_path / 'out', None, None)
    assert not (tmp_path / 'out').exists()
    a, b = batch.prepare([source, source], data, profiles, None, None)
    assert batch.duplicates == [source] and a['item'].profile_index == 0
    untouched = b['item']
    batch.reread(a['id'], 1, {}, None, None)
    assert a['item'].profile_index == 1 and a['item'].profile == 'Second'
    assert b['item'] is untouched


def test_searchable_step_leaves_skipped_pages_for_naming_rotation(batch, tmp_path, monkeypatch):
    from app.ocr.contracts import OCRJobResult
    from app.ocr import named_split
    source = tmp_path / 'mixed.pdf'
    with pymupdf.open() as doc:
        for n, angle in enumerate((0, 90, 180)):
            page = doc.new_page()
            page.insert_text((72, 80), f'Invoice ID: A00{n}')
            page.set_rotation(angle)
        doc.save(source)

    def search(operation, args, report, cancel):
        assert operation == 'ocr'
        path, target, indices, options = args
        assert indices == (0, 1, 2) and options.auto_orient
        with pymupdf.open(path) as doc:
            doc[1].set_rotation(0)
            doc.save(target)
        return OCRJobResult(str(target), (1,), (0, 2), ())

    seen = []
    turn = named_split._Reader._continuation_turn
    def track(reader, ref):
        seen.append(ref.source_page)
        return turn(reader, ref)

    monkeypatch.setattr(batch.recognition, 'run', search)
    monkeypatch.setattr(named_split._Reader, '_continuation_turn', track)
    data = config(tmp_path / 'out', read=True)
    data['steps'][0] = new_step('ocr')
    row, = batch.prepare([source], data, parse_profiles([profile('Invoice')]), None, None)
    assert not row['error'] and row['item'].stem == 'A000'
    assert seen == [0, 2] and row['turns'] == {0: 0, 1: 0, 2: 180}


def test_partial_commit_retry_preserves_source_and_manual_rotation(batch, tmp_path):
    root = tmp_path / 'archive'
    data = config(root)
    data['steps'].append(new_step('folder'))
    source = pdf(tmp_path / 'source.pdf')
    before = Path(source).read_bytes()
    a, b = batch.prepare([source], data, (), None, None)
    batch.reread(b['id'], None, {1: 90}, None, None)
    first, second = plan(data, [a, b])
    path = Path(batch.save(second, root, None, None))
    assert path.parent == root / 'source' and Path(source).read_bytes() == before
    with pymupdf.open(path) as document:
        assert len(document) == 1 and document[0].rotation == 90
        assert 'A001' in document[0].get_text()
    with pytest.raises(OperationCancelled):
        batch.save(first, root, None, lambda: True)
    with pytest.raises(FileExistsError):
        batch.save(second, root, None, None)
    assert not Path(first['dest']).exists() and batch.changed_outputs() == []
    path.write_bytes(b'changed')
    assert batch.changed_outputs() == [str(path)]


def test_recheck_before_commit_and_reject_escaped_targets(batch, tmp_path, monkeypatch):
    source = pdf(tmp_path / 'source.pdf', count=1)
    root = tmp_path / 'out'
    data = config(root)
    row, = plan(data, batch.prepare([source], data, (), None, None))
    with pytest.raises(ValueError):
        batch.save(dict(row, dest=str(tmp_path / 'elsewhere' / row['name'])), root, None, None)
    with pytest.raises(ValueError):
        batch.save(dict(row, dest=str(root / '..' / row['name'])), root, None, None)
    with pytest.raises(PdfError):
        batch.save(dict(row, dest=source, name=Path(source).name), root, None, None)
    assert not root.exists()
    writer = workflowjobs.write_pdf_groups

    def change_source(*args, **kwargs):
        result = writer(*args, **kwargs)
        Path(source).write_bytes(b'changed while rendering')
        return result

    monkeypatch.setattr(workflowjobs, 'write_pdf_groups', change_source)
    with pytest.raises(PdfError):
        batch.save(row, root, None, None)
    assert not list(root.iterdir())


def test_occupied_output_and_linked_subfolder_preserve_other_files(batch, tmp_path):
    source = pdf(tmp_path / 'source.pdf', count=1)
    root = tmp_path / 'archive'
    data = config(root)
    row, = plan(data, batch.prepare([source], data, (), None, None))
    root.mkdir()
    target = Path(row['dest'])
    target.write_bytes(b'existing')
    with pytest.raises(FileExistsError):
        batch.save(row, root, None, None)
    assert target.read_bytes() == b'existing'
    child = root / 'dir'
    other = tmp_path / 'other'
    other.mkdir()
    if os.name == 'nt':
        import _winapi
        _winapi.CreateJunction(str(other), str(child))
    else:
        child.symlink_to(other, target_is_directory=True)
    with pytest.raises(ValueError):
        batch.save(dict(row, folders=('dir',), dest=str(child / row['name'])), root, None, None)
    assert not (other / row['name']).exists()


def test_missing_source_and_password_do_not_block_others(batch, tmp_path):
    source = pdf(tmp_path / 'secret.pdf', count=1, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                 owner_pw='owner', user_pw='reader', permissions=pymupdf.PDF_PERM_PRINT)
    other = pdf(tmp_path / 'ordinary.pdf', count=1)
    data = config(tmp_path / 'out')
    missing, protected, ok = batch.prepare([tmp_path / 'missing.pdf', source, other], data, (), None, None)
    assert missing['error'] and not missing['group'] and protected['need_password'] and not ok['error']
    batch.unlock(protected['id'], 'wrong', None, None)
    assert batch.records[1]['need_password']
    batch.unlock(protected['id'], 'reader', None, None)
    denied = batch.records[1]
    assert denied['error'] and not denied['need_password']
    assert batch.records[0] is missing and batch.records[2] is ok
    with pytest.raises(ValueError):
        batch.unlock(protected['id'], 'owner', None, None)
    batch.passwords[source] = 'owner'
    allowed, = batch.prepare([source], data, (), None, None)
    assert not allowed['error']


def test_unlock_only_reads_locked_source_and_preserves_order(batch, tmp_path, monkeypatch):
    paths = [pdf(tmp_path / 'first.pdf', count=1),
             pdf(tmp_path / 'locked.pdf', encryption=pymupdf.PDF_ENCRYPT_AES_256,
                 owner_pw='owner', user_pw='reader'),
             pdf(tmp_path / 'last.pdf', count=1)]
    data = config(tmp_path / 'out', read=True)
    rows = batch.prepare(paths, data, parse_profiles([profile('Invoice')]), None, None)
    first, locked, last = rows
    prior = first['item'], last['item']
    calls = []
    load = batch.store.load
    def counted(path, *args, **kwargs):
        calls.append(path)
        return load(path, *args, **kwargs)
    monkeypatch.setattr(batch.store, 'load', counted)
    with pytest.raises(OperationCancelled):
        batch.unlock(locked['id'], 'owner', None, lambda: True)
    assert rows[1] is locked
    assert batch.unlock(locked['id'], 'owner', None, None) is rows
    assert calls == [paths[1]]
    assert [row['path'] for row in rows] == [paths[0], paths[1], paths[1], paths[2]]
    assert rows[0]['item'] is prior[0] and rows[-1]['item'] is prior[1]
    assert [dict(r['item'].values)['code'] for r in rows[1:3]] == ['A000', 'A001']


def test_profile_worker_receives_first_unlock_before_retry_cache(batch, tmp_path, monkeypatch):
    from app.workflowcompute import _recognize
    source = pdf(tmp_path / 'locked.pdf', encryption=pymupdf.PDF_ENCRYPT_AES_256,
                 owner_pw='owner', user_pw='reader')
    data = config(tmp_path / 'out', read=True)
    rule = tmp_path / 'invoice.json'
    rule.write_text(json.dumps(profile('Invoice')), encoding='utf-8')
    monkeypatch.setattr(library, 'config_directory', lambda: tmp_path)
    profiles = library.bind(data['steps'][1], rule)
    calls = []

    def fields(operation, args, report, cancel):
        assert operation == 'fields'
        calls.append(len(args[3]))
        if len(args[3]) > 1:
            raise PdfError('retry parts')
        return _recognize(args, report, cancel)

    monkeypatch.setattr(batch.recognition, 'run', fields)
    locked, = batch.prepare([source], data, profiles, None, None)
    rows = batch.unlock(locked['id'], 'owner', None, None)
    assert calls == [2, 1, 1]
    assert [dict(row['item'].values)['code'] for row in rows] == ['A000', 'A001']
    assert all('password' not in row for row in rows)


def test_unlocked_invalid_range_does_not_prompt_again(batch, tmp_path):
    source = pdf(tmp_path / 'locked.pdf', count=1, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                 owner_pw='owner', user_pw='reader')
    data = config(tmp_path / 'out')
    data['steps'][0].update(mode='range', range='1-2')
    locked, = batch.prepare([source], data, (), None, None)
    denied, = batch.unlock(locked['id'], 'owner', None, None)
    assert denied['error'] and not denied['need_password']
    locked, = batch.prepare([source], data, (), None, None)
    Path(source).write_bytes(b'changed before unlock')
    changed, = batch.unlock(locked['id'], 'owner', None, None)
    assert changed['error'] and not changed['need_password']


def test_commit_pause_never_replays_success_or_persists_consent(monkeypatch, tmp_path):
    calls = []

    def save(row, root, progress, cancel, **choices):
        key = row['id']
        calls.append((key, bool(choices.get('signature'))))
        if key in ('b', 'c') and not choices.get('signature'):
            raise WriteNeedsConfirmation('confirm', 'signature')
        if key == 'd':
            raise OperationCancelled()
        return row['dest']

    def agree(parent, row, error, choices):
        choices['signature'] = True
        return row['id'] != 'c'

    monkeypatch.setattr(workflowcommit, 'run_operation',
                        lambda parent, title, work, **kw: work(lambda *a: None, lambda: False))
    monkeypatch.setattr(workflowcommit, '_confirm', agree)
    task = type('Task', (), {'save': staticmethod(save)})()
    rows = [dict(id=k, status='ok', name=k, dest=str(tmp_path / k)) for k in 'abcd']
    done, errors = {}, {}
    assert not workflowcommit.commit_pending(None, task, rows, tmp_path, done, errors)
    assert set(done) == {'a', 'b'} and set(errors) == {'c'}
    assert calls == [('a', False), ('b', False), ('b', True), ('c', False), ('d', False)]
