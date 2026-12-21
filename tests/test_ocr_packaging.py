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
