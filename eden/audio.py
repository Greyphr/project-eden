"""Small audio helpers shared by the voice code (standard library only, so they are easy to test).

Audio everywhere in Eden is 16 kHz, mono, 16-bit little-endian PCM. A "frame" is whatever one WebSocket message holds
(the browser and the wake client both send 20 ms = 640 bytes)."""
from __future__ import annotations

import math
from array import array

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2


def rms(pcm: bytes) -> float:
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    return math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0


class SpeechGate:
    """Decides frame by frame whether there is speech, relative to the room's own noise level.

    A fixed loudness limit fails on a quiet microphone: the person talks but nothing counts as speech, so the voice
    check waits until it times out. Here the limit follows the quietest recent frames (3x the noise floor), but it
    is never below `floor_min` (silence stays silence) and never above `ceiling` (the old fixed limit), so this can
    only ever be MORE willing to hear a quiet voice, never less."""

    def __init__(self, floor_min: float = 120.0, ceiling: float = 400.0, factor: float = 3.0):
        self.floor_min, self.ceiling, self.factor = floor_min, ceiling, factor
        self.noise: float | None = None

    def is_speech(self, level: float) -> bool:
        # The floor drops to a quiet frame at once and creeps up very slowly (about 7 s to double), so speech does not drag it up.
        self.noise = level if self.noise is None else min(level, self.noise * 1.002 + 0.1)
        return level >= min(max(self.noise * self.factor, self.floor_min), self.ceiling)
