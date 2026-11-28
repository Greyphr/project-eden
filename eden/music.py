"""Pure helpers for Spotify music intelligence (no network, no framework): cleaning untrusted text, shaping the
taste snapshot, and matching a proposed song to a real search result.

Song, artist and playlist names are written by strangers. Everything that leaves this module toward the model is
cleaned and length-limited, and it only ever travels as tool DATA, never inside the system prompt.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter

# What Eden asks Spotify for. Playback scopes were there from the start; the rest enable taste and playlists.
SCOPE_LIST = (
    "user-read-playback-state", "user-modify-playback-state", "user-read-currently-playing",
    "user-top-read", "user-read-recently-played", "user-library-read",
    "playlist-read-private", "playlist-modify-private",
)
SCOPES = " ".join(SCOPE_LIST)

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def clean(value, limit: int = 80) -> str:
    """Make an outside string safe to hand to the model: no control characters or line breaks, collapsed
    whitespace, normalised, trimmed."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", _CONTROL.sub(" ", value))
    return " ".join(text.split())[:limit]


def missing_scopes(granted: str | None, required=SCOPE_LIST) -> list[str]:
    have = set((granted or "").split())
    return [s for s in required if s not in have]


def artist_names(item: dict) -> list[str]:
    return [n for a in (item or {}).get("artists", []) if isinstance(a, dict) and (n := clean(a.get("name"), 60))]


def shape_track(t) -> dict | None:
    if not isinstance(t, dict) or not t.get("name"):
        return None
    return {"title": clean(t["name"], 80), "artist": ", ".join(artist_names(t)[:3])}


def _items(raw) -> list:
    return raw.get("items", []) if isinstance(raw, dict) and isinstance(raw.get("items"), list) else []


def _tracks(raw, key: str | None = None, limit: int = 15) -> list[dict]:
    out, seen = [], set()
    for it in _items(raw):
        t = it.get(key) if key and isinstance(it, dict) else it
        s = shape_track(t)
        if s and (s["title"], s["artist"]) not in seen:
            seen.add((s["title"], s["artist"]))
            out.append(s)
        if len(out) >= limit:
            break
    return out


def _artists(raw, limit: int) -> list[str]:
    return [n for it in _items(raw)[:limit] if isinstance(it, dict) and (n := clean(it.get("name"), 60))]


def shape_taste(raw: dict) -> dict:
    """Turn the raw Spotify responses (any of which may be None if that call failed) into a compact snapshot."""
    genres = Counter()
    for key in ("artists_short", "artists_long"):
        for it in _items(raw.get(key)):
            for g in (it.get("genres") or [])[:5] if isinstance(it, dict) else []:
                if (g := clean(g, 40)):
                    genres[g] += 1
    playlists = [n for it in _items(raw.get("playlists")) if isinstance(it, dict) and (n := clean(it.get("name"), 60))][:20]
    out = {
        "top_artists_lately": _artists(raw.get("artists_short"), 10),
        "top_artists_all_time": _artists(raw.get("artists_long"), 15),
        "top_tracks_lately": _tracks(raw.get("tracks_short"), limit=10),
        "top_tracks_all_time": _tracks(raw.get("tracks_long"), limit=15),
        "recently_played": _tracks(raw.get("recent"), key="track", limit=15),
        "recently_saved": _tracks(raw.get("saved"), key="track", limit=15),
        "playlists": playlists,
        "favourite_genres": [g for g, _ in genres.most_common(8)],
    }
    out["unavailable"] = sorted(k for k, v in raw.items() if v is None)
    return out


def search_query(title: str, artist: str) -> str:
    """A fielded Spotify search. Quotes are stripped so a title cannot break out of the field filter."""
    t, a = clean(title, 100).replace('"', ""), clean(artist, 100).replace('"', "")
    return f'track:"{t}" artist:"{a}"' if a else f'track:"{t}"'


def _fold(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()))


def pick_track(items: list, title: str, artist: str) -> dict | None:
    """First search result whose artist matches the one asked for (and whose title is close). Returns None rather
    than a wrong song, so a made-up or misattributed track is reported as not found instead of being added."""
    want_t, want_a = _fold(title), _fold(artist)
    for it in items or []:
        if not isinstance(it, dict) or not it.get("uri", "").startswith("spotify:track:"):
            continue
        names = [_fold(n) for n in artist_names(it)]
        artist_ok = not want_a or any(want_a in n or n in want_a for n in names if n)
        got_t = _fold(it.get("name", ""))
        title_ok = bool(want_t) and (want_t in got_t or got_t in want_t)
        if artist_ok and title_ok:
            return it
    return None


def dedupe(seq: list[str]) -> list[str]:
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def shape_result(item, kind: str) -> dict | None:
    """One search hit, cleaned. Items without a real Spotify URI are dropped."""
    if not isinstance(item, dict):
        return None
    name, uri = clean(item.get("name"), 80), item.get("uri")
    if not name or not isinstance(uri, str) or not uri.startswith("spotify:"):
        return None
    out = {"name": name, "uri": uri}
    if kind in ("track", "album"):
        out["by"] = ", ".join(artist_names(item)[:3])
    if kind == "track" and isinstance(item.get("album"), dict):
        out["album"] = clean(item["album"].get("name"), 60)
    if kind == "playlist":
        out["by"] = clean((item.get("owner") or {}).get("display_name") if isinstance(item.get("owner"), dict) else "", 40)
    if kind == "artist":
        genres = [g for x in (item.get("genres") or [])[:3] if (g := clean(x, 30))]
        if genres:
            out["genres"] = genres
    return out


def parse_track_ref(text: str) -> tuple[str, str]:
    """'Stand by Me by Ben E. King' -> ('Stand by Me', 'Ben E. King'). Splits on the LAST ' by '. No ' by ' means
    a title only."""
    t = clean(text, 200)
    if " by " in t:
        title, artist = t.rsplit(" by ", 1)
        if title.strip() and artist.strip():
            return title.strip(), artist.strip()
    return t, ""
