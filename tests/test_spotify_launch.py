"""A music command with no Spotify app open asks the person's panel to open it, waits for a device, then plays."""
import httpx

from tests.test_spotify_music import FakeSpotify, connect
from eden.tools import spotify as sp


class AppStartsWhenAsked(FakeSpotify):
    """Spotify with no active device until `launches` says the panel opened the app. `app_ever_starts=False` never starts it."""

    def __init__(self, launches, app_ever_starts=True):
        super().__init__()
        self.launches, self.starts = launches, app_ever_starts

    def __call__(self, req: httpx.Request):
        if req.url.path == "/v1/me/player/devices":
            self.log.append(("GET", req.url.path, {}, None))
            up = self.launches and self.starts
            return httpx.Response(200, json={"devices": [{"id": "PC1", "is_active": False, "is_restricted": False}] if up else []})
        if req.url.path in ("/v1/me/player/play", "/v1/me/player/queue") and "device_id" not in req.url.params:
            self.log.append((req.method, req.url.path, dict(req.url.params), None))
            return httpx.Response(404, json={"error": {"reason": "NO_ACTIVE_DEVICE"}})
        return super().__call__(req)

    def sent(self, method, path):
        return [e for e in self.log if e[0] == method and e[1] == path]


def fast(monkeypatch):
    monkeypatch.setattr(sp, "LAUNCH_POLL_S", 0.0)
    monkeypatch.setattr(sp, "LAUNCH_WAIT_S", 0.2)


async def test_play_opens_the_app_waits_for_a_device_then_plays_on_it(gateway, services, owner, monkeypatch):
    fast(monkeypatch)
    launches = []
    fake = AppStartsWhenAsked(launches)
    connect(services, owner, fake)
    services.spotify.add_launcher(owner.id, lambda: launches.append(1))
    r = await gateway.invoke(owner, "spotify_play", {"query": "essence"}, channel="voice")
    assert r.status == "ok" and r.data == {"playing": "Essence", "by": "Wizkid"}
    assert launches == [1]
    plays = fake.sent("PUT", "/v1/me/player/play")
    assert "device_id" not in plays[0][2] and plays[-1][2]["device_id"] == "PC1"


async def test_resume_and_queue_also_open_the_app(gateway, services, owner, monkeypatch):
    fast(monkeypatch)
    launches = []
    fake = AppStartsWhenAsked(launches)
    connect(services, owner, fake)
    services.spotify.add_launcher(owner.id, lambda: launches.append(1))
    assert (await gateway.invoke(owner, "spotify_resume", {}, channel="voice")).status == "ok"
    assert (await gateway.invoke(owner, "spotify_queue", {"query": "essence"}, channel="voice")).status == "ok"
    assert len(launches) == 2
    assert fake.sent("POST", "/v1/me/player/queue")[-1][2]["device_id"] == "PC1"


async def test_with_no_open_panel_the_old_clear_message_comes_back(gateway, services, owner, monkeypatch):
    fast(monkeypatch)
    fake = AppStartsWhenAsked([])
    connect(services, owner, fake)
    r = await gateway.invoke(owner, "spotify_play", {"query": "essence"}, channel="voice")
    assert "No active Spotify device" in (r.data or {}).get("error", "")
    assert not fake.sent("GET", "/v1/me/player/devices")           # nothing to wait for, so no polling


async def test_typed_chat_records_the_request_but_does_not_wait(gateway, services, owner, monkeypatch):
    fast(monkeypatch)
    asked = []
    fake = AppStartsWhenAsked([])
    connect(services, owner, fake)
    services.spotify.add_launcher(owner.id, lambda: asked.append(True), live=False)
    r = await gateway.invoke(owner, "spotify_play", {"query": "essence"}, channel="text")
    assert asked == [True]                                          # the reply carries open_spotify, so the panel opens it
    assert "No active Spotify device" in (r.data or {}).get("error", "")
    assert not fake.sent("GET", "/v1/me/player/devices")


async def test_if_the_app_never_starts_the_command_gives_up_with_the_normal_message(gateway, services, owner, monkeypatch):
    fast(monkeypatch)
    launches = []
    connect(services, owner, AppStartsWhenAsked(launches, app_ever_starts=False))
    services.spotify.add_launcher(owner.id, lambda: launches.append(1))
    r = await gateway.invoke(owner, "spotify_play", {"query": "essence"}, channel="voice")
    assert launches == [1] and "No active Spotify device" in (r.data or {}).get("error", "")


async def test_a_removed_launcher_is_no_longer_asked(services, owner):
    connect(services, owner, FakeSpotify())
    asked = []
    remove = services.spotify.add_launcher(owner.id, lambda: asked.append(1))
    assert services.spotify.request_launch(owner.id) is True
    remove()
    assert services.spotify.request_launch(owner.id) is False and asked == [1]
