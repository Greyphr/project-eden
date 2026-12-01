"""A wake answer leaves a three-minute follow-up window, not an immediate return to idle."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from eden.config import Settings
from eden.wake_hub import _SessionSocket


class Feed:
    def __init__(self):
        self.items = []

    def put(self, message):
        self.items.append(message)


class Hub:
    def __init__(self, delay):
        self.services = SimpleNamespace(settings=SimpleNamespace(wake_idle_seconds=delay))
        self.sent = []

    async def _send_json(self, payload):
        self.sent.append(payload)

    async def _send_bytes(self, data):
        self.sent.append(data)


def stops(feed):
    return [json.loads(m["text"]) for m in feed.items if "text" in m] == [{"type": "stop"}]


def test_defaults_are_three_minutes():
    root = Path(__file__).parents[1]
    assert Settings().wake_idle_seconds == 180.0
    assert 'default=180.0, help="quiet time after a reply' in (root / "wake" / "eden_wake.py").read_text(encoding="utf-8")


async def test_turn_complete_waits_before_stopping_the_session():
    feed = Feed()
    sock = _SessionSocket(Hub(0.05), feed)
    await sock.send_json({"type": "turn_complete"})
    assert feed.items == []
    await asyncio.sleep(0.12)
    assert stops(feed)


async def test_new_speech_restarts_the_follow_up_window():
    feed, hub = Feed(), Hub(0.08)
    sock = _SessionSocket(hub, feed)
    await sock.send_json({"type": "turn_complete"})
    await asyncio.sleep(0.03)
    await sock.send_bytes(b"audio")
    await asyncio.sleep(0.08)
    assert feed.items == []          # the first timer was cancelled by the follow-up
    await sock.send_json({"type": "turn_complete"})
    await asyncio.sleep(0.12)
    assert stops(feed)


def test_documented_default_matches_code():
    root = Path(__file__).parents[1]
    assert "3 minutes" in (root / "README.md").read_text(encoding="utf-8")
    assert "default 180" in (root / "wake" / "README.md").read_text(encoding="utf-8")


async def test_pending_command_holds_the_session_open_until_it_finishes():
    feed = Feed()
    sock = _SessionSocket(Hub(0.05), feed)
    await sock.send_json({"type": "turn_complete"})          # earlier answer: window running
    await sock.send_json({"type": "command", "pending": True})
    await sock.send_json({"type": "turn_complete"})          # filler turn while the command still runs
    await asyncio.sleep(0.12)
    assert feed.items == []
    await sock.send_json({"type": "command", "pending": False})
    await asyncio.sleep(0.12)
    assert stops(feed)
