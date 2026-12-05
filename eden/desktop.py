"""Eden Desktop launcher.

Packaged builds run this instead of Docker + Caddy. It owns the whole local stack:

* a per-user data folder (``%APPDATA%\\Eden`` on Windows) that holds the database, the
  encryption key and the licence key;
* a ``MASTER_KEY`` generated on first run and kept with restricted permissions;
* one free loopback port, with ``PUBLIC_ORIGIN`` set to match it;
* the static panel from ``web/`` served with the same security headers (and request
  body limits) Caddy applies in the self-hosted build;
* an in-process uvicorn server for ``eden.api:create_app``;
* a one-line JSON "ready" message on stdout for the Electron shell;
* a small first-run setup page so testers never need a terminal.

Run it directly with ``python -m eden.desktop`` (add ``--open`` to launch a browser).
"""
from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .api import create_app
from .config import Settings
from .licensing import InstallLicense, LicenseError
from .security import install_id

# Caddy's limits from admin/Caddyfile. Keep them in sync.
API_BODY_LIMIT = 1_000_000        # /api/*
PROFILE_BODY_LIMIT = 3_000_000    # /api/profile*
SETUP_BODY_LIMIT = 64_000

READY_EVENT = "eden-desktop-ready"

ROOT = Path(__file__).resolve().parent.parent

# License setup page - shown before the owner account setup
_LICENSE_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="dark">
  <meta name="theme-color" content="#000000">
  <title>Eden — License Key</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <div class="backdrop" aria-hidden="true"><i></i><i></i><i></i></div>
  <main class="login">
    <section class="login-card glass">
      <span class="orb xl" data-state="armed" aria-hidden="true"></span>
      <h1>Welcome to Eden</h1>
      <p class="muted">Enter your license key to activate this installation.</p>
      <p class="muted small">Your install ID: <code id="install-id" style="user-select:all;word-break:break-all;"></code></p>
      <form method="post" action="/license" autocomplete="off">
        <label>License Key
          <input name="key" maxlength="500" required autofocus placeholder="EDN1.…">
        </label>
        <button type="submit" class="wide">Activate</button>
        <p class="error" role="alert">{error}</p>
      </form>
    </section>
  </main>
  <script>
    // The install ID is injected by the server via the origin
    fetch('/api/install-id').then(r => r.json()).then(d => {
      const el = document.getElementById('install-id');
      if (el && d.install_id) el.textContent = d.install_id;
    }).catch(() => {});
  </script>
</body>
</html>
"""


# ---------------------------------------------------------------- locations
def app_root() -> Path:
    """The folder that holds ``web/`` and ``eden/``, both from source and from a PyInstaller one-file build."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def default_web_root() -> Path:
    return app_root() / "web"


