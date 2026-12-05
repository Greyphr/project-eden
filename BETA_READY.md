# Eden Desktop — Beta Readiness Checklist

> **Goal:** Package Eden as a single `.exe` (via PyInstaller + Electron) that testers can run without Docker, with Discord Rich Presence for anime watching, and offline serial-key licensing.

---

## Your Questions Answered

### 1. "Generate Verification Key" in Settings — What is it?

**Account-level feature grant** (not the same as serial/license keys).

| Aspect | Details |
|--------|---------|
| **Who can generate** | Only `creator` or `owner` roles (`api.py:712-713`) |
| **What it does** | Creates a one-time key granting specific features to a user account |
| **Key contents** | Features list, expiry (default 30 days), bound to generating user's ID |
| **Visibility** | Shown **once only** — must be copied immediately |
| **Who can use** | Anyone with the key can apply it via `/api/account/verify-key`, but key validates `target_user_id == user.id` (line 703-704) |

**Not to be confused with:** Serial keys (offline license keys for Eden Desktop installations, validated via `eden/licensing.py`).

---

### 2. Getting "Creator" Role for Your Eden Client

**Roles defined** (`users.py:13`): `creator`, `owner`, `family`, `guest`

- `creator` = highest role; same permissions as `owner` + can generate verification keys
- Only **one** creator or owner can exist (enforced in `cli.py:73-74`)

**To become creator** (run once during initial setup):
```bash
docker compose run --rm eden python -m eden.cli create-user --name yourname --display-name "Your Name" --role creator
```

If an `owner` already exists, you must either reset the database or manually update the role in SQLite (code prevents a second creator/owner).

---

## Beta Readiness Phases

### Phase 1: Core Launcher (`eden/desktop.py`) — **Critical Path**

| # | Task | Status | Notes |
|---|------|--------|-------|
| 1.1 | Per-user data folder (Windows: `%APPDATA%\Eden`) | ✅ | `desktop.default_data_dir()`; `EDEN_DATA_DIR` overrides |
| 1.2 | Generate `MASTER_KEY` on first run; store securely | ✅ | `desktop.ensure_master_key()` writes `master_key` with `0o600` |
| 1.3 | Pick free port, bind `127.0.0.1`, set `PUBLIC_ORIGIN` | ✅ | Socket is bound before uvicorn starts, so the port cannot be stolen |
| 1.4 | Serve `web/` files with **same security headers** as Caddy | ✅ | `DesktopApp`: CSP, nosniff, permissions policy, no-store, 1 MB / 3 MB body caps |
| 1.5 | Start uvicorn (FastAPI app) in background | ✅ | `Launcher.start()` runs `uvicorn.Server` in a thread |
| 1.6 | Signal Electron when ready (port + pid) | ✅ | Single stdout JSON line `{"event":"eden-desktop-ready",...}` |
| 1.7 | Clean shutdown on Electron close | ✅ | `--parent-pid` watcher + SIGINT/SIGTERM/SIGBREAK |
| 1.8 | First-run setup screen (create owner account) | ✅ | `/setup` served until an owner exists, with cross-site POST guard |

---

### Phase 2: Electron App — **Critical Path**

| # | Task | Status | Notes |
|---|------|--------|-------|
| 2.1 | Electron main: spawn `eden/desktop.py` (PyInstaller exe) | ✅ | `electron/main.js` uses `.venv` Python in dev, bundled `eden.exe` when packaged |
| 2.2 | Load `http://127.0.0.1:<port>` in BrowserWindow | ✅ | Window opens only after the ready line; strict origin/size validation |
| 2.3 | **Discord Rich Presence** (`discord-rpc`) | ✅ | Optional dependency; inactive without `EDEN_DISCORD_CLIENT_ID` |
| 2.3a | Create Discord Application ("Eden") in Developer Portal | ⏳ | Manual: create app, upload `eden_logo`, set `EDEN_DISCORD_CLIENT_ID` |
| 2.3b | Implement **activity states** (see **Discord RPC Activity Spec** below) | ✅ | Anime > music > manga > dashboard, with pause/minimize clearing |
| 2.3c | Add **Discord RPC toggle** in Eden Settings → Integrations | ✅ | `#discord-rpc-toggle`, saved to localStorage and the backend |
| 2.3d | Forward backend events to RPC via IPC (anime watch, music play, manga read) | ✅ | Panel sends `rpc:activity`; main sanitizes before Discord |
| 2.3e | Backend: `GET/PUT /api/account/discord-rpc` for toggle persistence | ✅ | New `preferences` table + endpoints in `api.py` |
| 2.3f | Preload script: expose `electronAPI` for renderer → main IPC | ✅ | `window.edenDesktop` via contextBridge |
| 2.4 | Auto-updater (optional for beta) | ⏳ | Can defer |
| 2.4 | Auto-updater (optional for beta) | ⏳ | Can defer |

