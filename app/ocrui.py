"""Small OCR setup/result dialogs using the existing task runner."""
from app.i18n import tr
from app.themes import set_theme_style
from pathlib import Path

from PyQt6.QtCore import QUrl, Qt
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                            QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                            QPushButton, QVBoxLayout, QWidget)

from app.exportdialogs import hint
from app.ocr.contracts import OCROptions, OCRError
from app.ocr.model_manager import default_runtime_dir, install_runtime
from app.output import OperationCancelled, stamp
from app.progress import run_operation
from app.runtime import is_msix
from app.storage import check_directory, export_path, save_directory
from app.workspace import parse_page_range, preferred_scope, page_intervals


def unused_output(source):
    source = Path(source)
    candidate = Path(export_path(source.with_name(source.stem + '_OCR.pdf')))
    number = 2
    while candidate.exists():
        candidate = candidate.with_name(f'{source.stem}_OCR_{number}.pdf')
        number += 1
    return str(candidate)


def install_local_runtime(parent):
    archive,_=QFileDialog.getOpenFileName(parent,tr('选择可信来源的离线 OCR 增强包'),'',tr('OCR 增强包 (*.zip)'))
    if not archive:
        return False
    return _install_archive(parent, archive)


def _open_ocr_download(parent, url):
    if not QDesktopServices.openUrl(url):
        QMessageBox.warning(parent, tr('未下载 OCR 增强包'),
                            tr('可检查网络后重试，也可导入已下载的官方 ZIP。') + '\n' + url.toString())


def open_ocr_gitee_download(parent):
    from app.installerupdate import OCR_PACKAGE
    from app.release_mirror import gitee_file_url

    _open_ocr_download(parent, QUrl(gitee_file_url(OCR_PACKAGE)))


def download_and_install_runtime(parent):
    from app.installerupdate import OCR_PACKAGE, OcrTransfer, asset_url, download_with_progress, installer_cache

    if is_msix():
        _open_ocr_download(parent, asset_url(OCR_PACKAGE.tag, OCR_PACKAGE.name))
        return False

    archive, error = download_with_progress(OcrTransfer, OCR_PACKAGE, installer_cache() / 'ocr', parent,
                                            tr('下载 OCR 增强包'), tr('校验通过后，可选择安装位置。'))
    if error:
        QMessageBox.warning(parent, tr('未下载 OCR 增强包'),
                            error + '\n' + tr('可检查网络后重试，也可导入已下载的官方 ZIP。'))
    if archive is None:
        return False
    return _install_archive(parent, str(archive), expected_sha256=OCR_PACKAGE.sha256)


def _install_archive(parent, archive, *, expected_sha256=None):
    from app.storageui import RuntimeInstallDialog
    dialog = RuntimeInstallDialog(archive, parent)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        target = dialog.directory
        check_directory('ocr', target)
        verified = {'expected_sha256': expected_sha256} if expected_sha256 is not None else {}
        installed = run_operation(parent, '安装 OCR 增强包', lambda progress, cancel: install_runtime(
            archive, directory=target, progress=progress, cancel=cancel, **verified), cancellable=True)
        save_directory('ocr', target)
        QMessageBox.information(parent, tr('OCR 增强包已安装'), tr('组件保存到：\n{p0}\n\n原 ZIP 保留；旧组件备份可在存储管理中查看。', p0=f'{installed}'))
        return True
    except OperationCancelled:
        QMessageBox.information(parent,tr('安装已取消'),tr('原有 OCR 组件保留。'))
    except (OCRError,OSError) as exc:
        QMessageBox.warning(parent,tr('OCR 增强包未安装'),str(exc))
    finally:
        dialog.deleteLater()
    return False


