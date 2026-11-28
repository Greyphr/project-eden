"""Spotify: OAuth (Authorization Code + PKCE) and playback tools.
Needs a Spotify developer app (free) and Spotify Premium for playback control. Redirect URI must use
127.0.0.1, not localhost."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Literal
from urllib.parse import urlencode

from pydantic import Field

from ..services import Services
from .base import Risk, ToolArgs, ToolContext, ToolRegistry, ToolSpec

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing"
HOUSEHOLD = frozenset({"owner", "family"})


class SpotifyService:
    def __init__(self, services: Services):
        self.s = services
        self._pending: dict[str, dict] = {}  # state -> {user_id, verifier, expires}

    @property
    def configured(self) -> bool:
        return bool(self.s.settings.spotify_client_id)

    # --- OAuth ---------------------------------------------------------------
    def begin_login(self, user_id: int) -> str:
        if not self.configured:
            raise RuntimeError("Spotify is not configured (SPOTIFY_CLIENT_ID missing).")
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v["expires"] > now}
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        self._pending[state] = {"user_id": user_id, "verifier": verifier, "expires": now + 600}
        return AUTH_URL + "?" + urlencode({
            "client_id": self.s.settings.spotify_client_id, "response_type": "code", "scope": SCOPES,
            "redirect_uri": self.s.settings.spotify_redirect_uri, "code_challenge_method": "S256",
            "code_challenge": challenge, "state": state})

    async def finish_login(self, code: str, state: str) -> int:
        pending = self._pending.pop(state, None)
        if not pending or pending["expires"] < time.time():
            raise ValueError("Unknown or expired login attempt.")
        r = await self.s.http.post(TOKEN_URL, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.s.settings.spotify_redirect_uri,
            "client_id": self.s.settings.spotify_client_id, "code_verifier": pending["verifier"]})
        if r.status_code != 200:
            raise ValueError("Spotify rejected the login.")
        self._store(pending["user_id"], r.json(), old_refresh=None)
        return pending["user_id"]

    # --- token storage (encrypted) --------------------------------------------
    def _store(self, user_id: int, tok: dict, old_refresh: str | None) -> None:
        blob = {"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token") or old_refresh,
                "expires_at": time.time() + int(tok.get("expires_in", 3600)) - 60}
        enc = self.s.vault.encrypt(json.dumps(blob))
        with self.s.db.tx() as c:
            c.execute("INSERT INTO vault (user_id, name, value_enc) VALUES (?, 'spotify', ?) "
                      "ON CONFLICT(user_id, name) DO UPDATE SET value_enc=excluded.value_enc", (user_id, enc))

    def _load(self, user_id: int) -> dict | None:
        with self.s.db.connect() as c:
            row = c.execute("SELECT value_enc FROM vault WHERE user_id=? AND name='spotify'", (user_id,)).fetchone()
        return json.loads(self.s.vault.decrypt(row["value_enc"])) if row else None

    def is_connected(self, user_id: int) -> bool:
        return self._load(user_id) is not None

    def disconnect(self, user_id: int) -> None:
        with self.s.db.tx() as c:
            c.execute("DELETE FROM vault WHERE user_id=? AND name='spotify'", (user_id,))

    async def _access_token(self, user_id: int, force_refresh: bool = False) -> str:
        blob = self._load(user_id)
        if not blob:
            raise PermissionError("Spotify is not connected. Connect it in the admin panel.")
        if force_refresh or blob["expires_at"] <= time.time():
            r = await self.s.http.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": blob["refresh_token"],
                                                         "client_id": self.s.settings.spotify_client_id})
            if r.status_code != 200:
                raise PermissionError("Spotify login expired. Reconnect it in the admin panel.")
            self._store(user_id, r.json(), old_refresh=blob["refresh_token"])
            blob = self._load(user_id)
        return blob["access_token"]

    async def call(self, user_id: int, method: str, path: str, **kw):
        for attempt in (1, 2):
            token = await self._access_token(user_id, force_refresh=attempt == 2)
            r = await self.s.http.request(method, API + path, headers={"Authorization": f"Bearer {token}"}, **kw)
            if r.status_code != 401:
                return r
        return r


def _friendly(r) -> dict | None:
    if r.status_code == 404:
        return {"error": "No active Spotify device. Open Spotify on a phone or computer first."}
    if r.status_code == 403:
        return {"error": "Spotify refused this. Playback control needs Spotify Premium."}
    if r.status_code >= 400:
        return {"error": f"Spotify error {r.status_code}."}
    return None


class PlayArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=120, description="Song, artist, album or playlist to search for.")
    kind: Literal["track", "album", "playlist", "artist"] = Field("track", description="What kind of thing to play.")


class NoArgs(ToolArgs):
    pass


class VolumeArgs(ToolArgs):
    percent: int = Field(ge=0, le=100, description="Volume from 0 to 100.")


async def spotify_play(ctx: ToolContext, a: PlayArgs) -> dict:
    sp: SpotifyService = ctx.services.spotify
    r = await sp.call(ctx.user.id, "GET", "/search", params={"q": a.query, "type": a.kind, "limit": 5})
    if (err := _friendly(r)):
        return err
    items = [i for i in r.json().get(a.kind + "s", {}).get("items", []) if i]
    if not items:
        return {"error": f"Nothing found for '{a.query}'."}
    top = items[0]
    body = {"uris": [top["uri"]]} if a.kind == "track" else {"context_uri": top["uri"]}
    r = await sp.call(ctx.user.id, "PUT", "/me/player/play", json=body)
    if (err := _friendly(r)):
        return err
    by = ", ".join(x["name"] for x in top.get("artists", [])) if a.kind != "playlist" else top.get("owner", {}).get("display_name", "")
    return {"playing": top["name"], "by": by}


def _simple(method: str, path: str, ok: str):
    async def handler(ctx: ToolContext, a: NoArgs) -> dict:
        r = await ctx.services.spotify.call(ctx.user.id, method, path)
        return _friendly(r) or {"ok": ok}
    return handler


async def spotify_volume(ctx: ToolContext, a: VolumeArgs) -> dict:
    r = await ctx.services.spotify.call(ctx.user.id, "PUT", "/me/player/volume", params={"volume_percent": a.percent})
    return _friendly(r) or {"ok": f"Volume set to {a.percent}%."}


async def spotify_now_playing(ctx: ToolContext, a: NoArgs) -> dict:
    r = await ctx.services.spotify.call(ctx.user.id, "GET", "/me/player/currently-playing")
    if r.status_code == 204:
        return {"playing": None}
    if (err := _friendly(r)):
        return err
    item = r.json().get("item") or {}
    return {"playing": item.get("name"), "by": ", ".join(x["name"] for x in item.get("artists", [])),
            "is_playing": r.json().get("is_playing")}


def register(reg: ToolRegistry) -> None:
    low = Risk.LOW
    reg.register(ToolSpec("spotify_play", "Search Spotify and play a song, album, playlist or artist.", PlayArgs, low,
                          HOUSEHOLD, spotify_play, returns_untrusted=True))
    reg.register(ToolSpec("spotify_pause", "Pause Spotify.", NoArgs, low, HOUSEHOLD, _simple("PUT", "/me/player/pause", "Paused.")))
    reg.register(ToolSpec("spotify_resume", "Resume Spotify playback.", NoArgs, low, HOUSEHOLD, _simple("PUT", "/me/player/play", "Resumed.")))
    reg.register(ToolSpec("spotify_next", "Skip to the next track.", NoArgs, low, HOUSEHOLD, _simple("POST", "/me/player/next", "Skipped.")))
    reg.register(ToolSpec("spotify_previous", "Go back to the previous track.", NoArgs, low, HOUSEHOLD, _simple("POST", "/me/player/previous", "Went back.")))
    reg.register(ToolSpec("spotify_volume", "Set Spotify volume from 0 to 100.", VolumeArgs, low, HOUSEHOLD, spotify_volume))
    reg.register(ToolSpec("spotify_now_playing", "Say what is playing on Spotify right now.", NoArgs, low, HOUSEHOLD,
                          spotify_now_playing, returns_untrusted=True))
