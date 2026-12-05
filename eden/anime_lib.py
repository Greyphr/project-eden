"""Shared anime parsing logic for internal API and anime bridge.

This module contains common constants, helpers, and HTML parsers used by both
eden/anime.py (internal EgressClient-based) and eden/anime_bridge.py (HTTP service).
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlparse

from .config import ANIME_HOSTS, ANIME_IMAGE_HOSTS, KAA_HOSTS

# ────────────────────────────────────────────── shared constants
# Re-export config constants for convenience
__all__ = [
    "ANIME_HOSTS", "ANIME_IMAGE_HOSTS", "KAA_HOSTS",
    "SLUG", "IMAGE_EXT", "IMAGE_TYPES", "SIZE_SUFFIX", "UA",
    "KAA_PREFIX", "ANIWATCH_PREFIX", "ZOKO_HOST", "MEGA_HOST",
    "KAA_STREAM", "ANIWATCH_BASE", "ANIWATCH_IMAGE_HOSTS", "BRIDGE_IMAGE_HOSTS",
    "ANILIST_URL", "ANILIST_QUERY", "ANILIST_CACHE",
    "KAA_TYPES", "KAA_STATUS", "STREAM_PREFIX",
    "KAA_AUDIO_LANGS", "KAA_EPISODE_PAGE_CAP",
    "KAA_MIRRORS", "BASES", "PROXY", "MAX_REDIRECTS", "REDIRECTS",
    "PUBLIC_HOST_CACHE", "PUBLIC_HOST_TTL", "_BLOCKED_V6",
    "clean", "clean_title", "slug", "path_slug", "number", "year",
    "image_url", "original_image", "classes",
    "CardsParser", "DetailsParser", "EpisodesParser", "PlayersParser",
    "normalize_titles", "normalize_episodes", "paginate",
    "normalize_sources", "normalize_details", "normalize_card_rows",
    "kaa_anime", "kaa_episode", "kaa_episode_session", "kaa_image",
    "kaa_poster", "kaa_snapshot", "kaa_type", "kaa_status",
    "parse_kaa_cards", "parse_kaa_details", "parse_kaa_episodes",
    "kaa_last_page", "kaa_languages", "kaa_episode_page",
    "kaa_all_episodes", "kaa_aniwatch_episodes", "kaa_player_url",
    "astro_unwrap", "parse_cat_player", "kaa_audio", "kaa_stream_url",
    "kaa_page_url", "aniwatch_page_url", "anilist_url", "zoko_player_url",
    "mega_api_url", "sign_stream", "verify_stream", "fetch_kaa_player",
    "kaa_hls_source", "parse_zoko_player", "zoko_audio",
    "decrypt_mega_sources", "fetch_mega_sources", "mega_hls_source",
    "aniwatch_mega_source", "aniwatch_zoko_source", "kaa_aniwatch_source",
    "rewrite_playlist", "playlist_line", "title_key", "title_match_key",
    "title_queries", "merge_cards", "search_cards", "match_kaa_card",
    "parse_aniwatch_cards", "parse_aniwatch_details", "parse_aniwatch_episodes",
    "parse_aniwatch_servers", "parse_details", "parse_episodes", "parse_sources",
    "DEAD_PLAYER_MARKERS", "fetch_player_text", "player_playable",
    "playable_sources", "aniwatch_kaa_source", "fetch_html",
    "fetch_aniwatch_html", "fetch_aniwatch_json", "fetch_kaa_json",
    "anilist_art", "enrich_details", "fetch_image",
    "aw_anime", "aw_anime_session", "aw_episode", "aw_episode_session", "aw_slug",
]

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,299}\Z")
IMAGE_EXT = re.compile(r"\.(?:jpe?g|png|webp)\Z", re.I)
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
SIZE_SUFFIX = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)\Z)", re.I)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# Bridge-specific constants (also used by bridge)
KAA_PREFIX = "kaa-"
ANIWATCH_PREFIX = "aw-"
ZOKO_HOST = "zokoanime.video"
MEGA_HOST = "megaplay.buzz"

KAA_STREAM = re.compile(r"/stream/s-\d+/([A-Za-z0-9_-]{1,80})/(?:sub|dub)\Z")
ANIWATCH_BASE = "https://aniwatchtv.ws"
ANIWATCH_IMAGE_HOSTS = frozenset({"aniwatchtv.ws", "cdn.anipixcdn.co", "s4.anilist.co"} | KAA_HOSTS)
BRIDGE_IMAGE_HOSTS = frozenset({"kickassanime.com.es", "aniwatchtv.ws", "cdn.anipixcdn.co", "s4.anilist.co"} | KAA_HOSTS)

# Additional bridge constants (copied from services/anime_bridge/main.py for shared use)
import os
from urllib.parse import urlparse

KAA_BASE = os.environ.get("KAA_BASE", "https://kaa.lt").strip().rstrip("/")
if urlparse(KAA_BASE).hostname not in KAA_HOSTS:
    KAA_BASE = "https://kaa.lt"
KAA_ORIGIN = "https://krussdomi.com"
ZOKO_ORIGIN = "https://zokoanime.video"
ZOKO_STREAM = re.compile(r"(?:hls\d*\.)?(?:dramahot\.top|drama1\.cfd)\Z")
ZOKO_BLOB = re.compile(r"window\.__P\s*=\s*([\"'])([A-Za-z0-9+/=]+)\1")
ZOKO_KEY = b"otaku-embed-v1"
MEGA_ORIGIN = "https://megaplay.buzz"
MEGA_STREAM = re.compile(r"/stream/s-\d+/([A-Za-z0-9_-]{1,80})/(?:sub|dub)\Z")
MEGA_CDN = re.compile(r"/anime/[a-f0-9]{32}/[a-f0-9]{32}/"
                      r"(?:[A-Za-z0-9._-]{1,160}|(?:subtitles|preview)/[A-Za-z0-9._-]{1,160})\Z")
MEGA_CDN_HOST = re.compile(r"(?:[a-z0-9-]+\.)*(?:nexabloom\.top|distantdaydreams\.org)\Z")
MEGA_SOURCE_KEY = b"i?LMTAx0Q6,:}50U"
MEGA_SOURCE_IV = b"W0;27ToaUpl_P%'c"

ANILIST_URL = "https://graphql.anilist.co"
ANILIST_QUERY = ("query ($search: String) { Media(search: $search, type: ANIME) { "
                 "bannerImage description(asHtml: false) title { english romaji } synonyms "
                 "coverImage { extraLarge large } } }")
ANILIST_CACHE = {}

KAA_TYPES = {
    "tv": "TV", "movie": "Movie", "ova": "OVA", "ona": "ONA", "special": "Special",
    "tv_special": "TV Special", "music": "Music",
}
KAA_STATUS = {
    "finished_airing": "Finished Airing", "currently_airing": "Currently Airing",
    "not_yet_aired": "Not Yet Airing", "upcoming": "Not Yet Airing",
}
STREAM_PREFIX = "kaa-hls:"
KAA_AUDIO_LANGS = ("ja-JP", "en-US", "zh-CN", "zh-TW")
KAA_EPISODE_PAGE_CAP = 80

KAA_MIRRORS = [KAA_BASE] + [f"https://{host}" for host in sorted(KAA_HOSTS) if f"https://{host}" != KAA_BASE]

BASES = []
DEFAULT_BASE = "https://kaa.lt"
ALLOWED_HOST = "kaa.lt"
for item in os.environ.get("ANIME_BASES", os.environ.get("ANIME_BASE", DEFAULT_BASE)).split(","):
    base = item.strip().rstrip("/")
    if base and urlparse(base).hostname == ALLOWED_HOST:
        BASES.append(base)
if not BASES:
    BASES = [DEFAULT_BASE]

PROXY = os.environ.get("OUTBOUND_PROXY", "").strip() or None
MAX_REDIRECTS = 4
REDIRECTS = frozenset({301, 302, 303, 307, 308})
PUBLIC_HOST_CACHE = {}
PUBLIC_HOST_TTL = 60.0

import ipaddress
_BLOCKED_V6 = tuple(ipaddress.ip_network(n) for n in
                    ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"))

PLAYER_RULES = {
    MEGA_HOST: re.compile(r"/stream/s-\d+/[A-Za-z0-9_-]{1,80}/(?:sub|dub)\Z"),
    "www.blogger.com": re.compile(r"/video\.g\Z"),
    ZOKO_HOST: re.compile(r"/stream/mal/\d{1,10}/\d{1,10}/(?:sub|dub)\Z"),
}

# ────────────────────────────────────────────── helper functions
def clean(value: object, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", html.unescape(value)).strip()
    return text[:limit] or None


def clean_title(value: object, limit: int = 200) -> str | None:
    """Clean and truncate a title, removing episode suffixes."""
    text = clean(value, 400) or ""
    text = re.sub(r"\s+(?:Episode|Ep\.?)\s+\d+.*$", "", text, flags=re.I)
    return clean(text, limit)


def slug(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip().lower()
    return raw if SLUG.fullmatch(raw) else None


def path_slug(value: object, allowed_hosts: frozenset[str] = ANIME_HOSTS) -> str | None:
    """Extract slug from a full URL or path, validating the host."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if "://" in raw:
        parts = urlparse(raw)
        if parts.scheme != "https" or parts.hostname not in allowed_hosts:
            return None
        raw = parts.path
    segments = [segment for segment in raw.split("/") if segment]
    return slug(segments[-1]) if segments else None


