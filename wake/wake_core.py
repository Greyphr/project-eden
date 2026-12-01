"""The logic of the Eden wake-word program, with no microphone, speaker, network library or model in it.

Everything that touches hardware or the network is in eden_wake.py and is handed to the classes here, so this file
can be tested anywhere (tests/test_wake_core.py). Standard library only.

Audio: the microphone is 16 kHz mono 16-bit, cut into 20 ms frames (640 bytes). Eden's voice comes back as 24 kHz."""
from __future__ import annotations

import asyncio
import json
import math
import os
import threading
import time
from array import array
from collections import deque
from pathlib import Path
from typing import Callable, Mapping

SAMPLE_RATE = 16000
FRAME_SAMPLES = 320                    # 20 ms
FRAME_BYTES = FRAME_SAMPLES * 2
DETECT_FRAMES = 4                      # the wake word model wants 80 ms (1280 samples) at a time
PLAY_RATE = 24000
LOG_MAX_CHARS = 300                    # each log line sent to Eden is capped
LOG_MAX_PER_MINUTE = 20                # client-side rate limit, independent of audio
LOG_WINDOW_S = 60.0


def rms(pcm: bytes) -> float:
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    return math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0


class SpeechGate:
    """Same idea and numbers as eden/audio.py SpeechGate (a test keeps the two in step)."""

    def __init__(self, floor_min: float = 120.0, ceiling: float = 400.0, factor: float = 3.0):
        self.floor_min, self.ceiling, self.factor = floor_min, ceiling, factor
        self.noise: float | None = None

    def is_speech(self, level: float) -> bool:
        self.noise = level if self.noise is None else min(level, self.noise * 1.002 + 0.1)
        return level >= min(max(self.noise * self.factor, self.floor_min), self.ceiling)


class PreRoll:
    """The last couple of seconds of microphone audio, kept in memory only. When the wake word is heard this is sent
    first, so the server can check your voice from the wake phrase itself. Nothing is kept once it scrolls past."""

    def __init__(self, seconds: float = 2.0):
        self._frames: deque[bytes] = deque(maxlen=max(1, int(seconds * SAMPLE_RATE / FRAME_SAMPLES)))

    def push(self, frame: bytes) -> None:
        self._frames.append(frame)

    def frames(self) -> list[bytes]:
        return list(self._frames)

    def clear(self) -> None:
        self._frames.clear()


class Batcher:
    """Groups 20 ms frames into the 80 ms chunks the wake word model wants."""

    def __init__(self, frames_per_chunk: int = DETECT_FRAMES):
        self.n, self._buf = frames_per_chunk, []

    def push(self, frame: bytes) -> bytes | None:
        self._buf.append(frame)
        if len(self._buf) < self.n:
            return None
        chunk, self._buf = b"".join(self._buf), []
        return chunk

    def reset(self) -> None:
        self._buf = []


class Trigger:
    """Turns the model's scores into 'the wake word was said'. `hits` consecutive chunks at or above the threshold
    are needed (a single noisy chunk is not enough), and after each session it stays quiet for `cooldown` seconds
    so Eden's own voice or the end of the session cannot set it off again."""

    def __init__(self, threshold: float = 0.5, hits: int = 1, clock: Callable[[], float] = time.monotonic):
        self.threshold, self.hits_needed, self.clock = threshold, hits, clock
        self._hits, self._blocked_until = 0, 0.0

    def block(self, seconds: float) -> None:
        self._blocked_until = self.clock() + seconds
        self._hits = 0

    def update(self, score: float) -> bool:
        if self.clock() < self._blocked_until:
            self._hits = 0
            return False
        self._hits = self._hits + 1 if score >= self.threshold else 0
        if self._hits >= self.hits_needed:
            self._hits = 0
            return True
        return False


