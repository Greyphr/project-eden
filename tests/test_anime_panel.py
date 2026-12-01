"""Backend and panel checks for the Anime tab's KickAssAnime catalogue."""
import dataclasses
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from eden.api import create_app
from eden.config import ANIME_HOSTS, ANIME_IMAGE_HOSTS, ANIME_PLAYER_HOSTS

from .conftest import PASS, FakeProvider

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8080"
JPEG = b"\xff\xd8\xff\xe0" + b"not-a-real-photo-but-a-jpeg-header"
SEARCH_HTML = '''<html><body><div class="listupd">
<article class="bs"><div class="bsx">
<a href="https://kickassanime.com.es/series/abc12345/" class="tip" rel="7"
   title="&lt;img src=x onerror=alert(1)&gt; Episode 9 English Subbed" itemprop="url">
  <div class="limit"><span class="epx">Ep 9</span><span class="sb Sub">Sub</span>
  <img src="https://kickassanime.com.es/wp-content/uploads/a.jpg" itemprop="image"></div>
  <div class="tt"><h2 itemprop="headline">&lt;img src=x onerror=alert(1)&gt; Episode 9 English Subbed</h2></div>
</a></div></article>
</div></body></html>'''
SERIES_HTML = '''<html><body><article class="post">
<div class="thumbook"><img itemprop="image" src="https://kickassanime.com.es/wp-content/uploads/series.jpg"></div>
<h1 itemprop="name">One Piece: Heroines</h1>
<div class="status Completed">Completed</div><div class="typez Anime">Anime</div>
<div class="genxed"><a href="https://kickassanime.com.es/genres/adventure/" rel="tag">Adventure</a><a href="https://kickassanime.com.es/genres/fantasy/" rel="tag">Fantasy</a></div>
<div class="synp"><div class="entry-content" itemprop="description"><p>Go behind the runway with Nami.</p></div></div>
<ul class="eplister">
<li data-index="0"><a href="https://kickassanime.com.es/one-piece-episode-9-english-subbed/">
<span class="epl-num">9</span><div class="epl-title"><b>ep</b> title</div></a></li>
<li data-index="1"><a href="/one-piece-episode-10-english-subbed/">
<span class="epl-num">10</span><div class="epl-title">Ten</div></a></li>
</ul></article></body></html>'''
EPISODE_HTML = '''<html><body>
<div id="embed_holder"><div id="pembed">
<iframe src="https://www.blogger.com/video.g?token=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&origin=op.blogspot.com"></iframe>
</div></div>
<button data-label="HD-1" data-url="https://www.blogger.com/video.g?token=BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"></button>
<iframe src="https://evil.test/e/Bad12345"></iframe>
<button data-label="HD-3" data-url="https://evil.test/watch"></button>
</body></html>'''


def handler(seen):
    def reply(req):
        seen.append(req)
        if req.url.path.startswith("/wp-content/uploads/") and req.url.host in ANIME_IMAGE_HOSTS:
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        if req.url.path == "/" and "s" in req.url.params:
            return httpx.Response(200, text=SEARCH_HTML)
        if req.url.path == "/series/" and req.url.params.get("order") == "update":
            return httpx.Response(200, text=SEARCH_HTML)
        if req.url.path.startswith("/series/"):
            return httpx.Response(200, text=SERIES_HTML)
        if req.url.path.startswith("/one-piece-episode"):
            return httpx.Response(200, text=EPISODE_HTML)
        return httpx.Response(503, text="upstream secret-token")
    return reply


@pytest.fixture
def panel(settings, tmp_path):
    def make(name="ada", enabled=True, custom=None, bridge_url=""):
        own = dataclasses.replace(settings, data_dir=tmp_path / "anime", anime_enabled=enabled,
                                  anime_bridge_url=bridge_url)
        app = create_app(own, providers=[FakeProvider("gemini", [])],
                         transport=httpx.MockTransport(custom or handler([])))
        users = app.state.services.users
        users.create_user("ada", "Ada", "owner", PASS)
        users.create_user("gue", "Guest", "guest", PASS)
        client = TestClient(app, base_url=ORIGIN)
        assert client.post("/api/login", json={"name": name, "passphrase": PASS}).status_code == 200
        return client
    return make


def test_search_goes_through_egress_and_pictures_are_served_from_our_origin(panel):
    seen = []
    c = panel(custom=handler(seen))
    r = c.get("/api/anime/search", params={"q": "naruto"})
    assert r.status_code == 200
    item = r.json()["results"][0]
    assert item["title"] == "<img src=x onerror=alert(1)>" and item["session"] == "abc12345"
    assert item["poster"].startswith("/api/anime/image?u=")
    assert seen[0].url.host == "kickassanime.com.es" and seen[0].url.params["s"] == "naruto"
    img = c.get(item["poster"])
    assert img.status_code == 200 and img.content == JPEG
    assert img.headers["content-type"] == "image/jpeg" and "sandbox" in img.headers["content-security-policy"]
    assert seen[1].url.path == "/wp-content/uploads/a.jpg"


