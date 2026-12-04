"""YouTube Data API v3 lookups for the panel.

The server only looks up video ids/search results. The panel embeds the privacy-enhanced
player itself; API keys never leave the server."""
from __future__ import annotations

import re

import httpx

from .egress import EgressClient
from .llm.router import LLMRouter
from .llm.types import Message

SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
TEXT = re.compile(r"[\x00-\x1f\x7f]+")
CACHE_MAX = 500   # each search costs API quota, so answers are remembered until the server restarts


class YouTubeError(Exception):
    """A message that is safe to show in the panel."""


def _clean(text: object, limit: int) -> str:
    return TEXT.sub(" ", str(text or "")).strip()[:limit]


class YouTubeVideos:
    def __init__(self, api_key: str, http: EgressClient, router: LLMRouter | None = None):
        self._key, self._http = api_key, http
        self._router = router
        self._cache: dict[tuple[str, str], str | None] = {}
        self._search_cache: dict[tuple[str, str], list[dict]] = {}
        self._ai_query_cache: dict[str, str] = {}

    @property
    def configured(self) -> bool:
        return bool(self._key)

    async def _enhance_query_with_ai(self, title: str, artist: str) -> str:
        """Use LLM to generate an optimized YouTube search query for a music video."""
        if not self._router:
            return f"{artist} {title} official video".strip()
        cache_key = f"{artist}|{title}".casefold()
        if cache_key in self._ai_query_cache:
            return self._ai_query_cache[cache_key]
        prompt = (
            f"Generate a concise YouTube search query (max 100 chars) to find the OFFICIAL music video "
            f"for this song. Prioritize: official artist channel, Vevo, official audio, high quality. "
            f"Exclude: covers, remixes, lyrics videos, live versions, karaoke, reactions.\n\n"
            f"Song: {title}\nArtist: {artist}\n\nQuery:"
        )
        try:
            resp = await self._router.complete(
                "You are a music video search expert. Return only the search query, nothing else.",
                [Message(role="user", text=prompt)],
                []
            )
            query = _clean(resp.text, 100)
            if query:
                self._ai_query_cache[cache_key] = query
                return query
        except Exception:
            pass
        return f"{artist} {title} official video".strip()

    async def find(self, title: str, artist: str) -> str | None:
        slot = (title.casefold(), artist.casefold())
        if slot in self._cache:
            return self._cache[slot]
        # Use AI-enhanced query if router available
        query = await self._enhance_query_with_ai(title, artist)
        try:
            r = await self._http.get(SEARCH_URL, headers={"X-Goog-Api-Key": self._key}, params={
                "part": "snippet", "type": "video", "videoEmbeddable": "true", "videoSyndicated": "true",
                "safeSearch": "moderate", "maxResults": 1, "q": query})
            if r.status_code != 200:
                raise YouTubeError("YouTube refused the search. Check YOUTUBE_API_KEY and today's quota.")
            data = r.json()
        except (httpx.HTTPError, ValueError):
            raise YouTubeError("YouTube could not be reached.") from None
        items = data.get("items") if isinstance(data, dict) else None
        first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        ident = first.get("id") if isinstance(first.get("id"), dict) else {}
        video = ident.get("videoId")
        video = video if isinstance(video, str) and VIDEO_ID.fullmatch(video) else None
        if len(self._cache) >= CACHE_MAX:
            self._cache.pop(next(iter(self._cache)))
        self._cache[slot] = video
        return video

    async def search(self, query: str, limit: int = 12) -> list[dict]:
        """Search embeddable videos for the Media tab. Only plain text and validated ids are returned."""
        query = _clean(query, 120)
        if not query:
            return []
        count = max(1, min(limit, 12))
        slot = (query.casefold(), str(count))
        if slot in self._search_cache:
            return [dict(item) for item in self._search_cache[slot]]
        try:
            r = await self._http.get(SEARCH_URL, headers={"X-Goog-Api-Key": self._key}, params={
                "part": "snippet", "type": "video", "videoEmbeddable": "true", "videoSyndicated": "true",
                "safeSearch": "moderate", "maxResults": count, "q": query})
            if r.status_code != 200:
                raise YouTubeError("YouTube refused the search. Check YOUTUBE_API_KEY and today's quota.")
            data = r.json()
        except (httpx.HTTPError, ValueError):
            raise YouTubeError("YouTube could not be reached.") from None
        items = data.get("items") if isinstance(data, dict) else None
        results: list[dict] = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            ident = item.get("id") if isinstance(item.get("id"), dict) else {}
            video = ident.get("videoId")
            if not isinstance(video, str) or not VIDEO_ID.fullmatch(video):
                continue
            snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
            results.append({"video": video, "title": _clean(snippet.get("title"), 120),
                            "channel": _clean(snippet.get("channelTitle"), 80),
                            "description": _clean(snippet.get("description"), 240)})
        if len(self._search_cache) >= CACHE_MAX:
            self._search_cache.pop(next(iter(self._search_cache)))
        self._search_cache[slot] = [dict(item) for item in results]
        return [dict(item) for item in results]
