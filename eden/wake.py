"""Server side of the wake-word voice session: reading the wake client's opening message and checking the voice
from the audio it sends.

How the wake client talks to /ws/wake (a native program on your PC, see wake/README.md):
  1. text   {"type": "wake", "preroll_frames": N}   the next N binary frames are the ~2 s BEFORE the wake word
                                                     was recognised, so they contain the wake phrase itself
  2. binary N pre-roll frames, then live microphone frames (20 ms each), until the session ends
  3. text   {"type": "stop"}                        when the client is done
The pre-roll is used for the voice check only. It is never replayed to Gemini, so Gemini does not hear the wake
phrase and answers what was said after it.

This module needs only the standard library plus eden.audio. `receive` is any async callable returning
Starlette-style messages ({"type": "websocket.receive", "bytes": ..., "text": ...} or {"type": "websocket.disconnect"}).
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .audio import BYTES_PER_SECOND, SpeechGate, rms

MAX_AUDIO_FRAME = 64 * 1024
MAX_PREROLL_FRAMES = 200        # 4 seconds
HELLO_TIMEOUT_S = 5.0
LOG_MAX_CHARS = 300             # the host client caps lines too; enforce it again at the server

Receive = Callable[[], Awaitable[dict]]


class WakeProtocolError(Exception):
    pass


@dataclass
class WakeAudio:
    live_frames: list[bytes] = field(default_factory=list)   # everything after the pre-roll, for replay to Gemini
    speech: bytes = b""                                       # only the frames that held speech, for the voice check
    seconds: float = 0.0                                      # how much speech that is


async def read_wake_hello(receive: Receive, timeout_s: float = HELLO_TIMEOUT_S,
                          on_event: Callable[..., None] | None = None,
                          on_log: Callable[[str], None] | None = None) -> int | None:
    """The client's first message. Returns the pre-roll length, or None if the client left or said stop.

    Log lines sent just before the hello are skipped, not treated as a bad handshake. on_event lets the voice
    session publish a notice about a rejected wake client without passing any audio.
    """
    on_event = on_event or (lambda kind, **data: None)
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            on_event("notice", text="The wake client did not introduce itself.")
            raise WakeProtocolError("The wake client did not introduce itself.") from None
        try:
            msg = await asyncio.wait_for(receive(), timeout=remaining)
        except asyncio.TimeoutError:
            on_event("notice", text="The wake client did not introduce itself.")
            raise WakeProtocolError("The wake client did not introduce itself.") from None
        if msg.get("type") == "websocket.disconnect":
            return None
        raw = msg.get("text") or ""
        if consume_wake_log(raw, on_log):
            continue
        try:
            hello = json.loads(raw)
        except (TypeError, ValueError):
            hello = None
        if not isinstance(hello, dict):
            on_event("notice", text="The wake client must start with a wake message.")
            raise WakeProtocolError("The wake client must start with a wake message.")
        if hello.get("type") == "stop":
            return None
        n = hello.get("preroll_frames")
        if hello.get("type") != "wake" or not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= MAX_PREROLL_FRAMES:
            on_event("notice", text="The wake client must start with a wake message.")
            raise WakeProtocolError("The wake client must start with a wake message.")
        return n


def consume_wake_log(raw: str, on_log: Callable[[str], None] | None = None) -> bool:
    """Handle a client log line. Returns True when the text was a log message (valid or not), so callers can skip it.

    Bad or oversized lines are ignored, never treated as protocol errors or as a stop command, and a failing
    publisher cannot break the audio loop. A log is skipped even when there is no publisher attached.
    """
    if not raw:
        return False
    try:
        message = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(message, dict) or message.get("type") != "log":
        return False
    text = message.get("text")
    if on_log is not None and isinstance(text, str) and len(text) <= LOG_MAX_CHARS:
        try:
            on_log(text)
        except Exception:
            pass
    return True


async def skip_frames(receive: Receive, n: int, *, on_log: Callable[[str], None] | None = None) -> bool:
    """Read and throw away the next n audio frames (the pre-roll of a session that is not being checked).
    Returns False if the client left."""
    seen = 0
    while seen < n:
        msg = await receive()
        if msg.get("type") == "websocket.disconnect":
            return False
        if msg.get("bytes") is not None:
            seen += 1
        elif msg.get("text"):
            if consume_wake_log(msg["text"], on_log):
                continue
            if _is_stop(msg["text"]):
                return False
    return True


def _is_stop(raw: str) -> bool:
    try:
        j = json.loads(raw)
    except (TypeError, ValueError):
        return False
    return isinstance(j, dict) and j.get("type") == "stop"


async def collect_wake_speech(receive: Receive, preroll_n: int, *, need_s: float, min_s: float, grace_s: float,
                              timeout_s: float, clock: Callable[[], float] = time.monotonic,
                              on_log: Callable[[str], None] | None = None) -> WakeAudio | None:
    """Listen until there is enough speech for a voice check, counting the wake phrase from the pre-roll.

    Done when `need_s` seconds of speech are heard, or when `grace_s` seconds have passed and at least `min_s` of
    speech is there (someone who says only the wake word and then waits still gets checked, a little less
    accurately). Raises asyncio.TimeoutError if `timeout_s` passes first. Returns None if the client left."""
    gate, speech, live, seen = SpeechGate(), bytearray(), [], 0
    start = clock()
    deadline = start + timeout_s
    while True:
        heard = len(speech) / BYTES_PER_SECOND
        if heard >= need_s or (clock() - start >= grace_s and heard >= min_s):
            return WakeAudio(live, bytes(speech), heard)
        remaining = deadline - clock()
        if remaining <= 0:
            raise asyncio.TimeoutError
        msg = await asyncio.wait_for(receive(), timeout=remaining)
        if msg.get("type") == "websocket.disconnect":
            return None
        frame = msg.get("bytes")
        if frame is not None:
            if len(frame) > MAX_AUDIO_FRAME:
                continue
            seen += 1
            if gate.is_speech(rms(frame)):
                speech += frame
            if seen > preroll_n:
                live.append(frame)
        elif msg.get("text"):
            if consume_wake_log(msg["text"], on_log):
                continue
            if _is_stop(msg["text"]):
                return None
