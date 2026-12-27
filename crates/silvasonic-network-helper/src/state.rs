//! Atomic on-disk persistence for `last_trial.json` (§10.1) and `wifi-country` (§10.2).

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

use serde_json::json;

use crate::backend::{normalize_country, DomainError};
use crate::logging;
use crate::types::WifiTrial;

fn temp_sibling(path: &Path) -> PathBuf {
    path.with_extension("tmp")
}

/// Atomic mode-`0600` JSON file store for `WifiTrial` (never contains any password).
#[derive(Debug, Clone)]
pub struct TrialStateStore {
    path: Option<PathBuf>,
}

impl TrialStateStore {
    pub fn new(path: Option<PathBuf>) -> Self {
        Self { path }
    }

    /// Load persisted `WifiTrial`, or `None` if absent, unreadable, non-UTF-8, or corrupt.
    pub fn load(&self) -> Option<WifiTrial> {
        let path = self.path.as_ref()?;
        if !path.exists() {
            return None;
        }
        let bytes = match fs::read(path) {
            Ok(b) => b,
            Err(err) => {
                logging::warning(
                    "network_helper.state_load_failed",
                    &[("error", json!(format!("{:?}", err.kind())))],
                );
                return None;
            }
        };
        let text = match std::str::from_utf8(&bytes) {
            Ok(t) => t,
            Err(_) => {
                logging::warning(
                    "network_helper.state_load_failed",
                    &[("error", json!("UnicodeDecodeError"))],
                );
                return None;
            }
        };
        match serde_json::from_str::<WifiTrial>(text) {
            Ok(trial) => Some(trial),
            Err(_) => {
                logging::warning(
                    "network_helper.state_load_failed",
                    &[("error", json!("ValidationError"))],
                );
                None
            }
        }
    }

    /// Atomically persist `trial` with mode `0600` (best-effort: never fails the caller).
    pub fn save(&self, trial: &WifiTrial) {
        let Some(path) = self.path.as_ref() else {
            return;
        };
        let payload = match serde_json::to_string(trial) {
            Ok(s) => s,
            Err(_) => {
                logging::warning(
                    "network_helper.state_save_failed",
                    &[("error", json!("SerializeError"))],
                );
                return;
            }
        };
        let tmp_path = temp_sibling(path);
        let write_result = (|| -> std::io::Result<()> {
            if let Some(parent) = path.parent() {
                if !parent.as_os_str().is_empty() {
                    fs::create_dir_all(parent)?;
                }
            }
            {
                let mut file = OpenOptions::new()
                    .write(true)
                    .create(true)
                    .truncate(true)
                    .mode(0o600)
                    .open(&tmp_path)?;
                file.write_all(payload.as_bytes())?;
                file.flush()?;
                file.sync_all()?;
            }
            fs::rename(&tmp_path, path)?;
            Ok(())
        })();

        if let Err(err) = write_result {
            logging::warning(
                "network_helper.state_save_failed",
                &[("error", json!(format!("{:?}", err.kind())))],
            );
            let _ = fs::remove_file(&tmp_path);
        }
    }

    /// Remove any persisted trial file (best-effort).
    pub fn clear(&self) {
        if let Some(path) = self.path.as_ref() {
            let _ = fs::remove_file(path);
        }
    }
}

/// File-backed regulatory country store (`<STATE_DIR>/wifi-country`, §10.2).
#[derive(Debug, Clone)]
pub struct FileCountryStore {
    path: PathBuf,
}

impl FileCountryStore {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    /// Read normalized ISO 3166-1 alpha-2 country code, or `None` if unset/`"00"`/corrupt.
    pub fn get_country(&self) -> Option<String> {
        if !self.path.exists() {
            return None;
        }
        let bytes = match fs::read(&self.path) {
            Ok(b) => b,
            Err(err) => {
                logging::warning(
                    "network_helper.country_load_failed",
                    &[("error", json!(format!("{:?}", err.kind())))],
                );
                return None;
            }
        };
        let text = match std::str::from_utf8(&bytes) {
            Ok(t) => t,
            Err(_) => {
                logging::warning(
                    "network_helper.country_load_failed",
                    &[("error", json!("UnicodeDecodeError"))],
                );
                return None;
            }
        };
        normalize_country(Some(text))
    }

