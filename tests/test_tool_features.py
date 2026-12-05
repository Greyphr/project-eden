"""The assistant's tools respect the serial key too, not just the web pages."""
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from eden.licensing import _b64e, sign_license
from eden.security import install_id
from tests.conftest import PASS
from tests.test_license import login, make

# Tools that deliberately need no feature of their own (the chat/voice entry points are gated already).
OPEN_TOOLS = {"get_time", "get_weather", "add_reminder", "list_reminders", "complete_reminder",
              "web_search", "web_images", "read_webpage", "deep_research", "read_system_logs"}

PRIVATE = Ed25519PrivateKey.generate()
PUBLIC = _b64e(PRIVATE.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def names(decls):
    return {d["name"] for d in decls}


def licensed_owner(tmp_path, features):
    c, s = make(tmp_path, license_required=True, public_key=PUBLIC)
    h, uid = login(c, "ada")
    token = sign_license(PRIVATE, install_id=install_id(tmp_path), features=features)
    assert c.post("/api/account/verify-serial-key", json={"key": token}, headers=h).status_code == 200
    return c, s, s.users.get(uid)


def test_every_tool_is_either_tied_to_a_feature_or_deliberately_open(tmp_path):
    c, _ = make(tmp_path)
    reg = c.app.state.gateway.registry
    unclassified = {t.name for t in reg.all() if reg.feature_of(t.name) is None} - OPEN_TOOLS
    assert unclassified == set(), f"Decide which serial-key feature these tools belong to: {sorted(unclassified)}"


async def test_a_tool_whose_feature_is_missing_is_refused_and_hidden(tmp_path):
    c, s, owner = licensed_owner(tmp_path, ["chat"])
    gw = c.app.state.gateway
    r = await gw.invoke(owner, "spotify_pause", {}, channel="text")
    assert r.status == "denied" and "music" in r.message and "serial key" in r.message
    assert (await gw.invoke(owner, "get_time", {}, channel="text")).status == "ok"        # open tools still work
    for tool in ("anime_watching", "manga_bookmarks", "code_status", "recall"):
        assert (await gw.invoke(owner, tool, {}, channel="text")).status == "denied", tool
    offered = names(gw.registry.declarations("owner", services=s, user=owner))
    assert "get_time" in offered
    assert not {n for n in offered if n.startswith(("spotify_", "anime_", "manga_", "code_"))}
    assert not offered & {"remember_fact", "recall", "list_facts"}


async def test_the_feature_in_the_key_turns_exactly_those_tools_on(tmp_path):
    c, s, owner = licensed_owner(tmp_path, ["chat", "memory"])
    gw = c.app.state.gateway
    r = await gw.invoke(owner, "remember_fact", {"text": "likes tea"}, channel="text")
    assert r.status == "ok"
    offered = names(gw.registry.declarations("owner", services=s, user=owner))
    assert {"remember_fact", "recall"} <= offered and "spotify_play" not in offered


async def test_an_all_key_offers_everything_the_role_allows(tmp_path):
    c, s, owner = licensed_owner(tmp_path, ["all"])
    gw = c.app.state.gateway
    offered = names(gw.registry.declarations("owner", services=s, user=owner))
    assert {"spotify_play", "anime_play", "manga_latest", "remember_fact"} <= offered


async def test_self_hosted_rules_are_unchanged_for_tools(tmp_path):
    c, s = make(tmp_path)                                      # LICENSE_REQUIRED off
    _, uid = login(c, "fam")
    fam = s.users.get(uid)
    gw = c.app.state.gateway
    r = await gw.invoke(fam, "spotify_pause", {}, channel="text")
    assert not (r.status == "denied" and "serial key" in r.message)       # music was never key-gated here
    r = await gw.invoke(fam, "code_status", {}, channel="text")
    assert r.status != "denied" or "serial key" not in r.message           # family without a key: still allowed
    _, gid = login(c, "gue")
    guest = s.users.get(gid)
    assert "remember_fact" in names(gw.registry.declarations("guest", services=s, user=guest))


async def test_an_approved_request_is_rechecked_when_it_finally_runs(tmp_path):
    c, _, owner = licensed_owner(tmp_path, ["chat", "memory"])
    gw = c.app.state.gateway
    asked = await gw.invoke(owner, "forget_all_facts", {}, channel="text")
    assert asked.status == "approval_required"
    (tmp_path / "license.key").unlink()                        # the licence goes away before it is approved
    done = await gw.approve(owner, asked.approval_id, PASS)
    assert done.status == "denied" and "memory" in done.message


@pytest.mark.parametrize("feature,tool", [("music", "spotify_pause"), ("anime", "anime_watching")])
async def test_voice_is_checked_as_well(tmp_path, feature, tool):
    c, _, owner = licensed_owner(tmp_path, ["voice"])
    r = await c.app.state.gateway.invoke(owner, tool, {}, channel="voice")
    assert r.status == "denied" and feature in r.message