def number(value: object) -> int | None:
    """Extract a positive integer from a string."""
    text = clean(value, 20) or ""
    found = re.search(r"\d+", text)
    if not found:
        return None
    num = int(found.group())
    return num if 0 < num < 10_000 else None


def year(value: object) -> int | None:
    if isinstance(value, int):
        return value if 1900 <= value <= 2199 else None
    text = clean(value, 40) or ""
    found = re.search(r"(19\d{2}|20\d{2}|21\d{2})", text)
    return int(found.group()) if found else None


def image_url(value: object, hq: bool = False, allowed_hosts: frozenset[str] = ANIME_IMAGE_HOSTS) -> str | None:
    """Validate and return an image URL, optionally as /api/anime/image proxy."""
    if not isinstance(value, str):
        return None
    parts = urlparse(value)
    if (parts.scheme != "https" or parts.hostname not in allowed_hosts
            or not IMAGE_EXT.search(parts.path)
            or parts.username or parts.password or parts.port):
        return None
    if hq:
        return value  # Bridge returns direct URL; internal wraps in /api/anime/image
    return value


def original_image(url: str) -> str | None:
    """Strip WordPress thumbnail suffix (name-247x350.jpg -> name.jpg)."""
    parts = urlparse(url)
    path = SIZE_SUFFIX.sub("", parts.path)
    if path == parts.path and not parts.query:
        return None
    from urllib.parse import urlunparse
    return urlunparse(parts._replace(path=path, query="", fragment=""))


