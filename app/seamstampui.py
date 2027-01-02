"""Stamp placement: one page, the same full stamp on many pages, or a seam split."""
from app.i18n import tr, mark_text, current_language
from app.themes import current_theme, set_theme_style
import base64
import math
import uuid

from PyQt6.QtCore import QDate, QEvent, QPointF, QRectF, QSignalBlocker, QSize, Qt, QTimer
from PyQt6.QtGui import QBrush, QColor, QCursor, QIcon, QImage, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (QAbstractSpinBox, QBoxLayout, QButtonGroup, QCheckBox, QDateEdit,
                             QDialog, QDialogButtonBox, QFileDialog,
                             QFormLayout, QFrame, QHBoxLayout, QLabel, QMessageBox,
                             QPushButton, QScrollArea, QSizePolicy, QSlider, QStyle, QToolButton,
                             QVBoxLayout, QWidget)

from app.imageui import load_image_asset
from app.icons import toolbar_icon
from app.output import OperationCancelled
from app.pagegeometry import PT_PER_MM
from app.pagetoolsui import ClearComboBox, ClearSpinBox, ElidedComboBox, PageScope, spin_mm
from app.pagepreviewlist import ScrollablePagePreview, draw_fitted_page
from app.pdfio import PdfError
from app.progress import run_operation
from app.runtime import preferences
from app.seamstamp import (DATE_FORMATS, date_label, date_strip, edge_travel, list_groups, move_travel,
                           page_delta, prepare_group, remove_white_background, resize_delta,
                           resize_travel, slice_rect, stamp_date, stamp_layout)
from app.stampimages import save_stamp_image, saved_stamp_names, saved_stamp_path
from app.stampimagesui import StampLibraryDialog


_LAST_STAMP_KEY = 'stamps/lastImage'


def _transparent_preview(image):
    from PIL import Image

    # Bound the live filter to the preview, including when editing a large embedded image.
    if max(image.width(), image.height()) > 1024:
        image = image.scaled(1024, 1024, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    pixels = rgba.constBits().asstring(rgba.sizeInBytes())
    filtered = remove_white_background(Image.frombytes('RGBA', (rgba.width(), rgba.height()), pixels))
    return QImage(filtered.tobytes(), rgba.width(), rgba.height(), rgba.bytesPerLine(),
                  QImage.Format.Format_RGBA8888).copy()


def _transparency_grid():
    # This is a preview of ink on paper, including in the dark application theme.
    tile = QPixmap(14, 14)
    tile.fill(Qt.GlobalColor.white)
    painter = QPainter(tile)
    painter.fillRect(0, 0, 7, 7, QColor('#DDE5E2'))
    painter.fillRect(7, 7, 7, 7, QColor('#DDE5E2'))
    painter.end()
    return QBrush(tile)


class _StampSelector(ClearComboBox):
    def initStyleOption(self, option):
        super().initStyleOption(option)
        field = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                            QStyle.SubControl.SC_ComboBoxEditField, self)
        option.currentText = self.fontMetrics().elidedText(
            option.currentText, Qt.TextElideMode.ElideRight, max(0, field.width() - 4))


class _StampDateEdit(QDateEdit):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        toolbar_icon('field-date', '#3B6654', 16).paint(painter, self.width() - 21, (self.height() - 16) // 2, 16, 16)
        painter.end()

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


def _date_position_icon(right):
    image = QPixmap(36, 36)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor(current_theme().colors['accent']), 2.7))
    if right:
        painter.drawRoundedRect(QRectF(3, 8, 16, 20), 3, 3)
        painter.drawLine(23, 18, 33, 18)
    else:
        painter.drawRoundedRect(QRectF(5, 5, 26, 16), 3, 3)
        painter.drawLine(8, 29, 28, 29)
    painter.end()
    image.setDevicePixelRatio(2)
    return QIcon(image)


def _stamp_mode_icon(mode):
    """Diagram of a single imprint, repeating imprints or one split across sheets."""
    colors = current_theme().colors
    pix = QPixmap(96, 48)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    for x in ([32] if mode == 'single' else [11, 53]):
        paper = QRectF(x, 4, 32, 40)
        painter.setPen(QPen(QColor(colors['muted']), 2))
        painter.setBrush(QColor(colors['surface']))
        painter.drawRoundedRect(paper, 3, 3)
        painter.save()
        painter.setClipRect(paper)
        painter.setPen(QPen(QColor(colors['danger']), 3))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        center = (x + 32 if x == 11 else x) if mode == 'seam' else x + 17
        painter.drawEllipse(QPointF(center, 25), 9, 9)
        painter.restore()
    painter.end()
    pix.setDevicePixelRatio(2)
    return QIcon(pix)


