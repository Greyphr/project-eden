"""The panel's Spotify endpoints (player, recent, search, art, controls, play, seek) against a mocked Spotify."""
import dataclasses
import itertools
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from eden import music
from eden.api import create_app
from eden.config import ALLOWED_HOSTS
from tests.conftest import PASS, FakeProvider

ORIGIN = "http://127.0.0.1:8080"
HASH = "ab67616d0000b273" + "0123456789abcdef0123456789abcdef"[:24]   # 16 + 24 = 40 hex chars
MOSAIC = ("ab67616d00001e02" + "0" * 24) * 4   # Spotify mosaics concatenate 40-hex cover ids
URI = "spotify:track:" + "A" * 22
ALBUM = "spotify:album:" + "M" * 22
PID = "P" * 22


def spotify_track(title="Essence", artist="Wizkid", uri=URI):
    return {"name": title, "uri": uri, "duration_ms": 200000, "artists": [{"name": artist}],
            "album": {"name": "Made in Lagos", "images": [
                {"url": f"https://i.scdn.co/image/{HASH}", "width": 300, "height": 300},
                {"url": "https://evil.example/x.png", "width": 300, "height": 300}]}}


class FakeSpotify:
    def __init__(self, idle=False, art_type="image/jpeg"):
        self.log, self.idle, self.art_type = [], idle, art_type

    def __call__(self, req: httpx.Request):
        try:
            body = json.loads(req.content) if req.content else None
        except ValueError:
            body = req.content.decode("utf-8", "replace")
        self.log.append((req.method, req.url.host, req.url.path, dict(req.url.params), body))
        if req.url.host == "accounts.spotify.com" and req.url.path == "/api/token":
            return httpx.Response(200, json={"access_token": "A", "refresh_token": "R", "expires_in": 3600, "scope": music.SCOPES})
        if req.url.host in {"i.scdn.co", "mosaic.scdn.co", "image-cdn-ak.spotifycdn.com", "image-cdn-fa.spotifycdn.com"}:
            # Use content instead of stream to avoid AsyncByteStream issues with TestClient
            return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": self.art_type})
        if req.url.path == "/v1/me/player" and req.method == "GET":
            if self.idle:
                return httpx.Response(204)
            return httpx.Response(200, json={"is_playing": True, "progress_ms": 42000, "shuffle_state": False,
                                             "device": {"name": "Ada's laptop", "volume_percent": 65},
                                             "item": spotify_track()})
        if req.url.path == "/v1/me/player/recently-played":
            return httpx.Response(200, json={"items": [{"track": spotify_track()}, {"track": spotify_track()},
                                                      {"track": spotify_track("Last Last", "Burna Boy", "spotify:track:" + "B" * 22)}]})
        if req.url.path == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [
                {"id": "P" * 22, "name": "Gym <b>", "uri": "spotify:playlist:" + "P" * 22, "tracks": {"total": 13}, "owner": {"display_name": "Ada"},
                 "images": [{"url": f"https://i.scdn.co/image/{HASH}", "width": 640}]},
                {"id": "Q" * 22, "name": "Mosaic", "uri": "spotify:playlist:" + "Q" * 22, "items": {"total": 4},
                 "images": [{"url": f"https://mosaic.scdn.co/300/{MOSAIC}", "width": 300}]},
                {"id": "R" * 22, "name": "Foreign", "uri": "spotify:playlist:" + "R" * 22,
                 "images": [{"url": "https://evil.example/x.png", "width": 300}]},
                None, {"name": "bad uri", "uri": "https://evil.example"}]})
        if req.url.path == "/v1/playlists/" + "P" * 22 + "/items":
            return httpx.Response(200, json={"items": [
                {"item": spotify_track()},
                {"item": spotify_track()},                                      # duplicate uri
                {"item": spotify_track("Last Last", "Burna Boy", "spotify:track:" + "B" * 22)},
                {"item": {"name": "No uri"}},
                {"item": None},
                {"track": spotify_track("Legacy", "Old API", "spotify:track:" + "C" * 22)},
                {"item": {**spotify_track("Local file", "Someone", "spotify:local:" + "L" * 22), "is_local": True}},
            ]})
        if req.url.path == "/v1/me/top/tracks":
            return httpx.Response(200, json={"items": [spotify_track(), {"name": "No uri"}]})
        if req.url.path == "/v1/search":
            return httpx.Response(200, json={"tracks": {"items": [spotify_track(), {"name": "No uri"}]}})
        if req.url.path.startswith("/v1/tracks/"):
            return httpx.Response(200, json={"name": "Essence", "uri": URI,
                                             "album": {"name": "Made in Lagos", "uri": ALBUM}})
        return httpx.Response(204)

    def calls(self, method, path):
        return [e for e in self.log if e[0] == method and e[2] == path]


