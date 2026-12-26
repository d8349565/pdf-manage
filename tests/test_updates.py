"""Update boundaries; no live requests, downloads, registry writes or installers."""
import json
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QSettings
from PyQt6.QtNetwork import QNetworkReply
from PyQt6.QtWidgets import QApplication

from app import APP_EDGE_URL, APP_PROJECT_URL, APP_SLUG
from app import updates


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def checker(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "period_store_path", lambda: tmp_path / "shared-periods.json")
    settings = QSettings(str(tmp_path / "updates.ini"), QSettings.Format.IniFormat)
    instance = updates.UpdateChecker(settings)
    yield instance
    instance.stop()


def release_payload(**changes):
    payload = dict(tag_name="v99999.0.0", draft=False, prerelease=False,
                   assets=[dict(name=f"{APP_SLUG}-Setup.exe", state="uploaded", size=100)])
    payload.update(changes)
    return json.dumps(payload).encode()


def test_version_comparison_uses_numbers():
    assert updates.version_parts("v0.5.10") > updates.version_parts("0.5.9")
    assert updates.version_parts("1.0.0") > updates.version_parts("v0.99.99")


@pytest.mark.parametrize("prerelease,latest,expected", [
    (True, "v0.10.2", False), (True, "v0.10.3", True), (True, "v0.10.4", True),
    (False, "v0.10.3", False), (False, "v0.10.4", True),
])
def test_preview_can_upgrade_to_the_same_core_stable_version(checker, monkeypatch, prerelease, latest, expected):
    monkeypatch.setattr(updates, "APP_VERSION_PARTS", (0, 10, 3))
    monkeypatch.setattr(updates, "APP_IS_PRERELEASE", prerelease)
    checker.latest_tag = latest
    assert checker.update_available is expected


def test_preview_release_metadata_is_never_offered_as_a_stable_update():
    with pytest.raises(ValueError, match="正式版本"):
        updates.release_info(release_payload(tag_name="v0.10.3-preview", prerelease=True))


def test_public_and_windows_version_metadata_share_one_source():
    from app import APP_IS_PRERELEASE, APP_RELEASE_CHANNEL, APP_VERSION_CORE, APP_VERSION_DISPLAY, APP_VERSION_PARTS, __version__
    assert APP_VERSION_CORE == __version__.split("-", 1)[0]
    assert APP_VERSION_PARTS == tuple(map(int, APP_VERSION_CORE.split(".")))
    assert len(APP_VERSION_PARTS) == 3 and all(0 <= value <= 65535 for value in APP_VERSION_PARTS)
    assert APP_RELEASE_CHANNEL in ('stable', 'preview')
    assert APP_IS_PRERELEASE == (APP_RELEASE_CHANNEL == 'preview' or '-' in __version__)
    assert ("预览版" in APP_VERSION_DISPLAY) == APP_IS_PRERELEASE


def test_legacy_installer_name_matches_the_release_version():
    for name in (
        f"{APP_SLUG}-Setup v99999.0.0.exe",
        f"{APP_SLUG}-Setup.v99999.0.0.exe",
        f"{APP_SLUG}-Setup.99999.0.0.exe",
    ):
        legacy = dict(name=name, state="uploaded", size=100)
        assert updates.release_tag(release_payload(assets=[legacy])) == "v99999.0.0"
        with pytest.raises(ValueError):
            updates.release_tag(release_payload(tag_name="v1.0.0", assets=[legacy]))


@pytest.mark.parametrize("tag", [None, 100, "v1.0", "v1.0.0-rc1", "v1.0.0/../../x", "v1.0.0?x=1",
                                    "https://example.com", "v100000.0.0", "v1.0.0\n"])
def test_untrusted_tags_rejected(tag):
    with pytest.raises(ValueError):
        updates.version_parts(tag)


@pytest.mark.parametrize("changes", [dict(draft=True), dict(prerelease=True), dict(prerelease=None),
                                        dict(assets=[]), dict(assets=None), dict(assets=[dict(name=[])]),
                                        dict(assets=[dict(name=f"{APP_SLUG}-Setup.exe", state="new", size=0)])])
def test_only_ready_stable_installers_are_offered(changes):
    with pytest.raises(ValueError):
        updates.release_tag(release_payload(**changes))


@pytest.mark.parametrize("payload", [b"null", b"[]", b"<html>error</html>", b"\xff",
                                        b"[" * 2000 + b"]" * 2000,
                                        b" " * (updates.MAX_RESPONSE_BYTES + 1)],
                         ids=["null", "empty_list", "html", "invalid_utf8", "nested", "oversized"])
def test_invalid_or_excessive_metadata_is_recoverable(payload):
    with pytest.raises(ValueError):
        updates.release_tag(payload)


