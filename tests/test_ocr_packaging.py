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
