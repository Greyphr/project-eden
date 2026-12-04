"""Local voice check: enrolment and matching. Everything here runs on your own machine.

Design rules (see docs/BUILD_BRIEF.md):
  1. A voiceprint is only a HINT. It can LOWER a voice session to unverified, never RAISE privileges, so a
     wrong match can annoy you but cannot give anyone access they did not already have through login.
  2. Raw recordings are never stored. Only the voiceprint (a list of numbers) is kept, encrypted.
  3. Replacing or deleting a voiceprint needs the account passphrase again.
  4. Enrolment prompts are random sentences that are read aloud and checked by local speech-to-text, so a
     pre-recorded clip of the wrong words is rejected.
"""
from __future__ import annotations

import difflib
import json
import math
import re
import secrets
import time
from array import array
from dataclasses import dataclass, field

import httpx

from .audit import AuditLog
from .config import Settings
from .db import Database
from .security import Vault
from .users import User, UserStore

MIN_SAMPLE_S, MAX_SAMPLE_S = 2.0, 15.0
MIN_RMS = 300.0           # quieter than this (on a 0..32768 scale) is treated as silence
MAX_CLIPPED = 0.05        # more than 5% of samples at full scale = distorted
PHRASE_MATCH = 0.6        # how closely the spoken words must match the prompt (0..1)
SAME_VOICE_FLOOR = 0.35   # a new enrolment sample below this vs the earlier ones is a different voice or noise
PENDING_TTL_S = 20 * 60
SAMPLE_RATE = 16000

PROMPTS = [
    "The quick brown fox jumps over the lazy dog.",
    "Please call Stella and ask her to bring these things with her.",
    "She sells seashells by the seashore every summer morning.",
    "Turn on the kitchen lights and play some relaxing music.",
    "Eden, what is the weather like this afternoon?",
    "My voice is my own and nobody else should be able to use it.",
    "Seven green bottles stood on the old wooden shelf.",
    "Bright yellow lamps lit up the quiet street at night.",
    "Please remind me to call my family before dinner tonight.",
    "The small boat drifted slowly across the calm blue water.",
]


WAKE_TEMPLATES = ("{p}.", "{p}, what time is it?", "{p}, play some music.", "{p}, what is the weather?",
                  "{p}, remember something for me.")


def wake_prompts(phrase: str, n: int) -> list[str]:
    """Sentences that START with the wake phrase, so the voiceprint is built from the audio the wake word will produce."""
    phrase = " ".join(phrase.split()) or "Hey Eden"
    picks = secrets.SystemRandom().sample(WAKE_TEMPLATES, min(max(n, 0), len(WAKE_TEMPLATES)))
    return [t.format(p=phrase) for t in picks]


class SpeakerUnavailable(Exception):
    pass


class SpeakerClient:
    """Talks to the local speaker container (internal network, no internet)."""

    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 30.0):
        self._c = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=timeout, follow_redirects=False)

    async def _post(self, path: str, pcm: bytes) -> dict:
        try:
            r = await self._c.post(path, content=pcm, headers={"content-type": "application/octet-stream"})
        except httpx.HTTPError as e:
            raise SpeakerUnavailable(type(e).__name__) from None
        if r.status_code != 200:
            raise SpeakerUnavailable(f"HTTP {r.status_code}")
        return r.json()

    async def embed(self, pcm: bytes) -> list[float]:
        return (await self._post("/embed", pcm))["embedding"]

    async def transcribe(self, pcm: bytes) -> str:
        return (await self._post("/transcribe", pcm))["text"]

    async def healthy(self) -> bool:
        try:
            return bool((await self._c.get("/health")).json().get("ok"))
        except Exception:
            return False

    async def aclose(self) -> None:
        await self._c.aclose()


# ------------------------------------------------------------------ maths (pure Python, vectors are ~512 long)
def normalize(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(normalize(a), normalize(b)))