class SeamStampDialog(QDialog):
    def __init__(self, host, groups, selected=None):
        super().__init__(host)
        self.host, self.pages, self.groups = host, tuple(host.ws.pages), groups
        self.image, self.asset, self.preview_options = '', QImage(), None
        self._source_aspect = None
        self._stamp_settings = preferences()
        self._current_saved_stamp = ''
        self.remove_requested, self.loading = False, True
        self.free_x = self.free_y = 0.5
        self._drag = None
        self._last_mode = 'single'
        selected = list(host.ws.target_indices() if selected is None else selected)
        self.opened_selection = selected
        preview = host.ws.preview_index()
        self._single_row = selected[0] if len(selected) == 1 else (0 if preview is None else preview)
        self._single_row = min(max(0, self._single_row), max(0, len(self.pages) - 1))
        self.setWindowTitle(tr('盖章'))
        self.setObjectName('seamStampDialog')
        self.setMinimumSize(780, 540)
        self.resize(1000, 620)
        set_theme_style(self, """
            QDialog#seamStampDialog QComboBox { min-height: 28px; padding: 4px 28px 4px 9px; border-radius: 5px; }
            QDialog#seamStampDialog QComboBox#savedStamps { min-height: 30px; }
            QDialog#seamStampDialog QLineEdit#stampRange { min-height: 28px; }
            QDialog#seamStampDialog QComboBox::drop-down { width: 25px; border-left: 1px solid #D7E8E4; }
            QDialog#seamStampDialog QDoubleSpinBox, QDialog#seamStampDialog QSpinBox { min-height: 28px; padding: 3px 24px 3px 9px; }
            QDialog#seamStampDialog QDoubleSpinBox::up-button, QDialog#seamStampDialog QDoubleSpinBox::down-button,
            QDialog#seamStampDialog QSpinBox::up-button, QDialog#seamStampDialog QSpinBox::down-button { width: 23px; background: #EDF5F0; border-left: 1px solid #D7E8E4; }
            QDialog#seamStampDialog QPushButton { min-height: 28px; padding: 5px 12px; border-radius: 5px; }
            QDialog#seamStampDialog QPushButton#primary { background: #0F766E; color: white; border: 1px solid #0F766E; padding: 6px 22px; }
            QDialog#seamStampDialog QPushButton#primary:disabled { background: #D8E4DE; color: #5E7266; border-color: #D8E4DE; }
            QDialog#seamStampDialog QPushButton#removeGroup { color: #A53930; background: transparent; border: none; }
            QDialog#seamStampDialog QToolButton { min-height: 24px; border: none; background: transparent; padding: 3px 0; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        body = QHBoxLayout()
        body.setSpacing(6)
        self.settings_scroll = QScrollArea(self)
        self.settings_scroll.setWidgetResizable(True)
        self.settings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.settings_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body.addWidget(self.settings_scroll)
        settings = QWidget()
        controls = QVBoxLayout(settings)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)
        self.group = ClearComboBox()
        self.group.addItem(tr('＋ 新增盖章'), '')
        for number, (identifier, value) in enumerate(groups.items(), 1):
            if value.get('mode') == 'per_page':
                name = tr('单页盖章') if len(value['members']) <= 1 else tr('多页盖章')
            else:
                name = tr('骑缝章')
            self.group.addItem(tr('{p0} {p1} · {p2} 页', p0=name, p1=f'{number}', p2=f"{len(value['members'])}"), identifier)
        self.group.setVisible(bool(groups))
        self.group.setAccessibleName(tr('已有盖章'))
        controls.addWidget(self.group)
        stamp_row = QHBoxLayout()
        self.stamp_title = QLabel(tr('选择印章图片'))
        set_theme_style(self.stamp_title, 'font-size: 15px; font-weight: 600;')
        stamp_row.addWidget(self.stamp_title, 1)
        self.saved_stamps = _StampSelector()
        self.saved_stamps.setObjectName('savedStamps')
        self.saved_stamps.setSizeAdjustPolicy(ClearComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.saved_stamps.setPlaceholderText(tr('选择已保存的印章'))
        self.saved_stamps.setAccessibleName(self.saved_stamps.placeholderText())
        try:
            self.saved_stamps.addItems(saved_stamp_names())
        except OSError:
            pass  # The file picker still works if the local library is unavailable.
        self.saved_stamps.currentIndexChanged.connect(self.select_saved_stamp)
        stamp_row.addWidget(self.saved_stamps, 1)
        self.manage_stamps = QPushButton(tr('管理…'))
        self.manage_stamps.setAccessibleName(tr('管理印章'))
        self.manage_stamps.setAutoDefault(False)
        self.manage_stamps.clicked.connect(self.open_stamp_library)
        stamp_row.addWidget(self.manage_stamps)
        controls.addLayout(stamp_row)
        self.seal_preview = QLabel()
        self.seal_preview.setFixedHeight(114)
        self.seal_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_theme_style(self.seal_preview, 'background: rgb(255,255,255); border: 1px dashed #C3D4C9; border-radius: 7px; color: rgb(83,103,98);')
        self.seal_preview.setAccessibleName(tr('完整印章及分片线预览'))
        controls.addWidget(self.seal_preview)
        self.choose = QPushButton(tr('导入并保存…'))
        self.choose.clicked.connect(self.choose_image)
        self.remove_white = QCheckBox(tr('去除白底'))
        self.remove_white.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self.remove_white.toggled.connect(self.update_appearance)
        self.remove_white.toggled.connect(self.sync)
        import_row = QHBoxLayout()
        import_row.setSpacing(12)
        import_row.addWidget(self.choose, 1)
        import_row.addWidget(self.remove_white)
        self.image_feedback = QLabel()
        self.image_feedback.setTextFormat(Qt.TextFormat.PlainText)
        self.image_feedback.setWordWrap(True)
        self.image_feedback.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        set_theme_style(self.image_feedback, """
            background: #FEF2F2; color: #B91C1C; border: 1px solid #FECACA;
            border-radius: 5px; padding: 6px 9px; font-size: 12px;
        """)
        self.image_feedback.hide()
        image_controls = QVBoxLayout()
        image_controls.setSpacing(6)
        image_controls.addLayout(import_row)
        image_controls.addWidget(self.image_feedback)
        controls.addLayout(image_controls)
        self.stamp_mode = ClearComboBox()
        self.stamp_mode.setIconSize(QSize(44, 22))
        for label, value in ((tr('单页盖章'), 'single'), (tr('多页完整盖章'), 'per_page'), (tr('骑缝章'), 'seam')):
            self.stamp_mode.addItem(_stamp_mode_icon(value), label, value)
        self.stamp_mode.setAccessibleName(tr('盖章方式'))
        self.scope = PageScope(self.pages, selected)
        self.scope.range.setObjectName('stampRange')
        self.scope.range.setMinimumWidth(84)
        self.scope.range.textChanged.connect(self.scope.range.setToolTip)
        self.single_page = ClearSpinBox()
        self.single_page.setRange(1, max(1, len(self.pages)))
        self.single_page.setValue(self._single_row + 1)
        self.single_page.setAccessibleName(tr('盖章页'))
        pages = QWidget()
        page_row = QHBoxLayout(pages)
        page_row.setContentsMargins(0, 0, 0, 0)
        page_row.addWidget(self.single_page)
        page_row.addWidget(self.scope, 1)
        form = QFormLayout()
        form.setVerticalSpacing(8)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.addRow(tr('盖章方式'), self.stamp_mode)
        form.addRow(tr('盖章页面'), pages)
        self.width_input = spin_mm(42)
        self._stamp_size = (42 * PT_PER_MM, 42 * PT_PER_MM)
        self.width_input.setRange(1, 1000)
        self.width_input.setDecimals(1)
        self.width_input.setSingleStep(1)
        self.width_input.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.PlusMinus)
        self.width_input.setAccessibleName(tr('完整印章宽度，保持原图比例'))
        form.addRow(tr('印章大小'), self.width_input)
        controls.addLayout(form)
        self.dimensions = QLabel(tr('宽高自动保持比例'))
        set_theme_style(self.dimensions, 'color: #60756A; font-size: 11px;')
        controls.addWidget(self.dimensions)
        self._add_stamp_options(controls)
        self.advanced_toggle = QToolButton()
        self.advanced_toggle.setText(tr('更多设置 · 默认右侧居中'))
        self.advanced_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.toggled.connect(self.show_advanced)
        controls.addWidget(self.advanced_toggle)
        self.advanced = QFrame()
        advanced_form = QFormLayout(self.advanced)
        advanced_form.setContentsMargins(0, 0, 0, 0)
        self.edge = ClearComboBox()
        for label, value in ((tr('右侧'), 'right'), (tr('左侧'), 'left'), (tr('顶部'), 'top'), (tr('底部'), 'bottom')):
            self.edge.addItem(label, value)
        advanced_form.addRow(tr('盖章边'), self.edge)
        self.position = QSlider(Qt.Orientation.Horizontal)
        self.position.setRange(0, 100)
        self.position.setValue(50)
        self.position.setAccessibleName(tr('印章沿页面边缘的位置'))
        advanced_form.addRow(tr('沿边位置'), self.position)
        self.advanced.hide()
        controls.addWidget(self.advanced)
        controls.addStretch()
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        set_theme_style(self.hint, 'color: #60756A; font-size: 11px;')
        self.settings_scroll.setWidget(settings)
        settings.setAutoFillBackground(False)
        for field in (self.date_edit, self.date_format):
            field.ensurePolished()
        field_height = max(self.date_edit.sizeHint().height(), self.date_format.sizeHint().height())
        for field in (self.date_edit, self.date_format):
            field.setFixedHeight(field_height)
        settings.setFixedWidth(max(316, min(352, import_row.sizeHint().width())))
        # Leave room for the scrollbar so feedback and advanced settings never squeeze the form.
        self.settings_scroll.setFixedWidth(settings.width() + 16)
        if import_row.sizeHint().width() > settings.width():
            import_row.setDirection(QBoxLayout.Direction.TopToBottom)
        right = QVBoxLayout()
        right.setSpacing(22)
        self.preview_caption = QLabel(tr('拖动印章放置'))
        set_theme_style(self.preview_caption, 'color: #53685B; font-size: 12px;')
        right.addWidget(self.preview_caption)
        self.preview = ScrollablePagePreview(host.store, self.pages, draw_content=self.draw_preview)
        self.preview.page_changed.connect(self.update_preview_caption)
        self.preview.setToolTip(tr('拖动印章调整位置；拖动右下角调整大小，保持原图比例。'))
        self.preview.viewport().setMouseTracking(True)
        self.preview.viewport().setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.preview.viewport().installEventFilter(self)
        right.addWidget(self.preview, 1)
        body.addLayout(right, 1)
        layout.addLayout(body, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        set_theme_style(self.status, 'color: #53685B; font-size: 12px;')
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.apply_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.apply_button.setText(tr('盖一枚章'))
        self.apply_button.setObjectName('primary')
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr('取消'))
        self.remove = self.buttons.addButton(tr('删除这组'), QDialogButtonBox.ButtonRole.DestructiveRole)
        self.remove.setObjectName('removeGroup')
        self.remove.clicked.connect(self.remove_group)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        footer = QHBoxLayout()
        footer.addWidget(self.hint, 1)
        footer.addWidget(self.buttons)
        layout.addLayout(footer)
        self.stamp_mode.currentIndexChanged.connect(self.on_mode)
        self.edge.currentIndexChanged.connect(self.sync)
        self.scope.mode.currentIndexChanged.connect(self.sync)
        self.scope.range.textChanged.connect(self.sync)
        self.single_page.valueChanged.connect(self.sync)
        self.position.valueChanged.connect(self.sync)
        self.width_input.valueChanged.connect(lambda: self.resize_asset(True))
        current = selected[0] if selected else host.ws.preview_index()
        initial = next((i for i, value in enumerate(groups.values(), 1) if current in value['members']), 0)
        self.group.setCurrentIndex(initial)
        self.group.currentIndexChanged.connect(self.select_group)
        self.select_group()

    def _add_stamp_options(self, controls):
        self.fix_to_page = QCheckBox(tr('固定到页面'))
        self.fix_to_page.setToolTip(tr('固定后无法再单独移动或删除印章。可撤销本次操作。'))
        self.fix_to_page.setAccessibleDescription(self.fix_to_page.toolTip())
        self.fix_to_page.toggled.connect(self.sync)
        controls.addWidget(self.fix_to_page)

        self.date_row = QWidget()
        header = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.date_row)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.add_date = QCheckBox(tr('附加日期'))
        header.addWidget(self.add_date, 1)
        self.date_positions = QWidget()
        self.date_positions.setAccessibleName(tr('日期位置'))
        buttons = QHBoxLayout(self.date_positions)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(0)
        self.date_below, self.date_right = QToolButton(), QToolButton()
        group = QButtonGroup(self.date_positions)
        for button, label in ((self.date_below, tr('下方居中')), (self.date_right, tr('右侧'))):
            button.setCheckable(True)
            button.setText(label)
            button.setAccessibleName(label)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            button.setIcon(_date_position_icon(button is self.date_right))
            button.setObjectName('dateRight' if button is self.date_right else 'dateBelow')
            group.addButton(button)
            buttons.addWidget(button)
        self.date_below.setChecked(True)
        self.date_right.toggled.connect(self._date_changed)
        set_theme_style(self.date_positions, """
            QToolButton#dateBelow, QToolButton#dateRight {
                padding: 2px 7px; min-height: 25px; border: 1px solid #D5E2DE;
                background: #FFFFFF; color: #475569; font-size: 13px;
            }
            QToolButton#dateBelow { border-radius: 0; border-top-left-radius: 6px; border-bottom-left-radius: 6px; }
            QToolButton#dateRight { border-radius: 0; border-top-right-radius: 6px; border-bottom-right-radius: 6px; }
            QToolButton#dateBelow:hover, QToolButton#dateRight:hover { background: #EDF5F0; }
            QToolButton#dateBelow:checked, QToolButton#dateRight:checked {
                background: #E4F2ED; border-color: #0F766E; color: #0F6557; font-weight: 600;
            }
            QToolButton#dateBelow:focus, QToolButton#dateRight:focus { border: 1px dotted #0F766E; }
        """)
        header.addWidget(self.date_positions)
        if header.sizeHint().width() > 316:
            header.setDirection(QBoxLayout.Direction.TopToBottom)
            header.setAlignment(self.date_positions, Qt.AlignmentFlag.AlignLeft)
        controls.addWidget(self.date_row)
        self.date_fields = QWidget()
        fields = QHBoxLayout(self.date_fields)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(10)
        self.date_edit = _StampDateEdit(QDate.currentDate())
        self.date_edit.setMinimumDate(QDate(1, 1, 1))
        self.date_edit.setDisplayFormat('yyyy/MM/dd')
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setKeyboardTracking(False)
        self.date_format = ElidedComboBox()
        for style in DATE_FORMATS:
            self.date_format.addItem('', style)
        set_theme_style(self.date_edit, """
            QDateEdit { min-height: 28px; padding: 4px 5px; background: #FFFFFF; border: 1px solid #D5E2DE;
                        border-radius: 5px; color: #1E293B; font-size: 13px; }
            QDateEdit:focus { border-color: #0F766E; }
            QDateEdit::drop-down { width: 25px; border-left: 1px solid #D7E8E4; }
            QDateEdit::down-arrow { image: none; }
        """)
        for field, title in ((self.date_edit, tr('日期')), (self.date_format, tr('格式'))):
            field.setAccessibleName(title)
            field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            label = QLabel(title)
            label.setBuddy(field)
            column = QVBoxLayout()
            column.setSpacing(3)
            column.addWidget(label)
            column.addWidget(field)
            fields.addLayout(column, 1)
        controls.addWidget(self.date_fields)
        self.date_edit.dateChanged.connect(self._date_changed)
        self.date_format.currentIndexChanged.connect(self._date_changed)
        self.add_date.toggled.connect(self._date_changed)

    def _date_changed(self):
        if self.loading:
            return
        # Keep the mark where the user placed it when the date changes its footprint.
        old = self.preview_options
        if old and old.get('placement') == 'free' and self.preview.rows:
            row = self.preview.current_source_row
            pw, ph = self.host.store.page_size(self.pages[row if row is not None else self.preview.rows[0]])
            w, h, _ = self._layout(self.options())
            if w < pw and h <= ph:
                self.free_x = max(0., min(1., self.free_x * (pw - old['width']) / (pw - w)))
            if h < ph and w <= pw:
                self.free_y = max(0., min(1., self.free_y * (ph - old['height']) / (ph - h)))
        self.sync()
        if self.sender() is self.add_date and self.add_date.isChecked():
            QTimer.singleShot(0, self._reveal_date)

    def _reveal_date(self):
        if self.date_fields.isVisible():
            self.settings_scroll.ensureWidgetVisible(self.date_fields, 0, 4)

    def show_advanced(self, checked):
        self.advanced.setVisible(checked and self.stamp_mode.currentData() == 'seam')
        self.advanced_toggle.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
        if checked:
            QTimer.singleShot(0, self.reveal_advanced)

    def reveal_advanced(self):
        if self.advanced.isVisible():
            self.settings_scroll.ensureWidgetVisible(self.advanced, 0, 0)

    def on_mode(self, *_):
        if self.loading:
            return
        mode = self.stamp_mode.currentData()
        if mode == 'seam' and self._last_mode != 'seam':
            edge = self.edge.currentData()
            along = self.free_y if edge in ('left', 'right') else self.free_x
            self.position.setValue(round(min(1.0, max(0.0, along)) * 100))
        elif mode != 'seam' and self._last_mode == 'seam':
            self.free_x, self.free_y = edge_travel(self.edge.currentData(), self.position.value() / 100)
        self._last_mode = mode
        self.sync()

    def select_group(self, *_):
        self.loading = True
        self.set_saved_stamp_selection('')
        value = self.groups.get(self.group.currentData())
        saved = value or {}
        self.fix_to_page.setChecked(False)
        self.add_date.setChecked(bool(saved.get('date')))
        self.date_edit.setDate(QDate.fromString(saved['date'], Qt.DateFormat.ISODate)
                               if saved.get('date') else QDate.currentDate())
        default_format = 'cn' if current_language() in ('zh-CN', 'zh-TW', 'ja') else 'dash'
        self.date_format.setCurrentIndex(self.date_format.findData(saved.get('date_format', default_format)))
        (self.date_right if saved.get('date_position') == 'right' else self.date_below).setChecked(True)
        self.remove.setVisible(value is not None)
        if value:
            stored = value.get('mode', 'seam')
            if stored != 'per_page':
                mode = 'seam'
            elif len(value['members']) <= 1:
                mode = 'single'
            else:
                mode = 'per_page'
            self.stamp_mode.setCurrentIndex(self.stamp_mode.findData(mode))
            self.set_group_image(value)
            self.scope.mode.setCurrentIndex(self.scope.mode.findData('range'))
            self.scope.range.setText(','.join(str(row + 1) for row in value['members']))
            self.edge.setCurrentIndex(self.edge.findData(value.get('edge', 'right')))
            self.set_stamp_size(value['width'], value['height'])
            self.position.setValue(round(value.get('position', .5) * 100))
            if value.get('placement') == 'free':
                self.free_x, self.free_y = float(value['x']), float(value['y'])
            elif stored == 'per_page':
                self.free_x, self.free_y = edge_travel(value.get('edge', 'right'), value.get('position', .5))
            if mode == 'single' and value['members']:
                self.single_page.setValue(value['members'][0] + 1)
        else:
            self.set_group_image(None)
            self.stamp_mode.setCurrentIndex(self.stamp_mode.findData('single'))
            self.single_page.setValue(self._single_row + 1)
            self.free_x = self.free_y = 0.5
        self._last_mode = self.stamp_mode.currentData()
        self.loading = False
        last = self._stamp_settings.value(_LAST_STAMP_KEY, '', type=str)
        saved = self.saved_stamps.findText(last)
        if not value and saved >= 0:
            self.select_saved_stamp(saved, remember=False)
        else:
            self.sync()

    def set_group_image(self, group):
        self.image = group['image'] if group else ''
        image = QImage.fromData(base64.b64decode(self.image)) if group else QImage()
        self.set_preview_image(image, bool(group and group.get('remove_white')))
        self._source_aspect = image.height() / image.width() if not image.isNull() else None

    def set_saved_stamp_selection(self, name):
        self._current_saved_stamp = name
        with QSignalBlocker(self.saved_stamps):
            self.saved_stamps.setCurrentIndex(self.saved_stamps.findText(name))
        self.saved_stamps.setToolTip(name or self.saved_stamps.placeholderText())
        has_images = self.saved_stamps.count() > 0
        self.saved_stamps.setVisible(has_images)
        self.manage_stamps.setVisible(has_images)
        self.stamp_title.setVisible(not has_images)

    def open_stamp_library(self):
        try:
            names = saved_stamp_names()
        except OSError:
            self.show_image_feedback(tr('无法读取印章列表。'))
            return
        library = StampLibraryDialog(self, names, self._current_saved_stamp)
        library.image_changed.connect(self.saved_stamp_changed)
        library.exec()
        library.deleteLater()

    def saved_stamp_changed(self, old, renamed):
        if self._stamp_settings.value(_LAST_STAMP_KEY, '', type=str) == old:
            if renamed:
                self._stamp_settings.setValue(_LAST_STAMP_KEY, renamed)
            else:
                self._stamp_settings.remove(_LAST_STAMP_KEY)
        index = self.saved_stamps.findText(old)
        if index >= 0:
            with QSignalBlocker(self.saved_stamps):
                if renamed:
                    self.saved_stamps.setItemText(index, renamed)
                else:
                    self.saved_stamps.removeItem(index)
        changed_current = self._current_saved_stamp == old
        self.set_saved_stamp_selection(renamed if changed_current else self._current_saved_stamp)
        if changed_current and not renamed:
            self.set_group_image(self.groups.get(self.group.currentData()))
            self.resize_asset(True)

    def select_saved_stamp(self, index, *, remember=True):
        if index < 0:
            return
        name = self.saved_stamps.itemText(index)
        try:
            asset = load_image_asset(saved_stamp_path(name))
        except (OSError, ValueError):
            self.set_saved_stamp_selection(self._current_saved_stamp)
            self.sync()
            self.show_image_feedback(tr('无法读取已保存的印章，请重新导入。'))
            return
        self.set_stamp_image(asset)
        self.set_saved_stamp_selection(name)
        if remember:
            self._stamp_settings.setValue(_LAST_STAMP_KEY, name)

    def choose_image(self):
        image_filter = tr('PNG、JPEG、GIF、BMP 图片') + ' (*.png *.jpg *.jpeg *.gif *.bmp)'
        path, _ = QFileDialog.getOpenFileName(self, tr('选择印章图片'), '', image_filter, '',
                                              QFileDialog.Option.HideNameFilterDetails)
        if not path:
            return

        def import_stamp(_progress):
            asset = load_image_asset(path, allow_gif_bmp=True)
            try:
                return asset, save_stamp_image(path, asset[0])
            except OSError:
                return asset, ''

        try:
            asset, name = run_operation(self, tr('导入印章'), import_stamp)
        except (OSError, ValueError) as exc:
            self.sync()
            self.show_image_feedback(tr('无法读取图片，请换一张图片。') if isinstance(exc, OSError) else str(exc))
            self.choose.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self.set_stamp_image(asset)
        if not name:
            self.set_saved_stamp_selection('')
            self.show_image_feedback(tr('印章未保存，本次仍可使用。'))
            return
        if self.saved_stamps.findText(name) < 0:
            with QSignalBlocker(self.saved_stamps):
                self.saved_stamps.addItem(name)
        elif self.apply_button.isEnabled():
            self.status.setText(tr('已选用图章库中的相同印章。'))
        self.set_saved_stamp_selection(name)
        self._stamp_settings.setValue(_LAST_STAMP_KEY, name)

    def show_image_feedback(self, message):
        self.image_feedback.setText(message)
        self.image_feedback.setVisible(bool(message))
        self.choose.setAccessibleDescription(message)

    def set_stamp_image(self, asset):
        data, width, height, image = asset
        self.image = base64.b64encode(data).decode('ascii')
        self.set_preview_image(image)
        self._source_aspect = height / width
        self.resize_asset(True)

    def set_preview_image(self, image, remove_white=False):
        self._original_asset = image
        with QSignalBlocker(self.remove_white):
            self.remove_white.setChecked(remove_white)
        self.update_appearance()

    def update_appearance(self):
        self.asset = self._original_asset
        self._appearance_error = ''
        if self.remove_white.isChecked() and not self.asset.isNull():
            try:
                self.asset = _transparent_preview(self._original_asset)
            except ValueError as exc:
                self._appearance_error = str(exc)
        self.remove_white.setAccessibleDescription(self._appearance_error)
        self.show_image_feedback(self._appearance_error)

    def _aspect_ratio(self):
        return self._source_aspect or self.asset.height() / self.asset.width()

    def resize_asset(self, width_changed=True):
        if self.loading:
            return
        if not self.asset.isNull():
            width = self.width_input.value() * PT_PER_MM
            self._stamp_size = width, width * self._aspect_ratio()
        self.sync()

    def set_stamp_size(self, width, height):
        self._stamp_size = width, height
        with QSignalBlocker(self.width_input):
            self.width_input.setValue(width / PT_PER_MM)

    def page_indices(self):
        if self.stamp_mode.currentData() == 'single':
            return [self.single_page.value() - 1]
        return self.scope.indices()

    def options(self):
        if not self.image or self.asset.isNull():
            raise ValueError(tr('先选择印章图片，再确认盖章范围。'))
        if self._appearance_error:
            raise ValueError(self._appearance_error)
        mode = self.stamp_mode.currentData()
        width, height = self._stamp_size
        result = dict(image=self.image, width=width, height=height, edge=self.edge.currentData(),
                      position=self.position.value() / 100,
                      mode='seam' if mode == 'seam' else 'per_page')
        if self.remove_white.isChecked():
            result['remove_white'] = True
        if self.fix_to_page.isChecked():
            result['fixed'] = True
        if result['mode'] == 'per_page':
            result.update(placement='free', x=self.free_x, y=self.free_y)
            if self.add_date.isChecked():
                result.update(date=self.date_edit.date().toString(Qt.DateFormat.ISODate),
                              date_format=self.date_format.currentData(),
                              date_position='right' if self.date_right.isChecked() else 'below')
        return result

    @staticmethod
    def _layout(options):
        return stamp_layout(options['width'], options['height'], stamp_date(options),
                            options.get('date_position', 'below'))

    def update_preview_caption(self, row):
        if self.stamp_mode.currentData() == 'seam':
            text = tr('第 {p0} 页 · 滚轮查看上下页', p0=f'{row + 1}')
        else:
            text = tr('第 {p0} 页 · 拖动印章放置', p0=f'{row + 1}')
        self.preview_caption.setText(text)

    def sync(self, *_):
        if self.loading:
            return
        mode = self.stamp_mode.currentData()
        single = mode == 'single'
        dated = mode != 'seam' and self.add_date.isChecked()
        self.date_row.setVisible(mode != 'seam')
        self.date_positions.setVisible(dated)
        self.date_fields.setVisible(dated)
        if dated and self.date_edit.date() != getattr(self, '_format_day', None):
            self._format_day = self.date_edit.date()
            iso = self.date_edit.date().toString(Qt.DateFormat.ISODate)
            with QSignalBlocker(self.date_format):
                for index, style in enumerate(DATE_FORMATS):
                    self.date_format.setItemText(index, date_label(iso, style))
        self.single_page.setVisible(single)
        self.scope.setVisible(not single)
        self.advanced_toggle.setVisible(mode == 'seam')
        self.advanced.setVisible(mode == 'seam' and self.advanced_toggle.isChecked())
        if self.group.currentData():
            action = tr('保存修改')
        elif single:
            action = tr('盖一枚章')
        elif mode == 'per_page':
            action = tr('多页盖章')
        else:
            action = tr('添加骑缝章')
        self.apply_button.setText(action)
        hints = {
            'single': tr('在预览中把印章拖到任意位置，右下角可调整大小。支持撤销；保存时另存副本。'),
            'per_page': tr('每个所选页面各盖一枚完整印章，可拖到页面任意位置。支持撤销；保存时另存副本。'),
            'seam': tr('同一枚章按页数分片，贴在页面边缘。支持撤销；保存时另存副本。'),
        }
        self.hint.setText(self.fix_to_page.toolTip() if self.fix_to_page.isChecked() else hints[mode])
        self.preview.setToolTip(tr('拖动印章可沿页面边缘移动。') if mode == 'seam'
                                else tr('拖动印章调整位置；拖动右下角调整大小，保持原图比例。'))
        self.seal_preview.setAccessibleName(tr('完整印章预览') if mode != 'seam' else tr('完整印章及分片线预览'))
        place = tr('居中') if self.position.value() == 50 else f'{self.position.value()}%'
        self.advanced_toggle.setText(tr('更多设置 · {p0} · {p1}', p0=self.edge.currentText(), p1=place))
        try:
            indices = self.page_indices()
            self.preview.set_rows(indices, self.group.currentData() or '')
            if not indices:
                raise ValueError(tr('至少选择一页。'))
            if mode == 'seam' and len(indices) < 2:
                raise ValueError(tr('至少选择两页；单页请使用“单页盖章”。'))
            options = self.options()
            # The preview, hit testing and travel bounds all use the combined footprint.
            options['width'], options['height'], self._date_box = self._layout(options)
            text = stamp_date(options)
            if text and text != getattr(self, '_preview_date', ''):
                self._date_image = QImage.fromData(date_strip(text)[0])
                self._preview_date = text
            for ordinal, row in enumerate(indices):
                slice_rect(options['width'], options['height'], len(indices), ordinal,
                           options['edge'], options['position'], *self.host.store.page_size(self.pages[row]),
                           mode=options['mode'], placement=options.get('placement', 'edge'),
                           x=options.get('x'), y=options.get('y'))
            self.preview_options = options
            if single:
                self.status.setText(tr('{p0} 页 · 可拖到页面任意位置 · 图片盖章，不提供数字签名或验签', p0=f'{len(indices)}'))
            elif mode == 'per_page':
                self.status.setText(tr('{p0} 页 · 每页一枚完整印章 · 图片盖章，不提供数字签名或验签', p0=f'{len(indices)}'))
            else:
                thickness = (options['width'] if options['edge'] in ('left', 'right') else options['height']) / len(indices) / PT_PER_MM
                values = dict(p0=len(indices), p1=f'{thickness:.1f}')
                if thickness < 1:
                    status = tr('{p0} 页 · 每片约 {p1} mm · 分片较窄，请核对预览 · 图片盖章，不提供数字签名或验签', **values)
                else:
                    status = tr('{p0} 页 · 每片约 {p1} mm · 图片盖章，不提供数字签名或验签', **values)
                self.status.setText(status)
            enabled = True
        except (ValueError, PdfError) as exc:
            self.preview_options = None
            self.status.setText('' if self._appearance_error else str(exc))
            enabled = False
        # The imported image must remain visible even while the page range or
        # stamping mode needs correcting. Only a valid seam gets slice lines.
        self.remove_white.setEnabled(not self.asset.isNull())
        if not self.asset.isNull():
            height = round(self._stamp_size[1] / PT_PER_MM, 2)
            self.dimensions.setText(tr('{p0} × {p1} mm · 保持原图比例', p0=f'{self.width_input.value():g}', p1=f'{height:g}'))
            self.update_seal_preview(len(self.preview.rows) if self.preview_options else 1)
        else:
            self.dimensions.setText(tr('宽高自动保持比例'))
            self.seal_preview.setText(tr('支持 PNG、JPEG、GIF、BMP'))
        if self.preview.current_source_row is not None:
            self.update_preview_caption(self.preview.current_source_row)
        self.preview.refresh_pages()
        self.apply_button.setEnabled(enabled)

    def stamp_geometry(self, row=None, viewport_pos=None):
        preview = self.preview
        if viewport_pos is not None:
            index = preview.indexAt(viewport_pos.toPoint())
            if not index.isValid():
                return None
            row = preview.rows[index.row()]
        elif row not in preview.rows:
            return None
        else:
            index = preview.model().index(preview.rows.index(row))
        item = preview.visualRect(index)
        options = self.preview_options
        if item.isEmpty() or not options or self.asset.isNull():
            return None
        paper = preview.paper_rect(row, item)
        page_width, page_height = self.host.store.page_size(self.pages[row])
        area, _fraction = slice_rect(options['width'], options['height'], len(preview.rows), preview.rows.index(row),
                                      options['edge'], options['position'], page_width, page_height,
                                      mode=options['mode'], placement=options.get('placement', 'edge'),
                                      x=options.get('x'), y=options.get('y'))
        stamp = QRectF(paper.x() + area.x0 / page_width * paper.width(),
                       paper.y() + area.y0 / page_height * paper.height(),
                       area.width / page_width * paper.width(),
                       area.height / page_height * paper.height())
        return dict(row=row, paper=paper, stamp=stamp, area=area, page=(page_width, page_height))

    def _hit(self, pos):
        geometry = self.stamp_geometry(viewport_pos=pos)
        if geometry is None or not geometry['paper'].contains(pos):
            return None
        options = self.preview_options
        stamp = geometry['stamp']
        handle = QRectF(stamp.right() - 8, stamp.bottom() - 8, 12, 12)
        if options.get('placement') == 'free' and handle.contains(pos):
            kind = 'resize'
        elif stamp.contains(pos):
            kind = 'move'
        else:
            return None
        return dict(kind=kind, origin=QPointF(pos), paper=geometry['paper'], page=geometry['page'],
                    x=self.free_x, y=self.free_y, width=options['width'], height=options['height'],
                    placement=options.get('placement', 'edge'), edge=options['edge'],
                    position=options['position'], slice_width=geometry['area'].width,
                    slice_height=geometry['area'].height)

    def _update_drag(self, pos):
        drag = self._drag
        if not drag:
            return
        dx, dy = page_delta(pos.x() - drag['origin'].x(), pos.y() - drag['origin'].y(),
                            drag['paper'].width(), drag['paper'].height(), *drag['page'])
        if drag['kind'] == 'resize':
            aspect, limit = drag['aspect'], drag['limit']
            minimum = self.width_input.minimum() * PT_PER_MM * drag['factor_x']
            if limit < minimum:
                return
            if pos == drag['origin']:
                self.free_x, self.free_y = drag['x'], drag['y']
                width, height = drag['width'], drag['height']
            else:
                target = (drag['width'] + resize_delta(dx, dy, aspect)) / drag['factor_x'] / PT_PER_MM
                width_pt = round(target, self.width_input.decimals()) * PT_PER_MM * drag['factor_x']
                self.free_x, self.free_y, width, height = resize_travel(
                    drag['x'], drag['y'], drag['width'], drag['height'], width_pt - drag['width'],
                    *drag['page'], aspect, minimum=minimum, maximum=limit)
            self.set_stamp_size(width / drag['factor_x'], height / drag['factor_y'])
            self.sync()
            return
        if drag['placement'] == 'free':
            self.free_x, self.free_y = move_travel(
                drag['x'], drag['y'], dx, dy, *drag['page'], drag['width'], drag['height'])
            self.sync()
            return
        vertical = drag['edge'] in ('left', 'right')
        moved = move_travel(drag['position'], drag['position'], 0 if vertical else dx, dy if vertical else 0,
                            *drag['page'], drag['slice_width'], drag['slice_height'])
        self.position.setValue(round((moved[1] if vertical else moved[0]) * 100))

    def _set_hover_cursor(self, pos):
        hit = self._hit(pos)
        if hit and hit['kind'] == 'resize':
            cursor = Qt.CursorShape.SizeFDiagCursor
        elif hit:
            cursor = Qt.CursorShape.OpenHandCursor
        else:
            cursor = Qt.CursorShape.ArrowCursor
        self.preview.viewport().setCursor(cursor)

    def eventFilter(self, watched, event):
        if watched is self.preview.viewport() and not self.loading:
            kind = event.type()
            if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton and not self._drag:
                hit = self._hit(event.position())
                if hit:
                    if hit['kind'] == 'resize':
                        aspect = hit['height'] / hit['width']
                        factor_x = hit['width'] / self._stamp_size[0]
                        factor_y = hit['height'] / self._stamp_size[1]
                        page_limit = min(min(w, h / aspect) for w, h in (
                            self.host.store.page_size(self.pages[row]) for row in self.preview.rows))
                        limit_mm = min(page_limit / factor_x / PT_PER_MM, self.width_input.maximum())
                        # Round the limit down to a width the input can represent.
                        scale = 10 ** self.width_input.decimals()
                        hit.update(aspect=aspect, factor_x=factor_x, factor_y=factor_y,
                                   limit=math.floor(limit_mm * scale) / scale * PT_PER_MM * factor_x)
                    self._drag = hit
                    self.preview.viewport().setFocus()
                    self.preview.viewport().setCursor(Qt.CursorShape.SizeFDiagCursor if hit['kind'] == 'resize'
                                                      else Qt.CursorShape.ClosedHandCursor)
                    return True
            elif kind == QEvent.Type.MouseMove:
                if self._drag:
                    self._update_drag(event.position())
                    return True
                self._set_hover_cursor(event.position())
            elif kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton and self._drag:
                self._update_drag(event.position())
                self._drag = None
                self._set_hover_cursor(event.position())
                return True
            elif kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape and self._drag:
                drag, self._drag = self._drag, None
                if drag['placement'] == 'free':
                    self.free_x, self.free_y = drag['x'], drag['y']
                    if drag['kind'] == 'resize':
                        self.set_stamp_size(drag['width'] / drag['factor_x'], drag['height'] / drag['factor_y'])
                else:
                    self.position.setValue(round(drag['position'] * 100))
                self.sync()
                self._set_hover_cursor(QPointF(watched.mapFromGlobal(QCursor.pos())))
                return True
        return super().eventFilter(watched, event)

    def draw_preview(self, painter, rectangle, row, image):
        draw_fitted_page(painter, rectangle, image)
        options = self.preview_options
        if not options or self.asset.isNull():
            return
        indices = self.preview.rows
        page_width, page_height = self.host.store.page_size(self.pages[row])
        area, fraction = slice_rect(options['width'], options['height'], len(indices), indices.index(row),
                                   options['edge'], options['position'], page_width, page_height,
                                   mode=options['mode'], placement=options.get('placement', 'edge'),
                                   x=options.get('x'), y=options.get('y'))
        target = QRectF(rectangle.x() + area.x0 / page_width * rectangle.width(),
                        rectangle.y() + area.y0 / page_height * rectangle.height(),
                        area.width / page_width * rectangle.width(), area.height / page_height * rectangle.height())
        source = QRectF(fraction[0] * self.asset.width(), fraction[1] * self.asset.height(),
                        (fraction[2] - fraction[0]) * self.asset.width(), (fraction[3] - fraction[1]) * self.asset.height())
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if self._date_box is not None:
            self._draw_dated(painter, target)
        else:
            painter.drawImage(target, self.asset, source)
        painter.setPen(QPen(QColor('#0F766E'), 1, Qt.PenStyle.DashLine))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(target)
        if options.get('placement') == 'free':
            handle = QRectF(target.right() - 7, target.bottom() - 7, 8, 8)
            painter.setBrush(QColor('#0F766E'))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRect(handle)
        painter.restore()

    def _draw_dated(self, painter, target):
        options = self.preview_options
        sx, sy = target.width() / options['width'], target.height() / options['height']
        width, height = self._stamp_size
        painter.drawImage(QRectF(target.x(), target.y(), width * sx, height * sy), self.asset)
        box = self._date_box
        painter.drawImage(QRectF(target.x() + box.x0 * sx, target.y() + box.y0 * sy,
                                 box.width * sx, box.height * sy), self._date_image)

    def update_seal_preview(self, count):
        if self.stamp_mode.currentData() != 'seam':
            count = 1
        if self.preview_options and self._date_box is not None:
            width, height = self.preview_options['width'], self.preview_options['height']
            scale = min(282 / width, 104 / height)
            ratio = self.devicePixelRatioF()
            seal = QImage(max(1, round(width * scale * ratio)), max(1, round(height * scale * ratio)),
                          QImage.Format.Format_ARGB32_Premultiplied)
            seal.setDevicePixelRatio(ratio)
            seal.fill(Qt.GlobalColor.transparent)
            painter = QPainter(seal)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            self._draw_dated(painter, QRectF(0, 0, width * scale, height * scale))
            painter.end()
        else:
            seal = self.asset.scaled(240, 110, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        painter = QPainter(seal)
        if self.remove_white.isChecked() and not self._appearance_error:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOver)
            painter.fillRect(seal.rect(), _transparency_grid())
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setPen(QPen(QColor('#6C8B7C'), 1))
        for index in range(1, count, max(1, (count + 79) // 80)):
            if self.edge.currentData() in ('left', 'right'):
                x = round(seal.width() * index / count)
                painter.drawLine(x, 0, x, seal.height())
            else:
                y = round(seal.height() * index / count)
                painter.drawLine(0, y, seal.width(), y)
        painter.end()
        self.seal_preview.setPixmap(QPixmap.fromImage(seal))

    def done(self, result):
        self.preview.shutdown()
        super().done(result)

    def remove_group(self):
        self.remove_requested = True
        self.accept()


def open_seam_stamps(host):
    if not host.ws.pages or not host._allow_operation('content_edit'):
        return
    before = tuple(host.ws.pages)
    selected = host.ws.target_indices()
    try:
        groups = run_operation(host, tr('读取盖章'), lambda progress, cancel:
                               list_groups(host.store, before, progress, cancel), cancellable=True)
        dialog = SeamStampDialog(host, groups, selected)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.deleteLater()
            return
        group = dialog.group.currentData() or f'zhixu-seam-{uuid.uuid4().hex}'
        previous = groups.get(group, {}).get('members', [])
        remove = dialog.remove_requested
        indices, options = ([], {}) if remove else (dialog.page_indices(), dialog.options())
        dialog.deleteLater()
        action = '删除盖章' if remove else '应用盖章'
        changes = run_operation(host, action, lambda progress, cancel:
            prepare_group(host.store, before, indices, options, group, previous=previous,
                          remove=remove, progress=progress, cancel=cancel), cancellable=True)
        if tuple(host.ws.pages) != before:
            raise ValueError('工作区已改变，请重新操作。')
        host.ws.edit_pages(changes, action)
        host.refresh()
        if options.get('fixed'):
            message = tr('印章已固定到页面')
        elif options.get('mode') == 'seam':
            message = tr('已分片盖骑缝章')
        elif len(indices) == 1:
            message = tr('已在当前页盖章')
        else:
            message = tr('已逐页盖完整印章')
        host.statusBar().showMessage(host.shortcut_manager.describe(mark_text('这组印章已删除；Ctrl+Z 可撤销。') if remove else
                                    tr('{p0}，共 {p1} 页；Ctrl+Z 可撤销。', p0=f'{message}', p1=f'{len(indices)}')), 6500)
    except OperationCancelled:
        host.statusBar().showMessage(tr('已取消，页面未修改。'), 5000)
    except (ValueError, PdfError) as exc:
        QMessageBox.warning(host, tr('无法处理盖章'), str(exc))
