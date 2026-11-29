"""Wake-word sessions on /ws/wake, end to end, against a fake Gemini Live and a fake speaker service.
(Needs the full app dependencies; the pieces it uses are unit-tested in test_wake_server.py and test_wake_core.py.)"""
import asyncio
import json

import pytest
from starlette.websockets import WebSocketDisconnect

from tests.helpers import make_pcm
from tests.test_voice_speaker import ORIGIN, build, drain, enrol_owner, setup_msg

FRAME = 640


def auth(token):
    return {"authorization": f"Bearer {token}"}


def client_logs(s):
    with s.db.connect() as c:
        return [(r["kind"], json.loads(r["data"])) for r in c.execute(
            "SELECT kind, data FROM voice_events WHERE kind='client.log' ORDER BY id")]


def send_wake(ws, voice_id, preroll=25, seconds=3.0):
    """What the wake program sends: a hello, then 20 ms frames (the first `preroll` of them are the audio before the wake word)."""
    ws.send_json({"type": "wake", "preroll_frames": preroll})
    pcm = make_pcm(voice_id, seconds)
    for i in range(0, len(pcm), FRAME):
        ws.send_bytes(pcm[i:i + FRAME])


@pytest.fixture
def env(tmp_path):
    c, s, gem, fake = build(tmp_path)
    return c, s, gem, fake, s.devices.create(1, "desk-pc")[1]


@pytest.fixture
def enrolled(env):
    c, s, gem, fake, token = env
    asyncio.run(enrol_owner(s, fake))
    return c, s, gem, fake, token


