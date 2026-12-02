cd /tmp/claude-1000/-var-home-kyellsen-code-apps-silvasonic/84bc6dfe-3104-4fe5-adc2-874456dfc35e/scratchpad/webmock-designs && python3 - <<'EOF'
import pathlib
p = pathlib.Path('shared/data.js'); s = p.read_text()
def sub(a, b):
    global s
    assert s.count(a) == 1, (a[:70], s.count(a)); s = s.replace(a, b)
sub("if ((h >= 22 || h < 3) && s.id !== 'erithacus-rubecula') v *= 0.06; // most songbirds are silent at night",
    "if (s.id !== 'erithacus-rubecula') { if (h >= 22 || h < 3) v = 0; else if (h === 3) v *= 0.35; } // songbirds are silent at night; the chorus starts after 03:00")
sub("if (s.isNew) { s.hourly = s.hourly.map((row, d) => row.map(() => 0)); s.hourly[6][5] = 2; }",
    "if (s.isNew) { s.hourly = s.hourly.map((row) => row.map(() => 0)); s.hourly[6][5] = 1; s.hourly[6][6] = 1; }")
sub("const count = Math.min(40, s.hourly[dayIdx][h]);", "const count = s.isNew ? 0 : Math.min(150, s.hourly[dayIdx][h]);")
sub("detections.push({ id: 0, t: T0 - 14 * 60e3, species: rc.id, kind: 'bird', conf: 0.91, mic: 'mic-terrasse', seed: 4242, dur: 3, reviewed: null });",
    "detections.push({ id: 0, t: T0 - 14 * 60e3, species: rc.id, kind: 'bird', conf: 0.91, mic: 'mic-terrasse', seed: 4242, dur: 3, reviewed: null });\n    detections.push({ id: 0, t: T0 - 8 * 60e3, species: rc.id, kind: 'bird', conf: 0.84, mic: 'mic-terrasse', seed: 4243, dur: 3, reviewed: null });")
sub("    chorus: { species: 'Amsel', first: '03:58', minBeforeSunrise: 48, peak: '04:50 – 05:40' },",
    "    chorus: chorusFirst ? { species: chorusFirst.de, first: fT.format(chorusFirst.t), minBeforeSunrise: Math.round((SUNRISE - chorusFirst.t) / 60e3), peak: '04:50 – 05:40' } : null,\n    chorusList,")
sub("    speciesPerDay: [11, 12, 9, 10, 12, 12, 13],",
    "    speciesPerDay: [0, 1, 2, 3, 4, 5, 6].map((d) => birds.filter((s) => s.hourly[d].some((c) => c > 0)).length),")
sub("  /* ---------- stats ---------- */", """  /* ---------- stats ---------- */
  const DAY0 = Date.parse('2026-06-13T00:00:00+02:00'), SUNRISE = Date.parse('2026-06-13T04:46:00+02:00');
  const chorusList = birds.map((s) => { const today = detections.filter((d) => d.species === s.id && d.t >= DAY0); const first = today.length ? Math.min.apply(null, today.map((d) => d.t)) : null; return first ? { id: s.id, de: s.de, t: first, relMin: Math.round((first - SUNRISE) / 60e3) } : null; })
    .filter(Boolean).sort((a, b) => a.t - b.t);
  const chorusFirst = chorusList.find((c) => c.id !== 'strix-aluco' && c.id !== 'erithacus-rubecula') || chorusList[0];""")
sub("queueFiles: 128, queueGB: 1.3, throughputMBs: 2.4, lastSuccess: T0 - 2 * 60e3, successRate: 99.6, lifetimeGB: 812, bandwidth: '1 MB/s', window: { start: 22, end: 6 }, format: 'FLAC',",
    "queueFiles: 128, queueGB: 1.3, throughputMBs: 2.4, lastSuccess: T0 - 2 * 60e3, successRate: 99.6, lifetimeGB: 812, bandwidth: '1 MB/s', window: { start: 21, end: 7 }, format: 'FLAC',")
sub("history: Array.from({ length: 14 }, (_, i) => Math.round(520 + i * 7 + Math.sin(i) * 18)),",
    "history: Array.from({ length: 14 }, (_, i) => Math.round(640 - (13 - i) * 8 + (i === 13 ? 0 : Math.sin(i) * 6))),")
p.write_text(s)

p = pathlib.Path('shared/viz.js'); s = p.read_text()
sub("const m = o.matrix, rows = m.length, cols = m[0].length, w = o.w || 640, L = o.left == null ? 52 : o.left,",
    "const m = o.matrix, rows = m.length, cols = m[0].length, w = o.w || 640, L = o.left == null ? 64 : o.left,")
sub("const w = o.w || 640, h = o.h || 220, L = o.left == null ? 40 : o.left, Rt = o.right == null ? 14 : o.right,",
    "const w = o.w || 640, h = o.h || 220, L = o.left == null ? 40 : o.left, Rt = o.right == null ? 26 : o.right,")
s = s.replace("css(o.water || 'var(--accent)')", "css(o.water || 'var(--brand, var(--accent))')").replace("css(o.pin || 'var(--accent)')", "css(o.pin || 'var(--brand, var(--accent))')")
sub("const span = o.span || 40; let t = 0.5;", "const span = o.span || 30; let t = 0.5;")
sub("    function frame(ts) {\n      if (stopped) return;", "    function frame(ts) {\n      if (!stopped && !canvas.isConnected) { stopped = true; strip.remove(); }\n      if (stopped) return;")
p.write_text(s)
print('patched')
EOF
cp ../konzept/img/nordlicht-light.jpg assets/hero_light.jpg && cp ../konzept/img/nordlicht-dark.jpg assets/hero_dark.jpg && cp ../konzept/img/arten-voegel.jpg assets/habitat_buntspecht.jpg && cp ../design-research/img/atlas-eiche.jpg assets/eiche.jpg && node -e "
require('./shared/data.js'); const S=globalThis.SILVA;
console.log('detections',S.detections.length,'chorus',JSON.stringify(S.stats.chorus),'first 4',S.stats.chorusList.slice(0,4).map(c=>c.de+' '+S.fmt.time(c.t)+' '+c.relMin));
console.log('speciesPerDay',S.stats.speciesPerDay.join(','),'birdsToday',S.counts.speciesBirdsToday,'new',S.list({species:'phoenicurus-phoenicurus'}).map(d=>S.fmt.time(d.t)).join(','));
console.log('storage hist end',S.storage.history.slice(-2), 'counts', JSON.stringify(S.counts));
" && python3 build.py | tail -2