"""Users, login with lockout, and server-side sessions."""
from __future__ import annotations

import time
from dataclasses import dataclass

from .db import Database
from .security import hash_passphrase, new_token, token_hash, verify_passphrase

ROLES = ("owner", "family", "guest")


class AuthError(Exception):
    """Generic on purpose: never tell the caller whether the name or the passphrase was wrong."""


@dataclass(frozen=True)
class User:
    id: int
    name: str
    display_name: str
    role: str


def _user(row) -> User:
    return User(row["id"], row["name"], row["display_name"], row["role"])


class UserStore:
    def __init__(self, db: Database, session_hours: int = 12, max_failed: int = 5, lockout_minutes: int = 15):
        self.db = db
        self.session_seconds = session_hours * 3600
        self.max_failed = max_failed
        self.lockout_seconds = lockout_minutes * 60

    def create_user(self, name: str, display_name: str, role: str, passphrase: str) -> User:
        if role not in ROLES:
            raise ValueError(f"Role must be one of {ROLES}.")
        pass_hash = hash_passphrase(passphrase)
        with self.db.tx() as c:
            if role == "owner" and c.execute("SELECT 1 FROM users WHERE role='owner'").fetchone():
                raise ValueError("An owner already exists.")
            cur = c.execute("INSERT INTO users (name, display_name, role, pass_hash, created_at) VALUES (?,?,?,?,?)",
                            (name.strip(), display_name.strip(), role, pass_hash, time.time()))
            row = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
        return _user(row)

    def set_passphrase(self, name: str, passphrase: str) -> None:
        h = hash_passphrase(passphrase)
        with self.db.tx() as c:
            c.execute("UPDATE users SET pass_hash=?, failed_count=0, locked_until=0 WHERE name=?", (h, name))
            c.execute("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE name=?)", (name,))

    def get(self, user_id: int) -> User | None:
        with self.db.connect() as c:
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return _user(row) if row else None

    def get_owner(self) -> User | None:
        with self.db.connect() as c:
            row = c.execute("SELECT * FROM users WHERE role='owner'").fetchone()
        return _user(row) if row else None

    def list_users(self) -> list[User]:
        with self.db.connect() as c:
            return [_user(r) for r in c.execute("SELECT * FROM users ORDER BY id")]

    def authenticate(self, name: str, passphrase: str) -> User:
        now = time.time()
        user: User | None = None
        with self.db.tx() as c:  # decide inside the transaction, raise AFTER it commits (a raise would roll back the counter)
            row = c.execute("SELECT * FROM users WHERE name=?", (name.strip(),)).fetchone()
            if row and row["locked_until"] > now:
                verify_passphrase(None, passphrase)  # keep timing similar
            else:
                ok = verify_passphrase(row["pass_hash"] if row else None, passphrase)
                if ok:
                    c.execute("UPDATE users SET failed_count=0, locked_until=0 WHERE id=?", (row["id"],))
                    user = _user(row)
                elif row:
                    failed = row["failed_count"] + 1
                    locked = now + self.lockout_seconds if failed >= self.max_failed else 0
                    c.execute("UPDATE users SET failed_count=?, locked_until=? WHERE id=?",
                              (0 if locked else failed, locked, row["id"]))
        if user is None:
            raise AuthError("Invalid credentials or account temporarily locked.")
        return user

    def check_passphrase(self, user_id: int, passphrase: str) -> bool:
        """Step-up check used to approve risky actions. Counts toward lockout like a login."""
        with self.db.connect() as c:
            row = c.execute("SELECT name FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return False
        try:
            self.authenticate(row["name"], passphrase)
            return True
        except AuthError:
            return False

    # --- sessions -------------------------------------------------------------
    def create_session(self, user_id: int) -> tuple[str, str]:
        token, csrf, now = new_token(), new_token(), time.time()
        with self.db.tx() as c:
            c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            c.execute("INSERT INTO sessions (token_hash, user_id, csrf, created_at, expires_at) VALUES (?,?,?,?,?)",
                      (token_hash(token), user_id, csrf, now, now + self.session_seconds))
        return token, csrf

    def get_session(self, token: str | None) -> tuple[User, str] | None:
        if not token:
            return None
        with self.db.connect() as c:
            row = c.execute("SELECT s.csrf, s.expires_at, u.* FROM sessions s JOIN users u ON u.id=s.user_id "
                            "WHERE s.token_hash=?", (token_hash(token),)).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        return _user(row), row["csrf"]

    def delete_session(self, token: str | None) -> None:
        if token:
            with self.db.tx() as c:
                c.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