def test_guests_are_refused_before_any_outbound_request(panel):
    seen = []
    c = panel(name="gue", custom=handler(seen))
    assert c.get("/api/anime/search?q=naruto").status_code == 403
    assert c.get("/api/anime/airing").status_code == 403
    assert c.get("/api/anime/episodes?session=abc12345").status_code == 403
    assert c.get("/api/anime/sources?anime_session=abc12345&episode_session=one-piece-episode-9-english-subbed").status_code == 403
    assert c.get("/api/anime/image?u=https://kickassanime.com.es/wp-content/uploads/a.jpg").status_code == 403
    assert not seen


def test_turning_anime_off_removes_the_hosts_and_stops_all_requests(settings, panel):
    off = dataclasses.replace(settings, anime_enabled=False)
    assert not (ANIME_HOSTS | ANIME_IMAGE_HOSTS | ANIME_PLAYER_HOSTS) & off.allowed_hosts
    seen = []
    c = panel(enabled=False, custom=handler(seen))
    assert c.get("/api/anime/search?q=naruto").status_code == 404
    assert c.get("/api/me").json()["anime_enabled"] is False
    assert not seen


def test_bad_ids_and_pages_are_rejected_without_a_request(panel):
    seen = []
    c = panel(custom=handler(seen))
    for path in ("/api/anime/episodes?session=../evil",
                 "/api/anime/sources?anime_session=x&episode_session=one-piece-episode-9-english-subbed",
                 "/api/anime/image?u=https://evil.test/a.jpg",
                 "/api/anime/search?q=naruto&page=99"):
        assert c.get(path).status_code in (400, 404, 422), path
    assert not seen


def test_episodes_are_parsed_from_the_series_page(panel):
    seen = []
    c = panel(custom=handler(seen))
    r = c.get("/api/anime/episodes?session=abc12345")
    assert r.status_code == 200
    data = r.json()
    assert data["last_page"] == 1
    assert data["episodes"][0]["number"] == 9
    assert data["episodes"][0]["title"] == "ep title"
    assert data["episodes"][0]["session"] == "one-piece-episode-9-english-subbed"
    assert data["episodes"][0]["snapshot"].startswith("/api/anime/image?u=")
    assert seen[0].url.path == "/series/abc12345/"


def test_details_show_synopsis_genres_and_safe_poster(panel):
    seen = []
    c = panel(custom=handler(seen))
    r = c.get("/api/anime/details?session=abc12345")
    assert r.status_code == 200
    data = r.json()
    assert data["session"] == "abc12345"
    assert data["title"] == "One Piece: Heroines"
    assert data["synopsis"] == "Go behind the runway with Nami."
    assert data["genres"] == ["Adventure", "Fantasy"]
    assert data["status"] == "Completed" and data["type"] == "Anime"
    assert data["poster"].startswith("/api/anime/image?u=")
    assert seen[0].url.path == "/series/abc12345/"


def test_bridge_episodes_accept_numeric_episode_numbers(panel):
    seen = []

    def bridge(req):
        seen.append(req)
        if req.url.path == "/episodes":
            return httpx.Response(200, json={"episodes": [
                {"number": 1, "title": "Episode One", "session": "one-piece-episode-1-english-subbed",
                 "snapshot": "https://kickassanime.com.es/wp-content/uploads/series.jpg"}],
                "page": 1, "last_page": 1})
        return httpx.Response(503, text="upstream secret-token")

    c = panel(custom=bridge, bridge_url="http://anime-bridge:8787")
    r = c.get("/api/anime/episodes?session=one-piece-heroines")
    assert r.status_code == 200
    episode = r.json()["episodes"][0]
    assert episode["number"] == 1 and episode["session"] == "one-piece-episode-1-english-subbed"
    assert episode["snapshot"].startswith("/api/anime/image?u=")
    assert seen[0].url.host == "anime-bridge" and seen[0].url.path == "/episodes"


def test_only_allowlisted_player_links_are_returned(panel):
    seen = []
    c = panel(custom=handler(seen))
    r = c.get("/api/anime/sources?anime_session=abc12345&episode_session=one-piece-episode-9-english-subbed")
    assert r.status_code == 200
    urls = [s["url"] for s in r.json()["sources"]]
    assert urls == ["https://www.blogger.com/video.g?token=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&origin=op.blogspot.com",
                    "https://www.blogger.com/video.g?token=BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"]
    assert seen[0].url.path == "/one-piece-episode-9-english-subbed/"


