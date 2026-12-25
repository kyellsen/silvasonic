# Provisioning New Stations

> **Status:** Partial (AS-IS for batch validation, bundle and model checks, secret resolution, append-only ledger, and in-memory staging up to `provision.py check`; TO-BE for disk writing, fleet server registration, first-boot bench verification, and lifecycle commands).
> **Specification:** [ADR-0057: Provisioning New Stations](../adr/0057-provisioning-new-stations.md)

This guide covers preparing a batch of new Raspberry Pi 5 A/B stations on a workstation using `deploy/provision/provision.py` (standard library only, Python 3.12+).

---

## What Is Implemented Today (AS-IS)

- **Batch validation (`provision.py check <batch>`):** Parses a TOML batch file, reports every validation error at once with its line number, and refuses unknown keys or anything that looks like an inline secret.
- **Bundle and model verification:** Verifies the signed slot bundle (`rpi5-arm64`) against `deploy/image/keyring/slot-keyring.pem`, refuses signing certificates expiring within 180 days, unpacks `boot.img` and `root.img` into the workstation cache, reads `/opt/silvasonic/current/manifest.json`, `share/config/defaults.yml`, `share/config/profiles/*.yml`, `/etc/passwd`, and `/etc/group` directly from the verified `root.img` via `debugfs` (without mounting), refuses any mismatch between the bundle manifest and release manifest model lists, and fetches and verifies the models from the release manifest's URLs.
- **Runtime secret resolution (`_provision.secrets`, used during staging and upcoming `write`):** Resolves `gateway_login` and `wifi` references via an operator-configured command (`SILVASONIC_PROVISION_SECRET_CMD`) or an interactive prompt (`getpass`). `provision.py check` validates references without resolving secrets. Secrets are never placed in the batch file, ledger, command arguments, Silvasonic child environments, or files outside the in-memory `0700` staged tree.
- **Append-only ledger (`<batch>.ledger.jsonl`):** Records one JSON event per line beside the batch file with `fsync` under an exclusive file lock (`flock`), prevents concurrent processes from claiming the same station across both next-station and named claims, and recognizes and reports a torn last line without silently dropping it.
- **In-memory staging:** Stages every `writer` item of ADR-0057 §2.5 in a `0700` directory on `tmpfs`/`ramfs` (`/dev/shm`) through `silvasonic_layout`, `silvasonic_slot`, and `deploy/native/install.py`, builds a complete numeric owner/group/mode manifest, sweeps stale dead-PID staging directories on start, and removes the staged tree on every exit including `SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`, `SIGUSR1`, and `SIGALRM`.

---

## Example Batch File (AS-IS)

Keep the batch file outside the repository. All names, locations, domains, and file paths below are invented examples.

```toml
[batch]
id = "spring-2027"
bundle = "silvasonic-0.14.0+12345678-rpi5-arm64.slot.tar"
fleet_url = "https://fleet.example.invalid"
group = "field-north"
update_channel = "stable"

[defaults]
latitude = 54.0
longitude = 10.0
timezone = "Europe/Berlin"
language = "en"
microphone_profile = "generic_usb"
microphones_expected = 1
wifi = "bench-wifi"
wifi_country = "DE"
gateway_login = "bench-gateway"
ssh_keys = ["keys/operator.pub"]

[[stations]]
name = "Meadow North"

[[stations]]
name = "Brook West"
host = "silvasonic-brook-west"
latitude = 54.05
longitude = 10.12
microphones_expected = 2
```

### Secret References (AS-IS)

The batch file names secrets by reference (`gateway_login = "bench-gateway"`, `wifi = "bench-wifi"`); it never stores passwords, bcrypt hashes, Wi-Fi keys, fleet tokens, or SSH private keys.

- **Configured command (`SILVASONIC_PROVISION_SECRET_CMD`):** Invoked as `<command> <kind> <ref>` (`kind` is `gateway_login` or `wifi`) with Silvasonic secret variables stripped (while preserving operator store variables such as `PASSWORD_STORE_DIR`, `VAULT_TOKEN`, and `OP_SERVICE_ACCOUNT_TOKEN`) and prints JSON on stdout:
  - `gateway_login`: `{"user": "stationadmin", "password_hash": "$2b$..."}`
  - `wifi`: `{"ssid": "ExampleNet", "psk": "..."}`
- **Interactive prompt:** Used when `SILVASONIC_PROVISION_SECRET_CMD` is unset; passwords and passphrases are read without echo.
- **`provision.py check` does not resolve secrets:** It checks that `gateway_login` and `wifi` hold safe reference names only and never invokes the secret command or prompts. (A CLI option for overriding the command arrives with `provision.py write` in ND3.)

---

## Running `check` (AS-IS)

Validate the batch file, verify the slot bundle and its signing certificate, populate the image and model cache, and check the ledger (if present):

```bash
python3 deploy/provision/provision.py check path/to/spring-2027.toml
```

Useful options:

- `--cache-dir <dir>` — override the workstation cache directory (default: `$XDG_CACHE_HOME/silvasonic-provision` or `~/.cache/silvasonic-provision`, or `SILVASONIC_PROVISION_CACHE_DIR`).
- `--model-cache <dir>` — supply a local directory of pre-downloaded model files or archives.
- `--keyring <pem>` — override the slot signing keyring (default: `deploy/image/keyring/slot-keyring.pem`).
- `--json` — emit machine-readable JSON output.

`check` exits `0` when the batch file, bundle, models, and ledger are valid. On failure it prints every issue with its file and line number and exits non-zero.

---

## Planned Workflow After `check` (TO-BE)

The remaining commands of [ADR-0057 §2.1 and §6](../adr/0057-provisioning-new-stations.md) are not yet implemented:

1. **Disk writing (`provision.py write <batch>`, ND3):** Discover the target card or NVMe (or `--device`), enforce the disk safety refusals (system disk, fixed disk, mounted, `< 16 GiB` `data`, existing recordings), write `bootsel`, both slots, `machine-id`, and `data` at byte offsets without mounting, apply numeric owners and modes from the staged manifest via `debugfs -w`, read back and verify, and write the GPT last.
2. **Fleet registration and lifecycle (`status`, `deliver`, `enrol`, `replace`, `retire`, ND4):** Verify station names against the fleet server during `check`, pre-register stations (`PUT /stations/{station_id}`), mint bound station tokens, enrol offline-written media, replace failed media while keeping `station-id` and revoking the old token, and transition stations from `prepared` to `delivered` or `retired`.
3. **First-boot acceptance and trial (ND5, ND6):** Boot slot A plainly, verify expected microphones record, run one real trial into slot B, and surface slot acceptance in the Station API and Fleet Console.
