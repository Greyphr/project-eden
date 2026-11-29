"""Voice-session events: the admin panel can see panel and wake-device sessions, with role and privacy rules."""
import asyncio
import json
import threading
import time

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from websockets.asyncio.server import serve

from eden.api import create_app
from eden.config import Settings
from tests.conftest import PASS, FakeProvider
from tests.helpers import FakeGemini
from tests.test_voice_speaker import ORIGIN, build as build_speaker_env, drain, enrol_owner, speak
from tests.test_wake_voice import auth, send_wake

KEY = "g-key"


def make_env(tmp_path):
    gem = FakeGemini()
    gem.start()
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(), gemini_api_key=KEY,
                        live_ws_url=f"ws://127.0.0.1:{gem.port}/live", extra_allowed_hosts=("127.0.0.1",))
    app = create_app(settings, providers=[FakeProvider("gemini", [])])
    s = app.state.services
    s.users.create_user("ada", "Ada", "owner", PASS)
    s.users.create_user("bola", "Bola", "family", PASS)
    s.users.create_user("gue", "Guest", "guest", PASS)
    return TestClient(app, base_url=ORIGIN), s, gem


def login(c, name="ada"):
    assert c.post("/api/login", json={"name": name, "passphrase": PASS}).status_code == 200
    return {"origin": ORIGIN, "cookie": f"eden_session={c.cookies.get('eden_session')}"}


def wait_for(bus, kind, timeout=4.0):
    deadline = time.monotonic() + timeout
    while True:
        rows = bus.history(0, limit=2000)
        if any(e["kind"] == kind for e in rows):
            return rows
        if time.monotonic() > deadline:
            raise AssertionError(f"no {kind} event; saw {[e['kind'] for e in rows]}")
        time.sleep(0.02)


def sse_until(c, target, *, since=0, headers=None, max_packets=20):
    """Read an SSE stream until the wanted text arrives (a stream is never supposed to end by itself)."""
    packets = []
    with c.stream("GET", "/api/voice/stream", params={"since": since}, headers=headers) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        for line in r.iter_lines():
            if line.startswith("data: "):
                packets.append(json.loads(line[6:]))
                if packets[-1]["data"].get("text") == target:
                    break
            if len(packets) >= max_packets:
                break
    return packets


def test_panel_fake_voice_session_is_visible_through_the_api(tmp_path):
    c, s, _ = make_env(tmp_path)
    hdrs = login(c)
    with c.websocket_connect("/ws/voice", headers=hdrs) as ws:
        assert ws.receive_json() == {"type": "ready", "verified": True}
        ws.send_bytes(b"\x00\x01" * 160)
        while True:
            m = ws.receive()
            if m.get("text") and json.loads(m["text"])["type"] == "turn_complete":
                break
        ws.send_json({"type": "stop"})

    rows = wait_for(s.events, "session.end")
    by_kind = {}
    for e in rows:
        by_kind.setdefault(e["kind"], []).append(e)
    session_id = by_kind["session.start"][0]["session_id"]
    assert len({e["session_id"] for e in rows}) == 1
    assert all(e["user_id"] == 1 for e in rows)

    start = by_kind["session.start"][0]["data"]
    assert start["source"] == "panel" and start["device"] == ""
    assert start["model"] == s.settings.gemini_live_model and start["voice"] == s.settings.gemini_voice
    assert start["verified"] is True
    assert [(e["data"]["who"], e["data"]["text"]) for e in by_kind["transcript"]] == [
        ("you", "what time is it"), ("eden", "It is late.")]
    assert {e["data"]["name"] for e in by_kind["tool.call"]} == {"get_time", "forget_all_facts", "not_a_tool"}
    assert all("args" not in e["data"] and isinstance(e["data"]["ms"], int) for e in by_kind["tool.call"])
    audio = by_kind["audio.out"][0]["data"]
    assert audio["bytes_sent"] == 4 and audio["first_audio_ms"] >= 0 and audio["interrupted"] is False
    assert by_kind["session.end"][0]["data"]["reason"] == "client_stopped"
    assert by_kind["session.end"][0]["data"]["duration_s"] >= 0
    assert KEY not in json.dumps(rows)

    r = c.get("/api/voice/events", params={"since": 0, "limit": 200})
    assert r.status_code == 200 and [e["kind"] for e in r.json()["events"]] == [e["kind"] for e in rows]
    assert s.events.history(1, limit=1)[0]["id"] == 2      # `since` is exclusive


