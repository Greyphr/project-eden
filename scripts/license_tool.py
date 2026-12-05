#!/usr/bin/env python3
"""Make and issue offline Eden licence keys. Run this on YOUR computer; never ship the private key.

  python scripts/license_tool.py init                          one time: makes license_private.pem + prints the public key
  python scripts/license_tool.py issue --install-id <ID>       prints a key for that tester's install
        [--tier beta] [--features chat,voice,...|all] [--days 30] [--note "Sam"]

The tester finds their install ID in Settings -> Account. With no --days the key never expires."""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from eden.licensing import _b64e, sign_license

KEY_FILE = Path("license_private.pem")


def load_private() -> Ed25519PrivateKey:
    if not KEY_FILE.exists():
        sys.exit(f"No {KEY_FILE} here. Run `init` first (and run this from the folder that holds it).")
    return serialization.load_pem_private_key(KEY_FILE.read_bytes(), password=None)


def public_text(private: Ed25519PrivateKey) -> str:
    raw = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _b64e(raw)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    pi = sub.add_parser("issue")
    pi.add_argument("--install-id", required=True)
    pi.add_argument("--tier", default="beta")
    pi.add_argument("--features", default="all", help="comma list or 'all'")
    pi.add_argument("--days", type=float, default=None, help="leave out for a key that never expires")
    pi.add_argument("--note", default="")
    sub.add_parser("show-public")
    a = ap.parse_args()

    if a.cmd == "init":
        if KEY_FILE.exists():
            sys.exit(f"{KEY_FILE} already exists. Delete it only if you want to invalidate EVERY key you issued.")
        private = Ed25519PrivateKey.generate()
        KEY_FILE.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
        KEY_FILE.chmod(0o600)
        print(f"Wrote {KEY_FILE}. BACK IT UP somewhere private and never commit or ship it.\n")
        print("Public key (paste into BUNDLED_PUBLIC_KEY in eden/licensing.py):\n" + public_text(private))
    elif a.cmd == "show-public":
        print(public_text(load_private()))
    else:
        features = [f.strip() for f in a.features.split(",") if f.strip()]
        expires = time.time() + a.days * 86400 if a.days else None
        print(sign_license(load_private(), install_id=a.install_id.strip(), tier=a.tier, features=features,
                           expires_at=expires, note=a.note))


if __name__ == "__main__":
    main()
