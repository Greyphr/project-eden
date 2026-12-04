"""Spotify: OAuth (Authorization Code + PKCE) and playback tools.
Needs a Spotify developer app (free) and Spotify Premium for playback control. Redirect URI must use
127.0.0.1, not localhost."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from typing import Annotated, Literal
from urllib.parse import urlencode

import httpx
from pydantic import Field

from .. import music
from ..egress import EgressClient
from ..services import Services
from .base import Risk, ToolArgs, ToolContext, ToolRegistry, ToolSpec

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = music.SCOPES   # playback + taste (top items, history, library) + private playlists
TASTE_TTL_S = 1800
HOUSEHOLD = frozenset({"owner", "family"})

# Connection warming: pre-establish connections to reduce latency on first user request
WARMUP_INTERVAL_S = 300  # 5 minutes
WARMUP_ENDPOINTS = ("/me/player", "/me/player/recently-played", "/me/playlists")

log = logging.getLogger("eden.spotify")


class SpotifyService:
    def __init__(self, services: Services):
        self.s = services
        self._pending: dict[str, dict] = {}  # state -> {user_id, verifier, expires}
        self._taste: dict[int, tuple[float, dict]] = {}  # user_id -> (fetched_at, snapshot); memory only, never stored
        self._devices: dict[int, str] = {}  # user_id -> the panel's Web Playback SDK device id

    @property
    def configured(self) -> bool:
        return bool(self.s.settings.spotify_client_id)

    # --- OAuth ---------------------------------------------------------------
    def begin_login(self, user_id: int, return_origin: str | None = None) -> str:
        """Start OAuth and come back to the origin the panel was opened at. PUBLIC_ORIGIN is only the
        fallback for clients that send no Origin header (the PC-only default is 127.0.0.1)."""
        if not self.configured:
            raise RuntimeError("Spotify is not configured (SPOTIFY_CLIENT_ID missing).")
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v["expires"] > now}
        origin = (return_origin or self.s.settings.public_origin).rstrip("/")
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        self._pending[state] = {"user_id": user_id, "verifier": verifier, "expires": now + 600,
                                "redirect_uri": f"{origin}/api/spotify/callback", "return_origin": origin}
        return AUTH_URL + "?" + urlencode({
            "client_id": self.s.settings.spotify_client_id, "response_type": "code", "scope": SCOPES,
            "redirect_uri": self._pending[state]["redirect_uri"], "code_challenge_method": "S256",
            "code_challenge": challenge, "state": state})

    def pending_origin(self, state: str) -> str:
        """The panel origin saved for this login attempt, or "" if the state is unknown/expired."""
        pending = self._pending.get(state)
        return pending["return_origin"] if pending and pending["expires"] >= time.time() else ""

    async def finish_login(self, code: str, state: str) -> int:
        pending = self._pending.pop(state, None)
        if not pending or pending["expires"] < time.time():
            raise ValueError("Unknown or expired login attempt.")
        r = await self.s.http.post(TOKEN_URL, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": pending["redirect_uri"],
            "client_id": self.s.settings.spotify_client_id, "code_verifier": pending["verifier"]})
        if r.status_code != 200:
            raise ValueError("Spotify rejected the login.")
        self._store(pending["user_id"], r.json(), old_refresh=None, old_scope="")
        return pending["user_id"]

    # --- token storage (encrypted) --------------------------------------------
    def _store(self, user_id: int, tok: dict, old_refresh: str | None, old_scope: str = "") -> None:
        blob = {"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token") or old_refresh,
                "expires_at": time.time() + int(tok.get("expires_in", 3600)) - 60,
                "scope": tok.get("scope") or old_scope}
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

    def needs_reconnect(self, user_id: int) -> bool:
        """True if the saved login predates the taste/playlist permissions (or never recorded its scopes)."""
        blob = self._load(user_id)
        return bool(blob) and bool(music.missing_scopes(blob.get("scope")))

    def disconnect(self, user_id: int) -> None:
        self._taste.pop(user_id, None)
        self._devices.pop(user_id, None)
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
            self._store(user_id, r.json(), old_refresh=blob["refresh_token"], old_scope=blob.get("scope", ""))
            blob = self._load(user_id)
            if not blob:
                raise PermissionError("Spotify login expired. Reconnect it in the admin panel.")
        return blob["access_token"]

    async def access_token(self, user_id: int) -> str:
        """A current access token for the panel's Web Playback SDK, which must receive it in the browser."""
        return await self._access_token(user_id)

    # --- the panel's in-browser playback device ------------------------------
    def set_device(self, user_id: int, device_id: str | None) -> None:
        """Remember this person's Web Playback SDK device (the open panel). Playback commands are sent there
        so the panel is the speaker, with no Spotify desktop or phone app needed."""
        if device_id:
            self._devices[user_id] = device_id
        else:
            self._devices.pop(user_id, None)

    def device_id(self, user_id: int) -> str | None:
        return self._devices.get(user_id)

    async def call_with_device(self, user_id: int, method: str, path: str, **kw):
        """Like call(), but targets the person's panel device when one is registered."""
        device = self._devices.get(user_id)
        if device:
            params = dict(kw.get("params") or {})
            params.setdefault("device_id", device)
            kw["params"] = params
        return await self.call(user_id, method, path, **kw)

    async def call(self, user_id: int, method: str, path: str, **kw):
        """One Spotify request. Refreshes an expired token once (401), waits briefly once if rate limited (429),
        and retries on connection errors (RemoteProtocolError, etc.) with exponential backoff."""
        refresh, waited = False, False
        connection_errors = 0
        last_response: httpx.Response | None = None
        # Use longer timeout for Spotify since requests may go through a proxy
        kw.setdefault("timeout", 60.0)
        for _ in range(5):
            token = await self._access_token(user_id, force_refresh=refresh)
            r: httpx.Response | None = None
            try:
                r = await self.s.http.request(method, API + path, headers={"Authorization": f"Bearer {token}"}, **kw)
            except httpx.RequestError as e:
                connection_errors += 1
                log.warning("Spotify connection error (attempt %d/5): %s", connection_errors, type(e).__name__)
                if connection_errors >= 3:
                    raise
                await asyncio.sleep(min(0.5 * (2 ** (connection_errors - 1)), 4.0))
                continue
            last_response = r
            if r.status_code == 401 and not refresh:
                refresh = True
                continue
            if r.status_code == 429 and not waited:
                waited, refresh = True, False
                try:
                    delay = float(r.headers.get("retry-after", "1"))
                except ValueError:
                    delay = 1.0
                await asyncio.sleep(min(max(delay, 0.5), 3.0))
                continue
            return r
        # Should not reach here, but return last response if we do
        if last_response is not None:
            return last_response
        # Fallback: make one final attempt without retry logic
        token = await self._access_token(user_id, force_refresh=True)
        return await self.s.http.request(method, API + path, headers={"Authorization": f"Bearer {token}"}, **kw)


