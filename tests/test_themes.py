"""Theme checks use empty widgets and isolated settings, without documents."""
import pytest
from PyQt6.QtCore import QPoint, QSettings, QSize, Qt
from PyQt6.QtGui import QColor, QImage, QPainter
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFrame, QMenu, QStyleOptionMenuItem

from app.themes import (
    CommandMenu, DEFAULT_THEME, THEMES, THEME_SETTING, current_theme, initialize_theme,
    set_theme_style, themed_stylesheet, theme_manager, ui_color,
)
from app.ui import MainWindow


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    return app


@pytest.fixture(autouse=True)
def reset_theme(qapp):
    theme_manager().apply(DEFAULT_THEME)
    yield
    theme_manager().apply(DEFAULT_THEME)


def contrast(first, second):
    def luminance(value):
        color = QColor(value)
        rgb = (color.redF(), color.greenF(), color.blueF())
        linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in rgb]
        return sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722)))
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + .05) / (low + .05)


@pytest.mark.parametrize('theme', THEMES, ids=lambda theme: theme.key)
def test_command_menu_edges_sections_and_shared_icons(qapp, theme):
    window = MainWindow()
    try:
        window.resize(980, 680)
        window.show()
        window.change_theme(theme.key)
        qapp.processEvents()
        assert window.theme_button.size() == QSize(28, 28)
        assert window.theme_button.menu() is window.theme_menu
        assert window.theme_button.accessibleName() and not window.theme_button.icon().isNull()
        option = QStyleOptionMenuItem()
        assert not window.find_action.icon().isNull()
        edit = window._menubar.actions()[1].menu()
        edit.initStyleOption(option, window.find_action)
        assert option.icon.isNull()
        context = QMenu(window)
        context.addAction(window.find_action)
        context.initStyleOption(option, window.find_action)
        assert not option.icon.isNull()
        window.theme_menu.initStyleOption(option, window.theme_actions[theme.key])
        assert not option.icon.isNull()

        view, layout = window.view_menu, window.reading_layout_menu
        screen = window.screen().availableGeometry()
        bounds = screen.adjusted(-1, -1, 1, 1)
        view.popup(screen.bottomRight() - QPoint(1, 1))
        qapp.processEvents()
        assert bounds.contains(view.frameGeometry())
        assert not view.windowFlags() & Qt.WindowType.NoDropShadowWindowHint
        assert view.actionGeometry(window.mode_section).height() >= view.fontMetrics().height()
        # Composite the actual popup over white paper without capturing the desktop.
        popup = view.grab()
        image = QImage(popup.size(), QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.white)
        image.setDevicePixelRatio(popup.devicePixelRatio())
        painter = QPainter(image)
        painter.drawPixmap(0, 0, popup)
        painter.end()
        x = image.width() // 2
        assert image.pixelColor(x, 0) != QColor('white')
        assert image.pixelColor(x, 0) != image.pixelColor(x, round(3 * popup.devicePixelRatio()))

        view.setActiveAction(layout.menuAction())
        QTest.keyClick(view, Qt.Key.Key_Right)
        qapp.processEvents()
        assert layout.isVisible() and bounds.contains(layout.frameGeometry())
        assert layout.frameGeometry().center().x() < view.frameGeometry().center().x()
        layout.hide()
        view.hide()

        long_menu = CommandMenu(window)
        entries = [long_menu.addAction(str(i)) for i in range(80)]
        long_menu.popup(screen.bottomRight() - QPoint(1, 1))
        qapp.processEvents()
        assert bounds.contains(long_menu.frameGeometry())
        long_menu.setActiveAction(entries[0])
        for _ in entries[1:]:
            QTest.keyClick(long_menu, Qt.Key.Key_Down)
        assert long_menu.activeAction() is entries[-1]
        assert long_menu.rect().contains(long_menu.actionGeometry(entries[-1]).center())
        long_menu.hide()
    finally:
        window.close()
        qapp.processEvents()


@pytest.mark.parametrize("blocked_path", ["zhixupdf-ui-icons", "zhixupdf-ui-icons/chevron-526b65.svg"])
def test_theme_still_loads_arrows_when_icon_cache_is_blocked(qapp, tmp_path, monkeypatch, blocked_path):
    from PyQt6.QtGui import QPixmap
    from app import themes

    path = tmp_path / blocked_path
    if path.suffix:
        path.mkdir(parents=True)
    else:
        path.touch()
    monkeypatch.setattr(themes, "_CHEVRON_ICON_DIR", None)
    assert theme_manager().apply("night")
    default_url, disabled_url = themes.ensure_chevron_icons()
    assert default_url.startswith(":/")  # Qt's built-in resource works without a disk cache.
    assert not QPixmap(default_url).isNull() and not QPixmap(disabled_url).isNull()


