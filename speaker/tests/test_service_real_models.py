"""Runs the REAL local models (needs sherpa-onnx installed and the models downloaded).
    SPEAKER_MODEL_DIR=/path/with/speaker.onnx+whisper/  SPEAKER_TEST_WAV=/path/to/english_speech_16k.wav  pytest speaker/tests
Skipped automatically when they are not available (for example in CI without the models)."""
import os
import sys
import wave
from pathlib import Path

import pytest

MODEL_DIR, WAV = os.environ.get("SPEAKER_MODEL_DIR"), os.environ.get("SPEAKER_TEST_WAV")
pytestmark = pytest.mark.skipif(not (MODEL_DIR and WAV and Path(MODEL_DIR, "speaker.onnx").exists()),
                                reason="models not available")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def pcm(path, seconds=None):
    with wave.open(path) as w:
        data = w.readframes(w.getnframes())
    return data if seconds is None else data[: int(seconds * 32000)]


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient
    from app import create_app
    with TestClient(create_app(MODEL_DIR)) as c:
        yield c


def cos(a, b):
    import math
    return sum(x * y for x, y in zip(a, b)) / math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))


def test_health(client):
    assert client.get("/health").json() == {"ok": True, "embedding_dim": 512}


def test_transcribes_real_speech(client):
    text = client.post("/transcribe", content=pcm(WAV)).json()["text"].lower()
    assert "nightfall" in text and "lamps" in text


def test_same_audio_same_voiceprint_and_clips_of_same_speaker_are_close(client):
    a = client.post("/embed", content=pcm(WAV)).json()["embedding"]
    b = client.post("/embed", content=pcm(WAV)).json()["embedding"]
    first_half = client.post("/embed", content=pcm(WAV, 3.0)).json()["embedding"]
    assert cos(a, b) == pytest.approx(1.0, abs=1e-4)
    assert cos(a, first_half) > 0.6


def test_rejects_bad_audio(client):
    assert client.post("/embed", content=pcm(WAV, 0.3)).status_code == 400      # too short
    assert client.post("/embed", content=pcm(WAV)[:-1]).status_code == 400      # not whole 16-bit samples
    assert client.post("/embed", content=b"\0\0" * 16000 * 40).status_code == 413  # too long