class PlaybackBuffer:
    """What Eden says, waiting to be played. The sound card asks for audio from its own thread (pull); the network code
    adds it (push), hence the lock. busy() stays true briefly after the last sound so the microphone does not hear the
    tail of Eden's voice."""

    def __init__(self, tail_s: float = 0.4, clock: Callable[[], float] = time.monotonic):
        self._buf, self._lock, self._tail_s, self._clock = bytearray(), threading.Lock(), tail_s, clock
        self._quiet_at = 0.0

    def push(self, data: bytes) -> None:
        with self._lock:
            self._buf += data

    def pull(self, n: int) -> bytes:
        """Exactly n bytes: audio if there is any, silence for the rest."""
        with self._lock:
            n -= n % 2
            out = bytes(self._buf[:n])
            del self._buf[:n]
            if out:
                self._quiet_at = self._clock() + self._tail_s
        return out + b"\0" * (n - len(out))

    def flush(self) -> None:
        with self._lock:
            self._buf.clear()

    def busy(self) -> bool:
        with self._lock:
            return bool(self._buf) or self._clock() < self._quiet_at


class IdleTracker:
    """When should a wake session end? When nobody has said anything for a while and Eden is not talking.
    `no_speech_s` is the patience for someone who said only the wake word; `idle_s` is the pause after a reply
    (time to ask a follow-up before Eden goes back to listening). It never expires while the server says a command
    is still pending, up to `max_pending_s` in case the "finished" message is lost."""

    def __init__(self, no_speech_s: float = 10.0, idle_s: float = 8.0, clock: Callable[[], float] = time.monotonic,
                 max_pending_s: float = 180.0):
        self.no_speech_s, self.idle_s, self.clock = no_speech_s, idle_s, clock
        self.last, self.engaged = clock(), False
        self.max_pending_s, self.pending_since = max_pending_s, None

    def command(self, pending: bool) -> None:
        if pending:
            if self.pending_since is None:
                self.pending_since = self.clock()
        elif self.pending_since is not None:
            self.pending_since = None
            self.last, self.engaged = self.clock(), True   # the follow-up window starts now

    def user_spoke(self) -> None:
        self.last, self.engaged = self.clock(), True

    def model_audio(self) -> None:
        self.last, self.engaged = self.clock(), True

    def expired(self, busy: bool) -> bool:
        if busy:
            return False
        if self.pending_since is not None and self.clock() - self.pending_since < self.max_pending_s:
            return False
        return self.clock() - self.last > (self.idle_s if self.engaged else self.no_speech_s)


class LogForwarder:
    """Print a client log line locally and, while a session is open, mirror it to Eden.

    `log` stays synchronous so Session's existing callback contract does not change. Sends are scheduled on the
    running loop; lines are capped and rate limited before they ever reach the socket, and `drain()` stops
    forwarding when the session ends.
    """

    def __init__(self, ws, log: Callable[[str], None] = print, clock: Callable[[], float] = time.monotonic):
        self.ws, self.log, self.clock = ws, log, clock
        self._sent: deque[float] = deque()
        self._pending: set[asyncio.Task] = set()
        self._active = True

    def __call__(self, message: str) -> None:
        text = str(message)
        self.log(text)
        if not self._active:
            return
        now = self.clock()
        while self._sent and self._sent[0] <= now - LOG_WINDOW_S:
            self._sent.popleft()
        if len(self._sent) >= LOG_MAX_PER_MINUTE:
            return
        self._sent.append(now)
        task = asyncio.create_task(self._send(text[:LOG_MAX_CHARS]))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _send(self, text: str) -> None:
        try:
            await self.ws.send(json.dumps({"type": "log", "text": text}))
        except asyncio.CancelledError:
            pass
        except Exception:
            pass                            # a log can never end the voice session

    async def drain(self) -> None:
        self._active = False
        if self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)


def load_token(env: Mapping[str, str], path: str | None = None) -> str:
    """The device token: the --token-file path, else $EDEN_DEVICE_TOKEN, else ~/.eden-wake/token."""
    raw = ""
    if path:
        p = Path(path).expanduser()
        if not p.is_file():
            raise SystemExit(f"Token file not found: {p}")
        raw = p.read_text(encoding="utf-8")
    elif env.get("EDEN_DEVICE_TOKEN"):
        raw = env["EDEN_DEVICE_TOKEN"]
    else:
        default = Path(env.get("USERPROFILE") or os.path.expanduser("~")) / ".eden-wake" / "token"
        if default.is_file():
            raw = default.read_text(encoding="utf-8")
    token = raw.strip()
    if len(token) < 20 or any(c.isspace() for c in token):
        raise SystemExit("No device token found. Create one with:\n"
                         "  docker compose run --rm eden python -m eden.cli create-device --user YOU --name desk-pc\n"
                         "then save it in %USERPROFILE%\\.eden-wake\\token (or set EDEN_DEVICE_TOKEN).")
    return token


