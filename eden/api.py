"""HTTP + WebSocket API. Run with:  uvicorn eden.api:create_app --factory

Browsers only ever talk to the Caddy container, which proxies /api and /ws to this app. This app is not
published to the host."""
import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .agent import ChatAgent
from . import anime as anime_lib
from . import anime_picks
from . import manga as manga_lib
from .anime_watch import AnimeWatch, PanelBus, ws_sender
from .anime_news import AnimeNews
from .manga_watch import MangaWatch
from .mgeko_account import MgekoAccount, MgekoAuthError
from .home_widgets import HomeWidgets
from .todos import TodoStore
from .audit import AuditLog
from .code_harness import CodeHarness
from .config import Settings
from .db import Database
from .devices import DeviceStore
from .egress import EgressClient
from .events import EventBus
from .errorlog import ErrorLog, capture as capture_errors, where
from .gateway import PolicyGateway, secret_values
from .llm.gemini import GeminiProvider
from .llm.openai_compat import make_groq, make_openrouter
from .llm.openai_provider import OpenAIProvider
from .llm.router import LLMRouter
from .learn import Learner
from . import music
from .memory import MemoryStore
from .profile import clean_name, parse_image
from .security import RateLimiter, Vault, constant_time_equals
from .speaker import SpeakerClient, SpeakerError, SpeakerService
from .services import Services
from .tools import anime as anime_tools, builtin, code as code_tools, diagnostics, manga as manga_tools, spotify, web as webtools
from .tools.base import ToolRegistry
from .users import AuthError, User, UserStore
from .voice import VoiceError, run_voice_session
from .voice_events import configure as configure_voice_events
from .wake_hub import WakeHub
from .youtube import YouTubeError, YouTubeVideos

log = logging.getLogger("eden.api")
COOKIE = "eden_session"
SSE_HEARTBEAT_S = 15


def configure_logging() -> None:
    """Send eden.* lines to stderr (captured by `docker compose logs`) in one grep-friendly line each."""
    level = logging.getLevelName(os.getenv("LOG_LEVEL", "INFO").strip().upper())
    if not isinstance(level, int):
        level = logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginBody(Strict):
    name: str = Field(min_length=1, max_length=64)
    passphrase: str = Field(min_length=1, max_length=256)


class ChatBody(Strict):
    message: str = Field(min_length=1, max_length=2000)


class CodeRunBody(Strict):
    prompt: str = Field(min_length=1, max_length=6000)


class ApproveBody(Strict):
    passphrase: str = Field(min_length=1, max_length=256)


class SpotifyControlBody(Strict):
    action: Literal["pause", "resume", "next", "previous", "volume"]
    percent: int | None = Field(default=None, ge=0, le=100)


class SpotifyPlayBody(Strict):
    """Play ONE of: a song, a short list of songs, or a playlist/album/artist. Queueing only takes a single song."""
    uri: str | None = Field(default=None, pattern=music.TRACK_URI.pattern)
    uris: list[Annotated[str, Field(pattern=music.TRACK_URI.pattern)]] | None = Field(default=None, min_length=1, max_length=30)
    context: str | None = Field(default=None, pattern=music.CONTEXT_URI.pattern)
    queue: bool = False

    @model_validator(mode="after")
    def one_target(self):
        if sum(x is not None for x in (self.uri, self.uris, self.context)) != 1:
            raise ValueError("Send exactly one of uri, uris or context.")
        if self.queue and self.uri is None:
            raise ValueError("Only a single song can be queued.")
        return self


class SpotifySeekBody(Strict):
    position_ms: int = Field(ge=0, le=36_000_000)


class AnimePicksBody(Strict):
    watched: list[Annotated[str, Field(max_length=120)]] = Field(default_factory=list, max_length=12)
    refresh: bool = False


class AnimeWatchedBody(Strict):
    session: str = Field(max_length=300)
    title: str = Field(min_length=1, max_length=200)
    episode_session: str = Field(default="", max_length=300)
    number: int = Field(default=0, ge=0, le=9999)


class AnimeTrackerBody(Strict):
    session: str = Field(max_length=300)
    title: str = Field(default="", max_length=200)
    number: int = Field(default=0, ge=0, le=9999)
    remove: bool = False


class MangaBookmarkBody(Strict):
    slug: str = Field(min_length=1, max_length=200)
    title: str = Field(default="", max_length=200)
    cover: str = Field(default="", max_length=2000)
    remove: bool = False


class MangaSeenBody(Strict):
    slug: str = Field(min_length=1, max_length=200)
    chapter: str = Field(default="", max_length=240)
    title: str = Field(default="", max_length=200)
    cover: str = Field(default="", max_length=2000)
    chapter_title: str = Field(default="", max_length=240)


class MangaLoginBody(Strict):
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=200)


class HomeWidgetsBody(Strict):
    widgets: list[Annotated[str, Field(max_length=32)]] = Field(default_factory=list, max_length=12)
    layout: dict[str, str] | None = Field(default=None, max_length=12)


class TodoBody(Strict):
    text: str = Field(min_length=1, max_length=200)


class TodoDoneBody(Strict):
    done: bool = True


class ProfileBody(Strict):
    """Partial update. Omitted fields stay as they are; an empty string clears an image."""
    display_name: str | None = Field(default=None, max_length=200)
    preferred_name: str | None = Field(default=None, max_length=200)
    banner: str | None = Field(default=None, max_length=4_000_000)
    pfp: str | None = Field(default=None, max_length=4_000_000)


