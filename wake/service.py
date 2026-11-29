"""Wake-word detection service. No microphone and no internet at runtime.

An Eden client (never a browser) connects to /stream, sends one text
{"type": "auth", "token": "..."} message, then streams 20 ms PCM16 16 kHz mono frames
(640 bytes). Scoring runs in a thread executor so the event loop stays responsive.
On a trigger the service sends {"type": "wake", ...}, then the pre-roll frames as
binary, and stays disarmed until the client sends {"type": "resume"}.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

try:  # package import in tests; plain module import inside the container
    from .wake_core import FRAME_BYTES, Batcher, PreRoll, SpeechGate, Trigger, rms
except ImportError:  # pragma: no cover - exercised by the container, not unit tests
    from wake_core import FRAME_BYTES, Batcher, PreRoll, SpeechGate, Trigger, rms

log = logging.getLogger("wake.service")

MAX_AUDIO_QUEUE = 50          # ~1 s of 20 ms frames; oldest frames are dropped when full
MAX_BATCH_QUEUE = 8           # ~0.64 s of 80 ms batches; oldest batches are dropped when full


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


async def push_latest(queue: asyncio.Queue, item: object) -> None:
    """Bounded queue: never grow without limit; the newest audio is more useful than the oldest."""
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        queue.get_nowait()
        queue.put_nowait(item)


def drain(queue: asyncio.Queue) -> None:
    while not queue.empty():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            return


def _load_token(path: str | None) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        # Never log the token (or its contents); fail closed by accepting no clients.
        log.warning("Wake token file is unavailable; /stream will reject every client.")
        return ""


class Detector(Protocol):
    def score(self, chunk: bytes) -> float:
        """Score one 80 ms (1280 sample) chunk of 16 kHz PCM16 audio."""
        ...


class OpenWakeWordDetector:
    """The real model. Imported lazily so unit tests need no model or onnxruntime."""

    def __init__(self, model_dir: str | None = None):
        import numpy as np
        import openwakeword

        directory = Path(model_dir or os.environ.get("MODEL_DIR", "/models"))
        configured = os.environ.get("WAKE_MODEL", str(directory / "hey_jarvis.onnx"))
        model_path = Path(configured)
        if not model_path.is_absolute():
            model_path = directory / model_path
        if model_path.suffix.lower() != ".onnx":
            raise ValueError("WAKE_MODEL must point to an .onnx file.")
        if not model_path.is_file():
            raise FileNotFoundError(f"Wake model not found: {model_path}")
        for name in ("melspectrogram.onnx", "embedding_model.onnx"):
            if not (directory / name).is_file():
                raise FileNotFoundError(f"openWakeWord model not found: {directory / name}")

        self.name = model_path.name
        self._np = np
        self._model = openwakeword.Model(
            wakeword_models=[str(model_path)],
            inference_framework="onnx",
            melspec_model_path=str(directory / "melspectrogram.onnx"),
            embedding_model_path=str(directory / "embedding_model.onnx"),
            vad_threshold=0,
            ncpu=1,
        )

    def score(self, chunk: bytes) -> float:
        scores = self._model.predict(self._np.frombuffer(chunk, dtype=self._np.int16))
        return float(max(scores.values(), default=0.0))

    def reset(self) -> None:
        self._model.reset()


class WakeConnection:
    """One authenticated stream. All audio buffers are bounded and drop oldest first."""

    def __init__(self, ws: WebSocket, detector: Detector, executor: ThreadPoolExecutor, *,
                 token: str, preroll_seconds: float, threshold: float, hits: int, cooldown: float):
        self.ws, self.detector, self.executor = ws, detector, executor
        self.token, self.cooldown = token, cooldown
        self.frames: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue(maxsize=MAX_AUDIO_QUEUE)
        self.batches: asyncio.Queue[tuple[int, bytes, bool]] = asyncio.Queue(maxsize=MAX_BATCH_QUEUE)
        self.preroll = PreRoll(preroll_seconds)
        self.batcher = Batcher()
        self.trigger = Trigger(threshold, hits)
        self.gate = SpeechGate()
        self.resume = asyncio.Event()
        self.armed = True
        self.generation = 0      # stale audio from before a trigger/resume is ignored, even if it arrives late
        self._speech_in_batch = False

    async def _fail(self, error: str, code: int) -> None:
        try:
            await self.ws.send_json({"type": "error", "error": error})
            await self.ws.close(code=code)
        except (RuntimeError, WebSocketDisconnect):
            pass

    def _rearm(self) -> None:
        """Handled by the receive task, so a resume is applied before any audio that follows it."""
        self.armed = True
        self.generation += 1        # frames from the old session are discarded by the detect task
        self.trigger.block(0)       # drop any hits left over from before the session
        self.batcher.reset()
        self.preroll.clear()
        self._speech_in_batch = False
        drain(self.frames)
        drain(self.batches)
        reset = getattr(self.detector, "reset", None)
        if reset is not None:
            reset()                 # buffer clear only; no need to occupy the inference thread
        self.resume.set()

    async def _receive_loop(self) -> None:
        while True:
            message = await self.ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("text") is not None:
                try:
                    obj = json.loads(message["text"])
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("type") == "resume":
                    self._rearm()
                    try:
                        await self.ws.send_json({"type": "resumed"})
                    except (RuntimeError, WebSocketDisconnect):
                        return
                continue
            frame = message.get("bytes")
            if frame is None:
                continue
            if len(frame) != FRAME_BYTES:
                await self._fail("bad_frame", 1003)
                return
            await push_latest(self.frames, (self.generation, bytes(frame)))

    async def _detect_loop(self) -> None:
        while True:
            generation, frame = await self.frames.get()
            if generation != self.generation:
                continue
            self.preroll.push(frame)
            if self.gate.is_speech(rms(frame)):
                self._speech_in_batch = True
            chunk = self.batcher.push(frame)
            if chunk is not None:
                await push_latest(self.batches, (generation, chunk, self._speech_in_batch))
                self._speech_in_batch = False

    async def _infer_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            if not self.armed:
                await self.resume.wait()
                self.resume.clear()
                continue                     # _rearm() already reset every buffer

            generation, chunk, speaking = await self.batches.get()
            if generation != self.generation:
                continue
            try:
                # Shield the in-flight score: cancelling the task on disconnect must not cancel the
                # concurrent future (Python 3.14 surfaces that as CancelledError during shutdown).
                score = await asyncio.shield(loop.run_in_executor(self.executor, self.detector.score, chunk))
            except Exception as exc:
                log.warning("Wake scoring failed (%s)", type(exc).__name__)
                await self._fail("detector_error", 1011)
                return
            if generation != self.generation or not self.armed:
                continue                     # a resume arrived while this score was being computed
            if not speaking:
                self.trigger.update(0.0)   # silence breaks a run of consecutive hits
                continue
            score = float(score)
            if not self.trigger.update(score):
                continue

            frames = self.preroll.frames()
            # Disarm before sending: a resume that arrives mid-send must not be overwritten.
            self.armed = False                 # only {"type": "resume"} may re-arm this stream
            self.generation += 1               # audio already in flight belongs to the session that just ended
            self.trigger.block(self.cooldown)
            self.batcher.reset()
            self.preroll.clear()
            drain(self.frames)
            drain(self.batches)

            await self.ws.send_json({"type": "wake", "score": score, "preroll_frames": len(frames)})
            for frame in frames:
                await self.ws.send_bytes(frame)

    async def run(self) -> None:
        tasks = [asyncio.create_task(c) for c in (self._receive_loop(), self._detect_loop(), self._infer_loop())]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if task.cancelled():
                    continue
                error = task.exception()
                if error and not isinstance(error, WebSocketDisconnect):
                    log.warning("Wake stream task ended (%s)", type(error).__name__)
        except asyncio.CancelledError:
            # The server (or TestClient) cancelled this handler during shutdown. A disconnect is a normal
            # end for a stream: stop the child tasks and return cleanly instead of leaking cancellation
            # into the ASGI app, where it is reported as a failed websocket session.
            pass
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                pass


def create_app(*, token: str | None = None, detector: Detector | None = None,
               model_dir: str | None = None, preroll_seconds: float | None = None,
               threshold: float | None = None, hits: int | None = None,
               cooldown: float | None = None) -> FastAPI:
    """`detector` and `token` are injectable for tests; production reads the Docker secret."""
    secret = token if token is not None else _load_token(os.environ.get("WAKE_TOKEN_FILE"))
    preroll = float(preroll_seconds if preroll_seconds is not None else os.environ.get("WAKE_PREROLL", "2.0"))
    wake_threshold = float(threshold if threshold is not None else os.environ.get("WAKE_THRESHOLD", "0.5"))
    wake_hits = int(hits if hits is not None else os.environ.get("WAKE_HITS", "1"))
    wake_cooldown = float(cooldown if cooldown is not None else os.environ.get("WAKE_COOLDOWN", "2.0"))
    engine = detector if detector is not None else OpenWakeWordDetector(model_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wake-infer")
        app.state.executor = executor
        try:
            yield
        finally:
            executor.shutdown(wait=True, cancel_futures=False)

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True, "ready": bool(secret), "model": getattr(engine, "name", "openwakeword")}

    @app.websocket("/stream")
    async def stream(ws: WebSocket) -> None:
        await ws.accept()
        message = await ws.receive()
        try:
            auth = json.loads(message["text"]) if message.get("text") is not None else None
        except (KeyError, ValueError):
            auth = None
        if not isinstance(auth, dict) or auth.get("type") != "auth" or not constant_time_equals(str(auth.get("token", "")), secret) or not secret:
            try:
                await ws.send_json({"type": "error", "error": "unauthorized"})
                await ws.close(code=1008)
            except (RuntimeError, WebSocketDisconnect):
                pass
            return

        connection = WakeConnection(ws, engine, ws.app.state.executor, token=secret,
                                    preroll_seconds=preroll, threshold=wake_threshold,
                                    hits=wake_hits, cooldown=wake_cooldown)
        await connection.run()

    return app
