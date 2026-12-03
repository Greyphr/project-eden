import json

import httpx
import pytest

from eden.config import Settings
from eden.egress import EgressClient
from eden.llm.gemini import GeminiProvider, to_contents
from eden.llm.openai_provider import OpenAIProvider, to_input
from eden.llm.types import Message, ProviderError, ToolCall
from eden.tools.base import ToolRegistry


def client(handler, settings):
    return EgressClient(settings.allowed_hosts, transport=httpx.MockTransport(handler))


TOOLS = [{"name": "get_time", "description": "time"},
         {"name": "spotify_volume", "description": "vol", "parameters": {"type": "object", "properties": {"percent": {"type": "integer"}}}}]


async def test_gemini_request_and_parse(settings):
    seen = {}

    def handler(req: httpx.Request):
        seen["url"], seen["key"], seen["body"] = str(req.url), req.headers["x-goog-api-key"], json.loads(req.content)
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "get_time", "args": {}}, "thoughtSignature": "sig123"}]}}],
            "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3}})

    p = GeminiProvider(settings, client(handler, settings))
    c = await p.complete("be nice", [Message(role="user", text="time?")], TOOLS)
    assert seen["url"].endswith(f"/models/{settings.gemini_model}:generateContent") and seen["key"] == "g"
    assert seen["body"]["systemInstruction"]["parts"][0]["text"] == "be nice"
    assert seen["body"]["tools"][0]["functionDeclarations"] == TOOLS
    assert c.tool_calls[0].name == "get_time" and c.input_tokens == 7
    assert c.raw["parts"][0]["thoughtSignature"] == "sig123"          # kept for replay
    contents = to_contents([Message(role="user", text="q"), Message(role="assistant", raw=c.raw, provider="gemini"),
                            Message(role="tool", name="get_time", data={"status": "ok"}, provider="gemini")])
    assert contents[1]["parts"][0]["thoughtSignature"] == "sig123"
    assert contents[2]["parts"][0]["functionResponse"]["name"] == "get_time"


async def test_gemini_errors_are_classified(settings):
    for status, retryable, limited in ((429, True, True), (503, True, False), (400, False, False), (403, False, False)):
        p = GeminiProvider(settings, client(lambda r, s=status: httpx.Response(s, text="secret body"), settings))
        with pytest.raises(ProviderError) as e:
            await p.complete("s", [Message(role="user", text="x")], [])
        assert e.value.retryable is retryable and e.value.rate_limited is limited and "secret body" not in str(e.value)


async def test_gemini_blocked_response_raises(settings):
    p = GeminiProvider(settings, client(lambda r: httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}), settings))
    with pytest.raises(ProviderError):
        await p.complete("s", [Message(role="user", text="x")], [])


async def test_openai_request_and_parse(settings):
    seen = {}

    def handler(req: httpx.Request):
        seen["url"], seen["auth"], seen["body"] = str(req.url), req.headers["authorization"], json.loads(req.content)
        return httpx.Response(200, json={"output": [
            {"type": "function_call", "call_id": "call_1", "name": "spotify_volume", "arguments": "{\"percent\": 30}"}],
            "usage": {"input_tokens": 11, "output_tokens": 4}})

    p = OpenAIProvider(settings, client(handler, settings))
    c = await p.complete("sys", [Message(role="user", text="quieter")], TOOLS)
    b = seen["body"]
    assert seen["url"] == "https://api.openai.com/v1/responses" and seen["auth"] == "Bearer o"
    assert b["store"] is False and b["instructions"] == "sys" and b["include"] == ["reasoning.encrypted_content"]
    assert b["tools"][0] == {"type": "function", "name": "get_time", "description": "time", "parameters": {"type": "object", "properties": {}}}
    assert c.tool_calls == [ToolCall("call_1", "spotify_volume", {"percent": 30})] and c.output_tokens == 4
    items = to_input([Message(role="user", text="q"), Message(role="assistant", raw=c.raw, provider="openai"),
                      Message(role="tool", call_id="call_1", data={"status": "ok"}, provider="openai")])
    assert items[-1]["type"] == "function_call_output" and items[-1]["call_id"] == "call_1"


async def test_openai_text_reply(settings):
    p = OpenAIProvider(settings, client(lambda r: httpx.Response(200, json={"output": [
        {"type": "reasoning", "summary": []}, {"type": "message", "content": [{"type": "output_text", "text": "Hello!"}]}]}), settings))
    c = await p.complete("s", [Message(role="user", text="hi")], [])
    assert c.text == "Hello!" and c.tool_calls == []


