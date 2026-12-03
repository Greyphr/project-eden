"""Which manga each person follows, and the newest chapter Eden has seen for each. Every query is filtered by user_id."""
from __future__ import annotations

import time

from .db import Database

MAX_ROWS = 100


class MangaWatch:
    def __init__(self, db: Database):
        self.db = db

    def add(self, user_id: int, slug: str, title: str, cover: str = "",
            latest_chapter: str = "", latest_title: str = "", latest_at: float = 0) -> None:
        """Follow a title. A new bookmark starts with its newest chapter as the baseline, so it is not reported as new."""
        now = time.time()
        with self.db.tx() as c:
            row = c.execute("SELECT seen_chapter, latest_chapter, latest_title, latest_at FROM manga_bookmarks "
                            "WHERE user_id=? AND slug=?", (user_id, slug)).fetchone()
            if row:
                seen = row["seen_chapter"] or latest_chapter
                latest = latest_chapter or row["latest_chapter"]
                ltitle = latest_title or row["latest_title"]
                lat = latest_at if latest_at > 0 else row["latest_at"]
                c.execute("UPDATE manga_bookmarks SET title=?, cover=?, seen_chapter=?, latest_chapter=?, "
                          "latest_title=?, latest_at=? WHERE user_id=? AND slug=?",
                          (title[:200], cover[:2000], seen, latest, ltitle, lat, user_id, slug))
                return
            n = c.execute("SELECT COUNT(*) FROM manga_bookmarks WHERE user_id=?", (user_id,)).fetchone()[0]
            if n >= MAX_ROWS:
                c.execute("DELETE FROM manga_bookmarks WHERE user_id=? AND slug IN ("
                          "SELECT slug FROM manga_bookmarks WHERE user_id=? ORDER BY created_at LIMIT 1)",
                          (user_id, user_id))
            c.execute("INSERT INTO manga_bookmarks (user_id, slug, title, cover, seen_chapter, latest_chapter, "
                      "latest_title, latest_at, checked_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (user_id, slug, title[:200], cover[:2000], latest_chapter, latest_chapter, latest_title,
                       latest_at, 0, now))

    def list(self, user_id: int, limit: int = MAX_ROWS) -> list[dict]:
        with self.db.connect() as c:
            rows = c.execute("SELECT slug, title, cover, seen_chapter, latest_chapter, latest_title, latest_at, "
                             "checked_at, created_at FROM manga_bookmarks WHERE user_id=? "
                             "ORDER BY created_at DESC, slug LIMIT ?", (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def get(self, user_id: int, slug: str) -> dict | None:
        with self.db.connect() as c:
            row = c.execute("SELECT slug, title, cover, seen_chapter, latest_chapter, latest_title, latest_at, "
                            "checked_at, created_at FROM manga_bookmarks WHERE user_id=? AND slug=?",
                            (user_id, slug)).fetchone()
        return dict(row) if row else None

    def remove(self, user_id: int, slug: str) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM manga_bookmarks WHERE user_id=? AND slug=?",
                             (user_id, slug)).rowcount > 0

    def mark_seen(self, user_id: int, slug: str, chapter: str) -> None:
        if not chapter:
            return
        with self.db.tx() as c:
            c.execute("UPDATE manga_bookmarks SET seen_chapter=? WHERE user_id=? AND slug=?",
                      (chapter, user_id, slug))

    def record_read(self, user_id: int, slug: str, title: str, chapter: str, cover: str = "",
                    chapter_title: str = "", read_at: float | None = None) -> None:
        """Remember the last chapter opened, whether or not the title is bookmarked."""
        if not slug or not chapter:
            return
        chapter_title = chapter_title or ""
        when = read_at if read_at and read_at > 0 else time.time()
        with self.db.tx() as c:
            c.execute("INSERT INTO manga_history (user_id, slug, title, cover, chapter, chapter_title, read_at) "
                      "VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id, slug) DO UPDATE SET "
                      "title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE manga_history.title END, "
                      "cover=CASE WHEN excluded.cover<>'' THEN excluded.cover ELSE manga_history.cover END, "
                      "chapter=excluded.chapter, "
                      "chapter_title=CASE WHEN excluded.chapter_title<>'' THEN excluded.chapter_title "
                      "ELSE manga_history.chapter_title END, read_at=excluded.read_at "
                      "WHERE excluded.read_at >= manga_history.read_at",
                      (user_id, slug, title[:200], cover[:2000], chapter, chapter_title[:240], when))
            c.execute("DELETE FROM manga_history WHERE user_id=? AND slug IN ("
                      "SELECT slug FROM manga_history WHERE user_id=? ORDER BY read_at DESC LIMIT -1 OFFSET ?)",
                      (user_id, user_id, MAX_ROWS))

    def recent_reads(self, user_id: int, limit: int = 12) -> list[dict]:
        with self.db.connect() as c:
            rows = c.execute("SELECT slug, title, cover, chapter, chapter_title, read_at FROM manga_history "
                             "WHERE user_id=? ORDER BY read_at DESC LIMIT ?", (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def record_check(self, user_id: int, slug: str, latest_chapter: str, latest_title: str,
                     latest_at: float = 0, baseline: bool = False) -> None:
        """Remember the newest chapter we saw. A baseline also sets seen_chapter, so a newly followed title is quiet."""
        with self.db.tx() as c:
            c.execute("UPDATE manga_bookmarks SET latest_chapter=?, latest_title=?, "
                      "latest_at=CASE WHEN ?>0 THEN ? ELSE latest_at END, checked_at=?, "
                      "seen_chapter=CASE WHEN ? AND seen_chapter='' THEN ? ELSE seen_chapter END "
                      "WHERE user_id=? AND slug=?",
                      (latest_chapter, latest_title, latest_at, latest_at, time.time(),
                       1 if baseline else 0, latest_chapter, user_id, slug))
