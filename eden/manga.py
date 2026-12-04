"""Mgeko manga catalogue and reader pages, parsed server-side through Eden's egress client."""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlparse

import httpx

from .config import MANGA_HOSTS, MANGA_IMAGE_HOSTS
from .egress import EgressBlocked, EgressClient

log = logging.getLogger("eden.manga")

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,180}\Z")
CHAPTER_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,220}\Z")
IMAGE_EXT = re.compile(r"\.(?:jpe?g|png|webp|gif)(?:\?.*)?\Z", re.I)
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
RETRY_DELAY = 0.35
PAGE_CACHE_SECONDS = 75   # listing / chapter-list pages are reused for this long, so switching tabs is instant
PAGE_CACHE_MAX = 150
PAGE_DIRS = ("/comic/", "/cdn_mangaraw/", "/fastcdn/")
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"})
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 60
RELATIVE_IMAGE_BASE = "https://www.mgeko.cc"
MAX_CHAPTERS = 500
MAX_PAGES = 200
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


class MangaError(Exception):
    """A message that is safe to show in the panel."""


def _text(value: object, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", html.unescape(value)).strip()
    return text[:limit] or None


def _slug(value: object) -> str | None:
    raw = value.strip().lower() if isinstance(value, str) else ""
    return raw if SLUG.fullmatch(raw) else None


def _chapter_slug(value: object) -> str | None:
    raw = value.strip().lower() if isinstance(value, str) else ""
    return raw if CHAPTER_SLUG.fullmatch(raw) else None


def _manga_path(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if "://" in raw:
        parts = urlparse(raw)
        if parts.scheme != "https" or parts.hostname not in MANGA_HOSTS:
            return None
        raw = parts.path
    m = re.search(r"/manga/([^/]+)/?", raw)
    return _slug(m.group(1)) if m else None


def _chapter_path(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if "://" in raw:
        parts = urlparse(raw)
        if parts.scheme != "https" or parts.hostname not in MANGA_HOSTS:
            return None
        raw = parts.path
    m = re.search(r"/reader/en/([^/]+)/?", raw)
    return _chapter_slug(m.group(1)) if m else None


def _image_proxy(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    url = html.unescape(url).strip()
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        # Search and detail pages hand back root-relative covers while the home page uses an absolute
        # imgsrv host. Resolve them against the catalogue origin so the proxy can serve them too.
        url = urljoin(RELATIVE_IMAGE_BASE, url)
    parts = urlparse(url)
    if (parts.scheme != "https" or parts.hostname not in MANGA_IMAGE_HOSTS
            or parts.username or parts.password or parts.port):
        return None
    if not (IMAGE_EXT.search(parts.path) or "/media/manga_covers/" in parts.path or "/avatar/" in parts.path):
        return None
    return "/api/manga/image?u=" + quote(url, safe="")


def _is_page_image(url: str) -> bool:
    """True when an image lives under a reader chapter directory, not site chrome or a cover."""
    parts = urlparse(url)
    if parts.scheme != "https" or parts.hostname not in MANGA_IMAGE_HOSTS:
        return False
    path = parts.path
    if not IMAGE_EXT.search(path) or "/avatar/" in path or "/media/manga_covers/" in path:
        return False
    return any(d in path for d in PAGE_DIRS)


def _chapter_number(slug: str, text: str | None) -> float | None:
    for src in (text or "", slug):
        m = re.search(r"chapter[- ](\d+(?:\.\d+)?)", src, re.I)
        if m:
            try:
                n = float(m.group(1))
                return n if 0 <= n < 100000 else None
            except ValueError:
                pass
    return None


_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
           "sept": 9, "oct": 10, "nov": 11, "dec": 12}
_TIME_RE = re.compile(r"([A-Za-z]+)\.?\s+(\d{1,2}),\s*(\d{4}),?\s*(\d{1,2}):(\d{2})\s*([ap])\.?m\.?", re.I)
_REL_RE = re.compile(r"(\d+)\s*(second|minute|hour|day|week|month|year)s?", re.I)
_REL_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800,
              "month": 2629800, "year": 31557600}


def _chapter_time(value: object) -> float | None:
    """Turn mgeko's `Dec. 3, 2026, 12:35 a.m.` chapter stamp into an epoch timestamp."""
    if not isinstance(value, str):
        return None
    m = _TIME_RE.search(value)
    if not m:
        return None
    month = _MONTHS.get(m.group(1).lower().rstrip("."))
    if not month:
        return None
    try:
        hour = int(m.group(4)) % 12 + (12 if m.group(6).lower() == "p" else 0)
        return datetime(int(m.group(3)), month, int(m.group(2)), hour, int(m.group(5)),
                        tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _relative_seconds(value: object) -> float | None:
    """How old a relative stamp like `Added 5 minutes` or `2 hours ago` is, in seconds."""
    if not isinstance(value, str):
        return None
    total, found = 0.0, False
    for number, unit in _REL_RE.findall(value):
        seconds = _REL_UNITS.get(unit.lower())
        if seconds:
            total += int(number) * seconds
            found = True
    return total if found else None


def _added_at(value: object) -> float | None:
    """Turn a relative `Added 5 minutes` stamp into an approximate epoch timestamp."""
    seconds = _relative_seconds(value)
    return time.time() - seconds if seconds is not None else None


class _MangaCards(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self._href: str | None = None
        self._img: str | None = None
        self._title: str | None = None
        self._in_a = False
        self._a_depth = 0
        self._text: list[str] = []
        self._latest: str | None = None
        self._added_at: float | None = None
        self._in_chapter = False
        self._chapter_buf: list[str] = []
        self._in_stats = False
        self._stats_buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = tag.lower()
        if name == "a":
            href = a.get("href")
            if href and "/manga/" in href and "/all-chapters" not in href:
                if not self._in_a:
                    self._href = href
                    self._img = None
                    self._title = a.get("title")
                    self._text = []
                    self._latest = None
                    self._added_at = None
                    self._in_chapter = False
                    self._in_stats = False
                    self._in_a = True
                    self._a_depth = 1
                    return
            if self._in_a:
                self._a_depth += 1
        if not self._in_a:
            return
        classes = set((a.get("class") or "").split())
        if name == "img":
            self._img = self._img or a.get("data-src") or a.get("src")
        elif name == "h5" and "chapter-title" in classes:
            self._in_chapter, self._chapter_buf = True, []
        elif name == "div" and "novel-stats" in classes:
            self._in_stats, self._stats_buf = True, []

    def handle_data(self, data):
        if not self._in_a:
            return
        self._text.append(data)
        if self._in_chapter:
            self._chapter_buf.append(data)
        if self._in_stats:
            self._stats_buf.append(data)

    def handle_endtag(self, tag):
        if not self._in_a:
            return
        name = tag.lower()
        if name == "h5" and self._in_chapter:
            self._latest = _text(" ".join(self._chapter_buf), 200)
            self._in_chapter = False
        elif name == "div" and self._in_stats:
            self._added_at = _added_at(" ".join(self._stats_buf))
            self._in_stats = False
        if name == "a":
            self._a_depth -= 1
            if self._a_depth <= 0:
                slug = _manga_path(self._href)
                title = _text(self._title, 200) or _text(" ".join(self._text), 200)
                if slug and title:
                    card = {"slug": slug, "title": title, "cover": _image_proxy(self._img)}
                    if self._latest:
                        card["latest_title"] = self._latest
                    if self._added_at is not None:
                        card["added_at"] = self._added_at
                    self.cards.append(card)
                self._in_a = False
                self._href = None


class _MangaDetails(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title: str | None = None
        self.cover: str | None = None
        self.description: str | None = None
        self.genres: list[str] = []
        self._field: str | None = None
        self._buf: list[str] = []
        self._in_desc = False
        self._desc_depth = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = tag.lower()
        classes = set((a.get("class") or "").split())
        if name == "meta" and a.get("property") == "og:image" and not self.cover:
            self.cover = a.get("content")
        if name == "h1" and not self.title:
            self._field = "title"
            self._buf = []
        if name == "img" and not self.cover and ("cover" in " ".join(classes).lower() or "manga" in (a.get("alt") or "").lower()):
            self.cover = a.get("data-src") or a.get("src")
        if name in {"div", "p"} and ("description" in classes or "summary" in classes):
            self._in_desc = True
            self._desc_depth = 1
            self._buf = []
            return
        if self._in_desc and name in {"div", "p"}:
            self._desc_depth += 1
        if name == "a" and "/browse-comics/" in (a.get("href") or ""):
            self._field = "genre"
            self._buf = []

    def handle_data(self, data):
        if self._field or self._in_desc:
            self._buf.append(data)

    def handle_endtag(self, tag):
        name = tag.lower()
        if self._field == "title" and name == "h1":
            self.title = _text(" ".join(self._buf), 200)
            self._field = None
        elif self._field == "genre" and name == "a":
            g = _text(" ".join(self._buf), 40)
            if g and g not in self.genres and g.lower() not in {"manga", "manhwa", "manhua"}:
                self.genres.append(g)
            self._field = None
        if self._in_desc and name in {"div", "p"}:
            self._desc_depth -= 1
            if self._desc_depth <= 0:
                self._in_desc = False
                if not self.description:
                    self.description = _text(" ".join(self._buf), 1200)


class _ChapterList(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[dict] = []
        self._href: str | None = None
        self._in_a = False
        self._a_depth = 0
        self._buf: list[str] = []
        self._released_at: float | None = None
        self._in_time = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = tag.lower()
        if name == "a":
            href = a.get("href")
            if href and "/reader/en/" in href:
                if not self._in_a:
                    self._href = href
                    self._buf = []
                    self._released_at = None
                    self._in_time = False
                    self._in_a = True
                    self._a_depth = 1
                    return
            if self._in_a:
                self._a_depth += 1
        if self._in_a and name == "time":
            classes = set((a.get("class") or "").split())
            if "chapter-update" in classes:
                self._in_time = True
                stamp = _chapter_time(a.get("datetime"))
                if stamp is not None:
                    self._released_at = stamp

    def handle_data(self, data):
        if self._in_a and not self._in_time:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if not self._in_a:
            return
        name = tag.lower()
        if name == "time" and self._in_time:
            self._in_time = False
        if name == "a":
            self._a_depth -= 1
            if self._a_depth <= 0:
                slug = _chapter_path(self._href)
                title = _text(" ".join(self._buf), 200) or (slug or "")
                num = _chapter_number(slug or "", title)
                if slug and all(r["slug"] != slug for r in self.rows):
                    self.rows.append({"slug": slug, "title": title, "number": num,
                                      "released_at": self._released_at})
                self._in_a = False


class _ReaderPages(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pages: list[str] = []
        self.title: str | None = None
        self._in_title = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = tag.lower()
        if name == "title":
            self._in_title = True
            self._buf = []
        if name == "img":
            src = a.get("src") or a.get("data-src") or a.get("data-original")
            if not isinstance(src, str):
                return
            src = html.unescape(src).strip()
            if src.startswith("//"):
                src = "https:" + src
            if _is_page_image(src) and src not in self.pages:
                self.pages.append(src)

    def handle_data(self, data):
        if self._in_title:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "title" and self._in_title:
            self._in_title = False
            self.title = _text(" ".join(self._buf), 200)


class MangaLibrary:
    def __init__(self, base_url: str, http: EgressClient, enabled: bool = True):
        self.base = (base_url or "https://www.mgeko.cc").rstrip("/")
        self.http, self.enabled = http, enabled
        self._page_cache: dict[tuple, tuple[float, str]] = {}

    def clear_cache(self) -> None:
        """Forget saved pages, so the next request asks the manga site again (used by the Refresh button)."""
        self._page_cache.clear()

    async def _html(self, path: str, params: dict | None = None) -> str:
        if not self.enabled:
            raise MangaError("Manga is turned off.")
        key = (path, tuple(sorted((params or {}).items())))
        hit = self._page_cache.get(key)
        if hit and time.monotonic() - hit[0] < PAGE_CACHE_SECONDS and not path.startswith("/reader/"):
            return hit[1]
        text = await self._fetch_html(path, params)
        if not path.startswith("/reader/"):   # chapter pictures are not worth keeping
            if len(self._page_cache) >= PAGE_CACHE_MAX:
                self._page_cache.pop(next(iter(self._page_cache)))
            self._page_cache[key] = (time.monotonic(), text)
        return text

    async def _fetch_html(self, path: str, params: dict | None = None) -> str:
        headers = {"Accept": "text/html,application/xhtml+xml", "Referer": self.base + "/", "User-Agent": UA}
        last_error: BaseException | None = None
        for attempt in range(2):
            try:
                r = await self.http.get(self.base + path, params=params, headers=headers)
            except (httpx.HTTPError, EgressBlocked) as e:
                last_error = e
                if attempt == 0:
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                log.warning("manga %s request failed: %s", path, e)
                raise MangaError(f"Manga source could not be reached: {e}") from None
            body = r.text.lstrip()
            if r.status_code == 200 and "<html" in body.lower():
                return r.text[:1_500_000]
            if r.status_code in RETRY_STATUS and attempt == 0:
                await asyncio.sleep(RETRY_DELAY)
                continue
            raise MangaError(f"Manga source refused the request (HTTP {r.status_code}).")
        # All retries exhausted - include the last error for debugging
        if last_error:
            log.warning("manga %s request failed after retries: %s", path, last_error)
            raise MangaError(f"Manga source could not be reached after retries: {last_error}") from None
        raise MangaError("Manga source could not be reached.")

    async def search(self, query: str, page: int = 1) -> list[dict]:
        if not self.enabled:
            raise MangaError("Manga is turned off.")
        q = _text(query, 120)
        if not q:
            return []
        params = {"search": q}
        if page > 1:
            params["page"] = str(page)
        parser = _MangaCards()
        parser.feed(await self._html("/search/", params))
        out = []
        seen = set()
        for c in parser.cards:
            if c["slug"] in seen:
                continue
            seen.add(c["slug"])
            out.append(c)
            if len(out) >= MAX_ITEMS:
                break
        return out

    async def recent(self, page: int = 1) -> list[dict]:
        if not self.enabled:
            raise MangaError("Manga is turned off.")
        params = {"page": str(page)} if page > 1 else None
        parser = _MangaCards()
        parser.feed(await self._html("/jumbo/manga/", params))
        out: dict[str, dict] = {}
        for c in parser.cards:
            old = out.get(c["slug"])
            # a title can appear twice: featured carousel art, then a richer list row with chapter and time
            if old is None or (not old.get("added_at") and c.get("added_at")):
                out[c["slug"]] = c
        return list(out.values())[:MAX_ITEMS]

    async def details(self, slug: str) -> dict:
        ident = _slug(slug)
        if not ident:
            raise MangaError("That manga link is not valid.")
        parser = _MangaDetails()
        parser.feed(await self._html(f"/manga/{ident}/"))
        title = parser.title or ident
        return {
            "slug": ident,
            "title": title,
            "description": parser.description or "",
            "genres": parser.genres[:12],
            "cover": _image_proxy(parser.cover),
        }

    async def chapters(self, slug: str) -> list[dict]:
        ident = _slug(slug)
        if not ident:
            raise MangaError("That manga link is not valid.")
        parser = _ChapterList()
        parser.feed(await self._html(f"/manga/{ident}/all-chapters/"))
        rows = parser.rows[:MAX_CHAPTERS]
        if not rows:
            # fallback: some pages list chapters on the series page
            parser = _ChapterList()
            parser.feed(await self._html(f"/manga/{ident}/"))
            rows = parser.rows[:MAX_CHAPTERS]
        # mgeko often shows newest first; expose ascending by chapter number when available
        def key(r):
            n = r.get("number")
            return (0, n) if isinstance(n, (int, float)) else (1, r["slug"])
        rows.sort(key=key)
        return rows

    async def pages(self, chapter_slug: str) -> dict:
        ident = _chapter_slug(chapter_slug)
        if not ident:
            raise MangaError("That chapter link is not valid.")
        page_html = await self._html(f"/reader/en/{ident}/")
        parser = _ReaderPages()
        parser.feed(page_html)
        raw_pages = list(parser.pages)
        if not raw_pages:
            # fallback: some reader variants expose image URLs in scripts/attrs not captured by the parser
            for m in re.finditer(r"https://[^\s\"'<>]+", page_html, re.I):
                src = html.unescape(m.group(0)).strip()
                if _is_page_image(src) and src not in raw_pages:
                    raw_pages.append(src)
        pages = []
        for src in raw_pages[:MAX_PAGES]:
            proxied = _image_proxy(src)
            if proxied:
                pages.append(proxied)
        if not pages:
            log.warning("manga reader had no usable pages for %s", ident)
            raise MangaError("No readable pages were found for this chapter.")
        return {"slug": ident, "title": parser.title or ident, "pages": pages}

    async def image(self, url: str) -> tuple[bytes, str]:
        if not isinstance(url, str):
            raise MangaError("That picture link is not valid.")
        raw = url.strip()
        if raw.startswith("//"):
            raw = "https:" + raw
        parts = urlparse(raw)
        if (parts.scheme != "https" or parts.hostname not in MANGA_IMAGE_HOSTS
                or parts.username or parts.password or parts.port):
            raise MangaError("That picture link is not valid.")
        if not (IMAGE_EXT.search(parts.path) or "/media/manga_covers/" in parts.path or "/avatar/" in parts.path):
            raise MangaError("That picture link is not valid.")
        last_error: BaseException | None = None
        for attempt in range(2):
            try:
                r = await self.http.get(raw, headers={"Referer": self.base + "/", "User-Agent": UA})
            except (httpx.HTTPError, EgressBlocked) as e:
                last_error = e
                if attempt == 0:
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                log.warning("manga image request failed: %s", e)
                raise MangaError(f"Manga source could not be reached: {e}") from None
            if r.status_code == 200:
                break
            if r.status_code in RETRY_STATUS and attempt == 0:
                await asyncio.sleep(RETRY_DELAY)
                continue
            raise MangaError("That picture is no longer available.")
        if r.status_code != 200:
            raise MangaError("That picture is no longer available.")
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        declared = r.headers.get("content-length", "")
        if ctype not in IMAGE_TYPES or (declared.isdigit() and int(declared) > MAX_IMAGE_BYTES):
            raise MangaError("That picture is no longer available.")
        body = r.content
        if not body or len(body) > MAX_IMAGE_BYTES:
            raise MangaError("That picture is no longer available.")
        return body, ctype
