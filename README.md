# Eden (base protocol)

A private home assistant you can talk to by text or by voice (Gemini Live). It knows who you are, remembers
things about you, plays Spotify, and runs in Docker with the security rules from the Protocols design doc.

- **Conversation:** Gemini first; then, automatically, the backups in this order: a second Gemini model, Groq, OpenRouter, OpenAI (any you have a key for) if the one before fails or is rate limited.
- **Voice:** Gemini Live, relayed through the server so your API key never reaches the browser.
- **Identity:** each person logs in (owner, family, guest). Guests get basic help only.
- **Memory:** per-person history, categorised facts and conversation notes in SQLite (in a Docker volume). Eden learns lasting facts from your own messages in the background (`AUTO_LEARN`), recalls what is relevant, and everything is visible and deletable in the Memory tab.
- **Security:** every tool call goes through one Policy Gateway. Risky actions need your passphrase in the panel. Everything is audit-logged in a tamper-evident chain.
- **Voice ID:** a local speaker check. Enrol your voice once; if a different voice starts a voice session, Eden drops that session to time and weather only and never gives Gemini your memory. Runs entirely on your PC.
- **Offline:** with no internet or no API keys, basic commands (time, music controls, "remember that...") still work.

## First run (Windows: do this inside Ubuntu on WSL, with Docker Desktop running)

```bash
cd ~/eden                         # keep the project inside the Linux filesystem, not /mnt/c
bash scripts/init_secrets.sh      # creates secrets/ and .env, asks for keys, and makes the internal Eden Code tokens
nano .env                         # set TIMEZONE, HOME_LAT, HOME_LON, and SPOTIFY_CLIENT_ID if you use Spotify
docker compose build
docker compose run --rm eden python -m eden.cli create-user --name yourname --display-name "Your Name" --role owner
docker compose up -d
```

Open **http://127.0.0.1:8080** (use `127.0.0.1`, not `localhost`). Sign in, then try:

- "Hi Eden, who built you?"
- "Remember that my favourite food is jollof rice." then check the **Memory** tab.
- Just say the wake word. Always listening is on by default (the orb shows when Eden is listening, thinking or speaking), so there is nothing to tap. Headphones help.
- "Forget everything you know about me." That one needs approval: go to the **Approvals** tab and enter your passphrase.

Add family or guests: `docker compose run --rm eden python -m eden.cli create-user --name bola --display-name "Bola" --role family`

## Use Eden from your other devices (Tailscale)