class Session:
    """One conversation after the wake word. `ws` is a connected WebSocket (anything with async send(), async
    iteration and close()), `mic` an asyncio.Queue of 20 ms frames, `player` a PlaybackBuffer.

    Sends the pre-roll, streams the microphone, plays Eden's audio, and ends on silence, error, or the server
    closing. While Eden is talking the microphone is muted (zeros are sent instead) unless `allow_barge_in`,
    because speakers feed Eden's own voice back into the microphone. Headphones make barge-in safe."""

    def __init__(self, ws, mic: "asyncio.Queue[bytes | None]", preroll: list[bytes], player: PlaybackBuffer, *,
                 idle: IdleTracker, allow_barge_in: bool = False, log: Callable[[str], None] = print):
        self.ws, self.mic, self.preroll, self.player = ws, mic, preroll, player
        self.idle, self.allow_barge_in, self.log = idle, allow_barge_in, log
        self.gate = SpeechGate()
        self.verified: bool | None = None

    async def run(self) -> str:
        await self.ws.send(json.dumps({"type": "wake", "preroll_frames": len(self.preroll)}))
        for frame in self.preroll:
            await self.ws.send(frame)
        tasks = [asyncio.create_task(c) for c in (self._send_mic(), self._receive(), self._watch_idle())]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            first = next(iter(done))
            reason = f"error: {type(first.exception()).__name__}" if first.exception() else first.result()
        finally:
            for t in tasks:
                t.cancel()
        try:
            await self.ws.send(json.dumps({"type": "stop"}))
        except Exception:
            pass
        return reason

    async def _send_mic(self) -> str:
        while True:
            frame = await self.mic.get()
            if frame is None:
                return "microphone closed"
            speaking = self.gate.is_speech(rms(frame))
            if self.player.busy() and not self.allow_barge_in:
                frame = b"\0" * len(frame)           # keep the stream steady but do not let Eden hear itself
            elif speaking:
                self.idle.user_spoke()
            await self.ws.send(frame)

    async def _receive(self) -> str:
        async for msg in self.ws:
            if isinstance(msg, (bytes, bytearray)):
                self.player.push(bytes(msg))
                self.idle.model_audio()
                continue
            try:
                m = json.loads(msg)
            except ValueError:
                continue
            kind = m.get("type") if isinstance(m, dict) else None
            if kind == "command":
                self.idle.command(bool(m.get("pending")))
            elif kind == "interrupted":
                self.player.flush()
            elif kind == "speaker":
                self._on_speaker(m)
            elif kind == "ready":
                self.verified = m.get("verified")
                self.log("Listening." if self.verified else "Listening (limited: voice not verified).")
            elif kind == "transcript":
                self.log(f"  {m.get('who', '?')}: {m.get('text', '')}".rstrip())
            elif kind in ("notice", "error"):
                self.log(str(m.get("text", "")))
                if kind == "error":
                    return "error"
        return "closed"

    def _on_speaker(self, m: dict) -> None:
        status, extra = m.get("status"), ""
        if m.get("score") is not None:
            extra = f" (score {m['score']:.2f}, needs {m.get('threshold')}, {m.get('seconds', '?')} s of speech, {m.get('ms', '?')} ms)"
        self.log({"match": "Voice verified.", "mismatch": "Voice did not match.", "unavailable": "Voice check unavailable.",
                  "not_enrolled": "Voice not enrolled.", "disabled": "Voice ID is off."}.get(status, f"Voice check: {status}") + extra)

    async def _watch_idle(self) -> str:
        while True:
            await asyncio.sleep(0.1)
            if self.idle.expired(self.player.busy()):
                return "idle"
