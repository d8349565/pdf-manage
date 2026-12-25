"""Translation providers, local preferences, and request validation."""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field, replace
from ipaddress import ip_address, ip_network
import re
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import uuid4

from PyQt6.QtCore import QSettings, QUrl

from app.i18n import current_language, mark_text, tr
from app.runtime import settings_lock
from app.translation import keystore


SETTINGS_PREFIX = 'translation/'
_LEGACY_KEY = SETTINGS_PREFIX + 'apiKeyProtected'
_SESSION_ONLY = SETTINGS_PREFIX + 'sessionOnlyKey'
_SERVICE_REVISION = SETTINGS_PREFIX + 'serviceRevision'
SELECTION_BAR_KEY = 'reading/showSelectionBar'
DEFAULT_SHOW_SELECTION_BAR = False
_READING_SWITCHES = {
    'auto_translate_selection': (SETTINGS_PREFIX + 'autoTranslateSelection', False),
    'show_selection_bar': (SELECTION_BAR_KEY, DEFAULT_SHOW_SELECTION_BAR),
    'show_bilingual': (SETTINGS_PREFIX + 'showBilingual', False),
    'skip_header_footer': (SETTINGS_PREFIX + 'skipHeaderFooter', True),
    'auto_translate_on_page_turn': (SETTINGS_PREFIX + 'autoTranslateOnPageTurn', False),
}
_READING_KEYS = {
    'target_language': SETTINGS_PREFIX + 'targetLanguage',
    'view_mode': SETTINGS_PREFIX + 'viewMode',
    **{field: key for field, (key, _default) in _READING_SWITCHES.items()},
}
_SECRET_QUERY_FIELDS = {'apikey', 'key', 'secret', 'token', 'accesstoken', 'auth', 'authorization', 'password', 'signature'}
DEFAULT_PROVIDER = 'deepseek'
COMPATIBLE_PROVIDER = 'custom'
DEEPSEEK_ENDPOINT = 'https://api.deepseek.com/chat/completions'
DEEPSEEK_MODELS = ('deepseek-flash', 'deepseek-v4-pro')
_LAN_NETWORKS = (
    ip_network('10.0.0.0/8'),
    ip_network('172.16.0.0/12'),
    ip_network('192.168.0.0/16'),
    ip_network('fc00::/7'),
)


@dataclass(frozen=True)
class ProviderPreset:
    key: str
    name: str
    endpoint: str
    model: str
    description: str
    console_url: str = ''


PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        key=DEFAULT_PROVIDER,
        name=mark_text('DeepSeek'),
        endpoint=DEEPSEEK_ENDPOINT,
        model=DEEPSEEK_MODELS[0],
        description=mark_text('DeepSeek 官方接口，默认使用 V4.1 Flash。'),
        console_url='https://platform.deepseek.com/api_keys',
    ),
    ProviderPreset(
        key=COMPATIBLE_PROVIDER,
        name=mark_text('OpenAI 兼容'),
        endpoint='',
        model='',
        description=mark_text('填写兼容 OpenAI Chat Completions 的接口地址。本机和局域网 IP 的 HTTP 地址可填写 API Key，其他地址带密钥须用 HTTPS。'),
    ),
)

PRESETS_BY_KEY = {preset.key: preset for preset in PRESETS}


TARGET_LANGUAGES: tuple[tuple[str, str, str], ...] = (
    ('zh-CN', mark_text('简体中文'), 'Simplified Chinese'),
    ('zh-TW', mark_text('繁體中文'), 'Traditional Chinese'),
    ('en', mark_text('英语'), 'English'),
    ('ja', mark_text('日语'), 'Japanese'),
    ('ko', mark_text('韩语'), 'Korean'),
    ('de', mark_text('德语'), 'German'),
    ('fr', mark_text('法语'), 'French'),
    ('es', mark_text('西班牙语'), 'Spanish'),
)
TARGET_LANGUAGE_MAP = {code: (label, english_name) for code, label, english_name in TARGET_LANGUAGES}


def default_target_language() -> str:
    lang = current_language()
    return lang if lang in TARGET_LANGUAGE_MAP else 'zh-CN'


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    lowered = host.strip().lower().strip('[]')
    return lowered in ('127.0.0.1', 'localhost', '::1')


def _is_lan_ip(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in _LAN_NETWORKS)


