# Silvasonic A/B System Slot Switcher (`deploy/slot`)

> **Status:** AS-IS (core switcher from ADR-0044 §5.4–§5.5; first-boot acceptance and `update/provisioned.json` mark from ADR-0057 §2.6 / package ND5; runtime `/run/silvasonic-slot/status.json` projection for the Station API from ADR-0057 §2.6 / package ND6; read-only hardware inventory and first-boot hardware bench checks from ADR-0057 §2.6 / package hw1).
> **Specifications:** [ADR-0044 §5.4–§5.5](../../docs/adr/0044-rollout-and-updates.md#54-switching), [Slot Bundle Contract](../../docs/arch/contracts/slot_bundle.md).

## Overview (AS-IS)

`deploy/slot/` holds the root-overlay tree for `silvasonic-slot`, the pure Python 3.11+ standard-library A/B slot switcher shipped inside every immutable Raspberry Pi 5 and VM slot image. `scripts/build_image.py` overlays `deploy/slot/` directly into `root.img` (skipping this top-level `README.md`).

Layout inside a slot root:

- `/usr/local/sbin/silvasonic-slot` — CLI entrypoint for A/B slot switching.
- `/usr/local/libexec/silvasonic_slot/` — switcher package (`autoboot`, `boot`, `bundle`, `cli`, `confirm`, `guard`, `provisioned`, `state`, `status_file`, `switcher`, `units`).
- `/usr/local/sbin/silvasonic-hardware` — CLI entrypoint for read-only hardware inventory and first-boot bench checks.
- `/usr/local/libexec/silvasonic_hardware/` — standard-library hardware probe package (`bench`, `cli`, `inventory`, `io_utils`, `profiles`).
- `/etc/systemd/system/silvasonic-slot-*.{service,timer}`, `/etc/systemd/system/silvasonic-hardware-inventory.{service,timer}`, and their `*.target.wants/` enablement symlinks.

## Systemd Units (AS-IS)

No unit of the switcher ever orders itself before `silvasonic-recorder@*.service` or `silvasonic-capture.slice` (ADR-0056 rule 3), and none requires `/data` (`RequiresMountsFor=` is absent so a failed `/data` mount never traps a trial boot).

| Unit | Enabled via | Role | Required by `units.py` |
| --- | --- | --- | --- |
| `silvasonic-slot-guard.service` | `multi-user.target.wants` | Runs once after `local-fs.target`, before `silvasonic-database-recover.service` and `silvasonic-slot-confirm.service`; reconciles device tree, `autoboot.txt`, `state.json`, and `provisioned.json` | yes |
| `silvasonic-slot-confirm.service` | `multi-user.target.wants` | Trial-boot local acceptance (120 s / config-derived recording Check 1 + 600 s health Check 2), in-place `autoboot.txt` commit, step-10 finalization, and `FailureAction=reboot` strictly gated by `ExecCondition=` on `chosen/bootloader/tryboot == 1` | yes |
| `silvasonic-slot-deadline.timer` / `.service` | `timers.target.wants` | Independent 600 s post-`local-fs.target` plain-reboot safety net unless `/run/silvasonic-slot/confirmed` exists | yes |
| `silvasonic-slot-outer-deadline.timer` / `.service` | `sysinit.target.wants` | `DefaultDependencies=no` 1 h post-kernel-start forced-reboot safety net (`systemctl reboot --force`) in case `fsck` on `/data` hangs | yes |
| `silvasonic-slot-first-boot.service` | `multi-user.target.wants` | Runs only on a plain boot (`chosen/bootloader/tryboot != 1`) when `/data/update/provisioned.json` exists (`ConditionPathExists=`); runs local acceptance and the active hardware bench check on slot A, then arms slot B once via the normal update path. **Has no `FailureAction=`** so a failed first boot never enters a reboot loop | optional (validated when present) |
| `silvasonic-hardware-inventory.service` / `.timer` | `multi-user.target.wants`, `timers.target.wants` | Runs read-only `silvasonic-hardware inventory` after `local-fs.target`, `NetworkManager.service`, and `systemd-timesyncd.service`, refreshed via timer (`OnBootSec=2min`, `OnUnitActiveSec=15min`), writing `/run/silvasonic-hardware/status.json` (`0644`). Has no `FailureAction=`, uses `ExecStart=-`, is ignored by trial confirmation's failed-unit check, and never affects boot, trial, commit, or recording | optional (validated when present) |

`silvasonic-slot-first-boot.service` and `silvasonic-hardware-inventory.{service,timer}` are deliberately **not** added to `REQUIRED_SLOT_UNITS` in `silvasonic_slot/units.py`, so slot images built before packages ND5/hw1 can still be armed. Whenever a target root contains any of these units, `validate_slot_root_units` refuses to arm it if the unit (or any drop-in) sets a non-`none` `FailureAction=` or orders `Before=` a Recorder. `silvasonic-slot-confirm.service` and its `ExecCondition=` gate in `units.py` are unchanged.

## First-Boot Mark: `data/update/provisioned.json` (AS-IS)

A freshly provisioned medium carries both slots written with the same verified image (`state.json`: `confirmed_slot: "a"`, slot A `confirmed`, slot B `written`) and a separate versioned mark at `/data/update/provisioned.json`. `data/update/state.json` and its schema are unchanged. Without `provisioned.json`, slot switching, guard, confirmation, and status behave as before (and an unreadable boot partition during `activate` is refused cleanly with `boot_partition_read_error` instead of raising an uncaught `OSError`).

Schema (`schema_version: 1`, tolerant of unknown v1 keys, refuses `schema_version > 1`, non-regular files, symlinks, or invalid counts):

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | `int` (`1`) | Mark schema major version |
| `microphones_expected` | `int` (`>= 0`) | Number of Recorders that must actively record during first-boot Check 1 |
| `hardware_expected` | object \| omitted | Optional hardware bench expectations from the batch file (`ram_gib_min`, `fan`, `medium`, `network`, `power`, `microphone_profile`). When omitted, defaults apply (`ram_gib_min: 4`, `fan: true`, `medium: "any"`, `network: ["ethernet"]`, `power: "supply"`, any microphone profile) |
| `state` | string | `"pending"` (default if omitted) \| `"slot_a_passed"` \| `"trial_armed"` \| `"failed"` \| `"trial_unconfirmed"` |
| `provisioned_at` | RFC 3339 UTC string \| `null` | Optional bench write timestamp |
| `slot_a_passed_at` | RFC 3339 UTC string \| `null` | Timestamp when slot A passed local acceptance |
| `trial_armed_at` | RFC 3339 UTC string \| `null` | Timestamp when slot B was armed for its one-shot trial |
| `trial_id` | string \| `null` | Identifier linking the mark to `PendingTrial.trial_id` |
| `failed_check` | string \| `null` | Machine-readable check identifier on failure or unconfirmed fallback |
| `failure_reason` | string \| `null` | Human-readable failure or fallback diagnostic |
| `failed_at` | RFC 3339 UTC string \| `null` | Timestamp of the last failure or unconfirmed fallback |
| `updated_at` | RFC 3339 UTC string | Timestamp of the last durable mark write |

While `/data/update/provisioned.json` exists (in any state, including unreadable/corrupt), `silvasonic-slot install` and `silvasonic-slot rollback` are refused with exit code `3` (`provisioning_incomplete`) before any write.

## First-Boot Acceptance, Trial, and Recovery (AS-IS)

1. **Local acceptance and hardware bench on slot A (plain boot):** `silvasonic-slot first-boot` runs the two-limit local acceptance (`confirm.py`), with Check 1 asking whether at least `microphones_expected` Recorders are actively recording on this slot's release (`recorder_check.evaluate_recorder_status(..., before=None)`, so standby Recorders do not count as recording). Once local acceptance succeeds, `first-boot` spawns `/usr/local/sbin/silvasonic-hardware bench` as a bounded child process (`SILVASONIC_HARDWARE_BENCH_TIMEOUT_S`, default `270 s`), writing `/data/update/hardware-check.json` (`0644`, `schema_version: 1`). Every active check runs without opening a microphone the Recorder holds and at lowest CPU/I/O weight; a lost frame/segment during the bench fails `recording`. A check with `fail` fails first-boot acceptance with `failed_check: "hardware_<check>"` (and a crash, timeout, or unreadable result fails with `failed_check: "hardware_check"`), leaving slot B unarmed and keeping recording running; `warn` never blocks. `silvasonic-slot activate` repeats the bench check whenever it repeats slot-A acceptance (`pending` or `failed`). Acceptance is strictly local: no internet, DNS, fleet server, or NTP sync is required (only the expected local network interfaces are checked in NetworkManager when configured).
2. **Passed:** `provisioned.json` is durably updated to `state: "slot_a_passed"`, then slot B is armed once through the exact update path (`_arm_trial`: target-root unit validation, `boot-b` SHA-256 re-hash, active Recorder capture, `state.json` `pending_trial: "armed"`, `provisioned.json` `state: "trial_armed"`, and `reboot '0 tryboot'`). On slot B, `silvasonic-slot-first-boot.service` is skipped by `ExecCondition=` and `silvasonic-slot-confirm.service` runs the unchanged update confirmation and commits `autoboot.txt` in place.
3. **Mark removal:** Step 10 (`_finalize_step10` in `confirm`, or in `guard` after a power cut between step 9 and step 10) removes `/data/update/provisioned.json` durably (`unlink` + parent-directory `fsync`) before clearing `pending_finalize`. After completion, both slot A and slot B have `confirmed_once: true`, `confirmed_slot` is `"b"`, and the mark is gone.
4. **No clock:** On a synchronized clock, first-boot acceptance requires fresh Recorder status and segments (`boot_wall_s = now - 5 s`). On an unsynchronized clock (`NTPSynchronized != yes`), first-boot acceptance uses `boot_wall_s = 0.0` (still requiring `segments_promoted >= 1` and a valid UTC `last_segment_at`), and while `provisioned.json` exists, trial confirmation clamps `boot_wall_s` to `0.0` if an unsynchronized clock stepped backwards across the reboot. Without `provisioned.json`, ordinary update confirmation is unchanged (only `activate` on an unreadable boot partition now refuses with `boot_partition_read_error`).
5. **Failed or trial ended unconfirmed:** No reboot loop occurs.
   - If slot A fails acceptance (or an arming precondition / I/O error), `first_boot_failed` is appended to `data/update/update-log.jsonl` naming the failed check, `provisioned.json` is durably updated to `state: "failed"` (with single-line diagnostic text), and `silvasonic-slot first-boot` exits `1` without rebooting (the station keeps recording if it can).
   - If the slot-B trial fails confirmation, hits a deadline, or loses power before step 9, the firmware boots `[all]` (slot A). `silvasonic-slot guard` appends `trial_fallback` / `trial_never_started` to `update-log.jsonl`, updates `provisioned.json` to `state: "trial_unconfirmed"`, and clears `pending_trial`.
   - On subsequent plain boots, `silvasonic-slot first-boot` sees `"failed"` or `"trial_unconfirmed"` and exits `0` without re-arming.
   - `silvasonic-slot status` reports the state in one single-line `first_boot:` entry (and includes the structured `provisioned` object under `--json`), naming the remedy that applies:
     - When slot A is confirmed and slot B is still `written`, once the cause is fixed, `silvasonic-slot activate` completes the process (re-running slot-A acceptance first when `state` is `"pending"` or `"failed"`, then arming slot B once via `_arm_trial`).
     - When `activate` cannot run — because the inactive slot is no longer `written` (for example after a manual `autoboot.txt` switch to slot B over USB) or because `provisioned.json` is unreadable/corrupt — `status` does not recommend `activate` and instead names the remedy of ADR-0057 §2.6: **write the medium again**.

## Runtime Status File: `/run/silvasonic-slot/status.json` (AS-IS)

Because `/data/update/` is root-owned (`0700`), the switcher projects the current slot state into `/run/silvasonic-slot/status.json` (`status_file.py`, ADR-0057 §2.6 / ND6) for the unprivileged Station API (`GET /station` → `software.slot`, alongside `/etc/silvasonic/station-seed.yml` seeded by the Controller):

- **Format (`schema_version: 1`):** `{"schema_version": 1, "slot": "a"|"b", "accepted": true|false}`.
- **Safe atomic write:** Written to a temporary file inside a `O_DIRECTORY | O_NOFOLLOW` descriptor, `fchmod(0o644)`, `fsync`, and renamed via `os.replace`; symlinks at either `/run/silvasonic-slot` or `status.json` are refused.
- **Writers & timing:** `silvasonic-slot guard` at every boot (before `silvasonic-api.service` starts), `silvasonic-slot first-boot` when it finishes (passed or failed), and `silvasonic-slot confirm` right after its commit and step-10 mark removal.
- **`accepted` rule:** `false` while `/data/update/provisioned.json` exists or the current boot is an uncommitted trial, and also while `/data` is not mounted or the mark cannot be read; `true` otherwise (including immediately after `confirm` commits slot B and removes `provisioned.json`).
- **Non-fatal:** Any failure to write `/run/silvasonic-slot/status.json` is logged to stderr/journal and never fails a boot, trial, commit, or acceptance check.

## Crash-Safe Write Order (AS-IS)

Every state and mark mutation uses temp-file + `fsync` + atomic `os.replace` + parent-directory `fsync`:

1. **Before `state.json` is armed** (`before_mark_slot_a_passed`, `after_mark_slot_a_passed`, `step6.before_state_armed`): a power cut leaves slot A confirmed with no `pending_trial`. The next plain boot of slot A re-runs acceptance and arms slot B once.
2. **After `state.json` is armed and before `autoboot.txt` commit** (`step6.after_state_armed`, `first_boot.*_mark_trial_armed`, `step8.*`, `step9.before_autoboot_commit`): the firmware boots slot A plainly; `guard` records `trial_never_started` or `trial_fallback`, updates `provisioned.json` to `trial_unconfirmed`, and clears `pending_trial`. Nothing re-arms by itself; `silvasonic-slot activate` completes it.
3. **After `autoboot.txt` commit** (`step9.after_autoboot_commit`, `step10.*`, `guard.commit.*`, `guard.finalize.*`): the firmware boots slot B plainly; `guard` completes step 10 idempotently, removes `provisioned.json`, and leaves both slots confirmed with one `confirmed` audit entry.
4. **During failure or guard-fallback writes:** the audit log entry is appended before updating the mark and clearing `pending_trial`, so recovery is idempotent and never loops.

## Hardware Inventory & Bench Files (AS-IS)

- **`/run/silvasonic-hardware/status.json`** (`schema_version: 1`, atomic `0644`, symlink-refusing): written after network/time-sync start and refreshed by `silvasonic-hardware-inventory.timer` (`silvasonic-hardware inventory`). Read-only snapshot of board model and last 4 serial characters only, RAM, bootloader build date (`/proc/device-tree/chosen/bootloader/build-timestamp`), power supply negotiation, HAT ID EEPROM (or `"not identifiable"`), boot medium, NVMe link speeds, other Silvasonic media, physical network interfaces (`has_address` boolean only, MAC-based `enx`/`wlx` USB adapter names redacted, never an IP or SSID), fan, temperature, undervoltage/throttling flags (sysfs `get_throttled` first, else rate-limited `vcgencmd get_throttled` from `raspi-utils-core`, fallback `rpi_volt`), capture-capable USB audio devices, and NTP sync state. Unreadable values — including lists when their `/sys` or `/proc` directory cannot be read — are `null` (distinct from `[]` when readable and empty) and never raise.
- **`/data/update/hardware-check.json`** (`schema_version: 1`, atomic `0644`, symlink-refusing): written once during first-boot acceptance and on manual `silvasonic-hardware bench` runs over SSH (which reuse `expected` from the prior `hardware-check.json` once `provisioned.json` has been removed — while an explicit `--expected-from <file>` that cannot be read fails before running any check — wrap themselves in a transient `systemd-run` unit with `MemoryHigh=384M`, `MemoryMax=512M`, `CPUWeight=1`, `CPUQuota=400%`, `IOWeight=1`, `OOMScoreAdjust=500`, `TimeoutStartSec=270`, and change neither the mark nor any slot; `silvasonic-slot activate` wraps the bench child in the same transient `systemd-run` limits when invoked outside `silvasonic-slot-first-boot.service`). Holds structured `ok`/`warn`/`fail`/`skipped` outcomes for `bootloader`, `duplicate_medium`, `memory`, `fan` (driving `cur_state` to `max_state` every 0.5 s without switching the thermal zone policy and restoring `cur_state` on normal exit, exception, `SIGTERM`, `SIGINT`, and `SIGHUP`), `medium`, `thermal` (polling undervoltage/throttling flags via sysfs or rate-limited `vcgencmd get_throttled` throughout load, including a fresh closing read, and passing the union to `power`), `power` (reporting `"<N> mA reported"` for `poe`), `network`, `microphone` (matching Controller profile rules across all profiles: exact USB VID:PID is `ok`, ALSA-name-only is `warn` with found USB IDs only when no other profile claims the device's USB VID:PID, and a wrong claimed model is `fail`; judging all active `recording` Recorder workspaces, emitting a plain single-line error on decode failure or timeout, failing if any channel is constant/stuck, waiting bounded for one fresh segment after an NTP clock step, and warning on clipping at peak `>= 0.999` across `>= 0.1 %` of samples), and `recording`, plus `expected_source`, under a shared `150 s` active-check budget (`+ 90 s` separate network wait). The switcher treats an empty `checks` list, any unknown check status, or `overall: "fail"` without a named failing check as `hardware_check` regardless of exit code. Note: during first boot, Check 2's topology check catches duplicate Silvasonic partition labels first (naming both media and the colliding labels); `duplicate_medium` also enforces the same check on manual runs or whenever topology passes. Recorder instance identifiers are redacted (`<vendor>-<product>-...<last4>` or `recorder-N`); no full board or USB microphone serial, MAC address, IP address, SSID, or host name is ever written.
- **Measured on a real Raspberry Pi 5:** see [Measurement Device](https://github.com/kyellsen/silvasonic/blob/main/docs/hardware.md#measurement-device), with what is not proven on hardware yet.

## CLI Reference (AS-IS)

- `silvasonic-slot [--json] status` — show booted slot, `autoboot.txt` default, slot records, pending trial, one `first_boot:` line (when `provisioned.json` exists), and one plain-language `hardware (fail|warn): <check>: <summary>; <remedy>` line per failing or warning bench check (`--json` includes the full `hardware_check` document).
- `silvasonic-hardware [--json] inventory` — collect read-only hardware inventory and write `/run/silvasonic-hardware/status.json`.
- `silvasonic-hardware [--json] bench` — run active hardware bench checks and write `/data/update/hardware-check.json` without changing any mark or slot.
- `silvasonic-slot install [--allow-downgrade] <bundle>` — verify and write a signed slot bundle to the inactive slot (steps 1–5; refused while `provisioned.json` exists).
- `silvasonic-slot activate` — validate inactive slot units, re-hash its boot partition, and arm one `tryboot` (step 6); completes a pending, failed, or unconfirmed first-boot when `provisioned.json` exists.
- `silvasonic-slot rollback` — arm one `tryboot` of the previously confirmed slot (refused while `provisioned.json` exists, on legacy slots, or across lower schema heads).
- `silvasonic-slot log [--limit N]` — read `data/update/update-log.jsonl`.
- Internal unit entrypoints: `guard`, `confirm`, `first-boot`, `deadline --mode {normal,force}`, `stream-image`.

## Verification and VM Cases (AS-IS / TO-BE)

- **Unit suite (AS-IS):** `tests/unit/test_slot_boot_and_guard.py`, `tests/unit/test_slot_switcher.py`, `tests/unit/test_slot_first_boot.py`, `tests/unit/test_hardware_check.py`, `tests/unit/test_hardware_review1.py`, `tests/unit/test_hardware_review2.py`, `tests/unit/test_hardware_review3.py`, `tests/unit/test_slot_hardware_integration.py`, and `tests/unit/test_provision_hardware.py` (covers R1–R8 and R11, fixture boards, fan verdict and real child-process `SIGTERM`/`SIGHUP` `cur_state` restoration without policy switching, forked thermal-worker `SIGTERM` exit, sysfs + rate-limited `vcgencmd get_throttled` transient flags, medium `POSIX_FADV_DONTNEED` + corrupted read-back + unlinked temp file + shared `150 s` active budget, memory bad-block detection, simultaneous Ethernet+Wi-Fi and `nmcli dev connect`, fresh heartbeat and segment-promotion continuity, Controller-aligned profile matching, active `recording` workspace filtering, plain single-line decode errors, per-channel stuck-ADC detection, `0.1 %` clipping threshold, `soundfile` signal judgement, USB microphone serial redaction, `systemd-run` manual bench limits with `TimeoutStartSec=270`, strict switcher result validation, explicit `--expected-from` error handling, `stage_station` mark staging, child-process crash/timeout handling, and every write kill point).
- **VM cases N1, N9, and HW1 (written in `tests/vm/test_slot_first_boot.py`, KVM required):**
  - **N1 (ND5 scope):** Boots a two-slot VM disk carrying `/data/update/provisioned.json`, verifies slot-A first-boot acceptance passes, slot B is tried once and commits, `/data/update/provisioned.json` is removed, and both slots are confirmed; control without the mark verifies no first-boot acceptance runs and slot B is never tried. *(Four-size blank-disk layout from ND3 and fleet-server `prepared` / `software.slot` checks stay TO-BE for ND8.)*
  - **N9 (ND5 scope):** Masks `silvasonic-recorder@.service` on a provisioned VM disk, verifies `silvasonic-slot-first-boot.service` fails without rebooting across both limits plus 60 s, the mark records failure, `silvasonic-slot status` reports it in one line, and unmasking (restoring the saved unit file) followed by `silvasonic-slot activate` completes the slot-B trial; seeded-fault control adding `FailureAction=reboot` to `silvasonic-slot-first-boot.service` proves the guest reboots once on first-boot failure instead of staying up on slot A. *(Console lifecycle display is AS-IS from ND7; full end-to-end VM proof stays TO-BE for ND8.)*
  - **HW1 (hw1 scope):** Boots a provisioned VM disk with VM-matched `hardware_expected` (`ram_gib_min: 1`, `fan: false`, `power: "poe"`, virtual `ultramic_384_evo` microphone) and verifies `/run/silvasonic-hardware/status.json` and `/data/update/hardware-check.json` pass and slot B commits; seeded-fail control (`fan: true` on the fanless VM) verifies `hardware_fan` blocks slot B without rebooting and surfaces in `silvasonic-slot status`.
