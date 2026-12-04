"""Memory: conversation history, long-term facts and conversation summaries. Every query is filtered by
user_id, so one person's memory can never be returned for another person.

Facts have a category, can be superseded by a newer fact (the old one is kept hidden, never shown to the
model), and are ranked for relevance in plain Python (word overlap weighted by rarity, plus recency). A
person's memory is a few hundred short rows, so this is instant, needs no search index, and moves to
Postgres unchanged.
"""
from __future__ import annotations

import math
import re
import time
import unicodedata
from dataclasses import dataclass

from .db import Database

MAX_MESSAGE_CHARS = 4000
MAX_FACT_CHARS = 500
MAX_FACTS_PER_USER = 1000
MAX_UNTRUSTED_FACTS = 100   # facts saved after web content was read; capped so an injected page cannot fill the quota
MAX_SUMMARY_CHARS = 1200
MAX_MESSAGES_PER_USER = 5000   # hard cap on conversation history per user (prunes oldest)
MESSAGE_RETENTION_DAYS = 90    # messages older than this are pruned

CATEGORIES = ("general", "preference", "person", "project", "habit", "experience", "goal", "music", "personality")

# Unicode letters and digits plus combining marks, so Hausa (ɗ ƙ), Yoruba (ọ ẹ̀), Arabic and Chinese text survive.
_WORD = re.compile(r"[\w\u0300-\u036f]+")
_STOP = frozenset(
    "the and for are but not you your yours with that this have has had was were been will would could should "
    "can its his her their them they then than from into about what when where which who whom how why just "
    "very also some any all out one our ours too get got like".split())


def tokens(text: str) -> set[str]:
    """Lower-case content words with a crude plural/-ing strip, so 'listening' matches 'listen'."""
    out = set()
    for w in _WORD.findall(_fold(text).replace("'", "")):
        if (len(w) < 3 and w.isascii()) or w in _STOP:
            continue
        for suf in ("ing", "s"):
            if w.endswith(suf) and not w.endswith("ss") and len(w) - len(suf) >= 3:
                w = w[: -len(suf)]
                break
        out.add(w)
    return out


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _norm(text: str) -> str:
    return " ".join(_WORD.findall(_fold(text)))


@dataclass
class Fact:
    id: int
    text: str
    source: str
    trusted: bool
    created_at: float
    category: str = "general"


