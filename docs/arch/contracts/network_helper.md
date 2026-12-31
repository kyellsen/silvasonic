# Contract: `network-helper`

> **Status:** Normative (**AS-IS** wire protocol, framing, peer auth, D-Bus safety rules, and `last_trial.json` persistence) · **Version:** `1.0.0`
> **Source Model:** `silvasonic.core.schemas.network.NetworkHelperContract` (with all eight `*Request` / `*Args` / `*Response` models, `ErrorResponse`, `HelperError`, `HelperFieldError`, and `WifiTrial`)
> **JSON Schema:** [`contracts/network-helper/schema.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/schema.json)
> **Golden Messages:** [`contracts/network-helper/messages/`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/messages/) (32 canonical fixtures)
> **Wire & Client Cases:** [`contracts/network-helper/examples/wire_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/examples/wire_vectors.json)
> **Authority:** [ADR-0048](../../adr/0048-network-setup-wifi.md), [ADR-0042](../../adr/0042-native-units-rust-first.md) (§2.2, §2.4, §2.10, B-2), [ADR-0059](../../adr/0059-station-services-to-rust.md) (§2.1)

## 1. Purpose

**AS-IS:** The network helper is the single privileged host daemon that talks to NetworkManager over the system D-Bus to read station uplink state, scan for Wi-Fi networks, manage Wi-Fi client profiles, toggle the Wi-Fi radio, persist the regulatory country, and run checkpoint-guarded connection trials. The Station API is its sole client over a local Unix domain socket.

This contract defines the complete process boundary — wire schema, framing, check order, error mapping, strictness, secret hygiene, socket hardening, environment variables, exit codes, readiness signalling, and on-disk state files — so implementations are drop-in interchangeable without touching the Station API. Two implementations exist and pass the black-box integration suite (`services/network-helper/tests/integration/`): the Python implementation (`services/network-helper`) and the Rust implementation (`crates/silvasonic-network-helper`, [ADR-0059](../../adr/0059-station-services-to-rust.md) step 1). Stage 2 stations run the Rust binary (`/opt/silvasonic/current/bin/silvasonic-network-helper`, off by default behind `/etc/silvasonic/network-helper.enabled`); the Python implementation stays in the repository and in the Stage 2 release's venv for one more release (started by no Stage 2 station unit, kept for comparison and as the judge in the suites) and is removed in the release after the one that proves the exchange on a station (**TO-BE**).

## 2. Transport & Framing (AS-IS)

*   **Transport:** Stream Unix domain socket (`AF_UNIX`, `SOCK_STREAM`). [rule: `operator.readiness_and_mode`]
*   **One request per connection:** The client opens a connection, writes one UTF-8 JSON object terminated by LF (`\n`, `0x0a`), reads one compact UTF-8 JSON object terminated by LF (`\n`), and the helper closes the connection immediately after writing and draining the response. [rule: `framing.one_request_per_connection`]
*   **Maximum message size (`MAX_MESSAGE_BYTES = 65536` bytes, 64 KiB, LF included):** [rule: `framing.size_limit`, `framing.max_response_and_errors_limit`, `framing.oversized_success_fallback`]
    *   A request of up to and including `65536` bytes (at most `65535` payload bytes plus `\n`) is accepted.
    *   A request exceeding `65536` bytes (more than `65535` bytes before `\n`, or `65537+` bytes total) is rejected with `unreadable.error` (`{"v":1,"id":null,"ok":false,"error":{"code":"invalid","detail":"The request is not a JSON object with an id"}}\n`) and the connection is closed.
    *   A helper response NEVER exceeds `65536` bytes (LF included), and validation `error.errors` contains at most `20` entries (`MAX_FIELD_ERRORS = 20`); if an error response would still exceed `65536` bytes, `errors` is dropped, and any other oversized response (such as an oversized `list_networks` result) falls back to a compact `internal` error envelope (`<= 65536` bytes).
    *   The Station API client refuses to send any encoded request larger than `65536` bytes before touching the socket (`422 validation_failed`), and treats any response larger than `65536` bytes as `503 network_unavailable`.
*   **Second line on the same connection:** Ignored. The helper reads exactly one line, writes one response line, and closes the connection; any second line written on the same socket is never parsed or executed. [rule: `framing.one_request_per_connection`]
*   **Half line (EOF before `\n`):** The helper closes the connection with **no response** (0 bytes). [rule: `framing.half_line`]
*   **Empty or whitespace-only line (`\n`, `"   \n"`):** Fails JSON decoding; the helper answers with `unreadable.error` (`id: null`, `code: "invalid"`) and closes. [rule: `framing.empty_line`]
*   **Strict UTF-8 & RFC 8259 JSON:** The line must be valid UTF-8 without a byte order mark (UTF-8 BOM `0xEF 0xBB 0xBF`, UTF-16BE/LE, and invalid UTF-8 bytes are all rejected) and must conform to standard RFC 8259 JSON (non-standard tokens `NaN`, `Infinity`, and `-Infinity`, duplicate JSON object keys such as `{"v":2,"v":1,...}`, escaped lone surrogates such as `"\ud800"` in any key or value, and excessively nested inputs that exceed parser recursion limits are rejected; a program chooses its own limit, at least 32 levels where no request needs more than three, and whether the refusal of a deeper one still echoes a readable `id` is left open). Any failure answers with `unreadable.error` (`id: null`, `code: "invalid"`) and closes without logging a traceback. [rule: `framing.non_utf8`, `framing.strict_json`]
*   **Compact response encoding:** Responses are serialized as single-line UTF-8 JSON with `separators=(",", ":")` and trailing `\n`. Null optional envelope keys (`result` on error, `error` on success, `detail`/`errors` when null inside `error`) are omitted, whereas `"id": null` is always kept on `unreadable.error`. [rule: `framing.empty_line`, `ops.remove_network`]

## 3. Order of Checks (AS-IS)

Every incoming connection passes through the following checks in strict order; the first failure terminates handling:

1.  **Peer identity (`SO_PEERCRED`):** Checked immediately on `accept()`, before reading any byte. An unauthorized peer receives **no response** (connection closed immediately with 0 bytes) and logs `network_helper.peer_rejected`. [rule: `order.peer_first`]
2.  **Framing, read timeout, and size limit:** Reads until `\n` with a `65536`-byte limit (LF included) and a `5.0 s` read timeout. EOF before `\n` or read timeout closes with **no response** (0 bytes); exceeding `65536` bytes answers `unreadable.error` (`v: 1`, `id: null`, `ok: false`, `error.code: "invalid"`). [rule: `framing.half_line`, `framing.read_timeout`, `framing.size_limit`]
3.  **Strict UTF-8, JSON object, and canonical UUID `id`:** The line must be strict UTF-8 (no BOM, no UTF-16), decode as strict RFC 8259 JSON (no `NaN`/`Infinity`) to a JSON object (`{...}`), and carry string `id` matching `^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`. Any failure answers `unreadable.error` (`id: null`, `code: "invalid"`). From step 4 onward, the helper always echoes the request's `id` in **canonical lowercase hyphenated form** (uppercase hex digits are accepted on input and normalised to lowercase). [rule: `order.json_before_version`, `order.id_canonical_lowercase`]
4.  **Protocol version (`v`):** `v` must be the exact JSON integer `1` (never omitted, `null`, boolean `true`/`false`, float `1.0`, string `"1"`, or any integer other than `1`). Failure answers `unsupported_version` with the echoed `id`. [rule: `order.version_before_operation`, `strict.version`]
5.  **Operation (`op`):** `op` must be a string in the closed set `{status, update_wifi, scan, list_networks, add_network, update_network, remove_network, connect}`. Failure answers `unsupported_operation` with the echoed `id`. [rule: `order.operation_before_parameters`]
6.  **Strict parameter and envelope validation:** Validates the full request against the operation's strict schema (`extra="forbid"` on request envelope and `args`, strict JSON types, null guards, non-empty merge patches, numeric bounds, UTF-8 SSID byte length, ISO 3166-1 alpha-2 country, WPA2/WPA3 passphrase rules). Failure answers `invalid` with `error.errors: [{field, code}]` and never echoes any input value. [rule: `error.field_mapping`, `strict.types`, `strict.unknown_field`, `strict.null_guard`, `strict.merge_patch`]
7.  **Domain and NetworkManager execution:** [rule: `ops.update_wifi`, `ops.scan`, `ops.list_networks`, `ops.add_network`, `ops.update_network`, `ops.remove_network`, `ops.connect`, `ops.reads_during_trial`, `ops.confirm_last_uplink`, `error.trial_running`, `error.not_found`, `error.last_uplink`, `error.networkmanager_unavailable`, `error.internal`]
    *   Write operations (`update_wifi`, `add_network`, `update_network`, `remove_network`, `connect`) serialize under a write lock and reject with `trial_running` while a connection trial is active. Read operations (`status`, `scan`, `list_networks`) execute concurrently even while a trial runs.
    *   Profile operations (`update_network`, `remove_network`, `connect`) verify the target UUID exists and is a Wi-Fi client (`802-11-wireless`, mode `infrastructure` or unset) profile; Ethernet, VPN, bridge, setup AP (`mode=ap`), and unknown UUIDs are rejected with `not_found`.
    *   Destructive uplink changes (`update_wifi` with `enabled: false`, `remove_network` on a Wi-Fi profile that is activated or activating) are rejected with `last_uplink` whenever Wi-Fi is connected or being connected (`ActiveConnection.State` `1` `ACTIVATING` or `2` `ACTIVATED`, also while Wi-Fi has no default route), Ethernet is not up, and `confirm` is `false`; a refused write makes no partial change (for example, `update_wifi` with both `enabled: false` and `country` leaves `wifi-country` untouched); setting `confirm: true` or having an active Ethernet link lifts the guard.

