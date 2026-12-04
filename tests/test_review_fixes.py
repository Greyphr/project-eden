"""Regression tests for the code-review fixes. Each one fails on the code as it was before the fix.
Sections that need only the standard library run anywhere; the web and agent ones need the full app dependencies."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from eden.audit import AuditLog
from eden.db import Database
from eden.learn import Learner
from eden.llm.router import LLMRouter
from eden.llm.types import Message, ProviderError
from eden.local_intents import match_intent
from eden.memory import MAX_UNTRUSTED_FACTS, MemoryStore, tokens
from eden.security import RateLimiter
from eden.users import AuthError, UserStore
from tests.conftest import FakeProvider, text
from tests.test_memory_upgrade import Scripted, USER


@pytest.fixture
def mem(tmp_path):
    db = Database(tmp_path / "m.sqlite3")
    with db.tx() as c:
        c.execute("INSERT INTO users (id,name,display_name,role,pass_hash,created_at) VALUES (1,'ada','Ada','owner','x',0)")
    return MemoryStore(db)


# ---------------------------------------------------------------- memory
def test_deleting_a_fact_removes_the_whole_replacement_chain(mem):
    a = mem.add_fact(1, "Favourite food is rice.", "t", True)
    b = mem.add_fact(1, "Favourite food is beans.", "t", True, supersedes=a)
    c = mem.add_fact(1, "Favourite food is yam.", "t", True, supersedes=b)
    assert mem.delete_fact(1, c)
    assert mem.list_facts(1, include_superseded=True) == []     # nothing hidden is left behind


def test_delete_fact_only_touches_that_persons_chain(mem):
    with mem.db.tx() as c:
        c.execute("INSERT INTO users (id,name,display_name,role,pass_hash,created_at) VALUES (2,'bola','Bola','family','x',0)")
    mine = mem.add_fact(1, "Likes tea.", "t", True)
    theirs = mem.add_fact(2, "Likes coffee.", "t", True)
    assert not mem.delete_fact(2, mine) and not mem.delete_fact(1, 99999)
    assert [f.id for f in mem.list_facts(2)] == [theirs] and [f.id for f in mem.list_facts(1)] == [mine]


def test_facts_in_other_scripts_are_not_treated_as_duplicates(mem):
    first = mem.add_fact(1, "أحب الشاي", "t", True)
    second = mem.add_fact(1, "أسكن في كانو", "t", True)
    assert first != second and len(mem.list_facts(1)) == 2
    assert mem.add_fact(1, "أحب الشاي", "t", True) == first      # a real repeat is still caught


def test_hausa_and_yoruba_letters_stay_in_one_word():
    t = tokens("Mahaɗi yana son ƙwallon ƙafa, Ọlá likes ẹ̀bà")
    assert {"mahaɗi", "ƙwallon", "ƙafa"} <= t and not ({"maha", "wallon"} & t)


def test_unverified_facts_have_their_own_cap(mem):
    for i in range(MAX_UNTRUSTED_FACTS):
        mem.add_fact(1, f"junk number {i}", "t", False)
    with pytest.raises(ValueError):
        mem.add_fact(1, "one more junk", "t", False)
    assert mem.add_fact(1, "A real fact the person told me.", "t", True)    # real facts are not blocked


# ---------------------------------------------------------------- audit
def test_deleting_the_newest_audit_entries_is_detected(tmp_path):
    db = Database(tmp_path / "a.sqlite3")
    log = AuditLog(db)
    for i in range(5):
        log.append("user:x", "tool.ok", {"i": i})
    assert log.verify() == (True, None)
    with db.tx() as c:
        c.execute("DELETE FROM audit_log WHERE seq >= 4")
    ok, bad = log.verify()
    assert not ok and bad == 5


def test_audit_anchor_never_moves_backwards_and_a_missing_anchor_is_fine(tmp_path):
    db = Database(tmp_path / "a.sqlite3")
    log = AuditLog(db)
    log.append("a", "x"); log.append("a", "y")
    log._write_anchor(1, "stale")                                  # an older write must be ignored
    assert log.verify() == (True, None)
    log.anchor_path.unlink()
    assert log.verify() == (True, None)


# ---------------------------------------------------------------- rate limiter
def test_rate_limiter_forgets_expired_keys():
    r = RateLimiter()
    for i in range(1000):
        r.allow(f"login-name:attacker{i}", 10, 60, now=1000.0)
    for _ in range(500):
        r.allow("x", 10**9, 60, now=5000.0)                        # long after every earlier key expired
    assert len(r._hits) < 20


# ---------------------------------------------------------------- router
async def test_a_blocked_prompt_does_not_bench_a_healthy_provider():
    g = FakeProvider("gemini", [ProviderError("no candidates (blocked)", cooldown=False), text("gemini", "fine")])
    o = FakeProvider("openai", [text("openai", "from backup")])
    r = LLMRouter([g, o], retry_delay=0, cooldown_s=60)
    assert (await r.complete("s", [Message(role="user", text="a")], [])).provider == "openai"
    assert (await r.complete("s", [Message(role="user", text="b")], [])).provider == "gemini"   # not skipped for 60 s


async def test_a_real_outage_still_triggers_the_cooldown():
    g = FakeProvider("gemini", [ProviderError("HTTP 503")])
    o = FakeProvider("openai", [text("openai", "1"), text("openai", "2")])
    r = LLMRouter([g, o], retry_delay=0, cooldown_s=60)
    await r.complete("s", [Message(role="user", text="a")], [])
    await r.complete("s", [Message(role="user", text="b")], [])
    assert len(g.calls) == 1


# ---------------------------------------------------------------- learner
async def test_a_refused_summary_is_not_retried_on_every_message(mem):
    for i in range(6):
        mem.add_message(1, "user", f"message number {i} about my day")
    L, p = make_learner_with(mem, "Talked about the token for the wifi router.", "Another note with a secret token.")
    for _ in range(4):
        await L.learn(USER, "what time is it")                      # gated for facts, so only summarising is tried
    assert len(p.calls) == 1                                        # refused once, then it waits for a fresh batch
    for i in range(6):
        mem.add_message(1, "user", f"newer message {i}")
    await L.learn(USER, "what time is it")
    assert len(p.calls) == 2


def make_learner_with(mem, *script):
    p = Scripted(*script)
    services = SimpleNamespace(memory=mem, audit=SimpleNamespace(append=lambda *a, **k: None))
    return Learner(services, LLMRouter([p], retry_delay=0, cooldown_s=0), enabled=True, summary_every=6), p


# ---------------------------------------------------------------- offline commands
@pytest.mark.parametrize("sentence", ["stop being so slow", "I hate this weather", "next time remind me to call Bola",
                                      "what time does the shop open", "continue with the story please", "skip the intro"])
def test_ordinary_sentences_do_not_trigger_commands(sentence):
    assert match_intent(sentence) is None


@pytest.mark.parametrize("sentence,tool", [("what's the time?", "get_time"), ("What time is it", "get_time"), ("time", "get_time"),
                                           ("how's the weather", "get_weather"), ("weather", "get_weather"),
                                           ("pause", "spotify_pause"), ("Stop the music.", "spotify_pause"),
                                           ("resume", "spotify_resume"), ("skip", "spotify_next"), ("next song", "spotify_next"),
                                           ("go back", "spotify_previous"), ("play Burna Boy on spotify", "spotify_play"),
                                           ("remember that I like jollof", "remember_fact")])
def test_real_commands_still_work(sentence, tool):
    assert match_intent(sentence)[0] == tool


# ---------------------------------------------------------------- login
PASS = "correct horse battery"


async def test_login_check_does_not_hold_the_database_write_lock(tmp_path, monkeypatch):
    """The slow password hash must run outside the write transaction. If it does not, the write below blocks for the
    10 s database timeout and raises 'database is locked' instead of the expected AuthError."""
    db = Database(tmp_path / "u.sqlite3")
    users = UserStore(db, max_failed=3)
    users.create_user("ada", "Ada", "owner", PASS)

    async def hash_check_that_also_writes(stored, passphrase):
        with db.tx() as c:
            c.execute("UPDATE users SET display_name=display_name")
        return False

    monkeypatch.setattr("eden.security.verify_passphrase", hash_check_that_also_writes)
    with pytest.raises(AuthError):
        await users.authenticate("ada", "wrong wrong wrong")


async def test_lockout_still_works_and_a_correct_passphrase_is_refused_while_locked(tmp_path):
    users = UserStore(Database(tmp_path / "u.sqlite3"), max_failed=3)
    users.create_user("ada", "Ada", "owner", PASS)
    for _ in range(3):
        with pytest.raises(AuthError):
            await users.authenticate("ada", "wrong wrong wrong")
    with pytest.raises(AuthError):
        await users.authenticate("ada", PASS)                             # locked
    assert users.set_passphrase("ada", "a brand new passphrase")    # the CLI reset clears the lock
    assert (await users.authenticate("ada", "a brand new passphrase")).name == "ada"


async def test_failed_logins_below_the_limit_are_counted_and_reset_by_success(tmp_path):
    users = UserStore(Database(tmp_path / "u.sqlite3"), max_failed=3)
    users.create_user("ada", "Ada", "owner", PASS)
    for _ in range(2):
        with pytest.raises(AuthError):
            await users.authenticate("ada", "wrong wrong wrong")
    assert (await users.authenticate("ada", PASS)).name == "ada"
    for _ in range(2):                                               # the counter was reset, so two more still do not lock
        with pytest.raises(AuthError):
            await users.authenticate("ada", "wrong wrong wrong")
    assert (await users.authenticate("ada", PASS)).name == "ada"


def test_set_passphrase_for_an_unknown_name_reports_failure(tmp_path):
    users = UserStore(Database(tmp_path / "u.sqlite3"))
    assert users.set_passphrase("nobody", "some long passphrase") is False
