"""Users, login with lockout, and server-side sessions."""
from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass

from .db import Database
from .profile import ProfileImage, is_kind
from .security import Vault, hash_passphrase, new_token, token_hash, verify_passphrase

ROLES = ("creator", "owner", "family", "guest")


# Every feature a serial key can grant (mirrors eden.authenticator.Feature; "all" is expanded to this list).
ALL_FEATURES = ("chat", "voice", "wake", "anime", "manga", "music", "memory", "ai_providers", "code", "admin")
# Without LICENSE_REQUIRED only these were ever key-gated; everything else stays open as it always was.
KEY_GATED_FEATURES = ("code", "wake")


class AuthError(Exception):
    """Generic on purpose: never tell the caller whether the name or the passphrase was wrong."""


@dataclass(frozen=True)
class User:
    id: int
    name: str
    display_name: str
    role: str
    is_creator: int = 0
    preferred_name: str = ""
    banner_at: float = 0.0
    pfp_at: float = 0.0
    serial_key: str | None = None
    serial_tier: str | None = None
    serial_features: list[str] | None = None
    serial_expires_at: float | None = None
    serial_verified_at: float | None = None


def _field(row, key, default):
    return row[key] if key in row.keys() else default


def _prefs(data) -> dict:
    """Preferences are a plain JSON object; a corrupt or non-object value is treated as empty."""
    try:
        parsed = json.loads(data) if data else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _user(row) -> User:
    import json
    return User(
        row["id"], row["name"], row["display_name"], row["role"],
        _field(row, "is_creator", 0) or 0, _field(row, "preferred_name", "") or "",
        _field(row, "banner_at", 0) or 0, _field(row, "pfp_at", 0) or 0,
        _field(row, "serial_key", None),
        _field(row, "serial_tier", None),
        json.loads(_field(row, "serial_features", "[]") or "[]"),
        _field(row, "serial_expires_at", None),
        _field(row, "serial_verified_at", None),
    )


