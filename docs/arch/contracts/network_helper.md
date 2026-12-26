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
*   **Strict UTF-8 & RFC 8259 JSON:** The line must be valid UTF-8 without a byte order mark (UTF-8 BOM `0xEF 0xBB 0xBF`, UTF-16BE/LE, and invalid UTF-8 bytes are all rejected) and must conform to standard RFC 8259 JSON (non-standard tokens `NaN`, `Infinity`, and `-Infinity` are rejected). Any failure answers with `unreadable.error` (`id: null`, `code: "invalid"`) and closes.
*   **Compact response encoding:** Responses are serialized as single-line UTF-8 JSON with `separators=(",", ":")` and trailing `\n`. Null optional envelope keys (`result` on error, `error` on success, `detail`/`errors` when null inside `error`) are omitted, whereas `"id": null` is always kept on `unreadable.error`.

## 3. Order of Checks (AS-IS)

Every incoming connection passes through the following checks in strict order; the first failure terminates handling:

1.  **Peer identity (`SO_PEERCRED`):** Checked immediately on `accept()`, before reading any byte. An unauthorized peer receives **no response** (connection closed immediately with 0 bytes) and logs `network_helper.peer_rejected`.
2.  **Framing, read timeout, and size limit:** Reads until `\n` with a `65536`-byte limit (LF included) and a `5.0 s` read timeout.
    *   EOF before `\n` or read timeout → closed with **no response** (0 bytes).
    *   Exceeding `65536` bytes → `unreadable.error` (`v: 1`, `id: null`, `ok: false`, `error.code: "invalid"`).
3.  **Strict UTF-8, JSON object, and canonical UUID `id`:** The line must be strict UTF-8 (no BOM, no UTF-16), decode as strict RFC 8259 JSON (no `NaN`/`Infinity`) to a JSON object (`{...}`), and carry string `id` matching `^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`. Any failure answers `unreadable.error` (`id: null`, `code: "invalid"`). From step 4 onward, the helper always echoes the request's `id` in **canonical lowercase hyphenated form** (uppercase hex digits are accepted on input and normalised to lowercase).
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

The Station API client **never** forwards `error.detail` from the helper; it emits its own problem text. `error.detail` is **informational, non-normative human-readable prose** for operator diagnostics — clients MUST match only on `error.code` and `error.errors`, while helpers SHOULD emit a short non-empty English sentence containing no secrets or request values (for example, `add_network.error.json` illustrates `"The network was not stored"` whereas the Python helper emits `"The request arguments are not valid"`). Every other envelope, result, and error field and key set is normative: a v1.0 helper MUST NOT emit undocumented extra keys. Any refusal code outside `REFUSALS[op]`, any unknown error code, any transport/timeout/EOF/size error, any `v != 1`, any mismatched `id`, or any `result` that fails the operation's response schema maps to `503 network_unavailable` (never `500`).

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
| Helper activation watch & poll interval | `0.5 s` | Internal (`_POLL_INTERVAL_S`) | Subscribes to `Device.StateChanged` before `ActivateConnection` (so transient `FAILED` (120) → `DISCONNECTED` (30) transitions are never missed) and polls monotonically until activated with IPv4, failed, or timeout |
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
*   **Atomic write & permissions:** Written to `<state_path>.tmp` opened with mode `0600`, flushed and `fsync`ed, then atomically renamed over `<state_path>` via `os.replace()`. State persistence is best-effort: if the state directory is unwritable (e.g. read-only filesystem), the helper logs `network_helper.state_save_failed` without aborting the request or skipping trial monitoring.
*   **Lifecycle:** Written when a trial starts (`outcome: "running"`, `finished_at: null`) and updated when it finishes (`outcome: "connected"` or `"rolled_back"`).
*   **Crash / kill recovery:** On startup, if `last_trial.json` exists with `outcome == "running"`, the helper inspects NetworkManager's `Checkpoints` property before announcing `READY=1`:
    *   If NetworkManager still holds an active checkpoint (quick daemon restart while the trial is in flight), the helper keeps `outcome: "running"` so the write lock stays active (preventing newly added profiles from being silently deleted by `DELETE_NEW_CONNECTIONS`), and monitors the checkpoint in the background until it commits (`connected`) or rolls back (`rolled_back` / `timeout`).
    *   If NetworkManager reports no active checkpoints, the helper resolves immediately (`connected` if the target profile is active, else `rolled_back` with `reason: "timeout"` and `finished_at: <current UTC timestamp>`) and persists atomically.
    *   If NetworkManager is unreachable on startup, the helper keeps `outcome: "running"` only while `started_at + trial_timeout_s` is still in the future, and resolves to `rolled_back` / `timeout` immediately if the timeout window has already passed.
    *   If `last_trial.json` is missing, unreadable, or corrupt JSON, `status` reports `last_trial: null` and logs `network_helper.state_load_failed`.

### 10.2 `wifi-country`

