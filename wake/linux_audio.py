"""Direct-audio entry point for the Linux Docker override.

It reuses the Windows host program's local wake detection, bounded microphone queue and session code.
Only the hardware defaults change: Eden is reached over the internal Docker network and the device
token comes from a Docker secret. Logs sent during a session are forwarded to Eden's Voice log.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from eden_wake import main_async, parse_args

CONTAINER_URL = "ws://eden:8000/ws/wake"
TOKEN_FILE = "/run/secrets/wake_device_token"


def container_args(argv=None) -> argparse.Namespace:
    args = parse_args(argv)
    if args.list_devices:
        return args
    args.url = os.environ.get("WAKE_URL", CONTAINER_URL)
    args.token_file = os.environ.get("WAKE_DEVICE_TOKEN_FILE", TOKEN_FILE)
    if not Path(args.token_file).is_file():
        raise SystemExit(f"No device token at {args.token_file}. Create one in Eden and save it there. "
                         "See wake/README.md.")
    return args


def main() -> None:
    args = container_args()
    if args.list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return
    try:
        sys.exit(asyncio.run(main_async(args)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