---

#### Discord RPC Activity Spec

| Activity | Trigger | Details (Discord `setActivity`) | Large Image |
|----------|---------|----------------------------------|-------------|
| **Browsing Eden Dashboard** | Home tab active, no media playing | `details: "Browsing Eden Dashboard"`<br>`state: "Home"` | Eden logo (uploaded to Discord assets) |
| **Watching Anime** | `/api/anime/watched` called or player open | `details: "Watching {anime_title}"`<br>`state: "Episode {ep_num}"`<br>`startTimestamp: Date.now()` | Anime cover art (from `/api/anime/image`) |
| **Listening to Music** | Spotify player active (`/api/spotify/player`) | `details: "Listening to {track_name}"`<br>`state: "by {artist_name}"`<br>`startTimestamp: progress_ms` | Album art (from `/api/spotify/art/{ref}`) |
| **Reading Manga** | Manga reader open (`/api/manga/pages`) | `details: "Reading {manga_title}"`<br>`state: "Chapter {chapter_num}"` | Manga cover (from `/api/manga/image`) |

**Behavior rules:**
- Only **one activity at a time** — priority: Anime > Music > Manga > Dashboard
- Clear activity when: tab closed, playback paused > 5 min, app minimized > 10 min
- **Cover art**: Must be uploaded to Discord Developer Portal as assets (keys like `anime_{session}`, `album_{id}`, `manga_{slug}`) or use external image URLs (Discord accepts HTTPS URLs for `largeImageKey` since 2023)
- **Toggle off**: Immediately clears activity and stops sending updates

---

#### Settings Integration

| Location | Setting | Storage |
|----------|---------|---------|
| **Settings → Integrations** | "Discord Rich Presence" toggle (on/off) | `localStorage.discord_rpc_enabled` + `user.preferences.discord_rpc` in DB |
| **Backend** | `GET/PUT /api/account/discord-rpc` | Returns/updates `{ enabled: true }` |
| **Frontend** | On toggle → IPC to Electron main → enable/disable RPC client | |

---

### Phase 3: PyInstaller Build — **Critical Path**

| # | Task | Status | Notes |
|---|------|--------|-------|
| 3.1 | `pyproject.toml` / spec bundling `eden/`, `web/`, secrets template | ✅ | `pyproject.toml`, `eden.spec`, `scripts/eden_entry.py`; bundles `web/` + `.env.example` |
| 3.2 | Single `.exe` output (no console window) | ✅ | `python scripts/build_desktop.py` → `dist/eden.exe` (24.3 MB, `console=False`) |
| 3.3 | Test on clean Windows (no Python, no Docker) | ⏳ | `scripts/verify_clean_windows.ps1` checks handshake, setup/argon2, headers, limits, traversal, watchdog, no-pipe start; all pass on this box, still needs a `-StrictClean` VM run |

---

### Phase 4: Serial Key Integration — **For Beta Distribution**

| # | Task | Status | Notes |
|---|------|--------|-------|
| 4.1 | Launcher reads/validates **offline license key** (`eden/licensing.py`) | ✅ | `InstallLicense.activate()` on first run |
| 4.2 | Store activated license in data folder | ✅ | `license.key` file |
| 4.3 | Feature-gate launcher based on license tier | ✅ | `license_required: true` in settings for beta builds |
| 4.4 | You generate keys via `scripts/license_tool.py issue --install-id <ID>` | ✅ | Already works |

