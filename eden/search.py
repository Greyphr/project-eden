"""Pure helpers for web and image search (no network, no framework): shaping Brave results, validating what is
allowed to reach the model and the panel, and the monthly request meter that stops Eden overspending.

Everything in a search result was written by a stranger. It is cleaned and length-limited here, and it only ever
travels as tool DATA (the wrapping tool is marked untrusted), never inside the system prompt.
"""
from __future__ import annotations

import html
import re
import time
from urllib.parse import urlsplit

from .db import Database
from .music import clean

FRESHNESS = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}
_TAG = re.compile(r"<[^>]*>")


def clean_snippet(text, limit: int = 300) -> str:
    """Brave snippets can contain <strong> tags and HTML entities."""
    return clean(html.unescape(_TAG.sub("", text)) if isinstance(text, str) else "", limit)


def safe_page_url(url) -> str:
    """Only plain http(s) links with a real host, no login inside, no whitespace. Anything else becomes ''."""
    if not isinstance(url, str) or len(url) > 600 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return ""
    try:
        p = urlsplit(url)
        host = p.hostname
    except ValueError:
        return ""
    if p.scheme not in ("http", "https") or not host or p.username is not None or p.password is not None:
        return ""
    return url


def shape_web(raw, count: int) -> list[dict]:
    items = ((raw or {}).get("web") or {}).get("results") if isinstance(raw, dict) else None
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        url = safe_page_url(it.get("url"))
        title = clean_snippet(it.get("title"), 120)   # titles can carry <b> tags and entities too
        if not url or not title:
            continue
        row = {"title": title, "url": url, "snippet": clean_snippet(it.get("description"), 320)}
        age = clean(it.get("age"), 40)
        if age:
            row["age"] = age
        out.append(row)
        if len(out) >= count:
            break
    return out


def shape_images(raw, allowed_hosts, count: int) -> tuple[list[dict], set[str]]:
    """Image hits whose thumbnail is served from an allowed host. Returns (items, hosts that were refused).
    Only the thumbnail is ever fetched (by Eden's server, never the person's browser); the original image URL
    is not used."""
    items = (raw or {}).get("results") if isinstance(raw, dict) else None
    allowed = {h.lower() for h in allowed_hosts}
    out, refused = [], set()
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        thumb = (it.get("thumbnail") or {}).get("src") if isinstance(it.get("thumbnail"), dict) else None
        clean_thumb = safe_page_url(thumb)
        if not clean_thumb:
            continue
        p = urlsplit(clean_thumb)
        if p.scheme != "https" or (p.hostname or "").lower() not in allowed:
            refused.add((p.hostname or "?").lower()[:80])
            continue
        page = safe_page_url(it.get("url"))
        out.append({"title": clean(it.get("title"), 100) or "Image", "page_url": page, "thumb_url": clean_thumb})
        if len(out) >= count:
            break
    return out, refused


class UsageMeter:
    """Counts requests to a paid API per calendar month (UTC) and refuses past a hard limit."""

    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _month() -> str:
        return time.strftime("%Y-%m", time.gmtime())

    def try_consume(self, provider: str, limit: int) -> bool:
        """Atomically count one request. False (and nothing counted) if the monthly limit is already reached."""
        if limit <= 0:
            return False
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT INTO api_usage (provider, month, count) VALUES (?,?,1) "
                "ON CONFLICT(provider, month) DO UPDATE SET count = count + 1 WHERE count < ?",
                (provider, self._month(), limit))
            return cur.rowcount == 1

    def used(self, provider: str) -> int:
        with self.db.connect() as c:
            row = c.execute("SELECT count FROM api_usage WHERE provider=? AND month=?", (provider, self._month())).fetchone()
        return row[0] if row else 0