def normalize_endpoint(raw: str) -> str:
    """Accept base URLs (e.g. https://api.deepseek.com or .../v1) and normalize to chat/completions."""
    value = (raw or '').strip()
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if not parsed.scheme or not parsed.netloc:
        return value
    path = parsed.path.rstrip('/')
    if not path:
        path = '/chat/completions' if parsed.hostname == 'api.deepseek.com' else '/v1/chat/completions'
    elif re.search(r'/v[0-9]+$', path):
        path += '/chat/completions'
    return parsed._replace(path=path).geturl()


def endpoint_origin(raw: str) -> tuple[str, str, int] | None:
    url = QUrl((raw or '').strip(), QUrl.ParsingMode.StrictMode)
    scheme, host = url.scheme(), url.host()
    if not url.isValid() or not host or '@' in url.authority() or url.hasFragment():
        return None
    port = url.port(443 if scheme == 'https' else 80)
    return scheme, host, port


def _is_deepseek_chat_endpoint(url: str) -> bool:
    if endpoint_origin(url) != ('https', 'api.deepseek.com', 443):
        return False
    parsed = urlsplit(url)
    return parsed.path in ('/chat/completions', '/v1/chat/completions') and not parsed.query


def validate_endpoint(raw: str, *, provider: str = COMPATIBLE_PROVIDER) -> tuple[str, bool]:
    """Return (normalized_url, is_loopback). Raise ValueError for invalid endpoints."""
    normalized = normalize_endpoint(raw)
    if not normalized:
        raise ValueError(tr('请填写接口地址。'))
    origin = endpoint_origin(raw)
    if origin is None:
        raise ValueError(tr('接口地址格式无效，请检查是否包含完整域名或本机地址。'))
    if any(name.casefold().replace('-', '').replace('_', '') in _SECRET_QUERY_FIELDS
           for name, _ in parse_qsl(urlsplit(normalized).query, keep_blank_values=True)):
        raise ValueError(tr('请把密钥填在 API Key 输入框。'))
    if provider == DEFAULT_PROVIDER:
        if not _is_deepseek_chat_endpoint(normalized):
            raise ValueError(tr('其他服务地址请填写在“OpenAI 兼容”中。'))
        return DEEPSEEK_ENDPOINT, False
    scheme, host, _ = origin
    local = is_loopback_host(host)
    if scheme == 'https':
        return normalized, local
    if scheme == 'http' and (local or _is_lan_ip(host)):
        return normalized, local
    raise ValueError(tr('本机和局域网 IP 地址可使用 http://。其他接口请使用 https://。'))


def validate_api_key(api_key: str, endpoint: str, model: str) -> None:
    key = api_key.strip()
    if not key:
        return
    scheme, host, _ = endpoint_origin(endpoint) or ('', '', 0)
    if scheme != 'https' and not (scheme == 'http' and (is_loopback_host(host) or _is_lan_ip(host))):
        raise ValueError(tr('使用 API Key 时，请填写本机或局域网 HTTP 地址，或 HTTPS 接口地址。'))
    if key in unquote(endpoint) or key in model:
        raise ValueError(tr('请把密钥填在 API Key 输入框。'))
    if any(not 32 < ord(character) < 127 for character in key):
        raise ValueError(tr('API Key 包含空格或无效字符。'))


@dataclass(frozen=True)
class TranslationSettings:
    provider: str = DEFAULT_PROVIDER
    endpoint: str = PRESETS_BY_KEY[DEFAULT_PROVIDER].endpoint
    model: str = PRESETS_BY_KEY[DEFAULT_PROVIDER].model
    api_key: str = field(default='', repr=False)
    session_only_key: bool = True
    privacy_accepted: bool = False
    target_language: str = 'zh-CN'
    view_mode: str = 'side'  # 'side' | 'overlay'
    auto_translate_selection: bool = False
    show_selection_bar: bool = DEFAULT_SHOW_SELECTION_BAR
    show_bilingual: bool = False
    skip_header_footer: bool = True
    auto_translate_on_page_turn: bool = False
    online_selection_context: bool = False
    service_revision: str = field(default='', repr=False, compare=False)
    key_read_failed: bool = field(default=False, repr=False, compare=False)

    @property
    def use_selection_context(self) -> bool:
        return self.is_local or (self.privacy_accepted and self.online_selection_context)

    @property
    def is_local(self) -> bool:
        try:
            _, local = validate_endpoint(self.endpoint, provider=self.provider)
            return local
        except ValueError:
            return False

    @property
    def requires_key(self) -> bool:
        return self.provider == DEFAULT_PROVIDER or endpoint_origin(self.endpoint) == ('https', 'api.openai.com', 443)

    @property
    def missing_required_key(self) -> bool:
        return self.requires_key and not self.api_key.strip() and not self.key_read_failed

    @property
    def is_ready(self) -> bool:
        try:
            _, local = validate_endpoint(self.endpoint, provider=self.provider)
            validate_api_key(self.api_key, self.endpoint, self.model)
        except ValueError:
            return False
        if not self.model.strip():
            return False
        if self.missing_required_key:
            return False
        if not local and not self.privacy_accepted:
            return False
        return True

    @property
    def show_translation_buttons(self) -> bool:
        return self.is_ready and not self.key_read_failed

    @property
    def needs_api_key(self) -> bool:
        return self.privacy_accepted and self.missing_required_key

    @property
    def provider_label(self) -> str:
        preset = PRESETS_BY_KEY.get(self.provider)
        return preset.name if preset else self.provider

    @property
    def cache_signature(self) -> tuple[str, str, str, str]:
        return (self.provider, normalize_endpoint(self.endpoint), self.model.strip(), self.target_language)

    @property
    def credential_recipient(self) -> str:
        origin = endpoint_origin(self.endpoint)
        if origin is None:
            return ''
        scheme, host, port = origin
        return f'{self.provider} {scheme}://{host}:{port}'


