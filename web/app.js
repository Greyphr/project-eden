// Eden admin panel. No inline scripts or styles (strict CSP). All server text is inserted with
// textContent, never innerHTML, so nothing a stranger writes (e.g. a song title) can run as code.
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let csrf = '', me = null, connectTimer = null, ws = null, mic = null, playCtx = null, nextPlay = 0, playing = new Set();
  let approvalTimer = null;

  const MAX_VOICE_LINES = 500;
  const VOICE_FILTERS = ['wake', 'speaker', 'session', 'transcript', 'tool', 'audio', 'notice', 'error'];
  const VOICE_EVENT_KINDS = ['session.start', 'session.end', 'speaker.check', 'transcript', 'tool.call', 'audio.out',
    'client.log', 'notice', 'error'];
  const voiceLog = {
    active: false, generation: 0, source: null, retryTimer: null, backoff: 1000, lastId: 0, paused: false,
    filters: new Set(VOICE_FILTERS), events: [], pending: [], seen: new Set(),
  };
  const wake = { ws: null, mic: null, ctx: null, enabled: false, stopping: false, gen: 0, retryTimer: null, backoff: 1000 };

  const el = (tag, props = {}, ...kids) => {
    const n = Object.assign(document.createElement(tag), props);
    kids.flat().forEach((k) => n.append(k));
    return n;
  };

  async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json' };
    if (opts.method && opts.method !== 'GET') headers['X-CSRF-Token'] = csrf;
    const r = await fetch('/api' + path, { method: opts.method || 'GET', headers, credentials: 'same-origin',
      body: opts.body ? JSON.stringify(opts.body) : undefined });
    let data = {};
    try { data = await r.json(); } catch (_) { /* empty body */ }
    if (!r.ok) { const e = new Error(data.detail || ('Error ' + r.status)); e.status = r.status; throw e; }
    return data;
  }

  // ---------- login / session
  function stopApprovalPolling() {
    if (approvalTimer !== null) { clearInterval(approvalTimer); approvalTimer = null; }
  }

  function show(loggedIn) {
    if (!loggedIn) { stopApprovalPolling(); closeVoiceLog(); }
    $('login').hidden = loggedIn; $('app').hidden = !loggedIn;
  }

  async function boot() {
    try {
      const d = await api('/me');
      csrf = d.csrf; me = d; start();
    } catch (_) { show(false); }
  }

  $('login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    $('login-error').textContent = '';
    try {
      const d = await api('/login', { method: 'POST', body: { name: $('login-name').value, passphrase: $('login-pass').value } });
      $('login-pass').value = '';
      csrf = d.csrf;
      await boot();
    } catch (err) { $('login-error').textContent = err.message; }
  });

  $('logout').addEventListener('click', async () => {
    closeVoiceLog(); stopApprovalPolling(); stopWake(); stopVoice();
    try { await api('/logout', { method: 'POST' }); } catch (_) { /* ignore */ }
    location.reload();
  });

  function start() {
    show(true);
    $('who').textContent = `${me.user.display_name} (${me.user.role})`;
    $('owner-tab').hidden = me.user.role !== 'owner';
    $('voice-btn').hidden = !me.voice;
    $('wake-row').hidden = !me.wake_available;
    $('wake-note').hidden = !me.wake_available;
    if (!me.wake_available) $('wake-toggle').checked = false;
    stopApprovalPolling();
    approvalTimer = setInterval(refreshApprovals, 5000);
    loadHistory(); refreshApprovals(); refreshSpotify();
    const q = new URLSearchParams(location.search).get('spotify');
    if (q) { addMsg('note', q === 'connected' ? 'Spotify connected.' : 'Spotify connection failed.'); history.replaceState({}, '', '/'); }
  }

  // ---------- tabs
  $('tabs').addEventListener('click', (e) => {
    const t = e.target.closest('button[data-tab]'); if (!t) return;
    document.querySelectorAll('#tabs button').forEach((b) => b.classList.toggle('active', b === t));
    document.querySelectorAll('.tab').forEach((s) => { s.hidden = s.id !== 'tab-' + t.dataset.tab; });
    if (t.dataset.tab === 'voicelog') openVoiceLog(); else closeVoiceLog();
    if (t.dataset.tab === 'memory') loadFacts();
    if (t.dataset.tab === 'owner') loadOwner();
    if (t.dataset.tab === 'spotify') refreshSpotify();
    if (t.dataset.tab === 'voiceid') refreshVoiceId();
  });

  // ---------- chat
  function addMsg(kind, text) {
    const m = el('div', { className: 'msg ' + kind, textContent: text });
    $('log').append(m); $('log').scrollTop = $('log').scrollHeight; return m;
  }

  // Pictures arrive as same-origin /api/img/<id> links (Eden's server fetched them). The source link must be plain http(s).
  function addGallery(images) {
    const box = el('div', { className: 'gallery' });
    images.forEach((im) => {
      const src = typeof im.src === 'string' && /^\/api\/img\/[\w-]+$/.test(im.src) ? im.src : null; if (!src) return;
      const img = el('img', { src, alt: String(im.title || 'Image').slice(0, 100), loading: 'lazy' });
      let href = null; try { const u = new URL(im.page_url); if (u.protocol === 'https:' || u.protocol === 'http:') href = u.href; } catch (e) { /* no link */ }
      box.append(href ? el('a', { href, target: '_blank', rel: 'noopener noreferrer', title: String(im.title || '').slice(0, 100) }, img) : img);
    });
    if (box.childNodes.length) { $('log').append(box); $('log').scrollTop = $('log').scrollHeight; }
  }

  async function loadHistory() {
    const d = await api('/history');
    $('log').replaceChildren();
    d.messages.forEach((m) => addMsg(m.role === 'user' ? 'you' : 'eden', m.content));
  }

  $('chat-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const text = $('chat-input').value.trim(); if (!text) return;
    $('chat-input').value = ''; addMsg('you', text);
    const wait = addMsg('note', 'Eden is thinking...');
    try {
      const d = await api('/chat', { method: 'POST', body: { message: text } });
      wait.remove(); addMsg('eden', d.reply);
      if (d.images && d.images.length) addGallery(d.images);
      if (d.provider === 'local') addMsg('note', 'Answered offline with a built-in command.');
      if (d.detail) addMsg('note', 'Why the AI did not answer: ' + d.detail);
      if (d.approvals.length) { addMsg('note', 'Approval needed. Open the Approvals tab.'); refreshApprovals(); }
    } catch (err) { wait.remove(); addMsg('note', err.message); }
  });

  // ---------- memory
  async function loadFacts() {
    const d = await api('/facts');
    const ul = $('facts'); ul.replaceChildren();
    if (!d.facts.length) ul.append(el('li', { textContent: 'Nothing saved yet. Just talk to Eden, or try: "Remember that my favourite food is jollof rice."' }));
    d.facts.forEach((f) => {
      const del = el('button', { className: 'ghost', textContent: 'Forget' });
      del.addEventListener('click', async () => { await api('/facts/' + f.id, { method: 'DELETE' }); loadFacts(); });
      const tag = f.category && f.category !== 'general' ? el('em', { className: 'muted small', textContent: f.category + ' ' }) : '';
      ul.append(el('li', { className: f.trusted ? '' : 'untrusted' }, el('span', { textContent: f.text }), tag, del));
    });
    const s = await api('/summaries');
    const sl = $('summaries'); sl.replaceChildren();
    if (!s.summaries.length) sl.append(el('li', { textContent: s.auto_learn ? 'No conversation notes yet. Eden writes one after about a dozen of your messages.' : 'Automatic learning is off (AUTO_LEARN=false).' }));
    s.summaries.forEach((n) => {
      const del = el('button', { className: 'ghost', textContent: 'Forget' });
      del.addEventListener('click', async () => { await api('/summaries/' + n.id, { method: 'DELETE' }); loadFacts(); });
      sl.append(el('li', {}, el('span', { textContent: n.text }), del));
    });
  }

  // ---------- approvals
  async function refreshApprovals() {
    let d;
    try { d = await api('/approvals'); }
    catch (err) {
      if (err && err.status === 401) { stopApprovalPolling(); show(false); }
      return;
    }
    const badge = $('badge'); badge.hidden = !d.pending.length; badge.textContent = d.pending.length;
    const box = $('approvals'); box.replaceChildren();
    if (!d.pending.length) { box.append(el('p', { className: 'muted', textContent: 'Nothing waiting.' })); return; }
    d.pending.forEach((a) => {
      const pass = el('input', { type: 'password', placeholder: 'Your passphrase', autocomplete: 'current-password' });
      const msg = el('span', { className: 'muted' });
      const ok = el('button', { textContent: 'Approve' }), no = el('button', { className: 'ghost danger', textContent: 'Deny' });
      ok.addEventListener('click', async () => {
        try { const r = await api(`/approvals/${a.id}/approve`, { method: 'POST', body: { passphrase: pass.value } });
          msg.textContent = r.status === 'ok' ? 'Done.' : r.message; pass.value = ''; setTimeout(refreshApprovals, 800);
        } catch (err) { msg.textContent = err.message; }
      });
      no.addEventListener('click', async () => { await api(`/approvals/${a.id}/deny`, { method: 'POST' }); refreshApprovals(); });
      box.append(el('div', { className: 'approval' },
        el('div', {}, el('strong', { textContent: a.tool }), el('span', { className: 'muted', textContent: `  for ${a.requester}, expires in ${a.expires_in}s` })),
        el('code', { textContent: JSON.stringify(a.args) }),
        el('div', { className: 'row' }, pass, ok, no, msg)));
    });
  }

  // ---------- voice log (history + live SSE feed)
  function setVoiceLogStatus(text) { $('voicelog-status').textContent = text; }

  function voiceCategory(ev) {
    const d = ev && typeof ev.data === 'object' && ev.data ? ev.data : {};
    const kind = String(ev && ev.kind || '');
    if (kind.indexOf('session.') === 0) {
      return (d.source === 'wake-device' || d.source === 'wake-browser') ? 'wake' : 'session';
    }
    return ({
      'speaker.check': 'speaker', transcript: 'transcript', 'tool.call': 'tool',
      'audio.out': 'audio', 'client.log': 'notice', notice: 'notice', error: 'error',
    })[kind] || kind.split('.')[0] || 'notice';
  }

  function shortText(value, max = 160) {
    const s = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    return s.length > max ? s.slice(0, max - 1) + '…' : s;
  }

  function voiceTime(ts) {
    const d = new Date(Number(ts) * 1000);
    return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString();
  }

  function formatVoiceDuration(seconds) {
    return Number.isFinite(Number(seconds)) ? `${Number(seconds).toFixed(1)}s` : '?s';
  }

  function summarizeVoiceEvent(ev) {
    const d = ev && typeof ev.data === 'object' && ev.data ? ev.data : {};
    const kind = String(ev && ev.kind || '');
    if (kind === 'session.start') {
      const who = d.verified === true ? 'verified' : d.verified === false ? 'unverified' : '';
      return `started ${d.source || 'session'}${who ? ' (' + who + ')' : ''}`;
    }
    if (kind === 'session.end') return `ended (${d.reason || 'unknown'})`;
    if (kind === 'speaker.check') {
      const word = ({
        match: 'voice match', mismatch: 'voice mismatch', not_enrolled: 'voice not enrolled',
        unavailable: 'voice check unavailable', disabled: 'voice check off',
      })[d.status] || `voice ${d.status || 'checked'}`;
      const score = Number.isFinite(Number(d.score)) ? ` ${Number(d.score).toFixed(2)}` : '';
      const need = d.threshold != null ? ` (needs ${d.threshold})` : '';
      return word + score + need;
    }
    if (kind === 'transcript') return `${d.who === 'eden' ? 'Eden' : 'You'}: ${shortText(d.text, 180)}`;
    if (kind === 'tool.call') {
      const ms = Number.isFinite(Number(d.ms)) ? ` ${d.ms} ms` : '';
      const error = d.error ? ` — ${shortText(d.error, 60)}` : '';
      return `tool ${d.name || 'unknown'} ${d.status || 'called'}${ms}${error}`;
    }
    if (kind === 'audio.out') {
      const bytes = Number.isFinite(Number(d.bytes_sent)) ? `${d.bytes_sent} bytes` : 'audio';
      const first = d.first_audio_ms != null ? `, first ${d.first_audio_ms} ms` : '';
      return `audio ${bytes}${first}${d.interrupted ? ' (interrupted)' : ''}`;
    }
    if (kind === 'client.log') return `${d.device ? d.device + ': ' : ''}${shortText(d.text, 300)}`;
    if (kind === 'error') return `${shortText(d.text || d.reason || 'voice error')}${d.code != null ? ` (${d.code})` : ''}`;
    return shortText(d.text || kind || 'event');
  }

  function buildVoiceFilters() {
    const box = $('voicelog-filters'); box.replaceChildren();
    VOICE_FILTERS.forEach((kind) => {
      const chip = el('button', { type: 'button', className: 'chip active', textContent: kind });
      chip.dataset.kind = kind; chip.setAttribute('aria-pressed', 'true');
      chip.addEventListener('click', () => {
        if (voiceLog.filters.has(kind)) voiceLog.filters.delete(kind); else voiceLog.filters.add(kind);
        chip.classList.toggle('active', voiceLog.filters.has(kind));
        chip.setAttribute('aria-pressed', String(voiceLog.filters.has(kind)));
        renderVoiceLog();
      });
      box.append(chip);
    });
  }

  function trimVoiceEvents() {
    while (voiceLog.events.length > MAX_VOICE_LINES) {
      const gone = voiceLog.events.shift();
      if (Number.isFinite(Number(gone.id))) voiceLog.seen.delete(Number(gone.id));
    }
  }

  function acceptVoiceEvent(ev) {
    if (!ev || typeof ev !== 'object') return;
    const id = Number(ev.id);
    if (Number.isFinite(id)) {
      if (voiceLog.seen.has(id)) return;
      voiceLog.seen.add(id);
      if (id > voiceLog.lastId) voiceLog.lastId = id;
    }
    if (voiceLog.paused) {
      voiceLog.pending.push(ev);
      if (voiceLog.pending.length > MAX_VOICE_LINES) voiceLog.pending.shift();
      return;
    }
    voiceLog.events.push(ev);
    trimVoiceEvents();
    renderVoiceLog();
  }

  function voiceLine(ev) {
    const category = voiceCategory(ev);
    return el('div', { className: 'voice-line' },
      el('time', { className: 'voice-time', textContent: voiceTime(ev.ts) }),
      el('span', { className: 'voice-badge ' + category, textContent: category }),
      el('span', { className: 'voice-summary', textContent: summarizeVoiceEvent(ev) }));
  }

  function renderVoiceLog() {
    const box = $('voicelog-lines'); box.replaceChildren();
    const groups = new Map();
    voiceLog.events.forEach((ev) => {
      const sid = String(ev.session_id || 'unknown');
      const d = ev && typeof ev.data === 'object' && ev.data ? ev.data : {};
      if (!groups.has(sid)) groups.set(sid, { sid, source: '', first: ev.ts, last: ev.ts, ended: false, duration: null, rows: [] });
      const g = groups.get(sid);
      if (!g.source && d.source) g.source = d.source;
      if (Number(ev.ts) < Number(g.first)) g.first = ev.ts;
      if (Number(ev.ts) > Number(g.last)) g.last = ev.ts;
      if (ev.kind === 'session.end') {
        g.ended = true;
        g.duration = Number.isFinite(Number(d.duration_s)) ? Number(d.duration_s) : Number(ev.ts) - Number(g.first);
      }
      if (voiceLog.filters.has(voiceCategory(ev))) g.rows.push(ev);   // filters hide rows, not session metadata
    });
    const visible = [...groups.values()].filter((g) => g.rows.length);
    if (!visible.length) { box.append(el('p', { className: 'muted', textContent: 'No voice events to show yet.' })); return; }
    visible.forEach((g) => {
      const sid = g.sid;
      const detail = g.source || 'unknown';
      const head = el('div', { className: 'voice-group-head' },
        el('strong', { textContent: 'Session ' + sid.slice(0, 12) }),
        el('span', { className: 'muted small', textContent: ` ${detail}${g.ended ? ' · ' + formatVoiceDuration(g.duration) : ' · running'}` }));
      const group = el('div', { className: 'voice-group' }, head);
      g.rows.forEach((ev) => group.append(voiceLine(ev)));
      box.append(group);
    });
    box.scrollTop = box.scrollHeight;
  }

  function connectVoiceStream(gen = voiceLog.generation) {
    if (!voiceLog.active || gen !== voiceLog.generation) return;
    if (typeof EventSource === 'undefined') { setVoiceLogStatus('Live updates are not supported here.'); return; }
    const src = new EventSource('/api/voice/stream?since=' + voiceLog.lastId);
    voiceLog.source = src;
    const receive = (e) => {
      if (gen !== voiceLog.generation || voiceLog.source !== src) return;
      const wireId = Number(e && e.lastEventId);
      if (Number.isFinite(wireId) && wireId > voiceLog.lastId) voiceLog.lastId = wireId;
      let ev; try { ev = JSON.parse(e.data); } catch (_) { return; }
      if (Number.isFinite(Number(ev.id)) && Number(ev.id) > voiceLog.lastId) voiceLog.lastId = Number(ev.id);
      voiceLog.backoff = 1000;
      acceptVoiceEvent(ev);
    };
    VOICE_EVENT_KINDS.forEach((kind) => src.addEventListener(kind, receive));
    src.onmessage = receive;
    src.onopen = () => {
      if (gen !== voiceLog.generation || voiceLog.source !== src) return;
      voiceLog.backoff = 1000;
      setVoiceLogStatus(voiceLog.paused ? 'Paused.' : 'Live.');
    };
    src.onerror = () => {
      if (gen !== voiceLog.generation || voiceLog.source !== src) return;
      try { src.close(); } catch (_) { /* ignore */ }
      voiceLog.source = null;
      if (!voiceLog.active || gen !== voiceLog.generation) return;
      const delay = voiceLog.backoff;
      voiceLog.backoff = Math.min(delay * 2, 15000);
      setVoiceLogStatus(`Reconnecting in ${Math.ceil(delay / 1000)}s...`);
      voiceLog.retryTimer = setTimeout(() => { voiceLog.retryTimer = null; connectVoiceStream(gen); }, delay);
    };
  }

  async function openVoiceLog() {
    if (voiceLog.active) return;
    const gen = ++voiceLog.generation;
    voiceLog.active = true;
    setVoiceLogStatus('Loading history...');
    try {
      const d = await api('/voice/events?limit=200');
      if (!voiceLog.active || gen !== voiceLog.generation) return;
      (d.events || []).forEach(acceptVoiceEvent);
    } catch (err) {
      if (!voiceLog.active || gen !== voiceLog.generation) return;
      setVoiceLogStatus('History unavailable: ' + err.message);
    }
    if (!voiceLog.active || gen !== voiceLog.generation) return;
    connectVoiceStream(gen);
  }

  function closeVoiceLog() {
    if (!voiceLog.active && !voiceLog.source && !voiceLog.retryTimer) return;
    voiceLog.active = false; voiceLog.generation += 1;
    if (voiceLog.retryTimer !== null) { clearTimeout(voiceLog.retryTimer); voiceLog.retryTimer = null; }
    if (voiceLog.source) {
      const src = voiceLog.source; voiceLog.source = null;
      try { src.close(); } catch (_) { /* ignore */ }
    }
    setVoiceLogStatus('Closed.');
  }

  $('voicelog-pause').addEventListener('click', () => {
    voiceLog.paused = !voiceLog.paused;
    const button = $('voicelog-pause');
    button.textContent = voiceLog.paused ? 'Resume' : 'Pause';
    button.setAttribute('aria-pressed', String(voiceLog.paused));
    if (!voiceLog.paused) {
      const pending = voiceLog.pending.splice(0);
      pending.forEach((ev) => voiceLog.events.push(ev));
      trimVoiceEvents(); renderVoiceLog();
    }
    setVoiceLogStatus(voiceLog.paused ? 'Paused.' : (voiceLog.active ? 'Live.' : 'Not connected.'));
  });

  $('voicelog-copy').addEventListener('click', async () => {
    if (!navigator.clipboard || !navigator.clipboard.writeText) { setVoiceLogStatus('Clipboard is not available.'); return; }
    const lines = voiceLog.events.filter((ev) => voiceLog.filters.has(voiceCategory(ev))).map((ev) =>
      `${voiceTime(ev.ts)} [${voiceCategory(ev)}] ${ev.session_id || ''} ${summarizeVoiceEvent(ev)}`);
    if (!lines.length) { setVoiceLogStatus('Nothing to copy.'); return; }
    try { await navigator.clipboard.writeText(lines.join('\n')); setVoiceLogStatus(`Copied ${lines.length} lines.`); }
    catch (err) { setVoiceLogStatus('Copy failed: ' + err.message); }
  });

  // ---------- spotify
  async function refreshSpotify() {
    const d = await api('/me'); const s = d.spotify;
    $('spotify-status').textContent = !s.configured ? 'Not set up: add SPOTIFY_CLIENT_ID to .env (see README).'
      : !s.connected ? 'Not connected.'
      : s.needs_reconnect ? 'Connected for playback only. Press Reconnect to let Eden see your taste (top artists, history, library) and make private playlists.'
      : 'Connected.';
    const mayUse = ['owner', 'family'].includes(d.user.role);
    $('spotify-connect').hidden = !s.configured || !mayUse || (s.connected && !s.needs_reconnect);
    $('spotify-connect').textContent = s.connected ? 'Reconnect' : 'Connect Spotify';
    $('spotify-disconnect').hidden = !s.connected;
  }
  $('spotify-connect').addEventListener('click', async () => {
    try { const d = await api('/spotify/login', { method: 'POST' }); location.href = d.url; }
    catch (err) { $('spotify-status').textContent = err.message; }
  });
  $('spotify-disconnect').addEventListener('click', async () => { await api('/spotify/disconnect', { method: 'POST' }); refreshSpotify(); });

  // ---------- owner / system
  const row = (cells, head) => el('tr', {}, cells.map((c) => el(head ? 'th' : 'td', { textContent: String(c) })));
  async function loadOwner() {
    const st = await api('/status');
    $('providers').replaceChildren(row(['Provider', 'Configured', 'OK', 'Failed', 'Cooldown s', 'Tokens in/out', 'Last error'], true),
      ...st.providers.map((p) => row([p.name, p.configured, p.ok, p.fail, p.cooldown_s, `${p.in_tokens}/${p.out_tokens}`, p.last_error || ''])));
    $('tools').replaceChildren(row(['Tool', 'Risk', 'Roles'], true), ...st.tools.map((t) => row([t.name, t.risk, t.roles.join(', ')])));
    const a = await api('/audit?limit=30');
    $('audit').replaceChildren(row(['#', 'Time', 'Actor', 'Action', 'Detail'], true),
      ...a.entries.map((e) => row([e.seq, new Date(e.ts * 1000).toLocaleString(), e.actor, e.action, JSON.stringify(e.detail)])));
  }
  $('verify-audit').addEventListener('click', async () => {
    const r = await api('/audit/verify');
    $('audit-result').textContent = r.ok ? 'Chain intact.' : 'TAMPERING DETECTED at entry ' + r.first_bad_seq;
  });

  // ---------- shared microphone recorder (PCM16 @16 kHz). Same capture settings as live voice, so voiceprints match.
  function muteConnect(ctx, node) {   // some browsers only run an audio worklet that is connected to the output
    const mute = ctx.createGain(); mute.gain.value = 0; node.connect(mute); mute.connect(ctx.destination);
  }
  async function startRecorder() {
    const ctx = new AudioContext();
    await ctx.audioWorklet.addModule('/worklet.js');
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
    const src = ctx.createMediaStreamSource(stream), node = new AudioWorkletNode(ctx, 'pcm16k'), chunks = [];
    node.port.onmessage = (e) => chunks.push(new Int16Array(e.data));
    src.connect(node); muteConnect(ctx, node);
    return {
      async stop() {
        src.disconnect(); node.disconnect(); stream.getTracks().forEach((t) => t.stop()); await ctx.close();
        const out = new Int16Array(chunks.reduce((n, c) => n + c.length, 0)); let o = 0;
        chunks.forEach((c) => { out.set(c, o); o += c.length; });
        return new Uint8Array(out.buffer);
      },
    };
  }
  async function apiBin(path, bytes) {
    const r = await fetch('/api' + path, { method: 'POST', credentials: 'same-origin', body: bytes,
      headers: { 'Content-Type': 'application/octet-stream', 'X-CSRF-Token': csrf } });
    let d = {}; try { d = await r.json(); } catch (_) { /* empty */ }
    if (!r.ok) throw new Error(d.detail || ('Error ' + r.status));
    return d;
  }

  // ---------- voice ID (local speaker check)
  let enrol = { prompts: [], i: 0, rec: null, timer: null };
  const vmsg = (t, cls = '') => { $('vid-msg').textContent = t; $('vid-msg').className = cls || 'muted'; };

  async function refreshVoiceId() {
    const d = await api('/speaker/status');
    const st = $('vid-status');
    if (!d.enabled) { st.textContent = 'Voice ID is turned off on this server (SPEAKER_URL is empty).'; $('vid-enrol-box').hidden = true; return; }
    $('vid-enrol-box').hidden = d.enrolling && !$('vid-step').hidden;
    if (!d.enrolled) { st.textContent = 'Not enrolled yet. Enrol so Eden can tell when someone else is using your voice session.'; return; }
    const g = d.genuine || [];
    st.textContent = `Enrolled (${d.samples} recordings). Your own recordings scored ${Math.min(...g).toFixed(2)} to ${Math.max(...g).toFixed(2)} against each other; ` +
      `a voice must score at least ${d.threshold} to match. Use "Test my voice", and ask a family member to test too, to check the threshold suits you.`;
  }

  function showStep() {
    $('vid-n').textContent = `${enrol.i + 1} of ${enrol.prompts.length}`;
    $('vid-prompt').textContent = enrol.prompts[enrol.i];
    $('vid-record').textContent = 'Record'; $('vid-record').disabled = false;
  }

  $('vid-start').addEventListener('click', async () => {
    try {
      const d = await api('/speaker/enrol/start', { method: 'POST', body: { passphrase: $('vid-pass').value } });
      enrol = { prompts: d.prompts, i: 0, rec: null, timer: null };
      $('vid-pass').value = ''; $('vid-enrol-box').hidden = true; $('vid-step').hidden = false; vmsg(''); showStep();
    } catch (err) { $('vid-status').textContent = err.message; }
  });

  async function stopAndSend() {
    clearTimeout(enrol.timer);
    const rec = enrol.rec; enrol.rec = null; $('vid-record').disabled = true; vmsg('Checking...');
    try {
      const bytes = await rec.stop();
      const r = await apiBin('/speaker/enrol/sample?index=' + enrol.i, bytes);
      if (!r.accepted) { vmsg(r.message + (r.heard ? ` (I heard: "${r.heard}")` : ''), 'bad'); showStep(); return; }
      enrol.i += 1;
      if (enrol.i < enrol.prompts.length) { vmsg('Good. Next one.', 'ok'); showStep(); return; }
      const done = await api('/speaker/enrol/finish', { method: 'POST' });
      $('vid-step').hidden = true; vmsg('');
      $('vid-status').textContent = `Voice enrolled from ${done.samples} recordings.`; refreshVoiceId();
    } catch (err) { vmsg(err.message, 'bad'); showStep(); }
  }

  $('vid-record').addEventListener('click', async () => {
    if (enrol.rec) { stopAndSend(); return; }
    try {
      enrol.rec = await startRecorder(); $('vid-record').textContent = 'Stop'; vmsg('Recording...');
      enrol.timer = setTimeout(stopAndSend, 12000);
    } catch (err) { vmsg('Microphone problem: ' + err.message, 'bad'); }
  });

  $('vid-test').addEventListener('click', async () => {
    const out = $('vid-test-result'); out.textContent = 'Say something for 4 seconds...'; out.className = 'muted';
    try {
      const rec = await startRecorder(); await new Promise((r) => setTimeout(r, 4000));
      const r = await apiBin('/speaker/test', await rec.stop());
      const word = { match: 'MATCH', mismatch: 'NO MATCH', not_enrolled: 'not enrolled', unavailable: 'service unavailable', disabled: 'off' }[r.status] || r.status;
      out.textContent = r.score == null ? word : `${word}: score ${r.score.toFixed(2)} (needs ${r.threshold})`;
      out.className = r.status === 'match' ? 'ok' : 'bad';
    } catch (err) { out.textContent = err.message; out.className = 'bad'; }
  });

  $('vid-delete').addEventListener('click', async () => {
    try { await api('/speaker/delete', { method: 'POST', body: { passphrase: $('vid-pass').value } });
      $('vid-pass').value = ''; $('vid-step').hidden = true; refreshVoiceId(); }
    catch (err) { $('vid-status').textContent = err.message; }
  });

  // ---------- voice (Gemini Live through the server)
  function status(t) { $('voice-status').textContent = t; }

  async function startVoice() {
    stopWake();
    $('voice-btn').disabled = true; status('Connecting...');
    try {
      playCtx = new AudioContext(); nextPlay = 0;
      await playCtx.audioWorklet.addModule('/worklet.js');
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
      mic = { stream, node: null, src: null };   // keep the mic reachable if any later setup step throws
      ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/voice`);
      ws.binaryType = 'arraybuffer';
      connectTimer = setTimeout(() => { if (ws && !$('voice-btn').classList.contains('live')) { status('Voice did not start in time. Run the check command (see README).'); stopVoice(); } }, 30000);
      ws.onmessage = (ev) => (typeof ev.data === 'string' ? onVoiceJson(JSON.parse(ev.data)) : playPcm(ev.data));
      ws.onclose = () => stopVoice();
      ws.onerror = () => status('Voice connection failed.');
      const src = playCtx.createMediaStreamSource(stream);
      const node = new AudioWorkletNode(playCtx, 'pcm16k');
      node.port.onmessage = (e) => { if (ws && ws.readyState === 1) ws.send(e.data); };
      src.connect(node);
      muteConnect(playCtx, node);
      mic.src = src; mic.node = node;
    } catch (err) { status('Could not start voice: ' + err.message); stopVoice(); }
  }

  function onVoiceJson(m) {
    if (m.type === 'speaker') { speakerNote(m); }
    else if (m.type === 'ready') { clearTimeout(connectTimer); status(m.verified === false ? 'Limited mode: voice not verified.' : 'Listening. Speak to Eden.'); $('voice-btn').disabled = false; $('voice-btn').textContent = 'Stop voice'; $('voice-btn').classList.add('live'); }
    else if (m.type === 'transcript') { showTranscript(m.who, m.text); }
    else if (m.type === 'interrupted') { stopPlayback(); }
    else if (m.type === 'notice') { addMsg('note', m.text); }
    else if (m.type === 'error') { status(m.text); }
  }

  // ---------- always listening (offline detection; audio stays on this PC until the wake word)
  function wakeState(t) { $('wake-state').textContent = t; }

  function releaseWakeAudio() {
    if (wake.mic) {
      wake.mic.stream.getTracks().forEach((t) => t.stop());
      try { if (wake.mic.src) wake.mic.src.disconnect(); if (wake.mic.node) wake.mic.node.disconnect(); } catch (_) { /* ignore */ }
      wake.mic = null;
    }
    if (wake.ctx) { wake.ctx.close().catch(() => {}); wake.ctx = null; }
  }

  function stopWake() {
    wake.enabled = false; wake.stopping = true; wake.gen += 1;
    clearTimeout(wake.retryTimer); wake.retryTimer = null;
    if (wake.ws) {
      try { if (wake.ws.readyState === 1) wake.ws.send(JSON.stringify({ type: 'stop' })); wake.ws.close(); } catch (_) { /* ignore */ }
      wake.ws = null;
    }
    releaseWakeAudio(); stopPlayback();
    $('wake-toggle').checked = false; wakeState('Off');
  }

  function scheduleWakeRetry() {
    if (!wake.enabled || wake.retryTimer !== null) return;
    const delay = wake.backoff;
    wake.backoff = Math.min(15000, delay * 2);
    wakeState('Wake service unavailable. Retrying...');
    wake.retryTimer = setTimeout(() => { wake.retryTimer = null; if (wake.enabled) startWake(); }, delay);
  }

  async function startWake() {
    if (ws) stopVoice();
    stopWake();
    if (!me || !me.wake_available) { $('wake-toggle').checked = false; return; }
    wake.enabled = true; wake.stopping = false; $('wake-toggle').checked = true;
    const gen = ++wake.gen; wakeState('Connecting...');
    try {
      wake.ctx = new AudioContext();
      await wake.ctx.audioWorklet.addModule('/worklet.js');
      if (gen !== wake.gen || !wake.enabled) return;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
      if (gen !== wake.gen || !wake.enabled) { stream.getTracks().forEach((t) => t.stop()); return; }
      wake.mic = { stream, src: null, node: null };   // reachable if a later setup step throws
      wake.ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/wake-live`);
      wake.ws.binaryType = 'arraybuffer';
      wake.ws.onmessage = (ev) => (typeof ev.data === 'string' ? onWakeLiveJson(JSON.parse(ev.data)) : playPcm(ev.data, wake.ctx));
      wake.ws.onclose = () => {
        wake.ws = null;
        if (wake.enabled && !wake.stopping && gen === wake.gen) { releaseWakeAudio(); scheduleWakeRetry(); }
      };
      wake.ws.onerror = () => { if (gen === wake.gen) wakeState('Wake connection failed.'); };
      const src = wake.ctx.createMediaStreamSource(stream);
      const node = new AudioWorkletNode(wake.ctx, 'pcm16k');
      node.port.onmessage = (e) => { if (wake.ws && wake.ws.readyState === 1) wake.ws.send(e.data); };
      src.connect(node);
      wake.mic.src = src; wake.mic.node = node;
    } catch (err) {
      if (gen !== wake.gen || !wake.enabled) return;
      wakeState('Could not start always listening: ' + err.message);
      releaseWakeAudio();
      if (wake.ws) { try { wake.ws.close(); } catch (_) { /* ignore */ } wake.ws = null; }
      scheduleWakeRetry();
    }
  }

  function onWakeLiveJson(m) {
    if (m.type === 'listening') { wakeState('Listening for the wake word.'); wake.backoff = 1000; }
    else if (m.type === 'wake') { wakeState('Wake word heard (score ' + Number(m.score || 0).toFixed(2) + ')'); }
    else if (m.type === 'speaker') { speakerNote(m); }
    else if (m.type === 'ready') { wakeState(m.verified === false ? 'Session active (limited).' : 'Session active.'); }
    else if (m.type === 'transcript') { showTranscript(m.who, m.text); }
    else if (m.type === 'interrupted') { stopPlayback(); }
    else if (m.type === 'turn_complete') { wakeState('Answer complete.'); }
    else if (m.type === 'session_end') { wakeState('Listening for the wake word.'); }
    else if (m.type === 'notice') {
      wakeState(m.text);
      if (m.text === 'Wake service unavailable') {
        if (wake.ws) { try { wake.ws.close(); } catch (_) { /* ignore */ } wake.ws = null; }
      } else addMsg('note', m.text);
    } else if (m.type === 'error') { wakeState(m.text); addMsg('note', m.text); }
  }

  $('wake-toggle').addEventListener('change', () => ($('wake-toggle').checked ? startWake() : stopWake()));

  function speakerNote(m) {
    const t = { match: 'Voice verified.', mismatch: 'That voice did not match. Limited to time and weather.',
      unavailable: 'Voice check unavailable. Limited to time and weather.', not_enrolled: 'Tip: enrol your voice in the Voice ID tab so Eden can verify it is you.' }[m.status];
    if (t) addMsg('note', t + (m.score != null ? ` (score ${m.score.toFixed(2)}, needs ${m.threshold})` : ''));
  }

  let live = { who: null, node: null };
  function showTranscript(who, text) {
    if (live.who !== who) { live = { who, node: addMsg(who === 'you' ? 'you' : 'eden', '') }; }
    live.node.textContent += text; $('log').scrollTop = $('log').scrollHeight;
  }

  function stopPlayback() {
    playing.forEach((s) => { try { s.stop(); } catch (_) { /* done */ } });
    playing.clear(); nextPlay = 0;
  }

  function playPcm(buf, ctx = playCtx) {
    if (!ctx) return;
    const i16 = new Int16Array(buf), f32 = new Float32Array(i16.length);
    for (let i = 0; i < i16.length; i++) f32[i] = i16[i] / 32768;
    const ab = ctx.createBuffer(1, f32.length, 24000); ab.copyToChannel(f32, 0);
    const s = ctx.createBufferSource(); s.buffer = ab; s.connect(ctx.destination);
    nextPlay = Math.max(nextPlay, ctx.currentTime); s.start(nextPlay); nextPlay += ab.duration;
    playing.add(s); s.onended = () => playing.delete(s);
  }

  function stopVoice() {
    clearTimeout(connectTimer);
    if (ws) { try { if (ws.readyState === 1) ws.send(JSON.stringify({ type: 'stop' })); ws.close(); } catch (_) { /* ignore */ } ws = null; }
    if (mic) {
      mic.stream.getTracks().forEach((t) => t.stop());
      try { if (mic.src) mic.src.disconnect(); if (mic.node) mic.node.disconnect(); } catch (_) { /* ignore */ }
      mic = null;
    }
    if (playCtx) { playCtx.close().catch(() => {}); playCtx = null; }
    playing.clear(); live = { who: null, node: null };
    $('voice-btn').disabled = false; $('voice-btn').textContent = 'Start voice'; $('voice-btn').classList.remove('live');
    if ($('voice-status').textContent.startsWith('Listening') || $('voice-status').textContent === 'Connecting...') status('Voice stopped.');
  }

  $('voice-btn').addEventListener('click', () => (ws ? stopVoice() : startVoice()));
  window.addEventListener('beforeunload', () => { closeVoiceLog(); stopApprovalPolling(); stopWake(); stopVoice(); });
  buildVoiceFilters();
  boot();
})();
