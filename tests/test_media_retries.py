import logging

import httpx

from eden.anime import AnimeLibrary
from eden.manga import MangaLibrary


class FlakyHTTP:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def warnings(caplog, name):
    return [r for r in caplog.records if r.name == name and r.levelno >= logging.WARNING]


async def test_anime_bridge_retries_a_transient_connection_failure(monkeypatch, caplog):
    monkeypatch.setattr("eden.anime.RETRY_DELAY", 0)
    http = FlakyHTTP(httpx.ConnectError("temporary"),
                     httpx.Response(200, json={"results": [{"session": "abc12345", "title": "Solo Leveling"}]}))
    library = AnimeLibrary("https://kaa.lt", http, bridge_url="https://bridge.test")
    with caplog.at_level(logging.WARNING, logger="eden.anime"):
        rows = await library.search("solo")
    assert len(http.calls) == 2
    assert rows[0]["session"] == "abc12345" and rows[0]["title"] == "Solo Leveling"
    assert not warnings(caplog, "eden.anime")


async def test_manga_source_retries_a_transient_503(monkeypatch, caplog):
    monkeypatch.setattr("eden.manga.RETRY_DELAY", 0)
    page = ('<html><body><a href="/manga/solo-leveling/" title="Solo Leveling">'
            '<img data-src="https://imgsrv5.com/covers/solo.jpg"></a></body></html>')
    http = FlakyHTTP(httpx.Response(503, text="busy"), httpx.Response(200, text=page))
    library = MangaLibrary("https://www.mgeko.cc", http)
    with caplog.at_level(logging.WARNING, logger="eden.manga"):
        rows = await library.search("solo")
    assert len(http.calls) == 2
    assert rows[0]["slug"] == "solo-leveling" and rows[0]["title"] == "Solo Leveling"
    assert not warnings(caplog, "eden.manga")
