import os
import sys
from pathlib import Path

from app.startup import BENCHMARK, mark, observation

mark("python_entry")

# Python 3.8+ already marks this process DPI-aware. Qt 6 then tries
# PER_MONITOR_AWARE_V2 and Windows returns Access Denied.
if sys.platform == "win32":
    if not getattr(sys, "frozen", False):
        # Source PyQt includes an OpenSSL plugin. Keep unrelated DLLs on PATH
        # out of its loader search, matching the packaged Schannel setup.
        from ctypes import windll
        windll.kernel32.SetDefaultDllDirectories(0x1000)  # LOAD_LIBRARY_SEARCH_DEFAULT_DIRS
    os.environ.setdefault("QT_QPA_PLATFORM", "windows:dpiawareness=2")

from PyQt6.QtCore import QCoreApplication, QTimer, Qt, QtMsgType, qInstallMessageHandler

from app import APP_NAME, APP_ORGANIZATION, __version__
from app.i18n import tr


def _qt_messages(mode, context, message: str) -> None:
    if "SetProcessDpiAwarenessContext" in message:
        return
    stream = sys.stderr if mode in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg) else sys.stdout
    if stream is None:
        return
    stream.write(message + "\n")


def _window_icon():
    from PyQt6.QtGui import QIcon
    names = []
    if getattr(sys, "frozen", False):
        names.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "app.ico")
    names.append(Path(__file__).resolve().parent.parent / "packaging" / "app.ico")
    for path in names:
        if path.is_file():
            icon = QIcon(str(path))
            if not icon.isNull():
                return icon
    from app.icons import brand_icon
    return brand_icon()


def startup_pdf_paths(argv: list[str]) -> list[str]:
    """返回由资源管理器、快捷方式或命令行传入的本机 PDF / OFD。"""
    paths = []
    for value in argv[1:]:
        if not value or value.startswith("-"):
            continue
        path = os.path.abspath(value)
        if path.lower().endswith((".pdf", ".ofd")) and os.path.isfile(path):
            paths.append(path)
    return paths


def _release_document_directory(paths: list[str]) -> None:
    """Windows keeps the launch folder locked even after the last tab closes."""
    if sys.platform != "win32" or not paths:
        return
    from app.runtime import application_directory
    try:
        current = os.path.normcase(os.getcwd())
        if any(os.path.normcase(os.path.dirname(path)) == current for path in paths):
            os.chdir(application_directory())
    except OSError:
        pass  # The absolute document paths are still usable.


def _warm_pdf_engine() -> None:
    from app.pdfio import prepare_pdf_engine
    try:
        prepare_pdf_engine()
    except Exception:
        # 预热失败不挡住窗口；实际打开时沿用正常的错误提示。
        mark("pdf_engine_unavailable")


