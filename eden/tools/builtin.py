"""Basic tools: time, weather, and per-person memory."""
from __future__ import annotations

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field

from .base import Risk, ToolArgs, ToolContext, ToolError, ToolRegistry, ToolSpec

ALL = frozenset({"owner", "family", "guest"})
HOUSEHOLD = frozenset({"owner", "family"})
# "unverified" is a session-only role for a voice that did not match the signed-in person.
# It has no memory and no personal tools: only harmless public information.
ANYONE = ALL | {"unverified"}


class NoArgs(ToolArgs):
    pass


class RememberArgs(ToolArgs):
    text: str = Field(min_length=1, max_length=500, description="The fact to remember, as a short sentence.")
    category: Literal["general", "preference", "person", "project", "habit", "experience", "goal", "music", "personality"] = Field(
        "general", description="What kind of fact this is.")


class RecallArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=200, description="What to look for in your memory of this person, in a few words.")


class ForgetArgs(ToolArgs):
    fact_id: int = Field(ge=1, description="Id of the fact to forget.")


class WeatherArgs(ToolArgs):
    place: str | None = Field(None, max_length=80,
                              description="A place name such as Lagos; leave empty for home.")


async def get_time(ctx: ToolContext, args: NoArgs) -> dict:
    now = datetime.now(ZoneInfo(ctx.services.settings.timezone))
    return {"iso": now.isoformat(timespec="seconds"), "weekday": now.strftime("%A"), "timezone": ctx.services.settings.timezone}


WEATHER_CODES = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog", 51: "light drizzle",
                 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 80: "rain showers",
                 81: "rain showers", 82: "violent showers", 95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def weather_enabled(services) -> bool:
    s = services.settings
    return s.home_lat is not None and s.home_lon is not None


async def _weather_get(ctx: ToolContext, url: str, params: dict) -> httpx.Response:
    """One quick try, then one retry; a second timeout reaches the gateway as a service timeout."""
    try:
        return await ctx.services.http.get(url, params=params, timeout=8.0)
    except httpx.TimeoutException:
        return await ctx.services.http.get(url, params=params, timeout=8.0)


async def get_weather(ctx: ToolContext, args: WeatherArgs) -> dict:
    s = ctx.services.settings
    if s.home_lat is None or s.home_lon is None:
        raise ToolError("Home location is not set. Add HOME_LAT and HOME_LON to .env.")
    lat, lon = s.home_lat, s.home_lon
    if args.place:
        geo = await _weather_get(ctx, "https://geocoding-api.open-meteo.com/v1/search",
                                 {"name": args.place, "count": 1})
        if geo.status_code != 200:
            raise ToolError(f"The place lookup returned HTTP {geo.status_code}.")
        hits = geo.json().get("results") or []
        if not hits:
            raise ToolError("I could not find that place.")
        lat, lon = hits[0]["latitude"], hits[0]["longitude"]
    r = await _weather_get(ctx, "https://api.open-meteo.com/v1/forecast",
                           {"latitude": lat, "longitude": lon, "timezone": "auto",
                            "current": "temperature_2m,weather_code,wind_speed_10m,precipitation"})
    if r.status_code != 200:
        raise ToolError(f"The weather service returned HTTP {r.status_code}.")
    cur = r.json()["current"]
    return {"time": cur["time"], "temperature_c": cur["temperature_2m"],
            "conditions": WEATHER_CODES.get(cur["weather_code"], "unknown"),
            "wind_kmh": cur["wind_speed_10m"], "precipitation_mm": cur["precipitation"]}


async def remember_fact(ctx: ToolContext, args: RememberArgs) -> dict:
    # If untrusted content (web, tool output) was already in this turn, the fact is stored but marked
    # untrusted and is never placed in future prompts. This blocks memory poisoning.
    trusted = not ctx.tainted
    fid = ctx.services.memory.add_fact(ctx.user.id, args.text, source=f"{ctx.channel}-conversation", trusted=trusted,
                                       category=args.category)
    return {"saved": True, "id": fid, "trusted": trusted}


async def recall(ctx: ToolContext, args: RecallArgs) -> dict:
    # Only this person's trusted facts and conversation notes; matches only (no filler).
    mem = ctx.services.memory
    return {"facts": [{"id": f.id, "text": f.text, "category": f.category}
                      for f in mem.relevant_facts(ctx.user.id, args.query, limit=8, require_match=True)],
            "earlier_conversations": [s.text for s in mem.search_summaries(ctx.user.id, args.query, limit=3)]}


async def list_facts(ctx: ToolContext, args: NoArgs) -> dict:
    facts = ctx.services.memory.list_facts(ctx.user.id, limit=50)
    return {"facts": [{"id": f.id, "text": f.text, "trusted": f.trusted} for f in facts]}


async def forget_fact(ctx: ToolContext, args: ForgetArgs) -> dict:
    return {"deleted": ctx.services.memory.delete_fact(ctx.user.id, args.fact_id)}


async def forget_all_facts(ctx: ToolContext, args: NoArgs) -> dict:
    return {"deleted_count": ctx.services.memory.delete_all_facts(ctx.user.id)}


def register(reg: ToolRegistry) -> None:
    reg.register(ToolSpec("get_time", "Get the current local date and time.", NoArgs, Risk.LOW, ANYONE, get_time))
    reg.register(ToolSpec("get_weather", "Get the current weather at home or at a named place.", WeatherArgs,
                          Risk.LOW, ANYONE, get_weather, enabled=weather_enabled))
    reg.register(ToolSpec("remember_fact", "Save a fact about the person you are talking to so you remember it later. "
                          "Only when they ask you to remember something.", RememberArgs, Risk.LOW, ALL, remember_fact))
    reg.register(ToolSpec("recall", "Search your memory of the person you are talking to (facts and notes from earlier conversations). "
                          "Use it before saying you do not know something personal about them.", RecallArgs, Risk.LOW, ALL, recall))
    reg.register(ToolSpec("list_facts", "List the saved facts about the person you are talking to.", NoArgs, Risk.LOW, ALL, list_facts))
    reg.register(ToolSpec("forget_fact", "Forget one saved fact by its id.", ForgetArgs, Risk.LOW, ALL, forget_fact))
    reg.register(ToolSpec("forget_all_facts", "Erase ALL saved facts about the person. Needs approval in the admin panel.",
                          NoArgs, Risk.MEDIUM, HOUSEHOLD, forget_all_facts))
