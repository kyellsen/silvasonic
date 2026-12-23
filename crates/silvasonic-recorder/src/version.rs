//! Compiled-in binary version and dynamically loaded C library versions (N-6, N-11).

use std::ffi::CStr;

unsafe extern "C" {
    fn snd_asoundlib_version() -> *const libc::c_char;
    static FLAC__VERSION_STRING: *const libc::c_char;
    fn soxr_version() -> *const libc::c_char;
}

/// Compiled-in version string reported identically by `--version` and `status.json`.
///
/// `black_box` keeps it in one place of the binary: the compiler otherwise loads so short a
/// string as constants inside instructions, and a test bundle retagged for a second release
/// would report the first one.
pub fn effective_version() -> &'static str {
    std::hint::black_box(env!("SILVASONIC_EFFECTIVE_VERSION"))
}

/// Runtime versions of dynamically linked native audio libraries (libasound, libFLAC, libsoxr).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RuntimeLibraryVersions {
    pub alsa: String,
    pub flac: String,
    pub soxr: String,
}

unsafe fn cstr_or_unknown(ptr: *const libc::c_char) -> String {
    if ptr.is_null() {
        "unknown".to_string()
    } else {
        unsafe { CStr::from_ptr(ptr) }
            .to_string_lossy()
            .into_owned()
    }
}

/// Query dynamically linked C library version strings without touching any file.
pub fn runtime_library_versions() -> RuntimeLibraryVersions {
    unsafe {
        RuntimeLibraryVersions {
            alsa: cstr_or_unknown(snd_asoundlib_version()),
            flac: cstr_or_unknown(FLAC__VERSION_STRING),
            soxr: cstr_or_unknown(soxr_version()),
        }
    }
}

/// Format the `--version` output without touching any file on disk.
pub fn format_version_banner() -> String {
    let libs = runtime_library_versions();
    format!(
        "silvasonic-recorder {} (libasound {}, libFLAC {}, libsoxr {})",
        effective_version(),
        libs.alsa,
        libs.flac,
        libs.soxr
    )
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
