"""Safe reading of arbitrary web pages.

The rest of Eden may only talk to a fixed list of hosts (eden/egress.py). Reading "any page the person or Eden
picks" cannot use a list, so this module is the one deliberate exception, and it is built to be hard to abuse:

- Only http/https on the standard ports. No login inside the link, no numeric addresses, no single-word or
  internal-looking names (localhost, .local, .internal, ...), so Eden's own containers (speaker, caddy) cannot be named.
- The name is resolved here and EVERY address it resolves to must be on the public internet. One private,
  loopback, link-local, carrier-grade-NAT, multicast or reserved address and the whole request is refused.
- The connection goes to the address that was checked (not a second lookup), which closes the DNS-rebinding gap.
  The site name is still sent for TLS, so certificates are verified normally.
- Redirects are followed by hand, at most 4, and every hop goes through all of the checks above again.
- Response size, time and content type are capped (1.5 MB, 15 s, text pages only). No cookies, no proxies.
- The page is reduced to plain text. Scripts, styles and hidden/invisible characters are dropped.
- The result is DATA from a stranger. The tool that wraps this marks it untrusted, which blocks memory writes.

The security decisions all live here and are tested with a fake network. Only `httpx_transport` touches a real network.
"""
from __future__ import annotations

import asyncio
import codecs
import ipaddress
import re
import socket
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

MAX_URL_CHARS = 2048
MAX_BYTES = 1_500_000
MAX_REDIRECTS = 4
TOTAL_TIMEOUT_S = 15.0
DEFAULT_PORTS = {"http": 80, "https": 443}
REDIRECTS = frozenset({301, 302, 303, 307, 308})
TEXT_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain", "text/markdown"})
USER_AGENT = "Mozilla/5.0 (compatible; EdenBot/0.1; personal assistant)"

_BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".intranet", ".lan", ".home", ".home.arpa", ".corp",
                     ".private", ".localdomain", ".docker", ".svc", ".cluster.local")
# IPv6 ranges that can smuggle an IPv4 address (NAT64, 6to4, Teredo): never allowed.
_BLOCKED_V6 = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"))
_TLD = re.compile(r"[a-z][a-z0-9-]*")


class FetchError(Exception):
    """The message is written to be shown to the person (and the model): it never contains internals."""


class ConnectFailed(FetchError):
    """Could not connect to one address; the next address may be tried."""


@dataclass
class Target:
    scheme: str
    host: str
    path: str   # path + query, always starts with '/'

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.host}{self.path}"


@dataclass
class RawResponse:
    status: int
    headers: dict = field(default_factory=dict)   # lower-case keys
    body: bytes = b""
    truncated: bool = False


# (scheme, host, ip, path, max_bytes, want_body) -> RawResponse. want_body(status, headers) says whether to download the body.
Transport = Callable[[str, str, str, str, int, Callable[[int, dict], bool]], Awaitable[RawResponse]]
Resolver = Callable[[str], Awaitable[list]]


