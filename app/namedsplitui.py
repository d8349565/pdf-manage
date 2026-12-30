"""Optional rule-based names for the existing split groups and PDF writer."""
from dataclasses import replace
import os
from pathlib import Path

from PyQt6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PyQt6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QFileDialog, QHBoxLayout,
                             QHeaderView, QMessageBox, QPushButton, QSplitter, QTableView,
                             QTableWidget, QTableWidgetItem, QVBoxLayout)

from app.exportdialogs import buttons, hint
from app.i18n import tr
from app.namingconfig import current_config, import_config, remember_config, saved_configs, update_config
from app.naminglibrary import manage_configs
from app.ocr.contracts import OCRError
from app.ocr.named_split import recognize_groups, unique_stems
from app.ocr.naming import load_profiles, read_config, safe_stem, with_header
from app.output import OperationCancelled, stamp
from app.pagepreviewlist import ScrollablePagePreview
from app.pagetoolsui import ElidedComboBox
from app.pdfio import PdfError
from app.progress import run_operation
from app.storage import StorageError, check_directory
from app.themes import set_theme_style
from app.workspace import page_intervals


def review_reason(code):
    return {'direction': tr('方向待核对'), 'missing': tr('没有找到符合规则的值'), 'low': tr('识别分数偏低'),
            'position': tr('无法确认对应的标签或列'), 'conflict': tr('有多个不同的读数'),
            'filename': tr('文件名为空或过长')}.get(code, '')


def score_parts(scores):
    threshold = f'{scores.threshold*100:.6f}'.rstrip('0').rstrip('.') + '%'

    def percent(value):
        # Preserve the side of the threshold even at 84.999% or 99.999%.
        if not 0 <= value <= 1:
            return '—'
        if value < scores.threshold <= round(value, 4):
            return '<' + threshold
        return f'{value*100:.2f}'.rstrip('0').rstrip('.') + '%'

    parts = []
    if scores.label is not None:
        parts.append((scores.label, tr('标签 {p0}', p0=percent(scores.label))))
    if scores.header is not None:
        parts.append((scores.header, tr('表头 {p0}', p0=percent(scores.header))))
    parts.append((scores.text, tr('文字 {p0}', p0=percent(scores.text))))
    parts.sort(key=lambda pair: pair[0] if 0 <= pair[0] <= 1 else -1)
    return [label for _, label in parts] + [tr('要求 ≥ {p0}', p0=threshold)]


def field_reason(item, key, code):
    if code == 'missing' and (header := dict(item.headers).get(key)):
        return tr('检测到未配置的表头“{p0}”', p0=header)
    if code == 'low' and (scores := dict(item.low_scores).get(key)):
        return ' · '.join(score_parts(scores))
    return review_reason(code)


def review_detail(item):
    return '　·　'.join(f'{key}  {field_reason(item, key, code)}' for key, code in item.issues) or item.review


def add_header(data, index, key, header):
    field = next(f for f in data[index]['fields'] if f['key'].strip() == key)
    if header not in field['anchors']:
        field['anchors'].append(header)


def orientation_box(prefs):
    box = QCheckBox(tr('逐页自动转正'))
    box.setToolTip(tr('逐页判断文字方向，包括不参与命名的页面。保留手动旋转，只调整预览和输出副本。'))
    box.setChecked(prefs.value('split/autoRotate', True, type=bool))
    return box


def split_folder_box(prefs):
    box = QCheckBox(tr('新建输出文件夹'))
    box.setChecked(prefs.value('split/newFolder', True, type=bool))
    box.setToolTip(tr('取消勾选后，直接保存到原文件夹或所选位置。同名文件自动编号。'))
    return box


class ConfigPicker(ElidedComboBox):
    """Select a local configuration without reopening its import file."""
    def __init__(self):
        super().__init__()
        self.setAccessibleName(tr('命名配置'))
        self.setMinimumWidth(100)

    def reload(self, path, error=''):
        self.clear()
        try:
            for item in saved_configs():
                self.addItem(item.stem, str(item))
        except (OSError, ValueError) as exc:
            error = str(exc)
        self.setCurrentIndex(self.findData(path))
        placeholder = error or tr('请选择或导入命名配置。')
        self.setPlaceholderText(placeholder)
        self.setToolTip(tr('配置已保存在纸序 PDF 中，无需保留原文件。') if self.currentIndex() >= 0 else placeholder)


