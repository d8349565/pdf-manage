"""Build a self-contained native Windows x64 CPU OCR package.
Downloads require --download-models."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WORKER_CRATE = ROOT / 'packaging' / 'ocr_worker'
PINNED_ORT_VERSION = '1.23.2'
PINNED_RAPIDOCR_COMPAT = '3.9.2'
NATIVE_ENGINE_VERSION = '2.0.0'
FORBIDDEN_NETWORK_DLLS = frozenset({'ws2_32.dll', 'wsock32.dll', 'winhttp.dll', 'wininet.dll'})
WINDOWS_OS_DLLS = frozenset({
    'advapi32.dll', 'bcrypt.dll', 'bcryptprimitives.dll', 'crypt32.dll',
    'dbghelp.dll', 'dxgi.dll', 'gdi32.dll', 'kernel32.dll', 'kernelbase.dll',
    'msvcrt.dll', 'ntdll.dll', 'ole32.dll', 'rpcrt4.dll', 'sechost.dll',
    'setupapi.dll', 'shell32.dll', 'shlwapi.dll', 'ucrtbase.dll', 'user32.dll',
    'version.dll',
})
LICENSE_NAME_TOKENS = ('license', 'licence', 'copying', 'notice', 'copyright', 'unlicense')


def prune_runtime(runtime):
    """Retained for legacy Python-runtime packaging tests."""
    internal = Path(runtime).resolve() / '_internal'
    removed = []
    candidates = [(path, 'unused video decoder') for path in (internal / 'cv2').glob('opencv_videoio_ffmpeg*.dll')]
    capi = internal / 'onnxruntime' / 'capi'
    if (capi / 'onnxruntime_pybind11_state.pyd').is_file() and (capi / 'onnxruntime.dll').is_file():
        candidates.append((capi / 'onnxruntime.dll', 'unused standalone C API for ORT 1.23.2 CPU'))
    for name in ('numpy.libs', 'Shapely.libs'):
        for library in (internal / name).glob('*.dll'):
            duplicate = internal / library.name
            if duplicate.is_file() and hashlib.sha256(duplicate.read_bytes()).digest() == hashlib.sha256(library.read_bytes()).digest():
                candidates.append((duplicate, 'identical DLL retained in ' + name))
    for path, reason in dict(candidates).items():
        if not path.resolve().is_relative_to(internal):
            raise ValueError('Runtime pruning path escaped the new package')
        removed.append(dict(path=path.relative_to(Path(runtime).resolve()).as_posix(), bytes=path.stat().st_size, reason=reason))
        path.unlink()
    return removed


def _has_msvc_linker():
    if shutil.which('link.exe'):
        return True
    for base in (Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')),
                 Path(os.environ.get('ProgramFiles', r'C:\Program Files'))):
        vs = base / 'Microsoft Visual Studio'
        if vs.is_dir() and any(vs.glob('**/VC/Tools/MSVC/*/bin/Hostx64/x64/link.exe')):
            return True
    return False


def build_native_worker(target_dir: Path) -> Path:
    """Compile the native Rust CPU OCR worker executable (ZhiXuOCR.exe)."""
    manifest = WORKER_CRATE / 'Cargo.toml'
    if not manifest.is_file():
        raise ValueError(f'Missing native OCR worker crate: {manifest}')
    env = os.environ.copy()
    env['CARGO_TARGET_DIR'] = str(target_dir.resolve())
    cmd = ['cargo']
    if os.name == 'nt' and not _has_msvc_linker():
        # Local dev environments without MSVC Build Tools can build using Rust's self-contained GNU UCRT linker.
        cmd.append('+stable-x86_64-pc-windows-gnu')
        existing = env.get('RUSTFLAGS', '').strip()
        env['RUSTFLAGS'] = (existing + ' -C link-self-contained=yes').strip()
    cmd += ['build', '--release', '--locked', '--manifest-path', str(manifest)]
    subprocess.run(cmd, check=True, env=env)
    exe = target_dir / 'release' / 'ZhiXuOCR.exe'
    if not exe.is_file():
        raise ValueError(f'Native worker build did not produce {exe}')
    _verify_native_worker_pe(exe)
    return exe


def _is_windows_os_dll(dll_name: str) -> bool:
    low = dll_name.lower()
    return low in WINDOWS_OS_DLLS or low.startswith(('api-ms-win-', 'ext-ms-win-'))


def _pe_imports_and_machine(binary: Path):
    import pefile
    with pefile.PE(str(binary), fast_load=False) as pe:
        machine = pe.FILE_HEADER.Machine
        imports = sorted({
            entry.dll.decode('utf-8', 'ignore').lower()
            for entry in getattr(pe, 'DIRECTORY_ENTRY_IMPORT', ())
        })
    return machine, imports


def _verify_native_worker_pe(exe: Path):
    """Ensure ZhiXuOCR.exe is x64 and links no networking libraries."""
    try:
        import pefile  # noqa: F401
    except ImportError:
        return
    machine, imports = _pe_imports_and_machine(exe)
    if machine != 0x8664:
        raise ValueError('ZhiXuOCR.exe must be x64')
    leaked = set(imports) & FORBIDDEN_NETWORK_DLLS
    if leaked:
        raise ValueError(f'Native OCR worker must not link network DLLs: {sorted(leaked)}')


def _candidate_vc_redist_dirs(extra_dirs=()):
    """Prefer version-matched x64 VC++ CRT directories (VS Redist first, then System32)."""
    dirs = []
    for base in (Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')),
                 Path(os.environ.get('ProgramFiles', r'C:\Program Files'))):
        vs = base / 'Microsoft Visual Studio'
        if vs.is_dir():
            for crt in sorted(vs.glob('**/VC/Redist/MSVC/*/x64/Microsoft.VC14*.CRT'), reverse=True):
                if crt.is_dir():
                    dirs.append(crt)
    system32 = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32'
    if system32.is_dir():
        dirs.append(system32)
    for extra in extra_dirs:
        if extra and Path(extra).is_dir():
            dirs.append(Path(extra))
    base_prefix = Path(sys.base_prefix)
    if base_prefix.is_dir():
        dirs.append(base_prefix)
    seen = set()
    ordered = []
    for directory in dirs:
        resolved = directory.resolve()
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(resolved)
    return ordered


def _find_x64_dll(name: str, search_dirs):
    target_lower = name.lower()
    for directory in search_dirs:
        candidate = directory / name
        if not candidate.is_file():
            matches = [p for p in directory.iterdir() if p.is_file() and p.name.lower() == target_lower]
            candidate = matches[0] if matches else None
        if candidate is None or not candidate.is_file():
            continue
        machine, _ = _pe_imports_and_machine(candidate)
        if machine == 0x8664:
            return candidate
    return None


def bundle_runtime_dependencies(runtime_dir: Path, extra_search_dirs=()):
    """Transitively bundle non-OS x64 runtime DLLs (e.g. MSVCP140/VCRUNTIME140) into runtime_dir."""
    runtime_dir = Path(runtime_dir)
    search_dirs = _candidate_vc_redist_dirs(extra_search_dirs)
    bundled = []
    scanned = set()
    while True:
        binaries = sorted(
            p for p in runtime_dir.iterdir()
            if p.is_file() and p.suffix.lower() in ('.exe', '.dll') and p.name.lower() not in scanned
        )
        if not binaries:
            break
        present = {p.name.lower() for p in runtime_dir.iterdir() if p.is_file()}
        for binary in binaries:
            scanned.add(binary.name.lower())
            machine, imports = _pe_imports_and_machine(binary)
            if machine != 0x8664:
                raise ValueError(f'OCR runtime binary must be x64: {binary.name}')
            for dll in imports:
                if _is_windows_os_dll(dll) or dll in present:
                    continue
                found = _find_x64_dll(dll, search_dirs)
                if found is None:
                    raise ValueError(
                        f'Missing required x64 runtime dependency {dll} imported by {binary.name}'
                    )
                destination = runtime_dir / found.name
                shutil.copy2(found, destination)
                present.add(destination.name.lower())
                bundled.append(destination.name)
    return bundled


def verify_runtime_dll_dependencies(runtime_dir: Path):
    """Fail closed if any x64 binary in runtime_dir imports a forbidden or unbundled non-OS DLL."""
    runtime_dir = Path(runtime_dir)
    present = {p.name.lower() for p in runtime_dir.iterdir() if p.is_file()}
    missing = {}
    for binary in sorted(p for p in runtime_dir.iterdir() if p.is_file() and p.suffix.lower() in ('.exe', '.dll')):
        machine, imports = _pe_imports_and_machine(binary)
        if machine != 0x8664:
            raise ValueError(f'OCR runtime binary must be x64: {binary.name}')
        leaked = set(imports) & FORBIDDEN_NETWORK_DLLS
        if leaked:
            raise ValueError(f'OCR runtime binary {binary.name} must not link network DLLs: {sorted(leaked)}')
        unresolved = [dll for dll in imports if not _is_windows_os_dll(dll) and dll not in present]
        if unresolved:
            missing[binary.name] = unresolved
    if missing:
        details = '; '.join(f'{bin_name} -> {", ".join(dlls)}' for bin_name, dlls in sorted(missing.items()))
        raise ValueError(f'OCR runtime is missing required non-OS DLLs: {details}')


def collect_rust_licenses(manifest_path: Path, licenses_dir: Path):
    """Collect full upstream licenses for every direct and transitive Rust crate in Cargo.lock."""
    manifest_path = Path(manifest_path).resolve()
    licenses_dir = Path(licenses_dir)
    licenses_dir.mkdir(parents=True, exist_ok=True)
    raw = subprocess.check_output(
        ['cargo', 'metadata', '--format-version', '1', '--locked', '--offline', '--manifest-path', str(manifest_path)],
        text=True,
        encoding='utf-8',
    )
    meta = json.loads(raw)
    packages = sorted(
        (pkg for pkg in meta.get('packages', ()) if pkg.get('name') != 'zhixu-ocr'),
        key=lambda pkg: (pkg['name'], pkg['version']),
    )
    if not packages:
        raise ValueError('cargo metadata returned no third-party Rust crates')

    lines = [
        'ZhiXuOCR native CPU worker — Third-Party Rust Crate Notices',
        'Generated from packaging/ocr_worker/Cargo.lock via `cargo metadata --locked`.',
        'Full upstream license texts are bundled under licenses/rust/<crate>-<version>/.',
        '',
    ]
    collected = []
    for pkg in packages:
        name = pkg['name']
        version = pkg['version']
        license_expr = pkg.get('license') or 'See bundled upstream license'
        repo = pkg.get('repository') or f'https://crates.io/crates/{name}/{version}'
        crate_dir = Path(pkg['manifest_path']).resolve().parent
        notice_files = sorted(
            f for f in crate_dir.iterdir()
            if f.is_file() and any(tok in f.name.lower() for tok in LICENSE_NAME_TOKENS)
        )
        if not notice_files:
            raise ValueError(f'Missing upstream license files for Rust crate {name} {version} in {crate_dir}')
        dest_dir = licenses_dir / 'rust' / f'{name}-{version}'
        dest_dir.mkdir(parents=True, exist_ok=True)
        for notice in notice_files:
            shutil.copy2(notice, dest_dir / notice.name)
        lines.append(f'- {name} {version} ({license_expr})')
        lines.append(f'  Source: {repo}')
        lines.append(f'  Notices: rust/{name}-{version}/ ({", ".join(f.name for f in notice_files)})')
        collected.append((name, version, license_expr))

    (licenses_dir / 'THIRD-PARTY-RUST.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return collected


def collect_project_licenses(licenses_dir: Path):
    """Include the worker's own license and source alongside the dependency notices."""
    from app import APP_PROJECT_URL, __version__

    licenses_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / 'LICENSE', licenses_dir)
    for notice in ('PROJECT.txt', 'MIT.txt'):
        shutil.copy2(ROOT / 'packaging/licenses' / notice, licenses_dir)
    (licenses_dir / 'SOURCES.txt').write_text(
        f'ZhiXuOCR · AGPL-3.0-only · ZhiXu PDF v{__version__}\n'
        f'Official release source: {APP_PROJECT_URL}/releases/tag/v{__version__}\n'
        'See packaging/ocr_worker/ and packaging/build_ocr.py in the matching source archive.\n'
        'For modified or untagged builds, provide the corresponding source for that build.\n',
        encoding='utf-8',
    )


