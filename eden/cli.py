"""Admin commands, run inside the container:
    docker compose run --rm eden python -m eden.cli create-user --name ada --display-name "Ada" --role owner
"""
from __future__ import annotations

import argparse
import getpass
import sys
import time

from .audit import AuditLog
from .config import Settings
from .db import Database
from .devices import DeviceStore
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
    cd = sub.add_parser("create-device", help="make a token for the wake-word program on one of your PCs")
    cd.add_argument("--user", required=True, help="whose voice sessions this device opens (owner or family)")
    cd.add_argument("--name", required=True, help="a label such as desk-pc")
    sub.add_parser("list-devices")
    rd = sub.add_parser("revoke-device", help="stop a device from connecting")
    rd.add_argument("--name", required=True)
    sub.add_parser("verify-audit")
    sub.add_parser("check", help="test every connection Eden needs and explain any failure")
    sub.add_parser("selftest-tools", help="call every low-risk owner tool through the Policy Gateway with safe test data")
    sub.add_parser("models", help="list the Gemini models your key can use")
    args = ap.parse_args(argv)

    if args.cmd == "check":
        import asyncio

        from .diagnose import diagnostic_registry, render, run_checks
        from .speaker import SpeakerClient
        settings = Settings.load()
        registry = diagnostic_registry()
        client = SpeakerClient(settings.speaker_url) if settings.speaker_url else None
        results = asyncio.run(run_checks(settings, registry, speaker_client=client))
        print(render(results))
        sys.exit(0 if all(c.ok for c in results) else 1)

    if args.cmd == "selftest-tools":
        import asyncio

        from .diagnose import render_tool_selftest, run_tool_selftest
        print(render_tool_selftest(asyncio.run(run_tool_selftest())))
        return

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
        if not users.set_passphrase(args.name, _ask_passphrase()):
            sys.exit(f"No user named '{args.name}'. Run list-users to see the names.")
        audit.append("cli", "user.passphrase_reset", {"name": args.name})
        print("Passphrase updated. Existing sessions were ended.")
    elif args.cmd == "list-users":
        for u in users.list_users():
            print(f"{u.id}\t{u.role}\t{u.name}\t{u.display_name}")
    elif args.cmd == "create-device":
        person = next((u for u in users.list_users() if u.name.lower() == args.user.strip().lower()), None)
        if person is None:
            sys.exit(f"No user named '{args.user}'. Run list-users to see the names.")
        if person.role not in ("owner", "family"):
            sys.exit("Only the owner and family members can have a wake-word device.")
        try:
            device, token = DeviceStore(db).create(person.id, args.name)
        except ValueError as e:
            sys.exit(str(e))
        audit.append("cli", "device.created", {"device": device.name, "user": person.name})
        print(f"Created device '{device.name}' for {person.name}.\n\nToken (shown ONCE, copy it now):\n\n  {token}\n\n"
              "Save it in the file  %USERPROFILE%\\.eden-wake\\token  on the PC that runs the wake program (see wake/README.md).")
    elif args.cmd == "list-devices":
        for d in DeviceStore(db).list_devices():
            seen = "never" if not d["last_seen"] else time.strftime("%Y-%m-%d %H:%M", time.localtime(d["last_seen"]))
            print(f"{d['id']}\t{d['name']}\t{d['owner']}\tlast seen {seen}")
    elif args.cmd == "revoke-device":
        if not DeviceStore(db).revoke(args.name):
            sys.exit(f"No device named '{args.name}'.")
        audit.append("cli", "device.revoked", {"device": args.name})
        print("Device revoked. It can no longer connect.")
    elif args.cmd == "verify-audit":
        ok, bad = audit.verify()
        print("Audit log intact." if ok else f"TAMPERING DETECTED at entry {bad}.")
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
