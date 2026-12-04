"""Backend and panel checks for the Manga tab's mgeko reader and catalogue."""
import asyncio
import dataclasses
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from eden.api import create_app
from eden.config import MANGA_HOSTS, MANGA_IMAGE_HOSTS
from eden.manga import MangaLibrary, _ChapterList, _chapter_time, _image_proxy
from eden.mgeko_account import _history_rows

from .conftest import PASS, FakeProvider

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8080"
JPEG = b"\xff\xd8\xff\xe0" + b"not-a-real-photo-but-a-jpeg-header"

# the reader has served pages under a few different CDN paths over time
COMIC_READER = '''<html><head><title>Lord chapter 1</title></head><body>
<img src="/static/img/logo_200x200.png" alt="mgeko.com">
<img class="mgr-page" alt="page 1" src="https://imgsrv5.com/sv2/comic/lord/chapter-1/001.png">
<div id="chapter-reader">
<img class="mgr-page" alt="page 2" src="https://imgsrv5.com/sv2/comic/lord/chapter-1/002.png">
</div></body></html>'''

CDN_MANGARAW_READER = '''<html><head><title>Lord chapter 1</title></head><body>
<img src="/static/img/logo_200x200.png" alt="mgeko.com">
<img src="https://www.mgeko.cc/static/ln/loading_api_transparent.svg" alt="">
<div id="chapter-reader">
<img class="mgr-page" alt="Lord chapter 1, page 1" src="https://imgsrv5.com/mg1/cdn_mangaraw/lord/chapter-1/01.jpg">
<img class="mgr-page" alt="Lord chapter 1, page 2" src="https://imgsrv5.com/mg1/cdn_mangaraw/lord/chapter-1/02.jpg">
</div>
<img class="mgr-page" alt="Mgeko credits" src="https://imgsrv5.com/credits-mgeko.png">
<img class="emoji" src="/static/comments/reactions/like.webp">
<img src="https://cdn.mangageko.com/mg1/loading_comments.svg">
</body></html>'''

FASTCDN_READER = '''<html><head><title>Secret Martial Artist chapter 0</title></head><body>
<div id="chapter-reader">
<img class="mgr-page" alt="page 1" src="https://imgsrv5.com/mg1/fastcdn/cdn_mangaraw/the-secret-martial-artist/chapter-0/img_001.jpeg">
<img class="mgr-page" alt="page 2" src="https://imgsrv6.com/mg2/fastcdn/cdn_mangaraw/the-secret-martial-artist/chapter-0/img_002.jpeg">
</div>
<img class="mgr-page" alt="Mgeko credits" src="https://imgsrv5.com/credits-mgeko.png">
</body></html>'''

SCRIPT_READER = '''<html><head><title>Script chapter 1</title></head><body>
<div id="chapter-reader"></div>
<script>window.pages = ["https://imgsrv5.com/mg1/cdn_mangaraw/lord/chapter-1/07.jpg"];</script>
</body></html>'''


def handler(reader, seen):
    def reply(req):
        seen.append(req)
        if req.url.host in MANGA_IMAGE_HOSTS and req.url.path.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        if req.url.path.startswith("/reader/en/"):
            return httpx.Response(200, text=reader)
        return httpx.Response(503, text="upstream secret-token")
    return reply


@pytest.fixture
def panel(settings, tmp_path):
    made = []

    def make(name="ada", enabled=True, reader=CDN_MANGARAW_READER):
        made.append(1)
        own = dataclasses.replace(settings, data_dir=tmp_path / f"manga{len(made)}", manga_enabled=enabled)
        seen = []
        app = create_app(own, providers=[FakeProvider("gemini", [])],
                         transport=httpx.MockTransport(handler(reader, seen)))
        users = app.state.services.users
        users.create_user("ada", "Ada", "owner", PASS)
        users.create_user("gue", "Guest", "guest", PASS)
        client = TestClient(app, base_url=ORIGIN)
        login = client.post("/api/login", json={"name": name, "passphrase": PASS})
        assert login.status_code == 200
        client.csrf = {"x-csrf-token": login.json()["csrf"]}
        client.services = app.state.services
        client.seen = seen
        return client
    return make