def test_upstream_failure_never_leaks_its_message_or_headers(panel):
    c = panel(custom=lambda req: httpx.Response(503, text="upstream secret-token"))
    r = c.get("/api/anime/search?q=naruto")
    assert r.status_code == 502 and "secret-token" not in r.text
    assert "HTTP 503" in r.json()["detail"]


def test_only_declared_hosts_are_allowlisted_and_the_player_hosts_are_in_the_csp(settings):
    assert ANIME_HOSTS <= settings.allowed_hosts and ANIME_IMAGE_HOSTS <= settings.allowed_hosts
    assert ANIME_PLAYER_HOSTS <= settings.allowed_hosts
    caddy = (ROOT / "admin" / "Caddyfile").read_text(encoding="utf-8")
    for host in ANIME_PLAYER_HOSTS:
        assert "https://" + host in caddy


def test_sidebar_has_no_floating_white_line_and_selected_anime_is_marked():
    css = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
    glass = next(line for line in css.splitlines() if line.startswith(".glass, .card"))
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "#tabs button.active::before" not in css
    assert "#tabs .rule" not in css and 'class="rule"' not in html
    assert "inset 0 1px 0 rgba(255,255,255," not in glass
    assert "inset 0 1px 0 rgba(255,255,255,.12)" not in css
    active = next(line for line in css.splitlines() if line.startswith(".anime-item.active"))
    assert "box-shadow" not in active
    anime = css[css.index("/* ------------------------------------------------------------------ anime tab */"):
                css.index("/* ------------------------------------------------------------------ small screens")]
    assert "inset 0 1px 0 rgba(255,255,255," not in anime
    assert ".anime-card button { box-shadow: none; }" in anime
    assert ".anime-card button:hover { box-shadow: none; }" in anime
    assert ".anime-card button:focus { outline: none; }" in anime
    search_icon = next(line for line in anime.splitlines() if line.startswith(".anime-search > .ico"))
    search_input = next(line for line in anime.splitlines()
                        if line.startswith(".anime-search input:not([type=checkbox]):not([type=range])"))
    assert "top: 50%" in search_icon and "translateY(-50%)" in search_icon
    assert "padding: .7rem .9rem .7rem 3.2rem" in search_input


def test_anime_is_a_separate_panel_page_with_catalogue_and_player():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert '<button data-tab="anime" id="anime-tab">' in html
    assert '<section id="tab-anime" class="tab anime-tab" hidden>' in html
    for control in ("anime-form", "anime-search", "anime-status", "anime-feature",
                    "anime-feature-art", "anime-feature-info", "anime-feature-play", "anime-results",
                    "anime-detail", "anime-back", "anime-detail-art", "anime-title", "anime-synopsis",
                    "anime-genres", "anime-episodes", "anime-player", "anime-frame", "anime-source",
                    "anime-close"):
        assert f'id="{control}"' in html
    assert 'id="anime-airing"' not in html and ">Airing now<" not in html
    assert "<script>" not in html and "style=" not in html and "onclick=" not in html


def test_player_is_sandboxed_origin_checked_and_built_from_dom_nodes():
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    assert "const ANIME_PLAYER_HOSTS = ['www.blogger.com'];" in js
    assert "function animeSafeUrl(" in js and "u.protocol === 'https:'" in js
    assert "u.pathname === '/video.g'" in js and "(u.searchParams.get('token') || '').length >= 20" in js
    assert "el('iframe', {" in js and "sandbox: 'allow-scripts allow-same-origin'" in js
    assert "referrerPolicy: 'no-referrer'" in js and ".find((s) => animeSafeUrl(s.url))" in js
    for path in ("'/anime/search?q='", "'/anime/airing'", "'/anime/details?session='",
                 "'/anime/episodes?session='", "'/anime/sources?anime_session='"):
        assert path in js
    block = js[js.index("// ---------- anime tab"):js.index("function initUi()")]
    assert "anime-airing" not in block
    assert "innerHTML" not in block and "insertAdjacentHTML" not in block
    assert "setAttribute('style'" not in block and "cssText" not in block and ".style." not in block
    assert "card.dataset.session = a.session;" in block
    assert "card.addEventListener('click', () => animeOpen(a));" in block
    assert "api('/anime/details?session=' + session)" in block
    assert "$('anime-synopsis').textContent" in block and "$('anime-genres').replaceChildren" in block
    assert "card.classList.toggle('active'" in block
    assert "$('anime-detail').scrollIntoView(" in block
    assert "animeCatalogue" in block and "anime-feature-info" in block


def test_anime_page_loads_on_demand_and_is_hidden_when_turned_off():
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    assert "$('anime-tab').hidden = !me.anime_enabled;" in js
    switch = js[js.index("function switchTab("):js.index("$('tabs').addEventListener")]
    assert "if (t.dataset.tab === 'anime') loadAnime(); else closeAnimePlayer();" in switch
    assert "stopPlayback" not in switch and "stopWake" not in switch


