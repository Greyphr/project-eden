"""PyInstaller entry point for the single-file Eden desktop server."""
from eden.desktop import main

if __name__ == "__main__":
    raise SystemExit(main())
