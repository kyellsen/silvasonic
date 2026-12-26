# Contract: `network-helper`

> **Status:** Normative (**AS-IS** wire protocol, framing, peer auth, D-Bus safety rules, and `last_trial.json` persistence) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.network.NetworkHelperContract` (with all eight `*Request` / `*Args` / `*Response` models, `ErrorResponse`, `HelperError`, `HelperFieldError`, and `WifiTrial`)
> **JSON Schema:** [`contracts/network-helper/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/schema.json)
> **Golden Messages:** [`contracts/network-helper/messages/`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/messages/) (32 canonical fixtures)
> **Wire & Client Cases:** [`contracts/network-helper/examples/wire_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/examples/wire_vectors.json)
> **Authority:** [ADR-0048](../../adr/0048-network-setup-wifi.md), [ADR-0042](../../adr/0042-native-units-rust-first.md) (§2.2, §2.4, §2.10, B-2), [ADR-0059](../../adr/0059-station-services-to-rust.md) (§2.1)

## 1. Purpose

**AS-IS:** The network helper is the single privileged host daemon that talks to NetworkManager over the system D-Bus to read station uplink state, scan for Wi-Fi networks, manage Wi-Fi client profiles, toggle the Wi-Fi radio, persist the regulatory country, and run checkpoint-guarded connection trials. The Station API is its sole client over a local Unix domain socket.

This contract defines the complete process boundary — wire schema, framing, check order, error mapping, strictness, secret hygiene, socket hardening, environment variables, exit codes, readiness signalling, and on-disk state files — so any implementation (Python today, Rust in ADR-0059 step 1) is drop-in interchangeable without touching the Station API.

## 2. Transport & Framing (AS-IS)

*   **Transport:** Stream Unix domain socket (`AF_UNIX`, `SOCK_STREAM`).
*   **One request per connection:** The client opens a connection, writes one UTF-8 JSON object terminated by LF (`\n`, `0x0a`), reads one compact UTF-8 JSON object terminated by LF (`\n`), and the helper closes the connection immediately after writing and draining the response.
*   **Maximum message size (`MAX_MESSAGE_BYTES = 65536` bytes, 64 KiB, LF included):**
    *   A request of up to and including `65536` bytes (at most `65535` payload bytes plus `\n`) is accepted.
    *   A request exceeding `65536` bytes (more than `65535` bytes before `\n`, or `65537+` bytes total) is rejected with `unreadable.error` (`{"v":1,"id":null,"ok":false,"error":{"code":"invalid","detail":"The request is not a JSON object with an id"}}\n`) and the connection is closed.
    *   The Station API client refuses to send any encoded request larger than `65536` bytes before touching the socket (`422 validation_failed`), and treats any response larger than `65536` bytes as `503 network_unavailable`.
*   **Second line on the same connection:** Ignored. The helper reads exactly one line, writes one response line, and closes the connection; any second line written on the same socket is never parsed or executed.
*   **Half line (EOF before `\n`):** The helper closes the connection with **no response** (0 bytes).
*   **Empty or whitespace-only line (`\n`, `"   \n"`):** Fails JSON decoding; the helper answers with `unreadable.error` (`id: null`, `code: "invalid"`) and closes.
*   **Bytes that are not valid UTF-8:** Fails UTF-8/JSON decoding; the helper answers with `unreadable.error` (`id: null`, `code: "invalid"`) and closes.
*   **Compact response encoding:** Responses are serialized as single-line UTF-8 JSON with `separators=(",", ":")` and trailing `\n`. Null optional envelope keys (`result` on error, `error` on success, `detail`/`errors` when null inside `error`) are omitted, whereas `"id": null` is always kept on `unreadable.error`.

## 3. Order of Checks (AS-IS)

Every incoming connection passes through the following checks in strict order; the first failure terminates handling:

1.  **Peer identity (`SO_PEERCRED`):** Checked immediately on `accept()`, before reading any byte. An unauthorized peer receives **no response** (connection closed immediately with 0 bytes) and logs `network_helper.peer_rejected`.
2.  **Framing, read timeout, and size limit:** Reads until `\n` with a `65536`-byte limit (LF included) and a `5.0 s` read timeout.
    *   EOF before `\n` or read timeout → closed with **no response** (0 bytes).
    *   Exceeding `65536` bytes → `unreadable.error` (`v: 1`, `id: null`, `ok: false`, `error.code: "invalid"`).
3.  **UTF-8, JSON object, and canonical UUID `id`:** The line must be valid UTF-8, decode to a JSON object (`{...}`), and carry string `id` matching `^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`. Any failure answers `unreadable.error` (`id: null`, `code: "invalid"`). From step 4 onward, the helper always echoes the request's `id`.
4.  **Protocol version (`v`):** `v` must be the exact JSON integer `1` (never omitted, `null`, boolean `true`/`false`, float `1.0`, string `"1"`, or any integer other than `1`). Failure answers `unsupported_version` with the echoed `id`.
5.  **Operation (`op`):** `op` must be a string in the closed set `{status, update_wifi, scan, list_networks, add_network, update_network, remove_network, connect}`. Failure answers `unsupported_operation` with the echoed `id`.
6.  **Strict parameter and envelope validation:** Validates the full request against the operation's strict schema (`extra="forbid"` on request envelope and `args`, strict JSON types, null guards, non-empty merge patches, numeric bounds, UTF-8 SSID byte length, ISO 3166-1 alpha-2 country, WPA2/WPA3 passphrase rules). Failure answers `invalid` with `error.errors: [{field, code}]` and never echoes any input value.
7.  **Domain and NetworkManager execution:**
    *   Write operations (`update_wifi`, `add_network`, `update_network`, `remove_network`, `connect`) serialize under a write lock and reject with `trial_running` while a connection trial is active. Read operations (`status`, `scan`, `list_networks`) execute concurrently even while a trial runs.
    *   Profile operations (`update_network`, `remove_network`, `connect`) verify the target UUID exists and is a Wi-Fi client (`802-11-wireless`, mode `infrastructure` or unset) profile; Ethernet, VPN, bridge, setup AP (`mode=ap`), and unknown UUIDs are rejected with `not_found`.
    *   Destructive uplink changes (`update_wifi` with `enabled: false`, `remove_network` on the active Wi-Fi profile) are rejected with `last_uplink` when Wi-Fi carries the uplink, Ethernet is not up, and `confirm` is `false`.

## 4. Error Codes & Field Mapping (AS-IS)

### 4.1 Wire Error Codes

| Wire `error.code` | Kind | Operations that may emit it | Station API Client Mapping |
| --- | --- | --- | --- |
| `last_uplink` | Refusal | `update_wifi`, `remove_network` | `409 last_uplink` |
| `trial_running` | Refusal | `update_wifi`, `add_network`, `update_network`, `remove_network`, `connect` | `409 conflict` |
| `not_found` | Refusal | `update_network`, `remove_network`, `connect` | `404 not_found` |
| `invalid` | Refusal / Envelope | `update_wifi`, `add_network`, `update_network` (and unreadable requests with `id: null`) | `422 validation_failed` (only for ops in `REFUSALS`; `503` otherwise) |
| `networkmanager_unavailable` | Failure | Any | `503 network_unavailable` |
| `unsupported_version` | Failure | Any | `503 network_unavailable` |
| `unsupported_operation` | Failure | Any | `503 network_unavailable` |
| `internal` | Failure | Any | `503 network_unavailable` |

The Station API client **never** forwards `error.detail` from the helper; it emits its own problem text. Any refusal code outside `REFUSALS[op]`, any unknown error code, any transport/timeout/EOF/size error, any `v != 1`, any mismatched `id`, or any `result` that fails the operation's response schema maps to `503 network_unavailable` (never `500`).

### 4.2 Field Validation Codes (`error.errors`)

When `error.code == "invalid"` on a request with a readable `id`, `error.errors` is a list of `{"field": "<name>", "code": "<code>"}` objects (never containing values):

| Fault | `field` | `code` |
| --- | --- | --- |
| Missing required field (e.g. `ssid`, `network_id`, `args` on ops requiring args) | Field name (or `"args"`) | `required` |
| Empty merge patch (`update_wifi` without `enabled`/`country`; `update_network` without `password`/`hidden`/`priority`) | `"args"` | `required` |
| String below minimum length (`ssid == ""`, password `< 8` chars) | Field name | `too_short` |
| String above maximum length (`ssid > 32` UTF-8 bytes, password `> 64` chars) | Field name | `too_long` |
| Integer outside bounds (`priority < -999` or `> 999`) | Field name | `out_of_range` |
| Unknown field on request envelope or `args` | The unknown key name | `not_allowed` |
| `null` on any argument other than `password` | Field name | `not_allowed` |
| Wrong JSON type (e.g. string for int, int for bool, float for int, int for password) | Field name | `invalid_type` |
| Format mismatch (`country` not `^[A-Z]{2}$`, 64-char password with non-hex, password with non-printable ASCII) | Field name | `invalid_format` |
| Non-object `args` (e.g. `args: []`) or any other validation failure | `"args"` or field name | `invalid` |

The Station API client maps `network_id` and `confirm` to bare parameter names and every other `field` to an RFC 6901 JSON Pointer (`/<escaped>`), collapsing any unrecognised per-field code to `"invalid"`.

## 5. Strict Value & Type Rules (AS-IS)

*   **No coercion on requests or response envelopes:**
    *   Integers reject strings (`"10"`), floats (`1.0`), and booleans (`true`).
    *   Booleans reject integers (`1`, `0`) and strings (`"true"`, `"yes"`, `"false"`).
    *   Strings reject numbers and booleans.
    *   `id` must be a canonical 36-character hyphenated UUID; 32-char hex without hyphens is rejected.
*   **Unknown fields (asymmetric by design, ADR-0048 & B-2):**
    *   **Requests** (`*Request`, `*Args`) set `additionalProperties: false` (`extra="forbid"`): the helper refuses any unknown field with `not_allowed` so an unrecognised safety flag or parameter is never silently ignored.
    *   **Responses** (`*Response`, `ErrorResponse`, all result models) and **`last_trial.json`** (`WifiTrial`) ignore unknown fields at every level within major version `1` (B-2).
*   **Null vs absent arguments:**
    *   Only `password` (in `add_network` and `update_network`) accepts `null` (meaning an open network).
    *   In `update_network`, absent `password` preserves the stored password; `"password": null` removes Wi-Fi security and makes the network open.
    *   Optional arguments left unset by the client are omitted from the JSON object rather than sent as `null`.
    *   On `status`, `scan`, and `list_networks`, omitting `"args"` is accepted as `{}`.
*   **Domain value rules:**
    *   `ssid`: 1 to 32 UTF-8 bytes on input; non-UTF-8 bytes from NetworkManager are decoded with U+FFFD replacement; access points with empty SSID are omitted from `scan`.
    *   `password`: either 8..63 printable ASCII characters (`0x20`–`0x7E`) or exactly 64 hexadecimal digits (`[0-9a-fA-F]{64}`).
    *   `country`: `^[A-Z]{2}$`; unset or kernel `"00"` is reported as `null`.
    *   `priority`: integer in `[-999, 999]`; `list_networks` returns Wi-Fi client profiles ordered by priority descending, then most recent timestamp descending.
    *   `scan` deduplicates access points by SSID keeping the strongest signal and sorts by `signal_percent` descending.

## 6. Time Limits (AS-IS)

| Limit | Default | Configurable via | Behaviour on expiry |
| --- | --- | --- | --- |
| Helper request read timeout | `5.0 s` | Internal (`DEFAULT_READ_TIMEOUT_S`) | Closes connection with no response |
| Connection trial rollback timeout | `90 s` | `SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S` | NetworkManager rolls back checkpoint autonomously (even if helper died); helper records `outcome: "rolled_back", reason: "timeout"` |
| Helper activation poll interval | `0.5 s` | Internal (`_POLL_INTERVAL_S`) | Polls Wi-Fi device state monotonically until activated with IPv4, failed, or timeout |
| Station API client timeout (normal ops) | `10.0 s` | `NetworkHelper(timeout_s=...)` | Client raises `503 network_unavailable` |
| Station API client timeout (`scan`) | `20.0 s` | `NetworkHelper(scan_timeout_s=...)` | Client raises `503 network_unavailable` |

## 7. Secret Hygiene — Passwords (AS-IS)

A Wi-Fi password exists in plain text **only**:

1.  In the single request line on the Unix socket (`add_network`, `update_network`).
2.  In the D-Bus `a{sa{sv}}` dictionary passed to NetworkManager's `Settings.AddConnection` or `Settings.Connection.Update` (`802-11-wireless-security.psk` with `psk-flags = 0`).

A password **MUST NEVER** appear in:

*   any socket response (profiles report `has_password: true`),
*   any validation or runtime error message, `detail`, or `errors` entry (nor its actual length),
*   helper or Station API stdout/stderr logs,
*   `last_trial.json` or `wifi-country`,
*   any process argument list (`/proc/<pid>/cmdline`).

## 8. Socket Ownership, Mode & Peer Authentication (AS-IS)

*   **Default path:** `/run/silvasonic-network-helper/network-helper.sock`.
*   **Mode:** Bound under a process `umask` matching `SILVASONIC_NETWORK_HELPER_SOCKET_MODE` (default `0660`), restoring the previous `umask` immediately; the helper never calls `chmod` on the socket or parent directory.
*   **Group:** When `SILVASONIC_NETWORK_HELPER_SOCKET_GROUP` is set (group name or numeric GID), the helper resolves it before binding and calls `chown(path, -1, gid, follow_symlinks=False)` (`lchown`) after bind and before `listen()` / `READY=1`.
*   **Parent directory hardening:**
    *   Running as `root` (`euid == 0`): the immediate parent must already exist as a real directory (not a symlink), owned by `uid 0`, and not group- or world-writable (`mode & 0o022 == 0`). Missing, symlink, non-root, or group/world-writable parents abort startup with exit `1` without creating or modifying anything.
    *   Running unprivileged: an existing parent must be a real directory owned by `euid`; a missing parent is created only beneath an existing real directory owned by `euid`.
    *   An existing file at the socket path is unlinked only if `S_ISSOCK`; any regular file, directory, or symlink aborts startup with exit `1` untouched.
*   **Peer authentication (`SO_PEERCRED`):**
    *   Reads kernel `(pid, uid, gid)` from `SO_PEERCRED` on every accepted connection.
    *   If `ALLOWED_USERS`, `ALLOWED_UIDS`, and `ALLOWED_GIDS` are all unset/blank, only the helper's own UID (`os.getuid()`) is permitted.
    *   `ALLOWED_USERS` usernames are resolved via `pwd.getpwnam` at startup and unioned into the allowed UID set; any unknown username aborts startup with exit `1` before binding the socket.
    *   When both UID and GID allowlists are configured, a peer must satisfy **both** (Linux `SO_PEERCRED` reports primary GID only, not supplementary groups).
    *   Comma-only strings in `ALLOWED_UIDS` / `ALLOWED_GIDS` (e.g. `" , "`) produce an empty allowlist (fail-closed, rejecting all peers).

## 9. Environment Variables, Readiness & Exit Codes (AS-IS)

| Variable | Default | Semantics |
| --- | --- | --- |
| `SILVASONIC_NETWORK_HELPER_SOCKET` | `/run/silvasonic-network-helper/network-helper.sock` | Unix domain socket path |
| `SILVASONIC_NETWORK_HELPER_SOCKET_MODE` | `0660` | Octal permission mode applied via `umask` at `bind()` |
| `SILVASONIC_NETWORK_HELPER_SOCKET_GROUP` | Unset | Group name or numeric GID for `lchown` before `listen()` |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_USERS` | Unset | Comma-separated usernames resolved via `pwd.getpwnam` and unioned with `ALLOWED_UIDS` |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS` | Unset | Comma-separated numeric UIDs permitted by `SO_PEERCRED` |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS` | Unset | Comma-separated primary GIDs permitted by `SO_PEERCRED` |
| `SILVASONIC_NETWORK_HELPER_STATE_DIR` | `<SILVASONIC_DATA_ROOT>/network-helper` or `/var/lib/silvasonic/network-helper` | Writable directory for `last_trial.json` (default) and `wifi-country` |
| `SILVASONIC_NETWORK_HELPER_STATE_PATH` | `<STATE_DIR>/last_trial.json` | Explicit file path for persisted `WifiTrial` state |
| `SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S` | `90` | Integer seconds for NetworkManager checkpoint rollback timeout |
| `SILVASONIC_DEVELOPMENT_MODE` | `True` | Set `false` in production units for pure structured JSON lines on stdout (`service: "network-helper"`) |
| `NOTIFY_SOCKET` | Unset | systemd `sd_notify` datagram socket path (no-op when unset/blank) |
| `DBUS_SYSTEM_BUS_ADDRESS` | System bus default | Standard D-Bus address read by the system D-Bus client (used by tests for private bus isolation) |

*   **Readiness signal (`sd_notify`):** Emits `READY=1` to `NOTIFY_SOCKET` strictly **after** socket bind, `lchown`, and `listen()` succeed. Emits `STOPPING=1` on `SIGTERM`/`SIGINT` strictly **before** closing and unlinking the socket.
*   **Exit codes:**
    *   `0`: Clean shutdown after `SIGTERM` or `SIGINT` (socket unlinked, in-flight handlers and trial monitor cancelled cleanly).
    *   `1`: Configuration or socket setup failure (unknown allowed user, unknown socket group, hardened parent failure, non-socket at socket path). Emits a structured error log event and exits without binding the socket or sending `READY=1`.

## 10. On-Disk State Files (AS-IS)

### 10.1 `last_trial.json`

*   **Schema:** `#/$defs/WifiTrial` in `contracts/network-helper/schema.json` (contains `network_id`, `replaces_network_id`, `ssid`, `outcome`, `reason`, `started_at`, `finished_at` — never any password).
*   **Atomic write & permissions:** Written to `<state_path>.tmp` opened with mode `0600`, flushed and `fsync`ed, then atomically renamed over `<state_path>` via `os.replace()`.
*   **Lifecycle:** Written when a trial starts (`outcome: "running"`, `finished_at: null`) and updated when it finishes (`outcome: "connected"` or `"rolled_back"`).
*   **Crash / kill recovery:** On startup, if `last_trial.json` exists with `outcome == "running"`, the helper converts it to `outcome: "rolled_back"`, `reason: "timeout"`, `finished_at: <current UTC timestamp>` and persists it atomically so a killed daemon never stays stuck in `trial_running`. If `last_trial.json` is missing, unreadable, or corrupt JSON, `status` reports `last_trial: null` and logs `network_helper.state_load_failed`.

### 10.2 `wifi-country`

*   Stored at `<STATE_DIR>/wifi-country` as `<CC>\n` (uppercase ISO 3166-1 alpha-2) via atomic `.tmp` rename. Missing, empty, invalid, or `"00"` reads as `null`.

## 11. Compatibility (B-2)

Within major version `1`:

*   Wire requests carry `v: 1` strictly and forbid unknown fields (`additionalProperties: false`).
*   Wire responses (`*Response`, `ErrorResponse`, result models) and `last_trial.json` ignore unknown fields at every level so additive v1 minor changes remain backward-compatible.
*   The `NetworkHelperContract` wrapper validates `valid_unknown_top_level_field.json` and `valid_unknown_nested_field.json`, and all 32 golden messages in `contracts/network-helper/messages/` plus all cases in `contracts/network-helper/examples/wire_vectors.json` are language-neutral fixtures runnable by both Python and Rust implementations.
