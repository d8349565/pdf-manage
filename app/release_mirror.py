"""The signed stable catalog shared by the Windows updater and release tools."""
import base64
import hashlib
import json
import re
import zipfile
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

from app import APP_PROJECT_URL, APP_SLUG

GITEE_REPOSITORY = 'ldzfy/pdf-manage'
# Set to the release signer's RSA-3072 public modulus before enabling the mirror.
GITEE_SIGNING_MODULUS = ''
GITEE_HOST = 'gitee.com'
GITEE_CDN_HOST = 'foruda.gitee.com'
INDEX_BRANCH = 'zhixupdf-stable'
INDEX_NAME = 'stable.json'
CHECKSUMS_NAME = 'SHA256SUMS.txt'
INSTALLER_NAME = f'{APP_SLUG}-Setup.exe'
OCR_NAME = f'{APP_SLUG}-OCR-win-x64.zip'
PLATFORM = 'win_amd64'
OCR_COMPATIBILITY = (1, PLATFORM, '3.9.2', '1.23.2')
OCR_FIELDS = ('protocol', 'platform', 'rapidocr', 'onnxruntime')
MAX_RELEASES = 3
MAX_ASSET_BYTES = 100_000_000
MAX_CHECKSUM_BYTES = 64 * 1024
MAX_INDEX_RESPONSE = 1024 * 1024
MAX_NOTES_CHARS = 64 * 1024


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
            if archive.getinfo('manifest.json').file_size > MAX_INDEX_RESPONSE:
                raise ValueError('OCR manifest is too large')
            metadata = json.loads(archive.read('manifest.json'))
            if not isinstance(metadata, dict):
                raise ValueError('Invalid OCR manifest')
            return ocr_compatibility(metadata)
    except (zipfile.BadZipFile, KeyError, RuntimeError, RecursionError) as exc:
        raise ValueError('Invalid OCR manifest') from exc


def gitee_enabled():
    return (re.fullmatch(r'[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+', GITEE_REPOSITORY) is not None
            and re.fullmatch(r'[a-fA-F0-9]{768}', GITEE_SIGNING_MODULUS) is not None)


def gitee_releases_url():
    return f'https://{GITEE_HOST}/{GITEE_REPOSITORY}/releases'


def gitee_api_url():
    return f'https://{GITEE_HOST}/api/v5/repos/{GITEE_REPOSITORY}'


def index_url():
    return f'{gitee_api_url()}/contents/{INDEX_NAME}?ref={INDEX_BRANCH}'


def gitee_file_url(file):
    return f'{gitee_releases_url()}/download/{file.tag}/{quote(file.name)}'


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


def verify_signature(payload, signature):
    """Use Windows CNG to verify RSA-3072/PKCS#1 with SHA-256."""
    import ctypes as c
    import struct

    if not gitee_enabled() or len(signature) != 384 or not hasattr(c, 'WinDLL'):
        return False
    modulus = bytes.fromhex(GITEE_SIGNING_MODULUS)
    blob = struct.pack('<6I', 0x31415352, 3072, 3, len(modulus), 0, 0) + b'\x01\x00\x01' + modulus
    algorithm, key = c.c_void_p(), c.c_void_p()
    try:
        bcrypt = c.WinDLL('bcrypt')
        if bcrypt.BCryptOpenAlgorithmProvider(c.byref(algorithm), c.c_wchar_p('RSA'), None, 0):
            return False
        try:
            if bcrypt.BCryptImportKeyPair(algorithm, None, c.c_wchar_p('RSAPUBLICBLOB'), c.byref(key),
                                          blob, len(blob), 0):
                return False
            try:
                padding = c.c_wchar_p('SHA256')  # BCRYPT_PKCS1_PADDING_INFO has one LPCWSTR field.
                digest = hashlib.sha256(payload).digest()
                return bcrypt.BCryptVerifySignature(key, c.byref(padding), digest, len(digest),
                                                    signature, len(signature), 2) == 0
            finally:
                bcrypt.BCryptDestroyKey(key)
        finally:
            bcrypt.BCryptCloseAlgorithmProvider(algorithm, 0)
    except OSError:
        return False


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def index_payload(releases):
    from dataclasses import asdict

    return json_bytes({'schema': 1, 'project': GITEE_REPOSITORY, 'github': APP_PROJECT_URL, 'platform': PLATFORM,
                       'releases': [asdict(release) for release in releases]})


def signed_index(payload, signature):
    return json_bytes({'payload': base64.b64encode(payload).decode('ascii'),
                       'signature': base64.b64encode(signature).decode('ascii')})


def index_file(response):
    if len(response) > MAX_INDEX_RESPONSE:
        raise ValueError('Gitee catalog is too large')
    try:
        record = json.loads(response)
        if record['encoding'] != 'base64' or record.get('type') != 'file':
            raise ValueError('Invalid Gitee catalog response')
        return base64.b64decode(''.join(record['content'].splitlines()), validate=True)
    except (TypeError, AttributeError, KeyError, RecursionError) as exc:
        raise ValueError('Invalid Gitee catalog response') from exc


def catalog_file(record, name, tag=None):
    ref = ReleaseFile(record['tag'], record['name'], record['size'], record['sha256'])
    version(ref.tag)
    limit = MAX_CHECKSUM_BYTES if name == CHECKSUMS_NAME else MAX_ASSET_BYTES
    if (ref.name != name or tag is not None and ref.tag != tag or type(ref.size) is not int
            or not 0 < ref.size <= limit or not digest_valid(ref.sha256)):
        raise ValueError('Invalid Gitee catalog asset')
    return ref


def read_index(data):
    if len(data) > MAX_INDEX_RESPONSE:
        raise ValueError('Gitee catalog is too large')
    try:
        envelope = json.loads(data)
        payload = base64.b64decode(envelope['payload'], validate=True)
        signature = base64.b64decode(envelope['signature'], validate=True)
        if not verify_signature(payload, signature):
            raise ValueError('Gitee catalog signature is invalid')
        catalog = json.loads(payload)
        entries = catalog['releases']
        if (catalog['schema'] != 1 or catalog['project'] != GITEE_REPOSITORY or catalog['github'] != APP_PROJECT_URL
                or catalog['platform'] != PLATFORM
                or not isinstance(entries, list) or len(entries) > MAX_RELEASES):
            raise ValueError('Invalid Gitee catalog')
    except (TypeError, KeyError, RecursionError) as exc:
        raise ValueError('Invalid Gitee catalog') from exc
    releases = {}
    for row in entries:
        try:
            tag = row['tag']
            version(tag)
            if row.get('draft') or row.get('prerelease'):
                continue
            installer = catalog_file(row['installer'], INSTALLER_NAME, tag)
            portable = catalog_file(row['portable'], portable_name(tag), tag)
            ocr = catalog_file(row['ocr'], OCR_NAME)
            checksums = catalog_file(row['checksums'], CHECKSUMS_NAME, tag)
            compatibility = validate_ocr_compatibility(row['ocr_compatibility'])
            notes, date = row.get('notes', ''), row.get('published_at', '')
            if not isinstance(notes, str) or not isinstance(date, str):
                continue
        except (TypeError, KeyError, ValueError):
            continue  # Only completed stable entries can authorize a download.
        if tag in releases:
            raise ValueError('Duplicate release in Gitee catalog')
        releases[tag] = StableRelease(tag, installer, portable, ocr, checksums, compatibility,
                                      notes[:MAX_NOTES_CHARS], date[:40])
    return sorted(releases.values(), key=lambda release: version(release.tag), reverse=True)
