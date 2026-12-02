
/* ---------- 15b. shell variant ----------
   Slim header with a station menu, theme switch in one click, a menu that folds to a rail, an
   inspector that opens only for a selection, a player bar, and a time range with date and time.
   Injected before boot. A function declared again here replaces the one above: the last
   declaration of a name wins for the whole script. */
const SV_ICONS = {
  'chevrons-left': '<path d="m11 17-5-5 5-5M18 17l-5-5 5-5"/>',
  'chevrons-right': '<path d="m6 17 5-5-5-5M13 17l5-5-5-5"/>',
};
const svIcon = (n, s) => '<svg class="ico" width="' + (s || 20) + '" height="' + (s || 20) + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' + SV_ICONS[n] + '</svg>';
const svSlug = (s) => s.toLowerCase().replace(/ä/g, 'ae').replace(/ö/g, 'oe').replace(/ü/g, 'ue').replace(/ß/g, 'ss').normalize('NFD').replace(/[̀-ͯ]/g, '').replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
const svIso = (ts) => new Date(ts + 2 * H).toISOString().slice(0, 16); /* the mock's station time is UTC+2 */
const svHour = (h) => String(h % 24).padStart(2, '0') + ':00';
const svKv = (rows) => '<dl class="kv">' + rows.filter(Boolean).map((r) => '<dt>' + r[0] + '</dt><dd' + (r[2] ? ' class="' + r[2] + '"' : '') + '>' + r[1] + '</dd>').join('') + '</dl>';
function svDom(html, fn) { const tp = document.createElement('template'); tp.innerHTML = html; fn(tp.content); return tp.innerHTML; }
function svCard(root, title) { return [...root.querySelectorAll('section.card')].find((c) => { const h = c.querySelector('.card-h h2'); return h && h.textContent.trim() === title; }); }
function svPick(el, key) { el.dataset.act = 'sel'; el.dataset.sel = key; el.tabIndex = 0; el.setAttribute('aria-selected', 'false'); el.classList.add('pickable'); }
function logU(l) { if (!l.u) { logU.n = (logU.n || 0) + 1; l.u = logU.n; } return l.u; }

ST.menu = store.get('menu', 'auto'); if (!['rail', 'full'].includes(ST.menu)) ST.menu = 'auto';
ST.inspOn = store.get('insp', 'open') !== 'closed'; ST.inspDrawer = false;
/* Below 1280 px the menu is a rail unless the user opened it, and the inspector is a drawer over the page. */
const svRail = () => ST.menu === 'rail' || (ST.menu === 'auto' && innerWidth < 1280);
const svInspShown = () => (innerWidth >= 1280 ? ST.inspOn : ST.inspDrawer);
function svLayout() { const a = $('#app'); if (!a || !WIDE || BARE) return; a.classList.toggle('rail', svRail()); a.classList.toggle('full', !svRail()); }
/* panel icons as in an editor: the side that is open is filled */
const svPanel = (side, on) => '<svg class="ico" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><rect x="3" y="3" width="18" height="18" rx="2"/>' +
  (side === 'left' ? '<path d="M9 3v18"/>' + (on ? '<path d="M4.2 4.2h4.3v15.600H4.200z" fill="currentColor" fill-opacity=".3" stroke="none"/>' : '') : '<path d="M15 3v18"/>' + (on ? '<path d="M15.500 4.200h4.300v15.600h-4.300z" fill="currentColor" fill-opacity=".3" stroke="none"/>' : '')) + '</svg>';
function svToggles() {
  const m = $('[data-act="sideToggle"]'), i = $('#top [data-act="inspToggle"]'), mo = !svRail(), io = svInspShown();
  const ml = tx(mo ? ['Menü einklappen', 'Collapse menu'] : ['Menü ausklappen', 'Expand menu']), il = tx(io ? ['Details ausblenden', 'Hide details'] : ['Details einblenden', 'Show details']);
  if (m) { m.innerHTML = svPanel('left', mo); m.setAttribute('aria-pressed', String(mo)); m.setAttribute('aria-label', ml); m.title = ml; }
  if (i) { i.innerHTML = svPanel('right', io); i.setAttribute('aria-pressed', String(io)); i.setAttribute('aria-label', il); i.title = il; }
}
ST.custom = { from: '2026-06-10T00:00', to: '2026-06-13T00:00' };
ST.prevRange = '7t';
CAT['th.system'] = ['Automatisch', 'Automatic'];
CAT['sec.sprache'] = ['Sprache und Darstellung', 'Language and appearance'];
/* labels of the risk legend, missing in the catalogue of the restored mock */
Object.entries({ 'set.rl': ['Wirkung beim Speichern', 'Effect on save'], 'set.rl.safe': ['ohne Unterbrechung', 'no interruption'], 'set.rl.restart': ['startet einen Dienst neu', 'restarts a service'], 'set.rl.stop': ['unterbricht die Aufnahme', 'interrupts recording'], 'set.rl.delete': ['löscht Daten', 'deletes data'] }).forEach(([k, v]) => { if (!CAT[k]) CAT[k] = v; });

