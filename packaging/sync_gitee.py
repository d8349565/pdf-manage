"""Stage or promote a GitHub Release on the confirmed public Gitee mirror."""
import argparse
import base64
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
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
    release, _ = api(f'{GITHUB_API}/releases/tags/{tag}', github_token=token)
    if release.get('tag_name') != tag or release.get('prerelease') is not False or release.get('draft') is not False:
        raise ReleaseError(f'{tag}: GitHub has no published stable Release for this tag.')
    names = (mirror.INSTALLER_NAME, mirror.portable_name(tag), mirror.OCR_NAME, mirror.CHECKSUMS_NAME)
    rows = {}
    for name in names:
        assets = [item for item in release['assets'] if item.get('name') == name and item.get('state') == 'uploaded']
        limit = mirror.MAX_CHECKSUM_BYTES if name == mirror.CHECKSUMS_NAME else mirror.MAX_ASSET_BYTES
        if len(assets) != 1 or type(assets[0].get('size')) is not int or not 0 < assets[0]['size'] <= limit:
            raise ReleaseError(f'{name}: missing, incomplete, or above the Gitee attachment limit.')
        rows[name] = assets[0]

    def original(name, expected=None):
        row = rows[name]
        official = row.get('digest') or ''
        if official:
            if not official.startswith('sha256:') or not mirror.digest_valid(official[7:].lower()):
                raise ReleaseError(f'{name}: GitHub asset digest is invalid.')
            if expected and official[7:].lower() != expected:
                raise ReleaseError(f'{name}: GitHub API digest and SHA256SUMS.txt disagree.')
        url = f'{APP_PROJECT_URL}/releases/download/{tag}/{quote(name)}'
        with (folder / name).open('xb') as output:
            size, digest, _ = fetch(url, name, row['size'], expected or official[7:].lower(),
                                    size=row['size'], output=output, redirect=github_redirect)
        return mirror.ReleaseFile(tag, name, size, digest)

    checksums = original(mirror.CHECKSUMS_NAME)
    checksum_text = (folder / checksums.name).read_bytes()
    installer, portable, ocr = [original(name, mirror.checksum_from_text(checksum_text, name)) for name in names[:3]]
    notes = (release.get('body') or '').encode('utf-8')[:48 * 1024].decode('utf-8', 'ignore')
    return mirror.StableRelease(
        tag, installer, portable, ocr, checksums, mirror.zip_ocr_compatibility(folder / ocr.name),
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


def existing_ocr(original, rows, catalog):
    from dataclasses import replace

    current = next((release for release in rows if release.get('tag_name') == original.tag), None)
    if current and current.get('prerelease') is not False:
        raise ReleaseError(f'{original.tag}: Gitee OCR cannot be taken from a pre-release.')
    if public_asset(current, original):
        verify_gitee_file(original)
        return original
    known = next((release.ocr for release in catalog if release.ocr.sha256 == original.sha256), None)
    if known:
        record = public_gitee_release(known.tag)
        if not public_asset(record, known):
            raise ReleaseError(f'{known.tag}: referenced OCR attachment is missing.')
        return known
    for release in rows:
        try:
            tag = release.get('tag_name')
            mirror.version(tag)
        except ValueError:
            continue
        candidate = replace(original, tag=tag)
        if release.get('prerelease') is not False or not public_asset(release, candidate):
            continue
        url = mirror.gitee_file_url(candidate)
        size, digest, _ = fetch(url, f'{tag}/{candidate.name}', mirror.MAX_ASSET_BYTES,
                                redirect=lambda target: mirror.gitee_redirect_allowed(target, url))
        if (size, digest) == (original.size, original.sha256):
            return candidate
    return original


def upload_file(release_id, path, token):
    if type(release_id) is not int or release_id <= 0:
        raise ReleaseError('Invalid Gitee Release ID.')
    boundary = uuid4().hex
    headers = (f'--{boundary}\r\nContent-Disposition: form-data; name="access_token"\r\n\r\n{token}\r\n'
               f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
               'Content-Type: application/octet-stream\r\n\r\n')
    data = headers.encode() + path.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
    api(f'{mirror.gitee_api_url()}/releases/{release_id}/attach_files', method='POST', data=data,
        content_type=f'multipart/form-data; boundary={boundary}')


def stage_release(release, folder, current, commit, token):
    if not token:
        raise ReleaseError('GITEE_TOKEN must be configured in CI Secrets.')
    if current is None:
        notes = release.notes
        if release.ocr.tag != release.tag:
            notes += f'\n\n[下载本版兼容的 OCR 增强包]({mirror.gitee_file_url(release.ocr)})'
        notes += f'\n\n[GitHub 正式发布]({APP_PROJECT_URL}/releases/tag/{release.tag})'
        current, _ = api(f'{mirror.gitee_api_url()}/releases', method='POST', fields={
            'access_token': token, 'tag_name': release.tag, 'target_commitish': commit,
            'name': release.tag, 'body': notes, 'prerelease': 'false',
        })
        current.setdefault('assets', [])
    for file in (release.installer, release.portable, release.ocr, release.checksums):
        if file.tag == release.tag and not public_asset(current, file):
            upload_file(current['id'], folder / file.name, token)


def previous_index():
    # Anonymous read verifies public visibility. An existing bad signature is a hard stop.
    record, raw = api(mirror.index_url(), missing=True)
    if record is None or record == []:  # Gitee can return 200 with [] for a missing file.
        return [], ''
    identity = record.get('sha', '')
    if not re.fullmatch('[0-9a-f]{40}', identity):
        raise ReleaseError('Invalid Gitee catalog blob SHA.')
    return mirror.read_index(mirror.index_file(raw)), identity


def sign(payload, signing_key):
    if not signing_key:
        raise ReleaseError('GITEE_RELEASE_SIGNING_KEY must be configured in CI Secrets.')
    with tempfile.TemporaryDirectory(prefix='zhixupdf-sign-') as folder:
        directory = Path(folder)
        key, document = directory / 'signing-key.pem', directory / 'catalog.json'
        key.write_text(signing_key, encoding='utf-8')
        document.write_bytes(payload)
        result = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', str(key), str(document)],
                                capture_output=True, timeout=30)
        if result.returncode or not mirror.verify_signature(payload, result.stdout):
            raise ReleaseError('Signing failed or the CI key does not match the embedded public key.')
        return result.stdout


