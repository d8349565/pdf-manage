"""Explicit build-time download & lossless/hybrid weight compression of pinned public models.
Never called by the main application at runtime."""
import argparse
import hashlib
from pathlib import Path
import shutil
import tempfile
import urllib.request

MODEL_RELEASE = 'https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/'
MODELS = {
    'PP-OCRv6_det_small.onnx': (
        'PP-OCRv6/det/',
        '090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f',
    ),
    'PP-OCRv6_rec_small.onnx': (
        'PP-OCRv6/rec/',
        '6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884',
    ),
    'ch_ppocr_mobile_v2.0_cls_mobile.onnx': (
        'PP-OCRv4/cls/',
        'e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c',
    ),
}


def _enc_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _enc_tag(field_number: int, wire_type: int) -> bytes:
    return _enc_varint((field_number << 3) | wire_type)


def _enc_bytes(field_number: int, data: bytes) -> bytes:
    return _enc_tag(field_number, 2) + _enc_varint(len(data)) + data


def _enc_str(field_number: int, text: str) -> bytes:
    return _enc_bytes(field_number, text.encode('utf-8'))


def _enc_int(field_number: int, value: int) -> bytes:
    return _enc_tag(field_number, 0) + _enc_varint(value)


def _read_varint(buf: bytes, index: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        byte = buf[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, index
        shift += 7


def _parse_fields(buf: bytes, start: int = 0, end: int | None = None):
    if end is None:
        end = len(buf)
    index = start
    fields = []
    while index < end:
        field_start = index
        tag, index = _read_varint(buf, index)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            val, index = _read_varint(buf, index)
            fields.append((fn, wt, val, buf[field_start:index]))
        elif wt == 2:
            length, index = _read_varint(buf, index)
            fields.append((fn, wt, buf[index:index + length], buf[field_start:index + length]))
            index += length
        elif wt == 5:
            fields.append((fn, wt, buf[index:index + 4], buf[field_start:index + 4]))
            index += 4
        elif wt == 1:
            fields.append((fn, wt, buf[index:index + 8], buf[field_start:index + 8]))
            index += 8
        else:
            raise ValueError(f'Unsupported ONNX protobuf wire type: {wt}')
    return fields


def _parse_tensor(raw: bytes, np):
    dims = []
    dtype = 0
    name = ''
    raw_data = None
    float_data = bytearray()
    for fn, wt, val, _ in _parse_fields(raw):
        if fn == 1 and wt == 0:
            dims.append(val)
        elif fn == 1 and wt == 2:
            j = 0
            while j < len(val):
                dim, j = _read_varint(val, j)
                dims.append(dim)
        elif fn == 2 and wt == 0:
            dtype = val
        elif fn == 8 and wt == 2:
            name = val.decode('utf-8')
        elif fn == 9 and wt == 2:
            raw_data = val
        elif fn == 4 and wt in (2, 5):
            float_data.extend(val)
    arr = None
    if dtype == 1:  # ONNX FLOAT32
        blob = raw_data if raw_data is not None else bytes(float_data)
        if blob:
            arr = np.frombuffer(blob, dtype='<f4').reshape(dims)
    return name, dims, dtype, arr


def _build_tensor(name: str, arr, onnx_dtype: int, np) -> bytes:
    parts = [_enc_int(1, int(dim)) for dim in arr.shape]
    parts.append(_enc_int(2, onnx_dtype))
    parts.append(_enc_str(8, name))
    parts.append(_enc_bytes(9, np.ascontiguousarray(arr).tobytes()))
    return b''.join(parts)


def _build_attr_int(name: str, value: int) -> bytes:
    # AttributeProto: name=1, i=3, type=20 (INT=2)
    return _enc_str(1, name) + _enc_int(3, value) + _enc_int(20, 2)


def _build_node(op_type: str, inputs: list[str], outputs: list[str], name: str, attrs: list[bytes] = ()) -> bytes:
    parts = [_enc_str(1, item) for item in inputs]
    parts += [_enc_str(2, item) for item in outputs]
    parts.append(_enc_str(3, name))
    parts.append(_enc_str(4, op_type))
    parts += [_enc_bytes(5, attr) for attr in attrs]
    return b''.join(parts)


def compress_onnx_weights(source: Path, destination: Path, *, int8_min_elems: int = 65536, fp16_min_elems: int = 1024):
    """Compress FP32 weight initializers using opset-11-safe per-channel INT8 (large layers)
    and FP16 (medium layers) with constant-foldable Cast/Mul dequantization nodes.
    Preserves all ONNX metadata (including bound character dictionaries) verbatim."""
    import numpy as np

    buf = Path(source).read_bytes()
    out_top = []
    for fn, wt, val, raw_slice in _parse_fields(buf):
        if fn != 7 or wt != 2:  # Preserve ModelProto metadata, opset, ir_version, etc.
            out_top.append(raw_slice)
            continue
        orig_nodes, orig_inits, other_g = [], [], []
        for gfn, gwt, gval, graw in _parse_fields(val):
            if gfn == 1 and gwt == 2:
                orig_nodes.append(gval)
            elif gfn == 5 and gwt == 2:
                orig_inits.append(gval)
            else:
                other_g.append(graw)

        prepend_nodes = []
        new_inits = []
        for idx, tensor_raw in enumerate(orig_inits):
            name, _, _, arr = _parse_tensor(tensor_raw, np)
            if arr is not None and arr.ndim >= 2 and arr.size >= int8_min_elems:
                # Per-channel symmetric INT8 along output channel axis
                axis = 0 if arr.ndim == 4 else (1 if arr.shape[1] > arr.shape[0] else 0)
                reduce_axes = tuple(i for i in range(arr.ndim) if i != axis)
                max_abs = np.max(np.abs(arr), axis=reduce_axes)
                scales = np.where(max_abs > 1e-12, max_abs / 127.0, 1.0).astype('<f4')
                bcast_shape = [1] * arr.ndim
                bcast_shape[axis] = -1
                scales_b = scales.reshape(bcast_shape)
                quant = np.clip(np.round(arr / scales_b), -127, 127).astype(np.int8)
                qname, cname, sname = f'__q8_{idx}', f'__c8_{idx}', f'__s8_{idx}'
                new_inits.append(_build_tensor(qname, quant, 3, np))  # INT8 = 3
                new_inits.append(_build_tensor(sname, scales_b, 1, np))  # FLOAT32 = 1
                prepend_nodes.append(_build_node('Cast', [qname], [cname], f'__cast8_{idx}', [_build_attr_int('to', 1)]))
                prepend_nodes.append(_build_node('Mul', [cname, sname], [name], f'__mul8_{idx}'))
            elif arr is not None and arr.ndim >= 2 and arr.size >= fp16_min_elems:
                qname = f'__fp16_{idx}'
                new_inits.append(_build_tensor(qname, arr.astype('<f2'), 10, np))  # FLOAT16 = 10
                prepend_nodes.append(_build_node('Cast', [qname], [name], f'__cast16_{idx}', [_build_attr_int('to', 1)]))
            else:
                new_inits.append(tensor_raw)

        new_graph = (
            b''.join(_enc_bytes(1, node) for node in prepend_nodes)
            + b''.join(_enc_bytes(1, node) for node in orig_nodes)
            + b''.join(_enc_bytes(5, tensor) for tensor in new_inits)
            + b''.join(other_g)
        )
        out_top.append(_enc_bytes(7, new_graph))
    Path(destination).write_bytes(b''.join(out_top))


def prepare_models(target, *, download=False):
    import onnxruntime as ort

    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    for name, (folder, digest) in MODELS.items():
        url = MODEL_RELEASE + folder + name
        path = target / name
        if not path.exists() and download:
            with urllib.request.urlopen(url, timeout=60) as response, path.open('xb') as output:
                while block := response.read(1024 * 1024):
                    output.write(block)
        if not path.is_file():
            raise ValueError(f'Missing or invalid model: {name}')
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                raise ValueError(f'Missing or invalid model: {name}')
        print(f'Verified {name}')
    session = ort.InferenceSession(str(target / 'PP-OCRv6_rec_small.onnx'), providers=['CPUExecutionProvider'])
    characters = session.get_modelmeta().custom_metadata_map.get('character')
    if not characters:
        raise ValueError('Recognition model must contain its own character dictionary')
    (target / 'characters.txt').write_text(characters, encoding='utf-8')


def optimize_models(source_dir, destination_dir):
    """Pre-optimize verified upstream ONNX graphs (fold dead Identity/BN nodes) and compress
    weights into destination_dir, verifying every output model loads cleanly on CPU."""
    import onnxruntime as ort

    source = Path(source_dir)
    destination = Path(destination_dir)
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / 'characters.txt', destination / 'characters.txt')
    expected_chars = (source / 'characters.txt').read_text(encoding='utf-8')

    with tempfile.TemporaryDirectory(prefix='ocr-opt-') as temp:
        temp_dir = Path(temp)
        for name in MODELS:
            pre_opt = temp_dir / name
            opts = ort.SessionOptions()
            opts.log_severity_level = 4
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
            opts.optimized_model_filepath = str(pre_opt)
            ort.InferenceSession(str(source / name), opts, providers=['CPUExecutionProvider'])
            out_path = destination / name
            compress_onnx_weights(pre_opt, out_path)
            # Verify the compressed model loads cleanly on CPU and keeps bound character metadata
            verify_opts = ort.SessionOptions()
            verify_opts.log_severity_level = 4
            sess = ort.InferenceSession(str(out_path), verify_opts, providers=['CPUExecutionProvider'])
            if name == 'PP-OCRv6_rec_small.onnx':
                meta_chars = sess.get_modelmeta().custom_metadata_map.get('character')
                if meta_chars != expected_chars:
                    raise ValueError('Compressed recognition model lost its bound character dictionary')
            print(
                f'Optimized {name}: {(source / name).stat().st_size / 1e6:.2f} MB -> '
                f'{out_path.stat().st_size / 1e6:.2f} MB'
            )


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    parser.add_argument('--download', action='store_true')
    args = parser.parse_args()
    prepare_models(args.directory, download=args.download)
