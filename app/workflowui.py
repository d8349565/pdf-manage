"""Structured PDF workflows. Nothing is written while editing or previewing."""
from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import re

from PyQt6.QtCore import QBuffer, QIODevice, QStandardPaths, Qt
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (QAbstractItemView, QDialog, QFileDialog, QInputDialog, QLineEdit,
                             QHeaderView, QLabel, QListWidget, QListWidgetItem, QMenu, QMessageBox,
                             QPushButton, QTableWidgetItem, QVBoxLayout, QWidget)

from app import APP_SLUG, workflow, workflowlibrary as library
from app.runtime import portable_root
from app.exportdialogs import buttons
from app.i18n import tr
from app.namedsplitui import NamingSettings
from app.namingconfig import config_directory, import_config, saved_configs
from app.output import OperationCancelled
from app.pdfio import PdfError, WriteNeedsConfirmation
from app.progress import FileProgress, run_operation
from app.themes import set_theme_style
from app.workflowcontrols import button, combo, control_height, label, line, row
from app.workfloweditor import WorkflowEditor
from app.workflowjobs import WorkflowBatch
from app.workflowoutput import pages_for, print_only, effective_steps


def _key(path):
    return os.path.normcase(os.path.realpath(path))


def sources_saved(owner, paths):
    from app.workflowhost import unsaved_paths
    keys = {_key(path) for path in paths}
    try:
        dirty = owner.host.unsaved_paths() if hasattr(owner.host, 'unsaved_paths') else unsaved_paths(owner.host)
    except ValueError as exc:
        QMessageBox.information(owner, tr('我的工作流'), str(exc))
        return False
    if dirty is None:
        return False
    if any(_key(path) in keys for path in dirty):
        QMessageBox.information(owner, tr('先保存当前文档'), tr('请先保存或另存来源文件，再运行工作流。'))
        return False
    return True


def _read_step(data):
    return next((s for s in data['steps'] if s['kind'] == 'read'), None)


def _preview(batch, data, profiles, progress=None, cancel=None):
    """A read-only trial. Expose only the chosen sample, never its local path."""
    row, = workflow.plan(data, batch.records, profiles)
    first = row['group'][0]
    ref = row['pages'][first].rotated(row['turns'].get(first, 0))
    issue = row['error'] or ' · '.join(message for _, message in row['issues'])
    size = ''
    compressed_pages = None
    if batch.compression and row['status'] == 'ok':
        from app.compression import size_text
        try:
            compressed_pages, count = batch.preview_compression(row, progress, cancel)
            ref = compressed_pages[0]
            size = size_text(count, batch.size_limit)
            if batch.size_limit and count >= batch.size_limit:
                issue = tr('压缩后仍有 {p0}，未保存。请精简原件后重试。', p0=size)
        except WriteNeedsConfirmation as exc:
            issue = str(exc)
    selected_pages = ''
    if data['output'].get('action','save') != 'save':
        from app.workspace import page_intervals
        p = data['output']['print']
        indices = pages_for(len(row['group']), p['scope'], p['range'])
        if p['subset'] != 'all':
            indices = [i for i in indices if i % 2 == (0 if p['subset']=='odd' else 1)]
        if not indices:
            issue = tr('没有可打印的页面')
        else:
            selected_pages = page_intervals(sorted(indices))
            if compressed_pages:
                ref = compressed_pages[indices[0]]
            elif indices[0]:
                idx = row['group'][indices[0]]
                ref = row['pages'][idx].rotated(row['turns'].get(idx,0))
    width, height = batch.store.page_size(ref)
    image = ''
    if 0 < width <= 100 * height and 0 < height <= 100 * width:
        thumbnail = batch.store.render_preview(ref, max(1, round(530 * min(1, width / height))))
        buf = QBuffer()
        if buf.open(QIODevice.OpenModeFlag.WriteOnly) and thumbnail.save(buf, 'PNG'):
            image = bytes(buf.data().toBase64()).decode('ascii')
    values = [[k, v] for k, v in row['fields'].items()
              if k not in ('原文件名', '原页范围', '页数', '序号', '年月')]
    if size:
        values.insert(0, [tr('预览大小'), size])
    if selected_pages:
        values.insert(0, [tr('打印页码'), selected_pages])
    if 'ocr_processed' in row:
        values.insert(0, [workflow.MODULES['ocr'].title(), workflow.ocr_summary(row)])
    values.insert(0, [tr('原页范围'), row['fields']['原页范围']])
    return dict(name=row['name'], folder=' / '.join(row['folders']), values=values,
                issue=issue, image=image)


def _starter(mode):
    data = workflow.template('empty' if mode == 'file' else mode)
    if mode == 'file':
        # The selected configuration determines the types and the filenames.
        data['steps'] = [workflow.new_step('read'), dict(workflow.new_step('classify'), branches=[])]
    return data


def _password(parent, path):
    return QInputDialog.getText(parent, tr('加密 PDF'), tr('{p0} 需要密码', p0=Path(path).name),
                                QLineEdit.EchoMode.Password)