class RefusingSpotify(FakeSpotify):
    def __init__(self, body, seek_status=204):
        super().__init__()
        self.body, self.seek_status = body, seek_status

    def __call__(self, req: httpx.Request):
        if req.url.path == "/v1/me/player/previous":
            self.log.append((req.method, req.url.host, req.url.path, dict(req.url.params), None))
            return httpx.Response(403, json=self.body)
        if req.url.path == "/v1/me/player/seek":
            self.log.append((req.method, req.url.host, req.url.path, dict(req.url.params), None))
            return httpx.Response(self.seek_status)
        return super().__call__(req)


class NoAlbumSpotify(FakeSpotify):
    """A track lookup that fails: a single song must still play as a one-track context."""

    def __call__(self, req: httpx.Request):
        if req.url.path.startswith("/v1/tracks/"):
            return httpx.Response(404, json={"error": {"status": 404}})
        return super().__call__(req)


@pytest.fixture
def panel(settings, tmp_path):
    counter = itertools.count()

    def make(fake=None, connect=True, client_id=""):
        fake = fake or FakeSpotify()
        own = dataclasses.replace(settings, data_dir=tmp_path / f"app{next(counter)}",
                                  spotify_client_id=client_id or settings.spotify_client_id)   # each app gets its own database
        app = create_app(own, providers=[FakeProvider("gemini", [])], transport=httpx.MockTransport(fake))
        s = app.state.services
        ada = s.users.create_user("ada", "Ada", "owner", PASS)
        s.users.create_user("gue", "Guest", "guest", PASS)
        if connect:
            s.spotify._store(ada.id, {"access_token": "A", "refresh_token": "R", "expires_in": 3600, "scope": music.SCOPES}, None)
        return TestClient(app, base_url=ORIGIN), s, fake
    return make


def login(client, name="ada"):
    r = client.post("/api/login", json={"name": name, "passphrase": PASS})
    assert r.status_code == 200
    return {"x-csrf-token": r.json()["csrf"]}


def test_login_returns_to_the_origin_the_panel_was_opened_at(panel):
    c, _, _ = panel(connect=False, client_id="cid")
    h = login(c)
    r = c.post("/api/spotify/login", headers={**h, "origin": ORIGIN})
    assert r.status_code == 200
    query = parse_qs(urlsplit(r.json()["url"]).query)
    assert query["redirect_uri"] == [ORIGIN + "/api/spotify/callback"]
    assert "tail" not in r.json()["url"]

    state = query["state"][0]
    cb = c.get("/api/spotify/callback", params={"code": "thecode", "state": state}, follow_redirects=False)
    assert cb.status_code == 303 and cb.headers["location"] == ORIGIN + "/?spotify=connected"
    assert c.get("/api/me").json()["spotify"]["connected"] is True


def test_player_shows_the_song_with_art_as_an_id_never_a_url(panel):
    c, _, _ = panel(); login(c)
    d = c.get("/api/spotify/player").json()
    assert d["connected"] and d["is_playing"] and d["volume"] == 65 and d["device"] == "Ada's laptop"
    assert d["progress_ms"] == 42000
    p = d["playing"]
    assert (p["title"], p["artist"], p["album"], p["duration_ms"], p["uri"]) == ("Essence", "Wizkid", "Made in Lagos", 200000, URI)
    assert p["art"] == HASH and "http" not in json.dumps(d)