def config_error(exc):
    if isinstance(exc, FileNotFoundError):
        return tr('找不到上次的命名配置，请重新导入。')
    return str(exc)


class NamingSettings(QDialog):
    def __init__(self, host, *, start=False, initial_error=''):
        super().__init__(host)
        from app.ocrui import install_local_runtime
        from app.storageui import SETTINGS_QSS
        from app.ui import ElidedTitleLabel
        self.prefs = host._window_settings
        self.setObjectName('ocrSettings')
        set_theme_style(self, SETTINGS_QSS)
        self.setWindowTitle(tr('命名设置'))
        self.setMinimumWidth(530)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        self.intro = hint(layout, tr('按规则命名，保留原文件。同名文件自动编号。'))
        row = QHBoxLayout()
        self.path = ConfigPicker()
        self.path.activated.connect(lambda: self.set_path(self.path.currentData()))
        row.addWidget(self.path, 1)
        choose = QPushButton(tr('导入配置…'))
        choose.clicked.connect(self.choose)
        row.addWidget(choose)
        self.library = QPushButton(tr('管理配置'))
        self.library.clicked.connect(self.manage_configs)
        row.addWidget(self.library)
        layout.addLayout(row)
        self.summary = ElidedTitleLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        heading = QHBoxLayout()
        heading.addWidget(self.summary, 1)
        self.edit = QPushButton(tr('可视化编辑…'))
        self.edit.clicked.connect(self.edit_rules)
        heading.addWidget(self.edit)
        layout.addLayout(heading)
        self.rules = rules = QTableWidget(0, 2)
        rules.setAccessibleName(tr('命名配置'))
        rules.setHorizontalHeaderLabels([tr('方案名称'), tr('匹配关键词')])
        rules.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        rules.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        rules.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        rules.doubleClicked.connect(lambda _: self.edit_rules())
        rules.setWordWrap(False)
        rules.setShowGrid(False)
        rules.setTextElideMode(Qt.TextElideMode.ElideRight)
        rules.verticalHeader().hide()
        rules.verticalHeader().setDefaultSectionSize(36)
        rules.setColumnWidth(0, 165)
        rules.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(rules)
        self.auto_rotate = orientation_box(self.prefs)
        layout.addWidget(self.auto_rotate)
        self.review = QCheckBox(tr('每次输出前核对文件名'))
        self.review.setChecked(self.prefs.value('split/review', False, type=bool))
        layout.addWidget(self.review)
        self.choose_parent = QCheckBox(tr('每次选择输出位置'))
        self.choose_parent.setChecked(self.prefs.value('split/chooseParent', False, type=bool))
        self.new_folder = split_folder_box(self.prefs)
        location = QHBoxLayout()
        location.addWidget(self.choose_parent)
        location.addWidget(self.new_folder)
        location.addStretch()
        layout.addLayout(location)
        components = QHBoxLayout()
        hint(components, tr('有文字直接读取。扫描页需 OCR 包。'))
        install = QPushButton(tr('导入 OCR 包…'))
        install.clicked.connect(lambda: install_local_runtime(self))
        components.addWidget(install)
        layout.addLayout(components)
        whole = start and host.split_options.whole.isChecked()
        action = tr('识别并重命名') if whole else tr('识别命名并拆分')
        self.start = buttons(self, layout, action if start else tr('保存'))
        self.start.setDefault(True)
        self.config, self.profiles = '', ()
        self.set_path(error=initial_error)

    def manage_configs(self):
        path = manage_configs(self, self.prefs, self.config)
        if self.config and not path:
            self.config, self.profiles = '', ()
        self.set_path(path or None)

    def choose(self):
        path, _ = QFileDialog.getOpenFileName(self, tr('选择配置…'), '', tr('命名配置') + ' (*.json)')
        if path:
            self.set_path(path)

    def set_path(self, path=None, *, error=''):
        try:
            saved = '' if error else (current_config(self.prefs) if path is None else import_config(path))
            profiles = load_profiles(saved) if saved else ()
        except (ValueError, OSError) as exc:
            error = config_error(exc)
            if path is not None:
                self.path.setCurrentIndex(self.path.findData(self.config))
                QMessageBox.warning(self, tr('导入配置…'), error)
                return
        else:
            self.config, self.profiles = saved, profiles
        self.path.reload(self.config, error)
        self.summary.setVisible(bool(self.profiles))
        self.summary.setFullText(tr('按每份首页自动匹配 · {p0} 套方案', p0=len(self.profiles)))
        self.rules.setRowCount(len(self.profiles))
        for row, profile in enumerate(self.profiles):
            words = '、'.join(profile.keywords) or (tr('自动') if len(self.profiles) == 1 else tr('未配置'))
            for col, text in enumerate((profile.name, words)):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.rules.setItem(row, col, item)
        self.rules.setVisible(bool(self.profiles))
        if self.profiles:
            self.rules.selectRow(0)
        self.rules.setFixedHeight(self.rules.horizontalHeader().sizeHint().height()
                                  + min(4, len(self.profiles))*self.rules.rowHeight(0) + 4)
        self.start.setEnabled(bool(self.profiles))

    def edit_rules(self):
        saved = open_studio(self.parent(), settings=self)
        if saved:
            self.set_path(saved)

    def accept(self):
        if self.profiles:
            try:
                remember_config(self.prefs, self.config)
            except OSError as exc:
                QMessageBox.warning(self, self.windowTitle(), str(exc))
                return
            self.prefs.setValue('split/autoRotate', self.auto_rotate.isChecked())
            self.prefs.setValue('split/review', self.review.isChecked())
            self.prefs.setValue('split/chooseParent', self.choose_parent.isChecked())
            self.prefs.setValue('split/newFolder', self.new_folder.isChecked())
            super().accept()


