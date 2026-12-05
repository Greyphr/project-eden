"""SQLite storage. One file in the Docker volume. Swap for Postgres later (same tables)."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    preferred_name TEXT NOT NULL DEFAULT '',
    banner BLOB,
    banner_type TEXT,
    banner_at REAL NOT NULL DEFAULT 0,
    pfp BLOB,
    pfp_type TEXT,
    pfp_at REAL NOT NULL DEFAULT 0,
    role TEXT NOT NULL CHECK (role IN ('creator','owner','family','guest')),
    is_creator INTEGER NOT NULL DEFAULT 0,
    pass_hash TEXT NOT NULL,
    failed_count INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user','assistant')),
    content TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'text',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_id, id);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    trusted INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    superseded_by INTEGER,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_facts_user ON facts(user_id, id);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    from_message_id INTEGER NOT NULL,
    to_message_id INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summaries_user ON summaries(user_id, id);
CREATE TABLE IF NOT EXISTS api_usage (
    provider TEXT NOT NULL,
    month TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, month)
);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tool TEXT NOT NULL,
    args_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','approved','used','denied','expired')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS vault (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value_enc TEXT NOT NULL,
    PRIMARY KEY (user_id, name)
);
CREATE TABLE IF NOT EXISTS api_keys (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    key_enc TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (user_id, provider)
);
CREATE TABLE IF NOT EXISTS account_keys (
    key TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    features TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    expires_at REAL,
    used_at REAL
);
CREATE TABLE IF NOT EXISTS voiceprints (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    data_enc TEXT NOT NULL,
    n_samples INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    token_hash TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    last_seen REAL
);
CREATE TABLE IF NOT EXISTS voice_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    session_id TEXT,
    user_id INTEGER,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_voice_events_user ON voice_events(user_id, id);
CREATE TABLE IF NOT EXISTS anime_watch (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    session TEXT NOT NULL,
    title TEXT NOT NULL,
    episode_session TEXT NOT NULL DEFAULT '',
    number INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (user_id, session)
);
CREATE TABLE IF NOT EXISTS manga_bookmarks (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    cover TEXT NOT NULL DEFAULT '',
    seen_chapter TEXT NOT NULL DEFAULT '',
    latest_chapter TEXT NOT NULL DEFAULT '',
    latest_title TEXT NOT NULL DEFAULT '',
    latest_at REAL NOT NULL DEFAULT 0,
    checked_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (user_id, slug)
);
CREATE TABLE IF NOT EXISTS manga_history (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    cover TEXT NOT NULL DEFAULT '',
    chapter TEXT NOT NULL,
    chapter_title TEXT NOT NULL DEFAULT '',
    read_at REAL NOT NULL,
    PRIMARY KEY (user_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_manga_history_user ON manga_history(user_id, read_at DESC);
CREATE TABLE IF NOT EXISTS home_widgets (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    widgets TEXT NOT NULL,
    layout TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS preferences (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    data TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_todos_user ON todos(user_id, id);
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_states (
    alert_id TEXT PRIMARY KEY,
    action TEXT NOT NULL CHECK (action IN ('ignore','snooze')),
    until REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
"""


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")   # once per database, not on every connection
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn) -> None:
        """Upgrade databases created by an older version. CREATE TABLE IF NOT EXISTS does not add columns."""
        user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        for name, ddl in (
            ("preferred_name", "ALTER TABLE users ADD COLUMN preferred_name TEXT NOT NULL DEFAULT ''"),
            ("banner", "ALTER TABLE users ADD COLUMN banner BLOB"),
            ("banner_type", "ALTER TABLE users ADD COLUMN banner_type TEXT"),
            ("banner_at", "ALTER TABLE users ADD COLUMN banner_at REAL NOT NULL DEFAULT 0"),
            ("pfp", "ALTER TABLE users ADD COLUMN pfp BLOB"),
            ("pfp_type", "ALTER TABLE users ADD COLUMN pfp_type TEXT"),
            ("pfp_at", "ALTER TABLE users ADD COLUMN pfp_at REAL NOT NULL DEFAULT 0"),
            ("serial_key", "ALTER TABLE users ADD COLUMN serial_key TEXT"),
            ("serial_tier", "ALTER TABLE users ADD COLUMN serial_tier TEXT"),
            ("serial_features", "ALTER TABLE users ADD COLUMN serial_features TEXT DEFAULT '[]'"),
            ("serial_expires_at", "ALTER TABLE users ADD COLUMN serial_expires_at REAL"),
            ("serial_verified_at", "ALTER TABLE users ADD COLUMN serial_verified_at REAL"),
        ):
            if name not in user_cols:
                conn.execute(ddl)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
        for name, ddl in (
            ("category", "ALTER TABLE facts ADD COLUMN category TEXT NOT NULL DEFAULT 'general'"),
            ("superseded_by", "ALTER TABLE facts ADD COLUMN superseded_by INTEGER"),
            ("updated_at", "ALTER TABLE facts ADD COLUMN updated_at REAL"),
        ):
            if name not in cols:
                conn.execute(ddl)
        home_cols = {r[1] for r in conn.execute("PRAGMA table_info(home_widgets)")}
        if "layout" not in home_cols:
            conn.execute("ALTER TABLE home_widgets ADD COLUMN layout TEXT NOT NULL DEFAULT '{}'")
        manga_cols = {r[1] for r in conn.execute("PRAGMA table_info(manga_bookmarks)")}
        if "latest_at" not in manga_cols:
            conn.execute("ALTER TABLE manga_bookmarks ADD COLUMN latest_at REAL NOT NULL DEFAULT 0")

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def tx(self):
        """Write transaction; takes the write lock up front so hash-chain appends cannot race."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
