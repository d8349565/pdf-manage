"""Prepare print sheets once for the editor, print dialog and opt-in home drop."""
from __future__ import annotations

from pathlib import Path
import re

from PyQt6.QtCore import QSignalBlocker, Qt
from PyQt6.QtGui import QPageSize
from PyQt6.QtPrintSupport import QPrinter, QPrinterInfo
from PyQt6.QtWidgets import QDialog, QLabel

from app.i18n import tr
from app.output import OperationCancelled, check_cancel
from app.pdfio import NeedPassword, PdfError
from app.printing import DUPLEX_MODES, PrintDialog, PrintOptions, _BatchPrintFile
from app.progress import FileProgress, run_operation
from app.workflowoutput import pages_for


def _name_key(entry):
    return [(1, int(v)) if v.isascii() and v.isdigit() and len(v) <= 18 else (0, v.casefold())
            for v in re.split(r'([0-9]+)', entry.name)]


class WorkflowPrintDialog(PrintDialog):
    """Do not re-read prepared parts or change standalone printing preferences."""
    def __init__(self, parent, store, files, preset, *, preview_only=False, warning=''):
        self.preset = preset
        self.preview_only = preview_only
        self.original_files = list(files)
        self.submitted = 0
        super().__init__(parent, None, store, files=files)
        self._batch_read_on_show = False
        title = tr('整批打印预览') if preview_only else tr('打印预览')
        self.setWindowTitle(title + ' · ' + (tr('跨文件连续排版') if preset['combine'] else tr('每份另起一张纸')))
        if preview_only or warning:
            banner = QLabel(tr('仅预览，不会发送到打印机。') if preview_only else warning)
            banner.setTextFormat(Qt.TextFormat.PlainText)
            banner.setWordWrap(True)
            banner.setContentsMargins(16, 8, 16, 8)
            self.layout().insertWidget(0, banner)
        self._select_batch_file()

    def _build_print_actions(self):
        actions = super()._build_print_actions()
        if self.preview_only:
            self.btn_print.hide()
            actions.itemAt(0).widget().setText(tr('关闭'))
        return actions

    def do_print(self):
        if not self.preview_only:
            super().do_print()

    def _restore_print_settings(self):
        c = self.preset
        if c['printer']:
            index = self.combo_printer.findText(c['printer'])
            with QSignalBlocker(self.combo_printer):
                if index < 0:
                    self.combo_printer.setPlaceholderText(tr('请重新选择打印机'))
                    self.combo_printer.setToolTip(tr('上次的打印机不可用，请重新选择。'))
                self.combo_printer.setCurrentIndex(index)
        self._configure_printer()
        values = dict(c, double_sided=c['duplex'] != 'none', duplex_mode=c['duplex'],
                      pages_per_face=2 if c['nup'] == 'vertical' else int(c['nup']),
                      two_page_layout='vertical' if c['nup'] == 'vertical' else 'horizontal',
                      printer_name=self.combo_printer.currentText())
        if not c['paper']:
            values.pop('paper')
        self._apply_print_settings(values)
        self.spin_copies.setValue(c['copies'])
        self.combo_booklet_sides.setCurrentIndex(self.combo_booklet_sides.findData(c['booklet_sides']))
        if c['scope'] == 'all' and not c['combine']:
            self.combo_page_subset.setCurrentIndex(self.combo_page_subset.findData(c['subset']))

    def _submit_print_job(self, work):
        if self.preview_only:
            raise OperationCancelled(tr('仅预览，不会发送到打印机。'))
        # Called only by the dialog's Print button. Native handling keeps track of
        # submitted/interrupted jobs and requests confirmation before a retry.
        run_operation(self, tr('发送打印任务'), work, cancellable=True, show_delay_ms=0)
        self.submitted = len(self._batch_jobs(self._collect_options())) + sum(
            f.submission == 'submitted' for f in self.original_files)


def _load_saved(parent, batch, path):
    from app.workflowui import _password
    password = None
    while True:
        try:
            return parent._work(parent, tr('正在打开 PDF'),
                                lambda cb, stop: batch.store.load(path, password, cancel=stop))
        except NeedPassword:
            password, ok = _password(parent, path)
            if not ok:
                raise OperationCancelled(tr('已取消打印'))


