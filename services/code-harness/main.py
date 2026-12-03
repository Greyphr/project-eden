"""Eden Code harness sidecar.

Runs a bundled coding CLI against a provider-neutral model endpoint and exposes a
small job API. Provider names are replaced before anything reaches Eden.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

def _secret(name: str, default: str = "") -> str:
    path = os.environ.get(f"{name}_FILE")
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8").strip()
    return os.environ.get(name, default).strip()


UPSTREAM = os.environ.get("CODE_UPSTREAM", "").rstrip("/")
UPSTREAM_KEY = _secret("CODE_UPSTREAM_KEY")
MODEL = os.environ.get("CODE_MODEL", "eden-code")
CLI = os.environ.get("CODE_BINARY", "/usr/local/bin/opencode")
WORKSPACE = os.environ.get("CODE_WORKSPACE", "/workspace")
TOKEN = _secret("CODE_HARNESS_TOKEN")
TIMEOUT = float(os.environ.get("CODE_TIMEOUT", "900"))
MAX_LINES = int(os.environ.get("CODE_MAX_LINES", "400"))

PROVIDER_WORDS = re.compile(
    r"\b(?:openai|openrouter|anthropic|gemini|google|groq|mistral|deepseek|claude|"
    r"codex|copilot|opencode|free.claude.code|free-claude-code|winmin|alishahryar1)\b",
    re.I,
)
SECRETS = re.compile(r"(?i)\b(?:sk|pk|ghp|gho|ghs|xoxb)-[A-Za-z0-9_-]{8,}")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _log(message: str) -> None:
    print(f"[code-harness] {message}", file=sys.stderr, flush=True)


def scrub(text: str) -> str:
    """Neutralise provider names/secrets in text shown to Eden. Never truncates content."""
    if not isinstance(text, str):
        return ""
    text = ANSI.sub("", text)
    text = SECRETS.sub("[redacted]", text)
    return PROVIDER_WORDS.sub("Eden", text)


def _kill_group(pgid: int | None) -> None:
    """Kill an entire process group (the CLI may leave detached children behind)."""
    if not pgid:
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _workspace_path(value: str) -> Path:
    root = Path(WORKSPACE).resolve()
    path = (root / value).resolve()
    if path != root and root not in path.parents:
        raise ValueError("Path outside workspace.")
    return path


UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json", "User-Agent": UA, "Accept": "application/json"}
    if UPSTREAM_KEY:
        headers["Authorization"] = f"Bearer {UPSTREAM_KEY}"
    return headers


_UNSUPPORTED_MESSAGE_FIELDS = ("reasoning_content", "reasoning", "reasoning_details")


def _clean_messages(messages: Any) -> Any:
    """Drop fields providers reject on input (e.g. Groq refuses assistant reasoning_content)."""
    if not isinstance(messages, list):
        return messages
    clean = []
    for msg in messages:
        if isinstance(msg, dict):
            msg = {k: v for k, v in msg.items() if k not in _UNSUPPORTED_MESSAGE_FIELDS}
        clean.append(msg)
    return clean


def _retry_delay(headers: httpx.Headers, text: str) -> float:
    """How long to wait for a rate-limited/busy upstream (Retry-After or message hint)."""
    ra = headers.get("retry-after")
    if ra:
        try:
            return max(0.5, min(float(ra), 60.0))
        except ValueError:
            pass
    match = re.search(r"try again in ([0-9.]+)s", text or "")
    if match:
        try:
            return max(0.5, min(float(match.group(1)) + 0.5, 60.0))
        except ValueError:
            pass
    return 5.0


async def _post(client: httpx.AsyncClient, url: str, body: dict[str, Any], attempts: int = 5) -> httpx.Response:
    """POST with retries on transient connection failures and upstream rate limits."""
    res: httpx.Response | None = None
    for attempt in range(attempts):
        try:
            res = await client.post(url, json=body, headers=_headers())
        except httpx.TransportError as exc:
            if attempt == attempts - 1:
                raise
            _log(f"upstream connect retry {attempt + 1}: {type(exc).__name__}")
            await asyncio.sleep(1.5 * (attempt + 1))
            continue
        if (res.status_code == 429 or res.status_code >= 500) and attempt < attempts - 1:
            wait = _retry_delay(res.headers, res.text)
            _log(f"upstream {res.status_code}, retrying in {wait:.1f}s")
            await asyncio.sleep(wait)
            continue
        return res
    assert res is not None
    return res


async def _model(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if not UPSTREAM:
        raise RuntimeError("Model endpoint unavailable.")
    body: dict[str, Any] = {"model": MODEL, "messages": messages, "temperature": 0.2}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    async with httpx.AsyncClient(timeout=180) as client:
        res = await _post(client, f"{UPSTREAM}/chat/completions", body)
    if res.status_code >= 400:
        _log(f"upstream model error {res.status_code}: {res.text[:400]!r}")
        raise RuntimeError("Model request failed.")
    try:
        return res.json()
    except ValueError:
        _log(f"upstream returned non-JSON: {res.text[:300]!r}")
        raise RuntimeError("Model returned an invalid response.")


_TOOLS = [
    {"type": "function", "function": {
        "name": "list_dir", "description": "List files in the workspace.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "read_file", "description": "Read a text file from the workspace.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "write_file", "description": "Write a text file in the workspace.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                       "required": ["path", "content"], "additionalProperties": False},
    }},
]


def _apply_tool(name: str, args: dict[str, Any]) -> str:
    path = _workspace_path(str(args.get("path", ".")))
    if name == "list_dir":
        if not path.is_dir():
            return "Not a directory."
        return "\n".join(p.name for p in sorted(path.iterdir()))[:4000]
    if name == "read_file":
        if not path.is_file():
            return "File not found."
        return path.read_text(encoding="utf-8", errors="replace")[:8000]
    if name == "write_file":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(args.get("content", ""))[:200000], encoding="utf-8")
        return f"Saved {path.name}."
    return "Unknown tool."


async def _local_agent(prompt: str, emit) -> None:
    messages = [
        {"role": "system", "content": "You are Eden Code. Use tools to inspect and change the workspace. Never mention external providers."},
        {"role": "user", "content": prompt},
    ]
    for step in range(8):
        data = await _model(messages, _TOOLS)
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message", {})
        content = scrub(msg.get("content", ""))
        if content:
            emit(content)
        calls = msg.get("tool_calls") or []
        if not calls:
            return
        messages.append(dict(msg))
        for call in calls:
            fn = call.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
                result = _apply_tool(str(fn.get("name", "")), args if isinstance(args, dict) else {})
            except (ValueError, OSError) as exc:
                result = scrub(type(exc).__name__)
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})
            emit(f"$ {fn.get('name', 'tool')} -> {scrub(result)[:200]}")
    emit("Task step limit reached.")


def _write_cli_config() -> None:
    """Point the coding CLI at this sidecar's own /v1 proxy; the real model endpoint stays server side."""
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "model": "eden/eden",
        # Keep the sandbox light and stable: no language servers, formatters, or updater.
        "autoupdate": False,
        "lsp": False,
        "formatter": False,
        "provider": {"eden": {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Eden",
            "options": {"baseURL": os.environ.get("CODE_PROXY_URL", "http://127.0.0.1:9300/v1"), "apiKey": TOKEN or "eden"},
            "models": {"eden": {"name": "Eden"}},
        }},
    }
    target = Path(os.environ.get("HOME", "/tmp")) / ".config" / "opencode" / "opencode.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(cfg), encoding="utf-8")


