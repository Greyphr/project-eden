import html
import math
import os
import re
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query, Response

try:
    from curl_cffi.requests import AsyncSession
except Exception:
    AsyncSession = None

DEFAULT_BASE = "https://kickassanime.com.es"
ALLOWED_HOST = "kickassanime.com.es"
PLAYER_HOST = "www.blogger.com"
BASES = []
for item in os.environ.get("ANIME_BASES", os.environ.get("ANIME_BASE", DEFAULT_BASE)).split(","):
    base = item.strip().rstrip("/")
    if base and urlparse(base).hostname == ALLOWED_HOST:
        BASES.append(base)
if not BASES:
    BASES = [DEFAULT_BASE]
PROXY = os.environ.get("OUTBOUND_PROXY", "").strip() or None
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,119}\Z")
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
    if (parts.scheme != "https" or parts.hostname != PLAYER_HOST or parts.path != "/video.g"
            or parts.username or parts.password or parts.port or "token=" not in parts.query):
        return None
    return raw


def image_url(value):
    if not isinstance(value, str):
        return None
    parts = urlparse(value)
    if (parts.scheme != "https" or parts.hostname != ALLOWED_HOST
            or not IMAGE_EXT.search(parts.path)
            or parts.username or parts.password or parts.port):
        return None
    return value


def number(value):
    found = re.search(r"\d+", clean(value, 20) or "")
    if not found:
        return None
    result = int(found.group())
    return result if 0 < result < 10000 else None


def client(base):
    kwargs = {"timeout": 20, "follow_redirects": True,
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
                r = await c.get(base + path, params=params)
            if r.status_code == 200 and "<html" in r.text[:2000].lower():
                html_text = r.text[:1000000]
            else:
                last = r.status_code
        except Exception:
            pass
        if html_text is None and AsyncSession is not None:
            try:
                kwargs = {"impersonate": "chrome", "timeout": 20,
                          "headers": {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Referer": base + "/"}}
                if PROXY:
                    kwargs["proxies"] = {"http": PROXY, "https": PROXY}
                async with AsyncSession(**kwargs) as session:
                    r2 = await session.get(base + path, params=params)
                if r2.status_code == 200 and "<html" in r2.text[:2000].lower():
                    html_text = r2.text[:1000000]
                else:
                    last = r2.status_code
            except Exception:
                pass
        if html_text is not None:
            return html_text
    raise HTTPException(502, f"upstream {last}")


async def fetch_image(url):
    kwargs = {"timeout": 20, "follow_redirects": True, "headers": {"User-Agent": UA, "Referer": DEFAULT_BASE + "/"}}
    if PROXY:
        kwargs["proxy"] = PROXY
    async with httpx.AsyncClient(**kwargs) as c:
        return await c.get(url)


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
        out.append({"url": url, "quality": clean(node.get("data-label"), 12),
                    "fansub": "KickAssAnime", "audio": None})
    return out


@app.get("/health")
async def health():
    return {"ok": True, "bases": BASES}


@app.get("/search")
async def search(q: str = "", page: int = Query(1, ge=1, le=10)):
    params = {"s": q}
    if page > 1:
        params["paged"] = page
    return parse_cards(await fetch_html("/", params))


@app.get("/airing")
async def airing(page: int = Query(1, ge=1, le=10)):
    return parse_cards(await fetch_html("/series/", {"status": "", "type": "", "order": "update", "page": page}))


@app.get("/details")
async def details(session: str):
    ident = slug_from(session)
    if not ident:
        raise HTTPException(400, "invalid anime")
    return parse_details(await fetch_html(f"/series/{ident}/"))


@app.get("/episodes")
async def episodes(session: str, page: int = Query(1, ge=1, le=10)):
    ident = slug_from(session)
    if not ident:
        raise HTTPException(400, "invalid anime")
    rows = parse_episodes(await fetch_html(f"/series/{ident}/"))
    pages = max(1, min(10, math.ceil(len(rows) / EPISODES_PER_PAGE)))
    start = (page - 1) * EPISODES_PER_PAGE
    return {"episodes": rows[start:start + EPISODES_PER_PAGE], "page": page, "last_page": pages}


@app.get("/sources")
async def sources(anime_session: str, episode_session: str):
    if not slug_from(anime_session) or not slug_from(episode_session):
        raise HTTPException(400, "invalid episode")
    result = parse_sources(await fetch_html(f"/{slug_from(episode_session)}/"))
    if not result:
        raise HTTPException(502, "upstream has no player")
    return result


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
