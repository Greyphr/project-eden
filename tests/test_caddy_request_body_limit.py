"""The panel proxy accepts a full voice-enrolment clip but still caps API request bodies."""
from pathlib import Path


def test_api_handle_permits_one_megabyte_request_bodies():
    caddyfile = (Path(__file__).parents[1] / "admin" / "Caddyfile").read_text(encoding="utf-8")
    api_block = caddyfile.split("handle /api/*", 1)[1].split("handle /ws/*", 1)[0]
    assert "request_body" in api_block
    assert "max_size 1MB" in api_block