## 4. Error Codes & Field Mapping (AS-IS)

### 4.1 Wire Error Codes

| Wire `error.code` | Kind | Operations that may emit it | Station API Client Mapping | Rule |
| --- | --- | --- | --- | --- |
| `last_uplink` | Refusal | `update_wifi`, `remove_network` | `409 last_uplink` | `error.last_uplink` |
| `trial_running` | Refusal | `update_wifi`, `add_network`, `update_network`, `remove_network`, `connect` | `409 conflict` | `error.trial_running` |
| `not_found` | Refusal | `update_network`, `remove_network`, `connect` | `404 not_found` | `error.not_found` |
| `invalid` | Refusal / Envelope | Any (invalid envelope/arguments; unreadable requests with `id: null`) | `422 validation_failed` for ops in `REFUSALS` (`update_wifi`, `add_network`, `update_network`); `503` otherwise | `error.field_mapping` |
| `networkmanager_unavailable` | Failure | Any | `503 network_unavailable` | `error.networkmanager_unavailable` |
| `unsupported_version` | Failure | Any | `503 network_unavailable` | `strict.version` |
| `unsupported_operation` | Failure | Any | `503 network_unavailable` | `order.operation_before_parameters` |
| `internal` | Failure | Any | `503 network_unavailable` | `error.internal` |

The Station API client **never** forwards `error.detail` from the helper; it emits its own problem text. `error.detail` is **informational, non-normative human-readable prose** for operator diagnostics — clients MUST match only on `error.code` and `error.errors`, while helpers SHOULD emit a short non-empty English sentence containing no secrets or request values (for example, `add_network.error.json` illustrates `"The network was not stored"` whereas the Python helper emits `"The request arguments are not valid"`). Every other envelope, result, and error field and key set is normative: a v1.0 helper MUST NOT emit undocumented extra keys. Any refusal code outside `REFUSALS[op]`, any unknown error code, any transport/timeout/EOF/size error, any `v != 1`, any mismatched `id`, or any `result` that fails the operation's response schema maps to `503 network_unavailable` (never `500`).

### 4.2 Field Validation Codes (`error.errors`)

When `error.code == "invalid"` on a request with a readable `id`, `error.errors` is a list of at most `20` `{"field": "<name>", "code": "<code>"}` objects (never containing values; capped so oversized error arrays never exceed `65536` bytes):

| Fault | `field` | `code` | Rule |
| --- | --- | --- | --- |
| Missing required field (e.g. `ssid`, `network_id`, `args` on ops requiring args) | Field name (or `"args"`) | `required` | `error.field_mapping` |
| Empty merge patch (`update_wifi` without `enabled`/`country`; `update_network` without `password`/`hidden`/`priority`) | `"args"` | `required` | `strict.merge_patch` |
| String below minimum length (`ssid == ""`, password `< 8` chars) | Field name | `too_short` | `error.field_mapping`, `secrets.never_in_answer_or_log` |
| String above maximum length (`ssid > 32` UTF-8 bytes, password `> 64` chars) | Field name | `too_long` | `error.field_mapping`, `secrets.never_in_answer_or_log` |
| Integer outside bounds (`priority < -999` or `> 999`) | Field name | `out_of_range` | `error.field_mapping` |
| Unknown field on request envelope or `args` | The unknown key name | `not_allowed` | `strict.unknown_field` |
| `null` on any argument other than `password` | Field name | `not_allowed` | `strict.null_guard` |
| Wrong JSON type (e.g. string for int, int for bool, float for int, int for password) | Field name | `invalid_type` | `strict.types` |
| Format mismatch (`country` not `^[A-Z]{2}$`, `ssid` containing NUL `U+0000`, 64-char password with non-hex, password with non-printable ASCII) | Field name | `invalid_format` | `error.field_mapping`, `secrets.never_in_answer_or_log` |
| Non-object `args` (e.g. `args: []`) or any other validation failure | `"args"` or field name | `invalid` | `error.field_mapping` |

The Station API client maps `network_id` and `confirm` to bare parameter names and every other `field` to an RFC 6901 JSON Pointer (`/<escaped>`), collapsing any unrecognised per-field code to `"invalid"`.

## 5. Strict Value & Type Rules (AS-IS)

*   **No coercion on requests or response envelopes:** Integers reject strings (`"10"`), floats (`1.0`), and booleans (`true`); valid RFC 8259 JSON integers of any digit length within the 64 KiB frame ceiling are parsed as integers (never failing with `id: null` `unreadable.error`), yielding `unsupported_version` for `v` or `out_of_range` for `priority` with the echoed `id`; booleans reject integers (`1`, `0`) and strings (`"true"`, `"yes"`, `"false"`); strings reject numbers and booleans; `id` must be a canonical 36-character hyphenated UUID (32-char hex without hyphens is rejected). [rule: `strict.types`, `strict.version`, `order.json_before_version`]
*   **Unknown fields (asymmetric by design, ADR-0048 & B-2):** Requests (`*Request`, `*Args`) set `additionalProperties: false` (`extra="forbid"`) and refuse unknown fields with `not_allowed`, whereas responses (`*Response`, `ErrorResponse`, result models) and `last_trial.json` (`WifiTrial`) ignore unknown fields at every level within major version `1`. [rule: `strict.unknown_field`]
*   **Null vs absent arguments:** Only `password` (in `add_network` and `update_network`) accepts `null` (open network); in `update_network`, absent `password` preserves the stored password while `"password": null` removes Wi-Fi security; optional arguments left unset are omitted rather than sent as `null`; on `status`, `scan`, and `list_networks`, omitting `"args"` is accepted as `{}`. [rule: `strict.null_guard`, `strict.password_null_vs_absent`, `strict.omit_args_on_reads`]
*   **Domain value rules:** `ssid` is 1..32 UTF-8 bytes on input without NUL (`U+0000`, which D-Bus strings forbid; rejected with `invalid_format`; non-UTF-8 bytes from NetworkManager decode with U+FFFD replacement and empty SSIDs are omitted from `scan`); `password` is 8..63 printable ASCII (`0x20`–`0x7E`) or 64 hex digits; `country` is `^[A-Z]{2}$` (unset or `"00"` reports `null`); `priority` is `[-999, 999]` and `list_networks` orders by `(priority desc, timestamp desc)` while reporting a still-`ACTIVATING` (`ActiveConnection.State == 1`) profile as `active: false`; `scan` deduplicates by SSID keeping strongest signal and sorts by `signal_percent desc`; read operations (`status`, `list_networks`, `scan`) skip NetworkManager profiles, active connections, and access points that vanish between listing and property read rather than failing with `internal`. [rule: `error.field_mapping`, `ops.scan_normalization`, `ops.list_ordering`, `ops.activating_not_active`, `operator.wifi_country`]
*   **Stored NetworkManager profile settings:** Every newly created Wi-Fi client profile (`add_network`) is stored with `connection.autoconnect = true`, `802-11-wireless.mode = "infrastructure"`, `ipv4.method = "auto"`, and `ipv6.method = "auto"`. Whenever a password is stored — on `add_network`, on an inactive profile `update_network`, or on an active-profile password-change replacement — `802-11-wireless-security` sets `key-mgmt = "wpa-psk"` and `psk-flags = 0` (system-owned secret); when `password` is `null`, `802-11-wireless-security` is absent. [rule: `ops.stored_profile_settings`]
*   **Access points in `scan`:** `security` is `"enterprise"` when the WPA or RSN flags name 802.1X, else `"personal"` when they name PSK or SAE, else `"other"` when the access point sets the privacy flag (WEP) or any other WPA/RSN flag, else `"open"`. `band` is `"2.4ghz"` from 2400 to 2500 MHz, `"5ghz"` from 4900 to 5900 MHz and `"6ghz"` from 5925 to 7125 MHz; a frequency outside these ranges counts as `"5ghz"` above 2500 MHz and as `"2.4ghz"` below. [rule: `ops.scan_normalization`]
*   **Password change on the active profile keeps all other stored settings:** When `update_network` changes `password` on the currently active Wi-Fi profile and creates a replacement profile for a checkpoint-guarded trial, the replacement is a copy of the old profile's stored settings returned by `GetSettings` (never calling `GetSecrets`, and never logging or echoing the old secret). New or changed are only `connection.uuid` (fresh UUID), `802-11-wireless-security` (`key-mgmt = "wpa-psk"`, `psk`, `psk-flags = 0` for a password; absent for `password: null`), and `connection.autoconnect-priority` / `802-11-wireless.hidden` where the request explicitly sets them. NetworkManager-managed metadata (`connection.timestamp`, `802-11-wireless.seen-bssids`) and any `802-1x` section are removed. Every other stored setting — including manual IPv4 addresses, gateway and DNS, `connection.interface-name`, `connection.permissions`, `connection.autoconnect = false`, and settings unknown to the helper — survives with its original D-Bus type. (Changing `priority` or `hidden` without `password` updates the profile in place.) [rule: `trial.password_change_preserves_fields`]
*   **Uplink `metered` and `connected_at` in `status`:** `uplink.metered` is `true` when NetworkManager's `Device.Metered` property on the active uplink's device reports `1` (`NM_METERED_YES`) or `3` (`NM_METERED_GUESS_YES`) and `false` otherwise (`0` `UNKNOWN`, `2` `NO`, `4` `GUESS_NO`), for both Ethernet and Wi-Fi uplinks. `uplink.connected_at` and `wifi.link.connected_at` stay `null`, because NetworkManager does not offer the time a connection began. [rule: `ops.status_metered`]

