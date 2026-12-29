"""Standalone Word batch window, separate from the PDF reading workspace."""
from __future__ import annotations
from app.i18n import tr
from app.themes import set_theme_style, ui_color

import os
from collections import Counter
from pathlib import Path

from PyQt6.QtCore import QEvent, QUrl, Qt, QTimer
from PyQt6.QtGui import QColor, QDesktopServices, QFontMetrics
from PyQt6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QFrame, QHeaderView,
    QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton, QSizePolicy,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from app import APP_NAME
from app.exportdialogs import hint
from app.icons import brand_icon
from app.output import OperationCancelled, check_cancel
from app.progress import run_operation
from app.ui import STYLESHEET
from app.wordconvert import DIRECTIONS, collect_files, convert_batch, word_available, pdf_import_needs_confirmation, allow_pdf_import
from app.ocr.export_input import needs_text_export

# 样式扩展：分段开关、徽标与紧凑路径框
MODE_QSS = """
QFrame#segmentedControl {
    background: #E8F3F1;
    border: 1px solid #D7E8E4;
    border-radius: 9px;
    padding: 2px;
}
QPushButton[mode="true"] {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 5px 14px;
    color: #4D6B67;
    font-size: 13px;
    font-weight: 500;
}
QPushButton[mode="true"]:hover {
    color: #134E4A;
    background: #F0FDFA;
}
QPushButton[mode="true"]:checked {
    background: #FFFFFF;
    color: #0F766E;
    font-weight: 600;
    border: 1px solid #C5D5D2;
}
QPushButton[mode="true"]:checked:hover {
    background: #FFFFFF;
}
QLabel#badge {
    background: #F0FDFA;
    color: #0F766E;
    border: 1px solid #CCFBF1;
    border-radius: 9px;
    padding: 1px 7px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#pathField {
    background: #FFFFFF;
    border: 1px solid #D7E8E4;
    border-radius: 8px;
    padding: 4px 10px;
    color: #134E4A;
    font-size: 13px;
}
"""


class PathField(QLabel):
    """只读路径框：过长时中间省略，悬停显示完整路径，不撑破布局。"""

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full = ""
        self.setObjectName("pathField")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(30)
        self.setMinimumWidth(240)
        self.setMaximumWidth(460)
        self.setFullText(text)

    def setFullText(self, text: str):
        self._full = text
        self.setToolTip(text)
        self._apply()

    def _apply(self):
        width = max(self.width() - 8, 60)
        self.setText(QFontMetrics(self.font()).elidedText(self._full, Qt.TextElideMode.ElideMiddle, width))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply()


