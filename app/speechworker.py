"""Isolated Windows x64 CPU synthesis. Requests and audio stay on anonymous pipes."""
from contextlib import ExitStack
import ctypes as c
import json
import os
from pathlib import Path
import struct
import sys
import tempfile

from app.speechrhythm import apply_rhythm
from app.voicepack import verified_files


class _Matcha(c.Structure):
    _fields_ = [('model', c.c_char_p), ('vocoder', c.c_char_p), ('lexicon', c.c_char_p),
                ('tokens', c.c_char_p), ('data_dir', c.c_char_p), ('noise_scale', c.c_float),
                ('length_scale', c.c_float), ('dict_dir', c.c_char_p)]


class _Config(c.Structure):
    # sherpa-onnx 2.0.4 x64 C ABI. Unused model configurations are zero-initialized.
    _fields_ = [('vits', c.c_uint64 * 7), ('threads', c.c_int32), ('debug', c.c_int32),
                ('provider', c.c_char_p), ('matcha', _Matcha), ('kokoro', c.c_uint64 * 8),
                ('kitten', c.c_uint64 * 6), ('zipvoice', c.c_uint64 * 8),
                ('pocket', c.c_uint64 * 8), ('supertonic', c.c_uint64 * 7),
                ('rules', c.c_char_p), ('max_sentences', c.c_int32), ('fars', c.c_char_p),
                ('silence', c.c_float)]


class _Audio(c.Structure):
    _fields_ = [('samples', c.POINTER(c.c_float)), ('count', c.c_int32), ('hz', c.c_int32)]


# Letter names use the Matcha model's own phoneme inventory. The Chinese lexicon
# has no standalone letters; without these a document code like PDF is silent.
_LETTERS = ('ˈ A', 'b ˈ i', 's ˈ i', 'd ˈ i', 'ˈ i', 'ˈ ɛ f', 'ʤ ˈ i', 'ˈ A ʧ',
            'ˈ I', 'ʤ ˈ A', 'k ˈ A', 'ˈ ɛ l', 'ˈ ɛ m', 'ˈ ɛ n', 'ˈ O', 'p ˈ i',
            'k j ˈ u', 'ˈ ɑ ɹ', 'ˈ ɛ s', 't ˈ i', 'j ˈ u', 'v ˈ i',
            'd ˈ ʌ b ᵊ l j u', 'ˈ ɛ k s', 'w ˈ I', 'z ˈ i')


def _lexicon(source, dest):
    with dest.open('xb') as stream:
        stream.write(source.read().rstrip() + b'\n')
        for i, phones in enumerate(_LETTERS):
            letter = chr(65 + i)
            stream.write(f'{letter} {phones}\n{letter.lower()} {phones}\n'.encode('utf8'))


class Synth:
    def __init__(self, root, lexicon):
        if sys.platform != 'win32' or c.sizeof(c.c_void_p) != 8:
            raise RuntimeError('Windows x64 required')
        # Absolute paths, only the verified package and System32 for dependency lookup.
        self.runtime = c.CDLL(str(root / 'onnxruntime.dll'), winmode=0x900)
        dll = c.CDLL(str(root / 'sherpa-onnx-c-api.dll'), winmode=0x900)
        self.dll = dll

        def bind(name, result, *args):
            func = getattr(dll, 'SherpaOnnx' + name)
            func.argtypes = args
            func.restype = result
            return func

        create = bind('CreateOfflineTts', c.c_void_p, c.POINTER(_Config))
        self.release = bind('DestroyOfflineTts', None, c.c_void_p)
        self.generate = bind('OfflineTtsGenerate', c.POINTER(_Audio), c.c_void_p, c.c_char_p, c.c_int, c.c_float)
        self.free = bind('DestroyOfflineTtsGeneratedAudio', None, c.POINTER(_Audio))
        self.wav_size = bind('WaveFileSize', c.c_int64, c.c_int32)
        self.encode = bind('WriteWaveToBuffer', None, c.POINTER(c.c_float), c.c_int32, c.c_int32, c.c_void_p)
        cfg = _Config(threads=2, provider=b'cpu', max_sentences=1, silence=.2,
                      rules=b'phone-zh.fst,date-zh.fst,number-zh.fst')
        cfg.matcha = _Matcha(b'model-steps-3.onnx', b'vocos-16khz-univ.onnx',
                            str(lexicon).encode('utf8'), b'tokens.txt', None, .65, 1., None)
        self.handle = create(c.byref(cfg))
        if not self.handle:
            raise RuntimeError('Voice initialization failed')

    def render(self, text, speed):
        audio = self.generate(self.handle, text.encode('utf8'), 0, speed)
        if not audio:
            raise RuntimeError('No audio')
        try:
            frame = audio.contents
            if frame.hz != 16000 or not frame.samples or not 0 < frame.count <= 16000 * 180:
                raise ValueError('Invalid audio')
            result = c.create_string_buffer(self.wav_size(frame.count))
            self.encode(frame.samples, frame.count, frame.hz, result)
            if result.raw[:4] != b'RIFF' or result.raw[36:40] != b'data':
                raise ValueError('Invalid WAV header')
            return result.raw[44:]
        finally:
            self.free(audio)


def _pipe(stream, std, mode):
    if stream is not None:
        return stream.buffer
    # Windowed PyInstaller/pythonw may leave the Python streams unset.
    import msvcrt
    get = c.windll.kernel32.GetStdHandle
    get.restype = c.c_void_p
    fd = msvcrt.open_osfhandle(get(std), os.O_BINARY | (os.O_RDONLY if std == -10 else os.O_WRONLY))
    return os.fdopen(fd, mode, buffering=0)


def worker(directory):
    source = _pipe(sys.stdin, -10, 'rb')
    sink = _pipe(sys.stdout, -11, 'wb')
    with ExitStack() as stack:
        root = Path(directory).resolve()
        files = verified_files(stack, root)
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='zhixu-speech-')))
        _lexicon(files['lexicon.txt'], scratch / 'lexicon.txt')
        os.chdir(root)
        engine = Synth(root, scratch / 'lexicon.txt')
        stack.callback(engine.release, engine.handle)
        while line := source.readline(32768):
            seq, text, speed, *extra = json.loads(line)
            boundary = extra[0] if extra else ''
            if (not isinstance(text, str) or not 0 < len(text) <= 2048 or not .5 <= speed <= 2
                    or len(extra) > 1 or boundary not in ('', 'heading', 'paragraph')):
                raise ValueError('Invalid speech request')
            pcm = apply_rhythm(engine.render(text, speed), text, speed, boundary)
            sink.write(struct.pack('<II', seq, len(pcm)) + pcm)
            sink.flush()
