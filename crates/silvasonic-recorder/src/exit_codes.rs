//! Documented exit code table for `silvasonic-recorder` (N-8).
//!
//! In `run` mode every exit is either an orderly response to `SIGTERM`/`SIGINT`
//! (`EXIT_OK`) or a classified failure (`EXIT_USAGE_OR_INSTALL`, `EXIT_STALL`,
//! `EXIT_CAPTURE_FAILED`, `EXIT_WRITE_FAILED`, `EXIT_INTERNAL`). There is no
//! exit code that signals "success with a restart".

/// Orderly shutdown on `SIGTERM`/`SIGINT`, or passing CLI command (`--version`, `--help`,
/// `check-config`, `udev-identify`, `record-stop`, `verify`).
pub const EXIT_OK: u8 = 0;

/// Offline check or helper command rejected its input (`check-config`, `udev-identify`,
/// `verify`, `record-stop`). Never returned by `run`.
pub const EXIT_CHECK_FAILED: u8 = 1;

/// Usage, CLI argument, or installation error (invalid flags, invalid `--instance`,
/// missing runtime/data root, or workspace already locked by another Recorder process).
pub const EXIT_USAGE_OR_INSTALL: u8 = 2;

/// Capture stall: no audio frames arrived from the capture source for `stall_timeout_s`.
pub const EXIT_STALL: u8 = 10;

/// Capture error while the configured capture device is still present in sysfs.
pub const EXIT_CAPTURE_FAILED: u8 = 11;

/// Storage or writer failure (workspace init, `ENOSPC`, `EIO`, `EFBIG`, FLAC/WAV finish or
/// promotion failure).
pub const EXIT_WRITE_FAILED: u8 = 12;

/// Internal error (capture/writer thread panic or unexpected internal invariant failure).
pub const EXIT_INTERNAL: u8 = 13;

/// Complete documented exit code table for `run` and offline subcommands.
pub const EXIT_CODE_TABLE: &[(u8, &str, &str)] = &[
    (
        EXIT_OK,
        "ok",
        "Orderly stop on SIGTERM/SIGINT, or passing CLI check command",
    ),
    (
        EXIT_CHECK_FAILED,
        "check_failed",
        "Offline command rejected input (check-config, udev-identify, verify, record-stop)",
    ),
    (
        EXIT_USAGE_OR_INSTALL,
        "usage_or_install",
        "Bad CLI arguments, invalid --instance, missing runtime root, or workspace flock held",
    ),
    (
        EXIT_STALL,
        "stall",
        "No incoming audio frames for stall_timeout_s",
    ),
    (
        EXIT_CAPTURE_FAILED,
        "capture_failed",
        "ALSA/capture failure while configured device is still present",
    ),
    (
        EXIT_WRITE_FAILED,
        "write_failed",
        "Storage/writer I/O error (ENOSPC, EIO, EFBIG, finish/promote, workspace init)",
    ),
    (
        EXIT_INTERNAL,
        "internal_error",
        "Unexpected internal failure or worker thread panic",
    ),
];

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;

    #[test]
    fn exit_codes_are_unique_and_failures_are_nonzero() {
        let mut seen = BTreeSet::new();
        for &(code, name, desc) in EXIT_CODE_TABLE {
            assert!(seen.insert(code), "duplicate exit code {code} ({name})");
            assert!(!name.is_empty());
            assert!(!desc.is_empty());
            if name != "ok" {
                assert_ne!(code, 0, "failure exit code {name} must be non-zero");
            }
        }
        assert!(seen.contains(&EXIT_USAGE_OR_INSTALL));
        assert!(seen.contains(&EXIT_STALL));
        assert!(seen.contains(&EXIT_CAPTURE_FAILED));
        assert!(seen.contains(&EXIT_WRITE_FAILED));
        assert!(seen.contains(&EXIT_INTERNAL));
    }
}