def main():
    from release_paths import destination, output_path
    parser = argparse.ArgumentParser()
    parser.add_argument('--deps', type=Path, help='Isolated pip --target directory containing onnxruntime')
    parser.add_argument('--models', type=Path, default=ROOT / 'build' / 'ocr-models')
    parser.add_argument('--download-models', action='store_true')
    parser.add_argument('--output', type=Path, help='Override output inside the project release directory')
    parser.add_argument('--preview', action='store_true', help='Use a separate, timestamped test directory')
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    if args.deps:
        sys.path.insert(0, str(args.deps.resolve()))
    from app import __version__
    from ocr_models import optimize_models, prepare_models
    import onnxruntime

    if onnxruntime.__version__ != PINNED_ORT_VERSION:
        raise ValueError(
            f'Install packaging/requirements-ocr.txt (onnxruntime=={PINNED_ORT_VERSION}) before building; '
            f'found {onnxruntime.__version__}'
        )
    ort_dll = Path(onnxruntime.__file__).resolve().parent / 'capi' / 'onnxruntime.dll'
    if not ort_dll.is_file():
        raise ValueError(f'Missing ONNX Runtime C API library: {ort_dll}')

    output = output_path(args.output) if args.output else destination(preview=args.preview, ocr=True)
    package = output / 'package'
    if package.exists() or (output / 'ZhiXuPDF-OCR-win-x64.zip').exists():
        raise ValueError('Choose a new --output directory; existing packages are never overwritten')
    prepare_models(args.models, download=args.download_models)

    target_dir = ROOT / 'build' / 'ocr-worker-target'
    worker_exe = build_native_worker(target_dir)

    runtime_dir = package / 'runtime'
    runtime_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(worker_exe, runtime_dir / 'ZhiXuOCR.exe')
    shutil.copy2(ort_dll, runtime_dir / 'onnxruntime.dll')
    bundle_runtime_dependencies(runtime_dir, extra_search_dirs=(ort_dll.parent,))
    verify_runtime_dll_dependencies(runtime_dir)

    optimize_models(args.models, package / 'models')

    # Copy project license, ONNX Runtime notices, and all Rust crate notices from Cargo.lock
    licenses_dir = package / 'licenses'
    collect_project_licenses(licenses_dir)
    dependency_root = args.deps.resolve() if args.deps else Path(onnxruntime.__file__).resolve().parent.parent
    for metadata in dependency_root.glob('onnxruntime*.dist-info'):
        for path in metadata.rglob('*'):
            if path.is_file() and any(word in path.name.lower() for word in ('license', 'copying', 'notice')):
                destination = licenses_dir / metadata.name / path.relative_to(metadata)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
    ort_pkg_dir = Path(onnxruntime.__file__).resolve().parent
    for notice_name in ('LICENSE', 'ThirdPartyNotices.txt', 'Privacy.md'):
        notice = ort_pkg_dir / notice_name
        if notice.is_file():
            destination = licenses_dir / 'onnxruntime' / notice_name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(notice, destination)
    collect_rust_licenses(WORKER_CRATE / 'Cargo.toml', licenses_dir)
    (package / 'MODEL-SOURCES.txt').write_text(
        'PP-OCRv6 small det/rec and PP-OCRv4 mobile cls (pre-optimized & hybrid INT8/FP16 weight-compressed)\n'
        'https://github.com/RapidAI/RapidOCR/blob/v3.9.2/python/rapidocr/default_models.yaml\n'
        'https://github.com/PaddlePaddle/PaddleOCR/blob/main/LICENSE\n'
        'Model files are distributed under the upstream Apache-2.0 terms.\n',
        encoding='utf-8',
    )

    files = {}
    for path in sorted(package.rglob('*')):
        if path.is_file():
            with path.open('rb') as stream:
                files[path.relative_to(package).as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    manifest = dict(
        protocol=1,
        platform='win_amd64',
        app_series='.'.join(__version__.split('.')[:2]),
        rapidocr=PINNED_RAPIDOCR_COMPAT,
        onnxruntime=PINNED_ORT_VERSION,
        engine='zhixu-native',
        engine_version=NATIVE_ENGINE_VERSION,
        model_release='RapidOCR-v3.9.2',
        files=files,
    )
    (package / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')

    archive = output / 'ZhiXuPDF-OCR-win-x64.zip'
    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(package.rglob('*')):
            if path.is_file():
                bundle.write(path, path.relative_to(package).as_posix())
    report = dict(
        archive=str(archive),
        engine='zhixu-native',
        engine_version=NATIVE_ENGINE_VERSION,
        file_count=len(files) + 1,
        compressed_bytes=archive.stat().st_size,
        installed_bytes=sum(p.stat().st_size for p in package.rglob('*') if p.is_file()),
    )
    (output / 'size-report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report))


if __name__ == '__main__':
    main()
