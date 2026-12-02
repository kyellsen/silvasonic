/* Silvasonic mock data (deterministic). Exposes window.SILVA.
   Mock "now" is Saturday 13 June 2026, 06:12 Europe/Berlin, and advances in real time. */
(function (G) {
  'use strict';

  /* ---------- helpers ---------- */
  function mulberry32(a) {
    return function () {
      a |= 0; a = (a + 0x6d2b79f5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }
  function hash(s) {
    let h = 2166136261;
    for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
    return h >>> 0;
  }
  const TZ = 'Europe/Berlin';
  const T0 = Date.parse('2026-06-13T06:12:00+02:00');
  const LOAD = Date.now();
  const now = () => T0 + (Date.now() - LOAD);
  const HOUR = 3600e3, DAY = 24 * HOUR;
  const fT = new Intl.DateTimeFormat('de-DE', { timeZone: TZ, hour: '2-digit', minute: '2-digit' });
  const fTS = new Intl.DateTimeFormat('de-DE', { timeZone: TZ, hour: '2-digit', minute: '2-digit', second: '2-digit' });
  const fD = new Intl.DateTimeFormat('de-DE', { timeZone: TZ, weekday: 'short', day: '2-digit', month: '2-digit' });
  const fDL = new Intl.DateTimeFormat('de-DE', { timeZone: TZ, weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
  const fN = (n, d) => new Intl.NumberFormat('de-DE', { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 }).format(n);
  function ago(ms) {
    const s = Math.max(0, Math.round((now() - ms) / 1000));
    if (s < 60) return 'vor ' + s + ' s';
    if (s < 3600) return 'vor ' + Math.round(s / 60) + ' Min.';
    if (s < 86400) return 'vor ' + Math.round(s / 3600) + ' Std.';
    return 'vor ' + Math.round(s / 86400) + ' Tg.';
  }
  const hourOf = (ms) => +new Intl.DateTimeFormat('en-GB', { timeZone: TZ, hour: '2-digit', hour12: false }).format(ms) % 24;
  const circ = (a, b) => { const d = Math.abs(a - b) % 24; return Math.min(d, 24 - d); };

  /* ---------- station ---------- */
  const station = {
    name: 'Garten am Alsterlauf',
    id: 'silvasonic-7f3a',
    host: 'silvasonic.local',
    tailnet: 'garten-alster.tail4c2e1.ts.net',
    version: 'v0.9.0',
    build: '2026-06-02 · a86cb50',
    hardware: 'Raspberry Pi 5 · 8 GB · NVMe 1 TB',
    lat: 53.55, lon: 9.99, tz: TZ, language: 'de',
    uptimeH: 6 * 24 + 14,
    clockSynced: true,
    sunrise: '04:46', sunset: '21:52', sunriseH: 4.77, sunsetH: 21.87,
    user: 'admin', defaultPassword: false,
  };

  /* ---------- microphones ---------- */
  const mics = [
    { id: 'mic-nord', name: 'Garten Nord', model: 'Dodotronic Ultramic 384K EVO', profile: 'ultramic-384-evo', usb: '1-1.2', serial: '0869-0389-00000000034F',
      sampleRate: 384000, processedRate: 48000, channels: 1, format: 'S16LE', segment_s: 10, gain_db: 18, status: 'recording', enrollment: 'enrolled',
      level_db: -31, peak_db: -12, lastSegmentAgo: 4, restarts: 0, maxRestarts: 5, enabled: true, ultrasound: true, gbPerDay: 74.3, segmentsToday: 2191, pos: [0.30, 0.34] },
    { id: 'mic-terrasse', name: 'Terrasse', model: 'Rode NT-USB', profile: 'rode-nt-usb', usb: '1-1.3', serial: 'RNTUSB-00A91C',
      sampleRate: 48000, processedRate: 0, channels: 1, format: 'S24LE', segment_s: 10, gain_db: 9, status: 'recording', enrollment: 'enrolled',
      level_db: -36, peak_db: -18, lastSegmentAgo: 7, restarts: 1, maxRestarts: 5, enabled: true, ultrasound: false, gbPerDay: 16.6, segmentsToday: 2191, pos: [0.58, 0.62] },
    { id: 'mic-nistkasten', name: 'Nistkasten', model: 'Unbekanntes USB-Mikrofon (0d8c:0014)', profile: 'generic-usb', usb: '1-1.4', serial: 'GEN-0014-7721',
      sampleRate: 48000, processedRate: 0, channels: 1, format: 'S16LE', segment_s: 10, gain_db: 0, status: 'recording', enrollment: 'generic',
      level_db: -52, peak_db: -33, lastSegmentAgo: 2, restarts: 0, maxRestarts: 5, enabled: true, ultrasound: false, gbPerDay: 16.6, segmentsToday: 2190, pos: [0.76, 0.28],
      hint: 'Generisches Profil. Der Pegel ist niedrig, die Verstärkung sollte geprüft werden.' },
  ];
  const pendingDevices = [
    { usb: '1-1.1', model: 'Focusrite Scarlett Solo (USB-Audio)', detected: 'vor 2 Min.', suggestedProfile: 'focusrite-generic' },
  ];
  const profiles = [
    { slug: 'ultramic-384-evo', name: 'Ultramic 384K EVO', system: true, rate: 384000, note: 'Ultraschall, Dual-Stream' },
    { slug: 'rode-nt-usb', name: 'Rode NT-USB', system: true, rate: 48000, note: 'Nur Rohstrom' },
    { slug: 'focusrite-generic', name: 'Focusrite (generisch)', system: true, rate: 48000, note: 'Nur Rohstrom' },
    { slug: 'generic-usb', name: 'Generisches USB-Mikrofon', system: true, rate: 48000, note: 'Fallback-Profil' },
  ];

  /* ---------- species ---------- */
  const IMG = G.SILVA_IMG || {};
  const birds = [
    { id: 'turdus-merula', de: 'Amsel', en: 'Eurasian Blackbird', sci: 'Turdus merula', family: 'Drosseln', rate: 142, peak: 4.9, spread: 2.2, hue: 38, call: 'flute', photo: IMG.turdus_merula,
      desc: 'Der häufigste Gartenvogel. Der flötende Gesang beginnt im Sommer oft schon eine Stunde vor Sonnenaufgang.' },
    { id: 'parus-major', de: 'Kohlmeise', en: 'Great Tit', sci: 'Parus major', family: 'Meisen', rate: 118, peak: 6.2, spread: 3.2, hue: 58, call: 'tiba', photo: IMG.parus_major,
      desc: 'Ihr zweisilbiges, metallisches „ti-bäh“ ist das ganze Jahr zu hören und im Frühjahr besonders ausdauernd.' },
    { id: 'erithacus-rubecula', de: 'Rotkehlchen', en: 'European Robin', sci: 'Erithacus rubecula', family: 'Fliegenschnäpper', rate: 96, peak: 4.6, spread: 2.6, hue: 16, call: 'tinkle', photo: IMG.erithacus_rubecula,
      desc: 'Singt als eine der wenigen Arten ganzjährig, in der Dämmerung und unter Laternenlicht auch nachts.' },
    { id: 'cyanistes-caeruleus', de: 'Blaumeise', en: 'Eurasian Blue Tit', sci: 'Cyanistes caeruleus', family: 'Meisen', rate: 74, peak: 7.0, spread: 3.2, hue: 214, call: 'bluetit',
      desc: 'Klein und flink. Ihr Gesang ist ein hoher, silbriger Triller nach zwei, drei Einleitungstönen.' },
    { id: 'fringilla-coelebs', de: 'Buchfink', en: 'Common Chaffinch', sci: 'Fringilla coelebs', family: 'Finken', rate: 88, peak: 5.9, spread: 3.0, hue: 332, call: 'chaffinch',
      desc: 'Der Schlag fällt in der Tonhöhe ab und endet mit einem kurzen Schnörkel.' },
    { id: 'phylloscopus-collybita', de: 'Zilpzalp', en: 'Common Chiffchaff', sci: 'Phylloscopus collybita', family: 'Laubsänger', rate: 81, peak: 6.6, spread: 3.0, hue: 96, call: 'chiffchaff',
      desc: 'Benennt sich selbst: ein monotones „zilp-zalp“. Kehrt oft schon im März aus dem Süden zurück.' },
    { id: 'sylvia-atricapilla', de: 'Mönchsgrasmücke', en: 'Eurasian Blackcap', sci: 'Sylvia atricapilla', family: 'Grasmücken', rate: 63, peak: 5.4, spread: 2.6, hue: 268, call: 'warble',
      desc: 'Flötend-schwätzender Gesang, der laut ansetzt, abbricht und neu beginnt.' },
    { id: 'troglodytes-troglodytes', de: 'Zaunkönig', en: 'Eurasian Wren', sci: 'Troglodytes troglodytes', family: 'Zaunkönige', rate: 52, peak: 5.8, spread: 3.0, hue: 26, call: 'wren',
      desc: 'Winzig, aber mit einer der lautesten Stimmen im Garten: ein schmetternder, schneller Triller.' },
    { id: 'columba-palumbus', de: 'Ringeltaube', en: 'Common Wood Pigeon', sci: 'Columba palumbus', family: 'Tauben', rate: 47, peak: 8.0, spread: 4.5, hue: 200, call: 'coo',
      desc: 'Tiefes, rhythmisches Gurren in fünf Silben, bevorzugt aus hohen Baumkronen.' },
    { id: 'turdus-philomelos', de: 'Singdrossel', en: 'Song Thrush', sci: 'Turdus philomelos', family: 'Drosseln', rate: 41, peak: 4.8, spread: 2.0, hue: 44, call: 'thrush',
      desc: 'Wiederholt jede Phrase zwei- bis dreimal und lässt sich daran gut von der Amsel unterscheiden.' },
    { id: 'prunella-modularis', de: 'Heckenbraunelle', en: 'Dunnock', sci: 'Prunella modularis', family: 'Braunellen', rate: 33, peak: 6.8, spread: 3.0, hue: 62, call: 'dunnock',
      desc: 'Unauffällig im Aussehen, aber mit schnellem, hohem Zwitschern gut zu erkennen.' },
    { id: 'garrulus-glandarius', de: 'Eichelhäher', en: 'Eurasian Jay', sci: 'Garrulus glandarius', family: 'Krähenvögel', rate: 12, peak: 12, spread: 5, hue: 6, call: 'jay',
      desc: 'Heiserer, kratzender Ruf. Warnt mit lautem Geschrei vor Katzen und Greifvögeln.' },
    { id: 'dendrocopos-major', de: 'Buntspecht', en: 'Great Spotted Woodpecker', sci: 'Dendrocopos major', family: 'Spechte', rate: 9, peak: 8.2, spread: 3.0, hue: 352, call: 'drum',
      desc: 'Trommelt im Frühjahr auf hohle Äste, um sein Revier zu markieren.' },
    { id: 'strix-aluco', de: 'Waldkauz', en: 'Tawny Owl', sci: 'Strix aluco', family: 'Eulen', rate: 6, peak: 1.5, spread: 2.2, hue: 248, call: 'owl',
      desc: 'Der Ruf „huu, hu, huuuuu“ trägt in stillen Nächten über einen Kilometer.' },
    { id: 'phoenicurus-phoenicurus', de: 'Gartenrotschwanz', en: 'Common Redstart', sci: 'Phoenicurus phoenicurus', family: 'Fliegenschnäpper', rate: 0, peak: 5.0, spread: 1.5, hue: 22, call: 'redstart', isNew: true,
      desc: 'Neu an dieser Station. Der Gesang beginnt mit einem feinen Zittern, dann folgt eine kurze Flötenstrophe.' },
  ];
  const bats = [
    { id: 'pipistrellus-pipistrellus', de: 'Zwergfledermaus', en: 'Common Pipistrelle', sci: 'Pipistrellus pipistrellus', family: 'Glattnasen', rate: 210, peak: 23.0, spread: 2.6, hue: 282, call: 'qcf45', peakKHz: 45, bandKHz: [42, 52], callMs: 6,
      desc: 'Die häufigste Fledermaus im Siedlungsraum. Jagt in Gärten entlang von Hecken und Laternen.' },
    { id: 'pipistrellus-pygmaeus', de: 'Mückenfledermaus', en: 'Soprano Pipistrelle', sci: 'Pipistrellus pygmaeus', family: 'Glattnasen', rate: 64, peak: 22.5, spread: 2.4, hue: 306, call: 'qcf55', peakKHz: 55, bandKHz: [52, 62], callMs: 6,
      desc: 'Der Zwergfledermaus zum Verwechseln ähnlich und nur an der höheren Rufmitte zu erkennen. Bevorzugt Gewässernähe.' },
    { id: 'pipistrellus-nathusii', de: 'Rauhautfledermaus', en: "Nathusius' Pipistrelle", sci: 'Pipistrellus nathusii', family: 'Glattnasen', rate: 31, peak: 0.5, spread: 2.6, hue: 328, call: 'qcf39', peakKHz: 39, bandKHz: [37, 44], callMs: 7,
      desc: 'Zieht im Frühjahr und Herbst durch. Im Spätsommer sind die Balzrufe der Männchen zu hören.' },
    { id: 'eptesicus-serotinus', de: 'Breitflügelfledermaus', en: 'Serotine Bat', sci: 'Eptesicus serotinus', family: 'Glattnasen', rate: 22, peak: 23.2, spread: 2.2, hue: 256, call: 'qcf27', peakKHz: 27, bandKHz: [25, 33], callMs: 9,
      desc: 'Groß und langsam. Jagt in offenem Gelände und dicht über Wiesen.' },
    { id: 'nyctalus-noctula', de: 'Großer Abendsegler', en: 'Common Noctule', sci: 'Nyctalus noctula', family: 'Glattnasen', rate: 14, peak: 22.0, spread: 1.8, hue: 238, call: 'qcf20', peakKHz: 20, bandKHz: [18, 26], callMs: 12,
      desc: 'Schnell und hoch unterwegs. Erscheint oft schon in der Abenddämmerung.' },
    { id: 'myotis-daubentonii', de: 'Wasserfledermaus', en: "Daubenton's Bat", sci: 'Myotis daubentonii', family: 'Glattnasen', rate: 9, peak: 0.0, spread: 2.6, hue: 196, call: 'fmsweep', peakKHz: 45, bandKHz: [30, 85], callMs: 3,
      desc: 'Jagt dicht über der Wasseroberfläche und fängt Insekten mit den Füßen.' },
    { id: 'plecotus-auritus', de: 'Braunes Langohr', en: 'Brown Long-eared Bat', sci: 'Plecotus auritus', family: 'Glattnasen', rate: 3, peak: 1.0, spread: 2.4, hue: 32, call: 'plecotus', peakKHz: 35, bandKHz: [22, 50], callMs: 3,
      desc: 'Ruft so leise, dass es nur aus wenigen Metern Entfernung erfasst wird.' },
  ];
  birds.forEach((s) => { s.kind = 'bird'; s.module = 'birdnet'; });
  bats.forEach((s) => { s.kind = 'bat'; s.module = 'batdetect'; s.protected = 'Streng geschützt (FFH-Anhang IV)'; });
  const species = birds.concat(bats);
  const byId = Object.fromEntries(species.map((s) => [s.id, s]));

  /* ---------- hourly matrices: 7 days x 24 hours per species ---------- */
  const dayFactor = [0.92, 1.05, 0.78, 0.85, 1.1, 1.0, 1.0];
  species.forEach((s) => {
    const r = mulberry32(hash(s.id));
    const prof = [];
    for (let h = 0; h < 24; h++) {
      const d = circ(h + 0.5, s.peak);
      let v = Math.exp(-(d * d) / (2 * s.spread * s.spread));
      if (s.kind === 'bird' && s.id !== 'strix-aluco') {
        v += h >= 6 && h <= 20 ? 0.12 : 0.004; // daytime baseline
        if (s.id !== 'erithacus-rubecula') { if (h >= 22 || h < 3) v = 0; else if (h === 3) v *= 0.35; } // songbirds are silent at night; the chorus starts after 03:00
      }
      if (s.kind === 'bat' && h >= 5 && h < 20) v = 0; // bats fly at night only
      prof.push(v);
    }
    const sum = prof.reduce((a, b) => a + b, 0);
    s.hourly = dayFactor.map((f, d) => prof.map((p, h) => {
      let c = (p / sum) * s.rate * f * (0.8 + r() * 0.4);
      if (d === 6) c = h < 6 ? c : h === 6 ? c * 0.2 : 0;
      return Math.round(c);
    }));
    if (s.isNew) { s.hourly = s.hourly.map((row) => row.map(() => 0)); s.hourly[6][5] = 1; s.hourly[6][6] = 1; }
    s.week = s.hourly.flat().reduce((a, b) => a + b, 0);
    s.today = s.hourly[6].reduce((a, b) => a + b, 0);
    s.total = Math.round(s.rate * 41 * 0.95) + s.today;
    s.avgConf = +(0.78 + r() * 0.12).toFixed(2);
    s.maxConf = +(0.93 + r() * 0.06).toFixed(2);
    s.firstSeen = Date.parse('2026-05-02T05:10:00+02:00') + Math.floor(r() * 9) * DAY;
    if (s.isNew) s.firstSeen = T0 - 14 * 60e3;
    s.status = s.isNew ? 'neu' : s.rate > 60 ? 'häufig' : s.rate > 15 ? 'regelmäßig' : 'selten';
  });

  /* ---------- individual detections (last ~26 h) ---------- */
  const detections = [];
  (function build() {
    let n = 0;
    species.forEach((s) => {
      const r = mulberry32(hash('det' + s.id));
      for (let back = 0; back < 26; back++) {
        const tHour = T0 - back * HOUR;
        const slot = Math.floor(tHour / HOUR) * HOUR;
        const h = hourOf(slot + 1);
        const dayIdx = (slot > T0 - 6.25 * HOUR) ? 6 : 5;
        const count = s.isNew ? 0 : Math.min(150, s.hourly[dayIdx][h]);
        for (let i = 0; i < count; i++) {
          const t = slot + Math.floor(r() * HOUR);
          if (t > T0 || t < T0 - 26 * HOUR) continue;
          const mic = s.kind === 'bat' ? 'mic-nord' : ['mic-terrasse', 'mic-nord', 'mic-nistkasten'][Math.floor(Math.pow(r(), 1.7) * 3)];
          const conf = +(0.65 + Math.pow(r(), 0.55) * 0.34).toFixed(2);
          detections.push({ id: 0, t, species: s.id, kind: s.kind, conf: Math.min(0.99, conf), mic, seed: Math.floor(r() * 1e6), dur: s.kind === 'bat' ? 3 : 3, reviewed: null });
        }
      }
    });
    const nr = mulberry32(7);
    const rc = species.find((s) => s.isNew);
    detections.push({ id: 0, t: T0 - 14 * 60e3, species: rc.id, kind: 'bird', conf: 0.91, mic: 'mic-terrasse', seed: 4242, dur: 3, reviewed: null });
    detections.push({ id: 0, t: T0 - 8 * 60e3, species: rc.id, kind: 'bird', conf: 0.84, mic: 'mic-terrasse', seed: 4243, dur: 3, reviewed: null });
    detections.sort((a, b) => b.t - a.t);
    detections.forEach((d) => { d.id = 'det_' + (90000 - n++); });
    for (let i = 0; i < detections.length; i += 97) detections[i].reviewed = nr() > 0.5 ? 'ok' : 'false';
    species.forEach((s) => { const d = detections.find((x) => x.species === s.id); s.lastHeard = d ? d.t : T0 - 2 * DAY; });
  })();

  /* ---------- stats ---------- */
  const DAY0 = Date.parse('2026-06-13T00:00:00+02:00'), SUNRISE = Date.parse('2026-06-13T04:46:00+02:00');
  const chorusList = birds.map((s) => { const today = detections.filter((d) => d.species === s.id && d.t >= DAY0); const first = today.length ? Math.min.apply(null, today.map((d) => d.t)) : null; return first ? { id: s.id, de: s.de, t: first, relMin: Math.round((first - SUNRISE) / 60e3) } : null; })
    .filter(Boolean).sort((a, b) => a.t - b.t);
  const chorusFirst = chorusList.find((c) => c.id !== 'strix-aluco' && c.id !== 'erithacus-rubecula') || chorusList[0];
  const daysLabel = [];
  for (let d = 6; d >= 0; d--) daysLabel.push(fD.format(T0 - d * DAY));
  const stats = {
    daysLabel,
    sunrise: station.sunrise,
    chorus: chorusFirst ? { species: chorusFirst.de, first: fT.format(chorusFirst.t), minBeforeSunrise: Math.round((SUNRISE - chorusFirst.t) / 60e3), peak: '04:50 – 05:40' } : null,
    chorusList,
    dailyBirds: daysLabel.map((_, d) => birds.reduce((a, s) => a + s.hourly[d].reduce((x, y) => x + y, 0), 0)),
    dailyBats: daysLabel.map((_, d) => bats.reduce((a, s) => a + s.hourly[d].reduce((x, y) => x + y, 0), 0)),
    speciesPerDay: [0, 1, 2, 3, 4, 5, 6].map((d) => birds.filter((s) => s.hourly[d].some((c) => c > 0)).length),
    heat: (kind) => Array.from({ length: 7 }, (_, d) => Array.from({ length: 24 }, (_, h) => (kind === 'bat' ? bats : birds).reduce((a, s) => a + s.hourly[d][h], 0))),
    topBirds: () => birds.slice().sort((a, b) => b.week - a.week),
    topBats: () => bats.slice().sort((a, b) => b.week - a.week),
    newSpeciesTimeline: [
      { date: '02.05.', n: 6 }, { date: '09.05.', n: 4 }, { date: '16.05.', n: 2 }, { date: '23.05.', n: 1 }, { date: '30.05.', n: 1 }, { date: '06.06.', n: 0 }, { date: '13.06.', n: 1 },
    ],
  };
  const total = (arr) => arr.reduce((a, s) => a + s.today, 0);
  const counts = {
    birdsToday: total(birds), batsToday: total(bats),
    speciesBirdsToday: birds.filter((s) => s.today > 0).length, speciesBatsToday: bats.filter((s) => s.today > 0).length,
    recordingsToday: 2191 * 3, recordingsTotal: 2191 * 3 * 41,
  };

  /* ---------- weather ---------- */
  const wr = mulberry32(99);
  const wHours = [];
  for (let i = 47; i >= 0; i--) {
    const t = T0 - i * 30 * 60e3;
    const hh = (hourOf(t) + (new Date(t).getUTCMinutes() >= 30 ? 0.5 : 0));
    const temp = 16.4 + 6.2 * Math.sin(((hh - 9) / 24) * 2 * Math.PI) + (wr() - 0.5) * 0.5;
    wHours.push({ t, temp: +temp.toFixed(1), hum: Math.round(Math.max(48, Math.min(96, 82 - (temp - 14) * 3.2 + wr() * 3))), pressure: +(1017.2 - i * 0.03 + (wr() - 0.5) * 0.2).toFixed(1),
      wind: +(8 + 4 * Math.sin(i / 7) + wr() * 2).toFixed(1), rain: i > 33 && i < 40 ? +(wr() * 0.8).toFixed(1) : 0, cloud: Math.round(30 + 25 * Math.sin(i / 9) + wr() * 10) });
  }
  const cur = wHours[wHours.length - 1];
  const weather = {
    source: 'Open-Meteo · Modell ICON-D2', updated: T0 - 11 * 60e3,
    current: { temp: cur.temp, feels: +(cur.temp - 1.2).toFixed(1), hum: cur.hum, pressure: cur.pressure, wind: cur.wind, windDir: 'SW', gust: 19, rain: 0, cloud: cur.cloud, uv: 1.2, text: 'Locker bewölkt' },
    hours: wHours,
    forecast: [
      { label: '09 Uhr', temp: 17, icon: 'sun' }, { label: '12 Uhr', temp: 21, icon: 'sun' }, { label: '15 Uhr', temp: 23, icon: 'cloud' }, { label: '18 Uhr', temp: 21, icon: 'cloud' }, { label: '21 Uhr', temp: 17, icon: 'moon' },
    ],
    daily30: Array.from({ length: 30 }, (_, i) => { const r = mulberry32(300 + i); const temp = 11 + i * 0.28 + (r() - 0.5) * 3; const rain = r() > 0.7 ? +(r() * 9).toFixed(1) : 0; return { day: i, temp: +temp.toFixed(1), rain, det: Math.round(520 + temp * 18 - rain * 22 + r() * 90) }; }),
  };

  /* ---------- storage and sync ---------- */
  const storage = {
    totalGB: 1000, usedGB: 640, thresholds: { warn: 70, crit: 80, emerg: 90 }, perDayGB: 107.5, keepDays: 4.1,
    history: Array.from({ length: 14 }, (_, i) => Math.round(640 - (13 - i) * 8 + (i === 13 ? 0 : Math.sin(i) * 6))),
    breakdown: [
      { label: 'Rohaufnahmen', gb: 402, key: 'raw' }, { label: 'Standardformat (48 kHz)', gb: 138, key: 'proc' }, { label: 'Clips', gb: 24, key: 'clips' }, { label: 'Datenbank', gb: 9, key: 'db' }, { label: 'System', gb: 67, key: 'sys' },
    ],
    events: [
      { t: T0 - 11.1 * HOUR, level: 'Normal', files: 4320, gb: 31.1, reason: 'Älteste, bereits hochgeladene Aufnahmen' },
      { t: T0 - 35.2 * HOUR, level: 'Normal', files: 5760, gb: 41.5, reason: 'Älteste, bereits hochgeladene Aufnahmen' },
      { t: T0 - 59.0 * HOUR, level: 'Normal', files: 5760, gb: 41.5, reason: 'Älteste, bereits hochgeladene Aufnahmen' },
      { t: T0 - 83.4 * HOUR, level: 'Vorsorglich', files: 8640, gb: 62.2, reason: 'Belegung über 70 %' },
      { t: T0 - 107.1 * HOUR, level: 'Normal', files: 5760, gb: 41.5, reason: 'Älteste, bereits hochgeladene Aufnahmen' },
    ],
    retention: { keepClipsDays: 365, deleteAfterUpload: true, minFreeGB: 80 },
  };
  const sync = {
    enabled: true, state: 'uploading', target: { type: 'Nextcloud (WebDAV)', url: 'https://cloud.example.org/remote.php/dav/files/familie', path: '/Silvasonic/garten-alster', user: 'station' },
    queueFiles: 128, queueGB: 1.3, throughputMBs: 2.4, lastSuccess: T0 - 2 * 60e3, successRate: 99.6, lifetimeGB: 812, bandwidth: '1 MB/s', window: { start: 21, end: 7 }, format: 'FLAC',
    counts: { h1: 360, d1: 8620, d7: 59400, d30: 249000 },
    history: [
      { t: T0 - 1 * 60e3, file: '2026-06-13T04-10-10Z_10s_c41e2a90_00000001.flac', mic: 'Garten Nord', size: 1.9, ok: true, s: 2.1 },
      { t: T0 - 2 * 60e3, file: '2026-06-13T04-10-00Z_10s_c41e2a90_00000000.flac', mic: 'Garten Nord', size: 1.9, ok: true, s: 2.0 },
      { t: T0 - 3 * 60e3, file: '2026-06-13T04-09-50Z_10s_7b19d3f2_00000341.flac', mic: 'Terrasse', size: 0.4, ok: true, s: 0.4 },
      { t: T0 - 5 * 60e3, file: '2026-06-13T04-09-40Z_10s_7b19d3f2_00000340.flac', mic: 'Terrasse', size: 0.4, ok: false, s: 30.0, err: 'Zeitüberschreitung (WebDAV, 30 s)' },
      { t: T0 - 6 * 60e3, file: '2026-06-13T04-09-30Z_10s_7b19d3f2_00000339.flac', mic: 'Terrasse', size: 0.4, ok: true, s: 0.5 },
      { t: T0 - 7 * 60e3, file: '2026-06-13T04-09-20Z_10s_a2d77c10_00000338.flac', mic: 'Nistkasten', size: 0.4, ok: true, s: 0.4 },
    ],
  };

  /* ---------- system ---------- */
  const services = [
    { name: 'controller', label: 'Steuerung', tier: 1, state: 'running', cpu: 3, mem: 88, restarts: 0, note: '3 Mikrofone verwaltet' },
    { name: 'recorder-nord', label: 'Aufnahme Garten Nord', tier: 2, state: 'running', cpu: 11, mem: 61, restarts: 0, note: 'Segment 2191' },
    { name: 'recorder-terrasse', label: 'Aufnahme Terrasse', tier: 2, state: 'running', cpu: 4, mem: 58, restarts: 1, note: 'Segment 2191' },
    { name: 'recorder-nistkasten', label: 'Aufnahme Nistkasten', tier: 2, state: 'running', cpu: 4, mem: 57, restarts: 0, note: 'Segment 2190' },
    { name: 'processor', label: 'Datenaufbereitung', tier: 1, state: 'running', cpu: 6, mem: 94, restarts: 0, note: 'Indexer aktuell' },
    { name: 'birdnet', label: 'Vogelerkennung', tier: 2, state: 'running', cpu: 38, mem: 214, restarts: 0, note: 'Rückstand 6 Segmente' },
    { name: 'batdetect', label: 'Fledermauserkennung', tier: 2, state: 'idle', cpu: 1, mem: 143, restarts: 0, note: 'Wartet auf die Nacht' },
    { name: 'weather', label: 'Wetterdaten', tier: 2, state: 'running', cpu: 0, mem: 52, restarts: 0, note: 'Letzter Abruf vor 11 Min.' },
    { name: 'icecast', label: 'Live-Stream', tier: 1, state: 'running', cpu: 1, mem: 18, restarts: 0, note: '0 Hörer' },
    { name: 'database', label: 'Datenbank', tier: 1, state: 'running', cpu: 5, mem: 352, restarts: 0, note: 'PostgreSQL 17' },
    { name: 'redis', label: 'Statusbus', tier: 1, state: 'running', cpu: 1, mem: 12, restarts: 0, note: '' },
    { name: 'gateway', label: 'Zugang (HTTPS)', tier: 1, state: 'running', cpu: 0, mem: 24, restarts: 0, note: '' },
    { name: 'tailscale', label: 'Tailscale', tier: 1, state: 'running', cpu: 0, mem: 31, restarts: 0, note: 'Verbunden' },
  ];
  const system = {
    cpu: 23, cores: [31, 18, 22, 21], tempC: 51, ramUsedMB: 1930, ramTotalMB: 8192, uptimeH: station.uptimeH, loadHistory: Array.from({ length: 40 }, (_, i) => Math.round(22 + 9 * Math.sin(i / 4) + (i % 7))),
    clockSynced: true, ntp: 'pool.ntp.org · Abweichung 3 ms', ssdTempC: 43, power: 'Netzteil 5 V · 4,9 A', throttled: false,
  };
  const alerts = [
    { level: 'warn', t: T0 - 20 * 60e3, text: 'Speicher zu 64 % belegt. Die automatische Bereinigung beginnt bei 70 %, voraussichtlich in 13 Stunden.', where: 'storage' },
    { level: 'info', t: T0 - 14 * 60e3, text: 'Neue Art an dieser Station: Gartenrotschwanz (91 %).', where: 'birds' },
    { level: 'warn', t: T0 - 3 * HOUR, text: 'Nistkasten: Pegel niedrig (-52 dB) bei Verstärkung 0 dB. Das generische Profil könnte angepasst werden.', where: 'mics' },
  ];
  const logSeed = [
    ['recorder', 'info', 'segment.promoted', 'stream=raw seq=2190 size=7.4MB'],
    ['processor', 'info', 'indexer.indexed', '2026-06-13T04-10-00Z_10s_c41e2a90_00000000.wav'],
    ['birdnet', 'info', 'birdnet.analyzed', 'rec=88121 detections=2 elapsed=1.8s'],
    ['controller', 'info', 'reconciler.cycle', 'desired=3 actual=3'],
    ['recorder', 'warn', 'recording.level_low', 'device=nistkasten level=-52dB'],
    ['processor', 'info', 'cloud_sync.uploaded', 'file=…_00000341.flac size=0.4MB'],
    ['processor', 'error', 'cloud_sync.timeout', 'file=…_00000340.flac WebDAV 30s, Wiederholung geplant'],
    ['weather', 'info', 'weather.fetched', 'source=open-meteo hours=48'],
    ['controller', 'info', 'device.pending', 'usb=1-1.1 model=Focusrite Scarlett Solo'],
    ['birdnet', 'info', 'birdnet.new_species', 'Phoenicurus phoenicurus conf=0.91'],
  ];
  const logs = logSeed.map((l, i) => ({ t: T0 - (logSeed.length - i) * 7e3, svc: l[0], level: l[1], event: l[2], msg: l[3] }));

  /* ---------- settings ---------- */
  const settings = {
    general: { stationName: station.name, language: 'de', timezone: TZ, lat: station.lat, lon: station.lon, units: 'metric' },
    modules: {
      birdnet: { enabled: true, confidence: 0.65, sensitivity: 1.0, overlap: 0.0, window: null, clipPadding: 3 },
      batdetect: { enabled: true, confidence: 0.5, window: { start: '21:00', end: '05:00' } },
      weather: { enabled: true, source: 'Open-Meteo' },
      live: { enabled: true, bitrate: 96 },
    },
    network: { hotspot: { enabled: false, ssid: 'Silvasonic-7F3A', channel: 6 }, tailscale: { enabled: true, host: station.tailnet, https: true, ip: '100.64.0.10' }, https: 'Tailscale-Zertifikat' },
    users: [{ name: 'admin', lastLogin: T0 - 3 * HOUR, current: true }],
    sessions: [{ device: 'iPhone · Safari', t: T0 - 3 * HOUR, current: true }, { device: 'MacBook · Firefox', t: T0 - 2 * DAY, current: false }],
    updates: { current: station.version, available: 'v0.9.1', notes: 'Fehlerbehebung für Zeitstempel und Erkennungsfenster', lastBackup: T0 - 4 * DAY },
  };

  /* ---------- live helpers ---------- */
  let seq = 90000;
  function randomDetection(kind) {
    const r = mulberry32((Date.now() >>> 0) ^ seq);
    const pool = (kind === 'bat' ? bats : birds).filter((s) => s.rate > 0 && s.id !== 'strix-aluco');
    const w = pool.map((s) => s.rate); const tot = w.reduce((a, b) => a + b, 0);
    let x = r() * tot, s = pool[0];
    for (let i = 0; i < pool.length; i++) { x -= w[i]; if (x <= 0) { s = pool[i]; break; } }
    return { id: 'det_live_' + ++seq, t: now(), species: s.id, kind: s.kind, conf: +(0.68 + r() * 0.3).toFixed(2), mic: s.kind === 'bat' ? 'mic-nord' : ['mic-terrasse', 'mic-nord'][Math.floor(r() * 2)], seed: Math.floor(r() * 1e6), dur: 3, reviewed: null };
  }
  function list(opts) {
    opts = opts || {};
    return detections.filter((d) => (!opts.kind || d.kind === opts.kind) && (!opts.species || d.species === opts.species) && (!opts.mic || d.mic === opts.mic) && (opts.minConf == null || d.conf >= opts.minConf)).slice(0, opts.limit || 500);
  }

  G.SILVA = {
    now, T0, HOUR, DAY, TZ, rng: mulberry32, hash,
    fmt: { time: (ms) => fT.format(ms), timeS: (ms) => fTS.format(ms), day: (ms) => fD.format(ms), dayLong: (ms) => fDL.format(ms), n: fN, ago, pct: (v, d) => fN(v * 100, d || 0) + ' %' },
    station, mics, pendingDevices, profiles, birds, bats, species, byId, detections, list, randomDetection, stats, counts, weather, storage, sync, services, system, alerts, logs, settings,
    micById: Object.fromEntries(mics.map((m) => [m.id, m])),
  };
})(typeof window !== 'undefined' ? window : globalThis);