class SpotifyWarmer:
    """Background task that periodically warms up connections to Spotify API.

    This reduces latency on first user requests by pre-establishing TLS connections
    and keeping them alive in the connection pool. Runs every WARMUP_INTERVAL_S seconds.
    """

    def __init__(self, spotify_service: SpotifyService, http: EgressClient):
        self.spotify = spotify_service
        self.http = http
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run())
        log.info("Spotify connection warmer started")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop_event.set()
        try:
            await asyncio.wait_for(self._task, timeout=10.0)
        except asyncio.TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        log.info("Spotify connection warmer stopped")

    async def _run(self) -> None:
        # Initial warmup after a short delay
        await asyncio.sleep(10)
        await self._warmup()
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=WARMUP_INTERVAL_S)
            except asyncio.TimeoutError:
                pass
            if not self._stop_event.is_set():
                await self._warmup()

    async def _warmup(self) -> None:
        """Make lightweight requests to Spotify to keep connections warm."""
        if not self.spotify.configured:
            return
        # Find a connected user to use for warmup
        user_id = self._find_connected_user()
        if user_id is None:
            return
        try:
            token = await self.spotify._access_token(user_id)
        except PermissionError:
            return
        headers = {"Authorization": f"Bearer {token}"}
        for path in WARMUP_ENDPOINTS:
            if self._stop_event.is_set():
                break
            try:
                await self.http.request("GET", API + path, headers=headers, timeout=10.0)
            except httpx.RequestError as e:
                log.debug("Spotify warmup failed for %s: %s", path, type(e).__name__)
            except Exception as e:
                log.debug("Spotify warmup unexpected error for %s: %s", path, type(e).__name__)

    def _find_connected_user(self) -> int | None:
        """Find any user with a valid Spotify connection."""
        # Check users who have recent taste cache entries (they're active)
        for uid, (fetched_at, _) in self.spotify._taste.items():
            if time.time() - fetched_at < TASTE_TTL_S:
                return uid
        # Fallback: check if any user has a device registered
        if self.spotify._devices:
            return next(iter(self.spotify._devices))
        return None


