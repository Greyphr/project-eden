"""Password hashing, token helpers, encryption for stored secrets, simple rate limiting."""
from __future__ import annotations

import hashlib
import secrets
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet

_ph = PasswordHasher()
_DUMMY_HASH = _ph.hash("timing-equalizer-for-unknown-users")

MIN_PASSPHRASE_LEN = 12


def hash_passphrase(passphrase: str) -> str:
    if len(passphrase) < MIN_PASSPHRASE_LEN:
        raise ValueError(f"Passphrase must be at least {MIN_PASSPHRASE_LEN} characters.")
    return _ph.hash(passphrase)


async def verify_passphrase(stored_hash: str | None, passphrase: str) -> bool:
    """Always does one argon2 verification, so unknown users cost the same time as known ones.
    Runs in a thread pool to avoid blocking the event loop."""
    def _verify() -> bool:
        try:
            _ph.verify(stored_hash or _DUMMY_HASH, passphrase)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False
        return stored_hash is not None
    import asyncio
    return await asyncio.to_thread(_verify)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode(), b.encode())


class Vault:
    """Encrypts third-party tokens (e.g. Spotify) before they touch the database."""

    def __init__(self, master_key: str):
        self._fernet = Fernet(master_key.encode())

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        return self._fernet.decrypt(token.encode()).decode()


class RateLimiter:
    """In-memory sliding window. Fine for one container; move to Redis if you ever run several."""

    def __init__(self):
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._calls, self._max_window = 0, 0.0

    def _sweep(self, now: float) -> None:
        """Forget keys whose every hit has expired (login keys come from attacker-chosen names)."""
        for k in [k for k, h in self._hits.items() if not h or h[-1] <= now - self._max_window]:
            del self._hits[k]

    def allow(self, key: str, limit: int, window_s: float, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        self._max_window = max(self._max_window, window_s)
        self._calls += 1
        if self._calls % 500 == 0:
            self._sweep(now)
        hits = self._hits[key]
        while hits and hits[0] <= now - window_s:
            hits.popleft()
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True


def install_id(data_dir) -> str:
    """A random ID for THIS installation, made once and kept in the data folder. Serial-key activations are
    counted per install, so it must differ between machines (a user id like 1 is the same everywhere)."""
    from pathlib import Path
    path = Path(data_dir) / "install_id"
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if len(existing) >= 16 and existing.isalnum():
            return existing
    except OSError:
        pass
    fresh = secrets.token_hex(16)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(fresh, encoding="utf-8")
        tmp.replace(path)
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except OSError:
        pass   # read-only or odd volume: the ID then lasts for this run only
    return fresh
