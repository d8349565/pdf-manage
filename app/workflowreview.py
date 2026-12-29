"""Review a workflow plan against the actual source pages before writing copies."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from html import escape
import os
from pathlib import Path

from PyQt6.QtCore import QAbstractTableModel, QEvent, QModelIndex, QRectF, QSignalBlocker, Qt
from PyQt6.QtGui import QColor, QPen
from PyQt6.QtWidgets import (QAbstractItemView, QDialog, QFrame, QHeaderView, QMessageBox,
                             QSplitter, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTableView, QWidget)

from app.i18n import tr
from app.filenameview import FileNameView
from app.namedsplitui import field_reason
from app.output import OperationCancelled
from app.pagepreviewlist import ScrollablePagePreview, draw_fitted_page
from app.pdfio import PdfError
from app.progress import run_operation
from app.themes import set_theme_style, ui_color
from app.workflow import ocr_summary, plan
from app.workflowcommit import commit_pending
from app.workflowcontrols import button, combo, control_height, label, line, note, panel, replace_panel, row, stack
from app.workspace import page_intervals


def _status_labels():
    return {'ok': tr('待保存'), 'review': tr('待核对'), 'error': tr('失败'),
            'done': tr('已完成'), 'skip': tr('已跳过'), 'cancelled': tr('已取消')}


def _review_action(codes):
    if 'duplicate' in codes:
        return tr('保留这份重复项')
    if 'route' in codes:
        return tr('使用所选分支')
    if 'tail' in codes:
        return tr('保留最后一份')
    if 'name' in codes:
        return tr('确认文件名')
    if codes & {'field', 'low'}:
        return tr('确认识别结果')
    return tr('确认此份')


def _tooltip(text):
    return '<qt>' + escape(text).replace('\n', '<br>') + '</qt>'


def _update(label_widget, text):
    label_widget.setFullText(text)
    label_widget.setToolTip(_tooltip(text))


def _primary(text, callback):
    btn = button(text, callback)
    btn.setObjectName('primary')
    btn.setProperty('primary', True)
    return btn


class _Rows(QAbstractTableModel):
    """Keep one row per part, only fetching strings for visible cells."""

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.visible = []
        self.titles = [tr('来源文件'), tr('页码'), tr('分类'), tr('状态'), tr('文件名')]

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.visible)

    def columnCount(self, parent=QModelIndex()):
        return len(self.titles)

    def headerData(self, section, orientation, role):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            if section == 0 and self.owner.table.compact:
                return tr('文件名') + ' / ' + tr('来源文件')
            return self.titles[section]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.row() >= len(self.visible):
            return None
        r = self.visible[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.ToolTipRole:
            return _tooltip('\n'.join(filter(None, (r['path'], r['fields']['原页范围'], r['category'],
                                                     r['detail'], r['dest']))))
        if col == 0 and self.owner.table.compact and role == Qt.ItemDataRole.AccessibleTextRole:
            return ' · '.join(_file_lines(r))
        if col == 3 and role == Qt.ItemDataRole.ForegroundRole:
            color = {'review': '#B45309', 'error': '#B91C1C', 'done': '#0F766E'}.get(r['state'])
            return QColor(ui_color(color)) if color else None
        if role == Qt.ItemDataRole.DisplayRole:
            return (r['source_label'], r['fields']['原页范围'] or '—', r['category'] or '—',
                    self.owner.labels[r['state']], r['name'] or '—')[col]

    def show(self, records):
        self.beginResetModel()
        self.visible = records
        self.endResetModel()


def _file_lines(record):
    source = record['source_label']
    name = record['name']
    pages = record['fields']['原页范围']
    detail = (source if name else '', tr('第 {p0} 页', p0=pages) if pages else '', record['category'])
    return name or source, ' · '.join(filter(None, detail))


class _FileDelegate(QStyledItemDelegate):
    """Stack the name and origin instead of squeezing five columns into a sidebar."""
    def paint(self, painter, option, index):
        if not self.parent().compact:
            return super().paint(painter, option, index)
        style = QStyleOptionViewItem(option)
        self.initStyleOption(style, index)
        style.text = ''
        painter.save()
        self.parent().style().drawControl(QStyle.ControlElement.CE_ItemViewItem, style, painter, self.parent())
        area = style.rect.adjusted(10, 3, -8, -3)
        painter.setClipRect(area)
        title, detail = _file_lines(index.model().visible[index.row()])
        painter.setFont(style.font)
        fm = painter.fontMetrics()
        y = area.center().y()
        height = fm.height()
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        for text, top, ink in ((title, y-height-1, 'text'), (detail, y+2, 'muted')):
            painter.setPen(QColor(ui_color(ink)))
            painter.drawText(area.left(), top, area.width(), height, int(align),
                             fm.elidedText(text, Qt.TextElideMode.ElideMiddle, area.width()))
        painter.restore()


class _ResultTable(QTableView):
    def __init__(self, categories):
        super().__init__()
        self.categories = categories
        self.compact = False
        self.setItemDelegateForColumn(0, _FileDelegate(self))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.model() is None:
            return
        metrics = self.fontMetrics()
        threshold = 570 if self.categories else 480
        compact = self.width() < max(threshold, 32*metrics.height())
        if compact != self.compact:
            self.compact = compact
            for column in (1, 2, 4):
                self.setColumnHidden(column, compact or (column == 2 and not self.categories))
            self.model().headerDataChanged.emit(Qt.Orientation.Horizontal, 0, 0)
        height = max(40, control_height())
        if compact:
            height = max(54, 2*metrics.height()+16)
        self.verticalHeader().setDefaultSectionSize(height)


class WorkflowResults(QDialog):
    """The parent owns the source store. Trial runs never start a writer."""

    def __init__(self, parent, batch, data, profiles, first_only=False, *, previous=None, close_on_success=False):
        super().__init__(parent)
        self.host, self.batch, self.profiles = parent.host, batch, profiles
        self.data = deepcopy(data)
        self.first_only = first_only
        self.close_on_success = close_on_success
        self.output = self.data['output']
        self.paper_only = self.output.get('action') == 'print'
        self.save_only = not first_only and self.output.get('action', 'save') == 'save'
        self.print_rows = None
        self.root = self.output['root']
        self.beside = not self.paper_only and self.output.get('beside', False)
        if self.beside:
            from app.batchresults import output_labels
            paths = list(dict.fromkeys(r['path'] for r in batch.records))
            self.source_labels = dict(zip(paths, output_labels(paths)))
        if first_only:
            self.data['steps'] = [s for s in self.data['steps'] if s['kind'] != 'dedup']
            self.output['review_all'] = False
        active = {s['kind']: s for s in self.data['steps'] if s.get('on', True)}
        self.read = active.get('read')
        self.dedup = active.get('dedup')
        self.classify = active.get('classify')
        self.routes = {}
        if self.classify:
            self.routes = {b['id']: b['name'] for b in self.classify['branches']}
            self.routes[self.classify['other']['id']] = tr('其他情况')
        self.labels = _status_labels()
        if self.paper_only:
            self.labels['ok'] = tr('待打印')
        if first_only:
            self.labels['ok'] = tr('预览结果')
        self.fixes, self.drafts, self.manual, self.force_profile = {}, {}, {}, {}
        self.written, self.errors = {}, {}
        self.cancelled = self.started = self.opened = self.busy = False
        self.focused = None
        self.records = {}
        if previous:
            # A direct write failed mid-batch. Keep the original destinations
            # of already committed copies and retry only outstanding items.
            rows, self.written, self.errors = previous
            self.records = {row['id']: row for row in rows}
            self.started = True
        self._sequence = {r['id']: i for i, r in enumerate(batch.records, 1)}
        self._previewed_dest = ''
        self.omitted = {r['path']: page_intervals(r['omitted']) for r in batch.records if r.get('omitted')}
        self.exclusions_accepted = False
        self.setWindowTitle(tr('测试预览') if first_only else tr('核对工作流结果'))
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        screen = self.screen().availableGeometry()
        self.resize(min(1320, screen.width()-32), min(830, screen.height()-64))
        self.setObjectName('flowResults')
        set_theme_style(self, '''
            QDialog#flowResults QPushButton, QDialog#flowResults QLineEdit,
            QDialog#flowResults QComboBox { padding: 4px 9px; min-height: 21px; }
            QDialog#flowResults QComboBox { padding-right: 26px; }
            QTableView#flowList { border: 1px solid #D6E6E2; border-radius: 8px;
                background: #FFFFFF; color: #134E4A; selection-background-color: #CCFBF1;
                selection-color: #0F766E; }
            QTableView#flowList::item { padding: 0 4px; border-bottom: 1px solid #E2EEEC; }
            QLabel#flowHeading { font-weight: 600; color: #134E4A; }
            QPlainTextEdit#fileNameView { color: #134E4A; background: transparent; border: none; padding: 0; }
            QLabel#flowIssue { color: #B45309; }
            QFrame#flowCard { border: 1px solid #D6E6E2; border-radius: 8px; background: #FFFFFF; }
            QSplitter::handle { background: transparent; }
        ''')
        body = stack(self, 14, 10)
        self.summary = label('', 'flowHeading')
        self.filter = combo(tr('状态'), {'': tr('全部'), **self.labels}, '', self._filter)
        body.addLayout(row((self.summary, 8), (self.filter, 2)))
        self.result_summary = label('', 'flowIssue' if self.omitted or self.batch.duplicates else '')
        body.addWidget(self.result_summary)
        splitter = QSplitter()
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(9)
        body.addWidget(splitter, 1)
        self.model = _Rows(self)
        self.table = table = _ResultTable(bool(self.read or self.classify))
        table.setObjectName('flowList')
        table.setAccessibleName(self.windowTitle())
        table.setModel(self.model)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(max(40, control_height()))
        table.setShowGrid(False)
        head = table.horizontalHeader()
        head.setMinimumSectionSize(45)
        for col, width in ((1, 55), (2, 80), (3, 85)):
            table.setColumnWidth(col, width)
        head.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        head.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        table.setColumnHidden(2, not (self.read or self.classify))
        table.setMinimumWidth(250)
        table.selectionModel().currentRowChanged.connect(self._select)
        splitter.addWidget(table)

        pages = QWidget()
        column = stack(pages)
        self._refs = []
        self.preview = ScrollablePagePreview(batch.store, self._refs, draw_content=self._paint,
                                             page_caption=lambda i: tr('第 {p0} 页', p0=self.original[i]+1))
        self.preview.max_paper_width = 960
        self.preview.setMinimumSize(244, 160)
        self.page = 0
        self.original = []
        self.preview.page_changed.connect(self._page_changed)
        column.addWidget(self.preview, 1)
        self.fit = button(tr('适合页面'), self._fit)
        self.ccw = button(tr('向左旋转 90°'), lambda: self._rotate(-90))
        self.cw = button(tr('向右旋转 90°'), lambda: self._rotate(90))
        column.addLayout(row((self.fit, 1), (self.ccw, 1), (self.cw, 1)))
        splitter.addWidget(pages)
        card = QFrame()
        card.setMinimumWidth(236)
        card.setObjectName('flowCard')
        column = stack(card, 10, 8)
        self.form = panel()
        column.addWidget(self.form, 1)
        self.skip = button(tr('跳过本份'), self._skip)
        self.apply = _primary(tr('确认此份'), self._apply)
        column.addLayout(row((self.skip, 2), (self.apply, 3)))
        splitter.addWidget(card)
        splitter.setSizes([490, 431, 348])
        self.target = FileNameView(limit=3)
        body.addWidget(self.target)
        self.notice = label('', 'flowIssue')
        self.retry = button(tr('重新识别'), self._retry_read)
        self.open_button = button(tr('打开输出文件夹'), self._open)
        self.save = _primary(tr('保存副本'), self._save)
        self.close_button = button(tr('关闭'), self.reject)
        self.finish = _primary(tr('结束本次任务'), self.accept)
        self.open_button.setVisible(not first_only and not self.paper_only)
        body.addLayout(row((self.notice, 8), (self.retry, 3), (self.open_button, 3),
                           (self.close_button, 2), (self.save, 4), (self.finish, 4)))
        self._replan()

    def _fit(self):
        self.preview.set_fit_page(not self.preview.fit_page)
        self._caption(self.fit, tr('适合宽度') if self.preview.fit_page else tr('适合页面'))

    @staticmethod
    def _caption(widget, text):
        widget.setToolTip(text)
        widget.setAccessibleName(text)
        widget.fit_text()

    def _page_changed(self, index):
        self.page = index

    def _paint(self, painter, rect, index, image):
        draw_fitted_page(painter, rect, image)
        painter.save()
        painter.setPen(QPen(QColor('#0F9686'), 2))
        painter.setBrush(QColor(11, 162, 147, 25))
        for page, x, y, right, bottom in self.boxes:
            if page in (0, index+1):
                painter.drawRect(QRectF(rect.left()+x*rect.width(), rect.top()+y*rect.height(),
                                        (right-x)*rect.width(), (bottom-y)*rect.height()))
        painter.restore()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.FocusIn and watched in getattr(self, 'regions', {}):
            self.boxes = self.regions[watched]
            first = next((p for p, *_ in self.boxes if 1 <= p <= len(self.original)), None)
            if first:
                self.preview.scroll_to_page(first-1)
            self.preview.viewport().update()
        return super().eventFilter(watched, event)

    def _filter(self, _value):
        self._list(self.focused)

    def _list(self, focus=None):
        wanted = self.filter.currentData()
        visible = self.recoverable or [r for r in self.records.values() if not wanted or r['state'] == wanted]
        if not visible and self.records and wanted:
            self.filter.setCurrentIndex(0)
            visible = list(self.records.values())
        self.model.show(visible)
        if visible:
            target = next((i for i, r in enumerate(visible) if r['id'] == focus), None)
            if target is None:
                target = next((i for i, r in enumerate(visible) if r['state'] in ('review', 'error')), 0)
            self.table.setCurrentIndex(self.model.index(target, 0))

    def _select(self, index, _previous):
        if not index.isValid():
            return
        r = self.model.visible[index.row()]
        self.focused = r['id']
        self.preview.set_rows([])
        self.original = r['group']
        self.page = 0
        self._refs[:] = [r['pages'][i].rotated(r['turns'].get(i, 0)) for i in self.original]
        self.boxes = ()
        self.preview.set_rows(range(len(self._refs)), force=True)
        self.preview.scrollToTop()
        if r['item']:
            unknown = next((i for i, angle in r['item'].turns if angle is None), None)
            if unknown in self.original:
                self.page = self.original.index(unknown)
                self.preview.scroll_to_page(self.page)
        self._show_target(r, r['dest'])
        self._form(r)

    def _show_target(self, r, destination):
        source = r['source_label']
        if destination:
            try:
                root = Path(r['path']).parent if self.beside else self.root
                relative = str(Path(destination).relative_to(root))
            except ValueError:
                relative = Path(destination).name
            _update(self.target, source + '   →   ' + relative)
        else:
            _update(self.target, source)
        self.target.setToolTip(_tooltip('\n'.join(filter(None, (r['path'], destination)))))

    def _form(self, r):
        key, item = r['id'], r['item']
        self._previewed_dest = ''
        self._field_warnings = []
        codes = {x for x, _ in r['issues']}
        self._caption(self.apply, _review_action(codes))
        editable = key not in self.written and r['status'] != 'skip'
        self.apply.setVisible(editable and r['status'] == 'review' and not codes & {'direction','profile'})
        retry = editable and bool(r['group'])
        self.cw.setEnabled(retry)
        self.ccw.setEnabled(retry)
        self.retry.setVisible(not self.recoverable and bool(self.read or r.get('ocr_pending')))
        self.retry.setEnabled(retry)
        self.skip.setEnabled(key not in self.written and not r.get('auto_skipped'))
        self._caption(self.skip, tr('恢复') if r['status'] == 'skip' else tr('跳过本份'))
        self.apply.setEnabled(editable and r['status'] != 'error')
        self.regions, self.fields = {}, {}
        self.required_fields = set()
        self.route = self.profile = self.filename = None
        self.old = {}
        main = QWidget()
        form = stack(main, 2, 8)
        heading = [self.labels[r['state']], r['category']]
        if self.recoverable and r['fields']['原页范围']:
            heading.append(tr('第 {p0} 页', p0=r['fields']['原页范围']))
        form.addWidget(label(' · '.join(filter(None, heading)), 'flowHeading'))
        if self.recoverable:
            form.addWidget(note(tr('恢复后可核对并补存，也可以直接结束本次任务。')))
        if r['detail']:
            problem = note(r['detail'])
            problem.setObjectName('flowIssue')
            if codes <= {'field', 'low'}:
                self._field_warnings.append(problem)
            form.addWidget(problem)
        if 'ocr_processed' in r:
            form.addWidget(note(ocr_summary(r)))
        if r.get('ocr_error'):
            form.addWidget(button(tr('导入 OCR 包…'), self._install))
        if r.get('signed') and not self.paper_only:
            form.addWidget(note(tr('原件保留。副本保留签章外观，不含原数字签名。')))
        if not editable:
            if r['dest']:
                saved = FileNameView(limit=6)
                saved.setFullText(r['dest'])
                form.addWidget(saved)
            form.addStretch()
            replace_panel(self.form, main, True)
            return
        if retry and self.read and not r.get('ocr_pending'):
            options = {None: tr('自动匹配')}
            options.update({i: f'{i+1} · {p.name}' for i, p in enumerate(self.profiles)})
            self.profile = combo(tr('识别方案'), options, self.force_profile.get(key), self._chosen_profile)
            form.addLayout(row((label(tr('识别方案')), 1), (self.profile, 2)))
        if r['status'] == 'error':
            form.addStretch()
            replace_panel(self.form, main, True)
            return
        if 'direction' in codes:
            form.addWidget(button(tr('确认当前页方向'), lambda: self._rotate(0)))
        if r['peers']:
            form.addWidget(button(tr('对照重复记录'), self._compare))
        if 'route' in codes:
            choices = {'': tr('请选择')}
            choices.update({i: self.routes[i] for i in (r['matches'] or self.routes)})
            self.route = combo(tr('分类'), choices, '', lambda _: None)
            form.addLayout(row((label(tr('分类')), 1), (self.route, 2)))
        fix = self.fixes.get(key, {})
        draft = self.drafts.get(key, {})
        if item and item.profile_index is not None:
            p = item.profile_index
            overrides = self.read.get('mapping', {}).get(str(p), {})
            problems = dict(item.issues)
            form.addWidget(label(tr('识别字段'), 'flowHeading'))
            for field in self.profiles[p].fields:
                name = overrides.get(field.key, '').strip() or field.key
                value = r['fields'].get(name, '')
                self.old[name] = value
                control = line(draft.get(name, value), name)
                self.fields[name] = control
                if field.required:
                    self.required_fields.add(name)
                self.regions[control] = field.regions
                control.installEventFilter(self)
                control.textChanged.connect(self._editing)
                form.addLayout(row((label(name + (' *' if field.required else '')), 2), (control, 3)))
                if field.key in problems:
                    if not self.boxes:
                        self.boxes = field.regions
                    reason = field_reason(item, field.key, problems[field.key])
                    if reason and not fix.get('ack') and name not in fix.get('values', {}):
                        warning = note(reason)
                        self._field_warnings.append(warning)
                        form.addWidget(warning)
            if any(self.regions.values()):
                form.addWidget(note(tr('选中字段可查看对应识别框。')))
        if 'duplicate' in codes:
            form.addWidget(note(tr('确认将保留本份重复记录。')))
        if 'profile' not in codes and 'direction' not in codes:
            name_caption = tr('打印任务名称') if self.paper_only else tr('副本文件名')
            self.name_title = label(name_caption, 'flowHeading')
            form.addWidget(self.name_title)
            self.name_base = fix.get('name') or r['name']
            self.filename = line(draft.get(None, self.name_base), name_caption)
            self.filename.setPlaceholderText(tr('使用命名规则'))
            self.filename.textChanged.connect(self._editing)
            clear = button(tr('清空文件名'), self.filename.clear, 'x')
            clear.setFixedSize(control_height(), control_height())
            clear.setEnabled(bool(self.filename.text()))
            self.filename.textChanged.connect(lambda value: clear.setEnabled(bool(value)))
            self.clear_name = clear
            form.addLayout(row((self.filename, 1), clear))
            self.name_button = button(tr('应用文件名'), self._apply_name)
            self.name_button.setVisible(None in draft)
            self.name_button.setEnabled(None in draft)
            form.addWidget(self.name_button)
        else:
            form.addWidget(note(tr('请先选择方案或校正方向，再重新识别。')))
            self.apply.setEnabled(False)
        form.addStretch()
        replace_panel(self.form, main, True)
        self._preview_changes(draft)

    def _preview_changes(self, draft):
        """A value correction can be approved once the resulting name is visible.

        This dry preview does not query the filesystem. Approval is conditional
        on the real batch producing exactly this destination, without other issues.
        """
        self._previewed_dest = ''
        if self.filename is None:
            return
        key = self.focused
        fix = self.fixes.get(key, {})
        changes = {k: v.strip() for k, v in draft.items() if k is not None and v.strip() != self.old[k]}
        codes = {code for code, _ in self.records[key]['issues']}
        self.apply.setVisible(None not in draft and bool(codes or changes))
        self.apply.setEnabled(all(self.fields[name].text().strip() for name in self.required_fields))
        for warning in self._field_warnings:
            warning.show()
        if None in draft:
            self._caption(self.apply, tr('请先应用文件名。'))
            return
        proposed = fix.get('name') or self.records[key]['name']
        if changes and not (self.dedup or self.classify or fix.get('name')):
            # Preview the real rule, including the position in this batch. A
            # profile-based rename ignores the step's fallback pattern.
            test = dict(fix, values={**fix.get('values', {}), **changes})
            seq = self._sequence[key]
            row, = plan(self.data, [self.batch.records[seq-1]], self.profiles,
                        {key: test}, first_sequence=seq)
            proposed = row['name']
            if proposed and row['status'] == 'ok':
                self._previewed_dest = row['dest']
                for warning in self._field_warnings:
                    warning.hide()
        self._show_target(self.records[key], self._previewed_dest if changes else self.records[key]['dest'])
        with QSignalBlocker(self.filename):
            self.name_base = proposed
            self.filename.setText(proposed)
            self.filename.setToolTip(proposed)
        self.clear_name.setEnabled(bool(proposed))
        title = tr('打印任务名称') if self.paper_only else tr('新文件名') if changes else tr('副本文件名')
        self.filename.setAccessibleName(title)
        _update(self.name_title, title)
        if self._previewed_dest:
            self._caption(self.apply, tr('确认新文件名'))
        elif changes:
            self._caption(self.apply, tr('更新预览'))
        else:
            self._caption(self.apply, _review_action(codes))

    def _editing(self):
        r = self.records[self.focused]
        draft = {name: w.text() for name, w in self.fields.items() if w.text() != self.old[name]}
        if self.filename is not None:
            if self.filename.text() != self.name_base:
                draft[None] = self.filename.text()
            self.name_button.setVisible(None in draft)
            self.name_button.setEnabled(None in draft)
        if draft:
            self.drafts[self.focused] = draft
        else:
            self.drafts.pop(self.focused, None)
        self._preview_changes(draft)
        self._refresh_actions()

    def _chosen_profile(self, _value):
        self._retry_read()

    def _jump(self, key):
        self.filter.setCurrentIndex(0)
        self._list(key)

    def _compare(self):
        current = self.records[self.focused]
        dialog = QDialog(self)
        dialog.setWindowTitle(tr('对照重复记录'))
        dialog.resize(self.width(), self.height())
        layout = stack(dialog, 12, 10)
        refs = []
        primary = [current['pages'][i].rotated(current['turns'].get(i, 0)) for i in current['group']]
        a = ScrollablePagePreview(self.batch.store, primary)
        b = ScrollablePagePreview(self.batch.store, refs)
        a.set_rows(range(len(primary)))

        def select(key):
            other = self.records[key]
            b.set_rows([])
            refs[:] = [other['pages'][i].rotated(other['turns'].get(i, 0)) for i in other['group']]
            b.set_rows(range(len(refs)), force=True)
            b.scrollToTop()

        def title(r):
            return Path(r['path']).name + ' · ' + r['fields']['原页范围']

        peers = {key: title(self.records[key]) for key in current['peers']}
        first = next(iter(peers))
        picker = combo(tr('重复值'), peers, first, select)
        for i, key in enumerate(peers):
            picker.setItemData(i, self.records[key]['path'], Qt.ItemDataRole.ToolTipRole)
        select(first)
        original = label(title(current))
        original.setToolTip(_tooltip(current['path']))
        layout.addLayout(row((original, 1), (picker, 1)))
        layout.addLayout(row((a, 1), (b, 1)), 1)
        layout.addLayout(row(None, (button(tr('返回'), dialog.reject), 1),
                             (button(tr('查看'), dialog.accept), 1)))
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._jump(picker.currentData())
        finally:
            a.shutdown()
            b.shutdown()
            dialog.deleteLater()

    def _install(self):
        from app.ocrui import install_local_runtime
        if install_local_runtime(self):
            self._retry_read()

    def _rotate(self, angle):
        key = self.focused
        r = self.records[key]
        if not self.original:
            return
        index = self.original[self.page]
        turns = dict(self.manual.get(key, {}))
        turns[index] = (r['turns'].get(index, 0) + angle) % 360
        self._reread(turns, self.page)

    def _retry_read(self):
        self._reread(self.manual.get(self.focused, {}), self.page)

    def _reread(self, turns, page):
        if self.busy:
            return
        key = self.focused
        profile = self.profile.currentData() if self.profile is not None else None
        if self.drafts.get(key) or self.fixes.get(key, {}).get('values'):
            if QMessageBox.question(self, tr('重新识别'), tr('重新识别将清除本份的字段修正，继续吗？'),
                                    defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                self._form(self.records[key])
                return
        self.busy = True
        try:
            run_operation(self, tr('重新识别'), lambda cb, stop:
                          self.batch.reread(key, profile, turns, cb, stop), cancellable=True)
        except (OperationCancelled, OSError, ValueError, RuntimeError, PdfError) as exc:
            _update(self.notice, str(exc) or tr('已取消'))
            self._form(self.records[key])
            return
        finally:
            self.busy = False
        self.manual[key], self.force_profile[key] = turns, profile
        self.drafts.pop(key, None)
        name = self.fixes.get(key, {}).get('name')
        self.fixes[key] = {'name': name, 'confirm_name': False} if name else {}
        self._invalidate_peers(key)
        self._replan(key)
        if not any(code == 'direction' for code, _ in self.records[key]['issues']):
            self.preview.scroll_to_page(page)

    def _invalidate_peers(self, key):
        for peer in self.records[key]['peers']:
            self.fixes.get(peer, {}).pop('duplicate', None)

    def _skip(self):
        key = self.focused
        if self.busy or key is None or key in self.written or self.records[key].get('auto_skipped'):
            return
        fix = self.fixes.setdefault(key, {})
        fix['skip'] = not fix.get('skip')
        restoring = self.save_only and not fix['skip']
        if restoring:
            self.filter.setCurrentIndex(0)
            if self.recoverable:
                # Start a fresh save pass, not a retry of the completed copies.
                self.started = False
        fix.pop('duplicate', None)
        self._invalidate_peers(key)
        self.errors.pop(key, None)
        self._replan(None if fix['skip'] else key)
        if restoring:
            # The reset may have expanded a one-row list back to the full batch.
            self.table.doItemsLayout()
            self.table.scrollTo(self.table.currentIndex(), QAbstractItemView.ScrollHint.PositionAtCenter)
        self._finish_if_complete()

    def _apply_name(self):
        key = self.focused
        if self.busy or key in self.written or self.filename is None:
            return
        fix = self.fixes.setdefault(key, {})
        fix['name'] = self.filename.text().strip()
        fix.pop('pending_name', None)
        # A name edit does not approve a newly detected disk name conflict.
        fix.pop('confirm_name', None)
        self.drafts.get(key, {}).pop(None, None)
        self.errors.pop(key, None)
        self._replan(key)

    def _apply(self):
        key = self.focused
        if self.busy or key is None or key in self.written:
            return
        r = self.records[key]
        fix = self.fixes.setdefault(key, {})
        issues = {code for code, _ in r['issues']}
        draft = self.drafts.get(key, {})
        if None in draft:
            _update(self.notice, tr('请先应用文件名。'))
            self.filename.setFocus()
            return
        changed = {k: value.strip() for k, value in draft.items() if value.strip() != self.old[k]}
        if changed:
            fix.setdefault('values', {}).update(changed)
            for field in ('route', 'duplicate', 'pending_name'):
                fix.pop(field, None)
            fix['confirm_name'] = False
            self._invalidate_peers(key)
        else:
            if self.route is not None:
                if not self.route.currentData():
                    self.route.setFocus()
                    _update(self.notice, tr('请选择'))
                    return
                fix['route'] = self.route.currentData()
            if 'duplicate' in issues:
                fix['duplicate'] = True
            if 'name' in issues:
                fix.pop('pending_name', None)
                fix['confirm_name'] = True
            fix['ack'] = True
        if 'tail' in issues:
            fix['tail'] = True
        self.drafts.pop(key, None)
        self.errors.pop(key, None)
        self._replan(key, advance=True, approved=self._previewed_dest if changed else '')

    def _calculate(self):
        fixes = dict(self.fixes)
        # Committed names already exist on disk. Do not ask the planner to
        # allocate them again or they would consume the next free suffixes.
        for key in self.written:
            fixes[key] = {'skip': True}
        rows = plan(self.data, self.batch.records, self.profiles, fixes,
                    exists=os.path.lexists if not self.first_only else None)
        if self.dedup and self.written:
            # Completed documents must still participate in business checks,
            # even after a failed item was edited or a skipped row restored.
            check = plan(self.data, self.batch.records, self.profiles, self.fixes)
            for i, r in enumerate(check):
                if any(c == 'duplicate' for c, _ in r['issues']):
                    rows[i] = r
        return rows

    def _replan(self, focus=None, advance=False, approved=''):
        self.busy = True
        try:
            rows = run_operation(self, tr('正在准备…'), lambda report: self._calculate())
        finally:
            self.busy = False
        # An edited business key can invalidate another record's acceptance.
        changed = False
        for r in rows:
            key = r['id']
            if key in self.written:
                continue
            old = self.records.get(key)
            fix = self.fixes.get(key, {})
            if old and r['peers'] != old['peers'] and fix.pop('duplicate', None):
                changed = True
            if old and r['dest'] != old['dest'] and old['dest']:
                # A newly occupied path can also renumber another row whose
                # proposed target the user had already confirmed.
                if self.output['conflict'] == 'review' and fix.get('confirm_name'):
                    fix.pop('confirm_name')
                    changed = True
        if changed:
            self.busy = True
            try:
                rows = run_operation(self, tr('正在准备…'), lambda report: self._calculate())
            finally:
                self.busy = False
        for i, r in enumerate(rows):
            key = r['id']
            if r['status'] == 'ok' and (self.fixes.get(key, {}).get('pending_name') or
                    (approved and key == focus and r['dest'] != approved)):
                # The preview never checked disk. A just-confirmed name may
                # have acquired an extra numeric suffix during reservation.
                r.update(status='review', issues=[('name', tr('文件名重复，请核对自动编号后的名称。'))])
                self.fixes[key]['pending_name'] = r['dest']
            if key in self.written:
                rows[i] = r = self.records[key]
                r['state'] = 'done'
                r['dest'] = self.written[key]
                r['detail'] = '\n'.join(self.batch.warnings.get(key, ()))
            else:
                r['state'] = 'error' if key in self.errors else r['status']
                if self.cancelled and r['state'] == 'ok':
                    r['state'] = 'cancelled'
                r['detail'] = self.errors.get(key, r.get('error', '')) if r['state'] == 'error' else ''
                if r['issues']:
                    r['detail'] = '\n'.join(text for _, text in r['issues'])
            r['category'] = self.routes.get(r['branch'], r['fields'].get('类型', ''))
            r['source_label'] = self.source_labels[r['path']] if self.beside else Path(r['path']).name
        self.records = {r['id']: r for r in rows}
        self.recoverable = []
        if self.save_only and not self.cancelled and all(r['state'] in ('done', 'skip') for r in rows):
            # A disk collision can also produce 'skip'. Only user choices are reversible.
            self.recoverable = [r for r in rows if self.fixes.get(r['id'], {}).get('skip')]
        self.filter.setVisible(not self.recoverable)
        self.close_button.setVisible(not self.recoverable)
        self.save.setVisible(not self.recoverable and not self.first_only)
        self.finish.setVisible(bool(self.recoverable))
        if advance and self.records[focus]['state'] != 'review':
            pos = list(self.records).index(focus)
            focus = next((r['id'] for r in rows[pos+1:] + rows[:pos] if r['state'] == 'review'), focus)
        self._list(focus)
        self._refresh_actions()

    def _refresh_actions(self):
        counts = Counter(r['state'] for r in self.records.values())
        numbers = [f'{title} {counts[k]}' for k, title in self.labels.items() if counts[k]]
        if self.recoverable:
            numbers = [tr('已保存 {p0} 份副本', p0=len(self.written)), tr('已跳过 {p0} 份', p0=counts['skip'])]
        _update(self.summary, '     ·     '.join(numbers))
        if self.first_only:
            _update(self.result_summary, tr('只预览第一份，不查重、不写出文件。'))
        elif self.omitted:
            _update(self.result_summary, tr('未选页面') + ' · ' + self._exclusions())
        elif self.batch.duplicates:
            _update(self.result_summary, tr('重复的文件已忽略。') + '  ' + ' · '.join(self.batch.duplicates))
        elif self.paper_only:
            _update(self.result_summary, tr('只打印，不保存 PDF 副本。'))
        else:
            folder = tr('各自原文件夹') if self.beside else self.root
            _update(self.result_summary, tr('输出文件夹') + ' · ' + folder)
        n = sum(r['status'] == 'ok' and r['id'] not in self.written for r in self.records.values())
        blocked = sum(counts[k] for k in ('error', 'review'))
        draft = any(fix and self.records[key]['state'] != 'skip' for key, fix in self.drafts.items())
        if self.beside:
            self._caption(self.open_button, tr('查看结果') if self._multiple_folders() else tr('打开输出文件夹'))
        self.open_button.setEnabled(bool(self.written) and not self.opened)
        lock = (self.paper_only or self.dedup is not None or self.output['review_all']) and (
            counts['review'] or any(r['status'] == 'error' for r in self.records.values()))
        self.save.setEnabled(bool(n) and not self.first_only and not (draft or lock))
        self._caption(self.save, tr('重试未完成项') if self.started and n else
                      tr('保存 {p0} 份副本', p0=n) if n else tr('保存副本'))
        if self.paper_only:
            self._caption(self.save, tr('打印预览'))
        message = ''
        if self.recoverable:
            message = tr('可恢复 {p0} 份', p0=len(self.recoverable))
        elif self._previewed_dest:
            message = tr('文件名已更新。核对后点击「确认新文件名」。')
        elif draft:
            message = tr('请先确认本次修改。')
        elif self.first_only:
            message = tr('仅供预览，不保存副本。')
        elif counts['review']:
            message = tr('待核对 {p0} 份，原因见右侧。', p0=counts['review'])
        elif lock:
            message = tr('请先处理待核对或失败的项目。')
        elif self.started and (blocked or n):
            message = tr('有未完成项')
        elif self.cancelled:
            message = tr('已取消')
        elif self.written and not (blocked or n):
            message = tr('已完成')
        _update(self.notice, message)

    def _exclusions(self):
        return '\n'.join(f'{Path(path).name} · {indices}' for path, indices in self.omitted.items())

    def _save(self):
        if self.busy or self.first_only or not self.save.isEnabled():
            return
        if self.paper_only:
            self.print_rows = list(self.records.values())
            self.accept()
            return
        if self.omitted and not self.exclusions_accepted:
            box = QMessageBox(QMessageBox.Icon.Question, tr('未选页面'),
                              tr('以下页面不会写出，是否继续？'), parent=self)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setInformativeText(self._exclusions())
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.setDefaultButton(QMessageBox.StandardButton.No)
            if box.exec() != QMessageBox.StandardButton.Yes:
                return
            self.exclusions_accepted = True
        changed = self.batch.changed_outputs()
        if changed:
            QMessageBox.warning(self, self.windowTitle(), tr('目标文件在处理期间发生变化，未覆盖，请重新选择输出文件。')
                                + '\n' + '\n'.join(changed))
            return
        self.busy = self.started = True
        try:
            completed = commit_pending(self, self.batch, self.records.values(), self.root, self.written, self.errors)
            self.cancelled = not completed
        finally:
            self.busy = False
        self._replan()
        self._finish_if_complete()

    def _finish_if_complete(self):
        if (self.cancelled or self.recoverable or not self.written
                or any(r['state'] not in ('done', 'skip') for r in self.records.values())):
            return
        self._open_on_finish()
        if self.close_on_success:
            self.accept()

    def _multiple_folders(self):
        return len({Path(path).parent for path in self.written.values()}) > 1

    def _open_on_finish(self):
        # The runner offers a grouped list. Do not interrupt completion with
        # another modal dialog or open a separate window for every source.
        if self.beside and self.close_on_success and self._multiple_folders():
            return
        if self.output['open'] and not getattr(self.host, 'closing', False):
            self._open()

    def _open(self):
        if self.written and not self.opened:
            if self.save_only:
                self.opened = True
                self.open_button.setEnabled(False)
            if self.beside:
                from app.batchresults import show_outputs
                show_outputs(self, self.written.values())
            else:
                self.host._open_output_folder(self.root)

    def done(self, result):
        if self.busy:
            return
        pending = any(r['state'] not in ('done', 'skip') for r in self.records.values())
        closing_clean = getattr(self.host, 'closing', False) and not (
            self.drafts or self.manual or any(f.get('values') or f.get('name') for f in self.fixes.values()))
        if not self.first_only and self.print_rows is None and pending and not closing_clean:
            if QMessageBox.question(self, self.windowTitle(), tr('还有未完成项，关闭后不能继续本次任务。仍要关闭吗？'),
                                    defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        if self.recoverable and result == QDialog.DialogCode.Accepted:
            self._open_on_finish()
        self.preview.shutdown()
        super().done(result)
