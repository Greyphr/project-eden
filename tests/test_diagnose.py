import asyncio
import json
import threading

import httpx
import pytest
from websockets.asyncio.server import serve

from eden.config import Settings
from eden.diagnose import render, run_checks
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


async def test_everything_good(tmp_path, registry):
    gem = FakeGemini(); gem.start()
    checks = await run_checks(settings_for(tmp_path, gem, speaker_url="http://speaker:9000"), registry,
                              transport=rest(), speaker_client=FakeSpeaker())
    assert all(c.ok for c in checks), render(checks)
    names = [c.name for c in checks]
    assert "Gemini accepts Eden's tools" in names and "Gemini Live voice connects" in names
    assert "Everything checked out." in render(checks)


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