def test_auto_checks_default_on_and_stop_when_disabled(checker, monkeypatch):
    calls = []
    monkeypatch.setattr(checker, "check", lambda: calls.append(True))
    assert checker.automatic is True
    assert not checker._startup_timer.isActive() and not checker._automatic_timer.isActive()
    checker.start()
    assert checker._startup_timer.isActive() and checker._automatic_timer.isActive()
    checker.check_if_due()
    assert calls == [True] and checker._manager is None
    checker.set_automatic(False)
    checker.start()
    checker.check_if_due()
    assert calls == [True]
    assert not checker._startup_timer.isActive() and not checker._automatic_timer.isActive()
    assert updates.UpdateChecker(checker.settings).automatic is False
    checker.set_automatic(True)
    assert checker._startup_timer.isActive() and checker._automatic_timer.isActive()


def test_auto_checks_respect_interval_opt_out_and_clock_rollback(checker, monkeypatch):
    calls = []
    monkeypatch.setattr(updates.time, "time", lambda: 200000)
    monkeypatch.setattr(checker, "check", lambda: calls.append(True))
    checker.set_automatic(True)
    checker.settings.setValue("updates/lastAttempt", 199999)
    checker.check_if_due()
    assert calls == []
    checker.settings.setValue("updates/lastAttempt", 1)
    checker.set_automatic(False)
    checker.check_if_due()
    assert calls == []
    checker.set_automatic(True)
    checker.check_if_due()
    assert calls == [True]
    checker.settings.setValue("updates/lastAttempt", 200001)
    checker.check_if_due()
    assert calls == [True, True]


@pytest.mark.parametrize("status,error,expected", [
    (200, QNetworkReply.NetworkError.NoError, "发现新版本"),
    (403, QNetworkReply.NetworkError.ContentAccessDenied, "限制"),
    (404, QNetworkReply.NetworkError.ContentNotFoundError, "暂未找到"),
    (None, QNetworkReply.NetworkError.SslHandshakeFailedError, "验证失败"),
    (None, QNetworkReply.NetworkError.TimeoutError, "无法连接"),
    (302, QNetworkReply.NetworkError.NoError, "无法连接"),
])
def test_completion_recovers_and_only_caches_success(checker, status, error, expected):
    disposed = []
    checker._reply = SimpleNamespace(bytesAvailable=lambda: 0, attribute=lambda key: status,
                                     error=lambda: error, deleteLater=lambda: disposed.append(True))
    checker._buffer.extend(release_payload())
    checker.busy = True
    checker._finished()
    assert expected in checker.message
    assert checker.busy is False and checker._reply is None and disposed == [True]
    assert checker.update_available == (status == 200)
    assert bool(checker.settings.value("updates/latestTag", "")) == (status == 200)


def test_download_opens_only_fixed_repository_and_restores_notice(checker, monkeypatch):
    checker.latest_tag = updates.release_tag(release_payload(html_url="https://example.com/malware.exe"))
    checker.settings.setValue("updates/latestTag", checker.latest_tag)
    opened = []
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    assert checker.open_release_page()
    assert opened == [f"{APP_EDGE_URL}/go/tag/v99999.0.0"]
    checker.latest_tag = ""
    assert checker.open_release_page()
    assert opened[-1] == f"{APP_EDGE_URL}/go/releases"
    assert updates.UpdateChecker(checker.settings).update_available
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: False)
    assert not checker.open_release_page()
    assert "无法打开浏览器" in checker.message


def test_settings_check_starts_a_fresh_request_with_cached_release(checker, qapp, monkeypatch):
    from PyQt6.QtWidgets import QLabel, QWidget
    from app.settingsui import SettingsCenterDialog
    from app.updateui import UpdateDialog, UpdateSettingsDialog

    checker.last_check_succeeded = True
    checker.release_notes = "Cached release notes"
    checked = []
    monkeypatch.setattr(checker, 'check', lambda: checked.append(True))
    monkeypatch.setattr(UpdateDialog, 'exec', lambda _dialog: qapp.processEvents())
    host = QWidget()
    host.updates = checker
    host._window_settings = checker.settings
    host._portable_menu_enabled = False
    host.choose_default_application = lambda: None
    dialog = SettingsCenterDialog(host, initial_tab='system')
    standalone = UpdateSettingsDialog(checker)
    try:
        for settings_dialog in (dialog, standalone):
            labels = {label.text() for label in settings_dialog.findChildren(QLabel)}
            assert updates.update_check_disclosure() in labels
        dialog.check_updates_btn.click()
        assert checked == [True]
    finally:
        dialog.close()
        standalone.close()
        host.deleteLater()
        standalone.deleteLater()


