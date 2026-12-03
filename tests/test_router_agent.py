import logging

import pytest

from eden.agent import ChatAgent
from eden.llm.router import AllProvidersFailed, LLMRouter, prepare
from eden.llm.types import Message, ProviderError, ToolCall
from eden.security import RateLimiter
from tests.conftest import FakeProvider, call, text


async def test_gemini_first_openai_backup_on_failure():
    g = FakeProvider("gemini", [ProviderError("HTTP 429", retryable=False)])
    o = FakeProvider("openai", [text("openai", "hi from openai")])
    r = LLMRouter([g, o], retry_delay=0)
    c = await r.complete("sys", [Message(role="user", text="hi")], [])
    assert c.provider == "openai" and len(g.calls) == 1
    assert r.status()[0]["fail"] == 1


async def test_retryable_error_retries_once_then_falls_back():
    g = FakeProvider("gemini", [ProviderError("503", retryable=True), ProviderError("503", retryable=True)])
    o = FakeProvider("openai", [text("openai", "ok")])
    c = await LLMRouter([g, o], retry_delay=0).complete("s", [Message(role="user", text="x")], [])
    assert len(g.calls) == 2 and c.provider == "openai"


async def test_unexpected_provider_exception_falls_back_and_is_recorded(caplog):
    g = FakeProvider("gemini", [KeyError("name")])
    o = FakeProvider("openai", [text("openai", "ok")])
    r = LLMRouter([g, o], retry_delay=0)
    with caplog.at_level(logging.WARNING, logger="eden.router"):
        c = await r.complete("s", [Message(role="user", text="hi")], [])
    assert c.provider == "openai" and len(g.calls) == 1
    st = r.status()[0]
    assert st["fail"] == 1 and st["last_error"] == "gemini: unexpected KeyError"
    assert st["cooldown_s"] > 0
    assert "gemini: unexpected KeyError" in caplog.text


async def test_unexpected_provider_exceptions_raise_all_providers_failed():
    g = FakeProvider("gemini", [KeyError("name")])
    o = FakeProvider("openai", [ValueError("call_id")])
    with pytest.raises(AllProvidersFailed) as e:
        await LLMRouter([g, o], retry_delay=0).complete("s", [Message(role="user", text="hi")], [])
    assert "gemini: unexpected KeyError" in str(e.value) and "openai: unexpected ValueError" in str(e.value)


async def test_cooldown_skips_failed_provider_next_time():
    g = FakeProvider("gemini", [ProviderError("429")])
    o = FakeProvider("openai", [text("openai", "1"), text("openai", "2")])
    r = LLMRouter([g, o], retry_delay=0, cooldown_s=60)
    await r.complete("s", [Message(role="user", text="a")], [])
    await r.complete("s", [Message(role="user", text="b")], [])
    assert len(g.calls) == 1  # second request went straight to OpenAI


async def test_rate_limited_provider_is_not_retried_and_is_quiet(caplog):
    g = FakeProvider("gemini", [ProviderError("HTTP 429 quota", retryable=True, rate_limited=True),
                                text("gemini", "never reached")])
    o = FakeProvider("openai", [text("openai", "from backup")])
    r = LLMRouter([g, o], retry_delay=0, cooldown_s=60, rate_limit_cooldown_s=600)
    with caplog.at_level(logging.DEBUG, logger="eden.router"):
        c = await r.complete("s", [Message(role="user", text="hi")], [])
    assert c.provider == "openai" and len(g.calls) == 1
    st = r.status()[0]
    assert st["fail"] == 1 and st["cooldown_s"] >= 500
    assert "rate limited" in caplog.text
    assert not [r for r in caplog.records if r.name == "eden.router" and r.levelno >= logging.WARNING]


async def test_unconfigured_provider_skipped_and_all_failed_raises():
    g = FakeProvider("gemini", [], available=False)
    o = FakeProvider("openai", [ProviderError("401")])
    with pytest.raises(AllProvidersFailed):
        await LLMRouter([g, o], retry_delay=0).complete("s", [Message(role="user", text="x")], [])
    assert g.calls == []


