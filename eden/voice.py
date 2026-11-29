"""Gemini Live voice, proxied through the server, with a local speaker check.

Flow for a signed-in person who has enrolled a voiceprint:
  1. The browser starts streaming microphone audio (PCM16 @16 kHz) to this WebSocket.
  2. We collect the first few seconds of SPEECH and compare it with the voiceprint on this machine.
  3. Only then do we open Gemini Live:
       match     -> normal session with the person's memory and tools.
       mismatch  -> "unverified" session: no personal memory is given to Gemini, and only time + weather work.
  4. The buffered audio is replayed so nothing the person said is lost.
  5. During a long session we re-check; if the voice changes we end the session (we cannot take memory back
     out of Gemini's context once it has been given).
The check can only LOWER privileges. Audio is never stored; only transcripts of verified sessions are saved.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import time

from fastapi import WebSocket
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .agent import ChatAgent
from .audio import rms  # noqa: F401  (also used by tests as voice.rms)
from .egress import check_url
from .gateway import PolicyGateway
from .llm.types import scrub
from .persona import build_unverified_prompt
from .services import Services
from .tools.base import Risk, ToolRegistry
from .users import User
from .wake import WakeProtocolError, collect_wake_speech, read_wake_hello, skip_frames

log = logging.getLogger("eden.voice")
MAX_AUDIO_FRAME = 64 * 1024
SPEECH_RMS = 400.0          # frames quieter than this are not counted as speech
VERIFY_TIMEOUT_S = 15.0     # give up if we do not hear enough speech in this time
BYTES_PER_SECOND = 32000


class VoiceError(Exception):
    pass


def build_setup(model: str, voice: str, system: str, tools: list[dict], thinking_level: str = "LOW") -> dict:
    """First message sent to Gemini Live.

    The extended-thinking Live model (name contains "thinking") REQUIRES a thinking level and
    NON_BLOCKING tools; the plain Live model rejects a thinking config. So add both only for it.
    thinking_level: LOW, MEDIUM or HIGH (MINIMAL is not supported by the Live thinking model).
    """
    thinking = "thinking" in model
    gen = {"responseModalities": ["AUDIO"],
           "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}
    if thinking:
        gen["thinkingConfig"] = {"thinkingLevel": thinking_level}
    setup = {
        "model": f"models/{model}",
        "generationConfig": gen,
        "systemInstruction": {"parts": [{"text": system}]},
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
    }
    if tools:
        decls = [{**t, "behavior": "NON_BLOCKING"} for t in tools] if thinking else tools
        setup["tools"] = [{"functionDeclarations": decls}]
    return {"setup": setup}


def why(e: BaseException, key: str = "") -> str:
    """A short, key-free reason a connection failed (shown to the owner and logged)."""
    if isinstance(e, InvalidStatus):
        text = f"HTTP {e.response.status_code}"
    elif isinstance(e, ConnectionClosed):
        text = f"closed by Gemini (code {e.rcvd.code}): {e.rcvd.reason}" if e.rcvd else "closed by Gemini"
    elif isinstance(e, asyncio.TimeoutError):
        text = "timed out"
    else:
        text = type(e).__name__ + (f": {e}" if str(e) else "")
    return scrub(text, key)[:240]


def _parse(raw) -> dict:
    return json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)


async def _collect_speech(ws: WebSocket, need_seconds: float, timeout_s: float):
    """Read mic frames until enough speech is heard. Returns (all_frames, speech_pcm) or None if the client left.
    Raises asyncio.TimeoutError if not enough speech arrives in time."""
    frames: list[bytes] = []
    speech = bytearray()
    deadline = time.monotonic() + timeout_s
    while len(speech) < need_seconds * BYTES_PER_SECOND:
        msg = await asyncio.wait_for(ws.receive(), timeout=max(0.01, deadline - time.monotonic()))
        if msg["type"] == "websocket.disconnect":
            return None
        if msg.get("bytes"):
            b = msg["bytes"]
            if len(b) > MAX_AUDIO_FRAME:
                continue
            frames.append(b)
            if rms(b) >= SPEECH_RMS:
                speech += b
        elif msg.get("text") and json.loads(msg["text"]).get("type") == "stop":
            return None
    return frames, bytes(speech)


async def _wake_check(ws: WebSocket, user: User, services: Services, speaker, actor: str, device: str):
    """The voice check for a wake-word session. It uses the audio the wake client sends, which starts with the wake
    phrase itself, so there is no wait for a fresh 3 seconds of speech.

    Returns (verified, frames_to_replay, recheck_later), or None when the session must end now (the client left,
    not enough speech, or the voice was refused and WAKE_MISMATCH=ignore).

    Privilege: the device token is what lets this session exist at all. The voiceprint can only lower what the
    session gets. No enrolled voiceprint, or no match, or no speaker service: the session is the unverified one
    (time and weather only), never the person's own."""
    s = services.settings
    try:
        preroll_n = await read_wake_hello(ws.receive)
    except WakeProtocolError as e:
        raise VoiceError(str(e)) from None
    if preroll_n is None:
        return None
    on = speaker is not None and speaker.enabled
    if not (on and speaker.is_enrolled(user.id)):
        if not await skip_frames(ws.receive, preroll_n):
            return None
        status = "not_enrolled" if on else "disabled"
        services.audit.append(actor, "voice.speaker_check", {"status": status, "wake": True, "device": device})
        await ws.send_json({"type": "speaker", "status": status})
        await ws.send_json({"type": "notice", "text": "Your voice is not enrolled, so I can only do time and weather here. "
                            "Enrol it in the Voice ID tab."})
        return None if s.wake_mismatch == "ignore" else (False, [], False)
    t0 = time.monotonic()
    try:
        got = await collect_wake_speech(ws.receive, preroll_n, need_s=s.wake_check_seconds, min_s=s.wake_min_seconds,
                                        grace_s=s.wake_grace_seconds, timeout_s=s.wake_verify_timeout)
    except asyncio.TimeoutError:
        await ws.send_json({"type": "notice", "text": "I heard the wake word but not enough speech to check your voice."})
        return None
    if got is None:
        return None
    check = await speaker.verify(user, got.speech)
    ms = int((time.monotonic() - t0) * 1000)
    verified = check.status == "match"
    services.audit.append(actor, "voice.speaker_check", {"status": check.status, "score": check.score, "wake": True,
                                                         "device": device, "speech_s": round(got.seconds, 2), "ms": ms})
    await ws.send_json({"type": "speaker", "status": check.status, "score": check.score, "threshold": check.threshold,
                        "seconds": round(got.seconds, 2), "ms": ms})
    if not verified and s.wake_mismatch == "ignore":
        await ws.send_json({"type": "notice", "text": "Voice not recognised."})
        return None
    return verified, got.live_frames, verified


