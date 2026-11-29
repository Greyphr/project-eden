"""The README points people at the container-first wake setup and the new diagnostics."""
from pathlib import Path

README = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")


def test_wake_section_is_container_first_with_host_program_optional():
    wake = README.split("## Wake word", 1)[1].split("## Spotify", 1)[0]
    assert "Always listening" in wake
    assert "wake-audio" in wake and "compose.linux-audio.yaml" in wake
    assert "host program remains an optional third choice" in wake
    assert "wake/eden_wake.py" in wake


def test_voice_log_tab_is_described():
    voice_log = README.split("## Voice log", 1)[1].split("## Wake word", 1)[0]
    assert "**Voice log** tab" in voice_log
    assert "client.log" in voice_log
    assert "Audio, API keys and tool arguments are never shown" in voice_log


def test_check_and_selftest_commands_are_described():
    assert "python -m eden.cli check" in README
    assert "python -m eden.cli selftest-tools" in README
    assert "Gemini Live session that actually calls a tool" in README
    assert "throwaway database" in README and "Policy Gateway" in README
