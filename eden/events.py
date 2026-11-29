"""Voice-session event bus: short live feed plus a pruned SQLite history.

Events are metadata only. The bus redacts and truncates everything it is given, persists it for the admin
panel, and fans it out to in-memory subscribers. No raw audio or tool arguments ever go through here.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque
from typing import Any

from .audit import redact
from .db import Database
from .llm.types import scrub

MAX_STR = 500
RING_SIZE = 500
SUBSCRIBER_SIZE = 200
PRUNE_SECONDS = 24 * 60 * 60


def _clean(value: Any, depth: int = 0) -> Any:
    """Defence in depth after audit.redact: scrub key-shaped strings and cap every string at MAX_STR."""
    if depth > 12:
        return "[truncated]"
    if isinstance(value, str):
        return scrub(value)[:MAX_STR]
    if isinstance(value, dict):
        return {str(k)[:100]: _clean(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v, depth + 1) for v in value[:100]]
    return value


class EventBus:
    """Synchronous publish (safe from voice coroutines) with async queue subscribers.

    Each subscriber gets its own bounded queue. A slow panel client never blocks a voice session: its oldest
    queued event is dropped instead. The last RING_SIZE events stay in memory for immediate SSE replay.
    """

    def __init__(self, db: Database, *, retention_days: int = 7, capacity: int = RING_SIZE,
                 subscriber_size: int = SUBSCRIBER_SIZE):
        self.db = db
        self.retention_days = max(0, int(retention_days))
        self.capacity = max(1, int(capacity))
        self.subscriber_size = max(1, int(subscriber_size))
        self._buffer: deque[dict] = deque(maxlen=self.capacity)
        self._subscribers: dict[asyncio.Queue, asyncio.AbstractEventLoop] = {}
        self._lock = threading.Lock()
        self._pruner: asyncio.Task | None = None
        with self.db.connect() as c:
            highest = c.execute("SELECT COALESCE(MAX(id), 0) AS n FROM voice_events").fetchone()["n"]
            sequence = c.execute("SELECT seq FROM sqlite_sequence WHERE name='voice_events'").fetchone()
            self._next_id = max(int(highest), int(sequence["seq"]) if sequence else 0)
        self.prune()

    # ---------------------------------------------------------------- publish
    def publish(self, kind: str, user_id: int | None = None, session_id: str | None = None, **data) -> dict:
        ts = time.time()
        clean = _clean(redact(data))
        with self._lock:
            self._next_id += 1
            event = {"id": self._next_id, "ts": ts, "kind": str(kind)[:100], "user_id": user_id,
                     "session_id": session_id, "data": clean}
            self._buffer.append(event)
            with self.db.connect() as c:
                c.execute("INSERT INTO voice_events (id, ts, session_id, user_id, kind, data) VALUES (?,?,?,?,?,?)",
                          (event["id"], ts, session_id, user_id, event["kind"],
                           json.dumps(clean, separators=(",", ":"), ensure_ascii=True)))
            for queue, loop in list(self._subscribers.items()):
                self._dispatch(queue, loop, event)
        return dict(event)

    @staticmethod
    def _put(queue: asyncio.Queue, event: dict) -> None:
        # A slow reader loses the oldest event, never the newest one.
        while queue.full():
            queue.get_nowait()
        queue.put_nowait(event)

    def _dispatch(self, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop, event: dict) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._put(queue, event)
        elif loop.is_running() and not loop.is_closed():
            loop.call_soon_threadsafe(self._put, queue, event)

    # ------------------------------------------------------------- subscribers
    async def subscribe(self, since: int = 0) -> tuple[asyncio.Queue, list[dict]]:
        """Register a live queue and return it with the history that was already there (no gap, no duplicate)."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=self.subscriber_size)
        with self._lock:
            self._subscribers[queue] = loop
            snapshot = self._next_id
        backlog = self.history(since, limit=self.capacity, max_id=snapshot)
        return queue, backlog

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.pop(queue, None)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def recent(self) -> list[dict]:
        with self._lock:
            return [dict(e) for e in self._buffer]

    # ---------------------------------------------------------------- history
    def history(self, since: int = 0, limit: int = 200, *, max_id: int | None = None,
                user_id: int | None = None) -> list[dict]:
        clauses, params = ["id > ?"], [max(0, int(since))]
        if max_id is not None:
            clauses.append("id <= ?")
            params.append(int(max_id))
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(int(user_id))
        params.append(min(max(1, int(limit)), 2000))
        sql = ("SELECT id, ts, session_id, user_id, kind, data FROM voice_events WHERE " +
               " AND ".join(clauses) + " ORDER BY id LIMIT ?")
        out = []
        with self.db.connect() as c:
            for r in c.execute(sql, params):
                try:
                    data = json.loads(r["data"])
                except (TypeError, ValueError):
                    data = {}
                out.append({"id": r["id"], "ts": r["ts"], "kind": r["kind"], "user_id": r["user_id"],
                            "session_id": r["session_id"], "data": data})
        return out

    def prune(self) -> int:
        cutoff = time.time() - self.retention_days * PRUNE_SECONDS
        with self.db.connect() as c:
            cur = c.execute("DELETE FROM voice_events WHERE ts < ?", (cutoff,))
            return cur.rowcount or 0

    # ------------------------------------------------------------ daily prune
    async def _daily_prune(self) -> None:
        while True:
            await asyncio.sleep(PRUNE_SECONDS)
            self.prune()

    def start(self) -> None:
        if self._pruner is None or self._pruner.done():
            self._pruner = asyncio.create_task(self._daily_prune())

    def stop(self) -> None:
        if self._pruner is not None and not self._pruner.done():
            self._pruner.cancel()
        self._pruner = None
