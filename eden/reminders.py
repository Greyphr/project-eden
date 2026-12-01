"""Spot reminders in ordinary conversation.

The language model can call add_reminder, but a sentence like "remind me to call the plumber" should still
work when a provider is down. This extractor is deliberately small and explicit: it only picks up phrases
that clearly ask for a reminder, or a future task ("I need to ... later").
"""
from __future__ import annotations

import re

MAX_REMINDER = 200

_FUTURE = (r"(?:later|tomorrow|tonight|today|this\s+(?:morning|afternoon|evening|week|weekend)|"
           r"next\s+(?:week|month|year)|on\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
           r"at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b)")

_EXPLICIT = (
    re.compile(r"\b(?:please\s+)?remind\s+me\s+to\s+(?P<t>.+)", re.I),
    re.compile(r"\b(?:please\s+)?remind\s+me\s+that\s+(?P<t>.+)", re.I),
    re.compile(r"\b(?:please\s+)?(?:set|add|make)\s+(?:a\s+)?reminder\s+(?:to\s+|that\s+)?(?P<t>.+)", re.I),
    re.compile(r"\b(?:please\s+)?(?:remember|don'?t\s+forget|do\s+not\s+forget)\s+to\s+(?P<t>.+)", re.I),
    re.compile(r"\b(?:i\s+(?:need|have|must|should)\s+to\s+remember\s+to|"
               r"i\s+(?:need|have|must|should)\s+remember\s+to)\s+(?P<t>.+)", re.I),
)
_FUTURE_TASK = re.compile(
    rf"\b(?:i\s+(?:need|have|must|ought)\s+to|i\s+should)\s+(?P<t>.+?\b{_FUTURE}\b.*)", re.I)


def _clean(text: str) -> str | None:
    text = " ".join(str(text or "").split()).strip(" \t\r\n\"'“”")
    text = re.sub(r"^that\s+", "", text, flags=re.I)
    text = re.sub(r"\s+(?:please|okay|ok)$", "", text, flags=re.I)
    text = text.strip(" .,!?:;")
    if len(text) < 2 or text.lower() in {"later", "tomorrow", "tonight"}:
        return None
    return text[:MAX_REMINDER].rstrip()


def extract_reminder(text: str) -> str | None:
    """Return the reminder text, or None when the sentence is not asking for one."""
    for pattern in _EXPLICIT:
        match = pattern.search(str(text or ""))
        if match:
            return _clean(match.group("t"))
    match = _FUTURE_TASK.search(str(text or ""))
    return _clean(match.group("t")) if match else None