def mean_embedding(vs: list[list[float]]) -> list[float]:
    return normalize([sum(col) / len(vs) for col in zip(*[normalize(v) for v in vs])])


def pcm_stats(pcm: bytes) -> tuple[float, float, float]:
    """(seconds, rms, fraction of samples at full scale) for 16-bit little-endian mono PCM."""
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if not a:
        return 0.0, 0.0, 0.0
    rms = math.sqrt(sum(x * x for x in a) / len(a))
    clipped = sum(1 for x in a if x >= 32760 or x <= -32760) / len(a)
    return len(a) / SAMPLE_RATE, rms, clipped


def _words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split()


def phrase_similarity(heard: str, expected: str) -> float:
    return difflib.SequenceMatcher(None, _words(heard), _words(expected)).ratio()


# ------------------------------------------------------------------ service
@dataclass
class Pending:
    prompts: list[str]
    embeddings: dict[int, list[float]] = field(default_factory=dict)
    created: float = field(default_factory=time.time)


@dataclass
class SampleResult:
    accepted: bool
    message: str
    heard: str = ""
    remaining: int = 0


@dataclass
class VerifyResult:
    status: str  # match | mismatch | not_enrolled | unavailable | disabled
    score: float | None = None
    threshold: float | None = None


class SpeakerError(Exception):
    pass