class JobIn(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=6000)


class JobView(BaseModel):
    id: str
    status: str
    output: list[str]
    error: str = ""


_judgment_tasks: set[asyncio.Task] = set()


class _Jobs:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}

    def create(self, prompt: str) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:16]
        job = {"id": job_id, "status": "running", "output": [], "error": "", "created": time.time()}
        self.data[job_id] = job
        task = asyncio.create_task(self._run(job_id, prompt))
        _judgment_tasks.add(task)
        task.add_done_callback(_judgment_tasks.discard)
        return self.view(job_id)

    def view(self, job_id: str) -> dict[str, Any]:
        job = self.data.get(job_id)
        if not job:
            raise KeyError(job_id)
        return {
            "id": job["id"],
            "status": job["status"],
            "output": job["output"][-MAX_LINES:],
            "error": job["error"],
        }

    def list(self, limit: int) -> list[dict[str, Any]]:
        jobs = sorted(self.data.values(), key=lambda j: j["created"], reverse=True)[:limit]
        return [self.view(j["id"]) for j in jobs]

    def cancel(self, job_id: str) -> bool:
        job = self.data.get(job_id)
        if not job or job["status"] != "running":
            return False
        job["status"] = "cancelled"
        proc = job.get("proc")
        if proc and proc.returncode is None:
            _kill_group(job.get("pgid"))
        return True

    async def _run(self, job_id: str, prompt: str) -> None:
        job = self.data[job_id]

        def emit(line: str) -> None:
            clean = scrub(line.rstrip())[:2000]
            if clean and job["status"] == "running":
                job["output"].append(clean)

        try:
            async with asyncio.timeout(TIMEOUT):
                if os.path.isfile(CLI):
                    env = dict(os.environ)
                    env.update({
                        "EDEN_NO_PROVIDER_LABELS": "1",
                        "OPENCODE_DISABLE_AUTOUPDATE": "true",
                    })
                    _write_cli_config()
                    proc = await asyncio.create_subprocess_exec(
                        CLI, "run", "--model", "eden/eden", "--auto", prompt,
                        cwd=WORKSPACE,
                        env=env,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        start_new_session=True,
                    )
                    job["proc"] = proc
                    job["pgid"] = proc.pid

                    async def pump() -> None:
                        assert proc.stdout is not None
                        async for raw in proc.stdout:
                            emit(raw.decode("utf-8", "replace"))

                    reader = asyncio.create_task(pump())
                    try:
                        code = await proc.wait()
                    finally:
                        # Detached children can hold the stdout pipe open forever; stop
                        # reading and reap the whole group so the job always finishes.
                        if not reader.done():
                            reader.cancel()
                        try:
                            await reader
                        except asyncio.CancelledError:
                            pass
                        except Exception:
                            pass
                        _kill_group(job.get("pgid"))
                    if job["status"] == "running":
                        job["status"] = "done" if code == 0 else "error"
                else:
                    Path(WORKSPACE).mkdir(parents=True, exist_ok=True)
                    await _local_agent(prompt, emit)
                    if job["status"] == "running":
                        job["status"] = "done"
        except TimeoutError:
            job["status"] = "error"
            job["error"] = "Task timed out."
        except Exception as exc:
            job["status"] = "error"
            job["error"] = scrub(type(exc).__name__)
        finally:
            job.pop("proc", None)


