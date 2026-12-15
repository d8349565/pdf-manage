"""Small standalone image actions for Explorer; no PDF reader window is created."""
from app.i18n import tr
from app.themes import set_theme_style
from pathlib import Path
import re
from dataclasses import replace

from PyQt6.QtCore import QTimer, Qt, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (QComboBox, QDialog, QFormLayout, QHBoxLayout,
                            QLabel, QListWidgetItem, QProgressBar, QPushButton, QVBoxLayout)

from app.output import OperationCancelled, commit_file, output_tempdir, stamp
from app.progress import OperationThread


STYLE = '''
QDialog { background: #F3F6F5; }
QWidget { font-family: "Segoe UI", "Microsoft YaHei UI"; font-size: 14px; color: #134E4A; }
QLabel { background: transparent; }
QLabel#heading { font-size: 22px; font-weight: 600; }
QLabel#detail { color: #526B65; }
QPushButton { background: white; border: 1px solid #C5D5D2; border-radius: 7px; padding: 9px 18px; }
QPushButton:hover { background: #EAF4EF; border-color: #0F766E; }
QPushButton:focus { border: 2px solid #0F766E; }
QPushButton:disabled { color: #84958F; background: #EFF3F0; }
QPushButton#primary { background: #0F766E; color: white; border-color: #0F766E; }
QProgressBar { border: 1px solid #C5D5D2; border-radius: 5px; background: white; height: 10px; }
QProgressBar::chunk { background: #0F766E; border-radius: 4px; }
'''


def size_text(size):
    return f'{size / 1024 / 1024:.2f} MB' if size >= 1024 * 1024 else f'{size / 1024:.1f} KB'