async def run_voice_session(ws: WebSocket, user: User, services: Services, registry: ToolRegistry,
                            gateway: PolicyGateway, agent: ChatAgent, speaker=None, *,
                            wake: bool = False, device_name: str = "") -> None:
    s = services.settings
    if not s.gemini_api_key:
        raise VoiceError("Voice needs a Gemini API key.")
    check_url(s.live_ws_url, s.allowed_hosts)
    actor = f"user:{user.name}"

    # ---- 1-2. local speaker check, BEFORE Gemini sees anything --------------------------------
    verified, buffered = True, []
    do_recheck = False
    if wake:
        res = await _wake_check(ws, user, services, speaker, actor, device_name)
        if res is None:
            return
        verified, buffered, do_recheck = res
    elif speaker is not None and speaker.enabled:
        if speaker.is_enrolled(user.id):
            try:
                got = await _collect_speech(ws, s.speaker_check_seconds, VERIFY_TIMEOUT_S)
            except asyncio.TimeoutError:
                await ws.send_json({"type": "notice", "text": "I did not hear you speak. Press Start voice and try again."})
                return
            if got is None:
                return
            buffered, speech = got
            check = await speaker.verify(user, speech)
            verified = check.status == "match"
            do_recheck = verified
            services.audit.append(actor, "voice.speaker_check", {"status": check.status, "score": check.score})
            await ws.send_json({"type": "speaker", "status": check.status, "score": check.score, "threshold": check.threshold})
        else:
            await ws.send_json({"type": "speaker", "status": "not_enrolled"})

    # ---- 3. choose who this session is, and what Gemini is told -------------------------------
    if verified:
        acting = user
        system = agent.system_prompt(user, "voice")
        recent = services.memory.recent_messages(user.id, 10)
        if recent:
            system += "\nRECENT CONVERSATION (for context):\n" + "\n".join(f"{m['role']}: {m['content']}" for m in recent)
    else:
        acting = User(id=user.id, name=f"{user.name}!unverified", display_name="Unverified speaker", role="unverified")
        system = build_unverified_prompt(agent.builder_name(), s.timezone)
    tools = registry.declarations(acting.role, max_risk=Risk.LOW)
    url = f"{s.live_ws_url}?key={s.gemini_api_key}"  # key is only in memory here; the URL is never logged
    state = {"tainted": False, "in": "", "out": ""}
    tool_tasks: set[asyncio.Task] = set()
    ready, terminate = asyncio.Event(), asyncio.Event()

    try:
        upstream_cm = connect(url, max_size=2 ** 24, open_timeout=15, ping_interval=20)
        up = await upstream_cm.__aenter__()
    except Exception as e:
        reason = why(e, s.gemini_api_key)
        log.warning("Gemini Live connect failed: %s", reason)
        raise VoiceError(f"Could not reach Gemini Live ({reason}).") from None

    async def send_audio(pcm: bytes):
        await up.send(json.dumps({"realtimeInput": {"audio": {
            "data": base64.b64encode(pcm).decode(), "mimeType": "audio/pcm;rate=16000"}}}))

    async def recheck(pcm: bytes):
        result = await speaker.verify(user, pcm)
        services.audit.append(actor, "voice.speaker_recheck", {"status": result.status, "score": result.score})
        if result.status != "match":
            await ws.send_json({"type": "notice", "text": "The voice changed, so I ended the session for safety. "
                                                         "Press Start voice to verify again."})
            terminate.set()

    async def client_to_up():
        try:
            await asyncio.wait_for(ready.wait(), timeout=20)
        except asyncio.TimeoutError:
            await ws.send_json({"type": "error", "text": "Gemini Live did not answer in time. Check the model name "
                                "GEMINI_LIVE_MODEL and your API key (run the check command)."})
            return
        window, since = bytearray(), 0.0
        keep = int(s.speaker_check_seconds * 2 * BYTES_PER_SECOND)
        while True:
            try:
                msg = await (ws.receive() if not wake else asyncio.wait_for(ws.receive(), s.wake_idle_seconds))
            except asyncio.TimeoutError:
                await ws.send_json({"type": "notice", "text": "No audio from the wake device, so I ended the session."})
                return
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes"):
                b = msg["bytes"]
                if len(b) > MAX_AUDIO_FRAME:
                    continue
                await send_audio(b)
                if do_recheck and rms(b) >= SPEECH_RMS:
                    window += b
                    del window[:-keep]
                    since += len(b) / BYTES_PER_SECOND
                    if since >= s.speaker_recheck_seconds and len(window) >= s.speaker_check_seconds * BYTES_PER_SECOND:
                        since = 0.0
                        t = asyncio.create_task(recheck(bytes(window[-int(s.speaker_check_seconds * BYTES_PER_SECOND):])))
                        tool_tasks.add(t)
                        t.add_done_callback(tool_tasks.discard)
            elif msg.get("text"):
                ctl = json.loads(msg["text"])
                if ctl.get("type") == "text" and isinstance(ctl.get("text"), str):
                    await up.send(json.dumps({"realtimeInput": {"text": ctl["text"][:2000]}}))
                elif ctl.get("type") == "stop":
                    return

    async def run_tools(calls: list[dict]):
        responses = []
        for fc in calls:
            result = await gateway.invoke(acting, fc.get("name", ""), fc.get("args") or {}, channel="voice",
                                          tainted=state["tainted"])
            spec = registry.get(fc.get("name", ""))
            if spec and spec.returns_untrusted and result.status == "ok":
                state["tainted"] = True
            responses.append({"id": fc.get("id"), "name": fc.get("name"), "response": {"result": result.for_model()}})
        await up.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

    def flush_transcripts():
        # Only a verified voice may write to the person's memory.
        if verified:
            if state["in"].strip():
                services.memory.add_message(user.id, "user", state["in"].strip(), "voice")
                learner = getattr(agent, "learner", None)
                if learner:
                    learner.schedule(user, state["in"].strip(), "voice")   # verified voice only; runs in the background
            if state["out"].strip():
                services.memory.add_message(user.id, "assistant", state["out"].strip(), "voice")
        state["in"] = state["out"] = ""

    async def up_to_client():
        try:
            await _relay_from_gemini()
        except ConnectionClosed as e:
            reason = why(e, s.gemini_api_key)
            log.warning("Gemini Live session ended: %s", reason)
            await ws.send_json({"type": "error", "text": f"Gemini Live ended the session ({reason})."})

    async def _relay_from_gemini():
        async for raw in up:
            msg = _parse(raw)
            if "setupComplete" in msg:
                await ws.send_json({"type": "ready", "verified": verified})
                for frame in buffered:      # replay what was said while we were checking the voice
                    await send_audio(frame)
                buffered.clear()
                ready.set()
            if (tc := msg.get("toolCall")):
                t = asyncio.create_task(run_tools(tc.get("functionCalls", [])))
                tool_tasks.add(t)
                t.add_done_callback(tool_tasks.discard)
            if "goAway" in msg:
                await ws.send_json({"type": "notice", "text": "Voice session is about to end."})
            sc = msg.get("serverContent")
            if not sc:
                continue
            for part in (sc.get("modelTurn") or {}).get("parts", []):
                inline = part.get("inlineData")
                if inline and inline.get("data"):
                    await ws.send_bytes(base64.b64decode(inline["data"]))
            if (t := (sc.get("inputTranscription") or {}).get("text")):
                state["in"] += t
                await ws.send_json({"type": "transcript", "who": "you", "text": t})
            if (t := (sc.get("outputTranscription") or {}).get("text")):
                state["out"] += t
                await ws.send_json({"type": "transcript", "who": "eden", "text": t})
            if sc.get("interrupted"):
                await ws.send_json({"type": "interrupted"})
            if sc.get("turnComplete"):
                flush_transcripts()
                await ws.send_json({"type": "turn_complete"})

    async def deadline():
        await asyncio.sleep(s.voice_max_minutes * 60)
        await ws.send_json({"type": "notice", "text": "Voice session time limit reached."})

    try:
        await up.send(json.dumps(build_setup(s.gemini_live_model, s.gemini_voice, system, tools)))
        services.audit.append(actor, "voice.start", {"model": s.gemini_live_model, "tools": len(tools), "verified": verified,
                                                   "wake": wake, "device": device_name})
        tasks = [asyncio.create_task(c()) for c in (client_to_up, up_to_client, deadline, terminate.wait)]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            if not t.cancelled() and t.exception():
                log.warning("voice task ended: %s", type(t.exception()).__name__)
    finally:
        # Synchronous clean-up first, so it still happens if this task is cancelled while awaiting below.
        flush_transcripts()
        services.audit.append(actor, "voice.end", {})
        for t in list(tool_tasks):
            t.cancel()
        with contextlib.suppress(BaseException):
            await upstream_cm.__aexit__(None, None, None)