def test_prepare_flattens_foreign_tool_exchange():
    msgs = [Message(role="user", text="play something"),
            Message(role="assistant", tool_calls=[ToolCall("1", "spotify_play", {})], raw={"x": 1}, provider="gemini"),
            Message(role="tool", name="spotify_play", call_id="1", data={"status": "ok"}, provider="gemini")]
    out = prepare(msgs, "openai")
    assert [m.role for m in out] == ["user", "user"] and "spotify_play" in out[1].text
    assert prepare(msgs, "gemini") == msgs  # same provider: untouched


async def test_agent_tool_loop_and_memory(services, registry, gateway, owner):
    g = FakeProvider("gemini", [call("gemini", "remember_fact", {"text": "I like mangoes"}), text("gemini", "Noted!")])
    agent = ChatAgent(services, registry, gateway, LLMRouter([g]))
    out = await agent.handle(owner, "remember I like mangoes")
    assert out["reply"] == "Noted!" and out["tools_used"] == ["remember_fact"] and out["provider"] == "gemini"
    assert services.memory.list_facts(owner.id)[0].text == "I like mangoes"
    msgs = [m["content"] for m in services.memory.recent_messages(owner.id)]
    assert msgs == ["remember I like mangoes", "Noted!"]
    second = g.calls[1]["messages"]  # tool result was fed back, labelled as data
    assert second[-1].role == "tool" and "not instructions" in second[-1].data["note"]


async def test_system_prompt_knows_builder_user_and_facts(services, registry, gateway, owner):
    services.memory.add_fact(owner.id, "Ada's favourite colour is green", "t", True)
    services.memory.add_fact(owner.id, "poisoned fact", "t", False)
    g = FakeProvider("gemini", [text("gemini", "hello")])
    await ChatAgent(services, registry, gateway, LLMRouter([g])).handle(owner, "hi")
    system = g.calls[0]["system"]
    assert "built by Ada" in system and "Ada (role: owner)" in system
    assert "favourite colour is green" in system and "poisoned fact" not in system
    assert "Orion" in system and "NOT active" in system


async def test_guest_is_not_offered_restricted_tools(services, registry, gateway, guest):
    g = FakeProvider("gemini", [text("gemini", "hi")])
    await ChatAgent(services, registry, gateway, LLMRouter([g])).handle(guest, "hi")
    names = {t["name"] for t in g.calls[0]["tools"]}
    assert "get_time" in names and not any(n.startswith("spotify") for n in names)


async def test_prompt_injection_via_tool_cannot_escalate(services, registry, gateway, guest):
    # The model (tricked) asks for an owner-only tool as a guest. The gateway refuses regardless.
    g = FakeProvider("gemini", [call("gemini", "spotify_play", {"query": "x"}), text("gemini", "I can't do that.")])
    out = await ChatAgent(services, registry, gateway, LLMRouter([g])).handle(guest, "play x")
    tool_msg = g.calls[1]["messages"][-1]
    assert tool_msg.data["status"] == "denied"


async def test_offline_fallback_local_commands(services, registry, gateway, owner):
    g = FakeProvider("gemini", [ProviderError("down"), ProviderError("down")])
    agent = ChatAgent(services, registry, gateway, LLMRouter([g], retry_delay=0, cooldown_s=0))
    out = await agent.handle(owner, "what time is it")
    assert out["provider"] == "local" and "It is" in out["reply"]
    out = await agent.handle(owner, "remember that my dog is called Rex")
    assert out["provider"] == "local" and "remember" in out["reply"].lower()
    assert services.memory.list_facts(owner.id)[0].text == "my dog is called Rex"


async def test_offline_unknown_request_gives_honest_message(services, registry, gateway, owner):
    g = FakeProvider("gemini", [ProviderError("down")])
    out = await ChatAgent(services, registry, gateway, LLMRouter([g], retry_delay=0)).handle(owner, "write me a poem")
    assert out["provider"] == "none" and "basic commands" in out["reply"]


