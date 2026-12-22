"""Copy a GitHub Release to the public Gitee mirror and verify its attachments."""
import argparse
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import APP_PROJECT_URL
from app import release_mirror as mirror

GITHUB_API = 'https://api.github.com/repos/' + APP_PROJECT_URL.split('github.com/', 1)[1]
GITHUB_CDN = {'release-assets.githubusercontent.com', 'objects.githubusercontent.com',
              'github-releases.githubusercontent.com'}
MAX_API_RESPONSE = 4 * 1024 * 1024
# New installations use this shared add-on. Older clients pin their own URL.
OCR_COMPATIBILITY_TAG = 'v1.6.1'
LEGACY_OCR_TAGS = ('v1.3.4', 'v1.6.0')


def protected_ocr_tags(target):
    return {OCR_COMPATIBILITY_TAG, *LEGACY_OCR_TAGS} - {target}


class ReleaseError(Exception):
    pass


class DownloadRedirect(HTTPRedirectHandler):
    max_redirections = 5

    def __init__(self, allowed):
        self.allowed = allowed

    def redirect_request(self, request, fp, code, message, headers, target):
        if not self.allowed or not self.allowed(target):
            raise ReleaseError('Rejected an unexpected download redirect.')
        return super().redirect_request(request, fp, code, message, headers, target)


def open_request(url, *, data=None, method='GET', headers=None, redirect=None):
    request = Request(url, data=data, method=method, headers={
        'User-Agent': 'ZhiXuPDF-release-sync', 'Accept-Encoding': 'identity', **(headers or {}),
    })
    return build_opener(ProxyHandler({}), DownloadRedirect(redirect)).open(request, timeout=45)


def api(url, *, method='GET', fields=None, data=None, content_type=None, github_token='', missing=False):
    headers = {'Accept': 'application/json'}
    if github_token:
        headers['Authorization'] = f'Bearer {github_token}'
    if fields is not None:
        data, content_type = urlencode(fields).encode(), 'application/x-www-form-urlencoded'
    if content_type:
        headers['Content-Type'] = content_type
    try:
        with open_request(url, data=data, method=method, headers=headers) as response:
            raw = response.read(MAX_API_RESPONSE + 1)
            if len(raw) > MAX_API_RESPONSE:
                raise ReleaseError('API response exceeded the size limit.')
            if missing and not raw.strip():
                return None, None
            return json.loads(raw), raw
    except HTTPError as exc:
        if missing and exc.code == 404:
            return None, None
        raise ReleaseError(f'{method} {urlsplit(url).path}: HTTP {exc.code}.') from None
    except (URLError, TimeoutError, ValueError, RecursionError, HTTPException):
        raise ReleaseError(f'{method} {urlsplit(url).path}: unreachable or invalid API response.') from None


def github_redirect(target):
    url = urlsplit(target)
    return (url.scheme == 'https' and url.port in (443, None) and url.hostname in GITHUB_CDN
            and url.username is None and url.password is None and not url.fragment)


def fetch(url, name, size_limit, digest=None, *, size=None, output=None, redirect=None):
    received = 0
    content = bytearray()
    hashed = hashlib.sha256()
    try:
        with open_request(url, redirect=redirect) as response:
            if response.status != 200 or response.headers.get_content_type() in ('text/html', 'application/xhtml+xml'):
                raise ReleaseError(f'{name}: server returned a web page or a non-200 response.')
            while chunk := response.read(256 * 1024):
                received += len(chunk)
                if received > size_limit or size is not None and received > size:
                    raise ReleaseError(f'{name}: download exceeded the expected size.')
                hashed.update(chunk)
                if output is None:
                    if size_limit <= mirror.MAX_CHECKSUM_BYTES:
                        content.extend(chunk)
                else:
                    output.write(chunk)
    except HTTPError as exc:
        raise ReleaseError(f'{name}: download returned HTTP {exc.code}.') from None
    except (URLError, TimeoutError, HTTPException):
        raise ReleaseError(f'{name}: download was interrupted or timed out.') from None
    checksum = hashed.hexdigest()
    if not received or size is not None and received != size or digest and checksum != digest:
        raise ReleaseError(f'{name}: downloaded bytes do not match the expected size or SHA-256.')
    return received, checksum, bytes(content)


