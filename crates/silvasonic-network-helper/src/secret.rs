//! Write-only secret container for Wi-Fi passphrases (ADR-0048 §2.3).
//!
//! `WifiPassword` deliberately does not implement `serde::Serialize`, and its
//! `Debug` and `Display` implementations print a fixed placeholder without the
//! secret value or its length.

use std::fmt;

/// A validated WPA2/WPA3 Personal passphrase held strictly for D-Bus profile writes.
#[derive(Clone, PartialEq, Eq)]
pub struct WifiPassword(String);

impl WifiPassword {
    /// Wrap a validated passphrase string.
    pub fn new(raw: String) -> Self {
        Self(raw)
    }

    /// Access the raw passphrase strictly for writing `802-11-wireless-security.psk`
    /// onto NetworkManager's system D-Bus interface.
    pub(crate) fn expose_for_dbus(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for WifiPassword {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("WifiPassword(***)")
    }
}

impl fmt::Display for WifiPassword {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("***")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn debug_and_display_never_reveal_secret_or_length() {
        let short = WifiPassword::new("canary-secret-1".to_string());
        let long = WifiPassword::new("canary-secret-much-longer-value-999999".to_string());
        let dbg_short = format!("{short:?}");
        let dbg_long = format!("{long:?}");
        assert_eq!(dbg_short, "WifiPassword(***)");
        assert_eq!(dbg_short, dbg_long);
        assert!(!dbg_short.contains("canary"));
        assert!(!dbg_short.contains("15"));
        assert_eq!(format!("{short}"), "***");
        assert_eq!(short.expose_for_dbus(), "canary-secret-1");
    }
}
