"""Compression preview prepared in temporary files, exported only on request."""
from __future__ import annotations
from app.i18n import tr
from app.themes import set_theme_style

from dataclasses import replace
import os
from pathlib import Path
import re
from uuid import uuid4

from PyQt6.QtCore import QSignalBlocker, QSize, Qt, QTimer
from PyQt6.QtWidgets import (
    QAbstractSpinBox, QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QMessageBox,
    QLineEdit, QPushButton, QRadioButton, QVBoxLayout, QWidget,
)

from app.exportdialogs import hint, new_pdf_path
from app.icons import toolbar_icon
from app.output import OperationCancelled, check_cancel
from app.pdfio import PdfError, WriteNeedsConfirmation, WriteOptions, WriteResult
from app.progress import OperationThread, run_operation
from app.compressionpreview import CompressionPreview
from app.pagetoolsui import ClearComboBox, ClearSpinBox
from app.runtime import preferences
from app.storage import TemporaryWorkspace


def size_text(size, limit=0):
    # Web upload limits may count decimal MB. Never round a passing size up to its limit.
    if size < limit <= 1_000_000 and limit - size <= 50:
        return f"{size / 1000:.3f}".rstrip('0') + " KB"
    if size < 1_000_000:
        return f"{size / 1000:.1f} KB"
    if size < limit and limit - size <= 5000:
        return f"{size / 1_000_000:.6f}".rstrip('0') + " MB"
    return f"{size / 1_000_000:.2f} MB"


def target_bytes(text):
    text = text.strip().replace(',', '.')
    if not re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,2})?', text):
        return 0
    whole, _, fraction = text.partition('.')
    return int(whole) * 1_000_000 + int(fraction.ljust(2, '0')) * 10_000


class _CompressionNumber(QAbstractSpinBox):
    """Keep the full draft visible, including numbers outside the allowed range."""
    def __init__(self, settings, key, minimum, maximum, default):
        super().__init__()
        self.settings, self.key = settings, key
        self.minimum, self.maximum = minimum, maximum
        self.range_text = f'{minimum}–{maximum}'
        self.setButtonSymbols(self.ButtonSymbols.PlusMinus)
        self.lineEdit().setText(str(settings.value(key, default)))
        if self.value() is None:
            self.lineEdit().setText(str(default))
        self.last_saved = self.value()
        self.editingFinished.connect(self.remember)

    def value(self):
        number, ok = self.locale().toInt(self.text().strip())
        return number if ok and self.minimum <= number <= self.maximum else None

    def remember(self):
        value = self.value()
        if value is not None and value != self.last_saved:
            self.settings.setValue(self.key, value)
            self.last_saved = value

    def stepEnabled(self):
        flags = self.StepEnabledFlag.StepNone
        value = self.value()
        if value is not None:
            if value < self.maximum:
                flags |= self.StepEnabledFlag.StepUpEnabled
            if value > self.minimum:
                flags |= self.StepEnabledFlag.StepDownEnabled
        return flags

    def stepBy(self, steps):
        value = self.value()
        if value is not None:
            self.lineEdit().setText(str(max(self.minimum, min(self.maximum, value + steps))))
            self.selectAll()

    def wheelEvent(self, event):
        event.ignore()


