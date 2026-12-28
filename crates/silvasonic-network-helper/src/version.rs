//! Compiled-in release identifier for `silvasonic-network-helper`.

/// Compiled-in release identifier reported by `--version`.
///
/// `black_box` keeps the string in one place of the binary: the compiler otherwise loads so short
/// a string as constants inside instructions, and a test bundle retagged for a second release
/// would report the first one.
#[must_use]
pub fn effective_version() -> &'static str {
    std::hint::black_box(env!("SILVASONIC_EFFECTIVE_VERSION"))
}

/// Format the `--version` line without touching the environment, filesystem, or bus.
#[must_use]
pub fn format_version_line() -> String {
    format!("silvasonic-network-helper {}", effective_version())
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
    fn version_line_matches_binary_name_and_effective_version() {
        assert_eq!(
            format_version_line(),
            format!("silvasonic-network-helper {}", effective_version())
        );
    }
}
