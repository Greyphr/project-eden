# Eden wake word (hands-free voice)

A small program for the PC with the microphone. It listens for a wake word, and when it hears it, it opens an Eden voice
session. No button. **Run it on Windows itself, not inside WSL or Docker** (they cannot reach the microphone reliably).

**Privacy.** Until the wake word is heard, audio is analysed on this PC and thrown away, apart from the last 2 seconds
held in memory. After the wake word, audio goes to your Eden, and from there to Google (Gemini Live), exactly like the Start voice button.

**How the voice check gets quicker.** The 2 seconds before the wake word are sent first, so they contain you saying the wake
phrase. Eden uses that audio for the Voice ID check instead of waiting for several fresh seconds of speech. In practice you say
"Hey Jarvis, what's the weather?" in one go, and the check finishes about 1 to 2 seconds after the wake phrase.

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
| It ends too soon or too late after you stop talking | `--idle-seconds` (default 8) and `--no-speech-seconds` (default 10) |

## Security

The token only lets this program open voice sessions for one person. It cannot log in to the panel or approve anything. If the
PC is lost or shared, revoke it: `docker compose run --rm eden python -m eden.cli revoke-device --name desk-pc`.
`ws://127.0.0.1` is only safe because it never leaves this PC. Do not point `--url` at another machine without HTTPS.