class CompressionDialog(QDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.folder = TemporaryWorkspace('compress')
        self.baseline = None
        self.lossless = None
        self.result = None
        self._last_options = self._last_result = None
        self._preview_sources = set()
        self._busy = False
        self._closing_result = None
        self._worker = None
        self._auto = False
        self._within_limit = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._advance)
        self.setWindowTitle(tr('压缩 PDF'))
        self.resize(1100, 780)
        self.setMinimumSize(820, 580)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # Top control card -------------------------------------------------------
        control_card = QFrame()
        control_card.setObjectName("dialogCard")
        control_layout = QVBoxLayout(control_card)
        control_layout.setContentsMargins(14, 12, 14, 10)
        control_layout.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(10)
        settings = preferences()
        self.by_profile = QRadioButton(tr('压缩档位'))
        self.by_profile.setChecked(True)
        row.addWidget(self.by_profile)
        self.profile = ClearComboBox()
        self.profile.setAccessibleName(tr('压缩档位'))
        for name, key in ((tr("原画质（推荐）· 无损优化"), "quality"), (tr("高质量 · 300 DPI"), "high"),
                          (tr("均衡 · 200 DPI"), "balanced"), (tr("适合外发 · 150 DPI"), "send"),
                          (tr("小体积 · 120 DPI"), "small"), (tr("自定义…"), "custom")):
            self.profile.addItem(name, key)
        row.addWidget(self.profile, 1)
        row.addSpacing(10)
        self.by_size = QRadioButton(tr('文件小于'))
        row.addWidget(self.by_size)
        self.target_mb = QLineEdit()
        self.target_mb.setAccessibleName(tr('文件大小上限（MB）'))
        self.target_mb.setFixedWidth(94)
        self.target_mb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        saved = settings.value('compression/target_mb', '3', type=str)
        self.target_mb.setText(saved if target_bytes(saved) else '3')
        row.addWidget(self.target_mb)
        row.addWidget(QLabel('MB'))
        self.calculate = QPushButton(tr('开始压缩'))
        self.calculate.setCursor(Qt.CursorShape.PointingHandCursor)
        self.calculate.setAutoDefault(False)
        self.calculate.clicked.connect(self.prepare)
        self.cancel = QPushButton(tr('取消计算'))
        self.cancel.clicked.connect(self._cancel)
        self.cancel.setAutoDefault(False)
        control_layout.addLayout(row)
        set_theme_style(self.profile, 'QComboBox { min-height: 24px; }')
        if settings.value('compression/by_size', False, type=bool):
            self.by_size.setChecked(True)

        self.advanced = QWidget()
        advanced_layout = QGridLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 2, 0, 2)
        advanced_layout.setHorizontalSpacing(10)
        self.dpi = _CompressionNumber(settings, 'compression/dpi', 72, 600, WriteOptions.compression_dpi)
        self.dpi.setAccessibleName(tr('彩色和灰度图片的目标分辨率'))
        self.quality = _CompressionNumber(settings, 'compression/quality', 40, 100, WriteOptions.compression_quality)
        self.quality.setAccessibleName(tr('图片编码质量'))
        self.grayscale = QCheckBox(tr('转为灰度（会移除颜色）'))
        self.dpi_label = f"{tr('图片分辨率')} ({self.dpi.range_text} DPI)"
        self.quality_label = f"{tr('图片质量')} ({self.quality.range_text})"
        advanced_layout.addWidget(QLabel(self.dpi_label), 0, 0)
        advanced_layout.addWidget(self.dpi, 0, 1)
        advanced_layout.addWidget(QLabel(self.quality_label), 0, 2)
        advanced_layout.addWidget(self.quality, 0, 3)
        advanced_layout.addWidget(self.grayscale, 0, 4)
        control_layout.addWidget(self.advanced)
        self.advanced.hide()

        self.note = hint(control_layout, '')

        summary_sep = QFrame()
        summary_sep.setFixedHeight(1)
        set_theme_style(summary_sep, "background: #E5EEEC; border: none;")
        control_layout.addWidget(summary_sep)

        status_row = QHBoxLayout()
        status_row.setSpacing(12)
        self.summary = QLabel()
        set_theme_style(self.summary, 'font-size: 15px; font-weight: 600; color: #134E4A; background: transparent;')
        status_row.addWidget(self.summary)
        self.result_note = QLabel('')
        self.result_note.setObjectName("hint")
        self.result_note.setWordWrap(True)
        self.result_note.hide()
        status_row.addWidget(self.result_note, 1)
        status_row.addWidget(self.calculate, 0, Qt.AlignmentFlag.AlignRight)
        status_row.addWidget(self.cancel, 0, Qt.AlignmentFlag.AlignRight)
        self.summary.setMinimumHeight(32)
        control_layout.addLayout(status_row)
        layout.addWidget(control_card)

        # Unified comparison workspace card --------------------------------------
        compare_card = QFrame()
        compare_card.setObjectName("compareCard")
        set_theme_style(compare_card, """
            QFrame#compareCard {
                background: #FFFFFF;
                border: 1px solid #DFE8E3;
                border-radius: 10px;
            }
            QFrame#compareToolbar {
                background: #F8FBFA;
                border: none;
                border-bottom: 1px solid #E5EEEC;
                border-top-left-radius: 9px;
                border-top-right-radius: 9px;
            }
            QFrame#compareColumns {
                background: #FFFFFF;
                border: none;
                border-bottom: 1px solid #E5EEEC;
            }
            QFrame#compareColumns QWidget {
                background: transparent;
            }
            QFrame#compareToolbar QPushButton[toolZoom="true"] {
                min-height: 22px;
                padding: 3px 0;
                border-radius: 6px;
                font-size: 14px;
            }
            QLabel#colTitle {
                color: #1E293B;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#colMeta {
                color: #526B65;
                font-size: 14px;
                font-weight: 600;
            }
            QLabel#colSavings {
                color: #0F766E;
                background: #EAF4EF;
                border-radius: 4px;
                padding: 1px 6px;
                font-size: 11px;
                font-weight: 600;
            }
        """)
        compare_layout = QVBoxLayout(compare_card)
        compare_layout.setContentsMargins(0, 0, 0, 0)
        compare_layout.setSpacing(0)

        toolbar_frame = QFrame()
        toolbar_frame.setObjectName("compareToolbar")
        toolbar = QHBoxLayout(toolbar_frame)
        toolbar.setContentsMargins(12, 6, 12, 6)
        toolbar.setSpacing(6)
        page_label = QLabel(tr('页码'))
        page_label.setObjectName("hint")
        toolbar.addWidget(page_label)
        self.prev_page = QPushButton()
        self.prev_page.setIcon(toolbar_icon('chevron-left', '#526B65', 14))
        self.prev_page.setIconSize(QSize(14, 14))
        self.prev_page.setProperty("toolZoom", True)
        self.prev_page.setAccessibleName(tr('上一页'))
        self.prev_page.setToolTip(tr('上一页'))
        self.prev_page.setFixedWidth(30)
        self.prev_page.setEnabled(False)
        self.prev_page.setCursor(Qt.CursorShape.PointingHandCursor)
        toolbar.addWidget(self.prev_page)
        self.page = ClearSpinBox()
        self.page.setRange(1, len(owner.ws.pages))
        self.page.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.page.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.page.setFixedWidth(48)
        self.page.setKeyboardTracking(False)
        self.page.setAccessibleName(tr('跳转预览页'))
        self.page.setEnabled(False)
        toolbar.addWidget(self.page)
        page_total = QLabel(f'/ {len(owner.ws.pages)}')
        page_total.setObjectName("hint")
        toolbar.addWidget(page_total)
        self.next_page = QPushButton()
        self.next_page.setIcon(toolbar_icon('chevron-right', '#526B65', 14))
        self.next_page.setIconSize(QSize(14, 14))
        self.next_page.setProperty("toolZoom", True)
        self.next_page.setAccessibleName(tr('下一页'))
        self.next_page.setToolTip(tr('下一页'))
        self.next_page.setFixedWidth(30)
        self.next_page.setEnabled(False)
        self.next_page.setCursor(Qt.CursorShape.PointingHandCursor)
        toolbar.addWidget(self.next_page)
        self.prev_page.clicked.connect(self.page.stepDown)
        self.next_page.clicked.connect(self.page.stepUp)
        toolbar.addStretch()
        self.zoom_out = QPushButton('−')
        self.zoom_out.setProperty("toolZoom", True)
        self.zoom_out.setAccessibleName(tr('缩小两侧预览'))
        self.zoom_out.setFixedWidth(34)
        self.zoom_out.setEnabled(False)
        toolbar.addWidget(self.zoom_out)
        self.zoom = ClearComboBox()
        self.zoom.setAccessibleName(tr('两侧预览缩放'))
        for name, value in ((tr('适合页面'), 'page'), (tr('适合宽度'), 'width'), ('100%', 100),
                            ('150%', 150), ('200%', 200), ('300%', 300), ('400%', 400)):
            self.zoom.addItem(name, value)
        self.zoom.setMinimumWidth(116)
        self.zoom.setEnabled(False)
        toolbar.addWidget(self.zoom)
        self.zoom_in = QPushButton('+')
        self.zoom_in.setProperty("toolZoom", True)
        self.zoom_in.setAccessibleName(tr('放大两侧预览'))
        self.zoom_in.setFixedWidth(34)
        self.zoom_in.setEnabled(False)
        toolbar.addWidget(self.zoom_in)
        compare_layout.addWidget(toolbar_frame)

        columns_frame = QFrame()
        columns_frame.setObjectName("compareColumns")
        headings = QHBoxLayout(columns_frame)
        headings.setContentsMargins(0, 0, 0, 0)
        headings.setSpacing(0)

        left_col = QHBoxLayout()
        left_col.setContentsMargins(14, 6, 12, 6)
        left_col.setSpacing(8)
        before_lbl = QLabel(tr('压缩前'))
        before_lbl.setObjectName("colTitle")
        left_col.addWidget(before_lbl)
        self.before_meta = QLabel('')
        self.before_meta.setObjectName("colMeta")
        left_col.addWidget(self.before_meta)
        left_col.addStretch()
        left_box = QWidget()
        left_box.setLayout(left_col)
        headings.addWidget(left_box, 1)

        mid_sep = QFrame()
        mid_sep.setFixedWidth(1)
        set_theme_style(mid_sep, "background: #E5EEEC; border: none;")
        headings.addWidget(mid_sep)

        right_col = QHBoxLayout()
        right_col.setContentsMargins(14, 6, 14, 6)
        right_col.setSpacing(8)
        after_lbl = QLabel(tr('压缩后'))
        after_lbl.setObjectName("colTitle")
        right_col.addWidget(after_lbl)
        self.after_meta = QLabel('')
        self.after_meta.setObjectName("colMeta")
        right_col.addWidget(self.after_meta)
        self.savings_badge = QLabel('')
        self.savings_badge.setObjectName("colSavings")
        self.savings_badge.hide()
        right_col.addWidget(self.savings_badge)
        right_col.addStretch()
        right_box = QWidget()
        right_box.setLayout(right_col)
        headings.addWidget(right_box, 1)
        compare_layout.addWidget(columns_frame)

        self.comparison = CompressionPreview(self)
        self.comparison.stopped.connect(self._preview_stopped)
        self.page.valueChanged.connect(lambda page: (self.comparison.scroll_to_page(page - 1), self._sync_page_nav()))
        self.comparison.page_changed.connect(self._page_changed)
        self.zoom.currentIndexChanged.connect(lambda: self.comparison.set_zoom(self.zoom.currentData()))
        self.zoom_out.clicked.connect(lambda: self.comparison.step_zoom(-1))
        self.zoom_in.clicked.connect(lambda: self.comparison.step_zoom(1))
        self.comparison.zoom_changed.connect(self._zoom_changed)
        compare_layout.addWidget(self.comparison, 1)
        layout.addWidget(compare_card, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        hint(footer, tr('两侧同步 · 滚轮翻页 · Ctrl+滚轮缩放 · 拖动查看细节'))
        footer.setStretch(0, 1)
        close = QPushButton(tr('关闭'))
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        self.export = QPushButton(tr('另存压缩结果…'))
        self.export.setAutoDefault(False)
        self.export.setEnabled(False)
        self.export.clicked.connect(self.save_result)
        footer.addWidget(self.export)
        layout.addLayout(footer)
        self.by_size.toggled.connect(self.invalidate)
        self.profile.currentIndexChanged.connect(self._select_profile)
        self.profile.activated.connect(lambda: self.by_profile.setChecked(True))
        self.target_mb.textChanged.connect(self._select_size)
        self.target_mb.returnPressed.connect(self._submit_size)
        self.dpi.lineEdit().textChanged.connect(self.invalidate)
        self.quality.lineEdit().textChanged.connect(self.invalidate)
        self.grayscale.toggled.connect(self.invalidate)
        self.invalidate()

    def showEvent(self, event):
        super().showEvent(event)
        if self._auto and not self._worker:
            page = self.owner.ws.pages[self.page.value() - 1]
            self.comparison.original = getattr(self.owner, '_page_images', {}).get(page.render_key)
            self._timer.start(80)

    def _select_profile(self):
        if self.by_profile.isChecked():
            self.invalidate()
        else:
            self.by_profile.setChecked(True)

    def _select_size(self):
        if self.by_size.isChecked():
            self.invalidate()
        else:
            self.by_size.setChecked(True)

    def _submit_size(self):
        self.by_size.setChecked(True)
        if self._timer.isActive():
            self._timer.stop()
            self._advance()

    def _sync_action_emphasis(self):
        has_result = self.result is not None and self._within_limit
        for btn, primary in ((self.calculate, not has_result), (self.export, has_result)):
            if btn.property("primary") == primary:
                continue
            btn.setProperty("primary", primary)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _sync_page_nav(self):
        ready = not self._busy and self.result is not None
        self.prev_page.setEnabled(ready and self.page.value() > self.page.minimum())
        self.next_page.setEnabled(ready and self.page.value() < self.page.maximum())

    def invalidate(self):
        self._timer.stop()
        self._auto = False
        self.result = None
        self._within_limit = False
        self.before_meta.clear()
        self.after_meta.clear()
        self.savings_badge.hide()
        self.result_note.hide()
        self.comparison.clear(tr('正在生成预览…'))
        key = 'target' if self.by_size.isChecked() else self.profile.currentData()
        self.profile.setToolTip(self.profile.currentText())
        self.advanced.setVisible(key == "custom")
        options = self._options()
        if self._worker and (options is None or self._stage == 'candidate'):
            self._worker.cancel_event.set()
        self.summary.setVisible(options is not None)
        if options is None:
            message = (tr('请输入 0.01 到 9999.99 之间的 MB 数值，最多两位小数。') if key == 'target'
                       else self.dpi_label if self.dpi.value() is None else self.quality_label)
            self.note.setText(message)
            self.summary.clear()
            self.comparison.clear(message)
            self._set_busy(False)
            return
        notes = {
            "quality": tr("更改设置后自动预览。原画质保留图片像素，仅做无损优化。"),
            "high": tr("高质量：高分辨率图片按需降至 300 DPI，JPEG 质量 92；无损线稿继续使用无损编码。"),
            "balanced": tr("均衡：高分辨率图片按需降至 200 DPI，JPEG 质量 85，兼顾阅读清晰度与文件大小。"),
            "send": tr("适合外发：高分辨率图片按需降至 150 DPI，JPEG 质量 80，请核对小字与细线。"),
            "small": tr("小体积：高分辨率图片按需降至 120 DPI，JPEG 质量 72，图片细节损失更明显。"),
            "custom": tr("自定义：图片按需降至 {p0} DPI，JPEG 质量 {p1}；质量 100 仍不等于无损。",
                         p0=options.compression_dpi, p1=options.compression_quality),
        }
        if key == 'target':
            self.note.setText(tr('优先保留原画质，必要时自动降低图片质量和分辨率。按 1 MB = 1,000,000 字节计算。'))
        elif key == 'quality':
            self.note.setText(notes[key])
        else:
            self.note.setText(notes[key] + tr(' 文字和矢量内容保留；黑白图片不降采样。'))
        self._auto = True
        self.summary.setText(tr('正在生成预览…'))
        if self.isVisible() and not self._worker and self._cached(options):
            self._finish(options)
            return
        self._set_busy(False)
        if self.isVisible():
            # Wait for a pause in numeric input. A preset change is one complete action.
            typing = key == 'custom' or (key == 'target' and self.target_mb.hasFocus())
            self._timer.start(300 if typing else 70)

    def _options(self):
        if self.by_size.isChecked():
            limit = target_bytes(self.target_mb.text())
            return WriteOptions(compression='target', compression_target_bytes=limit) if limit else None
        key = self.profile.currentData()
        if key != "custom":
            return WriteOptions(compression=key)
        dpi, quality = self.dpi.value(), self.quality.value()
        if dpi is None or quality is None:
            return None
        return WriteOptions(compression=key, compression_dpi=dpi, compression_quality=quality,
                            compression_grayscale=self.grayscale.isChecked())

    def _set_busy(self, busy):
        # Only explicit, modal operations lock the inputs. Auto preview remains editable.
        self._busy = busy
        ready = not busy and self.result is not None
        options = self._options()
        self.calculate.setVisible(not ready and not self._worker and not self._auto and options is not None)
        self.calculate.setEnabled(not busy and options is not None)
        self.cancel.setVisible(self._auto or self._worker is not None)
        self.cancel.setEnabled(self._auto)
        for control in (self.by_profile, self.by_size, self.profile, self.advanced, self.target_mb):
            control.setEnabled(not busy)
        self.page.setEnabled(ready)
        self._sync_page_nav()
        self.zoom.setEnabled(ready)
        self.zoom_in.setEnabled(ready)
        self.zoom_out.setEnabled(ready)
        self.export.setEnabled(ready and self._within_limit)
        self._sync_action_emphasis()

    def _cached(self, options):
        if self._last_options is not None and self._last_options == options:
            return self._last_result
        if options.compression == 'quality':
            return self.lossless
        if options.compression == 'target':
            limit = options.compression_target_bytes
            for result in (self.lossless, self.baseline):
                if result and self._size(result) < limit:
                    return result
            if (self._last_result and not self._last_options.compression_grayscale
                    and limit * .95 <= self._size(self._last_result) < limit):
                return self._last_result
        return None

    def _size(self, result):
        return len(self.owner.store._source(result.pages[0].source_id).data)

    def _step(self, options):
        if not self.baseline:
            return 'baseline', list(self.owner.ws.pages), WriteOptions(outline=getattr(self.owner.ws, 'outline', None))
        if not self.lossless:
            return 'lossless', list(self.baseline.pages), WriteOptions(compression='quality')
        # High quality distinguishes originally lossless images. A color
        # conversion also invalidates comparisons made on the original pixels.
        if options.compression == 'high' or options.compression_grayscale:
            return 'candidate', list(self.baseline.pages), options
        return 'candidate', list(self.lossless.pages), replace(options, compression_lossless_checked=True)

    def _record(self, stage, result, options):
        if Path(result.path).parent == Path(self.folder.name):
            self._preview_sources.add(result.pages[0].source_id)
        if stage == 'baseline':
            self.baseline = result
        elif stage == 'lossless':
            self.lossless = result
        else:
            self._last_options, self._last_result = options, result

    def _release_old_results(self):
        keep = {result.pages[0].source_id for result in (self.baseline, self.lossless, self._last_result) if result}
        for sid in self._preview_sources - keep:
            source = self.owner.store._sources.pop(sid, None)
            if source is not None:
                source.close()
                path = Path(source.path)
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass  # The previous render may still hold it until dialog cleanup.
        self._preview_sources.intersection_update(keep)

    def _advance(self):
        """Run one cancellable write at a time, sharing the two invariant stages."""
        if not self._auto or self._worker or self._timer.isActive() or self._busy:
            return
        options = self._options()
        if options is None:
            return
        if self._cached(options):
            self._finish(options)
            return
        from app.pdfworker import write_pdf
        self._stage, pages, settings = self._step(options)
        path = os.path.join(self.folder.name, f'{self._stage}-{uuid4().hex}.pdf')
        store = self.owner.store
        snapshot = self._stage == 'baseline' and not self.owner.ws.dirty and settings.outline is None
        original = store.unchanged_pdf_source(pages) if snapshot else None

        def work(progress, cancel):
            if original:
                # Keep using the in-memory source id. Only the isolated preview
                # renderer needs a private path, independent of later disk changes.
                data = memoryview(original.data)
                with open(path, 'xb') as output:
                    for offset in range(0, len(data), 4 * 1024 * 1024):
                        check_cancel(cancel)
                        output.write(data[offset:offset + 4 * 1024 * 1024])
                return WriteResult(original.path, tuple(replace(p, source_path=path) for p in pages))
            return write_pdf(store, pages, path, progress_callback=progress, options=settings,
                             register_result=True, cancel=cancel)

        self._worker = OperationThread(work, self, cancellable=True)
        self._worker.progress.connect(self._progress)
        self._worker.finished.connect(self._advance_finished)
        self._set_busy(False)
        self._progress(0, 0, '')
        self._worker.start()

    def _progress(self, current, total, message):
        if not self._auto or not self._worker or self._worker.cancel_event.is_set():
            return
        text = tr('正在计算压缩效果…')
        if self._stage == 'candidate' and self.by_size.isChecked():
            text = tr('正在匹配文件大小…')
        self.summary.setText(f'{text}  {current} / {total}' if total > 0 else text)

    def _advance_finished(self):
        worker, self._worker = self._worker, None
        worker.deleteLater()
        if self._closing_result is not None:
            self.done(self._closing_result)
            return
        if worker.result is not None:
            if worker.cancel_event.is_set():
                if Path(worker.result.path).parent == Path(self.folder.name):
                    self._preview_sources.update(page.source_id for page in worker.result.pages)
            else:
                self._record(self._stage, worker.result, self._options())
            self._release_old_results()
        if worker.error and not worker.cancel_event.is_set():
            self._auto = False
            self.summary.setText(tr('压缩未完成，可调整档位后重试。'))
            message = (tr('此文件需要确认，请点击「开始压缩」继续。')
                       if isinstance(worker.error, WriteNeedsConfirmation) else str(worker.error))
            self.comparison.clear(message)
        if self._auto and not self._timer.isActive():
            self._advance()
        else:
            self._set_busy(False)

    def _cancel(self):
        self._timer.stop()
        self._auto = False
        if self._worker:
            self._worker.cancel_event.set()
        self._show_cancelled()
        self._set_busy(False)

    def prepare(self):
        """Explicit start also handles files requiring a protection or structure decision."""
        options = self._options()
        if self._busy or self._worker or options is None:
            return
        self._timer.stop()
        self._auto = False
        if options.compression == 'custom':
            self.dpi.remember()
            self.quality.remember()
        self.result = None
        self._set_busy(True)
        self.summary.setText(tr('正在计算压缩效果…'))
        try:
            while not self._cached(options):
                stage, pages, settings = self._step(options)
                path = os.path.join(self.folder.name, f'{stage}-{uuid4().hex}.pdf')
                result = self.owner._write_pdf(pages, path, tr('压缩 PDF'), register_result=True,
                                               options=settings, cancellable=True)
                if result is None:
                    self._show_cancelled()
                    return
                self._record(stage, result, options)
        except OperationCancelled:
            self._show_cancelled()
            return
        except PdfError as exc:
            self.summary.setText(tr('压缩未完成，可调整档位后重试。'))
            self.comparison.clear(str(exc))
            QMessageBox.warning(self, tr('压缩未完成'), str(exc))
            return
        finally:
            self._release_old_results()
            self._set_busy(False)
        self._finish(options)

    def _finish(self, options):
        self._auto = False
        self.result = self._cached(options)
        before = self._size(self.baseline)
        if not self.owner.ws.dirty and self.owner.ws.path:
            sources = {p.source_id for p in self.owner.ws.pages}
            if len(sources) == 1:
                before = len(self.owner.store._source(next(iter(sources))).data)
        after = self._size(self.result)
        fallback_note = ''
        if (self.lossless and self.result is not self.baseline and self.result is not self.lossless
                and not options.compression_grayscale and after >= self._size(self.lossless)):
            self.result = self.lossless
            after = self._size(self.lossless)
            fallback_note = tr("当前档位未进一步缩小，已保留更小的无损结果。")
        limit = options.compression_target_bytes
        self._within_limit = not limit or after < limit
        self.reduced = after < before
        if limit:
            change = tr('已达标') if self._within_limit else tr('未达标')
            if not self._within_limit:
                fallback_note = tr('无法压到指定大小。请提高上限或拆分 PDF。')
        else:
            change = tr("缩小 {p0}%", p0=f'{(1 - after / before) * 100:.1f}') if self.reduced else tr("没有缩小，可自行决定是否导出")
        baseline_note = tr("（工作区基准）") if self.owner.ws.dirty else ""
        self.summary.setText(f"{size_text(before)} → {size_text(after, limit)} · {change}{baseline_note}")
        self.before_meta.setText(size_text(before))
        self.after_meta.setText(size_text(after, limit))
        if self.reduced:
            self.savings_badge.setText(tr('节省 {p0}', p0=size_text(before - after)))
        self.savings_badge.setVisible(self.reduced)
        self.result_note.setText(fallback_note or (tr('原画质结果：图片像素保留，可放大对照细节。')
                                                  if self.result in (self.baseline, self.lossless)
                                                  else tr('当前档位可能改变图片细节，请放大核对小字与细线。')))
        self.result_note.show()
        self._set_busy(False)
        self.preview()

    def _show_cancelled(self):
        self.summary.setText(tr('计算已取消，原件保留；可重新计算。'))
        self.comparison.clear(tr('计算已取消，原件保留；可重新计算。'))

    def preview(self):
        if self._busy or not self.result or not self.baseline:
            return
        self.comparison.set_documents(self.owner.store, self.baseline.pages, self.result.pages,
                                      page=self.page.value() - 1)

    def _page_changed(self, page):
        with QSignalBlocker(self.page):
            self.page.setValue(page + 1)
        self._sync_page_nav()

    def _zoom_changed(self, mode):
        with QSignalBlocker(self.zoom):
            index = self.zoom.findData(mode)
            if index < 0:
                if self.zoom.count() > 7:
                    self.zoom.removeItem(7)
                self.zoom.addItem(f'{mode}%', mode)
                index = self.zoom.count() - 1
            self.zoom.setCurrentIndex(index)

    def save_result(self):
        if self._busy or not self.result or not self._within_limit:
            return
        limit = self._options().compression_target_bytes
        if not self.reduced and not limit and QMessageBox.question(self, tr('没有缩小'), tr('压缩结果没有变小，仍要另存吗？'),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        stem = Path(self.owner.ws.path or "文档.pdf").stem
        path = new_pdf_path(self, self.owner.store, tr('另存压缩结果'), stem + tr('_压缩.pdf'))
        if not path:
            return
        self._set_busy(True)
        try:
            def write(progress, cancel):
                self.owner.store.export_compression(self.result, path, limit=limit, cancel=cancel)
            run_operation(self, tr('另存压缩结果'), write, cancellable=True)
            settings = preferences()
            settings.setValue('compression/by_size', bool(limit))
            if limit:
                settings.setValue('compression/target_mb', self.target_mb.text().strip())
            QMessageBox.information(self, tr('已导出'), tr('已完整导出 1 个文件：\n{p0}\n大小：{p1}',
                                    p0=path, p1=size_text(self._size(self.result), limit)))
            self.owner._show_write_notes(tuple(r for r in (self.baseline, self.lossless, self.result) if r))
        except OperationCancelled:
            QMessageBox.information(self, tr('已取消'), tr('已取消，完成 0 个导出文件。'))
        except (PdfError, OSError) as exc:
            QMessageBox.warning(self, tr('导出失败'), str(exc))
        finally:
            self._set_busy(False)

    def done(self, result):
        if self._busy:
            dialog = getattr(self, "_task_dialog", None) or getattr(self.owner, "_task_dialog", None)
            if dialog:
                dialog.request_cancel()
            return
        self._timer.stop()
        self._auto = False
        self.comparison.shutdown()
        if self._worker:
            self._worker.cancel_event.set()
        if self.comparison.busy or self._worker:
            self._closing_result = result
            self.setEnabled(False)
            return
        self._closing_result = None
        self.dpi.remember()
        self.quality.remember()
        self.owner._release_unused_docs()
        self.folder.cleanup()
        super().done(result)

    def _preview_stopped(self):
        if self._closing_result is not None:
            self.done(self._closing_result)
