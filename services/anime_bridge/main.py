import asyncio
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import math
import os
import re
import socket
import time
from urllib.parse import parse_qs, quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import StreamingResponse

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except Exception:
    Cipher = algorithms = modes = None

try:
    from curl_cffi.requests import AsyncSession
except Exception:
    AsyncSession = None

DEFAULT_BASE = "https://kaa.lt"
ALLOWED_HOST = "kaa.lt"
KAA_HOSTS = frozenset({"kaa.lt", "kaa.si", "kaa.to", "kaa.rs", "kickassanime.cx"})
KAA_BASE = os.environ.get("KAA_BASE", "https://kaa.lt").strip().rstrip("/")
if urlparse(KAA_BASE).hostname not in KAA_HOSTS:
    KAA_BASE = "https://kaa.lt"
KAA_ORIGIN = "https://krussdomi.com"
KAA_PREFIX = "kaa-"
KAA_AUDIO_LANGS = ("ja-JP", "en-US", "zh-CN", "zh-TW")
KAA_EPISODE_PAGE_CAP = 80
ANIWATCH_BASE = "https://aniwatchtv.ws"
ANIWATCH_PREFIX = "aw-"
ZOKO_HOST = "zokoanime.video"
ZOKO_ORIGIN = "https://zokoanime.video"
ZOKO_STREAM = re.compile(r"(?:hls\d*\.)?(?:dramahot\.top|drama1\.cfd)\Z")
ZOKO_BLOB = re.compile(r"window\.__P\s*=\s*([\"'])([A-Za-z0-9+/=]+)\1")
ZOKO_KEY = b"otaku-embed-v1"
MEGA_HOST = "megaplay.buzz"
MEGA_ORIGIN = "https://megaplay.buzz"
MEGA_STREAM = re.compile(r"/stream/s-\d+/([A-Za-z0-9_-]{1,80})/(?:sub|dub)\Z")
MEGA_CDN = re.compile(r"/anime/[a-f0-9]{32}/[a-f0-9]{32}/"
                      r"(?:[A-Za-z0-9._-]{1,160}|(?:subtitles|preview)/[A-Za-z0-9._-]{1,160})\Z")
MEGA_CDN_HOST = re.compile(r"(?:[a-z0-9-]+\.)*(?:nexabloom\.top|distantdaydreams\.org)\Z")
MEGA_SOURCE_KEY = b"i?LMTAx0Q6,:}50U"
MEGA_SOURCE_IV = b"W0;27ToaUpl_P%'c"
IMAGE_HOSTS = frozenset({"kickassanime.com.es", "aniwatchtv.ws", "cdn.anipixcdn.co", "s4.anilist.co"} | KAA_HOSTS)
KAA_MIRRORS = [KAA_BASE] + [f"https://{host}" for host in sorted(KAA_HOSTS) if f"https://{host}" != KAA_BASE]
ANILIST_URL = "https://graphql.anilist.co"
ANILIST_QUERY = ("query ($search: String) { Media(search: $search, type: ANIME) { "
                 "bannerImage description(asHtml: false) title { english romaji } synonyms "
                 "coverImage { extraLarge large } } }")
ANILIST_CACHE = {}
PLAYER_RULES = {
    MEGA_HOST: re.compile(r"/stream/s-\d+/[A-Za-z0-9_-]{1,80}/(?:sub|dub)\Z"),
    "www.blogger.com": re.compile(r"/video\.g\Z"),
    ZOKO_HOST: re.compile(r"/stream/mal/\d{1,10}/\d{1,10}/(?:sub|dub)\Z"),
}
BASES = []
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
_BLOCKED_V6 = tuple(ipaddress.ip_network(n) for n in
                    ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,299}\Z")
STREAM_SECRET = os.urandom(32)
STREAM_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,3000}\.[A-Za-z0-9_-]{32,100}\Z")
IMAGE_EXT = re.compile(r"\.(?:jpe?g|png|webp)\Z", re.I)
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
MAX_IMAGE_BYTES = 8 * 1024 * 1024   # Eden enforces its own, smaller limit for ordinary thumbnails
EPISODES_PER_PAGE = 60
app = FastAPI(title="anime-bridge", docs_url=None, redoc_url=None)


def clean(value, limit=200):
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", html.unescape(value)).strip()
    return text[:limit] or None


def title(value, limit=200):
    text = clean(value, 400) or ""
    text = re.sub(r"\s+(?:Episode|Ep\.?)\s+\d+.*$", "", text, flags=re.I)
    return clean(text, limit)


def slug_from(value):
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if "://" in raw:
        parts = urlparse(raw)
        if parts.scheme != "https" or parts.hostname != ALLOWED_HOST:
            return None
        raw = parts.path
    segments = [segment for segment in raw.split("/") if segment]
    candidate = segments[-1].lower() if segments else ""
    return candidate if SLUG.fullmatch(candidate) else None


def player_url(value):
    if not isinstance(value, str):
        return None
    raw = html.unescape(value).strip()
    parts = urlparse(raw)
    rule = PLAYER_RULES.get(parts.hostname or "")
    if (parts.scheme != "https" or not rule or not rule.fullmatch(parts.path)
            or parts.username or parts.password or parts.port):
        return None
    if parts.hostname == "www.blogger.com" and "token=" not in parts.query:
        return None
    return raw


def image_url(value):
    if not isinstance(value, str):
        return None
    parts = urlparse(value)
    if (parts.scheme != "https" or parts.hostname not in IMAGE_HOSTS
            or not IMAGE_EXT.search(parts.path)
            or parts.username or parts.password or parts.port):
        return None
    return value


def _plain_host_url(value, hosts):
    if not isinstance(value, str):
        return False
    try:
        parts = urlparse(value)
    except ValueError:
        return False
    return (parts.scheme == "https" and (parts.hostname or "").lower() in hosts
            and not parts.username and not parts.password and parts.port is None)


async def _require_public_host(host):
    host = (host or "").lower()
    if not host:
        raise ValueError("missing host")
    now = time.monotonic()
    if PUBLIC_HOST_CACHE.get(host, 0) > now:
        return
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("unresolvable host") from exc
    if not infos:
        raise ValueError("unresolvable host")
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except (ValueError, IndexError):
            raise ValueError("invalid address") from None
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if (not ip.is_global or ip.is_multicast or ip.is_reserved
                or (isinstance(ip, ipaddress.IPv6Address) and any(ip in net for net in _BLOCKED_V6))):
            raise ValueError("not a public address")
    if len(PUBLIC_HOST_CACHE) > 512:
        PUBLIC_HOST_CACHE.clear()
    PUBLIC_HOST_CACHE[host] = now + PUBLIC_HOST_TTL