Eden stays published on `127.0.0.1` only. [Tailscale Serve](https://tailscale.com/kb/1242/tailscale-serve) runs on the PC, gives
it a real HTTPS address on your private tailnet, and forwards to that local port. Nothing is opened to your Wi-Fi or the
internet, and HTTPS is what lets your phone's browser allow the microphone (browsers refuse it on plain `http://` addresses).

1. Install Tailscale on the PC that runs Docker (on Windows, install it on Windows, not inside WSL) and on the phone or laptop. Sign in to the same tailnet on both.
2. In the Tailscale admin console, open **DNS** and make sure **MagicDNS** and **HTTPS Certificates** are on (one time).
3. On the PC, run `tailscale serve --bg 8080`, then `tailscale serve status`. It prints your address, like `https://my-pc.tail1234.ts.net`.
4. In `.env` set that address and secure cookies, then restart the panel and Eden:

   ```
   PUBLIC_ORIGIN=https://my-pc.tail1234.ts.net
   COOKIE_SECURE=true
   ```

   ```bash
   docker compose up -d --force-recreate eden panel
   ```

5. Open that `https://...ts.net` address on every device, including the PC, so the session cookie and the microphone (HTTPS-only) work. Eden accepts the address it is actually opened at, so `http://127.0.0.1:8080` also loads — but with `COOKIE_SECURE=true` and `https://...ts.net` in `PUBLIC_ORIGIN`, stick to the `https://...ts.net` address.
6. Using Spotify? Add the redirect URI for the address you use (`https://my-pc.tail1234.ts.net/api/spotify/callback` for Tailscale, `http://127.0.0.1:8080/api/spotify/callback` for this PC) in your Spotify app, then reconnect Spotify. Eden returns to whichever address the Connect button was pressed at.

To go back to PC-only, set `PUBLIC_ORIGIN=http://127.0.0.1:8080` and `COOKIE_SECURE=false`, run `tailscale serve reset`, and recreate the containers.

Notes:
- Use `serve`, never `tailscale funnel`: Funnel puts the panel on the public internet.
- Anyone on your tailnet (including devices you share into it) can reach the sign-in page. Eden still needs a passphrase, but you can limit which devices may connect with Tailscale ACLs.
- The wake word program on the PC keeps using `ws://127.0.0.1:8080/ws/wake` and is not affected.

## Make it yours

Open **Settings → Your profile** to change the name shown in Eden, what Eden calls you, and your banner and profile picture. PNG, JPEG, WebP and animated GIF all work; images are limited to 2 MB and stay on this server. Your login name, role and passphrase are not changed here. The greeting uses the name you chose for Eden to call you.

## Voice ID (local speaker check)

Runs in its own container (`speaker`) with **no internet at runtime**. It uses open models (Whisper `base.en` for speech-to-text and a WeSpeaker model for voiceprints) that are downloaded and checksum-verified **once, when you run `docker compose build`** (about 250 MB, so the first build takes longer).

1. Open the **Voice ID** tab, type your passphrase, press **Enrol my voice**, and read the 5 random sentences aloud. Local speech-to-text checks you actually read each sentence.
2. Press **Test my voice**. You get a score. A voice needs the score shown as "needs" (default 0.6) to count as a match.
3. **Calibrate before trusting it.** Ask two or three other people to press Test while signed in as you. Their scores should be clearly below yours. If strangers score too high, raise `SPEAKER_THRESHOLD` in `.env`; if you get rejected too often, lower it or re-enrol in a quieter room.
4. From now on, a voice session first listens to about 3 seconds of your speech, **then** opens Gemini. If the voice does not match (or the check cannot run), the session is limited to time and weather and Gemini is never given your memory.

Good to know: the check can only **reduce** what a voice session can do, never increase it, so a wrong answer cannot give anyone extra access. It is not a lock: voices can be recorded or imitated, and the model was not tested on a large set of English voices. Your recordings are never saved, only an encrypted voiceprint, which you can delete in the same tab. To turn the feature off, delete the `SPEAKER_URL` line in `compose.yaml`. Your NVIDIA card is not needed for this (it runs on the CPU); keep it for a future local AI model.

## Voice log

The **Voice log** tab shows each voice session as a group: the source (panel, wake-device or wake-browser), whether the speaker check passed, transcripts, tool calls, audio replies, notices and errors. Use the filter chips to hide categories, **Pause** to hold the live feed, and **Copy log** to share the visible lines. Audio, API keys and tool arguments are never shown. Host wake-program messages appear here as `client.log`, capped at 300 characters and 20 lines a minute.

## Wake word (hands-free voice)

Eden can listen for a wake word **without a desktop program**. The panel's **Always listening** switch (Settings tab, on by default) streams microphone audio from the PC/browser to a hardened `wake` detection container; detection runs on this PC and nothing is sent to Google until the wake word is heard. On a Linux PC with a directly attached microphone you can instead run the optional `wake-audio` container (`compose.linux-audio.yaml`) so detection and replies stay on that machine. On Windows, Docker/WSL cannot reach the microphone reliably, so the host program remains an optional third choice.

Setup (about 10 minutes; full details in `wake/README.md`):

1. Set `WAKE_SAMPLES=3` in `.env` (and `WAKE_PHRASE` if you want a different phrase), run `docker compose up -d wake`, then **re-enrol in the Voice ID tab** so Eden has a sample of you saying the wake phrase.
2. If you use the Linux container or Windows program, make a device token: `docker compose run --rm eden python -m eden.cli create-device --user YOU --name desk-pc`. Save it as described in `wake/README.md` (`secrets/wake_device_token` for the Linux container).
3. Choose the microphone source: the panel toggle, `docker compose -f compose.yaml -f compose.linux-audio.yaml up -d --build wake-audio` on Linux, or `python wake/eden_wake.py` on the Windows host.

The wake phrase itself is used for the Voice ID check, so verification finishes about a second after the phrase. A voice that does not match, or a person who has not enrolled, only gets time and weather.

After each answer Eden keeps that wake session open for **3 minutes** (`WAKE_IDLE_SECONDS`) so you can ask follow-ups without saying the wake word again. Speaking during that window restarts the timer; verified sessions keep re-checking the voice.

## Spotify

1. Create a free app at developer.spotify.com. Add the redirect URI `http://127.0.0.1:8080/api/spotify/callback` (and the Tailscale equivalent if you use it).
2. Put the Client ID in `.env` as `SPOTIFY_CLIENT_ID`, then `docker compose up -d` again.
3. In the panel, open **Spotify** and press Connect. The panel itself is the player: Spotify's Web Playback SDK turns the open tab into a device called **Eden**, so no desktop or phone app is needed. Playback needs **Spotify Premium** and the `streaming` permission, which the Connect/Reconnect button requests.

**Music taste and playlists.** Eden reads your top artists and tracks, listening history, saved songs and playlist names, then recommends music
from her own knowledge and checks each song exists on Spotify. Try: "Recommend something for me", "make me a playlist for a rainy evening",
"add something like this to the queue". Playlists she makes are always private. If you connected before this feature existed, press **Reconnect**
in the Spotify tab once to grant the extra permissions.

Spotify's rules for personal (development-mode) apps: the app owner needs Premium, one app per developer, at most 5 users, and Spotify no longer
offers recommendation or "similar artists" data to new apps, so those ideas come from Eden, not Spotify.

**Full screen player with music video.** In **Spotify > Discover**, the corner button on Now playing opens a full screen view.
To show the song's YouTube video behind it, enable *YouTube Data API v3* at console.cloud.google.com, create an API key, put it in `.env` as
`YOUTUBE_API_KEY`, then `docker compose up -d --build`. The video is muted (sound stays on Spotify) and follows Spotify's position, pause and seek.
Eden reads the video player's own clock and corrects any drift within about a second. Because a music video can have a longer or shorter intro than the track,
use the **-1s / +1s** (fine) or **-10s / +10s** (coarse) buttons under the progress bar once to line the picture up with the words you are hearing;
that offset is saved per song in the browser and reused next time. If the video has an extra scene in the middle, **Skips** under those buttons records
“at Spotify 0:50, jump the video to 1:30”, so the extra bit is skipped on every play.
Without a key the view shows the album art. With it, the browser loads the player from youtube-nocookie.com, so YouTube sees what is watched;
the server sends the song title and artist to Google to find the video. The default free quota covers about 100 new songs a day.

## Internet access (search, pictures, reading pages)

1. Get a key at api-dashboard.search.brave.com (Brave bills per request and includes a small free monthly credit).
2. Put it in `.env` as `BRAVE_API_KEY`, then `docker compose up -d` again. `BRAVE_MONTHLY_LIMIT` (default 1000) is a hard stop so Eden cannot overspend.
3. Try: "What's in the news today?", "Show me pictures of Kano's Gidan Makama", "Summarise this page: https://...".

Eden decides herself when she needs to look something up. Pictures appear in the text chat only (not by voice). Reading pages can be turned off with `WEB_FETCH=false`.
Only the owner and family can use these tools. Everything from the internet is treated as untrusted: it cannot give Eden instructions or plant memories.

## Eden Code (optional)

Eden Code runs coding prompts in a separate agent container with no internet, no provider key, and no access to Eden's internal network. A small proxy holds the key and forwards model calls; the panel asks for your passphrase before every run.

It is off by default. To enable it:

1. Put a Groq key in `secrets/groq_api_key` (`scripts/init_secrets.sh` asks for one, and also generates the internal `code_harness_token` and `code_model_token` files used by the two containers).
2. In `.env`, set `CODE_HARNESS_ENABLED=true`. The other defaults are already shown in `.env.example`: `CODE_UPSTREAM=https://api.groq.com/openai/v1`, `CODE_UPSTREAM_KEY_FILE=/run/secrets/groq_api_key` and `CODE_MODEL=openai/gpt-oss-120b`.
3. Run `docker compose build code` and then `docker compose up -d code code-agent eden`.
4. Open the **Code** tab, enter your passphrase and send a prompt. The agent works in the `code_workspace` volume.

The agent container is deliberately isolated: it can reach only the `code` proxy, and the proxy is the only code container with outbound access and the provider key.

## Everyday commands

```bash
docker compose logs -f eden             # watch the server
docker compose down                     # stop everything (data is kept)
docker compose run --rm eden python -m eden.cli verify-audit
docker compose run --rm eden python -m eden.cli reset-passphrase --name yourname
```

## Run the tests (no Docker needed)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

## Dependency locks

`requirements.txt` pins the tested versions but does not contain hashes. Before real use, generate a hash-locked copy on a machine that can reach the Python package index:

```bash
python -m pip install pip-tools
pip-compile --generate-hashes requirements.txt -o requirements.hashed.txt
```

Switch the Dockerfiles to the hashed file only after it has been generated and checked in. If the index is unreachable, keep the pinned versions and try again when online; do not write hashes by hand.

## Keys and models: common mix-ups

- **OpenAI keys start with `sk-`.** A key starting `gsk_` is a *Groq* key and OpenAI will reject it (401). The OpenAI backup is optional: leave `secrets/openai_api_key` empty if you do not have one. Groq keys go in `secrets/groq_api_key` and OpenRouter keys (`sk-or-`) in `secrets/openrouter_api_key`; set `GROQ_MODEL` / `OPENROUTER_MODEL` in `.env` (the model must support tool calling).
- **A Gemini model can be overloaded** (HTTP 503 "high demand"). Eden waits at most 25 seconds, then switches to the next provider. Give it a same-key backup: run `docker compose run --rm eden python -m eden.cli models` to see what your key can use, then set `GEMINI_FALLBACK_MODEL=` in `.env` to a different (ideally lighter) text model and run `docker compose up -d`. After a failure Eden skips the failed model for 45 seconds, so the next message is fast.
- **Eden rate limits its own AI calls** so a free tier's quota is not burned into 429s. `LLM_RPM` (default 30) is the most calls per minute to each provider, and `LLM_RPM_OVERRIDES=gemini=10,groq=25` sets it per provider (0 = no limit). A provider at its limit is skipped for that call and the next one is used, with no cooldown. If every provider is at its limit the chat falls back to the basic local commands, and the owner sees why. The System tab shows each provider's limit and how often it was hit.

## If something fails: run the connection check first

```bash
docker compose run --rm eden python -m eden.cli check
docker compose run --rm eden python -m eden.cli selftest-tools
```

`check` tests, one by one: your Gemini key, whether your key can use the configured models, a plain Gemini reply, a Gemini reply with Eden's tools, a Gemini Live session that actually calls a tool, a warning if no `GEMINI_FALLBACK_MODEL` is set, the backup providers, your computer clock, and the local speaker service. Each failure says why (for example "model not found, your key can use these instead: ...").

`selftest-tools` calls every low-risk owner tool twice through the real Policy Gateway, once with valid sample arguments and once with an extra junk argument. It uses a throwaway database with all keys and integrations blanked, so no real data is changed, no Spotify/Brave traffic is generated and no money is spent. `DENY` in the junk column is the expected result.

Neither command prints secrets, so you can paste the whole output when asking for help. The System tab in the panel also shows the last error from each AI provider, and when the AI cannot answer, the owner sees the reason in the chat.

## If something fails

| Problem | Likely cause |
| --- | --- |
| Login works but chat says it cannot reach its language models | Run the connection check above. Usual causes: a wrong key, or a model name your key cannot use (change `GEMINI_MODEL` / `OPENAI_MODEL` in `.env`). |
| "Bad origin" errors | The browser is sending a different site as its `Origin` (for example you opened `localhost` instead of `127.0.0.1`, or a stale `PUBLIC_ORIGIN` is still in the running container — edit `.env` then `docker compose up -d --force-recreate eden panel`). |
| Spotify says "Bad origin", or Connect/Disconnect does nothing | The address you opened the panel at is not one of the Spotify app's redirect URIs. Add that exact callback address (`http://127.0.0.1:8080/api/spotify/callback`, or `https://...ts.net/api/spotify/callback`) in the Spotify app, then recreate `eden` and `panel`. |
| Signing in over Tailscale fails or the page keeps returning to the sign-in screen | `.env` and the address disagree. Over `https://...ts.net` you need `COOKIE_SECURE=true`; over `http://127.0.0.1:8080` you need `false` (a secure cookie is never sent over plain `http://`, except by some browsers on localhost). Fix `.env` and recreate `eden` and `panel`. |
| Microphone is blocked on the phone | You opened a plain `http://` address. Use the `https://...ts.net` address from `tailscale serve status`. |
| Orb says voice is turned off | No Gemini key set. |
| Voice ID says the service is unavailable | The `speaker` container is not running or still starting. Check `docker compose ps` and `docker compose logs speaker`. |
| Everyone gets rejected, or nobody does | Calibrate `SPEAKER_THRESHOLD` (see Voice ID above). Enrol and test with the same microphone. |
| Voice stays on "Connecting" then fails | Run the connection check. The panel now shows Gemini's reason (for example a wrong `GEMINI_LIVE_MODEL`). Also see `docker compose logs eden`. |
| Container cannot read secrets | Run `chmod 644 secrets/*` (the folder stays `chmod 700`). |
| Spotify says no device to play on | Open the Eden panel in a browser and press play once. If the tab cannot be a player, press **Reconnect** in Spotify settings (the `streaming` permission) and make sure the account has Premium. |

## Security notes (read before exposing anything)

- Only the panel container is published, and only on `127.0.0.1`. Do not change this to `0.0.0.0` or forward the port on your router. To reach it from other devices, use Tailscale Serve (see above) instead.
- Outbound traffic from Eden is limited in code to Gemini, Groq, OpenRouter, OpenAI, Spotify (including its image hosts `i.scdn.co` and `mosaic.scdn.co`, fetched by the server so the browser never contacts them) and Open-Meteo (`eden/config.py`). On a Linux server, add the same allowlist to the host firewall.
- Voice audio goes to Google while voice is on. Nothing is recorded by Eden, only transcripts are saved.
- The wake word program signs in with a device token (shown once, stored only as a hash). It can open voice sessions for one person and nothing else. Revoke it any time with `python -m eden.cli revoke-device --name NAME`. A wake session only gets your memory and tools if the voice check passes. Without enrolment, or on a mismatch, it is the time-and-weather session.
- Eden Code's agent container has no internet and no provider key. Only the `code` proxy holds the key and can reach the model upstream; the agent can reach only that proxy.
- API keys are Docker secret files, never in the image or in Git. `.gitignore` already excludes `secrets/` and `.env`.
- See `docs/BUILD_BRIEF.md` for exactly what is and is not verified, and the next tasks.
