"""The voice session with the local speaker check, against a fake Gemini Live and a fake speaker service."""
import json
import time

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from eden import voice
from eden.api import create_app
from eden.config import Settings
from tests.conftest import PASS, FakeProvider
from tests.helpers import FakeGemini, FakeSpeaker, make_pcm

ORIGIN = "http://127.0.0.1:8080"
CALLS = [("t1", "get_time"), ("t2", "spotify_play"), ("t3", "remember_fact")]


def build(tmp_path, **overrides):
    gem = FakeGemini(calls=CALLS)
    gem.start()
    fake = FakeSpeaker()
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(), gemini_api_key="g-key",
                        live_ws_url=f"ws://127.0.0.1:{gem.port}/live", extra_allowed_hosts=("127.0.0.1",),
                        speaker_url="http://speaker:9000", **overrides)
    app = create_app(settings, providers=[FakeProvider("gemini", [])], speaker_client=fake)
    s = app.state.services
    s.users.create_user("ada", "Ada", "owner", PASS)
    s.memory.add_fact(1, "Ada's secret favourite food is jollof rice", "t", True)
    return TestClient(app, base_url=ORIGIN), s, gem, fake


@pytest.fixture
def env(tmp_path):
    return build(tmp_path)


def headers(c):
    c.post("/api/login", json={"name": "ada", "passphrase": PASS})
    return {"origin": ORIGIN, "cookie": f"eden_session={c.cookies.get('eden_session')}"}


async def enrol_owner(s, fake):
    prompts = await s.speaker.start_enrolment(s.users.get(1), PASS)
    for i, p in enumerate(prompts):
        fake.say = p
        assert (await s.speaker.add_sample(s.users.get(1), i, make_pcm(1))).accepted
    s.speaker.finish_enrolment(s.users.get(1))


def speak(ws, voice_id, seconds=3.2):
    pcm = make_pcm(voice_id, seconds)
    for i in range(0, len(pcm), 3200):
        ws.send_bytes(pcm[i:i + 3200])


def drain(ws, until, limit=60):
    seen = []
    for _ in range(limit):
        m = ws.receive()
        if m.get("text"):
            j = json.loads(m["text"])
            seen.append(j)
            if until(j):
                break
    return seen


@pytest.fixture
def enrolled(env):
    import asyncio
    c, s, gem, fake = env
    asyncio.run(enrol_owner(s, fake))
    return c, s, gem, fake


def setup_msg(gem):
    return gem.received[0]["setup"]


def test_matching_voice_gets_full_session(enrolled):
    c, s, gem, fake = enrolled
    with c.websocket_connect("/ws/voice", headers=headers(c)) as ws:
        speak(ws, 1)
        seen = drain(ws, lambda j: j["type"] == "ready")
        ws.send_json({"type": "stop"})
    assert {"type": "speaker", "status": "match", "score": 1.0, "threshold": 0.6} in seen
    assert seen[-1] == {"type": "ready", "verified": True}
    setup = setup_msg(gem)
    assert "jollof" in setup["systemInstruction"]["parts"][0]["text"]            # memory given to Gemini
    names = {d["name"] for d in setup["tools"][0]["functionDeclarations"]}
    assert {"get_time", "spotify_play", "remember_fact"} <= names
    replayed = [m for m in gem.received if "realtimeInput" in m]
    assert len(replayed) >= 32                                                   # the audio heard during the check was replayed


def test_wrong_voice_is_dropped_to_unverified(enrolled):
    c, s, gem, fake = enrolled
    with c.websocket_connect("/ws/voice", headers=headers(c)) as ws:
        speak(ws, 2)                                                             # a different person
        seen = drain(ws, lambda j: j["type"] == "turn_complete")
        ws.send_json({"type": "stop"})
    assert seen[0]["type"] == "speaker" and seen[0]["status"] == "mismatch"
    assert {"type": "ready", "verified": False} in seen
    setup = setup_msg(gem)
    prompt = setup["systemInstruction"]["parts"][0]["text"]
    assert "jollof" not in prompt and "did NOT match" in prompt                  # Gemini never receives the owner's memory
    assert {d["name"] for d in setup["tools"][0]["functionDeclarations"]} == {"get_time"}  # no home coordinates set
    results = {r["id"]: r["response"]["result"]["status"]
               for m in gem.received if "toolResponse" in m for r in m["toolResponse"]["functionResponses"]}
    assert results == {"t1": "ok", "t2": "denied", "t3": "denied"}               # even if Gemini asks, the gateway refuses
    assert s.memory.list_facts(1)[0].text.startswith("Ada's")                    # nothing written to memory
    assert len(s.memory.list_facts(1)) == 1
    time.sleep(0.2)
    assert s.memory.recent_messages(1) == []                                     # stranger's words are not saved
    assert any(e["action"] == "voice.speaker_check" and e["detail"]["status"] == "mismatch" for e in s.audit.tail())


def test_speaker_service_down_fails_closed_for_enrolled(enrolled):
    c, s, gem, fake = enrolled
    fake.fail = True
    with c.websocket_connect("/ws/voice", headers=headers(c)) as ws:
        speak(ws, 1)
        seen = drain(ws, lambda j: j["type"] == "ready")
        ws.send_json({"type": "stop"})
    assert seen[0]["status"] == "unavailable" and seen[-1]["verified"] is False
    assert "jollof" not in setup_msg(gem)["systemInstruction"]["parts"][0]["text"]


def test_not_enrolled_keeps_normal_session_and_says_so(env):
    c, s, gem, fake = env
    with c.websocket_connect("/ws/voice", headers=headers(c)) as ws:
        seen = drain(ws, lambda j: j["type"] == "ready")
        ws.send_json({"type": "stop"})
    assert seen[0] == {"type": "speaker", "status": "not_enrolled"} and seen[-1]["verified"] is True
    assert "jollof" in setup_msg(gem)["systemInstruction"]["parts"][0]["text"]


def test_silence_ends_the_check(enrolled, monkeypatch):
    monkeypatch.setattr(voice, "VERIFY_TIMEOUT_S", 1.0)
    c, s, gem, fake = enrolled
    with c.websocket_connect("/ws/voice", headers=headers(c)) as ws:
        ws.send_bytes(b"\x00\x00" * 1600)
        seen = drain(ws, lambda j: j["type"] == "notice")
    assert "did not hear you" in seen[-1]["text"]
    assert gem.received == []                                                    # Gemini was never contacted


def test_voice_change_mid_session_ends_it(tmp_path):
    import asyncio
    c, s, gem, fake = build(tmp_path, speaker_check_seconds=1.0, speaker_recheck_seconds=1.0)
    asyncio.run(enrol_owner(s, fake))
    with c.websocket_connect("/ws/voice", headers=headers(c)) as ws:
        speak(ws, 1, 1.2)
        drain(ws, lambda j: j["type"] == "ready")
        speak(ws, 1, 1.2)                                                        # still the owner: continues
        speak(ws, 2, 1.2)                                                        # now somebody else is speaking
        seen = drain(ws, lambda j: j["type"] == "notice" and "voice changed" in j["text"], limit=200)
    assert "voice changed" in seen[-1]["text"]
    assert any(e["action"] == "voice.speaker_recheck" and e["detail"]["status"] == "mismatch" for e in s.audit.tail())