@pytest.mark.parametrize("theme", THEMES, ids=lambda theme: theme.key)
def test_theme_text_and_controls_have_readable_contrast(theme):
    colors = theme.colors
    for text in ("text", "muted"):
        for background in ("surface", "window", "subtle"):
            assert contrast(colors[text], colors[background]) >= 4.5, (theme.key, text, background)
    for background in ("accent", "accent_hover", "accent_pressed"):
        assert contrast(colors["on_accent"], colors[background]) >= 4.5
    assert contrast(colors["accent"], colors["selected"]) >= 4.5


def test_original_green_preserves_each_source_shade_and_canvas_context(qapp):
    from PyQt6.QtGui import QImage
    from app.regioncapture import CapturePreview
    from app.ui import STYLESHEET

    original = next(theme for theme in THEMES if theme.key == "forest")
    assert original.name == "原版绿"
    assert original.colors["accent"] == "#0F766E"
    assert original.colors["canvas"] == "#F4F7F6"
    assert themed_stylesheet(STYLESHEET, original) == STYLESHEET
    for color in ("#0F766E", "#0D9488", "#115E59", "#F0FDFA", "#CCFBF1", "#FBFCFA", "#F0F4EF", "white"):
        assert ui_color(color, theme=original) == color
    image = QImage(20, 20, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    capture = CapturePreview(image)
    try:
        for key in ("night", "forest"):
            theme_manager().apply(key)
        assert capture.backgroundBrush().color().name().upper() == "#E9EEEC"
    finally:
        capture.close()
        capture.deleteLater()


@pytest.mark.parametrize('configured', [False, True])
def test_reader_toolbar_fits_without_reloading_translation(qapp, tmp_path, monkeypatch, configured):
    import pymupdf
    from PyQt6.QtCore import QRect
    from PyQt6.QtWidgets import QToolButton
    from app.translation import config

    window = MainWindow(standby=True)
    try:
        if configured:
            service = config.TranslationSettings(provider=config.COMPATIBLE_PROVIDER,
                                                 endpoint='http://127.0.0.1:8080/v1', model='local')
            config.save_settings(window._window_settings, service)
        path = tmp_path / 'local-toolbar.pdf'
        with pymupdf.open() as doc:
            doc.new_page()
            doc.save(path)
        window.ws.open_replace(window.store.load(str(path)), str(path))
        window.refresh()
        window.show()
        qapp.processEvents()
        assert getattr(window, '_translation', None) is None
        monkeypatch.setattr(config, 'load_settings', lambda *a, **kw: pytest.fail('resize reloaded credentials'))
        bar = window.workbench_bar
        for width in (1400, 1050, 980, 1400):
            window.resize(width, 900)
            qapp.processEvents()
            qapp.processEvents()
            assert window.width() == width and window.translation_button.isVisible() == configured
            for button in (window.previous_page, window.next_page):
                assert button.size() == QSize(40, 28)
            if width == 1400:
                assert all(button.isVisible() for button in window.top_page_buttons)
            elif window.top_page_buttons[0].isHidden() and window.page_total.sizeHint().width() <= 45:
                extra = sum(b.width() + bar.layout().spacing() for b in window.top_page_buttons)
                assert bar.layout().minimumSize().width() + extra > bar.width()
            controls = [*bar.findChildren(QToolButton), window.page_number, window.page_total, window.zoom_label]
            bounds = [QRect(child.mapTo(bar, QPoint()), child.size()) for child in controls if child.isVisible()]
            bounds.sort(key=lambda box: box.left())
            assert all(bar.rect().contains(box) for box in bounds)
            assert all(a.right() < b.left() for a, b in zip(bounds, bounds[1:]))
    finally:
        window.ws.reset()
        window.close()
        qapp.processEvents()


def test_window_title_contains_only_document_name_and_dirty_marker(qapp, tmp_path):
    import pymupdf

    source = tmp_path / "界面检查示例.pdf"
    with pymupdf.open() as document:
        document.new_page(width=300, height=400).insert_text((30, 40), "Title layout check")
        document.save(source)
    window = MainWindow()
    try:
        window.ws.open_replace(window.store.load(str(source)), str(source))
        window.refresh()
        assert window.windowTitle() == "界面检查示例.pdf"
        assert window.title_label.fullText() == "界面检查示例.pdf"
        window.ws.rotate(90)
        window.refresh()
        assert window.windowTitle() == "界面检查示例.pdf *"
        window.ws.undo_stack.undo()
        window.refresh()
        assert window.windowTitle() == "界面检查示例.pdf"
    finally:
        window.ws.reset()
        window.close()


@pytest.mark.parametrize("portable", [False, True])
def test_about_update_actions_are_compact_and_share_one_row(qapp, tmp_path, monkeypatch, portable):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QPixmap
    from app import aboutui
    from app.updates import UpdateChecker

    # The private donation image is outside this layout check.
    monkeypatch.setattr(aboutui, "QPixmap", lambda *args: QPixmap())
    monkeypatch.setattr(aboutui, "portable_root", lambda: tmp_path if portable else None)
    checker = UpdateChecker(QSettings(str(tmp_path / "about-layout.ini"), QSettings.Format.IniFormat))
    dialog = aboutui.AboutDialog(updates=checker)
    dialog.show()
    qapp.processEvents()
    try:
        buttons = (dialog.view_updates_button, dialog.check_update_button,
                   dialog.get_update_button, dialog.lanzou_button)
        assert len({button.mapTo(dialog, QPoint()).y() for button in buttons}) == 1
        for button in buttons:
            assert button.height() <= 34
            assert button.parentWidget().rect().contains(button.geometry())
    finally:
        dialog.close()
        dialog.deleteLater()
        checker.stop()
        qapp.processEvents()


def test_switches_reapply_source_styles_and_restore_original_palette(qapp):
    widget = QFrame()
    source = 'QFrame { background: #FFFFFF; color: #134E4A; border: 1px solid #D7E8E4; }'
    set_theme_style(widget, source)
    original = widget.styleSheet()
    for theme in THEMES:
        assert theme_manager().apply(theme.key)
        assert theme.colors["surface"] in widget.styleSheet()
        assert theme.colors["text"] in widget.styleSheet()
        assert widget.property("themeStyleSource") == source
    theme_manager().apply(DEFAULT_THEME)
    assert widget.styleSheet() == original
    before = current_theme()
    assert not theme_manager().apply("unknown-theme")
    assert current_theme() is before
    widget.deleteLater()


def test_first_launch_uses_original_green_but_preserves_an_explicit_graphite_choice(qapp, tmp_path):
    settings = QSettings(str(tmp_path / 'first-launch.ini'), QSettings.Format.IniFormat)
    initialize_theme(settings)
    assert current_theme().key == DEFAULT_THEME == 'forest'
    assert not settings.contains(THEME_SETTING)
    settings.setValue(THEME_SETTING, 'graphite')
    initialize_theme(settings)
    assert current_theme().key == 'graphite'


@pytest.mark.parametrize("saved", ["retired-theme", ["night"], None])
def test_invalid_saved_choice_falls_back_without_overwriting_preferences(tmp_path, saved, qapp):
    settings = QSettings(str(tmp_path / "theme.ini"), QSettings.Format.IniFormat)
    settings.setValue(THEME_SETTING, saved)
    initialize_theme(settings)
    assert current_theme().key == DEFAULT_THEME
    assert settings.value(THEME_SETTING) == saved


def test_empty_windows_share_switches_and_reopen_with_saved_theme(qapp):
    from app.progress import TaskProgressDialog
    from app.searchui import SearchBar
    first = MainWindow()
    first.show()
    qapp.processEvents()
    pages = first.ws.pages
    progress = TaskProgressDialog("主题检查", first)
    search = SearchBar(first)
    second = None
    try:
        assert first.theme_button.menu() is first.theme_menu
        assert len(first.theme_actions) == 5
        first.theme_actions["forest"].trigger()
        first.theme_actions["night"].trigger()
        qapp.processEvents()
        theme = current_theme()
        assert first._window_settings.value(THEME_SETTING) == "night"
        assert first.theme_actions["night"].isChecked()
        assert "夜航" in first.theme_button.accessibleName()
        assert theme.colors["surface"] in search.styleSheet()
        assert theme.colors["text"] in progress.styleSheet()
        assert first.preview_view.backgroundBrush().color().name().upper() == theme.colors["canvas"]
        assert first.ws.pages is pages
        assert not first.ws.dirty
        second = MainWindow()
        assert second.theme_actions["night"].isChecked()
        first.theme_actions["terracotta"].trigger()
        assert second.theme_actions["terracotta"].isChecked()
        assert "赤陶" in second.theme_button.accessibleName()
    finally:
        progress.deleteLater()
        search.deleteLater()
        if second:
            second.close()
        first.close()


@pytest.mark.parametrize("glyph", ["save", "circle", "square"])
def test_icons_follow_theme_while_document_color_samples_stay_fixed(qapp, glyph):
    from PyQt6.QtWidgets import QToolButton
    from app.icons import toolbar_icon

    button = QToolButton()
    sample = QToolButton()
    button.setIcon(toolbar_icon(glyph, "#526B63"))
    sample.setIcon(toolbar_icon("circle", "#0F766E", 18, themed=False))
    original = button.icon().pixmap(QSize(20, 20)).toImage()
    sample_before = sample.icon().pixmap(QSize(18, 18)).toImage()
    theme_manager().apply("night")
    assert button.icon().pixmap(QSize(20, 20)).toImage() != original
    assert sample.icon().pixmap(QSize(18, 18)).toImage() == sample_before
    theme_manager().apply(DEFAULT_THEME)
    assert button.icon().pixmap(QSize(20, 20)).toImage() == original
    button.deleteLater()
    sample.deleteLater()


@pytest.mark.parametrize("glyph", ["circle", "square"])
def test_color_sample_matching_a_tool_icon_keeps_its_own_cache_identity(qapp, glyph):
    from PyQt6.QtWidgets import QToolButton
    from app.icons import toolbar_icon

    tool, sample = QToolButton(), QToolButton()
    tool.setIcon(toolbar_icon(glyph, "#526B63", 16))
    sample.setIcon(toolbar_icon(glyph, ui_color("#526B63", foreground=True), 16, themed=False))
    original = sample.icon().pixmap(QSize(16, 16)).toImage()
    assert tool.icon().pixmap(QSize(16, 16)).toImage() == original
    try:
        theme_manager().apply("night")
        assert tool.icon().pixmap(QSize(16, 16)).toImage() != original
        assert sample.icon().pixmap(QSize(16, 16)).toImage() == original
    finally:
        tool.deleteLater()
        sample.deleteLater()


@pytest.mark.parametrize("kind", ["pages", "compression"])
def test_night_preview_messages_stay_readable_on_white_paper(qapp, kind):
    from types import SimpleNamespace
    from PyQt6.QtCore import QRectF
    from app.compressionpreview import CompressionPreview
    from app.pagepreviewlist import ScrollablePagePreview

    theme_manager().apply("night")
    if kind == "pages":
        # No document is opened: only the unavailable-page display is exercised.
        view = ScrollablePagePreview(SimpleNamespace(page_size=lambda _: (200, 260)), [None])
        view.shutdown()
        view.set_rows([0])
        view.set_fit_page(True)
    else:
        view = CompressionPreview()
        view.shutdown()
        view.pages, view.sizes = [(None, None)], [(200, 260)]
        view.relayout()
    view.resize(700, 420)
    view.show()
    qapp.processEvents()
    try:
        for failed in (False, True):
            if failed:
                view.errors[view.image_key(0)] = "Preview unavailable"
            view.viewport().update()
            qapp.processEvents()
            image = view.viewport().grab().toImage()
            if kind == "pages":
                paper = view.paper_rect(0, view.visualRect(view.page_model.index(0)))
            else:
                width, height = view.sizes[0]
                scale = view.scales[0]
                left = max(14, (view.column_width() - width * scale) / 2)
                paper = QRectF(left, 29, width * scale, height * scale)
            ratio = image.devicePixelRatio()
            area = paper.adjusted(18, 18, -18, -18)
            pixels = {image.pixelColor(x, y).name()
                      for y in range(round(area.top() * ratio), round(area.bottom() * ratio))
                      for x in range(round(area.left() * ratio), round(area.right() * ratio))}
            assert "#ffffff" in pixels
            assert max(contrast(color, "#ffffff") for color in pixels) >= 4.5
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        qapp.processEvents()