async def _safe_request(http, method, url, validator, **kwargs):
    """Follow redirects by hand, re-checking every hop against the same URL rule."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not validator(current):
            raise ValueError("unsafe url")
        await _require_public_host(urlparse(current).hostname)
        if method == "GET":
            response = await http.get(current, follow_redirects=False, **kwargs)
        else:
            response = await http.post(current, follow_redirects=False, **kwargs)
        if response.status_code not in REDIRECTS:
            return response
        where = response.headers.get("location")
        if not where:
            return response
        current = urljoin(current, where)
        kwargs.pop("params", None)
        if method == "POST" and response.status_code not in (307, 308):
            method = "GET"
            for key in ("json", "content", "data"):
                kwargs.pop(key, None)
    raise ValueError("too many redirects")


async def _safe_stream(http, url, validator):
    """Like _safe_request, but keeps the body streaming instead of buffering it."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not validator(current):
            raise ValueError("unsafe url")
        await _require_public_host(urlparse(current).hostname)
        response = await http.send(http.build_request("GET", current), stream=True)
        if response.status_code not in REDIRECTS:
            return response
        where = response.headers.get("location")
        await response.aclose()
        if not where:
            raise ValueError("redirect without a location")
        current = urljoin(current, where)
    raise ValueError("too many redirects")


def number(value):
    found = re.search(r"\d+", clean(value, 20) or "")
    if not found:
        return None
    result = int(found.group())
    return result if 0 < result < 10000 else None


