//! Compiled-in binary version and dynamically loaded C library versions (N-6, N-11).

/// Compiled-in version string reported identically by `--version` and `status.json`.
pub fn effective_version() -> &'static str {
    ""
}

/// Runtime versions of dynamically linked native audio libraries (libasound, libFLAC, libsoxr).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RuntimeLibraryVersions {
    pub alsa: String,
    pub flac: String,
    pub soxr: String,
}

pub fn runtime_library_versions() -> RuntimeLibraryVersions {
    RuntimeLibraryVersions {
        alsa: String::new(),
        flac: String::new(),
        soxr: String::new(),
    }
}

/// Format the `--version` output without touching any file on disk.
pub fn format_version_banner() -> String {
    String::new()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn effective_version_is_non_empty_and_follows_convention() {
        let v = effective_version();
        assert!(!v.is_empty(), "effective_version must not be empty");
        assert!(
            v.starts_with(env!("CARGO_PKG_VERSION")) || v.contains('+'),
            "unexpected effective_version: {v}"
        );
    }

    #[test]
    fn runtime_library_versions_are_reported() {
        let libs = runtime_library_versions();
        assert!(!libs.alsa.is_empty(), "libasound version must be non-empty");
        assert!(!libs.flac.is_empty(), "libFLAC version must be non-empty");
        assert!(!libs.soxr.is_empty(), "libsoxr version must be non-empty");
    }

    #[test]
    fn version_banner_contains_binary_and_all_libraries() {
        let banner = format_version_banner();
        let libs = runtime_library_versions();
        assert!(banner.contains(effective_version()));
        assert!(banner.contains(&libs.alsa));
        assert!(banner.contains(&libs.flac));
        assert!(banner.contains(&libs.soxr));
    }
}
