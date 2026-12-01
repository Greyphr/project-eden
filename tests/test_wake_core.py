"""The wake-word program's logic (wake/wake_core.py): no microphone, speaker, model or network needed."""
import asyncio
import json
from array import array
from pathlib import Path

import pytest

from eden import audio
from wake import wake_core as w


def frame(level: int) -> bytes:
    return array("h", [level, -level] * (w.FRAME_SAMPLES // 2)).tobytes()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_preroll_keeps_only_the_most_recent_audio():
    p = w.PreRoll(seconds=0.1)                        # 5 frames of 20 ms
    for i in range(12):
        p.push(bytes([i]) * 4)
    assert [f[0] for f in p.frames()] == [7, 8, 9, 10, 11]
    p.clear()
    assert p.frames() == []


def test_batcher_makes_80ms_chunks():
    b = w.Batcher()
    assert [b.push(frame(1)) for _ in range(3)] == [None, None, None]
    assert len(b.push(frame(1))) == w.FRAME_BYTES * 4
    assert b.push(frame(1)) is None


def test_trigger_needs_the_threshold_and_stays_quiet_after_a_session():
    clock = Clock()
    t = w.Trigger(threshold=0.5, hits=2, clock=clock)
    assert [t.update(s) for s in (0.9, 0.1, 0.9, 0.9)] == [False, False, False, True]    # one noisy chunk is not enough
    t.block(2.0)
    assert t.update(0.99) is False and t.update(0.99) is False                           # cooling down
    clock.t = 2.5
    assert [t.update(0.99), t.update(0.99)] == [False, True]


def test_playback_pads_with_silence_and_reports_busy_with_a_tail():
    clock = Clock()
    p = w.PlaybackBuffer(tail_s=0.4, clock=clock)
    assert not p.busy() and p.pull(6) == b"\0" * 6
    p.push(b"\x01\x02\x03\x04")
    assert p.busy()
    assert p.pull(6) == b"\x01\x02\x03\x04\0\0"
    assert p.busy()                                   # the tail: the microphone must not hear the end of Eden's voice
    clock.t = 0.5
    assert not p.busy()
    p.push(b"\x09" * 10); p.flush()
    assert not p.busy() and p.pull(2) == b"\0\0"


def test_playback_never_splits_a_sample():
    p = w.PlaybackBuffer()
    p.push(b"\x01\x02\x03")
    assert p.pull(3) == b"\x01\x02"                   # an odd request is rounded down to whole samples


def test_idle_tracker_waits_longer_for_a_follow_up_than_for_a_missing_question():
    clock = Clock()
    i = w.IdleTracker(no_speech_s=10, idle_s=8, clock=clock)
    clock.t = 9
    assert not i.expired(False)
    clock.t = 10.5
    assert i.expired(False) and not i.expired(True)   # never while Eden is talking
    j = w.IdleTracker(no_speech_s=10, idle_s=8, clock=clock)
    clock.t = 11; j.user_spoke()
    clock.t = 18
    assert not j.expired(False)
    clock.t = 19.5
    assert j.expired(False)
    clock.t = 25; j.model_audio()
    clock.t = 30
    assert not j.expired(False)


def test_token_comes_from_file_then_environment_then_default_file(tmp_path, monkeypatch):
    tok = "edn_" + "a" * 40
    f = tmp_path / "t"
    f.write_text(tok + "\n")
    assert w.load_token({}, str(f)) == tok
    assert w.load_token({"EDEN_DEVICE_TOKEN": tok}) == tok
    home = tmp_path / "home"
    (home / ".eden-wake").mkdir(parents=True)
    (home / ".eden-wake" / "token").write_text(tok)
    assert w.load_token({"USERPROFILE": str(home)}) == tok
    with pytest.raises(SystemExit):
        w.load_token({"USERPROFILE": str(tmp_path / "empty")})
    with pytest.raises(SystemExit):
        w.load_token({"EDEN_DEVICE_TOKEN": "short"})
    with pytest.raises(SystemExit):
        w.load_token({}, str(tmp_path / "missing"))


def test_speech_gate_matches_the_servers():
    levels = [20, 20, 25, 200, 220, 30, 3000, 20, 500, 450, 20] * 3
    a, b = audio.SpeechGate(), w.SpeechGate()
    assert [a.is_speech(x) for x in levels] == [b.is_speech(x) for x in levels]


# ---------------------------------------------------------------- a whole session against a fake server
class FakeWS:
    def __init__(self):
        self.sent, self._q = [], asyncio.Queue()

    def feed(self, msg):
        self._q.put_nowait(msg)

    async def send(self, data):
        self.sent.append(data)

    def __aiter__(self):
        return self

    async def __anext__(self):
        m = await self._q.get()
        if m is None:
            raise StopAsyncIteration
        return m


def session(ws, mic, preroll=(), player=None, idle=None, **kw):
    return w.Session(ws, mic, list(preroll), player or w.PlaybackBuffer(tail_s=0), idle=idle or w.IdleTracker(5, 5),
                     log=kw.pop("log", lambda m: None), **kw)


async def test_session_sends_hello_then_preroll_then_live_audio_then_stop():
    ws, mic = FakeWS(), asyncio.Queue()
    pre = [frame(1000), frame(1001), frame(1002)]
    task = asyncio.create_task(session(ws, mic, pre).run())
    await asyncio.sleep(0.02)
    mic.put_nowait(frame(2000))
    await asyncio.sleep(0.02)
    ws.feed(None)                                      # the server closes
    assert await asyncio.wait_for(task, 2) == "closed"
    assert json.loads(ws.sent[0]) == {"type": "wake", "preroll_frames": 3}
    assert ws.sent[1:4] == pre and ws.sent[4] == frame(2000)
    assert json.loads(ws.sent[-1]) == {"type": "stop"}


async def test_the_microphone_is_muted_while_eden_talks():
    ws, mic, player = FakeWS(), asyncio.Queue(), w.PlaybackBuffer(tail_s=0)
    task = asyncio.create_task(session(ws, mic, player=player).run())
    await asyncio.sleep(0.02)
    ws.feed(b"\x01\x02" * 50)                          # Eden starts talking
    await asyncio.sleep(0.02)
    mic.put_nowait(frame(3000))
    await asyncio.sleep(0.02)
    assert ws.sent[-1] == b"\0" * w.FRAME_BYTES        # zeros, not Eden's own voice coming back in
    player.pull(1000)                                  # the sound card has played it all
    mic.put_nowait(frame(3000))
    await asyncio.sleep(0.02)
    assert ws.sent[-1] == frame(3000)
    ws.feed(None)
    await asyncio.wait_for(task, 2)


async def test_barge_in_keeps_the_microphone_open():
    ws, mic, player = FakeWS(), asyncio.Queue(), w.PlaybackBuffer(tail_s=0)
    task = asyncio.create_task(session(ws, mic, player=player, allow_barge_in=True).run())
    await asyncio.sleep(0.02)
    ws.feed(b"\x01\x02" * 50)
    await asyncio.sleep(0.02)
    mic.put_nowait(frame(3000))
    await asyncio.sleep(0.02)
    assert ws.sent[-1] == frame(3000)
    ws.feed(None)
    await asyncio.wait_for(task, 2)


async def test_interrupted_clears_what_eden_was_about_to_say():
    ws, mic, player = FakeWS(), asyncio.Queue(), w.PlaybackBuffer(tail_s=0)
    task = asyncio.create_task(session(ws, mic, player=player).run())
    await asyncio.sleep(0.02)
    ws.feed(b"\x01\x02" * 500)
    await asyncio.sleep(0.02)
    assert player.busy()
    ws.feed(json.dumps({"type": "interrupted"}))
    await asyncio.sleep(0.02)
    assert not player.busy()
    ws.feed(None)
    await asyncio.wait_for(task, 2)


async def test_session_ends_after_silence():
    ws, mic = FakeWS(), asyncio.Queue()
    assert await asyncio.wait_for(session(ws, mic, idle=w.IdleTracker(0.3, 0.3)).run(), 3) == "idle"
    assert json.loads(ws.sent[-1]) == {"type": "stop"}


async def test_session_does_not_end_while_eden_is_still_talking():
    ws, mic, player = FakeWS(), asyncio.Queue(), w.PlaybackBuffer(tail_s=0)
    player.push(b"\x01\x02" * 100000)                  # a long answer still waiting to be played
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(session(ws, mic, player=player, idle=w.IdleTracker(0.2, 0.2)).run(), 0.8)


async def test_server_error_ends_the_session_and_is_shown():
    ws, mic, seen = FakeWS(), asyncio.Queue(), []
    ws.feed(json.dumps({"type": "error", "text": "Too many wake sessions this hour."}))
    assert await asyncio.wait_for(session(ws, mic, log=seen.append).run(), 2) == "error"
    assert "Too many wake sessions this hour." in seen


async def test_the_voice_check_result_is_shown_with_its_timing():
    ws, mic, seen = FakeWS(), asyncio.Queue(), []
    ws.feed(json.dumps({"type": "speaker", "status": "match", "score": 0.81, "threshold": 0.6, "seconds": 2.0, "ms": 340}))
    ws.feed(json.dumps({"type": "ready", "verified": True}))
    ws.feed(None)
    await asyncio.wait_for(session(ws, mic, log=seen.append).run(), 2)
    assert seen[0].startswith("Voice verified.") and "340 ms" in seen[0] and seen[1] == "Listening."


async def test_a_closed_microphone_ends_the_session():
    ws, mic = FakeWS(), asyncio.Queue()
    mic.put_nowait(None)
    assert await asyncio.wait_for(session(ws, mic).run(), 2) == "microphone closed"


async def test_log_forwarder_caps_lines_and_limits_them_per_minute():
    ws, local, clock = FakeWS(), [], Clock()
    forwarder = w.LogForwarder(ws, log=local.append, clock=clock)
    forwarder("x" * 400)
    for i in range(25):
        forwarder(f"line {i}")
    await asyncio.sleep(0)                            # let the scheduled sends run
    assert len(ws.sent) == w.LOG_MAX_PER_MINUTE
    assert json.loads(ws.sent[0]) == {"type": "log", "text": "x" * w.LOG_MAX_CHARS}
    assert local[0] == "x" * 400                      # the full line is still printed locally

    clock.t = w.LOG_WINDOW_S
    forwarder("later")
    await asyncio.sleep(0)
    assert json.loads(ws.sent[-1]) == {"type": "log", "text": "later"}
    await forwarder.drain()
    forwarder("after the session")
    await asyncio.sleep(0)
    assert len(ws.sent) == w.LOG_MAX_PER_MINUTE + 1   # nothing is forwarded once the session ended


async def test_a_failing_log_send_never_raises_into_the_session():
    class BrokenWS:
        async def send(self, data):
            raise RuntimeError("socket gone")

    forwarder = w.LogForwarder(BrokenWS(), log=lambda _m: None, clock=Clock())
    forwarder("this send will fail")
    await forwarder.drain()                           # no exception: logging cannot end the voice session


def test_host_client_bounds_the_queue_and_scores_off_the_event_loop():
    src = (Path(w.__file__).with_name("eden_wake.py")).read_text(encoding="utf-8")
    assert "asyncio.Queue(maxsize=100)" in src
    assert "mic.get_nowait()" in src                  # oldest frame dropped, audio callback never blocked
    assert "run_in_executor(None, detector.score, chunk)" in src
    assert "LogForwarder(ws, log=log)" in src and "await forwarder.drain()" in src


def test_idle_waits_for_a_pending_command():
    from wake.wake_core import IdleTracker
    now = [0.0]
    idle = IdleTracker(10, 8, clock=lambda: now[0], max_pending_s=100)
    idle.command(True)
    now[0] = 50
    assert not idle.expired(False)
    idle.command(False)                      # finished: the follow-up window starts now
    now[0] = 57
    assert not idle.expired(False)
    now[0] = 59
    assert idle.expired(False)
    idle.command(True)                       # a lost "finished" message cannot hold the session for ever
    now[0] = 200
    assert idle.expired(False)
