# `silvasonic-network-helper` (Rust)

> **Status:** partial (ADR-0059 step 1 — shipped in Stage 2 releases and started by the Stage 2 unit; not yet run on a physical station's Wi-Fi chip)

**AS-IS:** Native Rust implementation of the `network-helper` host daemon ([ADR-0059](../../docs/adr/0059-station-services-to-rust.md) step 1), running as a single-threaded Tokio (`current_thread`) process with `#![forbid(unsafe_code)]` and `zbus` (without its internal executor thread). The normative wire protocol, framing, peer authentication, D-Bus safety rules, environment variables, and state files are defined in [`docs/arch/contracts/network_helper.md`](../../docs/arch/contracts/network_helper.md) and [`contracts/network-helper/`](../../contracts/network-helper/). **Stage 2 stations run this Rust binary** (`/opt/silvasonic/current/bin/silvasonic-network-helper`, packed in Stage 2 releases beside the Recorder; `MemoryHigh=24M`, `MemoryMax=32M`, off by default behind `/etc/silvasonic/network-helper.enabled`). `--version` prints `silvasonic-network-helper <release id>` compiled from `SILVASONIC_RELEASE_VERSION` (matching the Recorder) and exits `0` without reading the environment or touching the socket or D-Bus. The Python implementation (`services/network-helper`) stays in the repository and in the Stage 2 release's venv for one more release (started by no Stage 2 station unit, kept to compare with and as the judge in the suites) and leaves in the release after the one that proves the exchange on a station (**TO-BE**).

---

## Build & Test (AS-IS)

Build the binary and run its crate-local unit tests (no D-Bus daemon required):

```bash
cargo build -p silvasonic-network-helper --locked
cargo test -p silvasonic-network-helper --locked
```

Run the shared black-box integration suite (`services/network-helper/tests/integration/`), which parametrises every test against both Python (`[python]`) and the built Rust binary (`[rust]`):

```bash
uv run pytest services/network-helper/tests/integration/ -m integration -n 4
```

Point the suite explicitly at a custom build (for example a release binary) with `SILVASONIC_NETWORK_HELPER_BIN`:

```bash
cargo build --release -p silvasonic-network-helper --locked
SILVASONIC_NETWORK_HELPER_BIN="$PWD/target/release/silvasonic-network-helper" \
  uv run pytest services/network-helper/tests/integration/ -m integration -k rust -n 4
```

When no built binary is found, the `[rust]` parameter skips locally (naming `cargo build -p silvasonic-network-helper`) and fails when `SILVASONIC_REQUIRE_NATIVE_TOOLS=1`, `SILVASONIC_BUILT_SERVICES`, or `CI=true` is set.

---

## Module Layout (AS-IS)

| Module | Responsibility |
| --- | --- |
| `build.rs` | Captures `SILVASONIC_RELEASE_VERSION` at build time into `SILVASONIC_EFFECTIVE_VERSION` (fallback `<crate>-dev`) |
| `src/main.rs` | Entry point: `--version` fast path, logging setup, startup config validation, startup trial recovery, socket bind, accept loop |
| `src/lib.rs` | Crate root with `#![forbid(unsafe_code)]` and strict non-test lint denials |
| `src/version.rs` | Compiled-in release identifier (`std::hint::black_box` for bundle retagging) and `--version` formatter |
| `src/config.rs` | Environment parsing (`SILVASONIC_NETWORK_HELPER_*`, `SILVASONIC_DEVELOPMENT_MODE`) and user/group lookup via `nix` |
| `src/logging.rs` | Structured JSON-lines (`SILVASONIC_DEVELOPMENT_MODE=false`) and dev console logger matching Recorder fields |
| `src/sd_notify.rs` | Safe `AF_UNIX` `SOCK_DGRAM` `NOTIFY_SOCKET` client (`READY=1`, `STOPPING=1`) |
| `src/secret.rs` | Opaque `WifiPassword` type (redacted `Debug`/`Display`, non-serializable) |
| `src/json_strict.rs` | Strict RFC 8259 JSON parser (rejects BOM, duplicate keys, lone surrogates, non-standard constants, excessive depth, trailing bytes) |
| `src/types.rs` | Wire response DTOs and `WifiTrial` RFC 3339 UTC serialization/deserialization |
| `src/protocol.rs` | Request validation, check-order enforcement, operation dispatch, and bounded response encoding |
| `src/state.rs` | Atomic `0600` `last_trial.json` store and `wifi-country` file store |
| `src/backend.rs` | `NetworkManagerBackend` trait, `DomainError`, AP security/band helpers, and `OwnedValue`-preserving settings builders |
| `src/dbus_backend.rs` | Concrete `zbus` NetworkManager 1.52 D-Bus backend (single-threaded executor tick task, call timeouts, `Device.StateChanged` watcher) |
| `src/service.rs` | Domain orchestration: write lock, last-uplink guard, checkpoint-guarded trials, startup recovery, way-back return |
| `src/server.rs` | Socket parent hardening, `umask`-scoped bind + `lchown`, `SO_PEERCRED` peer policy, framed reader/writer, `SIGTERM`/`SIGINT` shutdown |

---

## Reference Station Resource Footprint (AS-IS / TO-BE)

Measured on the reference station on 2026-12-27 with release `0.9.6`, idle, three fresh runs:

| Implementation | Status | Pss | VmRSS | Startup CPU time | Time to socket ready |
| --- | --- | --- | --- | --- | --- |
| Python (`services/network-helper`) | Measured (2026-12-27, release `0.9.6`) | `28.7 MB` | `43.9 MB` | `0.33 s` | `0.37 s` |
| Rust (`crates/silvasonic-network-helper`) | Open on reference station (peaked at `2 MB` in a virtual station) | — | — | — | — |

---

## See Also

*   [Network Helper Contract](../../docs/arch/contracts/network_helper.md) — Normative specification
*   [`services/network-helper/README.md`](../../services/network-helper/README.md) — Service overview and Python implementation
*   [ADR-0059](../../docs/adr/0059-station-services-to-rust.md) — Station services to Rust
