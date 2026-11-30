"""Finds the YouTube video for a song (YouTube Data API v3), for the panel's full screen player.
The server only looks up the video id. The panel embeds the player itself, muted."""
from __future__ import annotations

import re

import httpx

from .egress import EgressClient

SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
CACHE_MAX = 500   # each search costs API quota, so answers are remembered until the server restarts


class YouTubeError(Exception):
    """A message that is safe to show in the panel."""


class YouTubeVideos:
    def __init__(self, api_key: str, http: EgressClient):
        self._key, self._http = api_key, http
        self._cache: dict[tuple[str, str], str | None] = {}

    @property
    def configured(self) -> bool:
        return bool(self._key)

    async def find(self, title: str, artist: str) -> str | None:
        slot = (title.casefold(), artist.casefold())
        if slot in self._cache:
            return self._cache[slot]
        try:
            r = await self._http.get(SEARCH_URL, headers={"X-Goog-Api-Key": self._key}, params={
                "part": "snippet", "type": "video", "videoEmbeddable": "true", "videoSyndicated": "true",
                "safeSearch": "moderate", "maxResults": 1, "q": f"{artist} {title} official video".strip()})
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
