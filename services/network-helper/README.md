# silvasonic-network-helper

> **Status:** partial (v0.11.0, ADR-0048; Stage 2 stations run the Rust binary under ADR-0059 step 1) · **Tier:** Host daemon (systemd system unit: **AS-IS** Stage 2 `Type=notify` running Rust, Stage 1 prototype `Type=simple` running Python) · **Instances:** Single · **Socket:** **AS-IS** & **TO-BE** `/run/silvasonic-network-helper/network-helper.sock` (`silvasonic.core.schemas.network.DEFAULT_SOCKET`)

**AS-IS:** A small host systemd daemon running as `root` that manages the station's Wi-Fi configuration through NetworkManager over D-Bus ([ADR-0048](../../docs/adr/0048-network-setup-wifi.md), [ADR-0042 §2.2, §2.4, §2.10](../../docs/adr/0042-native-units-rust-first.md)). Two implementations exist and share the black-box integration suite (`services/network-helper/tests/integration/`): this Python service (`services/network-helper`) and the native Rust crate ([`crates/silvasonic-network-helper`](../../crates/silvasonic-network-helper/README.md), [ADR-0059](../../docs/adr/0059-station-services-to-rust.md) step 1). **Stage 2 stations run the native Rust binary** (`/opt/silvasonic/current/bin/silvasonic-network-helper`, `MemoryHigh=24M`, `MemoryMax=32M`, off by default behind `/etc/silvasonic/network-helper.enabled`), while the untouched Stage 1 prototype unit (`deploy/network-helper/silvasonic-network-helper.service`, opt-in) still runs Python. **This Python version stays in the repository and in the Stage 2 release's venv for one more release** — started by no Stage 2 station unit, kept as the program to compare with and as the judge in the suites — and is removed in the release after the one that proves the exchange on a station ([ADR-0059 §2.3](../../docs/adr/0059-station-services-to-rust.md), **TO-BE**). The Stage 1 prototype unit (`deploy/network-helper/silvasonic-network-helper.service`) runs as `Type=simple` without `RuntimeDirectory=`, binding `/run/silvasonic-network-helper/network-helper.sock` inside the separate top-level root-owned directory created by `deploy/native/tmpfiles/silvasonic.conf` so `/run/silvasonic` keeps one owner, stopping the helper never removes `/run/silvasonic` or sibling Recorder status files, and the station user cannot rename the helper's parent directory. The Python daemon itself already supports `SILVASONIC_NETWORK_HELPER_ALLOWED_USERS` (`SO_PEERCRED` username resolution), pure structured JSON lines on stdout when `SILVASONIC_DEVELOPMENT_MODE=false`, root-owned non-writable parent-directory hardening, umask-scoped socket creation with `os.chown(..., follow_symlinks=False)` (no post-bind `chmod`), and `sd_notify` (`READY=1` after bind/`chown`/listen; `STOPPING=1` on `SIGTERM`/`SIGINT` before socket unlink).

> **Current limitations (AS-IS):** This service is **partial** and opt-in (`silvasonic_network_helper: false` by default in `deploy/prototype/station.yml`):
>
> *   **Not yet run on a station's radio:** The D-Bus backend is verified against a NetworkManager 1.52 stand-in (`services/network-helper/tests/integration/test_helper_blackbox.py`) and, in the station VM, with the image's own unit against its live NetworkManager and wpa_supplicant over simulated radios (`tests/vm/test_network_helper_vm.py`: joining, switching, wrong passwords, no router, a killed helper). The Wi-Fi chip of the Raspberry Pi has not been part of a test.
> *   **Stage 2 native unit cut-over pending:** `DEFAULT_SOCKET` in `packages/core`, the shipped unit, and `compose.yml` (`silvasonic-api` mount and env) all use `/run/silvasonic-network-helper/network-helper.sock`; moving the unit to `Type=notify` and using the dedicated `silvasonic-net` group land in Stage 2.