class _ProfileDialog(NamingSettings):
    """The same local library as the split tool. Only commit changes to a workflow."""
    def __init__(self, parent, step, *, new=False, starter=False):
        from app.workflownaming import PdfDrop
        self.starter = starter
        self.inline = False
        self.use_now = False
        self.follow_names = any(s.get('use_profile') for s in parent.editor.data['steps'])
        self.source = workflow.split_settings(workflow.template() if starter else parent.editor.data)
        self.paths, self.sample = list(parent.paths), parent.editor.sample
        super().__init__(parent, initial_error=tr('请选择 OCR 配置'))
        self.review.hide()
        self.choose_parent.hide()
        if not starter:
            self.auto_rotate.setChecked(step['rotate'])
        self.setWindowTitle(tr('识别命名并拆分') if starter else tr('选择 OCR 配置'))
        self.edit.setText(tr('预览与调整'))
        self.edit.setToolTip(tr('查看原页、调整字段和识别框，再测试识别。'))
        self.start.setText(tr('使用这套配置'))
        self.intro.setText(tr('选一套配置即可。里面的方案名就是单据类型，纸序会按每份文件的首页自动匹配。'))
        self.rules.setColumnCount(3)
        self.rules.setHorizontalHeaderLabels([tr('单据类型'), tr('首页关键词'), tr('命名格式')])
        self.rules.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.rules.horizontalHeader().setMinimumHeight(max(30, self.rules.fontMetrics().height() + 10))
        self.rules.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.rules.setColumnWidth(0, 130)
        self.rules.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.resize(680, 480)
        if starter:
            self.resize(660, 480)
            self.library.setText(tr('从安装版选取…'))
            self.library.setVisible(portable_root() is not None)
            self.edit.hide()
            self.intro.setText(tr('选择「识别命名并拆分」里保存的配置。其他绿色版的配置可从 Data/naming 导入。'))
            self.start.setText(tr('预览并设置拆分') if self.paths else tr('选择 PDF 并预览…'))
            self.drop_hint = QPushButton(tr('拖入 PDF，使用上面的配置试读'))
            self.drop_hint.setAutoDefault(False)
            self.drop_hint.setCursor(Qt.CursorShape.PointingHandCursor)
            self.drop_hint.setMinimumHeight(56)
            self.drop_hint.clicked.connect(self._choose_samples)
            set_theme_style(self.drop_hint, '''
                QPushButton { color: #134E4A; border: 1px dashed #0F766E; background: #F0FDFA;
                              border-radius: 8px; font-weight: 600; }
                QPushButton:hover, QPushButton:focus { border: 2px solid #0F766E; }
            ''')
            self.layout().insertWidget(self.layout().indexOf(self.rules)+1, self.drop_hint)
            self.drop_target = PdfDrop(self, self._dropped)
        # Reading a legacy absolute preference through current_config() migrates it.
        # Only preselect a managed file, never write back to the split tool.
        saved = self.prefs.value('split/profile', '', type=str) if starter else ''
        name = saved or (step or {}).get('profile', '')
        if name and not new and Path(name).name == name:
            path = config_directory() / name
            if self.path.findData(str(path)) >= 0:
                self.set_path(str(path))
        elif starter and not name and self.path.count() == 1:
            self.set_path(self.path.itemData(0))
        self._show_types()
        if starter:
            self._sync_picker()

    def set_path(self, path=None, *, error=''):
        super().set_path(path, error=error)
        if self.rules.columnCount() == 3:
            self._show_types()
        if hasattr(self, 'drop_hint'):
            self._sync_picker()

    def _show_types(self):
        self.summary.setFullText(tr('包含 {p0} 种单据', p0=len(workflow.document_types(self.profiles))))
        header = self.rules.horizontalHeader()
        rows = min(4, len(self.profiles)) * self.rules.verticalHeader().defaultSectionSize()
        self.rules.setFixedHeight(max(header.minimumHeight(), header.sizeHint().height()) + rows + 4)
        for index, profile in enumerate(self.profiles):
            cell = QTableWidgetItem(profile.template)
            cell.setToolTip(profile.template)
            self.rules.setItem(index, 2, cell)

    def _sync_picker(self):
        self.drop_hint.setEnabled(bool(self.profiles))
        self.drop_hint.setText(tr('拖入 PDF，使用上面的配置试读') if self.profiles
                               else tr('请先选择 OCR 命名配置。'))

    def manage_configs(self):
        if not self.starter:
            return super().manage_configs()
        # User-initiated file picker only. Never scan another installation or
        # inherit its preferences when launching an isolated portable copy.
        base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
        folder = Path(base) / APP_SLUG / 'naming'
        path, _ = QFileDialog.getOpenFileName(self, tr('从安装版选取…'), str(folder),
                                              tr('命名配置') + ' (*.json)')
        if path:
            self.set_path(path)

    def _choose_samples(self):
        from app.workflownaming import sample_files
        self._dropped(sample_files(self))

    def _dropped(self, paths):
        if not paths:
            return
        paths = list(dict.fromkeys(paths))
        if not self.profiles:
            self.paths, self.sample = paths, 0
            self.start.setText(tr('预览并设置拆分'))
            self.path.setFocus()
            return
        self._preview(paths, 0)

    def accept(self):
        if not self.profiles:
            return
        if self.starter:
            self.edit_rules()
        else:
            QDialog.accept(self)

    def edit_rules(self):
        if self.starter and not self.profiles:
            return False
        if self.paths:
            return self._preview(self.paths, self.sample)
        from app.workflownaming import sample_files
        paths = sample_files(self if self.isVisible() else self.parentWidget())
        return self._preview(paths, 0) if paths else False

    def _preview(self, paths, index):
        from app.workflownaming import edit_sample
        try:
            accepted = edit_sample(self, paths, index)
            if self.starter and not self.inline and accepted:
                QDialog.accept(self)
            return accepted
        except (PdfError, ValueError, OSError, RuntimeError) as exc:
            QMessageBox.warning(self if self.isVisible() else self.parentWidget(), self.windowTitle(), str(exc))
            return False


