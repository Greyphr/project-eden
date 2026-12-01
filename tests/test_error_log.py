"""Eden's own error log and the owner-only tool that reads it."""
import json
import logging

from cryptography.fernet import Fernet

from eden.api import create_app
from eden.config import Settings
from eden.persona import build_system_prompt
from eden.tools.base import Risk

KEY = "AIzaSyTESTKEY1234567890abcdefghijk"


def make(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, master_key=Fernet.generate_key().decode(), gemini_api_key=KEY),
                     providers=[])
    s = app.state.services
    s.users.create_user("ada", "Ada", "owner", "a-long-passphrase-1")
    s.users.create_user("gue", "Guest", "guest", "a-long-passphrase-1")
    return app, s


def test_warnings_are_stored_scrubbed(tmp_path):
    _, s = make(tmp_path)
    logging.getLogger("eden.test").warning("call to wss://x.example/ws?key=%s failed, Bearer abc.def key %s", KEY, KEY)
    logging.getLogger("eden.test").info("not a problem")
    entries = s.errors.recent(0, 10)
    assert len(entries) == 1 and entries[0]["source"] == "eden.test"
    assert KEY not in entries[0]["message"] and "abc.def" not in entries[0]["message"] and "?" not in entries[0]["message"]


async def test_owner_sees_failed_tool_and_voice_error_but_never_transcripts(tmp_path, monkeypatch):
    app, s = make(tmp_path)
    gateway, owner = app.state.gateway, s.users.get(1)

    async def boom(*args, **kwargs):
        raise RuntimeError(f"upstream rejected {KEY}")

    spec = gateway.registry.get("get_time")
    object.__setattr__(spec, "handler", boom)
    await gateway.invoke(owner, "get_time", {}, channel="voice")
    s.events.publish("error", user_id=owner.id, reason="closed by Gemini (code 1007)")
    s.events.publish("transcript", user_id=owner.id, who="you", text="private words")
    s.events.publish("error", user_id=2, reason="someone else")

    out = await gateway.invoke(owner, "read_system_logs", {}, channel="voice")
    text = json.dumps(out.data)
    assert out.status == "ok"
    assert "code 1007" in text and "get_time" in text and "RuntimeError" in text
    assert KEY not in text and "private words" not in text and "someone else" not in text


async def test_only_the_owner_may_read_logs(tmp_path):
    app, s = make(tmp_path)
    assert (await app.state.gateway.invoke(s.users.get(2), "read_system_logs", {}, channel="text")).status == "denied"
    registry = app.state.gateway.registry
    for role in ("guest", "family", "unverified"):
        assert "read_system_logs" not in {d["name"] for d in registry.declarations(role, services=s)}
    assert "read_system_logs" in {d["name"] for d in registry.declarations("owner", Risk.LOW, services=s)}
    assert "read_system_logs" in build_system_prompt(s.users.get(1), [], "Ada", "UTC", "text")
    assert "read_system_logs" not in build_system_prompt(s.users.get(2), [], "Ada", "UTC", "text")