def test_about_dialog_routes_github_link_through_edge(checker, qapp):
    from PyQt6.QtWidgets import QLabel
    from app.aboutui import AboutDialog

    dialog = AboutDialog(updates=checker)
    try:
        link = dialog.findChild(QLabel, "aboutProjectLink")
        assert link is not None
        assert f'href="{APP_EDGE_URL}/go/repo"' in link.text()
        assert APP_PROJECT_URL.removeprefix("https://") in link.text()
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()


def _suggestion_button(dialog):
    from PyQt6.QtWidgets import QPushButton
    from app.i18n import tr

    # The feedback and support actions share a style selector.
    button, = [b for b in dialog.findChildren(QPushButton, "aboutSuggest")
               if b.text() == tr("前往 GitHub Issues")]
    return button


@pytest.mark.parametrize("store", [False, True])
def test_about_suggestion_opens_an_editable_github_draft(checker, monkeypatch, store):
    from urllib.parse import parse_qs, urlsplit
    from app import APP_NAME, __version__
    from app.aboutui import AboutDialog

    checker.managed_by_store = store
    opened = []
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    dialog = AboutDialog(updates=checker)
    try:
        button = _suggestion_button(dialog)
        assert not opened and not button.isHidden()
        button.click()
        assert len(opened) == 1
        address = urlsplit(bytes(opened[0].toEncoded()).decode("ascii"))
        assert address._replace(query="").geturl() == f"{APP_PROJECT_URL}/issues/new"
        query = parse_qs(address.query)
        assert set(query) == {"title", "body"} and query["title"] == ["[建议] "]
        body, = query["body"]
        assert [line for line in body.splitlines() if line.startswith("### ")] == [
            "### 你想完成什么操作？", "### 目前哪一步不方便？", "### 希望新增或改进什么？",
        ]
        assert "内容公开" in body and body.endswith(f"{APP_NAME} v{__version__}")
    finally:
        dialog.close()
        dialog.deleteLater()


