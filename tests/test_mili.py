"""Check the real worker when built. No speakers, network, or installed voice packs."""
from pathlib import Path
import json
import struct
import subprocess

import pytest

from app import voicepack
from app.speechtext import bilingual_text


WORKER = Path(__file__).resolve().parents[1] / 'build/mili/release/zhixu-mili.exe'


@pytest.mark.skipif(not WORKER.is_file(), reason='Build with packaging/build_mili.py first')
def test_builtin_speech_protocol_and_rate(tmp_path):
    assert voicepack.SPEEDS[voicepack.DEFAULT_RATE] == 1.1
    text = '明天早上 9:30，我们在一楼的 Coffee Lab 见吧。'
    requests = b''.join((json.dumps([index, text, rate, '']) + '\n').encode('ascii')
                        for index, rate in enumerate((1.0, 1.1), start=1))
    voices = set()
    for name in voicepack.BUILTIN.values():
        data = subprocess.run([str(WORKER), name], input=requests, capture_output=True,
                              check=True, cwd=tmp_path, timeout=45).stdout
        sizes = []
        for index in (1, 2):
            seq, size = struct.unpack_from('<II', data)
            assert seq == index and 0 < size <= 24000 * 2 * 180 and size % 2 == 0
            pcm = data[8:8 + size]
            assert len(pcm) == size and any(pcm)
            data = data[8 + size:]
            sizes.append(size)
        assert not data and sizes[1] < sizes[0]
        voices.add(pcm)
    assert len(voices) == 3


@pytest.mark.skipif(not WORKER.is_file(), reason='Build with packaging/build_mili.py first')
@pytest.mark.parametrize('voice', voicepack.BUILTIN.values())
@pytest.mark.parametrize('rate', [min(voicepack.SPEEDS.values()), voicepack.SPEEDS[voicepack.DEFAULT_RATE],
                                  max(voicepack.SPEEDS.values())])
def test_number_and_title_audio_and_pause_bounds(voice, rate):
    texts = ['（一）节能措施', '一', '节能措施', '第十二章 办理流程', '第十二章', '办理流程',
             '准备完毕，方可通行。', '书籍、照片和实物。']
    requests = ''.join(json.dumps([i, bilingual_text(t), rate, '']) + '\n'
                       for i, t in enumerate(texts))
    data = subprocess.run([str(WORKER), voice], input=requests.encode('ascii'), capture_output=True,
                          check=True, timeout=45).stdout
    clips = []
    for i in range(len(texts)):
        seq, size = struct.unpack_from('<II', data)
        assert seq == i and 0 < size <= len(data) - 8
        clips.append(data[8:8 + size])
        data = data[8 + size:]
    assert not data
    assert clips[0] == clips[1] + clips[2]
    assert clips[3] == clips[4] + clips[5]
    # Inspect the actual 24 kHz mono output in 10 ms windows, excluding lead-in and tail.
    for clip in clips[6:]:
        samples = memoryview(clip).cast('h')
        active = [i for i in range(0, len(samples), 240) if max(map(abs, samples[i:i+240])) > 400]
        gap_ms = max(b - a - 240 for a, b in zip(active, active[1:])) / 24
        assert 40 <= gap_ms * rate <= 550
