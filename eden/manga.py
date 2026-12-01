"""Mgeko manga catalogue and reader pages, parsed server-side through Eden's egress client."""
from __future__ import annotations

import html
import logging
import re
from html.parser import HTMLParser
from urllib.parse import quote, urlparse

import httpx

from .config import MANGA_HOSTS, MANGA_IMAGE_HOSTS
from .egress import EgressBlocked, EgressClient

log = logging.getLogger("eden.manga")

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,180}\Z")
CHAPTER_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,220}\Z")
IMAGE_EXT = re.compile(r"\.(?:jpe?g|png|webp|gif)(?:\?.*)?\Z", re.I)
PAGE_DIRS = ("/comic/", "/cdn_mangaraw/", "/fastcdn/")
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 60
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
                    self._in_a = True
                    self._a_depth = 1
                    return
            if self._in_a:
                self._a_depth += 1
        if self._in_a and name == "img":
            self._img = self._img or a.get("data-src") or a.get("src")

    def handle_data(self, data):
        if self._in_a:
            self._text.append(data)

    def handle_endtag(self, tag):
        if not self._in_a:
            return
        if tag.lower() == "a":
            self._a_depth -= 1
            if self._a_depth <= 0:
                slug = _manga_path(self._href)
                title = _text(self._title, 200) or _text(" ".join(self._text), 200)
                if slug and title:
                    self.cards.append({"slug": slug, "title": title, "cover": _image_proxy(self._img)})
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

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = tag.lower()
        if name == "a":
            href = a.get("href")
            if href and "/reader/en/" in href:
                if not self._in_a:
                    self._href = href
                    self._buf = []
                    self._in_a = True
                    self._a_depth = 1
                    return
            if self._in_a:
                self._a_depth += 1

    def handle_data(self, data):
        if self._in_a:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if not self._in_a:
            return
        if tag.lower() == "a":
            self._a_depth -= 1
            if self._a_depth <= 0:
                slug = _chapter_path(self._href)
                title = _text(" ".join(self._buf), 200) or (slug or "")
                num = _chapter_number(slug or "", title)
                if slug and all(r["slug"] != slug for r in self.rows):
                    self.rows.append({"slug": slug, "title": title, "number": num})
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

    async def _html(self, path: str, params: dict | None = None) -> str:
        if not self.enabled:
            raise MangaError("Manga is turned off.")
        headers = {"Accept": "text/html,application/xhtml+xml", "Referer": self.base + "/", "User-Agent": UA}
        try:
            r = await self.http.get(self.base + path, params=params, headers=headers)
        except (httpx.HTTPError, EgressBlocked):
            log.warning("manga %s request failed", path)
            raise MangaError("Manga source could not be reached.") from None
        body = r.text.lstrip()
        if r.status_code != 200 or "<html" not in body.lower():
            raise MangaError(f"Manga source refused the request (HTTP {r.status_code}).")
        return r.text[:1_500_000]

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
        out, seen = [], set()
        for c in parser.cards:
            if c["slug"] in seen:
                continue
            seen.add(c["slug"])
            out.append(c)
            if len(out) >= MAX_ITEMS:
                break
        return out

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
        try:
            r = await self.http.get(raw, headers={"Referer": self.base + "/", "User-Agent": UA})
        except (httpx.HTTPError, EgressBlocked):
            log.warning("manga image request failed")
            raise MangaError("Manga source could not be reached.") from None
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