class SpeakerService:
    def __init__(self, settings: Settings, db: Database, vault: Vault, audit: AuditLog, users: UserStore,
                 client: SpeakerClient | None):
        self.s, self.db, self.vault, self.audit, self.users, self.client = settings, db, vault, audit, users, client
        self._pending: dict[int, Pending] = {}

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def _wake_n(self) -> int:
        return min(max(self.s.wake_samples, 0), len(WAKE_TEMPLATES))

    # --- storage -------------------------------------------------------------
    def _load(self, user_id: int) -> dict | None:
        with self.db.connect() as c:
            row = c.execute("SELECT data_enc FROM voiceprints WHERE user_id=?", (user_id,)).fetchone()
        return json.loads(self.vault.decrypt(row["data_enc"])) if row else None

    def is_enrolled(self, user_id: int) -> bool:
        with self.db.connect() as c:
            return c.execute("SELECT 1 FROM voiceprints WHERE user_id=?", (user_id,)).fetchone() is not None

    def status(self, user: User) -> dict:
        info = self._load(user.id) if self.enabled else None
        return {"enabled": self.enabled, "enrolled": info is not None, "samples": info["n"] if info else 0,
                "threshold": self.s.speaker_threshold, "required_samples": self.s.speaker_samples + self._wake_n(),
                "genuine": info["genuine"] if info else None, "enrolling": user.id in self._pending}

    async def delete(self, user: User, passphrase: str) -> bool:
        if not await self.users.check_passphrase(user.id, passphrase):
            self.audit.append(f"user:{user.name}", "speaker.delete_refused", {})
            return False
        with self.db.tx() as c:
            c.execute("DELETE FROM voiceprints WHERE user_id=?", (user.id,))
        self._pending.pop(user.id, None)
        self.audit.append(f"user:{user.name}", "speaker.deleted", {})
        return True

    # --- enrolment -----------------------------------------------------------
    async def start_enrolment(self, user: User, passphrase: str) -> list[str]:
        if not self.enabled:
            raise SpeakerError("Voice ID is not turned on (SPEAKER_URL is empty).")
        if not await self.users.check_passphrase(user.id, passphrase):  # replacing a voiceprint needs the passphrase
            self.audit.append(f"user:{user.name}", "speaker.enrol_refused", {})
            raise SpeakerError("Passphrase incorrect.")
        prompts = secrets.SystemRandom().sample(PROMPTS, self.s.speaker_samples) + wake_prompts(self.s.wake_phrase, self._wake_n())
        self._pending[user.id] = Pending(prompts)
        self.audit.append(f"user:{user.name}", "speaker.enrol_started", {})
        return prompts

    def _pending_for(self, user: User) -> Pending:
        p = self._pending.get(user.id)
        if not p or time.time() - p.created > PENDING_TTL_S:
            self._pending.pop(user.id, None)
            raise SpeakerError("No enrolment in progress. Start again.")
        return p

    async def add_sample(self, user: User, index: int, pcm: bytes) -> SampleResult:
        p = self._pending_for(user)
        if not 0 <= index < len(p.prompts):
            raise SpeakerError("Unknown prompt.")
        left = len(p.prompts) - len(p.embeddings)
        secs, rms, clipped = pcm_stats(pcm)
        if secs < MIN_SAMPLE_S:
            return SampleResult(False, "That was too short. Read the whole sentence.", remaining=left)
        if secs > MAX_SAMPLE_S:
            return SampleResult(False, "That was too long. Read just the sentence.", remaining=left)
        if rms < MIN_RMS:
            return SampleResult(False, "I could barely hear you. Move closer to the microphone.", remaining=left)
        if clipped > MAX_CLIPPED:
            return SampleResult(False, "The sound was distorted. Speak a little more quietly.", remaining=left)
        try:
            heard = await self.client.transcribe(pcm)
            if phrase_similarity(heard, p.prompts[index]) < PHRASE_MATCH:
                return SampleResult(False, "That did not match the sentence. Read it again.", heard=heard, remaining=left)
            emb = await self.client.embed(pcm)
        except SpeakerUnavailable:
            raise SpeakerError("The local voice service is not responding.") from None
        others = [e for i, e in p.embeddings.items() if i != index]
        if others and cosine(emb, mean_embedding(others)) < SAME_VOICE_FLOOR:
            return SampleResult(False, "That did not sound like the earlier recordings. Is someone else speaking?",
                                heard=heard, remaining=left)
        p.embeddings[index] = emb
        self.audit.append(f"user:{user.name}", "speaker.sample_ok", {"index": index})
        return SampleResult(True, "Got it.", heard=heard, remaining=len(p.prompts) - len(p.embeddings))

    def finish_enrolment(self, user: User) -> dict:
        p = self._pending_for(user)
        if len(p.embeddings) < len(p.prompts):
            raise SpeakerError(f"{len(p.prompts) - len(p.embeddings)} recordings still needed.")
        embs = list(p.embeddings.values())
        mean = mean_embedding(embs)
        # How well each recording matches the others: your own typical scores on this microphone.
        genuine = [round(cosine(e, mean_embedding([x for j, x in enumerate(embs) if j != i])), 3) for i, e in enumerate(embs)]
        blob = self.vault.encrypt(json.dumps({"mean": mean, "n": len(embs), "genuine": genuine}))
        with self.db.tx() as c:
            c.execute("INSERT INTO voiceprints (user_id, data_enc, n_samples, created_at) VALUES (?,?,?,?) "
                      "ON CONFLICT(user_id) DO UPDATE SET data_enc=excluded.data_enc, n_samples=excluded.n_samples, "
                      "created_at=excluded.created_at", (user.id, blob, len(embs), time.time()))
        self._pending.pop(user.id, None)
        self.audit.append(f"user:{user.name}", "speaker.enrolled", {"samples": len(embs), "genuine_min": min(genuine)})
        return {"samples": len(embs), "genuine": genuine}

    # --- matching ------------------------------------------------------------
    async def verify(self, user: User, pcm: bytes) -> VerifyResult:
        if not self.enabled:
            return VerifyResult("disabled")
        info = self._load(user.id)
        if info is None:
            return VerifyResult("not_enrolled")
        try:
            emb = await self.client.embed(pcm)
        except SpeakerUnavailable:
            return VerifyResult("unavailable", threshold=self.s.speaker_threshold)
        score = cosine(emb, info["mean"])
        status = "match" if score >= self.s.speaker_threshold else "mismatch"
        return VerifyResult(status, round(score, 3), self.s.speaker_threshold)
