"""Pure helpers for Spotify music intelligence (no network, no framework): cleaning untrusted text, shaping the
taste snapshot, and matching a proposed song to a real search result.

Song, artist and playlist names are written by strangers. Everything that leaves this module toward the model is
cleaned and length-limited, and it only ever travels as tool DATA, never inside the system prompt.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from urllib.parse import urlsplit

# What Eden asks Spotify for. Playback scopes were there from the start; the rest enable taste and playlists.
SCOPE_LIST = (
    "streaming",                      # the panel's Web Playback SDK becomes the Spotify device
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


# ------------------------------------------------------------------ panel player view
# Shaped for the admin panel's Spotify card (not for the model). Every outside string is cleaned and length-limited,
# and cover art is reduced to a safe reference: the server rebuilds Spotify's image URL itself, so a hostile
# response can never make Eden fetch an arbitrary address. Album covers are a bare 40-hex id; playlist mosaics
# are "m<size>:<hex>" because Spotify serves them from mosaic.scdn.co/<size>/<hex>.
log = logging.getLogger(__name__)
ART_ID = re.compile(r"^[0-9a-f]{40}$")
MOSAIC_SIZES = ("60", "300", "640")
MOSAIC_ID = re.compile(r"^(?:[0-9a-f]{40}){1,16}$")
MOSAIC_REF = re.compile(r"^m(60|300|640):((?:[0-9a-f]{40}){1,16})$")
# Playlist covers also come from these Spotify image servers (uploaded pictures, mixes, "This Is", charts and so on).
# Their reference is "c:<host>:<path>": the host must be in this list and the path may only be plain segments.
COVER_HOSTS = frozenset({
    "image-cdn-ak.spotifycdn.com", "image-cdn-fa.spotifycdn.com", "pickasso.spotifycdn.com",
    "seed-mix-image.spotifycdn.com", "thisis-images.spotifycdn.com", "blend-playlist-covers.spotifycdn.com",
    "daylist.spotifycdn.com", "mixed-media-images.spotifycdn.com", "wrapped-images.spotifycdn.com",
    "thisis-images.scdn.co", "charts-images.scdn.co", "daily-mix.scdn.co", "dailymix-images.scdn.co",
    "newjams-images.scdn.co", "lineup-images.scdn.co", "seeded-session-images.scdn.co",
})
COVER_PATH = re.compile(r"^(?=.{1,300}$)[A-Za-z0-9_-][A-Za-z0-9._-]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$")
COVER_REF = re.compile(r"^c:([a-z0-9.-]+):(.+)$")


def cover_url(ref: str) -> str | None:
    """The image address for a "c:" reference, or None if the host or path is not acceptable."""
    m = COVER_REF.fullmatch(ref)
    if not m or m.group(1) not in COVER_HOSTS or not COVER_PATH.fullmatch(m.group(2)):
        return None
    return f"https://{m.group(1)}/{m.group(2)}"


TRACK_URI = re.compile(r"^spotify:track:[A-Za-z0-9]{22}$")
CONTEXT_URI = re.compile(r"^spotify:(playlist|album|artist):[A-Za-z0-9]{22}$")
PLAYLIST_ID = re.compile(r"^[A-Za-z0-9]{22}$")


def art_id(images) -> str | None:
    """A safe cover reference closest to 300 px wide, or None if Spotify gave us no usable image."""
    best, best_gap = None, None
    for im in images if isinstance(images, list) else []:
        if not isinstance(im, dict) or not isinstance(im.get("url"), str):
            continue
        parts = urlsplit(im["url"])
        segments = [p for p in parts.path.split("/") if p]
        ref = None
        if parts.scheme == "https" and parts.hostname == "i.scdn.co" \
                and len(segments) == 2 and segments[0] == "image" and ART_ID.match(segments[1]):
            ref = segments[1]
        elif parts.scheme == "https" and parts.hostname == "mosaic.scdn.co" \
                and len(segments) == 2 and segments[0] in MOSAIC_SIZES and MOSAIC_ID.match(segments[1]):
            ref = "m" + segments[0] + ":" + segments[1]
        elif parts.scheme == "https" and parts.netloc == parts.hostname and not parts.query and not parts.fragment:
            candidate = f"c:{parts.hostname}:{parts.path[1:]}"
            ref = candidate if cover_url(candidate) else None
        if ref is None:
            continue
        width = im.get("width") if isinstance(im.get("width"), int) else 300
        gap = abs(width - 300)
        if best_gap is None or gap < best_gap:
            best, best_gap = ref, gap
    return best


def _whole(value, default: int = 0, top: int = 10**9) -> int:
    return min(max(value, 0), top) if isinstance(value, int) and not isinstance(value, bool) else default


def shape_track_view(t) -> dict | None:
    """A song or podcast episode as the panel shows it."""
    if not isinstance(t, dict) or not clean(t.get("name")):
        return None
    uri = t.get("uri") if isinstance(t.get("uri"), str) and t["uri"].startswith("spotify:") else None
    album = t.get("album") if isinstance(t.get("album"), dict) else {}
    show = t.get("show") if isinstance(t.get("show"), dict) else {}
    by = ", ".join(artist_names(t)[:3]) or clean(show.get("publisher"), 60) or clean(show.get("name"), 60)
    return {"title": clean(t["name"], 80), "artist": by, "album": clean(album.get("name") or show.get("name"), 60),
            "uri": uri, "art": art_id(album.get("images") or t.get("images")),
            "duration_ms": _whole(t.get("duration_ms"))}


def shape_player(raw) -> dict:
    """GET /me/player -> what the panel's now-playing card needs."""
    raw = raw if isinstance(raw, dict) else {}
    dev = raw.get("device") if isinstance(raw.get("device"), dict) else {}
    vol = dev.get("volume_percent")
    return {"playing": shape_track_view(raw.get("item")), "is_playing": raw.get("is_playing") is True,
            "progress_ms": _whole(raw.get("progress_ms")),
            "volume": _whole(vol, top=100) if isinstance(vol, int) and not isinstance(vol, bool) else None,
            "device": clean(dev.get("name"), 40) or None, "shuffle": raw.get("shuffle_state") is True,
            "repeat": raw.get("repeat_state") if raw.get("repeat_state") in ("off", "context", "track") else "off"}


