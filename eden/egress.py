"""All outbound HTTP goes through here. Only hosts in the allowlist are reachable, and redirects are
never followed, so a hostile response cannot bounce Eden to another site."""
from __future__ import annotations

import os
import ssl
from urllib.parse import urlparse

import certifi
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
    def __init__(self, allowed: frozenset[str], timeout: float = 25.0, transport: httpx.AsyncBaseTransport | None = None,
                 proxy: str | None = None):
        self.allowed = allowed
        self._timeout = timeout
        self._transport = transport
        self._proxy = proxy
        cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
        verify = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
        kwargs = {}
        if proxy:
            kwargs["proxy"] = proxy
        self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=transport, verify=verify,
                                         headers={"user-agent": "eden-base/0.1"}, **kwargs)

    async def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        check_url(url, self.allowed)
        return await self._client.request(method, url, **kwargs)

    async def get(self, url: str, **kw) -> httpx.Response:
        return await self.request("GET", url, **kw)

    async def post(self, url: str, **kw) -> httpx.Response:
        return await self.request("POST", url, **kw)

    async def stream(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Send a request whose body is read later, for media that must not be buffered."""
        check_url(url, self.allowed)
        request = self._client.build_request(method, url, **kwargs)
        return await self._client.send(request, stream=True)

    def clone(self, cookies: dict[str, str] | None = None) -> "EgressClient":
        """A separate client with its own empty cookie jar, so one person's login session never leaks into another
        request. An existing session's cookies can be seeded for a signed-in fetch."""
        copy = EgressClient(self.allowed, timeout=self._timeout, transport=self._transport, proxy=self._proxy)
        if cookies:
            copy._client.cookies.update(cookies)
        return copy

    def cookies(self) -> dict[str, str]:
        """Flatten the cookie jar to one value per name.

        httpx's Cookies.items() raises CookieConflict when the same name exists for more than one
        domain/path (sites commonly set csrftoken for both mgeko.cc and www.mgeko.cc). A stored
        session is a flat dict, so keep the most specific cookie: a real domain beats a seeded
        cookie, a specific domain beats a parent, a deeper path beats "/", and the last cookie in
        the jar wins any remaining tie."""
        out: dict[str, str] = {}
        best: dict[str, tuple] = {}
        for cookie in self._client.cookies.jar:
            if not cookie.name or cookie.value is None:
                continue
            rank = (bool(cookie.domain), len(cookie.domain or ""), len(cookie.path or ""))
            if cookie.name not in out or rank >= best[cookie.name]:
                out[cookie.name] = cookie.value
                best[cookie.name] = rank
        return out

    async def aclose(self) -> None:
        await self._client.aclose()
