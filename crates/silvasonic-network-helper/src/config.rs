//! Environment configuration and strict startup validation for `silvasonic-network-helper`.

use std::collections::{HashMap, HashSet};
use std::env;
use std::fmt;
use std::path::PathBuf;

use nix::unistd::{Group, User};

pub const DEFAULT_SOCKET_PATH: &str = "/run/silvasonic-network-helper/network-helper.sock";
pub const DEFAULT_STATE_DIR: &str = "/var/lib/silvasonic/network-helper";
pub const DEFAULT_SOCKET_MODE: u32 = 0o660;
pub const DEFAULT_TRIAL_TIMEOUT_S: u32 = 90;

/// Startup configuration error distinguishing unknown allowed users from general config errors.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConfigError {
    UnknownAllowedUser { username: String },
    InvalidConfig { detail: String },
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::UnknownAllowedUser { username } => write!(
                f,
                "Unknown username in SILVASONIC_NETWORK_HELPER_ALLOWED_USERS: {username:?}"
            ),
            Self::InvalidConfig { detail } => f.write_str(detail),
        }
    }
}

impl std::error::Error for ConfigError {}

/// Runtime configuration parsed from `SILVASONIC_NETWORK_HELPER_*` environment variables.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HelperConfig {
    pub socket_path: PathBuf,
    pub socket_mode: u32,
    pub socket_group: Option<String>,
    pub allowed_uids: Option<HashSet<u32>>,
    pub allowed_gids: Option<HashSet<u32>>,
    pub state_dir: PathBuf,
    pub state_path: PathBuf,
    pub trial_timeout_s: u32,
}

const NAMED_ENV_VARS: &[&str] = &[
    "SILVASONIC_NETWORK_HELPER_SOCKET",
    "SILVASONIC_NETWORK_HELPER_SOCKET_MODE",
    "SILVASONIC_NETWORK_HELPER_SOCKET_GROUP",
    "SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS",
    "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS",
    "SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS",
    "SILVASONIC_NETWORK_HELPER_STATE_DIR",
    "SILVASONIC_DATA_ROOT",
    "SILVASONIC_NETWORK_HELPER_STATE_PATH",
    "SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S",
];

impl HelperConfig {
    /// Load configuration from the current process environment without reading unrelated variables.
    pub fn from_process_env() -> Result<Self, ConfigError> {
        let mut map: HashMap<String, String> = HashMap::with_capacity(NAMED_ENV_VARS.len());
        for &name in NAMED_ENV_VARS {
            if let Some(raw) = env::var_os(name) {
                let text = raw.into_string().map_err(|_| ConfigError::InvalidConfig {
                    detail: format!("Non-UTF-8 value in {name}"),
                })?;
                map.insert(name.to_string(), text);
            }
        }
        Self::from_map(&map, resolve_user_uid)
    }

    /// Load configuration from an explicit map and user resolver (unit-testable).
    pub fn from_map<F>(
        env_map: &HashMap<String, String>,
        resolve_user: F,
    ) -> Result<Self, ConfigError>
    where
        F: Fn(&str) -> Option<u32>,
    {
        let socket_path = match env_map.get("SILVASONIC_NETWORK_HELPER_SOCKET") {
            Some(val) => PathBuf::from(val),
            None => PathBuf::from(DEFAULT_SOCKET_PATH),
        };

        let mode_raw = env_map
            .get("SILVASONIC_NETWORK_HELPER_SOCKET_MODE")
            .map(String::as_str)
            .unwrap_or("0660");
        let socket_mode = parse_socket_mode(mode_raw)?;

        let socket_group = env_map
            .get("SILVASONIC_NETWORK_HELPER_SOCKET_GROUP")
            .filter(|v| !v.is_empty())
            .cloned();

        let mut allowed_uids = parse_id_set(
            env_map
                .get("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS")
                .map(String::as_str),
            "SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS",
        )?;

        let allowed_users = parse_user_names(
            env_map
                .get("SILVASONIC_NETWORK_HELPER_ALLOWED_USERS")
                .map(String::as_str),
        );
        if !allowed_users.is_empty() {
            let mut user_uids = HashSet::with_capacity(allowed_users.len());
            for name in allowed_users {
                let uid = resolve_user(&name)
                    .ok_or(ConfigError::UnknownAllowedUser { username: name })?;
                user_uids.insert(uid);
            }
            let merged = match allowed_uids {
                Some(mut existing) => {
                    existing.extend(user_uids);
                    existing
                }
                None => user_uids,
            };
            allowed_uids = Some(merged);
        }

        let allowed_gids = parse_id_set(
            env_map
                .get("SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS")
                .map(String::as_str),
            "SILVASONIC_NETWORK_HELPER_ALLOWED_GIDS",
        )?;

        let state_dir = resolve_state_dir(env_map);
        let state_path = match env_map.get("SILVASONIC_NETWORK_HELPER_STATE_PATH") {
            Some(val) => PathBuf::from(val),
            None => state_dir.join("last_trial.json"),
        };

        let timeout_raw = env_map
            .get("SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S")
            .map(String::as_str)
            .unwrap_or("90");
        let trial_timeout_s =
            parse_uint32_decimal(timeout_raw, "SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S", 1)?;

        Ok(Self {
            socket_path,
            socket_mode,
            socket_group,
            allowed_uids,
            allowed_gids,
            state_dir,
            state_path,
            trial_timeout_s,
        })
    }