def page_urls(c, chapter="lord-chapter-1-eng-li"):
    r = c.get("/api/manga/pages", params={"chapter": chapter})
    assert r.status_code == 200, r.text
    return r.json()["pages"]


@pytest.mark.parametrize("reader,count", [
    (COMIC_READER, 2),
    (CDN_MANGARAW_READER, 2),
    (FASTCDN_READER, 2),
])
def test_reader_pages_are_proxied_for_comic_and_cdn_mangaraw_paths(panel, reader, count):
    c = panel(reader=reader)
    pages = page_urls(c)
    assert len(pages) == count
    assert all(p.startswith("/api/manga/image?u=") for p in pages)
    hosts = {urlparse(parse_qs(urlparse(p).query)["u"][0]).hostname for p in pages}
    assert hosts and hosts <= MANGA_IMAGE_HOSTS


def test_reader_chrome_covers_and_credits_are_not_treated_as_pages(panel):
    c = panel(reader=CDN_MANGARAW_READER)
    urls = [parse_qs(urlparse(p).query)["u"][0] for p in page_urls(c)]
    assert urls == ["https://imgsrv5.com/mg1/cdn_mangaraw/lord/chapter-1/01.jpg",
                    "https://imgsrv5.com/mg1/cdn_mangaraw/lord/chapter-1/02.jpg"]
    assert not any("credits-mgeko" in u or "logo" in u or "loading" in u for u in urls)


def test_reader_falls_back_to_script_embedded_cdn_urls(panel):
    c = panel(reader=SCRIPT_READER)
    urls = [parse_qs(urlparse(p).query)["u"][0] for p in page_urls(c, "lord-chapter-1-eng-li")]
    assert urls == ["https://imgsrv5.com/mg1/cdn_mangaraw/lord/chapter-1/07.jpg"]


def test_page_images_are_fetched_by_eden_and_served_sandboxed(panel):
    c = panel()
    first = page_urls(c)[0]
    seen_before = len(c.seen)
    img = c.get(first)
    assert img.status_code == 200 and img.content == JPEG
    assert img.headers["content-type"] == "image/jpeg"
    assert "sandbox" in img.headers["content-security-policy"]
    outbound = c.seen[seen_before]
    assert outbound.url.host == "imgsrv5.com"
    assert outbound.url.path == "/mg1/cdn_mangaraw/lord/chapter-1/01.jpg"


def test_guests_and_off_site_images_are_refused_before_any_outbound_request(panel):
    c = panel(name="gue")
    assert c.get("/api/manga/pages", params={"chapter": "lord-chapter-1-eng-li"}).status_code == 403
    assert c.get("/api/manga/image", params={"u": "https://imgsrv5.com/mg1/cdn_mangaraw/lord/chapter-1/01.jpg"}).status_code == 403
    assert not c.seen

    owner = panel()
    evil = owner.get("/api/manga/image", params={"u": "https://evil.test/mg1/cdn_mangaraw/lord/chapter-1/01.jpg"})
    assert evil.status_code == 404 and not owner.seen


def test_bad_chapter_ids_are_rejected_without_a_request(panel):
    c = panel()
    for chapter in ("../evil", "not a slug", ""):
        assert c.get("/api/manga/pages", params={"chapter": chapter}).status_code in (400, 422)
    assert not c.seen


def test_turning_manga_off_removes_the_hosts_and_stops_requests(settings, panel):
    off = dataclasses.replace(settings, manga_enabled=False)
    assert not (MANGA_HOSTS | MANGA_IMAGE_HOSTS) & off.allowed_hosts
    c = panel(enabled=False)
    assert c.get("/api/manga/pages", params={"chapter": "lord-chapter-1-eng-li"}).status_code == 404
    assert c.get("/api/me").json()["manga_enabled"] is False
    assert not c.seen


def test_upstream_failure_never_leaks_its_message(panel):
    c = panel(reader="<html><body><div id='chapter-reader'></div></body></html>")
    r = c.get("/api/manga/pages", params={"chapter": "lord-chapter-1-eng-li"})
    assert r.status_code == 502 and "secret-token" not in r.text
    assert "No readable pages" in r.json()["detail"]


