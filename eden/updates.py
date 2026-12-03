"""Read-only GitHub release checks plus a safe update request queue.

The eden container is read-only and has no Docker socket, so it can never update itself. It can check
GitHub, show what is new, and write a request under /data/update; the host script (scripts/update.sh)
consumes that request, rebuilds, health-checks, and rolls back on failure.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .egress import EgressBlocked, EgressClient
from .version import current_version

log = logging.getLogger("eden.updates")

API = "https://api.github.com"
REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,80}/[A-Za-z0-9_.-]{1,80}\Z")
TAG_RE = re.compile(r"[A-Za-z0-9._-]{1,80}\Z")
MAX_NOTES = 4000


def _parts(value: str) -> tuple[int, ...] | None:
    text = str(value or "").strip().lstrip("vV")
    if not text or text.lower() in {"dev", "unknown", "none"}:
        return None
    core = re.split(r"[-+]", text, maxsplit=1)[0]
    nums = []
    for piece in core.split("."):
        m = re.match(r"\d+", piece)
        if not m:
            break
        nums.append(int(m.group()))
    return tuple(nums) if nums else None


def is_newer(latest: str, current: str) -> bool | None:
    a, b = _parts(latest), _parts(current)
    if a is None or b is None:
        return None
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def _when(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def _release(data: dict) -> dict:
    tag = str(data.get("tag_name") or data.get("name") or "").strip()[:80]
    url = str(data.get("html_url") or "")
    if not url.startswith("https://github.com/"):
        url = ""
    notes = str(data.get("body") or "").strip()
    return {"tag": tag, "name": str(data.get("name") or tag)[:200], "url": url,
            "published_at": _when(data.get("published_at")), "prerelease": bool(data.get("prerelease")),
            "notes": notes[:MAX_NOTES]}


class UpdateChecker:
    def __init__(self, settings: Settings, http: EgressClient):
        self.settings = settings
        self.http = http
        self.current = current_version()
        self._lock = asyncio.Lock()
        self._snapshot: dict = self._empty()
        self._task: asyncio.Task | None = None

    def _empty(self) -> dict:
        return {"enabled": bool(self.settings.update_enabled), "repo": self.settings.update_repo,
                "channel": self.settings.update_channel, "current": self.current, "latest": None,
                "update_available": None, "checked_at": None, "apply_enabled": bool(self.settings.update_apply_enabled),
                "release": None, "error": None}

    def snapshot(self) -> dict:
        return dict(self._snapshot)

    async def status(self) -> dict:
        hours = max(1, int(self.settings.update_check_hours))
        checked = self._snapshot.get("checked_at") or 0
        if time.time() - checked > hours * 3600:
            return await self.check()
        return self.snapshot()

    async def check(self) -> dict:
        async with self._lock:
            base = self._empty()
            if not base["enabled"]:
                base["error"] = "Update checks are turned off."
                self._snapshot = base
                return self.snapshot()
            repo = str(self.settings.update_repo or "").strip()
            if not REPO_RE.match(repo):
                base["error"] = "EDEN_UPDATE_REPO must look like owner/repository."
                self._snapshot = base
                return self.snapshot()
            headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                       "User-Agent": "eden/" + self.current}
            if self.settings.github_token:
                headers["Authorization"] = "Bearer " + self.settings.github_token
            channel = (self.settings.update_channel or "stable").strip().lower()
            url = f"{API}/repos/{repo}/releases/latest"
            if channel == "prerelease":
                url = f"{API}/repos/{repo}/releases?per_page=10"
            try:
                r = await self.http.get(url, headers=headers, timeout=12)
            except EgressBlocked as exc:
                base["error"] = str(exc)
                base["checked_at"] = time.time()
                self._snapshot = base
                return self.snapshot()
            except Exception:
                base["error"] = "GitHub could not be reached."
                base["checked_at"] = time.time()
                self._snapshot = base
                return self.snapshot()
            base["checked_at"] = time.time()
            if r.status_code == 404:
                base["error"] = "No releases have been published yet."
                self._snapshot = base
                return self.snapshot()
            if r.status_code in (403, 429):
                base["error"] = "GitHub rate limit reached; try again later."
                self._snapshot = base
                return self.snapshot()
            if r.status_code != 200:
                base["error"] = f"GitHub answered HTTP {r.status_code}."
                self._snapshot = base
                return self.snapshot()
            try:
                data = r.json()
            except ValueError:
                base["error"] = "GitHub sent an unreadable reply."
                self._snapshot = base
                return self.snapshot()
            if isinstance(data, list):
                live = [row for row in data if isinstance(row, dict) and not row.get("draft")]
                data = next((row for row in live if row.get("prerelease")), None) or (live[0] if live else None)
            if not isinstance(data, dict) or not data.get("tag_name"):
                base["error"] = "No releases have been published yet."
                self._snapshot = base
                return self.snapshot()
            release = _release(data)
            base["release"] = release
            base["latest"] = release["tag"] or None
            base["update_available"] = is_newer(release["tag"], self.current)
            self._snapshot = base
            return self.snapshot()

    def queue(self, tag: str, requested_by: str) -> dict:
        if not self.settings.update_apply_enabled:
            raise RuntimeError("Applying updates is turned off (EDEN_UPDATE_APPLY=false).")
        tag = str(tag or "").strip()
        if not TAG_RE.match(tag):
            raise ValueError("That release tag is not valid.")
        folder = Path(self.settings.update_request_dir)
        folder.mkdir(parents=True, exist_ok=True)
        request = {"tag": tag, "requested_at": time.time(), "requested_by": requested_by}
        (folder / "request.json").write_text(json.dumps(request, indent=2), encoding="utf-8")
        return request

    async def _loop(self) -> None:
        await asyncio.sleep(45)
        while True:
            try:
                await self.check()
            except Exception:   # noqa: BLE001 - keep the background check alive
                log.warning("update check failed")
            await asyncio.sleep(max(1, int(self.settings.update_check_hours)) * 3600)

    def start(self) -> None:
        if self.settings.update_enabled and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None
