"""Small output dialogs, loaded only when a conversion is requested."""
from __future__ import annotations
from app.i18n import tr
from app.themes import set_theme_style

from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFontDatabase, QIcon, QPalette, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout,
    QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QMessageBox, QPushButton,
    QSizePolicy, QSpinBox, QStyle, QStyleOptionFrame, QStylePainter, QVBoxLayout, QWidget,
)

from app.exportdialogs import hint, new_pdf_path
from app.output import OperationCancelled
from app.pdfio import PdfError, PdfStore, WriteOptions
from app.progress import run_operation


class MarkdownDialog(QDialog):
    def __init__(self, host=None, paths=()):
        super().__init__(host)
        self.host = host
        self.paths = []
        self.setAcceptDrops(True)
        self.setWindowTitle(tr('Markdown 转 PDF'))
        self.resize(680, 560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        hint(layout, tr('离线排版标题、列表、表格、代码块和中文。仅加载 Markdown 目录内图片；公式和 Mermaid 按源码显示。'))

        files_card = QFrame()
        files_card.setObjectName("card")
        files_layout = QVBoxLayout(files_card)
        files_layout.setContentsMargins(14, 12, 14, 12)
        files_layout.setSpacing(8)

        files_header = QHBoxLayout()
        files_title = QLabel(tr('待转换 Markdown 文件 · 可直接拖入'))
        set_theme_style(files_title, "font-weight: 600; color: #134E4A;")
        files_header.addWidget(files_title)
        files_header.addStretch()

        add = QPushButton(tr('添加文件…'))
        add.setFixedHeight(28)
        add.clicked.connect(self.add)
        files_header.addWidget(add)
        files_layout.addLayout(files_header)

        self.files = QListWidget()
        self.files.setFrameShape(QListWidget.Shape.NoFrame)
        self.files.setAcceptDrops(False)
        self.files.viewport().setAcceptDrops(False)
        files_layout.addWidget(self.files, 1)
        layout.addWidget(files_card, 1)

        options_card = QFrame()
        options_card.setObjectName("card")
        options_layout = QVBoxLayout(options_card)
        options_layout.setContentsMargins(14, 12, 14, 12)
        options_layout.setSpacing(10)

        form = QFormLayout()
        form.setSpacing(8)
        self.orientation = QComboBox()
        self.orientation.addItems([tr('A4 纵向'), tr('A4 横向（宽表格）')])
        form.addRow(tr('纸张方向'), self.orientation)
        self.font_size = QSpinBox()
        self.font_size.setRange(5, 36)
        self.font_size.setValue(11)
        form.addRow(tr('正文字号'), self.font_size)
        self.margin = QSpinBox()
        self.margin.setRange(5, 40)
        self.margin.setValue(15)
        self.margin.setSuffix(" mm")
        form.addRow(tr('页边距'), self.margin)

        from app.storage import output_directory
        self.folder = output_directory()
        self.output_button = folder = QPushButton(tr('输出目录：') + str(self.folder) if self.folder
                             else tr('输出到各源文件目录 · 点击可统一选择目录'))
        def choose_folder():
            path = QFileDialog.getExistingDirectory(self, tr('选择 PDF 输出目录'))
            if path:
                self.folder = Path(path)
                folder.setText(tr('输出目录：') + path)
        folder.clicked.connect(choose_folder)
        form.addRow(tr('输出目录'), folder)
        options_layout.addLayout(form)

        self.overwrite = QCheckBox(tr('明确覆盖已有 PDF（签名与权限保护仍生效）'))
        options_layout.addWidget(self.overwrite)
        layout.addWidget(options_card)

        self.feedback = hint(layout, tr('已有同名 PDF 默认跳过。'))

        footer = QHBoxLayout()
        footer.addStretch()
        self.open_folder = QPushButton(tr('打开文件夹'))
        self.open_folder.clicked.connect(self._open_result_folder)
        footer.addWidget(self.open_folder)
        self._set_result_folders(())
        self.start = QPushButton(tr('开始转换'))
        self.start.setProperty("primary", True)
        self.start.setFixedHeight(34)
        self.start.setEnabled(False)
        self.start.clicked.connect(self.convert)
        footer.addWidget(self.start)
        layout.addLayout(footer)
        if paths:
            self.add_paths(paths)

    def add(self):
        paths, _ = QFileDialog.getOpenFileNames(self, tr('添加 Markdown'), "", "Markdown (*.md *.markdown)")
        if paths:
            self.add_paths(paths)

    def add_paths(self, paths):
        seen = {path.casefold() for path in self.paths}
        added = 0
        for value in paths:
            path = Path(value)
            if path.suffix.lower() not in (".md", ".markdown") or not path.is_file():
                continue
            path = str(path.resolve())
            if path.casefold() not in seen:
                seen.add(path.casefold())
                self.paths.append(path)
                self.files.addItem(path)
                added += 1
        self.start.setEnabled(bool(self.paths))
        if added:
            self._set_result_folders(())
        self.feedback.setText(tr('已添加 {p0} 份，共 {p1} 份。重复文件自动忽略，已有同名 PDF 默认跳过。', p0=f'{added}', p1=f'{len(self.paths)}')
                              if self.paths else tr('请拖入或选择 .md、.markdown 文件。'))

    def _drop_paths(self, mime_data):
        if getattr(self, "_task_dialog", None) is not None:
            return []
        return [url.toLocalFile() for url in mime_data.urls()
                if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in (".md", ".markdown")
                and Path(url.toLocalFile()).is_file()]

    def dragEnterEvent(self, event):
        if self._drop_paths(event.mimeData()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event):
        paths = self._drop_paths(event.mimeData())
        if paths:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.add_paths(paths)
        else:
            event.ignore()

    def convert(self):
        from app.markdownconvert import MarkdownPdfOptions, markdown_font, markdown_to_pdf
        self._set_result_folders(())
        if not self.paths:
            self.feedback.setText(tr('请先添加 Markdown 文件。'))
            return
        options = MarkdownPdfOptions(bool(self.orientation.currentIndex()), self.margin.value(), self.font_size.value())
        items = [(source, (self.folder or Path(source).parent) / (Path(source).stem + ".pdf")) for source in self.paths]
        if len({str(target).casefold() for _, target in items}) != len(items):
            self.feedback.setText(tr('输出目录中存在同名文件，请分别转换或保留各源文件目录。'))
            return
        markdown_font()
        overwrite = self.overwrite.isChecked()
        def work(progress, cancel):
            results, folders = [], []
            for index, (source, target) in enumerate(items):
                if cancel():
                    break
                try:
                    if self.host is not None and self.host.store.is_source_destination(str(target)):
                        raise PdfError("不能覆盖主窗口中已打开的来源文件。")
                    if target.exists() and not overwrite:
                        results.append(f"跳过：{target.name}（已存在）")
                        if target.is_file():
                            folders.append(str(target.parent))
                    else:
                        result = markdown_to_pdf(source, target, options=options, cancel=cancel,
                            progress_callback=lambda current, total, text: progress(index, len(items), f"{Path(source).name} · {text}"))
                        results.append(f"成功：{result.path}" + ("\n" + "\n".join(result.warnings) if result.warnings else ""))
                        folders.append(str(Path(result.path).parent))
                except OperationCancelled:
                    break
                except (ValueError, PdfError, OSError) as exc:
                    results.append(f"失败：{Path(source).name} · {exc}")
                progress(index + 1, len(items), "正在转换 Markdown")
            return results, cancel(), folders
        results, cancelled, folders = run_operation(self, "Markdown 转 PDF", work, cancellable=True)
        self.feedback.setText((tr('已取消，完整输出已保留。') if cancelled else tr('转换结束。')) + "\n" + "\n".join(results))
        self._set_result_folders(folders)

    def _set_result_folders(self, folders):
        self._result_folders = tuple(dict.fromkeys(folders))
        self.open_folder.setVisible(bool(self._result_folders))

    def _open_result_folder(self):
        if not self._result_folders:
            return
        folder = self._result_folders[0]
        if len(self._result_folders) > 1:
            folder, accepted = QInputDialog.getItem(
                self, tr('打开文件夹'), tr('输出目录'), self._result_folders, editable=False)
            if not accepted:
                return
        from app.storageui import _open_folder
        _open_folder(self, folder)

    def reject(self):
        task = getattr(self, "_task_dialog", None)
        if task is not None:
            task.request_cancel()
        else:
            super().reject()

    def closeEvent(self, event):
        task = getattr(self, "_task_dialog", None)
        if task is not None:
            task.request_cancel()
            event.ignore()
        else:
            super().closeEvent(event)


class _PreviewSignals(QObject):
    ready = pyqtSignal(int, object, str)


class _NumberPreview(QRunnable):
    def __init__(self, store, pages, index, options, generation, signals):
        super().__init__()
        self.store, self.pages, self.index, self.options = store, pages, index, options
        self.generation, self.signals = generation, signals

    def run(self):
        try:
            image = self.store.number_preview(self.pages, self.index, self.options, 550)
            self.signals.ready.emit(self.generation, image, "")
        except Exception as exc:
            self.signals.ready.emit(self.generation, None, str(exc))


class _NumberCombo(QComboBox):
    def __init__(self):
        super().__init__()
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.currentTextChanged.connect(self.setToolTip)

    def initStyleOption(self, option):
        super().initStyleOption(option)
        rect = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                           QStyle.SubControl.SC_ComboBoxEditField, self)
        option.currentText = option.fontMetrics.elidedText(
            option.currentText, Qt.TextElideMode.ElideRight, max(0, rect.width() - 4))