def classes(attrs: list[tuple[str, str | None]]) -> frozenset[str]:
    return frozenset((dict(attrs).get("class") or "").split())


# ────────────────────────────────────────────── HTML parsers (stdlib, no BS4)
class CardsParser(HTMLParser):
    """Parse KAA catalogue cards (bs items)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self._card: dict | None = None
        self._field: str | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        cls = classes(list(attrs.items()))
        name = tag.lower()
        if name == "article" and "bs" in cls:
            self._card = {"href": None, "rel": None, "title": None, "poster": None,
                          "episode": None, "subtitle": None, "headline": None}
        if self._card is None:
            return
        if name == "a" and "tip" in cls:
            self._card["href"] = attrs.get("href")
            self._card["rel"] = attrs.get("rel")
            self._card["title"] = attrs.get("title")
        elif name == "img" and attrs.get("itemprop") == "image":
            self._card["poster"] = attrs.get("src")
        elif name == "span" and "epx" in cls:
            self._field = "episode"
        elif name == "span" and "sb" in cls:
            self._field = "subtitle"
        elif name == "h2" and attrs.get("itemprop") == "headline":
            self._field = "headline"

    def handle_data(self, data):
        if self._card is not None and self._field:
            self._card[self._field] = (self._card.get(self._field) or "") + data

    def handle_endtag(self, tag):
        if self._field and tag.lower() in {"span", "h2"}:
            self._field = None
        if tag.lower() == "article" and self._card is not None:
            self.cards.append(self._card)
            self._card = None


class DetailsParser(HTMLParser):
    """Parse anime detail page (synopsis, genres, status, type, poster, banner)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.data: dict = {"title": None, "synopsis": None, "genres": [], "status": None,
                           "type": None, "poster": None, "banner": None}
        self._field: str | None = None
        self._genre_text = ""
        self._in_genres = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        cls = classes(list(attrs.items()))
        name = tag.lower()
        if name == "img" and attrs.get("itemprop") == "image" and not self.data["poster"]:
            self.data["poster"] = attrs.get("src")
        elif name == "meta" and attrs.get("property") == "og:image" and not self.data["banner"]:
            self.data["banner"] = attrs.get("content")
        elif name == "div" and "genxed" in cls:
            self._in_genres = True
        elif name == "a" and self._in_genres:
            self._field, self._genre_text = "genre", ""
        elif name == "div" and attrs.get("itemprop") == "description":
            self._field = "synopsis"
        elif name == "div" and "status" in cls:
            self._field = "status"
        elif name == "div" and "typez" in cls:
            self._field = "type"
        elif name == "h1" and attrs.get("itemprop") == "name":
            self._field = "title"

    def handle_data(self, data):
        if self._field == "genre":
            self._genre_text += data
        elif self._field:
            self.data[self._field] = (self.data.get(self._field) or "") + data

    def handle_endtag(self, tag):
        name = tag.lower()
        if self._field == "genre" and name == "a":
            genre = clean(self._genre_text, 40)
            if genre and genre not in self.data["genres"]:
                self.data["genres"].append(genre)
            self._field = None
        elif self._field and name in {"div", "h1"}:
            self._field = None
        if name == "div" and self._in_genres:
            self._in_genres = False


