"""A fresh clone can create every secret that compose mounts."""
import re
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_every_compose_secret_is_created_or_asked_for():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "init_secrets.sh").read_text(encoding="utf-8")
    names = set(re.findall(r"file:\s*\./secrets/([A-Za-z0-9_]+)", compose))
    assert names
    missing = sorted(name for name in names if name not in script)
    assert not missing, f"scripts/init_secrets.sh never creates: {', '.join(missing)}"


def test_code_harness_tokens_are_generated_without_prompting():
    script = (ROOT / "scripts" / "init_secrets.sh").read_text(encoding="utf-8")
    assert "for name in code_harness_token code_model_token" in script
    assert "Generated secrets/$name" in script


def test_readme_documents_the_optional_code_harness():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "## Eden Code (optional)" in readme
    assert "CODE_HARNESS_ENABLED=true" in readme
    assert "code_harness_token" in readme and "code_model_token" in readme