def show_selection_bar_enabled(qsettings) -> bool:
    return qsettings.value(SELECTION_BAR_KEY, DEFAULT_SHOW_SELECTION_BAR, type=bool)


def service_revision(qsettings) -> str:
    qsettings.sync()
    return qsettings.value(_SERVICE_REVISION, '', type=str)


def require_current_service(qsettings, config: TranslationSettings) -> None:
    revision = service_revision(qsettings)
    if qsettings.status() != QSettings.Status.NoError:
        raise ValueError(tr('无法读取翻译授权，请稍后重试。'))
    if revision != config.service_revision:
        raise ValueError(tr('翻译设置已在其他窗口更改，请重新打开“翻译设置”后再试。'))


def _reading_values(qsettings) -> dict:
    target_language = qsettings.value(_READING_KEYS['target_language'], '', type=str)
    view_mode = qsettings.value(_READING_KEYS['view_mode'], 'side', type=str)
    return dict(
        target_language=target_language if target_language in TARGET_LANGUAGE_MAP else default_target_language(),
        view_mode=view_mode if view_mode in ('side', 'overlay') else 'side',
        **{field: qsettings.value(key, default, type=bool) for field, (key, default) in _READING_SWITCHES.items()},
    )


def load_settings(qsettings, *, runtime_key: str = '', migrate_legacy: bool = True) -> TranslationSettings:
    revision = service_revision(qsettings)
    stored_provider = str(qsettings.value(SETTINGS_PREFIX + 'provider', DEFAULT_PROVIDER) or DEFAULT_PROVIDER)
    provider = stored_provider if stored_provider in PRESETS_BY_KEY else COMPATIBLE_PROVIDER
    preset = PRESETS_BY_KEY[provider]
    endpoint = str(qsettings.value(SETTINGS_PREFIX + 'endpoint', preset.endpoint) or preset.endpoint).strip()
    model = str(qsettings.value(SETTINGS_PREFIX + 'model', preset.model) or preset.model).strip()
    if provider == DEFAULT_PROVIDER:
        if _is_deepseek_chat_endpoint(normalize_endpoint(endpoint)):
            endpoint = DEEPSEEK_ENDPOINT
            if model not in DEEPSEEK_MODELS:
                model = DEEPSEEK_MODELS[0]
        else:
            provider = COMPATIBLE_PROVIDER
    session_only = qsettings.value(_SESSION_ONLY, not qsettings.contains(_LEGACY_KEY), type=bool)
    privacy = qsettings.value(SETTINGS_PREFIX + 'privacyAccepted', False, type=bool)
    config = TranslationSettings(
        provider=provider,
        endpoint=endpoint,
        model=model,
        api_key=runtime_key,
        session_only_key=session_only,
        privacy_accepted=privacy and stored_provider == provider,
        online_selection_context=privacy and stored_provider == provider and qsettings.value(
            SETTINGS_PREFIX + 'onlineSelectionContext', False, type=bool),
        service_revision=revision,
        **_reading_values(qsettings),
    )
    if session_only or not config.credential_recipient:
        return config
    profile = qsettings.fileName()
    # A retired preset's key can only be recovered from its original provider
    # and origin. Save will bind it to the compatible preset at the same origin.
    recipient = replace(config, provider=stored_provider).credential_recipient
    key = keystore.read_key(profile, recipient)
    if key is None:
        # Don't migrate an old credential over one we couldn't read.
        return replace(config, key_read_failed=True)
    if key:
        return replace(config, api_key=key, privacy_accepted=privacy)
    if not migrate_legacy:
        return config
    legacy = keystore.read_legacy_key(str(qsettings.value(_LEGACY_KEY, '') or ''))
    if not legacy:
        return config
    try:
        with settings_lock(qsettings, 'translation'):
            require_current_service(qsettings, config)
            migrated = keystore.write_key(profile, recipient, legacy)
            if migrated:
                revision = uuid4().hex
                qsettings.remove(_LEGACY_KEY)
                qsettings.setValue(SETTINGS_PREFIX + 'privacyAccepted', False)
                qsettings.setValue(_SERVICE_REVISION, revision)
                qsettings.sync()
    except (OSError, ValueError):
        return replace(config, api_key='', privacy_accepted=False)
    return replace(config, api_key=legacy, privacy_accepted=False, session_only_key=not migrated,
                   service_revision=revision)