@dataclass
class Summary:
    id: int
    text: str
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

    def prune_messages(self, user_id: int, max_messages: int = MAX_MESSAGES_PER_USER,
                       max_age_days: int = MESSAGE_RETENTION_DAYS) -> int:
        """Delete old messages beyond retention limits. Returns number of messages deleted."""
        cutoff_ts = time.time() - (max_age_days * 86400)
        with self.db.tx() as c:
            # First delete by age
            c.execute("DELETE FROM messages WHERE user_id=? AND created_at < ?", (user_id, cutoff_ts))
            age_deleted = c.rowcount
            # Then enforce hard cap (keep newest)
            c.execute("DELETE FROM messages WHERE user_id=? AND id NOT IN "
                      "(SELECT id FROM messages WHERE user_id=? ORDER BY id DESC LIMIT ?)",
                      (user_id, user_id, max_messages))
            cap_deleted = c.rowcount
        return age_deleted + cap_deleted

    # --- long-term facts ------------------------------------------------------
    def add_fact(self, user_id: int, text: str, source: str, trusted: bool,
                 category: str = "general", supersedes: int | None = None) -> int:
        """Save a fact. An identical active fact is not duplicated (its id is returned). `supersedes` hides an
        older fact of the SAME person that the new one replaces (for example a changed favourite)."""
        text = text.strip()[:MAX_FACT_CHARS]
        if not text:
            raise ValueError("Empty fact.")
        category = category if category in CATEGORIES else "general"
        now = time.time()
        with self.db.tx() as c:
            rows = c.execute("SELECT id, text, trusted FROM facts WHERE user_id=? AND superseded_by IS NULL",
                             (user_id,)).fetchall()
            norm = _norm(text)
            for r in rows:
                # An empty normal form (text with no letters or digits) never counts as a duplicate.
                if norm and bool(r["trusted"]) == trusted and _norm(r["text"]) == norm:
                    return r["id"]
            if len(rows) >= MAX_FACTS_PER_USER:
                raise ValueError("Fact limit reached. Delete some facts first.")
            if not trusted and sum(1 for r in rows if not r["trusted"]) >= MAX_UNTRUSTED_FACTS:
                raise ValueError("Too many unverified facts. Delete some in the Memory tab.")
            cur = c.execute("INSERT INTO facts (user_id, text, source, trusted, created_at, category, updated_at) "
                            "VALUES (?,?,?,?,?,?,?)", (user_id, text, source, int(trusted), now, category, now))
            new_id = cur.lastrowid
            if supersedes and supersedes != new_id:
                c.execute("UPDATE facts SET superseded_by=? WHERE id=? AND user_id=? AND superseded_by IS NULL",
                          (new_id, supersedes, user_id))
            return new_id

    @staticmethod
    def _row_to_fact(r) -> Fact:
        return Fact(r["id"], r["text"], r["source"], bool(r["trusted"]), r["created_at"], r["category"])

    def list_facts(self, user_id: int, trusted_only: bool = False, limit: int = 100,
                   include_superseded: bool = False) -> list[Fact]:
        q = "SELECT * FROM facts WHERE user_id=?"
        if trusted_only:
            q += " AND trusted=1"
        if not include_superseded:
            q += " AND superseded_by IS NULL"
        with self.db.connect() as c:
            rows = c.execute(q + " ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()
        return [self._row_to_fact(r) for r in rows]

    def relevant_facts(self, user_id: int, query: str = "", limit: int = 40, require_match: bool = False) -> list[Fact]:
        """Trusted, active facts ranked for `query`. Relevance (rare shared words count most) dominates; recency
        breaks ties and fills the list when the query matches little. With `require_match`, only facts that
        share at least one word with the query are returned (used by the recall tool)."""
        facts = self.list_facts(user_id, trusted_only=True, limit=MAX_FACTS_PER_USER)
        if not facts:
            return []
        q = tokens(query)
        ftoks = [tokens(f.text) for f in facts]
        df: dict[str, int] = {}
        for t in ftoks:
            for w in t:
                df[w] = df.get(w, 0) + 1
        n, now = len(facts), time.time()
        scored = []
        for f, t in zip(facts, ftoks):
            shared = q & t
            if require_match and not shared:
                continue
            overlap = sum(math.log(1 + n / df[w]) for w in shared)
            recency = 1 / (1 + max(0.0, now - f.created_at) / 86400 / 30)   # 1.0 today, 0.5 after a month
            scored.append((overlap + 0.5 * recency, f))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [f for _, f in scored[:limit]]

    def delete_fact(self, user_id: int, fact_id: int) -> bool:
        """Delete a fact AND every older fact it replaced, however long the chain (A replaced by B replaced by C),
        so deleting never leaves hidden residue behind."""
        with self.db.tx() as c:
            if not c.execute("SELECT 1 FROM facts WHERE id=? AND user_id=?", (fact_id, user_id)).fetchone():
                return False
            c.execute("WITH RECURSIVE chain(id) AS ("
                      " SELECT id FROM facts WHERE id=? AND user_id=?"
                      " UNION SELECT f.id FROM facts f JOIN chain ON f.superseded_by = chain.id WHERE f.user_id=?)"
                      "DELETE FROM facts WHERE id IN (SELECT id FROM chain) AND user_id=?",
                      (fact_id, user_id, user_id, user_id))
            return True

    def delete_all_facts(self, user_id: int) -> int:
        """Erase every fact (including hidden replaced ones) and every conversation summary."""
        with self.db.tx() as c:
            n = c.execute("SELECT COUNT(*) FROM facts WHERE user_id=? AND superseded_by IS NULL", (user_id,)).fetchone()[0]
            c.execute("DELETE FROM facts WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM summaries WHERE user_id=?", (user_id,))
            return n

    # --- conversation summaries -----------------------------------------------
    def summary_cursor(self, user_id: int) -> int:
        """Id of the last message already covered by a summary (0 if none)."""
        with self.db.connect() as c:
            return c.execute("SELECT COALESCE(MAX(to_message_id), 0) FROM summaries WHERE user_id=?", (user_id,)).fetchone()[0]

    def messages_after(self, user_id: int, after_id: int, role: str | None = None, limit: int = 60) -> list[dict]:
        q = "SELECT id, role, content, channel FROM messages WHERE user_id=? AND id>?"
        params: list = [user_id, after_id]
        if role:
            q += " AND role=?"
            params.append(role)
        with self.db.connect() as c:
            rows = c.execute(q + " ORDER BY id LIMIT ?", (*params, limit)).fetchall()
        return [dict(r) for r in rows]

    def add_summary(self, user_id: int, text: str, from_id: int, to_id: int) -> int:
        text = text.strip()[:MAX_SUMMARY_CHARS]
        if not text:
            raise ValueError("Empty summary.")
        with self.db.tx() as c:
            return c.execute("INSERT INTO summaries (user_id, text, from_message_id, to_message_id, created_at) "
                             "VALUES (?,?,?,?,?)", (user_id, text, from_id, to_id, time.time())).lastrowid

    def list_summaries(self, user_id: int, limit: int = 3) -> list[Summary]:
        with self.db.connect() as c:
            rows = c.execute("SELECT id, text, created_at FROM summaries WHERE user_id=? ORDER BY id DESC LIMIT ?",
                             (user_id, limit)).fetchall()
        return [Summary(r["id"], r["text"], r["created_at"]) for r in rows]

    def search_summaries(self, user_id: int, query: str, limit: int = 3) -> list[Summary]:
        q = tokens(query)
        hits = []
        for s in self.list_summaries(user_id, limit=200):
            shared = q & tokens(s.text)
            if shared:
                hits.append((len(shared), s))
        hits.sort(key=lambda x: (x[0], x[1].id), reverse=True)
        return [s for _, s in hits[:limit]]

    def delete_summary(self, user_id: int, summary_id: int) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM summaries WHERE id=? AND user_id=?", (summary_id, user_id)).rowcount > 0

    def delete_message(self, user_id: int, message_id: int) -> bool:
        """Delete a single message by id (for 'forget everything' tool)."""
        with self.db.tx() as c:
            return c.execute("DELETE FROM messages WHERE id=? AND user_id=?", (message_id, user_id)).rowcount > 0

    def delete_all_messages(self, user_id: int) -> int:
        """Delete all conversation history for a user (for 'forget everything'). Returns count deleted."""
        with self.db.tx() as c:
            c.execute("DELETE FROM messages WHERE user_id=?", (user_id,))
            return c.rowcount