def github_originals(tag, folder, token):
    def stable(version):
        row, _ = api(f'{GITHUB_API}/releases/tags/{version}', github_token=token)
        if row.get('tag_name') != version or row.get('prerelease') is not False or row.get('draft') is not False:
            raise ReleaseError(f'{version}: GitHub has no published stable Release for this tag.')
        return row

    release = stable(tag)
    names = (mirror.INSTALLER_NAME, mirror.portable_name(tag), mirror.OCR_NAME, mirror.CHECKSUMS_NAME)
    rows = {}
    for name in names:
        source = release
        # Never use the fallback to mask a damaged or incomplete current upload.
        if name == mirror.OCR_NAME and not any(item.get('name') == name for item in release['assets']):
            source = stable(OCR_COMPATIBILITY_TAG)
        assets = [item for item in source['assets'] if item.get('name') == name]
        limit = mirror.MAX_CHECKSUM_BYTES if name == mirror.CHECKSUMS_NAME else mirror.MAX_ASSET_BYTES
        if (len(assets) != 1 or assets[0].get('state') != 'uploaded'
                or type(assets[0].get('size')) is not int or not 0 < assets[0]['size'] <= limit):
            raise ReleaseError(f'{name}: missing, incomplete, or above the Gitee attachment limit.')
        rows[name] = source['tag_name'], assets[0]

    def original(name, expected=None):
        source_tag, row = rows[name]
        official = row.get('digest') or ''
        if official:
            if not official.startswith('sha256:') or not mirror.digest_valid(official[7:].lower()):
                raise ReleaseError(f'{name}: GitHub asset digest is invalid.')
            if expected and official[7:].lower() != expected:
                raise ReleaseError(f'{name}: GitHub API digest and SHA256SUMS.txt disagree.')
        url = f'{APP_PROJECT_URL}/releases/download/{source_tag}/{quote(name)}'
        with (folder / name).open('xb') as output:
            size, digest, _ = fetch(url, name, row['size'], expected or official[7:].lower(),
                                    size=row['size'], output=output, redirect=github_redirect)
        return mirror.ReleaseFile(source_tag, name, size, digest)

    checksums = original(mirror.CHECKSUMS_NAME)
    checksum_text = (folder / checksums.name).read_bytes()
    installer, portable, ocr = [original(name, mirror.checksum_from_text(checksum_text, name)) for name in names[:3]]
    compatibility = mirror.zip_ocr_compatibility(folder / ocr.name)
    if compatibility != mirror.OCR_COMPATIBILITY:
        raise ReleaseError(f'{ocr.tag}: incompatible shared OCR package.')
    notes = (release.get('body') or '').encode('utf-8')[:48 * 1024].decode('utf-8', 'ignore')
    return mirror.StableRelease(
        tag, installer, portable, ocr, checksums, compatibility,
        notes, (release.get('published_at') or '')[:40],
    )


def public_gitee_release(tag, *, missing=False):
    release, _ = api(f'{mirror.gitee_api_url()}/releases/tags/{tag}', missing=missing)
    if missing and (release is None or release == []):
        return None
    if not isinstance(release, dict) or release.get('tag_name') != tag or release.get('prerelease') is not False:
        raise ReleaseError(f'{tag}: Gitee Release is not the requested stable version.')
    return release


def require_matching_tag(tag):
    def commit(repository):
        ref = f'refs/tags/{tag}'
        result = subprocess.run(
            ['git', '-c', 'credential.helper=', 'ls-remote', '--exit-code', f'{repository}.git', ref, ref + '^{}'],
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'}, capture_output=True, text=True, timeout=30,
        )
        refs = {key: sha for sha, key in (line.split() for line in result.stdout.splitlines())}
        if result.returncode or ref not in refs:
            raise ReleaseError(f'{tag}: public Git tag is missing on {urlsplit(repository).hostname}.')
        return refs.get(ref + '^{}', refs[ref])

    gitee_project = f'https://{mirror.GITEE_HOST}/{mirror.GITEE_REPOSITORY}'
    github_commit = commit(APP_PROJECT_URL)
    if github_commit != commit(gitee_project):
        raise ReleaseError(f'{tag}: Gitee and GitHub tags point to different commits.')
    return github_commit


def public_gitee_releases():
    rows = []
    for page in range(1, 21):
        releases, _ = api(f'{mirror.gitee_api_url()}/releases?per_page=100&page={page}')
        if not isinstance(releases, list):
            raise ReleaseError('Invalid Gitee releases response.')
        rows.extend(releases)
        if len(releases) < 100:
            return rows
    raise ReleaseError('Gitee release list exceeded the page limit.')


def public_asset(release, file):
    if not release:
        return False
    matches = [row for row in release['assets'] if row.get('name') == file.name]
    if not matches:
        return False
    if len(matches) != 1 or matches[0].get('browser_download_url') != mirror.gitee_file_url(file):
        raise ReleaseError(f'{file.tag}/{file.name}: unexpected or duplicate Gitee download address.')
    return True