/* ----- time range: presets, a range of its own with date and time, "now" where no range applies ----- */
function RB(key) {
  key = key || ST.range; const now = S.now(), d0 = dayStart(now);
  if (key === 'heute') return { k: key, t0: d0, t1: now, end: d0 + D, short: true };
  if (key === '24h') return { k: key, t0: now - D, t1: now, end: now, short: true };
  if (key === '7t') return { k: key, t0: d0 - 6 * D, t1: now, end: now };
  if (key === '30t') return { k: key, t0: d0 - 29 * D, t1: now, end: now, ex: true };
  if (key === 'saison') return { k: key, t0: SEASON0, t1: now, end: now, ex: true };
  const f = Math.min(now - 5 * 60e3, Date.parse(ST.custom.from + ':00+02:00')), to = Math.min(now, Math.max(f + 5 * 60e3, Date.parse(ST.custom.to + ':00+02:00')));
  return { k: key, t0: f, t1: to, end: to, ex: f < DATA0 - H, short: to - f <= D };
}
function ownLabel() {
  const b = RB('eigen'), midnight = (ts) => { const p = parts(ts); return p.h === 0 && p.mi === 0; };
  if (midnight(b.t0) && midnight(b.t1)) return F.dm(b.t0) + ' – ' + F.dm(b.t1 - 1);
  return F.dm(b.t0) + ', ' + F.time(b.t0) + ' – ' + (dayStart(b.t0) === dayStart(b.t1 - 1) ? '' : F.dm(b.t1) + ', ') + F.time(b.t1);
}
function rangeMenuHtml() {
  const mx = svIso(S.now());
  return '<div class="mi-h">' + t('r.label') + '</div>' + RANGES.filter((k) => k !== 'eigen').map((k) => '<button type="button" class="mi" role="menuitemradio" aria-checked="' + (ST.range === k) + '" data-act="range" data-r="' + k + '">' + esc(k === 'saison' ? t('r.saisonL') : t('r.' + k)) + '</button>').join('') +
    '<div class="mi-h">' + t('r.eigen') + '</div><div class="stack" style="padding:4px 10px 10px;gap:8px">' +
    '<div><label class="lbl" for="rc-from">' + t('r.from') + '</label><input class="fld w-l" type="datetime-local" id="rc-from" min="2026-03-01T00:00" max="' + mx + '" value="' + ST.custom.from + '"></div>' +
    '<div><label class="lbl" for="rc-to">' + t('r.to') + '</label><input class="fld w-l" type="datetime-local" id="rc-to" min="2026-03-01T00:00" max="' + mx + '" value="' + ST.custom.to + '"></div>' +
    '<p class="xs muted" style="margin:0">' + tx(['Stufenlos geht es auch in der Zeitleiste: Fenster aufziehen und als Zeitraum setzen.', 'Or drag a window on the timeline and set it as the range.']) + '</p>' +
    '<button type="button" class="btn pri" data-act="rangeCustom">' + t('r.apply') + '</button></div>';
}
function rangeCtl() {
  if (!rangeApplies()) return '<div class="rangew"><span class="rnow" title="' + esc(tx(['Diese Seite zeigt den Zustand von jetzt.', 'This page shows the present state.'])) + '">' + I('clock', 15) + t('r.now') + '</span></div>';
  const own = ST.range === 'eigen';
  return '<div class="rangew' + (own ? ' own' : '') + '"><div class="seg sm" role="group" aria-label="' + t('r.label') + '">' +
    RANGES.map((k) => '<button type="button" data-act="range" data-r="' + k + '" aria-pressed="' + (ST.range === k) + '"' + (k === 'eigen' ? ' aria-label="' + esc(t('r.eigen')) + '" aria-haspopup="dialog"' : '') + '>' + (k === 'eigen' ? I('calendar', 15) : t('r.' + k)) + '</button>').join('') +
    '</div><button type="button" class="rbtn" data-act="rangeMenu" aria-haspopup="menu">' + I('calendar', 16) + '<span>' + esc(rLabel()) + '</span>' + I('chevron-down', 14) + '</button>' +
    (own ? '<button type="button" class="ibtn rx" data-act="rangeReset" aria-label="' + esc(tx(['Zeitraum zurücksetzen', 'Reset range'])) + '" title="' + esc(tx(['Zeitraum zurücksetzen', 'Reset range'])) + '">' + I('x', 16) + '</button>' : '') + '</div>';
}
function setCustom(t0, t1) {
  const prev = ST.range === 'eigen' ? ST.prevRange : ST.range; ST.prevRange = prev;
  ST.custom = { from: svIso(t0), to: svIso(Math.max(t0 + 5 * 60e3, t1)) }; ST.range = 'eigen'; CELLC = null; closePanel(); rerender();
  toast(esc(t('r.label') + ': ' + rLabel()), { icon: 'calendar', act: { label: t('b.undo'), fn: () => setRange(prev) } });
}
const svRangeBtns = (a, b, da, db) => '<div class="row"><button type="button" class="btn sm" data-act="rangeFromSel" data-a="' + a + '" data-b="' + b + '">' + I('calendar', 16) + tx(['Als Zeitraum setzen', 'Set as range']) + '</button>' +
  (da != null ? '<button type="button" class="btn sm" data-act="rangeFromSel" data-a="' + da + '" data-b="' + db + '">' + tx(['Ganzer Tag', 'Whole day']) + '</button>' : '') + '</div>';
{ const rc = ACT.rangeCustom; ACT.rangeCustom = () => { if (ST.range !== 'eigen') ST.prevRange = ST.range; rc(); }; }
ACT.rangeReset = () => setRange(ST.prevRange || '7t');
ACT.rangeFromSel = (el) => setCustom(+el.dataset.a, +el.dataset.b);
ACT.rangeFromWin = () => setCustom(ST.tl.w0, ST.tl.w1);

