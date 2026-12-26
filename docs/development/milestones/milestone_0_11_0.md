# Milestone v0.11.0 — Web-Interface (Svelte)

> **Target:** v0.11.0 — The station's interface: a Svelte single-page app on the Station API, replacing `web-mock`
>
> **Status:** 🧩 Begun (the app runs on `main`, served by system Caddy on native stations since v0.9.4; settings editing, timeline filters, first-run setup, login, account, users/tokens and audit-log UI, and the network helper daemon are built; API auth enforcement, `arbo_design` release tagging, Feature Catalog navigation update, OS Wi-Fi country wiring, and live station Wi-Fi checkpoint tests remain open; audited on 2026-12-22)
>
> **References:** [ADR-0036](../../adr/0036-svelte-spa-frontend.md), [ADR-0021](../../adr/0021-frontend-design-system.md), [ADR-0032](../../adr/0032-api-first-station-contract.md), [ADR-0017](../../adr/0017-service-state-management.md), [ROADMAP.md](https://github.com/kyellsen/silvasonic/blob/main/ROADMAP.md)
>
> **User Stories:** [Dashboard Stories](../../user_stories/dashboard.md), [Web-Interface Stories](../../user_stories/web_interface.md)

---

## Overview

This milestone takes over the scope the former v0.9.0 planned for a FastAPI + Jinja2 + htmx interface (ADR-0003). Under ADR-0036 the interface is a SvelteKit app in static mode: system Caddy (the Gateway) serves its files from `/opt/silvasonic/current/web` on native stations (ADR-0042), and it talks to the station only through `/api/v1`. There is no web container. The application shares its frontend stack and its design tokens with Arbosphere; of ADR-0021, type, icons, charts and audio stay (ADR-0036).

### Prerequisites

| Milestone   | Feature                               |
| ----------- | ------------------------------------- |
| **v0.10.0** | Station API with authentication and roles |

---

## Phase 1: Decisions

### Tasks

- [x] Accept or reject ADR-0036; on acceptance set ADR-0003 to *Superseded*, amend ADR-0021 and update the documents ADR-0036 lists (`AGENTS.md` §5 Web and Frontend rows, `docs/arch/frontend_design_system.md`, `docs/services/web_interface.md`)
- [x] Colour direction of the product family decided: shared neutrals, one action blue, one area colour per screen, the cornflower-to-magenta gradient as the family's signature (`arbo_design`, ADR-0036)
- [x] Silvasonic's area colours decided: magenta for observing, teal for environment, slate for the station (`arbo_design`)
- [ ] The shared design token package `arbo_design` has a tagged release and Arbosphere uses it too *(open — `web/package.json` still links `"arbo-design": "link:./vendor/arbo-design"`; no tagged release yet)*
- [x] Shell and interaction model decided on a click prototype: header, menu and inspector as panels, player bar, one time range, theme in one click ([Shell and Interaction Model](../../arch/web_interface_shell.md))
- [ ] Revise the page sections of the [Feature Catalog](../../arch/frontend_features.md) to the new navigation (Overview, Discover, Timeline, Live, Environment, Station, Settings) *(open — `docs/arch/frontend_features.md` still uses the retired `web-mock` sections: Dashboard, Recorders, Processor, Cloud Sync, Birds, Bats, Weather, Livesound)*
- [x] Give the click prototype's sources a durable home, or decide that the specification alone is the reference (frozen in `prototypes/station-mock/` on 2026-12-02; the specification holds where they differ)

---

## Phase 2: Application Skeleton

**Goal:** A built app the Gateway serves, with login and both languages.

### Tasks

- [x] SvelteKit (Svelte 5, TypeScript, `adapter-static`), built into static assets served by Caddy (4cd150bd; historically built in the Gateway container image in 4a15cc90, now built into `/opt/silvasonic/current/web` in `.github/workflows/stage2-bundle.yml` and served by system Caddy per ADR-0042)
- [x] Tailwind CSS 4 and shadcn-svelte on `bits-ui`, themed from the shared design tokens; light and dark follow the system (ADR-0036) (4cd150bd; `lib/theme/theme.svelte.ts` follows `prefers-color-scheme`; a toggle in the header and in Settings sets the other scheme, `e2e/shell.spec.ts`)
- [x] Biome and `svelte-check` (runes only) in the gate for the web package (`pnpm run gate`: Biome, design check, generated-types check, `svelte-check`, Vitest; stage 7 of `scripts/ci.py` and the job `web` in `.github/workflows/ci.yml`)
- [x] Paraglide message catalogues for English and German; species names come from the API (AGENTS.md §2) (4cd150bd; `web/messages/en.json`, `de.json`; German in `e2e/overview.spec.ts`, `shell.spec.ts`, `fleet.spec.ts`)
- [ ] Login and session handling against the API (ADR-0034) *(built in part — first-run setup `web/src/routes/setup/+page.svelte`, sign-in `web/src/routes/login/+page.svelte`, account sessions/password/tokens `web/src/routes/(station)/account/+page.svelte`, and 401/CSRF handling are built and tested in `web/e2e/auth.spec.ts`; missing: live API enforcement on domain routes and `GET /info` reporting `auth_methods`/`setup_required`, tracked in v0.10.0 Phase 3)*
- [x] App shell per the [Shell and Interaction Model](../../arch/web_interface_shell.md): header with station menu, menu that folds to a rail, inspector, player bar, time range; phone shell with tab bar and sheets (4cd150bd; `e2e/shell.spec.ts` on a desktop and a phone viewport)
- [x] The time range is part of the URL; chart marks that open the inspector are reachable by keyboard (both open in the prototype) (4cd150bd; `?range=` in `e2e/discover.spec.ts`, `lib/charts/marks.ts` with `marks.test.ts`, arrow keys in `e2e/timeline.spec.ts`)
- [x] Gateway serves the build; Playwright end-to-end tests in CI (historically served by the Gateway container since 4a15cc90; on native stations since v0.9.4 served by system Caddy from `/opt/silvasonic/current/web`. The specs in `web/e2e-stack/` still run in Playwright against the legacy container stack in the E2E Tests stage of `just ci` and the GitHub job `ci`, since run 31, c4c203c0 and 1cd89c58, until Stage 2b replaces it with the native process harness. The larger suite in `web/e2e/`, against recorded answers of a real station, runs in a container with `pnpm run test:e2e:container`, not in CI)

---

## Phase 3: Dashboard & Status

**Goal:** Live state of the station at a glance.

### Tasks

- [x] Service cards with live health from the API (heartbeats) (98fc8664; Station › Diagnostics lists the components of `GET /station/status`, each opening in the inspector; `e2e/station.spec.ts`; a status that cannot be read again shows as last reported, with a hollow dot, from `claude/web-stale-reads`, adb1510b, run 21)
- [x] System overview: disk, CPU, memory, clock sync state (Station › Diagnostics and Station › Storage and Sync, 4cd150bd; `e2e/station.spec.ts`)
- [x] Recording statistics: indexed, pending analysis, storage used (the Overview's tiles and Diagnostics, 4cd150bd; `e2e/overview.spec.ts`)
- [x] Service control toggles (API, v0.10.0 Phase 4) (a637645f; Station › Modules switches a module through `PATCH /modules/{id}`, shown only while `GET /info` says `writes_enabled`, which is off until the API has login; `e2e/station.spec.ts`)

---

## Phase 4: Settings & Users

### Tasks

- [x] Form-based editing of settings, validated by the API (`web/src/lib/settings/SettingsSectionForm.svelte`, `web/src/lib/settings/section-form.ts`, `web/src/routes/(station)/settings/+page.svelte`, tested in `web/e2e/settings.spec.ts` with `PATCH /settings/{section}`, `If-Match` and CSRF header)
- [x] User and token management for administrators: create, role (`viewer` / `operator` / `admin`, German UI: *Nur Lesen* / *Lesen & Schreiben* / *Admin*), revoke (ADR-0034) (`web/src/routes/(station)/users/+page.svelte`, `web/src/routes/(station)/account/+page.svelte`, `web/src/routes/(station)/audit-log/+page.svelte`, `web/messages/de.json`, tested in `web/e2e/auth.spec.ts`)
- [ ] ~~Update settings UI (coordinated with v0.14.0 / [ADR-0044](../../adr/0044-rollout-and-updates.md)): mode (`auto` default / `notify` / `manual`), reboot window, offline `.raucb` upload, update audit log and one-click rollback to previous slot~~ *(moot for MVP — [ADR-0044](../../adr/0044-rollout-and-updates.md) / v0.14.0 deferred post-MVP per [ADR-0042](../../adr/0042-native-units-rust-first.md) B-12 and ROADMAP `v0.14.0`)*

---

## Phase 5: Recordings & Audio

### Tasks

- [x] Recording list with sort and filter (time, microphone, duration, state) (`web/src/routes/(station)/timeline/+page.svelte` filters by time range, microphone, analyzer, duration `short`/`standard`/`long`, and state `all`/`uploaded`/`not_uploaded`/`deleted`/`with_deleted`/`unsynced`, tested in `web/e2e/timeline.spec.ts`)
- [x] Player with Wavesurfer.js v7; spectrogram drawn in the browser (the player bar plays the media URLs of the API through one audio element, and the spectrogram is the station's intensity map coloured in the browser, 271a0508. Wavesurfer.js v7 draws the waveform on the recording page and plays nothing: a click on it plays through the same player, 84476e9d, run 32; the page reads the file itself and gives up only once nothing has arrived for 30 s, from `claude/web-recording-followup`. In the gate and in CI, against the built stack: a recording plays its processed stream and seeks, both streams answer a byte range, the spectrogram renders, a detection plays its clip, a recording whose files are gone is shown as missing (`web/e2e-stack/plays.spec.ts`), and the recording page draws the waveform it read through the gateway and plays from a click on it (`web/e2e-stack/recording-page.spec.ts`). No use on a deployed station is recorded yet)
- [x] Detection overlay on the waveform (the recording's detections as marked stretches of its waveform, at least 8 px wide, a click on one opening its detection, 84476e9d, run 32; `web/e2e/recording-page.spec.ts`, and on the built stack the seeded detection where it lies, `web/e2e-stack/recording-page.spec.ts`)

---

## Phase 6: Detections & Charts

### Tasks

- [x] Detection timeline and top species (ECharts, themed from `arbo_design`; ADR-0036), from the rollups of v0.9.0 (4cd150bd, statistics in 9ff7337f; `e2e/overview.spec.ts`, `e2e/discover-tabs.spec.ts`)
- [x] Species pages with description and image (v0.9.0 Phase 6) (6995b6cb; the image comes from the species' `image_url` with its attribution; `e2e/species.spec.ts` covers the page, not the image)

---

## Phase 7: Retire `web-mock`

### Tasks

- [x] Remove `web-mock` from compose and the Gateway (ADR-0036): retired on 2026-12-07 (R11), the package, its image and its route included; the Gateway no longer waits for it. The Live and Environment pages are placeholders yet; a placeholder in the app is more honest than mock data beside it

---

## Network Setup: Wi-Fi (ADR-0048)

> **TO-BE.** Added on 2026-12-06 with the acceptance of [ADR-0048](../../adr/0048-network-setup-wifi.md). **AS-IS:** the prototype playbook switches the radio on and sets the country; the operator enters the network once with `nmcli --ask` on the station ([deploy/prototype](https://github.com/kyellsen/silvasonic/blob/main/deploy/prototype/README.md)).

- [x] Network helper: a root systemd unit on the host that talks to NetworkManager over D-Bus, reaches Wi-Fi client profiles only, listens on a Unix socket with `SO_PEERCRED`, with a memory limit and a high `OOMScoreAdjust` (`services/network-helper/src/silvasonic/network_helper/dbus_backend.py`, `server.py`, `deploy/native/stage2/systemd/silvasonic-network-helper.service` with `MemoryMax=128M`, `OOMScoreAdjust=900`, `SILVASONIC_NETWORK_HELPER_ALLOWED_USERS=silvasonic`, tested in `services/network-helper/tests/unit/test_dbus_backend.py`, `test_server.py`, `tests/unit/test_deploy_network_helper.py`; native host unit on `/run/silvasonic-network-helper/network-helper.sock` without containers since v0.9.4, ADR-0042)
- [ ] Network helper: the trial of a network under a NetworkManager checkpoint (Wi-Fi device only, `DELETE_NEW_CONNECTIONS`), its outcome kept for `GET /network`; tested on the Raspberry Pi against a real NetworkManager *(built in part — checkpoint trial and outcome persistence implemented in `services/network-helper/src/silvasonic/network_helper/dbus_backend.py` and `service.py`, verified end-to-end against a private-bus NetworkManager 1.52 stand-in in `services/network-helper/tests/integration/test_helper_blackbox.py` and persistence unit-tested in `services/network-helper/tests/unit/test_backend.py`; testing on the Raspberry Pi against a real NetworkManager needs the station)*
- [ ] Network helper: the Wi-Fi country through the operating system's mechanism, read off the station first *(built in part — `FileCountryStore` in `services/network-helper/src/silvasonic/network_helper/dbus_backend.py` stores the country in `/var/lib/silvasonic/network-helper/wifi-country`, unit-tested in `services/network-helper/tests/unit/test_dbus_backend.py`; wiring the OS regulatory-domain mechanism and reading it off the station first are missing — needs the station)*
- [x] The prototype playbook installs the helper (`deploy/prototype/station.yml` installs it when `-e silvasonic_network_helper=true`, default `false`, tested in `tests/unit/test_deploy_network_helper.py`; on native stations since v0.9.4, `deploy/native/install.py` installs `deploy/native/stage2/systemd/silvasonic-network-helper.service`, tested in `tests/unit/test_stage2_installer.py`)
- [x] Settings page "Network": known networks in priority order, add, change, remove and connect now, radio on and off, country with the time zone's proposal, scan, last trial; a warning while the page is served over plain HTTP (ADR-0048 §2.3) — `/settings/network`, `e2e/network.spec.ts` against played answers; on a station only once the helper serves `/network`
- [x] Docs: frontend features and web interface §4.7 (the Network tab), glossary (network helper, known network, setup access point) (`docs/arch/frontend_features.md`, `docs/services/web_interface.md` §4.7, and `docs/glossary.md` entries for Known Network, Network Helper, and Setup Access Point)

---

## Carried over from v0.9.0

A task that [v0.9.0](milestone_0_9_0.md#moved-to-later-milestones) left open and that this milestone carries.

- [x] Decide, with the review of detections in the interface, what the retention does with a reviewed detection (`review_state`): decided (WP-G1) — retention never deletes reviewed detections (`confirmed` or `rejected`) or their clips; only `unreviewed` detections age out. The retention remains off by default (`detection_max_age_days` unset)

---

## Out of Scope (Deferred)

| Item                                    | Target Version |
| --------------------------------------- | -------------- |
| Access from outside the LAN             | v0.12.0        |
| Live audio stream (Icecast)             | v1.1.0         |
| Weather correlation charts              | v1.2.0         |
| Multi-station central dashboard         | post-v1.0.0    |
| Alert / notification system             | post-v1.0.0    |