def verify_gitee_file(file):
    url = mirror.gitee_file_url(file)
    limit = mirror.MAX_CHECKSUM_BYTES if file.name == mirror.CHECKSUMS_NAME else mirror.MAX_ASSET_BYTES
    fetch(url, f'{file.tag}/{file.name}', limit, file.sha256, size=file.size,
          redirect=lambda target: mirror.gitee_redirect_allowed(target, url))


def existing_ocr(original, rows):
    from dataclasses import replace

    current = next((release for release in rows if release.get('tag_name') == original.tag), None)
    if current and current.get('prerelease') is not False:
        raise ReleaseError(f'{original.tag}: Gitee OCR cannot be taken from a pre-release.')
    if public_asset(current, original):
        verify_gitee_file(original)
        return original
    if original.tag == OCR_COMPATIBILITY_TAG:
        raise ReleaseError(f'{original.tag}: shared OCR attachment missing from Gitee.')
    compatibility = next((row for row in rows if row.get('tag_name') == OCR_COMPATIBILITY_TAG
                          and row.get('prerelease') is False and not row.get('draft')), None)
    candidate = replace(original, tag=OCR_COMPATIBILITY_TAG)
    if public_asset(compatibility, candidate):
        url = mirror.gitee_file_url(candidate)
        size, digest, _ = fetch(url, f'{candidate.tag}/{candidate.name}', mirror.MAX_ASSET_BYTES,
                                redirect=lambda target: mirror.gitee_redirect_allowed(target, url))
        if (size, digest) == (original.size, original.sha256):
            return candidate
    return original


def release_api_url(release_id):
    if type(release_id) is not int or release_id <= 0:
        raise ReleaseError('Invalid Gitee Release ID.')
    return f'{mirror.gitee_api_url()}/releases/{release_id}'


def upload_file(release_id, path, token):
    boundary = uuid4().hex
    headers = (f'--{boundary}\r\nContent-Disposition: form-data; name="access_token"\r\n\r\n{token}\r\n'
               f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
               'Content-Type: application/octet-stream\r\n\r\n')
    data = headers.encode() + path.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
    api(f'{release_api_url(release_id)}/attach_files', method='POST', data=data,
        content_type=f'multipart/form-data; boundary={boundary}')


def gitee_release_notes(release):
    notes = release.notes.rstrip()
    if release.ocr.tag != release.tag:
        notes += f'\n\n- 说明：兼容的离线 OCR 包可从 Gitee 的 {release.ocr.tag} 发行版下载。'
    return notes


def stage_release(release, folder, current, commit, token):
    if not token:
        raise ReleaseError('Pass the local GITEE_TOKEN to the release process environment.')
    if current is None:
        current, _ = api(f'{mirror.gitee_api_url()}/releases', method='POST', fields={
            'access_token': token, 'tag_name': release.tag, 'target_commitish': commit,
            'name': release.tag, 'body': gitee_release_notes(release), 'prerelease': 'false',
        })
        current.setdefault('assets', [])
    for file in (release.installer, release.portable, release.ocr, release.checksums):
        if file.tag == release.tag and not public_asset(current, file):
            upload_file(current['id'], folder / file.name, token)


def verify_staged(candidate):
    rows = {}
    for file in (candidate.installer, candidate.portable, candidate.ocr, candidate.checksums):
        if file.tag not in rows:
            rows[file.tag] = public_gitee_release(file.tag)
        if not public_asset(rows[file.tag], file):
            raise ReleaseError(f'{file.tag}/{file.name}: missing from the public Gitee Release.')
        verify_gitee_file(file)
        print(f'Verified {file.name}: {file.size:,} bytes, SHA-256 {file.sha256}')
    return rows[candidate.tag]['id']


def retention_releases(target, rows):
    target_version = mirror.version(target)
    if target_version < mirror.version(OCR_COMPATIBILITY_TAG):
        raise ReleaseError(f'{target}: retention cannot target versions before {OCR_COMPATIBILITY_TAG}.')
    stable = {}
    for row in rows:
        if row.get('prerelease') is not False or row.get('draft'):
            continue
        tag = row.get('tag_name')
        try:
            version = mirror.version(tag)
        except ValueError:
            continue
        if version > target_version:
            raise ReleaseError(f'{target}: newer Gitee Release {tag} already exists.')
        if tag in stable:
            raise ReleaseError(f'{tag}: duplicate Gitee Releases.')
        stable[tag] = row
    for protected in protected_ocr_tags(target):
        if protected not in stable:
            raise ReleaseError(f'{protected}: missing the protected OCR compatibility Release.')
    return stable


