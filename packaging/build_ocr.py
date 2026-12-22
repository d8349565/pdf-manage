"""Build a self-contained native Windows x64 CPU OCR enhancement package.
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


def _verify_native_worker_pe(exe: Path):
    """Ensure ZhiXuOCR.exe is x64 and links no networking libraries."""
    try:
        import pefile
    except ImportError:
        return
    with pefile.PE(str(exe), fast_load=False) as pe:
        if pe.FILE_HEADER.Machine != 0x8664:
            raise ValueError('ZhiXuOCR.exe must be x64')
        imports = {entry.dll.decode('utf-8', 'ignore').lower()
                   for entry in getattr(pe, 'DIRECTORY_ENTRY_IMPORT', ())}
        forbidden = {'ws2_32.dll', 'wsock32.dll', 'winhttp.dll', 'wininet.dll'}
        leaked = imports & forbidden
        if leaked:
            raise ValueError(f'Native OCR worker must not link network DLLs: {sorted(leaked)}')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--deps', type=Path, help='Isolated pip --target directory containing onnxruntime')
    parser.add_argument('--models', type=Path, default=ROOT / 'build' / 'ocr-models')
    parser.add_argument('--download-models', action='store_true')
    parser.add_argument('--output', type=Path, default=ROOT / 'dist-ocr')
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

    prepare_models(args.models, download=args.download_models)
    output = args.output.resolve()
    package = output / 'package'
    if package.exists():
        raise ValueError('Choose a new --output directory; existing packages are never overwritten')

    target_dir = ROOT / 'build' / 'ocr-worker-target'
    worker_exe = build_native_worker(target_dir)

    runtime_dir = package / 'runtime'
    runtime_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(worker_exe, runtime_dir / 'ZhiXuOCR.exe')
    shutil.copy2(ort_dll, runtime_dir / 'onnxruntime.dll')

    optimize_models(args.models, package / 'models')

    # Copy ONNX Runtime license and third-party notices
    dependency_root = args.deps.resolve() if args.deps else Path(onnxruntime.__file__).resolve().parent.parent
    for metadata in dependency_root.glob('onnxruntime*.dist-info'):
        for path in metadata.rglob('*'):
            if path.is_file() and any(word in path.name.lower() for word in ('license', 'copying', 'notice')):
                destination = package / 'licenses' / metadata.name / path.relative_to(metadata)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
    ort_pkg_dir = Path(onnxruntime.__file__).resolve().parent
    for notice_name in ('LICENSE', 'ThirdPartyNotices.txt', 'Privacy.md'):
        notice = ort_pkg_dir / notice_name
        if notice.is_file():
            destination = package / 'licenses' / 'onnxruntime' / notice_name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(notice, destination)
    rust_notice = package / 'licenses' / 'THIRD-PARTY-RUST.txt'
    rust_notice.parent.mkdir(parents=True, exist_ok=True)
    rust_notice.write_text(
        'ZhiXuOCR native CPU worker statically links the following open-source Rust crates:\n'
        '- png (Apache-2.0 OR MIT)\n'
        '- serde / serde_json (Apache-2.0 OR MIT)\n'
        '- flate2 / fdeflate / miniz_oxide / crc32fast / simd-adler32 (Apache-2.0 OR MIT)\n',
        encoding='utf-8',
    )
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
