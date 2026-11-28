"""Spotify music intelligence through the Policy Gateway, against a mocked Spotify (needs the full app dependencies)."""
import json

import httpx

from eden import music
from eden.agent import ChatAgent
from eden.egress import EgressClient
from eden.llm.router import LLMRouter
from eden.tools import spotify as sp
from tests.conftest import FakeProvider, text

TOOLS = ["spotify_taste", "spotify_search", "spotify_create_playlist", "spotify_queue"]
ARGS = {"spotify_taste": {}, "spotify_search": {"query": "x"}, "spotify_queue": {"query": "x"},
        "spotify_create_playlist": {"name": "n", "tracks": ["Essence by Wizkid"]}}


def track(title, artist, uri=None):
    return {"name": title, "uri": uri or f"spotify:track:{title.replace(' ', '')}", "artists": [{"name": artist}], "album": {"name": "A"}}


CATALOGUE = {"essence": track("Essence", "Wizkid"), "last last": track("Last Last", "Burna Boy")}


class FakeSpotify:
    """Records every request and answers like Spotify. `fail` maps a path to a status code."""

    def __init__(self, fail=None, throttle_first_search=False):
        self.log, self.fail, self.throttle = [], fail or {}, throttle_first_search

    def __call__(self, req: httpx.Request):
        body = json.loads(req.content) if req.content else None
        self.log.append((req.method, req.url.path, dict(req.url.params), body))
        if req.url.path in self.fail:
            return httpx.Response(self.fail[req.url.path], json={"error": {"message": "Insufficient client scope"}})
        if req.url.path == "/v1/search":
            if self.throttle:
                self.throttle = False
                return httpx.Response(429, headers={"retry-after": "0"})
            q = req.url.params["q"].lower()
            hits = [t for k, t in CATALOGUE.items() if k in q]
            return httpx.Response(200, json={"tracks": {"items": hits}})
        if req.url.path.startswith("/v1/me/top/artists"):
            return httpx.Response(200, json={"items": [{"name": "Burna Boy", "genres": ["afrobeats"]}]})
        if req.url.path.startswith("/v1/me/top/tracks"):
            return httpx.Response(200, json={"items": [track("Last Last", "Burna Boy")]})
        if req.url.path == "/v1/me/player/recently-played":
            return httpx.Response(200, json={"items": [{"track": track("Essence", "Wizkid")}]})
        if req.url.path == "/v1/me/tracks":
            return httpx.Response(200, json={"items": []})
        if req.url.path == "/v1/me/playlists" and req.method == "GET":
            return httpx.Response(200, json={"items": [{"name": "Gym"}]})
        if req.url.path == "/v1/me/playlists" and req.method == "POST":
            return httpx.Response(201, json={"id": "PL1", "name": body["name"], "external_urls": {"spotify": "https://open.spotify.com/playlist/PL1"}})
        if req.url.path == "/v1/playlists/PL1/items":
            return httpx.Response(201, json={"snapshot_id": "s"})
        return httpx.Response(204)

    def posted(self, path):
        return [e for e in self.log if e[0] == "POST" and e[1] == path]


def connect(services, owner, fake, scope=music.SCOPES):
    services.http = EgressClient(services.settings.allowed_hosts, transport=httpx.MockTransport(fake))
    services.spotify = sp.SpotifyService(services)
    services.spotify._store(owner.id, {"access_token": "A", "refresh_token": "R", "expires_in": 3600, "scope": scope}, None)


# ------------------------------------------------------------------ roles and tiers
async def test_guests_and_unverified_voices_cannot_use_any_new_music_tool(gateway, guest):
    from eden.users import User
    stranger = User(id=1, name="x!unverified", display_name="Unverified speaker", role="unverified")
    for name in TOOLS:
        assert (await gateway.invoke(guest, name, ARGS[name], channel="text")).status == "denied"
        assert (await gateway.invoke(stranger, name, ARGS[name], channel="voice")).status == "denied"


def test_new_tools_are_low_risk_and_their_output_is_marked_untrusted(registry):
    for name in TOOLS:
        spec = registry.get(name)
        assert spec.risk == 1 and spec.returns_untrusted and spec.roles == frozenset({"owner", "family"})


async def test_bad_arguments_are_refused(gateway, services, owner):
    connect(services, owner, FakeSpotify())
    # Three cases only: the tool allows 3 calls a minute, and the rate limit is checked BEFORE the arguments,
    # so a fourth call would be refused for the wrong reason.
    for args in ({"name": "n", "tracks": []}, {"name": "n", "tracks": ["a by b"] * 31},
                 {"name": "n", "tracks": ["a by b"], "public": True}):
        r = await gateway.invoke(owner, "spotify_create_playlist", args, channel="text")
        assert r.status == "denied" and "Invalid arguments" in r.message


async def test_playlist_creation_is_rate_limited(gateway, services, owner):
    connect(services, owner, FakeSpotify())
    out = [await gateway.invoke(owner, "spotify_create_playlist", ARGS["spotify_create_playlist"], channel="text") for _ in range(4)]
    assert [o.status for o in out] == ["ok", "ok", "ok", "denied"]


# ------------------------------------------------------------------ taste
async def test_taste_snapshot_is_shaped_cached_and_sanitised(gateway, services, owner):
    fake = FakeSpotify()
    connect(services, owner, fake)
    r = await gateway.invoke(owner, "spotify_taste", {}, channel="voice")
    assert r.status == "ok"
    d = r.data
    assert d["top_artists_lately"] == ["Burna Boy"] and d["favourite_genres"] == ["afrobeats"] and d["playlists"] == ["Gym"]
    assert d["recently_played"] == [{"title": "Essence", "artist": "Wizkid"}] and d["unavailable"] == []
    n = len(fake.log)
    again = await gateway.invoke(owner, "spotify_taste", {}, channel="text")
    assert again.data["cached"] is True and len(fake.log) == n          # second call made no Spotify requests


