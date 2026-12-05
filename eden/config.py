"""Settings. Secrets come from Docker secret files (NAME_FILE) or, for local dev only, plain env vars."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

try:
    import zoneinfo
except ImportError:
    zoneinfo = None

log = logging.getLogger("eden.config")

# Every outbound host Eden may talk to. Anything else is blocked in code (see egress.py).
# On a Linux server, mirror this list in the host firewall as a second layer.
ALLOWED_HOSTS = frozenset({
    "generativelanguage.googleapis.com",  # Gemini text + Gemini Live
    "api.openai.com",                      # OpenAI backup
    "api.groq.com",                        # Groq backup
    "openrouter.ai",                       # OpenRouter backup
    "api.spotify.com",
    "accounts.spotify.com",
    "i.scdn.co",                           # Spotify album art, fetched by the server for the panel's player card
    "mosaic.scdn.co",                      # Spotify playlist mosaics, fetched for the panel's playlist cards
    # Spotify's other playlist cover servers (must match music.COVER_HOSTS)
    "image-cdn-ak.spotifycdn.com", "image-cdn-fa.spotifycdn.com", "pickasso.spotifycdn.com",
    "seed-mix-image.spotifycdn.com", "thisis-images.spotifycdn.com", "blend-playlist-covers.spotifycdn.com",
    "daylist.spotifycdn.com", "mixed-media-images.spotifycdn.com", "wrapped-images.spotifycdn.com",
    "thisis-images.scdn.co", "charts-images.scdn.co", "daily-mix.scdn.co", "dailymix-images.scdn.co",
    "newjams-images.scdn.co", "lineup-images.scdn.co", "seeded-session-images.scdn.co",
    "api.open-meteo.com",                  # weather, no key needed
    "geocoding-api.open-meteo.com",        # weather for a named place, no key needed
    "api.search.brave.com",                # web + image search (needs BRAVE_API_KEY)
})

# Anime tab. Only these exact hosts are reachable; no redirects and no remote script execution.
KAA_HOSTS = frozenset({"kaa.lt", "kaa.si", "kaa.to", "kaa.rs", "kickassanime.cx"})
ANIME_HOSTS = frozenset({"kickassanime.com.es"}) | KAA_HOSTS
ANIME_IMAGE_HOSTS = frozenset({"kickassanime.com.es", "aniwatchtv.ws", "cdn.anipixcdn.co",
                               "s4.anilist.co"}) | KAA_HOSTS
ANIME_PLAYER_HOSTS = frozenset()  # all playback is proxied HLS; no third-party player frames
ANIME_NEWS_HOSTS = frozenset({"animeschedule.net", "www.animeschedule.net", "www.livechart.me"})

# Manga tab. Only these exact hosts are reachable; no redirects and no remote script execution.
MANGA_HOSTS = frozenset({"www.mgeko.cc", "mgeko.cc"})
MANGA_IMAGE_HOSTS = frozenset({
    "www.mgeko.cc", "mgeko.cc",
    "imgsrv1.com", "imgsrv2.com", "imgsrv3.com", "imgsrv4.com", "imgsrv5.com",
    "imgsrv6.com", "imgsrv7.com", "imgsrv8.com", "imgsrv9.com", "imgsrv10.com",
    "imgsrv11.com", "imgsrv12.com", "imgsrv13.com", "imgsrv14.com", "imgsrv15.com",
    "imgsrv16.com", "imgsrv17.com", "imgsrv18.com", "imgsrv19.com", "imgsrv20.com",
})


def read_secret(name: str, default: str = "") -> str:
    path = os.environ.get(f"{name}_FILE")
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8").strip()
    return os.environ.get(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _float(name: str, default: float | None = None) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning("%s=%r is not a valid float; using default %r.", name, raw, default)
        return default


def _int(name: str, default: int | None = None) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r is not a valid int; using default %r.", name, raw, default)
        return default


def _int_or(name: str, default: int) -> int:
    """Like _int but returns default only if env var is unset, not when it's '0'."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r is not a valid int; using default %r.", name, raw, default)
        return default


