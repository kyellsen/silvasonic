# ADR-0047: Fleet Stage 1 — Stations Report Their Status

> **Status:** Accepted • **Date:** 2026-12-05 • **Accepted by Kyell on 2026-12-06** (Console from tailnet only, server on `brain` as Podman Quadlet); **updated 2026-12-09** (station critical alerts forwarded as Phase 6b, alarm channel `ntfy` + e-mail; outside watcher remains open); **updated 2026-12-10** (alert resolve hold, per-code push budget, intake bounds, unified two-witness `recording.stalled`, resolved alerts kept without limit); **amended 2026-12-11** (stage 1 on a small VM under `fleet.silvasonic.de`, see [§2.7](#27-server-and-console)); **updated 2026-12-17** (expected microphone rule unified between station and server: connected, enrolled and enabled; enabled, enrolled and disconnected degrades without critical alert, see [§2.6](#26-alarms)); **amended 2027-01-01** (missing microphone degrades the station with reason `microphone_missing` and warning alert `microphone.missing`, no critical alert or push, see [§2.6](#26-alarms)) • **Decides what [ADR-0034](0034-authentication-and-authorization.md) and [ADR-0038](0038-connection-classes-and-upload-path.md) left open:** how a station proves its identity to a fleet server • **Stage 2 public fleet identity & tenancy:** [ADR-0050](0050-fleet-platform-identity-and-tenancy.md)

## 1. Context & Problem

From 2027-01-01 two stations run continuously at one house, and the year of data counts from that day. A station that stops recording, fills its disk or loses its clock has to be noticed within the hour, not at the next look. Today nothing outside a station knows how it is doing: [ADR-0032](0032-api-first-station-contract.md) and [ADR-0036](0036-svelte-spa-frontend.md) reserve a place for a fleet server and its Console, and nothing of either exists.

Kyell fixed the first stage on 2026-12-05: **overview and alarm for his own stations.** Collecting results centrally is the second stage; other users and remote control come after v1.0.

Four things bound the design:

*   A station sits behind a home router, later behind a mobile carrier. Nothing reaches it from outside.
*   Recording never depends on anything decided here (AGENTS.md §1).
*   Every client reads a station through `/api/v1` and nothing else (ADR-0032).
*   How people sign in is not decided (ADR-0034 is *Proposed*), and the Station API has no authentication of its own yet.

## 2. Decision

**We chose:** each station pushes a status report to one fleet server over HTTPS, once a minute, in the representations of the Station API. The fleet server keeps the last report, a thin history and the daily detection counts, shows them in the Console, and raises an alarm when a station falls silent or a microphone stops recording. Nothing flows from the server to a station.

The contract is [`docs/api/fleet-openapi.yaml`](../api/fleet-openapi.yaml); the shapes are in `silvasonic.core.schemas.fleet` (AGENTS.md §8).

### 2.1 What a station reports

A report is an envelope around documents the Station API already serves:

| Part | Representation | What it answers |
| --- | --- | --- |
| `station` | `Station` (`GET /station`) | Identity, name, software and contract version, hardware model, time zone; the location coarsened (§2.5) |
| `status` | `StationStatus` (`GET /station/status`) | Clock state, uptime, microphones recording against expected, the analysis backlog, the upload queue (its state and its length), state of every component |
| `microphones` | `Microphone[]` (`GET /microphones`) | Per microphone: enabled, enrolled, connected, recording state, time of the last segment |
| `storage` | `Storage` (`GET /storage`) | Disk use, retention level, days until cleanup |
| `detection_timeline` | `DetectionTimeline` with `bucket=day` | Detections and species per day: today and the seven days before, in the station's time zone |
| `alerts` | `Alert[]` (`GET /alerts`) | The conditions the station itself finds: storage, clock, location, upload, analysis. Optional; added to the contract once the Station API serves `GET /alerts` on `dev` |

The envelope adds three fields of its own: `id` (a UUIDv7, so a repeated delivery has no second effect), `sent_at` (the station's clock) and `dropped_count` (§2.2).

*   **No audio, no clips, no detections, no species, no log lines.** Counts per day are the only trace of what was heard.
*   **The same representations, not a summary of them.** ADR-0032 says a station reports "in the same representations". A field the Station API gains then reaches the fleet without a change to the reporter, the Console draws a reported microphone with the component that draws a local one, and stage 2 adds collections instead of replacing a format.
*   **A part the station could not produce is `null`.** A station whose database is locked still reports that it is alive and which part is missing. The reporter remembers the last `station` document it read, so an identity is always there.
*   **Last contact is not reported; it is measured.** The server notes when a report arrives, by its own clock. The difference to `sent_at` is an independent check of the station's clock: a station that believes itself synchronised and is an hour off shows here and nowhere else.
*   **The upload queue is reported; the archive is not watched.** `status.sync` says whether uploading works and how many recordings wait, and the server keeps both numbers in its history, so a queue that only grows shows. The archive itself is a NAS in the house, out of the server's sight. How long the oldest recording has waited is not in the Station API yet; once `StationStatus.sync` carries it, it arrives here without a change to the reporter.
*   A report is about 5 KB. At one a minute that is some 7 MB a day, uncompressed. Request compression arrives with the metered uplinks of ADR-0038.

### 2.2 Direction, cadence and loss

*   **The station calls; the server never does.** One `POST /api/v1/reports` over HTTPS with the certificate checked against the system's trust store. The answer is `204` and carries nothing the station acts on. Plain HTTP is accepted only for a loopback or private address and only with `SILVASONIC_FLEET_ALLOW_HTTP=true`, which the desk test uses.
*   **Once a minute,** with ±10 % jitter so that a fleet does not answer a server restart in one wave. This is the interval ADR-0038 gives unmetered connections; the interval of a metered one is that ADR's business.
*   **One attempt per interval, no queue.** A report that cannot be delivered is dropped. The next interval sends a newer one and says in `dropped_count` how many were dropped since the last delivery.
    *   A status loses its value as it ages. Replaying three hours of stale minutes tells nobody anything the gap does not.
    *   The gap is the message, and the server sees it without help.
    *   The daily counts repeat for eight days, so an outage of up to a week loses none of them.
    *   Nothing is written to the station's disk: no file can grow, wear the medium or be left half-written. The reporter holds one report in memory.
    *   `dropped_count` separates the two causes of a gap: a station that kept running and could not get through reports a count that fits the gap; one that was off reports a small count and a short uptime.
*   **A refusal slows the reporter down, never stops it.** `429` and `503` are obeyed by their `Retry-After`, which lengthens the wait and never shortens it below the interval: each turn reads the station's own API. After `401` (token unknown or revoked) it tries every 15 minutes. It never exits on its own.

### 2.3 Station token

*   **One token per station:** `sft_` followed by 32 random bytes, sent as `Authorization: Bearer`. The server stores its SHA-256 hash, a recognisable prefix, a name and the times of creation and last use, and shows the secret once.
*   **It is the token of ADR-0034 with another issuer.** `sst_` is issued by a station and lets a client into that station. `sft_` is issued by a fleet server and lets one station report to it. Same construction, so one implementation serves both; another prefix, so neither a person nor a secret scanner confuses them.
*   **It grants one thing:** `POST /reports` for its own station. It reads nothing. The roles of ADR-0034 do not apply to it.
*   **How a station gets it.** The operator creates the token on the server, by command line or in the Console, and puts it into the station's `.env` beside the server's address (`SILVASONIC_FLEET_URL`, `SILVASONIC_FLEET_TOKEN`). It is a credential of the device: it lives on the device, is named after it on the server and is revoked there.
*   **The first report binds it, to a new station only.** A station has had its own UUIDv7 since first boot ([ADR-0033](0033-unified-naming-and-global-identifiers.md)); a token is bound to the station id of the first report it delivers. The same token arriving with another id is refused (`409 station_mismatch`), and so is an unbound token naming a station the server already knows: a token that leaked before its use cannot take over a station that reports with its own. To rotate, the operator creates the second token for the station's id, which binds it at once, and revokes the first.
*   **People** read the Console from the tailnet only (Kyell, 2026-12-06). The listener for reading and administration gets no public address; membership of the tailnet is its only gate, since it has no login of its own. A login at a reverse proxy in front of a public name, the temporary arrangement the station's own Gateway uses today, remains the way for a server that people outside the tailnet must reach. When ADR-0034 is implemented its sessions replace both.
*   **Two listeners, so that a proxy's mistake exposes nothing.** The server answers stations on a public listener that serves `POST /reports`, `GET /info` and `GET /health` and nothing else; every other path is `404` there. Reading the fleet, deleting a station and the station tokens are served on a second listener, bound to loopback unless configured otherwise. With the proxy's login, the proxy forwards to it after the login; with access from the tailnet only, it binds to the machine's tailnet address. A proxy that forwards everything to the public port reaches reports, info and health, and nothing that reads or changes the fleet.
    > **Amended 2026-12-06:** access from the tailnet only takes either of two ways. The second listener binds to the machine's tailnet address, or it stays on loopback and `tailscale serve` passes the tailnet to it over HTTPS. The second is the one [`docs/deployment/fleet_server.md`](../deployment/fleet_server.md) recommends, because the listener then needs no address of its own and the Console gets a certificate.
    > **Amended 2026-12-11:** on the stage-1 VM (`fleet.silvasonic.de`), Caddy proxies only the public listener's station/health paths and carries no `basic_auth` block for the admin listener; the Console and token management stay on loopback behind `tailscale serve` over the tailnet only ([Fleet Server Deployment §2](../deployment/fleet_server.md#2-what-the-server-has-to-provide)).
    > **Amended 2026-12-24 ([ADR-0057](0057-provisioning-new-stations.md)):** a new Raspberry Pi 5 station gets its token at the bench, before its first boot. The tool that writes its medium registers the station on the administration listener, by its identifier and name, and asks for a token of that station; the rule above is unchanged, because the station is then one the server knows. Such a station is `prepared`, then `delivered`, and `reporting` from its first report after that; silence is an alarm only for a `reporting` station. Two devices that report as one station raise `station.duplicate`. No public path is added and no claim code. A token created by hand and put into a file stays the way of a tarball station.

### 2.4 Who reports: a `fleet-agent` service on the station

A new Tier 1 service, optional, started only on a station that has a fleet server (compose profile `fleet`). It is a client of the Station API like any other: it reads `http://api:8000/api/v1` and posts to the fleet server. Specified in [`docs/services/fleet_agent.md`](../services/fleet_agent.md).

*   **It can fail in every way without touching recording.** It has no database access, no recordings mount, no Podman socket and no writable volume. It runs under its own limits (`128m`, `0.1` CPU, `oom_score_adj=300` like every container compose starts, ADR-0020): the kernel takes it before the Recorder.
*   **The component that talks to the internet knows the least.** It holds one secret, the station token, and sees only what the API shows.
*   **It proves the contract.** It is the first client of `/api/v1` that is not a browser, and it survives every change behind that contract.
*   **A station without a fleet runs nothing extra.**
*   When the Station app can write settings, the address and the token move from `.env` into a `fleet` settings section and the service becomes a module the Controller manages (ADR-0013). Until then it is configured by environment, like the API.

### 2.5 What the server stores

| Data | Kept |
| --- | --- |
| The station: id, name, time of the first and the last report | until the station is deleted |
| The last report, whole | until the next one replaces it |
| History: one row of numbers per report (state, microphones recording and expected, disk use, days until cleanup, upload state and queue length, clock state and offset, uptime, dropped count, software version) | 90 days |
| Detections and species per day | until the station is deleted |
| Alerts: raised, resolved | until the station is deleted |
| Station tokens: hash, prefix, name, times | until revoked |

*   **Never stored:** audio, detections, species, and the address a report came from. The reverse proxy's access log is kept for at most seven days.
*   **Deleting a station** removes all of the above and revokes its tokens.
*   **The location is coarse.** The reporter rounds latitude and longitude to two decimals (about 1.1 km by 0.65 km at 54° N) and drops the elevation before it sends. The exact position stays on the station, where the species filter needs it. Stage 1 has no function that needs more than a region, and a finer value can be sent later while a sent one cannot be recalled.
*   **The engine is SQLite in WAL mode,** one file on a volume, with the station's own database code (ADR-0037 leaves the choice to the fleet server). Two stations fill about 40 MB in 90 days (estimate). Stage 2 decides whether collected results need another engine.

### 2.6 Alarms

| Code | Raised when | Resolved by |
| --- | --- | --- |
| `station.silent` | no report has arrived for 15 minutes | the next report |
| `recording.stalled` | a report shows a connected, enrolled, enabled microphone without a segment for 15 minutes (station clock), or the station reports critical `recording.stalled` (including one that never wrote a segment) | neither witness seeing it for the hold time (`ALERT_RESOLVE_HOLD_S`, default 600 s) |

*   **One message when an alarm is raised and one when it is resolved.** The second says how long it lasted and, from `dropped_count` and the uptime, whether the station kept running. A report is judged when it arrives, so the second message follows the station's return within seconds.
*   **The alerts are the record of what was disturbed when.** Every raise is a row of its own and stays after it is resolved, with what ended it and how long it lasted. A station keeps no history of its own alerts.
*   **The server's own outage is not a station's silence.** After a start it waits one full silence period before it judges anyone. An alarm raised before the restart holds through that wait: the restart neither ends it nor tells it a second time.
*   **Station critical alerts are forwarded (decided by Kyell on 2026-12-09).** A report carries the station's alerts (§2.1). For each one whose `severity` is `critical` the server sends one message when it first appears and one when a later report no longer carries it, as for its own alerts. The severity comes from the document; the server keeps no list of codes, so a code added on the station is covered without a change here. Why: a full disk or a spent archive budget costs data, and nobody looks into the Console of a house station every day. Built as Phase 6b of stage 1, after the Fleet-Agent. A condition is recognised across reports by `alert_id` (station, code, subject) of `silvasonic.core.schemas.alerts`; the row the server keeps has its own id, as every occurrence does.
    *   **Intake bounds (decided 2026-12-10):** every station-supplied alert item is checked at report intake: `code` at most 64 characters and matching `[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+`; `params` at most 16 keys, keys at most 64 characters, scalar values only (strings at most 256 characters, finite numbers, booleans or `null`), compact ASCII-escaped JSON serialised at most 2 KiB (`subject.type` at most 64 and `subject.id` at most 128 characters). An item that breaks a bound is dropped while the rest of the report is accepted; drops are counted per station and logged at most once an hour per station (`fleet.station_alerts_dropped`).
    *   **Damping and push budgets (decided 2026-12-10):** a critical condition is told at once, its end is not. Any alert opened from a station's report (`recording.stalled` and forwarded critical station alerts) resolves only after the condition has been absent for `SILVASONIC_FLEET_SERVER_ALERT_RESOLVE_HOLD_S` (default `600` s); if it reappears within the hold, the same alert row continues and no message is sent. Besides the per-station hourly push budget (32 raise messages an hour), a per-station and per-code budget applies (`SILVASONIC_FLEET_SERVER_ALERT_CODE_BUDGET_PER_HOUR`, default `4` raise messages an hour; `station.silent` is never held back). An alert over push budget is still stored and shown (up to the storage safety ceilings of 12 stalls and 128 other station alert rows per station per hour); only its push is held, and it is pushed once when the budget allows if still active (never pushed if it resolves while held). Held warnings (`fleet.stalls_held`, `fleet.station_alert_rows_held`, `fleet.station_alerts_held`) are logged once per held episode, not on every pass.
*   **Everything non-critical is shown, not sent:** an unsynchronised clock, a clock offset, warning-level alerts, a non-critical failed component, an enabled, enrolled microphone that is disconnected (`microphone_not_connected`), a missing microphone (`microphone_missing`), and a missing part make a station `degraded` in the Console; stage 1 sends no push message for them.
    > **Updated 2026-12-17:** a microphone is expected to record only when it is **enabled, enrolled and connected** (the station's rule, shared in core and applied by both the station and the fleet server). An enabled, enrolled microphone that is disconnected is not counted as expected, makes the station `degraded` with reason `microphone_not_connected` on both sides (`components[].message` on the station and `FleetStation.degraded_reasons` on the server), and raises no critical alert; a connected, enrolled, enabled microphone that does not record remains `error` and raises `recording.stalled`.
    > **Amended 2027-01-01:** a station with fewer accounted microphones than expected — read from `/run/silvasonic-hardware/status.json` (`microphones.expected`), or `1` when the expectation is unknown and the station knows no microphone at all, decided by one shared core rule (`judge_missing_microphones`) — reports `status.recording.missing_count`, degrades with reason `microphone_missing` on both the station (`components[].message` on `capture:missing`) and the fleet server (`FleetStation.degraded_reasons`), and raises warning alert `microphone.missing` (suppressed during startup grace). It is `degraded` rather than `error` or a critical alert because nothing that was recording has stopped — a station waiting for its microphone is incomplete rather than losing an active stream — so stage 1 sends no push message for it. Older reports without `missing_count` continue to be judged as before.
*   **One condition, two witnesses for `recording.stalled` (decided 2026-12-10, amending the earlier note on never-recording microphones):** the station's own critical `recording.stalled` alert is forwarded and unified with the fleet's own stall judgement for the same microphone. Whichever witness sees the condition first opens one alert row and sends one raise message; it resolves only when neither witness sees it any more (after the hold time). A microphone that is expected to record and has never written a segment therefore raises an alert as soon as the station reports it failed.
*   **Channel.** Messages leave through one interface whose channels are configured, not coded: Apprise (BSD-2-Clause, pure Python), where a channel is one URL. A message counts as sent when one channel took it. The recommendation is push through ntfy and e-mail as the second channel; both work when the house is offline, which is the commonest cause of silence. The options are in §3.
*   **A server that is down raises no alarm.** Something outside the server's machine has to poll `GET /api/v1/health`. On the stage-1 VM (§2.7, amended 2026-12-11), Home Assistant on the house's `brain` is at hand: the house watches `https://fleet.silvasonic.de/api/v1/health`, and the server watches the house (not yet set up, §4). For a home-machine deployment on `brain`, the watcher stands outside the house.
*   **A server that cannot send keeps judging and says so.** Messages leave in a task beside the passes, so judging never waits on them. The channels are asked at once and each gets 30 seconds; a channel that did not answer rests five minutes while the others carry the messages, and a message no channel took waits for the next round. When a message has waited 15 minutes, `GET /api/v1/health` answers `503` with `messages_undelivered`, so the watcher learns that alarms are raised and nobody hears them. The message leaves once a channel takes it.

### 2.7 Server and Console

*   *Amended 2026-12-25 ([ADR-0058](0058-central-applications.md)):* the server is a central application and its code moves to `central/fleet`.
*   **The server is a service of this repository,** `services/fleet` ([`docs/services/fleet.md`](../services/fleet.md)): FastAPI on the stack of the `api` service, one container.
*   **Where it runs.** When this ADR was proposed on 2026-12-05, two places were weighed: a rented VM and a home machine that runs day and night, such as `brain`; the server had to fit both. On 2026-12-06 `brain` was chosen initially. **Amended 2026-12-11 (AS-IS decision; live VM rollout TO-BE):** stage 1 runs on a small VM under `fleet.silvasonic.de`, not on the home server:
    *   **Public station paths behind Caddy:** Caddy terminates TLS with a Let's Encrypt certificate for `fleet.silvasonic.de` and proxies only the public listener's station/health paths (port 8000); every other path answers `404`.
    *   **Console and token management over the tailnet only:** the admin listener (port 8001) stays on loopback behind `tailscale serve` with no public address and no proxy login (§2.3).
    *   **Image distribution:** the container image is public on GHCR (`ghcr.io/<owner>/silvasonic-fleet:<version>`), built for x86-64 and arm64 by `.github/workflows/fleet-image.yml` by hand for a release (workflow not yet dispatched).
    *   **Accepted stage-1 risk:** the open robustness items listed in [Fleet Server Deployment §2 ("Before the server goes to a public address")](../deployment/fleet_server.md#before-the-server-goes-to-a-public-address) are an **accepted stage-1 risk**, to be closed in Stage 2. The proposed public-exposure gate in [ADR-0050 §2.4](0050-fleet-platform-identity-and-tenancy.md#24-public-exposure-gate) applies to opening the platform to public users in Stage 2 and is set aside for the stage-1 stations-only public listener.
    *   The design keeps fitting both a VM and a home machine:
        *   **One image, two places:** x86-64 or arm64 on a VM or a home machine, built from the same Containerfile for both.
        *   **Nothing assumes a cloud service or a particular machine.** On the stage-1 VM, Caddy terminates TLS for the public station paths only while the admin listener stays on loopback behind `tailscale serve`; on a home machine, stations reach the public listener in the LAN or the tailnet and the admin listener stays on loopback either way. Without the internet the server keeps accepting the reports that reach it and judging, and says when its messages do not leave (§2.6).
        *   **Limits for a machine with other duties:** memory and CPU are capped in the template, at values measured with two reporting stations.
        *   **Moving is copying one directory.** The template keeps the database, the settings and the proxy's certificates beside each other. Station tokens are in the database, so a moved server accepts the stations' reports with the tokens they have; with `fleet.silvasonic.de` moving with the server, stations do not change URL.
        *   **This repository writes into no other.** It delivers the image, the template [`deploy/fleet/`](https://github.com/kyellsen/silvasonic/tree/main/deploy/fleet) and the list of variables, ports and directories in [`docs/deployment/fleet_server.md`](../deployment/fleet_server.md). Putting the server onto the VM (or onto `brain`) belongs to that machine's infrastructure repository.
*   **The Console is the Station app,** not a second application. The SvelteKit code base in `web/` gains two routes, the list of stations and one station, and decides at start from `GET /info` whether it faces a station or a fleet server. The static build is served by the fleet server's image as it is by the station's Gateway. Reported documents have the station's schemas, so cards, state dots, charts and formats are used as they are.
*   A second application becomes right when the Console has its own navigation, accounts and release rhythm. `web/` then turns into a workspace with two applications over shared packages, which moves files and rewrites none.

## 3. Options Considered

**What comparable systems do** (read on 2026-12-05 in their repositories and documentation)

| System | How a station's state reaches a server | Key | Without a connection |
| --- | --- | --- | --- |
| SPARROW | The station posts JSON over HTTPS every minute: load, memory, disk, uptime, solar and battery values. It fetches its settings itself | One access key shared by all stations, plus a device id; the key lies in a file in clear text | A backlog file, replayed before the next report, with no bound |
| SPARROW-Comm, its open receiver | The same reports, into FastAPI and SQLite | A key per device, stored as a hash only; a one-time key enrols a device | — |
| BirdNET-Go | MQTT: `online` when it connects and a last will `offline`; no system values | User and password, or a client certificate | Nothing is published while it reconnects, and nothing is kept |
| TABMON | No status channel: the server derives a device's state from the files that arrive in cloud storage | A service account on the device | Files stay on the device until they are uploaded |
| ecoPi | Not documented. Its dashboard shows, per recorder, voltage, CPU temperature, recordings not yet transferred and the last report | Not documented | Not documented |

*   **The station speaks first in every one of them.** This design takes transport and cadence from SPARROW and the hashed key per device from SPARROW-Comm.
*   **It departs from SPARROW in three places:** it sends the documents of the station's own API where SPARROW sends raw host values, it shares no key between stations, and it keeps no backlog.
*   **None of them documents an alarm.** ecoPi shows the age of the last report and leaves the looking to a person. The alarm of §2.6 is what this stage adds.

**Transport**

*   **A push monitor as the whole solution** (Healthchecks, Uptime Kuma; item 13 of the [prior-art survey](../development/research/prior_art_2026_11.md)): Rejected as the solution. It yields the silence alarm in an afternoon, and no overview, no state of a microphone and no place for stage 2. It stays the fallback should the build slip past 2027-01-01.
*   **MQTT:** Rejected. It needs a broker on the server and a second protocol beside HTTP. Its last will tells a broker that a station is gone; the server's clock tells the same here without a broker.
*   **The server reads a station's state from what arrives in the archive** (TABMON): Not available in this stage. It is a second signal that does not depend on the reporter, and it needs an archive the server can see. This one is a NAS in the house. The station reports its upload queue instead (§2.1).
*   **The server polls the stations over a tailnet:** Rejected. It needs a way in, ties the fleet to one VPN (rejected as the only method in ADR-0034), and Tailscale reaches the station only with v0.12.0.
*   **A metrics stack** (Prometheus remote write, node exporter): Rejected. Its labels and series are a second vocabulary beside the contract, and the Console could not reuse a single view.

**Report format**

*   **A summary schema of its own** with only the fields stage 1 shows: Rejected. It is a second vocabulary to keep in step with the first, every new field needs a change on both sides, and stage 2 would replace it.

**Loss**

*   **Buffer on disk and replay** (SPARROW, without a bound): Rejected. It needs a writable volume, a bound and a cleanup on the device whose first rule is not to risk recording, to deliver data nobody reads.
*   **A bounded ring of the last reports in memory, replayed after the gap:** Deferred. It would deliver the status history of an outage, which no view of this stage shows. Whether the station kept recording is answered without it: by `dropped_count`, the uptime and each microphone's last segment in the first report after the gap, and in full by the station's own record of what it recorded. The contract leaves room for it: a report has an `id` and a `sent_at`, so the server can later file a late report into the history without a new shape.

**Where the reporter lives**

*   **Inside the `api` service:** Rejected. It costs no container, and it turns the most exposed process of the station into one that holds a credential for another system and opens connections outwards.
*   **Inside the Processor, beside the Cloud-Sync-Worker:** Rejected. It would read the database and compute again what the API computes, and it puts more network code into the service whose Janitor the station needs to survive. ADR-0038 separates the control plane from the data plane; the Cloud-Sync-Worker stays the data plane.

**Identity**

*   **One key shared by all stations, plus a device id** (SPARROW): Rejected. A key read from one station speaks for every station, and revoking one station means changing the key on all.
*   **The tailnet's identity of the node:** Rejected. It ties the fleet to one VPN, as polling over a tailnet does.
*   **A claim code:** the station shows a code, the operator enters it in the Console, the station fetches its token; SPARROW-Comm's one-time key is the same idea. Deferred. It is the right flow for strangers, with an endpoint that anyone can call and that must be rate-limited; for two stations of one owner it replaces one line in a file.
*   **A client certificate per station:** Deferred. Stronger than a bearer token, at the price of an authority to run and certificates to renew on unattended devices.

**Alarm channel**

| Channel | For | Against |
| --- | --- | --- |
| ntfy, self-hosted on the VM or `ntfy.sh` | Push within seconds; free software; one HTTP request | An app on the phone; self-hosted it is one more service on the VM, and instant delivery to an iPhone passes a wake-up through `ntfy.sh` |
| E-mail | Every device, no app, a written record | No push, minutes of delay; a mailbox credential on the VM |
| Webhook to Home Assistant on `brain` | Uses what the house has | It sits behind the same connection as the stations and cannot be reached when the house is offline |
| Signal through `signal-cli` | The messenger Kyell uses | A linked device with the whole account on a public server |
| Web Push from the Console | No third party, no app | A service worker, stored subscriptions and a trusted certificate; more than this stage has time for |

## 4. Consequences

*   **Positive:**
    *   A silent station or a silent microphone is noticed within about a quarter of an hour, from anywhere.
    *   Station, fleet server and Console share one vocabulary and one web code base; stage 2 extends both.
    *   The open question of ADR-0034 and ADR-0038, how a station proves its identity to a fleet, is answered with the mechanism ADR-0034 already describes.
    *   A station depends on the server for nothing. With the server gone it loses a watcher and no data.
*   **Negative:**
    *   One more container on a reporting station, about 50 MB of memory (estimate).
    *   The fleet server validates reports with the station's schemas, and a server and its stations run different versions. A field added to `Station`, `StationStatus`, `Microphone`, `Storage`, `DetectionTimeline` or the report itself is therefore optional or has a default, and the server takes the report of the station version before its own (the contract's "Server and stations at different versions"). A test replays a frozen report of every station version, from dev 1a16ccb on, and fails on a required field.
    *   A server has to be run, patched, backed up and watched; on the stage-1 VM (`fleet.silvasonic.de`) the station/health paths are a public endpoint behind Caddy, and the open robustness items in [Fleet Server Deployment §2](../deployment/fleet_server.md#before-the-server-goes-to-a-public-address) are an accepted stage-1 risk until Stage 2.
    *   Because stage 1 runs on a VM outside the house (amended 2026-12-11), a house outage raises `station.silent` for the house's stations directly rather than waiting for an outside watcher to notice `messages_undelivered` on `brain`; on a home-machine deployment (`brain`), alarms wait while the house is offline.
    *   Until ADR-0034 / Stage 2 ([ADR-0050](0050-fleet-platform-identity-and-tenancy.md)) is implemented the Console has no login and no roles: whoever is in the tailnet reads and administers the fleet.
    *   The status history of an outage is lost by design.
    *   With the server outside the house, every station of a house that loses its connection raises an alarm at once.
    *   `compose.yml` passes the whole `.env` to every other service, so the station token is readable by the station's other containers until services get secrets of their own (v0.13.0). The fleet-agent itself gets only its own variables.
    *   When the Station API authenticates (ADR-0034), the fleet-agent needs a `viewer` token that no person had to create. ADR-0034 says only a signed-in person creates one; it needs a provision for the station's own services.
*   **Not in this stage:** results, clips or audio on the server; a map; sites and deployments as records of their own; changing a station from the Console; accounts and roles; a station name under the product's domain ([ADR-0035](0035-https-and-certificates.md)); repeated reminders and acknowledging an alert.

### Decided (2026-12-06, 2026-12-09, 2026-12-10, 2026-12-11, 2026-12-17 & 2027-01-01)

| Question | Decision | Date |
| --- | --- | --- |
| This ADR | Accepted | 2026-12-06 |
| Access to the Console in stage 1 | The second listener from the tailnet only, with no public address; the public listener is the server's one path for stations | 2026-12-06 |
| Where the server runs in stage 1 *(superseded 2026-12-11)* | Initially on `brain` as a Podman Quadlet | 2026-12-06 |
| A station's own critical alerts are sent (§2.6) | Yes, built as Phase 6b of the milestone | 2026-12-09 |
| Alarm channel | `ntfy` for push, e-mail as the second channel | 2026-12-09 |
| Station `recording.stalled` & never-recording microphone (§2.6) | Forwarded and unified with fleet judgement as one condition (two witnesses); a never-recording expected microphone raises an alert when reported failed | 2026-12-10 |
| Alert resolve damping, push budgets & intake bounds (§2.6) | Report-backed alerts resolve after `ALERT_RESOLVE_HOLD_S` (default 600 s); per-code push budget `ALERT_CODE_BUDGET_PER_HOUR` (default 4/h) beside 32/h per station (push held only, rows stored up to 12 stalls / 128 other station alerts per hour); station alert fields bounded at intake | 2026-12-10 |
| Resolved alerts retention (§2.5) | Kept without limit; `HISTORY_DAYS` governs `report_samples` only | 2026-12-10 |
| Stage-1 VM, public GHCR image & accepted risk *(amends 2026-12-06; [§2.7](#27-server-and-console))* | Small VM under `fleet.silvasonic.de`, stations-only Caddy, tailnet-only Console, public GHCR release image via `fleet-image.yml` by hand; open items in [Fleet Server Deployment §2](../deployment/fleet_server.md#before-the-server-goes-to-a-public-address) accepted until Stage 2 (setting aside proposed [ADR-0050 §2.4](0050-fleet-platform-identity-and-tenancy.md#24-public-exposure-gate) for stage 1) | 2026-12-11 |
| Disconnected enrolled microphone (§2.6) | Expected to record means enabled, enrolled **and connected** on both station and server (shared core function); enabled, enrolled and disconnected degrades the station (`microphone_not_connected`) without a critical alert, while a connected one that does not record stays `error` | 2026-12-17 |
| Missing microphone (§2.6) | Shared core rule `judge_missing_microphones` reports `recording.missing_count`; degrades station (`microphone_missing`) on both station and fleet server and raises warning alert `microphone.missing` without a critical alert or push because nothing that was recording has stopped | 2027-01-01 |

### Open: owner decides

Until decided, the silence period, the location, the report interval, the history and the service's name run on their recommendations, as built; no outside watcher stands yet.

| Question | Recommended | Alternatives |
| --- | --- | --- |
| The outside watcher of the stage-1 VM (§2.6) | Home Assistant on `brain` (or another outside monitor) polling `https://fleet.silvasonic.de/api/v1/health` | — |
| Silence period | 15 minutes, for the station and for a microphone | 5 minutes (more false alarms from router restarts), 60 minutes |
| Location on the server | two decimals | none; one decimal (about 11 km); exact |
| Report interval | 60 s | 5 minutes: a twelfth of the traffic, and "last contact" goes stale |
| History | 90 days of rows, daily counts and alerts without limit | 30 days; thinning to hourly rows and keeping a year |
| Name of the station's service | `fleet-agent` | `reporter` (says the one direction, misfits stage 2 and later) |

### These documents change

*   `VISION.md`: Deployment & Fleet Management, and the service tables (`fleet-agent`; the fleet server beside them).
*   `docs/glossary.md`: Fleet server, Console, fleet-agent, station report, station token.
*   ADR-0034 (the sentence deferring a station's identity, and the token for the station's own services) and ADR-0038 (its first open point).
*   `docs/arch/port_allocation.md`, `compose.yml` and `.env.example` (the `fleet` profile and its variables).
*   `ROADMAP.md`: the version this stage gets; the plan is [Milestone: Fleet Stage 1](../development/milestones/milestone_fleet_stage_1.md).
