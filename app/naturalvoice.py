"""Asynchronous local speech queue. Audio and text never go in command arguments."""
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import struct
import sys
from time import monotonic

from PyQt6.QtCore import QCoreApplication, QProcess, QTimer

from app import voicepack
from app.speechtext import bilingual_text


_SAMPLE_RATE = 24000


class PcmPlayer:
    """Play the original 16-bit mono PCM without changing speed or pitch."""
    def __init__(self):
        from win32com.client.dynamic import Dispatch
        self._dispatch = Dispatch
        self.output = Dispatch('SAPI.SpVoice')
        self.stream = None

    def play(self, pcm):
        self.stream = self._dispatch('SAPI.SpMemoryStream')
        self.stream.Format.Type = 26  # SAPI SAFT24kHz16BitMono
        self.stream.SetData(pcm)
        self.output.SpeakStream(self.stream, 3)  # asynchronous, replace previous audio

    def finished(self):
        if not self.output.WaitUntilDone(0):
            return False
        if self.output.Status.LastHResult:
            raise RuntimeError('Audio device failed')
        self.stream = None
        return True

    def pause(self):
        self.output.Pause()

    def resume(self):
        self.output.Resume()

    def stop(self):
        if self.stream is not None:
            self.output.Speak('', 19)
            self.stream = None


@dataclass
class _Job:
    seq: int
    text: str
    rate: int
    boundary: str
    pcm: bytes | None = None


class NaturalVoice:
    """One worker per listening session, current sentence plus at most two prefetched."""
    def __init__(self, voice):
        self.player = PcmPlayer()
        self.paused = self.playing = False
        self.jobs = deque()
        self.serial = 0
        self.pending = None
        self.buffer = bytearray()
        self.process = proc = QProcess(QCoreApplication.instance())
        proc.setStandardErrorFile(QProcess.nullDevice())
        frozen = getattr(sys, 'frozen', False)
        root = Path(__file__).resolve().parents[1]
        folder = root / 'app' if frozen else root / 'build/mili/release'
        proc.start(str(folder / 'zhixu-mili.exe'), [voicepack.BUILTIN[voice]])

    def _append(self, text, rate, boundary):
        self.serial += 1
        self.jobs.append(_Job(self.serial, text, rate, boundary))

    def speak(self, text, preferred, rate, boundary=''):
        if self.jobs and (self.jobs[0].text, self.jobs[0].rate, self.jobs[0].boundary) != (text, rate, boundary):
            self.jobs.clear()
        if not self.jobs:
            self._append(text, rate, boundary)
        self._pump()

    def prefetch(self, items, rate):
        for index, sentence in enumerate(items[:2], start=1):
            if index >= len(self.jobs):
                self._append(sentence.text, rate, sentence.boundary)
        self._pump()

    def _pump(self):
        proc = self.process
        if proc.state() == QProcess.ProcessState.NotRunning:
            raise RuntimeError('Voice worker unavailable')
        if self.pending is not None:
            self.buffer.extend(proc.readAllStandardOutput())
            if monotonic() > self.deadline:
                raise TimeoutError('Voice worker timed out')
            if len(self.buffer) >= 8:
                seq, size = struct.unpack_from('<II', self.buffer)
                if seq != self.pending or not 0 < size <= _SAMPLE_RATE * 180 * 2 or size % 2:
                    raise ValueError('Bad speech response')
                if len(self.buffer) >= size + 8:
                    for job in self.jobs:
                        if job.seq == seq:
                            job.pcm = bytes(self.buffer[8:8 + size])
                            break
                    del self.buffer[:8 + size]
                    self.pending = None
        if not self.playing and self.jobs and self.jobs[0].pcm and not self.paused:
            self.player.play(self.jobs[0].pcm)
            self.playing = True
        if self.pending is None:
            job = next((item for item in self.jobs if item.pcm is None), None)
            if job:
                text = bilingual_text(job.text)
                speed = voicepack.SPEEDS[job.rate]
                payload = json.dumps([job.seq, text, speed, job.boundary]).encode('ascii') + b'\n'
                if proc.write(payload) != len(payload):
                    raise OSError('Voice request failed')
                self.pending = job.seq
                self.deadline = monotonic() + 30

    def finished(self):
        self._pump()
        if self.playing and self.player.finished():
            self.jobs.popleft()
            self.playing = False
            return True
        return False

    def pause(self):
        if self.playing:
            self.player.pause()
        self.paused = True
        self.paused_at = monotonic()

    def resume(self):
        if self.pending is not None:
            self.deadline += monotonic() - self.paused_at
        if self.playing:
            self.player.resume()
        self.paused = False

    def stop(self):
        self.jobs.clear()
        self.player.stop()
        if self.paused and self.playing:
            self.player.resume()
        if self.paused and self.pending is not None:
            self.deadline += monotonic() - self.paused_at
        self.playing = self.paused = False

    def close(self):
        proc = self.process
        if proc.state() == QProcess.ProcessState.NotRunning:
            proc.deleteLater()
            return
        proc.finished.connect(proc.deleteLater)
        proc.closeWriteChannel()
        QTimer.singleShot(3000, proc.kill)
