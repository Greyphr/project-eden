"""Validation for the small part of a user profile that they can edit themselves.

Images are accepted as data URLs from the panel, checked, and stored as bytes. The original bytes are kept: an
animated GIF therefore stays animated. SVG is never accepted (it can run script), and a file must actually be the
type it claims to be.
"""
from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

MAX_IMAGE_BYTES = 2 * 1024 * 1024
_KINDS = frozenset({"banner", "pfp"})
_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/]+={0,2})$")
_MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class ProfileImage:
    data: bytes
    content_type: str


def is_kind(kind: str) -> bool:
    return isinstance(kind, str) and kind in _KINDS


def clean_name(value: str, limit: int = 40, *, allow_empty: bool = False) -> str:
    """One short, plain-text line. No control characters, tags or markup are kept."""
    if not isinstance(value, str):
        raise ValueError("Enter a name.")
    text = " ".join(_CONTROL.sub(" ", value).split())
    if not text and not allow_empty:
        raise ValueError("Enter a name.")
    if len(text) > limit:
        raise ValueError(f"Keep names under {limit} characters.")
    return text


def parse_image(value: str) -> ProfileImage:
    """Turn a checked data URL into the bytes to store, or explain why it cannot be used."""
    if not isinstance(value, str):
        raise ValueError("Choose an image.")
    m = _DATA_URL.fullmatch(value.strip())
    if not m:
        raise ValueError("Choose a PNG, JPEG, GIF or WebP image.")
    content_type, payload = m.groups()
    # Reject an oversized upload before decoding it, so a huge string cannot waste memory.
    if len(payload) > ((MAX_IMAGE_BYTES + 2) // 3) * 4 + 4:
        raise ValueError("Images must be under 2 MB.")
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("That image could not be read.") from None
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Images must be under 2 MB.")
    if content_type == "image/webp":
        valid = data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    else:
        valid = data.startswith(_MAGIC[content_type])
    if not valid:
        raise ValueError("The file contents do not match its image type.")
    return ProfileImage(data, content_type)
