"""Offline licence keys: no server to host, nothing to pay for.

You sign a small message once per tester with a private key that never leaves your computer. The app only holds
the matching PUBLIC key, so it can check a key is genuine but can never make one. Each key names the install
it was issued for, so it only works there. Activate once; the app keeps the licence and it keeps working."""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .security import constant_time_equals
from .users import ALL_FEATURES

PREFIX = "EDN1"
# Paste the public key printed by `python scripts/license_tool.py init` here before you build the app.
# (LICENSE_PUBLIC_KEY in the environment overrides it, which is handy for testing.)
BUNDLED_PUBLIC_KEY = "-gDxIa44Q1M4bXYrAvidrVo5cAkjBvpZIY8XvjiUGlU"


class LicenseError(ValueError):
    """The message is safe to show the person."""


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_license(private_key: Ed25519PrivateKey, *, install_id: str, tier: str = "beta", features=("all",),
                 expires_at: float | None = None, note: str = "", now: float | None = None) -> str:
    bad = [f for f in features if f != "all" and f not in ALL_FEATURES]
    if bad:
        raise ValueError(f"Unknown feature(s): {', '.join(bad)}")
    payload = {"v": 1, "iid": install_id, "tier": tier, "features": list(features),
               "exp": expires_at, "iat": now if now is not None else time.time(), "note": note}
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return f"{PREFIX}.{_b64e(body)}.{_b64e(private_key.sign(body))}"


def verify_license(token: str, public_key: str, install_id: str, now: float | None = None) -> dict:
    """Return the licence details, or raise LicenseError with a plain-English reason."""
    if not public_key:
        raise LicenseError("This build has no licence key configured, so keys cannot be checked.")
    try:
        prefix, body_b64, sig_b64 = token.strip().split(".")
        if prefix != PREFIX:
            raise ValueError
        body, sig = _b64d(body_b64), _b64d(sig_b64)
        Ed25519PublicKey.from_public_bytes(_b64d(public_key)).verify(sig, body)
        payload = json.loads(body)
        iid, tier = str(payload["iid"]), str(payload["tier"])
        features = [str(f) for f in payload["features"]]
        expires = payload.get("exp")
        issued = float(payload.get("iat") or 0)
    except (ValueError, KeyError, TypeError, InvalidSignature):
        raise LicenseError("That key is not valid. Check you copied all of it.") from None
    if not constant_time_equals(iid, install_id):
        raise LicenseError("That key was issued for a different installation. Send your install ID again.")
    if expires is not None and float(expires) < (now if now is not None else time.time()):
        raise LicenseError("That key has expired.")
    return {"tier": tier, "features": features, "expires_at": expires, "issued_at": issued}


class InstallLicense:
    """The licence for THIS installation, kept in the data folder and re-checked every time it is read."""

    def __init__(self, data_dir, public_key: str, install_id: str):
        self.path = Path(data_dir) / "license.key"
        self.public_key = public_key or BUNDLED_PUBLIC_KEY
        self.install_id = install_id

    def activate(self, token: str) -> dict:
        details = verify_license(token, self.public_key, self.install_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(token.strip(), encoding="utf-8")
        tmp.replace(self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        return details

    def info(self) -> dict | None:
        """Shaped like the old serial-key row so the rest of the app reads it the same way. None = no valid licence.
        An expired licence is still returned (so the panel can say so); it just grants nothing."""
        try:
            token = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        try:
            d = verify_license(token, self.public_key, self.install_id, now=0)   # now=0: ignore expiry here
        except LicenseError:
            return None
        return {"serial_key": token, "serial_tier": d["tier"], "serial_features": d["features"],
                "serial_expires_at": d["expires_at"], "serial_verified_at": d["issued_at"]}
