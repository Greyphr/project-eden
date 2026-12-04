"""Playlist art refreshes itself in the background, without a user-facing button."""
from pathlib import Path

WEB = Path(__file__).parents[1] / "web"


def test_no_refresh_button_is_exposed():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "sp-playlists-refresh" not in html
    assert "Refresh art" not in html
    section = html.split('data-sec="playlists" hidden', 1)[1].split("</section>", 1)[0]
    assert '<div class="w-head"><h3>Your playlists</h3></div>' in section
    assert "onclick=" not in section


def test_art_stamp_busts_the_browser_cache():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "const SP_ART_REFRESH_MS = 15 * 60 * 1000;" in js
    assert "let spArtStamp = Date.now();" in js
    assert "'/api/spotify/art/' + id + '?v=' + spArtStamp" in js


def test_background_timer_is_started_and_cleaned_up():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "tick: null, artTimer: null, busy:" in js
    assert "sp.artTimer = setInterval(refreshPlaylistArt, SP_ART_REFRESH_MS);" in js
    assert "clearInterval(sp.artTimer);" in js
    assert "sp.timer = sp.tick = sp.artTimer = null;" in js
    assert "$('sp-playlists-refresh')" not in js


def test_refresh_bypasses_the_panel_fetch_cache_and_browser_art_cache():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "async function spFetch(key, path, force = false)" in js
    assert "if (!force && hit && Date.now() - spView.at[key] < SP_STALE_MS) return hit;" in js
    assert "spFetch('playlists', '/spotify/playlists', force)" in js

    fn = js.split("async function refreshPlaylistArt() {", 1)[1].split("\n  }", 1)[0]
    assert "if (!sp.allowed || !sp.connected) return;" in fn
    assert "spArtStamp = Date.now();" in fn
    assert "Promise.all([loadPlaylists('sp-playlists-row', 6, true), loadPlaylists('sp-playlists', 500, true)])" in fn
    assert "toast(" not in fn
    assert "disabled" not in fn
