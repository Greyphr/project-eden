"""Memory upgrade wired into the agent, the gateway and the prompt (needs the full app dependencies)."""
import json

from eden.agent import ChatAgent
from eden.learn import Learner
from eden.llm.router import LLMRouter
from eden.llm.types import ProviderError
from tests.conftest import FakeProvider, call, text


def facts_json(*items):
    return json.dumps({"facts": [{"text": t, "category": c, "replaces": None} for t, c in items]})


# ------------------------------------------------------------------ recall tool
async def test_recall_returns_only_this_persons_matching_memories(gateway, services, owner, family):
    services.memory.add_fact(owner.id, "Plays guitar on weekends.", "t", True, "habit")
    services.memory.add_fact(owner.id, "Planted guitar fact from a web page.", "t", False)
    services.memory.add_fact(family.id, "Bola collects guitar picks.", "t", True)
    services.memory.add_summary(owner.id, "Talked about buying a new guitar.", 1, 2)
    r = await gateway.invoke(owner, "recall", {"query": "guitar"}, channel="text")
    assert r.status == "ok"
    assert [f["text"] for f in r.data["facts"]] == ["Plays guitar on weekends."]
    assert r.data["earlier_conversations"] == ["Talked about buying a new guitar."]
    other = await gateway.invoke(family, "recall", {"query": "guitar"}, channel="text")
    assert [f["text"] for f in other.data["facts"]] == ["Bola collects guitar picks."] and other.data["earlier_conversations"] == []


async def test_recall_works_by_voice_and_rejects_bad_args(gateway, owner):
    assert (await gateway.invoke(owner, "recall", {"query": "x"}, channel="voice")).status == "ok"
    assert (await gateway.invoke(owner, "recall", {}, channel="text")).status == "denied"
    assert (await gateway.invoke(owner, "recall", {"query": "x", "other": 1}, channel="text")).status == "denied"


async def test_unverified_voice_role_cannot_recall(gateway, services):
    from eden.users import User
    stranger = User(id=1, name="x!unverified", display_name="Unverified speaker", role="unverified")
    assert (await gateway.invoke(stranger, "recall", {"query": "x"}, channel="voice")).status == "denied"


async def test_remember_fact_stores_category(gateway, services, owner):
    await gateway.invoke(owner, "remember_fact", {"text": "Loves Burna Boy.", "category": "music"}, channel="text")
    assert services.memory.list_facts(owner.id)[0].category == "music"
    bad = await gateway.invoke(owner, "remember_fact", {"text": "x", "category": "hacker"}, channel="text")
    assert bad.status == "denied"


# ------------------------------------------------------------------ prompt
async def test_prompt_ranks_for_the_message_and_includes_notes_and_categories(services, registry, gateway, owner):
    services.memory.add_fact(owner.id, "Favourite food is jollof rice.", "t", True, "preference")
    for i in range(60):
        services.memory.add_fact(owner.id, f"Filler note {i} about cats", "t", True)
    services.memory.add_summary(owner.id, "Was planning a trip to Lagos.", 1, 9)
    g = FakeProvider("gemini", [text("gemini", "ok")])
    await ChatAgent(services, registry, gateway, LLMRouter([g])).handle(owner, "any jollof ideas for dinner?")
    system = g.calls[0]["system"]
    assert "- [preference] Favourite food is jollof rice." in system
    assert "Was planning a trip to Lagos." in system and "recall tool" in system


# ------------------------------------------------------------------ learner + agent
async def test_agent_learns_in_the_background_after_a_normal_reply(services, registry, gateway, owner):
    g = FakeProvider("gemini", [text("gemini", "Nice, noted."), text("gemini", facts_json(("Favourite food is jollof rice.", "preference")))])
    router = LLMRouter([g])
    learner = Learner(services, router, enabled=True)
    out = await ChatAgent(services, registry, gateway, router, learner=learner).handle(owner, "I really love jollof rice, it is my favourite")
    assert out["reply"] == "Nice, noted."
    await learner.drain()
    f = services.memory.list_facts(owner.id)[0]
    assert (f.text, f.category, f.trusted) == ("Favourite food is jollof rice.", "preference", True)


async def test_extractor_sees_only_the_persons_words_not_tool_output(services, registry, gateway, owner):
    g = FakeProvider("gemini", [call("gemini", "get_time", {}), text("gemini", "It is late."), text("gemini", facts_json())])
    router = LLMRouter([g])
    learner = Learner(services, router, enabled=True)
    await ChatAgent(services, registry, gateway, router, learner=learner).handle(owner, "I work late, what time is it")
    await learner.drain()
    extraction = g.calls[2]
    assert extraction["tools"] == [] and len(extraction["messages"]) == 1
    sent = extraction["messages"][0].text
    assert "I work late" in sent and "iso" not in sent and "It is late." not in sent


async def test_no_learning_when_the_ai_was_unreachable(services, registry, gateway, owner):
    g = FakeProvider("gemini", [ProviderError("down")])
    router = LLMRouter([g], retry_delay=0, cooldown_s=0)
    learner = Learner(services, router, enabled=True)
    await ChatAgent(services, registry, gateway, router, learner=learner).handle(owner, "I really love jollof rice a lot")
    await learner.drain()
    assert len(g.calls) == 1 and services.memory.list_facts(owner.id) == []


async def test_forget_all_also_erases_notes(gateway, services, owner):
    services.memory.add_fact(owner.id, "a", "t", True)
    services.memory.add_summary(owner.id, "note", 1, 2)
    r = await gateway.invoke(owner, "forget_all_facts", {}, channel="text")
    assert r.status == "approval_required"
    assert services.memory.list_summaries(owner.id)            # nothing happens until approved
    await gateway.approve(owner, r.approval_id, "correct horse battery")
    assert services.memory.list_facts(owner.id) == [] and services.memory.list_summaries(owner.id) == []
