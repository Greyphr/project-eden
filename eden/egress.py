"""All outbound HTTP goes through here. Only hosts in the allowlist are reachable, and redirects are
never followed, so a hostile response cannot bounce Eden to another site."""
from __future__ import annotations

import os
import ssl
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


def _internal_host(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return bool(host) and "." not in host


class EgressClient:
    def __init__(self, allowed: frozenset[str], timeout: float = 25.0, transport: httpx.AsyncBaseTransport | None = None,
                 proxy: str | None = None):
        self.allowed = allowed
        self._timeout = timeout
        self._transport = transport
        self._proxy = proxy
        cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
        verify = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
        self._verify = verify
        self._client = self._make_client(proxy, verify)
        self._direct = self._client if not proxy else self._make_client(None, verify)

    def _make_client(self, proxy: str | None, verify: ssl.SSLContext, *, timeout: float | None = None) -> httpx.AsyncClient:
        kwargs = {}
        if proxy:
            kwargs["proxy"] = proxy
        return httpx.AsyncClient(timeout=timeout or self._timeout, follow_redirects=False, transport=self._transport, verify=verify,
                                 headers={"user-agent": "eden-base/0.1"}, **kwargs)

    def _client_for(self, url: str) -> httpx.AsyncClient:
        if self._direct is not self._client and _internal_host(url):
            return self._direct
        return self._client

    def _clients(self) -> list[httpx.AsyncClient]:
        return [self._client] if self._direct is self._client else [self._client, self._direct]

    async def request(self, method: str, url: str, *, timeout: float | None = None, **kwargs) -> httpx.Response:
        """Make a request. Optional `timeout` overrides the client's default for this call only.

        Uses httpx's per-request timeout via the `timeout` kwarg, avoiding the leak of creating
        a one-off client that would never be closed and would drop the configured proxy."""
        check_url(url, self.allowed)
        client = self._client_for(url)
        if timeout is not None:
            # Use httpx's per-request timeout instead of creating a throwaway client
            # Remove any timeout from kwargs to avoid conflict
            kwargs = {k: v for k, v in kwargs.items() if k != "timeout"}
            return await client.request(method, url, timeout=httpx.Timeout(timeout), **kwargs)
        return await client.request(method, url, **kwargs)

    async def get(self, url: str, *, timeout: float | None = None, **kw) -> httpx.Response:
        return await self.request("GET", url, timeout=timeout, **kw)

    async def post(self, url: str, *, timeout: float | None = None, **kw) -> httpx.Response:
        return await self.request("POST", url, timeout=timeout, **kw)

    async def stream(self, method: str, url: str, *, timeout: float | None = None, **kwargs) -> httpx.Response:
        """Send a request whose body is read later, for media that must not be buffered."""
        check_url(url, self.allowed)
        client = self._client_for(url)
        request = client.build_request(method, url, **kwargs)
        return await client.send(request, stream=True)

    def clone(self, cookies: dict[str, str] | None = None) -> "EgressClient":
        """A separate client with its own empty cookie jar, so one person's login session never leaks into another
        request. An existing session's cookies can be seeded for a signed-in fetch."""
        copy = EgressClient(self.allowed, timeout=self._timeout, transport=self._transport, proxy=self._proxy)
        if cookies:
            for client in copy._clients():
                client.cookies.update(cookies)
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
        for client in self._clients():
            for cookie in client.cookies.jar:
                if not cookie.name or cookie.value is None:
                    continue
                rank = (bool(cookie.domain), len(cookie.domain or ""), len(cookie.path or ""))
                if cookie.name not in out or rank >= best[cookie.name]:
                    out[cookie.name] = cookie.value
                    best[cookie.name] = rank
        return out

    async def aclose(self) -> None:
        for client in self._clients():
            await client.aclose()
