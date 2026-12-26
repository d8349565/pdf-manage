"""Offline support page, without private images, donor details or user settings."""
import pytest
from PyQt6.QtCore import QPoint, QSize, Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import QApplication, QFrame, QLabel

from app import aboutui, projecthistory, supporters
from app.i18n import tr
from app.themes import current_font_scale, current_theme, theme_manager


@pytest.fixture(scope='session')
def qapp():
    return QApplication.instance() or QApplication([])


def test_home_opens_free_use_notice_with_official_links(qapp, monkeypatch):
    from app.release_mirror import gitee_releases_url
    from app.ui import MainWindow
    from app.updates import LATEST_RELEASE_URL

    opened = []
    monkeypatch.setattr(aboutui.AboutDialog, 'exec', lambda dialog: opened.append(dialog))
    window = MainWindow(resume_last=False)
    try:
        window.resize(980, 680)
        window.show()
        qapp.processEvents()
        link = window.preview_empty.official_link
        assert link.isVisible() and link.accessibleName() == link.toolTip()
        assert not opened
        link.click()
        dialog, = opened
        notice = dialog.findChild(QLabel, 'aboutFreeNotice')
        assert tr('个人和企业均可免费使用全部功能，无需注册、订阅或激活。') in notice.text()
        downloads = dialog.findChild(QLabel, 'aboutDownloads')
        assert downloads.openExternalLinks()
        assert f'href="{LATEST_RELEASE_URL}"' in downloads.text()
        assert f'href="{gitee_releases_url()}"' in downloads.text()
        license_link = dialog.findChild(QLabel, 'aboutLicense')
        assert license_link.openExternalLinks() and 'AGPL-3.0-only' in license_link.text()
    finally:
        window.close()
        qapp.processEvents()


def test_packaged_commit_count_is_offline_and_optional(tmp_path, monkeypatch):
    monkeypatch.setattr(projecthistory, '__file__', str(tmp_path / 'projecthistory.py'))
    monkeypatch.setattr(projecthistory.sys, 'frozen', True, raising=False)
    assert projecthistory.commit_snapshot() is None
    snapshot = tmp_path / projecthistory.SNAPSHOT_FILE
    snapshot.write_text('2026-10-11 2\n', encoding='ascii')
    assert projecthistory.commit_snapshot() == ('2026-10-11', 2)
    snapshot.write_text('invalid', encoding='ascii')
    assert projecthistory.commit_snapshot() is None


@pytest.mark.parametrize('has_image', [False, True])
def test_credit_names_and_optional_code_at_large_font(qapp, monkeypatch, has_image):
    image = QPixmap(256, 256) if has_image else QPixmap()
    image.fill(Qt.GlobalColor.white)
    monkeypatch.setattr(aboutui, 'QPixmap', lambda path: image)
    monkeypatch.setattr(projecthistory, 'commit_snapshot', lambda: None)
    original, scale = current_theme().key, current_font_scale()
    theme_manager().apply('night', font_scale=120)
    dialog = aboutui.SupportDialog()
    try:
        dialog.show()
        qapp.processEvents()
        labels = dialog.findChildren(QLabel)
        names = [label.text() for label in labels if label.text() in supporters.SUPPORTERS]
        assert sorted(names) == sorted(supporters.SUPPORTERS)
        assert any(label.text() == tr('开发者的话') for label in labels)
        assert any(label.text() == tr('赞赏完全自愿，不影响任何功能的使用，也不代表购买软件或获得优先技术支持。')
                   for label in labels)
        code = dialog.findChild(QLabel, 'aboutDonationCode')
        card = dialog.findChild(QFrame, 'supportCodeCard')
        caption = next((label for label in labels if label.text() == tr('微信赞赏')), None)
        if not has_image:
            assert code is card is caption is None
            return
        assert code.size() == QSize(208, 208)
        assert caption.height() <= caption.sizeHint().height() + 1
        gap = caption.mapTo(dialog, QPoint()).y() - card.mapTo(dialog, QPoint()).y() - card.height()
        assert 0 <= gap <= 8
    finally:
        dialog.close()
        dialog.deleteLater()
        theme_manager().apply(original, font_scale=scale)
