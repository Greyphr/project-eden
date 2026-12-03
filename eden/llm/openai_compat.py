"""Groq and OpenRouter backup providers, via the OpenAI-style Chat Completions API.

Both services accept the same request format, so one class serves both. Each instance gets its own
name, URL, key and model. Keys stay server-side and every call goes through the egress allowlist.
"""
from __future__ import annotations

import json
import uuid

import httpx

from ..config import Settings
from ..egress import EgressClient
from .types import Completion, Message, ProviderError, ToolCall, api_error_text, scrub

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
RETRYABLE = {429, 500, 502, 503, 504}


def to_messages(system: str, messages: list[Message], provider: str, vision: bool = False) -> list[dict]:
    out: list[dict] = [{"role": "system", "content": system}]
    for m in messages:
        if m.role == "user":
            if m.images and vision:
                content = [{"type": "text", "text": m.text}] + [
                    {"type": "image_url", "image_url": {"url": f"data:{i['mime']};base64,{i['data']}"}} for i in m.images]
                out.append({"role": "user", "content": content})
            elif m.images:
                out.append({"role": "user", "content": m.text + "\n(The attached image could not be shown to this model.)"})
            else:
                out.append({"role": "user", "content": m.text})
        elif m.role == "assistant":
            if m.raw is not None and m.provider == provider:
                out.append(m.raw)  # the assistant turn that asked for tools, replayed as we built it
            elif m.text:
                out.append({"role": "assistant", "content": m.text})
        elif m.role == "tool":
            out.append({"role": "tool", "tool_call_id": m.call_id or "", "content": json.dumps(m.data or {})})
    return out


def to_tools(tools: list[dict]) -> list[dict]:
    return [{"type": "function",
             "function": {"name": t["name"], "description": t["description"],
                          "parameters": t.get("parameters") or {"type": "object", "properties": {}}}}
            for t in tools]


class ChatCompletionsProvider:
    def __init__(self, http: EgressClient, name: str, label: str, url: str, api_key: str, model: str,
                 extra_headers: dict[str, str] | None = None, vision: bool = False):
        self.vision = vision   # Groq's default model is text-only; OpenRouter can route to a vision model
        self.http, self.name, self.label, self.url = http, name, label, url
        self.api_key, self.model, self.extra_headers = api_key, model, extra_headers or {}

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    async def complete(self, system: str, messages: list[Message], tools: list[dict]) -> Completion:
        body: dict = {"model": self.model, "messages": to_messages(system, messages, self.name, self.vision)}
        if tools:
            body["tools"] = to_tools(tools)
        headers = {"Authorization": f"Bearer {self.api_key}", **self.extra_headers}
        try:
            r = await self.http.post(self.url, json=body, headers=headers)
        except httpx.TimeoutException:
            raise ProviderError(f"{self.label} gave no answer in time", retryable=False) from None
        except httpx.TransportError as e:
            raise ProviderError(f"{self.label} network error: {type(e).__name__}", retryable=True) from e
        if r.status_code != 200:
            detail = api_error_text(r, self.api_key)
            raise ProviderError(f"{self.label} {self.model} HTTP {r.status_code}" + (f": {detail}" if detail else ""),
                                retryable=r.status_code in RETRYABLE, rate_limited=r.status_code == 429)
        try:
            data = r.json()
        except ValueError:
            raise ProviderError(f"{self.label} returned a reply that is not JSON") from None
        choices = data.get("choices") or []
        if not choices:
            # OpenRouter can answer HTTP 200 with an error object when the upstream model fails.
            err = (data.get("error") or {}).get("message", "") if isinstance(data.get("error"), dict) else ""
            raise ProviderError(f"{self.label} {self.model} returned no answer" +
                                (f": {scrub(str(err), self.api_key)[:200]}" if err else ""), retryable=True)
        msg = choices[0].get("message") or {}
        calls: list[ToolCall] = []
        raw_calls: list[dict] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            if not fn.get("name"):
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            cid = tc.get("id") or uuid.uuid4().hex[:12]
            calls.append(ToolCall(id=cid, name=fn["name"], args=args))
            raw_calls.append({"id": cid, "type": "function",
                              "function": {"name": fn["name"], "arguments": json.dumps(args)}})
        text = (msg.get("content") or "").strip()
        usage = data.get("usage") or {}
        raw = {"role": "assistant", "content": text, "tool_calls": raw_calls} if calls else None
        return Completion(text=text, tool_calls=calls, raw=raw, provider=self.name,
                          input_tokens=usage.get("prompt_tokens", 0), output_tokens=usage.get("completion_tokens", 0))


def make_groq(settings: Settings, http: EgressClient) -> ChatCompletionsProvider:
    return ChatCompletionsProvider(http, "groq", "Groq", GROQ_URL, settings.groq_api_key, settings.groq_model)


def make_openrouter(settings: Settings, http: EgressClient) -> ChatCompletionsProvider:
    return ChatCompletionsProvider(http, "openrouter", "OpenRouter", OPENROUTER_URL, settings.openrouter_api_key,
                                   settings.openrouter_model, extra_headers={"X-Title": "Eden"}, vision=True)