class _Files(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(tr('输入文件'))
        self.resize(660, 420)
        layout = QVBoxLayout(self)
        self.items = QListWidget()
        self.items.setAccessibleName(self.windowTitle())
        self.items.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.items.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.items.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.items.setWordWrap(False)
        self.items.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items.setUniformItemSizes(True)
        layout.addWidget(self.items)
        self.location = label('')
        self.location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.items.currentItemChanged.connect(self._location)
        layout.addWidget(self.location)
        self.append(parent.paths)
        layout.addLayout(row((button(tr('添加文件…'), self.add), 1),
                             (button(tr('移除'), self.remove), 1),
                             (button(tr('上移'), lambda: self.move(-1)), 1),
                             (button(tr('下移'), lambda: self.move(1)), 1)))
        buttons(self, layout, tr('确定'))

    def _location(self, current, _old):
        self.location.setFullText(current.data(Qt.ItemDataRole.UserRole) if current else '')

    def paths(self):
        return [self.items.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.items.count())]

    def append(self, paths):
        known = {_key(p) for p in self.paths()}
        for path in paths:
            key = _key(path)
            if key not in known:
                item = QListWidgetItem(Path(path).name)
                item.setData(Qt.ItemDataRole.UserRole, str(path))
                item.setToolTip(str(path))
                self.items.addItem(item)
                known.add(key)
        if self.items.count() and self.items.currentRow() < 0:
            self.items.setCurrentRow(0)

    def add(self):
        paths, _ = QFileDialog.getOpenFileNames(self, self.windowTitle(), '', 'PDF (*.pdf)')
        self.append(paths)

    def remove(self):
        for item in self.items.selectedItems():
            self.items.takeItem(self.items.row(item))

    def move(self, delta):
        i = self.items.currentRow()
        if i >= 0 and 0 <= i + delta < self.items.count():
            self.items.insertItem(i + delta, self.items.takeItem(i))
            self.items.setCurrentRow(i + delta)