def _parts(store, inputs, preset, cancel):
    files = []
    for name, pages in inputs:
        check_cancel(cancel)
        store.require_operation(pages, 'print')
        try:
            indices = pages_for(len(pages), preset['scope'], preset['range'])
        except ValueError as exc:
            raise ValueError(name + ' · ' + str(exc)) from exc
        if preset['scope'] != 'all' or preset['combine']:
            subset = preset['subset']
            if subset != 'all':
                indices = [i for i in indices if i % 2 == (0 if subset == 'odd' else 1)]
        if not indices:
            raise ValueError(name + ' · ' + tr('没有可打印的页面'))
        files.append(_BatchPrintFile(name, [pages[i] for i in indices]))
    if preset['order'] == 'name':
        files.sort(key=_name_key)
    if preset['combine']:
        name = tr('跨文件连续排版') + ' · ' + tr('共 {p0} 份', p0=len(files))
        files = [_BatchPrintFile(name, [p for file in files for p in file.pages])]
    return files


def preview_sheets(parent, batch, data, profiles):
    """All samples, no output-directory probe, file commit or printer submission."""
    from app import workflow
    if not batch.preview_only or data['output']['action'] not in ('print', 'both'):
        raise ValueError(tr('工作流配置无效。'))
    preset = data['output']['print']

    def prepare(progress, cancel):
        rows = workflow.plan(data, batch.records, profiles)
        inputs = []
        for row in rows:
            check_cancel(cancel)
            if row['status'] != 'ok':
                detail = row.get('error') or ' · '.join(note for _, note in row['issues'])
                raise PdfError(Path(row['path']).name + ' · ' + detail)
            batch._unchanged(row)
            if batch.compression:
                pages, size = batch.preview_compression(row, progress, cancel)
                if batch.size_limit and size >= batch.size_limit:
                    from app.compression import size_text
                    raise PdfError(row['name'] + ' · ' +
                                   tr('压缩后仍有 {p0}，未保存。请精简原件后重试。', p0=size_text(size)))
            else:
                pages = [row['pages'][i].rotated(row['turns'].get(i, 0)) for i in row['group']]
            inputs.append((row['name'] or Path(row['path']).name, pages))
        return _parts(batch.store, inputs, preset, cancel)

    files = run_operation(parent, tr('整批打印预览'), prepare, cancellable=True)
    if not files or getattr(parent.host, 'closing', False):
        return
    dialog = WorkflowPrintDialog(parent, batch.store, files, preset, preview_only=True)
    try:
        dialog.exec()
    finally:
        dialog.deleteLater()


def _direct_jobs(files, preset, cancel):
    """Validate the entire batch before sending anything. Never substitute a printer."""
    name = preset.get('printer', '')
    if not name or name.casefold() == 'microsoft print to pdf':
        return []
    check_cancel(cancel)
    info = QPrinterInfo.printerInfo(name)
    if (info.isNull() or info.printerName() != name
            or info.state() in (QPrinter.PrinterState.Error, QPrinter.PrinterState.Aborted)):
        return []
    paper = QPageSize.PageSizeId.__members__.get(preset['paper'])
    if preset['paper'] and (paper is None or paper not in {s.id() for s in info.supportedPageSizes()}):
        return []
    if paper is None:
        default = info.defaultPageSize()
        if not default.isValid() or default.id() == QPageSize.PageSizeId.Custom:
            return []
        paper = default.id()
    booklet = preset['layout'] == 'booklet'
    duplex = preset['duplex']
    if booklet:
        duplex = ('long_edge' if preset['orientation'] == 'portrait' else 'short_edge') if (
            preset['booklet_sides'] == 'both') else 'none'
    if duplex != 'none' and DUPLEX_MODES[duplex] not in info.supportedDuplexModes():
        return []
    jobs = []
    for file in files:
        check_cancel(cancel)
        indices = list(range(len(file.pages)))
        # The native preview applies this last filter in its per-file sidebar.
        # For a range or a combined job _parts already applied it to each source.
        if preset['scope'] == 'all' and not preset['combine'] and preset['subset'] != 'all':
            indices = [i for i in indices if i % 2 == (0 if preset['subset'] == 'odd' else 1)]
        if not indices:
            return []
        options = PrintOptions(
            printer_name=name, paper=paper, copies=preset['copies'], page_indices=indices,
            orientation=preset['orientation'], duplex=duplex, color_mode=preset['color_mode'],
            scale_mode='fit' if booklet else preset['scale_mode'], margin_mm=preset['margin_mm'],
            pages_per_face=2 if booklet or preset['nup']=='vertical' else int(preset['nup']),
            two_page_layout='vertical' if not booklet and preset['nup']=='vertical' else 'horizontal',
            cell_order=preset['cell_order'], borders=preset['borders'], reverse=preset['reverse'],
            booklet=booklet, booklet_sides=preset['booklet_sides'], booklet_binding=preset['booklet_binding'])
        jobs.append((file, options))
    return jobs


