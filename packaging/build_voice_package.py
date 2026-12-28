"""Build a local, separately installable Matcha ZIP from verified upstream files."""
from contextlib import ExitStack
from pathlib import Path
import argparse
import hashlib
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.voicepack import ARCHIVE, unpack_parts, verified_files


def build(sources, destination):
    destination = Path(destination).resolve()
    if not destination.is_relative_to((ROOT / 'release').resolve()):
        raise ValueError('The voice archive must be built under release/.')
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / ARCHIVE
    with tempfile.TemporaryDirectory(dir=destination, prefix='.voice-build-') as tmp:
        with ExitStack() as stack:
            unpack_parts(sources, Path(tmp))
            files = verified_files(stack, Path(tmp))
            archive = Path(tmp) / ARCHIVE
            with zipfile.ZipFile(archive, 'x') as bundle:
                for name, stream in sorted(files.items()):
                    bundle.writestr(zipfile.ZipInfo(name), stream.read(), compress_type=zipfile.ZIP_DEFLATED)
            with archive.open('rb') as f:
                digest = hashlib.file_digest(f, 'sha256').hexdigest()
            if target.exists():
                raise FileExistsError(target)
            archive.rename(target)
    print(digest, target)
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sources', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    build(args.sources, args.destination)
