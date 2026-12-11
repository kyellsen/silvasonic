# Native Deployment Files (`deploy/native/`)

> **Status:** Stage 1 (Recorder unit files ready; installer/acceptance/handover scripts are owned by WP-R2c).
> Architecture reference: [ADR-0042](../../docs/adr/0042-native-units-rust-first.md).

## File Inventory (**AS-IS**)

| File | Purpose | Stage 1 Lifecycle |
| --- | --- | --- |
| `udev/90-silvasonic-recorder.rules` | Static udev rule invoking `silvasonic-recorder udev-identify` on initialized USB sound cards and activating `silvasonic-recorder@<id>.service` via `SYSTEMD_WANTS=`. | Final |
| `systemd/silvasonic-recorder@.service` | Hardened, network-isolated systemd template unit for native audio capture using raw `%i`, `Type=notify`, narrowed `WatchdogSec=60s`, `ExecStopPost=` (`record-stop`), and ADR-0020 QoS limits. | Final (Stage 1 drop-in overrides `User=`, `Group=`, `ReadWritePaths=`, `ProtectHome=`) |
| `systemd/silvasonic-capture.slice` | Capture cgroup slice (`CPUWeight=1000`, `IOWeight=1000`) holding `silvasonic-recorder@.service` instances inside `silvasonic.slice`. | Transitional (Stage 2 revisits slice layout after container exit) |
| `systemd/silvasonic.slice` | Top-level parent slice under `-.slice` (`CPUWeight=1000`, `IOWeight=1000`) so `silvasonic-capture.slice` competes directly with `user.slice` and `system.slice`. | Transitional (Stage 2 revisits slice weights once all services leave `user.slice`) |
| `tmpfiles/silvasonic.conf` | Creates `/run/silvasonic` (`0755 silvasonic:silvasonic`) without `RuntimeDirectory=` so stopping one unit never deletes sibling status files. | Final (Stage 1 installer substitutes station user/group) |

## Unit Architecture & Placement (**AS-IS**)

### `silvasonic-recorder@.service`

- **Self-waiting lifecycle:** Declares no `ConditionPathExists=` and no `BindsTo=`. udev activates `silvasonic-recorder@<id>.service` on boot and USB hot-plug for every USB sound card whose id passes `udev-identify`; the binary waits in `standby` (`no_config`) without opening or probing the ALSA device until `<SILVASONIC_DATA_ROOT>/config/recorder/<id>.json` appears and validates.
- **Single optional environment file:** Reads `/etc/silvasonic/station.env` via `EnvironmentFile=-/etc/silvasonic/station.env` for `SILVASONIC_DATA_ROOT` and `SILVASONIC_RUNTIME_PATH`, remaining valid standalone with ADR-0042 defaults (`/var/lib/silvasonic` and `/run/silvasonic`) when the file is absent.
- **Supervision & restarts:** `Type=notify`, `NotifyAccess=main`, `WatchdogSec=60s` upper bound (narrowed on entering `recording` via `WATCHDOG_USEC` to `2 * stall_timeout_s` and restored to `60s` in `standby`), `Restart=always`, `RestartSec=2s`, `RestartSteps=5`, `RestartMaxDelaySec=60s`, and `StartLimitIntervalSec=0`. Valid config edits reload in-process without restarting the unit.
- **End-state reporting:** `ExecStopPost=-/opt/silvasonic/current/bin/silvasonic-recorder record-stop --instance %i` records `state: stopped` from `$SERVICE_RESULT`, `$EXIT_CODE`, and `$EXIT_STATUS` whenever the main process could not write its own final status (e.g., `SIGKILL`, watchdog kill, or OOM), without overwriting a same-start `stopped` status written by the process itself.
- **Hardening & zero network:** `PrivateNetwork=yes`, `IPAddressDeny=any`, `RestrictAddressFamilies=AF_UNIX` (only `sd_notify`; device presence uses sysfs polling, not netlink uevents), `DevicePolicy=closed` with `DeviceAllow=char-alsa rw` and `DeviceAllow=/dev/urandom r`, `CapabilityBoundingSet=`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, `InaccessiblePaths=/run/dbus/system_bus_socket`, and `ProtectClock=no` (read-only `adjtimex(2)` NTP check).
- **Pre-existing `ReadWritePaths=`:** Names only `/run/silvasonic` and `-/var/lib/silvasonic/recorder`, never per-instance `%i`, avoiding `226/NAMESPACE` before `<runtime>/<id>/` exists or on Stage 1 hosts without `/var/lib/silvasonic/recorder`.

### Slice Hierarchy (`silvasonic.slice` & `silvasonic-capture.slice`)

Per `systemd.slice(5)`, hyphens in slice names encode cgroup hierarchy from `-.slice`, so `silvasonic-capture.slice` is a child of `silvasonic.slice` (`systemd-analyze verify` rejects `Slice=-.slice` inside `silvasonic-capture.slice`). Shipping `silvasonic.slice` with `CPUWeight=1000` and `IOWeight=1000` beside `silvasonic-capture.slice` places those weights directly against `user.slice` (where rootless Podman containers run during Stage 1) and `system.slice`.

### Stage 1 Drop-In Keys (**Transitional**)

During Stage 1 soak, one microphone is switched off in the app while the native Recorder runs as the existing station user into the existing workspace. The installer drop-in overrides `User=`, `Group=`, `ReadWritePaths=` (starting with an empty `ReadWritePaths=` reset line because systemd treats `ReadWritePaths=` as an additive list, then listing `/run/silvasonic` and `<data-root>/recorder`), and `ProtectHome=` (when the existing workspace lives under `/home`) and applies `tmpfiles/silvasonic.conf` with the station owner. In Stage 2, the standalone defaults (`silvasonic:silvasonic`, `/var/lib/silvasonic`, `ProtectHome=yes`) take effect without a drop-in.
