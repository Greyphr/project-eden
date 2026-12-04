"""Tool definitions. A tool is only ever run by the Policy Gateway, never by the model directly."""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, ConfigDict

from ..services import Services
from ..users import User


class Risk(IntEnum):
    LOW = 1          # runs directly
    MEDIUM = 2       # needs owner passphrase approval in the admin panel
    HIGH = 3         # same, plus (later) passkey
    DESTRUCTIVE = 4  # same, plus (later) passkey; never by voice


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown fields are rejected, not ignored


class ToolError(Exception):
    """A tool failure whose message is safe to show to the model and the person.

    Raise this with a short, plain explanation (no tracebacks, tokens or private data); str(e) is what the
    gateway passes back. Other exceptions are reported generically instead.
    """


@dataclass
class ToolContext:
    user: User
    services: Services
    channel: str          # "text" or "voice"
    tainted: bool = False  # True once untrusted content (web, tool output) has entered this turn


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[ToolArgs]
    risk: Risk
    roles: frozenset[str]
    handler: Callable[[ToolContext, Any], Awaitable[dict]]
    rate_limit_per_min: int = 20
    timeout_s: float = 20.0
    returns_untrusted: bool = False  # tool output may contain text written by strangers
    mutates_state: bool = False      # durable change (reminders, playback, bookmarks, jobs); blocked after taint
    enabled: Callable[[Services], bool] | None = None  # optional feature gate for declarations
    sensitive_args: bool = False     # args contain secrets (tokens, keys, passwords); redact in audit


KEEP_KEYS = {"type", "description", "properties", "required", "enum", "items"}


def clean_schema(schema: dict) -> dict:
    """Pydantic JSON schema -> only the basic shape every provider accepts (type, description, properties,
    required, enum, items). Length and range limits are dropped from what the model sees, because some
    providers reject unknown validation keywords. They are STILL enforced: the Policy Gateway validates
    every call against the full Pydantic model."""
    def walk(node):
        if isinstance(node, dict):
            # keep a property NAMED like a keyword (e.g. a field called 'type') but filter keywords on schema nodes
            if "properties" in node and isinstance(node["properties"], dict):
                node = {**node, "properties": {name: walk(sub) for name, sub in node["properties"].items()}}
                return {k: (v if k == "properties" else walk(v)) for k, v in node.items() if k in KEEP_KEYS}
            return {k: walk(v) for k, v in node.items() if k in KEEP_KEYS}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"Duplicate tool: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def all(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def declarations(self, role: str, max_risk: Risk = Risk.DESTRUCTIVE,
                     services: Services | None = None) -> list[dict]:
        """What the model is told it can call. The gateway still re-checks every call.

        A tool with an `enabled` gate is only advertised when the gate passes. Without a Services object
        there is no way to check, so gated tools are left out rather than promised to the model.
        """
        out = []
        for spec in self._tools.values():
            if spec.enabled is not None and (services is None or not spec.enabled(services)):
                continue
            if role in spec.roles and spec.risk <= max_risk:
                params = clean_schema(spec.args_model.model_json_schema())
                decl = {"name": spec.name, "description": spec.description}
                if params.get("properties"):
                    decl["parameters"] = params
                out.append(decl)
        return out
