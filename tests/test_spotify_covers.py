"""Playlist covers from Spotify's other image servers."""
import pytest

from eden import music
from eden.config import ALLOWED_HOSTS

from .test_spotify_panel import login, panel  # noqa: F401  (panel is a fixture)

HEX = "ab67706c0000da84" + "0" * 24


@pytest.mark.parametrize("url", [
    f"https://image-cdn-ak.spotifycdn.com/image/{HEX}",
    f"https://image-cdn-fa.spotifycdn.com/image/{HEX}",
    "https://thisis-images.scdn.co/37i9dQZF1DZ06evO05tE88-default.jpg",
    "https://charts-images.scdn.co/assets/locale_en/regional/daily/region_ng_default.jpg",
])
def test_covers_from_spotify_image_servers_are_kept_as_references(url):
    ref = music.art_id([{"url": url, "width": None}])
    assert ref and ref.startswith("c:") and music.cover_url(ref) == url


@pytest.mark.parametrize("url", [
    "https://evil.example/image/x", "https://evil.spotifycdn.com/image/x",
    "http://image-cdn-ak.spotifycdn.com/image/x", "https://image-cdn-ak.spotifycdn.com:444/image/x",
    "https://u@image-cdn-ak.spotifycdn.com/image/x", "https://image-cdn-ak.spotifycdn.com/../x",
    "https://image-cdn-ak.spotifycdn.com/image/%2e%2e", "https://image-cdn-ak.spotifycdn.com/image/x?u=1",
    "https://image-cdn-ak.spotifycdn.com/",
])
def test_other_addresses_are_still_refused(url):
    assert music.art_id([{"url": url}]) is None


def test_every_cover_host_is_allowed_out():
    assert music.COVER_HOSTS <= ALLOWED_HOSTS


def test_the_art_endpoint_fetches_only_listed_hosts(panel):  # noqa: F811
    client, _, fake = panel()
    login(client)
    assert client.get(f"/api/spotify/art/c:evil.example:image/{HEX}").status_code == 404
    assert client.get("/api/spotify/art/c:api.spotify.com:v1/me").status_code == 404
    assert not [e for e in fake.log if e[1] in {"evil.example", "api.spotify.com"}]
    client.get(f"/api/spotify/art/c:image-cdn-ak.spotifycdn.com:image/{HEX}")
    assert [e[1:3] for e in fake.log] == [("image-cdn-ak.spotifycdn.com", f"/image/{HEX}")]
