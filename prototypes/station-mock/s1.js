
'use strict';
/* =====================================================================
   Silvasonic Station · consolidated click prototype · direction "Nordlicht"
   Modules: utilities · catalogue (t) · formatting · data model · state ·
   theme · router · shell (wide/compact) · overlays · player · views ·
   live feed · events · boot
   ===================================================================== */
const S = window.SILVA, V = window.VIZ, I = window.ICON;
const H = S.HOUR, D = S.DAY, TZ = S.TZ;

/* ---------- 1. utilities ---------- */
const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
const esc = (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const sum = (a) => a.reduce((x, y) => x + y, 0);
const reduceMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
const norm = (s) => String(s).toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, '');
const store = {
  get(k, d) { try { const v = localStorage.getItem('silvasonic-station.' + k); return v == null ? d : v; } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem('silvasonic-station.' + k, v); } catch (e) { /* storage unavailable: keep in memory only */ } },
};
const clone = (o) => JSON.parse(JSON.stringify(o));
const getP = (o, p) => p.split('.').reduce((a, k) => (a == null ? a : a[k]), o);
const setP = (o, p, v) => { const ks = p.split('.'), l = ks.pop(); ks.reduce((a, k) => a[k], o)[l] = v; };

/* ---------- 2. catalogue: t('key') with de/en; long texts German-only via deo() ---------- */
let L = 'de';
const CAT = {
  'nav.obs': ['Beobachten', 'Observe'], 'nav.ops': ['Betreiben', 'Operate'],
  'nav.uebersicht': ['Übersicht', 'Overview'], 'nav.heute': ['Heute', 'Today'], 'nav.entdecken': ['Entdecken', 'Explore'],
  'nav.zeitleiste': ['Zeitleiste', 'Timeline'], 'nav.live': ['Live', 'Live'], 'nav.umwelt': ['Umwelt', 'Environment'],
  'nav.station': ['Station', 'Station'], 'nav.einstellungen': ['Einstellungen', 'Settings'], 'nav.mehr': ['Mehr', 'More'],
  'nav.benachrichtigungen': ['Benachrichtigungen', 'Notifications'], 'nav.export': ['Export', 'Export'], 'nav.sprache': ['Sprache', 'Language'],
  'nav.ersteinrichtung': ['Ersteinrichtung ansehen', 'View first-time setup'], 'nav.info': ['Info', 'About'], 'nav.anmelden': ['Anmelden', 'Sign in'],
  'nav.abmelden': ['Abmelden', 'Sign out'], 'nav.konto': ['Konto', 'Account'], 'nav.theme': ['Darstellung', 'Appearance'], 'nav.art': ['Artporträt', 'Species profile'],
  'nav.main': ['Hauptnavigation', 'Main navigation'], 'nav.tabs': ['Reiter', 'Tabs'], 'nav.usermenu': ['Nutzermenü', 'User menu'],
  'g.all': ['Alle', 'All'], 'g.bird': ['Vögel', 'Birds'], 'g.bat': ['Fledermäuse', 'Bats'], 'g.lens': ['Artengruppe', 'Species group'],
  'tab.ueberblick': ['Überblick', 'Overview'], 'tab.arten': ['Arten', 'Species'], 'tab.erkennungen': ['Erkennungen', 'Detections'], 'tab.statistik': ['Statistik', 'Statistics'],
  'tab.morgenchor': ['Morgenchor', 'Dawn chorus'], 'tab.zug': ['Zug und Phänologie', 'Migration and phenology'], 'tab.ultraschall': ['Ultraschall', 'Ultrasound'], 'tab.nacht': ['Nachtaktivität', 'Night activity'],
  'st.mikrofone': ['Mikrofone', 'Microphones'], 'st.speicher': ['Speicher und Sync', 'Storage and sync'], 'st.diagnose': ['Diagnose', 'Diagnostics'],
  'r.heute': ['Heute', 'Today'], 'r.24h': ['24 h', '24 h'], 'r.7t': ['7 Tage', '7 days'], 'r.30t': ['30 Tage', '30 days'], 'r.saison': ['Saison', 'Season'], 'r.eigen': ['Eigener Zeitraum', 'Custom range'],
  'r.label': ['Zeitraum', 'Range'], 'r.na': ['gilt hier nicht', 'not used here'], 'r.now': ['Jetzt', 'Now'], 'r.own': ['Eigene Zeit', 'Own time'],
  'r.ex': ['Beispielwert, hochgerechnet aus 7 Tagen', 'Sample value, extrapolated from 7 days'], 'r.from': ['Von', 'From'], 'r.to': ['Bis', 'To'], 'r.apply': ['Übernehmen', 'Apply'],
  'r.saisonL': ['Saison 2026 (seit 1. März)', 'Season 2026 (since 1 March)'], 'r.fixed': ['fest auf heute', 'fixed to today'],
  's.rec': ['Nimmt auf', 'Recording'], 's.clock': ['Uhr synchron', 'Clock synced'], 's.clockno': ['Uhr nicht synchron', 'Clock not synced'], 's.sync': ['Sync', 'Sync'],
  's.off': ['Aus', 'Off'], 's.starting': ['Startet', 'Starting'], 's.running': ['läuft', 'running'], 's.idle': ['wartet', 'idle'], 's.uploading': ['Lädt hoch', 'Uploading'], 's.ok': ['in Ordnung', 'OK'],
  'b.play': ['Abspielen', 'Play'], 'b.pause': ['Pause', 'Pause'], 'b.close': ['Schließen', 'Close'], 'b.back': ['Zurück', 'Back'], 'b.next': ['Weiter', 'Next'],
  'b.save': ['Speichern', 'Save'], 'b.discard': ['Verwerfen', 'Discard'], 'b.cancel': ['Abbrechen', 'Cancel'], 'b.undo': ['Rückgängig', 'Undo'], 'b.copy': ['Link kopieren', 'Copy link'],
  'b.export': ['Exportieren', 'Export'], 'b.search': ['Suchen oder Befehl', 'Search or command'], 'b.more': ['Mehr laden', 'Load more'], 'b.view': ['Ansehen', 'View'],
  'b.markread': ['Alle als gelesen markieren', 'Mark all as read'], 'b.retry': ['Erneut senden', 'Retry'], 'b.restart': ['Neu starten', 'Restart'], 'b.accept': ['Mit Vorschlag einrichten', 'Set up with suggestion'],
  'b.ignore': ['Ignorieren', 'Ignore'], 'b.larger': ['Größer', 'Larger'], 'b.smaller': ['Kleiner', 'Smaller'], 'b.reset': ['Vorlagenwert', 'Template value'], 'b.filter': ['Filter', 'Filter'],
  'b.all': ['Alle anzeigen', 'Show all'], 'b.portrait': ['Artporträt öffnen', 'Open species profile'], 'b.listen': ['Anhören', 'Listen'], 'b.details': ['Details', 'Details'],
  'b.openTl': ['Zeitleiste öffnen', 'Open timeline'], 'b.explore': ['Entdecken', 'Explore'], 'b.reload': ['Anzeigen', 'Show'], 'b.done': ['Fertig', 'Done'],
  'rv.ok': ['Richtig', 'Correct'], 'rv.false': ['Falsch', 'Wrong'], 'rv.other': ['Andere Art', 'Other species'], 'rv.none': ['ungeprüft', 'unreviewed'],
  'rv.keys': ['Tasten: Y richtig · N falsch · A andere Art', 'Keys: Y correct · N wrong · A other species'], 'rv.saved': ['Als „{v}“ markiert', 'Marked as “{v}”'], 'rv.as': ['geprüft: {sp}', 'reviewed: {sp}'],
  'q.roh': ['roh', 'raw'], 'q.kal': ['kalibriert', 'calibrated'], 'q.ver': ['verifiziert', 'verified'], 'q.label': ['Qualitätsstufe', 'Quality level'],
  'col.time': ['Zeit', 'Time'], 'col.species': ['Art', 'Species'], 'col.conf': ['Konfidenz', 'Confidence'], 'col.mic': ['Mikrofon', 'Microphone'], 'col.quality': ['Qualität', 'Quality'],
  'col.review': ['Prüfung', 'Review'], 'col.model': ['Modellversion', 'Model version'], 'col.play': ['Abspielen', 'Play'],
  'f.allspecies': ['Alle Arten', 'All species'], 'f.allmics': ['Alle Mikrofone', 'All microphones'], 'f.minconf': ['Mindestkonfidenz', 'Minimum confidence'], 'f.allq': ['Alle Stufen', 'All levels'],
  'f.review': ['Prüfstatus', 'Review status'], 'f.allr': ['Alle', 'All'], 'f.search': ['Art suchen', 'Search species'], 'f.sort': ['Sortieren', 'Sort'], 'f.reset': ['Filter zurücksetzen', 'Reset filters'],
  'sort.count': ['Anzahl', 'Count'], 'sort.name': ['Name', 'Name'], 'sort.last': ['Zuletzt gehört', 'Last heard'], 'sort.first': ['Erstnachweis', 'First record'],
  'u.det': ['Erkennung|Erkennungen', 'detection|detections'], 'u.species': ['Art|Arten', 'species|species'], 'u.file': ['Datei|Dateien', 'file|files'], 'u.call': ['Ruf|Rufe', 'call|calls'],
  'den.days': ['an {a} von {b} Aufnahmetagen', 'on {a} of {b} recording days'], 'den.hours': ['in {a} von {b} Aufnahmestunden', 'in {a} of {b} recording hours'],
  'den.shown': ['Zeige {a} von {b} Erkennungen', 'Showing {a} of {b} detections'], 'den.of': ['{a} von {b}', '{a} of {b}'],
  'den.mock': ['Einzelerkennungen liegen im Prototyp nur für die letzten 26 Stunden vor.', 'The prototype holds individual detections for the last 26 hours only.'],
  'ov.glance': ['Auf einen Blick', 'At a glance'], 'ov.listening': ['Gerade zu hören', 'Heard just now'], 'ov.highlights': ['Highlights', 'Highlights'], 'ov.weather': ['Wetter', 'Weather'],
  'ov.newsp': ['Neue Arten', 'New species'], 'ov.chorus': ['Morgenchor', 'Dawn chorus'], 'ov.lanes': ['Zeitleiste', 'Timeline'], 'ov.det': ['Erkennungen', 'Detections'], 'ov.species': ['Arten', 'Species'],
  'ov.rec': ['Aufnahme', 'Recording'], 'ov.storage': ['Speicher', 'Storage'], 'ov.sync': ['Sync', 'Sync'], 'ov.first': ['Erster Sänger', 'First singer'], 'ov.top': ['Häufigste Art heute', 'Most frequent today'],
  'ov.batsNight': ['Letzte Nacht', 'Last night'], 'ov.mics': ['{a} von {b} Mikrofonen', '{a} of {b} microphones'], 'ov.last': ['zuletzt {sp} {ago}', 'last {sp} {ago}'],
  'ov.free': ['{n} GB frei', '{n} GB free'], 'ov.queue': ['{n} in der Warteschlange', '{n} queued'], 'ov.new': ['Neu', 'New'], 'ov.nonew': ['Keine neuen Arten im Zeitraum.', 'No new species in this range.'],
  'ov.firstAt': ['erstmals {t}', 'first {t}'], 'ov.warnings': ['Offene Warnungen', 'Open warnings'], 'ov.nowarn': ['Keine offenen Warnungen.', 'No open warnings.'],
  'ov.phase': ['Tagesphase', 'Phase of day'], 'ph.night': ['Nacht', 'Night'], 'ph.dusk': ['Dämmerung', 'Twilight'], 'ph.day': ['Tag', 'Day'],
  'ph.afterSR': ['{d} nach Sonnenaufgang', '{d} after sunrise'], 'ph.beforeSR': ['{d} vor Sonnenaufgang', '{d} before sunrise'], 'ph.afterSS': ['{d} nach Sonnenuntergang', '{d} after sunset'], 'ph.beforeSS': ['{d} vor Sonnenuntergang', '{d} before sunset'],
  'ov.sunrise': ['Sonnenaufgang', 'Sunrise'], 'ov.sunset': ['Sonnenuntergang', 'Sunset'], 'ov.minBefore': ['{n} Min. vor Sonnenaufgang', '{n} min before sunrise'],
  'ago.s': ['vor {n} s', '{n} s ago'], 'ago.m': ['vor {n} Min.', '{n} min ago'], 'ago.h': ['vor {n} Std.', '{n} h ago'], 'ago.d': ['vor {n} Tg.', '{n} d ago'],
  'al.storage_high': ['Speicher zu {pct} % belegt. Die Bereinigung beginnt bei {at} %, voraussichtlich in {h} Std.', 'Storage {pct} % full. Clean-up starts at {at} %, in about {h} h.'],
  'al.new_species': ['Neue Art an dieser Station: {sp} ({conf}).', 'New species at this station: {sp} ({conf}).'],
  'al.level_low': ['{mic}: Pegel niedrig ({db} dB) bei Verstärkung {gain} dB.', '{mic}: low level ({db} dB) at {gain} dB gain.'],
  'al.det': ['{sp} erkannt ({conf}) · {mic}', '{sp} detected ({conf}) · {mic}'], 'al.pending': ['Neues Gerät erkannt: {model}', 'New device detected: {model}'],
  'al.sync_fail': ['Upload fehlgeschlagen: {err}', 'Upload failed: {err}'], 'err.webdav_timeout': ['Zeitüberschreitung (WebDAV, 30 s)', 'Timeout (WebDAV, 30 s)'],
  'ev.cleanup': ['Bereinigung ({lvl}): {files} Dateien, {gb} GB', 'Clean-up ({lvl}): {files} files, {gb} GB'], 'ev.watchdog': ['Watchdog: {mic} neu gestartet, Lücke {s} s', 'Watchdog: {mic} restarted, gap {s} s'],
  'ev.update': ['Update installiert, Aufnahme {m} Min. pausiert', 'Update installed, recording paused {m} min'], 'ev.micoff': ['{mic} ausgeschaltet', '{mic} turned off'],
  'lvl.normal': ['Normal', 'Normal'], 'lvl.precaution': ['Vorsorglich', 'Precautionary'], 'reason.uploaded': ['Älteste, bereits hochgeladene Aufnahmen', 'Oldest recordings already uploaded'], 'reason.over70': ['Belegung über 70 %', 'Usage above 70 %'],
  'no.title': ['Benachrichtigungen', 'Notifications'], 'no.empty': ['Keine Benachrichtigungen.', 'No notifications.'], 'no.warn': ['Warnungen', 'Warnings'], 'no.det': ['Erkennungen', 'Detections'],
  'pal.ph': ['Arten, Mikrofone, Seiten oder Aktionen', 'Species, microphones, pages or actions'], 'pal.species': ['Arten', 'Species'], 'pal.mics': ['Mikrofone', 'Microphones'],
  'pal.nav': ['Navigation', 'Navigation'], 'pal.act': ['Aktionen', 'Actions'], 'pal.none': ['Nichts gefunden.', 'Nothing found.'], 'pal.title': ['Suchen', 'Search'],
  'act.range': ['Zeitraum: {r}', 'Range: {r}'], 'act.group': ['Gruppe: {g}', 'Group: {g}'], 'act.mute': ['Mikrofon {m} stummschalten', 'Mute microphone {m}'], 'act.unmute': ['Mikrofon {m} einschalten', 'Turn on microphone {m}'],
  'act.lang': ['Sprache: {l}', 'Language: {l}'], 'act.theme': ['Darstellung: {t}', 'Appearance: {t}'], 'act.export': ['Erkennungen exportieren', 'Export detections'],
  'th.system': ['System', 'System'], 'th.light': ['Hell', 'Light'], 'th.dark': ['Dunkel', 'Dark'],
  'd.context': ['Kontext ±10 s', 'Context ±10 s'], 'd.clockT': ['Zeitstempel unsicher', 'Timestamp uncertain'],
  'd.clock': ['Die Uhr der Station war bei dieser Aufnahme nicht synchron. Die Zeit kann um einige Sekunden abweichen.', 'The station clock was not synced for this recording. The time may be off by a few seconds.'],
  'd.copied': ['Link kopiert', 'Link copied'], 'd.copysel': ['Link markiert, mit Strg+C kopieren', 'Link selected, press Ctrl+C'], 'd.nosel': ['Nichts ausgewählt', 'Nothing selected'],
  'd.noselT': ['Wähle eine Erkennung oder ein Mikrofon, um hier Details zu sehen.', 'Select a detection or microphone to see details here.'], 'd.recent': ['Letzte Erkennungen', 'Latest detections'],
  'd.choose': ['Welche Art ist es?', 'Which species is it?'], 'd.te': ['Zeitdehnung ×10', 'Time expansion ×10'], 'd.insp': ['Details', 'Details'], 'd.dur': ['Dauer', 'Duration'],
  'sp.häufig': ['häufig', 'common'], 'sp.regelmäßig': ['regelmäßig', 'regular'], 'sp.selten': ['selten', 'rare'], 'sp.neu': ['neu', 'new'],
  'sp.first': ['Erste Erkennung', 'First detection'], 'sp.last': ['Letzte Erkennung', 'Last detection'], 'sp.total': ['Gesamt seit Start', 'Total since start'], 'sp.conf': ['Mittlere Konfidenz', 'Mean confidence'],
  'sp.best': ['Beste Aufnahmen', 'Best recordings'], 'sp.activity': ['Aktivität nach Stunde', 'Activity by hour'], 'sp.clock': ['Uhrzeit', 'Clock time'], 'sp.relSR': ['relativ zum Sonnenaufgang', 'relative to sunrise'],
  'sp.relSS': ['relativ zum Sonnenuntergang', 'relative to sunset'], 'sp.source': ['Herkunft und Lizenz der Texte', 'Text sources and licence'], 'sp.family': ['Familie', 'Family'],
  'sp.descDe': ['Beschreibung nur auf Deutsch verfügbar', 'Description only available in German'], 'sp.prot': ['Streng geschützt (FFH-Anhang IV)', 'Strictly protected (Habitats Directive, Annex IV)'],
  'sp.nobest': ['Keine Einzelaufnahmen in den letzten 26 Stunden.', 'No individual recordings in the last 26 hours.'], 'sp.allDays': ['alle 7 Tage zusammen', 'all 7 days combined'], 'sp.callBtn': ['Ruf anhören', 'Play call'],
  'sp.count': ['{n} Erkennungen', '{n} detections'], 'sp.none': ['Keine Art passt zur Suche.', 'No species matches the search.'], 'sp.photo': ['Foto', 'Photo'], 'sp.klang': ['Klangbild', 'Sound image'],
  'stt.heat': ['Aktivität Tag × Stunde', 'Activity day × hour'], 'stt.top': ['Top 10', 'Top 10'], 'stt.div': ['Artenvielfalt über die Tage', 'Species richness by day'],
  'stt.effort': ['Erkennungen pro Aufnahmestunde', 'Detections per recording hour'], 'stt.effortS': ['Aufwand: Aufnahmestunden aller Mikrofone', 'Effort: recording hours of all microphones'], 'stt.cov': ['Abdeckung der Aufnahme', 'Recording coverage'],
  'stt.low': ['wenig', 'low'], 'stt.high': ['viel', 'high'], 'stt.pattern': ['Muster der letzten 7 Tage', 'Pattern of the last 7 days'], 'stt.qual': ['Qualität', 'Quality'],
  'ch.title': ['Erste Erkennung je Art relativ zum Sonnenaufgang', 'First detection per species relative to sunrise'], 'ch.before': ['{n} Min. vorher', '{n} min before'], 'ch.after': ['{n} Min. nachher', '{n} min after'],
  'ch.median': ['Median über {n} Tage, Stundenauflösung', 'Median over {n} days, hourly resolution'], 'ch.today': ['Heute, minutengenau', 'Today, to the minute'],
  'zug.arrival': ['Erstnachweis an der Station', 'First record at the station'], 'zug.migrant': ['Zugvogel', 'Migrant'], 'zug.resident': ['Standvogel', 'Resident'], 'zug.newPerWeek': ['Neue Arten je Woche', 'New species per week'],
  'zug.song': ['Gesangsaktivität je Tag', 'Song activity per day'],
  'us.freq': ['Rufmitte je Art (kHz)', 'Peak frequency by species (kHz)'], 'us.dur': ['Rufdauer', 'Call duration'], 'us.types': ['Ruftypen', 'Call types'], 'us.search': ['Suchrufe', 'Search calls'],
  'us.buzz': ['Jagdsequenzen', 'Feeding buzzes'], 'us.social': ['Sozialrufe', 'Social calls'], 'us.example': ['Beispieldaten', 'Sample data'], 'us.emptyT': ['Kein Ultraschall-Mikrofon aktiv', 'No ultrasonic microphone active'],
  'us.emptyB': ['Garten Nord einschalten', 'Turn on Garten Nord'], 'us.band': ['Rufband', 'Call band'], 'us.peak': ['Rufmitte', 'Peak'],
  'na.title': ['Aktivität relativ zum Sonnenuntergang', 'Activity relative to sunset'], 'na.axis': ['Stunden nach Sonnenuntergang', 'Hours after sunset'], 'na.sum': ['Alle Fledermäuse', 'All bats'],
  'tl.rec': ['Aufnahme', 'Recording'], 'tl.bird': ['Vogel-Dichte', 'Bird density'], 'tl.bat': ['Fledermaus-Dichte', 'Bat density'], 'tl.temp': ['Temperatur', 'Temperature'], 'tl.warn': ['Warnungen', 'Warnings'],
  'tl.window': ['Fenster', 'Window'], 'tl.dock': ['Erkennungen im Fenster', 'Detections in window'], 'tl.hint': ['Ziehen verschiebt das Fenster, die Kanten ändern die Breite. Pfeiltasten verschieben, Plus und Minus zoomen.', 'Drag to move the window, drag its edges to resize. Arrow keys move, plus and minus zoom.'],
  'tl.nodet': ['Keine Einzelerkennungen in diesem Fenster.', 'No individual detections in this window.'], 'tl.hour': ['{h} Uhr', '{h}:00'], 'tl.whole': ['Ganzer Zeitraum', 'Whole range'],
  'tl.1h': ['1 Std.', '1 h'], 'tl.6h': ['6 Std.', '6 h'], 'tl.gap': ['Lücke', 'Gap'], 'tl.spec': ['Klangbild', 'Sound image'], 'tl.tap': ['Stunde antippen für Details', 'Tap an hour for details'], 'tl.counts': ['Zusammengefasst je Art', 'Summarised by species'],
  'lv.choose': ['Mikrofon wählen', 'Choose microphone'], 'lv.volume': ['Lautstärke', 'Volume'], 'lv.link': ['Stream-Link', 'Stream link'], 'lv.audible': ['Hörschall', 'Audible'], 'lv.ultra': ['Ultraschall', 'Ultrasound'],
  'lv.listen': ['Live hören', 'Listen live'], 'lv.stop': ['Hören beenden', 'Stop listening'], 'lv.listening': ['Live · {m}', 'Live · {m}'], 'lv.off': ['Dieses Mikrofon ist ausgeschaltet.', 'This microphone is off.'],
  'lv.recent': ['Zuletzt an diesem Mikrofon', 'Recently at this microphone'], 'lv.teHint': ['Ultraschall wird zehnmal langsamer und damit tiefer abgespielt, damit er hörbar wird.', 'Ultrasound is played ten times slower, and therefore lower, so that it becomes audible.'],
  'um.now': ['Wetter jetzt', 'Weather now'], 'um.hist': ['Verlauf', 'History'], 'um.corr': ['Korrelation mit Erkennungen', 'Correlation with detections'], 'um.sensors': ['Zusatzsensoren', 'Additional sensors'],
  'um.case': ['Gehäusetemperatur', 'Enclosure temperature'], 'um.ssd': ['Speicher (SSD)', 'Storage (SSD)'], 'um.battery': ['Akku', 'Battery'], 'um.solar': ['Solar', 'Solar'], 'um.nosensor': ['kein Sensor angeschlossen', 'no sensor connected'],
  'um.soundscape': ['Klanglandschaft', 'Soundscape'], 'um.soon': ['Kommt mit dem Modul „Klanglandschaft“', 'Coming with the “Soundscape” module'], 'um.feels': ['gefühlt', 'feels like'], 'um.hum': ['Feuchte', 'Humidity'],
  'um.wind': ['Wind', 'Wind'], 'um.press': ['Luftdruck', 'Pressure'], 'um.rain': ['Regen', 'Rain'], 'um.cloud': ['Bewölkung', 'Cloud cover'], 'um.uv': ['UV-Index', 'UV index'], 'um.source': ['Quelle', 'Source'],
  'um.updated': ['aktualisiert {ago}', 'updated {ago}'], 'um.r': ['Korrelation r = {r}', 'Correlation r = {r}'], 'um.tempdet': ['Tagesmitteltemperatur gegen Erkennungen je Tag, letzte 30 Tage', 'Daily mean temperature against detections per day, last 30 days'],
  'um.forecast': ['Vorhersage', 'Forecast'], 'um.cpu': ['Prozessor', 'Processor'],
  'wx.cloudy_light': ['Locker bewölkt', 'Partly cloudy'],
  'mic.level': ['Pegel', 'Level'], 'mic.gain': ['Verstärkung', 'Gain'], 'mic.profile': ['Profil', 'Profile'], 'mic.rec': ['Aufnahme', 'Recording'], 'mic.restarts': ['Watchdog-Neustarts', 'Watchdog restarts'],
  'mic.restartsV': ['{a} von {b} heute', '{a} of {b} today'], 'mic.place': ['Platzierung', 'Placement'], 'mic.height': ['Höhe in m', 'Height in m'], 'mic.dir': ['Ausrichtung', 'Orientation'], 'mic.rate': ['Abtastrate', 'Sample rate'],
  'mic.segs': ['Segmente heute', 'Segments today'], 'mic.new': ['Neu erkanntes Gerät', 'Newly detected device'], 'mic.suggest': ['Profilvorschlag: {p}', 'Suggested profile: {p}'], 'mic.map': ['Lageplan', 'Site plan'],
  'mic.lastseg': ['letztes Segment vor {n} s', 'last segment {n} s ago'], 'mic.generic_low': ['Generisches Profil. Der Pegel ist niedrig, die Verstärkung sollte geprüft werden.', 'Generic profile. The level is low; check the gain.'],
  'mic.added': ['{m} wird eingerichtet', 'Setting up {m}'], 'mic.offT': ['{m} ausgeschaltet', '{m} turned off'], 'mic.onT': ['{m} eingeschaltet', '{m} turned on'], 'mic.saved': ['Platzierung gespeichert', 'Placement saved'],
  'mic.us': ['Ultraschall', 'Ultrasound'], 'mic.detected': ['erkannt {t}', 'detected {t}'],
  'sto.used': ['Belegung', 'Usage'], 'sto.forecast': ['Prognose', 'Forecast'], 'sto.cleanupIn': ['Bereinigung beginnt bei {at} %, in ca. {h} Std.', 'Clean-up starts at {at} %, in about {h} h'],
  'sto.rawDays': ['Rohaufnahmen reichen für {d} Tage', 'Raw recordings last {d} days'], 'sto.perDay': ['{gb} GB pro Tag', '{gb} GB per day'], 'sto.rules': ['Aufbewahrungsregeln', 'Retention rules'],
  'sto.log': ['Bereinigungsprotokoll', 'Clean-up log'], 'sto.edit': ['In den Einstellungen ändern', 'Change in settings'], 'sto.raw': ['Rohaufnahmen', 'Raw recordings'], 'sto.proc': ['Standardformat (48 kHz)', 'Standard format (48 kHz)'],
  'sto.clips': ['Clips', 'Clips'], 'sto.db': ['Datenbank', 'Database'], 'sto.sys': ['System', 'System'], 'sto.nolog': ['Keine Bereinigung im Zeitraum.', 'No clean-up in this range.'], 'sto.days': ['{n} Tage', '{n} days'],
  'sto.thr': ['Schwellen {a} / {b} / {c} %', 'Thresholds {a} / {b} / {c} %'], 'sto.files': ['Dateien', 'Files'], 'sto.reason': ['Grund', 'Reason'], 'sto.level': ['Stufe', 'Level'],
  'sy.queue': ['Warteschlange', 'Queue'], 'sy.history': ['Verlauf', 'History'], 'sy.class': ['Verbindungsklasse', 'Connection class'], 'sy.classV': ['Heimnetz · unbegrenzt', 'Home network · unmetered'],
  'sy.classD': ['Lädt nur in unbegrenzten Netzen, im Zeitfenster {a} bis {b} Uhr.', 'Uploads on unmetered networks only, between {a}:00 and {b}:00.'], 'sy.last': ['Letzter Erfolg', 'Last success'],
  'sy.rate': ['Erfolgsquote', 'Success rate'], 'sy.target': ['Ziel', 'Target'], 'sy.thr': ['Durchsatz', 'Throughput'], 'sy.inrange': ['Hochgeladen im Zeitraum', 'Uploaded in range'], 'sy.file': ['Datei', 'File'], 'sy.size': ['Größe', 'Size'],
  'dg.services': ['Dienste', 'Services'], 'dg.events': ['Ereignisse', 'Events'], 'dg.logs': ['Logs', 'Logs'], 'dg.system': ['System', 'System'], 'dg.cpu': ['CPU', 'CPU'], 'dg.temp': ['Temperatur', 'Temperature'],
  'dg.ram': ['Arbeitsspeicher', 'Memory'], 'dg.uptime': ['Laufzeit', 'Uptime'], 'dg.ntp': ['Zeit', 'Time'], 'dg.power': ['Stromversorgung', 'Power'], 'dg.pause': ['Pause', 'Pause'], 'dg.resume': ['Weiter', 'Resume'],
  'dg.alllv': ['Alle Stufen', 'All levels'], 'dg.allsvc': ['Alle Dienste', 'All services'], 'dg.state': ['Zustand', 'State'], 'dg.tier': ['Stufe', 'Tier'], 'dg.restarts': ['Neustarts', 'Restarts'],
  'dg.svc': ['Dienst', 'Service'], 'dg.noev': ['Keine Ereignisse im Zeitraum.', 'No events in this range.'], 'dg.lines': ['{a} von {b} Zeilen', '{a} of {b} lines'], 'dg.restarted': ['{s} wird neu gestartet', 'Restarting {s}'],
  'set.tpl': ['Vorlage', 'Template'], 'set.dev': ['weicht von der Vorlage ab', 'differs from the template'], 'set.moreSet': ['Weitere Einstellungen', 'More settings'],
  'set.changes': ['{n} ungespeicherte Änderung|{n} ungespeicherte Änderungen', '{n} unsaved change|{n} unsaved changes'], 'set.saved': ['Gespeichert', 'Saved'], 'set.modOff': ['{m} ausgeschaltet', '{m} turned off'],
  'set.modOn': ['{m} eingeschaltet', '{m} turned on'], 'set.tplApplied': ['Vorlage „{t}“ übernommen, noch nicht gespeichert', 'Template “{t}” applied, not saved yet'], 'set.sections': ['Abschnitte', 'Sections'],
  'sec.station': ['Station', 'Station'], 'sec.module': ['Module', 'Modules'], 'sec.erkennung': ['Erkennung', 'Detection'], 'sec.speicher': ['Speicher', 'Storage'], 'sec.sync': ['Sync', 'Sync'],
  'sec.netzwerk': ['Netzwerk', 'Network'], 'sec.benachrichtigungen': ['Benachrichtigungen', 'Notifications'], 'sec.konto': ['Konto', 'Account'], 'sec.sprache': ['Sprache', 'Language'], 'sec.system': ['System', 'System'],
  'tpl.garten': ['Garten', 'Garden'], 'tpl.fledermaus': ['Fledermaus-Nacht', 'Bat night'], 'tpl.feld': ['Feldeinsatz', 'Field deployment'], 'tpl.sparen': ['Datensparen', 'Data saver'],
  'tpl.garten.d': ['Vögel und Fledermäuse, Sync nachts', 'Birds and bats, sync at night'], 'tpl.fledermaus.d': ['Empfindlicher in der Nacht', 'More sensitive at night'],
  'tpl.feld.d': ['Ohne Internet, eigener Hotspot', 'No internet, own hotspot'], 'tpl.sparen.d': ['Weniger Speicher und Upload', 'Less storage and upload'],
  'risk.safe': ['sicher', 'safe'], 'risk.restart': ['startet {c} neu', 'restarts {c}'], 'risk.stop': ['stoppt Aufnahme', 'stops recording'], 'risk.delete': ['löscht Daten', 'deletes data'],
  'rk.t.restart': ['Komponente neu starten?', 'Restart component?'], 'rk.t.stop': ['Aufnahme kurz stoppen?', 'Stop recording briefly?'], 'rk.t.delete': ['Daten löschen?', 'Delete data?'],
  'rk.x.restart': ['Diese Änderung startet {c} neu. Laufende Analysen werden danach fortgesetzt.', 'This change restarts {c}. Running analyses resume afterwards.'],
  'rk.x.stop': ['Die Aufnahme von {c} pausiert für etwa 30 Sekunden. In dieser Zeit entsteht eine Lücke.', 'Recording of {c} pauses for about 30 seconds and leaves a gap.'],
  'rk.x.delete': ['Das kann nicht rückgängig gemacht werden: {c}. Tippe {w} ein, um fortzufahren.', 'This cannot be undone: {c}. Type {w} to continue.'], 'rk.word': ['LÖSCHEN', 'DELETE'],
  'rk.type': ['Zur Bestätigung eintippen', 'Type to confirm'], 'rk.g.restart': ['Neu starten', 'Restart'], 'rk.g.stop': ['Aufnahme stoppen', 'Stop recording'], 'rk.g.delete': ['Endgültig löschen', 'Delete permanently'],
  'eff.future': ['gilt für ab jetzt analysierte Aufnahmen', 'applies to recordings analysed from now on'], 'eff.now': ['wirkt sofort', 'takes effect immediately'], 'eff.cleanup': ['gilt ab der nächsten Bereinigung', 'applies from the next clean-up'],
  'eff.upload': ['gilt ab dem nächsten Upload', 'applies from the next upload'], 'eff.reconnect': ['Verbindung wird neu aufgebaut', 'reconnects the network'], 'eff.segment': ['gilt ab dem nächsten Segment', 'applies from the next segment'],
  'eff.display': ['nur Anzeige', 'display only'], 'eff.login': ['gilt ab der nächsten Anmeldung', 'applies from the next sign-in'], 'eff.notify': ['gilt für neue Meldungen', 'applies to new notifications'],
  'ws.title': ['Ersteinrichtung', 'First-time setup'], 'ws.view': ['Ansichtsmodus: nichts wird gespeichert.', 'View mode: nothing is saved.'], 'ws.s1': ['Passwort', 'Password'], 'ws.s2': ['Standort', 'Location'], 'ws.s3': ['Mikrofon', 'Microphone'],
  'ws.step': ['Schritt {a} von {b}', 'Step {a} of {b}'], 'ws.pw': ['Neues Passwort', 'New password'], 'ws.pw2': ['Passwort wiederholen', 'Repeat password'], 'ws.lat': ['Breite', 'Latitude'], 'ws.lon': ['Länge', 'Longitude'],
  'ws.tz': ['Zeitzone', 'Time zone'], 'ws.finish': ['Einrichtung abschließen', 'Finish setup'], 'ws.done': ['Einrichtung angesehen. Im echten Ablauf startet jetzt die Aufnahme.', 'Setup viewed. In the real flow, recording starts now.'],
  'ws.mapHint': ['Klick in den Lageplan setzt den Standort', 'Click the site plan to set the location'], 'ws.found': ['Gefundene Mikrofone', 'Microphones found'],
  'li.title': ['Anmelden', 'Sign in'], 'li.pw': ['Passwort', 'Password'], 'li.err': ['Bitte das Passwort eingeben.', 'Please enter the password.'], 'li.local': ['Lokal auf {h}', 'Local on {h}'],
  'ex.title': ['Export', 'Export'], 'ex.csv': ['CSV-Tabelle der Erkennungen', 'CSV table of detections'], 'ex.clips': ['Audio-Clips als ZIP', 'Audio clips as ZIP'], 'ex.scope': ['Umfang', 'Scope'],
  'ex.cols': ['Spalten', 'Columns'], 'ex.go': ['Export vorbereiten', 'Prepare export'], 'ex.busy': ['Wird vorbereitet …', 'Preparing …'], 'ex.done': ['Fertig. Der Prototyp erzeugt keine Datei.', 'Done. The prototype does not create a file.'],
  'ex.fmt': ['Format', 'Format'], 'ex.count': ['{n} Erkennungen im aktuellen Filter', '{n} detections in the current filter'],
  'in.version': ['Version', 'Version'], 'in.hw': ['Hardware', 'Hardware'], 'in.host': ['Adressen', 'Addresses'], 'in.credits': ['Bildnachweis', 'Image credits'], 'in.licenses': ['Lizenzen', 'Licences'],
  'in.mock': ['Klick-Prototyp mit Beispieldaten. Die Zeit läuft ab Samstag, 13. Juni 2026, 06:12 Uhr.', 'Click prototype with sample data. Time runs from Saturday 13 June 2026, 06:12.'],
  'lang.de': ['Deutsch', 'Deutsch'], 'lang.en': ['English', 'English'], 'g.today': ['heute', 'today'], 'g.yesterday': ['gestern', 'yesterday'], 'g.oclock': [' Uhr', ''], 'g.min': ['Min.', 'min'],
  'g.std': ['Std.', 'h'], 'g.of': ['von', 'of'], 'g.station': ['Station', 'Station'], 'g.status': ['Status', 'Status'], 'g.on': ['An', 'On'], 'g.off': ['Aus', 'Off'], 'g.yes': ['Ja', 'Yes'], 'g.no': ['Nein', 'No'],
  'g.newdet': ['Neue Erkennungen', 'New detections'], 'g.newdetN': ['{n} neue Erkennung|{n} neue Erkennungen', '{n} new detection|{n} new detections'],
  'g.credit': ['Fotos: Kyell Jensen Baumpflege; Polarlicht: Jonatan Pie (Unsplash)', 'Photos: Kyell Jensen Baumpflege; aurora: Jonatan Pie (Unsplash)'],
  'g.empty': ['Keine Daten', 'No data'], 'g.min_s': ['{n} Min.', '{n} min'], 'g.stdN': ['{n} Std.', '{n} h'], 'g.unsynced': ['Uhr unsicher', 'clock uncertain'], 'g.median': ['Median', 'Median'],
};
function t(k, p) { const e = CAT[k]; let s = e ? e[L === 'de' ? 0 : 1] : k; if (p) s = s.replace(/\{(\w+)\}/g, (m, x) => (p[x] != null ? p[x] : m)); return s; }
function tn(k, n, p) { const parts = t(k, Object.assign({ n: F.n(n) }, p)).split('|'); return n === 1 ? parts[0] : parts[1] || parts[0]; }
const tx = (a) => (Array.isArray(a) ? a[L === 'de' ? 0 : 1] : a);
function deo(text) { return L === 'de' ? esc(text) : '<span lang="de">' + esc(text) + '</span><span class="deonly">only available in German</span>'; }
const spName = (s) => (s ? s[L] || s.de : '');

