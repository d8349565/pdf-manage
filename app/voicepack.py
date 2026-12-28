"""Pinned Matcha voice resources. Both online and local installs verify the same files."""
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import tarfile
import tempfile
from uuid import uuid4
import zipfile

from app.i18n import tr
from app.output import check_cancel

EDITION = 'matcha-zh-en-1'
ARCHIVE = 'ZhiXuPDF-Voice-win-x64.zip'
NATURAL = 'matcha-zh-en'
SYSTEM = 'windows'
_RELEASE = 'https://github.com/k2-fsa/sherpa-onnx/releases/download/'


@dataclass(frozen=True)
class Part:
    name: str
    size: int
    sha256: str
    url: str
    source: str = 'GitHub'


PARTS = (
    Part('matcha-icefall-zh-en.tar.bz2', 79033838,
         '271b804af570400d3bcdcb53bf6e53cc9f75180ee763b9f13eb5eaf2b0d086ef',
         _RELEASE + 'tts-models/matcha-icefall-zh-en.tar.bz2'),
    Part('vocos-16khz-univ.onnx', 53882848,
         'b599142a1fb8ff03de3e84ac35ff537c619e56f4267a6fe894851a42844acf9e',
         _RELEASE + 'vocoder-models/vocos-16khz-univ.onnx'),
    Part('sherpa_onnx_core-2.0.4-py3-none-win_amd64.whl', 18346926,
         'c4ae7a06bedc35b52f1278c2dbddd5d33758ae0573a11357bcf87577c8502574',
         'https://files.pythonhosted.org/packages/17/1c/c257f40d17c228c627961f7d65fbb2aa4397c7393cb6779b99eeb32f9947/'
         'sherpa_onnx_core-2.0.4-py3-none-win_amd64.whl', 'PyPI'),
)

# Never trust a replacement manifest from a downloaded archive or writable data directory.
FILES = {
    'sherpa-onnx-c-api.dll': 'ed3560d8abd22766f97c873c00e51701fa92be2a2b9a20646e21a8cde681fb6a',
    'onnxruntime.dll': '7f66f939a881baf4f46a2216496798edf4a1429878b646d12674aa62f27d8a25',
    'model-steps-3.onnx': '524286bf6cf11be74329ae1c682ac69e34d6860c2ea9fd1290319d561540b16a',
    'vocos-16khz-univ.onnx': PARTS[1].sha256,
    'lexicon.txt': '599efdcdaff4df2a123ce988c2cb90abcd59b919ef609ce36eb587d68b7ca2c0',
    'tokens.txt': '77fee8e5e5dd96b3547119e6159292c648e99e065c54c97777722e3ce710b9a4',
    'number-zh.fst': '743f402181fcfebf76cc2f0546b71fa26476e626fbe4e460fb7b4c3a7a8bd5bd',
    'date-zh.fst': 'eb8aa079ae3cb81d8f4404992f39d61a0cb990947512b5b8d1e54d1f6980e718',
    'phone-zh.fst': '1ac2b6fa56b1442320c4de7db08353bab8963a2b57f365eebcdd3a2d3562f8d7',
}


def voice_directory():
    from app.storage import data_directory
    return data_directory() / 'voices' / EDITION


def installed():
    try:
        folder = voice_directory()
        return all((folder / name).is_file() for name in FILES)
    except OSError:
        return False


def _invalid():
    return ValueError(tr('语音包不完整或校验失败，请重新下载。'))


def _check(stream, expected, cancel=None):
    digest = hashlib.sha256()
    while block := stream.read(1024 * 1024):
        check_cancel(cancel)
        digest.update(block)
    if digest.hexdigest() != expected:
        raise _invalid()
    stream.seek(0)


def verified_files(stack: ExitStack, root, cancel=None):
    """Keep validated inputs read-locked for the lifetime of the native voice."""
    from app.installerupdate import open_for_launch
    from app.storage import is_link
    root = Path(root)
    if is_link(root) or {p.name for p in root.iterdir()} != FILES.keys():
        raise _invalid()
    result = {}
    for name, digest in FILES.items():
        file = root / name
        if is_link(file) or not file.is_file():
            raise _invalid()
        handle = stack.enter_context(open_for_launch(file))
        _check(handle, digest, cancel)
        result[name] = handle
    return result


def unpack_parts(folder, target, cancel=None):
    """Extract only named resources from the three pinned upstream distributions."""
    from app.installerupdate import open_for_launch
    from shutil import copyfileobj

    with ExitStack() as stack:
        def source(part):
            fp = stack.enter_context(open_for_launch(Path(folder) / part.name))
            if os.fstat(fp.fileno()).st_size != part.size:
                raise _invalid()
            _check(fp, part.sha256, cancel)
            return fp

        with tarfile.open(fileobj=source(PARTS[0]), mode='r|bz2') as bundle:
            for item in bundle:
                check_cancel(cancel)
                name = item.name.removeprefix('matcha-icefall-zh-en/')
                if item.isfile() and name in FILES:
                    with bundle.extractfile(item) as src, (target / name).open('xb') as dest:
                        copyfileobj(src, dest)
        with (target / PARTS[1].name).open('xb') as dest:
            copyfileobj(source(PARTS[1]), dest)
        with zipfile.ZipFile(source(PARTS[2])) as bundle:
            for name in ('onnxruntime.dll', 'sherpa-onnx-c-api.dll'):
                with bundle.open('sherpa_onnx/lib/' + name) as src, (target / name).open('xb') as dest:
                    copyfileobj(src, dest)


def _unpack_zip(path, target, cancel):
    with zipfile.ZipFile(path) as bundle:
        entries = bundle.infolist()
        if (len(entries) != len(FILES) or {item.filename for item in entries} != FILES.keys()
                or sum(entry.file_size for entry in entries) > 180 * 1024 * 1024):
            raise _invalid()
        for name in FILES:
            with bundle.open(name) as src, (target / name).open('xb') as dest:
                while block := src.read(1024 * 1024):
                    check_cancel(cancel)
                    dest.write(block)


def install(source, *, parts=False, cancel=None, progress=None, target=None):
    from app.storage import is_link
    target = Path(target) if target else voice_directory()
    target.parent.mkdir(parents=True, exist_ok=True)
    if is_link(target.parent) or (target.exists() and is_link(target)):
        raise _invalid()
    with tempfile.TemporaryDirectory(prefix='.voice-', dir=target.parent) as scratch:
        staged = Path(scratch) / EDITION
        staged.mkdir()
        check_cancel(cancel)
        if progress:
            progress(0, 0, tr('正在校验并安装语音包…'))
        try:
            if parts:
                unpack_parts(source, staged, cancel)
            else:
                _unpack_zip(source, staged, cancel)
        except (tarfile.TarError, zipfile.BadZipFile, RuntimeError, KeyError, EOFError):
            raise _invalid() from None
        with ExitStack() as stack:
            verified_files(stack, staged, cancel)
        check_cancel(cancel)
        # Leave any previous copy intact. Never replace an unrelated directory.
        backup = target.parent / ('.voice-backup-' + uuid4().hex)
        if target.exists():
            if not target.is_dir() or any(p.name not in FILES or is_link(p) for p in target.iterdir()):
                raise _invalid()
            # Re-importing a valid package should not duplicate the runtime on disk.
            try:
                with ExitStack() as stack:
                    verified_files(stack, target, cancel)
                return target
            except ValueError:
                pass
            target.rename(backup)
        try:
            staged.rename(target)
        except OSError:
            if backup.exists() and not target.exists():
                backup.rename(target)
            raise
    return target
