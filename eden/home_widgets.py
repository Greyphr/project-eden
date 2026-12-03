"""Which widgets each person has put on Home, in the order they were added.

One row per person. No row means the defaults, so a brand new account gets the familiar cards without a
migration; saving an empty list is different from never saving, so removing every widget stays empty.
Sizes are a small per-widget map; order stays in the widget list so a layout can never reorder Home by itself.
"""
from __future__ import annotations

import json
import time

from .db import Database

# The ids the panel knows how to draw. Unknown ids are dropped so a stale or tampered row cannot break Home.
CATALOG = ("nowplaying", "chat", "approvals", "alerts", "anime-news-schedule", "anime-news-livechart",
           "anime-tracker", "manga", "todo", "system")
DEFAULT_WIDGETS = ("nowplaying", "chat", "approvals", "alerts")
SIZES = ("normal", "wide", "tall", "large")
MAX_WIDGETS = len(CATALOG)


class HomeWidgets:
    def __init__(self, db: Database):
        self.db = db

    def _state(self, user_id: int) -> tuple[list[str], dict[str, str]]:
        with self.db.connect() as c:
            row = c.execute("SELECT widgets, layout FROM home_widgets WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            return list(DEFAULT_WIDGETS), {}
        try:
            items = json.loads(row["widgets"])
        except (TypeError, ValueError):
            items = None
        clean = self._clean(items) if isinstance(items, list) else list(DEFAULT_WIDGETS)
        try:
            layout = json.loads(row["layout"])
        except (TypeError, ValueError):
            layout = None
        return clean, self._clean_layout(layout, clean)

    def get(self, user_id: int) -> list[str]:
        return self._state(user_id)[0]

    def get_layout(self, user_id: int) -> dict[str, str]:
        return self._state(user_id)[1]

    def set(self, user_id: int, widgets: list[str], layout: dict | None = None) -> list[str]:
        clean = self._clean(widgets)
        with self.db.tx() as c:
            if layout is None:   # an older client only knows about widgets; keep the sizes it already had
                row = c.execute("SELECT layout FROM home_widgets WHERE user_id=?", (user_id,)).fetchone()
                try:
                    layout = json.loads(row["layout"]) if row else None
                except (TypeError, ValueError):
                    layout = None
            clean_layout = self._clean_layout(layout, clean)
            c.execute("INSERT INTO home_widgets (user_id, widgets, layout, updated_at) VALUES (?,?,?,?) "
                      "ON CONFLICT(user_id) DO UPDATE SET widgets=excluded.widgets, layout=excluded.layout, "
                      "updated_at=excluded.updated_at",
                      (user_id, json.dumps(clean), json.dumps(clean_layout), time.time()))
        return clean

    @staticmethod
    def _clean(widgets) -> list[str]:
        out: list[str] = []
        for widget in widgets:
            if isinstance(widget, str) and widget in CATALOG and widget not in out:
                out.append(widget)
        return out[:MAX_WIDGETS]

    @staticmethod
    def _clean_layout(layout, widgets: list[str]) -> dict[str, str]:
        if not isinstance(layout, dict):
            return {}
        out: dict[str, str] = {}
        for widget in widgets:
            size = layout.get(widget)
            if isinstance(size, str) and size in SIZES:
                out[widget] = size
        return out