---

### Phase 5: Anime Bridge — **Required per Your Notes**

**Decision: Run in-process (mounted FastAPI sub-app)** — no subprocess, no separate port.  
The bridge is mounted at `/anime-bridge` inside the main API when `anime_enabled=true`.  
Single `.exe` with no extra processes — testers get everything in one file.

| # | Task | Status | Notes |
|---|------|--------|-------|
| 5.1 | Shared anime parsing logic in `services/anime_bridge/main.py` | ✅ | Used by `eden/anime.py` (via EgressClient) and bridge HTTP service |
| 5.2 | Write `eden/anime_bridge.py` — re-exports FastAPI app from `services.anime_bridge.main` | ✅ | Mounted at `/anime-bridge` in `desktop.py` when `anime_enabled` |
| 5.3 | Launcher spawns bridge as child process on free port | ✅ (changed) | Runs in-process — no subprocess, no extra port |
| 5.4 | Launcher passes `anime_bridge_url` to main API | ✅ (changed) | In-process mount — `Settings.anime_bridge_url` not needed |
| 5.5 | Bridge proxies HLS (`/hls?u=...`) so browser never touches streaming CDN | ✅ | Critical for CSP/CORS — mirrors `api.py:1314-1337` |

---

#### Bridge API Spec (must match `eden/anime.py:AnimeLibrary` calls)

| Endpoint | Method | Called By | Purpose |
|----------|--------|-----------|---------|
| `/search` | GET | `anime.search()` | Search anime titles (`q`, `page`) |
| `/airing` | GET | `anime.airing()` | Currently airing (`page`, `refresh`) |
| `/details/<session>` | GET | `anime.details()` | Anime metadata |
| `/episodes/<session>` | GET | `anime.episodes()` | Episode list (`page`, `all`) |
| `/sources/<anime_session>/<episode_session>` | GET | `anime.sources()` | HLS stream URLs |
| `/image` | GET | `anime.image()` | Poster/cover images (`u`, `hq`) |
| `/hls` | GET | `anime.stream()` | **Proxy HLS playlist/segments** (`u`) |
| `/health` | GET | Launcher | Readiness check |

**Allowed upstream hosts** (enforced by bridge — same as `config.py:40-45`):
- `kaa.lt`, `kaa.si`, `kaa.to`, `kaa.rs`, `kickassanime.cx`
- `kickassanime.com.es`, `aniwatchtv.ws`, `cdn.anipixcdn.co`, `s4.anilist.co`
- `animeschedule.net`, `www.livechart.me` (news)

---

#### Launcher Integration (Option A: Launcher Spawns Both)

```python
# eden/desktop.py — inside Launcher class
async def start_bridge(self) -> int:
    port = self._pick_free_port()
    self.bridge_proc = subprocess.Popen(
        [sys.executable, "-m", "eden.anime_bridge"],
        env={**os.environ, "BRIDGE_HOST": "127.0.0.1", "BRIDGE_PORT": str(port)},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    await self._wait_for_http_ready(f"http://127.0.0.1:{port}/health")
    return port

async def start_api(self, bridge_port: int) -> int:
    api_port = self._pick_free_port()
    settings = Settings.load()
    settings.anime_bridge_url = f"http://127.0.0.1:{bridge_port}"
    # ... start uvicorn with these settings ...
    return api_port
```

---

#### Why In-Process Bridge > Subprocess/Hosted Bridge for Beta

| Concern | Hosted Bridge | Local Subprocess Bridge | **In-Process Bridge** |
|---------|---------------|-------------------------|----------------------|
| **Tester setup** | Configure URL, network access | Works out of the box | Works out of the box |
| **Reliability** | Your server must stay up | Runs on their machine | Runs on their machine |
| **CORS/CSP** | Must configure headers on your host | You control it locally | You control it locally |
| **HLS proxy bandwidth** | Your bandwidth | Their bandwidth (correct) | Their bandwidth (correct) |
| **Updates** | Deploy to your server | Ship new `.exe` | Ship new `.exe` |
| **Offline-ish** | No | Yes (only anime host requests leave) | Yes (only anime host requests leave) |
| **Process overhead** | N/A | Extra process + port | Zero overhead |
| **Frozen build issues** | N/A | `sys.executable` points to `.exe` | Works in both dev and frozen |
| **bs4/dependency issues** | N/A | Bundled in `.exe` | Bundled in `.exe` |