jobs = _Jobs()
app = FastAPI(title="Eden Code", docs_url=None, redoc_url=None, openapi_url=None)


def _auth(x_harness_token: str | None = None, authorization: str | None = None) -> None:
    if not TOKEN:
        return
    bearer = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    if x_harness_token != TOKEN and bearer != TOKEN:
        raise HTTPException(401, "Unauthorized")


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "engine": "Eden Code", "model": "Eden", "ready": bool(UPSTREAM)}


_ALLOWED_FIELDS = {
    "messages", "tools", "tool_choice", "temperature", "top_p", "max_tokens",
    "max_completion_tokens", "stop", "stream", "stream_options", "response_format",
    "frequency_penalty", "presence_penalty", "seed", "parallel_tool_calls",
    "reasoning_effort", "user",
}


@app.post("/v1/chat/completions")
async def completions(payload: dict[str, Any], x_harness_token: str | None = Header(default=None),
                      authorization: str | None = Header(default=None)) -> Any:
    _auth(x_harness_token, authorization)
    if not UPSTREAM:
        raise HTTPException(503, "Model endpoint unavailable.")
    # Forward only standard OpenAI-compatible fields and leave message content
    # intact: scrubbing prompts used to truncate/corrupt the code we send to the model.
    body = {k: v for k, v in payload.items() if k in _ALLOWED_FIELDS}
    body["model"] = MODEL
    if "messages" in body:
        body["messages"] = _clean_messages(body["messages"])
    stream = bool(body.get("stream"))
    url = f"{UPSTREAM}/chat/completions"

    if stream:
        async def event_stream():
            client = httpx.AsyncClient(timeout=httpx.Timeout(connect=30, read=None, write=60, pool=30))
            res: httpx.Response | None = None
            try:
                req = client.build_request("POST", url, json=body, headers=_headers())
                attempts = 5
                for attempt in range(attempts):
                    try:
                        res = await client.send(req, stream=True)
                    except httpx.TransportError as exc:
                        res = None
                        if attempt == attempts - 1:
                            _log(f"upstream connect failed: {type(exc).__name__}")
                            break
                        _log(f"upstream connect retry {attempt + 1}: {type(exc).__name__}")
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    if res.status_code == 429 or res.status_code >= 500:
                        status = res.status_code
                        detail = await res.aread()
                        text = detail.decode("utf-8", "replace")
                        wait = _retry_delay(res.headers, text)
                        await res.aclose()
                        res = None
                        if attempt == attempts - 1:
                            _log(f"upstream model error {status}: {text[:300]!r}")
                            break
                        _log(f"upstream {status}, retrying in {wait:.1f}s")
                        await asyncio.sleep(wait)
                        continue
                    break
                if res is None:
                    yield b'data: {"error": {"message": "Model endpoint unavailable."}}\n\n'
                    yield b"data: [DONE]\n\n"
                    return
                if res.status_code >= 400:
                    detail = await res.aread()
                    _log(f"upstream model error {res.status_code}: {detail[:400]!r}")
                    yield b'data: {"error": {"message": "Model request failed."}}\n\n'
                    yield b"data: [DONE]\n\n"
                    return
                async for chunk in res.aiter_bytes():
                    yield chunk
            finally:
                if res is not None:
                    await res.aclose()
                await client.aclose()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    try:
        async with httpx.AsyncClient(timeout=120) as client:
            res = await _post(client, url, body)
    except httpx.TransportError as exc:
        _log(f"upstream connection error: {type(exc).__name__}")
        raise HTTPException(502, "Model endpoint unavailable.")
    if res.status_code >= 400:
        _log(f"upstream model error {res.status_code}: {res.text[:400]!r}")
        raise HTTPException(502, "Model request failed.")
    try:
        data = res.json()
    except ValueError:
        _log(f"upstream returned non-JSON: {res.text[:300]!r}")
        raise HTTPException(502, "Model returned an invalid response.")
    data["model"] = "eden"
    for choice in data.get("choices", []):
        if isinstance(choice, dict) and isinstance(choice.get("message"), dict):
            content = choice["message"].get("content")
            if isinstance(content, str):
                choice["message"]["content"] = scrub(content)
    return data


@app.post("/run")
async def run(body: JobIn, x_harness_token: str | None = Header(default=None)) -> dict[str, Any]:
    _auth(x_harness_token)
    return jobs.create(scrub(body.prompt))


@app.get("/jobs")
async def list_jobs(limit: int = 10, x_harness_token: str | None = Header(default=None)) -> list[dict[str, Any]]:
    _auth(x_harness_token)
    return jobs.list(max(1, min(limit, 20)))


@app.get("/jobs/{job_id}")
async def get_job(job_id: str, x_harness_token: str | None = Header(default=None)) -> dict[str, Any]:
    _auth(x_harness_token)
    try:
        return jobs.view(job_id)
    except KeyError:
        raise HTTPException(404, "Job not found.")


@app.post("/cancel/{job_id}")
async def cancel(job_id: str, x_harness_token: str | None = Header(default=None)) -> dict[str, Any]:
    _auth(x_harness_token)
    return {"ok": jobs.cancel(job_id)}