def test_manga_tab_is_its_own_page_without_inline_code():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert 'data-media="manga" id="manga-tab-top"' in html and '<section id="tab-manga" class="media-pane manga-tab" hidden>' in html
    for control in ("manga-form", "manga-search", "manga-status", "manga-results", "manga-detail",
                    "manga-back", "manga-cover", "manga-title", "manga-genres", "manga-synopsis",
                    "manga-chapters", "manga-reader", "manga-pages", "manga-prev-chapter", "manga-next-chapter",
                    "manga-top-back", "manga-view-recent", "manga-view-bookmarks", "manga-new-badge",
                    "manga-recent-read", "manga-recent-read-row", "manga-continue-btn",
                    "manga-account", "manga-login-form", "manga-import-btn", "manga-bookmark-toggle"):
        assert f'id="{control}"' in html
    assert "<script>" not in html and "onclick=" not in html


# ---- bookmarks, release tracking and the mgeko sign-in import ------------------------------------------------

LOGIN_PAGE = '''<html><body><form method="post" action="/portal/api/login/">
<input type="hidden" name="csrfmiddlewaretoken" value="tok123">
<input name="user"><input name="pass"></form></body></html>'''

BOOKMARKS_PAGE = '''<html><body><div class="grid">
<a href="/manga/demon-lord-city/"><img src="https://imgsrv5.com/media/manga_covers/demon.jpg">Demon Lord City</a>
<a href="/manga/secret-player/"><img src="https://imgsrv5.com/media/manga_covers/secret.jpg">Secret Player</a>
</div></body></html>'''

HISTORY_PAGE = '''<html><body><div class="grid">
<a href="/manga/lord/"><img data-src="https://imgsrv5.com/media/manga_covers/lord.jpg">Lord of Mysteries</a>
<a href="/reader/en/lord-chapter-2-eng-li/" title="Chapter 2">Chapter 2
<time class="chapter-update" datetime="Jan. 1, 2020, 12:00 a.m.">2 hours</time></a>
<a href="/manga/solo/"><img data-src="https://imgsrv5.com/media/manga_covers/solo.jpg">Solo Leveling</a>
<a href="/reader/en/solo-chapter-9-eng-li/" title="Chapter 9">Chapter 9</a>
</div></body></html>'''


class WatchState:
    def __init__(self):
        self.chapters = ["lord-chapter-1-eng-li", "lord-chapter-2-eng-li"]
        self.requests = []
        self.bookmarks_page = BOOKMARKS_PAGE
        self.history_page = None

    def chapter_page(self):
        rows = "".join(
            f'<a href="/reader/en/{c}/">Lord Chapter {i + 1}'
            f'<time class="chapter-update" datetime="Jan. 1, 2020, 12:{i:02d} a.m.">{i + 1} hours</time></a>'
            for i, c in enumerate(self.chapters))
        return f"<html><body><div class='list'>{rows}</div></body></html>"

    def reply(self, req):
        self.requests.append(req)
        path, host = req.url.path, req.url.host
        if host in MANGA_IMAGE_HOSTS and path.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        if path == "/portal/api/login/":
            if req.method == "POST":
                body = req.content.decode()
                if "user=ada" in body and "pass=secret" in body:
                    return httpx.Response(302, headers=[
                        ("location", "/"),
                        ("set-cookie", "sessionid=abc123; Path=/"),
                        ("set-cookie", "csrftoken=parent-token; Domain=mgeko.cc; Path=/"),
                    ])
                return httpx.Response(200, text=LOGIN_PAGE)
            return httpx.Response(200, text=LOGIN_PAGE)
        if path == "/portal/bookmark/":
            if "sessionid=abc123" in req.headers.get("cookie", ""):
                return httpx.Response(200, text=self.history_page or self.bookmarks_page, headers=[
                    ("set-cookie", "csrftoken=host-token; Domain=www.mgeko.cc; Path=/"),
                ])
            return httpx.Response(200, text=LOGIN_PAGE)
        if path.endswith("/all-chapters/"):
            return httpx.Response(200, text=self.chapter_page())
        if path in ("/api/v1/addbookmark/", "/api/v1/bookmarkremovel/"):
            if "sessionid=abc123" in req.headers.get("cookie", ""):
                return httpx.Response(200, json={"action": "success"})
            return httpx.Response(200, json={"login": False})
        if path.startswith("/manga/") and path.endswith("/"):
            return httpx.Response(200, text='<html><body><script>var manga_id = 42;</script></body></html>')
        return httpx.Response(503, text="upstream secret-token")


