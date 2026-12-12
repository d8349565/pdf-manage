"""Keep reusable stamp images in the current application profile."""
import io
import os
from functools import lru_cache
from hashlib import sha256
from pathlib import Path, PureWindowsPath

from PyQt6.QtCore import QLockFile

from app.output import available_path, commit_file, output_mkstemp, stamp
from app.pdfimages import MAX_IMAGE_BYTES, validate_image
from app.storage import data_directory


_IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg'}


def stamp_directory():
    return data_directory() / 'stamps'


def saved_stamp_names():
    try:
        with os.scandir(stamp_directory()) as entries:
            return sorted((entry.name for entry in entries
                           if Path(entry.name).suffix.lower() in _IMAGE_SUFFIXES
                           and entry.is_file(follow_symlinks=False)), key=str.casefold)
    except FileNotFoundError:
        return []


def saved_stamp_path(name):
    path = stamp_directory() / name
    if Path(name).name != name or path.suffix.lower() not in _IMAGE_SUFFIXES:
        raise ValueError('Invalid stamp file name')
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    return path


def rename_stamp_image(name, title):
    source = saved_stamp_path(name)
    title = title.strip()
    if not title or title.endswith('.') or any(char in '<>:"/\\|?*' or ord(char) < 32 for char in title):
        raise ValueError('Invalid stamp name')
    target = source.with_name(f'{title}{source.suffix}')
    if PureWindowsPath(target.name).is_reserved():
        raise ValueError('Invalid stamp name')
    if target.name != source.name:
        if os.name == 'nt' and source == target and target.exists() and source.samefile(target):
            source.rename(target)
        else:
            commit_file(source, target, None)
    return target.name


def _image_key(data):
    """Compare pixels, including transparency, independently of name and encoding."""
    from PIL import Image

    size = validate_image(data)
    with Image.open(io.BytesIO(data)) as image:
        return size, sha256(image.convert('RGBA').tobytes()).digest()


@lru_cache(maxsize=256)
def _saved_image_key(path, file_stamp):
    # The file stamp invalidates the cached digest when a file is replaced.
    with path.open('rb') as stream:
        return _image_key(stream.read(MAX_IMAGE_BYTES + 1))


def save_stamp_image(source, data):
    """Reuse an identical library image, even after a rename or name collision."""
    key = _image_key(data)
    root = stamp_directory()
    root.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(root / '.import.lock'))
    if not lock.tryLock(5000):
        raise OSError('Could not lock the stamp library')
    try:
        for saved in saved_stamp_names():
            try:
                path = saved_stamp_path(saved)
                if _saved_image_key(path, stamp(path)) == key:
                    return saved
            except (OSError, ValueError):
                continue  # A damaged or concurrently removed entry cannot be reused.
        return _store_new_stamp(root, source, data)
    finally:
        lock.unlock()


def _store_new_stamp(root, source, data):
    name = Path(Path(source).name)
    suffixes = ('.png',) if data.startswith(b'\x89PNG') else ('.jpg', '.jpeg')
    if name.suffix.lower() not in suffixes:
        name = name.with_suffix(suffixes[0])
    fd, temporary = output_mkstemp(root, prefix='.stamp-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        while True:
            target = available_path(name, name.suffix, folder=root)
            try:
                commit_file(temporary, target, None)
            except FileExistsError:
                continue
            return target.name
    finally:
        Path(temporary).unlink(missing_ok=True)
