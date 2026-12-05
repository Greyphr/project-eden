"""Serial Key Authenticator Service.

A standalone FastAPI service that validates serial keys for Eden Desktop beta testers.
Keys have feature flags that determine what features the user can access.
"""
from __future__ import annotations

import json
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .db import Database
from .security import Vault, constant_time_equals


# ============================================================
# Feature definitions
# ============================================================

class Feature(str, Enum):
    """Features that can be granted via serial keys."""
    CHAT = "chat"                    # Basic chat with Eden
    VOICE = "voice"                  # Voice sessions (STT/TTS)
    WAKE = "wake"                    # Always listening (wake word detection)
    ANIME = "anime"                  # Anime player and library
    MANGA = "manga"                  # Manga reader
    MUSIC = "music"                  # Spotify/YouTube Music integration
    MEMORY = "memory"                # Long-term memory/personalization
    AI_PROVIDERS = "ai_providers"    # Custom AI provider keys (Gemini, OpenAI, etc.)
    CODE = "code"                    # Code harness/execution
    ADMIN = "admin"                  # Admin panel access (owner features)
    ALL = "all"                      # All features (creator key)


# Feature tiers for easy key generation
FEATURE_TIERS: dict[str, list[Feature]] = {
    "basic": [Feature.CHAT, Feature.MEMORY],
    "standard": [Feature.CHAT, Feature.VOICE, Feature.MEMORY, Feature.ANIME, Feature.MANGA],
    "premium": [Feature.CHAT, Feature.VOICE, Feature.WAKE, Feature.MEMORY, Feature.ANIME, Feature.MANGA, Feature.MUSIC, Feature.AI_PROVIDERS],
    "beta": [Feature.CHAT, Feature.VOICE, Feature.MEMORY, Feature.ANIME, Feature.MANGA, Feature.MUSIC, Feature.AI_PROVIDERS],  # everything except CODE and WAKE
    "developer": [Feature.CHAT, Feature.VOICE, Feature.WAKE, Feature.MEMORY, Feature.ANIME, Feature.MANGA, Feature.MUSIC, Feature.AI_PROVIDERS, Feature.CODE],
    "admin": [Feature.ALL],
}


# ============================================================
# Database schema
# ============================================================

AUTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS serial_keys (
    key TEXT PRIMARY KEY,
    tier TEXT NOT NULL,
    features TEXT NOT NULL DEFAULT '[]',
    max_activations INTEGER NOT NULL DEFAULT 1,
    activation_count INTEGER NOT NULL DEFAULT 0,
    activated_devices TEXT NOT NULL DEFAULT '[]',  -- JSON array of device IDs
    created_at REAL NOT NULL,
    expires_at REAL,
    last_used_at REAL,
    revoked_at REAL,
    notes TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_serial_keys_tier ON serial_keys(tier);
CREATE INDEX IF NOT EXISTS idx_serial_keys_expires ON serial_keys(expires_at);

CREATE TABLE IF NOT EXISTS activations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL REFERENCES serial_keys(key) ON DELETE CASCADE,
    device_id TEXT NOT NULL,
    device_name TEXT,
    ip_hash TEXT,
    activated_at REAL NOT NULL,
    last_seen_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activations_key ON activations(key);
CREATE INDEX IF NOT EXISTS idx_activations_device ON activations(device_id);
"""


# ============================================================
# Models
# ============================================================

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ValidateKeyRequest(Strict):
    key: str = Field(min_length=1, max_length=128)
    device_id: str = Field(min_length=1, max_length=128)
    device_name: str | None = Field(default=None, max_length=128)


class ValidateKeyResponse(Strict):
    valid: bool
    features: list[str] = Field(default_factory=list)
    tier: str | None = None
    expires_at: float | None = None
    activations_remaining: int | None = None
    error: str | None = None


class GenerateKeyRequest(Strict):
    tier: Literal["basic", "standard", "premium", "beta", "developer", "admin", "custom"] = "standard"
    custom_features: list[str] | None = Field(default=None, max_length=20)
    max_activations: int = Field(default=1, ge=1, le=100)
    expires_days: int | None = Field(default=365, ge=1, le=3650)
    notes: str = Field(default="", max_length=500)


class GenerateKeyResponse(Strict):
    key: str
    tier: str
    features: list[str]
    max_activations: int
    expires_at: float | None = None


class KeyInfo(Strict):
    key: str
    tier: str
    features: list[str]
    max_activations: int
    activation_count: int
    activated_devices: list[str]
    created_at: float
    expires_at: float | None
    last_used_at: float | None
    revoked_at: float | None
    notes: str


class ListKeysResponse(Strict):
    keys: list[KeyInfo]


class RevokeKeyRequest(Strict):
    key: str = Field(min_length=1, max_length=128)


# ============================================================
# Service
# ============================================================

@dataclass
class AuthenticatorService:
    db: Database
    vault: Vault
    auth_token: str

    def _hash_ip(self, ip: str) -> str:
        """Hash IP for privacy."""
        import hashlib
        return hashlib.sha256(ip.encode()).hexdigest()[:16]

    def _get_client_ip(self, request: Request) -> str:
        """Extract client IP from request."""
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def generate_key(self, tier: str, custom_features: list[str] | None,
                     max_activations: int, expires_days: int | None, notes: str) -> dict:
        """Generate a new serial key."""
        if tier == "custom":
            if not custom_features:
                raise ValueError("custom_features required for custom tier")
            features = [Feature(f) for f in custom_features]
        else:
            if tier not in FEATURE_TIERS:
                raise ValueError(f"Unknown tier: {tier}")
            features = FEATURE_TIERS[tier]

        # Generate key: EDN-{tier_prefix}-{random}
        tier_prefix = tier[:3].upper()
        random_part = secrets.token_urlsafe(24).replace("-", "").replace("_", "")[:24]
        key = f"EDN-{tier_prefix}-{random_part}"

        expires_at = time.time() + expires_days * 86400 if expires_days else None
        feature_list = [f.value for f in features]

        with self.db.tx() as c:
            c.execute("""
                INSERT INTO serial_keys (key, tier, features, max_activations, created_at, expires_at, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (key, tier, json.dumps(feature_list), max_activations, time.time(), expires_at, notes))

        return {
            "key": key,
            "tier": tier,
            "features": feature_list,
            "max_activations": max_activations,
            "expires_at": expires_at,
        }

    def validate_key(self, key: str, device_id: str, device_name: str | None,
                     client_ip: str) -> dict:
        """Validate a serial key and activate it for a device."""
        with self.db.connect() as c:
            row = c.execute("""
                SELECT key, tier, features, max_activations, activation_count,
                       activated_devices, created_at, expires_at, last_used_at, revoked_at
                FROM serial_keys WHERE key = ?
            """, (key,)).fetchone()

        if not row:
            return {"valid": False, "error": "Invalid key"}

        _, tier, features_json, max_activations, activation_count, activated_devices_json, \
            _, expires_at, _, revoked_at = row

        if revoked_at:
            return {"valid": False, "error": "Key has been revoked"}

        if expires_at and expires_at < time.time():
            return {"valid": False, "error": "Key has expired"}

        features = json.loads(features_json)
        activated_devices = json.loads(activated_devices_json)

        # Check if this device is already activated
        is_activated = device_id in activated_devices

        if not is_activated:
            # Check activation limit
            if activation_count >= max_activations:
                return {
                    "valid": False,
                    "error": f"Key activation limit reached ({max_activations} device(s))",
                    "features": features,
                    "tier": tier,
                    "expires_at": expires_at,
                    "activations_remaining": 0,
                }

            # Activate for this device
            activated_devices.append(device_id)
            with self.db.tx() as c:
                c.execute("""
                    UPDATE serial_keys
                    SET activation_count = activation_count + 1,
                        activated_devices = ?,
                        last_used_at = ?
                    WHERE key = ?
                """, (json.dumps(activated_devices), time.time(), key))

                c.execute("""
                    INSERT INTO activations (key, device_id, device_name, ip_hash, activated_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (key, device_id, device_name, self._hash_ip(client_ip), time.time(), time.time()))
        else:
            # Update last seen
            with self.db.tx() as c:
                c.execute("""
                    UPDATE serial_keys SET last_used_at = ? WHERE key = ?
                """, (time.time(), key))
                c.execute("""
                    UPDATE activations SET last_seen_at = ?
                    WHERE key = ? AND device_id = ?
                """, (time.time(), key, device_id))

        return {
            "valid": True,
            "features": features,
            "tier": tier,
            "expires_at": expires_at,
            "activations_remaining": max_activations - activation_count - (0 if is_activated else 1),
        }

    def list_keys(self) -> list[dict]:
        """List all serial keys (admin only)."""
        with self.db.connect() as c:
            rows = c.execute("""
                SELECT key, tier, features, max_activations, activation_count,
                       activated_devices, created_at, expires_at, last_used_at, revoked_at, notes
                FROM serial_keys ORDER BY created_at DESC
            """).fetchall()

        return [{
            "key": r["key"],
            "tier": r["tier"],
            "features": json.loads(r["features"]),
            "max_activations": r["max_activations"],
            "activation_count": r["activation_count"],
            "activated_devices": json.loads(r["activated_devices"]),
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "last_used_at": r["last_used_at"],
            "revoked_at": r["revoked_at"],
            "notes": r["notes"] or "",
        } for r in rows]

    def revoke_key(self, key: str) -> bool:
        """Revoke a serial key."""
        with self.db.tx() as c:
            changed = c.execute("""
                UPDATE serial_keys SET revoked_at = ? WHERE key = ? AND revoked_at IS NULL
            """, (time.time(), key)).rowcount
        return changed > 0


# ============================================================
# FastAPI app
# ============================================================

# Disable FastAPI telemetry to avoid compatibility issues with uvicorn
import os
os.environ.setdefault("FASTAPI_DISABLE_TELEMETRY", "1")

from .config import Settings

def create_authenticator_app(settings: Settings | None = None, settings_path: Path | str | None = None) -> FastAPI:
    """Create the authenticator FastAPI application."""

    # Use provided settings or load from environment/secrets
    if settings is None:
        settings = Settings.load()

    db = Database(settings.db_path)
    with db.connect() as conn:
        conn.executescript(AUTH_SCHEMA)

    vault = Vault(settings.master_key)

    # The authenticator token is used for admin operations (generating, listing, revoking keys)
    auth_token = settings.authenticator_token or secrets.token_urlsafe(32)

    service = AuthenticatorService(db, vault, auth_token)

    @asynccontextmanager
    async def lifespan(_app):
        yield

    app = FastAPI(title="Eden Authenticator", lifespan=lifespan)

    # ---------- Auth dependency ----------
    async def verify_admin_token(request: Request):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            raise HTTPException(401, "Missing or invalid Authorization header")
        token = auth_header[7:]
        if not constant_time_equals(token, auth_token):
            raise HTTPException(403, "Invalid admin token")
        return True

    # ---------- Public endpoints ----------
    @app.post("/api/auth/validate", response_model=ValidateKeyResponse)
    async def validate_key(body: ValidateKeyRequest, request: Request):
        """Validate a serial key for a device. Public endpoint for Eden Desktop."""
        result = service.validate_key(body.key, body.device_id, body.device_name,
                                       service._get_client_ip(request))
        return ValidateKeyResponse(**result)

    @app.get("/api/auth/health")
    async def health():
        return {"status": "ok", "service": "eden-authenticator"}

    # ---------- Admin endpoints (require Bearer token) ----------
    @app.post("/api/auth/keys/generate", response_model=GenerateKeyResponse,
              dependencies=[Depends(verify_admin_token)])
    async def generate_key(body: GenerateKeyRequest):
        """Generate a new serial key. Admin only."""
        try:
            result = service.generate_key(
                body.tier, body.custom_features, body.max_activations,
                body.expires_days, body.notes
            )
            return GenerateKeyResponse(**result)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/auth/keys", response_model=ListKeysResponse,
             dependencies=[Depends(verify_admin_token)])
    async def list_keys():
        """List all serial keys. Admin only."""
        keys = service.list_keys()
        return ListKeysResponse(keys=[KeyInfo(**k) for k in keys])

    @app.post("/api/auth/keys/revoke", dependencies=[Depends(verify_admin_token)])
    async def revoke_key(body: RevokeKeyRequest):
        """Revoke a serial key. Admin only."""
        ok = service.revoke_key(body.key)
        if not ok:
            raise HTTPException(404, "Key not found or already revoked")
        return {"ok": True}

    return app


# ============================================================
# CLI entry point
# ============================================================

if __name__ == "__main__":
    import uvicorn
    from .config import Settings

    # Settings.load() reads from environment/secrets, not from a config file path
    settings = Settings.load()
    app = create_authenticator_app(settings=settings)
    uvicorn.run(app, host="0.0.0.0", port=8788)