class WorkflowDialog(QDialog):
    def __init__(self, host, paths=()):
        super().__init__(None if getattr(host, 'standalone', False) else host)
        self.host = host
        self._window_settings = host._window_settings
        self.setWindowTitle(tr('我的工作流'))
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setAcceptDrops(True)
        screen = self.screen().availableGeometry()
        self.resize(min(1220, screen.width() - 28), min(820, screen.height() - 60))
        self.setObjectName('workflowDialog')
        set_theme_style(self, '''
            QDialog#workflowDialog QPushButton, QDialog#workflowDialog QComboBox,
            QDialog#workflowDialog QLineEdit { padding: 4px 9px; min-height: 21px; }
            QDialog#workflowDialog QComboBox { padding-right: 26px; }
            QLabel#workflowTitle { font-size: 16px; font-weight: 600; color: #134E4A; }
            QLabel#workflowProblem { color: #B45309; }
            QInputDialog QLineEdit { min-width: 382px; }
            QInputDialog QPushButton { min-width: 76px; }
            QInputDialog QLineEdit, QInputDialog QPushButton { padding: 4px 8px; min-height: 24px; }
            QPushButton#workflowDetails:checked, QDialog#namingStudio QPushButton#editPattern:checked {
                color: #134E4A; border-color: #0F766E; background: #CCFBF1;
            }
        ''')
        self.paths = []
        self.source = self.expected = None
        self.profiles = ()
        self._binding = None
        self._binding_error = ''
        self.templates = {'empty': tr('空白流程'), 'file': tr('按内容改文件名')}
        self.templates.update({key: tr('内置模板') + ' · ' + name
                               for key, name in workflow.ready_templates().items()})
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        self._entry = None
        self._entry_busy = False
        self.editor = WorkflowEditor(self)
        self.picker = combo(self.windowTitle(), {}, None, self.change_template)
        self.undo = button(tr('撤销'), self.editor.undo, 'undo')
        self.redo = button(tr('重做'), self.editor.redo, 'redo')
        self.message = label('', 'workflowProblem')
        self.save_button = button(tr('保存流程'), self.save)
        self.manage = button(tr('更多'), lambda: None)
        menu = QMenu(self.manage)
        menu.addAction(tr('导入工作流…'), self.import_template)
        self.export_action = menu.addAction(tr('导出分享…'), self.export_template)
        menu.addSeparator()
        menu.addAction(tr('另存为…'), lambda: self.save(copy=True))
        self.rename_action = menu.addAction(tr('重命名…'), lambda: self.save(rename=True))
        self.delete_action = menu.addAction(tr('删除'), self.delete_template)
        self.manage.setMenu(menu)
        self.top_bar = QWidget()
        title = QLabel(self.windowTitle())
        title.setObjectName('workflowTitle')
        for icon in (self.undo, self.redo):
            icon.setFixedSize(control_height(), control_height())
        for btn, padding in ((self.save_button, 32), (self.manage, 50)):
            btn.setMinimumWidth(btn.fontMetrics().horizontalAdvance(btn.accessibleName()) + padding)
        self.start_button = button(tr('使用流程'), self.start)
        self.start_button.setObjectName('primary')
        self.start_button.setProperty('primary', True)
        self.start_button.setMinimumWidth(self.start_button.fontMetrics().horizontalAdvance(tr('使用流程')) + 32)
        self.top_bar.setLayout(row(title, (self.picker, 7), self.undo, self.redo, (self.message, 7),
                                   (self.save_button, 3), (self.manage, 3), (self.start_button, 3)))
        layout.addWidget(self.top_bar)
        layout.addWidget(self.editor, 1)
        self.root = line('', tr('输出文件夹'))
        self.root.setReadOnly(True)
        self.root.setPlaceholderText(tr('请选择输出文件夹'))
        self.test_button = menu.addAction(tr('预览一份'), lambda: self.start(first_only=True, sample=self.editor.sample))
        self.new_profile_action = menu.addAction(tr('新建配置'), lambda: self.profile_action('newProfile', self.editor.sample))
        self.edit_profile_action = menu.addAction(tr('预览与调整'), lambda: self.profile_action('editProfile', self.editor.sample))
        self.bottom_bar = QWidget()
        save_to = QLabel(tr('默认输出文件夹'))
        save_to.setObjectName('workflowTitle')
        choose = button(tr('选择文件夹…'), self.choose_folder)
        choose.setMinimumWidth(choose.fontMetrics().horizontalAdvance(choose.accessibleName()) + 32)
        self.bottom_bar.setLayout(row(save_to, (self.root, 12), (choose, 4)))
        layout.addWidget(self.bottom_bar)
        self.editor.entryAction.connect(self._entry_action)
        self.editor.filesDropped.connect(self._receive_pdfs, Qt.ConnectionType.QueuedConnection)
        self.editor.changed.connect(self.changed)
        self.editor.chooseProfile.connect(self.choose_profile)
        self.editor.startFromProfile.connect(self.start_from_profile)
        self.editor.newBlank.connect(self.new_blank)
        self.editor.openTemplate.connect(self.change_template)
        self.editor.importTemplate.connect(self.import_template)
        self.editor.choosePrinter.connect(self.choose_printer)
        self.editor.printDelivery.connect(self.set_print_delivery)
        self.editor.previewSheets.connect(lambda: self.start(first_only=True, sheets=True))
        self.editor.chooseFiles.connect(self.add_files)
        self.editor.manageFiles.connect(self.manage_files)
        self.editor.profileAction.connect(self.profile_action)
        self.editor.saveRequested.connect(self.save)
        self.editor.availabilityChanged.connect(self.changed)
        self.save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self, activated=self.save)
        self.refresh_templates()
        previous = self._window_settings.value('workflow/last', '', type=str)
        idx = self.picker.findData(previous)
        # Only a deliberately saved flow may prefill the editor on a later visit.
        self.load(previous if idx >= 0 and previous not in self.templates else 'empty')
        self.set_paths(paths)

    def new_blank(self):
        if self.discard():
            self._hide_entry()
            self.load('empty')

    def import_template(self):
        from app.workflowtransfer import import_template
        if not self.discard():
            return
        path = import_template(self)
        if not path:
            return
        self._hide_entry()
        self.refresh_templates()
        self.load(path.name)
        if hasattr(self.host, 'refresh_workflows'):
            self.host.refresh_workflows()
        if not self.errors:
            self.message.setFullText(tr('已保存到首页，拖入 PDF 即可执行。'))

    def export_template(self):
        from app.workflowtransfer import export_template
        if self.sync_editor(for_save=True):
            export_template(self, deepcopy(self.editor.data))

    def set_print_delivery(self, mode):
        if not self.sync_editor() or self.editor.data['output']['action'] == 'save':
            return
        preset = self.editor.data['output']['print']
        if mode == 'direct' and not preset['printer']:
            self.choose_printer(direct=True)
            return
        if mode != preset['delivery']:
            self.editor.checkpoint()
            preset['delivery'] = mode
            self.changed()
            self.editor.select('output')

    def choose_printer(self, *, direct=False):
        if not self.sync_editor():
            return
        from PyQt6.QtPrintSupport import QPrinterInfo
        names = [p for p in QPrinterInfo.availablePrinterNames() if p.casefold() != 'microsoft print to pdf']
        preset = self.editor.data['output']['print']
        if direct and not names:
            QMessageBox.information(self, tr('直接打印'), tr('请先连接打印机，再开启直接打印。'))
            return
        options = names if direct else [tr('打印时选择'), *names]
        index = options.index(preset['printer']) if preset['printer'] in names else 0
        selected, ok = QInputDialog.getItem(self, tr('直接打印') if direct else tr('打印机'),
                                             tr('选择直接打印使用的打印机') if direct else tr('打印机'),
                                             options, index, False)
        if ok:
            if selected in names:
                from PyQt6.QtGui import QPageSize
                info = QPrinterInfo.printerInfo(selected)
                self.editor.printer_papers[selected] = {
                    size.id().name: size.name() for size in info.supportedPageSizes()
                    if size.id() != QPageSize.PageSizeId.Custom}
            self.editor.checkpoint()
            preset['printer'] = selected if selected in names else ''
            if direct and preset['printer']:
                preset['delivery'] = 'direct'
            elif not preset['printer']:
                preset['delivery'] = 'preview'
            self.changed()
            self.editor.select('output')

    def refresh_templates(self):
        self.picker.clear()
        for key, name in self.templates.items():
            self.picker.addItem(name, key)
        try:
            for path, name in library.labels():
                self.picker.addItem(name, path.name)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))

    def change_template(self, key):
        if key == self.key:
            return
        if key == 'file':
            self.picker.setCurrentIndex(self.picker.findData(self.key))
            self._entry_action('start')
            return
        if self.discard():
            self.load(key)
        self.picker.setCurrentIndex(self.picker.findData(self.key))

    def edit_output(self, key):
        """Open the named flow without ever applying its settings to the previous one."""
        if self._entry is not None or self._entry_busy or not self.sync_editor():
            return False
        if key != self.key:
            self.change_template(key)
        if self.key != key:
            return False
        self.editor.select('output', open_editor=True)
        return True

    def load(self, key):
        try:
            if key in self.templates:
                data = _starter(key)
                if key not in workflow.ready_templates():
                    data['name'] = self.templates[key]
                self.source = self.expected = None
            else:
                source = next(p for p in library.files() if p.name == key)
                data, self.expected = library.load(source)
                self.source = source
        except (OSError, ValueError, StopIteration) as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc) or tr('配置文件已变化，请刷新后重试。'))
            if not hasattr(self, 'key'):
                self.load('empty')
            return
        if getattr(self, 'key', '') == 'profile-draft':
            self.refresh_templates()
        self.key = key
        self._binding = None
        self.picker.setCurrentIndex(self.picker.findData(key))
        self.root.setText(data['output']['root'])
        self.editor.set_data(data)
        self.original = deepcopy(data)
        self.changed()
        self._window_settings.setValue('workflow/last', key)

    def _profiles(self, force=False):
        step = _read_step(self.editor.data)
        ref = (step['profile'], step['digest']) if step and step['on'] else ('', '')
        if force or ref != self._binding:
            self._binding_error = ''
            try:
                self.profiles = library.load_profiles(step) if ref[0] else ()
            except ValueError as exc:
                self._binding_error = str(exc)
                self.profiles = ()
            self._binding = ref
            self.editor.set_profiles(self.profiles)

    def changed(self):
        self._profiles()
        data = self.editor.data
        self.errors = workflow.validate(data, self.profiles)
        if not print_only(data) and data['output']['remember'] and not self.root.text():
            self.errors['output'] = tr('请选择输出文件夹')
        # Protect unfinished numeric/range edits while still allowing a draft
        # that deliberately needs to be bound to an OCR profile later.
        self.invalid_setting = next((s['id'] for s in effective_steps(data)
                                     if s['id'] in self.errors and s['kind'] in ('compress','ocr','split')), None)
        if 'output' in self.errors:
            self.invalid_setting = 'output'
        if self._binding_error:
            self.errors[_read_step(data)['id']] = self._binding_error
        reader = _read_step(data)
        blank = not data['steps'] and data['output']['action'] == 'save'
        self.top_bar.setVisible(self._entry is None and (not blank or bool(self.source) or self.dirty()))
        self.editor.show_errors({} if blank else self.errors)
        self.message.setFullText('' if blank else next(iter(self.errors.values()), ''))
        self.new_profile_action.setEnabled(bool(reader and reader['on']))
        self.edit_profile_action.setEnabled(bool(reader and reader['on'] and self.profiles))
        self.undo.setEnabled(self.editor.can_undo)
        self.redo.setEnabled(self.editor.can_redo)
        self.rename_action.setEnabled(self.editor.ready and bool(self.source))
        self.delete_action.setEnabled(self.editor.ready and bool(self.source))
        self.save_button.setEnabled(self.editor.ready and self.invalid_setting is None)
        self.save_shortcut.setEnabled(self._entry is None and self.editor.ready)
        if self.editor.failed:
            for control in (self.picker, self.manage, self.undo, self.redo, self.bottom_bar):
                control.setEnabled(False)
            self.save_button.setEnabled(False)
        self.export_action.setEnabled(self.editor.ready and not blank and self.invalid_setting is None)
        self.test_button.setEnabled(self.editor.ready and not self.errors)
        self.start_button.setEnabled(self.editor.ready and not self.errors)
        self.start_button.setToolTip(self.message.fullText() or tr('在执行窗口拖入要处理的 PDF。'))
        self.bottom_bar.setVisible(self._entry is None and not print_only(data) and data['output']['remember'])
        self.setWindowTitle(tr('我的工作流') + (' *' if self.dirty() else ''))

    def dirty(self):
        return self.original != self.editor.data

    def sync_editor(self, *, for_save=False):
        if not self.editor.flush():
            self.message.setFullText(tr('工作流配置无效。'))
            return False
        if for_save and self.invalid_setting is not None:
            self.message.setFullText(self.errors[self.invalid_setting])
            if self.editor.selected != self.invalid_setting:
                self.editor.select(self.invalid_setting)
            return False
        return True

    def profile_action(self, action, index):
        if getattr(self, '_task_dialog', None):
            return
        if action == 'testProfile':
            self.start(first_only=True, sample=index)
        else:
            self.choose_profile(action)

    def _show_entry(self, *, from_ocr=False):
        """Stage the file list and configuration without touching the current flow."""
        if self._entry is not None:
            return
        self._entry = []
        self._entry_files = list(self.paths)
        self._entry_index = self.editor.sample
        self._entry_config = ''
        self._entry_saved = ''
        current = _read_step(self.editor.data) if from_ocr else None
        self._entry_source = workflow.split_settings(self.editor.data if current else workflow.template())
        self._entry_rotate = (current['rotate'] if current else
                              self._window_settings.value('split/autoRotate', True, type=bool))
        self._entry_beside = bool(current and self.editor.data['output'].get('beside'))
        self._entry_folders = not from_ocr
        self.save_shortcut.setEnabled(False)
        self.top_bar.hide()
        self.bottom_bar.hide()
        last = self._window_settings.value('split/profile', '', type=str)
        self._update_entry((current or {}).get('profile') or last or
                           (_read_step(self.editor.data) or {}).get('profile', ''), first=True)

    def _update_entry(self, name=None, *, first=False):
        patterns, index = [], -1
        self._entry_binding = None
        name = self._entry_config if name is None else name
        try:
            self._entry = saved_configs()
            if first and len(self._entry) == 1 and not any(p.name == name for p in self._entry):
                name = self._entry[0].name
            for i, path in enumerate(self._entry):
                if path.name == name:
                    reader = workflow.new_step('read')
                    profiles = library.bind(reader, path)
                    self._entry_binding = reader
                    patterns = [dict(name=p.name, pattern=p.template, keywords=p.keywords) for p in profiles]
                    index = i
                    break
        except (ValueError, OSError) as exc:
            if not first:
                QMessageBox.warning(self, tr('命名配置'), str(exc))
        self._entry_config = name if index >= 0 else ''
        self.editor.show_entry(dict(
            names=[p.stem for p in self._entry], selected=index, patterns=patterns,
            samples=[Path(p).name for p in self._entry_files],
            source=dict(self._entry_source), rotate=self._entry_rotate, folder=self._entry_folders, beside=self._entry_beside,
            portable=portable_root() is not None, resume=bool(self.source or self.dirty())
        ))

    def _hide_entry(self):
        if self._entry is None:
            return
        self._entry = None
        self._entry_binding = None
        self._entry_files = []
        self.save_shortcut.setEnabled(True)
        self.top_bar.setVisible(bool(self.editor.data['steps'] or self.source or self.dirty()
                                     or self.editor.data['output'].get('action','save') != 'save'))
        self.bottom_bar.setVisible(not print_only(self.editor.data) and self.editor.data['output']['remember'])
        self.editor.show_entry(None)

    def _entry_options(self, options):
        # The page may change grouping and output policy, never a file, profile or path.
        if not isinstance(options, dict):
            return False
        mode, count, pages = (options.get(k) for k in ('mode', 'n', 'range'))
        rotate, folder = options.get('rotate'), options.get('folder')
        beside = options.get('beside', False)
        if (mode not in ('file', 'page', 'count', 'range') or type(count) is not int or
                not 0 <= count <= 1_000_000 or not isinstance(pages, str) or len(pages) > 4096 or
                type(rotate) is not bool or type(folder) is not bool or type(beside) is not bool
                or (beside and folder)):
            return False
        self._entry_source = dict(mode=mode, n=count, range=pages)
        self._entry_rotate, self._entry_folders, self._entry_beside = rotate, folder, beside
        self.editor.entry.update(source=dict(self._entry_source), rotate=rotate, folder=folder, beside=beside)
        return True

    def _entry_action(self, action, index=-1, options=None):
        if getattr(self, '_task_dialog', None) or self._entry_busy:
            return
        if action == 'start':
            if self.sync_editor():
                self._show_entry()
            return
        if self._entry is None:
            return
        if action == 'done' and self._entry_saved:
            if self.source or self.dirty():
                self._hide_entry()
            else:
                self.accept()
            return
        if action == 'exit':
            self._hide_entry()
            return
        if self._entry_saved or (options is not None and not self._entry_options(options)):
            return
        if action == 'settings':
            return
        self._entry_busy = True
        try:
            if action in ('archive', 'pin'):
                if self._entry_binding:
                    self._archive_entry(pin=action == 'pin')
                return
            if action == 'pick' and 0 <= index < len(self._entry):
                self._update_entry(self._entry[index].name)
                return
            if action in ('import', 'installed'):
                folder = ''
                if action == 'installed' and portable_root() is not None:
                    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
                    folder = str(Path(base) / APP_SLUG / 'naming')
                path, _ = QFileDialog.getOpenFileName(self, tr('选择配置…'), folder, tr('命名配置') + ' (*.json)')
                if path:
                    self._update_entry(Path(import_config(path)).name)
                return
            if action == 'clear':
                self._entry_files, self._entry_index = [], 0
            elif action in ('preview', 'choose', 'create'):
                if action == 'choose' or not self._entry_files:
                    from app.workflownaming import sample_files
                    paths = sample_files(self)
                    if not paths:
                        return
                    self._entry_files, self._entry_index = paths, 0
                if self._entry_config or action == 'create':
                    if self._preview_entry(action == 'create'):
                        return
            if self._entry is not None:
                self._update_entry()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, tr('命名配置'), str(exc))
        finally:
            self._entry_busy = False

    def _entry_plan(self):
        """Both the home shortcut and the advanced editor use the same draft."""
        reader = deepcopy(self._entry_binding)
        profiles = library.load_profiles(reader)
        reader['rotate'] = self._entry_rotate
        name = Path(reader['profile']).stem
        data = workflow.profile_workflow(reader, profiles, self._entry_source, name)
        if self._entry_beside:
            data['output']['beside'] = True
        elif self._entry_folders:
            data['steps'][-1] = dict(workflow.new_step('classify'), branches=[])
            workflow.prepare_archive(data, profiles)
        errors = workflow.validate(data, profiles)
        if errors:
            raise ValueError(next(iter(errors.values())))
        return data, profiles

    def _archive_entry(self, *, pin=False):
        data, profiles = self._entry_plan()
        if pin:
            self._pin_entry(data)
            return
        if not self.discard():
            return
        paths, sample = self._entry_files, self._entry_index
        self.load_draft(data, profiles, generated=True)
        self.set_paths(paths, sample=sample)

    def _pin_entry(self, data):
        """Save as a new shortcut without replacing an open or unsaved workflow."""
        used = {label.strip().casefold() for _, label in library.labels()}
        proposed = data['name']
        index = 2
        while proposed.casefold() in used:
            proposed = f"{data['name']} ({index})"
            index += 1
        name, ok = QInputDialog.getText(self, tr('保存到首页'), tr('首页按钮叫什么？'), text=proposed)
        if not ok or not name.strip():
            return
        data['name'] = name.strip()
        library.load_profiles(_read_step(data))  # the name dialog can outlive a rule change
        path, _ = library.save(data)
        self._entry_saved = data['name']
        self._window_settings.setValue('workflow/last', path.name)
        if hasattr(self.host, 'refresh_workflows'):
            self.host.refresh_workflows()
        self.refresh_templates()
        if self.key == 'profile-draft':
            self.picker.addItem(self.editor.data['name'], self.key)
        self.picker.setCurrentIndex(self.picker.findData(self.key))
        self.editor.show_entry(dict(saved=self._entry_saved, resume=bool(self.source or self.dirty())))

    def _preview_entry(self, create):
        picker = _ProfileDialog(self, workflow.new_step('read'), new=True)
        try:
            picker.starter = picker.inline = True
            picker.source = dict(self._entry_source)
            picker.auto_rotate.setChecked(self._entry_rotate)
            if not create:
                picker.set_path(str(config_directory() / self._entry_config))
                if not picker.profiles:
                    return
            if picker._preview(self._entry_files, self._entry_index):
                self._entry_source = dict(picker.source)
                self._entry_rotate = picker.auto_rotate.isChecked()
                self._entry_files, self._entry_index = picker.paths, picker.sample
                self._update_entry(Path(picker.config).name)
                if picker.use_now and self._entry_binding:
                    self._archive_entry()
                    if self._entry is None and not self.errors:
                        self.start()
                return True
        finally:
            picker.deleteLater()

    def _receive_pdfs(self, paths):
        if self._entry_busy or getattr(self, '_task_dialog', None) or not self.isEnabled():
            return
        if self._entry is None:
            self.set_paths(self.paths + paths)
            return
        if self._entry_saved:
            return
        # A drop on the start screen selects a new batch. A drop inside the
        # studio changes its temporary sample without losing unsaved fields.
        self._entry_files = list({_key(p): p for p in paths}.values())
        self._entry_index = 0
        self._entry_action('preview' if self._entry else 'create')

    def start_from_profile(self):
        """Create a draft only after preview is accepted. Never replace a saved template."""
        if getattr(self, '_task_dialog', None) or not self.sync_editor():
            return
        picker = _ProfileDialog(self, _read_step(self.editor.data), starter=True)
        try:
            if picker.exec():
                self._apply_profile_draft(picker)
        finally:
            picker.deleteLater()

    def _apply_profile_draft(self, picker):
        try:
            read = workflow.new_step('read')
            profiles = library.bind(read, picker.config)
            read['rotate'] = picker.auto_rotate.isChecked()
            name = tr('识别命名并拆分') + ' · ' + Path(picker.config).stem
            data = workflow.profile_workflow(read, profiles, picker.source, name)
            if not self.discard():
                return
            self.load_draft(data, profiles, preview=True)
            self.set_paths(picker.paths, sample=picker.sample)
            if not self.errors:
                self.message.setFullText(tr('已应用配置，保存流程后可复用。'))
                if picker.use_now:
                    self.start()
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, tr('命名配置'), str(exc))

    def load_draft(self, data, profiles, *, preview=False, generated=False):
        self._hide_entry()
        self.source = self.expected = None
        self.key = 'profile-draft'
        self.refresh_templates()
        self.picker.addItem(data['name'], self.key)
        self.picker.setCurrentIndex(self.picker.count()-1)
        self.original = None if preview or generated else deepcopy(data)
        self.root.setText(data['output']['root'])
        self.editor.set_data(data, profiles, processing=preview)
        self._binding = None
        self.changed()

    def choose_profile(self, action='chooseProfile'):
        if not self.sync_editor():
            return
        step = _read_step(self.editor.data)
        if not step:
            self.editor.select('input')
            return
        try:
            dialog = _ProfileDialog(self, step, new=action == 'newProfile')
            try:
                if action == 'chooseProfile':
                    if not dialog.exec():
                        return
                elif not dialog.edit_rules():
                    return
                replacement = deepcopy(step)
                profiles = library.bind(replacement, dialog.config)
                replacement['rotate'] = dialog.auto_rotate.isChecked()
                paths, sample = dialog.paths, dialog.sample
            finally:
                dialog.deleteLater()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, tr('命名配置'), str(exc))
            return
        self._hide_entry()
        changed = step != replacement
        self.editor.checkpoint()
        self.set_paths(paths, sample=sample)
        if replacement['digest'] != step['digest'] and action != 'editProfile':
            replacement['mapping'] = {}
        workflow.map_profile_fields(replacement, profiles)
        step.update(replacement)
        workflow.prepare_archive(self.editor.data, profiles)
        self.editor.selected = step['id']
        self._profiles(force=True)
        self.changed()
        if not self.errors and changed:
            self.message.setFullText(tr('已应用配置，保存流程后可复用。'))

    def save(self, *, copy=False, rename=False):
        if not self.sync_editor(for_save=True):
            return False
        return self._save_snapshot(copy=copy, rename=rename)

    def _save_snapshot(self, *, copy, rename=False):
        if self.editor.failed and (not copy or self.invalid_setting is not None):
            return False
        if (not self.editor.data['steps'] and self.editor.data['output']['action'] == 'save'
                and not self.source and not self.dirty()):
            return False
        data = deepcopy(self.editor.data)
        update = self.source and not copy
        if not update or rename:
            default = data['name'] + (tr('_副本') if copy else '')
            if self.key == 'empty' and data['output']['action'] != 'save' and not copy:
                default = tr('批量打印') if print_only(data) else tr('保存并打印')
            if self.key in workflow.ready_templates() and not copy:
                from app.workflowtemplates import available_name
                limit = next((s['limit_bytes'] for s in effective_steps(data)
                              if s['kind'] == 'compress' and s.get('profile_mode','target') == 'target'), None)
                if limit:
                    default += f" ({limit / 1_000_000:g} " + tr('MB') + ')'
                    try:
                        default = available_name(default)
                    except (OSError, ValueError) as exc:
                        QMessageBox.warning(self, self.windowTitle(), str(exc))
                        return False
            name, ok = QInputDialog.getText(self, tr('保存流程'), tr('流程名称'), text=default)
            if not ok or not name.strip():
                return False
            data['name'] = name.strip()
        data['output']['root'] = self.root.text() if data['output']['remember'] else ''
        try:
            path, self.expected = library.save(data, self.source if update else None,
                                               self.expected if update else None)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))
            return False
        self.source, self.key = path, path.name
        self.editor.data.update(name=data['name'])
        self.editor.data['output']['root'] = data['output']['root']
        self.original = deepcopy(self.editor.data)
        self._window_settings.setValue('workflow/last', self.key)
        if hasattr(self.host, 'refresh_workflows'):
            self.host.refresh_workflows()
        self.refresh_templates()
        self.picker.setCurrentIndex(self.picker.findData(self.key))
        self.changed()
        if not self.errors:
            self.message.setFullText(tr('已保存到首页，拖入 PDF 即可执行。')
                                     if library.on_home(self._window_settings, path) else tr('已保存'))
        return True

    def delete_template(self):
        if self.source and QMessageBox.question(
                self, tr('删除'), tr('删除当前工作流？原文件和命名配置会保留。'),
                defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            try:
                library.delete(self.source, self.expected)
                library.clear_home_preference(self._window_settings, self.source)
                if hasattr(self.host, 'refresh_workflows'):
                    self.host.refresh_workflows()
            except (ValueError, OSError) as exc:
                QMessageBox.warning(self, tr('删除'), str(exc))
                return
            self.refresh_templates()
            self.load('empty')

    def discard(self):
        if self.editor.failed:
            if not self.dirty():
                return True
            box = QMessageBox(QMessageBox.Icon.Warning, tr('保存流程'),
                              tr('编辑器已停止。只能将已同步的步骤另存为新流程，原流程会保留。'),
                              parent=self)
            keep = box.addButton(tr('另存为…'), QMessageBox.ButtonRole.AcceptRole)
            keep.setEnabled(self.invalid_setting is None)
            discard = box.addButton(QMessageBox.StandardButton.Discard)
            box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
            box.exec()
            if box.clickedButton() is keep:
                return self._save_snapshot(copy=True)
            return box.clickedButton() is discard
        if not self.sync_editor():
            return False
        if not self.dirty():
            return True
        choice = QMessageBox.question(self, tr('保存流程'), tr('保存对工作流的修改？'),
                                      QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard |
                                      QMessageBox.StandardButton.Cancel)
        return choice == QMessageBox.StandardButton.Discard or choice == QMessageBox.StandardButton.Save and self.save()

    def reject(self):
        if not getattr(self, '_task_dialog', None) and self.discard():
            super().reject()

    def done(self, result):
        self.editor.shutdown()
        super().done(result)

    def set_paths(self, paths, *, sample=None):
        selected = paths[sample] if sample is not None and paths else (
            self.paths[self.editor.sample] if self.paths else None)
        seen = set()
        self.paths = []
        for path in paths:
            key = _key(path)
            if key not in seen:
                self.paths.append(str(path))
                seen.add(key)
        previous = self.paths.index(selected) if selected in self.paths else 0
        self.editor.set_files([Path(p).name for p in self.paths], previous)
        if len(paths) > len(seen):
            self.message.setFullText(tr('重复的文件已忽略。'))

    def add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, tr('选择文件…'), '', 'PDF (*.pdf)')
        if files:
            self.set_paths(self.paths + files)

    def manage_files(self):
        dialog = _Files(self)
        if dialog.exec():
            self.set_paths(dialog.paths())
        dialog.deleteLater()

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if urls and all(u.isLocalFile() and u.toLocalFile().lower().endswith('.pdf') for u in urls):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if urls and all(u.isLocalFile() and u.toLocalFile().lower().endswith('.pdf') for u in urls):
            paths = [u.toLocalFile() for u in urls]
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.editor.filesDropped.emit(paths)

    def choose_folder(self):
        root = QFileDialog.getExistingDirectory(self, tr('输出文件夹'), self.root.text())
        if root:
            self.root.setText(root)
            if self.editor.data['output']['remember']:
                self.editor.data['output']['root'] = root
                self.changed()

    def sources_saved(self, paths=None):
        return sources_saved(self, self.paths if paths is None else paths)

    def start(self, *, first_only=False, sample=None, sheets=False):
        from app.workflowreview import WorkflowResults
        if getattr(self, '_task_dialog', None) or not self.sync_editor():
            return
        self._profiles(force=True)
        self.changed()
        if self.errors:
            self.editor.select(next(iter(self.errors)))
            return
        data = deepcopy(self.editor.data)
        data['output']['root'] = self.root.text() if data['output']['remember'] else ''
        if sheets and (not first_only or data['output']['action'] == 'save'):
            return
        if not first_only:
            # Pass the definition only. Test files are never a batch.
            from app.workflowrun import WorkflowRunner
            runner = WorkflowRunner(self.host, parent=self, workflow_data=data)
            try:
                runner.exec()
            finally:
                runner.deleteLater()
            return
        if not self.paths:
            self.add_files()
            sample = self.editor.sample
        sample = self.editor.sample if sample is None else sample
        paths = list(self.paths) if sheets else self.paths[sample:sample+1]
        if not paths or not self.sources_saved(paths):
            return
        if not sheets:
            data['steps'] = [s for s in data['steps'] if s['kind'] != 'dedup']
        data['output']['review_all'] = False
        batch = WorkflowBatch()
        try:
            def read(progress, cancel):
                return batch.prepare(paths, data, self.profiles, progress, cancel,
                                     first_only=not sheets, preview_only=True)
            title = FileProgress(tr('整批打印预览') if sheets else tr('预览一份'), Path(paths[0]).name)
            run_operation(self, title, read, cancellable=True, show_delay_ms=0)
            skipped = set()
            while True:
                locked = next((r for r in batch.records if r.get('need_password') and r['path'] not in skipped), None)
                if not locked:
                    break
                password, ok = _password(self, locked['path'])
                if not ok:
                    skipped.add(locked['path'])
                    continue
                run_operation(self, tr('加密 PDF'),
                              lambda cb, stop: batch.unlock(locked['id'], password, cb, stop), cancellable=True)
            if not batch.records:
                return
            if sheets:
                from app.workflowprint import preview_sheets
                preview_sheets(self, batch, data, self.profiles)
                return
            if not batch.records[0]['error']:
                trial = run_operation(self, tr('预览一份'),
                                      lambda report, cancel: _preview(batch, data, self.profiles, report, cancel),
                                      cancellable=True)
                self.editor.post(dict(event='trial', revision=self.editor.revision, sample=sample, **trial))
                return
            results = WorkflowResults(self, batch, data, self.profiles, first_only=True)
            try:
                results.exec()
            finally:
                results.deleteLater()
        except OperationCancelled as exc:
            self.message.setFullText(str(exc) or tr('已取消'))
        except (OSError, PdfError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, self.windowTitle(), str(exc))
        finally:
            batch.close()
