"""The full screen player's video lookup, and the panel changes that go with it."""
import dataclasses
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from eden.api import create_app

from .conftest import PASS, FakeProvider

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8080"
KEY = "yt-secret-key"


@pytest.fixture
def panel(settings, tmp_path):
    def make(handler, key=KEY, name="ada"):
        own = dataclasses.replace(settings, data_dir=tmp_path / "yt", youtube_api_key=key)
        app = create_app(own, providers=[FakeProvider("gemini", [])], transport=httpx.MockTransport(handler))
        users = app.state.services.users
        users.create_user("ada", "Ada", "owner", PASS)
        users.create_user("gue", "Guest", "guest", PASS)
        client = TestClient(app, base_url=ORIGIN)
        assert client.post("/api/login", json={"name": name, "passphrase": PASS}).status_code == 200
        return client
    return make


def found(video="dQw4w9WgXcQ"):
    return httpx.Response(200, json={"items": [{"id": {"videoId": video}}]})


def test_a_song_resolves_to_a_video_id_once_and_the_key_stays_in_a_header(panel):
    seen = []
    c = panel(lambda req: seen.append(req) or found())
    for _ in range(2):
        r = c.get("/api/youtube/video", params={"title": "Essence", "artist": "Wizkid"})
        assert r.json() == {"configured": True, "video": "dQw4w9WgXcQ"}
        assert KEY not in r.text
    assert len(seen) == 1                                   # the second answer came from the cache
    assert seen[0].url.host == "www.googleapis.com" and KEY not in str(seen[0].url)
    assert seen[0].headers["x-goog-api-key"] == KEY
    assert seen[0].url.params["videoEmbeddable"] == "true"


def test_without_a_key_nothing_leaves_the_server(panel):
    seen = []
    c = panel(lambda req: seen.append(req) or found(), key="")
    assert c.get("/api/youtube/video?title=Essence").json() == {"configured": False, "video": None}
    assert not seen


def test_guests_are_refused(panel):
    assert panel(lambda req: found(), name="gue").get("/api/youtube/video?title=x").status_code == 403


@pytest.mark.parametrize("bad", ["../evil", "short", "abc def ghij", None])
def test_only_real_video_ids_are_passed_on(panel, bad):
    assert panel(lambda req: found(bad)).get("/api/youtube/video?title=x").json()["video"] is None


def test_a_refused_search_gives_a_safe_message_and_is_not_cached(panel):
    replies = [httpx.Response(403, json={"error": KEY}), found()]
    c = panel(lambda req: replies.pop(0))
    first = c.get("/api/youtube/video?title=x")
    assert "quota" in first.json()["error"] and KEY not in first.text
    assert c.get("/api/youtube/video?title=x").json()["video"] == "dQw4w9WgXcQ"


def test_full_screen_video_keeps_a_saved_offset_so_picture_matches_the_song():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    assert 'id="npf-sync"' in html and 'data-yt="back"' in html and 'data-yt="fwd"' in html
    assert 'id="npf-offset"' in html
    assert "function videoOffset(key)" in js and "pref.set('yt.sync.' + encodeURIComponent(full.key)" in js
    assert "start: String(targetVideoSeconds())" in js
    assert "Math.abs(targetVideoMs() - expected) > 4000" in js
    assert "nudgeVideo(b.dataset.yt === 'back' ? -10000 : 10000)" in js


def test_panel_has_back_previous_and_full_screen_and_no_equaliser_bars():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
    hero = html[html.index('class="sp-hero"'):html.index('id="sp-playlists-row"')]
    assert 'data-sp="prev"' in hero and 'id="np-expand"' in hero
    assert 'id="npfull"' in html and 'id="npf-back"' in html
    assert "b.dataset.sp === 'prev' ? 'previous' : b.dataset.sp" in js      # the server rejects "prev"
    assert 'class="viz"' not in html and ".viz" not in css and ".viz" not in js
    caddy = (ROOT / "admin" / "Caddyfile").read_text(encoding="utf-8")
    assert "frame-src https://www.youtube-nocookie.com;" in caddy and "script-src 'self';" in caddy