class _Names(QAbstractTableModel):
    def __init__(self, groups, items, parent):
        super().__init__(parent)
        self.groups, self.items = groups, list(items)
        self.edited = set()
        self.raw = [item.stem for item in items]
        self.names = unique_stems(self.raw)
        self.pending = [i for i, item in enumerate(items) if item.review]
        self.visible = range(len(items))
        self.labels = (tr('页码'), tr('文件名'), tr('待核对'), tr('匹配方案'))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.visible)

    def columnCount(self, parent=QModelIndex()):
        return len(self.labels)

    def headerData(self, section, orientation, role):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.labels[section]

    def flags(self, index):
        flags = super().flags(index)
        return flags | Qt.ItemFlag.ItemIsEditable if index.column() == 1 else flags

    def data(self, index, role):
        if not index.isValid():
            return None
        i = self.visible[index.row()]
        if role == Qt.ItemDataRole.EditRole and index.column() == 1:
            return self.names[i]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            if index.column() == 0:
                return page_intervals(self.groups[i])
            if index.column() == 1:
                return self.names[i] + '.pdf'
            if index.column() == 3:
                return self.items[i].profile or '—'
            if role == Qt.ItemDataRole.ToolTipRole:
                return review_detail(self.items[i])
            return self.items[i].review

    def setData(self, index, value, role):
        if role != Qt.ItemDataRole.EditRole or index.column() != 1 or not safe_stem(value):
            return False
        self.raw[self.visible[index.row()]] = safe_stem(value)
        self.edited.add(self.visible[index.row()])
        self.refresh_names()
        self.dataChanged.emit(self.index(0, 1), self.index(self.rowCount()-1, 1))
        return True

    def refresh_names(self):
        # 先为手改名称占位，重试得到的同名文件再编号，表格和导出顺序不变。
        order = sorted(range(len(self.raw)), key=lambda i: i not in self.edited)
        for i, name in zip(order, unique_stems(self.raw[i] for i in order)):
            self.names[i] = name