---

### Phase 6: Testing & Polish

| # | Task | Status |
|---|------|--------|
| 6.1 | Security headers test (CSP, nosniff, size limits) | ❌ |
| 6.2 | Port collision handling (launcher picks free port) | ❌ |
| 6.3 | First-run flow: license → setup account → open panel | ❌ |
| 6.4 | Clean shutdown (no orphaned processes) | ❌ |
| 6.5 | Discord RPC: "Watching *Swallowed Star* - Ep 26" + cover art | ❌ |

---

## Effort Estimate

| Phase | Complexity | Est. Days |
|-------|------------|-----------|
| 1. Core Launcher | High (new Python service) | 3–5 |
| 2. Electron App | Medium (standard Electron) | 2–3 |
| 3. PyInstaller Build | Medium | 1–2 |
| 4. Serial Key Integration | Low (code exists) | 1 |
| 5. Anime Bridge (subprocess) | Medium (reuses existing scraper) | 2–3 |
| 6. Testing | Medium | 2 |

**Total: ~11–16 days** for a solid beta **with local bridge included**.  
No need to defer — the subprocess approach keeps it self-contained and adds only ~2-3 days.

---

## Recommended Next Steps (Critical Path)

1. **Create `eden/desktop.py`** — the Python launcher (handles data dir, master key, port, static serving, uvicorn lifecycle, first-run setup, **spawns bridge + API**)
2. **Extract `eden/anime_lib.py`** — shared scraping logic used by both `anime.py` and `anime_bridge.py`
3. **Write `eden/anime_bridge.py`** — FastAPI bridge exposing the 8 endpoints above
4. **Set up Electron scaffold** — `package.json`, `main.js`, `preload.js`, Discord RPC integration
5. **Add PyInstaller config** — bundle `eden/`, `web/`, `anime_bridge.py` into single `.exe`
6. **Wire Discord RPC** in Electron main process (listen for anime watch events from backend)
7. **Test end-to-end** on a clean Windows VM

---

## Key Code References

| File | Purpose |
|------|---------|
| `eden/api.py:416-431` | Origin validation (must match `PUBLIC_ORIGIN`) |
| `eden/api.py:709-716` | Generate verification key endpoint |
| `eden/api.py:696-707` | Verify account key endpoint |
| `eden/api.py:1290-1337` | Anime HLS proxy (`/api/anime/hls`) — bridge must mirror this |
| `eden/api.py:1213-1225` | Anime watched endpoint — emits watch event for Discord RPC |
| `eden/api.py:986-1001` | Spotify player endpoint — source for music activity |
| `eden/api.py:1428-1450` | Manga pages endpoint — source for manga activity |
| `eden/licensing.py` | Offline serial key validation (Ed25519) |
| `eden/users.py:230-236` | Account key generation/verification |
| `eden/users.py:282-300` | Feature allowance logic |
| `eden/anime.py` | `AnimeLibrary` class — **extract scraping logic to `anime_lib.py`** |
| `eden/config.py:40-45` | Allowed anime hosts (bridge must enforce same) |
| `eden/config.py:129-132` | `license_required`, `license_public_key`, `anime_bridge_url` settings |
| `scripts/license_tool.py` | Generate offline license keys for testers |
| `scripts/init_secrets.sh` | Secret generation (master_key, authenticator_token, etc.) |

---

## Discord RPC Integration Sketch (Electron Main)

