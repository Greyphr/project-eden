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
    assert 'id="npf-sync"' in html and 'id="npf-offset"' in html
    for step in ("back10", "back1", "fwd1", "fwd10"):
        assert f'data-yt="{step}"' in html
    assert "function videoOffset(key)" in js and "pref.set('yt.sync.' + encodeURIComponent(full.key)" in js
    assert "start: String(targetVideoSeconds())" in js
    assert "const step = { back10: -10000, back1: -1000, fwd1: 1000, fwd10: 10000 }" in js


def test_full_screen_video_corrects_drift_from_the_players_own_clock():
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    assert "event: 'listening', id: 1, channel: 'widget'" in js       # ask the embed to broadcast its time
    assert "e.origin !== YT_ORIGIN && e.origin !== 'https://www.youtube.com'" in js
    assert "e.source !== full.frame.contentWindow" in js             # ignore messages from anything else
    assert "d.event === 'infoDelivery'" in js and "info.currentTime" in js
    assert "targetVideoMsAt(full.videoAt) - full.videoMs" in js      # compare both clocks at the same instant
    assert "YT_DRIFT_MS = 800" in js
    assert "if (full.playing !== sp.isPlaying) { ytCommand(sp.isPlaying ? 'playVideo' : 'pauseVideo'); markVideo(); }" in js
    assert "syncVideo();" in js                                      # tickProgress also drives corrections


def test_full_screen_player_can_save_per_song_video_skip_points():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    assert 'id="npf-cues-toggle"' in html and 'id="npf-cue-editor"' in html
    assert 'id="cue-at"' in html and 'id="cue-to"' in html and 'id="cue-add"' in html
    assert 'id="cue-list"' in html
    assert "function cuePoints(key)" in js and "pref.get('yt.cues.' + encodeURIComponent(key))" in js
    assert "function saveCues(key, cues)" in js and "function cueShiftAt(posMs)" in js
    assert "if (shift !== full.cueShift) { full.cueShift = shift; ytCommand('seekTo', [targetVideoSeconds(), true]); markVideo(); }" in js
    assert "full.cues.splice(i, 1); saveCues(full.key, full.cues)" in js
    assert "$('cue-add').addEventListener('click', addCue);" in js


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
    assert "frame-src https://www.youtube-nocookie.com" in caddy and "script-src 'self' https://sdk.scdn.co;" in caddy


def searched(*videos):
    return httpx.Response(200, json={"items": [
        {"id": {"videoId": video}, "snippet": {"title": "Title\n" + video, "channelTitle": "Channel",
                                                "description": " Description "}}
        for video in videos]})


def test_media_search_returns_safe_plain_fields_and_remembers_the_answer(panel):
    seen = []
    c = panel(lambda req: seen.append(req) or searched("dQw4w9WgXcQ", "short"))
    first = c.get("/api/youtube/search", params={"q": "lofi"})
    assert first.json() == {"configured": True, "results": [
        {"video": "dQw4w9WgXcQ", "title": "Title dQw4w9WgXcQ", "channel": "Channel", "description": "Description"}]}
    assert KEY not in first.text
    assert c.get("/api/youtube/search?q=lofi").json() == first.json()
    assert len(seen) == 1
    assert seen[0].url.host == "www.googleapis.com" and KEY not in str(seen[0].url)
    assert seen[0].headers["x-goog-api-key"] == KEY
    assert seen[0].url.params["videoEmbeddable"] == "true" and seen[0].url.params["maxResults"] == "12"


def test_media_search_without_a_key_does_not_leave_the_server(panel):
    seen = []
    c = panel(lambda req: seen.append(req) or searched("dQw4w9WgXcQ"), key="")
    assert c.get("/api/youtube/search?q=lofi").json() == {"configured": False, "results": []}
    assert not seen
    assert c.get("/api/me").json()["youtube_enabled"] is False


def test_media_search_is_for_the_household_only(panel):
    c = panel(lambda req: searched("dQw4w9WgXcQ"), name="gue")
    assert c.get("/api/youtube/search?q=lofi").status_code == 403


def test_media_tab_has_search_inline_player_and_household_gate():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
    assert 'data-media="youtube" id="youtube-tab-top"' in html
    assert 'id="tab-youtube"' in html and 'id="yt-form"' in html and 'id="yt-player"' in html
    assert "const MEDIA_VIEWS = ['spotify', 'youtube', 'anime', 'manga'];" in js
    assert "TAB_PARENT = { spotify: 'media', youtube: 'media'" in js
    assert "function searchYouTube(query)" in js and "function playYouTube(item)" in js
    assert "https://www.youtube-nocookie.com/embed/" in js
    assert "$('youtube-tab-top').hidden = !me.youtube_enabled || !['owner', 'family'].includes(me.user.role) || !featureAllowed('music');" in js
    assert "'/youtube/search?q='" in js or "api('/youtube/search?q='" in js
    assert ".yt-results {" in css and ".yt-player {" in css and ".yt-frame-wrap iframe {" in css
