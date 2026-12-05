"""Base images are pinned by digest, and dependency hashes are generated online."""
from pathlib import Path

ROOT = Path(__file__).parents[1]

PINS = {
    "Dockerfile": ("python:3.12-slim", "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"),
    "speaker/Dockerfile": ("python:3.12-slim", "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"),
    "wake/Dockerfile": ("python:3.12-slim", "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"),
    "services/code-harness/Dockerfile": ("python:3.12-slim", "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"),
    "services/anime_bridge/Dockerfile": ("python:3.12-slim", "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"),
    "admin/Dockerfile": ("caddy:2-alpine", "003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0"),
}


def test_every_base_image_is_pinned_with_its_source_tag():
    for path, (tag, digest) in PINS.items():
        text = (ROOT / path).read_text(encoding="utf-8")
        from_line = next(line for line in text.splitlines() if line.startswith("FROM "))
        assert from_line == f"FROM {tag}@sha256:{digest}"
        assert f"# {tag} -> sha256:{digest}" in text


def test_readme_explains_online_hash_generation():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "pip-compile --generate-hashes" in readme
    assert "index is unreachable" in readme
