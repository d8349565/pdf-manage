"""Exercise the Qt/HTML workflow boundary without a browser process or user files."""
import base64
from copy import deepcopy
from hashlib import sha256
import json
import re

import pytest
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtWidgets import QApplication

from app import workflow, workfloweditor, workflowweb
from app.ocr.naming import parse_profiles


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def bridge(monkeypatch, qapp):
    app = qapp
    editor = workfloweditor.WorkflowEditor()
    editor.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    # Exercise the real message decoder and page lifecycle, stopping at the DLL.
    monkeypatch.setattr(editor, '_start', lambda: None)
    monkeypatch.setattr(editor, '_resize', lambda: None)
    posted = []
    monkeypatch.setattr(editor, 'post', lambda msg: posted.append(json.loads(json.dumps(msg))))
    editor.show()
    app.processEvents()
    editor.handle = 1
    flow = workflow.template('file')
    flow['name'] = '本机流程'
    flow['output'].update(remember=True, root='D:/private-output')
    flow['steps'][0].update(profile='规则.json', digest='f'*64)
    profiles = parse_profiles([dict(name='回单', filenamePattern='{流水号}',
                                    fields=[dict(key='流水号', anchors=['交易流水号'])])])
    editor.set_data(flow, profiles)

    def receive(event, **fields):
        editor._receive(json.dumps(dict(event=event, **fields)).encode())

    try:
        yield editor, posted, receive
    finally:
        editor.handle = None
        editor.close()
        editor.deleteLater()
        app.processEvents()


def test_failed_renderer_cannot_approve_an_old_snapshot(bridge, monkeypatch):
    editor, _, receive = bridge
    receive('ready')
    monkeypatch.setattr(workflowweb, '_release', lambda *args: None)
    receive('fatal')
    assert editor.failed and not editor.ready and not editor.flush()


def test_ready_and_validation_send_minimal_template_data(bridge):
    editor, posted, receive = bridge
    assert not posted
    receive('ready')
    reset, = posted
    assert reset['event'] == 'reset' and reset['revision'] == editor.revision
    assert reset['data']['output']['root'] == ''
    assert editor.data['output']['root'] == 'D:/private-output'
    assert set(reset['profiles'][0]['fields'][0]) == {'key', 'kind', 'required'}
    data = reset['data']
    rename = data['steps'][1]
    assert '流水号' in reset['fields'][rename['id']]
    editor.changed.connect(lambda: editor.show_errors(workflow.validate(editor.data, editor.profiles)))
    rename['pattern'] = '{未配置字段}'
    receive('change', revision=reset['revision'], data=data, selected=rename['id'])
    assert [msg['event'] for msg in posted] == ['reset', 'feedback']
    feedback = posted[-1]
    assert feedback['revision'] == reset['revision']
    assert rename['id'] in feedback['errors'] and 'data' not in feedback
    assert editor.selected == rename['id']
    assert 'private-output' not in json.dumps(posted)


def test_typing_undo_redo_preserves_host_metadata_and_rejects_stale_edits(bridge, monkeypatch):
    editor, posted, receive = bridge
    receive('ready')
    before = deepcopy(editor.data)
    rev = editor.revision
    monkeypatch.setattr(workfloweditor, 'monotonic', lambda: 100.0)
    data = deepcopy(posted[-1]['data'])
    for pattern in ('归档', '归档_{序号}'):
        data['steps'][1]['pattern'] = pattern
        receive('change', revision=rev, data=data, mergeKey='pattern')
    assert editor.can_undo and not editor.can_redo
    editor.data['name'] = '新名称'
    editor.data['output']['root'] = 'D:/updated'
    receive('undo', revision=rev)
    assert not editor.can_undo and editor.can_redo
    assert editor.data['steps'] == before['steps']
    assert editor.data['name'] == '新名称' and editor.data['output']['root'] == 'D:/updated'
    assert posted[-1]['data']['output']['root'] == ''
    receive('change', revision=rev, data=data)
    assert editor.data['steps'] == before['steps'] and editor.can_redo
    receive('redo', revision=editor.revision)
    assert editor.data['steps'][1]['pattern'] == '归档_{序号}'
    assert editor.data['output']['root'] == 'D:/updated'
    assert 'updated' not in json.dumps(posted)


