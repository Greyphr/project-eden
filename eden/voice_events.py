"""Publishing hook for voice-session events.

Voice code calls `emit("kind", services=..., ...)`; the EventBus on Services stores the event and fans it out
to the admin panel. Nothing here logs, and no audio or tool arguments are passed through. The module-level bus
is only a fallback for callers that have no Services object; callers in the app always pass theirs.
"""
from __future__ import annotations

from typing import Any

from .events import EventBus

_default_bus: EventBus | None = None


def configure(bus: EventBus | None) -> None:
    """Set the fallback bus used by callers without an explicit Services object."""
    global _default_bus
    _default_bus = bus


def emit(kind: str, *, services: Any = None, bus: EventBus | None = None, **data) -> None:
    target = bus or (getattr(services, "events", None) if services is not None else None) or _default_bus
    if target is not None:
        target.publish(kind, **data)