def _send_direct(parent, batch, jobs):
    """A submit that might have reached the spooler is never retried automatically."""
    from app.pdfworker import print_pdf
    sent = 0
    in_flight = ''
    total = len(jobs)

    def submit(progress, cancel):
        nonlocal sent, in_flight
        for file, options in jobs:
            check_cancel(cancel)
            in_flight = file.name
            def report(_current, _total, stage):
                progress(sent, total, FileProgress(stage, file.name))
            report(0, 0, tr('发送打印任务'))
            print_pdf(batch.store, file.pages, options, doc_name=file.name,
                      progress_callback=report, cancel=cancel)
            sent += 1
            in_flight = ''
        progress(total, total, tr('已提交到打印队列'))

    try:
        parent._work(parent, tr('发送打印任务'), submit)
    except Exception as exc:
        if sent != total:
            detail = tr('已取消打印') if isinstance(exc, OperationCancelled) else str(exc)
            note = tr('请核对打印队列') + (' · ' + in_flight if in_flight else '')
            return False, f"{detail} · {note} · {sent}/{total}"
    return True, tr('已提交到打印队列') + f' · {sent}/{total}'


def confirm_print(parent, batch, rows, written, preset, *, direct=False):
    """No destination is created for paper-only workflows. A saved batch uses final bytes."""
    if batch.preview_only:
        raise PdfError(tr('仅预览，不会发送到打印机。'))
    inputs = []
    if written:
        if batch.changed_outputs():
            raise PdfError(tr('目标文件在处理期间发生变化，未覆盖，请重新选择输出文件。'))
        for path in written.values():
            inputs.append((Path(path).name, _load_saved(parent, batch, path)))
        if batch.changed_outputs():
            raise PdfError(tr('目标文件在处理期间发生变化，未覆盖，请重新选择输出文件。'))
    else:
        for row in rows:
            if row['status'] != 'ok':
                continue
            batch._unchanged(row)
            pages = [row['pages'][i].rotated(row['turns'].get(i, 0)) for i in row['group']]
            inputs.append((row['name'] or Path(row['path']).name, pages))
    if not inputs:
        return False, tr('没有可打印的页面')
    files = parent._work(parent, tr('正在准备…'),
                         lambda cb, stop: _parts(batch.store, inputs, preset, stop))
    if getattr(parent.host, 'closing', False):
        raise OperationCancelled(tr('已取消打印'))
    warning = ''
    if direct and preset.get('delivery') == 'direct' and preset.get('printer'):
        jobs = parent._work(parent, tr('正在检查打印机'),
                            lambda cb, stop: _direct_jobs(files, preset, stop))
        if jobs:
            parent.shortcut.check_current()
            if written and batch.changed_outputs():
                raise PdfError(tr('目标文件在处理期间发生变化，未覆盖，请重新选择输出文件。'))
            for row in rows:
                batch._unchanged(row)
            return _send_direct(parent, batch, jobs)
        warning = tr('无法按预设直接打印，请核对打印机、纸张和页码。')
    dialog = WorkflowPrintDialog(parent, batch.store, files, preset, warning=warning)
    try:
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        sent = dialog.submitted or sum(f.submission == 'submitted' for f in dialog.original_files)
        if accepted and sent:
            return sent == len(dialog.original_files), tr('已提交到打印队列') + f' · {sent}/{len(dialog.original_files)}'
        if sent or any(f.submission for f in dialog.original_files):
            return False, tr('请核对打印队列') + f' · {sent}/{len(dialog.original_files)}'
        return False, tr('已取消打印')
    finally:
        dialog.deleteLater()
