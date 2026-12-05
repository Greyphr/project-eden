"""Build the single-file Eden desktop server with PyInstaller.

Usage:
    python scripts/build_desktop.py            # build dist/eden(.exe)
    python scripts/build_desktop.py --stage    # also copy it into electron/resources/eden/
    python scripts/build_desktop.py --smoke    # build, then launch it like Electron and check /api/health

The windowed exe prints one JSON ready line on stdout; that is how the Electron shell learns the port.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "eden.spec"
EXE_NAME = "eden.exe" if os.name == "nt" else "eden"
ARTIFACT = ROOT / "dist" / EXE_NAME


def build() -> Path:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise SystemExit("PyInstaller is not installed. Run: pip install -r requirements-build.txt") from None
    print(f"Building {ARTIFACT.name} from {SPEC.name} ...")
    result = subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(SPEC)],
        cwd=ROOT,
    )
    if result.returncode != 0:
        raise SystemExit(f"PyInstaller failed with exit code {result.returncode}")
    if not ARTIFACT.is_file():
        raise SystemExit(f"PyInstaller finished but {ARTIFACT} is missing.")
    size = ARTIFACT.stat().st_size / (1024 * 1024)
    print(f"Built {ARTIFACT} ({size:.1f} MB)")
    return ARTIFACT


def stage(artifact: Path) -> Path:
    target = ROOT / "electron" / "resources" / "eden" / EXE_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(artifact, target)
    print(f"Staged {target}")

    # Generate desktop-config.json for packaged Electron app
    config_path = target.parent / "desktop-config.json"
    config = {"LICENSE_REQUIRED": "true", "EDEN_UPDATE_APPLY": "false"}
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            match = re.match(r'^([A-Z_]+)\s*=\s*(.*)$', line)
            if match:
                key, value = match.groups()
                value = value.strip().strip('"\'')
                if key in ('EDEN_DISCORD_CLIENT_ID', 'EDEN_DISCORD_ASSET_KEY', 'EDEN_PYTHON', 'LICENSE_PUBLIC_KEY'):
                    config[key] = value
    config_path.write_text(json.dumps(config, indent=2))
    print(f"Generated {config_path}")
    return target


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    for stream in (proc.stdout, proc.stderr):
        try:
            if stream:
                stream.close()
        except OSError:
            pass


def _read_line(proc: subprocess.Popen, timeout: float) -> str:
    lines: queue.Queue[str | None] = queue.Queue()

    def reader() -> None:
        try:
            lines.put(proc.stdout.readline() if proc.stdout else None)
        finally:
            lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    try:
        line = lines.get(timeout=timeout)
    except queue.Empty:
        raise SystemExit("Timed out waiting for the ready line from the built exe.") from None
    if not line:
        stderr = ""
        if proc.poll() is not None and proc.stderr:
            stderr = proc.stderr.read()
        raise SystemExit(f"The built exe exited before it was ready. {stderr}".strip())
    return line.strip()


def smoke(artifact: Path) -> None:
    """Approximate a clean machine: drop Python variables and run the frozen exe with piped stdio."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON") and k != "MASTER_KEY"}
    env["PYTHONUNBUFFERED"] = "1"
    with tempfile.TemporaryDirectory(prefix="eden-smoke-", ignore_cleanup_errors=True) as temp:
        data_dir = Path(temp) / "data"
        proc = subprocess.Popen(
            [str(artifact), "--data-dir", str(data_dir), "--port", "0", "--parent-pid", str(os.getpid())],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=str(ROOT),
        )
        try:
            line = _read_line(proc, 60)
            info = json.loads(line)
            if info.get("event") != "eden-desktop-ready":
                raise SystemExit(f"Unexpected ready line: {line!r}")
            origin = str(info["origin"])
            with urllib.request.urlopen(origin + "/api/health", timeout=10) as resp:
                body = resp.read().decode("utf-8", "replace")
                if resp.status != 200 or "ok" not in body.lower():
                    raise SystemExit(f"Health check failed: {resp.status} {body[:200]}")
            with urllib.request.urlopen(origin + "/", timeout=10) as resp:
                page = resp.read(2048).decode("utf-8", "replace")
                if "Eden" not in page:
                    raise SystemExit("The panel HTML was not served by the frozen exe.")
            print(f"Smoke test passed: {origin} (health ok, panel served)")
        finally:
            _stop(proc)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", action="store_true", help="copy the exe into electron/resources/eden/")
    parser.add_argument("--smoke", action="store_true", help="start the exe with pipes and check /api/health")
    parser.add_argument("--skip-build", action="store_true", help="reuse the existing artifact")
    args = parser.parse_args()

    artifact = ARTIFACT if args.skip_build else build()
    if args.stage:
        stage(artifact)
    if args.smoke:
        smoke(artifact)


if __name__ == "__main__":
    main()