class ReviewNames(QDialog):
    def __init__(self, host, pages, groups, items, *, profiles=(), config_path=''):
        super().__init__(host)
        self.profiles = profiles
        self.config_path = config_path
        self.store = host.store
        self.pages = list(pages)
        self.current_page = None
        self.setWindowTitle(tr('核对文件名'))
        self.resize(1020, 600)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        self.model = _Names(groups, items, self)
        count = len(self.model.pending)
        self.summary = hint(layout, '')
        self.only_pending = QCheckBox(tr('只看待核对项'))
        self._summary()
        self.only_pending.toggled.connect(self.filter)
        layout.addWidget(self.only_pending)
        splitter = QSplitter()
        self.table = table = QTableView()
        set_theme_style(table, '''
            QTableView { background: #FFFFFF; border: 1px solid #D5DFD6; color: #134E4A;
                         selection-background-color: #CCFBF1; selection-color: #0F766E; }
            QTableView::item { padding: 0 6px; border-bottom: 1px solid #E2EEEC; }
            QTableView QLineEdit { min-height: 20px; padding: 2px; }
        ''')
        table.setAccessibleName(tr('核对文件名'))
        table.setModel(self.model)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(table.editTriggers() | QAbstractItemView.EditTrigger.EditKeyPressed)
        table.setShowGrid(False)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(40)
        table.setColumnWidth(0, 64)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.setColumnWidth(2, 132)
        table.setColumnWidth(3, 104)
        table.horizontalHeader().moveSection(3, 1)
        table.setColumnHidden(2, not count)
        table.selectionModel().currentRowChanged.connect(self.preview_row)
        splitter.addWidget(table)
        self.preview = ScrollablePagePreview(host.store, self.pages)
        self.preview.max_paper_width = 900
        self.preview.page_changed.connect(self._page_changed)
        splitter.addWidget(self.preview)
        splitter.setSizes([665, 335])
        layout.addWidget(splitter, 1)
        from app.ui import ElidedTitleLabel
        self.detail = ElidedTitleLabel()
        self.detail.setObjectName('hint')
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        info = QHBoxLayout()
        info.addWidget(self.detail, 1)
        self.add_button = QPushButton(tr('添加表头并重试…'))
        self.add_button.setAutoDefault(False)
        self.add_button.clicked.connect(self.retry_header)
        self.add_button.hide()
        info.addWidget(self.add_button)
        for angle, text in ((-90, tr('向左旋转 90°')), (90, tr('向右旋转 90°'))):
            rotate = QPushButton(text)
            rotate.setAutoDefault(False)
            rotate.clicked.connect(lambda _, degrees=angle: self.rotate(degrees))
            info.addWidget(rotate)
        layout.addLayout(info)
        action = tr('另存副本') if len(items) == 1 else tr('拆分为 {p0} 个文件', p0=len(items))
        buttons(self, layout, action).setDefault(True)
        table.setCurrentIndex(self.model.index(self.model.pending[0] if count else 0, 1))
        self.model.dataChanged.connect(self._show_issue)

    def _summary(self):
        count = len(self.model.pending)
        total = len(self.model.items)
        self.summary.setText(tr('共 {p0} 份，{p1} 份待核对。双击文件名可修改，同名自动编号。', p0=total, p1=count))
        self.only_pending.setVisible(0 < count < total)

    def filter(self, pending):
        self.model.beginResetModel()
        self.model.visible = self.model.pending if pending else range(len(self.model.items))
        self.model.endResetModel()
        self.table.setCurrentIndex(self.model.index(0, 1))

    def preview_row(self, current, _previous):
        if current.isValid():
            row = self.model.visible[current.row()]
            self.current_page = self.model.groups[row][0]
            self.preview.set_rows(self.model.groups[row])
            self._show_issue()
            self.preview.scrollToTop()

    def _show_issue(self):
        index = self.table.currentIndex()
        if not index.isValid():
            self.add_button.hide()
            return
        row = self.model.visible[index.row()]
        item = self.model.items[row]
        self.detail.setFullText(review_detail(item))
        self.add_button.setVisible(bool(self.profiles and self._can_retry(row)))

    def _can_retry(self, row):
        item = self.model.items[row]
        return (item.headers and item.profile_index is not None and row not in self.model.edited
                and not any(code == 'direction' for _, code in item.issues))

    def retry_header(self):
        model = self.model
        row = model.visible[self.table.currentIndex().row()]
        item = model.items[row]
        index = item.profile_index
        key, header = item.headers[0]
        targets = [i for i in model.pending if self._can_retry(i) and model.items[i].profile_index == index
                   and (key, header) in model.items[i].headers]
        profile = self.profiles[index]
        box = QMessageBox(QMessageBox.Icon.Question, tr('添加表头并重试…'), '', parent=self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(tr('将“{p0}”添加为“{p1}”的定位表头？', p0=header, p1=key))
        box.setInformativeText(tr('仅重试方案“{p0}”中有此提示的 {p1} 份文件。手动修改的文件名会保留。',
                                  p0=profile.name, p1=len(targets)))
        save = QCheckBox(tr('同时保存到当前配置'))
        if self.config_path:
            box.setCheckBox(save)
        retry = box.addButton(tr('重试'), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is not retry:
            return
        profiles = list(self.profiles)
        fields = tuple(with_header(f, header) if f.key == key else f for f in profile.fields)
        profiles[index] = replace(profile, fields=fields)
        try:
            if save.isChecked():
                expected = stamp(self.config_path)
                data, single, saved = read_config(self.config_path)
                if not expected or saved != tuple(self.profiles):
                    raise ValueError(tr('配置文件已变化，请另存配置。'))
                add_header(data, index, key, header)
            # Use the already oriented copies, including any manual corrections.
            results = run_operation(self, tr('识别命名并拆分'), lambda progress, cancel:
                recognize_groups(self.store, self.pages, [model.groups[i] for i in targets],
                                 profiles, progress, cancel, auto_rotate=False),
                cancellable=True, show_delay_ms=0)
            if any(result.profile_index != index for result in results):
                raise ValueError(tr('未匹配到唯一规则'))
            if save.isChecked():
                update_config(self.config_path, data, single, expected)
            else:
                self.config_path = ''
        except OperationCancelled:
            return
        except (OSError, ValueError, PdfError, RuntimeError) as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))
            return
        self.profiles = tuple(profiles)
        for i, result in zip(targets, results):
            model.items[i] = result
            model.raw[i] = result.stem
        model.refresh_names()
        model.pending = [i for i, result in enumerate(model.items) if result.review]
        self._summary()
        if not self.only_pending.isVisible():
            self.only_pending.setChecked(False)
        self.filter(self.only_pending.isChecked())
        if row in model.visible:
            self.table.setCurrentIndex(model.index(model.visible.index(row), 1))
            if not model.items[row].review:
                self.detail.setFullText(tr('已重新识别，请核对文件名。'))

    def _page_changed(self, index):
        self.current_page = index

    def rotate(self, angle):
        index = self.current_page
        if index is not None:
            self.pages[index] = self.pages[index].rotated(angle)
            self.preview.set_rows(self.preview.rows, force=True)
            self.preview.scroll_to_page(index)
            self.detail.setFullText(tr('已调整副本方向，请核对文件名。'))

    def done(self, result):
        self.preview.shutdown()
        super().done(result)