## 6. Time Limits & Trial Outcomes (AS-IS)

| Limit | Default | Configurable via | Behaviour on expiry | Rule |
| --- | --- | --- | --- | --- |
| Helper request read timeout | `5.0 s` | Internal (`DEFAULT_READ_TIMEOUT_S`) | Closes connection with no response | `framing.read_timeout` |
| NetworkManager D-Bus call timeout | `10.0 s` | Internal (`DEFAULT_DBUS_CALL_TIMEOUT_S`, capped by `trial_timeout_s` when shorter) | Counts as NetworkManager not answering: answers `networkmanager_unavailable` for requests, and elapsed time counts toward `trial_timeout_s` | `operator.dbus_timeout` |
| Connection trial rollback timeout | `90 s` | `SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S` | NetworkManager rolls back checkpoint autonomously (even if helper died); helper records `outcome: "rolled_back", reason: "timeout"` | `trial.default_timeout`, `trial.outcomes` |
| Helper activation watch & poll interval | `0.5 s` | Internal (`_POLL_INTERVAL_S`) | Subscribes to `Device.StateChanged` before `ActivateConnection` (so transient `FAILED` (120) → `DISCONNECTED` (30) transitions are never missed) and polls monotonically until `Device.State == 100` (`ACTIVATED`), `ActiveConnection.State == 2` (`ACTIVATED`), matching UUID, valid IPv4 address, and a default route (`ActiveConnection.Default == true` or non-zero `IP4Config.Gateway`, so a Wi-Fi trial succeeds even when Ethernet carries the default route; a gateway without `Default` counts only when a second look `1.0 s` later still finds a route, because `IP4Config` belongs to the device and shows the address and gateway of the network before for up to `0.3 s` after `ACTIVATED`; never counting activated-without-IPv4 or activated-without-route as connected, and retrying unreadable NetworkManager answers), or failed, or timeout | `trial.outcomes`, `trial.requires_ipv4`, `trial.requires_default_route` |
| Way back after a rollback | `30 s`, or the trial rollback timeout when shorter | Internal (`_RETURN_LIMIT_S`; a look every `0.5 s`, at most 3 activations) | The trial ends as `rolled_back` with the reason it had, and writes are accepted again | `trial.returns_to_previous` |
| Station API client timeout (normal ops) | `10.0 s` | `NetworkHelper(timeout_s=...)` | Client raises `503 network_unavailable` | `client.timeout` |
| Station API client timeout (`scan`) | `20.0 s` | `NetworkHelper(scan_timeout_s=...)` | Client raises `503 network_unavailable` | `client.timeout` |

*   **Trial failure reason mapping (libnm `NMDeviceStateReason`):** `7` (`NO_SECRETS`) and `8` (`SUPPLICANT_DISCONNECT`) map to `wrong_password`; `53` (`SSID_NOT_FOUND`) maps to `not_in_reach`; `5` (`IP_CONFIG_UNAVAILABLE`), `15` (`DHCP_START_FAILED`), `16` (`DHCP_ERROR`), and `17` (`DHCP_FAILED`) map to `no_address`; expiry or any other reason maps to `timeout`. [rule: `trial.outcomes`]

## 7. Secret Hygiene — Passwords (AS-IS)

A Wi-Fi password exists in plain text **only** in the single request line on the Unix socket (`add_network`, `update_network`) and in the D-Bus `a{sa{sv}}` dictionary passed to NetworkManager's `Settings.AddConnection` or `Settings.Connection.Update` (`802-11-wireless-security.psk` with `psk-flags = 0`).

*   **Never echoed or logged:** A password MUST NEVER appear in any socket response (profiles report `has_password: true`), any validation or runtime error message / `detail` / `errors` entry (nor its actual length), helper or Station API stdout/stderr logs, `last_trial.json` or `wifi-country`, or any process argument list (`/proc/<pid>/cmdline`). [rule: `secrets.never_in_answer_or_log`, `ops.add_network`]

## 8. Socket Ownership, Mode & Peer Authentication (AS-IS)

*   **Default path & mode:** Default path `/run/silvasonic-network-helper/network-helper.sock`; bound under a process `umask` matching `SILVASONIC_NETWORK_HELPER_SOCKET_MODE` (default `0660`, honours non-default modes such as `0600`), restoring the previous `umask` immediately; the helper never calls `chmod` on the socket or parent directory. [rule: `operator.readiness_and_mode`, `operator.socket_mode`]
*   **Group ownership:** When `SILVASONIC_NETWORK_HELPER_SOCKET_GROUP` is set (group name or ASCII numeric GID), the helper resolves it before binding and calls `chown(path, -1, gid, follow_symlinks=False)` (`lchown`) after bind and before `listen()` / `READY=1`. Unknown or invalid group values (including Unicode digits such as `²`) abort startup with exit `1`. [rule: `operator.socket_group`, `operator.exit_codes`, `operator.invalid_config`]
*   **Parent directory & socket-path hardening:** Running as `root` (`euid == 0`), the immediate parent must already exist as a real directory (not a symlink), owned by `uid 0`, and not group- or world-writable (`mode & 0o022 == 0`); running unprivileged, an existing parent must be a real directory (not a symlink) owned by `euid`, and a missing parent is created only beneath an existing real directory owned by `euid`. An existing file at the socket path is unlinked only if `S_ISSOCK`; any regular file, directory, symlink, or overlong path (> 108 bytes) aborts startup with exit `1` untouched. [rule: `operator.socket_hardening`]
*   **Peer authentication (`SO_PEERCRED`):** Reads kernel `(pid, uid, gid)` on every accepted connection. If `ALLOWED_USERS`, `ALLOWED_UIDS`, and `ALLOWED_GIDS` are all unset/blank, only the helper's own UID is permitted; `ALLOWED_USERS` usernames resolve via `pwd.getpwnam` at startup and union with `ALLOWED_UIDS` (unknown usernames exit `1`); when both UID and GID allowlists are configured, a peer must satisfy **both** (primary GID only); comma-only `ALLOWED_UIDS` or `ALLOWED_GIDS` strings (`" , "`) produce an empty allowlist (fail-closed), whereas comma-only `ALLOWED_USERS` (`" , "`) counts as unset (admitting the helper's own UID when `ALLOWED_UIDS` and `ALLOWED_GIDS` are also unset). [rule: `order.peer_first`, `peer.uid_and_gid_both_required`, `peer.comma_only_fail_closed`, `peer.users_and_uids_union`, `operator.exit_codes`]

