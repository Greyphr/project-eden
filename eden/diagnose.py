"""Connection self-test:  docker compose run --rm eden python -m eden.cli check

Checks, one by one, everything Eden needs to reach and prints the exact reason for any failure. Output never
contains API keys, so it is safe to copy and share.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .config import Settings
from .egress import EgressClient, EgressBlocked, check_url
from .llm.gemini import BASE, GeminiProvider
from .llm.openai_compat import make_groq, make_openrouter
from .llm.openai_provider import OpenAIProvider
from .llm.types import Message, ProviderError, api_error_text
from .tools.base import Risk, ToolRegistry
from .voice import build_setup, why, _parse
from websockets.asyncio.client import connect


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    warn: bool = False


_NOT_TEXT = ("embedding", "tts", "image", "audio", "live", "robotics", "computer-use", "deep-research", "veo", "imagen",
             "banana", "aqa", "learnlm", "gemma", "vision")


def split_models(models: dict[str, set]) -> tuple[list[str], list[str]]:
    """(text models, live voice models) that a key can use, by capability."""
    text = sorted(n.removeprefix("models/") for n, m in models.items()
                  if "generateContent" in m and "gemini" in n and not any(x in n for x in _NOT_TEXT))
    live = sorted(n.removeprefix("models/") for n, m in models.items() if "bidiGenerateContent" in m and "gemini" in n)
    return text, live


async def list_models(settings: Settings, transport=None) -> tuple[list[str], list[str]]:
    http = EgressClient(settings.allowed_hosts, transport=transport, timeout=30.0)
    try:
        r = await http.get(f"{BASE}/models", params={"pageSize": 1000}, headers={"x-goog-api-key": settings.gemini_api_key})
    finally:
        await http.aclose()
    if r.status_code != 200:
        raise ProviderError(f"Gemini HTTP {r.status_code}: {api_error_text(r, settings.gemini_api_key)}")
    return split_models({m["name"]: set(m.get("supportedGenerationMethods", [])) for m in r.json().get("models", [])})


def _fmt(names: list[str]) -> str:
    return ", ".join(names[:8]) if names else "none found"


async def run_checks(settings: Settings, registry: ToolRegistry, *, transport=None, speaker_client=None) -> list[Check]:
    out: list[Check] = []
    http = EgressClient(settings.allowed_hosts, transport=transport, timeout=30.0)
    key = settings.gemini_api_key
    tools = registry.declarations("owner", max_risk=Risk.DESTRUCTIVE)
    live_tools = registry.declarations("owner", max_risk=Risk.LOW)
    try:
        # ---------------- Gemini
        if not key:
            out.append(Check("Gemini API key", False, "No key found. Put it in secrets/gemini_api_key (see README step 3)."))
        else:
            out.append(Check("Gemini API key", True, "found"))
            models = None
            try:
                r = await http.get(f"{BASE}/models", params={"pageSize": 1000}, headers={"x-goog-api-key": key})
                if r.status_code == 200:
                    models = {m["name"]: set(m.get("supportedGenerationMethods", [])) for m in r.json().get("models", [])}
                    out.append(Check("Reach Google and key accepted", True, f"{len(models)} models visible to your key"))
                    if (date := r.headers.get("date")):
                        skew = abs((datetime.now(timezone.utc) - parsedate_to_datetime(date)).total_seconds())
                        out.append(Check("Computer clock matches Google's", skew < 120,
                                         f"off by {int(skew)} seconds" + ("" if skew < 120 else
                                         ". A wrong clock breaks secure connections. Restart Docker Desktop or run: wsl --shutdown"),
                                         warn=skew >= 120))
                else:
                    msg = api_error_text(r, key)
                    out.append(Check("Reach Google and key accepted", False,
                                     f"HTTP {r.status_code}" + (f": {msg}" if msg else "") +
                                     (". The key is probably wrong or not enabled." if r.status_code in (400, 401, 403) else "")))
            except Exception as e:
                out.append(Check("Reach Google and key accepted", False,
                                 f"{why(e, key)}. Eden's container cannot reach the internet or a firewall/antivirus is blocking it."))
            if models is not None:
                for label, model, method, hint in (
                        ("Gemini text model", settings.gemini_model, "generateContent", "GEMINI_MODEL"),
                        ("Gemini Live voice model", settings.gemini_live_model, "bidiGenerateContent", "GEMINI_LIVE_MODEL")):
                    ok = method in models.get(f"models/{model}", set())
                    better = sorted(n.removeprefix("models/") for n, m in models.items() if method in m and "gemini" in n)
                    out.append(Check(f"{label} '{model}' available", ok,
                                     "yes" if ok else f"your key cannot use it. Models your key CAN use for this: {_fmt(better)}. "
                                                      f"Set {hint} in .env to one of them."))
            text_failed = False
            runs = [("Gemini answers a simple question", GeminiProvider(settings, http), []),
                    ("Gemini accepts Eden's tools", GeminiProvider(settings, http), tools)]
            if settings.gemini_fallback_model:
                runs.append((f"Backup Gemini model '{settings.gemini_fallback_model}' answers",
                             GeminiProvider(settings, http, settings.gemini_fallback_model, "gemini-backup"), []))
            for label, provider, tl in runs:
                try:
                    c = await provider.complete("You are a connection test.", [Message(role="user", text="Reply with the single word: ok")], tl)
                    out.append(Check(label, True, f"replied: {c.text[:30]!r}" if c.text else "replied (a tool call)"))
                except ProviderError as e:
                    text_failed = True
                    out.append(Check(label, False, str(e)))
            if text_failed and models is not None:
                text_models, _ = split_models(models)
                out.append(Check("Other Gemini models your key can use", True,
                                 f"{_fmt(text_models)}. If yours is overloaded, set GEMINI_MODEL to another one, and/or "
                                 "GEMINI_FALLBACK_MODEL so Eden switches automatically.", warn=True))
            try:
                check_url(settings.live_ws_url, settings.allowed_hosts)
                async with connect(f"{settings.live_ws_url}?key={key}", open_timeout=15) as ws:
                    await ws.send(json.dumps(build_setup(settings.gemini_live_model, settings.gemini_voice,
                                                         "You are a connection test.", live_tools)))
                    msg = _parse(await asyncio.wait_for(ws.recv(), timeout=20))
                    ok = "setupComplete" in msg
                    out.append(Check("Gemini Live voice connects", ok, "session opened" if ok else f"unexpected reply: {list(msg)[:4]}"))
            except Exception as e:
                out.append(Check("Gemini Live voice connects", False, why(e, key)))

        # ---------------- OpenAI (optional backup)
        if not settings.openai_api_key:
            out.append(Check("OpenAI backup", True, "not configured (optional)", warn=True))
        else:
            try:
                c = await OpenAIProvider(settings, http).complete(
                    "You are a connection test.", [Message(role="user", text="Reply with the single word: ok")], [])
                out.append(Check(f"OpenAI backup '{settings.openai_model}'", True, f"replied: {c.text[:30]!r}"))
            except ProviderError as e:
                hint = ""
                if settings.openai_api_key.startswith("gsk_"):
                    hint = " This looks like a Groq key (starts gsk_). Put it in secrets/groq_api_key instead."
                elif settings.openai_api_key.startswith("sk-or-"):
                    hint = " This looks like an OpenRouter key (starts sk-or-). Put it in secrets/openrouter_api_key instead."
                out.append(Check(f"OpenAI backup '{settings.openai_model}'", False, str(e) + hint))

        # ---------------- Groq and OpenRouter (optional backups; the test sends Eden's tools too)
        for provider, key_, model in ((make_groq(settings, http), settings.groq_api_key, settings.groq_model),
                                      (make_openrouter(settings, http), settings.openrouter_api_key, settings.openrouter_model)):
            if not key_:
                out.append(Check(f"{provider.label} backup", True, "not configured (optional)", warn=True))
                continue
            try:
                c = await provider.complete("You are a connection test.",
                                            [Message(role="user", text="Reply with the single word: ok")], live_tools)
                out.append(Check(f"{provider.label} backup '{model}'", True,
                                 f"replied: {c.text[:30]!r}" if c.text else "replied (a tool call)"))
            except ProviderError as e:
                out.append(Check(f"{provider.label} backup '{model}'", False, str(e)))

        # ---------------- local speaker service
        if settings.speaker_url and speaker_client is not None:
            ok = await speaker_client.healthy()
            out.append(Check("Local speaker service", ok, "running" if ok else
                             "not responding. Check: docker compose ps  and  docker compose logs speaker"))
    finally:
        await http.aclose()
    return out


def render(checks: list[Check]) -> str:
    lines = []
    for c in checks:
        tag = "[WARN]" if c.warn else ("[ OK ]" if c.ok else "[FAIL]")
        lines.append(f"{tag} {c.name}: {c.detail}" if c.detail else f"{tag} {c.name}")
    bad = [c for c in checks if not c.ok]
    lines.append("")
    lines.append("Everything checked out." if not bad else
                 f"{len(bad)} problem(s) found. Fix the first [FAIL] line first; later ones often follow from it.")
    lines.append("This report contains no secrets, so it is safe to copy and send.")
    return "\n".join(lines)
