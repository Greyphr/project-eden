"""Rule-based fallback: basic commands that work with NO language model (internet down, quota used up).
Every command still goes through the Policy Gateway like anything else."""
from __future__ import annotations

import re

_END = r"\s*[.!?]?\s*$"
_THING = r"(?:\s+(?:the\s+)?(?:music|song|track|playback|spotify|it))?"
RULES: list[tuple[re.Pattern, str, callable]] = [
    (re.compile(r"^\s*(?:what(?:'?s| is)\s+(?:the\s+)?time|what time is it(?:\s+now)?|time)" + _END, re.I), "get_time", lambda m: {}),
    (re.compile(r"^\s*(?:(?:what|how)(?:'?s| is)\s+)?(?:the\s+)?weather\b[^.?!]{0,30}" + _END, re.I), "get_weather", lambda m: {}),
    (re.compile(r"^\s*(?:pause|stop)" + _THING + _END, re.I), "spotify_pause", lambda m: {}),
    (re.compile(r"^\s*(?:resume|unpause|continue)" + _THING + _END, re.I), "spotify_resume", lambda m: {}),
    (re.compile(r"^\s*(?:next|skip)(?:\s+(?:song|track|one))?" + _END, re.I), "spotify_next", lambda m: {}),
    (re.compile(r"^\s*(?:previous|go back)(?:\s+(?:song|track|one))?" + _END, re.I), "spotify_previous", lambda m: {}),
    (re.compile(r"^\s*play\s+(?P<q>.+?)(\s+on spotify)?\s*$", re.I), "spotify_play", lambda m: {"query": m.group("q")[:120]}),
    (re.compile(r"^\s*remember( that)?\s+(?P<t>.+)$", re.I), "remember_fact", lambda m: {"text": m.group("t")[:500]}),
]


def match_intent(text: str) -> tuple[str, dict] | None:
    for pattern, tool, build in RULES:
        m = pattern.search(text)
        if m:
            return tool, build(m)
    return None


def format_result(tool: str, data: dict | None, message: str, status: str) -> str:
    if status != "ok" or not data:
        return message or "I could not do that."
    if "error" in data:
        return data["error"]
    if tool == "get_time":
        return f"It is {data['weekday']}, {data['iso'].replace('T', ' ')}."
    if tool == "get_weather":
        return f"{data['temperature_c']} degrees Celsius, {data['conditions']}, wind {data['wind_kmh']} km/h."
    if tool == "spotify_play":
        return f"Playing {data['playing']}" + (f" by {data['by']}." if data.get("by") else ".")
    if tool == "remember_fact":
        return "Okay, I will remember that."
    return data.get("ok") or "Done."