**TO-BE:** For Stage 2 native supervision ([ADR-0042 §2.10](../../docs/adr/0042-native-units-rust-first.md)), `silvasonic-network-helper.service` moves to `Type=notify` (`User=root`, no `RuntimeDirectory=`) allowing `SILVASONIC_NETWORK_HELPER_ALLOWED_USERS=silvasonic`. Note on socket path: ADR-0042 §2.4/§2.10 originally placed the helper subdirectory inside `/run/silvasonic/network-helper`, whereas the shipped `tmpfiles.d` entry and unit use the separate top-level root-owned directory `/run/silvasonic-network-helper` (**AS-IS** `0750 root:<station-group>`, **TO-BE** `0750 root:silvasonic-net`; socket `/run/silvasonic-network-helper/network-helper.sock`, `0660`) so station-owned `/run/silvasonic` keeps one owner and the station user cannot rename the helper's parent directory (ADR-0042 text update pending). From v0.13.0 it gains the recovery setup access point (ADR-0048 §2.5), keeping the same Unix socket interface.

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
| `status`         | Read current uplink (with `Device.Metered` for `metered`; `connected_at` stays `null` because NetworkManager does not offer the time a connection began), Wi-Fi radio state, Wi-Fi link, and last trial outcome |
| `update_wifi`    | Toggle Wi-Fi radio (`enabled`) or set regulatory `country` (`confirm` guard)     |
| `scan`           | Trigger and read visible Wi-Fi networks (hidden SSIDs omitted)                   |
| `list_networks`  | List known Wi-Fi client profiles ordered by priority descending                  |
| `add_network`    | Store a new Wi-Fi client profile (`psk-flags=0` for WPA2/WPA3 Personal, or open) |
| `update_network` | Update priority/hidden in place, or trial a new password for an active network   |
| `remove_network` | Delete a Wi-Fi client profile (`confirm` guard if it carries the only uplink)    |
| `connect`        | Start a checkpoint-guarded connection trial (90 s timeout, `DELETE_NEW_CONNECTIONS`) |

### Safety Guarantees (ADR-0048 §2.1–2.4)

*   **Wi-Fi client profiles only:** Refuses (`not_found`) any operation targeting Ethernet, VPN, bridge, or setup AP (`mode=ap`) profiles.
*   **Last-uplink protection:** Refuses (`last_uplink`) switching Wi-Fi off or removing the active or activating Wi-Fi profile whenever Wi-Fi is connected or being connected (also while Wi-Fi has no default route) and no Ethernet link is active, unless `confirm=true` is explicitly provided.
*   **Checkpoint trials:** `connect` and password updates on an active Wi-Fi profile run under a NetworkManager checkpoint scoped to the Wi-Fi device with a 90 s rollback timeout and `DELETE_NEW_CONNECTIONS`, succeeding only once activated with an IPv4 address and a default route (`ActiveConnection.Default` or non-zero `IP4Config.Gateway`, so trials also succeed with Ethernet plugged in). After a rollback the helper checks that the station is back in the network it was in, and activates it if NetworkManager did not. Active profiles are never edited in place when changing passwords; the replacement copies all other stored settings of the old profile (stripping NetworkManager-managed metadata and `802-1x`), and the old profile is deleted only after the trial succeeds.
*   **Persistent trial state:** The last trial outcome (`WifiTrial`, containing no secrets) is persisted atomically to disk so `status` survives both connection switches and helper restarts.
*   **Zero password leakage:** Passwords are held in `pydantic.SecretStr`, never logged, never returned (`has_password: true`), never written to disk by Silvasonic, and never passed to subprocess command lines.

## 3. Operational Constraints & Rules

**AS-IS / TO-BE (ADR-0042 §2.2, §2.4, §2.10):**

