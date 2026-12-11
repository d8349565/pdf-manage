"""Keep reusable stamp images in the current application profile."""
import os
from pathlib import Path, PureWindowsPath

from app.output import available_path, commit_file, output_mkstemp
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


def save_stamp_image(source, data):
    """Store validated bytes, keeping different images with the same name."""
    root = stamp_directory()
    name = Path(Path(source).name)
    if name.suffix.lower() not in _IMAGE_SUFFIXES:
        name = name.with_suffix('.png' if data.startswith(b'\x89PNG') else '.jpg')
    original = root / name
    if not original.is_symlink() and original.is_file():
        with original.open('rb') as stream:
            if stream.read(len(data) + 1) == data:
                return original.name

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
