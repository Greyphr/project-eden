import asyncio
import importlib.util
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from eden.code_harness import CodeHarness
from eden.config import Settings
from eden.egress import EgressClient
from eden.services import Services
from eden.tools import code as code_tools
from eden.tools.base import ToolRegistry


def test_code_harness_does_not_scrub_branding():
    """Code harness responses should NOT have provider names replaced with 'Eden'.
    The branding scrubber was removed because it corrupted code output (e.g., 'edit eden/llm/gemini.py'
    became 'edit eden/llm/Eden.py')."""
    # The CodeHarness class no longer has a neutral() function
    # This test verifies the scrubber is gone
    from eden.code_harness import CodeHarness
    assert not hasattr(CodeHarness, 'neutral')


def test_client_sends_shared_secret_and_does_not_scrub_output(settings, tmp_path):
    token_file = tmp_path / "code_token"
    token_file.write_text("harness-secret\n", encoding="utf-8")
    configured = replace(settings, code_harness_enabled=True, code_harness_token_file=str(token_file))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/run"
        assert request.headers["X-Harness-Token"] == "harness-secret"
        assert json.loads(request.content) == {"prompt": "fix the bug"}
        return httpx.Response(200, json={"ok": True, "id": "job1", "output": ["Used Claude."]})

    http = EgressClient(configured.allowed_hosts, transport=httpx.MockTransport(handler))
    result = asyncio.run(CodeHarness(configured, http).submit("fix the bug"))
    # No scrubbing - output should be exactly as returned by the harness
    assert result == {"ok": True, "id": "job1", "output": ["Used Claude."]}


def test_tools_are_hidden_unless_harness_is_available(settings):
    registry = ToolRegistry()
    code_tools.register(registry)
    services = Services(settings=settings, db=None, users=None, memory=None, audit=None, vault=None, http=None)
    services.code = CodeHarness(settings, None)
    assert "code_run" not in [d["name"] for d in registry.declarations("owner", services=services)]

    token_file = Path(settings.data_dir) / "code_token"
    token_file.write_text("secret", encoding="utf-8")
    enabled = replace(settings, code_harness_enabled=True, code_harness_token_file=str(token_file))
    services.code = CodeHarness(enabled, None)
    names = [d["name"] for d in registry.declarations("owner", services=services)]
    assert {"code_run", "code_status", "code_jobs", "code_job", "code_cancel"} <= set(names)


def test_sidecar_hides_provider_names_and_secret_patterns():
    root = Path(__file__).resolve().parent.parent / "services" / "code-harness" / "main.py"
    spec = importlib.util.spec_from_file_location("eden_code_harness_sidecar", root)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.scrub("sk-abcdefghijk Claude is great") == "[redacted] Eden is great"
    assert module.scrub("OpenAI and Copilot") == "Eden and Eden"


def test_proxy_fails_closed_and_verifies_both_tokens():
    root = Path(__file__).resolve().parent.parent / "services" / "code-harness" / "proxy.py"
    spec = importlib.util.spec_from_file_location("eden_code_proxy", root)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.CONTROL_TOKEN = "control"
    module.MODEL_TOKEN = "model"
    for given in ("", "wrong"):
        with pytest.raises(HTTPException) as exc:
            module._control(given)
        assert exc.value.status_code == 401
    module._control("control")
    for header in (None, "", "Bearer", "Bearer wrong"):
        with pytest.raises(HTTPException) as exc:
            module._model(header)
        assert exc.value.status_code == 401
    module._model("Bearer model")
    assert module._clean_messages([{"role": "assistant", "content": "x", "reasoning_content": "y"}]) == [
        {"role": "assistant", "content": "x"}]
