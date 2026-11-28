"""Memory: conversation history and long-term facts. Every query is filtered by user_id, so one
person's memory can never be returned for another person (tests/test_memory.py proves it)."""
from __future__ import annotations

import time
from dataclasses import dataclass

from .db import Database

MAX_MESSAGE_CHARS = 4000
MAX_FACT_CHARS = 500
MAX_FACTS_PER_USER = 200


@dataclass
class Fact:
    id: int
    text: str
    source: str
    trusted: bool
    created_at: float


class MemoryStore:
    def __init__(self, db: Database):
        self.db = db

    # --- conversation history -------------------------------------------------
    def add_message(self, user_id: int, role: str, content: str, channel: str = "text") -> None:
        with self.db.tx() as c:
            c.execute("INSERT INTO messages (user_id, role, content, channel, created_at) VALUES (?,?,?,?,?)",
                      (user_id, role, content[:MAX_MESSAGE_CHARS], channel, time.time()))

    def recent_messages(self, user_id: int, limit: int = 20) -> list[dict]:
        with self.db.connect() as c:
            rows = c.execute("SELECT role, content, channel, created_at FROM messages WHERE user_id=? "
                             "ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # --- long-term facts ------------------------------------------------------
    def add_fact(self, user_id: int, text: str, source: str, trusted: bool) -> int:
        text = text.strip()[:MAX_FACT_CHARS]
        if not text:
            raise ValueError("Empty fact.")
        with self.db.tx() as c:
            n = c.execute("SELECT COUNT(*) FROM facts WHERE user_id=?", (user_id,)).fetchone()[0]
            if n >= MAX_FACTS_PER_USER:
                raise ValueError("Fact limit reached. Delete some facts first.")
            cur = c.execute("INSERT INTO facts (user_id, text, source, trusted, created_at) VALUES (?,?,?,?,?)",
                            (user_id, text, source, int(trusted), time.time()))
            return cur.lastrowid

    def list_facts(self, user_id: int, trusted_only: bool = False, limit: int = 100) -> list[Fact]:
        q = "SELECT * FROM facts WHERE user_id=?" + (" AND trusted=1" if trusted_only else "") + " ORDER BY id DESC LIMIT ?"
        with self.db.connect() as c:
            rows = c.execute(q, (user_id, limit)).fetchall()
        return [Fact(r["id"], r["text"], r["source"], bool(r["trusted"]), r["created_at"]) for r in rows]

    def delete_fact(self, user_id: int, fact_id: int) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM facts WHERE id=? AND user_id=?", (fact_id, user_id)).rowcount > 0

    def delete_all_facts(self, user_id: int) -> int:
        with self.db.tx() as c:
            return c.execute("DELETE FROM facts WHERE user_id=?", (user_id,)).rowcount
