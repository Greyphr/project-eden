"""Anime release news for the two Home widgets, cached so refreshes stay gentle."""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

from .config import ANIME_NEWS_HOSTS
from .egress import EgressClient

log = logging.getLogger("eden.anime_news")

ANIMESCHEDULE_RSS = "https://animeschedule.net/subrss.xml"
LIVECHART_SCHEDULE = "https://www.livechart.me/schedule"
CACHE_SECONDS = 600
MAX_ITEMS = 20
MAX_BYTES = 2_000_000
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")


def _text(value: str, limit: int) -> str:
    clean = html.unescape(TAG_RE.sub(" ", value or "")).replace("\ufffd", " ")
    return SPACE_RE.sub(" ", clean).strip()[:limit]


def _link(value: str, base: str) -> str:
    try:
        url = urljoin(base, (value or "").strip())
        parts = urlparse(url)
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.hostname not in ANIME_NEWS_HOSTS:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    netloc = parts.hostname if not port or port == 443 else f"{parts.hostname}:{port}"
    return parts._replace(scheme="https", netloc=netloc).geturl()[:1000]


def _date(value: str) -> str:
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _stamp(value: str) -> str:
    try:
        seconds = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return ""
    if seconds <= 0:
        return ""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


class _LiveChartParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        self.current: dict | None = None
        self.capture = ""
        self.timestamp = ""
        self.full = False

    def _finish(self) -> None:
        item, self.current = self.current, None
        self.capture = ""
        if not item or self.full:
            return
        title = _text(item.get("title", "") or item.get("fallback", ""), 180)
        url = item.get("url", "")
        if not title or not url:
            return
        self.items.append({
            "title": title,
            "url": url,
            "summary": _text(item.get("label", ""), 160),
            "published": item.get("published", ""),
        })
        if len(self.items) >= MAX_ITEMS:
            self.full = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        classes = set(values.get("class", "").split())
        if tag == "div" and "lc-timetable-timeslot" in classes:
            self.timestamp = values.get("data-timestamp", "")
        if tag == "div" and "lc-timetable-anime-block" in classes:
            self._finish()
            if self.full:
                return
            self.current = {
                "title": "",
                "fallback": values.get("data-anime-item-english-title", ""),
                "url": "",
                "label": "",
                "published": _stamp(self.timestamp),
            }
        if self.current is None or self.full:
            return
        if tag == "a" and "lc-timetable-anime-block__title" in classes:
            self.capture = "title"
            self.current["url"] = _link(values.get("href", ""), LIVECHART_SCHEDULE)
        elif tag == "a" and "lc-timetable-anime-block__label" in classes:
            self.capture = "label"
        elif tag == "time" and values.get("datetime") and not self.current["published"]:
            try:
                self.current["published"] = datetime.fromisoformat(
                    values["datetime"]).astimezone(timezone.utc).isoformat()
            except ValueError:
                pass

    def handle_data(self, data: str) -> None:
        if self.current is not None and self.capture and not self.full:
            self.current[self.capture] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self.capture = ""

    def close(self) -> None:
        super().close()
        self._finish()


def parse_animeschedule(body: str) -> list[dict]:
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as e:
        raise ValueError("AnimeSchedule returned an unreadable feed.") from e
    channel = root.find("channel") if root.tag.lower() == "rss" else root
    if channel is None:
        raise ValueError("AnimeSchedule returned an unreadable feed.")
    items = []
    for node in channel.findall("item"):
        title = _text(node.findtext("title") or "", 180)
        url = _link(node.findtext("link") or "", "https://animeschedule.net")
        if not title or not url:
            continue
        items.append({
            "title": title,
            "url": url,
            "summary": _text(node.findtext("description") or "", 280),
            "published": _date(node.findtext("pubDate") or ""),
        })
        if len(items) >= MAX_ITEMS:
            break
    return items


def parse_livechart(body: str) -> list[dict]:
    parser = _LiveChartParser()
    parser.feed(body)
    parser.close()
    return parser.items[:MAX_ITEMS]


class AnimeNews:
    def __init__(self, http: EgressClient, enabled: bool = True):
        self.http = http
        self.enabled = enabled
        self._cache: dict[str, tuple[float, list[dict]]] = {}

    async def all(self, force: bool = False) -> dict:
        rss, live = await asyncio.gather(
            self._source("animeschedule", ANIMESCHEDULE_RSS, parse_animeschedule,
                         "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8", force),
            self._source("livechart", LIVECHART_SCHEDULE, parse_livechart, "text/html", force),
        )
        return {"animeschedule": rss, "livechart": live}

    async def _source(self, key: str, url: str, parser, accept: str, force: bool) -> dict:
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached and not force and now - cached[0] < CACHE_SECONDS:
            return {"items": cached[1]}
        try:
            response = await self.http.get(url, headers={"accept": accept})
            if response.status_code != 200:
                raise ValueError(f"Upstream returned {response.status_code}.")
            if len(response.content) > MAX_BYTES:
                raise ValueError("Upstream response is too large.")
            items = parser(response.text)[:MAX_ITEMS]
        except Exception as e:
            log.warning("anime news %s failed: %s", key, type(e).__name__)
            return {"items": [], "error": "Could not load this source right now."}
        self._cache[key] = (now, items)
        return {"items": items}
