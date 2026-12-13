# Web Interface

> **Status:** partial — v0.11.0 ([Milestone](../development/milestones/milestone_0_11_0.md)); what is built: [web/README.md](https://github.com/kyellsen/silvasonic/blob/main/web/README.md) · **Served by:** the Gateway, as static files; no container and no port of its own ([ADR-0036](../adr/0036-svelte-spa-frontend.md))
> **Prototype:** The `web-mock` service (v0.2.0 until its retirement on 2026-12-07) implemented the full UI shell with mock data; its code is kept at tag `v0.9.0`. See [web-mock README](https://github.com/kyellsen/silvasonic/blob/v0.9.0/services/web-mock/README.md).

The Web-Interface is the local management console for the Silvasonic recording station. It provides a real-time system dashboard, device management, service configuration, and live audio monitoring — all from a browser, without SSH.

---

## 1. Architecture & Technology Stack

### 1.1 Core Philosophy (TO-BE)

The Web-Interface is a single-page application: a static SvelteKit build that the Gateway serves ([ADR-0036](../adr/0036-svelte-spa-frontend.md)). It reads and changes the station through the Station API, `/api/v1`, and nothing else ([ADR-0032](../adr/0032-api-first-station-contract.md)). The server-rendered design of [ADR-0003](../adr/0003-frontend-architecture.md) (FastAPI + Jinja2 + HTMX) is superseded.

### 1.2 Backend

None of its own. Everything the interface shows or changes goes through the [API service](api.md).

### 1.3 Frontend Stack

The stack is [ADR-0036](../adr/0036-svelte-spa-frontend.md)'s; the look is in [UI, UX & Design System](../arch/frontend_design_system.md).

### 1.4 State Management & Data Flow

**Data access (TO-BE):** The Station API only ([ADR-0032](../adr/0032-api-first-station-contract.md)). The interface never reads the database, Redis or the filesystem; media arrives as URLs the API serves.

**Live data (TO-BE):** Status, events and logs arrive as Server-Sent Events from the API. The API is the subscriber of the [Read+Subscribe Pattern](../arch/messaging_patterns.md#4-read-subscribe-pattern); the interface subscribes to the API's streams.

**State Reconciliation Pattern (Control):**
- The Web-Interface does **not** orchestrate containers directly.
- It sends changes to the API, which writes desired state to the database and sends the Reconcile-Nudge ([ADR-0032](../adr/0032-api-first-station-contract.md)).
- The Controller picks up the nudge and performs the actual container lifecycle actions ([ADR-0017](../adr/0017-service-state-management.md)).

### 1.5 Operational Constraints

- **Contract only:** Lists, media and live data come from `/api/v1`; how the API keeps them (database first, no filesystem scanning) is the [API service](api.md)'s concern.
- **No server state:** The interface is static files; all state lives behind the API.

---

## 2. Design System

- **Look:** Shared design tokens and components per [UI, UX & Design System](../arch/frontend_design_system.md) and [ADR-0036](../adr/0036-svelte-spa-frontend.md).
- **Typography:** Geist for UI text, Geist Mono for data values and log output.
- **Data Visualization (TO-BE):** Apache ECharts for time-series, heatmaps, histograms. Wavesurfer.js v7 with Regions plugin for BirdNET/Bats annotation overlay, Timeline, Minimap, pre-computed peaks.
- **Offline:** All assets are part of the static build. No CDN at runtime.

---

## 3. UX Concept

### 3.1 Layout & Navigation

> **Superseded for the v0.11.0 interface:** the regions, the navigation and the rules for inspector, time range and player bar are specified in [Shell and Interaction Model](../arch/web_interface_shell.md). The paragraph below describes the shell of `web-mock`.

Five fixed zones: Header, Sidebar Nav, Main Content, Inspector (right), Footer. Sidebar has two groups: **System** (Dashboard, Recorders, Processor, Cloud Sync) and **Modules** (Livesound, Birds, Bats, Weather). Settings + About pinned to bottom.

> [!IMPORTANT]
> **Conditional Module Rendering:** Module sidebar entries are only visible when the corresponding module is enabled in Settings → Modules. This is DB-driven; the retired web-mock showed all modules always.

### 3.2 Navigation Routing Rulebook

| Content Type                             | Pattern                    | Applies To                           |
| ---------------------------------------- | -------------------------- | ------------------------------------ |
| Hardware/Service instances (hard-limited) | **Bento-Grid → Inspector** | Recorders (max 5)                    |
| Worker results / data analyses           | **Horizontal Tabs**        | Birds, Bats, Weather                 |
| Admin subsections                        | **Horizontal Tabs**        | Settings                             |

### 3.3 Action Risk Classification

| Class                   | Badge | Mechanism                                                        |
| ----------------------- | ----- | ---------------------------------------------------------------- |
| **Safe**                | ✅     | Execute immediately (export, rename, test, browse).              |
| **Guarded**             | 🟨     | Impact preview + "Apply at next safe point" or schedule.         |
| **Forbidden while REC** | ⛔     | Button disabled + tooltip. Admin override: 2-step typed confirm. |

---

## 4. Page Blueprints

> **Implementation reference:** All pages below were prototyped in `web-mock/templates/` with `mock_data.py` (tag `v0.9.0`). The real interface draws the same data from the Station API ([ADR-0032](../adr/0032-api-first-station-contract.md)).

### 4.1 Dashboard

**AS-IS:** Built as *Overview* (`/`) with four *Now* operational tiles (*Recording* → `/station`, *Storage* → `/station/storage`, *Upload* → `/station/storage`, and *Analysis* → `/station/modules`) above the range headline tiles (*Detections*, *Species*, *Recorded*), open-alerts strip, latest detections, most heard species, timeline, recording coverage, and activity heat map. *Analysis* shows the station's waiting total (`status.analysis.pending_count`, stating *Nothing waiting* in words when zero) and per-analyzer counts by display name when `GET /modules` is available (showing switched-off analyzers as *Off*, never as `0 waiting`), deriving its tile state from `status.components` (`kind: "analysis"`), active `analysis.*` alerts (sharing the shell's single `GET /alerts?state=active` read with the header bell and Overview's alerts strip), and — when `status.components` lists no analysis entry — the analysis entries of `GET /modules`, without client-side count thresholds. In the *Species* tile, the *New* species count links to *Discover › Species* (`/discover/species`) for the same period (and active analyzer, if chosen), ordered newest first (`order=first`) and narrowed to new species (`new=1`).

**TO-BE:** Bento-Grid of system function cards: Orchestration (Controller status), Data Pipeline (Processor status), SSD Storage, CPU, RAM, Uptime. Active Alerts. ECharts upload throughput chart.

### 4.2 Recorders (Bento-Grid, max 5)

Grid of Recorder Cards: live level bar, sample rate, channels, segment, gain, status. Detail view via click. Inspector shows Wavesurfer.js audio preview (TO-BE).

**AS-IS:** Built as *Station › Microphones* (`/station`); see [§4.11](#411-analyzer-filter-spectrogram-band-microphone-actions-and-navigation-as-is) for the card actions, connection and enrollment filters, and inspector profile facts.

### 4.3 Processor

Single page (no tabs): Indexer file table + Retention event log. Storage & Retention configuration is managed in **Settings → Storage & Retention**.

### 4.4 Cloud Sync (Single-Target)

Single-page view: upload queue size, throughput, last sync, status, configured remote target. Replaces the former multi-target "Uploaders" Bento-Grid (KISS refactoring, v0.6.0).

**AS-IS:** Built under *Station › Storage and Sync* (`/station/storage`). *Upload attempts* (`GET /sync/uploads`) can be narrowed by outcome (`?uploads=failed|succeeded`) and period (`from`/`to` via *Last hour* or *Last 24 hours* in `?uploads_period=1h|24h`, showing the resolved station-time bounds, or custom wall-clock bounds in `?uploads_from=…` / `?uploads_to=…`). Custom bounds whose resolved instants in the station's time zone are not in order (for example across a spring-forward clock change) are refused inline with the reason without sending a request or falling back to all uploads, both at the form and when opened from a URL.

### 4.5 Birds / Bats (Tabs)

`[ Discovery ] [ Analyzer ] [ Statistics ]`

**AS-IS:** Built as *Discover* with the group switch (*All* plus the animal groups and sound classes the station has heard, from `GET /stats/categories`) and the tabs *Detections*, *Species* and *Statistics*: the detections as a list with filters, a row opening in the inspector with its clip and its `Detection.details` (BirdNET sensitivity, window overlap, minimum confidence, location filter, and range/coordinate metadata; Bats pass windows, mean/minimum confidence, and clip window; any unknown field shown under its raw key, and nothing extra when absent); the species as cards with picture, sortable by detection count, last detection, first detection newest first (`?order=first`, `GET /species?sort=-first_detected_at`), or name, with a *Only new in this period* filter (`?new=1`, paging `-first_detected_at` without a window so the API orders by `first_ever_detected_at` descending and stopping at the first species older than the period) and a text *New* badge on cards whose `first_ever_detected_at` falls in the active period; ECharts statistics. What each tab shows: [web/README.md](https://github.com/kyellsen/silvasonic/blob/main/web/README.md).

**Statistics filters (AS-IS):** *Discover › Statistics* (`/discover/statistics`) and each species page (`/discover/species/<id>`) offer a microphone picker (`?microphone=<id>`, hidden on single-microphone stations unless the URL names a microphone) and a minimum-confidence slider (`?confidence=<0.1..0.9>`, in whole tenths from the station's analyzer floor up to 90 % to match the hourly rollup bands, defaulting to all detections) beside the group and analyzer filters. An unknown or removed microphone id in the URL is shown as *Unknown microphone* with a clear action and sends no `microphone_id`. On `/discover/statistics`, `microphone_id` narrows the timeline, heat map, hour profile, and confidence histogram, while `min_confidence` narrows the summary tiles, *Most heard* / *Rarest species* lists (`GET /species`), timeline, heat map, and hour profile; the summary tiles (`GET /stats/summary`) and species lists (`GET /species`) do not follow the microphone filter and say *Counts all microphones* while one is chosen, and the confidence histogram (`GET /stats/detections/confidence`) does not follow the confidence filter and says *Shows all confidence levels* while one is set. In the *Species* tile on `/discover/statistics`, the *New* species count links to *Discover › Species* (`/discover/species`) narrowed to new species newest first (`order=first&new=1`) for the page's period (keeping the active group and analyzer). On `/discover/species/<id>`, both filters narrow the timeline, heat map, detections list, and export, while the all-time panel (*Since the station listens*, `GET /species/{species_id}`) follows neither and states next to its count which filter it does not follow while active. Follows the station shell's read access.

**TO-BE:** Wavesurfer.js spectrogram with annotation regions in the inspector, and review by keyboard.

### 4.6 Weather (Tabs)

`[ Overview ] [ Current ] [ Statistics ] [ Correlation ]`

ECharts time-series for temperature, precipitation, humidity, pressure, wind. Correlation: dual Y-axis — detections overlaid with weather parameters (TO-BE).

### 4.7 Settings (Tabs)

`[ General ] [ Modules ] [ Storage & Retention ] [ Remotes ] [ Network ] [ User ]`

- **Modules:** Toggle per module with system reload. Module state drives sidebar visibility.
- **Remotes:** Single-target upload configuration (Nextcloud, S3). Test Connection + Save.
- **Network:** **AS-IS:** a page of its own, `/settings/network` ([ADR-0048](../adr/0048-network-setup-wifi.md)): the connection and the Wi-Fi signal, the last trial of a network, the radio and its country, the known networks in priority order with Connect now, and a scan; the password form warns while the page is served over plain HTTP. What it shows: [Feature Catalog](../arch/frontend_features.md#tab-network). **TO-BE:** the setup access point (v0.13.0) and Tailscale's state (`GET /system/network`).
- **User:** Password management for local admin.

### 4.8 Observability (TO-BE)

`[ Metrics ] [ Events ]`

Per-service CPU/RAM/disk I/O charts (ECharts). Human-readable audit trail. Logs exclusively in Footer Console.

**AS-IS (Logs):** Built under *Station › Diagnostics* (`/station/diagnostics`). The *Logs* card combines service (`component_id`), lowest level (`min_level`), text search (`q`, sent to `GET /logs` and matched case-insensitively on live SSE lines), and time window (`from`/`to` via *Last hour* or *Last 24 hours* in `?log_window=1h|24h`, showing the resolved station-time bounds, or custom wall-clock bounds in `?log_from=…` / `?log_to=…`), all kept in the URL (`?log_service=…&log_level=…&log_q=…`). Custom bounds whose resolved instants in the station's time zone are not in order (for example across a spring-forward clock change) are refused inline with the reason without sending a request or falling back to live mode, both at the form and when opened from a URL. Looking back at a past window stops the live SSE tail (`GET /logs/stream`) and announces that it is stopped along with the resolved bounds; when older matching lines exist behind `next_cursor`, a banner shows that older matching lines exist with a button to load older pages on demand without opening the stream; returning to *Live* starts the stream again. Each line carrying structured `fields` expands in place to show them as plain text, and an empty filtered result (shown only after a read succeeds, never while loading or waiting to reconnect) names the active filters that produced it.

### 4.9 Maintenance (TO-BE)

`[ Updates ] [ Backup & Export ]`

Updates require REC = IDLE.

### 4.10 Downloads and Exports (AS-IS)

- **Recording audio (`GET /recordings/{recording_id}/audio`):** Offered on the recording page (`/timeline/recordings/<id>`) and in the recording inspector panel, with one download control per stored stream the API reports as available (`raw`, `processed`). Unavailable streams (never recorded, missing on disk, or deleted by retention) show no download control. A plain click or `Enter` probes availability with `HEAD` (timed out within 4 s, inside the browser's transient user-activation window) before triggering the browser's own download, so `404`, `410`, `5xx`, or network failures are shown inline without starting a broken or empty download and without buffering audio in browser memory; modifier clicks and browser context-menu saves follow the plain link directly.
- **Detection clips (`GET /detections/{detection_id}/clip`):** Offered in the detection inspector panel whenever the API provides `clip_url`, using the same plain-click `HEAD` check and inline error handling; omitted when no clip is available.
- **Proposed audio file names (AS-IS):** Audio download links carry an empty `download` attribute (`download=""`) so the browser names each saved file from the Station API's `Content-Disposition` header rather than a client-guessed extension (preserving `.flac` and `.wav` alike). The Station API sends `inline; filename="<stored basename>"` for recordings and `inline; filename="<recording stem>_clip_<start ms>-<end ms><ext>"` for clips, falling back to `{recording_id}_{stream}{ext}` or `{detection_id}{ext}` when a stored basename fails the strict ASCII filename pattern.
- **Detection exports (`GET /detections/export`, CSV and NDJSON):** Offered through the shared export menu on *Discover* (`/discover`, matching the active time range and Discover filters including any chosen analyzer), on each species page (`/discover/species/<id>`, preset to that species, the active time range, and any chosen analyzer), and on each recording page (`/timeline/recordings/<id>`, preset to that recording). Each export sends the same filter query as that page's detections list, apart from paging and sort order.
- **Access:** Follows the station shell's read access (`viewer` role when sign-in is active, or open while sign-in is inactive, regardless of `writes_enabled`) — any viewer who may listen may download audio and export detections.

### 4.11 Analyzer Filter, Spectrogram Band, Microphone Actions, and Navigation (AS-IS)

- **Analyzer filter (`?analyzer=<id>`):** Offered on *Overview* (`/`), *Discover › Detections* (`/discover`), *Discover › Species* (`/discover/species`), *Discover › Statistics* (`/discover/statistics`), and each species page (`/discover/species/<id>`), whenever the station reports more than one available analysis module (`GET /modules` with `category: "analysis"`, falling back to `GET /info` `capabilities`); hidden on single-analyzer stations. Defaults to all analyzers (omitting the query parameter) and passes `analyzer` to every analyzer-aware endpoint on those pages (`/stats/summary`, `/stats/detections/timeline`, `/stats/detections/heatmap`, `/stats/detections/confidence`, `/species`, `/detections`, and Discover/species exports). Follows the station shell's read access.
- **Spectrogram frequency band (`min_frequency_hz`, `max_frequency_hz`):** Offered on every recording page (`/timeline/recordings/<id>`) and in the recording inspector panel. Presets adapt to the displayed stream's sample rate: *Full band* (`0` to Nyquist) always, plus *Ultrasonic* (`9 kHz` to `min(Nyquist, 150 kHz)`) and *Audible* (`0` to `24 kHz`) for recordings above 96 kHz. Free lower/upper kHz inputs validate within `0` and Nyquist (`lower < upper`), refusing invalid bounds inline without sending a request. The frequency axis labels, detection overlays, and playback cursor follow the chosen band: detections carrying explicit frequency bounds render as clipped/hidden boxes, while detections without bounds (every current analyzer) render as time-span markers along the top edge of the plot. The recording inspector pages a recording's detections up to 1,000 and notes in one line when more exist. Follows the station shell's read access.
- **Station microphones (`/station`):** Each microphone card offers an *Edit* action when `auth.can("operator")` allows writes (`operator`/`admin` while signed in and `writes_enabled` is not `false`, or `writes_enabled === true` while unauthenticated); activating it opens and focuses the existing inspector `MicrophoneForm` (no second form). When the station knows more than one microphone (or while `?connection=` is active in the URL), a connection filter (`?connection=connected|disconnected`) narrows the list through `GET /microphones?connection_state=…` (read access); whenever any known microphone is not enrolled (or while `?enrollment=` is active in the URL so a deep link can still be cleared), an enrollment filter (`?enrollment=pending|enrolled|ignored`) narrows the list through `GET /microphones?enrollment_state=…` (alongside the connection filter when both are shown), and stays hidden otherwise when every microphone is enrolled. Inside the microphone inspector, `ProfileFacts` renders the assigned profile's facts from `GET /microphone-profiles` (description, hardware, origin, usage, audio, processing, and stream settings with units — or its slug with an unknown-profile notice when absent from the list, falling back to `microphone.capture` if the endpoint cannot be read), and where `MicrophoneForm` is shown, `ProfileFacts` follows the profile chosen in the form (noting when the choice is not saved yet) without a second profile selector.
- **Capability-gated `/live` and header notifications severity (`min_severity`):** `/live` appears in the wide sidebar menu, the phone tab bar, and the command palette only when `GET /info` reports the `live_audio` capability (matching `/environment` and `weather`). Inside the header notifications popover, open alerts can be narrowed by `min_severity` (*All*, *Warning+*, *Critical*) through `GET /alerts?state=active&min_severity=…`, while the bell badge continues to report all open alerts.

### 4.12 Fleet Console (AS-IS)

When `GET /info` advertises the `fleet` capability, the same static build runs as the Fleet Console under `(fleet)` (`/stations` and `/stations/<id>`, [ADR-0047](../adr/0047-fleet-stage-1-status-reports.md)):

- **Stations list (`/stations`):** Lists every station that has reported (`GET /stations`), ordered by concern (no contact, fault, degraded, in order), and refreshes every 30 s while visible. A URL-persisted state filter (`?state=silent|error|degraded|ok`, omitted for all states) narrows the list through `GET /stations?state=…`.
- **Alert history (`/stations` and `/stations/<id>`):** Both pages show fleet alerts newest first through `GET /alerts` (`?station_id=<id>` on a station's page), paged 50 at a time with cursor pagination (*Show more*). *Active* (`state=active`) stays the default view and refreshes every 30 s and on tab return while on the first page; *All* (omitting `state`) and *Resolved* (`state=resolved`) live in the URL (`?alerts=all|resolved`), display start time (`raised_at`), end time (`resolved_at`), duration (`params.duration_s` when reported), plain-language resolution labels (`params.resolution`: `reported`, `recording`, `not_expected`, `cleared`), and any dropped-report count (`params.dropped_count`) on resolved silence alerts, and retry automatically on the same cadence only until an initial read succeeds (recovering after the fleet server was unreachable without moving loaded history under the reader); views that are not polling never claim that the page tries again.
- **Station status, report details, and daily timeline (`/stations/<id>`):** Shows last/first contact, clock summary, today's detections, uptime, upload queue, host resources, hardware, time zone, software version (`report.station.software.version`), and dropped reports (`report.dropped_count`, marked as a warning when above zero); microphones; storage usage and forecast; daily detection timeline (`GET /stations/{station_id}/stats/detections/timeline?bucket=day`, the sole bucket Stage 1 accepts); and station tokens (list, create with one-time secret, revoke).
- **Removing a station (`/stations/<id>`):** Offered through `DELETE /stations/{station_id}` (`x-required-role: admin`), gated by the app's existing `canPerform("admin", ...)` check (requiring an `admin` session when `auth_methods` is active, or `writes_enabled: true` on the Stage 1 admin listener). A confirmation dialog names the station, explains that the server deletes its stored reports, daily counts, alert history, and tokens while leaving the station itself and its local data untouched, and enables submission only after typing the station's exact name. On `204`, the Console returns to `/stations` with a confirmation notice and the removed station is gone; `403`, `404`, and `409` refusals are shown inline using the Console's localized code-mapped message (or problem title for unknown codes), never exposing raw server `detail` text.
- **Not exposed by the Fleet API yet:** `push_held` on alerts (internal database column, not in `FleetAlert`), timeline buckets other than `day` (Stage 1 answers `422 not_supported`), report sample history (`GET /stations/{station_id}/reports`, `planned`), and alert acknowledgement (`POST /alerts/{alert_id}/acknowledge`, `planned`).

---

## 5. Migration Path: Web-Mock → Web-Interface

The former path — clone `web-mock` and replace its mock data route by route — is void under [ADR-0036](../adr/0036-svelte-spa-frontend.md); the application is built anew, and `web-mock` was retired on 2026-12-07 ([Milestone v0.11.0](../development/milestones/milestone_0_11_0.md), Phase 7).

---

## 6. Scope Boundaries

- **No Orchestration:** Does not start or stop containers — that is the Controller's job.
- **No Media Processing:** Does not record audio, run ML inference, or process signals.
- **Internal Network Only:** Not a public API. Accessible locally or via Tailscale VPN.
- **RBAC:** Planned for v1.9.0+ (multi-user). Not in scope for v0.9.0.

---

## 7. See Also

- [ADR-0036: Svelte Single-Page Application on the Station API](../adr/0036-svelte-spa-frontend.md)
- [ADR-0032: API-First Station Contract](../adr/0032-api-first-station-contract.md)
- [ADR-0003: Frontend Architecture](../adr/0003-frontend-architecture.md) — superseded by ADR-0036
- [ADR-0017: Service State Management](../adr/0017-service-state-management.md)
- [ADR-0021: Frontend Design System](../adr/0021-frontend-design-system.md)
- [ADR-0022: Live Log Streaming](../adr/0022-live-log-streaming.md)
- [Web-Mock README](https://github.com/kyellsen/silvasonic/blob/v0.9.0/services/web-mock/README.md) — the retired prototype, at tag `v0.9.0`
