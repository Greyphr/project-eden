import asyncio
import json
import threading

import httpx
import pytest
from websockets.asyncio.server import serve

from eden.cli import main
from eden.config import Settings
from eden.diagnose import (diagnostic_registry, render, render_tool_selftest, run_checks, run_tool_selftest)
from eden.tools import builtin, spotify
from eden.tools.base import ToolRegistry
from tests.helpers import FakeGemini, FakeSpeaker

KEY = "SECRETKEY123"


@pytest.fixture
def registry():
    r = ToolRegistry()
    builtin.register(r)
    spotify.register(r)
    return r


def rest(models=None, text_status=200, openai_status=200):
    models = models if models is not None else {
        "models/gemini-3.8-flash": ["generateContent"], "models/gemini-3.8-live": ["bidiGenerateContent"]}

    def handler(req: httpx.Request):
        assert KEY not in str(req.url)                       # the key travels in a header, never the URL
        if req.url.path.endswith("/models"):
            return httpx.Response(200, headers={"date": "Thu, 01 Jan 2099 00:00:00 GMT"} if False else {},
                                  json={"models": [{"name": n, "supportedGenerationMethods": m} for n, m in models.items()]})
        if ":generateContent" in req.url.path:
            if text_status != 200:
                return httpx.Response(text_status, json={"error": {"message": f"bad thing {KEY}"}})
            return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}]})
        if req.url.host == "api.openai.com":
            return httpx.Response(openai_status, json={"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}
                                  if openai_status == 200 else {"error": {"message": "no access to model"}})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def settings_for(tmp_path, gem, **kw):
    return Settings(data_dir=tmp_path, gemini_api_key=KEY, live_ws_url=f"ws://127.0.0.1:{gem.port}/live",
                    extra_allowed_hosts=("127.0.0.1",), **kw)


def start_live_server(handler):
    started, box = threading.Event(), {}

    def run():
        async def main():
            async with serve(handler, "127.0.0.1", 0) as srv:
                box["port"] = srv.sockets[0].getsockname()[1]
                started.set()
                await asyncio.Future()
        asyncio.run(main())
    threading.Thread(target=run, daemon=True).start()
    started.wait(5)
    return box["port"]


async def test_everything_good(tmp_path, registry):
    gem = FakeGemini(); gem.start()
    checks = await run_checks(settings_for(tmp_path, gem, speaker_url="http://speaker:9000"), registry,
                              transport=rest(), speaker_client=FakeSpeaker())
    assert all(c.ok for c in checks), render(checks)
    names = [c.name for c in checks]
    assert "Gemini accepts Eden's tools" in names and "Gemini Live voice connects" in names
    assert "Everything checked out." in render(checks)
    request = gem.requests[0]
    assert "key=" not in request["path"] and request["headers"]["x-goog-api-key"] == KEY


async def test_missing_fallback_model_is_a_warning(tmp_path, registry):
    gem = FakeGemini(); gem.start()
    report = render(await run_checks(settings_for(tmp_path, gem), registry, transport=rest()))
    line = next(line for line in report.splitlines() if line.startswith("[WARN]") and "fallback" in line.lower())
    assert "single Gemini model" in line and "503 overload falls straight through to the other providers" in line


async def test_wrong_model_names_get_suggestions(tmp_path, registry):
    gem = FakeGemini(); gem.start()
    transport = rest(models={"models/gemini-9-flash": ["generateContent"], "models/gemini-9-live": ["bidiGenerateContent"]})
    checks = await run_checks(settings_for(tmp_path, gem), registry, transport=transport)
    text = next(c for c in checks if c.name.startswith("Gemini text model"))
    live = next(c for c in checks if c.name.startswith("Gemini Live voice model"))
    assert not text.ok and "gemini-9-flash" in text.detail and "GEMINI_MODEL" in text.detail
    assert not live.ok and "gemini-9-live" in live.detail and "GEMINI_LIVE_MODEL" in live.detail


async def test_api_errors_are_explained_and_keys_never_printed(tmp_path, registry):
    gem = FakeGemini(); gem.start()
    checks = await run_checks(settings_for(tmp_path, gem, openai_api_key="OPENAIKEY999"), registry,
                              transport=rest(text_status=403, openai_status=404))
    report = render(checks)
    assert "gemini-3.8-flash HTTP 403: bad thing [key]" in report
    assert "no access to model" in report
    assert KEY not in report and "OPENAIKEY999" not in report


async def test_missing_key(tmp_path, registry):
    s = Settings(data_dir=tmp_path)
    checks = await run_checks(s, registry, transport=rest())
    assert not checks[0].ok and "secrets/gemini_api_key" in checks[0].detail


async def test_live_refusal_reason_is_reported(tmp_path, registry):
    async def refuse(ws):
        await ws.recv()
        await ws.close(code=1008, reason="models/gemini-3.8-live is not found for API version v1beta")
    started, box = threading.Event(), {}

    def run():
        async def main():
            async with serve(refuse, "127.0.0.1", 0) as srv:
                box["port"] = srv.sockets[0].getsockname()[1]
                started.set()
                await asyncio.Future()
        asyncio.run(main())
    threading.Thread(target=run, daemon=True).start(); started.wait(5)
    s = Settings(data_dir=tmp_path, gemini_api_key=KEY, live_ws_url=f"ws://127.0.0.1:{box['port']}/live", extra_allowed_hosts=("127.0.0.1",))
    live = next(c for c in await run_checks(s, registry, transport=rest()) if c.name == "Gemini Live voice connects")
    assert not live.ok and "1008" in live.detail and "not found" in live.detail


async def test_internet_down_is_explained(tmp_path, registry):
    def boom(req):
        raise httpx.ConnectError("no route")
    gem = FakeGemini(); gem.start()
    checks = await run_checks(settings_for(tmp_path, gem), registry, transport=httpx.MockTransport(boom))
    c = next(c for c in checks if c.name.startswith("Reach Google"))
    assert not c.ok and "ConnectError" in c.detail and "internet" in c.detail


async def test_overloaded_model_suggests_alternatives_and_checks_the_backup(tmp_path, registry):
    gem = FakeGemini(); gem.start()
    models = {"models/gemini-3.8-flash": ["generateContent"], "models/gemini-3.8-live": ["bidiGenerateContent"],
              "models/gemini-3.5-flash-lite": ["generateContent"], "models/gemini-embedding-001": ["embedContent", "generateContent"],
              "models/gemini-3.8-flash-preview-tts": ["generateContent"]}
    ok_transport = rest(models=models)

    def handler(req):
        if ":generateContent" in req.url.path and "3.8-flash" in req.url.path:
            return httpx.Response(503, json={"error": {"message": "This model is currently experiencing high demand."}})
        return ok_transport.handle_request(req) if hasattr(ok_transport, "handle_request") else httpx.Response(404)

    s = settings_for(tmp_path, gem, gemini_fallback_model="gemini-3.5-flash-lite")
    checks = await run_checks(s, registry, transport=httpx.MockTransport(handler))
    report = render(checks)
    assert "gemini-3.8-flash HTTP 503: This model is currently experiencing high demand." in report
    backup = next(c for c in checks if c.name.startswith("Backup Gemini model"))
    assert backup.ok
    other = next(c for c in checks if c.name.startswith("Other Gemini models"))
    assert "gemini-3.5-flash-lite" in other.detail and "embedding" not in other.detail and "tts" not in other.detail


async def test_models_listing_filters_non_text_models():
    from eden.diagnose import split_models
    text, live = split_models({"models/gemini-3.8-flash": {"generateContent"}, "models/gemini-3.8-live": {"bidiGenerateContent"},
                               "models/gemini-embedding-001": {"generateContent"}, "models/gemini-x-image": {"generateContent"},
                               "models/gemma-3": {"generateContent"}})
    assert text == ["gemini-3.8-flash"] and live == ["gemini-3.8-live"]


async def test_groq_and_openrouter_checks_and_wrong_provider_key_hint(tmp_path, registry):
    gem = FakeGemini(); gem.start()
    base = rest().handler

    def handler(req: httpx.Request):
        if req.url.host == "api.groq.com":
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        if req.url.host == "openrouter.ai":
            return httpx.Response(404, json={"error": {"message": "No endpoints found that support tool use"}})
        if req.url.host == "api.openai.com":
            return httpx.Response(401, json={"error": {"message": "Incorrect API key provided"}})
        return base(req)                                         # Gemini calls: the normal happy-path handler

    s = settings_for(tmp_path, gem, groq_api_key="gsk_abcdef1234567890", openrouter_api_key="sk-or-v1-abcdef1234567890",
                     openai_api_key="gsk_abcdef1234567890")
    checks = await run_checks(s, registry, transport=httpx.MockTransport(handler))
    by = {c.name: c for c in checks}
    assert by["Groq backup 'openai/gpt-oss-120b'"].ok
    assert not by["OpenRouter backup 'openai/gpt-oss-120b'"].ok and "tool use" in by["OpenRouter backup 'openai/gpt-oss-120b'"].detail
    assert "secrets/groq_api_key" in by["OpenAI backup 'gpt-6-luna'"].detail
    assert "gsk_abcdef" not in render(checks)


async def test_live_tool_call_check_uses_the_real_gateway(tmp_path, registry):
    gem = FakeGemini(calls=[("c1", "get_time"), ("c2", "not_a_tool")])
    gem.start()
    checks = await run_checks(settings_for(tmp_path, gem), registry, transport=rest())
    tool = next(c for c in checks if c.name == "Gemini Live answers a tool call")
    assert tool.ok, tool.detail
    responses = next(m for m in gem.received if "toolResponse" in m)["toolResponse"]["functionResponses"]
    assert [r["id"] for r in responses] == ["c1", "c2"]
    assert responses[0]["response"]["result"]["status"] == "ok"
    assert responses[1]["response"]["result"]["status"] == "denied"   # the gateway, not the model, refused it
    assert "scheduling" not in responses[0]["response"]                # a plain Live model uses blocking tools
    assert KEY not in render(checks)


async def test_live_tool_call_with_thinking_model_sends_no_scheduling(tmp_path, registry):
    gem = FakeGemini(calls=[("c1", "get_time")])
    gem.start()
    s = settings_for(tmp_path, gem, gemini_live_model="gemini-3.8-live-thinking-preview")
    checks = await run_checks(s, registry, transport=rest())
    tool = next(c for c in checks if c.name == "Gemini Live answers a tool call")
    assert tool.ok, tool.detail
    responses = next(m for m in gem.received if "toolResponse" in m)["toolResponse"]["functionResponses"]
    assert "scheduling" not in responses[0]["response"]            # extended thinking does not support it


async def test_live_tool_call_reports_no_tool_call(tmp_path, registry, monkeypatch):
    import eden.diagnose as diagnose
    monkeypatch.setattr(diagnose, "LIVE_WAIT_S", 0.2)

    async def silent(ws):
        await ws.recv()
        await ws.send(json.dumps({"setupComplete": {}}))
        async for _ in ws:
            pass

    s = Settings(data_dir=tmp_path, gemini_api_key=KEY, live_ws_url=f"ws://127.0.0.1:{start_live_server(silent)}/live",
                 extra_allowed_hosts=("127.0.0.1",))
    checks = await run_checks(s, registry, transport=rest())
    tool = next(c for c in checks if c.name == "Gemini Live answers a tool call")
    assert not tool.ok and "no toolCall" in tool.detail


async def test_live_tool_call_reports_close_code(tmp_path, registry):
    async def close_early(ws):
        await ws.recv()
        await ws.send(json.dumps({"setupComplete": {}}))
        await ws.close(code=1008, reason="tool path unavailable")

    s = Settings(data_dir=tmp_path, gemini_api_key=KEY,
                 live_ws_url=f"ws://127.0.0.1:{start_live_server(close_early)}/live", extra_allowed_hosts=("127.0.0.1",))
    checks = await run_checks(s, registry, transport=rest())
    tool = next(c for c in checks if c.name == "Gemini Live answers a tool call")
    assert not tool.ok and "1008" in tool.detail and "toolCall" in tool.detail


async def test_live_tool_call_reports_missing_turn_complete(tmp_path, registry, monkeypatch):
    import eden.diagnose as diagnose
    monkeypatch.setattr(diagnose, "LIVE_WAIT_S", 0.2)

    async def no_turn(ws):
        await ws.recv()
        await ws.send(json.dumps({"setupComplete": {}}))
        await ws.recv()
        await ws.send(json.dumps({"toolCall": {"functionCalls": [{"id": "c1", "name": "get_time", "args": {}}]}}))
        await ws.recv()
        async for _ in ws:
            pass

    s = Settings(data_dir=tmp_path, gemini_api_key=KEY,
                 live_ws_url=f"ws://127.0.0.1:{start_live_server(no_turn)}/live", extra_allowed_hosts=("127.0.0.1",))
    checks = await run_checks(s, registry, transport=rest())
    tool = next(c for c in checks if c.name == "Gemini Live answers a tool call")
    assert not tool.ok and "turnComplete" in tool.detail


async def test_1007_bisect_finds_first_working_setup(tmp_path, registry):
    async def reject_thinking(ws):
        setup = json.loads(await ws.recv())["setup"]
        if "thinkingConfig" in setup.get("generationConfig", {}):
            await ws.close(code=1007, reason="thinkingConfig is not accepted")
            return
        await ws.send(json.dumps({"setupComplete": {}}))
        async for _ in ws:
            pass

    s = Settings(data_dir=tmp_path, gemini_api_key=KEY,
                 live_ws_url=f"ws://127.0.0.1:{start_live_server(reject_thinking)}/live",
                 extra_allowed_hosts=("127.0.0.1",), gemini_live_model="gemini-3.8-live-thinking-preview")
    checks = await run_checks(s, registry, transport=rest())
    setup = next(c for c in checks if c.name == "Gemini Live voice connects")
    bisect = next(c for c in checks if c.name == "Gemini Live setup 1007 bisect")
    assert not setup.ok and "1007" in setup.detail
    assert bisect.ok and bisect.warn and "no thinkingConfig" in bisect.detail
    assert "Suggested edit" in bisect.detail and "no tools: " in bisect.detail
    from eden.diagnose import _setup_variants
    labels = [label for label, _, _ in _setup_variants({"setup": {"generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}}})]
    assert labels == ["no tools", "tools without behavior", "no thinkingConfig", "thinkingConfig at session root"]
    tool = next(c for c in checks if c.name == "Gemini Live answers a tool call")
    assert not tool.ok and "not run" in tool.detail
    assert KEY not in render(checks)


async def test_tool_selftest_covers_low_owner_tools_without_side_effects():
    rows = await run_tool_selftest()
    by = {r.tool: r for r in rows}
    assert {"get_time", "get_weather", "remember_fact", "recall", "list_facts", "forget_fact",
            "spotify_play", "web_search", "web_images", "read_webpage"} <= set(by)
    assert "forget_all_facts" not in by                      # MEDIUM tools are not part of the selftest
    assert by["get_time"].valid == "OK" and by["get_time"].junk == "OK"
    assert by["remember_fact"].junk == "DENY"                # extra arguments are rejected, not ignored
    assert by["get_weather"].valid == "SKIP"
    assert by["spotify_play"].valid == "SKIP" and "not configured" in by["spotify_play"].valid_message
    assert by["web_search"].valid == "SKIP" and "not configured" in by["web_search"].valid_message
    assert all(r.valid != "FAIL" and r.junk != "FAIL" for r in rows)
    out = render_tool_selftest(rows)
    assert "no real actions were taken" in out and "DENY" in out


def test_cli_selftest_tools_prints_the_table(capsys):
    main(["selftest-tools"])
    out = capsys.readouterr().out
    assert "TOOL" in out and "get_time" in out and "spotify_play" in out
    assert "not configured" in out and "no real actions were taken" in out
