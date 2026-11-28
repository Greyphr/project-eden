"""Voice relay test against a FAKE Gemini Live server (the real one is not reachable from tests).
It proves our side: setup message, audio framing, transcripts saved, tool calls routed through the
Policy Gateway (and refused for risky/unknown tools), and auth/origin checks on the socket."""
import asyncio
import base64
import json
import threading

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from websockets.asyncio.server import serve

from eden.api import create_app
from eden.config import Settings
from tests.conftest import PASS, FakeProvider
from tests.helpers import FakeGemini

ORIGIN = "http://127.0.0.1:8080"


@pytest.fixture
def voice_env(tmp_path):
    fake = FakeGemini()
    fake.start()
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(), gemini_api_key="g-key",
                        live_ws_url=f"ws://127.0.0.1:{fake.port}/live", extra_allowed_hosts=("127.0.0.1",))
    app = create_app(settings, providers=[FakeProvider("gemini", [])])
    s = app.state.services
    s.users.create_user("ada", "Ada", "owner", PASS)
    s.users.create_user("gue", "Guest", "guest", PASS)
    return TestClient(app, base_url=ORIGIN), s, fake


def login(c, name="ada"):
    assert c.post("/api/login", json={"name": name, "passphrase": PASS}).status_code == 200


def headers(c, origin=ORIGIN):
    return {"origin": origin, "cookie": f"eden_session={c.cookies.get('eden_session')}"}


def close_code(c, hdrs):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect("/ws/voice", headers=hdrs):
            pass
    return e.value.code


def test_socket_requires_login_and_good_origin(voice_env):
    c, _, _ = voice_env
    assert close_code(c, {"origin": ORIGIN}) == 4401                       # no session
    login(c)
    assert close_code(c, headers(c, "http://evil.example")) == 4403        # cross-site page cannot hijack it


def test_full_voice_turn(voice_env):
    c, s, fake = voice_env
    login(c)
    with c.websocket_connect("/ws/voice", headers=headers(c)) as ws:
        assert ws.receive_json() == {"type": "ready", "verified": True}
        ws.send_bytes(b"\x00\x01" * 160)                       # one fake mic frame
        got_audio, texts = None, []
        while True:
            m = ws.receive()
            if m.get("bytes"):
                got_audio = m["bytes"]
            elif m.get("text"):
                j = json.loads(m["text"])
                texts.append(j)
                if j["type"] == "turn_complete":
                    break
        ws.send_json({"type": "stop"})
    assert got_audio == b"\x01\x02\x03\x04"
    assert {"type": "transcript", "who": "you", "text": "what time is it"} in texts
    setup = fake.received[0]["setup"]
    assert setup["model"].startswith("models/") and setup["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert "Ada" in setup["systemInstruction"]["parts"][0]["text"]
    names = {d["name"] for d in setup["tools"][0]["functionDeclarations"]}
    assert "get_time" in names and "forget_all_facts" not in names     # risky tools are not even offered on voice
    audio = next(m for m in fake.received if "realtimeInput" in m)["realtimeInput"]["audio"]
    assert audio["mimeType"] == "audio/pcm;rate=16000" and base64.b64decode(audio["data"]) == b"\x00\x01" * 160
    resp = next(m for m in fake.received if "toolResponse" in m)["toolResponse"]["functionResponses"]
    by_id = {r["id"]: r["response"]["result"]["status"] for r in resp}
    assert by_id == {"t1": "ok", "t2": "denied", "t3": "denied"}          # gateway enforced on the voice path
    msgs = s.memory.recent_messages(1)
    assert [(m["role"], m["content"], m["channel"]) for m in msgs] == [
        ("user", "what time is it", "voice"), ("assistant", "It is late.", "voice")]
    import time
    for _ in range(40):                       # the server finishes its clean-up just after the socket closes
        actions = [e["action"] for e in s.audit.tail()]
        if "voice.end" in actions:
            break
        time.sleep(0.05)
    assert "voice.start" in actions and "voice.end" in actions
    assert s.memory.list_facts(1) == [] and c.app.state.gateway.list_pending(s.users.get(1)) == []


def test_voice_failure_reasons_reach_the_panel(tmp_path):
    import asyncio, threading
    from websockets.asyncio.server import serve

    async def close_with_reason(ws):
        await ws.recv()
        await ws.close(code=1008, reason="models/bad-live is not found for API version v1beta")
    box, started = {}, threading.Event()

    def run():
        async def main():
            async with serve(close_with_reason, "127.0.0.1", 0) as srv:
                box["port"] = srv.sockets[0].getsockname()[1]
                started.set()
                await asyncio.Future()
        asyncio.run(main())
    threading.Thread(target=run, daemon=True).start(); started.wait(5)

    def connect_and_read(port):
        settings = Settings(data_dir=tmp_path / str(port), master_key=Fernet.generate_key().decode(), gemini_api_key="g-key",
                            live_ws_url=f"ws://127.0.0.1:{port}/live", extra_allowed_hosts=("127.0.0.1",))
        app = create_app(settings, providers=[FakeProvider("gemini", [])])
        app.state.services.users.create_user("ada", "Ada", "owner", PASS)
        c = TestClient(app, base_url=ORIGIN)
        c.post("/api/login", json={"name": "ada", "passphrase": PASS})
        with c.websocket_connect("/ws/voice", headers=headers(c)) as ws:
            for _ in range(10):
                m = ws.receive()
                if m.get("text") and json.loads(m["text"])["type"] == "error":
                    return json.loads(m["text"])["text"]
        return ""

    closed = connect_and_read(box["port"])
    assert "1008" in closed and "not found" in closed                                                    # Gemini closed it with a reason
    assert "Could not reach Gemini Live" in connect_and_read(1)                                         # nothing listening at all