class UserStore:
    def __init__(self, db: Database, session_hours: int = 12, max_failed: int = 5, lockout_minutes: int = 15):
        self.db = db
        self.session_seconds = session_hours * 3600
        self.max_failed = max_failed
        self.lockout_seconds = lockout_minutes * 60

    def create_user(self, name: str, display_name: str, role: str, passphrase: str, is_creator: int = 0) -> User:
        if role not in ROLES:
            raise ValueError(f"Role must be one of {ROLES}.")
        pass_hash = hash_passphrase(passphrase)
        with self.db.tx() as c:
            if role in ("creator", "owner") and c.execute("SELECT 1 FROM users WHERE role IN ('creator', 'owner')").fetchone():
                raise ValueError("A creator or owner already exists.")
            cur = c.execute("INSERT INTO users (name, display_name, role, is_creator, pass_hash, created_at) VALUES (?,?,?,?,?,?)",
                            (name.strip(), display_name.strip(), role, is_creator, pass_hash, time.time()))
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

    # --- API keys (encrypted in vault) ----------------------------------------
    def set_api_key(self, user_id: int, provider: str, key: str, vault: Vault) -> None:
        enc = vault.encrypt(key)
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO api_keys (user_id, provider, key_enc, created_at) VALUES (?,?,?,?)",
                      (user_id, provider, enc, time.time()))

    def get_api_key(self, user_id: int, provider: str, vault: Vault) -> str | None:
        with self.db.connect() as c:
            row = c.execute("SELECT key_enc FROM api_keys WHERE user_id=? AND provider=?", (user_id, provider)).fetchone()
        if row:
            return vault.decrypt(row["key_enc"])
        return None

    def list_api_keys(self, user_id: int) -> list[str]:
        with self.db.connect() as c:
            rows = c.execute("SELECT provider FROM api_keys WHERE user_id=?", (user_id,)).fetchall()
        return [r["provider"] for r in rows]

    # --- Preferences (small JSON blob per person, never secrets) ---------------
    def get_preferences(self, user_id: int) -> dict:
        with self.db.connect() as c:
            row = c.execute("SELECT data FROM preferences WHERE user_id=?", (user_id,)).fetchone()
        return _prefs(row["data"] if row else None)

    def set_preference(self, user_id: int, key: str, value) -> dict:
        if not isinstance(key, str) or not key or len(key) > 64:
            raise ValueError("Preference keys are short strings.")
        with self.db.tx() as c:
            row = c.execute("SELECT data FROM preferences WHERE user_id=?", (user_id,)).fetchone()
            prefs = _prefs(row["data"] if row else None)
            prefs[key] = value
            c.execute("INSERT INTO preferences (user_id, data, updated_at) VALUES (?,?,?) "
                      "ON CONFLICT(user_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                      (user_id, json.dumps(prefs), time.time()))
        return prefs

    def delete_api_key(self, user_id: int, provider: str) -> bool:
        with self.db.tx() as c:
            changed = c.execute("DELETE FROM api_keys WHERE user_id=? AND provider=?", (user_id, provider)).rowcount
        return changed > 0

    # --- Account keys (verification keys) -------------------------------------
    def generate_account_key(self, user_id: int, features: list[str], expires_days: int | None = 30) -> str:
        key = secrets.token_urlsafe(32)
        expires_at = time.time() + expires_days * 86400 if expires_days else None
        with self.db.tx() as c:
            c.execute("INSERT INTO account_keys (key, user_id, features, created_at, expires_at) VALUES (?,?,?,?,?)",
                      (key, user_id, json.dumps(features), time.time(), expires_at))
        return key

    def verify_account_key(self, key: str) -> tuple[int, list[str]] | None:
        with self.db.connect() as c:
            row = c.execute("SELECT user_id, features, expires_at, used_at FROM account_keys WHERE key=?", (key,)).fetchone()
        if not row:
            return None
        if row["used_at"]:
            return None  # already used
        if row["expires_at"] and row["expires_at"] < time.time():
            return None  # expired
        # Mark as used
        with self.db.tx() as c:
            c.execute("UPDATE account_keys SET used_at=? WHERE key=?", (time.time(), key))
        return row["user_id"], json.loads(row["features"])

    def list_account_keys(self, user_id: int) -> list[dict]:
        with self.db.connect() as c:
            rows = c.execute("SELECT key, features, created_at, expires_at, used_at FROM account_keys WHERE user_id=? ORDER BY created_at DESC", (user_id,)).fetchall()
        return [dict(r) for r in rows]

    # --- Serial key verification ------------------------------------------------
    def set_serial_key(self, user_id: int, serial_key: str, tier: str, features: list[str], expires_at: float | None) -> None:
        """Store verified serial key info on the user account."""
        import json
        with self.db.tx() as c:
            c.execute("""
                UPDATE users SET serial_key=?, serial_tier=?, serial_features=?, serial_expires_at=?, serial_verified_at=?
                WHERE id=?
            """, (serial_key, tier, json.dumps(features), expires_at, time.time(), user_id))

    def get_serial_key_info(self, user_id: int) -> dict | None:
        """Get serial key info for the user."""
        import json
        with self.db.connect() as c:
            row = c.execute("SELECT serial_key, serial_tier, serial_features, serial_expires_at, serial_verified_at FROM users WHERE id=?", (user_id,)).fetchone()
        if not row or not row["serial_key"]:
            return None
        return {
            "serial_key": row["serial_key"],
            "serial_tier": row["serial_tier"],
            "serial_features": json.loads(row["serial_features"] or "[]"),
            "serial_expires_at": row["serial_expires_at"],
            "serial_verified_at": row["serial_verified_at"],
        }

    def allowed_features(self, user: User, license_required: bool = False, grant: dict | None = None) -> set[str]:
        """The features this person may use. The server is the only place this is decided; the panel just reads it."""
        info = grant or self.get_serial_key_info(user.id)   # the install licence, else an older per-account key
        keyed: set[str] | None = None
        if info:
            expires = info.get("serial_expires_at")
            if not (expires and expires < time.time()):          # an expired key grants nothing
                granted = set(info.get("serial_features") or [])
                keyed = set(ALL_FEATURES) if "all" in granted else granted & set(ALL_FEATURES)
        if license_required:
            return keyed or set()                                  # beta builds: no valid key, no features
        allowed = set(ALL_FEATURES) - set(KEY_GATED_FEATURES)      # self-hosted: only code and wake need a key
        if user.role in ("owner", "creator"):
            return set(ALL_FEATURES)
        if keyed is not None:
            return allowed | (keyed & set(KEY_GATED_FEATURES))
        if user.role == "family":
            return set(ALL_FEATURES)
        return allowed

    def feature_allowed(self, user: User, feature: str, license_required: bool = False, grant: dict | None = None) -> bool:
        return feature in self.allowed_features(user, license_required, grant)

    def clear_serial_key(self, user_id: int) -> None:
        """Clear serial key info (for upgrade/revoke)."""
        with self.db.tx() as c:
            c.execute("UPDATE users SET serial_key=NULL, serial_tier=NULL, serial_features='[]', serial_expires_at=NULL, serial_verified_at=NULL WHERE id=?", (user_id,))
