"""One-time removal of the exact installed files from the retired Windows voice package."""
from __future__ import annotations

from contextlib import ExitStack, suppress
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path

from app import storage

if os.name == 'nt':
    import win32con as con
    import win32file as files

# The original installer pinned these nine digests. Never read a manifest from user storage.
FILES = {
    'sherpa-onnx-c-api.dll': 'ed3560d8abd22766f97c873c00e51701fa92be2a2b9a20646e21a8cde681fb6a',
    'onnxruntime.dll': '7f66f939a881baf4f46a2216496798edf4a1429878b646d12674aa62f27d8a25',
    'model-steps-3.onnx': '524286bf6cf11be74329ae1c682ac69e34d6860c2ea9fd1290319d561540b16a',
    'vocos-16khz-univ.onnx': 'b599142a1fb8ff03de3e84ac35ff537c619e56f4267a6fe894851a42844acf9e',
    'lexicon.txt': '599efdcdaff4df2a123ce988c2cb90abcd59b919ef609ce36eb587d68b7ca2c0',
    'tokens.txt': '77fee8e5e5dd96b3547119e6159292c648e99e065c54c97777722e3ce710b9a4',
    'number-zh.fst': '743f402181fcfebf76cc2f0546b71fa26476e626fbe4e460fb7b4c3a7a8bd5bd',
    'date-zh.fst': 'eb8aa079ae3cb81d8f4404992f39d61a0cb990947512b5b8d1e54d1f6980e718',
    'phone-zh.fst': '1ac2b6fa56b1442320c4de7db08353bab8963a2b57f365eebcdd3a2d3562f8d7',
}


@dataclass(frozen=True)
class VoicePackage:
    folder: Path
    size: int
    identities: tuple


def _open(stack, path, *, directory=False, deleting=False):
    # Do not follow even the last path component. Hold every ancestor against rename
    # until all file handles are closed. Files cannot be written or replaced while verified.
    access = 0x80 if directory else con.GENERIC_READ  # FILE_READ_ATTRIBUTES
    sharing = con.FILE_SHARE_READ
    flags = files.FILE_FLAG_OPEN_REPARSE_POINT
    if directory:
        sharing |= con.FILE_SHARE_WRITE
        flags |= files.FILE_FLAG_BACKUP_SEMANTICS
    if deleting:
        access |= con.DELETE
    handle = files.CreateFile(str(path), access, sharing, None, con.OPEN_EXISTING, flags, None)
    stack.callback(handle.Close)
    info = files.GetFileInformationByHandle(handle)
    if info[0] & con.FILE_ATTRIBUTE_REPARSE_POINT or bool(info[0] & con.FILE_ATTRIBUTE_DIRECTORY) != directory:
        raise OSError('Unexpected file type')
    final = files.GetFinalPathNameByHandle(handle, 0).removeprefix('\\\\?\\')
    if Path(final) != path:
        raise OSError('Redirected path')
    return handle, info


def _file_size(handle, info):
    # A hard link or an additional data stream may belong to the user.
    if info[7] != 1 or info[0] & con.FILE_ATTRIBUTE_READONLY:
        raise OSError('Shared or read-only file')
    streams = files.GetFileInformationByHandleEx(handle, files.FileStreamInfo)
    if len(streams) != 1 or streams[0]['StreamName'] != '::$DATA':
        raise OSError('Additional file streams')
    return streams[0]['StreamSize']


def _verify(stack, *, deleting=False):
    folder = storage.data_directory() / 'voices' / 'matcha-zh-en-1'
    if (not folder.is_absolute() or len(folder.drive) != 2 or '..' in folder.parts
            or files.GetDriveType(folder.anchor) not in (files.DRIVE_FIXED, files.DRIVE_REMOVABLE)):
        raise OSError('Unsafe profile path')
    for directory in (*reversed(folder.parents), folder):
        if directory != Path(folder.anchor):
            _open(stack, directory, directory=True)

    size = 0
    identities = []
    handles = []
    for name in FILES:
        handle, info = _open(stack, folder / name, deleting=deleting)
        size += _file_size(handle, info)
        if size > 512 * 1024**2:
            raise OSError('Oversized package')
        identities.append((info[4], info[8], info[9]))  # volume and 64-bit file index
        handles.append(handle)

    for handle, expected in zip(handles, FILES.values()):
        digest = sha256()
        while block := files.ReadFile(handle, 1024**2)[1]:
            digest.update(block)
        if digest.hexdigest() != expected:
            raise OSError('Voice file differs from original')
    return VoicePackage(folder, size, tuple(identities)), handles


def inspect_package():
    """No discovery outside the current profile. An uncertain match is never offered."""
    if os.name != 'nt':
        return None
    try:
        with ExitStack() as stack:
            package, _ = _verify(stack)
            return package
    except (OSError, files.error, ValueError, OverflowError, NotImplementedError):
        return None


def remove_package(approved):
    """Reopen and revalidate after approval, then mark only those same handles for deletion."""
    if os.name != 'nt' or not isinstance(approved, VoicePackage):
        raise OSError('No verified package')
    try:
        with ExitStack() as stack:
            current, handles = _verify(stack, deleting=True)
            if current != approved:
                raise OSError('Package changed since confirmation')
            marked = []
            try:
                for handle in handles:
                    _file_size(handle, files.GetFileInformationByHandle(handle))
                    files.SetFileInformationByHandle(handle, files.FileDispositionInfo, True)
                    marked.append(handle)
            except Exception:
                # Undo pending deletes while we still hold all the handles.
                for handle in marked:
                    with suppress(OSError, files.error):
                        files.SetFileInformationByHandle(handle, files.FileDispositionInfo, False)
                raise
    except (files.error, ValueError, OverflowError, NotImplementedError) as exc:
        raise OSError('Could not remove old voice files') from exc
