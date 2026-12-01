"""Always-listening wake sessions driven by a panel tab.

The browser owns the microphone and speaker; detection stays in the offline wake container. A browser frame is
relayed to the detector while listening. When the detector fires it returns a wake event plus the pre-roll that
contains the wake phrase; those frames feed the same voice-check and Gemini Live flow used by the Windows client.
No audio is logged or published.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from typing import Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect

from .voice import run_voice_session
from .voice_events import emit
from .wake import MAX_AUDIO_FRAME

log = logging.getLogger("eden.wake_hub")

MAX_QUEUED = 200
CONNECT_TIMEOUT_S = 5
PREROLL_TIMEOUT_S = 5
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 15.0

BYE = {"type": "websocket.disconnect"}


def _audio_msg(frame: bytes) -> dict:
    return {"type": "websocket.receive", "bytes": bytes(frame)}


def _text_msg(payload: dict | str) -> dict:
    return {"type": "websocket.receive", "text": payload if isinstance(payload, str) else json.dumps(payload)}


def _stream_url(base: str) -> str:
    """http://wake:9100 -> ws://wake:9100/stream (ws:// and wss:// are accepted too)."""
    parts = urlsplit(base)
    scheme = {"http": "ws", "https": "wss"}.get(parts.scheme, parts.scheme)
    if scheme not in ("ws", "wss") or not parts.netloc:
        raise ValueError("Bad wake service URL.")
    path = parts.path.rstrip("/")
    if not path.endswith("/stream"):
        path = (path + "/stream") if path else "/stream"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


class SessionFeed:
    """Bounded queue of Starlette-style receive messages; control messages are kept before old audio."""

    def __init__(self, maxsize: int = MAX_QUEUED):
        self.maxsize = maxsize
        self._items: deque[dict] = deque()
        self._ready = asyncio.Event()

    def put(self, message: dict) -> None:
        if len(self._items) >= self.maxsize:
            if message.get("bytes") is not None:
                for i, old in enumerate(self._items):
                    if old.get("bytes") is not None:
                        del self._items[i]
                        break
                else:
                    self._items.popleft()
            else:
                self._items.popleft()
        self._items.append(message)
        self._ready.set()

    async def receive(self) -> dict:
        while not self._items:
            self._ready.clear()
            if self._items:
                continue
            await self._ready.wait()
        return self._items.popleft()


class _SessionSocket:
    """The only voice-session boundary: feed it queued wake audio, forward replies to the browser.

    A completed answer starts a follow-up window instead of ending the session, so the person can ask
    another question without saying the wake word again. New audio cancels the pending stop, and the window
    never runs while a command is still being worked on.
    """

    def __init__(self, hub: "WakeHub", feed: SessionFeed):
        self._hub, self._feed, self._stop_queued = hub, feed, False
        self._followup: asyncio.Task | None = None
        self._pending = False

    def _cancel_followup(self) -> None:
        if self._followup is not None and not self._followup.done():
            self._followup.cancel()
        self._followup = None

    def close(self) -> None:
        """Called when the session ends for any reason, so no timer outlives it."""
        self._cancel_followup()

    def _schedule_stop(self) -> None:
        self._cancel_followup()
        delay = max(0.0, float(self._hub.services.settings.wake_idle_seconds))

        async def stop_soon() -> None:
            try:
                await asyncio.sleep(delay)
                if not self._stop_queued:
                    self._stop_queued = True
                    self._feed.put(_text_msg({"type": "stop"}))
            except asyncio.CancelledError:
                pass   # the person spoke again, or the session ended

        self._followup = asyncio.create_task(stop_soon())

    async def receive(self) -> dict:
        return await self._feed.receive()

    async def send_json(self, payload: dict) -> None:
        kind = payload.get("type")
        if kind == "command":
            was, self._pending = self._pending, bool(payload.get("pending"))
            if self._pending:
                self._cancel_followup()
            elif was and not self._stop_queued:
                self._schedule_stop()
        elif kind == "turn_complete" and not self._pending and not self._stop_queued:
            self._schedule_stop()
        await self._hub._send_json(payload)

    async def send_bytes(self, data: bytes) -> None:
        self._cancel_followup()   # a new question restarts the follow-up window
        await self._hub._send_bytes(data)


