"""Task categories retain the real shared actions and independent entry points."""
import pytest
import sys
from dataclasses import replace
import pymupdf as p
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QKeySequence
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QToolButton
from app.pdfio import PdfError, WriteResult
from app.ui import MainWindow


def all_commands(window):
    commands={}
    def walk(menu,path):
        for action in menu.actions():
            if action.isSeparator() or action is window.reading_fallback_notice:
                continue
            assert '…' not in action.text() and '...' not in action.text(),action.text()
            chain=(*path,action.text())
            if action.menu():walk(action.menu(),chain)
            else:
                assert chain not in commands,'Duplicate command path: '+str(chain)
                commands[chain]=action
    walk(window._menubar,())
    walk(window.help_menu, ('帮助',))
    walk(window.reading_orb.settings_menu, ('阅读悬浮球',))
    return commands


# Complete user-facing command contract, including nested reading options. This
# list was checked against the pre-migration runtime menu, not just toolbar IDs.
EXPECTED={
    ('文件',):['打开 PDF / OFD / 图片','新建窗口','保存','另存为','关闭当前文件','打印','批量打印','最近阅读记录','应用设置','退出'],
    ('编辑',):['撤销','重做','复制页面','粘贴为页面','全选','全文搜索','审阅与文字修正','框选翻译','区域摘录'],
    ('编辑','框选图片'):['框选并复制图片','预览／另存为 PNG'],
    ('页面',):['插入页面','合并文件','合并已打开文件','交叉合并两个 PDF','提取页面','拆分文件','分割页面',
             '批量裁剪','调整页面大小','页码处理','向左旋转 90°','向右旋转 90°','删除页面'],
    ('工具',):['扫描件增强','扫描纠偏','去除彩色笔迹','文字识别（OCR）','识别命名并拆分','水印','盖章','两份 PDF 对比（实验）','压缩 PDF','签名与保护信息'],
    ('工具','安全与副本'):['加密另存','解密另存','制作可编辑副本'],
    ('转换',):['Word 转 PDF','图片转 PDF','Markdown 转 PDF','PDF 转 Word','PDF 转 Excel','PDF 转 TXT','PDF 转图片','PDF 转图片版','压缩图片'],
    ('视图',):['阅读模式','整理页面','阅读配色','恢复文档原色','页面栏','大纲书签','附件','工具面板','翻译面板','侧栏自动隐藏',
             '全屏阅读','无边框模式','显示阅读悬浮球','划词时显示快捷浮条','恢复界面布局'],
    ('视图','阅读布局与适配'):['手形拖动','选择文字','单页连续','双页对开','四页预览（2×2）','适合页面','适合宽度','手动缩放','放大','缩小','将当前视图设为默认'],
    ('视图','界面主题'):['石墨','原版绿（默认）','远山','赤陶','夜航（深色）'],
    ('阅读悬浮球',):['手形拖动','选择文字','单页连续','双页对开','四页预览（2×2）','适合页面','适合宽度','手动缩放','将当前视图设为默认',
                  '阅读配色','恢复文档原色','全屏阅读','无边框模式','侧栏自动隐藏','本次运行隐藏悬浮球'],
    ('帮助',):['操作指南','功能全览','贡献者致谢','支持作者','关于纸序 PDF'],
}


@pytest.mark.parametrize('portable',[False,True])
def test_complete_menu_contract_has_no_missing_or_unexpected_commands(qapp,tmp_path,monkeypatch,portable):
    import app.ui as ui
    monkeypatch.setattr(ui,'portable_root',lambda:tmp_path if portable else None)
    window=MainWindow()
    try:
        expected={(*parent,label) for parent,labels in EXPECTED.items() for label in labels}
        actual=all_commands(window)
        assert set(actual)==expected,{'missing':expected-set(actual),'unexpected':set(actual)-expected}
    finally:
        window.close();qapp.processEvents()


@pytest.mark.parametrize('signature',['none','present','unknown'])
def test_dynamic_copy_menu_option_survives_refresh(qapp,tmp_path,monkeypatch,signature):
    path=tmp_path/'generated-state.pdf'
    with p.open() as doc:
        doc.new_page().insert_text((30,60),'Generated menu state')
        doc.new_page()
        doc.save(path)
    window=MainWindow()
    try:
        pages=window.store.load(str(path));window.ws.open_replace(pages,str(path))
        source=window.store._source(pages[0].source_id)
        source.safety=replace(source.safety,signature=signature)
        window.refresh();window._sync_controls()
        label='制作影像副本' if signature=='unknown' else '制作可编辑副本'
        assert window.editable_action.text()==label
        assert all_commands(window)[('工具','安全与副本',label)] is window.editable_action
        assert window.editable_action.isEnabled()==(signature!='none')
        page_editing_allowed = signature != 'unknown'
        assert window.delete_action.isEnabled() == page_editing_allowed
        assert window.whiten_action.isEnabled() == page_editing_allowed
        if signature=='unknown':
            called=[]
            monkeypatch.setattr(window,'rasterize_document',lambda **kwargs:called.append(kwargs))
            window.editable_action.trigger()
            assert called==[{'recovery':True}]
    finally:
        window.ws.reset();window.close();qapp.processEvents()


