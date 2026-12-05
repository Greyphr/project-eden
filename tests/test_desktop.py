"""Eden Desktop launcher (Phase 1): data folder, master key, port, static serving, setup and API limits."""
from __future__ import annotations

import json
import os
import urllib.request

import pytest
from fastapi.testclient import TestClient

from eden import desktop
from eden.api import create_app
from tests.conftest import PASS


@pytest.fixture
def web_root(tmp_path):
    root = tmp_path / "web"
    root.mkdir()
    (root / "index.html").write_text("<!doctype html><title>Eden</title>", encoding="utf-8")
    (root / "style.css").write_text("body{color:#fff}", encoding="utf-8")
    (root / "app.js").write_text("/* panel */", encoding="utf-8")
    return root


def make_client(settings, web_root, *, setup=False, origin="http://127.0.0.1:8080"):
    api = create_app(settings, providers=[])
    manager = desktop.SetupManager(api.state.services.users, origin) if setup else None
    app = desktop.DesktopApp(api, web_root=web_root, origin=origin, setup=manager)
    return TestClient(app, base_url=origin), api


def test_default_data_dir_is_per_user(monkeypatch, tmp_path):
    monkeypatch.delenv("EDEN_DATA_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    d = desktop.default_data_dir()
    assert d == tmp_path / "Eden"


def test_edn_data_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("EDEN_DATA_DIR", str(tmp_path / "custom"))
    assert desktop.default_data_dir() == tmp_path / "custom"


def test_master_key_is_generated_once(monkeypatch, tmp_path):
    monkeypatch.delenv("MASTER_KEY", raising=False)
    first = desktop.ensure_master_key(tmp_path)
    second = desktop.ensure_master_key(tmp_path)
    assert first == second
    assert (tmp_path / "master_key").read_text(encoding="utf-8").strip() == first
    if os.name != "nt":
        assert (tmp_path / "master_key").stat().st_mode & 0o077 == 0


def test_master_key_uses_environment_when_present(monkeypatch, tmp_path):
    monkeypatch.setenv("MASTER_KEY", "preset-key")
    assert desktop.ensure_master_key(tmp_path) == "preset-key"
    assert not (tmp_path / "master_key").exists()


def test_bind_socket_returns_a_free_loopback_port():
    sock, port = desktop.bind_server_socket()
    try:
        assert port > 0
    finally:
        sock.close()
    assert desktop.pick_free_port() > 0


def test_static_index_is_served_with_the_caddy_security_headers(settings, web_root):
    client, _ = make_client(settings, web_root)
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 200
    assert "Eden" in r.text
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "ws://127.0.0.1:8080" in csp
    assert "sdk.scdn.co" in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cache-control"] == "no-store"
    assert "microphone=(self)" in r.headers["permissions-policy"]


def test_static_assets_get_types_and_the_same_headers(settings, web_root):
    client, _ = make_client(settings, web_root)
    css = client.get("/style.css")
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert css.headers["content-security-policy"]
    js = client.get("/app.js")
    assert js.headers["content-type"].startswith("text/javascript")


def test_static_rejects_traversal_and_missing_files(settings, web_root):
    client, _ = make_client(settings, web_root)
    assert client.get("/%2e%2e/eden/api.py").status_code == 404
    assert client.get("/nope.js").status_code == 404


def test_api_request_bodies_keep_caddy_limits(settings, web_root):
    client, _ = make_client(settings, web_root)
    too_big = b"x" * (desktop.API_BODY_LIMIT + 1)
    r = client.post("/api/login", content=too_big)
    assert r.status_code == 413
    # The profile route has a higher limit, so the same-size body reaches the route (and fails auth, not the limit).
    r = client.post("/api/profile", content=b"x" * (desktop.API_BODY_LIMIT + 1))
    assert r.status_code != 413
    assert desktop.api_body_limit("/api/profile/avatar") == desktop.PROFILE_BODY_LIMIT


def test_first_run_setup_creates_the_owner(settings, web_root):
    client, api = make_client(settings, web_root, setup=True)

    redirect = client.get("/", follow_redirects=False)
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/setup"

    page = client.get("/setup", follow_redirects=False)
    assert page.status_code == 200
    assert "Create owner account" in page.text

    mismatch = client.post("/setup", data={"name": "ada", "display_name": "Ada",
                                           "passphrase": PASS, "confirm": "wrong-passphrase"},
                           follow_redirects=False)
    assert mismatch.status_code == 400
    assert api.state.services.users.get_owner() is None

    created = client.post("/setup", data={"name": "ada", "display_name": "Ada",
                                          "passphrase": PASS, "confirm": PASS},
                          follow_redirects=False)
    assert created.status_code == 303
    assert created.headers["location"] == "/"
    owner = api.state.services.users.get_owner()
    assert owner is not None and owner.name == "ada"

    home = client.get("/", follow_redirects=False)
    assert home.status_code == 200
    assert "Eden" in home.text
    assert client.get("/setup", follow_redirects=False).headers["location"] == "/"


def test_setup_page_heads_up_before_owner_exists(settings, web_root):
    client, _ = make_client(settings, web_root, setup=True)
    page = client.get("/setup")
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-content-type-options"] == "nosniff"


def test_setup_rejects_cross_site_posts(settings, web_root):
    client, api = make_client(settings, web_root, setup=True)
    evil = client.post("/setup", headers={"origin": "http://evil.example"},
                       data={"name": "ada", "display_name": "Ada", "passphrase": PASS, "confirm": PASS})
    assert evil.status_code == 403
    fetch = client.post("/setup", headers={"sec-fetch-site": "cross-site"},
                        data={"name": "ada", "display_name": "Ada", "passphrase": PASS, "confirm": PASS})
    assert fetch.status_code == 403
    assert api.state.services.users.get_owner() is None


def test_ready_line_is_json_for_electron():
    info = desktop.ReadyInfo(port=12345, pid=678, origin="http://127.0.0.1:12345")
    parsed = json.loads(info.line())
    assert parsed == {"event": desktop.READY_EVENT, "port": 12345, "pid": 678,
                      "origin": "http://127.0.0.1:12345"}


def test_launcher_prepare_wires_data_dir_and_origin(monkeypatch, tmp_path, web_root):
    monkeypatch.delenv("MASTER_KEY", raising=False)
    launcher = desktop.Launcher(data_dir=tmp_path / "data", web_root=web_root, setup=False)
    try:
        settings = launcher.prepare()
        assert settings.data_dir == tmp_path / "data"
        assert launcher.info is not None
        assert launcher.info.port > 0
        assert settings.public_origin == launcher.info.origin
        assert (tmp_path / "data" / "master_key").is_file()
        assert os.environ["DATA_DIR"] == str(tmp_path / "data")
        assert os.environ["PUBLIC_ORIGIN"] == launcher.info.origin
        assert os.environ["COOKIE_SECURE"] == "false"
        assert settings.cookie_secure is False
    finally:
        launcher.stop()
        for name in ("DATA_DIR", "MASTER_KEY", "PUBLIC_ORIGIN", "COOKIE_SECURE"):
            os.environ.pop(name, None)


def test_launcher_serves_the_api_and_stops_cleanly(monkeypatch, tmp_path, web_root):
    monkeypatch.setenv("LICENSE_REQUIRED", "false")
    launcher = desktop.Launcher(data_dir=tmp_path / "data", web_root=web_root, setup=False, log_level="warning")
    try:
        info = launcher.start()
        with urllib.request.urlopen(info.origin + "/api/health", timeout=5) as resp:
            assert resp.status == 200
            assert b"ok" in resp.read().lower()
        with urllib.request.urlopen(info.origin + "/", timeout=5) as resp:
            assert b"Eden" in resp.read()
    finally:
        launcher.stop()
        for name in ("DATA_DIR", "MASTER_KEY", "PUBLIC_ORIGIN", "COOKIE_SECURE", "LICENSE_REQUIRED"):
            os.environ.pop(name, None)
    assert launcher._thread is None
