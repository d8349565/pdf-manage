"""Word conversion keeps accepted outputs separate from pending work."""
from pathlib import Path

import pymupdf
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

from app import batchresults, wordui


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp, monkeypatch):
    monkeypatch.setattr(wordui, 'run_operation', lambda parent, title, work, **kwargs:
                        work(lambda *args: None, lambda: False))
    tool = wordui.WordConverterWindow(direction='pdf_to_word')
    yield tool
    tool.close()
    tool.deleteLater()


def _choose(box, caption):
    next(button for button in box.buttons() if button.text() == caption).click()


def _source(folder, name='report.pdf'):
    folder.mkdir(exist_ok=True)
    source = folder / name
    with pymupdf.open() as doc:
        doc.new_page().insert_text((40, 60), 'Example')
        doc.save(source)
    return source


def test_actual_outputs_across_folders_and_retry_after_fix(window, tmp_path, monkeypatch):
    broken = tmp_path / 'damaged.pdf'
    broken.write_bytes(b'not a pdf')
    a, b = _source(tmp_path / 'a'), _source(tmp_path / 'b')
    a.with_suffix('.docx').write_bytes(b'previous')
    numbered = a.with_name('report_1.docx')
    window.inputs = list(map(str, [broken, a, b]))
    window.rescan()
    shown, located = [], []
    monkeypatch.setattr(QMessageBox, 'exec', lambda box: _choose(box, '查看结果'))
    monkeypatch.setattr(batchresults, 'view_outputs', lambda parent, paths: shown.append(list(map(Path, paths))))
    monkeypatch.setattr(batchresults, 'reveal_output', lambda parent, path: located.append(Path(path)))
    window.convert()
    assert shown == [[numbered, b.with_suffix('.docx')]]
    assert window.start.text() == '重试未完成项'
    window.table.setCurrentCell(1, 2)
    QTest.keyClick(window.table, Qt.Key.Key_Return)
    window.browse_row_target(2)
    assert located == shown[0]
    assert window.table.item(1, 1).text() == str(numbered)

    broken.write_bytes(a.read_bytes())
    old = {file: file.stat().st_mtime_ns for file in tmp_path.rglob('*.docx')}
    window.start.click()
    assert shown[1] == [broken.with_suffix('.docx'), *shown[0]]
    assert all(file.stat().st_mtime_ns == timestamp for file, timestamp in old.items())
    assert len(list(tmp_path.rglob('*.docx'))) == 4
    assert window.start.text() == '开始转换'
    assert '成功 3' in window.summary.text()


def test_one_success_opens_its_actual_manual_folder_and_new_batch_is_clean(window, tmp_path, monkeypatch):
    broken = tmp_path / 'broken.pdf'
    broken.write_bytes(b'not a pdf')
    good = _source(tmp_path / 'good')
    single = tmp_path / 'manual' / 'chosen.docx'
    single.parent.mkdir()
    window.inputs = [str(broken), str(good)]
    window.custom_output_dir = tmp_path
    window.rescan()
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: (str(single), ''))
    window.browse_row_target(1)
    opened = []
    monkeypatch.setattr(batchresults, '_open_folder', lambda parent, folder: opened.append(Path(folder)))
    monkeypatch.setattr(QMessageBox, 'exec', lambda box: _choose(box, '打开输出文件夹'))
    window.convert()
    assert single.is_file() and opened == [single.parent]
    window.clear()
    window.inputs = [str(broken)]
    window.rescan()
    captions = []
    monkeypatch.setattr(QMessageBox, 'exec', lambda box: captions.extend(b.text() for b in box.buttons()))
    window.convert()
    assert '重试未完成项' in captions
    assert not {'打开输出文件夹', '查看结果'}.intersection(captions)
    assert '成功 0' in window.summary.text()
    window.switch_direction('word_to_pdf')
    assert not window.start.isEnabled() and window.start.text() == '开始转换'


def test_cancel_and_reorder_keep_finished_destinations(window, tmp_path, monkeypatch):
    a, b, c, d, e = [_source(tmp_path, name + '.pdf') for name in 'abcde']
    calls = []

    def convert(items, *args, **kwargs):
        calls.append(items)
        states = ['failed', 'success'] if len(calls) == 1 else ['success'] * len(items)
        return [dict(source=s, target=t, state=state, message=state)
                for (s, t), state in zip(items, states)], len(calls) == 1, ''

    monkeypatch.setattr(wordui, 'convert_batch', convert)
    monkeypatch.setattr(QMessageBox, 'exec', lambda box: _choose(box, '完成'))
    window.inputs = list(map(str, [a, b, c, d]))
    window.rescan()
    window.convert()
    assert '未处理 2' in window.summary.text()
    window.table.selectRow(2)
    window.remove_selected()
    window.inputs = list(map(str, [d, a, e, b]))
    window.rescan()
    out = tmp_path / 'retry'
    out.mkdir()
    monkeypatch.setattr(QFileDialog, 'getExistingDirectory', lambda *args: str(out))
    window.choose_output_dir()
    assert window.table.item(3, 1).text() == str(b.with_suffix('.docx'))
    window.convert()
    assert calls[1] == [(str(s), str(out / s.with_suffix('.docx').name)) for s in (d, a, e)]
    assert '成功 4' in window.summary.text()


def test_popup_retry_keeps_success_and_resolves_overwrite_collision(window, tmp_path, monkeypatch):
    a, b = _source(tmp_path / 'a'), _source(tmp_path / 'b')
    window.inputs = list(map(str, [a, b]))
    window.custom_output_dir = tmp_path
    window.rescan()
    calls = []

    def convert(items, *args, **kwargs):
        calls.append(items)
        states = ['success', 'failed'] if len(calls) == 1 else ['success']
        return [dict(source=s, target=t, state=state, message=state)
                for (s, t), state in zip(items, states)], False, ''

    def finish(box):
        if box.windowTitle() == '输出文件名冲突':
            _choose(box, '采用独立文件名')
        elif len(calls) == 1:
            window.overwrite.setChecked(True)
            _choose(box, '重试未完成项')
        else:
            _choose(box, '完成')

    monkeypatch.setattr(wordui, 'convert_batch', convert)
    monkeypatch.setattr(QMessageBox, 'exec', finish)
    window.convert()
    assert calls[1] == [(str(b), str(tmp_path / 'report.pdf.docx'))]
    assert window.table.item(0, 1).text() == str(tmp_path / 'report.docx')
    assert window.table.item(1, 1).text() == str(tmp_path / 'report.pdf.docx')
