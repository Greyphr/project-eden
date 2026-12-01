"""What each person is watching: one row per title with the last episode played. Every query is filtered by user_id."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from .db import Database

log = logging.getLogger("eden.anime_watch")
MAX_ROWS = 60


class AnimeWatch:
    def __init__(self, db: Database):
        self.db = db

    def upsert(self, user_id: int, session: str, title: str, number: int = 0, episode_session: str = "") -> None:
        with self.db.tx() as c:
            n = c.execute("SELECT COUNT(*) FROM anime_watch WHERE user_id=?", (user_id,)).fetchone()[0]
            if n >= MAX_ROWS and not c.execute("SELECT 1 FROM anime_watch WHERE user_id=? AND session=?",
                                               (user_id, session)).fetchone():
                c.execute("DELETE FROM anime_watch WHERE rowid IN (SELECT rowid FROM anime_watch WHERE user_id=? "
                          "ORDER BY updated_at LIMIT 1)", (user_id,))
            c.execute("INSERT INTO anime_watch (user_id, session, title, episode_session, number, updated_at) "
                      "VALUES (?,?,?,?,?,?) ON CONFLICT(user_id, session) DO UPDATE SET title=excluded.title, "
                      "episode_session=excluded.episode_session, number=excluded.number, updated_at=excluded.updated_at",
                      (user_id, session, title[:200], episode_session, max(0, number), time.time()))

    def list(self, user_id: int, limit: int = 20) -> list[dict]:
        with self.db.connect() as c:
            rows = c.execute("SELECT session, title, episode_session, number, updated_at FROM anime_watch "
                             "WHERE user_id=? ORDER BY updated_at DESC LIMIT ?", (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def remove(self, user_id: int, session: str) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM anime_watch WHERE user_id=? AND session=?", (user_id, session)).rowcount > 0


class PanelBus:
    """Lets a tool tell a person's open panel to do something (for example open an anime episode). Only panels that
    registered for that person are reached, and a closed panel is simply skipped."""

    def __init__(self):
        self._subs: dict[int, list[Callable[[dict], None]]] = {}

    def add(self, user_id: int, fn: Callable[[dict], None]) -> Callable[[], None]:
        self._subs.setdefault(user_id, []).append(fn)

        def forget() -> None:
            lst = self._subs.get(user_id, [])
            if fn in lst:
                lst.remove(fn)
            if not lst:
                self._subs.pop(user_id, None)
        return forget

    def push(self, user_id: int, message: dict) -> bool:
        sent = False
        for fn in list(self._subs.get(user_id, [])):
            try:
                fn(message)
                sent = True
            except Exception:
                log.info("panel push failed")
        return sent


def ws_sender(ws, tasks: set) -> Callable[[dict], None]:
    """A PanelBus callback that sends the message down an open WebSocket from plain code."""
    async def send(message: dict) -> None:
        try:
            await ws.send_json(message)
        except Exception:
            pass   # the panel closed

    def go(message: dict) -> None:
        task = asyncio.get_running_loop().create_task(send(message))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    return go