class _MarginText(QLineEdit):
    """Show the full, editable value on focus without truncating the PDF text."""
    def paintEvent(self, event):
        if self.hasFocus() or not self.text():
            return super().paintEvent(event)
        option = QStyleOptionFrame()
        self.initStyleOption(option)
        area = self.style().subElementRect(QStyle.SubElement.SE_LineEditContents, option, self)
        area.adjust(2, 0, -2, 0)
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, area.width())
        if text == self.text():
            return super().paintEvent(event)
        painter = QStylePainter(self)
        painter.drawPrimitive(QStyle.PrimitiveElement.PE_PanelLineEdit, option)
        painter.drawItemText(area, Qt.AlignmentFlag.AlignVCenter, option.palette,
                             self.isEnabled(), text, QPalette.ColorRole.Text)


class _NumberPreviewLabel(QLabel):
    def show_image(self, image):
        self._original = QPixmap.fromImage(image)
        self._fit_image()

    def _fit_image(self):
        size = self.contentsRect().adjusted(12, 12, -12, -12).size()
        if size.isEmpty():
            return
        self.setPixmap(self._original.scaled(size, Qt.AspectRatioMode.KeepAspectRatio,
                                             Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_original') and self.pixmap() and not self.pixmap().isNull():
            self._fit_image()


class PageNumbersDialog(QDialog):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.generation = 0
        self.setWindowTitle(tr('页码处理 · 另存副本'))
        self.resize(900, 620)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        hint(layout, tr('可见页码会新增到页面；旧页码不会自动擦除。阅读器标签只改变页码显示。原文件保留。'))

        row = QHBoxLayout()
        row.setSpacing(14)

        # Left options card
        left_card = QFrame()
        left_card.setObjectName("card")
        left_card.setMinimumWidth(366)
        left_card_layout = QVBoxLayout(left_card)
        left_card_layout.setContentsMargins(14, 14, 14, 14)
        left_card_layout.setSpacing(10)

        card_title = QLabel(tr('页码规则设置'))
        set_theme_style(card_title, "font-weight: 600; color: #134E4A;")
        left_card_layout.addWidget(card_title)

        self.form = form = QFormLayout()
        form.setSpacing(7)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.mode = _NumberCombo()
        self.mode.addItem(tr('添加页码或页眉页脚'), "visible")
        self.mode.addItem(tr('仅设置阅读器页码标签'), "labels")
        form.addRow(tr('用途'), self.mode)
        self.skip = QSpinBox()
        self.skip.setRange(0, 1000000)
        form.addRow(tr('跳过前几页'), self.skip)
        self.start = QSpinBox()
        self.start.setRange(1, 1000000)
        form.addRow(tr('起始编号'), self.start)
        self.format = _NumberCombo()
        for name, value in (("1", "number"), ("1 / 总数", "fraction"), ("第 1 页", "chinese_page"), ("第 1 页，共 N 页", "chinese"), ("Page 1 of N", "english"), ("- 1 -", "dash")):
            self.format.addItem(name, value)
        self.format.addItem(tr('仅页眉和页脚'), "none")
        form.addRow(tr('页码格式'), self.format)
        self.position = _NumberCombo()
        for name, value in ((tr('页脚居中'), "bottom-center"), (tr('页脚左侧'), "bottom-left"), (tr('页脚右侧'), "bottom-right"),
                            (tr('页眉居中'), "top-center"), (tr('页眉左侧'), "top-left"), (tr('页眉右侧'), "top-right")):
            self.position.addItem(name, value)
        form.addRow(tr('页码位置'), self.position)
        self.mirror = QCheckBox(tr('奇数页右侧、偶数页左侧'))
        form.addRow(tr('双面装订'), self.mirror)
        self.font_family = _NumberCombo()
        self.font_family.addItem(tr('自动'), "")
        for family in QFontDatabase.families():
            if family.startswith("@") or not any(c.isprintable() and not c.isspace() for c in family):
                continue
            if QFontDatabase.isScalable(family):
                self.font_family.addItem(family, family)
        form.addRow(tr('字体'), self.font_family)
        self.style_row = QHBoxLayout()
        self.font_size = QSpinBox()
        self.font_size.setRange(5, 36)
        self.font_size.setValue(10)
        self.font_size.setSuffix(" pt")
        self.color_button = QPushButton()
        self.color_button.setToolTip(tr('文字颜色'))
        self.color_button.setAccessibleName(tr('文字颜色'))
        self.color_button.setAutoDefault(False)
        self.color_button.clicked.connect(self.choose_color)
        self.style_row.addWidget(self.font_size, 1)
        self.style_row.addWidget(self.color_button, 1)
        form.addRow(tr('字号与颜色'), self.style_row)
        self.margin = QSpinBox()
        self.margin.setRange(2, 40)
        self.margin.setValue(10)
        self.margin.setSuffix(" mm")
        form.addRow(tr('距页边'), self.margin)
        self.header, self.header_align, self.header_row = self._margin_row(tr('页眉'))
        self.footer, self.footer_align, self.footer_row = self._margin_row(tr('页脚'))
        self.label_style = _NumberCombo()
        for name, value in (("1, 2, 3", "D"), ("i, ii, iii", "r"), ("I, II, III", "R"), ("a, b, c", "a"), ("A, B, C", "A")):
            self.label_style.addItem(name, value)
        form.addRow(tr('标签格式'), self.label_style)
        for control in (self.font_size, self.color_button, self.header, self.header_align,
                        self.footer, self.footer_align):
            control.setFixedHeight(34)

        left_card_layout.addLayout(form)
        left_card_layout.addStretch()
        row.addWidget(left_card, 0)

        # Right preview card
        preview_card = QFrame()
        preview_card.setObjectName("card")
        preview_card_layout = QVBoxLayout(preview_card)
        preview_card_layout.setContentsMargins(14, 14, 14, 14)
        preview_card_layout.setSpacing(10)

        prev_title = QLabel(tr('实时效果预览'))
        set_theme_style(prev_title, "font-weight: 600; color: #134E4A;")
        preview_card_layout.addWidget(prev_title)

        preview_viewport = QFrame()
        set_theme_style(preview_viewport, "background: #E8EFEB; border: 1px solid #D5E2DE; border-radius: 8px;")
        pv_layout = QVBoxLayout(preview_viewport)
        pv_layout.setContentsMargins(12, 12, 12, 12)

        self.preview = _NumberPreviewLabel(tr('正在预览当前页…'))
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        set_theme_style(self.preview, "background: transparent; border: none;")
        pv_layout.addWidget(self.preview)

        preview_card_layout.addWidget(preview_viewport, 1)
        row.addWidget(preview_card, 1)

        layout.addLayout(row, 1)
        self.feedback = hint(layout, tr('总数为实际参与编号的页数。奇偶页按输出文件的物理页序判断。'))

        footer = QHBoxLayout()
        footer.addStretch()

        export_btn = QPushButton(tr('当前文档另存…'))
        export_btn.setProperty("primary", True)
        export_btn.setFixedHeight(34)
        export_btn.clicked.connect(self.export)
        footer.addWidget(export_btn)

        batch_btn = QPushButton(tr('批量文件…'))
        batch_btn.setFixedHeight(34)
        batch_btn.clicked.connect(self.batch)
        footer.addWidget(batch_btn)
        self.output_buttons = export_btn, batch_btn

        close_btn = QPushButton(tr('关闭'))
        close_btn.setFixedHeight(34)
        close_btn.clicked.connect(self.reject)
        footer.addWidget(close_btn)

        layout.addLayout(footer)
        self.signals = _PreviewSignals()
        self.signals.ready.connect(self.preview_ready)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(180)
        self.timer.timeout.connect(self.request_preview)
        self.mode.currentIndexChanged.connect(self._update_fields)
        self.format.currentIndexChanged.connect(self._update_fields)
        for widget in (self.position, self.label_style, self.font_family, self.header_align, self.footer_align):
            widget.currentIndexChanged.connect(self.schedule_preview)
        for widget in (self.skip, self.start, self.font_size, self.margin):
            widget.valueChanged.connect(self.schedule_preview)
        self.mirror.toggled.connect(self.schedule_preview)
        self._update_fields()
        self.set_color(QColor(Qt.GlobalColor.black))

    def _margin_row(self, label):
        row = QHBoxLayout()
        text = _MarginText()
        text.setPlaceholderText(tr('选填'))
        text.setAccessibleName(label)
        text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        text.textChanged.connect(text.setToolTip)
        text.textChanged.connect(self.schedule_preview)
        align = _NumberCombo()
        align.setAccessibleName(tr('{p0}对齐方式', p0=label))
        for name, value in ((tr('左对齐'), 'left'), (tr('居中'), 'center'), (tr('右对齐'), 'right')):
            align.addItem(name, value)
        row.addWidget(text, 1)
        row.addWidget(align)
        widest = max(align.fontMetrics().horizontalAdvance(align.itemText(i)) for i in range(align.count()))
        align.setMinimumWidth(min(168, max(110, widest + 72)))
        self.form.addRow(label, row)
        return text, align, row

    def choose_color(self):
        self.set_color(QColorDialog.getColor(self.color, self, tr('文字颜色')))

    def set_color(self, color):
        if not color.isValid():
            return
        self.color = color
        swatch = QPixmap(14, 14)
        swatch.fill(color)
        self.color_button.setIcon(QIcon(swatch))
        self.color_button.setText(color.name().upper())
        self.schedule_preview()

    def options(self):
        from app.pagenumbers import PageNumberOptions
        return PageNumberOptions(
            mode=self.mode.currentData(), skip=self.skip.value(), start=self.start.value(),
            format=self.format.currentData(), position=self.position.currentData(), mirror=self.mirror.isChecked(),
            font_size=self.font_size.value(), margin_mm=self.margin.value(), label_style=self.label_style.currentData(),
            font_family=self.font_family.currentData(), color=self.color.getRgbF()[:3],
            header=self.header.text(), footer=self.footer.text(),
            header_align=self.header_align.currentData(), footer_align=self.footer_align.currentData())

    def _update_fields(self):
        visible = self.mode.currentData() == "visible"
        numbered = self.format.currentData() != "none"
        for field in (self.format, self.font_family, self.style_row, self.margin, self.header_row, self.footer_row):
            self.form.setRowVisible(field, visible)
        self.form.setRowVisible(self.start, not visible or numbered)
        self.form.setRowVisible(self.position, visible and numbered)
        self.form.setRowVisible(self.mirror, visible and numbered)
        self.form.setRowVisible(self.label_style, not visible)
        self.schedule_preview()

    def schedule_preview(self):
        self.generation += 1
        empty = (self.mode.currentData() == "visible" and self.format.currentData() == "none"
                 and not (self.header.text().strip() or self.footer.text().strip()))
        for button in self.output_buttons:
            button.setEnabled(not empty)
        if empty:
            self.timer.stop()
            self.preview.setText(tr('请填写页眉或页脚，或选择页码格式。'))
            return
        self.timer.start()

    def request_preview(self):
        index = self.host.ws.preview_index()
        if index is None:
            self.preview.setText(tr('请先打开 PDF；也可直接批量选择文件。'))
            return
        options = self.options()
        if options.mode == "labels":
            import pymupdf
            with pymupdf.open() as doc:
                doc.new_page()
                doc.set_page_labels([{"startpage": 0, "prefix": "", "style": options.label_style,
                                      "firstpagenum": options.start + max(0, index - options.skip)}])
                self.preview.setText(tr('当前页跳过编号') if index < options.skip else tr('当前页阅读器标签：') + doc[0].get_label())
            return
        QThreadPool.globalInstance().start(_NumberPreview(self.host.store, tuple(self.host.ws.pages), index, options, self.generation, self.signals))

    def preview_ready(self, generation, image, error):
        if generation != self.generation:
            return
        if error:
            self.preview.setText(error)
        else:
            self.preview.show_image(image)

    def export(self):
        if not self.host.ws.pages:
            self.feedback.setText(tr('请先打开 PDF，或使用批量文件按钮。'))
            return
        path = new_pdf_path(self, self.host.store, tr('页码另存副本'), str(Path(self.host.ws.path or "文档.pdf").with_name("添加页码.pdf")))
        if not path:
            return
        try:
            result = self.host._write_pdf(list(self.host.ws.pages), path, "添加页码", options=WriteOptions(page_numbers=self.options()), cancellable=True)
            if result:
                self.feedback.setText(tr('已输出：') + result.path + ("\n" + "\n".join(result.warnings) if result.warnings else ""))
        except (PdfError, ValueError, OperationCancelled) as exc:
            self.feedback.setText(str(exc))

    def batch(self):
        paths, _ = QFileDialog.getOpenFileNames(self, tr('批量添加页码'), "", "PDF (*.pdf)")
        if not paths:
            return
        folder = QFileDialog.getExistingDirectory(self, tr('选择输出目录'))
        if not folder:
            return
        options = self.options()
        targets = [Path(folder) / (Path(path).stem + "_页码.pdf") for path in paths]
        if len({str(path).casefold() for path in targets}) != len(targets):
            self.feedback.setText(tr('存在同名源文件，请分批处理。'))
            return
        def work(progress, cancel):
            results = []
            for index, (source, target) in enumerate(zip(paths, targets)):
                if cancel():
                    break
                store = PdfStore()
                try:
                    if target.exists() or self.host.store.is_source_destination(str(target)):
                        results.append(f"跳过：{target.name}（已存在或正在打开）")
                        continue
                    pages = store.load(source)
                    store.write(pages, str(target), options=WriteOptions(page_numbers=options), cancel=cancel,
                                progress_callback=lambda current, total, text: progress(index, len(paths), text))
                    results.append(f"成功：{target}")
                except OperationCancelled:
                    break
                except (PdfError, ValueError) as exc:
                    results.append(f"失败：{Path(source).name} · {exc}")
                finally:
                    store.close_all()
                progress(index + 1, len(paths), "正在批量编号")
            return results
        results = run_operation(self, "批量页码处理", work, cancellable=True)
        self.feedback.setText("\n".join(results))

    def done(self, result):
        self.generation += 1
        self.timer.stop()
        super().done(result)
