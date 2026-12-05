'use strict';

const { app, BrowserWindow, dialog, ipcMain, session, shell } = require('electron');
const { spawn } = require('child_process');
const fs = require('fs');
const path = require('path');
const readline = require('readline');

const { DiscordPresence } = require('./discord');

const READY_EVENT = 'eden-desktop-ready';
const READY_TIMEOUT_MS = 60 * 1000;
const ROOT = path.resolve(__dirname, '..');
const DEV = !app.isPackaged;
const SOURCES = new Set(['anime', 'music', 'manga']);
const DESKTOP_ENV_KEYS = new Set(['EDEN_DISCORD_CLIENT_ID', 'EDEN_DISCORD_ASSET_KEY', 'EDEN_PYTHON']);

function loadDesktopEnv() {
  if (DEV) {
    let text;
    try {
      text = fs.readFileSync(path.join(ROOT, '.env'), 'utf8');
    } catch (_) {
      return;
    }
    for (const raw of text.split(/\r?\n/)) {
      const line = raw.trim();
      if (!line || line.startsWith('#')) continue;
      const eq = line.indexOf('=');
      if (eq < 1) continue;
      const key = line.slice(0, eq).trim();
      if (!DESKTOP_ENV_KEYS.has(key) || process.env[key]) continue;
      let value = line.slice(eq + 1).trim();
      const quoted = value.length >= 2
        && ((value[0] === '"' && value[value.length - 1] === '"') || (value[0] === "'" && value[value.length - 1] === "'"));
      if (quoted) value = value.slice(1, -1);
      if (value) process.env[key] = value;
    }
  } else {
    const configPath = path.join(process.resourcesPath, 'eden', 'desktop-config.json');
    if (fs.existsSync(configPath)) {
      try {
        const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
        for (const [key, value] of Object.entries(config)) {
          if (DESKTOP_ENV_KEYS.has(key) && !process.env[key]) {
            process.env[key] = value;
          }
        }
      } catch (_) {
      }
    }
  }
}

loadDesktopEnv();

let mainWindow = null;
let splashWindow = null;
let server = null;
let serverOrigin = '';
let quitting = false;
let readyTimer = null;

const presence = new DiscordPresence({
  clientId: process.env.EDEN_DISCORD_CLIENT_ID || '',
  assetKey: process.env.EDEN_DISCORD_ASSET_KEY || 'eden_logo',
  log: (line) => console.log(`[discord] ${line}`),
});

function clean(value) {
  return String(value == null ? '' : value).replace(/\s+/g, ' ').trim().slice(0, 128);
}

function sanitize(payload) {
  if (!payload || typeof payload !== 'object' || !SOURCES.has(payload.source)) return null;
  if (payload.activity === null) return { source: payload.source, activity: null };
  const activity = payload.activity;
  if (!activity || typeof activity !== 'object') return null;
  return {
    source: payload.source,
    activity: { title: clean(activity.title), detail: clean(activity.detail), playing: activity.playing !== false },
  };
}

function sameOrigin(value, origin) {
  try {
    return new URL(value).origin === origin;
  } catch (_) {
    return false;
  }
}

function openExternal(value) {
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' || url.protocol === 'http:') shell.openExternal(url.toString());
  } catch (_) { }
}

function launcherCommand() {
  if (DEV) {
    const candidates = [
      process.env.EDEN_PYTHON,
      process.platform === 'win32' ? path.join(ROOT, '.venv', 'Scripts', 'python.exe') : path.join(ROOT, '.venv', 'bin', 'python'),
    ].filter(Boolean);
    const python = candidates.find((candidate) => fs.existsSync(candidate))
      || (process.platform === 'win32' ? 'python' : 'python3');
    return { command: python, args: ['-m', 'eden.desktop'], cwd: ROOT };
  }
  const executable = process.platform === 'win32' ? 'eden.exe' : 'eden';
  const bundled = path.join(process.resourcesPath, 'eden', executable);
  return { command: bundled, args: [], cwd: path.dirname(bundled) };
}

function failAndQuit(message) {
  if (quitting) return;
  quitting = true;
  clearTimeout(readyTimer);
  readyTimer = null;
  if (splashWindow) {
    splashWindow.destroy();
    splashWindow = null;
  }
  stopServer();
  presence.destroy();
  dialog.showErrorBox('Eden could not start', message);
  app.quit();
}

function stopServer() {
  if (!server) return;
  const child = server;
  server = null;
  try { child.kill(); } catch (_) { }
}