| Aspect           | Value / Rule                                                                        |
| ---------------- | ----------------------------------------------------------------------------------- |
| **Runtime**      | **AS-IS:** Stage 2 native systemd system unit (`deploy/native/stage2/systemd/silvasonic-network-helper.service`, `Type=notify`, `ExecStart=/opt/silvasonic/current/bin/silvasonic-network-helper`, off by default behind `/etc/silvasonic/network-helper.enabled`) runs the Rust binary; Stage 1 prototype unit (`deploy/network-helper/silvasonic-network-helper.service`, `Type=simple`, no `RuntimeDirectory=`) still runs Python. Both implementations send `sd_notify` `READY=1` strictly after umask-scoped socket bind/`chown(..., follow_symlinks=False)`/listen and `STOPPING=1` on `SIGTERM`/`SIGINT` before unlinking the socket |
| **DB / Redis**   | **None** — zero database access, zero Redis access, zero TCP ports                  |
| **Privileges**   | `User=root` on host to talk to NetworkManager D-Bus; socket `/run/silvasonic-network-helper/network-helper.sock` (`0660`, **AS-IS** `root:<station-group>`, **TO-BE** `root:silvasonic-net`) |
| **Socket Parent Hardening** | **AS-IS / TO-BE:** Top-level parent `/run/silvasonic-network-helper` is created by `deploy/native/tmpfiles/silvasonic.conf` (**AS-IS** `0750 root:<station-group>`, **TO-BE** `0750 root:silvasonic-net`; no `RuntimeDirectory=`), deliberately separate from the station-owned `/run/silvasonic` tree (departing from ADR-0042's original `/run/silvasonic/network-helper` path so the station user cannot swap the parent directory; ADR-0042 update pending). When running as `root`, the daemon refuses to create missing parent directories, refuses symlinks, non-root-owned, or group-/world-writable immediate parent directories, never `chmod`s parent or socket paths, binds under a `umask` matching the final mode, and `chown`s with `follow_symlinks=False` |
| **Peer Auth (`SO_PEERCRED`)** | Resolves `SILVASONIC_NETWORK_HELPER_ALLOWED_USERS` via `pwd.getpwnam` at startup and unions those UIDs with `SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS` (Linux `SO_PEERCRED` carries only peer UID and primary GID, never supplementary groups like `silvasonic-net`). Unknown usernames abort startup cleanly with a structured error without binding the socket |
| **Logging**      | Pure structured JSON lines to stdout when `SILVASONIC_DEVELOPMENT_MODE=false` (collected by `systemd-journald`) |
| **Resources**    | Stage 2 Rust unit: `MemoryHigh=24M`, `MemoryMax=32M`, `CPUQuota=25%` (Stage 1 prototype Python unit: `MemoryHigh=96M`, `MemoryMax=128M`, `CPUQuota=25%`) |
| **QoS Priority** | `OOMScoreAdjust=900` — expendable; never competes with Recorder (`-999`, ADR-0020)  |

## 4. Configuration & Environment

**AS-IS / TO-BE:**

| Variable                                  | Description                                                       | Default / Native Unit Value                         |
| ----------------------------------------- | ----------------------------------------------------------------- | --------------------------------------------------- |
| `SILVASONIC_NETWORK_HELPER_SOCKET`        | Path of the Unix domain socket (`silvasonic.core.schemas.network.DEFAULT_SOCKET`), matching the shipped unit, `compose.yml`, and Stage 2 units | `/run/silvasonic-network-helper/network-helper.sock` |
| `SILVASONIC_NETWORK_HELPER_SOCKET_MODE`   | Octal file mode for the socket                                    | `0660`                                              |
| `SILVASONIC_NETWORK_HELPER_SOCKET_GROUP`  | Group name or GID to `chown` the socket to before listening       | Unset (native unit: `silvasonic-net`)               |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_USERS` | Comma-separated usernames (whitespace-trimmed) resolved via `pwd.getpwnam` at startup and unioned into `PeerPolicy.allowed_uids`. Any unknown username fails startup cleanly (structured JSON error, exit `1`, socket never bound) | Unset (native unit: `silvasonic`) |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS`  | Comma-separated numeric UIDs allowed by `SO_PEERCRED` (unioned with `ALLOWED_USERS`; defaults to current UID if UID/user/GID allowlists are all unset) | — |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS`  | Comma-separated primary GIDs allowed by `SO_PEERCRED`             | —                                                   |
| `SILVASONIC_NETWORK_HELPER_STATE_DIR`     | Writable state directory for `last_trial.json` and `wifi-country` (falls back to `<SILVASONIC_DATA_ROOT>/network-helper`; distinct from compose's socket dir `SILVASONIC_NETWORK_HELPER_DIR`) | `/var/lib/silvasonic/network-helper` |
| `SILVASONIC_NETWORK_HELPER_STATE_PATH`    | Atomic JSON file for persisting the last trial outcome            | `/var/lib/silvasonic/network-helper/last_trial.json`|
| `SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S` | NetworkManager checkpoint rollback timeout in seconds           | `90`                                                |
| `SILVASONIC_DEVELOPMENT_MODE`             | Set `false` in production units for pure structured JSON lines on stdout | `True` (native unit: `false`)                 |
| `NOTIFY_SOCKET`                           | Set automatically by systemd (`Type=notify`) for `sd_notify` `READY=1` and `STOPPING=1` | Unset (no-op outside systemd)                 |

## 5. References

*   [ADR-0048](../../docs/adr/0048-network-setup-wifi.md) — Network Setup of a Station — Wi-Fi
*   [Network Helper Contract](../../docs/arch/contracts/network_helper.md) — Normative wire, framing, peer-auth, and state-file specification
*   `packages/core/src/silvasonic/core/schemas/network.py` — Shared socket and API schemas
*   `contracts/network-helper/` — Exported JSON Schema (`schema.json`), 32 golden wire messages (`messages/`), and language-neutral wire/client cases (`examples/wire_vectors.json`)
*   `deploy/network-helper/silvasonic-network-helper.service` — Systemd unit file