@pytest.fixture
def watch_panel(settings, tmp_path):
    made = []

    def make(name="ada"):
        made.append(1)
        own = dataclasses.replace(settings, data_dir=tmp_path / f"watch{len(made)}", manga_enabled=True)
        state = WatchState()
        app = create_app(own, providers=[FakeProvider("gemini", [])], transport=httpx.MockTransport(state.reply))
        users = app.state.services.users
        users.create_user("ada", "Ada", "owner", PASS)
        users.create_user("gue", "Guest", "guest", PASS)
        client = TestClient(app, base_url=ORIGIN)
        login = client.post("/api/login", json={"name": name, "passphrase": PASS})
        assert login.status_code == 200
        client.csrf = {"x-csrf-token": login.json()["csrf"]}
        client.services = app.state.services
        return client, state
    return make


def test_chapter_rows_capture_release_times_without_leaking_them_into_titles():
    page = ('<li><a href="/reader/en/lord-chapter-239-eng-li/" title="Chapter 239">'
            '<strong class="chapter-title">239-eng-li </strong>'
            '<time class="chapter-update" datetime="Dec. 3, 2026, 12:35 a.m.">4 minutes</time></a></li>')
    parser = _ChapterList()
    parser.feed(page)
    assert len(parser.rows) == 1
    row = parser.rows[0]
    assert row["slug"] == "lord-chapter-239-eng-li"
    assert row["number"] == 239
    assert "4 minutes" not in row["title"]
    assert row["released_at"] == datetime(2026, 12, 3, 0, 35, tzinfo=timezone.utc).timestamp()
    assert _chapter_time("Sept. 3, 2026, 1:05 p.m.") == \
        datetime(2026, 9, 3, 13, 5, tzinfo=timezone.utc).timestamp()


RECENT_PAGE = '''<ul>
<li><a href="/manga/lord/" title="Lord of Mysteries"><img data-src="https://imgsrv5.com/lord.jpg"></a></li>
<li><a href="/manga/lord/" title="Lord of Mysteries" class="list-body">
<h5 class="chapter-title">Chapter 9-eng-li</h5>
<div class="novel-stats"><span>Added 5 minutes</span></div></a></li>
<li><a href="/manga/solo/" title="Solo Leveling" class="list-body">
<h5 class="chapter-title">Chapter 1-eng-li</h5>
<div class="novel-stats"><span>Added 2 hours</span></div></a></li>
</ul>'''


def test_root_relative_cover_is_resolved_against_the_catalogue():
    proxied = _image_proxy("/media/manga_covers/LylMGR-m.jpg")
    assert proxied and proxied.startswith("/api/manga/image?u=")
    assert parse_qs(urlparse(proxied).query)["u"][0] == "https://www.mgeko.cc/media/manga_covers/LylMGR-m.jpg"


def test_recent_catalogue_prefers_the_row_with_chapter_and_time():
    class RecentOnly(MangaLibrary):
        async def _html(self, path, params=None):
            assert path == "/jumbo/manga/"
            return RECENT_PAGE

    rows = asyncio.run(RecentOnly("https://www.mgeko.cc", None).recent())
    assert [r["slug"] for r in rows] == ["lord", "solo"]
    assert rows[0]["latest_title"] == "Chapter 9-eng-li"
    assert rows[0]["added_at"] > 0
    assert rows[1]["latest_title"] == "Chapter 1-eng-li"


def test_history_page_pairs_chapters_with_their_titles():
    rows = _history_rows(HISTORY_PAGE)
    assert [r["slug"] for r in rows] == ["lord", "solo"]
    assert [r["chapter"] for r in rows] == ["lord-chapter-2-eng-li", "solo-chapter-9-eng-li"]
    assert rows[0]["title"] == "Lord of Mysteries"
    assert rows[0]["cover"].startswith("/api/manga/image?u=")
    assert rows[0]["read_at"] == datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
    assert rows[1]["read_at"] == 0


