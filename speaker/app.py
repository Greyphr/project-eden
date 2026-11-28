"""Local speech-to-text and voiceprint service. No internet at runtime; audio never leaves this machine.

Input is always raw 16 kHz mono 16-bit little-endian PCM in the request body.
  POST /embed       -> the speaker embedding (a list of numbers) for the audio
  POST /transcribe  -> the text that was spoken
  GET  /health
Only the eden container can reach this (internal Docker network).
"""
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import sherpa_onnx
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

SAMPLE_RATE = 16000
MIN_SECONDS, MAX_SECONDS = 0.8, 30.0
MAX_BYTES = int(MAX_SECONDS * SAMPLE_RATE * 2)


def create_app(model_dir: str | None = None, threads: int | None = None) -> FastAPI:
    mdir = Path(model_dir or os.environ.get("MODEL_DIR", "/models"))
    n_threads = threads or int(os.environ.get("NUM_THREADS", "2"))
    lock = threading.Lock()  # the engines are not thread-safe; audio clips are short, so one at a time is fine
    engines: dict = {}

    @asynccontextmanager
    async def lifespan(_app):
        engines["speaker"] = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(mdir / "speaker.onnx"), num_threads=n_threads))
        engines["stt"] = sherpa_onnx.OfflineRecognizer.from_whisper(
            encoder=str(mdir / "whisper/encoder.int8.onnx"), decoder=str(mdir / "whisper/decoder.int8.onnx"),
            tokens=str(mdir / "whisper/tokens.txt"), language="en", task="transcribe", num_threads=n_threads)
        yield

    app = FastAPI(title="Eden speaker service", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    async def read_audio(request: Request) -> np.ndarray:
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_BYTES:
            raise HTTPException(413, "Audio too long.")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BYTES:
                raise HTTPException(413, "Audio too long.")
        if len(body) % 2:
            raise HTTPException(400, "Audio must be 16-bit PCM.")
        samples = np.frombuffer(bytes(body), dtype="<i2").astype(np.float32) / 32768.0
        if len(samples) < MIN_SECONDS * SAMPLE_RATE:
            raise HTTPException(400, "Audio too short.")
        return samples

    def embed_sync(samples: np.ndarray) -> list[float]:
        with lock:
            ex = engines["speaker"]
            stream = ex.create_stream()
            stream.accept_waveform(sample_rate=SAMPLE_RATE, waveform=samples)
            stream.input_finished()
            return [float(x) for x in ex.compute(stream)]

    def transcribe_sync(samples: np.ndarray) -> str:
        with lock:
            rec = engines["stt"]
            stream = rec.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples)
            rec.decode_stream(stream)
            return stream.result.text.strip()

    @app.get("/health")
    async def health():
        return {"ok": "speaker" in engines, "embedding_dim": engines["speaker"].dim if "speaker" in engines else None}

    @app.post("/embed")
    async def embed(request: Request):
        samples = await read_audio(request)
        return {"embedding": await run_in_threadpool(embed_sync, samples), "seconds": len(samples) / SAMPLE_RATE}

    @app.post("/transcribe")
    async def transcribe(request: Request):
        samples = await read_audio(request)
        return {"text": await run_in_threadpool(transcribe_sync, samples), "seconds": len(samples) / SAMPLE_RATE}

    return app
