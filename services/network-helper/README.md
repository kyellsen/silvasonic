# silvasonic-network-helper

> **Status:** partial (v0.11.0, ADR-0048) · **Tier:** Host daemon (systemd system unit) · **Instances:** Single · **Socket:** `/run/silvasonic/network-helper.sock`

**AS-IS:** A small host systemd daemon running as `root` that manages the station's Wi-Fi configuration through NetworkManager over D-Bus ([ADR-0048](../../docs/adr/0048-network-setup-wifi.md)). The Station API (`services/api`) is the sole client, connecting over a Unix domain socket verified with `SO_PEERCRED`.

> **Current limitations (AS-IS):** This service is **partial** and opt-in (`silvasonic_network_helper: false` by default in `deploy/prototype/station.yml`):
>
> *   **Untested against a real NetworkManager:** The D-Bus backend has not yet run against a live NetworkManager daemon; `dbus_backend.py` currently has a D-Bus `Variant` marshalling bug on real D-Bus calls.
> *   **API container cannot currently reach the socket:** There is a runtime mount mismatch between the host socket directory (`/run/silvasonic/network-helper.sock`) and the Station API container's mounted runtime path.

**Target:** From v0.13.0, the helper becomes part of the host component (ADR-0042) and gains the recovery setup access point (ADR-0048 §2.5), keeping the same Unix socket interface.

---

## 1. The Problem / The Gap

*   NetworkManager runs as `root` on the host, while every Silvasonic service runs in a rootless container ([ADR-0004](../../docs/adr/0004-use-podman.md), [ADR-0007](../../docs/adr/0007-rootless-os-compliance.md)).
*   Granting a container direct system D-Bus / polkit rights to NetworkManager would expose Ethernet and VPN profiles and violate least privilege.
*   Passing Wi-Fi passwords through `nmcli` arguments leaks secrets into `/proc` and shell history.

## 2. Core Responsibilities

### Inputs

*   Framed JSON-lines requests (`v: 1`, one request per connection, max 64 KiB) over the Unix domain socket (`SILVASONIC_NETWORK_HELPER_SOCKET`), validated against `silvasonic.core.schemas.network`.
*   Peer identity verified on every connection via `SO_PEERCRED` (UID/GID allowlist).

### Operations

| Operation        | Purpose                                                                          |
| ---------------- | -------------------------------------------------------------------------------- |
| `status`         | Read current uplink, Wi-Fi radio state, Wi-Fi link, and last trial outcome       |
| `update_wifi`    | Toggle Wi-Fi radio (`enabled`) or set regulatory `country` (`confirm` guard)     |
| `scan`           | Trigger and read visible Wi-Fi networks (hidden SSIDs omitted)                   |
| `list_networks`  | List known Wi-Fi client profiles ordered by priority descending                  |
| `add_network`    | Store a new Wi-Fi client profile (`psk-flags=0` for WPA2/WPA3 Personal, or open) |
| `update_network` | Update priority/hidden in place, or trial a new password for an active network   |
| `remove_network` | Delete a Wi-Fi client profile (`confirm` guard if it carries the only uplink)    |
| `connect`        | Start a checkpoint-guarded connection trial (90 s timeout, `DELETE_NEW_CONNECTIONS`) |

### Safety Guarantees (ADR-0048 §2.1–2.4)

*   **Wi-Fi client profiles only:** Refuses (`not_found`) any operation targeting Ethernet, VPN, bridge, or setup AP (`mode=ap`) profiles.
*   **Last-uplink protection:** Refuses (`last_uplink`) switching Wi-Fi off or removing the active Wi-Fi profile when no Ethernet uplink is active, unless `confirm=true` is explicitly provided.
*   **Checkpoint trials:** `connect` and password updates on an active Wi-Fi profile run under a NetworkManager checkpoint scoped to the Wi-Fi device with a 90 s rollback timeout and `DELETE_NEW_CONNECTIONS`. Active profiles are never edited in place when changing passwords; the old profile is deleted only after the trial succeeds.
*   **Persistent trial state:** The last trial outcome (`WifiTrial`, containing no secrets) is persisted atomically to disk so `status` survives both connection switches and helper restarts.
*   **Zero password leakage:** Passwords are held in `pydantic.SecretStr`, never logged, never returned (`has_password: true`), never written to disk by Silvasonic, and never passed to subprocess command lines.

## 3. Operational Constraints & Rules

| Aspect           | Value / Rule                                                                        |
| ---------------- | ----------------------------------------------------------------------------------- |
| **Runtime**      | Host systemd system unit (`deploy/network-helper/silvasonic-network-helper.service`) |
| **DB / Redis**   | **None** — zero database access, zero Redis access, zero TCP ports                  |
| **Privileges**   | `root` on host to talk to NetworkManager D-Bus; socket mode `0660` (`root:<group>`) |
| **Resources**    | `MemoryMax=128M`, `MemoryHigh=96M`, `CPUQuota=25%`                                  |
| **QoS Priority** | `OOMScoreAdjust=900` — expendable; never competes with Recorder (`-999`, ADR-0020)  |

## 4. Configuration & Environment

| Variable                                  | Description                                                       | Default                                             |
| ----------------------------------------- | ----------------------------------------------------------------- | --------------------------------------------------- |
| `SILVASONIC_NETWORK_HELPER_SOCKET`        | Path of the Unix domain socket                                    | `/run/silvasonic/network-helper.sock`               |
| `SILVASONIC_NETWORK_HELPER_SOCKET_MODE`   | Octal file mode for the socket                                    | `0660`                                              |
| `SILVASONIC_NETWORK_HELPER_SOCKET_GROUP`  | Optional group name or GID to `chown` the socket to               | —                                                   |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS`  | Comma-separated UIDs allowed by `SO_PEERCRED` (defaults to current UID if both UID/GID lists are unset) | — |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS`  | Comma-separated GIDs allowed by `SO_PEERCRED`                     | —                                                   |
| `SILVASONIC_NETWORK_HELPER_STATE_PATH`    | Atomic JSON file for persisting the last trial outcome            | `/var/lib/silvasonic/network-helper/last_trial.json`|
| `SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S` | NetworkManager checkpoint rollback timeout in seconds           | `90`                                                |

## 5. References

*   [ADR-0048](../../docs/adr/0048-network-setup-wifi.md) — Network Setup of a Station — Wi-Fi
*   `packages/core/src/silvasonic/core/schemas/network.py` — Shared socket and API schemas
*   `packages/core/src/silvasonic/core/schemas/network_messages/` — Golden wire fixtures
*   `deploy/network-helper/silvasonic-network-helper.service` — Systemd unit file