def test_about_suggestion_offers_the_same_link_when_browser_fails(checker, monkeypatch):
    from app.aboutui import AboutDialog

    opened, copied = [], []
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url) or False)
    monkeypatch.setattr(QApplication, "clipboard", lambda: SimpleNamespace(setText=copied.append))
    dialog = AboutDialog(updates=checker)
    try:
        _suggestion_button(dialog).click()
        assert "复制建议链接" in dialog.suggestion_hint.text() and not copied
        dialog.suggestion_hint.linkActivated.emit("copy")
        assert copied == [bytes(opened[0].toEncoded()).decode("ascii")]
        assert "已复制" in dialog.suggestion_hint.text()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_store_package_uses_store_updates_even_with_cached_release(qapp, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QLabel, QPushButton
    from app.aboutui import AboutDialog
    from app.settingsui import SettingsCenterDialog
    from app.ui import MainWindow
    from app.updateui import UpdateDialog, show_update_dialog

    settings = QSettings(str(tmp_path / "store.ini"), QSettings.Format.IniFormat)
    settings.setValue("updates/latestTag", "v99999.0.0")
    settings.setValue(updates.AUTOMATIC_UPDATES_KEY, True)
    settings.setValue(updates.UPDATE_REMINDERS_KEY, True)
    monkeypatch.setattr(updates, "is_msix", lambda: True)
    monkeypatch.setattr("app.ui.preferences", lambda *_args: settings)

    def unexpected(*_args, **_kwargs):
        pytest.fail("A Store package entered the standalone update flow")

    monkeypatch.setattr(updates.UpdateChecker, "_start_request", unexpected)
    monkeypatch.setattr(updates, "installed_directory", unexpected)
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", unexpected)
    monkeypatch.setattr(UpdateDialog, "exec", unexpected)

    window = MainWindow(resume_last=False)
    checker = window.updates
    about = AboutDialog(window, checker)
    center = SettingsCenterDialog(window, initial_tab="system")
    try:
        checker.start()
        checker.check_if_due()
        checker.check()
        show_update_dialog(window, checker, check_now=True)
        window.install_update(SimpleNamespace(launch=unexpected))
        assert not checker.open_release_page()
        assert not checker.can_self_update
        assert not checker.update_available
        assert not checker._startup_timer.isActive()
        assert not checker._automatic_timer.isActive()
        assert not settings.contains("updates/lastAttempt")
        assert not settings.contains("updates/seenEver")
        assert window.update_notice_button.isHidden()
        assert about.findChild(QPushButton, "aboutCheckUpdates") is None
        assert center._update_source is None
        assert any("Microsoft Store" in label.text() for label in about.findChildren(QLabel))
        assert "Microsoft Store" in center.page_subtitle.text()
    finally:
        about.close()
        center.close()
        window.close()


def test_edge_period_flags_deduplicate_without_any_device_id(tmp_path, monkeypatch):
    from datetime import datetime
    from urllib.parse import parse_qs, urlparse

    shared_file = tmp_path / "shared-periods.json"
    monkeypatch.setattr(updates, "period_store_path", lambda: shared_file)
    settings = QSettings(str(tmp_path / "periods.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(updates, "is_msix", lambda: False)
    monkeypatch.setattr(updates, "portable_root", lambda: None)
    monkeypatch.setattr(updates, "installed_directory", lambda: tmp_path)

    def params(url):
        return parse_qs(urlparse(url).query)

    day1 = datetime(2026, 12, 7, 10, 0, tzinfo=updates.STATS_TZ)  # Monday, W50
    url1, pending1 = updates.edge_check_url(updates.GITHUB_SOURCE, settings, now=day1)
    assert params(url1) == {"mode": ["setup"], "n": ["1"], "d": ["1"], "w": ["1"], "m": ["1"]}
    # Before committing (e.g. offline failure), retry still carries the same period flags.
    url1_retry, _ = updates.edge_check_url(updates.GITHUB_SOURCE, settings, now=day1)
    assert params(url1_retry) == params(url1)

    updates.save_period_marks(settings, pending1)

    # Same day repeat sends only mode, never double-counting DAU/WAU/MAU/new.
    url1_again, pending1_again = updates.edge_check_url(updates.GITHUB_SOURCE, settings, now=day1)
    assert params(url1_again) == {"mode": ["setup"]} and pending1_again == {}

    # Next day in the same week & month sends only d=1.
    day2 = datetime(2026, 12, 8, 9, 0, tzinfo=updates.STATS_TZ)
    url2, pending2 = updates.edge_check_url(updates.GITHUB_SOURCE, settings, now=day2)
    assert params(url2) == {"mode": ["setup"], "d": ["1"]}
    updates.save_period_marks(settings, pending2)

    # Next week in the same month sends d=1 and w=1.
    next_week = datetime(2026, 12, 14, 9, 0, tzinfo=updates.STATS_TZ)
    url3, pending3 = updates.edge_check_url(updates.GITHUB_SOURCE, settings, now=next_week)
    assert params(url3) == {"mode": ["setup"], "d": ["1"], "w": ["1"]}
    updates.save_period_marks(settings, pending3)

    # Next month sends d=1, w=1, m=1, and never n=1 again.
    next_month = datetime(2027, 1, 4, 9, 0, tzinfo=updates.STATS_TZ)
    url4, _ = updates.edge_check_url(updates.GITHUB_SOURCE, settings, now=next_month)
    assert params(url4) == {"mode": ["setup"], "d": ["1"], "w": ["1"], "m": ["1"]}


def test_portable_new_folder_reuses_shared_periods_without_double_counting(tmp_path, monkeypatch):
    from datetime import datetime
    from urllib.parse import parse_qs, urlparse

    shared_file = tmp_path / "localappdata" / "update-periods.json"
    monkeypatch.setattr(updates, "period_store_path", lambda: shared_file)
    monkeypatch.setattr(updates, "is_msix", lambda: False)
    monkeypatch.setattr(updates, "portable_root", lambda: tmp_path / "portable-v1")
    monkeypatch.setattr(updates, "installed_directory", lambda: None)

    def params(url):
        return parse_qs(urlparse(url).query)

    day1 = datetime(2026, 12, 17, 10, 0, tzinfo=updates.STATS_TZ)
    folder_a = QSettings(str(tmp_path / "portable-v1" / "preferences.ini"), QSettings.Format.IniFormat)
    url_a, pending_a = updates.edge_check_url(updates.GITHUB_SOURCE, folder_a, now=day1)
    assert params(url_a) == {"mode": ["portable"], "n": ["1"], "d": ["1"], "w": ["1"], "m": ["1"]}
    updates.save_period_marks(folder_a, pending_a)
    saved = json.loads(shared_file.read_text(encoding="utf-8"))
    assert set(saved) == {"seenEver", "seenDay", "seenWeek", "seenMonth"}

    # User unzips a new portable release into a brand-new folder with empty preferences.ini.
    folder_b = QSettings(str(tmp_path / "portable-v2" / "preferences.ini"), QSettings.Format.IniFormat)
    url_b_same_day, pending_b_same_day = updates.edge_check_url(updates.GITHUB_SOURCE, folder_b, now=day1)
    assert params(url_b_same_day) == {"mode": ["portable"]} and pending_b_same_day == {}

    # Next day in the new folder counts DAU once, but never re-counts new/WAU/MAU.
    day2 = datetime(2026, 12, 18, 9, 0, tzinfo=updates.STATS_TZ)
    url_b_day2, _ = updates.edge_check_url(updates.GITHUB_SOURCE, folder_b, now=day2)
    assert params(url_b_day2) == {"mode": ["portable"], "d": ["1"]}


def test_legacy_upgrade_does_not_inflate_new_installs_and_unwritable_shared_path_falls_back(tmp_path, monkeypatch):
    from datetime import datetime
    from urllib.parse import parse_qs, urlparse

    day1 = datetime(2026, 12, 17, 10, 0, tzinfo=updates.STATS_TZ)
    monkeypatch.setattr(updates, "is_msix", lambda: False)
    monkeypatch.setattr(updates, "portable_root", lambda: None)
    monkeypatch.setattr(updates, "installed_directory", lambda: tmp_path)

    # Legacy pre-tracking profile already has updates/latestTag -> must NOT emit n=1.
    shared_file = tmp_path / "shared-legacy.json"
    monkeypatch.setattr(updates, "period_store_path", lambda: shared_file)
    legacy = QSettings(str(tmp_path / "legacy.ini"), QSettings.Format.IniFormat)
    legacy.setValue("updates/latestTag", "v1.3.3")
    url_legacy, pending_legacy = updates.edge_check_url(updates.GITHUB_SOURCE, legacy, now=day1)
    assert parse_qs(urlparse(url_legacy).query) == {"mode": ["setup"], "d": ["1"], "w": ["1"], "m": ["1"]}
    assert pending_legacy["updates/seenEver"] is True

    # Brand-new profile with only onboarding/UI keys still emits n=1.
    monkeypatch.setattr(updates, "period_store_path", lambda: tmp_path / "shared-fresh.json")
    fresh = QSettings(str(tmp_path / "fresh.ini"), QSettings.Format.IniFormat)
    fresh.setValue("onboarding/quickStartSeen", True)
    url_fresh, _ = updates.edge_check_url(updates.GITHUB_SOURCE, fresh, now=day1)
    assert parse_qs(urlparse(url_fresh).query) == {"mode": ["setup"], "n": ["1"], "d": ["1"], "w": ["1"], "m": ["1"]}

    # Unwritable shared path (parent is a regular file) must fail silently and fall back to QSettings.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(updates, "period_store_path", lambda: blocker / "update-periods.json")
    fallback = QSettings(str(tmp_path / "fallback.ini"), QSettings.Format.IniFormat)
    url_fb, pending_fb = updates.edge_check_url(updates.GITHUB_SOURCE, fallback, now=day1)
    assert parse_qs(urlparse(url_fb).query)["n"] == ["1"]
    updates.save_period_marks(fallback, pending_fb)
    assert fallback.value("updates/seenEver", False, type=bool) is True
    url_fb_again, _ = updates.edge_check_url(updates.GITHUB_SOURCE, fallback, now=day1)
    assert parse_qs(urlparse(url_fb_again).query) == {"mode": ["setup"]}


def test_edge_period_flags_commit_only_when_worker_was_reached(checker):
    from urllib.parse import parse_qs, urlparse

    # Offline (status=None): must NOT commit period flags.
    checker._using_edge = True
    checker._pending_periods = {"updates/seenEver": True, "updates/seenDay": "2026-12-07"}
    checker._reply = SimpleNamespace(
        bytesAvailable=lambda: 0, attribute=lambda key: None,
        error=lambda: QNetworkReply.NetworkError.TimeoutError, deleteLater=lambda: None,
    )
    checker._finished()
    assert not checker.settings.value("updates/seenEver", False, type=bool)
    assert str(checker.settings.value("updates/seenDay", "")) == ""

    # Worker returned HTTP 502 (already logged hit): MUST commit period flags so retry won't double-count.
    checker._using_edge = True
    checker._pending_periods = {"updates/seenEver": True, "updates/seenDay": "2026-12-07"}
    checker._reply = SimpleNamespace(
        bytesAvailable=lambda: 0, attribute=lambda key: 502,
        error=lambda: QNetworkReply.NetworkError.InternalServerError, deleteLater=lambda: None,
    )
    checker._finished()
    assert checker.settings.value("updates/seenEver", False, type=bool) is True
    assert str(checker.settings.value("updates/seenDay", "")) == "2026-12-07"
    url_after, _ = updates.edge_check_url(updates.GITHUB_SOURCE, checker.settings)
    assert "n" not in parse_qs(urlparse(url_after).query)


def test_redirect_fallback_extracts_valid_tag_and_rejects_untrusted_locations():
    from PyQt6.QtCore import QUrl

    assert updates.release_tag_from_redirect(f"{APP_PROJECT_URL}/releases/tag/v1.2.3") == "v1.2.3"
    assert updates.release_tag_from_redirect(QUrl("/d8349565/pdf-manage/releases/tag/v0.6.0")) == "v0.6.0"
    with pytest.raises(ValueError, match="暂未找到"):
        updates.release_tag_from_redirect(f"{APP_PROJECT_URL}/releases")
    for bad in (None, "", "https://evil.example/releases/tag/v1.0.0",
                f"{APP_PROJECT_URL}/releases/tag/v1.0.0?x=1",
                f"{APP_PROJECT_URL}/releases/tag/v1.0.0/../v2.0.0"):
        with pytest.raises(ValueError):
            updates.release_tag_from_redirect(bad)


def test_rate_limit_falls_back_to_release_redirect(checker):
    from PyQt6.QtCore import QUrl
    from PyQt6.QtNetwork import QNetworkRequest

    disposed = []
    head_urls = []

    def fake_head(request):
        head_urls.append(request.url().toString())
        attrs = {
            QNetworkRequest.Attribute.HttpStatusCodeAttribute: 302,
            QNetworkRequest.Attribute.RedirectionTargetAttribute: QUrl(f"{APP_PROJECT_URL}/releases/tag/v99999.0.0"),
        }
        return SimpleNamespace(
            bytesAvailable=lambda: 0,
            attribute=lambda key: attrs.get(key),
            error=lambda: QNetworkReply.NetworkError.NoError,
            deleteLater=lambda: disposed.append("head"),
            setReadBufferSize=lambda size: None,
            readyRead=SimpleNamespace(connect=lambda fn: None),
            finished=SimpleNamespace(connect=lambda fn: None),
        )

    checker._manager = SimpleNamespace(head=fake_head)
    checker._reply = SimpleNamespace(
        bytesAvailable=lambda: 0,
        attribute=lambda key: 403,
        error=lambda: QNetworkReply.NetworkError.ContentAccessDenied,
        deleteLater=lambda: disposed.append("api"),
    )
    checker.busy = True
    checker._finished()
    assert checker._fallback is True and checker.busy is True
    assert head_urls == [f"{APP_PROJECT_URL}/releases/latest"]
    assert disposed == ["api"]

    checker._finished()
    assert checker._fallback is False and checker.busy is False
    assert checker.latest_tag == "v99999.0.0"
    assert "发现新版本 v99999.0.0" in checker.message
    assert disposed == ["api", "head"]


def test_release_notes_are_optional_bounded_and_do_not_weaken_asset_validation():
    info = updates.release_info(release_payload(body="- 新增：软件内查看更新内容。", published_at="2026-10-26T12:21:34Z"))
    assert info.notes == "- 新增：软件内查看更新内容。"
    assert info.published_at == "2026-10-26T12:21:34Z"
    assert updates.release_info(release_payload(body=None, published_at=[])).notes == ""
    assert updates.release_info(release_payload(body={"html": "unexpected"})).notes == ""
    long = updates.release_info(release_payload(body="文" * (updates.MAX_NOTES_CHARS + 1)))
    assert "完整发布说明" in long.notes and len(long.notes) < updates.MAX_NOTES_CHARS + 100
    with pytest.raises(ValueError):
        updates.release_info(release_payload(body=info.notes, assets=[]))


def test_notes_cache_matches_its_tag_and_survives_failed_refresh(checker):
    checker._reply = SimpleNamespace(bytesAvailable=lambda: 0, attribute=lambda key: 200,
                                     error=lambda: QNetworkReply.NetworkError.NoError, deleteLater=lambda: None)
    checker._buffer.extend(release_payload(body="- 修复：更新窗口可读。", published_at="2026-10-26T12:21:34Z"))
    checker._finished()
    restored = updates.UpdateChecker(checker.settings)
    assert restored.release_notes == "- 修复：更新窗口可读。"
    assert restored.published_at == "2026-10-26T12:21:34Z"
    checker._reply = SimpleNamespace(bytesAvailable=lambda: 0, attribute=lambda key: 404,
                                     error=lambda: QNetworkReply.NetworkError.ContentNotFoundError, deleteLater=lambda: None)
    checker._finished()
    assert checker.error and checker.release_notes == restored.release_notes
    checker.settings.setValue("updates/latestTag", "v99999.0.1")
    mismatched = updates.UpdateChecker(checker.settings)
    assert mismatched.release_notes == "" and mismatched.published_at == ""


def test_redirect_fallback_never_attaches_old_notes_to_a_new_version(checker):
    from PyQt6.QtCore import QUrl
    from PyQt6.QtNetwork import QNetworkRequest

    checker.latest_tag = "v99998.0.0"
    checker.release_notes = "上一个版本的说明"
    checker.published_at = "2026-10-25T00:00:00Z"
    checker._fallback = True
    attrs = {
        QNetworkRequest.Attribute.HttpStatusCodeAttribute: 302,
        QNetworkRequest.Attribute.RedirectionTargetAttribute: QUrl(f"{APP_PROJECT_URL}/releases/tag/v99999.0.0"),
    }
    checker._reply = SimpleNamespace(bytesAvailable=lambda: 0, attribute=lambda key: attrs.get(key),
                                     error=lambda: QNetworkReply.NetworkError.NoError, deleteLater=lambda: None)
    checker._finished()
    assert checker.latest_tag == "v99999.0.0"
    assert checker.release_notes == "" and checker.published_at == ""
    assert updates.UpdateChecker(checker.settings).release_notes == ""


def test_release_entries_preserve_unfamiliar_copy_and_continuation_lines():
    from app.updateui import release_entries

    notes = "## 本次更新\n\n一段没有分类的说明。\n- 新增：第一行\n  补充条件。\n- 说明：需要组件。\n- 其他未分类内容"
    entries = release_entries(notes)
    assert ("新增", "第一行\n  补充条件。") in entries
    assert ("说明", "需要组件。") in entries
    assert "一段没有分类的说明。" in "\n".join(text for _, text in entries)
    assert ("", "其他未分类内容") in entries


def test_installed_release_notes_separate_reading_from_updating(checker, qapp, tmp_path, monkeypatch):
    from PyQt6.QtCore import QObject
    from PyQt6.QtWidgets import QLabel
    from app import __version__
    from app.updateui import UpdateDialog

    host = QObject()
    host.install_update = lambda _: pytest.fail("Reading notes must not install anything")
    checker.setParent(host)
    monkeypatch.setattr(updates, "installed_directory", lambda: tmp_path)
    checker.latest_tag = f"v{__version__}"
    checker.last_check_succeeded = True
    checker.release_notes = "- 新增：甲\n- 优化：乙\n- 修复：丙\n- 优化：丁\n- 说明：戊"
    dialog = UpdateDialog(checker)
    try:
        dialog.show()
        qapp.processEvents()
        badges = dialog.findChildren(QLabel, "releaseBadge")
        assert [badge.property("kind") for badge in badges] == ["新增", "优化", "修复"]
        assert [len(badge.parentWidget().findChildren(QLabel, "releaseEntry")) for badge in badges] == [1, 2, 1]
        assert dialog.close_button.isVisible() and dialog.gitee_button.isVisible()
        assert not dialog.footer_note.isVisible() and not dialog.github_button.isVisible()
        checker.latest_tag = "v99999.0.0"
        checker.changed.emit()
        assert not dialog.close_button.isVisible() and dialog.later_button.isVisible()
        assert dialog.github_button.isVisible() and dialog.footer_note.isVisible()
    finally:
        dialog.close()
        dialog.deleteLater()
        checker.setParent(None)


@pytest.mark.parametrize("source", [updates.GITEE_SOURCE, updates.GITHUB_SOURCE])
def test_installed_update_dialog_opens_the_gitee_release_for_manual_updates(checker, tmp_path, monkeypatch, source):
    from PyQt6.QtCore import QObject
    from app.release_mirror import gitee_releases_url
    from app.updateui import UpdateDialog

    host = QObject()
    host.install_update = lambda _: pytest.fail("Manual downloads must not launch an installer.")
    checker.setParent(host)
    monkeypatch.setattr(updates, "installed_directory", lambda: tmp_path)
    checker.release_source = checker._latest_tag_source = source
    checker.latest_tag = "v99999.0.0"
    opened = []
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    dialog = UpdateDialog(checker)
    try:
        assert dialog.gitee_button.text() == "Gitee 手动更新"
        dialog.gitee_button.click()
        expected = gitee_releases_url()
        if source == updates.GITEE_SOURCE:
            expected += f"/tag/{checker.latest_tag}"
        assert opened == [expected]
        assert checker.release_source == source
    finally:
        dialog.close()
        checker.setParent(None)


def test_portable_update_dialog_has_distinct_release_sources(checker, monkeypatch):
    from app.release_mirror import gitee_releases_url
    from app.updateui import UpdateDialog

    monkeypatch.setattr(updates, "installed_directory", lambda: None)
    checker.release_source = checker._latest_tag_source = updates.GITEE_SOURCE
    checker._github_page_uses_edge = False
    checker.latest_tag = "v99999.0.0"
    opened = []
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    dialog = UpdateDialog(checker)
    try:
        assert (dialog.github_button.text(), dialog.gitee_button.text()) == ("GitHub 下载", "Gitee 下载")
        dialog.github_button.click()
        dialog.gitee_button.click()
        assert opened == [updates.LATEST_RELEASE_URL, f"{gitee_releases_url()}/tag/{checker.latest_tag}"]
    finally:
        dialog.close()


def test_update_dialog_hides_mirror_shortcuts_and_renders_other_links_safely(checker, qapp, monkeypatch):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QLabel
    from app.release_mirror import OCR_NAME, gitee_download_url
    from app.updateui import UpdateDialog

    page = f"{APP_PROJECT_URL}/releases/tag/v1.5.3"
    ocr_url = gitee_download_url("v1.3.4", OCR_NAME)
    mirror_shortcuts = (
        f"[下载本版兼容的 OCR 包]({ocr_url})\n\n"
        f"[下载本版兼容的 OCR 增强包]({ocr_url})\n\n"
        f"[GitHub 正式发布]({page})\n\n"
    )
    checker.release_notes = mirror_shortcuts + (
        f"[版本迁移指南]({page})\n\n"
        f"- 新增：<b>正文</b>，[筛选结果]({page}?from=app&series=1) [本地文字](file:///note.txt)\n"
        f"- 说明：[使用指南]({page})。可以在此查看说明。"
    )
    opened = []
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    dialog = UpdateDialog(checker)
    dialog.show()
    qapp.processEvents()
    try:
        entries = dialog.findChildren(QLabel, "releaseEntry")
        assert all("GitHub 正式发布" not in label.text() and OCR_NAME not in label.text() for label in entries)
        standalone = next(label for label in entries if "版本迁移指南" in label.text())
        inline = next(label for label in entries if "筛选结果" in label.text())
        assert standalone.textFormat() == Qt.TextFormat.RichText and not standalone.openExternalLinks()
        assert "&lt;b&gt;正文&lt;/b&gt;" in inline.text()
        assert 'from=app&amp;series=1' in inline.text()
        assert 'href="file:' not in inline.text() and "[本地文字](file:///note.txt)" in inline.text()
        assert dialog.precautions_preview.text() == "使用指南。"
        assert not opened
        QTest.mouseClick(standalone, Qt.MouseButton.LeftButton, pos=QPoint(4, standalone.height() // 2))
        assert opened == [page]
        checker.release_notes = mirror_shortcuts
        checker.changed.emit()
        assert dialog.empty.isVisible() and dialog.scroll.isHidden()
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()


def test_update_dialog_reads_safe_text_and_recovers_between_states(checker, qapp):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QLabel
    from app.updateui import UpdateDialog

    checker.latest_tag = "v99999.0.0"
    checker.release_notes = '- 新增：<img src="file:///private.png">\n- 说明：需要独立组件。'
    checker.published_at = "2026-10-26T12:21:34Z"
    dialog = UpdateDialog(checker)
    dialog.show()
    qapp.processEvents()
    try:
        entries = dialog.findChildren(QLabel, "releaseEntry")
        assert all(label.textFormat() == Qt.TextFormat.PlainText for label in entries)
        assert any('file:///private.png' in label.text() for label in entries)
        assert dialog.scroll.isVisible() and not dialog.empty.isVisible()
        assert not dialog.precautions_body.isVisible()
        dialog.precautions_button.click()
        assert dialog.precautions_body.isVisible()
        checker.busy = True
        checker.changed.emit()
        assert dialog.scroll.isVisible() and not dialog.refresh_button.isEnabled()
        assert dialog.precautions_body.isVisible()
        checker.busy = False
        checker.error = "无法连接 GitHub"
        checker.changed.emit()
        assert dialog.error_label.isVisible() and "已保存" in dialog.error_label.text()
        checker.release_notes = ""
        checker.changed.emit()
        assert dialog.empty.isVisible() and "无法连接" in dialog.empty_detail.text()
        checker.busy = True
        checker.changed.emit()
        assert "正在获取" in dialog.empty_title.text()
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()


def test_open_update_dialog_follows_theme_without_losing_notes(checker, qapp):
    from app.themes import current_theme, theme_manager
    from app.updateui import UpdateDialog

    previous = current_theme().key
    checker.latest_tag = "v99999.0.0"
    checker.release_notes = "- 新增：更新内容。\n- 说明：保留完整使用限制。"
    dialog = UpdateDialog(checker)
    dialog.show()
    try:
        dialog.precautions_button.click()
        for key in ("night", "forest"):
            theme_manager().apply(key)
            assert current_theme().colors["surface"] in dialog.styleSheet()
            assert current_theme().colors["accent"] in dialog.styleSheet()
            assert dialog.precautions_button.isChecked()
            assert "保留完整使用限制" in dialog.precautions_preview.text()
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()
        theme_manager().apply(previous)

