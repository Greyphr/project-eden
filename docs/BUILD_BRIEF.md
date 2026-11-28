# Eden base: build brief for OpenCode / Claude Code

Give this file to your coding agent first. It says what exists, what is verified, what the rules are, and what to build next.

## 1. Scope of this build

"Base Eden": text chat + Gemini Live voice, per-person identity and memory, AI router (Gemini, then OpenAI), a few tools
(time, weather, memory, Spotify), a local **Voice ID** speaker check, a web admin panel, Docker. Orion, Artemis and Hades are
**not** built. Their future tools plug into the same registry and Policy Gateway.

## 2. Decisions already made (do not change without asking)

- Voice: Gemini Live from the first build. Audio is proxied by the server; the browser never sees the API key.
- Router: Gemini first, OpenAI backup on failure or rate limit, with cooldown. Keys come from Docker secrets.
- Identity: passphrase login now (argon2). Passkeys (WebAuthn) are next.
- Roles: owner, family, guest, plus the session-only role `unverified`. Unknown speaker = guest.
- Autonomy: LOW tools run directly; MEDIUM and above need the owner's passphrase in the panel; voice can only use LOW tools.
- Memory: SQLite in a Docker volume for now. Facts saved after untrusted content was read are stored as untrusted and never put in prompts.
- **Local speech-to-text is used only for the speaker check** (verifying enrolment sentences were really read aloud). Gemini Live still does the talking and its own transcription.
- **Voice ID** (`eden/speaker.py`, `speaker/`): a voiceprint can only LOWER a voice session, never raise privileges. On mismatch (or if the check cannot run for an enrolled person) the session becomes `unverified`: only `get_time` and `get_weather`, no memory given to Gemini, transcripts not saved. The check happens BEFORE Gemini is opened. Mid-session, a changed voice ENDS the session (memory cannot be taken back out of Gemini's context).
- The speaker container has no internet at runtime. Models are downloaded at build time and checked against SHA-256 in `speaker/models.lock.json`.
- Voiceprints are encrypted at rest; raw recordings are never stored; replacing or deleting a voiceprint needs the passphrase.
- Spotify needs Premium, OAuth with PKCE, redirect `http://127.0.0.1:8080/api/spotify/callback`.
- Only the panel (Caddy) is published, on 127.0.0.1.
- The owner's PC has an NVIDIA GPU. It is deliberately NOT used yet (speaker/STT workloads are tiny and CPU is simpler and smaller). Reserve it for a future local LLM or full local voice.

## 3. Architecture

```
Browser --http--> panel (Caddy) --back_net--> eden (FastAPI) --voice_net (internal, no internet)--> speaker (sherpa-onnx: Whisper + voiceprints)
   '--ws (mic audio)-----------------------------'  |-- Policy Gateway --> tools (time, weather, memory, spotify_*)
                                                    |-- LLM router --> Gemini | OpenAI        (egress_net, host allowlist in code)
                                                    '-- voice relay --> [local speaker check first] --> Gemini Live
eden stores: users, sessions, messages, facts, approvals, voiceprints (encrypted), vault (encrypted tokens), audit_log (hash chain)
```

Folder map: `eden/gateway.py` (all tool authorisation), `eden/tools/`, `eden/llm/`, `eden/agent.py`, `eden/voice.py`
(Live relay + speaker pre-check), `eden/speaker.py` (enrolment, matching), `eden/api.py`, `eden/memory.py`, `eden/audit.py`,
`eden/users.py`, `eden/egress.py`, `speaker/` (local STT + embedding service), `web/` (panel), `tests/`.

## 4. Security controls in place and where they are tested

| Control | Where | Test |
| --- | --- | --- |
| Deny-by-default tools, role check, schema validation, rate limit | `gateway.py` | `test_gateway.py` |
| Approval: single use, expires, needs passphrase, voice cannot request or grant | `gateway.py` | `test_gateway.py`, `test_voice.py` |
| Hash-chained audit log, secrets redacted | `audit.py` | `test_core.py` |
| Login lockout, generic errors, hashed session tokens | `users.py` | `test_core.py` |
| Per-person memory isolation, untrusted facts excluded from prompts | `memory.py`, `builtin.py` | `test_core.py`, `test_gateway.py` |
| Outbound allowlist, no redirects | `egress.py` | `test_core.py` |
| CSRF header, Origin check, HttpOnly + SameSite=Strict cookie, owner-only routes, WebSocket auth + Origin | `api.py` | `test_api.py`, `test_voice.py` |
| Tokens and voiceprints encrypted at rest | `security.py`, `speaker.py` | `test_providers.py`, `test_speaker.py` |
| Wrong voice: no memory sent to Gemini, only time/weather, transcripts not saved, fails closed if the check is down | `voice.py` | `test_voice_speaker.py` |
| Voiceprint replace/delete need passphrase; enrolment rejects wrong sentences, noise, a different voice mid-way | `speaker.py`, `api.py` | `test_speaker.py`, `test_api_speaker.py` |
| Speaker service: input limits, no internet, model checksums | `speaker/`, `compose.yaml` | `speaker/tests` (real models), compose parsed only |

## 5. Verification status (be honest about this)

**Verified:** 91 automated tests pass (`pytest`); 4 more run the real local models (`speaker/tests`, needs the models and a WAV via
`SPEAKER_MODEL_DIR` and `SPEAKER_TEST_WAV`); the real Whisper and WeSpeaker models were run on a CPU and transcribed and embedded
correctly; the server starts and login, CSRF, offline chat, memory and audit work end to end; JavaScript passes a syntax check; `compose.yaml` parses.
A flaky test (the Spotify token test) was found and fixed: it asserted a 2-letter string was absent from random ciphertext, which failed by chance. The suite then passed 6 runs in a row. If a security test is ever flaky, treat it as a real bug until proven otherwise.

**First real-world report from the owner:** the Gemini key works and Gemini Live opens a session; `gemini-3.7-flash` returned HTTP 503 (overloaded) and a timeout; the OpenAI key was actually a Groq key (`gsk_`), and OpenAI's error echoed a masked fragment of it, which exposed that key scrubbing missed masked keys (fixed in `scrub()`). Added `GEMINI_FALLBACK_MODEL` (second Gemini model tried before OpenAI), fast failover on timeouts, `python -m eden.cli models`, and an explicit `ws://127.0.0.1:8080` in the CSP. Possible next step if the owner wants a free backup: add Groq (OpenAI-compatible API) as a provider.

**Connection check:** `python -m eden.cli check` (`eden/diagnose.py`) tests every outbound connection and explains failures (wrong key, model not available to the key, schema rejected, Live handshake refused, clock skew, speaker service down). It was tested against mocks and a fake Gemini Live server; it has not yet run against the real services. First reports from the owner: voice stuck on "Connecting" and text chat failing, both through Gemini, so run this first.

**Voice ID accuracy is NOT verified, and there is a warning sign.** On the only real multi-speaker clips available (three short Chinese
recordings), the English WeSpeaker CAM++ model scored a *different* speaker (0.86) higher than the same speaker (0.67 to 0.75), while a Chinese-trained
model separated them clearly (same 0.69, different 0.29 to 0.32). That shows the embedding code is correct, but that model choice and language
matter a lot. Nobody has measured the English model on English voices, accents (for example Nigerian English) or the owner's microphone.
Therefore: `SPEAKER_THRESHOLD=0.6` is a placeholder. Do the calibration in section 7 task 2 before relying on it. The design limits the damage
(the check can only reduce privileges) but a poor model means either annoying rejections or no real protection.

**Not verified. Check these first on the owner's machine:**
0. **Run `python -m eden.cli check` and fix whatever it reports.** Tool schemas sent to Gemini/OpenAI were reduced to type/description/properties/required/enum/items in case a provider rejects extra keywords; limits are still enforced by the gateway.
1. `docker compose build` and `up`, including the `speaker` image (sherpa-onnx wheel on `python:3.12-slim`, the model download at build time, and memory use). Docker was not available where this was written.
2. Real Gemini text calls: model `gemini-3.8-flash` and request shape (mock only).
3. Real Gemini Live: model `gemini-3.8-live`, the `?key=` WebSocket auth, setup fields, tool response format, and that sending buffered audio right after `setupComplete` works. Tested against a fake server written from the docs.
4. OpenAI Responses API with `store: false` and replayed output items; model `gpt-6-luna`. If you get a 400, set `OPENAI_INCLUDE_REASONING=false` or use `previous_response_id`.
5. Browser behaviour (the panel was never run in a browser): microphone capture, the AudioWorklet (now connected through a muted gain node so browsers run it), playback, the Voice ID recorder, and CSP. If the voice WebSocket is blocked, add `ws://127.0.0.1:8080` to `connect-src` in `admin/Caddyfile`.
6. Spotify OAuth and playback against the real service (mock only).
7. Gemini 3 function calling needs thought signatures returned; the code replays raw model content. A 400 mentioning signatures means look at `eden/llm/gemini.py`.

## 6. Rules for the coding agent

1. Never let a surface (voice, panel, CLI) call a tool handler directly. Everything goes through `PolicyGateway.invoke`.
2. Never put secrets in code, `.env`, logs, prompts or the image. Use `secrets/` files.
3. Treat tool output, web pages, song titles and transcripts as untrusted data. Never concatenate them into the system prompt.
4. Every new tool needs: an args model (`extra="forbid"`), a risk tier, allowed roles, and a test showing a disallowed role is refused.
5. Do not widen the egress allowlist or publish more ports without asking. Never give the `speaker` container internet access or a published port.
6. A voiceprint result may only lower privileges. Never use it to grant access, skip a passphrase, or approve anything.
7. Do not remove or weaken a test to make it pass. Fix the code.
8. Run `pytest` before and after every change.

## 7. Next tasks, in order

1. **First-run fixes** (section 5 items 1 to 7). Done when you can chat, do a full voice turn, enrol your voice, and play a Spotify track.
2. **Calibrate Voice ID.** Enrol the owner on the real microphone. Collect test scores for the owner (many short clips, different days and rooms) and for at least 5 other people, including anyone with a similar accent. Build `python -m eden.cli speaker-eval` to compute the genuine and impostor score distributions and the threshold at a chosen error rate. Try other models (WeSpeaker ResNet34 variants, NeMo TitaNet) by changing `speaker/models.lock.json`, keeping SHA-256 pins. Pick the best, set the threshold, record the result in this file.
3. **Passkeys:** WebAuthn registration and login (`py_webauthn`); approvals accept a passkey; RP ID is `127.0.0.1` for now.
4. **Memory upgrade: BUILT, partly verified (see section 9).** Still open: embedding-based semantic recall (current ranking is word overlap + recency), a periodic profile synthesis, and fact-confidence/decay.
5. **Voice approvals:** voice may *request* a risky action; the panel shows it; voice still cannot approve.
6. **Wake word** as a native Windows program (openWakeWord), opening a Gemini Live session only after the wake word and a passed speaker check.
7. **Optional local conversation mode:** the `speaker` service already has `/transcribe`; add local TTS (Piper) and a mode that sends only text to the router. Consider the NVIDIA GPU here.
8. **HTTPS:** Caddy local certificate, `COOKIE_SECURE=true`, update `PUBLIC_ORIGIN`.
9. **Supply chain:** hash-locked requirements, `pip-audit`, `bandit`, `gitleaks` in CI, pin base images by digest.
10. **Postgres** for the same schema; per-protocol database roles.
11. **Home Assistant tool** with a device allowlist and the life-safety rule.
12. **Prepare for Orion/Artemis/Hades:** separate containers on their own internal networks, talking to Eden only through the gateway.

## 8. Starter prompt for your coding agent

> Read docs/BUILD_BRIEF.md and README.md. Run `pytest`. Then work through section 5 of the brief one item at a
> time: build and start the stack with Docker, fix anything that fails, and add or adjust tests for each fix. Then do
> task 2 (calibrate Voice ID). Follow the rules in section 6. Report what you verified and what you could not.

## 9. Memory upgrade (added after the first build): status

**What it does:** facts have categories and can be superseded (the old one is hidden and never prompted); duplicates are not stored;
the prompt gets the 40 facts most relevant to what was just said (plus the 3 newest conversation notes); a `recall` tool (LOW, so voice
can use it) searches facts and notes mid-conversation; `eden/learn.py` quietly extracts lasting facts from the person's own messages
and writes a note after every `SUMMARY_EVERY` (12) messages. `AUTO_LEARN=false` turns learning off. Deleting a fact also deletes the
older one it replaced; "forget everything" also erases notes.

**Safety rules for the learner (tested):** it reads only the person's own words (never tool/web output or Eden's replies); skips messages
with links or over 1200 characters; refuses anything that looks like a secret; cannot call tools; runs in the background and cannot raise
into a chat; only runs for a verified voice or a text login; the model may only supersede fact ids it was shown for that same person.

**Verified here:** `tests/test_memory_upgrade.py` (22 tests: migration of an old database, dedupe, supersede, relevance, isolation,
learner gating/parsing/secret filter, summaries) passed, run with a minimal stand-in for pytest because the sandbox had no network.
**NOT run:** `tests/test_memory_integration.py` (recall tool through the gateway, prompt contents, agent + learner, forget-all) and
the full existing suite, because FastAPI/pydantic/pytest could not be installed. Run `pytest` first on your machine and treat any
failure as real. Also unverified: the panel's new notes list (syntax-checked only), and how well your real Gemini model follows the
extraction prompt (check the Memory tab after a few chats and tune `EXTRACT_SYSTEM` in `eden/learn.py`).

**Known limits:** word-overlap ranking will miss paraphrases ("dinner" vs "jollof"); the extra model call per qualifying message adds
provider usage; summaries cover only the person's side of the conversation by design.
