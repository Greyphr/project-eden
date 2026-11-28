// Eden admin panel. No inline scripts or styles (strict CSP). All server text is inserted with
// textContent, never innerHTML, so nothing a stranger writes (e.g. a song title) can run as code.
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let csrf = '', me = null, connectTimer = null, ws = null, mic = null, playCtx = null, nextPlay = 0, playing = new Set();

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
  function show(loggedIn) { $('login').hidden = loggedIn; $('app').hidden = !loggedIn; }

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
    stopVoice();
    try { await api('/logout', { method: 'POST' }); } catch (_) { /* ignore */ }
    location.reload();
  });

  function start() {
    show(true);
    $('who').textContent = `${me.user.display_name} (${me.user.role})`;
    $('owner-tab').hidden = me.user.role !== 'owner';
    $('voice-btn').hidden = !me.voice;
    loadHistory(); refreshApprovals(); refreshSpotify();
    setInterval(refreshApprovals, 5000);
    const q = new URLSearchParams(location.search).get('spotify');
    if (q) { addMsg('note', q === 'connected' ? 'Spotify connected.' : 'Spotify connection failed.'); history.replaceState({}, '', '/'); }
  }

  // ---------- tabs
  $('tabs').addEventListener('click', (e) => {
    const t = e.target.closest('button[data-tab]'); if (!t) return;
    document.querySelectorAll('#tabs button').forEach((b) => b.classList.toggle('active', b === t));
    document.querySelectorAll('.tab').forEach((s) => { s.hidden = s.id !== 'tab-' + t.dataset.tab; });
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
    let d; try { d = await api('/approvals'); } catch (_) { return; }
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
    $('voice-btn').disabled = true; status('Connecting...');
    try {
      playCtx = new AudioContext(); nextPlay = 0;
      await playCtx.audioWorklet.addModule('/worklet.js');
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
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
      mic = { stream, node, src };
    } catch (err) { status('Could not start voice: ' + err.message); stopVoice(); }
  }

  function onVoiceJson(m) {
    if (m.type === 'speaker') { speakerNote(m); }
    else if (m.type === 'ready') { clearTimeout(connectTimer); status(m.verified === false ? 'Limited mode: voice not verified.' : 'Listening. Speak to Eden.'); $('voice-btn').disabled = false; $('voice-btn').textContent = 'Stop voice'; $('voice-btn').classList.add('live'); }
    else if (m.type === 'transcript') { showTranscript(m.who, m.text); }
    else if (m.type === 'interrupted') { playing.forEach((s) => { try { s.stop(); } catch (_) { /* done */ } }); playing.clear(); nextPlay = 0; }
    else if (m.type === 'notice') { addMsg('note', m.text); }
    else if (m.type === 'error') { status(m.text); }
  }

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

  function playPcm(buf) {
    if (!playCtx) return;
    const i16 = new Int16Array(buf), f32 = new Float32Array(i16.length);
    for (let i = 0; i < i16.length; i++) f32[i] = i16[i] / 32768;
    const ab = playCtx.createBuffer(1, f32.length, 24000); ab.copyToChannel(f32, 0);
    const s = playCtx.createBufferSource(); s.buffer = ab; s.connect(playCtx.destination);
    nextPlay = Math.max(nextPlay, playCtx.currentTime); s.start(nextPlay); nextPlay += ab.duration;
    playing.add(s); s.onended = () => playing.delete(s);
  }

  function stopVoice() {
    clearTimeout(connectTimer);
    if (ws) { try { if (ws.readyState === 1) ws.send(JSON.stringify({ type: 'stop' })); ws.close(); } catch (_) { /* ignore */ } ws = null; }
    if (mic) { mic.stream.getTracks().forEach((t) => t.stop()); try { mic.src.disconnect(); mic.node.disconnect(); } catch (_) { /* ignore */ } mic = null; }
    if (playCtx) { playCtx.close().catch(() => {}); playCtx = null; }
    playing.clear(); live = { who: null, node: null };
    $('voice-btn').disabled = false; $('voice-btn').textContent = 'Start voice'; $('voice-btn').classList.remove('live');
    if ($('voice-status').textContent.startsWith('Listening') || $('voice-status').textContent === 'Connecting...') status('Voice stopped.');
  }

  $('voice-btn').addEventListener('click', () => (ws ? stopVoice() : startVoice()));
  window.addEventListener('beforeunload', stopVoice);
  boot();
})();