async def test_old_login_without_new_permissions_gets_a_clear_reconnect_message(gateway, services, owner):
    fake = FakeSpotify(fail={"/v1/me/top/artists": 403, "/v1/me/top/tracks": 403, "/v1/me/player/recently-played": 403,
                             "/v1/me/tracks": 403, "/v1/me/playlists": 403})
    connect(services, owner, fake, scope="user-read-playback-state user-modify-playback-state")
    assert services.spotify.needs_reconnect(owner.id) is True
    r = await gateway.invoke(owner, "spotify_taste", {}, channel="text")
    assert "Reconnect" in r.data["error"]


async def test_needs_reconnect_is_false_with_full_scopes_and_true_when_unknown(services, owner):
    connect(services, owner, FakeSpotify())
    assert services.spotify.needs_reconnect(owner.id) is False
    services.spotify._store(owner.id, {"access_token": "A", "refresh_token": "R"}, None)   # an old login recorded no scopes
    assert services.spotify.needs_reconnect(owner.id) is True


async def test_not_connected_gives_a_message_not_a_generic_failure(gateway, services, owner):
    r = await gateway.invoke(owner, "spotify_taste", {}, channel="text")
    assert "not connected" in r.data["error"].lower()


# ------------------------------------------------------------------ search / queue
async def test_search_returns_cleaned_results_with_uris(gateway, services, owner):
    connect(services, owner, FakeSpotify())
    r = await gateway.invoke(owner, "spotify_search", {"query": "essence wizkid"}, channel="text")
    assert r.data["results"][0] == {"name": "Essence", "uri": "spotify:track:Essence", "by": "Wizkid", "album": "A"}


async def test_search_limit_never_exceeds_ten(gateway, services, owner):
    fake = FakeSpotify()
    connect(services, owner, fake)
    await gateway.invoke(owner, "spotify_search", {"query": "x"}, channel="text")
    assert all(int(e[2]["limit"]) <= 10 for e in fake.log if e[1] == "/v1/search")


async def test_queue_adds_the_first_match(gateway, services, owner):
    fake = FakeSpotify()
    connect(services, owner, fake)
    r = await gateway.invoke(owner, "spotify_queue", {"query": "essence"}, channel="text")
    assert r.data == {"queued": "Essence", "by": "Wizkid"}
    assert fake.posted("/v1/me/player/queue")[0][2]["uri"] == "spotify:track:Essence"


# ------------------------------------------------------------------ playlists
async def test_playlist_is_private_verified_and_reports_missing_songs(gateway, services, owner):
    fake = FakeSpotify()
    connect(services, owner, fake)
    args = {"name": "Late night", "tracks": ["Essence by Wizkid", "Last Last by Burna Boy", "Made Up Song by Nobody Real", "Essence by Wizkid"]}
    r = await gateway.invoke(owner, "spotify_create_playlist", args, channel="voice")
    assert r.status == "ok" and r.data["created"] == "Late night" and r.data["private"] is True
    assert [t["title"] for t in r.data["added"]] == ["Essence", "Last Last"]            # duplicate dropped
    assert r.data["not_found"] == ["Made Up Song by Nobody Real"]
    create = fake.posted("/v1/me/playlists")[0]
    assert create[3]["public"] is False
    assert fake.posted("/v1/playlists/PL1/items")[0][3] == {"uris": ["spotify:track:Essence", "spotify:track:LastLast"]}
    assert "/v1/users" not in " ".join(e[1] for e in fake.log)                          # the removed endpoint is never used


async def test_nothing_is_created_when_no_song_can_be_found(gateway, services, owner):
    fake = FakeSpotify()
    connect(services, owner, fake)
    r = await gateway.invoke(owner, "spotify_create_playlist", {"name": "n", "tracks": ["Fake One by Nobody"]}, channel="text")
    assert "no playlist was made" in r.data["error"] and r.data["not_found"] == ["Fake One by Nobody"]
    assert fake.posted("/v1/me/playlists") == []                                        # the account was not touched


async def test_a_song_with_the_wrong_artist_is_not_added(gateway, services, owner):
    fake = FakeSpotify()
    connect(services, owner, fake)
    r = await gateway.invoke(owner, "spotify_create_playlist", {"name": "n", "tracks": ["Essence by Somebody Else"]}, channel="text")
    assert "error" in r.data and fake.posted("/v1/me/playlists") == []


async def test_rate_limited_search_is_retried_once(gateway, services, owner, monkeypatch):
    async def instant(_):
        return None
    monkeypatch.setattr(sp.asyncio, "sleep", instant)
    fake = FakeSpotify(throttle_first_search=True)
    connect(services, owner, fake)
    r = await gateway.invoke(owner, "spotify_search", {"query": "essence"}, channel="text")
    assert r.data["results"][0]["name"] == "Essence" and sum(1 for e in fake.log if e[1] == "/v1/search") == 2


# ------------------------------------------------------------------ prompt
async def test_music_rules_are_in_the_prompt_only_for_connected_household_members(services, registry, gateway, owner, guest):
    connect(services, owner, FakeSpotify())
    g = FakeProvider("gemini", [text("gemini", "hi"), text("gemini", "hi")])
    agent = ChatAgent(services, registry, gateway, LLMRouter([g]))
    await agent.handle(owner, "hello")
    await agent.handle(guest, "hello")
    assert "MUSIC (their Spotify is connected)" in g.calls[0]["system"] and "spotify_taste" in g.calls[0]["system"]
    assert "MUSIC (their Spotify" not in g.calls[1]["system"]