def _start_pdf_warmup() -> None:
    from threading import Thread
    Thread(target=_warm_pdf_engine, name="pdf-engine-warmup", daemon=True).start()


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--speech-worker":
        try:
            from app.speechworker import worker
            worker(sys.argv[2])
        except Exception:
            # Let the reader resume with Windows speech without a second
            # windowed PyInstaller error dialog from the background process.
            raise SystemExit(1) from None
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--pdf-worker":
        from app.pdfworker import worker_main
        worker_main(sys.argv[2])
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--word-worker":
        from app.wordconvert import worker_main
        worker_main(sys.argv[2])
        return
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    # Only plain application launches and document opens may use the early handoff.
    # Workers, explicit new windows and Explorer tools keep their own entry points.
    failed_handoff = None
    plain = not any(arg.startswith('-') for arg in sys.argv[1:])
    direct_paths = startup_pdf_paths(sys.argv) if plain else []
    if plain and sys.platform == 'win32':
        _release_document_directory(direct_paths)
        QCoreApplication.setApplicationName(APP_NAME)
        QCoreApplication.setOrganizationName(APP_ORGANIZATION)
        from app.instance import forward_if_running
        try:
            if forward_if_running(direct_paths):
                mark("forward_acknowledged")
                return
        except OSError:
            pass  # The full startup path can handle profile and permission errors.
        except RuntimeError as exc:
            failed_handoff = str(exc)
    from PyQt6.QtGui import QGuiApplication
    from PyQt6.QtWidgets import QApplication
    from app.themes import initialize_theme, set_theme_style
    from app.windowactivation import show_requested_window
    mark("qt_imports_ready")
    qInstallMessageHandler(_qt_messages)
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication.instance() or QApplication(sys.argv)
    mark("qapplication_ready")
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setOrganizationName(APP_ORGANIZATION)
    app.setStyle("Fusion")
    from app.runtime import prepare_profile
    try:
        prepare_profile()
    except OSError as exc:
        from PyQt6.QtWidgets import QMessageBox
        QMessageBox.critical(None, tr('数据目录无法使用'), str(exc))
        raise SystemExit(1)
    from app.runtime import preferences
    from app.i18n import initialize_language
    prefs = preferences()
    initialize_language(prefs, app)
    if failed_handoff:
        from PyQt6.QtWidgets import QMessageBox
        QMessageBox.warning(None, tr('无法打开文件'), failed_handoff)
        sys.exit(1)
    app.setApplicationDisplayName(tr(APP_NAME))
    initialize_theme(prefs)
    from app.shortcuts import get_manager
    get_manager()
    image_mode = {'--images-to-pdf': 'pdf', '--compress-image': 'compress'}.get(sys.argv[1] if len(sys.argv) > 1 else '')
    if image_mode:
        from app.imagequick import ImageQuickDialog
        app.setWindowIcon(_window_icon())
        win = ImageQuickDialog(sys.argv[2:], image_mode)
        show_requested_window(win)
        sys.exit(app.exec())
    shell_modes = {"--pdf-open-shell-server": "open", "--pdf-shell-server": "merge", "--image-pdf-shell-server": "images",
                   "--word-shell-server": "word", "--pdf-print-shell-server": "print"}
    if len(sys.argv) > 1 and sys.argv[1] in shell_modes:
        from PyQt6.QtWidgets import QMessageBox
        try:
            from app.pdfshell import serve
            mode = shell_modes[sys.argv[1]]
            clsid = None
            if '--context-id' in sys.argv:
                from app.contextmenus import registration_plan
                position = sys.argv.index('--context-id')
                clsid = sys.argv[position + 1] if position + 1 < len(sys.argv) else ''
                plan = registration_plan(sys.executable)
                expected = {"open": plan.open_clsid, "merge": plan.clsid, "images": plan.image_clsid,
                            "word": plan.word_clsid, "print": plan.print_clsid}[mode]
                if clsid != expected:
                    raise ValueError(tr('此右键入口的位置已改变，请从“文件 → 应用设置 → 更新与系统集成 → 右键快捷工具”修复。'))
            code = serve(app, clsid=clsid, mode=mode)
        except Exception as exc:
            from app.runtime import portable_root
            hint = (tr('请从“文件 → 应用设置 → 更新与系统集成 → 右键快捷工具”修复此版本的菜单。') if portable_root() else
                    tr('请重新运行安装程序，并勾选右键快捷工具。'))
            QMessageBox.critical(None, tr('右键入口无法启动'), f"{hint}\n{exc}")
            code = 1
        sys.exit(code)
    shell_mode = {"--split-pdf": "split", "--merge-pdf": "merge"}.get(sys.argv[1] if len(sys.argv) > 1 else "")
    force_new_window = "--new-window" in sys.argv[1:]
    if shell_mode:
        paths = [os.path.abspath(path) for path in sys.argv[2:]]
    else:
        paths = direct_paths if plain else startup_pdf_paths(sys.argv)
    reader_mode = len(sys.argv) < 2 or sys.argv[1] not in ('--word-to-pdf', '--markdown-to-pdf')
    if reader_mode and not plain:
        _release_document_directory(paths)
    router = None
    if reader_mode and not shell_mode:
        from app.instance import InstanceRouter, opens_in_new_window
        if not force_new_window and not opens_in_new_window(prefs):
            from PyQt6.QtWidgets import QMessageBox
            try:
                router = InstanceRouter(app)
                if not router.start_or_forward(paths):
                    if BENCHMARK:
                        mark("forward_acknowledged")
                    return
            except (RuntimeError, OSError) as exc:
                QMessageBox.warning(None, tr('无法打开文件'), str(exc))
                sys.exit(1)
    app.setWindowIcon(_window_icon())
    if paths:
        _start_pdf_warmup()
    from app.ui import MainWindow, STYLESHEET
    mark("ui_import_ready")
    if len(sys.argv) > 1 and sys.argv[1] == "--word-to-pdf":
        from app.wordui import WordConverterWindow
        win = WordConverterWindow(sys.argv[2:])
        set_theme_style(win, STYLESHEET)
        show_requested_window(win)
        sys.exit(app.exec())
    if len(sys.argv) > 1 and sys.argv[1] == "--markdown-to-pdf":
        from app.outputui import MarkdownDialog
        win = MarkdownDialog(paths=sys.argv[2:])
        set_theme_style(win, STYLESHEET)
        show_requested_window(win)
        sys.exit(app.exec())
    win = MainWindow(opening_paths=paths, resume_last=not force_new_window)
    win._allow_quick_start = not shell_mode and not force_new_window
    if router is not None:
        try:
            router.attach(win)
            win._instance_router = router
        except RuntimeError as exc:
            QMessageBox.warning(win, tr('无法打开文件'), str(exc))
            win.close()
            sys.exit(1)
    if not paths:
        win.first_painted.connect(_start_pdf_warmup, Qt.ConnectionType.QueuedConnection)
    # The home page offers the guide and acknowledgements without blocking a document.
    show_requested_window(win)
    mark("window_shown")
    if BENCHMARK:
        screen = win.screen().size()
        observation("display", dpr=win.devicePixelRatioF(),
                    screen_dip=[screen.width(), screen.height()],
                    window_dip=[win.width(), win.height()])
    win.updates.start()
    if paths or shell_mode:
        # 首屏已经是阅读区的加载状态，实际读取继续在后台进行。
        QTimer.singleShot(0, lambda w=win, files=paths: w.open_startup_files(files, shell_mode))
    # The router or the visible top-level window owns the reader until destruction.
    # Do not retain the first document or its arguments on the event-loop stack.
    app._reader = win
    win.destroyed.connect(lambda: setattr(app, '_reader', None))
    del win, paths
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
