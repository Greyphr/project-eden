// Eden admin panel. No inline scripts or styles (strict CSP). All server text is inserted with
// textContent, never innerHTML, so nothing a stranger writes (e.g. a song title) can run as code.
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);

  // ---------- colour theme
  // The accent colour is a set of CSS variables (style.css); a theme is just <html data-theme="...">. Violet is the
  // default and has no attribute. Saved in this browser, and applied before anything else so the page never flashes violet.
  const THEMES = ['violet', 'blue', 'green', 'red', 'orange'];
  function savedTheme() { try { return localStorage.getItem('eden.theme'); } catch (_) { return null; } }
  function applyTheme(name, save) {
    const t = THEMES.includes(name) ? name : 'violet';
    if (t === 'violet') delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = t;
    document.querySelectorAll('[data-theme-pick]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.themePick === t)));
    if (save) { try { localStorage.setItem('eden.theme', t); } catch (_) { /* private mode */ } }
    window.dispatchEvent(new Event('eden-theme'));   // the orb redraws in the new colours
  }
  applyTheme(savedTheme(), false);
  $('theme-grid').addEventListener('click', (e) => {
    const b = e.target.closest('[data-theme-pick]'); if (b) applyTheme(b.dataset.themePick, true);
  });

  let csrf = '', me = null, outCtx = null, nextPlay = 0, playing = new Set();
  let approvalTimer = null, alertTimer = null;
  let notifData = { items: [], count: 0 };
  let alertLevel = 'ok', alertItems = [], alertReady = false, alertSeen = new Set();
  const PROFILE_IMAGE_MAX = 2 * 1024 * 1024;
  const profileDraft = { banner: null, pfp: null };   // null = keep saved image, '' = remove, otherwise a data URL
  const CROP_TARGETS = { banner: { w: 1600, h: 600 }, pfp: { w: 512, h: 512 } };
  const cropEditor = { kind: '', name: '', img: null, zoom: 1, panX: 0, panY: 0, target: null, input: null, drag: null };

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
    if (!r.ok) {
      let detail = data.detail;
      if (Array.isArray(detail)) detail = detail.map((d) => d && d.msg ? d.msg : String(d)).join('; ');
      if (detail && typeof detail === 'object') detail = JSON.stringify(detail);
      const e = new Error(detail || ('Error ' + r.status)); e.status = r.status; throw e;
    }
    return data;
  }

  // ---------- login / session
  function stopApprovalPolling() {
    if (approvalTimer !== null) { clearInterval(approvalTimer); approvalTimer = null; }
    if (alertTimer !== null) { clearInterval(alertTimer); alertTimer = null; }
  }

  function show(loggedIn) {
    if (!loggedIn) { stopApprovalPolling(); closeVoiceLog(); stopSpotify(); closeFull(); }
    $('login').hidden = loggedIn; $('app').hidden = !loggedIn;
    document.body.classList.toggle('in-app', loggedIn); leaving = !loggedIn;
  }

  async function boot() {
    try {
      const d = await api('/me');
      csrf = d.csrf; me = d; start();
      loadDiscordRpc();
    } catch (err) {
      show(false);
      // A 401 just means "not signed in". Anything else means the panel broke after sign-in: say so instead of silently resetting.
      if (err && err.status !== 401) {
        console.error('Eden: startup failed after sign-in', err);
        $('login-error').textContent = 'Signed in, but the panel failed to start: ' + (err.message || err);
      }
    }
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
    leaving = true; closeVoiceLog(); stopApprovalPolling(); stopWake(); stopSpotify();
    rpcSend('anime', null); rpcSend('manga', null);
    try { await api('/logout', { method: 'POST' }); } catch (_) { /* ignore */ }
    location.reload();
  });

  function start() {
    show(true);
    $('owner-tab').hidden = me.user.role !== 'owner';
    const aiTab = document.querySelector('#settings-tabs button[data-settings="ai"]');
    if (aiTab) aiTab.hidden = me.user.role !== 'owner';
    $('anime-tab-top').hidden = !me.anime_enabled || !featureAllowed('anime');
    $('manga-tab-top').hidden = !me.manga_enabled || !featureAllowed('manga');
    $('code-tab').hidden = !me.code_enabled || !['owner', 'family'].includes(me.user.role) || !featureAllowed('code');
    $('youtube-tab-top').hidden = !me.youtube_enabled || !['owner', 'family'].includes(me.user.role) || !featureAllowed('music');
    const mangaSettings = document.querySelector('.set-row.manga-settings');
    if (mangaSettings) mangaSettings.hidden = !homeAllowed('manga');
    homeWidgets = homeWidgetsClean(Array.isArray(me.home_widgets) ? me.home_widgets : HOME_DEFAULT_WIDGETS);
    homeLayout = homeLayoutClean(me.home_layout || {}, homeWidgets);
    if (me.manga_enabled && featureAllowed('manga') && ['owner', 'family'].includes(me.user.role)) {
      mangaHomeNotice(true);
      setInterval(() => { if (!document.hidden) mangaAutoRefresh(); }, 60000);
    }
    // Wake row (always listening) is hidden if wake service unavailable OR if serial key doesn't include wake feature
    const wakeAllowed = me.wake_available && featureAllowed('wake');
    if ($('wake-row')) $('wake-row').hidden = !wakeAllowed;
    $('wake-note').hidden = !wakeAllowed;
    if (!wakeAllowed) $('wake-toggle').checked = false;
    stopApprovalPolling();
    approvalTimer = setInterval(() => { refreshApprovals(); refreshNotifications(); }, 5000);
    alertTimer = setInterval(() => { if (!document.hidden) refreshAlerts(); }, 30000);
    loadHistory(); refreshAlerts(); refreshApprovals(); refreshNotifications(); refreshSpotify(); startPlayer(); paintHome(); paintProfile(true); switchTab('home'); warmMedia();
    if (me.user.role === 'owner') loadUpdates();
    if (wakeAllowed && pref.get('wake') !== 'off') startWake();   // always listening is on unless the person turned it off in Settings
    if (me.license_required && !me.features.length) addMsg('note', 'Enter your serial key in Settings \u2192 Account to unlock Eden.');
    const q = new URLSearchParams(location.search).get('spotify');
    if (q) { addMsg('note', q === 'connected' ? 'Spotify connected.' : 'Spotify connection failed.'); history.replaceState({}, '', '/'); }
  }

  // The server decides what this person may use (role + serial key) and sends it in /api/me as `features`.
  function featureAllowed(feature) {
    return !!(me && Array.isArray(me.features) && me.features.includes(feature));
  }


  // ---------- tabs (switchTab and the click handlers live in the panel module below)

  // ---------- chat
  function addMsg(kind, text, still = false) {
    const m = el('div', { className: 'msg ' + kind + (still ? ' still' : '') });   // .still: restored from history, no entrance
    if (kind === 'eden') { m.dataset.raw = text; renderMd(m, text); } else m.textContent = text;
    $('log').append(m); $('log').scrollTop = $('log').scrollHeight; mirrorChat(); return m;
  }

  // Build file preview elements for inline message display
  function buildFilePreviews(files) {
    if (!files || !files.length) return null;
    const wrap = el('div', { className: 'msg-attachments' });
    files.forEach((f) => {
      const item = el('div', { className: 'msg-attachment' });
      if (f.data) {
        // Image preview
        const img = el('img', { src: 'data:' + f.mime + ';base64,' + f.data, alt: f.name, loading: 'lazy' });
        item.append(img);
      } else if (f.kind === 'image') {
        item.append(el('div', { className: 'msg-attach-icon' }, icon('image')));
      } else if (f.kind === 'document' && f.text) {
        // Text file - show preview of content
        const preview = el('div', { className: 'msg-attach-text-preview' });
        preview.textContent = f.text.slice(0, 500) + (f.text.length > 500 ? '…' : '');
        item.append(el('div', { className: 'msg-attach-icon' }, icon('doc')), preview);
      } else {
        // Other files
        const info = el('div', { className: 'msg-attach-info' });
        info.append(
          el('div', { className: 'msg-attach-icon' }, icon('paperclip')),
          el('div', { className: 'msg-attach-name', textContent: f.name, title: f.name }),
          el('div', { className: 'msg-attach-meta', textContent: fmtBytes(f.size) })
        );
        item.append(info);
      }
      wrap.append(item);
    });
    return wrap;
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
    d.messages.forEach((m) => addMsg(m.role === 'user' ? 'you' : 'eden', m.content, true));
  }

  // ---------- attachments (the + inside the chat box: Documents, Images, Files)
  // Nothing is uploaded to disk. Text-like files are read in the browser and their text goes with the message;
  // pictures are shrunk to a small JPEG in the browser first so the model can see them; other formats go by name, type and size only.
  const ATTACH_IMAGE_MAX = 3, ATTACH_IMAGE_B64 = 160000, VISION_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);
  const ATTACH_MAX = 5, ATTACH_TEXT_MAX = 20000, ATTACH_READ_MAX = 200 * 1024, ATTACH_THUMB_MAX = 20 * 1024 * 1024;
  const TEXT_EXT = new Set(['txt', 'md', 'csv', 'tsv', 'json', 'xml', 'yaml', 'yml', 'log', 'ini', 'toml', 'py', 'js', 'ts', 'html', 'css', 'sh', 'sql', 'java', 'c', 'h', 'cpp', 'go', 'rs', 'rb', 'php']);
  const attached = [];
  let attachSeq = 0;

  function fmtBytes(n) { return n < 1024 ? n + ' B' : n < 1048576 ? (n / 1024).toFixed(0) + ' KB' : (n / 1048576).toFixed(1) + ' MB'; }
  function isTextLike(file) {
    const ext = (file.name.split('.').pop() || '').toLowerCase();
    return file.type.startsWith('text/') || /json|xml|yaml/.test(file.type) || TEXT_EXT.has(ext);
  }
  // Shrink a picture to a JPEG that fits the request budget (longest side 1024 px, then smaller until it fits).
  function shrinkImage(dataUrl) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onerror = () => reject(new Error('That image could not be read.'));
      img.onload = () => {
        let side = 1024, q = 0.82;
        for (let i = 0; i < 8; i += 1) {
          const k = Math.min(1, side / Math.max(img.naturalWidth, img.naturalHeight));
          const c = document.createElement('canvas'); c.width = Math.max(1, Math.round(img.naturalWidth * k)); c.height = Math.max(1, Math.round(img.naturalHeight * k));
          const g = c.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, c.width, c.height); g.drawImage(img, 0, 0, c.width, c.height);
          const out = c.toDataURL('image/jpeg', q);
          const b64 = out.slice(out.indexOf(',') + 1);
          if (b64.length <= ATTACH_IMAGE_B64) return resolve({ thumb: out, data: b64 });
          if (q > 0.55) q -= 0.12; else side = Math.round(side * 0.75);
        }
        reject(new Error('That image is too detailed to attach.'));
      };
      img.src = dataUrl;
    });
  }
  function paintAttachments() {
    paintPreview();
  }
  async function addAttachments(kind, fileList) {
    const files = Array.from(fileList || []);
    for (const file of files) {
      if (attached.length >= ATTACH_MAX) { addMsg('note', `You can attach up to ${ATTACH_MAX} files per message.`); break; }
      const item = { id: ++attachSeq, kind, name: file.name.slice(0, 120), mime: (file.type || '').slice(0, 100), size: file.size, text: null, thumb: '', data: '' };
      attached.push(item); paintAttachments();
      try {
        if (kind === 'image' || file.type.startsWith('image/')) {
          item.kind = 'image';
          if (file.size <= ATTACH_THUMB_MAX && VISION_TYPES.has(file.type)) {
            if (attached.filter((a) => a.data).length >= ATTACH_IMAGE_MAX) addMsg('note', `Eden can look at up to ${ATTACH_IMAGE_MAX} pictures per message; this one goes by name only.`);
            else { const shrunk = await shrinkImage(await readImage(file)); item.thumb = shrunk.thumb; item.data = shrunk.data; item.mime = 'image/jpeg'; }
          }
        } else if (isTextLike(file) && file.size <= ATTACH_READ_MAX) {
          item.text = (await file.text()).slice(0, ATTACH_TEXT_MAX);
        }
      } catch (_) { /* unreadable: it still goes by name */ }
      paintAttachments();
    }
  }
  function closeAttachMenu() { $('attach-menu').hidden = true; $('attach-btn').setAttribute('aria-expanded', 'false'); }
  $('attach-btn').addEventListener('click', (e) => {
    e.stopPropagation();
    const open = $('attach-menu').hidden;
    $('attach-menu').hidden = !open; $('attach-btn').setAttribute('aria-expanded', String(open));
    if (open) $('attach-menu').querySelector('button').focus();
  });
  $('attach-menu').addEventListener('click', (e) => {
    const b = e.target.closest('[data-attach]'); if (!b) return;
    closeAttachMenu(); $('attach-' + b.dataset.attach).click();
  });
  document.addEventListener('click', (e) => { if (!$('attach-menu').hidden && !e.target.closest('.attach-wrap')) closeAttachMenu(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('attach-menu').hidden) { closeAttachMenu(); $('attach-btn').focus(); } });
  ['document', 'image', 'file'].forEach((kind) => {
    $('attach-' + kind).addEventListener('change', (e) => { const picked = e.target.files; addAttachments(kind, picked).then(() => { e.target.value = ''; }); });
  });

  // ---------- voice transcription (chat microphone)
  let voiceRec = null;
  $('attach-voice').addEventListener('click', async () => {
    closeAttachMenu();
    if (voiceRec) {
      // Stop recording and transcribe
      try {
        const bytes = await voiceRec.stop();
        voiceRec = null;
        $('attach-voice').classList.remove('rec');
        const d = await apiBin('/voice/transcribe', bytes);
        if (d.text) {
          // Add transcribed text to chat input
          const input = $('chat-input');
          input.value = (input.value + (input.value ? ' ' : '') + d.text).trim();
          input.focus();
        }
      } catch (err) {
        addMsg('note', 'Transcription failed: ' + err.message);
      }
      return;
    }
    // Start recording
    try {
      voiceRec = await startRecorder();
      $('attach-voice').classList.add('rec');
    } catch (err) {
      addMsg('note', 'Microphone error: ' + err.message);
    }
  });

  // ---------- chat preview (for large texts, documents, images)
  function paintPreview() {
    const box = $('chat-preview');
    if (!attached.length) { box.hidden = true; box.replaceChildren(); return; }
    box.hidden = false;
    box.replaceChildren(...attached.map((a, idx) => {
      const wrap = el('div', { className: 'preview-item' });
      // Thumbnail/preview
      const preview = el('div', { className: 'preview-media' });
      if (a.thumb) {
        preview.append(el('img', { src: a.thumb, alt: a.name }));
      } else if (a.kind === 'image') {
        preview.append(el('span', { className: 'ico-lg' }, icon('image')));
      } else if (a.kind === 'document' && a.text) {
        preview.append(el('span', { className: 'ico-lg' }, icon('doc')));
      } else {
        preview.append(el('span', { className: 'ico-lg' }, icon('paperclip')));
      }
      // Info
      const info = el('div', { className: 'preview-info' },
        el('div', { className: 'preview-name', textContent: a.name, title: a.name }),
        el('div', { className: 'preview-meta', textContent: fmtBytes(a.size) + (a.text ? ' · text' : (a.data ? ' · image' : ' · file')) }));
      // Remove button
      const rm = el('button', { type: 'button', className: 'preview-remove', 'aria-label': 'Remove ' + a.name });
      rm.append(icon('x'));
      rm.addEventListener('click', () => { attached.splice(idx, 1); paintAttachments(); paintPreview(); $('chat-input').focus(); });
      wrap.append(preview, info, rm);
      return wrap;
    }));
  }

  // Call paintPreview from paintAttachments
  $('chat-form').addEventListener('submit', (e) => {
    e.preventDefault();
    let text = $('chat-input').value.trim();
    const files = attached.splice(0).map((a) => {
      const f = { name: a.name, kind: a.kind, mime: a.mime, size: a.size };
      if (a.text != null) f.text = a.text;
      if (a.data) f.data = a.data;
      return f;
    });
    if (!text && !files.length) return;
    if (!text) text = files.length === 1 ? 'Please take a look at the attached file.' : 'Please take a look at the attached files.';
    $('chat-input').value = ''; paintAttachments(); sendChat(text, files);
  });

  // ---------- drag & drop for chat (entire chat area shows drop zone)
  (() => {
    const main = $('chat-main');
    const dropZone = $('drop-zone');
    const box = $('chat-box');
    const input = $('chat-input');
    let dragCounter = 0;

    function showDropZone() { dropZone.hidden = false; main.classList.add('drag-over'); }
    function hideDropZone() { dropZone.hidden = true; main.classList.remove('drag-over'); }

    ['dragenter', 'dragover', 'dragleave', 'drop'].forEach((evt) => {
      main.addEventListener(evt, (e) => { e.preventDefault(); e.stopPropagation(); }, false);
    });
    main.addEventListener('dragenter', (e) => {
      dragCounter += 1;
      showDropZone();
    }, false);
    main.addEventListener('dragover', () => { showDropZone(); }, false);
    main.addEventListener('dragleave', (e) => {
      dragCounter -= 1;
      if (dragCounter === 0) hideDropZone();
    }, false);
    main.addEventListener('drop', (e) => {
      dragCounter = 0; hideDropZone();
      const files = e.dataTransfer.files;
      if (files.length) addAttachments('file', files);
    }, false);
  })();

  // ---------- memory
  async function loadFacts() {
    const [d, s] = await Promise.all([api('/facts'), api('/summaries')]);   // independent: ask for both at once
    const ul = $('facts'); ul.replaceChildren();
    if (!d.facts.length) ul.append(el('li', { textContent: 'Nothing saved yet. Just talk to Eden, or try: "Remember that my favourite food is jollof rice."' }));
    d.facts.forEach((f) => {
      const del = el('button', { className: 'ghost', textContent: 'Forget' });
      del.addEventListener('click', async () => { await api('/facts/' + f.id, { method: 'DELETE' }); loadFacts(); });
      const tag = f.category && f.category !== 'general' ? el('em', { className: 'muted small', textContent: f.category + ' ' }) : '';
      ul.append(el('li', { className: f.trusted ? '' : 'untrusted' }, el('span', { textContent: f.text }), tag, del));
    });
    const sl = $('summaries'); sl.replaceChildren();
    if (!s.summaries.length) sl.append(el('li', { textContent: s.auto_learn ? 'No conversation notes yet. Eden writes one after about a dozen of your messages.' : 'Automatic learning is off (AUTO_LEARN=false).' }));
    s.summaries.forEach((n) => {
      const del = el('button', { className: 'ghost', textContent: 'Forget' });
      del.addEventListener('click', async () => { await api('/summaries/' + n.id, { method: 'DELETE' }); loadFacts(); });
      sl.append(el('li', {}, el('span', { textContent: n.text }), del));
    });
  }

  // ---------- approvals
  async function refreshApprovals(force = false) {
    let d;
    try { d = await api('/approvals'); }
    catch (err) {
      if (err && err.status === 401) { stopApprovalPolling(); closeNotifications(); show(false); }
      return;
    }
    const badge = $('badge'); badge.hidden = !d.pending.length; badge.textContent = d.pending.length;
    paintApprovalsHome(d.pending);
    const box = $('approvals');
    // The 5-second poll must never wipe a passphrase someone is still typing: keep the rendered rows until the
    // field is empty and unfocused, then re-render from the fresh list.
    if (!force && (box.contains(document.activeElement) || Array.from(box.querySelectorAll('input')).some((i) => i.value))) return;
    box.replaceChildren();
    if (!d.pending.length) { box.append(el('p', { className: 'empty', textContent: 'Nothing is waiting. Risky actions Eden wants to take will appear here.' })); return; }
    d.pending.forEach((a) => {
      const pass = el('input', { type: 'password', placeholder: 'Your passphrase', autocomplete: 'current-password' });
      const msg = el('span', { className: 'muted' });
      const ok = el('button', { textContent: 'Approve' }), no = el('button', { className: 'ghost danger', textContent: 'Deny' });
      ok.addEventListener('click', async () => {
        if (!pass.value) { msg.textContent = 'Enter your passphrase.'; pass.focus(); return; }
        try { const r = await api(`/approvals/${a.id}/approve`, { method: 'POST', body: { passphrase: pass.value } });
          msg.textContent = r.status === 'ok' ? 'Done.' : r.message; pass.value = '';
          setTimeout(() => { refreshApprovals(true); refreshNotifications(); }, 500);
        } catch (err) { msg.textContent = err.message; }
      });
      no.addEventListener('click', async () => { await api(`/approvals/${a.id}/deny`, { method: 'POST' }); refreshApprovals(true); });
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
      : s.needs_reconnect ? 'One more step: press Reconnect so the panel can play music here (Spotify Premium).'
      : 'Connected.';
    const mayUse = ['owner', 'family'].includes(d.user.role);
    const canConnect = s.configured && mayUse && (!s.connected || s.needs_reconnect);
    $('spotify-connect').hidden = !canConnect;
    $('spotify-connect').textContent = s.connected ? 'Reconnect' : 'Connect Spotify';
    // Reconnect stays available whenever Spotify is set up, so a stuck panel player can always be re-authorised.
    const canReconnect = s.configured && mayUse;
    $('spotify-settings-connect').hidden = !canReconnect;
    $('spotify-settings-connect').textContent = s.connected ? 'Reconnect' : 'Connect Spotify';
    $('sp-connect').hidden = s.connected && !s.needs_reconnect;   // once connected the top panel has nothing left to say
    $('spotify-set-status').textContent = !s.configured ? 'Not set up: add SPOTIFY_CLIENT_ID to .env (see README).' : s.connected ? 'Connected.' : 'Not connected.';
    $('spotify-disconnect').hidden = !s.connected;
    sp.sdkAllowed = !!s.connected && !s.needs_reconnect && mayUse;
    if (sp.sdkAllowed) startPanelPlayer();
    paintSpotifyAccess(d);
  }
  async function connectSpotify(statusEl) {
    try { const d = await api('/spotify/login', { method: 'POST' }); location.href = d.url; }
    catch (err) { statusEl.textContent = err.message; }
  }
  $('spotify-connect').addEventListener('click', () => connectSpotify($('spotify-status')));
  $('spotify-settings-connect').addEventListener('click', () => connectSpotify($('spotify-set-status')));
  $('spotify-disconnect').addEventListener('click', async () => {
    try { await api('/spotify/disconnect', { method: 'POST' }); }
    catch (err) { $('spotify-set-status').textContent = err.message; return; }
    stopSpotify();
    await refreshSpotify();
  });

  // ---------- owner / system
  const row = (cells, head) => el('tr', {}, cells.map((c) => el(head ? 'th' : 'td', { textContent: String(c) })));
  async function loadOwner() {
    const [st, a] = await Promise.all([api('/status'), api('/audit?limit=30')]);
    paintOwnerStats(st);
    $('providers').replaceChildren(row(['Provider', 'Configured', 'OK', 'Failed', 'Limited', 'Limit/min', 'Cooldown s', 'Tokens in/out', 'Last error'], true),
      ...st.providers.map((p) => row([p.name, p.configured, p.ok, p.fail, p.rate_limited, p.rate_limit_per_min || 'none', p.cooldown_s, `${p.in_tokens}/${p.out_tokens}`, p.last_error || ''])));
    $('tools').replaceChildren(row(['Tool', 'Risk', 'Roles'], true), ...st.tools.map((t) => row([t.name, t.risk, t.roles.join(', ')])));
    $('audit').replaceChildren(row(['#', 'Time', 'Actor', 'Action', 'Detail'], true),
      ...a.entries.map((e) => row([e.seq, new Date(e.ts * 1000).toLocaleString(), e.actor, e.action, JSON.stringify(e.detail)])));
    loadUpdates();
    loadLogs();
  }
  $('verify-audit').addEventListener('click', async () => {
    const r = await api('/audit/verify');
    $('audit-result').textContent = r.ok ? 'Chain intact.' : 'TAMPERING DETECTED at entry ' + r.first_bad_seq;
  });

  let updateData = null, updateOrb = '';
  function paintUpdate(d) {
    updateData = d || null;
    const box = $('update-status'); if (!box) return;
    box.replaceChildren();
    if (!d) { box.append(el('p', { className: 'empty', textContent: 'No update information yet.' })); return; }
    const current = el('p', {}, el('strong', { textContent: 'Installed: ' }), document.createTextNode(String(d.current || 'unknown')));
    box.append(current);
    if (d.latest) box.append(el('p', {}, el('strong', { textContent: 'Latest: ' }), document.createTextNode(String(d.latest))));
    const state = d.error ? String(d.error)
      : d.update_available === true ? 'A newer release is available.'
        : d.update_available === false ? 'You are on the latest release.'
          : 'The latest release could not be compared with this version.';
    box.append(el('p', { className: d.update_available === true ? 'update-ok' : 'muted', textContent: state }));
    if (d.checked_at) box.append(el('p', { className: 'muted small', textContent: 'Checked ' + new Date(d.checked_at * 1000).toLocaleString() }));
    const release = d.release;
    const wrap = $('update-release'), notes = $('update-notes');
    wrap.hidden = !release;
    if (release) {
      notes.textContent = [release.name || release.tag || '', release.notes || 'No release notes.'].join('\n\n');
      const btn = $('update-queue');
      btn.hidden = !(d.apply_enabled && d.update_available === true && d.latest);
      btn.textContent = 'Queue ' + (d.latest || 'update');
      btn.dataset.tag = d.latest || '';
      btn.disabled = false;
    }
    $('update-note').textContent = d.apply_enabled ? 'Applying happens on the host with scripts/update.sh.' : 'Queuing is disabled (EDEN_UPDATE_APPLY=false).';
    updateOrb = d.update_available === true ? 'update_available' : '';
    applyAlertOrb();
  }

  async function loadUpdates(check = false) {
    if (!me || me.user.role !== 'owner') return;
    const box = $('update-status'); if (!box) return;
    box.replaceChildren(el('p', { className: 'empty', textContent: 'Checking GitHub...' }));
    try { paintUpdate(await api('/update/' + (check ? 'check' : 'status'), check ? { method: 'POST' } : {})); }
    catch (err) {
      box.replaceChildren(el('p', { className: 'empty', textContent: err.message || 'Could not check for updates.' }));
      updateOrb = ''; applyAlertOrb();
    }
  }

  $('update-check').addEventListener('click', () => loadUpdates(true));
  $('update-queue').addEventListener('click', async () => {
    const btn = $('update-queue'), tag = btn.dataset.tag;
    if (!tag) return;
    btn.disabled = true;
    try {
      const r = await api('/update/queue', { method: 'POST', body: { tag } });
      toast(r.message || 'Update queued.', 'info');
      btn.textContent = 'Queued';
    } catch (err) { toast(err.message || 'Could not queue the update.', 'bad'); btn.disabled = false; }
  });

  async function loadLogs() {
    if (!me || me.user.role !== 'owner') return;
    const box = $('logs-list'); if (!box) return;
    const level = $('logs-level').value, source = $('logs-source').value.trim();
    box.replaceChildren(el('p', { className: 'empty', textContent: 'Loading logs...' }));
    try {
      const d = await api('/logs?min_level=' + encodeURIComponent(level) + '&source=' + encodeURIComponent(source) + '&limit=150');
      const entries = Array.isArray(d.entries) ? d.entries : [];
      if (!entries.length) { box.replaceChildren(el('p', { className: 'empty', textContent: 'No matching log lines.' })); return; }
      box.replaceChildren(...entries.map((r) => el('div', { className: 'log-line' },
        el('span', { className: 'log-time', textContent: new Date(r.ts * 1000).toLocaleTimeString() }),
        el('span', { className: 'log-level lv-' + String(r.level || 'INFO'), textContent: String(r.level || '') }),
        el('span', { className: 'log-source', textContent: String(r.source || '') }),
        el('span', { className: 'log-msg', textContent: String(r.message || '') }),
        r.location ? el('code', { className: 'log-where', textContent: String(r.location) }) : '')));
    } catch (err) { box.replaceChildren(el('p', { className: 'empty', textContent: err.message || 'Could not load logs.' })); }
  }

  $('logs-refresh').addEventListener('click', loadLogs);
  $('logs-level').addEventListener('change', loadLogs);
  $('logs-source').addEventListener('change', loadLogs);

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
    $('vid-record').textContent = 'Record'; $('vid-record').disabled = false; $('vid-record').classList.remove('rec');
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
    const rec = enrol.rec; enrol.rec = null; $('vid-record').disabled = true; $('vid-record').classList.remove('rec'); vmsg('Checking...');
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
      enrol.rec = await startRecorder(); $('vid-record').textContent = 'Stop'; $('vid-record').classList.add('rec'); vmsg('Recording...');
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

  // ---------- always listening (offline detection; audio stays on this PC until the wake word)
  function wakeState(t) { $('wake-state').textContent = t; setOrb(orbState); }

  function releaseWakeAudio() {
    if (wake.mic) {
      wake.mic.stream.getTracks().forEach((t) => t.stop());
      try { if (wake.mic.src) wake.mic.src.disconnect(); if (wake.mic.node) wake.mic.node.disconnect(); } catch (_) { /* ignore */ }
      wake.mic = null;
    }
    if (wake.ctx) { wake.ctx.close().catch(() => {}); wake.ctx = null; }
  }

  function stopWake(keepAudio = false) {
    wake.enabled = false; wake.stopping = true; wake.gen += 1;
    clearTimeout(wake.retryTimer); wake.retryTimer = null;
    if (wake.ws) {
      try { if (wake.ws.readyState === 1) wake.ws.send(JSON.stringify({ type: 'stop' })); wake.ws.close(); } catch (_) { /* ignore */ }
      wake.ws = null;
    }
    releaseWakeAudio(); if (!keepAudio) stopPlayback();
    sleepMode = false; // Exit sleep mode when always listening is turned off
    $('wake-toggle').checked = false; wakeState('Off');
    wakeLive = false; settleOrb();
  }

  function scheduleWakeRetry() {
    if (!wake.enabled || wake.retryTimer !== null) return;
    const delay = wake.backoff;
    wake.backoff = Math.min(15000, delay * 2);
    wakeState('Wake service unavailable. Retrying...');
    wake.retryTimer = setTimeout(() => { wake.retryTimer = null; if (wake.enabled) startWake(); }, delay);
  }

  async function startWake() {
    stopWake(true);   // a reconnect must never cut off an answer that is still playing
    if (!me || !me.wake_available) { $('wake-toggle').checked = false; return; }
    wake.enabled = true; wake.stopping = false; $('wake-toggle').checked = true;
    const gen = ++wake.gen; wakeState('Connecting...');
    try {
      wake.ctx = new AudioContext();
      armResume(wake.ctx);
      await wake.ctx.audioWorklet.addModule('/worklet.js');
      if (gen !== wake.gen || !wake.enabled) return;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
      if (gen !== wake.gen || !wake.enabled) { stream.getTracks().forEach((t) => t.stop()); return; }
      wake.mic = { stream, src: null, node: null };   // reachable if a later setup step throws
      wake.ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/wake-live`);
      wake.ws.binaryType = 'arraybuffer';
      wake.ws.onmessage = (ev) => (typeof ev.data === 'string' ? onWakeLiveJson(JSON.parse(ev.data)) : playPcm(ev.data));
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
    if (m.type === 'listening') { wakeState('Listening for the wake word.'); wake.backoff = 1000; wakeLive = false; settleOrb(); }
    else if (m.type === 'wake') {
      wakeState('Wake word heard (score ' + Number(m.score || 0).toFixed(2) + ')');
      wakeLive = true;
      // Morning wake: if we were in sleep mode, exit it
      if (sleepMode) { sleepMode = false; }
      setOrb('listening');
    }
    else if (m.type === 'speaker') { speakerNote(m); }
    else if (m.type === 'ready') { wakeState(m.verified === false ? 'Session active (limited).' : 'Session active.'); wakeLive = true; setOrb('listening'); }
    else if (m.type === 'transcript') {
      showTranscript(m.who, m.text);
      // Check for "goodnight" command to enter sleep mode
      if (m.who === 'you' && /\bgoodnight\b/i.test(m.text)) {
        sleepMode = true;
        settleOrb();
        addMsg('eden', 'Goodnight! I\'ll be here when you wake up.');
      }
    }
    else if (m.type === 'interrupted') { stopPlayback(); }
    else if (m.type === 'turn_complete') { wakeState('Answer complete.'); settleOrb(); }
    else if (m.type === 'session_end') { wakeState('Listening for the wake word.'); wakeLive = false; settleOrb(); }
    else if (m.type === 'open_anime') { animeFromEden(m); }
    else if (m.type === 'notice') {
      wakeState(m.text);
      if (m.text === 'Wake service unavailable') {
        if (wake.ws) { try { wake.ws.close(); } catch (_) { /* ignore */ } wake.ws = null; }
      } else addMsg('note', m.text);
    } else if (m.type === 'error') { wakeState(m.text); addMsg('note', m.text); }
  }

  $('wake-toggle').addEventListener('change', () => {
    const on = $('wake-toggle').checked; pref.set('wake', on ? 'on' : 'off');
    if (on) startWake(); else stopWake();
  });

  $('profile-save').addEventListener('click', saveProfile);
  $('profile-banner-file').addEventListener('change', (e) => draftImage('banner', e.target));
  $('profile-pfp-file').addEventListener('change', (e) => draftImage('pfp', e.target));
  $('profile-remove-banner').addEventListener('click', () => { profileDraft.banner = ''; $('profile-banner-file').value = ''; $('profile-banner-name').textContent = ''; paintProfile(); });
  $('profile-remove-pfp').addEventListener('click', () => { profileDraft.pfp = ''; $('profile-pfp-file').value = ''; $('profile-pfp-name').textContent = ''; paintProfile(); });

  $('crop-canvas').addEventListener('pointerdown', cropDragStart);
  $('crop-canvas').addEventListener('pointermove', cropDragMove);
  $('crop-canvas').addEventListener('pointerup', cropDragEnd);
  $('crop-canvas').addEventListener('pointercancel', cropDragEnd);
  $('crop-zoom').addEventListener('input', (e) => {
    if (!cropEditor.img) return;
    cropEditor.zoom = Number(e.target.value) || 1;
    clampCropPan(); drawCrop();
  });
  $('crop-apply').addEventListener('click', applyCrop);
  $('crop-cancel').addEventListener('click', cancelCrop);
  $('crop-close').addEventListener('click', cancelCrop);
  $('crop-modal').addEventListener('click', (e) => { if (e.target === $('crop-modal')) cancelCrop(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('crop-modal').hidden) { e.preventDefault(); cancelCrop(); }
  });

  $('home-customize').addEventListener('click', () => homeCustomize($('home-customize-panel').hidden));
  $('home-customize-close').addEventListener('click', () => homeCustomize(false));
  $('home-catalog-search').addEventListener('input', () => {
    homeCatalogQuery = $('home-catalog-search').value.trim().toLowerCase();
    paintHomeCatalog();
  });
  $('home-manga-open').addEventListener('click', openMangaBookmarksFromHome);
  $('home-status-refresh').addEventListener('click', paintStatusWidget);
  $('home-todo-form').addEventListener('submit', addTodo);
  $('home-anime-schedule-refresh').addEventListener('click', () => loadAnimeNews(true));
  $('home-anime-livechart-refresh').addEventListener('click', () => loadAnimeNews(true));
  $('home-anime-tracker-refresh').addEventListener('click', () => loadAnimeTracker(true));
  $('home-alerts-refresh').addEventListener('click', refreshAlerts);
  $('approval-alerts-refresh').addEventListener('click', refreshAlerts);

  function speakerNote(m) {
    const t = { match: 'Voice verified.', mismatch: 'That voice did not match. Limited to time and weather.',
      unavailable: 'Voice check unavailable. Limited to time and weather.', not_enrolled: 'Tip: enrol your voice in the Voice ID tab so Eden can verify it is you.' }[m.status];
    if (t) addMsg('note', t + (m.score != null ? ` (score ${m.score.toFixed(2)}, needs ${m.threshold})` : ''));
  }

  let live = { who: null, node: null };
  function showTranscript(who, text) {
    if (live.who !== who) { live = { who, node: addMsg(who === 'you' ? 'you' : 'eden', '') }; }
    if (who === 'you') live.node.textContent += text;
    else { live.node.dataset.raw = (live.node.dataset.raw || '') + text; renderMd(live.node, live.node.dataset.raw); }
    $('log').scrollTop = $('log').scrollHeight; mirrorChat();
  }

  function stopPlayback() {
    playing.forEach((s) => { try { s.stop(); } catch (_) { /* done */ } });
    playing.clear(); nextPlay = 0;
    if (orbState === 'speaking') settleOrb();
  }

  // Eden's voice plays through one audio context that lives as long as the page. It is separate from the microphone
  // context, so reconnecting the wake socket, changing tab or panel, or a session ending never cuts an answer off.
  function outputCtx() {
    if (!outCtx || outCtx.state === 'closed') { outCtx = new AudioContext(); nextPlay = 0; }
    if (outCtx.state === 'suspended') outCtx.resume().catch(() => {});
    return outCtx;
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden && outCtx && outCtx.state === 'suspended') outCtx.resume().catch(() => {}); });

  function playPcm(buf) {
    const ctx = outputCtx();
    const i16 = new Int16Array(buf), f32 = new Float32Array(i16.length);
    for (let i = 0; i < i16.length; i++) f32[i] = i16[i] / 32768;
    const ab = ctx.createBuffer(1, f32.length, 24000); ab.copyToChannel(f32, 0);
    const s = ctx.createBufferSource(); s.buffer = ab; s.connect(ctx.destination);
    nextPlay = Math.max(nextPlay, ctx.currentTime); s.start(nextPlay); nextPlay += ab.duration;
    playing.add(s); s.onended = () => playing.delete(s);
    markSpeaking(ctx, nextPlay);
  }

  // =====================================================================================================
  // Panel chrome and widgets (the neon remake). Same rules as everything above: no inline markup, and every
  // string that came from a server, a song title or a stranger goes in with textContent.
  // =====================================================================================================
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const ICONS = {
    home: 'M3 11l9-8 9 8M5 10v10h5v-6h4v6h5V10',
    chat: 'M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z',
    code: 'M8 5l-6 7 6 7M16 5l6 7-6 7M14 3l-4 18',
    memory: 'M12 2.5l9 5-9 5-9-5 9-5zM3 12l9 5 9-5M3 16.5l9 5 9-5',
    shield: 'M12 3l8 3v6c0 4.5-3.2 8-8 9-4.8-1-8-4.5-8-9V6l8-3zM8.5 12l2.5 2.5 4.5-5',
    'user-check': 'M16 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2M10 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM16.5 11l2 2 3.5-4',
    activity: 'M3 12h4l3-8 4 16 3-8h4',
    media: 'M4 3h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM12 17v4M8 21h8M10 7.5v5l4.5-2.5-4.5-2.5z',
    music: 'M9 18V5l11-2v13M9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0zM20 16a3 3 0 1 1-6 0 3 3 0 0 1 6 0z',
    sliders: 'M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0M14 4v4M8 10v4M16 16v4',
    sparkles: 'M12 3l1.8 4.2L18 9l-4.2 1.8L12 15l-1.8-4.2L6 9l4.2-1.8L12 3zM19 14l.9 2.1L22 17l-2.1.9L19 20l-.9-2.1L16 17l2.1-.9L19 14z',
    plug: 'M9 7V3M15 7V3M7 7h10v4a5 5 0 0 1-10 0V7zM12 16v5',
    search: 'M11 19a8 8 0 1 1 0-16 8 8 0 0 1 0 16zM21 21l-4.3-4.3',
    bell: 'M6 8a6 6 0 1 1 12 0c0 7 3 8 3 8H3s3-1 3-8M10.3 21a2 2 0 0 0 3.4 0',
    dial: 'M12 21a9 9 0 1 1 0-18 9 9 0 0 1 0 18zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z',
    menu: 'M4 7h16M4 12h16M4 17h16',
    mic: 'M12 14a3 3 0 0 0 3-3V6a3 3 0 0 0-6 0v5a3 3 0 0 0 3 3zM6 11a6 6 0 0 0 12 0M12 17v4',
    ear: 'M6 9a6 6 0 1 1 12 0c0 3-2 4-3 6s-1 4-3.5 4A3.5 3.5 0 0 1 8 15.5M9.5 9a2.5 2.5 0 0 1 5 0',
    play: 'M7 4.5v15l13-7.5-13-7.5z',
    youtube: 'M21.6 7.2a2.5 2.5 0 0 0-1.8-1.8C18.2 5 12 5 12 5s-6.2 0-7.8.4a2.5 2.5 0 0 0-1.8 1.8C2 8.8 2 12 2 12s0 3.2.4 4.8a2.5 2.5 0 0 0 1.8 1.8C5.8 19 12 19 12 19s6.2 0 7.8-.4a2.5 2.5 0 0 0 1.8-1.8c.4-1.6.4-4.8.4-4.8s0-3.2-.4-4.8zM10 15V9l5.5 3-5.5 3z',
    pause: 'M7 5h3.5v14H7zM13.5 5H17v14h-3.5z',
    next: 'M5 5l10 7-10 7V5zM19 5v14',
    repeat: 'M17 2l4 4-4 4M3 11v-1a4 4 0 0 1 4-4h14M7 22l-4-4 4-4M21 13v1a4 4 0 0 1-4 4H3',
    prev: 'M19 5L9 12l10 7V5zM5 5v14',
    volume: 'M11 5L6 9H3v6h3l5 4V5zM15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13',
    plus: 'M12 5v14M5 12h14',
    queue: 'M3 6h12M3 12h12M3 18h8M18 15v6M15 18h6',
    x: 'M6 6l12 12M18 6L6 18',
    'chevron-left': 'M15.500 5l-7 7 7 7',
    logout: 'M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9',
    send: 'M22 2L11 13M22 2l-7 20-4-9-9-4 20-7z',
    eye: 'M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z',
    'eye-off': 'M3 3l18 18M10.6 5.1A10 10 0 0 1 12 5c6.5 0 10 7 10 7a17 17 0 0 1-3.2 4M6.5 6.6A16 16 0 0 0 2 12s3.5 7 10 7a9.700 9.700 0 0 0 4-.9M9.9 9.9a3 3 0 0 0 4.200 4.200',
    list: 'M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01',
    trend: 'M3 17l6-6 4 4 8-8M15 7h6v6',
    clock: 'M12 21a9 9 0 1 1 0-18 9 9 0 0 1 0 18zM12 7v5l3 2',
    server: 'M4 4h16v7H4zM4 13h16v7H4zM8 7.500h.01M8 16.500h.01',
    expand: 'M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5',
    leaf: 'M5 19c0-8 5-14 15-14 0 10-6 15-14 15M5 19c2-4 5-7 9-9',
    refresh: 'M20 11a8 8 0 0 0-14.500-3.500M4 4v4h4M4 13a8 8 0 0 0 14.500 3.500M20 20v-4h-4',
    book: 'M4 5.5A2.5 2.5 0 0 1 6.5 3H20v15H6.5A2.5 2.5 0 0 0 4 20.5V5.5zM4 20.5A2.5 2.5 0 0 1 6.5 18H20',
    check: 'M4 12.5l5 5L20 6.5',
    circle: 'M12 21a9 9 0 1 1 0-18 9 9 0 0 1 0 18z',
    trash: 'M4 7h16M9 7V5h6v2M6 7l1 14h10l1-14M10 11v6M14 11v6',
    doc: 'M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8l-5-5zM14 3v5h5M9 13h6M9 17h6',
    image: 'M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM8.5 10a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zM21 15l-5-5L5 21',
    paperclip: 'M21 11.5l-8.5 8.5a5.5 5.5 0 0 1-8-8L13 3.5a3.5 3.5 0 0 1 5 5l-8.5 8.5a1.5 1.5 0 0 1-2-2L15 7',
  };
  const FILLED = new Set(['play', 'pause']);
  function icon(name) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24'); svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('class', FILLED.has(name) ? 'svg fill' : 'svg');
    const path = document.createElementNS(SVG_NS, 'path'); path.setAttribute('d', ICONS[name] || ICONS.dial);
    svg.append(path); return svg;
  }
  function paintIcons(root = document) {
    root.querySelectorAll('i.ico[data-icon]').forEach((n) => { if (!n.firstChild) n.append(icon(n.dataset.icon)); });
  }
  function setIcon(btn, name, label) {
    if (btn.dataset.icon !== name) { btn.dataset.icon = name; const i = btn.querySelector('.ico') || btn; i.replaceChildren(icon(name)); }
    if (label) btn.setAttribute('aria-label', label);
  }
  function ico(name) { return el('i', { className: 'ico' }, icon(name)); }
  const pref = {
    get(k) { try { return localStorage.getItem('eden.' + k); } catch (_) { return null; } },
    set(k, v) { try { localStorage.setItem('eden.' + k, v); } catch (_) { /* private mode */ } },
  };

  // Anime settings (initialized after pref is available)
  const animeQualityEl = $('anime-pref-quality');
  const animeDubEl = $('anime-pref-dub');
  if (animeQualityEl) {
    animeQualityEl.value = pref.get('anime.quality') || '-1';
    animeQualityEl.addEventListener('change', () => pref.set('anime.quality', animeQualityEl.value));
  }
  if (animeDubEl) {
    animeDubEl.checked = pref.get('anime.dub') === 'true';
    animeDubEl.addEventListener('change', () => pref.set('anime.dub', String(animeDubEl.checked)));
  }

  // ---------- Discord Rich Presence (desktop shell only; the browser build simply has no bridge)
  const desktopBridge = () => {
    const bridge = window.edenDesktop;
    return bridge && bridge.isDesktop ? bridge : null;
  };
  let discordRpcOn = pref.get('discord.rpc') !== 'off';
  const rpcSent = {};
  function rpcSend(source, activity) {
    const bridge = desktopBridge();
    if (!bridge || typeof bridge.rpc !== 'function') return;
    const key = activity
      ? [activity.title || '', activity.detail || '', activity.playing === false ? '0' : '1'].join('|')
      : '';
    if (rpcSent[source] === key) return;
    rpcSent[source] = key;
    bridge.rpc({ source, activity });
  }
  function applyDiscordRpc(on) {
    discordRpcOn = !!on;
    pref.set('discord.rpc', discordRpcOn ? 'on' : 'off');
    const toggle = $('discord-rpc-toggle');
    if (toggle) toggle.checked = discordRpcOn;
    const bridge = desktopBridge();
    if (bridge && typeof bridge.setRpcEnabled === 'function') bridge.setRpcEnabled(discordRpcOn);
  }
  async function loadDiscordRpc() {
    try {
      const d = await api('/account/discord-rpc');
      applyDiscordRpc(!!d.enabled);
    } catch (_) { /* keep the browser's last choice */ }
  }
  const rpcToggleEl = $('discord-rpc-toggle');
  if (rpcToggleEl) {
    rpcToggleEl.addEventListener('change', () => {
      applyDiscordRpc(rpcToggleEl.checked);
      api('/account/discord-rpc', { method: 'PUT', body: { enabled: rpcToggleEl.checked } })
        .catch(() => toast('Could not save the Discord setting.'));
    });
  }
  applyDiscordRpc(discordRpcOn);

  // Always listening is on by default. A browser keeps audio paused until the page has had a click or key press.
  let leaving = false;
  function armResume(ctx) {
    if (ctx.state === 'running') return;
    wakeState('Click anywhere on the page to start listening.');
    const go = () => { ctx.resume().catch(() => {}); };
    ['pointerdown', 'keydown'].forEach((ev) => document.addEventListener(ev, go, { once: true }));
  }

  // ---------- motion: popups and overlays leave with an animation instead of vanishing
  // The exit styles are the .is-leaving class in style.css; LEAVE_MS matches --t-leave there. Nothing animates when the
  // person asked for reduced motion.
  const LEAVE_MS = 220;
  const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function showAnimated(node) {
    clearTimeout(node._leave);
    node.classList.remove('is-leaving');
    node.inert = false;
    node.hidden = false;
  }

  function hideAnimated(node, after) {
    if (node.hidden || node.classList.contains('is-leaving')) return;
    if (reducedMotion()) { node.hidden = true; if (after) after(); return; }
    node.classList.add('is-leaving');
    node.inert = true;                       // it is on its way out: no clicks or focus while it fades
    node._leave = setTimeout(() => {
      node.hidden = true;
      node.classList.remove('is-leaving');
      node.inert = false;
      if (after) after();
    }, LEAVE_MS);
  }

  // ---------- toasts
  function dismissToast(t) {
    if (t.classList.contains('out')) return;
    t.style.setProperty('--h', t.offsetHeight + 'px');   // so the stack can close the gap as it leaves
    t.classList.add('out');
    setTimeout(() => t.remove(), 400);
  }

  function toast(text, kind = 'info') {
    const box = $('toasts');
    const t = el('div', { className: 'toast ' + kind, textContent: String(text || '').slice(0, 200), role: 'status' });
    box.append(t);
    const live = [...box.children].filter((n) => !n.classList.contains('out'));
    live.slice(0, Math.max(0, live.length - 4)).forEach(dismissToast);
    setTimeout(() => dismissToast(t), 3400);
  }

  // ---------- the orb: one state shared by every orb on screen
  let orbState = 'idle', speakTimer = null, chatBusy = 0, wakeLive = false, sleepMode = false;
  function orbText(state) {
    if (state === 'alert') return 'Eden needs attention';
    if (state === 'update_available') return 'An Eden update is available';
    if (state === 'sleep') return 'Hey Eden!';
    if (!me || !me.wake_available) return 'The wake word service is not set up';
    if (state === 'idle') return wake.enabled ? 'Getting ready to listen' : 'Always listening is off. Turn it on in Settings.';
    return { armed: 'Listening for Eden', listening: 'Listening to you', thinking: 'Thinking', speaking: 'Speaking' }[state] || '';
  }
  function setOrb(state) {
    orbState = state;
    document.querySelectorAll('[data-orb]').forEach((o) => { o.dataset.state = state; o.setAttribute('aria-label', 'Eden: ' + orbText(state)); });
    document.querySelectorAll('[data-orb-text]').forEach((n) => { n.textContent = orbText(state); });
  }
  function baselineOrb() {
    if (sleepMode) return 'sleep';
    if (chatBusy > 0) return 'thinking';
    if (wake.enabled && wake.ws && wakeLive) return 'listening';
    if (alertLevel === 'alert') return 'alert';
    if (updateOrb) return updateOrb;
    if (wake.enabled && wake.ws) return 'armed';
    return 'idle';
  }
  function settleOrb() { clearTimeout(speakTimer); speakTimer = null; setOrb(baselineOrb()); }
  function applyAlertOrb() {
    if (chatBusy > 0 || ['listening', 'thinking', 'speaking'].includes(orbState)) return;
    setOrb(alertLevel === 'alert' ? 'alert' : baselineOrb());
  }
  function markSpeaking(ctx, endAt) {
    setOrb('speaking'); clearTimeout(speakTimer);
    speakTimer = setTimeout(settleOrb, Math.max(250, (endAt - ctx.currentTime) * 1000 + 250));
  }
  // ---------- tabs and shared navigation
  // Tabs switch instantly and fade in with a short CSS animation (style.css). There is deliberately no page-wide view
  // transition: it re-renders every blurred card on screen for the whole fade, which is what made tabs feel slow.
  // `animate` is kept so existing callers do not change; it no longer does anything.
  // Every switch also pushes the page it left onto navStack, which is what Esc walks back through.
  const MEDIA_VIEWS = ['spotify', 'youtube', 'anime', 'manga'];
  const SETTINGS_VIEWS = ['general', 'voice', 'history', 'ai', 'memory', 'privacy', 'integrations', 'account'];
  const TAB_PARENT = { spotify: 'media', youtube: 'media', anime: 'media', manga: 'media', voiceid: 'settings', voicelog: 'settings' };
  let mediaView = 'spotify', settingsView = 'general';
  const navStack = [];
  let navGoingBack = false;
  function navPush(view) {
    if (!view || navStack[navStack.length - 1] === view) return;
    navStack.push(view);
    if (navStack.length > 40) navStack.shift();
  }

  function showMedia(name) {
    const wanted = MEDIA_VIEWS.includes(name) ? name : mediaView;
    const button = document.querySelector('#media-tabs-top button[data-media="' + wanted + '"]');
    if (!button || button.hidden) return mediaView;
    mediaView = wanted;
    document.querySelectorAll('#media-tabs-top button').forEach((b) => {
      const on = b === button;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', String(on));
    });
    document.querySelectorAll('#tab-media .media-pane').forEach((pane) => { pane.hidden = pane.id !== 'tab-' + wanted; });
    return wanted;
  }

  function showSettings(name) {
    const wanted = SETTINGS_VIEWS.includes(name) ? name : settingsView;
    settingsView = wanted;
    document.querySelectorAll('#settings-tabs button').forEach((b) => {
      const on = b.dataset.settings === wanted;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', String(on));
    });
    document.querySelectorAll('#tab-settings .settings-pane').forEach((pane) => {
      pane.hidden = pane.dataset.settingsPane !== wanted;
    });
    return wanted;
  }

  function switchTab(name, animate = false) {
    const parent = TAB_PARENT[name] || (SETTINGS_VIEWS.includes(name) ? 'settings' : name);
    // Media: the sidebar button opens the last media view; the sub-tabs live in the top-bar #media-tabs-top.
    const t = parent === 'media'
      ? document.querySelector('#media-tabs-top button[data-media="' + (MEDIA_VIEWS.includes(name) ? name : mediaView) + '"]')
      : document.querySelector('#tabs button[data-tab="' + parent + '"]');
    if (!t || t.hidden) return;
    const wanted = parent === 'media' ? (MEDIA_VIEWS.includes(name) ? name : mediaView)
      : parent === 'settings' ? (name === 'voiceid' ? 'voice' : name === 'voicelog' ? 'history'
        : SETTINGS_VIEWS.includes(name) ? name : settingsView)
      : parent;
    const apply = () => {
      document.querySelectorAll('#tabs button').forEach((b) => b.classList.toggle('active', b.dataset.tab === parent));
      $('media-tabs-top').hidden = parent !== 'media';
      $('app').dataset.tab = parent;
      $('app').dataset.view = wanted;
      document.querySelectorAll('.stage > .tab').forEach((s) => { s.hidden = s.id !== 'tab-' + parent; });
      const media = parent === 'media' ? showMedia(wanted) : mediaView;
      const setting = parent === 'settings' ? showSettings(wanted) : settingsView;
      if (!(parent === 'media' && media === 'manga')) rpcSend('manga', null);
      if (parent === 'settings' && setting === 'history') openVoiceLog(); else closeVoiceLog();
      if (parent === 'memory' || (parent === 'settings' && setting === 'memory')) loadFacts();
      if (parent === 'owner') { loadOwner(); refreshAlerts(); }
      if (parent === 'notifications') refreshAlerts();
      if (parent === 'media' && media === 'spotify') { refreshSpotify(); spOpen(); }
      if (parent === 'media' && media === 'youtube') loadYouTube(); else closeYouTube();
      if (parent === 'media' && media === 'anime') loadAnime(); else closeAnimePlayer();
      if (parent === 'media' && media === 'manga') loadManga(); else mangaAutoStop();
      if (parent === 'code') loadCode(); else stopCodePoll();
      if (parent === 'settings' && setting === 'integrations') mangaLoadAccount();
      if (parent === 'settings' && setting === 'integrations') loadDiscordRpc();
      if (parent === 'settings' && setting === 'voice') refreshVoiceId();
      if (parent === 'settings' && setting === 'account') loadAccount();
      if (parent === 'settings' && setting === 'privacy') loadSerialKeyInfo();
      if (parent === 'settings' && setting === 'ai') { loadAIProvidersStatus(); setupAIApiKeyForm(); }
      if (parent === 'home') { paintHomeWidgets(); refreshAlerts(); refreshApprovals(); refreshNotifications(); }
      if (parent === 'chat') { const l = $('log'); l.scrollTop = l.scrollHeight; }
      $('app').querySelector('.stage').scrollTop = 0;
    };
    const first = !$('app').dataset.tab;
    const same = $('app').dataset.tab === parent && $('app').dataset.view === wanted;
    if (!first && !same && !navGoingBack) navPush($('app').dataset.view);
    apply();
  }
  $('tabs').addEventListener('click', (e) => {
    const t = e.target.closest('button[data-tab]'); if (t) switchTab(t.dataset.tab, true);
  });
  $('media-tabs-top').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-media]'); if (b) switchTab(b.dataset.media, true);
  });
  $('settings-tabs').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-settings]'); if (b) switchTab(b.dataset.settings, true);
  });

  // ---------- Esc is the back button
  // One press steps back one level, in this order: an open popup closes (each popup has its own Esc handler, so this
  // only has to stay out of its way); typing in a field just leaves the field; then the deepest thing on the page
  // steps back (a player to its page, a detail view to its list); then the tab you came from; and finally Home.
  const shown = (id) => { const n = $(id); return !!n && !n.hidden && n.getClientRects().length > 0; };   // works for fixed-position popups too
  const pressIfShown = (id) => { if (!shown(id)) return false; $(id).click(); return true; };
  const POPUPS = ['attach-menu', 'crop-modal', 'notif-panel', 'npfull', 'dial'];
  function stepBackInPage() {
    const view = $('app').dataset.view;
    if (view === 'youtube') return pressIfShown('yt-close');
    if (view === 'anime') return pressIfShown('anime-close') || pressIfShown('anime-back');
    if (view === 'manga') return pressIfShown('manga-top-back');
    if (view === 'spotify') {
      if (pressIfShown('sp-playlist-back')) return true;
      if (spView.sec !== 'discover') { spSection('discover'); return true; }
    }
    if (view === 'home' && !$('home-customize-panel').hidden) { homeCustomize(false); return true; }
    return false;
  }
  function goBack() {
    if (stepBackInPage()) return;
    navGoingBack = true;
    try {
      while (navStack.length) {
        const view = navStack.pop();
        switchTab(view);
        if ($('app').dataset.view === view) return;   // a tab that is gone (hidden) is skipped
      }
      if ($('app').dataset.view !== 'home') switchTab('home');
    } finally { navGoingBack = false; }
  }
  // Capture phase: this looks at the page as it was *before* the key press, so a popup that closes itself on this same
  // Esc is not followed by a second "back".
  window.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
    if ($('app').hidden) return;
    if (POPUPS.some(shown)) return;
    if (shown('cmd-list')) return;
    const a = document.activeElement;
    if (a && (/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName) || a.isContentEditable)) { a.blur(); return; }
    e.preventDefault();
    goBack();
  }, true);

  // ---------- Media: YouTube search and inline playback
  const yt = { query: '', busy: false };
  const YT_MEDIA_ID = /^[A-Za-z0-9_-]{11}$/;
  function closeYouTube() {
    $('yt-frame').replaceChildren();
    $('yt-player').hidden = true;
    $('yt-title').textContent = ''; $('yt-channel').textContent = ''; $('yt-desc').textContent = '';
  }
  function playYouTube(item) {
    if (!item || !YT_MEDIA_ID.test(item.video || '')) return;
    const frame = el('iframe', {
      src: 'https://www.youtube-nocookie.com/embed/' + encodeURIComponent(item.video) + '?autoplay=1&rel=0',
      title: String(item.title || 'YouTube video').slice(0, 120),
    });
    frame.setAttribute('allow', 'accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share');
    frame.setAttribute('allowfullscreen', '');
    frame.setAttribute('referrerpolicy', 'strict-origin-when-cross-origin');
    $('yt-frame').replaceChildren(frame);
    $('yt-title').textContent = String(item.title || '').slice(0, 120);
    $('yt-channel').textContent = String(item.channel || '').slice(0, 80);
    $('yt-desc').textContent = String(item.description || '').slice(0, 240);
    $('yt-player').hidden = false;
    $('yt-player').scrollIntoView({ block: 'nearest' });
  }
  function renderYouTubeResults(items) {
    const box = $('yt-results');
    box.replaceChildren();
    items.forEach((item) => {
      if (!item || !YT_MEDIA_ID.test(item.video || '')) return;
      const text = el('span', { className: 'yt-result-text' },
        el('strong', { textContent: String(item.title || 'Untitled').slice(0, 120) }),
        el('span', { className: 'muted small', textContent: String(item.channel || '').slice(0, 80) }));
      const button = el('button', { type: 'button', className: 'yt-result' },
        el('span', { className: 'yt-result-play' }, ico('play')), text);
      button.addEventListener('click', () => playYouTube(item));
      box.append(button);
    });
  }
  async function searchYouTube(query) {
    const q = String(query || '').trim();
    yt.query = q;
    closeYouTube();
    $('yt-results').replaceChildren();
    const status = $('yt-status');
    if (!q) { status.textContent = 'Search for a video to get started.'; return; }
    if (yt.busy) return;
    yt.busy = true;
    status.textContent = 'Searching YouTube...';
    try {
      const d = await api('/youtube/search?q=' + encodeURIComponent(q));
      if (!d.configured) { status.textContent = 'Add YOUTUBE_API_KEY to .env to search YouTube.'; return; }
      if (d.error) { status.textContent = d.error; return; }
      const items = Array.isArray(d.results) ? d.results : [];
      status.textContent = items.length ? items.length + ' result' + (items.length === 1 ? '' : 's') + ' for "' + q + '".'
        : 'No videos found for "' + q + '".';
      renderYouTubeResults(items);
    } catch (err) {
      status.textContent = err.message;
    } finally {
      yt.busy = false;
    }
  }
  function loadYouTube() {
    if (!me.youtube_enabled) { $('yt-status').textContent = 'Add YOUTUBE_API_KEY to .env to search YouTube.'; return; }
    if (!yt.query) $('yt-status').textContent = 'Search for a video to get started.';
  }
  $('yt-form').addEventListener('submit', (e) => { e.preventDefault(); searchYouTube($('yt-search').value); });
  $('yt-close').addEventListener('click', closeYouTube);

  document.addEventListener('click', (e) => {
    if (!$('notif-panel').hidden && !e.target.closest('#notif-panel') && !e.target.closest('#bell')) closeNotifications();
    const go = e.target.closest('[data-go]'); if (go) { closeNotifications(); switchTab(go.dataset.go, true); closeDial(); return; }
    const say = e.target.closest('[data-say]'); if (say) { sendChat(say.dataset.say); }
  });

  // ---------- Eden's replies: a small, safe markdown (bold, italics, code, headings, lists, links). DOM nodes only, never markup strings.
  const INLINE_MD = String.raw`(\`[^\`\n]+\`)|(\*\*[^*\n]+?\*\*)|(\*[^*\s][^*\n]*?\*)|(\[[^\]\n]{1,100}\]\(https?:\/\/[^\s)]{1,300}\))`;
  function mdInline(text) {
    const re = new RegExp(INLINE_MD, 'g'), out = [];
    let last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) out.push(text.slice(last, m.index));
      const tok = m[0];
      if (m[1]) out.push(el('code', { textContent: tok.slice(1, -1) }));
      else if (m[2]) out.push(el('strong', {}, mdInline(tok.slice(2, -2))));
      else if (m[3]) out.push(el('em', {}, mdInline(tok.slice(1, -1))));
      else {
        const mm = /^\[([^\]]+)\]\((https?:[^)]+)\)$/.exec(tok); let href = null;
        try { const u = new URL(mm[2]); if (u.protocol === 'https:' || u.protocol === 'http:') href = u.href; } catch (_) { /* not a link */ }
        out.push(href ? el('a', { href, target: '_blank', rel: 'noopener noreferrer', textContent: mm[1] }) : tok);
      }
      last = m.index + tok.length;
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
  }
  function mdBlocks(src) {
    const lines = String(src == null ? '' : src).replace(/\r\n?/g, '\n').split('\n'), out = [];
    let para = [], list = null, code = null;
    const flushPara = () => {
      if (!para.length) return;
      const p = el('p'); para.forEach((ln, i) => { if (i) p.append(el('br')); p.append(...mdInline(ln)); });
      out.push(p); para = [];
    };
    const flushList = () => { if (list) { out.push(list.node); list = null; } };
    for (const raw of lines) {
      if (code) {
        if (/^\s*```/.test(raw)) { out.push(el('pre', {}, el('code', { textContent: code.join('\n') }))); code = null; } else code.push(raw);
        continue;
      }
      if (/^\s*```/.test(raw)) { flushPara(); flushList(); code = []; continue; }
      const h = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/.exec(raw);
      const ul = /^\s*[-*\u2022]\s+(.*)$/.exec(raw), ol = /^\s*\d{1,3}[.)]\s+(.*)$/.exec(raw);
      if (h) { flushPara(); flushList(); out.push(el('div', { className: 'md-h md-h' + Math.min(h[1].length, 4) }, mdInline(h[2]))); }
      else if (ul || ol) {
        flushPara(); const tag = ul ? 'ul' : 'ol';
        if (!list || list.tag !== tag) { flushList(); list = { tag, node: el(tag) }; }
        list.node.append(el('li', {}, mdInline((ul || ol)[1])));
      }
      else if (/^\s*([-*_])\1\1+\s*$/.test(raw)) { flushPara(); flushList(); out.push(el('hr')); }
      else if (!raw.trim()) { flushPara(); flushList(); }
      else { flushList(); para.push(raw); }
    }
    if (code) out.push(el('pre', {}, el('code', { textContent: code.join('\n') })));
    flushPara(); flushList();
    return out;
  }
  const renderMd = (node, text) => node.replaceChildren(...mdBlocks(text));
  function trimMd(t) {
    let s = String(t || ''); if (s.length > 400) s = s.slice(0, 399) + '\u2026';
    return (s.match(/\*\*/g) || []).length % 2 ? s + '**' : s;
  }

  // ---------- who is signed in and the greeting
  function paintAvatar(node, url, name) {
    node.replaceChildren();
    if (url) node.append(el('img', { src: url, alt: '' }));
    else node.textContent = name.trim().charAt(0).toUpperCase() || '?';
  }
  function paintUser() {
    const name = me.user.display_name || me.user.name || '?';
    $('wake-na').hidden = !!me.wake_available;
    $('who').textContent = name; $('who-role').textContent = me.user.role; $('chip-name').textContent = name;
    const pfp = (me.profile && me.profile.pfp) || '';
    paintAvatar($('avatar'), pfp, name); paintAvatar($('chip-avatar'), pfp, name);
    paintClock();
    setOrb(baselineOrb());
  }
  function paintHome() { paintUser(); mirrorChat(); paintHomeWidgets(); }

  // The profile builder reads its draft from the file inputs; nothing is uploaded until Save is pressed.
  function profileImage(kind) {
    const draft = profileDraft[kind];
    return draft === null ? ((me.profile && me.profile[kind]) || '') : draft;
  }
  function paintProfile(resetForm = false) {
    if (!me) return;
    const p = me.profile || {}, name = p.display_name || me.user.display_name || me.user.name || '?';
    // Only a fresh login or a successful save may replace what the person is typing.
    if (resetForm) {
      $('profile-display').value = name;
      $('profile-preferred').value = p.preferred_name || '';
      $('profile-login-name').textContent = me.user.name;
    }
    const banner = profileImage('banner'), pfp = profileImage('pfp');
    const preview = $('profile-banner-preview');
    preview.replaceChildren();
    if (banner) preview.append(el('img', { src: banner, alt: '' }));
    paintAvatar($('profile-avatar-preview'), pfp, name);
    const hero = document.querySelector('#tab-home .hero');
    if (hero) {
      const saved = /^\/api\/profile\/media\/banner\?v=\d+$/.test(p.banner || '') ? p.banner : '';
      hero.dataset.banner = saved ? 'true' : 'false';
      hero.style.setProperty('--profile-banner', saved ? `url("${saved}")` : 'none');
    }
    $('profile-remove-banner').hidden = !banner;
    $('profile-remove-pfp').hidden = !pfp;
  }
  function readImage(file) {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result));
      r.onerror = () => reject(new Error('That image could not be read.'));
      r.readAsDataURL(file);
    });
  }
  function cropScale() {
    const t = cropEditor.target;
    return Math.max(t.w / cropEditor.img.naturalWidth, t.h / cropEditor.img.naturalHeight) * cropEditor.zoom;
  }
  function cropLimits() {
    const t = cropEditor.target, s = cropScale();
    return { x: Math.max(0, (cropEditor.img.naturalWidth * s - t.w) / 2),
             y: Math.max(0, (cropEditor.img.naturalHeight * s - t.h) / 2) };
  }
  function clampCropPan() {
    const lim = cropLimits();
    cropEditor.panX = Math.max(-lim.x, Math.min(lim.x, cropEditor.panX));
    cropEditor.panY = Math.max(-lim.y, Math.min(lim.y, cropEditor.panY));
  }
  function drawCrop() {
    if (!cropEditor.img || !cropEditor.target) return;
    const t = cropEditor.target, s = cropScale();
    const w = cropEditor.img.naturalWidth * s, h = cropEditor.img.naturalHeight * s;
    const canvas = $('crop-canvas'), ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, t.w, t.h);
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(cropEditor.img, (t.w - w) / 2 + cropEditor.panX, (t.h - h) / 2 + cropEditor.panY, w, h);
  }
  function openCrop(kind, url, name, input) {
    const target = CROP_TARGETS[kind];
    if (!target) return;
    const img = new Image();
    img.onload = () => {
      cropEditor.kind = kind; cropEditor.name = name || 'Image'; cropEditor.img = img;
      cropEditor.target = target; cropEditor.input = input; cropEditor.drag = null;
      cropEditor.zoom = 1; cropEditor.panX = 0; cropEditor.panY = 0;
      const canvas = $('crop-canvas');
      canvas.width = target.w; canvas.height = target.h;
      $('crop-stage').style.setProperty('--crop-aspect', target.w + ' / ' + target.h);
      $('crop-title').textContent = kind === 'banner' ? 'Crop banner' : 'Crop profile picture';
      $('crop-hint').textContent = kind === 'banner'
        ? 'Drag to move the banner, then zoom. It saves at 1600 × 600.'
        : 'Drag to move the picture, then zoom. It saves at 512 × 512.';
      $('crop-zoom').value = '1';
      $('crop-modal').hidden = false;
      drawCrop();
      $('crop-apply').focus();
    };
    img.onerror = () => { toast('That image could not be read.', 'bad'); if (input) input.value = ''; };
    img.src = url;
  }
  function closeCrop() {
    $('crop-modal').hidden = true;
    cropEditor.kind = ''; cropEditor.name = ''; cropEditor.img = null; cropEditor.target = null;
    cropEditor.input = null; cropEditor.drag = null;
  }
  function cancelCrop() {
    const input = cropEditor.input, kind = cropEditor.kind;
    closeCrop();
    if (input) input.value = '';
    const nameNode = kind && $('profile-' + kind + '-name');
    if (nameNode) nameNode.textContent = '';
  }
  function applyCrop() {
    if (!cropEditor.img) return;
    const kind = cropEditor.kind, name = cropEditor.name, input = cropEditor.input;
    const canvas = $('crop-canvas');
    let url = kind === 'pfp' ? canvas.toDataURL('image/png') : canvas.toDataURL('image/jpeg', 0.9);
    if (url.length > 2_700_000) url = canvas.toDataURL('image/jpeg', 0.82);
    if (url.length > 2_700_000) { toast('That crop is too large. Try a simpler image.', 'bad'); return; }
    profileDraft[kind] = url;
    closeCrop();
    if (input) input.value = '';
    const nameNode = $('profile-' + kind + '-name');
    if (nameNode) nameNode.textContent = name + ' (cropped)';
    paintProfile();
  }
  function cropPoint(e) {
    const r = $('crop-canvas').getBoundingClientRect(), t = cropEditor.target;
    return { x: (e.clientX - r.left) * t.w / r.width, y: (e.clientY - r.top) * t.h / r.height };
  }
  function cropDragStart(e) {
    if (!cropEditor.img) return;
    const p = cropPoint(e);
    cropEditor.drag = { id: e.pointerId, x: p.x, y: p.y };
    try { $('crop-canvas').setPointerCapture(e.pointerId); } catch (_) { /* not supported */ }
    e.preventDefault();
  }
  function cropDragMove(e) {
    if (!cropEditor.drag || cropEditor.drag.id !== e.pointerId) return;
    const p = cropPoint(e);
    cropEditor.panX += p.x - cropEditor.drag.x;
    cropEditor.panY += p.y - cropEditor.drag.y;
    cropEditor.drag = { id: e.pointerId, x: p.x, y: p.y };
    clampCropPan(); drawCrop();
    e.preventDefault();
  }
  function cropDragEnd(e) {
    if (cropEditor.drag && cropEditor.drag.id === e.pointerId) cropEditor.drag = null;
    try { $('crop-canvas').releasePointerCapture(e.pointerId); } catch (_) { /* already released */ }
  }
  async function draftImage(kind, input) {
    const file = input.files && input.files[0];
    if (!file) { paintProfile(); return; }
    if (!['image/gif', 'image/png', 'image/jpeg', 'image/webp'].includes(file.type) || file.size > PROFILE_IMAGE_MAX) {
      toast('Choose a PNG, JPEG, GIF or WebP under 2 MB.', 'bad'); input.value = '';
      return;
    }
    try {
      const url = await readImage(file);
      if (file.type === 'image/gif') {   // cropping would drop the animation, so keep the original GIF
        profileDraft[kind] = url;
        $('profile-' + kind + '-name').textContent = file.name;
        paintProfile();
        return;
      }
      openCrop(kind, url, file.name, input);
    } catch (err) { toast(err.message, 'bad'); input.value = ''; }
  }
  async function saveProfile() {
    const body = { display_name: $('profile-display').value, preferred_name: $('profile-preferred').value };
    for (const kind of ['banner', 'pfp']) if (profileDraft[kind] !== null) body[kind] = profileDraft[kind];
    const btn = $('profile-save'); btn.disabled = true;
    try {
      const d = await api('/profile', { method: 'POST', body });
      me.user = d.user; me.profile = d.profile;
      profileDraft.banner = profileDraft.pfp = null;
      $('profile-banner-file').value = ''; $('profile-pfp-file').value = '';
      $('profile-banner-name').textContent = ''; $('profile-pfp-name').textContent = '';
      paintUser(); paintClock(); paintProfile(true);
      toast('Profile saved.', 'ok');
    } catch (err) { toast(err.message, 'bad'); }
    finally { btn.disabled = false; }
  }

  // The clock, date and greeting. A wall terminal stays open for days, so they are repainted on a timer.
  function paintClock() {
    const d = new Date(), h = d.getHours();
    $('face-time').textContent = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    $('face-date').textContent = d.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' });
    if (!me) return;
    const first = (me.user.preferred_name || me.user.display_name || me.user.name || '?').trim().split(/\s+/)[0];
    $('hello').textContent = `${h < 12 ? 'Good morning' : h < 18 ? 'Good afternoon' : 'Good evening'}, ${first}`;
  }

  // Scrolling text fades out at an edge only while there is more of it past that edge.
  function watchEdges() {
    [document.querySelector('.stage'), $('log'), $('home-chat')].forEach((box) => {
      let queued = false;
      const paint = () => {
        queued = false;
        box.classList.toggle('fade-top', box.scrollTop > 2);
        box.classList.toggle('fade-bottom', box.scrollHeight - box.clientHeight - box.scrollTop > 2);
      };
      const later = () => { if (!queued) { queued = true; requestAnimationFrame(paint); } };
      box.addEventListener('scroll', later, { passive: true });
      new ResizeObserver(later).observe(box);
      new MutationObserver(later).observe(box, { childList: true, subtree: true, attributes: true, attributeFilter: ['hidden'] });
      later();
    });
  }

  // Home shows the last few messages. It is updated in place: a message it already shows is left alone (so nothing
  // replays), one that scrolled out of the last four is removed, and a new one is added and animates in.
  const mirrorNodes = new WeakMap();
  function mirrorChat() {
    const box = $('home-chat');
    const msgs = [...$('log').querySelectorAll('.msg.you, .msg.eden')].slice(-4);
    const keep = new Set(msgs.map((m) => mirrorNodes.get(m)).filter(Boolean));
    [...box.children].forEach((c) => { if (!keep.has(c)) c.remove(); });
    msgs.forEach((m) => {
      if (mirrorNodes.has(m)) return;
      const you = m.classList.contains('you');
      const d = el('div', { className: 'msg ' + (you ? 'you' : 'eden') + (m.classList.contains('still') ? ' still' : '') });
      if (you) d.textContent = shortText(m.textContent, 240); else renderMd(d, trimMd(m.dataset.raw || m.textContent));
      mirrorNodes.set(m, d);
      box.append(d);
    });
    box.scrollTop = box.scrollHeight;
  }

  // ---------- home widgets: the cards under the greeting, saved per person
  const HOME_CATALOG = [
    { id: 'nowplaying', title: 'Now playing', icon: 'music', desc: 'Spotify controls for what is playing.' },
    { id: 'chat', title: 'Recent chat', icon: 'chat', desc: 'The last few messages and a quick message box.' },
    { id: 'approvals', title: 'Approvals', icon: 'shield', desc: 'Anything waiting for your yes or no.' },
    { id: 'alerts', title: 'Eden alerts', icon: 'bell', desc: 'Internal errors, service health and updates.' },
    { id: 'manga', title: 'Manga releases', icon: 'book', desc: 'The latest chapter for each bookmark.' },
    { id: 'todo', title: 'To-do', icon: 'check', desc: 'A checklist saved to your account.' },
    { id: 'system', title: 'System status', icon: 'server', desc: 'Eden, Spotify, voice and wake-word health.' },
    { id: 'anime-news-schedule', title: 'AnimeSchedule', icon: 'trend', desc: 'Latest episode releases from AnimeSchedule.' },
    { id: 'anime-news-livechart', title: 'LiveChart schedule', icon: 'clock', desc: 'Upcoming anime episodes from LiveChart.' },
    { id: 'anime-tracker', title: 'Anime tracker', icon: 'list', desc: 'Episode progress for what you watch.' },
  ];
  const HOME_IDS = HOME_CATALOG.map((c) => c.id);
  const HOME_DEFAULT_WIDGETS = ['nowplaying', 'chat', 'approvals', 'alerts'];
  const HOME_SIZES = ['normal', 'wide', 'tall', 'large'];
  const ANIME_NEWS_STALE_MS = 10 * 60 * 1000;
  const ANIME_TRACKER_STALE_MS = 30 * 1000;
  let homeWidgets = HOME_DEFAULT_WIDGETS.slice();
  let homeLayout = {};
  let homeEditing = false, homeCatalogQuery = '', homeDrag = null, homeResize = null;
  let homeTodos = [], homeStatusBusy = false, todoGen = 0;
  let mangaPending = null;
  let animeNews = null, animeNewsAt = 0, animeNewsBusy = false;
  let animeTracker = [], animeTrackerAt = 0, animeTrackerBusy = false, animeTrackerError = '';

  function homeWidgetsClean(list) {
    const out = [];
    for (const w of Array.isArray(list) ? list : []) if (HOME_IDS.includes(w) && !out.includes(w)) out.push(w);
    return out;
  }

  function homeAllowed(id) {
    if (!me) return false;
    if (id === 'alerts') return me.user.role === 'owner';
    if (id === 'manga') return !!me.manga_enabled && featureAllowed('manga') && ['owner', 'family'].includes(me.user.role);
    if (id === 'anime-news-schedule' || id === 'anime-news-livechart' || id === 'anime-tracker') {
      return !!me.anime_enabled && featureAllowed('anime') && ['owner', 'family'].includes(me.user.role);
    }
    return HOME_IDS.includes(id);
  }

  function homeLayoutClean(layout, ids = homeWidgets) {
    const out = {};
    for (const id of ids) {
      const size = layout && layout[id];
      if (HOME_SIZES.includes(size)) out[id] = size;
    }
    return out;
  }

  function homeCustomize(open) {
    const panel = $('home-customize-panel'); if (!panel) return;
    homeEditing = open;
    panel.hidden = !open;
    $('home-customize').setAttribute('aria-expanded', String(open));
    $('home-widgets').classList.toggle('is-editing', open);
    if (open) { paintHomeCatalog(); paintHomeLayout(); }
  }

  function paintHomeCatalog() {
    const box = $('home-catalog'); if (!box) return;
    const key = (text) => text.toLowerCase().replace(/[^a-z0-9]+/g, '');
    const q = key(homeCatalogQuery);
    const matches = HOME_CATALOG.filter((c) => homeAllowed(c.id)
      && (!q || key(c.title + ' ' + c.desc).includes(q)));
    if (!matches.length) {
      box.replaceChildren(el('p', { className: 'empty', textContent: 'No widgets match that search.' }));
      return;
    }
    box.replaceChildren(...matches.map((c) => {
      const on = homeWidgets.includes(c.id);
      const b = el('button', { type: 'button', className: 'home-cat' });
      b.setAttribute('aria-pressed', String(on));
      b.append(ico(c.icon), el('span', { className: 'hc-text' },
        el('strong', { textContent: c.title }), el('span', { textContent: c.desc })),
        el('span', { className: 'hc-add' }, ico(on ? 'check' : 'plus'), el('span', { textContent: on ? 'Remove' : 'Add' })));
      b.addEventListener('click', () => homeSetWidget(c.id, !on));
      return b;
    }));
  }

  async function homeSaveWidgets() {
    const d = await api('/home/widgets', { method: 'PUT', body: { widgets: homeWidgets, layout: homeLayout } });
    homeWidgets = homeWidgetsClean(Array.isArray(d.widgets) ? d.widgets : homeWidgets);
    homeLayout = homeLayoutClean(d.layout || {}, homeWidgets);
    paintHomeWidgets();
  }

  async function homeSetWidget(id, on) {
    if (!homeAllowed(id)) return;
    const beforeWidgets = homeWidgets.slice(), beforeLayout = { ...homeLayout };
    homeWidgets = on ? (homeWidgets.includes(id) ? homeWidgets.slice() : [...homeWidgets, id])
      : homeWidgets.filter((w) => w !== id);
    homeLayout = homeLayoutClean(homeLayout, homeWidgets);
    paintHomeWidgets();
    try {
      await homeSaveWidgets();
    } catch (err) {
      homeWidgets = beforeWidgets; homeLayout = beforeLayout; paintHomeWidgets();
      toast(err.message || 'Could not save widgets.', 'bad');
    }
  }

  async function homeMoveWidget(id, delta) {
    const at = homeWidgets.indexOf(id), to = at + delta;
    if (at < 0 || to < 0 || to >= homeWidgets.length) return;
    const beforeWidgets = homeWidgets.slice();
    [homeWidgets[at], homeWidgets[to]] = [homeWidgets[to], homeWidgets[at]];
    paintHomeWidgets();
    try {
      await homeSaveWidgets();
    } catch (err) {
      homeWidgets = beforeWidgets; paintHomeWidgets();
      toast(err.message || 'Could not reorder widgets.', 'bad');
    }
  }

  async function homeSetSize(id, size) {
    if (!homeAllowed(id) || !HOME_SIZES.includes(size)) return;
    const beforeLayout = { ...homeLayout };
    homeLayout = { ...homeLayout, [id]: size };
    paintHomeWidgets();
    try {
      await homeSaveWidgets();
    } catch (err) {
      homeLayout = beforeLayout; paintHomeWidgets();
      toast(err.message || 'Could not resize that widget.', 'bad');
    }
  }

  function homeOrder() {
    return [...$('home-widgets').querySelectorAll('[data-widget]')].map((node) => node.dataset.widget)
      .filter((id) => homeWidgets.includes(id));
  }

  function homeWidgetChrome(node) {
    let drag = node.querySelector('.home-widget-drag');
    if (!drag) {
      drag = el('button', { type: 'button', className: 'home-widget-drag', title: 'Drag to rearrange' }, ico('menu'));
      drag.setAttribute('aria-label', 'Drag to rearrange this widget');
      drag.addEventListener('pointerdown', homeDragStart);
      drag.addEventListener('pointermove', homeDragMove);
      drag.addEventListener('pointerup', homeDragEnd);
      drag.addEventListener('pointercancel', homeDragEnd);
      node.prepend(drag);
    }
    let grip = node.querySelector('.home-widget-resize');
    if (!grip) {
      grip = el('button', { type: 'button', className: 'home-widget-resize', title: 'Drag to resize' }, ico('expand'));
      grip.setAttribute('aria-label', 'Resize this widget');
      grip.addEventListener('pointerdown', homeResizeStart);
      grip.addEventListener('pointermove', homeResizeMove);
      grip.addEventListener('pointerup', homeResizeEnd);
      grip.addEventListener('pointercancel', homeResizeEnd);
      node.append(grip);
    }
  }

  function homeDragStart(e) {
    if (!homeEditing || e.button > 0) return;
    const node = e.currentTarget.closest('[data-widget]'); if (!node) return;
    homeDrag = { id: node.dataset.widget, node, pointerId: e.pointerId, moved: false, before: homeWidgets.slice() };
    try { e.currentTarget.setPointerCapture(e.pointerId); } catch (_) { /* not supported */ }
    node.classList.add('is-dragging');
    e.preventDefault();
  }

  function homeDragMove(e) {
    if (!homeDrag || homeDrag.pointerId !== e.pointerId) return;
    homeDrag.moved = true;
    const hit = document.elementFromPoint(e.clientX, e.clientY);
    const target = hit && hit.closest('#home-widgets [data-widget]');
    if (!target || target === homeDrag.node) return;
    const rect = target.getBoundingClientRect();
    const before = e.clientY < rect.top + rect.height / 2;
    target.parentNode.insertBefore(homeDrag.node, before ? target : target.nextSibling);
    e.preventDefault();
  }

  function homeDragEnd(e) {
    if (!homeDrag || homeDrag.pointerId !== e.pointerId) return;
    const drag = homeDrag;
    homeDrag = null;
    drag.node.classList.remove('is-dragging');
    try { e.currentTarget.releasePointerCapture(e.pointerId); } catch (_) { /* already released */ }
    if (e.type === 'pointercancel') { homeWidgets = drag.before; paintHomeWidgets(); return; }
    const order = homeWidgetsClean(homeOrder());
    if (!drag.moved || order.join('|') === homeWidgets.join('|')) return;
    homeWidgets = order;
    homeSaveWidgets().catch((err) => {
      homeWidgets = drag.before; paintHomeWidgets();
      toast(err.message || 'Could not reorder widgets.', 'bad');
    });
  }

  function homeResizeStart(e) {
    if (!homeEditing || e.button > 0) return;
    const node = e.currentTarget.closest('[data-widget]'); if (!node) return;
    const current = homeLayout[node.dataset.widget] || 'normal';
    homeResize = {
      id: node.dataset.widget, node, pointerId: e.pointerId, x: e.clientX, y: e.clientY, current,
      wide: current === 'wide' || current === 'large', tall: current === 'tall' || current === 'large',
      target: current, before: { ...homeLayout },
    };
    try { e.currentTarget.setPointerCapture(e.pointerId); } catch (_) { /* not supported */ }
    node.classList.add('is-resizing');
    e.preventDefault();
  }

  function homeResizeMove(e) {
    if (!homeResize || homeResize.pointerId !== e.pointerId) return;
    const dx = e.clientX - homeResize.x, dy = e.clientY - homeResize.y, threshold = 36;
    const wide = homeResize.wide ? dx > -threshold : dx > threshold;
    const tall = homeResize.tall ? dy > -threshold : dy > threshold;
    const target = wide && tall ? 'large' : wide ? 'wide' : tall ? 'tall' : 'normal';
    homeResize.target = target;
    homeResize.node.dataset.size = target;
    e.preventDefault();
  }

  async function homeResizeEnd(e) {
    if (!homeResize || homeResize.pointerId !== e.pointerId) return;
    const resize = homeResize;
    homeResize = null;
    resize.node.classList.remove('is-resizing');
    try { e.currentTarget.releasePointerCapture(e.pointerId); } catch (_) { /* already released */ }
    if (e.type === 'pointercancel' || resize.target === resize.current) {
      resize.node.dataset.size = resize.current; return;
    }
    if (resize.target === 'normal') delete homeLayout[resize.id];
    else homeLayout = { ...homeLayout, [resize.id]: resize.target };
    try {
      await homeSaveWidgets();
    } catch (err) {
      homeLayout = resize.before; paintHomeWidgets();
      toast(err.message || 'Could not resize that widget.', 'bad');
    }
  }

  function paintHomeLayout() {
    const box = $('home-layout'); if (!box) return;
    const ids = homeWidgets.filter(homeAllowed);
    if (!ids.length) {
      box.replaceChildren(el('p', { className: 'empty', textContent: 'No widgets on Home yet.' }));
      return;
    }
    box.replaceChildren(...ids.map((id, index) => {
      const cat = HOME_CATALOG.find((c) => c.id === id) || { title: id, icon: 'plus' };
      const up = el('button', { type: 'button', className: 'ghost sm home-layout-btn', textContent: '↑' });
      up.setAttribute('aria-label', `Move ${cat.title} up`); up.disabled = index === 0;
      up.addEventListener('click', () => homeMoveWidget(id, -1));
      const down = el('button', { type: 'button', className: 'ghost sm home-layout-btn', textContent: '↓' });
      down.setAttribute('aria-label', `Move ${cat.title} down`); down.disabled = index === ids.length - 1;
      down.addEventListener('click', () => homeMoveWidget(id, 1));
      const size = el('select', { className: 'home-size' });
      size.setAttribute('aria-label', `Size for ${cat.title}`);
      [['normal', 'Normal'], ['wide', 'Wide'], ['tall', 'Tall'], ['large', 'Large']].forEach(([value, label]) =>
        size.append(el('option', { value, textContent: label })));
      size.value = homeLayout[id] || 'normal';
      size.addEventListener('change', () => homeSetSize(id, size.value));
      return el('div', { className: 'home-layout-row' },
        el('span', { className: 'home-layout-name' }, ico(cat.icon), el('strong', { textContent: cat.title })),
        el('span', { className: 'home-layout-btns' }, up, down), size);
    }));
  }

  function paintHomeWidgets() {
    if (!me) return;
    const visible = homeWidgets.filter(homeAllowed);
    const box = $('home-widgets');
    document.querySelectorAll('#home-widgets [data-widget]').forEach((node) => {
      const id = node.dataset.widget, on = visible.includes(id);
      homeWidgetChrome(node);
      node.hidden = !on;
      node.style.order = '';
      node.dataset.size = on ? (homeLayout[id] || 'normal') : '';
    });
    visible.forEach((id) => {
      const node = box.querySelector(`[data-widget="${id}"]`);
      if (node) box.append(node);
    });
    paintHomeCatalog();
    paintHomeLayout();
    if (visible.includes('alerts')) paintHomeAlerts();
    if (visible.includes('manga')) paintMangaWidget();
    if (visible.includes('todo')) loadTodos();
    if (visible.includes('system')) paintStatusWidget();
    if (visible.includes('anime-news-schedule') || visible.includes('anime-news-livechart')) loadAnimeNews();
    if (visible.includes('anime-tracker')) loadAnimeTracker();
  }

  function animeNewsTime(value, schedule) {
    const date = new Date(value || '');
    if (Number.isNaN(date.getTime())) return '';
    return schedule
      ? date.toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' })
      : date.toLocaleString([], { month: 'short', day: 'numeric' });
  }

  function animeNewsRow(item, schedule) {
    const url = item && typeof item.url === 'string' && item.url.startsWith('https://') ? item.url : '';
    const row = el(url ? 'a' : 'div', { className: 'anime-news-item' });
    if (url) { row.href = url; row.target = '_blank'; row.rel = 'noopener noreferrer'; }
    row.append(el('strong', { textContent: String(item && item.title || '').slice(0, 180) }));
    const meta = [animeNewsTime(item && item.published, schedule),
      String(item && item.summary || '').slice(0, 280)].filter(Boolean).join(' · ');
    if (meta) row.append(el('span', { textContent: meta }));
    return row;
  }

  function paintAnimeNews() {
    const widgets = [
      ['anime-news-schedule', 'home-anime-schedule', 'animeschedule', false],
      ['anime-news-livechart', 'home-anime-livechart', 'livechart', true],
    ];
    for (const [widget, id, source, schedule] of widgets) {
      const box = $(id); if (!box) continue;
      if (!homeAllowed(widget)) { box.replaceChildren(); continue; }
      const data = animeNews && animeNews[source];
      if (!data) {
        box.replaceChildren(el('p', { className: 'empty', textContent: 'Loading anime releases.' }));
      } else if (data.error) {
        box.replaceChildren(el('p', { className: 'empty', textContent: String(data.error) }));
      } else if (!Array.isArray(data.items) || !data.items.length) {
        box.replaceChildren(el('p', { className: 'empty', textContent: 'Nothing to show right now.' }));
      } else {
        box.replaceChildren(...data.items.slice(0, 20).map((item) => animeNewsRow(item, schedule)));
      }
    }
  }

  async function loadAnimeNews(force = false) {
    if (!homeAllowed('anime-news-schedule') && !homeAllowed('anime-news-livechart')) return;
    if (!force && animeNews && Date.now() - animeNewsAt < ANIME_NEWS_STALE_MS) {
      paintAnimeNews(); return;
    }
    if (animeNewsBusy) return;
    animeNewsBusy = true;
    if (!animeNews) paintAnimeNews();
    try {
      animeNews = await api(force ? '/anime/news?force=1' : '/anime/news');
      animeNewsAt = Date.now();
    } catch (err) {
      const message = err.message || 'Could not load anime releases.';
      animeNews = { animeschedule: { items: [], error: message }, livechart: { items: [], error: message } };
      animeNewsAt = Date.now() - ANIME_NEWS_STALE_MS + 30000;
    } finally {
      animeNewsBusy = false;
      paintAnimeNews();
    }
  }

  function openAnimeTrack(row) {
    if (!row || typeof row.session !== 'string' || !ANIME_SLUG.test(row.session) || $('anime-tab-top').hidden) return;
    switchTab('anime');
    animeOpen({ session: row.session, title: String(row.title || '').slice(0, 200) });
  }

  function animeTrackRow(row) {
    const node = el('div', { className: 'anime-track-row' });
    const open = el('button', { type: 'button', className: 'anime-track-open' });
    open.append(el('strong', { textContent: String(row.title || row.session || 'Anime').slice(0, 200) }),
      el('span', { textContent: 'Episode ' + Number(row.number || 0) }));
    open.addEventListener('click', () => openAnimeTrack(row));
    const minus = el('button', { type: 'button', className: 'icon-btn ghost sm', textContent: '−' });
    minus.setAttribute('aria-label', `Move ${row.title || 'anime'} back one episode`);
    minus.addEventListener('click', () => animeTrackSet(row, Number(row.number || 0) - 1));
    const plus = el('button', { type: 'button', className: 'icon-btn ghost sm', textContent: '+' });
    plus.setAttribute('aria-label', `Move ${row.title || 'anime'} forward one episode`);
    plus.addEventListener('click', () => animeTrackSet(row, Number(row.number || 0) + 1));
    const remove = el('button', { type: 'button', className: 'icon-btn ghost sm' }, ico('trash'));
    remove.setAttribute('aria-label', `Stop tracking ${row.title || 'anime'}`);
    remove.addEventListener('click', () => animeTrackRemove(row));
    node.append(open, el('span', { className: 'anime-track-btns' }, minus, plus, remove));
    return node;
  }

  function paintAnimeTracker() {
    const box = $('home-anime-tracker'); if (!box) return;
    if (!homeAllowed('anime-tracker')) { box.replaceChildren(); return; }
    if (animeTrackerError && !animeTracker.length) {
      box.replaceChildren(el('p', { className: 'empty', textContent: animeTrackerError }));
    } else if (!animeTracker.length) {
      box.replaceChildren(el('p', { className: 'empty', textContent: 'Nothing tracked yet. Play an episode or adjust one here.' }));
    } else {
      box.replaceChildren(...animeTracker.map(animeTrackRow));
    }
  }

  async function loadAnimeTracker(force = false) {
    if (!homeAllowed('anime-tracker')) return;
    if (!force && animeTrackerAt && Date.now() - animeTrackerAt < ANIME_TRACKER_STALE_MS) {
      paintAnimeTracker(); return;
    }
    if (animeTrackerBusy) return;
    animeTrackerBusy = true;
    if (!animeTrackerAt) paintAnimeTracker();
    try {
      const data = await api('/anime/tracker');
      animeTracker = Array.isArray(data.tracked) ? data.tracked.filter((row) =>
        row && typeof row.session === 'string' && /^(?:kaa|aw)-/.test(row.session)) : [];
      animeTrackerError = '';
      animeTrackerAt = Date.now();
    } catch (err) {
      animeTrackerError = err.message || 'Could not load your anime tracker.';
    } finally {
      animeTrackerBusy = false;
      paintAnimeTracker();
    }
  }

  async function animeTrackSet(row, number) {
    const before = animeTracker.map((item) => ({ ...item }));
    const value = Math.max(0, Math.min(9999, Math.trunc(Number(number) || 0)));
    animeTracker = animeTracker.map((item) => item.session === row.session
      ? { ...item, number: value, episode_session: '' } : item);
    animeTrackerAt = Date.now();
    paintAnimeTracker();
    try {
      await api('/anime/tracker', { method: 'POST', body: { session: row.session, title: row.title, number: value } });
    } catch (err) {
      animeTracker = before; paintAnimeTracker();
      toast(err.message || 'Could not update that show.', 'bad');
    }
  }

  async function animeTrackRemove(row) {
    const before = animeTracker.map((item) => ({ ...item }));
    animeTracker = animeTracker.filter((item) => item.session !== row.session);
    animeTrackerAt = Date.now();
    paintAnimeTracker();
    try {
      await api('/anime/tracker', { method: 'POST', body: { session: row.session, remove: true } });
    } catch (err) {
      animeTracker = before; paintAnimeTracker();
      toast(err.message || 'Could not stop tracking that show.', 'bad');
    }
  }

  function timeAgo(ts) {
    const when = Number(ts) || 0;
    if (!when) return '';
    const secs = Math.max(0, Math.round(Date.now() / 1000 - when));
    if (secs < 60) return 'just now';
    const mins = Math.floor(secs / 60);
    if (mins < 60) return mins + ' min ago';
    const hours = Math.floor(mins / 60);
    if (hours < 24) return hours + (hours === 1 ? ' hour ago' : ' hours ago');
    const days = Math.floor(hours / 24);
    if (days < 7) return days + (days === 1 ? ' day ago' : ' days ago');
    const weeks = Math.floor(days / 7);
    if (weeks < 5) return weeks + (weeks === 1 ? ' week ago' : ' weeks ago');
    const months = Math.floor(days / 30);
    if (months < 12) return months + (months === 1 ? ' month ago' : ' months ago');
    const years = Math.max(1, Math.floor(days / 365));
    return years + (years === 1 ? ' year ago' : ' years ago');
  }

  function mangaWidgetRow(b) {
    const row = el('button', { type: 'button', className: 'home-manga-item' });
    const cover = el('div', { className: 'hm-cover' });
    if (typeof b.cover === 'string' && b.cover.startsWith('/api/manga/image?u=')) {
      cover.append(el('img', { src: b.cover, alt: '', loading: 'lazy' }));
    } else cover.append(ico('book'));
    const text = el('div', { className: 'hm-text' },
      el('strong', { textContent: String(b.title || b.slug || 'Manga').slice(0, 200) }));
    const latest = b.latest_title || b.latest_chapter || '';
    text.append(el('span', { className: b.new ? 'new' : '', textContent: latest
      ? (b.new ? 'New: ' : 'Latest: ') + String(latest).slice(0, 120) : 'No chapters yet' }));
    const ago = timeAgo(b.latest_at);
    if (ago) text.append(el('span', { className: 'hm-time', textContent: ago }));
    row.append(cover, text);
    row.addEventListener('click', () => openMangaFromHome(b.slug));
    return row;
  }

  function paintMangaWidget() {
    const box = $('home-manga'); if (!box) return;
    if (!homeAllowed('manga')) { box.replaceChildren(); return; }
    if (!mangaBookmarks.length) {
      box.replaceChildren(el('p', { className: 'empty', textContent: 'No bookmarks yet. Open Manga to add one or import from mgeko.' }));
      return;
    }
    box.replaceChildren(...mangaBookmarks.slice(0, 15).map(mangaWidgetRow));
  }

  function openMangaFromHome(slug) {
    if ($('manga-tab-top').hidden || !MANGA_SLUG.test(slug || '')) return;
    mangaPending = { slug };
    switchTab('manga', true);
  }

  function openMangaBookmarksFromHome() {
    if ($('manga-tab-top').hidden) return;
    mangaPending = { view: 'bookmarks' };
    switchTab('manga', true);
  }

  async function loadTodos() {
    if (!homeAllowed('todo')) return;
    const gen = ++todoGen;
    try {
      const d = await api('/todos');
      if (gen !== todoGen) return;
      homeTodos = Array.isArray(d.todos) ? d.todos : [];
      paintTodos();
    } catch (err) {
      if (gen === todoGen) $('home-todos').replaceChildren(el('p', { className: 'empty', textContent: err.message || 'Could not load reminders.' }));
    }
  }

  function paintTodos() {
    const box = $('home-todos'); if (!box) return;
    const done = homeTodos.filter((t) => t.done).length;
    $('home-todo-count').textContent = homeTodos.length ? `${done}/${homeTodos.length} done` : '';
    if (!homeTodos.length) {
      box.replaceChildren(el('p', { className: 'empty', textContent: 'Nothing yet. Add a reminder above.' }));
      return;
    }
    box.replaceChildren(...homeTodos.map((t) => {
      const row = el('div', { className: 'todo-row' + (t.done ? ' done' : '') });
      const check = el('button', { type: 'button', className: 'icon-btn ghost sm' }, ico(t.done ? 'check' : 'circle'));
      check.setAttribute('aria-label', t.done ? 'Mark not done' : 'Mark done');
      check.addEventListener('click', () => toggleTodo(t));
      const del = el('button', { type: 'button', className: 'icon-btn ghost sm' }, ico('trash'));
      del.setAttribute('aria-label', 'Delete reminder');
      del.addEventListener('click', () => removeTodo(t));
      row.append(check, el('span', { className: 'todo-text', textContent: String(t.text || '').slice(0, 200) }), del);
      return row;
    }));
  }

  async function addTodo(e) {
    e.preventDefault();
    const input = $('home-todo-input');
    const text = input.value.trim(); if (!text || !homeAllowed('todo')) return;
    input.value = '';
    const temp = { id: 0, text: text.slice(0, 200), done: 0 };
    homeTodos = [temp, ...homeTodos]; paintTodos();
    try {
      const d = await api('/todos', { method: 'POST', body: { text } });
      homeTodos = homeTodos.map((t) => t === temp ? d.todo : t);
      paintTodos();
    } catch (err) {
      homeTodos = homeTodos.filter((t) => t !== temp); paintTodos();
      input.value = text; toast(err.message || 'Could not add reminder.', 'bad');
    }
  }

  async function toggleTodo(todo) {
    const done = !todo.done;
    todo.done = done ? 1 : 0; paintTodos();
    try { await api('/todos/' + todo.id, { method: 'POST', body: { done } }); }
    catch (err) {
      todo.done = done ? 0 : 1; paintTodos();
      toast(err.message || 'Could not update reminder.', 'bad');
    }
  }

  async function removeTodo(todo) {
    const before = homeTodos;
    homeTodos = homeTodos.filter((t) => t !== todo); paintTodos();
    try { await api('/todos/' + todo.id, { method: 'DELETE' }); }
    catch (err) {
      homeTodos = before; paintTodos();
      toast(err.message || 'Could not delete reminder.', 'bad');
    }
  }

  function statusPill(label, state, text) {
    return el('div', { className: 'status-pill' + (state === true ? ' ok' : state === false ? ' bad' : '') },
      el('i'), el('span', { textContent: label }),
      el('span', { className: 'muted small', textContent: text }));
  }

  async function paintStatusWidget() {
    const box = $('home-status'); if (!box || !me) return;
    if (homeStatusBusy) return;
    homeStatusBusy = true;
    const sp = me.spotify || {};
    const rows = () => [
      statusPill('Spotify', sp.connected ? true : null, sp.connected ? 'Connected' : sp.configured ? 'Not connected' : 'Not set up'),
      statusPill('Voice', me.voice ? true : null, me.voice ? 'Ready' : 'Off'),
      statusPill('Wake word', me.wake_available ? true : null, me.wake_available ? 'Available' : 'Off'),
      statusPill('Anime', me.anime_enabled ? true : null, me.anime_enabled ? 'On' : 'Off'),
      statusPill('Manga', homeAllowed('manga') ? true : null, homeAllowed('manga') ? 'On' : 'Off'),
    ];
    box.replaceChildren(statusPill('Eden API', null, 'Checking...'), ...rows());
    try {
      const d = await api('/health');
      const ok = !!d.ok;
      box.replaceChildren(statusPill('Eden API', ok, ok ? 'Healthy' : 'No response'), ...rows());
    } catch (_) {
      box.replaceChildren(statusPill('Eden API', false, 'No response'), ...rows());
    } finally { homeStatusBusy = false; }
  }

  // ---------- sending a message (chat tab, Home quick box, command search, suggestion chips)
  async function sendChat(text, files = []) {
    text = String(text || '').trim(); if (!text) return;
    const userMsg = addMsg('you', text);
    if (files.length) {
      const previews = buildFilePreviews(files);
      if (previews) userMsg.append(previews);
      if (files.some((f) => f.text == null && !f.data)) addMsg('note', 'Eden reads text files and looks at pictures. Other formats are sent by name only.');
    }
    const wait = addMsg('note', 'Eden is thinking...'); wait.classList.add('thinking');
    chatBusy += 1; setOrb('thinking');
    try {
      const d = await api('/chat', { method: 'POST', body: files.length ? { message: text, attachments: files } : { message: text } });
      wait.remove(); addMsg('eden', d.reply);
      if (d.images && d.images.length) addGallery(d.images);
      if (d.provider === 'local') addMsg('note', 'Answered offline with a built-in command.');
      if (d.detail) addMsg('note', 'Why the AI did not answer: ' + d.detail);
      if (d.approvals.length) { addMsg('note', 'Approval needed. Open the Notifications tab.'); refreshApprovals(); }
      if (d.anime) animeFromEden(d.anime);
      if (/spotify|play|song|music|track|pause|skip/i.test(text)) queuePoll(1500);
    } catch (err) { wait.remove(); addMsg('note', err.message); }
    chatBusy = Math.max(0, chatBusy - 1); if (!chatBusy) settleOrb();
  }
  $('home-form').addEventListener('submit', (e) => {
    e.preventDefault(); const v = $('home-input').value; $('home-input').value = ''; sendChat(v);
  });

  // ---------- notifications on Home and the bell
  function paintApprovalsHome(list) {
    $('home-approvals-count').textContent = list.length ? `${list.length} waiting` : 'All clear';
    const box = $('home-approvals'); box.replaceChildren();
    if (!list.length) { box.append(el('p', { className: 'empty', textContent: 'Nothing is waiting for you. When Eden wants to do something risky, it will ask here first.' })); return; }
    list.slice(0, 3).forEach((a) => {
      const deny = el('button', { type: 'button', className: 'ghost danger sm', textContent: 'Deny' });
      deny.addEventListener('click', async () => {
        try { await api(`/approvals/${a.id}/deny`, { method: 'POST' }); toast('Denied.'); } catch (err) { toast(err.message, 'bad'); }
        refreshApprovals();
      });
      const review = el('button', { type: 'button', className: 'sm', textContent: 'Review' }); review.dataset.go = 'notifications';
      box.append(el('div', { className: 'ap-item' },
        el('div', { className: 'ap-main' }, el('strong', { textContent: a.tool }),
          el('span', { className: 'muted small', textContent: `for ${a.requester}, expires in ${a.expires_in}s` })),
        el('div', { className: 'row tight' }, deny, review)));
    });
    if (list.length > 3) box.append(el('p', { className: 'muted small', textContent: `and ${list.length - 3} more in Approvals` }));
  }

  // ---------- Eden's own alerts: internal errors, service health, updates
  async function setAlertState(id, action, hours = 4) {
    try {
      const d = await api(`/alerts/${encodeURIComponent(id)}/state`, { method: 'POST', body: { action, hours } });
      applyAlerts(d); refreshNotifications();
      toast(action === 'ignore' ? 'Alert ignored until it clears.' : `Reminder set for ${hours}h.`);
    } catch (err) { toast(err.message, 'bad'); }
  }

  async function queueRepair(item, button) {
    button.disabled = true;
    try {
      const d = await api('/repair', { method: 'POST', body: { alert_id: item.id } });
      toast(d.message || 'Repair queued on the host.');
      button.textContent = 'Queued';
    } catch (err) { button.disabled = false; toast(err.message, 'bad'); }
  }

  function alertActions(item) {
    const wrap = el('div', { className: 'alert-actions' });
    const add = (label, title, run) => {
      const b = el('button', { type: 'button', className: 'ghost sm', textContent: label, title });
      b.addEventListener('click', async () => {
        b.disabled = true;
        try { await run(b); } finally { if (b.isConnected) b.disabled = false; }
      });
      wrap.append(b);
    };
    if (item.kind === 'error') add('Queue fix', 'Send a sanitized alert/log bundle to the host repair pipeline.', (b) => queueRepair(item, b));
    add('Ignore', 'Hide this alert until the problem clears.', () => setAlertState(item.id, 'ignore'));
    add('Remind 1h', 'Hide this alert for one hour.', () => setAlertState(item.id, 'snooze', 1));
    add('Remind 4h', 'Hide this alert for four hours.', () => setAlertState(item.id, 'snooze', 4));
    return wrap;
  }

  function alertRow(item) {
    const row = el('div', { className: 'alert-row ' + (item.severity === 'alert' ? 'bad' : 'warn') });
    const copy = el('div', { className: 'alert-copy' },
      el('strong', { textContent: String(item.title || 'Alert').slice(0, 160) }),
      el('span', { className: 'muted small', textContent: String(item.detail || '').slice(0, 260) }));
    if (item.where) copy.append(el('code', { textContent: String(item.where).slice(0, 160) }));
    const actions = alertActions(item);
    if (typeof item.url === 'string' && item.url.startsWith('https://github.com/')) {
      actions.append(el('a', { className: 'ghost sm', textContent: 'Release', href: item.url, target: '_blank', rel: 'noopener noreferrer' }));
    }
    row.append(el('span', { className: 'alert-dot' }), copy, actions);
    return row;
  }

  function paintAlertList(box, emptyText, limit = 5) {
    if (!box) return;
    box.replaceChildren();
    if (!alertItems.length) {
      box.append(el('p', { className: 'empty', textContent: emptyText }));
      return;
    }
    alertItems.slice(0, limit).forEach((item) => box.append(alertRow(item)));
    if (alertItems.length > limit) box.append(el('p', { className: 'muted small', textContent: `and ${alertItems.length - limit} more in System` }));
  }

  function paintHomeAlerts() {
    const count = $('home-alerts-count');
    if (count) count.textContent = alertLevel === 'alert' ? 'Needs attention' : alertLevel === 'warn' ? 'Worth a look' : 'All clear';
    paintAlertList($('home-alerts'), 'No internal errors or service problems.', 5);
  }

  function paintApprovalsAlerts() {
    const wrap = $('approval-alerts-wrap');
    if (!wrap) return;
    const show = !!me && me.user.role === 'owner' && alertItems.length > 0;
    wrap.hidden = !show;
    if (!show) { $('approval-alerts').replaceChildren(); return; }
    $('approval-alerts-count').textContent = `${alertItems.length} active`;
    paintAlertList($('approval-alerts'), 'No internal errors or service problems.', 10);
  }

  function applyAlerts(d) {
    alertLevel = d.level === 'alert' || d.level === 'warn' ? d.level : 'ok';
    alertItems = Array.isArray(d.items) ? d.items : [];
    const ids = new Set(alertItems.map((i) => i.id));
    if (alertReady) {
      const fresh = alertItems.filter((i) => i.severity === 'alert' && !alertSeen.has(i.id));
      if (fresh.length) toast('Eden needs attention: ' + (fresh[0].title || 'internal problem'), 'bad');
    }
    alertSeen = ids; alertReady = true;
    paintHomeAlerts();
    paintApprovalsAlerts();
    applyAlertOrb();
  }

  async function refreshAlerts() {
    if (!me || me.user.role !== 'owner') return;
    let d;
    try { d = await api('/alerts'); }
    catch (err) {
      if (err && err.status === 401) { stopApprovalPolling(); closeNotifications(); show(false); }
      return;
    }
    applyAlerts(d);
  }

  // ---------- the bell: notifications, new manga chapters and open reminders in one place
  function paintNotifications(d) {
    notifData = { items: Array.isArray(d.items) ? d.items : [], count: Number(d.count) || 0 };
    const count = notifData.count;
    $('bell-dot').hidden = !count;
    $('bell').setAttribute('aria-label', count ? `Notifications (${count})` : 'Notifications');
    $('bell').dataset.tip = count ? `${count} notification${count === 1 ? '' : 's'}` : 'No new notifications';
    $('notif-status').textContent = count
      ? `${count} notification${count === 1 ? '' : 's'} waiting for you.`
      : 'You are all caught up.';
    const box = $('notif-list');
    if (!notifData.items.length) {
      box.replaceChildren(el('p', { className: 'empty', textContent: 'Nothing needs your attention right now.' }));
      return;
    }
    box.replaceChildren(...notifData.items.map((item) => {
      const row = el('div', { className: 'notif-row' });
      const mark = el('span', { className: 'notif-mark' });
      let action = null;
      if (item.kind === 'approval') {
        mark.append(icon('shield'));
        action = el('button', { type: 'button', className: 'ghost sm', textContent: 'Review' });
        action.addEventListener('click', () => { closeNotifications(); switchTab('notifications', true); });
      } else if (item.kind === 'alert' || item.kind === 'update') {
        mark.append(icon('server'));
        action = el('button', { type: 'button', className: 'ghost sm', textContent: 'Open' });
        action.addEventListener('click', () => { closeNotifications(); switchTab('owner', true); });
      } else if (item.kind === 'manga') {
        mark.append(icon('book'));
        action = el('button', { type: 'button', className: 'ghost sm', textContent: 'Open' });
        action.addEventListener('click', () => { closeNotifications(); openMangaFromHome(item.slug); });
      } else {
        mark.append(icon('check'));
        action = el('button', { type: 'button', className: 'ghost sm', textContent: 'Done' });
        action.addEventListener('click', async () => {
          try {
            await api('/todos/' + item.id, { method: 'POST', body: { done: true } });
            toast('Reminder completed.'); loadTodos(); refreshNotifications();
          } catch (err) { toast(err.message || 'Could not update reminder.', 'bad'); }
        });
      }
      row.append(mark, el('div', { className: 'notif-copy' },
        el('strong', { textContent: String(item.title || 'Notification').slice(0, 200) }),
        el('span', { className: 'muted small', textContent: String(item.detail || '').slice(0, 240) })), action);
      return row;
    }));
  }

  async function refreshNotifications() {
    try { paintNotifications(await api('/notifications')); }
    catch (err) {
      if (err && err.status === 401) { stopApprovalPolling(); closeNotifications(); show(false); }
    }
  }

  function openNotifications() {
    $('notif-panel').hidden = false;
    $('bell').setAttribute('aria-expanded', 'true');
    refreshNotifications();
  }

  function closeNotifications() {
    $('notif-panel').hidden = true;
    $('bell').setAttribute('aria-expanded', 'false');
  }

  $('bell').addEventListener('click', (e) => {
    e.stopPropagation();
    if ($('notif-panel').hidden) openNotifications(); else closeNotifications();
  });
  $('notif-close').addEventListener('click', closeNotifications);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('notif-panel').hidden) { e.preventDefault(); closeNotifications(); }
  });

  // ---------- Spotify: live player, controls, recent and search
  // The panel is the speaker: Spotify's Web Playback SDK turns this tab into a Spotify Connect device called "Eden".
  // No desktop or phone app is needed, and the account password never touches Eden.
  const HOUSEHOLD = ['owner', 'family'];
  const ART_RE = /^(?:[0-9a-f]{40}|m(?:60|300|640):(?:[0-9a-f]{40}){1,16})$/;
  const sp = { allowed: false, connected: false, sdkAllowed: false, error: '', playing: null, isPlaying: false, progress: 0, at: 0,
    volume: null, repeat: 'off', repeatHold: 0, volumeHold: 0, device: null, timer: null, tick: null, artTimer: null, busy: false, seeking: false, seekTo: 0, nearEnd: false,
    searchTimer: null, pending: null };
  // Playlist covers from Spotify's other image servers: "c:<host>:<path>". The server checks the host against its list.
  const CDN_ART_RE = /^c:[a-z0-9-]+\.(?:spotifycdn\.com|scdn\.co):[A-Za-z0-9_-][A-Za-z0-9._-]*(?:\/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$/;
  const SP_ART_REFRESH_MS = 15 * 60 * 1000;   // playlist art is background-refreshed every 15 minutes while Spotify is connected
  let spArtStamp = Date.now();   // bumped by the background refresh so browser-cached covers are refetched
  const artUrl = (id) => (typeof id === 'string' && (ART_RE.test(id) || CDN_ART_RE.test(id))
    ? '/api/spotify/art/' + id + '?v=' + spArtStamp : '');
  const fmt = (ms) => { const s = Math.max(0, Math.floor((Number(ms) || 0) / 1000)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };

  // The SDK only loads when a household member has connected Spotify with the streaming permission.
  let spPlayer = null, spDevice = '', spSdkLoading = false;
  window.onSpotifyWebPlaybackSDKReady = () => { spSdkLoading = false; openPanelPlayer(); };
  function startPanelPlayer() {
    if (!sp.allowed || !sp.sdkAllowed || spPlayer || spSdkLoading) return;
    if (window.Spotify) { openPanelPlayer(); return; }
    spSdkLoading = true;
    const s = document.createElement('script');
    s.src = 'https://sdk.scdn.co/spotify-player.js'; s.async = true;
    s.addEventListener('error', () => { spSdkLoading = false; sp.error = 'Could not load the Spotify player.'; paintPlayer(); });
    document.head.append(s);
  }
  function openPanelPlayer() {
    if (!window.Spotify || spPlayer || !sp.allowed || !sp.sdkAllowed) return;
    const player = new Spotify.Player({
      name: 'Eden',
      volume: 0.8,
      getOAuthToken: async (done) => {
        try {
          const d = await api('/spotify/sdk-token');
          if (d.error || !d.access_token) { sp.error = d.error || 'Spotify sign-in expired. Reconnect in Settings.'; paintPlayer(); return; }
          done(d.access_token);
        } catch (err) { sp.error = err.message; paintPlayer(); }
      },
    });
    spPlayer = player;
    player.addListener('ready', ({ device_id }) => {
      spDevice = device_id; sp.error = ''; sp.connected = true; paintPlayer();
      api('/spotify/device', { method: 'POST', body: { device_id } }).catch(() => {});
      queuePoll(300);
    });
    player.addListener('not_ready', () => { spDevice = ''; });
    player.addListener('player_state_changed', (state) => {
      if (!state) return;
      sp.connected = true; sp.error = ''; sp.isPlaying = !state.paused;
      sp.progress = state.position || 0; sp.at = Date.now(); sp.device = 'Eden';
      if (Date.now() > sp.repeatHold && typeof state.repeat_mode === 'number') sp.repeat = ['off', 'context', 'track'][state.repeat_mode] || 'off';
      paintPlayer(); queuePoll(1200);
    });
    player.addListener('account_error', () => {
      sp.error = 'Spotify Premium is required to play music in the panel.'; paintPlayer(); toast(sp.error, 'bad');
    });
    player.addListener('authentication_error', () => {
      sp.error = 'Spotify sign-in expired. Reconnect in Settings.'; paintPlayer();
    });
    player.addListener('initialization_error', ({ message }) => {
      sp.error = 'This browser cannot play Spotify here: ' + (message || 'audio is unavailable'); paintPlayer();
    });
    player.connect().then((ok) => {
      if (!ok) { sp.error = 'The panel could not start Spotify playback.'; paintPlayer(); }
    }).catch(() => { sp.error = 'The panel could not start Spotify playback.'; paintPlayer(); });
  }
  // Browsers only allow sound after a click or tap, so a real gesture activates the player first.
  async function activatePanelPlayer() {
    startPanelPlayer();
    if (spPlayer) { try { await spPlayer.activateElement(); } catch (_) { /* not ready yet */ } }
  }
  async function waitForPanelDevice(timeout = 4000) {
    const until = Date.now() + timeout;
    while (!spDevice && Date.now() < until) await new Promise((done) => setTimeout(done, 200));
    return !!spDevice;
  }
  function resetPanelPlayer() {
    if (spPlayer) { try { spPlayer.disconnect(); } catch (_) { /* already gone */ } }
    spPlayer = null; spDevice = '';
  }

  function startPlayer() {
    stopSpotify();
    sp.allowed = !!me && HOUSEHOLD.includes(me.user.role);
    paintPlayer();
    if (!sp.allowed) return;
    if (sp.sdkAllowed) startPanelPlayer();
    pollPlayer();
    sp.timer = setInterval(() => { if (!document.hidden) pollPlayer(); }, 5000);
    sp.tick = setInterval(tickProgress, 500);
    sp.artTimer = setInterval(refreshPlaylistArt, SP_ART_REFRESH_MS);
  }
  function stopSpotify() {
    clearInterval(sp.timer); clearInterval(sp.tick); clearInterval(sp.artTimer);
    sp.timer = sp.tick = sp.artTimer = null;
    resetPanelPlayer();
    rpcSend('music', null);
  }
  // A poll requested after a play/seek/control must not vanish just because another poll is in flight.
  function queuePoll(delay = 0) {
    setTimeout(() => { if (sp.busy) queuePoll(250); else pollPlayer(); }, delay);
  }
  // Spotify's player endpoint can briefly report the previous song right after a play request. Ignore that one reply
  // so a stale poll cannot put the old song (and old video) back on screen.
  function stalePlayerReply(d) {
    if (!sp.pending) return false;
    if (Date.now() - sp.pending.at > 12000) { sp.pending = null; return false; }
    if (!d.playing) return true;
    if (sp.pending.uri && d.playing.uri === sp.pending.uri) return false;   // the requested song is already confirmed
    return d.playing.uri === sp.pending.oldUri;
  }
  async function pollPlayer() {
    if (sp.busy || !sp.allowed) return;
    sp.busy = true;
    try {
      const d = await api('/spotify/player');
      sp.connected = !!d.connected; sp.error = d.error || '';
      if (d.connected && !d.error) {
        if (!stalePlayerReply(d)) {
          sp.playing = d.playing || null; sp.isPlaying = !!d.is_playing; sp.progress = d.progress_ms || 0; sp.at = Date.now();
          sp.pending = null;
        }
        // Only update volume from server if user isn't actively dragging the slider
        if (typeof d.volume === 'number' && Date.now() > sp.volumeHold) sp.volume = d.volume;
        // Only update repeat from server if repeatHold has expired (user hasn't clicked recently)
        if (Date.now() > sp.repeatHold && ['off', 'context', 'track'].includes(d.repeat)) sp.repeat = d.repeat;
        sp.device = d.device || null;
      } else { sp.playing = null; sp.isPlaying = false; }
    } catch (err) {
      if (err && err.status === 401) { stopSpotify(); show(false); return; }
      sp.error = err.message;
    } finally { sp.busy = false; }
    paintPlayer();
  }
  function nowMs() { return spotifyMsAt(Date.now()); }
  function tickProgress() {
    if (!sp.playing) return;
    paintProgress();
    syncVideo();
    if (sp.isPlaying && sp.playing.duration_ms && nowMs() >= sp.playing.duration_ms - 300 && !sp.nearEnd) {
      sp.nearEnd = true; setTimeout(() => { sp.nearEnd = false; queuePoll(); }, 1200);
    }
  }
  function playerState() {
    if (!sp.allowed || !sp.connected) return 'off';
    if (!sp.playing) return 'idle';
    return sp.isPlaying ? 'playing' : 'paused';
  }
  function rpcMusic() {
    if (!sp.playing) { rpcSend('music', null); return; }
    const artist = String(sp.playing.artist || '');
    const album = String(sp.playing.album || '');
    rpcSend('music', {
      title: String(sp.playing.title || 'Music'),
      detail: [artist, album].filter(Boolean).join(' — '),
      playing: !!sp.isPlaying,
    });
  }
  function paintPlayer() {
    const state = playerState(), t = sp.playing;
    const title = t ? t.title : state === 'off' ? (sp.allowed ? 'Spotify is not connected' : 'Spotify is for the owner and family') : 'Nothing playing';
    const idleMsg = sp.connected && !sp.sdkAllowed && !sp.error
      ? 'Press Reconnect in the Spotify tab so this panel can play music (Premium).'
      : 'Press play, or ask Eden to play something.';
    const msg = state === 'off' ? (sp.error || (sp.allowed ? 'Connect Spotify in the Spotify tab.' : ''))
      : state === 'idle' ? (sp.error || idleMsg) : '';
    document.querySelectorAll('[data-player]').forEach((root) => {
      root.dataset.state = state;
      const each = (name, fn) => root.querySelectorAll('[data-f="' + name + '"]').forEach(fn);
      each('title', (n) => { n.textContent = title; });
      if (root.hasAttribute('data-backdrop')) { const bg = t ? artUrl(t.art) : ''; root.style.setProperty('--art', bg ? `url("${bg}")` : 'none'); }
      each('status', (n) => { n.textContent = { playing: 'Now playing', paused: 'Paused', idle: 'Ready to play', off: 'Not connected' }[state]; });
      each('toggle-text', (n) => { n.textContent = state === 'playing' ? 'Pause' : state === 'paused' ? 'Resume' : 'Listen now'; });
      each('artist', (n) => { n.textContent = t ? t.artist : ''; });
      each('album', (n) => { n.textContent = t ? t.album : ''; });
      each('device', (n) => { n.textContent = sp.device && state !== 'off' ? `Playing on ${sp.device}.` : ''; });
      each('msg', (n) => { n.textContent = msg; });
      each('art', (img) => {
        const u = t ? artUrl(t.art) : '';
        if ((img.getAttribute('src') || '') !== u) { if (u) img.src = u; else img.removeAttribute('src'); }
        img.hidden = !u;
      });
      each('toggle', (b) => { setIcon(b, sp.isPlaying ? 'pause' : 'play', sp.isPlaying ? 'Pause' : 'Play'); b.disabled = state === 'off'; });
      root.querySelectorAll('[data-sp="prev"], [data-sp="next"]').forEach((b) => { b.disabled = state === 'off'; });
      root.querySelectorAll('[data-sp="repeat"]').forEach((b) => {
        const label = { off: 'Repeat: off', context: 'Repeat: playlist', track: 'Repeat: this song' }[sp.repeat] || 'Repeat: off';
        b.dataset.repeat = sp.repeat; b.disabled = state === 'off'; b.setAttribute('aria-pressed', String(sp.repeat !== 'off')); b.setAttribute('aria-label', label); b.title = label;
      });
      each('vol', (v) => {
        v.disabled = state === 'off';
        // Don't overwrite volume slider while user is interacting or during volumeHold cooldown
        if (sp.volume != null && document.activeElement !== v && Date.now() > sp.volumeHold) { v.value = sp.volume; v.style.setProperty('--p', sp.volume + '%'); }
      });
    });
    $('sp-live').dataset.state = state;
    $('sp-live-text').textContent = state === 'off' ? 'Not connected' : sp.device ? sp.device : state === 'playing' ? 'Playing' : state === 'paused' ? 'Paused' : 'Nothing playing';
    $('mini').hidden = state === 'off';
    document.title = state === 'playing' && t ? `${t.title} - Eden` : 'Eden';
    paintProgress();
    syncVideo();
    rpcMusic();
  }
  function paintProgress() {
    const t = sp.playing, dur = t ? t.duration_ms : 0, pos = sp.seeking ? sp.seekTo : nowMs();
    document.querySelectorAll('[data-player]').forEach((root) => {
      root.querySelectorAll('[data-f="now"]').forEach((n) => { n.textContent = fmt(pos); });
      root.querySelectorAll('[data-f="total"]').forEach((n) => { n.textContent = fmt(dur); });
      root.querySelectorAll('[data-f="bar"]').forEach((b) => {
        b.disabled = !t || !dur;
        if (!sp.seeking) { const v = dur ? Math.round(pos / dur * 1000) : 0; b.value = v; b.style.setProperty('--p', (v / 10) + '%'); }
      });
    });
  }
  async function spControl(action, percent, state) {
    activatePanelPlayer();
    try {
      const body = state ? { action, state } : percent == null ? { action } : { action, percent };
      const d = await api('/spotify/control', { method: 'POST', body });
      if (d.error) toast(d.error, 'bad');
    } catch (err) { toast(err.message, 'bad'); }
    queuePoll(700);
  }
  function spToggle() {
    if (playerState() === 'off') { toast('Connect Spotify first.', 'bad'); return; }
    activatePanelPlayer();
    sp.progress = nowMs(); sp.at = Date.now(); sp.isPlaying = !sp.isPlaying; paintPlayer();   // optimistic; the next poll corrects it
    spControl(sp.isPlaying ? 'resume' : 'pause');
  }
  function spRepeat() {
    if (playerState() === 'off') { toast('Connect Spotify first.', 'bad'); return; }
    const next = { off: 'context', context: 'track', track: 'off' }[sp.repeat] || 'context';
    sp.repeat = next; sp.repeatHold = Date.now() + 2500; paintPlayer();   // optimistic; held so a stale poll cannot flip it back
    spControl('repeat', null, next);
  }
  document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-sp]'); if (!b) return;
    if (b.dataset.sp === 'toggle') spToggle();
    else if (b.dataset.sp === 'repeat') spRepeat();
    else spControl(b.dataset.sp === 'prev' ? 'previous' : b.dataset.sp);   // the server calls it "previous"
  });
  document.addEventListener('input', (e) => {
    const f = e.target.dataset && e.target.dataset.f;
    if (f === 'bar') {
      sp.seeking = true; sp.seekTo = (Number(e.target.value) / 1000) * (sp.playing ? sp.playing.duration_ms : 0);
      e.target.style.setProperty('--p', (Number(e.target.value) / 10) + '%'); paintProgress();
    } else if (f === 'vol') { e.target.style.setProperty('--p', e.target.value + '%'); }
  });
  document.addEventListener('change', async (e) => {
    const f = e.target.dataset && e.target.dataset.f;
    if (f === 'bar' && sp.playing) {
      const ms = Math.round((Number(e.target.value) / 1000) * sp.playing.duration_ms);
      sp.progress = ms; sp.at = Date.now(); sp.seeking = false; paintProgress();
      try { const d = await api('/spotify/seek', { method: 'POST', body: { position_ms: ms } }); if (d.error) toast(d.error, 'bad'); }
      catch (err) { toast(err.message, 'bad'); }
      queuePoll(700);
    } else if (f === 'vol') { sp.volume = Number(e.target.value); sp.volumeHold = Date.now() + 2500; spControl('volume', sp.volume); }
  });

  // ---------- full screen now playing, with the song's YouTube video behind it
  // The video is always muted: the sound is Spotify's. It follows play, pause and seek, and the player's own clock is
  // used to correct drift. The ±1s/±10s buttons keep a per-song offset; Skips records points where the video jumps
  // over extra scenes (intros, breaks) that are not in the audio. All of it is saved per song in localStorage.
  const YT_ORIGIN = 'https://www.youtube-nocookie.com';
  const YT_ID = /^[A-Za-z0-9_-]{11}$/;
  const YT_OFFSET_MAX = 10 * 60 * 1000;
  const YT_DRIFT_MS = 800;          // correct when the real player clock is this far from Spotify
  const YT_FALLBACK_DRIFT_MS = 1500; // before the embed starts reporting its time
  const YT_CUE_MAX_S = 2 * 60 * 60; // a skip point is always inside a two-hour video
  const full = { key: '', frame: null, playing: null, pos: 0, at: 0, videoMs: null, videoAt: 0, listen: null,
    cues: [], cueShift: 0, nextKey: '', nextVideoId: '', nextFrame: null };

  function videoOffset(key) {
    const n = Number(pref.get('yt.sync.' + encodeURIComponent(key)) || 0);
    return Number.isFinite(n) ? Math.max(-YT_OFFSET_MAX, Math.min(YT_OFFSET_MAX, Math.round(n))) : 0;
  }
  // A skip point says: once Spotify reaches `at` seconds, the video should be at `to` seconds instead of
  // following the plain offset. The data is a small JSON list in localStorage, validated on every read.
  function cuePoints(key) {
    let raw;
    try { raw = JSON.parse(pref.get('yt.cues.' + encodeURIComponent(key)) || '[]'); } catch (_) { return []; }
    if (!Array.isArray(raw)) return [];
    const out = [];
    raw.forEach((c) => {
      if (!c || !Number.isFinite(c.at) || !Number.isFinite(c.to)) return;
      const at = Math.max(0, Math.min(YT_CUE_MAX_S, Math.round(c.at)));
      const to = Math.max(0, Math.min(YT_CUE_MAX_S, Math.round(c.to)));
      if (!out.some((x) => x.at === at)) out.push({ at, to });
    });
    return out.sort((a, b) => a.at - b.at).slice(0, 20);
  }
  function saveCues(key, cues) { pref.set('yt.cues.' + encodeURIComponent(key), JSON.stringify(cues)); }
  function cueShiftAt(posMs) {
    const offset = videoOffset(full.key);
    let shift = 0;
    for (const c of full.cues) if (posMs >= c.at * 1000) shift = c.to * 1000 - (c.at * 1000 + offset);
    return shift;   // the last point passed wins, so seeking backwards restores the earlier mapping
  }
  function spotifyMsAt(when) {
    const t = sp.playing; if (!t) return 0;
    const p = sp.progress + (sp.isPlaying ? when - sp.at : 0);
    return t.duration_ms ? Math.min(p, t.duration_ms) : p;
  }
  function targetVideoMsAt(when) {
    const pos = spotifyMsAt(when);
    return Math.max(0, pos + videoOffset(full.key) + cueShiftAt(pos));
  }
  function targetVideoMs() { return targetVideoMsAt(Date.now()); }
  function targetVideoSeconds() { return Math.floor(targetVideoMs() / 1000); }
  function paintSync() {
    const ms = videoOffset(full.key);
    $('npf-offset').textContent = ms ? `Video ${ms > 0 ? '+' : ''}${Math.round(ms / 1000)}s` : 'Video synced';
  }
  function nudgeVideo(ms) {
    if (!full.key) return;
    const next = Math.max(-YT_OFFSET_MAX, Math.min(YT_OFFSET_MAX, videoOffset(full.key) + ms));
    pref.set('yt.sync.' + encodeURIComponent(full.key), String(next));
    paintSync();
    if (full.frame) { ytCommand('seekTo', [targetVideoSeconds(), true]); markVideo(); }
  }
  function paintCues() {
    const box = $('cue-list'); box.replaceChildren();
    if (!full.cues.length) { box.append(el('p', { className: 'muted small', textContent: 'No skips for this song yet.' })); return; }
    full.cues.forEach((c, i) => {
      const remove = el('button', { type: 'button', className: 'ghost sm',
        'aria-label': `Remove skip at ${fmt(c.at * 1000)}` }, 'Remove');
      remove.addEventListener('click', () => {
        full.cues.splice(i, 1); saveCues(full.key, full.cues); paintCues(); if (full.frame) syncVideo();
      });
      box.append(el('span', { className: 'npf-cue-item' }, el('span', { textContent: `${fmt(c.at * 1000)} → ${fmt(c.to * 1000)}` }), remove));
    });
  }
  function addCue() {
    if (!full.key) return;
    const a = Number($('cue-at').value), t = Number($('cue-to').value);
    if (!Number.isFinite(a) || !Number.isFinite(t) || a < 0 || t < 0 || a > YT_CUE_MAX_S || t > YT_CUE_MAX_S) {
      toast(`Skip times must be between 0 and ${fmt(YT_CUE_MAX_S * 1000)}.`, 'bad'); return;
    }
    const at = Math.round(a), to = Math.round(t);
    full.cues = [...full.cues.filter((c) => c.at !== at), { at, to }].sort((x, y) => x.at - y.at).slice(0, 20);
    saveCues(full.key, full.cues);
    paintCues();
    if (full.frame) syncVideo();   // jump now if the song is already past this point
  }

  function openFull() {
    const box = $('npfull'); if (!box.hidden && !box.classList.contains('is-leaving')) return;
    showAnimated(box); paintPlayer(); $('npf-back').focus();
    if (box.requestFullscreen) box.requestFullscreen().catch(() => { /* the page overlay still covers the screen */ });
  }
  function closeFull() {
    const box = $('npfull'); if (box.hidden || box.classList.contains('is-leaving')) return;
    hideAnimated(box); dropVideo(); full.key = '';
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    const expand = $('np-expand'); if (expand) expand.focus();
  }
  function dropVideo() {
    if (full.listen) { clearInterval(full.listen); full.listen = null; }
    full.frame = null; full.videoMs = null; full.cues = []; full.cueShift = 0;
    full.nextFrame = null; full.nextVideoId = ''; full.nextKey = '';
    $('npf-video').replaceChildren(); $('npf-sync').hidden = true;
    $('npf-cue-editor').hidden = true; $('npf-cues-toggle').setAttribute('aria-expanded', 'false');
  }
  function ytCommand(func, args = []) {
    if (full.frame && full.frame.contentWindow) full.frame.contentWindow.postMessage(JSON.stringify({ event: 'command', func, args }), YT_ORIGIN);
  }
  // The embed will not report its real clock until we ask it to listen. Keep asking briefly until it answers.
  function listenForVideo(f) {
    const ping = () => {
      if (full.frame === f && f.contentWindow) {
        f.contentWindow.postMessage(JSON.stringify({ event: 'listening', id: 1, channel: 'widget' }), YT_ORIGIN);
      }
    };
    ping();
    full.listen = setInterval(ping, 250);
  }
  window.addEventListener('message', (e) => {
    if (!full.frame || e.source !== full.frame.contentWindow) return;
    if (e.origin !== YT_ORIGIN && e.origin !== 'https://www.youtube.com') return;
    let d; try { d = JSON.parse(e.data); } catch (_) { return; }
    const info = d && d.event === 'infoDelivery' ? d.info : null;
    if (!info || !Number.isFinite(info.currentTime)) return;
    if (full.listen) { clearInterval(full.listen); full.listen = null; }
    full.videoMs = info.currentTime * 1000;
    full.videoAt = Date.now();   // compare the two clocks at the same instant, not at "now"
  });
  // Record where the video was last told to be, after the saved offset has been applied.
  function markVideo() {
    full.playing = sp.isPlaying; full.pos = targetVideoMs(); full.cueShift = cueShiftAt(nowMs());
    full.at = Date.now(); full.videoMs = null;
  }
  function syncVideo() {
    if ($('npfull').hidden) return;
    const t = sp.playing, key = t ? t.uri || `${t.title}|${t.artist}` : '';
    if (key !== full.key) {
      // Song changed - swap to preloaded video if available, otherwise load new
      dropVideo(); full.key = key; full.cues = cuePoints(key); full.cueShift = 0;
      if (t) {
        // Check if we have a preloaded video for this song
        if (full.nextKey === key && full.nextVideoId) {
          attachPreloadedVideo(t, key);
        } else {
          loadVideo(t, key);
        }
        // Pre-load next song in background
        preloadNextVideo(t);
      }
      return;
    }
    if (!full.frame) return;
    if (full.playing !== sp.isPlaying) { ytCommand(sp.isPlaying ? 'playVideo' : 'pauseVideo'); markVideo(); }
    const shift = cueShiftAt(nowMs());
    if (shift !== full.cueShift) { full.cueShift = shift; ytCommand('seekTo', [targetVideoSeconds(), true]); markVideo(); }
    // Prefer the player's own clock; before it reports, fall back to the time we last commanded.
    const drift = full.videoMs == null
      ? targetVideoMs() - (full.pos + (full.playing ? Date.now() - full.at : 0))
      : targetVideoMsAt(full.videoAt) - full.videoMs;
    if (Math.abs(drift) > (full.videoMs == null ? YT_FALLBACK_DRIFT_MS : YT_DRIFT_MS)) {
      ytCommand('seekTo', [targetVideoSeconds(), true]); markVideo();
    }
  }
  async function loadVideo(t, key) {
    let d;
    try { d = await api('/youtube/video?' + new URLSearchParams({ title: t.title, artist: t.artist || '' })); }
    catch (err) { d = { error: err.message }; }
    if (full.key !== key || $('npfull').hidden) return;   // the song changed or the view closed while we waited
    if (typeof d.video !== 'string' || !YT_ID.test(d.video)) {
      toast(d.error || (d.configured === false ? 'Add YOUTUBE_API_KEY to .env to see music videos here.' : 'No video found for this song.'), 'bad');
      return;
    }
    attachVideoIframe(d.video, t, key);
  }
  function attachVideoIframe(videoId, t, key) {
    const q = new URLSearchParams({ autoplay: '1', mute: '1', controls: '0', disablekb: '1', playsinline: '1', rel: '0',
      loop: '1', playlist: videoId, enablejsapi: '1', origin: location.origin, start: String(targetVideoSeconds()) });
    const f = el('iframe', { title: 'Music video', tabIndex: -1 });
    f.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-presentation');
    f.setAttribute('allow', 'autoplay; encrypted-media');
    f.setAttribute('referrerpolicy', 'strict-origin-when-cross-origin');
    f.addEventListener('load', () => {
      listenForVideo(f);
      // Reduced from 800ms to 200ms for faster sync
      setTimeout(() => {
        if (full.frame !== f) return;
        ytCommand('seekTo', [targetVideoSeconds(), true]); markVideo();
        if (!sp.isPlaying) ytCommand('pauseVideo');
      }, 200);
    });
    f.src = `${YT_ORIGIN}/embed/${videoId}?${q}`;
    full.frame = f; markVideo(); $('npf-video').replaceChildren(f);
    paintSync(); paintCues(); $('npf-sync').hidden = false;
  }
  function attachPreloadedVideo(t, key) {
    if (!full.nextFrame) { loadVideo(t, key); return; }
    // Use the preloaded iframe
    full.frame = full.nextFrame;
    full.nextFrame = null;
    full.nextVideoId = '';
    full.nextKey = '';
    markVideo(); $('npf-video').replaceChildren(full.frame);
    paintSync(); paintCues(); $('npf-sync').hidden = false;
    // Apply offset immediately since iframe is already loaded
    ytCommand('seekTo', [targetVideoSeconds(), true]); markVideo();
    if (!sp.isPlaying) ytCommand('pauseVideo');
  }
  async function preloadNextVideo(currentTrack) {
    // Get the next track from Spotify queue
    try {
      const d = await api('/spotify/queue');
      if (!d.queue || !d.queue.length) return;
      const next = d.queue[0];
      const nextKey = next.uri || `${next.title}|${next.artist}`;
      if (nextKey === full.key || full.nextKey === nextKey) return; // already loaded or same as current

      // Search for next song's video
      const res = await api('/youtube/video?' + new URLSearchParams({ title: next.title, artist: next.artist || '' }));
      if (typeof res.video === 'string' && YT_ID.test(res.video)) {
        full.nextKey = nextKey;
        full.nextVideoId = res.video;
        // Create iframe but don't attach yet
        const q = new URLSearchParams({ autoplay: '0', mute: '1', controls: '0', disablekb: '1', playsinline: '1', rel: '0',
          loop: '1', playlist: res.video, enablejsapi: '1', origin: location.origin });
        const f = el('iframe', { title: 'Music video (preload)', tabIndex: -1 });
        f.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-presentation');
        f.setAttribute('allow', 'autoplay; encrypted-media');
        f.setAttribute('referrerpolicy', 'strict-origin-when-cross-origin');
        f.src = `${YT_ORIGIN}/embed/${res.video}?${q}`;
        full.nextFrame = f;
      }
    } catch (_) { /* ignore preload errors */ }
  }
  const npExpand = $('np-expand'); if (npExpand) npExpand.addEventListener('click', openFull);
  $('npf-back').addEventListener('click', closeFull);
  document.addEventListener('fullscreenchange', () => { if (!document.fullscreenElement) closeFull(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('npfull').hidden) closeFull(); });
  document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-yt]'); if (!b) return;
    const step = { back10: -10000, back1: -1000, fwd1: 1000, fwd10: 10000 }[b.dataset.yt];
    if (step) nudgeVideo(step);
  });
  $('npf-cues-toggle').addEventListener('click', () => {
    const box = $('npf-cue-editor'); box.hidden = !box.hidden;
    $('npf-cues-toggle').setAttribute('aria-expanded', String(!box.hidden));
    if (!box.hidden) {
      $('cue-at').value = String(Math.floor(nowMs() / 1000));
      $('cue-to').value = String(targetVideoSeconds());
      paintCues();
    }
  });
  $('cue-add').addEventListener('click', addCue);

  // ---------- Spotify page: Overview, Playlists, Top tracks, Recently played
  const spView = { sec: 'discover', range: 'medium', data: {}, at: {}, playlist: null };
  const SP_STALE_MS = 60000;
  const note = (box, text) => box.replaceChildren(el('p', { className: 'empty', textContent: text }));

  async function spFetch(key, path, force = false) {
    const hit = spView.data[key];
    if (!force && hit && Date.now() - spView.at[key] < SP_STALE_MS) return hit;
    const d = await api(path);
    if (!d.error) { spView.data[key] = d; spView.at[key] = Date.now(); }
    return d;
  }
  function spSection(name) {
    spView.sec = name;
    document.querySelectorAll('#sp-sections button').forEach((b) => {
      const on = b.dataset.sec === name;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', String(on));
    });
    document.querySelectorAll('.sp-sec').forEach((s) => { s.hidden = s.dataset.sec !== name; });
    $('sp-body').querySelector('.sp-scroll').scrollTop = 0;
    spLoad(name);
    if (name === 'search') $('sp-search').focus();
  }
  function spOpen() { spLoad(spView.sec); }
  function spLoad(name) {
    if (!sp.allowed || !sp.connected) return;
    if (name === 'discover') { loadPlaylists('sp-playlists-row', 6); loadTop('sp-popular', 'medium', 6); loadRecent('sp-overview-recent', 6); }
    else if (name === 'playlists') {
      paintPlaylistDetail();
      if (spView.playlist) loadPlaylistTracks(spView.playlist, false);
      else loadPlaylists('sp-playlists', 500);
    }
    else if (name === 'top') loadTop('sp-top', spView.range, 20);
    else if (name === 'recent') loadRecent('sp-recent', 30);
    else if (name === 'search') runSearch();
  }

  // A song picked in the dashboard plays in this tab. On the first pick the SDK may still be connecting, so
  // give its device a moment to register before the play request goes out.
  async function playTarget(body, label, track = null) {
    activatePanelPlayer();
    if (sp.sdkAllowed) await waitForPanelDevice();
    try {
      const d = await api('/spotify/play', { method: 'POST', body });
      if (d.error) toast(d.error, 'bad');
      else {
        if (!body.queue) {
          // Show the new song (and swap its video) now instead of waiting for a possibly stale player poll.
          const oldUri = sp.playing && sp.playing.uri || '';
          sp.connected = true; sp.error = ''; sp.playing = track || null; sp.isPlaying = true;
          sp.progress = 0; sp.at = Date.now(); sp.nearEnd = false;
          sp.pending = { uri: track && track.uri ? track.uri : null, oldUri, at: Date.now() };
          paintPlayer();
        }
        toast(body.queue ? `Added ${label} to the queue.` : `Playing ${label}.`, 'ok');
      }
    } catch (err) { toast(err.message, 'bad'); }
    queuePoll(900);
    queuePoll(3500);
  }
  const playExact = (t, queue) => playTarget(queue ? { uri: t.uri, queue: true } : { uri: t.uri }, t.title, t);
  async function playTop() {
    try {
      const d = await spFetch('top-medium', '/spotify/top?range=medium');
      const uris = (d.tracks || []).map((t) => t.uri).filter(Boolean).slice(0, 30);
      if (!uris.length) { toast(d.error || 'No top tracks yet. Search for a song to start.', 'bad'); return; }
      playTarget({ uris }, 'your top tracks', null);
    } catch (err) { toast(err.message, 'bad'); }
  }

  function trackRow(t, n) {
    const thumb = el('img', { className: 'thumb', alt: '', loading: 'lazy' });
    const u = artUrl(t.art); if (u) thumb.src = u; else thumb.removeAttribute('src');
    const act = (label, ic, queue, cls) => {
      const b = el('button', { type: 'button', className: 'icon-btn sm ' + cls, title: label }, el('i', { className: 'ico' }, icon(ic)));
      b.setAttribute('aria-label', `${label}: ${t.title}`);
      b.addEventListener('click', () => playExact(t, queue)); return b;
    };
    return el('div', { className: 'track' }, el('span', { className: 't-n', textContent: String(n) }), thumb,
      el('div', { className: 't-main' }, el('strong', { textContent: t.title }), el('span', { className: 'muted small', textContent: t.artist })),
      el('span', { className: 't-d', textContent: t.duration_ms ? fmt(t.duration_ms) : '' }),
      el('div', { className: 'row tight' }, act('Add to queue', 'queue', true, 'ghost'), act('Play now', 'play', false, '')));
  }
  function playlistCard(p) {
    const u = artUrl(p.art);
    const cover = el('span', { className: 'pl-cover' });
    const letter = () => el('b', { textContent: p.name.trim().charAt(0).toUpperCase() || '?' });
    if (u) {
      const img = el('img', { src: u, alt: '', loading: 'lazy' });
      img.addEventListener('error', () => img.replaceWith(letter()));
      cover.append(img);
    } else cover.append(letter());
    // The card is a div (a button cannot hold another button): the face opens the playlist, the round play icon plays it.
    const open = el('button', { type: 'button', className: 'pl-open' }, cover,
      el('strong', { textContent: p.name }),
      el('span', { className: 'muted small', textContent: p.tracks == null ? p.owner : `${p.tracks} track${p.tracks === 1 ? '' : 's'}` }));
    open.setAttribute('aria-label', `Open playlist ${p.name}`);
    const play = el('button', { type: 'button', className: 'pl-play' }, el('i', { className: 'ico' }, icon('play')));
    play.setAttribute('aria-label', `Play ${p.name}`);
    play.addEventListener('click', (e) => { e.stopPropagation(); playTarget({ context: p.uri }, p.name, null); });
    const card = el('div', { className: 'pl-card' }, open, play);
    card.addEventListener('click', (e) => { if (!e.target.closest('.pl-play')) openPlaylist(p); });   // anywhere on the card opens it
    return card;
  }

  function paintPlaylistDetail() {
    const p = spView.playlist;
    $('sp-playlists-main').hidden = !!p;
    $('sp-playlist-detail').hidden = !p;
    if (!p) { $('sp-playlist-tracks').replaceChildren(); return; }
    $('sp-playlist-title').textContent = p.name || 'Playlist';
    $('sp-playlist-sub').textContent = p.tracks == null ? (p.owner || '') : `${p.tracks} track${p.tracks === 1 ? '' : 's'}`;
    $('sp-playlist-play').onclick = () => playTarget({ context: p.uri }, p.name, null);
  }

  function openPlaylist(p) {
    spView.playlist = p;
    paintPlaylistDetail();
    $('sp-body').querySelector('.sp-scroll').scrollTop = 0;
    if (spView.sec !== 'playlists') spSection('playlists');
    else loadPlaylistTracks(p, true);
  }

  function closePlaylist() {
    spView.playlist = null;
    paintPlaylistDetail();
  }

  async function loadPlaylists(boxId, limit, force = false) {
    const box = $(boxId);
    try {
      const d = await spFetch('playlists', '/spotify/playlists', force);
      if (d.error) { note(box, d.error); return; }
      if (!d.playlists.length) { note(box, 'No playlists yet. Ask Eden to make one, for example: "Make me a playlist of Afrobeats for the gym."'); return; }
      box.replaceChildren(...d.playlists.slice(0, limit).map(playlistCard));
    } catch (err) { note(box, err.message); }
  }
  async function refreshPlaylistArt() {
    if (!sp.allowed || !sp.connected) return;   // nothing to refresh while Spotify is off
    spArtStamp = Date.now();   // a new query string forces the browser past its cached covers
    await Promise.all([loadPlaylists('sp-playlists-row', 6, true), loadPlaylists('sp-playlists', 500, true)]);
  }
  async function loadTop(boxId, range, limit) {
    const box = $(boxId);
    try {
      const d = await spFetch('top-' + range, '/spotify/top?range=' + range);
      if (d.error) { note(box, d.error); return; }
      if (!d.tracks.length) { note(box, 'Play some music and your top tracks will show up here.'); return; }
      box.replaceChildren(...d.tracks.slice(0, limit).map((t, i) => trackRow(t, i + 1)));
    } catch (err) { note(box, err.message); }
  }
  async function loadRecent(boxId = 'sp-recent', limit = 30) {
    const box = $(boxId);
    try {
      const d = await spFetch('recent', '/spotify/recent');
      if (d.error) { note(box, d.error); return; }
      if (!d.tracks.length) { note(box, 'Nothing played lately. Search for a song to start.'); return; }
      box.replaceChildren(...d.tracks.slice(0, limit).map((t, i) => trackRow(t, i + 1)));
    } catch (err) { note(box, err.message); }
  }

  async function loadPlaylistTracks(p, force = false) {
    const box = $('sp-playlist-tracks');
    if (!p || !p.id) { note(box, 'Playlist unavailable.'); return; }
    try {
      const d = await spFetch('playlist-' + p.id, '/spotify/playlist/' + encodeURIComponent(p.id) + '/tracks', force);
      if (d.error) { note(box, d.error); return; }
      if (!d.tracks.length) { note(box, 'This playlist has no songs yet.'); return; }
      box.replaceChildren(...d.tracks.map((t, i) => trackRow(t, i + 1)));
    } catch (err) { note(box, err.message); }
  }
  async function runSearch() {
    const q = $('sp-search').value.trim(), box = $('sp-list');
    $('sp-list-title').textContent = q ? `Results for "${shortText(q, 40)}"` : 'Search';
    if (!q) { note(box, 'Type a song or an artist in the search box above.'); return; }
    try {
      const d = await api('/spotify/search?q=' + encodeURIComponent(q));
      if (q !== $('sp-search').value.trim()) return;   // a newer search is already running
      if (d.error) { note(box, d.error); return; }
      if (!d.tracks.length) { note(box, 'No songs found. Try another title or artist.'); return; }
      box.replaceChildren(...d.tracks.map((t, i) => trackRow(t, i + 1)));
    } catch (err) { note(box, err.message); }
  }
  let searchTimer = null;
  $('sp-search').addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { if (spView.sec !== 'search') spSection('search'); else runSearch(); }, 350);
  });
  $('sp-form').addEventListener('submit', (e) => { e.preventDefault(); clearTimeout(searchTimer); if (spView.sec !== 'search') spSection('search'); else runSearch(); });
  document.addEventListener('click', (e) => {
    const nav = e.target.closest('#sp-sections button[data-sec]'); if (nav) { spSection(nav.dataset.sec); return; }
    const go = e.target.closest('[data-sec-go]'); if (go) { spSection(go.dataset.secGo); return; }
    if (e.target.closest('#sp-playlist-back')) { closePlaylist(); return; }
    if (e.target.closest('[data-act="play-top"]')) { playTop(); return; }
    const r = e.target.closest('#sp-range [data-range]');
    if (r) {
      spView.range = r.dataset.range;
      document.querySelectorAll('#sp-range .chip').forEach((c) => c.classList.toggle('active', c === r));
      loadTop('sp-top', spView.range, 20);
    }
  });

  function paintSpotifyAccess(d) {
    sp.connected = !!d.spotify.connected;
    $('sp-body').hidden = !(sp.allowed && d.spotify.connected);
    if (d.spotify.connected && sp.allowed && !sp.timer) startPlayer(); else paintPlayer();
  }

  // ---------- command search (press / anywhere)
  const cmd = { items: [], i: 0 };
  const TAB_HINTS = {
    home: 'Overview', chat: 'Talk or type', memory: 'What Eden knows', notifications: 'Waiting requests',
    owner: 'System', settings: 'Preferences',
  };
  // Every visible sidebar tab is a launch target, so new panels appear here and in the dial automatically.
  function tabActions() {
    const out = [];
    document.querySelectorAll('#tabs button[data-tab]').forEach((b) => {
      if (b.hidden) return;
      out.push({ t: b.querySelector('.lbl').textContent.trim(), h: TAB_HINTS[b.dataset.tab] || 'Go to', ic: b.querySelector('.ico').dataset.icon, run: () => switchTab(b.dataset.tab, true) });
    });
    return out;
  }
  function commands() {
    const list = tabActions();
    if (me && me.wake_available) list.push({ t: wake.enabled ? 'Turn off always listening' : 'Turn on always listening', h: 'Action', ic: 'ear', run: () => { $('wake-toggle').checked = !wake.enabled; $('wake-toggle').dispatchEvent(new Event('change')); } });
    if (sp.allowed && sp.connected) {
      list.push({ t: sp.isPlaying ? 'Pause music' : 'Play music', h: 'Spotify', ic: sp.isPlaying ? 'pause' : 'play', run: spToggle });
      list.push({ t: 'Next song', h: 'Spotify', ic: 'next', run: () => spControl('next') });
      list.push({ t: 'Previous song', h: 'Spotify', ic: 'prev', run: () => spControl('previous') });
    }
    list.push({ t: 'Open quick launch', h: 'Action', ic: 'dial', run: openDial });
    list.push({ t: 'Sign out', h: 'Action', ic: 'logout', run: () => $('logout').click() });
    return list;
  }
  function renderCmd() {
    const q = $('cmd-input').value.trim(), box = $('cmd-list');
    const all = commands();
    const hits = q ? all.filter((c) => c.t.toLowerCase().includes(q.toLowerCase())) : all.slice(0, 7);
    cmd.items = hits.slice(0, 8);
    if (q) cmd.items.unshift({ t: `Ask Eden: ${shortText(q, 70)}`, h: 'Send', ic: 'send', run: () => { $('cmd-input').value = ''; switchTab('chat'); sendChat(q); } });
    cmd.i = Math.min(cmd.i, cmd.items.length - 1); if (cmd.i < 0) cmd.i = 0;
    box.replaceChildren();
    cmd.items.forEach((c, n) => {
      const row = el('button', { type: 'button', className: 'cmd-item', id: 'cmd-' + n }, el('i', { className: 'ico' }, icon(c.ic)),
        el('span', { className: 't', textContent: c.t }), el('span', { className: 'h', textContent: c.h }));
      row.setAttribute('role', 'option'); row.setAttribute('aria-selected', String(n === cmd.i)); row.tabIndex = -1;
      row.addEventListener('mousedown', (e) => { e.preventDefault(); runCmd(n); });
      row.addEventListener('mousemove', () => { if (cmd.i !== n) { cmd.i = n; markCmd(); } });
      box.append(row);
    });
    showAnimated(box); $('cmd-input').setAttribute('aria-expanded', 'true');
  }
  function markCmd() {
    $('cmd-list').querySelectorAll('.cmd-item').forEach((r, n) => r.setAttribute('aria-selected', String(n === cmd.i)));
    $('cmd-input').setAttribute('aria-activedescendant', 'cmd-' + cmd.i);
  }
  function closeCmd() { hideAnimated($('cmd-list')); $('cmd-input').setAttribute('aria-expanded', 'false'); }
  function runCmd(n) { const c = cmd.items[n]; closeCmd(); $('cmd-input').value = ''; $('cmd-input').blur(); if (c) c.run(); }
  $('cmd-input').addEventListener('focus', renderCmd);
  $('cmd-input').addEventListener('input', () => { cmd.i = 0; renderCmd(); });
  $('cmd-input').addEventListener('blur', () => setTimeout(closeCmd, 120));
  $('cmd-input').addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); cmd.i = (cmd.i + 1) % Math.max(1, cmd.items.length); markCmd(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); cmd.i = (cmd.i - 1 + cmd.items.length) % Math.max(1, cmd.items.length); markCmd(); }
    else if (e.key === 'Enter') { e.preventDefault(); runCmd(cmd.i); }
    else if (e.key === 'Escape') { $('cmd-input').value = ''; closeCmd(); $('cmd-input').blur(); }
  });
  document.addEventListener('keydown', (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || '');
    if (e.key === '/' && !typing && !e.ctrlKey && !e.metaKey && !$('app').hidden) { e.preventDefault(); $('cmd-input').focus(); }
    else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k' && !$('app').hidden) { e.preventDefault(); $('cmd-input').focus(); }
    else if (e.key === 'Escape' && !$('dial').hidden) closeDial();
  });

  // ---------- quick launch dial
  let dialOpener = null, dialIndex = 0, dialItems = [], dialCaption = null;
  function dialActions() {
    const list = tabActions();
    if (me && me.wake_available) list.push({ t: wake.enabled ? 'Always listening: on' : 'Always listening', h: wake.enabled ? 'Tap to turn off' : 'Wake word', ic: 'ear', run: () => { $('wake-toggle').checked = !wake.enabled; $('wake-toggle').dispatchEvent(new Event('change')); } });
    if (sp.allowed && sp.connected) list.push({ t: sp.isPlaying ? 'Pause music' : 'Play music', h: sp.playing ? shortText(sp.playing.title, 24) : 'Spotify', ic: sp.isPlaying ? 'pause' : 'play', run: spToggle });
    return list;
  }
  function openDial() {
    if ($('app').hidden) return;
    closeCmd();
    dialOpener = document.activeElement; dialItems = dialActions(); dialIndex = 0;
    const wrap = $('dial'); wrap.replaceChildren();
    const ring = el('div', { className: 'dial-ring' });
    const knob = el('button', { type: 'button', className: 'knob' }, el('i', { className: 'ico' }, icon('x')));
    knob.setAttribute('aria-label', 'Close quick launch'); knob.addEventListener('click', closeDial); ring.append(knob);
    const caption = el('div', { className: 'dial-caption', 'aria-live': 'polite' });
    dialCaption = caption;
    const n = dialItems.length;
    dialItems.forEach((it, i) => {
      const deg = -90 + (360 / n) * i;
      const slot = el('button', { type: 'button', className: 'slot' }, el('i', { className: 'ico' }, icon(it.ic)));
      slot.style.setProperty('--a', deg + 'deg'); slot.style.setProperty('--i', i);
      slot.setAttribute('aria-label', it.t + (it.h ? '. ' + it.h : ''));
      const choose = () => { closeDial(); it.run(); };
      slot.addEventListener('click', choose);
      slot.addEventListener('mouseenter', () => dialFocus(i));
      slot.addEventListener('focus', () => dialFocus(i));
      it.slot = slot; ring.append(slot);
    });
    wrap.append(el('div', { className: 'dial' }, ring, caption));
    showAnimated(wrap); dialFocus(0); dialItems[0].slot.focus();
  }
  function dialFocus(i) {
    dialIndex = i;
    dialItems.forEach((it, n) => { it.slot.dataset.on = String(n === i); });
    if (dialCaption && dialItems[i]) {
      dialCaption.replaceChildren(el('strong', { textContent: dialItems[i].t }),
        el('span', { textContent: dialItems[i].h || 'Choose' }));
    }
  }
  function closeDial() {
    const wrap = $('dial');
    if (wrap.hidden || wrap.classList.contains('is-leaving')) return;
    dialItems = []; dialCaption = null;                      // the keys stop working at once; the picture fades out
    hideAnimated(wrap, () => wrap.replaceChildren());
    if (dialOpener && dialOpener.focus) dialOpener.focus(); dialOpener = null;
  }
  $('dial-open').addEventListener('click', openDial);
  $('dial').addEventListener('click', (e) => { if (e.target === $('dial')) closeDial(); });
  $('dial').addEventListener('keydown', (e) => {
    if (!dialItems.length) return;
    const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[e.key];
    if (step) { e.preventDefault(); const i = (dialIndex + step + dialItems.length) % dialItems.length; dialFocus(i); dialItems[i].slot.focus(); }
  });

  // ---------- sidebar collapse
  function setCollapsed(on, save) {
    $('app').classList.toggle('collapsed', on);
    $('collapse').setAttribute('aria-expanded', String(!on));
    $('collapse').setAttribute('aria-label', on ? 'Expand sidebar' : 'Collapse sidebar');
    if (save) pref.set('nav', on ? 'min' : 'full');
  }
  $('collapse').addEventListener('click', () => setCollapsed(!$('app').classList.contains('collapsed'), true));

  // ---------- memory filter, passphrase eye, voice-ID recording glow
  $('mem-filter').addEventListener('input', () => {
    const q = $('mem-filter').value.trim().toLowerCase();
    [...$('facts').children].forEach((li) => { li.hidden = !!q && !li.textContent.toLowerCase().includes(q); });
  });
  $('login-eye').addEventListener('click', () => {
    const show = $('login-pass').type === 'password';
    $('login-pass').type = show ? 'text' : 'password';
    $('login-eye').setAttribute('aria-pressed', String(show)); $('login-eye').setAttribute('aria-label', show ? 'Hide passphrase' : 'Show passphrase');
    setIcon($('login-eye'), show ? 'eye-off' : 'eye');
  });

  // ---------- System tab summary cards and the per-provider chart
  function paintOwnerStats(st) {
    const ps = st.providers || [], ok = ps.reduce((n, p) => n + (p.ok || 0), 0), fail = ps.reduce((n, p) => n + (p.fail || 0), 0);
    const risky = (st.tools || []).filter((t) => t.risk !== 'LOW').length;
    const cards = [
      ['AI providers ready', `${ps.filter((p) => p.configured).length} of ${ps.length}`, false],
      ['Answers served', ok, true], ['Failed attempts', fail, fail > 0],
      ['Tools', (st.tools || []).length, false], ['Need approval', risky, false],
    ];
    $('owner-stats').replaceChildren(...cards.map(([label, n, hot]) => el('div', { className: 'stat' + (hot && n ? ' hot' : '') },
      el('span', { className: 'n', textContent: String(n) }), el('span', { className: 'muted small', textContent: label }))));
    const top = Math.max(1, ...ps.map((p) => Math.max(p.ok || 0, p.fail || 0)));
    $('owner-chart').replaceChildren(...ps.map((p) => {
      const a = el('i', { title: `${p.ok || 0} answered` }), b = el('i', { className: 'f', title: `${p.fail || 0} failed` });
      a.style.setProperty('--h', Math.max(2, Math.round((p.ok || 0) / top * 100)) + '%');
      b.style.setProperty('--h', Math.max(2, Math.round((p.fail || 0) / top * 100)) + '%');
      return el('div', { className: 'bar-group' }, el('div', { className: 'bar-pair' }, a, b), el('span', { textContent: p.name }));
    }));
  }

  // ---------- anime tab: dashboard catalogue, title details and the proxied HLS player
  let animeReady = false, animeBusy = false, animeOpening = false;
  let animeFeatured = null, animeCurrent = null, animeEpisode = null;
  let animeSlides = [], animeQuery = '', animeDubWanted = false, animeHls = null;
  const animeInfo = new Map();     // title details already fetched for the banner
  const animeEpisodesCache = new Map();  // full episode list per session
  const ANIME_SLIDES = 5, ANIME_HISTORY = 12, ANIME_ROTATE_MS = 6000, ANIME_SLIDE_MS = 700, ANIME_STALE_MS = 10 * 60 * 1000;
  let animeLoadedAt = 0;
  let animeIndex = 0, animeTimer = null, animeHover = false, animeMovedAt = 0, animeTouchX = null;
  let animeSuggestTimer = 0, animeSuggestSeq = 0, animeSuggestRows = [];

  function animeStreamUrl(value) {
    try {
      const u = new URL(value, location.origin);
      return u.origin === location.origin && u.pathname === '/api/anime/hls'
        && (u.searchParams.get('u') || '').length >= 30;
    } catch (_) { return false; }
  }

  function animeStopHls() {
    if (animeHls) {
      try { animeHls.destroy(); } catch (_) { /* already gone */ }
      animeHls = null;
    }
  }

  function rpcAnime(playing) {
    if (!animeCurrent || !animeEpisode) { rpcSend('anime', null); return; }
    rpcSend('anime', {
      title: String(animeCurrent.title || 'Anime'),
      detail: 'Episode ' + animeEpisode.number,
      playing: !!playing,
    });
  }

  function animeQualityLabel(level) {
    const height = Number(level && level.height) || 0;
    if (height) return height + 'p';
    const bitrate = Number(level && level.bitrate) || 0;
    return bitrate ? Math.round(bitrate / 1000) + ' kbps' : 'Auto';
  }

  function animeFail(err) {
    $('anime-status').textContent = err.status === 429 ? 'Too many requests. Wait a moment.' : (err.message || 'Could not load anime.');
  }

  // `src` is the full-size picture; the thumbnail steps in if it cannot be loaded.
  function animeSetImage(node, src, fallback = '') {
    node.onerror = null;
    const first = src || fallback;
    if (!first) { node.removeAttribute('src'); node.hidden = true; return; }
    if (src && fallback && fallback !== src) node.onerror = () => { node.onerror = null; node.src = fallback; };
    node.src = first;
    node.hidden = false;
  }

  function closeAnimePlayer() {
    rpcSend('anime', null);
    animeStopHls();
    $('anime-frame').replaceChildren();
    $('anime-quality').replaceChildren();
    $('anime-subtitle').replaceChildren();
    $('anime-hls-controls').hidden = true;
    $('anime-sources').replaceChildren();
    $('anime-player').hidden = true;
    animeEpisode = null;
  }

  // What was watched is remembered in this browser only, per signed-in person.
  const animeHistoryKey = () => 'anime-watch:' + ((me && me.user && me.user.name) || '');

  function animeHistory() {
    try {
      const rows = JSON.parse(pref.get(animeHistoryKey()) || '[]');
      return Array.isArray(rows) ? rows.filter((r) => r && typeof r.session === 'string'
        && /^(?:kaa|aw)-/.test(r.session) && typeof r.title === 'string'
        && typeof r.episode === 'string').slice(0, ANIME_HISTORY) : [];
    } catch (_) { return []; }
  }

  function animeRemember(a, ep) {
    const poster = typeof a.poster === 'string' && a.poster.startsWith('/api/anime/image?u=') ? a.poster : '';
    const row = { session: a.session, title: a.title, poster, episode: ep.session, number: ep.number };
    pref.set(animeHistoryKey(), JSON.stringify([row, ...animeHistory().filter((r) => r.session !== a.session)].slice(0, ANIME_HISTORY)));
    animeContinue();
    // Eden keeps the same record on the server, so it knows what you are watching when you chat or talk to it.
    api('/anime/watched', { method: 'POST', body: { session: a.session, title: a.title, episode_session: ep.session, number: ep.number } })
      .then(() => { animeTrackerAt = 0; })
      .catch(() => { /* the panel works without it */ });
  }

  function animeContinue() {
    const rows = animeHistory();
    $('anime-continue-row').replaceChildren(...rows.map((r) => {
      const card = el('button', { type: 'button', className: 'anime-resume' });
      if (r.poster.startsWith('/api/anime/image?u=')) card.append(el('img', { src: r.poster, alt: '', loading: 'lazy' }));
      card.append(el('span', { className: 'anime-resume-text' },
        el('strong', { textContent: r.title }), el('span', { textContent: 'Episode ' + r.number })));
      card.addEventListener('click', () => animeOpen(r, false, { session: r.episode, number: r.number }));
      return card;
    }));
    $('anime-continue').hidden = !rows.length || !!animeQuery || !$('anime-detail').hidden;
  }

  // Everything that was recently updated, as a shelf between Continue Watching and You Might Like.
  function animeRecentPaint(rows) {
    if (rows) {
      $('anime-recent-row').replaceChildren(...rows.map(animeCard));
      animeExpand($('anime-recent-all'), $('anime-recent-row'), false);
    }
    $('anime-recent').hidden = !$('anime-recent-row').children.length || !!animeQuery || !$('anime-detail').hidden;
  }

  function animeExpand(button, row, open) {
    row.classList.toggle('all', open);
    button.textContent = open ? 'Show Less' : 'See All';
    button.setAttribute('aria-expanded', String(open));
  }

  function animeCatalogue() {
    closeAnimePlayer();
    $('anime-detail').hidden = true;
    $('anime-detail').classList.remove('has-banner');
    $('anime-top-back').hidden = true;
    animeSuggestHide();
    $('anime-feature').hidden = !animeFeatured || !!animeQuery;
    $('anime-results').hidden = false;
    $('anime-list-head').hidden = !$('anime-results').children.length;
    $('anime-status').textContent = '';
    animeContinue();
    animeRecentPaint();
    animeRotate();
    $('anime-form').scrollIntoView({ block: 'nearest' });
  }

  async function animeFeature(a) {
    animeFeatured = a || null;
    $('anime-feature').hidden = !a || !!animeQuery;
    if (!a) return;
    const body = $('anime-feature-body');
    body.classList.remove('swap');
    void body.offsetWidth;               // restart the text entrance
    body.classList.add('swap');
    $('anime-feature-kicker').textContent = 'Recently updated' + (a.episode ? ' \u00b7 EP ' + a.episode : '');
    $('anime-feature-title').textContent = a.title;
    [...$('anime-dots').children].forEach((d, i) => d.setAttribute('aria-current', String(animeSlides[i] === a)));
    const paint = (info) => {
      const chips = [];
      if (a.type) chips.push(el('span', { className: 'chip', textContent: String(a.type).slice(0, 20) }));
      for (const g of ((info && info.genres) || []).slice(0, 2)) chips.push(el('span', { className: 'chip', textContent: g }));
      if (a.year) chips.push(el('span', { className: 'chip', textContent: String(a.year) }));
      $('anime-feature-genres').replaceChildren(...chips);
      $('anime-feature-meta').textContent = (info && info.synopsis) || 'Open the title to see episodes.';
    };
    paint(animeInfo.get(a.session));
    if (animeInfo.has(a.session)) return;
    const info = await animeLoadInfo(a);
    if (info && animeFeatured === a) paint(info);   // ignore a reply for a slide that is no longer showing
  }

  // Title details (synopsis, genres and a sharper banner picture) are fetched once per title.
  async function animeLoadInfo(a) {
    if (animeInfo.has(a.session)) return animeInfo.get(a.session);
    try {
      const info = await api('/anime/details?session=' + encodeURIComponent(a.session));
      animeInfo.set(a.session, info);
      animeUpgradeSlide(a, info);
      return info;
    } catch (_) { return null; /* the banner works without a description */ }
  }

  // The details page can carry a bigger picture than the listing; swap it into the slide once it is known.
  function animeUpgradeSlide(a, info) {
    const banner = info && info.banner;
    const posterSrc = a.art || a.poster || '';
    const slide = $('anime-feature-art').children[animeSlides.indexOf(a)];
    const key = (banner || '') + '|' + posterSrc;
    if (!slide || slide.dataset.art === key) return;
    slide.dataset.art = key;
    const [bg, poster] = slide.children;
    const wide = !!banner && banner !== posterSrc;
    slide.classList.toggle('has-banner', wide);
    animeSetImage(bg, wide ? banner : posterSrc, a.poster);
    animeSetImage(poster, posterSrc, a.poster);
  }

  async function animePrefetch(slides, titles) {
    for (const a of titles) {
      if (animeSlides !== slides) return;   // a refresh replaced the slides
      await animeLoadInfo(a);
    }
  }

  function animeRotate() {
    clearTimeout(animeTimer);
    animeTimer = null;
    if (animeSlides.length < 2 || $('tab-anime').hidden) return;
    animeTimer = setTimeout(animeAdvance, ANIME_ROTATE_MS);
  }

  function animeAdvance() {
    const idle = animeHover || document.hidden || $('tab-anime').hidden || $('anime-feature').hidden;
    if (idle) { animeRotate(); return; }
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    animeShow(animeIndex + 1, 1, reduce);   // reduced motion still advances, just without the slide animation
  }

  // Slides sit side by side off screen; classes move them, so the slide animation is pure CSS.
  function animeShow(to, dir = 0, instant = false) {
    const count = animeSlides.length;
    if (!count) return;
    to = ((to % count) + count) % count;
    const slides = [...$('anime-feature-art').children];
    const from = animeIndex;
    const place = (node, pos) => {
      node.classList.remove('pos-left', 'pos-active', 'pos-right');
      node.classList.add(pos);
    };
    if (!instant && to !== from) {
      if (Date.now() - animeMovedAt < ANIME_SLIDE_MS * 0.6) return;   // let the move in progress finish
      animeMovedAt = Date.now();
      const forward = dir ? dir > 0 : to > from;
      slides.forEach((s) => s.classList.remove('moving'));
      slides.forEach((s, i) => { if (i !== from) place(s, forward ? 'pos-right' : 'pos-left'); });
      void slides[to].offsetWidth;       // commit the start position before the move
      slides[to].classList.add('moving');
      slides[from].classList.add('moving');
      place(slides[to], 'pos-active');
      place(slides[from], forward ? 'pos-left' : 'pos-right');
    } else {
      slides.forEach((s, i) => place(s, i === to ? 'pos-active' : (i < to ? 'pos-left' : 'pos-right')));
    }
    slides.forEach((s, i) => s.setAttribute('aria-hidden', String(i !== to)));
    animeIndex = to;
    animeFeature(animeSlides[to]);
    animeRotate();
  }

  function animeBanner(rows) {
    animeSlides = rows.slice(0, ANIME_SLIDES);
    animeIndex = 0;
    animePrefetch(animeSlides, animeSlides.slice(1));   // the first slide loads its own details
    $('anime-feature-art').replaceChildren(...animeSlides.map((a) => {
      const bg = el('img', { className: 'anime-slide-bg', alt: '', decoding: 'async' });
      const poster = el('img', { className: 'anime-slide-poster', alt: '', decoding: 'async' });
      animeSetImage(bg, a.art, a.poster);
      animeSetImage(poster, a.art, a.poster);
      return el('div', { className: 'anime-slide pos-right' }, bg, poster);
    }));
    const many = animeSlides.length > 1;
    $('anime-prev').hidden = !many;
    $('anime-next').hidden = !many;
    $('anime-dots').replaceChildren(...(many ? animeSlides : []).map((a, i) => {
      const dot = el('button', { type: 'button', title: a.title });
      dot.setAttribute('aria-label', 'Show ' + a.title);
      dot.addEventListener('click', () => animeShow(i));
      return dot;
    }));
    if (!animeSlides.length) { animeFeature(null); return; }
    animeShow(0, 0, true);
  }

  function animeCard(a) {
    const card = el('button', { type: 'button', className: 'anime-item' });
    card.dataset.session = a.session;
    if (a.poster) card.append(el('img', { src: a.poster, alt: '', loading: 'lazy' }));
    card.append(el('strong', { textContent: a.title }));
    if (a.type) card.append(el('span', { className: 'anime-type', textContent: String(a.type).slice(0, 20) }));
    if (a.year) card.append(el('span', { className: 'muted small', textContent: String(a.year) }));
    if (a.reason) {
      card.append(el('span', { className: 'anime-reason', textContent: a.reason }));
    }
    card.addEventListener('click', () => animeOpen(a));
    return card;
  }

  // What Eden thinks this person would like, from memory and what they watched. Falls back to the airing list.
  async function animePicks(refresh, fallback) {
    try {
      const d = await api('/anime/recommend', { method: 'POST',
        body: { watched: animeHistory().map((r) => r.title), refresh } });
      return d.results.length ? d.results : fallback;
    } catch (_) { return fallback; }
  }

  function animeSuggestHide() {
    clearTimeout(animeSuggestTimer); animeSuggestTimer = 0;
    const box = $('anime-suggest'); if (!box) return;
    box.hidden = true; box.replaceChildren(); animeSuggestRows = [];
  }

  function animeSuggestPick(row) {
    animeSuggestHide();
    $('anime-search').value = row.title || '';
    animeOpen(row);
  }

  function animePaintSuggest(query, rows) {
    const box = $('anime-suggest'); if (!box) return;
    animeSuggestRows = rows;
    if (!rows.length) { box.hidden = true; box.replaceChildren(); return; }
    const items = rows.slice(0, 7).map((a) => {
      const b = el('button', { type: 'button', className: 'anime-suggest-item', role: 'option' });
      const cover = el('div', { className: 'anime-suggest-cover' });
      if (typeof a.poster === 'string' && a.poster.startsWith('/api/anime/image?u=')) {
        cover.append(el('img', { src: a.poster, alt: '', loading: 'lazy' }));
      } else cover.append(ico('play'));
      const meta = [a.type, a.year ? String(a.year) : ''].filter(Boolean).join(' \u00b7 ');
      b.append(cover, el('span', { className: 'anime-suggest-title',
        textContent: String(a.title || a.session || 'Anime').slice(0, 160) }));
      if (meta) b.append(el('span', { className: 'anime-suggest-meta', textContent: meta }));
      b.addEventListener('mousedown', (e) => e.preventDefault());
      b.addEventListener('click', () => animeSuggestPick(a));
      return b;
    });
    const all = el('button', { type: 'button', className: 'anime-suggest-item anime-suggest-all', role: 'option',
      textContent: 'See all results for \u201c' + query.slice(0, 60) + '\u201d' });
    all.addEventListener('mousedown', (e) => e.preventDefault());
    all.addEventListener('click', () => { animeSuggestHide(); animeResults(query); });
    box.replaceChildren(...items, all);
    box.hidden = false;
  }

  async function animeLoadSuggest(query) {
    const q = (query || '').trim();
    if (q.length < 2) { animeSuggestHide(); return; }
    const seq = ++animeSuggestSeq;
    try {
      const d = await api('/anime/search?q=' + encodeURIComponent(q));
      if (seq !== animeSuggestSeq || $('anime-search').value.trim() !== q) return;
      animePaintSuggest(q, Array.isArray(d.results) ? d.results : []);
    } catch (_) {
      if (seq === animeSuggestSeq) animeSuggestHide();
    }
  }

  function animeSuggestTyping() {
    clearTimeout(animeSuggestTimer);
    const q = $('anime-search').value.trim();
    if (q.length < 2) { animeSuggestHide(); return; }
    animeSuggestTimer = setTimeout(() => animeLoadSuggest(q), 220);
  }

  // Lists finish loading in the background. Show the catalogue, unless a title is open (for example one Eden just
  // opened by request): then the lists fill in quietly behind it.
  function animeSettle() {
    if ($('anime-detail').hidden) animeCatalogue(); else $('anime-feature').hidden = true;
  }

  async function animeResults(query, refresh = false) {
    if (animeBusy) return;
    if (query) { closeAnimePlayer(); $('anime-detail').hidden = true; }   // search results replace an open title
    $('anime-top-back').hidden = true;
    animeSuggestHide();
    animeBusy = true;
    $('anime-refresh').disabled = true;
    $('anime-refresh').classList.add('spin');
    $('anime-status').textContent = query ? 'Searching…' : 'Loading anime…';
    try {
      const d = await api(query ? '/anime/search?q=' + encodeURIComponent(query) : '/anime/airing' + (refresh ? '?refresh=1' : ''));
      animeQuery = query;
      let rows = d.results;
      if (query) {
        animeFeatured = null;
        animeRecentPaint();
      } else {
        if (refresh) animeInfo.clear();
        animeBanner(d.results);               // the banner shows straight away; Eden's picks follow
        animeRecentPaint(d.results);
        animeSettle();
        if ($('anime-detail').hidden) $('anime-status').textContent = 'Eden is picking shows for you…';
        rows = await animePicks(refresh, d.results);
      }
      $('anime-results').replaceChildren(...rows.map(animeCard));
      $('anime-list-title').textContent = query ? 'Search results' : 'You Might Like';
      $('anime-list-all').hidden = !!query;
      animeExpand($('anime-list-all'), $('anime-results'), !!query);
      animeSettle();
      animeLoadedAt = Date.now();
      if ($('anime-detail').hidden) $('anime-status').textContent = rows.length ? '' : 'Nothing found.';
    } catch (err) { animeFail(err); }
    finally {
      animeBusy = false;
      $('anime-refresh').disabled = false;
      $('anime-refresh').classList.remove('spin');
    }
  }

  const animeSeen = (session) => animeHistory().find((r) => r.session === session) || null;

  function animeStartEpisode(cur) {
    const seen = animeSeen(cur.session);
    const first = [...cur.episodes].sort((x, y) => x.number - y.number)[0] || null;
    return (seen && cur.episodes.find((ep) => ep.session === seen.episode)) || first;
  }

  // Watched episodes fill their bar; the last one played is marked as the place to resume.
  function animePaintProgress() {
    if (!animeCurrent) return;
    const seen = animeSeen(animeCurrent.session);
    const last = seen ? seen.number : 0;
    [...$('anime-episodes').children].forEach((b) => {
      const n = Number(b.dataset.number);
      b.classList.toggle('watched', n <= last);
      b.classList.toggle('current', !!seen && n === last);
    });
    $('anime-detail-play-label').textContent = seen ? 'Resume EP ' + seen.number : 'Watch Now';
  }

  async function animeOpen(a, autoplay = false, resume = null) {
    if (animeOpening || !a || !a.session) return;
    animeOpening = true;
    $('anime-status').textContent = 'Loading anime…';
    try {
      const session = encodeURIComponent(a.session);
      // Check client-side episode cache first
      const cachedEpisodes = animeEpisodesCache.get(a.session);
      let details, episodes;
      if (cachedEpisodes) {
        // Only fetch details if we have cached episodes
        details = await api('/anime/details?session=' + session);
        episodes = cachedEpisodes;
      } else {
        // Fetch both in parallel
        [details, episodes] = await Promise.all([
          api('/anime/details?session=' + session),
          api('/anime/episodes?session=' + session + '&all=1')
        ]);
        // Cache the full episode list
        animeEpisodesCache.set(a.session, episodes.episodes);
      }
      const current = Object.assign({}, a, details, { episodes: episodes.episodes });
      animeCurrent = current;
      animeDubWanted = false;
      closeAnimePlayer();
      const thumb = current.poster || a.poster;
      const poster = current.art || a.art || thumb;
      const wide = !!current.banner && current.banner !== poster;
      $('anime-detail').classList.toggle('has-banner', wide);
      animeSetImage($('anime-detail-art'), poster, thumb);
      animeSetImage($('anime-detail-bg'), wide ? current.banner : poster, thumb);
      $('anime-detail-kicker').textContent = current.status || '';
      $('anime-detail-kicker').hidden = !current.status;
      $('anime-title').textContent = current.title || a.title;
      $('anime-synopsis').textContent = current.synopsis || 'No synopsis available.';
      $('anime-synopsis').classList.remove('open');
      $('anime-detail-info').textContent = 'More Info';
      $('anime-detail-info').setAttribute('aria-expanded', 'false');
      $('anime-genres').replaceChildren(...(current.genres || []).map(
        (g) => el('span', { className: 'chip', textContent: g })));
      $('anime-dub').hidden = String(current.type || '').toLowerCase() === 'dub';
      const count = current.episodes.length;
      $('anime-detail-badges').replaceChildren(...[current.type, current.year ? String(current.year) : '',
        count ? count + (count === 1 ? ' episode' : ' episodes') : ''].filter(Boolean).map(
        (t) => el('span', { className: 'anime-badge', textContent: t })));
      const art = current.art || a.art;
      // Lazy-render episodes: first 50 immediately, rest in background
      const sortedEpisodes = [...current.episodes].sort((x, y) => x.number - y.number);
      const EPISODE_BATCH = 50;
      const episodesContainer = $('anime-episodes');
      episodesContainer.replaceChildren();
      function renderBatch(start) {
        const end = Math.min(start + EPISODE_BATCH, sortedEpisodes.length);
        const frag = document.createDocumentFragment();
        for (let i = start; i < end; i++) {
          const ep = sortedEpisodes[i];
          const img = el('img', { alt: '', decoding: 'async', loading: 'lazy' });
          animeSetImage(img, art, ep.snapshot || thumb);
          const name = ep.title && ep.title !== 'Episode ' + ep.number ? ': ' + ep.title : '';
          const b = el('button', { type: 'button', className: 'anime-ep crop-' + (i % 4) },
            el('span', { className: 'anime-ep-thumb' }, img,
              el('span', { className: 'anime-ep-num', textContent: 'EP ' + ep.number }),
              el('span', { className: 'anime-ep-play' }, icon('play'))),
            el('span', { className: 'anime-ep-bar' }),
            el('span', { className: 'anime-ep-title', textContent: 'Episode ' + ep.number + name }));
          b.dataset.number = String(ep.number);
          b.addEventListener('click', () => animePlay(current, ep, pref.get('anime.dub') === 'true' ? 'Dub' : ''));
          frag.append(b);
        }
        episodesContainer.append(frag);
        if (end < sortedEpisodes.length) {
          // Schedule next batch in idle time
          if (window.requestIdleCallback) {
            requestIdleCallback(() => renderBatch(end));
          } else {
            setTimeout(() => renderBatch(end), 0);
          }
        }
      }
      renderBatch(0);
      $('anime-episodes').scrollLeft = 0;
      animePaintProgress();
      [...$('anime-results').children].forEach((card) => {
        card.classList.toggle('active', card.dataset.session === a.session);
      });
      $('anime-feature').hidden = true;
      $('anime-results').hidden = true;
      $('anime-list-head').hidden = true;
      $('anime-continue').hidden = true;
      $('anime-recent').hidden = true;
      $('anime-detail').hidden = false;
      $('anime-top-back').hidden = false;
      $('anime-status').textContent = count
        ? count + ' episodes ready. Pick one to watch.' : 'No episodes yet.';
      $('anime-detail').scrollIntoView({ block: 'start', behavior: 'smooth' });
      const savedDub = pref.get('anime.dub') === 'true' ? 'Dub' : '';
      if (resume) {
        await animePlay(current, current.episodes.find((ep) => ep.session === resume.session) || resume, savedDub);
      } else if (autoplay && count) {
        await animePlay(current, animeStartEpisode(current), savedDub);
      }
    } catch (err) { animeFail(err); }
    finally { animeOpening = false; }
  }

  async function animePlay(a, ep, preferredAudio = '') {
    $('anime-status').textContent = 'Finding a player…';
    try {
      const d = await api('/anime/sources?anime_session=' + encodeURIComponent(a.session)
        + '&episode_session=' + encodeURIComponent(ep.session));
      const sources = (d.sources || []).filter((s) => s.kind === 'hls' && animeStreamUrl(s.url));
      if (!sources.length) {
        $('anime-status').textContent = 'This title has no updated stream. Search for it again.';
        return;
      }
      animeEpisode = ep;
      // Use passed preferredAudio, or fall back to saved preference
      const useDub = preferredAudio ? preferredAudio === 'Dub' : pref.get('anime.dub') === 'true';
      if (preferredAudio || pref.get('anime.dub') !== null) animeDubWanted = useDub;
      const pick = () => {
        if (animeDubWanted) {
          const dub = sources.find((s) => s.audio === 'Dub');
          if (dub) return dub;
        }
        return sources.find((s) => s.audio === 'Sub') || sources[0];
      };
      const loadHls = (source) => {
        const video = el('video', { className: 'anime-video', controls: true, playsInline: true,
          preload: 'metadata', title: a.title + ' episode ' + ep.number });
        $('anime-frame').replaceChildren(video);
        video.addEventListener('play', () => rpcAnime(true));
        video.addEventListener('pause', () => rpcAnime(false));
        video.addEventListener('ended', () => rpcAnime(false));
        const tracks = Array.isArray(source.subtitles)
          ? source.subtitles.filter((track) => track && animeStreamUrl(track.url)) : [];
        tracks.forEach((track) => video.append(el('track', { kind: 'subtitles', src: track.url,
          srclang: track.lang || 'und', label: track.label || 'Subtitles' })));
        const subtitle = $('anime-subtitle');
        const english = tracks.findIndex((track) => /^en/i.test(track.lang || '')
          || /^english/i.test(track.label || ''));
        subtitle.replaceChildren(el('option', { value: '', textContent: 'Off' }),
          ...tracks.map((track, i) => el('option', { value: String(i),
            textContent: track.label || track.lang || 'Subtitles' })));
        subtitle.disabled = !tracks.length;
        subtitle.value = english >= 0 ? String(english) : '';
        const syncSubtitles = () => {
          [...video.textTracks].forEach((track, i) => {
            track.mode = String(i) === subtitle.value ? 'showing' : 'disabled';
          });
        };
        subtitle.onchange = syncSubtitles;
        syncSubtitles();
        const quality = $('anime-quality');
        quality.replaceChildren(el('option', { value: '-1', textContent: 'Auto' }));
        quality.disabled = true;
        quality.onchange = null;
        $('anime-hls-controls').hidden = false;
        if (window.Hls && window.Hls.isSupported()) {
          const hls = new window.Hls({ enableWorker: true });
          animeHls = hls;
          hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
            const levels = hls.levels || [];
            quality.replaceChildren(el('option', { value: '-1', textContent: 'Auto' }),
              ...levels.map((level, i) => el('option', { value: String(i), textContent: animeQualityLabel(level) })));
            quality.disabled = levels.length < 2;
            // Apply saved quality preference
            const savedQuality = pref.get('anime.quality') || '-1';
            // Only use saved quality if it exists in the available levels
            const useQuality = levels.some((_, i) => String(i) === savedQuality) ? savedQuality : '-1';
            quality.value = useQuality;
            if (useQuality !== '-1') hls.currentLevel = Number(useQuality);
            quality.onchange = () => { hls.currentLevel = Number(quality.value); };
            syncSubtitles();
            video.play().catch(() => { /* browsers may wait for a second tap */ });
          });
          hls.on(window.Hls.Events.ERROR, (_, data) => {
            if (data && data.fatal) $('anime-status').textContent = 'This stream stopped. Try another episode or source.';
          });
          hls.attachMedia(video);
          hls.loadSource(source.url);
        } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
          video.src = source.url;
          video.play().catch(() => { /* autoplay may be blocked */ });
        } else {
          $('anime-hls-controls').hidden = true;
          $('anime-status').textContent = 'This browser cannot play HLS video.';
          return false;
        }
        return true;
      };
      const load = (source) => {
        if (source.audio === 'Dub') animeDubWanted = true;
        else if (source.audio === 'Sub') animeDubWanted = false;
        animeStopHls();
        $('anime-hls-controls').hidden = true;
        if (!loadHls(source)) return;
        $('anime-source').textContent = `${source.fansub || 'KickAssAnime'}`
          + `${source.audio ? ' \u00b7 ' + source.audio : ''} \u00b7 HLS`;
        $('anime-sources').replaceChildren(...sources.map((candidate) => {
          const label = candidate.audio || candidate.fansub || 'Player';
          const button = el('button', { type: 'button', className: 'ghost sm', textContent: label });
          button.setAttribute('aria-pressed', candidate === source ? 'true' : 'false');
          button.addEventListener('click', () => load(candidate));
          return button;
        }));
        $('anime-player').hidden = false;
        animeRemember(a, ep);
        animePaintProgress();
        [...$('anime-episodes').children].forEach((b) => b.classList.toggle('playing', b.dataset.number === String(ep.number)));
        $('anime-status').textContent = '';
        $('anime-player').scrollIntoView({ block: 'nearest' });
      };
      load(pick());
    } catch (err) { animeFail(err); }
  }

  async function animeFindDub() {
    if (!animeCurrent) return;
    const query = String(animeCurrent.title || '').replace(/\s*\(Dub\)\s*$/i, '').trim();
    if (!query) return;
    if (String(animeCurrent.session || '').startsWith('aw-')) {
      const ep = animeEpisode || animeStartEpisode(animeCurrent);
      if (!ep) { $('anime-status').textContent = 'No episodes yet.'; return; }
      await animePlay(animeCurrent, ep, 'Dub');
      return;
    }
    $('anime-status').textContent = 'Looking for an English dub…';
    try {
      const d = await api('/anime/search?q=' + encodeURIComponent(query));
      const dub = (d.results || []).find((r) => String(r.type || '').toLowerCase() === 'dub');
      if (!dub) { $('anime-status').textContent = 'No English dub found for this title.'; return; }
      await animeOpen(dub);
    } catch (err) { animeFail(err); }
  }
  $('anime-dub').addEventListener('click', animeFindDub);

  // Eden asked for an episode (chat reply or voice): open the Anime page and start it.
  const ANIME_SLUG = /^[a-z0-9][a-z0-9-]{1,299}$/;
  function animeFromEden(m) {
    const ok = m && ANIME_SLUG.test(m.session || '') && ANIME_SLUG.test(m.episode_session || '') && Number(m.number) > 0;
    if (!ok || $('anime-tab-top').hidden) return;
    switchTab('anime');
    animeOpen({ session: m.session, title: String(m.title || '').slice(0, 200) }, false,
      { session: m.episode_session, number: Number(m.number) });
  }

  // ---------- manga tab: catalogue, chapters, and a simple vertical reader
  let mangaReady = false, mangaBusy = false;
  let mangaCurrent = null, mangaChapters = [], mangaChapter = null, mangaQuery = '';
  let mangaView = 'recent', mangaBookmarks = [], mangaBookmarkSlugs = new Set(), mangaHistory = [], mangaSignedIn = false;
  let mangaRecentCount = 0;
  let mangaAutoRaf = 0, mangaAutoLast = 0, mangaAutoOn = false, mangaAutoStall = 0;
  let mangaSuggestTimer = 0, mangaSuggestSeq = 0, mangaSuggestRows = [];
  const MANGA_SLUG = /^[a-z0-9][a-z0-9-]{1,180}$/;
  const MANGA_CH_SLUG = /^[a-z0-9][a-z0-9-]{1,220}$/;

  function mangaFail(err) {
    const text = err.status === 429 ? 'Too many requests. Wait a moment.' : (err.message || 'Could not load manga.');
    $('manga-status').textContent = text;
    const account = $('manga-account');
    if (account && !account.hidden) $('manga-account-status').textContent = text;
  }

  function mangaCard(m, newCount = 0) {
    const card = el('button', { type: 'button', className: 'manga-item' });
    card.dataset.slug = m.slug || '';
    const cover = el('div', { className: 'manga-item-cover' });
    if (typeof m.cover === 'string' && m.cover.startsWith('/api/manga/image?u=')) {
      const img = el('img', { src: m.cover, alt: '', loading: 'lazy', decoding: 'async' });
      img.addEventListener('error', () => { img.remove(); if (!cover.firstChild) cover.append(ico('book')); });
      cover.append(img);
    } else cover.append(ico('book'));
    if (newCount > 0) cover.append(el('span', { className: 'manga-item-new', textContent: '+' + newCount }));
    const body = el('div', { className: 'manga-item-body' },
      el('strong', { className: 'manga-item-title', textContent: String(m.title || m.slug || 'Manga').slice(0, 200) }));
    const latest = m.latest_title || m.latest_chapter || '';
    if (newCount > 0) {
      body.append(el('span', { className: 'manga-item-meta',
        textContent: `${newCount} new chapter${newCount === 1 ? '' : 's'}` }));
    } else if (latest) {
      body.append(el('span', { className: 'manga-item-meta',
        textContent: 'Latest: ' + String(latest).slice(0, 120) }));
    }
    if (m.reason) body.append(el('span', { className: 'manga-item-meta', textContent: String(m.reason).slice(0, 160) }));
    const ago = timeAgo(m.latest_at || m.added_at);
    if (ago) body.append(el('span', { className: 'manga-item-time', textContent: ago }));
    card.append(cover, body);
    card.addEventListener('click', () => mangaOpen(m.slug));
    return card;
  }

  function mangaHistoryCard(h) {
    const card = el('button', { type: 'button', className: 'manga-history-item' });
    const cover = el('div', { className: 'manga-history-cover' });
    if (typeof h.cover === 'string' && h.cover.startsWith('/api/manga/image?u=')) {
      cover.append(el('img', { src: h.cover, alt: '', loading: 'lazy' }));
    } else cover.append(ico('book'));
    const text = el('div', { className: 'manga-history-text' },
      el('strong', { textContent: String(h.title || h.slug || 'Manga').slice(0, 200) }),
      el('span', { textContent: String(h.chapter_title || h.chapter || 'Continue reading').slice(0, 120) }));
    card.append(cover, text);
    card.addEventListener('click', () => mangaOpen(h.slug, h.chapter));
    return card;
  }

  function mangaPaintRecentRead() {
    const shelf = $('manga-recent-read'), row = $('manga-recent-read-row');
    if (!shelf || !row) return;
    const show = mangaView === 'recent' && !mangaQuery && $('manga-detail').hidden
      && $('manga-reader').hidden && mangaHistory.length > 0;
    shelf.hidden = !show;
    if (!show) { row.replaceChildren(); return; }
    row.replaceChildren(...mangaHistory.slice(0, 8).map(mangaHistoryCard));
  }

  function mangaPaintContinue() {
    const btn = $('manga-continue-btn'); if (!btn) return;
    const saved = mangaCurrent && mangaHistory.find((h) => h.slug === mangaCurrent.slug);
    const chapter = saved && saved.chapter;
    const available = !!(chapter && MANGA_CH_SLUG.test(chapter) && mangaChapters.some((c) => c.slug === chapter));
    btn.hidden = !available;
    if (available) { btn.textContent = 'Continue reading'; btn.dataset.chapter = chapter; }
    else delete btn.dataset.chapter;
  }

  function mangaNoteRead(slug, chapter, chapterTitle, title, cover) {
    const now = Date.now() / 1000;
    const old = mangaHistory.find((h) => h.slug === slug);
    if (old) {
      old.chapter = chapter;
      old.chapter_title = chapterTitle;
      old.read_at = now;
      if (title) old.title = title;
      if (cover) old.cover = cover;
    } else {
      mangaHistory.unshift({ slug, title, cover, chapter, chapter_title: chapterTitle, read_at: now });
    }
    mangaHistory.sort((a, b) => (Number(b.read_at) || 0) - (Number(a.read_at) || 0));
    mangaHistory = mangaHistory.slice(0, 12);

    const bookmark = mangaBookmarks.find((b) => b.slug === slug);
    if (bookmark) {
      bookmark.seen_chapter = chapter;
      const currentTitle = !!(mangaCurrent && mangaCurrent.slug === slug);
      const latest = currentTitle ? mangaChapters.findIndex((c) => c.slug === bookmark.latest_chapter) : -1;
      const at = currentTitle ? mangaChapters.findIndex((c) => c.slug === chapter) : -1;
      bookmark.new = latest > at && at >= 0 ? latest - at : 0;
    }
    mangaPaintNewBadge(mangaBookmarks.reduce((n, b) => n + (Number(b.new) || 0), 0));
    paintMangaWidget();
    mangaPaintContinue();
    mangaPaintRecentRead();
  }

  async function mangaLoadHistory() {
    if (!homeAllowed('manga')) return;
    try {
      const d = await api('/manga/history');
      mangaHistory = Array.isArray(d.history) ? d.history : [];
    } catch (_) { mangaHistory = []; }
    mangaPaintRecentRead();
    mangaPaintContinue();
  }

  async function mangaLoadAccount() {
    const row = document.querySelector('.set-row.manga-settings');
    if (!homeAllowed('manga')) { if (row) row.hidden = true; return; }
    if (row) row.hidden = false;
    $('manga-account').hidden = false;
    try {
      const d = await api('/manga/account');
      mangaSignedIn = !!d.signed_in;
      mangaPaintAccount();
    } catch (_) { mangaPaintAccount(); }
  }

  // ---- Account settings ----
  async function loadAccount() {
    try {
      const d = await api('/account');
      paintAccountInfo(d.user);
      paintApiKeys(d.api_keys);
      paintVerificationKeys(d.account_keys);
      setupVerificationKeyForm();
      setupApplyKeyForm();
      // Show generate key button only for creator/owner
      const vkeyAdd = $('vkey-add');
      if (vkeyAdd) vkeyAdd.hidden = d.user.role !== 'creator' && d.user.role !== 'owner';
      const vkeyNote = $('verification-key-note');
      if (vkeyNote) vkeyNote.hidden = d.user.role === 'creator' || d.user.role === 'owner';
    } catch (e) {
      toast('Failed to load account: ' + e.message);
    }
  }

  async function loadSerialKeyInfo() {
    try {
      const d = await api('/account/serial-key');
      paintSerialKeyInfo(d);
    } catch (e) {
      console.warn('Failed to load serial key info:', e);
    }
  }

  // ---- AI Providers section ----
  async function loadAIProvidersStatus() {
    try {
      const d = await api('/account/ai-providers');
      paintAIProvidersStatus(d.providers);
    } catch (e) {
      console.warn('Failed to load AI providers status:', e);
    }
  }

  function paintAIProvidersStatus(providers) {
    const container = $('ai-providers-status');
    if (!container) return;
    container.replaceChildren();

    if (!providers || !providers.length) {
      container.append(el('p', { className: 'muted small', textContent: 'No AI providers configured.' }));
      return;
    }

    for (const p of providers) {
      const item = el('div', { className: 'ai-provider-item' });

      // Status indicator
      let statusClass = 'status-unknown';
      let statusText = 'Unknown';
      if (p.configured) {
        if (p.cooldown_s > 0) {
          statusClass = 'status-degraded';
          statusText = `Degraded (cooldown: ${p.cooldown_s}s)`;
        } else if (p.fail > 0 && p.ok === 0) {
          statusClass = 'status-down';
          statusText = 'Down';
        } else {
          statusClass = 'status-ok';
          statusText = 'Functioning';
        }
      } else {
        statusClass = 'status-not-configured';
        statusText = 'Not configured';
      }

      const statusDot = el('span', { className: `ai-status-dot ${statusClass}` });
      const providerName = el('strong', { textContent: p.name.toUpperCase() });
      const statusLabel = el('span', { className: 'muted small', textContent: ` — ${statusText}` });

      // Token usage
      const tokenInfo = el('div', { className: 'ai-token-info muted small' });
      if (p.in_tokens > 0 || p.out_tokens > 0) {
        tokenInfo.textContent = `Tokens: ${p.in_tokens.toLocaleString()} in / ${p.out_tokens.toLocaleString()} out`;
      } else {
        tokenInfo.textContent = 'No token usage yet';
      }

      // Rate limit info
      let rateLimitText = '';
      if (p.rate_limit_per_min > 0) {
        rateLimitText = ` | Rate limit: ${p.rate_limit_per_min}/min`;
        if (p.rate_limited > 0) {
          rateLimitText += ` (hit ${p.rate_limited} time${p.rate_limited !== 1 ? 's' : ''})`;
        }
      }
      const rateLimitInfo = el('div', { className: 'muted small', textContent: rateLimitText });

      // Last error
      let errorInfo = null;
      if (p.last_error) {
        errorInfo = el('div', { className: 'ai-last-error small', textContent: `Last error: ${p.last_error}` });
      }

      const left = el('div', { className: 'ai-provider-left' }, [statusDot, providerName, statusLabel]);
      const right = el('div', { className: 'ai-provider-right' }, [tokenInfo, rateLimitInfo]);
      if (errorInfo) right.append(errorInfo);

      item.append(left, right);
      container.append(item);
    }
  }

  function setupAIApiKeyForm() {
    const form = document.querySelector('#tab-settings .settings-pane[data-settings-pane="ai"] .api-key-form');
    const addBtn = $('ai-api-key-add');
    const saveBtn = $('ai-api-key-save');
    const cancelBtn = $('ai-api-key-cancel');
    const testBtn = $('ai-api-key-test');
    const providerSel = $('ai-api-key-provider');
    const valueInput = $('ai-api-key-value');
    const msg = $('ai-api-key-msg');

    if (addBtn) {
      addBtn.addEventListener('click', () => {
        form.hidden = false;
        addBtn.hidden = true;
        providerSel.value = 'gemini';
        valueInput.value = '';
        msg.textContent = '';
      });
    }
    if (cancelBtn) {
      cancelBtn.addEventListener('click', () => {
        form.hidden = true;
        addBtn.hidden = false;
      });
    }
    if (testBtn) {
      testBtn.addEventListener('click', async () => {
        const provider = providerSel.value;
        const key = valueInput.value.trim();
        if (!key) { msg.textContent = 'Enter a key first.'; msg.className = 'muted small'; return; }
        msg.textContent = 'Testing...';
        msg.className = 'muted small';
        testBtn.disabled = true;
        try {
          const r = await api('/account/test-connection', { method: 'POST', body: { provider } });
          msg.textContent = r.ok ? 'Connection successful!' : 'Failed: ' + (r.error || 'Unknown error');
          msg.className = r.ok ? 'muted small' : 'small';
        } catch (e) {
          msg.textContent = 'Error: ' + e.message;
          msg.className = 'small';
        } finally {
          testBtn.disabled = false;
        }
      });
    }
    if (saveBtn) {
      saveBtn.addEventListener('click', async () => {
        const provider = providerSel.value;
        const key = valueInput.value.trim();
        if (!key) { msg.textContent = 'Enter a key first.'; msg.className = 'small'; return; }
        msg.textContent = 'Saving...';
        msg.className = 'muted small';
        saveBtn.disabled = true;
        try {
          await api('/account/api-key', { method: 'POST', body: { provider, key } });
          msg.textContent = 'Key saved!';
          msg.className = 'muted small';
          form.hidden = true;
          addBtn.hidden = false;
          loadAIProvidersStatus(); // Refresh the status
        } catch (e) {
          msg.textContent = 'Error: ' + e.message;
          msg.className = 'small';
        } finally {
          saveBtn.disabled = false;
        }
      });
    }
  }

  function paintSerialKeyInfo(data) {
    const container = $('serial-key-info');
    if (!container) return;
    container.replaceChildren();

    const idRow = data.install_id ? el('div', { className: 'serial-install-id' }, [
      el('strong', { textContent: 'Your install ID: ' }),
      el('code', { textContent: data.install_id }),
      el('button', { type: 'button', className: 'ghost sm', textContent: 'Copy', onclick: (ev) => {
        const b = ev.currentTarget;
        navigator.clipboard.writeText(data.install_id).then(() => { b.textContent = 'Copied'; }, () => { b.textContent = 'Select and copy it'; });
      } })
    ]) : null;

    if (!data.verified) {
      container.append(
        el('p', { className: 'muted small', textContent: 'This installation is not activated yet. Send your install ID to get a key, then enter it here.' }),
        ...(idRow ? [idRow] : []),
        el('button', {
          type: 'button',
          className: 'anime-cta primary sm',
          textContent: 'Enter Key',
          onclick: () => openSerialKeyModal()
        })
      );
      return;
    }

    // Serial key is verified - show info and upgrade button
    const tierLabels = {
      basic: 'Basic',
      standard: 'Standard',
      premium: 'Premium',
      beta: 'Beta Tester',
      developer: 'Developer',
      admin: 'Admin',
      custom: 'Custom'
    };
    const tier = data.serial_tier || 'unknown';
    const features = data.serial_features || [];
    const expiresAt = data.serial_expires_at;
    const verifiedAt = data.serial_verified_at;

    const infoDiv = el('div', { className: 'serial-key-details' });

    // Tier badge
    const tierBadge = el('span', {
      className: 'serial-tier-badge',
      textContent: tierLabels[tier] || tier
    });

    // Features
    const featuresDiv = el('div', { className: 'serial-features' });
    const featuresLabel = el('strong', { textContent: 'Features: ' });
    const featuresList = el('span', { textContent: features.join(', ') || 'None' });
    featuresDiv.append(featuresLabel, featuresList);

    // Expiry
    let expiryText = 'Never expires';
    if (expiresAt) {
      const date = new Date(expiresAt * 1000);
      expiryText = 'Expires: ' + date.toLocaleDateString() + ' ' + date.toLocaleTimeString();
    }
    const expiryDiv = el('div', { className: 'muted small', textContent: expiryText });

    // Verified date
    let verifiedText = '';
    if (verifiedAt) {
      const date = new Date(verifiedAt * 1000);
      verifiedText = 'Verified: ' + date.toLocaleDateString() + ' ' + date.toLocaleTimeString();
    }
    const verifiedDiv = el('div', { className: 'muted small', textContent: verifiedText });

    // Upgrade button
    const upgradeBtn = el('button', {
      type: 'button',
      className: 'ghost sm',
      textContent: 'Upgrade Serial Key',
      onclick: () => openSerialKeyModal()
    });

    infoDiv.append(tierBadge, featuresDiv, expiryDiv, verifiedDiv);
    if (idRow) infoDiv.append(idRow);
    infoDiv.append(upgradeBtn);
    container.append(infoDiv);
  }

  function openSerialKeyModal() {
    // Create a modal for entering a new serial key
    const modal = el('div', { className: 'modal-overlay' }, [
      el('div', { className: 'modal glass' }, [
        el('header', { className: 'modal-head' }, [
          el('h3', { textContent: 'Verify / Upgrade Serial Key' }),
          el('button', { type: 'button', className: 'icon-btn ghost', ariaLabel: 'Close', onclick: () => modal.remove() }, ico('x'))
        ]),
        el('div', { className: 'modal-body' }, [
          el('p', { className: 'muted small', textContent: 'Paste the key you were sent for this installation. You only need to do this once; Eden remembers it.' }),
          el('label', {}, [
            el('span', { textContent: 'Serial Key' }),
            el('input', { type: 'text', id: 'modal-serial-key', placeholder: 'EDN1.…', autocomplete: 'off' })
          ]),
          el('p', { id: 'modal-serial-msg', className: 'muted small', hidden: true }),
        ]),
        el('footer', { className: 'modal-foot' }, [
          el('button', { type: 'button', className: 'ghost', onclick: () => modal.remove() }, 'Cancel'),
          el('button', { type: 'button', className: 'anime-cta primary', onclick: () => submitSerialKey() }, 'Verify Key')
        ])
      ])
    ]);
    document.body.append(modal);
    // Focus the input
    setTimeout(() => { const inp = $('modal-serial-key'); if (inp) inp.focus(); }, 50);
  }

  async function submitSerialKey() {
    const key = $('modal-serial-key')?.value?.trim();
    const msgEl = $('modal-serial-msg');
    if (!key) {
      if (msgEl) { msgEl.textContent = 'Please enter a serial key.'; msgEl.hidden = false; msgEl.className = 'muted small bad'; }
      return;
    }
    const btn = document.querySelector('.modal-foot .anime-cta.primary');
    if (btn) { btn.disabled = true; btn.textContent = 'Verifying...'; }
    if (msgEl) { msgEl.hidden = true; }

    try {
      const d = await api('/account/verify-serial-key', { method: 'POST', body: { key } });
      if (msgEl) { msgEl.textContent = 'Success! ' + d.tier + ' tier verified.'; msgEl.hidden = false; msgEl.className = 'muted small ok'; }
      setTimeout(() => {
        document.querySelector('.modal-overlay')?.remove();
        loadSerialKeyInfo();
        // Refresh /me to update feature flags
        boot();
      }, 1500);
    } catch (e) {
      if (msgEl) { msgEl.textContent = e.message; msgEl.hidden = false; msgEl.className = 'muted small bad'; }
      if (btn) { btn.disabled = false; btn.textContent = 'Verify Key'; }
    }
  }

  function paintAccountInfo(user) {
    const box = $('account-info');
    if (!box) return;
    const roleLabels = { creator: 'Creator (original developer)', owner: 'Owner (self-hosted)', family: 'Family member', guest: 'Guest' };
    box.replaceChildren();
    const strong1 = el('strong', { textContent: 'Username:' });
    const text1 = document.createTextNode(' ');
    const nameSpan = el('span', { textContent: user.name });
    const sep1 = document.createTextNode(' | ');
    const strong2 = el('strong', { textContent: 'Role:' });
    const text2 = document.createTextNode(' ');
    const roleSpan = el('span', { textContent: roleLabels[user.role] || user.role });
    const sep2 = document.createTextNode(' | ');
    const strong3 = el('strong', { textContent: 'Display name:' });
    const text3 = document.createTextNode(' ');
    const displaySpan = el('span', { textContent: user.display_name || user.name });
    box.append(strong1, text1, nameSpan, sep1, strong2, text2, roleSpan, sep2, strong3, text3, displaySpan);
  }

  function paintApiKeys(providers) {
    const list = $('ai-api-keys-list');
    if (!list) return;
    list.replaceChildren();
    if (!providers.length) {
      list.append(el('p', { className: 'muted small', textContent: 'No API keys saved.' }));
      return;
    }
    for (const p of providers) {
      const item = el('div', { className: 'api-key-item' });
      const providerSpan = el('span', { className: 'api-key-provider', textContent: p });
      const testBtn = el('button', { type: 'button', className: 'ghost sm api-key-test', textContent: 'Test' });
      testBtn.dataset.provider = p;
      const deleteBtn = el('button', { type: 'button', className: 'ghost sm danger api-key-delete', textContent: 'Delete' });
      deleteBtn.dataset.provider = p;
      item.append(providerSpan, testBtn, deleteBtn);
      list.append(item);
    }
    // Add event listeners
    list.querySelectorAll('.api-key-test').forEach(btn => {
      btn.addEventListener('click', () => testApiKey(btn.dataset.provider));
    });
    list.querySelectorAll('.api-key-delete').forEach(btn => {
      btn.addEventListener('click', () => deleteApiKey(btn.dataset.provider));
    });
  }

  function paintVerificationKeys(keys) {
    const list = $('verification-keys-list');
    if (!list) return;
    list.replaceChildren();
    if (!keys.length) {
      list.append(el('p', { className: 'muted small', textContent: 'No verification keys generated.' }));
      return;
    }
    for (const k of keys) {
      const item = el('div', { className: 'vkey-item' });
      const meta = el('div', { className: 'vkey-meta' });
      const features = Array.isArray(k.features) ? k.features.join(', ') : '—';
      const used = k.used_at ? 'Used' : (k.expires_at && k.expires_at < Date.now() / 1000 ? 'Expired' : 'Valid');
      const codeEl = el('code', { textContent: k.key.slice(0, 8) + '...' + k.key.slice(-8) });
      const featuresSpan = el('span', { className: 'muted small', textContent: 'Features: ' + features });
      const usedSpan = el('span', { className: 'muted small', textContent: used });
      meta.append(codeEl, featuresSpan, usedSpan);
      item.append(meta);
      list.append(item);
    }
  }

  function setupVerificationKeyForm() {
    const form = document.querySelector('.verification-key-form');
    const addBtn = $('vkey-add');
    const genBtn = $('vkey-generate');
    const cancelBtn = $('vkey-cancel');
    const featuresInput = $('vkey-features');
    const expiresInput = $('vkey-expires');
    const msg = $('vkey-msg');
    const result = $('vkey-result');
    const valueInput = $('vkey-value');
    const copyBtn = $('vkey-copy');

    if (addBtn) {
      addBtn.addEventListener('click', () => {
        form.hidden = false;
        addBtn.hidden = true;
        featuresInput.value = '';
        expiresInput.value = '30';
        msg.textContent = '';
        result.hidden = true;
      });
    }
    if (cancelBtn) {
      cancelBtn.addEventListener('click', () => {
        form.hidden = true;
        addBtn.hidden = false;
        result.hidden = true;
      });
    }
    if (genBtn) {
      genBtn.addEventListener('click', async () => {
        const features = featuresInput.value.split(',').map(s => s.trim()).filter(Boolean);
        const expires = parseInt(expiresInput.value, 10) || 30;
        msg.textContent = 'Generating...';
        msg.className = 'muted small';
        genBtn.disabled = true;
        try {
          const r = await api('/account/generate-key', { method: 'POST', body: { features, expires_days: expires } });
          valueInput.value = r.key;
          result.hidden = false;
          msg.textContent = 'Key generated! Copy it now.';
          msg.className = 'muted small';
        } catch (e) {
          msg.textContent = 'Error: ' + e.message;
          msg.className = 'small';
        } finally {
          genBtn.disabled = false;
        }
      });
    }
    if (copyBtn) {
      copyBtn.addEventListener('click', async () => {
        await navigator.clipboard.writeText(valueInput.value);
        copyBtn.textContent = 'Copied!';
        setTimeout(() => copyBtn.textContent = 'Copy', 2000);
      });
    }
  }

  function setupApplyKeyForm() {
    const applyBtn = $('vkey-apply-btn');
    const input = $('vkey-apply');
    const msg = $('vkey-apply-msg');

    if (applyBtn) {
      applyBtn.addEventListener('click', async () => {
        const key = input.value.trim();
        if (!key) { msg.textContent = 'Enter a key first.'; msg.className = 'small'; return; }
        msg.textContent = 'Applying...';
        msg.className = 'muted small';
        applyBtn.disabled = true;
        try {
          const r = await api('/account/verify-key', { method: 'POST', body: { key } });
          msg.textContent = 'Key applied! Features unlocked: ' + (r.features || []).join(', ');
          msg.className = 'muted small';
          input.value = '';
          loadAccount(); // Refresh
        } catch (e) {
          msg.textContent = 'Error: ' + e.message;
          msg.className = 'small';
        } finally {
          applyBtn.disabled = false;
        }
      });
    }
  }

  async function testApiKey(provider) {
    const btn = document.querySelector(`.api-key-test[data-provider="${provider}"]`);
    if (!btn) return;
    const original = btn.textContent;
    btn.textContent = 'Testing...';
    btn.disabled = true;
    try {
      const r = await api('/account/test-connection', { method: 'POST', body: { provider } });
      toast(r.ok ? 'Connection successful!' : 'Failed: ' + (r.error || 'Unknown error'));
    } catch (e) {
      toast('Error: ' + e.message);
    } finally {
      btn.textContent = original;
      btn.disabled = false;
    }
  }

  async function deleteApiKey(provider) {
    if (!confirm('Delete the ' + provider + ' API key?')) return;
    try {
      await api('/account/api-key/' + encodeURIComponent(provider), { method: 'DELETE' });
      toast('Key deleted');
      loadAccount();
    } catch (e) {
      toast('Error: ' + e.message);
    }
  }

  function mangaSyncBack() {
    const show = !$('manga-reader').hidden || !$('manga-detail').hidden || !!mangaQuery;
    $('manga-top-back').hidden = !show;
  }

  function mangaGoBack() {
    if (!$('manga-reader').hidden) { mangaAutoStop(); $('manga-reader').hidden = true; mangaShowDetail(); return; }
    if (!$('manga-detail').hidden) { mangaAutoStop(); mangaShowList(); return; }
    if (mangaQuery) { mangaQuery = ''; $('manga-search').value = ''; mangaResults(''); }
  }

  function mangaPaintViewButtons() {
    for (const view of ['recent', 'recommended', 'bookmarks']) {
      const btn = $('manga-view-' + view); if (!btn) continue;
      btn.classList.toggle('is-on', mangaView === view);
      btn.setAttribute('aria-selected', String(mangaView === view));
    }
    mangaPaintRecentRead();
  }

  function mangaPaintCounts() {
    const recent = $('manga-recent-count'), marks = $('manga-bookmark-count');
    if (recent) { recent.hidden = !mangaRecentCount; recent.textContent = mangaRecentCount ? String(mangaRecentCount) : ''; }
    if (marks) { marks.hidden = !mangaBookmarks.length; marks.textContent = mangaBookmarks.length ? String(mangaBookmarks.length) : ''; }
  }

  function mangaSuggestHide() {
    clearTimeout(mangaSuggestTimer); mangaSuggestTimer = 0;
    const box = $('manga-suggest'); if (!box) return;
    box.hidden = true; box.replaceChildren(); mangaSuggestRows = [];
  }

  function mangaSuggestPick(slug) {
    mangaSuggestHide();
    if (slug) mangaOpen(slug);
  }

  function mangaPaintSuggest(query, rows) {
    const box = $('manga-suggest'); if (!box) return;
    mangaSuggestRows = rows;
    if (!rows.length) { box.hidden = true; box.replaceChildren(); return; }
    const items = rows.slice(0, 7).map((m, i) => {
      const b = el('button', { type: 'button', className: 'manga-suggest-item', role: 'option' });
      b.dataset.slug = m.slug || '';
      const cover = el('div', { className: 'manga-suggest-cover' });
      if (typeof m.cover === 'string' && m.cover.startsWith('/api/manga/image?u=')) {
        cover.append(el('img', { src: m.cover, alt: '', loading: 'lazy' }));
      } else cover.append(ico('book'));
      b.append(cover, el('span', { className: 'manga-suggest-title',
        textContent: String(m.title || m.slug || 'Manga').slice(0, 160) }));
      b.addEventListener('click', () => mangaSuggestPick(m.slug));
      b.addEventListener('mousedown', (e) => e.preventDefault());   // keep focus so blur does not race the click
      return b;
    });
    const all = el('button', { type: 'button', className: 'manga-suggest-item manga-suggest-all', role: 'option',
      textContent: 'See all results for \u201c' + query.slice(0, 60) + '\u201d' });
    all.addEventListener('mousedown', (e) => e.preventDefault());
    all.addEventListener('click', () => { mangaSuggestHide(); mangaResults(query); });
    box.replaceChildren(...items, all);
    box.hidden = false;
  }

  async function mangaLoadSuggest(query) {
    const q = (query || '').trim();
    if (q.length < 2) { mangaSuggestHide(); return; }
    const seq = ++mangaSuggestSeq;
    try {
      const d = await api('/manga/search?q=' + encodeURIComponent(q));
      if (seq !== mangaSuggestSeq || $('manga-search').value.trim() !== q) return;
      mangaPaintSuggest(q, Array.isArray(d.results) ? d.results : []);
    } catch (_) {
      if (seq === mangaSuggestSeq) mangaSuggestHide();
    }
  }

  function mangaSuggestTyping() {
    clearTimeout(mangaSuggestTimer);
    const q = $('manga-search').value.trim();
    if (q.length < 2) { mangaSuggestHide(); return; }
    mangaSuggestTimer = setTimeout(() => mangaLoadSuggest(q), 220);
  }

  function mangaPaintNewBadge(n) {
    for (const id of ['manga-new-badge', 'manga-tab-badge']) {
      const badge = $(id); if (!badge) continue;
      badge.hidden = !n;
      badge.textContent = n ? String(n) : '';
    }
  }

  function mangaPaintBookmarkToggle() {
    const slug = mangaCurrent && mangaCurrent.slug;
    const on = !!(slug && mangaBookmarkSlugs.has(slug));
    const btn = $('manga-bookmark-toggle');
    btn.textContent = on ? '★ In bookmarks' : '☆ Add to bookmarks';
    btn.dataset.on = on ? '1' : '';
  }

  function mangaPaintAccount() {
    $('manga-login-form').hidden = mangaSignedIn;
    $('manga-account-actions').hidden = !mangaSignedIn;
    $('manga-account-status').textContent = mangaSignedIn
      ? 'Signed in to mgeko. Import your saved bookmarks anytime.'
      : 'Sign in with your mgeko account to import your saved bookmarks. Eden never shows your password.';
  }

  async function mangaLoadBookmarkSlugs() {
    try {
      const d = await api('/manga/bookmarks');
      mangaBookmarks = Array.isArray(d.bookmarks) ? d.bookmarks : [];
    } catch (_) { mangaBookmarks = []; }
    mangaBookmarkSlugs = new Set(mangaBookmarks.map((b) => b.slug));
  }

  async function mangaLoadBookmarks(refresh) {
    mangaBusy = true;
    if (!mangaBookmarks.length) $('manga-status').textContent = 'Checking your bookmarks...';
    try {
      const d = await api('/manga/releases' + (refresh ? '?refresh=1' : ''));
      mangaBookmarks = Array.isArray(d.bookmarks) ? d.bookmarks : [];
      mangaBookmarkSlugs = new Set(mangaBookmarks.map((b) => b.slug));
      mangaSignedIn = !!d.signed_in;
      if (mangaView === 'bookmarks') {
        $('manga-results').replaceChildren(...mangaBookmarks.map((b) => mangaCard(b, b.new || 0)));
        $('manga-list-head').querySelector('h3').textContent = 'Bookmarks';
        $('manga-list-head').querySelector('.manga-kicker').textContent = 'Following';
        mangaShowList();
      }
      mangaPaintNewBadge(d.total_new || 0);
      mangaPaintCounts();
      mangaPaintAccount();
      paintMangaWidget();
      $('manga-status').textContent = mangaBookmarks.length
        ? '' : 'No bookmarks yet. Sign in to import from mgeko, or add one from a title page.';
    } catch (err) { mangaFail(err); }
    finally { mangaBusy = false; }
  }

  async function mangaLoadRecommended(refresh) {
    mangaBusy = true;
    if (!mangaViewCache.recommended) $('manga-status').textContent = 'Thinking about what you might like...';
    try {
      const d = await api('/manga/recommend', { method: 'POST', body: { refresh: !!refresh } });
      const rows = Array.isArray(d.results) ? d.results : [];
      mangaViewCache.recommended = { rows, personal: !!d.personal };
      if (rows.length) mangaPicksAt = Date.now();
      if (mangaView === 'recommended') {
        $('manga-results').replaceChildren(...rows.map(mangaCard));
        $('manga-list-head').querySelector('h3').textContent = 'Recommended';
        $('manga-list-head').querySelector('.manga-kicker').textContent = d.personal ? 'For you' : 'Popular';
        mangaShowList();
      }
      $('manga-status').textContent = rows.length ? '' : 'No picks yet. Add a few bookmarks so Eden gets to know your taste.';
    } catch (err) { mangaFail(err); }
    finally { mangaBusy = false; }
  }

  // The last list shown for each view. Switching tabs paints this straight away, then refreshes it in the background,
  // so the old tab's list never sits there while the new one loads.
  const mangaViewCache = { recent: null, recommended: null };
  const MANGA_PICKS_FRESH_MS = 10 * 60 * 1000;   // recommendations are kept for 10 minutes, then Eden thinks again
  let mangaPicksAt = 0;
  const MANGA_HEADS = { recent: ['Recently Updated', 'Catalogue'], bookmarks: ['Bookmarks', 'Following'] };
  function mangaPaintView(view) {
    let rows = null, head = MANGA_HEADS[view];
    if (view === 'bookmarks') rows = mangaBookmarks.length ? mangaBookmarks : null;
    else if (view === 'recommended' && mangaViewCache.recommended) {
      rows = mangaViewCache.recommended.rows; head = ['Recommended', mangaViewCache.recommended.personal ? 'For you' : 'Popular'];
    } else if (view === 'recent') rows = mangaViewCache.recent;
    if (rows && rows.length) {
      $('manga-results').replaceChildren(...rows.map((r) => mangaCard(r, view === 'bookmarks' ? (r.new || 0) : 0)));
      $('manga-list-head').querySelector('h3').textContent = head[0];
      $('manga-list-head').querySelector('.manga-kicker').textContent = head[1];
      return true;
    }
    $('manga-results').replaceChildren();   // nothing saved yet: clear the other tab's list instead of leaving it up
    return false;
  }

  function mangaSetView(view) {
    mangaView = view;
    mangaQuery = '';
    const box = $('manga-search'); if (box) box.value = '';
    mangaPaintViewButtons();
    mangaPaintView(view);
    mangaShowList();
    if (view === 'bookmarks') mangaLoadBookmarks(false);
    else if (view === 'recommended') {
      const fresh = mangaViewCache.recommended && mangaViewCache.recommended.rows.length
        && Date.now() - mangaPicksAt < MANGA_PICKS_FRESH_MS;
      if (fresh) $('manga-status').textContent = '';   // still fresh: no need to ask again
      else mangaLoadRecommended(false);
    }
    else mangaResults('');
  }

  async function mangaToggleBookmark() {
    if (!mangaCurrent) return;
    const on = $('manga-bookmark-toggle').dataset.on === '1';
    const cover = typeof mangaCurrent.cover === 'string' && mangaCurrent.cover.startsWith('/api/manga/image?u=')
      ? mangaCurrent.cover : '';
    $('manga-status').textContent = on ? 'Removing bookmark?' : 'Adding bookmark?';
    try {
      const d = await api('/manga/bookmark', {
        method: 'POST',
        body: { slug: mangaCurrent.slug, title: mangaCurrent.title || '', cover, remove: on },
      });
      await mangaLoadBookmarkSlugs();
      mangaPaintBookmarkToggle();
      mangaPaintCounts();
      paintMangaWidget();
      if (mangaView === 'bookmarks') mangaLoadBookmarks(true);
      else $('manga-status').textContent = on ? 'Removed from bookmarks.' : 'Added to bookmarks.';
      toast(on ? 'Removed from bookmarks.' : 'Added to bookmarks.'
        + (d && d.synced ? ' Saved on mgeko too.' : ''), 'success');
    } catch (err) { mangaFail(err); }
  }

  async function mangaHomeNotice(announce = false) {
    try {
      const d = await api('/manga/releases');
      mangaBookmarks = Array.isArray(d.bookmarks) ? d.bookmarks : [];
      mangaBookmarkSlugs = new Set(mangaBookmarks.map((b) => b.slug));
      mangaSignedIn = !!d.signed_in;
      mangaPaintNewBadge(d.total_new || 0);
      mangaPaintCounts();
      mangaPaintAccount();
      paintMangaWidget();
      if (mangaReady && mangaView === 'bookmarks' && $('manga-detail').hidden && $('manga-reader').hidden) {
        $('manga-results').replaceChildren(...mangaBookmarks.map((b) => mangaCard(b, b.new || 0)));
      }
      if (announce && d.updated) toast(d.updated + (d.updated === 1 ? ' manga has' : ' manga have') + ' new chapters on the Manga tab.', 'info');
    } catch (_) { /* guests or manga turned off */ }
  }

  async function mangaAutoRefresh() {
    await mangaHomeNotice(false);
    if (!mangaReady || mangaBusy || mangaQuery || mangaView !== 'recent') return;
    if (!$('manga-detail').hidden || !$('manga-reader').hidden || $('manga-tab-top').hidden) return;
    try {
      const d = await api('/manga/recent');
      const rows = Array.isArray(d.results) ? d.results : [];
      $('manga-results').replaceChildren(...rows.map(mangaCard));
      mangaRecentCount = rows.length;
      mangaPaintCounts();
      $('manga-list-head').hidden = !rows.length;
    } catch (_) { /* keep the list we already have */ }
  }

  function mangaShowList() {
    mangaAutoStop();
    rpcSend('manga', null);
    $('manga-detail').hidden = true;
    $('manga-reader').hidden = true;
    $('manga-results').hidden = false;
    $('manga-list-head').hidden = !$('manga-results').children.length;
    mangaSyncBack();
    mangaPaintRecentRead();
  }

  function mangaShowDetail() {
    mangaAutoStop();
    rpcSend('manga', null);
    $('manga-results').hidden = true;
    $('manga-list-head').hidden = true;
    $('manga-reader').hidden = true;
    $('manga-detail').hidden = false;
    mangaSyncBack();
    mangaPaintRecentRead();
  }

  async function mangaResults(query) {
    mangaBusy = true;
    mangaView = 'recent';
    mangaQuery = (query || '').trim();
    mangaPaintViewButtons();
    if (query || !mangaViewCache.recent) $('manga-status').textContent = query ? 'Searching...' : 'Loading manga...';
    try {
      const path = query ? '/manga/search?q=' + encodeURIComponent(query) : '/manga/recent';
      const d = await api(path);
      const rows = Array.isArray(d.results) ? d.results : [];
      if (!query) { mangaViewCache.recent = rows; mangaRecentCount = rows.length; mangaPaintCounts(); }
      if (mangaView !== 'recent' || mangaQuery !== (query || '').trim()) { if (mangaView === 'recent') $('manga-status').textContent = ''; return; }   // they moved to another tab meanwhile
      $('manga-results').replaceChildren(...rows.map(mangaCard));
      $('manga-list-head').querySelector('h3').textContent = query ? 'Search results' : 'Recently Updated';
      $('manga-list-head').querySelector('.manga-kicker').textContent = query ? 'Search' : 'Catalogue';
      if (!query) mangaRecentCount = rows.length;
      mangaPaintCounts();
      mangaShowList();
      $('manga-status').textContent = rows.length ? '' : 'Nothing found.';
    } catch (err) { mangaFail(err); }
    finally { mangaBusy = false; }
  }

  async function mangaOpen(slug, resumeChapter = null) {
    if (!MANGA_SLUG.test(slug || '')) return;
    $('manga-status').textContent = 'Loading title?';
    try {
      const [detail, ch] = await Promise.all([
        api('/manga/details?slug=' + encodeURIComponent(slug)),
        api('/manga/chapters?slug=' + encodeURIComponent(slug)),
      ]);
      mangaCurrent = detail;
      mangaChapters = Array.isArray(ch.chapters) ? ch.chapters : [];
      $('manga-title').textContent = String(detail.title || slug).slice(0, 200);
      $('manga-synopsis').textContent = String(detail.description || '').slice(0, 1200);
      $('manga-genres').replaceChildren(...(Array.isArray(detail.genres) ? detail.genres : []).slice(0, 12).map(
        (g) => el('span', { className: 'chip', textContent: String(g).slice(0, 40) })));
      const cover = $('manga-cover');
      const coverArt = $('manga-cover-art');
      if (typeof detail.cover === 'string' && detail.cover.startsWith('/api/manga/image?u=')) {
        cover.src = detail.cover; cover.hidden = false;
        coverArt.src = detail.cover; coverArt.hidden = false;
      } else {
        cover.removeAttribute('src'); cover.hidden = true;
        coverArt.removeAttribute('src'); coverArt.hidden = true;
      }
      $('manga-chapters').replaceChildren(...mangaChapters.map((c) => {
        const b = el('button', { type: 'button', className: 'anime-ep manga-chapter' });
        b.dataset.slug = c.slug;
        if (c.number != null && c.number !== '') {
          b.append(el('span', { className: 'manga-chapter-num', textContent: 'Ch. ' + c.number }));
        }
        b.append(el('span', { className: 'anime-ep-title', textContent: String(c.title || c.slug).slice(0, 120) }));
        const ago = timeAgo(c.released_at);
        if (ago) b.append(el('span', { className: 'manga-chapter-time', textContent: ago }));
        b.addEventListener('click', () => mangaRead(c.slug));
        return b;
      }));
      mangaPaintBookmarkToggle();
      mangaPaintContinue();
      mangaPaintRecentRead();
      mangaShowDetail();
      $('manga-status').textContent = mangaChapters.length ? '' : 'No chapters found.';
      if (resumeChapter && MANGA_CH_SLUG.test(resumeChapter)
        && mangaChapters.some((c) => c.slug === resumeChapter)) mangaRead(resumeChapter);
    } catch (err) { mangaFail(err); }
  }

  function mangaAutoSpeed() {
    const n = Number($('manga-auto-speed')?.value);
    return Math.max(1, Math.min(200, Number.isFinite(n) ? n : 24));
  }

  function mangaAutoStop() {
    mangaAutoOn = false;
    mangaAutoLast = 0;
    mangaAutoStall = 0;
    if (mangaAutoRaf) { cancelAnimationFrame(mangaAutoRaf); mangaAutoRaf = 0; }
    const btn = $('manga-auto-toggle');
    if (btn) { btn.textContent = 'Auto scroll'; btn.setAttribute('aria-pressed', 'false'); }
  }

  function mangaPagesLoading() {
    const pages = $('manga-pages');
    if (!pages) return false;
    return [...pages.querySelectorAll('img')].some((img) => !img.complete);
  }

  function mangaAutoTick(ts) {
    if (!mangaAutoOn) return;
    const reader = $('manga-reader'), box = $('manga-pages');
    if (!reader || reader.hidden || !box) { mangaAutoStop(); return; }
    if (!mangaAutoLast) mangaAutoLast = ts;
    const dt = Math.min(0.05, (ts - mangaAutoLast) / 1000);
    mangaAutoLast = ts;
    box.scrollTop += mangaAutoSpeed() * dt;
    const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 2;
    if (atEnd) {
      // Pages are lazy-loaded, so scrollHeight grows as art arrives. Stop only once the bottom holds still.
      mangaAutoStall += dt;
      if ((!mangaPagesLoading() && mangaAutoStall > 0.6) || mangaAutoStall > 8) { mangaAutoStop(); return; }
    } else mangaAutoStall = 0;
    mangaAutoRaf = requestAnimationFrame(mangaAutoTick);
  }

  function mangaAutoToggle() {
    if (mangaAutoOn) { mangaAutoStop(); return; }
    const reader = $('manga-reader');
    if (!reader || reader.hidden) return;
    mangaAutoOn = true;
    mangaAutoLast = 0;
    mangaAutoStall = 0;
    $('manga-auto-toggle').textContent = 'Pause scroll';
    $('manga-auto-toggle').setAttribute('aria-pressed', 'true');
    mangaAutoRaf = requestAnimationFrame(mangaAutoTick);
  }

  async function mangaRead(chapterSlug) {
    if (!MANGA_CH_SLUG.test(chapterSlug || '')) return;
    mangaAutoStop();
    $('manga-status').textContent = 'Loading chapter?';
    try {
      const d = await api('/manga/pages?chapter=' + encodeURIComponent(chapterSlug));
      mangaChapter = chapterSlug;
      $('manga-reader-title').textContent = String(d.title || chapterSlug).slice(0, 200);
      $('manga-pages').replaceChildren(...(Array.isArray(d.pages) ? d.pages : []).map((src, i) => {
        if (typeof src !== 'string' || !src.startsWith('/api/manga/image?u=')) return null;
        return el('img', { src, alt: 'Page ' + (i + 1), loading: 'lazy', className: 'manga-page' });
      }).filter(Boolean));
      $('manga-pages').scrollTop = 0;
      [...$('manga-chapters').children].forEach((b) => b.classList.toggle('active', b.dataset.slug === chapterSlug));
      const idx = mangaChapters.findIndex((c) => c.slug === chapterSlug);
      $('manga-prev-chapter').disabled = idx <= 0;
      $('manga-next-chapter').disabled = idx < 0 || idx >= mangaChapters.length - 1;
      $('manga-prev-chapter').onclick = () => { if (idx > 0) mangaRead(mangaChapters[idx - 1].slug); };
      $('manga-next-chapter').onclick = () => { if (idx >= 0 && idx < mangaChapters.length - 1) mangaRead(mangaChapters[idx + 1].slug); };
      $('manga-detail').hidden = true;
      $('manga-results').hidden = true;
      $('manga-list-head').hidden = true;
      $('manga-reader').hidden = false;
      mangaSyncBack();
      mangaPaintRecentRead();
      if (mangaCurrent) {
        const current = mangaCurrent;
        const meta = mangaChapters.find((c) => c.slug === chapterSlug) || {};
        const cover = typeof current.cover === 'string'
          && current.cover.startsWith('/api/manga/image?u=') ? current.cover : '';
        const title = String(current.title || current.slug || '').slice(0, 200);
        const chapterTitle = String(meta.title || '').slice(0, 240);
        api('/manga/seen', { method: 'POST', body: {
          slug: current.slug, chapter: chapterSlug, title, cover, chapter_title: chapterTitle,
        } }).then(() => mangaNoteRead(current.slug, chapterSlug, chapterTitle, title, cover))
          .catch(() => { /* best effort */ });
      }
      $('manga-status').textContent = '';
      $('manga-reader').scrollIntoView({ block: 'nearest' });
      rpcSend('manga', {
        title: String((mangaCurrent && mangaCurrent.title) || 'Manga'),
        detail: String(d.title || 'Chapter'),
        playing: true,
      });
    } catch (err) { mangaFail(err); }
  }

  function loadManga() {
    const pending = mangaPending; mangaPending = null;
    if (mangaReady) {
      if (pending && pending.slug) mangaOpen(pending.slug);
      else if (pending && pending.view) mangaSetView(pending.view);
      return;
    }
    mangaReady = true;
    $('manga-form').addEventListener('submit', (e) => {
      e.preventDefault();
      mangaSuggestHide();
      mangaResults($('manga-search').value.trim());
    });
    $('manga-search').addEventListener('input', mangaSuggestTyping);
    $('manga-search').addEventListener('keydown', (e) => { if (e.key === 'Escape') mangaSuggestHide(); });
    $('manga-search').addEventListener('blur', () => setTimeout(mangaSuggestHide, 150));
    $('manga-view-recent').addEventListener('click', () => mangaSetView('recent'));
    $('manga-view-recommended').addEventListener('click', () => mangaSetView('recommended'));
    $('manga-view-bookmarks').addEventListener('click', () => mangaSetView('bookmarks'));
    $('manga-top-back').addEventListener('click', () => { mangaAutoStop(); mangaGoBack(); });
    $('manga-back').addEventListener('click', () => { mangaAutoStop(); mangaShowList(); });
    $('manga-reader-back').addEventListener('click', () => { mangaAutoStop(); $('manga-reader').hidden = true; mangaShowDetail(); });
    $('manga-auto-toggle').addEventListener('click', mangaAutoToggle);
    $('manga-auto-speed').addEventListener('change', () => { $('manga-auto-speed').value = String(mangaAutoSpeed()); });
    $('manga-bookmark-toggle').addEventListener('click', mangaToggleBookmark);
    $('manga-continue-btn').addEventListener('click', () => {
      const chapter = $('manga-continue-btn').dataset.chapter;
      if (chapter) mangaRead(chapter);
    });
    $('manga-login-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const username = $('manga-login-user').value.trim();
      const password = $('manga-login-pass').value;
      $('manga-login-pass').value = '';   // never keep the password in the page
      if (!username || !password) return;
      $('manga-account-status').textContent = 'Signing in?';
      try {
        await api('/manga/account/login', { method: 'POST', body: { username, password } });
        mangaSignedIn = true; mangaPaintAccount();
        await mangaLoadBookmarkSlugs();
        await mangaLoadHistory();
        $('manga-account-status').textContent = 'Signed in. Your mgeko history is ready to continue.';
      } catch (err) { mangaFail(err); }
    });
    $('manga-import-btn').addEventListener('click', async () => {
      $('manga-account-status').textContent = 'Importing bookmarks?';
      try {
        const d = await api('/manga/import', { method: 'POST' });
        const added = Array.isArray(d.added) ? d.added.length : 0;
        const skipped = Array.isArray(d.skipped) ? d.skipped.length : 0;
        const history = Number(d.history) || 0;
        await mangaLoadBookmarkSlugs();
        await mangaLoadHistory();
        await mangaLoadBookmarks(true);
        $('manga-account-status').textContent = added
          ? added + ' imported' + (skipped ? ', ' + skipped + ' already saved.' : '.')
            + (history ? ' ' + history + ' reading ' + (history === 1 ? 'position' : 'positions') + ' synced.' : '')
          : (history ? history + ' reading ' + (history === 1 ? 'position' : 'positions') + ' synced.' : 'Nothing new to import.');
      } catch (err) { mangaFail(err); }
    });
    $('manga-sync-btn').addEventListener('click', async () => {
      $('manga-account-status').textContent = 'Syncing bookmarks with mgeko?';
      try {
        const d = await api('/manga/sync', { method: 'POST' });
        const added = Array.isArray(d.added) ? d.added.length : 0;
        const pushed = Array.isArray(d.pushed) ? d.pushed.length : 0;
        await mangaLoadBookmarkSlugs();
        await mangaLoadHistory();
        if (mangaView === 'bookmarks') await mangaLoadBookmarks(true);
        mangaPaintCounts();
        $('manga-account-status').textContent = (added || pushed)
          ? `${added} pulled from mgeko, ${pushed} pushed to mgeko.`
          : 'Everything is already in sync.';
        toast((added || pushed) ? 'Manga bookmarks synced.' : 'Manga bookmarks already in sync.', 'success');
      } catch (err) { mangaFail(err); }
    });
    $('manga-signout-btn').addEventListener('click', async () => {
      try { await api('/manga/account/logout', { method: 'POST' }); } catch (_) { /* ignore */ }
      mangaSignedIn = false; mangaPaintAccount();
      $('manga-account-status').textContent = 'Signed out of mgeko.';
    });
    mangaPaintViewButtons();
    mangaPaintCounts();
    mangaPaintAccount();
    mangaLoadBookmarkSlugs();
    mangaLoadHistory();
    if (pending && pending.view === 'bookmarks') mangaSetView('bookmarks');
    else mangaResults('').then(() => { if (pending && pending.slug) mangaOpen(pending.slug); });
  }

  function loadAnime() {
    if (animeReady) {   // coming back to the tab after a while: bring the lists up to date
      if (!animeQuery && $('anime-detail').hidden && Date.now() - animeLoadedAt > ANIME_STALE_MS) animeResults('');
      animeRotate();
      return;
    }
    animeReady = true;
    $('anime-refresh').addEventListener('click', () => { animeCatalogue(); animeResults(animeQuery, true); });
    $('anime-form').addEventListener('submit', (e) => {
      e.preventDefault();
      animeSuggestHide();
      animeResults($('anime-search').value.trim());
    });
    $('anime-top-back').addEventListener('click', animeCatalogue);
    $('anime-feature-info').addEventListener('click', () => animeOpen(animeFeatured));
    $('anime-feature-play').addEventListener('click', () => animeOpen(animeFeatured, true));
    $('anime-back').addEventListener('click', animeCatalogue);
    $('anime-detail-play').addEventListener('click', () => {
      const ep = animeCurrent && animeStartEpisode(animeCurrent);
      const savedDub = pref.get('anime.dub') === 'true' ? 'Dub' : '';
      if (ep) animePlay(animeCurrent, ep, savedDub); else $('anime-status').textContent = 'No episodes yet.';
    });
    $('anime-detail-info').addEventListener('click', () => {
      const open = !$('anime-synopsis').classList.contains('open');
      $('anime-synopsis').classList.toggle('open', open);
      $('anime-detail-info').textContent = open ? 'Less Info' : 'More Info';
      $('anime-detail-info').setAttribute('aria-expanded', String(open));
    });
    for (const [button, dir] of [['anime-eps-prev', -1], ['anime-eps-next', 1]]) {
      $(button).addEventListener('click', () => $('anime-episodes').scrollBy({
        left: dir * $('anime-episodes').clientWidth * 0.8, behavior: 'smooth' }));
    }
    const feature = $('anime-feature');
    $('anime-prev').addEventListener('click', () => animeShow(animeIndex - 1, -1));
    $('anime-next').addEventListener('click', () => animeShow(animeIndex + 1, 1));
    feature.addEventListener('pointerenter', (e) => { if (e.pointerType === 'mouse') animeHover = true; });
    feature.addEventListener('pointerleave', () => { animeHover = false; });
    feature.addEventListener('touchstart', (e) => { animeTouchX = e.touches[0].clientX; }, { passive: true });
    feature.addEventListener('touchend', (e) => {
      if (animeTouchX === null) return;
      const dx = e.changedTouches[0].clientX - animeTouchX;
      animeTouchX = null;
      if (Math.abs(dx) > 45) animeShow(animeIndex + (dx < 0 ? 1 : -1), dx < 0 ? 1 : -1);
    }, { passive: true });
    $('anime-close').addEventListener('click', closeAnimePlayer);
    for (const [button, row] of [['anime-continue-all', 'anime-continue-row'], ['anime-recent-all', 'anime-recent-row'],
      ['anime-list-all', 'anime-results']]) {
      $(button).addEventListener('click', () => animeExpand($(button), $(row), !$(row).classList.contains('all')));
    }
    $('anime-search').addEventListener('input', () => {
      animeSuggestTyping();
      if (!$('anime-search').value && animeQuery) animeResults('');
    });
    $('anime-search').addEventListener('keydown', (e) => { if (e.key === 'Escape') animeSuggestHide(); });
    $('anime-search').addEventListener('blur', () => setTimeout(animeSuggestHide, 150));
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && !$('tab-anime').hidden) animeRotate();
    });
    animeContinue();
    animeResults('');
  }

  // Warm the Manga and Anime tabs in the background, so they are already filled in when opened. Their lists are fetched
  // and painted into the (hidden) panes a few seconds after sign-in, and the first covers are pulled into the browser
  // cache, because pictures in a hidden pane never start loading on their own.
  function warmMedia() {
    const conn = navigator.connection || {};
    if (conn.saveData || /2g/.test(conn.effectiveType || '')) return;   // do not spend a slow or metered connection
    const household = ['owner', 'family'].includes(me.user.role);
    const later = (fn, ms) => setTimeout(() => (window.requestIdleCallback ? requestIdleCallback(fn, { timeout: 4000 }) : fn()), ms);
    const covers = (sel, max) => {
      const seen = new Set();
      document.querySelectorAll(sel).forEach((img) => {
        const src = img.getAttribute('src');
        if (src && src.startsWith('/api/') && seen.size < max && !seen.has(src)) { seen.add(src); new Image().src = src; }
      });
    };
    if (household && me.manga_enabled) {
      later(() => { try { loadManga(); } catch (_) { /* warming is best effort */ } }, 2500);
      [6000, 12000].forEach((ms) => later(() => covers('#manga-results img, #manga-continue img', 12), ms));
    }
    if (household && me.anime_enabled) {
      later(() => { try { loadAnime(); } catch (_) { /* warming is best effort */ } }, 5000);
      [9000, 16000].forEach((ms) => later(() => covers('#anime-feature img, #anime-recent-row img, #anime-results img', 12), ms));
    }
  }

  let codeReady = false, codeActive = '', codeTimer = null;

  function stopCodePoll() {
    if (codeTimer !== null) { clearInterval(codeTimer); codeTimer = null; }
  }

  function codeLine(text, kind = '') {
    $('code-output').append(el('p', { className: 'code-line' + (kind ? ' is-' + kind : ''), textContent: String(text) }));
    const out = $('code-output');
    out.scrollTop = out.scrollHeight;
  }

  function paintCodeJob(job) {
    const out = $('code-output');
    out.replaceChildren();
    codeLine('$ eden code ' + (job.id || ''));
    for (const line of job.output || []) codeLine(line);
    if (job.error) codeLine(job.error, 'error');
    codeLine('[' + job.status + ']');
  }

  function paintCodeJobs(jobs) {
    const list = $('code-jobs');
    list.replaceChildren();
    if (!jobs.length) { list.append(el('span', { className: 'muted small', textContent: 'No tasks yet.' })); return; }
    jobs.forEach((job) => {
      const b = el('button', { type: 'button', className: 'code-job' + (job.status === 'running' ? ' is-running' : ''),
        textContent: job.id + ' · ' + job.status });
      b.addEventListener('click', () => paintCodeJob(job));
      list.append(b);
    });
  }

  async function codeRefresh() {
    try {
      const d = await api('/code/status');
      $('code-status').textContent = d.enabled && d.ok ? 'Harness online · Model: Eden'
        : 'Harness unavailable · Model: Eden';
      $('code-send').disabled = !d.enabled;
      const jobs = await api('/code/jobs');
      paintCodeJobs(jobs.jobs || []);
      if (codeActive) {
        const job = await api('/code/jobs/' + encodeURIComponent(codeActive));
        if (job.id) paintCodeJob(job);
        if (job.status !== 'running') {
          codeActive = '';
          $('code-cancel').hidden = true;
          $('code-send').disabled = false;
          stopCodePoll();
        }
      }
    } catch (err) {
      $('code-status').textContent = err.message;
    }
  }

  function loadCode() {
    if (!codeReady) {
      codeReady = true;
      $('code-refresh').addEventListener('click', codeRefresh);
      $('code-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const prompt = $('code-prompt').value.trim();
        const passphrase = $('code-pass').value;
        if (!prompt) return;
        if (!passphrase) { $('code-pass').focus(); return; }
        $('code-status').textContent = 'Starting task…';
        try {
          const job = await api('/code/run', { method: 'POST', body: { prompt, passphrase } });
          if (!job.ok) { $('code-status').textContent = job.error || 'Task could not start.'; return; }
          $('code-prompt').value = '';
          $('code-pass').value = '';
          codeActive = job.id || '';
          $('code-cancel').hidden = !codeActive;
          paintCodeJob(job);
          stopCodePoll();
          codeTimer = setInterval(codeRefresh, 1200);
        } catch (err) {
          $('code-status').textContent = err.message;
        }
      });
      $('code-cancel').addEventListener('click', async () => {
        if (!codeActive) return;
        try { await api('/code/cancel/' + encodeURIComponent(codeActive), { method: 'POST' }); } catch (_) { /* ignore */ }
        stopCodePoll();
        codeActive = '';
        $('code-cancel').hidden = true;
        codeRefresh();
      });
    }
    codeRefresh();
  }

  function initUi() {
    paintIcons();
    const stored = pref.get('nav');
    setCollapsed(stored ? stored === 'min' : window.innerWidth < 1180, false);
    document.querySelectorAll('[data-player] [data-f="toggle"]').forEach((b) => { b.dataset.icon = 'play'; });
    setOrb('idle');
    watchEdges();
    paintClock(); setInterval(paintClock, 5000);
  }

  window.addEventListener('beforeunload', () => { leaving = true; closeVoiceLog(); stopApprovalPolling(); stopWake(); stopSpotify(); });
  initUi();
  buildVoiceFilters();
  boot();
})();
