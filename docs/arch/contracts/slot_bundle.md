# Contract: `slot-bundle`

> **Status:** Normative (**AS-IS**) · **Version:** `1.1.0`
> **Source Model:** `silvasonic.core.schemas.slot_bundle.SlotBundleManifest`
> **JSON Schema:** [`contracts/slot-bundle/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/slot-bundle/schema.json)
> **Authority:** [ADR-0044](../../adr/0044-rollout-and-updates.md) (§5.4), [ADR-0042](../../adr/0042-native-units-rust-first.md) (B-2)

## 1. Purpose (AS-IS)

`manifest.json` describes one signed Silvasonic A/B slot bundle archive produced by `scripts/build_slot_bundle.py` and consumed by `silvasonic-slot install`.

A slot bundle is a single uncompressed POSIX tar archive containing exactly four regular members in order:

1. `manifest.json` — UTF-8 JSON document conforming to this contract.
2. `manifest.json.cms` — detached DER-encoded CMS signature over the exact bytes of `manifest.json`, created with `openssl cms -sign -binary -nosmimecap -md sha256 -outform DER`.
3. `boot.img.zst` — Zstandard-compressed FAT32 boot partition image (`boot.img`).
4. `root.img.zst` — Zstandard-compressed read-only ext4 root partition image (`root.img`).

Putting `manifest.json` and `manifest.json.cms` uncompressed at the start of the archive lets `silvasonic-slot` verify the CMS signature and manifest/host preconditions before reading the compressed images, and verify both decompressed image hashes in full before writing any byte to the inactive partitions.

## 2. Document Structure & Field Semantics (AS-IS)

Top-level object (`SlotBundleManifest`):

*   **`contract_version`** (optional integer `>= 1`, default `1`): Major version of the contract. Readers refuse only `contract_version > 1`.
*   **`kind`** (optional string, const `"silvasonic-slot-bundle"`, added in `1.1.0`, ADR-0044 §6 D3): Document type discriminator emitted by `scripts/build_slot_bundle.py` so bundles and `update-channel` payloads verified against the same CA cannot be substituted for one another. Existing stations ignore unknown fields, and bundles built before `1.1.0` without `kind` stay valid.
*   **`release`** (SemVer 2.0.0 string, required): Release identifier of the Silvasonic stack in the slot image (e.g. `"0.14.0+a1b2c3d4"`).
*   **`platform`** (string matching `^[a-z0-9]+(?:[-_][a-z0-9]+)+$`, required): Hardware platform identifier (default `"rpi5-arm64"`).
*   **`built_at`** (UTC RFC 3339 timestamp, required): Build timestamp of the slot bundle.
*   **`schema_head`** (integer `>= 1`, required): SQLite `PRAGMA user_version` schema head shipped by the slot image.
*   **`boot`** (`SlotImageSpec`, required): Uncompressed `size_bytes` (`>= 1`) and lowercase 64-hex `sha256` of `boot.img`.
*   **`root`** (`SlotImageSpec`, required): Uncompressed `size_bytes` (`>= 1`) and lowercase 64-hex `sha256` of `root.img`.
*   **`models`** (array of `SlotBundleModelRef`, default `[]`): Pinned ML model files required under `<data_root>/models/` at their recorded `sha256` (and optional `size_bytes`). The builder reads them from the release manifest inside the root image.

### 2.1 Cross-Field Rules (AS-IS)

Enforced by the Pydantic model and runtime readers:

1.  All `models[].id` values are distinct within a manifest.
2.  All `models[].path` values are distinct within a manifest.

## 3. Compatibility (B-2, AS-IS)

Within major version `1`, readers ignore unknown fields at the top level and inside nested objects (`boot`, `root`, `models[*]`), default an absent `contract_version` to `1`, and refuse only `contract_version > 1`.

## 4. Runtime Handoff & Trial Limits (AS-IS)

*   **Legacy slot marker (`kind: "legacy"` in `data/update/state.json`):** Written by the in-place conversion tool (ADR-0044 package AB4b) on the slot holding the pre-A/B legacy installation. `silvasonic-slot rollback` relies on `kind == "legacy"` to refuse command-line rollback to that slot, because the legacy system does not ship `silvasonic-slot-confirm.service` and cannot confirm a trial; returning to a legacy slot goes through the conversion tool instead.
*   **Check 2 deadline timer (ADR-0044 §5.5):** `silvasonic-slot-deadline.timer` counts 600 s from `timers.target` (after `local-fs.target`), while `silvasonic-slot-confirm.service` counts 600 s from its own start after `silvasonic-slot-guard.service`. The limit of check 1 (120 s for a recording) counts from the same start, so it ends later than 120 s after `local-fs.target` by the time the guard took. The timer is the harder of the two limits and ends an unconfirmed trial by plain reboot if `/run/silvasonic-slot/confirmed` has not been written in time.
*   **First-boot provisioning mark (`data/update/provisioned.json`, ADR-0057 §2.6):** Separate versioned mark read by `silvasonic-slot-first-boot.service` on plain first boots, removed at step 10 once slot B commits. See [`deploy/slot/README.md`](https://github.com/kyellsen/silvasonic/blob/main/deploy/slot/README.md) for its schema, write order, and recovery rules.
