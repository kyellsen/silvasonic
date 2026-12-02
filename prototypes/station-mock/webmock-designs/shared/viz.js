/* Silvasonic mock graphics kit. Exposes window.VIZ.
   - Spectrograms are drawn procedurally on <canvas> (no images needed).
   - Charts return SVG strings; colours come from CSS variables so every theme works.
   - VIZ.play() synthesises the call with WebAudio (bats are time-expanded x10). */
(function (G) {
  'use strict';
  const S = G.SILVA;
  const rngOf = S.rng;

  /* ---------- colormaps ---------- */
  const MAPS = {
    magma: [[0, 0, 4], [28, 16, 68], [79, 18, 123], [129, 37, 129], [181, 54, 122], [229, 80, 100], [251, 135, 97], [254, 194, 135], [252, 253, 191]],
    viridis: [[68, 1, 84], [72, 36, 117], [65, 68, 135], [53, 95, 141], [42, 120, 142], [33, 144, 141], [34, 168, 132], [68, 191, 112], [122, 209, 81], [189, 223, 38], [253, 231, 37]],
    ink: [[247, 248, 250], [205, 214, 232], [143, 162, 207], [82, 99, 172], [38, 46, 108], [9, 11, 42]],
    ice: [[5, 12, 24], [10, 40, 70], [20, 90, 120], [60, 160, 170], [170, 225, 220], [250, 255, 250]],
    dusk: [[14, 12, 30], [44, 30, 88], [96, 52, 140], [168, 78, 140], [236, 120, 110], [255, 196, 120]],
  };
  const lutCache = {};
  function lut(name) {
    if (lutCache[name]) return lutCache[name];
    const stops = Array.isArray(name) ? name : MAPS[name] || MAPS.magma;
    const out = new Uint8ClampedArray(256 * 3);
    for (let i = 0; i < 256; i++) {
      const p = (i / 255) * (stops.length - 1), k = Math.min(stops.length - 2, Math.floor(p)), f = p - k;
      for (let c = 0; c < 3; c++) out[i * 3 + c] = stops[k][c] + (stops[k + 1][c] - stops[k][c]) * f;
    }
    if (typeof name === 'string') lutCache[name] = out;
    return out;
  }

  /* ---------- call generators: ridges = polylines of [t seconds, f kHz] ---------- */
  const R = (pts, a, w, h) => ({ pts, a: a == null ? 1 : a, w: w || 0.16, h: h || 2 });
  const CALLS = {
    flute(r) { const o = []; let t = 0.05; for (let i = 0; i < 4; i++) { const f = 2.0 + r() * 1.6, l = 0.26 + r() * 0.2; o.push(R([[t, f], [t + l * 0.5, f + 0.5 + r() * 0.7], [t + l, f - 0.3]], 1, 0.15, 3)); t += l + 0.09 + r() * 0.1; } for (let i = 0; i < 8; i++) { const f = 3.4 + r() * 2.6; o.push(R([[t, f], [t + 0.06, f + (r() - 0.5) * 1.4]], 0.6, 0.11, 2)); t += 0.075; } return { dur: t + 0.1, ridges: o }; },
    tiba(r) { const o = []; let t = 0.05; for (let i = 0; i < 5; i++) { o.push(R([[t, 5.4], [t + 0.07, 4.6]], 0.9, 0.2, 2)); o.push(R([[t + 0.15, 3.7], [t + 0.28, 3.5]], 0.8, 0.25, 3)); t += 0.5 + r() * 0.05; } return { dur: t, ridges: o }; },
    tinkle(r) { const o = []; let t = 0.05; for (let i = 0; i < 12; i++) { const f = 7.6 - i * 0.28 + (r() - 0.5) * 1.5; o.push(R([[t, f + 0.9], [t + 0.07, f]], 0.8, 0.1, 1)); t += 0.1 + r() * 0.08; } return { dur: t + 0.1, ridges: o }; },
    bluetit(r) { const o = []; let t = 0.05; for (let i = 0; i < 3; i++) { o.push(R([[t, 6.2], [t + 0.08, 7.4]], 0.9, 0.12, 1)); t += 0.14; } for (let i = 0; i < 14; i++) { o.push(R([[t, 7.0 + (i % 2)], [t + 0.03, 6.4 + (i % 2)]], 0.7, 0.12, 1)); t += 0.045; } return { dur: t + 0.1, ridges: o }; },
    chaffinch(r) { const o = []; let t = 0.05; for (let i = 0; i < 9; i++) { const f = 6.6 - i * 0.38; o.push(R([[t, f + 0.5], [t + 0.07, f - 0.4]], 0.9, 0.16, 2)); t += 0.11; } o.push(R([[t + 0.05, 3.2], [t + 0.16, 6.6], [t + 0.26, 4.8]], 1, 0.16, 2)); return { dur: t + 0.4, ridges: o }; },
    chiffchaff(r) { const o = []; let t = 0.05; for (let i = 0; i < 7; i++) { o.push(R([[t, 5.8], [t + 0.09, 5.5]], 0.85, 0.2, 2)); o.push(R([[t + 0.2, 4.4], [t + 0.3, 4.2]], 0.85, 0.2, 2)); t += 0.5 + r() * 0.08; } return { dur: t, ridges: o }; },
    warble(r) { const o = []; let t = 0.05; for (let i = 0; i < 22; i++) { const f = 2.6 + r() * 3.4; o.push(R([[t, f], [t + 0.07, f + (r() - 0.4) * 1.6]], 0.55 + i * 0.02, 0.12, 2)); t += 0.075 + r() * 0.03; } return { dur: t + 0.1, ridges: o }; },
    wren(r) { const o = []; let t = 0.05; for (let i = 0; i < 26; i++) { const f = 5.4 + Math.sin(i / 2.2) * 1.8 + (r() - 0.5); o.push(R([[t, f + 0.8], [t + 0.04, f - 0.6]], 0.95, 0.18, 2)); t += 0.055; } return { dur: t + 0.1, ridges: o }; },
    coo(r) { const o = []; let t = 0.1; [0.32, 0.22, 0.22, 0.22, 0.4].forEach((l, i) => { o.push(R([[t, 0.52], [t + l, i === 4 ? 0.44 : 0.5]], 1, 0.06, 5)); t += l + 0.07; }); return { dur: t + 0.1, ridges: o }; },
    thrush(r) { const o = []; let t = 0.05; for (let p = 0; p < 4; p++) { const f = 2.4 + r() * 2.4, len = 0.34; for (let k = 0; k < 3; k++) { o.push(R([[t, f], [t + len * 0.4, f + 1.2], [t + len, f + 0.3]], 0.95, 0.14, 3)); t += len + 0.04; } t += 0.14; } return { dur: t, ridges: o }; },
    dunnock(r) { const o = []; let t = 0.05; for (let i = 0; i < 24; i++) { const f = 5.2 + r() * 3; o.push(R([[t, f], [t + 0.05, f + (r() - 0.5) * 2]], 0.7, 0.1, 1)); t += 0.055; } return { dur: t + 0.1, ridges: o }; },
    jay() { const o = []; let t = 0.1; for (let i = 0; i < 2; i++) { o.push(R([[t, 1.2], [t + 0.35, 1.1]], 1, 0.9, 6)); t += 0.55; } return { dur: t, ridges: o }; },
    drum() { const o = []; let t = 0.05; for (let i = 0; i < 22; i++) { o.push(R([[t, 0.6], [t + 0.012, 8]], 0.9, 0.5, 1)); t += 0.04; } return { dur: t + 0.1, ridges: o }; },
    owl() { const o = []; let t = 0.1; [[0.5, 0.52, 0.48], [0.25, 0.5, 0.5], [1.2, 0.5, 0.42]].forEach((n) => { o.push(R([[t, n[1]], [t + n[0], n[2]]], 1, 0.05, 6)); t += n[0] + 0.28; }); return { dur: t, ridges: o }; },
    redstart(r) { const o = []; let t = 0.05; o.push(R([[t, 6.6], [t + 0.16, 6.8]], 0.7, 0.1, 1)); t += 0.24; for (let i = 0; i < 4; i++) { const f = 3.8 + r() * 1.6; o.push(R([[t, f], [t + 0.14, f + 1.2], [t + 0.2, f + 0.4]], 0.95, 0.14, 2)); t += 0.24; } return { dur: t + 0.2, ridges: o }; },
    /* bats (kHz up to ~90); time in seconds, calls are a few ms long, repeated */
    qcf45() { return batTrain(5, 0.11, [[0, 70], [0.0014, 52], [0.006, 45]]); },
    qcf55() { return batTrain(5, 0.1, [[0, 78], [0.0014, 60], [0.006, 55]]); },
    qcf39() { return batTrain(5, 0.12, [[0, 62], [0.002, 44], [0.007, 39]]); },
    qcf27() { return batTrain(4, 0.17, [[0, 48], [0.003, 32], [0.009, 27]]); },
    qcf20() { return batTrain(3, 0.3, [[0, 26], [0.004, 21], [0.012, 19.5]]); },
    fmsweep() { return batTrain(6, 0.09, [[0, 88], [0.003, 34]]); },
    plecotus() { return batTrain(4, 0.16, [[0, 54], [0.003, 22]]); },
  };
  function batTrain(n, gap, pts) {
    const o = []; let t = 0.03;
    for (let i = 0; i < n; i++) {
      // call shapes are drawn x3.5 longer than real so they stay legible; playback time-expansion is x10
      o.push(R(pts.map((p) => [t + p[0] * 3.5, p[1]]), i % 3 === 1 ? 0.75 : 1, 2.4, 2));
      t += gap * (i === n - 2 ? 0.45 : 1);
    }
    return { dur: t + 0.05, ridges: o };
  }
  function callFor(speciesId, seed) {
    const s = S.byId[speciesId];
    const r = rngOf(((seed || 0) + S.hash(speciesId)) >>> 0);
    return CALLS[s ? s.call : 'flute'](r);
  }

  /* ---------- spectrogram rendering ---------- */
  const redraws = new WeakMap();
  function paint(canvas, o) {
    const dpr = Math.min(2, G.devicePixelRatio || 1);
    const cw = Math.max(40, canvas.clientWidth || +canvas.getAttribute('width') || 300);
    const ch = Math.max(24, canvas.clientHeight || +canvas.getAttribute('height') || 120);
    const W = Math.round(cw * dpr * (o.scale || 1)), H = Math.round(ch * dpr * (o.scale || 1));
    if (canvas.width !== W || canvas.height !== H) { canvas.width = W; canvas.height = H; }
    const ctx = canvas.getContext('2d');
    const kind = o.kind || (S.byId[o.species] ? S.byId[o.species].kind : 'bird');
    const fmin = o.fmin != null ? o.fmin : kind === 'bat' ? 10 : 0;
    const fmax = o.fmax != null ? o.fmax : kind === 'bat' ? 100 : 10;
    const calls = o.calls || [{ at: 0, call: o.call || callFor(o.species, o.seed), gain: 1 }];
    const span = o.span || Math.max.apply(null, calls.map((c) => c.at + c.call.dur)) + (o.pad == null ? 0.15 : o.pad);
    const r = rngOf((o.seed || 1) + 17);
    const E = new Float32Array(W * H);
    const noise = o.noise == null ? 0.16 : o.noise;
    for (let i = 0; i < E.length; i++) E[i] = noise * (0.35 + r() * 0.65);
    const fy = (f) => H - ((f - fmin) / (fmax - fmin)) * H;
    calls.forEach((c) => {
      c.call.ridges.forEach((rd) => {
        for (let k = 0; k < rd.pts.length - 1; k++) {
          const [t0, f0] = rd.pts[k], [t1, f1] = rd.pts[k + 1];
          const x0 = Math.floor(((c.at + t0) / span) * W), x1 = Math.max(x0 + 1, Math.ceil(((c.at + t1) / span) * W));
          for (let x = Math.max(0, x0); x < Math.min(W, x1); x++) {
            const u = (x - x0) / Math.max(1, x1 - x0), f = f0 + (f1 - f0) * u;
            const env = Math.sin(Math.PI * Math.min(1, Math.max(0.02, (x - x0 + 0.5) / (x1 - x0 + 0.5)))) * 0.5 + 0.5;
            for (let hm = 1; hm <= rd.h; hm++) {
              const fh = f * hm; if (fh > fmax || fh < fmin) continue;
              const y = fy(fh), wpx = Math.max(1, (rd.w * hm * 0.6 / (fmax - fmin)) * H), amp = (rd.a * (c.gain || 1) * env) / Math.pow(hm, 0.9);
              const ya = Math.max(0, Math.floor(y - wpx * 3)), yb = Math.min(H - 1, Math.ceil(y + wpx * 3));
              for (let yy = ya; yy <= yb; yy++) { const d = (yy - y) / wpx; E[yy * W + x] += amp * Math.exp(-0.5 * d * d); }
            }
          }
        }
      });
    });
    const img = ctx.createImageData(W, H), map = lut(o.cmap || 'magma'), gamma = o.gamma || 0.8, floor = o.floor == null ? 0.02 : o.floor;
    for (let i = 0; i < E.length; i++) {
      let v = Math.min(1, Math.max(0, E[i] - floor)); v = Math.pow(v, gamma);
      const k = Math.round(v * 255) * 3;
      img.data[i * 4] = map[k]; img.data[i * 4 + 1] = map[k + 1]; img.data[i * 4 + 2] = map[k + 2]; img.data[i * 4 + 3] = 255;
    }
    ctx.putImageData(img, 0, 0);
    return { span, fmin, fmax };
  }
  /** Draw a spectrogram into a canvas. Options: species, seed, cmap, kind, fmin, fmax, noise, calls, span.
      Redraws itself when the canvas is resized. Returns {span, fmin, fmax}. */
  function spectro(canvas, o) {
    o = o || {};
    const info = paint(canvas, o);
    if (!redraws.has(canvas) && typeof ResizeObserver !== 'undefined') {
      let last = canvas.clientWidth + 'x' + canvas.clientHeight, raf = 0;
      const ro = new ResizeObserver(() => {
        const now = canvas.clientWidth + 'x' + canvas.clientHeight;
        if (now === last) return; last = now; cancelAnimationFrame(raf);
        raf = requestAnimationFrame(() => paint(canvas, redraws.get(canvas).o));
      });
      ro.observe(canvas); redraws.set(canvas, { o, ro });
    } else if (redraws.has(canvas)) { redraws.get(canvas).o = o; }
    return info;
  }
  /** Scrolling live spectrogram: renders a long strip once and pans over it. Returns {stop}. */
  function live(canvas, o) {
    o = o || {};
    const kind = o.kind || 'bird';
    const pool = (kind === 'bat' ? S.bats : S.birds).filter((s) => s.rate > 0 && s.id !== 'strix-aluco');
    const r = rngOf(o.seed || 5), calls = [];
    const span = o.span || 30; let t = 0.5;
    while (t < span - 3) { const sp = pool[Math.floor(Math.pow(r(), 1.6) * pool.length)]; const c = callFor(sp.id, Math.floor(r() * 1e5)); calls.push({ at: t, call: c, gain: 0.7 + r() * 0.5 }); t += c.dur + 0.4 + r() * 2.6; }
    const strip = document.createElement('canvas');
    const cw = canvas.clientWidth || 600, ch = canvas.clientHeight || 160;
    strip.style.cssText = 'position:absolute;width:' + cw * (span / (o.window || 12)) + 'px;height:' + ch + 'px;left:-99999px';
    document.body.appendChild(strip);
    paint(strip, { calls, span, cmap: o.cmap, kind, noise: o.noise == null ? 0.2 : o.noise, seed: o.seed || 5, pad: 0 });
    const ctx = canvas.getContext('2d'); let stopped = false, start = performance.now();
    function frame(ts) {
      if (!stopped && !canvas.isConnected) { stopped = true; strip.remove(); }
      if (stopped) return;
      const dpr = Math.min(2, G.devicePixelRatio || 1), w = Math.round((canvas.clientWidth || cw) * dpr), h = Math.round((canvas.clientHeight || ch) * dpr);
      if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
      const view = strip.width * ((o.window || 12) / span), off = (((ts - start) / 1000) * (view / (o.window || 12)) * (o.speed || 1)) % strip.width;
      ctx.clearRect(0, 0, w, h);
      const sw = Math.min(view, strip.width - off);
      ctx.drawImage(strip, off, 0, sw, strip.height, 0, 0, (sw / view) * w, h);
      if (sw < view) ctx.drawImage(strip, 0, 0, view - sw, strip.height, (sw / view) * w, 0, ((view - sw) / view) * w, h);
      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
    return { stop() { stopped = true; strip.remove(); } };
  }
  /** Mirrored amplitude bars for a waveform; colour from the canvas' CSS `color`. */
  function wave(canvas, o) {
    o = o || {};
    const dpr = Math.min(2, G.devicePixelRatio || 1), W = (canvas.width = Math.round((canvas.clientWidth || 300) * dpr)), H = (canvas.height = Math.round((canvas.clientHeight || 48) * dpr));
    const ctx = canvas.getContext('2d'), call = o.call || callFor(o.species, o.seed), bars = Math.floor(W / (3 * dpr)), r = rngOf((o.seed || 3) + 5);
    ctx.fillStyle = getComputedStyle(canvas).color; ctx.clearRect(0, 0, W, H);
    for (let i = 0; i < bars; i++) {
      const t = (i / bars) * call.dur; let a = 0.04;
      call.ridges.forEach((rd) => { const t0 = rd.pts[0][0], t1 = rd.pts[rd.pts.length - 1][0]; if (t >= t0 && t <= t1) a = Math.max(a, rd.a * Math.sin(Math.PI * (t - t0) / (t1 - t0 + 1e-6))); });
      const h = Math.max(2 * dpr, a * (0.55 + r() * 0.45) * H * 0.9);
      ctx.fillRect(i * 3 * dpr, (H - h) / 2, 2 * dpr, h);
    }
  }

  /* ---------- sound ---------- */
  let ac = null, active = [];
  function play(o) {
    o = o || {}; stopAll();
    const call = o.call || callFor(o.species, o.seed), kind = o.kind || (S.byId[o.species] ? S.byId[o.species].kind : 'bird');
    const Ctx = G.AudioContext || G.webkitAudioContext; if (!Ctx) return { dur: call.dur, stop() {} };
    ac = ac || new Ctx(); if (ac.state === 'suspended') ac.resume();
    const bat = kind === 'bat', tx = bat ? 10 : 1, t0 = ac.currentTime + 0.05, master = ac.createGain();
    master.gain.value = 0.12 * (o.volume == null ? 1 : o.volume); master.connect(ac.destination);
    call.ridges.forEach((rd) => {
      const osc = ac.createOscillator(), g = ac.createGain(), pts = rd.pts;
      osc.type = 'sine'; osc.connect(g); g.connect(master);
      const ts = pts.map((p) => t0 + p[0] * tx), fs = pts.map((p) => Math.max(80, (p[1] * 1000) / (bat ? 10 : 1)));
      osc.frequency.setValueAtTime(fs[0], ts[0]); for (let i = 1; i < pts.length; i++) osc.frequency.linearRampToValueAtTime(fs[i], ts[i]);
      const end = ts[ts.length - 1] + 0.02; g.gain.setValueAtTime(0, ts[0]); g.gain.linearRampToValueAtTime(rd.a * 0.8, ts[0] + Math.min(0.015, (end - ts[0]) / 3)); g.gain.linearRampToValueAtTime(0, end);
      osc.start(ts[0]); osc.stop(end + 0.02); active.push(osc);
    });
    return { dur: call.dur * tx, stop: stopAll };
  }
  function stopAll() { active.forEach((n) => { try { n.stop(); } catch (e) { /* already stopped */ } }); active = []; }

  /* ---------- SVG charts ---------- */
  const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
  const css = (v) => (v && v.indexOf('var(') === 0 ? v : v || 'currentColor');
  const f1 = (n) => Math.round(n * 10) / 10;
  function scaleOf(values, o) {
    const mn = o.min != null ? o.min : Math.min.apply(null, values), mx = o.max != null ? o.max : Math.max.apply(null, values);
    return { mn, mx: mx === mn ? mn + 1 : mx };
  }
  /** Small trend line. */
  function spark(values, o) {
    o = o || {}; const w = o.w || 120, h = o.h || 32, p = 3, { mn, mx } = scaleOf(values, o), c = css(o.color);
    const pts = values.map((v, i) => [p + (i / (values.length - 1)) * (w - 2 * p), h - p - ((v - mn) / (mx - mn)) * (h - 2 * p)]);
    const d = pts.map((q, i) => (i ? 'L' : 'M') + f1(q[0]) + ' ' + f1(q[1])).join('');
    const last = pts[pts.length - 1];
    return '<svg class="viz-spark" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-hidden="true" style="width:100%;height:auto;max-width:' + w + 'px;overflow:visible">' +
      (o.fill === false ? '' : '<path d="' + d + 'L' + f1(last[0]) + ' ' + h + 'L' + f1(pts[0][0]) + ' ' + h + 'Z" style="fill:' + c + ';fill-opacity:.14"/>') +
      '<path d="' + d + '" style="fill:none;stroke:' + c + ';stroke-width:1.75;stroke-linecap:round;stroke-linejoin:round"/>' +
      (o.last === false ? '' : '<circle cx="' + f1(last[0]) + '" cy="' + f1(last[1]) + '" r="2.8" style="fill:' + c + '"/>') + '</svg>';
  }
  /** Multi-series line/area chart with axes. series: [{name, values, color, fill, dash}], labels: x labels (same length). */
  function line(o) {
    const w = o.w || 640, h = o.h || 220, L = o.left == null ? 40 : o.left, Rt = o.right == null ? 26 : o.right, T = 12, B = 26, series = o.series;
    const all = [].concat.apply([], series.map((s) => s.values)); const { mn, mx } = scaleOf(all, o);
    const n = series[0].values.length, X = (i) => L + (i / (n - 1)) * (w - L - Rt), Y = (v) => T + (1 - (v - mn) / (mx - mn)) * (h - T - B);
    const ticks = o.ticks || 4, fmt = o.fmt || ((v) => S.fmt.n(v, mx - mn < 10 ? 1 : 0));
    let g = '';
    for (let i = 0; i <= ticks; i++) { const v = mn + ((mx - mn) * i) / ticks, y = Y(v); g += '<line x1="' + L + '" x2="' + (w - Rt) + '" y1="' + f1(y) + '" y2="' + f1(y) + '" style="stroke:var(--grid, currentColor);stroke-opacity:' + (o.gridOpacity || 0.14) + '"/><text x="' + (L - 8) + '" y="' + f1(y + 3.5) + '" text-anchor="end" style="font:10.5px var(--font-data, system-ui);fill:var(--muted, currentColor);fill-opacity:.85">' + esc(fmt(v)) + '</text>'; }
    const every = o.every || Math.ceil(n / 6);
    (o.labels || []).forEach((lb, i) => { if (i % every === 0) g += '<text x="' + f1(X(i)) + '" y="' + (h - 7) + '" text-anchor="middle" style="font:10.5px var(--font-data, system-ui);fill:var(--muted, currentColor);fill-opacity:.85">' + esc(lb) + '</text>'; });
    series.forEach((s) => {
      const c = css(s.color), d = s.values.map((v, i) => (i ? 'L' : 'M') + f1(X(i)) + ' ' + f1(Y(v))).join('');
      if (s.fill) g += '<path d="' + d + 'L' + f1(X(n - 1)) + ' ' + f1(Y(mn)) + 'L' + f1(X(0)) + ' ' + f1(Y(mn)) + 'Z" style="fill:' + c + ';fill-opacity:' + (s.fillOpacity || 0.16) + '"/>';
      g += '<path d="' + d + '" style="fill:none;stroke:' + c + ';stroke-width:' + (s.width || 2) + ';stroke-linejoin:round;stroke-linecap:round' + (s.dash ? ';stroke-dasharray:' + s.dash : '') + '"/>';
      if (s.last !== false) g += '<circle cx="' + f1(X(n - 1)) + '" cy="' + f1(Y(s.values[n - 1])) + '" r="3.2" style="fill:' + c + '"/>';
    });
    return '<svg class="viz-line" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="' + esc(o.label || 'Diagramm') + '" style="width:100%;height:auto;display:block">' + g + '</svg>';
  }
  /** Vertical bars. values[], labels[]; highlight = index. */
  function bars(o) {
    const w = o.w || 640, h = o.h || 180, L = 28, T = 10, B = 24, n = o.values.length, mx = o.max || Math.max.apply(null, o.values) || 1, bw = (w - L - 6) / n, c = css(o.color);
    let g = '';
    for (let i = 0; i <= 3; i++) { const y = T + (1 - i / 3) * (h - T - B); g += '<line x1="' + L + '" x2="' + w + '" y1="' + f1(y) + '" y2="' + f1(y) + '" style="stroke:var(--grid, currentColor);stroke-opacity:.14"/><text x="' + (L - 6) + '" y="' + f1(y + 3.5) + '" text-anchor="end" style="font:10.5px var(--font-data, system-ui);fill:var(--muted, currentColor)">' + S.fmt.n((mx * i) / 3) + '</text>'; }
    o.values.forEach((v, i) => {
      const bh = (v / mx) * (h - T - B), x = L + i * bw + bw * 0.16;
      g += '<rect x="' + f1(x) + '" y="' + f1(h - B - bh) + '" width="' + f1(bw * 0.68) + '" height="' + f1(bh) + '" rx="2" style="fill:' + c + ';fill-opacity:' + (o.highlight == null || o.highlight === i ? 1 : 0.35) + '"/>';
      if (!o.labels || i % (o.every || 1) === 0) g += '<text x="' + f1(x + bw * 0.34) + '" y="' + (h - 7) + '" text-anchor="middle" style="font:10.5px var(--font-data, system-ui);fill:var(--muted, currentColor)">' + esc(o.labels ? o.labels[i] : i) + '</text>';
    });
    return '<svg class="viz-bars" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="' + esc(o.label || 'Balkendiagramm') + '" style="width:100%;height:auto;display:block">' + g + '</svg>';
  }
  /** Heatmap: matrix[rows][cols]; fill-opacity encodes value. */
  function heat(o) {
    const m = o.matrix, rows = m.length, cols = m[0].length, w = o.w || 640, L = o.left == null ? 64 : o.left, T = 4, B = o.hideCols ? 4 : 22, cw = (w - L - 4) / cols, ch = o.cell || 22, h = T + rows * ch + B;
    const mx = o.max || Math.max.apply(null, [].concat.apply([], m)) || 1, c = css(o.color || 'var(--accent)');
    let g = '';
    m.forEach((row, r) => {
      g += '<text x="' + (L - 8) + '" y="' + f1(T + r * ch + ch / 2 + 3.5) + '" text-anchor="end" style="font:10.5px var(--font-data, system-ui);fill:var(--muted, currentColor)">' + esc(o.rowLabels ? o.rowLabels[r] : r) + '</text>';
      row.forEach((v, k) => { g += '<rect x="' + f1(L + k * cw + 1) + '" y="' + (T + r * ch + 1) + '" width="' + f1(cw - 2) + '" height="' + (ch - 2) + '" rx="' + (o.radius == null ? 3 : o.radius) + '" style="fill:' + (v ? c : 'var(--grid, currentColor)') + ';fill-opacity:' + (v ? f1(0.12 + 0.88 * Math.pow(v / mx, 0.7)) : 0.07) + '"><title>' + esc((o.rowLabels ? o.rowLabels[r] : '') + ' ' + k + ' Uhr: ' + v) + '</title></rect>'; });
    });
    if (!o.hideCols) for (let k = 0; k < cols; k += o.colEvery || 3) g += '<text x="' + f1(L + k * cw + cw / 2) + '" y="' + (h - 6) + '" text-anchor="middle" style="font:10.5px var(--font-data, system-ui);fill:var(--muted, currentColor)">' + (o.colLabels ? o.colLabels[k] : k) + '</text>';
    return '<svg class="viz-heat" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="' + esc(o.label || 'Aktivität nach Stunde') + '" style="width:100%;height:auto;display:block">' + g + '</svg>';
  }
  /** Ring gauge. */
  function radial(pct, o) {
    o = o || {}; const size = o.size || 96, sw = o.stroke || 10, r = (size - sw) / 2, circ = 2 * Math.PI * r, v = Math.max(0, Math.min(1, pct / 100));
    return '<svg class="viz-radial" viewBox="0 0 ' + size + ' ' + size + '" role="img" aria-label="' + esc(o.label || Math.round(pct) + ' Prozent') + '" style="width:100%;height:auto;max-width:' + size + 'px;display:block">' +
      '<circle cx="' + size / 2 + '" cy="' + size / 2 + '" r="' + r + '" style="fill:none;stroke:' + css(o.track || 'var(--grid, currentColor)') + ';stroke-opacity:' + (o.track ? 1 : 0.18) + ';stroke-width:' + sw + '"/>' +
      '<circle cx="' + size / 2 + '" cy="' + size / 2 + '" r="' + r + '" transform="rotate(-90 ' + size / 2 + ' ' + size / 2 + ')" style="fill:none;stroke:' + css(o.color || 'var(--accent)') + ';stroke-width:' + sw + ';stroke-linecap:round;stroke-dasharray:' + f1(circ * v) + ' ' + f1(circ) + '"/>' +
      (o.text === false ? '' : '<text x="50%" y="50%" text-anchor="middle" dominant-baseline="central" style="font:600 ' + size * 0.22 + 'px var(--font-data, system-ui);fill:currentColor">' + esc(o.text || Math.round(pct) + '%') + '</text>') + '</svg>';
  }
  /** Donut from [{v,color,label}]. */
  function donut(items, o) {
    o = o || {}; const size = o.size || 120, sw = o.stroke || 16, r = (size - sw) / 2, circ = 2 * Math.PI * r, tot = items.reduce((a, b) => a + b.v, 0); let acc = 0, g = '';
    items.forEach((it) => { const len = (it.v / tot) * circ; g += '<circle cx="' + size / 2 + '" cy="' + size / 2 + '" r="' + r + '" transform="rotate(' + f1((acc / circ) * 360 - 90) + ' ' + size / 2 + ' ' + size / 2 + ')" style="fill:none;stroke:' + css(it.color) + ';stroke-width:' + sw + ';stroke-dasharray:' + f1(Math.max(0, len - 2)) + ' ' + f1(circ) + '"><title>' + esc(it.label || '') + '</title></circle>'; acc += len; });
    return '<svg class="viz-donut" viewBox="0 0 ' + size + ' ' + size + '" role="img" aria-label="' + esc(o.label || 'Verteilung') + '" style="width:100%;height:auto;max-width:' + size + 'px;display:block">' + g + '</svg>';
  }
  /** Segmented level meter for a dB value (-60..0). */
  function meter(db, o) {
    o = o || {}; const segs = o.segs || 28, w = o.w || 220, h = o.h || 10, gap = 2, sw = (w - gap * (segs - 1)) / segs, lit = Math.round(((Math.max(-60, Math.min(0, db)) + 60) / 60) * segs); let g = '';
    for (let i = 0; i < segs; i++) { const hot = i > segs * 0.9 ? 'var(--bad, #e5484d)' : i > segs * 0.75 ? 'var(--warn, #f5a524)' : css(o.color || 'var(--good, #30a46c)'); g += '<rect x="' + f1(i * (sw + gap)) + '" y="0" width="' + f1(sw) + '" height="' + h + '" rx="1.5" style="fill:' + (i < lit ? hot : 'var(--grid, currentColor)') + ';fill-opacity:' + (i < lit ? 1 : 0.14) + '"/>'; }
    return '<svg class="viz-meter" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="Pegel ' + db + ' dB" style="width:100%;height:auto;display:block">' + g + '</svg>';
  }
  /** Sun arc for the day: rise/set hours (decimal) and now (decimal). */
  function dayArc(o) {
    const w = o.w || 260, h = o.h || 90, pad = 14, rise = o.rise, set = o.set, now = o.now, cx = w / 2, base = h - 14, rx = w / 2 - pad, ry = h - 30;
    const p = (hr) => { const u = Math.max(0, Math.min(1, (hr - rise) / (set - rise))); const a = Math.PI * (1 - u); return [cx + rx * Math.cos(a), base - ry * Math.sin(a)]; };
    const x = p(now), up = now >= rise && now <= set;
    return '<svg class="viz-dayarc" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="Sonnenstand" style="width:100%;height:auto;display:block">' +
      '<path d="M' + (cx - rx) + ' ' + base + 'A' + rx + ' ' + ry + ' 0 0 1 ' + (cx + rx) + ' ' + base + '" style="fill:none;stroke:var(--grid, currentColor);stroke-opacity:.4;stroke-dasharray:3 4;stroke-width:1.5"/>' +
      '<line x1="' + (cx - rx - 8) + '" x2="' + (cx + rx + 8) + '" y1="' + base + '" y2="' + base + '" style="stroke:var(--grid, currentColor);stroke-opacity:.4"/>' +
      '<circle cx="' + f1(x[0]) + '" cy="' + f1(x[1]) + '" r="6" style="fill:' + (up ? css(o.sun || 'var(--accent)') : 'var(--muted, currentColor)') + '"/>' +
      '<text x="' + (cx - rx) + '" y="' + (h - 1) + '" text-anchor="middle" style="font:10.5px var(--font-data, system-ui);fill:var(--muted, currentColor)">' + esc(o.riseLabel || '') + '</text><text x="' + (cx + rx) + '" y="' + (h - 1) + '" text-anchor="middle" style="font:10.5px var(--font-data, system-ui);fill:var(--muted, currentColor)">' + esc(o.setLabel || '') + '</text></svg>';
  }
  /** Abstract site map (no map tiles): contour lines, a stream and microphone markers. */
  function sitemap(o) {
    o = o || {}; const w = o.w || 480, h = o.h || 300, r = rngOf(o.seed || 21); let g = '';
    for (let k = 0; k < 9; k++) {
      const cx = w * (0.55 + (r() - 0.5) * 0.1), cy = h * (0.45 + (r() - 0.5) * 0.1), rx = 30 + k * 26, ry = 22 + k * 19, pts = [];
      for (let a = 0; a < 24; a++) { const t = (a / 24) * Math.PI * 2, j = 1 + (Math.sin(t * 3 + k) * 0.08 + Math.cos(t * 2 + k * 1.7) * 0.07); pts.push([cx + Math.cos(t) * rx * j, cy + Math.sin(t) * ry * j]); }
      g += '<path d="M' + pts.map((p) => f1(p[0]) + ' ' + f1(p[1])).join('L') + 'Z" style="fill:none;stroke:var(--grid, currentColor);stroke-opacity:' + (0.1 + k * 0.012) + ';stroke-width:1"/>';
    }
    g += '<path d="M' + -10 + ' ' + h * 0.78 + 'C' + w * 0.25 + ' ' + h * 0.62 + ' ' + w * 0.4 + ' ' + h * 0.92 + ' ' + w * 0.62 + ' ' + h * 0.74 + 'S' + w * 0.9 + ' ' + h * 0.62 + ' ' + (w + 10) + ' ' + h * 0.7 + '" style="fill:none;stroke:' + css(o.water || 'var(--brand, var(--accent))') + ';stroke-opacity:.45;stroke-width:6;stroke-linecap:round"/>';
    g += '<rect x="' + w * 0.38 + '" y="' + h * 0.28 + '" width="' + w * 0.22 + '" height="' + h * 0.3 + '" rx="4" style="fill:var(--grid, currentColor);fill-opacity:.16"/>';
    (o.mics || []).forEach((m) => { const x = m.pos[0] * w, y = m.pos[1] * h; g += '<circle cx="' + f1(x) + '" cy="' + f1(y) + '" r="16" style="fill:' + css(o.pin || 'var(--brand, var(--accent))') + ';fill-opacity:.15"/><circle cx="' + f1(x) + '" cy="' + f1(y) + '" r="6" style="fill:' + css(o.pin || 'var(--brand, var(--accent))') + '"/>' + (o.labels === false ? '' : '<text x="' + f1(x + 12) + '" y="' + f1(y + 4) + '" style="font:600 11px var(--font-data, system-ui);fill:currentColor">' + esc(m.name) + '</text>'); });
    return '<svg class="viz-map" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="Lageplan der Station" style="width:100%;height:100%;display:block" preserveAspectRatio="xMidYMid slice">' + g + '</svg>';
  }
  /** Fallback art for species without a photo: spectrogram on a tinted canvas. Returns style string for a <canvas>. */
  function hsl(h, s, l, a) { return 'hsl(' + h + ' ' + s + '% ' + l + '%' + (a == null ? '' : ' / ' + a) + ')'; }

  G.VIZ = { MAPS, lut, CALLS, callFor, spectro, live, wave, play, stopAll, spark, line, bars, heat, radial, donut, meter, dayArc, sitemap, hsl };
})(typeof window !== 'undefined' ? window : globalThis);
