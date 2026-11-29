"""Wake-word devices.

A device is a small program on one of your own PCs that listens for the wake word (wake/ in this project). It proves
who it is with a long random token that is shown ONCE when the device is created and stored only as a hash, like a
session token. The token belongs to one person and works for one thing: opening a voice session for that person
through /ws/wake. It cannot log in to the panel, approve anything, or use any tool the person's own voice session
could not use (voice is limited to LOW tools).

Even with a valid token, a wake session only gets the person's memory and tools if a locally checked voiceprint
matches (see eden/voice.py). Unknown or unenrolled voices get the time-and-weather-only session.
Revoke a device with:  python -m eden.cli revoke-device --name NAME
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from .db import Database
from .security import new_token, token_hash

PREFIX = "edn_"
TOUCH_EVERY_S = 60


@dataclass(frozen=True)
class Device:
    id: int
    user_id: int
    name: str


class DeviceStore:
    def __init__(self, db: Database):
        self.db = db

    def create(self, user_id: int, name: str) -> tuple[Device, str]:
        """Returns the device and its token. The token cannot be shown again."""
        name = name.strip()
        if not name or len(name) > 64:
            raise ValueError("A device name must be 1 to 64 characters.")
        token = PREFIX + new_token()
        try:
            with self.db.tx() as c:
                cur = c.execute("INSERT INTO devices (user_id, name, token_hash, created_at) VALUES (?,?,?,?)",
                                (user_id, name, token_hash(token), time.time()))
        except sqlite3.IntegrityError:
            raise ValueError("A device with that name already exists.") from None
        return Device(cur.lastrowid, user_id, name), token

    def authenticate(self, token: str | None) -> Device | None:
        if not token or not token.startswith(PREFIX) or len(token) > 200:
            return None
        now = time.time()
        with self.db.tx() as c:
            row = c.execute("SELECT id, user_id, name FROM devices WHERE token_hash=?", (token_hash(token),)).fetchone()
            if row:
                c.execute("UPDATE devices SET last_seen=? WHERE id=? AND (last_seen IS NULL OR last_seen < ?)",
                          (now, row["id"], now - TOUCH_EVERY_S))
        return Device(row["id"], row["user_id"], row["name"]) if row else None

    def list_devices(self) -> list[dict]:
        with self.db.connect() as c:
            rows = c.execute("SELECT d.id, d.name, d.created_at, d.last_seen, u.name AS owner FROM devices d "
                             "JOIN users u ON u.id=d.user_id ORDER BY d.id").fetchall()
        return [dict(r) for r in rows]

    def revoke(self, name: str) -> bool:
        with self.db.tx() as c:
            return c.execute("DELETE FROM devices WHERE name=?", (name.strip(),)).rowcount > 0