def client(base):
    kwargs = {"timeout": 20, "follow_redirects": False,
              "headers": {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Referer": base + "/"}}
    if PROXY:
        kwargs["proxy"] = PROXY
    return httpx.AsyncClient(**kwargs)


async def fetch_html(path, params=None):
    last = 502
    for base in BASES:
        html_text = None
        try:
            async with client(base) as c:
                r = await _safe_request(c, "GET", base + path, kaa_page_url, params=params)
            if r.status_code == 200 and "<html" in r.text[:2000].lower():
                html_text = r.text[:1000000]
            else:
                last = r.status_code
        except Exception:
            pass
        if html_text is None and AsyncSession is not None:
            try:
                kwargs = {"impersonate": "chrome", "timeout": 20, "allow_redirects": False,
                          "headers": {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Referer": base + "/"}}
                if PROXY:
                    kwargs["proxies"] = {"http": PROXY, "https": PROXY}
                async with AsyncSession(**kwargs) as session:
                    r2 = await session.get(base + path, params=params, allow_redirects=False)
                if r2.status_code == 200 and "<html" in r2.text[:2000].lower():
                    html_text = r2.text[:1000000]
                else:
                    last = r2.status_code
            except Exception:
                pass
        if html_text is not None:
            return html_text
    raise HTTPException(502, f"upstream {last}")


async def fetch_aniwatch(path, params=None):
    last = 502
    for attempt in range(2):
        try:
            async with client(ANIWATCH_BASE) as c:
                r = await _safe_request(
                    c, "GET", ANIWATCH_BASE + path, aniwatch_page_url, params=params,
                    headers={"User-Agent": UA, "Accept": "text/html,application/json", "Referer": ANIWATCH_BASE + "/"})
            if r.status_code == 200:
                return r
            last = r.status_code
        except Exception:
            pass
        if AsyncSession is not None:
            try:
                kwargs = {"impersonate": "chrome", "timeout": 20, "allow_redirects": False,
                          "headers": {"User-Agent": UA, "Accept": "text/html,application/json", "Referer": ANIWATCH_BASE + "/"}}
                if PROXY:
                    kwargs["proxies"] = {"http": PROXY, "https": PROXY}
                async with AsyncSession(**kwargs) as session:
                    r2 = await session.get(ANIWATCH_BASE + path, params=params, allow_redirects=False)
                if r2.status_code == 200:
                    return r2
                last = r2.status_code
            except Exception:
                pass
        if last < 500 and last != 429:
            break
        if attempt == 0:
            await asyncio.sleep(0.4)   # Cloudflare 522/524s are often brief
    raise HTTPException(502, "the anime source is temporarily unavailable" if last >= 500 else f"upstream {last}")


async def fetch_aniwatch_html(path, params=None):
    r = await fetch_aniwatch(path, params)
    if "<html" not in r.text[:2000].lower():
        raise HTTPException(502, "upstream returned an anti-bot page")
    return r.text[:1000000]


async def fetch_aniwatch_json(path, params=None):
    r = await fetch_aniwatch(path, params)
    try:
        return r.json()
    except ValueError:
        raise HTTPException(502, "upstream sent an unreadable reply") from None


async def fetch_kaa_json(path, params=None, payload=None):
    last = 502
    for attempt in range(2):
        for base in KAA_MIRRORS:
            try:
                async with client(base) as c:
                    headers = {"User-Agent": UA, "Accept": "application/json", "Referer": base + "/"}
                    if payload is None:
                        r = await _safe_request(c, "GET", base + path, kaa_page_url, params=params, headers=headers)
                    else:
                        r = await _safe_request(c, "POST", base + path, kaa_page_url,
                                                params=params, json=payload, headers=headers)
                if r.status_code == 200:
                    try:
                        return r.json()
                    except ValueError:
                        last = 502
                else:
                    last = r.status_code
            except Exception:
                last = 502
            if last in (403, 404, 429):
                break
        if last in (403, 404, 429) or attempt:
            break
        await asyncio.sleep(0.4)
    if last >= 500:
        raise HTTPException(502, "the anime source is temporarily unavailable")
    raise HTTPException(502, f"upstream {last}")


async def anilist_art(name):
    query = clean(name, 200)
    if not query:
        return None
    if query in ANILIST_CACHE:
        return ANILIST_CACHE[query]
    data = None
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=False,
                                     headers={"User-Agent": UA, "Accept": "application/json"}) as c:
            r = await _safe_request(c, "POST", ANILIST_URL, anilist_url,
                                    json={"query": ANILIST_QUERY, "variables": {"search": query}})
        if r.status_code == 200:
            data = (r.json().get("data") or {}).get("Media") or {}
    except Exception:
        data = None
    out = None
    if isinstance(data, dict):
        cover = data.get("coverImage") or {}
        titles = []
        for value in ((data.get("title") or {}).get("english"), (data.get("title") or {}).get("romaji"),
                      *((data.get("synonyms") or [])[:5])):
            value = clean(value, 200)
            if value and value not in titles:
                titles.append(value)
        out = {"banner": image_url(data.get("bannerImage")),
               "cover": image_url(cover.get("extraLarge")) or image_url(cover.get("large")),
               "titles": titles,
               "description": clean(re.sub(r"<[^>]+>", " ", data.get("description") or ""), 1200)}
    if len(ANILIST_CACHE) < 400:
        ANILIST_CACHE[query] = out
    return out


async def enrich_details(data):
    if not isinstance(data, dict):
        return data
    art = await anilist_art(data.get("title"))
    if not art:
        return data
    cover = art.get("cover")
    if cover:
        data["poster"] = cover
    if art.get("banner"):
        data["banner"] = art["banner"]
    elif cover:
        data["banner"] = cover   # a portrait cover is not a wide banner; keep the panel's backdrop path
    elif not data.get("banner"):
        data["banner"] = data.get("poster")
    if art.get("description") and not data.get("synopsis"):
        data["synopsis"] = art["description"]
    return data



async def fetch_image(url):
    kwargs = {"timeout": 20, "follow_redirects": False, "headers": {"User-Agent": UA, "Referer": DEFAULT_BASE + "/"}}
    if PROXY:
        kwargs["proxy"] = PROXY
    async with httpx.AsyncClient(**kwargs) as c:
        return await _safe_request(c, "GET", url, image_url)


def parse_cards(page):
    soup = BeautifulSoup(page, "html.parser")
    out = []
    for article in soup.select("article.bs"):
        link = article.select_one("a.tip[href]")
        session = slug_from(link.get("href", "")) if link else None
        if not session:
            continue
        image = article.select_one("img[itemprop='image'][src]") or article.select_one("img[src]")
        heading = article.select_one("h2[itemprop='headline']")
        rel = link.get("rel") or ""
        if isinstance(rel, list):
            rel = " ".join(rel)
        episode = article.select_one(".bt .epx")
        subtitle = article.select_one(".bt .sb")
        out.append({"id": int(rel) if rel.isdigit() else None, "session": session,
                    "title": clean(link.get("title")) or clean(heading.get_text(" ", strip=True)) or clean(episode.get_text(" ", strip=True)),
                    "year": None, "type": clean(subtitle.get_text(" ", strip=True), 40),
                    "poster": image.get("src") if image else None})
    return out


def aw_anime(value):
    if not isinstance(value, str) or not value.startswith(ANIWATCH_PREFIX):
        return None
    found = re.fullmatch(r"aw-(\d{1,8})-([a-z0-9][a-z0-9-]{1,119})", value)
    if not found:
        return None
    return int(found.group(1)), found.group(2)


def aw_anime_session(anime_id, slug):
    return f"aw-{anime_id}-{slug}" if anime_id and SLUG.fullmatch(slug or "") else None


def aw_episode(value):
    found = re.fullmatch(r"aw-ep-(\d{1,8})", value) if isinstance(value, str) else None
    return int(found.group(1)) if found else None


def aw_episode_session(episode_id):
    return f"aw-ep-{episode_id}" if episode_id else None


def aw_slug(value):
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if "://" in raw:
        parts = urlparse(raw)
        if parts.scheme != "https" or parts.hostname != urlparse(ANIWATCH_BASE).hostname:
            return None
        raw = parts.path
    segments = [segment for segment in raw.split("/") if segment]
    candidate = segments[-1].lower() if segments else ""
    return candidate if SLUG.fullmatch(candidate) else None


KAA_TYPES = {
    "tv": "TV", "movie": "Movie", "ova": "OVA", "ona": "ONA", "special": "Special",
    "tv_special": "TV Special", "music": "Music",
}
KAA_STATUS = {
    "finished_airing": "Finished Airing", "currently_airing": "Currently Airing",
    "not_yet_aired": "Not Yet Airing", "upcoming": "Not Yet Airing",
}
STREAM_PREFIX = "kaa-hls:"


def kaa_anime(value):
    if not isinstance(value, str) or not value.startswith(KAA_PREFIX):
        return None
    slug = value[len(KAA_PREFIX):]
    return slug if SLUG.fullmatch(slug) else None


def kaa_episode(value):
    found = re.fullmatch(
        r"kaa-([a-z0-9][a-z0-9-]{1,299})-ep-(\d{1,5})-([a-z0-9]{1,32})", value or "")
    if not found:
        return None
    show, number_text, slug = found.groups()
    return show if SLUG.fullmatch(show) else None, int(number_text), slug


def kaa_episode_session(show_slug, number, episode_slug):
    if not SLUG.fullmatch(show_slug or "") or not isinstance(number, int) or not 0 < number < 10000:
        return None
    session = f"kaa-{show_slug}-ep-{number}-{episode_slug}"
    return session if SLUG.fullmatch(session) else None


def kaa_image(kind, ident):
    if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_-]{0,300}", ident):
        return None
    return f"{KAA_BASE}/image/{kind}/{ident}.webp"


def kaa_poster(value):
    return kaa_image("poster", value.get("hq") or value.get("sm")) if isinstance(value, dict) else None


def kaa_snapshot(value):
    return kaa_image("thumbnail", value.get("hq") or value.get("sm")) if isinstance(value, dict) else None


def kaa_type(value):
    return KAA_TYPES.get(str(value or "").lower(), clean(value, 40))


def kaa_status(value):
    return KAA_STATUS.get(str(value or "").lower(), clean(value, 40))


def parse_kaa_cards(payload):
    rows = payload.get("result") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows[:60]:
        if not isinstance(row, dict):
            continue
        slug = row.get("slug")
        if not isinstance(slug, str) or not SLUG.fullmatch(slug):
            continue
        session = KAA_PREFIX + slug
        if not SLUG.fullmatch(session):
            continue
        name = clean(row.get("title_en"), 200) or clean(row.get("title"), 200)
        if not name:
            continue
        year = row.get("year")
        card = {"id": None, "session": session, "title": name,
                "year": year if isinstance(year, int) and 1900 <= year <= 2100 else None,
                "type": kaa_type(row.get("type")), "poster": kaa_poster(row.get("poster"))}
        episode = clean(row.get("episode_string") or row.get("episode_number"), 12)
        if episode:
            card["episode"] = episode
        out.append(card)
    return out


def parse_kaa_details(payload, ident):
    data = payload if isinstance(payload, dict) else {}
    genres = []
    for item in data.get("genres") or []:
        genre = clean(item, 40)
        if genre and genre not in genres:
            genres.append(genre)
    poster = kaa_poster(data.get("poster"))
    return {"session": ident,
            "title": clean(data.get("title_en"), 200) or clean(data.get("title"), 200) or ident,
            "synopsis": clean(data.get("synopsis"), 1200),
            "genres": genres[:8], "status": kaa_status(data.get("status")),
            "type": kaa_type(data.get("type")), "poster": poster, "banner": poster}


def parse_kaa_episodes(payload, show_slug):
    rows = payload.get("result") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        number_value = row.get("episode_number")
        if isinstance(number_value, bool) or not isinstance(number_value, int):
            continue
        if not 0 < number_value < 10000:
            continue
        session = kaa_episode_session(show_slug, number_value, row.get("slug"))
        if not session:
            continue
        name = clean(row.get("title"), 200)
        out.append({"number": number_value, "title": name or f"Episode {number_value}",
                    "session": session, "snapshot": kaa_snapshot(row.get("thumbnail"))})
    return sorted(out, key=lambda row: row["number"])


def kaa_last_page(payload):
    pages = payload.get("pages") if isinstance(payload, dict) else None
    if not isinstance(pages, list):
        return 1
    numbers = [page.get("number") for page in pages if isinstance(page, dict) and isinstance(page.get("number"), int)]
    return max(1, max(numbers)) if numbers else 1


async def kaa_languages(show):
    languages = []
    try:
        details = await fetch_kaa_json(f"/api/show/{show}")
    except HTTPException:
        details = {}
    for language in details.get("locales") or []:
        if isinstance(language, str) and language not in languages:
            languages.append(language)
    for language in KAA_AUDIO_LANGS:
        if language not in languages:
            languages.append(language)
    return languages


async def kaa_episode_page(show, page, languages=None):
    """One page of a KAA show's episodes, trying every audio language it lists."""
    for language in (languages or await kaa_languages(show)):
        try:
            payload = await fetch_kaa_json(f"/api/show/{show}/episodes", {"page": page, "lang": language})
        except HTTPException:
            continue
        rows = parse_kaa_episodes(payload, show)
        if rows:
            return payload, rows
    return {}, []


async def kaa_all_episodes(show):
    languages = await kaa_languages(show)
    payload, rows = await kaa_episode_page(show, 1, languages)
    if not rows:
        return []
    last = min(kaa_last_page(payload), KAA_EPISODE_PAGE_CAP)
    if last > 1:
        semaphore = asyncio.Semaphore(4)   # keep KAA happy instead of firing every page at once

        async def fetch_page(page):
            async with semaphore:
                return await kaa_episode_page(show, page, languages)

        chunks = await asyncio.gather(*(fetch_page(page) for page in range(2, last + 1)),
                                      return_exceptions=True)
        for chunk in chunks:
            if isinstance(chunk, tuple):
                rows.extend(chunk[1])
    seen = set()
    unique = []
    for row in rows:
        if row["session"] in seen:
            continue
        seen.add(row["session"])
        unique.append(row)
    return sorted(unique, key=lambda row: row["number"])


async def kaa_aniwatch_episodes(show):
    """Fallback for KAA titles that have no playable episodes: borrow AniWatch's list for the same title."""
    try:
        details = parse_kaa_details(await fetch_kaa_json(f"/api/show/{show}"), KAA_PREFIX + show)
    except HTTPException:
        return []
    name = details.get("title")
    if not name:
        return []
    art = await anilist_art(name)
    candidates = []
    for value in [name] + ((art or {}).get("titles") or []):
        for query in title_queries(value):
            if query not in candidates:
                candidates.append(query)
    for query in candidates[:6]:
        try:
            cards = parse_aniwatch_cards(await fetch_aniwatch_html("/browse", {"keyword": query, "page": 1}))
        except HTTPException:
            continue
        card = match_kaa_card(cards, query) or match_kaa_card(cards, name)
        found = aw_anime(card.get("session")) if card else None
        if not found:
            continue
        anime_id, _ = found
        try:
            listing = await fetch_aniwatch_json(f"/api/theme/episode/list/{anime_id}")
        except HTTPException:
            continue
        rows = parse_aniwatch_episodes(listing, details.get("poster"))
        if rows:
            return rows
    return []



def kaa_player_url(value):
    if not isinstance(value, str):
        return None
    raw = html.unescape(value).strip()
    parts = urlparse(raw)
    if (parts.scheme != "https" or parts.hostname != "krussdomi.com"
            or parts.path != "/cat-player/player" or parts.username or parts.password or parts.port):
        return None
    ids = parse_qs(parts.query).get("id", [])
    return raw if any(len(item) >= 20 for item in ids) else None


def astro_unwrap(value):
    if isinstance(value, dict):
        return {key: astro_unwrap(item) for key, item in value.items()}
    if isinstance(value, list) and len(value) == 2 and value[0] in (0, 1):
        if value[0] == 0:
            return astro_unwrap(value[1])
        return [astro_unwrap(item) for item in value[1]]
    if isinstance(value, list):
        return [astro_unwrap(item) for item in value]
    return value


def parse_cat_player(page):
    soup = BeautifulSoup(page, "html.parser")
    for node in soup.select("astro-island[props]"):
        try:
            data = astro_unwrap(json.loads(html.unescape(node.get("props") or "")))
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        manifest = kaa_stream_url(data.get("manifest"))
        if not manifest:
            continue
        subtitles = []
        rows = data.get("subtitles")
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                src = kaa_stream_url(row.get("src"))
                if not src:
                    continue
                label = clean(row.get("name"), 40) or "Subtitles"
                lang = clean(row.get("language"), 12) or ""
                if any(item["url"] == src for item in subtitles):
                    continue
                subtitles.append({"label": label, "lang": lang, "url": src})
        return manifest, subtitles[:40]
    return None, []


def kaa_audio(value):
    language = clean(value, 40) or ""
    if language.lower().startswith("en"):
        return "Dub"
    if language.lower() in {"ja-jp", "ja", "jpn"}:
        return "Sub"
    return language or "Sub"


def kaa_stream_url(value):
    if not isinstance(value, str):
        return None
    raw = html.unescape(value).strip()
    parts = urlparse(raw)
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or not host or parts.username or parts.password
            or parts.port is not None):
        return None
    if host in {"hls.krussdomi.com", "subst.krussdomi.com"}:
        return raw
    if re.fullmatch(r"st\d+\.[a-z0-9-]{1,63}\.xyz", host):
        return raw
    if ZOKO_STREAM.fullmatch(host):
        return raw
    if MEGA_CDN.fullmatch(parts.path) and MEGA_CDN_HOST.fullmatch(host):
        return raw
    return None


def kaa_page_url(url):
    return _plain_host_url(url, KAA_HOSTS)


def aniwatch_page_url(url):
    return _plain_host_url(url, {urlparse(ANIWATCH_BASE).hostname or ""})


def anilist_url(url):
    return _plain_host_url(url, {"graphql.anilist.co"})


def zoko_player_url(url):
    return bool(player_url(url)) and urlparse(url).hostname == ZOKO_HOST


def mega_api_url(url):
    return (_plain_host_url(url, {MEGA_HOST})
            and urlparse(url).path == "/stream/getSources")


def sign_stream(url):
    body = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")
    signature = hmac.new(STREAM_SECRET, body.encode("ascii"), hashlib.sha256).digest()
    return body + "." + base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")


def verify_stream(token):
    if not isinstance(token, str) or not STREAM_TOKEN.fullmatch(token):
        return None
    body, signature = token.rsplit(".", 1)
    expected = hmac.new(STREAM_SECRET, body.encode("ascii"), hashlib.sha256).digest()
    expected_text = base64.urlsafe_b64encode(expected).decode("ascii").rstrip("=")
    if not hmac.compare_digest(signature, expected_text):
        return None
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return kaa_stream_url(raw)


async def fetch_kaa_player(url):
    kwargs = {"timeout": 20, "follow_redirects": False,
              "headers": {"User-Agent": UA, "Referer": KAA_BASE + "/", "Accept": "text/html"}}
    if PROXY:
        kwargs["proxy"] = PROXY
    async with httpx.AsyncClient(**kwargs) as c:
        r = await _safe_request(c, "GET", url, kaa_player_url)
    return r.status_code, r.text[:1000000]


async def kaa_hls_source(payload):
    data = payload if isinstance(payload, dict) else {}
    audio = kaa_audio(data.get("language"))
    servers = data.get("servers")
    if not isinstance(servers, list):
        return None
    for server in servers:
        if not isinstance(server, dict):
            continue
        url = kaa_player_url(server.get("src"))
        if not url:
            continue
        try:
            status, page = await fetch_kaa_player(url)
        except Exception:
            continue
        if status != 200:
            continue
        manifest, subtitles = parse_cat_player(page)
        if not manifest:
            continue
        if not audio:
            language = parse_qs(urlparse(url).query).get("ln", [""])[0]
            audio = kaa_audio(language)
        tracks = [{"label": item["label"], "lang": item["lang"],
                   "url": STREAM_PREFIX + sign_stream(item["url"])} for item in subtitles]
        return {"url": STREAM_PREFIX + sign_stream(manifest), "kind": "hls",
                "quality": "Auto", "fansub": "KickAssAnime", "audio": audio,
                "subtitles": tracks}
    return None


def parse_zoko_player(page):
    match = ZOKO_BLOB.search(page or "")
    if not match:
        return None, []
    try:
        blob = match.group(2)
        raw = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True)
        text = bytes(value ^ ZOKO_KEY[index % len(ZOKO_KEY)]
                     for index, value in enumerate(raw)).decode("utf-8")
        data = json.loads(text)
    except ValueError:
        return None, []
    if not raw:
        return None, []
    if not isinstance(data, dict):
        return None, []
    manifest = kaa_stream_url(data.get("src"))
    if not manifest:
        return None, []
    subtitles = []
    rows = data.get("subtitles")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            src = kaa_stream_url(row.get("src"))
            if not src:
                continue
            label = clean(row.get("label"), 40) or clean(row.get("lang"), 12) or "Subtitles"
            lang = clean(row.get("lang"), 12) or ""
            if any(item["url"] == src for item in subtitles):
                continue
            subtitles.append({"label": label, "lang": lang, "url": src})
    return manifest, subtitles[:40]