def _spotify_error(r) -> str:
    """Spotify's own wording, without leaking the request or credentials."""
    try:
        body = r.json()
    except Exception:
        return (r.text or "").strip()
    error = body.get("error") if isinstance(body, dict) else body
    if isinstance(error, dict):
        return " ".join(str(error.get(k) or "") for k in ("message", "reason")).strip()
    return str(error or "")


def _friendly(r) -> dict | None:
    if r.status_code == 404:
        return {"error": "Spotify has no device to play on. Open the Eden panel on the device you want to hear "
                         "music from."}
    if r.status_code == 403:
        detail = _spotify_error(r).lower()
        if "scope" in detail:
            return {"error": "Spotify needs new permissions for this. Open the Spotify tab and press Reconnect."}
        if "premium" in detail:
            return {"error": "Spotify refused this. Playback control needs Spotify Premium."}
        if "restriction" in detail:
            return {"error": "Spotify will not do that right now. The device may already be in that state, there "
                             "may be no earlier track, or this device blocks that control."}
        return {"error": "Spotify refused this. Check that playback is active and your account can control this device."}
    if r.status_code >= 400:
        return {"error": f"Spotify error {r.status_code}."}
    return None


class PlayArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=120, description="Song, artist, album or playlist to search for.")
    kind: Literal["track", "album", "playlist", "artist"] = Field("track", description="What kind of thing to play.")


class NoArgs(ToolArgs):
    pass


class SearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=120, description="What to look for on Spotify.")
    kind: Literal["track", "artist", "album", "playlist"] = Field("track", description="What kind of thing to find.")


class PlaylistArgs(ToolArgs):
    name: str = Field(min_length=1, max_length=100, description="Playlist name.")
    description: str = Field("", max_length=300, description="Optional one-line description.")
    tracks: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        min_length=1, max_length=30,
        description="Songs to add, each written exactly as 'Song title by Artist name'. They are looked up on Spotify; ones that do not exist are skipped.")


class RepeatArgs(ToolArgs):
    state: Literal["off", "context", "track"] = Field(
        description="'off' = no repeat, 'context' = repeat the playlist or album, 'track' = repeat the current song.")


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
    r = await sp.call_with_device(ctx.user.id, "PUT", "/me/player/play", json=body)
    if (err := _friendly(r)):
        return err
    by = ", ".join(x["name"] for x in top.get("artists", [])) if a.kind != "playlist" else top.get("owner", {}).get("display_name", "")
    return {"playing": top["name"], "by": by}


