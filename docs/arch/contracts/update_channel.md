# Contract: `update-channel`

> **Status:** Normative (**AS-IS**) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.update_channel.UpdateChannelPayload`
> **JSON Schema:** [`contracts/update-channel/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/update-channel/schema.json)
> **Authority:** [ADR-0044](../../adr/0044-rollout-and-updates.md) (§6), [ADR-0042](../../adr/0042-native-units-rust-first.md) (B-2)

## 1. Purpose (AS-IS)

A signed channel file published at `v1/<platform>/<channel>.json` tells stations which signed slot bundle is currently offered on `<channel>` for `<platform>` and which stations qualify for the active rollout wave.

The static file host is untrusted (ADR-0044 §6 D1). To prevent manifest/signature skew across caches or partial uploads, each channel file is a single UTF-8 JSON **envelope** (`UpdateChannelEnvelope`, D2):

```json
{
  "payload": "<standard base64 of the exact signed UTF-8 payload bytes>",
  "signature": "<standard base64 of the detached DER CMS signature over those bytes>"
}
```

The detached CMS signature is created and verified with the exact same `openssl cms` calls used for [`slot-bundle`](slot_bundle.md) (`-sign -binary -nosmimecap -md sha256 -outform DER` and `-verify -binary -inform DER … -no-CApath -no-CAstore -purpose any`). Readers decode `payload` from base64, verify `signature` over the exact decoded bytes against the station keyring, and only then parse the bytes as UTF-8 JSON conforming to `UpdateChannelPayload`.

## 2. Document Structure & Field Semantics (AS-IS)

Top-level signed payload (`UpdateChannelPayload`):

*   **`contract_version`** (optional integer `>= 1`, default `1`): Major version of the contract. Readers refuse only `contract_version > 1`.
*   **`kind`** (required string, const `"silvasonic-update-channel"`): Document type discriminator (D3). Prevents a signed `slot-bundle` manifest (which verifies against the same CA with `-purpose any`) from being accepted as a channel payload.
*   **`platform`** (required string matching `^[a-z0-9]+(?:[-_][a-z0-9]+)+$`): Hardware platform identifier (e.g. `"rpi5-arm64"`). Readers MUST check that it matches the requested platform directory.
*   **`channel`** (required string matching `^[a-z0-9-]{1,40}$`): Channel name (e.g. `"beta"`, `"stable"`). Readers MUST check that it matches the requested channel file so one channel cannot be substituted for another.
*   **`sequence`** (required integer from `1` to `9007199254740991`, the largest every JSON reader holds exactly): Strictly increasing publication counter per channel (D4). Readers persist the highest accepted `sequence` per channel and refuse any lower value (anti-replay).
*   **`published_at`** (required UTC RFC 3339 timestamp): Publication timestamp of this channel revision.
*   **`expires_at`** (required UTC RFC 3339 timestamp): Expiry timestamp strictly after `published_at` (default 180 days from publication, D4). An expired channel means "no update" on a station and is reported, never an error that disrupts recording.
*   **`release`** (required SemVer 2.0.0 string): Release identifier of the offered slot bundle (e.g. `"0.14.0+a1b2c3d4"`).
*   **`schema_head`** (required integer `>= 1`): SQLite `PRAGMA user_version` schema head shipped by the offered bundle.
*   **`bundle`** (`UpdateChannelBundle`, required):
    *   `path` (required relative POSIX path, 1–512 chars): Path relative to `v1/<platform>/` — no leading slash, no `.` or `..` segments, no URI scheme, no empty segments (e.g. `"bundles/silvasonic-0.14.0+a1b2c3d4-rpi5-arm64-abcdef012345.slot.tar"`).
    *   `size_bytes` (required integer `>= 1`): Exact byte size of the `.slot.tar` bundle file.
    *   `sha256` (required 64 lowercase hex digits): SHA-256 digest of the whole `.slot.tar` bundle file.
*   **`rollout`** (`UpdateChannelRollout`, required):
    *   `groups` (array of strings matching `STATION_GROUP_PATTERN` `^[a-z0-9-]{1,40}$`, default `[]`): Station groups receiving the release immediately while not paused.
    *   `percent` (required integer `0..100`): Percentage of all other stations admitted into the wave.
    *   `paused` (boolean, default `false`): When `true`, halts rollout for every station including listed groups.
*   **`notes`** (optional object or `null`, default `null`): Short localized release notes mapping BCP-47-like language tags (`^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$`) to non-empty strings of at most 500 characters.

### 2.1 Cross-Field Rules (AS-IS)

Enforced by `UpdateChannelPayload` and `scripts/update_channel.py` (**AS-IS**), and by future station readers (**TO-BE**):

1.  `expires_at` MUST be strictly greater than `published_at` (`expires_at > published_at`).
2.  `rollout.groups` entries are distinct.

## 3. Rollout Wave Rule & Test Vectors (AS-IS)

The wave rule (ADR-0044 §6 D5) is defined as one pure function in `silvasonic.core.schemas.update_channel` (`rollout_bucket` and `station_in_wave`):

1.  If `rollout.paused` is `true`, the station is **not** in the wave.
2.  Otherwise, if the station's configured group (`SILVASONIC_UPDATE_GROUP`) is listed in `rollout.groups`, the station **is** in the wave.
3.  Otherwise, compute the bucket `0..99`:
    ```text
    input  = UTF-8(canonical_lowercase_uuid_with_hyphens + "\n" + release)
    bucket = uint64_big_endian(SHA-256(input)[0:8]) % 100
    ```
    where `release` is the exact `release` string from the payload (including any `+build` suffix). The station is in the wave if and only if `bucket < rollout.percent`.

Because admission uses `< rollout.percent` on a fixed bucket per `(station_id, release)`, every station admitted at `10` stays admitted when `percent` rises to `50`. In a small fleet the two sets can be the same.

Cross-language test vectors (including releases with `+` build suffixes and boundary cases for `percent = 0, 1, 99, 100`, `groups`, and `paused`) live in [`contracts/update-channel/examples/rollout_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/update-channel/examples/rollout_vectors.json). Every stdlib and Rust reader MUST pass these vectors verbatim.

## 4. Compatibility (B-2, AS-IS)

Within major version `1`, readers ignore unknown fields at the top level and inside nested objects (`bundle`, `rollout`), default an absent `contract_version` to `1`, and refuse only `contract_version > 1`.
