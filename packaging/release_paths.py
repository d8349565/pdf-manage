"""Local Windows distribution layout. Only verified final files leave .stage."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import APP_IS_PRERELEASE, APP_SLUG, __version__

RELEASE = ROOT / 'release'
STAGE = RELEASE / '.stage'
PROGRAM = STAGE / APP_SLUG
TAG = f'v{__version__}'
SETUP = 'ZhiXuPDF-Setup.exe'
PORTABLE = f'ZhiXuPDF-Portable-{TAG}.zip'
OCR = 'ZhiXuPDF-OCR-win-x64.zip'


def output_path(path: Path) -> Path:
    """Reject traversal and redirected output before touching existing artifacts."""
    path = Path(path).absolute()
    if not path.is_relative_to(RELEASE) or '..' in path.parts or path.resolve() != path:
        raise ValueError('Output must be inside the project release folder, without links.')
    return path


def destination(*, preview=False, ocr=False):
    if preview or APP_IS_PRERELEASE:
        target = RELEASE / 'preview' / TAG / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        return output_path(target / 'ocr' if ocr else target)
    return output_path(RELEASE / 'ocr' / TAG if ocr else RELEASE / TAG)


def digest(path):
    checksum = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def archive(*, installer=True, portable=True, preview=False):
    from check_version import check_version
    from app.installerupdate import OCR_PACKAGE

    check_version(preview=preview)
    if not preview and not APP_IS_PRERELEASE and (ROOT / '.git').exists():
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT).decode().strip()
        sources = (PROGRAM / '_internal/licenses/SOURCES.txt').read_text(encoding='utf-8-sig')
        if revision not in sources or '本地预览' in sources:
            raise ValueError('Rebuild the application from the clean tagged revision or use --preview.')
    folder = destination(preview=preview)
    names = ([SETUP] if installer else []) + ([PORTABLE] if portable else [])
    files = [(output_path(STAGE / n), output_path(folder / n)) for n in names]
    hashes = {src.name: digest(src) for src, _ in files}
    # Shared OCR is referenced by digest, not silently uploaded with each update.
    if installer and portable:
        shared = output_path(RELEASE / 'ocr' / OCR_PACKAGE.tag / OCR)
        if shared.exists() and digest(shared) != OCR_PACKAGE.sha256:
            raise ValueError('Archived OCR package does not match the pinned package.')
        hashes[OCR] = OCR_PACKAGE.sha256
        sums = output_path(STAGE / 'SHA256SUMS.txt')
        sums.write_bytes(''.join(f'{value}  {name}\n' for name, value in hashes.items()).encode('ascii'))
        hashes[sums.name] = digest(sums)
        files.append((sums, output_path(folder / sums.name)))
    for _, target in files:
        if target.exists() and digest(target) != hashes[target.name]:
            raise FileExistsError(f'Archive differs: {target}. Use --preview for a test build.')
    folder.mkdir(parents=True, exist_ok=True)
    for src, target in files:
        if not target.exists():
            with src.open('rb') as original, target.open('xb') as new_file:
                shutil.copyfileobj(original, new_file)
            if digest(target) != hashes[target.name]:
                raise ValueError(f'Archive verification failed: {target}')
    return folder


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--preview', action='store_true')
    parser.add_argument('--setup-only', action='store_true')
    parser.add_argument('--skip-setup', action='store_true')
    parser.add_argument('--prepare', action='store_true')
    args = parser.parse_args()
    if args.setup_only and args.skip_setup:
        parser.error('Conflicting installer options')
    if args.prepare:
        output_path(STAGE).mkdir(parents=True, exist_ok=True)
        for name in (APP_SLUG, SETUP, PORTABLE):
            output_path(STAGE / name)
    else:
        print('Archive:', archive(installer=not args.skip_setup, portable=not args.setup_only,
                                  preview=args.preview))