class WakeHub:
    """Relay one panel socket to the wake detector and run sessions without reserving the voice slot while idle."""

    def __init__(self, *, browser, user, services, registry, gateway, agent, speaker, token: str, url: str,
                 try_reserve: Callable[[], bool], release: Callable[[], None]):
        self.browser, self.user, self.services = browser, user, services
        self.registry, self.gateway, self.agent, self.speaker = registry, gateway, agent, speaker
        self.token, self.url = token, _stream_url(url)
        self.try_reserve, self.release = try_reserve, release
        self.state = "connecting"
        self.stop = asyncio.Event()
        self.send_lock = asyncio.Lock()
        self.wake_ws = None
        self.session: SessionFeed | None = None
        self.pending: deque[bytes] = deque(maxlen=MAX_QUEUED)
        self.backoff = BACKOFF_MIN_S
        self.outage = False

    def emit(self, kind: str, **data) -> None:
        emit(kind, services=self.services, user_id=self.user.id, source="wake-browser", **data)

    async def _send_json(self, payload: dict) -> None:
        try:
            async with self.send_lock:
                await self.browser.send_json(payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.stop.set()

    async def _send_bytes(self, data: bytes) -> None:
        try:
            async with self.send_lock:
                await self.browser.send_bytes(data)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.stop.set()

    async def run(self) -> None:
        try:
            while not self.stop.is_set():
                try:
                    await self._listen()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("wake service relay ended: %s", type(exc).__name__)
                if self.stop.is_set():
                    break
                await self._unavailable()
                delay = self.backoff
                self.backoff = min(BACKOFF_MAX_S, delay * 2)
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.stop.set()
            self.release()
            self.session = None
            self.state = "off"
            await self._close_wake()

    async def _unavailable(self) -> None:
        if self.outage:
            return
        self.outage = True
        self.state = "offline"
        self.emit("error", reason="wake_service_unavailable")
        await self._send_json({"type": "notice", "text": "Wake service unavailable"})

    async def _close_wake(self) -> None:
        ws, self.wake_ws = self.wake_ws, None
        if ws is None:
            return
        try:
            await ws.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _listen(self) -> None:
        async with connect(self.url, open_timeout=CONNECT_TIMEOUT_S, ping_interval=20,
                           max_size=2 ** 20) as wake_ws:
            self.wake_ws = wake_ws
            await wake_ws.send(json.dumps({"type": "auth", "token": self.token}))
            # The service does not acknowledge auth; a rejection arrives as an error event on the stream.
            self.outage = False
            self.backoff = BACKOFF_MIN_S
            self.state = "listening"
            await self._send_json({"type": "listening"})
            tasks = [asyncio.create_task(self._browser_loop(wake_ws)),
                     asyncio.create_task(self._wake_loop(wake_ws))]
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    if not task.cancelled() and task.exception():
                        log.warning("wake relay task ended: %s", type(task.exception()).__name__)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                self.wake_ws = None

    async def _browser_loop(self, wake_ws) -> None:
        while not self.stop.is_set():
            message = await self.browser.receive()
            if message.get("type") == "websocket.disconnect":
                if self.session is not None:
                    self.session.put(BYE)
                self.stop.set()
                return
            frame = message.get("bytes")
            if frame is not None:
                if len(frame) > MAX_AUDIO_FRAME:
                    continue
                if self.state == "listening":
                    await wake_ws.send(frame)
                elif self.state == "starting":
                    self.pending.append(bytes(frame))
                elif self.state == "session" and self.session is not None:
                    self.session.put(_audio_msg(frame))
                continue
            raw = message.get("text")
            if not raw:
                continue
            try:
                control = json.loads(raw)
            except ValueError:
                continue
            if isinstance(control, dict) and control.get("type") == "stop":
                if self.state == "session" and self.session is not None:
                    self.session.put(_text_msg({"type": "stop"}))

    async def _wake_loop(self, wake_ws) -> None:
        while not self.stop.is_set():
            message = await wake_ws.recv()
            if not isinstance(message, str):
                continue                 # pre-roll is only expected inside _wake_session
            try:
                event = json.loads(message)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "wake":
                await self._wake_session(wake_ws, event)
            elif event.get("type") == "error":
                log.warning("wake service error: %s", str(event.get("error", "unknown"))[:100])
                return

    async def _wake_session(self, wake_ws, event: dict) -> None:
        try:
            score = float(event.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        try:
            preroll_n = max(0, min(200, int(event.get("preroll_frames") or 0)))
        except (TypeError, ValueError):
            preroll_n = 0
        self.emit("wake.detected", score=score, preroll_frames=preroll_n)
        await self._send_json({"type": "wake", "score": score})

        self.state = "starting"
        self.pending.clear()
        feed = SessionFeed()
        self.session = feed
        feed.put(_text_msg({"type": "wake", "preroll_frames": preroll_n}))
        started, sock = False, None
        try:
            for _ in range(preroll_n):
                if self.stop.is_set():
                    break
                try:
                    frame = await asyncio.wait_for(wake_ws.recv(), timeout=PREROLL_TIMEOUT_S)
                except asyncio.TimeoutError:
                    break
                if isinstance(frame, (bytes, bytearray)):
                    feed.put(_audio_msg(frame))
                else:
                    break                       # an unexpected control message ends this pre-roll early
            for frame in self.pending:
                feed.put(_audio_msg(frame))
            self.pending.clear()
            self.state = "session"

            if not self.try_reserve():
                text = "A voice session is already running for this person."
                await self._send_json({"type": "notice", "text": text})
                self.emit("notice", text=text)
                return
            started = True
            sock = _SessionSocket(self, feed)
            await run_voice_session(
                sock, self.user, self.services, self.registry, self.gateway, self.agent,
                self.speaker, wake=True, device_name="panel", source="wake-browser")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("wake voice session ended: %s", type(exc).__name__)
        finally:
            if sock is not None:
                sock.close()
            if started:
                self.release()
            self.session = None
            self.state = "listening"
            await self._send_json({"type": "session_end"})
            if not self.stop.is_set() and self.wake_ws is wake_ws:
                try:
                    await wake_ws.send(json.dumps({"type": "resume"}))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.stop.set()