/* ----- header: logo, station, search, range, alarms, language, theme, user ----- */
function stationHealth() { const n = recCount(), tot = MICS.length; return n === 0 ? 'bad' : n < tot || !S.system.clockSynced ? 'warn' : 'good'; }
function renderTop() {
  const u = unread(), dark = isDark(), th = tx(dark ? ['Zu Hell wechseln', 'Switch to light'] : ['Zu Dunkel wechseln', 'Switch to dark']), hs = stationHealth();
  const ht = tx(hs === 'good' ? ['nimmt auf', 'recording'] : hs === 'warn' ? ['eingeschränkt', 'degraded'] : ['nimmt nicht auf', 'not recording']);
  $('#top').innerHTML = '<button type="button" class="ibtn ptg" data-act="sideToggle"></button><a class="brand" href="#uebersicht" aria-label="Silvasonic, ' + esc(t('nav.uebersicht')) + '"><span class="mark">' + I('live', 20) + '</span><b class="wm">Silvasonic</b></a>' +
    '<button type="button" class="stn" data-act="stationMenu" aria-haspopup="menu" aria-label="' + esc(tx(['Station', 'Station']) + ': ' + SAVED.station.name + ', ' + ht) + '" title="' + esc(SAVED.station.name + ' · ' + ht) + '"><i class="' + hs + '"></i><span class="sn">' + esc(SAVED.station.name) + '</span>' + I('chevron-down', 14) + '</button><span class="tsp"></span>' +
    '<button type="button" class="searchbtn" data-act="palette" aria-keyshortcuts="Control+K" aria-label="' + esc(t('b.search')) + '">' + I('search', 18) + '<span>' + t('b.search') + '</span><kbd>' + (L === 'de' ? 'Strg' : 'Ctrl') + ' K</kbd></button>' +
    rangeCtl() +
    '<button type="button" class="ibtn" data-act="bell" aria-haspopup="dialog" aria-label="' + esc(t('no.title') + (u ? ', ' + u : '')) + '">' + I('bell', 20) + (u ? '<span class="dot">' + u + '</span>' : '') + '</button>' +
    '<button type="button" class="ibtn" data-act="lang" aria-label="' + esc(t('nav.sprache') + ': ' + (L === 'de' ? 'English' : 'Deutsch')) + '" title="' + esc(t('nav.sprache')) + '"><span class="mono" style="font-weight:600;font-size:13px">' + L.toUpperCase() + '</span></button>' +
    '<button type="button" class="ibtn" data-act="themeToggle" aria-label="' + esc(th) + '" title="' + esc(th) + '">' + I(dark ? 'moon' : 'sun', 20) + '</button>' +
    '<button type="button" class="ibtn" data-act="userMenu" aria-haspopup="menu" aria-label="' + esc(t('nav.usermenu')) + '">' + I('user', 20) + '</button>' +
    '<button type="button" class="ibtn ptg" data-act="inspToggle"></button>';
  svToggles();
}
ACT.stationMenu = (el) => {
  const n = recCount(), tot = MICS.length;
  const row = (href, lead, txt, val) => '<a class="mi" href="' + href + '">' + lead + '<span class="grow">' + txt + '</span><span class="mono small muted">' + val + '</span></a>';
  openPop(el, '<div class="stn-id"><b>' + esc(SAVED.station.name) + '</b><span class="mono xs muted">' + esc(svSlug(SAVED.station.name)) + ' · ' + esc(S.station.host) + '</span></div>' +
    row('#station-mikrofone', '<i class="sdot ' + (n === tot ? 'good' : n ? 'warn' : 'bad') + '"></i>', t('s.rec'), n + '/' + tot) +
    row('#station-diagnose', I('clock', 18), t(S.system.clockSynced ? 's.clock' : 's.clockno'), '') +
    row('#station-speicher', I('cloud', 18), t('s.sync'), F.n(S.sync.queueFiles)) +
    '<hr style="margin:6px 0"><div class="mi-h">' + tx(['Weitere Stationen', 'Other stations']) + '</div>' +
    [['Waldrand Nord', 'waldrand-nord', 'good'], ['Teich Süd', 'teich-sued', 'warn']].map((x) => '<button type="button" class="mi" data-act="stationOther"><i class="sdot ' + x[2] + '"></i><span class="grow">' + x[0] + '</span><span class="mono xs muted">' + x[1] + '</span></button>').join('') +
    '<p class="xs muted" style="padding:2px 10px 6px;margin:0">' + tx(['Beispiel: Der Wechsel zwischen Stationen ist erst nach v1.0.0 geplant.', 'Example: switching stations is planned after v1.0.0.']) + '</p>' +
    '<hr style="margin:6px 0"><a class="mi" href="#einstellungen-station">' + I('settings', 18) + tx(['Station einrichten', 'Station settings']) + '</a>');
};
ACT.stationOther = () => { closePop(); toast(esc(tx(['Im Prototyp ist nur diese Station verbunden.', 'Only this station is connected in the prototype.'])), { icon: 'info' }); };
/* One click flips what is shown. A choice that equals the system's own becomes "automatic" again. */
ACT.themeToggle = () => { const target = isDark() ? 'light' : 'dark'; setTheme((target === 'dark') === mqDark.matches ? 'system' : target); };
CUSTOM.theme = () => '<div class="srow"><div><div class="t" id="theme-l">' + t('nav.theme') + '</div><div class="eff"><span class="risk">' + I('clock', 13) + t('eff.now') + '</span></div>' +
  '<div class="xs muted" style="margin-top:4px;max-width:46ch">' + tx(['„Automatisch“ folgt dem Gerät. Der Knopf in der Kopfleiste wechselt mit einem Klick zwischen Hell und Dunkel.', '"Automatic" follows the device. The button in the header switches between light and dark in one click.']) + '</div></div>' +
  '<div class="v"><div class="seg" role="group" aria-labelledby="theme-l">' + ['system', 'light', 'dark'].map((th) => '<button type="button" data-act="theme" data-v="' + th + '" aria-pressed="' + (ST.theme === th) + '">' + t('th.' + th) + '</button>').join('') + '</div></div></div>';
SCHEMA.sprache.splice(1, 0, { custom: 'theme' });

/* ----- menu: folds to a rail by hand; the state is remembered ----- */
function renderSide() {
  const s = $('#side'); s.setAttribute('aria-label', t('nav.main'));
  s.innerHTML = NAVW().map((g) => '<div class="ngrp">' + t(g[0]) + '</div>' + g[1].map((n) => '<a class="nav" href="' + n[2] + '"' + (navCur(n[0]) ? ' aria-current="page"' : '') + '>' + I(n[1], 20) + '<span>' + t('nav.' + n[0]) + '</span>' +
    (n[0] === 'station' && WARN.some((w) => w.level === 'warn') ? '<span class="ct">' + WARN.filter((w) => w.level === 'warn').length + '</span>' : '') + (n[0] === 'live' && LV.on ? '<span class="ct">' + I('volume', 14) + '</span>' : '') + '</a>').join('')).join('') +
    '<div class="side-foot"><span>Silvasonic ' + esc(S.station.version) + ' · <a href="#info">' + t('nav.info') + '</a></span><span>' + t('g.credit') + '</span></div>';
}
ACT.sideToggle = () => { ST.menu = svRail() ? 'full' : 'rail'; store.set('menu', ST.menu); svLayout(); svToggles(); svRefit(); };
function svRefit() { if (!WIDE || BARE) return; const y = scrollY; renderMain(); scrollTo(0, y); markSel(); }

/* ----- frame and chrome ----- */
function frame() {
  const app = $('#app');
  app.className = BARE ? 'bare-v' : WIDE ? 'w ' + (svRail() ? 'rail' : 'full') : 'c';
  app.innerHTML = BARE ? '<main id="main" tabindex="-1"></main>' : WIDE
    ? '<header id="top" class="glass"></header><nav id="side"></nav><main id="main" tabindex="-1"></main><aside id="insp"></aside><div id="pbar" class="glass" hidden></div>'
    : '<header id="chead" class="glass"></header><main id="main" tabindex="-1"></main><div id="mini" class="glass" hidden></div><nav id="tabs" class="glass"></nav>';
}
function renderChrome() {
  if (BARE) return;
  if (WIDE) { renderTop(); renderSide(); } else { renderCHead(); renderTabs(); }
  renderMini();
}

