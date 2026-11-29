"""SQLite keeps WAL on, sets a busy timeout per connection, and always enforces foreign keys."""
import inspect
from pathlib import Path

from eden.db import Database


def test_connections_are_busy_tolerant_and_foreign_key_safe(tmp_path):
    db = Database(tmp_path / "eden.sqlite3")
    for _ in range(2):
        with db.connect() as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_journal_mode_is_set_once_when_the_database_is_created():
    src = Path(inspect.getfile(Database)).read_text(encoding="utf-8")
    assert src.count("PRAGMA journal_mode=WAL") == 1
