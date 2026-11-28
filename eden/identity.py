"""Speaker recognition hook (NOT wired in yet).

Design decision: who is logged in (passphrase now, passkey later) is the identity. Voice recognition is
only a HINT. It may say 'this sounds like Ada', which can personalise replies, but it can NEVER raise
privileges or approve anything, because voices can be recorded or cloned.

To build it later (see docs/BUILD_BRIEF.md): enrol each family member's voice locally (speaker embeddings,
e.g. a small open-source model), run it on the first seconds of mic audio on this machine only, and compare
with the logged-in user. On mismatch, lower the session to guest-level tools.
"""
from __future__ import annotations

from typing import Protocol


class SpeakerRecognizer(Protocol):
    async def identify(self, pcm16_16k: bytes) -> str | None:
        """Return a user name, or None if unknown."""


class NullSpeakerRecognizer:
    async def identify(self, pcm16_16k: bytes) -> str | None:
        return None
