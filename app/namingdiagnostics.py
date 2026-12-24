"""Transient, per-field decisions for a single preview. No log files."""
from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QPen
from PyQt6.QtWidgets import (QAbstractItemView, QDialog, QHeaderView, QHBoxLayout,
                             QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from app.exportdialogs import hint
from app.i18n import tr
from app.namedsplitui import field_reason, score_parts
from app.pagepreviewlist import ScrollablePagePreview, draw_fitted_page
from app.pagetoolsui import ElidedComboBox
from app.storageui import SETTINGS_QSS
from app.themes import set_theme_style
from app.ui import ElidedTitleLabel


def reasons():
    return dict(header=tr('按表头定位'), grid=tr('按表格线定位'), label=tr('匹配标签'),
                unknown_header=tr('未配置的表头'),
                start=tr('匹配开始标记'), end=tr('到达表尾'), inactive=tr('范围之外'),
                outside=tr('框外文字'), neighbor=tr('相邻列'), noise=tr('命中排除词'),
                unlocated=tr('未进入目标列'), no_label=tr('没有匹配的标签'),
                no_inline=tr('同行没有可用值'), no_box=tr('请先绑定识别框'),
                wrong_mode=tr('与所选模式不符'), pattern=tr('正则未匹配'),
                format=tr('类型或格式不符'), ambiguous=tr('位置需核对'),
                excluded=tr('规则已排除'), continued=tr('沿用上一页的列'),
                joined=tr('已合并格内换行'), selected=tr('取用'), low=tr('识别分数偏低'),
                agreed=tr('多次识别一致，已取用'),
                lower=tr('已有更明确的值'), duplicate=tr('重复值'), limit=tr('超过提取上限'),
                empty=tr('本页未读到文字'), no_value=tr('未找到可用值'), retry=tr('重新读取'))


class FieldDiagnostics(QDialog):
    def __init__(self, studio, group, result, index):
        super().__init__(studio)
        self.result = result
        self.group = group
        self.events = ()
        self.current = None
        self.requested_header = None
        self.setWindowTitle(tr('提取诊断'))
        self.setObjectName('ocrSettings')
        set_theme_style(self, SETTINGS_QSS)
        self.resize(1020, 645)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        header = QHBoxLayout()
        self.fields = ElidedComboBox()
        self.fields.setAccessibleName(tr('识别字段'))
        self.fields.addItems([f[0] for f in result.diagnostics])
        header.addWidget(self.fields, 1)
        self.value = ElidedTitleLabel()
        self.value.setTextFormat(Qt.TextFormat.PlainText)
        header.addWidget(self.value, 2)
        layout.addLayout(header)
        split = QSplitter()
        pages = [studio.pages[i].rotated(dict(result.turns).get(i) or 0) for i in group]
        self.preview = ScrollablePagePreview(studio.host.store, pages, draw_content=self.paint_evidence)
        self.preview.set_fit_page(True)
        split.addWidget(self.preview)
        panel = QWidget()
        side = QVBoxLayout(panel)
        side.setContentsMargins(8, 0, 0, 0)
        self.table = table = QTableWidget(0, 3)
        table.setAccessibleName(tr('提取诊断'))
        table.setHorizontalHeaderLabels([tr('页码'), tr('识别文字'), tr('处理结果')])
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().hide()
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideRight)
        table.verticalHeader().setDefaultSectionSize(36)
        table.setColumnWidth(0, 68)
        for col in (1, 2):
            table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        side.addWidget(table, 1)
        self.detail = ElidedTitleLabel()
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        side.addWidget(self.detail)
        split.addWidget(panel)
        split.setSizes([476, 508])
        layout.addWidget(split, 1)
        foot = QHBoxLayout()
        self.note = hint(foot, '')
        foot.setStretch(0, 1)
        self.add_button = QPushButton(tr('添加到方案'))
        self.add_button.setAutoDefault(False)
        self.add_button.clicked.connect(self.request_header)
        foot.addWidget(self.add_button)
        close = QPushButton(tr('关闭'))
        close.clicked.connect(self.accept)
        foot.addWidget(close)
        layout.addLayout(foot)
        self.fields.currentIndexChanged.connect(self.display)
        table.currentCellChanged.connect(self.focus_event)
        self.fields.setCurrentIndex(index)
        self.display(self.fields.currentIndex())

    def request_header(self):
        key = self.result.diagnostics[self.fields.currentIndex()][0]
        self.requested_header = key, dict(self.result.headers)[key]
        self.accept()

    def display(self, index):
        if index < 0:
            return
        key, self.events, skipped = self.result.diagnostics[index]
        issue = dict(self.result.issues).get(key)
        text = dict(self.result.values).get(key) or '—'
        header = dict(self.result.headers).get(key)
        self.add_button.setVisible(bool(header))
        if header:
            text = field_reason(self.result, key, issue)
            self.add_button.setToolTip(tr('将“{p0}”添加为“{p1}”的定位表头？', p0=header, p1=key))
        elif issue:
            text += ' · ' + field_reason(self.result, key, issue)
        elif any(e.reason == 'retry' for e in self.events):
            text += ' · ' + tr('复读已通过')
        self.value.setFullText(text)
        self.fields.setToolTip(key)
        self.note.setText(tr('点击记录可查看原文位置。蓝色区域为目标列。')+
                          (tr('另有 {p0} 条未显示。', p0=skipped) if skipped else ''))
        labels = reasons()
        self.table.blockSignals(True)
        self.table.clearContents()
        self.table.setRowCount(len(self.events))
        for i, e in enumerate(self.events):
            page = str(self.group[e.page-1]+1) if 0 < e.page <= len(self.group) else '—'
            reason = labels[e.reason]
            if e.scores:
                parts = score_parts(e.scores)
                reason = parts[0] + ' · ' + parts[-1]
            for j, value in enumerate((page, e.text or '—', reason)):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(i, j, item)
        self.table.blockSignals(False)
        if header:
            i = next((n for n, e in enumerate(self.events)
                      if e.reason == 'unknown_header' and e.text == header), 0)
        elif any(e.reason == 'agreed' for e in self.events):
            i = next(n for n, e in enumerate(self.events) if e.reason == 'agreed')
        else:
            choices = ('low',) if issue == 'low' else ('selected', 'low', 'ambiguous')
            i = next((n for n, e in enumerate(self.events) if e.reason in choices), 0)
        self.table.setCurrentCell(i, 1)
        self.focus_event(i)

    def focus_event(self, row, *_):
        if not 0 <= row < len(self.events):
            return
        self.current = e = self.events[row]
        source = dict(text=tr('PDF 文字'), ocr=tr('图像识别'), crop=tr('区域复读'),
                      full=tr('整页复读'), direct=tr('单元格直读')).get(e.source, '')
        parts = [source, *score_parts(e.scores)] if e.scores else [source, e.value]
        if not e.scores and e.source not in ('', 'text'):
            parts.append(f'{e.score:.0%}')
        if e.bounds:
            parts.append(tr('列范围')+f' {e.bounds[0]:.1%} – {e.bounds[1]:.1%}')
        self.detail.setFullText(' · '.join(x for x in parts if x) or reasons()[e.reason])
        if e.scores and e.value:
            self.detail.setToolTip(self.detail.fullText() + ' · ' + e.value)
        self.preview.set_rows([max(0, e.page-1)])
        self.preview.viewport().update()

    def paint_evidence(self, painter, paper, row, image):
        draw_fitted_page(painter, paper, image)
        e = self.current
        if not e or not e.rect or row != e.page-1:
            return
        def box(x, y, r, b):
            return QRectF(paper.left()+x*paper.width(), paper.top()+y*paper.height(),
                          (r-x)*paper.width(), (b-y)*paper.height())
        painter.save()
        painter.setClipRect(paper)
        if e.bounds:
            painter.fillRect(box(e.bounds[0], 0, e.bounds[1], 1), QColor(41, 90, 175, 28))
        color = QColor('#067564' if e.reason in ('selected','agreed','label','header','grid') else '#A34D0E')
        painter.setPen(QPen(color, 2))
        painter.drawRect(box(*e.rect).adjusted(-2, -2, 2, 2))
        painter.restore()

    def done(self, result):
        self.preview.shutdown()
        super().done(result)