```javascript
// main.js
const { app, BrowserWindow, ipcMain } = require('electron');
const DiscordRPC = require('discord-rpc');

const rpc = new DiscordRPC.Client({ transport: 'ipc' });
const CLIENT_ID = 'YOUR_DISCORD_APPLICATION_ID'; // From Discord Developer Portal
let rpcEnabled = true; // Load from user preferences on startup

// Asset keys uploaded to Discord Developer Portal → Art Assets
const ASSETS = {
  edenLogo: 'eden_logo',
  // Anime: upload each cover as `anime_{session}` or use external HTTPS URL
  // Music: upload album art as `album_{spotify_id}`
  // Manga: upload covers as `manga_{slug}`
};

rpc.on('ready', () => {
  console.log('[Discord RPC] Connected');
  updateActivity(); // Set initial (dashboard)
});

rpc.login({ clientId: CLIENT_ID }).catch(console.error);

// ========== Activity Setters ==========

function setDashboardActivity() {
  if (!rpcEnabled) return clearActivity();
  rpc.setActivity({
    details: 'Browsing Eden Dashboard',
    state: 'Home',
    largeImageKey: ASSETS.edenLogo,
    largeImageText: 'Eden',
    instance: false,
  });
}

function setAnimeActivity({ title, episode, coverUrl, session }) {
  if (!rpcEnabled) return clearActivity();
  rpc.setActivity({
    details: `Watching ${title}`,
    state: `Episode ${episode}`,
    largeImageKey: coverUrl.startsWith('http') ? coverUrl : `anime_${session}`, // HTTPS URL or asset key
    largeImageText: title,
    startTimestamp: Date.now(),
    instance: false,
  });
}

function setMusicActivity({ track, artist, albumArtUrl, progressMs, isPlaying }) {
  if (!rpcEnabled) return clearActivity();
  if (!isPlaying) return setDashboardActivity(); // Paused → back to dashboard
  rpc.setActivity({
    details: `Listening to ${track}`,
    state: `by ${artist}`,
    largeImageKey: albumArtUrl.startsWith('http') ? albumArtUrl : `album_${albumArtUrl}`, // HTTPS URL or asset key
    largeImageText: `${track} — ${artist}`,
    startTimestamp: Date.now() - progressMs,
    instance: false,
  });
}

function setMangaActivity({ title, chapter, coverUrl, slug }) {
  if (!rpcEnabled) return clearActivity();
  rpc.setActivity({
    details: `Reading ${title}`,
    state: `Chapter ${chapter}`,
    largeImageKey: coverUrl.startsWith('http') ? coverUrl : `manga_${slug}`,
    largeImageText: title,
    instance: false,
  });
}

function clearActivity() {
  rpc.setActivity({}).catch(() => {});
}

// ========== Priority Queue (Anime > Music > Manga > Dashboard) ==========
let currentActivity = null; // { type, data, timestamp }

function updateActivity() {
  if (!currentActivity) return setDashboardActivity();
  switch (currentActivity.type) {
    case 'anime': setAnimeActivity(currentActivity.data); break;
    case 'music': setMusicActivity(currentActivity.data); break;
    case 'manga': setMangaActivity(currentActivity.data); break;
    default: setDashboardActivity();
  }
}

function setCurrentActivity(type, data) {
  currentActivity = { type, data, timestamp: Date.now() };
  updateActivity();
}

function clearCurrentActivity(type) {
  if (currentActivity?.type === type) {
    currentActivity = null;
    updateActivity();
  }
}

// ========== IPC from Renderer (Frontend) ==========
ipcMain.on('discord-rpc:anime', (_, data) => setCurrentActivity('anime', data));
ipcMain.on('discord-rpc:music', (_, data) => setCurrentActivity('music', data));
ipcMain.on('discord-rpc:manga', (_, data) => setCurrentActivity('manga', data));
ipcMain.on('discord-rpc:clear', (_, type) => clearCurrentActivity(type));

// Toggle from settings
ipcMain.on('discord-rpc:toggle', (_, enabled) => {
  rpcEnabled = enabled;
  if (!enabled) clearActivity();
  else updateActivity();
});

// ========== Backend Event Forwarding (Alternative to IPC) ==========
// Option B: Poll backend via WebSocket/SSE for real-time updates
// const ws = new WebSocket(`ws://127.0.0.1:${apiPort}/ws/voice`); // or dedicated RPC WS
// ws.on('message', (msg) => { if (msg.type === 'spotify_play') setCurrentActivity('music', msg.data); });
```

---

### Frontend Integration (Renderer → IPC)

```javascript
// In web/app.js (or a dedicated discord-rpc.js module)
let discordRpcEnabled = localStorage.getItem('discord_rpc_enabled') !== 'false';

