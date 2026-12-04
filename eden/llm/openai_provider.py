"""OpenAI backup provider, via the Responses API (newer models require it for tool calling)."""
from __future__ import annotations

import json

import httpx

from ..config import Settings
from ..egress import EgressClient
from .types import Completion, Message, ProviderError, ToolCall, api_error_text

URL = "https://api.openai.com/v1/responses"
RETRYABLE = {429, 500, 502, 503, 504}


def to_input(messages: list[Message]) -> list[dict]:
    items: list[dict] = []
    for m in messages:
        if m.role == "user":
            if m.images:
                content = [{"type": "input_text", "text": m.text}] + [
                    {"type": "input_image", "image_url": f"data:{i['mime']};base64,{i['data']}"} for i in m.images]
                items.append({"role": "user", "content": content})
            else:
                items.append({"role": "user", "content": m.text})
        elif m.role == "assistant":
            if m.raw is not None and m.provider == "openai":
                items.extend(m.raw)
            elif m.text:
                items.append({"role": "assistant", "content": m.text})
        elif m.role == "tool":
            items.append({"type": "function_call_output", "call_id": m.call_id, "output": json.dumps(m.data or {})})
    return items


class OpenAIProvider:
    name = "openai"

    def __init__(self, settings: Settings, http: EgressClient):
        self.s, self.http = settings, http

    @property
    def available(self) -> bool:
        return bool(self.s.openai_api_key)

    async def complete(self, system: str, messages: list[Message], tools: list[dict]) -> Completion:
        body: dict = {"model": self.s.openai_model, "instructions": system, "input": to_input(messages), "store": False}
        if self.s.openai_include_reasoning:
            body["include"] = ["reasoning.encrypted_content"]
        if tools:
            body["tools"] = [{"type": "function", "name": t["name"], "description": t["description"],
                              "parameters": t.get("parameters") or {"type": "object", "properties": {}}} for t in tools]
        try:
            r = await self.http.post(URL, json=body, headers={"Authorization": f"Bearer {self.s.openai_api_key}"})
        except httpx.TimeoutException:
            raise ProviderError("OpenAI gave no answer in time", retryable=False) from None
        except httpx.TransportError as e:
            raise ProviderError(f"OpenAI network error: {type(e).__name__}", retryable=True) from e
        if r.status_code != 200:
            detail = api_error_text(r, self.s.openai_api_key)
            raise ProviderError(f"OpenAI HTTP {r.status_code}" + (f": {detail}" if detail else ""),
                                retryable=r.status_code in RETRYABLE, rate_limited=r.status_code == 429)
        try:
            data = r.json()
        except ValueError:
            raise ProviderError("OpenAI returned a reply that is not JSON") from None
        output = data.get("output") or []
        text_parts, calls = [], []
        for item in output:
            if item.get("type") == "message":
                text_parts += [c.get("text", "") for c in item.get("content", []) if c.get("type") == "output_text"]
            elif item.get("type") == "function_call":
                try:
                    args = json.loads(item.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                calls.append(ToolCall(id=item["call_id"], name=item["name"], args=args))
        usage = data.get("usage") or {}
        return Completion(text="".join(text_parts).strip(), tool_calls=calls, raw=output if calls else None,
                          provider=self.name, input_tokens=usage.get("input_tokens", 0),
                          output_tokens=usage.get("output_tokens", 0))
