"""The server half of the wake word: opening message, voice check from the pre-roll, devices, settings."""
import asyncio
import json
from array import array

import pytest

from eden.audio import BYTES_PER_SECOND, SpeechGate
from eden.config import Settings
from eden.db import Database
from eden.devices import DeviceStore
from eden.speaker import WAKE_TEMPLATES, wake_prompts
from eden.wake import (MAX_AUDIO_FRAME, WakeProtocolError, collect_wake_speech, consume_wake_log, read_wake_hello,
                       skip_frames)

FRAME = 640


def frame(level):
    return array("h", [level, -level] * (FRAME // 4)).tobytes()


def audio_msg(level):
    return {"type": "websocket.receive", "bytes": frame(level)}


def text_msg(obj):
    return {"type": "websocket.receive", "text": obj if isinstance(obj, str) else json.dumps(obj)}


BYE = {"type": "websocket.disconnect"}


class Feed:
    """A fake receive(): hands out the given messages (20 ms each on a fake clock), then the client leaves."""

    def __init__(self, msgs):
        self.msgs, self.t = list(msgs), 0.0

    def clock(self):
        return self.t

    async def receive(self):
        if not self.msgs:
            return BYE
        m = self.msgs.pop(0)
        if m.get("bytes") is not None:
            self.t += 0.02
        return m


def collect(feed, preroll=10, **kw):
    args = dict(need_s=2.0, min_s=1.0, grace_s=3.0, timeout_s=8.0, clock=feed.clock)
    args.update(kw)
    return collect_wake_speech(feed.receive, preroll, **args)


# ---------------------------------------------------------------- speech gate
def test_a_quiet_microphone_still_counts_as_speech():
    g = SpeechGate()
    assert [g.is_speech(20) for _ in range(5)] == [False] * 5
    assert g.is_speech(200)                            # the old fixed limit of 400 would have missed this voice


def test_loud_noise_floor_cannot_push_the_limit_above_the_old_one():
    g = SpeechGate()
    for _ in range(50):
        g.is_speech(2000)
    assert g.is_speech(2000) and not g.is_speech(300)


# ---------------------------------------------------------------- the opening message
async def test_hello_gives_the_preroll_length():
    assert await read_wake_hello(Feed([text_msg({"type": "wake", "preroll_frames": 100})]).receive) == 100


@pytest.mark.parametrize("bad", [{"type": "wake"}, {"type": "wake", "preroll_frames": -1}, {"type": "wake", "preroll_frames": 201},
                                 {"type": "wake", "preroll_frames": True}, {"type": "wake", "preroll_frames": "5"},
                                 {"type": "hi", "preroll_frames": 5}, "not json", "[1, 2]"])
async def test_a_bad_hello_is_refused(bad):
    with pytest.raises(WakeProtocolError):
        await read_wake_hello(Feed([text_msg(bad)]).receive)


async def test_hello_ends_quietly_if_the_client_leaves_or_stops():
    assert await read_wake_hello(Feed([BYE]).receive) is None
    assert await read_wake_hello(Feed([text_msg({"type": "stop"})]).receive) is None


async def test_no_hello_at_all_times_out():
    async def never():
        await asyncio.sleep(5)
    with pytest.raises(WakeProtocolError):
        await read_wake_hello(never, timeout_s=0.05)


async def test_logs_before_the_hello_are_skipped_not_refused():
    seen = []
    msgs = [text_msg({"type": "log", "text": "starting"}),
            text_msg({"type": "log", "text": "x" * 301}),
            text_msg({"type": "wake", "preroll_frames": 7})]
    assert await read_wake_hello(Feed(msgs).receive, on_log=seen.append) == 7
    assert seen == ["starting"]
    # The same lines are harmless even when no event sink is attached.
    msgs = [text_msg({"type": "log", "text": "starting"}), text_msg({"type": "wake", "preroll_frames": 7})]
    assert await read_wake_hello(Feed(msgs).receive) == 7


async def test_skip_frames_discards_the_preroll():
    f = Feed([audio_msg(1)] * 3 + [audio_msg(2)])
    assert await skip_frames(f.receive, 3) is True
    assert len(f.msgs) == 1
    assert await skip_frames(Feed([audio_msg(1), BYE]).receive, 3) is False


async def test_log_lines_do_not_count_as_audio_or_end_the_session():
    seen = []
    msgs = [text_msg({"type": "log", "text": "wake heard"}), audio_msg(1),
            text_msg({"type": "log", "text": "x" * 301}), audio_msg(2), audio_msg(3),
            text_msg({"type": "log", "text": 42}), audio_msg(4)]
    assert await skip_frames(Feed(msgs).receive, 3, on_log=seen.append) is True
    assert seen == ["wake heard"]                 # oversized and non-string lines are ignored, not fatal
    assert consume_wake_log(text_msg({"type": "log", "text": "no sink"})["text"]) is True
    assert consume_wake_log("not json", seen.append) is False


async def test_log_lines_never_break_the_speech_loop():
    seen = []
    msgs = [text_msg({"type": "log", "text": "checking"})] + [audio_msg(3000)] * 120
    got = await collect(Feed(msgs), preroll=0, on_log=seen.append)
    assert seen == ["checking"] and got.seconds >= 2.0

    def broken(_text):
        raise RuntimeError("publisher down")

    got = await collect(Feed([text_msg({"type": "log", "text": "still fine"})] + [audio_msg(3000)] * 120),
                        preroll=0, on_log=broken)
    assert got.seconds >= 2.0                     # a failing event sink cannot stop the audio check


# ---------------------------------------------------------------- the voice check audio
async def test_the_wake_phrase_in_the_preroll_counts_towards_the_check():
    # 0.5 s of quiet room, 1 s of speech (the wake phrase) in the pre-roll, then 1 s more after it
    msgs = [audio_msg(20)] * 25 + [audio_msg(3000)] * 50 + [audio_msg(3000)] * 50 + [audio_msg(20)] * 20
    got = await collect(Feed(msgs), preroll=75)
    assert got.seconds >= 2.0 and len(got.speech) == int(got.seconds * BYTES_PER_SECOND)
    assert all(f == frame(3000) for f in got.live_frames[:50])       # only audio AFTER the pre-roll is replayed to Gemini
    assert len(got.live_frames) <= 70


async def test_a_quiet_voice_is_heard():
    msgs = [audio_msg(20)] * 10 + [audio_msg(180)] * 120
    got = await collect(Feed(msgs), preroll=10)
    assert got.seconds >= 2.0


async def test_only_the_wake_word_then_silence_is_checked_after_the_grace_time():
    msgs = [audio_msg(20)] * 10 + [audio_msg(3000)] * 60 + [audio_msg(20)] * 300      # 1.2 s of speech, then quiet
    f = Feed(msgs)
    got = await collect(f, preroll=70)
    assert 1.0 <= got.seconds < 2.0 and f.t >= 3.0


async def test_too_little_speech_times_out():
    f = Feed([audio_msg(20)] * 2000)
    with pytest.raises(asyncio.TimeoutError):
        await collect(f, preroll=10, timeout_s=2.0)
    with pytest.raises(asyncio.TimeoutError):                       # half a second of speech is below the minimum
        await collect(Feed([audio_msg(20)] * 10 + [audio_msg(3000)] * 25 + [audio_msg(20)] * 2000), preroll=10, timeout_s=5.0)


async def test_client_leaving_or_stopping_during_the_check_returns_none():
    assert await collect(Feed([audio_msg(3000)] * 5 + [BYE])) is None
    assert await collect(Feed([audio_msg(3000)] * 5 + [text_msg({"type": "stop"})])) is None


async def test_oversized_frames_are_ignored():
    huge = {"type": "websocket.receive", "bytes": b"\x10\x27" * MAX_AUDIO_FRAME}
    msgs = [huge] * 5 + [audio_msg(3000)] * 120
    got = await collect(Feed(msgs), preroll=0)
    assert got.seconds >= 2.0 and all(len(f) == FRAME for f in got.live_frames)


# ---------------------------------------------------------------- devices
@pytest.fixture
def devices(tmp_path):
    db = Database(tmp_path / "d.sqlite3")
    with db.tx() as c:
        c.execute("INSERT INTO users (id,name,display_name,role,pass_hash,created_at) VALUES (1,'ada','Ada','owner','x',0)")
    return DeviceStore(db), db


def test_a_device_token_works_and_is_stored_only_as_a_hash(devices):
    store, db = devices
    dev, token = store.create(1, "desk-pc")
    assert token.startswith("edn_") and len(token) > 40
    assert store.authenticate(token) == dev
    with db.connect() as c:
        stored = " ".join(str(v) for row in c.execute("SELECT * FROM devices").fetchall() for v in tuple(row))
    assert token not in stored and token[4:] not in stored


@pytest.mark.parametrize("token", [None, "", "edn_", "edn_wrong", "x" * 300, "not_a_token_at_all_but_long_enough_1234567890"])
def test_wrong_tokens_are_refused(devices, token):
    store, _ = devices
    store.create(1, "desk-pc")
    assert store.authenticate(token) is None


def test_revoking_a_device_stops_it_and_names_are_unique(devices):
    store, _ = devices
    _, token = store.create(1, "desk-pc")
    with pytest.raises(ValueError):
        store.create(1, "DESK-PC")
    with pytest.raises(ValueError):
        store.create(1, "  ")
    assert store.revoke("desk-pc") and not store.revoke("desk-pc")
    assert store.authenticate(token) is None


def test_devices_are_listed_with_last_seen_and_go_when_the_person_goes(devices):
    store, db = devices
    _, token = store.create(1, "desk-pc")
    assert store.list_devices()[0]["last_seen"] is None
    store.authenticate(token)
    row = store.list_devices()[0]
    assert row["owner"] == "ada" and row["last_seen"] is not None
    with db.tx() as c:
        c.execute("DELETE FROM users WHERE id=1")
    assert store.authenticate(token) is None and store.list_devices() == []


# ---------------------------------------------------------------- settings and enrolment phrases
def test_wake_settings_have_safe_defaults_and_limits(monkeypatch):
    for k in ("WAKE_SAMPLES", "WAKE_MISMATCH", "WAKE_PHRASE"):
        monkeypatch.delenv(k, raising=False)
    s = Settings.load()
    assert (s.wake_samples, s.wake_mismatch, s.wake_phrase) == (0, "limited", "Hey Jarvis")
    monkeypatch.setenv("WAKE_MISMATCH", " IGNORE ")
    monkeypatch.setenv("WAKE_SAMPLES", "99")
    assert (Settings.load().wake_mismatch, Settings.load().wake_samples) == ("ignore", 5)
    monkeypatch.setenv("WAKE_MISMATCH", "let everyone in")
    monkeypatch.setenv("WAKE_SAMPLES", "-3")
    assert (Settings.load().wake_mismatch, Settings.load().wake_samples) == ("limited", 0)


def test_enrolment_includes_sentences_that_start_with_the_wake_phrase():
    got = wake_prompts("Hey Eden", 3)
    assert len(got) == len(set(got)) == 3 and all(p.startswith("Hey Eden") for p in got)
    assert wake_prompts("Hey Eden", 0) == [] and len(wake_prompts("Hey Eden", 99)) == len(WAKE_TEMPLATES)
    assert wake_prompts("Hey {x}", 1)[0].startswith("Hey {x}")      # a phrase with braces cannot break the template
    assert wake_prompts("   ", 1)[0].startswith("Hey Eden")
