# Auftrag: Silvasonic Station-App in „Nordlicht“ (konsolidierter Mock)

Du baust **einen** Klick-Prototyp der lokalen Station-App von Silvasonic nach dem konsolidierten Bedienkonzept, in der Designrichtung **Nordlicht**.
Es ist die eine App für Desktop **und** iPhone (PWA) mit zwei Shells. UI-Sprache Deutsch, umschaltbar auf Englisch.
Datei: `src/station.html` im Arbeitsordner. Titel: „Silvasonic Station“.

## 1. Produkt in drei Sätzen
Raspberry-Pi-Station für bioakustisches Monitoring: mehrere USB-Mikrofone nehmen dauerhaft auf, BirdNET erkennt Vögel, BatDetect Fledermäuse (Ultraschall), dazu Wetter, Speicher, Cloud-Sync.
Die App läuft lokal auf dem Gerät (LAN oder Tailscale), ohne Konto. **Es gibt keinen Hobby- oder Profi-Modus:** alles ist professionell und wissenschaftlich sauber, bleibt aber für Hobby-Nutzer einfach (Voreinstellungen, Klartext, sinnvolle Reihenfolge, erklärende Leerzustände). Kein Experten-Schalter, keine reduzierte Navigation.

## 2. Eine App, zwei Shells
- **Weite Shell** (ab 768 px Breite; auf Touch-Geräten ab 1024 px): obere Leiste, linke Seitenleiste, Inhalt, rechts ein **Inspector** für das ausgewählte Objekt.
- **Kompakte Shell** (darunter): untere **Tab-Leiste**, große Titel, **Bottom-Sheets** mit zwei Höhen (mittel/groß), Detailansichten schieben von rechts herein, **Mini-Player** über der Tab-Leiste.
- Umschalten **live** bei Größenänderung, ohne Zustandsverlust (Route, Zeitraum, Gruppe, Auswahl bleiben). Inhaltskomponenten sind in beiden Shells dieselben; nur Rahmen und Detail-Darstellung wechseln.
- Eine Spaltendefinition für Tabelle (weit) und Liste (kompakt): wichtige Spalten werden zur Listenzeile, der Rest steht im Detail.
- Nichts hängt nur am Hover; Abspielen ist immer sichtbar; jede Wisch-Aktion hat auch einen Knopf.

