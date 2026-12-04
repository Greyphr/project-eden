"""Users, login with lockout, and server-side sessions."""
from __future__ import annotations

import time
from dataclasses import dataclass

from .db import Database
from .profile import ProfileImage, is_kind
from .security import hash_passphrase, new_token, token_hash, verify_passphrase
import asyncio

ROLES = ("owner", "family", "guest")


class AuthError(Exception):
    """Generic on purpose: never tell the caller whether the name or the passphrase was wrong."""


@dataclass(frozen=True)
class User:
    id: int
    name: str
    display_name: str
    role: str
    preferred_name: str = ""
    banner_at: float = 0.0
    pfp_at: float = 0.0


def _field(row, key, default):
    return row[key] if key in row.keys() else default


def _user(row) -> User:
    return User(row["id"], row["name"], row["display_name"], row["role"],
                _field(row, "preferred_name", "") or "", _field(row, "banner_at", 0) or 0,
                _field(row, "pfp_at", 0) or 0)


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

    def set_passphrase(self, name: str, passphrase: str) -> bool:
        """Returns False (and changes nothing) if there is no such user."""
        h = hash_passphrase(passphrase)
        with self.db.tx() as c:
            changed = c.execute("UPDATE users SET pass_hash=?, failed_count=0, locked_until=0 WHERE name=?", (h, name)).rowcount
            c.execute("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE name=?)", (name,))
        return changed > 0

    def get(self, user_id: int) -> User | None:
        with self.db.connect() as c:
            row = c.execute("SELECT id, name, display_name, role, preferred_name, banner_at, pfp_at "
                            "FROM users WHERE id=?", (user_id,)).fetchone()
        return _user(row) if row else None

    def get_owner(self) -> User | None:
        with self.db.connect() as c:
            row = c.execute("SELECT id, name, display_name, role, preferred_name, banner_at, pfp_at "
                            "FROM users WHERE role='owner'").fetchone()
        return _user(row) if row else None

    def list_users(self) -> list[User]:
        with self.db.connect() as c:
            return [_user(r) for r in c.execute("SELECT id, name, display_name, role, preferred_name, banner_at, pfp_at "
                                                 "FROM users ORDER BY id")]

    def update_profile(self, user_id: int, **changes) -> User:
        """Edit the profile only. The login name, role and passphrase are deliberately not editable here."""
        allowed = {"display_name", "preferred_name", "banner", "pfp"}
        if not changes or set(changes) - allowed:
            raise ValueError("Unknown profile field.")
        sets, args = [], []
        if "display_name" in changes:
            sets.append("display_name=?")
            args.append(changes["display_name"])
        if "preferred_name" in changes:
            sets.append("preferred_name=?")
            args.append(changes["preferred_name"])
        for kind in ("banner", "pfp"):
            if kind not in changes:
                continue
            image = changes[kind]
            if image is None:
                sets.append(f"{kind}=NULL, {kind}_type=NULL, {kind}_at=0")
            elif isinstance(image, ProfileImage):
                sets.append(f"{kind}=?, {kind}_type=?, {kind}_at=?")
                args.extend((image.data, image.content_type, time.time()))
            else:
                raise ValueError("Unknown profile image.")
        with self.db.tx() as c:
            c.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", (*args, user_id))
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise ValueError("No such user.")
        return _user(row)

    def get_media(self, user_id: int, kind: str) -> tuple[bytes, str] | None:
        """Return profile image bytes for this user's own panel; `kind` is never taken from SQL text."""
        if not is_kind(kind):
            return None
        with self.db.connect() as c:
            row = c.execute(f"SELECT {kind}, {kind}_type FROM users WHERE id=?", (user_id,)).fetchone()
        if not row or not row[0] or not row[1]:
            return None
        return row[0], row[1]

    async def authenticate(self, name: str, passphrase: str) -> User:
        """The (slow) argon2 check runs OUTSIDE any write transaction, so a flood of login attempts cannot hold the
        database write lock. Only the short counter update takes it, and it re-reads the counter inside the lock."""
        now = time.time()
        with self.db.connect() as c:
            row = c.execute("SELECT id, name, display_name, role, preferred_name, banner_at, pfp_at, pass_hash, "
                            "failed_count, locked_until FROM users WHERE name=?", (name.strip(),)).fetchone()
        locked = bool(row and row["locked_until"] > now)
        # A locked or unknown account still costs one argon2 verification, to keep timing similar.
        ok = await verify_passphrase(None if (locked or not row) else row["pass_hash"], passphrase)
        if ok:
            with self.db.tx() as c:
                c.execute("UPDATE users SET failed_count=0, locked_until=0 WHERE id=?", (row["id"],))
            return _user(row)
        if row and not locked:
            with self.db.tx() as c:
                failed = (c.execute("SELECT failed_count FROM users WHERE id=?", (row["id"],)).fetchone()[0] or 0) + 1
                lock_until = now + self.lockout_seconds if failed >= self.max_failed else 0
                c.execute("UPDATE users SET failed_count=?, locked_until=? WHERE id=?",
                          (0 if lock_until else failed, lock_until, row["id"]))
        raise AuthError("Invalid credentials or account temporarily locked.")

    async def check_passphrase(self, user_id: int, passphrase: str) -> bool:
        """Step-up check used to approve risky actions. Counts toward lockout like a login."""
        with self.db.connect() as c:
            row = c.execute("SELECT name FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return False
        try:
            await self.authenticate(row["name"], passphrase)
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
            row = c.execute("SELECT s.csrf, s.expires_at, u.id, u.name, u.display_name, u.role, "
                            "u.preferred_name, u.banner_at, u.pfp_at "
                            "FROM sessions s JOIN users u ON u.id=s.user_id "
                            "WHERE s.token_hash=?", (token_hash(token),)).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        return _user(row), row["csrf"]

    def delete_session(self, token: str | None) -> None:
        if token:
            with self.db.tx() as c:
                c.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
