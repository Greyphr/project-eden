"""Anime tools: check for new episodes, remember what the person is watching, and open an episode in the panel.

Titles and episode names come from the catalogue website, so these tools mark their output as untrusted: a fact the
model tries to save after reading it is stored unverified and never placed in future prompts.
"""
from __future__ import annotations

import asyncio

from pydantic import Field

from ..anime import AnimeError
from ..anime_picks import best_match
from .base import Risk, ToolArgs, ToolContext, ToolError, ToolRegistry, ToolSpec

HOUSEHOLD = frozenset({"owner", "family"})
MAX_CHECKED = 6


class WatchingArgs(ToolArgs):
    pass


class TrackArgs(ToolArgs):
    title: str = Field(min_length=1, max_length=120, description="The anime's name.")
    episode: int | None = Field(None, ge=1, le=9999, description="The episode they have reached, if they said.")
    remove: bool = Field(False, description="True to stop tracking this anime.")


class LatestArgs(ToolArgs):
    title: str | None = Field(None, max_length=120,
                              description="An anime's name. Leave empty to check everything they are watching.")


class PlayArgs(ToolArgs):
    title: str = Field(min_length=1, max_length=120, description="The anime to play.")
    episode: int | None = Field(None, ge=1, le=9999,
                                description="An exact episode number. Leave empty to continue where they left off.")
    latest: bool = Field(False, description="True to play the newest episode.")


def _anime(ctx: ToolContext):
    lib = ctx.services.anime
    if lib is None or not lib.enabled:
        raise ToolError("Anime is turned off.")
    return lib


async def _episodes(ctx: ToolContext, session: str) -> list[dict]:
    try:
        return await _anime(ctx).episode_list(session)
    except AnimeError as e:
        raise ToolError(str(e)) from None


async def _resolve(ctx: ToolContext, title: str) -> dict:
    """Titles they already track first (no search needed), then the catalogue."""
    tracked = ctx.services.anime_watch.list(ctx.user.id, 60)
    hit = best_match(title, tracked)
    if hit:
        return {"session": hit["session"], "title": hit["title"]}
    try:
        found = best_match(title, await _anime(ctx).search(title))
    except AnimeError as e:
        raise ToolError(str(e)) from None
    if not found:
        raise ToolError("I could not find that anime in the catalogue.")
    return {"session": found["session"], "title": found["title"]}


def _progress(ctx: ToolContext, session: str) -> int:
    row = next((r for r in ctx.services.anime_watch.list(ctx.user.id, 60) if r["session"] == session), None)
    return row["number"] if row else 0


async def anime_watching(ctx: ToolContext, args: WatchingArgs) -> dict:
    rows = ctx.services.anime_watch.list(ctx.user.id, 20)
    return {"watching": [{"title": r["title"], "last_episode_watched": r["number"] or None} for r in rows]}


async def anime_track(ctx: ToolContext, args: TrackArgs) -> dict:
    watch = ctx.services.anime_watch
    found = await _resolve(ctx, args.title)
    if args.remove:
        return {"removed": watch.remove(ctx.user.id, found["session"]), "title": found["title"]}
    number, episode_session = args.episode or _progress(ctx, found["session"]), ""
    if args.episode:
        match = next((e for e in await _episodes(ctx, found["session"]) if e["number"] == args.episode), None)
        episode_session = match["session"] if match else ""
    prior = next((r for r in watch.list(ctx.user.id, 60) if r["session"] == found["session"]), None)
    if prior and not args.episode:
        episode_session = prior["episode_session"]
    watch.upsert(ctx.user.id, found["session"], found["title"], number, episode_session)
    return {"tracking": found["title"], "last_episode_watched": number or None}


async def _latest_for(ctx: ToolContext, session: str, title: str) -> dict:
    episodes = await _episodes(ctx, session)
    seen = _progress(ctx, session)
    if not episodes:
        return {"title": title, "latest_episode": None, "last_episode_watched": seen or None}
    newest = episodes[-1]
    return {"title": title, "latest_episode": newest["number"], "latest_episode_title": newest["title"],
            "last_episode_watched": seen or None,
            "new_episodes_since_watched": max(0, newest["number"] - seen) if seen else None}


async def anime_latest(ctx: ToolContext, args: LatestArgs) -> dict:
    if args.title:
        found = await _resolve(ctx, args.title)
        return await _latest_for(ctx, found["session"], found["title"])
    rows = ctx.services.anime_watch.list(ctx.user.id, MAX_CHECKED)
    if not rows:
        raise ToolError("You are not tracking any anime yet. Tell me what you are watching and I will keep track.")
    gate = asyncio.Semaphore(3)

    async def one(row: dict) -> dict:
        async with gate:
            try:
                return await _latest_for(ctx, row["session"], row["title"])
            except ToolError as e:
                return {"title": row["title"], "error": str(e)}
    return {"checked": list(await asyncio.gather(*(one(r) for r in rows)))}


async def anime_play(ctx: ToolContext, args: PlayArgs) -> dict:
    found = await _resolve(ctx, args.title)
    episodes = await _episodes(ctx, found["session"])
    if not episodes:
        raise ToolError("That anime has no episodes listed yet.")
    seen = _progress(ctx, found["session"])
    if args.episode:
        pick = next((e for e in episodes if e["number"] == args.episode), None)
        if not pick:
            raise ToolError(f"{found['title']} only has episodes {episodes[0]['number']} to {episodes[-1]['number']}.")
    elif args.latest:
        pick = episodes[-1]
    else:   # continue: the episode after the last one watched, else the first
        pick = next((e for e in episodes if e["number"] > seen), None) or (episodes[-1] if seen else episodes[0])
    ctx.services.anime_watch.upsert(ctx.user.id, found["session"], found["title"], pick["number"], pick["session"])
    action = {"session": found["session"], "title": found["title"],
              "episode_session": pick["session"], "number": pick["number"]}
    if ctx.channel == "voice" and ctx.services.panel is not None:
        ctx.services.panel.push(ctx.user.id, {"type": "open_anime", **action})   # a voice reply has no chat card to carry it
    return {"playing": f"{found['title']} episode {pick['number']}", "latest_episode": episodes[-1]["number"],
            "open": action}


def anime_ready(services) -> bool:
    return bool(services.anime is not None and services.anime.enabled and services.anime_watch is not None)


def register(reg: ToolRegistry) -> None:
    gate = dict(enabled=anime_ready, returns_untrusted=True)
    reg.register(ToolSpec("anime_watching", "List the anime this person is watching and the last episode they watched.",
                          WatchingArgs, Risk.LOW, HOUSEHOLD, anime_watching, enabled=anime_ready))
    reg.register(ToolSpec("anime_track", "Remember an anime this person is watching, and the episode they have reached. "
                          "Use it when they say they started, are watching, or finished an episode of an anime.",
                          TrackArgs, Risk.LOW, HOUSEHOLD, anime_track, **gate, mutates_state=True))
    reg.register(ToolSpec("anime_latest", "Check whether a newer episode of an anime is out, or of everything they are "
                          "watching. Reports the newest episode and how many they have not watched.",
                          LatestArgs, Risk.LOW, HOUSEHOLD, anime_latest, timeout_s=30.0, **gate))
    reg.register(ToolSpec("anime_play", "Open an anime episode in the Anime page so the person can watch it. Use it when "
                          "they ask you to play or put on an anime. With no episode it continues where they left off.",
                          PlayArgs, Risk.LOW, HOUSEHOLD, anime_play, timeout_s=30.0, **gate, mutates_state=True))
