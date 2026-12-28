"""Run PDF commits in the background. Ask for consent only on the GUI thread."""
from __future__ import annotations

from collections import deque
from dataclasses import replace

from PyQt6.QtWidgets import QDialog, QMessageBox

from app.i18n import tr
from app.output import OperationCancelled, check_cancel
from app.pdfio import PdfError, WriteNeedsConfirmation, WriteOptions
from app.progress import FileProgress, run_operation


def _confirm(parent, row, request, choices):
    options = choices.get('options', WriteOptions())
    if request.kind == 'encryption':
        from app.exportdialogs import EncryptionDialog
        dialog = EncryptionDialog(parent, allow_plain=True)
        dialog.setWindowTitle(tr('原加密不能沿用 · 请选择输出保护'))
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            choices['options'] = replace(options, preserve_encryption=False, encryption=dialog.setting)
        finally:
            dialog.setting = None
            dialog.deleteLater()
    elif request.kind == 'accessibility':
        from app.savesettings import confirm_tag_loss
        if confirm_tag_loss(parent, row['dest'], False) == 'cancel':
            return False
        choices['options'] = replace(options, allow_tag_loss=True)
    elif request.kind in ('signature', 'structure'):
        box = QMessageBox(QMessageBox.Icon.Warning, tr('另存副本前确认'), str(request), parent=parent)
        box.setInformativeText(row['path'] + '\n→ ' + row['dest'])
        accept = box.addButton(tr('确认并另存副本'), QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole))
        box.exec()
        if box.clickedButton() is not accept:
            return False
        if request.kind == 'signature':
            choices['signature'] = True
        else:
            choices['options'] = replace(options, allow_structure_loss=True)
    else:
        return False
    return True


def commit_pending(parent, batch, rows, root, done, errors, *, run=None):
    """Record each outcome before starting the next file, including on cancellation."""
    run = run or run_operation
    pending = deque(r for r in rows if r['status'] == 'ok' and r['id'] not in done)
    total = len(pending)
    choices, asked = {}, set()
    stage = tr('正在压缩 PDF') if getattr(batch, 'compression', None) else tr('正在保存 PDF 副本')

    def work(progress, cancel):
        while pending:
            check_cancel(cancel)
            row = pending[0]
            key = row['id']
            def report(current, count, message):
                progress(total - len(pending), total, FileProgress(message, row['name']))
            report(0, 0, stage)
            errors.pop(key, None)
            try:
                done[key] = batch.save(row, root, report, cancel, **choices)
            except WriteNeedsConfirmation as request:
                if request.kind not in asked:
                    asked.add(request.kind)
                    return request
                errors[key] = str(request)
            except (OSError, PdfError, ValueError, RuntimeError) as exc:
                errors[key] = str(exc)
            pending.popleft()
            choices.clear()
            asked.clear()
        progress(total, total, tr('完成'))

    while pending:
        if getattr(getattr(parent, 'host', None), 'closing', False):
            return False
        try:
            title = FileProgress(stage, pending[0]['name'])
            request = run(parent, title, work, cancellable=True, show_delay_ms=0)
        except OperationCancelled:
            return False
        if getattr(getattr(parent, 'host', None), 'closing', False):
            return False
        if request is not None and not _confirm(parent, pending[0], request, choices):
            errors[pending.popleft()['id']] = tr('已取消另存，原件保留。')
            choices.clear()
            asked.clear()
    return True