async def fetch_zoko_player(url):
    kwargs = {"timeout": 20, "follow_redirects": False,
              "headers": {"User-Agent": UA, "Referer": ZOKO_ORIGIN + "/", "Accept": "text/html"}}
    if PROXY:
        kwargs["proxy"] = PROXY
    async with httpx.AsyncClient(**kwargs) as c:
        r = await _safe_request(c, "GET", url, zoko_player_url)
    return r.status_code, r.text[:1000000]


def zoko_audio(url):
    return "Dub" if urlparse(url).path.rstrip("/").endswith("/dub") else "Sub"


async def zoko_hls_source(url, audio=None):
    if not player_url(url) or urlparse(url).hostname != ZOKO_HOST:
        return None
    try:
        status, page = await fetch_zoko_player(url)
    except Exception:
        return None
    if status != 200:
        return None
    manifest, subtitles = parse_zoko_player(page)
    if not manifest:
        return None
    tracks = [{"label": item["label"], "lang": item["lang"],
               "url": STREAM_PREFIX + sign_stream(item["url"])} for item in subtitles]
    return {"url": STREAM_PREFIX + sign_stream(manifest), "kind": "hls",
            "quality": "Auto", "fansub": "ZokoAnime", "audio": audio or zoko_audio(url),
            "subtitles": tracks}