/* ----- inspector: the selected thing, and nothing while nothing is selected ----- */
const SELK = { det: ['Erkennung', 'Detection'], mic: ['Mikrofon', 'Microphone'], cell: ['Stunde', 'Hour'], day: ['Tag', 'Day'], sp: ['Art', 'Species'], ev: ['Ereignis', 'Event'], gap: ['Aufnahmelücke', 'Recording gap'], wx: ['Wetter', 'Weather'], sensor: ['Sensor', 'Sensor'], svc: ['Dienst', 'Service'], log: ['Protokollzeile', 'Log entry'], sync: ['Upload', 'Upload'], note: ['Meldung', 'Notification'] };
const SELB = {};
function selBody() {
  const s = ST.sel; if (!s || !SELB[s.t]) return null;
  const r = SELB[s.t](s.id); return r ? Object.assign({ kind: tx(SELK[s.t]) }, r) : null;
}
let SV_BUSY = false;
function renderInsp() {
  if (!WIDE || BARE) return; const el = $('#insp'), app = $('#app'); if (!el) return;
  const sb = selBody() || (ST.sel = null, inspHint()), shown = svInspShown();
  const was = app.classList.contains('insp-open'), act = document.activeElement, inMain = act && act.closest && act.closest('#main');
  const hide = tx(['Details ausblenden', 'Hide details']);
  el.setAttribute('aria-label', t('d.insp'));
  el.innerHTML = shown ? '<div class="insp-h"><div class="ik"><span class="eyebrow">' + esc(sb.kind) + '</span><h2>' + esc(sb.title) + '</h2></div><button type="button" class="ibtn insp-x" data-act="inspToggle" aria-label="' + esc(hide) + '" title="' + esc(hide) + '">' + I('x', 18) + '</button></div><div class="insp-b">' + sb.body + '</div>' : '';
  app.classList.toggle('insp-open', shown); paint(el); syncPlay(); svToggles();
  /* the content column changes its width with the inspector: charts are drawn again at their new width */
  if (was !== shown && innerWidth >= 1280 && !SV_BUSY) {
    SV_BUSY = true; const y = scrollY; renderMain(); scrollTo(0, y); SV_BUSY = false;
    if (inMain && ST.sel) { const cur = $('[data-sel="' + ST.sel.t + ':' + ST.sel.id + '"],[data-det="' + ST.sel.id + '"]', $('#main')); if (cur && cur.tabIndex >= 0) cur.focus({ preventScroll: true }); }
  }
}
function markSel() {
  $$('[data-det]').forEach((r) => r.setAttribute('aria-selected', String(!!(ST.sel && ST.sel.t === 'det' && r.dataset.det === ST.sel.id))));
  $$('[data-sel]').forEach((r) => r.setAttribute('aria-selected', String(!!ST.sel && r.dataset.sel === ST.sel.t + ':' + ST.sel.id)));
}
/* What this page lets you select: shown while the panel is open and nothing is selected. */
const SV_HINTS = {
  uebersicht: [['eine Erkennung unter „Gerade zu hören“', 'a detection under "Heard just now"'], ['eine offene Warnung', 'an open warning'], ['eine Aufnahmelücke in der Zeitleiste', 'a recording gap on the timeline']],
  'entdecken.ueberblick': [['eine Erkennung', 'a detection']],
  'entdecken.erkennungen': [['eine Erkennung in der Liste; Y, N und A prüfen sie', 'a detection in the list; Y, N and A review it']],
  'entdecken.statistik': [['eine Stunde in der Heatmap', 'an hour in the heat map'], ['einen Tagesbalken', 'a day bar']],
  'entdecken.morgenchor': [['den Punkt einer Art', 'the dot of a species']],
  'entdecken.zug': [['den Punkt einer Art', 'the dot of a species']],
  art: [['eine Erkennung dieser Art', 'a detection of this species']],
  zeitleiste: [['ein Ereignis in der Spur „Warnungen“', 'an event on the "Warnings" lane'], ['eine Aufnahmelücke', 'a recording gap'], ['eine Erkennung im Fenster', 'a detection in the window']],
  live: [['eine der letzten Erkennungen', 'one of the latest detections']],
  umwelt: [['einen Punkt im Verlauf', 'a point of the history'], ['einen Sensor', 'a sensor']],
  'station.mikrofone': [['ein Mikrofon: Zustand und Einstellungen', 'a microphone: state and settings']],
  'station.speicher': [['einen Upload im Verlauf', 'an upload in the history']],
  'station.diagnose': [['einen Dienst', 'a service'], ['eine Protokollzeile', 'a log line']],
  benachrichtigungen: [['eine Meldung', 'a notification']],
};
function inspHint() {
  const v = ST.route.v, key = v === 'entdecken' ? v + '.' + ST.tab : v === 'station' ? v + '.' + ST.stSub : v, list = SV_HINTS[key], view = VIEWS[v];
  return { kind: view && view.title ? view.title() : '', title: t('d.insp'), body: '<div class="empty"><span class="ei">' + I('info', 22) + '</span><h3>' + t('d.nosel') + '</h3>' +
    (list ? '<p>' + tx(['Auf dieser Seite lässt sich auswählen:', 'On this page you can select:']) + '</p><ul class="hint">' + list.map((x) => '<li>' + esc(tx(x)) + '</li>').join('') + '</ul>'
      : '<p>' + tx(['Auf dieser Seite gibt es nichts auszuwählen.', 'There is nothing to select on this page.']) + '</p>') + '</div>' +
    '<p class="xs muted" style="margin:0">' + tx(['Das Symbol oben rechts blendet diese Spalte aus und wieder ein.', 'The icon at the top right hides and shows this column.']) + '</p>' };
}
/* A selection always shows: it opens the panel if it is hidden. */
function select(sel) {
  ST.sel = sel; if (!WIDE) { openSel(); return; }
  if (innerWidth >= 1280) { if (!ST.inspOn) { ST.inspOn = true; store.set('insp', 'open'); } } else ST.inspDrawer = true;
  renderInsp(); markSel();
}
ACT.selClear = () => { ST.sel = null; if (innerWidth < 1280) ST.inspDrawer = false; renderInsp(); markSel(); };
ACT.inspToggle = () => {
  const on = !svInspShown(); if (innerWidth >= 1280) { ST.inspOn = on; store.set('insp', on ? 'open' : 'closed'); } else ST.inspDrawer = on;
  if (!on) ST.sel = null; renderInsp(); markSel();
};
ACT.sel = (el, e) => {
  if (e && e.target.closest('a[href],input,select,label')) return;
  const s = el.dataset.sel, i = s.indexOf(':'), k = s.slice(0, i), id = s.slice(i + 1);
  if (WIDE && ST.sel && ST.sel.t === k && ST.sel.id === id) { ACT.selClear(); return; }
  select({ t: k, id });
};
document.addEventListener('keydown', (e) => {
  if ((e.key === 'Enter' || e.key === ' ') && e.target.matches && e.target.matches('.pickable,[data-sel][tabindex]') && !e.target.matches('tr[data-det]')) { const fn = ACT[e.target.dataset.act]; if (fn) { e.preventDefault(); fn(e.target); } }
});
{ let rw = innerWidth, rz = 0; window.addEventListener('resize', () => { clearTimeout(rz); rz = setTimeout(() => { if (Math.abs(innerWidth - rw) > 40 && WIDE && !BARE) { rw = innerWidth; svLayout(); renderInsp(); svRefit(); } }, 160); }); }

