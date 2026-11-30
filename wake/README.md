# Eden wake word (hands-free voice)

A small program for the PC with the microphone. It listens for a wake word, and when it hears it, it opens an Eden voice
session. No button. There are three ways to supply the microphone; pick the one that matches your machine below.

**Privacy.** Until the wake word is heard, audio is analysed on the device with the microphone and thrown away, apart from
the last 2 seconds held in memory. After the wake word, audio goes to your Eden, and from there to Google (Gemini Live),
exactly like the Start voice button. Program log lines are sent to Eden during a session only, capped at 300 characters
and 20 lines a minute, and appear in the panel's Voice log as `client.log`.

**How the voice check gets quicker.** The 2 seconds before the wake word are sent first, so they contain you saying the wake
phrase. Eden uses that audio for the Voice ID check instead of waiting for several fresh seconds of speech. In practice you say
"Hey Jarvis, what's the weather?" in one go, and the check finishes about 1 to 2 seconds after the wake phrase.

## Three audio options

Short version — **when to use which**:

| Option | Use when | Where the wake word is detected |
|---|---|---|
| Browser tab (panel "Always listening") | You just want hands-free voice in the panel, or the microphone is only available to the browser | In the offline `wake` detection container |
| Linux container (`wake-audio`) | A Linux PC with a directly attached microphone, and you want a service rather than a desktop program | In the container, using the same local model as the host program |
| Windows host program (`eden_wake.py`) | Windows with a microphone; WSL/Docker cannot reach it reliably | On the Windows host, before anything is sent |

**Do not use the Linux container on Windows Docker Desktop** — it cannot pass a microphone through. Use the Windows host program there.

### Browser tab (panel)

`docker compose up -d wake` builds a hardened detector that has no microphone and no internet at runtime. The ONNX models are downloaded and checksum-checked only at build time. A client on the PC with the microphone streams 20 ms PCM16 16 kHz mono frames to `ws://.../stream` after sending `{"type": "auth", "token": "..."}` with the shared secret from `/run/secrets/wake_internal_token`; on detection it gets a `wake` event followed by the pre-roll frames, then sends `{"type": "resume"}` to re-arm. Turn it on with the panel's "Always listening" toggle. The other two options keep using their own local model.

### Linux container (direct audio)

The optional override passes `/dev/snd` into a hardened `wake-audio` container. It uses the same local detection, pre-roll and voice session code as the host program, and sends replies to the host's speakers.

1. Create a device token (shown once) as in step 3 below, but save it as the only line of `secrets/wake_device_token`:
   `docker compose run --rm eden python -m eden.cli create-device --user YOURNAME --name linux-pc`
2. List audio devices if needed: `docker compose -f compose.yaml -f compose.linux-audio.yaml run --rm wake-audio python linux_audio.py --list-devices`
3. Start it: `docker compose -f compose.yaml -f compose.linux-audio.yaml up -d --build wake-audio`

If `/dev/snd` is owned by a group other than `audio` on your host, change `group_add` in `compose.linux-audio.yaml` to that numeric group ID. This container has no internet and publishes no port; it reaches Eden over the internal `voice_net`.

### Windows host program

The rest of this README is the Windows setup. **Run it on Windows itself, not inside WSL or Docker.**

## Set up

1. **Turn it on in Eden.** In `.env` set `WAKE_PHRASE=Hey Jarvis` and `WAKE_SAMPLES=3` (see `.env.example`), then
   `docker compose up -d`.
2. **Enrol again.** Voice ID tab, passphrase, Enrol. It now asks for your 5 sentences **plus 3 that start with the wake phrase**.
   This makes the voiceprint match what the wake word produces. Enrol in the room and with the microphone you will really use.
3. **Make a device token** (shown once):
   `docker compose run --rm eden python -m eden.cli create-device --user YOURNAME --name desk-pc`
   Save it as the only line of `%USERPROFILE%\.eden-wake\token` (create the folder).
4. **Install the program on Windows** (Python 3.11 or 3.12 from python.org). In PowerShell, in this `wake` folder:
   ```
   py -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   python eden_wake.py --list-devices
   python eden_wake.py
   ```
   The first run downloads the wake word models. Say "Hey Jarvis".
5. **Start it at sign-in** (optional): press Win+R, type `shell:startup`, and put a shortcut to `start_eden_wake.bat` there.

Eden must be running (`docker compose up -d`) for it to answer. The program says so if it cannot reach Eden, and keeps listening.

## What you will see

```
12:01:07 Wake word heard.
12:01:08 Voice verified. (score 0.78, needs 0.6, 2.0 s of speech, 410 ms)
12:01:08 Listening.
```
"ms" is how long the server took to check your voice. If you are not enrolled, or the voice does not match, you get a limited
session (time and weather only), or no session at all if `WAKE_MISMATCH=ignore`.

During a session those same lines are sent to Eden and shown in the panel's Voice log with the device name (`client.log`).
They are limited to 300 characters each and 20 lines per minute on both sides, and a logging failure cannot stop the audio.

## A wake word of your own ("Hey Eden")

The stock models include "hey jarvis", "alexa" and "hey mycroft". Eden's name is not one of them. openWakeWord can train a
custom model from synthetic speech (see the training notebook in the openWakeWord project). When you have `hey_eden.onnx`:
run `python eden_wake.py --model C:\path\hey_eden.onnx`, set `WAKE_PHRASE=Hey Eden` in `.env`, restart Eden, and **enrol again**.

## Tuning

| Problem | Try |
|---|---|
| It wakes when nobody said it | `--threshold 0.6` or `0.7`, or `--hits 2` |
| It misses you | `--threshold 0.4`, speak a little closer, check the microphone with `--list-devices` and `--input-device` |
| Your right voice is rejected | enrol again in the real room; `WAKE_CHECK_SECONDS=3` in `.env` (a longer sample is more accurate); then, only after testing other people, `SPEAKER_THRESHOLD` |
| Eden talks over itself or wakes on its own voice | use headphones, or keep the default (microphone muted while Eden talks) |
| You want to interrupt Eden | `--allow-barge-in` (headphones only) |
| It ends too soon or too late after you stop talking | `--idle-seconds` (default 180, the follow-up window after a reply) and `--no-speech-seconds` (default 10, if only the wake word was said) |

## Security

The token only lets this program open voice sessions for one person. It cannot log in to the panel or approve anything. If the
PC is lost or shared, revoke it: `docker compose run --rm eden python -m eden.cli revoke-device --name desk-pc`.
`ws://127.0.0.1` is only safe because it never leaves this PC. Do not point `--url` at another machine without HTTPS.