    /// Persist `<CC>\n` atomically; removes temporary file on any failure.
    pub fn set_country(&self, country: &str) -> Result<(), DomainError> {
        let Some(normalized) = normalize_country(Some(country)) else {
            return Err(DomainError::internal("Invalid regulatory country code"));
        };
        let tmp_path = temp_sibling(&self.path);
        let write_result = (|| -> std::io::Result<()> {
            if let Some(parent) = self.path.parent() {
                if !parent.as_os_str().is_empty() {
                    fs::create_dir_all(parent)?;
                }
            }
            {
                let mut file = OpenOptions::new()
                    .write(true)
                    .create(true)
                    .truncate(true)
                    .open(&tmp_path)?;
                file.write_all(format!("{normalized}\n").as_bytes())?;
                file.flush()?;
                file.sync_all()?;
            }
            fs::rename(&tmp_path, &self.path)?;
            Ok(())
        })();

        if write_result.is_err() {
            let _ = fs::remove_file(&tmp_path);
            return Err(DomainError::internal("Could not persist Wi-Fi country"));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    use tempfile::TempDir;
    use time::OffsetDateTime;

    fn sample_trial() -> WifiTrial {
        WifiTrial {
            network_id: "2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2".to_string(),
            replaces_network_id: None,
            ssid: "example-guest".to_string(),
            outcome: "running".to_string(),
            reason: None,
            started_at: OffsetDateTime::from_unix_timestamp(1_765_016_100).expect("valid ts"),
            finished_at: None,
        }
    }

    #[test]
    fn saves_with_0600_mode_loads_and_clears() {
        let dir = TempDir::new().expect("tempdir");
        let path = dir.path().join("last_trial.json");
        let store = TrialStateStore::new(Some(path.clone()));
        assert_eq!(store.load(), None);

        let trial = sample_trial();
        store.save(&trial);
        assert!(path.is_file());
        let mode = fs::metadata(&path).expect("meta").permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
        assert_eq!(store.load(), Some(trial));

        store.clear();
        assert!(!path.exists());
    }

    #[test]
    fn damaged_or_non_utf8_state_file_returns_none() {
        let dir = TempDir::new().expect("tempdir");
        let path = dir.path().join("last_trial.json");
        let store = TrialStateStore::new(Some(path.clone()));

        fs::write(&path, "{corrupt json").expect("write corrupt");
        assert_eq!(store.load(), None);

        fs::write(&path, [0xFF, 0xFE, 0x00, 0x9C]).expect("write invalid utf8");
        assert_eq!(store.load(), None);

        // Valid JSON missing required fields -> treated as damaged
        fs::write(&path, r#"{"network_id":"abc"}"#).expect("write incomplete");
        assert_eq!(store.load(), None);

        // Valid JSON missing required finished_at key -> treated as damaged (schema requires it)
        fs::write(
            &path,
            r#"{"network_id":"2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2","ssid":"net-a","outcome":"connected","started_at":"2025-12-06T09:15:00Z"}"#,
        )
        .expect("write missing finished_at");
        assert_eq!(
            store.load(),
            None,
            "last_trial.json omitting required finished_at must return None (L3)"
        );

        // Valid JSON with required finished_at: null and extra unknown field -> tolerated on load
        fs::write(
            &path,
            r#"{"network_id":"2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2","ssid":"net-a","outcome":"connected","started_at":"2025-12-06T09:15:00Z","finished_at":null,"future_field":"ignored"}"#,
        )
        .expect("write with extra field");
        let loaded = store.load().expect("should tolerate unknown field");
        assert_eq!(loaded.outcome, "connected");
        assert_eq!(loaded.ssid, "net-a");
    }

    #[test]
    fn failed_rename_cleans_up_temp_file_for_trial_and_country() {
        let dir = TempDir::new().expect("tempdir");
        let state_path = dir.path().join("last_trial.json");
        fs::create_dir(&state_path).expect("dir at state_path");
        let store = TrialStateStore::new(Some(state_path.clone()));
        store.save(&sample_trial());
        assert!(!dir.path().join("last_trial.tmp").exists());

        let country_path = dir.path().join("wifi-country");
        fs::create_dir(&country_path).expect("dir at country_path");
        let country_store = FileCountryStore::new(country_path);
        assert!(country_store.set_country("DE").is_err());
        assert!(!dir.path().join("wifi-country.tmp").exists());
    }

    #[test]
    fn country_store_normalizes_zero_zero_and_persists_valid_code() {
        let dir = TempDir::new().expect("tempdir");
        let path = dir.path().join("wifi-country");
        let store = FileCountryStore::new(path.clone());
        assert_eq!(store.get_country(), None);

        fs::write(&path, "00\n").expect("write 00");
        assert_eq!(store.get_country(), None);

        fs::write(&path, [0xFF, 0xFE]).expect("write bad utf8");
        assert_eq!(store.get_country(), None);

        store.set_country("DE").expect("set DE");
        assert_eq!(fs::read_to_string(&path).expect("read"), "DE\n");
        assert_eq!(store.get_country(), Some("DE".to_string()));
    }
}