SELB.det = (id) => { const d = detById(id); return d ? { title: spName(byId(d.species)), body: detDetail(d) } : null; };
function micForm(m) {
  const id = m.id;
  return '<div class="stack" style="gap:10px"><div class="eyebrow">' + tx(['Einstellungen', 'Settings']) + '</div>' +
    '<div><label class="lbl" for="mic-pf-' + id + '">' + t('mic.profile') + '</label><select class="fld w-l" id="mic-pf-' + id + '" data-ch="micProfile" data-id="' + id + '">' + S.profiles.map((p) => '<option value="' + p.slug + '"' + (p.slug === m.profile ? ' selected' : '') + '>' + esc(p.name) + '</option>').join('') + '</select></div>' +
    '<div class="row" style="gap:10px 14px;align-items:flex-end"><div><label class="lbl" for="mic-h-' + id + '">' + t('mic.height') + '</label><input class="fld w-s" type="number" min="0" max="30" step="0.1" id="mic-h-' + id + '" value="' + m.height + '" data-ch="micPlace" data-k="height" data-id="' + id + '"></div>' +
    '<div><label class="lbl" for="mic-d-' + id + '">' + t('mic.dir') + '</label><select class="fld" id="mic-d-' + id + '" data-ch="micPlace" data-k="dir" data-id="' + id + '">' + DIRS.map((d) => '<option' + (d === m.dir ? ' selected' : '') + '>' + d + '</option>').join('') + '</select></div></div></div>';
}
SELB.mic = (id) => { const m = micOf(id); if (!m) return null; const md = micDetail(m), i = md.lastIndexOf('<div class="row">'); return { title: m.name, body: md.slice(0, i) + micForm(m) + md.slice(i) }; };
SELB.cell = (id) => {
  const p = id.split('-').map(Number), d = p[0], h = p[1]; if (!(d >= 0 && d <= 6 && h >= 0 && h < 24)) return null;
  const t0 = DATA0 + d * D + h * H, g = ST.group, rows = pool(g).map((s) => ({ s, v: s.hourly[d][h] })).filter((x) => x.v > 0).sort((a, b) => b.v - a.v), n = sum(rows.map((x) => x.v));
  const dets = ALLD().filter((x) => x.t >= t0 && x.t < t0 + H && modK(x.kind) && (g === 'all' || x.kind === g)).slice(0, 6);
  return { title: F.day(t0) + ' · ' + svHour(h) + '–' + svHour(h + 1), body:
    '<div class="kpi" style="padding:0"><div class="v">' + F.n(n) + '</div><div class="s">' + tn('u.det', n) + ' · ' + rows.length + ' ' + tn('u.species', rows.length) + (g === 'all' ? '' : ' · ' + t('g.' + g)) + '</div></div>' +
    (rows.length ? '<div><div class="eyebrow" style="margin-bottom:4px">' + tx(['Arten in dieser Stunde', 'Species in this hour']) + '</div>' + barList(rows.slice(0, 6).map((x) => ({ l: spName(x.s), s: '<i>' + esc(x.s.sci) + '</i>', v: x.v, href: '#art-' + x.s.id, lead: playBtn('sp:' + x.s.id, spName(x.s)), c: gColor(x.s.kind) }))) + '</div>' : '<p class="small muted">' + tx(['Keine Erkennungen in dieser Stunde.', 'No detections in this hour.']) + '</p>') +
    (dets.length ? '<div><div class="eyebrow" style="margin-bottom:4px">' + t('tab.erkennungen') + '</div><div class="lst">' + dets.map(detLi).join('') + '</div></div>' : n ? '<p class="xs muted">' + tx(['Einzelne Erkennungen liegen im Prototyp nur für die letzten 26 Stunden vor.', 'The prototype holds single detections for the last 26 hours only.']) + '</p>' : '') +
    svRangeBtns(t0, t0 + H, DATA0 + d * D, DATA0 + (d + 1) * D) };
};
SELB.day = (id) => {
  const d = +id; if (!(d >= 0 && d <= 6)) return null; const t0 = DATA0 + d * D, g = ST.group;
  const rows = pool(g).map((s) => ({ s, v: sum(s.hourly[d]) })).filter((x) => x.v > 0).sort((a, b) => b.v - a.v), n = sum(rows.map((x) => x.v));
  const hrs = Array.from({ length: 24 }, (_, h) => sum(pool(g).map((s) => s.hourly[d][h])));
  return { title: F.day(t0), body:
    '<div class="kpi" style="padding:0"><div class="v">' + F.n(n) + '</div><div class="s">' + tn('u.det', n) + ' · ' + rows.length + ' ' + tn('u.species', rows.length) + (g === 'all' ? '' : ' · ' + t('g.' + g)) + '</div></div>' +
    '<div><div class="eyebrow" style="margin-bottom:4px">' + tx(['Verlauf über den Tag', 'Course of the day']) + '</div>' + V.bars({ values: hrs, labels: hrs.map((_, h) => String(h).padStart(2, '0')), every: 3, w: 314, h: 120, color: 'var(--text-muted)', label: tx(['Erkennungen je Stunde', 'Detections per hour']) }) + '</div>' +
    (rows.length ? '<div><div class="eyebrow" style="margin-bottom:4px">' + tx(['Häufigste Arten', 'Most frequent species']) + '</div>' + barList(rows.slice(0, 5).map((x) => ({ l: spName(x.s), s: '<i>' + esc(x.s.sci) + '</i>', v: x.v, href: '#art-' + x.s.id, lead: playBtn('sp:' + x.s.id, spName(x.s)), c: gColor(x.s.kind) }))) + '</div>' : '') +
    svRangeBtns(t0, Math.min(S.now(), t0 + D)) };
};
SELB.sp = (id) => {
  const s = byId(id); if (!s) return null; const r = spStat(s, RB());
  return { title: spName(s), body: '<div class="peek">' + artImg(s, 150) + '</div>' +
    '<div class="row nw">' + playBtn('sp:' + s.id, spName(s), 'lg') + '<div class="grow"><div style="font-weight:600">' + esc(spName(s)) + '</div><div class="small muted"><i>' + esc(s.sci) + '</i></div></div></div>' +
    svKv([[esc(rLabel()), F.n(r.n) + ' ' + tn('u.det', r.n), 'mono'], [tx(['Nachgewiesen', 'Present']), den(r)], [tx(['Erstnachweis', 'First record']), F.dt(s.firstSeen)], s.lastHeard ? [tx(['Zuletzt gehört', 'Last heard']), F.dt(s.lastHeard)] : null]) +
    '<div class="row"><a class="btn sm pri" href="#art-' + s.id + '">' + I('leaf', 16) + t('b.portrait') + '</a></div>' };
};
SELB.ev = (id) => {
  const e = EVS[+id]; if (!e) return null;
  return { title: F.dt(e.t), body: '<div class="note ' + (e.k === 'info' ? 'info' : 'warn') + '">' + I(e.ic, 18) + '<div>' + esc(e.txt) + '</div></div>' +
    svKv([[t('col.time'), F.dayLong(e.t).replace(/, \d{4}$/, '') + ', ' + F.timeS(e.t), 'mono'], [tx(['Stufe', 'Level']), tx(e.k === 'bad' ? ['Fehler', 'Error'] : e.k === 'warn' ? ['Warnung', 'Warning'] : ['Hinweis', 'Notice'])]]) +
    '<div class="row"><a class="btn sm" href="#station-diagnose">' + I('terminal', 16) + tx(['Zur Diagnose', 'Open diagnostics']) + '</a></div>' + svRangeBtns(e.t - 30 * 60e3, e.t + 30 * 60e3) };
};
SELB.gap = (id) => {
  const p = id.split('~'), m = micOf(p[0]), gp = m && micGaps(m)[+p[1]]; if (!gp) return null;
  return { title: m.name, body: '<div class="note ' + (gp.k === 'off' ? 'info' : 'warn') + '">' + I(gp.k === 'bad' ? 'refresh' : gp.k === 'warn' ? 'download' : 'mic-off', 18) + '<div>' + esc(gp.txt) + '</div></div>' +
    svKv([[t('r.from'), F.dt(gp.a) + ' · ' + F.timeS(gp.a), 'mono'], [t('r.to'), F.dt(gp.b) + ' · ' + F.timeS(gp.b), 'mono'], [t('d.dur'), F.dur(gp.b - gp.a), 'mono'],
      [tx(['Ursache', 'Cause']), tx(gp.k === 'bad' ? ['Neustart durch den Watchdog', 'Restart by the watchdog'] : gp.k === 'warn' ? ['Update der Station', 'Station update'] : ['Mikrofon ausgeschaltet', 'Microphone switched off'])]]) +
    '<div class="row"><button type="button" class="btn sm" data-act="selMic" data-id="' + m.id + '">' + I('mic', 16) + esc(m.name) + '</button><a class="btn sm" href="#station-diagnose">' + I('terminal', 16) + tx(['Zur Diagnose', 'Open diagnostics']) + '</a></div>' +
    svRangeBtns(gp.a - 10 * 60e3, Math.min(S.now(), gp.b + 10 * 60e3)) };
};
SELB.wx = (id) => {
  const i = +id.slice(1), wx = S.weather;
  if (id[0] === 'd') { const x = wx.daily30[i]; if (!x) return null; const t0 = dayStart(S.now()) - (29 - i) * D;
    return { title: F.day(t0), body: svKv([[t('tl.temp'), F.n(x.temp, 1) + ' °C', 'mono'], [t('um.rain'), F.n(x.rain, 1) + ' mm', 'mono'], [t('ov.det'), F.n(x.det), 'mono']]) + '<p class="xs muted">' + tx(['Tagesmittel aus Open-Meteo, Erkennungen aller Gruppen.', 'Daily mean from Open-Meteo, detections of all groups.']) + '</p>' + svRangeBtns(t0, Math.min(S.now(), t0 + D)) }; }
  const x = wx.hours[i]; if (!x) return null;
  return { title: F.dt(x.t), body: svKv([[t('tl.temp'), F.n(x.temp, 1) + ' °C', 'mono'], [t('um.rain'), F.n(x.rain, 1) + ' mm', 'mono']]) + svRangeBtns(x.t, Math.min(S.now(), x.t + H), dayStart(x.t), Math.min(S.now(), dayStart(x.t) + D)) };
};
SELB.sensor = (id) => {
  const defs = [[t('um.case'), t('um.cpu'), S.system.tempC + ' °C', 'hwmon · cpu_thermal', 80], [t('um.ssd'), 'NVMe', S.system.ssdTempC + ' °C', 'smartctl · nvme0', 70], [t('um.battery'), '', null], [t('um.solar'), '', null]], x = defs[+id]; if (!x) return null;
  return { title: x[0], body: x[2] == null
    ? '<div class="note info">' + I('info', 18) + '<div>' + esc(t('um.nosensor')) + '. ' + deo('Akku und Solarregler werden über I²C (zum Beispiel INA219) angeschlossen und erscheinen dann hier automatisch.') + '</div></div>'
    : '<div class="kpi" style="padding:0"><div class="v">' + x[2] + '</div><div class="s">' + esc(x[1]) + '</div></div>' + svKv([[tx(['Quelle', 'Source']), x[3], 'mono small'], [tx(['Stand', 'Updated']), tx(['vor 10 s', '10 s ago'])], [tx(['Warnung ab', 'Warning from']), x[4] + ' °C', 'mono']]) +
      '<div class="row"><a class="btn sm" href="#station-diagnose">' + I('terminal', 16) + tx(['Zur Diagnose', 'Open diagnostics']) + '</a></div>' };
};
SELB.svc = (name) => {
  const s = S.services.find((x) => x.name === name); if (!s) return null; const lines = LOGS.filter((l) => l.svc === s.name).slice(-5);
  return { title: s.name, body: '<div class="row">' + dotl(s.state === 'running' ? 'good' : 'off', t(s.state === 'running' ? 's.running' : 's.idle')) + '<span class="tag">tier ' + s.tier + '</span></div><p class="small muted" style="margin:0">' + esc(s.label) + (s.note ? ' · ' + esc(s.note) : '') + '</p>' +
    svKv([['CPU', s.cpu + ' %', 'mono'], ['RAM', s.mem + ' MB', 'mono'], [t('dg.restarts'), String(s.restarts), 'mono']]) +
    (lines.length ? '<div><div class="eyebrow" style="margin-bottom:4px">' + tx(['Letzte Protokollzeilen', 'Latest log lines']) + '</div><pre class="logf">' + lines.map((l) => esc(F.timeS(l.t) + ' ' + l.level.toUpperCase() + ' ' + l.event + ' ' + l.msg)).join('\n') + '</pre></div>' : '') +
    '<div class="row"><button type="button" class="btn sm" data-act="logOnly" data-s="' + esc(s.name) + '">' + I('filter', 16) + tx(['Protokoll filtern', 'Filter the log']) + '</button><button type="button" class="btn sm" data-act="svcRestart" data-s="' + esc(s.name) + '">' + I('refresh', 16) + t('b.restart') + '</button></div>' };
};
ACT.logOnly = (el) => { ST.logs.svc = el.dataset.s; rerender(); const c = $('#con'); if (c) c.scrollIntoView({ block: 'nearest' }); };
SELB.log = (id) => {
  const l = LOGS.find((x) => x.u === +id); if (!l) return null; const f = []; l.msg.replace(/(\w+)=("[^"]*"|\S+)/g, (m, k, v) => { f.push([esc(k), esc(v.replace(/^"|"$/g, '')), 'mono small']); return m; });
  return { title: l.event, body: svKv([[t('col.time'), F.timeS(l.t), 'mono'], [t('dg.svc'), esc(l.svc), 'mono'], [tx(['Stufe', 'Level']), l.level.toUpperCase(), 'mono']].concat(f)) +
    '<div><div class="eyebrow" style="margin-bottom:4px">' + tx(['Zeile', 'Line']) + '</div><pre class="logf">' + esc(l.event + ' ' + l.msg) + '</pre></div>' +
    '<div class="row"><button type="button" class="btn sm" data-act="logOnly" data-s="' + esc(l.svc) + '">' + I('filter', 16) + tx(['Nur diesen Dienst', 'This service only']) + '</button></div>' };
};
SELB.sync = (id) => {
  const h = S.sync.history[+id]; if (!h) return null;
  return { title: F.dt(h.t) + ' · ' + h.mic, body: '<div class="row">' + dotl(h.ok ? 'good' : 'bad', tx(h.ok ? ['Hochgeladen', 'Uploaded'] : ['Fehlgeschlagen', 'Failed'])) + '</div>' +
    svKv([[tx(['Datei', 'File']), esc(h.file), 'mono small'], [t('col.mic'), esc(h.mic)], [tx(['Größe', 'Size']), F.n(h.size, 1) + ' MB', 'mono'], h.ok ? [t('d.dur'), F.n(h.s, 1) + ' s', 'mono'] : [tx(['Fehler', 'Error']), t('err.webdav_timeout')], [t('sy.target'), esc(S.sync.target.url + S.sync.target.path), 'mono small'], [tx(['Versuche', 'Attempts']), h.ok ? '1' : '3', 'mono']]) +
    (h.ok ? '' : '<div class="row"><button type="button" class="btn sm pri" data-act="syncRetry" data-i="' + id + '">' + I('refresh', 16) + tx(['Erneut versuchen', 'Retry']) + '</button></div>') };
};
SELB.note = (id) => {
  const n = NOTES.find((x) => x.kind === 'warn' && x.id === id); if (!n) return null; const w = n.w, warn = w.level === 'warn';
  return { title: tx(warn ? ['Warnung', 'Warning'] : ['Hinweis', 'Notice']), body: '<div class="note ' + (warn ? 'warn' : 'info') + '">' + I(warn ? 'warning' : 'info', 18) + '<div>' + esc(warnText(w)) + '</div></div>' +
    svKv([[t('col.time'), F.dt(n.t) + ' · ' + F.ago(n.t)], [tx(['Stand', 'State']), tx(n.read ? ['gelesen', 'read'] : ['ungelesen', 'unread'])]]) +
    '<div class="row"><a class="btn sm pri" href="' + w.where + '">' + tx(['Zur Ursache', 'Go to the cause']) + I('chevron-right', 16) + '</a>' + (n.read ? '' : '<button type="button" class="btn sm" data-act="noteRead" data-id="' + esc(id) + '">' + I('check', 16) + tx(['Als gelesen markieren', 'Mark as read']) + '</button>') + '</div>' };
};
ACT.noteRead = (el) => { const n = NOTES.find((x) => x.id === el.dataset.id); if (n) n.read = true; updBell(); rerender(); };

/* ----- pages: what can be selected on each ----- */
{ const base = VIEWS.uebersicht.render;
  VIEWS.uebersicht.render = function () {
    const html = base.call(this); if (!WIDE) return html;
    return svDom(html, (root) => {
      const first = root.querySelector('.page > .sec'), wc = svCard(root, t('ov.warnings')), warns = WARN.filter((x) => x.level === 'warn'); if (!first) return;
      const row = document.createElement('div'); row.className = 'sec grid g2';
      row.innerHTML = card(t('ov.listening'), chipNow(), '<div class="lst" data-live="hear">' + hearList() + '</div>');
      if (wc) { const ws = wc.closest('.sec'); row.appendChild(wc); if (ws && !ws.children.length) ws.remove(); wc.querySelectorAll('.lst > .li').forEach((li, i) => { if (warns[i]) svPick(li, 'note:' + warns[i].id); }); }
      first.after(row);
    });
  }; }
{ const base = STSUB.mikrofone;
  STSUB.mikrofone = () => svDom(base(), (root) => root.querySelectorAll('section.card[data-mic]').forEach((c) => {
    const f = c.querySelector('[data-ch="micProfile"]'), r = f && f.closest('.row'); if (r) r.remove();
    const b = c.querySelector('[data-act="selMic"]'); if (b) b.textContent = tx(['Einstellungen und Details', 'Settings and details']);
    c.dataset.sel = 'mic:' + c.dataset.mic; c.setAttribute('aria-selected', 'false');
  })); }
{ const base = STSUB.speicher;
  STSUB.speicher = () => svDom(base(), (root) => { const c = svCard(root, t('sy.history')); if (!c) return; const hist = S.sync.history.filter((h) => h.t >= RB().t0); c.querySelectorAll('.lst > .li').forEach((li, i) => { if (hist[i]) svPick(li, 'sync:' + S.sync.history.indexOf(hist[i])); }); }); }
{ const base = STSUB.diagnose;
  STSUB.diagnose = () => svDom(base(), (root) => { const c = svCard(root, t('dg.services')); if (c) c.querySelectorAll('tbody tr').forEach((tr, i) => { if (S.services[i]) { tr.removeAttribute('style'); svPick(tr, 'svc:' + S.services[i].name); } }); }); }
{ const base = VIEWS.umwelt.render;
  VIEWS.umwelt.render = function () { return svDom(base.call(this), (root) => { const c = svCard(root, t('um.sensors')); if (c) c.querySelectorAll('.lst > .li').forEach((li, i) => svPick(li, 'sensor:' + i)); }); }; }
{ const base = VIEWS.benachrichtigungen.render;
  VIEWS.benachrichtigungen.render = function () {
    return svDom(base.call(this), (root) => { const f = ST.notesF, list = NOTES.filter((n) => f === 'all' || n.kind === f);
      root.querySelectorAll('.card > .lst > .li').forEach((li, i) => { const n = list[i]; if (!n) return;
        if (n.kind === 'det') { li.dataset.det = n.d.id; li.dataset.act = 'selDet'; li.tabIndex = 0; li.setAttribute('aria-selected', 'false'); li.classList.add('pickable'); const a = li.querySelector('a.btn'); if (a) a.remove(); }
        else svPick(li, 'note:' + n.id); }); });
  }; }

/* charts: a bar or a point can be picked when the caller names what it stands for */
(function () {
  const lab = (o, i) => '<title>' + esc(String(o.labels ? o.labels[i] : i)) + '</title>';
  const add = (k, geom) => { const f = V[k]; V[k] = (o) => { const s = f(o); if (!o.pick) return s; const m = /data-vw="(\d+)"/.exec(s); return s.replace('</svg>', geom(o, m ? +m[1] : o.w || 640) + '</svg>'); }; };
  add('bars', (o, w) => { const h = o.h || 180, L0 = 28, T = 10, B = 24, n = o.values.length, bw = (w - L0 - 6) / n; return o.values.map((_, i) => '<rect class="pick" data-act="sel" data-sel="' + o.pick(i) + '" x="' + (L0 + i * bw).toFixed(1) + '" y="' + T + '" width="' + bw.toFixed(1) + '" height="' + (h - T - B) + '" rx="3">' + lab(o, i) + '</rect>').join(''); });
  add('line', (o, w) => { const h = o.h || 220, L0 = o.left == null ? 40 : o.left, R0 = o.right == null ? 26 : o.right, n = o.series[0].values.length, st = (w - L0 - R0) / Math.max(1, n - 1); return o.series[0].values.map((_, i) => '<rect class="pick" data-act="sel" data-sel="' + o.pick(i) + '" x="' + Math.max(0, L0 + i * st - st / 2).toFixed(1) + '" y="12" width="' + st.toFixed(1) + '" height="' + (h - 38) + '" rx="3">' + lab(o, i) + '</rect>').join(''); });
})();

/* timeline: the window stays on the page, the selected detection, gap or event goes to the inspector */
function dockHtml() {
  const list = dockList(), sel = (ST.sel && ST.sel.t === 'det' && list.find((d) => d.id === ST.sel.id)) || list[0];
  const same = sel ? list.filter((d) => d.kind === sel.kind).slice(0, 8) : [];
  return '<div class="grid g2">' + card(t('tl.dock') + ' · ' + F.n(list.length), '<span class="grow"></span><button type="button" class="btn sm" data-act="rangeFromWin">' + I('calendar', 16) + tx(['Fenster als Zeitraum', 'Window as range']) + '</button>', list.length ? '<div class="lst" style="max-height:380px;overflow:auto;padding-right:4px">' + list.slice(0, 60).map(detLi).join('') + '</div>' : empty('info', t('tl.nodet'), esc(t('den.mock')))) +
    card(t('tl.window') + ': ' + F.n(same.length) + ' ' + tn('u.call', same.length), '', same.length ? '<div class="spec"><canvas data-calls="' + same.map((d) => d.species + ':' + d.seed).join(',') + '" style="height:120px" role="img" aria-label="' + esc(t('tl.spec')) + '"></canvas></div><p class="xs muted" style="margin:8px 0 0">' + tx(['Eine Erkennung links auswählen zeigt Spektrogramm, Prüfung und Details rechts.', 'Select a detection on the left to see its spectrogram, review and details on the right.']) + '</p>' : empty('info', t('tl.nodet'), '')) + '</div>';
}
ACT.tlEv = (el) => {
  const i = +el.dataset.i, e = EVS[i]; if (!e) return; const b = RB(), sp = ST.tl.w1 - ST.tl.w0;
  ST.tl.w0 = clamp(e.t - sp / 2, b.t0, (b.end || b.t1) - sp); ST.tl.w1 = ST.tl.w0 + sp; placeSel(); renderDock(); select({ t: 'ev', id: String(i) });
};

/* ----- player: mini player on the phone, a bar along the bottom on the desktop ----- */
function renderMini() {
  const on = !!P.id || LV.on, app = $('#app'); let title = '', sub = '', ic = 'live';
  if (LV.on) { const m = micOf(ST.live.mic); title = t('lv.listening', { m: m.name }); sub = liveKind() === 'bat' ? t('d.te') : m.model; }
  else if (on) { const s = byId(P.d.species); title = spName(s); sub = (P.d.t ? F.dt(P.d.t) : '') + (P.d.mic ? ' · ' + micOf(P.d.mic).name : '') + (s.kind === 'bat' ? ' · ' + t('d.te') : ''); ic = s.kind; }
  if (WIDE) {
    const B = $('#pbar'); if (!B) return; const key = on ? (LV.on ? 'live:' + ST.live.mic + ST.live.band : P.id) + '|' + L : '';
    B.hidden = !on; app.classList.toggle('has-pbar', on); if (B.dataset.k === key) return; B.dataset.k = key;
    B.setAttribute('aria-label', tx(['Wiedergabe', 'Playback']));
    B.innerHTML = !on ? '' : '<span class="mic-i">' + I(ic, 20) + '</span><button type="button" class="mt" data-act="miniOpen" title="' + esc(tx(['Details öffnen', 'Open details'])) + '"><b>' + esc(title) + '</b><span>' + esc(sub) + '</span></button>' +
      (LV.on ? '<span class="lv"><i></i>' + tx(['Live', 'Live']) + '</span>' : '<span class="pp" aria-hidden="true"><i style="animation:pbrun ' + P.dur.toFixed(2) + 's linear ' + (-(performance.now() - P.t0) / 1000).toFixed(2) + 's forwards"></i></span>') +
      '<button type="button" class="ibtn" data-act="miniStop" aria-label="' + esc(t(LV.on ? 'lv.stop' : 'b.pause')) + '">' + I(LV.on ? 'stop' : 'pause', 22) + '</button><button type="button" class="ibtn" data-act="miniStop" aria-label="' + esc(t('b.close')) + '">' + I('x', 20) + '</button>';
    return;
  }
  const M = $('#mini'); if (!M) return; M.hidden = !on; app.classList.toggle('has-mini', on);
  if (!on) { M.innerHTML = ''; return; }
  M.innerHTML = '<span class="mic-i">' + I(ic, 20) + '</span><button type="button" class="mt" data-act="miniOpen" style="text-align:left"><b>' + esc(title) + '</b><span>' + esc(sub) + '</span></button>' +
    '<button type="button" class="ibtn" data-act="miniStop" aria-label="' + esc(t('b.pause')) + '">' + I('pause', 22) + '</button><button type="button" class="ibtn" data-act="miniStop" aria-label="' + esc(t('b.close')) + '">' + I('x', 20) + '</button>';
}