class EpisodesParser(HTMLParser):
    """Parse episode list page."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[dict] = []
        self._row: dict | None = None
        self._field: str | None = None
        self._poster: str | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        cls = classes(list(attrs.items()))
        name = tag.lower()
        if name == "img" and attrs.get("itemprop") == "image" and not self._poster:
            self._poster = attrs.get("src")
        if name == "li" and "data-index" in attrs:
            self._row = {"href": None, "number": None, "title": None, "snapshot": self._poster}
        if self._row is None:
            return
        if name == "a" and not self._row["href"]:
            self._row["href"] = attrs.get("href")
        elif name in {"span", "div"} and "epl-num" in cls:
            self._field = "number"
        elif name in {"span", "div", "h3"} and "epl-title" in cls:
            self._field = "title"

    def handle_data(self, data):
        if self._row is not None and self._field:
            self._row[self._field] = (self._row.get(self._field) or "") + data

    def handle_endtag(self, tag):
        if self._field and tag.lower() in {"span", "div", "h3"}:
            self._field = None
        if tag.lower() == "li" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


class PlayersParser(HTMLParser):
    """Parse player page for iframe sources."""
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


# ────────────────────────────────────────────── shared normalizers
def normalize_titles(rows: object, max_items: int = 60) -> list[dict]:
    if isinstance(rows, dict):
        rows = rows.get("results") or rows.get("data") or []
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows[:max_items]:
        if not isinstance(row, dict):
            continue
        session = slug(row.get("session"))
        title = clean_title(row.get("title"))
        if not session or not title:
            continue
        ident = row.get("id")
        yr = year(row.get("year"))
        out.append({"id": ident if isinstance(ident, int) else None, "title": title,
                    "session": session, "year": yr,
                    "type": clean(row.get("type"), 40), "poster": image_url(row.get("poster")),
                    "art": image_url(row.get("poster"), hq=True),
                    "episode": clean(row.get("episode"), 12)})
    return out


def normalize_episodes(rows: object) -> list[dict]:
    if isinstance(rows, dict):
        rows = rows.get("episodes") or rows.get("data") or []
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        session = slug(row.get("session")) or path_slug(row.get("href"))
        num = number(row.get("number"))
        if not session or not num:
            continue
        out.append({"number": num, "title": clean(row.get("title"), 200) or f"Episode {num}",
                    "session": session, "snapshot": image_url(row.get("snapshot"))})
    return out


def paginate(rows: list[dict], page: int, per_page: int = 60, max_page: int = 60) -> dict:
    pages = max(1, min(max_page, -(-len(rows) // per_page)))  # ceil division
    start = (page - 1) * per_page
    return {"episodes": rows[start:start + per_page], "page": page, "last_page": pages}


def normalize_sources(rows: object) -> list[dict]:
    if isinstance(rows, dict):
        rows = rows.get("sources") or rows.get("data") or []
    if not isinstance(rows, list):
        return []
    found: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url")
        if not url:
            continue
        # Convert bridge HLS URL format if needed
        entry = {"url": url, "quality": clean(row.get("quality"), 12),
                 "fansub": clean(row.get("fansub"), 80) or "KickAssAnime",
                 "audio": clean(row.get("audio"), 40) or "Sub", "kind": "hls"}
        subtitles = row.get("subtitles")
        if isinstance(subtitles, list):
            entry["subtitles"] = [{"label": clean(s.get("label"), 40) or "Subtitles",
                                   "lang": clean(s.get("lang"), 12) or "", "url": s.get("url")}
                                  for s in subtitles[:40] if s.get("url")]
        found[url] = entry
    return list(found.values())[:20]


def normalize_details(data: object, ident: str) -> dict:
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        data = {}
    genres = []
    for item in data.get("genres") or []:
        genre = clean(item, 40)
        if genre and genre not in genres:
            genres.append(genre)
    return {"session": ident,
            "title": clean(data.get("title"), 200) or ident,
            "synopsis": clean(data.get("synopsis"), 1200) or "",
            "genres": genres[:8],
            "status": clean(data.get("status"), 40) or "",
            "type": clean(data.get("type"), 40) or "",
            "poster": image_url(data.get("poster")),
            "art": image_url(data.get("poster"), hq=True),
            "banner": image_url(data.get("banner") or data.get("backdrop") or data.get("cover"), hq=True)}


def normalize_card_rows(page_html: str) -> list[dict]:
    parser = CardsParser()
    parser.feed(page_html)
    rows = []
    for card in parser.cards:
        session = path_slug(card.get("href"))
        if not session:
            continue
        rel = clean(card.get("rel"), 20) or ""
        rows.append({"id": int(rel) if rel.isdigit() else None,
                     "session": session,
                     "title": card.get("title") or card.get("headline") or card.get("episode"),
                     "year": card.get("episode") if year(card.get("episode")) else None,
                     "type": clean(card.get("subtitle"), 40),
                     "poster": card.get("poster")})
    return rows