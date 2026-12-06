# Station app

> **Status:** partial (since v0.11.0) · **Served by:** the [Gateway](../services/gateway/README.md), as static files; no container and no port of its own
>
> **Specification:** [Web Interface](../docs/services/web_interface.md) · [Shell and Interaction Model](../docs/arch/web_interface_shell.md) · [ADR-0036](../docs/adr/0036-svelte-spa-frontend.md)

**AS-IS:** The shell and four views with data from the Station API: *Overview* (summary, latest detections, most heard species, timeline and heat map from the rollups), *Discover* (per animal group the detections of the range as a list with filters, the species heard as cards, the statistics, and a page per species), *Timeline* (recording coverage with its gaps, the recordings with audio and spectrogram) and *Station* (microphones, storage and upload, diagnostics, modules). The app reads the station only through `/api/v1`; it writes nothing yet.
**Target:** Every page of the specification, sign-in against the API (ADR-0034), live state and media. Milestone: [v0.11.0](../docs/development/milestones/milestone_0_11_0.md).

---

## 1. What is there (AS-IS)

| Part | State |
| --- | --- |
| Shell | Header, menu that folds to a rail, inspector (column from 1280 px, drawer below), player bar, command palette; phone shell under 768 px (1024 px on touch) with head, tab bar and bottom sheets |
| Time range | Presets and a range of your own; in the address (`?range=7d`, `?from=…&to=…`), nothing for *today*. Pages without a time axis show *Now* |
| Languages | English and German (Paraglide, `messages/`); species names come from the API in the language of `Accept-Language` (the export's link names it with `lang`) |
| Theme | Light and dark follow the device; the toggle overrides it |
| Overview | Real data, see above. The detection and species figures and *Most heard species* are of animal species only (`category=bird,bat,mammal,amphibian,insect` on `GET /stats/summary` and `GET /species`); sound classes such as an engine or speech stay in *Latest detections*. The storage forecast says "in more than a year" past 365 days |
| Station › Microphones | A card per microphone with its state; a microphone opens in the inspector |
| Station › Storage and Sync | Usage against the clean-up thresholds, what fills the disk, the forecast. *Upload* says which of three cases holds (`target_state` of `GET /sync`): switched off, on without a target, or set, and only then shows the queue, the last success, the last error and the target. *Upload attempts* (`GET /sync/uploads`, 50 at a time, all, failed or successful, in the address as `?uploads=failed`); an attempt opens in the inspector with every attempt for its recording and leads to the recording. *Deleted recordings* (`GET /recordings?deleted=only`), with when and by what. Not built: retry, *upload now*, setting the target (they wait for the API's writes) |
| Station › Diagnostics | Identity; overall state, microphones recording, last segment, alerts, load, clock; the services of `GET /station/status` named by the app (a capture service by its microphone, an analyzer by its maker's name), with the app's words for the codes they report. A service opens in the inspector. *Logs*: the recent lines (`GET /logs`, 500), then each new one live (`GET /logs/stream`, Server-Sent Events read through the API client), filtered by service and lowest level, oldest at the top. At most 500 lines are kept (a ring buffer); each line has an id of its own, so a new line appends a row and the oldest drops one, and what arrives within one frame is shown in one update. New lines scroll the list only while it is at its end; *Pause* freezes the list and counts what arrives. The stream is open only while the tab is visible and closes when the page is left; when it ends or is refused it reconnects after 1, 2, 5, 10, then every 30 s, at least the station's `Retry-After`, and a station that answers `404` or `501` is told once and not asked again, not even when the tab is shown again. Lines are shown as text. The panel says what it covers: the Recorders and the analysis workers, which the Controller forwards, not the Controller, Processor, API, Gateway or Redis. Not built: load and restarts per service (the API serves neither), restart |
| Station › Modules | A card per module of `GET /modules`: switched on or not, its state (a state the app does not know, `unknown` included, shows as sent), its message, and what it reports of its work (waiting recordings, processed, errors, average time, last activity, model). A switch writes `enabled` (`PATCH /modules/{id}`), shown only while `writes_enabled` of `GET /info` is true; else one sentence says the station is read only. After a switch the card shows what the API answers, and the list is read again so `state` follows; `database_busy` reads as a moment's wait. Alerts about an analyzer lead here |
| Discover | The group switch (All · Birds · Bats) and three tabs under it; a tab keeps the range and the group (`?group=bats`) and leaves the other tabs' choices behind. *Detections* (`/discover`): the detections of the range, 50 at a time, with filters for species, microphone, least confidence and order; all of them in the address (`?group=birds&species=…&microphone=…&confidence=0.7&sort=oldest`). A row opens in the inspector with its clip. *Export* (CSV or NDJSON, `GET /detections/export`): the detections of the range with the list's filters, oldest first, as a plain link the browser saves as it streams. *Species* (`/discover/species`): the species heard in the range as cards, 48 at a time (`GET /species`): picture, name in the interface language, scientific name, detections and when last heard; a search by name and the order (most detections, last heard, name) in the address (`?q=…&order=name`). A card leads to the species' page; a species that *Show more* brings again (its count changed between two pages) is left out. A species without a picture the station can serve (every bat today) shows its group's sign; a picture's author and licence open from the © on it. Pictures load only near the screen. *Statistics* (`/discover/statistics`): detections and species with the new ones (`GET /stats/summary`), the ten most heard and the ten rarest species (`GET /species`, `sort=-detection_count` and `detection_count`; the rarest leave out those the most heard list, so a range with few species shows none twice), read for a new range or group only, not as the clock ticks, since they group the detections themselves; a note under them says that tiles and charts count from the hourly rollups and can differ from the lists; detections over time, by hour of day (summed from the heat map), per tenth of confidence (`GET /stats/detections/confidence`) and the heat map; a bar of the timeline and an hour of the heat map open in the inspector. *All* on the two new tabs means the animal species (`category=bird,bat,mammal,amphibian,insect`, as on the Overview); sound classes such as an engine stay in *Detections*. Not built: review by keyboard (waits for the API's writes), the Dawn chorus and Migration tabs; the app does not explain a refused download (too many detections, or another export streaming): the browser only reports a failed one, and the menu says beforehand that a very large selection is refused |
| Species page | `/discover/species/<id>`, a place inside Discover: portrait (picture, description and their sources from the API, in the interface language), what the station has heard of it since it listens, and for the range its detections over time, by hour of day and as a list. *Open in Discover* carries the species as filter. *Most heard species* and the details of a detection link to it. Not built: the watchlist (a write), species in the command palette |
| Timeline | *Recording coverage*: a row per microphone, a cell per hour (ranges up to two days) or day, each recorded without a gap, with gaps, not at all, or not expected; a cell opens in the inspector and becomes the range. Under it the recordings of the range, 50 at a time, with filters for a microphone, *only with detections* and the order, in the address (`?microphone=…&detections=1&sort=oldest`). A recording opens in the inspector: listening (the 48 kHz file where the station keeps one, else the raw one), the spectrogram, its files and what each analyzer made of it. Not built: the detections of a recording marked on its spectrogram, an enlarged spectrogram, download |
| Spectrogram | The station's intensity map of the raw stream (`GET /recordings/{id}/spectrogram`, an 8-bit image of levels), asked for at the width it is shown at; above 300 kHz sample rate it ends at 150 kHz. The app colours it with the token package's scale between the median and the loudest levels of that recording, says the two in dBFS under it, and draws the axes. While the station is busy drawing another one (`503` with `Retry-After`) it waits and asks again. While the recording plays, a line shows where; a click moves there. Nothing is computed from the audio in the browser |
| Live, Environment | A page that says it is not built yet |
| Settings | Language and theme of this browser. *Station*: the station's settings (`GET /settings`), read-only and read once on opening, section by section as the station sends them, with the app's labels (`settings_field_<section>_<field>`) and values in their units (`_percent`, `_bytes`, `_s` …; `lib/settings/fields.ts`); a field the app has no label for yet is shown by its name, so a field a release adds appears without a change here. A section stored invalid is shown as such with its rejected fields, each in the app's words for its error code (`settings_error_<code>`), never with a value; which values its service runs on instead the station does not say, so neither does the app. `lib/settings/messages.test.ts` checks that every field of the recorded `GET /settings` (`e2e/recorded/settings.json`) has a label in every language; `e2e/settings.spec.ts` covers the page. Not built: changing them (waits for the API's writes), the microphone profiles (`GET /microphone-profiles`, served; the inspector already shows a microphone's profile by its slug, and what it records) |
| Sign-in | None of its own: the Gateway's basic auth, until ADR-0034 is decided |

### What the API does not serve yet

The app asks for these operations of the [contract](../docs/api/openapi.yaml) once; while they answer `404` or `501`, their cards show an empty state that names what is missing, and fill in without a change to the app once they answer.

| Operation | Where it is missing |
| --- | --- |
| `GET /station/status` | *Recording* tile, station dot in the header, *System* and *Services* under Station → Diagnostics |
| `GET /sync`, `GET /sync/uploads` | *Upload* tile, *Upload* and *Upload attempts* under Station → Storage and Sync |
| `GET /stats/recordings/coverage` | *Recording coverage* under the Overview's timeline and on Timeline |
| `GET /alerts` | The bell in the header, which is not shown until the operation answers, and *Active alerts* under Station → Diagnostics. An alert is worded by its code and leads to the page of its cause; a code the app does not know shows as sent, with its subject and parameters |
| Media (`clip_url` of a detection, audio and spectrogram of a recording) | *Play clip* in the details of a detection; *Listen* and the spectrogram in the details of a recording |

An animal group is a species category (`bird`, `bat`), asked for with `category` of `GET /detections`; the species filter offers the species of the group detected in the range (`GET /species?category=…`, at most 500).

A microphone's recording state is `unknown` from the API until the station reports live state; the card says so and does not guess.

Times are shown and bucketed in the station's time zone (`timezone` of `GET /station`). While the station has none set, the browser's zone is used, and a note under the heat map and in the range panel says so; the same note names the station's zone where the browser is in another one (`src/lib/range/range.svelte.ts`, `zone`).

## 2. Working on it

The package is self-contained: `pnpm` in this directory, Node as `package.json` names it.

| Command | Does |
| --- | --- |
| `pnpm install` | Installs the dependencies (`pnpm-lock.yaml`) |
| `pnpm run dev` | Dev server; proxies `/api` to `SILVASONIC_API_ORIGIN` (default `http://127.0.0.1:8000`, the `api` service of a running stack) |
| `pnpm run build` | The static build in `build/`, which the Gateway image serves |
| `pnpm run gate` | The static gate: Biome, design tokens and API types unchanged, `svelte-check` (runes only), unit tests |
| `pnpm run fix` | Biome with fixes |
| `pnpm run test:unit` | Vitest, for logic without a browser |
| `pnpm run test:e2e:container` | Playwright against the build, in desktop and phone viewport, inside the official Playwright image (needs `pnpm run build` first) |
| `pnpm run gen:api` | `src/lib/api/schema.d.ts` from `docs/api/openapi.yaml` and `src/lib/api/fleet-schema.d.ts` from `docs/api/fleet-openapi.yaml`; `gen:api:check` fails when either differs |
| `pnpm run design:sync` | Fetches the pinned release of the design tokens into `vendor/arbo-design`; `design:check` verifies the copy |
| `pnpm run record:api` | Records the answers of a running API into `e2e/recorded/` for the browser tests |

## 3. Design tokens

Colours, type and chart colours come only from the token package `arbo-design` (`tokens.css`, `shadcn.css`, `echarts.json`); no file of the app holds a colour of its own. The package's repository is private, so the image build on a station could not fetch it: the tagged release is copied into `vendor/arbo-design` by `scripts/sync-design.mjs`, which records the tag, the commit and a checksum per file in `RELEASE.json`. A new release is taken by changing the tag in that script and running `pnpm run design:sync`.

## 4. Tests

*   **Unit (Vitest):** time range and zones, buckets of the charts, the coverage grid, the levels and colours of the spectrogram, filters in the address, formats, navigation, theme rule, the log panel's ring buffer, event-stream reading, pause and reconnect with backoff (fake timers, a stream the test writes into); beside the code as `*.test.ts`.
*   **Browser (Playwright):** the built app against the recorded answers of a real station (`e2e/recorded/`, played back by `e2e/api.ts` at a fixed clock), once in the wide shell and once in the phone shell. The answers of operations the API does not serve yet are written by hand in the contract's shapes (`e2e/reported.ts`) to show the cards filling in. No station and no stack is needed.

## 5. Out of Scope

*   **Does NOT** read the database, Redis or the filesystem; everything goes through the Station API (ADR-0032).
*   **Does NOT** render on a server: the build is static files (ADR-0036).