def test_player_when_nothing_is_active_or_spotify_is_not_connected(panel):
    c, _, _ = panel(FakeSpotify(idle=True)); login(c)
    d = c.get("/api/spotify/player").json()
    assert d["connected"] and d["playing"] is None and d["is_playing"] is False
    c2, _, _ = panel(connect=False); login(c2)
    assert c2.get("/api/spotify/player").json() == {"connected": False}


def test_everything_needs_a_login_and_guests_are_refused(panel):
    c, _, _ = panel()
    for path in ("player", "recent", "search?q=x", "art/" + HASH, "playlist/" + PID + "/tracks"):
        assert c.get("/api/spotify/" + path).status_code == 401
    assert c.post("/api/spotify/control", json={"action": "pause"}).status_code == 401
    h = login(c, "gue")
    for path in ("player", "recent", "search?q=x", "art/" + HASH, "playlist/" + PID + "/tracks"):
        assert c.get("/api/spotify/" + path).status_code == 403
    assert c.post("/api/spotify/control", json={"action": "pause"}, headers=h).status_code == 403
    assert c.post("/api/spotify/play", json={"uri": URI}, headers=h).status_code == 403
    assert c.post("/api/spotify/seek", json={"position_ms": 1}, headers=h).status_code == 403


def test_changing_playback_needs_the_csrf_token(panel):
    c, _, fake = panel(); login(c)
    assert c.post("/api/spotify/control", json={"action": "pause"}).status_code == 403
    assert c.post("/api/spotify/play", json={"uri": URI}).status_code == 403
    assert c.post("/api/spotify/seek", json={"position_ms": 5}).status_code == 403
    assert not [e for e in fake.log if e[0] in {"PUT", "POST"}]


@pytest.mark.parametrize("action,method,path", [("pause", "PUT", "/v1/me/player/pause"), ("resume", "PUT", "/v1/me/player/play"),
                                                ("next", "POST", "/v1/me/player/next"), ("previous", "POST", "/v1/me/player/previous")])
def test_controls_go_through_the_gateway_and_reach_spotify(panel, action, method, path):
    c, s, fake = panel(); h = login(c)
    assert c.post("/api/spotify/control", json={"action": action}, headers=h).json() == {"ok": True}
    assert len(fake.calls(method, path)) == 1
    assert any(e["action"].startswith("tool.") for e in s.audit.tail(20))   # the gateway audited it


def test_previous_restriction_restarts_the_current_track(panel):
    fake = RefusingSpotify({"error": {"status": 403, "message": "Player command failed: Restriction violated",
                                      "reason": "UNKNOWN"}})
    c, _, _ = panel(fake); h = login(c)
    assert c.post("/api/spotify/control", json={"action": "previous"}, headers=h).json() == {"ok": True}
    assert fake.calls("PUT", "/v1/me/player/seek")[0][3] == {"position_ms": "0"}


def test_previous_restriction_that_cannot_seek_does_not_claim_premium(panel):
    fake = RefusingSpotify({"error": {"status": 403, "message": "Player command failed: Restriction violated",
                                      "reason": "UNKNOWN"}}, seek_status=403)
    c, _, _ = panel(fake); h = login(c)
    d = c.post("/api/spotify/control", json={"action": "previous"}, headers=h).json()
    assert "Spotify will not do that right now" in d["error"]
    assert "Premium" not in d["error"]


def test_previous_reports_premium_only_when_spotify_says_so(panel):
    fake = RefusingSpotify({"error": {"status": 403, "message": "Player command failed: Premium required"}})
    c, _, _ = panel(fake); h = login(c)
    d = c.post("/api/spotify/control", json={"action": "previous"}, headers=h).json()
    assert "Premium" in d["error"]


def test_volume_needs_a_percent_in_range(panel):
    c, _, fake = panel(); h = login(c)
    assert c.post("/api/spotify/control", json={"action": "volume"}, headers=h).status_code == 422
    assert c.post("/api/spotify/control", json={"action": "volume", "percent": 101}, headers=h).status_code == 422
    assert c.post("/api/spotify/control", json={"action": "volume", "percent": 30}, headers=h).json() == {"ok": True}
    assert fake.calls("PUT", "/v1/me/player/volume")[0][3] == {"volume_percent": "30"}


