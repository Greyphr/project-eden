import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ELECTRON = ROOT / "electron"
WEB = ROOT / "web"


def test_electron_package_points_at_the_shell():
    package = json.loads((ELECTRON / "package.json").read_text(encoding="utf-8"))
    assert package["main"] == "main.js"
    assert "electron" in package["devDependencies"]
    assert "discord-rpc" in package["dependencies"]
    assert package["scripts"]["start"] == "electron ."
    for name in ("main.js", "preload.js", "discord.js"):
        assert (ELECTRON / name).is_file()


def test_electron_shell_is_locked_down():
    main = (ELECTRON / "main.js").read_text(encoding="utf-8")
    preload = (ELECTRON / "preload.js").read_text(encoding="utf-8")
    assert "contextIsolation: true" in main
    assert "nodeIntegration: false" in main
    assert "sandbox: true" in main
    assert "setWindowOpenHandler" in main
    assert "will-navigate" in main
    assert "will-attach-webview" in main
    assert "--parent-pid" in main
    assert "eden-desktop-ready" in main
    assert "contextBridge.exposeInMainWorld('edenDesktop'" in preload
    assert "ipcRenderer.send('rpc:activity'" in preload
    assert "'rpc:enabled'" in preload or "ipcRenderer.send('rpc:enabled'" in preload
    assert "require('fs')" not in preload and "require('child_process')" not in preload


def test_discord_presence_is_optional_and_never_needs_a_key_in_the_repo():
    discord = (ELECTRON / "discord.js").read_text(encoding="utf-8")
    main = (ELECTRON / "main.js").read_text(encoding="utf-8")
    assert "require('discord-rpc')" in discord
    assert "EDEN_DISCORD_CLIENT_ID" in main
    assert "process.env.EDEN_DISCORD_CLIENT_ID || ''" in main
    assert "https://" not in discord   # it only talks to the local Discord client
    for state in ("anime", "music", "manga", "dashboard"):
        assert f"{state}:" in discord


def test_desktop_env_only_feeds_allowlisted_settings():
    main = (ELECTRON / "main.js").read_text(encoding="utf-8")
    assert "const DESKTOP_ENV_KEYS" in main
    assert "'EDEN_DISCORD_CLIENT_ID', 'EDEN_DISCORD_ASSET_KEY', 'EDEN_PYTHON'" in main
    assert "loadDesktopEnv();" in main
    assert "path.join(ROOT, '.env')" in main
    assert "if (!DEV) return;" in main


def test_panel_exposes_the_discord_toggle_and_activity_hooks():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert 'id="discord-rpc-toggle"' in html
    assert "window.edenDesktop" in js
    assert "api('/account/discord-rpc', { method: 'PUT'" in js
    assert "rpcSend('anime'" in js and "rpcSend('music'" in js and "rpcSend('manga'" in js


def test_electron_javascript_parses():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    for name in ("main.js", "preload.js", "discord.js"):
        result = subprocess.run([node, "--check", str(ELECTRON / name)], capture_output=True, text=True)
        assert result.returncode == 0, f"{name}: {result.stderr}"