function createSplashWindow() {
  splashWindow = new BrowserWindow({
    width: 400,
    height: 250,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    resizable: false,
    movable: false,
    show: false,
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
    },
  });
  splashWindow.setMenuBarVisibility(false);

  const splashHtml = `
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8">
      <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
          width: 100vw; height: 100vh;
          display: flex; flex-direction: column; align-items: center; justify-content: center;
          background: linear-gradient(135deg, #08080c 0%, #1a1a2e 100%);
          font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
          color: #e8e8f0;
        }
        .logo { width: 80px; height: 80px; margin-bottom: 24px; }
        .logo svg { width: 100%; height: 100%; }
        h1 { font-size: 24px; font-weight: 600; margin-bottom: 8px; }
        .subtitle { font-size: 14px; color: #888; margin-bottom: 32px; }
        .spinner {
          width: 40px; height: 40px;
          border: 3px solid #2a2a3e;
          border-top-color: #6366f1;
          border-radius: 50%;
          animation: spin 1s linear infinite;
        }
        @keyframes spin { to { transform: rotate(360deg); } }
        .status { font-size: 12px; color: #666; margin-top: 16px; }
      </style>
    </head>
    <body>
      <div class="logo">
        <svg viewBox="0 0 100 100" xmlns="http://www.w3.org/2000/svg">
          <defs>
            <linearGradient id="grad" x1="0%" y1="0%" x2="100%" y2="100%">
              <stop offset="0%" stop-color="#6366f1"/>
              <stop offset="100%" stop-color="#a855f7"/>
            </linearGradient>
          </defs>
          <circle cx="50" cy="50" r="48" fill="url(#grad)"/>
          <text x="50" y="62" font-size="48" font-weight="bold" fill="white" text-anchor="middle" font-family="system-ui">E</text>
        </svg>
      </div>
      <h1>Eden</h1>
      <div class="subtitle">Starting local server...</div>
      <div class="spinner"></div>
      <div class="status" id="status">Initializing...</div>
    </body>
    </html>
  `;

  splashWindow.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(splashHtml)}`);

  splashWindow.once('ready-to-show', () => {
    if (splashWindow) splashWindow.show();
  });

  splashWindow.on('closed', () => {
    splashWindow = null;
  });
}

function updateSplashStatus(message) {
  if (splashWindow && !splashWindow.isDestroyed()) {
    splashWindow.webContents.executeJavaScript(`
      document.getElementById('status').textContent = ${JSON.stringify(message)};
    `).catch(() => {});
  }
}

function startServer() {
  let command;
  try {
    command = launcherCommand();
  } catch (err) {
    failAndQuit(`Could not find the Eden server: ${err.message}`);
    return;
  }
  if (DEV && path.isAbsolute(command.command) && !fs.existsSync(command.command)) {
    failAndQuit(`Python was not found at ${command.command}.\n\nInstall Python, create .venv, or set EDEN_PYTHON.`);
    return;
  }

  updateSplashStatus('Launching Python server...');
  console.log(`[eden] starting ${command.command} ${command.args.join(' ')}`);
  server = spawn(command.command, [...command.args, '--parent-pid', String(process.pid)], {
    cwd: command.cwd,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: { ...process.env, PYTHONUNBUFFERED: '1', EDEN_DESKTOP: '1' },
  });

  const child = server;
  child.on('error', (err) => {
    if (server !== child) return;
    failAndQuit(`Could not start the Eden server: ${err.message}`);
  });
  child.on('exit', (code, signal) => {
    if (server !== child) return;
    server = null;
    if (quitting) return;
    if (!mainWindow) {
      failAndQuit(`The Eden server stopped before it was ready (code ${code == null ? signal : code}).`);
      return;
    }
    dialog.showErrorBox('Eden stopped', `The local server exited unexpectedly (code ${code == null ? signal : code}).`);
    app.quit();
  });

  child.stderr.on('data', (chunk) => {
    for (const line of String(chunk).split(/\r?\n/)) if (line.trim()) console.error(`[eden] ${line}`);
  });

  const lines = readline.createInterface({ input: child.stdout });
  lines.on('line', (line) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    let info = null;
    try { info = JSON.parse(trimmed); } catch (_) { info = null; }
    if (info && info.event === READY_EVENT) {
      handleReady(info);
      return;
    }
    if (info && info.event === 'status') {
      updateSplashStatus(info.message || 'Starting...');
    }
    console.log(`[eden] ${trimmed}`);
  });

  readyTimer = setTimeout(() => {
    if (mainWindow) return;
    failAndQuit('The Eden server did not become ready within 60 seconds. Check that Python and its dependencies are installed.');
  }, READY_TIMEOUT_MS);
}

function handleReady(info) {
  if (mainWindow) return;
  clearTimeout(readyTimer);
  readyTimer = null;
  const port = Number(info.port);
  let origin = '';
  try {
    const url = new URL(String(info.origin || ''));
    if (url.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(url.hostname)
      && Number(url.port) === port && port > 0 && port < 65536) {
      origin = url.origin;
    }
  } catch (_) {
    origin = '';
  }
  if (!origin) {
    failAndQuit('The Eden server reported an invalid address.');
    return;
  }
  console.log(`[eden] ready at ${origin} (pid ${info.pid})`);
  createWindow(origin);
}

function guardPermissions(origin) {
  const allowed = (webContents, permission, details) => {
    if (!mainWindow || webContents !== mainWindow.webContents) return false;
    if (!sameOrigin(details && details.requestingUrl, origin)) return false;
    if (permission === 'clipboard-sanitized-write') return true;
    if (permission !== 'media') return false;
    const types = (details && details.mediaTypes) || [];
    return !types.includes('video') && (types.length === 0 || types.includes('audio'));
  };
  session.defaultSession.setPermissionRequestHandler((webContents, permission, callback, details) => {
    callback(allowed(webContents, permission, details));
  });
  session.defaultSession.setPermissionCheckHandler((webContents, permission, requestingOrigin, details) => {
    return allowed(webContents, permission, { requestingUrl: requestingOrigin, mediaTypes: details && details.mediaTypes });
  });
}

function createWindow(origin) {
  updateSplashStatus('Loading interface...');
  serverOrigin = origin;
  guardPermissions(origin);

  mainWindow = new BrowserWindow({
    width: 1280,
    height: 860,
    minWidth: 960,
    minHeight: 640,
    show: false,
    title: 'Eden',
    backgroundColor: '#08080c',
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      allowRunningInsecureContent: false,
      spellcheck: true,
    },
  });
  mainWindow.setMenuBarVisibility(false);

  mainWindow.once('ready-to-show', () => {
    if (splashWindow) {
      splashWindow.destroy();
      splashWindow = null;
    }
    if (mainWindow) mainWindow.show();
  });
  mainWindow.on('minimize', () => presence.setWindowMinimized(true));
  mainWindow.on('restore', () => presence.setWindowMinimized(false));
  mainWindow.on('closed', () => {
    mainWindow = null;
    if (!quitting) app.quit();
  });

  const contents = mainWindow.webContents;
  contents.setWindowOpenHandler(({ url }) => {
    openExternal(url);
    return { action: 'deny' };
  });
  contents.on('will-navigate', (event, url) => {
    if (!sameOrigin(url, origin)) {
      event.preventDefault();
      openExternal(url);
    }
  });
  contents.on('will-attach-webview', (event) => event.preventDefault());
  contents.on('render-process-gone', (_event, details) => {
    console.error(`[eden] renderer gone: ${details.reason}`);
  });

  mainWindow.loadURL(origin);
}

function trusted(event) {
  return !!mainWindow && event.sender === mainWindow.webContents;
}

ipcMain.on('rpc:enabled', (event, enabled) => {
  if (trusted(event)) presence.setEnabled(!!enabled);
});

ipcMain.on('rpc:activity', (event, payload) => {
  if (!trusted(event)) return;
  const activity = sanitize(payload);
  if (activity) presence.update(activity);
});

ipcMain.handle('rpc:status', (event) => {
  if (!trusted(event)) return { enabled: false, connected: false, available: false, configured: false };
  return presence.status();
});

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (!mainWindow) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  });

  app.whenReady().then(() => {
    app.setAppUserModelId('com.eden.desktop');
    createSplashWindow();
    startServer();
    app.on('activate', () => {
      if (!mainWindow && serverOrigin) createWindow(serverOrigin);
    });
  });

  app.on('window-all-closed', () => app.quit());
  app.on('before-quit', () => {
    quitting = true;
    clearTimeout(readyTimer);
    readyTimer = null;
    if (splashWindow) {
      splashWindow.destroy();
      splashWindow = null;
    }
    stopServer();
    presence.destroy();
  });
}

module.exports = { sanitize, sameOrigin };