import dataclasses
import json
import time

from fastapi.testclient import TestClient

from eden.api import create_app
from eden.logbuffer import LogBuffer
from eden.updates import is_newer
from tests.conftest import PASS, FakeProvider

ORIGIN = "http://127.0.0.1:8080"


def login(client, name="ada"):
    r = client.post("/api/login", json={"name": name, "passphrase": PASS})
    assert r.status_code == 200
    return {"x-csrf-token": r.json()["csrf"]}


def app_with(settings):
    app = create_app(settings, providers=[FakeProvider("gemini", [])])
    s = app.state.services
    s.users.create_user("ada", "Ada", "owner", PASS)
    s.users.create_user("fam", "Family", "family", PASS)
    return TestClient(app, base_url=ORIGIN), s


def test_log_buffer_scrubs_secrets_and_filters_levels():
    buf = LogBuffer(("supersecret",))
    buf.add("eden.db", "INFO", "started")
    buf.add("eden.web", "WARNING", "token supersecret failed at https://x.test/?key=1")
    buf.add("other", "ERROR", "not captured?")
    rows = buf.recent(min_level="WARNING")
    assert [r["level"] for r in rows] == ["ERROR", "WARNING"] or [r["level"] for r in rows] == ["WARNING"]
    assert all("supersecret" not in r["message"] for r in rows)
    assert all("?key=1" not in r["message"] for r in rows)
    assert [r["source"] for r in buf.recent(source="web")] == ["eden.web"]


def test_update_version_comparison():
    assert is_newer("v1.2.0", "1.1.9") is True
    assert is_newer("v0.1.0", "0.1.0") is False
    assert is_newer("v0.1.1", "dev") is None
    assert is_newer("v1.0", "0.9.9") is True


def test_alerts_logs_and_updates_are_owner_only(settings, tmp_path):
    settings = dataclasses.replace(settings, update_enabled=False, update_request_dir=str(tmp_path / "update"))
    c, s = app_with(settings)
    owner = login(c)
    other = TestClient(c.app, base_url=ORIGIN)
    fam = login(other, "fam")
    s.logs.add("eden.test", "WARNING", "a harmless test line", "test.py:1")

    assert c.get("/api/alerts", headers=owner).status_code == 200
    assert c.get("/api/logs", headers=owner).json()["entries"][0]["message"] == "a harmless test line"
    assert c.get("/api/update/status", headers=owner).json()["enabled"] is False
    assert other.get("/api/alerts", headers=fam).status_code == 403
    assert other.get("/api/logs", headers=fam).status_code == 403


def test_update_queue_writes_a_request_for_the_host_script(settings, tmp_path):
    folder = tmp_path / "update"
    settings = dataclasses.replace(settings, update_enabled=True, update_request_dir=str(folder),
                                   update_apply_enabled=True)
    c, s = app_with(settings)
    h = login(c)
    r = c.post("/api/update/queue", json={"tag": "v0.2.0"}, headers=h)
    assert r.status_code == 200, r.text
    saved = json.loads((folder / "request.json").read_text())
    assert saved["tag"] == "v0.2.0" and saved["requested_by"] == "ada"
    bad = c.post("/api/update/queue", json={"tag": "../etc"}, headers=h)
    assert bad.status_code in (409, 422)
    assert not (folder / "result.json").exists()


def test_alert_ignore_snooze_and_repair_queue(settings, tmp_path):
    settings = dataclasses.replace(settings, update_enabled=False, update_request_dir=str(tmp_path / "update"))
    c, s = app_with(settings)
    h = login(c)
    s.errors.add("eden.gateway", "ERROR", "Tool anime_play failed: not in the catalogue", "gateway.py:196")
    s.alerts._checked_at = None
    d = c.get("/api/alerts", headers=h).json()
    item = next(row for row in d["items"] if row["kind"] == "error")
    assert item["severity"] == "alert" and item["id"].startswith("error:")

    ignored = c.post(f"/api/alerts/{item['id']}/state", json={"action": "ignore"}, headers=h)
    assert ignored.status_code == 200, ignored.text
    assert item["id"] not in [row["id"] for row in ignored.json()["items"]]

    s.errors.add("eden.router", "ERROR", "provider gemini failed with 429", "router.py:88")
    s.alerts._checked_at = None
    d = c.get("/api/alerts", headers=h).json()
    second = next(row for row in d["items"] if row["kind"] == "error")
    snoozed = c.post(f"/api/alerts/{second['id']}/state", json={"action": "snooze", "hours": 1}, headers=h)
    assert snoozed.status_code == 200
    assert second["id"] not in [row["id"] for row in snoozed.json()["items"]]
    with s.alerts.db.tx() as conn:
        conn.execute("UPDATE alert_states SET until = ? WHERE alert_id = ?", (time.time() - 1, second["id"]))
    assert second["id"] in [row["id"] for row in s.alerts.snapshot()["items"]]

    repaired = c.post("/api/repair", json={"alert_id": second["id"]}, headers=h)
    assert repaired.status_code == 200, repaired.text
    saved = json.loads((settings.data_dir / "repair" / "request.json").read_text())
    assert saved["alert"]["id"] == second["id"] and saved["errors"]
    assert "untrusted" in saved["note"]

    assert c.post("/api/alerts/nope/state", json={"action": "ignore"}, headers=h).status_code == 404
    assert c.post("/api/repair", json={"alert_id": "nope"}, headers=h).status_code == 404
    other = TestClient(c.app, base_url=ORIGIN)
    fam = login(other, "fam")
    assert other.post(f"/api/alerts/{second['id']}/state", json={"action": "ignore"}, headers=fam).status_code == 403


def test_older_errors_drop_from_alert_level_and_disappear(settings, tmp_path):
    settings = dataclasses.replace(settings, update_enabled=False, update_request_dir=str(tmp_path / "update"))
    _, s = app_with(settings)
    now = time.time()
    with s.errors.db.tx() as conn:
        conn.execute("INSERT INTO error_log (ts, source, level, message, location) VALUES (?,?,?,?,?)",
                     (now - 31 * 60, "eden.test", "ERROR", "half an hour old", "old.py:1"))
        conn.execute("INSERT INTO error_log (ts, source, level, message, location) VALUES (?,?,?,?,?)",
                     (now - 7 * 3600, "eden.test", "CRITICAL", "a week-old problem", "older.py:1"))
    items = s.alerts._error_items()
    assert any(row["detail"] == "half an hour old" and row["severity"] == "warn" for row in items)
    assert all(row["detail"] != "a week-old problem" for row in items)
