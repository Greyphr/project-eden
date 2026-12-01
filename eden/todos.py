"""A small per-person checklist for the Home to-do widget. Every query is filtered by user_id."""
from __future__ import annotations

import time

from .db import Database

MAX_ROWS = 200
MAX_TEXT = 200


class TodoStore:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _prune(c, user_id: int) -> None:
        n = c.execute("SELECT COUNT(*) FROM todos WHERE user_id=?", (user_id,)).fetchone()[0]
        if n < MAX_ROWS:
            return
        # Drop the oldest rows that are already ticked off first, so a full list can always take one more.
        c.execute("DELETE FROM todos WHERE id IN (SELECT id FROM todos WHERE user_id=? AND done=1 "
                  "ORDER BY created_at LIMIT ?)", (user_id, n - MAX_ROWS + 1))
        n = c.execute("SELECT COUNT(*) FROM todos WHERE user_id=?", (user_id,)).fetchone()[0]
        if n >= MAX_ROWS:
            c.execute("DELETE FROM todos WHERE id IN (SELECT id FROM todos WHERE user_id=? "
                      "ORDER BY created_at LIMIT ?)", (user_id, n - MAX_ROWS + 1))

    def add(self, user_id: int, text: str) -> dict:
        now = time.time()
        with self.db.tx() as c:
            self._prune(c, user_id)
            cur = c.execute("INSERT INTO todos (user_id, text, done, created_at) VALUES (?,?,0,?)",
                            (user_id, text, now))
            return {"id": cur.lastrowid, "text": text, "done": 0, "created_at": now}

    def add_once(self, user_id: int, text: str) -> tuple[dict, bool]:
        """Add a reminder unless the same open text is already there. Returns (todo, created)."""
        clean = " ".join(str(text or "").split())[:MAX_TEXT].strip()
        if not clean:
            raise ValueError("Enter a reminder.")
        now = time.time()
        with self.db.tx() as c:
            row = c.execute("SELECT id, text, done, created_at FROM todos WHERE user_id=? AND done=0 "
                            "AND text=? COLLATE NOCASE ORDER BY id DESC LIMIT 1", (user_id, clean)).fetchone()
            if row:
                return dict(row), False
            self._prune(c, user_id)
            cur = c.execute("INSERT INTO todos (user_id, text, done, created_at) VALUES (?,?,0,?)",
                            (user_id, clean, now))
            return {"id": cur.lastrowid, "text": clean, "done": 0, "created_at": now}, True

    def list(self, user_id: int, limit: int = MAX_ROWS) -> list[dict]:
        with self.db.connect() as c:
            rows = c.execute("SELECT id, text, done, created_at FROM todos WHERE user_id=? "
                             "ORDER BY done, id DESC LIMIT ?", (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def set_done(self, user_id: int, todo_id: int, done: bool) -> bool:
        with self.db.tx() as c:
            return c.execute("UPDATE todos SET done=? WHERE id=? AND user_id=?",
                             (1 if done else 0, todo_id, user_id)).rowcount > 0

    def remove(self, user_id: int, todo_id: int) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM todos WHERE id=? AND user_id=?", (todo_id, user_id)).rowcount > 0
