"""Tests for the Eden Authenticator service."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from eden.authenticator import (
    FEATURE_TIERS,
    Feature,
    AuthenticatorService,
    create_authenticator_app,
)
from eden.config import Settings
from eden.db import Database
from eden.security import Vault


def _settings(data_dir: Path | None = None):
    if data_dir is None:
        import tempfile
        data_dir = Path(tempfile.mkdtemp(prefix="test_auth_"))
    s = Settings(
        data_dir=data_dir,
        master_key=Fernet.generate_key().decode(),
        authenticator_token="test-admin-token-123",
    )
    return s


def _service(data_dir: Path | None = None):
    settings = _settings(data_dir)
    db = Database(settings.db_path)
    with db.connect() as conn:
        from eden.authenticator import AUTH_SCHEMA
        conn.executescript(AUTH_SCHEMA)
    vault = Vault(settings.master_key)
    return AuthenticatorService(db, vault, settings.authenticator_token)


def test_feature_tiers():
    """All feature tiers should have valid features."""
    for tier, features in FEATURE_TIERS.items():
        assert features, f"Tier {tier} should have features"
        for f in features:
            assert isinstance(f, Feature)


def test_generate_key_basic():
    """Generate a basic tier key."""
    svc = _service()
    result = svc.generate_key("basic", None, 1, 30, "test")
    assert result["key"].startswith("EDN-BAS-")
    assert result["key"].startswith("EDN-BAS-")
    assert result["tier"] == "basic"
    assert set(result["features"]) == {Feature.CHAT.value, Feature.MEMORY.value}
    assert result["max_activations"] == 1
    assert result["expires_at"] is not None


def test_generate_key_custom():
    """Generate a custom tier key."""
    svc = _service()
    result = svc.generate_key("custom", ["chat", "anime"], 2, 60, "custom test")
    assert result["key"].startswith("EDN-CUS-")
    assert result["tier"] == "custom"
    assert set(result["features"]) == {Feature.CHAT.value, Feature.ANIME.value}
    assert result["max_activations"] == 2


def test_generate_key_invalid_tier():
    """Invalid tier should raise ValueError."""
    svc = _service()
    with pytest.raises(ValueError, match="Unknown tier"):
        svc.generate_key("invalid", None, 1, 30, "")


def test_generate_key_custom_no_features():
    """Custom tier without features should raise ValueError."""
    svc = _service()
    with pytest.raises(ValueError, match="custom_features required"):
        svc.generate_key("custom", None, 1, 30, "")


def test_validate_key_success():
    """Validate a key successfully."""
    svc = _service()
    gen = svc.generate_key("standard", None, 2, 30, "")
    key = gen["key"]

    result = svc.validate_key(key, "device-1", "Test Device", "127.0.0.1")
    assert result["valid"] is True
    assert set(result["features"]) == {f.value for f in FEATURE_TIERS["standard"]}
    assert result["tier"] == "standard"
    assert result["activations_remaining"] == 1  # 2 max - 1 used


def test_validate_key_same_device_twice():
    """Validating same device twice should not consume extra activation."""
    svc = _service()
    gen = svc.generate_key("standard", None, 1, 30, "")
    key = gen["key"]

    # First validation
    result1 = svc.validate_key(key, "device-1", "Test Device", "127.0.0.1")
    assert result1["valid"] is True
    assert result1["activations_remaining"] == 0

    # Second validation for same device
    result2 = svc.validate_key(key, "device-1", "Test Device", "127.0.0.1")
    assert result2["valid"] is True
    assert result2["activations_remaining"] == 0


def test_validate_key_exhausted():
    """Key with max activations reached should fail for new device."""
    svc = _service()
    gen = svc.generate_key("standard", None, 1, 30, "")
    key = gen["key"]

    # Use the one activation
    svc.validate_key(key, "device-1", "Device 1", "127.0.0.1")

    # Try to activate another device
    result = svc.validate_key(key, "device-2", "Device 2", "127.0.0.1")
    assert result["valid"] is False
    assert "activation limit reached" in result["error"]


def test_validate_key_expired():
    """Expired key should fail."""
    svc = _service()
    gen = svc.generate_key("standard", None, 1, -1, "")  # expires in the past
    key = gen["key"]

    result = svc.validate_key(key, "device-1", "Device 1", "127.0.0.1")
    assert result["valid"] is False
    assert "expired" in result["error"].lower()


def test_validate_key_revoked():
    """Revoked key should fail."""
    svc = _service()
    gen = svc.generate_key("standard", None, 1, 30, "")
    key = gen["key"]

    # Revoke the key directly in DB
    with svc.db.tx() as c:
        c.execute("UPDATE serial_keys SET revoked_at = ? WHERE key = ?", (time.time(), key))

    result = svc.validate_key(key, "device-1", "Device 1", "127.0.0.1")
    assert result["valid"] is False
    assert "revoked" in result["error"].lower()


def test_validate_key_invalid():
    """Invalid key should fail."""
    svc = _service()
    result = svc.validate_key("EDN-INVALID-KEY", "device-1", "Device 1", "127.0.0.1")
    assert result["valid"] is False
    assert "invalid key" in result["error"].lower()


def test_list_keys():
    """List all keys."""
    svc = _service()
    svc.generate_key("basic", None, 1, 30, "note1")
    svc.generate_key("premium", None, 3, 60, "note2")

    keys = svc.list_keys()
    assert len(keys) == 2
    # Most recent first
    assert keys[0]["tier"] == "premium"
    assert keys[0]["notes"] == "note2"
    assert keys[1]["tier"] == "basic"
    assert keys[1]["notes"] == "note1"


def test_revoke_key():
    """Revoke a key."""
    svc = _service()
    gen = svc.generate_key("standard", None, 1, 30, "")
    key = gen["key"]

    ok = svc.revoke_key(key)
    assert ok is True

    # Second revoke should fail
    ok2 = svc.revoke_key(key)
    assert ok2 is False

    # Key should now fail validation
    result = svc.validate_key(key, "device-1", "Device 1", "127.0.0.1")
    assert result["valid"] is False


def test_fastapi_endpoints():
    """Test the FastAPI endpoints."""
    import tempfile
    test_dir = Path(tempfile.mkdtemp(prefix="test_auth_fastapi_"))
    settings = _settings(test_dir)
    app = create_authenticator_app(settings=settings)
    client = TestClient(app)

    # Health check
    resp = client.get("/api/auth/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"

    # Validate without auth (public endpoint)
    # First generate a key via admin endpoint
    resp = client.post(
        "/api/auth/keys/generate",
        json={"tier": "standard", "max_activations": 1, "expires_days": 30},
        headers={"Authorization": "Bearer test-admin-token-123"},
    )
    assert resp.status_code == 200
    key = resp.json()["key"]

    # Validate the key
    resp = client.post("/api/auth/validate", json={
        "key": key,
        "device_id": "test-device",
        "device_name": "Test Device"
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is True
    assert data["tier"] == "standard"

    # List keys (admin)
    resp = client.get("/api/auth/keys", headers={"Authorization": "Bearer test-admin-token-123"})
    assert resp.status_code == 200
    keys = resp.json()["keys"]
    assert len(keys) == 1

    # Revoke key (admin)
    resp = client.post("/api/auth/keys/revoke", json={"key": key},
                       headers={"Authorization": "Bearer test-admin-token-123"})
    assert resp.status_code == 200

    # Key should now be invalid
    resp = client.post("/api/auth/validate", json={
        "key": key,
        "device_id": "test-device",
        "device_name": "Test Device"
    })
    assert resp.status_code == 200
    assert resp.json()["valid"] is False


def test_fastapi_admin_auth_required():
    """Admin endpoints should require auth."""
    import tempfile
    test_dir = Path(tempfile.mkdtemp(prefix="test_auth_fastapi_"))
    settings = _settings(test_dir)  # Initialize DB
    app = create_authenticator_app(settings=settings)
    client = TestClient(app)

    # Without auth
    resp = client.post("/api/auth/keys/generate", json={"tier": "standard"})
    assert resp.status_code == 401

    # With wrong token
    resp = client.post("/api/auth/keys/generate", json={"tier": "standard"},
                       headers={"Authorization": "Bearer wrong-token"})
    assert resp.status_code == 403


def test_key_features_all_tier():
    """Admin tier should have all features."""
    svc = _service()
    result = svc.generate_key("admin", None, 1, 30, "")
    assert Feature.ALL.value in result["features"]


def test_activation_tracking():
    """Activations should be tracked in database."""
    svc = _service()
    gen = svc.generate_key("standard", None, 2, 30, "")
    key = gen["key"]

    svc.validate_key(key, "device-1", "Device 1", "192.168.1.1")
    svc.validate_key(key, "device-2", "Device 2", "192.168.1.2")

    with svc.db.connect() as c:
        rows = c.execute("SELECT device_id, device_name, ip_hash FROM activations WHERE key = ?", (key,)).fetchall()
        assert len(rows) == 2
        assert {r["device_id"] for r in rows} == {"device-1", "device-2"}
        # IP should be hashed
        for r in rows:
            assert len(r["ip_hash"]) == 16  # SHA256 truncated to 16 chars


if __name__ == "__main__":
    pytest.main([__file__, "-v"])