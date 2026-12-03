"""Sign in to mgeko through Eden so a person's saved bookmarks can be imported.

Eden never stores the password: it exchanges the credentials once for the site's session cookies, keeps those
encrypted in the vault, and every signed-in fetch runs on a cloned egress client with its own cookie jar."""

from __future__ import annotations

import html
import json
import logging
import re
import time
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

from .egress import EgressBlocked, EgressClient
from .manga import (_MangaCards, _chapter_path, _chapter_time, _image_proxy, _manga_path,
                    _text)

log = logging.getLogger("eden.mgeko")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
MAX_BOOKMARKS = 120
SESSION_NAME = "mgeko_session"
BOOKMARK_PATHS = ("/portal/bookmark/", "/portal/bookmarks/", "/portal/api/bookmarks/", "/bookmarks/",
                  "/portal/library/", "/portal/reading-list/", "/portal/favorites/")
HOSTS = ("www.mgeko.cc", "mgeko.cc")
CSRF_RE = re.compile(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', re.I)
ANCHOR_RE = re.compile(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.I | re.S)
MANGA_ID_RE = re.compile(r"manga[_-]?id['\"]?\s*[:=]\s*(\d+)", re.I)
BOOKMARK_ADD = "/api/v1/addbookmark/"
BOOKMARK_REMOVE = "/api/v1/bookmarkremovel/"
WORDS = ("bookmark", "reading list", "library", "favorite", "favourite", "my list")
HISTORY_PATHS = ("/portal/bookmark/", "/portal/history/", "/portal/reading-history/", "/portal/read-history/",
                 "/portal/recent/", "/portal/recently-read/", "/portal/continue-reading/", "/history/",
                 "/reading-history/")
HISTORY_WORDS = ("reading history", "continue reading", "recently read", "history")
MAX_HISTORY = 120


class MgekoAuthError(Exception):
    pass


class _HistoryRows(HTMLParser):
    """Read the "continue reading" cards on an mgeko panel page, pairing each chapter with its title card."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self.reads: list[dict] = []
        self._mode: str | None = None
        self._depth = 0
        self._href: str | None = None
        self._title: str | None = None
        self._img: str | None = None
        self._buf: list[str] = []
        self._released_at: float | None = None
        self._in_time = False
        self._seq = 0

    def _start(self, kind: str, href: str, title: str | None, released_at: float | None = None) -> None:
        self._mode, self._depth = kind, 1
        self._href, self._title, self._img = href, title, None
        self._buf, self._released_at, self._in_time = [], released_at, False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = tag.lower()
        if name == "a":
            href = a.get("href") or ""
            if not self._mode:
                if "/reader/en/" in href:
                    self._start("read", href, a.get("title"))
                    return
                if "/manga/" in href and "/all-chapters" not in href:
                    self._start("card", href, a.get("title"))
                    return
            if self._mode:
                self._depth += 1
        if not self._mode:
            return
        if self._mode == "card" and name == "img":
            self._img = self._img or a.get("data-src") or a.get("src")
        elif self._mode == "read" and name == "time":
            self._in_time = True
            stamp = _chapter_time(a.get("datetime"))
            if stamp is not None:
                self._released_at = stamp

    def handle_data(self, data):
        if self._mode and not self._in_time:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if not self._mode:
            return
        name = tag.lower()
        if name == "time" and self._in_time:
            self._in_time = False
            return
        if name == "a":
            self._depth -= 1
            if self._depth > 0:
                return
            if self._mode == "read":
                chapter = _chapter_path(self._href)
                title = _text(" ".join(self._buf), 200) or (chapter or "")
                if chapter:
                    self.reads.append({"chapter": chapter, "title": title,
                                       "released_at": self._released_at, "seq": self._seq})
                    self._seq += 1
            else:
                slug = _manga_path(self._href)
                title = _text(self._title, 200) or _text(" ".join(self._buf), 200)
                if slug and title:
                    self.cards.append({"slug": slug, "title": title, "cover": _image_proxy(self._img),
                                       "seq": self._seq})
                    self._seq += 1
            self._mode = None


def _history_rows(page: str) -> list[dict]:
    parser = _HistoryRows()
    parser.feed(page)
    cards = {c["slug"]: c for c in parser.cards}
    out, seen = [], set()
    for read in parser.reads:
        chapter = read["chapter"]
        slug = chapter.split("-chapter-", 1)[0]
        card = cards.get(slug)
        if card is None:
            before = [c for c in parser.cards if c["seq"] < read["seq"]]
            card = before[-1] if before else None
        if not card or card["slug"] in seen:
            continue
        seen.add(card["slug"])
        out.append({"slug": card["slug"], "title": card["title"], "cover": card["cover"],
                    "chapter": chapter, "chapter_title": read["title"],
                    "read_at": read["released_at"] or 0})
        if len(out) >= MAX_HISTORY:
            break
    return out


class MgekoAccount:
    def __init__(self, base_url: str, http: EgressClient, db, vault, enabled: bool = True):
        self.base = (base_url or "https://www.mgeko.cc").rstrip("/")
        self.http, self.db, self.vault = http, db, vault
        self.enabled = enabled

    # ---- the encrypted session cookie jar ----------------------------------------------------------------
    def _save(self, user_id: int, cookies: dict[str, str]) -> None:
        token = self.vault.encrypt(json.dumps(cookies))
        with self.db.tx() as c:
            c.execute("INSERT INTO vault (user_id, name, value_enc) VALUES (?,?,?) "
                      "ON CONFLICT(user_id, name) DO UPDATE SET value_enc=excluded.value_enc",
                      (user_id, SESSION_NAME, token))

    def _load(self, user_id: int) -> dict[str, str] | None:
        with self.db.connect() as c:
            row = c.execute("SELECT value_enc FROM vault WHERE user_id=? AND name=?",
                            (user_id, SESSION_NAME)).fetchone()
        if not row:
            return None
        try:
            data = json.loads(self.vault.decrypt(row["value_enc"]))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def signed_in(self, user_id: int) -> bool:
        return bool(self._load(user_id))

    def clear(self, user_id: int) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM vault WHERE user_id=? AND name=?", (user_id, SESSION_NAME))

    # ---- sign in ----------------------------------------------------------------------------------------
    @staticmethod
    def _csrf(page: str) -> str | None:
        m = CSRF_RE.search(page)
        return html.unescape(m.group(1)) if m else None

    @staticmethod
    def _headers(url: str) -> dict[str, str]:
        return {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Referer": url}

    @staticmethod
    def _jar(client: EgressClient, reply: httpx.Response) -> dict[str, str]:
        """The client's cookies plus any Set-Cookie the reply carried, so a stored session does not depend on the
        HTTP library's jar handling."""
        cookies = client.cookies()
        for raw in reply.headers.get_list("set-cookie"):
            name, _, rest = raw.partition("=")
            name = name.strip()
            if name:
                cookies[name] = rest.split(";", 1)[0].strip()
        return cookies

    async def login(self, user_id: int, username: str, password: str) -> None:
        if not self.enabled:
            raise MgekoAuthError("Manga is turned off.")
        username, password = (username or "").strip(), password or ""
        if not username or not password:
            raise MgekoAuthError("Enter your mgeko username and password.")
        login_url = self.base + "/portal/api/login/"
        client = self.http.clone()
        try:
            page = await client.get(login_url, headers=self._headers(login_url))
            if page.status_code != 200:
                raise MgekoAuthError("mgeko did not open the sign-in page.")
            token = self._csrf(page.text)
            if not token:
                raise MgekoAuthError("mgeko's sign-in page changed; try again later.")
            reply = await client.post(login_url, data={"csrfmiddlewaretoken": token, "user": username,
                                                       "pass": password},
                                      headers={"User-Agent": UA, "Referer": login_url, "Origin": self.base,
                                               "Content-Type": "application/x-www-form-urlencoded"})
            cookies = self._jar(client, reply)
            if "sessionid" not in cookies and reply.status_code not in (301, 302, 303, 307, 308):
                raise MgekoAuthError("That username or password was not accepted.")
            if not cookies:
                raise MgekoAuthError("mgeko did not return a session. Check the details and try again.")
            self._save(user_id, cookies)
        except (httpx.HTTPError, EgressBlocked):
            log.warning("mgeko sign-in request failed")
            raise MgekoAuthError("mgeko could not be reached.") from None
        finally:
            await client.aclose()

    # ---- bookmark import --------------------------------------------------------------------------------
    @staticmethod
    def _same_site_path(href: str) -> str | None:
        try:
            parts = urlparse(href)
        except ValueError:
            return None
        if parts.scheme or parts.netloc:
            if parts.hostname not in HOSTS:
                return None
            return parts.path if parts.path.startswith("/") else None
        return href if href.startswith("/") else None

    async def _bookmark_paths(self, client: EgressClient) -> list[str]:
        """Try the known panel URL first, then any bookmark link the site itself advertises."""
        paths: list[str] = [BOOKMARK_PATHS[0]]
        try:
            home = await client.get(self.base + "/", headers=self._headers(self.base + "/"))
            if home.status_code == 200:
                for href, inner in ANCHOR_RE.findall(home.text):
                    words = re.sub(r"<[^>]+>", " ", inner).lower()
                    if not any(w in words for w in WORDS):
                        continue
                    path = self._same_site_path(href)
                    if path and path not in paths:
                        paths.append(path)
        except (httpx.HTTPError, EgressBlocked):
            pass
        for path in BOOKMARK_PATHS[1:]:
            if path not in paths:
                paths.append(path)
        return paths[:8]

    async def _history_paths(self, client: EgressClient) -> list[str]:
        """The bookmark panel often carries the reading history too; prefer it, then any history link."""
        paths: list[str] = [HISTORY_PATHS[0]]
        try:
            home = await client.get(self.base + "/", headers=self._headers(self.base + "/"))
            if home.status_code == 200:
                for href, inner in ANCHOR_RE.findall(home.text):
                    words = re.sub(r"<[^>]+>", " ", inner).lower()
                    if not any(w in words for w in HISTORY_WORDS):
                        continue
                    path = self._same_site_path(href)
                    if path and path not in paths:
                        paths.append(path)
        except (httpx.HTTPError, EgressBlocked):
            pass
        for path in HISTORY_PATHS[1:]:
            if path not in paths:
                paths.append(path)
        return paths[:10]

    @staticmethod
    def _parse(page: str) -> list[dict]:
        if CSRF_RE.search(page) and "/manga/" not in page.lower():
            return []   # the site showed its sign-in page again: the session expired
        parser = _MangaCards()
        parser.feed(page)
        out, seen = [], set()
        for card in parser.cards:
            if card["slug"] in seen:
                continue
            seen.add(card["slug"])
            out.append(card)
        return out

    @staticmethod
    def _manga_id(page: str) -> int | None:
        """The numeric id the site's own bookmark button posts, read from the title page."""
        m = MANGA_ID_RE.search(page or "")
        return int(m.group(1)) if m else None

    async def bookmark_cards(self, user_id: int, require_any: bool = False) -> list[dict]:
        """The titles saved on mgeko, or [] when the panel is simply empty."""
        if not self.enabled:
            raise MgekoAuthError("Manga is turned off.")
        cookies = self._load(user_id)
        if not cookies:
            raise MgekoAuthError("Sign in to mgeko first.")
        client = self.http.clone(cookies=cookies)
        cards: list[dict] = []
        signed_out = False
        try:
            for path in await self._bookmark_paths(client):
                try:
                    reply = await client.get(self.base + path, headers=self._headers(self.base + path))
                except (httpx.HTTPError, EgressBlocked):
                    continue
                if reply.status_code != 200:
                    continue
                self._save(user_id, self._jar(client, reply))   # the session may have been refreshed
                cards = self._parse(reply.text)
                if cards:
                    break
                signed_out = signed_out or bool(CSRF_RE.search(reply.text)
                                                and "/manga/" not in reply.text.lower())
        except (httpx.HTTPError, EgressBlocked):
            log.warning("mgeko bookmark import failed")
            raise MgekoAuthError("mgeko could not be reached.") from None
        finally:
            await client.aclose()
        if not cards and signed_out:
            self.clear(user_id)
            raise MgekoAuthError("Your mgeko session may have expired; sign in again.")
        if require_any and not cards:
            raise MgekoAuthError("No bookmarks were found. Your mgeko session may have expired; sign in again.")
        return cards[:MAX_BOOKMARKS]

    async def import_bookmarks(self, user_id: int) -> list[dict]:
        return await self.bookmark_cards(user_id, require_any=True)

    async def set_bookmark(self, user_id: int, slug: str, add: bool) -> bool:
        """Push a bookmark to mgeko using the site's own add/remove endpoints, best effort."""
        if not self.enabled:
            return False
        cookies = self._load(user_id)
        if not cookies:
            return False
        client = self.http.clone(cookies=cookies)
        try:
            url = self.base + f"/manga/{slug}/"
            page = await client.get(url, headers=self._headers(url))
            if page.status_code != 200:
                return False
            self._save(user_id, self._jar(client, page))
            manga_id = self._manga_id(page.text)
            if manga_id is None:
                return False
            endpoint = self.base + (BOOKMARK_ADD if add else BOOKMARK_REMOVE)
            reply = await client.post(endpoint, json={"manga_id": manga_id}, headers={
                "User-Agent": UA, "Referer": url, "Origin": self.base,
                "Accept": "application/json", "Content-Type": "application/json"})
            if reply.status_code in (401, 403):
                self.clear(user_id)
                raise MgekoAuthError("Your mgeko session expired; sign in again.")
            if reply.status_code != 200:
                return False
            try:
                data = reply.json()
            except ValueError:
                return False
            if data.get("login") is False:
                self.clear(user_id)
                raise MgekoAuthError("Your mgeko session expired; sign in again.")
            return data.get("action") == "success"
        except (httpx.HTTPError, EgressBlocked):
            log.warning("mgeko bookmark sync failed")
            return False
        finally:
            await client.aclose()

    async def import_history(self, user_id: int) -> list[dict]:
        """Pull the titles and chapters mgeko remembers, so Eden can resume where the person left off."""
        if not self.enabled:
            raise MgekoAuthError("Manga is turned off.")
        cookies = self._load(user_id)
        if not cookies:
            raise MgekoAuthError("Sign in to mgeko first.")
        client = self.http.clone(cookies=cookies)
        rows: list[dict] = []
        try:
            for path in await self._history_paths(client):
                try:
                    reply = await client.get(self.base + path, headers=self._headers(self.base + path))
                except (httpx.HTTPError, EgressBlocked):
                    continue
                if reply.status_code != 200:
                    continue
                self._save(user_id, self._jar(client, reply))
                rows = _history_rows(reply.text)
                if rows:
                    break
        except (httpx.HTTPError, EgressBlocked):
            log.warning("mgeko history import failed")
            raise MgekoAuthError("mgeko could not be reached.") from None
        finally:
            await client.aclose()
        if rows:
            now = time.time()
            for i, row in enumerate(rows):
                if not row.get("read_at"):
                    row["read_at"] = now - i   # keep the page's newest-first order
        return rows[:MAX_HISTORY]
