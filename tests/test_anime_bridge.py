"""Checks for the anime bridge's AniWatch catalogue and player handling."""
import base64
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def bridge():
    spec = importlib.util.spec_from_file_location("anime_bridge", ROOT / "services" / "anime-bridge" / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CARDS = '''<html><body>
<div class="flw-item"><div class="film-poster">
<img class="film-poster-img" src="https://cdn.anipixcdn.co/thumbnail/a.jpg">
<a class="film-poster-ahref" data-id="1602" href="https://aniwatchtv.ws/watch/solo-leveling-season-2-1602"></a>
</div><div class="film-detail"><h3 class="film-name">
<a href="https://aniwatchtv.ws/solo-leveling-season-2-1602" title="Solo Leveling Season 2">Solo Leveling Season 2</a>
</h3><div class="fd-infor"><span class="fdi-item">TV</span></div></div></div>
</body></html>'''

DETAILS = '''<html><body><div class="anisc-content">
<div class="anisc-poster"><img class="film-poster-img" src="https://aniwatchtv.ws/storage/media/a.webp"></div>
<div class="anisc-detail"><h2 class="film-name">Solo Leveling Season 2</h2>
<div class="film-stats"><div class="tick"><span class="item">TV</span></div></div>
<div class="film-description"><div class="text">Sung Jin-Woo returns.</div></div></div>
</div><div class="anisc-info">
<div class="item item-title"><span class="item-head">Status:</span><span class="name">Finished Airing</span></div>
<div class="item item-list"><span class="item-head">Genres:</span>
<a href="https://aniwatchtv.ws/genres/action" title="Action">Action</a>
<a href="https://aniwatchtv.ws/genres/fantasy" title="Fantasy">Fantasy</a></div>
</div></body></html>'''

EPISODES = {"html": '''<div class="ss-list">
<a class="ssl-item ep-item" data-number="2" data-id="19135" href="?ep=19135">
<div class="ep-name" title="Second">Second</div></a>
<a class="ssl-item ep-item" data-number="1" data-id="19134" href="?ep=19134">
<div class="ep-name" title="First">First</div></a>
</div>'''}


def encoded(url):
    return base64.b64encode(url.encode()).decode()


SERVERS = {"html": f'''<div class="ps__-list">
<div class="item server-item" data-type="sub" data-server-name="Vidstream-2" data-hash="{encoded("https://megaplay.buzz/stream/s-2/131394/sub")}"></div>
<div class="item server-item" data-type="dub" data-server-name="Vidstream-2" data-hash="{encoded("https://megaplay.buzz/stream/s-2/131394/dub")}"></div>
<div class="item server-item" data-type="sub" data-server-name="Bad" data-hash="{encoded("https://evil.test/stream/1")}"></div>
</div>'''}


def test_aniwatch_cards_use_their_own_prefixed_sessions(bridge):
    rows = bridge.parse_aniwatch_cards(CARDS)
    assert rows == [{"id": 1602, "session": "aw-1602-solo-leveling-season-2-1602",
                     "title": "Solo Leveling Season 2", "year": None, "type": "TV",
                     "poster": "https://cdn.anipixcdn.co/thumbnail/a.jpg"}]
    assert bridge.aw_anime(rows[0]["session"]) == (1602, "solo-leveling-season-2-1602")


def test_aniwatch_details_and_episodes_are_normalized(bridge):
    data = bridge.parse_aniwatch_details(DETAILS, "aw-1602-solo-leveling-season-2-1602")
    assert data["title"] == "Solo Leveling Season 2"
    assert data["synopsis"] == "Sung Jin-Woo returns."
    assert data["status"] == "Finished Airing" and data["type"] == "TV"
    assert data["genres"] == ["Action", "Fantasy"]
    assert data["poster"] == "https://aniwatchtv.ws/storage/media/a.webp"
    episodes = bridge.parse_aniwatch_episodes(EPISODES, data["poster"])
    assert [(e["number"], e["title"], e["session"]) for e in episodes] == [
        (1, "First", "aw-ep-19134"), (2, "Second", "aw-ep-19135")]
    assert episodes[0]["snapshot"] == data["poster"]


def test_aniwatch_servers_decode_megaplay_sub_and_dub_only(bridge):
    rows = bridge.parse_aniwatch_servers(SERVERS)
    assert rows == [
        {"url": "https://megaplay.buzz/stream/s-2/131394/sub", "quality": None,
         "fansub": "MegaPlay", "audio": "Sub"},
        {"url": "https://megaplay.buzz/stream/s-2/131394/dub", "quality": None,
         "fansub": "MegaPlay", "audio": "Dub"}]


def test_aniwatch_servers_decode_zoko_sub_and_dub(bridge):
    servers = {"html": f'''<div class="ps__-list">
    <div class="item server-item" data-type="sub" data-server-name="ZokoAnime" data-hash="{encoded("https://zokoanime.video/stream/mal/3588/1/sub")}"></div>
    <div class="item server-item" data-type="dub" data-server-name="ZokoStream" data-hash="{encoded("https://zokoanime.video/stream/mal/3588/1/dub?s=backup")}"></div>
    </div>'''}
    assert bridge.parse_aniwatch_servers(servers) == [
        {"url": "https://zokoanime.video/stream/mal/3588/1/sub", "quality": None,
         "fansub": "ZokoAnime", "audio": "Sub"},
        {"url": "https://zokoanime.video/stream/mal/3588/1/dub?s=backup", "quality": None,
         "fansub": "ZokoAnime", "audio": "Dub"}]


def test_search_prefers_aniwatch_titles_and_removes_case_insensitive_duplicates(bridge):
    aniwatch = [{"title": "Solo Leveling Season 2", "session": "aw-1602-x"}]
    kaas = [{"title": "solo leveling season 2", "session": "x"}, {"title": "Other", "session": "other"}]
    assert bridge.merge_cards(aniwatch, kaas) == [aniwatch[0], kaas[1]]


def test_search_hides_legacy_kaa_cards_when_aniwatch_has_results(bridge):
    aniwatch = [{"title": "Solo Leveling Season 2", "session": "aw-1602-x"},
                {"title": "solo leveling season 2", "session": "aw-1602-y"}]
    kaas = [{"title": "Solo Leveling Season 2 (Dub)", "session": "legacy-dub"}]
    assert bridge.search_cards(aniwatch, kaas) == [aniwatch[0]]
    assert bridge.search_cards([], kaas) == kaas


async def test_blogger_410_and_missing_stream_data_are_rejected(bridge, monkeypatch):
    async def dead(url):
        return 200, "<html>We're Sorry! Error Code: 410. The file was removed.</html>"

    monkeypatch.setattr(bridge, "fetch_player_text", dead)
    assert await bridge.player_playable("https://www.blogger.com/video.g?token=" + "a" * 30) is False

    async def empty(url):
        return 200, "<html>not a player</html>"

    monkeypatch.setattr(bridge, "fetch_player_text", empty)
    assert await bridge.player_playable("https://www.blogger.com/video.g?token=" + "a" * 30) is False

    async def alive(url):
        return 200, "<html>streamingData videoplayback</html>"

    monkeypatch.setattr(bridge, "fetch_player_text", alive)
    assert await bridge.player_playable("https://www.blogger.com/video.g?token=" + "a" * 30) is True


def test_kaa_v3_catalogue_episodes_and_sessions(bridge):
    cards = bridge.parse_kaa_cards({"result": [{"slug": "solo-leveling", "title": "Solo Leveling",
        "title_en": "Solo Leveling", "year": 2024, "type": "tv", "poster": {"hq": "abc/def"}}]})
    assert cards == [{"id": None, "session": "kaa-solo-leveling", "title": "Solo Leveling",
                      "year": 2024, "type": "TV", "poster": "https://kaa.lt/image/poster/abc/def.webp"}]
    assert bridge.kaa_anime("kaa-solo-leveling") == "solo-leveling"
    episodes = bridge.parse_kaa_episodes({"result": [
        {"episode_number": 2, "slug": "second", "title": "Second", "thumbnail": {"hq": "t2"}},
        {"episode_number": 1, "slug": "first", "title": "", "thumbnail": None},
        {"episode_number": "3", "slug": "bad"}]}, "solo-leveling")
    assert [(e["number"], e["title"], e["session"]) for e in episodes] == [
        (1, "Episode 1", "kaa-solo-leveling-ep-1-first"),
        (2, "Second", "kaa-solo-leveling-ep-2-second")]
    assert bridge.kaa_episode("kaa-solo-leveling-ep-2-second") == ("solo-leveling", 2, "second")


def test_stream_hosts_are_narrow_and_ignore_unlisted_mega_hosts(bridge):
    assert bridge.kaa_stream_url("https://st1.cdn.xyz/a.ts") == "https://st1.cdn.xyz/a.ts"
    assert bridge.kaa_stream_url("https://st1.a.b.xyz/a.ts") is None
    assert bridge.kaa_stream_url("https://st1.cdn.example/a.ts") is None
    mega = "https://fetch.nexabloom.top/anime/" + "a" * 32 + "/" + "b" * 32 + "/master.m3u8"
    assert bridge.kaa_stream_url(mega) == mega
    evil = "https://evil.example/anime/" + "a" * 32 + "/" + "b" * 32 + "/master.m3u8"
    assert bridge.kaa_stream_url(evil) is None


def test_safe_redirects_recheck_each_hop(bridge, monkeypatch):
    async def public(host):
        return None

    monkeypatch.setattr(bridge, "_require_public_host", public)

    class Reply:
        def __init__(self, status, location=None):
            self.status_code = status
            self.headers = {"location": location} if location else {}

    class FakeClient:
        def __init__(self, replies):
            self.replies = list(replies)
            self.urls = []

        async def get(self, url, follow_redirects=False, **kwargs):
            assert follow_redirects is False
            self.urls.append(url)
            return self.replies.pop(0)

    allowed = FakeClient([Reply(302, "https://kaa.si/b"), Reply(200)])
    assert bridge.asyncio.run(bridge._safe_request(
        allowed, "GET", "https://kaa.lt/a", bridge.kaa_page_url)).status_code == 200
    assert allowed.urls == ["https://kaa.lt/a", "https://kaa.si/b"]

    blocked = FakeClient([Reply(302, "https://evil.example/b"), Reply(200)])
    with pytest.raises(ValueError):
        bridge.asyncio.run(bridge._safe_request(
            blocked, "GET", "https://kaa.lt/a", bridge.kaa_page_url))
    assert blocked.urls == ["https://kaa.lt/a"]


def test_private_redirect_targets_are_refused(bridge, monkeypatch):
    async def only_fixed_public(host):
        if host != "hls.krussdomi.com":
            raise ValueError("not public")

    monkeypatch.setattr(bridge, "_require_public_host", only_fixed_public)

    class Reply:
        def __init__(self, status, location=None):
            self.status_code = status
            self.headers = {"location": location} if location else {}

    class FakeClient:
        async def get(self, url, follow_redirects=False, **kwargs):
            return Reply(302, "https://st1.evil.xyz/seg.ts")

    with pytest.raises(ValueError):
        bridge.asyncio.run(bridge._safe_request(
            FakeClient(), "GET", "https://hls.krussdomi.com/a.m3u8", bridge.kaa_stream_url))


def test_bridge_never_follows_redirects_automatically(bridge):
    source = (ROOT / "services" / "anime-bridge" / "main.py").read_text(encoding="utf-8")
    assert "follow_redirects=True" not in source
    assert "allow_redirects=True" not in source


def test_cat_player_extracts_signed_hls_and_rewrites_playlists(bridge):
    props = {"manifest": [0, "https://hls.krussdomi.com/manifest/abc/master.m3u8"],
             "subtitles": [1, [{"src": [0, "https://subst.krussdomi.com/en.vtt"],
                                 "name": [0, "English"], "language": [0, "en"]}]]}
    page = f'<astro-island props="{bridge.html.escape(bridge.json.dumps(props))}"></astro-island>'
    manifest, subtitles = bridge.parse_cat_player(page)
    assert manifest == "https://hls.krussdomi.com/manifest/abc/master.m3u8"
    assert subtitles == [{"label": "English", "lang": "en", "url": "https://subst.krussdomi.com/en.vtt"}]
    token = bridge.sign_stream(manifest)
    assert bridge.verify_stream(token) == manifest
    assert bridge.verify_stream(token + "x") is None
    rewritten = bridge.rewrite_playlist("#EXTM3U\n//st1.cdn.xyz/a.ts\n", manifest)
    assert "?u=" in rewritten and "//st1.cdn.xyz" not in rewritten


def zoko_blob(data):
    raw = json.dumps(data).encode()
    key = b"otaku-embed-v1"
    return base64.b64encode(bytes(value ^ key[index % len(key)]
                                  for index, value in enumerate(raw))).decode()


def test_zoko_player_extracts_hls_and_subtitles(bridge):
    blob = zoko_blob({
        "src": "https://hls.dramahot.top/p/a/b/c/d/master.m3u8?v=1",
        "subtitles": [{"src": "https://hls.dramahot.top/p/en.vtt",
                       "label": "English", "lang": "en"}]})
    page = f'<script>window.__P="{blob}"</script>'
    manifest, subtitles = bridge.parse_zoko_player(page)
    assert manifest == "https://hls.dramahot.top/p/a/b/c/d/master.m3u8?v=1"
    assert subtitles == [{"label": "English", "lang": "en",
                          "url": "https://hls.dramahot.top/p/en.vtt"}]
    token = bridge.sign_stream(manifest)
    assert bridge.verify_stream(token) == manifest
    segment = "https://hls1.drama1.cfd/s/a/b/c/d/1080/seg_00000.ts.jpg"
    assert bridge.rewrite_playlist("#EXTM3U\n" + segment + "\n", manifest).count("?u=") == 1


def test_zoko_hls_source_returns_bridge_signed_stream(bridge, monkeypatch):
    blob = zoko_blob({"src": "https://hls.dramahot.top/p/a/b/c/d/master.m3u8",
                      "subtitles": []})
    page = f'<script>window.__P="{blob}"</script>'

    async def fake_player(url):
        assert url == "https://zokoanime.video/stream/mal/3588/1/sub"
        return 200, page

    monkeypatch.setattr(bridge, "fetch_zoko_player", fake_player)
    source = bridge.asyncio.run(bridge.zoko_hls_source(
        "https://zokoanime.video/stream/mal/3588/1/sub"))
    assert source["kind"] == "hls" and source["fansub"] == "ZokoAnime"
    assert source["audio"] == "Sub" and source["subtitles"] == []
    assert bridge.verify_stream(source["url"].removeprefix(bridge.STREAM_PREFIX)) == \
        "https://hls.dramahot.top/p/a/b/c/d/master.m3u8"


MEGA_ENC = (
    "wdeBruh3qqn_i5wUNnyaPcXqidp1UWP84FfPHzGyKXASj_j_yOkWz_y3JEYRL9zEydkua9Tuz7i5"
    "Ini3L1lWcHmIHc0oTo6Qgki8mjWAQb1U1TnTNc25raAPuJ3TBgtV-065W1L-MRM_0qk5LDaf0xHi"
    "8SmTLxPDzX_QOTveRr8")


def test_megaplay_payload_decrypts_to_an_allowlisted_hls_manifest(bridge):
    payload = bridge.decrypt_mega_sources(MEGA_ENC)
    assert payload == {
        "file": "https://fetch.nexabloom.top/anime/" + "a" * 32 + "/" + "b" * 32
                + "/master.m3u8"}
    manifest = bridge.kaa_stream_url(payload["file"])
    assert manifest == payload["file"]
    assert bridge.verify_stream(bridge.sign_stream(manifest)) == manifest


def test_megaplay_hls_source_returns_bridge_signed_stream(bridge, monkeypatch):
    manifest = "https://fetch.nexabloom.top/anime/" + "a" * 32 + "/" + "b" * 32 \
               + "/master.m3u8"
    subtitle = "https://p4f9j.distantdaydreams.org/anime/" + "a" * 32 + "/" + "b" * 32 \
               + "/subtitles/" + "c" * 32 + ".vtt"

    async def fake_sources(url):
        assert url == "https://megaplay.buzz/stream/s-2/94554/sub"
        return manifest, [{"label": "English", "lang": "en", "url": subtitle}]

    monkeypatch.setattr(bridge, "fetch_mega_sources", fake_sources)
    source = bridge.asyncio.run(bridge.mega_hls_source(
        "https://megaplay.buzz/stream/s-2/94554/sub"))
    assert source["kind"] == "hls" and source["fansub"] == "MegaPlay"
    assert source["audio"] == "Sub"
    assert bridge.verify_stream(source["url"].removeprefix(bridge.STREAM_PREFIX)) == manifest
    assert bridge.verify_stream(source["subtitles"][0]["url"].removeprefix(
        bridge.STREAM_PREFIX)) == subtitle


def test_kaa_card_matching_prefers_the_exact_title(bridge):
    rows = [{"title": "Solo Leveling: How to Get Stronger"},
            {"title": "Solo Leveling"}]
    assert bridge.match_kaa_card(rows, "Solo Leveling") is rows[1]
    assert bridge.match_kaa_card(rows, "Solo Leveling: How to Get Stronger") is rows[0]
    assert bridge.match_kaa_card([], "Solo Leveling") is None


def test_kaa_card_matching_ignores_part_numbers(bridge):
    rows = [{"title": "JoJo's Bizarre Adventure: Golden Wind"},
            {"title": "JoJo's Bizarre Adventure: Diamond is Unbreakable"}]
    assert bridge.title_queries("JoJo's Bizarre Adventure Part 5: Golden Wind") == [
        "JoJo's Bizarre Adventure Part 5: Golden Wind", "Golden Wind"]
    assert bridge.match_kaa_card(
        rows, "JoJo's Bizarre Adventure Part 5: Golden Wind") is rows[0]


def test_aniwatch_source_falls_back_to_matching_kaa_episode(bridge, monkeypatch):
    async def fake_aniwatch_html(path):
        return DETAILS

    async def fake_aniwatch_json(path):
        assert path == "/api/theme/episode/list/1602"
        return EPISODES

    async def fake_kaa_json(path, params=None, payload=None):
        if path == "/api/fsearch":
            assert payload == {"query": "Solo Leveling Season 2", "page": 1}
            return {"result": [{"slug": "solo-leveling-season-2", "title": "Solo Leveling Season 2",
                                "title_en": "Solo Leveling Season 2", "poster": {"hq": "poster"}}]}
        if path == "/api/show/solo-leveling-season-2/episodes":
            return {"result": [{"episode_number": 2, "slug": "second", "title": "Second"}], "pages": 1}
        if path == "/api/show/solo-leveling-season-2/episode/ep-2-second":
            return {"language": "ja-JP", "servers": [{"src": "cat"}]}
        raise AssertionError(path)

    async def fake_hls(payload):
        assert payload == {"language": "ja-JP", "servers": [{"src": "cat"}]}
        return {"url": "kaa-hls:" + "A" * 40 + "." + "B" * 43, "kind": "hls"}

    monkeypatch.setattr(bridge, "fetch_aniwatch_html", fake_aniwatch_html)
    monkeypatch.setattr(bridge, "fetch_aniwatch_json", fake_aniwatch_json)
    monkeypatch.setattr(bridge, "fetch_kaa_json", fake_kaa_json)
    monkeypatch.setattr(bridge, "kaa_hls_source", fake_hls)
    source = bridge.asyncio.run(bridge.aniwatch_kaa_source(1602, "solo-leveling-season-2-1602", 19135))
    assert source == {"url": "kaa-hls:" + "A" * 40 + "." + "B" * 43, "kind": "hls"}


def test_aniwatch_without_a_kaa_match_never_returns_a_legacy_player(bridge, monkeypatch):
    async def no_match(*args):
        return None

    monkeypatch.setattr(bridge, "aniwatch_kaa_source", no_match)
    monkeypatch.setattr(bridge, "aniwatch_zoko_source", no_match)
    monkeypatch.setattr(bridge, "aniwatch_mega_source", no_match)
    with pytest.raises(bridge.HTTPException) as exc:
        bridge.asyncio.run(bridge.sources("aw-1602-solo-leveling-season-2-1602", "aw-ep-19134"))
    assert exc.value.status_code == 502
    assert "updated stream" in exc.value.detail


def test_aniwatch_falls_back_to_zoko_hls(bridge, monkeypatch):
    async def no_match(*args):
        return None

    async def zoko(episode_id):
        assert episode_id == 19134
        return {"url": "kaa-hls:" + "A" * 40 + "." + "B" * 43, "kind": "hls"}

    monkeypatch.setattr(bridge, "aniwatch_kaa_source", no_match)
    monkeypatch.setattr(bridge, "aniwatch_zoko_source", zoko)
    assert bridge.asyncio.run(bridge.sources(
        "aw-1602-solo-leveling-season-2-1602", "aw-ep-19134")) == [
        {"url": "kaa-hls:" + "A" * 40 + "." + "B" * 43, "kind": "hls"}]


def test_aniwatch_falls_back_to_megaplay_hls(bridge, monkeypatch):
    async def no_match(*args):
        return None

    async def mega(episode_id):
        assert episode_id == 22442
        return {"url": "kaa-hls:" + "A" * 40 + "." + "B" * 43, "kind": "hls"}

    monkeypatch.setattr(bridge, "aniwatch_kaa_source", no_match)
    monkeypatch.setattr(bridge, "aniwatch_zoko_source", no_match)
    monkeypatch.setattr(bridge, "aniwatch_mega_source", mega)
    assert bridge.asyncio.run(bridge.sources(
        "aw-1879-one-piece-wano-kuni-sp-1879", "aw-ep-22442")) == [
        {"url": "kaa-hls:" + "A" * 40 + "." + "B" * 43, "kind": "hls"}]


def test_kaa_without_a_player_falls_back_to_the_aniwatch_episode(bridge, monkeypatch):
    async def fake_json(path, params=None, payload=None):
        assert path == "/api/show/solo-leveling/episode/ep-1-first"
        return {"language": "ja-JP", "servers": []}

    async def no_hls(payload):
        return None

    async def fallback(show, number):
        assert show == "solo-leveling" and number == 1
        return {"url": "kaa-hls:" + "A" * 40 + "." + "B" * 43, "kind": "hls"}

    monkeypatch.setattr(bridge, "fetch_kaa_json", fake_json)
    monkeypatch.setattr(bridge, "kaa_hls_source", no_hls)
    monkeypatch.setattr(bridge, "kaa_aniwatch_source", fallback)
    assert bridge.asyncio.run(bridge.sources(
        "kaa-solo-leveling", "kaa-solo-leveling-ep-1-first")) == [
        {"url": "kaa-hls:" + "A" * 40 + "." + "B" * 43, "kind": "hls"}]


def test_kaa_show_resolves_to_the_same_aniwatch_episode(bridge, monkeypatch):
    async def fake_kaa(path, params=None, payload=None):
        assert path == "/api/show/jojos-bizarre-adventure-golden-wind-c5a8"
        return {"title_en": "JoJo's Bizarre Adventure: Golden Wind"}

    async def fake_aniwatch(path, params=None):
        assert path == "/api/theme/episode/list/2212"
        return {"html": '''<a class="ep-item" data-number="5" data-id="2090">
            <div class="ep-name">Fifth</div></a>'''}

    async def fake_html(path, params=None):
        assert path == "/browse"
        if params["keyword"] == "JoJo's Bizarre Adventure: Golden Wind":
            return ""
        assert params["keyword"] == "Golden Wind"
        return '''<div class="flw-item"><a class="film-poster-ahref" data-id="2212"
            href="https://aniwatchtv.ws/jojos-bizarre-adventure-part-5-golden-wind-2212"></a>
            <div class="film-name"><a href="x" title="JoJo's Bizarre Adventure Part 5: Golden Wind">
            JoJo's Bizarre Adventure Part 5: Golden Wind</a></div></div>'''

    async def fake_zoko(episode_id):
        assert episode_id == 2090
        return {"url": "kaa-hls:" + "C" * 40 + "." + "D" * 43, "kind": "hls"}

    monkeypatch.setattr(bridge, "fetch_kaa_json", fake_kaa)
    monkeypatch.setattr(bridge, "fetch_aniwatch_json", fake_aniwatch)
    monkeypatch.setattr(bridge, "fetch_aniwatch_html", fake_html)
    monkeypatch.setattr(bridge, "aniwatch_zoko_source", fake_zoko)
    assert bridge.asyncio.run(bridge.kaa_aniwatch_source(
        "jojos-bizarre-adventure-golden-wind-c5a8", 5)) == {
        "url": "kaa-hls:" + "C" * 40 + "." + "D" * 43, "kind": "hls"}


def test_legacy_kaa_sessions_are_refused_instead_of_using_the_old_player(bridge):
    with pytest.raises(bridge.HTTPException) as exc:
        bridge.asyncio.run(bridge.sources("abc12345", "one-piece-episode-9-english-subbed"))
    assert exc.value.status_code == 410
    assert "outdated" in exc.value.detail


def test_kaa_episodes_follow_the_listed_locale_so_donghua_loads(bridge, monkeypatch):
    async def fake_kaa(path, params=None, payload=None):
        if path == "/api/show/douluo-dalu":
            return {"title_en": "Douluo Dalu", "locales": ["zh-CN"]}
        assert path == "/api/show/douluo-dalu/episodes"
        assert params["lang"] == "zh-CN"
        return {"result": [{"episode_number": 1, "slug": "first", "title": "First"}],
                "pages": [{"number": 1}]}

    monkeypatch.setattr(bridge, "fetch_kaa_json", fake_kaa)
    data = bridge.asyncio.run(bridge.episodes("kaa-douluo-dalu"))
    assert [(episode["number"], episode["session"]) for episode in data["episodes"]] == [
        (1, "kaa-douluo-dalu-ep-1-first")]


def test_kaa_long_series_combines_every_page_when_all_is_requested(bridge, monkeypatch):
    pages = {1: [1, 2], 2: [3, 4], 3: [5, 5]}

    async def fake_kaa(path, params=None, payload=None):
        if path == "/api/show/one-piece":
            return {"title_en": "One Piece", "locales": ["ja-JP"]}
        assert path == "/api/show/one-piece/episodes"
        return {"result": [{"episode_number": number, "slug": f"ep-{number}", "title": ""}
                           for number in pages[params["page"]]],
                "pages": [{"number": 1}, {"number": 2}, {"number": 3}]}

    monkeypatch.setattr(bridge, "fetch_kaa_json", fake_kaa)
    data = bridge.asyncio.run(bridge.episodes("kaa-one-piece", full=True))
    assert [episode["number"] for episode in data["episodes"]] == [1, 2, 3, 4, 5]
    assert data["last_page"] == 1

