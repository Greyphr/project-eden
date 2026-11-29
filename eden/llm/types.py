from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Message:
    role: str                      # user | assistant | tool
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    call_id: str | None = None     # tool messages: which call this answers
    name: str | None = None        # tool messages: tool name
    data: dict | None = None       # tool messages: the (already labelled) result
    raw: Any = None                # provider-specific original, replayed only to the same provider
    provider: str | None = None


@dataclass
class Completion:
    text: str
    tool_calls: list[ToolCall]
    raw: Any
    provider: str
    input_tokens: int = 0
    output_tokens: int = 0


class ProviderError(Exception):
    def __init__(self, message: str, retryable: bool = False, cooldown: bool = True):
        super().__init__(message)
        self.retryable = retryable
        self.cooldown = cooldown   # False: this one request failed (for example a blocked prompt), the provider itself is fine


class Provider(Protocol):
    name: str

    @property
    def available(self) -> bool: ...

    async def complete(self, system: str, messages: list[Message], tools: list[dict]) -> Completion: ...


_KEYLIKE = re.compile(r"\b(?:sk|gsk|rk|pk)[-_][A-Za-z0-9_\-*]{4,}|AIza[A-Za-z0-9_\-*]{6,}")


def scrub(text: str, *secrets: str) -> str:
    """Remove API keys from text, including the masked fragments providers echo back in error messages
    (for example 'gsk_Y70D********feiv')."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[key]")
            if len(secret) >= 20:
                text = text.replace(secret[:8], "[key]").replace(secret[-4:], "[key]")
    return _KEYLIKE.sub("[key]", text)


def api_error_text(response, *secrets: str) -> str:
    """The provider's own error message (for example 'model not found'), scrubbed of secrets and trimmed."""
    try:
        msg = str((response.json().get("error") or {}).get("message") or "")
    except Exception:
        msg = ""
    return scrub(msg.replace("\n", " ").strip(), *secrets)[:240]
