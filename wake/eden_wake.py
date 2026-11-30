"""Eden wake-word program. Run it on the PC with the microphone (Windows), not inside Docker.

It listens for the wake word on this PC only. Nothing leaves the PC until the wake word is heard. Then it opens a
voice session with your Eden (the same Gemini Live voice as the panel's Start voice button) and sends the microphone
audio, starting with the 2 seconds before the wake word so Eden can check your voice from the wake phrase itself.

Setup and tuning: wake/README.md
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time

from wake_core import (FRAME_BYTES, FRAME_SAMPLES, PLAY_RATE, SAMPLE_RATE, Batcher, IdleTracker, LogForwarder,
                       PlaybackBuffer, PreRoll, Session, Trigger, load_token)


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


class OpenWakeWordDetector:
    """Wraps the openWakeWord library. `model` is a stock name such as hey_jarvis, or the path of your own .onnx file."""

    def __init__(self, model: str):
        import openwakeword
        from openwakeword.model import Model
        try:
            self.m = Model(wakeword_models=[model], inference_framework="onnx")
        except Exception:
            log("Downloading the wake word models (first run only)...")
            openwakeword.utils.download_models()
            self.m = Model(wakeword_models=[model], inference_framework="onnx")

    def score(self, chunk: bytes) -> float:
        import numpy as np
        preds = self.m.predict(np.frombuffer(chunk, dtype=np.int16))
        return max(preds.values()) if preds else 0.0

    def reset(self) -> None:
        if hasattr(self.m, "reset"):
            self.m.reset()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Eden wake-word program")
    ap.add_argument("--url", default="ws://127.0.0.1:8080/ws/wake", help="Eden's wake address (ws:// only works on this PC)")
    ap.add_argument("--token-file", help="file holding the device token (default: %%USERPROFILE%%\\.eden-wake\\token)")
    ap.add_argument("--model", default="hey_jarvis", help="stock wake word name, or the path of your own .onnx model")
    ap.add_argument("--threshold", type=float, default=0.5, help="0-1. Higher = fewer false wakes, more missed ones")
    ap.add_argument("--hits", type=int, default=1, help="how many 80 ms chunks in a row must score above the threshold")
    ap.add_argument("--preroll", type=float, default=2.0, help="seconds of audio before the wake word sent for the voice check")
    ap.add_argument("--idle-seconds", type=float, default=180.0, help="quiet time after a reply before going back to listening")
    ap.add_argument("--no-speech-seconds", type=float, default=10.0, help="how long to wait if only the wake word was said")
    ap.add_argument("--cooldown", type=float, default=2.0, help="seconds to ignore the wake word after a session")
    ap.add_argument("--allow-barge-in", action="store_true", help="keep the microphone open while Eden talks (use headphones)")
    ap.add_argument("--input-device", help="microphone name or number (see --list-devices)")
    ap.add_argument("--output-device", help="speaker name or number (see --list-devices)")
    ap.add_argument("--list-devices", action="store_true")
    return ap.parse_args(argv)


def _device(v):
    return int(v) if v and v.isdigit() else v


async def main_async(args) -> int:
    import sounddevice as sd
    import websockets.exceptions
    from websockets.asyncio.client import connect

    token = load_token(os.environ, args.token_file)
    detector = OpenWakeWordDetector(args.model)
    loop = asyncio.get_running_loop()
    mic: asyncio.Queue = asyncio.Queue(maxsize=100)   # ~2 s; the newest audio is more useful than a stalled old queue
    player = PlaybackBuffer()
    preroll, batcher = PreRoll(args.preroll), Batcher()
    trigger = Trigger(args.threshold, args.hits)

    def on_mic(indata, frames, t, status):
        frame = bytes(indata)

        def push():
            if mic.full():
                mic.get_nowait()                 # drop the oldest frame, never block the audio callback
            mic.put_nowait(frame)

        loop.call_soon_threadsafe(push)

    def on_speaker(outdata, frames, t, status):
        outdata[:] = player.pull(len(outdata))

    with sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=FRAME_SAMPLES,
                           device=_device(args.input_device), callback=on_mic), \
         sd.RawOutputStream(samplerate=PLAY_RATE, channels=1, dtype="int16", device=_device(args.output_device),
                            callback=on_speaker):
        log(f"Listening for the wake word ({args.model}). Nothing leaves this PC until you say it. Ctrl+C to quit.")
        while True:
            frame = await mic.get()
            if len(frame) != FRAME_BYTES:
                continue
            preroll.push(frame)
            chunk = batcher.push(frame)
            if chunk is None:
                continue
            score = await loop.run_in_executor(None, detector.score, chunk)
            if not trigger.update(score):
                continue
            log("Wake word heard.")
            try:
                async with connect(args.url, additional_headers={"Authorization": f"Bearer {token}"},
                                   max_size=2 ** 22, open_timeout=10) as ws:
                    forwarder = LogForwarder(ws, log=log)
                    session = Session(ws, mic, preroll.frames(), player, allow_barge_in=args.allow_barge_in,
                                      log=forwarder, idle=IdleTracker(args.no_speech_seconds, args.idle_seconds))
                    try:
                        reason = await session.run()
                    finally:
                        await forwarder.drain()
                log(f"Session ended ({reason}). Listening for the wake word again.")
            except websockets.exceptions.InvalidStatus as e:
                code = e.response.status_code
                if code in (401, 403):
                    log("Eden refused this device (wrong or revoked token, or the address is wrong). Fix it and restart.")
                    return 2
                log(f"Eden answered with HTTP {code}. Is it running? Try again.")
            except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException) as e:
                log(f"Could not reach Eden ({type(e).__name__}). Is 'docker compose up' running? Will keep listening.")
                await asyncio.sleep(2)
            player.flush()
            preroll.clear(); batcher.reset(); detector.reset()
            trigger.block(args.cooldown)
            while not mic.empty():                    # audio from the session that is now too old
                mic.get_nowait()


def main() -> None:
    args = parse_args()
    if args.list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return
    try:
        sys.exit(asyncio.run(main_async(args)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