def test_existing_shortcuts_survive_nested_menu_relocation(qapp):
    window=MainWindow()
    try:
        for name,key in (('open_action','Open'),('save_action','Save'),('save_as_action','SaveAs'),
                         ('print_action','Print'),
                         ('undo_action','Undo'),('redo_action','Redo'),('find_action','Find')):
            standard=getattr(QKeySequence.StandardKey,key)
            assert getattr(window,name).shortcut()==QKeySequence(standard),name
        commands=all_commands(window)
        expected={('文件','关闭当前文件'):'Ctrl+W',
                  ('编辑','全选'):'Ctrl+A',('编辑','粘贴为页面'):'Ctrl+V',
                  ('编辑','框选图片','预览／另存为 PNG'):'Ctrl+Shift+C',
                  ('视图','页面栏'):'F8',('视图','工具面板'):'F9',
                  ('视图','阅读布局与适配','单页连续'):'Ctrl+1',
                  ('视图','阅读布局与适配','双页对开'):'Ctrl+2',
                  ('视图','阅读布局与适配','四页预览（2×2）'):'Ctrl+4'}
        for path,key in expected.items():assert commands[path].shortcut()==QKeySequence(key)
        assert window.fit_view_action.shortcut() == QKeySequence('Ctrl+0')
        assert commands['视图','阅读布局与适配','适合宽度'] is not window.fit_view_action
    finally:
        window.close();qapp.processEvents()


@pytest.fixture
def arranged_pages(qapp, tmp_path):
    path = tmp_path / 'context-pages.pdf'
    with p.open() as doc:
        for n in range(1, 5):
            doc.new_page().insert_text((30, 60), f'Page {n}')
        doc.save(path)
    window = MainWindow()
    try:
        window.ws.open_replace(window.store.load(str(path)), str(path))
        window.resize(1180, 800)
        window.show()
        window.set_work_mode(1)
        window.refresh()
        qapp.processEvents()
        view = window.arrange_view

        def center(row):
            return view.visualRect(window.model.index(row)).center()

        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=center(1))
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, center(3))
        bar = window.arrange_preview.selection_bar
        assert bar.isVisible()
        yield window, {button.accessibleName(): button for button in bar.findChildren(QToolButton)}
    finally:
        window.ws.reset()
        window.close()
        qapp.processEvents()


def test_extract_and_delete_cannot_remove_the_last_page(arranged_pages, monkeypatch):
    window, buttons = arranged_pages
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *_: pytest.fail('should not ask for a file'))
    window.select_all_pages()
    assert window.arrange_preview.selection_bar.isVisible()
    assert buttons['提取所选页'].isEnabled()
    assert not buttons['删除页面'].isEnabled()
    assert not buttons['提取并删除页面'].isEnabled()
    window.extract_and_delete_selected()
    assert len(window.ws.pages) == 4 and not window.ws.dirty


def test_arrange_context_menu_retains_preview_copy_and_positioned_paste(arranged_pages, monkeypatch):
    window, _ = arranged_pages
    view = window.arrange_view
    menu = {}

    def capture(popup, *_):
        menu.update((a.text(), a) for a in popup.actions() if not a.isSeparator())

    monkeypatch.setattr(QMenu, 'exec', capture)
    point = view.visualRect(window.model.index(1)).center()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=point)
    view.customContextMenuRequested.emit(point)
    assert window.ws.target_indices() == [1, 3]
    assert all('…' not in text and '...' not in text for text in menu)
    assert '放大预览（Esc 关闭）' in menu
    assert menu['复制页面'] is window.copy_pages_action
    assert any('在第 4 页后粘贴为页面' in text for text in menu)
    assert len(menu) == 3
    assert not window.arrange_preview.selection_bar.isVisible()


