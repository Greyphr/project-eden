"""Eden's own error log: warnings and errors from eden.* kept in the local database so the owner can ask what failed.

Only metadata is kept: a short scrubbed message and the code location. Never tracebacks with values, audio,
transcripts or tool arguments.
"""
from __future__ import annotations

import logging
import re
import time
import traceback
from pathlib import Path

from .db import Database
from .llm.types import scrub

MAX_ROWS = 1000
MAX_AGE_S = 7 * 24 * 3600
MAX_MESSAGE = 400
_PACKAGE = Path(__file__).parent
_URL_QUERY = re.compile(r"((?:https?|wss?)://[^\s?#\"']+)[?#][^\s\"']*")
_URL_LOGIN = re.compile(r"((?:https?|wss?)://)[^/\s\"']+@")
_BEARER = re.compile(r"(?i)\b(bearer)\s+\S+")


def where(error: BaseException) -> str:
    """The last few places in Eden's own code an exception passed through: file, line and function only."""
    frames = [f for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).is_relative_to(_PACKAGE)]
    return " > ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in frames[-3:])


class ErrorLog:
    def __init__(self, db: Database, secrets: tuple[str, ...] = ()):
        self.db, self._secrets = db, tuple(s for s in secrets if s)
        with self.db.connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS error_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, "
                      "source TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL, location TEXT NOT NULL)")

    def clean(self, text: str) -> str:
        text = scrub(str(text), *self._secrets)
        text = _BEARER.sub(r"\1 [key]", _URL_LOGIN.sub(r"\1", _URL_QUERY.sub(r"\1", text)))
        return " ".join(text.split())[:MAX_MESSAGE]

    def add(self, source: str, level: str, message: str, location: str = "") -> None:
        now = time.time()
        with self.db.connect() as c:
            c.execute("INSERT INTO error_log (ts, source, level, message, location) VALUES (?,?,?,?,?)",
                      (now, source[:60], level[:10], self.clean(message), location[:300]))
            c.execute("DELETE FROM error_log WHERE ts < ? OR id <= (SELECT MAX(id) FROM error_log) - ?",
                      (now - MAX_AGE_S, MAX_ROWS))

    def recent(self, since: float, limit: int) -> list[dict]:
        with self.db.connect() as c:
            rows = c.execute("SELECT ts, source, level, message, location FROM error_log WHERE ts >= ? "
                             "ORDER BY id DESC LIMIT ?", (since, limit)).fetchall()
        return [dict(r) for r in rows]


class _Handler(logging.Handler):
    def __init__(self, store: ErrorLog):
        super().__init__(logging.WARNING)
        self.store = store

    def emit(self, record: logging.LogRecord) -> None:
        try:
            error = record.exc_info[1] if record.exc_info else None
            location = getattr(record, "where", "") or (where(error) if error else "")
            self.store.add(record.name, record.levelname, record.getMessage(), location)
        except Exception:
            pass   # logging must never break the thing being logged


def capture(store: ErrorLog) -> None:
    """Record every eden.* warning and error in `store`. Replaces an earlier capture (one per process)."""
    logger = logging.getLogger("eden")
    for old in [h for h in logger.handlers if isinstance(h, _Handler)]:
        logger.removeHandler(old)
    logger.addHandler(_Handler(store))
