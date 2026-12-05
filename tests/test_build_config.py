import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_describes_the_desktop_build():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["name"] == "eden"
    assert data["project"]["requires-python"].startswith(">=3.12")
    assert "fastapi" in " ".join(data["project"]["dependencies"]).lower()
    assert any(dep.startswith("pyinstaller") for dep in data["project"]["optional-dependencies"]["build"])
    assert data["project"]["scripts"]["eden-desktop"] == "eden.desktop:main"
    assert data["tool"]["setuptools"]["packages"]["find"]["include"] == ["eden*", "services*"]
    assert data["tool"]["setuptools"]["packages"]["find"]["exclude"] == ["tests*"]


def test_spec_is_a_one_file_windowed_build_with_the_panel_and_template():
    spec = (ROOT / "eden.spec").read_text(encoding="utf-8")
    assert "console=False" in spec
    assert 'name="eden"' in spec
    assert '"web"' in spec and '".env.example"' in spec
    assert "COLLECT(" not in spec                       # one-file: binaries and data live inside the exe
    assert "a.binaries" in spec and "a.datas" in spec
    assert "uvicorn.protocols.http.h11_impl" in spec
    assert "uvicorn.protocols.websockets.websockets_impl" in spec
    assert "pytest" in spec and "excludes" in spec


def test_entry_point_and_build_script_use_the_spec():
    entry = (ROOT / "scripts" / "eden_entry.py").read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "build_desktop.py").read_text(encoding="utf-8")
    assert "from eden.desktop import main" in entry
    assert "raise SystemExit(main())" in entry
    assert "eden.spec" in script
    assert "--parent-pid" in script and "/api/health" in script


def test_windowed_build_restores_std_streams():
    desktop = (ROOT / "eden" / "desktop.py").read_text(encoding="utf-8")
    assert "def _restore_std_streams()" in desktop
    assert "sys.stdout" in desktop and "sys.stderr" in desktop
    assert "os.devnull" in desktop
    main_body = desktop.split("def main(", 1)[1]
    assert "_restore_std_streams()" in main_body.split("\n\n", 1)[0] or "_restore_std_streams()" in main_body[:400]


def test_build_requirements_pin_pyinstaller():
    req = (ROOT / "requirements-build.txt").read_text(encoding="utf-8")
    assert "requirements.txt" in req
    assert "pyinstaller==" in req.lower()


def test_build_outputs_are_ignored_by_git():
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "dist/" in ignore
    assert "build/" in ignore
    assert "electron/resources/" in ignore


def test_clean_vm_script_checks_the_frozen_contract():
    script = (ROOT / "scripts" / "verify_clean_windows.ps1").read_text(encoding="utf-8")
    assert "-StrictClean" in script
    assert "ReadLineAsync" in script                  # Electron-ready handshake over piped stdio
    assert "eden-desktop-ready" in script
    assert "eden.sqlite3" in script
    assert "--parent-pid" in script and "parent process dies" in script
    assert "First-run setup created the owner" in script   # exercises argon2 inside the frozen build
    assert "without piped stdio" in script