def _simple(method: str, path: str, ok: str):
    async def handler(ctx: ToolContext, a: NoArgs) -> dict:
        sp: SpotifyService = ctx.services.spotify
        r = await sp.call_with_device(ctx.user.id, method, path)
        return _friendly(r) or {"ok": ok}
    return handler


async def spotify_volume(ctx: ToolContext, a: VolumeArgs) -> dict:
    r = await ctx.services.spotify.call_with_device(ctx.user.id, "PUT", "/me/player/volume",
                                                    params={"volume_percent": a.percent})
    return _friendly(r) or {"ok": f"Volume set to {a.percent}%."}


async def spotify_repeat(ctx: ToolContext, a: RepeatArgs) -> dict:
    r = await ctx.services.spotify.call_with_device(ctx.user.id, "PUT", "/me/player/repeat", params={"state": a.state})
    said = {"off": "Repeat is off.", "context": "Repeating the playlist.", "track": "Repeating this song."}[a.state]
    return _friendly(r) or {"ok": said}


async def spotify_previous(ctx: ToolContext, a: NoArgs) -> dict:
    """Go back a track. A single-song request has no earlier track, so Spotify rejects "previous" with
    "Restriction violated"; in that case restart the current song, which is what the Spotify app does."""
    sp: SpotifyService = ctx.services.spotify
    r = await sp.call_with_device(ctx.user.id, "POST", "/me/player/previous")
    if r.status_code == 403 and "restriction" in _spotify_error(r).lower():
        seek = await sp.call_with_device(ctx.user.id, "PUT", "/me/player/seek", params={"position_ms": 0})
        if seek.status_code < 400:
            return {"ok": "Restarted the current track."}
    return _friendly(r) or {"ok": "Went back."}


async def spotify_now_playing(ctx: ToolContext, a: NoArgs) -> dict:
    r = await ctx.services.spotify.call(ctx.user.id, "GET", "/me/player/currently-playing")
    if r.status_code == 204:
        return {"playing": None}
    if (err := _friendly(r)):
        return err
    item = r.json().get("item") or {}
    return {"playing": item.get("name"), "by": ", ".join(x["name"] for x in item.get("artists", [])),
            "is_playing": r.json().get("is_playing")}


def _data_error(r) -> dict | None:
    """Error text for catalogue/library calls (a 404 here is NOT a missing playback device)."""
    if r.status_code < 400:
        return None
    if r.status_code == 403:
        if "scope" in _spotify_error(r).lower():
            return {"error": "Spotify needs new permissions for this. Open the Spotify tab and press Reconnect."}
        return {"error": "Spotify refused this request."}
    if r.status_code == 429:
        return {"error": "Spotify is busy right now. Try again in a moment."}
    return {"error": f"Spotify error {r.status_code}."}


def _guarded(handler):
    """Turn 'not connected / login expired' into a clear message instead of a generic tool failure."""
    async def wrapped(ctx: ToolContext, a):
        try:
            return await handler(ctx, a)
        except PermissionError as e:
            return {"error": str(e)}
    return wrapped


async def spotify_taste(ctx: ToolContext, a: NoArgs) -> dict:
    sp: SpotifyService = ctx.services.spotify
    uid, now = ctx.user.id, time.time()
    hit = sp._taste.get(uid)
    if hit and now - hit[0] < TASTE_TTL_S:
        return {**hit[1], "cached": True}
    plan = {
        "artists_short": ("/me/top/artists", {"time_range": "short_term", "limit": 10}),
        "artists_long": ("/me/top/artists", {"time_range": "long_term", "limit": 15}),
        "tracks_short": ("/me/top/tracks", {"time_range": "short_term", "limit": 10}),
        "tracks_long": ("/me/top/tracks", {"time_range": "long_term", "limit": 15}),
        "recent": ("/me/player/recently-played", {"limit": 20}),
        "saved": ("/me/tracks", {"limit": 20}),
        "playlists": ("/me/playlists", {"limit": 20}),
    }
    await sp._access_token(uid)   # refresh an expired token ONCE here, not in seven requests at the same time
    responses = await asyncio.gather(*(sp.call(uid, "GET", path, params=p) for path, p in plan.values()))
    raw = {key: (r.json() if r.status_code == 200 else None) for key, r in zip(plan, responses)}
    if all(v is None for v in raw.values()):
        return _data_error(next((r for r in responses if r.status_code >= 400), responses[0])) or {"error": "Spotify returned nothing."}
    snapshot = music.shape_taste(raw)
    if len(snapshot["unavailable"]) <= 3:
        sp._taste[uid] = (now, snapshot)
    return snapshot