class OCRDialog(QDialog):
    def __init__(self, source, count, current, parent=None, *, selected=None):
        super().__init__(parent)
        self.count, self.current = count, current
        if selected is None and hasattr(parent, 'ws'):
            selected = parent.ws.target_indices()
        self.selected = sorted({i for i in selected or () if 0 <= i < count})
        self.setWindowTitle(tr('OCR 文字识别'))
        from app.storageui import SETTINGS_QSS, settings_form
        self.setObjectName('ocrSettings')
        set_theme_style(self, SETTINGS_QSS)
        self.setMinimumWidth(520)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        hint(layout, tr('识别扫描件中的中英文文字，生成可搜索、可复制的 PDF 副本。'))
        self.environment = QLabel()
        self.environment.setWordWrap(True)
        self.environment.setTextFormat(Qt.TextFormat.PlainText)
        header = QHBoxLayout()
        header.addWidget(self.environment, 1)
        self.manage = QPushButton(tr('管理组件'))
        self.manage.setCheckable(True)
        header.addWidget(self.manage)
        layout.addLayout(header)
        self.component_panel = QWidget()
        panel = QVBoxLayout(self.component_panel)
        panel.setContentsMargins(0, 0, 0, 0)
        self.component_path = QLabel()
        self.component_path.setTextFormat(Qt.TextFormat.PlainText)
        self.component_path.setWordWrap(True)
        panel.addWidget(self.component_path)
        self.manage.toggled.connect(self.component_panel.setVisible)
        layout.addWidget(self.component_panel)
        self.install_button = QPushButton(tr('安装本地 OCR 增强包…'))
        self.install_button.clicked.connect(self.install_package)
        row = QHBoxLayout()
        row.addWidget(self.install_button, 1)
        locations = QPushButton(tr('存储位置…'))
        locations.clicked.connect(self.manage_storage)
        row.addWidget(locations)
        panel.addLayout(row)
        sources = QHBoxLayout()
        sources.addWidget(QLabel(tr('下载 OCR 增强包')))
        self.download_button = QPushButton(tr('GitHub 下载'))
        self.download_button.clicked.connect(self.download_package)
        sources.addWidget(self.download_button)
        self.gitee_download_button = QPushButton(tr('Gitee 下载'))
        self.gitee_download_button.clicked.connect(self.download_from_gitee)
        sources.addWidget(self.gitee_download_button)
        sources.addStretch()
        panel.addLayout(sources)
        form = settings_form()
        self.scope = QComboBox()
        self.scope.addItem(tr('当前页') + f' ({current+1})', 'current')
        self.scope.addItem(tr('全部页面（{p0} 页）', p0=count), 'all')
        self.scope.addItem(tr('指定页码'), 'range')
        if 1 < len(self.selected) < count:
            self.scope.addItem(tr('所选页面（{p0} 页）', p0=len(self.selected)), 'selected')
        self.scope.setCurrentIndex(self.scope.findData(preferred_scope(self.selected, count)))
        self.scope.setAccessibleName(tr('识别范围'))
        form.addRow(tr('识别范围'), self.scope)
        self.range = QLineEdit()
        self.range.setPlaceholderText(tr('例如 1-3,5,8'))
        self.range.setAccessibleName(tr('指定识别页码'))
        form.addRow(tr('指定页码'), self.range)
        self.range_label = form.itemAtPosition(1, 0).widget()
        layout.addLayout(form)
        self.skip = QCheckBox(tr('跳过已有文字的页面'))
        self.skip.setChecked(True)
        layout.addWidget(self.skip)
        output_row = QHBoxLayout()
        self.output = QLineEdit(unused_output(source))
        self.output.setAccessibleName(tr('OCR 输出 PDF 路径'))
        output_row.addWidget(self.output, 1)
        choose = QPushButton(tr('选择位置…'))
        choose.clicked.connect(self.choose_output)
        output_row.addWidget(choose)
        layout.addLayout(output_row)
        self.feedback = hint(layout, '')
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        hint(layout, tr('全部处理在本机完成。原 PDF 保留；金额和编号请核对原件。'))
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.start = box.addButton(tr('开始识别'), QDialogButtonBox.ButtonRole.AcceptRole)
        self.start.setObjectName('primary')
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)
        self.scope.currentIndexChanged.connect(self.validate)
        self.range.textChanged.connect(self.validate)
        self.output.textChanged.connect(self.validate)
        self.source = Path(source).resolve()
        self.refresh_environment()
        self.validate()

    def indices(self):
        if self.scope.currentData() == 'selected':
            return self.selected
        if self.scope.currentData() == 'current':
            return [self.current]
        if self.scope.currentData() == 'all':
            return list(range(self.count))
        return list(dict.fromkeys(parse_page_range(self.range.text(), self.count)))

    def refresh_environment(self):
        try:
            root = default_runtime_dir()
            self.runtime_ready = (root / 'manifest.json').is_file()
            location = str(root)
        except OCRError:
            self.runtime_ready = False
            location = ''
        self.environment.setText((tr('OCR 增强包已安装 · 开始前自动检查完整性') if self.runtime_ready
                                 else tr('尚未安装 OCR 增强包，可下载或导入本地 ZIP。')))
        self.component_path.setText(location)
        self.component_path.setVisible(self.runtime_ready)
        self.manage.setVisible(self.runtime_ready)
        self.manage.setChecked(False)
        self.component_panel.setVisible(not self.runtime_ready)
        self.install_button.setText(tr('重新安装本地 OCR 增强包…') if self.runtime_ready else tr('安装本地 OCR 增强包…'))

    def validate(self):
        specified = self.scope.currentData() == 'range'
        self.range_label.setVisible(specified)
        self.range.setVisible(specified)
        self.range.setEnabled(specified)
        try:
            indices = self.indices()
            output = Path(self.output.text().strip()).resolve()
            if output == self.source:
                raise ValueError('请选择新的输出文件，保留原 PDF。')
            if output.suffix.lower() != '.pdf' or not output.parent.is_dir():
                raise ValueError('请选择已有文件夹中的 PDF 输出路径。')
            if output.exists():
                raise ValueError('该文件已存在，请选择新的文件名。')
            pages = page_intervals(sorted(indices))
            self.feedback.setToolTip(pages)
            self.feedback.setText(tr('已选 {p0} 页', p0=len(indices)) +
                                  (' · ' + (pages if len(pages) <= 38 else pages[:36] + '…')))
            self.start.setEnabled(self.runtime_ready)
        except (ValueError, OSError) as exc:
            self.feedback.setToolTip('')
            self.feedback.setText(str(exc))
            self.start.setEnabled(False)

    def choose_output(self):
        path, _ = QFileDialog.getSaveFileName(self, tr('保存 OCR 副本'), self.output.text(), tr('PDF 文件 (*.pdf)'),
                                             options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            self.output.setText(path if Path(path).suffix.lower() == '.pdf' else path + '.pdf')

    def install_package(self):
        if install_local_runtime(self):
            self.refresh_environment()
            self.validate()

    def download_package(self):
        if download_and_install_runtime(self):
            self.refresh_environment()
            self.validate()

    def download_from_gitee(self):
        open_ocr_gitee_download(self)

    def manage_storage(self):
        from app.storageui import StorageDialog
        dialog = StorageDialog(self)
        dialog.exec()
        dialog.deleteLater()
        self.refresh_environment()
        self.validate()

    def accept(self):
        self.validate()
        if self.start.isEnabled():
            super().accept()


def show_result(host, result, *, query=''):
    dialog = QDialog(host)
    dialog.setWindowTitle(tr('OCR 识别完成'))
    dialog.setMinimumWidth(520)
    layout = QVBoxLayout(dialog)
    total = len(result.processed_pages) + len(result.skipped_pages) + len(result.failed_pages)
    text = f'处理 {total} 页 · 识别 {len(result.processed_pages)} 页 · 跳过 {len(result.skipped_pages)} 页 · 失败 {len(result.failed_pages)} 页'
    label = QLabel(text + '\n\n' + result.output_path)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    layout.addWidget(label)
    details = [f'第 {i + 1} 页：{why}' for i, why in result.failed_pages]
    details.extend(result.warnings)
    if details:
        detail = QLabel('\n'.join(details))
        detail.setWordWrap(True)
        detail.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(detail)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    open_pdf = buttons.addButton(tr('打开识别后的 PDF'), QDialogButtonBox.ButtonRole.ActionRole)
    folder = buttons.addButton(tr('打开文件夹'), QDialogButtonBox.ButtonRole.ActionRole)
    def open_output():
        dialog.accept()
        if host._ingest([result.output_path], replace=True) and query:
            host.search_bar.input.setText(query)
            host.search_bar.open_search()
    if query:
        open_pdf.setText(tr('打开并继续查找'))
        open_pdf.setDefault(True)
    open_pdf.clicked.connect(open_output)
    folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(result.output_path).parent))))
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.exec()
    dialog.deleteLater()