def test_arrange_bar_follows_clicked_page_and_dismisses_on_whitespace(arranged_pages, qapp):
    window, buttons = arranged_pages
    view = window.arrange_view
    bar = window.arrange_preview.selection_bar
    assert list(buttons) == ['向左旋转 90°', '向右旋转 90°', '提取所选页', '提取并删除页面', '删除页面']
    for name, button in buttons.items():
        assert not button.text() and not button.icon().isNull()
        assert button.toolTip().startswith(name)
    assert len({(b.y(), b.width(), b.height()) for b in buttons.values()}) == 1
    window.resize(980, 680)
    for zoom in (1, 2.5, 5, 1):
        window._set_arrange_zoom(zoom)
        QTest.qWait(50)
        rect = view.visualRect(window.model.index(3))
        assert bar.isVisible() and view.viewport().rect().contains(bar.geometry())
        assert bar.geometry().bottom() == rect.bottom()
        assert bar.x() <= rect.center().x() < bar.x() + bar.width()
    blank = QPoint(view.visualRect(window.model.index(0)).center().x(), bar.geometry().center().y())
    assert not view.indexAt(blank).isValid()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=blank)
    qapp.processEvents()
    assert not bar.isVisible() and not window.ws.target_indices()


@pytest.mark.parametrize('first', [2, 3])
def test_arrange_bar_follows_box_selection(arranged_pages, qapp, first):
    window, buttons = arranged_pages
    view = window.arrange_view
    bar = window.arrange_preview.selection_bar
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(window.model.index(3)).center())
    start = view.visualRect(window.model.index(3)).topRight() + QPoint(6, -6)
    end = view.visualRect(window.model.index(first)).center()
    assert not view.indexAt(start).isValid()
    QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view.viewport(), end)
    qapp.processEvents()
    assert bar.isVisible()
    QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    qapp.processEvents()
    assert window.ws.target_indices() == list(range(first, 4))
    assert bar.isVisible() and view.viewport().rect().contains(bar.geometry())
    assert bar.geometry().contains(end.x(), bar.geometry().center().y())
    QTest.mouseClick(buttons['向右旋转 90°'], Qt.MouseButton.LeftButton)
    assert [page.rotation for page in window.ws.pages] == [0] * first + [90] * (4 - first)


