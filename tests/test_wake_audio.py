"""Static checks for the optional Linux direct-audio container (hardware is not available in tests)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_linux_override_passes_sound_and_stays_hardened():
    y = read("compose.linux-audio.yaml")
    assert "wake-audio:" in y and "dockerfile: Dockerfile.audio" in y
    assert 'devices: ["/dev/snd:/dev/snd"]' in y
    assert 'group_add: ["audio"]' in y
    assert "networks: [voice_net]" in y                 # can reach eden, no internet or published port
    for line in ('user: "10001:10001"', "read_only: true", "cap_drop: [ALL]",
                 "no-new-privileges:true", "secrets: [wake_device_token]"):
        assert line in y
    assert "Docker Desktop on Windows cannot pass a microphone" in y


def test_audio_image_installs_portaudio_and_builds_the_model():
    dockerfile = read("wake/Dockerfile.audio")
    assert "libportaudio2" in dockerfile
    assert "-r requirements-audio.txt" in dockerfile
    assert "python fetch_models.py /models" in dockerfile
    assert "USER 10001" in dockerfile
    assert "sounddevice==0.5.6" in read("wake/requirements-audio.txt")


def test_linux_entry_point_reuses_the_host_session_with_container_defaults():
    src = read("wake/linux_audio.py")
    assert 'CONTAINER_URL = "ws://eden:8000/ws/wake"' in src
    assert 'TOKEN_FILE = "/run/secrets/wake_device_token"' in src
    assert "main_async(args)" in src                    # same detection, pre-roll, bounded mic queue and log relay
    assert "--list-devices" not in src or "args.list_devices" in src


def test_readme_lists_all_three_options_and_the_panel_log():
    r = read("wake/README.md").lower()
    for phrase in ("browser tab", "linux container", "windows host program", "when to use which", "client.log"):
        assert phrase in r
    assert "| option |" in r and "| use when |" in r


def test_secret_setup_creates_a_private_device_token_placeholder():
    sh = read("scripts/init_secrets.sh")
    assert "secrets/wake_device_token" in sh
    assert "chmod 600 secrets/wake_device_token" in sh
