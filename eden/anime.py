"""KickAssAnime catalogue and player links, parsed server-side through Eden's egress client."""
from __future__ import annotations

import asyncio
import copy
import html
import logging
import math
import re
import time
from html.parser import HTMLParser
from urllib.parse import quote, urlparse, urlunparse

import httpx

from .config import ANIME_HOSTS, ANIME_IMAGE_HOSTS
from .egress import EgressBlocked, EgressClient

log = logging.getLogger("eden.anime")

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,299}\Z")
STREAM_PREFIX = "kaa-hls:"
STREAM_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,3000}\.[A-Za-z0-9_-]{32,100}\Z")
IMAGE_EXT = re.compile(r"\.(?:jpe?g|png|webp)\Z", re.I)
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
RETRY_DELAY = 0.35
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_HQ_IMAGE_BYTES = 8 * 1024 * 1024   # full-size originals for the banner and detail page
SIZE_SUFFIX = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)\Z)", re.I)  # WordPress thumbnail suffix
MAX_PAGE = 60
MAX_ITEMS = 60
EPISODES_PER_PAGE = 60
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


class AnimeError(Exception):
    """A message that is safe to show in the panel."""


def _text(value: object, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", html.unescape(value)).strip()
    return text[:limit] or None


def _clean_title(value: object, limit: int = 200) -> str | None:
    text = _text(value, 400) or ""
    text = re.sub(r"\s+(?:Episode|Ep\.?)\s+\d+.*$", "", text, flags=re.I)
    return _text(text, limit)


def _slug(value: object) -> str | None:
    raw = value.strip().lower() if isinstance(value, str) else ""
    return raw if SLUG.fullmatch(raw) else None


def _path_slug(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if "://" in raw:
        parts = urlparse(raw)
        if parts.scheme != "https" or parts.hostname not in ANIME_HOSTS:
            return None
        raw = parts.path
    segments = [segment for segment in raw.split("/") if segment]
    return _slug(segments[-1]) if segments else None


def _hls_url(value: object) -> str | None:
    if not isinstance(value, str) or not value.startswith(STREAM_PREFIX):
        return None
    token = value[len(STREAM_PREFIX):]
    if not STREAM_TOKEN.fullmatch(token):
        return None
    return "/api/anime/hls?u=" + quote(token, safe="")


def _subtitle_rows(rows: object) -> list[dict]:
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows[:40]:
        if not isinstance(row, dict):
            continue
        url = _hls_url(row.get("url"))
        if not url:
            continue
        out.append({"label": _text(row.get("label"), 40) or "Subtitles",
                    "lang": _text(row.get("lang"), 12) or "", "url": url})
    return out


def _image_url(value: object, hq: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    parts = urlparse(value)
    if (parts.scheme != "https" or parts.hostname not in ANIME_IMAGE_HOSTS
            or not IMAGE_EXT.search(parts.path)
            or parts.username or parts.password or parts.port):
        return None
    return "/api/anime/image?u=" + quote(value, safe="") + ("&hq=1" if hq else "")


def _original_image(url: str) -> str | None:
    """The full-size upload behind a resized thumbnail (name-247x350.jpg -> name.jpg), or None."""
    parts = urlparse(url)
    path = SIZE_SUFFIX.sub("", parts.path)
    if path == parts.path and not parts.query:
        return None
    return urlunparse(parts._replace(path=path, query="", fragment=""))


def _number(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 0 < value < 10_000 else None
    text = _text(value, 20) or ""
    found = re.search(r"\d+", text)
    if not found:
        return None
    number = int(found.group())
    return number if 0 < number < 10_000 else None


def _year(value: object) -> int | None:
    if isinstance(value, int):
        return value if 1900 <= value <= 2199 else None
    text = _text(value, 40) or ""
    found = re.search(r"(19\d{2}|20\d{2}|21\d{2})", text)
    return int(found.group()) if found else None


def _classes(attrs: list[tuple[str, str | None]]) -> frozenset[str]:
    return frozenset((dict(attrs).get("class") or "").split())


class _Cards(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self.card: dict | None = None
        self.field: str | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = _classes(list(attrs.items()))
        name = tag.lower()
        if name == "article" and "bs" in classes:
            self.card = {"href": None, "rel": None, "title": None, "poster": None,
                         "episode": None, "subtitle": None, "headline": None}
        if self.card is None:
            return
        if name == "a" and "tip" in classes:
            self.card["href"] = attrs.get("href")
            self.card["rel"] = attrs.get("rel")
            self.card["title"] = attrs.get("title")
        elif name == "img" and attrs.get("itemprop") == "image":
            self.card["poster"] = attrs.get("src")
        elif name == "span" and "epx" in classes:
            self.field = "episode"
        elif name == "span" and "sb" in classes:
            self.field = "subtitle"
        elif name == "h2" and attrs.get("itemprop") == "headline":
            self.field = "headline"

    def handle_data(self, data):
        if self.card is not None and self.field:
            self.card[self.field] = (self.card.get(self.field) or "") + data

    def handle_endtag(self, tag):
        if self.field and tag.lower() in {"span", "h2"}:
            self.field = None
        if tag.lower() == "article" and self.card is not None:
            self.cards.append(self.card)
            self.card = None


class _Details(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.data: dict = {"title": None, "synopsis": None, "genres": [], "status": None,
                           "type": None, "poster": None, "banner": None}
        self.field: str | None = None
        self.genre_text = ""
        self.in_genres = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = _classes(list(attrs.items()))
        name = tag.lower()
        if name == "img" and attrs.get("itemprop") == "image" and not self.data["poster"]:
            self.data["poster"] = attrs.get("src")
        elif name == "meta" and attrs.get("property") == "og:image" and not self.data["banner"]:
            self.data["banner"] = attrs.get("content")   # the share picture is often larger than the listing thumbnail
        elif name == "div" and "genxed" in classes:
            self.in_genres = True
        elif name == "a" and self.in_genres:
            self.field, self.genre_text = "genre", ""
        elif name == "div" and attrs.get("itemprop") == "description":
            self.field = "synopsis"
        elif name == "div" and "status" in classes:
            self.field = "status"
        elif name == "div" and "typez" in classes:
            self.field = "type"
        elif name == "h1" and attrs.get("itemprop") == "name":
            self.field = "title"

    def handle_data(self, data):
        if self.field == "genre":
            self.genre_text += data
        elif self.field:
            self.data[self.field] = (self.data.get(self.field) or "") + data

    def handle_endtag(self, tag):
        name = tag.lower()
        if self.field == "genre" and name == "a":
            genre = _text(self.genre_text, 40)
            if genre and genre not in self.data["genres"]:
                self.data["genres"].append(genre)
            self.field = None
        elif self.field and name in {"div", "h1"}:
            self.field = None
        if name == "div" and self.in_genres:
            self.in_genres = False


class _Episodes(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[dict] = []
        self.row: dict | None = None
        self.field: str | None = None
        self.poster: str | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = _classes(list(attrs.items()))
        name = tag.lower()
        if name == "img" and attrs.get("itemprop") == "image" and not self.poster:
            self.poster = attrs.get("src")
        if name == "li" and "data-index" in attrs:
            self.row = {"href": None, "number": None, "title": None, "snapshot": self.poster}
        if self.row is None:
            return
        if name == "a" and not self.row["href"]:
            self.row["href"] = attrs.get("href")
        elif name in {"span", "div"} and "epl-num" in classes:
            self.field = "number"
        elif name in {"span", "div", "h3"} and "epl-title" in classes:
            self.field = "title"

    def handle_data(self, data):
        if self.row is not None and self.field:
            self.row[self.field] = (self.row.get(self.field) or "") + data

    def handle_endtag(self, tag):
        if self.field and tag.lower() in {"span", "div", "h3"}:
            self.field = None
        if tag.lower() == "li" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


class _Players(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sources: list[dict] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = tag.lower()
        if name == "iframe" and attrs.get("src"):
            self.sources.append({"url": attrs["src"], "quality": None})
        elif name == "button" and attrs.get("data-url"):
            self.sources.append({"url": attrs["data-url"], "quality": attrs.get("data-label")})


class AnimeLibrary:
    DETAILS_CACHE_SECONDS = 1800   # 30 min: anime details rarely change
    EPISODES_CACHE_SECONDS = 300   # 5 min: new episodes added occasionally

    def __init__(self, base_url: str, http: EgressClient, enabled: bool = True, bridge_url: str = ""):
        self.base = (base_url or "https://kaa.lt").rstrip("/")
        self.http, self.enabled = http, enabled
        self.bridge = bridge_url.rstrip("/")
        self._details_cache: dict[str, tuple[float, dict]] = {}
        self._episodes_cache: dict[str, tuple[float, dict]] = {}

    def _bases(self) -> list[str]:
        bases = [self.base]
        for host in sorted(ANIME_HOSTS):
            base = "https://" + host
            if base not in bases:
                bases.append(base)
        return bases

    async def _bridge_json(self, path: str, params: dict) -> dict | list:
        for attempt in range(2):
            try:
                r = await self.http.get(self.bridge + path, params=params)
            except (httpx.HTTPError, EgressBlocked):
                if attempt == 0:
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                log.warning("anime bridge %s could not be reached", path)
                raise AnimeError("Anime bridge could not be reached.") from None
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError:
                    raise AnimeError("Anime bridge sent an unreadable reply.") from None
            if r.status_code in RETRY_STATUS and attempt == 0:
                await asyncio.sleep(RETRY_DELAY)
                continue
            detail = None
            try:
                body = r.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                detail = body.get("detail")
            if isinstance(detail, str):
                detail = re.sub(r"\s+", " ", detail).strip()
                if 3 <= len(detail) <= 200:
                    raise AnimeError(detail[0].upper() + detail[1:])
            raise AnimeError(f"Anime bridge refused the request (HTTP {r.status_code}).")
        raise AnimeError("Anime bridge could not be reached.")

    async def _html(self, path: str, params: dict | None = None) -> str:
        if not self.enabled:
            raise AnimeError("Anime is turned off.")
        last = "KickAssAnime could not be reached."
        for base in self._bases():
            headers = {"Accept": "text/html,application/xhtml+xml", "Referer": base + "/", "User-Agent": UA}
            for attempt in range(2):
                try:
                    r = await self.http.get(base + path, params=params, headers=headers)
                except (httpx.HTTPError, EgressBlocked):
                    log.info("anime %s request failed for %s", path, base)
                    r = None
                if r is not None:
                    body = r.text.lstrip()
                    if r.status_code == 200 and ("<html" in body.lower() or "<article" in body.lower()):
                        return r.text[:1_000_000]
                    log.info("anime %s refused/challenged at %s: status=%s", path, base, r.status_code)
                    last = f"KickAssAnime refused the request (HTTP {r.status_code})." if r.status_code != 200 else "KickAssAnime returned an anti-bot page. Try again later."
                    if r.status_code < 500 and r.status_code != 429:
                        break
                if attempt == 0:
                    await asyncio.sleep(RETRY_DELAY)   # 522s are usually brief; give the mirror one more try
        log.warning("anime %s request failed at every mirror: %s", path, last)
        raise AnimeError(last)

    def _titles(self, rows: object) -> list[dict]:
        if isinstance(rows, dict):
            rows = rows.get("results") or rows.get("data") or []
        if not isinstance(rows, list):
            return []
        out = []
        for row in rows[:MAX_ITEMS]:
            if not isinstance(row, dict):
                continue
            session = _slug(row.get("session"))
            title = _clean_title(row.get("title"))
            if not session or not title:
                continue
            ident = row.get("id")
            year = _year(row.get("year"))
            out.append({"id": ident if isinstance(ident, int) else None, "title": title,
                        "session": session, "year": year,
                        "type": _text(row.get("type"), 40), "poster": _image_url(row.get("poster")),
                        "art": _image_url(row.get("poster"), hq=True),
                        "episode": _text(row.get("episode"), 12)})
        return out

    def _episode_rows(self, rows: object) -> list[dict]:
        if isinstance(rows, dict):
            rows = rows.get("episodes") or rows.get("data") or []
        if not isinstance(rows, list):
            return []
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            session = _slug(row.get("session")) or _path_slug(row.get("href"))
            number = _number(row.get("number"))
            if not session or not number:
                continue
            out.append({"number": number, "title": _text(row.get("title"), 200) or f"Episode {number}",
                        "session": session, "snapshot": _image_url(row.get("snapshot"))})
        return out

    def _page(self, rows: list[dict], page: int) -> dict:
        pages = max(1, min(MAX_PAGE, math.ceil(len(rows) / EPISODES_PER_PAGE)))
        start = (page - 1) * EPISODES_PER_PAGE
        return {"episodes": rows[start:start + EPISODES_PER_PAGE], "page": page, "last_page": pages}

    def _sources(self, rows: object) -> list[dict]:
        if isinstance(rows, dict):
            rows = rows.get("sources") or rows.get("data") or []
        if not isinstance(rows, list):
            return []
        found: dict[str, dict] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = _hls_url(row.get("url"))
            if not url:
                continue
            entry = {"url": url, "quality": _text(row.get("quality"), 12),
                     "fansub": _text(row.get("fansub"), 80) or "KickAssAnime",
                     "audio": _text(row.get("audio"), 40) or "Sub", "kind": "hls"}
            subtitles = _subtitle_rows(row.get("subtitles"))
            if subtitles:
                entry["subtitles"] = subtitles
            found[url] = entry
        return list(found.values())[:20]

    async def stream(self, token: str) -> tuple[httpx.Response, str]:
        if not STREAM_TOKEN.fullmatch(token or ""):
            raise AnimeError("That stream link is not valid.")
        if not self.bridge:
            raise AnimeError("Anime streaming needs the anime bridge.")
        for attempt in range(2):
            try:
                r = await self.http.stream("GET", self.bridge + "/hls", params={"u": token})
            except (httpx.HTTPError, EgressBlocked):
                if attempt == 0:
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                log.warning("anime bridge stream could not be reached")
                raise AnimeError("Anime bridge could not be reached.") from None
            if r.status_code == 200:
                ctype = (r.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
                return r, ctype
            await r.aclose()
            if r.status_code in RETRY_STATUS and attempt == 0:
                await asyncio.sleep(RETRY_DELAY)
                continue
            raise AnimeError(f"Anime bridge refused the stream (HTTP {r.status_code}).")
        raise AnimeError("Anime bridge could not be reached.")

    def _details_view(self, data: object, ident: str) -> dict:
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict):
            data = {}
        genres = []
        for item in data.get("genres") or []:
            genre = _text(item, 40)
            if genre and genre not in genres:
                genres.append(genre)
        return {"session": ident,
                "title": _text(data.get("title"), 200) or ident,
                "synopsis": _text(data.get("synopsis"), 1200) or "",
                "genres": genres[:8],
                "status": _text(data.get("status"), 40) or "",
                "type": _text(data.get("type"), 40) or "",
                "poster": _image_url(data.get("poster")),
                "art": _image_url(data.get("poster"), hq=True),
                "banner": _image_url(data.get("banner") or data.get("backdrop") or data.get("cover"), hq=True)}

    def _card_rows(self, page: str) -> list[dict]:
        parser = _Cards()
        parser.feed(page)
        rows = []
        for card in parser.cards:
            session = _path_slug(card.get("href"))
            if not session:
                continue
            rel = _text(card.get("rel"), 20) or ""
            rows.append({"id": int(rel) if rel.isdigit() else None,
                         "session": session,
                         "title": card.get("title") or card.get("headline") or card.get("episode"),
                         "year": card.get("episode") if _year(card.get("episode")) else None,
                         "type": _text(card.get("subtitle"), 40),
                         "poster": card.get("poster")})
        return rows

    async def search(self, query: str, page: int = 1) -> list[dict]:
        if not self.enabled:
            raise AnimeError("Anime is turned off.")
        if self.bridge:
            return self._titles(await self._bridge_json("/search", {"q": query, "page": page}))
        params = {"s": query}
        if page > 1:
            params["paged"] = page
        return self._titles(self._card_rows(await self._html("/", params)))

    AIRING_CACHE_SECONDS = 180   # the airing list barely changes, so reuse it: opening the tab is then instant

    async def airing(self, page: int = 1, refresh: bool = False) -> list[dict]:
        if not self.enabled:
            raise AnimeError("Anime is turned off.")
        cache = self.__dict__.setdefault("_airing_cache", {})
        hit = cache.get(page)
        if hit and not refresh and time.monotonic() - hit[0] < self.AIRING_CACHE_SECONDS:
            return copy.deepcopy(hit[1])
        if self.bridge:
            rows = self._titles(await self._bridge_json("/airing", {"page": page}))
        else:
            params = {"status": "", "type": "", "order": "update", "page": page}
            rows = self._titles(self._card_rows(await self._html("/series/", params)))
        cache[page] = (time.monotonic(), copy.deepcopy(rows))
        return rows

    async def details(self, session: str) -> dict:
        ident = _slug(session)
        if not ident:
            raise AnimeError("That anime link is not valid.")
        if not self.enabled:
            raise AnimeError("Anime is turned off.")
        # Check cache
        hit = self._details_cache.get(ident)
        if hit and time.monotonic() - hit[0] < self.DETAILS_CACHE_SECONDS:
            return copy.deepcopy(hit[1])
        if self.bridge:
            data = self._details_view(await self._bridge_json("/details", {"session": ident}), ident)
        else:
            parser = _Details()
            parser.feed(await self._html(f"/series/{ident}/"))
            data = self._details_view(parser.data, ident)
        self._details_cache[ident] = (time.monotonic(), copy.deepcopy(data))
        return data

    async def episodes(self, session: str, page: int = 1, full: bool = False) -> dict:
        ident = _slug(session)
        if not ident:
            raise AnimeError("That anime link is not valid.")
        if not self.enabled:
            raise AnimeError("Anime is turned off.")
        # Cache full episode list (what the panel requests with all=1)
        if full:
            hit = self._episodes_cache.get(ident)
            if hit and time.monotonic() - hit[0] < self.EPISODES_CACHE_SECONDS:
                return copy.deepcopy(hit[1])
        if self.bridge:
            params = {"session": ident, "page": page}
            if full:
                params["all"] = True
            data = await self._bridge_json("/episodes", params)
            rows = self._episode_rows(data)
            if full:
                result = {"episodes": rows, "page": 1, "last_page": 1}
                self._episodes_cache[ident] = (time.monotonic(), copy.deepcopy(result))
                return result
            last = data.get("last_page") if isinstance(data, dict) else None
            if isinstance(last, int) and last >= 1:   # the bridge already paginated with its own page size
                return {"episodes": rows, "page": page, "last_page": last}
            return self._page(rows, page)
        parser = _Episodes()
        parser.feed(await self._html(f"/series/{ident}/"))
        rows = self._episode_rows(parser.rows)
        if full:
            result = {"episodes": sorted(rows, key=lambda r: r["number"]), "page": 1, "last_page": 1}
            self._episodes_cache[ident] = (time.monotonic(), copy.deepcopy(result))
            return result
        return self._page(rows, page)

    async def episode_list(self, session: str) -> list[dict]:
        """Every episode of a title, oldest first (the page-by-page view is for the panel; Eden wants the latest)."""
        ident = _slug(session)
        if not ident:
            raise AnimeError("That anime link is not valid.")
        if not self.enabled:
            raise AnimeError("Anime is turned off.")
        if self.bridge:
            rows = self._episode_rows(await self._bridge_json(
                "/episodes", {"session": ident, "page": 1, "all": True}))
        else:
            parser = _Episodes()
            parser.feed(await self._html(f"/series/{ident}/"))
            rows = self._episode_rows(parser.rows)
        return sorted(rows, key=lambda r: r["number"])

    async def sources(self, anime_session: str, episode_session: str) -> list[dict]:
        anime_id, episode_id = _slug(anime_session), _slug(episode_session)
        if not anime_id or not episode_id:
            raise AnimeError("That episode link is not valid.")
        if not self.enabled:
            raise AnimeError("Anime is turned off.")
        if self.bridge:
            return self._sources(await self._bridge_json(
                "/sources", {"anime_session": anime_id, "episode_session": episode_id}))
        parser = _Players()
        parser.feed(await self._html(f"/{episode_id}/"))
        return self._sources(parser.sources)

    async def image(self, url: str, hq: bool = False) -> tuple[bytes, str]:
        parts = urlparse(url)
        if (parts.scheme != "https" or parts.hostname not in ANIME_IMAGE_HOSTS
                or not IMAGE_EXT.search(parts.path)
                or parts.username or parts.password or parts.port):
            raise AnimeError("That picture link is not valid.")
        if not self.enabled:
            raise AnimeError("Anime is turned off.")
        original = _original_image(url) if hq else None
        if original:
            try:
                return await self._fetch_image(original, MAX_HQ_IMAGE_BYTES)
            except AnimeError:
                log.info("anime full-size picture unavailable; using the thumbnail")
        return await self._fetch_image(url, MAX_IMAGE_BYTES)

    async def _fetch_image(self, url: str, limit: int) -> tuple[bytes, str]:
        for attempt in range(2):
            try:
                target = self.bridge + "/image" if self.bridge else url
                params = {"u": url} if self.bridge else None
                r = await self.http.get(target, params=params)
            except (httpx.HTTPError, EgressBlocked):
                if attempt == 0:
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                log.warning("anime image request failed")
                raise AnimeError("KickAssAnime could not be reached.") from None
            if r.status_code == 200:
                break
            if r.status_code in RETRY_STATUS and attempt == 0:
                await asyncio.sleep(RETRY_DELAY)
                continue
            raise AnimeError("That picture is no longer available.")
        if r.status_code != 200:
            raise AnimeError("That picture is no longer available.")
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        declared = r.headers.get("content-length", "")
        if ctype not in IMAGE_TYPES or (declared.isdigit() and int(declared) > limit):
            raise AnimeError("That picture is no longer available.")
        body = r.content
        if not body or len(body) > limit:
            raise AnimeError("That picture is no longer available.")
        return body, ctype
