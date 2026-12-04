#!/usr/bin/env bash
# Creates ./secrets and ./.env. Safe to re-run: it never overwrites a key you already saved.
set -euo pipefail
cd "$(dirname "$0")/.."

mkdir -p secrets && chmod 700 secrets
[ -f .env ] || { cp .env.example .env; echo "Created .env (edit it for timezone, home location, Spotify)."; }

# Encrypts stored tokens (for example Spotify). Back this file up; if you lose it you just reconnect Spotify.
if [ ! -s secrets/master_key ]; then
  python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" > secrets/master_key
  echo "Generated secrets/master_key"
fi

# Shared secret between Eden and the local wake detection container. Never printed.
if [ ! -s secrets/wake_internal_token ]; then
  python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" > secrets/wake_internal_token
  echo "Generated secrets/wake_internal_token"
fi

# The optional Linux audio container reads a per-device token created in Eden and shown once.
# Leave a placeholder so the override can be composed; replace it before starting wake-audio.
if [ ! -e secrets/wake_device_token ]; then
  : > secrets/wake_device_token
  echo "Created empty secrets/wake_device_token; replace it with the token from 'create-device' (see wake/README.md)."
fi

# Internal secrets for the optional Eden Code harness. Both files must exist even when the harness is
# disabled, because compose mounts them whenever the eden and code services are created.
for name in code_harness_token code_model_token; do
  if [ ! -s "secrets/$name" ]; then
    python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" > "secrets/$name"
    echo "Generated secrets/$name"
  fi
done

# Eden Authenticator admin token (for generating/validating serial keys for Eden Desktop)
if [ ! -s secrets/authenticator_token ]; then
  python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" > secrets/authenticator_token
  echo "Generated secrets/authenticator_token"
fi

ask() {  # name, prompt
  if [ -s "secrets/$1" ]; then echo "secrets/$1 already set (delete the file to change it)."; return; fi
  read -r -s -p "$2 (press Enter to skip): " value; echo
  printf '%s' "$value" > "secrets/$1"
}
ask gemini_api_key "Gemini API key"
ask openai_api_key "OpenAI API key (starts sk-)"
ask groq_api_key "Groq API key (starts gsk_)"
ask openrouter_api_key "OpenRouter API key (starts sk-or-)"

# The container runs as a non-root user and must be able to read these files.
# The folder itself stays 700, so only you can browse into it.
# Use 600 for secret files so they're not world-readable (critical on /mnt/c where 700 dir doesn't protect files).
chmod 600 secrets/*
echo "Done. Next: docker compose build"
