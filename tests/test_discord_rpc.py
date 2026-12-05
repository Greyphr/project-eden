import pytest
from fastapi.testclient import TestClient

from eden.api import create_app
from tests.conftest import PASS

ORIGIN = "http://127.0.0.1:8080"


@pytest.fixture
def client(settings):
    app = create_app(settings, providers=[])
    app.state.services.users.create_user("ada", "Ada", "owner", PASS)
    app.state.services.users.create_user("gue", "Guest", "guest", PASS)
    return TestClient(app, base_url=ORIGIN), app.state.services


def login(c, name="ada"):
    r = c.post("/api/login", json={"name": name, "passphrase": PASS})
    assert r.status_code == 200
    return {"x-csrf-token": r.json()["csrf"]}


def test_discord_rpc_requires_a_session(client):
    c, _ = client
    assert c.get("/api/account/discord-rpc").status_code == 401
    assert c.put("/api/account/discord-rpc", json={"enabled": False}).status_code == 401


def test_discord_rpc_defaults_to_on_and_saves_the_choice(client):
    c, _ = client
    h = login(c)
    assert c.get("/api/account/discord-rpc").json() == {"enabled": True}
    r = c.put("/api/account/discord-rpc", json={"enabled": False}, headers=h)
    assert r.status_code == 200 and r.json() == {"enabled": False}
    assert c.get("/api/account/discord-rpc").json() == {"enabled": False}
    c.put("/api/account/discord-rpc", json={"enabled": True}, headers=h)
    assert c.get("/api/account/discord-rpc").json() == {"enabled": True}


def test_discord_rpc_put_needs_csrf_and_rejects_extra_fields(client):
    c, _ = client
    h = login(c)
    assert c.put("/api/account/discord-rpc", json={"enabled": False}).status_code == 403
    assert c.put("/api/account/discord-rpc", json={"enabled": False, "extra": 1}, headers=h).status_code == 422
    assert c.put("/api/account/discord-rpc", json={"enabled": "yes"}, headers=h).status_code == 422


def test_discord_rpc_choice_is_per_person(client):
    c, _ = client
    h = login(c, "ada")
    c.put("/api/account/discord-rpc", json={"enabled": False}, headers=h)
    c.cookies.clear()
    h = login(c, "gue")
    assert c.get("/api/account/discord-rpc").json() == {"enabled": True}


def test_preferences_survive_bad_json_and_keep_other_keys(client):
    _, services = client
    with services.db.connect() as conn:
        uid = conn.execute("SELECT id FROM users WHERE name='ada'").fetchone()[0]
    with services.db.tx() as conn:
        conn.execute("INSERT INTO preferences (user_id, data, updated_at) VALUES (?,?,0)", (uid, "not json"))
    assert services.users.get_preferences(uid) == {}
    services.users.set_preference(uid, "theme", "dark")
    services.users.set_preference(uid, "discord_rpc", False)
    assert services.users.get_preferences(uid) == {"theme": "dark", "discord_rpc": False}