class WordConverterWindow(QWidget):
    def __init__(self, paths=(), *, direction="word_to_pdf"):
        super().__init__()
        self.setAcceptDrops(True)
        self.direction = direction
        self.source_kind = "PDF" if direction == "pdf_to_word" else "Word"
        self.target_kind = "Word" if direction == "pdf_to_word" else "PDF"
        self.output_suffix = ".docx" if direction == "pdf_to_word" else ".pdf"
        from app.storage import output_directory
        self.custom_output_dir: Path | None = output_directory()
        # 逐份手动指定的输出位置，切换统一目录时保留，不会被覆盖。
        self._manual_targets: dict[str, str] = {}
        # 按源文件而非行号保留真实结果，重试前允许移除、追加和重新扫描。
        self._completed: dict[str, dict] = {}
        self._retry = False
        self._message = ""
        self.setWindowTitle(tr('批量 {p0} 转 {p1} · {p2}', p0=f'{self.source_kind}', p1=f'{self.target_kind}', p2=tr(APP_NAME)))
        self.setWindowIcon(brand_icon())
        set_theme_style(self, STYLESHEET + MODE_QSS)
        self.resize(1030, 693)
        self.setMinimumSize(720, 460)
        self.inputs = []
        self._task_dialog = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)

        self._build_header(layout)
        self._build_workspace_card(layout)
        self._build_footer(layout)

        self._update_direction_labels()
        if paths:
            self.inputs = list(paths)
            QTimer.singleShot(0, self.rescan)

    # ------------------------------------------------------------------ 布局
    def _build_header(self, layout):
        header_card = QFrame()
        header_card.setObjectName("card")
        header_layout = QVBoxLayout(header_card)
        header_layout.setContentsMargins(18, 14, 18, 14)
        header_layout.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)
        self.title = QLabel(tr('批量 {p0} 转 {p1}', p0=f'{self.source_kind}', p1=f'{self.target_kind}'))
        set_theme_style(self.title, "font-size: 18px; font-weight: 700; color: #134E4A;")
        top_row.addWidget(self.title)
        top_row.addStretch()

        self.mode_group = QButtonGroup(self)
        self.btn_word_to_pdf = QPushButton(tr('Word 转 PDF'))
        self.btn_pdf_to_word = QPushButton(tr('PDF 转 Word'))
        for button in (self.btn_word_to_pdf, self.btn_pdf_to_word):
            button.setProperty("mode", True)
            button.setCheckable(True)
            button.setFixedHeight(28)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.mode_group.addButton(button)
        self.btn_pdf_to_word.setChecked(self.direction == "pdf_to_word")
        self.btn_word_to_pdf.setChecked(not self.btn_pdf_to_word.isChecked())
        self.btn_word_to_pdf.clicked.connect(lambda: self.switch_direction("word_to_pdf"))
        self.btn_pdf_to_word.clicked.connect(lambda: self.switch_direction("pdf_to_word"))

        seg_frame = QFrame()
        seg_frame.setObjectName("segmentedControl")
        seg_layout = QHBoxLayout(seg_frame)
        seg_layout.setContentsMargins(2, 2, 2, 2)
        seg_layout.setSpacing(2)
        seg_layout.addWidget(self.btn_word_to_pdf)
        seg_layout.addWidget(self.btn_pdf_to_word)
        top_row.addWidget(seg_frame)
        self.ocr_install = QPushButton(tr('安装 OCR 包…'))
        self.ocr_install.setFixedHeight(28)
        self.ocr_install.clicked.connect(self.install_ocr)
        top_row.addWidget(self.ocr_install)

        header_layout.addLayout(top_row)
        self.intro = hint(header_layout, "")
        layout.addWidget(header_card)

    def _build_workspace_card(self, layout):
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(10)

        # 1. 标题行：标题 + 紧跟徽标在左侧，添加按钮在右侧
        header_row = QHBoxLayout()
        header_row.setSpacing(8)
        caption = QLabel(tr('待转换文件'))
        set_theme_style(caption, "font-size: 15px; font-weight: 600; color: #134E4A;")
        caption.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        header_row.addWidget(caption)

        self.count_label = QLabel(tr('0 份'))
        self.count_label.setObjectName("badge")
        self.count_label.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        header_row.addWidget(self.count_label)
        header_row.addStretch()

        self.add_button = QPushButton(tr('添加 {p0} 文件…', p0=f'{self.source_kind}'))
        self.add_button.setFixedHeight(30)
        self.add_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_button.clicked.connect(self.add_files)
        header_row.addWidget(self.add_button)

        self.add_folder_button = QPushButton(tr('添加文件夹…'))
        self.add_folder_button.setFixedHeight(30)
        self.add_folder_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_folder_button.clicked.connect(self.add_folder)
        header_row.addWidget(self.add_folder_button)
        card_layout.addLayout(header_row)

        # 2. 清单表格
        self.table = QTableWidget(0, 3)
        self.table.setAcceptDrops(True)
        self.table.viewport().setAcceptDrops(True)
        self.table.installEventFilter(self)
        self.table.viewport().installEventFilter(self)
        self.table.setHorizontalHeaderLabels([tr('源 {p0} 文件', p0=f'{self.source_kind}'), tr('输出 {p0} 文件', p0=f'{self.target_kind}'), tr('状态')])
        self.table.setAccessibleName(tr('{p0} 转换清单，双击第二列可选择输出位置', p0=f'{self.source_kind}'))
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setDragEnabled(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(2, 170)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.cellActivated.connect(self._activate_cell)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        card_layout.addWidget(self.table, 1)

        # 3. 表格下方操作与提示
        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self.remove_button = QPushButton(tr('移除所选'))
        self.remove_button.setFixedHeight(28)
        self.remove_button.setEnabled(False)
        self.remove_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_button.clicked.connect(self.remove_selected)
        self.clear_button = QPushButton(tr('清空'))
        self.clear_button.setFixedHeight(28)
        self.clear_button.setEnabled(False)
        self.clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_button.clicked.connect(self.clear)
        action_row.addWidget(self.remove_button)
        action_row.addWidget(self.clear_button)
        action_row.addStretch()

        tip = QLabel(tr('双击第二列可单独指定保存位置 · 选中按 Delete 移除'))
        tip.setObjectName("hint")
        set_theme_style(tip, "font-size: 12px; color: #64748B;")
        tip.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        action_row.addWidget(tip)
        card_layout.addLayout(action_row)

        # 4. 微浅分割线
        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        set_theme_style(divider, "background: #E2EEEC; min-height: 1px; max-height: 1px; border: none;")
        card_layout.addWidget(divider)

        # 5. 输出位置控制行（融入卡片内，防止无节制横向拉伸）
        output_row = QHBoxLayout()
        output_row.setSpacing(10)
        out_caption = QLabel(tr('输出位置'))
        set_theme_style(out_caption, "font-weight: 600; color: #134E4A; font-size: 13px;")
        out_caption.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        output_row.addWidget(out_caption)

        self.output_path = PathField("与源文件相同文件夹（默认）")
        output_row.addWidget(self.output_path)

        self.btn_choose_dir = QPushButton(tr('选择目录…'))
        self.btn_choose_dir.setFixedHeight(30)
        self.btn_choose_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_choose_dir.setToolTip(tr('统一选择所有输出文件的保存目录'))
        self.btn_choose_dir.clicked.connect(self.choose_output_dir)
        output_row.addWidget(self.btn_choose_dir)

        self.btn_reset_dir = QPushButton(tr('使用源目录'))
        self.btn_reset_dir.setFixedHeight(30)
        self.btn_reset_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_dir.setToolTip(tr('取消统一目录，并把单独指定过的位置也恢复成与源文件相同文件夹'))
        self.btn_reset_dir.clicked.connect(self.reset_output_dir)
        self.btn_reset_dir.setVisible(False)
        output_row.addWidget(self.btn_reset_dir)

        output_row.addStretch()
        card_layout.addLayout(output_row)

        self.output_hint = hint(card_layout, "")
        set_theme_style(self.output_hint, "font-size: 12px; color: #64748B;")

        # 6. 高级选项（收纳入卡片底部，消灭孤立控件）
        self.advanced = QCheckBox(tr('高级选项'))
        set_theme_style(self.advanced, "font-size: 13px; color: #4D6B67;")
        card_layout.addWidget(self.advanced)

        self.options = QWidget()
        options_layout = QVBoxLayout(self.options)
        options_layout.setContentsMargins(18, 2, 0, 4)
        options_layout.setSpacing(6)
        self.recursive = QCheckBox(tr('文件夹包含子文件夹（默认仅当前层）'))
        self.overwrite = QCheckBox(tr('明确覆盖已有 {p0}（源文件保留）', p0=f'{self.target_kind}'))
        options_layout.addWidget(self.recursive)
        options_layout.addWidget(self.overwrite)
        self.pdf_mode_row=QWidget()
        mode_layout=QHBoxLayout(self.pdf_mode_row)
        mode_layout.setContentsMargins(0,0,0,0)
        mode_label=QLabel(tr('Word 排版方式'))
        self.pdf_mode=QComboBox()
        self.pdf_mode.addItem(tr('自动排版（推荐）'),'auto')
        self.pdf_mode.addItem(tr('保留原版式'),'layout')
        self.pdf_mode.addItem(tr('Word 重排（适合大幅修改正文）'),'word')
        self.pdf_mode.setAccessibleName(tr('Word 排版方式'))
        mode_label.setBuddy(self.pdf_mode)
        mode_layout.addWidget(mode_label)
        mode_layout.addWidget(self.pdf_mode)
        mode_layout.addStretch()
        options_layout.addWidget(self.pdf_mode_row)
        self.enhance_scan = QCheckBox(tr('增强扫描版式'))
        self.enhance_scan.setToolTip(tr('补识别图片中的文字，并尝试恢复可填写的表格。需要离线识别组件。'))
        options_layout.addWidget(self.enhance_scan)
        self.pdf_mode.currentIndexChanged.connect(self._update_direction_labels)
        self.engine_hint = hint(options_layout, "")
        set_theme_style(self.engine_hint, "font-size: 12px; color: #64748B;")
        self.options.hide()
        self.advanced.toggled.connect(self.options.setVisible)
        self.recursive.toggled.connect(self.rescan)
        card_layout.addWidget(self.options)

        layout.addWidget(card, 1)

    def _build_footer(self, layout):
        footer = QHBoxLayout()
        footer.setSpacing(16)
        footer.setContentsMargins(2, 2, 2, 0)

        info_box = QVBoxLayout()
        info_box.setSpacing(2)
        self.summary = QLabel()
        self.summary.setObjectName("hint")
        self.summary.setWordWrap(True)
        set_theme_style(self.summary, "color: #134E4A; font-size: 13px; font-weight: 600;")
        self.summary.setMinimumWidth(360)
        self.notice = QLabel(tr('复杂排版和缺失字体请核对转换结果。同名输出默认自动编号。'))
        self.notice.setObjectName("hint")
        self.notice.setWordWrap(True)
        set_theme_style(self.notice, "color: #64748B; font-size: 12px;")
        self.notice.setMinimumWidth(360)
        info_box.addWidget(self.summary)
        info_box.addWidget(self.notice)
        footer.addLayout(info_box, 1)

        self.start = QPushButton(tr('开始转换'))
        self.start.setProperty("primary", True)
        self.start.setEnabled(False)
        self.start.setFixedHeight(36)
        self.start.setMinimumWidth(120)
        self.start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.start.clicked.connect(self.convert)
        footer.addWidget(self.start)
        layout.addLayout(footer)

    # ------------------------------------------------------------ 方向与文案
    def _update_direction_labels(self):
        self.setWindowTitle(tr('{p0} 转 {p1} · {p2}', p0=f'{self.source_kind}', p1=f'{self.target_kind}', p2=tr(APP_NAME)))
        self.title.setText(tr('{p0} 转 {p1}', p0=f'{self.source_kind}', p1=f'{self.target_kind}'))
        self.add_button.setText(tr('添加 {p0} 文件…', p0=f'{self.source_kind}'))
        self.table.setHorizontalHeaderLabels([tr('源 {p0} 文件', p0=f'{self.source_kind}'), tr('输出 {p0} 文件', p0=f'{self.target_kind}'), tr('状态')])
        self.table.setAccessibleName(tr('{p0} 转换清单，双击第二列可选择输出位置', p0=f'{self.source_kind}'))
        self.overwrite.setText(tr('明确覆盖已有 {p0}（源文件保留）', p0=f'{self.target_kind}'))
        self.ocr_install.setVisible(self.direction == "pdf_to_word")
        self.pdf_mode_row.setVisible(self.direction == "pdf_to_word")
        preserve_layout=self.pdf_mode.currentData()=='layout'
        self.advanced.setText(tr('更多选项') if self.direction == 'pdf_to_word' else tr('高级选项'))
        self.enhance_scan.setVisible(self.direction == 'pdf_to_word' and preserve_layout)
        pdf_hint=('按原位置保留文字、标题和表格，色块与插图保留为图像，无需安装 Word。可在更多选项切换为 Word 重排。'
                  if preserve_layout else '普通 PDF 使用本机 Microsoft Word 重排，适合连续修改正文；已有 OCR 文字直接导出可编辑内容。')
        if self.pdf_mode.currentData() == 'auto':
            pdf_hint = tr('正文和表格可连续编辑，标题、分栏和图片参照原稿排版，无需安装 Word。无法分离的局部图文保留为图片。')
        primary_hint = (pdf_hint
                        if self.direction == "pdf_to_word" else tr('使用本机 Microsoft Word 离线转换'))
        self.engine_hint.setText(tr('扫描页需安装离线识别组件；缺失字体、竖排文字和复杂图文请核对。保留原版式按位置编辑，Word 重排需本机 Word，单份最多等待 180 秒。')
                                 if self.direction == "pdf_to_word" else tr('单份超时 180 秒；失败继续下一份。源文件只读打开，禁用宏和外链自动更新。'))
        sub_hint = f"可直接拖入 {self.source_kind} 文件或文件夹，重复文件自动忽略。"
        self.intro.setText(f"{primary_hint}\n{sub_hint}")
        self._update_output_field()
        self._update_summary()

    def install_ocr(self):
        if self._task_dialog is not None:
            return
        from app.ocrui import install_local_runtime
        if install_local_runtime(self):
            self._set_message("识别组件已安装，可以开始转换扫描 PDF。")

    def switch_direction(self, direction: str):
        if self._task_dialog is not None or self.direction == direction:
            return
        self.direction = direction
        self.source_kind = "PDF" if direction == "pdf_to_word" else "Word"
        self.target_kind = "Word" if direction == "pdf_to_word" else "PDF"
        self.output_suffix = ".docx" if direction == "pdf_to_word" else ".pdf"
        self.btn_word_to_pdf.setChecked(direction == "word_to_pdf")
        self.btn_pdf_to_word.setChecked(direction == "pdf_to_word")
        # 换方向等于换一批输出，清空清单并回到默认输出位置。
        from app.storage import output_directory
        self.custom_output_dir = output_directory()
        self.clear()
        self._update_direction_labels()

    # ---------------------------------------------------------------- 输出位置
    def _target_for(self, source: str) -> str:
        manual = self._manual_targets.get(source)
        if manual:
            return manual
        if self.custom_output_dir is not None:
            return str(self.custom_output_dir / (Path(source).stem + self.output_suffix))
        return str(Path(source).with_suffix(self.output_suffix))

    def _status_for(self, target: str) -> str:
        return tr('待转换 · 同名文件已存在') if os.path.lexists(target) else "待转换"

    def _update_output_field(self):
        if self.custom_output_dir is not None:
            self.output_path.setFullText(f"统一输出到：{self.custom_output_dir}")
            self.btn_reset_dir.setVisible(True)
            manual_count = len(self._manual_targets)
            if manual_count:
                self.output_hint.setText(
                    tr('未单独指定的文件统一保存在此文件夹（已单独指定 {p0} 份）。', p0=f'{manual_count}')
                )
            else:
                self.output_hint.setText(tr('所有输出文件统一保存在这个文件夹。'))
        else:
            self.output_path.setFullText("与源文件相同文件夹")
            self.btn_reset_dir.setVisible(bool(self._manual_targets))
            self.output_hint.setText(
                tr('每份 {p0} 与生成的 {p1} 放在一起。', p0=f'{self.source_kind}', p1=f'{self.target_kind}')
            )
        if self._retry and self._completed:
            self.output_hint.setText(tr('只调整未完成项的输出位置，已生成的文件保留在原处。'))
        elif self._completed and len(self._completed) == self.table.rowCount():
            folders = {Path(result['target']).parent for result in self._completed.values()}
            self.output_hint.setText(tr('{p0} 个文件 · {p1} 个文件夹', p0=len(self._completed), p1=len(folders)))

    def _refresh_targets(self):
        if not self._retry:
            self._completed.clear()
        for row in range(self.table.rowCount()):
            source = self.table.item(row, 0).text()
            if source in self._completed:
                continue
            target = self._target_for(source)
            self._set_item(row, 1, target)
            self._set_item(row, 2, self._status_for(target))
        self._update_output_field()
        self._update_summary()

    def choose_output_dir(self):
        if self._task_dialog is not None:
            return
        path = QFileDialog.getExistingDirectory(self, tr('选择 {p0} 输出目录', p0=f'{self.target_kind}'))
        if not path:
            return
        self.custom_output_dir = Path(path)
        self._message = ""
        self._refresh_targets()

    def reset_output_dir(self):
        if self._task_dialog is not None:
            return
        self.custom_output_dir = None
        self._manual_targets.clear()
        self._refresh_targets()

    def browse_row_target(self, row: int):
        if self._task_dialog is not None:
            return
        if row < 0 or row >= self.table.rowCount():
            return
        source = self.table.item(row, 0).text()
        if self._retry and source in self._completed:
            self._locate_result(source)
            return
        current = self.table.item(row, 1).text() if self.table.item(row, 1) else self._target_for(source)
        # 目录和文件名都已预填，用户最多点两下即可确认，不需要手动输入。
        options = QFileDialog.Option(0) if self.overwrite.isChecked() else QFileDialog.Option.DontConfirmOverwrite
        path, _ = QFileDialog.getSaveFileName(
            self, tr('选择输出 {p0} 文件', p0=f'{self.target_kind}'), current,
            tr('{p0} 文件 (*{p1})', p0=f'{self.target_kind}', p1=f'{self.output_suffix}'), "", options,
        )
        if not path:
            return
        path = str(Path(path).with_suffix(self.output_suffix))
        self._completed.pop(source, None)
        self._manual_targets[source] = path
        self._set_item(row, 1, path)
        self._set_item(row, 2, self._status_for(path))
        self._update_output_field()
        self._update_summary()

    def _locate_result(self, source):
        from app.batchresults import reveal_output
        reveal_output(self, self._completed[source]['target'])

    def _activate_cell(self, row: int, column: int):
        if self._task_dialog is not None:
            return
        if column == 1:
            self.browse_row_target(row)
        elif column == 2:
            source = self.table.item(row, 0).text()
            if source in self._completed:
                self._locate_result(source)
        elif column == 0:
            item = self.table.item(row, 0)
            if item and item.text():
                path = Path(item.text())
                target_dir = path.parent if path.is_file() else path
                if target_dir.exists():
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target_dir)))

    def _on_selection_changed(self):
        self.remove_button.setEnabled(bool(self.table.selectedIndexes()))

    def _show_context_menu(self, pos):
        item = self.table.itemAt(pos)
        if not item:
            return
        row = item.row()
        menu = QMenu(self)
        act_change = menu.addAction(tr('选择输出 {p0} 位置', p0=f'{self.target_kind}'))
        act_change.setEnabled(not (self._retry and self.table.item(row, 0).text() in self._completed))
        act_open_src = menu.addAction(tr('打开源 {p0} 所在目录', p0=f'{self.source_kind}'))
        act_open_dest = menu.addAction(tr('打开输出 {p0} 所在目录', p0=f'{self.target_kind}'))
        menu.addSeparator()
        act_remove = menu.addAction(tr('移除此项'))
        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        if action == act_change:
            self.browse_row_target(row)
        elif action == act_open_src:
            source = self.table.item(row, 0).text() if self.table.item(row, 0) else ""
            if source and Path(source).parent.is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(source).parent)))
        elif action == act_open_dest:
            target = self.table.item(row, 1).text() if self.table.item(row, 1) else ""
            target_dir = Path(target).parent if target else None
            if target_dir and target_dir.is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(target_dir)))
        elif action == act_remove:
            self.table.selectRow(row)
            self.remove_selected()

    # -------------------------------------------------------------------- 汇总
    def _update_summary(self):
        count = self.table.rowCount()
        self.count_label.setText(tr('{p0} 份', p0=f'{count}'))
        self.clear_button.setEnabled(count > 0)
        if self._message:
            self.summary.setText(self._message)
        elif count == 0:
            self.summary.setText(tr('拖入 {p0} 文件或文件夹，或点击上方按钮添加。', p0=f'{self.source_kind}'))
        elif self._retry:
            self.summary.setText(tr('已完成 {p0} / {p1}', p0=len(self._completed), p1=count))
        else:
            manual = len([s for s in (self.table.item(r, 0).text() for r in range(count))
                          if s in self._manual_targets])
            extra = f"，其中 {manual} 份已单独指定位置" if manual else ""
            self.summary.setText(tr('已收集 {p0} 份 {p1}{p2}，确认输出位置后点击“开始转换”。', p0=f'{count}', p1=f'{self.source_kind}', p2=f'{extra}'))

    def _set_message(self, text: str):
        self._message = text
        self._update_summary()

    # -------------------------------------------------------------------- 输入
    def add_files(self):
        if self._task_dialog is not None:
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr('添加 {p0} 文件', p0=f'{self.source_kind}'), "",
            tr('PDF 文档 (*.pdf)') if self.direction == "pdf_to_word" else tr('Word 文档 (*.doc *.docx)'))
        if paths:
            self.inputs.extend(paths)
            self.rescan()

    def add_folder(self):
        if self._task_dialog is not None:
            return
        path = QFileDialog.getExistingDirectory(self, tr('添加待转换文件夹'))
        if path:
            self.inputs.append(path)
            self.rescan()

    def _drop_paths(self, mime_data):
        if self._task_dialog is not None:
            return []
        allowed = DIRECTIONS[self.direction][0]
        paths = []
        for url in mime_data.urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.is_dir() or (path.is_file() and path.suffix.lower() in allowed
                                 and not path.name.startswith("~$")):
                paths.append(str(path))
        return paths

    def _accept_drag(self, event):
        if self._drop_paths(event.mimeData()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            return True
        event.ignore()
        return False

    def dragEnterEvent(self, event):
        self._accept_drag(event)

    def dragMoveEvent(self, event):
        # 不处理会被系统判定为禁止拖放，所以拖动过程中必须持续响应。
        self._accept_drag(event)

    def dropEvent(self, event):
        paths = self._drop_paths(event.mimeData())
        if not paths:
            if event.mimeData().hasUrls():
                self._set_message(f"当前是“{self.source_kind} 转 {self.target_kind}”，只接收 {self.source_kind} 文件或文件夹。")
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.inputs.extend(paths)
        QTimer.singleShot(0, self.rescan)

    def eventFilter(self, watched, event):
        if watched is self.table or watched is self.table.viewport():
            if event.type() == QEvent.Type.KeyPress:
                from app.shortcuts import manager_for
                if manager_for(self).matches('word.remove', event):
                    if self.table.selectedIndexes():
                        self.remove_selected()
                        return True
            if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
                return self._accept_drag(event)
            if event.type() == QEvent.Type.Drop:
                self.dropEvent(event)
                return True
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------ 清单维护
    def clear(self):
        """清空清单时保留已选的统一输出目录。"""
        if self._task_dialog is not None:
            return
        self.inputs.clear()
        self._manual_targets.clear()
        self._completed.clear()
        self._message = ""
        self.table.setRowCount(0)
        self._sync_start()
        self.remove_button.setEnabled(False)
        self.clear_button.setEnabled(False)
        self._update_output_field()
        self._update_summary()

    def rescan(self):
        if self._task_dialog is not None:
            return
        recursive = self.recursive.isChecked()
        inputs = list(self.inputs)
        try:
            files, errors = run_operation(self, f"收集 {self.source_kind} 文件", lambda progress, cancel:
                collect_files(inputs, recursive, cancel, direction=self.direction), cancellable=True)
        except OperationCancelled:
            self._set_message("已取消收集，原清单保留。")
            return
        self._message = ""
        found = set(files)
        self._manual_targets = {k: v for k, v in self._manual_targets.items() if k in found}
        self._completed = {k: v for k, v in self._completed.items() if self._retry and k in found}
        self.table.setRowCount(len(files))
        for row, source in enumerate(files):
            target = self._target_for(source)
            self._set_item(row, 0, source)
            if source in self._completed:
                self._show_success(row, self._completed[source], target)
            else:
                self._set_item(row, 1, target)
                self._set_item(row, 2, self._status_for(target))
        self._sync_start()
        self._on_selection_changed()
        self._update_output_field()
        self._update_summary()
        if errors:
            box = QMessageBox(QMessageBox.Icon.Warning, tr('部分路径未加入'), tr('{p0} 个路径未能读取。', p0=f'{len(errors)}'), parent=self)
            box.setDetailedText("\n".join(errors))
            box.exec()

    def _set_item(self, row, column, text):
        item = QTableWidgetItem(text)
        if column == 1:
            manual = "已单独指定保存位置" if self.table.item(row, 0) and \
                self.table.item(row, 0).text() in self._manual_targets else "双击可选择保存位置"
            item.setToolTip(f"{text}\n\n{manual}")
            if self.table.item(row, 0) and self.table.item(row, 0).text() in self._manual_targets:
                item.setForeground(QColor(ui_color("accent")))
        elif column == 2:
            item.setToolTip(text)
            if text.startswith(tr('跳过')):
                item.setForeground(QColor(ui_color("warning")))
            elif text.startswith(tr('成功')):
                item.setForeground(QColor(ui_color("success")))
            elif text.startswith(tr('失败')):
                item.setForeground(QColor(ui_color("danger")))
            elif "待转换" in text:
                item.setForeground(QColor(ui_color("accent")))
        else:
            item.setToolTip(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.table.setItem(row, column, item)

    def remove_selected(self):
        if self._task_dialog is not None:
            return
        for row in sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True):
            src_item = self.table.item(row, 0)
            if src_item:
                self._manual_targets.pop(src_item.text(), None)
                self._completed.pop(src_item.text(), None)
            self.table.removeRow(row)
        # 把剩余清单当作新的输入，避免下次重扫又把删掉的文件加回来。
        self.inputs = [self.table.item(i, 0).text() for i in range(self.table.rowCount()) if self.table.item(i, 0)]
        self._sync_start()
        self._on_selection_changed()
        # 删除行不改变其它行的输出位置，刷新汇总即可，不必重建整表。
        self._update_output_field()
        self._update_summary()

    # -------------------------------------------------------------------- 转换
    def _sync_start(self):
        count = self.table.rowCount()
        if count == len(self._completed):
            self._retry = False
        self.start.setEnabled(bool(count))
        self.start.setText(tr('重试未完成项') if self._retry else tr('开始转换'))

    def _show_success(self, row, result, requested):
        self._set_item(row, 1, result['target'])
        self.table.item(row, 1).setData(Qt.ItemDataRole.UserRole, requested)
        hint = tr('双击定位文件')
        if self._retry:
            self.table.item(row, 1).setToolTip(result['target'])
        self._set_item(row, 2, tr('成功') + ' · ' + hint)
        self.table.item(row, 2).setToolTip(result['message'] + '\n\n' + hint)

    def convert(self):
        # 弹窗内连续重试也只保留一层调用，下一次按最新清单选择未完成行。
        while self._convert_once():
            pass

    def _convert_once(self):
        if self._task_dialog is not None:
            return
        if self.direction == "word_to_pdf" and not word_available():
            QMessageBox.information(self, tr('需要 Microsoft Word'), tr('未检测到本机 Microsoft Word。请安装并完成首次启动后再转换。'))
            return
        overwrite = self.overwrite.isChecked()
        items = []
        rows = []
        for row in range(self.table.rowCount()):
            source = self.table.item(row, 0).text()
            if self._retry and source in self._completed:
                continue
            output = self.table.item(row, 1)
            requested = None if overwrite else output.data(Qt.ItemDataRole.UserRole)
            requested = requested or output.text().strip()
            rows.append(row)
            items.append((source, requested))
        if not items:
            return
        for source, target in items:
            if not target or Path(target).suffix.lower() != self.output_suffix or not Path(target).is_absolute():
                QMessageBox.warning(self, tr('请调整输出位置'),
                    tr('这份 {p0} 的输出位置不完整，请双击第二列重新选择：\n{p1}', p0=f'{self.source_kind}', p1=f'{target or source}'))
                return
            if not Path(target).parent.is_dir():
                QMessageBox.warning(self, tr('输出文件夹不存在'), tr('请选择已有文件夹：\n{p0}', p0=f'{Path(target).parent}'))
                return
        keys = [os.path.normcase(os.path.realpath(target)) for _, target in items] if overwrite else []
        reserved = [os.path.normcase(os.path.realpath(r['target'])) for r in self._completed.values()] \
            if overwrite and self._retry else []
        counts = Counter(keys + reserved)
        collisions = [i for i, key in enumerate(keys) if counts[key] > 1]
        if collisions:
            box = QMessageBox(QMessageBox.Icon.Warning, tr('输出文件名冲突'),
                tr('多份 {p0} 会写入同一个 {p1} 文件。\n可采用带源扩展名的独立文件名，或返回后逐条调整输出位置。', p0=f'{self.source_kind}', p1=f'{self.target_kind}'), parent=self)
            box.setDetailedText("\n".join(f"{items[i][0]} → {items[i][1]}" for i in collisions))
            rename = box.addButton(tr('采用独立文件名'), QMessageBox.ButtonRole.AcceptRole)
            box.addButton(tr('返回调整'), QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is not rename:
                return
            for index in collisions:
                source, target = items[index]
                target = str(Path(target).with_name(Path(source).name + self.output_suffix))
                items[index] = source, target
                self._manual_targets[source] = target
                self._set_item(rows[index], 1, target)
            keys = [os.path.normcase(os.path.realpath(target)) for _, target in items]
            keys.extend(reserved)
            if len(set(keys)) != len(keys):
                QMessageBox.warning(self, tr('仍存在冲突'),
                    tr('请为每份 {p0} 分别选择不同的 {p1} 保存位置。', p0=f'{self.source_kind}', p1=f'{self.target_kind}'))
                return
        needs_native_import = False
        pdf_mode=self.pdf_mode.currentData()
        if self.direction == "pdf_to_word" and pdf_mode=='word' and word_available():
            def inspect_inputs(progress, cancel):
                for index, (source, _) in enumerate(items):
                    check_cancel(cancel)
                    progress(index, len(items), f"正在检查文字层 · {Path(source).name}")
                    if not needs_text_export(source, cancel):
                        return True
                return False
            try:
                needs_native_import = run_operation(self, "检查 PDF 文字层", inspect_inputs, cancellable=True)
            except OperationCancelled:
                self._set_message("检查已取消，未开始转换。")
                return
        if needs_native_import:
            try:
                if pdf_import_needs_confirmation():
                    accepted = QMessageBox.question(self, tr('首次启用 PDF 转 Word'),
                        tr('Word 的 PDF 导入确认会使后台转换等待。\n是否让 Word 不再重复显示这项确认？\n这与 Word 提示框中的“不再显示”选项相同，会记住此选择。'),
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No)
                    if accepted != QMessageBox.StandardButton.Yes:
                        return
                    allow_pdf_import()
            except (RuntimeError, OSError) as exc:
                QMessageBox.information(self, tr('Word 尚未准备好'), str(exc))
                return
        enhance_scan = self.direction == 'pdf_to_word' and pdf_mode == 'layout' and self.enhance_scan.isChecked()
        try:
            results, cancelled, version = run_operation(self, f"批量 {self.source_kind} 转 {self.target_kind}", lambda progress, cancel:
                convert_batch(items, overwrite, progress, cancel, direction=self.direction, pdf_mode=pdf_mode,
                              enhance_scan=enhance_scan), cancellable=True)
        except Exception as exc:
            QMessageBox.warning(self, tr('转换未启动'), str(exc))
            return
        self._message = ""
        by_source = {r['source']: r for r in results}
        if self._retry:
            by_source.update(self._completed)
        self._completed = {s: r for s, r in by_source.items() if r['state'] == 'success'}
        self._retry = len(self._completed) < self.table.rowCount()
        labels = {"success": tr('成功'), "skipped": tr('跳过'), "failed": tr('失败')}
        all_results = []
        for row in range(self.table.rowCount()):
            source = self.table.item(row, 0).text()
            result = by_source.get(source)
            if result is None:
                self._set_item(row, 2, tr('未处理'))
                continue
            all_results.append(result)
            if result['state'] == 'success':
                output = self.table.item(row, 1)
                requested = output.data(Qt.ItemDataRole.UserRole) or output.text()
                self._show_success(row, result, requested)
            else:
                self._set_item(row, 2, labels[result["state"]] + " · " + result["message"])
        self._sync_start()
        self._update_output_field()

        return self._show_results(all_results, items[len(results):], cancelled, version, labels)

    def _show_results(self, results, unprocessed, cancelled, version, labels):
        outputs = [r['target'] for r in results if r['state'] == 'success']
        counts = Counter(result["state"] for result in results)
        summary = tr('已取消') if cancelled else tr('转换结束')
        for state, label in labels.items():
            summary += f" · {label} {counts[state]}"
        if unprocessed:
            summary += f" · {tr('未处理')} {len(unprocessed)}"
        self.summary.setText(summary)
        message = summary + (tr('\n已完成的输出已保留。') if outputs else '')
        box = QMessageBox(QMessageBox.Icon.Information, tr('转换清单'), message, parent=self)
        details = [f"{labels[r['state']]}：{r['source']} → {r['target']}\n{r['message']}" for r in results]
        details.extend(f"{tr('未处理')}：{source} → {target}" for source, target in unprocessed)
        if version:
            details.insert(0, "Microsoft Word 版本：" + version)
        box.setDetailedText("\n\n".join(details))
        btn_open = btn_retry = None
        if outputs:
            multiple = len({Path(path).parent for path in outputs}) > 1
            btn_open = box.addButton(tr('查看结果') if multiple else tr('打开输出文件夹'), QMessageBox.ButtonRole.ActionRole)
        if self._retry:
            btn_retry = box.addButton(tr('重试未完成项'), QMessageBox.ButtonRole.ActionRole)
        done = box.addButton(tr('完成'), QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(done)
        box.setEscapeButton(done)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()
        if btn_open is not None and clicked is btn_open:
            from app.batchresults import show_outputs
            show_outputs(self, outputs)
        return btn_retry is not None and clicked is btn_retry

    def closeEvent(self, event):
        if self._task_dialog is not None:
            self._task_dialog.request_cancel()
            event.ignore()
        else:
            event.accept()