def _output_parent(host, pages):
    source = Path(host.ws.path) if host.ws.path else Path(pages[0].source_path)
    parent = source.parent
    choose = host._window_settings.value('split/chooseParent', False, type=bool)
    if not host.ws.path and any(Path(p.source_path).parent != parent for p in pages):
        choose = True
    try:
        check_directory('output', parent)
    except StorageError:
        choose = True
    if choose or not parent.is_absolute() or not parent.is_dir():
        selected = QFileDialog.getExistingDirectory(host, tr('选择输出目录'), str(parent))
        if not selected:
            return None
        parent = Path(selected)
        check_directory('output', parent)
    return parent


def _new_folder(parent, source, whole=False):
    suffix = tr('重命名') if whole else tr('拆分')
    title = safe_stem(Path(source).stem) + '_' + suffix if source else suffix
    number = 1
    while True:
        path = parent / (title if number == 1 else f'{title} ({number})')
        try:
            path.mkdir()
            return path
        except FileExistsError:
            number += 1


def _flat_destinations(folder, names):
    # Reserve all the names shown in review before numbering around older files.
    targets = [folder / (name + '.pdf') for name in names]
    reserved = set(targets)
    for index, target in enumerate(targets):
        if not os.path.lexists(target):
            continue
        number = 2
        while True:
            candidate = folder / f'{target.stem} ({number}).pdf'
            if candidate not in reserved and not os.path.lexists(candidate):
                targets[index] = candidate
                reserved.add(candidate)
                break
            number += 1
    return [str(target) for target in targets]


def open_studio(host, *, settings=None):
    from app.namingstudio import NamingStudio
    if not host.ws.pages or not host._allow_operation('modify') or not host._allow_operation('copy'):
        return None
    host._ensure_tools()
    dialog = NamingStudio(host, settings=settings)
    try:
        if dialog.exec() and not settings:
            if tuple(host.ws.pages) != dialog.pages:
                QMessageBox.warning(host, tr('拆分失败'), tr('工作区页面已变化，请重新打开识别命名并拆分。'))
                return None
            open_named_split(host, profiles=dialog.profiles, groups=dialog.output_groups,
                             config_path=dialog.path if dialog.original == dialog.data else '',
                             previews=dialog.matches, manual_turns=dialog.output_turns, whole=dialog.whole)
        return dialog.saved_path
    finally:
        dialog.deleteLater()


