"""在实际 EXE 内检查裁剪后仍可用的核心功能；只使用自行生成的数据。"""
from __future__ import annotations

import json
import sys
import tempfile
import traceback
from time import monotonic, sleep
from pathlib import Path


def check_ofd_mosaic(store, folder):
    import hashlib
    import zipfile
    import pymupdf
    from app.mosaic import mosaic_edit
    from app.pdfworker import write_pdf

    source = folder / 'generated.ofd'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('OFD.xml', '<OFD><DocBody><DocRoot>Doc/Document.xml</DocRoot></DocBody></OFD>')
        archive.writestr('Doc/Document.xml', '<Document><CommonData><MaxUnitID>4</MaxUnitID>'
            '<PageArea><PhysicalBox>0 0 100 100</PhysicalBox></PageArea><DocumentRes>Res.xml</DocumentRes>'
            '</CommonData><Pages><Page ID="2" BaseLoc="Page.xml"/></Pages></Document>')
        archive.writestr('Doc/Res.xml', '<Res BaseLoc="Res"><Fonts><Font ID="1" FontName="Generated">'
            '<FontFile>font.bin</FontFile></Font></Fonts></Res>')
        archive.writestr('Doc/Res/font.bin', pymupdf.Font('helv').buffer)
        archive.writestr('Doc/Page.xml', '<Page><Content><Layer ID="3">'
            '<TextObject ID="4" Boundary="10 10 80 20" Font="1" Size="4">'
            '<TextCode X="0" Y="5" DeltaX="3 3 3 3 3">SECRET</TextCode>'
            '</TextObject></Layer></Content></Page>')
    digest = hashlib.sha256(source.read_bytes()).digest()
    pages = store.load(str(source))
    assert len(pages) == 1 and not store.render_qimage(pages[0], 400).isNull()
    snapshot = store._source(pages[0].source_id).data
    with pymupdf.open(stream=snapshot) as doc:
        assert ''.join(doc[0].get_text().split()) == 'SECRET'
    target = folder / 'generated-mosaic.pdf'
    for style in ('pixelate', 'blur', 'solid'):
        edit = mosaic_edit((25, 25, 180, 70), style=style)
        write_pdf(store, [pages[0].edited(edit)], str(target))
        with pymupdf.open(target) as doc:
            assert not doc[0].get_text().strip() and doc[0].get_images()
    assert hashlib.sha256(source.read_bytes()).digest() == digest


def check_enhanced_scan_word(window, convert_menu, folder, image):
    """Exercise the real menu, progress dialog, CPU worker and DOCX writer."""
    from xml.etree import ElementTree
    from zipfile import ZipFile
    import pymupdf
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication, QMessageBox
    from app.i18n import tr
    from app.ocr.word_export import W

    source = folder / '混合扫描合成.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_image(page.rect, stream=image)
        page.insert_text((70, 770), 'Folio 8', fontsize=14)
        doc.save(source)
    original = source.read_bytes()
    window.ws.open_replace(window.store.load(str(source)), str(source))
    window.refresh()
    next(action for action in convert_menu.actions() if action.text() == tr('PDF 转 Word')).trigger()
    converter = window._word_windows[-1]
    messages = []

    def dismiss_result():
        popup = QApplication.activeModalWidget()
        if isinstance(popup, QMessageBox):
            messages.append(popup.detailedText())
            popup.accept()

    timer = QTimer()
    timer.timeout.connect(dismiss_result)
    timer.start(20)
    try:
        QApplication.processEvents()  # Load the current document into the converter.
        assert converter.table.rowCount() == 1 and converter.pdf_mode.currentData() == 'auto'
        converter.advanced.click()
        converter.pdf_mode.setCurrentIndex(converter.pdf_mode.findData('layout'))
        assert converter.enhance_scan.isVisible() and not converter.enhance_scan.isChecked()
        converter.enhance_scan.click()
        converter.start.click()
        assert messages and tr('已生成 Word（增强扫描版式）。请核对识别文字及关键表格。') in messages[-1], messages
    finally:
        timer.stop()
        converter.close()
    with ZipFile(source.with_suffix('.docx')) as archive:
        xml = ElementTree.fromstring(archive.read('word/document.xml'))
        text = ''.join(node.text or '' for node in xml.iter(f'{{{W}}}t'))
    assert '中文预算' in text and '12345.67' in text and text.count('Folio 8') == 1
    assert source.read_bytes() == original


