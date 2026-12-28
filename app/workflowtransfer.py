"""Native import and sharing UI. Files are selected by the user, never by the web view."""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QMimeData, QStandardPaths, Qt, QUrl
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox, QSizePolicy

from app import workflow, workflowlibrary as library, workflowtemplates as templates
from app.i18n import tr
from app.namingconfig import saved_configs
from app.ocr.naming import safe_stem
from app.output import available_path, stamp
from app.themes import set_theme_style
from app.workflowcontrols import button, combo, label, line, note, row, stack


def _filter():
    return tr('工作流模板') + ' (*.json)'


def _warning(parent, exc):
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(tr('工作流模板'))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(str(exc) or tr('工作流配置无效。'))
    box.exec()


class ImportDialog(QDialog):
    def __init__(self, parent, template, name):
        super().__init__(parent)
        self.setWindowTitle(tr('导入工作流'))
        self.template = template
        self.path = None
        self.profile = None
        self.setMinimumWidth(420)
        self.resize(490, 222)
        self.setObjectName('workflowImport')
        set_theme_style(self, '''
            QDialog#workflowImport QLabel#workflowTitle { color: #134E4A; font-size: 16px; font-weight: 600; }
            QDialog#workflowImport QLabel#help { color: #4B706B; }
            QDialog#workflowImport QLineEdit, QDialog#workflowImport QComboBox { padding: 4px 9px; }
            QDialog#workflowImport QComboBox { padding-right: 26px; }
        ''')
        body = stack(self, margin=22, gap=10)
        body.addWidget(label(tr('流程名称'), 'workflowTitle'))
        self.name = line(name, tr('流程名称'))
        self.name.setCursorPosition(0)
        body.addWidget(self.name)
        body.addWidget(label(template.summary, 'help'))
        if template.rules:
            body.addWidget(note(tr('同时添加一份 OCR 识别规则。不会覆盖已有配置。')))
        elif template.reader and template.reader['on']:
            body.addWidget(note(tr('这份模板没有附带识别规则。请选择本机的 OCR 配置，或在编排步骤中稍后设置。')))
            choices = {'': tr('稍后选择')}
            choices.update((str(path), path.stem) for path in saved_configs())
            self.profile = combo(tr('选择 OCR 配置'), choices, '', lambda _: None)
            body.addWidget(self.profile)
        body.addStretch()
        body.addWidget(note(tr('导入后会显示在首页。拖入 PDF 才会运行。')))
        confirm = button(tr('添加到首页'), self.install)
        confirm.setObjectName('primary')
        confirm.setProperty('primary', True)
        cancel = button(tr('取消'), self.reject)
        body.addLayout(row(None, cancel, confirm))
        for btn in (cancel, confirm):
            btn.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            btn.ensurePolished()
            btn.setMinimumWidth(max(90, btn.sizeHint().width() + 12,
                                    btn.fontMetrics().horizontalAdvance(btn.accessibleName()) + 44))
        self.name.textChanged.connect(lambda value: confirm.setEnabled(bool(value.strip())))

    def install(self):
        try:
            local = self.profile.currentData() if self.profile is not None else None
            self.path, _ = templates.install(self.template, self.name.text(), local_profile=local)
        except (OSError, ValueError) as exc:
            _warning(self, exc)
            return
        self.accept()


def import_template(parent):
    source, _ = QFileDialog.getOpenFileName(parent, tr('导入工作流'), '', _filter())
    if not source:
        return None
    try:
        template = templates.read(source)
        name = templates.available_name(template.data['name'])
        dialog = ImportDialog(parent, template, name)
        try:
            return dialog.path if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()
    except (OSError, ValueError) as exc:
        _warning(parent, exc)
        return None


def _ask_rules(parent):
    box = QMessageBox(parent)
    box.setWindowTitle(tr('导出分享'))
    box.setText(tr('要一起分享 OCR 识别规则吗？'))
    box.setInformativeText(tr('规则可能包含关键词、识别区域和固定文字。只导出流程时，对方需要选择自己的 OCR 配置。'))
    include = box.addButton(tr('附带识别规则'), QMessageBox.ButtonRole.AcceptRole)
    omit = box.addButton(tr('只导出流程'), QMessageBox.ButtonRole.ActionRole)
    box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(omit)
    box.exec()
    if box.clickedButton() is include:
        return True
    if box.clickedButton() is omit:
        return False
    return None


def export_shortcut(parent, item):
    try:
        if isinstance(item, library.BuiltinWorkflow):
            data = workflow.template(item.key)
        else:
            data, version = library.load(item.path)
            if version != item.version:
                raise ValueError(tr('配置文件已变化，请刷新后重试。'))
        export_template(parent, data)
    except (ValueError, OSError) as exc:
        _warning(parent, exc)


def export_template(parent, data):
    include = False
    if any(step['kind'] == 'read' and step['profile'] for step in data['steps']):
        include = _ask_rules(parent)
        if include is None:
            return
    try:
        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        name = safe_stem(data['name']) or tr('工作流模板')
        proposal = available_path(name + '.json', templates.SUFFIX, folder=folder)
        dest, _ = QFileDialog.getSaveFileName(parent, tr('导出分享'), str(proposal), _filter(),
                                               options=QFileDialog.Option.DontConfirmOverwrite)
        if not dest:
            return
        path = Path(dest if dest.lower().endswith('.json') else dest + templates.SUFFIX)
        templates.export(data, path, include_ocr=include)
        written = stamp(path)
        box = QMessageBox(parent)
        box.setWindowTitle(tr('导出分享'))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(tr('模板已导出，可复制文件发给对方。'))
        box.setInformativeText(tr('不含原文件、密码或本机输出路径。分享前请检查条件和固定文字。'))
        box.setDetailedText(str(path))
        copy = box.addButton(tr('复制文件'), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(tr('完成'), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is copy:
            if not written or stamp(path) != written:
                raise ValueError(tr('配置文件已变化，请刷新后重试。'))
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(path))])
            QApplication.clipboard().setMimeData(mime)
    except (OSError, ValueError) as exc:
        _warning(parent, exc)