def test_role_filtering_on_history_and_stream(tmp_path):
    c, s, _ = make_env(tmp_path)
    ids = {"ada": 1, "bola": 2, "gue": 3}
    for name, text in (("ada", "owner note"), ("bola", "family note"), ("gue", "guest note")):
        s.events.publish("notice", user_id=ids[name], session_id="role-test", text=text)

    for name, expected, target in (("ada", {"owner note", "family note", "guest note"}, "guest note"),
                                   ("bola", {"family note"}, "family note"),
                                   ("gue", {"guest note"}, "guest note")):
        login(c, name)
        r = c.get("/api/voice/events", params={"since": 0, "limit": 200})
        assert r.status_code == 200
        texts = {e["data"]["text"] for e in r.json()["events"]}
        assert texts == expected
        packets = sse_until(c, target)
        assert {p["data"]["text"] for p in packets} == expected
        assert all(p["id"] and p["session_id"] == "role-test" for p in packets)
        assert s.events.subscriber_count() == 0


def test_stream_sends_events_published_after_it_opens(tmp_path):
    c, s, _ = make_env(tmp_path)
    hdrs = login(c)
    with c.stream("GET", "/api/voice/stream", params={"since": 0}, headers=hdrs) as r:
        s.events.publish("notice", user_id=1, session_id="live-test", text="live note")
        found = None
        for line in r.iter_lines():
            if line.startswith("data: "):
                found = json.loads(line[6:])
                if found["data"].get("text") == "live note":
                    break
                found = None
    assert found and found["data"]["text"] == "live note" and found["session_id"] == "live-test"
    assert s.events.subscriber_count() == 0


def test_unverified_session_publishes_metadata_but_no_transcript_or_arguments(tmp_path):
    c, s, _, fake = build_speaker_env(tmp_path)
    asyncio.run(enrol_owner(s, fake))
    login(c)
    with c.websocket_connect("/ws/voice", headers={"origin": ORIGIN,
                                                   "cookie": f"eden_session={c.cookies.get('eden_session')}"}) as ws:
        speak(ws, 2)                                       # someone who is not Ada
        seen = drain(ws, lambda j: j["type"] == "turn_complete")
        ws.send_json({"type": "stop"})
    assert seen[-1]["type"] == "turn_complete"
    rows = wait_for(s.events, "session.end")
    dumped = json.dumps(rows)
    assert next(e for e in rows if e["kind"] == "session.start")["data"]["verified"] is False
    assert not any(e["kind"] == "transcript" for e in rows)
    assert "jollof" not in dumped and "what time is it" not in dumped and "It is late." not in dumped
    for e in rows:
        if e["kind"] == "tool.call":
            assert set(e["data"]) <= {"name", "status", "ms", "error", "source", "device"}
    assert any(e["kind"] == "audio.out" and isinstance(e["data"]["bytes_sent"], int) for e in rows)


def test_wake_device_session_is_visible_to_the_owner_without_panel_login(tmp_path):
    c, s, _, fake = build_speaker_env(tmp_path)
    asyncio.run(enrol_owner(s, fake))
    token = s.devices.create(1, "desk-pc")[1]
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        send_wake(ws, 1)
        seen = drain(ws, lambda j: j["type"] == "ready")
        ws.send_json({"type": "stop"})
    assert seen[-1] == {"type": "ready", "verified": True}

    rows = wait_for(s.events, "session.end")
    start = next(e for e in rows if e["kind"] == "session.start")["data"]
    assert start["source"] == "wake-device" and start["device"] == "desk-pc" and start["verified"] is True
    check = next(e for e in rows if e["kind"] == "speaker.check")["data"]
    assert check["status"] == "match" and check["speech_s"] > 0 and check["ms"] >= 0
    assert any(e["kind"] == "transcript" for e in rows)

    login(c)
    r = c.get("/api/voice/events", params={"since": 0, "limit": 200})
    assert any(e["data"].get("device") == "desk-pc" for e in r.json()["events"])


def test_close_code_and_reason_are_published_as_an_error_event(tmp_path):
    box, started = {}, threading.Event()

    def run():
        async def close_with_reason(ws):
            await ws.recv()
            await ws.close(code=1008, reason="models/bad-live is not found")
        async def main():
            async with serve(close_with_reason, "127.0.0.1", 0) as srv:
                box["port"] = srv.sockets[0].getsockname()[1]
                started.set()
                await asyncio.Future()
        asyncio.run(main())

    threading.Thread(target=run, daemon=True).start()
    started.wait(5)

    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(), gemini_api_key=KEY,
                        live_ws_url=f"ws://127.0.0.1:{box['port']}/live", extra_allowed_hosts=("127.0.0.1",))
    app = create_app(settings, providers=[FakeProvider("gemini", [])])
    app.state.services.users.create_user("ada", "Ada", "owner", PASS)
    c = TestClient(app, base_url=ORIGIN)
    hdrs = login(c)
    with c.websocket_connect("/ws/voice", headers=hdrs) as ws:
        for _ in range(10):
            m = ws.receive()
            if m.get("text") and json.loads(m["text"])["type"] == "error":
                break

    error = next(e for e in wait_for(app.state.services.events, "session.end") if e["kind"] == "error")["data"]
    assert error["code"] == 1008 and "1008" in error["reason"] and "not found" in error["reason"]
    assert KEY not in json.dumps(error)
