# Fleet Server Deployment

> **Status:** TO-BE — the requirements of fleet stage 1 ([ADR-0047](../adr/0047-fleet-stage-1-status-reports.md), *Proposed*). **AS-IS:** the server exists as a Python package with the token command of §1 and the two listeners of §2 ([`services/fleet`](https://github.com/kyellsen/silvasonic/blob/main/services/fleet/README.md)). The Fleet-Agent and the compose profile `fleet` exist ([`services/fleet-agent`](https://github.com/kyellsen/silvasonic/blob/main/services/fleet-agent/README.md)). The fleet server's image, `deploy/fleet/` and the Console are not built, so nothing in §3 and §4 can be run yet.

The [fleet server](../services/fleet.md) runs on a machine with a public address, not on a station. This repository delivers the image and an example of how to run it. The machine, its name and its certificate belong to whoever operates it and are set up from the operator's own infrastructure, which fetches the image and the example from here.

## 1. What this repository delivers

*   **The image** `silvasonic-fleet`, built from `services/fleet/Containerfile`: the Fleet API and the static Console in one container.
*   **An example to run it,** `deploy/fleet/`: a compose file with the server and a stock Caddy in front of it, the Caddyfile, and an `.env.example`. Caddy shares the server's network namespace, so the server's loopback listener is reachable for Caddy and for nothing else.
*   **A command to create station tokens** inside the container: `python -m silvasonic.fleet token create --name <station>`.

Until CI publishes images (v0.14.0), the image is built on the machine from a tagged checkout of this repository.

## 2. What the server has to provide

The server listens twice ([ADR-0047 §2.3](../adr/0047-fleet-stage-1-status-reports.md#23-station-token)):

| Listener | Serves | Binds by default | Variables |
| --- | --- | --- | --- |
| Public | `POST /api/v1/reports`, `GET /api/v1/info`, `GET /api/v1/health`; every other path is `404` | every address, port 8000 | `SILVASONIC_FLEET_SERVER_HOST`, `_PORT` |
| Reading and administration | The whole Fleet API and the Console: the station list, deleting a station, station tokens | loopback, port 8001 | `SILVASONIC_FLEET_SERVER_ADMIN_HOST`, `_ADMIN_PORT` |

The second listener asks nobody for a password. It listens on loopback behind the proxy's login, or on a private address the operator alone reaches, such as the machine's tailnet address; never on a public one. The server logs a warning when it is bound to every address.


| Need | Why | Minimum |
| --- | --- | --- |
| A machine with a public address | Stations call it from behind their routers | 2 vCPU, 2 GB memory, 20 GB disk; x86_64 or aarch64; Podman or Docker with compose |
| Inbound 443 and 80, nothing else | 443 serves reports and the Console; 80 redirects and proves the name to the certificate authority | A firewall that drops the rest; SSH limited to the operator |
| A DNS name | Stations and browsers address the server by it | A and AAAA records pointing at the machine |
| A certificate | Reports and the login travel over HTTPS only | None to buy: Caddy obtains and renews one from Let's Encrypt once name and ports are in place |
| A login for people | The server authenticates stations, not people, until [ADR-0034](../adr/0034-authentication-and-authorization.md) is implemented | The proxy forwards the public paths to the public listener without a login, and everything else to the second listener after one credential. Stricter: no route of the proxy to the second listener, which binds to a private network only |
| A volume and its backup | The database is one SQLite file | A daily copy made with SQLite's backup command, kept off the machine |
| A synchronised clock | The server's clock dates every contact and measures each station's clock | NTP |
| A message channel | Alarms have to leave the server | An ntfy topic with its access token, a mailbox for sending, or both, as Apprise URLs in `SILVASONIC_FLEET_SERVER_NOTIFY_URLS`. Each URL holds a secret and belongs where the machine keeps its secrets |
| A watcher outside the machine | A server that is down raises no alarm | Anything that requests `GET /api/v1/health` every few minutes and tells when it fails. The answer is `503` too when the server runs and its judgement has stopped |
| Short proxy logs | The server stores no sender address; the proxy's log would | Access log kept seven days at most |

## 3. What each station needs

*   Outbound HTTPS to the server's name. No port forwarding and no VPN.
*   One station token, created on the server, and the server's address, both in the station's `.env` (`SILVASONIC_FLEET_TOKEN`, `SILVASONIC_FLEET_URL`).
*   The compose profile `fleet`, which starts the [Fleet-Agent](../services/fleet_agent.md).

## 4. Checking the stage without a server

**Without hardware.** A system test starts the fleet server and two simulated stations (the Fleet-Agent in front of a stand-in Station API) with periods of seconds: both stations appear, one stops and is reported silent, it resumes and the alert resolves.

**On a desk, with two stations and a workstation in one network.** The workstation runs the fleet server from `deploy/fleet/` without the proxy, its public listener bound to the workstation's address in the network and the second listener left on loopback, where the workstation's browser reads it. Each station gets `SILVASONIC_FLEET_URL=http://<workstation>:<public port>` and `SILVASONIC_FLEET_ALLOW_HTTP=true`. The silence and stall periods are set to 120 seconds and the message channel is left empty, so messages appear in the server's log.

| Step | Expected |
| --- | --- |
| Start both stations | Both appear in the Console within two minutes, state `ok`, both microphones recording |
| Pull one station's network cable | `station.silent` after two minutes; the other station stays `ok` |
| Plug it back in | The alert resolves; the message says how long it lasted and that the station kept running (`dropped_count` fits the gap) |
| Unplug one microphone | `recording.stalled` for that microphone after two minutes; resolved after it is plugged back in and records |
| Power one station off and on | Silent, then back with a short uptime and a small `dropped_count` |
| Stop the fleet server for five minutes, start it | No station is reported silent; the stations' next reports carry a `dropped_count` of about five |
| Set one station's clock an hour off | The station turns `degraded`; the Console shows the offset |
| Revoke one station's token | Its reports are refused; it turns silent; recording on it continues |

Recording is checked throughout: neither station loses a segment in any step.

The same steps, with the real periods and over HTTPS, accept the server once it exists.
