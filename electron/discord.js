'use strict';

// Discord Rich Presence for the Eden desktop shell. The browser side only says which activity is
// current; this file decides what (if anything) goes to Discord. It never leaves this machine:
// discord-rpc talks to the local Discord client over its IPC socket, not to a web server.

let RPC = null;
try {
  RPC = require('discord-rpc');
} catch (_) {
  RPC = null; // dependencies not installed yet: the rest of the app still works
}

const PRIORITY = { anime: 3, music: 2, manga: 1, dashboard: 0 };
const PAUSED_CLEAR_MS = 5 * 60 * 1000;     // "paused" stops being interesting after 5 minutes
const MINIMIZED_CLEAR_MS = 10 * 60 * 1000; // minimized for 10 minutes means "away"
const RECONNECT_MS = 15 * 1000;
const MAX_FIELD = 128;

function text(value, fallback = '') {
  return String(value == null ? fallback : value).replace(/\s+/g, ' ').trim().slice(0, MAX_FIELD);
}

class DiscordPresence {
  constructor(options = {}) {
    this.clientId = String(options.clientId || '').trim();
    this.assetKey = text(options.assetKey || 'eden_logo', 'eden_logo');
    this.log = typeof options.log === 'function' ? options.log : () => {};
    this.enabled = true;
    this.client = null;
    this.connected = false;
    this.destroyed = false;
    this.connecting = false;
    this.minimized = false;
    this.minimizedAt = 0;
    this.activities = new Map();   // source -> { activity, pausedAt }
    this.startedAt = new Map();    // source -> timestamp for the elapsed timer
    this.clearTimers = new Map();  // source -> timeout that drops a paused activity
    this.minimizeTimer = null;
    this.reconnectTimer = null;
    this.lastPayload = '';
    this.warnedMissing = false;
    if (this.enabled) this._connect();
  }

  status() {
    return {
      enabled: this.enabled,
      connected: this.connected,
      available: !!RPC,
      configured: !!this.clientId,
    };
  }

  setEnabled(on) {
    const next = !!on;
    if (next === this.enabled) {
      if (next) this._connect();
      return;
    }
    this.enabled = next;
    if (!next) {
      this._send(null);
      return;
    }
    this._connect();
    this._apply();
  }

  setWindowMinimized(minimized) {
    const next = !!minimized;
    if (next === this.minimized) return;
    this.minimized = next;
    clearTimeout(this.minimizeTimer);
    this.minimizeTimer = null;
    if (next) {
      this.minimizedAt = Date.now();
      this.minimizeTimer = setTimeout(() => {
        if (this.minimized && Date.now() - this.minimizedAt >= MINIMIZED_CLEAR_MS) this._send(null);
      }, MINIMIZED_CLEAR_MS);
    } else {
      this.minimizedAt = 0;
      this._apply();
    }
  }

  update(event) {
    if (!event || typeof event !== 'object') return;
    const source = event.source;
    if (!Object.prototype.hasOwnProperty.call(PRIORITY, source) || source === 'dashboard') return;
    const clearTimer = () => {
      clearTimeout(this.clearTimers.get(source));
      this.clearTimers.delete(source);
    };
    if (event.activity === null) {
      this.activities.delete(source);
      this.startedAt.delete(source);
      clearTimer();
    } else {
      const a = event.activity;
      if (!a || typeof a !== 'object') return;
      const activity = { title: text(a.title), detail: text(a.detail), playing: a.playing !== false };
      if (!activity.title) {
        this.activities.delete(source);
        this.startedAt.delete(source);
        clearTimer();
      } else {
        const previous = this.activities.get(source);
        this.activities.set(source, { activity, pausedAt: activity.playing ? 0 : Date.now() });
        const changed = !previous || previous.activity.title !== activity.title
          || previous.activity.detail !== activity.detail
          || (activity.playing && !previous.activity.playing);
        if (changed) this.startedAt.set(source, Date.now());
        clearTimer();
        if (!activity.playing) {
          this.clearTimers.set(source, setTimeout(() => {
            const current = this.activities.get(source);
            if (current && !current.activity.playing) {
              this.activities.delete(source);
              this.startedAt.delete(source);
              this._apply();
            }
          }, PAUSED_CLEAR_MS));
        }
      }
    }
    this._apply();
  }

  destroy() {
    this.destroyed = true;
    this.enabled = false;
    this._clearTimers();
    clearTimeout(this.minimizeTimer);
    clearTimeout(this.reconnectTimer);
    this.activities.clear();
    if (this.client) {
      const client = this.client;
      this.client = null;
      this.connected = false;
      Promise.resolve().then(() => client.clearActivity()).catch(() => {}).finally(() => {
        try { client.destroy(); } catch (_) { /* already gone */ }
      });
    }
  }