## 9. Environment Variables, Readiness & Exit Codes (AS-IS)

| Variable | Default | Semantics | Rule |
| --- | --- | --- | --- |
| `SILVASONIC_NETWORK_HELPER_SOCKET` | `/run/silvasonic-network-helper/network-helper.sock` | Unix domain socket path | `operator.readiness_and_mode`, `operator.socket_hardening` |
| `SILVASONIC_NETWORK_HELPER_SOCKET_MODE` | `0660` | Strict ASCII octal permission mode (`0000`–`0777`, 1–4 digits `0`–`7`, no `0o` prefix or underscores) applied via `umask` at `bind()` | `operator.readiness_and_mode`, `operator.socket_mode`, `operator.invalid_config` |
| `SILVASONIC_NETWORK_HELPER_SOCKET_GROUP` | Unset | Group name or ASCII numeric GID for `lchown` before `listen()` | `operator.socket_group`, `operator.exit_codes`, `operator.invalid_config` |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_USERS` | Unset | Comma-separated usernames resolved via `pwd.getpwnam` and unioned with `ALLOWED_UIDS` | `peer.users_and_uids_union`, `operator.exit_codes` |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS` | Unset | Comma-separated strict ASCII decimal `uint32` UIDs (`0`–`4294967295`, no underscores or non-ASCII digits) permitted by `SO_PEERCRED` | `peer.comma_only_fail_closed`, `operator.invalid_config` |
| `SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS` | Unset | Comma-separated strict ASCII decimal `uint32` primary GIDs (`0`–`4294967295`, no underscores or non-ASCII digits) permitted by `SO_PEERCRED` | `peer.uid_and_gid_both_required` |
| `SILVASONIC_NETWORK_HELPER_STATE_DIR` | `<SILVASONIC_DATA_ROOT>/network-helper` or `/var/lib/silvasonic/network-helper` | Writable directory for `last_trial.json` (default) and `wifi-country` | `operator.wifi_country`, `operator.unwritable_state_dir` |
| `SILVASONIC_NETWORK_HELPER_STATE_PATH` | `<STATE_DIR>/last_trial.json` | Explicit file path for persisted `WifiTrial` state | `operator.state_path` |
| `SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S` | `90` | Strict ASCII decimal `uint32` (`1`–`4294967295`, matching NetworkManager's D-Bus `u` parameter, no underscores or non-ASCII digits) seconds for NetworkManager checkpoint rollback timeout | `trial.default_timeout`, `trial.outcomes`, `operator.invalid_config` |
| `SILVASONIC_DEVELOPMENT_MODE` | `True` | Set `false` in production units for pure structured JSON lines on stdout (`service: "network-helper"`) | `operator.invalid_config` |
| `NOTIFY_SOCKET` | Unset | systemd `sd_notify` datagram socket path (no-op when unset/blank) | `operator.readiness_and_mode`, `operator.signals` |
| `DBUS_SYSTEM_BUS_ADDRESS` | System bus default | Standard D-Bus address read by the system D-Bus client (used by tests for private bus isolation) | `error.networkmanager_unavailable` |

*   **Readiness signal (`sd_notify`) & signals:** Emits `READY=1` to `NOTIFY_SOCKET` strictly **after** socket bind, `lchown`, and `listen()` succeed, without blocking startup on NetworkManager (even if NetworkManager is absent or silent). Emits `STOPPING=1` on `SIGTERM` or `SIGINT` strictly **before** closing and unlinking the socket, then exits `0` (`wire_vectors.json` checks `STOPPING=1` delivery and socket unlinking; strict syscall ordering between `STOPPING=1` and `close()`/`unlink()` cannot be observed race-free from outside the process and is held by the in-process unit test `test_ready_sent_strictly_after_socket_accepts_and_stopping_before_unlink` instead). [rule: `operator.readiness_and_mode`, `operator.signals`, `operator.silent_nm_startup`]
*   **Configuration & startup exit codes:** Exit `0` on clean `SIGTERM`/`SIGINT` shutdown; **every** startup failure (non-ASCII-octal/out-of-range `SOCKET_MODE`, non-ASCII-decimal/out-of-range `ALLOWED_UIDS`/`ALLOWED_GIDS`, non-ASCII-decimal or out-of-range `TRIAL_TIMEOUT_S`, unknown `ALLOWED_USERS`, unknown/invalid `SOCKET_GROUP`, hardened parent failure, non-socket/overlong socket path, any bind `OSError`, or any unexpected startup error) emits **one** structured JSON error log event (`network_helper.invalid_config`, `network_helper.unknown_allowed_user`, `network_helper.socket_setup_failed`, or `network_helper.startup_failed`), leaves stderr empty (no traceback), and exits `1` without binding the socket or sending `READY=1`. [rule: `operator.exit_codes`, `operator.invalid_config`, `operator.socket_hardening`]

## 10. On-Disk State Files (AS-IS)

### 10.1 `last_trial.json`

*   **Schema, location, atomic write & permissions:** Validated by `#/$defs/WifiTrial` in `contracts/network-helper/schema.json` (never contains a password). Stored at `SILVASONIC_NETWORK_HELPER_STATE_PATH` (default `<STATE_DIR>/last_trial.json`) by writing to a temporary file in the same directory opened with mode `0600`, flushing and `fsync`ing, and replacing the target atomically via rename. State persistence is best-effort: on any write or rename failure, the helper removes the temporary file (leaving no temporary file behind in the state directory), logs `network_helper.state_save_failed`, and never aborts the request or skips trial monitoring. [rule: `operator.state_path`, `operator.unwritable_state_dir`, `operator.last_trial_recovery`]
*   **Trial start & immediate failure cleanup:** On trial start, `last_trial.json` (`outcome: "running"`, `finished_at: null`) is written as soon as the checkpoint and target profile exist and **before** `ActivateConnection` is called. If `AddConnection` fails after `CheckpointCreate` during an active-profile password change, the helper rolls back the checkpoint immediately, answers `internal`, and accepts subsequent writes. If `ActivateConnection` fails immediately, the helper rolls back the checkpoint, restores the previous `last_trial` record in memory and on disk (or removes `last_trial.json` if none existed), answers `internal`, and accepts subsequent writes. [rule: `trial.add_failure_rollback`, `trial.activate_failure_rollback`, `trial.activate_failure_restores_last_trial`]
*   **The way back:** A checkpoint alone does not bring the station back. NetworkManager restores what was active with the settings of that activation; if the stored profile was changed since then (by `update_network` with `priority` or `hidden`, or outside Silvasonic), it refuses its own restored connection ("The connection was modified since activation") and does not try again. After every rollback the helper therefore looks whether the profile that was active before the trial is active again, and activates it if it is neither active nor being activated. `rolled_back` is reported only when the station is back, the profile no longer exists, NetworkManager does not answer, or the limit of §6 is reached. After a restart of the helper the profile is `replaces_network_id`, or else the Wi-Fi client profile with the newest `connection.timestamp` other than the tried one; there, any Wi-Fi network NetworkManager has joined meanwhile is kept, and nothing is activated while the radio is off. [rule: `trial.returns_to_previous`]
*   **Non-blocking startup recovery & silent NetworkManager:** Startup never blocks on NetworkManager: if `last_trial.json` exists with `outcome == "running"`, the helper binds the Unix socket, emits `READY=1`, and reconciles the trial in the background. Until background recovery resolves the trial, write operations answer `trial_running`. Recovery inspects NetworkManager's `Checkpoints` property (filtering strictly to checkpoints whose `org.freedesktop.NetworkManager.Checkpoint.Devices` includes the Wi-Fi device — foreign checkpoints on other devices are ignored and never destroyed). While NetworkManager lists the trial's Wi-Fi checkpoint, the helper stays `running` and refuses writes regardless of wall-clock `started_at`; `trial_timeout_s` counts only while NetworkManager does not answer (whether absent or silent past the `10 s` D-Bus call timeout), using a monotonic clock from when the unanswered call began. [rule: `operator.silent_nm_startup`, `operator.dbus_timeout`, `operator.last_trial_recovery`, `operator.live_checkpoint_recovery`]
*   **Commit ordering, vanished vs transient errors & orphan replacement cleanup:** A trial counts as `connected` **only** under the same full activation condition as a normal trial (`Device.State == 100 ACTIVATED`, `ActiveConnection.State == 2 ACTIVATED`, matching UUID, valid IPv4 address, and a default route via `ActiveConnection.Default == true` or a non-zero `IP4Config.Gateway` that a second look `1.0 s` later confirms — never while still `ACTIVATING` `State == 1`, without IPv4, or without a route); only D-Bus vanished-object errors (`UnknownObject`, `UnknownInterface`, `UnknownMethod`, `UnknownProperty`, or `InterfaceNotFoundError`) skip a vanished entry, whereas any other transient D-Bus read error (for example `LimitsExceeded` on `DeviceType`, `Checkpoint.Devices`, an active connection including `Default`, or `IP4Config` including `AddressData` and `Gateway`) is never treated as an empty checkpoint list, a missing route, or `rolled_back` and is retried on the next poll. In both normal trials and recovery, the old profile (`replaces_network_id`) is deleted **only after** `CheckpointDestroy` succeeds; if `CheckpointDestroy` fails, the helper records `rolled_back` and deletes nothing (if a clean read confirms no Wi-Fi checkpoint is listed any more and the replacement profile is already connected, the commit already happened before the restart and the helper removes the old profile and records `connected`). Conversely, when a trial with `replaces_network_id` ends as `rolled_back` (either during a normal trial — for example if NetworkManager restarted mid-trial and lost its in-memory checkpoint — or during startup recovery after a reboot) and NetworkManager answers at rollback time confirming no Wi-Fi checkpoint exists any more, the helper removes the replacement profile (`network_id`) **only if** the old profile (`replaces_network_id`) still exists **and** the replacement is neither active (`ACTIVATED`) nor being activated (`ACTIVATING`); in every other case (including if NetworkManager was unreachable for the entire monotonic recovery timeout, after which the helper does not retroactively delete profiles once `rolled_back` is finalized) nothing is deleted. Missing, unreadable, non-UTF-8, or corrupt JSON reports `last_trial: null`, logs `network_helper.state_load_failed`, and never prevents startup. [rule: `operator.live_checkpoint_recovery`, `operator.rolled_back_orphan_cleanup`, `operator.corrupt_last_trial`, `trial.requires_default_route`]

### 10.2 `wifi-country`

*   **AS-IS storage:** Stored at `<STATE_DIR>/wifi-country` as `<CC>\n` (uppercase ISO 3166-1 alpha-2) via atomic temporary-file rename in the same directory. On any write or rename failure, the helper removes the temporary file (leaving no temporary file behind in the state directory) and fails the `update_wifi` request with `internal`. Missing, unreadable, non-UTF-8, empty, invalid, or `"00"` reads as `null` (logging `network_helper.country_load_failed` on I/O or decode errors) without preventing startup or failing `status`. [rule: `operator.wifi_country`]

> **TO-BE (ADR-0048 §2.1):** The regulatory country belongs in the operating system's regulatory setting rather than an isolated helper file; `wifi-country` is the interim AS-IS store until the station regulatory-domain wiring is completed (tracked in `docs/development/milestones/milestone_0_11_0.md`).

## 11. Compatibility (B-2)

Within major version `1`:

*   Wire requests carry `v: 1` strictly and forbid unknown fields (`additionalProperties: false`).
*   Wire responses (`*Response`, `ErrorResponse`, result models) and `last_trial.json` ignore unknown fields at every level so additive v1 minor changes remain backward-compatible.
*   The `NetworkHelperContract` wrapper validates `valid_unknown_top_level_field.json` and `valid_unknown_nested_field.json`, and all 32 golden messages in `contracts/network-helper/messages/` plus all cases in `contracts/network-helper/examples/wire_vectors.json` are language-neutral fixtures runnable by both Python and Rust implementations.

## 12. Rule Coverage Index (`wire_vectors.json`)

Every normative rule bullet in §2–§10 and every normative table row in §4, §6, and §9 above is backed by language-neutral cases in [`wire_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/examples/wire_vectors.json):

| Rule ID | Section |
| --- | --- |
| `framing.empty_line` | §2 Empty / whitespace-only lines |
| `framing.half_line` | §2 Half-line EOF without `\n` |
| `framing.non_utf8` | §2 Strict UTF-8 (invalid bytes, UTF-8 BOM, UTF-16BE) |
| `framing.strict_json` | §2 Strict RFC 8259 JSON (no `NaN`/`Infinity`, duplicate keys or lone surrogates) |
| `framing.one_request_per_connection` | §2 Second line on same socket ignored |
| `framing.size_limit` | §2 Exact 64 KiB boundary (`65536` ok, `65537` rejected) |
| `framing.max_response_and_errors_limit` | §2 / §4.2 Validation `error.errors` capped at `20` entries and helper responses never exceed `65536` bytes |
| `framing.oversized_success_fallback` | §2 Oversized success response (`> 65536` bytes) falls back to a compact `internal` error (`<= 65536` bytes) |
| `framing.read_timeout` | §3 / §6 Per-connection read timeout closes with 0 bytes |
| `peer.uid_and_gid_both_required` | §8 Both UID and primary GID must match when both configured |
| `peer.comma_only_fail_closed` | §8 Comma-only `ALLOWED_UIDS` fails closed; comma-only `ALLOWED_USERS` counts as unset |
| `peer.users_and_uids_union` | §8 `ALLOWED_USERS` and `ALLOWED_UIDS` unioned |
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
| `ops.scan_normalization` | §5 `scan` deduplication, hidden omission, invalid UTF-8 replacement, vanished AP skip |
| `ops.list_networks` | §3 / §4 `list_networks` success |
| `ops.list_ordering` | §5 `list_networks` ordering by priority desc then timestamp desc |
| `ops.activating_not_active` | §5 Still-activating (`State=1`) profile reported as `active: false` |
| `ops.add_network` | §3 / §4 `add_network` success |
| `ops.stored_profile_settings` | §5 / §7 Stored profiles carry `autoconnect=true`, `mode=infrastructure`, `ipv4/ipv6=auto`, and `key-mgmt=wpa-psk` + `psk-flags=0` on add, inactive update, and replacement |
| `ops.update_network` | §3 / §4 `update_network` success |
| `ops.remove_network` | §3 / §4 `remove_network` success |
| `ops.connect` | §3 / §4 `connect` success |
| `ops.reads_during_trial` | §3 Read ops succeed while a trial is running |
| `ops.confirm_last_uplink` | §3 `confirm: true` or active Ethernet lifts `last_uplink` refusal |
| `ops.status_metered` | §5 `status` reads `uplink.metered` from `Device.Metered` (`yes`/`guess-yes`) for Ethernet and Wi-Fi; `connected_at` stays `null` |
| `trial.default_timeout` | §6 / §9 Default checkpoint rollback timeout is `90 s` when env unset |
| `trial.outcomes` | §6 Trial completion (`connected`) and failure reasons (`timeout`, `wrong_password`, `not_in_reach`, `no_address`) |
| `trial.requires_ipv4` | §6 Normal trial without IPv4 rolls back and keeps the old profile |
| `trial.requires_default_route` | §6 / §10.1 Trial and recovery require a default route (`Default` or IPv4 gateway) in addition to IPv4 |
| `trial.returns_to_previous` | §6 / §10.1 After a rollback the station is in the network it was in, also when that profile was edited while in use |
| `trial.add_failure_rollback` | §10.1 Failed `AddConnection` after checkpoint rolls back immediately and unblocks writes |
| `trial.activate_failure_rollback` | §10.1 Failed `ActivateConnection` rolls back checkpoint and restores prior `last_trial` |
| `trial.activate_failure_restores_last_trial` | §10.1 Failed `ActivateConnection` clears `last_trial.json` when no prior trial existed |
| `trial.password_change_preserves_fields` | §5 Password change on active profile copies all stored settings with D-Bus types, updates UUID/security/overrides, and strips NM metadata and `802-1x` |
| `client.timeout` | §6 Station API client maps socket read timeouts (`timeout_s`, `scan_timeout_s`) to `503 network_unavailable` |
| `error.field_mapping` | §4.2 Every per-field validation code |
| `error.last_uplink` | §4.1 `last_uplink` refusal on `update_wifi` and `remove_network` |
| `error.trial_running` | §4.1 `trial_running` refusal during active trial |
| `error.not_found` | §4.1 `not_found` refusal for unknown and non-Wi-Fi profiles |
| `error.networkmanager_unavailable` | §4.1 `networkmanager_unavailable` when NM is absent |
| `error.internal` | §4.1 `internal` when scan fails |
| `operator.exit_codes` | §9 Exit code `1` on unknown user / unknown socket group |
| `operator.invalid_config` | §9 Invalid config (numeric, Unicode digit group) logs one JSON error and exits `1` with empty stderr |
| `operator.socket_hardening` | §8 Non-socket file, symlink, symlink parent, or overlong path exits `1` untouched with empty stderr |
| `operator.socket_group` | §8 `SOCKET_GROUP` sets socket group to a non-primary supplementary GID via `lchown` |
| `operator.socket_mode` | §8 / §9 `SOCKET_MODE=0600` applies non-default octal socket permissions via `umask` |
| `operator.readiness_and_mode` | §8 / §9 `READY=1`, `0660`, `STOPPING=1`, exit `0`, unlink |
| `operator.signals` | §9 `SIGINT` emits `STOPPING=1`, unlinks socket, exits `0` |
| `operator.dbus_timeout` | §6 / §10.1 Silent NetworkManager trips D-Bus call timeout (`networkmanager_unavailable` and monotonic trial rollback) |
| `operator.silent_nm_startup` | §9 / §10.1 Startup binds socket and emits `READY=1` even when NetworkManager is silent; writes answer `trial_running` and recovery rolls back after `trial_timeout_s` |
| `operator.state_path` | §10.1 `STATE_PATH` override persists trial file (`0600`) |
| `operator.unwritable_state_dir` | §10.1 Read-only state dir or failed rename leaves no temp file and logs warning without wedging trials |
| `operator.last_trial_recovery` | §10.1 Orphaned `running` trial recovered atomically (`0600`) |
| `operator.live_checkpoint_recovery` | §10.1 Restart during live checkpoint stays `running` regardless of wall clock, retries transient D-Bus errors, then commits/rolls back |
| `operator.rolled_back_orphan_cleanup` | §10.1 Rolled-back replacement removed when no checkpoint exists iff old profile exists and replacement is neither active nor activating |
| `operator.corrupt_last_trial` | §10.1 Corrupt or non-UTF-8 `last_trial.json` starts cleanly and reports `last_trial: null` |
| `operator.wifi_country` | §10.2 `00` or non-UTF-8 reads as `null`; `update_wifi(country)` persists `<CC>\n` and cleans up its temp file on failed rename |

## 13. Case File Vocabulary (`wire_vectors.json`)

Every key used in [`wire_vectors.json`](https://github.com/kyellsen/silvasonic/blob/main/contracts/network-helper/examples/wire_vectors.json) is defined below so a case can be read without reading Python. The runner is one: `services/network-helper/tests/integration/test_helper_blackbox.py` starts the program named in `SILVASONIC_NETWORK_HELPER_BIN`, whatever its language, and is what decides whether an implementation keeps this contract. No implementation writes a second runner for `helper_cases` and `operator_cases`; a case that names a `recovery_scenario` has its steps and checks in that runner, described in §13.4.

### 13.1 Top-Level Keys

| Key | Meaning |
| --- | --- |
| `description` | Human-readable file description |
| `protocol_version` | Wire protocol major version (`1`) |
| `max_message_bytes` | Wire frame ceiling in bytes (`65536`, LF included) |
| `helper_cases` | Array of request/response cases executed against the live helper process |
| `operator_cases` | Array of startup, signal, hardening, recovery, and state-file cases executed against the live helper process |
| `client_cases` | Array of response-decoding and error-mapping cases executed against the Station API client |

### 13.2 `helper_cases` Keys

| Key | Meaning |
| --- | --- |
| `helper_cases.name` | Unique case identifier |
| `helper_cases.rule` | Rule ID from §12 |
| `helper_cases.env` | Optional map of extra helper environment variables for this case |
| `helper_cases.peer` | Optional `SO_PEERCRED` test mode: `"unauthorized"` (disallowed UID), `"uid_ok_gid_wrong"` (allowed UID + disallowed GID), `"comma_only_allowlist"` (`ALLOWED_UIDS=" , "`), `"comma_only_users_allowlist"` (`ALLOWED_USERS=" , "`), `"users_and_uids_union"` (current user in `ALLOWED_USERS` + foreign UID in `ALLOWED_UIDS`) |
| `helper_cases.given` | Optional initial stand-in state (keys below) |
| `helper_cases.request_text` | UTF-8 request bytes sent verbatim on the Unix socket |
| `helper_cases.request_hex` | Raw hex-encoded request bytes sent verbatim on the Unix socket |
| `helper_cases.request_padded_json` | Object `{payload, total_bytes}` padded with trailing ASCII spaces + `\n` to exact `total_bytes` |
| `request_padded_json.payload` | JSON object serialized compactly before padding |
| `request_padded_json.total_bytes` | Exact total byte length including trailing `\n` |
| `helper_cases.request_many_unknown_fields` | Object `{id, op, count}` generating a request with `count` unknown top-level keys (`k0`..`k<count-1>`) |
| `helper_cases.request_repeated` | Object `{text, count, suffix?}` repeating `text` `count` times followed by `suffix` (e.g. `65535` `[` + `\n`) |
| `helper_cases.request_mode` | Optional socket send mode: `"half_line_timeout"` sends bytes without closing write half and waits for server read-timeout EOF |
| `helper_cases.expect` | `"response"` (single JSON line + `\n`) or `"close_no_response"` (0 bytes + EOF) |
| `helper_cases.response_exact_golden` | Stem of golden file in `contracts/network-helper/messages/` the reply must equal verbatim |
| `helper_cases.response_shape` | Expected envelope fields (`v`, `id`, `ok`, optional `error`) |
| `response_shape.v` | Expected protocol version (`1`) |
| `response_shape.id` | Expected echoed canonical UUID string or `null` |
| `response_shape.ok` | Expected boolean `ok` flag |
| `response_shape.error` | Expected error object (`code`, optional `errors`) |
| `response_shape.error.code` | Expected wire `error.code` string |
| `response_shape.error.errors` | Expected exact list of `{field, code}` objects |
| `helper_cases.expect_max_response_bytes` | Assert encoded response frame length (LF included) is `<=` this byte ceiling |
| `helper_cases.expect_error_entries_count` | Assert `len(reply.error.errors)` equals this exact integer |
| `helper_cases.expect_profiles_unchanged` | When `true`, assert stored profiles and `WirelessEnabled` are unchanged after a refused write |
| `helper_cases.expect_checkpoint_rolled_back` | When `true`, assert no live checkpoint remains and `checkpoints_rolled_back` has 1 entry |
| `helper_cases.expect_followup_write_ok` | When `true`, clear injected backend faults and assert a subsequent `add_network` succeeds |
| `helper_cases.result_equals` | Expected exact `result` JSON object |
| `helper_cases.result_fields` | Expected subset of key/value pairs inside `result` |
| `helper_cases.forbidden_substrings` | Strings that must not appear in reply bytes, helper stdout, or helper stderr |
| `helper_cases.expect_eof_after_first_line` | When `true`, verify a second request line on the same connection had no side effect |
| `helper_cases.expect_trial_final` | After an `ok: true` trial start, poll `status` until finished and assert `{outcome, reason}` |
| `expect_trial_final.outcome` | Expected final `WifiTrial.outcome` (`"connected"` or `"rolled_back"`) |
| `expect_trial_final.reason` | Expected final `WifiTrial.reason` (`null`, `"timeout"`, `"wrong_password"`, `"not_in_reach"`, `"no_address"`) |
| `helper_cases.expect_profiles_after_trial` | Expected list of `{ssid, priority, hidden}` profiles reported by `list_networks` after trial completion |
| `helper_cases.expect_profile_uuids_after_trial` | Expected exact set of profile UUIDs stored in NetworkManager after trial completion |
| `helper_cases.expect_no_get_secrets` | When `true`, assert the helper never invoked `Settings.Connection.GetSecrets` on NetworkManager |
| `helper_cases.expect_stored_profile_settings` | Expected NetworkManager profile settings (`autoconnect`, `mode`, `ipv4_method`, `ipv6_method`, `key_mgmt`, `psk_flags`, `psk`, plus optional `absent_sections`, `absent_keys`, and `exact_variants` mapping `"section.key"` to `{sig, value}`) on the stored Wi-Fi profile |
| `helper_cases.expect_country_file_contents` | Expected exact contents of `<state_dir>/wifi-country` after the request |
| `helper_cases.expect_checkpoint_timeout_s` | Expected `rollback_timeout` seconds passed to NetworkManager's `CheckpointCreate` |

### 13.3 `given` Stand-In State Keys

| Key | Meaning |
| --- | --- |
| `given.nm_running` | Boolean (default `true`); `false` stops the NetworkManager stand-in before the request |
| `given.ethernet_up` | Boolean (default `false`); whether Ethernet carries an active default uplink |
| `given.ethernet_metered` | Integer `NMMetered` value on the Ethernet `Device.Metered` property (`0` unknown, `1` yes, `2` no, `3` guess-yes, `4` guess-no; default `2`) |
| `given.wifi_metered` | Integer `NMMetered` value on the Wi-Fi `Device.Metered` property (`0`–`4`; default `2`) |
| `given.wifi_has_default_route` | Boolean (default `true`); whether an active Wi-Fi connection carries the default route (when `false` and no explicit gateway is set, `Default` is `false` and `IP4Config.Gateway` is `""`) |
| `given.country` | Optional ISO 3166-1 alpha-2 country code pre-seeded into `<state_dir>/wifi-country` before start |
| `given.fail_scan` | Boolean (default `false`); `true` makes `RequestScan` return a D-Bus error |
| `given.fail_add_connection` | Boolean (default `false`); `true` makes `Settings.AddConnection` return a D-Bus error |
| `given.fail_activate_call` | Boolean (default `false`); `true` makes `ActivateConnection` return a D-Bus error |
| `given.trial_running` | Boolean (default `false`); `true` starts a hanging trial on `profiles[0]` before sending the case's request |
| `given.profiles` | Array of pre-seeded NetworkManager connection profiles |
| `given.profiles[].uuid` | Profile UUID string |
| `given.profiles[].type` | NM connection type (default `"802-11-wireless"`, e.g. `"802-3-ethernet"`) |
| `given.profiles[].ssid` | Wi-Fi SSID string |
| `given.profiles[].password` | Optional PSK string or `null` for open profile |
| `given.profiles[].hidden` | Boolean `802-11-wireless.hidden` flag (default `false`) |
| `given.profiles[].priority` | Integer `autoconnect-priority` (default `0`) |
| `given.profiles[].timestamp` | Integer `connection.timestamp` (default `0`) |
| `given.profiles[].autoconnect` | Boolean `connection.autoconnect` (default `true`) |
| `given.profiles[].active` | Boolean (default `false`); whether this Wi-Fi profile starts active (`ACTIVATED`) |
| `given.profiles[].activating` | Boolean (default `false`); whether this Wi-Fi profile starts activating (`State=1`, `PREPARE`, no IPv4) |
| `given.profiles[].extra_settings` | Optional map `{section: {key: {sig, value}}}` of typed NetworkManager 1.52 D-Bus settings merged onto the seeded profile (nested `{sig, value}` objects are supported recursively for `aa{sv}`) |
| `given.access_points` | Array of visible 802.11 access points on the Wi-Fi device |
| `given.access_points[].ssid` | UTF-8 SSID string |
| `given.access_points[].ssid_hex` | Raw hex-encoded SSID bytes (overrides `ssid`, used for hidden `""` or invalid UTF-8) |
| `given.access_points[].strength` | Signal percentage (`0`–`100`) |
| `given.access_points[].frequency` | Channel frequency in MHz (default `5180`) |
| `given.access_points[].security` | `"open"` (no flag), `"personal"` (privacy, WPA with PSK), `"personal_sae"` (privacy, RSN with SAE only), `"enterprise"` (privacy, RSN with 802.1X), or `"wep"` (privacy flag alone) |
| `given.vanished_access_points` | Integer count of access point paths listed by `GetAllAccessPoints` whose D-Bus objects are already unexported |
| `given.vanished_active_connections` | Integer count of active connection paths listed by `ActiveConnections` whose D-Bus objects are already unexported |
| `given.vanished_profiles` | Integer count of settings profile paths listed by `ListConnections` whose D-Bus objects are already unexported |
| `given.generated_profiles_count` | Integer count of synthetic Wi-Fi profiles pre-seeded to test large response sizes |
| `given.next_activation` | Scripted outcome for the next `ActivateConnection` call |
| `given.next_activation.succeed` | Boolean (default `true`); whether activation reaches `ACTIVATED` (100) |
| `given.next_activation.delay_s` | Seconds before activation completes/fails (default `0.05`) |
| `given.next_activation.fail_reason` | libnm `NMDeviceStateReason` integer emitted on `StateChanged(120, ...)` |
| `given.next_activation.hang` | Boolean (default `false`); `true` stays `ACTIVATING` (`State=1`, `PREPARE`) until checkpoint rollback |
| `given.next_activation.ipv4_address` | Optional IPv4 address string assigned on activation (default `"192.0.2.55"`; `""` simulates activated without IPv4) |
| `given.next_activation.has_default_route` | Boolean (default `true`); whether the activated Wi-Fi connection reports a default route |
| `given.next_activation.gateway` | Optional IPv4 gateway string exposed by `IP4Config.Gateway` on activation (defaults to `"192.0.2.1"` when `has_default_route` is `true`, `""` when `false`) |

### 13.4 `operator_cases` Keys

| Key | Meaning |
| --- | --- |
| `operator_cases.name` | Unique case identifier |
| `operator_cases.rule` | Rule ID from §12 |
| `operator_cases.env` | Optional map of extra helper environment variables |
| `operator_cases.precreate_regular_file_at_socket` | Write a regular file with this text at the socket path before start |
| `operator_cases.precreate_symlink_at_socket` | Create a symlink at the socket path pointing to a target file with this text |
| `operator_cases.precreate_parent_symlink` | Place the socket path beneath a symlinked parent directory |
| `operator_cases.overlong_socket_path` | Use a socket path longer than Linux's 108-byte `sun_path` limit |
| `operator_cases.use_non_primary_gid_as_socket_group` | Set `SILVASONIC_NETWORK_HELPER_SOCKET_GROUP` to a supplementary GID from `os.getgroups()` distinct from the test process's primary GID (skip locally if none available, fail in CI) |
| `operator_cases.custom_state_path_name` | Set `SILVASONIC_NETWORK_HELPER_STATE_PATH` to `<state_dir>/<name>` and run a quick trial |
| `operator_cases.readonly_state_dir` | `chmod 0555` on `state_dir` before start and run a hanging trial |
| `operator_cases.precreate_dir_at_state_path` | Create a directory at `last_trial.json` so temp-file write succeeds but atomic rename fails with `OSError` |
| `operator_cases.precreate_dir_at_country_path` | Create a directory at `wifi-country` so temp-file write succeeds but atomic rename fails with `OSError` |
| `operator_cases.expect_country_update_error` | Expected wire `error.code` (e.g. `"internal"`) when `update_wifi(country)` fails |
| `operator_cases.expect_no_temp_files_in_state_dir` | Assert no leftover temporary file remains in `state_dir` after a failed write/rename |
| `operator_cases.recovery_scenario` | Name of a crash, recovery or time-limit scenario of the table "Recovery scenarios" below |
| `operator_cases.seed_last_trial` | JSON object written to `last_trial.json` before start |
| `operator_cases.seed_corrupt_last_trial` | Raw corrupt UTF-8 text written to `last_trial.json` before start |
| `operator_cases.seed_last_trial_hex` | Raw hex-encoded bytes written to `last_trial.json` before start (for non-UTF-8 tests) |
| `operator_cases.seed_wifi_country` | Raw UTF-8 text written to `<state_dir>/wifi-country` before start |
| `operator_cases.seed_wifi_country_hex` | Raw hex-encoded bytes written to `<state_dir>/wifi-country` before start (for non-UTF-8 tests) |
| `operator_cases.stop_signal` | Shutdown signal sent to helper (`"SIGTERM"` default or `"SIGINT"`) |
| `operator_cases.expected_exit_code` | Expected process exit code (`0` or `1`) |
| `operator_cases.expect_socket_created` | When `false`, assert no socket file was created |
| `operator_cases.expect_socket_gid_matches_non_primary` | Assert socket `st_gid` equals the non-primary supplementary GID configured via `SOCKET_GROUP` |
| `operator_cases.expect_socket_unlinked_on_exit` | Assert socket path is removed on clean exit |
| `operator_cases.expect_regular_file_intact` | Assert pre-existing regular file at socket path was untouched |
| `operator_cases.expect_symlink_target_intact` | Assert pre-existing symlink and its target file were untouched |
| `operator_cases.expect_notify_datagrams` | Expected exact list of `NOTIFY_SOCKET` datagram strings on failed start |
| `operator_cases.expected_ready_datagram` | Expected first `NOTIFY_SOCKET` datagram (`"READY=1"`) |
| `operator_cases.expected_stopping_datagram` | Expected `NOTIFY_SOCKET` datagram on shutdown (`"STOPPING=1"`) |
| `operator_cases.expected_socket_mode_octal` | Expected octal permission mode of bound socket (e.g. `"0660"`) |
| `operator_cases.expected_file_mode_octal` | Expected octal permission mode of `last_trial.json` (e.g. `"0600"`) |
| `operator_cases.expected_last_trial_null` | Assert `status.result.last_trial` is `null` |
| `operator_cases.expected_last_trial_outcome` | Expected `last_trial.outcome` |
| `operator_cases.expected_last_trial_reason` | Expected `last_trial.reason` |
| `operator_cases.expected_last_trial_finished_non_null` | Assert `last_trial.finished_at` is non-null |
| `operator_cases.expected_initial_country` | Expected initial `status.result.wifi.country` |
| `operator_cases.set_country` | Country code sent via `update_wifi` |
| `operator_cases.expected_persisted_country_file` | Expected contents of `<state_dir>/wifi-country` after `update_wifi` |
| `operator_cases.expected_updated_country` | Expected `wifi.country` after `update_wifi` |
| `operator_cases.expect_json_error_event` | Expected `event` name of a `level: "error"` JSON log line on stdout |
| `operator_cases.expect_json_log_event` | Expected `event` name of a JSON log line on stdout |
| `operator_cases.expect_stderr_empty` | When `true`, assert helper wrote 0 bytes to stderr (no traceback) |

#### Recovery scenarios

"Trial file" is `last_trial.json`, "old" and "new" are the profiles a password change replaces and creates, "locked" means that a write is refused with `trial_running`. Every scenario ends with a clean stop and the outcome of the case file.

| Scenario | Before | Steps | Must hold afterwards |
| --- | --- | --- | --- |
| `connected` | One active profile, one candidate whose activation hangs | `connect` to the candidate, `SIGKILL`, start again, then the activation completes | Locked and `running` until then; the checkpoint is committed |
| `rollback` | As `connected` | As `connected`, but NetworkManager rolls the checkpoint back | Locked and `running` until then |
| `rollback_past_started_at` | As `connected` | As `rollback`, with `started_at` three hours in the past before the second start | The old time does not end the trial while the checkpoint lives; locked until the rollback |
| `rollback_future_started_at` | As `connected` | As `rollback`, with `started_at` three hours in the future | The future time changes nothing; locked until the rollback |
| `nm_absent_timeout` | NetworkManager is not on the bus; the trial file says `running` since three hours | Start, wait for the time limit, NetworkManager comes up | Locked until the limit, counted from the start of the helper; `finished_at` is set |
| `transient_device_type_error` | Old and new profile, new one active, live checkpoint, trial file `running`; the first read of `Device.DeviceType` fails | Start | The read is repeated; the checkpoint is committed before old is deleted; new stays |
| `transient_checkpoint_devices_error` | The same; the first read of `Checkpoint.Devices` fails | Start | The read is repeated; the checkpoint is committed before old is deleted; new stays |
| `transient_active_conn_error` | The same without a checkpoint; the first read of `Connection.Active.Type` fails | Start | Old is deleted, new stays |
| `transient_ip4_error` | The same without a checkpoint; the first read of `IP4Config.AddressData` fails | Start | Old is deleted, new stays; an unreadable address is not a missing one |
| `transient_gateway_error` | Ethernet up (default route), old and new profile, new active with IPv4 and Wi-Fi gateway, no checkpoint, trial file `running`; the first read of `IP4Config.Gateway` fails | Start | Old is deleted, new stays; an unreadable gateway is not a missing route |
| `transient_default_error` | Old and new profile, new active with IPv4 and `Default=true` without gateway, no checkpoint, trial file `running`; the first read of `Connection.Active.Default` fails | Start | Old is deleted, new stays; an unreadable default flag is not a missing route |
| `no_default_route_rollback` | One active profile, one candidate whose activation hangs | `connect` to the candidate, `SIGKILL`, start again, candidate activates with IPv4 but no default route and no gateway, then NetworkManager rolls the checkpoint back | Locked and `running` while unrouted (checkpoint not committed); rolls back to old profile with `timeout` |
| `rollback_edited_active` | One active profile, an older one, and a candidate with the newest timestamp whose activation hangs | `update_network` with a new `priority` for the active one, `connect` to the candidate, `SIGKILL`, start again, then NetworkManager rolls the checkpoint back and refuses the edited profile | Locked and `running` until then; the helper activates the profile that was active |
| `activate_failure_rollback_and_restore` | One active profile, trial file `connected` from an earlier trial; `ActivateConnection` fails | `update_network` with a new password | Answer `internal`; checkpoint rolled back; only the old profile exists; the earlier trial stands again in answer and file; the next write succeeds |
| `activate_failure_clears_absent_trial` | One inactive profile, no trial file; `ActivateConnection` fails | `connect` | Answer `internal`; checkpoint rolled back; `last_trial` is `null` and no file exists; the next write succeeds |
| `silent_nm_running_trial` | One profile whose activation hangs | `connect`, then NetworkManager stops answering | The trial ends at its limit; `finished_at` is set |
| `silent_nm_startup` | NetworkManager answers nothing; trial file `running` | Start with a long limit | Socket and `READY=1` do not wait for NetworkManager; locked |
| `silent_nm_startup_timeout` | As `silent_nm_startup` | Start with a short limit | The trial ends at the limit though nothing answers; `finished_at` is set |
| `silent_nm_request` | No trial | Start, NetworkManager stops answering, `status` | Answer `networkmanager_unavailable` |
| `nm_restart_during_password_trial` | One active profile | `update_network` with a new password whose activation hangs; NetworkManager restarts, loses the checkpoint and reconnects old | Old stays, new is deleted |
| `reboot_orphan_removed` | Old and new exist, neither active, no checkpoint, trial file `running` | Start | New is deleted, old stays |
| `reboot_orphan_kept_old_gone` | Only new exists, not active | Start | New stays: it is the only one left |
| `reboot_orphan_kept_active` | Old and new exist, new is active without an address | Start | Both stay: a profile in use is never deleted |
| `reboot_orphan_kept_activating` | Old and new exist, new is activating | Start | Both stay |

### 13.5 `client_cases` Keys

| Key | Meaning |
| --- | --- |
| `client_cases.name` | Unique case identifier |
| `client_cases.rule` | Optional rule ID from §12 |
| `client_cases.op` | Helper operation invoked on the Station API client |
| `client_cases.args` | Optional operation arguments (supports `network_id_repeat_char` + `network_id_length` for oversized request tests) |
| `client_cases.golden_response` | Stem of golden message file used as the mock server's reply |
| `client_cases.refusal` | Synthetic wire error object `{code, errors?}` sent by the mock server |
| `refusal.code` | Synthetic wire `error.code` string |
| `refusal.errors` | Optional synthetic list of `{field, code}` field errors |
| `client_cases.response_extra_top` | Extra unknown top-level keys merged into the mock server reply (B-2 check) |
| `client_cases.response_extra_nested_wifi` | Extra unknown keys merged into `result.wifi` in the mock server reply (B-2 check) |
| `client_cases.response_overrides` | Envelope field overrides merged into the mock server reply (e.g. `v: 2`, wrong `id`) |
| `client_cases.pad_response_to_bytes` | Adds an unknown `"pad"` string field filled with `"x"` characters to the mock server JSON reply so the encoded line (including `\n`) has this exact byte length |
| `client_cases.raw_response_mode` | Special mock server mode: `"hang_up"` (closes with 0 bytes) or `"timeout"` (sleeps past client timeout) |
| `client_cases.raw_response_hex` | Raw hex-encoded bytes written by the mock server |
| `client_cases.raw_response_text` | Raw UTF-8 text written by the mock server |
| `client_cases.expect` | `"ok"` (client succeeds) or `"api_error"` (client raises `ApiError`) |
| `client_cases.status` | Expected HTTP status code on `ApiError` |
| `client_cases.code` | Expected Station API problem code on `ApiError` |
| `client_cases.expected_field_errors` | Expected list of `{pointer, code}` field errors on `ApiError` |
| `expected_field_errors[].pointer` | Expected bare param name (`network_id`, `confirm`) or RFC 6901 JSON Pointer |
| `expected_field_errors[].code` | Expected normalized field error code |
| `client_cases.expect_no_socket_exchange` | When `true`, assert client rejected the request before connecting to the socket |
