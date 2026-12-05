"""Serial-key feature rules are enforced by the server, not just the panel."""
import time

import pytest
from fastapi.testclient import TestClient

from eden.api import create_app
from eden.config import Settings
from eden.security import install_id
from tests.conftest import PASS, FakeProvider, text

ORIGIN = "http://127.0.0.1:8080"


def make(tmp_path, license_required=False, script=(), public_key=""):
    from cryptography.fernet import Fernet
    settings = Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(), gemini_api_key="g",
                        openai_api_key="o", license_required=license_required, license_public_key=public_key)
    app = create_app(settings, providers=[FakeProvider("gemini", list(script))])
    s = app.state.services
    if not s.users.list_users():                                   # a restart reopens the same data folder
        s.users.create_user("ada", "Ada", "owner", PASS)
        s.users.create_user("fam", "Fam", "family", PASS)
        s.users.create_user("gue", "Guest", "guest", PASS)
    return TestClient(app, base_url=ORIGIN), s


def login(c, name):
    r = c.post("/api/login", json={"name": name, "passphrase": PASS})
    assert r.status_code == 200
    return {"x-csrf-token": r.json()["csrf"], "origin": ORIGIN}, r.json()["user"]["id"]


def features(c):
    return set(c.get("/api/me").json()["features"])


def test_self_hosted_rules_match_what_the_panel_always_did(tmp_path):
    for name, expect_code in (("ada", True), ("fam", True), ("gue", False)):
        c, _ = make(tmp_path / name)
        login(c, name)
        f = features(c)
        assert ("code" in f) is expect_code and ("wake" in f) is expect_code
        assert {"chat", "anime", "manga", "music", "voice", "memory"} <= f   # never key-gated here


def test_guest_with_a_key_gets_exactly_the_keys_gated_features(tmp_path):
    c, s = make(tmp_path)
    _, uid = login(c, "gue")
    s.users.set_serial_key(uid, "EDN-X", "beta", ["wake"], None)
    f = features(c)
    assert "wake" in f and "code" not in f


def test_licence_required_means_no_key_no_features(tmp_path):
    c, s = make(tmp_path, license_required=True, script=[text("gemini", "hi")])
    h, uid = login(c, "ada")                                        # even the owner
    assert features(c) == set()
    assert c.get("/api/me").json()["license_required"] is True
    assert c.post("/api/chat", json={"message": "hi"}, headers=h).status_code == 403
    assert c.get("/api/anime/airing").status_code == 403
    assert c.get("/api/spotify/player").status_code == 403
    # the screens needed to enter a key stay reachable
    assert c.get("/api/account/serial-key").status_code == 200
    assert c.get("/api/account").status_code == 200
    s.users.set_serial_key(uid, "EDN-X", "standard", ["chat"], None)
    assert features(c) == {"chat"}
    assert c.post("/api/chat", json={"message": "hi"}, headers=h).status_code == 200
    assert c.get("/api/anime/airing").status_code == 403           # key has no anime


def test_all_feature_key_unlocks_everything_and_expired_key_nothing(tmp_path):
    c, s = make(tmp_path, license_required=True)
    _, uid = login(c, "ada")
    s.users.set_serial_key(uid, "EDN-ADM", "admin", ["all"], time.time() + 3600)
    assert {"chat", "code", "wake", "music", "anime"} <= features(c)
    s.users.set_serial_key(uid, "EDN-ADM", "admin", ["all"], time.time() - 5)
    assert features(c) == set()


def test_unauthenticated_requests_still_get_401_not_403(tmp_path):
    c, _ = make(tmp_path, license_required=True)
    assert c.get("/api/anime/airing").status_code == 401


def test_voice_websocket_refuses_without_the_voice_feature(tmp_path):
    from starlette.websockets import WebSocketDisconnect
    c, _ = make(tmp_path, license_required=True)
    login(c, "ada")
    cookie = f"eden_session={c.cookies.get('eden_session')}"
    with pytest.raises(WebSocketDisconnect) as e, c.websocket_connect("/ws/voice", headers={"origin": ORIGIN, "cookie": cookie}):
        pass
    assert e.value.code == 4403


def test_install_id_is_random_and_stable(tmp_path):
    a = install_id(tmp_path / "one")
    assert a == install_id(tmp_path / "one") and len(a) == 32
    assert install_id(tmp_path / "two") != a                        # a different machine gets a different ID


