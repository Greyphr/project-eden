import asyncio
import json
import time

import pytest

from eden.audit import AuditLog
from eden.egress import EgressBlocked, EgressClient, check_url
from eden.security import RateLimiter, Vault, hash_passphrase, verify_passphrase
from eden.users import AuthError
from tests.conftest import PASS


async def test_passphrase_hash_and_min_length():
    h = hash_passphrase(PASS)
    assert await verify_passphrase(h, PASS) and not await verify_passphrase(h, "wrong passphrase!!")
    assert not await verify_passphrase(None, PASS)  # unknown user can never succeed
    with pytest.raises(ValueError):
        hash_passphrase("short")


def test_vault_roundtrip_and_ciphertext_differs(settings):
    v = Vault(settings.master_key)
    enc = v.encrypt("secret-token")
    assert enc != "secret-token" and v.decrypt(enc) == "secret-token"


def test_rate_limiter():
    rl = RateLimiter()
    assert all(rl.allow("k", 3, 60, now=i) for i in range(3))
    assert not rl.allow("k", 3, 60, now=3)
    assert rl.allow("k", 3, 60, now=100)


def test_audit_chain_detects_tampering(services):
    for i in range(5):
        services.audit.append("test", f"event{i}", {"i": i, "api_key": "sk-123"})
    assert services.audit.verify() == (True, None)
    assert "sk-123" not in json.dumps(services.audit.tail())  # secrets redacted
    with services.db.tx() as c:
        c.execute("UPDATE audit_log SET detail='{\"i\": 999}' WHERE seq=3")
    ok, bad = services.audit.verify()
    assert not ok and bad == 3


def test_audit_chain_detects_deleted_entry(services):
    for i in range(5):
        services.audit.append("test", f"event{i}")
    with services.db.tx() as c:
        c.execute("DELETE FROM audit_log WHERE seq=2")
    assert services.audit.verify()[0] is False


async def test_login_lockout_and_generic_errors(services, owner):
    with pytest.raises(AuthError):
        await services.users.authenticate("nobody", PASS)
    for _ in range(3):
        with pytest.raises(AuthError):
            await services.users.authenticate("ada", "wrong wrong wrong")
    with pytest.raises(AuthError):  # now locked: even the right passphrase fails
        await services.users.authenticate("ada", PASS)


def test_only_one_owner(services, owner):
    with pytest.raises(ValueError):
        services.users.create_user("eve", "Eve", "owner", PASS)


def test_sessions_expire_and_delete(services, owner):
    token, csrf = services.users.create_session(owner.id)
    user, got_csrf = services.users.get_session(token)
    assert user.id == owner.id and got_csrf == csrf
    with services.db.tx() as c:
        c.execute("UPDATE sessions SET expires_at=?", (time.time() - 1,))
    assert services.users.get_session(token) is None
    token2, _ = services.users.create_session(owner.id)
    services.users.delete_session(token2)
    assert services.users.get_session(token2) is None


def test_session_token_not_stored_in_plaintext(services, owner):
    token, _ = services.users.create_session(owner.id)
    with services.db.connect() as c:
        stored = [r["token_hash"] for r in c.execute("SELECT token_hash FROM sessions")]
    assert token not in stored


def test_memory_is_isolated_per_person(services, owner, family):
    m = services.memory
    m.add_fact(owner.id, "Ada likes jollof", "text", True)
    m.add_message(owner.id, "user", "private owner message")
    assert m.list_facts(family.id) == []
    assert m.recent_messages(family.id) == []
    fid = m.list_facts(owner.id)[0].id
    assert m.delete_fact(family.id, fid) is False  # cannot delete another person's fact
    assert len(m.list_facts(owner.id)) == 1


def test_untrusted_facts_excluded_from_prompt_facts(services, owner):
    services.memory.add_fact(owner.id, "trusted fact", "text", True)
    services.memory.add_fact(owner.id, "planted by web page", "text", False)
    assert [f.text for f in services.memory.list_facts(owner.id, trusted_only=True)] == ["trusted fact"]


def test_egress_allowlist():
    allowed = frozenset({"api.openai.com"})
    check_url("https://api.openai.com/v1/responses", allowed)
    for bad in ("https://evil.example.com/x", "https://api.openai.com.evil.com/x", "file:///etc/passwd", "ftp://api.openai.com"):
        with pytest.raises(EgressBlocked):
            check_url(bad, allowed)


def test_egress_direct_for_internal_bridge_when_proxy_configured():
    client = EgressClient(frozenset({"anime-bridge", "api.openai.com"}), proxy="http://proxy:8888")
    try:
        assert client._client_for("http://anime-bridge:8787/health") is client._direct
        assert client._client_for("https://api.openai.com/v1/responses") is client._client
    finally:
        asyncio.run(client.aclose())
