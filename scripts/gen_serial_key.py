#!/usr/bin/env python3
"""Serial Key Generator for Eden Authenticator.

Generates serial keys by calling the Eden Authenticator service API.

Usage:
    python scripts/gen_serial_key.py --tier premium --activations 3 --expires-days 365
    python scripts/gen_serial_key.py --tier custom --features chat,voice,anime --activations 1
    python scripts/gen_serial_key.py --list
    python scripts/gen_serial_key.py --revoke EDN-PRE-abc123...
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

# Add project root to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from eden.config import Settings


def get_auth_token() -> str:
    """Get the authenticator admin token from settings."""
    settings = Settings.load()
    token = settings.authenticator_token
    if not token:
        # Try reading from secret file directly
        token_file = os.environ.get("AUTHENTICATOR_TOKEN_FILE")
        if token_file and Path(token_file).is_file():
            token = Path(token_file).read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError(
            "AUTHENTICATOR_TOKEN not configured. "
            "Set AUTHENTICATOR_TOKEN_FILE in .env or add authenticator_token to secrets."
        )
    return token


def get_base_url() -> str:
    """Get the authenticator service base URL."""
    # Default to localhost Docker port
    return os.environ.get("AUTHENTICATOR_URL", "http://127.0.0.1:8788")


def make_client(token: str) -> httpx.Client:
    """Create HTTP client with auth header."""
    return httpx.Client(
        base_url=get_base_url(),
        headers={"Authorization": f"Bearer {token}"},
        timeout=10.0,
    )


def generate_key(args: argparse.Namespace) -> None:
    """Generate a new serial key."""
    token = get_auth_token()
    with make_client(token) as client:
        payload = {
            "tier": args.tier,
            "max_activations": args.activations,
            "expires_days": args.expires_days,
            "notes": args.notes,
        }
        if args.tier == "custom":
            if not args.features:
                print("Error: --features required for custom tier", file=sys.stderr)
                sys.exit(1)
            payload["custom_features"] = [f.strip() for f in args.features.split(",")]

        response = client.post("/api/auth/keys/generate", json=payload)
        if response.status_code != 200:
            print(f"Error: {response.status_code} - {response.text}", file=sys.stderr)
            sys.exit(1)

        result = response.json()
        print(f"Key: {result['key']}")
        print(f"Tier: {result['tier']}")
        print(f"Features: {', '.join(result['features'])}")
        print(f"Max Activations: {result['max_activations']}")
        if result.get('expires_at'):
            import time
            expires = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(result['expires_at']))
            print(f"Expires: {expires}")


def list_keys(args: argparse.Namespace) -> None:
    """List all serial keys."""
    token = get_auth_token()
    with make_client(token) as client:
        response = client.get("/api/auth/keys")
        if response.status_code != 200:
            print(f"Error: {response.status_code} - {response.text}", file=sys.stderr)
            sys.exit(1)

        result = response.json()
        keys = result.get('keys', [])
        if not keys:
            print("No keys found.")
            return

        import time
        for k in keys:
            created = time.strftime('%Y-%m-%d %H:%M', time.localtime(k['created_at']))
            expires = "Never"
            if k.get('expires_at'):
                expires = time.strftime('%Y-%m-%d %H:%M', time.localtime(k['expires_at']))
            revoked = "REVOKED" if k.get('revoked_at') else ""
            print(f"{k['key']}  [{k['tier']}]  activations: {k['activation_count']}/{k['max_activations']}  created: {created}  expires: {expires}  {revoked}")
            if args.verbose:
                print(f"  Features: {', '.join(k['features'])}")
                print(f"  Devices: {', '.join(k['activated_devices']) or 'none'}")
                if k.get('notes'):
                    print(f"  Notes: {k['notes']}")
                print()


def revoke_key(args: argparse.Namespace) -> None:
    """Revoke a serial key."""
    token = get_auth_token()
    with make_client(token) as client:
        response = client.post("/api/auth/keys/revoke", json={"key": args.key})
        if response.status_code == 404:
            print(f"Key not found or already revoked: {args.key}", file=sys.stderr)
            sys.exit(1)
        elif response.status_code != 200:
            print(f"Error: {response.status_code} - {response.text}", file=sys.stderr)
            sys.exit(1)

        print(f"Key revoked: {args.key}")


def validate_key(args: argparse.Namespace) -> None:
    """Test validating a key (public endpoint, no auth needed)."""
    base_url = get_base_url()
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        payload = {
            "key": args.key,
            "device_id": args.device_id,
            "device_name": args.device_name,
        }
        response = client.post("/api/auth/validate", json=payload)
        result = response.json()
        print(json.dumps(result, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Eden Serial Key Generator",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Generate a premium key for 3 devices, valid 1 year
  python scripts/gen_serial_key.py --tier premium --activations 3 --expires-days 365

  # Generate a custom key with specific features
  python scripts/gen_serial_key.py --tier custom --features chat,voice,anime,manga --activations 1

  # List all keys
  python scripts/gen_serial_key.py --list

  # List all keys with details
  python scripts/gen_serial_key.py --list --verbose

  # Revoke a key
  python scripts/gen_serial_key.py --revoke EDN-PRE-abc123...

  # Test validate a key (public endpoint)
  python scripts/gen_serial_key.py --validate EDN-PRE-abc123... --device-id test-device

Tiers:
  basic      - chat, memory
  standard   - chat, voice, memory, anime, manga
  premium    - chat, voice, memory, anime, manga, music, ai_providers
  beta       - chat, voice, memory, anime, manga, music, ai_providers (no code, no wake)
  developer  - chat, voice, memory, anime, manga, music, ai_providers, code
  admin      - all features
  custom     - specify with --features

Features:
  chat, voice, anime, manga, music, memory, ai_providers, code, admin, all
"""
    )

    # Key generation
    gen_group = parser.add_argument_group("Key Generation")
    gen_group.add_argument("--tier", choices=["basic", "standard", "premium", "beta", "developer", "admin", "custom"],
                           default="standard", help="Key tier (default: standard)")
    gen_group.add_argument("--features", help="Comma-separated features for custom tier")
    gen_group.add_argument("--activations", type=int, default=1, help="Max device activations (default: 1)")
    gen_group.add_argument("--expires-days", type=int, default=365, help="Expiration in days (default: 365)")
    gen_group.add_argument("--notes", default="", help="Notes for this key")

    # Key listing
    list_group = parser.add_argument_group("Key Listing")
    list_group.add_argument("--list", action="store_true", help="List all keys")
    list_group.add_argument("--verbose", "-v", action="store_true", help="Verbose listing")

    # Key revocation
    revoke_group = parser.add_argument_group("Key Revocation")
    revoke_group.add_argument("--revoke", metavar="KEY", help="Revoke a key")

    # Validation (public)
    validate_group = parser.add_argument_group("Validation (public endpoint)")
    validate_group.add_argument("--validate", metavar="KEY", help="Test validate a key")
    validate_group.add_argument("--device-id", default="test-device", help="Device ID for validation")
    validate_group.add_argument("--device-name", default="Test Device", help="Device name for validation")

    # Config
    parser.add_argument("--url", default=None, help="Authenticator service URL (default: http://127.0.0.1:8788)")

    args = parser.parse_args()

    if args.url:
        os.environ["AUTHENTICATOR_URL"] = args.url

    if args.list:
        list_keys(args)
    elif args.revoke:
        revoke_key(args)
    elif args.validate:
        validate_key(args)
    else:
        generate_key(args)


if __name__ == "__main__":
    main()