def shape_recent(raw, limit: int = 12) -> list[dict]:
    out, seen = [], set()
    for it in _items(raw):
        v = shape_track_view(it.get("track") if isinstance(it, dict) else None)
        if v and v["uri"] and v["uri"] not in seen:
            seen.add(v["uri"])
            out.append(v)
        if len(out) >= limit:
            break
    return out


_refused_hosts: set[str] = set()


def _note_refused(images) -> None:
    """Log (once each) the host of a cover Eden would not show, so a new Spotify image server can be spotted."""
    for im in images if isinstance(images, list) else []:
        url = im.get("url") if isinstance(im, dict) else None
        host = urlsplit(url).hostname if isinstance(url, str) else None
        if host and host not in _refused_hosts and len(_refused_hosts) < 50:
            _refused_hosts.add(host)
            log.warning("playlist cover not shown, image host or address not accepted: %s", clean(host, 100))


def shape_playlist(p) -> dict | None:
    """One of the person's playlists as the panel's cards show it. Covers only survive from Spotify's own hosts."""
    if not isinstance(p, dict):
        return None
    name, uri = clean(p.get("name"), 80), p.get("uri")
    if not name or not isinstance(uri, str) or not CONTEXT_URI.match(uri):
        return None
    counts = p.get("items") if isinstance(p.get("items"), dict) else p.get("tracks")
    total = counts.get("total") if isinstance(counts, dict) else None
    owner = p.get("owner") if isinstance(p.get("owner"), dict) else {}
    art = art_id(p.get("images"))
    if art is None:
        _note_refused(p.get("images"))
    pid = p.get("id") if isinstance(p.get("id"), str) and re.fullmatch(r"[A-Za-z0-9]{22}", p.get("id")) else None
    return {"id": pid, "name": name, "uri": uri, "tracks": _whole(total) if isinstance(total, int) else None,
            "owner": clean(owner.get("display_name"), 40), "art": art}
