"""Untrusted content must not be able to change state in the same turn."""
from eden.tools import anime, builtin, code, manga, spotify
from eden.tools.base import ToolRegistry

MUTATING = {
    "add_reminder", "complete_reminder", "forget_fact", "forget_all_facts",
    "spotify_play", "spotify_pause", "spotify_resume", "spotify_next", "spotify_previous",
    "spotify_volume", "spotify_repeat", "spotify_create_playlist", "spotify_queue",
    "anime_track", "anime_play", "manga_bookmark", "code_run", "code_cancel",
}
READ_ONLY = {
    "get_time", "get_weather", "recall", "list_facts", "list_reminders",
    "spotify_now_playing", "spotify_taste", "spotify_search",
    "anime_watching", "anime_latest", "manga_bookmarks", "manga_latest",
    "code_status", "code_jobs", "code_job",
}


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    for module in (builtin, spotify, anime, manga, code):
        module.register(registry)
    return registry


def test_state_changing_tools_are_flagged():
    registry = _registry()
    for name in MUTATING:
        spec = registry.get(name)
        assert spec is not None and spec.mutates_state, name
    for name in READ_ONLY:
        spec = registry.get(name)
        assert spec is not None and not spec.mutates_state, name


async def test_tainted_turn_denies_mutations_without_side_effects(gateway, owner, services):
    added = await gateway.invoke(owner, "add_reminder", {"text": "poisoned reminder"},
                                 channel="text", tainted=True)
    assert added.status == "denied" and "untrusted" in added.message
    assert services.todos.list(owner.id) == []

    fact_id = services.memory.add_fact(owner.id, "keep this", "test", True)
    forgotten = await gateway.invoke(owner, "forget_fact", {"fact_id": fact_id},
                                     channel="text", tainted=True)
    assert forgotten.status == "denied"
    assert len(services.memory.list_facts(owner.id)) == 1

    spotify = await gateway.invoke(owner, "spotify_pause", {}, channel="text", tainted=True)
    assert spotify.status == "denied"

    allowed = await gateway.invoke(owner, "get_time", {}, channel="text", tainted=True)
    assert allowed.status == "ok"

    reasons = [e["detail"].get("reason") for e in services.audit.tail()
               if e["action"] == "tool.denied"]
    assert reasons.count("tainted_state_change") == 3
