"""Client for the internal Eden Code harness. All traffic goes through the egress allowlist."""
from __future__ import annotations

import re
from typing import Any

import httpx

from .config import Settings
from .egress import EgressClient

_LABELS = re.compile(
    r"\b(?:openai|openrouter|anthropic|gemini|google|groq|mistral|deepseek|claude|"
    r"codex|copilot|opencode|free.claude.code|free-claude-code|winmin|alishahryar1)\b",
    re.I,
)


def neutral(value: Any) -> Any:
    """Remove provider branding from anything shown in the panel."""
    if isinstance(value, str):
        return _LABELS.sub("Eden", value)
    if isinstance(value, list):
        return [neutral(v) for v in value]
    if isinstance(value, dict):
        return {k: neutral(v) for k, v in value.items()}
    return value


class CodeHarness:
    def __init__(self, settings: Settings, http: EgressClient):
        self.settings = settings
        self.http = http

    @property
    def enabled(self) -> bool:
        return self.settings.code_harness_available

    def _headers(self) -> dict[str, str]:
        token = self.settings.code_harness_token()
        return {"X-Harness-Token": token} if token else {}

    async def _call(self, method: str, path: str, *, body: dict[str, Any] | None = None,
                    params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "error": "Code harness is disabled."}
        url = f"{self.settings.code_harness_url}{path}"
        try:
            res = await self.http.request(method, url, json=body, params=params, headers=self._headers())
        except (httpx.HTTPError, ValueError):
            return {"ok": False, "error": "Code harness is unavailable."}
        if res.status_code >= 400:
            return {"ok": False, "error": f"Code harness returned status {res.status_code}."}
        try:
            data = res.json()
        except ValueError:
            return {"ok": False, "error": "Code harness returned invalid data."}
        if isinstance(data, dict):
            data = neutral(data)
            data.setdefault("ok", True)   # the sidecar's job views carry no "ok" flag
            return data
        items = neutral(data)
        return {"ok": True, "jobs": items, "data": items}

    async def status(self) -> dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "enabled": False, "engine": "Eden Code", "model": "Eden"}
        data = await self._call("GET", "/health")
        if data.get("ok"):
            data.update({"ok": True, "enabled": True, "engine": "Eden Code", "model": "Eden"})
        return data

    async def submit(self, prompt: str) -> dict[str, Any]:
        return await self._call("POST", "/run", body={"prompt": prompt})

    async def jobs(self, limit: int = 10) -> dict[str, Any]:
        return await self._call("GET", "/jobs", params={"limit": limit})

    async def job(self, job_id: str) -> dict[str, Any]:
        return await self._call("GET", f"/jobs/{job_id}")

    async def cancel(self, job_id: str) -> dict[str, Any]:
        return await self._call("POST", f"/cancel/{job_id}")