def test_repeat_needs_a_valid_state_and_reaches_spotify(panel):
    c, _, fake = panel(); h = login(c)
    assert c.post("/api/spotify/control", json={"action": "repeat"}, headers=h).status_code == 422
    assert c.post("/api/spotify/control", json={"action": "repeat", "state": "forever"}, headers=h).status_code == 422
    for state in ("context", "track", "off"):
        assert c.post("/api/spotify/control", json={"action": "repeat", "state": state}, headers=h).json() == {"ok": True}
    assert [call[3]["state"] for call in fake.calls("PUT", "/v1/me/player/repeat")] == ["context", "track", "off"]


def test_player_reports_the_repeat_mode(panel):
    from eden import music
    assert music.shape_player({"repeat_state": "track"})["repeat"] == "track"
    assert music.shape_player({"repeat_state": "bogus"})["repeat"] == "off"
    assert music.shape_player({})["repeat"] == "off"


def test_play_and_queue_an_exact_song_only_accept_a_real_track_uri(panel):
    c, s, fake = panel(); h = login(c)
    for bad in ("spotify:album:" + "A" * 22, "spotify:track:short", "https://evil.example", URI + "x"):
        assert c.post("/api/spotify/play", json={"uri": bad}, headers=h).status_code == 422
    assert c.post("/api/spotify/play", json={"uri": URI}, headers=h).json() == {"ok": True}
    assert fake.calls("PUT", "/v1/me/player/play")[0][4] == {"context_uri": ALBUM, "offset": {"uri": URI}}
    assert c.post("/api/spotify/play", json={"uri": URI, "queue": True}, headers=h).json() == {"ok": True}
    assert fake.calls("POST", "/v1/me/player/queue")[0][3] == {"uri": URI}
    assert {"spotify.played", "spotify.queued"} <= {e["action"] for e in s.audit.tail(20)}


def test_a_single_song_falls_back_to_a_one_track_context_when_its_album_is_unknown(panel):
    c, _, fake = panel(NoAlbumSpotify()); h = login(c)
    assert c.post("/api/spotify/play", json={"uri": URI}, headers=h).json() == {"ok": True}
    assert fake.calls("PUT", "/v1/me/player/play")[0][4] == {"uris": [URI]}


def test_seek_is_bounded(panel):
    c, _, fake = panel(); h = login(c)
    assert c.post("/api/spotify/seek", json={"position_ms": -1}, headers=h).status_code == 422
    assert c.post("/api/spotify/seek", json={"position_ms": 90000}, headers=h).json() == {"ok": True}
    assert fake.calls("PUT", "/v1/me/player/seek")[0][3] == {"position_ms": "90000"}


def test_recent_is_deduplicated_and_search_drops_items_without_a_uri(panel):
    c, _, _ = panel(); login(c)
    assert [t["title"] for t in c.get("/api/spotify/recent").json()["tracks"]] == ["Essence", "Last Last"]
    assert [t["title"] for t in c.get("/api/spotify/search", params={"q": "wizkid"}).json()["tracks"]] == ["Essence"]
    assert c.get("/api/spotify/search", params={"q": "  "}).json() == {"tracks": []}


def test_art_is_served_from_our_origin_for_valid_spotify_ids_only(panel):
    c, _, fake = panel(); login(c)
    assert "mosaic.scdn.co" in ALLOWED_HOSTS   # the proxy may reach this extra Spotify host, and no other

    r = c.get("/api/spotify/art/" + HASH)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.headers["x-content-type-options"] == "nosniff"
    assert [e[1:3] for e in fake.log if e[1] == "i.scdn.co"] == [("i.scdn.co", "/image/" + HASH)]
    assert c.get("/api/spotify/art/" + HASH, params={"v": "1"}).status_code == 200   # panel cache-bust query

    mosaic = c.get("/api/spotify/art/m300:" + MOSAIC)
    assert mosaic.status_code == 200 and mosaic.headers["content-type"] == "image/jpeg"
    assert [e[1:3] for e in fake.log if e[1] == "mosaic.scdn.co"] == [("mosaic.scdn.co", "/300/" + MOSAIC)]
    assert c.get("/api/spotify/art/m300:" + MOSAIC, params={"v": "2"}).status_code == 200

    for bad in ("../../etc/passwd", "zz" * 20, HASH + "0", HASH.upper(),
                "m300:zz", "m999:" + MOSAIC, "m300:" + "a" * 39, "m300:" + MOSAIC + "/etc"):
        assert c.get("/api/spotify/art/" + bad).status_code == 404, bad
    c2, _, _ = panel(FakeSpotify(art_type="text/html")); login(c2)
    assert c2.get("/api/spotify/art/" + HASH).status_code == 404
    assert c2.get("/api/spotify/art/m300:" + MOSAIC).status_code == 404


