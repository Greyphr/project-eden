"""A small in-memory log ring so Eden can read its own recent output without scraping Docker.

The owner-only /api/logs endpoint and the read_system_logs tool use this. Everything is scrubbed and
truncated before it is kept, exactly like ErrorLog: no keys, query strings or huge tool output.
"""
from __future__ import annotations

import logging
import re
import time
from collections import deque
from pathlib import Path

from .errorlog import where
from .llm.types import scrub

MAX_ROWS = 1200
MAX_MESSAGE = 500
_PACKAGE = Path(__file__).parent
_URL_QUERY = re.compile(r"((?:https?|wss?)://[^\s?#\"']+)[?#][^\s\"']*")
_URL_LOGIN = re.compile(r"((?:https?|wss?)://)[^/\s\"']+@")
_BEARER = re.compile(r"(?i)\b(bearer)\s+\S+")
_LEVEL_ORDER = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


def _clean(text: str, secrets: tuple[str, ...]) -> str:
    text = scrub(str(text), *secrets)
    return " ".join(_BEARER.sub(r"\1 [key]", _URL_LOGIN.sub(r"\1", _URL_QUERY.sub(r"\1", text))).split())[:MAX_MESSAGE]


class LogBuffer:
    def __init__(self, secrets: tuple[str, ...] = (), capacity: int = MAX_ROWS):
        self._secrets = tuple(s for s in secrets if s)
        self._rows: deque[dict] = deque(maxlen=max(100, int(capacity)))
        self._seq = 0

    def add(self, source: str, level: str, message: str, location: str = "", *, ts: float | None = None) -> None:
        self._seq += 1
        self._rows.append({"id": self._seq, "ts": ts or time.time(), "source": source[:80],
                           "level": level[:10].upper(), "message": _clean(message, self._secrets),
                           "location": location[:300]})

    def recent(self, *, min_level: str = "INFO", source: str = "", limit: int = 200) -> list[dict]:
        floor = _LEVEL_ORDER.get(min_level.upper(), 0)
        needle = source.lower().strip()
        out = [row for row in reversed(self._rows)
               if _LEVEL_ORDER.get(row["level"], 0) >= floor and (not needle or needle in row["source"].lower())]
        return out[:min(max(1, int(limit)), 500)]

    def clear(self) -> None:
        self._rows.clear()

    def __len__(self) -> int:
        return len(self._rows)


class _Handler(logging.Handler):
    def __init__(self, store: LogBuffer):
        super().__init__(logging.INFO)
        self.store = store

    def emit(self, record: logging.LogRecord) -> None:
        try:
            name = record.name or ""
            if not (name == "eden" or name.startswith(("eden.", "uvicorn"))):
                return
            error = record.exc_info[1] if record.exc_info else None
            location = getattr(record, "where", "") or (where(error) if error else "")
            self.store.add(name, record.levelname, record.getMessage(), location)
        except Exception:
            pass   # logging must never break the thing being logged


def capture(store: LogBuffer) -> None:
    """Capture eden.* and uvicorn lines from this process into `store` (one handler per process)."""
    root = logging.getLogger()
    for old in [h for h in root.handlers if isinstance(h, _Handler)]:
        root.removeHandler(old)
    root.addHandler(_Handler(store))