def verify_staged(candidate):
    rows = {}
    for file in (candidate.installer, candidate.portable, candidate.ocr, candidate.checksums):
        if file.tag not in rows:
            rows[file.tag] = public_gitee_release(file.tag)
        if not public_asset(rows[file.tag], file):
            raise ReleaseError(f'{file.tag}/{file.name}: missing from the public Gitee Release.')
        verify_gitee_file(file)
        print(f'Verified {file.name}: {file.size:,} bytes, SHA-256 {file.sha256}')


def promote(tag, releases, previous, blob_sha, token, signing_key):
    if releases == previous:
        print('The verified stable catalog already contains this Release.')
        return
    if not mirror.gitee_enabled() or not token:
        raise ReleaseError('Promotion needs the pinned public key and GITEE_TOKEN in CI Secrets.')
    branch, _ = api(f'{mirror.gitee_api_url()}/branches/{mirror.INDEX_BRANCH}', missing=True)
    if branch is None:
        raise ReleaseError(f'Create the dedicated public Gitee branch {mirror.INDEX_BRANCH} first.')
    payload = mirror.index_payload(releases)
    document = mirror.signed_index(payload, sign(payload, signing_key))
    if mirror.read_index(document) != releases:
        raise ReleaseError('The signed candidate catalog failed validation.')
    fields = {'access_token': token, 'branch': mirror.INDEX_BRANCH, 'message': f'Publish verified Release {tag}',
              'content': base64.b64encode(document).decode('ascii')}
    if blob_sha:
        fields['sha'] = blob_sha
    # The single create/update is the only write to the catalog and the last write in the run.
    api(f'{mirror.gitee_api_url()}/contents/{mirror.INDEX_NAME}', method='PUT' if blob_sha else 'POST',
        fields=fields)
    print(f'Published verified stable catalog for {tag}.')


def retention_report(rows, releases):
    keep = {release.tag for release in releases}
    ocr_refs = {release.ocr.tag for release in releases}
    print(f'Installer/portable retention: {", ".join(sorted(keep, key=mirror.version, reverse=True))}')
    print(f'OCR locations still referenced: {", ".join(sorted(ocr_refs, key=mirror.version, reverse=True))}')
    if len(keep) < mirror.MAX_RELEASES:
        return
    oldest = min(map(mirror.version, keep))
    for row in rows:
        tag = row.get('tag_name')
        try:
            allowed = (mirror.INSTALLER_NAME, mirror.portable_name(tag))
        except ValueError:
            continue
        if mirror.version(tag) < oldest and row.get('prerelease') is False:
            for file in row['assets']:
                if file.get('name') in allowed:
                    print(f'Candidate for manual cleanup: {tag}/{file["name"]}')


def sync(tag, mode, github_token='', gitee_token='', signing_key=''):
    from dataclasses import replace

    mirror.version(tag)
    with tempfile.TemporaryDirectory(prefix='zhixupdf-gitee-') as directory:
        folder = Path(directory)
        candidate = github_originals(tag, folder, github_token)
        project, _ = api(mirror.gitee_api_url())
        if project.get('full_name') != mirror.GITEE_REPOSITORY or project.get('public') is not True:
            raise ReleaseError('The configured Gitee project is not publicly accessible.')
        commit = require_matching_tag(tag)
        previous, blob_sha = previous_index()
        rows = public_gitee_releases()
        candidate = replace(candidate, ocr=existing_ocr(candidate.ocr, rows, previous))
        if mode == 'stage':
            stage_release(candidate, folder, public_gitee_release(tag, missing=True), commit, gitee_token)
        verify_staged(candidate)
        if mode == 'publish':
            by_tag = {release.tag: release for release in previous}
            by_tag[tag] = candidate
            releases = sorted(by_tag.values(), key=lambda value: mirror.version(value.tag), reverse=True)[:mirror.MAX_RELEASES]
            if candidate not in releases:
                raise ReleaseError(f'{tag}: older than the retained stable versions. The catalog was not changed.')
            promote(tag, releases, previous, blob_sha, gitee_token, signing_key)
            retention_report(rows, releases)
        else:
            print('Assets verified. The stable catalog has not been changed.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', required=True, help='the exact published GitHub tag, e.g. v1.3.1')
    parser.add_argument('--mode', default='stage', choices=('stage', 'publish'),
                        help='stage and verify assets, or publish the catalog after Windows acceptance')
    args = parser.parse_args()
    try:
        sync(args.tag, args.mode, os.getenv('GITHUB_TOKEN', ''), os.getenv('GITEE_TOKEN', ''),
             os.getenv('GITEE_RELEASE_SIGNING_KEY', ''))
    except (ReleaseError, ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # Unexpected exceptions may carry subprocess output, URLs, or form data.
        sys.exit(str(exc) if isinstance(exc, ReleaseError) else 'Release sync failed while reading or verifying release data.')


if __name__ == '__main__':
    main()