def test_client_logs_are_published_with_the_device_name_and_rate_limited(env):
    c, s, gem, fake, token = env
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        ws.send_json({"type": "wake", "preroll_frames": 2})
        for i in range(25):
            ws.send_json({"type": "log", "text": f"line {i}"})
        ws.send_json({"type": "log", "text": "x" * 301})            # oversized: ignored, not an error
        for _ in range(2):
            ws.send_bytes(b"\x00\x00" * (FRAME // 2))
        seen = drain(ws, lambda j: j["type"] == "ready")
    assert seen[-1] == {"type": "ready", "verified": False}          # the audio loop kept working
    logs = [data for _, data in client_logs(s)]
    assert len(logs) == 20                                           # 20 per minute per device
    assert all(data["device"] == "desk-pc" and data["source"] == "wake-device" for data in logs)
    assert [data["text"] for data in logs] == [f"line {i}" for i in range(20)]


def test_a_log_before_the_hello_is_published_and_does_not_break_the_handshake(env):
    c, s, gem, fake, token = env
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        ws.send_json({"type": "log", "text": "client starting"})
        ws.send_json({"type": "wake", "preroll_frames": 5})
        for _ in range(5):
            ws.send_bytes(b"\x00\x00" * (FRAME // 2))
        assert drain(ws, lambda j: j["type"] == "ready")[-1]["type"] == "ready"
        ws.send_json({"type": "stop"})
    assert any(data.get("text") == "client starting" for _, data in client_logs(s))


def test_a_log_after_ready_is_accepted_without_stopping_the_session(env):
    c, s, gem, fake, token = env
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        send_wake(ws, 1, preroll=5, seconds=1.0)
        assert drain(ws, lambda j: j["type"] == "ready")[-1]["type"] == "ready"
        ws.send_json({"type": "log", "text": "after ready"})
        ws.send_json({"type": "stop"})
    assert any(data.get("text") == "after ready" for _, data in client_logs(s))


def test_matching_voice_gets_the_full_session_and_the_preroll_is_not_replayed(enrolled):
    c, s, gem, fake, token = enrolled
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        send_wake(ws, 1)
        seen = drain(ws, lambda j: j["type"] == "ready")
        ws.send_json({"type": "stop"})
    check = next(j for j in seen if j["type"] == "speaker")
    assert check["status"] == "match" and check["seconds"] >= 2.0 and "ms" in check
    assert seen[-1] == {"type": "ready", "verified": True}
    assert "jollof" in setup_msg(gem)["systemInstruction"]["parts"][0]["text"]
    replayed = [m for m in gem.received if "realtimeInput" in m]
    assert 1 <= len(replayed) <= 150 - 25                  # the 25 pre-roll frames (the wake phrase) never reach Gemini
    entry = next(e for e in s.audit.tail() if e["action"] == "voice.speaker_check")
    assert entry["detail"]["wake"] is True and entry["detail"]["device"] == "desk-pc"


def test_another_voice_gets_the_unverified_session(enrolled):
    c, s, gem, fake, token = enrolled
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        send_wake(ws, 2)
        seen = drain(ws, lambda j: j["type"] == "ready")
        ws.send_json({"type": "stop"})
    assert next(j for j in seen if j["type"] == "speaker")["status"] == "mismatch"
    assert seen[-1] == {"type": "ready", "verified": False}
    prompt = setup_msg(gem)["systemInstruction"]["parts"][0]["text"]
    assert "jollof" not in prompt
    assert {d["name"] for d in setup_msg(gem)["tools"][0]["functionDeclarations"]} == {"get_time"}  # no home coordinates set


def test_mismatch_can_be_set_to_ignore_and_then_gemini_is_never_opened(tmp_path):
    c, s, gem, fake = build(tmp_path, wake_mismatch="ignore")
    token = s.devices.create(1, "desk-pc")[1]
    asyncio.run(enrol_owner(s, fake))
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        send_wake(ws, 2)
        seen = drain(ws, lambda j: j["type"] == "notice")
    assert seen[-1]["text"] == "Voice not recognised."
    assert gem.received == []


def test_a_device_of_someone_without_a_voiceprint_gets_the_unverified_session(env):
    c, s, gem, fake, token = env
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        send_wake(ws, 1, preroll=5, seconds=1.0)
        seen = drain(ws, lambda j: j["type"] == "ready")
        ws.send_json({"type": "stop"})
    assert next(j for j in seen if j["type"] == "speaker")["status"] == "not_enrolled"
    assert seen[-1] == {"type": "ready", "verified": False}
    assert "jollof" not in setup_msg(gem)["systemInstruction"]["parts"][0]["text"]


def test_only_the_wake_phrase_and_silence_ends_with_a_notice(tmp_path):
    c, s, gem, fake = build(tmp_path, wake_verify_timeout=1.0)
    token = s.devices.create(1, "desk-pc")[1]
    asyncio.run(enrol_owner(s, fake))
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        ws.send_json({"type": "wake", "preroll_frames": 5})
        for _ in range(30):
            ws.send_bytes(b"\x00\x00" * (FRAME // 2))
        seen = drain(ws, lambda j: j["type"] == "notice")
    assert "not enough speech" in seen[-1]["text"] and gem.received == []


def test_a_bad_opening_message_is_refused(enrolled):
    c, s, gem, fake, token = enrolled
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        ws.send_text("hello there")
        seen = drain(ws, lambda j: j["type"] == "error")
    assert "wake message" in seen[-1]["text"]


@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer edn_wrong"}, {"authorization": "Basic abc"},
                                     {"authorization": "Bearer "}])
def test_wrong_or_missing_token_is_refused(env, headers):
    c, *_ = env
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws/wake", headers=headers):
            pass


def test_a_revoked_device_is_refused(env):
    c, s, gem, fake, token = env
    assert s.devices.revoke("desk-pc")
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws/wake", headers=auth(token)):
            pass


def test_a_browser_cannot_use_the_wake_endpoint_even_with_the_token(env):
    c, s, gem, fake, token = env
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws/wake", headers={**auth(token), "origin": "http://evil.example"}):
            pass


def test_a_device_token_does_not_log_in_to_the_panel(env):
    c, s, gem, fake, token = env
    assert c.get("/api/me", headers=auth(token)).status_code == 401


def test_one_voice_session_per_person_across_browser_and_device(env):
    c, s, gem, fake, token = env
    with c.websocket_connect("/ws/wake", headers=auth(token)) as first:
        first.send_json({"type": "wake", "preroll_frames": 0})
        with c.websocket_connect("/ws/wake", headers=auth(token)) as second:
            assert second.receive_json()["type"] == "error"


def test_sessions_per_hour_are_limited(tmp_path):
    c, s, gem, fake = build(tmp_path, wake_max_per_hour=1)
    token = s.devices.create(1, "desk-pc")[1]
    asyncio.run(enrol_owner(s, fake))
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        ws.send_json({"type": "stop"})
    with c.websocket_connect("/ws/wake", headers=auth(token)) as ws:
        assert "Too many" in ws.receive_json()["text"]
    assert any(e["action"] == "wake.rate_limited" for e in s.audit.tail())