def default_data_dir() -> Path:
    """Where a single user's Eden install keeps its database, key and licence."""
    override = os.environ.get("EDEN_DATA_DIR", "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        base = os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
        return Path(base) / "Eden"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Eden"
    base = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
    return Path(base) / "eden"


def ensure_master_key(data_dir: Path) -> str:
    """Return the Fernet key for this install, generating and storing it on first run."""
    from_env = os.environ.get("MASTER_KEY", "").strip()
    if from_env:
        return from_env
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "master_key"
    if path.is_file():
        key = path.read_text(encoding="utf-8").strip()
        if key:
            return key
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(key, encoding="utf-8")
    tmp.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return key


# ---------------------------------------------------------------- networking
def bind_server_socket(host: str = "127.0.0.1", port: int = 0) -> tuple[socket.socket, int]:
    """Bind and listen now so the port cannot be stolen before uvicorn starts."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.set_inheritable(True)
    return sock, sock.getsockname()[1]


def pick_free_port(host: str = "127.0.0.1") -> int:
    sock, port = bind_server_socket(host)
    sock.close()
    return port


def public_host(host: str) -> str:
    return "127.0.0.1" if host in {"0.0.0.0", "::"} else host


# ---------------------------------------------------------------- security
def build_csp(origin: str) -> str:
    """The panel CSP from admin/Caddyfile, with the real local host in connect-src."""
    hostport = urlsplit(origin).netloc
    return (
        "default-src 'none'; "
        "script-src 'self' https://sdk.scdn.co; "
        "style-src 'self'; "
        "img-src 'self' data: https://*.scdn.co https://*.spotifycdn.com; "
        "font-src 'self'; "
        "media-src 'self' blob: https://*.scdn.co https://*.spotifycdn.com; "
        "worker-src 'self' blob:; "
        f"connect-src 'self' ws://{hostport} wss://{hostport} https://api.spotify.com "
        "https://*.spotify.com https://*.scdn.co https://*.spotifycdn.com wss://*.spotify.com; "
        "frame-src https://www.youtube-nocookie.com https://sdk.scdn.co; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )


def security_headers(origin: str) -> dict[str, str]:
    return {
        "Content-Security-Policy": build_csp(origin),
        "Permissions-Policy": "microphone=(self), camera=(), geolocation=(), payment=()",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }


# ---------------------------------------------------------------- static files
_EXTRA_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".woff2": "font/woff2",
    ".wasm": "application/wasm",
}


def content_type_for(path: Path) -> str | None:
    return _EXTRA_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0]


def safe_web_path(web_root: Path, raw_path: str) -> Path | None:
    """Map a URL path to a file inside ``web_root``; None means 404 (including traversal attempts)."""
    root = Path(web_root).resolve()
    rel = unquote(raw_path or "/").replace("\\", "/").lstrip("/")
    if not rel:
        rel = "index.html"
    try:
        candidate = (root / rel).resolve()
    except OSError:
        return None
    if candidate != root and root not in candidate.parents:
        return None
    if candidate.is_dir():
        candidate = candidate / "index.html"
    if candidate.is_file():
        return candidate
    # The panel has no client-side routes today, but an extensionless path can safely fall back to index.html.
    if "." not in Path(rel).name:
        index = root / "index.html"
        return index if index.is_file() else None
    return None


async def _read_body(receive: Receive, limit: int) -> bytes:
    total = 0
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        total += len(chunk)
        if total > limit:
            raise _BodyTooLarge
        chunks.append(chunk)
        if not message.get("more_body"):
            break
    return b"".join(chunks)


class _BodyTooLarge(Exception):
    pass


def api_body_limit(path: str) -> int:
    return PROFILE_BODY_LIMIT if path.startswith("/api/profile") else API_BODY_LIMIT


# ---------------------------------------------------------------- first-run setup
_SETUP_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="dark">
  <meta name="theme-color" content="#000000">
  <title>Set up Eden</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <div class="backdrop" aria-hidden="true"><i></i><i></i><i></i></div>
  <main class="login">
    <section class="login-card glass">
      <span class="orb xl" data-state="armed" aria-hidden="true"></span>
      <h1>Welcome to Eden</h1>
      <p class="muted">Create the owner account for this installation.</p>
      <form method="post" action="/setup" autocomplete="off">
        <label>Name <input name="name" maxlength="64" required autofocus></label>
        <label>Display name <input name="display_name" maxlength="200" required></label>
        <label>Passphrase
          <input name="passphrase" type="password" minlength="12" maxlength="256" required>
        </label>
        <label>Repeat passphrase
          <input name="confirm" type="password" minlength="12" maxlength="256" required>
        </label>
        <button type="submit" class="wide">Create owner account</button>
        <p class="error" role="alert">{error}</p>
      </form>
    </section>
  </main>
</body>
</html>
"""


class SetupManager:
    """Serves the first-run screen until an owner account exists, then gets out of the way."""

    def __init__(self, users, origin: str = ""):
        self.users = users
        self.origin = origin.rstrip("/")
        self._ready = False

    def needs_setup(self) -> bool:
        if self._ready:
            return False
        try:
            if self.users.get_owner() is not None:
                self._ready = True
                return False
        except Exception:
            return True
        return True

    async def maybe_handle(self, scope: Scope, receive: Receive, send: Send, path: str) -> bool:
        if scope.get("type") != "http":
            return False
        if not self.needs_setup():
            if path == "/setup":
                await RedirectResponse("/")(scope, receive, send)
                return True
            return False
        if path == "/setup":
            if scope.get("method") == "POST":
                await self._create(scope, receive, send)
            else:
                await self._page(scope, receive, send)
            return True
        if path in {"/", "/index.html"}:
            await RedirectResponse("/setup", status_code=303)(scope, receive, send)
            return True
        return False

    async def _page(self, scope: Scope, receive: Receive, send: Send, error: str = "", status: int = 200) -> None:
        body = _SETUP_PAGE.format(error=html.escape(error))
        await HTMLResponse(body, status_code=status)(scope, receive, send)

    async def _create(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        origin = headers.get("origin", "").rstrip("/")
        if origin and self.origin and origin != self.origin:
            await PlainTextResponse("Bad origin.", status_code=403)(scope, receive, send)
            return
        if headers.get("sec-fetch-site") == "cross-site":
            await PlainTextResponse("Bad origin.", status_code=403)(scope, receive, send)
            return
        try:
            raw = await _read_body(receive, SETUP_BODY_LIMIT)
        except _BodyTooLarge:
            await self._page(scope, receive, send, "That request was too large.", 413)
            return
        form = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        name = (form.get("name") or [""])[0].strip()
        display_name = (form.get("display_name") or [""])[0].strip()
        passphrase = (form.get("passphrase") or [""])[0]
        confirm = (form.get("confirm") or [""])[0]
        if not name or not display_name:
            await self._page(scope, receive, send, "Name and display name are required.", 400)
            return
        if len(passphrase) < 12:
            await self._page(scope, receive, send, "The passphrase must be at least 12 characters.", 400)
            return
        if passphrase != confirm:
            await self._page(scope, receive, send, "The passphrases do not match.", 400)
            return
        try:
            await run_in_threadpool(self.users.create_user, name, display_name, "owner", passphrase)
        except ValueError as exc:
            await self._page(scope, receive, send, str(exc), 400)
            return
        await RedirectResponse("/", status_code=303)(scope, receive, send)


# ---------------------------------------------------------------- licence manager
_LICENSE_PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="dark">
  <meta name="theme-color" content="#000000">
  <title>Eden Licence</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <div class="backdrop" aria-hidden="true"><i></i><i></i><i></i></div>
  <main class="login">
    <section class="login-card glass">
      <span class="orb xl" data-state="armed" aria-hidden="true"></span>
      <h1>Enter your licence key</h1>
      <p class="muted">Your key starts with <code>EDN1</code>. It only works on this installation.</p>
      <form method="post" action="/license" autocomplete="off">
        <label>Licence key
          <input name="license_key" maxlength="512" required autofocus placeholder="EDN1.&hellip;">
        </label>
        <button type="submit" class="wide">Activate</button>
        <p class="error" role="alert">{error}</p>
      </form>
      <p class="muted" style="margin-top: 1rem;">Your install ID: <code>{install_id}</code></p>
    </section>
  </main>
</body>
</html>
"""


class LicenseManager:
    """Serves the licence activation screen until a valid key exists, then gets out of the way."""

    def __init__(self, data_dir: Path, public_key: str, origin: str = ""):
        self.data_dir = Path(data_dir)
        self.public_key = public_key
        self.origin = origin.rstrip("/")
        self.install_id = install_id(self.data_dir)
        self._license = InstallLicense(self.data_dir, self.public_key, self.install_id)
        self._ready = False

    def needs_license(self) -> bool:
        if self._ready:
            return False
        if self._license.info() is not None:
            self._ready = True
            return False
        return True

    async def maybe_handle(self, scope: Scope, receive: Receive, send: Send, path: str) -> bool:
        if scope.get("type") != "http":
            return False
        if not self.needs_license():
            if path == "/license":
                await RedirectResponse("/")(scope, receive, send)
                return True
            return False
        if path == "/license":
            if scope.get("method") == "POST":
                await self._activate(scope, receive, send)
            else:
                await self._page(scope, receive, send)
            return True
        if path in {"/", "/index.html"}:
            await RedirectResponse("/license", status_code=303)(scope, receive, send)
            return True
        return False

    async def _page(self, scope: Scope, receive: Receive, send: Send, error: str = "", status: int = 200) -> None:
        body = _LICENSE_PAGE.format(error=html.escape(error), install_id=self.install_id)
        await HTMLResponse(body, status_code=status)(scope, receive, send)

    async def _activate(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        origin = headers.get("origin", "").rstrip("/")
        if origin and self.origin and origin != self.origin:
            await PlainTextResponse("Bad origin.", status_code=403)(scope, receive, send)
            return
        if headers.get("sec-fetch-site") == "cross-site":
            await PlainTextResponse("Bad origin.", status_code=403)(scope, receive, send)
            return
        try:
            raw = await _read_body(receive, SETUP_BODY_LIMIT)
        except _BodyTooLarge:
            await self._page(scope, receive, send, "That request was too large.", 413)
            return
        form = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        token = (form.get("license_key") or [""])[0].strip()
        if not token:
            await self._page(scope, receive, send, "Licence key is required.", 400)
            return
        try:
            details = self._license.activate(token)
        except LicenseError as exc:
            await self._page(scope, receive, send, str(exc), 400)
            return
        await RedirectResponse("/", status_code=303)(scope, receive, send)


# ---------------------------------------------------------------- combined ASGI app
class DesktopApp:
    """Static panel + ``/api`` and ``/ws`` API in one ASGI app, with Caddy's headers and limits."""

    def __init__(self, api_app: ASGIApp, *, web_root: Path, origin: str,
                 setup: SetupManager | None = None, license_mgr: LicenseManager | None = None):
        self.api_app = api_app
        self.web_root = Path(web_root)
        self.origin = origin.rstrip("/")
        self.setup = setup
        self.license_mgr = license_mgr
        self.headers = security_headers(self.origin)

    def _secure_send(self, send: Send) -> Send:
        async def wrapped(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"server"]
                present = {k.lower() for k, _ in headers}
                for name, value in self.headers.items():
                    key = name.lower().encode("latin-1")
                    if key not in present:
                        headers.append((key, value.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        return wrapped

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "lifespan":
            await self.api_app(scope, receive, send)
            return
        send = self._secure_send(send)
        if scope.get("type") == "http":
            path = scope.get("path", "/")
            if self.license_mgr is not None and await self.license_mgr.maybe_handle(scope, receive, send, path):
                return
            if self.setup is not None and await self.setup.maybe_handle(scope, receive, send, path):
                return
            if path == "/api" or path.startswith("/api/") or path.startswith("/ws/"):
                await self._serve_api(scope, receive, send, path)
                return
            await self._serve_static(scope, receive, send, path)
            return
        await self.api_app(scope, receive, send)

    async def _serve_api(self, scope: Scope, receive: Receive, send: Send, path: str) -> None:
        limit = api_body_limit(path)
        for key, value in scope.get("headers", []):
            if key.lower() == b"content-length":
                try:
                    if int(value) > limit:
                        await PlainTextResponse("Request body too large.", status_code=413)(scope, receive, send)
                        return
                except ValueError:
                    pass
                break
        received = 0

        async def limited_receive() -> dict:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    return {"type": "http.disconnect"}
            return message

        await self.api_app(scope, limited_receive, send)

    async def _serve_static(self, scope: Scope, receive: Receive, send: Send, path: str) -> None:
        if scope.get("method") not in {"GET", "HEAD"}:
            await PlainTextResponse("Method not allowed.", status_code=405)(scope, receive, send)
            return
        target = safe_web_path(self.web_root, path)
        if target is None:
            await PlainTextResponse("Not found.", status_code=404)(scope, receive, send)
            return
        await FileResponse(target, media_type=content_type_for(target))(scope, receive, send)


# ---------------------------------------------------------------- launcher
@dataclass(frozen=True)
class ReadyInfo:
    port: int
    pid: int
    origin: str

    def line(self) -> str:
        return json.dumps({"event": READY_EVENT, **asdict(self)})


def process_alive(pid: int) -> bool:
    """True if ``pid`` is still running. Used to shut down when the Electron shell exits."""
    if pid <= 0:
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        SYNCHRONIZE = 0x00100000
        WAIT_TIMEOUT = 0x00000102
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, wintypes.DWORD(pid))
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Launcher:
    def __init__(self, *, data_dir: Path | None = None, host: str = "127.0.0.1", port: int = 0,
                 web_root: Path | None = None, setup: bool = True, log_level: str = "info"):
        self.data_dir = Path(data_dir) if data_dir is not None else default_data_dir()
        self.host = host
        self.requested_port = port
        self.web_root = Path(web_root) if web_root is not None else default_web_root()
        self.enable_setup = setup
        self.log_level = log_level
        self._sock: socket.socket | None = None
        self._server = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.info: ReadyInfo | None = None
        self._bridge_proc: subprocess.Popen | None = None

    def prepare(self) -> Settings:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        key = ensure_master_key(self.data_dir)
        os.environ["DATA_DIR"] = str(self.data_dir)
        os.environ["MASTER_KEY"] = key
        self._sock, port = bind_server_socket(self.host, self.requested_port)
        origin = f"http://{public_host(self.host)}:{port}"
        os.environ["PUBLIC_ORIGIN"] = origin
        os.environ["COOKIE_SECURE"] = "false"   # the desktop shell always talks plain HTTP to loopback
        self.info = ReadyInfo(port=port, pid=os.getpid(), origin=origin)

        # Load settings to check if license is required
        settings = Settings.load()

        # If license_required, ensure a valid license exists before proceeding
        if settings.license_required:
            public_key = settings.license_public_key
            license_mgr = InstallLicense(self.data_dir, public_key, install_id(self.data_dir))
            if license_mgr.info() is None:
                # No valid license - the DesktopApp will serve the license page
                pass

        return settings

    def build_app(self, settings: Settings) -> DesktopApp:
        api_app = create_app(settings)
        manager = SetupManager(api_app.state.services.users, self.info.origin) if self.enable_setup else None

        # License manager: runs before setup, only when license_required is True
        license_mgr = None
        if settings.license_required:
            public_key = settings.license_public_key
            license_mgr = LicenseManager(self.data_dir, public_key, self.info.origin)

        # Set ANIME_BRIDGE_URL if anime bridge is running
        if self._bridge_proc is not None:
            os.environ["ANIME_BRIDGE_URL"] = f"http://127.0.0.1:{self._bridge_port}"

        return DesktopApp(api_app, web_root=self.web_root, origin=self.info.origin,
                          setup=manager, license_mgr=license_mgr)

    def start_bridge(self) -> int:
        """Start the anime bridge subprocess and return its port."""
        if self._bridge_proc is not None:
            return self._bridge_port
        import uvicorn

        # Find a free port for the bridge
        sock, port = bind_server_socket("127.0.0.1", 0)
        self._bridge_port = port
        sock.close()  # uvicorn will rebind

        # Spawn the anime bridge as a subprocess
        bridge_module = "services.anime_bridge.main:app"
        self._bridge_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", bridge_module,
             "--host", "127.0.0.1", "--port", str(port),
             "--log-level", "warning", "--access-log"],
            cwd=ROOT,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return port

    def start(self) -> ReadyInfo:
        if self.info is not None:
            return self.info
        settings = self.prepare()

        # Start anime bridge if enabled
        if settings.anime_enabled:
            self.start_bridge()

        app = self.build_app(settings)
        import uvicorn

        config = uvicorn.Config(app, host=self.host, port=self.info.port, log_level=self.log_level,
                                access_log=False, server_header=False, proxy_headers=False)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, kwargs={"sockets": [self._sock]},
                                        name="eden-uvicorn", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 30
        while not self._server.started:
            if not self._thread.is_alive():
                raise RuntimeError("Eden stopped while starting up. See the log above for the cause.")
            if time.monotonic() > deadline:
                self.stop()
                raise RuntimeError("Eden did not become ready in time.")
            time.sleep(0.05)
        return self.info

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=15)
            self._thread = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._server = None
        if self._bridge_proc is not None:
            self._bridge_proc.terminate()
            try:
                self._bridge_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._bridge_proc.kill()
            self._bridge_proc = None

    def wait(self, *, parent_pid: int = 0) -> None:
        """Block until a signal, the parent process exiting, or the server stopping."""
        handlers: dict[int, object] = {}

        def _request_stop(_signum=None, _frame=None) -> None:
            self._stop.set()

        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                handlers[sig] = signal.signal(sig, _request_stop)
            except (ValueError, OSError):
                pass
        try:
            while not self._stop.is_set():
                if self._thread is None or not self._thread.is_alive():
                    break
                if not process_alive(parent_pid):
                    break
                time.sleep(0.25)
        finally:
            for sig, handler in handlers.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass

    def run(self, *, parent_pid: int = 0, open_browser: bool = False) -> ReadyInfo:
        try:
            info = self.start()
            print(info.line(), flush=True)
            if open_browser:
                webbrowser.open(info.origin)
            self.wait(parent_pid=parent_pid)
            return info
        finally:
            self.stop()


def _restore_std_streams() -> None:
    """Windowed PyInstaller builds start with ``sys.stdout``/``sys.stderr`` set to None. Electron still passes pipe
    handles, so reopen them; when the exe is double-clicked without a console, fall back to devnull so logging and
    the ready line can never crash the app."""
    for name, fd in (("stdout", 1), ("stderr", 2)):
        if getattr(sys, name) is not None:
            continue
        try:
            stream = open(fd, "w", encoding="utf-8", errors="replace", closefd=False)
        except OSError:
            stream = open(os.devnull, "w", encoding="utf-8")
        setattr(sys, name, stream)


def main(argv: list[str] | None = None) -> None:
    _restore_std_streams()
    parser = argparse.ArgumentParser(prog="eden.desktop", description="Run Eden as a local desktop app.")
    parser.add_argument("--data-dir", type=Path, default=None, help="where the database, key and licence live")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="0 picks a free port")
    parser.add_argument("--parent-pid", type=int, default=0, help="exit when this process (the Electron shell) ends")
    parser.add_argument("--no-setup", action="store_true", help="disable the first-run setup screen")
    parser.add_argument("--open", action="store_true", dest="open_browser", help="open the panel in a browser")
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    Launcher(data_dir=args.data_dir, host=args.host, port=args.port, setup=not args.no_setup,
             log_level=args.log_level).run(parent_pid=args.parent_pid, open_browser=args.open_browser)


if __name__ == "__main__":
    main()
