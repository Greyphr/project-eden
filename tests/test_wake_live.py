"""Panel always-listening socket: auth, wake relay, session slot, and failure handling."""
import asyncio
import base64
import json
import threading
import time
from array import array
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.server import serve

from eden.api import create_app
from eden.config import Settings
from tests.conftest import PASS, FakeProvider
from tests.helpers import FakeGemini, make_pcm

ORIGIN = "http://127.0.0.1:8080"
WAKE_TOKEN = "internal-shared-secret"
FRAME = 640


def frame(level):
    return array("h", [level, -level] * (FRAME // 4)).tobytes()


def headers(c, origin=ORIGIN, **extra):
    h = {"origin": origin, "cookie": f"eden_session={c.cookies.get('eden_session')}"}
    h.update(extra)
    return h


def login(c, name="ada"):
    assert c.post("/api/login", json={"name": name, "passphrase": PASS}).status_code == 200


def close_code(c, path, hdrs):
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect(path, headers=hdrs):
            pass
    return e.value.code


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def stored_events(s):
    with s.db.connect() as c:
        return [(r["kind"], json.loads(r["data"])) for r in c.execute("SELECT kind, data FROM voice_events ORDER BY id")]


class FakeWakeService:
    """Offline detector stand-in: authenticates, fires after N frames, and records the resume."""

    def __init__(self, token=WAKE_TOKEN, trigger_after=6, preroll_frames=2):
        self.token, self.trigger_after, self.preroll_frames = token, trigger_after, preroll_frames
        self.auths, self.resumes, self.frames = [], [], []
        self.port, self._ready = None, threading.Event()

    async def handler(self, ws):
        first = await ws.recv()
        try:
            self.auths.append(json.loads(first))
        except (TypeError, ValueError):
            pass
        seen, fired = 0, False

        async for message in ws:
            if isinstance(message, bytes):
                self.frames.append(message)
                seen += 1
                if seen >= self.trigger_after and not fired:
                    fired = True
                    await ws.send(json.dumps({"type": "wake", "score": 0.91,
                                              "preroll_frames": self.preroll_frames}))
                    for old in self.frames[-self.preroll_frames:]:
                        await ws.send(old)
            else:
                try:
                    event = json.loads(message)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "resume":
                    self.resumes.append(event)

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


def make_env(folder, *, with_wake=True, with_token=True, wake_url=None, trigger_after=6, **gemini_kwargs):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    gemini = FakeGemini(**gemini_kwargs)
    gemini.start()
    wake = FakeWakeService(trigger_after=trigger_after)
    if with_wake:
        wake.start()
    token_file = folder / "wake_token"
    if with_token:
        token_file.write_text(WAKE_TOKEN, encoding="utf-8")
    options = dict(data_dir=folder, master_key=Fernet.generate_key().decode(), gemini_api_key="g-key",
                   live_ws_url=f"ws://127.0.0.1:{gemini.port}/live", extra_allowed_hosts=("127.0.0.1",),
                   wake_token_file=str(token_file), wake_check_seconds=0.2, wake_min_seconds=0.1,
                   wake_grace_seconds=0.2, wake_verify_timeout=2, wake_idle_seconds=0.5)
    if wake_url is not None:
        options["wake_service_url"] = wake_url
    elif with_wake:
        options["wake_service_url"] = f"http://127.0.0.1:{wake.port}"
    settings = Settings(**options)
    app = create_app(settings, providers=[FakeProvider("gemini", [])])
    s = app.state.services
    s.users.create_user("ada", "Ada", "owner", PASS)
    s.users.create_user("gue", "Guest", "guest", PASS)
    return TestClient(app, base_url=ORIGIN), s, gemini, wake


@pytest.fixture
def env(tmp_path):
    return make_env(tmp_path)


def test_socket_requires_session_origin_role_and_feature(env, tmp_path):
    c, _, _, _ = env
    assert close_code(c, "/ws/wake-live", headers(c)) == 4401                      # no session
    login(c, "gue")
    assert close_code(c, "/ws/wake-live", headers(c)) == 4401                      # guest
    login(c)
    assert close_code(c, "/ws/wake-live", headers(c, "http://evil.example")) == 4403
    assert close_code(c, "/ws/wake-live", {"origin": ORIGIN}) == 4401

    off = make_env(tmp_path / "off", with_wake=False)[0]
    login(off)
    assert close_code(off, "/ws/wake-live", headers(off)) == 4404                  # feature off without a service


def test_me_reports_wake_availability(env, tmp_path):
    c, _, _, _ = env
    assert c.get("/api/me").status_code == 401
    login(c)
    assert c.get("/api/me").json()["wake_available"] is True

    no_token = make_env(tmp_path / "no-token", with_token=False)[0]
    login(no_token)
    assert no_token.get("/api/me").json()["wake_available"] is False


def test_down_wake_service_notices_without_holding_the_voice_slot(tmp_path):
    c, s, _, _ = make_env(tmp_path, wake_url="http://127.0.0.1:1")
    login(c)
    with c.websocket_connect("/ws/wake-live", headers=headers(c)) as wake_ws:
        assert wake_ws.receive_json() == {"type": "notice", "text": "Wake service unavailable"}
        kinds = [kind for kind, _ in stored_events(s)]
        assert "error" in kinds
        # Chat/normal voice are unaffected because nothing was reserved while merely listening.
        with c.websocket_connect("/ws/voice", headers=headers(c)) as voice_ws:
            assert voice_ws.receive_json()["type"] == "ready"


def test_happy_wake_session_uses_fake_gemini_and_rearms(env):
    c, s, gemini, wake = env
    login(c)
    messages, audio = [], b""
    with c.websocket_connect("/ws/wake-live", headers=headers(c)) as ws:
        assert ws.receive_json() == {"type": "listening"}
        for level in range(1000, 1006):
            ws.send_bytes(frame(level))
        detected = ws.receive_json()
        assert detected["type"] == "wake" and detected["score"] == 0.91
        for _ in range(10):
            ws.send_bytes(frame(2000))
        while True:
            message = ws.receive()
            if message.get("bytes"):
                audio += message["bytes"]
                continue
            event = json.loads(message["text"])
            messages.append(event)
            if event["type"] == "session_end":
                break
    assert {"type": "speaker", "status": "disabled"} in messages
    assert {"type": "ready", "verified": False} in messages
    assert {"type": "transcript", "who": "you", "text": "what time is it"} in messages
    assert audio == b"\x01\x02\x03\x04"
    assert wake.auths == [{"type": "auth", "token": WAKE_TOKEN}]
    assert wait_for(lambda: bool(wake.resumes))
    assert {"type": "resume"} in wake.resumes

    kinds = [(kind, data.get("source")) for kind, data in stored_events(s)]
    assert ("wake.detected", "wake-browser") in kinds
    assert ("session.start", "wake-browser") in kinds
    assert ("session.end", "wake-browser") in kinds
    detected_data = next(data for kind, data in stored_events(s) if kind == "wake.detected")
    assert detected_data["score"] == 0.91

    # Only the frames that followed the wake are replayed; the detector's pre-roll is for the voice check.
    sent = [base64.b64decode(m["realtimeInput"]["audio"]["data"])
            for m in gemini.received if "realtimeInput" in m and "audio" in m["realtimeInput"]]
    assert sent and all(int.from_bytes(chunk[:2], "little", signed=True) == 2000 for chunk in sent)


def test_wake_is_refused_when_a_voice_session_already_holds_the_slot(env):
    c, _, gemini, wake = env
    login(c)
    with c.websocket_connect("/ws/voice", headers=headers(c)) as voice:
        assert voice.receive_json()["type"] == "ready"
        with c.websocket_connect("/ws/wake-live", headers=headers(c)) as ws:
            assert ws.receive_json() == {"type": "listening"}
            for level in range(1000, 1006):
                ws.send_bytes(frame(level))
            assert ws.receive_json()["type"] == "wake"
            notice = ws.receive_json()
            assert notice["type"] == "notice"
            assert notice["text"] == "A voice session is already running for this person."
    assert len(gemini.requests) == 1                        # the refused wake never opened Gemini Live
    assert wait_for(lambda: bool(wake.resumes))


def test_wake_live_rate_limit_uses_forwarded_for_not_caddy_address(env):
    c, _, _, _ = env
    login(c)
    anonymous = {"origin": ORIGIN}
    for _ in range(20):
        assert close_code(c, "/ws/wake-live", dict(anonymous, **{"x-forwarded-for": "10.0.0.1"})) == 4401
    # A different forwarded address has its own budget; a Caddy-host key would already be exhausted.
    assert close_code(c, "/ws/wake-live", dict(anonymous, **{"x-forwarded-for": "10.0.0.2"})) == 4401
    assert close_code(c, "/ws/wake-live", headers(c, **{"x-forwarded-for": "10.0.0.1"})) == 4429


def test_legacy_wake_socket_rate_limit_uses_forwarded_for_not_caddy_address(env):
    c, _, _, _ = env
    for _ in range(20):
        assert close_code(c, "/ws/wake", {"x-forwarded-for": "10.1.0.1"}) == 4401
    # Another device behind the same reverse proxy still has its own budget.
    assert close_code(c, "/ws/wake", {"x-forwarded-for": "10.1.0.2"}) == 4401
    assert close_code(c, "/ws/wake", {"x-forwarded-for": "10.1.0.1"}) == 4429