def test_profile_and_root_are_only_chosen_by_host(bridge):
    editor, posted, receive = bridge
    receive('ready')
    data = deepcopy(posted[-1]['data'])
    data['output']['root'] = 'D:/replacement'
    data['name'] = 'replacement'
    read = data['steps'][0]
    read.update(profile='replacement.json', digest='1'*64, rotate=False)
    receive('change', revision=editor.revision, data=data)
    assert editor.data['name'] == '本机流程'
    assert editor.data['output']['root'] == 'D:/private-output'
    current = editor.data['steps'][0]
    assert (current['profile'], current['digest'], current['rotate']) == ('规则.json', 'f'*64, False)
    # A recreated read step cannot inherit a stale binding from the deleted one.
    read['id'] = 'fresh-reader'
    receive('change', revision=editor.revision, data=data)
    assert editor.data['steps'][0]['profile'] == editor.data['steps'][0]['digest'] == ''


def test_stale_commands_disabled_editor_and_invalid_steps(bridge):
    editor, posted, receive = bridge
    receive('ready')
    requests = []
    editor.chooseProfile.connect(lambda: requests.append('profile'))
    editor.chooseFiles.connect(lambda: requests.append('files'))
    editor.saveRequested.connect(lambda: requests.append('save'))
    for event in ('chooseFiles', 'chooseProfile', 'save'):
        receive(event)
        receive(event, revision=editor.revision-1)
    editor.setEnabled(False)
    receive('chooseFiles', revision=editor.revision)
    editor.setEnabled(True)
    assert not requests
    for event in ('chooseFiles', 'chooseProfile', 'save', 'run'):
        receive(event, revision=editor.revision)
    assert requests == ['files', 'profile', 'save']
    snapshot = deepcopy(editor.data)
    bad = deepcopy(snapshot)
    bad['steps'][1]['kind'] = 'script'
    rev = editor.revision
    receive('change', revision=rev, data=bad)
    assert editor.revision > rev and posted[-1]['event'] == 'reset'
    assert editor.data == snapshot and not editor.can_undo


def test_flush_collects_last_renderer_edit_before_native_save(bridge, monkeypatch):
    editor, posted, receive = bridge
    receive('ready')
    data = deepcopy(posted[-1]['data'])
    data['steps'][1]['pattern'] = 'final_{流水号}'
    revision = editor.revision
    commands = []

    def post(msg):
        commands.append(msg)
        if msg['event'] != 'flush':
            return
        # A delayed reply to a previous request must not release the current wait.
        QTimer.singleShot(0, lambda: receive('flushed', data=posted[0]['data'],
                                             request=msg['request'] - 1, revision=revision))
        QTimer.singleShot(0, lambda: receive('flushed', data=data, selected=data['steps'][1]['id'],
                                             request=msg['request'], revision=msg['revision']))

    monkeypatch.setattr(editor, 'post', post)
    assert editor.flush()
    assert commands[0]['event'] == 'flush' and commands[0]['revision'] == revision
    assert editor.data['steps'][1]['pattern'] == 'final_{流水号}'
    assert editor.selected == data['steps'][1]['id']
    assert editor.data['output']['root'] == 'D:/private-output'
    assert editor.can_undo


def test_local_editor_page_is_self_contained_and_hash_pinned():
    raw, captions = workflowweb.local_page()
    html = raw.decode('utf-8')
    scripts = re.findall(r'<script>(.*?)</script>', html, re.S)
    assert len(scripts) == 1 and 'window.chrome.webview' in scripts[0]
    digest = base64.b64encode(sha256(scripts[0].encode('utf-8')).digest()).decode('ascii')
    assert "script-src 'sha256-" + digest + "'" in html
    assert "default-src 'none'" in html and "base-uri 'none'" in html
    assert "frame-src 'none'" in html and "form-action 'none'" in html
    assert '<style>' in html and '<!--STYLE-->' not in html and '<!--SCRIPT-->' not in html
    assert not re.search(r'<(?:script|link|iframe|img)\s[^>]*(?:href|src)\s*=', html, re.I)
    assert '按单据类型处理' in captions and '按内容改文件名' in captions and '保存到首页' in captions


def test_file_drop_accepts_native_paths_only_and_rejects_mixed_drops(bridge, tmp_path):
    editor, posted, receive = bridge
    receive('ready')
    selected = []
    editor.filesDropped.connect(selected.append)
    path = str(tmp_path/'chosen.PDF')
    receive('pdf-drop', revision=editor.revision, paths=[path])
    receive('filesDropped', revision=editor.revision, files=[path])
    editor._receive(json.dumps('\x1ePDF\n' + path).encode('utf-8'))
    editor._receive(('\x1ePDF\n' + path + '\ninvalid.txt').encode('utf-8'))
    assert not selected and posted[-1]['event'] == 'badDrop'
    editor._receive(('\x1ePDF\n' + path).encode('utf-8'))
    assert selected == [[path]]
    editor.setEnabled(False)
    editor._receive(('\x1ePDF\n' + path).encode('utf-8'))
    assert len(selected) == 1
    assert str(tmp_path) not in json.dumps(posted)