# ----------------------------------------------------------------------------- URL and address rules
def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def parse_url(url: str) -> Target:
    url = (url or "").strip()
    if not url or len(url) > MAX_URL_CHARS or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise FetchError("That is not a usable link.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FetchError("That is not a usable link.") from None
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS:
        raise FetchError("Only http and https links can be read.")
    if parts.username is not None or parts.password is not None:
        raise FetchError("Links with a login inside them are not allowed.")
    if port not in (None, DEFAULT_PORTS[scheme]):
        raise FetchError("Only standard web ports are allowed.")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host or _is_ip(host):
        raise FetchError("Please use the website's name, not a numeric address.")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise FetchError("That website name is not valid.") from None
    labels = host.split(".")
    if (len(host) > 253 or len(labels) < 2 or any(not label or len(label) > 63 for label in labels)
            or not _TLD.fullmatch(labels[-1]) or host == "localhost" or host.endswith(_BLOCKED_SUFFIXES)):
        raise FetchError("That does not look like a public website.")
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return Target(scheme, host, path)


def check_ips(addresses) -> list[str]:
    """Return the addresses if ALL of them are public; refuse the request otherwise."""
    if not addresses:
        raise FetchError("I could not find that website.")
    out = []
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(str(raw).split("%")[0])
        except ValueError:
            raise FetchError("I could not find that website.") from None
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if (not ip.is_global or ip.is_multicast
                or (isinstance(ip, ipaddress.IPv6Address) and any(ip in n for n in _BLOCKED_V6))):
            raise FetchError("That address is not on the public internet, so I will not open it.")
        out.append(str(ip))
    return out


async def system_resolver(host: str) -> list:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise FetchError("I could not find that website.") from None
    return sorted({i[4][0] for i in infos})


# ----------------------------------------------------------------------------- text extraction
_DROP = frozenset({"script", "style", "noscript", "template", "svg", "iframe", "object", "embed", "canvas"})
_CHROME = frozenset({"nav", "footer", "aside", "form", "button", "select", "option", "dialog"})
_BLOCK = frozenset({"p", "div", "br", "tr", "section", "article", "header", "blockquote", "pre", "table", "ul", "ol", "dl", "dt", "dd", "figure", "figcaption", "main"})
_HEAD = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


def scrub_text(s: str) -> str:
    """Remove control, invisible (zero-width etc.), private-use and surrogate characters, tidy the whitespace."""
    s = "".join(ch for ch in s if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cs"))
    lines = [" ".join(line.split()) for line in s.replace("\t", " ").split("\n")]
    out, blank = [], 0
    for line in lines:
        if line:
            out.append(line)
            blank = 0
        else:
            blank += 1
            if blank == 1 and out:
                out.append("")
    return "\n".join(out).strip()


class _Extract(HTMLParser):
    def __init__(self, skip: frozenset):
        super().__init__(convert_charrefs=True)
        self.skip, self.depth, self.in_title = skip, 0, False
        self.title, self.parts = "", []

    def handle_starttag(self, tag, attrs):
        if tag in self.skip:
            self.depth += 1
        elif tag == "title":
            self.in_title = True
        elif tag in _HEAD and not self.depth:
            self.parts.append("\n\n# ")
        elif tag == "li" and not self.depth:
            self.parts.append("\n- ")
        elif tag in _BLOCK and not self.depth:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.skip:
            self.depth = max(0, self.depth - 1)
        elif tag == "title":
            self.in_title = False
        elif (tag in _HEAD or tag in _BLOCK or tag == "li") and not self.depth:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.depth:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    """(title, text). First without page chrome (menus, footers, forms). If that leaves almost nothing (for example an
    unclosed <nav>), read again keeping everything except scripts and styles."""
    for skip in (_DROP | _CHROME, _DROP):
        p = _Extract(skip)
        try:
            p.feed(html)
            p.close()
        except Exception:   # malformed markup must never crash a chat
            pass
        text = scrub_text("".join(p.parts))
        if len(text) >= 200 or skip is _DROP:
            return scrub_text(p.title)[:200], text
    return "", ""


def _charset(content_type: str) -> str:
    m = re.search(r"charset=([\w.-]+)", content_type or "", re.I)
    if m:
        try:
            return codecs.lookup(m.group(1)).name
        except LookupError:
            pass
    return "utf-8"


def _cut(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    for sep in ("\n", ". ", " "):
        i = cut.rfind(sep)
        if i > limit * 0.7:
            cut = cut[:i + (1 if sep != " " else 0)]
            break
    return cut.rstrip(), True


# ----------------------------------------------------------------------------- the fetcher
class SafeFetcher:
    def __init__(self, transport: Transport | None = None, resolver: Resolver | None = None, max_bytes: int = MAX_BYTES):
        self.transport = transport or httpx_transport
        self.resolver = resolver or system_resolver
        self.max_bytes = max_bytes

    async def fetch(self, url: str, max_chars: int = 6000) -> dict:
        try:
            return await asyncio.wait_for(self._fetch(url, max_chars), TOTAL_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise FetchError("That page took too long to answer.") from None

    async def _fetch(self, url: str, max_chars: int) -> dict:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            target = parse_url(current)
            ips = check_ips(await self.resolver(target.host))
            raw = await self._get(target, ips)
            if raw.status in REDIRECTS:
                where = raw.headers.get("location", "")
                if not where:
                    raise FetchError("That link redirected nowhere.")
                current = urljoin(target.url, where)   # re-parsed and re-checked from the top of the loop
                continue
            return self._finish(target, raw, max_chars)
        raise FetchError("That link redirected too many times.")

    async def _get(self, t: Target, ips: list) -> RawResponse:
        for ip in ips[:2]:
            try:
                return await self.transport(t.scheme, t.host, ip, t.path, self.max_bytes, self._want_body)
            except ConnectFailed:
                continue   # try the next address (at most two)
        # Always our own fixed wording, never whatever the network layer said: messages must stay free of internals.
        raise FetchError("I could not connect to that website.")

    @staticmethod
    def _content_type(headers: dict) -> str:
        return (headers.get("content-type") or "").split(";")[0].strip().lower()

    def _want_body(self, status: int, headers: dict) -> bool:
        return status < 400 and self._content_type(headers) in TEXT_TYPES

    def _finish(self, t: Target, raw: RawResponse, max_chars: int) -> dict:
        s = raw.status
        if s in (401, 403):
            raise FetchError("That site would not let me read the page (access denied).")
        if s in (404, 410):
            raise FetchError("That page was not found.")
        if s == 429:
            raise FetchError("That site is limiting requests right now. Try again later.")
        if s >= 400 or s < 200:
            raise FetchError(f"That site returned an error ({s}).")
        ct = self._content_type(raw.headers)
        if ct not in TEXT_TYPES:
            raise FetchError(f"That link is {ct or 'an unknown kind of file'}, not a web page I can read.")
        body = raw.body[: self.max_bytes].decode(_charset(raw.headers.get("content-type", "")), errors="replace")
        title, text = ("", scrub_text(body)) if ct in ("text/plain", "text/markdown") else html_to_text(body)
        text, cut = _cut(text, max_chars)
        out = {"url": t.url, "title": title, "text": text, "truncated": cut or raw.truncated}
        if len(text) < 200 and ct not in ("text/plain", "text/markdown"):
            out["note_page"] = "This page has very little readable text. It may need JavaScript, which I cannot run."
        return out


# ----------------------------------------------------------------------------- the only part that touches a network
async def httpx_transport(scheme, host, ip, path, max_bytes, want_body) -> RawResponse:
    """GET `path` from `ip`, presenting `host` for the Host header and TLS (so certificates are checked for the real
    name while the connection goes to the address that was already verified as public). Does not follow redirects, send
    cookies or use proxies, and stops reading at `max_bytes`."""
    import httpx

    netloc = f"[{ip}]" if ":" in ip else ip
    headers = {"Host": host, "User-Agent": USER_AGENT, "Accept": "text/html,text/plain;q=0.9,*/*;q=0.1", "Accept-Language": "en"}
    extensions = {"sni_hostname": host} if scheme == "https" else {}
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=httpx.Timeout(10.0)) as client:
            async with client.stream("GET", f"{scheme}://{netloc}{path}", headers=headers, extensions=extensions) as r:
                hdrs = {k.lower(): v for k, v in r.headers.items()}
                if r.status_code in REDIRECTS or not want_body(r.status_code, hdrs):
                    return RawResponse(r.status_code, hdrs)
                buf, truncated = bytearray(), False
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) > max_bytes:
                        del buf[max_bytes:]
                        truncated = True
                        break
                return RawResponse(r.status_code, hdrs, bytes(buf), truncated)
    except httpx.ConnectError:
        raise ConnectFailed("I could not connect to that website.") from None
    except httpx.HTTPError:
        raise FetchError("I could not load that page.") from None
