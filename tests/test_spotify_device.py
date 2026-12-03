"""Playback is aimed at the panel's own Web Playback SDK device, not a separate Spotify app."""
from tests.test_spotify_music import FakeSpotify, connect


class RecordingSpotify(FakeSpotify):
    def sent(self, method, path):
        return [e for e in self.log if e[0] == method and e[1] == path]


async def test_playback_goes_to_the_panels_device(gateway, services, owner):
    fake = RecordingSpotify()
    connect(services, owner, fake)
    services.spotify.set_device(owner.id, "PANEL1")
    r = await gateway.invoke(owner, "spotify_play", {"query": "essence"}, channel="voice")
    assert r.status == "ok"
    assert fake.sent("PUT", "/v1/me/player/play")[-1][2]["device_id"] == "PANEL1"


async def test_resume_queue_pause_and_volume_also_target_the_panel(gateway, services, owner):
    fake = RecordingSpotify()
    connect(services, owner, fake)
    services.spotify.set_device(owner.id, "PANEL1")
    for name, args in (("spotify_resume", {}), ("spotify_queue", {"query": "essence"}),
                       ("spotify_pause", {}), ("spotify_volume", {"percent": 30})):
        assert (await gateway.invoke(owner, name, args, channel="voice")).status == "ok", name
    assert fake.sent("PUT", "/v1/me/player/play")[-1][2]["device_id"] == "PANEL1"
    assert fake.sent("POST", "/v1/me/player/queue")[-1][2]["device_id"] == "PANEL1"
    assert fake.sent("PUT", "/v1/me/player/pause")[-1][2]["device_id"] == "PANEL1"
    assert fake.sent("PUT", "/v1/me/player/volume")[-1][2]["device_id"] == "PANEL1"


async def test_without_a_panel_spotify_uses_whatever_device_is_active(gateway, services, owner):
    fake = RecordingSpotify()
    connect(services, owner, fake)
    assert (await gateway.invoke(owner, "spotify_resume", {}, channel="voice")).status == "ok"
    assert "device_id" not in fake.sent("PUT", "/v1/me/player/play")[-1][2]


async def test_disconnecting_forgets_the_panel_device(services, owner):
    connect(services, owner, FakeSpotify())
    services.spotify.set_device(owner.id, "PANEL1")
    assert services.spotify.device_id(owner.id) == "PANEL1"
    services.spotify.disconnect(owner.id)
    assert services.spotify.device_id(owner.id) is None
