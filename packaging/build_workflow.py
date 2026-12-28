"""Build the Windows x64 editor host and identify exactly its runtime files."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess

from build_ocr import _candidate_vc_redist_dirs, _find_x64_dll, _has_msvc_linker, _is_windows_os_dll


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'packaging' / 'workflow_webview' / 'Cargo.toml'
WEB_DIR = 'app/workflow_web'
ASSETS = ('editor.html', 'editor.css', 'editor.js')
BRIDGE = 'zhixu_webview.dll'
LOADER = 'WebView2Loader.dll'
# x64 DLL in webview2-com-sys 0.38.2, Microsoft WebView2 SDK 1.0.3650.58.
LOADER_SHA256 = '8427b1fc58ec707813e5c0a51eb5d69397bb333250a7b891be4d3b123f1e0f1c'
EXPORTS = {'zx_create', 'zx_resize', 'zx_post', 'zx_focus', 'zx_destroy'}


def _inspect(binary):
    import pefile

    with pefile.PE(str(binary)) as pe:
        if pe.FILE_HEADER.Machine != 0x8664 or not pe.is_dll():
            raise ValueError(f'Expected an x64 DLL: {binary}')
        tables = [e for table in ('DIRECTORY_ENTRY_IMPORT', 'DIRECTORY_ENTRY_DELAY_IMPORT')
                  for e in getattr(pe, table, ())]
        imports = {e.dll.decode('ascii').lower() for e in tables}
        if binary.name == BRIDGE:
            exports = {s.name.decode('ascii') for s in getattr(getattr(pe, 'DIRECTORY_ENTRY_EXPORT', None),
                                                               'symbols', ()) if s.name}
            if not EXPORTS.issubset(exports):
                raise ValueError(f'Missing workflow exports: {sorted(EXPORTS - exports)}')
            if LOADER.lower() in imports:
                # A malformed GNU import table can still load, then crash at the
                # first heap allocation in zx_create. Check without loading it.
                symbols = {s.name for table in tables for s in table.imports}
                if not {b'GetProcessHeap', b'HeapAlloc', b'HeapFree'} <= symbols:
                    raise ValueError('Missing heap imports in the GNU WebView2 bridge')
        return {dll for dll in imports if not _is_windows_os_dll(dll)} - {'oleaut32.dll', 'shcore.dll'}


def _loader(cargo, env):
    raw = subprocess.check_output([*cargo, 'metadata', '--format-version', '1', '--offline', '--locked',
                                   '--manifest-path', str(MANIFEST)], env=env)
    package, = [p for p in json.loads(raw)['packages'] if p['name'] == 'webview2-com-sys']
    source = Path(package['manifest_path']).parent / 'x64' / LOADER
    if sha256(source.read_bytes()).hexdigest() != LOADER_SHA256:
        raise ValueError(f'Unexpected WebView2 SDK loader: {source}')
    return source


def _runtime(directory, *, cargo=None, env=None):
    """Traverse PE imports. Never bundle an unrelated DLL from a stale target directory."""
    pending = [directory / BRIDGE]
    needed = {}
    while pending:
        file = pending.pop()
        if file.name.lower() in needed:
            continue
        if not file.is_file():
            raise FileNotFoundError(file)
        if file.name.lower() == LOADER.lower() and sha256(file.read_bytes()).hexdigest() != LOADER_SHA256:
            raise ValueError(f'Unexpected loader version: {file}')
        needed[file.name.lower()] = file
        for dll in sorted(_inspect(file)):
            if dll in needed:
                continue
            if dll == LOADER.lower():
                target = directory / LOADER
                source = _loader(cargo, env) if cargo else None
            elif dll.startswith(('msvcp', 'vcruntime', 'concrt')):
                target = directory / dll
                source = _find_x64_dll(dll, _candidate_vc_redist_dirs()) if cargo else None
            else:
                raise ValueError(f'Unexpected workflow DLL dependency: {dll}')
            if cargo and not source:
                raise ValueError(f'Missing x64 redistributable: {dll}')
            if source and (not target.exists() or target.read_bytes() != source.read_bytes()):
                shutil.copy2(source, target)
            pending.append(target)
    return list(needed.values())


def build_bridge(target_dir=None, *, offline=False):
    """Build using the same MSVC/GNU selection as the existing native OCR worker."""
    target = Path(target_dir or ROOT / 'build' / 'workflow-webview').resolve()
    env = dict(os.environ, CARGO_TARGET_DIR=str(target))
    cargo = ['cargo']
    gnu = os.name == 'nt' and not _has_msvc_linker()
    if gnu:
        cargo.append('+stable-x86_64-pc-windows-gnu')
        env['RUSTFLAGS'] = (env.get('RUSTFLAGS', '') + ' -C link-self-contained=yes').strip()
    cmd = [*cargo, 'rustc' if gnu else 'build', '--lib', '--release', '--locked', '--manifest-path', str(MANIFEST)]
    if offline:
        cmd.append('--offline')
    if gnu:
        # Keep the linker override local to the bridge. Some host MinGW
        # linkers truncate the cdylib's raw-dylib imports (including HeapAlloc).
        cmd += ['--', '-C', 'linker=rust-lld', '-C', 'linker-flavor=ld.lld']
    subprocess.run(cmd, check=True, env=env)
    return _runtime(target / 'release', cargo=cargo, env=env)


def verify_workflow(internal):
    from app.workflowtemplates import read
    recipes = sorted((ROOT / 'app/workflow_templates').glob('*.workflow.json'))
    if not recipes:
        raise ValueError('No bundled workflow templates')
    for path in recipes:
        if (internal / 'app/workflow_templates' / path.name).read_bytes() != path.read_bytes():
            raise ValueError(f'Workflow template differs from source: {path.name}')
        if read(path).reader:
            raise ValueError(f'Bundled workflow cannot depend on a local OCR profile: {path.name}')
    directory = internal / WEB_DIR
    for name in ASSETS:
        if (directory / name).read_bytes() != (ROOT / WEB_DIR / name).read_bytes():
            raise ValueError(f'Workflow editor asset differs from source: {name}')
    expected = {*ASSETS, *(file.name for file in _runtime(directory))}
    actual = {file.name for file in directory.iterdir()}
    if expected != actual:
        raise ValueError(f'Unexpected workflow resources: {sorted(actual ^ expected)}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target-dir', type=Path)
    parser.add_argument('--offline', action='store_true')
    args = parser.parse_args()
    for path in build_bridge(args.target_dir, offline=args.offline):
        print(path)