def create_app(settings: Settings | None = None, *, providers: list | None = None, transport=None,
               speaker_client=None) -> FastAPI:
    configure_logging()
    settings = settings or Settings.load()
    if not settings.master_key:
        raise RuntimeError("MASTER_KEY is missing. Run scripts/init_secrets.sh first.")

    db = Database(settings.db_path)
    http = EgressClient(settings.allowed_hosts, transport=transport, proxy=settings.outbound_proxy or None)
    events = EventBus(db, retention_days=settings.voice_log_days)
    services = Services(
        settings=settings, db=db,
        users=UserStore(db, settings.session_hours, settings.max_failed_logins, settings.lockout_minutes),
        memory=MemoryStore(db), audit=AuditLog(db), vault=Vault(settings.master_key), http=http, events=events)
    configure_voice_events(events)
    services.errors = ErrorLog(db, secret_values(settings))
    capture_errors(services.errors)
    services.spotify = spotify.SpotifyService(services)
    services.web = webtools.WebService(services)
    videos = YouTubeVideos(settings.youtube_api_key, http)
    anime = anime_lib.AnimeLibrary(settings.anime_base, http, enabled=settings.anime_enabled, bridge_url=settings.anime_bridge_url)
    manga = manga_lib.MangaLibrary(settings.manga_base, http, enabled=settings.manga_enabled)
    services.anime, services.anime_watch, services.panel, services.manga = anime, AnimeWatch(db), PanelBus(), manga
    services.anime_news = AnimeNews(http, enabled=settings.anime_enabled)
    services.manga_watch = MangaWatch(db)
    services.mgeko = MgekoAccount(settings.manga_base, http, db, services.vault, enabled=settings.manga_enabled)
    services.code = CodeHarness(settings, http)
    services.home_widgets = HomeWidgets(db)
    services.todos = TodoStore(db)
    if speaker_client is None and settings.speaker_url:
        speaker_client = SpeakerClient(settings.speaker_url)
    services.devices = DeviceStore(db)
    services.speaker = SpeakerService(settings, db, services.vault, services.audit, services.users, speaker_client)
    registry = ToolRegistry()
    builtin.register(registry)
    spotify.register(registry)
    webtools.register(registry)
    diagnostics.register(registry)
    anime_tools.register(registry)
    manga_tools.register(registry)
    code_tools.register(registry)
    gateway = PolicyGateway(registry, services)
    if providers is None:
        by_name = {"gemini": GeminiProvider(settings, http), "openai": OpenAIProvider(settings, http),
                   "groq": make_groq(settings, http), "openrouter": make_openrouter(settings, http)}
        if settings.gemini_fallback_model and settings.gemini_fallback_model != settings.gemini_model:
            by_name["gemini-backup"] = GeminiProvider(settings, http, settings.gemini_fallback_model, "gemini-backup")
        providers = [by_name[n] for n in settings.provider_order if n in by_name]
    router = LLMRouter(providers, rate_limits=settings.llm_rate_limits())
    services.router = router
    learner = Learner(services, router, enabled=settings.auto_learn, summary_every=settings.summary_every)
    agent = ChatAgent(services, registry, gateway, router, learner=learner)
    limiter: RateLimiter = services.limiter
    active_voice: set[int] = set()

    @asynccontextmanager
    async def lifespan(_app):
        events.start()
        try:
            yield
        finally:
            events.stop()
            await http.aclose()
            if speaker_client is not None:
                await speaker_client.aclose()

    app = FastAPI(title="Eden", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.services, app.state.agent, app.state.router, app.state.gateway = services, agent, router, gateway
    app.state.events = events

    # ------------------------------------------------------------ guards
    @app.middleware("http")
    async def origin_check(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin and origin != settings.public_origin:
                return JSONResponse({"detail": "Bad origin."}, status_code=403)
        return await call_next(request)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.error("unhandled %s on %s", type(exc).__name__, request.url.path, extra={"where": where(exc)})
        return JSONResponse({"detail": "Server error."}, status_code=500)

    def client_ip(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for", "")
        return fwd.split(",")[0].strip() or (request.client.host if request.client else "?")

    def websocket_client_ip(ws: WebSocket) -> str:
        # Caddy is the only peer WebSockets see, so use the first forwarded address like client_ip() does.
        fwd = ws.headers.get("x-forwarded-for", "")
        return fwd.split(",")[0].strip() or (ws.client.host if ws.client else "?")

    launch_tasks: set[asyncio.Task] = set()

    def launch_sender(ws: WebSocket):
        """A callback that tells this open panel to start the Spotify app. It is called from plain code, so the send runs as a task."""
        async def send() -> None:
            try:
                await ws.send_json({"type": "open_spotify"})
            except Exception:
                pass   # the panel closed; nothing to open

        def go() -> None:
            task = asyncio.get_running_loop().create_task(send())
            launch_tasks.add(task)
            task.add_done_callback(launch_tasks.discard)
        return go

    def session_of(request: Request) -> tuple[User, str]:
        res = services.users.get_session(request.cookies.get(COOKIE))
        if not res:
            raise HTTPException(401, "Not logged in.")
        return res

    def current_user(request: Request) -> User:
        return session_of(request)[0]

    def csrf_user(request: Request) -> User:
        user, csrf = session_of(request)
        if not constant_time_equals(request.headers.get("x-csrf-token", ""), csrf):
            raise HTTPException(403, "Missing or bad CSRF token.")
        return user

    def owner_only(user: Annotated[User, Depends(current_user)]) -> User:
        if user.role != "owner":
            raise HTTPException(403, "Owner only.")
        return user

    def profile_view(user: User) -> dict:
        """Only short URLs cross the wire; the image bytes stay in the database."""
        def url(kind: str, when: float) -> str | None:
            return f"/api/profile/media/{kind}?v={int(when * 1000)}" if when else None
        return {"display_name": user.display_name, "preferred_name": user.preferred_name,
                "banner": url("banner", user.banner_at), "pfp": url("pfp", user.pfp_at)}

    Authed = Annotated[User, Depends(current_user)]
    Mutating = Annotated[User, Depends(csrf_user)]
    Owner = Annotated[User, Depends(owner_only)]

    # ------------------------------------------------------------ auth
    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.post("/api/login")
    async def login(body: LoginBody, request: Request, response: Response):
        ip = client_ip(request)
        if not (limiter.allow(f"login-ip:{ip}", 10, 60) and limiter.allow(f"login-name:{body.name.lower()}", 10, 60)):
            raise HTTPException(429, "Too many attempts. Wait a minute.")
        try:
            user = services.users.authenticate(body.name, body.passphrase)
        except AuthError:
            services.audit.append("anonymous", "login.failed", {"name": body.name[:64], "ip": ip})
            raise HTTPException(401, "Invalid credentials or account temporarily locked.")
        token, csrf = services.users.create_session(user.id)
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=settings.cookie_secure,
                            max_age=settings.session_hours * 3600, path="/")
        services.audit.append(f"user:{user.name}", "login.ok", {"ip": ip})
        return {"user": user.__dict__, "csrf": csrf}

    @app.post("/api/logout")
    async def logout(request: Request, response: Response, user: Mutating):
        services.users.delete_session(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path="/")
        services.audit.append(f"user:{user.name}", "logout", {})
        return {"ok": True}

    @app.get("/api/me")
    async def me(request: Request):
        user, csrf = session_of(request)
        sp = services.spotify
        return {"user": user.__dict__, "csrf": csrf, "profile": profile_view(user),
                "spotify": {"configured": sp.configured, "connected": sp.is_connected(user.id),
                            "needs_reconnect": sp.needs_reconnect(user.id)},
                "web": services.web.usage(),
                 "voice": bool(settings.gemini_api_key),
                "wake_available": settings.wake_available,
                "anime_enabled": anime.enabled,
                "manga_enabled": manga.enabled,
                "code_enabled": services.code.enabled,
                "youtube_enabled": videos.configured,
                "home_widgets": services.home_widgets.get(user.id),
                "home_layout": services.home_widgets.get_layout(user.id)}

    @app.post("/api/profile")
    async def update_profile(body: ProfileBody, user: Mutating):
        """The profile builder. CSRF is required; the login name and passphrase cannot be changed here."""
        changes = {}
        try:
            if body.display_name is not None:
                changes["display_name"] = clean_name(body.display_name)
            if body.preferred_name is not None:
                changes["preferred_name"] = clean_name(body.preferred_name, allow_empty=True)
            for kind in ("banner", "pfp"):
                value = getattr(body, kind)
                if value is not None:
                    changes[kind] = parse_image(value) if value.strip() else None
            if not changes:
                raise ValueError("Nothing to save.")
            updated = services.users.update_profile(user.id, **changes)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        services.audit.append(f"user:{user.name}", "profile.updated", {"fields": sorted(changes)})
        return {"user": updated.__dict__, "profile": profile_view(updated)}

    @app.get("/api/profile/media/{kind}")
    async def profile_media(kind: str, user: Authed):
        """Serve the signed-in person's own banner or picture from our origin, so strict CSP still applies."""
        got = services.users.get_media(user.id, kind)
        if not got:
            raise HTTPException(404, "No image set.")
        data, content_type = got
        return Response(data, media_type=content_type,
                        headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "default-src 'none'; sandbox"})

    # ------------------------------------------------------------ chat + memory
    @app.post("/api/chat")
    async def chat(body: ChatBody, user: Mutating):
        if not limiter.allow(f"chat:{user.id}", 20, 60):
            raise HTTPException(429, "Slow down a little.")
        asked = []   # typed chat has no open socket to act on at once, so the panel opens the app when this reply arrives
        forget = services.spotify.add_launcher(user.id, lambda: asked.append(True), live=False)
        try:
            out = await agent.handle(user, body.message, channel="text")
        finally:
            forget()
        if asked:
            out["open_spotify"] = True
        if user.role != "owner":
            out.pop("detail", None)   # technical error text is for the owner only
        return out

    @app.get("/api/img/{img_id}")
    async def image(img_id: str, user: Authed):
        """A picture Eden found for THIS person, served from our own origin so the browser never contacts outside hosts."""
        got = await services.web.thumbnail(user.id, img_id)
        if not got:
            raise HTTPException(404, "That picture is no longer available.")
        body, ctype = got
        return Response(body, media_type=ctype, headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
                                                           "Content-Security-Policy": "default-src 'none'; sandbox"})

    @app.get("/api/history")
    async def history(user: Authed):
        return {"messages": services.memory.recent_messages(user.id, 50)}

    @app.get("/api/facts")
    async def facts(user: Authed):
        return {"facts": [f.__dict__ for f in services.memory.list_facts(user.id)]}

    @app.get("/api/summaries")
    async def summaries(user: Authed):
        return {"summaries": [s.__dict__ for s in services.memory.list_summaries(user.id, limit=20)],
                "auto_learn": settings.auto_learn}

    @app.delete("/api/summaries/{summary_id}")
    async def delete_summary(summary_id: int, user: Mutating):
        if not services.memory.delete_summary(user.id, summary_id):
            raise HTTPException(404, "No such note.")
        services.audit.append(f"user:{user.name}", "summary.deleted", {"id": summary_id})
        return {"ok": True}

    @app.delete("/api/facts/{fact_id}")
    async def delete_fact(fact_id: int, user: Mutating):
        if not services.memory.delete_fact(user.id, fact_id):
            raise HTTPException(404, "No such fact.")
        services.audit.append(f"user:{user.name}", "fact.deleted", {"id": fact_id})
        return {"ok": True}

    # ------------------------------------------------------------ approvals
    @app.get("/api/approvals")
    async def approvals(user: Authed):
        return {"pending": gateway.list_pending(user)}

    @app.post("/api/approvals/{approval_id}/approve")
    async def approve(approval_id: str, body: ApproveBody, user: Mutating):
        if not limiter.allow(f"approve:{user.id}", 5, 60):
            raise HTTPException(429, "Too many attempts.")
        result = await gateway.approve(user, approval_id, body.passphrase)
        return {"status": result.status, "message": result.message, "data": result.data}

    @app.post("/api/approvals/{approval_id}/deny")
    async def deny(approval_id: str, user: Mutating):
        return {"ok": gateway.deny(user, approval_id)}

    @app.get("/api/notifications")
    async def notifications(user: Authed):
        """Everything waiting for this person, using local state only (no upstream requests)."""
        pending = gateway.list_pending(user)
        approvals = [{"kind": "approval", "id": row["id"], "title": row["tool"],
                      "detail": f"for {row['requester']}, expires in {row['expires_in']}s"} for row in pending]
        todos = [{"kind": "todo", "id": row["id"], "title": row["text"], "detail": "Open reminder"}
                 for row in services.todos.list(user.id, 50) if not row["done"]]
        manga = []
        if settings.manga_enabled and user.role in {"owner", "family"}:
            for row in services.manga_watch.list(user.id, 40):
                latest, seen = row.get("latest_chapter") or "", row.get("seen_chapter") or ""
                if latest and latest != seen:
                    manga.append({"kind": "manga", "slug": row["slug"], "title": row["title"],
                                  "detail": row.get("latest_title") or "New chapter available"})
        items = approvals + manga + todos
        return {"items": items, "count": len(items),
                "counts": {"approvals": len(approvals), "manga": len(manga), "todos": len(todos)}}

    # ------------------------------------------------------------ owner tools
    @app.get("/api/audit")
    async def audit(user: Owner, limit: int = 50):
        return {"entries": services.audit.tail(min(max(limit, 1), 200))}

    @app.get("/api/audit/verify")
    async def audit_verify(user: Owner):
        ok, bad = services.audit.verify()
        return {"ok": ok, "first_bad_seq": bad}

    @app.get("/api/status")
    async def status(user: Owner):
        return {"providers": router.status(),
                "tools": [{"name": t.name, "risk": t.risk.name, "roles": sorted(t.roles)} for t in registry.all()],
                "models": {"gemini": settings.gemini_model, "live": settings.gemini_live_model, "openai": settings.openai_model,
                           "groq": settings.groq_model, "openrouter": settings.openrouter_model}}

    # ------------------------------------------------------------ spotify
    @app.post("/api/spotify/login")
    async def spotify_login(user: Mutating):
        if user.role not in {"owner", "family"}:
            raise HTTPException(403, "Not allowed.")
        try:
            return {"url": services.spotify.begin_login(user.id)}
        except RuntimeError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/spotify/callback")
    async def spotify_callback(code: str = "", state: str = "", error: str = ""):
        # The browser arrives from accounts.spotify.com, so the strict session cookie is not sent here.
        # The single-use 'state' value created in spotify_login identifies the user instead.
        if error or not code or not state:
            return RedirectResponse("/?spotify=error", status_code=303)
        try:
            user_id = await services.spotify.finish_login(code, state)
        except Exception:
            return RedirectResponse("/?spotify=error", status_code=303)
        services.audit.append(f"user-id:{user_id}", "spotify.connected", {})
        return RedirectResponse("/?spotify=connected", status_code=303)

    @app.post("/api/spotify/disconnect")
    async def spotify_disconnect(user: Mutating):
        services.spotify.disconnect(user.id)
        services.audit.append(f"user:{user.name}", "spotify.disconnected", {})
        return {"ok": True}


    # ---- panel player: what the Spotify tab and the Home card show and do.
    # Controls go through the Policy Gateway (same tools, roles, limits and audit as chat). Reads, seeking and
    # "play this exact song" are user clicks on the song list, so they are role-checked, rate-limited and CSRF-guarded here.
    CONTROL_TOOLS = {"pause": "spotify_pause", "resume": "spotify_resume", "next": "spotify_next",
                     "previous": "spotify_previous", "volume": "spotify_volume"}

    def household(user: User) -> None:
        if user.role not in spotify.HOUSEHOLD:
            raise HTTPException(403, "Not allowed.")

    def view_limit(user: User, key: str, per_min: int) -> None:
        if not limiter.allow(f"sp-{key}:{user.id}", per_min, 60):
            raise HTTPException(429, "Slow down a little.")

    @app.get("/api/spotify/player")
    async def spotify_player(user: Authed):
        household(user)
        if not services.spotify.is_connected(user.id):
            return {"connected": False}
        view_limit(user, "player", 90)
        try:
            r = await services.spotify.call(user.id, "GET", "/me/player")
        except PermissionError as e:
            return {"connected": False, "error": str(e)}
        if r.status_code == 204:
            return {"connected": True, "playing": None, "is_playing": False, "progress_ms": 0, "volume": None,
                    "device": None, "shuffle": False}
        if (err := spotify._data_error(r)):
            return {"connected": True, **err}
        return {"connected": True, **music.shape_player(r.json())}

    @app.get("/api/spotify/recent")
    async def spotify_recent(user: Authed):
        household(user)
        view_limit(user, "recent", 20)
        try:
            r = await services.spotify.call(user.id, "GET", "/me/player/recently-played", params={"limit": 30})
        except PermissionError as e:
            return {"tracks": [], "error": str(e)}
        if (err := spotify._data_error(r)):
            return {"tracks": [], **err}
        return {"tracks": music.shape_recent(r.json())}

    @app.get("/api/spotify/search")
    async def spotify_find(user: Authed, q: str = ""):
        household(user)
        q = music.clean(q, 120)
        if not q:
            return {"tracks": []}
        view_limit(user, "search", 30)
        try:
            r = await services.spotify.call(user.id, "GET", "/search", params={"q": q, "type": "track", "limit": 8})
        except PermissionError as e:
            return {"tracks": [], "error": str(e)}
        if (err := spotify._data_error(r)):
            return {"tracks": [], **err}
        items = r.json().get("tracks", {}).get("items", []) if isinstance(r.json().get("tracks"), dict) else []
        return {"tracks": [v for i in items if (v := music.shape_track_view(i)) and v["uri"]]}

    @app.get("/api/spotify/playlists")
    async def spotify_playlists(user: Authed):
        household(user)
        view_limit(user, "playlists", 20)
        try:
            r = await services.spotify.call(user.id, "GET", "/me/playlists", params={"limit": 30})
        except PermissionError as e:
            return {"playlists": [], "error": str(e)}
        if (err := spotify._data_error(r)):
            return {"playlists": [], **err}
        items = r.json().get("items", []) if isinstance(r.json().get("items"), list) else []
        return {"playlists": [v for i in items if (v := music.shape_playlist(i))]}

    @app.get("/api/spotify/playlist/{playlist_id}/tracks")
    async def spotify_playlist_tracks(playlist_id: str, user: Authed):
        household(user)
        if not music.PLAYLIST_ID.fullmatch(playlist_id or ""):
            raise HTTPException(404, "No such playlist.")
        view_limit(user, "playlist-tracks", 30)
        try:
            r = await services.spotify.call(user.id, "GET", f"/playlists/{playlist_id}/items",
                                            params={"limit": 50, "fields": "items(item(name,uri,duration_ms,artists(name),album(name,images),is_local,type))"})
        except PermissionError as e:
            return {"tracks": [], "error": str(e)}
        if (err := spotify._data_error(r)):
            return {"tracks": [], **err}
        raw = r.json()
        items = raw.get("items", []) if isinstance(raw, dict) and isinstance(raw.get("items"), list) else []
        tracks = []
        seen = set()
        for it in items:
            t = (it.get("item") or it.get("track")) if isinstance(it, dict) else None
            if isinstance(t, dict) and t.get("is_local") is True:
                continue
            v = music.shape_track_view(t)
            if not v or not v.get("uri") or v["uri"] in seen:
                continue
            seen.add(v["uri"])
            tracks.append(v)
        return {"tracks": tracks}

    @app.get("/api/spotify/top")
    async def spotify_top(user: Authed, span: Annotated[Literal["short", "medium", "long"], Query(alias="range")] = "medium"):
        household(user)
        view_limit(user, "top", 20)
        try:
            r = await services.spotify.call(user.id, "GET", "/me/top/tracks", params={"time_range": f"{span}_term", "limit": 20})
        except PermissionError as e:
            return {"tracks": [], "error": str(e)}
        if (err := spotify._data_error(r)):
            return {"tracks": [], **err}
        items = r.json().get("items", []) if isinstance(r.json().get("items"), list) else []
        return {"tracks": [v for i in items if (v := music.shape_track_view(i)) and v["uri"]]}

    @app.get("/api/spotify/art/{ref:path}")
    async def spotify_art(ref: str, user: Authed):
        """Spotify cover art, fetched by the server so the browser never contacts Spotify's image hosts."""
        household(user)
        mosaic = music.MOSAIC_REF.fullmatch(ref)
        if music.ART_ID.fullmatch(ref):
            url = f"https://i.scdn.co/image/{ref}"
        elif mosaic:
            url = f"https://mosaic.scdn.co/{mosaic.group(1)}/{mosaic.group(2)}"
        elif not (url := music.cover_url(ref)):
            raise HTTPException(404, "No such picture.")
        view_limit(user, "art", 120)
        try:
            r = await services.http.get(url)
        except Exception:
            raise HTTPException(404, "Picture unavailable.")
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        if r.status_code != 200 or ctype not in {"image/jpeg", "image/png", "image/webp"} or len(r.content) > 1_000_000:
            raise HTTPException(404, "Picture unavailable.")
        return Response(r.content, media_type=ctype, headers={
            "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox"})

    @app.get("/api/youtube/video")
    async def youtube_video(user: Authed, title: str = "", artist: str = ""):
        """The id of the music video for a song, for the full screen player. The key never leaves the server."""
        household(user)
        if not videos.configured:
            return {"configured": False, "video": None}
        title, artist = music.clean(title, 80), music.clean(artist, 120)
        if not title:
            return {"configured": True, "video": None}
        view_limit(user, "video", 20)
        try:
            return {"configured": True, "video": await videos.find(title, artist)}
        except YouTubeError as e:
            return {"configured": True, "video": None, "error": str(e)}

    @app.get("/api/youtube/search")
    async def youtube_search(user: Authed, q: str = ""):
        """Plain search results for the Media tab. The browser embeds only ids it receives from here."""
        household(user)
        if not videos.configured:
            return {"configured": False, "results": []}
        query = music.clean(q, 120)
        if not query:
            return {"configured": True, "results": []}
        view_limit(user, "yt-search", 12)
        try:
            return {"configured": True, "results": await videos.search(query)}
        except YouTubeError as e:
            return {"configured": True, "results": [], "error": str(e)}

    # ------------------------------------------------------------ anime (the separate Anime tab)
    def anime_household(user: User) -> None:
        if user.role not in {"owner", "family"}:
            raise HTTPException(403, "Not allowed.")
        if not anime.enabled:
            raise HTTPException(404, "Anime is off.")

    def anime_limit(user: User, key: str, per_min: int = 20) -> None:
        if not limiter.allow(f"anime-{key}:{user.id}", per_min, 60):
            raise HTTPException(429, "Slow down a little.")

    @app.get("/api/anime/search")
    async def anime_search(user: Authed, q: str = "", page: int = Query(1, ge=1, le=10)):
        anime_household(user)
        query = q.strip()[:120]
        if not query:
            return {"results": []}
        anime_limit(user, "search")
        try:
            return {"results": await anime.search(query, page)}
        except anime_lib.AnimeError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/anime/airing")
    async def anime_airing(user: Authed, page: int = Query(1, ge=1, le=10)):
        anime_household(user)
        anime_limit(user, "airing")
        try:
            return {"results": await anime.airing(page)}
        except anime_lib.AnimeError as e:
            raise HTTPException(502, str(e)) from None

    @app.post("/api/anime/watched")
    async def anime_watched(body: AnimeWatchedBody, user: Mutating):
        """The panel tells Eden what was just played, so Eden knows what this person is watching."""
        anime_household(user)
        anime_limit(user, "watched", 30)
        session, episode = body.session.strip().lower(), body.episode_session.strip().lower()
        if not anime_lib.SLUG.fullmatch(session) or (episode and not anime_lib.SLUG.fullmatch(episode)):
            raise HTTPException(400, "That anime link is not valid.")
        title = anime_lib._text(body.title, 200)
        if not title:
            raise HTTPException(422, "That title is empty.")
        services.anime_watch.upsert(user.id, session, title, body.number, episode)
        return {"ok": True}

    @app.get("/api/anime/news")
    async def anime_news(user: Authed, force: bool = False):
        anime_household(user)
        anime_limit(user, "news", 30)
        return await services.anime_news.all(force)

    @app.get("/api/anime/tracker")
    async def anime_tracker(user: Authed):
        anime_household(user)
        anime_limit(user, "tracker", 60)
        return {"tracked": services.anime_watch.list(user.id, 20)}

    @app.post("/api/anime/tracker")
    async def anime_tracker_edit(body: AnimeTrackerBody, user: Mutating):
        anime_household(user)
        anime_limit(user, "tracker-edit", 30)
        session = body.session.strip().lower()
        if not anime_lib.SLUG.fullmatch(session):
            raise HTTPException(400, "That anime link is not valid.")
        if body.remove:
            return {"ok": True, "removed": services.anime_watch.remove(user.id, session)}
        title = anime_lib._text(body.title, 200)
        if not title:
            raise HTTPException(422, "That title is empty.")
        services.anime_watch.upsert(user.id, session, title, body.number, "")
        return {"ok": True}

    picks_cache: dict[int, tuple[float, tuple, dict]] = {}   # per person: when, watched titles, last personal picks

    @app.post("/api/anime/recommend")
    async def anime_recommend(body: AnimePicksBody, user: Mutating):
        """What Eden thinks this person would like: memory and watch history in, catalogue titles out."""
        anime_household(user)
        anime_limit(user, "recommend", 6)
        known = [r["title"] for r in services.anime_watch.list(user.id, 12)]   # what Eden has seen them play or track
        watched = anime_picks.clean_watched(list(body.watched) + known)
        cached = picks_cache.get(user.id)
        if cached and not body.refresh and cached[1] == tuple(watched) and time.monotonic() - cached[0] < 1800:
            return cached[2]
        shown = [r["title"] for r in cached[2]["results"]] if cached and body.refresh else []
        try:
            out = await anime_picks.recommend(services.memory, router, anime, user.id, watched, shown)
            if out is None:   # no model, or nothing it chose is in the catalogue: show what is airing instead
                rows = anime_picks.without_watched(await anime.airing(), watched)
                return {"results": rows, "personal": False}
        except anime_lib.AnimeError as e:
            raise HTTPException(502, str(e)) from None
        picks_cache[user.id] = (time.monotonic(), tuple(watched), out)
        if len(picks_cache) > 50:
            picks_cache.pop(next(iter(picks_cache)))
        return out

    @app.get("/api/anime/details")
    async def anime_details(user: Authed, session: str = ""):
        anime_household(user)
        if not anime_lib.SLUG.fullmatch(session.strip().lower()):
            raise HTTPException(400, "That anime link is not valid.")
        anime_limit(user, "details")
        try:
            return await anime.details(session.strip())
        except anime_lib.AnimeError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/anime/episodes")
    async def anime_episodes(user: Authed, session: str = "", page: int = Query(1, ge=1, le=10)):
        anime_household(user)
        if not anime_lib.SLUG.fullmatch(session.strip().lower()):
            raise HTTPException(400, "That anime link is not valid.")
        anime_limit(user, "episodes")
        try:
            return await anime.episodes(session.strip(), page)
        except anime_lib.AnimeError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/anime/sources")
    async def anime_sources(user: Authed, anime_session: str = "", episode_session: str = ""):
        anime_household(user)
        if not (anime_lib.SLUG.fullmatch(anime_session.strip().lower())
                and anime_lib.SLUG.fullmatch(episode_session.strip().lower())):
            raise HTTPException(400, "That episode link is not valid.")
        anime_limit(user, "sources")
        try:
            return {"sources": await anime.sources(anime_session.strip(), episode_session.strip())}
        except anime_lib.AnimeError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/anime/hls")
    async def anime_hls(user: Authed, u: str = ""):
        anime_household(user)
        anime_limit(user, "hls", 1200)
        try:
            upstream, ctype = await anime.stream(u)
        except anime_lib.AnimeError as e:
            raise HTTPException(502, str(e)) from None

        async def body():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(body(), media_type=ctype,
                                 headers={"Cache-Control": "private, max-age=300"})

    @app.get("/api/anime/image")
    async def anime_image(user: Authed, u: str = "", hq: bool = False):
        """Posters are fetched by Eden, so the browser never contacts the catalogue site."""
        anime_household(user)
        anime_limit(user, "image", 60)
        try:
            body, ctype = await anime.image(u, hq)
        except anime_lib.AnimeError as e:
            raise HTTPException(404, str(e)) from None
        return Response(body, media_type=ctype, headers={
            "Cache-Control": "private, max-age=86400" if hq else "private, max-age=3600",
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"})

    # ------------------------------------------------------------ manga (the separate Manga tab)
    def manga_household(user: User) -> None:
        if user.role not in {"owner", "family"}:
            raise HTTPException(403, "Not allowed.")
        if not manga.enabled:
            raise HTTPException(404, "Manga is off.")

    def manga_limit(user: User, key: str, per_min: int = 20) -> None:
        if not limiter.allow(f"manga-{key}:{user.id}", per_min, 60):
            raise HTTPException(429, "Slow down a little.")

    @app.get("/api/manga/search")
    async def manga_search(user: Authed, q: str = "", page: int = Query(1, ge=1, le=10)):
        manga_household(user)
        query = q.strip()[:120]
        if not query:
            return {"results": []}
        manga_limit(user, "search")
        try:
            return {"results": await manga.search(query, page)}
        except manga_lib.MangaError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/manga/recent")
    async def manga_recent(user: Authed, page: int = Query(1, ge=1, le=10)):
        manga_household(user)
        manga_limit(user, "recent")
        try:
            return {"results": await manga.recent(page)}
        except manga_lib.MangaError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/manga/details")
    async def manga_details(user: Authed, slug: str = ""):
        manga_household(user)
        ident = slug.strip().lower()
        if not manga_lib.SLUG.fullmatch(ident):
            raise HTTPException(400, "That manga link is not valid.")
        manga_limit(user, "details")
        try:
            return await manga.details(ident)
        except manga_lib.MangaError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/manga/chapters")
    async def manga_chapters(user: Authed, slug: str = ""):
        manga_household(user)
        ident = slug.strip().lower()
        if not manga_lib.SLUG.fullmatch(ident):
            raise HTTPException(400, "That manga link is not valid.")
        manga_limit(user, "chapters")
        try:
            return {"chapters": await manga.chapters(ident)}
        except manga_lib.MangaError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/manga/pages")
    async def manga_pages(user: Authed, chapter: str = ""):
        manga_household(user)
        ident = chapter.strip().lower()
        if not manga_lib.CHAPTER_SLUG.fullmatch(ident):
            raise HTTPException(400, "That chapter link is not valid.")
        manga_limit(user, "pages")
        try:
            return await manga.pages(ident)
        except manga_lib.MangaError as e:
            raise HTTPException(502, str(e)) from None

    @app.get("/api/manga/image")
    async def manga_image(user: Authed, u: str = ""):
        """Covers/pages are fetched by Eden, so the browser never contacts the manga site/CDN."""
        manga_household(user)
        manga_limit(user, "image", 120)
        try:
            body, ctype = await manga.image(u)
        except manga_lib.MangaError as e:
            raise HTTPException(404, str(e)) from None
        return Response(body, media_type=ctype, headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"})

    manga_release_ttl = 60   # check the same bookmarks at most every minute unless asked to refresh

    def manga_store_history(user_id: int, rows: list[dict]) -> int:
        """Merge mgeko's reading history into Eden without moving a bookmark backwards."""
        watch, stored = services.manga_watch, 0
        for row in rows:
            slug, chapter = row.get("slug"), row.get("chapter")
            if not slug or not chapter:
                continue
            watch.record_read(user_id, slug, row.get("title") or slug, chapter, row.get("cover") or "",
                              row.get("chapter_title") or "", read_at=row.get("read_at"))
            stored += 1
            bookmark = watch.get(user_id, slug)
            if not bookmark:
                continue
            old = manga_lib._chapter_number(bookmark.get("seen_chapter") or "", "")
            new = manga_lib._chapter_number(chapter, row.get("chapter_title") or "")
            if new is not None and (old is None or new > old):
                watch.mark_seen(user_id, slug, chapter)
        return stored

    @app.get("/api/manga/bookmarks")
    async def manga_bookmarks(user: Authed):
        manga_household(user)
        return {"bookmarks": services.manga_watch.list(user.id, 40)}

    @app.post("/api/manga/bookmark")
    async def manga_bookmark(body: MangaBookmarkBody, user: Mutating):
        manga_household(user)
        manga_limit(user, "bookmark", 30)
        slug = body.slug.strip().lower()
        if not manga_lib.SLUG.fullmatch(slug):
            raise HTTPException(400, "That manga link is not valid.")
        watch, title = services.manga_watch, manga_lib._text(body.title, 200) or slug
        if body.remove:
            return {"removed": watch.remove(user.id, slug), "title": title}
        if watch.get(user.id, slug):
            watch.add(user.id, slug, title, body.cover)
            return {"bookmarked": True, "title": title}
        latest = {}
        try:
            chapters = await manga.chapters(slug)
            if chapters:
                latest = chapters[-1]
        except manga_lib.MangaError:
            pass
        watch.add(user.id, slug, title, body.cover, latest.get("slug", ""), latest.get("title", ""),
                  latest.get("released_at") or 0)
        return {"bookmarked": True, "title": title}

    @app.post("/api/manga/seen")
    async def manga_seen(body: MangaSeenBody, user: Mutating):
        manga_household(user)
        manga_limit(user, "seen", 60)
        slug = body.slug.strip().lower()
        chapter = body.chapter.strip().lower()
        if not manga_lib.SLUG.fullmatch(slug):
            raise HTTPException(400, "That manga link is not valid.")
        if chapter and not manga_lib.CHAPTER_SLUG.fullmatch(chapter):
            raise HTTPException(400, "That chapter link is not valid.")
        services.manga_watch.mark_seen(user.id, slug, chapter)
        title = manga_lib._text(body.title, 200) or slug
        services.manga_watch.record_read(user.id, slug, title, chapter, body.cover.strip(),
                                        manga_lib._text(body.chapter_title, 240) or "")
        return {"ok": True}

    @app.get("/api/manga/history")
    async def manga_history(user: Authed):
        manga_household(user)
        return {"history": services.manga_watch.recent_reads(user.id, 12)}

    @app.get("/api/manga/releases")
    async def manga_releases(user: Authed, refresh: bool = False):
        manga_household(user)
        manga_limit(user, "releases", 30)
        watch = services.manga_watch
        rows = watch.list(user.id, 40)
        gate, now = asyncio.Semaphore(4), time.time()

        async def one(row: dict) -> dict:
            fresh_count = 1 if row["latest_chapter"] and row["latest_chapter"] != row["seen_chapter"] else 0
            if not refresh and row["checked_at"] and now - row["checked_at"] < manga_release_ttl:
                return {**row, "new": fresh_count, "new_chapters": []}
            async with gate:
                try:
                    chapters = await manga.chapters(row["slug"])
                except manga_lib.MangaError as e:
                    return {**row, "error": str(e), "new": 0, "new_chapters": []}
            if not chapters:
                return {**row, "new": 0, "new_chapters": []}
            newest, seen = chapters[-1], row["seen_chapter"]
            latest_at = newest.get("released_at") or row.get("latest_at", 0)
            if not seen:
                watch.record_check(user.id, row["slug"], newest["slug"], newest["title"],
                                   latest_at=latest_at, baseline=True)
                return {**row, "latest_chapter": newest["slug"], "latest_title": newest["title"],
                        "latest_at": latest_at, "new": 0, "new_chapters": []}
            idx = next((i for i, c in enumerate(chapters) if c["slug"] == seen), None)
            fresh = chapters[idx + 1:] if idx is not None else (
                [newest] if newest["slug"] != seen else [])
            watch.record_check(user.id, row["slug"], newest["slug"], newest["title"], latest_at=latest_at)
            return {**row, "latest_chapter": newest["slug"], "latest_title": newest["title"],
                    "latest_at": latest_at, "new": len(fresh),
                    "new_chapters": [{"slug": c["slug"], "title": c["title"],
                                      "released_at": c.get("released_at") or 0} for c in fresh[-3:]]}

        bookmarks = list(await asyncio.gather(*(one(r) for r in rows)))
        return {"bookmarks": bookmarks, "updated": sum(1 for b in bookmarks if b.get("new")),
                "total_new": sum(b.get("new", 0) for b in bookmarks),
                "signed_in": services.mgeko.signed_in(user.id)}

    @app.get("/api/manga/account")
    async def manga_account(user: Authed):
        manga_household(user)
        return {"signed_in": services.mgeko.signed_in(user.id)}

    @app.post("/api/manga/account/login")
    async def manga_account_login(body: MangaLoginBody, user: Mutating):
        manga_household(user)
        manga_limit(user, "login", 6)
        try:
            await services.mgeko.login(user.id, body.username, body.password)
        except MgekoAuthError as e:
            raise HTTPException(401, str(e)) from None
        try:
            manga_store_history(user.id, await services.mgeko.import_history(user.id))
        except MgekoAuthError:
            pass   # signing in still succeeds if the history page is unavailable
        return {"signed_in": True}

    @app.post("/api/manga/account/logout")
    async def manga_account_logout(user: Mutating):
        manga_household(user)
        services.mgeko.clear(user.id)
        return {"signed_in": False}

    @app.post("/api/manga/import")
    async def manga_import(user: Mutating):
        manga_household(user)
        manga_limit(user, "import", 6)
        try:
            history = await services.mgeko.import_history(user.id)
        except MgekoAuthError:
            history = []
        stored_history = manga_store_history(user.id, history)
        try:
            cards = await services.mgeko.import_bookmarks(user.id)
        except MgekoAuthError as e:
            if not stored_history:
                raise HTTPException(400, str(e)) from None
            cards = []   # history was saved even if the bookmark panel had nothing
        watch = services.manga_watch
        added, skipped = [], []
        for card in cards:
            slug = card.get("slug")
            if not slug:
                continue
            if watch.get(user.id, slug):
                skipped.append(slug)
                continue
            watch.add(user.id, slug, card.get("title") or slug, card.get("cover") or "")
            added.append({"slug": slug, "title": card.get("title") or slug})
        return {"added": added, "skipped": skipped, "history": stored_history, "signed_in": True}

    def code_household(user: User, write: bool = False) -> None:
        allowed = {"owner"} if write else {"owner", "family"}
        if user.role not in allowed:
            raise HTTPException(403, "Owner only." if write else "Not allowed.")
        if not services.code.enabled:
            raise HTTPException(404, "Code harness is off.")

    def code_limit(user: User, key: str, per_min: int = 12) -> None:
        if not limiter.allow(f"code-{key}:{user.id}", per_min, 60):
            raise HTTPException(429, "Slow down a little.")

    @app.get("/api/code/status")
    async def code_status(user: Authed):
        if user.role not in {"owner", "family"}:
            raise HTTPException(403, "Not allowed.")
        return await services.code.status()

    @app.post("/api/code/run")
    async def code_run(body: CodeRunBody, user: Mutating):
        code_household(user, write=True)
        code_limit(user, "run")
        result = await services.code.submit(body.prompt)
        if result.get("ok"):
            services.audit.append(f"user:{user.name}", "code.run", {"job": result.get("id")})
        return result

    @app.get("/api/code/jobs")
    async def code_jobs(user: Authed, limit: int = Query(10, ge=1, le=20)):
        code_household(user)
        code_limit(user, "read", 30)
        return await services.code.jobs(limit)

    @app.get("/api/code/jobs/{job_id}")
    async def code_job(job_id: str, user: Authed):
        code_household(user)
        code_limit(user, "read", 30)
        return await services.code.job(job_id[:40])

    @app.post("/api/code/cancel/{job_id}")
    async def code_cancel(job_id: str, user: Mutating):
        code_household(user, write=True)
        code_limit(user, "run")
        result = await services.code.cancel(job_id[:40])
        services.audit.append(f"user:{user.name}", "code.cancel", {"job": job_id[:40]})
        return result

    # ------------------------------------------------------------ home widgets + to-do list
    @app.get("/api/home/widgets")
    async def get_home_widgets(user: Authed):
        return {"widgets": services.home_widgets.get(user.id),
                "layout": services.home_widgets.get_layout(user.id)}

    @app.put("/api/home/widgets")
    async def save_home_widgets(body: HomeWidgetsBody, user: Mutating):
        if not limiter.allow(f"home-widgets:{user.id}", 30, 60):
            raise HTTPException(429, "Slow down a little.")
        widgets = services.home_widgets.set(user.id, body.widgets, body.layout)
        layout = services.home_widgets.get_layout(user.id)
        services.audit.append(f"user:{user.name}", "home.widgets", {"widgets": widgets, "layout": layout})
        return {"widgets": widgets, "layout": layout}

    @app.get("/api/todos")
    async def list_todos(user: Authed):
        return {"todos": services.todos.list(user.id)}

    @app.post("/api/todos")
    async def add_todo(body: TodoBody, user: Mutating):
        if not limiter.allow(f"todos-write:{user.id}", 60, 60):
            raise HTTPException(429, "Slow down a little.")
        text = " ".join(body.text.split())
        if not text:
            raise HTTPException(422, "Enter a reminder.")
        return {"todo": services.todos.add(user.id, text[:200])}

    @app.post("/api/todos/{todo_id}")
    async def set_todo(todo_id: int, body: TodoDoneBody, user: Mutating):
        if not limiter.allow(f"todos-write:{user.id}", 60, 60):
            raise HTTPException(429, "Slow down a little.")
        if not services.todos.set_done(user.id, todo_id, body.done):
            raise HTTPException(404, "Reminder not found.")
        return {"ok": True}

    @app.delete("/api/todos/{todo_id}")
    async def delete_todo(todo_id: int, user: Mutating):
        if not limiter.allow(f"todos-write:{user.id}", 60, 60):
            raise HTTPException(429, "Slow down a little.")
        if not services.todos.remove(user.id, todo_id):
            raise HTTPException(404, "Reminder not found.")
        return {"ok": True}

    @app.post("/api/spotify/control")
    async def spotify_control(body: SpotifyControlBody, user: Mutating):
        household(user)
        if body.action == "volume" and body.percent is None:
            raise HTTPException(422, "Volume needs a percent from 0 to 100.")
        args = {"percent": body.percent} if body.action == "volume" else {}
        res = await gateway.invoke(user, CONTROL_TOOLS[body.action], args, channel="text")
        if res.status != "ok":
            raise HTTPException(403, res.message or "Not allowed.")
        data = res.data or {}
        return {"error": data["error"]} if "error" in data else {"ok": True}

    @app.post("/api/spotify/play")
    async def spotify_play_exact(body: SpotifyPlayBody, user: Mutating):
        household(user)
        view_limit(user, "play", 30)
        asked = []
        forget = services.spotify.add_launcher(user.id, lambda: asked.append(True), live=False)
        try:
            try:
                if body.queue:
                    r = await services.spotify.call(user.id, "POST", "/me/player/queue", params={"uri": body.uri})
                else:
                    target = ({"uris": [body.uri]} if body.uri else {"uris": body.uris} if body.uris else {"context_uri": body.context})
                    r = await services.spotify.call(user.id, "PUT", "/me/player/play", json=target)
                if r.status_code == 404:
                    # No active device: ask any live panel to open Spotify, and mark this reply so the
                    # clicking panel opens it too, waits, and retries. The server does not block here.
                    services.spotify.request_launch(user.id)
            except PermissionError as e:
                return {"error": str(e)}
        finally:
            forget()
        if (err := spotify._friendly(r)):
            if asked:
                err["open_spotify"] = True
            return err
        detail = {"uri": body.uri} if body.uri else {"songs": len(body.uris)} if body.uris else {"context": body.context}
        services.audit.append(f"user:{user.name}", "spotify.queued" if body.queue else "spotify.played", detail)
        return {"ok": True}

    @app.post("/api/spotify/seek")
    async def spotify_seek(body: SpotifySeekBody, user: Mutating):
        household(user)
        view_limit(user, "seek", 30)
        try:
            r = await services.spotify.call(user.id, "PUT", "/me/player/seek", params={"position_ms": body.position_ms})
        except PermissionError as e:
            return {"error": str(e)}
        return spotify._friendly(r) or {"ok": True}

    # ------------------------------------------------------------ voice ID (local speaker check)
    MAX_CLIP = 16 * 32000  # 16 seconds of 16 kHz 16-bit audio

    async def read_clip(request: Request) -> bytes:
        if not request.headers.get("content-type", "").startswith("application/octet-stream"):
            raise HTTPException(415, "Send raw audio as application/octet-stream.")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_CLIP:
            raise HTTPException(413, "Recording too long.")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_CLIP:
                raise HTTPException(413, "Recording too long.")
        return bytes(body)

    def speaker_guard(user: User, key: str, limit: int) -> None:
        if not limiter.allow(f"{key}:{user.id}", limit, 60):
            raise HTTPException(429, "Too many attempts. Wait a minute.")

    @app.get("/api/speaker/status")
    async def speaker_status(user: Authed):
        return services.speaker.status(user)

    @app.post("/api/speaker/enrol/start")
    async def speaker_start(body: ApproveBody, user: Mutating):
        speaker_guard(user, "spk-start", 5)
        try:
            return {"prompts": services.speaker.start_enrolment(user, body.passphrase)}
        except SpeakerError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/speaker/enrol/sample")
    async def speaker_sample(index: int, request: Request, user: Mutating):
        speaker_guard(user, "spk-sample", 40)
        pcm = await read_clip(request)
        try:
            r = await services.speaker.add_sample(user, index, pcm)
        except SpeakerError as e:
            raise HTTPException(400, str(e))
        return r.__dict__

    @app.post("/api/speaker/enrol/finish")
    async def speaker_finish(user: Mutating):
        try:
            return services.speaker.finish_enrolment(user)
        except SpeakerError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/speaker/test")
    async def speaker_test(request: Request, user: Mutating):
        speaker_guard(user, "spk-test", 20)
        pcm = await read_clip(request)
        r = await services.speaker.verify(user, pcm)
        services.audit.append(f"user:{user.name}", "speaker.test", {"status": r.status, "score": r.score})
        return r.__dict__

    @app.post("/api/speaker/delete")
    async def speaker_delete(body: ApproveBody, user: Mutating):
        speaker_guard(user, "spk-delete", 5)
        if not services.speaker.delete(user, body.passphrase):
            raise HTTPException(400, "Passphrase incorrect.")
        return {"ok": True}

    # ------------------------------------------------------------ voice events (admin panel feed)
    def visible_event(event: dict, viewer: User) -> bool:
        """Owners see every session, including wake-device ones; everyone else only sees their own."""
        return viewer.role == "owner" or event.get("user_id") == viewer.id

    def sse_packet(event: dict) -> str:
        data = json.dumps(event, separators=(",", ":"), ensure_ascii=True)
        return f"id: {event['id']}\nevent: {event['kind']}\ndata: {data}\n\n"

    @app.get("/api/voice/events")
    async def voice_events(user: Authed, since: int = 0, limit: int = 100):
        rows = services.events.history(since, min(max(limit, 1), 200),
                                       user_id=None if user.role == "owner" else user.id)
        return {"events": rows}

    @app.get("/api/voice/stream")
    async def voice_stream(request: Request, user: Authed):
        raw_since = request.headers.get("last-event-id") or request.query_params.get("since", "0")
        try:
            since = max(0, int(raw_since))
        except (TypeError, ValueError):
            since = 0

        async def packets():
            queue, backlog = await services.events.subscribe(since)
            try:
                for event in backlog:
                    if visible_event(event, user):
                        yield sse_packet(event)
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=SSE_HEARTBEAT_S)
                    except asyncio.TimeoutError:
                        yield ": heartbeat\n\n"
                        continue
                    if visible_event(event, user):
                        yield sse_packet(event)
            finally:
                services.events.unsubscribe(queue)

        return StreamingResponse(packets(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        })

    # ------------------------------------------------------------ voice
    @app.websocket("/ws/voice")
    async def voice(ws: WebSocket):
        if ws.headers.get("origin") != settings.public_origin:
            await ws.close(code=4403)
            return
        res = services.users.get_session(ws.cookies.get(COOKIE))
        if not res:
            await ws.close(code=4401)
            return
        user = res[0]
        if user.id in active_voice:
            await ws.close(code=4409)
            return
        active_voice.add(user.id)   # reserved BEFORE any await, so two quick connections cannot both get in
        forget_launcher = None
        try:
            await ws.accept()
            forget_launcher = services.spotify.add_launcher(user.id, launch_sender(ws))
            await run_voice_session(ws, user, services, registry, gateway, agent, services.speaker)
        except VoiceError as e:
            await ws.send_json({"type": "error", "text": str(e)})
        except Exception as e:
            log.warning("voice session error: %s", type(e).__name__)
        finally:
            if forget_launcher:
                forget_launcher()
            active_voice.discard(user.id)
            try:
                await ws.close()
            except Exception:
                pass

    @app.websocket("/ws/wake-live")
    async def wake_live(ws: WebSocket):
        """Panel tab as microphone/speaker for always-listening sessions. The voice slot is reserved only on a wake."""
        if ws.headers.get("origin") != settings.public_origin:
            await ws.close(code=4403)
            return
        ip = websocket_client_ip(ws)
        if not limiter.allow(f"wake-auth:{ip}", 20, 60):
            await ws.close(code=4429)
            return
        res = services.users.get_session(ws.cookies.get(COOKIE))
        if not res:
            await ws.close(code=4401)
            return
        user = res[0]
        if user.role not in ("owner", "family"):
            await ws.close(code=4401)
            return
        token = settings.wake_token()
        if not settings.wake_available or not token:
            await ws.close(code=4404)
            return
        await ws.accept()
        reserved = False

        def try_reserve() -> bool:
            nonlocal reserved
            if user.id in active_voice:
                return False
            active_voice.add(user.id)   # atomic in the event loop, so two wakes cannot both get in
            reserved = True
            return True

        def release() -> None:
            nonlocal reserved
            if reserved:
                active_voice.discard(user.id)
                reserved = False

        forget_launcher = services.spotify.add_launcher(user.id, launch_sender(ws))
        forget_panel = services.panel.add(user.id, ws_sender(ws, launch_tasks))
        hub = WakeHub(browser=ws, user=user, services=services, registry=registry, gateway=gateway,
                      agent=agent, speaker=services.speaker, token=token,
                      url=settings.wake_service_url, try_reserve=try_reserve, release=release)
        try:
            await hub.run()
        except Exception as exc:
            log.warning("wake-live session error: %s", type(exc).__name__)
        finally:
            forget_launcher()
            forget_panel()
            release()
            try:
                await ws.close()
            except Exception:
                pass

    @app.websocket("/ws/wake")
    async def wake(ws: WebSocket):
        """Voice sessions for the wake-word program on this PC. It signs in with a device token (Authorization: Bearer),
        which a web page cannot send, and it must not send an Origin header, which every browser does."""
        if ws.headers.get("origin") is not None:
            await ws.close(code=4403)
            return
        ip = websocket_client_ip(ws)
        if not limiter.allow(f"wake-auth:{ip}", 20, 60):
            await ws.close(code=4429)
            return
        auth = ws.headers.get("authorization", "")
        device = services.devices.authenticate(auth[7:].strip() if auth[:7].lower() == "bearer " else "")
        user = services.users.get(device.user_id) if device else None
        if not device or not user or user.role not in ("owner", "family"):
            await ws.close(code=4401)
            return
        if not limiter.allow(f"wake-session:{device.id}", settings.wake_max_per_hour, 3600):
            services.audit.append(f"device:{device.name}", "wake.rate_limited", {})
            await ws.accept()
            await ws.send_json({"type": "error", "text": "Too many wake sessions this hour."})
            await ws.close(code=4429)
            return
        if user.id in active_voice:
            await ws.accept()
            await ws.send_json({"type": "error", "text": "A voice session is already running for this person."})
            await ws.close(code=4409)
            return
        active_voice.add(user.id)   # reserved before the first await
        try:
            await ws.accept()
            await run_voice_session(ws, user, services, registry, gateway, agent, services.speaker,
                                    wake=True, device_name=device.name, source="wake-device")
        except VoiceError as e:
            await ws.send_json({"type": "error", "text": str(e)})
        except Exception as e:
            log.warning("wake session error: %s", type(e).__name__)
        finally:
            active_voice.discard(user.id)
            try:
                await ws.close()
            except Exception:
                pass

    return app