*   **AS-IS:** Stored at `<STATE_DIR>/wifi-country` as `<CC>\n` (uppercase ISO 3166-1 alpha-2) via atomic `.tmp` rename. Missing, empty, invalid, or `"00"` reads as `null`.
*   **TO-BE (ADR-0048 §2.1):** The regulatory country belongs in the operating system's regulatory setting rather than an isolated helper file; `wifi-country` is the interim AS-IS store until the station regulatory-domain wiring is completed (tracked in `docs/development/milestones/milestone_0_11_0.md`).

## 11. Compatibility (B-2)

Within major version `1`:

*   Wire requests carry `v: 1` strictly and forbid unknown fields (`additionalProperties: false`).
*   Wire responses (`*Response`, `ErrorResponse`, result models) and `last_trial.json` ignore unknown fields at every level so additive v1 minor changes remain backward-compatible.
*   The `NetworkHelperContract` wrapper validates `valid_unknown_top_level_field.json` and `valid_unknown_nested_field.json`, and all 32 golden messages in `contracts/network-helper/messages/` plus all cases in `contracts/network-helper/examples/wire_vectors.json` are language-neutral fixtures runnable by both Python and Rust implementations.

## 12. Rule Coverage Index (`wire_vectors.json`)

Every observable rule above is backed by language-neutral cases in [`wire_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/examples/wire_vectors.json):

| Rule ID | Section |
| --- | --- |
| `framing.empty_line` | §2 Empty / whitespace-only lines |
| `framing.half_line` | §2 Half-line EOF without `\n` |
| `framing.non_utf8` | §2 Strict UTF-8 (invalid bytes, UTF-8 BOM, UTF-16BE) |
| `framing.strict_json` | §2 Strict RFC 8259 JSON (no `NaN`/`Infinity`) |
| `framing.one_request_per_connection` | §2 Second line on same socket ignored |
| `framing.size_limit` | §2 Exact 64 KiB boundary (`65536` ok, `65537` rejected) |
| `framing.read_timeout` | §3 / §6 Per-connection read timeout closes with 0 bytes |
| `peer.uid_and_gid_both_required` | §8 Both UID and primary GID must match when both configured |
| `peer.comma_only_fail_closed` | §8 Comma-only allowlist fails closed |
| `order.peer_first` | §3 Peer identity checked before framing/JSON |
| `order.json_before_version` | §3 Valid JSON object + canonical UUID `id` checked before `v` |
| `order.id_canonical_lowercase` | §3 Uppercase UUID `id` accepted and echoed lowercase |
| `order.version_before_operation` | §3 `v` checked before `op` |
| `order.operation_before_parameters` | §3 `op` checked before `args` |
| `strict.version` | §3 / §5 Strict integer `v: 1` (no bool, float, string, missing) |
| `strict.types` | §5 No JSON type coercion |
| `strict.unknown_field` | §5 Unknown top-level and `args` fields rejected |
| `strict.null_guard` | §5 `null` rejected on non-password arguments |
| `strict.merge_patch` | §5 Empty merge patches rejected |
| `strict.omit_args_on_reads` | §5 Omitted `args` accepted on `status`, `scan`, `list_networks` |
| `strict.password_null_vs_absent` | §5 `password: null` clears secret; absent `password` preserves it |
| `secrets.never_in_answer_or_log` | §7 Passwords never appear in answers, errors, or logs |
| `ops.update_wifi` | §3 / §4 `update_wifi` success |
| `ops.scan` | §3 / §4 `scan` success |
| `ops.list_networks` | §3 / §4 `list_networks` success |
| `ops.add_network` | §3 / §4 `add_network` success |
| `ops.update_network` | §3 / §4 `update_network` success |
| `ops.remove_network` | §3 / §4 `remove_network` success |
| `ops.connect` | §3 / §4 `connect` success |
| `error.field_mapping` | §4.2 Every per-field validation code |
| `error.last_uplink` | §4.1 `last_uplink` refusal on `update_wifi` and `remove_network` |
| `error.trial_running` | §4.1 `trial_running` refusal during active trial |
| `error.not_found` | §4.1 `not_found` refusal for unknown and non-Wi-Fi profiles |
| `error.networkmanager_unavailable` | §4.1 `networkmanager_unavailable` when NM is absent |
| `error.internal` | §4.1 `internal` when scan fails |
| `operator.exit_codes` | §9 Exit code `1` on unknown user / unknown socket group |
| `operator.socket_hardening` | §8 Non-socket file or symlink at socket path left intact, exit `1` |
| `operator.readiness_and_mode` | §8 / §9 `READY=1`, `0660`, `STOPPING=1`, exit `0`, unlink |
| `operator.last_trial_recovery` | §10.1 Orphaned `running` trial recovered atomically (`0600`) |
| `operator.corrupt_last_trial` | §10.1 Corrupt `last_trial.json` reports `last_trial: null` |
| `operator.wifi_country` | §10.2 `00` reads as `null`; `update_wifi(country)` persists `<CC>\n` |