async def spotify_search(ctx: ToolContext, a: SearchArgs) -> dict:
    r = await ctx.services.spotify.call(ctx.user.id, "GET", "/search", params={"q": a.query, "type": a.kind, "limit": 10})
    if (err := _data_error(r)):
        return err
    hits = [x for i in r.json().get(a.kind + "s", {}).get("items", []) if (x := music.shape_result(i, a.kind))]
    return {"results": hits} if hits else {"results": [], "note": f"Nothing found for '{a.query}'."}


async def _resolve_track(sp: SpotifyService, uid: int, title: str, artist: str):
    """Find the real Spotify track for a proposed song, or (None, error_response). Tries a fielded search first,
    then a plain one; a song is only accepted if its artist and title match what was asked for."""
    last = None
    for q in (music.search_query(title, artist), f"{title} {artist}".strip()):
        r = await sp.call(uid, "GET", "/search", params={"q": q, "type": "track", "limit": 5})
        if r.status_code != 200:
            last = r
            continue
        pick = music.pick_track(r.json().get("tracks", {}).get("items", []), title, artist)
        if pick:
            return pick, None
    return None, last


async def spotify_create_playlist(ctx: ToolContext, a: PlaylistArgs) -> dict:
    sp: SpotifyService = ctx.services.spotify
    uid = ctx.user.id
    wanted = [music.parse_track_ref(t) for t in a.tracks]
    await sp._access_token(uid)   # same reason as spotify_taste: one refresh, then the parallel searches
    gate = asyncio.Semaphore(4)

    async def one(ref):
        async with gate:
            return await _resolve_track(sp, uid, *ref)

    results = await asyncio.gather(*(one(w) for w in wanted))
    found, missing, uris, failure = [], [], [], None
    for (title, artist), (pick, err) in zip(wanted, results):
        if pick and pick["uri"] not in uris:
            uris.append(pick["uri"])
            found.append(music.shape_track(pick))
        elif not pick:
            missing.append(f"{title} by {artist}" if artist else title)
            failure = failure or err
    if not uris:
        if failure is not None and (e := _data_error(failure)):
            return e
        return {"error": "None of those songs could be found on Spotify, so no playlist was made.", "not_found": missing}
    # Nothing has been changed on the person's account until this point.
    r = await sp.call(uid, "POST", "/me/playlists", json={
        "name": music.clean(a.name, 100), "description": music.clean(a.description, 300) or "Made by Eden", "public": False})
    if r.status_code not in (200, 201):
        return _data_error(r) or {"error": "Spotify would not create the playlist."}
    pl = r.json()
    r = await sp.call(uid, "POST", f"/playlists/{pl['id']}/items", json={"uris": uris})
    if r.status_code not in (200, 201):
        return {"error": "The playlist was created but Spotify would not add the songs.", "playlist": music.clean(pl.get("name"), 100)}
    url = (pl.get("external_urls") or {}).get("spotify", "")
    return {"created": music.clean(pl.get("name"), 100), "private": True, "url": url if url.startswith("https://open.spotify.com/") else "",
            "added": found, "not_found": missing}


