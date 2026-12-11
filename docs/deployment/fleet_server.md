# Fleet Server Deployment

> **Status:** **AS-IS (built & decided):** Fleet stage 1 is decided for a small VM under `fleet.silvasonic.de` ([ADR-0047 §2.7](../adr/0047-fleet-stage-1-status-reports.md#27-server-and-console)). The server package ([`services/fleet`](https://github.com/kyellsen/silvasonic/blob/main/services/fleet/README.md)), the Fleet-Agent and compose profile `fleet` ([`services/fleet-agent`](https://github.com/kyellsen/silvasonic/blob/main/services/fleet-agent/README.md)), the image (carrying the static Console build with station list, detail view and per-station token management) and `deploy/fleet/` exist and were tried in a clone on the workstation (x86-64 and arm64 under emulation, two reporting stations, move between the two). **TO-BE (not yet tried live):** `.github/workflows/fleet-image.yml` has not run yet (no image published to GHCR yet); the template has not yet run on a VM or on `brain`; the `tailscale serve` recipe has not yet been tried on a tailnet; and the live VM rollout (provisioned in the VM's own infrastructure repository) and stage-1 desk/acceptance check (§4) are open.

The [fleet server](../services/fleet.md) runs on a machine of its own, not on a station: in stage 1 on a small cloud VM under `fleet.silvasonic.de`, and the same template also fits a home machine that runs day and night such as `brain` ([ADR-0047 §2.7](../adr/0047-fleet-stage-1-status-reports.md#27-server-and-console)). This repository delivers the image, a template to run it and the list below. The VM, its Caddy and Tailscale setup, its certificate and its secrets belong to the VM's own infrastructure repository, which fetches the image and the template from here; this repository writes into none of them.

## 1. What this repository delivers

*   **The image** `ghcr.io/<owner>/silvasonic-fleet:<version>` (x86-64 and arm64), built from `services/fleet/Containerfile` (Fleet API and the static build of `web/`): by the 2026-12-11 decision ([ADR-0047 §2.7](../adr/0047-fleet-stage-1-status-reports.md#27-server-and-console)), published as a public GHCR package by running `.github/workflows/fleet-image.yml` by hand for a release tag (`v<version>`), which builds on native x86-64 and arm64 runners, smoke-tests `/api/v1/health`, and pushes a multi-arch manifest list. **TO-BE:** the workflow has never run yet (its header still marks it manual/draft); until a release tag is published, local trials build `localhost/silvasonic_fleet:latest` from a tagged checkout (`podman build -f services/fleet/Containerfile`). Pin a release tag in deployment rather than `:latest`.
*   **The template** [`deploy/fleet/`](https://github.com/kyellsen/silvasonic/tree/main/deploy/fleet): `compose.yml` with the server and, under the profile `proxy`, a stock Caddy; the stations-only `Caddyfile`; `.env.example`; and `silvasonic-fleet.container`, the same server as a reference Quadlet unit for a machine that runs its containers that way. Every container uses the host's network, so the listener for reading and administration stays on the machine's loopback.
*   **A command to create station tokens** inside the container: `podman exec silvasonic-fleet python -m silvasonic.fleet token create --name <station>`.

### What a machine's infrastructure repository takes from here

| Kind | What | Notes |
| --- | --- | --- |
| Directory | One directory with `compose.yml`, `.env`, `data/` and, with the proxy, `Caddyfile` and `caddy/` | Everything the server keeps. Copied while stopped, it moves the server ([README, Moving](https://github.com/kyellsen/silvasonic/blob/main/services/fleet/README.md#moving-to-another-machine)) |
| Image | `ghcr.io/<owner>/silvasonic-fleet:<version>` | Public multi-arch release image once `.github/workflows/fleet-image.yml` has run for a tag (pin the release tag, never `:latest`), or `localhost/silvasonic_fleet:latest` built locally |
| Port 8000 | Public listener: reports, info, health | Stage-1 VM (`fleet.silvasonic.de`): `127.0.0.1`, Caddy in front. Home machine: `0.0.0.0`, reached in the LAN or the tailnet; a firewall keeps it from the internet. Without a proxy only where every device that reaches it is the operator's ([Before a public address](#before-the-server-goes-to-a-public-address)) |
| Port 8001 | Reading and administration | `127.0.0.1`, reached over the tailnet only through `tailscale serve` ([below](#stage-1-layout-public-station-paths-and-tailnet-only-console)); never exposed through Caddy or on a public address |
| Ports 80, 443 | Caddy (native unit or profile `proxy`) | Stage-1 VM (`fleet.silvasonic.de`), stations-only TLS proxy ([below](#stage-1-layout-public-station-paths-and-tailnet-only-console)). Rootless Podman needs `net.ipv4.ip_unprivileged_port_start=80` |
| Variables | `SILVASONIC_FLEET_SERVER_*` in `.env` | The table in the [service README §5](https://github.com/kyellsen/silvasonic/blob/main/services/fleet/README.md#5-configuration--environment), including damping settings `ALERT_RESOLVE_HOLD_S` (default `600`) and `ALERT_CODE_BUDGET_PER_HOUR` (default `4`). `NOTIFY_URLS` holds secrets and comes from where the machine keeps its secrets |
| Limits | Server `256m`, `0.5` CPU; Caddy `128m`, `0.5` CPU | Set in the template; measured in the service README §4 |
| Start at boot | `podman-compose up -d` from the directory, or the reference Quadlet unit `silvasonic-fleet.container`, filled in by the machine's provisioning: image, environment file (mode `0600`), data directory | Whichever the machine already uses for its containers. The unit was tried by starting the image with the arguments Quadlet generates from it: healthy within seconds, the limits applied, stopped cleanly |

## 2. What the server has to provide

The server listens twice ([ADR-0047 §2.3](../adr/0047-fleet-stage-1-status-reports.md#23-station-token)):

| Listener | Serves | Binds by default | Variables |
| --- | --- | --- | --- |
| Public | `POST /api/v1/reports`, `GET /api/v1/info`, `GET /api/v1/health`; every other path is `404` | every address, port 8000 | `SILVASONIC_FLEET_SERVER_HOST`, `_PORT` |
| Reading and administration | The whole Fleet API and the Console: the station list, deleting a station, station tokens | loopback, port 8001 | `SILVASONIC_FLEET_SERVER_ADMIN_HOST`, `_ADMIN_PORT` |

The second listener asks nobody for a password and gets **no public address**. It stays on loopback (`127.0.0.1:8001`) behind `tailscale serve`, or on a private tailnet address the operator alone reaches; never behind the public Caddy site block. The server logs a warning when it is bound to every address. It answers only the host names in `SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES`, loopback by default: enter the machine's tailnet name people use (never the public DNS name from the `Caddyfile`), or a page that reaches the listener under its own name by DNS rebinding could use it. The proxy (`tailscale serve`) must pass the client's `Host` on unchanged; one that writes its upstream's address there makes every request look like loopback. The server checks the entries at start and refuses to start on an empty one, `*`, a URL, a port or a path; an IPv6 address counts with and without brackets. A request there that changes something must carry `X-Silvasonic-Csrf: 1`, as the Console sends it, and must not come from another origin by `Sec-Fetch-Site` or `Origin`, or it is refused with `403`; a script that deletes a station or creates a token over HTTP sends the header too. The token command inside the container needs none of this.

| Need | Why | On a VM (stage 1, `fleet.silvasonic.de`) | On a home machine (`brain`) |
| --- | --- | --- | --- |
| A machine that runs day and night | Stations report every minute | Small VM (2 vCPU, 2 GB memory, 20 GB disk); Podman (Quadlet or compose) | Whatever it has; the server takes at most `256m` and half a CPU |
| A way in for stations | Stations call it from behind their routers | Inbound 443 and 80, nothing else; `fleet.silvasonic.de` (A and AAAA records) behind stations-only Caddy ([below](#stage-1-layout-public-station-paths-and-tailnet-only-console)) | The LAN, and the tailnet once stations have Tailscale (v0.12.0); nothing from the internet |
| Encryption on the way | The token travels with every report | HTTPS: Caddy obtains and renews a certificate from Let's Encrypt | In the LAN plain HTTP with `SILVASONIC_FLEET_ALLOW_HTTP=true` on the station; over the tailnet WireGuard, or HTTPS through `tailscale serve` |
| Access for people (Console & tokens) | The server authenticates stations, not people, until [ADR-0034](../adr/0034-authentication-and-authorization.md) / Stage 2 ([ADR-0050](../adr/0050-fleet-platform-identity-and-tenancy.md)) | Tailnet only: the second listener stays on `127.0.0.1:8001` behind `tailscale serve` ([below](#stage-1-layout-public-station-paths-and-tailnet-only-console)); no public address and no proxy login | The same: the second listener stays on loopback behind `tailscale serve` |
| A backup | The database is one SQLite file | A daily copy taken while the server runs, kept off the machine. The database is in WAL mode, so `sqlite3 fleet.db "VACUUM INTO '<copy>'"` or SQLite's backup command gives a consistent copy without stopping the server. Before applying a schema migration to an existing database, the server also writes a dated `VACUUM INTO` backup beside it (`fleet.db.pre-migration-<YYYYMMDDTHHMMSSZ>`, one file per migration, never overwritten; the fleet server keeps all backups) | The same |
| A synchronised clock | The server's clock dates every contact and measures each station's clock | NTP | NTP; the server keeps judging without the internet, so the clock must hold through an outage |
| A message channel | Alarms have to leave the server | ntfy, e-mail or both, as Apprise URLs in `SILVASONIC_FLEET_SERVER_NOTIFY_URLS`, from where the machine keeps its secrets | The same. When the house is offline, messages wait; `GET /api/v1/health` then answers `503` (`messages_undelivered`) |
| A watcher outside the machine | A server that is down raises no alarm | Home Assistant on `brain`, or any monitor, polls `https://fleet.silvasonic.de/api/v1/health` every few minutes | A monitor outside the house; Home Assistant on the same machine sees `messages_undelivered`, not a dead machine |
| Short proxy logs | The server stores no sender address; the proxy's log would | Access log kept seven days at most | No proxy |

### Stage-1 layout: public station paths and tailnet-only Console

**AS-IS decision (2026-12-11, [ADR-0047 §2.7](../adr/0047-fleet-stage-1-status-reports.md#27-server-and-console)); TO-BE on the live VM (not yet tried on a VM or a tailnet).** Configured by the VM's own infrastructure repository:

*   **Public listener (`127.0.0.1:8000`) behind Caddy:** Caddy terminates TLS with a Let's Encrypt certificate for `fleet.silvasonic.de` (ports 80 and 443 only in the VM firewall), enforces the header/body timeouts and `256 KiB` body limit of `deploy/fleet/Caddyfile`, proxies `/api/v1/reports`, `/api/v1/info` and `/api/v1/health` to `127.0.0.1:8000`, and answers `404` to every other path.
*   **Admin listener (`127.0.0.1:8001`) over the tailnet only:** The Console and token management stay off Caddy and carry no `basic_auth`. Tailscale's own proxy serves `127.0.0.1:8001` to the tailnet with a certificate (the same recipe also fits a home machine):

1.  On the VM, once (provisioned by the VM's repository): `tailscale serve --bg --https=8443 http://127.0.0.1:8001`. Because Caddy binds `*:443` (and `*:80`) for `fleet.silvasonic.de`, serving the Console on a separate tailnet HTTPS port (`8443`, or alternatively restricting the VM's Caddyfile with `bind` to the VM's public addresses) prevents an `EADDRINUSE` conflict between `tailscaled` and Caddy on reboot. This needs HTTPS certificates switched on in the tailnet's settings; the machine's name then appears in the public Certificate Transparency logs.
2.  In the server's environment (mode `0600`): `SILVASONIC_FLEET_SERVER_HOST=127.0.0.1`, `SILVASONIC_FLEET_SERVER_ADMIN_HOSTNAMES=<machine>.<tailnet>.ts.net,localhost,127.0.0.1` (without port: `HostMiddleware` strips the port from `Host`), and `SILVASONIC_FLEET_SERVER_PUBLIC_URL=https://<machine>.<tailnet>.ts.net:8443` (the link in every alarm message). `SILVASONIC_FLEET_SERVER_ADMIN_HOST` stays unset (`127.0.0.1`).
3.  The firewall opens inbound 80 and 443 only; nothing is opened on the public interface for port 8000, 8001 or 8443 (port 8443 listens on the tailnet interface only).
4.  Check from another device in the tailnet (and again after a VM reboot, verifying listeners with `ss -ltnp`): the Console opens under `https://<machine>.<tailnet>.ts.net:8443` and lists the stations, while `https://fleet.silvasonic.de/stations` answers `404` and `https://fleet.silvasonic.de/api/v1/health` answers `200`. A refused host name in the server's log means the name in step 2 differs from the one the browser used.

Why this way: the admin listener keeps the server's safest default, nobody outside the tailnet can reach the Console or token management, and no second password lives in Caddy. The alternative, `SILVASONIC_FLEET_SERVER_ADMIN_HOST` set to the machine's tailnet address, serves plain HTTP, fails to bind when the server starts before Tailscale, and needs a firewall that admits the port from the tailnet interface alone.

On a home machine (`brain`) where no Caddy binds port 443, `tailscale serve --bg --https=443 http://127.0.0.1:8001` works on port 443 directly while stations reach port 8000 in the LAN (or over the tailnet once stations have Tailscale, v0.12.0).

### Before the server goes to a public address

**AS-IS, a rule.** Port 8000 sits behind a proxy with header and body timeouts, such as the Caddy of `deploy/fleet`, wherever a client the operator does not control can reach it, a home machine's guest network included. The server bounds the size of the headers per connection, but neither their time nor the number of connections: without a proxy, clients that never finish their headers hold the public listener's 64 connections and, by their number, exhaust the server's memory, without a token. A review measured 19.2 kB per such connection; about 11 000 fill the container's 256 MiB, and one host opens them in seconds. Behind the proxy, a sustained flood of requests is still not withstood: neither Caddy nor the server limits connections or requests per source.

**TO-BE (accepted stage-1 risk on 2026-12-11; closed in Stage 2).** Under the stage-1 VM layout (`fleet.silvasonic.de`), only the station/health paths on port 8000 are public behind Caddy (with token-first checks, size limits, rate limits and header/body timeouts); the Console and token management stay tailnet-only. The seven robustness items below remain open and are an **accepted stage-1 risk** ([ADR-0047 §4](../adr/0047-fleet-stage-1-status-reports.md#4-consequences)), to be closed in Stage 2 ([ADR-0050](../adr/0050-fleet-platform-identity-and-tenancy.md)); the first two come from the second review of 2026-12-06, which read the limits below:

*   **Update the server before its stations.** A server refuses the report of a newer station whose `status` holds a value it does not know yet, and that station falls silent. ADR-0047 §4 does not say so yet.
*   **Resolved alerts are kept for good.** Names are kept short and station-supplied alert items are bounded at intake (`code` at most 64 characters matching `[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+`, `params` at most 16 keys, keys at most 64 characters, scalar values only with strings at most 256 characters, compact ASCII-escaped JSON at most 2 KiB; offending items are dropped and counted per station), so each alert row is small. Deleting resolved alerts after a long horizon is open.
*   Public `GET /health` already collapses `watch_stalled` and `messages_undelivered` to `503` (`service_unavailable`) and public `GET /info` withholds `software_version` (`""`, `writes_enabled: false`), but database errors still answer `503` (`database_unavailable`) on the public listener rather than a generic `service_unavailable`.
*   A wall clock stepped back hides a real silence for as long as the step: the stored time of the last report lies ahead of the clock.
*   A channel that rests or refuses beside one that works shows in the log only; health stays `200`.
*   The server warns about a trusted proxy list of exactly `*` only; `0.0.0.0/0` and `::/0` trust everyone as well, without a warning.
*   A message sent and then not marked, because the database was locked, is sent once more in the next round.

Smaller, known and open: Uvicorn's `503` at the connection limit is plain text without `Retry-After`, not a problem document; a day whose midnight falls into a daylight-saving change, in the few zones that change at 00:00, and every day of a zone the server's tz database does not know but UTC, are left out of the daily counts; a message every channel refuses is asked again in every round; a client that disconnects during its body, or a report that waits too long for the write lock, gets `500`; whether Caddy's timeouts hold for HTTP/3 is not verified.

**AS-IS.** The four faults the review of 2026-12-06 found, reached with a station token or without one (a station token lives on a device in the field):

| Fault | What it allowed | How the server holds now |
| --- | --- | --- |
| The body of a report was read before its token was looked up, without a time limit, and neither Uvicorn nor Caddy limited connections or bodies | A client without a token opened about a thousand slow uploads and the container ran out of memory; every restart started the listening anew, so no station was ever reported silent | Behind the proxy of `deploy/fleet` only: the token is looked up before the body; the body has 15 seconds (`408`); the public listener serves 64 connections at once (`503` beyond); the Caddyfile bounds the headers, limits a station's body to 256 KiB and gives 10 seconds for headers and 15 for a body. One token holding every connection is closed in the next table |
| A time near year 1 with an offset was accepted and then broke the judging | One token stopped the judging of every station | Times outside 1970 to 2200 and documents nested deeper than 64 levels are refused (`422`), and each station is judged on its own |
| `detection_timeline` had no limit on its days | One token filled the disk with daily counts, about 30 million rows a day | Only days that start at midnight in the timeline's zone, from nine days before the server's clock to one after, at most ten, each once |
| No limit on microphones, names or new alerts, and a message every channel refused held up the ones after it | One token flooded the channels or blocked every message | The first 32 microphones that should record are judged, and a report with more is taken; names are kept and shown on one line, without control or format characters, at most 80 characters; stored rows are capped at 12 stalls and 128 other station alerts per station an hour (excess rows held with once-per-episode warnings); report-backed alerts wait `ALERT_RESOLVE_HOLD_S` (default 600 s) before resolving and obey per-code (`ALERT_CODE_BUDGET_PER_HOUR`, default 4/h) and per-station (32/h) raise push budgets (alerts over push budget up to the row cap stay stored with `push_held` set, and held warnings log once per episode); station alert items are bounded at intake and drops counted per station; the round goes on after a refusal and stops only when every channel rests |

**AS-IS.** The faults the second review of 2026-12-06 found in those fixes, and one found while fixing them:

| Fault | What it allowed | How the server holds now |
| --- | --- | --- |
| One token could hold all 64 connections of the public listener: the body was read before any check of the token's rate, and a slow upload took 15 seconds | Every other station got `503`, and after 15 minutes the whole fleet was reported silent | A token whose report is being read, or whose last body began less than ten seconds ago, taken or refused, is refused with `429` and `Retry-After` before its body; every refusal of a report closes the connection |
| The public listener parsed with httptools, which bounds neither the request line nor the headers | Without the proxy, one client without a token filled the server's memory with a single endless header | The public listener parses with h11 and takes 16 KiB of request line and headers per connection; more get `400` and a closed connection. Many connections still exhaust the memory without the proxy (rule above) |
| Depth was checked on the validated report only, and validation drops fields the models do not know | A document nested deeper than 1000 levels in such a field reached SQLite and was a `500` | The depth is counted on the bytes, before anything parses them, in linear time |
| Validation listed every error of every invalid item, and a refused report did not count against the ten seconds (found in the fix of B1) | A quarter MiB of empty objects as `microphones` made 1.2 million errors and held the event loop for 5.7 seconds, again and again | A list of models stops at its first invalid item; a refused body counts like a taken one. The worst body measured costs about 50 ms, once in ten seconds per token |

The six faults the review of 2026-12-05 found first. Each fix of these tables is covered by a test, except the Caddyfile's limits, which were tried by hand (`caddy validate` and `caddy adapt`); the healthcheck's test runs its shell command, and the container was also tried by hand:

| Fault | What it allowed | How the server holds now |
| --- | --- | --- |
| `started_at` and the rate limit went by the wall clock | A clock that jumps forward after boot (a Raspberry Pi without a real-time clock) raised a `station.silent` for every station at once; one that jumps back refused every report with `429` for as long as the jump | The time listened is counted on the monotonic clock and starts again when the wall clock is stepped; the rate limit ignores a negative age |
| A token not yet bound bound to whatever station id its first report named | A token that leaked before its use overwrote another station's report and kept it from ever falling silent | An unbound token only brings a station the server does not know (`409 station_mismatch` otherwise); a second token for a known station is created with its id (`--station`) |
| `NaN`, `Infinity` and integers past 64 bits passed validation | One station's report answered `500` every minute, and the station showed as silent | The JSON parser refuses non-finite numbers and integers outside 64 bits with `422` |
| Uvicorn trusted `X-Forwarded-For` from everyone | Any client wrote the address it liked into the access log | Forwarded headers count only from `SILVASONIC_FLEET_SERVER_FORWARDED_ALLOW_IPS`, by default the proxy on `127.0.0.1` |
| The template's healthcheck asked `127.0.0.1` | A public listener bound to one address showed the container as unhealthy for good | The healthcheck asks the address and port the public listener binds to |
| Messages left one after the other, each channel allowed 30 seconds | A hanging channel beside a working one stalled the watch: 15 waiting alerts kept it from judging for about seven minutes | Sending runs in a task beside the passes, the channels are asked at once, and a channel that did not answer rests five minutes |

## 3. What each station needs

**AS-IS:**

*   Outbound HTTPS to `https://fleet.silvasonic.de` (or, for a server in the house's LAN, HTTP to its address with `SILVASONIC_FLEET_ALLOW_HTTP=true`). No port forwarding and no VPN.
*   One station token, created on the server, and the server's address, placed by hand in the station's `.env` (`SILVASONIC_FLEET_TOKEN`, `SILVASONIC_FLEET_URL`).
*   The compose profile `fleet`, which starts the [Fleet-Agent](../services/fleet_agent.md).

### Operator steps on the station (AS-IS)

1.  **Check reachability and version order first.** Update the fleet server before its stations. From the station, confirm the public endpoint answers HTTP `200` (`{"status":"ok"}`):
    ```bash
    curl -fsS https://fleet.silvasonic.de/api/v1/health
    ```
    Because public `GET /api/v1/info` withholds `software_version` on purpose, confirm the server's version is at least as new as the station's from the deployed image tag on the VM or over the tailnet (`curl -fsS https://<machine>.<tailnet>.ts.net:8443/api/v1/info`).
2.  **Create a station token on the VM.** Run `podman exec silvasonic-fleet python -m silvasonic.fleet token create --name <station>` on the server (or create a token for an existing station in the Console over the tailnet). Copy the printed secret (`sft_EXAMPLE`) once; do not paste it into logs or chat.
3.  **Write URL and token into `~/silvasonic/.env` on the station by hand.** This assumes the station has already been provisioned once by `deploy/prototype/station.yml` (which creates `~/silvasonic/.env` with mode `0600`); for a brand-new station, run the playbook once first, then add these lines. Connect to the station over SSH, edit `~/silvasonic/.env` directly (owned by the station user, file mode `0600` — run `chmod 600 ~/silvasonic/.env` to be sure), and add:
    ```dotenv
    SILVASONIC_FLEET_URL=https://fleet.silvasonic.de
    SILVASONIC_FLEET_TOKEN=sft_EXAMPLE
    ```
    Never pass `SILVASONIC_FLEET_URL` or `SILVASONIC_FLEET_TOKEN` through `deploy/prototype/station.yml` (`silvasonic_env` rejects both), Ansible inventory or `-e` variables, or shell logs. Today `fleet-agent` reads the fleet server token (`sft_…`) from the environment only (`compose.yml` passes `SILVASONIC_FLEET_TOKEN` from `.env`; `SILVASONIC_FLEET_STATION_TOKEN_PATH` in [`services/fleet-agent`](https://github.com/kyellsen/silvasonic/blob/main/services/fleet-agent/README.md) is a separate optional setting for the local Station API `sst_…` token of [ADR-0034 §5.2](../adr/0034-authentication-and-authorization.md)). `deploy/prototype/station.yml` creates `~/silvasonic/.env` with `force: false` and mode `0600` and touches only its own keys, so these lines stay across runs. **Complete steps 3 and 4 in one sitting, with no reboot and no `just start` in between:** once `SILVASONIC_FLEET_URL` is in `.env`, `scripts/compose.py` enables `--profile fleet`, so an intervening `just start` before the image arrives makes `podman-compose up` try to build `fleet-agent` on the station before starting any container (failing offline).
4.  **Ship the `fleet-agent` image and start or recreate the container.**
    *   To ship the `fleet-agent` image and start the profile without upgrading the station, pass the commit currently checked out on the station (`git -C ~/silvasonic rev-parse HEAD`) as `-e silvasonic_ref=<commit>` to `deploy/prototype/station.yml` (omitting `silvasonic_ref` defaults to the control checkout's `HEAD`, which may roll out a newer ref and stop the stack). The playbook checks `~/silvasonic/.env` on the target (with `no_log: true`), includes `fleet-agent` whenever `SILVASONIC_FLEET_URL` is non-empty, tags `:latest`, and runs `just start` (`scripts/compose.py` enables `--profile fleet`, leaving running Recorders untouched when the commit and Recorder image are unchanged).
    *   When the `fleet-agent` image is already on the station and only `.env` changed (for example after rotating `SILVASONIC_FLEET_TOKEN`), **recreate** the container — do **not** run `podman restart silvasonic-fleet-agent` (Podman fixes `environment:` values at container creation, so a restarted container keeps sending the old token):
        ```bash
        cd ~/silvasonic && python3 -c "import sys; sys.path.insert(0, './scripts'); from compose import compose; compose('up', '-d', '--no-deps', '--force-recreate', '--no-build', 'fleet-agent')"
        ```
        This recreates only `silvasonic-fleet-agent` with `--profile fleet` and Tier 1 `oom_score_adj=300` without touching other services or running Recorders (`cd ~/silvasonic && just start` starts it when stopped and recreates changed services where `podman-compose` compares config hashes). Never print `SILVASONIC_FLEET_TOKEN` when checking the container. Check recording continuity throughout (AGENTS.md §1).
5.  **Check the first report (within 1–2 minutes).**
    *   On the station: `podman ps --filter name=silvasonic-fleet-agent` shows the container running and healthy, and
        ```bash
        podman exec silvasonic-fleet-agent curl -fsS http://127.0.0.1:9300/healthy
        ```
        returns HTTP `200` with `"status": "ok"` and `components.fleet` reporting `"healthy": true` and `"details": "delivered"` (verify with `podman logs silvasonic-fleet-agent` that neither `fleet_agent.not_configured` nor `fleet_agent.not_delivered` is logged).
    *   On the server and Console: the server access log shows `POST /api/v1/reports` answering `204`, and the Console (opened over the tailnet) lists the station under `/stations` with recent contact and its microphones.

## 4. Checking the stage without a server

**Without hardware.** A system test starts the fleet server from its image with a silence period of seconds and plays two stations of the same name, posting their reports as the Fleet-Agent does: both stations appear apart, one stops and is reported silent while the other is not, it resumes and its alert resolves (`tests/system/test_fleet_two_stations.py`). The Fleet-Agent itself reports once a minute at most; a second system test runs it in front of the real Station API (`tests/system/test_fleet_reporting.py`).

**On a desk, with two stations and a workstation in one network.** The workstation runs the fleet server from `deploy/fleet/` without the proxy, its public listener bound to the workstation's address in the network and the second listener left on loopback, where the workstation's browser reads it. Each station gets `SILVASONIC_FLEET_URL=http://<workstation>:<public port>` and `SILVASONIC_FLEET_ALLOW_HTTP=true`. The silence and stall periods are set to 120 seconds and the message channel is left empty, so messages appear in the server's log.

| Step | Expected |
| --- | --- |
| Start both stations | Both appear in the Console within two minutes, state `ok`, both microphones recording |
| Pull one station's network cable | `station.silent` after two minutes; the other station stays `ok` |
| Plug it back in | The alert resolves; the message says how long it lasted and that the station kept running (`dropped_count` fits the gap) |
| Unplug one microphone | `recording.stalled` for that microphone as soon as the station reports failure (or after two minutes by segment age); resolved after it is plugged back in, records again and stays clear for `ALERT_RESOLVE_HOLD_S` (default 10 minutes unless lowered in `.env`) |
| Power one station off and on | Silent, then back with a short uptime and a small `dropped_count` |
| Stop the fleet server for five minutes, start it | No station is reported silent; the stations' next reports carry a `dropped_count` of about five |
| Set one station's clock an hour off | The station turns `degraded`; the Console shows the offset |
| Revoke one station's token | Its reports are refused; it turns silent; recording on it continues |

Recording is checked throughout: neither station loses a segment in any step.

The same steps, with the real periods and over HTTPS, accept the server once it exists.
