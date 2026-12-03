"""Eden's version. The Docker build can inject EDEN_VERSION from a release tag; otherwise this is the source of truth."""
from __future__ import annotations

import os

__version__ = "0.1.0"


def current_version() -> str:
    return os.environ.get("EDEN_VERSION", "").strip() or __version__