def test_tool_declarations_are_clean_and_role_filtered(registry):
    guest = {d["name"] for d in registry.declarations("guest")}
    owner = {d["name"] for d in registry.declarations("owner")}
    assert "spotify_play" in owner and "spotify_play" not in guest
    play = next(d for d in registry.declarations("owner") if d["name"] == "spotify_play")
    blob = json.dumps(play)
    assert "title" not in blob and "additionalProperties" not in blob and '"default"' not in blob
    assert "parameters" not in next(d for d in registry.declarations("owner") if d["name"] == "get_time")
    low = {d["name"] for d in registry.declarations("owner", max_risk=1)}
    assert "forget_all_facts" not in low


async def test_spotify_pkce_login_and_play(services, owner, monkeypatch):
    from dataclasses import replace
    from eden.tools import spotify as sp
    s = services
    object.__setattr__(s.settings, "spotify_client_id", "cid")  # frozen dataclass: tests only
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.host == "accounts.spotify.com":
            return httpx.Response(200, json={"access_token": "ACCESS-TOKEN-example-123", "refresh_token": "REFRESH-TOKEN-example-456", "expires_in": 3600})
        if req.url.path == "/v1/search":
            return httpx.Response(200, json={"tracks": {"items": [{"name": "Song", "uri": "spotify:track:1", "artists": [{"name": "Band"}]}]}})
        if req.url.path == "/v1/me/player/play":
            return httpx.Response(404 if req.headers.get("x-test") else 204)
        return httpx.Response(204)

    s.http = EgressClient(s.settings.allowed_hosts, transport=httpx.MockTransport(handler))
    s.spotify = sp.SpotifyService(s)
    url = s.spotify.begin_login(owner.id)
    assert "code_challenge_method=S256" in url and "127.0.0.1" in url and "state=" in url
    state = url.split("state=")[1].split("&")[0]
    assert await s.spotify.finish_login("thecode", state) == owner.id
    with pytest.raises(ValueError):
        await s.spotify.finish_login("again", state)        # state is single use
    with s.db.connect() as c:                                 # token is encrypted at rest
        stored = c.execute("SELECT value_enc FROM vault").fetchone()[0]
    assert "ACCESS-TOKEN" not in stored and "REFRESH-TOKEN" not in stored
    assert "ACCESS-TOKEN-example-123" in s.vault.decrypt(stored)
    from eden.tools.base import ToolContext
    ctx = ToolContext(owner, s, "text")
    out = await sp.spotify_play(ctx, sp.PlayArgs(query="song"))
    assert out == {"playing": "Song", "by": "Band"}


async def test_provider_errors_carry_the_apis_message_but_never_the_key(settings):
    body = {"error": {"message": "models/gemini-3.8-flash is not found for API version v1beta. key=g"}}
    p = GeminiProvider(settings, client(lambda r: httpx.Response(404, json=body), settings))
    with pytest.raises(ProviderError) as e:
        await p.complete("s", [Message(role="user", text="x")], [])
    assert "not found for API version" in str(e.value) and "HTTP 404" in str(e.value) and "key=g" not in str(e.value)


def test_tool_schemas_sent_to_models_are_minimal(registry):
    allowed = {"type", "description", "properties", "required", "enum", "items"}

    def keys(node, found):
        if isinstance(node, dict):
            for k, v in node.items():
                if k != "properties" or not isinstance(v, dict):
                    found.add(k)
                else:
                    for sub in v.values():
                        keys(sub, found)
                if k != "properties":
                    keys(v, found)
        elif isinstance(node, list):
            for v in node:
                keys(v, found)
        return found
    for d in registry.declarations("owner"):
        assert keys(d.get("parameters", {}), set()) <= allowed, d["name"]


def test_scrub_removes_masked_key_fragments():
    from eden.llm.types import scrub
    msg = "Incorrect API key provided: gsk_Y70D********************************************feiv. See docs."
    assert scrub(msg) == "Incorrect API key provided: [key]. See docs."
    assert scrub("bad key sk-proj-abcdefghijkl1234 and AIzaSyABCDEFGHIJ", "") == "bad key [key] and [key]"
    full = "abcd1234efgh5678ijkl9012"
    assert full not in scrub(f"key {full} and masked abcd1234****9012", full) and "abcd1234" not in scrub("x abcd1234****9012", full)