def open_ocr(host, *, query=''):
    if not host.ws.pages:
        QMessageBox.information(host, tr('OCR 文字识别'), tr('请先打开要识别的 PDF。'))
        return
    if host.ws.path and host.ws.path.lower().endswith('.ofd') and not host.save(True):
        return
    if host.ws.dirty or not host.ws.path:
        box = QMessageBox(QMessageBox.Icon.Information, tr('先保存当前文档'),
                          tr('当前工作区有未保存的修改，请先保存或另存 PDF，再开始 OCR。'), parent=host)
        save = box.addButton(tr('另存副本并继续'), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        if box.clickedButton() is not save or not host.save(True, require_copy=True):
            return
    if not host._allow_operation('content_edit') or not host._allow_operation('copy'):
        return
    # Only immutable metadata is read here; the worker opens its own Document.
    source = host.store._source(host.ws.pages[0].source_id)
    if stamp(source.path) != source.disk_stamp:
        QMessageBox.warning(host, tr('原文件已变化'), tr('磁盘文件与当前工作区不一致，请重新打开或另存当前文档后再识别。'))
        return
    dialog = OCRDialog(host.ws.path, len(host.ws.pages), host.ws.preview_index() or 0, host)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        from app.ocr.service import run_ocr
        indices, output = dialog.indices(), dialog.output.text().strip()
        options = OCROptions(skip_existing_text=dialog.skip.isChecked(), password=source.password)
        result = run_operation(host, 'OCR 文字识别',
                               lambda progress, cancel: run_ocr(host.ws.path, output, indices, options, progress, cancel),
                               cancellable=True)
        if query:
            show_result(host, result, query=query)
        else:
            show_result(host, result)
    except OperationCancelled:
        host.statusBar().showMessage(tr('OCR 已取消，原 PDF 保留，临时文件已清理。'), 6000)
    except OCRError as exc:
        QMessageBox.warning(host, tr('OCR 未完成'), str(exc))
    finally:
        dialog.deleteLater()
