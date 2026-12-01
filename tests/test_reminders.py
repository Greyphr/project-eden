import pytest

from eden.agent import ChatAgent
from eden.llm.router import LLMRouter
from eden.local_intents import match_intent
from eden.reminders import extract_reminder
from tests.conftest import FakeProvider, text


@pytest.mark.parametrize("sentence,expected", [
    ("remind me to call the plumber", "call the plumber"),
    ("please remember to buy milk tomorrow", "buy milk tomorrow"),
    ("I need to remember to send the form later", "send the form later"),
    ("don't forget to take the bins out tonight", "take the bins out tonight"),
    ("set a reminder to water the plants on Monday", "water the plants on Monday"),
    ("I have to call mum at 5pm", "call mum at 5pm"),
    ("remind me that I left the keys inside", "I left the keys inside"),
])
def test_extract_reminder(sentence, expected):
    assert extract_reminder(sentence) == expected


@pytest.mark.parametrize("sentence", [
    "remember that I like jollof",
    "what time is it",
    "I need to know what time the shop opens",
    "the plumber called yesterday",
])
def test_ordinary_sentences_do_not_make_reminders(sentence):
    assert extract_reminder(sentence) is None


def test_reminder_local_intents():
    assert match_intent("remind me to call the plumber") == ("add_reminder", {"text": "call the plumber"})
    assert match_intent("remember to buy milk") == ("add_reminder", {"text": "buy milk"})
    assert match_intent("remember that I like jollof") == ("remember_fact", {"text": "I like jollof"})


async def test_reminder_tools_add_dedupe_list_and_complete(gateway, owner):
    first = await gateway.invoke(owner, "add_reminder", {"text": "call the plumber"}, channel="text")
    assert first.status == "ok" and first.data["created"] is True
    again = await gateway.invoke(owner, "add_reminder", {"text": "CALL THE PLUMBER"}, channel="text")
    assert again.status == "ok" and again.data["created"] is False
    listed = await gateway.invoke(owner, "list_reminders", {}, channel="text")
    assert [r["text"] for r in listed.data["reminders"]] == ["call the plumber"]
    done = await gateway.invoke(owner, "complete_reminder", {"reminder_id": first.data["reminder"]["id"]},
                                channel="text")
    assert done.status == "ok"
    assert (await gateway.invoke(owner, "list_reminders", {}, channel="text")).data["reminders"] == []


async def test_agent_adds_reminder_before_answering_and_shows_it_in_prompt(services, registry, gateway, owner):
    g = FakeProvider("gemini", [text("gemini", "Okay, I will remind you.")])
    out = await ChatAgent(services, registry, gateway, LLMRouter([g])).handle(
        owner, "I need to remember to call the plumber later")
    assert out["provider"] == "gemini"
    assert [t["text"] for t in services.todos.list(owner.id)] == ["call the plumber later"]
    system = g.calls[0]["system"]
    assert "REMINDERS" in system and "call the plumber later" in system


async def test_done_reminders_stay_out_of_the_prompt(services, registry, gateway, owner):
    todo = services.todos.add(owner.id, "buy milk")
    services.todos.set_done(owner.id, todo["id"], True)
    g = FakeProvider("gemini", [text("gemini", "Hello.")])
    await ChatAgent(services, registry, gateway, LLMRouter([g])).handle(owner, "hi")
    assert "buy milk" not in g.calls[0]["system"]


async def test_offline_reminder_survives_provider_outage(services, registry, gateway, owner):
    from eden.llm.types import ProviderError
    g = FakeProvider("gemini", [ProviderError("down"), ProviderError("down")])
    out = await ChatAgent(services, registry, gateway, LLMRouter([g], retry_delay=0, cooldown_s=0)).handle(
        owner, "I have to call mum at 5pm")
    assert out["provider"] == "local" and "call mum at 5pm" in out["reply"]
    assert [t["text"] for t in services.todos.list(owner.id)] == ["call mum at 5pm"]
