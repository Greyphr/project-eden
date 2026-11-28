import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from eden.api import create_app
from eden.config import Settings
from tests.conftest import PASS, FakeProvider
from tests.helpers import FakeSpeaker, make_pcm

ORIGIN = "http://127.0.0.1:8080"
RAW = {"content-type": "application/octet-stream"}


@pytest.fixture
def env(tmp_path):
    fake = FakeSpeaker()
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(), speaker_url="http://speaker:9000")
    app = create_app(settings, providers=[FakeProvider("gemini", [])], speaker_client=fake)
    app.state.services.users.create_user("ada", "Ada", "owner", PASS)
    c = TestClient(app, base_url=ORIGIN)
    csrf = {"x-csrf-token": c.post("/api/login", json={"name": "ada", "passphrase": PASS}).json()["csrf"]}
    return c, fake, csrf


def test_status_before_enrolment(env):
    c, _, _ = env
    s = c.get("/api/speaker/status").json()
    assert s["enabled"] and not s["enrolled"] and s["required_samples"] == 5 and s["threshold"] == 0.6


def test_full_enrolment_and_test_over_http(env):
    c, fake, csrf = env
    assert c.post("/api/speaker/enrol/start", json={"passphrase": "wrong wrong wrong"}, headers=csrf).status_code == 400
    prompts = c.post("/api/speaker/enrol/start", json={"passphrase": PASS}, headers=csrf).json()["prompts"]
    assert len(prompts) == 5
    for i, p in enumerate(prompts):
        fake.say = p
        r = c.post(f"/api/speaker/enrol/sample?index={i}", content=make_pcm(1), headers={**RAW, **csrf})
        assert r.status_code == 200 and r.json()["accepted"] is True
    done = c.post("/api/speaker/enrol/finish", headers=csrf).json()
    assert done["samples"] == 5
    assert c.get("/api/speaker/status").json()["enrolled"] is True
    same = c.post("/api/speaker/test", content=make_pcm(1), headers={**RAW, **csrf}).json()
    other = c.post("/api/speaker/test", content=make_pcm(2), headers={**RAW, **csrf}).json()
    assert same["status"] == "match" and other["status"] == "mismatch"
    assert c.post("/api/speaker/delete", json={"passphrase": "wrong wrong wrong"}, headers=csrf).status_code == 400
    assert c.post("/api/speaker/delete", json={"passphrase": PASS}, headers=csrf).status_code == 200
    assert c.get("/api/speaker/status").json()["enrolled"] is False


def test_guards(env):
    c, fake, csrf = env
    assert c.post("/api/speaker/test", content=make_pcm(1), headers=RAW).status_code == 403            # CSRF
    assert c.post("/api/speaker/test", content=make_pcm(1), headers=csrf).status_code == 415           # wrong content type
    assert c.post("/api/speaker/test", content=b"\0" * (17 * 32000), headers={**RAW, **csrf}).status_code == 413
    assert c.post("/api/speaker/enrol/sample?index=0", content=make_pcm(1), headers={**RAW, **csrf}).status_code == 400  # not started
    assert c.post("/api/speaker/test", content=make_pcm(1), headers={**RAW, **csrf, "origin": "http://evil.example"}).status_code == 403
    c.cookies.clear()
    assert c.get("/api/speaker/status").status_code == 401


def test_rate_limit_on_passphrase_guessing(env):
    c, _, csrf = env
    codes = [c.post("/api/speaker/enrol/start", json={"passphrase": "bad bad bad bad"}, headers=csrf).status_code for _ in range(10)]
    assert 429 in codes


def test_disabled_when_no_service(tmp_path):
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode())
    app = create_app(settings, providers=[FakeProvider("gemini", [])])
    app.state.services.users.create_user("ada", "Ada", "owner", PASS)
    c = TestClient(app, base_url=ORIGIN)
    csrf = {"x-csrf-token": c.post("/api/login", json={"name": "ada", "passphrase": PASS}).json()["csrf"]}
    assert c.get("/api/speaker/status").json()["enabled"] is False
    assert c.post("/api/speaker/enrol/start", json={"passphrase": PASS}, headers=csrf).status_code == 400
