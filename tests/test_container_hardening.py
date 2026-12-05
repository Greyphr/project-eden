"""The anime bridge and the optional outbound proxy stay pinned, non-root and filtered."""
import re
from pathlib import Path


ROOT = Path(__file__).parents[1]


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def block(name):
    compose = read("compose.yaml")
    found = re.search(rf"^  {re.escape(name)}:[^\n]*\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)",
                      compose, re.MULTILINE | re.DOTALL)
    assert found, name
    return found.group(1)


def test_anime_bridge_and_proxy_use_the_hardened_anchor():
    anchor = read("compose.yaml").split("x-hardened:", 1)[1].split("\n\nservices:", 1)[0]
    for field in ('user: "10001:10001"', "read_only: true", "cap_drop: [ALL]",
                  "no-new-privileges:true", "pids_limit: 200", "- /tmp"):
        assert field in anchor
    for name in ("anime-bridge", "proxy"):
        assert "<<: *hardened" in block(name)
        assert "read_only: true" not in block(name)


def test_anime_bridge_runs_nonroot_and_has_a_writable_tmp():
    dockerfile = read("services/anime_bridge/Dockerfile")
    assert "PYTHONDONTWRITEBYTECODE=1" in dockerfile
    assert "USER 10001" in dockerfile
    assert "useradd --uid 10001" in dockerfile
    assert "/tmp:size=64m" in block("anime-bridge")
    assert "HOME: /tmp" in block("anime-bridge")


def test_tinyproxy_is_pinned_readonly_and_filtered():
    service = block("proxy")
    digest = "72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c"
    assert f"vimagick/tinyproxy@sha256:{digest}" in service
    assert f"# vimagick/tinyproxy:latest -> sha256:{digest}" in read("compose.yaml")
    assert "./services/tinyproxy/tinyproxy.conf:/etc/tinyproxy/tinyproxy.conf:ro" in service
    assert "./services/tinyproxy/filter:/etc/tinyproxy/filter:ro" in service

    proxy_conf = read("services/tinyproxy/tinyproxy.conf")
    assert 'Filter "/etc/tinyproxy/filter"' in proxy_conf
    assert "FilterDefaultDeny Yes" in proxy_conf
    assert "User 10001" in proxy_conf and "Group 10001" in proxy_conf
    assert "User nobody" not in proxy_conf and "Group nobody" not in proxy_conf

    allowlist = read("services/tinyproxy/filter")
    for needle in ("spotify", "generativelanguage", "aniwatchtv", "st[0-9]+",
                   "nexabloom", "distantdaydreams"):
        assert needle in allowlist
