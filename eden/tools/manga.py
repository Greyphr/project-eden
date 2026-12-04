"""Manga tools: list and change the person's followed manga, and check for new chapters.

Titles come from the manga site, so these tools mark their output as untrusted: a fact the model tries to save after
reading it is stored unverified and never placed in future prompts.
"""
from __future__ import annotations

import asyncio

from pydantic import Field

from ..anime_picks import best_match
from ..manga import MangaError
from .base import Risk, ToolArgs, ToolContext, ToolError, ToolRegistry, ToolSpec

HOUSEHOLD = frozenset({"owner", "family"})
MAX_CHECKED = 6


class BookmarksArgs(ToolArgs):
    pass


class BookmarkArgs(ToolArgs):
    title: str = Field(min_length=1, max_length=120, description="The manga's name.")
    remove: bool = Field(False, description="True to stop following this manga.")


class LatestArgs(ToolArgs):
    title: str | None = Field(None, max_length=120,
                              description="A manga's name. Leave empty to check everything they follow.")


def _lib(ctx: ToolContext):
    lib = ctx.services.manga
    if lib is None or not lib.enabled:
        raise ToolError("Manga is turned off.")
    return lib


def _watch(ctx: ToolContext):
    watch = ctx.services.manga_watch
    if watch is None:
        raise ToolError("Manga bookmarks are not available.")
    return watch


async def _resolve(ctx: ToolContext, title: str) -> dict:
    """Titles they already follow first (no search needed), then the catalogue."""
    hit = best_match(title, _watch(ctx).list(ctx.user.id, 100))
    if hit:
        return {"slug": hit["slug"], "title": hit["title"]}
    try:
        found = best_match(title, await _lib(ctx).search(title))
    except MangaError as e:
        raise ToolError(str(e)) from None
    if not found:
        raise ToolError("I could not find that manga on mgeko.")
    return {"slug": found["slug"], "title": found["title"]}


async def manga_bookmarks(ctx: ToolContext, args: BookmarksArgs) -> dict:
    rows = _watch(ctx).list(ctx.user.id, 100)
    return {"bookmarks": [{"title": r["title"], "latest_chapter": r["latest_title"] or None,
                           "latest_at": r.get("latest_at") or None,
                           "new_chapters": bool(r["latest_chapter"] and r["latest_chapter"] != r["seen_chapter"])}
                          for r in rows]}


async def manga_bookmark(ctx: ToolContext, args: BookmarkArgs) -> dict:
    watch = _watch(ctx)
    found = await _resolve(ctx, args.title)
    if args.remove:
        return {"removed": watch.remove(ctx.user.id, found["slug"]), "title": found["title"]}
    try:
        chapters = await _lib(ctx).chapters(found["slug"])
    except MangaError:
        chapters = []
    latest = chapters[-1] if chapters else None
    watch.add(ctx.user.id, found["slug"], found["title"], "",
              latest["slug"] if latest else "", latest["title"] if latest else "",
              (latest.get("released_at") or 0) if latest else 0)
    return {"following": found["title"], "latest_chapter": latest["title"] if latest else None}


async def manga_latest(ctx: ToolContext, args: LatestArgs) -> dict:
    watch = _watch(ctx)
    rows = [await _resolve(ctx, args.title)] if args.title else watch.list(ctx.user.id, MAX_CHECKED)
    if not rows:
        raise ToolError("You have no manga bookmarked yet. Tell me a manga to follow and I will track it.")
    gate = asyncio.Semaphore(3)

    async def one(row: dict) -> dict:
        async with gate:
            try:
                chapters = await _lib(ctx).chapters(row["slug"])
            except (MangaError, ToolError) as e:
                return {"title": row["title"], "error": str(e)}
        stored = watch.get(ctx.user.id, row["slug"])
        seen = stored["seen_chapter"] if stored else ""
        if not chapters:
            return {"title": row["title"], "latest_chapter": None}
        newest = chapters[-1]
        if stored:
            watch.record_check(ctx.user.id, row["slug"], newest["slug"], newest["title"],
                               latest_at=newest.get("released_at") or 0, baseline=not seen)
        idx = next((i for i, c in enumerate(chapters) if c["slug"] == seen), None) if seen else None
        fresh = chapters[idx + 1:] if idx is not None else ([] if not seen else [newest])
        return {"title": row["title"], "latest_chapter": newest["title"], "latest_chapter_slug": newest["slug"],
                "new_chapters": len(fresh) if seen else None,
                "newest_chapters": [c["title"] for c in fresh[-3:]]}
    return {"checked": list(await asyncio.gather(*(one(r) for r in rows)))}


def manga_ready(services) -> bool:
    return bool(services.manga is not None and services.manga.enabled and services.manga_watch is not None)


def register(reg: ToolRegistry) -> None:
    gate = dict(enabled=manga_ready, returns_untrusted=True)
    reg.register(ToolSpec("manga_bookmarks", "List the manga this person follows and whether new chapters are out.",
                          BookmarksArgs, Risk.LOW, HOUSEHOLD, manga_bookmarks, **gate))
    reg.register(ToolSpec("manga_bookmark", "Follow a manga for this person so Eden can track new chapters, or stop "
                          "following it. Use it when they say they are reading, following, or done with a manga.",
                          BookmarkArgs, Risk.LOW, HOUSEHOLD, manga_bookmark, **gate, mutates_state=True))
    reg.register(ToolSpec("manga_latest", "Check whether new chapters are out for a followed manga, or for everything "
                          "they follow. Reports the newest chapter and how many they have not seen.",
                          LatestArgs, Risk.LOW, HOUSEHOLD, manga_latest, timeout_s=30.0, **gate))
