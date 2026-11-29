"""Wake detection container: authenticated stream, trigger, pre-roll, cooldown, bounds."""
import asyncio
import hashlib
import json
import threading
import time
from array import array
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from eden.config import Settings
from wake import fetch_models as wake_fetch
from wake import service as wake_service
from wake.wake_core import FRAME_BYTES, FRAME_SAMPLES

TOKEN = "internal-shared-secret"
ROOT = Path(__file__).resolve().parents[1]


def frame(level):
    return array("h", [level, -level] * (FRAME_SAMPLES // 2)).tobytes()


def send_frames(ws, levels):
    for level in levels:
        ws.send_bytes(frame(level))


def read_bytes(ws):
    message = ws.receive()
    assert message["type"] == "websocket.send", message
    assert message["bytes"] is not None, message
    return message["bytes"]


class FakeDetector:
    def __init__(self, scores):
        self.scores, self.chunks, self.resets = iter(scores), [], 0

    def score(self, chunk):
        self.chunks.append(chunk)
        return next(self.scores, 0.0)

    def reset(self):
        self.resets += 1


def app_with(detector, **kwargs):
    return wake_service.create_app(token=TOKEN, detector=detector, preroll_seconds=0.1, **kwargs)


def test_stream_requires_the_shared_secret_first():
    app = app_with(FakeDetector([]))
    with TestClient(app) as client:
        with client.websocket_connect("/stream") as ws:
            ws.send_bytes(frame(1000))
            assert ws.receive_json() == {"type": "error", "error": "unauthorized"}
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": "wrong"})
            assert ws.receive_json() == {"type": "error", "error": "unauthorized"}


def test_wake_event_carries_score_then_only_the_preroll_frames():
    detector = FakeDetector([0.0, 0.91])
    levels = [1000 + i for i in range(8)]
    with TestClient(app_with(detector)) as client:
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            send_frames(ws, levels)
            event = ws.receive_json()
            assert event["type"] == "wake"
            assert event["score"] == 0.91
            assert event["preroll_frames"] == 5          # 0.1 s at 20 ms/frame
            assert [read_bytes(ws) for _ in range(5)] == [frame(level) for level in levels[-5:]]
            assert len(detector.chunks) == 2              # 8 frames = two 80 ms batches


def test_cooldown_ignores_audio_until_resume():
    detector = FakeDetector([0.0, 0.9, 0.9, 0.9])
    with TestClient(app_with(detector)) as client:
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            send_frames(ws, range(1000, 1008))
            assert ws.receive_json()["type"] == "wake"
            for _ in range(5):
                read_bytes(ws)

            # Enough fresh high-scoring audio for another trigger, but the stream is disarmed.
            send_frames(ws, range(2000, 2008))
            ws.send_bytes(b"x")                           # a marker reply proves no wake was queued
            assert ws.receive_json() == {"type": "error", "error": "bad_frame"}


def test_resume_rearms_the_detector():
    detector = FakeDetector([0.0, 0.9, 0.8])
    with TestClient(app_with(detector)) as client:
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            send_frames(ws, range(1000, 1008))
            assert ws.receive_json()["score"] == 0.9
            for _ in range(5):
                read_bytes(ws)

            ws.send_json({"type": "resume"})
            assert ws.receive_json() == {"type": "resumed"}
            send_frames(ws, range(2000, 2008))
            second = ws.receive_json()
            assert second["type"] == "wake" and second["score"] == 0.8
            preroll = [read_bytes(ws) for _ in range(second["preroll_frames"])]
            levels = [int.from_bytes(f[:2], "little", signed=True) for f in preroll]
            assert levels == list(range(levels[0], levels[0] + len(levels)))
            assert all(2000 <= level < 2008 for level in levels)   # no pre-resume audio
            assert detector.resets == 1        # the model's own buffers must not span the session


class BlockingDetector(FakeDetector):
    """Pauses one score so a resume (or a disconnect) can land while it is still in flight."""

    def __init__(self, scores, block_on, timeout=2):
        super().__init__(scores)
        self.block_on, self.calls, self.gate = block_on, 0, threading.Event()
        self.timeout = timeout

    def score(self, chunk):
        self.calls += 1
        if self.calls == self.block_on:
            self.gate.wait(self.timeout)
        return super().score(chunk)


def test_a_score_finishing_after_resume_cannot_trigger_a_stale_wake():
    detector = BlockingDetector([0.0, 0.9, 0.8], block_on=2)
    with TestClient(app_with(detector)) as client:
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            send_frames(ws, range(1000, 1008))
            deadline = time.monotonic() + 2
            while detector.calls < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert detector.calls == 2

            ws.send_json({"type": "resume"})
            assert ws.receive_json() == {"type": "resumed"}
            detector.gate.set()

            ws.send_json({"type": "noop"})                 # ignored; the next message must be the fresh wake
            send_frames(ws, range(2000, 2008))
            event = ws.receive_json()
            assert event["type"] == "wake" and event["score"] == 0.8
            deadline = time.monotonic() + 2
            while detector.calls < 3 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert detector.calls == 3        # no scoring future left when the app shuts down


def test_disconnect_during_an_inflight_score_shuts_down_cleanly():
    detector = BlockingDetector([0.0, 0.9], block_on=2, timeout=0.5)
    with TestClient(app_with(detector)) as client:
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            send_frames(ws, range(1000, 1008))
            deadline = time.monotonic() + 2
            while detector.calls < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert detector.calls == 2
            # Leaving the context while this score is held must not surface CancelledError.


def test_silence_breaks_a_run_of_hits():
    detector = FakeDetector([0.9, 0.0, 0.9])
    with TestClient(app_with(detector, hits=2)) as client:
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            send_frames(ws, [1000] * 4 + [0] * 4 + [1000] * 4)
            ws.send_bytes(b"x")                           # error means no wake was queued before the marker
            assert ws.receive_json() == {"type": "error", "error": "bad_frame"}


def test_token_is_read_from_the_mounted_secret_and_fails_closed(monkeypatch, tmp_path):
    path = tmp_path / "wake_token"
    path.write_text(TOKEN + "\n", encoding="utf-8")
    monkeypatch.setenv("WAKE_TOKEN_FILE", str(path))
    with TestClient(wake_service.create_app(detector=FakeDetector([]))) as client:
        assert client.get("/health").json()["ready"] is True
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            ws.send_bytes(b"x")
            assert ws.receive_json() == {"type": "error", "error": "bad_frame"}

    path.unlink()
    with TestClient(wake_service.create_app(detector=FakeDetector([]))) as client:
        assert client.get("/health").json()["ready"] is False
        with client.websocket_connect("/stream") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            assert ws.receive_json() == {"type": "error", "error": "unauthorized"}


def test_build_time_model_fetch_verifies_size_and_sha256(tmp_path):
    source, out = tmp_path / "source.onnx", tmp_path / "models"
    payload = b"a tiny stand-in for an ONNX model"
    source.write_bytes(payload)
    out.mkdir()
    entry = {"url": source.as_uri(), "sha256": hashlib.sha256(payload).hexdigest(),
             "bytes": len(payload), "dest": "model.onnx"}
    wake_fetch.download(entry, out)
    assert (out / "model.onnx").read_bytes() == payload
    with pytest.raises(SystemExit, match="CHECKSUM MISMATCH"):
        wake_fetch.download({**entry, "sha256": "0" * 64}, out)
    assert not (out / "model.onnx").exists()


async def test_bounded_queue_drops_oldest_instead_of_growing():
    queue = asyncio.Queue(maxsize=2)
    for value in (b"old", b"middle", b"new"):
        await wake_service.push_latest(queue, value)
    assert queue.qsize() == 2
    assert [queue.get_nowait() for _ in range(2)] == [b"middle", b"new"]


def test_wake_service_url_is_a_settings_field(monkeypatch):
    monkeypatch.setenv("WAKE_SERVICE_URL", "http://wake:9100/")
    assert Settings.load().wake_service_url == "http://wake:9100"
    monkeypatch.setenv("WAKE_SERVICE_URL", "")
    assert Settings.load().wake_service_url == ""


def test_compose_and_secret_script_wire_the_offline_detector():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "init_secrets.sh").read_text(encoding="utf-8")
    assert "WAKE_SERVICE_URL: http://wake:9100" in compose
    assert "secrets/wake_internal_token" in script
    assert "wake_internal_token" in compose
    assert "WAKE_TOKEN_FILE: /run/secrets/wake_internal_token" in compose
    assert "condition: service_started" in compose
    wake = compose.split("\n  wake:", 1)[1].split("\n  speaker:", 1)[0]
    assert "networks: [voice_net]" in wake            # no egress network
    assert "mem_limit: 512m" in wake and "cpus: 1.0" in wake
    dockerfile = (ROOT / "wake" / "Dockerfile").read_text(encoding="utf-8")
    assert "service:create_app" in dockerfile
    assert "--mount=type=cache,target=/root/.cache/pip" in dockerfile
    assert "--find-links /wheels" in dockerfile
    assert "--no-index --find-links /wheels" in dockerfile
    assert "--timeout 15 --retries 50" in dockerfile
    lock = json.loads((ROOT / "wake" / "models.lock.json").read_text(encoding="utf-8"))
    assert {entry["dest"] for entry in lock.values()} == {
        "melspectrogram.onnx", "embedding_model.onnx", "hey_jarvis.onnx", "silero_vad.onnx",
    }