### Weite Shell
- **Obere Leiste:** Stationsname, Statuspillen (● Nimmt auf 3/3, Uhr synchron, Sync 128), Suche/**Befehlspalette** (Strg+K und Klick), **Zeitraum-Wähler** (Heute · 24 h · 7 Tage · 30 Tage · Saison · eigener Zeitraum), Glocke, Sprache, Theme (System/Hell/Dunkel), Nutzermenü (Konto, Ersteinrichtung ansehen, Abmelden).
- Der Zeitraum-Wähler ist auf Seiten, für die er nicht gilt, sichtbar aber gedimmt mit Hinweis „gilt hier nicht“.
- **Seitenleiste:** Gruppe *Beobachten*: Übersicht, Entdecken, Zeitleiste, Live, Umwelt. Gruppe *Betreiben*: Station, Einstellungen.

### Kompakte Shell
- **Tab-Leiste:** Heute · Entdecken · Live (mittig, hervorgehoben) · Station · Mehr.
- **Heute** ist fest auf heute.
- **Entdecken:** Gruppen als Segmente unter dem großen Titel, Reiter als waagerecht scrollbare Chips, Zeitraum-Chip „7 Tage ▾“ öffnet ein Sheet.
- **Mehr:** iOS-Liste mit Umwelt, Zeitleiste, Einstellungen, Benachrichtigungen, Export, Sprache, Ersteinrichtung ansehen, Info.

## 3. Bereiche und was sie zeigen (alle Pflicht)
- **Übersicht / Heute.**
  - Weit: Statuszeile (jetzt), Bento-Kacheln, je Artengruppe eine Karte in ihrer Farbe, Zeitleisten-Spuren für den gewählten Zeitraum, neue Arten, Morgenchor. Abschnitte, die dem Zeitraum folgen, tragen einen Chip „7 Tage“, die anderen „Jetzt“.
  - Kompakt: Kopf mit Foto, Tagesphase und Glas-Karte (Status), dann „Gerade zu hören“, Highlights, Wetterkachel.
- **Entdecken mit Gruppenlinse.**
  - Umschalter **Alle · Vögel · Fledermäuse**. Er bleibt beim Reiterwechsel erhalten, wie der Zeitraum.
  - Gemeinsame Reiter: Überblick, Arten, Erkennungen, Statistik.
  - Spezial-Reiter je Gruppe:
    - Vögel: **Morgenchor** (erste Erkennung je Art relativ zum Sonnenaufgang, aus `SILVA.stats.chorusList`), **Zug und Phänologie**.
    - Fledermäuse: **Ultraschall** (Rufmitte in kHz je Art als Verteilung, Rufdauer, Ruftypen inkl. Jagdsequenzen und Sozialrufe als Beispieldaten), **Nachtaktivität** (relativ zum Sonnenuntergang).
  - In „Alle“ gibt es keine Spezial-Reiter.
  - **Gruppenakzent:** Ist eine Gruppe gewählt, binden Umschalter, Gruppenkopf (Verlauf `gruppe-header`, bei Vögeln mit Foto `habitat_buntspecht`), aktiver Reiter, Chips und Karten an die Gruppenfarbe (`--g-base/-soft/-text/-ink`). In „Alle“ erscheinen Gruppenfarben nur in Daten. Primäraktionen bleiben in der Markenfarbe.
  - Leerzustand bei Fledermäusen ohne Ultraschall-Mikrofon erklärt, was nötig ist. Mikrofon „Garten Nord“ hat Ultraschall, also gibt es Daten; zeige den Leerzustand z. B. im Ultraschall-Reiter, wenn dieses Mikrofon ausgeschaltet wird.
- **Arten:** Galerie aus Foto oder Klangbild (Spektrogramm des Rufs, getönt in der Gruppenfarbe), sortieren und suchen.
  - Zahlen immer mit Nenner, z. B. „an 6 von 7 Aufnahmetagen“, und mit Qualitätsstufe (roh, kalibriert, verifiziert).
- **Artporträt** (`#art-<id>`): Bild, Namen in der gewählten Sprache plus wissenschaftlicher Name, Beschreibung, Aktivität nach Stunde (Umschalter: Uhrzeit oder relativ zum Sonnenaufgang), erste und letzte Erkennung, beste Aufnahmen zum Anhören, Herkunft und Lizenz der Texte.
- **Erkennungen:**
  - Filter: Art, Mikrofon, Mindestkonfidenz, Qualitätsstufe, Prüfstatus.
  - Detail im Inspector bzw. Sheet: Spektrogramm-Player mit Playhead, ±10 s Kontext, Konfidenz, Modellversion. Bei Uhr-Unsicherheit ein Hinweis; markiere z. B. jede 50. Erkennung als `clock_unsynced`.
  - Prüfen: **Richtig · Falsch · Andere Art** (Artenauswahl), Tasten y/n am Desktop, große Knöpfe am iPhone.
  - Export-Dialog (CSV, Clips) ohne echte Datei.
- **Statistik:** Heatmap Tag × Stunde, Top 10, Artenvielfalt über die Tage, Erkennungen pro Aufnahmestunde (Aufwand), Abdeckung der Aufnahme.
- **Zeitleiste** (aus Entwurf C):
  - Spuren: Aufnahme je Mikrofon mit Lücken, Vogel-Dichte, Fledermaus-Dichte, Temperatur, Sonnenauf- und -untergang, Warnungen.
  - Weit: Fenster ziehen und Kanten ändern; darunter ein Dock mit den Erkennungen und dem Spektrogramm des Fensters.
  - Kompakt: Tagesstreifen mit `scroll-snap`, Stunde antippen öffnet ein Sheet.
- **Live:** Mikrofon wählen, Live-Spektrogramm (`VIZ.live`), Abspielen mit Lautstärke, Stream-Link kopieren. Beim Ultraschall-Mikrofon der Hinweis „Zeitdehnung ×10“.
- **Umwelt:**
  - Wetter jetzt, 24-h-Verlauf, Korrelation mit Erkennungen.
  - Zusatzsensoren: Gehäusetemperatur; Akku und Solar als „kein Sensor angeschlossen“.
  - Abschnitt **Klanglandschaft** (akustische Indizes, Lärmpegel) als Leerzustand „kommt mit dem Modul …“.
- **Station:**
  - Mikrofone: Karten mit Pegel, Profil, An/Aus, Watchdog-Neustarts, Platzierung mit Höhe und Ausrichtung; neu erkanntes Gerät mit Profilvorschlag.
  - Speicher und Sync: Belegung, Prognose in Tagen, Aufbewahrungsregeln, Bereinigungsprotokoll, Warteschlange, Verlauf, Verbindungsklasse.
  - **Diagnose:** Dienste, Ereignisse, Logs; hier dürfen technische Namen stehen.
- **Einstellungen** sehen aus wie aus einem Schema gerendert:
  - Abschnitte: Station, Module, Erkennung, Speicher, Sync, Netzwerk, Benachrichtigungen, Konto, Sprache, System.
  - **Vorlagen** (Garten, Fledermaus-Nacht, Feldeinsatz, Datensparen) mit Markierung „weicht von der Vorlage ab“.
  - **Risikoklassen:** sicher; startet Komponente neu (Bestätigung); stoppt Aufnahme (Bestätigung); löscht Daten (Wort eintippen).
  - Je Feld ein Hinweis zur Wirkung, etwa „gilt für ab jetzt analysierte Aufnahmen“.
  - Gruppe „Weitere Einstellungen“ am Ende jedes Abschnitts, immer erreichbar.
  - Speichern-Leiste.
  - Weit mit Unternavigation; kompakt als iOS-Liste mit Drill-down.
  - Module an/aus wirken sofort mit Rückgängig. Ein abgeschaltetes Modul entfernt seine Gruppe aus dem Umschalter.
- **Ersteinrichtung** (einspaltig, drei Schritte: Passwort, Standort, Mikrofon) und **Anmelden**, erreichbar über das Nutzermenü bzw. „Mehr“.
- **Benachrichtigungen:** Liste in der Glocke. Alle 12 bis 25 s eine neue Erkennung (`SILVA.randomDetection`) mit dezentem Toast; Zähler steigen.
- **Befehlspalette:**
  - Arten und Mikrofone finden.
  - Navigation.
  - Aktionen wie „Zeitraum: 7 Tage“, „Gruppe: Fledermäuse“, „Mikrofon Nistkasten stummschalten“, „Sprache: English“.
  - Am iPhone dieselben Treffer als Such-Sheet.

## 4. Zeitraum- und Gruppenregeln
- **Folgen dem Zeitraum:** Arten, Erkennungen, Statistik, Zeitleiste, Morgenchor, Umwelt-Verläufe, Protokolle.
- **Zeigen immer „jetzt“:** Status, Mikrofone, Live, Systemzustand, offene Warnungen, Speicher jetzt.
- **Eigene Zeit:** Einstellungen, Artporträt-Gesamtwerte.
- „Heute“ ist der Tag der Station (Europe/Berlin), über `SILVA.fmt`.
- Mock-Daten reichen 7 Tage zurück (`hourly`) bzw. 26 h als Einzel-Erkennungen. Für 30 Tage oder Saison darfst du hochrechnen und das als Beispielwert kennzeichnen.

## 5. Mehrsprachigkeit (von Anfang an)
- Alle UI-Texte laufen über einen kleinen Katalog `t('key')` mit `de` und `en`, für Navigation, Überschriften, Knöpfe, Statusnamen und Leerzustände. Lange Erklärtexte dürfen nur Deutsch sein und zeigen in Englisch den Hinweis „only available in German“.
- Artnamen kommen aus den Daten (`s.de` / `s.en`). Beschreibungen gibt es nur auf Deutsch; im englischen Modus mit Rückfall-Hinweis.
- Datum und Zahlen über `Intl` in der gewählten Sprache, immer in der Zeitzone der Station.
- Codes statt Sätze: Warnungen als Code plus Parameter, Wortlaut aus dem Katalog.
- Sprache umschalten über Nutzermenü, Mehr und Befehlspalette, sofort, ohne Neuladen.

## 6. Gestaltung: Nordlicht
- **Tokens:** `../konzept/ds-data.json` → `nordlicht.themes.light` und `.dark`:
  - `tok`: Rollen wie `bg`, `surface-1..3`, `text`, `text-muted`, `line`, `brand*`, `accent-1..3*` (Schleier = Audio/Live, Saum = Neu/Höhepunkt, Eis = Glaskanten/Links auf Foto), Zustände, `focus`;
  - `glass.regular`, `grad` (benannte Verläufe), `groups` (7 Gruppen mit base/soft/text/ink), `seq` (Heatmap), `spec` (Spektrogramm-Stopps).
  
  Übernimm die Werte in die Token-Blöcke nach den Theme-Regeln unten. Hell ist auf `:root`; dunkel wird über `prefers-color-scheme` und `data-theme` umgeschaltet, Standard ist System.
- **Spektrogramm-Farbskala** aus `spec` bauen: Hex → RGB-Stopps, übergeben als `cmap: [[r,g,b], …]` an `VIZ.spectro` und `VIZ.live` (die Funktion `VIZ.lut` akzeptiert ein Array). Beim Theme-Wechsel neu zeichnen.
- **Glas** nur auf der Navigationsebene: obere Leiste, Tab-Leiste, Gruppen-Umschalter, Hero-Karte, Sheets.
  - Nie hinter Daten, nie Glas auf Glas.
  - Text auf Glas immer in der vollen `text`-Farbe.
  - `backdrop-filter` mit Rückfall auf `surface-1`, auch bei `prefers-reduced-transparency`.
- **Verläufe** nur an den benannten Orten: `foto-wash`, `foto-schutz`, `marke-display` (Schriftzug), `aurora-feld` (statisch, oben im Seitenhintergrund), `gruppe-header`, `tagesphase`, `spektro-band`.
- **Fotos:** `SILVA_IMG.hero_light` / `hero_dark` für den Kopf von Heute und Übersicht, `habitat_buntspecht` für den Vögel-Kopf, `eiche` z. B. für leere Zustände. Artfotos von Amsel, Kohlmeise und Rotkehlchen; alle anderen Arten zeigen das Klangbild.
  - Bildnachweis: „Fotos: Kyell Jensen Baumpflege; Polarlicht: Jonatan Pie (Unsplash)“, dezent unter Info bzw. im Fuß.
- **Dichte** der Station-App:
  - Grundschrift 16 px, Bedienelemente mindestens 44 px auf Touch.
  - Radien 10 bis 22 px, konzentrisch.
  - Schrift Geist und Geist Mono von Google Fonts, mit Fallback.
- **Bewegung** nur als Antwort, in 120, 200 oder 320 ms; `prefers-reduced-motion` respektieren.
- **Farbbudget:** mindestens 85 % neutral, Marke höchstens 5 % (Primäraktion, aktive Markierung); Zustandsfarben nur bei echtem Zustand.
- Kein generischer KI-Look: kein Glow, keine Verlaufsränder, keine animierten Wolken, keine Emojis als Icons (`ICON()` nutzen).

## 7. Technische Regeln (Artifact-Vorgaben, werden geprüft)
- **Dateiformat:** eine eigenständige Datei `src/station.html` mit `<!doctype html>`, `lang="de"`, charset, viewport mit `viewport-fit=cover` und `<title>`. Eine Zeile `<!--@@SHARED@@-->` vor deinem `<script>`. Alles inline; extern nur das Google-Fonts-Stylesheet.
- **Shared-Kit nutzen, nicht ändern:** `shared/data.js`, `viz.js`, `icons.js`; Beispiele in `src/kit.html`.
  - `SILVA` liefert `station`, `mics`, `pendingDevices`, `profiles`, `birds`, `bats`, `species`, `byId`, `detections`, `list()`, `randomDetection()`, `stats` (inkl. `chorusList`, `heat()`, `dailyBirds`, `dailyBats`, `topBirds()`, `topBats()`), `counts`, `weather`, `storage`, `sync`, `services`, `system`, `alerts`, `logs`, `settings`, `micById`, `now()` und `fmt`.
  - Arten haben `de` und `en`.
- **Hash-Routing** nur mit einfachen Namen aus Buchstaben, Ziffern und Bindestrich:
  - Beispiele: `#uebersicht`, `#entdecken-voegel-arten`, `#art-turdus-merula`, `#zeitleiste`, `#station-mikrofone`, `#einstellungen-erkennung`.
  - Verboten sind `settings`, `sidebar`, `customize`, `upgrade`, `downloads` und `comment-*`.
  - Weiterer Zustand (Auswahl, Zeitraum, Gruppe) liegt im Speicher. Ein Deep-Link auf eine Erkennung darf `#erkennung-<nummer>` sein.
- **Verboten** sind `alert`, `confirm`, `prompt`, Downloads und `window.print`. `localStorage` nur in try/catch, und nur für Theme, Sprache und Menüzustand.
- **Tokens:** alle Farben als Tokens; `body` mit explizitem Hintergrund. Beide Themes gleich sorgfältig.
- **Mobil:** ab 360 px nutzbar, kein seitliches Scrollen der Seite, Seitenrand mit `max(16px, env(safe-area-inset-*))`. Fixe Leisten addieren die Safe-Area-Abstände.
- **Zugänglichkeit:** sichtbarer Tastaturfokus, Formularfelder mit Label und stabiler `id`, Ziffern mit `tabular-nums`.
- **Bauen:** `python3 build.py` (inlined das Kit und die Fotos aus `assets/`) erzeugt `dist/station.html`.
- **Prüfen:**
  - Starte selbst einen statischen Server (`python3 -m http.server 8767 --bind 127.0.0.1` im Ordner `dist/`, im Hintergrund).
  - Im Browser-Pane einen eigenen Tab öffnen und überall die `tabId` angeben.
  - Prüfe:
    - 1440×900, 1024×768 Touch-nah und 390×844, jeweils hell und dunkel;
    - keine Konsolenfehler;
    - `scrollWidth <= innerWidth`;
    - jeden Bereich und jeden Reiter einmal geklickt;
    - Gruppenwechsel, Zeitraumwechsel, Sprachwechsel, Inspector gegen Sheet beim Ändern der Breite.
  - Wenige Screenshots, lieber JavaScript-Abfragen.
  - Am Ende den Server stoppen (PID über `ss -ltnp`) und den Viewport mit `preset: "desktop"` zurücksetzen.
- **Code:** Modular aufbauen mit Router, Katalog, Shell-Komponenten und Ansichten als Template-Funktionen. 2.000 bis 3.500 Zeilen sind in Ordnung.

## 8. Bericht am Ende (≤ 300 Wörter, Deutsch)
Bitte enthalten:
- die Menüstruktur;
- was bewusst so gelöst ist;
- was nur angedeutet ist;
- Fehler im Shared-Kit, falls vorhanden;
- welche Ansichten bei welchen Größen und Themes geprüft wurden.

Nichts ins Git-Repository schreiben, nichts veröffentlichen. Nur `src/station.html` anlegen oder ändern.