def test_bookmarks_baseline_then_report_and_acknowledge_new_chapters(watch_panel):
    c, state = watch_panel()
    added = c.post("/api/manga/bookmark", json={"slug": "lord", "title": "Lord"}, headers=c.csrf)
    assert added.status_code == 200 and added.json()["bookmarked"] is True

    rows = c.get("/api/manga/bookmarks").json()["bookmarks"]
    assert [r["slug"] for r in rows] == ["lord"]
    assert rows[0]["latest_chapter"] == "lord-chapter-2-eng-li"
    assert rows[0]["seen_chapter"] == "lord-chapter-2-eng-li"
    assert rows[0]["latest_at"] == datetime(2020, 1, 1, 0, 1, tzinfo=timezone.utc).timestamp()

    quiet = c.get("/api/manga/releases").json()
    assert quiet["updated"] == 0 and quiet["total_new"] == 0

    state.chapters.append("lord-chapter-3-eng-li")
    fresh = c.get("/api/manga/releases", params={"refresh": "1"}).json()
    assert fresh["updated"] == 1 and fresh["total_new"] == 1
    assert fresh["bookmarks"][0]["new_chapters"][0]["slug"] == "lord-chapter-3-eng-li"
    assert fresh["bookmarks"][0]["new_chapters"][0]["released_at"] == \
        datetime(2020, 1, 1, 0, 2, tzinfo=timezone.utc).timestamp()

    seen = c.post("/api/manga/seen", json={"slug": "lord", "chapter": "lord-chapter-3-eng-li"}, headers=c.csrf)
    assert seen.status_code == 200
    assert c.get("/api/manga/releases", params={"refresh": "1"}).json()["updated"] == 0

    gone = c.post("/api/manga/bookmark", json={"slug": "lord", "remove": True}, headers=c.csrf)
    assert gone.status_code == 200 and gone.json()["removed"] is True
    assert c.get("/api/manga/bookmarks").json()["bookmarks"] == []


def test_recently_read_manga_history_keeps_metadata_and_newest_first(watch_panel):
    c, _ = watch_panel()
    seen = c.post("/api/manga/seen", json={
        "slug": "lord", "chapter": "lord-chapter-2-eng-li", "title": "Lord of Mysteries",
        "cover": "/api/manga/image?u=https%3A%2F%2Fimgsrv5.com%2Fcover.jpg",
        "chapter_title": "Lord Chapter 2"}, headers=c.csrf)
    assert seen.status_code == 200
    c.post("/api/manga/seen", json={"slug": "solo", "chapter": "solo-chapter-1-eng-li",
                                    "title": "Solo Leveling"}, headers=c.csrf)
    rows = c.get("/api/manga/history").json()["history"]
    assert [r["slug"] for r in rows] == ["solo", "lord"]
    assert rows[1] == {**rows[1], "title": "Lord of Mysteries", "chapter": "lord-chapter-2-eng-li",
                       "chapter_title": "Lord Chapter 2"}
    assert rows[1]["cover"].startswith("/api/manga/image?u=")


def test_sign_in_imports_bookmarks_and_never_echoes_the_password(watch_panel):
    c, state = watch_panel()
    assert c.get("/api/manga/account").json()["signed_in"] is False
    assert c.post("/api/manga/import", headers=c.csrf).status_code == 400   # nothing stored yet

    wrong = c.post("/api/manga/account/login",
                   json={"username": "ada", "password": "nope"}, headers=c.csrf)
    assert wrong.status_code == 401 and "nope" not in wrong.text
    assert c.get("/api/manga/account").json()["signed_in"] is False

    ok = c.post("/api/manga/account/login",
                json={"username": "ada", "password": "secret"}, headers=c.csrf)
    assert ok.status_code == 200 and ok.json() == {"signed_in": True}
    assert "secret" not in ok.text
    assert c.get("/api/manga/account").json()["signed_in"] is True

    first = c.post("/api/manga/import", headers=c.csrf)
    assert first.status_code == 200, first.text
    assert {a["slug"] for a in first.json()["added"]} == {"demon-lord-city", "secret-player"}
    assert {r["slug"] for r in c.get("/api/manga/bookmarks").json()["bookmarks"]} == {"demon-lord-city", "secret-player"}

    again = c.post("/api/manga/import", headers=c.csrf).json()
    assert again["added"] == [] and set(again["skipped"]) == {"demon-lord-city", "secret-player"}

    out = c.post("/api/manga/account/logout", headers=c.csrf)
    assert out.json() == {"signed_in": False}
    assert c.get("/api/manga/account").json()["signed_in"] is False