def open_named_split(host, *, settings=False, profiles=None, groups=None, previews=None, manual_turns=None,
                     config_path='', whole=False):
    if not settings and (not host.ws.pages or not host._allow_operation('modify')
                         or not host._allow_operation('copy')):
        return
    prefs = host._window_settings
    initial_error = ''
    if profiles is None:
        try:
            config_path = '' if settings else current_config(prefs)
            profiles = load_profiles(config_path) if config_path else ()
        except (ValueError, OSError) as exc:
            # Legacy migration may already have cleared an invalid path.
            initial_error = config_error(exc)
            profiles = ()
    if not profiles:
        dialog = NamingSettings(host, start=not settings, initial_error=initial_error)
        try:
            if not dialog.exec() or settings:
                return
            profiles = dialog.profiles
            config_path = dialog.config
        finally:
            dialog.deleteLater()
    try:
        if groups is None:
            groups = host._split_groups()
            whole = host.split_options.whole.isChecked()
        pages = list(host.ws.pages)
        source = host.ws.path
        parent = _output_parent(host, pages)
        if parent is None:
            return
        auto_rotate = prefs.value('split/autoRotate', True, type=bool)
        if previews and all(tuple(group) in previews for group in groups):
            items = [previews[tuple(group)] for group in groups]
        else:
            items = run_operation(host, tr('识别并重命名') if whole else tr('识别命名并拆分'), lambda progress, cancel:
                                  recognize_groups(host.store, pages, groups, profiles, progress, cancel,
                                                   previews=previews, auto_rotate=auto_rotate,
                                                   manual_turns=manual_turns),
                                  cancellable=True, show_delay_ms=0)
        # Apply the preview's final corrections once per source page, even
        # for cached or overlapping groups. A review can still adjust the copy.
        turns = {i: angle for item in items for i, angle in item.turns if angle}
        turns.update(manual_turns or {})
        for index, angle in turns.items():
            if angle:
                pages[index] = pages[index].rotated(angle)
        if any(item.review for item in items) or prefs.value('split/review', False, type=bool):
            review = ReviewNames(host, pages, groups, items, profiles=profiles, config_path=config_path)
            try:
                if not review.exec():
                    return
                names = review.model.names
                pages = review.pages
            finally:
                review.deleteLater()
        else:
            names = unique_stems(item.stem for item in items)
        create_folder = prefs.value('split/newFolder', True, type=bool)
        folder = _new_folder(parent, source, whole) if create_folder else parent
        try:
            dests = ([str(folder / (name + '.pdf')) for name in names] if create_folder
                     else _flat_destinations(folder, names))
            if any(host.ws.blocks_export_to(dest) for dest in dests):
                raise PdfError(tr('不能覆盖来源'))
            title = tr('另存副本') if whole else tr('拆分 PDF')
            results = host._write_pdf(pages, None, title, groups=groups, dests=dests, create_only=True)
        finally:
            # Only an empty folder created by this operation can be removed.
            if create_folder:
                try:
                    folder.rmdir()
                except OSError:
                    pass
        if results:
            host.statusBar().showMessage(tr('已写出 {p0} 个文件，工作区未改动', p0=len(results)))
            host._show_write_notes(results)
            host._show_export_success(str(folder))
            host._open_output_folder(str(folder))
    except OperationCancelled as exc:
        host.statusBar().showMessage(str(exc), 8000)
    except OCRError as exc:
        from app.ocrui import install_local_runtime
        box = QMessageBox(QMessageBox.Icon.Warning, tr('文字识别（OCR）'), str(exc), parent=host)
        install = box.addButton(tr('导入 OCR 包…'), QMessageBox.ButtonRole.ActionRole)
        box.addButton(tr('取消'), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is install:
            install_local_runtime(host)
    except (OSError, ValueError, PdfError, RuntimeError) as exc:
        QMessageBox.warning(host, tr('导出失败') if whole else tr('拆分失败'), str(exc))
