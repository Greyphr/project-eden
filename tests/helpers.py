"""Shared fakes: a fake Gemini Live server, a fake local speaker service, and synthetic audio."""
import asyncio
import base64
import json
import threading
from array import array

from websockets.asyncio.server import serve

from eden.speaker import SpeakerUnavailable

DEFAULT_CALLS = [("t1", "get_time"), ("t2", "forget_all_facts"), ("t3", "not_a_tool")]


def make_pcm(voice: int, seconds: float = 3.0, amp: int = 3000) -> bytes:
    """Fake speech. The first sample carries a 'voice id' that FakeSpeaker turns into a voiceprint."""
    n = int(16000 * seconds)
    a = array("h", [amp if i % 2 else -amp for i in range(n)])
    a[0] = voice
    return a.tobytes()


class FakeSpeaker:
    """Stands in for the local speaker container. Voice N always gets the same voiceprint."""

    def __init__(self):
        self.say, self.fail, self.embeds = "", False, 0

    async def embed(self, pcm: bytes) -> list[float]:
        if self.fail:
            raise SpeakerUnavailable("down")
        self.embeds += 1
        v = array("h", pcm[:2])[0]
        return [1.0 if i == v else 0.0 for i in range(8)]

    async def transcribe(self, pcm: bytes) -> str:
        if self.fail:
            raise SpeakerUnavailable("down")
        return self.say

    async def healthy(self) -> bool:
        return not self.fail

    async def aclose(self) -> None:
        pass


class FakeGemini:
    def __init__(self, calls=None, cancel_ids=None, cancel_delay=0.0, close_after_calls=False):
        self.received, self.port, self._ready, self.calls = [], None, threading.Event(), calls or DEFAULT_CALLS
        self._sent, self.cancel_ids, self.cancel_delay = False, cancel_ids, cancel_delay
        self.close_after_calls, self.requests = close_after_calls, []

    async def handler(self, ws):
        self.requests.append({"path": ws.request.path, "headers": dict(ws.request.headers)})
        async for raw in ws:
            msg = json.loads(raw)
            self.received.append(msg)
            if "setup" in msg:
                await ws.send(json.dumps({"setupComplete": {}}))
            elif "realtimeInput" in msg and ("audio" in msg["realtimeInput"] or "text" in msg["realtimeInput"]):
                if not self._sent:
                    self._sent = True
                    await ws.send(json.dumps({"serverContent": {"inputTranscription": {"text": "what time is it"}}}))
                    await ws.send(json.dumps({"toolCall": {"functionCalls": [
                        {"id": cid, "name": name, "args": {}} for cid, name in self.calls]}}))
                    if self.cancel_ids is not None:
                        if self.cancel_delay:
                            await asyncio.sleep(self.cancel_delay)
                        await ws.send(json.dumps({"toolCallCancellation": {"ids": self.cancel_ids}}))
                    if self.close_after_calls:
                        await ws.close()
            elif "toolResponse" in msg:
                await ws.send(json.dumps({"serverContent": {
                    "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                                            "data": base64.b64encode(b"\x01\x02\x03\x04").decode()}}]},
                    "outputTranscription": {"text": "It is late."}}}))
                await ws.send(json.dumps({"serverContent": {"turnComplete": True}}))

    def start(self):
        def run():
            async def main():
                async with serve(self.handler, "127.0.0.1", 0) as server:
                    self.port = server.sockets[0].getsockname()[1]
                    self._ready.set()
                    await asyncio.Future()
            asyncio.run(main())
        threading.Thread(target=run, daemon=True).start()
        self._ready.wait(5)
