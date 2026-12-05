/* Eden's orb: the Mercury Three.js orb (shell shader, core, halo, particles, stars) ported to a classic script.
   Strict CSP: loaded from our own origin, no inline code, and nothing is built from HTML strings. Needs /vendor/three.min.js first.
   Every `.orb` element is mounted; its state is read from data-state, so app.js only has to call setOrb(). */
(function () {
  'use strict';
  const THREE = window.THREE;
  if (!THREE) return; // no 3D library: the CSS fallback glow stays

  // [glow, distortion, rotSpeed, colorA, colorB, colorC, particleSpeed]. Every Mercury state is here.
  const PRESETS = {
    booting: [0.8, 0.05, 0.12, '#0d1420', '#66ccff', '#ffaa44'],
    green: [1.3, 0.06, 0.15, '#0d1a0d', '#44dd88', '#88ffbb'],
    boot_error: [1.0, 0.15, 0.08, '#2a0d0d', '#ff6633', '#ffaa44'],
    idle: [0.9, 0.04, 0.06, '#1a0f2e', '#b28aff', '#45e6d8', 0.001],
    wake: [1.5, 0.12, 0.35, '#1a0f2e', '#e8d4ff', '#88ddff'],
    listening: [1.3, 0.08, 0.18, '#0d1a3a', '#66e0ff', '#b28aff', 0.003],
    processing: [1.1, 0.08, 0.08, '#1a1420', '#e8a84c', '#ff6b35', 0.002],
    speaking: [1.7, 0.14, 0.3, '#2a0d33', '#ff99cc', '#66e0ff'],
    executing: [1.4, 0.1, 0.25, '#0d2a1a', '#44dd88', '#66e0ff'],
    error: [1.0, 0.18, 0.1, '#2a0d0d', '#ff4455', '#ff8844'],
    sleep: [0.3, 0.02, 0.02, '#0a0a14', '#556688', '#334455', 0.0003],
    learning: [1.2, 0.09, 0.12, '#1a2a0d', '#aadd44', '#66eebb'],
    secure: [1.0, 0.06, 0.15, '#1a0d0d', '#ff6633', '#ffcc44'],
    text: [1.1, 0.05, 0.1, '#0d1420', '#88bbff', '#cce0ff'],
    music: [1.6, 0.12, 0.35, '#1a0d0d', '#44eebb', '#ff88cc'],
    paused_music: [1.2, 0.08, 0.15, '#0d1a15', '#339966', '#88bbaa'],
    notification: [1.4, 0.1, 0.22, '#1a1a0d', '#ffcc44', '#ff8844'],
    vision: [1.3, 0.07, 0.14, '#0d1a2a', '#44ddff', '#88ccff'],
    onboarding_boot: [0.6, 0.03, 0.08, '#0a0d1a', '#4488cc', '#66aaff'],
    onboarding_name: [1.0, 0.06, 0.15, '#0d1430', '#66ccff', '#88ddff'],
    onboarding_voice_record: [1.3, 0.1, 0.2, '#0d1a2a', '#44ddff', '#88eeff'],
    onboarding_voice_enroll: [1.1, 0.05, 0.25, '#0d2a1a', '#44ddaa', '#66ffcc'],
    onboarding_persona: [1.2, 0.08, 0.18, '#1a0d2a', '#b28aff', '#88ddff'],
    onboarding_purpose: [0.9, 0.04, 0.1, '#0d141a', '#88aadd', '#aaccee'],
    onboarding_commit: [1.4, 0.06, 0.22, '#0d1a0d', '#44dd88', '#88ffbb'],
    onboarding_complete: [1.7, 0.12, 0.35, '#1a0f2e', '#e8d4ff', '#88ddff'],
    onboarding_error: [1.0, 0.15, 0.1, '#2a0d0d', '#ff6633', '#ffaa44'],
    spotify_connecting: [1.1, 0.07, 0.2, '#0d1a2a', '#66ccff', '#88ddff'],
    spotify_connected: [1.5, 0.1, 0.28, '#0d1a0d', '#1DB954', '#44dd88'],
    spotify_error: [1.0, 0.15, 0.1, '#2a0d0d', '#ff6633', '#ffaa44'],
    update_checking: [0.8, 0.04, 0.12, '#0d0d1a', '#6688cc', '#88aadd'],
    update_available: [1.0, 0.06, 0.15, '#0d1820', '#66ccff', '#aaddff'],
    update_downloading: [1.2, 0.08, 0.18, '#0d1025', '#44aaff', '#88ccff'],
    update_ready: [1.5, 0.1, 0.22, '#0d1a0d', '#1DB954', '#44dd88'],
    update_error: [1.0, 0.15, 0.1, '#2a0d0d', '#ff6633', '#ffaa44'],
  };

  // Shell tilt per state: [x frequency, z frequency, x amplitude, z amplitude]; anything not listed uses WOBBLE_DEFAULT.
  const WOBBLE_DEFAULT = [0.3, 0, 0.08, 0];
  const WOBBLE = {
    booting: [0.3, 0.2, 0.06, 0.04], green: [0.2, 0, 0.04, 0], boot_error: [1.4, 1.2, 0.12, 0.1],
    processing: [0.2, 0.14, 0.12, 0.1], error: [1.8, 1.4, 0.15, 0.12], wake: [0.6, 0.5, 0.1, 0.08],
    sleep: [0.08, 0, 0.03, 0], executing: [0.8, 0.6, 0.06, 0.04], secure: [0.4, 0, 0.05, 0],
    learning: [0.15, 0.12, 0.08, 0.06], text: [0.25, 0, 0.04, 0], notification: [0.5, 0.4, 0.08, 0.06],
    music: [0.8, 0.6, 0.1, 0.08], onboarding_boot: [0.15, 0.1, 0.04, 0.02], onboarding_name: [0.3, 0.2, 0.06, 0.05],
    onboarding_voice_record: [0.5, 0.4, 0.08, 0.07], onboarding_voice_enroll: [0.2, 0.18, 0.04, 0.04],
    onboarding_persona: [0.25, 0.2, 0.05, 0.04], onboarding_purpose: [0.12, 0, 0.03, 0], onboarding_commit: [0.18, 0, 0.03, 0],
    onboarding_complete: [0.5, 0.4, 0.1, 0.08], onboarding_error: [1.2, 1.0, 0.1, 0.08],
    spotify_connecting: [0.4, 0.3, 0.06, 0.05], spotify_connected: [0.35, 0.25, 0.05, 0.04], spotify_error: [1.2, 1.0, 0.1, 0.08],
    update_checking: [0.25, 0.2, 0.04, 0.04], update_available: [0.3, 0.25, 0.05, 0.05], update_downloading: [0.35, 0.3, 0.06, 0.06],
    update_ready: [0.3, 0.25, 0.05, 0.04], update_error: [1.2, 1.0, 0.1, 0.08],
  };

  // Eden's voice states -> Mercury states. Eden rests in the same idle look whether always-listening is on or off;
  // only the wake-word mic feature changes. The dedicated "sleep" state (goodnight) still uses the Mercury sleep preset.
  const EDEN_TO_MERCURY = { idle: 'idle', armed: 'idle', listening: 'listening', thinking: 'processing', speaking: 'speaking', alert: 'error' };
  const resolve = (s) => (PRESETS[EDEN_TO_MERCURY[s] || s] ? (EDEN_TO_MERCURY[s] || s) : 'idle');

  const VERTEX = [
    'uniform float time; uniform float distortion; varying vec3 vNormal; varying vec3 vPos;',
    'float wobble(vec3 p) { return sin(p.x * 4.0 + time) * sin(p.y * 4.0 + time * 1.3) * sin(p.z * 4.0 + time * 0.7); }',
    'void main() {',
    '  vNormal = normalize(normalMatrix * normal);',
    '  vec3 displaced = position + normal * (wobble(position * 1.4) * distortion);',
    '  vPos = displaced;',
    '  gl_Position = projectionMatrix * modelViewMatrix * vec4(displaced, 1.0);',
    '}',
  ].join('\n');
  const FRAGMENT = [
    'uniform float time; uniform vec3 colorA; uniform vec3 colorB; uniform vec3 colorC; uniform float glow;',
    'varying vec3 vNormal; varying vec3 vPos;',
    'void main() {',
    '  vec3 viewDir = normalize(cameraPosition - vPos);',
    '  float fresnel = pow(1.0 - max(dot(vNormal, viewDir), 0.0), 2.4);',
    '  float swirl = sin(vPos.x * 3.0 + time) * cos(vPos.y * 3.0 - time * 0.8);',
    '  vec3 color = mix(colorA, colorB, fresnel);',
    '  color = mix(color, colorC, smoothstep(-0.2, 0.7, swirl) * fresnel);',
    '  gl_FragColor = vec4(color, clamp(fresnel * glow, 0.0, 1.0));',
    '}',
  ].join('\n');

  const lerp = (a, b, t) => a + (b - a) * t;
  const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');
  // With reduced motion on, the orb still moves (it is the status light) but slower and calmer.
  const pace = () => (reduceMotion && reduceMotion.matches ? 0.4 : 1);

  // ---- colour theme: the violet states (idle, wake, listening's second colour, onboarding) follow the panel's theme.
  // The colours are CSS variables on <html> (style.css), re-read whenever app.js announces a theme change.
  let themeOrb = null;
  function readTheme() {
    const cs = getComputedStyle(document.documentElement);
    const g = (name, fallback) => (cs.getPropertyValue(name) || '').trim() || fallback;
    themeOrb = {
      dark: g('--orb-dark', '#1a0f2e'), main: g('--orb-main', '#b28aff'), alt: g('--orb-alt', '#45e6d8'),
      bright: g('--orb-bright', '#e8d4ff'), halo: g('--orb-halo', '#7b5fb8'), star: g('--orb-star', '#8888cc'),
      hue: parseFloat(g('--orb-hue', '0.75')),
    };
  }
  const THEMED = {   // state -> [colorA, colorB, colorC], taking whatever the theme should not change from the preset p
    idle: (t) => [t.dark, t.main, t.alt],
    wake: (t, p) => [t.dark, t.bright, p[5]],
    listening: (t, p) => [p[3], p[4], t.main],
    onboarding_persona: (t, p) => [t.dark, t.main, p[5]],
    onboarding_complete: (t, p) => [t.dark, t.bright, p[5]],
  };
  const stateColors = (name, p) => (themeOrb && THEMED[name] ? THEMED[name](themeOrb, p) : [p[3], p[4], p[5]]);

  function radialTexture(hex, size) {
    const c = document.createElement('canvas'); c.width = c.height = size;
    const x = c.getContext('2d');
    const g = x.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    g.addColorStop(0, hex + 'ff'); g.addColorStop(0.4, hex + '88'); g.addColorStop(1, hex + '00');
    x.fillStyle = g; x.fillRect(0, 0, size, size);
    return new THREE.CanvasTexture(c);
  }

  // ---- the little symbol in the middle of the orb (DOM nodes only; sized by CSS from --u)
  const NS = 'http://www.w3.org/2000/svg';
  function node(tag, cls, kids) {
    const n = document.createElement(tag); if (cls) n.className = cls;
    (kids || []).forEach((k) => n.append(k)); return n;
  }
  const repeat = (n, cls) => Array.from({ length: n }, () => node('span', cls));
  function svg(parts) {
    const s = document.createElementNS(NS, 'svg'); s.setAttribute('viewBox', '0 0 24 24'); s.setAttribute('fill', 'none'); s.setAttribute('class', 'orb-svg');
    parts.forEach(([tag, attrs]) => {
      const p = document.createElementNS(NS, tag);
      Object.keys(attrs).forEach((k) => p.setAttribute(k, attrs[k]));
      s.append(p);
    });
    return s;
  }
  const ICONS = {
    idle: () => node('div', 'oi-pause', repeat(2)),
    wake: () => node('div', 'oi-ripple', repeat(3, 'ring')),
    listening: () => node('div', 'oi-bars oi-listen', repeat(5)),
    processing: () => node('div', 'oi-dots', repeat(3)),
    speaking: () => node('div', 'oi-bars oi-talk', repeat(5)),
    executing: () => svg([['path', { d: 'M13 2L4 14h7l-1 8 9-12h-7l1-8z', fill: '#44dd88', stroke: '#88ffbb', 'stroke-width': '.5' }]]),
    error: () => svg([['circle', { cx: 12, cy: 12, r: 10, stroke: '#ff4455', 'stroke-width': 1.5, fill: 'rgba(255,68,85,.12)' }],
      ['line', { x1: 12, y1: 7, x2: 12, y2: 13, stroke: '#ff4455', 'stroke-width': 2, 'stroke-linecap': 'round' }],
      ['circle', { cx: 12, cy: 16.5, r: 1, fill: '#ff4455' }]]),
    sleep: () => svg([['path', { d: 'M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z', stroke: '#8899bb', 'stroke-width': 1.5, fill: 'rgba(136,153,187,.15)' }]]),
    learning: () => svg([['path', { d: 'M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z', stroke: '#aadd44', 'stroke-width': 1.5, fill: 'rgba(170,221,68,.08)' }],
      ['path', { d: 'M12 6v8m-3-4l3-2 3 2', stroke: '#aadd44', 'stroke-width': 1.2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }]]),
    music: () => svg([['path', { d: 'M9 18V5l12-2v13', stroke: '#44eebb', 'stroke-width': 1.5, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }],
      ['circle', { cx: 6, cy: 18, r: 3, stroke: '#44eebb', 'stroke-width': 1.5 }], ['circle', { cx: 18, cy: 16, r: 3, stroke: '#44eebb', 'stroke-width': 1.5 }]]),
    vision: () => svg([['circle', { cx: 12, cy: 12, r: 9, stroke: '#44ddff', 'stroke-width': 1.2, fill: 'rgba(68,221,255,.06)' }],
      ['circle', { cx: 12, cy: 12, r: 5, stroke: '#88ccff', 'stroke-width': 0.8 }], ['circle', { cx: 12, cy: 12, r: 1.5, fill: '#44ddff' }],
      ['path', { d: 'M12 3v3M12 18v3M3 12h3M18 12h3', stroke: '#44ddff', 'stroke-linecap': 'round' }]]),
    notification: () => svg([['path', { d: 'M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9', stroke: '#ffcc44', 'stroke-width': 1.5, fill: 'rgba(255,204,68,.08)' }],
      ['path', { d: 'M13.73 21a2 2 0 0 1-3.46 0', stroke: '#ffcc44', 'stroke-width': 1.5 }]]),
  };

  // ---- one shared animation loop for every orb on the page
  const orbs = [];
  const clock = new THREE.Clock();
  let looping = false;

  function frame() {
    const t = clock.getElapsedTime() * pace();
    let any = false;
    orbs.forEach((o) => { if (o.visible) { draw(o, t); any = true; } });
    if (any && !document.hidden) requestAnimationFrame(frame); else looping = false;
  }
  function kick() { if (!looping) { looping = true; requestAnimationFrame(frame); } }

  function draw(o, t) {
    const name = resolve(o.host.dataset.state || 'idle');
    const p = PRESETS[name], cur = o.cur, e = 0.045;
    cur.glow = lerp(cur.glow, p[0], e); cur.distortion = lerp(cur.distortion, p[1], e); cur.rot = lerp(cur.rot, p[2], e);
    const col = stateColors(name, p);
    cur.A.lerp(o.tA.set(col[0]), e); cur.B.lerp(o.tB.set(col[1]), e); cur.C.lerp(o.tC.set(col[2]), e);

    // Speaking has no live audio feed here, so the level is a lively simulated envelope.
    const level = name === 'speaking' ? (0.5 + 0.5 * Math.sin(t * 9) * Math.sin(t * 3.1)) * 0.9 : 0;
    const kickAmt = level * 0.18, U = o.uniforms;
    U.time.value = t; U.distortion.value = cur.distortion + kickAmt * 0.6; U.glow.value = cur.glow + kickAmt;
    U.colorA.value.copy(cur.A); U.colorB.value.copy(cur.B); U.colorC.value.copy(cur.C);

    const w = WOBBLE[name] || WOBBLE_DEFAULT;
    const k = pace();
    o.shell.rotation.y += cur.rot * 0.016 * k;
    o.shell.rotation.x = Math.sin(t * w[0]) * w[2];
    o.shell.rotation.z = w[1] ? Math.cos(t * w[1]) * w[3] : 0;
    o.stars.rotation.y += 0.0003 * k; o.stars.rotation.x += 0.0001 * k;

    const ps = p[6] || 0.005;
    o.particles.material.size = 0.06 + level * 0.03;
    o.particles.rotation.y += ps * k; o.particles.rotation.x += ps * 0.3 * k;
    o.renderer.render(o.scene, o.camera);
  }

  function setIcon(o, name) {
    if (o.iconName === name) return;
    o.iconName = name;
    const make = ICONS[name] || ICONS.idle;
    o.icon.replaceChildren(node('div', 'orb-icon-inner', [make()]));
  }

  function sync(o) {
    const name = resolve(o.host.dataset.state || 'idle');
    setIcon(o, name);
    kick();
  }

  function resize(o) {
    const size = o.host.clientWidth; if (!size) return;
    const box = Math.round(size * 2.2); // the canvas is bigger than the orb so the halo and particles can spill out
    o.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    o.renderer.setSize(box, box, false);
    o.host.style.setProperty('--u', String(size / 168));
  }

  function mount(host) {
    let renderer;
    try { renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true }); } catch (err) { return; } // no WebGL: CSS fallback glow
    host.replaceChildren();
    const wrap = node('span', 'orb-canvas'); wrap.append(renderer.domElement);
    const icon = node('span', 'orb-icon'); icon.setAttribute('aria-hidden', 'true');
    host.append(wrap, icon); host.classList.add('live');

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 100); camera.position.z = 5.2;

    const sp = new Float32Array(400 * 3);
    for (let i = 0; i < 400; i++) {
      const r = 5 + Math.random() * 25, th = Math.random() * Math.PI * 2, ph = Math.acos(2 * Math.random() - 1);
      sp[i * 3] = r * Math.sin(ph) * Math.cos(th); sp[i * 3 + 1] = r * Math.sin(ph) * Math.sin(th); sp[i * 3 + 2] = r * Math.cos(ph);
    }
    const starGeo = new THREE.BufferGeometry(); starGeo.setAttribute('position', new THREE.BufferAttribute(sp, 3));
    const stars = new THREE.Points(starGeo, new THREE.PointsMaterial({ color: 0x8888cc, size: 0.04, transparent: true, opacity: 0.6, blending: THREE.AdditiveBlending, depthWrite: false }));
    scene.add(stars);

    scene.add(new THREE.Mesh(new THREE.SphereGeometry(0.78, 48, 48), new THREE.MeshBasicMaterial({ color: 0x0a0612, transparent: true, opacity: 0.92 })));

    const idle = PRESETS.sleep;
    const uniforms = {
      time: { value: 0 }, distortion: { value: idle[1] }, glow: { value: idle[0] },
      colorA: { value: new THREE.Color(idle[3]) }, colorB: { value: new THREE.Color(idle[4]) }, colorC: { value: new THREE.Color(idle[5]) },
    };
    const shell = new THREE.Mesh(new THREE.SphereGeometry(1, 96, 96), new THREE.ShaderMaterial({
      uniforms, vertexShader: VERTEX, fragmentShader: FRAGMENT, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false,
    }));
    scene.add(shell);

    const halo = new THREE.Sprite(new THREE.SpriteMaterial({ map: radialTexture('#7b5fb8', 128), transparent: true, blending: THREE.AdditiveBlending, depthWrite: false, opacity: 0.6 }));
    halo.scale.set(2.8, 2.8, 1); scene.add(halo);

    const N = 300, pos = new Float32Array(N * 3), col = new Float32Array(N * 3), rnd = new Float32Array(N * 2);
    for (let i = 0; i < N; i++) {
      const r = 1.2 + Math.random() * 2.6, th = Math.random() * Math.PI * 2, ph = Math.acos(2 * Math.random() - 1);
      pos[i * 3] = r * Math.sin(ph) * Math.cos(th); pos[i * 3 + 1] = r * Math.sin(ph) * Math.sin(th); pos[i * 3 + 2] = r * Math.cos(ph);
      rnd[i * 2] = Math.random(); rnd[i * 2 + 1] = Math.random();   // hue and lightness spread; recolor() turns these into colours
    }
    const pGeo = new THREE.BufferGeometry();
    pGeo.setAttribute('position', new THREE.BufferAttribute(pos, 3)); pGeo.setAttribute('color', new THREE.BufferAttribute(col, 3));
    const particles = new THREE.Points(pGeo, new THREE.PointsMaterial({ size: 0.06, map: radialTexture('#ffffff', 128), transparent: true, depthWrite: false, blending: THREE.AdditiveBlending, sizeAttenuation: true, vertexColors: true, opacity: 0.7 }));
    scene.add(particles);

    const o = {
      host, renderer, scene, camera, shell, stars, particles, halo, rnd, uniforms, icon, iconName: '', visible: false,
      cur: { glow: idle[0], distortion: idle[1], rot: idle[2], A: new THREE.Color(idle[3]), B: new THREE.Color(idle[4]), C: new THREE.Color(idle[5]) },
      tA: new THREE.Color(), tB: new THREE.Color(), tC: new THREE.Color(),
    };
    orbs.push(o);
    recolor(o);
    resize(o); sync(o);

    // Only draw orbs that are on screen (hidden tabs and the login card cost nothing).
    new IntersectionObserver((entries) => { o.visible = entries[entries.length - 1].isIntersecting; if (o.visible) sync(o); }).observe(host);
    new ResizeObserver(() => { resize(o); if (!looping) draw(o, clock.getElapsedTime() * pace()); }).observe(host);
    new MutationObserver(() => sync(o)).observe(host, { attributes: true, attributeFilter: ['data-state'] });
  }

  const tint = new THREE.Color();
  function recolor(o) {
    if (!themeOrb) readTheme();
    const arr = o.particles.geometry.attributes.color.array;
    for (let i = 0; i < o.rnd.length / 2; i++) {
      const hue = (((themeOrb.hue - 0.1 + o.rnd[i * 2] * 0.2) % 1) + 1) % 1;
      tint.setHSL(hue, 0.7, 0.5 + o.rnd[i * 2 + 1] * 0.3);
      arr[i * 3] = tint.r; arr[i * 3 + 1] = tint.g; arr[i * 3 + 2] = tint.b;
    }
    o.particles.geometry.attributes.color.needsUpdate = true;
    o.stars.material.color.set(themeOrb.star);
    const old = o.halo.material.map;
    o.halo.material.map = radialTexture(themeOrb.halo, 128); o.halo.material.needsUpdate = true;
    if (old) old.dispose();
  }
  window.addEventListener('eden-theme', () => { readTheme(); orbs.forEach(recolor); kick(); });

  function start() { readTheme(); document.querySelectorAll('.orb').forEach(mount); }
  document.addEventListener('visibilitychange', () => { if (!document.hidden) kick(); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();

  window.EdenOrb = { states: Object.keys(PRESETS), map: EDEN_TO_MERCURY };
})();
