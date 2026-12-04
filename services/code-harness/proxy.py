"""Eden Code model gateway and control plane.

The coding agent runs in a separate container with no internet, no provider
key, and no access to Eden's internal network. This process is the only part of
the harness that holds the upstream key and talks to the model provider.
"""
from __future__ import annotations

import asyncio
import hmac
import os
import re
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
CONTROL_TOKEN = _secret("CODE_HARNESS_TOKEN")
MODEL_TOKEN = _secret("CODE_MODEL_TOKEN")
RUNNER = os.environ.get("CODE_RUNNER_URL", "http://code-agent:9300").rstrip("/")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def _same(given: str, expected: str) -> bool:
    if not given or not expected:
        return False
    return hmac.compare_digest(given, expected)


def _control(x_harness_token: str | None) -> None:
    if not _same(x_harness_token or "", CONTROL_TOKEN):
        raise HTTPException(401, "Unauthorized")


def _model(authorization: str | None) -> None:
    bearer = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    if not _same(bearer, MODEL_TOKEN):
        raise HTTPException(401, "Unauthorized")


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


def _log(message: str) -> None:
    import sys
    print(f"[code-harness] {message}", file=sys.stderr, flush=True)


class JobIn(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=6000)


class _Forwarder:
    def __init__(self, base: str) -> None:
        self.base = base

    async def call(self, method: str, path: str, *, body: dict[str, Any] | None = None,
                   params: dict[str, Any] | None = None) -> Any:
        if not self.base:
            raise HTTPException(503, "Code runner is unavailable.")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=30, write=30, pool=10)) as client:
                res = await client.request(method, f"{self.base}{path}", json=body, params=params)
        except httpx.HTTPError:
            raise HTTPException(502, "Code runner is unavailable.")
        if res.status_code >= 400:
            try:
                detail = res.json().get("detail")
            except (ValueError, AttributeError):
                detail = None
            raise HTTPException(res.status_code, detail or "Code runner error.")
        try:
            return res.json()
        except ValueError:
            raise HTTPException(502, "Code runner returned invalid data.")


_runner = _Forwarder(RUNNER)
app = FastAPI(title="Eden Code", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health() -> dict[str, Any]:
    runner_ok = False
    if RUNNER:
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                res = await client.get(f"{RUNNER}/health")
                runner_ok = res.status_code == 200 and bool(res.json().get("ok"))
        except (httpx.HTTPError, ValueError):
            pass
    ready = bool(UPSTREAM and UPSTREAM_KEY and CONTROL_TOKEN and MODEL_TOKEN and runner_ok)
    return {"ok": ready, "engine": "Eden Code", "model": "Eden", "ready": ready}


@app.post("/v1/chat/completions")
async def completions(payload: dict[str, Any], authorization: str | None = Header(default=None)) -> Any:
    _model(authorization)
    if not UPSTREAM:
        raise HTTPException(503, "Model endpoint unavailable.")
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
    return data


@app.post("/run")
async def run(body: JobIn, x_harness_token: str | None = Header(default=None)) -> Any:
    _control(x_harness_token)
    return await _runner.call("POST", "/run", body={"prompt": body.prompt})


@app.get("/jobs")
async def list_jobs(limit: int = 10, x_harness_token: str | None = Header(default=None)) -> Any:
    _control(x_harness_token)
    return await _runner.call("GET", "/jobs", params={"limit": max(1, min(limit, 20))})


@app.get("/jobs/{job_id}")
async def get_job(job_id: str, x_harness_token: str | None = Header(default=None)) -> Any:
    _control(x_harness_token)
    return await _runner.call("GET", f"/jobs/{job_id}")


@app.post("/cancel/{job_id}")
async def cancel(job_id: str, x_harness_token: str | None = Header(default=None)) -> Any:
    _control(x_harness_token)
    return await _runner.call("POST", f"/cancel/{job_id}")


_ALLOWED_FIELDS = {
    "messages", "tools", "tool_choice", "temperature", "top_p", "max_tokens",
    "max_completion_tokens", "stop", "stream", "stream_options", "response_format",
    "frequency_penalty", "presence_penalty", "seed", "parallel_tool_calls",
    "reasoning_effort", "user",
}