def save_settings(qsettings, config: TranslationSettings, *, update_key: bool = True,
                  reading_fields: Collection[str] | None = None) -> TranslationSettings:
    with settings_lock(qsettings, 'translation'):
        if update_key:
            require_current_service(qsettings, config)
        else:
            qsettings.sync()
        return _write_settings(qsettings, config, update_key=update_key, reading_fields=reading_fields)


def _save_key(qsettings, config: TranslationSettings) -> TranslationSettings:
    profile = qsettings.fileName()
    had_saved = not qsettings.value(_SESSION_ONLY, True, type=bool)
    if config.key_read_failed and not config.api_key and not config.session_only_key:
        # An unreadable field isn't a request to delete the credential.
        restored = keystore.read_key(profile, config.credential_recipient)
        if not restored:
            return config
        validate_api_key(restored, config.endpoint, config.model)
        return replace(config, api_key=restored, key_read_failed=False)

    if config.session_only_key or not config.api_key:
        if had_saved and not keystore.clear_key(profile):
            raise ValueError(tr('无法清除 Windows 中已保存的 API Key。请重试。'))
        return replace(config, session_only_key=True, key_read_failed=False)

    recipient = config.credential_recipient
    previous = keystore.read_key(profile, recipient) if had_saved else ''
    if previous == config.api_key or keystore.write_key(profile, recipient, config.api_key):
        return replace(config, key_read_failed=False)
    if previous != '':
        raise ValueError(tr('无法更新已保存的 API Key，原密钥已保留。请重试。'))
    return replace(config, session_only_key=True, key_read_failed=False)


def _write_settings(qsettings, config: TranslationSettings, *, update_key: bool,
                    reading_fields: Collection[str] | None) -> TranslationSettings:
    normalized_endpoint = normalize_endpoint(config.endpoint) if config.endpoint.strip() else ''
    saved = replace(config, endpoint=normalized_endpoint, model=config.model.strip(), api_key=config.api_key.strip())
    if update_key:
        if saved.endpoint or saved.provider == DEFAULT_PROVIDER:
            endpoint, _ = validate_endpoint(saved.endpoint, provider=saved.provider)
            saved = replace(saved, endpoint=endpoint)
        validate_api_key(saved.api_key, saved.endpoint, saved.model)
        saved = _save_key(qsettings, saved)
        if not saved.key_read_failed:
            qsettings.remove(_LEGACY_KEY)
        qsettings.setValue(_SESSION_ONLY, saved.session_only_key)
        qsettings.setValue(SETTINGS_PREFIX + 'provider', saved.provider)
        qsettings.setValue(SETTINGS_PREFIX + 'endpoint', saved.endpoint)
        qsettings.setValue(SETTINGS_PREFIX + 'model', saved.model)
        qsettings.setValue(SETTINGS_PREFIX + 'privacyAccepted', saved.privacy_accepted)
        qsettings.setValue(SETTINGS_PREFIX + 'onlineSelectionContext', saved.online_selection_context and saved.privacy_accepted)
        saved = replace(saved, service_revision=uuid4().hex)
        qsettings.setValue(_SERVICE_REVISION, saved.service_revision)
    for field in _READING_KEYS if reading_fields is None else reading_fields:
        qsettings.setValue(_READING_KEYS[field], getattr(saved, field))
    qsettings.sync()
    if qsettings.status() != QSettings.Status.NoError:
        raise ValueError(tr('无法保存设置，请检查当前用户的写入权限。'))
    return replace(saved, **_reading_values(qsettings))
