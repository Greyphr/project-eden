"""Shared objects handed to tools and routes (one place, no globals)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .audit import AuditLog
from .config import Settings
from .db import Database
from .egress import EgressClient
from .memory import MemoryStore
from .security import RateLimiter, Vault
from .users import UserStore


@dataclass
class Services:
    settings: Settings
    db: Database
    users: UserStore
    memory: MemoryStore
    audit: AuditLog
    vault: Vault
    http: EgressClient
    limiter: RateLimiter = field(default_factory=RateLimiter)
    spotify: Any = None  # set in api.py
    spotify_warmer: Any = None  # SpotifyWarmer, set in api.py
    web: Any = None      # WebService, set in api.py
    router: Any = None   # LLMRouter, set in api.py (used by deep research synthesis)
    speaker: Any = None  # set in api.py
    license: Any = None  # InstallLicense (offline licence for this install), set in api.py
    devices: Any = None  # DeviceStore (wake-word devices), set in api.py
    events: Any = None   # EventBus (voice-session event feed), set in api.py
    errors: Any = None   # ErrorLog (eden.* warnings and errors), set in api.py
    anime: Any = None        # AnimeLibrary, set in api.py
    anime_watch: Any = None  # AnimeWatch (what each person is watching), set in api.py
    anime_news: Any = None   # AnimeNews (AnimeSchedule + LiveChart Home widgets), set in api.py
    panel: Any = None        # PanelBus (messages to a person's open panel), set in api.py
    manga: Any = None        # MangaLibrary, set in api.py
    manga_watch: Any = None  # MangaWatch (bookmarks + new chapters), set in api.py
    mgeko: Any = None        # MgekoAccount (sign-in + bookmark import), set in api.py
    code: Any = None         # CodeHarness, set in api.py
    home_widgets: Any = None # HomeWidgets (which widgets each person shows), set in api.py
    todos: Any = None        # TodoStore (the Home reminder checklist), set in api.py
    logs: Any = None         # LogBuffer (in-memory recent log lines), set in api.py
    alerts: Any = None       # SystemMonitor (errors, services, disk, updates), set in api.py
    updates: Any = None      # UpdateChecker (GitHub releases), set in api.py
    repairs: Any = None      # RepairQueue (host-side coding-agent hand-off), set in api.py

    def feature_allowed(self, user, feature: str) -> bool:
        """Whether this person's licence (serial key) includes the feature. The one answer the API routes, the
        websockets and the tool gateway all use."""
        grant = self.license.info() if self.license else None
        return self.users.feature_allowed(user, feature, self.settings.license_required, grant)
