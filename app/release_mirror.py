"""Gitee release URLs and package integrity checks shared by the updater and release tools."""
import json
import re
import zipfile
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

from app import APP_SLUG

GITEE_REPOSITORY = 'ldzfy/pdf-manage'
GITEE_HOST = 'gitee.com'
GITEE_CDN_HOST = 'foruda.gitee.com'
CHECKSUMS_NAME = 'SHA256SUMS.txt'
INSTALLER_NAME = f'{APP_SLUG}-Setup.exe'
OCR_NAME = f'{APP_SLUG}-OCR-win-x64.zip'
PLATFORM = 'win_amd64'
OCR_COMPATIBILITY = (1, PLATFORM, '3.9.2', '1.23.2')
OCR_FIELDS = ('protocol', 'platform', 'rapidocr', 'onnxruntime')
MAX_ASSET_BYTES = 100_000_000
MAX_CHECKSUM_BYTES = 64 * 1024
MAX_OCR_MANIFEST_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ReleaseFile:
    tag: str
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class StableRelease:
    tag: str
    installer: ReleaseFile
    portable: ReleaseFile
    ocr: ReleaseFile
    checksums: ReleaseFile
    ocr_compatibility: tuple[int, str, str, str]
    notes: str = ''
    published_at: str = ''


def version(tag):
    if not isinstance(tag, str) or not re.fullmatch(r'v(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}', tag):
        raise ValueError('Invalid stable release tag')
    return tuple(map(int, tag[1:].split('.')))


def portable_name(tag):
    version(tag)
    return f'{APP_SLUG}-Portable-{tag}.zip'


def digest_valid(value):
    return isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value) is not None


def checksum_from_text(data, name):
    matches = [line.split(None, 1)[0].lower() for line in data.decode('utf-8-sig').splitlines()
               if re.fullmatch(r'[a-fA-F0-9]{64}[ \t]+\*?' + re.escape(name), line)]
    if len(matches) != 1:
        raise ValueError(f'Missing or ambiguous SHA-256 for {name}')
    return matches[0]


def ocr_compatibility(metadata):
    values = tuple(metadata.get(field) for field in OCR_FIELDS)
    return validate_ocr_compatibility(values)


def validate_ocr_compatibility(values):
    if (not isinstance(values, (tuple, list)) or len(values) != len(OCR_FIELDS)
            or type(values[0]) is not int or values[0] < 1 or values[1] != PLATFORM
            or any(not isinstance(item, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+){2}', item)
                   for item in values[2:])):
        raise ValueError('Invalid Windows x64 OCR compatibility')
    return tuple(values)


def zip_ocr_compatibility(path):
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.getinfo('manifest.json').file_size > MAX_OCR_MANIFEST_BYTES:
                raise ValueError('OCR manifest is too large')
            metadata = json.loads(archive.read('manifest.json'))
            if not isinstance(metadata, dict):
                raise ValueError('Invalid OCR manifest')
            return ocr_compatibility(metadata)
    except (zipfile.BadZipFile, KeyError, RuntimeError, RecursionError) as exc:
        raise ValueError('Invalid OCR manifest') from exc


def gitee_releases_url():
    return f'https://{GITEE_HOST}/{GITEE_REPOSITORY}/releases'


def gitee_api_url():
    return f'https://{GITEE_HOST}/api/v5/repos/{GITEE_REPOSITORY}'


def gitee_download_url(tag, name):
    return f'{gitee_releases_url()}/download/{tag}/{quote(name)}'


def gitee_file_url(file):
    return gitee_download_url(file.tag, file.name)


def gitee_redirect_allowed(target, original):
    try:
        url = urlsplit(target)
        if (url.scheme != 'https' or url.port not in (443, None) or url.username is not None
                or url.password is not None or url.fragment):
            return False
        name = unquote(urlsplit(original).path.rsplit('/', 1)[-1])
        path = unquote(url.path)
        if url.hostname == GITEE_HOST:
            return (target == original or not url.query and re.fullmatch(
                rf'/{re.escape(GITEE_REPOSITORY)}/attach_files/[0-9]+/download/{re.escape(name)}', path) is not None)
        # Gitee normalizes release filenames to lowercase on Foruda.
        return (url.hostname == GITEE_CDN_HOST
                and re.fullmatch(rf'/attach_file/[0-9]+/{re.escape(name.lower())}', path.lower()) is not None)
    except ValueError:
        return False
