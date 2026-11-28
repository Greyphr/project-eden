"""All outbound HTTP goes through here. Only hosts in the allowlist are reachable, and redirects are
never followed, so a hostile response cannot bounce Eden to another site."""
from __future__ import annotations

from urllib.parse import urlparse

import httpx


class EgressBlocked(Exception):
    pass


def check_url(url: str, allowed: frozenset[str]) -> None:
    parts = urlparse(url)
    if parts.scheme not in {"https", "wss", "http", "ws"} or not parts.hostname:
        raise EgressBlocked(f"Bad URL: {url[:60]}")
    if parts.hostname not in allowed:
        raise EgressBlocked(f"Outbound host not allowed: {parts.hostname}")


class EgressClient:
    def __init__(self, allowed: frozenset[str], timeout: float = 25.0, transport: httpx.AsyncBaseTransport | None = None):
        self.allowed = allowed
        self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=transport,
                                         headers={"user-agent": "eden-base/0.1"})

    async def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        check_url(url, self.allowed)
        return await self._client.request(method, url, **kwargs)

    async def get(self, url: str, **kw) -> httpx.Response:
        return await self.request("GET", url, **kw)

    async def post(self, url: str, **kw) -> httpx.Response:
        return await self.request("POST", url, **kw)

    async def aclose(self) -> None:
        await self._client.aclose()