def prune_old_releases(tag, verified_id, token):
    if not token:
        raise ReleaseError('Pass the local GITEE_TOKEN to the release process environment.')
    stable = retention_releases(tag, public_gitee_releases())
    if stable.get(tag, {}).get('id') != verified_id:
        raise ReleaseError(f'{tag}: the verified Gitee Release changed before cleanup.')

    release_urls = {key: release_api_url(row['id']) for key, row in stable.items()}
    if len(set(release_urls.values())) != len(release_urls):
        raise ReleaseError('Duplicate Gitee Release IDs before cleanup.')
    auth = '?' + urlencode({'access_token': token})
    protected = protected_ocr_tags(tag)
    obsolete = []
    for version in sorted(protected):
        files_url = release_urls[version] + '/attach_files'
        attachments, _ = api(files_url + auth)
        old_names = {mirror.INSTALLER_NAME, mirror.portable_name(version), mirror.CHECKSUMS_NAME}
        allowed = old_names | {mirror.OCR_NAME}
        if (not isinstance(attachments, list) or any(
                not isinstance(file, dict) or file.get('name') not in allowed
                or type(file.get('id')) is not int or file['id'] <= 0 for file in attachments)
                or sum(file['name'] == mirror.OCR_NAME for file in attachments) != 1
                or len({file['id'] for file in attachments}) != len(attachments)):
            raise ReleaseError(f'{version}: unexpected attachments; cleanup stopped.')
        obsolete.extend((version, files_url, file) for file in attachments if file['name'] in old_names)

    for old_tag, url in release_urls.items():
        if old_tag != tag and old_tag not in protected:
            api(url + auth, method='DELETE', missing=True)
            print(f'Removed older Gitee Release {old_tag}.')
    for version, files_url, file in obsolete:
        api(f'{files_url}/{file["id"]}{auth}', method='DELETE', missing=True)
        print(f'Removed obsolete {version} attachment {file["name"]}.')

    remaining = retention_releases(tag, public_gitee_releases())
    if set(remaining) != {tag, *protected} or remaining[tag]['id'] != verified_id:
        raise ReleaseError('Gitee release list did not match the retention policy after cleanup.')
    for version in sorted(protected):
        files, _ = api(release_urls[version] + '/attach_files' + auth)
        if remaining[version]['id'] != stable[version]['id'] or [file.get('name') for file in files] != [mirror.OCR_NAME]:
            raise ReleaseError(f'{version}: expected only the protected OCR attachment.')
    print(f'{tag}: verified Gitee retention and protected OCR downloads.')


def sync(tag, github_token='', gitee_token='', *, prune=False):
    from dataclasses import replace

    mirror.version(tag)
    with tempfile.TemporaryDirectory(prefix='zhixupdf-gitee-') as directory:
        folder = Path(directory)
        candidate = github_originals(tag, folder, github_token)
        project, _ = api(mirror.gitee_api_url())
        if project.get('full_name') != mirror.GITEE_REPOSITORY or project.get('public') is not True:
            raise ReleaseError('The configured Gitee project is not publicly accessible.')
        commit = require_matching_tag(tag)
        rows = public_gitee_releases()
        if prune:
            retention_releases(tag, rows)
        # The first release of a new OCR build must publish its own attachment.
        if tag != OCR_COMPATIBILITY_TAG:
            candidate = replace(candidate, ocr=existing_ocr(candidate.ocr, rows))
        stage_release(candidate, folder, public_gitee_release(tag, missing=True), commit, gitee_token)
        verified_id = verify_staged(candidate)
        print(f'{tag}: verified the public Gitee Release attachments.')
        if prune:
            prune_old_releases(tag, verified_id, gitee_token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', required=True, help='the exact published GitHub tag, e.g. v1.3.1')
    parser.add_argument('--mode', choices=('stage',), help=argparse.SUPPRESS)
    parser.add_argument('--prune-old-releases', action='store_true',
                        help='after verification, keep the latest Gitee software release and the OCR compatibility package')
    args = parser.parse_args()
    try:
        sync(args.tag, os.getenv('GITHUB_TOKEN', ''), os.getenv('GITEE_TOKEN', ''), prune=args.prune_old_releases)
    except (ReleaseError, ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # Unexpected exceptions may carry subprocess output, URLs, or form data.
        sys.exit(str(exc) if isinstance(exc, ReleaseError) else 'Release sync failed while reading or verifying release data.')


if __name__ == '__main__':
    main()