/* ---------- 3. formatting (Intl, station time zone) ---------- */
const FC = {};
const loc = () => (L === 'de' ? 'de-DE' : 'en-GB');
function dtf(key, o) { const k = L + key; return FC[k] || (FC[k] = new Intl.DateTimeFormat(loc(), Object.assign({ timeZone: TZ }, o))); }
const PF = new Intl.DateTimeFormat('en-GB', { timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
function parts(ms) { const o = {}; PF.formatToParts(ms).forEach((p) => { o[p.type] = p.value; }); return { y: +o.year, m: +o.month, d: +o.day, h: +o.hour % 24, mi: +o.minute }; }
function dayStart(ms) { const p = parts(ms), off = Date.UTC(p.y, p.m - 1, p.d, p.h, p.mi) - Math.floor(ms / 60000) * 60000; return Date.UTC(p.y, p.m - 1, p.d) - off; }
const hourF = (ms) => { const p = parts(ms); return p.h + p.mi / 60; };
const F = {
  time: (ms) => (L === 'de' ? S.fmt.time(ms) : dtf('t', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(ms)),
  timeS: (ms) => (L === 'de' ? S.fmt.timeS(ms) : dtf('ts', { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' }).format(ms)),
  day: (ms) => (L === 'de' ? S.fmt.day(ms) : dtf('d', { weekday: 'short', day: '2-digit', month: '2-digit' }).format(ms)),
  wd: (ms) => dtf('wd', { weekday: 'short' }).format(ms),
  date: (ms) => dtf('D', { day: 'numeric', month: 'short', year: 'numeric' }).format(ms),
  dm: (ms) => dtf('dm', { day: 'numeric', month: 'short' }).format(ms),
  dayLong: (ms) => (L === 'de' ? S.fmt.dayLong(ms) : dtf('DL', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' }).format(ms)),
  n: (v, d) => new Intl.NumberFormat(loc(), { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 }).format(v),
  pct: (v, d) => new Intl.NumberFormat(loc(), { style: 'percent', minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 }).format(v),
  ago(ms) { const s = Math.max(0, Math.round((S.now() - ms) / 1000)); if (s < 60) return t('ago.s', { n: s }); if (s < 3600) return t('ago.m', { n: Math.round(s / 60) }); if (s < 86400) return t('ago.h', { n: Math.round(s / 3600) }); return t('ago.d', { n: Math.round(s / 86400) }); },
  dt(ms) { const d0 = dayStart(S.now()), d = dayStart(ms); return (d === d0 ? '' : d === d0 - D ? t('g.yesterday') + ' ' : F.day(ms) + ' ') + F.time(ms); },
  dur(ms) { const m = Math.round(ms / 60e3); return m < 90 ? t('g.min_s', { n: m }) : t('g.stdN', { n: F.n(m / 60, m % 60 ? 1 : 0) }); },
  rel(min) { const a = Math.abs(Math.round(min)), h = Math.floor(a / 60), m = a % 60; return h ? (L === 'de' ? h + ' Std. ' + m + ' Min.' : h + ' h ' + m + ' min') : t('g.min_s', { n: m }); },
};

/* ---------- 4. data model on top of SILVA ---------- */
const DAY6 = dayStart(S.T0), DATA0 = DAY6 - 6 * D, SEASON0 = Date.parse('2026-03-01T00:00:00+01:00');
const dIdx = (ms) => 6 - Math.round((DAY6 - dayStart(ms)) / D);
const MODEL = { bird: 'BirdNET 2.4 · GLOBAL 6K', bat: 'BatDetect2 1.1 · 2023-09' };
const QVER = new Set(['turdus-merula', 'parus-major', 'erithacus-rubecula', 'pipistrellus-pipistrellus']);
const QKAL = new Set(['fringilla-coelebs', 'cyanistes-caeruleus', 'phylloscopus-collybita', 'sylvia-atricapilla', 'pipistrellus-pygmaeus', 'troglodytes-troglodytes']);
const spQ = (id) => (QVER.has(id) ? 'ver' : QKAL.has(id) ? 'kal' : 'roh');
const MIGRANT = new Set(['phylloscopus-collybita', 'sylvia-atricapilla', 'phoenicurus-phoenicurus', 'turdus-philomelos', 'fringilla-coelebs']);
const FAM_EN = { Drosseln: 'Thrushes', Meisen: 'Tits', Fliegenschnäpper: 'Old World flycatchers', Finken: 'Finches', Laubsänger: 'Leaf warblers', Grasmücken: 'Sylviid warblers', Zaunkönige: 'Wrens', Tauben: 'Pigeons', Braunellen: 'Accentors', Krähenvögel: 'Crows', Spechte: 'Woodpeckers', Eulen: 'Owls', Glattnasen: 'Vesper bats' };
const fam = (s) => (L === 'de' ? s.family : FAM_EN[s.family] || s.family);
const byId = (id) => S.byId[id];
const micOf = (id) => MICS.find((m) => m.id === id) || S.micById[id];
const MICS = S.mics.slice();
MICS.forEach((m, i) => { m.height = [3.5, 1.8, 2.4][i]; m.dir = ['N', 'SW', 'O'][i]; });
const OFFAT = {};
const GAPS = { 'mic-terrasse': [[S.T0 - 9.4 * H, S.T0 - 9.4 * H + 38e3]] };
const UPDATE_GAP = [Date.parse('2026-06-10T03:12:00+02:00'), Date.parse('2026-06-10T03:16:00+02:00')];
const LIVE = [];
const ALLD = () => LIVE.concat(S.detections);
const UNSYNC = new Set(S.detections.filter((d, i) => i % 50 === 0).map((d) => d.id));
const REV = {}; S.detections.forEach((d) => { if (d.reviewed) REV[d.id] = d.reviewed; });
const detNo = (d) => d.id.replace(/^det_(live_)?/, '');
const detById = (id) => LIVE.find((d) => d.id === id) || S.detections.find((d) => d.id === id);
const detByNo = (n) => detById('det_' + n) || detById('det_live_' + n);
const detQ = (d) => (REV[d.id] === 'ok' ? 'ver' : QKAL.has(d.species) || QVER.has(d.species) ? 'kal' : 'roh');
const revOf = (d) => { const r = REV[d.id]; return !r ? 'none' : typeof r === 'object' ? 'other' : r; };

/* ranges: what follows the range, what shows "now" */
const RANGES = ['heute', '24h', '7t', '30t', 'saison', 'eigen'];
function RB(key) {
  key = key || ST.range; const now = S.now(), d0 = dayStart(now);
  if (key === 'heute') return { k: key, t0: d0, t1: now, end: d0 + D, short: true };
  if (key === '24h') return { k: key, t0: now - D, t1: now, end: now, short: true };
  if (key === '7t') return { k: key, t0: d0 - 6 * D, t1: now, end: now };
  if (key === '30t') return { k: key, t0: d0 - 29 * D, t1: now, end: now, ex: true };
  if (key === 'saison') return { k: key, t0: SEASON0, t1: now, end: now, ex: true };
  const f = Date.parse(ST.custom.from + 'T00:00:00+02:00'), to = Math.min(now, Date.parse(ST.custom.to + 'T00:00:00+02:00') + D);
  return { k: key, t0: f, t1: to, end: to, ex: f < DATA0 - H, short: to - f <= D };
}
const rLabel = (k) => { k = k || ST.range; if (k === 'eigen') { const b = RB('eigen'); return F.dm(b.t0) + ' – ' + F.dm(b.t1 - 1); } return t('r.' + k); };
let CELLC = null;
function cellsIn(b) {
  const key = b.k + Math.floor(b.t1 / 60e3) + b.t0; if (CELLC && CELLC.key === key) return CELLC.c;
  const c = []; for (let d = 0; d < 7; d++) for (let h = 0; h < 24; h++) { const t0 = DATA0 + d * D + h * H; if (t0 + H > b.t0 && t0 <= b.t1 && t0 <= S.now()) c.push([d, h]); }
  CELLC = { key, c }; return c;
}
function spStat(s, b) {
  b = b || RB(); const cells = cellsIn(b); let n = 0; const days = new Set(), hrs = new Set(), allDays = new Set();
  cells.forEach(([d, h]) => { allDays.add(d); const v = s.hourly[d][h]; if (v) { n += v; days.add(d); hrs.add(d * 24 + h); } });
  LIVE.forEach((x) => { if (x.species === s.id && x.t >= b.t0 && x.t <= b.t1) { n++; days.add(6); } });
  const r = { n, days: days.size, daysTot: Math.max(1, allDays.size), hours: hrs.size, hoursTot: Math.max(1, cells.length), ex: !!b.ex };
  if (b.ex) { const span = (b.t1 - b.t0) / D, f = span / 7; r.n = Math.round(n * f); r.daysTot = Math.ceil(span); r.days = Math.min(r.daysTot, Math.round(r.days * f)); }
  return r;
}
const den = (st, b) => ((b || RB()).short ? t('den.hours', { a: F.n(st.hours), b: F.n(st.hoursTot) }) : t('den.days', { a: F.n(st.days), b: F.n(st.daysTot) }));
const pool = (g) => (g === 'bird' ? S.birds : g === 'bat' ? S.bats : S.species).filter((s) => (s.kind === 'bird' ? modOn('birdnet') : modOn('batdetect')));
function grpStat(g, b) { b = b || RB(); const st = pool(g).map((s) => ({ s, r: spStat(s, b) })); const act = st.filter((x) => x.r.n > 0); return { n: sum(st.map((x) => x.r.n)), k: act.length, of: st.length, list: st.sort((a, c) => c.r.n - a.r.n), ex: !!b.ex }; }
function detsIn(b, f) {
  f = f || {}; const g = f.g || 'all';
  return ALLD().filter((d) => d.t >= b.t0 && d.t <= b.t1 && (g === 'all' || d.kind === g) && (d.kind === 'bird' ? modOn('birdnet') : modOn('batdetect')) &&
    (!f.sp || d.species === f.sp) && (!f.mic || d.mic === f.mic) && (f.min == null || d.conf >= f.min) && (!f.q || detQ(d) === f.q) && (!f.rv || revOf(d) === f.rv));
}
function tempAt(t) { const hh = hourF(t), di = Math.floor((S.now() - t) / D); const dd = S.weather.daily30[clamp(29 - di, 0, 29)]; return 16.4 + (dd.temp - 19.2) * 0.4 + 6.2 * Math.sin(((hh - 9) / 24) * 2 * Math.PI); }
const micRecording = (m) => m.enabled && m.status !== 'off';
const recCount = () => MICS.filter(micRecording).length;
function phaseNow() {
  const now = S.now(), h = hourF(now), sr = S.station.sunriseH, ss = S.station.sunsetH;
  const dSR = (h - sr) * 60, dSS = (h - ss) * 60; let p;
  if (h < 12) p = dSR < -90 ? 0.04 : dSR < 0 ? 0.04 + 0.62 * ((dSR + 90) / 90) : Math.min(0.99, 0.66 + 0.33 * (dSR / 120)); else p = dSS > 90 ? 0.04 : dSS > 0 ? 0.66 - 0.62 * (dSS / 90) : Math.min(0.99, 0.66 + 0.33 * (-dSS / 120));
  const label = h < 12 ? (dSR >= 0 ? t('ph.afterSR', { d: F.rel(dSR) }) : t('ph.beforeSR', { d: F.rel(dSR) })) : dSS >= 0 ? t('ph.afterSS', { d: F.rel(dSS) }) : t('ph.beforeSS', { d: F.rel(dSS) });
  return { p, label };
}

/* warnings and notifications as codes plus parameters */
const WARN = [
  { id: 'w-storage', code: 'al.storage_high', level: 'warn', t: S.alerts[0].t, p: () => ({ pct: Math.round((S.storage.usedGB / S.storage.totalGB) * 100), at: CFG.storage.warn, h: 13 }), where: '#station-speicher' },
  { id: 'w-new', code: 'al.new_species', level: 'info', t: S.alerts[1].t, p: () => ({ sp: spName(byId('phoenicurus-phoenicurus')), conf: F.pct(0.91) }), where: '#art-phoenicurus-phoenicurus' },
  { id: 'w-level', code: 'al.level_low', level: 'warn', t: S.alerts[2].t, p: () => ({ mic: 'Nistkasten', db: F.n(-52), gain: 0 }), where: '#station-mikrofone' },
  { id: 'w-pending', code: 'al.pending', level: 'info', t: S.now() - 2 * 60e3, p: () => ({ model: S.pendingDevices[0].model }), where: '#station-mikrofone' },
];
const warnText = (w) => t(w.code, w.p());
const NOTES = WARN.map((w) => ({ id: w.id, kind: 'warn', w, t: w.t, read: false }));

/* ---------- 5. state ---------- */
const ST = {
  route: { v: 'uebersicht' }, range: '7t', custom: { from: '2026-06-10', to: '2026-06-12' }, group: 'all', tab: 'ueberblick', sel: null,
  theme: store.get('theme', 'system'), lang: store.get('lang', 'de'),
  det: { sp: '', mic: '', min: 0.65, q: '', rv: '', shown: 60 }, arten: { q: '', sort: 'count' }, port: { rel: false }, ctx: true,
  live: { mic: 'mic-nord', band: 'audible', vol: 0.7 }, stSub: 'mikrofone', logs: { svc: '', lv: '', paused: false }, tl: { w0: 0, w1: 0, day: 6, key: '' },
  notesF: 'all', wiz: 1, ex: { fmt: 'csv', busy: 0 }, setSec: 'station', pending: true, newSince: 0,
};
if (!['system', 'light', 'dark'].includes(ST.theme)) ST.theme = 'system';
if (!['de', 'en'].includes(ST.lang)) ST.lang = 'de';
L = ST.lang;

/* settings: saved values, draft and templates (schema below in the settings view) */
const SAVED = {
  meta: { template: 'garten' },
  station: { name: S.station.name, lat: S.station.lat, lon: S.station.lon, timezone: TZ, elevation: 12, segment: 10 },
  modules: { birdnet: true, batdetect: true, weather: true, live: true },
  detect: { birdConf: 0.65, birdSens: 1.0, birdOverlap: 0.0, speciesList: 'location', batConf: 0.5, batFrom: '21:00', batTo: '05:00', clipPad: 3, minDur: 0 },
  storage: { warn: 70, crit: 80, emerg: 90, keepClipsDays: 365, deleteAfterUpload: true, minFreeGB: 80 },
  sync: { enabled: true, type: 'webdav', url: S.sync.target.url, path: S.sync.target.path, from: 21, to: 7, bandwidth: '1', format: 'flac', metered: 'pause' },
  network: { hotspot: false, ssid: 'Silvasonic-7F3A', channel: 6, tailscale: true, tsHttps: true },
  notify: { newSpecies: true, storage: true, micLost: true, syncFail: true, toasts: true, push: false, quietFrom: '22:00', quietTo: '06:00' },
  account: { timeout: 30 },
  language: { ui: 'de', names: 'ui', units: 'metric' },
  system: { updates: 'notify', ntp: 'pool.ntp.org', logLevel: 'info' },
};
let CFG = clone(SAVED);
const modOn = (m) => !!SAVED.modules[m];
const TPL = {
  garten: { 'detect.birdConf': 0.65, 'detect.birdSens': 1.0, 'detect.batConf': 0.5, 'detect.batFrom': '21:00', 'detect.batTo': '05:00', 'storage.keepClipsDays': 365, 'storage.deleteAfterUpload': true, 'sync.enabled': true, 'sync.from': 21, 'sync.to': 7, 'sync.bandwidth': '1', 'network.hotspot': false, 'notify.toasts': true },
  fledermaus: { 'detect.birdConf': 0.7, 'detect.birdSens': 1.0, 'detect.batConf': 0.4, 'detect.batFrom': '20:30', 'detect.batTo': '06:00', 'storage.keepClipsDays': 365, 'storage.deleteAfterUpload': true, 'sync.enabled': true, 'sync.from': 8, 'sync.to': 18, 'sync.bandwidth': '1', 'network.hotspot': false, 'notify.toasts': true },
  feld: { 'detect.birdConf': 0.65, 'detect.birdSens': 1.0, 'detect.batConf': 0.5, 'detect.batFrom': '21:00', 'detect.batTo': '05:00', 'storage.keepClipsDays': 365, 'storage.deleteAfterUpload': false, 'sync.enabled': false, 'sync.from': 21, 'sync.to': 7, 'sync.bandwidth': '1', 'network.hotspot': true, 'notify.toasts': false },
  sparen: { 'detect.birdConf': 0.75, 'detect.birdSens': 0.9, 'detect.batConf': 0.6, 'detect.batFrom': '21:00', 'detect.batTo': '05:00', 'storage.keepClipsDays': 90, 'storage.deleteAfterUpload': true, 'sync.enabled': true, 'sync.from': 1, 'sync.to': 5, 'sync.bandwidth': '0.5', 'network.hotspot': false, 'notify.toasts': true },
};

/* ---------- 6. theme and spectrogram colour scale from tokens ---------- */
const mqDark = matchMedia('(prefers-color-scheme: dark)');
const isDark = () => ST.theme === 'dark' || (ST.theme === 'system' && mqDark.matches);
let CMAP = null;
function applyTheme() { const r = document.documentElement; if (ST.theme === 'system') r.removeAttribute('data-theme'); else r.setAttribute('data-theme', ST.theme); CMAP = null; }
function hex2rgb(h) { const m = /^#?([0-9a-f]{6})$/i.exec(h.trim()); if (!m) return null; const n = parseInt(m[1], 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; }
function cmap() {
  if (CMAP) return CMAP; const cs = getComputedStyle(document.documentElement), out = [];
  for (let i = 0; i < 6; i++) { const c = hex2rgb(cs.getPropertyValue('--spectro-' + i)); if (c && !(out.length && out[out.length - 1].join() === c.join())) out.push(c); }
  CMAP = out.length > 1 ? out : 'magma'; return CMAP;
}
const heroSrc = () => (isDark() ? window.SILVA_IMG.hero_dark : window.SILVA_IMG.hero_light);

/* ---------- 7. router: simple names only (letters, digits, hyphen) ---------- */
const VIEWS = {};
const GS = { alle: 'all', voegel: 'bird', fledermaeuse: 'bat' }, SG = { all: 'alle', bird: 'voegel', bat: 'fledermaeuse' };
const TABS_C = ['ueberblick', 'arten', 'erkennungen', 'statistik'], TABS_G = { all: [], bird: ['morgenchor', 'zug'], bat: ['ultraschall', 'nachtaktivitaet'] };
const tabsFor = (g) => TABS_C.concat(TABS_G[g] || []);
const tabLabel = (id) => t('tab.' + (id === 'nachtaktivitaet' ? 'nacht' : id));
const groupsAvail = () => ['all'].concat(modOn('birdnet') ? ['bird'] : [], modOn('batdetect') ? ['bat'] : []);
const SECS = ['station', 'module', 'erkennung', 'speicher', 'sync', 'netzwerk', 'benachrichtigungen', 'konto', 'sprache', 'system'];
const go = (h) => { if (location.hash === h) route(); else location.hash = h; };
const entHref = (g, tab) => '#entdecken-' + SG[g || ST.group] + '-' + (tab || ST.tab);
function parse(h) {
  h = (h || '').replace(/^#/, ''); if (!h || h === 'heute') return { v: 'uebersicht' };
  const p = h.split('-');
  if (p[0] === 'entdecken') return { v: 'entdecken', g: GS[p[1]], tab: p.slice(2).join('-') };
  if (p[0] === 'art') return { v: 'art', id: p.slice(1).join('-') };
  if (p[0] === 'erkennung') return { v: 'entdecken', tab: 'erkennungen', det: p[1] };
  if (p[0] === 'station') return { v: 'station', sub: ['mikrofone', 'speicher', 'diagnose'].includes(p[1]) ? p[1] : 'mikrofone' };
  if (p[0] === 'einstellungen') return { v: 'einstellungen', sec: p.slice(1).join('-') };
  return VIEWS[h] ? { v: h } : { v: 'uebersicht' };
}
function route() {
  const r = parse(location.hash);
  if (r.v === 'entdecken') {
    const av = groupsAvail();
    if (r.g && av.includes(r.g)) ST.group = r.g; else if (!av.includes(ST.group)) ST.group = 'all';
    if (r.det) { const d = detByNo(r.det); if (d) { ST.sel = { t: 'det', id: d.id }; if (ST.group !== 'all' && ST.group !== d.kind) ST.group = d.kind; if (d.t < RB().t0) ST.range = '24h'; } }
    const tabs = tabsFor(ST.group); ST.tab = tabs.includes(r.tab) ? r.tab : !r.tab && tabs.includes(ST.tab) ? ST.tab : 'ueberblick';
    if (!r.det && location.hash !== entHref()) history.replaceState(null, '', entHref());
  }
  if (r.v === 'art' && !byId(r.id)) { history.replaceState(null, '', entHref(null, 'arten')); return route(); }
  if (r.v === 'station') ST.stSub = r.sub;
  if (r.v === 'einstellungen' && SECS.includes(r.sec)) ST.setSec = r.sec;
  const changed = !ST.route || ST.route.v !== r.v || JSON.stringify(ST.route) !== JSON.stringify(r);
  ST.route = r; closePop();
  if (OV.o && OV.o.key !== 'sel') closeOv(true);
  render(); if (changed) { scrollTo(0, 0); const m = $('#main'); if (m && document.activeElement !== document.body) m.focus({ preventScroll: true }); }
}
function rangeApplies() { const v = ST.route.v; if (v === 'station') return ST.stSub !== 'mikrofone'; if (v === 'uebersicht') return WIDE; return ['entdecken', 'zeitleiste', 'umwelt', 'export'].includes(v); }

/* ---------- 8. shell: wide (top bar, sidebar, inspector) and compact (tab bar, sheets, mini player) ---------- */
let WIDE = null, BARE = null;
const isWide = () => innerWidth >= (matchMedia('(pointer: coarse)').matches ? 1024 : 768);
function render() {
  const v = VIEWS[ST.route.v], bare = !!v.bare, w = isWide();
  if (w !== WIDE || bare !== BARE) { const sw = WIDE !== null && w !== WIDE; WIDE = w; BARE = bare; frame(); if (sw) onShellSwitch(); }
  renderChrome(); renderMain(); renderInsp();
}
function frame() {
  const app = $('#app');
  app.className = BARE ? 'bare-v' : WIDE ? 'w' : 'c';
  app.innerHTML = BARE ? '<main id="main" tabindex="-1"></main>' : WIDE
    ? '<header id="top" class="glass"></header><nav id="side"></nav><main id="main" tabindex="-1"></main><aside id="insp"></aside>'
    : '<header id="chead" class="glass"></header><main id="main" tabindex="-1"></main><div id="mini" class="glass" hidden></div><nav id="tabs" class="glass"></nav>';
}
function onShellSwitch() {
  closePop(); const o = OV.o;
  if (o) { closeOv(true, true); if (o.key !== 'sel') setTimeout(() => openOv(o), 0); }
  if (!WIDE && ST.sel) setTimeout(openSel, 0);
}
function renderChrome() {
  if (BARE) return;
  if (WIDE) { renderTop(); renderSide(); } else { renderCHead(); renderTabs(); renderMini(); }
}
function unread() { return NOTES.filter((n) => !n.read).length; }
function pillsHtml() {
  const n = recCount(), tot = MICS.length, ok = n === tot && tot > 0;
  return '<a class="pill rec" href="#station-mikrofone" aria-label="' + esc(t('s.rec') + ' ' + n + '/' + tot) + '"><i class="' + (ok ? 'good' : 'warn') + '"></i><span class="pt">' + t('s.rec') + '</span><span class="mono">' + n + '/' + tot + '</span></a>' +
    '<a class="pill" href="#station-diagnose" aria-label="' + esc(t(S.system.clockSynced ? 's.clock' : 's.clockno')) + '">' + I('clock', 15) + '<span class="pt">' + t(S.system.clockSynced ? 's.clock' : 's.clockno') + '</span></a>' +
    '<a class="pill" href="#station-speicher" aria-label="' + esc(t('s.sync') + ' ' + S.sync.queueFiles) + '">' + I('cloud', 15) + '<span class="pt">' + t('s.sync') + '</span><span class="mono">' + S.sync.queueFiles + '</span></a>';
}
function rangeCtl() {
  const dis = !rangeApplies();
  return '<div class="rangew" aria-disabled="' + dis + '"' + (dis ? ' title="' + esc(t('r.na')) + '"' : '') + '><div class="seg sm" role="group" aria-label="' + t('r.label') + '">' +
    RANGES.map((k) => '<button type="button" data-act="range" data-r="' + k + '" aria-pressed="' + (ST.range === k) + '"' + (dis ? ' disabled' : '') + (k === 'eigen' ? ' aria-label="' + esc(t('r.eigen')) + '" aria-haspopup="dialog"' : '') + '>' + (k === 'eigen' ? I('calendar', 15) : t('r.' + k)) + '</button>').join('') +
    '</div><button type="button" class="rbtn" data-act="rangeMenu" aria-haspopup="menu"' + (dis ? ' disabled' : '') + '>' + I('calendar', 16) + '<span>' + esc(rLabel()) + '</span>' + I('chevron-down', 14) + '</button><span class="na">' + t('r.na') + '</span></div>';
}
function renderTop() {
  const u = unread();
  $('#top').innerHTML = '<a class="brand" href="#uebersicht"><span class="mark">' + I('live', 20) + '</span><span class="bt"><b>' + esc(SAVED.station.name) + '</b><span class="sub">Silvasonic Station</span></span></a>' +
    '<div class="pills">' + pillsHtml() + '</div><span class="tsp"></span>' +
    '<button type="button" class="searchbtn" data-act="palette" aria-keyshortcuts="Control+K" aria-label="' + esc(t('b.search')) + '">' + I('search', 18) + '<span>' + t('b.search') + '</span><kbd>' + (L === 'de' ? 'Strg' : 'Ctrl') + ' K</kbd></button>' +
    rangeCtl() +
    '<button type="button" class="ibtn" data-act="bell" aria-haspopup="dialog" aria-label="' + esc(t('no.title') + (u ? ', ' + u : '')) + '">' + I('bell', 20) + (u ? '<span class="dot">' + u + '</span>' : '') + '</button>' +
    '<button type="button" class="ibtn" data-act="lang" aria-label="' + esc(t('nav.sprache') + ': ' + (L === 'de' ? 'English' : 'Deutsch')) + '" title="' + esc(t('nav.sprache')) + '"><span class="mono" style="font-weight:600;font-size:13px">' + L.toUpperCase() + '</span></button>' +
    '<button type="button" class="ibtn" data-act="themeMenu" aria-haspopup="menu" aria-label="' + esc(t('nav.theme') + ': ' + t('th.' + ST.theme)) + '">' + I(isDark() ? 'moon' : 'sun', 20) + '</button>' +
    '<button type="button" class="ibtn" data-act="userMenu" aria-haspopup="menu" aria-label="' + esc(t('nav.usermenu')) + '">' + I('user', 20) + '</button>';
}
const NAVW = () => [['nav.obs', [['uebersicht', 'dashboard', '#uebersicht'], ['entdecken', 'eye', '#entdecken'], ['zeitleiste', 'activity', '#zeitleiste'], ['live', 'live', '#live'], ['umwelt', 'weather', '#umwelt']]],
  ['nav.ops', [['station', 'mic', '#station-' + ST.stSub], ['einstellungen', 'settings', '#einstellungen-' + ST.setSec]]]];
const navCur = (id) => ST.route.v === id || (id === 'entdecken' && ST.route.v === 'art');
function renderSide() {
  const s = $('#side'); s.setAttribute('aria-label', t('nav.main'));
  s.innerHTML = NAVW().map((g) => '<div class="ngrp">' + t(g[0]) + '</div>' + g[1].map((n) => '<a class="nav" href="' + n[2] + '"' + (navCur(n[0]) ? ' aria-current="page"' : '') + '>' + I(n[1], 20) + '<span>' + t('nav.' + n[0]) + '</span>' +
    (n[0] === 'station' && WARN.some((w) => w.level === 'warn') ? '<span class="ct">' + WARN.filter((w) => w.level === 'warn').length + '</span>' : '') + (n[0] === 'live' && LV.on ? '<span class="ct">' + I('volume', 14) + '</span>' : '') + '</a>').join('')).join('') +
    '<div class="side-foot"><span>Silvasonic ' + esc(S.station.version) + ' · <a href="#info">' + t('nav.info') + '</a></span><span>' + t('g.credit') + '</span></div>';
}
const TABSC = [['uebersicht', 'home', '#uebersicht', 'nav.heute'], ['entdecken', 'eye', '#entdecken', 'nav.entdecken'], ['live', 'live', '#live', 'nav.live'], ['station', 'mic', '#station-mikrofone', 'nav.station'], ['mehr', 'more', '#mehr', 'nav.mehr']];
function tabOf(v) { return v === 'art' ? 'entdecken' : ['uebersicht', 'entdecken', 'live', 'station'].includes(v) ? v : 'mehr'; }
function renderTabs() {
  const cur = tabOf(ST.route.v), n = $('#tabs'); n.setAttribute('aria-label', t('nav.main'));
  n.innerHTML = TABSC.map((x) => '<a class="tab' + (x[0] === 'live' ? ' live' : '') + '" href="' + x[2] + '"' + (cur === x[0] ? ' aria-current="page"' : '') + '>' + (x[0] === 'live' ? '<span class="tc">' + I('live', 24) + '</span>' : I(x[1], 24, cur === x[0] ? 2.1 : 1.75)) + '<span>' + t(x[3]) + '</span>' +
    (x[0] === 'station' && WARN.some((w) => w.level === 'warn') ? '<i class="tdot" aria-hidden="true"></i>' : '') + '</a>').join('');
}
function renderCHead() {
  const v = VIEWS[ST.route.v], back = v.back ? v.back() : null, u = unread();
  $('#chead').innerHTML = '<div class="side">' + (back ? '<a class="back" href="' + back.href + '">' + I('chevron-left', 24) + '<span class="ell" style="max-width:70px">' + esc(back.label) + '</span></a>' : '') + '</div>' +
    '<div class="ct" aria-hidden="true">' + esc(v.title()) + '</div><div class="side r"><button type="button" class="ibtn" data-act="palette" aria-label="' + esc(t('pal.title')) + '">' + I('search', 21) + '</button>' +
    '<a class="ibtn" href="#benachrichtigungen" aria-label="' + esc(t('no.title') + (u ? ', ' + u : '')) + '">' + I('bell', 21) + (u ? '<span class="dot">' + u + '</span>' : '') + '</a></div>';
}
let TITLEOBS = null;
function observeTitle() {
  if (TITLEOBS) TITLEOBS.disconnect(); if (WIDE || BARE) return; const h = $('#main h1'), ch = $('#chead'); if (!h || !ch) return;
  TITLEOBS = new IntersectionObserver((es) => { ch.classList.toggle('titled', !es[0].isIntersecting); }, { rootMargin: '-' + (52 + 10) + 'px 0px 0px 0px' });
  TITLEOBS.observe(h);
}
function renderMain(focus) {
  const v = VIEWS[ST.route.v], m = $('#main'); if (!m) return;
  m.innerHTML = v.render(); if (!WIDE && v.back && !reduceMotion()) { const f = m.firstElementChild; if (f) f.classList.add('push'); }
  if (v.mount) v.mount(m); paint(m); observeTitle(); markSel(); syncPlay();
  document.title = v.title() + ' · Silvasonic Station'; if (focus) m.focus({ preventScroll: true });
}
function rerender() {
  const y = scrollY, a = document.activeElement, fid = a && a.id;
  renderChrome(); renderMain(); renderInsp(); scrollTo(0, y);
  if (fid) { const el = document.getElementById(fid); if (el) el.focus({ preventScroll: true }); }
}

/* inspector (wide) and the same detail as sheet (compact) */
function selBody() {
  const s = ST.sel; if (!s) return null;
  if (s.t === 'det') { const d = detById(s.id); return d ? { title: spName(byId(d.species)), body: detDetail(d) } : null; }
  if (s.t === 'mic') { const m = micOf(s.id); return m ? { title: m.name, body: micDetail(m) } : null; }
  return null;
}
function renderInsp() {
  if (!WIDE || BARE) return; const el = $('#insp'), sb = selBody();
  el.setAttribute('aria-label', t('d.insp'));
  el.innerHTML = '<div class="insp-h"><h2>' + esc(sb ? sb.title : t('d.insp')) + '</h2><button type="button" class="ibtn insp-x" data-act="selClear" aria-label="' + esc(t('b.close')) + '">' + I('x', 18) + '</button></div><div class="insp-b">' + (sb ? sb.body : inspEmpty()) + '</div>';
  $('#app').classList.toggle('insp-open', !!sb); paint(el); syncPlay();
}
function inspEmpty() {
  const recent = detsIn({ t0: 0, t1: S.now() + H }, {}).slice(0, 6);
  return '<div class="empty"><span class="ei">' + I('info', 22) + '</span><h3>' + t('d.nosel') + '</h3><p>' + t('d.noselT') + '</p></div><div><div class="eyebrow" style="margin-bottom:4px">' + t('d.recent') + '</div><div class="lst">' + recent.map((d) => detLi(d)).join('') + '</div></div>';
}
function select(sel) {
  ST.sel = sel; if (WIDE) { renderInsp(); markSel(); } else openSel();
}
function openSel() {
  const sb = selBody(); if (!sb) { ST.sel = null; return; }
  openOv({ key: 'sel', title: sb.title, body: () => (selBody() || { body: '' }).body, size: 'medium', onClose: () => { ST.sel = null; markSel(); } });
  markSel();
}
function refreshSel() { if (WIDE) renderInsp(); else if (OV.o && OV.o.key === 'sel') { const sb = selBody(); if (sb) { const h = $('#ov-t'); if (h) h.textContent = sb.title; updOv(); } } }
function markSel() { $$('[data-det]').forEach((r) => r.setAttribute('aria-selected', String(!!(ST.sel && ST.sel.t === 'det' && r.dataset.det === ST.sel.id)))); }

/* ---------- 9. overlays: dialog (wide) or bottom sheet with two detents (compact), popovers, toasts ---------- */
const OV = { o: null, prev: null };
function openOv(o) {
  closePop(); const same = OV.o && OV.o.key === o.key; if (OV.o) closeOv(true, same);
  OV.o = o; if (!same || !OV.prev) OV.prev = document.activeElement;
  const ov = $('#ov'), body = typeof o.body === 'function' ? o.body() : o.body, size = o.size || 'medium';
  ov.innerHTML = !WIDE
    ? '<div class="scrim" data-act="ovClose"></div><section class="sheet" data-detent="' + size + '" role="dialog" aria-modal="true" aria-labelledby="ov-t" tabindex="-1"><header class="sheet-h glass"><span class="grip" aria-hidden="true"></span><h2 id="ov-t">' + esc(o.title) + '</h2>' +
      '<button type="button" class="ibtn" data-act="ovSize" aria-label="' + esc(t(size === 'large' ? 'b.smaller' : 'b.larger')) + '">' + I(size === 'large' ? 'chevron-down' : 'chevron-up', 20) + '</button><button type="button" class="ibtn" data-act="ovClose" aria-label="' + esc(t('b.close')) + '">' + I('x', 20) + '</button></header><div class="sheet-b" id="ov-b">' + body + '</div></section>'
    : '<div class="scrim" data-act="ovClose"></div><section class="dlg" role="dialog" aria-modal="true" aria-labelledby="ov-t" tabindex="-1"' + (o.wide ? ' style="width:min(' + o.wide + 'px,calc(100vw - 32px))"' : '') + '><header class="dlg-h"><h2 id="ov-t">' + esc(o.title) + '</h2><button type="button" class="ibtn" data-act="ovClose" aria-label="' + esc(t('b.close')) + '">' + I('x', 20) + '</button></header><div class="dlg-b" id="ov-b">' + body + '</div></section>';
  ov.classList.add('on'); ov.setAttribute('aria-hidden', 'false');
  paint(ov); if (o.mount) o.mount(ov); syncPlay();
  requestAnimationFrame(() => { ov.classList.add('vis'); const f = (o.focus && $(o.focus, ov)) || $('[role=dialog]', ov); if (f) f.focus({ preventScroll: true }); });
}
function updOv() { if (!OV.o) return; const b = $('#ov-b'); if (!b) return; const st = b.scrollTop; b.innerHTML = typeof OV.o.body === 'function' ? OV.o.body() : OV.o.body; paint(b); if (OV.o.mount) OV.o.mount($('#ov')); syncPlay(); b.scrollTop = st; }
function closeOv(instant, silent) {
  const o = OV.o; if (!o) return; OV.o = null; const ov = $('#ov'); ov.classList.remove('vis');
  const done = () => { if (!OV.o) { ov.classList.remove('on'); ov.innerHTML = ''; ov.setAttribute('aria-hidden', 'true'); } };
  if (instant || reduceMotion()) done(); else setTimeout(done, 330);
  if (!silent) { if (o.onClose) o.onClose(); const p = OV.prev; OV.prev = null; if (p && p.isConnected) p.focus({ preventScroll: true }); }
}
function setDetent(d) {
  const sh = $('#ov .sheet'); if (!sh || !OV.o) return; OV.o.size = d; sh.dataset.detent = d;
  const b = $('[data-act="ovSize"]', sh); if (b) { b.innerHTML = I(d === 'large' ? 'chevron-down' : 'chevron-up', 20); b.setAttribute('aria-label', t(d === 'large' ? 'b.smaller' : 'b.larger')); }
}
let SDRAG = null;
document.addEventListener('pointerdown', (e) => {
  const h = e.target.closest('.sheet-h'); if (!h || e.target.closest('button')) return;
  const sh = h.parentElement; SDRAG = { y: e.clientY, dy: 0, sh }; sh.style.transition = 'none'; try { h.setPointerCapture(e.pointerId); } catch (er) { /* capture not available */ }
});
document.addEventListener('pointermove', (e) => { if (!SDRAG) return; SDRAG.dy = e.clientY - SDRAG.y; SDRAG.sh.style.transform = 'translateY(' + Math.max(0, SDRAG.dy) + 'px)'; });
const endDrag = () => {
  if (!SDRAG) return; const d = SDRAG; SDRAG = null; d.sh.style.transition = ''; d.sh.style.transform = '';
  if (d.dy < -50) setDetent('large'); else if (d.dy > 90) { if (d.sh.dataset.detent === 'large') setDetent('medium'); else closeOv(); }
};
document.addEventListener('pointerup', endDrag); document.addEventListener('pointercancel', endDrag);
let POP = null;
function openPop(anchor, html, mount) {
  const p = $('#pop'); if (POP && POP.anchor === anchor) { closePop(); return; } closePop();
  p.innerHTML = html; p.hidden = false; const r = anchor.getBoundingClientRect(), w = p.offsetWidth;
  p.style.left = clamp(r.right - w, 12, innerWidth - w - 12) + 'px'; p.style.top = Math.min(r.bottom + 8, innerHeight - 80) + 'px';
  POP = { anchor }; anchor.setAttribute('aria-expanded', 'true'); if (mount) mount(p);
  const f = $('[aria-checked="true"],input,button,a[href]', p); if (f) f.focus();
}
function closePop(refocus) { const p = $('#pop'); if (!p || p.hidden) return; p.hidden = true; p.innerHTML = ''; const a = POP && POP.anchor; POP = null; if (a && a.isConnected) { a.setAttribute('aria-expanded', 'false'); if (refocus) a.focus(); } }
function panel(anchor, title, html, mount) { if (WIDE && anchor) openPop(anchor, html, mount); else openOv({ title, body: html, mount }); }
function closePanel() { closePop(true); if (OV.o && OV.o.key !== 'sel') closeOv(); }
function toast(html, o) {
  o = o || {}; const box = $('#toasts'), el = document.createElement('div'); el.className = 'toast'; el.setAttribute('role', 'status');
  el.innerHTML = '<span style="color:var(--text-muted)">' + I(o.icon || 'check', 18) + '</span><div class="tx">' + html + '</div>' + (o.act ? '<button type="button" class="btn sm ghost" data-tact>' + esc(o.act.label) + '</button>' : '') + (o.act2 ? '<button type="button" class="btn sm ghost" data-tact2>' + esc(o.act2.label) + '</button>' : '');
  if (o.act) $('[data-tact]', el).onclick = () => { el.remove(); o.act.fn(); };
  if (o.act2) $('[data-tact2]', el).onclick = () => { el.remove(); o.act2.fn(); };
  box.appendChild(el); while (box.children.length > 3) box.firstChild.remove();
  setTimeout(() => el.remove(), o.ms || 4500);
}

/* risk classes: safe · restarts a component (confirm) · stops recording (confirm) · deletes data (type the word) */
function askRisk(risk, what, onOk) {
  if (risk === 'safe') { onOk(); return; }
  const word = t('rk.word');
  openOv({
    key: 'risk', title: t('rk.t.' + risk), focus: risk === 'delete' ? '#rk-in' : '#rk-go',
    body: '<p>' + esc(t('rk.x.' + risk, { c: what, w: word })) + '</p>' + (risk === 'delete' ? '<div><label class="lbl" for="rk-in">' + t('rk.type') + ': <b class="mono">' + word + '</b></label><input class="fld w-l" id="rk-in" autocomplete="off" spellcheck="false" data-in="rkWord"></div>' : '') +
      '<div class="row" style="justify-content:flex-end"><button type="button" class="btn" data-act="ovClose">' + t('b.cancel') + '</button><button type="button" class="btn ' + (risk === 'delete' ? 'dng solid' : 'pri') + '" id="rk-go" data-act="rkGo"' + (risk === 'delete' ? ' disabled' : '') + '>' + t('rk.g.' + risk) + '</button></div>',
    mount() { RISKOK = onOk; },
  });
}
let RISKOK = null;

/* ---------- 10. player: clips with playhead, live listening, mini player ---------- */
const P = { id: null, raf: 0, t0: 0, dur: 0 }, LV = { on: false, timer: 0 };
function playDet(d) {
  if (P.id === d.id) { stopPlay(); return; } stopLive(true);
  const h = V.play({ species: d.species, seed: d.seed, kind: d.kind, volume: ST.live.vol }); P.id = d.id; P.d = d; P.t0 = performance.now(); P.dur = h.dur; tickPlay(); syncPlay(); renderMini();
}
function playSp(id) {
  const key = 'sp:' + id; if (P.id === key) { stopPlay(); return; } stopLive(true); const s = byId(id);
  const h = V.play({ species: id, seed: 1, kind: s.kind, volume: ST.live.vol }); P.id = key; P.d = { species: id, kind: s.kind, t: s.lastHeard, mic: '' }; P.t0 = performance.now(); P.dur = h.dur; tickPlay(); syncPlay(); renderMini();
}
function tickPlay() {
  cancelAnimationFrame(P.raf);
  const f = () => {
    if (!P.id) return; const p = (performance.now() - P.t0) / 1000 / P.dur;
    if (p >= 1) { stopPlay(); return; }
    $$('[data-ph="' + P.id + '"]').forEach((e) => { const a = +e.dataset.a, b = +e.dataset.b; e.style.opacity = 1; e.style.left = (a + (b - a) * p) * 100 + '%'; });
    P.raf = requestAnimationFrame(f);
  };
  P.raf = requestAnimationFrame(f);
}
function stopPlay() { V.stopAll(); cancelAnimationFrame(P.raf); P.id = null; $$('[data-ph]').forEach((e) => { e.style.opacity = 0; }); syncPlay(); renderMini(); }
function liveKind() { const m = micOf(ST.live.mic); return m && m.ultrasound && ST.live.band === 'ultra' ? 'bat' : 'bird'; }
function startLive() { stopPlay(); LV.on = true; liveStep(); syncPlay(); renderMini(); if (WIDE) renderSide(); }
function liveStep() {
  clearTimeout(LV.timer); if (!LV.on) return; const kind = liveKind(), pl = (kind === 'bat' ? S.bats : S.birds).filter((s) => s.rate > 10 && s.id !== 'strix-aluco');
  const s = pl[Math.floor(Math.pow(Math.random(), 1.5) * pl.length)];
  V.play({ species: s.id, seed: Math.floor(Math.random() * 1e5), kind, volume: ST.live.vol * 0.8 });
  LV.timer = setTimeout(liveStep, (kind === 'bat' ? 7000 : 2600) + Math.random() * 4000);
}
function stopLive(quiet) { const was = LV.on; LV.on = false; clearTimeout(LV.timer); if (was) { V.stopAll(); if (!quiet) { syncPlay(); renderMini(); } if (WIDE) renderSide(); } }
function syncPlay() {
  $$('[data-play]').forEach((b) => { const on = b.dataset.play === P.id; b.setAttribute('aria-pressed', String(on)); b.setAttribute('aria-label', (on ? t('b.pause') : t('b.play')) + (b.dataset.lbl ? ': ' + b.dataset.lbl : '')); });
  $$('[data-liveplay]').forEach((b) => { b.setAttribute('aria-pressed', String(LV.on)); const s = $('span', b); if (s) s.textContent = t(LV.on ? 'lv.stop' : 'lv.listen'); });
}
function renderMini() {
  const M = $('#mini'); if (!M || WIDE) return; const on = !!P.id || LV.on; M.hidden = !on; $('#app').classList.toggle('has-mini', on);
  if (!on) { M.innerHTML = ''; return; }
  let title, sub, ic;
  if (LV.on) { const m = micOf(ST.live.mic); title = t('lv.listening', { m: m.name }); sub = liveKind() === 'bat' ? t('d.te') : m.model; ic = 'live'; }
  else { const s = byId(P.d.species); title = spName(s); sub = (P.d.t ? F.dt(P.d.t) : '') + (P.d.mic ? ' · ' + micOf(P.d.mic).name : '') + (s.kind === 'bat' ? ' · ' + t('d.te') : ''); ic = s.kind; }
  M.innerHTML = '<span class="mic-i">' + I(ic, 20) + '</span><button type="button" class="mt" data-act="miniOpen" style="text-align:left"><b>' + esc(title) + '</b><span>' + esc(sub) + '</span></button>' +
    '<button type="button" class="ibtn" data-act="miniStop" aria-label="' + esc(t('b.pause')) + '">' + I('pause', 22) + '</button><button type="button" class="ibtn" data-act="miniStop" aria-label="' + esc(t('b.close')) + '">' + I('x', 20) + '</button>';
}

/* ---------- 11. shared building blocks ---------- */
const chipR = (ex) => '<span class="chip rng">' + I('calendar', 13) + esc(rLabel()) + '</span>' + (ex || RB().ex ? '<span class="chip ex" title="' + esc(t('r.ex')) + '">' + t('r.ex').split(',')[0] + '</span>' : '');
const chipNow = () => '<span class="chip now">' + I('clock', 13) + t('r.now') + '</span>';
const chipOwn = () => '<span class="chip now">' + I('clock', 13) + t('r.own') + '</span>';
const qBadge = (q) => '<span class="q ' + q + '">' + I(q === 'ver' ? 'check' : q === 'kal' ? 'gauge' : 'activity', 12) + t('q.' + (q === 'kal' ? 'kal' : q)) + '</span>';
const confHtml = (c) => '<span class="conf"><span class="bar" aria-hidden="true"><i style="width:' + Math.round(c * 100) + '%"></i></span><span class="mono">' + F.pct(c) + '</span></span>';
function revTag(d) {
  const r = revOf(d); if (r === 'none') return '<span class="tag">' + t('rv.none') + '</span>';
  if (r === 'ok') return '<span class="tag good">' + I('check', 12) + t('rv.ok') + '</span>';
  if (r === 'false') return '<span class="tag bad">' + I('x', 12) + t('rv.false') + '</span>';
  return '<span class="tag info">' + I('refresh', 12) + esc(spName(byId(REV[d.id].other))) + '</span>';
}
const playBtn = (id, lbl, cls) => '<button type="button" class="play ' + (cls || '') + '" data-act="play" data-play="' + id + '" data-lbl="' + esc(lbl) + '" aria-pressed="false" aria-label="' + esc(t('b.play') + ': ' + lbl) + '"><span class="p1">' + I('play', 18) + '</span><span class="p2">' + I('pause', 18) + '</span></button>';
const empty = (icon, title, text, act) => '<div class="empty"><span class="ei">' + I(icon, 24) + '</span><h3>' + esc(title) + '</h3>' + (text ? '<p>' + text + '</p>' : '') + (act || '') + '</div>';
const card = (title, extra, body, o) => '<section class="card' + ((o && o.cls) || '') + '"' + ((o && o.attr) || '') + '><div class="card-h"><h2>' + title + '</h2>' + (extra || '') + '</div><div class="card-b">' + body + '</div></section>';
const klang = (s, h) => '<div class="klang" data-g="' + s.kind + '"' + (h ? ' style="height:' + h + 'px"' : '') + '><canvas data-sp="' + s.id + '" data-seed="1" data-noise="0.1" role="img" aria-label="' + esc(t('sp.klang') + ': ' + spName(s)) + '"></canvas></div>';
const artImg = (s, h) => (s.photo ? '<img src="' + s.photo + '" alt="' + esc(t('sp.photo') + ': ' + spName(s)) + '" loading="lazy">' : klang(s, h));
function ctxOpts(sp, seed) {
  const s = byId(sp), main = V.callFor(sp, seed), r = S.rng(seed + 99), calls = [{ at: 10, call: main, gain: 1 }];
  const others = (s.kind === 'bat' ? S.bats : S.birds).filter((x) => x.id !== sp && x.rate > 20);
  for (let i = 0; i < 4; i++) {
    const o = s.kind === 'bat' ? s : others[Math.floor(r() * others.length)], c = V.callFor(o.id, Math.floor(r() * 1e5));
    let at = r() * 21; if (at > 8 && at < 13.6) at = at < 10.8 ? Math.max(0, 8 - c.dur) : 13.6; at = clamp(at, 0, 23 - c.dur);
    calls.push({ at, call: c, gain: s.kind === 'bat' ? 0.55 : 0.32 });
  }
  return { calls, span: 23, kind: s.kind };
}
function specBox(d, o) {
  o = o || {}; const ctx = o.ctx != null ? o.ctx : ST.ctx, call = V.callFor(d.species, d.seed), h = o.h || 140;
  const a = ctx ? 10 / 23 : 0, b = ctx ? (10 + call.dur) / 23 : call.dur / (call.dur + 0.15), bat = d.kind === 'bat';
  return '<div class="spec"><canvas data-sp="' + d.species + '" data-seed="' + d.seed + '"' + (ctx ? ' data-ctx="1"' : '') + ' style="height:' + h + 'px" role="img" aria-label="' + esc(t('sp.klang') + ': ' + spName(byId(d.species))) + '"></canvas>' +
    (ctx ? '<div class="clipm" style="left:' + a * 100 + '%;width:' + (b - a) * 100 + '%"></div>' : '') + '<div class="ph" data-ph="' + d.id + '" data-a="' + a + '" data-b="' + b + '"></div>' +
    '<span class="ax">' + (bat ? '100 kHz' : '10 kHz') + '</span><span class="ax b">' + (ctx ? '−10 s · Clip · +10 s' : F.n(call.dur, 1) + ' s') + '</span></div>';
}
const legend = () => '<span class="legend"><span>' + t('stt.low') + '</span><span class="band" aria-hidden="true"></span><span>' + t('stt.high') + '</span></span>';
let LIVECV = null;
function paint(root) {
  $$('canvas[data-sp]', root).forEach((c) => {
    const o = { species: c.dataset.sp, seed: +c.dataset.seed || 1, cmap: cmap() };
    if (c.dataset.noise) o.noise = +c.dataset.noise;
    if (c.dataset.ctx === '1') Object.assign(o, ctxOpts(o.species, o.seed));
    if (c.dataset.calls) { const ids = c.dataset.calls.split(','); let at = 0.2; o.calls = ids.map((x) => { const [sp, sd] = x.split(':'); const cl = V.callFor(sp, +sd); const r = { at, call: cl, gain: 1 }; at += cl.dur + 0.5; return r; }); o.span = at; o.kind = byId(ids[0].split(':')[0]).kind; }
    V.spectro(c, o);
  });
  $$('canvas[data-live]', root).forEach((c) => { if (LIVECV) LIVECV.stop(); LIVECV = V.live(c, { kind: c.dataset.kind, cmap: cmap(), seed: 5, speed: reduceMotion() ? 0.0001 : 1 }); });
}
/* one column definition: table (wide) and list rows (compact); 'list' says where a column lands in the row, null = detail only */
const DCOLS = [
  { k: 'play', h: 'col.play', list: 'lead', cell: (d) => playBtn(d.id, spName(byId(d.species))) },
  { k: 'time', h: 'col.time', list: 'meta', cell: (d) => '<span class="mono">' + F.dt(d.t) + '</span>' + (UNSYNC.has(d.id) ? ' <span title="' + esc(t('d.clockT')) + '" style="color:var(--warn)">' + I('clock', 13) + '<span class="sr">' + t('d.clockT') + '</span></span>' : '') },
  { k: 'species', h: 'col.species', list: 'title', cell: (d) => { const s = byId(d.species); return '<b style="font-weight:500">' + esc(spName(s)) + '</b><div class="xs muted"><i>' + esc(s.sci) + '</i></div>'; } },
  { k: 'conf', h: 'col.conf', list: 'trail', cell: (d) => confHtml(d.conf) },
  { k: 'mic', h: 'col.mic', list: null, cell: (d) => esc(micOf(d.mic).name) },
  { k: 'quality', h: 'col.quality', list: 'meta', cell: (d) => qBadge(detQ(d)) },
  { k: 'review', h: 'col.review', list: 'trail', cell: (d) => revTag(d) },
];
function detTable(list) {
  return '<div class="tbl-w"><table class="tbl"><thead><tr>' + DCOLS.map((c) => '<th scope="col"' + (c.k === 'play' ? ' style="width:56px"><span class="sr">' + t(c.h) + '</span>' : '>' + t(c.h)) + '</th>').join('') + '</tr></thead><tbody>' +
    list.map((d) => '<tr data-det="' + d.id + '" data-act="selDet" tabindex="0" aria-selected="false">' + DCOLS.map((c) => '<td>' + c.cell(d) + '</td>').join('') + '</tr>').join('') + '</tbody></table></div>';
}
function detLi(d) {
  const s = byId(d.species), pick = (w) => DCOLS.filter((c) => c.list === w);
  return '<div class="li" data-det="' + d.id + '" aria-selected="false">' + pick('lead').map((c) => c.cell(d)).join('') +
    '<button type="button" class="tx" data-act="selDet" data-id="' + d.id + '" style="text-align:left;min-height:44px"><b>' + esc(spName(s)) + '</b><span>' + F.dt(d.t) + ' · ' + t('q.' + detQ(d)) + (UNSYNC.has(d.id) ? ' · ' + t('g.unsynced') : '') + '</span></button>' +
    '<div class="tr">' + pick('trail').map((c) => c.cell(d)).join('') + '</div></div>';
}
const detList = (list) => (WIDE ? detTable(list) : '<div class="lst">' + list.map(detLi).join('') + '</div>');
function detDetail(d) {
  const s = byId(d.species), m = micOf(d.mic), bat = d.kind === 'bat', big = !WIDE;
  const rv = revOf(d), rb = (v, ic, lbl, key) => '<button type="button" class="btn ' + (big ? 'big' : '') + (rv === v ? ' pri' : '') + '" data-act="review" data-v="' + v + '" data-id="' + d.id + '" aria-pressed="' + (rv === v) + '"' + (key ? ' aria-keyshortcuts="' + key + '"' : '') + '>' + I(ic, 18) + lbl + '</button>';
  return '<div class="row nw">' + playBtn(d.id, spName(s), 'lg') + '<div class="grow"><div style="font-weight:600">' + esc(spName(s)) + '</div><div class="small muted"><i>' + esc(s.sci) + '</i></div></div>' + qBadge(detQ(d)) + '</div>' +
    specBox(d, { h: 150 }) +
    '<div class="row" style="justify-content:space-between"><label class="sw small" for="ctx-sw"><input type="checkbox" role="switch" id="ctx-sw" data-ch="ctx"' + (ST.ctx ? ' checked' : '') + '><span class="tr"></span><span>' + t('d.context') + '</span></label>' + legend() + '</div>' +
    (bat ? '<div class="note info">' + I('info', 18) + '<div><b>' + t('d.te') + '</b><br>' + esc(t('lv.teHint')) + '</div></div>' : '') +
    (UNSYNC.has(d.id) ? '<div class="note warn">' + I('clock', 18) + '<div><b>' + t('d.clockT') + '</b><br>' + esc(t('d.clock')) + '</div></div>' : '') +
    '<dl class="kv"><dt>' + t('col.time') + '</dt><dd class="mono">' + F.dayLong(d.t).replace(/, \d{4}$/, '') + ', ' + F.timeS(d.t) + '</dd><dt>' + t('col.mic') + '</dt><dd>' + esc(m.name) + '</dd><dt>' + t('col.conf') + '</dt><dd>' + confHtml(d.conf) + '</dd>' +
    '<dt>' + t('col.model') + '</dt><dd class="mono small">' + MODEL[d.kind] + '</dd><dt>' + t('col.review') + '</dt><dd>' + revTag(d) + '</dd><dt>Nr.</dt><dd class="mono">' + detNo(d) + '</dd></dl>' +
    '<div class="stack" style="gap:8px"><div class="eyebrow">' + t('col.review') + '</div><div class="row">' + rb('ok', 'check', t('rv.ok'), 'y') + rb('false', 'x', t('rv.false'), 'n') + rb('other', 'more', t('rv.other'), 'a') + '</div>' +
    (WIDE ? '<div class="xs muted">' + t('rv.keys') + '</div>' : '') + '<div id="chooser" hidden></div></div>' +
    '<div class="row"><a class="btn sm" href="#art-' + s.id + '">' + I('leaf', 16) + t('b.portrait') + '</a><button type="button" class="btn sm" data-act="copyDet" data-no="' + detNo(d) + '">' + I('link', 16) + t('b.copy') + '</button></div>';
}
function chooserHtml(id, q) {
  const d = detById(id), list = (d.kind === 'bat' ? S.bats : S.birds).filter((s) => s.id !== d.species && (!q || norm(spName(s) + ' ' + s.sci).includes(norm(q))));
  return '<label class="lbl" for="ch-q">' + t('d.choose') + '</label><input class="fld w-l" id="ch-q" type="search" data-in="chooser" data-id="' + id + '" value="' + esc(q || '') + '" placeholder="' + esc(t('f.search')) + '" autocomplete="off">' +
    '<div class="lst" style="max-height:240px;overflow:auto;margin-top:6px">' + list.map((s) => '<button type="button" class="li" data-act="reviewOther" data-id="' + id + '" data-sp="' + s.id + '"><span class="tx"><b>' + esc(spName(s)) + '</b><span><i>' + esc(s.sci) + '</i></span></span></button>').join('') + '</div>';
}
function micDetail(m) {
  return '<div class="row"><span class="state ' + (micRecording(m) ? 'good' : 'off') + '"><i></i>' + t(micRecording(m) ? 's.rec' : 's.off') + '</span>' + (m.ultrasound ? '<span class="tag">' + t('mic.us') + '</span>' : '') + '</div>' +
    '<div><div class="eyebrow">' + t('mic.level') + '</div><div data-meter="' + m.id + '">' + V.meter(m.enabled ? m.level_db : -60, { color: 'var(--text-muted)' }) + '</div><div class="xs muted mono">' + F.n(m.level_db) + ' dB · peak ' + F.n(m.peak_db) + ' dB</div></div>' +
    '<dl class="kv"><dt>Modell</dt><dd>' + esc(m.model) + '</dd><dt>' + t('mic.profile') + '</dt><dd class="mono small">' + esc(m.profile) + '</dd><dt>' + t('mic.rate') + '</dt><dd class="mono">' + F.n(m.sampleRate / 1000) + ' kHz</dd><dt>' + t('mic.gain') + '</dt><dd class="mono">' + m.gain_db + ' dB</dd>' +
    '<dt>' + t('mic.restarts') + '</dt><dd>' + t('mic.restartsV', { a: m.restarts, b: m.maxRestarts }) + '</dd><dt>' + t('mic.place') + '</dt><dd>' + F.n(m.height, 1) + ' m · ' + m.dir + '</dd><dt>USB</dt><dd class="mono small">' + esc(m.usb) + '</dd></dl>' +
    (m.hint ? '<div class="note warn">' + I('warning', 18) + '<div>' + esc(t('mic.generic_low')) + '</div></div>' : '') +
    '<div class="row"><a class="btn sm" href="#live" data-act="liveMic" data-id="' + m.id + '">' + I('live', 16) + t('nav.live') + '</a><a class="btn sm" href="#station-mikrofone">' + I('mic', 16) + t('st.mikrofone') + '</a></div>';
}
/* sequential heatmap from the seq tokens (low → high) */
function heatSeq(m, rows, o) {
  o = o || {}; const cols = m[0].length, w = 720, L0 = 70, ch = o.cell || 20, T = 4, B = 22, cw = (w - L0 - 4) / cols, h = T + m.length * ch + B, mx = Math.max(1, Math.max.apply(null, [].concat.apply([], m)));
  let g = '';
  m.forEach((row, r) => { g += '<text x="' + (L0 - 8) + '" y="' + (T + r * ch + ch / 2 + 4) + '" text-anchor="end" style="font:11px var(--font-data);fill:var(--text-muted)">' + esc(rows[r]) + '</text>';
    row.forEach((v, k) => { const lv = v ? 1 + Math.min(7, Math.floor(Math.pow(v / mx, 0.7) * 8)) : 0; g += '<rect x="' + (L0 + k * cw + 1).toFixed(1) + '" y="' + (T + r * ch + 1) + '" width="' + (cw - 2).toFixed(1) + '" height="' + (ch - 2) + '" rx="3" style="fill:var(--seq-' + lv + ')"><title>' + esc(rows[r] + ' ' + String(k).padStart(2, '0') + ':00 · ' + F.n(v)) + '</title></rect>'; }); });
  for (let k = 0; k < cols; k += 3) g += '<text x="' + (L0 + k * cw + cw / 2).toFixed(1) + '" y="' + (h - 6) + '" text-anchor="middle" style="font:11px var(--font-data);fill:var(--text-muted)">' + String(k).padStart(2, '0') + '</text>';
  return '<svg viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="' + esc(o.label || t('stt.heat')) + '" style="width:100%;height:auto;display:block">' + g + '</svg>' +
    '<div class="legend" style="margin-top:6px">' + t('stt.low') + ' ' + [0, 1, 2, 3, 4, 5, 6, 7, 8].map((i) => '<span class="sq" style="background:var(--seq-' + i + ')"></span>').join('') + ' ' + t('stt.high') + '</div>';
}
function barList(items, o) {
  o = o || {}; const mx = Math.max(1, Math.max.apply(null, items.map((x) => x.v)));
  return '<div class="lst">' + items.map((x) => '<div class="li" style="min-height:48px">' + (x.lead || '') + '<div class="tx"><a href="' + x.href + '" style="color:var(--text)"><b>' + esc(x.l) + '</b></a><span>' + x.s + '</span><div class="bar ' + (o.g ? 'g' : '') + '" style="margin-top:4px" aria-hidden="true"><i style="width:' + (x.v / mx) * 100 + '%' + (x.c ? ';background:' + x.c : '') + '"></i></div></div><div class="tr"><span class="mono">' + F.n(x.v) + '</span></div></div>').join('') + '</div>';
}
const gColor = (k) => (k === 'bat' ? 'var(--grp-fledermaeuse-base)' : 'var(--grp-voegel-base)');
function dayBins(kind) { return [0, 1, 2, 3, 4, 5, 6].map((d) => sum((kind === 'bat' ? S.bats : S.birds).map((s) => sum(s.hourly[d])))); }

/* ---------- 12. views ---------- */
function pageHead(title, chips, sub) {
  return WIDE ? '<div class="ph1"><h1>' + esc(title) + '</h1>' + (chips || '') + (sub ? '<div class="sub">' + sub + '</div>' : '') + '</div>'
    : '<h1 class="lt">' + esc(title) + '</h1>' + (chips ? '<div class="row" style="margin:-6px 0 12px">' + chips + '</div>' : '') + (sub ? '<p class="small muted">' + sub + '</p>' : '');
}
const dotl = (cls, txt) => '<span class="dotl"><i class="' + cls + '"></i>' + txt + '</span>';
function phaseHtml() {
  const ph = phaseNow();
  return '<div><div class="row" style="justify-content:space-between"><span class="eyebrow">' + t('ov.phase') + '</span><span class="small">' + esc(ph.label) + '</span></div>' +
    '<div class="phase" role="img" aria-label="' + esc(t('ov.phase') + ': ' + ph.label) + '" style="margin-top:8px"><i style="left:' + ph.p * 100 + '%"></i></div>' +
    '<div class="phase-l"><span>' + t('ph.night') + '</span><span>' + t('ph.dusk') + '</span><span>' + t('ph.day') + '</span></div></div>';
}
function statusLine() {
  const n = recCount(), tot = MICS.length, last = ALLD()[0], w = S.weather.current;
  return '<div class="row" style="gap:6px 18px">' + dotl(n === tot ? 'good' : 'warn', t('s.rec') + ' · ' + t('ov.mics', { a: n, b: tot })) + '<span>' + t('ov.last', { sp: esc(spName(byId(last.species))), ago: F.ago(last.t) }) + '</span>' +
    '<span>' + I('sun', 16) + ' ' + S.station.sunrise + ' · ' + I('moon', 16) + ' ' + S.station.sunset + '</span><span>' + F.n(w.temp, 1) + ' °C · ' + t('wx.cloudy_light') + '</span></div>';
}
function grpDays(g, b) { const c = cellsIn(b), days = new Set(); c.forEach(([d, h]) => { if (pool(g).some((s) => s.hourly[d][h] > 0)) days.add(d); }); return { a: days.size, b: Math.max(1, new Set(c.map((x) => x[0])).size) }; }
function newSpecies(b) { return S.species.filter((s) => (s.kind === 'bird' ? modOn('birdnet') : modOn('batdetect')) && s.firstSeen >= b.t0 && s.firstSeen <= b.t1); }
function hearList() { return ALLD().filter((d) => (d.kind === 'bird' ? modOn('birdnet') : modOn('batdetect'))).slice(0, 5).map(detLi).join(''); }
function sparkVals(g, b) {
  if (!b.short) return dayBins(g);
  const now = S.now(), out = []; for (let i = 23; i >= 0; i--) { const ts = now - i * H, di = dIdx(ts), h = parts(ts).h; out.push(di >= 0 && di <= 6 ? sum((g === 'bat' ? S.bats : S.birds).map((s) => s.hourly[di][h])) : 0); } return out;
}
function grpCard(g, b) {
  if (!(g === 'bird' ? modOn('birdnet') : modOn('batdetect'))) return '<section class="card gcard" data-g="' + g + '">' + '<div class="card-h"><span class="gi">' + I(g, 20) + '</span><h2>' + t('g.' + g) + '</h2></div><div class="card-b">' + empty('power', t('g.off'), esc(t('set.modOff', { m: t('g.' + g) })), '<a class="btn sm" href="#einstellungen-module">' + t('sec.module') + '</a>') + '</div></section>';
  const st = grpStat(g, b), top = st.list.slice(0, 3);
  return '<section class="card gcard" data-g="' + g + '"><div class="card-h"><span class="gi">' + I(g, 20) + '</span><h2>' + t('g.' + g) + '</h2>' + chipR() + '<span class="grow"></span><a class="btn sm ghost" href="' + entHref(g, 'ueberblick') + '">' + t('b.explore') + I('chevron-right', 16) + '</a></div>' +
    '<div class="card-b"><div class="row nw" style="align-items:flex-end;gap:18px"><div class="kpi" style="padding:0"><div class="v">' + F.n(st.n) + '</div><div class="s">' + tn('u.det', st.n) + ' · ' + t('den.of', { a: st.k, b: st.of }) + ' ' + tn('u.species', st.of) + '</div></div><div class="grow" style="max-width:240px">' + V.spark(sparkVals(g, b), { color: 'var(--g-base)', w: 240, h: 44 }) + '</div></div>' +
    barList(top.map((x) => ({ l: spName(x.s), s: den(x.r, b), v: x.r.n, href: '#art-' + x.s.id, lead: playBtn('sp:' + x.s.id, spName(x.s)) })), { g: true }) + '</div></section>';
}
function chorusRows(b) {
  const day = b.short || dayStart(b.t1) === dayStart(S.now());
  if (b.short) return { rows: S.stats.chorusList.filter((c) => byId(c.id) && c.t >= b.t0).map((c) => ({ s: byId(c.id), rel: c.relMin, t: c.t })), label: t('ch.today') };
  const ds = [...new Set(cellsIn(b).map((c) => c[0]))];
  const rows = S.birds.map((s) => { const rel = ds.map((d) => { const h = s.hourly[d].findIndex((v) => v > 0); return h < 0 ? null : (h + 0.5 - S.station.sunriseH) * 60; }).filter((v) => v != null).sort((a, c) => a - c); return rel.length ? { s, rel: rel[Math.floor(rel.length / 2)] } : null; }).filter(Boolean).sort((a, c) => a.rel - c.rel);
  return { rows, label: t('ch.median', { n: ds.length }), day };
}
function chorusSvg(rows, o) {
  o = o || {}; const w = 680, rh = o.rh || 28, L0 = 170, R0 = 24, mn = -150, mx = 120, top = 26, h = top + rows.length * rh + 8, X = (v) => L0 + ((clamp(v, mn, mx) - mn) / (mx - mn)) * (w - L0 - R0);
  let g = '';
  for (let v = mn; v <= mx; v += 30) g += '<line x1="' + X(v) + '" x2="' + X(v) + '" y1="' + top + '" y2="' + (h - 4) + '" style="stroke:var(--line)"/><text x="' + X(v) + '" y="14" text-anchor="middle" style="font:11px var(--font-data);fill:var(--text-muted)">' + (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v) + '</text>';
  g += '<line x1="' + X(0) + '" x2="' + X(0) + '" y1="' + (top - 6) + '" y2="' + (h - 4) + '" style="stroke:var(--text);stroke-width:1.5"/>';
  rows.forEach((r, i) => {
    const y = top + i * rh + rh / 2, x = X(r.rel), c = gColor(r.s.kind), clipped = r.rel < mn;
    g += '<text x="' + (L0 - 12) + '" y="' + (y + 4) + '" text-anchor="end" style="font:13px var(--font);fill:var(--text)">' + esc(spName(r.s)) + '</text>';
    g += '<line x1="' + L0 + '" x2="' + (w - R0) + '" y1="' + y + '" y2="' + y + '" style="stroke:var(--line);stroke-dasharray:2 4"/>';
    g += '<circle cx="' + x + '" cy="' + y + '" r="6" style="fill:' + c + '"/>' + '<text x="' + (x + 10) + '" y="' + (y + 4) + '" style="font:11px var(--font-data);fill:var(--text-muted)">' + (clipped ? '‹ ' : '') + (r.t ? F.time(r.t) : (r.rel < 0 ? '−' : '+') + Math.abs(Math.round(r.rel)) + ' ' + t('g.min')) + '</text>';
  });
  return '<svg class="chorus" viewBox="0 0 ' + w + ' ' + h + '" role="img" aria-label="' + esc(t('ch.title')) + '">' + g + '</svg><div class="legend" style="margin-top:4px">' + I('sun', 14) + t('ov.sunrise') + ' ' + S.station.sunrise + ' = 0 · ' + t('g.min') + '</div>';
}
function wxTile() {
  const w = S.weather.current, fc = S.weather.forecast.map((f) => { const hh = parseInt(f.label, 10); return '<div style="display:grid;justify-items:center;gap:2px;flex:1"><span class="xs muted mono">' + (L === 'de' ? String(hh).padStart(2, '0') + ' Uhr' : String(hh).padStart(2, '0') + ':00') + '</span>' + I(f.icon === 'cloud' ? 'cloudy' : f.icon, 20) + '<span class="mono small">' + f.temp + '°</span></div>'; }).join('');
  return '<div class="card pad stack"><div class="row nw" style="gap:14px">' + I('weather', 34) + '<div class="grow"><div class="mono" style="font-size:32px;font-weight:600;line-height:1">' + F.n(w.temp, 1) + ' °C</div><div class="small muted">' + t('wx.cloudy_light') + ' · ' + t('um.feels') + ' ' + F.n(w.feels, 1) + ' °C</div></div><div class="small muted" style="text-align:right">' + t('um.wind') + ' ' + F.n(w.wind, 0) + ' km/h ' + w.windDir + '<br>' + t('um.hum') + ' ' + w.hum + ' %</div></div><div class="row nw" style="gap:4px">' + fc + '</div></div>';
}
VIEWS.uebersicht = {
  title: () => t(WIDE ? 'nav.uebersicht' : 'nav.heute'),
  render() { return WIDE ? ovWide() : ovCompact(); },
};
function ovWide() {
  const b = RB(), gb = grpStat('bird', b), gt = grpStat('bat', b), st = S.storage, pct = st.usedGB / st.totalGB, w = S.weather.current, nsp = newSpecies(b), dd = grpDays('all', b);
  const tile = (label, chip, v, s, href) => '<a class="card kpi b2" href="' + href + '"><div class="row"><span class="eyebrow">' + label + '</span>' + chip + '</div><div class="v">' + v + '</div><div class="s">' + s + '</div></a>';
  const ch = chorusRows(b), warns = WARN.filter((x) => x.level === 'warn');
  return '<div class="page"><section class="hero" aria-label="' + t('g.status') + '"><img src="' + heroSrc() + '" alt=""><div class="hero-card"><div class="row">' + chipNow() + '<span class="small">' + esc(F.dayLong(S.now())) + ' · ' + F.time(S.now()) + '</span></div><h1>' + esc(SAVED.station.name) + '</h1>' + statusLine() + phaseHtml() + '</div></section>' +
    '<div class="sec"><div class="sec-h"><h2>' + t('ov.glance') + '</h2></div><div class="bento">' +
    tile(t('ov.det'), chipR(), F.n(gb.n + gt.n), t('den.days', { a: dd.a, b: dd.b }) + '<br>' + (modOn('birdnet') ? t('g.bird') + ' ' + F.n(gb.n) : '') + (modOn('batdetect') ? ' · ' + t('g.bat') + ' ' + F.n(gt.n) : ''), entHref('all', 'erkennungen')) +
    tile(t('ov.species'), chipR(), F.n(gb.k + gt.k) + ' <small>' + t('g.of') + ' ' + (gb.of + gt.of) + '</small>', t('g.bird') + ' ' + t('den.of', { a: gb.k, b: gb.of }) + ' · ' + t('g.bat') + ' ' + t('den.of', { a: gt.k, b: gt.of }), entHref('all', 'arten')) +
    tile(t('ov.rec'), chipNow(), recCount() + ' <small>/ ' + MICS.length + '</small>', t('mic.segs') + ' ' + F.n(sum(MICS.map((m) => (micRecording(m) ? m.segmentsToday : 0)))), '#station-mikrofone') +
    tile(t('ov.storage'), chipNow(), F.pct(pct), t('ov.free', { n: F.n(st.totalGB - st.usedGB) }) + '<br>' + t('sto.cleanupIn', { at: CFG.storage.warn, h: 13 }), '#station-speicher') +
    tile(t('ov.sync'), chipNow(), F.n(S.sync.queueFiles), t('ov.queue', { n: tn('u.file', S.sync.queueFiles) }) + '<br>' + F.n(S.sync.throughputMBs, 1) + ' MB/s · ' + t('sy.last') + ' ' + F.ago(S.sync.lastSuccess), '#station-speicher') +
    tile(t('ov.weather'), chipNow(), F.n(w.temp, 1) + ' <small>°C</small>', t('wx.cloudy_light') + '<br>' + t('um.wind') + ' ' + F.n(w.wind) + ' km/h ' + w.windDir, '#umwelt') +
    '</div></div><div class="sec grid g2">' + grpCard('bird', b) + grpCard('bat', b) + '</div>' +
    '<div class="sec">' + card(t('ov.lanes'), chipR() + '<span class="grow"></span><a class="btn sm ghost" href="#zeitleiste">' + t('b.openTl') + I('chevron-right', 16) + '</a>', lanesHtml(b, { mini: true })) + '</div>' +
    '<div class="sec grid g2">' + card(t('ov.newsp'), chipR(), nsp.length ? '<div class="lst">' + nsp.slice(0, 6).map((s) => '<div class="li">' + playBtn('sp:' + s.id, spName(s)) + '<div class="tx"><a href="#art-' + s.id + '" style="color:var(--text)"><b>' + esc(spName(s)) + '</b></a><span>' + t('ov.firstAt', { t: F.dt(s.firstSeen) }) + ' · <i>' + esc(s.sci) + '</i></span></div>' + (s.isNew ? '<span class="tag new">' + I('star', 12) + t('ov.new') + '</span>' : '') + '</div>').join('') + '</div>' : empty('leaf', t('ov.nonew'), '')) +
    card(t('ov.chorus'), chipR() + '<span class="grow"></span><a class="btn sm ghost" href="' + entHref('bird', 'morgenchor') + '">' + t('tab.morgenchor') + I('chevron-right', 16) + '</a>', modOn('birdnet') ? '<p class="xs muted">' + esc(ch.label) + '</p>' + chorusSvg(ch.rows.slice(0, 8), { rh: 24 }) : empty('power', t('g.off'), '')) + '</div>' +
    '<div class="sec">' + card(t('ov.warnings'), chipNow(), warns.length ? '<div class="lst">' + warns.map((x) => '<div class="li"><span style="color:var(--warn)">' + I('warning', 20) + '</span><div class="tx"><b style="white-space:normal">' + esc(warnText(x)) + '</b><span>' + F.dt(x.t) + '</span></div><a class="btn sm" href="' + x.where + '">' + t('b.view') + '</a></div>').join('') + '</div>' : empty('check', t('ov.nowarn'), '')) + '</div>' +
    '<p class="foot">' + t('g.credit') + '</p></div>';
}
function highlights() {
  const out = [], nw = byId('phoenicurus-phoenicurus'), c = S.stats.chorus, top = S.birds.slice().sort((a, b) => b.today - a.today)[0];
  if (modOn('birdnet')) {
    out.push('<div class="card pad stack" style="gap:6px"><div class="row"><span class="tag new">' + I('star', 12) + t('ov.new') + '</span><span class="grow"></span>' + playBtn('sp:' + nw.id, spName(nw)) + '</div><a href="#art-' + nw.id + '" style="color:var(--text)"><b style="font-size:17px">' + esc(spName(nw)) + '</b></a><span class="small muted">' + t('ov.firstAt', { t: F.time(nw.firstSeen) }) + ' · ' + F.pct(0.91) + '</span></div>');
    out.push('<div class="card pad stack" style="gap:6px"><span class="eyebrow">' + t('ov.first') + '</span><b style="font-size:17px">' + esc(spName(S.birds.find((s) => s.de === c.species))) + ' · ' + c.first + '</b><span class="small muted">' + t('ov.minBefore', { n: c.minBeforeSunrise }) + '</span><a class="small" href="' + entHref('bird', 'morgenchor') + '">' + t('tab.morgenchor') + ' ›</a></div>');
    out.push('<div class="card pad stack" style="gap:6px"><span class="eyebrow">' + t('ov.top') + '</span><b style="font-size:17px">' + esc(spName(top)) + '</b><span class="small muted">' + F.n(top.today) + ' ' + tn('u.det', top.today) + ' · ' + t('den.hours', { a: top.hourly[6].filter((v) => v > 0).length, b: Math.ceil(hourF(S.now())) }) + '</span></div>');
  }
  if (modOn('batdetect')) {
    const night = sum(S.bats.map((s) => sum(s.hourly[5].slice(20)) + sum(s.hourly[6].slice(0, 6)))), ks = S.bats.filter((s) => sum(s.hourly[5].slice(20)) + sum(s.hourly[6].slice(0, 6)) > 0).length;
    out.push('<div class="card pad stack" style="gap:6px"><span class="eyebrow">' + t('ov.batsNight') + '</span><b style="font-size:17px">' + F.n(night) + ' ' + tn('u.call', night) + '</b><span class="small muted">' + t('den.of', { a: ks, b: S.bats.length }) + ' ' + tn('u.species', S.bats.length) + ' · ' + t('g.bat') + '</span><a class="small" href="' + entHref('bat', 'nachtaktivitaet') + '">' + t('tab.nacht') + ' ›</a></div>');
  }
  return out.join('');
}
function ovCompact() {
  const n = recCount(), tot = MICS.length;
  return '<div class="page"><section class="hero"><img src="' + heroSrc() + '" alt=""><div class="hero-card"><div class="eyebrow">' + esc(F.dayLong(S.now())) + ' · ' + t('r.fixed') + '</div><h1 class="lt" style="margin:0">' + t('nav.heute') + '</h1><div style="font-weight:500">' + esc(SAVED.station.name) + '</div>' +
    '<div class="stack" style="gap:4px">' + dotl(n === tot ? 'good' : 'warn', t('s.rec') + ' · ' + t('ov.mics', { a: n, b: tot })) + '<span class="row" style="gap:6px 14px"><span>' + I('clock', 15) + ' ' + t('s.clock') + '</span><span>' + I('cloud', 15) + ' ' + t('s.sync') + ' ' + S.sync.queueFiles + '</span></span></div>' + phaseHtml() + '</div></section>' +
    '<section class="sec"><div class="sec-h"><h2>' + t('ov.listening') + '</h2>' + chipNow() + '</div><div class="card" style="padding:0 12px" data-live="hear">' + hearList() + '</div></section>' +
    '<section class="sec"><div class="sec-h"><h2>' + t('ov.highlights') + '</h2><span class="chip rng">' + I('calendar', 13) + t('r.heute') + '</span></div><div class="grid g2">' + highlights() + '</div></section>' +
    '<section class="sec"><div class="sec-h"><h2>' + t('ov.weather') + '</h2>' + chipNow() + '</div>' + wxTile() + '</section><p class="foot">' + t('g.credit') + '</p></div>';
}

/* Entdecken: group lens (all · birds · bats) stays across tabs, like the range */
function gHead(g, b) {
  const st = grpStat(g, b), sub = F.n(st.n) + ' ' + tn('u.det', st.n) + ' · ' + t('den.of', { a: st.k, b: st.of }) + ' ' + tn('u.species', st.of), h1 = '<h1' + (WIDE ? '' : ' class="lt"') + ' style="margin:0">';
  if (g === 'all') return '<header class="ghead all"><div class="gt">' + h1 + t('nav.entdecken') + '</h1><p>' + sub + '</p><div class="row">' + chipR() + '</div></div></header>';
  const bg = g === 'bird' ? '<img src="' + window.SILVA_IMG.habitat_buntspecht + '" alt="">' : '<canvas data-sp="pipistrellus-pipistrellus" data-seed="3" aria-hidden="true"></canvas>';
  return '<header class="ghead" data-g="' + g + '">' + bg + '<div class="gt"><span class="eyebrow">' + t('nav.entdecken') + '</span>' + h1 + t('g.' + g) + '</h1><p>' + sub + '</p><div class="row">' + chipR() + '</div></div></header>';
}
function gSwitch() { const av = groupsAvail(); return av.length < 2 ? '' : '<div class="gswitch"><div class="seg glass" role="group" aria-label="' + t('g.lens') + '">' + av.map((g) => '<button type="button" data-act="group" data-v="' + g + '" aria-pressed="' + (ST.group === g) + '">' + (g === 'all' ? '' : I(g, 16) + ' ') + t('g.' + g) + '</button>').join('') + '</div></div>'; }
const rangeChipBtn = () => '<button type="button" class="fchip" data-act="rangeSheet" aria-haspopup="dialog">' + I('calendar', 16) + esc(rLabel()) + I('chevron-down', 14) + '</button>' + (RB().ex ? '<span class="chip ex">' + t('r.ex').split(',')[0] + '</span>' : '');
VIEWS.entdecken = {
  title: () => t('nav.entdecken'),
  render() {
    const g = ST.group, b = RB();
    return '<div class="page"' + (g !== 'all' ? ' data-g="' + g + '"' : '') + '>' + gHead(g, b) + gSwitch() + (WIDE ? '' : '<div class="row" style="margin:6px 0 0">' + rangeChipBtn() + '</div>') +
      '<nav class="tabsrow" aria-label="' + t('nav.tabs') + '">' + tabsFor(g).map((id) => '<a href="' + entHref(g, id) + '"' + (ST.tab === id ? ' aria-current="page"' : '') + '>' + tabLabel(id) + '</a>').join('') + '</nav>' +
      '<div id="tabc">' + ENT[ST.tab](g, b) + '</div></div>';
  },
};
const ENT = {};
function qShare(g, b) { const c = { ver: 0, kal: 0, roh: 0 }; pool(g).forEach((s) => { c[spQ(s.id)] += spStat(s, b).n; }); const tot = Math.max(1, c.ver + c.kal + c.roh); return c.ver / tot + '|' + c.kal / tot + '|' + c.roh / tot; }
ENT.ueberblick = (g, b) => {
  const st = grpStat(g, b), dd = grpDays(g, b), q = qShare(g, b).split('|').map(Number), nsp = newSpecies(b).filter((s) => g === 'all' || s.kind === g);
  const kp = (l, v, s) => '<div class="card kpi"><span class="eyebrow">' + l + '</span><div class="v">' + v + '</div><div class="s">' + s + '</div></div>';
  const charts = (g === 'all' ? ['bird', 'bat'] : [g]).filter((k) => (k === 'bird' ? modOn('birdnet') : modOn('batdetect'))).map((k) => {
    const vals = sparkVals(k, b), labels = b.short ? vals.map((v, i) => String(parts(S.now() - (23 - i) * H).h).padStart(2, '0')) : S.stats.daysLabel.map((x) => x.slice(0, 2));
    return card(t('g.' + k) + ' · ' + (b.short ? '24 h' : t('r.7t')), '', V.bars({ values: vals, labels, color: gColor(k), highlight: vals.length - 1, every: b.short ? 3 : 1, h: 170, label: t('g.' + k) }));
  }).join('');
  return '<div class="grid g4">' + kp(t('ov.det'), F.n(st.n), t('den.days', { a: dd.a, b: dd.b })) + kp(t('ov.species'), st.k + ' <small>' + t('g.of') + ' ' + st.of + '</small>', t('ov.newsp') + ': ' + nsp.length) +
    kp(t('stt.qual'), F.pct(q[0]) + ' <small>' + t('q.ver') + '</small>', F.pct(q[1]) + ' ' + t('q.kal') + ' · ' + F.pct(q[2]) + ' ' + t('q.roh')) + kp(t('col.model'), '<span style="font-size:16px">' + (g === 'bat' ? 'BatDetect2' : g === 'bird' ? 'BirdNET' : 'BirdNET · BatDetect2') + '</span>', g === 'bat' ? MODEL.bat : MODEL.bird) + '</div>' +
    (st.ex ? '<div class="note info" style="margin-top:12px">' + I('info', 18) + '<div>' + t('r.ex') + '</div></div>' : '') +
    '<div class="sec grid g2">' + charts + '</div><div class="sec grid g2">' +
    card(t('stt.top').replace('10', '5'), chipR(), barList(st.list.slice(0, 5).map((x) => ({ l: spName(x.s), s: den(x.r, b) + ' · ' + t('q.' + spQ(x.s.id)), v: x.r.n, href: '#art-' + x.s.id, lead: playBtn('sp:' + x.s.id, spName(x.s)), c: g === 'all' ? gColor(x.s.kind) : '' })), { g: g !== 'all' })) +
    card(t('d.recent'), chipR() + '<span class="grow"></span><a class="btn sm ghost" href="' + entHref(g, 'erkennungen') + '">' + t('tab.erkennungen') + I('chevron-right', 16) + '</a>', '<div class="lst">' + detsIn(b, { g }).slice(0, 6).map(detLi).join('') + '</div>') + '</div>';
};
function galHtml(g, b) {
  const q = norm(ST.arten.q), list = pool(g).map((s) => ({ s, r: spStat(s, b) })).filter((x) => !q || norm(spName(x.s) + ' ' + x.s.sci + ' ' + x.s.de + ' ' + x.s.en).includes(q));
  const so = ST.arten.sort; list.sort((a, c) => (so === 'name' ? spName(a.s).localeCompare(spName(c.s), loc()) : so === 'last' ? c.s.lastHeard - a.s.lastHeard : so === 'first' ? c.s.firstSeen - a.s.firstSeen : c.r.n - a.r.n));
  if (!list.length) return empty('search', t('sp.none'), '');
  return '<div class="gal">' + list.map(({ s, r }) => '<article class="sc"><a class="art" href="#art-' + s.id + '" tabindex="-1" aria-hidden="true">' + artImg(s) + '</a>' + (s.isNew ? '<span class="tag new">' + I('star', 12) + t('ov.new') + '</span>' : '') + playBtn('sp:' + s.id, spName(s)) +
    '<div class="bd"><a href="#art-' + s.id + '" style="color:var(--text)"><b>' + esc(spName(s)) + '</b></a><i>' + esc(s.sci) + '</i><span class="n"><span class="mono">' + F.n(r.n) + '</span> ' + tn('u.det', r.n) + '</span><span class="xs muted">' + den(r, b) + '</span><span class="row" style="gap:6px">' + qBadge(spQ(s.id)) + '<span class="tag">' + t('sp.' + s.status) + '</span></span></div></article>').join('') + '</div>';
}
ENT.arten = (g, b) => '<div class="row" style="margin-bottom:14px"><label class="sr" for="ar-q">' + t('f.search') + '</label><input class="fld w-m" id="ar-q" type="search" placeholder="' + esc(t('f.search')) + '" value="' + esc(ST.arten.q) + '" data-in="artenQ" autocomplete="off">' +
  '<label class="sr" for="ar-sort">' + t('f.sort') + '</label><select class="fld" id="ar-sort" data-ch="artenSort">' + ['count', 'name', 'last', 'first'].map((k) => '<option value="' + k + '"' + (ST.arten.sort === k ? ' selected' : '') + '>' + t('f.sort') + ': ' + t('sort.' + k) + '</option>').join('') + '</select><span class="grow"></span>' + chipR() + '</div><div id="gal">' + galHtml(g, b) + '</div>';
function detFilters(g) {
  const f = ST.det, opt = (v, l, cur) => '<option value="' + v + '"' + (cur === v ? ' selected' : '') + '>' + esc(l) + '</option>';
  return '<div class="row" style="gap:10px 12px;align-items:flex-end">' +
    '<div><label class="lbl" for="df-sp">' + t('col.species') + '</label><select class="fld" id="df-sp" data-ch="df" data-k="sp">' + opt('', t('f.allspecies'), f.sp) + pool(g).map((s) => opt(s.id, spName(s), f.sp)).join('') + '</select></div>' +
    '<div><label class="lbl" for="df-mic">' + t('col.mic') + '</label><select class="fld" id="df-mic" data-ch="df" data-k="mic">' + opt('', t('f.allmics'), f.mic) + MICS.map((m) => opt(m.id, m.name, f.mic)).join('') + '</select></div>' +
    '<div><label class="lbl" for="df-min">' + t('f.minconf') + ' <output class="mono" id="df-min-o" for="df-min">' + F.pct(f.min) + '</output></label><input type="range" id="df-min" min="0.5" max="0.99" step="0.01" value="' + f.min + '" data-in="dfMin"></div>' +
    '<div><label class="lbl" for="df-q">' + t('q.label') + '</label><select class="fld" id="df-q" data-ch="df" data-k="q">' + opt('', t('f.allq'), f.q) + ['roh', 'kal', 'ver'].map((k) => opt(k, t('q.' + k), f.q)).join('') + '</select></div>' +
    '<div><label class="lbl" for="df-rv">' + t('f.review') + '</label><select class="fld" id="df-rv" data-ch="df" data-k="rv">' + opt('', t('f.allr'), f.rv) + [['none', 'rv.none'], ['ok', 'rv.ok'], ['false', 'rv.false'], ['other', 'rv.other']].map((k) => opt(k[0], t(k[1]), f.rv)).join('') + '</select></div>' +
    '<button type="button" class="btn ghost sm" data-act="dfReset">' + t('f.reset') + '</button></div>';
}
const curDets = () => { const f = ST.det; return detsIn(RB(), { g: ST.group, sp: f.sp, mic: f.mic, min: f.min, q: f.q, rv: f.rv }); };
function dlistHtml() {
  const list = curDets(), shown = list.slice(0, ST.det.shown), tot = grpStat(ST.group).n;
  return '<div class="row" style="margin:12px 0 8px"><span class="small">' + t('den.shown', { a: F.n(shown.length), b: F.n(Math.max(tot, list.length)) }) + '</span><span class="xs muted">' + t('den.mock') + '</span></div>' +
    (shown.length ? '<div class="card" style="' + (WIDE ? '' : 'padding:0 12px') + '">' + detList(shown) + '</div>' + (list.length > shown.length ? '<div class="row" style="justify-content:center;margin-top:12px"><button type="button" class="btn" data-act="detMore">' + t('b.more') + '</button></div>' : '') : empty('filter', t('pal.none'), '', '<button type="button" class="btn sm" data-act="dfReset">' + t('f.reset') + '</button>'));
}
ENT.erkennungen = (g) => {
  const nf = ['sp', 'mic', 'q', 'rv'].filter((k) => ST.det[k]).length + (ST.det.min !== 0.65 ? 1 : 0);
  return (WIDE ? '<div class="card pad">' + detFilters(g) + '</div>' : '') + '<div class="row" style="margin-top:12px">' + (WIDE ? '' : '<button type="button" class="btn" data-act="dfSheet" aria-haspopup="dialog">' + I('filter', 16) + t('b.filter') + (nf ? ' · ' + nf : '') + '</button>') +
    chipR() + '<span class="grow"></span><span id="newbanner"></span><button type="button" class="btn" data-act="export">' + I('share', 16) + t('b.export') + '</button></div><div id="dlist">' + dlistHtml() + '</div>';
};
ENT.statistik = (g, b) => {
  const ds = [...new Set(cellsIn(b).map((c) => c[0]))].sort(), sp = pool(g), rows = (b.ex ? [0, 1, 2, 3, 4, 5, 6] : ds);
  const mat = rows.map((d) => Array.from({ length: 24 }, (_, h) => sum(sp.map((s) => s.hourly[d][h]))));
  const top = sp.map((s) => ({ s, r: spStat(s, b) })).sort((a, c) => c.r.n - a.r.n).slice(0, 10);
  const div = [0, 1, 2, 3, 4, 5, 6].map((d) => sp.filter((s) => sum(s.hourly[d]) > 0).length);
  const recH = [0, 1, 2, 3, 4, 5, 6].map((d) => (d === 6 ? hourF(S.now()) : 24) * MICS.length - (d === 3 ? (4 / 60) * MICS.length : 0));
  const eff = [0, 1, 2, 3, 4, 5, 6].map((d) => Math.round((sum(sp.map((s) => sum(s.hourly[d]))) / Math.max(1, recH[d])) * 10) / 10);
  const lbl = S.stats.daysLabel.map((x) => x.slice(0, 2)), dl = (d) => F.day(DATA0 + d * D);
  const cov = MICS.map((m) => '<tr><th scope="row" style="text-transform:none;letter-spacing:0;font-size:14px;color:var(--text);position:static">' + esc(m.name) + '</th>' + [0, 1, 2, 3, 4, 5, 6].map((d) => { let gap = d === 3 ? 240 : 0; if (m.id === 'mic-terrasse' && d === dIdx(GAPS['mic-terrasse'][0][0])) gap += 38; if (OFFAT[m.id] && d === 6) gap += (S.now() - OFFAT[m.id]) / 1000; const tot = (d === 6 ? hourF(S.now()) : 24) * 3600, v = clamp(1 - gap / tot, 0, 1); return '<td class="mono r" style="' + (v < 0.99 ? 'color:var(--warn)' : '') + '">' + F.pct(v, 1) + '</td>'; }).join('') + '</tr>').join('');
  return (b.ex ? '<div class="note info" style="margin-bottom:12px">' + I('info', 18) + '<div>' + t('r.ex') + ' · ' + t('stt.pattern') + '</div></div>' : '') +
    '<div class="grid g2">' + card(t('stt.heat'), chipR(), heatSeq(mat, rows.map(dl), { cell: 22 })) + card(t('stt.top'), chipR(), barList(top.map((x) => ({ l: spName(x.s), s: den(x.r, b), v: x.r.n, href: '#art-' + x.s.id, c: g === 'all' ? gColor(x.s.kind) : '' })), { g: g !== 'all' })) +
    card(t('stt.div'), '<span class="chip rng">' + I('calendar', 13) + t('r.7t') + '</span>', V.bars({ values: div, labels: lbl, color: g === 'all' ? 'var(--text-muted)' : 'var(--g-base)', highlight: 6, h: 170, label: t('stt.div') })) +
    card(t('stt.effort'), '<span class="chip rng">' + I('calendar', 13) + t('r.7t') + '</span>', V.bars({ values: eff, labels: lbl, color: g === 'all' ? 'var(--text-muted)' : 'var(--g-base)', highlight: 6, h: 170, label: t('stt.effort') }) + '<p class="xs muted" style="margin-top:6px">' + t('stt.effortS') + ': ' + F.n(sum(recH), 0) + ' h</p>') + '</div>' +
    '<div class="sec">' + card(t('stt.cov'), '<span class="chip rng">' + I('calendar', 13) + t('r.7t') + '</span>', '<div class="tbl-w"><table class="tbl"><thead><tr><th scope="col">' + t('col.mic') + '</th>' + [0, 1, 2, 3, 4, 5, 6].map((d) => '<th scope="col" class="r">' + esc(lbl[d]) + '</th>').join('') + '</tr></thead><tbody>' + cov + '</tbody></table></div>') + '</div>';
};
ENT.morgenchor = (g, b) => {
  const ch = chorusRows(b), today = chorusRows({ k: 'heute', t0: dayStart(S.now()), t1: S.now(), short: true });
  return '<div class="grid g2" style="grid-template-columns:minmax(0,2fr) minmax(0,1fr)">' + card(t('ch.title'), chipR(), '<p class="xs muted">' + esc(ch.label) + '</p>' + chorusSvg(ch.rows)) +
    card(t('ch.today'), '<span class="chip rng">' + I('calendar', 13) + t('r.heute') + '</span>', '<div class="lst">' + today.rows.slice(0, 10).map((r) => '<div class="li">' + playBtn('sp:' + r.s.id, spName(r.s)) + '<div class="tx"><b>' + esc(spName(r.s)) + '</b><span class="mono">' + F.time(r.t) + ' · ' + (r.rel < 0 ? t('ch.before', { n: -r.rel }) : t('ch.after', { n: r.rel })) + '</span></div></div>').join('') + '</div>') + '</div>';
};
ENT.zug = (g, b) => {
  const birds = pool('bird').slice().sort((a, c) => a.firstSeen - c.firstSeen), t0 = Date.parse('2026-05-01T00:00:00+02:00'), t1 = S.now(), w = 680, L0 = 170, rh = 26, h = 30 + birds.length * rh;
  const X = (ts) => L0 + ((ts - t0) / (t1 - t0)) * (w - L0 - 20); let gs = '';
  for (let ts = t0; ts < t1; ts += 7 * D) gs += '<line x1="' + X(ts) + '" x2="' + X(ts) + '" y1="20" y2="' + h + '" style="stroke:var(--line)"/><text x="' + X(ts) + '" y="13" text-anchor="middle" style="font:11px var(--font-data);fill:var(--text-muted)">' + esc(F.dm(ts)) + '</text>';
  birds.forEach((s, i) => { const y = 30 + i * rh, mig = MIGRANT.has(s.id); gs += '<text x="' + (L0 - 12) + '" y="' + (y + 4) + '" text-anchor="end" style="font:13px var(--font);fill:var(--text)">' + esc(spName(s)) + '</text><circle cx="' + X(s.firstSeen) + '" cy="' + y + '" r="6" style="fill:' + (mig ? 'var(--g-base)' : 'var(--surface-1)') + ';stroke:var(--g-base);stroke-width:2"/>'; });
  return '<div class="grid g2" style="grid-template-columns:minmax(0,2fr) minmax(0,1fr)">' + card(t('zug.arrival'), '<span class="chip rng">' + I('calendar', 13) + t('r.saisonL') + '</span>', '<svg viewBox="0 0 ' + w + ' ' + (h + 6) + '" role="img" aria-label="' + esc(t('zug.arrival')) + '" style="width:100%;height:auto;display:block">' + gs + '</svg><div class="legend" style="margin-top:6px"><span class="sq" style="background:var(--g-base)"></span>' + t('zug.migrant') + ' <span class="sq" style="border:2px solid var(--g-base)"></span>' + t('zug.resident') + '</div>') +
    '<div class="stack">' + card(t('zug.newPerWeek'), '<span class="chip ex">' + t('us.example') + '</span>', V.bars({ values: S.stats.newSpeciesTimeline.map((x) => x.n), labels: S.stats.newSpeciesTimeline.map((x) => x.date), color: 'var(--g-base)', highlight: 6, h: 160, label: t('zug.newPerWeek') })) +
    card(t('zug.song'), '<span class="chip rng">' + I('calendar', 13) + t('r.7t') + '</span>', V.bars({ values: S.stats.dailyBirds, labels: S.stats.daysLabel.map((x) => x.slice(0, 2)), color: 'var(--g-base)', highlight: 6, h: 150, label: t('zug.song') })) +
    '<div class="note">' + I('info', 18) + '<div>' + deo('Ein Saisonvergleich braucht Daten aus einem ganzen Jahr. Zugzeiten und Wochenwerte sind hier Beispielwerte.') + '</div></div></div></div>';
};
const usOn = () => { const m = micOf('mic-nord'); return micRecording(m); };
function usEmpty() {
  return '<div class="empty photo"><img src="' + window.SILVA_IMG.eiche + '" alt=""><div class="stack" style="gap:8px"><h3>' + t('us.emptyT') + '</h3><p>' + deo('Fledermäuse rufen zwischen 18 und 110 kHz. Dafür braucht die Station ein Mikrofon mit mindestens 192 kHz Abtastrate, zum Beispiel das Dodotronic Ultramic. „Garten Nord“ kann das, ist aber gerade ausgeschaltet.') + '</p><div><button type="button" class="btn pri" data-act="micOn" data-id="mic-nord">' + I('mic', 16) + t('us.emptyB') + '</button></div></div></div>';
}
ENT.ultraschall = (g, b) => {
  if (!usOn()) return usEmpty();
  const bats = pool('bat'), w = 680, L0 = 190, rh = 34, h = 34 + bats.length * rh, X = (k) => L0 + ((k - 10) / 90) * (w - L0 - 20); let gs = '';
  for (let k = 10; k <= 100; k += 10) gs += '<line x1="' + X(k) + '" x2="' + X(k) + '" y1="22" y2="' + h + '" style="stroke:var(--line)"/><text x="' + X(k) + '" y="14" text-anchor="middle" style="font:11px var(--font-data);fill:var(--text-muted)">' + k + '</text>';
  bats.forEach((s, i) => {
    const y = 36 + i * rh, sd = (s.bandKHz[1] - s.bandKHz[0]) / 4; let pts = '';
    for (let k = s.bandKHz[0] - 6; k <= s.bandKHz[1] + 6; k += 1) { const v = Math.exp(-((k - s.peakKHz) ** 2) / (2 * sd * sd)); pts += X(clamp(k, 10, 100)).toFixed(1) + ',' + (y + 8 - v * 22).toFixed(1) + ' '; }
    gs += '<text x="' + (L0 - 12) + '" y="' + (y + 4) + '" text-anchor="end" style="font:13px var(--font);fill:var(--text)">' + esc(spName(s)) + '</text>' +
      '<rect x="' + X(s.bandKHz[0]) + '" y="' + (y + 8) + '" width="' + (X(s.bandKHz[1]) - X(s.bandKHz[0])) + '" height="4" rx="2" style="fill:var(--g-base);fill-opacity:.4"/>' +
      '<polyline points="' + pts + '" style="fill:none;stroke:var(--g-base);stroke-width:1.6"/><line x1="' + X(s.peakKHz) + '" x2="' + X(s.peakKHz) + '" y1="' + (y - 16) + '" y2="' + (y + 12) + '" style="stroke:var(--text);stroke-width:1.5"/>' +
      '<text x="' + (X(s.peakKHz) + 6) + '" y="' + (y - 6) + '" style="font:11px var(--font-data);fill:var(--text-muted)">' + s.peakKHz + '</text>';
  });
  const sel = byId(ST.usSp || 'pipistrellus-pipistrellus');
  const types = bats.map((s) => { const n = spStat(s, b).n, buzz = Math.round(n * (s.id.startsWith('pipistrellus') ? 0.12 : 0.06)), soc = Math.round(n * (s.id === 'pipistrellus-nathusii' ? 0.09 : 0.03)); return '<tr><th scope="row" style="text-transform:none;letter-spacing:0;font-size:14px;color:var(--text);position:static;font-weight:500">' + esc(spName(s)) + '</th><td class="mono r">' + F.n(n - buzz - soc) + '</td><td class="mono r">' + F.n(buzz) + '</td><td class="mono r">' + F.n(soc) + '</td></tr>'; }).join('');
  return '<div class="grid g2" style="grid-template-columns:minmax(0,3fr) minmax(0,2fr)">' + card(t('us.freq'), chipR(), '<svg viewBox="0 0 ' + w + ' ' + (h + 8) + '" role="img" aria-label="' + esc(t('us.freq')) + '" style="width:100%;height:auto;display:block">' + gs + '</svg><div class="legend" style="margin-top:6px"><span class="sq" style="background:var(--g-base);opacity:.5"></span>' + t('us.band') + ' · ' + t('us.peak') + '</div>') +
    '<div class="stack">' + card(t('tl.spec') + ' · ' + esc(spName(sel)), '<span class="grow"></span><label class="sr" for="us-sp">' + t('col.species') + '</label><select class="fld" id="us-sp" data-ch="usSp">' + bats.map((s) => '<option value="' + s.id + '"' + (s.id === sel.id ? ' selected' : '') + '>' + esc(spName(s)) + '</option>').join('') + '</select>',
      '<div class="row nw">' + playBtn('sp:' + sel.id, spName(sel)) + '<div class="grow"><div class="spec"><canvas data-sp="' + sel.id + '" data-seed="1" style="height:130px" role="img" aria-label="' + esc(t('sp.klang') + ': ' + spName(sel)) + '"></canvas><span class="ax">100 kHz</span><span class="ax b">10 kHz</span></div></div></div><div class="note info" style="margin-top:10px">' + I('info', 18) + '<div><b>' + t('d.te') + '</b> · ' + esc(t('lv.teHint')) + '</div></div>') +
    card(t('us.dur'), '', barList(bats.map((s) => ({ l: spName(s), s: s.callMs + ' ms · ' + s.bandKHz[0] + '–' + s.bandKHz[1] + ' kHz', v: s.callMs, href: '#art-' + s.id })), { g: true })) + '</div></div>' +
    '<div class="sec">' + card(t('us.types'), chipR() + '<span class="chip ex">' + t('us.example') + '</span>', '<div class="tbl-w"><table class="tbl"><thead><tr><th scope="col">' + t('col.species') + '</th><th scope="col" class="r">' + t('us.search') + '</th><th scope="col" class="r">' + t('us.buzz') + '</th><th scope="col" class="r">' + t('us.social') + '</th></tr></thead><tbody>' + types + '</tbody></table></div>') + '</div>';
};
ENT.nachtaktivitaet = (g, b) => {
  const ss = S.station.sunsetH, bins = 11, rel = (h) => { let r = h + 0.5 - ss; if (r < -12) r += 24; if (r > 12) r -= 24; return r; };
  const ds = [...new Set(cellsIn(b).map((c) => c[0]))];
  const prof = (s) => { const a = new Array(bins).fill(0); ds.forEach((d) => s.hourly[d].forEach((v, h) => { const i = Math.floor(rel(h)) + 2; if (i >= 0 && i < bins) a[i] += v; })); return a; };
  const labels = Array.from({ length: bins }, (_, i) => (i - 2 > 0 ? '+' : i - 2 < 0 ? '−' : '') + Math.abs(i - 2));
  const all = pool('bat').map(prof), tot = all[0].map((_, i) => sum(all.map((a) => a[i]))), srRel = S.station.sunriseH + 24 - ss;
  if (!ds.length || sum(tot) === 0) return empty('moon', t('g.empty'), '');
  return '<div class="grid g2">' + card(t('na.title') + ' · ' + t('na.sum'), chipR(), V.bars({ values: tot, labels, color: 'var(--g-base)', h: 190, label: t('na.title') }) + '<p class="xs muted" style="margin-top:6px">' + t('na.axis') + ' · ' + t('ov.sunset') + ' ' + S.station.sunset + ' = 0 · ' + t('ov.sunrise') + ' ≈ +' + F.n(srRel, 1) + '</p>') +
    card(t('tab.nacht'), chipR(), '<div class="lst">' + pool('bat').map((s, i) => '<div class="li" style="min-height:52px">' + playBtn('sp:' + s.id, spName(s)) + '<div class="tx"><a href="#art-' + s.id + '" style="color:var(--text)"><b>' + esc(spName(s)) + '</b></a><span>' + t('g.median') + ' ' + (function () { const a = all[i], tt = sum(a); let acc = 0; for (let k = 0; k < bins; k++) { acc += a[k]; if (acc >= tt / 2) return (k - 2 >= 0 ? '+' : '−') + Math.abs(k - 2) + ' h'; } return '–'; })() + '</span></div><div style="width:120px">' + V.spark(all[i], { color: 'var(--g-base)', w: 120, h: 28, last: false }) + '</div></div>').join('') + '</div>') + '</div>';
};

/* Artporträt: own time (totals since start), activity by hour as clock time or relative to sunrise/sunset */
VIEWS.art = {
  title: () => spName(byId(ST.route.id)),
  back: () => ({ href: entHref(null, 'arten'), label: t('tab.arten') }),
  render() {
    const s = byId(ST.route.id), bat = s.kind === 'bat', hrs = Array.from({ length: 24 }, (_, h) => sum(s.hourly.map((row) => row[h]))), anchor = bat ? S.station.sunsetH : S.station.sunriseH;
    let vals = hrs, labels = hrs.map((_, h) => String(h).padStart(2, '0')), hl = parts(S.now()).h;
    if (ST.port.rel) { const a0 = Math.round(anchor) - 6; vals = labels.map((_, i) => hrs[(a0 + i + 48) % 24]); labels = vals.map((_, i) => { const r = i - 6; return r === 0 ? (bat ? 'SU' : 'SA') : (r > 0 ? '+' : '−') + Math.abs(r); }); hl = 6; }
    const best = ALLD().filter((d) => d.species === s.id).sort((a, c) => c.conf - a.conf).slice(0, 3), m = !modOn(bat ? 'batdetect' : 'birdnet');
    return '<div class="page" data-g="' + s.kind + '">' + (WIDE ? '<div class="row" style="margin-bottom:14px"><a class="btn sm ghost" href="' + entHref(null, 'arten') + '">' + I('chevron-left', 16) + t('tab.arten') + '</a></div>' : '') +
      '<div class="portrait"><div class="p-art">' + artImg(s) + '</div><div class="stack"><div class="names"><span class="eyebrow">' + t('g.' + s.kind) + ' · ' + esc(fam(s)) + '</span><h1' + (WIDE ? '' : ' class="lt" style="margin:4px 0 2px"') + '>' + esc(spName(s)) + '</h1><div class="sci">' + esc(s.sci) + '</div></div>' +
      '<div class="row">' + playBtn('sp:' + s.id, spName(s), 'lg') + '<span class="small">' + t('sp.callBtn') + '</span><span class="grow"></span>' + qBadge(spQ(s.id)) + '<span class="tag">' + t('sp.' + s.status) + '</span>' + (s.isNew ? '<span class="tag new">' + I('star', 12) + t('ov.new') + '</span>' : '') + '</div>' +
      (s.protected ? '<div class="note">' + I('shield', 18) + '<div>' + t('sp.prot') + '</div></div>' : '') + (m ? '<div class="note warn">' + I('power', 18) + '<div>' + esc(t('set.modOff', { m: t('g.' + s.kind) })) + '</div></div>' : '') +
      '<p style="margin:0">' + (L === 'de' ? esc(s.desc) : '<span lang="de">' + esc(s.desc) + '</span><br><span class="deonly">' + t('sp.descDe') + '</span>') + '</p>' +
      '<div class="card pad"><div class="row" style="margin-bottom:8px"><span class="eyebrow grow">' + t('sp.total') + '</span>' + chipOwn() + '</div><dl class="kv"><dt>' + t('sp.total') + '</dt><dd class="mono">' + F.n(s.total) + ' ' + tn('u.det', s.total) + '</dd><dt>' + t('sp.first') + '</dt><dd class="mono">' + esc(F.date(s.firstSeen)) + ', ' + F.time(s.firstSeen) + '</dd><dt>' + t('sp.last') + '</dt><dd>' + F.dt(s.lastHeard) + ' · ' + F.ago(s.lastHeard) + '</dd><dt>' + t('sp.conf') + '</dt><dd>' + confHtml(s.avgConf) + '</dd><dt>' + t('col.model') + '</dt><dd class="mono small">' + MODEL[s.kind] + '</dd></dl></div></div></div>' +
      '<div class="sec">' + card(t('sp.activity'), '<span class="chip now">' + t('sp.allDays') + '</span><span class="grow"></span><div class="seg sm" role="group" aria-label="' + t('sp.activity') + '"><button type="button" data-act="portRel" data-v="0" aria-pressed="' + !ST.port.rel + '">' + t('sp.clock') + '</button><button type="button" data-act="portRel" data-v="1" aria-pressed="' + ST.port.rel + '">' + t(bat ? 'sp.relSS' : 'sp.relSR') + '</button></div>',
        V.bars({ values: vals, labels, color: 'var(--g-base)', highlight: hl, every: 3, h: 180, label: t('sp.activity') })) + '</div>' +
      '<div class="sec">' + card(t('sp.best'), '<span class="chip rng">' + I('calendar', 13) + '26 h</span>', best.length ? '<div class="grid g3">' + best.map((d) => '<div class="stack" style="gap:8px">' + specBox(d, { ctx: false, h: 96 }) + '<div class="row nw">' + playBtn(d.id, spName(s)) + '<div class="grow"><div class="mono small">' + F.dt(d.t) + '</div><div class="xs muted">' + esc(micOf(d.mic).name) + '</div></div>' + confHtml(d.conf) + '</div><button type="button" class="btn sm ghost" data-act="selDet" data-id="' + d.id + '">' + t('b.details') + '</button></div>').join('') + '</div>' : empty('info', t('sp.nobest'), '')) + '</div>' +
      '<div class="sec">' + card(t('sp.source'), '', '<dl class="kv small"><dt>' + t('sp.descDe').split(' ')[0] + '</dt><dd>' + deo('Silvasonic-Redaktion nach Südbeck et al. (2005) und Dietz et al. (2016); CC BY-SA 4.0 (Beispielangabe)') + '</dd><dt>' + t('sp.family') + '</dt><dd>' + (bat ? 'EUROBATS · Dietz et al.' : 'IOC World Bird List 14.2') + '</dd><dt>' + t('sp.photo') + '</dt><dd>' + (s.photo ? 'Kyell Jensen Baumpflege' : t('sp.klang') + ' · ' + MODEL[s.kind]) + '</dd></dl>') + '</div></div>';
  },
};

/* Zeitleiste: lanes per microphone, bird and bat density, temperature, sun, warnings */
const binStep = (b) => { const sp = (b.end || b.t1) - b.t0; return sp <= 26 * H ? 15 * 60e3 : sp <= 8 * D ? H : D; };
const modK = (k) => (k === 'bird' ? modOn('birdnet') : modOn('batdetect'));
function density(kind, b, step) {
  const t1 = b.end || b.t1, n = Math.max(1, Math.ceil((t1 - b.t0) / step)), a = new Array(n).fill(0), now = S.now(), grp = kind === 'bat' ? S.bats : S.birds;
  if (!modK(kind)) return a;
  if (step < H) ALLD().forEach((d) => { if (d.kind === kind && d.t >= b.t0 && d.t < t1) a[Math.floor((d.t - b.t0) / step)]++; });
  else if (step === H) for (let i = 0; i < n; i++) { const ts = b.t0 + i * H, di = dIdx(ts), h = parts(ts).h; if (di >= 0 && di <= 6 && ts <= now) a[i] = sum(grp.map((s) => s.hourly[di][h])); }
  else { const tot = dayBins(kind); for (let i = 0; i < n; i++) { const ts = b.t0 + i * D; if (ts > now) continue; const di = dIdx(ts); if (di >= 0 && di <= 6) a[i] = tot[di]; else { const r = S.rng(Math.floor(ts / D) + (kind === 'bat' ? 7 : 0)), se = 0.5 + 0.5 * clamp((ts - SEASON0) / (DATA0 - SEASON0), 0, 1); a[i] = Math.round(tot[i % 6] * se * (kind === 'bat' ? se : 1) * (0.8 + r() * 0.4)); } } }
  return a;
}
function axisHtml(b, h) {
  const t0 = b.t0, t1 = b.end || b.t1, W = t1 - t0, out = [], add = (ts, lbl, cls) => { if (ts >= t0 && ts <= t1) out.push('<span class="' + (cls || '') + '" style="left:' + clamp(((ts - t0) / W) * 100, 2, 97) + '%">' + lbl + '</span>'); };
  if (W <= 26 * H) { for (let ts = dayStart(t0); ts <= t1; ts += 3 * H) add(ts, parts(ts).h === 0 ? esc(F.wd(ts)) : String(parts(ts).h).padStart(2, '0')); if (h > 30) for (let d = dayStart(t0); d <= t1; d += D) { add(d + S.station.sunriseH * H, I('sun', 11) + S.station.sunrise, 'sun'); add(d + S.station.sunsetH * H, I('moon', 11) + S.station.sunset, 'sun'); } }
  else if (W <= 8 * D) for (let d = dayStart(t0); d <= t1; d += D) add(d + 12 * H, esc(F.day(d)));
  else for (let ts = dayStart(t0); ts <= t1; ts += 7 * D) add(ts, esc(F.dm(ts)));
  return '<div class="lane-ax" style="height:' + h + 'px">' + out.join('') + '</div>';
}
function nightBg(b, total) {
  const t0 = b.t0, t1 = b.end || b.t1, W = t1 - t0, x = (ts) => (((ts - t0) / W) * 1000).toFixed(2); let g = '';
  if (W <= 8 * D) for (let d = dayStart(t0) - D; d < t1; d += D) { const a = Math.max(t0, d + S.station.sunsetH * H), c = Math.min(t1, d + D + S.station.sunriseH * H); if (c > a) g += '<rect x="' + x(a) + '" y="0" width="' + (x(c) - x(a)).toFixed(2) + '" height="' + total + '" style="fill:var(--surface-2)"/>'; }
  return '<svg class="lane-bg" viewBox="0 0 1000 ' + total + '" preserveAspectRatio="none" aria-hidden="true">' + g + '</svg>';
}
function barsLane(a, h, color) {
  const mx = Math.max(4, Math.max.apply(null, a)), bw = 1000 / a.length; let g = '';
  a.forEach((v, i) => { if (!v) return; const bh = Math.max(1.5, (v / mx) * (h - 4)); g += '<rect x="' + (i * bw + bw * 0.08).toFixed(2) + '" y="' + (h - bh).toFixed(1) + '" width="' + Math.max(0.8, bw * 0.84).toFixed(2) + '" height="' + bh.toFixed(1) + '"/>'; });
  return '<svg class="trk" viewBox="0 0 1000 ' + h + '" preserveAspectRatio="none" style="height:' + h + 'px;fill:' + color + '" aria-hidden="true">' + g + '</svg>';
}
function micGaps(m) { const g = (GAPS[m.id] || []).map((x) => ({ a: x[0], b: x[1], k: 'bad', txt: t('ev.watchdog', { mic: m.name, s: Math.round((x[1] - x[0]) / 1000) }) })); g.push({ a: UPDATE_GAP[0], b: UPDATE_GAP[1], k: 'warn', txt: t('ev.update', { m: 4 }) }); if (OFFAT[m.id]) g.push({ a: OFFAT[m.id], b: S.now(), k: 'off', txt: t('ev.micoff', { mic: m.name }) }); return g; }
function micLane(m, b, h) {
  const t0 = b.t0, t1 = b.end || b.t1, W = t1 - t0, x = (ts) => ((ts - t0) / W) * 1000, to = Math.min(t1, S.now()); let g = '';
  if (to > t0) g += '<rect x="0" y="2" width="' + x(to).toFixed(2) + '" height="' + (h - 4) + '" rx="2" style="fill:var(--line-strong);fill-opacity:.55"/>';
  micGaps(m).forEach((gp) => { const a = Math.max(t0, gp.a), c = Math.min(t1, gp.b); if (c < a) return; g += '<rect x="' + x(a).toFixed(2) + '" y="0" width="' + Math.max(2.5, x(c) - x(a)).toFixed(2) + '" height="' + h + '" style="fill:' + (gp.k === 'bad' ? 'var(--bad)' : gp.k === 'warn' ? 'var(--warn-fill)' : 'var(--surface-1)') + '"><title>' + esc(gp.txt) + '</title></rect>'; });
  return '<svg class="trk" viewBox="0 0 1000 ' + h + '" preserveAspectRatio="none" style="height:' + h + 'px" role="img" aria-label="' + esc(m.name) + '">' + g + '</svg>';
}
function tempLane(b, h) {
  const t0 = b.t0, t1 = Math.min(b.end || b.t1, S.now()), W = (b.end || b.t1) - t0, n = 160, pts = []; for (let i = 0; i <= n; i++) { const ts = t0 + ((t1 - t0) * i) / n; pts.push([ts, tempAt(ts)]); }
  const vs = pts.map((p) => p[1]), mn = Math.min.apply(null, vs) - 0.5, mx = Math.max.apply(null, vs) + 0.5, y = (v) => 3 + (1 - (v - mn) / (mx - mn)) * (h - 6);
  return { svg: '<svg class="trk" viewBox="0 0 1000 ' + h + '" preserveAspectRatio="none" style="height:' + h + 'px" aria-hidden="true"><path d="' + pts.map((p, i) => (i ? 'L' : 'M') + (((p[0] - t0) / W) * 1000).toFixed(1) + ' ' + y(p[1]).toFixed(1)).join('') + '" style="fill:none;stroke:var(--text-muted);stroke-width:1.6;vector-effect:non-scaling-stroke"/></svg>', sub: F.n(Math.min.apply(null, vs), 0) + '–' + F.n(Math.max.apply(null, vs), 0) + ' °C' };
}
let EVS = [];
function tlEvents(b) {
  const ev = []; WARN.forEach((w) => ev.push({ t: w.t, ic: w.level === 'warn' ? 'warning' : 'info', k: w.level, txt: warnText(w) }));
  S.storage.events.forEach((e) => ev.push({ t: e.t, ic: 'trash', k: 'info', txt: t('ev.cleanup', { lvl: t(e.level === 'Normal' ? 'lvl.normal' : 'lvl.precaution'), files: F.n(e.files), gb: F.n(e.gb, 1) }) }));
  MICS.forEach((m) => micGaps(m).filter((g) => g.k === 'bad').forEach((g) => ev.push({ t: g.a, ic: 'refresh', k: 'bad', txt: g.txt })));
  ev.push({ t: UPDATE_GAP[0], ic: 'download', k: 'warn', txt: t('ev.update', { m: 4 }) });
  S.sync.history.filter((h) => !h.ok).forEach((h) => ev.push({ t: h.t, ic: 'cloud', k: 'bad', txt: t('al.sync_fail', { err: t('err.webdav_timeout') }) }));
  Object.keys(OFFAT).forEach((id) => ev.push({ t: OFFAT[id], ic: 'mic-off', k: 'warn', txt: t('ev.micoff', { mic: micOf(id).name }) }));
  return ev.filter((e) => e.t >= b.t0 && e.t <= (b.end || b.t1)).sort((a, c) => a.t - c.t);
}
function lanesHtml(b, o) {
  o = o || {}; const mini = !!o.mini, step = binStep(b), rows = [], W = (b.end || b.t1) - b.t0;
  rows.push({ l: '', h: mini ? 22 : 40, html: axisHtml(b, mini ? 22 : 40) });
  MICS.forEach((m) => rows.push({ l: m.name, ic: 'mic', h: mini ? 14 : 16, html: micLane(m, b, mini ? 14 : 16) }));
  ['bird', 'bat'].filter(modK).forEach((k) => { const a = density(k, b, step); rows.push({ l: t('tl.' + k), ic: k, h: mini ? 28 : 42, html: barsLane(a, mini ? 28 : 42, gColor(k)), sub: 'max ' + F.n(Math.max.apply(null, a)) }); });
  if (modOn('weather') && !mini) { const tl = tempLane(b, 34); rows.push({ l: t('tl.temp'), ic: 'thermo', h: 34, html: tl.svg, sub: tl.sub }); }
  if (!mini) { EVS = tlEvents(b); rows.push({ l: t('tl.warn'), ic: 'warning', h: 28, html: '<div style="position:relative;height:28px">' + EVS.map((e, i) => '<button type="button" class="tl-ev ' + e.k + '" style="left:' + ((e.t - b.t0) / W) * 100 + '%" data-act="tlEv" data-i="' + i + '" aria-label="' + esc(F.dt(e.t) + ': ' + e.txt) + '" title="' + esc(F.dt(e.t) + ': ' + e.txt) + '">' + I(e.ic, 13) + '</button>').join('') + '</div>' }); }
  const total = sum(rows.map((r) => r.h)), nowP = ((Math.min(S.now(), b.end || b.t1) - b.t0) / W) * 100;
  return '<div class="lane-w"' + (mini ? ' style="grid-template-columns:108px minmax(0,1fr)"' : '') + '><div class="lane-l">' + rows.map((r) => '<div style="height:' + r.h + 'px">' + (r.ic ? I(r.ic, 12) : '') + '<span class="ell">' + esc(r.l) + '</span>' + (r.sub && !mini ? '<small>' + esc(r.sub) + '</small>' : '') + '</div>').join('') + '</div>' +
    '<div class="lane-p"' + (mini ? '' : ' id="tl-plot" tabindex="0" role="group" aria-roledescription="' + esc(t('nav.zeitleiste')) + '" aria-label="' + esc(t('tl.hint')) + '"') + '>' + nightBg(b, total) + '<div class="rows">' + rows.map((r) => '<div style="height:' + r.h + 'px">' + r.html + '</div>').join('') + '</div><div class="lane-now" style="left:' + nowP + '%"></div>' +
    (mini ? '' : '<div class="tl-veil a"></div><div class="tl-veil b"></div><div class="tl-sel" id="tl-sel"></div>') + '</div></div>' +
    '<div class="legend" style="margin-top:8px;flex-wrap:wrap"><span class="sq" style="background:var(--line-strong)"></span>' + t('tl.rec') + ' <span class="sq" style="background:var(--bad)"></span>' + t('tl.gap') + ' <span class="sq" style="background:var(--warn-fill)"></span>Update <span class="sq" style="background:var(--surface-2);border:1px solid var(--line)"></span>' + t('ph.night') + (b.ex ? ' <span class="chip ex">' + t('r.ex').split(',')[0] + '</span>' : '') + '</div>';
}
function tlWinFix() {
  const b = RB(), t0 = b.t0, t1 = b.end || b.t1, key = b.k + '|' + Math.round(b.t0 / 60e3);
  if (ST.tl.key !== key) { ST.tl.key = key; const span = b.short ? 2 * H : t1 - t0 <= 8 * D ? D : 7 * D; ST.tl.w1 = Math.min(S.now(), t1); ST.tl.w0 = Math.max(t0, ST.tl.w1 - span); }
  ST.tl.w0 = clamp(ST.tl.w0, t0, t1 - 5 * 60e3); ST.tl.w1 = clamp(ST.tl.w1, ST.tl.w0 + 5 * 60e3, t1);
}
const winText = () => F.dt(ST.tl.w0) + ' – ' + F.dt(ST.tl.w1) + ' · ' + F.dur(ST.tl.w1 - ST.tl.w0);
function placeSel() {
  const b = RB(), W = (b.end || b.t1) - b.t0, pl = $('#tl-plot'); if (!pl) return; const p0 = ((ST.tl.w0 - b.t0) / W) * 100, p1 = ((ST.tl.w1 - b.t0) / W) * 100, s = $('#tl-sel');
  s.style.left = p0 + '%'; s.style.width = Math.max(0.4, p1 - p0) + '%'; const va = $('.tl-veil.a', pl), vb = $('.tl-veil.b', pl); va.style.left = '0'; va.style.width = p0 + '%'; vb.style.left = p1 + '%'; vb.style.width = Math.max(0, 100 - p1) + '%';
  const wt = $('#tl-win'); if (wt) wt.textContent = winText();
}
const dockList = () => ALLD().filter((d) => d.t >= ST.tl.w0 && d.t <= ST.tl.w1 && modK(d.kind));
function dockHtml() {
  const list = dockList(), sel = (ST.sel && ST.sel.t === 'det' && list.find((d) => d.id === ST.sel.id)) || list[0];
  const same = sel ? list.filter((d) => d.kind === sel.kind).slice(0, 8) : [];
  return '<div class="grid g2">' + card(t('tl.dock') + ' · ' + F.n(list.length), '', list.length ? '<div class="lst" style="max-height:380px;overflow:auto;padding-right:4px">' + list.slice(0, 60).map(detLi).join('') + '</div>' : empty('info', t('tl.nodet'), esc(t('den.mock')))) +
    card(t('tl.spec'), '', sel ? specBox(sel, { h: 150 }) + '<div class="row" style="margin:8px 0 14px">' + playBtn(sel.id, spName(byId(sel.species))) + '<span class="small"><b>' + esc(spName(byId(sel.species))) + '</b> · ' + F.dt(sel.t) + ' · ' + esc(micOf(sel.mic).name) + '</span></div>' +
      '<div class="eyebrow" style="margin-bottom:6px">' + t('tl.window') + ': ' + F.n(same.length) + ' ' + tn('u.call', same.length) + '</div><div class="spec"><canvas data-calls="' + same.map((d) => d.species + ':' + d.seed).join(',') + '" style="height:90px" role="img" aria-label="' + esc(t('tl.spec')) + '"></canvas></div>' : empty('info', t('tl.nodet'), '')) + '</div>';
}
function tlBind() {
  const pl = $('#tl-plot'); if (!pl) return; let drag = null;
  const b = () => RB(), tAt = (cx) => { const r = pl.getBoundingClientRect(), bb = b(); return bb.t0 + clamp((cx - r.left) / r.width, 0, 1) * ((bb.end || bb.t1) - bb.t0); };
  const tol = () => { const bb = b(); return (10 * ((bb.end || bb.t1) - bb.t0)) / pl.getBoundingClientRect().width; };
  pl.addEventListener('pointerdown', (e) => { if (e.button !== 0 || e.target.closest('.tl-ev')) return; const x = tAt(e.clientX), tl = tol(); drag = { mode: Math.abs(x - ST.tl.w0) < tl ? 'l' : Math.abs(x - ST.tl.w1) < tl ? 'r' : x > ST.tl.w0 && x < ST.tl.w1 ? 'm' : 'n', x0: x, w0: ST.tl.w0, w1: ST.tl.w1, cx: e.clientX, moved: false }; try { pl.setPointerCapture(e.pointerId); } catch (er) { /* ignore */ } });
  pl.addEventListener('pointermove', (e) => {
    if (!drag) { const x = tAt(e.clientX), tl = tol(); pl.style.cursor = Math.abs(x - ST.tl.w0) < tl || Math.abs(x - ST.tl.w1) < tl ? 'ew-resize' : x > ST.tl.w0 && x < ST.tl.w1 ? 'grab' : 'crosshair'; return; }
    if (Math.abs(e.clientX - drag.cx) > 3) drag.moved = true; if (!drag.moved) return;
    const x = tAt(e.clientX), bb = b(), t1 = bb.end || bb.t1, mn = 5 * 60e3;
    if (drag.mode === 'l') ST.tl.w0 = clamp(x, bb.t0, drag.w1 - mn); else if (drag.mode === 'r') ST.tl.w1 = clamp(x, drag.w0 + mn, t1);
    else if (drag.mode === 'm') { const sp = drag.w1 - drag.w0; ST.tl.w0 = clamp(drag.w0 + x - drag.x0, bb.t0, t1 - sp); ST.tl.w1 = ST.tl.w0 + sp; }
    else { ST.tl.w0 = Math.min(drag.x0, x); ST.tl.w1 = Math.max(drag.x0 + mn, x); }
    placeSel();
  });
  const end = () => { if (!drag) return; const d = drag; drag = null; if (!d.moved) { const sp = ST.tl.w1 - ST.tl.w0, bb = b(); ST.tl.w0 = clamp(d.x0 - sp / 2, bb.t0, (bb.end || bb.t1) - sp); ST.tl.w1 = ST.tl.w0 + sp; placeSel(); } renderDock(); };
  pl.addEventListener('pointerup', end); pl.addEventListener('pointercancel', end);
  pl.addEventListener('keydown', (e) => {
    const bb = b(), t1 = bb.end || bb.t1, sp = ST.tl.w1 - ST.tl.w0; let ch = true;
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') { const dl = (e.key === 'ArrowLeft' ? -1 : 1) * sp * (e.shiftKey ? 1 : 0.2); ST.tl.w0 = clamp(ST.tl.w0 + dl, bb.t0, t1 - sp); ST.tl.w1 = ST.tl.w0 + sp; }
    else if (e.key === '+' || e.key === '=') { const c = (ST.tl.w0 + ST.tl.w1) / 2, n = Math.max(15 * 60e3, sp / 1.5); ST.tl.w0 = clamp(c - n / 2, bb.t0, t1 - n); ST.tl.w1 = ST.tl.w0 + n; }
    else if (e.key === '-') { const c = (ST.tl.w0 + ST.tl.w1) / 2, n = Math.min(t1 - bb.t0, sp * 1.5); ST.tl.w0 = clamp(c - n / 2, bb.t0, t1 - n); ST.tl.w1 = ST.tl.w0 + n; }
    else ch = false;
    if (ch) { e.preventDefault(); placeSel(); renderDock(); }
  });
}
function renderDock() { const d = $('#dock'); if (!d) return; d.innerHTML = dockHtml(); paint(d); syncPlay(); markSel(); }
function tlCompact(b) {
  const ds = [...new Set(cellsIn(b).map((c) => c[0]))].sort(); if (!ds.includes(ST.tl.day)) ST.tl.day = ds[ds.length - 1];
  const d = ST.tl.day, d0 = DATA0 + d * D, now = S.now(), nh = d === 6 ? parts(now).h : 24;
  const hrs = Array.from({ length: 24 }, (_, h) => ({ h, b: modOn('birdnet') ? sum(S.birds.map((s) => s.hourly[d][h])) : 0, f: modOn('batdetect') ? sum(S.bats.map((s) => s.hourly[d][h])) : 0, temp: tempAt(d0 + h * H + 30 * 60e3) }));
  const mx = Math.max(1, Math.max.apply(null, hrs.map((x) => Math.max(x.b, x.f))));
  return (ds.length > 1 ? '<div class="strip" style="padding-bottom:4px" role="group" aria-label="' + t('tl.day') + '">' + ds.map((x) => '<button type="button" class="fchip" style="min-height:44px;width:auto;flex:none;display:inline-flex;grid-template-rows:none" data-act="tlDay" data-d="' + x + '" aria-pressed="' + (x === d) + '">' + esc(F.day(DATA0 + x * D)) + '</button>').join('') + '</div>' : '') +
    '<p class="small muted" style="margin:6px 0">' + t('tl.tap') + '</p><div class="strip" id="tl-strip">' + hrs.map((x) => { const nt = x.h + 0.5 < S.station.sunriseH || x.h + 0.5 > S.station.sunsetH, fut = d === 6 && x.h > nh;
      return '<button type="button" class="' + (nt ? 'night' : '') + (d === 6 && x.h === nh ? ' now' : '') + '" data-act="tlHour" data-d="' + d + '" data-h="' + x.h + '"' + (fut ? ' disabled' : '') + ' aria-label="' + esc(t('tl.hour', { h: String(x.h).padStart(2, '0') }) + ': ' + t('g.bird') + ' ' + x.b + ', ' + t('g.bat') + ' ' + x.f) + '"><span class="mono" style="font-weight:600">' + String(x.h).padStart(2, '0') + '</span><span class="bars"><i style="height:' + (x.b / mx) * 100 + '%;background:' + gColor('bird') + '"></i><i style="height:' + (x.f / mx) * 100 + '%;background:' + gColor('bat') + '"></i></span><span class="mono">' + (fut ? '–' : F.n(x.b + x.f)) + '</span><span class="xs muted mono">' + (fut ? '' : F.n(x.temp, 0) + '°') + '</span></button>'; }).join('') + '</div>' +
    '<div class="legend" style="flex-wrap:wrap"><span class="sq" style="background:' + gColor('bird') + '"></span>' + t('g.bird') + ' <span class="sq" style="background:' + gColor('bat') + '"></span>' + t('g.bat') + ' <span class="sq" style="background:var(--surface-2);border:1px solid var(--line)"></span>' + t('ph.night') + '</div>' +
    '<div class="sec">' + card(t('tl.warn'), chipR(), (function () { const ev = tlEvents(b); return ev.length ? '<div class="lst">' + ev.slice(-6).reverse().map((e) => '<div class="li"><span style="color:var(--' + (e.k === 'info' ? 'info' : e.k) + ')">' + I(e.ic, 18) + '</span><div class="tx"><b style="white-space:normal">' + esc(e.txt) + '</b><span>' + F.dt(e.t) + '</span></div></div>').join('') + '</div>' : empty('check', t('dg.noev'), ''); })()) + '</div>';
}
VIEWS.zeitleiste = {
  title: () => t('nav.zeitleiste'),
  render() {
    const b = RB();
    if (!WIDE) return '<div class="page">' + pageHead(t('nav.zeitleiste'), rangeChipBtn()) + tlCompact(b) + '</div>';
    tlWinFix();
    return '<div class="page">' + pageHead(t('nav.zeitleiste'), chipR(), esc(t('tl.hint'))) + '<div class="row" style="margin-bottom:10px"><span class="eyebrow">' + t('tl.window') + '</span><span class="chip rng mono" id="tl-win">' + esc(winText()) + '</span><span class="grow"></span><div class="seg sm" role="group" aria-label="' + t('tl.window') + '"><button type="button" data-act="tlSpan" data-v="' + H + '">' + t('tl.1h') + '</button><button type="button" data-act="tlSpan" data-v="' + 6 * H + '">' + t('tl.6h') + '</button><button type="button" data-act="tlSpan" data-v="0">' + t('tl.whole') + '</button></div></div>' +
      lanesHtml(b) + '<div class="sec" id="dock">' + dockHtml() + '</div></div>';
  },
  mount() { if (WIDE) { tlBind(); placeSel(); } else { const s = $('#tl-strip .now'); if (s) s.scrollIntoView({ inline: 'center', block: 'nearest' }); } },
};

/* Live: choose microphone, live spectrogram, listen with volume, copy stream link */
VIEWS.live = {
  title: () => t('nav.live'),
  render() {
    const m = micOf(ST.live.mic), kind = liveKind(), on = micRecording(m), link = 'https://' + S.station.host + '/live/' + m.id.replace('mic-', '') + '.mp3';
    if (!modOn('live')) return '<div class="page">' + pageHead(t('nav.live'), chipNow()) + empty('power', t('g.off'), esc(t('set.modOff', { m: t('nav.live') })), '<a class="btn sm" href="#einstellungen-module">' + t('sec.module') + '</a>') + '</div>';
    return '<div class="page">' + pageHead(t('nav.live'), chipNow()) +
      '<div class="grid g3" role="radiogroup" aria-label="' + t('lv.choose') + '">' + MICS.map((x) => '<button type="button" class="card pad micpick" role="radio" aria-checked="' + (x.id === m.id) + '" data-act="liveMic" data-id="' + x.id + '"><span class="row nw"><b class="grow" style="text-align:left">' + esc(x.name) + '</b>' + dotl(micRecording(x) ? 'good' : 'off', t(micRecording(x) ? 's.rec' : 's.off')) + '</span><span class="xs muted" style="text-align:left">' + esc(x.model) + ' · ' + F.n(x.sampleRate / 1000) + ' kHz</span><span data-meter="' + x.id + '">' + V.meter(micRecording(x) ? x.level_db : -60, { color: 'var(--text-muted)' }) + '</span></button>').join('') + '</div>' +
      '<div class="sec">' + (on ? card(esc(m.name), (m.ultrasound ? '<span class="grow"></span><div class="seg sm" role="group" aria-label="' + t('us.band') + '"><button type="button" data-act="liveBand" data-v="audible" aria-pressed="' + (ST.live.band === 'audible') + '">' + t('lv.audible') + '</button><button type="button" data-act="liveBand" data-v="ultra" aria-pressed="' + (ST.live.band === 'ultra') + '">' + t('lv.ultra') + '</button></div>' : ''),
        '<div class="spec"><canvas data-live="' + m.id + '" data-kind="' + kind + '" style="height:' + (WIDE ? 240 : 180) + 'px" role="img" aria-label="' + esc(t('nav.live') + ': ' + m.name) + '"></canvas><span class="ax">' + (kind === 'bat' ? '100 kHz' : '10 kHz') + '</span><span class="ax b">' + (kind === 'bat' ? '10 kHz' : '0 kHz') + ' · 12 s</span></div><div class="row" style="justify-content:space-between;margin:8px 0 14px">' + legend() + '<span class="xs muted">' + esc(m.model) + '</span></div>' +
        (m.ultrasound ? '<div class="note info" style="margin-bottom:14px">' + I('info', 18) + '<div><b>' + t('d.te') + '</b> · ' + esc(t('lv.teHint')) + '</div></div>' : '') +
        '<div class="row" style="gap:16px;align-items:flex-end"><button type="button" class="btn pri big" data-act="liveToggle" data-liveplay aria-pressed="' + LV.on + '">' + I('volume', 20) + '<span>' + t(LV.on ? 'lv.stop' : 'lv.listen') + '</span></button><div><label class="lbl" for="lv-vol">' + t('lv.volume') + '</label><input type="range" id="lv-vol" min="0" max="1" step="0.05" value="' + ST.live.vol + '" data-in="vol"></div></div>' +
        '<div style="margin-top:16px"><label class="lbl" for="lv-link">' + t('lv.link') + '</label><div class="row nw"><input class="fld w-l mono" id="lv-link" readonly value="' + esc(link) + '"><button type="button" class="btn" data-act="copyStream">' + I('link', 16) + t('b.copy') + '</button></div></div>') :
        empty('mic-off', t('lv.off'), '', '<button type="button" class="btn pri" data-act="micOn" data-id="' + m.id + '">' + I('mic', 16) + t('act.unmute', { m: m.name }) + '</button>')) + '</div>' +
      '<div class="sec">' + card(t('lv.recent'), '<span class="chip rng">' + I('calendar', 13) + '26 h</span>', '<div class="lst">' + ALLD().filter((d) => d.mic === m.id && modK(d.kind)).slice(0, 5).map(detLi).join('') + '</div>') + '</div></div>';
  },
};

/* Umwelt: weather now, history, correlation, extra sensors, soundscape (empty) */
function pearson(a, b) { const n = a.length, ma = sum(a) / n, mb = sum(b) / n; let x = 0, y = 0, z = 0; for (let i = 0; i < n; i++) { x += (a[i] - ma) * (b[i] - mb); y += (a[i] - ma) ** 2; z += (b[i] - mb) ** 2; } return x / Math.sqrt(y * z); }
VIEWS.umwelt = {
  title: () => t('nav.umwelt'),
  render() {
    const b = RB(), w = S.weather.current, wx = S.weather, kv = (ic, l, v) => '<div class="stack" style="gap:2px"><span class="eyebrow">' + I(ic, 13) + ' ' + l + '</span><span class="mono" style="font-size:18px;font-weight:600">' + v + '</span></div>';
    let hist;
    if (b.short) { const hs = wx.hours; hist = V.line({ h: 220, series: [{ name: t('tl.temp'), values: hs.map((x) => x.temp), color: 'var(--text)', fill: true }], labels: hs.map((x) => F.time(x.t)), every: 8, label: t('tl.temp'), fmt: (v) => F.n(v, 0) + '°' }) + V.bars({ values: hs.map((x) => x.rain), labels: hs.map((x) => F.time(x.t)), color: 'var(--info)', every: 8, h: 90, label: t('um.rain') }); }
    else { const days = b.k === '7t' ? 7 : 30, d30 = wx.daily30.slice(-days); hist = V.line({ h: 220, series: [{ name: t('tl.temp'), values: d30.map((x) => x.temp), color: 'var(--text)', fill: true }], labels: d30.map((x, i) => F.dm(S.now() - (days - 1 - i) * D)), every: days > 7 ? 5 : 1, label: t('tl.temp'), fmt: (v) => F.n(v, 0) + '°' }) + V.bars({ values: d30.map((x) => x.rain), labels: d30.map((x, i) => F.dm(S.now() - (days - 1 - i) * D)), color: 'var(--info)', every: days > 7 ? 5 : 1, h: 90, label: t('um.rain') }); }
    const d30 = wx.daily30, r = pearson(d30.map((x) => x.temp), d30.map((x) => x.det)), tmn = Math.min.apply(null, d30.map((x) => x.temp)), tmx = Math.max.apply(null, d30.map((x) => x.temp)), dmn = Math.min.apply(null, d30.map((x) => x.det)), dmx = Math.max.apply(null, d30.map((x) => x.det));
    const sc = '<svg class="scatter" viewBox="0 0 400 220" role="img" aria-label="' + esc(t('um.tempdet')) + '" style="width:100%;height:auto;display:block"><line x1="40" y1="190" x2="390" y2="190" style="stroke:var(--line-strong)"/><line x1="40" y1="10" x2="40" y2="190" style="stroke:var(--line-strong)"/>' +
      d30.map((x) => '<circle cx="' + (40 + ((x.temp - tmn) / (tmx - tmn)) * 340).toFixed(1) + '" cy="' + (190 - ((x.det - dmn) / (dmx - dmn)) * 170).toFixed(1) + '" r="5"><title>' + F.n(x.temp, 1) + ' °C · ' + x.det + '</title></circle>').join('') +
      '<text x="390" y="208" text-anchor="end" style="font:11px var(--font-data);fill:var(--text-muted)">°C</text><text x="44" y="18" style="font:11px var(--font-data);fill:var(--text-muted)">' + t('ov.det') + '</text></svg>';
    return '<div class="page">' + pageHead(t('nav.umwelt'), chipR()) + (!modOn('weather') ? '<div class="note warn" style="margin-bottom:12px">' + I('power', 18) + '<div>' + esc(t('set.modOff', { m: t('ov.weather') })) + '</div></div>' : '') +
      '<div class="grid g2">' + card(t('um.now'), chipNow(), '<div class="row nw" style="gap:16px;margin-bottom:14px">' + I('weather', 40) + '<div><div class="mono" style="font-size:38px;font-weight:600;line-height:1">' + F.n(w.temp, 1) + ' °C</div><div class="small muted">' + t('wx.cloudy_light') + ' · ' + t('um.feels') + ' ' + F.n(w.feels, 1) + ' °C</div></div></div>' +
        '<div class="grid" style="grid-template-columns:repeat(auto-fill,minmax(120px,1fr))">' + kv('drop', t('um.hum'), w.hum + ' %') + kv('wind', t('um.wind'), F.n(w.wind, 0) + ' km/h ' + w.windDir) + kv('gauge', t('um.press'), F.n(w.pressure, 1) + ' hPa') + kv('cloudy', t('um.cloud'), w.cloud + ' %') + kv('drop', t('um.rain'), F.n(w.rain, 1) + ' mm') + kv('sun', t('um.uv'), F.n(w.uv, 1)) + '</div>' +
        '<hr><div class="eyebrow" style="margin-bottom:6px">' + t('um.forecast') + '</div>' + wxTile().replace('class="card pad stack"', 'class="stack"').replace(/<div class="row nw" style="gap:14px">[\s\S]*?<\/div><\/div><div class="row nw" style="gap:4px">/, '<div class="row nw" style="gap:4px">') + '<p class="xs muted" style="margin-top:8px">' + t('um.source') + ': ' + esc(wx.source) + ' · ' + t('um.updated', { ago: F.ago(wx.updated) }) + '</p>') +
        card(t('um.hist'), chipR(), hist) + card(t('um.corr'), '<span class="chip rng">' + I('calendar', 13) + t('r.30t') + '</span>', sc + '<p class="small" style="margin-top:6px"><b class="mono">' + t('um.r', { r: F.n(r, 2) }) + '</b> · ' + esc(t('um.tempdet')) + '</p>') +
        card(t('um.sensors'), chipNow(), '<div class="lst"><div class="li">' + I('thermo', 20) + '<div class="tx"><b>' + t('um.case') + '</b><span>' + t('um.cpu') + '</span></div><span class="mono">' + F.n(S.system.tempC) + ' °C</span></div><div class="li">' + I('storage', 20) + '<div class="tx"><b>' + t('um.ssd') + '</b><span>NVMe</span></div><span class="mono">' + F.n(S.system.ssdTempC) + ' °C</span></div>' +
          '<div class="li">' + I('power', 20) + '<div class="tx"><b>' + t('um.battery') + '</b><span>' + t('um.nosensor') + '</span></div><span class="muted">–</span></div><div class="li">' + I('sun', 20) + '<div class="tx"><b>' + t('um.solar') + '</b><span>' + t('um.nosensor') + '</span></div><span class="muted">–</span></div></div><p class="small muted" style="margin-top:8px">' + deo('Akku und Solarregler werden über I²C (zum Beispiel INA219) angeschlossen und erscheinen dann hier automatisch.') + '</p>') + '</div>' +
      '<div class="sec">' + card(t('um.soundscape'), chipR(), empty('spectrum', t('um.soon'), deo('Akustische Indizes (ACI, NDSI, Bioakustik-Index) und der Lärmpegel in dB(A) je Stunde zeigen, wie sich die Klanglandschaft über den Tag und die Saison verändert.'))) + '</div></div>';
  },
};

/* Station: microphones · storage and sync · diagnostics */
const SUBS = ['mikrofone', 'speicher', 'diagnose'];
VIEWS.station = {
  title: () => t('nav.station'),
  render() {
    const sub = ST.stSub;
    return '<div class="page">' + pageHead(t('nav.station'), sub === 'mikrofone' ? chipNow() : chipNow() + chipR()) + '<nav class="tabsrow" aria-label="' + t('nav.tabs') + '">' + SUBS.map((s) => '<a href="#station-' + s + '"' + (s === sub ? ' aria-current="page"' : '') + '>' + t('st.' + s) + '</a>').join('') + '</nav>' + STSUB[sub]() + '</div>';
  },
};
const STSUB = {};
const DIRS = ['N', 'NO', 'O', 'SO', 'S', 'SW', 'W', 'NW'];
STSUB.mikrofone = () => {
  const pd = S.pendingDevices[0], prof = S.profiles.find((p) => p.slug === pd.suggestedProfile);
  return (ST.pending ? '<section class="card pad" style="margin-bottom:14px;border-color:var(--line-strong)"><div class="row nw" style="align-items:flex-start;gap:14px"><span class="mark" style="background:var(--surface-2);color:var(--text)">' + I('usb', 20) + '</span><div class="grow stack" style="gap:4px"><span class="eyebrow">' + t('mic.new') + '</span><b>' + esc(pd.model) + '</b><span class="small muted">USB ' + esc(pd.usb) + ' · ' + t('mic.detected', { t: F.ago(S.now() - 2 * 60e3) }) + '</span><span class="small">' + t('mic.suggest', { p: esc(prof.name) }) + ' · ' + esc(prof.note) + '</span></div></div><div class="row" style="margin-top:12px;justify-content:flex-end"><button type="button" class="btn ghost" data-act="pendingIgnore">' + t('b.ignore') + '</button><button type="button" class="btn pri" data-act="pendingAccept">' + t('b.accept') + '</button></div></section>' : '') +
    '<div class="grid g2">' + MICS.map((m) => {
      const id = m.id;
      return '<section class="card" data-mic="' + id + '"><div class="card-h"><h2 class="grow">' + esc(m.name) + '</h2>' + dotl(micRecording(m) ? 'good' : m.status === 'starting' ? 'warn' : 'off', t(micRecording(m) ? (m.status === 'starting' ? 's.starting' : 's.rec') : 's.off')) + '<label class="sr" for="mic-sw-' + id + '">' + t('mic.rec') + ' ' + esc(m.name) + '</label><span class="sw"><input type="checkbox" role="switch" id="mic-sw-' + id + '" data-ch="micSw" data-id="' + id + '"' + (m.enabled ? ' checked' : '') + '><span class="tr"></span></span></div>' +
        '<div class="card-b stack"><div class="small muted">' + esc(m.model) + ' · ' + F.n(m.sampleRate / 1000) + ' kHz' + (m.ultrasound ? ' · ' + t('mic.us') : '') + ' · ' + t('mic.lastseg', { n: m.lastSegmentAgo }) + '</div>' +
        '<div><div class="row" style="justify-content:space-between"><span class="eyebrow">' + t('mic.level') + '</span><span class="mono xs">' + F.n(m.level_db) + ' dB · ' + t('mic.gain') + ' ' + m.gain_db + ' dB</span></div><div data-meter="' + id + '" style="margin-top:4px">' + V.meter(micRecording(m) ? m.level_db : -60, { color: 'var(--text-muted)' }) + '</div></div>' +
        (m.hint ? '<div class="note warn">' + I('warning', 18) + '<div>' + esc(t('mic.generic_low')) + '</div></div>' : '') +
        '<div class="row" style="gap:10px 14px;align-items:flex-end"><div><label class="lbl" for="mic-pf-' + id + '">' + t('mic.profile') + '</label><select class="fld" id="mic-pf-' + id + '" data-ch="micProfile" data-id="' + id + '">' + S.profiles.map((p) => '<option value="' + p.slug + '"' + (p.slug === m.profile ? ' selected' : '') + '>' + esc(p.name) + '</option>').join('') + '</select></div>' +
        '<div><label class="lbl" for="mic-h-' + id + '">' + t('mic.height') + '</label><input class="fld w-s" type="number" min="0" max="30" step="0.1" id="mic-h-' + id + '" value="' + m.height + '" data-ch="micPlace" data-k="height" data-id="' + id + '"></div>' +
        '<div><label class="lbl" for="mic-d-' + id + '">' + t('mic.dir') + '</label><select class="fld" id="mic-d-' + id + '" data-ch="micPlace" data-k="dir" data-id="' + id + '">' + DIRS.map((d) => '<option' + (d === m.dir ? ' selected' : '') + '>' + d + '</option>').join('') + '</select></div></div>' +
        '<div class="row"><span class="small">' + t('mic.restarts') + ': <b class="mono">' + t('mic.restartsV', { a: m.restarts, b: m.maxRestarts }) + '</b></span><span class="grow"></span><button type="button" class="btn sm" data-act="selMic" data-id="' + id + '">' + t('b.details') + '</button></div></div></section>';
    }).join('') + '</div><div class="sec">' + card(t('mic.map'), '', '<div style="height:260px;border-radius:10px;overflow:hidden;background:var(--surface-2)">' + V.sitemap({ mics: MICS }) + '</div>') + '</div>';
};
STSUB.speicher = () => {
  const st = S.storage, pct = st.usedGB / st.totalGB, b = RB(), sy = S.sync, cols = ['var(--text)', 'var(--line-strong)', 'var(--brand-text)', 'var(--info)', 'var(--surface-3)'];
  const evs = st.events.filter((e) => e.t >= b.t0 && e.t <= b.t1), hist = sy.history.filter((h) => h.t >= b.t0), up = b.k === 'heute' || b.k === '24h' ? sy.counts.d1 : b.k === '7t' ? sy.counts.d7 : sy.counts.d30;
  const thr = (v) => '<span style="position:absolute;left:' + v + '%;top:-4px;bottom:-4px;width:2px;background:var(--text)" title="' + v + ' %"></span>';
  return '<div class="grid g2">' + card(t('sto.used'), chipNow(), '<div class="row nw" style="align-items:flex-end;justify-content:space-between"><div class="kpi" style="padding:0"><div class="v">' + F.pct(pct) + '</div><div class="s">' + F.n(st.usedGB) + ' / ' + F.n(st.totalGB) + ' GB · ' + t('ov.free', { n: F.n(st.totalGB - st.usedGB) }) + '</div></div><div style="width:96px">' + V.donut(st.breakdown.map((x, i) => ({ v: x.gb, color: cols[i], label: t('sto.' + x.key) })), { size: 96, stroke: 14 }) + '</div></div>' +
      '<div class="bar" style="height:12px;margin:16px 0 6px;overflow:visible"><i style="width:' + pct * 100 + '%;background:var(--text-muted)"></i>' + thr(CFG.storage.warn) + thr(CFG.storage.crit) + thr(CFG.storage.emerg) + '</div><div class="xs muted">' + t('sto.thr', { a: SAVED.storage.warn, b: SAVED.storage.crit, c: SAVED.storage.emerg }) + '</div>' +
      '<div class="lst" style="margin-top:10px">' + st.breakdown.map((x, i) => '<div class="li" style="min-height:36px;padding:6px 0"><span class="sq" style="width:10px;height:10px;border-radius:3px;background:' + cols[i] + ';border:1px solid var(--line)"></span><div class="tx"><b style="font-size:14px">' + t('sto.' + x.key) + '</b></div><span class="mono small">' + F.n(x.gb) + ' GB</span></div>').join('') + '</div>') +
    card(t('sto.forecast'), chipNow(), '<div class="stack"><div class="row nw" style="gap:12px">' + I('clock', 22) + '<div><b>' + t('sto.cleanupIn', { at: SAVED.storage.warn, h: 13 }) + '</b><div class="small muted">' + t('sto.perDay', { gb: F.n(st.perDayGB, 1) }) + '</div></div></div><div class="row nw" style="gap:12px">' + I('storage', 22) + '<div><b>' + t('sto.rawDays', { d: F.n(st.keepDays, 1) }) + '</b><div class="small muted">' + t('sto.raw') + ' · ' + F.n(st.breakdown[0].gb) + ' GB</div></div></div>' + V.spark(st.history, { color: 'var(--text-muted)', w: 320, h: 54 }) + '<div class="xs muted">14 ' + (L === 'de' ? 'Tage' : 'days') + '</div></div>') +
    card(t('sto.rules'), chipOwn() + '<span class="grow"></span><a class="btn sm ghost" href="#einstellungen-speicher">' + t('sto.edit') + I('chevron-right', 16) + '</a>', '<dl class="kv"><dt>' + t('sto.clips') + '</dt><dd>' + t('sto.days', { n: F.n(SAVED.storage.keepClipsDays) }) + '</dd><dt>' + t('sto.raw') + '</dt><dd>' + (SAVED.storage.deleteAfterUpload ? t('g.yes') : t('g.no')) + ' · ' + esc(tx(['nach dem Upload löschen', 'delete after upload'])) + '</dd><dt>' + tx(['Reserve', 'Reserve']) + '</dt><dd>' + F.n(SAVED.storage.minFreeGB) + ' GB</dd></dl>') +
    card(t('sto.log'), chipR(), evs.length ? '<div class="tbl-w"><table class="tbl"><thead><tr><th scope="col">' + t('col.time') + '</th><th scope="col">' + t('sto.level') + '</th><th scope="col" class="r">' + t('sto.files') + '</th><th scope="col" class="r">GB</th><th scope="col">' + t('sto.reason') + '</th></tr></thead><tbody>' + evs.map((e) => '<tr style="cursor:default"><td class="mono">' + F.dt(e.t) + '</td><td>' + t(e.level === 'Normal' ? 'lvl.normal' : 'lvl.precaution') + '</td><td class="mono r">' + F.n(e.files) + '</td><td class="mono r">' + F.n(e.gb, 1) + '</td><td class="small">' + t(e.reason.indexOf('70') >= 0 ? 'reason.over70' : 'reason.uploaded') + '</td></tr>').join('') + '</tbody></table></div>' : empty('check', t('sto.nolog'), '')) + '</div>' +
    '<div class="sec grid g2">' + card(t('s.sync') + ' · ' + esc(sy.target.type), chipNow(), '<div class="row" style="margin-bottom:10px">' + dotl('good', t('s.uploading') + ' · ' + F.n(sy.throughputMBs, 1) + ' MB/s') + '</div><dl class="kv"><dt>' + t('sy.queue') + '</dt><dd class="mono">' + tn('u.file', sy.queueFiles) + ' · ' + F.n(sy.queueGB, 1) + ' GB</dd><dt>' + t('sy.last') + '</dt><dd>' + F.ago(sy.lastSuccess) + '</dd><dt>' + t('sy.rate') + '</dt><dd class="mono">' + F.n(sy.successRate, 1) + ' %</dd><dt>' + t('sy.target') + '</dt><dd class="mono small" style="word-break:break-all">' + esc(sy.target.url + sy.target.path) + '</dd>' +
      '<dt>' + t('sy.class') + '</dt><dd>' + t('sy.classV') + '<div class="xs muted">' + esc(t('sy.classD', { a: SAVED.sync.from, b: SAVED.sync.to })) + '</div></dd><dt>' + t('sy.inrange') + '</dt><dd class="mono">' + tn('u.file', up) + (b.ex ? '' : '') + '</dd></dl>') +
    card(t('sy.history'), chipR(), hist.length ? '<div class="lst">' + hist.map((h, i) => '<div class="li"><span style="color:var(--' + (h.ok ? 'good' : 'bad') + ')">' + I(h.ok ? 'check' : 'warning', 18) + '</span><div class="tx"><b class="mono" style="font-size:12px">' + esc(h.file) + '</b><span>' + F.dt(h.t) + ' · ' + esc(h.mic) + ' · ' + F.n(h.size, 1) + ' MB' + (h.ok ? ' · ' + F.n(h.s, 1) + ' s' : ' · ' + t('err.webdav_timeout')) + '</span></div>' + (h.ok ? '' : '<button type="button" class="btn sm" data-act="syncRetry" data-i="' + i + '">' + t('b.retry') + '</button>') + '</div>').join('') + '</div>' : empty('check', t('dg.noev'), '')) + '</div>';
};
const LOGS = S.logs.map((l) => Object.assign({}, l));
const logLine = (l) => '<div class="ln ' + l.level + '"><span class="t">' + F.timeS(l.t) + '</span><span class="s">' + esc(l.svc) + '</span><span class="l">' + l.level.toUpperCase() + '</span><span class="e">' + esc(l.event) + ' <span class="muted">' + esc(l.msg) + '</span></span></div>';
const logOk = (l) => (!ST.logs.svc || l.svc === ST.logs.svc) && (!ST.logs.lv || l.level === ST.logs.lv);
function logsHtml() { const f = LOGS.filter(logOk); return f.map(logLine).join('') || '<div class="ln"><span></span><span class="e muted">' + t('pal.none') + '</span></div>'; }
STSUB.diagnose = () => {
  const b = RB(), sys = S.system, ev = tlEvents(b).reverse(), svcs = [...new Set(LOGS.map((l) => l.svc))];
  const tile = (ic, l, v, s) => '<div class="card kpi"><span class="eyebrow">' + I(ic, 13) + ' ' + l + '</span><div class="v" style="font-size:22px">' + v + '</div><div class="s">' + s + '</div></div>';
  return '<div class="grid g4">' + tile('cpu', t('dg.cpu'), sys.cpu + ' %', sys.cores.map((c) => c + ' %').join(' · ')) + tile('thermo', t('dg.temp'), sys.tempC + ' °C', 'SSD ' + sys.ssdTempC + ' °C' + (sys.throttled ? ' · throttled' : '')) + tile('memory', t('dg.ram'), F.n(sys.ramUsedMB / 1024, 1) + ' GB', t('g.of') + ' ' + F.n(sys.ramTotalMB / 1024) + ' GB') +
    tile('clock', t('dg.uptime'), Math.floor(sys.uptimeH / 24) + ' d ' + (sys.uptimeH % 24) + ' h', esc(sys.ntp)) + '</div>' +
    '<div class="sec">' + card(t('dg.services'), chipNow(), '<div class="tbl-w"><table class="tbl"><thead><tr><th scope="col">' + t('dg.svc') + '</th><th scope="col">' + t('dg.state') + '</th><th scope="col" class="r">CPU</th><th scope="col" class="r">RAM</th><th scope="col" class="r">' + t('dg.restarts') + '</th><th scope="col"></th><th scope="col"><span class="sr">' + t('b.restart') + '</span></th></tr></thead><tbody>' +
      S.services.map((s) => '<tr style="cursor:default"><td><b class="mono" style="font-weight:500">' + esc(s.name) + '</b><div class="xs muted">' + esc(s.label) + ' · tier ' + s.tier + '</div></td><td>' + dotl(s.state === 'running' ? 'good' : 'off', t(s.state === 'running' ? 's.running' : 's.idle')) + '</td><td class="mono r">' + s.cpu + ' %</td><td class="mono r">' + s.mem + ' MB</td><td class="mono r">' + s.restarts + '</td><td class="xs muted">' + esc(s.note) + '</td><td class="r"><button type="button" class="btn sm" data-act="svcRestart" data-s="' + s.name + '" aria-label="' + esc(t('b.restart') + ': ' + s.name) + '">' + I('refresh', 14) + '</button></td></tr>').join('') + '</tbody></table></div>') + '</div>' +
    '<div class="sec grid g2">' + card(t('dg.events'), chipR(), ev.length ? '<div class="lst">' + ev.slice(0, 10).map((e) => '<div class="li"><span style="color:var(--' + (e.k === 'info' ? 'info' : e.k) + ')">' + I(e.ic, 18) + '</span><div class="tx"><b style="white-space:normal;font-size:14px">' + esc(e.txt) + '</b><span class="mono">' + F.dt(e.t) + '</span></div></div>').join('') + '</div>' : empty('check', t('dg.noev'), '')) +
      card(t('dg.logs'), chipR(), '<div class="row" style="margin-bottom:8px"><label class="sr" for="lg-svc">' + t('dg.svc') + '</label><select class="fld" id="lg-svc" data-ch="logSvc"><option value="">' + t('dg.allsvc') + '</option>' + svcs.map((s) => '<option' + (ST.logs.svc === s ? ' selected' : '') + '>' + s + '</option>').join('') + '</select><label class="sr" for="lg-lv">' + t('dg.tier') + '</label><select class="fld" id="lg-lv" data-ch="logLv"><option value="">' + t('dg.alllv') + '</option>' + ['info', 'warn', 'error'].map((s) => '<option' + (ST.logs.lv === s ? ' selected' : '') + '>' + s + '</option>').join('') + '</select><button type="button" class="btn sm" data-act="logPause" aria-pressed="' + ST.logs.paused + '">' + I(ST.logs.paused ? 'play' : 'pause', 14) + t(ST.logs.paused ? 'dg.resume' : 'dg.pause') + '</button></div><div class="con" id="con" role="log" aria-live="off" tabindex="0" aria-label="' + t('dg.logs') + '">' + logsHtml() + '</div>') + '</div>';
};

/* Einstellungen: rendered from a schema; effect hint per field, risk classes, templates, "more settings" per section */
SAVED.moduleOpts = { autoModels: false }; SAVED.language.dateFmt = 'auto'; CFG = clone(SAVED);
const pctF = (v) => F.pct(v), n2 = (v) => F.n(v, 2), secF = (v) => F.n(v, 1) + ' s';
const SECI = { station: 'home', module: 'layers', erkennung: 'spectrum', speicher: 'storage', sync: 'cloud', netzwerk: 'wifi', benachrichtigungen: 'bell', konto: 'user', sprache: 'globe', system: 'cpu' };
const SYNCC = ['den Sync-Dienst', 'the sync service'], BIRDC = ['die Vogelerkennung', 'bird detection'];
const SCHEMA = {
  station: [
    { p: 'station.name', type: 'text', l: ['Stationsname', 'Station name'], eff: 'display' },
    { p: 'station.lat', type: 'number', step: 0.0001, l: ['Breitengrad', 'Latitude'], eff: 'future', d: 'Bestimmt Sonnenzeiten, Wetter und die Artenliste des Standorts.' },
    { p: 'station.lon', type: 'number', step: 0.0001, l: ['Längengrad', 'Longitude'], eff: 'future' },
    { p: 'station.timezone', type: 'select', opts: [['Europe/Berlin', 'Europe/Berlin'], ['Europe/Vienna', 'Europe/Vienna'], ['Europe/Zurich', 'Europe/Zurich'], ['UTC', 'UTC']], l: ['Zeitzone', 'Time zone'], eff: 'now', risk: 'restart', comp: ['alle Dienste', 'all services'] },
    { adv: 1, p: 'station.elevation', type: 'number', unit: 'm', l: ['Höhe über NN', 'Elevation'], eff: 'display' },
    { adv: 1, p: 'station.segment', type: 'select', num: 1, opts: [[10, '10 s'], [30, '30 s'], [60, '60 s']], l: ['Segmentlänge', 'Segment length'], eff: 'segment', risk: 'stop', comp: ['allen Mikrofonen', 'all microphones'], d: 'Kürzere Segmente verkleinern Lücken bei einem Neustart, erzeugen aber mehr Dateien.' },
  ],
  module: [
    { mod: 'birdnet', l: ['Vogelerkennung (BirdNET)', 'Bird detection (BirdNET)'], d: 'Analysiert die 48-kHz-Aufnahmen aller Mikrofone. Ausgeschaltet verschwindet „Vögel“ aus dem Gruppen-Umschalter.' },
    { mod: 'batdetect', l: ['Fledermauserkennung (BatDetect2)', 'Bat detection (BatDetect2)'], d: 'Braucht ein Ultraschall-Mikrofon, hier „Garten Nord“.' },
    { mod: 'weather', l: ['Wetter', 'Weather'], d: 'Wetterdaten von Open-Meteo, braucht Internet.' },
    { mod: 'live', l: ['Live-Hören', 'Live listening'], d: 'Stream über Icecast im lokalen Netz.' },
    { mod: 'soundscape', soon: 1, l: ['Klanglandschaft', 'Soundscape'], d: 'Akustische Indizes und Lärmpegel. Kommt mit einer späteren Version.' },
    { adv: 1, p: 'moduleOpts.autoModels', type: 'switch', l: ['Modelle automatisch aktualisieren', 'Update models automatically'], eff: 'future', risk: 'restart', comp: ['die Erkennungsdienste', 'the detection services'] },
  ],
  erkennung: [
    { p: 'detect.birdConf', type: 'range', min: 0.1, max: 0.95, step: 0.05, fmt: pctF, l: ['Mindestkonfidenz Vögel', 'Minimum confidence, birds'], eff: 'future', d: 'Darunter wird nichts gespeichert. Niedriger findet mehr, aber auch mehr Fehlalarme.' },
    { p: 'detect.batConf', type: 'range', min: 0.1, max: 0.95, step: 0.05, fmt: pctF, l: ['Mindestkonfidenz Fledermäuse', 'Minimum confidence, bats'], eff: 'future' },
    { p: 'detect.speciesList', type: 'select', opts: [['location', ['Standortliste (Ort und Woche)', 'Location list (place and week)']], ['all', ['Alle Arten weltweit', 'All species worldwide']], ['custom', ['Eigene Liste', 'Custom list']]], l: ['Artenliste', 'Species list'], eff: 'future' },
    { p: 'detect.batFrom', type: 'time', l: ['Fledermausanalyse ab', 'Bat analysis from'], eff: 'future' },
    { p: 'detect.batTo', type: 'time', l: ['Fledermausanalyse bis', 'Bat analysis until'], eff: 'future' },
    { adv: 1, p: 'detect.birdSens', type: 'range', min: 0.5, max: 1.5, step: 0.05, fmt: n2, l: ['Empfindlichkeit BirdNET', 'BirdNET sensitivity'], eff: 'future', risk: 'restart', comp: BIRDC },
    { adv: 1, p: 'detect.birdOverlap', type: 'range', min: 0, max: 2.5, step: 0.5, fmt: secF, l: ['Überlappung der Analysefenster', 'Analysis window overlap'], eff: 'future', risk: 'restart', comp: BIRDC },
    { adv: 1, p: 'detect.clipPad', type: 'number', min: 0, max: 10, unit: 's', l: ['Clip-Rand', 'Clip padding'], eff: 'future' },
  ],
  speicher: [
    { p: 'storage.warn', type: 'number', min: 50, max: 95, unit: '%', l: ['Bereinigung ab', 'Clean-up from'], eff: 'cleanup', d: 'Ab dieser Belegung werden die ältesten, bereits hochgeladenen Aufnahmen entfernt.' },
    { p: 'storage.keepClipsDays', type: 'number', min: 7, max: 3650, unit: 'd', l: ['Clips behalten (Tage)', 'Keep clips (days)'], eff: 'cleanup', risk: (v, o) => (v < o ? 'delete' : 'safe'), rl: 'delete', comp: ['ältere Clips', 'older clips'] },
    { p: 'storage.deleteAfterUpload', type: 'switch', l: ['Rohaufnahmen nach dem Upload löschen', 'Delete raw recordings after upload'], eff: 'cleanup', risk: (v) => (v ? 'delete' : 'safe'), rl: 'delete', comp: ['bereits hochgeladene Rohaufnahmen', 'raw recordings already uploaded'] },
    { adv: 1, p: 'storage.crit', type: 'number', min: 60, max: 98, unit: '%', l: ['Kritisch ab', 'Critical from'], eff: 'cleanup' },
    { adv: 1, p: 'storage.emerg', type: 'number', min: 70, max: 99, unit: '%', l: ['Notfall ab', 'Emergency from'], eff: 'cleanup' },
    { adv: 1, p: 'storage.minFreeGB', type: 'number', min: 10, max: 400, unit: 'GB', l: ['Mindestens frei halten', 'Always keep free'], eff: 'cleanup' },
    { adv: 1, act: 'wipeClips', ic: 'trash', l: ['Alle Clips löschen', 'Delete all clips'], risk: 'delete', comp: ['24 GB Clips', '24 GB of clips'] },
  ],
  sync: [
    { p: 'sync.enabled', type: 'switch', l: ['Aufnahmen hochladen', 'Upload recordings'], eff: 'upload' },
    { p: 'sync.type', type: 'select', opts: [['webdav', 'Nextcloud (WebDAV)'], ['s3', ['S3-kompatibel', 'S3 compatible']], ['sftp', 'SFTP']], l: ['Zieltyp', 'Target type'], eff: 'upload', risk: 'restart', comp: SYNCC },
    { p: 'sync.url', type: 'text', wide: 1, l: ['Adresse', 'Address'], eff: 'upload', risk: 'restart', comp: SYNCC },
    { p: 'sync.path', type: 'text', l: ['Zielordner', 'Target folder'], eff: 'upload' },
    { p: 'sync.from', type: 'number', min: 0, max: 23, unit: 'h', l: ['Upload-Fenster ab', 'Upload window from'], eff: 'upload' },
    { p: 'sync.to', type: 'number', min: 0, max: 23, unit: 'h', l: ['Upload-Fenster bis', 'Upload window until'], eff: 'upload' },
    { adv: 1, p: 'sync.bandwidth', type: 'select', opts: [['0', ['unbegrenzt', 'unlimited']], ['5', '5 MB/s'], ['1', '1 MB/s'], ['0.5', '500 kB/s']], l: ['Bandbreite', 'Bandwidth'], eff: 'upload' },
    { adv: 1, p: 'sync.format', type: 'select', opts: [['flac', 'FLAC'], ['wav', 'WAV']], l: ['Format', 'Format'], eff: 'upload' },
    { adv: 1, p: 'sync.metered', type: 'select', opts: [['pause', ['In getakteten Netzen pausieren', 'Pause on metered networks']], ['allow', ['Immer hochladen', 'Always upload']]], l: ['Getaktete Verbindungen', 'Metered connections'], eff: 'upload' },
  ],
  netzwerk: [
    { p: 'network.tailscale', type: 'switch', l: ['Tailscale (Zugriff von unterwegs)', 'Tailscale (remote access)'], eff: 'reconnect', risk: 'restart', comp: ['Tailscale', 'Tailscale'] },
    { p: 'network.tsHttps', type: 'switch', l: ['HTTPS-Zertifikat über Tailscale', 'HTTPS certificate via Tailscale'], eff: 'reconnect', risk: 'restart', comp: ['den Zugang (HTTPS)', 'the HTTPS gateway'] },
    { p: 'network.hotspot', type: 'switch', l: ['Eigener Hotspot', 'Own hotspot'], eff: 'reconnect', risk: 'restart', comp: ['das WLAN', 'Wi-Fi'], d: 'Für Orte ohne Heimnetz. Das Heim-WLAN wird dabei getrennt.' },
    { adv: 1, p: 'network.ssid', type: 'text', l: ['Hotspot-Name (SSID)', 'Hotspot name (SSID)'], eff: 'reconnect' },
    { adv: 1, p: 'network.channel', type: 'select', num: 1, opts: [[1, '1'], [6, '6'], [11, '11']], l: ['Kanal', 'Channel'], eff: 'reconnect' },
  ],
  benachrichtigungen: [
    { p: 'notify.newSpecies', type: 'switch', l: ['Neue Art', 'New species'], eff: 'notify' },
    { p: 'notify.storage', type: 'switch', l: ['Speicher wird knapp', 'Storage running low'], eff: 'notify' },
    { p: 'notify.micLost', type: 'switch', l: ['Mikrofon fällt aus', 'Microphone fails'], eff: 'notify' },
    { p: 'notify.syncFail', type: 'switch', l: ['Sync schlägt fehl', 'Sync fails'], eff: 'notify' },
    { p: 'notify.toasts', type: 'switch', l: ['Hinweis bei jeder Erkennung', 'Notice for every detection'], eff: 'notify' },
    { adv: 1, p: 'notify.push', type: 'switch', l: ['Push auf dem iPhone', 'Push on iPhone'], eff: 'notify', d: 'Dafür die App zum Home-Bildschirm hinzufügen.' },
    { adv: 1, p: 'notify.quietFrom', type: 'time', l: ['Ruhezeit ab', 'Quiet hours from'], eff: 'notify' },
    { adv: 1, p: 'notify.quietTo', type: 'time', l: ['Ruhezeit bis', 'Quiet hours until'], eff: 'notify' },
  ],
  konto: [{ custom: 'password' }, { custom: 'sessions' }, { adv: 1, p: 'account.timeout', type: 'select', num: 1, opts: [[15, '15 min'], [30, '30 min'], [120, '2 h'], [1440, '24 h']], l: ['Automatisch abmelden nach', 'Sign out automatically after'], eff: 'login' }],
  sprache: [{ custom: 'lang' }, { p: 'language.names', type: 'select', opts: [['ui', ['Artnamen in der Oberflächensprache', 'Species names in the UI language']], ['sci', ['Wissenschaftliche Namen zuerst', 'Scientific names first']]], l: ['Artnamen', 'Species names'], eff: 'display' },
    { p: 'language.units', type: 'select', opts: [['metric', ['Metrisch (°C, km/h)', 'Metric (°C, km/h)']], ['imperial', ['Imperial (°F, mph)', 'Imperial (°F, mph)']]], l: ['Einheiten', 'Units'], eff: 'display' },
    { adv: 1, p: 'language.dateFmt', type: 'select', opts: [['auto', ['Wie die Sprache', 'Follow language']], ['iso', 'ISO 8601']], l: ['Datumsformat', 'Date format'], eff: 'display' }],
  system: [{ custom: 'version' }, { p: 'system.updates', type: 'select', opts: [['notify', ['Benachrichtigen', 'Notify']], ['auto', ['Nachts automatisch installieren', 'Install automatically at night']], ['off', ['Aus', 'Off']]], l: ['Updates', 'Updates'], eff: 'now' },
    { act: 'restartStation', ic: 'power', l: ['Station neu starten', 'Restart station'], risk: 'restart', comp: ['die ganze Station', 'the whole station'] },
    { adv: 1, p: 'system.ntp', type: 'text', l: ['Zeitserver (NTP)', 'Time server (NTP)'], eff: 'now', risk: 'restart', comp: ['den Zeitdienst', 'the time service'] },
    { adv: 1, p: 'system.logLevel', type: 'select', opts: [['info', 'info'], ['debug', 'debug'], ['warn', 'warn']], l: ['Log-Stufe', 'Log level'], eff: 'now' },
    { adv: 1, act: 'factoryReset', ic: 'trash', l: ['Auf Werkseinstellungen zurücksetzen', 'Reset to factory settings'], risk: 'delete', comp: ['alle Einstellungen und Aufnahmen', 'all settings and recordings'] }],
};
const FIELDS = {}; Object.keys(SCHEMA).forEach((k) => SCHEMA[k].forEach((f) => { if (f.p) FIELDS[f.p] = f; }));
FIELDS['meta.template'] = { p: 'meta.template', l: ['Vorlage', 'Template'], comp: ['', ''] };
let ADV = {}; try { ADV = JSON.parse(store.get('adv', '{}')) || {}; } catch (e) { ADV = {}; }
const fid = (p) => 'f-' + p.replace(/\./g, '-');
const tplVal = (p) => TPL[CFG.meta.template][p];
const riskOf = (f, v, o) => (typeof f.risk === 'function' ? f.risk(v, o) : f.risk || 'safe');
const dirtyList = () => Object.values(FIELDS).filter((f) => getP(CFG, f.p) !== getP(SAVED, f.p));
const riskLbl = (r, comp) => '<span class="risk ' + r + '">' + I({ restart: 'refresh', stop: 'stop', delete: 'trash' }[r], 13) + esc(t('risk.' + r, { c: tx(comp) })) + '</span>';
function fmtVal(f, v) { if (f.type === 'switch') return t(v ? 'g.on' : 'g.off'); if (f.type === 'select') { const o = f.opts.find((x) => String(x[0]) === String(v)); return o ? tx(o[1]) : v; } if (f.fmt) return f.fmt(v); return String(v) + (f.unit ? ' ' + f.unit : ''); }
function fieldCtl(f) {
  const v = getP(CFG, f.p), id = fid(f.p), dp = ' data-p="' + f.p + '"';
  if (f.type === 'switch') return '<span class="sw"><input type="checkbox" role="switch" id="' + id + '" data-ch="cfg"' + dp + (v ? ' checked' : '') + '><span class="tr"></span></span>';
  if (f.type === 'select') return '<select class="fld" id="' + id + '" data-ch="cfg"' + dp + '>' + f.opts.map((o) => '<option value="' + esc(o[0]) + '"' + (String(v) === String(o[0]) ? ' selected' : '') + '>' + esc(tx(o[1])) + '</option>').join('') + '</select>';
  if (f.type === 'range') return '<input type="range" id="' + id + '" min="' + f.min + '" max="' + f.max + '" step="' + f.step + '" value="' + v + '" data-in="cfg"' + dp + '><output class="mono" for="' + id + '" id="' + id + '-o" style="min-width:52px">' + f.fmt(v) + '</output>';
  if (f.type === 'number') return '<input class="fld w-s" type="number" id="' + id + '"' + (f.min != null ? ' min="' + f.min + '" max="' + f.max + '"' : '') + ' step="' + (f.step || 1) + '" value="' + esc(v) + '" data-in="cfg"' + dp + '>' + (f.unit ? '<span class="muted small">' + esc(f.unit) + '</span>' : '');
  if (f.type === 'time') return '<input class="fld w-s" type="time" id="' + id + '" value="' + esc(v) + '" data-ch="cfg"' + dp + '>';
  return '<input class="fld ' + (f.wide ? 'w-l' : 'w-m') + '" type="text" id="' + id + '" value="' + esc(v) + '" data-in="cfg"' + dp + ' autocomplete="off" spellcheck="false">';
}
const CUSTOM = {
  password: () => '<div class="srow"><div><div class="t">' + tx(['Passwort ändern', 'Change password']) + '</div><div class="eff"><span class="risk">' + I('clock', 13) + t('eff.login') + '</span></div></div><div class="v"><form class="stack" style="gap:8px;width:min(320px,100%)" data-form="pw" autocomplete="off"><div><label class="lbl" for="pw-cur">' + tx(['Aktuelles Passwort', 'Current password']) + '</label><input class="fld w-l" id="pw-cur" type="password" autocomplete="current-password"></div><div><label class="lbl" for="pw-new">' + t('ws.pw') + '</label><input class="fld w-l" id="pw-new" type="password" autocomplete="new-password"></div><div><label class="lbl" for="pw-rep">' + t('ws.pw2') + '</label><input class="fld w-l" id="pw-rep" type="password" autocomplete="new-password"></div><button type="button" class="btn" data-act="pwChange">' + I('key', 16) + tx(['Passwort ändern', 'Change password']) + '</button></form></div></div>',
  sessions: () => '<div class="srow"><div><div class="t">' + tx(['Angemeldete Geräte', 'Signed-in devices']) + '</div><div class="d">' + deo('Beende Sitzungen, die du nicht kennst.') + '</div></div><div class="v" style="display:grid;gap:6px;justify-items:stretch;min-width:min(320px,100%)">' + S.settings.sessions.map((x, i) => '<div class="row nw" style="border:1px solid var(--line);border-radius:10px;padding:6px 8px 6px 12px">' + I('lock', 16) + '<div class="grow"><b style="font-weight:500;font-size:14px">' + esc(x.device) + '</b><div class="xs muted">' + F.ago(x.t) + '</div></div>' + (x.current ? '<span class="tag good">' + tx(['Dieses Gerät', 'This device']) + '</span>' : '<button type="button" class="btn sm" data-act="sessEnd" data-i="' + i + '">' + t('nav.abmelden') + '</button>') + '</div>').join('') + '</div></div>',
  lang: () => '<div class="srow"><div><div class="t" id="lang-l">' + tx(['Sprache der Oberfläche', 'Interface language']) + '</div><div class="eff"><span class="risk">' + I('clock', 13) + t('eff.now') + '</span></div></div><div class="v"><div class="seg" role="group" aria-labelledby="lang-l"><button type="button" data-act="lang" data-v="de" aria-pressed="' + (L === 'de') + '">Deutsch</button><button type="button" data-act="lang" data-v="en" aria-pressed="' + (L === 'en') + '">English</button></div></div></div>',
  version: () => '<div class="srow"><div><div class="t">' + t('in.version') + ' <span class="mono">' + S.station.version + '</span></div><div class="d">' + esc(S.station.build) + ' · Update <span class="mono">' + S.settings.updates.available + '</span>: ' + deo(S.settings.updates.notes) + '</div><div class="eff">' + riskLbl('restart', ['die ganze Station', 'the whole station']) + '</div></div><div class="v"><button type="button" class="btn pri" data-act="setAction" data-a="update">' + I('refresh', 16) + tx(['Update installieren', 'Install update']) + '</button></div></div>',
};
function rowHtml(f) {
  if (f.custom) return CUSTOM[f.custom]();
  if (f.mod) { const id = 'f-mod-' + f.mod, on = !!SAVED.modules[f.mod]; return '<div class="srow"><div><div class="t"><label for="' + id + '">' + esc(tx(f.l)) + '</label></div><div class="d">' + deo(f.d) + '</div><div class="eff"><span class="risk">' + I('clock', 13) + t('eff.now') + '</span>' + (f.soon ? '<span class="tag">' + t('um.soon') + '</span>' : '') + '</div></div><div class="v"><span class="sw"><input type="checkbox" role="switch" id="' + id + '" data-ch="mod" data-m="' + f.mod + '"' + (on ? ' checked' : '') + (f.soon ? ' disabled' : '') + '><span class="tr"></span></span></div></div>'; }
  if (f.act) return '<div class="srow"><div><div class="t">' + esc(tx(f.l)) + '</div><div class="eff">' + riskLbl(f.risk, f.comp) + '</div></div><div class="v"><button type="button" class="btn' + (f.risk === 'delete' ? ' dng' : '') + '" data-act="setAction" data-a="' + f.act + '">' + I(f.ic, 16) + esc(tx(f.l)) + '</button></div></div>';
  const id = fid(f.p), v = getP(CFG, f.p), tv = tplVal(f.p), dev = tv !== undefined && tv !== v;
  return '<div class="srow' + (v !== getP(SAVED, f.p) ? ' dirty' : '') + '" data-f="' + f.p + '"><div><div class="t"><label for="' + id + '">' + esc(tx(f.l)) + '</label></div>' + (f.d ? '<div class="d">' + deo(f.d) + '</div>' : '') +
    '<div class="eff"><span class="risk">' + I('clock', 13) + t('eff.' + f.eff) + '</span>' + (f.risk ? riskLbl(f.rl || f.risk, f.comp) : '') + '<span class="dev" data-dev' + (dev ? '' : ' hidden') + '>' + I('flag', 13) + t('set.dev') + '</span>' +
    (tv !== undefined ? '<button type="button" class="btn sm ghost" data-act="tplReset" data-p="' + f.p + '" data-dev' + (dev ? '' : ' hidden') + '>' + t('b.reset') + ': ' + esc(fmtVal(f, tv)) + '</button>' : '') + '</div></div><div class="v">' + fieldCtl(f) + '</div></div>';
}
function secHtml(sec) {
  const fs = SCHEMA[sec], adv = fs.filter((f) => f.adv);
  return '<section class="card" id="sec-' + sec + '"><div class="card-h" style="padding-bottom:12px;border-bottom:1px solid var(--line)">' + I(SECI[sec], 18) + '<h2>' + t('sec.' + sec) + '</h2></div>' + fs.filter((f) => !f.adv).map(rowHtml).join('') +
    '<details class="more" data-sec="' + sec + '"' + (ADV[sec] ? ' open' : '') + '><summary>' + I('chevron-down', 16) + t('set.moreSet') + ' <span class="muted small">(' + adv.length + ')</span></summary>' + adv.map(rowHtml).join('') + '</details></section>';
}
const tplBlock = () => '<section class="card pad"><div class="row" style="margin-bottom:10px"><span class="eyebrow grow">' + t('set.tpl') + '</span><span class="xs muted">' + I('flag', 13) + ' ' + t('set.dev') + '</span></div><div class="tpl" role="group" aria-label="' + t('set.tpl') + '">' + Object.keys(TPL).map((k) => '<button type="button" data-act="tpl" data-tplbtn="' + k + '" data-v="' + k + '" aria-pressed="' + (CFG.meta.template === k) + '"><b>' + t('tpl.' + k) + '</b><span>' + t('tpl.' + k + '.d') + '</span></button>').join('') + '</div></section>';
const riskLegend = () => '<div class="row small" style="margin-top:12px;gap:6px 16px"><span class="eyebrow">' + t('set.rl') + '</span><span class="risk">' + I('check', 13) + t('set.rl.safe') + '</span><span class="risk">' + I('refresh', 13) + t('set.rl.restart') + '</span><span class="risk">' + I('stop', 13) + t('set.rl.stop') + '</span><span class="risk delete">' + I('trash', 13) + t('set.rl.delete') + '</span></div>';
const saveBar = () => '<div class="savebar glass" id="savebar" role="region" aria-label="' + esc(t('b.save')) + '" hidden><span id="sb-n" class="grow" style="font-weight:500"></span><button type="button" class="btn" data-act="cfgDiscard">' + t('b.discard') + '</button><button type="button" class="btn pri" data-act="cfgSave">' + t('b.save') + '</button></div>';
function updateDirty() {
  const ds = dirtyList(), sb = $('#savebar'); if (sb) { sb.hidden = !ds.length; $('#sb-n').textContent = tn('set.changes', ds.length); }
  $$('.srow[data-f]').forEach((r) => { const p = r.dataset.f, v = getP(CFG, p), tv = tplVal(p), dev = tv !== undefined && tv !== v; r.classList.toggle('dirty', v !== getP(SAVED, p)); $$('[data-dev]', r).forEach((e) => { e.hidden = !dev; }); });
  $$('[data-tplbtn]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.tplbtn === CFG.meta.template)));
}
VIEWS.einstellungen = {
  title: () => (!WIDE && SECS.includes(ST.route.sec) ? t('sec.' + ST.route.sec) : t('nav.einstellungen')),
  back: () => (!WIDE && SECS.includes(ST.route.sec) ? { href: '#einstellungen', label: t('nav.einstellungen') } : !WIDE ? { href: '#mehr', label: t('nav.mehr') } : null),
  render() {
    const sec = SECS.includes(ST.route.sec) ? ST.route.sec : null, cur = sec || ST.setSec;
    if (!WIDE && !sec) return '<div class="page">' + pageHead(t('nav.einstellungen'), chipOwn()) + tplBlock() + riskLegend() + '<div class="ios" style="margin-top:16px">' + SECS.map((s) => '<a href="#einstellungen-' + s + '"><span class="ii">' + I(SECI[s], 18) + '</span>' + t('sec.' + s) + '<span class="iv">' + I('chevron-right', 18) + '</span></a>').join('') + '</div>' + saveBar() + '</div>';
    if (!WIDE) return '<div class="page">' + pageHead(t('sec.' + cur), chipOwn()) + secHtml(cur) + saveBar() + '</div>';
    return '<div class="page">' + pageHead(t('nav.einstellungen'), chipOwn(), deo('Die Seite ist aus einem Schema erzeugt. Jedes Feld nennt seine Wirkung; riskante Änderungen fragen beim Speichern nach. Module wirken sofort.')) + tplBlock() + riskLegend() +
      '<div class="set" style="margin-top:18px"><nav class="set-nav" aria-label="' + t('set.sections') + '">' + SECS.map((s) => '<a href="#einstellungen-' + s + '"' + (s === cur ? ' aria-current="page"' : '') + '>' + I(SECI[s], 18) + t('sec.' + s) + '</a>').join('') + '</nav><div style="min-width:0">' + secHtml(cur) + saveBar() + '</div></div></div>';
  },
  mount() { updateDirty(); $$('details.more').forEach((d) => d.addEventListener('toggle', () => { ADV[d.dataset.sec] = d.open; store.set('adv', JSON.stringify(ADV)); })); },
};

/* Mehr (compact), notifications, export, about */
VIEWS.mehr = {
  title: () => t('nav.mehr'),
  render() {
    const u = unread(), it = (href, ic, k, val, act) => (act ? '<button type="button" data-act="' + act + '">' : '<a href="' + href + '">') + '<span class="ii">' + I(ic, 18) + '</span>' + t(k) + '<span class="iv">' + (val || '') + I('chevron-right', 18) + '</span>' + (act ? '</button>' : '</a>');
    return '<div class="page">' + pageHead(t('nav.mehr')) + '<div class="ios">' + it('#umwelt', 'weather', 'nav.umwelt') + it('#zeitleiste', 'activity', 'nav.zeitleiste') + it('#einstellungen', 'settings', 'nav.einstellungen') + it('#benachrichtigungen', 'bell', 'nav.benachrichtigungen', u ? '<span class="tag">' + u + '</span>' : '') + it('#export', 'share', 'nav.export') + '</div>' +
      '<div class="ios-h">' + t('nav.sprache') + ' · ' + t('nav.theme') + '</div><div class="ios">' + it('', 'globe', 'nav.sprache', t('lang.' + L), 'langSheet') + it('', isDark() ? 'moon' : 'sun', 'nav.theme', t('th.' + ST.theme), 'themeSheet') + '</div>' +
      '<div class="ios-h">' + t('nav.konto') + '</div><div class="ios">' + it('#ersteinrichtung', 'sparkles', 'nav.ersteinrichtung') + it('#info', 'info', 'nav.info') + it('#anmelden', 'lock', 'nav.abmelden') + '</div><p class="foot">' + t('g.credit') + '</p></div>';
  },
};
function noteLi(n, mini) {
  const ago = '<span>' + F.dt(n.t) + ' · ' + F.ago(n.t) + '</span>', unr = n.read ? '' : '<i class="unr" aria-label="' + esc(tx(['ungelesen', 'unread'])) + '"></i>';
  if (n.kind === 'warn') { const c = n.w.level === 'warn' ? 'warn' : 'info'; return mini ? '<a class="mi" href="' + n.w.where + '" style="align-items:flex-start;padding:8px 10px">' + unr + '<span style="color:var(--' + c + ')">' + I(n.w.level === 'warn' ? 'warning' : 'info', 18) + '</span><span class="small" style="white-space:normal">' + esc(warnText(n.w)) + '<span class="xs muted" style="display:block">' + F.ago(n.t) + '</span></span></a>' : '<div class="li">' + unr + '<span style="color:var(--' + c + ')">' + I(n.w.level === 'warn' ? 'warning' : 'info', 20) + '</span><div class="tx"><b style="white-space:normal">' + esc(warnText(n.w)) + '</b>' + ago + '</div><a class="btn sm" href="' + n.w.where + '">' + t('b.view') + '</a></div>'; }
  const d = n.d, s = byId(d.species), txt = t('al.det', { sp: spName(s), conf: F.pct(d.conf), mic: micOf(d.mic).name });
  return mini ? '<a class="mi" href="#erkennung-' + detNo(d) + '" style="align-items:flex-start;padding:8px 10px">' + unr + I(d.kind, 18) + '<span class="small" style="white-space:normal">' + esc(txt) + '<span class="xs muted" style="display:block">' + F.ago(n.t) + '</span></span></a>' : '<div class="li">' + unr + playBtn(d.id, spName(s)) + '<div class="tx"><b>' + esc(txt) + '</b>' + ago + '</div><a class="btn sm" href="#erkennung-' + detNo(d) + '">' + t('b.view') + '</a></div>';
}
VIEWS.benachrichtigungen = {
  title: () => t('no.title'), back: () => (!WIDE ? { href: '#mehr', label: t('nav.mehr') } : null),
  render() {
    const f = ST.notesF, list = NOTES.filter((n) => f === 'all' || n.kind === f);
    return '<div class="page">' + pageHead(t('no.title'), chipNow()) + '<div class="row" style="margin-bottom:12px"><div class="seg" role="group" aria-label="' + t('b.filter') + '">' + [['all', 'f.allr'], ['warn', 'no.warn'], ['det', 'no.det']].map((x) => '<button type="button" data-act="notesF" data-v="' + x[0] + '" aria-pressed="' + (f === x[0]) + '">' + t(x[1]) + '</button>').join('') + '</div><span class="grow"></span><button type="button" class="btn sm" data-act="markRead">' + I('check', 14) + t('b.markread') + '</button></div>' +
      '<div class="card" style="padding:0 14px">' + (list.length ? '<div class="lst">' + list.map((n) => noteLi(n)).join('') + '</div>' : empty('bell', t('no.empty'), '')) + '</div><p class="small" style="margin-top:12px"><a href="#einstellungen-benachrichtigungen">' + t('sec.benachrichtigungen') + ' ›</a></p></div>';
  },
};
function exportBody() {
  const n = curDets().length;
  return '<fieldset style="border:0;padding:0;margin:0;display:grid;gap:8px"><legend class="lbl" style="padding:0">' + t('ex.fmt') + '</legend>' + ['csv', 'clips'].map((k) => '<label class="row nw" for="ex-' + k + '" style="gap:12px;min-height:52px;border:1px solid var(--line);border-radius:12px;padding:8px 12px;cursor:pointer"><input type="radio" name="exf" id="ex-' + k + '" value="' + k + '" data-ch="exFmt"' + (ST.ex.fmt === k ? ' checked' : '') + '><span><b style="font-weight:500">' + t('ex.' + k) + '</b><span class="xs muted" style="display:block">' + (k === 'csv' ? DCOLS.filter((c) => c.k !== 'play').map((c) => t(c.h)).join(', ') + ', ' + t('col.model') : '3 s ± ' + SAVED.detect.clipPad + ' s · FLAC') + '</span></span></label>').join('') + '</fieldset>' +
    '<div><div class="lbl">' + t('ex.scope') + '</div><div class="row">' + chipR() + '<span class="chip">' + t('g.' + ST.group) + '</span>' + (ST.det.sp ? '<span class="chip">' + esc(spName(byId(ST.det.sp))) + '</span>' : '') + '<span class="chip">≥ ' + F.pct(ST.det.min) + '</span></div><p class="small muted" style="margin:6px 0 0">' + t('ex.count', { n: F.n(n) }) + '</p></div>' +
    (ST.ex.busy === 1 ? '<div><div class="bar" style="height:10px"><i id="ex-bar" style="width:5%"></i></div><p class="small" style="margin-top:6px">' + t('ex.busy') + '</p></div>' : ST.ex.busy === 2 ? '<div class="note info">' + I('check', 18) + '<div>' + t('ex.done') + '</div></div>' : '') +
    '<div class="row" style="justify-content:flex-end"><button type="button" class="btn pri" data-act="exGo"' + (ST.ex.busy === 1 ? ' disabled' : '') + '>' + I('share', 16) + t('ex.go') + '</button></div>';
}
VIEWS.export = { title: () => t('nav.export'), back: () => (!WIDE ? { href: '#mehr', label: t('nav.mehr') } : null), render() { return '<div class="page">' + pageHead(t('nav.export'), chipR()) + '<div class="card pad stack" style="max-width:640px">' + exportBody() + '</div></div>'; } };
VIEWS.info = {
  title: () => t('nav.info'), back: () => (!WIDE ? { href: '#mehr', label: t('nav.mehr') } : null),
  render() {
    return '<div class="page">' + pageHead(t('nav.info')) + '<div class="card pad stack" style="max-width:720px"><div class="wordmark">Silvasonic</div><p>' + esc(t('in.mock')) + '</p><dl class="kv"><dt>' + t('in.version') + '</dt><dd class="mono">' + S.station.version + ' · ' + esc(S.station.build) + '</dd><dt>' + t('in.hw') + '</dt><dd>' + esc(S.station.hardware) + '</dd><dt>' + t('in.host') + '</dt><dd class="mono small" style="word-break:break-all">' + S.station.host + '<br>' + S.station.tailnet + '</dd><dt>ID</dt><dd class="mono">' + S.station.id + '</dd></dl><hr>' +
      '<h2>' + t('in.credits') + '</h2><p class="small">' + t('g.credit') + '</p><h2>' + t('in.licenses') + '</h2><p class="small muted">Geist, Geist Mono: SIL Open Font License 1.1 · BirdNET: CC BY-NC-SA 4.0 · BatDetect2: CC BY-NC 4.0 · Open-Meteo: CC BY 4.0</p></div></div>';
  },
};

/* first-time setup (single column, three steps) and sign-in, both without the shell */
const WZ = {
  1: () => '<h2>' + t('ws.s1') + '</h2><p class="small muted" style="margin:0">' + deo('Ersetze das Startpasswort vom Gehäuse-Aufkleber. Mindestens 12 Zeichen.') + '</p><div><label class="lbl" for="wz-pw">' + t('ws.pw') + '</label><input class="fld w-l" id="wz-pw" type="password" autocomplete="new-password"></div><div><label class="lbl" for="wz-pw2">' + t('ws.pw2') + '</label><input class="fld w-l" id="wz-pw2" type="password" autocomplete="new-password"></div>',
  2: () => '<h2>' + t('ws.s2') + '</h2><div style="height:200px;border-radius:12px;overflow:hidden;background:var(--surface-2);cursor:crosshair" data-act="wizMap" role="img" aria-label="' + esc(t('ws.mapHint')) + '">' + V.sitemap({ mics: [], seed: 21 }) + '</div><p class="xs muted" style="margin:0">' + t('ws.mapHint') + '</p><div class="row"><div><label class="lbl" for="wz-lat">' + t('ws.lat') + '</label><input class="fld w-s" id="wz-lat" type="number" step="0.0001" value="' + SAVED.station.lat + '"></div><div><label class="lbl" for="wz-lon">' + t('ws.lon') + '</label><input class="fld w-s" id="wz-lon" type="number" step="0.0001" value="' + SAVED.station.lon + '"></div><div><label class="lbl" for="wz-tz">' + t('ws.tz') + '</label><select class="fld" id="wz-tz"><option>Europe/Berlin</option><option>Europe/Vienna</option><option>UTC</option></select></div></div>',
  3: () => '<h2>' + t('ws.s3') + '</h2><div class="eyebrow">' + t('ws.found') + '</div><div class="lst">' + MICS.concat(ST.pending ? [{ name: S.pendingDevices[0].model, model: 'USB ' + S.pendingDevices[0].usb, profile: S.pendingDevices[0].suggestedProfile, pend: true }] : []).map((m, i) => '<label class="li" for="wz-m' + i + '" style="cursor:pointer"><input type="checkbox" id="wz-m' + i + '" checked><div class="tx"><b>' + esc(m.name) + '</b><span>' + esc(m.model) + '</span></div><span class="tag' + (m.pend ? ' new' : '') + '">' + esc(m.profile) + '</span></label>').join('') + '</div>',
};
VIEWS.ersteinrichtung = {
  bare: true, title: () => t('ws.title'),
  render() {
    const s = ST.wiz;
    return '<div class="bare"><div class="col"><div class="row"><span class="mark">' + I('live', 20) + '</span><span class="grow"></span><a class="btn ghost sm" href="#uebersicht">' + I('x', 16) + t('b.close') + '</a></div><div class="wordmark">Silvasonic</div><h1 style="font-size:28px">' + t('ws.title') + '</h1><div class="note info">' + I('eye', 18) + '<div>' + t('ws.view') + '</div></div>' +
      '<div><div class="row" style="justify-content:space-between"><span class="eyebrow">' + t('ws.step', { a: s, b: 3 }) + '</span><span class="small">' + t('ws.s' + s) + '</span></div><div class="steps" aria-hidden="true" style="margin-top:8px">' + [1, 2, 3].map((i) => '<span class="' + (i <= s ? 'on' : '') + '"></span>').join('') + '</div></div><section class="card pad stack">' + WZ[s]() + '</section>' +
      '<div class="row">' + (s > 1 ? '<button type="button" class="btn" data-act="wiz" data-v="-1">' + I('chevron-left', 16) + t('b.back') + '</button>' : '') + '<span class="grow"></span><button type="button" class="btn pri" data-act="wiz" data-v="1">' + (s < 3 ? t('b.next') + I('chevron-right', 16) : t('ws.finish')) + '</button></div></div></div>';
  },
};
VIEWS.anmelden = {
  bare: true, title: () => t('li.title'),
  render() {
    return '<div class="login"><img src="' + heroSrc() + '" alt=""><div class="stack" style="width:min(420px,100%);gap:16px"><div class="wordmark">Silvasonic</div><form class="hero-card" id="login-f" novalidate><div class="row"><span class="mark">' + I('live', 20) + '</span><span class="small">' + t('li.local', { h: S.station.host }) + '</span></div><div style="font-weight:600;font-size:20px">' + esc(SAVED.station.name) + '</div>' +
      '<div><label class="lbl" for="li-pw">' + t('li.pw') + '</label><input class="fld w-l" id="li-pw" type="password" autocomplete="current-password"></div><div class="small" id="li-err" role="alert"></div><button type="submit" class="btn pri big">' + t('li.title') + '</button><p class="small" style="margin:0">' + deo('Kein Konto nötig. Das Passwort wurde bei der Ersteinrichtung festgelegt.') + '</p>' +
      '<div class="row"><button type="button" class="btn ghost sm" data-act="lang">' + I('globe', 16) + (L === 'de' ? 'English' : 'Deutsch') + '</button><span class="grow"></span><a class="btn ghost sm" href="#ersteinrichtung">' + t('nav.ersteinrichtung') + '</a></div></form></div></div>';
  },
  mount() { $('#login-f').addEventListener('submit', (e) => { e.preventDefault(); if (!$('#li-pw').value) { $('#li-err').textContent = t('li.err'); $('#li-pw').focus(); return; } go('#uebersicht'); }); },
};

/* ---------- 13. command palette (dialog on desktop, search sheet on iPhone) ---------- */
const PAL = { q: '', i: 0, items: [] };
function palItems(q) {
  const n = norm(q.trim()), out = [], add = (grp, label, sub, icon, run, kw) => { if (!n || norm(label + ' ' + (sub || '') + ' ' + (kw || '')).includes(n)) out.push({ grp, label, sub, icon, run }); };
  if (n) S.species.filter((s) => modK(s.kind)).forEach((s) => add('pal.species', spName(s), s.sci, s.kind, () => go('#art-' + s.id), s.de + ' ' + s.en));
  if (n) MICS.forEach((m) => add('pal.mics', m.name, m.model, 'mic', () => { go('#station-mikrofone'); setTimeout(() => select({ t: 'mic', id: m.id }), 30); }));
  [['#uebersicht', 'nav.uebersicht', 'dashboard'], [entHref(null, 'arten'), 'tab.arten', 'leaf'], [entHref(null, 'erkennungen'), 'tab.erkennungen', 'list'], [entHref(null, 'statistik'), 'tab.statistik', 'chart'], ['#zeitleiste', 'nav.zeitleiste', 'activity'], ['#live', 'nav.live', 'live'], ['#umwelt', 'nav.umwelt', 'weather'],
    ['#station-mikrofone', 'st.mikrofone', 'mic'], ['#station-speicher', 'st.speicher', 'storage'], ['#station-diagnose', 'st.diagnose', 'terminal'], ['#benachrichtigungen', 'nav.benachrichtigungen', 'bell'], ['#ersteinrichtung', 'nav.ersteinrichtung', 'sparkles'], ['#info', 'nav.info', 'info']]
    .forEach((x) => add('pal.nav', t(x[1]), '', x[2], () => go(x[0])));
  SECS.forEach((s) => add('pal.nav', t('nav.einstellungen') + ': ' + t('sec.' + s), '', SECI[s], () => go('#einstellungen-' + s)));
  RANGES.filter((k) => k !== 'eigen').forEach((k) => add('pal.act', t('act.range', { r: t('r.' + k) }), '', 'calendar', () => setRange(k)));
  groupsAvail().forEach((g) => add('pal.act', t('act.group', { g: t('g.' + g) }), '', g === 'all' ? 'layers' : g, () => { ST.group = g; go(entHref(g, tabsFor(g).includes(ST.tab) ? ST.tab : 'ueberblick')); }));
  MICS.forEach((m) => add('pal.act', t(m.enabled ? 'act.mute' : 'act.unmute', { m: m.name }), m.enabled ? t('risk.stop') : '', m.enabled ? 'mic-off' : 'mic', () => micToggle(m, !m.enabled)));
  ['de', 'en'].filter((l) => l !== L).forEach((l) => add('pal.act', t('act.lang', { l: t('lang.' + l) }), '', 'globe', () => setLang(l), 'language sprache english deutsch'));
  ['system', 'light', 'dark'].forEach((th) => add('pal.act', t('act.theme', { t: t('th.' + th) }), '', th === 'dark' ? 'moon' : 'sun', () => setTheme(th), 'theme hell dunkel'));
  add('pal.act', t('act.export'), '', 'share', () => ACT.export());
  return out;
}
function palList() {
  PAL.items = palItems(PAL.q); PAL.i = clamp(PAL.i, 0, Math.max(0, PAL.items.length - 1)); let grp = '';
  return PAL.items.length ? PAL.items.map((it, i) => (it.grp !== grp ? '<div class="mi-h" role="presentation">' + t((grp = it.grp)) + '</div>' : '') + '<button type="button" class="mi' + (i === PAL.i ? ' act' : '') + '" role="option" id="pal-o' + i + '" aria-selected="' + (i === PAL.i) + '" data-act="palRun" data-i="' + i + '">' + I(it.icon, 18) + '<span class="ell">' + esc(it.label) + '</span>' + (it.sub ? '<small class="ell" style="max-width:45%"><i>' + esc(it.sub) + '</i></small>' : '') + '</button>').join('') : '<p class="small muted" style="padding:14px">' + t('pal.none') + '</p>';
}
function openPalette() {
  if (OV.o && OV.o.key === 'pal') return;
  openOv({ key: 'pal', title: t('pal.title'), size: 'large', flush: 1, wide: 620, focus: '#pal-q',
    body: () => '<div class="pal-in">' + I('search', 20) + '<label class="sr" for="pal-q">' + t('pal.ph') + '</label><input id="pal-q" type="search" role="combobox" aria-expanded="true" aria-controls="pal-r" aria-autocomplete="list" aria-activedescendant="pal-o0" autocomplete="off" spellcheck="false" placeholder="' + esc(t('pal.ph')) + '" value="' + esc(PAL.q) + '" data-in="pal">' + (WIDE ? '<kbd>Esc</kbd>' : '') + '</div><div class="pal-r" id="pal-r" role="listbox" aria-label="' + esc(t('pal.title')) + '">' + palList() + '</div>' });
}
function palMove(d) {
  if (!PAL.items.length) return; PAL.i = (PAL.i + d + PAL.items.length) % PAL.items.length;
  $$('#pal-r [role=option]').forEach((b, i) => { b.classList.toggle('act', i === PAL.i); b.setAttribute('aria-selected', String(i === PAL.i)); });
  const a = $('#pal-o' + PAL.i); if (a) a.scrollIntoView({ block: 'nearest' }); const q = $('#pal-q'); if (q) q.setAttribute('aria-activedescendant', 'pal-o' + PAL.i);
}
function palRun(i) { const it = PAL.items[i]; if (!it) return; closeOv(true); PAL.q = ''; it.run(); }

/* ---------- 14. actions (delegated: data-act click, data-ch change, data-in input) ---------- */
const ACT = {}, CH = {}, IN = {};
function setRange(k) { if (k === 'eigen') return; ST.range = k; CELLC = null; closePanel(); rerender(); }
function setTheme(th) { ST.theme = th; store.set('theme', th); applyTheme(); closePop(); rerender(); if (OV.o) updOv(); }
function setLang(l) { L = l; ST.lang = l; store.set('lang', l); document.documentElement.lang = l; CFG.language.ui = SAVED.language.ui = l; closePop(); rerender(); if (OV.o) { const h = $('#ov-t'); updOv(); if (h && OV.o.key === 'sel') { const sb = selBody(); if (sb) h.textContent = sb.title; } } }
function setMod(k, on) { SAVED.modules[k] = on; CFG.modules[k] = on; CELLC = null; if (!groupsAvail().includes(ST.group)) ST.group = 'all'; if (k === 'live' && !on) stopLive(); rerender(); }
function setMic(m, on, quiet) { m.enabled = on; m.status = on ? 'recording' : 'off'; if (on) delete OFFAT[m.id]; else OFFAT[m.id] = S.now(); if (!quiet) toast(esc(t(on ? 'mic.onT' : 'mic.offT', { m: m.name })), { icon: on ? 'mic' : 'mic-off', act: { label: t('b.undo'), fn: () => setMic(m, !on, true) } }); if (!on && ST.live.mic === m.id && LV.on) stopLive(); rerender(); }
function micToggle(m, on) { if (on) setMic(m, true); else askRisk('stop', m.name, () => setMic(m, false)); }
function updDlist() { const el = $('#dlist'); if (el) { el.innerHTML = dlistHtml(); paint(el); syncPlay(); markSel(); } }
function updBell() { const u = unread(); $$('[data-act="bell"], #chead a[href="#benachrichtigungen"]').forEach((b) => { let d = $('.dot', b); if (u) { if (!d) { d = document.createElement('span'); d.className = 'dot'; b.appendChild(d); } d.textContent = u; } else if (d) d.remove(); b.setAttribute('aria-label', t('no.title') + (u ? ', ' + u : '')); }); }
function afterRev() { refreshSel(); updDlist(); if (ST.route.v === 'zeitleiste' && WIDE) renderDock(); }
function navList() { return ST.route.v === 'zeitleiste' ? dockList() : curDets().slice(0, ST.det.shown); }
function review(id, v, adv) {
  const prev = REV[id]; REV[id] = v; afterRev();
  toast(esc(t('rv.saved', { v: t('rv.' + v) })), { icon: v === 'ok' ? 'check' : 'x', act: { label: t('b.undo'), fn: () => { if (prev === undefined) delete REV[id]; else REV[id] = prev; afterRev(); } } });
  if (adv && WIDE) { const list = navList(), i = list.findIndex((x) => x.id === id), nx = list.slice(i + 1).find((x) => revOf(x) === 'none'); if (nx) { select({ t: 'det', id: nx.id }); const r = $('[data-det="' + nx.id + '"]', $('#main')); if (r) r.scrollIntoView({ block: 'nearest' }); } }
}
function openChooser(id) { const c = $('#chooser'); if (!c) return; c.hidden = !c.hidden; if (!c.hidden) { c.innerHTML = chooserHtml(id, ''); const q = $('#ch-q'); if (q) q.focus(); } }
function copyText(s, field) {
  const ok = () => toast(esc(t('d.copied')), { icon: 'link' }), fb = () => { if (field) { field.focus(); field.select(); } toast(esc(t('d.copysel')) + (field ? '' : '<br><span class="mono xs" style="word-break:break-all">' + esc(s) + '</span>'), { icon: 'link' }); };
  try { if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(s).then(ok, fb); return; } } catch (e) { /* fall back to selecting the text */ } fb();
}
function rangeMenuHtml() {
  const b = RB('eigen');
  return '<div class="mi-h">' + t('r.label') + '</div>' + RANGES.filter((k) => k !== 'eigen').map((k) => '<button type="button" class="mi" role="menuitemradio" aria-checked="' + (ST.range === k) + '" data-act="range" data-r="' + k + '">' + esc(k === 'saison' ? t('r.saisonL') : t('r.' + k)) + '</button>').join('') +
    '<div class="mi-h">' + t('r.eigen') + '</div><div class="stack" style="padding:4px 10px 10px;gap:8px"><div class="row nw"><div class="grow"><label class="lbl" for="rc-from">' + t('r.from') + '</label><input class="fld w-l" type="date" id="rc-from" min="2026-03-01" max="2026-06-13" value="' + ST.custom.from + '"></div><div class="grow"><label class="lbl" for="rc-to">' + t('r.to') + '</label><input class="fld w-l" type="date" id="rc-to" min="2026-03-01" max="2026-06-13" value="' + ST.custom.to + '"></div></div><button type="button" class="btn pri" data-act="rangeCustom">' + t('r.apply') + '</button>' + (b.ex ? '<span class="xs muted">' + t('r.ex') + '</span>' : '') + '</div>';
}
const themeMenuHtml = () => '<div class="mi-h">' + t('nav.theme') + '</div>' + ['system', 'light', 'dark'].map((th) => '<button type="button" class="mi" role="menuitemradio" aria-checked="' + (ST.theme === th) + '" data-act="theme" data-v="' + th + '">' + I(th === 'dark' ? 'moon' : th === 'light' ? 'sun' : 'gauge', 18) + t('th.' + th) + '</button>').join('');
const langMenuHtml = () => '<div class="mi-h">' + t('nav.sprache') + '</div>' + ['de', 'en'].map((l) => '<button type="button" class="mi" role="menuitemradio" aria-checked="' + (L === l) + '" data-act="lang" data-v="' + l + '">' + I('globe', 18) + t('lang.' + l) + '</button>').join('');
ACT.palette = () => openPalette();
ACT.palRun = (el) => palRun(+el.dataset.i);
ACT.range = (el) => { const k = el.dataset.r; if (k === 'eigen') { panel(el, t('r.eigen'), rangeMenuHtml()); return; } setRange(k); };
ACT.rangeMenu = (el) => panel(el, t('r.label'), rangeMenuHtml());
ACT.rangeSheet = (el) => panel(el, t('r.label'), rangeMenuHtml());
ACT.rangeCustom = () => { const f = $('#rc-from').value, to = $('#rc-to').value; if (!f || !to) return; ST.custom = f <= to ? { from: f, to } : { from: to, to: f }; ST.range = 'eigen'; CELLC = null; closePanel(); rerender(); };
ACT.bell = (el) => { openPop(el, '<div class="mi-h">' + t('no.title') + '</div>' + (NOTES.length ? NOTES.slice(0, 7).map((n) => noteLi(n, true)).join('') : '<p class="small muted" style="padding:10px">' + t('no.empty') + '</p>') + '<hr style="margin:6px 0"><a class="mi" href="#benachrichtigungen">' + I('list', 18) + t('b.all') + '</a><button type="button" class="mi" data-act="markRead">' + I('check', 18) + t('b.markread') + '</button>'); setTimeout(() => { NOTES.forEach((n) => { n.read = true; }); updBell(); }, 1500); };
ACT.markRead = () => { NOTES.forEach((n) => { n.read = true; }); closePop(); updBell(); if (ST.route.v === 'benachrichtigungen' || ST.route.v === 'mehr') rerender(); };
ACT.notesF = (el) => { ST.notesF = el.dataset.v; rerender(); };
ACT.lang = (el) => setLang(el.dataset.v || (L === 'de' ? 'en' : 'de'));
ACT.themeMenu = (el) => openPop(el, themeMenuHtml());
ACT.theme = (el) => { setTheme(el.dataset.v); if (OV.o && OV.o.key === 'themes') closeOv(); };
ACT.themeSheet = () => openOv({ key: 'themes', title: t('nav.theme'), body: themeMenuHtml });
ACT.langSheet = () => openOv({ key: 'langs', title: t('nav.sprache'), body: langMenuHtml });
ACT.userMenu = (el) => openPop(el, '<div class="mi-h">' + esc(S.station.user) + ' · ' + esc(S.station.host) + '</div><a class="mi" href="#einstellungen-konto">' + I('user', 18) + t('nav.konto') + '</a><a class="mi" href="#ersteinrichtung">' + I('sparkles', 18) + t('nav.ersteinrichtung') + '</a><button type="button" class="mi" data-act="lang">' + I('globe', 18) + t('nav.sprache') + ': ' + (L === 'de' ? 'English' : 'Deutsch') + '</button><a class="mi" href="#info">' + I('info', 18) + t('nav.info') + '</a><hr style="margin:6px 0"><a class="mi" href="#anmelden">' + I('lock', 18) + t('nav.abmelden') + '</a>');
ACT.group = (el) => { const g = el.dataset.v; ST.group = g; go(entHref(g, tabsFor(g).includes(ST.tab) ? ST.tab : 'ueberblick')); };
ACT.play = (el) => { const id = el.dataset.play; if (id.indexOf('sp:') === 0) playSp(id.slice(3)); else { const d = detById(id); if (d) playDet(d); } };
ACT.selDet = (el) => { const id = el.dataset.det || el.dataset.id; if (id) select({ t: 'det', id }); };
ACT.selMic = (el) => select({ t: 'mic', id: el.dataset.id });
ACT.selClear = () => { ST.sel = null; renderInsp(); markSel(); };
ACT.review = (el) => { if (el.dataset.v === 'other') openChooser(el.dataset.id); else review(el.dataset.id, el.dataset.v); };
ACT.reviewOther = (el) => { const id = el.dataset.id, prev = REV[id]; REV[id] = { other: el.dataset.sp }; afterRev(); toast(esc(t('rv.as', { sp: spName(byId(el.dataset.sp)) })), { icon: 'refresh', act: { label: t('b.undo'), fn: () => { if (prev === undefined) delete REV[id]; else REV[id] = prev; afterRev(); } } }); };
ACT.copyDet = (el) => copyText(location.href.split('#')[0] + '#erkennung-' + el.dataset.no);
ACT.copyStream = () => { const f = $('#lv-link'); copyText(f.value, f); };
ACT.dfReset = () => { ST.det = { sp: '', mic: '', min: 0.65, q: '', rv: '', shown: 60 }; if (OV.o && OV.o.key === 'df') updOv(); else rerender(); updDlist(); };
ACT.dfSheet = () => openOv({ key: 'df', title: t('b.filter'), body: () => detFilters(ST.group) + '<button type="button" class="btn pri" data-act="ovClose">' + t('b.done') + '</button>', onClose: () => rerender() });
ACT.detMore = () => { ST.det.shown += 60; updDlist(); };
ACT.showNew = () => { ST.newSince = 0; const nb = $('#newbanner'); if (nb) nb.innerHTML = ''; updDlist(); };
ACT.export = () => { ST.ex.busy = 0; openOv({ key: 'export', title: t('ex.title'), body: exportBody }); };
ACT.exGo = () => { ST.ex.busy = 1; const upd = () => { if (OV.o && OV.o.key === 'export') updOv(); else if (ST.route.v === 'export') rerender(); }; upd(); let p = 5; const iv = setInterval(() => { p += 19; const b = $('#ex-bar'); if (b) b.style.width = Math.min(100, p) + '%'; if (p >= 100) { clearInterval(iv); ST.ex.busy = 2; upd(); } }, 160); };
ACT.portRel = (el) => { ST.port.rel = el.dataset.v === '1'; rerender(); };
ACT.tlEv = (el) => { const e = EVS[+el.dataset.i]; if (!e) return; const b = RB(), sp = ST.tl.w1 - ST.tl.w0; ST.tl.w0 = clamp(e.t - sp / 2, b.t0, (b.end || b.t1) - sp); ST.tl.w1 = ST.tl.w0 + sp; placeSel(); renderDock(); toast('<b>' + F.dt(e.t) + '</b> · ' + esc(e.txt), { icon: e.ic, ms: 6000 }); };
ACT.tlSpan = (el) => { const v = +el.dataset.v, b = RB(), t1 = Math.min(S.now(), b.end || b.t1); if (!v) { ST.tl.w0 = b.t0; ST.tl.w1 = b.end || b.t1; } else { ST.tl.w1 = t1; ST.tl.w0 = Math.max(b.t0, t1 - v); } placeSel(); renderDock(); };
ACT.tlDay = (el) => { ST.tl.day = +el.dataset.d; rerender(); };
ACT.tlHour = (el) => {
  const d = +el.dataset.d, h = +el.dataset.h, t0 = DATA0 + d * D + h * H, dets = ALLD().filter((x) => x.t >= t0 && x.t < t0 + H && modK(x.kind));
  const counts = S.species.filter((s) => modK(s.kind) && s.hourly[d][h] > 0).sort((a, c) => c.hourly[d][h] - a.hourly[d][h]);
  openOv({ key: 'hour', title: F.day(t0) + ' · ' + t('tl.hour', { h: String(h).padStart(2, '0') }), body: () => (dets.length ? '<div class="lst">' + dets.slice(0, 40).map(detLi).join('') + '</div>' : '<p class="small muted">' + t('tl.counts') + ' · ' + esc(t('den.mock')) + '</p>' + barList(counts.map((s) => ({ l: spName(s), s: '<i>' + esc(s.sci) + '</i>', v: s.hourly[d][h], href: '#art-' + s.id, c: gColor(s.kind) })))) });
};
ACT.liveMic = (el) => { ST.live.mic = el.dataset.id; if (ST.route.v !== 'live') go('#live'); else rerender(); if (LV.on) liveStep(); };
ACT.liveBand = (el) => { ST.live.band = el.dataset.v; rerender(); if (LV.on) liveStep(); };
ACT.liveToggle = () => { if (LV.on) stopLive(); else startLive(); };
ACT.micOn = (el) => setMic(micOf(el.dataset.id), true);
ACT.pendingAccept = () => {
  const pd = S.pendingDevices[0], m = { id: 'mic-focusrite', name: 'Focusrite', model: pd.model, profile: pd.suggestedProfile, usb: pd.usb, sampleRate: 48000, status: 'starting', enabled: true, level_db: -41, peak_db: -22, lastSegmentAgo: 1, restarts: 0, maxRestarts: 5, gain_db: 12, ultrasound: false, segmentsToday: 0, pos: [0.46, 0.8], height: 1.5, dir: 'S' };
  MICS.push(m); ST.pending = false; const i = WARN.findIndex((w) => w.id === 'w-pending'); if (i >= 0) WARN.splice(i, 1); toast(esc(t('mic.added', { m: m.model })), { icon: 'usb' }); rerender();
  setTimeout(() => { m.status = 'recording'; if (ST.route.v === 'station' || ST.route.v === 'live') rerender(); else renderChrome(); }, 3000);
};
ACT.pendingIgnore = () => { ST.pending = false; const i = WARN.findIndex((w) => w.id === 'w-pending'); if (i >= 0) WARN.splice(i, 1); rerender(); };
ACT.syncRetry = (el) => { const h = S.sync.history[+el.dataset.i]; h.ok = true; h.s = 1.2; toast(esc(t('set.saved')), { icon: 'cloud' }); rerender(); };
ACT.svcRestart = (el) => askRisk('restart', el.dataset.s, () => toast(esc(t('dg.restarted', { s: el.dataset.s })), { icon: 'refresh' }));
ACT.logPause = () => { ST.logs.paused = !ST.logs.paused; rerender(); };
ACT.tpl = (el) => { const k = el.dataset.v; CFG.meta.template = k; Object.keys(TPL[k]).forEach((p) => setP(CFG, p, TPL[k][p])); rerender(); toast(esc(t('set.tplApplied', { t: t('tpl.' + k) })), { icon: 'flag' }); };
ACT.tplReset = (el) => { const p = el.dataset.p; setP(CFG, p, tplVal(p)); rerender(); };
ACT.cfgDiscard = () => { CFG = clone(SAVED); rerender(); };
ACT.cfgSave = () => {
  const ds = dirtyList(); if (!ds.length) return; const ord = ['safe', 'restart', 'stop', 'delete'], comps = {}; let mx = 'safe';
  ds.forEach((f) => { const r = riskOf(f, getP(CFG, f.p), getP(SAVED, f.p)); if (ord.indexOf(r) > ord.indexOf(mx)) mx = r; if (r !== 'safe') (comps[r] = comps[r] || []).push(tx(f.comp)); });
  askRisk(mx, [...new Set(comps[mx] || [])].join(', '), () => { Object.keys(CFG).forEach((k) => { SAVED[k] = clone(CFG[k]); }); CELLC = null; toast(esc(t('set.saved'))); rerender(); });
};
ACT.rkGo = () => { const ok = RISKOK; RISKOK = null; closeOv(true); if (ok) ok(); };
ACT.setAction = (el) => { const a = el.dataset.a, f = Object.values(SCHEMA).flat().find((x) => x.act === a); if (a === 'update') { askRisk('restart', tx(['die ganze Station', 'the whole station']), () => toast(esc(t('set.done')), { icon: 'refresh' })); return; } askRisk(f.risk, tx(f.comp), () => toast(esc(t('set.done')), { icon: f.ic })); };
ACT.pwChange = () => toast(esc(t('set.pwmock')), { icon: 'key' });
ACT.sessEnd = () => toast(esc(t('set.done')), { icon: 'lock' });
ACT.wiz = (el) => { ST.wiz += +el.dataset.v; if (ST.wiz > 3) { ST.wiz = 1; go('#uebersicht'); setTimeout(() => toast(esc(t('ws.done')), { icon: 'sparkles' }), 60); return; } ST.wiz = clamp(ST.wiz, 1, 3); rerender(); };
ACT.wizMap = (el, e) => { const r = el.getBoundingClientRect(), x = (e.clientX - r.left) / r.width, y = (e.clientY - r.top) / r.height; $('#wz-lat').value = (S.station.lat + (0.5 - y) * 0.012).toFixed(4); $('#wz-lon').value = (S.station.lon + (x - 0.5) * 0.02).toFixed(4); };
ACT.ovClose = () => closeOv();
ACT.ovSize = () => setDetent(OV.o && OV.o.size === 'large' ? 'medium' : 'large');
ACT.miniOpen = () => { if (LV.on) go('#live'); else if (P.id && P.id.indexOf('sp:') !== 0) select({ t: 'det', id: P.id }); else if (P.d) go('#art-' + P.d.species); };
ACT.miniStop = () => { stopPlay(); stopLive(); };
CH.df = (el) => { ST.det[el.dataset.k] = el.value; ST.det.shown = 60; updDlist(); };
CH.artenSort = (el) => { ST.arten.sort = el.value; const g = $('#gal'); if (g) { g.innerHTML = galHtml(ST.group, RB()); paint(g); syncPlay(); } };
CH.ctx = (el) => { ST.ctx = el.checked; refreshSel(); if (ST.route.v === 'zeitleiste' && WIDE) renderDock(); };
CH.micSw = (el) => { const m = micOf(el.dataset.id); if (el.checked) setMic(m, true); else { el.checked = true; askRisk('stop', m.name, () => setMic(m, false)); } };
CH.micProfile = (el) => { const m = micOf(el.dataset.id), v = el.value; el.value = m.profile; askRisk('stop', m.name, () => { m.profile = v; toast(esc(t('set.saved')), { icon: 'mic' }); rerender(); }); };
CH.micPlace = (el) => { const m = micOf(el.dataset.id); m[el.dataset.k] = el.dataset.k === 'height' ? +el.value : el.value; toast(esc(t('mic.saved')), { icon: 'pin' }); };
CH.cfg = IN.cfg = (el) => { const p = el.dataset.p, f = FIELDS[p]; let v = el.type === 'checkbox' ? el.checked : el.value; if (f.type === 'number' || f.type === 'range' || f.num) v = +v; setP(CFG, p, v); if (f.type === 'range') { const o = document.getElementById(el.id + '-o'); if (o) o.textContent = f.fmt(v); } updateDirty(); };
CH.mod = (el) => { const k = el.dataset.m, on = el.checked, nm = tx(SCHEMA.module.find((x) => x.mod === k).l); setMod(k, on); toast(esc(t(on ? 'set.modOn' : 'set.modOff', { m: nm })), { icon: 'layers', act: { label: t('b.undo'), fn: () => setMod(k, !on) } }); };
CH.exFmt = (el) => { ST.ex.fmt = el.value; };
CH.logSvc = (el) => { ST.logs.svc = el.value; const c = $('#con'); if (c) { c.innerHTML = logsHtml(); c.scrollTop = c.scrollHeight; } };
CH.logLv = (el) => { ST.logs.lv = el.value; const c = $('#con'); if (c) { c.innerHTML = logsHtml(); c.scrollTop = c.scrollHeight; } };
CH.usSp = (el) => { ST.usSp = el.value; rerender(); };
IN.artenQ = (el) => { ST.arten.q = el.value; const g = $('#gal'); if (g) { g.innerHTML = galHtml(ST.group, RB()); paint(g); syncPlay(); } };
IN.dfMin = (el) => { ST.det.min = +el.value; const o = $('#df-min-o'); if (o) o.textContent = F.pct(ST.det.min); updDlist(); };
IN.chooser = (el) => { const c = $('#chooser'); if (!c) return; const id = el.dataset.id, q = el.value, list = $('.lst', c); const tmp = document.createElement('div'); tmp.innerHTML = chooserHtml(id, q); list.innerHTML = $('.lst', tmp).innerHTML; };
IN.vol = (el) => { ST.live.vol = +el.value; };
IN.rkWord = (el) => { const b = $('#rk-go'); if (b) b.disabled = el.value.trim().toUpperCase() !== t('rk.word'); };
IN.pal = (el) => { PAL.q = el.value; PAL.i = 0; const r = $('#pal-r'); if (r) r.innerHTML = palList(); el.setAttribute('aria-activedescendant', 'pal-o0'); };

document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-act]');
  if (POP && !e.target.closest('#pop') && !(el && el === POP.anchor)) closePop();
  if (!el) return; const fn = ACT[el.dataset.act]; if (!fn) return;
  if (el.tagName === 'A' || el.tagName === 'TR' || el.dataset.act === 'wizMap') e.preventDefault();
  fn(el, e);
});
document.addEventListener('change', (e) => { const el = e.target.closest('[data-ch]'); if (el && CH[el.dataset.ch]) CH[el.dataset.ch](el, e); });
document.addEventListener('input', (e) => { const el = e.target.closest('[data-in]'); if (el && IN[el.dataset.in]) IN[el.dataset.in](el, e); });
document.addEventListener('keydown', (e) => {
  const k = e.key, typing = e.target.closest && e.target.closest('input,select,textarea,[contenteditable="true"]');
  if ((e.ctrlKey || e.metaKey) && k.toLowerCase() === 'k') { e.preventDefault(); openPalette(); return; }
  if (e.target.id === 'pal-q') { if (k === 'ArrowDown' || k === 'ArrowUp') { e.preventDefault(); palMove(k === 'ArrowDown' ? 1 : -1); return; } if (k === 'Enter') { e.preventDefault(); palRun(PAL.i); return; } }
  if (k === 'Escape') { if (POP) { closePop(true); return; } if (OV.o) { closeOv(); return; } if (ST.sel && WIDE) { ACT.selClear(); return; } }
  if (k === 'Tab' && OV.o) { const box = $('#ov [role=dialog]'), f = $$('button:not([disabled]),a[href],input:not([disabled]),select,textarea,[tabindex="0"]', box).filter((x) => x.offsetParent !== null); if (f.length) { const a = f[0], z = f[f.length - 1]; if (e.shiftKey && (document.activeElement === a || document.activeElement === box)) { e.preventDefault(); z.focus(); } else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); } } return; }
  if (typing) return;
  if (k === 'Enter' && e.target.matches && e.target.matches('tr[data-det]')) { e.preventDefault(); ACT.selDet(e.target); return; }
  if (k === '/' && !OV.o) { e.preventDefault(); openPalette(); return; }
  if (WIDE && !OV.o && !POP && ST.sel && ST.sel.t === 'det' && !e.ctrlKey && !e.metaKey && !e.altKey) { const c = k.toLowerCase(); if (c === 'y') { e.preventDefault(); review(ST.sel.id, 'ok', true); } else if (c === 'n') { e.preventDefault(); review(ST.sel.id, 'false', true); } else if (c === 'a') { e.preventDefault(); openChooser(ST.sel.id); } }
});

/* ---------- 15. live feed: a new detection every 12 to 25 s, logs, level meters ---------- */
function feed() {
  const h = hourF(S.now()), night = h > S.station.sunsetH || h < S.station.sunriseH, kinds = [];
  if (modOn('birdnet') && MICS.some(micRecording)) kinds.push('bird'); if (modOn('batdetect') && night && usOn()) kinds.push('bat'); if (!kinds.length) return;
  const d = S.randomDetection(kinds[Math.floor(Math.random() * kinds.length)]); if (!micRecording(micOf(d.mic))) { const r = MICS.find((m) => micRecording(m) && (d.kind === 'bird' || m.ultrasound)); if (!r) return; d.mic = r.id; }
  LIVE.unshift(d); CELLC = null; const s = byId(d.species);
  NOTES.unshift({ id: d.id, kind: 'det', d, t: d.t, read: false }); if (NOTES.length > 60) NOTES.pop();
  if (SAVED.notify.toasts) toast('<b>' + esc(spName(s)) + '</b> · ' + F.pct(d.conf) + ' · ' + esc(micOf(d.mic).name), { icon: d.kind, ms: 5000, act: { label: t('b.listen'), fn: () => playDet(d) }, act2: { label: t('b.view'), fn: () => go('#erkennung-' + detNo(d)) } });
  updBell();
  $$('[data-live="hear"]').forEach((el) => { el.innerHTML = hearList(); });
  $$('[data-cnt="det"]').forEach((el) => { el.textContent = F.n(grpStat('bird').n + grpStat('bat').n); });
  if (ST.route.v === 'entdecken' && ST.tab === 'erkennungen') { ST.newSince++; const nb = $('#newbanner'); if (nb) nb.innerHTML = '<button type="button" class="btn sm" data-act="showNew">' + I('arrowup', 14) + esc(tn('g.newdetN', ST.newSince)) + '</button>'; }
  if (WIDE && !ST.sel) renderInsp(); syncPlay(); markSel();
}
(function loop() { setTimeout(() => { feed(); loop(); }, 12000 + Math.random() * 13000); })();
let logN = 0;
setInterval(() => {
  const seed = S.logs[Math.floor(Math.random() * S.logs.length)], l = Object.assign({}, seed, { t: S.now(), msg: seed.msg.replace(/seq=\d+/, 'seq=' + (2192 + logN)) }); logN++; LOGS.push(l); if (LOGS.length > 300) LOGS.shift();
  const c = $('#con'); if (c && !ST.logs.paused && logOk(l)) { const stick = c.scrollTop + c.clientHeight >= c.scrollHeight - 30; c.insertAdjacentHTML('beforeend', logLine(l)); if (stick) c.scrollTop = c.scrollHeight; }
}, 3500);
setInterval(() => { if (reduceMotion() || document.hidden) return; $$('[data-meter]').forEach((el) => { const m = micOf(el.dataset.meter); el.innerHTML = V.meter(m && micRecording(m) ? Math.round(m.level_db + (Math.random() - 0.5) * 9) : -60, { color: 'var(--text-muted)' }); }); }, 300);

/* ---------- 16. boot ---------- */
(function boot() {
  applyTheme(); document.documentElement.lang = L;
  mqDark.addEventListener('change', () => { if (ST.theme === 'system') { CMAP = null; rerender(); if (OV.o) updOv(); } });
  window.addEventListener('hashchange', route);
  let rt = 0; window.addEventListener('resize', () => { clearTimeout(rt); rt = setTimeout(() => { if (isWide() !== WIDE && !BARE) { const y = scrollY; render(); scrollTo(0, y); } else closePop(); }, 90); });
  route();
})();