def test_csp_widens_only_frame_src_and_keeps_images_and_media_local():
    caddy = (ROOT / "admin" / "Caddyfile").read_text(encoding="utf-8")
    assert "frame-src https://www.youtube-nocookie.com https://www.blogger.com;" in caddy
    assert "media-src" not in caddy and "img-src 'self' data:;" in caddy
    assert "script-src 'self';" in caddy and "connect-src 'self'" in caddy


THUMB_HTML = SEARCH_HTML.replace("uploads/a.jpg", "uploads/2024/05/a-247x350.jpg")
BIG = b"\xff\xd8\xff\xe0" + b"x" * (3 * 1024 * 1024)   # a 3 MB original: fine for the banner, too big for a thumbnail


def sized_handler(seen, original=JPEG, original_status=200):
    def reply(req):
        seen.append(req)
        if req.url.path == "/wp-content/uploads/2024/05/a.jpg":
            return httpx.Response(original_status, content=original, headers={"content-type": "image/jpeg"})
        if req.url.path == "/wp-content/uploads/2024/05/a-247x350.jpg":
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0thumb", headers={"content-type": "image/jpeg"})
        if req.url.path == "/" and "s" in req.url.params:
            return httpx.Response(200, text=THUMB_HTML)
        return httpx.Response(503, text="no")
    return reply


def test_banner_art_points_at_the_full_size_upload_and_posters_stay_small(panel):
    c = panel(custom=sized_handler([]))
    item = c.get("/api/anime/search", params={"q": "a"}).json()["results"][0]
    assert item["poster"].endswith("a-247x350.jpg") or "a-247x350.jpg" in item["poster"]
    assert "hq=1" not in item["poster"]
    assert item["art"].startswith("/api/anime/image?u=") and item["art"].endswith("&hq=1")


def test_hq_image_fetches_the_original_first_and_allows_a_bigger_file(panel):
    seen = []
    c = panel(custom=sized_handler(seen, original=BIG))
    item = c.get("/api/anime/search", params={"q": "a"}).json()["results"][0]
    seen.clear()
    r = c.get(item["art"])
    assert r.status_code == 200 and r.content == BIG
    assert [q.url.path for q in seen] == ["/wp-content/uploads/2024/05/a.jpg"]
    assert r.headers["cache-control"] == "private, max-age=86400"
    assert "sandbox" in r.headers["content-security-policy"]
    # the same 3 MB file is refused for an ordinary thumbnail request
    plain = c.get("/api/anime/image", params={"u": "https://kickassanime.com.es/wp-content/uploads/2024/05/a.jpg"})
    assert plain.status_code == 404


def test_hq_image_falls_back_to_the_thumbnail_when_the_original_is_missing(panel):
    seen = []
    c = panel(custom=sized_handler(seen, original_status=404))
    item = c.get("/api/anime/search", params={"q": "a"}).json()["results"][0]
    seen.clear()
    r = c.get(item["art"])
    assert r.status_code == 200 and r.content.endswith(b"thumb")
    assert [q.url.path for q in seen] == ["/wp-content/uploads/2024/05/a.jpg",
                                          "/wp-content/uploads/2024/05/a-247x350.jpg"]


def test_hq_never_leaves_the_allowlisted_image_host(panel):
    seen = []
    c = panel(custom=handler(seen))
    r = c.get("/api/anime/image?hq=1&u=https://evil.test/a-247x350.jpg")
    assert r.status_code == 404 and not seen


def test_details_carry_an_art_url_for_the_detail_page(panel):
    data = panel(custom=handler([])).get("/api/anime/details?session=abc12345").json()
    assert data["art"].startswith("/api/anime/image?u=") and data["art"].endswith("&hq=1")


def test_banner_slides_with_classes_only_and_detail_page_has_hero_and_episode_row():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
    for control in ("anime-prev", "anime-next", "anime-dots", "anime-detail-play", "anime-detail-info",
                    "anime-detail-badges", "anime-eps-prev", "anime-eps-next"):
        assert f'id="{control}"' in html
    assert html.index('id="anime-player"') > html.index('id="anime-detail"')   # the player lives in the detail page
    block = js[js.index("// ---------- anime tab"):js.index("function initUi()")]
    assert "function animeShow(" in block and "ANIME_ROTATE_MS" in block and "prefers-reduced-motion" in block
    assert "pos-active" in block and "a.art" in block and "node.onerror" in block
    anime = css[css.index("/* ------------------------------------------------------------------ anime tab */"):
                css.index("/* ------------------------------------------------------------------ small screens")]
    for rule in (".anime-slide.pos-left", ".anime-slide.pos-right", ".anime-slide.moving", ".anime-ep-bar",
                 ".anime-card button.anime-cta.primary"):
        assert rule in anime
