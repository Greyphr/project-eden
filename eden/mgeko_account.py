"""Sign in to mgeko through Eden so a person's saved bookmarks can be imported.

Eden never stores the password: it exchanges the credentials once for the site's session cookies, keeps those
encrypted in the vault, and every signed-in fetch runs on a cloned egress client with its own cookie jar."""

from __future__ import annotations

import html
import json
import logging
import re
from urllib.parse import urlparse

import httpx

from .egress import EgressBlocked, EgressClient
from .manga import _MangaCards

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
WORDS = ("bookmark", "reading list", "library", "favorite", "favourite", "my list")


class MgekoAuthError(Exception):
    pass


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

    async def import_bookmarks(self, user_id: int) -> list[dict]:
        if not self.enabled:
            raise MgekoAuthError("Manga is turned off.")
        cookies = self._load(user_id)
        if not cookies:
            raise MgekoAuthError("Sign in to mgeko first.")
        client = self.http.clone(cookies=cookies)
        cards: list[dict] = []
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
        except (httpx.HTTPError, EgressBlocked):
            log.warning("mgeko bookmark import failed")
            raise MgekoAuthError("mgeko could not be reached.") from None
        finally:
            await client.aclose()
        if not cards:
            self.clear(user_id)
            raise MgekoAuthError("No bookmarks were found. Your mgeko session may have expired; sign in again.")
        return cards[:MAX_BOOKMARKS]
