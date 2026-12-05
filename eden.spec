# -*- mode: python ; coding: utf-8 -*-
"""One-file, windowed PyInstaller build for the Eden desktop server.

Build with:  python -m PyInstaller --noconfirm --clean eden.spec
The result is dist/eden.exe, which the Electron shell spawns and talks to over
stdin/stdout (ready line) and 127.0.0.1 (the panel).
"""
from pathlib import Path

ROOT = Path(SPECPATH).resolve()

hiddenimports = [
    "anyio._backends._asyncio",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    # Anime bridge dependencies
    "bs4",
    "bs4.builder",
    "bs4.builder._htmlparser",
    "bs4.builder._html5lib",
    "bs4.builder._lxml",
    "bs4.dammit",
    "bs4.element",
    "bs4.formatter",
    "httpx",
    "curl_cffi",
    "curl_cffi.requests",
    "cryptography.hazmat.primitives.ciphers",
    "cryptography.hazmat.primitives.ciphers.algorithms",
    "cryptography.hazmat.primitives.ciphers.modes",
]


a = Analysis(
    [str(ROOT / "scripts" / "eden_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "web"), "web"),
        (str(ROOT / ".env.example"), "."),
        (str(ROOT / "services" / "anime_bridge"), "services/anime_bridge"),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "_pytest", "tests"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="eden",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,   # no console window; the Electron shell is the UI
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