    /// Path to the interim `wifi-country` file inside `state_dir`.
    pub fn country_path(&self) -> PathBuf {
        self.state_dir.join("wifi-country")
    }
}

fn resolve_state_dir(env_map: &HashMap<String, String>) -> PathBuf {
    if let Some(raw) = env_map.get("SILVASONIC_NETWORK_HELPER_STATE_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    if let Some(raw) = env_map.get("SILVASONIC_DATA_ROOT") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed).join("network-helper");
        }
    }
    PathBuf::from(DEFAULT_STATE_DIR)
}

/// Parse strict ASCII octal permission mode (`0000`–`0777`, 1–4 digits `0`–`7`).
pub fn parse_socket_mode(raw: &str) -> Result<u32, ConfigError> {
    if raw.is_empty() || raw.len() > 4 || !raw.bytes().all(|b| (b'0'..=b'7').contains(&b)) {
        return Err(ConfigError::InvalidConfig {
            detail: format!("Invalid octal mode in SILVASONIC_NETWORK_HELPER_SOCKET_MODE: {raw:?}"),
        });
    }
    let mode = u32::from_str_radix(raw, 8).map_err(|_| ConfigError::InvalidConfig {
        detail: format!("Invalid octal mode in SILVASONIC_NETWORK_HELPER_SOCKET_MODE: {raw:?}"),
    })?;
    if mode > 0o777 {
        return Err(ConfigError::InvalidConfig {
            detail: format!(
                "Out-of-range octal mode in SILVASONIC_NETWORK_HELPER_SOCKET_MODE: {raw:?}"
            ),
        });
    }
    Ok(mode)
}

/// Parse a strict ASCII decimal `u32` (no signs, underscores, or non-ASCII digits).
pub fn parse_uint32_decimal(raw: &str, env_name: &str, min_value: u32) -> Result<u32, ConfigError> {
    if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return Err(ConfigError::InvalidConfig {
            detail: format!("Invalid integer in {env_name}: {raw:?}"),
        });
    }
    let trimmed_zeros = raw.trim_start_matches('0');
    if trimmed_zeros.len() > 10 {
        return Err(ConfigError::InvalidConfig {
            detail: format!("Invalid integer in {env_name}: {raw:?}"),
        });
    }
    let val = raw.parse::<u32>().map_err(|_| ConfigError::InvalidConfig {
        detail: format!("{env_name} must be between {min_value} and {}", u32::MAX),
    })?;
    if val < min_value {
        return Err(ConfigError::InvalidConfig {
            detail: format!(
                "{env_name} must be between {min_value} and {}, got {val}",
                u32::MAX
            ),
        });
    }
    Ok(val)
}

/// Parse a comma-separated list of UIDs/GIDs; comma-only `" , "` returns `Some(empty)` (fail-closed).
pub fn parse_id_set(
    raw: Option<&str>,
    env_name: &str,
) -> Result<Option<HashSet<u32>>, ConfigError> {
    let Some(raw) = raw else {
        return Ok(None);
    };
    if raw.trim().is_empty() {
        return Ok(None);
    }
    let mut parsed = HashSet::new();
    for part in raw.split(',') {
        let cleaned = part.trim();
        if cleaned.is_empty() {
            continue;
        }
        parsed.insert(parse_uint32_decimal(cleaned, env_name, 0)?);
    }
    Ok(Some(parsed))
}