def test_art_id_prefers_the_closest_size_and_rejects_other_hosts():
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    images = [{"url": f"https://i.scdn.co/image/{a}", "width": 640}, {"url": f"https://i.scdn.co/image/{b}", "width": 300},
              {"url": f"https://i.scdn.co/image/{c}", "width": 64}]
    assert music.art_id(images) == b
    assert music.art_id([{"url": f"https://evil.example/image/{a}", "width": 300}, {"url": f"http://i.scdn.co/image/{a}"}]) is None
    assert music.art_id("nope") is None and music.art_id([{"url": "https://i.scdn.co/image/short"}]) is None

    mosaics = [{"url": f"https://mosaic.scdn.co/640/{MOSAIC}", "width": 640},
               {"url": f"https://mosaic.scdn.co/300/{MOSAIC}", "width": 300}]
    assert music.art_id(mosaics) == "m300:" + MOSAIC
    assert music.art_id([{"url": f"https://mosaic.scdn.co/300/{a}", "width": 300}]) == "m300:" + a
    for bad in (f"https://mosaic.scdn.co/999/{MOSAIC}", f"https://mosaic.scdn.co/300/{'z' * 40}",
                f"https://mosaic.scdn.co/300/{'a' * 39}", f"http://mosaic.scdn.co/300/{MOSAIC}",
                f"https://mosaic.example/300/{MOSAIC}"):
        assert music.art_id([{"url": bad, "width": 300}]) is None


def test_outside_text_is_cleaned_before_it_reaches_the_panel():
    v = music.shape_track_view({"name": "Hi\x00\n<script>", "uri": "spotify:track:" + "A" * 22, "artists": [{"name": "X" * 500}]})
    assert "\x00" not in v["title"] and "\n" not in v["title"] and len(v["artist"]) <= 60


def test_playlists_are_shaped_and_only_spotify_cover_art_survives(panel):
    c, _, _ = panel(); login(c)
    d = c.get("/api/spotify/playlists").json()["playlists"]
    assert [p["name"] for p in d] == ["Gym <b>", "Mosaic", "Foreign"]          # null and bad-URI entries dropped
    assert d[0]["id"] == PID and d[1]["id"] == "Q" * 22                         # playlist ids are needed to open the songs
    assert d[0]["tracks"] == 13 and d[0]["owner"] == "Ada" and d[0]["art"] == HASH
    assert d[1]["tracks"] == 4 and d[1]["art"] == "m300:" + MOSAIC             # mosaic covers now show up too
    assert d[2]["art"] is None                                                 # a foreign image host is still refused


def test_playlist_tracks_are_clean_deduplicated_and_only_for_a_real_id(panel):
    c, _, fake = panel(); login(c)
    d = c.get(f"/api/spotify/playlist/{PID}/tracks").json()
    assert [t["title"] for t in d["tracks"]] == ["Essence", "Last Last", "Legacy"]
    assert d["tracks"][0]["uri"] == URI and d["tracks"][0]["art"] == HASH
    call = fake.calls("GET", f"/v1/playlists/{PID}/items")[0]
    assert call[3]["limit"] == "50" and "items(item(" in call[3]["fields"]
    for bad in ("short", "P" * 21, "P" * 23, "P" * 21 + "/x", "../" + PID):
        assert c.get("/api/spotify/playlist/" + bad + "/tracks").status_code == 404, bad
    assert fake.calls("GET", "/v1/playlists/short/items") == []