// Anime: when episode starts playing (hook into player)
function onAnimePlay(session, title, episode, coverUrl) {
  if (!discordRpcEnabled) return;
  window.electronAPI?.send('discord-rpc:anime', { title, episode, coverUrl, session });
}
function onAnimePause() { window.electronAPI?.send('discord-rpc:clear', 'anime'); }

// Music: poll /api/spotify/player or listen to player events
async function syncMusicActivity() {
  if (!discordRpcEnabled) return;
  const res = await fetch('/api/spotify/player');
  const data = await res.json();
  if (data.playing && data.item) {
    window.electronAPI?.send('discord-rpc:music', {
      track: data.item.name,
      artist: data.item.artists.map(a => a.name).join(', '),
      albumArtUrl: data.item.album.images[0]?.url,
      progressMs: data.progress_ms,
      isPlaying: data.is_playing,
    });
  } else {
    window.electronAPI?.send('discord-rpc:clear', 'music');
  }
}

// Manga: when reader opens a chapter
function onMangaRead(slug, title, chapter, coverUrl) {
  if (!discordRpcEnabled) return;
  window.electronAPI?.send('discord-rpc:manga', { title, chapter, coverUrl, slug });
}
function onMangaClose() { window.electronAPI?.send('discord-rpc:clear', 'manga'); }

// Settings toggle
async function toggleDiscordRpc(enabled) {
  discordRpcEnabled = enabled;
  localStorage.setItem('discord_rpc_enabled', enabled);
  await fetch('/api/account/discord-rpc', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify({ enabled }),
  });
  window.electronAPI?.send('discord-rpc:toggle', enabled);
}
```

---

### Backend Endpoint (Add to `api.py`)

```python
# In create_app() — settings pane already has "Integrations" section
class DiscordRpcBody(Strict):
    enabled: bool

@app.get("/api/account/discord-rpc")
async def get_discord_rpc(user: Authed):
    prefs = services.users.get_preferences(user.id) or {}
    return {"enabled": prefs.get("discord_rpc", True)}

@app.put("/api/account/discord-rpc")
async def set_discord_rpc(body: DiscordRpcBody, user: Mutating):
    services.users.set_preference(user.id, "discord_rpc", body.enabled)
    return {"enabled": body.enabled}
```

---

### Preload Script (Expose IPC to Renderer)

```javascript
// preload.js
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('electronAPI', {
  send: (channel, data) => {
    const validChannels = ['discord-rpc:anime', 'discord-rpc:music', 'discord-rpc:manga', 'discord-rpc:clear', 'discord-rpc:toggle'];
    if (validChannels.includes(channel)) ipcRenderer.send(channel, data);
  },
  on: (channel, func) => {
    const validChannels = ['discord-rpc:status'];
    if (validChannels.includes(channel)) ipcRenderer.on(channel, (_, ...args) => func(...args));
  },
});
```

---

## First-Run Flow (Launcher Responsibility)

```
1. User runs Eden.exe
2. Launcher checks %APPDATA%\Eden\
   ├─ No license.key → Show "Enter License Key" screen
   │   └─ Validate via eden/licensing.py → Save license.key
   ├─ No master_key → Generate + store (Electron safeStorage or file)
   ├─ No eden.sqlite3 → Initialize DB (run migrations)
   └─ No owner account → Show "Create Owner Account" screen
       └─ POST /api/account/create-user (or call cli logic directly)
3. Pick free port, set PUBLIC_ORIGIN=http://127.0.0.1:<port>
4. Start uvicorn with create_app(settings)
5. When ready, print JSON: {"port": 12345, "pid": 6789}
6. Electron reads stdout, loads http://127.0.0.1:12345
7. On Electron close → kill uvicorn process group
```

---

*Generated from codebase analysis on 2026-12-05*