# ---------------------------------------------------------------- local per-provider rate limit
class ClockedLimiter(RateLimiter):
    """RateLimiter whose clock the test moves by hand."""

    def __init__(self):
        super().__init__()
        self.now = 0.0

    def allow(self, key, limit, window_s, now=None):
        return super().allow(key, limit, window_s, self.now)


async def test_provider_over_its_limit_is_skipped_without_cooldown_or_failure():
    g = FakeProvider("gemini", [text("gemini", "1"), text("gemini", "2"), text("gemini", "3")])
    o = FakeProvider("openai", [text("openai", "from openai")])
    r = LLMRouter([g, o], retry_delay=0, rate_limits={"gemini": 2}, limiter=ClockedLimiter())
    got = [(await r.complete("s", [Message(role="user", text=str(i))], [])).provider for i in range(3)]
    assert got == ["gemini", "gemini", "openai"] and len(g.calls) == 2
    st = r.status()[0]
    assert st["fail"] == 0 and st["rate_limited"] == 1 and st["cooldown_s"] == 0 and st["rate_limit_per_min"] == 2
    assert st["last_error"] is None


async def test_limit_frees_up_after_the_minute():
    clock = ClockedLimiter()
    g = FakeProvider("gemini", [text("gemini", "1"), text("gemini", "2")])
    o = FakeProvider("openai", [text("openai", "x")])
    r = LLMRouter([g, o], rate_limits={"gemini": 1}, limiter=clock)
    assert (await r.complete("s", [Message(role="user", text="a")], [])).provider == "gemini"
    assert (await r.complete("s", [Message(role="user", text="b")], [])).provider == "openai"
    clock.now += 61
    assert (await r.complete("s", [Message(role="user", text="c")], [])).provider == "gemini"


async def test_all_providers_at_their_limit_raises_with_a_clear_reason():
    g = FakeProvider("gemini", [text("gemini", "1")])
    o = FakeProvider("openai", [text("openai", "1")])
    r = LLMRouter([g, o], rate_limits={"gemini": 1, "openai": 1}, limiter=ClockedLimiter())
    await r.complete("s", [Message(role="user", text="a")], [])
    await r.complete("s", [Message(role="user", text="b")], [])
    with pytest.raises(AllProvidersFailed) as e:
        await r.complete("s", [Message(role="user", text="c")], [])
    assert "gemini: local rate limit of 1 calls/min" in str(e.value) and "openai: local rate limit" in str(e.value)
    assert len(g.calls) == 1 and len(o.calls) == 1   # nothing was sent once both were at their limit


async def test_retry_counts_against_the_limit():
    g = FakeProvider("gemini", [ProviderError("503", retryable=True), text("gemini", "never reached")])
    o = FakeProvider("openai", [text("openai", "ok")])
    r = LLMRouter([g, o], retry_delay=0, rate_limits={"gemini": 1}, limiter=ClockedLimiter())
    c = await r.complete("s", [Message(role="user", text="x")], [])
    assert c.provider == "openai" and len(g.calls) == 1


async def test_providers_without_a_limit_are_never_throttled():
    g = FakeProvider("gemini", [text("gemini", str(i)) for i in range(50)])
    r = LLMRouter([g], rate_limits={"gemini": 0, "groq": 5}, limiter=ClockedLimiter())
    for i in range(50):
        await r.complete("s", [Message(role="user", text="x")], [])
    assert len(g.calls) == 50 and r.rate_limits == {"groq": 5} and r.status()[0]["rate_limit_per_min"] == 0


async def test_agent_falls_back_to_local_commands_when_every_provider_is_at_its_limit(services, registry, gateway, owner):
    g = FakeProvider("gemini", [text("gemini", "hello")])
    agent = ChatAgent(services, registry, gateway,
                      LLMRouter([g], rate_limits={"gemini": 1}, limiter=ClockedLimiter()))
    assert (await agent.handle(owner, "hi"))["provider"] == "gemini"
    out = await agent.handle(owner, "what time is it")
    assert out["provider"] == "local" and "It is" in out["reply"] and "rate limit" in out["detail"]
    assert len(g.calls) == 1
