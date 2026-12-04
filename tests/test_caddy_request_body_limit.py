"""The panel proxy accepts a full voice-enrolment clip but still caps API request bodies.
Profile uploads have a higher limit (3 MB) for 2 MB images."""
from pathlib import Path


def test_api_handle_permits_one_megabyte_request_bodies():
    caddyfile = (Path(__file__).parents[1] / "admin" / "Caddyfile").read_text(encoding="utf-8")
    api_block = caddyfile.split("handle /api/*", 1)[1].split("handle /ws/*", 1)[0]
    assert "request_body" in api_block
    assert "max_size 1MB" in api_block


def test_api_profile_handle_permits_three_megabyte_request_bodies():
    caddyfile = (Path(__file__).parents[1] / "admin" / "Caddyfile").read_text(encoding="utf-8")
    profile_block = caddyfile.split("handle /api/profile*", 1)[1].split("handle /api/*", 1)[0]
    assert "request_body" in profile_block
    assert "max_size 3MB" in profile_block


def test_csp_websocket_source_follows_the_requested_host():
    """Voice WebSockets must be allowed on the Tailscale name too, so the CSP cannot pin 127.0.0.1."""
    caddyfile = (Path(__file__).parents[1] / "admin" / "Caddyfile").read_text(encoding="utf-8")
    csp = next(line for line in caddyfile.splitlines() if "Content-Security-Policy" in line)
    assert "ws://{http.request.hostport}" in csp
    assert "wss://{http.request.hostport}" in csp
    assert "127.0.0.1" not in csp