def self_test(report_path: Path, ocr_runtime: Path | None = None) -> int:
    report = {"ok": False, "frozen": bool(getattr(sys, "frozen", False)), "checks": []}
    restore_storage = restore_ui = None
    try:
        import hashlib
        import openpyxl
        import pymupdf
        from PyQt6.QtCore import QCoreApplication, QEvent, QThreadPool
        from PyQt6.QtPrintSupport import QPrinter
        from PyQt6.QtWidgets import QApplication
        from app import APP_NAME
        from app.__main__ import _window_icon, startup_pdf_paths
        from app.icons import brand_icon
        from app.pdf2excel.converter import convert_pdf_to_excel
        from app.pdfio import NeedPassword
        from app.printing import PrintOptions, render_pages_to_printer
        from app.ui import MainWindow
        from app.windows_integration import application_identity, association_entries
        from app.runtime import portable_data
        report['edition'] = 'portable' if portable_data() else 'installed'
        report['portable_data'] = str(portable_data()) if portable_data() else None

        qapp = QApplication.instance() or QApplication([])
        qapp.setStyle("Fusion")
        report["platform"] = qapp.platformName()
        assert report["platform"] == "windows", "Windows platform plugin did not load"
        # Exercise pywin32's native timestamp conversion used by CredRead without
        # accessing the credential store. DOS date 33 is January 1, 1980.
        import pywintypes
        assert pywintypes.DosDateTimeToTime(33, 0).tzinfo is not None
        report["checks"].append("Windows credential timestamp conversion")
        assert hashlib.sha256(b"abc").hexdigest() == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        assert hashlib.md5(b"abc").hexdigest() == "900150983cd24fb0d6963f7d28e17f72"
        for size in (16, 24, 32, 48, 64, 128, 256):
            assert not _window_icon().pixmap(size, size).isNull()
            assert not brand_icon().pixmap(size, size).isNull()
        report["checks"].append("application PNG artwork and ICO at seven sizes")

        with tempfile.TemporaryDirectory(prefix="smoke-", dir=report_path.parent) as temp:
            folder = Path(temp)
            # Never read/write the user's storage or window preferences during a smoke test.
            from PyQt6.QtCore import QSettings
            from app import storage
            import app.ui as ui
            restore_storage, restore_ui = storage._settings, ui.QSettings
            preferences = lambda *args: QSettings(str(folder / 'preferences.ini'), QSettings.Format.IniFormat)
            storage._settings = ui.QSettings = preferences
            preferences().setValue('storage/cache', str(folder / 'cache'))
            if ocr_runtime:
                preferences().setValue('storage/ocr', str(ocr_runtime.resolve()))
            with storage.TemporaryWorkspace('images') as scratch:
                assert Path(scratch).parent == folder / 'cache'
                removed, skipped = storage.clean_storage('cache')
                assert removed == 0 and skipped
            assert not Path(scratch).exists()
            from app.storageui import StorageDialog, RuntimeInstallDialog
            from app.imagecompress import compress_image
            from app.imaging import images_to_pdf
            from PIL import Image
            sample_image = folder / '生成 图片.png'
            Image.new('RGBA', (320, 240), (40, 130, 90, 150)).save(sample_image, 'PNG', compress_level=0)
            image_result = compress_image(sample_image)
            assert image_result.path and image_result.after < image_result.before
            with Image.open(sample_image) as original, Image.open(image_result.path) as compressed:
                assert compressed.format == 'PNG' and original.tobytes() == compressed.tobytes()
            for target_format in ('JPEG', 'WEBP'):
                converted = compress_image(sample_image, output_format=target_format)
                with Image.open(converted.path) as compressed:
                    assert compressed.format == target_format and compressed.size == (320, 240)
                    if target_format == 'WEBP':
                        assert compressed.getpixel((0, 0))[3] == 150
            webp = folder / '生成 WebP.webp'
            Image.new('RGB', (320, 240), (40, 130, 90)).save(webp, 'WEBP', lossless=True)
            from app.imagequick import ImageQuickDialog
            from app.pdfio import PdfStore
            quick = ImageQuickDialog([str(sample_image)], 'compress')
            assert quick.format_choice.currentData() is None
            assert [quick.format_choice.itemData(index) for index in range(1, 4)] == ['JPEG', 'PNG', 'WEBP']
            quick.close()
            quick.deleteLater()
            image_store = PdfStore()
            try:
                images_to_pdf([str(webp)], str(folder / 'WebP.pdf'), image_store, lambda *args: None, lambda: False)
                with pymupdf.open(folder / 'WebP.pdf') as converted:
                    assert converted.page_count == 1 and converted[0].get_images()
            finally:
                image_store.close_all()
            report['checks'].append('default PNG compression, selected JPG and WebP output, alpha preservation, Qt WebP decoder and image quick dialog')
            locations = StorageDialog()
            installer = RuntimeInstallDialog(folder / 'local-package.zip')
            assert locations.paths['cache'].text() == str(folder / 'cache')
            assert installer.target.text() == locations.paths['ocr'].text()
            locations.close()
            installer.close()
            report['checks'].append('storage dialogs, selected cache path, active task protection and cleanup with isolated preferences')
            source = folder / "中文 表格.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=400, height=400)
                for x in (50, 150, 250):
                    page.draw_line((x, 50), (x, 150))
                for y in (50, 100, 150):
                    page.draw_line((50, y), (250, y))
                for r, row in enumerate((("Name", "Price"), ("ABC", "123"))):
                    for c, value in enumerate(row):
                        page.insert_text((55 + c * 100, 75 + r * 50), value)
                doc.new_page(width=400, height=300).insert_text((40, 60), "Second page")
                doc.save(source)
            assert startup_pdf_paths([sys.executable, str(source)]) == [str(source)]
            window = MainWindow()
            try:
                assert window.windowTitle() == "未命名"
                from PyQt6.QtGui import QDesktopServices
                open_url = QDesktopServices.openUrl
                opened = []
                try:
                    QDesktopServices.openUrl = staticmethod(lambda url: opened.append(url) or True)
                    window.feature_overview_action.trigger()
                finally:
                    QDesktopServices.openUrl = open_url
                assert len(opened) == 1 and opened[0].isLocalFile()
                overview = Path(opened[0].toLocalFile())
                assert overview.name == 'features.html' and overview.is_file()
                report['checks'].append("local feature overview launched from the Help menu")
                if ocr_runtime is None:
                    from native_window_check import check_native_window
                    report["native_resize"] = check_native_window(window, qapp)
                    report["checks"].append("real Windows edge hit testing and native sizing loop")
                else:
                    report["native_resize"] = "not_run_in_ocr_pipeline_check"
                pages = window.store.load(str(source))
                window.ws.open_replace(pages, str(source))
                window.refresh()
                qapp.processEvents()
                assert window.windowTitle() == source.name
                from app.contextmenus import ContextMenus, registration_plan
                from app.contextmenuui import ContextMenuDialog
                class EmptyRegistry:
                    def get(self, *args):
                        return None
                    def snapshot(self, *args):
                        return None
                menus = ContextMenus(sys.executable, registry=EmptyRegistry(), state_file=folder / 'menus.json')
                context_dialog = ContextMenuDialog(window, manager=menus)
                assert menus.status() == 'off' and context_dialog.actions['enable'].isEnabled()
                assert not context_dialog.actions['remove'].isEnabled()
                context_dialog.close()
                context_dialog.deleteLater()
                other = registration_plan(str(folder / 'other/ZhiXuPDF.exe'), portable=not menus.plan.portable)
                assert menus.plan.clsid != other.clsid and set(menus.plan.trees).isdisjoint(other.trees)
                convert_menu = next(action.menu() for action in window._menubar.actions() if action.text() == '转换')
                assert window.image_compress_action in convert_menu.actions()
                assert window.image_compress_action.text() == '压缩图片' and window.image_compress_action.isEnabled()
                report['checks'].append('edition-isolated menu IDs, default-off controls and in-app image compression entry')
                from app.pagetoolsui import PageSizeDialog
                from app.pagegeometry import geometry_edit, PT_PER_MM
                size_dialog = PageSizeDialog(window, None, [0])
                assert size_dialog.preset.currentData() == 'a4'
                target_size = size_dialog.target_size()
                assert target_size == (210 * PT_PER_MM, 297 * PT_PER_MM)
                size_dialog.preset.setCurrentIndex(size_dialog.preset.findData('letter'))
                assert abs(size_dialog.target_size()[0] / PT_PER_MM - 215.9) < .001
                size_dialog.reject()
                size_dialog.deleteLater()
                generation = window.preview_view.layout_generation
                window.ws.edit_pages({0: pages[0].edited(geometry_edit(window.store, pages[0], target_size))}, 'Generated resize')
                window.refresh()
                rectangle = window.preview_view.page_rects[0]
                assert (rectangle.width(), rectangle.height()) == target_size
                assert window.preview_view.layout_generation > generation
                window.ws.undo_stack.undo()
                window.refresh()
                assert (window.preview_view.page_rects[0].width(), window.preview_view.page_rects[0].height()) == (400, 400)
                report['checks'].append('office paper presets, fractional millimeters and reader geometry relayout after resize and undo')
                from PyQt6.QtCore import QItemSelectionModel, QPointF, Qt
                from PyQt6.QtGui import QMouseEvent
                pages_visible = window.act_pages.isChecked()
                window.act_pages.setChecked(True)
                window.show()
                qapp.processEvents()
                def click_thumbnail(row):
                    view = window.left_view
                    index = window.model.index(row)
                    view.scrollTo(index)
                    qapp.processEvents()
                    point = view.visualRect(index).intersected(view.viewport().rect()).center()
                    local, screen = QPointF(point), QPointF(view.viewport().mapToGlobal(point))
                    for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                                          (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
                        qapp.sendEvent(view.viewport(), QMouseEvent(kind, local, screen,
                            Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier))
                    qapp.processEvents()
                click_thumbnail(1)
                assert window.ws.selected == {1}
                assert window.left_view.selectionMode() == window.left_view.SelectionMode.ExtendedSelection
                selection_model = window.left_view.selectionModel()
                selection_model.select(window.model.index(0), QItemSelectionModel.SelectionFlag.Select)
                assert window.ws.selected == {0, 1}
                assert {index.row() for index in window.left_view.selectedIndexes()} == {0, 1}
                selection_model.select(window.model.index(0), QItemSelectionModel.SelectionFlag.Toggle)
                assert window.ws.selected == {1}
                selection_model.select(window.model.index(0), QItemSelectionModel.SelectionFlag.Select)
                assert window.ws.selected == {0, 1}
                click_thumbnail(0)
                assert window.ws.selected == {0}
                click_thumbnail(0)
                assert window.ws.selected == {0}
                window.go_to_page(1)
                window.act_pages.setChecked(pages_visible)
                window.hide()
                report['checks'].append('native extended selection mode, model multiselect/toggle synchronization and repeated plain clicks')
                check_ofd_mosaic(window.store, folder)
                report['checks'].append('offline OFD worker import, three mosaic styles, PDF worker save and original protection')
                from app.rasterpdf import rasterize_pdf
                from app.pdfio import PdfStore
                image_pdf = folder / '影像副本.pdf'
                rasterize_pdf(window.store, window.ws.pages, image_pdf)
                with pymupdf.open(image_pdf) as images:
                    assert images.page_count == 2
                    assert all(not page.get_text().strip() and page.get_images() for page in images)
                report['checks'].append('image-only PDF export without text, with source page geometry')
                unknown = folder / '未知签名.pdf'
                with pymupdf.open(source) as document:
                    field = document.get_new_xref()
                    document.update_object(field, '<< /FT /Sig /V (unrecognized) >>')
                    document.xref_set_key(document.pdf_catalog(), 'AcroForm', f'<< /Fields [{field} 0 R] /SigFlags 3 >>')
                    document.save(unknown)
                before = hashlib.sha256(unknown.read_bytes()).hexdigest()
                recovery_store = PdfStore()
                try:
                    recovery_pages = recovery_store.load(str(unknown))
                    assert recovery_store.operation_reason(recovery_pages, 'modify')
                    assert not recovery_store.operation_reason(recovery_pages, 'raster_copy')
                    recovery = folder / '安全影像副本.pdf'
                    rasterize_pdf(recovery_store, recovery_pages, recovery)
                    recovered = recovery_store.load(str(recovery))
                    assert not recovery_store.operation_reason(recovered, 'modify')
                    assert hashlib.sha256(unknown.read_bytes()).hexdigest() == before
                finally:
                    recovery_store.close_all()
                report['checks'].append('unknown-signature recovery into an editable image document without touching the original')
                from PyQt6.QtWidgets import QToolButton
                # The narrow reader moves the file tools to the tab row.
                tools = {b.accessibleName() for row in (window.workbench_bar, window.tab_bar)
                         for b in row.findChildren(QToolButton) if b.isVisibleTo(window)}
                assert {"左转所选页", "右转所选页", "删除所选页", "提取所选页", "拆分文件", "朗读"} <= tools, tools
                assert "PDF 转 Excel" not in tools and window.convert_action.isEnabled()
                assert any(action.menu() and window.convert_action in action.menu().actions()
                           for action in window._menubar.actions())
                report["checks"].append("reader toolbar, read aloud and Excel conversion menu")
                from app.compression import CompressionDialog
                compression = CompressionDialog(window)
                try:
                    compression.prepare()
                    assert compression.result is not None and compression.export.isEnabled()
                    deadline = monotonic() + 15
                    while not compression.comparison.images and monotonic() < deadline:
                        qapp.processEvents()
                        sleep(.01)
                    assert compression.comparison.images
                    assert all(not image.isNull() for pair in compression.comparison.images.values() for image in pair)
                finally:
                    compression.reject()
                    deadline = monotonic() + 10
                    while compression.comparison.busy and monotonic() < deadline:
                        qapp.processEvents()
                        sleep(.01)
                    qapp.processEvents()
                    compression.deleteLater()
                report["checks"].append("frozen parent/child PDF compression and PNG comparison previews")
                assert not window.store.render_qimage(pages[0], 800).isNull()
                report["checks"].append("main window, Chinese path, PDF load and rendering")
                window.ws.rotate(90)
                window.ws.undo_stack.undo()
                assert window.ws.pages[0].rotation == 0
                window.ws.undo_stack.redo()
                window.ws.move_page(0, 1)
                saved = folder / "组装.pdf"
                window.store.write(window.ws.pages, str(saved))
                with pymupdf.open(saved) as doc:
                    assert doc.page_count == 2 and doc[1].rotation == 90
                    assert "Second page" in doc[0].get_text()
                window.store.write([pages[0]], str(folder / "提取.pdf"))
                with pymupdf.open(folder / "提取.pdf") as doc:
                    assert doc.page_count == 1
                report["checks"].append("rotate, reorder, undo, redo, save and extract")

                encrypted = folder / "加密.pdf"
                with pymupdf.open(source) as doc:
                    doc.save(encrypted, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                             owner_pw="owner-test", user_pw="user-test")
                try:
                    window.store.load(str(encrypted))
                except NeedPassword:
                    pass
                else:
                    raise AssertionError("Encrypted PDF must request a password")
                unlocked = window.store.load(str(encrypted), password="user-test")
                assert len(unlocked) == 2
                assert not window.store.render_qimage(unlocked[0], 320).isNull()
                report["checks"].append("AES-256 PDF, password gate, decrypt and render")

                output = folder / "转换.xlsx"
                result, _ = convert_pdf_to_excel(str(source), str(output), page_indices=[0])
                assert result.pages_with_tables == 1
                wb = openpyxl.load_workbook(output)
                try:
                    assert list(wb.active.values) == [("Name", "Price"), ("ABC", 123)]
                finally:
                    wb.close()
                report["checks"].append("PDF table to Excel, write and reopen workbook")

                printed = folder / "打印.pdf"
                printer = QPrinter()
                printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
                printer.setOutputFileName(str(printed))
                render_pages_to_printer(printer, window.store, pages,
                                        PrintOptions(page_indices=[0, 1]))
                with pymupdf.open(printed) as doc:
                    assert doc.page_count == 2
                    assert doc[1].rect.width > doc[1].rect.height
                report["checks"].append("print to PDF and automatic landscape orientation")

                if ocr_runtime is not None:
                    from app.ocr.contracts import OCROptions
                    from app.ocr.service import run_ocr
                    scan = folder / "OCR 合成扫描.pdf"
                    recognized = folder / "OCR 搜索副本.pdf"
                    with pymupdf.open() as text_doc:
                        page = text_doc.new_page()
                        page.insert_font(fontname="SampleCJK", fontbuffer=pymupdf.Font("cjk").buffer)
                        page.insert_text((70, 120), "中文预算 12345.67", fontname="SampleCJK", fontsize=20)
                        image = page.get_pixmap(dpi=200).tobytes("png")
                    with pymupdf.open() as scanned:
                        page = scanned.new_page()
                        page.insert_image(page.rect, stream=image)
                        scanned.save(scan)
                    result = run_ocr(scan, recognized, [0], OCROptions(runtime_dir=str(ocr_runtime)))
                    assert result.processed_pages == (0,) and not result.failed_pages
                    with pymupdf.open(recognized) as doc:
                        assert doc[0].search_for("预算") and doc[0].search_for("12345.67")
                    window.ws.open_replace(window.store.load(str(recognized)), str(recognized))
                    window.refresh()
                    window.open_search()
                    window.search_bar.input.setText("预算")
                    window.search_bar.start()
                    deadline = monotonic() + 20
                    while window.search_bar.busy and monotonic() < deadline:
                        qapp.processEvents()
                        sleep(.005)
                    assert not window.search_bar.busy and window.search_bar.results
                    report["checks"].append("frozen base + offline OCR EXE + CJK extraction and existing search UI")
                    selector = window.text_selection
                    ref = window.ws.pages[0]
                    selector.snapshot = window.store.text_snapshot(ref)
                    selector.page_index, selector.key = 0, ref.render_key
                    selector.generation = window.preview_view.layout_generation
                    bounds = window.preview_view.page_rects[0]
                    selector.start = bounds.topLeft()
                    selector.select(bounds.bottomRight())
                    selector.start = None
                    # Verify the real copy handler without replacing the user's system clipboard.
                    from types import SimpleNamespace
                    import app.textselection as textselection
                    captured = []
                    real_application = textselection.QApplication
                    textselection.QApplication = SimpleNamespace(clipboard=lambda:
                        SimpleNamespace(setText=captured.append))
                    try:
                        selector.copy()
                    finally:
                        textselection.QApplication = real_application
                    assert captured and '中文预算' in captured[0] and '12345.67' in captured[0]
                    assert not window.ws.dirty
                    from app.wordconvert import convert_batch
                    from zipfile import ZipFile
                    from xml.etree import ElementTree
                    editable = folder / 'OCR 可编辑正文.docx'
                    results, cancelled, _ = convert_batch([(str(recognized), str(editable))], False,
                        lambda *args: None, lambda: False, direction='pdf_to_word')
                    assert results[0]['state'] == 'success' and not cancelled
                    with ZipFile(editable) as archive:
                        xml = ElementTree.fromstring(archive.read('word/document.xml'))
                        text = ''.join(node.text or '' for node in xml.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t'))
                    assert '中文预算' in text and '12345.67' in text
                    report['checks'].append('OCR rectangle copy to an in-memory test target and editable DOCX using the recognized text layer')
                    check_enhanced_scan_word(window, convert_menu, folder, image)
                    report['checks'].append('PDF-to-Word menu with enhanced scanned layout, editable mixed-page text and one native folio')
            finally:
                from app.ocr.engine import release_idle
                release_idle()
                QThreadPool.globalInstance().waitForDone()
                window.ws.reset()
                window.close()
                window.store.close_all()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                qapp.processEvents()
            entries = association_entries(sys.executable)
            document = next(v for p, n, v in entries if p.endswith(application_identity(sys.executable)[1] + "\\DefaultIcon"))
            executable = Path(sys.executable).resolve()
            installed_icon = executable.parent / "_internal" / "pdf.ico"
            expected = f'"{installed_icon}",0' if installed_icon.is_file() else f'"{executable}",1'
            assert document == expected and "_MEI" not in document
            report["checks"].append("persistent PDF icon reference (no registry writes)")
        report["ok"] = True
    except Exception:
        report["error"] = traceback.format_exc()
    finally:
        if restore_storage is not None:
            storage._settings = restore_storage
        if restore_ui is not None:
            ui.QSettings = restore_ui
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["ok"] else 1
