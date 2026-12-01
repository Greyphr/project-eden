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
    web: Any = None      # WebService, set in api.py
    speaker: Any = None  # set in api.py
    devices: Any = None  # DeviceStore (wake-word devices), set in api.py
    events: Any = None   # EventBus (voice-session event feed), set in api.py
    errors: Any = None   # ErrorLog (eden.* warnings and errors), set in api.py
    anime: Any = None        # AnimeLibrary, set in api.py
    anime_watch: Any = None  # AnimeWatch (what each person is watching), set in api.py
    panel: Any = None        # PanelBus (messages to a person's open panel), set in api.py
