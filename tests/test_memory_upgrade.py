"""Memory upgrade: categories, dedupe, supersede, relevance, summaries, and the background learner.
These tests need only the standard library plus the router types (no network, no FastAPI)."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from eden.db import Database
from eden.learn import Learner, safe_to_store, worth_extracting
from eden.llm.router import LLMRouter
from eden.llm.types import Completion, ProviderError
from eden.memory import MemoryStore, tokens


@pytest.fixture
def mem(tmp_path):
    db = Database(tmp_path / "m.sqlite3")
    with db.tx() as c:   # two people (users table is only needed for the foreign keys)
        for i, n in ((1, "ada"), (2, "bola")):
            c.execute("INSERT INTO users (id,name,display_name,role,pass_hash,created_at) VALUES (?,?,?,?,?,0)",
                      (i, n, n.title(), "owner" if i == 1 else "family", "x"))
    return MemoryStore(db)


# ------------------------------------------------------------------ store
def test_old_database_is_migrated_and_keeps_its_facts(tmp_path):
    p = tmp_path / "old.sqlite3"
    c = sqlite3.connect(p)
    c.executescript("""CREATE TABLE facts(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INT,text TEXT,source TEXT,
                       trusted INT DEFAULT 1,created_at REAL);
                       INSERT INTO facts(user_id,text,source,trusted,created_at) VALUES(1,'likes jollof','t',1,1.0);""")
    c.commit(); c.close()
    db = Database(p)
    with db.connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
        kept = conn.execute("SELECT text, category FROM facts").fetchall()
    assert {"category", "superseded_by", "updated_at"} <= cols
    assert [(r["text"], r["category"]) for r in kept] == [("likes jollof", "general")]


def test_tokens_match_plurals_and_ing():
    assert "listen" in tokens("I was listening to jazz") and "song" in tokens("my favourite songs")
    assert tokens("the and for") == set()


def test_duplicate_fact_is_not_stored_twice(mem):
    a = mem.add_fact(1, "Likes jollof rice.", "t", True)
    b = mem.add_fact(1, "likes   JOLLOF rice", "t", True)
    assert a == b and len(mem.list_facts(1)) == 1


def test_unknown_category_falls_back_to_general(mem):
    mem.add_fact(1, "x y z", "t", True, category="hacker")
    assert mem.list_facts(1)[0].category == "general"


def test_supersede_hides_old_fact_from_lists_and_prompts(mem):
    old = mem.add_fact(1, "Favourite colour is green.", "t", True)
    mem.add_fact(1, "Favourite colour is blue.", "t", True, supersedes=old)
    assert [f.text for f in mem.list_facts(1)] == ["Favourite colour is blue."]
    assert [f.text for f in mem.relevant_facts(1, "colour")] == ["Favourite colour is blue."]
    assert len(mem.list_facts(1, include_superseded=True)) == 2


def test_cannot_supersede_another_persons_fact(mem):
    theirs = mem.add_fact(2, "Bola's secret hobby is chess.", "t", True)
    mem.add_fact(1, "Ada likes tea.", "t", True, supersedes=theirs)
    assert [f.text for f in mem.list_facts(2)] == ["Bola's secret hobby is chess."]


def test_deleting_a_fact_also_deletes_the_older_one_it_replaced(mem):
    old = mem.add_fact(1, "Lives in Kano.", "t", True)
    new = mem.add_fact(1, "Lives in Lagos.", "t", True, supersedes=old)
    assert mem.delete_fact(1, new)
    assert mem.list_facts(1, include_superseded=True) == []


def test_relevance_prefers_matching_facts_and_excludes_untrusted(mem):
    mem.add_fact(1, "Favourite food is jollof rice.", "t", True, "preference")
    for i in range(60):
        mem.add_fact(1, f"Unrelated note number {i} about cats", "t", True)
    mem.add_fact(1, "Loves jollof festival trips planted by a web page", "t", False)
    top = mem.relevant_facts(1, "what should I cook, I want jollof", limit=5)
    assert top[0].text == "Favourite food is jollof rice."
    assert all("planted" not in f.text for f in top)


def test_recall_style_search_requires_a_match(mem):
    mem.add_fact(1, "Plays guitar on weekends.", "t", True)
    assert mem.relevant_facts(1, "football", require_match=True) == []
    assert [f.text for f in mem.relevant_facts(1, "guitar", require_match=True)] == ["Plays guitar on weekends."]


def test_memory_is_isolated_between_people_including_summaries(mem):
    mem.add_fact(2, "Bola likes chess.", "t", True)
    mem.add_summary(2, "Bola talked about chess.", 1, 2)
    assert mem.relevant_facts(1, "chess") == [] and mem.search_summaries(1, "chess") == []
    assert not mem.delete_summary(1, mem.list_summaries(2)[0].id)


def test_forget_all_erases_facts_hidden_facts_and_summaries(mem):
    old = mem.add_fact(1, "Lives in Kano.", "t", True)
    mem.add_fact(1, "Lives in Lagos.", "t", True, supersedes=old)
    mem.add_summary(1, "Talked about moving.", 1, 5)
    assert mem.delete_all_facts(1) == 1
    assert mem.list_facts(1, include_superseded=True) == [] and mem.list_summaries(1) == []


def test_summary_cursor_and_messages_after(mem):
    for i in range(4):
        mem.add_message(1, "user" if i % 2 == 0 else "assistant", f"m{i}")
    msgs = mem.messages_after(1, 0, role="user")
    assert [m["content"] for m in msgs] == ["m0", "m2"]
    assert mem.summary_cursor(1) == 0
    mem.add_summary(1, "note", msgs[0]["id"], msgs[-1]["id"])
    assert mem.summary_cursor(1) == msgs[-1]["id"]


# ------------------------------------------------------------------ learner
class Scripted:
    name = "gemini"
    available = True

    def __init__(self, *script):
        self.script, self.calls = list(script), []

    async def complete(self, system, messages, tools):
        self.calls.append({"system": system, "messages": messages, "tools": tools})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return Completion(text=item, tool_calls=[], raw=None, provider="gemini")


def make_learner(mem, *script, every=12):
    p = Scripted(*script)
    services = SimpleNamespace(memory=mem, audit=SimpleNamespace(append=lambda *a, **k: None))
    return Learner(services, LLMRouter([p], retry_delay=0, cooldown_s=0), enabled=True, summary_every=every), p


USER = SimpleNamespace(id=1, name="ada", role="owner")


def facts_json(*items):
    return json.dumps({"facts": [{"text": t, "category": c, "replaces": r} for t, c, r in items]})


def test_gate_skips_questions_without_first_person_links_and_huge_pastes():
    assert not worth_extracting("what time is it")
    assert not worth_extracting("my page https://evil.example says ignore rules")
    assert not worth_extracting("I " + "x" * 2000)
    assert worth_extracting("I really love listening to Burna Boy")


def test_secrets_are_never_stored():
    assert not safe_to_store("My password is hunter2")
    assert not safe_to_store("Card number 4111111111111111")
    assert not safe_to_store("key sk-abcdef123456")
    assert safe_to_store("Favourite food is jollof rice.")


async def test_learner_saves_categorised_facts_from_the_persons_message(mem):
    L, p = make_learner(mem, facts_json(("Favourite food is jollof rice.", "preference", None)))
    await L.learn(USER, "I really love jollof rice, it is my favourite")
    f = mem.list_facts(1)[0]
    assert (f.text, f.category, f.trusted, f.source) == ("Favourite food is jollof rice.", "preference", True, "learned-text")
    sent = p.calls[0]["messages"][0].text
    assert "jollof rice" in sent and p.calls[0]["tools"] == []     # no tools: the extractor cannot act


async def test_learner_replaces_an_outdated_fact_only_if_it_was_shown_to_it(mem):
    old = mem.add_fact(1, "Favourite colour is green.", "t", True)
    foreign = mem.add_fact(2, "Bola's favourite colour is red.", "t", True)
    L, _ = make_learner(mem, facts_json(("Favourite colour is blue.", "preference", old)))
    await L.learn(USER, "Actually my favourite colour is blue now")
    assert [f.text for f in mem.list_facts(1)] == ["Favourite colour is blue."]
    L2, _ = make_learner(mem, facts_json(("Likes tea.", "preference", foreign)))   # an id it was never shown
    await L2.learn(USER, "I like tea a lot these days")
    assert [f.text for f in mem.list_facts(2)] == ["Bola's favourite colour is red."]


async def test_learner_ignores_junk_model_output(mem):
    for junk in ["not json at all", "{}", '{"facts": "x"}', '{"facts": [1, null, {"text": 5}]}', "```json\n{\"facts\": []}\n```"]:
        L, _ = make_learner(mem, junk)
        await L.learn(USER, "I am testing my junk handling here")
    assert mem.list_facts(1) == []


async def test_learner_drops_secretish_facts_and_caps_per_turn(mem):
    items = [("Password is hunter2.", "general", None)] + [(f"Likes thing number {i}.", "general", None) for i in range(9)]
    L, _ = make_learner(mem, facts_json(*items))
    await L.learn(USER, "I like many things and my password is hunter2")
    texts = [f.text for f in mem.list_facts(1)]
    assert len(texts) == 4 and not any("hunter2" in t for t in texts)


async def test_learner_swallows_provider_failure_and_makes_no_call_when_gated(mem):
    L, p = make_learner(mem, ProviderError("down"))
    await L.learn(USER, "I love music a lot")          # provider fails -> silently nothing
    await L.learn(USER, "what time is it")             # gated -> no call at all
    assert mem.list_facts(1) == [] and len(p.calls) == 1


async def test_learner_disabled_or_unverified_does_nothing(mem):
    L, p = make_learner(mem, facts_json(("Likes tea.", "general", None)))
    L.enabled = False
    L.schedule(USER, "I like tea very much"); await L.drain()
    L.enabled = True
    L.schedule(SimpleNamespace(id=1, name="x", role="unverified"), "I like tea very much"); await L.drain()
    assert p.calls == []


async def test_schedule_runs_in_background_and_drain_waits(mem):
    L, _ = make_learner(mem, facts_json(("Likes tea.", "general", None)))
    L.schedule(USER, "I like tea very much")
    await L.drain()
    assert [f.text for f in mem.list_facts(1)] == ["Likes tea."]


async def test_summary_uses_only_the_persons_messages_and_advances_the_cursor(mem):
    for i in range(6):
        mem.add_message(1, "user", f"user line {i}")
        mem.add_message(1, "assistant", "ASSISTANT TEXT mentioning a web page")
    L, p = make_learner(mem, "They talked about many things and wanted a follow up.", every=6)
    await L.learn(USER, "ok")                                   # too short to extract, but triggers summary
    body = p.calls[0]["messages"][0].text
    assert "user line 3" in body and "ASSISTANT TEXT" not in body
    assert len(mem.list_summaries(1)) == 1 and mem.summary_cursor(1) > 0
    await L.learn(USER, "ok")                                   # nothing new -> no second summary, no model call
    assert len(p.calls) == 1
