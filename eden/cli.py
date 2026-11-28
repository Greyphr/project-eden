"""Admin commands, run inside the container:
    docker compose run --rm eden python -m eden.cli create-user --name ada --display-name "Ada" --role owner
"""
from __future__ import annotations

import argparse
import getpass
import sys

from .audit import AuditLog
from .config import Settings
from .db import Database
from .users import ROLES, UserStore


def _ask_passphrase() -> str:
    p1 = getpass.getpass("Passphrase (min 12 characters): ")
    if p1 != getpass.getpass("Repeat passphrase: "):
        sys.exit("Passphrases do not match.")
    return p1


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="eden.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cu = sub.add_parser("create-user")
    cu.add_argument("--name", required=True)
    cu.add_argument("--display-name", required=True)
    cu.add_argument("--role", choices=ROLES, required=True)
    rp = sub.add_parser("reset-passphrase")
    rp.add_argument("--name", required=True)
    sub.add_parser("list-users")
    sub.add_parser("verify-audit")
    sub.add_parser("check", help="test every connection Eden needs and explain any failure")
    sub.add_parser("models", help="list the Gemini models your key can use")
    args = ap.parse_args(argv)

    if args.cmd == "check":
        import asyncio

        from .diagnose import render, run_checks
        from .speaker import SpeakerClient
        from .tools import builtin, spotify
        from .tools.base import ToolRegistry
        settings = Settings.load()
        registry = ToolRegistry()
        builtin.register(registry)
        spotify.register(registry)
        client = SpeakerClient(settings.speaker_url) if settings.speaker_url else None
        results = asyncio.run(run_checks(settings, registry, speaker_client=client))
        print(render(results))
        sys.exit(0 if all(c.ok for c in results) else 1)

    if args.cmd == "models":
        import asyncio

        from .diagnose import list_models
        from .llm.types import ProviderError
        try:
            text, live = asyncio.run(list_models(Settings.load()))
        except ProviderError as e:
            sys.exit(f"Could not list models: {e}")
        print("Text models your key can use (set GEMINI_MODEL / GEMINI_FALLBACK_MODEL):")
        print("\n".join(f"  {m}" for m in text) or "  none")
        print("\nVoice (Gemini Live) models your key can use (set GEMINI_LIVE_MODEL):")
        print("\n".join(f"  {m}" for m in live) or "  none")
        return

    db = Database(Settings.load().db_path)
    users, audit = UserStore(db), AuditLog(db)
    if args.cmd == "create-user":
        u = users.create_user(args.name, args.display_name, args.role, _ask_passphrase())
        audit.append("cli", "user.created", {"name": u.name, "role": u.role})
        print(f"Created {u.role} '{u.name}'.")
    elif args.cmd == "reset-passphrase":
        users.set_passphrase(args.name, _ask_passphrase())
        audit.append("cli", "user.passphrase_reset", {"name": args.name})
        print("Passphrase updated. Existing sessions were ended.")
    elif args.cmd == "list-users":
        for u in users.list_users():
            print(f"{u.id}\t{u.role}\t{u.name}\t{u.display_name}")
    elif args.cmd == "verify-audit":
        ok, bad = audit.verify()
        print("Audit log intact." if ok else f"TAMPERING DETECTED at entry {bad}.")
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