/// Parse comma-separated usernames; comma-only `" , "` yields empty Vec (treated as unset).
pub fn parse_user_names(raw: Option<&str>) -> Vec<String> {
    let Some(raw) = raw else {
        return Vec::new();
    };
    if raw.trim().is_empty() {
        return Vec::new();
    }
    raw.split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .collect()
}

/// Look up a system username via `getpwnam`.
pub fn resolve_user_uid(username: &str) -> Option<u32> {
    User::from_name(username)
        .ok()
        .flatten()
        .map(|u| u.uid.as_raw())
}

/// Resolve a group name or strict ASCII decimal GID string to a numeric GID.
pub fn resolve_group_gid(group: &str) -> Result<u32, String> {
    if !group.is_empty() && group.bytes().all(|b| b.is_ascii_digit()) {
        return group
            .parse::<u32>()
            .map_err(|_| format!("Unknown socket group: {group:?}"));
    }
    Group::from_name(group)
        .ok()
        .flatten()
        .map(|g| g.gid.as_raw())
        .ok_or_else(|| format!("Unknown socket group: {group:?}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_defaults_and_strict_bounds() {
        let cfg = HelperConfig::from_map(&HashMap::new(), |_| None).expect("default config");
        assert_eq!(cfg.socket_path, PathBuf::from(DEFAULT_SOCKET_PATH));
        assert_eq!(cfg.socket_mode, 0o660);
        assert_eq!(cfg.socket_group, None);
        assert_eq!(cfg.allowed_uids, None);
        assert_eq!(cfg.allowed_gids, None);
        assert_eq!(cfg.state_dir, PathBuf::from(DEFAULT_STATE_DIR));
        assert_eq!(
            cfg.state_path,
            PathBuf::from(DEFAULT_STATE_DIR).join("last_trial.json")
        );
        assert_eq!(cfg.trial_timeout_s, 90);
    }

    #[test]
    fn rejects_invalid_modes_timeouts_and_unicode_digits() {
        for bad_mode in ["", "0o660", "xyz", "0888", "00660", "6_60", "٦٦٠"] {
            assert!(parse_socket_mode(bad_mode).is_err(), "{bad_mode}");
        }
        assert_eq!(parse_socket_mode("0600").expect("0600"), 0o600);
        assert_eq!(parse_socket_mode("660").expect("660"), 0o660);

        for bad_timeout in ["", "0", "-1", "1_0", "٣", "4294967296", "abc"] {
            assert!(
                parse_uint32_decimal(bad_timeout, "TRIAL", 1).is_err(),
                "{bad_timeout}"
            );
        }
        assert_eq!(
            parse_uint32_decimal("4294967295", "TRIAL", 1).expect("u32 max"),
            u32::MAX
        );
    }

    #[test]
    fn comma_only_uids_fail_closed_and_comma_only_users_unset() {
        let uids = parse_id_set(Some(" , "), "UIDS").expect("comma only uids");
        assert_eq!(uids, Some(HashSet::new()));

        let users = parse_user_names(Some(" , "));
        assert!(users.is_empty());

        let mut env = HashMap::new();
        env.insert(
            "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS".to_string(),
            "alice".to_string(),
        );
        env.insert(
            "SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS".to_string(),
            "2000".to_string(),
        );
        let cfg =
            HelperConfig::from_map(&env, |name| if name == "alice" { Some(1000) } else { None })
                .expect("union users and uids");
        assert_eq!(cfg.allowed_uids, Some(HashSet::from([1000, 2000])));
    }

    #[test]
    fn unknown_user_returns_dedicated_error_variant() {
        let mut env = HashMap::new();
        env.insert(
            "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS".to_string(),
            "ghost_user".to_string(),
        );
        let err = HelperConfig::from_map(&env, |_| None).expect_err("unknown user");
        assert_eq!(
            err,
            ConfigError::UnknownAllowedUser {
                username: "ghost_user".to_string()
            }
        );
    }

    #[test]
    fn rejects_unicode_superscript_as_socket_group() {
        assert!(resolve_group_gid("²").is_err());
        assert_eq!(resolve_group_gid("42").expect("ascii gid"), 42);
    }
}