def test_top_tracks_follow_the_chosen_range_and_reject_anything_else(panel):
    c, _, fake = panel(); login(c)
    assert [t["title"] for t in c.get("/api/spotify/top").json()["tracks"]] == ["Essence"]
    assert c.get("/api/spotify/top", params={"range": "short"}).status_code == 200
    assert [e[3]["time_range"] for e in fake.calls("GET", "/v1/me/top/tracks")] == ["medium_term", "short_term"]
    assert c.get("/api/spotify/top", params={"range": "forever"}).status_code == 422


def test_playlists_and_top_are_for_the_household_only(panel):
    c, _, _ = panel(); h = login(c, "gue")
    assert c.get("/api/spotify/playlists").status_code == 403 and c.get("/api/spotify/top").status_code == 403


def test_play_accepts_exactly_one_target(panel):
    c, s, fake = panel(); h = login(c)
    ctx = "spotify:playlist:" + "P" * 22
    assert c.post("/api/spotify/play", json={"context": ctx}, headers=h).json() == {"ok": True}
    assert fake.calls("PUT", "/v1/me/player/play")[-1][4] == {"context_uri": ctx}
    assert c.post("/api/spotify/play", json={"uris": [URI, "spotify:track:" + "B" * 22]}, headers=h).json() == {"ok": True}
    assert fake.calls("PUT", "/v1/me/player/play")[-1][4] == {"uris": [URI, "spotify:track:" + "B" * 22]}
    for bad in ({}, {"uri": URI, "context": ctx}, {"uris": []}, {"uris": [URI] * 31}, {"uris": ["spotify:album:" + "A" * 22]},
                {"context": "spotify:track:" + "A" * 22}, {"context": ctx, "queue": True}, {"uris": [URI], "queue": True}):
        assert c.post("/api/spotify/play", json=bad, headers=h).status_code == 422, bad
    assert {"spotify.played"} <= {e["action"] for e in s.audit.tail(20)}


def test_shape_playlist_cleans_names_and_rejects_non_playlist_uris():
    assert music.shape_playlist({"name": "x", "uri": "spotify:track:" + "A" * 22}) is None
    assert music.shape_playlist("nope") is None
    p = music.shape_playlist({"name": "Hi\x00\n" + "y" * 200, "uri": "spotify:playlist:" + "P" * 22})
    assert "\x00" not in p["name"] and len(p["name"]) <= 80 and p["tracks"] is None and p["id"] is None
    assert music.shape_playlist({"id": PID, "name": "Gym", "uri": "spotify:playlist:" + PID})["id"] == PID
    assert music.shape_playlist({"id": "bad id", "name": "Gym", "uri": "spotify:playlist:" + PID})["id"] is None


def test_the_panel_gets_a_token_for_its_web_playback_sdk(panel):
    c, _, _ = panel(); h = login(c)
    assert c.get("/api/spotify/sdk-token", headers=h).json() == {"access_token": "A"}


def test_sdk_token_asks_for_reconnect_when_streaming_permission_is_missing(panel):
    c, s, _ = panel(); h = login(c)
    uid = c.get("/api/me").json()["user"]["id"]
    s.spotify._store(uid, {"access_token": "A", "refresh_token": "R", "expires_in": 3600,
                           "scope": "user-read-playback-state"}, None)
    r = c.get("/api/spotify/sdk-token", headers=h)
    assert r.status_code == 409 and "Reconnect" in r.json()["detail"]


def test_the_panel_registers_its_device_and_play_targets_it(panel):
    c, _, fake = panel(); h = login(c)
    assert c.post("/api/spotify/device", json={"device_id": "PANEL1"}, headers=h).json() == {"ok": True}
    assert c.post("/api/spotify/play", json={"uri": URI}, headers=h).json() == {"ok": True}
    assert fake.calls("PUT", "/v1/me/player/play")[0][3]["device_id"] == "PANEL1"


def test_a_device_id_must_look_like_an_sdk_id(panel):
    c, _, _ = panel(); h = login(c)
    for bad in ("short!", "a" * 65, "with space"):
        assert c.post("/api/spotify/device", json={"device_id": bad}, headers=h).status_code == 422, bad
    assert c.post("/api/spotify/device", json={"device_id": ""}, headers=h).json() == {"ok": True}