class ImageQuickDialog(QDialog):
    def __init__(self, paths, mode, parent=None):
        super().__init__(parent)
        self.paths = [str(Path(path).resolve()) for path in paths]
        if mode == 'pdf' and len(self.paths) > 1:
            self.paths.sort(key=lambda path: ([int(part) if part.isdigit() else part.casefold()
                for part in re.split(r'(\d+)', Path(path).name)], path.casefold()))
        self.mode, self.worker, self.output, self.closing = mode, None, None, False
        self.format_choice, self.output_format = None, None
        title = '图片转 PDF' if mode == 'pdf' else '压缩图片'
        if mode == 'pdf' and len(self.paths) > 1:
            title = '合并图片为 PDF'
        self.setWindowTitle(tr('{p0} - 纸序 PDF', p0=f'{title}'))
        set_theme_style(self, STYLE)
        self.resize(520, 260)
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 24, 26, 22)
        layout.setSpacing(14)
        heading = QLabel(title)
        heading.setObjectName('heading')
        layout.addWidget(heading)
        self.filename = QLabel()
        self.filename.setTextFormat(Qt.TextFormat.PlainText)
        self.filename.setText(Path(self.paths[0]).name if self.paths else tr('未收到图片'))
        self.filename.setWordWrap(True)
        header = QHBoxLayout()
        header.addWidget(self.filename, 1)
        layout.addLayout(header)
        self.order_list = None
        self.order_buttons = []
        if mode == 'pdf' and len(self.paths) > 1:
            self.filename.setText(tr('已选择 {p0} 张图片，按以下顺序合并：', p0=f'{len(self.paths)}'))
            from app.fileorderui import FileOrderList
            self.order_list = FileOrderList()
            self.finished.connect(self.order_list.shutdown)
            header.addWidget(self.order_list.view_button)
            self.order_list.setAccessibleName(tr('合并图片顺序'))
            for path in self.paths:
                item = QListWidgetItem(Path(path).name)
                item.setToolTip(path)
                item.setData(Qt.ItemDataRole.UserRole, path)
                self.order_list.addItem(item)
            self.order_list.setCurrentRow(0)
            layout.addWidget(self.order_list, 1)
            order_buttons = QHBoxLayout()
            for title, delta in ((tr('上移'), -1), (tr('下移'), 1)):
                button = QPushButton(title)
                button.clicked.connect(lambda checked=False, step=delta: self.move_image(step))
                self.order_buttons.append(button)
                order_buttons.addWidget(button)
            self.order_list.currentRowChanged.connect(self._sync_order_buttons)
            self.order_list.model().rowsMoved.connect(self._sync_order_buttons)
            self._sync_order_buttons()
            layout.addLayout(order_buttons)
            self.resize(700, 640)
        if mode == 'compress':
            form = QFormLayout()
            self.format_choice = QComboBox()
            label = tr('输出格式')
            self.format_choice.setAccessibleName(label)
            bmp = bool(self.paths and Path(self.paths[0]).suffix.lower() == '.bmp')
            self.format_choice.addItem(tr('自动') if bmp else tr('保留原格式'))
            for name, value in (('JPG', 'JPEG'), ('PNG', 'PNG'), ('WebP', 'WEBP')):
                self.format_choice.addItem(name, value)
            form.addRow(label, self.format_choice)
            layout.addLayout(form)
        status = tr('按文件名自然排序，可拖动或用上移、下移调整。') if self.order_list is not None else tr('正在准备…')
        self.status = QLabel(status, self)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status.setVisible(mode != 'compress')
        layout.addWidget(self.status)
        self.detail = QLabel(tr('结果保存到原图旁边；同名文件会自动避让。') if mode == 'pdf' else
                             tr('保留原尺寸，副本保存在原图旁边。'))
        self.detail.setObjectName('detail')
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.progress = QProgressBar(self)
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 0)
        self.progress.setVisible(mode == 'pdf' and self.order_list is None)
        layout.addWidget(self.progress)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.open_pdf = QPushButton(tr('打开 PDF'))
        self.open_pdf.setVisible(False)
        self.open_pdf.clicked.connect(self.show_pdf)
        buttons.addWidget(self.open_pdf)
        self.open_folder = QPushButton(tr('打开文件夹'))
        self.open_folder.setEnabled(False)
        self.open_folder.clicked.connect(self.show_output)
        buttons.addWidget(self.open_folder)
        if self.format_choice is not None:
            self.compress_button = QPushButton(tr('压缩'))
            self.compress_button.setObjectName('primary')
            self.compress_button.clicked.connect(self.start)
            self.format_choice.currentIndexChanged.connect(self.format_changed)
            buttons.addWidget(self.compress_button)
        self.finish = QPushButton(tr('合并并打开') if self.order_list is not None else tr('取消'))
        if mode == 'pdf':
            self.finish.setDefault(self.order_list is not None)
            self.finish.setObjectName('primary')
        self.finish.clicked.connect(self.finish_clicked)
        buttons.addWidget(self.finish)
        layout.addLayout(buttons)
        if self.format_choice is not None:
            self.compress_button.setDefault(True)
        elif mode == 'pdf' and self.order_list is None:
            QTimer.singleShot(0, self.start)

    def _sync_order_buttons(self):
        row = self.order_list.currentRow()
        self.order_buttons[0].setEnabled(self.worker is None and row > 0)
        self.order_buttons[1].setEnabled(self.worker is None and 0 <= row < self.order_list.count() - 1)

    def move_image(self, delta):
        if self.worker is not None or self.order_list is None:
            return
        self.order_list.move_selected(delta)

    def finish_clicked(self):
        if self.order_list is not None and self.worker is None and not self.closing:
            self.start()
        else:
            self.reject()

    def work(self, report, cancel):
        from app.imagecompress import IMAGE_SUFFIXES, available_path, compress_image
        if not self.paths:
            raise ValueError('没有收到图片，请重新右键选择图片。')
        if any(not Path(path).is_file() or Path(path).suffix.lower() not in IMAGE_SUFFIXES for path in self.paths):
            raise ValueError('请选择 JPG、PNG、WebP、BMP 或 TIFF 图片。')
        if self.mode == 'pdf':
            from app.imaging import images_to_pdf
            from app.pdfio import PdfStore
            target = available_path(self.paths[0], '.pdf', tag='_合并' if len(self.paths) > 1 else '')
            store = PdfStore()
            try:
                original = [stamp(path) for path in self.paths]
                # Stage on the output volume, then commit exclusively. A file
                # created by another application during conversion must survive.
                with output_tempdir(target.parent, prefix='.zhixu-image-pdf-', cancel=cancel) as folder:
                    result = images_to_pdf(self.paths, str(Path(folder) / 'prepared.pdf'), store, report, cancel)
                    if any(stamp(path) != before for path, before in zip(self.paths, original)):
                        raise OSError('处理期间原图已被其他程序修改，请重新尝试。')
                    commit_file(result.path, target, None, cancel=cancel)
                    return replace(result, path=str(target))
            finally:
                store.close_all()
        if self.mode == 'compress':
            if len(self.paths) != 1:
                raise ValueError('请一次选择一张图片进行快捷压缩。')
            return compress_image(self.paths[0], progress=report, cancel=cancel, output_format=self.output_format)
        raise ValueError('未知图片操作。')

    def start(self):
        if self.closing or (self.worker is not None and (self.format_choice is None or not self.format_choice.isEnabled())):
            return
        if self.format_choice is not None:
            if self.worker is not None:
                self.worker.deleteLater()
            self.output_format = self.format_choice.currentData()
            self.format_choice.setEnabled(False)
            self.compress_button.hide()
            self.open_folder.setEnabled(False)
            self.finish.setText(tr('取消'))
            self.finish.setDefault(True)
            self.status.setText(tr('正在准备…'))
            self.status.setToolTip('')
            self.status.show()
            self.progress.setRange(0, 0)
            self.progress.show()
        if self.order_list is not None:
            self.paths = [self.order_list.item(i).data(Qt.ItemDataRole.UserRole)
                          for i in range(self.order_list.count())]
            self.order_list.setEnabled(False)
            for button in self.order_buttons:
                button.setEnabled(False)
            self.finish.setText(tr('取消'))
            self.progress.show()
        self.worker = OperationThread(self.work, self, cancellable=True)
        self.worker.progress.connect(self.update_progress)
        self.worker.finished.connect(self.completed)
        self.worker.start()

    def format_changed(self):
        self.compress_button.show()
        self.compress_button.setDefault(True)
        if self.format_choice.currentData() == 'JPEG':
            self.detail.setText(tr('JPG 使用有损压缩，透明区域会填成白色。'))
        elif self.format_choice.currentData() == 'WEBP':
            self.detail.setText(tr('WebP 使用有损压缩，保留透明度。'))
        else:
            self.detail.setText(tr('保留原尺寸，副本保存在原图旁边。'))

    def update_progress(self, current, total, message):
        if not self.closing:
            self.status.setText(message)
            self.progress.setRange(0, total)
            self.progress.setValue(current)

    def completed(self):
        self.worker.wait()
        self.progress.hide()
        self.finish.setText(tr('完成'))
        self.finish.setEnabled(True)
        if self.closing:
            super().done(QDialog.DialogCode.Rejected)
            return
        if self.format_choice is not None:
            self.format_choice.setEnabled(True)
        error = self.worker.error
        if error:
            self.status.setText(tr('操作已取消，原图保留。') if isinstance(error, OperationCancelled) else tr('未完成：{p0}', p0=f'{error}'))
            if not isinstance(error, OperationCancelled) and (self.mode == 'pdf' or not isinstance(error, ValueError)):
                self.detail.setText(tr('请确认图片有效，且所在文件夹允许写入。原图未被覆盖。'))
            self.open_folder.setEnabled(bool(self.output))
            if self.format_choice is not None and not isinstance(error, OperationCancelled):
                self.compress_button.show()
                self.compress_button.setDefault(True)
            return
        result = self.worker.result
        if self.mode == 'pdf':
            self.output = result.path
            self.status.setText(tr('PDF 已生成：\n{p0}', p0=f'{result.path}'))
        elif result.path:
            self.output = result.path
            before, after, name = size_text(result.before), size_text(result.after), Path(result.path).name
            if result.after < result.before:
                reduction = f'{(1 - result.after / result.before) * 100:.1f}'
                self.status.setText(tr('{p0} → {p1}，减少 {p2}%\n{p3}', p0=before, p1=after, p2=reduction, p3=name))
            else:
                self.status.setText(tr('已保存所选格式，体积未减小。{p0} → {p1}\n{p2}', p0=before, p1=after, p2=name))
            self.status.setToolTip(result.path)
            self.detail.setText(result.description + tr('。原图保留。'))
        else:
            self.status.setText(tr('图片已经比较紧凑，本次没有找到更小的结果，原图保留。'))
        self.open_folder.setEnabled(bool(self.output))
        if self.mode == 'pdf':
            self.open_pdf.setVisible(True)
            self.show_pdf()

    def show_pdf(self):
        if self.output and not QDesktopServices.openUrl(QUrl.fromLocalFile(self.output)):
            self.detail.setText(tr('PDF 已保存，但暂时无法自动打开。可点“打开 PDF”重试，或打开文件夹查看。'))

    def show_output(self):
        if self.output:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.output).parent)))

    def done(self, result):
        if self.worker is not None and self.worker.isRunning():
            self.closing = True
            self.worker.cancel_event.set()
            self.status.setText(tr('正在停止，原图保留…'))
            self.finish.setEnabled(False)
            return
        self.closing = True
        super().done(result)