def _validate_timezone(tz: str) -> str:
    """Validate IANA timezone name; fall back to UTC with a warning."""
    tz = tz.strip()
    if not tz:
        return "UTC"
    if zoneinfo is not None:
        try:
            zoneinfo.ZoneInfo(tz)
            return tz
        except Exception:
            log.warning("TIMEZONE=%r is not a valid IANA zone; using UTC.", tz)
            return "UTC"
    # Fallback: basic format check if zoneinfo unavailable
    if "/" in tz or tz == "UTC":
        return tz
    log.warning("TIMEZONE=%r has unexpected format; using UTC.", tz)
    return "UTC"


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("/data")
    # Fallback only: Spotify OAuth returns to the origin the panel was actually opened at. Use 127.0.0.1,
    # not localhost, in the fallback (Spotify rejects localhost redirect URIs).
    public_origin: str = "http://127.0.0.1:8080"
    cookie_secure: bool = False  # set True once the panel is served over HTTPS
    # When True, trust X-Forwarded-For for client IP (behind Caddy/proxy).
    # Desktop build: False (direct browser connection). Docker: True.
    proxied: bool = False
    # Beta builds: when True every feature needs a valid serial key that includes it (owners too). When False
    # (self-hosted default) only code and wake-word are key-gated, exactly as before.
    license_required: bool = False
    license_public_key: str = ""   # overrides the key built into eden/licensing.py
    session_hours: int = 12
    max_failed_logins: int = 5
    lockout_minutes: int = 15

    gemini_api_key: str = ""
    openai_api_key: str = ""
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    master_key: str = ""  # Fernet key; encrypts stored tokens
    outbound_proxy: str = ""  # optional e.g. http://user:pass@host:port; routes egress through your proxy

    gemini_model: str = "gemini-3.8-flash"
    gemini_fallback_model: str = ""   # optional second Gemini model, tried if the main one is overloaded
    gemini_live_model: str = "gemini-3.8-live"
    gemini_voice: str = "Kore"
    live_ws_url: str = (
        "wss://generativelanguage.googleapis.com/ws/"
        "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    )
    openai_model: str = "gpt-6-luna"
    openai_include_reasoning: bool = True
    groq_model: str = "openai/gpt-oss-120b"        # must support tool calling
    openrouter_model: str = "openai/gpt-oss-120b"  # must support tool calling
    provider_order: tuple[str, ...] = ("gemini", "gemini-backup", "groq", "openrouter", "openai")
    llm_rpm: int = 30                 # most calls per minute Eden makes to each AI provider; 0 = no limit
    llm_rpm_overrides: str = ""       # per provider, e.g. "gemini=10,groq=25"; beats llm_rpm for the names listed

    timezone: str = "UTC"
    home_lat: float | None = None
    home_lon: float | None = None
    spotify_client_id: str = ""
    brave_api_key: str = ""                 # web + image search; empty = search off
    brave_monthly_limit: int = 1000         # hard cap on search requests per month (Brave bills per request)
    brave_image_hosts: tuple[str, ...] = ("imgs.search.brave.com",)   # where Brave serves image thumbnails
    youtube_api_key: str = ""               # finds the music video for the full screen player; empty = no video
    anime_enabled: bool = True              # Anime tab: fixed KAA/AniWatch hosts, no keys, no remote scripts
    anime_base: str = "https://kickassanime.com.es"  # must be a host in ANIME_HOSTS
    anime_bridge_url: str = ""              # optional self-hosted bridge; when set, Eden uses it instead of scraping KickAssAnime
    manga_enabled: bool = True              # Manga tab: fixed mgeko hosts, no keys, no remote scripts
    manga_base: str = "https://www.mgeko.cc"  # must be a host in MANGA_HOSTS
    code_harness_enabled: bool = False      # Code tab: internal harness sidecar, no provider names in the UI
    code_harness_url: str = "http://code:9300"
    code_harness_token_file: str = ""       # shared secret for the internal harness sidecar
    web_fetch: bool = True                  # may Eden read web pages you or she pick (SSRF-hardened)
    builder_name: str = ""  # blank = use the owner's display name
    voice_max_minutes: int = 20
    voice_log_days: int = 7       # how long voice-session events stay in the database
    auto_learn: bool = False      # learn facts and summarise conversations in the background (on via AUTO_LEARN in .env)
    summary_every: int = 12       # summarise after this many new messages from the person
    # Local speaker check. Empty URL = feature off. The service runs on an internal Docker network.
    speaker_url: str = ""
    speaker_threshold: float = 0.6        # cosine similarity needed to count as "same voice". CALIBRATE this.
    speaker_check_seconds: float = 3.0    # seconds of speech needed before the check
    speaker_recheck_seconds: float = 30.0  # re-check during a session after this much more speech
    speaker_samples: int = 5              # recordings needed to enrol
    # Wake word (a native program on your PC, see wake/README.md). Defaults match the stock "hey jarvis" model.
    wake_phrase: str = "Hey Jarvis"       # what you say; also read aloud during Voice ID enrolment. Must match the model.
    wake_samples: int = 0                 # extra enrolment recordings of the wake phrase (3 is good; .env.example sets it)
    wake_check_seconds: float = 2.0       # seconds of speech (the wake phrase counts) wanted for the voice check
    wake_min_seconds: float = 1.0         # least speech accepted once the grace time has passed
    wake_grace_seconds: float = 3.0       # after this long, check with whatever speech there is (if >= min)
    wake_verify_timeout: float = 8.0      # give up if there is still not enough speech
    wake_mismatch: str = "limited"        # "limited": other voices get time + weather. "ignore": no session at all.
    wake_max_per_hour: int = 40           # sessions one device may open per hour (each one uses Gemini Live)
    wake_idle_seconds: float = 180.0      # follow-up window after an answer, and backstop with no audio at all
    wake_service_url: str = ""            # local detection container; empty = feature off
    wake_token_file: str = ""             # shared secret for the local detection container
    authenticator_token: str = ""         # admin token for serial key management (Eden Authenticator service)
    update_enabled: bool = True            # check GitHub releases for newer Eden versions
    update_repo: str = "Greyphr/project-eden"  # owner/name of the release repository
    update_channel: str = "stable"        # stable (latest release) or prerelease
    update_check_hours: int = 6           # background check interval
    update_apply_enabled: bool = True     # allow the owner to queue a host-side update request
    update_request_dir: str = "/data/update"  # where scripts/update.sh looks for request.json
    github_token: str = ""               # optional, raises GitHub's anonymous rate limit
    extra_allowed_hosts: tuple[str, ...] = ()  # tests only

    def llm_rate_limits(self) -> dict[str, int]:
        """Calls per minute for each provider name (0 = unlimited): llm_rpm, then the overrides on top."""
        limits = {n: max(0, self.llm_rpm) for n in self.provider_order}
        for part in self.llm_rpm_overrides.split(","):
            name, _, num = part.partition("=")
            name = name.strip().lower()
            try:
                if name and num.strip():
                    limits[name] = max(0, int(num))
            except ValueError:
                log.warning("LLM_RPM_OVERRIDES entry %r is not name=number; ignoring it.", part.strip())
        return limits

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "eden.sqlite3"

    @property
    def wake_available(self) -> bool:
        return bool(self.wake_service_url and self.wake_token_file and Path(self.wake_token_file).is_file())

    @property
    def code_harness_available(self) -> bool:
        return bool(self.code_harness_enabled and self.code_harness_token_file and Path(self.code_harness_token_file).is_file())

    def code_harness_token(self) -> str:
        """Read the internal harness secret. Never log its value."""
        if not self.code_harness_token_file:
            return ""
        try:
            return Path(self.code_harness_token_file).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def wake_token(self) -> str:
        """Read the internal wake secret. Never log its value."""
        if not self.wake_token_file:
            return ""
        try:
            return Path(self.wake_token_file).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    @property
    def allowed_hosts(self) -> frozenset[str]:
        images = frozenset(self.brave_image_hosts) if self.brave_api_key else frozenset()
        video = frozenset({"www.googleapis.com"}) if self.youtube_api_key else frozenset()
        anime = (ANIME_HOSTS | ANIME_IMAGE_HOSTS | ANIME_PLAYER_HOSTS | ANIME_NEWS_HOSTS) if self.anime_enabled else frozenset()
        manga = (MANGA_HOSTS | MANGA_IMAGE_HOSTS) if self.manga_enabled else frozenset()
        harness = frozenset()
        if self.code_harness_enabled:
            try:
                h = urlparse(self.code_harness_url).hostname
                if h:
                    harness = frozenset({h})
            except ValueError:
                pass
        bridge = frozenset()
        if self.anime_enabled and self.anime_bridge_url:
            try:
                h = urlparse(self.anime_bridge_url).hostname
                if h:
                    bridge = frozenset({h})
            except ValueError:
                pass
        updates = frozenset({"api.github.com"}) if self.update_enabled else frozenset()
        return (ALLOWED_HOSTS | frozenset(self.extra_allowed_hosts) | images | video | anime | manga | harness | bridge
                | updates)

    @classmethod
    def load(cls) -> "Settings":
        e = os.environ.get
        anime_base = e("ANIME_BASE", cls.anime_base).strip().rstrip("/")
        try:
            anime_host = urlparse(anime_base).hostname
        except ValueError:
            anime_host = None
        if anime_host not in ANIME_HOSTS:
            log.warning("ANIME_BASE host is not allowed; using %s", cls.anime_base)
            anime_base = cls.anime_base
        anime_bridge_url = e("ANIME_BRIDGE_URL", "").strip().rstrip("/")
        manga_base = e("MANGA_BASE", cls.manga_base).strip().rstrip("/")
        try:
            manga_host = urlparse(manga_base).hostname
        except ValueError:
            manga_host = None
        if manga_host not in MANGA_HOSTS:
            log.warning("MANGA_BASE host is not allowed; using %s", cls.manga_base)
            manga_base = cls.manga_base
        return cls(
            data_dir=Path(e("DATA_DIR", "/data")),
            public_origin=e("PUBLIC_ORIGIN", "http://127.0.0.1:8080").rstrip("/"),
            cookie_secure=_bool("COOKIE_SECURE", False),
            proxied=_bool("PROXIED", False),
            license_required=_bool("LICENSE_REQUIRED", True),
            license_public_key=os.environ.get("LICENSE_PUBLIC_KEY", "").strip(),
            session_hours=_int("SESSION_HOURS", 12) or 12,
            gemini_api_key=read_secret("GEMINI_API_KEY"),
            openai_api_key=read_secret("OPENAI_API_KEY"),
            groq_api_key=read_secret("GROQ_API_KEY"),
            openrouter_api_key=read_secret("OPENROUTER_API_KEY"),
            master_key=read_secret("MASTER_KEY"),
            outbound_proxy=read_secret("OUTBOUND_PROXY"),
            gemini_model=e("GEMINI_MODEL", cls.gemini_model),
            gemini_fallback_model=e("GEMINI_FALLBACK_MODEL", "").strip(),
            gemini_live_model=e("GEMINI_LIVE_MODEL", cls.gemini_live_model),
            gemini_voice=e("GEMINI_VOICE", cls.gemini_voice),
            openai_model=e("OPENAI_MODEL", cls.openai_model),
            openai_include_reasoning=_bool("OPENAI_INCLUDE_REASONING", True),
            groq_model=e("GROQ_MODEL", cls.groq_model).strip(),
            openrouter_model=e("OPENROUTER_MODEL", cls.openrouter_model).strip(),
            provider_order=tuple(x.strip() for x in e("PROVIDER_ORDER", "gemini,gemini-backup,groq,openrouter,openai").split(",") if x.strip()),
            llm_rpm=max(0, _int_or("LLM_RPM", cls.llm_rpm)),
            llm_rpm_overrides=e("LLM_RPM_OVERRIDES", "").strip(),
            timezone=_validate_timezone(e("TIMEZONE", "UTC")),
            home_lat=_float("HOME_LAT"),
            home_lon=_float("HOME_LON"),
            spotify_client_id=e("SPOTIFY_CLIENT_ID", "").strip(),
            brave_api_key=read_secret("BRAVE_API_KEY"),
            youtube_api_key=read_secret("YOUTUBE_API_KEY"),
            anime_enabled=_bool("ANIME_ENABLED", True),
            anime_base=anime_base,
            anime_bridge_url=anime_bridge_url,
            manga_enabled=_bool("MANGA_ENABLED", True),
            manga_base=manga_base,
            code_harness_enabled=_bool("CODE_HARNESS_ENABLED", False),
            code_harness_url=e("CODE_HARNESS_URL", cls.code_harness_url).strip().rstrip("/"),
            code_harness_token_file=e("CODE_HARNESS_TOKEN_FILE", "").strip(),
            brave_monthly_limit=_int("BRAVE_MONTHLY_LIMIT", 1000) or 1000,
            brave_image_hosts=tuple(h.strip().lower() for h in e("BRAVE_IMAGE_HOSTS", "imgs.search.brave.com").split(",") if h.strip()),
            web_fetch=_bool("WEB_FETCH", True),
            builder_name=e("BUILDER_NAME", "").strip(),
            voice_max_minutes=_int("VOICE_MAX_MINUTES", 20) or 20,
            voice_log_days=max(0, _int("VOICE_LOG_DAYS", 7) or 7),
            auto_learn=_bool("AUTO_LEARN", True),
            summary_every=_int("SUMMARY_EVERY", 12) or 12,
            speaker_url=e("SPEAKER_URL", "").strip().rstrip("/"),
            speaker_threshold=_float("SPEAKER_THRESHOLD", 0.6) or 0.6,
            speaker_check_seconds=_float("SPEAKER_CHECK_SECONDS", 3.0) or 3.0,
            speaker_recheck_seconds=_float("SPEAKER_RECHECK_SECONDS", 30.0) or 30.0,
            wake_phrase=e("WAKE_PHRASE", cls.wake_phrase).strip() or cls.wake_phrase,
            wake_samples=max(0, min(5, _int("WAKE_SAMPLES", 0) or 0)),
            wake_check_seconds=_float("WAKE_CHECK_SECONDS", 2.0) or 2.0,
            wake_min_seconds=_float("WAKE_MIN_SECONDS", 1.0) or 1.0,
            wake_grace_seconds=_float("WAKE_GRACE_SECONDS", 3.0) or 3.0,
            wake_verify_timeout=_float("WAKE_VERIFY_TIMEOUT", 8.0) or 8.0,
            wake_mismatch="ignore" if e("WAKE_MISMATCH", "limited").strip().lower() == "ignore" else "limited",
            wake_max_per_hour=_int("WAKE_MAX_PER_HOUR", 40) or 40,
            wake_idle_seconds=_float("WAKE_IDLE_SECONDS", 180.0) or 180.0,
            wake_service_url=e("WAKE_SERVICE_URL", "").strip().rstrip("/"),
            wake_token_file=e("WAKE_TOKEN_FILE", "").strip(),
            authenticator_token=read_secret("AUTHENTICATOR_TOKEN"),
            update_enabled=_bool("EDEN_UPDATE_CHECK", True),
            update_repo=e("EDEN_UPDATE_REPO", cls.update_repo).strip(),
            update_channel="prerelease" if e("EDEN_UPDATE_CHANNEL", "stable").strip().lower() == "prerelease" else "stable",
            update_check_hours=max(1, _int("EDEN_UPDATE_CHECK_HOURS", cls.update_check_hours) or cls.update_check_hours),
            update_apply_enabled=_bool("EDEN_UPDATE_APPLY", True),
            update_request_dir=e("EDEN_UPDATE_REQUEST_DIR", cls.update_request_dir).strip(),
            github_token=read_secret("EDEN_GITHUB_TOKEN"),
        )
