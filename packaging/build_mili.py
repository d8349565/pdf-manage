"""Build the self-contained, offline Windows x64 speech worker used by the reader."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.request import urlopen

from build_ocr import _has_msvc_linker, _is_windows_os_dll, _pe_imports_and_machine

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'packaging/mili_worker/Cargo.toml'
TARGET = ROOT / 'build/mili'
EXE = 'zhixu-mili.exe'
MODEL_REVISION = 'c9bf052c2b6ae813397002a578d862d88e15d766'
BASE = f'https://huggingface.co/kevinzhow/mili-tts/resolve/{MODEL_REVISION}/'
MODELS = {
    'trunk': (5067648, '7d906c8c849f80d1bec8a5b61e368c3bcbd0ac3d2d1cdcf8dfcf5fe550d3b5a6'),
    'linxi': (128992, '7165b0314f631c36df56e6b89367e212087c939e13638d444d749d0fd1bae85b'),
    'suqing': (128992, '0bda8bbb64a0ef5a8d24eca13f08332145273f5da3faa57625a42e9263547c08'),
    'luchuan': (128992, '6e58988e787758a763e47332b47d80ca2c78d8492eabbaed4d6e4835bc118df6'),
    'yomi': (1969088, 'fe32d8f5f578ffae197ff47a2e3851adc4b15ceafe1a2394245f40fe69d10a7d'),
}


def prepare_models(offline):
    folder = TARGET / 'models' / MODEL_REVISION
    folder.mkdir(parents=True, exist_ok=True)
    for name, (size, digest) in MODELS.items():
        path = folder / (name + '.gguf')
        if not path.exists():
            if offline:
                raise FileNotFoundError(path)
            suffix = '' if name == 'trunk' else '.film'
            remote = ('mili-yomi-zh/mili-yomi-zh-q4_1.gguf' if name == 'yomi' else
                      f'mili-tts-zh-en/mili-tts-zh-en-v0.3.0-{name}-pn1p0-q8_0{suffix}.gguf')
            print(f'Fetching {name} ({size} bytes)', flush=True)
            with urlopen(BASE + remote, timeout=90) as response:
                data = response.read(size + 1)
            if len(data) != size or sha256(data).hexdigest() != digest:
                raise ValueError(f'Invalid mili-tts download: {name}')
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                tmp = Path(temp) / path.name
                tmp.write_bytes(data)
                tmp.replace(path)
        if path.stat().st_size != size or sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f'Unexpected cached model: {path}')
    return folder


def _cargo():
    if os.name == 'nt' and not _has_msvc_linker():
        return ['cargo', '+stable-x86_64-pc-windows-gnu']
    return ['cargo']


def build_worker(*, offline=False):
    folder = prepare_models(offline)
    cargo = _cargo()
    env = dict(os.environ, MILI_MODEL_DIR=str(folder), CARGO_TARGET_DIR=str(TARGET))
    if len(cargo) > 1:
        env['RUSTFLAGS'] = (env.get('RUSTFLAGS', '') + ' -C link-self-contained=yes').strip()
    cmd = [*cargo, 'build', '--release', '--locked', '--manifest-path', str(MANIFEST)]
    if offline:
        cmd.append('--offline')
    subprocess.run(cmd, env=env, check=True)
    binary = TARGET / 'release' / EXE
    inspect_worker(binary)
    return binary


def inspect_worker(binary):
    machine, dependencies = _pe_imports_and_machine(binary)
    extra = [name for name in dependencies if not _is_windows_os_dll(name)]
    if machine != 0x8664 or extra:
        raise ValueError(f'Expected a standalone x64 speech worker, got {machine:#x}, {extra}')


def license_files():
    """Copy notices from the same locked sources Cargo actually built."""
    raw = subprocess.check_output([*_cargo(), 'metadata', '--locked', '--offline', '--format-version', '1',
                                   '--manifest-path', str(MANIFEST)])
    for package in json.loads(raw)['packages']:
        name = package['name']
        source = Path(package['manifest_path']).parent
        if name == 'mili-web':
            source = source.parents[1]
        elif name == 'chibi-tts':
            source = source.parents[2]
        elif name in ('chibi-core', 'zhixu-mili'):
            continue
        for file in sorted(source.iterdir()):
            if file.is_file() and file.name.startswith(('LICENSE', 'NOTICE', 'COPYING')):
                yield str(file), 'licenses/mili/' + name


def verify_mili(internal):
    worker = internal / 'app' / EXE
    inspect_worker(worker)
    if worker.read_bytes() != (TARGET / 'release' / EXE).read_bytes():
        raise ValueError('Packaged speech worker differs from the current build')
    for component in ('mili-web', 'chibi-tts', 'zh_frontend', 'en_frontend'):
        for name in ('LICENSE',) if component == 'zh_frontend' else ('LICENSE', 'NOTICE'):
            path = internal / 'licenses/mili' / component / name
            if not path.is_file() or not path.stat().st_size:
                raise ValueError(f'Missing speech license: {component}/{name}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--models-only', action='store_true')
    args = parser.parse_args()
    print(prepare_models(args.offline) if args.models_only else build_worker(offline=args.offline))