def decrypt_mega_sources(value):
    if not isinstance(value, str) or Cipher is None:
        return None
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        key = (MEGA_SOURCE_KEY + b"\0" * 32)[:32]
        iv = (MEGA_SOURCE_IV + b"\0" * 16)[:16]
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = decryptor.update(raw) + decryptor.finalize()
    except Exception:
        return None
    padding = plain[-1] if plain else 0
    if not 1 <= padding <= 16 or plain[-padding:] != bytes([padding]) * padding:
        return None
    try:
        data = json.loads(plain[:-padding].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


async def fetch_mega_sources(url):
    match = MEGA_STREAM.fullmatch(urlparse(url).path)
    if not match or not player_url(url) or urlparse(url).hostname != MEGA_HOST:
        return None, []
    kwargs = {"timeout": 20, "follow_redirects": False,
              "headers": {"User-Agent": UA, "Referer": url, "Origin": MEGA_ORIGIN,
                          "Accept": "application/json, text/javascript, */*; q=0.01",
                          "X-Requested-With": "XMLHttpRequest"}}
    if PROXY:
        kwargs["proxy"] = PROXY
    try:
        async with httpx.AsyncClient(**kwargs) as c:
            r = await _safe_request(c, "GET", MEGA_ORIGIN + "/stream/getSources", mega_api_url,
                                    params={"id": match.group(1)})
    except Exception:
        return None, []
    if r.status_code != 200:
        return None, []
    try:
        data = r.json()
    except ValueError:
        return None, []
    if not isinstance(data, dict):
        return None, []
    payload = decrypt_mega_sources(data.get("enc"))
    if not payload:
        return None, []
    manifest = kaa_stream_url(payload.get("file"))
    if not manifest:
        return None, []
    subtitles = []
    rows = data.get("tracks")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or row.get("kind") == "thumbnails":
                continue
            src = kaa_stream_url(row.get("file"))
            if not src:
                continue
            label = clean(row.get("label"), 40) or "Subtitles"
            lang = "en" if label.lower().startswith("english") else ""
            if any(item["url"] == src for item in subtitles):
                continue
            subtitles.append({"label": label, "lang": lang, "url": src})
    return manifest, subtitles[:40]


async def mega_hls_source(url, audio=None):
    if not player_url(url) or urlparse(url).hostname != MEGA_HOST:
        return None
    manifest, subtitles = await fetch_mega_sources(url)
    if not manifest:
        return None
    tracks = [{"label": item["label"], "lang": item["lang"],
               "url": STREAM_PREFIX + sign_stream(item["url"])} for item in subtitles]
    return {"url": STREAM_PREFIX + sign_stream(manifest), "kind": "hls",
            "quality": "Auto", "fansub": "MegaPlay",
            "audio": audio or ("Dub" if urlparse(url).path.endswith("/dub") else "Sub"),
            "subtitles": tracks}


async def aniwatch_mega_source(episode_id):
    payload = await fetch_aniwatch_json("/api/theme/episode/servers", {"episodeId": episode_id})
    for server in parse_aniwatch_servers(payload):
        if urlparse(server["url"]).hostname != MEGA_HOST:
            continue
        try:
            result = await mega_hls_source(server["url"], server.get("audio"))
        except Exception:
            continue
        if result:
            return result
    return None


async def aniwatch_zoko_source(episode_id):
    payload = await fetch_aniwatch_json("/api/theme/episode/servers", {"episodeId": episode_id})
    for server in parse_aniwatch_servers(payload):
        if urlparse(server["url"]).hostname != ZOKO_HOST:
            continue
        try:
            result = await zoko_hls_source(server["url"], server.get("audio"))
        except Exception:
            continue
        if result:
            return result
    return None


async def kaa_aniwatch_source(show, number):
    """Resolve a KAA show/episode to the same episode on AniWatch's Zoko HLS."""
    try:
        details = parse_kaa_details(await fetch_kaa_json(f"/api/show/{show}"), f"kaa-{show}")
    except HTTPException:
        return None
    title = details.get("title")
    if not title:
        return None
    for query in title_queries(title):
        try:
            cards = parse_aniwatch_cards(await fetch_aniwatch_html(
                "/browse", {"keyword": query, "page": 1}))
        except HTTPException:
            continue
        card = match_kaa_card(cards, title)
        found = aw_anime(card.get("session")) if card else None
        if not found:
            continue
        anime_id, slug = found
        try:
            listing = await fetch_aniwatch_json(f"/api/theme/episode/list/{anime_id}")
        except HTTPException:
            continue
        wanted = next((row for row in parse_aniwatch_episodes(listing)
                       if row["number"] == number), None)
        episode_id = aw_episode(wanted["session"]) if wanted else None
        if not episode_id:
            continue
        try:
            result = await aniwatch_zoko_source(episode_id)
        except HTTPException:
            result = None
        if not result:
            try:
                result = await aniwatch_mega_source(episode_id)
            except HTTPException:
                result = None
        if result:
            return result
    return None


def rewrite_playlist(page, base):
    out = []
    for line in page.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        if stripped.startswith("#"):
            out.append(re.sub(r'(URI=")([^"]+)(")',
                              lambda m: m.group(1) + playlist_line(m.group(2), base) + m.group(3), line))
        else:
            out.append(playlist_line(stripped, base))
    return "\n".join(out) + "\n"


def playlist_line(value, base):
    raw = html.unescape(value).strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    absolute = urljoin(base, raw)
    if not kaa_stream_url(absolute):
        return value
    return "?u=" + quote(sign_stream(absolute), safe="")


def title_key(value):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def title_match_key(value):
    key = re.sub(r"\b(?:part|season)\s+\d+\b", " ", title_key(value))
    return re.sub(r"\s+", " ", key).strip()


def title_queries(value):
    base = clean(value, 200)
    if not base:
        return []
    out = [base]
    if ":" in base:
        tail = clean(base.split(":", 1)[1], 200)
        if tail and len(title_key(tail)) >= 4:
            out.append(tail)
    unique = []
    for query in out:
        if query not in unique:
            unique.append(query)
    return unique


def merge_cards(primary, secondary):
    out = []
    seen = set()
    for row in list(primary) + list(secondary):
        key = title_key(row.get("title"))
        if key and key not in seen:
            seen.add(key)
            out.append(row)
    return out


def search_cards(aniwatch, kaas):
    return merge_cards(aniwatch, []) if aniwatch else merge_cards([], kaas)


def match_kaa_card(cards, title):
    target = title_key(title)
    if not target:
        return None
    for row in cards:
        if title_key(row.get("title")) == target:
            return row
    folded = title_match_key(title)
    if folded:
        for row in cards:
            if title_match_key(row.get("title")) == folded:
                return row
    for row in cards:
        key = title_key(row.get("title"))
        if key and (key in target or target in key):
            return row
    return None


def parse_aniwatch_cards(page):
    soup = BeautifulSoup(page, "html.parser")
    out = []
    for item in soup.select(".flw-item"):
        poster = item.select_one("a.film-poster-ahref[href]")
        heading = item.select_one(".film-name a[href]")
        link = poster or heading
        slug = aw_slug(link.get("href", "")) if link else None
        anime_id = (poster.get("data-id") if poster else None) or ""
        if not slug or not anime_id.isdigit():
            continue
        image = item.select_one("img.film-poster-img[src]")
        kind = item.select_one(".fdi-item")
        out.append({"id": int(anime_id),
                    "session": aw_anime_session(int(anime_id), slug),
                    "title": clean(heading.get("title") if heading else None)
                    or clean(heading.get_text(" ", strip=True) if heading else None),
                    "year": None,
                    "type": clean(kind.get_text(" ", strip=True), 40) if kind else None,
                    "poster": image.get("src") if image else None})
    return out


def parse_aniwatch_details(page, ident):
    soup = BeautifulSoup(page, "html.parser")
    heading = soup.select_one(".anisc-detail h2.film-name")
    poster = soup.select_one(".anisc-poster img.film-poster-img[src]") or soup.select_one("img.film-poster-img[src]")
    synopsis = soup.select_one(".anisc-info .item-title.w-hide .text") or soup.select_one(".film-description .text")
    info = {}
    for item in soup.select(".anisc-info .item"):
        head = item.select_one(".item-head")
        label = (clean(head.get_text(" ", strip=True), 40) or "").rstrip(":").lower() if head else ""
        if not label:
            continue
        value = clean(item.get_text(" ", strip=True), 2000) or ""
        if value.lower().startswith(label + ":"):
            value = value[len(label) + 1:].strip()
        info[label] = value
    genres = []
    for node in soup.select(".anisc-info .item-list a[title]"):
        name = clean(node.get("title"), 40)
        if name and name not in genres:
            genres.append(name)
    kind = soup.select_one(".film-stats span.item")
    name = None
    if heading:
        link = heading.select_one("a")
        name = clean(link.get("title"), 200) if link else None
        name = name or clean(heading.get_text(" ", strip=True), 200)
    return {"title": name,
            "synopsis": clean(synopsis.get_text(" ", strip=True), 1200) if synopsis else None,
            "genres": genres[:8],
            "status": clean(info.get("status"), 40),
            "type": clean(info.get("type"), 40) or (clean(kind.get_text(" ", strip=True), 40) if kind else None),
            "poster": poster.get("src") if poster else None,
            "session": ident}


def parse_aniwatch_episodes(payload, snapshot=None):
    body = payload.get("html") if isinstance(payload, dict) else None
    if not isinstance(body, str):
        return []
    soup = BeautifulSoup(body, "html.parser")
    out = []
    for link in soup.select("a.ep-item[data-id]"):
        episode_id = link.get("data-id") or ""
        result = number(link.get("data-number"))
        if not episode_id.isdigit() or not result:
            continue
        name = link.select_one(".ep-name")
        label = clean(name.get("title"), 200) if name else None
        label = label or (clean(name.get_text(" ", strip=True), 200) if name else None)
        out.append({"number": result, "title": label or f"Episode {result}",
                    "session": aw_episode_session(int(episode_id)), "snapshot": snapshot})
    return sorted(out, key=lambda row: row["number"])


def parse_aniwatch_servers(payload):
    body = payload.get("html") if isinstance(payload, dict) else None
    if not isinstance(body, str):
        return []
    soup = BeautifulSoup(body, "html.parser")
    out = []
    seen = set()
    for node in soup.select(".server-item[data-hash]"):
        try:
            raw = base64.b64decode(node.get("data-hash") or "", validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        url = player_url(raw)
        if not url or url in seen:
            continue
        seen.add(url)
        parts = urlparse(url)
        audio = "Dub" if (node.get("data-type") or "").lower() == "dub" else "Sub"
        if parts.hostname == "megaplay.buzz":
            fansub = "MegaPlay"
        elif parts.hostname == ZOKO_HOST:
            fansub = "ZokoAnime"
        else:
            fansub = clean(node.get("data-server-name"), 80)
        out.append({"url": url, "quality": None, "fansub": fansub,
                    "audio": audio if parts.hostname in {"megaplay.buzz", ZOKO_HOST} else None})
    return out


def parse_details(page):
    soup = BeautifulSoup(page, "html.parser")
    poster = soup.select_one(".thumbook img[itemprop='image'][src]") or soup.select_one("img[itemprop='image'][src]")
    synopsis = soup.select_one(".synp .entry-content[itemprop='description']") or soup.select_one(".entry-content[itemprop='description']")
    heading = soup.select_one("h1[itemprop='name']") or soup.select_one("h1")
    status = soup.select_one(".status")
    kind = soup.select_one(".typez")
    genres = []
    for node in soup.select(".genxed a[rel='tag']"):
        name = clean(node.get_text(" ", strip=True), 40)
        if name and name not in genres:
            genres.append(name)
    return {"title": title(heading.get_text(" ", strip=True)) if heading else None,
            "synopsis": clean(synopsis.get_text(" ", strip=True), 1200) if synopsis else None,
            "genres": genres[:8],
            "status": clean(status.get_text(" ", strip=True), 40) if status else None,
            "type": clean(kind.get_text(" ", strip=True), 40) if kind else None,
            "poster": poster.get("src") if poster else None}


def parse_episodes(page):
    soup = BeautifulSoup(page, "html.parser")
    poster = soup.select_one(".thumbook img[itemprop='image'][src]") or soup.select_one(".thumb img[src]")
    snapshot = poster.get("src") if poster else None
    out = []
    for link in soup.select("li[data-index] > a[href]"):
        session = slug_from(link.get("href", ""))
        number_node = link.select_one(".epl-num")
        title_node = link.select_one(".epl-title")
        number_text = clean(number_node.get_text(" ", strip=True), 20) if number_node else None
        result = number(number_text)
        if not session or not result:
            continue
        out.append({"number": result,
                    "title": clean(title_node.get_text(" ", strip=True)) or f"Episode {result}",
                    "session": session, "snapshot": snapshot})
    return out


def parse_sources(page):
    soup = BeautifulSoup(page, "html.parser")
    out = []
    seen = set()
    nodes = soup.select("#embed_holder iframe[src], #pembed iframe[src], button.dsu-server[data-url]")
    for node in nodes:
        raw = node.get("src") or node.get("data-url")
        url = player_url(raw)
        if not url or url in seen:
            continue
        seen.add(url)
        host = urlparse(url).hostname
        audio = None
        if host == "megaplay.buzz":
            audio = "Dub" if urlparse(url).path.endswith("/dub") else "Sub"
        out.append({"url": url, "quality": clean(node.get("data-label"), 12),
                    "fansub": "MegaPlay" if host == "megaplay.buzz" else "KickAssAnime", "audio": audio})
    return out


DEAD_PLAYER_MARKERS = (
    "error code: 410",
    "can't find the file you are looking for",
    "couldn't find the file you are looking for",
    "got deleted by the owner",
    "removed due a copyright violation",
)


async def fetch_player_text(url):
    kwargs = {"timeout": 15, "follow_redirects": False,
              "headers": {"User-Agent": UA, "Referer": url}}
    if PROXY:
        kwargs["proxy"] = PROXY
    async with httpx.AsyncClient(**kwargs) as c:
        r = await _safe_request(c, "GET", url, player_url)
    return r.status_code, r.text[:500000]


async def player_playable(url):
    if urlparse(url).hostname != "www.blogger.com":
        return True
    try:
        status, body = await fetch_player_text(url)
    except Exception:
        return False
    text = body.lower()
    if status in {404, 410} or any(marker in text for marker in DEAD_PLAYER_MARKERS):
        return False
    if status != 200:
        return False
    return "videoplayback" in text or "streamingdata" in text or "playabilitystatus" in text


async def playable_sources(rows):
    checks = await asyncio.gather(*(player_playable(row["url"]) for row in rows))
    return [row for row, ok in zip(rows, checks) if ok]


async def aniwatch_kaa_source(anime_id, slug, episode_id):
    """Resolve an AniWatch title/episode to the same title's KAA HLS stream."""
    details = parse_aniwatch_details(await fetch_aniwatch_html(f"/{slug}"), "")
    title = details.get("title")
    if not title:
        return None
    card = None
    for query in title_queries(title):
        payload = await fetch_kaa_json("/api/fsearch", payload={"query": query, "page": 1})
        card = match_kaa_card(parse_kaa_cards(payload), title)
        if card:
            break
    show = kaa_anime(card.get("session")) if card else None
    if not show:
        return None
    listing = await fetch_aniwatch_json(f"/api/theme/episode/list/{anime_id}")
    wanted = next((row for row in parse_aniwatch_episodes(listing)
                   if row["session"] == f"aw-ep-{episode_id}"), None)
    if not wanted:
        return None
    number = wanted["number"]
    page, last = 1, 1
    while page <= last and page <= 30:
        data = await fetch_kaa_json(f"/api/show/{show}/episodes", {"ep": page, "lang": "ja-JP"})
        last = kaa_last_page(data)
        episode = next((row for row in parse_kaa_episodes(data, show) if row["number"] == number), None)
        if episode:
            found = kaa_episode(episode["session"])
            if not found:
                return None
            payload = await fetch_kaa_json(f"/api/show/{show}/episode/ep-{number}-{found[2]}")
            return await kaa_hls_source(payload)
        page += 1
    return None


@app.get("/health")
async def health():
    return {"ok": True, "bases": BASES}


@app.get("/search")
async def search(q: str = "", page: int = Query(1, ge=1, le=10)):
    kaas, last = [], None
    try:
        kaas = parse_kaa_cards(await fetch_kaa_json(
            "/api/fsearch", payload={"query": q, "page": page}))
    except HTTPException as exc:
        last = exc
    if kaas:
        return kaas
    aniwatch = []
    try:
        aniwatch = parse_aniwatch_cards(await fetch_aniwatch_html("/browse", {"keyword": q, "page": page}))
    except HTTPException as exc:
        last = exc
    if not aniwatch and last:
        raise last
    return search_cards(aniwatch, [])


@app.get("/airing")
async def airing(page: int = Query(1, ge=1, le=10)):
    try:
        data = await fetch_kaa_json("/api/home_data")
        rows = parse_kaa_cards(data.get("recent_update") or data.get("trending") or [])
        if rows:
            return rows[:60]
    except HTTPException:
        pass
    try:
        return parse_aniwatch_cards(await fetch_aniwatch_html("/home"))[:60]
    except HTTPException as exc:
        raise HTTPException(502, "upstream has no recent titles") from exc


@app.get("/details")
async def details(session: str):
    found = aw_anime(session)
    if found:
        anime_id, slug = found
        return await enrich_details(parse_aniwatch_details(await fetch_aniwatch_html(f"/{slug}"), session))
    show = kaa_anime(session)
    if show:
        return await enrich_details(parse_kaa_details(await fetch_kaa_json(f"/api/show/{show}"), session))
    ident = slug_from(session)
    if not ident:
        raise HTTPException(400, "invalid anime")
    return await enrich_details(parse_details(await fetch_html(f"/series/{ident}/")))


@app.get("/episodes")
async def episodes(session: str, page: int = Query(1, ge=1, le=100), full: bool = Query(False, alias="all")):
    found = aw_anime(session)
    if found:
        anime_id, slug = found
        data = parse_aniwatch_details(await fetch_aniwatch_html(f"/{slug}"), session)
        payload = await fetch_aniwatch_json(f"/api/theme/episode/list/{anime_id}")
        rows = parse_aniwatch_episodes(payload, data.get("poster"))
        if full:
            return {"episodes": rows, "page": 1, "last_page": 1}
        pages = max(1, math.ceil(len(rows) / EPISODES_PER_PAGE))
        start = (page - 1) * EPISODES_PER_PAGE
        return {"episodes": rows[start:start + EPISODES_PER_PAGE], "page": page, "last_page": pages}
    show = kaa_anime(session)
    if show:
        if full:
            rows = await kaa_all_episodes(show) or await kaa_aniwatch_episodes(show)
            return {"episodes": rows, "page": 1, "last_page": 1}
        payload, rows = await kaa_episode_page(show, page)
        if not rows:
            rows = await kaa_aniwatch_episodes(show)
            pages = max(1, math.ceil(len(rows) / EPISODES_PER_PAGE))
            start = (page - 1) * EPISODES_PER_PAGE
            return {"episodes": rows[start:start + EPISODES_PER_PAGE], "page": page, "last_page": pages}
        return {"episodes": rows, "page": page, "last_page": kaa_last_page(payload)}
    ident = slug_from(session)
    if not ident:
        raise HTTPException(400, "invalid anime")
    rows = parse_episodes(await fetch_html(f"/series/{ident}/"))
    if full:
        return {"episodes": rows, "page": 1, "last_page": 1}
    pages = max(1, math.ceil(len(rows) / EPISODES_PER_PAGE))
    start = (page - 1) * EPISODES_PER_PAGE
    return {"episodes": rows[start:start + EPISODES_PER_PAGE], "page": page, "last_page": pages}


@app.get("/sources")
async def sources(anime_session: str, episode_session: str):
    found = aw_anime(anime_session)
    if found:
        episode_id = aw_episode(episode_session)
        if not episode_id:
            raise HTTPException(400, "invalid episode")
        anime_id, slug = found
        try:
            fallback = await aniwatch_kaa_source(anime_id, slug, episode_id)
        except HTTPException:
            fallback = None
        if fallback:
            return [fallback]
        zoko = await aniwatch_zoko_source(episode_id)
        if zoko:
            return [zoko]
        mega = await aniwatch_mega_source(episode_id)
        if mega:
            return [mega]
        raise HTTPException(502, "this title has no updated stream")
    show = kaa_anime(anime_session)
    if show:
        episode = kaa_episode(episode_session)
        if not episode:
            episode_id = aw_episode(episode_session)   # a KAA title borrowing its AniWatch episode list
            if episode_id:
                zoko = await aniwatch_zoko_source(episode_id)
                if zoko:
                    return [zoko]
                mega = await aniwatch_mega_source(episode_id)
                if mega:
                    return [mega]
            raise HTTPException(400, "invalid episode")
        if episode[0] != show:
            raise HTTPException(400, "invalid episode")
        _, number, slug = episode
        payload = await fetch_kaa_json(f"/api/show/{show}/episode/ep-{number}-{slug}")
        result = await kaa_hls_source(payload)
        if not result:
            result = await kaa_aniwatch_source(show, number)
        if not result:
            raise HTTPException(502, "this title has no updated stream")
        return [result]
    if not slug_from(anime_session) or not slug_from(episode_session):
        raise HTTPException(400, "invalid episode")
    raise HTTPException(410, "this anime link is outdated; search for it again")


def hls_client(url):
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    if host == ZOKO_HOST or ZOKO_STREAM.fullmatch(host):
        origin = ZOKO_ORIGIN
    elif MEGA_CDN.fullmatch(parts.path):
        origin = MEGA_ORIGIN
    else:
        origin = KAA_ORIGIN
    kwargs = {"timeout": httpx.Timeout(30, read=60), "follow_redirects": False,
              "headers": {"User-Agent": UA, "Referer": origin + "/", "Origin": origin,
                          "Accept": "*/*"}}
    if PROXY:
        kwargs["proxy"] = PROXY
    return httpx.AsyncClient(**kwargs)


@app.get("/hls")
async def hls(u: str = ""):
    url = verify_stream(u)
    if not url:
        raise HTTPException(400, "invalid stream")
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8") or path.endswith(".vtt"):
        async with hls_client(url) as c:
            r = await _safe_request(c, "GET", url, kaa_stream_url)
        if r.status_code != 200:
            raise HTTPException(502, f"upstream {r.status_code}")
        if len(r.content) > 5_000_000:
            raise HTTPException(502, "upstream file is too large")
        if path.endswith(".vtt"):
            return Response(r.content, media_type="text/vtt; charset=utf-8",
                            headers={"Cache-Control": "private, max-age=300"})
        page = r.content.decode("utf-8", "replace")
        return Response(rewrite_playlist(page, url), media_type="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "private, max-age=0, no-store"})
    # A segment is streamed, never buffered whole in the bridge.
    client = hls_client(url)
    try:
        upstream = await _safe_stream(client, url, kaa_stream_url)
    except Exception:
        await client.aclose()
        raise HTTPException(502, "upstream unreachable") from None
    if upstream.status_code != 200:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(502, f"upstream {upstream.status_code}")

    headers = {name: upstream.headers[name] for name in
               ("content-length", "accept-ranges", "content-range")
               if upstream.headers.get(name)}

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(body(), media_type=upstream.headers.get("content-type", "application/octet-stream"),
                             headers=headers)


@app.get("/image")
async def image(u: str = ""):
    url = image_url(u)
    if not url:
        raise HTTPException(400, "invalid picture")
    try:
        r = await fetch_image(url)
    except Exception:
        raise HTTPException(502, "upstream unreachable") from None
    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
    declared = r.headers.get("content-length", "")
    if (r.status_code != 200 or ctype not in IMAGE_TYPES
            or (declared.isdigit() and int(declared) > MAX_IMAGE_BYTES)
            or not r.content or len(r.content) > MAX_IMAGE_BYTES):
        raise HTTPException(404, "picture unavailable")
    return Response(content=r.content, media_type=ctype)