async def test_timeout_fails_over_instead_of_retrying(settings):
    def slow(req):
        raise httpx.ReadTimeout("slow")
    p = GeminiProvider(settings, client(slow, settings))
    with pytest.raises(ProviderError) as e:
        await p.complete("s", [Message(role="user", text="x")], [])
    assert e.value.retryable is False and "overloaded" in str(e.value)


async def test_backup_gemini_model_uses_its_own_model_and_name(settings):
    seen = []
    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": "hi"}]}}]})
    p = GeminiProvider(settings, client(handler, settings), "gemini-lite-x", "gemini-backup")
    c = await p.complete("s", [Message(role="user", text="x")], [])
    assert seen[0].endswith("/models/gemini-lite-x:generateContent") and c.provider == "gemini-backup" and p.name == "gemini-backup"


async def test_groq_request_parse_and_replay(settings):
    from dataclasses import replace
    from eden.llm.openai_compat import make_groq, to_messages
    s = replace(settings, groq_api_key="gsk_testkey1234")
    seen = {}

    def handler(req: httpx.Request):
        seen["url"], seen["auth"], seen["body"] = str(req.url), req.headers["authorization"], json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": None, "reasoning": "hmm",
            "tool_calls": [{"id": "call_9", "type": "function", "function": {"name": "spotify_volume", "arguments": "{\"percent\": 30}"}}]}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2}})

    p = make_groq(s, client(handler, s))
    assert p.available and p.name == "groq"
    c = await p.complete("sys", [Message(role="user", text="quieter")], TOOLS)
    b = seen["body"]
    assert seen["url"] == "https://api.groq.com/openai/v1/chat/completions" and seen["auth"] == "Bearer gsk_testkey1234"
    assert b["model"] == s.groq_model and b["messages"][0] == {"role": "system", "content": "sys"}
    assert b["tools"][0] == {"type": "function", "function": {"name": "get_time", "description": "time",
                                                              "parameters": {"type": "object", "properties": {}}}}
    assert c.tool_calls == [ToolCall("call_9", "spotify_volume", {"percent": 30})] and c.input_tokens == 9
    assert "reasoning" not in c.raw                                   # only what we built is replayed
    msgs = to_messages("sys", [Message(role="user", text="q"), Message(role="assistant", raw=c.raw, provider="groq"),
                               Message(role="tool", call_id="call_9", data={"status": "ok"}, provider="groq")], "groq")
    assert msgs[2]["tool_calls"][0]["id"] == "call_9" and msgs[3] == {"role": "tool", "tool_call_id": "call_9", "content": '{"status": "ok"}'}


async def test_openrouter_text_reply_and_errors(settings):
    from dataclasses import replace
    from eden.llm.openai_compat import make_openrouter
    s = replace(settings, openrouter_api_key="sk-or-v1-abcdef123456")
    seen = {}

    def ok(req: httpx.Request):
        seen["url"], seen["title"] = str(req.url), req.headers["x-title"]
        return httpx.Response(200, json={"choices": [{"message": {"content": " Hello! "}}]})

    c = await make_openrouter(s, client(ok, s)).complete("s", [Message(role="user", text="hi")], [])
    assert c.text == "Hello!" and c.tool_calls == [] and c.raw is None and seen["url"].startswith("https://openrouter.ai/api/v1/")
    assert seen["title"] == "Eden"
    for status, retryable, limited in ((429, True, True), (503, True, False), (401, False, False), (402, False, False)):
        p = make_openrouter(s, client(lambda r, st=status: httpx.Response(st, json={"error": {"message": "bad sk-or-v1-abcdef123456"}}), s))
        with pytest.raises(ProviderError) as e:
            await p.complete("s", [Message(role="user", text="x")], [])
        assert e.value.retryable is retryable and e.value.rate_limited is limited and "abcdef123456" not in str(e.value)
    p = make_openrouter(s, client(lambda r: httpx.Response(200, json={"error": {"message": "upstream down"}}), s))
    with pytest.raises(ProviderError) as e:                           # OpenRouter's HTTP 200 + error body
        await p.complete("s", [Message(role="user", text="x")], [])
    assert "upstream down" in str(e.value)


def test_groq_and_openrouter_hosts_are_allowed_and_unkeyed_providers_unavailable(settings):
    from eden.llm.openai_compat import make_groq, make_openrouter
    assert {"api.groq.com", "openrouter.ai"} <= settings.allowed_hosts
    assert not make_groq(settings, None).available and not make_openrouter(settings, None).available
