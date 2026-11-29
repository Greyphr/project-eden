You are working in the Eden repo (Python 3.12, FastAPI, SQLite, Docker Compose, Caddy panel, vanilla JS front end).
Rules:
- Keep the security model: all tool calls go through PolicyGateway, outbound HTTP goes through EgressClient's host allowlist (config.ALLOWED_HOSTS), containers stay hardened (non-root 10001, read_only, cap_drop ALL), the panel has a strict CSP (no inline scripts or styles; insert server text with textContent only).
- Never log or return API keys, tokens, passphrases or audio. Use eden.audit.redact and eden.llm.types.scrub.
- Do not loosen unrelated tests. When a test must change, change only what the task says and explain why in your summary.
- Add or update tests for every behaviour you change. Run `pytest` before finishing. If dependencies are missing, say so instead of skipping tests.
- Make the smallest change that satisfies the task. Do not refactor unrelated code.
- End with a short summary: files changed, tests added, anything you could not verify.