def test_arrange_bar_appears_on_select_all_without_a_prior_selection(arranged_pages, qapp):
    window, _ = arranged_pages
    view = window.arrange_view
    bar = window.arrange_preview.selection_bar
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(4, 4))
    assert not bar.isVisible() and not window.ws.selected
    QTest.keyClick(view, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    qapp.processEvents()
    assert window.ws.select_all
    assert bar.isVisible() and view.viewport().rect().contains(bar.geometry())


def test_arrange_bar_rotates_selection_and_deletes_clicked_page(arranged_pages, qapp):
    window, buttons = arranged_pages
    QTest.mouseClick(buttons['向右旋转 90°'], Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert [page.rotation for page in window.ws.pages] == [0, 90, 0, 90]
    assert buttons['向左旋转 90°'].isVisible()
    QTest.mouseClick(buttons['向左旋转 90°'], Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert [page.rotation for page in window.ws.pages] == [0] * 4
    view = window.arrange_view
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(window.model.index(2)).center())
    assert window.ws.target_indices() == [2] and buttons['删除页面'].isVisible()
    QTest.mouseClick(buttons['删除页面'], Qt.MouseButton.LeftButton)
    assert [page.source_page for page in window.ws.pages] == [0, 1, 3]
    QTest.qWait(50)
    assert not buttons['删除页面'].isVisible()
    window.ws.undo_stack.undo()
    assert len(window.ws.pages) == 4


def test_arrange_bar_respects_page_permissions(arranged_pages):
    window, buttons = arranged_pages
    source = window.store._source(window.ws.pages[0].source_id)
    source.safety = replace(source.safety, owner_authenticated=False, permissions=p.PDF_PERM_MODIFY)
    window._sync_controls()
    assert buttons['删除页面'].isEnabled()
    assert not buttons['提取所选页'].isEnabled() and not buttons['提取并删除页面'].isEnabled()
    source.safety = replace(source.safety, signature='unknown')
    window._sync_controls()
    assert not any(button.isEnabled() for button in buttons.values())


@pytest.mark.parametrize('command', ['提取所选页', '提取并删除页面'])
def test_arrange_bar_extracts_only_selected_pages(arranged_pages, tmp_path, monkeypatch, command):
    window, buttons = arranged_pages
    output = tmp_path / 'selected.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: (str(output), ''))
    QTest.mouseClick(buttons[command], Qt.MouseButton.LeftButton)
    with p.open(output) as doc:
        assert [page.get_text().strip() for page in doc] == ['Page 2', 'Page 4']
    with p.open(window.ws.path) as original:
        assert len(original) == 4
    if command == '提取并删除页面':
        assert [page.source_page for page in window.ws.pages] == [0, 2]
        assert window.ws.dirty
        window.ws.undo_stack.undo()
    assert not window.ws.dirty and len(window.ws.pages) == 4
    assert output.is_file()


@pytest.mark.parametrize('case', ['cancel', 'source', 'cancel_write', 'failed', 'selection', 'document'])
def test_extract_and_delete_preserves_pages_on_interruption(arranged_pages, tmp_path, monkeypatch, case):
    window, buttons = arranged_pages
    ws = window.ws
    target = {'cancel': '', 'source': ws.path}.get(case, str(tmp_path / 'output.pdf'))
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *args: (target, ''))
    notices = []
    for kind in ('warning', 'information'):
        monkeypatch.setattr(QMessageBox, kind, lambda parent, title, message: notices.append(message))

    def write(pages, path, title):
        assert case not in ('cancel', 'source')
        if case == 'failed':
            raise PdfError('Write failed')
        if case == 'cancel_write':
            return None
        if case == 'selection':
            ws.select_index(0)
        if case == 'document':
            ws.rotate(90)
        return WriteResult(path)

    monkeypatch.setattr(window, '_write_pdf', write)
    QTest.mouseClick(buttons['提取并删除页面'], Qt.MouseButton.LeftButton)
    assert len(ws.pages) == 4
    assert ws.undo_stack.count() == (1 if case == 'document' else 0)
    assert bool(notices) == (case not in ('cancel', 'cancel_write'))


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def test_top_level_task_menus_share_actions_with_existing_tools(qapp):
    window=MainWindow()
    try:
        root=window._menubar.actions()
        assert [action.text() for action in root]==['文件','编辑','页面','工具','转换','视图']
        menus={action.text():action.menu() for action in root if action.menu()}
        assert window.help_button.menu() is window.help_menu
        assert [a for a in window.help_menu.actions() if not a.isSeparator()] == [
            window.quick_start_action, window.feature_overview_action, window.contribution_action,
            window.support_action, window.about_action]
        assert window.copy_pages_action in menus['编辑'].actions()
        assert window.paste_pages_action in menus['编辑'].actions()
        assert window.insert_action in menus['页面'].actions()
        assert window.delete_action in menus['页面'].actions()
        assert window.page_numbers_action in menus['页面'].actions()
        assert window.whiten_action.text()=='扫描件增强'
        assert window.ocr_action in menus['工具'].actions()
        assert window.compress_action in menus['工具'].actions()
        assert window.image_compress_action in menus['转换'].actions()
        assert window.image_compress_action.isEnabled() and not window.compress_action.isEnabled()
        assert window.settings_action in menus['文件'].actions()
        assert window.new_window_action in menus['文件'].actions()
        window._ensure_arrange()
        assert window.arrange_size_button.defaultAction() is window.page_size_action
        assert window.seam_stamp_action.text() == '盖章'
        assert '盖章' not in [button.text() for button in window.findChildren(type(window.arrange_size_button))]
    finally:
        window.ws.reset();window.store.close_all();window.close();qapp.processEvents()


def test_support_uses_one_action_from_home_help_and_search(qapp, monkeypatch):
    from PyQt6.QtWidgets import QPushButton
    from app import aboutui
    from app.i18n import tr

    opened = []
    monkeypatch.setattr(aboutui, 'show_support', opened.append)
    window = MainWindow(resume_last=False)
    try:
        window.show()
        qapp.processEvents()
        action = window._shortcut_actions['app.support']
        assert action in window.help_menu.actions()
        link = next(b for b in window.preview_empty.findChildren(QPushButton)
                    if b.property('homeLink') and b.accessibleName() == action.text())
        link.click()
        action.trigger()
        window.show_command_search()
        search = window.command_search
        for phrase in (tr('支持作者'), '赞赏', '鸣谢'):
            search.query.setText(phrase)
            assert search.list.currentItem().data(Qt.ItemDataRole.UserRole) == 'app.support'
        search.run(search.list.currentItem())
        assert opened == [window] * 3
    finally:
        window.close()
        qapp.processEvents()


def test_feature_overview_opens_the_standalone_html(qapp, monkeypatch):
    from pathlib import Path
    from PyQt6.QtGui import QDesktopServices

    opened = []
    monkeypatch.setattr(QDesktopServices, 'openUrl', lambda url: opened.append(url) or True)
    window = MainWindow()
    try:
        window.feature_overview_action.trigger()
        assert len(opened) == 1 and opened[0].isLocalFile()
        target = Path(opened[0].toLocalFile())
        assert target == Path(__file__).resolve().parents[1] / 'docs' / 'features.html'
        assert target.is_file() and target.stat().st_size <= 250 * 1024
    finally:
        window.close()
        qapp.processEvents()
