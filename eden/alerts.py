"""Eden's watchdog: folds internal errors, service health, disk/DB checks and update info into one alert list.

The list drives three things: the owner-only Home alerts widget, the notification bell, and the orb state.
Serious items (an ERROR/CRITICAL log line, an unreachable internal service, a failing database) set the orb
and the Home card to the alert state. A background loop refreshes every 30 seconds; no external calls are
made except the fixed internal /health URLs from settings.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import threading
import time
from urllib.parse import urlparse

import httpx

from .config import Settings

log = logging.getLogger("eden.alerts")

CHECK_SECONDS = 30
SERVICE_TIMEOUT = 3.0
MAX_ERROR_ITEMS = 10
ERROR_ALERT_SECONDS = 30 * 60          # a single error stops colouring the orb after half an hour
ERROR_WARN_SECONDS = 6 * 3600          # it stays visible on the card for six hours
DISK_ALERT = 100 * 1024 * 1024
DISK_WARN = 500 * 1024 * 1024


def _host(url: str) -> str:
    try:
        return urlparse(url).hostname or ""
    except ValueError:
        return ""


class SystemMonitor:
    def __init__(self, settings: Settings, db, errors, updates=None):
        self.settings = settings
        self.db = db
        self.errors = errors
        self.updates = updates
        self._items: list[dict] = []
        self._checked_at: float | None = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    # ---------------------------------------------------------------- snapshot
    def _states(self) -> dict[str, tuple[str, float]]:
        try:
            with self.db.connect() as c:
                rows = c.execute("SELECT alert_id, action, until FROM alert_states").fetchall()
            return {row["alert_id"]: (row["action"], float(row["until"] or 0)) for row in rows}
        except Exception:
            return {}

    def _visible(self, items: list[dict]) -> list[dict]:
        states, now, out = self._states(), time.time(), []
        for item in items:
            state = states.get(str(item.get("id") or ""))
            if state:
                action, until = state
                if action == "ignore" or (action == "snooze" and until > now):
                    continue
            out.append(item)
        return out

    def snapshot(self) -> dict:
        items = self._visible(self._items)
        level = "alert" if any(i["severity"] == "alert" for i in items) else (
            "warn" if any(i["severity"] == "warn" for i in items) else "ok")
        try:
            tasks = len(asyncio.all_tasks())
        except RuntimeError:
            tasks = 0
        return {"level": level, "items": items, "count": len(items), "checked_at": self._checked_at,
                "process": {"pid": os.getpid(), "threads": threading.active_count(), "tasks": tasks}}

    def ack(self, alert_id: str, action: str, hours: int = 4) -> dict:
        """Hide one alert until it clears (ignore) or for a while (snooze)."""
        if action not in {"ignore", "snooze"}:
            raise ValueError("Unknown alert action.")
        if not any(str(item.get("id") or "") == alert_id for item in self._items):
            raise KeyError(alert_id)
        until = 0.0 if action == "ignore" else time.time() + max(1, min(int(hours), 168)) * 3600
        with self.db.tx() as c:
            c.execute("INSERT INTO alert_states (alert_id, action, until, updated_at) VALUES (?,?,?,?) "
                      "ON CONFLICT(alert_id) DO UPDATE SET action=excluded.action, until=excluded.until, "
                      "updated_at=excluded.updated_at", (alert_id[:120], action, until, time.time()))
        return self.snapshot()

    def _set(self, items: list[dict]) -> None:
        order = {"alert": 0, "warn": 1, "info": 2}
        self._items = sorted(items, key=lambda i: (order.get(i.get("severity"), 9), -float(i.get("ts") or 0)))[:20]
        self._checked_at = time.time()

    # ---------------------------------------------------------------- checks
    def _error_items(self) -> list[dict]:
        now = time.time()
        try:
            rows = self.errors.recent(now - ERROR_WARN_SECONDS, 60)
        except Exception:
            return []
        seen, items = set(), []
        for row in rows:   # newest first
            level = str(row.get("level") or "").upper()
            if level not in {"WARNING", "ERROR", "CRITICAL"}:
                continue
            key = (row.get("source"), row.get("location"), row.get("message"))
            if key in seen:
                continue
            seen.add(key)
            age = max(0.0, now - float(row.get("ts") or now))
            serious = level in {"ERROR", "CRITICAL"}
            digest = hashlib.sha1("\0".join(str(part or "") for part in key).encode("utf-8")).hexdigest()[:16]
            items.append({"id": "error:" + digest,
                          "kind": "error", "severity": "alert" if serious and age <= ERROR_ALERT_SECONDS else "warn",
                          "title": f"{row.get('source')} {level.lower()}",
                          "detail": str(row.get("message") or "")[:320],
                          "where": str(row.get("location") or "")[:200],
                          "ts": float(row.get("ts") or now)})
            if len(items) >= MAX_ERROR_ITEMS:
                break
        return items

    def _services(self) -> list[tuple[str, str]]:
        s = self.settings
        found = []
        if s.speaker_url:
            found.append(("Voice ID", s.speaker_url + "/health"))
        if s.wake_service_url:
            found.append(("Wake word", s.wake_service_url + "/health"))
        if s.anime_enabled and s.anime_bridge_url:
            found.append(("Anime", s.anime_bridge_url + "/health"))
        if s.code_harness_enabled and s.code_harness_url:
            found.append(("Code harness", s.code_harness_url + "/health"))
        return found

    async def _service_item(self, client: httpx.AsyncClient, name: str, url: str) -> dict | None:
        try:
            r = await asyncio.wait_for(client.get(url), timeout=SERVICE_TIMEOUT)
            if r.status_code < 400:
                return None
            detail = f"{name} answered HTTP {r.status_code}."
        except Exception:
            detail = f"{name} is not answering at {_host(url)}."
        return {"id": "service:" + name.lower().replace(" ", "-"), "kind": "service", "severity": "alert",
                "title": f"{name} unavailable", "detail": detail, "ts": time.time()}

    def _runtime_items(self) -> list[dict]:
        items = []
        try:
            with self.db.connect() as c:
                c.execute("SELECT 1").fetchone()
        except Exception:
            items.append({"id": "db", "kind": "database", "severity": "alert", "title": "Database unavailable",
                          "detail": "Eden could not read its local database.", "ts": time.time()})
        try:
            free = shutil.disk_usage(self.settings.data_dir).free
            if free < DISK_ALERT:
                items.append({"id": "disk", "kind": "disk", "severity": "alert", "title": "Low disk space",
                              "detail": f"Only {free // (1024 * 1024)} MB free on /data.", "ts": time.time()})
            elif free < DISK_WARN:
                items.append({"id": "disk", "kind": "disk", "severity": "warn", "title": "Disk space is getting low",
                              "detail": f"{free // (1024 * 1024)} MB free on /data.", "ts": time.time()})
        except Exception:
            pass
        return items

    def _update_items(self) -> list[dict]:
        if self.updates is None:
            return []
        snap = self.updates.snapshot()
        if not snap.get("update_available"):
            return []
        rel = snap.get("release") or {}
        return [{"id": "update:" + str(rel.get("tag") or snap.get("latest")),
                 "kind": "update", "severity": "warn", "title": "Eden update available",
                 "detail": f"{snap.get('latest')} is ready (you are on {snap.get('current')}). Open System to queue it.",
                 "url": rel.get("url") or "", "ts": float(snap.get("checked_at") or time.time())}]

    async def refresh(self) -> dict:
        async with self._lock:
            items = self._error_items() + self._runtime_items()
            checks = self._services()
            if checks:
                async with httpx.AsyncClient(timeout=SERVICE_TIMEOUT, follow_redirects=False, trust_env=False) as client:
                    results = await asyncio.gather(*(self._service_item(client, n, u) for n, u in checks))
                items += [r for r in results if r]
            items += self._update_items()
            self._set(items)
            return self.snapshot()

    async def _loop(self) -> None:
        await asyncio.sleep(8)
        while True:
            try:
                before = time.monotonic()
                await self.refresh()
                if time.monotonic() - before > CHECK_SECONDS * 3:
                    log.warning("alert check took longer than expected")
            except Exception:
                log.warning("alert check failed")
            await asyncio.sleep(CHECK_SECONDS)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None
