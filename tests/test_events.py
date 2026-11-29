"""The voice event bus: ring buffer, slow subscribers, redaction and retention."""
import json
import time

from eden.config import Settings
from eden.db import Database
from eden.events import EventBus


def make_bus(tmp_path, **kwargs):
    settings = Settings(data_dir=tmp_path)
    return EventBus(Database(settings.db_path), **kwargs)


def test_ring_buffer_keeps_only_the_last_500_events(tmp_path):
    bus = make_bus(tmp_path)
    for i in range(501):
        bus.publish("notice", text=str(i))
    recent = bus.recent()
    assert len(recent) == 500
    assert [e["id"] for e in recent[:2]] == [2, 3]
    assert recent[-1]["data"]["text"] == "500"
    assert [e["id"] for e in bus.history(0, limit=2000)] == list(range(1, 502))


def test_publish_redacts_keys_and_truncates_strings(tmp_path):
    bus = make_bus(tmp_path)
    secret = "AIzaSySECRET1234567890"
    bus.publish("notice", api_key=secret, nested={"token": secret, "safe": "x" * 600}, text="A" * 600)
    event = bus.recent()[0]
    dumped = json.dumps(event)
    assert secret not in dumped
    assert event["data"]["api_key"] == "[redacted]"
    assert event["data"]["nested"]["token"] == "[redacted]"
    assert len(event["data"]["text"]) == 500
    assert len(event["data"]["nested"]["safe"]) == 500
    assert secret not in json.dumps(bus.history(0)[0])          # the same clean data is persisted


def test_prune_removes_old_rows_and_ids_keep_increasing(tmp_path):
    bus = make_bus(tmp_path, retention_days=1)
    bus.publish("notice", text="new")
    bus.publish("notice", text="old")
    with bus.db.connect() as c:
        c.execute("UPDATE voice_events SET ts=? WHERE id=2", (time.time() - 3 * 86400,))
    assert bus.prune() == 1
    rows = bus.history(0)
    assert [r["data"]["text"] for r in rows] == ["new"]

    restarted = EventBus(bus.db, retention_days=1)
    assert restarted.publish("notice", text="after restart")["id"] == 3


async def test_slow_subscriber_drops_its_oldest_event(tmp_path):
    bus = make_bus(tmp_path, subscriber_size=2)
    queue, backlog = await bus.subscribe(0)
    assert backlog == [] and bus.subscriber_count() == 1
    for i in range(3):
        bus.publish("notice", text=str(i))
    got = [queue.get_nowait()["data"]["text"] for _ in range(2)]
    assert got == ["1", "2"]
    assert queue.empty()
    bus.unsubscribe(queue)
    assert bus.subscriber_count() == 0