  _clearTimers() {
    for (const timer of this.clearTimers.values()) clearTimeout(timer);
    this.clearTimers.clear();
  }

  _pick() {
    let best = null;
    for (const [source, entry] of this.activities) {
      if (!best || PRIORITY[source] > PRIORITY[best.source]) best = { source, ...entry };
    }
    if (best) return best;
    if (this.enabled) return { source: 'dashboard', activity: { title: 'Browsing Eden', detail: 'Hanging out', playing: true } };
    return null;
  }

  _activityFor(source, activity) {
    const started = this.startedAt.get(source);
    const state = (value) => text(value);
    const base = {
      largeImageKey: this.assetKey,
      largeImageText: 'Eden',
      instance: false,
    };
    if (source === 'music') {
      return {
        ...base,
        type: 2, // "Listening to" reads better than "Playing" for music
        details: activity.title,
        state: state(activity.detail ? `${activity.detail} · ${activity.playing ? 'Listening' : 'Paused'}` : (activity.playing ? 'Listening' : 'Paused')),
        ...(activity.playing && started ? { startTimestamp: started } : {}),
      };
    }
    if (source === 'anime') {
      return {
        ...base,
        details: activity.title,
        state: state(`${activity.detail || 'Anime'} · ${activity.playing ? 'Watching' : 'Paused'}`),
        ...(activity.playing && started ? { startTimestamp: started } : {}),
      };
    }
    if (source === 'manga') {
      return {
        ...base,
        details: activity.title,
        state: state(`${activity.detail || 'Reading'} · Reading`),
      };
    }
    return {
      ...base,
      details: 'Browsing Eden',
      state: 'Hanging out',
    };
  }

  _apply() {
    if (!this.enabled) {
      this._send(null);
      return;
    }
    if (this.minimized && this.minimizedAt && Date.now() - this.minimizedAt >= MINIMIZED_CLEAR_MS) {
      this._send(null);
      return;
    }
    const best = this._pick();
    if (!best || !best.activity) {
      this._send(null);
      return;
    }
    this._send(this._activityFor(best.source, best.activity));
  }

  _send(activity) {
    if (!this.client || !this.connected) return;
    const key = activity ? JSON.stringify(activity) : '';
    if (key === this.lastPayload) return;
    this.lastPayload = key;
    if (!activity) {
      this.client.clearActivity().catch(() => {});
      return;
    }
    this.client.setActivity(activity).catch((err) => {
      // Older Discord clients reject the "type" field; retry once without it.
      if (Object.prototype.hasOwnProperty.call(activity, 'type')) {
        const { type, ...rest } = activity;
        this.client.setActivity(rest).catch((err2) => this.log(`Discord activity failed: ${err2.message || err2}`));
      } else {
        this.log(`Discord activity failed: ${err.message || err}`);
      }
    });
  }

  _connect() {
    if (this.destroyed || !this.enabled) return;
    if (!RPC) {
      if (!this.warnedMissing) {
        this.warnedMissing = true;
        this.log('Discord RPC unavailable: run "npm install" inside electron/.');
      }
      return;
    }
    if (!this.clientId) {
      if (!this.warnedMissing) {
        this.warnedMissing = true;
        this.log('Discord RPC disabled: set EDEN_DISCORD_CLIENT_ID to your Discord application client ID.');
      }
      return;
    }
    if (this.connecting || this.connected) return;
    this.connecting = true;
    const client = new RPC.Client({ transport: 'ipc' });
    this.client = client;

    client.on('ready', () => {
      if (this.client !== client) return;
      this.connecting = false;
      this.connected = true;
      this.lastPayload = '';
      this.log('Discord Rich Presence connected.');
      this._apply();
    });
    client.on('disconnected', () => {
      if (this.client !== client) return;
      this.connected = false;
      this.connecting = false;
      this._scheduleReconnect();
    });

    client.login({ clientId: this.clientId }).catch((err) => {
      if (this.client !== client) return;
      this.connecting = false;
      this.connected = false;
      this.client = null;
      this.log(`Discord RPC not connected: ${err.message || err}`);
      this._scheduleReconnect();
    });
  }

  _scheduleReconnect() {
    if (this.destroyed || !this.enabled || !this.clientId) return;
    clearTimeout(this.reconnectTimer);
    this.reconnectTimer = setTimeout(() => {
      if (this.destroyed || !this.enabled) return;
      this.client = null;
      this._connect();
    }, RECONNECT_MS);
  }
}

module.exports = { DiscordPresence, PRIORITY, PAUSED_CLEAR_MS, MINIMIZED_CLEAR_MS };
