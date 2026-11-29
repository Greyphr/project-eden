"""Append-only audit log, hash-chained so edits or deletions in the middle are detectable.

Limit: someone who can rewrite the whole database file can rebuild the chain. After every append the newest
(seq, hash) is also written to a small anchor file next to the database, so deleting the NEWEST entries (which a
chain alone cannot notice) is detected too. For real protection copy that file to a second place (another machine
or write-once storage). An attacker who can edit both files can still rebuild everything.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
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
        self.anchor_path = db.path.with_name("audit.head")
        self._anchor_lock = threading.Lock()

    def _write_anchor(self, seq: int, digest: str) -> None:
        """Atomically record the newest entry. Never moves backwards, and a failure here never breaks the caller."""
        try:
            with self._anchor_lock:
                current = self._read_anchor()
                if current and current[0] >= seq:
                    return
                tmp = self.anchor_path.with_suffix(".tmp")
                tmp.write_text(f"{seq} {digest}\n", encoding="ascii")
                os.replace(tmp, self.anchor_path)
        except OSError:
            pass

    def _read_anchor(self) -> tuple[int, str] | None:
        try:
            seq, digest = self.anchor_path.read_text(encoding="ascii").split()
            return int(seq), digest
        except (OSError, ValueError):
            return None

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
            seq = cur.lastrowid
        self._write_anchor(seq, digest)   # after the commit, so the anchor never points at an entry that does not exist
        return seq

    def verify(self) -> tuple[bool, int | None]:
        """Returns (ok, first_bad_seq)."""
        prev = GENESIS
        with self.db.connect() as conn:
            for r in conn.execute("SELECT * FROM audit_log ORDER BY seq"):
                expected = _digest(prev, r["ts"], r["actor"], r["action"], r["detail"])
                if r["prev_hash"] != prev or r["hash"] != expected:
                    return False, r["seq"]
                prev = r["hash"]
            anchor = self._read_anchor()
            if anchor:
                row = conn.execute("SELECT hash FROM audit_log WHERE seq=?", (anchor[0],)).fetchone()
                if row is None or row["hash"] != anchor[1]:
                    return False, anchor[0]   # the entry the anchor points at was removed or replaced
        return True, None

    def tail(self, limit: int = 50) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [{"seq": r["seq"], "ts": r["ts"], "actor": r["actor"], "action": r["action"],
                 "detail": json.loads(r["detail"]), "hash": r["hash"][:12]} for r in rows]
