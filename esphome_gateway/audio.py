"""End-of-speech detection and PCM helpers (16-bit signed mono)."""
from __future__ import annotations

import io
import math
import wave
from array import array
from enum import Enum
from typing import Callable

SAMPLE_RATE = 16000
_FRAME_MS = 30
_FRAME_BYTES = SAMPLE_RATE * _FRAME_MS // 1000 * 2
# Consecutive speech frames that count as speech, so a click doesn't start a command
_START_FRAMES = 3


class Endpoint(Enum):
    LISTENING = "listening"
    FINISHED = "finished"  # a command was spoken and has ended
    NO_SPEECH = "no_speech"


class Endpointer:
    """Decides when a command is complete. The ESPHome device streams until it is told to stop."""

    def __init__(self, is_speech: Callable[[bytes, int], bool], silence_ms: int = 800,
                 no_speech_s: float = 5.0, max_s: float = 15.0):
        self._is_speech = is_speech
        self._silence_ms = silence_ms
        self._no_speech_ms = no_speech_s * 1000
        self._max_ms = max_s * 1000
        self._pending = bytearray()
        self._elapsed_ms = 0
        self._speech_run = 0
        self._silent_ms = 0
        self._heard_speech = False

    @property
    def heard_speech(self) -> bool:
        return self._heard_speech

    def feed(self, pcm: bytes) -> Endpoint:
        self._pending += pcm
        while len(self._pending) >= _FRAME_BYTES:
            frame = bytes(self._pending[:_FRAME_BYTES])
            del self._pending[:_FRAME_BYTES]
            self._elapsed_ms += _FRAME_MS
            if self._is_speech(frame, SAMPLE_RATE):
                self._speech_run += 1
                self._silent_ms = 0
                self._heard_speech = self._heard_speech or self._speech_run >= _START_FRAMES
            else:
                self._speech_run = 0
                self._silent_ms += _FRAME_MS
            if self._heard_speech and (self._silent_ms >= self._silence_ms or self._elapsed_ms >= self._max_ms):
                return Endpoint.FINISHED
            if not self._heard_speech and self._elapsed_ms >= self._no_speech_ms:
                return Endpoint.NO_SPEECH
        return Endpoint.LISTENING


def levels(pcm: bytes) -> tuple[float, float]:
    """Peak and average (RMS) level in dBFS; -inf for pure silence."""
    samples = array("h", pcm[: len(pcm) // 2 * 2])
    if not samples:
        return -math.inf, -math.inf

    def dbfs(value: float) -> float:
        return 20 * math.log10(value / 32768) if value else -math.inf

    peak = max(max(samples), -min(samples))
    return dbfs(peak), dbfs(math.sqrt(sum(s * s for s in samples) / len(samples)))


def to_wav(pcm: bytes, sample_rate: int) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return out.getvalue()


def from_wav(data: bytes) -> tuple[bytes, int]:
    """Mono 16-bit PCM and its sample rate; of a stereo file the left channel."""
    with wave.open(io.BytesIO(data), "rb") as wav:
        channels, rate = wav.getnchannels(), wav.getframerate()
        if wav.getsampwidth() != 2:
            raise ValueError("only 16-bit WAV files can be played")
        pcm = wav.readframes(wav.getnframes())
    if channels > 1:
        pcm = array("h", pcm)[::channels].tobytes()
    return pcm, rate


def resample(pcm: bytes, source_rate: int, target_rate: int = SAMPLE_RATE) -> bytes:
    """Linear interpolation, good enough for speech on a small speaker."""
    if source_rate == target_rate or not pcm:
        return pcm
    source = array("h", pcm[: len(pcm) // 2 * 2])
    length = len(source) * target_rate // source_rate
    target = array("h", bytes(length * 2))
    last = len(source) - 1
    for i in range(length):
        position = i * source_rate / target_rate
        left = int(position)
        right = min(left + 1, last)
        target[i] = int(source[left] + (source[right] - source[left]) * (position - left))
    return target.tobytes()


# ESPHome's software volume is linear in dB over this range, Hannah's is linear in amplitude
_ESPHOME_RANGE_DB = 49.0


def to_esphome_volume(percent: int) -> float:
    """The media player value that sounds like this percentage on a Hannah satellite."""
    if percent <= 0:
        return 0.0
    return max(0.01, 1 + 20 * math.log10(percent / 100) / _ESPHOME_RANGE_DB)


def from_esphome_volume(volume: float) -> int:
    if volume <= 0:
        return 0
    return min(100, round(100 * 10 ** ((volume - 1) * _ESPHOME_RANGE_DB / 20)))
