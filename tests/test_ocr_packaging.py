"""Slim packaging must keep active binaries, models and license information."""
from pathlib import Path
import importlib.util


def test_prune_runtime_keeps_worker_bindings_providers_and_models(tmp_path):
    path=Path(__file__).resolve().parents[1]/'packaging/build_ocr.py'
    spec=importlib.util.spec_from_file_location('ocr_build_test',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    files={
        '_internal/cv2/opencv_videoio_ffmpeg500_64.dll':b'unused-video',
        '_internal/cv2/cv2.pyd':b'keep-image-processing',
        '_internal/onnxruntime/capi/onnxruntime.dll':b'standalone-c-api',
        '_internal/onnxruntime/capi/onnxruntime_pybind11_state.pyd':b'python-runtime',
        '_internal/onnxruntime/capi/onnxruntime_providers_shared.dll':b'providers',
        '_internal/numpy.libs/equal.dll':b'identical',
        '_internal/equal.dll':b'identical',
        '_internal/numpy.libs/different.dll':b'version-one',
        '_internal/different.dll':b'version-two',
        'models/model.onnx':b'keep-model',
        'licenses/NOTICE.txt':b'keep-license',
    }
    for name,data in files.items():
        target=tmp_path/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(data)
    removed=module.prune_runtime(tmp_path)
    assert {item['path'] for item in removed} == {
        '_internal/cv2/opencv_videoio_ffmpeg500_64.dll', '_internal/equal.dll',
        '_internal/onnxruntime/capi/onnxruntime.dll',
    }
    for name,data in files.items():
        if name not in {item['path'] for item in removed}:assert (tmp_path/name).read_bytes()==data


def test_cpu_hint_requires_a_distinct_class_with_enough_physical_cores():
    import struct
    from app.ocr.worker import _performance_cpus

    def cpu(index, core, efficiency, group=0, flags=0):
        return struct.pack('<IIIH6B12x', 32, 0, 256+index, group, index, core, 0, 0, efficiency, flags)

    # Two sibling threads per fast core, followed by four efficiency cores.
    fast = b''.join(cpu(i, i//2, 1) for i in range(8))
    slow = b''.join(cpu(i, i, 0) for i in range(8, 12))
    assert _performance_cpus(fast+slow) == [(256+i, i//2) for i in range(8)]
    assert not _performance_cpus(fast)
    assert not _performance_cpus(fast[:4*32]+slow)
    assert not _performance_cpus(fast+slow+cpu(13, 13, 1, group=1))
    assert not _performance_cpus(fast+slow+cpu(13, 13, 1, flags=2))
    assert not _performance_cpus(fast+slow+bytes(32))


def test_write_raw_image_header_and_payload(tmp_path):
    import struct
    from app.ocr.engine import write_raw_image

    target = tmp_path / 'frame.zxraw'
    samples = bytes(range(18))
    write_raw_image(target, 3, 2, 3, samples)
    raw = target.read_bytes()
    assert raw[:13] == struct.pack('<4sIIB', b'ZXRW', 3, 2, 3)
    assert raw[13:] == samples


def test_acquire_engine_parks_real_worker_and_bypasses_pool_for_custom_class(tmp_path, monkeypatch):
    from app.ocr import engine as eng_mod

    eng_mod.release_idle()
    created = []

    class FakeReal:
        def __init__(self, root, cancel=None):
            self.root = Path(root).resolve()
            self.cancel = cancel
            self.reusable = True
            self.closed = False
            self.process = type('P', (), {'poll': lambda self: None})()
            self.messages = type('Q', (), {'empty': lambda self: True})()
            created.append(self)

        def close(self):
            self.closed = True

    monkeypatch.setattr(eng_mod, 'OCREngine', FakeReal)
    try:
        with eng_mod.acquire_engine(tmp_path, lambda: tmp_path, None, engine_cls=FakeReal) as first:
            assert len(created) == 1
        assert not first.closed
        with eng_mod.acquire_engine(tmp_path, lambda: tmp_path, None, engine_cls=FakeReal) as second:
            assert second is first and len(created) == 1

        class CustomStub:
            closed = False
            def __init__(self, root, cancel=None):
                pass
            def close(self):
                self.closed = True

        with eng_mod.acquire_engine(tmp_path, lambda: tmp_path, None, engine_cls=CustomStub) as custom:
            assert isinstance(custom, CustomStub)
        assert custom.closed
    finally:
        eng_mod.release_idle()
        assert first.closed


def test_multipage_parallel_raw_pipeline_preserves_order_and_isolates_failure(tmp_path, monkeypatch):
    import hashlib
    import json
    import pymupdf as p
    from app.ocr.contracts import OCROptions, OCRLine, OCRError
    from app.ocr.model_manager import MODEL_NAMES
    from app.ocr.service import run_ocr

    runtime = tmp_path / 'runtime'
    files = {}
    for name in ('runtime/ZhiXuOCR.exe', *(f'models/{name}' for name in MODEL_NAMES)):
        path = runtime / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'stub')
        files[name] = hashlib.sha256(b'stub').hexdigest()
    (runtime / 'manifest.json').write_text(
        json.dumps(dict(protocol=1, platform='win_amd64', rapidocr='3.9.2', onnxruntime='1.23.2', files=files)),
        encoding='utf-8',
    )
    source = tmp_path / 'multi.pdf'
    output = tmp_path / 'multi_OCR.pdf'
    with p.open() as doc:
        for _ in range(3):
            doc.new_page()
        doc.save(source)

    seen_paths = set()

    class RawEngine:
        supports_raw = True
        def __init__(self, root, cancel=None):
            self.closed = False
        def recognize(self, image, index, **kwargs):
            seen_paths.add(Path(image).name)
            assert Path(image).read_bytes()[:4] == b'ZXRW'
            if index == 1:
                raise OCRError('单页模拟失败')
            return [OCRLine(f'第{index + 1}页内容', (100, 100, 420, 145),
                            (100, 100, 420, 100, 420, 145, 100, 145), .99, index)]
        def close(self):
            self.closed = True

    monkeypatch.setattr('app.ocr.service._can_parallelize', lambda: True)
    monkeypatch.setattr('app.ocr.service.OCREngine', RawEngine)
    result = run_ocr(source, output, [0, 1, 2], OCROptions(runtime_dir=str(runtime)))
    assert result.processed_pages == (0, 2)
    assert result.failed_pages == ((1, '单页模拟失败'),)
    assert seen_paths == {'page-0.zxraw', 'page-1.zxraw'}
    with p.open(output) as doc:
        assert '第1页内容' in doc[0].get_text()
        assert not doc[1].get_text().strip()
        assert '第3页内容' in doc[2].get_text()


def test_parallel_worker_crash_retires_dead_worker_and_recovers_remaining_pages(tmp_path, monkeypatch):
    import hashlib
    import json
    import pymupdf as p
    import pytest
    from app.ocr.contracts import OCROptions, OCRLine, OCRError
    from app.ocr.model_manager import MODEL_NAMES
    from app.ocr.service import run_ocr

    runtime = tmp_path / 'runtime'
    files = {}
    for name in ('runtime/ZhiXuOCR.exe', *(f'models/{name}' for name in MODEL_NAMES)):
        path = runtime / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'stub')
        files[name] = hashlib.sha256(b'stub').hexdigest()
    (runtime / 'manifest.json').write_text(
        json.dumps(dict(protocol=1, platform='win_amd64', rapidocr='3.9.2', onnxruntime='1.23.2', files=files)),
        encoding='utf-8',
    )

    # None covers exit after a successful reply, before the next page is dispatched.
    for crash_page in (0, 1, None):
        source = tmp_path / f'crash-{crash_page}.pdf'
        output = tmp_path / f'crash-{crash_page}_OCR.pdf'
        with p.open() as doc:
            for _ in range(5):
                doc.new_page()
            doc.save(source)

        instances = []

        class CrashingWorker:
            supports_raw = True

            def __init__(self, root, cancel=None):
                self.reusable = True
                self.closed = False
                self.dead = False
                self.process = type('Proc', (), {'poll': lambda _self: 1 if self.dead else None})()
                self.pages = []
                instances.append(self)

            def recognize(self, image, index, **kwargs):
                if not self.reusable or self.dead:
                    raise OCRError('OCR 组件通信失败，请重新安装 OCR 包。')
                self.pages.append(index)
                if index == crash_page:
                    self.reusable = False
                    self.dead = True
                    raise OCRError('OCR 推理进程意外退出，请检查 OCR 包。')
                return [OCRLine(f'恢复第{index + 1}页', (100, 100, 420, 145),
                                (100, 100, 420, 100, 420, 145, 100, 145), .99, index)]

            def close(self):
                self.closed = True
                self.reusable = False

        monkeypatch.setattr('app.ocr.service._can_parallelize', lambda: True)
        monkeypatch.setattr('app.ocr.service.OCREngine', CrashingWorker)

        def exit_between_pages(current, total, message):
            if crash_page is None and current == 1:
                instances[0].dead = True

        result = run_ocr(source, output, [0, 1, 2, 3, 4], OCROptions(runtime_dir=str(runtime)),
                         progress_callback=exit_between_pages)
        expected_ok = tuple(i for i in range(5) if i != crash_page)
        assert result.processed_pages == expected_ok
        if crash_page is None:
            assert not result.failed_pages
            assert len(instances) == 2 and instances[0].pages == [0]
            assert instances[1].pages == [1, 2, 3, 4]
        else:
            assert result.failed_pages == ((crash_page, 'OCR 推理进程意外退出，请检查 OCR 包。'),)
        assert all(w.closed for w in instances)
        with p.open(output) as doc:
            for idx in expected_ok:
                assert f'恢复第{idx + 1}页' in doc[idx].get_text()


def test_verify_runtime_dll_dependencies_detects_missing_vc_runtime_and_passes_when_bundled(tmp_path, monkeypatch):
    import pytest

    path = Path(__file__).resolve().parents[1] / 'packaging/build_ocr.py'
    spec = importlib.util.spec_from_file_location('ocr_build_dll_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    runtime_dir = tmp_path / 'runtime'
    runtime_dir.mkdir()
    for name in ('ZhiXuOCR.exe', 'onnxruntime.dll'):
        (runtime_dir / name).write_bytes(b'stub')

    fake_imports = {
        'zhixuocr.exe': (0x8664, ['kernel32.dll', 'ntdll.dll']),
        'onnxruntime.dll': (0x8664, ['kernel32.dll', 'api-ms-win-crt-runtime-l1-1-0.dll', 'msvcp140.dll', 'vcruntime140.dll']),
        'msvcp140.dll': (0x8664, ['kernel32.dll', 'vcruntime140.dll']),
        'vcruntime140.dll': (0x8664, ['kernel32.dll']),
    }
    monkeypatch.setattr(module, '_pe_imports_and_machine', lambda p: fake_imports[p.name.lower()])

    with pytest.raises(ValueError, match='msvcp140.dll'):
        module.verify_runtime_dll_dependencies(runtime_dir)

    (runtime_dir / 'msvcp140.dll').write_bytes(b'stub')
    (runtime_dir / 'vcruntime140.dll').write_bytes(b'stub')
    module.verify_runtime_dll_dependencies(runtime_dir)


def test_collect_rust_licenses_bundles_all_cargo_lock_crates(tmp_path, monkeypatch):
    import json
    import tomllib

    repo = Path(__file__).resolve().parents[1]
    path = repo / 'packaging/build_ocr.py'
    spec = importlib.util.spec_from_file_location('ocr_build_lic_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    lock = tomllib.loads((repo / 'packaging/ocr_worker/Cargo.lock').read_text(encoding='utf-8'))
    expected = {(pkg['name'], pkg['version']) for pkg in lock['package'] if pkg['name'] != 'zhixu-ocr'}
    assert expected

    # Build a hermetic cargo-metadata fixture mirroring every Cargo.lock crate so
    # this unit test never requires network access or a pre-populated cargo cache.
    fake_packages = [{'name': 'zhixu-ocr', 'version': '2.0.0', 'manifest_path': str(tmp_path / 'Cargo.toml')}]
    for name, ver in sorted(expected):
        crate_dir = tmp_path / 'registry' / f'{name}-{ver}'
        crate_dir.mkdir(parents=True, exist_ok=True)
        (crate_dir / 'Cargo.toml').write_text(f'[package]\nname = "{name}"\nversion = "{ver}"\n', encoding='utf-8')
        (crate_dir / 'LICENSE-MIT').write_text(f'MIT License for {name} {ver}\n', encoding='utf-8')
        fake_packages.append({
            'name': name,
            'version': ver,
            'license': 'MIT OR Apache-2.0',
            'repository': f'https://crates.io/crates/{name}/{ver}',
            'manifest_path': str(crate_dir / 'Cargo.toml'),
        })
    monkeypatch.setattr(module.subprocess, 'check_output', lambda *args, **kwargs: json.dumps({'packages': fake_packages}))

    licenses_dir = tmp_path / 'licenses'
    collected = module.collect_rust_licenses(repo / 'packaging/ocr_worker/Cargo.toml', licenses_dir)
    assert {(name, ver) for name, ver, _ in collected} == expected
    summary = (licenses_dir / 'THIRD-PARTY-RUST.txt').read_text(encoding='utf-8')
    for name, ver in expected:
        assert f'{name} {ver}' in summary
        crate_dir = licenses_dir / 'rust' / f'{name}-{ver}'
        assert crate_dir.is_dir() and (crate_dir / 'LICENSE-MIT').is_file()


def test_multipage_parallel_pipeline_overlaps_while_busy_worker_clears_reusable(tmp_path, monkeypatch):
    import hashlib
    import json
    import threading
    import pymupdf as p
    from app.ocr.contracts import OCROptions, OCRLine
    from app.ocr.model_manager import MODEL_NAMES
    from app.ocr.service import run_ocr

    runtime = tmp_path / 'runtime'
    files = {}
    for name in ('runtime/ZhiXuOCR.exe', *(f'models/{name}' for name in MODEL_NAMES)):
        path = runtime / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'stub')
        files[name] = hashlib.sha256(b'stub').hexdigest()
    (runtime / 'manifest.json').write_text(
        json.dumps(dict(protocol=1, platform='win_amd64', rapidocr='3.9.2', onnxruntime='1.23.2', files=files)),
        encoding='utf-8',
    )
    source = tmp_path / 'overlap.pdf'
    output = tmp_path / 'overlap_OCR.pdf'
    with p.open() as doc:
        for _ in range(4):
            doc.new_page()
        doc.save(source)

    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    both_started = threading.Barrier(2, timeout=5)

    class BusyMarkingEngine:
        supports_raw = True

        def __init__(self, root, cancel=None):
            self.reusable = True
            self.closed = False
            self.process = type('Proc', (), {'poll': lambda _self: None})()

        def recognize(self, image, index, **kwargs):
            nonlocal in_flight, max_in_flight
            assert self.reusable, 'idle worker dispatched while not reusable'
            self.reusable = False  # Mirrors real OCREngine._request() while IPC is in flight
            try:
                with lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                if index in (0, 1):
                    both_started.wait()
                return [OCRLine(f'并发第{index + 1}页', (100, 100, 420, 145),
                                (100, 100, 420, 100, 420, 145, 100, 145), .99, index)]
            finally:
                with lock:
                    in_flight -= 1
                self.reusable = True

        def close(self):
            self.closed = True
            self.reusable = False

    monkeypatch.setattr('app.ocr.service._can_parallelize', lambda: True)
    monkeypatch.setattr('app.ocr.service.OCREngine', BusyMarkingEngine)
    result = run_ocr(source, output, [0, 1, 2, 3], OCROptions(runtime_dir=str(runtime)))
    assert result.processed_pages == (0, 1, 2, 3)
    assert not result.failed_pages
    assert max_in_flight == 2, f'expected 2 concurrent workers, got max_in_flight={max_in_flight}'