# ---------------------------------------------------------------- offline licence keys
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from eden.licensing import _b64e, sign_license

PRIVATE = Ed25519PrivateKey.generate()
PUBLIC = _b64e(PRIVATE.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def activate(c, h, token):
    return c.post("/api/account/verify-serial-key", json={"key": token}, headers=h)


def test_activate_once_then_keep_access_even_after_a_restart(tmp_path):
    c, _ = make(tmp_path, license_required=True, public_key=PUBLIC)
    h, _ = login(c, "ada")
    assert features(c) == set()
    info = c.get("/api/account/serial-key").json()
    assert info["verified"] is False and info["install_id"] == install_id(tmp_path)
    token = sign_license(PRIVATE, install_id=info["install_id"], tier="beta", features=["chat", "music"])
    r = activate(c, h, token)
    assert r.status_code == 200 and r.json()["tier"] == "beta"
    assert features(c) == {"chat", "music"}
    assert token not in str(c.get("/api/me").json())                # the key itself never goes back to the browser
    again = c.get("/api/account/serial-key").json()
    assert again["verified"] is True and again["install_id"] == info["install_id"]
    # close the app and open it again: still licensed, nothing to re-enter
    c2, _ = make(tmp_path, license_required=True, public_key=PUBLIC)
    login(c2, "ada")
    assert features(c2) == {"chat", "music"}


def test_keys_only_work_on_the_install_they_were_made_for(tmp_path):
    c, _ = make(tmp_path / "mine", license_required=True, public_key=PUBLIC)
    h, _ = login(c, "ada")
    elsewhere = sign_license(PRIVATE, install_id="someone-elses-install-id", tier="beta")
    r = activate(c, h, elsewhere)
    assert r.status_code == 400 and "different installation" in r.json()["detail"]
    assert features(c) == set()


def test_expired_forged_and_garbled_keys_are_refused(tmp_path):
    c, _ = make(tmp_path, license_required=True, public_key=PUBLIC)
    h, _ = login(c, "ada")
    me = install_id(tmp_path)
    expired = sign_license(PRIVATE, install_id=me, expires_at=time.time() - 60)
    assert "expired" in activate(c, h, expired).json()["detail"]
    forged = sign_license(Ed25519PrivateKey.generate(), install_id=me)
    assert "not valid" in activate(c, h, forged).json()["detail"]
    good = sign_license(PRIVATE, install_id=me)
    head, body, sig = good.split(".")
    tampered = f"{head}.{body[:-2]}xx.{sig}"
    assert activate(c, h, tampered).status_code == 400
    assert activate(c, h, "nonsense").status_code == 400
    assert features(c) == set()


def test_an_expiring_key_stops_granting_features_when_it_runs_out(tmp_path):
    c, _ = make(tmp_path, license_required=True, public_key=PUBLIC)
    h, _ = login(c, "ada")
    token = sign_license(PRIVATE, install_id=install_id(tmp_path), expires_at=time.time() + 1.2)
    assert activate(c, h, token).status_code == 200 and "chat" in features(c)
    time.sleep(1.5)
    assert features(c) == set()


def test_only_the_owner_can_activate_and_a_build_without_a_public_key_says_so(tmp_path):
    c, _ = make(tmp_path / "a", license_required=True, public_key=PUBLIC)
    h, _ = login(c, "fam")
    token = sign_license(PRIVATE, install_id=install_id(tmp_path / "a"))
    assert activate(c, h, token).status_code == 403
    c2, _ = make(tmp_path / "b", license_required=True)             # no public key anywhere
    h2, _ = login(c2, "ada")
    r = activate(c2, h2, token)
    assert r.status_code == 400 and "no licence key configured" in r.json()["detail"]


def test_all_licensed_accounts_on_the_install_share_the_grant(tmp_path):
    c, _ = make(tmp_path, license_required=True, public_key=PUBLIC)
    h, _ = login(c, "ada")
    activate(c, h, sign_license(PRIVATE, install_id=install_id(tmp_path), features=["all"]))
    c2 = TestClient(c.app, base_url=ORIGIN)
    login(c2, "fam")
    assert {"chat", "code", "wake", "anime"} <= features(c2)
