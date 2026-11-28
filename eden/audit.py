"""Append-only audit log, hash-chained so edits or deletions in the middle are detectable.

Limit: someone who can rewrite the whole database file can rebuild the chain. Later, copy the latest
hash to a second place (second machine / write-once storage) to anchor it.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from .db import Database

GENESIS = "0" * 64
_SENSITIVE = ("pass", "token", "secret", "key", "authorization", "cookie")


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("[redacted]" if any(s in str(k).lower() for s in _SENSITIVE) else redact(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "...[truncated]"
    return value


def _digest(prev_hash: str, ts: float, actor: str, action: str, detail: str) -> str:
    payload = json.dumps([ts, actor, action, detail], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256((prev_hash + payload).encode()).hexdigest()


class AuditLog:
    def __init__(self, db: Database):
        self.db = db

    def append(self, actor: str, action: str, detail: dict | None = None) -> int:
        detail_json = json.dumps(redact(detail or {}), sort_keys=True, ensure_ascii=True)
        ts = round(time.time(), 6)
        with self.db.tx() as conn:
            row = conn.execute("SELECT hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
            prev = row["hash"] if row else GENESIS
            digest = _digest(prev, ts, actor, action, detail_json)
            cur = conn.execute(
                "INSERT INTO audit_log (ts, actor, action, detail, prev_hash, hash) VALUES (?,?,?,?,?,?)",
                (ts, actor, action, detail_json, prev, digest),
            )
            return cur.lastrowid

    def verify(self) -> tuple[bool, int | None]:
        """Returns (ok, first_bad_seq)."""
        prev = GENESIS
        with self.db.connect() as conn:
            for r in conn.execute("SELECT * FROM audit_log ORDER BY seq"):
                expected = _digest(prev, r["ts"], r["actor"], r["action"], r["detail"])
                if r["prev_hash"] != prev or r["hash"] != expected:
                    return False, r["seq"]
                prev = r["hash"]
        return True, None

    def tail(self, limit: int = 50) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [{"seq": r["seq"], "ts": r["ts"], "actor": r["actor"], "action": r["action"],
                 "detail": json.loads(r["detail"]), "hash": r["hash"][:12]} for r in rows]
