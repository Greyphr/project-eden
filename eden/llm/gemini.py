"""Gemini text model (generateContent REST). Keys stay server-side; calls go through the egress allowlist."""
from __future__ import annotations

import uuid

import httpx

from ..config import Settings
from ..egress import EgressClient
from .types import Completion, Message, ProviderError, ToolCall, api_error_text

BASE = "https://generativelanguage.googleapis.com/v1beta"
RETRYABLE = {429, 500, 502, 503, 504}


def to_contents(messages: list[Message], provider: str = "gemini") -> list[dict]:
    contents: list[dict] = []
    tool_turn: dict | None = None
    for m in messages:
        if m.role != "tool":
            tool_turn = None
        if m.role == "user":
            parts = [{"text": m.text}] + [{"inlineData": {"mimeType": i["mime"], "data": i["data"]}} for i in m.images]
            contents.append({"role": "user", "parts": parts})
        elif m.role == "assistant":
            if m.raw is not None and m.provider == provider:
                contents.append(m.raw)  # replays thought signatures Gemini 3 requires
            elif m.text:
                contents.append({"role": "model", "parts": [{"text": m.text}]})
        elif m.role == "tool":
            part = {"functionResponse": {"name": m.name, "response": {"result": m.data or {}}}}
            if tool_turn is None:
                tool_turn = {"role": "user", "parts": []}
                contents.append(tool_turn)
            tool_turn["parts"].append(part)
    return contents


class GeminiProvider:
    """One Gemini model. Make a second instance with another model (name 'gemini-backup') as a same-key fallback."""

    def __init__(self, settings: Settings, http: EgressClient, model: str | None = None, name: str = "gemini",
                 timeout: float | None = None):
        self.s, self.http, self.name = settings, http, name
        self.model = model or settings.gemini_model
        # Longer default timeout for reasoning models (they need more time to think)
        self._timeout = timeout or (300.0 if "thinking" in self.model.lower() or "reasoning" in self.model.lower() else 60.0)

    @property
    def available(self) -> bool:
        return bool(self.s.gemini_api_key)

    async def complete(self, system: str, messages: list[Message], tools: list[dict]) -> Completion:
        body: dict = {"systemInstruction": {"parts": [{"text": system}]}, "contents": to_contents(messages, self.name)}
        if tools:
            body["tools"] = [{"functionDeclarations": tools}]
        url = f"{BASE}/models/{self.model}:generateContent"
        try:
            r = await self.http.post(url, json=body, headers={"x-goog-api-key": self.s.gemini_api_key}, timeout=self._timeout)
        except httpx.TimeoutException:
            # No answer in time usually means the model is overloaded: fail over now instead of waiting again.
            raise ProviderError(f"{self.model} gave no answer in time (it may be overloaded)", retryable=False) from None
        except httpx.TransportError as e:
            raise ProviderError(f"Gemini network error: {type(e).__name__}", retryable=True) from e
        if r.status_code != 200:
            detail = api_error_text(r, self.s.gemini_api_key)
            raise ProviderError(f"{self.model} HTTP {r.status_code}" + (f": {detail}" if detail else ""),
                                retryable=r.status_code in RETRYABLE, rate_limited=r.status_code == 429)
        try:
            data = r.json()
        except ValueError:
            raise ProviderError(f"{self.model} returned a reply that is not JSON") from None
        cands = data.get("candidates") or []
        if not cands:
            raise ProviderError("Gemini returned no candidates (blocked or empty).", cooldown=False)
        parts = (cands[0].get("content") or {}).get("parts") or []
        text = "".join(p["text"] for p in parts if "text" in p and not p.get("thought"))
        calls = [ToolCall(id=fc.get("id") or uuid.uuid4().hex[:12], name=fc["name"], args=fc.get("args") or {})
                 for p in parts if (fc := p.get("functionCall"))]
        usage = data.get("usageMetadata") or {}
        return Completion(text=text.strip(), tool_calls=calls,
                          raw={"role": "model", "parts": parts} if calls else None, provider=self.name,
                          input_tokens=usage.get("promptTokenCount", 0), output_tokens=usage.get("candidatesTokenCount", 0))