def test_sign_in_syncs_mgeko_reading_history(watch_panel):
    c, state = watch_panel()
    state.history_page = HISTORY_PAGE
    ok = c.post("/api/manga/account/login",
                json={"username": "ada", "password": "secret"}, headers=c.csrf)
    assert ok.status_code == 200
    rows = c.get("/api/manga/history").json()["history"]
    assert [r["slug"] for r in rows] == ["solo", "lord"]
    assert rows[0]["chapter"] == "solo-chapter-9-eng-li"
    assert rows[1]["chapter_title"] == "Chapter 2"
    assert rows[1]["cover"].startswith("/api/manga/image?u=")
    assert rows[1]["read_at"] == datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()

    imported = c.post("/api/manga/import", headers=c.csrf)
    assert imported.status_code == 200
    assert imported.json()["history"] == 2


def test_bookmark_edits_are_pushed_to_mgeko_when_signed_in(watch_panel):
    c, state = watch_panel()
    c.post("/api/manga/account/login", json={"username": "ada", "password": "secret"}, headers=c.csrf)
    added = c.post("/api/manga/bookmark", json={"slug": "lord", "title": "Lord"}, headers=c.csrf)
    assert added.status_code == 200 and added.json()["synced"] is True
    assert any(r.url.path == "/api/v1/addbookmark/" for r in state.requests)
    gone = c.post("/api/manga/bookmark", json={"slug": "lord", "remove": True}, headers=c.csrf)
    assert gone.json()["synced"] is True
    assert any(r.url.path == "/api/v1/bookmarkremovel/" for r in state.requests)


def test_two_way_sync_pulls_mgeko_bookmarks_and_pushes_local_ones(watch_panel):
    c, state = watch_panel()
    c.post("/api/manga/account/login", json={"username": "ada", "password": "secret"}, headers=c.csrf)
    c.post("/api/manga/bookmark", json={"slug": "solo", "title": "Solo"}, headers=c.csrf)
    out = c.post("/api/manga/sync", headers=c.csrf)
    assert out.status_code == 200, out.text
    body = out.json()
    assert {a["slug"] for a in body["added"]} == {"demon-lord-city", "secret-player"}
    assert [p["slug"] for p in body["pushed"]] == ["solo"]
    slugs = {r["slug"] for r in c.get("/api/manga/bookmarks").json()["bookmarks"]}
    assert slugs == {"demon-lord-city", "secret-player", "solo"}


def test_sync_requires_a_signed_in_mgeko_account(watch_panel):
    c, state = watch_panel()
    assert c.post("/api/manga/sync", headers=c.csrf).status_code == 400
    assert not state.requests


def test_guests_cannot_touch_bookmarks_or_the_mgeko_account(watch_panel):
    c, state = watch_panel(name="gue")
    assert c.get("/api/manga/bookmarks").status_code == 403
    assert c.post("/api/manga/bookmark", json={"slug": "lord"}, headers=c.csrf).status_code == 403
    assert c.get("/api/manga/releases").status_code == 403
    assert c.get("/api/manga/history").status_code == 403
    assert c.get("/api/manga/account").status_code == 403
    assert c.post("/api/manga/account/login",
                  json={"username": "ada", "password": "secret"}, headers=c.csrf).status_code == 403
    assert c.post("/api/manga/import", headers=c.csrf).status_code == 403
    assert c.post("/api/manga/sync", headers=c.csrf).status_code == 403
    assert c.post("/api/manga/recommend", json={"refresh": False}, headers=c.csrf).status_code == 403
    assert not state.requests