async def spotify_queue(ctx: ToolContext, a: PlayArgs) -> dict:
    sp: SpotifyService = ctx.services.spotify
    r = await sp.call(ctx.user.id, "GET", "/search", params={"q": a.query, "type": "track", "limit": 5})
    if (err := _data_error(r)):
        return err
    hits = [x for i in r.json().get("tracks", {}).get("items", []) if (x := music.shape_result(i, "track"))]
    if not hits:
        return {"error": f"Nothing found for '{a.query}'."}
    r = await sp.call_with_device(ctx.user.id, "POST", "/me/player/queue", params={"uri": hits[0]["uri"]})
    return _friendly(r) or {"queued": hits[0]["name"], "by": hits[0].get("by", "")}


def register(reg: ToolRegistry) -> None:
    low = Risk.LOW
    reg.register(ToolSpec("spotify_play", "Search Spotify and play a song, album, playlist or artist. If no Spotify app is open, "
                          "this opens it for the person.", PlayArgs, low,
                          HOUSEHOLD, spotify_play, timeout_s=35.0, returns_untrusted=True, mutates_state=True))
    reg.register(ToolSpec("spotify_pause", "Pause Spotify.", NoArgs, low, HOUSEHOLD,
                          _simple("PUT", "/me/player/pause", "Paused."), mutates_state=True))
    reg.register(ToolSpec("spotify_resume", "Resume Spotify playback.", NoArgs, low, HOUSEHOLD,
                          _simple("PUT", "/me/player/play", "Resumed."), timeout_s=35.0, mutates_state=True))
    reg.register(ToolSpec("spotify_next", "Skip to the next track.", NoArgs, low, HOUSEHOLD,
                          _simple("POST", "/me/player/next", "Skipped."), mutates_state=True))
    reg.register(ToolSpec("spotify_previous", "Go back to the previous track.", NoArgs, low, HOUSEHOLD, spotify_previous,
                          mutates_state=True))
    reg.register(ToolSpec("spotify_volume", "Set Spotify volume from 0 to 100.", VolumeArgs, low, HOUSEHOLD, spotify_volume,
                          mutates_state=True))
    reg.register(ToolSpec("spotify_repeat", "Set Spotify repeat: off, repeat the playlist/album, or repeat the current song.",
                          RepeatArgs, low, HOUSEHOLD, spotify_repeat, mutates_state=True))
    reg.register(ToolSpec("spotify_now_playing", "Say what is playing on Spotify right now.", NoArgs, low, HOUSEHOLD,
                          spotify_now_playing, returns_untrusted=True))
    reg.register(ToolSpec("spotify_taste", "Get a snapshot of the person's music taste from their Spotify: top artists and tracks (lately and "
                          "all-time), recently played, recently saved, playlists and favourite genres. Use it before recommending music.",
                          NoArgs, low, HOUSEHOLD, _guarded(spotify_taste), rate_limit_per_min=6, timeout_s=30.0, returns_untrusted=True))
    reg.register(ToolSpec("spotify_search", "Search Spotify's catalogue for tracks, artists, albums or playlists. Use it to confirm a song or "
                          "artist really exists before recommending it, and to find music similar to something.",
                          SearchArgs, low, HOUSEHOLD, _guarded(spotify_search), rate_limit_per_min=30, returns_untrusted=True))
    reg.register(ToolSpec("spotify_create_playlist", "Make a PRIVATE Spotify playlist from a list of songs written as 'Song title by Artist'. "
                          "Each song is checked against Spotify and skipped if it does not exist.",
                          PlaylistArgs, low, HOUSEHOLD, _guarded(spotify_create_playlist), rate_limit_per_min=3, timeout_s=60.0,
                          returns_untrusted=True, mutates_state=True))
    reg.register(ToolSpec("spotify_queue", "Add a song to the end of the Spotify queue without interrupting what is playing.",
                          PlayArgs, low, HOUSEHOLD, _guarded(spotify_queue), rate_limit_per_min=20, timeout_s=35.0,
                          returns_untrusted=True, mutates_state=True))
