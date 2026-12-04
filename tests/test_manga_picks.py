import asyncio
import json
from types import SimpleNamespace

from eden import manga_picks


class FakeMemory:
    def relevant_facts(self, user_id, query, limit=15):
        return [SimpleNamespace(text="likes action manhwa")]


class FakeRouter:
    def __init__(self, titles):
        self.titles, self.prompt = titles, ""

    async def complete(self, system, messages, tools):
        self.prompt = messages[0].text
        return SimpleNamespace(text=json.dumps({"picks": [{"title": t, "reason": "you will like it"} for t in self.titles]}))


class FakeLibrary:
    def __init__(self, missing=()):
        self.missing = set(missing)

    async def search(self, query):
        if query in self.missing:
            return []
        return [{"slug": query.lower().replace(" ", "-"), "title": query}]


def run(coro):
    return asyncio.run(coro)


def test_up_to_twenty_picks_are_returned_and_extra_ones_are_asked_for():
    titles = [f"Series {n}" for n in range(28)]
    router = FakeRouter(titles)
    out = run(manga_picks.recommend(FakeMemory(), router, FakeLibrary(), 1, ["Followed One"], ["Read One"]))
    assert manga_picks.MAX_PICKS == 20 and len(out["results"]) == 20
    assert f"Pick {manga_picks.ASK_PICKS} manga." in router.prompt          # asks for extra to cover missing titles
    assert out["personal"] is True


def test_titles_missing_from_the_catalogue_or_already_followed_are_dropped():
    titles = ["Alpha", "Beta", "Followed One", "Gamma"]
    out = run(manga_picks.recommend(FakeMemory(), FakeRouter(titles), FakeLibrary(missing={"Beta"}), 1, ["Followed One"], []))
    assert [r["title"] for r in out["results"]] == ["Alpha", "Gamma"]
